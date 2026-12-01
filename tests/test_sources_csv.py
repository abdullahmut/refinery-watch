import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES_CSV_SHA256 = "6e29e6d3b122cdc88c7c2fd7e8853d44e5122a68925a1babedf72e99fcfda383"


def test_sources_csv_matches_pinned_hash() -> None:
    raw = (ROOT / "data" / "sources.csv").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(raw).hexdigest() == SOURCES_CSV_SHA256, (
        "data/sources.csv changed: review the edit, then update SOURCES_CSV_SHA256"
    )
