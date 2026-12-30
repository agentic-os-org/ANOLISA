"""Regression test: _valid_classification rejects unhashable category values without TypeError."""

from __future__ import annotations

import generate_trial_reports as gtr


def test_valid_classification_rejects_unhashable_categories() -> None:
    for bad_category in (["tool_failure"], {"name": "tool_failure"}, None, 123):
        assert gtr._valid_classification(
            {"category": bad_category, "key_reason_zh": "some reason"}
        ) is False


def test_valid_classification_accepts_known_string_category() -> None:
    valid_cat = next(iter(gtr.FAILURE_CATEGORIES))
    assert gtr._valid_classification(
        {"category": valid_cat, "key_reason_zh": "valid failure reason"}
    ) is True
