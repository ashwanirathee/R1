"""Temporal workflow and activities for uploading flywheel samples to MinIO."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from temporalio import activity, workflow

LOGGER = logging.getLogger(__name__)
TEMPORAL_CONNECT_RETRY_SECONDS = 5


def _minio_config() -> dict[str, str]:
    return {
        "endpoint": os.getenv("MINIO_ENDPOINT", "http://SERVER_IP_HERE:9000"),
        "access_key": os.getenv("MINIO_ACCESS_KEY", "ACCESS_KEY_HERE"),
        "secret_key": os.getenv("MINIO_SECRET_KEY", "SECRET_KEY_HERE"),
        "bucket": os.getenv("MINIO_BUCKET", "BUCKET_NAME_HERE"),
        "object_prefix": os.getenv("MINIO_OBJECT_PREFIX", "flywheel/raw"),
    }


def _normalize_minio_endpoint(endpoint: str) -> tuple[str, bool]:
    parsed = urlparse(endpoint)
    if parsed.scheme:
        return parsed.netloc or parsed.path, parsed.scheme == "https"
    return endpoint, False


def _object_name(prefix: str, kind: str, sample_id: str, source_path: Path) -> str:
    suffix = source_path.suffix or (".json" if kind == "metadata" else "")
    clean_prefix = prefix.strip("/")
    if clean_prefix:
        return f"{clean_prefix}/{kind}/{sample_id}{suffix}"
    return f"{kind}/{sample_id}{suffix}"


@activity.defn
def upload_sample_to_minio(sample: dict[str, str | int]) -> dict[str, str]:
    from minio import Minio

    config = _minio_config()
    sample_id = str(sample["sample_id"])
    placeholder_values = {
        "",
        "http://SERVER_IP_HERE:9000",
        "ACCESS_KEY_HERE",
        "SECRET_KEY_HERE",
        "BUCKET_NAME_HERE",
    }
    missing = [
        name
        for name, value in config.items()
        if name != "object_prefix"
        and value in placeholder_values
    ]
    if missing:
        raise RuntimeError(
            "Set MinIO worker configuration before uploading: "
            + ", ".join(missing)
        )

    endpoint, secure = _normalize_minio_endpoint(config["endpoint"])
    client = Minio(
        endpoint,
        access_key=config["access_key"],
        secret_key=config["secret_key"],
        secure=secure,
    )

    if not client.bucket_exists(config["bucket"]):
        create_bucket = os.getenv("MINIO_CREATE_BUCKET", "false").lower() == "true"
        if not create_bucket:
            raise RuntimeError(
                f"MinIO bucket does not exist: {config['bucket']}. "
                "Set MINIO_CREATE_BUCKET=true to create it automatically."
            )
        client.make_bucket(config["bucket"])

    uploads = {}
    for kind, raw_path in (
        ("images", str(sample["image_path"])),
        ("metadata", str(sample["metadata_path"])),
    ):
        source_path = Path(raw_path)
        if not source_path.is_file():
            raise FileNotFoundError(f"Missing flywheel {kind} file: {source_path}")

        object_name = _object_name(
            config["object_prefix"],
            kind,
            sample_id,
            source_path,
        )
        content_type = (
            mimetypes.guess_type(source_path.name)[0]
            or "application/octet-stream"
        )
        client.fput_object(
            config["bucket"],
            object_name,
            str(source_path),
            content_type=content_type,
        )
        uploads[kind] = f"{config['bucket']}/{object_name}"

    return uploads


@workflow.defn
class UploadFlywheelSampleWorkflow:
    @workflow.run
    async def run(self, sample: dict[str, str | int]) -> dict[str, str]:
        return await workflow.execute_activity(
            upload_sample_to_minio,
            sample,
            start_to_close_timeout=timedelta(minutes=2),
        )


async def start_upload_workflow(
    sample: dict[str, str | int],
    temporal_address: str,
    temporal_namespace: str,
    task_queue: str,
    workflow_id_prefix: str,
) -> str:
    from temporalio.client import Client

    client = await Client.connect(
        temporal_address,
        namespace=temporal_namespace,
    )
    handle = await client.start_workflow(
        UploadFlywheelSampleWorkflow.run,
        sample,
        id=f"{workflow_id_prefix}-{sample['sample_id']}",
        task_queue=task_queue,
    )
    return handle.id


async def run_worker(
    temporal_address: str,
    temporal_namespace: str,
    task_queue: str,
) -> None:
    from temporalio.client import Client
    from temporalio.worker import Worker

    while True:
        try:
            client = await Client.connect(
                temporal_address,
                namespace=temporal_namespace,
            )
            break
        except RuntimeError as exc:
            LOGGER.warning(
                "Waiting for Temporal at %s namespace=%s: %s",
                temporal_address,
                temporal_namespace,
                exc,
            )
            await asyncio.sleep(TEMPORAL_CONNECT_RETRY_SECONDS)

    LOGGER.info(
        "Starting flywheel upload worker address=%s namespace=%s task_queue=%s",
        temporal_address,
        temporal_namespace,
        task_queue,
    )
    with ThreadPoolExecutor(max_workers=4) as activity_executor:
        worker = Worker(
            client,
            task_queue=task_queue,
            workflows=[UploadFlywheelSampleWorkflow],
            activities=[upload_sample_to_minio],
            activity_executor=activity_executor,
        )
        await worker.run()


def run_worker_from_env() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(
        run_worker(
            os.getenv("TEMPORAL_ADDRESS", "localhost:7233"),
            os.getenv("TEMPORAL_NAMESPACE", "default"),
            os.getenv("TEMPORAL_TASK_QUEUE", "flywheel-upload"),
        )
    )
