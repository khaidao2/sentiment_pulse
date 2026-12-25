"""Copies product images into MinIO (S3) and returns their s3:// URI.

An image already stored is not downloaded again: the object name includes a
hash of the image URL, so a changed image gets a new object. A failure to
download returns None and costs one image. A failure to STORE raises: with
MinIO down or the credentials wrong, every image would fail the same way.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time

from curl_cffi import requests as cffi
from minio import Minio
from minio.error import S3Error

from api_crawler.shared.ports.image_store import IImageStore

_LOG = logging.getLogger(__name__)
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/avif", "image/gif"}
MAX_BYTES = 5_000_000


class MinioImageStore(IImageStore):
    def __init__(self, endpoint: str, access_key: str, secret_key: str, bucket: str, prefix: str,
                 delay: float = 0.2, client=None, session=None, sleep=time.sleep) -> None:
        self._client = client or Minio(
            endpoint.split("://", 1)[-1].rstrip("/"),
            access_key=access_key,
            secret_key=secret_key,
            secure=endpoint.startswith("https://"),
        )
        self._session = session or cffi.Session(impersonate="chrome")
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._delay = delay
        self._sleep = sleep

    def archive(self, url: str, name: str) -> str | None:
        key = f"{self._prefix}/{name}-{hashlib.sha256(url.encode()).hexdigest()[:12]}"
        uri = f"s3://{self._bucket}/{key}"
        if self._exists(key):
            return uri
        self._sleep(self._delay)
        try:
            resp = self._session.get(url, timeout=20)
        except Exception as exc:  # curl_cffi raises its own error types
            _LOG.warning("image skipped | url=%s | %s", url, exc)
            return None
        kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if resp.status_code != 200 or kind not in _IMAGE_TYPES or not 0 < len(resp.content) <= MAX_BYTES:
            _LOG.warning("image skipped | url=%s | HTTP %s %s %d bytes",
                         url, resp.status_code, kind, len(resp.content))
            return None
        self._client.put_object(self._bucket, key, io.BytesIO(resp.content),
                                length=len(resp.content), content_type=kind)
        return uri

    def _exists(self, key: str) -> bool:
        try:
            self._client.stat_object(self._bucket, key)
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject"):
                return False
            raise
        return True
