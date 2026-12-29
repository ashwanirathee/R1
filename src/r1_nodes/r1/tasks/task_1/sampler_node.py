import json
import random
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

import rclpy
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import CompressedImage
from std_msgs.msg import String


def as_bool(value):
    if isinstance(value, str):
        return value.lower() in ("1", "true", "yes", "on")
    return bool(value)


class SamplerNode(Node):
    def __init__(self):
        super().__init__("sampler_node")

        self.declare_parameter("camera_uid", 10)
        self.declare_parameter("save_dir", "./flywheel/raw")
        self.declare_parameter("enable_temporal_upload", False)
        self.declare_parameter("temporal_address", "localhost:7233")
        self.declare_parameter("temporal_namespace", "default")
        self.declare_parameter("temporal_task_queue", "flywheel-upload")
        self.declare_parameter("temporal_workflow_id_prefix", "flywheel-upload")

        self.camera_uid = int(
            self.get_parameter("camera_uid").value
        )

        self.save_dir = Path(
            self.get_parameter("save_dir").value
        )
        self.enable_temporal_upload = as_bool(
            self.get_parameter("enable_temporal_upload").value
        )
        self.temporal_address = str(
            self.get_parameter("temporal_address").value
        )
        self.temporal_namespace = str(
            self.get_parameter("temporal_namespace").value
        )
        self.temporal_task_queue = str(
            self.get_parameter("temporal_task_queue").value
        )
        self.temporal_workflow_id_prefix = str(
            self.get_parameter("temporal_workflow_id_prefix").value
        )

        self.images_dir = self.save_dir / "images"
        self.metadata_dir = self.save_dir / "metadata"

        self.images_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_dir.mkdir(parents=True, exist_ok=True)

        # ------------------------
        # Sampling parameters
        # ------------------------

        self.low_conf_min = 0.20
        self.low_conf_max = 0.60

        self.empty_sample_rate = 0.02
        self.random_sample_rate = 0.005

        self.min_save_interval = 3.0

        # timestamp -> compressed image
        self.frame_cache = OrderedDict()
        self.max_cache_size = 150
        self.max_frame_time_delta_ns = 500_000_000

        self.last_save_time = 0.0
        self.upload_executor = ThreadPoolExecutor(max_workers=1)
        self.upload_futures = []
        self.image_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
            reliability=ReliabilityPolicy.BEST_EFFORT,
        )

        self.create_subscription(
            CompressedImage,
            f"/camera/uid_{self.camera_uid}/image_compressed",
            self.image_callback,
            self.image_qos,
        )

        self.create_subscription(
            String,
            "/detector/events",
            self.detector_callback,
            10,
        )

        self.get_logger().info(
            f"Sampler running for camera {self.camera_uid}"
        )
        if self.enable_temporal_upload:
            self.get_logger().info(
                "Temporal flywheel upload enabled: "
                f"{self.temporal_address} namespace={self.temporal_namespace} "
                f"task_queue={self.temporal_task_queue}"
            )

    # --------------------------------------------------
    # Store recent frames
    # --------------------------------------------------

    def image_callback(self, msg):

        stamp_ns = (
            msg.header.stamp.sec * 1_000_000_000
            + msg.header.stamp.nanosec
        )

        self.frame_cache[stamp_ns] = msg.data

        while len(self.frame_cache) > self.max_cache_size:
            self.frame_cache.popitem(last=False)

    # --------------------------------------------------
    # Decide whether detector output is interesting
    # --------------------------------------------------

    def detector_callback(self, msg):

        try:
            event = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warning("Invalid detector JSON")
            return

        if event.get("camera_uid") != self.camera_uid:
            return

        stamp_ns = event["stamp_ns"]
        detections = event["detections"]

        score, reasons = self.score_sample(detections)

        if score <= 0:
            return

        # Temporal deduplication
        now = time.monotonic()

        if now - self.last_save_time < self.min_save_interval:
            return

        compressed, frame_stamp_ns = self.get_cached_frame(stamp_ns)

        if compressed is None:
            self.get_logger().warning(
                f"No cached frame for {stamp_ns}; "
                f"cache_size={len(self.frame_cache)}"
            )
            return

        if frame_stamp_ns != stamp_ns:
            delta_ms = abs(frame_stamp_ns - stamp_ns) / 1_000_000
            self.get_logger().debug(
                f"Using nearest cached frame for {stamp_ns}; "
                f"frame_stamp_ns={frame_stamp_ns} delta_ms={delta_ms:.1f}"
            )

        frame = cv2.imdecode(
            np.frombuffer(compressed, dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )

        if frame is None:
            self.get_logger().warning("Could not decode image")
            return

        self.save_sample(
            frame=frame,
            event=event,
            score=score,
            reasons=reasons,
        )

        self.last_save_time = now

    def get_cached_frame(self, stamp_ns):
        compressed = self.frame_cache.get(stamp_ns)
        if compressed is not None:
            return compressed, stamp_ns

        if not self.frame_cache:
            return None, None

        nearest_stamp_ns = min(
            self.frame_cache.keys(),
            key=lambda cached_stamp_ns: abs(cached_stamp_ns - stamp_ns),
        )
        if abs(nearest_stamp_ns - stamp_ns) > self.max_frame_time_delta_ns:
            return None, None

        return self.frame_cache[nearest_stamp_ns], nearest_stamp_ns

    # --------------------------------------------------
    # Sampling policy
    # --------------------------------------------------

    def score_sample(self, detections):

        score = 0.0
        reasons = []

        # ----------------------------------------
        # Low-confidence detections
        # ----------------------------------------

        for detection in detections:

            conf = detection["confidence"]

            if self.low_conf_min <= conf <= self.low_conf_max:
                score += 1.0 - abs(conf - 0.40)
                reasons.append("low_confidence")

        # ----------------------------------------
        # Empty frames
        # ----------------------------------------

        if not detections:

            if random.random() < self.empty_sample_rate:
                score += 1.0
                reasons.append("sampled_empty")

        # ----------------------------------------
        # Random unbiased sample
        # ----------------------------------------

        if random.random() < self.random_sample_rate:
            score += 0.5
            reasons.append("random")

        return score, list(set(reasons))

    # --------------------------------------------------
    # Save image + metadata
    # --------------------------------------------------

    def save_sample(
        self,
        frame,
        event,
        score,
        reasons,
    ):

        sample_id = str(event["stamp_ns"])

        image_path = (
            self.images_dir /
            f"{sample_id}.jpg"
        )

        metadata_path = (
            self.metadata_dir /
            f"{sample_id}.json"
        )

        cv2.imwrite(
            str(image_path),
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, 90],
        )

        metadata = {
            "sample_id": sample_id,

            "timestamp_ns": event["stamp_ns"],

            "camera_uid": event["camera_uid"],

            "model": {
                "name": event["model"],
                "version": "v1",
            },

            "sampling": {
                "score": score,
                "reasons": reasons,
            },

            "detections": event["detections"],

            "status": "unreviewed",
        }

        with open(metadata_path, "w") as f:
            json.dump(metadata, f, indent=2)

        self.get_logger().info(
            f"SAVED {sample_id}: "
            f"{reasons} score={score:.2f}"
        )

        if self.enable_temporal_upload:
            self.trigger_upload_workflow(
                sample_id=sample_id,
                image_path=image_path,
                metadata_path=metadata_path,
            )

    # --------------------------------------------------
    # Trigger Temporal upload workflow
    # --------------------------------------------------

    def trigger_upload_workflow(
        self,
        sample_id,
        image_path,
        metadata_path,
    ):
        self.upload_futures = [
            future
            for future in self.upload_futures
            if not future.done()
        ]
        future = self.upload_executor.submit(
            self._start_upload_workflow,
            sample_id,
            image_path,
            metadata_path,
        )
        future.add_done_callback(self._log_upload_result)
        self.upload_futures.append(future)

    def _start_upload_workflow(
        self,
        sample_id,
        image_path,
        metadata_path,
    ):
        import asyncio

        from r1.tasks.task_1.flywheel_upload_workflow import (
            start_upload_workflow,
        )

        sample = {
            "sample_id": sample_id,
            "image_path": str(image_path),
            "metadata_path": str(metadata_path),
            "camera_uid": self.camera_uid,
        }
        return asyncio.run(
            start_upload_workflow(
                sample=sample,
                temporal_address=self.temporal_address,
                temporal_namespace=self.temporal_namespace,
                task_queue=self.temporal_task_queue,
                workflow_id_prefix=self.temporal_workflow_id_prefix,
            )
        )

    def _log_upload_result(self, future):
        try:
            workflow_id = future.result()
        except Exception as exc:
            self.get_logger().warning(
                f"Could not start flywheel upload workflow: {exc}"
            )
            return

        self.get_logger().info(
            f"Started flywheel upload workflow: {workflow_id}"
        )

    def destroy_node(self):
        self.upload_executor.shutdown(wait=False, cancel_futures=True)
        super().destroy_node()


def main(args=None):

    rclpy.init(args=args)

    node = SamplerNode()

    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()

        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
