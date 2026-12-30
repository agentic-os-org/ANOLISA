#!/usr/bin/env python3
"""
check_docs.py - ANOLISA 文档时效性检查和选择脚本

功能：
1. 检查静态文档时效性（优先使用）
2. 静态文档过期时，检查用户缓存目录
3. 如需要更新，自动创建虚拟环境并爬取
4. 选择应该使用的文档目录

使用：
    python3 check_docs.py
    
输出：
    返回应该使用的文档目录路径

文档选择优先级：
    静态文档（新鲜） > 缓存文档（新鲜） > 缓存文档（更新后） > 静态文档（兜底）
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import tempfile
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple


# 配置
MAX_DAYS = 7  # 最大允许天数
TIMEOUT = 420  # 爬取超时时间（秒）；必须大于 crawl_docs 自身最坏耗时
# （13 页 × (30 秒请求超时 + 0.5 秒间隔) ≈ 396 秒），否则慢网络下每轮都被杀掉

# 目录常量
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


USER_CACHE_DIR = _resolve_user_home() / ".cache" / "anolisa"
CACHE_DIR = USER_CACHE_DIR / "skills" / "anolisa-guide" / "reference"
VENV_DIR = USER_CACHE_DIR / ".venv"


def _abspath_path(path: Path) -> Path:
    """Normalize a path to absolute form without resolving symlinks."""
    return Path(os.path.abspath(os.fspath(path)))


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
            return getattr(os.lstat(path), "st_reparse_tag", 0) == _JUNCTION_REPARSE_TAG
        except OSError:
            return False
    return False


ISOLATED_PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS", "PYTHONINSPECT")


def _build_subprocess_env() -> Dict[str, str]:
    """Copy os.environ while anchoring relative HOME and isolating Python startup settings."""
    env = os.environ.copy()
    env["HOME"] = os.fspath(_resolve_user_home())
    for key in ISOLATED_PYTHON_ENV_VARS:
        env.pop(key, None)
    return env

# Use the helpers and reference pages shipped with this copy of the skill.
SCRIPT_DIR = Path(__file__).resolve().parent
STATIC_DIR = SCRIPT_DIR.parent / "reference"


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


_CRAWL_TIME_LINE = re.compile(
    r"^(?:>\s*)*(?:\*\*爬取时间\*\*:|爬取:)\s*(.*)$"
)
_TITLE_HEADING = re.compile(r"^#{1,6}\s")


def _read_physical_header_line(handle) -> str | None:
    """Read one physical line, discarding overlong remainders."""
    line = handle.readline(4096)
    if not line:
        return None
    text = line.rstrip("\r\n")
    chunk = line
    while not chunk.endswith("\n"):
        chunk = handle.readline(4096)
        if not chunk:
            break
    return text


def get_crawl_time(filepath: Path) -> datetime | None:
    """从文件中提取爬取时间，并转换成 UTC。"""
    if _is_link_or_junction(filepath) or not filepath.is_file():
        return None
    try:
        header_lines: list[str] = []
        with filepath.open("r", encoding="utf-8") as handle:
            first = _read_physical_header_line(handle)
            if first is None:
                return None
            first = first.lstrip("\ufeff")
            skipping_title = bool(_TITLE_HEADING.match(first))
            title_separator_seen = False
            if not skipping_title:
                header_lines.append(first)
            while len(header_lines) < 10:
                text = _read_physical_header_line(handle)
                if text is None:
                    break
                if skipping_title:
                    if _CRAWL_TIME_LINE.match(text):
                        skipping_title = False
                        header_lines.append(text)
                    elif not text.strip():
                        title_separator_seen = True
                    elif not title_separator_seen:
                        continue
                    else:
                        skipping_title = False
                        header_lines.append(text)
                    continue
                header_lines.append(text)
        for line in header_lines:
            match = _CRAWL_TIME_LINE.match(line)
            if not match:
                continue
            time_str = match.group(1).strip().split('|')[0].strip()
            try:
                crawl_time = datetime.strptime(time_str, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                iso_str = (
                    time_str[:-1] + "+00:00"
                    if time_str.endswith(("Z", "z"))
                    else time_str
                )
                try:
                    crawl_time = datetime.fromisoformat(iso_str)
                except ValueError:
                    continue
            # Naive legacy timestamps are local; ISO offsets identify exact instants.
            return crawl_time.astimezone(timezone.utc)
        return None
    except Exception:
        return None


def _format_crawl_time(stamp: datetime, fmt: str) -> str:
    """Keep cache diagnostics usable outside the local clock's range."""
    try:
        return stamp.astimezone().strftime(fmt)
    except (OSError, OverflowError, ValueError):
        # get_crawl_time normalizes every parsed timestamp to UTC.
        return stamp.strftime(fmt) + " UTC"


def _list_markdown(directory: Path) -> tuple[list[Path], Optional[OSError]]:
    """List *.md entries; pathlib.glob() silently swallows PermissionError."""
    try:
        with os.scandir(directory) as scan:
            return [Path(entry.path) for entry in scan if entry.name.endswith(".md")], None
    except OSError as exc:
        return [], exc


def check_freshness(directory: Path) -> tuple[bool | None, str]:
    """检查目录中文档的时效性"""
    try:
        if directory.is_symlink():
            return None, "目录不能是符号链接"
        if _is_link_or_junction(directory):
            return None, "目录不能是联接点"
        if not directory.exists():
            return None, "目录不存在"
        if not directory.is_dir():
            return None, "路径不是目录"

        entries, list_err = _list_markdown(directory)
        if list_err is not None:
            # glob() swallows PermissionError, which made an unreadable cache
            # look like an empty one and started a venv build instead.
            return None, f"无法访问目录（{list_err}）"
        if any(entry.is_symlink() for entry in entries):
            return None, "存在符号链接文档"
        if any(_is_link_or_junction(entry) for entry in entries):
            return None, "存在联接点文档"

        md_files = [entry for entry in entries if entry.is_file()]
    except OSError as e:
        return None, f"无法访问目录（{e}）"
    if len(md_files) < 13:
        return None, f"文档不完整（{len(md_files)}/13）"

    now = datetime.now(timezone.utc)
    threshold = now - timedelta(days=MAX_DAYS)

    newest_time = None
    valid_count = 0
    unreadable_files: list[str] = []
    for md_file in md_files:
        try:
            with md_file.open("r", encoding="utf-8") as handle:
                while handle.read(65536):
                    pass
        except (OSError, UnicodeDecodeError):
            unreadable_files.append(md_file.name)
            continue
        crawl_time = get_crawl_time(md_file)
        if crawl_time is None:
            continue
        # A future date cannot establish when a page was actually refreshed.
        if crawl_time > now:
            return False, f"文档时间戳晚于当前时间（{_format_crawl_time(crawl_time, '%Y-%m-%d %H:%M:%S')}）"
        valid_count += 1
        if newest_time is None or crawl_time > newest_time:
            newest_time = crawl_time

    if valid_count < 13:
        if unreadable_files:
            names = ", ".join(sorted(unreadable_files))
            if newest_time is None:
                return None, f"无法读取或解码文档：{names}（有效时间戳 {valid_count}/13）"
            return None, f"文档不完整（有效时间戳 {valid_count}/13；无法读取：{names}）"
        if newest_time is None:
            return None, "无法解析时间戳"
        return None, f"文档不完整（有效时间戳 {valid_count}/13）"

    if unreadable_files:
        names = ", ".join(sorted(unreadable_files))
        return None, f"文档无法读取或非 UTF-8（{names}）"

    if newest_time < threshold:
        days_old = (now - newest_time).days
        return False, f"文档过期（{_format_crawl_time(newest_time, '%Y-%m-%d')}，已 {days_old} 天）"

    return True, f"文档时效性良好（{_format_crawl_time(newest_time, '%Y-%m-%d')}）"


def get_venv_python() -> Path:
    """获取虚拟环境的 Python 路径"""
    return VENV_DIR / "bin" / "python"


def _cache_path_candidates(cache_dir: Path, base_dir: Path) -> list[Path]:
    """Collect cache_dir, its parent, and all managed ancestors under base_dir."""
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
    return candidates


def _inspect_cache_symlink_path(cache_dir: Path, base_dir: Path) -> Tuple[bool, Optional[OSError]]:
    """Return (True, exc_or_None) if cache_dir or any managed parent is a link or unreadable."""
    for path in _cache_path_candidates(cache_dir, base_dir):
        try:
            if _is_link_or_junction(path):
                return True, None
            # Python 3.14 predicates also return False on lookup errors.
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            # Missing components are allowed. Check non-directories separately.
            continue
        except OSError as exc:
            return True, exc
    return False, None


def _has_symlink_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed parent is a link or inaccessible."""
    return _inspect_cache_symlink_path(cache_dir, base_dir)[0]


def _has_non_dir_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed ancestor exists as a non-directory."""
    return any(
        not _is_link_or_junction(path) and path.exists() and not path.is_dir()
        for path in _cache_path_candidates(cache_dir, base_dir)
    )


def _has_unsafe_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed ancestor is a symlink, non-directory, or unreadable."""
    if _has_symlink_cache_path(cache_dir, base_dir):
        return True
    try:
        return _has_non_dir_cache_path(cache_dir, base_dir)
    except OSError:
        return True


VENV_MANAGED_SUBDIRS = ("bin", "lib", "lib64", "include", "share", "Scripts")


def _has_unsafe_venv_subdirs(venv_dir: Path) -> bool:
    """Return True when a managed venv subdirectory or pyvenv.cfg is a link or wrong type."""
    try:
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
    except OSError:
        return True


def check_venv() -> bool:
    """检查虚拟环境是否存在且依赖已安装"""
    venv_bin = VENV_DIR / "bin"
    venv_python = get_venv_python()
    try:
        if (
            _is_link_or_junction(VENV_DIR.parent)
            or not VENV_DIR.parent.is_dir()
            or _is_link_or_junction(VENV_DIR)
            or not VENV_DIR.is_dir()
            or _is_link_or_junction(venv_bin)
            or not venv_bin.is_dir()
            or not venv_python.exists()
            or not venv_python.is_file()
            or _has_unsafe_venv_subdirs(VENV_DIR)
        ):
            return False
    except OSError:
        return False
    
    try:
        result = subprocess.run(
            [str(venv_python), "-c", _load_setup_env_module().VENV_PROBE],
            capture_output=True,
            timeout=5,
            cwd=str(VENV_DIR),
            env=_build_subprocess_env(),
        )
        return result.returncode == 0
    except Exception:
        return False


def _extract_stream_text(value: object) -> str:
    """提取子进程输出流中的可见诊断文本。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def _format_setup_env_failure(result: subprocess.CompletedProcess) -> str:
    """构造非空的 setup_env.py 失败诊断，优先 stderr 并回退 stdout。"""
    stderr_text = _extract_stream_text(getattr(result, "stderr", ""))
    stdout_text = _extract_stream_text(getattr(result, "stdout", ""))
    detail = stderr_text or stdout_text
    if result.returncode != 0:
        if detail:
            return detail if detail.startswith("[失败]") else f"[失败] {detail}"
        return f"[失败] setup_env.py 执行失败（退出码 {result.returncode}，无错误输出）"
    fallback = "setup_env.py 返回 0，但虚拟环境验证未通过（请检查虚拟环境目录与依赖安装）"
    if detail:
        return f"[失败] {fallback}：{detail}"
    return f"[失败] {fallback}"


def ensure_venv() -> Path | None:
    """确保虚拟环境存在，不存在则自动创建"""
    if check_venv():
        print("[虚拟环境] 已就绪，直接复用")
        return get_venv_python()
    
    setup_script = SCRIPT_DIR / "setup_env.py"
    
    try:
        setup_script_unsafe = _is_link_or_junction(setup_script) or not setup_script.is_file()
    except OSError as exc:
        print(f"[错误] 无法访问 setup_env.py: {setup_script} ({exc})")
        return None
    if setup_script_unsafe:
        print(f"[错误] setup_env.py 不可用或为符号链接: {setup_script}")
        return None
    
    print("[虚拟环境] 正在自动创建并安装依赖...")
    
    try:
        result = subprocess.run(
            [sys.executable, str(setup_script)],
            cwd=SCRIPT_DIR,
            env=_build_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_setup_env_timeout(),
        )
        
        if result.returncode == 0 and check_venv():
            print("[虚拟环境] 创建成功，后续可直接复用")
            return get_venv_python()
        print(_format_setup_env_failure(result))
        return None
            
    except subprocess.TimeoutExpired:
        print("[超时] 创建虚拟环境超时")
        return None
    except Exception as e:
        print(f"[异常] {e}")
        return None


def _load_setup_env_module():
    import importlib.util

    setup_script = SCRIPT_DIR / "setup_env.py"
    try:
        is_regular = not _is_link_or_junction(setup_script) and setup_script.is_file()
    except OSError as exc:
        raise RuntimeError(f"无法访问 setup_env.py: {setup_script} ({exc})") from exc
    if not is_regular:
        raise RuntimeError(f"setup_env.py 不可用或为符号链接: {setup_script}")
    spec = importlib.util.spec_from_file_location("setup_env", setup_script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 setup_env.py: {setup_script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_env_timeout() -> float:
    mod = _load_setup_env_module()
    # Cover lock wait + venv create + pip install + two 5s check_venv probes + margin.
    return mod.VENV_LOCK_TIMEOUT + mod.VENV_CREATE_TIMEOUT + mod.PIP_INSTALL_TIMEOUT + 30


def _load_dir_lock_helpers():
    mod = _load_setup_env_module()
    return mod.acquire_dir_lock, mod.release_dir_lock, mod.INHERITED_LOCK_FD_ENV


def run_crawl(output_dir: Path) -> bool:
    """爬取更新文档（自动使用虚拟环境）"""
    if _has_unsafe_cache_path(output_dir, USER_CACHE_DIR):
        print(f"[警告] 缓存路径不安全: {output_dir}")
        return False

    # 自动确保虚拟环境
    venv_python = ensure_venv()
    if venv_python is None:
        print("[错误] 无法创建虚拟环境")
        return False
    
    crawl_script = SCRIPT_DIR / "crawl_docs.py"
    
    try:
        crawl_script_unsafe = _is_link_or_junction(crawl_script) or not crawl_script.is_file()
    except OSError as exc:
        print(f"[错误] 无法访问 crawl_docs.py: {crawl_script} ({exc})")
        return False
    if crawl_script_unsafe:
        print(f"[错误] crawl_docs.py 不可用或为符号链接: {crawl_script}")
        return False
    
    lock_fd = None
    release_dir_lock = None
    try:
        acquire_dir_lock, release_dir_lock, lock_fd_env = _load_dir_lock_helpers()
        output_dir = _abspath_path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        lock_fd, waited = acquire_dir_lock(output_dir, timeout=float(TIMEOUT))
        if lock_fd is None:
            print(f"[跳过] 文档缓存正被其他进程更新，等待超时: {output_dir}")
            return False
        if 0 <= lock_fd <= 2:
            # A closed stdio descriptor lets os.open() hand out fd 0/1/2. The
            # crawler would then get a directory as stdin, or capture_output()
            # would replace the lock fd with a pipe so the child could not see
            # the inherited lock and would block on it until timeout.
            import fcntl

            new_fd = fcntl.fcntl(lock_fd, fcntl.F_DUPFD, 3)
            os.close(lock_fd)
            lock_fd = new_fd
        if waited:
            fresh, msg = check_freshness(output_dir)
            if fresh:
                print(f"[复用缓存] 其他进程已完成文档更新（{msg}）")
                return True
        print(f"[爬取] 正在更新文档到: {_output_path(output_dir)}")
        sub_env = _build_subprocess_env()
        run_kwargs = {}
        if lock_fd >= 0:
            sub_env[lock_fd_env] = str(lock_fd)
            run_kwargs["pass_fds"] = (lock_fd,)
        else:
            sub_env.pop(lock_fd_env, None)
        result = subprocess.run(
            [str(venv_python), str(crawl_script), "--output-dir", str(output_dir)],
            cwd=SCRIPT_DIR,
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            **run_kwargs,
        )
        
        if result.returncode != 0:
            # crawl_docs writes the failure count/summary to stderr and the
            # per-page failure reasons to stdout.  Keeping only stderr hides
            # which page failed and why, so surface both streams.
            parts = [
                text
                for text in (
                    _extract_stream_text(getattr(result, "stderr", "")),
                    _extract_stream_text(getattr(result, "stdout", "")),
                )
                if text
            ]
            detail = "\n".join(parts)
            if detail:
                print(detail if detail.startswith("[失败]") else f"[失败] {detail}")
            else:
                print(f"[失败] 退出码 {result.returncode}")
            return False

        # crawl_docs.py 抓取全部失败也返回 0，缓存里可能零页或仍是爬取前的旧页。
        # 因此以缓存实际是否新鲜为准，而不是子进程退出码。
        fresh, msg = check_freshness(output_dir)
        if fresh:
            print(f"[成功] 文档已更新（{msg}）")
            return True

        print(f"[失败] 爬取未产出可用文档：{msg}")
        return False
            
    except subprocess.TimeoutExpired:
        print("[超时] 爬取超时")
        return False
    except Exception as e:
        print(f"[异常] {e}")
        return False
    finally:
        if release_dir_lock is not None:
            release_dir_lock(lock_fd)


def _build_arg_parser() -> argparse.ArgumentParser:
    """构造 check_docs.py 命令行参数解析器。"""
    return argparse.ArgumentParser(
        prog="check_docs.py",
        description="ANOLISA 文档时效性检查和选择脚本（检查本地静态文档与用户缓存，按需更新并返回可用文档目录）",
    )


def _has_readable_page_text(page: Path) -> bool:
    """Require nonblank UTF-8 text even when the page can be stale."""
    try:
        if not page.is_file():
            return False
        with page.open("r", encoding="utf-8-sig") as handle:
            has_text = False
            for chunk in iter(lambda: handle.read(65536), ""):
                # A valid prefix can still be followed by malformed UTF-8.
                has_text = has_text or not chunk.isspace()
            return has_text
    except (OSError, UnicodeDecodeError):
        return False


def _has_usable_static_fallback(directory: Path) -> bool:
    """Require one readable page and reject linked directories or pages."""
    try:
        if _is_link_or_junction(directory) or not directory.is_dir():
            return False
        entries = list(directory.glob("*.md"))
        if any(_is_link_or_junction(entry) for entry in entries):
            return False
        return any(_has_readable_page_text(entry) for entry in entries)
    except OSError:
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    """主函数：检查并选择文档目录（优先静态文档）"""
    _configure_stdio_utf8()
    if argv is not None:
        _build_arg_parser().parse_args(list(argv))

    # 1. 优先检查静态文档
    static_stat_err: Optional[OSError] = None
    static_is_symlink, static_is_junction, static_is_dir, static_exists = False, False, False, False
    try:
        static_is_symlink = STATIC_DIR.is_symlink()
        if not static_is_symlink:
            static_is_junction = _is_link_or_junction(STATIC_DIR)
        if not static_is_symlink and not static_is_junction:
            static_is_dir = STATIC_DIR.is_dir()
            if not static_is_dir:
                static_exists = STATIC_DIR.exists()
                if not static_exists:
                    STATIC_DIR.lstat()
    except FileNotFoundError:
        pass
    except OSError as e:
        static_stat_err = e
    if static_stat_err is not None:
        print(f"[警告] 无法访问静态文档目录: {STATIC_DIR} ({static_stat_err})")
    elif static_is_symlink:
        print(f"[警告] 静态文档路径不能是符号链接: {STATIC_DIR}")
    elif static_is_junction:
        print(f"[警告] 静态文档路径不能是联接点: {STATIC_DIR}")
    elif static_is_dir:
        fresh, msg = check_freshness(STATIC_DIR)
        
        if fresh:
            # 静态文档新鲜，直接使用
            print(f"[使用静态] {msg}")
            print(_output_path(STATIC_DIR))
            return 0
        
        # 静态文档过期，进入更新流程
        print(f"[静态过期] {msg}")
    elif static_exists:
        print(f"[警告] 静态文档路径不是目录: {STATIC_DIR}")
    
    # 2. 检查用户缓存目录
    cache_ready = False
    cache_stat_err: Optional[OSError] = None
    has_symlink, has_non_dir, cache_is_dir = False, False, False
    try:
        has_symlink, cache_stat_err = _inspect_cache_symlink_path(CACHE_DIR, USER_CACHE_DIR)
        if not has_symlink:
            has_non_dir = _has_non_dir_cache_path(CACHE_DIR, USER_CACHE_DIR)
            if not has_non_dir:
                cache_is_dir = CACHE_DIR.is_dir()
    except OSError as e:
        cache_stat_err = e
    if cache_stat_err is not None:
        print(f"[警告] 无法访问缓存目录: {CACHE_DIR} ({cache_stat_err})")
    elif has_symlink:
        print(f"[警告] 缓存路径不能是符号链接: {CACHE_DIR}")
    elif has_non_dir:
        print(f"[失败] 缓存路径不是目录: {CACHE_DIR}")
    elif cache_is_dir:
        _, cache_read_err = _list_markdown(CACHE_DIR)
        if cache_read_err is not None:
            # A directory this process cannot list is not an empty cache:
            # report it and fall back instead of rebuilding the venv first.
            print(f"[警告] 无法读取缓存目录: {CACHE_DIR} ({cache_read_err})")
        else:
            fresh, msg = check_freshness(CACHE_DIR)

            if fresh:
                # 缓存文档新鲜，使用缓存
                print(f"[使用缓存] {msg}")
                print(_output_path(CACHE_DIR))
                return 0

            # 缓存过期，更新缓存
            print(f"[缓存过期] {msg}")
            cache_ready = True
    else:
        # 3. 需要创建缓存并更新
        print("[创建缓存] 正在准备文档...")
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_ready = True
        except OSError as e:
            print(f"[失败] 无法创建缓存目录: {e}")

    if cache_ready and run_crawl(CACHE_DIR):
        print(_output_path(CACHE_DIR))
        return 0
    
    # 4. 爬取失败，使用静态文档兜底
    if _has_usable_static_fallback(STATIC_DIR):
        print("[兜底] 使用静态文档")
        print(_output_path(STATIC_DIR))
        return 0
    
    # 5. 完全失败
    print("[错误] 无法获取文档")
    return 1


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status. When fd 1 is already
    # closed, os.open() returns fd 1 itself, so keep it open as devnull.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli(argv: Optional[Sequence[str]] = None) -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(argv)
    except OSError as error:
        return _report_stdout_failure("docs selection", error)
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
        code = 0
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("docs selection", error)
    return code


if __name__ == "__main__":
    sys.exit(_run_cli(sys.argv[1:]))
