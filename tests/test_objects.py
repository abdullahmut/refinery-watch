from pathlib import Path
from typing import BinaryIO

import pytest
from minio.error import S3Error, ServerError
from tests.sources.helpers import FakeStore

from refinery_watch import objects
from refinery_watch.config import ObjectStoreSettings
from refinery_watch.objects import ObjectStoreError, RawReader, RawStore, S3RawStore

SECRET = "secret-value-xyz"  # noqa: S105


def settings(endpoint: str = "https://store.example.com") -> ObjectStoreSettings:
    return ObjectStoreSettings(
        endpoint_url=endpoint,
        region="test-1",
        bucket_raw="rw-raw-test",
        access_key="access-id",
        secret_key=SECRET,
    )


class StubResponse:
    def __init__(self, data: bytes, error: Exception | None = None) -> None:
        self.data = data
        self.error = error
        self.closed = False
        self.released = False

    def read(self) -> bytes:
        if self.error is not None:
            raise self.error
        return self.data

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


class StubClient:
    def __init__(
        self, error: Exception | None = None, response: StubResponse | None = None
    ) -> None:
        self.calls: list[tuple[str, str, bytes, int, str]] = []
        self.gets: list[tuple[str, str]] = []
        self.error = error
        self.response = response or StubResponse(b"<p>stored</p>")

    def get_object(self, bucket_name: str, object_name: str) -> StubResponse:
        self.gets.append((bucket_name, object_name))
        if self.error is not None:
            raise self.error
        return self.response

    def put_object(
        self, bucket_name: str, object_name: str, data: BinaryIO, length: int, content_type: str
    ) -> object:
        if self.error is not None:
            raise self.error
        self.calls.append((bucket_name, object_name, data.read(), length, content_type))
        return object()


def test_put_calls_the_client_once_with_bucket_from_settings() -> None:
    client = StubClient()
    S3RawStore(settings(), client).put("raw/hp_news/2026/11/10/ab.html", b"<p>hi</p>", "text/html")
    assert client.calls == [
        ("rw-raw-test", "raw/hp_news/2026/11/10/ab.html", b"<p>hi</p>", 9, "text/html")
    ]


def test_key_without_prefix_is_refused_before_any_call() -> None:
    client = StubClient()
    with pytest.raises(ValueError, match="raw/"):
        S3RawStore(settings(), client).put("hp_news/x.html", b"x", "text/html")
    assert client.calls == []


def test_client_error_becomes_object_store_error_without_secrets() -> None:
    client = StubClient(ServerError(f"boom {SECRET} https://store.example.com/?X-Amz=1", 500))
    with pytest.raises(ObjectStoreError) as info:
        S3RawStore(settings(), client).put("raw/a/b.html", b"x", "text/html")
    text = str(info.value) + repr(info.value)
    assert SECRET not in text
    assert "X-Amz" not in text
    assert "raw/a/b.html" in text
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_os_error_is_wrapped_too() -> None:
    client = StubClient(ConnectionResetError("reset"))
    with pytest.raises(ObjectStoreError, match="ConnectionResetError"):
        S3RawStore(settings(), client).put("raw/a/b.html", b"x", "text/html")


def test_constructor_passes_region_and_tls_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class FakeMinio:
        def __init__(self, *args: object, **kwargs: object) -> None:
            seen.append((args, kwargs))

        def put_object(
            self, bucket_name: str, object_name: str, data: BinaryIO, length: int, content_type: str
        ) -> object:
            return object()

    monkeypatch.setattr(objects, "Minio", FakeMinio)
    S3RawStore(settings())
    S3RawStore(settings("http://10.110.0.2:9000"))
    assert seen[0] == (
        ("store.example.com",),
        {"access_key": "access-id", "secret_key": SECRET, "secure": True, "region": "test-1"},
    )
    assert seen[1][0] == ("10.110.0.2:9000",)
    assert seen[1][1]["secure"] is False
    assert seen[1][1]["region"] == "test-1"


STORED_KEY = "raw/hp_news/2026/11/10/" + "ab" * 32 + ".html"


def test_get_reads_the_stored_key_once_and_releases_the_response() -> None:
    client = StubClient()
    data = S3RawStore(settings(), client).get(STORED_KEY)
    assert data == b"<p>stored</p>"
    assert client.gets == [("rw-raw-test", STORED_KEY)]
    assert client.response.closed
    assert client.response.released


def test_get_key_without_prefix_is_refused_before_any_call() -> None:
    client = StubClient()
    with pytest.raises(ValueError, match="raw/"):
        S3RawStore(settings(), client).get("hp_news/2026/11/10/x.html")
    assert client.gets == []


def test_get_client_error_becomes_object_store_error_without_secrets() -> None:
    client = StubClient(ServerError(f"boom {SECRET} https://store.example.com/?X-Amz=1", 500))
    with pytest.raises(ObjectStoreError) as info:
        S3RawStore(settings(), client).get(STORED_KEY)
    text = str(info.value) + repr(info.value)
    assert SECRET not in text
    assert "X-Amz" not in text
    assert STORED_KEY in text
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_get_missing_object_has_code_no_such_key() -> None:
    error = S3Error(
        None,  # type: ignore[arg-type]
        "NoSuchKey",
        "The specified key does not exist.",
        STORED_KEY,
        "req-1",
        "host-1",
    )
    client = StubClient(error)
    with pytest.raises(ObjectStoreError) as info:
        S3RawStore(settings(), client).get(STORED_KEY)
    assert info.value.code == "NoSuchKey"
    assert info.value.__context__ is None


def test_get_releases_the_response_when_read_fails() -> None:
    response = StubResponse(b"", ConnectionResetError("reset"))
    client = StubClient(response=response)
    with pytest.raises(ObjectStoreError, match="ConnectionResetError"):
        S3RawStore(settings(), client).get(STORED_KEY)
    assert response.closed
    assert response.released


def test_fake_store_reads_back_what_it_stored() -> None:
    store = FakeStore()
    store.put(STORED_KEY, b"body", "text/html")
    assert store.get(STORED_KEY) == b"body"
    with pytest.raises(ObjectStoreError) as info:
        store.get("raw/none.html")
    assert info.value.code == "NoSuchKey"


def test_both_stores_are_writers_and_readers() -> None:
    stores: list[tuple[RawStore, RawReader]] = [
        (FakeStore(), FakeStore()),
        (S3RawStore(settings(), StubClient()), S3RawStore(settings(), StubClient())),
    ]
    assert len(stores) == 2


def test_extraction_code_names_no_minio_setting() -> None:
    src = Path(objects.__file__).resolve().parent
    found = [
        str(path)
        for folder in ("extract", "llm")
        for path in (src / folder).rglob("*.py")
        if "minio_" in path.read_text(encoding="utf-8").lower()
    ]
    assert found == []
