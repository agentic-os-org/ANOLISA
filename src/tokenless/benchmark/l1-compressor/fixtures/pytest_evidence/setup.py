import pytest


@pytest.fixture
def catalog() -> str:
    raise LookupError("catalog revision missing")


def test_load_catalog(catalog: str) -> None:
    assert catalog
