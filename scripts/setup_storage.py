"""
Create the media bucket and its access policy (Phase 6). Safe to run again.

    python -m scripts.setup_storage

Development storage (RustFS, S3-compatible) runs in Docker:

    colima start --cpu 4 --memory 6
    docker run -d --name connecthub-storage --restart unless-stopped \\
      -p 9000:9000 -p 9001:9001 \\
      -e RUSTFS_ACCESS_KEY=<S3_ACCESS_KEY> -e RUSTFS_SECRET_KEY=<S3_SECRET_KEY> \\
      -e RUSTFS_CONSOLE_ENABLE=true -v connecthub-storage-data:/data rustfs/rustfs:1.0.7

(Why RustFS and not MinIO: in 2025 MinIO stopped publishing community
images; Docker Hub and quay.io refused the pull. RustFS is maintained,
Apache-licensed and speaks the same S3 API; nothing in the app is RustFS-
specific, see app/core/storage.py.) Console: http://localhost:9001.
"""

from app.core.storage import S3Storage


def main() -> None:
    print(S3Storage().ensure_bucket())


if __name__ == "__main__":
    main()
