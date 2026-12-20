#!/usr/bin/env python3

# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Check if openclaw environment is clean (not polluted by ce-runner).

Usage:
    python scripts/check_openclaw_env.py                  # Check only
    python scripts/check_openclaw_env.py --fix            # Check and fix
    python scripts/check_openclaw_env.py --config PATH    # Custom openclaw.json

Exit codes:
    0 - Environment is clean (or cleanup succeeded)
    1 - Environment has ce-runner artifacts (check only)
    2 - Cleanup failed
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_DEFAULT_OPENCLAW_CONFIG = Path.home() / ".openclaw" / "openclaw.json"


def _initial_openclaw_config() -> Path:
    env_config = os.environ.get("OPENCLAW_CONFIG", "").strip()
    if env_config:
        return Path(env_config).expanduser()
    return _DEFAULT_OPENCLAW_CONFIG


_INITIAL_OPENCLAW_CONFIG = _initial_openclaw_config()
OPENCLAW_CONFIG = _INITIAL_OPENCLAW_CONFIG


def resolve_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > patched global > env > default."""
    if config_path is not None and str(config_path).strip():
        return Path(str(config_path).strip()).expanduser()
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        return Path(OPENCLAW_CONFIG).expanduser()
    env_config = os.environ.get("OPENCLAW_CONFIG", "").strip()
    if env_config:
        return Path(env_config).expanduser()
    return Path.home() / ".openclaw" / "openclaw.json"


def _load_config_dict(resolved_config: Path) -> tuple[dict | None, str | None]:
    """Load *resolved_config* as a JSON object, returning ``(config, error)``."""
    try:
        with open(resolved_config, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"invalid openclaw config {resolved_config}: {exc}"
    if not isinstance(raw, dict):
        return (
            None,
            f"invalid openclaw config {resolved_config}: root must be a JSON object",
        )
    return raw, None


def _safe_dict(container: dict, key: str) -> dict:
    value = container.get(key)
    return value if isinstance(value, dict) else {}


def _safe_list(container: dict, key: str) -> list:
    value = container.get(key)
    return value if isinstance(value, list) else []


def _is_claweval_agent(agent: object) -> bool:
    """Return True when *agent* has a claweval-* id (case-insensitive)."""
    if not isinstance(agent, dict):
        return False
    agent_id = agent.get("id")
    return isinstance(agent_id, str) and agent_id.lower().startswith("claweval-")


def atomic_write_config(config_path: str | Path, config: dict) -> None:
    """Atomically write *config* as UTF-8 JSON to *config_path* and sync backups.

    Uses write-to-tempfile + fsync + ``os.replace()`` so the gateway's chokidar
    watcher never observes a half-written file, preserves symlinks by resolving
    the target path before replacement, and refreshes ``.last-good`` and
    ``.bak`` atomically at ``0o600`` before widening permissions on the target
    file so the gateway's size-drop guard cannot restore stale ``claweval-*``
    entries after cleanup.
    """
    link_path = Path(config_path).expanduser()
    target = link_path.resolve()
    target_str = str(target)
    config_dir = str(target.parent)
    data = json.dumps(config, indent=2, ensure_ascii=False)

    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        pass

    fd, tmp_path = tempfile.mkstemp(
        prefix=".openclaw-cfg-", suffix=".tmp", dir=config_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        # Sync .last-good and .bak at 0o600 before applying existing_mode to
        # tmp_path so backups never experience a permission-widening window.
        backup_targets: list[tuple[str, str]] = []
        for suffix in (".last-good", ".bak"):
            backup_targets.append((target_str + suffix, config_dir))
            if link_path.is_symlink():
                link_backup = str(link_path) + suffix
                if link_backup != target_str + suffix and os.path.exists(link_backup):
                    backup_targets.append((link_backup, str(link_path.parent)))

        for backup_path, backup_dir in backup_targets:
            bak_tmp: str | None = None
            try:
                bak_fd, bak_tmp = tempfile.mkstemp(
                    prefix=".openclaw-cfg-", suffix=".bak.tmp", dir=backup_dir
                )
                with os.fdopen(bak_fd, "w", encoding="utf-8") as bf:
                    bf.write(data)
                    bf.write("\n")
                    bf.flush()
                    os.fsync(bf.fileno())
                os.chmod(bak_tmp, 0o600)
                os.replace(bak_tmp, backup_path)
                bak_tmp = None
            except OSError:
                if bak_tmp is not None:
                    try:
                        os.unlink(bak_tmp)
                    except OSError:
                        pass

        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass

        os.replace(tmp_path, target_str)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# Regex to match leftover mock service worker processes started by ce-runner.
# Examples:
#   python mock_services/contacts/server.py
#   /usr/bin/python3.11 mock_services/web_real/server.py
_MOCK_PROC_RE = re.compile(r"mock_services/[\w_]+/server\.py")


def check_config(config_path: str | Path | None = None) -> list[str]:
    """Check openclaw.json for ce-runner artifacts."""
    issues = []
    resolved_config = resolve_openclaw_config_path(config_path)

    if not resolved_config.exists():
        # A machine that never ran openclaw has no config to pollute, and
        # fix_env() already tolerates this state ("skipping config cleanup").
        # Reporting it as an issue made check-only exit 1 and --fix exit 2 on
        # clean environments, breaking the documented exit-code contract.
        return []

    config, load_err = _load_config_dict(resolved_config)
    if load_err is not None or config is None:
        return [load_err or f"invalid openclaw config {resolved_config}"]

    # Check agents
    agents_section = _safe_dict(config, "agents")
    agents = _safe_list(agents_section, "list")
    claweval_agents = [a["id"] for a in agents if _is_claweval_agent(a)]
    if claweval_agents:
        issues.append(f"claweval agents in config: {claweval_agents}")

    # Check mcp.servers
    mcp_section = _safe_dict(config, "mcp")
    servers = _safe_dict(mcp_section, "servers")
    for key in servers:
        if isinstance(key, str) and key.startswith(
            ("claw-eval-", "ce-mock-", "ce-sb-")
        ):
            issues.append(f"mcp.server '{key}' still present")

    # Check tools config
    tools = _safe_dict(config, "tools")
    if tools.get("profile") == "minimal":
        issues.append(f"tools.profile is 'minimal' (should be 'coding')")
    if "alsoAllow" in tools:
        issues.append(f"tools.alsoAllow still set: {tools['alsoAllow']}")

    return issues


def _find_mock_processes() -> list[tuple[int, str]]:
    """Return [(pid, cmdline)] of leftover mock_services worker processes.

    Excludes the current process and any ``grep``/``ps`` helpers.
    """
    result = subprocess.run(
        ["ps", "-eo", "pid,args"], capture_output=True, text=True, timeout=10
    )
    my_pid = os.getpid()
    found: list[tuple[int, str]] = []
    for line in result.stdout.splitlines()[1:]:  # skip header
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        cmd = parts[1]
        if pid == my_pid:
            continue
        if " grep " in cmd or cmd.startswith("grep "):
            continue
        if _MOCK_PROC_RE.search(cmd):
            found.append((pid, cmd))
    return found


def check_processes() -> list[str]:
    """Check for leftover mock_services processes occupying ports 9100-9116."""
    return [f"mock_services process pid={pid}: {cmd}"
            for pid, cmd in _find_mock_processes()]


def check_docker_containers() -> list[str]:
    """Check for leftover claw-eval Docker containers occupying sandbox ports."""
    try:
        result = subprocess.run(
            ["docker", "container", "ls", "-a",
             "--filter", "label=app=claw-eval",
             "--format", "{{.ID}} {{.Names}} {{.Status}}"],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        return []
    except subprocess.TimeoutExpired:
        return ["docker container ls timed out"]

    if result.returncode != 0:
        return []

    containers = []
    for line in result.stdout.strip().splitlines():
        if line.strip():
            containers.append(line.strip())
    return [f"stale container: {c}" for c in containers]


def check_filesystem(config_path: str | Path | None = None) -> list[str]:
    """Check filesystem for ce-runner artifacts."""
    issues = []
    openclaw_dir = resolve_openclaw_config_path(config_path).parent

    if not openclaw_dir.is_dir():
        return []

    # Check workspace-claweval-* directories
    for d in sorted(openclaw_dir.iterdir()):
        if d.name.lower().startswith("workspace-claweval-"):
            issues.append(f"workspace dir exists: {d}")

    # Check agents/claweval-* directories
    agents_dir = openclaw_dir / "agents"
    if agents_dir.is_dir():
        for d in sorted(agents_dir.iterdir()):
            if d.name.lower().startswith("claweval-"):
                issues.append(f"agent dir exists: {d}")

    # Check mcporter/claw-eval-*.json files
    mcporter_dir = openclaw_dir / "mcporter"
    if mcporter_dir.is_dir():
        for f in sorted(mcporter_dir.iterdir()):
            name_lower = f.name.lower()
            if name_lower.startswith("claw-eval-") and name_lower.endswith(".json"):
                issues.append(f"mcporter config exists: {f}")

    return issues


def _fix_agents(config: dict) -> list[str]:
    """Remove claweval- agents directly from config dict.

    Mutates *config* in place (does not call openclaw CLI) to avoid the
    size-drop gate that rejects writes shrinking the file by >50%.
    """
    removed = []
    agents_section = _safe_dict(config, "agents")
    agents = _safe_list(agents_section, "list")
    claweval_agents = [a for a in agents if _is_claweval_agent(a)]

    if claweval_agents:
        agents_section["list"] = [a for a in agents if not _is_claweval_agent(a)]
        config["agents"] = agents_section
        removed = [a["id"] for a in claweval_agents]

    return removed


def _fix_mcp_servers(config: dict) -> list[str]:
    """Remove ce-runner MCP servers from config."""
    removed = []
    servers = _safe_dict(_safe_dict(config, "mcp"), "servers")
    for key in list(servers):
        if isinstance(key, str) and key.startswith(
            ("claw-eval-", "ce-mock-", "ce-sb-")
        ):
            del servers[key]
            removed.append(key)
    return removed


def _fix_tools(config: dict) -> list[str]:
    """Fix tools config: restore profile to 'coding', remove alsoAllow."""
    fixed = []
    tools = _safe_dict(config, "tools")
    if tools.get("profile") == "minimal":
        tools["profile"] = "coding"
        fixed.append("tools.profile → 'coding'")
    if "alsoAllow" in tools:
        del tools["alsoAllow"]
        fixed.append("removed tools.alsoAllow")
    return fixed


def _fix_processes() -> list[str]:
    """Kill leftover mock_services worker processes (SIGTERM, then SIGKILL)."""
    killed: list[str] = []
    procs = _find_mock_processes()
    if not procs:
        return killed

    # First pass: graceful SIGTERM
    for pid, cmd in procs:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            killed.append(f"already exited pid={pid}")
        except Exception as e:
            print(f"  ⚠️  Failed to SIGTERM {pid}: {e}")

    # Give them a moment to exit
    time.sleep(0.5)

    # Second pass: SIGKILL anything still alive
    for pid, cmd in _find_mock_processes():
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(f"killed pid={pid}: {cmd[:60]}")
        except ProcessLookupError:
            killed.append(f"already exited pid={pid}")
        except Exception as e:
            print(f"  ⚠️  Failed to SIGKILL {pid}: {e}")

    # Record gracefully-terminated ones too
    surviving_pids = {p for p, _ in _find_mock_processes()}
    for pid, cmd in procs:
        if pid not in surviving_pids and not any(str(pid) in k for k in killed):
            killed.append(f"terminated pid={pid}: {cmd[:60]}")

    return killed


def _fix_docker_containers() -> list[str]:
    """Remove leftover claw-eval Docker containers."""
    removed: list[str] = []
    try:
        result = subprocess.run(
            ["docker", "container", "ls", "-a", "-q",
             "--filter", "label=app=claw-eval"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return removed

    if result.returncode != 0 or not result.stdout.strip():
        return removed

    container_ids = result.stdout.strip().split()
    for cid in container_ids:
        try:
            rm_result = subprocess.run(
                ["docker", "rm", "-f", cid],
                capture_output=True, text=True, timeout=15,
            )
            if rm_result.returncode == 0:
                removed.append(f"removed container {cid}")
            else:
                print(f"  ⚠️  Failed to remove container {cid}: {rm_result.stderr.strip()}")
        except Exception as e:
            print(f"  ⚠️  Failed to remove container {cid}: {e}")

    return removed


def _remove_artifact_path(path: Path) -> None:
    """Remove a directory, symlink, or regular file artifact safely."""
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _fix_filesystem(config_path: str | Path | None = None) -> list[str]:
    """Remove leftover ce-runner directories and files."""
    removed = []
    openclaw_dir = resolve_openclaw_config_path(config_path).parent

    if not openclaw_dir.is_dir():
        return []

    # Remove workspace-claweval-* directories, symlinks, or stray files
    for d in sorted(openclaw_dir.iterdir()):
        if d.name.lower().startswith("workspace-claweval-"):
            try:
                _remove_artifact_path(d)
                removed.append(f"removed {d}")
            except OSError as e:
                print(f"  ⚠️  Failed to remove {d}: {e}")

    # Remove agents/claweval-* directories, symlinks, or stray files
    agents_dir = openclaw_dir / "agents"
    if agents_dir.is_dir():
        for d in sorted(agents_dir.iterdir()):
            if d.name.lower().startswith("claweval-"):
                try:
                    _remove_artifact_path(d)
                    removed.append(f"removed {d}")
                except OSError as e:
                    print(f"  ⚠️  Failed to remove {d}: {e}")

    # Remove mcporter/claw-eval-*.json files
    mcporter_dir = openclaw_dir / "mcporter"
    if mcporter_dir.is_dir():
        for f in sorted(mcporter_dir.iterdir()):
            name_lower = f.name.lower()
            if name_lower.startswith("claw-eval-") and name_lower.endswith(".json"):
                try:
                    f.unlink()
                    removed.append(f"removed {f}")
                except OSError as e:
                    print(f"  ⚠️  Failed to remove {f}: {e}")

    return removed


def fix_env(config_path: str | Path | None = None) -> bool:
    """Perform cleanup of all ce-runner artifacts. Returns True on success."""
    actions: list[str] = []
    resolved_config = resolve_openclaw_config_path(config_path)

    if not resolved_config.exists():
        print(f"  Config not found: {resolved_config}, skipping config cleanup")
    else:
        config, load_err = _load_config_dict(resolved_config)
        if load_err is not None or config is None:
            print(f"  ⚠️  {load_err}, skipping destructive config rewrite")
        else:
            # Remove claweval- agents from config (in-place mutation)
            removed_agents = _fix_agents(config)
            for aid in removed_agents:
                actions.append(f"deleted agent: {aid}")

            # Remove claw-eval- MCP servers from config
            removed_servers = _fix_mcp_servers(config)
            for key in removed_servers:
                actions.append(f"removed mcp.server: {key}")

            # Fix tools config
            fixed_tools = _fix_tools(config)
            for fix in fixed_tools:
                actions.append(f"fixed {fix}")

            # Write back if config changed
            if removed_agents or removed_servers or fixed_tools:
                atomic_write_config(resolved_config, config)
                actions.append(f"wrote updated config: {resolved_config}")

    # Kill leftover mock_services processes (must precede fs cleanup,
    # otherwise stale processes keep recreating sockets)
    proc_killed = _fix_processes()
    actions.extend(proc_killed)

    # Remove leftover Docker containers (must precede fs cleanup,
    # containers may hold ports needed by the next run)
    docker_removed = _fix_docker_containers()
    actions.extend(docker_removed)

    # Remove leftover filesystem artifacts
    fs_removed = _fix_filesystem(config_path) if config_path else _fix_filesystem()
    actions.extend(fs_removed)

    if actions:
        print(f"  Cleanup actions ({len(actions)}):")
        for action in actions:
            print(f"    ✓ {action}")

    # Final check to verify environment is clean
    remaining_config = check_config(config_path) if config_path else check_config()
    remaining_fs = (
        check_filesystem(config_path) if config_path else check_filesystem()
    )
    remaining_issues = (remaining_config + remaining_fs
                        + check_processes() + check_docker_containers())
    if remaining_issues:
        print(f"\n  ⚠️  {len(remaining_issues)} issue(s) remain after cleanup:")
        for issue in remaining_issues:
            print(f"    ✗ {issue}")
        return False

    if not actions:
        print("  Nothing to clean up")

    return True


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Check (and optionally fix) openclaw environment for ce-runner artifacts",
    )
    parser.add_argument("--fix", action="store_true",
                        help="Perform cleanup of ce-runner artifacts")
    parser.add_argument(
        "--config", "-c", default=None,
        help="Path to openclaw.json (default: $OPENCLAW_CONFIG or ~/.openclaw/openclaw.json)",
    )
    args = parser.parse_args()
    resolved_config = resolve_openclaw_config_path(args.config)

    if args.fix:
        print("Checking and fixing openclaw environment...")
    else:
        print("Checking openclaw environment...")
    print(f"Config: {resolved_config}")
    print()

    config_issues = check_config(args.config) if args.config else check_config()
    fs_issues = check_filesystem(args.config) if args.config else check_filesystem()
    proc_issues = check_processes()
    docker_issues = check_docker_containers()
    all_issues = config_issues + fs_issues + proc_issues + docker_issues

    if config_issues:
        print("Config issues:")
        for issue in config_issues:
            print(f"  ✗ {issue}")
        print()

    if fs_issues:
        print("Filesystem issues:")
        for issue in fs_issues:
            print(f"  ✗ {issue}")
        print()

    if proc_issues:
        print("Process issues:")
        for issue in proc_issues:
            print(f"  ✗ {issue}")
        print()

    if docker_issues:
        print("Docker container issues:")
        for issue in docker_issues:
            print(f"  ✗ {issue}")
        print()

    if not all_issues:
        print("✅ Environment is clean")
        sys.exit(0)

    if args.fix:
        print(f"\n❌ Found {len(all_issues)} issue(s). Running cleanup...")
        print()
        success = fix_env(args.config) if args.config else fix_env()
        if success:
            print("\n✅ Environment is now clean")
            sys.exit(0)
        else:
            print("\n❌ Cleanup incomplete")
            sys.exit(2)
    else:
        openclaw_dir = resolved_config.parent
        quoted_cfg = shlex.quote(str(resolved_config))
        quoted_dir = shlex.quote(str(openclaw_dir))
        print(f"❌ Found {len(all_issues)} issue(s)")
        print("\nCleanup with:")
        if args.config:
            print(f"  python scripts/check_openclaw_env.py --config {quoted_cfg} --fix")
        else:
            print("  python scripts/check_openclaw_env.py --fix")
        print("  or manually:")
        print("    openclaw agents delete claweval-<task_id> --force")
        print(f"    rm -rf {quoted_dir}/workspace-claweval-*")
        print(f"    rm -rf {quoted_dir}/agents/claweval-*")
        print(f"    rm -f {quoted_dir}/mcporter/claw-eval-*.json")
        print("    pkill -f mock_services")
        print("    docker rm -f $(docker container ls -aq --filter label=app=claw-eval)")
        sys.exit(1)


if __name__ == "__main__":
    main()
