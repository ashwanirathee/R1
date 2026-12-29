#!/usr/bin/env python3
"""Upload one image from flywheel/ to a MinIO bucket.

Requires:
    pip install minio
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import sys
from pathlib import Path
from urllib.parse import urlparse


MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://10.0.0.101:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "murphy")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "murphy123")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "r1-datastore")
MINIO_OBJECT_PREFIX = os.getenv("MINIO_OBJECT_PREFIX", "flywheel-test")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


def find_first_image(directory: Path) -> Path:
    """Return the first image found in directory, sorted for repeatability."""
    images = sorted(
        path
        for path in directory.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
    )
    if not images:
        raise FileNotFoundError(f"No image files found under {directory}")
    return images[0]


def normalize_minio_endpoint(endpoint: str) -> tuple[str, bool]:
    parsed = urlparse(endpoint)
    if parsed.scheme:
        return parsed.netloc or parsed.path, parsed.scheme == "https"
    return endpoint, False


def upload_image(
    endpoint: str,
    access_key: str,
    secret_key: str,
    bucket: str,
    object_name: str,
    image_path: Path,
    create_bucket: bool,
) -> None:
    try:
        from minio import Minio
        from minio.error import S3Error
    except ImportError:
        print("Missing dependency: run `pip install minio` first.", file=sys.stderr)
        raise

    minio_endpoint, secure = normalize_minio_endpoint(endpoint)
    client = Minio(
        minio_endpoint,
        access_key=access_key,
        secret_key=secret_key,
        secure=secure,
    )

    if not client.bucket_exists(bucket):
        if not create_bucket:
            raise RuntimeError(
                f"Bucket does not exist: {bucket}. Re-run with --create-bucket to create it."
            )
        client.make_bucket(bucket)

    content_type = mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
    try:
        result = client.fput_object(
            bucket,
            object_name,
            str(image_path),
            content_type=content_type,
        )
    except S3Error:
        raise

    print(f"Upload complete: {result.bucket_name}/{result.object_name}")
    print(f"ETag: {result.etag}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--flywheel-dir",
        type=Path,
        default=Path("flywheel"),
        help="Directory to search for one image. Default: flywheel",
    )
    parser.add_argument(
        "--image",
        type=Path,
        help="Specific image to upload. If omitted, the first image under flywheel/ is used.",
    )
    parser.add_argument(
        "--endpoint",
        default=MINIO_ENDPOINT,
        help="MinIO endpoint, for example http://10.0.0.101:9000.",
    )
    parser.add_argument("--access-key", default=MINIO_ACCESS_KEY, help="MinIO access key.")
    parser.add_argument("--secret-key", default=MINIO_SECRET_KEY, help="MinIO secret key.")
    parser.add_argument("--bucket", default=MINIO_BUCKET, help="MinIO bucket name.")
    parser.add_argument(
        "--object-prefix",
        default=MINIO_OBJECT_PREFIX,
        help="Prefix/folder to use for the uploaded object.",
    )
    parser.add_argument(
        "--object-name",
        help="Full MinIO object name. If omitted, object-prefix/image-name is used.",
    )
    parser.add_argument(
        "--create-bucket",
        action="store_true",
        help="Create the bucket if it does not already exist.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the selected image and MinIO target without sending the upload.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    image_path = args.image or find_first_image(args.flywheel_dir)

    if not image_path.is_file():
        print(f"Image does not exist: {image_path}", file=sys.stderr)
        return 1

    object_name = args.object_name or f"{args.object_prefix.strip('/')}/{image_path.name}"

    print(f"Selected image: {image_path}")
    print(f"MinIO endpoint: {args.endpoint}")
    print(f"MinIO target: {args.bucket}/{object_name}")

    if args.dry_run:
        return 0

    missing_placeholders = [
        value
        for value in (args.endpoint, args.access_key, args.secret_key, args.bucket)
        if value
        in {
            "http://SERVER_IP_HERE:9000",
            "SERVER_IP_HERE:9000",
            "ACCESS_KEY_HERE",
            "SECRET_KEY_HERE",
            "BUCKET_NAME_HERE",
        }
    ]
    if missing_placeholders:
        print(
            "Set the MinIO endpoint, access key, secret key, and bucket before uploading.",
            file=sys.stderr,
        )
        return 1

    try:
        upload_image(
            args.endpoint,
            args.access_key,
            args.secret_key,
            args.bucket,
            object_name,
            image_path,
            args.create_bucket,
        )
    except Exception as exc:
        print(f"Upload failed: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
