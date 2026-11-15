"""Raw document storage on any S3 endpoint, through the minio client."""

from io import BytesIO
from typing import BinaryIO, Final, Protocol

import urllib3
from minio import Minio
from minio.error import MinioException

from refinery_watch.config import ObjectStoreSettings

KEY_PREFIX: Final = "raw/"


class ObjectStoreError(RuntimeError):
    """The store refused or lost a request. The text holds the key and an error code only."""

    def __init__(self, key: str, code: str) -> None:
        self.key = key
        self.code = code
        super().__init__(f"object store error key={key} code={code}")


class RawStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> None: ...


class RawReader(Protocol):
    def get(self, key: str) -> bytes: ...


class PutClient(Protocol):
    """The part of the minio client used here."""

    def put_object(
        self, bucket_name: str, object_name: str, data: BinaryIO, length: int, content_type: str
    ) -> object: ...


class GetResponse(Protocol):
    """The part of urllib3's response used here."""

    def read(self) -> bytes: ...
    def close(self) -> None: ...
    def release_conn(self) -> None: ...


class GetClient(Protocol):
    def get_object(self, bucket_name: str, object_name: str) -> GetResponse: ...


class StoreClient(PutClient, GetClient, Protocol): ...


def _require_prefix(key: str) -> None:
    if not key.startswith(KEY_PREFIX):
        raise ValueError(f"object key must start with {KEY_PREFIX}")


def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)


class S3RawStore:
    def __init__(self, settings: ObjectStoreSettings, client: StoreClient | None = None) -> None:
        self._settings = settings
        self._client: StoreClient = client or Minio(
            settings.host,
            access_key=settings.access_key,
            secret_key=settings.secret_key,
            secure=settings.secure,
            region=settings.region,
        )

    def put(self, key: str, data: bytes, content_type: str) -> None:
        _require_prefix(key)
        code: str | None = None
        try:
            self._client.put_object(
                self._settings.bucket_raw, key, BytesIO(data), len(data), content_type
            )
        except (MinioException, urllib3.exceptions.HTTPError, OSError) as exc:
            code = _error_code(exc)
        # Raised outside the except block so the client error, which can hold URLs, is not chained.
        if code is not None:
            raise ObjectStoreError(key, code)

    def get(self, key: str) -> bytes:
        """Reads one object by its full stored key. Adds no prefix and builds no key."""
        _require_prefix(key)
        code: str | None = None
        data = b""
        try:
            response = self._client.get_object(self._settings.bucket_raw, key)
            try:
                data = response.read()
            finally:
                response.close()
                response.release_conn()
        except (MinioException, urllib3.exceptions.HTTPError, OSError) as exc:
            code = _error_code(exc)
        # Raised outside the except block so the client error, which can hold URLs, is not chained.
        if code is not None:
            raise ObjectStoreError(key, code)
        return data
