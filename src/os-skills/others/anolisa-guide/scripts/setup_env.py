#!/usr/bin/env python3
"""
setup_env.py - 创建独立的 Python 虚拟环境并安装依赖

环境位置: ~/.cache/anolisa/.venv/
安装依赖: requests, beautifulsoup4, markdownify

使用方式:
    python3 setup_env.py                    # 创建虚拟环境
    python3 setup_env.py --check            # 检查环境状态
    python3 setup_env.py --force            # 强制重建

SKILL.md 指导:
    在执行 check_docs.py 前，AI 应先调用此脚本确保环境就绪
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


def _abspath_path(path: Path) -> Path:
    """Normalize a path to absolute form without resolving symlinks."""
    return Path(os.path.abspath(os.fspath(path)))


def _resolve_user_home() -> Path:
    """Anchor HOME once so the parent and its cwd-shifted children agree.

    An empty HOME resolved against the parent's working directory while the
    child (spawned with cwd=SCRIPT_DIR) resolved it against the script
    directory; the passwd entry keeps both processes on one cache root.
    """
    raw = os.environ.get("HOME", "")
    if raw and os.path.isabs(raw):
        return Path(raw)
    if raw:
        # Relative HOME: anchor it once here and pass the absolute value on.
        return Path(os.path.abspath(raw))
    try:
        import pwd
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        pw_dir = ""
    if isinstance(pw_dir, str) and os.path.isabs(pw_dir) and pw_dir.strip(os.sep):
        return Path(pw_dir)
    try:
        expanded = os.path.expanduser("~")
    except OSError:
        expanded = ""
    if os.path.isabs(expanded) and expanded.strip(os.sep):
        return Path(expanded)
    # No usable home to anchor to: never fall back to the caller's cwd.
    uid = getattr(os, "getuid", lambda: 0)()
    return Path(tempfile.gettempdir()) / f"anolisa-guide-{uid}"


# 用户缓存目录
USER_CACHE_DIR = _resolve_user_home() / ".cache" / "anolisa"

# 文档缓存目录
CACHE_DIR = USER_CACHE_DIR / "skills" / "anolisa-guide" / "reference"

# 虚拟环境目录
VENV_DIR = USER_CACHE_DIR / ".venv"

# 需要校验安全性的虚拟环境受管子目录
VENV_MANAGED_SUBDIRS = ("bin", "lib", "lib64", "include", "share", "Scripts")

# 需要安装的依赖
DEPENDENCIES = ["requests", "beautifulsoup4", "markdownify>=1.2.0"]

# Probe the crawler's imports and the heading hook GuideConverter overrides.
# Older markdownify versions can import but collapse spaces in commands.
VENV_PROBE = (
    "from requests import get, HTTPError; "
    "from bs4 import BeautifulSoup; "
    "from markdownify import MarkdownConverter, markdownify; "
    "MarkdownConverter.convert_hN"
)

# 子进程超时配置（秒）
VENV_CREATE_TIMEOUT = 60
PIP_INSTALL_TIMEOUT = 120
VENV_LOCK_TIMEOUT = 120.0
INHERITED_LOCK_FD_ENV = "ANOLISA_GUIDE_LOCK_FD"


def acquire_dir_lock(lock_dir: Path, timeout: Optional[float] = None) -> Tuple[Optional[int], bool]:
    if fcntl is None:
        return -1, False
    deadline = time.monotonic() + max(0.0, VENV_LOCK_TIMEOUT if timeout is None else timeout)
    waited = False
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    target = _abspath_path(lock_dir)
    while True:
        fd = os.open(str(target), flags)
        try:
            if 0 <= fd <= 2:
                # Keep the directory lock off stdio descriptors when 0/1/2 is closed.
                dup_cmd = getattr(fcntl, "F_DUPFD_CLOEXEC", fcntl.F_DUPFD)
                new_fd = fcntl.fcntl(fd, dup_cmd, 3)
                try:
                    if dup_cmd == fcntl.F_DUPFD:
                        os.set_inheritable(new_fd, False)
                except BaseException:
                    try:
                        os.close(new_fd)
                    except OSError:
                        pass
                    raise
                os.close(fd)
                fd = new_fd
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, waited
        except BlockingIOError:
            try:
                os.close(fd)
            except OSError:
                pass
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        if time.monotonic() >= deadline:
            return None, True
        waited = True
        time.sleep(0.05)


def inherited_dir_lock_matches(lock_dir: Path, env_var: str = INHERITED_LOCK_FD_ENV) -> bool:
    raw = os.environ.get(env_var, "").strip()
    if not raw or not raw.isascii() or not raw.isdigit():
        return False
    target = _abspath_path(lock_dir)
    try:
        fs, ds = os.fstat(int(raw)), os.lstat(str(target))
    except (OSError, OverflowError, ValueError):
        return False
    return fs.st_dev == ds.st_dev and fs.st_ino == ds.st_ino


def release_dir_lock(fd) -> None:
    if fd is not None and fd >= 0:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return False
        return False
    if os.name == "nt":
        try:
            return os.lstat(path).st_reparse_tag == _JUNCTION_REPARSE_TAG
        except OSError:
            return False
    return False


def _inspect_dir_path(path: Path) -> Tuple[bool, Optional[OSError]]:
    """Return (is_unsafe, stat_error) for a managed directory path, failing closed on OSError."""
    try:
        if _is_link_or_junction(path):
            return True, None
        if not path.exists():
            # Since Python 3.14, exists() hides permission and I/O errors too.
            path.lstat()
        return not path.is_dir(), None
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return True, exc


def _output_path(path: Path) -> str:
    """Recover UTF-8 path bytes decoded with surrogateescape under LC_ALL=C."""
    if sys.getfilesystemencoding() == "ascii":
        try:
            return os.fsencode(path).decode("utf-8")
        except UnicodeError:
            pass
    return str(path)


def _configure_stdio_utf8() -> None:
    """Ensure stdout/stderr can emit UTF-8 diagnostics under ASCII locales."""
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if not encoding:
            continue
        if encoding.lower().replace("-", "") == "utf8":
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (AttributeError, OSError, ValueError):
                pass


def _remove_venv_entry(path: Path) -> None:
    """Remove a venv file, symlink/junction, or real directory without following links."""
    if _is_link_or_junction(path) or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _stage_existing_venv_backup(venv_dir: Path, *, force: bool = True) -> Path | None:
    """Move an existing real venv directory aside before rebuilding."""
    if _is_link_or_junction(venv_dir) or venv_dir.is_file():
        if not force:
            raise OSError(f"refusing to replace non-directory: {venv_dir}")
        venv_dir.unlink()
        return None
    if not venv_dir.exists():
        return None
    backup_dir = venv_dir.parent / f".{venv_dir.name}.backup.{os.getpid()}"
    if _is_link_or_junction(backup_dir):
        raise OSError(f"refusing to use symlinked backup path: {backup_dir}")
    # A reused PID can name the only working copy left by an interrupted rebuild.
    if backup_dir.exists():
        raise OSError(f"refusing to overwrite previous backup: {backup_dir}")
    os.replace(venv_dir, backup_dir)
    return backup_dir


def _restore_or_cleanup_failed_venv(
    venv_dir: Path,
    backup_dir: Path | None,
    *,
    clean_partial: bool,
) -> None:
    """Remove partial rebuild output and restore any backed-up venv directory."""
    if clean_partial:
        try:
            if _is_link_or_junction(venv_dir) or venv_dir.exists():
                _remove_venv_entry(venv_dir)
        except OSError:
            pass
    if backup_dir is not None:
        try:
            if not _is_link_or_junction(backup_dir) and backup_dir.exists():
                os.replace(backup_dir, venv_dir)
        except OSError:
            pass


def _cleanup_venv_backup(backup_dir: Path | None) -> None:
    """Delete the temporary backup directory after a forced rebuild succeeds."""
    if backup_dir is not None:
        try:
            if not _is_link_or_junction(backup_dir) and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        except OSError:
            pass


def _has_safe_venv_dirs() -> bool:
    """Return True when the cache ancestor and VENV_DIR, its parent, and bin are safe directories."""
    if _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR):
        return False
    try:
        return all(
            not _is_link_or_junction(p) and p.is_dir()
            for p in (VENV_DIR.parent, VENV_DIR, VENV_DIR / "bin")
        )
    except OSError:
        return False


def _probe_unsafe_venv_subdirs(venv_dir: Path) -> bool:
    for name in VENV_MANAGED_SUBDIRS:
        subdir = venv_dir / name
        if _is_link_or_junction(subdir):
            if name == "lib64" and subdir.is_symlink():
                try:
                    target = os.readlink(str(subdir))
                except OSError:
                    return True
                lib_dir = venv_dir / "lib"
                if (
                    target == "lib"
                    and not _is_link_or_junction(lib_dir)
                    and (not lib_dir.exists() or lib_dir.is_dir())
                ):
                    continue
            return True
        if subdir.exists() and not subdir.is_dir():
            return True
    cfg_path = venv_dir / "pyvenv.cfg"
    return _is_link_or_junction(cfg_path) or (cfg_path.exists() and cfg_path.is_dir())


def _has_unsafe_venv_subdirs(venv_dir: Path) -> bool:
    """Return True if a managed venv subdir or pyvenv.cfg is an unsafe symlink, wrong type, or inaccessible."""
    try:
        return _probe_unsafe_venv_subdirs(venv_dir)
    except OSError:
        return True


def _has_unsafe_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed parent is a symlink, non-directory, or inaccessible."""
    candidates = [cache_dir, cache_dir.parent]
    try:
        rel = cache_dir.relative_to(base_dir)
        current = base_dir
        candidates.append(current)
        if base_dir.parent != base_dir:
            candidates.append(base_dir.parent)
        for part in rel.parts:
            current = current / part
            candidates.append(current)
    except ValueError:
        pass
    return any(_inspect_dir_path(path)[0] for path in candidates)


# PYTHONWARNINGS=error turns any import warning (for example urllib3's
# NotOpenSSLWarning) into a failed check_venv() probe, so the healthy venv is
# treated as broken and rebuilt with --clear. PYTHONINSPECT would leave an
# interactive prompt waiting on stdin for the venv/pip probes.
ISOLATED_PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS", "PYTHONINSPECT")
ISOLATED_PIP_ENV_PREFIX = "PIP_"
PRESERVED_PIP_ENV_VARS = ("PIP_INDEX_URL",)


def _strip_pip_env_overrides(env: Dict[str, str]) -> None:
    """Drop every PIP_* override except the preserved mirror index URL."""
    for key in list(env):
        if key.startswith(ISOLATED_PIP_ENV_PREFIX) and key not in PRESERVED_PIP_ENV_VARS:
            env.pop(key)


def _isolated_venv_env(strip_pip_overrides: bool = False) -> Dict[str, str]:
    """Return a copy of os.environ with venv-breaking Python/pip overrides removed."""
    env = dict(os.environ)
    for key in ISOLATED_PYTHON_ENV_VARS:
        env.pop(key, None)
    if strip_pip_overrides:
        _strip_pip_env_overrides(env)
    return env


def check_venv() -> bool:
    """检查虚拟环境是否存在且依赖已安装"""
    if not _has_safe_venv_dirs() or _has_unsafe_venv_subdirs(VENV_DIR):
        return False

    venv_python = get_venv_python()
    try:
        if not venv_python.exists() or not venv_python.is_file():
            return False
    except OSError:
        return False

    # 尝试导入依赖
    try:
        result = subprocess.run(
            [str(venv_python), "-c", VENV_PROBE],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            cwd=str(VENV_DIR),
            env=_isolated_venv_env(),
        )
        return result.returncode == 0
    except Exception:
        return False


def create_venv() -> bool:
    """创建虚拟环境"""
    if (
        _inspect_dir_path(VENV_DIR.parent)[0]
        or _inspect_dir_path(VENV_DIR)[0]
        or _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR)
    ):
        return False

    try:
        venv_exists = VENV_DIR.exists()
    except OSError:
        return False

    if venv_exists and _has_unsafe_venv_subdirs(VENV_DIR):
        return False

    try:
        VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    python = sys.executable
    if sys.prefix != sys.base_prefix and _abspath_path(Path(sys.prefix)) == VENV_DIR:
        # Staging this very environment moved sys.executable into the backup.
        # Use the base interpreter even when the venv contains a copied binary.
        python = getattr(sys, "_base_executable", None) or python
    cmd = [python, "-m", "venv"]
    if venv_exists:
        cmd.append("--clear")
    cmd.append(str(VENV_DIR))

    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=VENV_CREATE_TIMEOUT,
            cwd=str(VENV_DIR.parent),
            env=_isolated_venv_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0


def install_dependencies() -> bool:
    """安装依赖"""
    if not _has_safe_venv_dirs() or _has_unsafe_venv_subdirs(VENV_DIR):
        return False

    venv_python = get_venv_python()
    try:
        if not venv_python.exists() or not venv_python.is_file():
            return False
    except OSError:
        return False

    try:
        result = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
            + DEPENDENCIES,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PIP_INSTALL_TIMEOUT,
            cwd=str(VENV_DIR),
            env=_isolated_venv_env(strip_pip_overrides=True),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0


def get_venv_python() -> Path:
    """获取虚拟环境的 Python 路径"""
    return VENV_DIR / "bin" / "python"


def _report_error(message: str) -> None:
    """Write a failure diagnostic to stderr so callers like check_docs capture it."""
    print(f"[失败] {message}", file=sys.stderr)


def _ensure_safe_parent_dir(parent_dir: Path) -> None:
    """Abort with a stderr diagnostic when VENV_DIR's parent is unsafe or unreadable."""
    unsafe_parent, parent_err = _inspect_dir_path(parent_dir)
    if parent_err is not None:
        _report_error(f"无法访问虚拟环境父目录: {parent_dir} ({parent_err})")
        sys.exit(1)
    if unsafe_parent:
        _report_error(f"虚拟环境父目录不安全: {parent_dir}")
        sys.exit(1)


def main(argv: Optional[Sequence[str]] = None) -> None:
    import argparse

    _configure_stdio_utf8()

    parser = argparse.ArgumentParser(description="创建虚拟环境", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅检查状态")
    mode.add_argument("--force", action="store_true", help="强制重建")
    args = parser.parse_args(argv)

    # 仅检查
    if args.check:
        if check_venv():
            print(_output_path(get_venv_python()))
            sys.exit(0)
        else:
            print("NOT_READY")
            sys.exit(1)
    if not args.force and check_venv():
        print(f"[跳过] 虚拟环境已就绪: {_output_path(get_venv_python())}")
        sys.exit(0)
    _ensure_safe_parent_dir(VENV_DIR.parent)
    if _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR):
        _report_error(f"缓存路径不安全: {CACHE_DIR}")
        sys.exit(1)
    try:
        VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
        lock_fd, _ = acquire_dir_lock(VENV_DIR.parent)
    except OSError as e:
        _report_error(f"无法锁定或创建虚拟环境父目录: {e}")
        sys.exit(1)
    if lock_fd is None:
        _report_error(f"虚拟环境正被其他进程更新，等待超时: {VENV_DIR}")
        sys.exit(1)
    try:
        _run_locked_setup(args)
    finally:
        release_dir_lock(lock_fd)


def _run_locked_setup(args):
    backup_dir: Path | None = None

    # 强制重建
    if args.force:
        clean_partial = True
        _ensure_safe_parent_dir(VENV_DIR.parent)
        if _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR):
            _report_error(f"缓存路径不安全: {CACHE_DIR}")
            sys.exit(1)
        try:
            if _is_link_or_junction(VENV_DIR) or VENV_DIR.exists():
                backup_dir = _stage_existing_venv_backup(VENV_DIR)
        except OSError as e:
            _report_error(f"无法清理旧虚拟环境: {e}")
            sys.exit(1)
    else:
        # Until the original tree is safely staged, it is not partial output.
        clean_partial = False

    ready_before_setup = False
    failure_message: str | None = None
    try:
        # 检查是否已就绪
        if check_venv():
            ready_before_setup = True
        else:
            if not args.force:
                # A repair must validate the original tree before moving it
                # out of create_venv's view. A failed probe may be transient.
                _ensure_safe_parent_dir(VENV_DIR.parent)
                if (
                    _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR)
                    or _inspect_dir_path(VENV_DIR)[0]
                    or _has_unsafe_venv_subdirs(VENV_DIR)
                ):
                    _report_error("虚拟环境或缓存路径不安全")
                    sys.exit(1)
                try:
                    backup_dir = _stage_existing_venv_backup(VENV_DIR, force=False)
                except OSError as e:
                    _report_error(f"无法备份旧虚拟环境: {e}")
                    sys.exit(1)
                clean_partial = True
            # 创建虚拟环境
            print(f"[创建] {_output_path(VENV_DIR)}")
            if not create_venv():
                failure_message = "创建虚拟环境失败"
            else:
                # 安装依赖
                print(f"[安装] {', '.join(DEPENDENCIES)}")
                if not install_dependencies():
                    failure_message = "安装依赖失败"
                elif not check_venv():
                    failure_message = "安装后无法导入虚拟环境依赖"
    except BaseException:
        _restore_or_cleanup_failed_venv(
            VENV_DIR, backup_dir, clean_partial=clean_partial
        )
        raise

    if ready_before_setup:
        _cleanup_venv_backup(backup_dir)
        print(f"[跳过] 虚拟环境已就绪: {_output_path(get_venv_python())}")
        sys.exit(0)
    if failure_message is not None:
        _restore_or_cleanup_failed_venv(
            VENV_DIR, backup_dir, clean_partial=clean_partial
        )
        _report_error(failure_message)
        sys.exit(1)

    _cleanup_venv_backup(backup_dir)

    # 输出 Python 路径供后续使用
    print(f"[完成] {_output_path(get_venv_python())}")
    sys.exit(0)


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            if devnull != target:
                os.dup2(devnull, target)
        finally:
            if devnull != target:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli(argv: Optional[Sequence[str]] = None) -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    code = 0
    try:
        main(argv)
    except BrokenPipeError as error:
        return _report_stdout_failure("environment status", error)
    except SystemExit as error:
        if isinstance(error.code, str):
            sys.stderr.write(error.code + "\n")
            code = 1
        elif error.code not in (None, 0):
            code = error.code if isinstance(error.code, int) else 1
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("environment status", error)
    return code


if __name__ == "__main__":
    sys.exit(_run_cli())
