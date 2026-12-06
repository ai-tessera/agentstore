"""Storage factory: config-driven storage backend selection

Forked from cognee/infrastructure/files/storage/get_file_storage.py (Apache 2.0)
Adapted: uses AgentStore's own config, independent of the Cognee config system.
"""

from .storage import Storage


def get_file_storage(
    storage_path: str,
    backend: str = "local",
    endpoint_url: str | None = None,
    region: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
    s3_metrics=None,
) -> Storage:
    """Create a storage instance by backend type

    Args:
        storage_path: storage path (local directory or s3://bucket/prefix)
        backend: "local" or "s3"
        endpoint_url: S3-compatible endpoint (s3 mode only)
        region: region (s3 mode only)
        access_key: access key (s3 mode only)
        secret_key: secret key (s3 mode only)
    """
    if backend == "s3" or storage_path.startswith("s3://"):
        from .S3FileStorage import S3FileStorage

        return S3FileStorage(
            storage_path,
            endpoint_url=endpoint_url,
            region=region,
            access_key=access_key,
            secret_key=secret_key,
            s3_metrics=s3_metrics,
        )
    else:
        from .LocalFileStorage import LocalFileStorage

        return LocalFileStorage(storage_path)
