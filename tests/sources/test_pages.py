import httpx
from tests.sources.helpers import make_fetcher

from refinery_watch.sources.pages import fetch_page

PAGE = b"<html><body><p>Testville\x92s crude unit shut on Thursday.</p></body></html>"


def test_fetch_page_records_the_header_codec() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=PAGE, headers={"content-type": "text/html; charset=windows-1252"}
        )

    fetcher, _, _ = make_fetcher(handler)
    fetched = fetch_page(fetcher, "https://news.example.com/a")
    assert fetched is not None
    assert fetched.charset == "cp1252"
    assert "Testville" + chr(0x2019) + "s" in fetched.page.text
