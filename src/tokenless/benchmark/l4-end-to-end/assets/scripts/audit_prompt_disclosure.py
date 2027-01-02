#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Audit how much of each gold patch the guided prompt discloses.

This runs on a benchmark host, not in CI, because it needs two inputs that are
deliberately absent from this repository: the per-instance prompt corpus (passed
to the runner via ``--prompts-dir``) and the SWE-bench_Lite gold patches (read
offline from the local HuggingFace cache). It lets the report quote a
first-party disclosure rate for the corpus a campaign actually consumed, instead
of borrowing a rate from an unrelated earlier corpus.

Disclosure is measured two independent ways because either alone misleads:

- ``names_any_gold_file`` -- does the prompt mention a file the gold patch edits.
  Coarse but unambiguous; a prompt can name the file without giving the fix.
- ``added_line_hit_ratio`` -- of the gold patch's added code lines, the fraction
  found verbatim (whitespace-normalised, trivial lines dropped) in the prompt.
  This is the "did the prompt hand over the fix itself" signal.

Both are reported per instance and summarised; neither is collapsed into a single
"grade", and no L0-L3 level scheme is used -- that vocabulary collided with the
repository's L1-L4 benchmark layers and is intentionally gone.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import re
import statistics as st
import sys
from typing import cast


def _read(path):
    """Read a UTF-8 text file, tolerating stray bytes in the corpus."""
    with open(path, encoding="utf-8", errors="ignore") as fh:
        return fh.read()


def added_lines(patch):
    """Added code lines of a unified diff, excluding trivia.

    Treat ``+++`` as a file header only outside a known new-side range.

    Whitespace is collapsed so indentation differences between patch and prompt
    cannot hide a match, and lines with fewer than four non-space characters
    (closing braces, lone keywords) are dropped: they match by coincidence, not
    by disclosure, and would inflate the hit ratio.
    """
    out = []
    remaining = 0
    for ln in patch.split("\n"):
        ln = ln.rstrip("\r")
        # Only context and additions consume the hunk's new-file range.
        # Inside that range even "+++ path" can be an added expression.
        if ln.startswith("@@"):
            header = re.match(r"@@ -\d+(?:,\d+)? \+\d+(?:,(\d+))? @@", ln)
            # Unknown or combined headers cannot establish a single range.
            remaining = int(header.group(1) or 1) if header else 0
        elif ln.startswith("diff --git "):
            remaining = 0
        # Some patch producers strip the space on empty context lines.
        elif remaining and (not ln or ln.startswith((" ", "+"))):
            remaining -= 1
        elif ln.startswith("+++"):
            continue
        if ln.startswith("+"):
            body = re.sub(r"\s+", " ", ln[1:].strip())
            if len(body.replace(" ", "")) >= 4:
                out.append(body)
    return out


def _quoted_header_source(header: str) -> str | None:
    """Git can C-quote either side of a rename independently."""
    quoted = r'(?:[^"\\]|\\(?:["\\abfnrtv]|[0-3][0-7]{2}))+'
    match = re.fullmatch(
        rf'diff --git (?:"a/(?P<escaped>{quoted})"|a/(?P<plain>[^"]+)) '
        rf'(?:"b/{quoted}"|b/[^"]+)',
        header,
    )
    if not match:
        return None
    if match["plain"] is not None:
        return match["plain"]
    try:
        # Octal escapes represent individual bytes of the UTF-8 path.
        raw, _ = codecs.escape_decode(match["escaped"].encode("utf-8"))
        return cast(bytes, raw).decode("utf-8")
    except UnicodeError:
        return None


def gold_files(patch):
    """Paths the gold patch modifies, from its ``diff --git a/... b/...`` headers."""
    files = set()
    lines = patch.split("\n")
    for index, line in enumerate(lines):
        if not line.startswith("diff --git "):
            continue
        header = line.rstrip("\r")
        if '"' in header:
            source = _quoted_header_source(header)
            if source is not None:
                files.add(source)
            continue
        # For ambiguous unquoted rename headers, Git's adjacent extended
        # header records the exact endpoints. Require both names to reproduce
        # the complete header; do not borrow metadata from another file/hunk.
        metadata_start = index + 1
        if (
            metadata_start + 1 < len(lines)
            and re.fullmatch(r"old mode [0-7]{6}", lines[metadata_start].rstrip("\r"))
            and re.fullmatch(r"new mode [0-7]{6}", lines[metadata_start + 1].rstrip("\r"))
        ):
            metadata_start += 2
        if header.count(" b/") > 1 and metadata_start + 2 < len(lines):
            similarity, rename_from, rename_to = (
                value.rstrip("\r") for value in lines[metadata_start:metadata_start + 3]
            )
            if (
                re.fullmatch(r"similarity index (?:100|[0-9]{1,2})%", similarity)
                and rename_from.startswith("rename from ")
                and rename_to.startswith("rename to ")
            ):
                source = rename_from[len("rename from "):]
                target = rename_to[len("rename to "):]
                if (
                    source and target and source != target
                    and not any(c in header for c in "\t\r")
                    and header == f"diff --git a/{source} b/{target}"
                ):
                    files.add(source)
                    continue
        # Git leaves spaces unquoted, including the apparent " b/" separator.
        match = re.fullmatch(r"diff --git a/(.+) b/\1", header)
        if match:
            files.add(match.group(1))
            continue
        # Git also leaves spaces in renamed paths unquoted. Accept distinct
        # paths only when the header has one unambiguous separator; otherwise
        # do not guess which " b/" belongs to a filename. Keep the source path.
        prefix = "diff --git a/"
        if header.startswith(prefix) and header.count(" b/") == 1:
            source, target = header[len(prefix):].split(" b/", 1)
            if source and target and not any(c in header for c in "\t\r"):
                files.add(source)
    return files


_TOKEN_STOP_CHARS = set(" \t\r\n\"'`()[]{}<>,;=:")
_QUOTE_CHARS = ("\"", "'", "`")
_ABS_OR_DOT_PREFIX_RE = re.compile(r"^(?:/|~[/\\]|\.[/\\])")
_QUOTED_ROOT_PREFIX_RE = re.compile(r"^(?:/|~[/\\]|\.[/\\]|[A-Za-z]:[/\\])")
# Headers can appear in prose or Markdown lists. A leading sign in
# "+diff --git" means the header itself is hunk content.
_DIFF_HEADER_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\+-])(diff --git|---|\+\+\+) [ab]/"
)
# A sign inside a line can belong to a filename (docs/example -patch.md).
_DIFF_PREFIX_RE = re.compile(r"^[ \t>]*[-+](?=\S)", re.MULTILINE)
_PATH_CONT_CHAR_RE = re.compile(r"[A-Za-z0-9_./\\-]")
_BASENAME_LEFT_CONT_RE = re.compile(r"[A-Za-z0-9_.-]")


def _normalize_prompt_for_paths(prompt: str) -> str:
    """Strip diff path prefixes and line markers before folding whitespace."""
    text = _DIFF_HEADER_RE.sub(r"\1 ", prompt)
    return re.sub(r"\s+", " ", _DIFF_PREFIX_RE.sub("", text))


def _has_checkout_root_prefix(text: str, match_start: int) -> bool:
    """Return True when a slash before *match_start* starts an absolute or ``./`` path."""
    idx = match_start - 1
    while idx >= 0 and text[idx] not in _TOKEN_STOP_CHARS:
        idx -= 1
    prefix = text[idx + 1 : match_start]
    # Matches POSIX absolute paths (/work/...), home/dot-relative paths (~/..., ./...),
    # forward-slash drive paths (C:/... where ':' stops the scan), and URLs (https://...).
    if _ABS_OR_DOT_PREFIX_RE.match(prefix):
        return True
    # Also accept quoted absolute/checkout-root paths whose parent directory contains spaces
    # (for example, "/my work/src/parser.py") without risking false positives across unquoted prose.
    for quote in _QUOTE_CHARS:
        open_idx = text.rfind(quote, 0, match_start)
        if open_idx == -1:
            continue
        if text[:open_idx].count(quote) % 2 != 0:
            continue
        quoted_prefix = text[open_idx + 1 : match_start]
        if _QUOTED_ROOT_PREFIX_RE.match(quoted_prefix):
            return True
    return False


def _mentions_path(text: str, path: str, *, full_path: bool = True) -> bool:
    """Match a repository path or basename on case-sensitive path-token boundaries.

    Trailing periods count when they end a sentence or start an ellipsis
    (``See src/parser.py.``), not when they continue the filename
    (``src/parser.py.bak``). ASCII identifier/path continuation characters form
    boundaries so CJK-adjacent paths (``请检查src/parser.py的实现``) still match.
    When ``full_path`` is True, a preceding ``/`` or ``\\`` is accepted only if
    the enclosing path token starts with ``/``, ``~/``, ``./``, a forward-slash
    drive prefix (``C:/``), a URL scheme (``https://...``), or a quoted
    checkout-root path, so deeper relative paths like ``other/src/parser.py``
    or ``vendor/setup.py`` count only as basename-only hits.
    """
    if not path:
        return False
    pattern = re.compile(
        rf"{re.escape(path)}(?![A-Za-z0-9_/\\-]|\.(?=[A-Za-z0-9_/\\-]))"
    )
    for match in pattern.finditer(text):
        start = match.start()
        if start == 0:
            return True
        prev = text[start - 1]
        if full_path:
            if not _PATH_CONT_CHAR_RE.match(prev):
                return True
            if prev in ("/", "\\") and _has_checkout_root_prefix(text, start):
                return True
        elif not _BASENAME_LEFT_CONT_RE.match(prev):
            return True
    return False


def bucket(ratios):
    """Distribute hit ratios into fixed disclosure bands for the summary table."""
    b = {"0%": 0, "1-25%": 0, "25-50%": 0, "50-75%": 0, "75-100%": 0}
    for r in ratios:
        pct = r * 100
        if pct == 0:
            b["0%"] += 1
        elif pct < 25:
            b["1-25%"] += 1
        elif pct < 50:
            b["25-50%"] += 1
        elif pct < 75:
            b["50-75%"] += 1
        else:
            b["75-100%"] += 1
    return b


def summarise(subset, label):
    """Aggregate one instance subset into the disclosure figures §4 cites."""
    with_lines = [r for r in subset if r["gold_added_lines"]]
    tot_add = sum(r["gold_added_lines"] for r in with_lines)
    tot_hit = sum(r["gold_added_lines_in_prompt"] for r in with_lines)
    ratios = sorted(r["added_line_hit_ratio"] for r in with_lines)
    return {
        "label": label,
        "instances": len(subset),
        "names_any_gold_file": sum(1 for r in subset if r["names_any_gold_file"]),
        "gold_added_lines_total": tot_add,
        "gold_added_lines_in_prompt_total": tot_hit,
        "disclosed_pct_overall": round(tot_hit / tot_add * 100, 1) if tot_add else None,
        "median_added_line_hit_ratio": round(st.median(ratios), 4) if ratios else None,
        "hit_ratio_buckets": bucket(ratios),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    # Default to the deployed workspace layout. The shard list is installed by
    # remote_fleet.sh as $L4_REMOTE_WORK/l4_instances.txt; the old
    # /root/l4/n48-all.txt default did not exist on the host, so the plain
    # invocation crashed on a missing file.
    work = os.environ.get("L4_REMOTE_WORK", "/root/l4")
    ap.add_argument("--prompts", default=f"{work}/prompts",
                    help="directory of per-instance prompt files (one per instance_id)")
    ap.add_argument("--instances", default=f"{work}/l4_instances.txt",
                    help="file listing the measured instance shard, one id per line")
    # 与 runner/evaluation/preflight 使用同一份数据缓存，默认离线审计不另拉旧组织副本。
    ap.add_argument("--dataset", default="SWE-bench/SWE-bench_Lite")
    ap.add_argument("--out", default="-", help="output path, or - for stdout")
    args = ap.parse_args()

    os.environ.setdefault("HF_DATASETS_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from datasets import load_dataset

    sel = {x.strip() for x in _read(args.instances).splitlines() if x.strip()}
    if not sel:
        sys.exit(f"no instance ids in {args.instances}; nothing to audit")
    ds = load_dataset(args.dataset, split="test")
    gold = {r["instance_id"]: r["patch"] for r in ds}

    rows = []
    for iid in sorted(os.listdir(args.prompts)):
        pf = os.path.join(args.prompts, iid)
        if not os.path.isfile(pf) or iid not in gold:
            continue
        prompt = _read(pf)
        norm = re.sub(r"\s+", " ", prompt)
        adds = added_lines(gold[iid])
        hit = sum(1 for a in adds if a in norm)
        files = gold_files(gold[iid])
        path_norm = _normalize_prompt_for_paths(prompt)
        # Count a full-path match and a basename-only match separately. A common
        # basename (__init__.py, setup.py, conftest.py, test_*.py) appears in
        # almost any prompt, so folding basename hits into the headline count
        # systematically overstates disclosure. gold_files_named is therefore the
        # strict full-path count; looser basename-only hits are reported beside
        # it rather than inflating it.
        named_by_path = sum(1 for f in files if _mentions_path(path_norm, f))
        named_by_basename = sum(
            1
            for f in files
            if not _mentions_path(path_norm, f)
            and _mentions_path(path_norm, os.path.basename(f), full_path=False)
        )
        rows.append({
            "instance_id": iid,
            "in_shard": iid in sel,
            "gold_files": len(files),
            "gold_files_named": named_by_path,
            "gold_files_named_by_basename_only": named_by_basename,
            "names_any_gold_file": named_by_path > 0,
            "gold_added_lines": len(adds),
            "gold_added_lines_in_prompt": hit,
            "added_line_hit_ratio": round(hit / len(adds), 4) if adds else None,
        })

    measured = [row for row in rows if row["in_shard"]]
    missing_prompts = sorted(iid for iid in sel if not os.path.isfile(os.path.join(args.prompts, iid)))
    missing_gold = sorted(sel.difference(gold))
    summary = {
        "corpus_prompts_audited": len(rows),
        "all_corpus": summarise(rows, "all corpus prompts"),
        "measured_shard": summarise(measured, "the measured instance shard")
        if len(measured) == len(sel) else None,
        "shard_coverage": {
            "requested": len(sel),
            "audited": len(measured),
            "missing_prompt_ids": missing_prompts,
            "missing_gold_ids": missing_gold,
        },
        "method": "added_line_hit_ratio = whitespace-normalised gold '+' lines "
                  "(>=4 non-space chars, +++ only inside a parsed hunk) found verbatim in the prompt text",
        # This is intentionally stricter than the legacy published ratio, which
        # counted either a full path or a basename hit. Common basenames produce
        # false positives, so the strict headline uses full paths only and keeps
        # basename-only hits in a separate per-instance field.
        "named_definition": "full gold path on path-token boundaries, including "
                            "inline diff headers; "
                            "basename-only hits reported separately",
    }
    payload = json.dumps({"summary": summary, "instances": rows}, ensure_ascii=False)
    if args.out == "-":
        sys.stdout.write(payload + "\n")
    else:
        with open(args.out, "w") as fh:
            fh.write(payload + "\n")
    sys.stderr.write(json.dumps(summary, ensure_ascii=False, indent=1) + "\n")


if __name__ == "__main__":
    main()
