def test_empty_batch() -> None:
    assert sum([]) == 0


def test_nonempty_batch() -> None:
    assert sum([2, 3]) == 5
