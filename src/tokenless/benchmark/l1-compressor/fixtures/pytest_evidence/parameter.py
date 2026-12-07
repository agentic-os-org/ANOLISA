import pytest


@pytest.mark.parametrize("units", [2, 3], ids=["pair", "triple"])
def test_pack_total(units: int) -> None:
    actual = units * 7
    assert actual == 14
