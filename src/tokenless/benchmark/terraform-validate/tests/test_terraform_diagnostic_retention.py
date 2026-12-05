import runpy
from pathlib import Path

import pytest


diagnostic_retention = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "bench.py")
)["diagnostic_retention"]

HEADER = "Error: Unsupported region\n\n"
LOCATION = '  on main.tf line 1, in output "region":\n'
EXCERPT = "   1: value = var.region\n"
DETAIL = "Select a region from the supported list."
DIAGNOSTIC = {
    "severity": "error",
    "summary": "Unsupported region",
    "detail": DETAIL,
    "range": {"filename": "main.tf", "start": {"line": 1}},
}


@pytest.mark.parametrize(
    "excerpt",
    [
        f"   1: value = var.region # {DETAIL}\n",
        f"{EXCERPT}    ├────\n    │ {DETAIL}\n",
    ],
)
def test_diagnostic_detail_must_be_present_outside_source_excerpt(excerpt: str) -> None:
    assert diagnostic_retention(HEADER + LOCATION + excerpt, [DIAGNOSTIC]) == 0


@pytest.mark.parametrize(
    "source_section",
    [
        LOCATION + EXCERPT + "\n",
        LOCATION + EXCERPT,
        LOCATION,
        "  on main.tf line 1:\n  (source code not available)\n\n",
        '  with module.test,\n' + LOCATION + EXCERPT + "\n",
    ],
)
def test_wrapped_explanation_retains_diagnostic(source_section: str) -> None:
    text = HEADER + source_section + "Select a region from\nthe supported list.\n"
    assert diagnostic_retention(text, [DIAGNOSTIC]) == 1


def test_diagnostic_without_source_range() -> None:
    no_range = {**DIAGNOSTIC, "range": None}
    assert diagnostic_retention(HEADER + DETAIL, [no_range]) == 1


def test_repeated_diagnostics_count_by_occurrence() -> None:
    text = HEADER + LOCATION + EXCERPT + "\n" + DETAIL + "\n\n"
    expected = [DIAGNOSTIC, DIAGNOSTIC]
    assert diagnostic_retention(text, expected) == 1
    assert diagnostic_retention((text * 2).replace("\n", "\r\n"), expected) == 2
