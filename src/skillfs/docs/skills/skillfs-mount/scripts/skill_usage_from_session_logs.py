#!/usr/bin/env python3
"""Skill-usage counter for openclaw-format session logs.

Reads agent session JSONL files (one event per line) and tallies how often
each skill is invoked. Output helps decide which skills belong in the
default SkillFS view.

Expected log layout (openclaw 1.x):
    <logs-dir>/agents/<agent-id>/sessions/*.jsonl
    <logs-dir>/openclaw.json   (optional, supplies agent -> workspace mapping)

Pass --logs-dir to point at any directory that follows this layout. The
default is ~/.openclaw, matching openclaw's out-of-the-box location.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path


class _ExportInputs:
    """Protect both the files read and any replacements at their paths."""

    def __init__(self) -> None:
        self.paths: list[Path] = []
        self.opened: dict[tuple[int, int], Path] = {}

    def remember(self, path: Path, fd: int) -> None:
        # A log can be renamed while its descriptor is still being read.
        info = os.fstat(fd)
        self.opened[info.st_dev, info.st_ino] = path

    def conflict(self, destination: os.stat_result) -> Path | None:
        original = self.opened.get((destination.st_dev, destination.st_ino))
        if original is not None:
            return original
        # Also protect a new log at a rotated path and unreadable inputs.
        for path in self.paths:
            try:
                if os.path.samestat(destination, path.stat()):
                    return path
            except FileNotFoundError:
                continue
        return None


def _open_regular_file(path: Path, mode: str, *, encoding: str | None = None):
    """Open *path* only when it resolves to a regular file, without blocking on FIFOs.

    Returns ``None`` when *path* exists as a non-regular entry (such as a FIFO,
    directory, or device node). Missing or inaccessible paths raise ``OSError``.
    """
    if not stat.S_ISREG(path.stat().st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if "b" in mode:
        flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, mode, encoding=encoding)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def load_config_workspaces(
    config_file: Path, sources: _ExportInputs | None = None
) -> dict:
    """Read agent_id -> workspace mapping from openclaw.json."""
    workspaces = {}
    try:
        stream = _open_regular_file(config_file, "r", encoding="utf-8")
    except FileNotFoundError:
        return workspaces
    except Exception as e:
        print(f"Warning: Could not read config {config_file}: {e}")
        return workspaces
    if stream is None:
        print(f"Warning: Ignoring non-regular config {config_file}")
        return workspaces
    try:
        with stream as f:
            if sources is not None:
                sources.remember(config_file, f.fileno())
            config = json.load(f)
        if not isinstance(config, dict):
            print(f"Warning: Ignoring non-object config {config_file}")
            return workspaces
        agents = config.get("agents", {})
        if not isinstance(agents, dict):
            print(f"Warning: Ignoring invalid agents section in {config_file}")
            return workspaces
        agent_list = agents.get("list", [])
        if not isinstance(agent_list, list):
            print(f"Warning: Ignoring invalid agents.list in {config_file}")
            return workspaces
        for agent in agent_list:
            if not isinstance(agent, dict):
                continue
            agent_id = agent.get("id", "")
            workspace = agent.get("workspace", "")
            if not isinstance(agent_id, str) or not isinstance(workspace, str):
                continue
            if agent_id and workspace:
                workspaces[agent_id] = workspace
    except Exception as e:
        print(f"Warning: Could not read config {config_file}: {e}")
    return workspaces


def get_workspace_from_session(
    session_file: Path, sources: _ExportInputs | None = None
) -> str | None:
    """Read cwd from the first event of a session file."""
    try:
        # Binary line reading keeps decoding confined to the first non-empty header.
        stream = _open_regular_file(session_file, "rb")
        if stream is None:
            return None
        with stream as f:
            if sources is not None:
                sources.remember(session_file, f.fileno())
            for first_line in f:
                if not first_line.strip():
                    continue
                data = json.loads(first_line.decode("utf-8"))
                if isinstance(data, dict):
                    cwd = data.get("cwd", "")
                    if isinstance(cwd, str) and cwd.strip():
                        return cwd
                break
    except Exception:
        pass
    return None


def get_skill_paths(workspace: str) -> dict | None:
    """Return discovered skill paths, or ``None`` when discovery is unavailable.

    An empty dict means the skills directory was successfully inspected and
    contained no directories; missing or unreadable paths remain unknown.
    """
    try:
        skill_paths = {}
        with os.scandir(Path(workspace) / "skills") as entries:
            for entry in entries:
                # Reuse directory metadata where available. Keep pathlib's
                # handling of broken and looping links for linked skills.
                if entry.is_symlink():
                    is_dir = Path(entry.path).is_dir()
                else:
                    is_dir = entry.is_dir()
                if is_dir:
                    skill_paths[entry.name] = entry.path
        return skill_paths
    except OSError:
        # Session headers can point at expired or inaccessible workspaces.
        # Preserve the unknown state so bare-directory fallbacks still work.
        return None


#: Characters that end a shell word in the commands this script parses.
#: The set mirrors the name class of the ``skills/([^/\s&|;]+)/`` fallback
#: below (a skill directory name may contain anything except ``/`` and
#: these) plus the quoting characters a shell wraps a path in, which are
#: syntax, never part of a directory name here. The grouping and
#: redirection operators ``( ) < >`` and the backquote are syntax as well:
#: a path can sit directly against them (``(cd /ws/skills/web)``,
#: ``ls /ws/skills/web>listing.txt``), so they are word boundaries on
#: either side exactly like whitespace.
_SHELL_WORD_DELIMITERS = " \t\n\r&|;()<>'\"`"

_SKILL_ROOT = re.compile(r"skills[/\\]")
_PATH_BOUNDARIES = "/" + _SHELL_WORD_DELIMITERS

#: The two fallback patterns differ only in how tightly they anchor ``skills/``
#: at the start of the match; ``find_skill_in_command`` has always accepted a
#: bare ``skills/``, ``extract_skill_from_command_direct`` has always required
#: the leading slash, and neither should drift while this is edited.
_NAVIGATION = (".", "..")
_GLOB_CHARS = "*?[]{}"

_SKILL_PATH = r'skills/([^/\s&|;()<>"\x27`]+)'
# A relative path starts a shell word or its assignment/option value
# (e.g. --file=skills/web/patterns); elsewhere it needs a preceding slash.
_FALLBACK_SKILL = re.compile(
    rf"(?:/|(?:^|[{re.escape(_SHELL_WORD_DELIMITERS)}])(?:[\w.-]+=)?)" + _SKILL_PATH
)
_DIRECT_SKILL = re.compile("/" + _SKILL_PATH)


def _is_named_skill(name: str, known: dict | None) -> bool:
    """Whether a bare ``skills/<name>`` names a skill directory.

    A component followed by ``/`` needs no check: naming a *file* with a
    trailing slash is not something a shell command does, and the base
    extractor required exactly that.  A component at the end of a shell word is
    ambiguous -- ``ls /ws/skills/web`` names a directory, ``cat
    /ws/skills/LICENSE`` names a file -- so it is accepted only when the answer
    is known: ``known`` holds every directory discovery found under ``skills/``,
    and a name missing from it is a file -- an empty dict means discovery
    answered and found none, which is different from ``None``, where the
    workspace was unusable and nothing was learned.  Only the ``None`` case
    falls back to the weaker test this function can still make on its own.
    """
    if name in _NAVIGATION:
        return False
    if any(char in name for char in _GLOB_CHARS):
        return False
    if known is not None:
        return name in known
    return "." not in name


def _regular_manifest(directory: Path) -> bool:
    """SkillStore treats only a regular, non-symlink SKILL.md as a manifest."""
    return stat.S_ISREG((directory / "SKILL.md").lstat().st_mode)


def _grouped_skill(directory: Path, name: str, *, flat: str | None = None) -> str | None:
    """Resolve one category level. Shell commands can also name a flat skill."""
    if directory.name.startswith("."):
        return None
    if not name or name in _NAVIGATION or any(c in name for c in _GLOB_CHARS):
        return flat
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return None
        try:
            if _regular_manifest(directory):
                return flat
        except FileNotFoundError:
            pass

        if name.startswith("."):
            return None
        child = directory / name
        if stat.S_ISDIR(child.lstat().st_mode) and _regular_manifest(child):
            return name
    except (OSError, ValueError):
        # Keep the original attribution when workspace evidence is unavailable.
        return flat
    return None


_GROUPED_ENTRY = re.compile(
    rf"/([^/{re.escape(_SHELL_WORD_DELIMITERS)}]+)/SKILL\.md"
    rf"(?=$|[{re.escape(_SHELL_WORD_DELIMITERS)}])"
)


def _skill_at_reference(command: str, end: int, name: str, path: str | None) -> str | None:
    """Resolve the entry at the reference that won normal command attribution."""
    if not path:
        return name
    entry = _GROUPED_ENTRY.match(command, end)
    if entry is None:
        return name
    # A relative suffix in another workspace must not consult our catalog.
    for prefix in (path, f"skills/{name}", f"./skills/{name}"):
        start = end - len(prefix)
        if start < 0 or (start and command[start - 1] not in _SHELL_WORD_DELIMITERS):
            continue
        if command.startswith(prefix, start):
            return _grouped_skill(Path(path), entry[1], flat=name)
    return name


def _first_skill_dir_name(pattern: re.Pattern, command: str,
                          skill_paths: dict | None = None) -> str | None:
    """First ``skills/``-relative component in ``command`` that names a skill.

    Directory references win over bare ones, in command order.  ``cat
    /ws/skills/LICENSE && python /ws/skills/web/run.py`` therefore attributes to
    ``web`` whatever discovery found, because ``skills/web/`` carries the
    trailing slash that made it unambiguous -- the same reading the extractor
    had before bare references were supported.  A rejected component never ends
    the scan, so a real skill later in the command still counts.
    """
    bare = None
    for match in pattern.finditer(command):
        name = match.group(1)
        if name in _NAVIGATION or any(char in name for char in _GLOB_CHARS):
            continue
        if command[match.end():match.end() + 1] == "/":
            path = skill_paths.get(name) if skill_paths else None
            return _skill_at_reference(command, match.end(), name, path)
        if bare is None and _is_named_skill(name, skill_paths):
            bare = name
    return bare


def _references_path(command: str, skill_path: str) -> int | None:
    """Return the end offset of the first whole-path reference, if any.

    A bare substring test misattributes a call to whichever skill the dict
    iterates first whenever one skill's path is a prefix of another's
    (``/ws/skills/web`` inside ``/ws/skills/web-search/run.py``), so the
    reference must start and end at a shell-word boundary: ``web`` no
    longer matches ``web-search/...``, while ``ls /ws/skills/web`` (the
    command ends right after the directory) and
    ``python /ws/skills/web/run.py`` still count. A reference also counts
    when it sits directly against a grouping or redirection operator —
    ``(cd /ws/skills/web)`` or ``ls /ws/skills/web>listing.txt`` — since
    those characters are shell syntax, never name content.
    """
    start = 0
    while True:
        idx = command.find(skill_path, start)
        if idx < 0:
            return None
        end = idx + len(skill_path)
        starts_at_boundary = (
            idx == 0
            or command[idx - 1] == "/"
            or command[idx - 1] in _SHELL_WORD_DELIMITERS
        )
        ends_at_boundary = (
            end == len(command)
            or command[end] == "/"
            or command[end] in _SHELL_WORD_DELIMITERS
        )
        if starts_at_boundary and ends_at_boundary:
            return end
        start = idx + 1


def _sorted_skill_paths(skill_paths: dict | None) -> list[tuple[str, str]]:
    # Longest (most specific) path first. With the boundary check above a
    # command that references exactly one skill matches it no matter the
    # dict order; when a command genuinely references several skills, the
    # most specific path wins so the attribution stays deterministic
    # across readdir orders.
    return sorted(
        (skill_paths or {}).items(), key=lambda item: (-len(item[1]), item[0])
    )


class _SessionCatalog:
    """Discover skills only for sessions with commands that need path matching."""

    def __init__(self, workspace: str | None) -> None:
        self.workspace = workspace

    @cached_property
    def paths(self) -> dict | None:
        # None allows the bare-name fallback. An empty directory does not.
        if not self.workspace:
            return None
        try:
            return get_skill_paths(self.workspace)
        except (OSError, RuntimeError, ValueError):
            # A stale workspace must not discard the rest of the session.
            return None

    @cached_property
    def max_name_length(self) -> int:
        return max(map(len, self.paths or ()), default=0)

    def candidates(self, command: str) -> list[tuple[str, str]]:
        """Narrow full-path checks to installed names present in the command."""
        if not self.paths:
            return []

        matches = {}
        for root in _SKILL_ROOT.finditer(command):
            start = root.end()
            limit = min(len(command), start + self.max_name_length)
            # A shell delimiter can also be part of a quoted directory
            # name. Try each possible ending until the next path component.
            for end in range(start + 1, limit + 1):
                if end < len(command) and command[end] not in _PATH_BOUNDARIES:
                    continue
                name = command[start:end]
                if name in self.paths:
                    matches[name] = self.paths[name]
                if end == len(command) or command[end] == "/":
                    break

        if len(matches) < 2:
            return list(matches.items())
        return _sorted_skill_paths(matches)


def _mentions_skill_path(command: str) -> bool:
    return "skills/" in command or "skills\\" in command


def find_skill_in_command(
    command: str,
    skill_paths: dict | None = None,
    sorted_skill_paths: list[tuple[str, str]] | None = None,
) -> str | None:
    """Identify which skill (if any) is referenced by a shell command."""
    if not command or not _mentions_skill_path(command):
        return None
    if sorted_skill_paths is None:
        sorted_skill_paths = _sorted_skill_paths(skill_paths)

    for skill_name, skill_path in sorted_skill_paths:
        end = _references_path(command, skill_path)
        if end is not None:
            return _skill_at_reference(command, end, skill_name, skill_path)

    return _first_skill_dir_name(_FALLBACK_SKILL, command, skill_paths)


def extract_skill_from_command_direct(command: str,
                                      skill_paths: dict | None = None) -> str | None:
    """Fallback: extract skill name purely from /skills/<name>/ in the command."""
    if not command:
        return None

    return _first_skill_dir_name(_DIRECT_SKILL, command, skill_paths)


def _skill_from_tool_call(item: dict, catalog: _SessionCatalog) -> str | None:
    args = item.get("arguments")
    if not isinstance(args, dict):
        return None

    if item.get("name") == "read":
        # A native read names one literal file, not a shell command. Only
        # the entry file is evidence of loading a skill from this path.
        raw_path = args.get("path")
        if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
            path = args.get("file_path")
        else:
            path = raw_path
        if not isinstance(path, str) or "\0" in path:
            return None
        parts = path.rsplit("/", 3)
        if len(parts) < 3 or parts[-1] != "SKILL.md":
            return None
        if parts[-3] != "skills":
            if len(parts) != 4 or not catalog.workspace:
                return None
            root, group, child, _ = parts
            skills = Path(catalog.workspace) / "skills"
            if root not in ("skills", "./skills", str(skills)):
                return None
            if not group or group.startswith(".") or any(c in group for c in _GLOB_CHARS):
                return None
            return _grouped_skill(skills / group, child)
        name = parts[-2]
        if not name or name in _NAVIGATION or any(c in name for c in _GLOB_CHARS):
            return None
        return name

    command = args.get("command")
    if not isinstance(command, str) or not _mentions_skill_path(command):
        return None
    skill = find_skill_in_command(command, catalog.paths, catalog.candidates(command))
    return skill or extract_skill_from_command_direct(command, catalog.paths)


def parse_timestamp(ts) -> str:
    if isinstance(ts, bool):
        return "unknown"
    try:
        if isinstance(ts, str):
            dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
            return dt.strftime('%Y-%m-%d')
        elif isinstance(ts, (int, float)):
            dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
            return dt.strftime('%Y-%m-%d')
    except Exception:
        pass
    return "unknown"


def analyze_session_file(
    session_file: Path,
    configured_workspace: str | None = None,
    *,
    sources: _ExportInputs | None = None,
) -> tuple[str, dict, dict]:
    by_skill = defaultdict(int)
    by_date = defaultdict(lambda: defaultdict(int))
    session_date = "unknown"

    workspace = get_workspace_from_session(session_file, sources) or configured_workspace
    catalog = _SessionCatalog(workspace)

    try:
        # Decode each physical line separately so corrupt bytes cannot abort the file.
        stream = _open_regular_file(session_file, "rb")
        if stream is None:
            return workspace or "unknown", dict(by_skill), {k: dict(v) for k, v in by_date.items()}
        with stream as f:
            if sources is not None:
                sources.remember(session_file, f.fileno())
            for line in f:
                if not line.strip():
                    continue
                try:
                    data = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    # ValueError covers invalid UTF-8, JSON syntax and oversized
                    # integers. Excessive nesting can raise RecursionError.
                    continue

                # A non-object line (array/scalar) has no event fields; skip it
                # instead of aborting the whole session at the first such line.
                if not isinstance(data, dict):
                    continue

                ts = data.get("timestamp", "")
                # Unix timestamp zero is a date, even though it is falsy; ignore booleans.
                if not isinstance(ts, bool) and (ts or ts == 0):
                    parsed_date = parse_timestamp(ts)
                    if parsed_date != "unknown":
                        session_date = parsed_date

                message = data.get("message", {})
                if not isinstance(message, dict):
                    continue
                content = message.get("content", [])

                if isinstance(content, list):
                    for item in content:
                        if not isinstance(item, dict):
                            continue
                        if item.get("type") == "toolCall":
                            skill_name = _skill_from_tool_call(item, catalog)
                            if skill_name:
                                by_skill[skill_name] += 1
                                by_date[session_date][skill_name] += 1

    except OSError as e:
        print(f"Error reading {session_file}: {e}")

    return workspace or "unknown", dict(by_skill), {k: dict(v) for k, v in by_date.items()}


def analyze_all_sessions(
    logs_dir: Path, *, sources: _ExportInputs | None = None
) -> dict:
    """Walk every agent's session files under logs_dir/agents/*."""
    agents_dir = logs_dir / "agents"
    config_file = logs_dir / "openclaw.json"
    if sources is not None and config_file.is_file():
        sources.paths.append(config_file)

    configured = load_config_workspaces(config_file, sources)
    results = {
        "by_agent": defaultdict(lambda: defaultdict(int)),
        "by_date": defaultdict(lambda: defaultdict(int)),
        "by_session": [],
        "workspaces": configured.copy(),
    }

    if not agents_dir.is_dir():
        print(f"Agents directory not found: {agents_dir}")
        return results

    # Discovery order sets both the JSON session order and the first known
    # workspace shown for an unconfigured agent. Compare names case-sensitively.
    for agent_dir in sorted(agents_dir.iterdir(), key=lambda path: path.name):
        if not agent_dir.is_dir():
            continue

        agent_id = agent_dir.name
        sessions_dir = agent_dir / "sessions"

        if not sessions_dir.is_dir():
            continue

        session_files = sorted(
            (path for path in sessions_dir.glob("*.jsonl") if path.is_file()),
            key=lambda path: path.name,
        )
        if sources is not None:
            # Sessions without skill calls are absent from the report but still inputs.
            sources.paths.extend(session_files)
        print(f"Analyzing agent '{agent_id}': {len(session_files)} session files")

        for session_file in session_files:
            workspace, by_skill, by_date = analyze_session_file(
                session_file, configured.get(agent_id), sources=sources
            )

            if workspace != "unknown" and agent_id not in results["workspaces"]:
                results["workspaces"][agent_id] = workspace

            total_calls = sum(by_skill.values())

            for skill_name, count in by_skill.items():
                results["by_agent"][agent_id][skill_name] += count

            for date, skills in by_date.items():
                for skill_name, count in skills.items():
                    results["by_date"][date][skill_name] += count

            if total_calls > 0:
                results["by_session"].append({
                    "agent": agent_id,
                    "session": session_file.name,
                    "workspace": workspace,
                    "calls": total_calls,
                    "skills": by_skill,
                    "dates": by_date,
                })

    return results


def print_report(results: dict, mode: str = "summary"):
    print("\n" + "=" * 60)
    print("Skill Usage Report (session logs)")
    print("=" * 60)

    print("\nWorkspace mapping:")
    print("-" * 40)
    for agent_id, workspace in sorted(results["workspaces"].items()):
        print(f"  {agent_id}: {workspace}")

    if mode in ("summary", "all"):
        print("\nBy agent:")
        print("-" * 40)
        for agent_id in sorted(results["by_agent"].keys()):
            agent_stats = results["by_agent"][agent_id]
            if not agent_stats:
                continue
            print(f"\n  Agent: {agent_id}")
            for skill_name in sorted(
                agent_stats.keys(), key=lambda x: (-agent_stats[x], x)
            ):
                count = agent_stats[skill_name]
                print(f"    {skill_name}: {count}")

    if mode in ("date", "all"):
        print("\nBy date:")
        print("-" * 40)
        for date in sorted(results["by_date"].keys()):
            date_stats = results["by_date"][date]
            if not date_stats:
                continue
            print(f"\n  {date}")
            for skill_name in sorted(
                date_stats.keys(), key=lambda x: (-date_stats[x], x)
            ):
                count = date_stats[skill_name]
                print(f"    {skill_name}: {count}")

    if mode in ("session", "all"):
        print("\nBy session:")
        print("-" * 40)
        for session in sorted(
            results["by_session"],
            key=lambda x: (-x["calls"], x["agent"], x["session"]),
        ):
            print(f"\n  {session['agent']}/{session['session']}")
            print(f"    Workspace: {session['workspace']}")
            print(f"    Calls: {session['calls']}")
            for skill_name, count in sorted(
                session["skills"].items(), key=lambda x: (-x[1], x[0])
            ):
                print(f"      {skill_name}: {count}")

    total_calls = sum(
        sum(agent_stats.values()) for agent_stats in results["by_agent"].values()
    )

    print("\n" + "=" * 60)
    print(f"Total skill calls: {total_calls}")
    print("=" * 60)


def _write_report(
    path: str, report: dict, sources: _ExportInputs, parser: argparse.ArgumentParser
) -> None:
    """Publish a regular report only after the complete JSON has been written."""
    def check_input(destination: os.stat_result) -> None:
        if stat.S_ISREG(destination.st_mode):
            source = sources.conflict(destination)
            if source is not None:
                parser.error(f"--output would overwrite input file {source}")

    def checked_stat() -> os.stat_result | None:
        try:
            destination = os.stat(path)
        except FileNotFoundError:
            return None
        check_input(destination)
        return destination

    current = checked_stat()
    if current:
        # Check writability without truncating, then inspect the actual open file.
        flags = os.O_WRONLY | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "w", encoding="utf-8") as stream:
            current = os.fstat(stream.fileno())
            check_input(current)
            # Replacing a stream or one name of a hard-linked file breaks its identity.
            if not stat.S_ISREG(current.st_mode) or current.st_nlink > 1:
                if stat.S_ISREG(current.st_mode):
                    stream.truncate(0)
                json.dump(report, stream, indent=2, ensure_ascii=False)
                return

    if os.path.islink(path):
        path = os.path.realpath(path)

    # A private directory on the same filesystem lets a new report use the
    # caller's umask and removes the staged file on write or rename failure.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path) or ".") as directory:
        staged = Path(directory) / "report.json"
        with staged.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if current:
            staged.chmod(current.st_mode & 0o777)
        # Do not publish over an input or a changed destination after staging.
        latest = checked_stat()
        if latest is not None and (
            current is None
            or not os.path.samestat(current, latest)
            or latest.st_nlink > 1
        ):
            raise OSError(f"Output changed while writing: {path}")
        os.replace(staged, path)


def main():
    parser = argparse.ArgumentParser(
        description="Count skill invocations across openclaw-format session logs."
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=Path.home() / ".openclaw",
        help="Root directory containing agents/<id>/sessions/*.jsonl "
             "(default: ~/.openclaw)",
    )
    parser.add_argument("--mode", "-m",
                        choices=["summary", "date", "session", "all"],
                        default="summary",
                        help="Report mode")
    parser.add_argument(
        "--output", "-o", help="JSON report file, separate from config and session logs"
    )
    args = parser.parse_args()

    print(f"Analyzing session logs under: {args.logs_dir}")
    sources = _ExportInputs() if args.output else None
    results = analyze_all_sessions(args.logs_dir, sources=sources)

    if sources is not None:
        output = {
            "workspaces": results["workspaces"],
            "by_agent": {k: dict(v) for k, v in results["by_agent"].items()},
            "by_date": {k: dict(v) for k, v in results["by_date"].items()},
            "by_session": results["by_session"],
        }
        _write_report(args.output, output, sources, parser)
        print(f"Report saved to: {args.output}")

    print_report(results, args.mode)


if __name__ == "__main__":
    main()
