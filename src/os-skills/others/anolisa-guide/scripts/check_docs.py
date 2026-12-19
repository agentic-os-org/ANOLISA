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

import os
import sys
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


# 配置
MAX_DAYS = 7  # 最大允许天数
TIMEOUT = 420  # 爬取超时时间（秒）；必须大于 crawl_docs 自身最坏耗时
# （13 页 × (30 秒请求超时 + 0.5 秒间隔) ≈ 396 秒），否则慢网络下每轮都被杀掉

# 目录常量
USER_CACHE_DIR = Path.home() / ".cache" / "anolisa"
CACHE_DIR = USER_CACHE_DIR / "skills" / "anolisa-guide" / "reference"
VENV_DIR = USER_CACHE_DIR / ".venv"

# Use the helpers and reference pages shipped with this copy of the skill.
SCRIPT_DIR = Path(__file__).resolve().parent
STATIC_DIR = SCRIPT_DIR.parent / "reference"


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


def _format_process_failure(
    result: subprocess.CompletedProcess, fallback: str
) -> str:
    """Return the most informative non-empty diagnostic from a failed child process."""
    stderr = (result.stderr or "").strip()
    if stderr:
        return stderr
    stdout = (result.stdout or "").strip()
    if stdout:
        return stdout
    return fallback


def get_crawl_time(filepath: Path) -> datetime | None:
    """从文件中提取爬取时间，并转换成 UTC。"""
    if filepath.is_symlink() or not filepath.is_file():
        return None
    try:
        header_lines: list[str] = []
        with filepath.open("r", encoding="utf-8") as handle:
            for _ in range(10):
                line = handle.readline(4096)
                if not line:
                    break
                header_lines.append(line.rstrip("\r\n"))
        if header_lines:
            header_lines[0] = header_lines[0].lstrip("\ufeff")
        for line in header_lines:
            if '**爬取时间**:' in line or '爬取:' in line:
                if '**爬取时间**:' in line:
                    parts = line.split('**爬取时间**:')
                else:
                    parts = line.split('爬取:')
                
                if len(parts) >= 2:
                    time_str = parts[1].strip().split('|')[0].strip()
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


def check_freshness(directory: Path) -> tuple[bool | None, str]:
    """检查目录中文档的时效性"""
    if directory.is_symlink():
        return None, "目录不能是符号链接"
    if not directory.exists():
        return None, "目录不存在"
    if not directory.is_dir():
        return None, "路径不是目录"

    entries = list(directory.glob("*.md"))
    if any(entry.is_symlink() for entry in entries):
        return None, "存在符号链接文档"

    md_files = [entry for entry in entries if entry.is_file()]
    if len(md_files) < 13:
        return None, f"文档不完整（{len(md_files)}/13）"

    now = datetime.now(timezone.utc)
    threshold = now - timedelta(days=MAX_DAYS)

    newest_time = None
    valid_count = 0
    for md_file in md_files:
        crawl_time = get_crawl_time(md_file)
        if crawl_time is None:
            continue
        # A future date cannot establish when a page was actually refreshed.
        if crawl_time > now:
            return False, f"文档时间戳晚于当前时间（{_format_crawl_time(crawl_time, '%Y-%m-%d %H:%M:%S')}）"
        valid_count += 1
        if newest_time is None or crawl_time > newest_time:
            newest_time = crawl_time

    if newest_time is None:
        return None, "无法解析时间戳"

    if valid_count < 13:
        return None, f"文档不完整（有效时间戳 {valid_count}/13）"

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
        for part in rel.parts:
            current = current / part
            candidates.append(current)
    except ValueError:
        pass
    return candidates


def _has_symlink_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed parent is a symlink."""
    return any(path.is_symlink() for path in _cache_path_candidates(cache_dir, base_dir))


def _has_non_dir_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed ancestor exists as a non-directory."""
    return any(
        not path.is_symlink() and path.exists() and not path.is_dir()
        for path in _cache_path_candidates(cache_dir, base_dir)
    )


def _has_unsafe_cache_path(cache_dir: Path, base_dir: Path) -> bool:
    """Return True if cache_dir or any managed ancestor is a symlink or non-directory."""
    return _has_symlink_cache_path(cache_dir, base_dir) or _has_non_dir_cache_path(
        cache_dir, base_dir
    )


def check_venv() -> bool:
    """检查虚拟环境是否存在且依赖已安装"""
    if (
        VENV_DIR.parent.is_symlink()
        or not VENV_DIR.parent.is_dir()
        or VENV_DIR.is_symlink()
        or not VENV_DIR.is_dir()
        or (VENV_DIR / "bin").is_symlink()
        or not (VENV_DIR / "bin").is_dir()
    ):
        return False
    venv_python = get_venv_python()
    if not venv_python.is_file():
        return False
    
    try:
        result = subprocess.run(
            [str(venv_python), "-c", "import requests, bs4, markdownify"],
            capture_output=True,
            timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def ensure_venv() -> Path | None:
    """确保虚拟环境存在，不存在则自动创建"""
    if check_venv():
        print("[虚拟环境] 已就绪，直接复用")
        return get_venv_python()
    
    setup_script = SCRIPT_DIR / "setup_env.py"
    
    if setup_script.is_symlink() or not setup_script.is_file():
        print(f"[错误] setup_env.py 不可用或为符号链接: {setup_script}")
        return None
    
    print("[虚拟环境] 正在自动创建并安装依赖...")
    
    try:
        result = subprocess.run(
            [sys.executable, str(setup_script)],
            cwd=SCRIPT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120
        )
        
        if result.returncode == 0 and check_venv():
            print("[虚拟环境] 创建成功，后续可直接复用")
            return get_venv_python()
        if result.returncode != 0:
            detail = _format_process_failure(result, f"退出码 {result.returncode}")
        else:
            detail = _format_process_failure(result, "虚拟环境校验未通过")
        print(f"[失败] {detail}")
        return None
            
    except subprocess.TimeoutExpired:
        print("[超时] 创建虚拟环境超时")
        return None
    except Exception as e:
        print(f"[异常] {e}")
        return None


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
    
    if crawl_script.is_symlink() or not crawl_script.is_file():
        print(f"[错误] crawl_docs.py 不可用或为符号链接: {crawl_script}")
        return False
    
    try:
        print(f"[爬取] 正在更新文档到: {output_dir}")
        
        result = subprocess.run(
            [str(venv_python), str(crawl_script), "--output-dir", str(output_dir)],
            cwd=SCRIPT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT
        )
        
        if result.returncode != 0:
            detail = _format_process_failure(result, f"退出码 {result.returncode}")
            print(f"[失败] {detail}")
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


def main():
    """主函数：检查并选择文档目录（优先静态文档）"""
    _configure_stdio_utf8()

    # 1. 优先检查静态文档
    if STATIC_DIR.is_symlink():
        print(f"[警告] 静态文档路径不能是符号链接: {STATIC_DIR}")
    elif STATIC_DIR.is_dir():
        fresh, msg = check_freshness(STATIC_DIR)
        
        if fresh:
            # 静态文档新鲜，直接使用
            print(f"[使用静态] {msg}")
            print(STATIC_DIR)
            return 0
        
        # 静态文档过期，进入更新流程
        print(f"[静态过期] {msg}")
    elif STATIC_DIR.exists():
        print(f"[警告] 静态文档路径不是目录: {STATIC_DIR}")
    
    # 2. 检查用户缓存目录
    cache_ready = False
    if _has_symlink_cache_path(CACHE_DIR, USER_CACHE_DIR):
        print(f"[警告] 缓存路径不能是符号链接: {CACHE_DIR}")
    elif _has_non_dir_cache_path(CACHE_DIR, USER_CACHE_DIR):
        print(f"[失败] 缓存路径不是目录: {CACHE_DIR}")
    elif CACHE_DIR.is_dir():
        fresh, msg = check_freshness(CACHE_DIR)
        
        if fresh:
            # 缓存文档新鲜，使用缓存
            print(f"[使用缓存] {msg}")
            print(CACHE_DIR)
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
        print(CACHE_DIR)
        return 0
    
    # 4. 爬取失败，使用静态文档兜底
    if (
        not STATIC_DIR.is_symlink()
        and STATIC_DIR.is_dir()
        and any(
            not page.is_symlink() and page.is_file()
            for page in STATIC_DIR.glob("*.md")
        )
    ):
        print("[兜底] 使用静态文档")
        print(STATIC_DIR)
        return 0
    
    # 5. 完全失败
    print("[错误] 无法获取文档")
    return 1


if __name__ == "__main__":
    sys.exit(main())
