# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""公共命令行：只读取明确提供的数据，所有敏感信息检查先于输出。"""

import argparse
import contextlib
import errno
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path

from . import l4
from .loaders import LOADERS
from .model import ReportError, combine
from .privacy import check_output
from .render import report
from .semantic import attach

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

_replace = os.replace
_symlink = os.symlink
_LOCK_MARKER = b"# anolisa-tokenless-reportgen-lock-v1\n"
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS = {}


def parser():
    result = argparse.ArgumentParser(
        description="从任意 L1–L4 子集生成两份独立结果报告，不调用模型"
    )
    for layer in ("l1", "l2", "l3", "l4"):
        result.add_argument(
            f"--{layer}",
            type=Path,
            action="append",
            default=[],
            help="测量JSON；L4为含out/与eval/的根目录，可重复指定",
        )
    result.add_argument(
        "--llm",
        action="append",
        default=[],
        metavar="LAYER=DIRECTORY",
        help="可选 plan.json/stats.json 目录",
    )
    result.add_argument("--out", type=Path, required=True, help="只生成报告的输出目录，不覆盖输入")
    result.add_argument(
        "--forbid",
        action="append",
        default=[],
        help="禁止出现在报告中的额外个人/业务标识，不写入日志",
    )
    result.add_argument(
        "--verbose", action="store_true", help="私有 stderr 显示详细异常；可能包含输入路径，勿公开"
    )
    return result


def _validate_destination(destination):
    if destination.is_dir():
        raise ReportError("固定报告文件目标不能是目录")
    if os.path.lexists(destination) and not destination.is_symlink() and not destination.is_file():
        raise ReportError("固定报告文件目标不能为特殊文件")


def _validate_destinations(out_dir, destinations):
    if os.path.lexists(out_dir) and not out_dir.is_dir():
        raise ReportError("输出路径不是目录")
    for _, destination in destinations:
        _validate_destination(destination)


def _file_identity(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_ino == 0:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _backup_regular_file(out_dir, destination):
    backup_path = out_dir / f".report-backup-{uuid.uuid4().hex}"
    try:
        os.link(destination, backup_path)
        return backup_path
    except OSError:
        backup_path.unlink(missing_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".report-backup-", dir=out_dir)
    os.close(descriptor)
    backup_path = Path(temporary)
    try:
        shutil.copy2(destination, backup_path)
    except BaseException:
        backup_path.unlink(missing_ok=True)
        raise
    return backup_path


def _preserve_recovery_backup(out_dir, destination, backup_path):
    recovery_path = out_dir / f".report-recovery-{destination.name}-{uuid.uuid4().hex}"
    try:
        os.link(backup_path, recovery_path)
        return recovery_path
    except OSError:
        pass
    try:
        if not os.path.lexists(recovery_path):
            _replace(backup_path, recovery_path)
            return recovery_path
    except OSError:
        pass
    return backup_path


def _thread_lock(key):
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _same_lock_file(lock_path, descriptor):
    try:
        path_info = os.lstat(lock_path)
        fd_info = os.fstat(descriptor)
    except OSError:
        return False
    if not (stat.S_ISREG(path_info.st_mode) and stat.S_ISREG(fd_info.st_mode)):
        return False
    if fd_info.st_ino == 0 and path_info.st_ino == 0 and os.name == "nt":
        return True
    return (
        fd_info.st_ino != 0
        and path_info.st_dev == fd_info.st_dev
        and path_info.st_ino == fd_info.st_ino
    )


def _acquire_file_lock(descriptor):
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return
    while True:
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            time.sleep(0.01)


def _release_file_lock(descriptor):
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return
    os.lseek(descriptor, 0, os.SEEK_SET)
    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)


def _is_managed_lock_file(descriptor):
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(_LOCK_MARKER):
            return False
        os.lseek(descriptor, 0, os.SEEK_SET)
        return os.read(descriptor, len(_LOCK_MARKER) + 1) == _LOCK_MARKER
    except OSError:
        return False


def _validate_lock_path(lock_path):
    try:
        info = os.lstat(lock_path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise ReportError("报告锁文件路径不能为符号链接")
    if stat.S_ISDIR(info.st_mode):
        raise ReportError("报告锁文件路径不能是目录")
    if not stat.S_ISREG(info.st_mode):
        raise ReportError("报告锁文件路径不能为特殊文件")


def _open_lock_file(lock_path):
    common = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    create_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | common
    existing_flags = os.O_RDONLY | common | getattr(os, "O_NONBLOCK", 0)
    open_retries = 0
    while True:
        _validate_lock_path(lock_path)
        try:
            return os.open(lock_path, create_flags, 0o600), True
        except FileExistsError:
            try:
                descriptor = os.open(lock_path, existing_flags)
            except FileNotFoundError:
                continue
            except PermissionError as error:
                _validate_lock_path(lock_path)
                if getattr(error, "winerror", None) in (5, 32) and open_retries < 50:
                    open_retries += 1
                    time.sleep(0.01)
                    continue
                raise
            try:
                fd_info = os.fstat(descriptor)
            except BaseException:
                os.close(descriptor)
                raise
            if not stat.S_ISREG(fd_info.st_mode):
                os.close(descriptor)
                if stat.S_ISDIR(fd_info.st_mode):
                    raise ReportError("报告锁文件路径不能是目录")
                raise ReportError("报告锁文件路径不能为特殊文件")
            return descriptor, False
        except PermissionError as error:
            _validate_lock_path(lock_path)
            if getattr(error, "winerror", None) in (5, 32) and open_retries < 50:
                open_retries += 1
                time.sleep(0.01)
                continue
            raise


@contextlib.contextmanager
def _output_lock(out_dir):
    """串行化同一输出目录上的报告提交与回滚，消除并发写入者之间的 TOCTOU 窗口。"""
    key = os.path.normcase(os.path.realpath(out_dir))
    with _thread_lock(key):
        if fcntl is None and msvcrt is None:
            yield
            return
        lock_path = out_dir / ".reportgen.lock"
        while True:
            descriptor, created = _open_lock_file(lock_path)
            locked = False
            try:
                _acquire_file_lock(descriptor)
                locked = True
                if _same_lock_file(lock_path, descriptor):
                    if created and os.name == "nt":
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        os.write(descriptor, _LOCK_MARKER)
                    break
            except BaseException:
                if locked:
                    try:
                        _release_file_lock(descriptor)
                    except OSError:
                        pass
                os.close(descriptor)
                raise
            _release_file_lock(descriptor)
            os.close(descriptor)
        should_unlink = created or (os.name == "nt" and _is_managed_lock_file(descriptor))
        try:
            yield
        finally:
            unlinked_while_locked = False
            try:
                if should_unlink and _same_lock_file(lock_path, descriptor):
                    try:
                        os.unlink(lock_path)
                        unlinked_while_locked = True
                    except OSError:
                        pass
            finally:
                try:
                    _release_file_lock(descriptor)
                finally:
                    os.close(descriptor)
            if should_unlink and not unlinked_while_locked and os.name == "nt":
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass


def _write_reports(out_dir, destinations, documents, verbose=False):
    """落盘固定报告并提供串行化保护与 best-effort 回滚（不提供断电 fsync 原子性）。

    通过目录级互斥锁串行化同一输出目录上的提交与回滚，避免并发写入者在身份校验与回滚
    之间完成落盘而被误撤回；成功路径沿用 os.replace 语义（替换指向常规文件的 symlink
    而不改写外部链接目标）；若后续文件替换失败，则按逆序恢复仍属于本次写入的目标文件
    或软链，恢复失败时以唯一文件名保留恢复副本并向 stderr 输出不含路径的告警
    （--verbose 才附路径）。
    """
    _validate_destinations(out_dir, destinations)
    out_dir.mkdir(parents=True, exist_ok=True)
    with _output_lock(out_dir):
        _validate_destinations(out_dir, destinations)
        pending = []
        backups = []
        retained_backups = set()
        replaced = []
        try:
            for name, destination in destinations:
                descriptor, temporary = tempfile.mkstemp(prefix=".report-", dir=out_dir)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(documents[name].rstrip() + "\n")
                pending.append((Path(temporary), destination))
            for temporary, destination in pending:
                backup = None
                _validate_destination(destination)
                if os.path.lexists(destination):
                    if destination.is_symlink():
                        backup = ("symlink", os.readlink(destination))
                    else:
                        backup_path = _backup_regular_file(out_dir, destination)
                        backups.append(backup_path)
                        backup = ("file", backup_path)
                written_identity = _file_identity(temporary)
                _replace(temporary, destination)
                replaced.append((destination, backup, written_identity))
        except BaseException:
            rollback_failures = []
            for destination, backup, written_identity in reversed(replaced):
                if written_identity is not None and _file_identity(destination) != written_identity:
                    continue
                if backup is None:
                    try:
                        destination.unlink(missing_ok=True)
                    except OSError:
                        rollback_failures.append((destination, None))
                elif backup[0] == "file":
                    backup_path = backup[1]
                    try:
                        _replace(backup_path, destination)
                    except OSError:
                        kept = _preserve_recovery_backup(out_dir, destination, backup_path)
                        retained_backups.add(kept)
                        rollback_failures.append((destination, kept))
                else:
                    temp_link = out_dir / f".report-symlink-{uuid.uuid4().hex}"
                    try:
                        _symlink(backup[1], temp_link)
                        _replace(temp_link, destination)
                    except OSError:
                        temp_link.unlink(missing_ok=True)
                        rollback_failures.append((destination, None))
            if rollback_failures:
                has_recovery = any(recovery is not None for _, recovery in rollback_failures)
                warning = (
                    "警告：部分报告回滚失败，原报告备份已保留为恢复副本"
                    if has_recovery
                    else "警告：部分报告回滚失败，请检查输出目录状态"
                )
                print(warning, file=sys.stderr)
                if verbose:
                    for destination, recovery in rollback_failures:
                        if recovery is not None:
                            print(
                                f"恢复副本保留在：{recovery}（原目标：{destination}）",
                                file=sys.stderr,
                            )
                        else:
                            print(f"未能回滚目标：{destination}", file=sys.stderr)
            raise
        finally:
            for temporary, _ in pending:
                temporary.unlink(missing_ok=True)
            for backup_path in backups:
                if backup_path not in retained_backups:
                    backup_path.unlink(missing_ok=True)


def generate(args):
    rows = []
    inputs = []
    for layer in ("l1", "l2", "l3", "l4"):
        for input_index, path in enumerate(getattr(args, layer), 1):
            if not path.exists():
                raise ReportError(f"{layer.upper()} 输入不存在")
            inputs.append(path.resolve())
            if layer == "l3" and path.with_name("lifecycle.json").is_file():
                inputs.append(path.with_name("lifecycle.json").resolve())
            try:
                rows.extend(l4.load(path, input_index) if layer == "l4" else LOADERS[layer](path))
            except ReportError as error:
                raise ReportError(f"{layer.upper()} 输入：{error}") from error
    if not inputs:
        raise ReportError("至少明确提供一层测试数据")
    if not rows:
        raise ReportError("所选输入没有可展示的测量行")
    for path in inputs:
        if path == args.out.resolve() or path.is_dir() and args.out.resolve().is_relative_to(path):
            raise ReportError("输出目录不能位于输入运行目录内")
    llm = []
    for value in args.llm:
        layer, separator, directory = value.partition("=")
        if not separator or layer not in LOADERS:
            raise ReportError("--llm 使用 l1/l2/l3=目录")
        llm.append((layer, Path(directory)))
    output_names = ("tokenless-report_zh.md", "comparison-report_zh.md")
    destinations = [(name, args.out / name) for name in output_names]
    outputs = [destination.resolve() for _, destination in destinations]
    protected = inputs + [
        path.resolve()
        for _, directory in llm
        for path in (directory / "plan.json", directory / "stats.json")
    ]
    for destination in outputs:
        if any(
            destination == source
            or (source.is_dir() and destination.is_relative_to(source))
            or destination.exists()
            and source.exists()
            and destination.samefile(source)
            for source in protected
        ):
            raise ReportError("固定报告文件不能覆盖原始输入或模型测题证据")
    _validate_destinations(args.out, destinations)
    rows = attach(combine(rows), llm)
    documents = {
        "tokenless-report_zh.md": report(rows),
        "comparison-report_zh.md": report(rows, comparison=True),
    }
    for text in documents.values():
        check_output(text, args.forbid)
    _write_reports(args.out, destinations, documents, verbose=args.verbose)
    return documents


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        generate(args)
    except (ReportError, OSError, TypeError, KeyError, AttributeError, ValueError) as error:
        message = (
            str(error)
            if isinstance(error, ReportError)
            else f"输入处理失败：{type(error).__name__}"
        )
        print(message, file=sys.stderr)
        if args.verbose:
            traceback.print_exc(file=sys.stderr)
        return 2
    print("已生成独立结果报告；未知值和未运行层保留为未测。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
