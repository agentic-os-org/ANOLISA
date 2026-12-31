#!/usr/bin/env python3
"""Compare the configured and running selection for one exact skill name.

Read-only helper for the bundled skillfs-mount skill. It runs the documented
``skillfs explain`` configuration query, uses the mountpoint from that report
for the runtime query, and compares the two versioned JSON reports. It never
mounts, stops, restarts, or modifies files.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1
CONFIGURATION_TARGET = "configuration"
RUNTIME_TARGET = "runtime"
LIMITATIONS = (
    "A matching selection says nothing about file contents or whether an agent "
    "loaded the skill.",
    "The configuration query reads current files and is not an atomic snapshot; "
    "the runtime query reports the worker's selection at mount startup.",
    "This check is read-only: it does not stop, restart, remount, or modify any "
    "file.",
)

# Use skillfs explain escapes and cover Unicode line and paragraph separators.
_TEXT_ESCAPES = {
    code: rf"\u{{{code:x}}}"
    for code in (*range(32), *range(0x7F, 0xA0), 0x2028, 0x2029)
}
_TEXT_ESCAPES.update(
    str.maketrans({"\\": r"\\", "\n": r"\n", "\r": r"\r", "\t": r"\t"})
)


class ReportError(ValueError):
    """A report field needed for comparison is missing or malformed."""


@dataclass(frozen=True)
class Copy:
    source: str
    path: str
    package_id: str | None = None
    version: str | None = None

    @classmethod
    def from_report(cls, raw: Any, label: str) -> Copy:
        if not isinstance(raw, dict):
            raise ReportError(f"{label} selected copy is not an object")
        source = raw.get("source")
        path = raw.get("path")
        if not isinstance(source, str) or not source:
            raise ReportError(f"{label} selected source is missing or invalid")
        if not isinstance(path, str) or not path:
            raise ReportError(f"{label} selected path is missing or invalid")
        package_id = raw.get("package_id")
        if "package_id" in raw and (not isinstance(package_id, str) or not package_id):
            raise ReportError(f"{label} selected package_id is invalid")
        version = raw.get("version")
        if "version" in raw and not isinstance(version, str):
            raise ReportError(f"{label} selected version is invalid")
        return cls(
            source=source,
            path=path,
            package_id=package_id,
            version=version,
        )

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"source": self.source}
        if self.package_id is not None:
            data["package_id"] = self.package_id
        if self.version is not None:
            data["version"] = self.version
        data["path"] = self.path
        return data


@dataclass(frozen=True)
class QueryResult:
    exit_code: int | None
    report: dict[str, Any] | None
    error: str | None = None


def _excerpt(text: str, limit: int = 300) -> str:
    compact = " ".join(text.strip().split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def _run_query(skillfs: str, *args: str) -> QueryResult:
    command = [skillfs, "explain", *args, "--format", "json"]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return QueryResult(
            None, None, f"could not execute {skillfs!r}: executable not found"
        )
    except OSError as exc:
        return QueryResult(None, None, f"could not execute {skillfs!r}: {exc}")

    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        detail = _excerpt(proc.stderr) or _excerpt(proc.stdout)
        message = f"query returned invalid JSON on stdout: {exc.msg}"
        if detail:
            message += f" (exit {proc.returncode}; {detail})"
        return QueryResult(proc.returncode, None, message)
    if not isinstance(report, dict):
        return QueryResult(
            proc.returncode,
            None,
            f"query returned JSON {type(report).__name__}, not an object",
        )
    return QueryResult(proc.returncode, report)


def _string_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _validate_envelope(report: dict[str, Any], target: str, skill: str) -> list[str]:
    issues = []
    version = report.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        issues.append(
            f"unsupported {target} report schema_version {version!r}; "
            f"expected {SCHEMA_VERSION}"
        )
    report_target = report.get("target")
    if report_target != target:
        issues.append(f"unexpected {target} report target {report_target!r}")
    requested = report.get("requested_skill")
    if requested != skill:
        issues.append(
            f"{target} report requested_skill {requested!r} does not match "
            f"{skill!r}"
        )
    return issues


def _evaluate_config(
    query: QueryResult, skill: str
) -> tuple[dict[str, Any], str | None, str | None]:
    side: dict[str, Any] = {
        "comparable": False,
        "status": None,
        "exit_code": query.exit_code,
        "selection_status": None,
        "selected": None,
        "listed_in_default": None,
        "config_path": None,
        "mountpoint": None,
        "views_status": None,
        "effective_default_view": None,
        "phase": None,
        "blocker": None,
        "default_reason": None,
        "issues": [],
    }
    if query.error is not None:
        side["issues"].append(query.error)
        return side, None, "configuration query failed"
    report = query.report
    if report is None:
        side["issues"].append("configuration query returned no JSON report")
        return side, None, "configuration query produced no report"
    envelope_issues = _validate_envelope(report, CONFIGURATION_TARGET, skill)
    if envelope_issues:
        side["issues"].extend(envelope_issues)
        return side, None, "configuration report format is incompatible"

    side["status"] = _string_or_none(report.get("status"))
    side["selection_status"] = _string_or_none(report.get("selection_status"))
    side["config_path"] = _string_or_none(report.get("config_path"))
    side["phase"] = _string_or_none(report.get("phase"))
    side["blocker"] = _string_or_none(report.get("blocker"))
    mountpoint = report.get("mountpoint")
    side["mountpoint"] = mountpoint if isinstance(mountpoint, str) else None

    views_status = None
    views = report.get("views")
    if isinstance(views, dict):
        views_status = _string_or_none(views.get("status"))
        side["views_status"] = views_status
        side["effective_default_view"] = _string_or_none(views.get("effective_default"))
        if views_status not in ("loaded", "absent"):
            side["issues"].append(
                f"configuration views status is {views_status!r}, "
                "not 'loaded' or 'absent'"
            )
    else:
        side["issues"].append("configuration report is missing its views object")

    status = side["status"]
    if status == "complete":
        if query.exit_code != 0:
            side["issues"].append(
                f"configuration exit code {query.exit_code} does not match "
                "status 'complete' (expected 0)"
            )
    elif status == "incomplete":
        detail = ""
        if side["phase"] and side["blocker"]:
            detail = f" ({side['phase']}: {side['blocker']})"
        elif side["phase"]:
            detail = f" (phase {side['phase']})"
        elif side["blocker"]:
            detail = f" ({side['blocker']})"
        side["issues"].append(f"configuration diagnosis is incomplete{detail}")
        if query.exit_code != 1:
            side["issues"].append(
                f"configuration exit code {query.exit_code} does not match "
                "status 'incomplete' (expected 1)"
            )
    else:
        side["issues"].append(f"configuration status {status!r} is not 'complete'")

    runtime_skip = None
    if not isinstance(mountpoint, str) or not mountpoint.strip():
        runtime_skip = "configuration report has no mountpoint"

    skills = report.get("skills")
    if not isinstance(skills, list):
        side["issues"].append("configuration report is missing its skills list")
        skills = None
    matching: list[dict[str, Any]] = []
    if skills is not None:
        for entry in skills:
            if isinstance(entry, dict) and entry.get("name") == skill:
                matching.append(entry)

    selection_status = side["selection_status"]
    if selection_status == "discovered":
        if len(matching) != 1:
            side["issues"].append(
                "configuration selection_status is 'discovered' but found "
                f"{len(matching)} confirmed row(s) for {skill!r}"
            )
        else:
            row = matching[0]
            try:
                copy = Copy.from_report(row.get("selected"), "configuration")
                side["selected"] = copy.as_dict()
            except ReportError as exc:
                side["issues"].append(str(exc))
            side["default_reason"] = _string_or_none(row.get("default_reason"))
            default = row.get("effective_default")
            if type(default) is bool:
                side["listed_in_default"] = default
            else:
                side["issues"].append(
                    f"configuration effective_default is {default!r}, " "not a boolean"
                )
    elif selection_status == "not_discovered":
        if matching:
            side["issues"].append(
                "configuration selection_status is 'not_discovered' but a "
                "skill row is present"
            )
        if skills:
            side["issues"].append(
                "configuration selection_status is 'not_discovered' but "
                "skills is not empty"
            )
        elif views_status in ("loaded", "absent"):
            side["listed_in_default"] = False
    else:
        side["issues"].append(
            f"configuration selection_status {selection_status!r} " "cannot be compared"
        )

    side["comparable"] = not side["issues"]
    usable_mountpoint = mountpoint if runtime_skip is None else None
    return side, usable_mountpoint, runtime_skip


def _evaluate_runtime(
    query: QueryResult | None, skill: str, skip_reason: str | None
) -> dict[str, Any]:
    side: dict[str, Any] = {
        "queried": query is not None,
        "comparable": False,
        "status": None,
        "exit_code": query.exit_code if query is not None else None,
        "selection_status": None,
        "selected": None,
        "listed_in_default": None,
        "mountpoint": None,
        "instance_id": None,
        "worker": None,
        "reason": None,
        "issues": [],
    }
    if query is None:
        side["issues"].append(
            "runtime query skipped: "
            + (skip_reason or "configuration report has no mountpoint")
        )
        return side
    if query.error is not None:
        side["issues"].append(query.error)
        return side
    report = query.report
    if report is None:
        side["issues"].append("runtime query returned no JSON report")
        return side
    envelope_issues = _validate_envelope(report, RUNTIME_TARGET, skill)
    if envelope_issues:
        side["issues"].extend(envelope_issues)
        return side

    side["status"] = _string_or_none(report.get("status"))
    side["selection_status"] = _string_or_none(report.get("selection_status"))
    side["mountpoint"] = _string_or_none(report.get("mountpoint"))
    side["instance_id"] = _string_or_none(report.get("instance_id"))
    side["reason"] = _string_or_none(report.get("reason"))
    worker = report.get("worker")
    if isinstance(worker, dict):
        side["worker"] = {
            key: worker.get(key)
            for key in ("pid", "start_ticks", "mount_id")
            if key in worker
        }

    status = side["status"]
    if status == "unavailable":
        reason = side["reason"]
        suffix = f": {reason}" if reason else ""
        side["issues"].append(f"runtime report is unavailable{suffix}")
        if query.exit_code != 1:
            side["issues"].append(
                f"runtime exit code {query.exit_code} does not match "
                "status 'unavailable' (expected 1)"
            )
        return side
    if status != "available":
        side["issues"].append(f"runtime status {status!r} is not 'available'")
        return side
    if query.exit_code != 0:
        side["issues"].append(
            f"runtime exit code {query.exit_code} does not match "
            "status 'available' (expected 0)"
        )

    selection_status = side["selection_status"]
    if selection_status == "selected":
        try:
            copy = Copy.from_report(report.get("selected"), "runtime")
            side["selected"] = copy.as_dict()
        except ReportError as exc:
            side["issues"].append(str(exc))
        default = report.get("effective_default")
        if type(default) is bool:
            side["listed_in_default"] = default
        else:
            side["issues"].append(
                f"runtime effective_default is {default!r}, not a boolean"
            )
    elif selection_status == "not_discovered":
        if report.get("selected") is not None:
            side["issues"].append(
                "runtime selection_status is 'not_discovered' but selected "
                "is not null"
            )
        default = report.get("effective_default")
        if type(default) is bool:
            side["listed_in_default"] = default
            if default is not False:
                side["issues"].append(
                    "runtime selection_status is 'not_discovered' but "
                    "effective_default is true"
                )
        else:
            side["issues"].append(
                f"runtime effective_default is {default!r}, not a boolean"
            )
    elif selection_status == "virtual":
        side["issues"].append(
            "runtime selection_status is 'virtual' (generated mount entry); "
            "no source selection to compare"
        )
        default = report.get("effective_default")
        if type(default) is bool:
            side["listed_in_default"] = default
    else:
        side["issues"].append(
            f"runtime selection_status {selection_status!r} cannot be compared"
        )

    side["comparable"] = not side["issues"]
    return side


def _selection_key(side: dict[str, Any]) -> tuple[Any, ...] | None:
    selected = side["selected"]
    if selected is None:
        return None
    return (
        selected["source"],
        selected.get("package_id"),
        selected.get("version"),
        selected["path"],
    )


def _next_steps(
    verdict: str,
    config_side: dict[str, Any],
    runtime_side: dict[str, Any],
    selection_matches: bool | None,
    default_matches: bool | None,
) -> list[str]:
    steps: list[str] = []
    if verdict == "match" and config_side["selected"] is None:
        steps.append(
            "Neither side discovered the skill. Check the exact skill directory "
            "name and the configured sources."
        )
    elif verdict == "match":
        steps.append(
            "Selections and default listing agree. To check served content, "
            "read the mounted SKILL.md and compare it with the configured copy."
        )
        steps.append(
            "No restart is needed for this check; matching selection says "
            "nothing about file contents or whether an agent loaded the skill."
        )
    elif verdict == "visibility_only":
        steps.append(
            "The selected source, package, version and path match; only "
            "default listing visibility differs."
        )
        steps.append(
            "Check the first source's skillfs-views.toml and the views fields "
            "above. Views are read when the mount starts; stop and mount again "
            "to apply a changed views file."
        )
    elif verdict == "selection_changed":
        steps.append(
            "The configured and mounted selections differ. Check the current "
            "mount.toml source order and package versions against the running "
            "mount."
        )
        if default_matches is False:
            steps.append(
                "Default listing visibility also differs; check "
                "skillfs-views.toml and the views fields above."
            )
        steps.append(
            "If the current configuration is intended, stop the managed mount "
            "and mount it again; this helper does not restart or modify "
            "anything."
        )
        steps.append(
            "Read SKILL.md through the mountpoint to inspect what the worker "
            "is serving."
        )
    else:
        if not config_side["comparable"]:
            steps.append(
                "Configuration observation is unknown: resolve the "
                "configuration issues above and re-run the check."
            )
        if not runtime_side["queried"]:
            steps.append(
                "Runtime observation is unknown because the configuration "
                "query did not supply a usable mountpoint or compatible report."
            )
        elif runtime_side["selection_status"] == "virtual":
            steps.append(
                "The runtime entry is generated by the mount (virtual), so "
                "there is no source copy to compare. Query an exact real skill "
                "directory name instead."
            )
        elif runtime_side["status"] == "unavailable":
            steps.append(
                "Runtime observation is unavailable: confirm the managed "
                "mount is running, retry after a worker transition, or remount "
                "an older mount with a build that supports explain --mountpoint."
            )
        elif not runtime_side["comparable"]:
            steps.append(
                "Runtime observation is unknown: resolve the runtime issues "
                "above and re-run the check."
            )
        if config_side["comparable"] and runtime_side["comparable"]:
            steps.append(
                "Both reports were parsed but could not be compared; re-run "
                "the check with schema version 1 reports from the same build."
            )
        steps.append(
            "No match or mismatch verdict was produced for an incomplete or "
            "unverifiable observation."
        )
    return steps


def compare_skill_sources(skillfs: str, config_path: str, skill: str) -> dict[str, Any]:
    config_query = _run_query(skillfs, "--config", config_path, "--skill", skill)
    config_side, mountpoint, skip_reason = _evaluate_config(config_query, skill)
    runtime_query = None
    if mountpoint is not None:
        runtime_query = _run_query(
            skillfs, "--mountpoint", mountpoint, "--skill", skill
        )
    runtime_side = _evaluate_runtime(runtime_query, skill, skip_reason)

    selection_matches: bool | None
    default_matches: bool | None
    if config_side["comparable"] and runtime_side["comparable"]:
        selection_matches = _selection_key(config_side) == _selection_key(runtime_side)
        default_matches = (
            config_side["listed_in_default"] == runtime_side["listed_in_default"]
        )
        if not selection_matches:
            verdict = "selection_changed"
        elif not default_matches:
            verdict = "visibility_only"
        else:
            verdict = "match"
    else:
        selection_matches = None
        default_matches = None
        verdict = "unknown"

    return {
        "schema_version": SCHEMA_VERSION,
        "skill": skill,
        "config": config_path,
        "mountpoint": mountpoint,
        "verdict": verdict,
        "selection_matches": selection_matches,
        "default_listing_matches": default_matches,
        "configured": config_side,
        "runtime": runtime_side,
        "limitations": list(LIMITATIONS),
        "next_steps": _next_steps(
            verdict,
            config_side,
            runtime_side,
            selection_matches,
            default_matches,
        ),
    }


def _render_copy(lines: list[str], label: str, selected: dict[str, Any]) -> None:
    lines.append(f"  {label}: {selected['path']}")
    lines.append(f"    source: {selected['source']}")
    if "package_id" in selected:
        lines.append(f"    package_id: {selected['package_id']}")
    if "version" in selected:
        lines.append(f"    version: {selected['version']}")


def _render_issues(lines: list[str], issues: list[str]) -> None:
    if not issues:
        return
    lines.append("  issues:")
    for issue in issues:
        lines.append(f"    - {issue}")


def _render_configured(side: dict[str, Any]) -> list[str]:
    lines = [
        "Configured (current files; not an atomic snapshot):",
        f"  report status: {side['status'] or 'unknown'} "
        f"(exit {side['exit_code'] if side['exit_code'] is not None else 'not run'})",
        f"  comparable: {'yes' if side['comparable'] else 'no'}",
        f"  selection: {side['selection_status'] or 'unknown'}",
    ]
    observed = "" if side["comparable"] else " (observed; not used for verdict)"
    if side["selected"] is not None:
        _render_copy(lines, f"selected{observed}", side["selected"])
    elif side["selection_status"] == "not_discovered":
        lines.append(f"  selected{observed}: none (not discovered)")
    else:
        lines.append("  selected: unknown")
    if side["listed_in_default"] is not None:
        listed = "true" if side["listed_in_default"] else "false"
        lines.append(f"  listed in default: {listed}{observed}")
    else:
        lines.append("  listed in default: unknown")
    if side["views_status"] is not None:
        views = f"  views: {side['views_status']}"
        if side["effective_default_view"] is not None:
            views += f" (effective default: {side['effective_default_view']})"
        lines.append(views)
    if side["phase"] is not None:
        lines.append(f"  phase: {side['phase']}")
    if side["blocker"] is not None:
        lines.append(f"  blocker: {side['blocker']}")
    _render_issues(lines, side["issues"])
    return lines


def _render_runtime(side: dict[str, Any]) -> list[str]:
    exit_text = side["exit_code"] if side["exit_code"] is not None else "not run"
    lines = [
        "Running worker:",
        f"  report status: {side['status'] or 'unknown'} (exit {exit_text})",
        f"  queried: {'yes' if side['queried'] else 'no'}",
        f"  comparable: {'yes' if side['comparable'] else 'no'}",
        f"  selection: {side['selection_status'] or 'unknown'}",
    ]
    observed = "" if side["comparable"] else " (observed; not used for verdict)"
    if side["selected"] is not None:
        _render_copy(lines, f"selected{observed}", side["selected"])
    elif side["selection_status"] == "not_discovered":
        lines.append(f"  selected{observed}: none (not discovered)")
    elif side["selection_status"] == "virtual":
        lines.append("  selected: none (generated virtual entry)")
    else:
        lines.append("  selected: unknown")
    if side["listed_in_default"] is not None:
        listed = "true" if side["listed_in_default"] else "false"
        lines.append(f"  listed in default: {listed}{observed}")
    else:
        lines.append("  listed in default: unknown")
    worker = side["worker"]
    if isinstance(worker, dict) and all(
        worker.get(key) is not None for key in ("pid", "start_ticks", "mount_id")
    ):
        lines.append(
            f"  worker: pid={worker['pid']} "
            f"start_ticks={worker['start_ticks']} "
            f"mount_id={worker['mount_id']}"
        )
    if side["reason"] is not None:
        lines.append(f"  reason: {side['reason']}")
    _render_issues(lines, side["issues"])
    return lines


def render_text(result: dict[str, Any]) -> str:
    lines = [
        f"Skill: {result['skill']}",
        f"Configuration: {result['config']}",
        "Runtime mountpoint (from configuration report): "
        f"{result['mountpoint'] or 'unknown'}",
        "",
    ]
    lines.extend(_render_configured(result["configured"]))
    lines.append("")
    lines.extend(_render_runtime(result["runtime"]))
    lines.append("")
    lines.append(f"Verdict: {result['verdict']}")
    if result["verdict"] == "unknown":
        lines.append(
            "  no match or mismatch verdict: at least one observation is "
            "incomplete or unverifiable"
        )
    else:
        lines.append(
            "  selection: " + ("same" if result["selection_matches"] else "differs")
        )
        lines.append(
            "  default listing: "
            + ("same" if result["default_listing_matches"] else "differs")
        )
        if result["verdict"] == "match":
            if result["configured"]["selected"] is None:
                lines.append("  neither side selected a copy")
            else:
                lines.append(
                    "  both sides selected the same copy and agree on default listing"
                )
        elif result["verdict"] == "visibility_only":
            lines.append(
                "  both sides selected the same copy; only default listing "
                "visibility differs"
            )
        else:
            lines.append("  the configured and running selections differ")
    lines.append("")
    lines.append("Limitations:")
    for item in result["limitations"]:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("Next steps:")
    for item in result["next_steps"]:
        lines.append(f"  - {item}")
    return "\n".join(line.translate(_TEXT_ESCAPES) for line in lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare the configured and running selection for one exact skill "
            "name using two read-only skillfs explain reports. Uses the "
            "mountpoint reported by the configuration query and never "
            "restarts or modifies anything."
        )
    )
    parser.add_argument(
        "--config",
        required=True,
        help="mount configuration (mount.toml) to inspect",
    )
    parser.add_argument(
        "--skill",
        required=True,
        help="exact skill directory name to compare",
    )
    parser.add_argument(
        "--skillfs",
        default="skillfs",
        help="skillfs executable to run (default: skillfs from PATH)",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: text)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.config.strip():
        parser.error("--config must not be empty")
    if not args.skill.strip():
        parser.error("--skill must not be empty")
    if not args.skillfs.strip():
        parser.error("--skillfs must not be empty")

    result = compare_skill_sources(args.skillfs, args.config, args.skill)
    if args.format == "json":
        json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render_text(result))
    return 1 if result["verdict"] == "unknown" else 0


if __name__ == "__main__":
    raise SystemExit(main())
