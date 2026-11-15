from decimal import Decimal

import pytest

from refinery_watch.llm.spend import cap_allows

CAP = Decimal("1.50")


@pytest.mark.parametrize(
    ("spent", "estimate", "allowed"),
    [
        ("1.48", "0.02", True),
        ("1.48", "0.020001", False),
        ("1.50", "0.000001", False),
        ("1.51", "0", False),
        ("1.51", "0.01", False),
        ("0", "1.50", True),
        ("0", "1.500001", False),
    ],
)
def test_cap_boundary(spent: str, estimate: str, allowed: bool) -> None:
    assert cap_allows(Decimal(spent), Decimal(estimate), CAP) is allowed
