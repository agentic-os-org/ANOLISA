#!/usr/bin/env python3
"""Sideload the desktop plugin without changing desktop settings."""

from __future__ import annotations

import sys

# Direct Python invocations must be as read-only as the wrappers' python3 -B.
sys.dont_write_bytecode = True

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MARKER = ".tokenless-qwenwork-owned.json"
OWNER = "tokenless/qwenwork"
RUNTIME_FILES = (
    ".qoder-plugin/plugin.json",
    "hooks/hooks.json",
    "hooks/run-hook.sh",
    "hooks/shared/rewrite_hook.py",
    "hooks/shared/compress_response_hook.py",
    "hooks/shared/hook_utils.py",
    "hooks/shared/hook_entry.py",
    "hooks/shared/hook_runtime.py",
    "hooks/shared/result_utils.py",
    "hook_adapter.py",
    "hooks/shared/tool_categories.json",
    "scripts/lifecycle.py",
    "scripts/detect.sh",
    "scripts/install.sh",
    "scripts/uninstall.sh",
)


class LifecycleError(RuntimeError):
    """An unsafe path, incomplete plugin, or failed lifecycle operation."""


def _absolute(value: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise LifecycleError(f"Expected a non-empty absolute path: {value!r}")
    path = Path(os.path.expanduser(value))
    if not path.is_absolute() or ".." in path.parts:
        raise LifecycleError(f"Expected an absolute path without '..': {value}")
    return path


def _check_directories(anchor: Path, destination: Path) -> None:
    for part in destination.relative_to(anchor).parts:
        anchor = anchor / part
        if anchor.is_symlink():
            raise LifecycleError(f"Refusing symlink in managed path: {anchor}")
        if anchor.exists() and not anchor.is_dir():
            raise LifecycleError(f"Expected a directory: {anchor}")


def _paths() -> tuple[Path, Path, Path]:
    raw_home_env = os.environ.get("HOME")
    if raw_home_env is None or not raw_home_env.strip():
        raw_home_env = str(Path.home())
    raw_home = _absolute(raw_home_env)
    # HOME is the trusted anchor: /var -> /private/var on macOS is not an
    # unsafe link inside our managed boundary.
    home = raw_home.resolve()
    configured = os.environ.get("TOKENLESS_QWENWORK_HOME")
    if configured is not None:
        if not configured.strip():
            raise LifecycleError("TOKENLESS_QWENWORK_HOME must not be empty")
        data = _absolute(configured)
        if not data.name or data == data.parent:
            raise LifecycleError(
                f"Refusing filesystem root for TOKENLESS_QWENWORK_HOME: {data}"
            )
    else:
        data = raw_home / ".qwenworkcn"
    for candidate in (raw_home, home):
        try:
            relative = data.relative_to(candidate)
        except ValueError:
            continue
        data = home / relative
        anchor = home
        break
    else:
        # For an explicit external data root, its parent is caller-selected;
        # the root itself and every managed child must still be real directories.
        anchor = data.parent.resolve()
        data = anchor / data.name
    target = data / "plugins-custom" / "tokenless"
    _check_directories(anchor, target)
    return home, data, target


def _resolve_powershell() -> str:
    found = shutil.which("powershell.exe")
    if found:
        return found
    system_root = (
        os.environ.get("SystemRoot")
        or os.environ.get("WINDIR")
        or r"C:\Windows"
    )
    fallback = (
        Path(system_root)
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    if fallback.is_file():
        return str(fallback)
    raise LifecycleError(
        "powershell.exe not found on PATH or under SystemRoot; "
        "cannot read QwenWorkCN.exe version"
    )


def _application(home: Path) -> tuple[Path, str]:
    override = os.environ.get("TOKENLESS_QWENWORK_APP")
    if platform.system() == "Windows":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if override is None:
            if not local_app_data or not local_app_data.strip():
                raise LifecycleError("LOCALAPPDATA is unavailable; set TOKENLESS_QWENWORK_APP")
            base = _absolute(local_app_data) / "Programs/QwenWorkCN"
        else:
            base = _absolute(override)
        candidates: list[Path] = []
        try:
            if (base / "QwenWorkCN.exe").is_file():
                candidates = [base]
            elif base.is_dir():
                # Use iterdir() rather than glob("*") so directory read errors raise
                # OSError here (also including any dot-prefixed subdirectories).
                candidates = list(base.iterdir())
        except OSError as error:
            raise LifecycleError(
                f"Cannot inspect QwenWorkCN installation directory {base}: {error}"
            ) from error
        apps_with_mtime: list[tuple[int, Path]] = []
        for path in candidates:
            exe = path / "QwenWorkCN.exe"
            try:
                if exe.is_file():
                    apps_with_mtime.append((exe.stat().st_mtime_ns, path))
            except OSError:
                continue
        if not apps_with_mtime:
            raise LifecycleError(f"QwenWorkCN.exe not found under {base}; set TOKENLESS_QWENWORK_APP")
        _, app = max(apps_with_mtime, key=lambda item: item[0])
        powershell = _resolve_powershell()
        result = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop'; "
                "$vi=(Get-Item -LiteralPath $env:TOKENLESS_QWENWORK_EXE).VersionInfo; "
                "if ($vi.ProductVersion -and $vi.ProductVersion.Trim()) { $vi.ProductVersion } "
                "else { $vi.FileVersion }",
            ],
            env={**os.environ, "TOKENLESS_QWENWORK_EXE": str(app / "QwenWorkCN.exe")},
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        version = result.stdout.strip()
        if not version:
            raise LifecycleError(
                f"Missing ProductVersion and FileVersion in {app / 'QwenWorkCN.exe'}"
            )
        return app, version
    candidates = (
        [_absolute(override)]
        if override is not None
        else [Path("/Applications/QwenWorkCN.app"), home / "Applications/QwenWorkCN.app"]
    )
    app = next((path for path in candidates if path.is_dir()), None)
    if app is None:
        raise LifecycleError("QwenWorkCN.app not found; checked: " + ", ".join(map(str, candidates)))
    info_path = app / "Contents/Info.plist"
    try:
        with info_path.open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException) as error:
        raise LifecycleError(f"Cannot read app metadata {info_path}: {error}") from error
    if not isinstance(info, dict) or info.get("CFBundleIdentifier") != "cn.qwenwork.desktop.mac":
        raise LifecycleError(
            f"Unexpected bundle identifier in {info_path}; expected cn.qwenwork.desktop.mac"
        )
    version = info.get("CFBundleShortVersionString")
    if not isinstance(version, str) or not version.strip():
        raise LifecycleError(f"Missing CFBundleShortVersionString in {info_path}")
    return app, version


def _ignored(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name == "__pycache__" or name == MARKER or name.endswith((".pyc", ".in"))
    }


def _check_source(root: Path, relative: Path = Path()) -> None:
    directory = root / relative
    for path in directory.iterdir():
        if path.name in _ignored(str(directory), [path.name]):
            continue
        child = relative / path.name
        if path.is_symlink():
            if child != Path("hooks/shared") or os.readlink(path) != "../../common/hooks":
                raise LifecycleError(f"Refusing unexpected source symlink: {path}")
            if not path.is_dir():
                raise LifecycleError(f"Missing shared hook directory: {path}")
        if path.is_dir():
            _check_source(root, child)
        elif not stat.S_ISREG(path.lstat().st_mode):
            raise LifecycleError(f"Refusing non-regular source resource: {path}")


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LifecycleError(f"Cannot read JSON resource {path}: {error}") from error
    if not isinstance(value, dict):
        raise LifecycleError(f"Expected a JSON object: {path}")
    return value


def _validate_hooks_manifest(hooks_path: Path) -> dict:
    manifest = _read_json(hooks_path)
    hooks_map = manifest.get("hooks")
    if not isinstance(hooks_map, dict):
        raise LifecycleError(
            f"Invalid hooks manifest structure (missing 'hooks' object): {hooks_path}"
        )
    for event_name, groups in hooks_map.items():
        if not isinstance(event_name, str) or not isinstance(groups, list):
            raise LifecycleError(
                f"Invalid hooks manifest structure for event {event_name!r}: {hooks_path}"
            )
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise LifecycleError(
                    f"Invalid hooks manifest group under {event_name!r}: {hooks_path}"
                )
            for hook in group["hooks"]:
                if not isinstance(hook, dict):
                    raise LifecycleError(
                        f"Invalid hook entry under {event_name!r}: {hooks_path}"
                    )
                hook_type = hook.get("type")
                if hook_type is not None and not isinstance(hook_type, str):
                    raise LifecycleError(
                        f"Invalid hook type under {event_name!r}: {hooks_path}"
                    )
                if hook_type in (None, "command"):
                    command = hook.get("command")
                    if not isinstance(command, str) or not command.strip():
                        raise LifecycleError(
                            f"Invalid command hook entry under {event_name!r}: {hooks_path}"
                        )
    return manifest


def _validate_runtime(root: Path) -> None:
    for relative in RUNTIME_FILES:
        path = root / relative
        if not path.is_file() or not os.access(path, os.R_OK):
            raise LifecycleError(
                f"Missing or unreadable runtime resource: {path}; "
                "build/stamp adapter templates before installing"
            )
    manifest_path = root / ".qoder-plugin/plugin.json"
    manifest = _read_json(manifest_path)
    if (
        manifest.get("name") != "tokenless"
        or not isinstance(manifest.get("version"), str)
        or not manifest["version"].strip()
        or "@" in manifest["version"]
    ):
        raise LifecycleError(f"Invalid or unstamped plugin manifest: {manifest_path}")
    _validate_hooks_manifest(root / "hooks/hooks.json")
    _read_json(root / "hooks/shared/tool_categories.json")


def _dependencies(root: Path) -> None:
    path = root / "hooks/shared/hook_utils.py"
    spec = importlib.util.spec_from_file_location("qwenwork_hook_utils", path)
    if spec is None or spec.loader is None:
        raise LifecycleError(f"Cannot load shared binary resolver: {path}")
    utils = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(utils)
    tokenless = utils.resolve_binary("tokenless")
    if not tokenless:
        raise LifecycleError("tokenless binary not found; install Tokenless separately, then retry")
    print(f"Tokenless: {tokenless}")
    _data_directory_notice(utils.resolve_data_directory)


def _data_directory_notice(resolve_directory: Callable[[], str]) -> None:
    configured = os.environ.get("TOKENLESS_DATA_DIR")
    source = "TOKENLESS_DATA_DIR" if configured else "default"
    try:
        directory = resolve_directory()
    except (OSError, ValueError, RuntimeError) as error:
        directory = f"unavailable; configured value: {configured!r}"
        print(
            f"WARNING: {error}; workspace Shell "
            "hooks pass through without creating a data directory.",
            file=sys.stderr,
        )
    print(f"Tokenless data directory (current process): {directory} ({source})")
    print(
        "This reports the current process configuration only; it does not test "
        "sandbox write access or verify the desktop process environment."
    )
    print(
        "If the Shell sandbox cannot write to the data directory, RTK statistics "
        "and execution receipts may be missing while commands can still run. "
        "Hook-side compression statistics use the Hook process permissions."
    )
    print("RTK's native database uses its own path configuration, independently of Tokenless.")


def _make_owner_writable(root: Path) -> None:
    """Ensure copied or owned entries allow owner write/traverse before edits or removal."""
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise LifecycleError(f"Refusing symlink in managed tree: {current}")
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            desired = mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
            if desired != mode:
                current.chmod(desired)
            stack.extend(sorted(current.iterdir()))
        elif stat.S_ISREG(metadata.st_mode):
            desired = mode | stat.S_IRUSR | stat.S_IWUSR
            if desired != mode:
                current.chmod(desired)


def _rmtree_owned(root: Path) -> None:
    """Remove an owned directory tree without leaving partial files behind on read-only modes."""
    if root.is_symlink():
        raise LifecycleError(f"Refusing symlink removal target: {root}")
    _make_owner_writable(root)
    shutil.rmtree(root)


def _uninstall_owned(data: Path, target: Path) -> None:
    """Move an owned plugin out of plugins-custom on a best-effort basis before removal."""
    try:
        trash_stage = Path(tempfile.mkdtemp(prefix=".tokenless-uninstall-", dir=str(data)))
    except OSError:
        _rmtree_owned(target)
        return
    staged_target = trash_stage / "plugin"
    try:
        if not target.is_symlink():
            target_mode = stat.S_IMODE(target.lstat().st_mode)
            required_root = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
            if (target_mode & required_root) != required_root:
                target.chmod(target_mode | required_root)
        os.replace(target, staged_target)
    except OSError as move_error:
        shutil.rmtree(trash_stage, ignore_errors=True)
        print(
            f"[tokenless] WARNING: could not move {target} aside before removal "
            f"({move_error}); falling back to in-place deletion (if removal fails, "
            "close QwenWorkCN and retry).",
            file=sys.stderr,
        )
        _rmtree_owned(target)
        return
    try:
        _rmtree_owned(trash_stage)
    except (OSError, LifecycleError) as error:
        print(
            f"[tokenless] WARNING: removed {target}, but cleanup of {trash_stage} "
            f"failed ({error}); delete that directory manually.",
            file=sys.stderr,
        )


def _inventory(root: Path) -> dict:
    entries = {}

    def visit(path: Path) -> None:
        relative = path.relative_to(root).as_posix()
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            entries[relative] = {"kind": "directory", "mode": mode}
            for child in sorted(path.iterdir()):
                if child != root / MARKER:
                    visit(child)
        elif stat.S_ISREG(metadata.st_mode) and (
            metadata.st_nlink == 1
            # Virtual/network mounts (e.g. FUSE/sshfs, virtiofs, or WinFsp/SMB)
            # may leave st_nlink unpopulated as 0; hard links report st_nlink > 1.
            or metadata.st_nlink == 0
        ):
            entries[relative] = {
                "kind": "file", "mode": mode,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        else:
            raise LifecycleError(f"Refusing symlink, hard link or special file in plugin: {path}")

    visit(root)
    return entries


def _owned(root: Path) -> dict | None:
    if root.is_symlink():
        raise LifecycleError(f"Refusing symlink target: {root}")
    if not root.exists():
        return None
    marker = root / MARKER
    if not root.is_dir() or not marker.is_file() or marker.is_symlink():
        raise LifecycleError(f"Foreign plugin conflict (no owned marker): {root}")
    metadata = marker.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise LifecycleError(f"Refusing non-regular owned marker: {marker}")
    if metadata.st_nlink > 1:
        raise LifecycleError(f"Refusing hard-linked owned marker: {marker}")
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LifecycleError(f"Invalid owned marker: {marker}: {error}") from error
    if (
        not isinstance(recorded, dict)
        or set(recorded) != {"owner", "schema", "entries"}
        or recorded["owner"] != OWNER
        or recorded["schema"] != 1
        or not isinstance(recorded["entries"], dict)
        or not all(
            isinstance(key, str) and isinstance(val, dict)
            for key, val in recorded["entries"].items()
        )
    ):
        raise LifecycleError(f"Foreign or invalid owned marker: {marker}")
    actual = _inventory(root)
    if actual != recorded["entries"]:
        changed = sorted(
            key for key in actual.keys() | recorded["entries"].keys()
            if actual.get(key) != recorded["entries"].get(key)
        )
        raise LifecycleError(
            f"Plugin modified; refusing to overwrite or remove {root}: {', '.join(changed[:5])}"
        )
    return actual


def _install(data: Path, target: Path, previous: dict | None) -> None:
    data.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(exist_ok=True)
    _paths()
    if data.stat().st_dev != target.parent.stat().st_dev:
        raise LifecycleError(f"Staging root {data} and scanner {target.parent} must share a filesystem")
    stage = Path(tempfile.mkdtemp(prefix=".tokenless-stage-", dir=str(data)))
    new = stage / "plugin"
    backup = stage / "previous"
    try:
        shutil.copytree(PLUGIN_ROOT, new, symlinks=False, ignore=_ignored)
        # POSIX rename(2) across parent directories updates new/.. and requires
        # owner write on the top-level directory itself; inner files and
        # subdirectories retain their shipped modes.
        new_mode = stat.S_IMODE(new.lstat().st_mode)
        required_root = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
        if (new_mode & required_root) != required_root:
            new.chmod(new_mode | required_root)
        if platform.system() == "Windows":
            hooks_file = new / "hooks/hooks.json"
            hooks = _validate_hooks_manifest(hooks_file)
            hooks["hooks"].pop("PreToolUse", None)
            python = sys.executable.replace("'", "''")
            for group in hooks["hooks"].get("PostToolUse", []):
                for hook in group["hooks"]:
                    if hook.get("type") in (None, "command"):
                        hook["shell"] = "powershell"
                        hook["command"] = (
                            f"& '{python}' -X utf8 -B "
                            f'"${{env:QODER_PLUGIN_ROOT}}/hooks/shared/compress_response_hook.py" --agent-id qwenwork'
                        )
            _make_owner_writable(hooks_file)
            hooks_file.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        _validate_runtime(new)
        entries = _inventory(new)
        marker = new / MARKER
        marker.write_text(
            json.dumps({"owner": OWNER, "schema": 1, "entries": entries}, indent=2) + "\n",
            encoding="utf-8",
        )
        marker.chmod(0o600)
        _paths()
        if _owned(target) != previous:
            raise LifecycleError(f"Plugin changed during installation: {target}")
        if entries != previous:
            if previous is not None:
                os.replace(target, backup)
            try:
                os.replace(new, target)
            except OSError as publish_error:
                if previous is not None:
                    try:
                        if os.path.lexists(target):
                            raise LifecycleError(f"Rollback destination is occupied: {target}")
                        os.replace(backup, target)
                    except (OSError, LifecycleError) as rollback_error:
                        raise LifecycleError(
                            f"Publish failed: {publish_error}; rollback failed: {rollback_error}; "
                            f"previous plugin retained at {backup}; new plugin at {new}"
                        ) from rollback_error
                    raise LifecycleError(
                        f"Publish failed: {publish_error}; previous plugin restored to {target}"
                    ) from publish_error
                raise
        if backup.exists():
            if _owned(backup) != previous:
                raise LifecycleError(f"Backup changed; retained at {backup}")
        _rmtree_owned(stage)
    except (OSError, ValueError, LifecycleError) as error:
        raise LifecycleError(
            f"Install incomplete: {error}; recovery files retained at {stage}; target: {target}"
        ) from error


def main(argv: list[str] | None = None) -> int:
    """Run a read-only probe, explicit sideload, or ownership-checked removal."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("detect", "install", "uninstall"))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("ANOLISA_DRY_RUN") == "1",
        help="validate without writing any files (also the default under ANOLISA_DRY_RUN=1)",
    )
    args = parser.parse_args(argv)
    try:
        home, data, target = _paths()
        if args.action == "uninstall":
            if _owned(target) is None:
                print(f"Already absent: {target}")
            elif args.dry_run:
                print(f"DRY-RUN: would remove owned plugin {target}")
            else:
                _uninstall_owned(data, target)
                print(
                    f"Removed sideloaded plugin: {target}. "
                    "Restart QwenWorkCN and open a new session."
                )
            return 0
        if platform.system() not in ("Darwin", "Windows"):
            raise LifecycleError("QwenWorkCN sideloading supports macOS and Windows only")
        app, version = _application(home)
        print(f"QwenWorkCN: {app} (version {version})")
        if platform.system() == "Windows":
            versions = {"1.3.2", "1.3.2.0"}
            baseline = "1.3.2 Windows local mode"
        else:
            versions = {"1.2.5", "1.3.2"}
            baseline = "1.2.5 native Bash and 1.3.2 workspace Shell"
        print(f"Compatibility baselines: QwenWorkCN {baseline}; check plugin activation in the UI.")
        if version not in versions:
            print(
                f"WARNING: version {version} is outside the {baseline} baselines; "
                "compatibility is unverified.",
                file=sys.stderr,
            )
        _check_source(PLUGIN_ROOT)
        _validate_runtime(PLUGIN_ROOT)
        _dependencies(PLUGIN_ROOT)
        for source in (PLUGIN_ROOT.resolve(), (PLUGIN_ROOT / "hooks/shared").resolve()):
            if data == source or source in data.parents:
                raise LifecycleError(f"Staging root must be outside plugin source: {data}")
        previous = _owned(target)
        if args.action == "detect":
            status = "sideloaded" if previous is not None else "not sideloaded"
            print(f"Resources ready; plugin {status}: {target}. Enablement is not checked.")
        elif args.dry_run:
            print(f"DRY-RUN: would sideload plugin to {target}; no files changed.")
        else:
            _install(data, target, previous)
            print(
                f"Sideloaded: {target}. Restart QwenWorkCN, open a new session, "
                "and enable the plugin in the UI if needed. Enablement is not checked."
            )
        return 0
    except (LifecycleError, OSError, ValueError, ImportError, SyntaxError, subprocess.CalledProcessError) as error:
        print(f"[tokenless] ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
