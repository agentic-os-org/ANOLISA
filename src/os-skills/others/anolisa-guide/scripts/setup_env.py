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

import os
import subprocess
import sys
import shutil
from pathlib import Path


# 用户缓存目录
USER_CACHE_DIR = Path.home() / ".cache" / "anolisa"

# 文档缓存目录
CACHE_DIR = USER_CACHE_DIR / "skills" / "anolisa-guide" / "reference"

# 虚拟环境目录
VENV_DIR = USER_CACHE_DIR / ".venv"

# 需要安装的依赖
DEPENDENCIES = ["requests", "beautifulsoup4", "markdownify"]

# 子进程超时配置（秒）
VENV_CREATE_TIMEOUT = 60
PIP_INSTALL_TIMEOUT = 120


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
    """Remove a venv file, symlink, or real directory without following symlinks."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _stage_existing_venv_backup(venv_dir: Path) -> Path | None:
    """Move an existing real venv directory aside before a forced rebuild."""
    if venv_dir.is_symlink() or venv_dir.is_file():
        venv_dir.unlink()
        return None
    if not venv_dir.exists():
        return None
    backup_dir = venv_dir.parent / f".{venv_dir.name}.backup.{os.getpid()}"
    if backup_dir.is_symlink():
        raise OSError(f"refusing to use symlinked backup path: {backup_dir}")
    if backup_dir.exists():
        _remove_venv_entry(backup_dir)
    os.replace(venv_dir, backup_dir)
    return backup_dir


def _restore_or_cleanup_failed_venv(
    venv_dir: Path,
    backup_dir: Path | None,
    *,
    clean_partial: bool,
) -> None:
    """Remove partial rebuild output and restore any backed-up venv directory."""
    if clean_partial and (venv_dir.is_symlink() or venv_dir.exists()):
        try:
            _remove_venv_entry(venv_dir)
        except OSError:
            return
    if backup_dir is not None and not backup_dir.is_symlink() and backup_dir.exists():
        try:
            os.replace(backup_dir, venv_dir)
        except OSError:
            pass


def _cleanup_venv_backup(backup_dir: Path | None) -> None:
    """Delete the temporary backup directory after a forced rebuild succeeds."""
    if backup_dir is not None and not backup_dir.is_symlink() and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def _has_safe_venv_dirs() -> bool:
    """Return True when VENV_DIR, its parent, and its bin subdirectory are real directories."""
    return (
        not VENV_DIR.parent.is_symlink()
        and VENV_DIR.parent.is_dir()
        and not VENV_DIR.is_symlink()
        and VENV_DIR.is_dir()
        and not (VENV_DIR / "bin").is_symlink()
        and (VENV_DIR / "bin").is_dir()
    )


def _has_unsafe_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed parent is a symlink or non-directory."""
    candidates = [cache_dir, cache_dir.parent]
    try:
        rel = cache_dir.relative_to(base_dir)
        current = base_dir
        candidates.append(current)
        for part in rel.parts:
            current = current / part
            candidates.append(current)
    except ValueError:
        pass
    for path in candidates:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return True
    return False


def check_venv() -> bool:
    """检查虚拟环境是否存在且依赖已安装"""
    if not _has_safe_venv_dirs():
        return False

    venv_python = get_venv_python()
    if not venv_python.is_file():
        return False

    # 尝试导入依赖
    try:
        result = subprocess.run(
            [str(venv_python), "-c",
             "import requests, bs4, markdownify"],
            capture_output=True,
            timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def create_venv() -> bool:
    """创建虚拟环境"""
    if (
        VENV_DIR.parent.is_symlink()
        or (VENV_DIR.parent.exists() and not VENV_DIR.parent.is_dir())
        or VENV_DIR.is_symlink()
        or (VENV_DIR.exists() and not VENV_DIR.is_dir())
        or _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR)
    ):
        return False

    try:
        VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    try:
        result = subprocess.run(
            [sys.executable, "-m", "venv", str(VENV_DIR)],
            capture_output=True,
            timeout=VENV_CREATE_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0


def install_dependencies() -> bool:
    """安装依赖"""
    if not _has_safe_venv_dirs():
        return False

    venv_python = get_venv_python()
    if not venv_python.is_file():
        return False

    try:
        result = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
            + DEPENDENCIES,
            capture_output=True,
            timeout=PIP_INSTALL_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0


def get_venv_python() -> Path:
    """获取虚拟环境的 Python 路径"""
    return VENV_DIR / "bin" / "python"


def main():
    import argparse

    _configure_stdio_utf8()

    parser = argparse.ArgumentParser(description="创建虚拟环境")
    parser.add_argument("--check", action="store_true", help="仅检查状态")
    parser.add_argument("--force", action="store_true", help="强制重建")

    args = parser.parse_args()

    # 仅检查
    if args.check:
        if check_venv():
            print(str(get_venv_python()))
            sys.exit(0)
        else:
            print("NOT_READY")
            sys.exit(1)

    backup_dir: Path | None = None
    had_preexisting_entry = VENV_DIR.is_symlink() or VENV_DIR.exists()

    # 强制重建
    if args.force:
        if (
            VENV_DIR.parent.is_symlink()
            or (VENV_DIR.parent.exists() and not VENV_DIR.parent.is_dir())
            or _has_unsafe_cache_path(CACHE_DIR, USER_CACHE_DIR)
        ):
            print(f"[失败] 虚拟环境父目录或缓存路径不安全: {VENV_DIR.parent}")
            sys.exit(1)
        if VENV_DIR.is_symlink() or VENV_DIR.exists():
            try:
                backup_dir = _stage_existing_venv_backup(VENV_DIR)
            except OSError as e:
                print(f"[失败] 无法清理旧虚拟环境: {e}")
                sys.exit(1)

    clean_partial = args.force or not had_preexisting_entry

    # 检查是否已就绪
    if check_venv():
        _cleanup_venv_backup(backup_dir)
        print(f"[跳过] 虚拟环境已就绪: {get_venv_python()}")
        sys.exit(0)

    # 创建虚拟环境
    print(f"[创建] {VENV_DIR}")
    if not create_venv():
        _restore_or_cleanup_failed_venv(
            VENV_DIR, backup_dir, clean_partial=clean_partial
        )
        print("[失败] 创建虚拟环境失败")
        sys.exit(1)

    # 安装依赖
    print(f"[安装] {', '.join(DEPENDENCIES)}")
    if not install_dependencies():
        _restore_or_cleanup_failed_venv(
            VENV_DIR, backup_dir, clean_partial=clean_partial
        )
        print("[失败] 安装依赖失败")
        sys.exit(1)

    if not check_venv():
        _restore_or_cleanup_failed_venv(
            VENV_DIR, backup_dir, clean_partial=clean_partial
        )
        print("[失败] 安装后无法导入虚拟环境依赖")
        sys.exit(1)

    _cleanup_venv_backup(backup_dir)

    # 输出 Python 路径供后续使用
    print(f"[完成] {get_venv_python()}")
    sys.exit(0)


if __name__ == "__main__":
    main()
