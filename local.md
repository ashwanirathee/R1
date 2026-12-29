murphy@raspberrypi:~/Documents/r1 $ python -m venv .venv
murphy@raspberrypi:~/Documents/r1 $ source .venv/bin/activate
(.venv) murphy@raspberrypi:~/Documents/r1 $ pip install minio

  TEMPORAL_ADDRESS=host.docker.internal:7233 \
  MINIO_ENDPOINT=http://10.0.0.101:9000 \
  MINIO_ACCESS_KEY=murphy \
  MINIO_SECRET_KEY=murphy123 \
  MINIO_BUCKET=r1-datastore \
  ros2 run r1 flywheel_upload_worker

