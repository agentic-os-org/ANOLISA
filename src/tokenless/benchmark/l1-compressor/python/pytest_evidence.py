"""Evidence obligations for the four single-module pytest corpus cases."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Diagnostic:
    name: str
    reason: str
    setup: bool = False


CASES: dict[str, tuple[Diagnostic, ...]] = {
    "parameter": (Diagnostic("test_pack_total[triple]", "assert 21 == 14"),),
    "setup": (
        Diagnostic("test_load_catalog", r"LookupError: catalog revision missing", True),
    ),
    "independent": (
        Diagnostic("test_load_manifest", r"ValueError: manifest schema mismatch"),
        Diagnostic("test_allocate_slot", r"RuntimeError: slot capacity exhausted"),
    ),
    "passing": (),
}

HEADER = re.compile(r"^_{2,}\s+(.+?)\s+_{2,}$|^(?:FAILED|ERROR)\s+(.+)$|^\d+\.\s+(.+)$")
NODE_END = r"(?![\w\[]|::)"
NODE_RECORD = re.compile(r"^(?:[-*|]\s*)?(?:\[(?:FAIL|ERROR)\]\s*)?test_case\.py::")


def score(case: str, text: str) -> dict[str, bool]:
    diagnostics = CASES[case]
    if not diagnostics:
        return {
            "2 passed": bool(re.search(r"\b2 passed\b", text)),
            "no failure or error": not re.search(
                r"(?im)^\s*(?:FAILED|ERROR)\b|\[(?:FAIL|ERROR)\]|"
                r"\b[1-9]\d* (?:failed|errors?)\b|\bFAILURES\b",
                text,
            ),
        }

    records: dict[str, list[str]] = {item.name: [] for item in diagnostics}
    owner = None
    for line in text.splitlines():
        stripped = line.strip()
        header = HEADER.match(stripped)
        if header:
            title = next(value for value in header.groups() if value)
            identity = title.partition(" - ")[0]
            owner = next(
                (
                    name
                    for name in records
                    if re.search(r"(?<!\w)" + re.escape(name) + NODE_END, identity)
                ),
                None,
            )
        elif prefix := NODE_RECORD.match(stripped):
            identity = stripped[prefix.end() :]
            owner = next(
                (
                    name
                    for name in records
                    if re.match(re.escape(name) + NODE_END, identity)
                ),
                None,
            )
        elif stripped.startswith("==="):
            owner = None
        if owner is not None:
            records[owner].append(line)

    checks = {}
    for item in diagnostics:
        node = f"test_case.py::{item.name}"
        details = "\n".join(records[item.name])
        checks[f"{node}: full node ID"] = bool(
            re.search(r"(?<![\w./\\:])" + re.escape(node) + NODE_END, text)
        )
        reason = re.compile(r"(?<!\w)" + re.escape(item.reason) + r"\b")
        checks[f"{node}: reason present anywhere: {item.reason}"] = bool(
            reason.search(text)
        )
        if len(diagnostics) > 1:
            checks[f"{node}: attributed reason: {item.reason}"] = bool(
                reason.search(details)
            )
        if item.setup:
            checks[f"{node}: setup phase"] = bool(
                re.search(r"\b(?:at|during) setup\b", details, re.I)
            )
            checks[f"{node}: no conflicting failure label"] = not re.search(
                r"(?m)^\s*(?:FAILED\s+|(?:\d+\.\s+)?\[FAIL\])"
                rf"|{re.escape(node)}\s+FAILED\b",
                details,
            )
    return checks
