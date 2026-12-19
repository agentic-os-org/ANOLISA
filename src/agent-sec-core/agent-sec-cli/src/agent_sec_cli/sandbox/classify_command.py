#!/usr/bin/env python3
"""
命令安全分类器 - 四层分类 + 统一规则引擎

分类层级（优先级从高到低）：
1. destructive → 直接拒绝，不进沙箱
2. dangerous   → 沙箱执行，禁止自动补权限
3. safe        → 沙箱执行，无需补权限
4. default     → 沙箱执行，可自动补最小权限

注：分类直接决定沙箱策略（safe→只读，dangerous/default→workspace-write），分类层同时控制是否允许扩权。

用法：
    python3 classify_command.py "git status"
    python3 classify_command.py --json "rm -rf /"
"""

import json
import posixpath
import re
import shlex
import sys
from pathlib import PurePath
from typing import Any, Dict, List, Optional, Tuple

from agent_sec_cli.sandbox.rules import (
    DANGEROUS_RULES,
    DESTRUCTIVE_RULES,
    PERMISSION_RULES,
    SAFE_COMMANDS,
    SAFE_COMMANDS_LINUX,
    SAFE_CONDITIONAL,
    SHELL_UNSAFE_OPERATORS,
)

# 取值 flag：后面一个 token 是它的值，不是子命令。
# 只列出可能出现在子命令之前、且确定需要单独取值的选项；
# --flag=value 和 -Cvalue 是单 token，仍按普通 flag 跳过。
_VALUE_FLAGS: Dict[str, frozenset] = {
    "git": frozenset(
        {
            "-C",
            "-c",
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--super-prefix",
            "--config-env",
            "--attr-source",
        }
    ),
    "npm": frozenset(
        {
            "--registry",
            "--prefix",
            "--cache",
            "--userconfig",
            "--globalconfig",
            "--loglevel",
            "--proxy",
            "--https-proxy",
            "--tag",
            "--otp",
            "--scope",
            "--workspace",
            "-w",
            "--omit",
            "--include",
            "--install-strategy",
            "--save-prefix",
            "--location",
            "--before",
            "--node-version",
            "--audit-level",
        }
    ),
    "pip": frozenset(
        {
            "-i",
            "--index-url",
            "--extra-index-url",
            "--proxy",
            "--cache-dir",
            "-t",
            "--target",
            "--prefix",
            "--root",
            "--log",
            "--timeout",
            "--retries",
            "--trusted-host",
            "--cert",
            "--client-cert",
            "--python-version",
            "--platform",
            "--implementation",
            "--abi",
            "--src",
            "--upgrade-strategy",
            "--progress-bar",
            "--root-user-action",
            "--report",
            "--exists-action",
            "-C",
            "--config-settings",
            "--global-option",
            "--no-binary",
            "--only-binary",
        }
    ),
    "pip3": frozenset(
        {
            "-i",
            "--index-url",
            "--extra-index-url",
            "--proxy",
            "--cache-dir",
            "-t",
            "--target",
            "--prefix",
            "--root",
            "--log",
            "--timeout",
            "--retries",
            "--trusted-host",
            "--cert",
            "--client-cert",
            "--python-version",
            "--platform",
            "--implementation",
            "--abi",
            "--src",
            "--upgrade-strategy",
            "--progress-bar",
            "--root-user-action",
            "--report",
            "--exists-action",
            "-C",
            "--config-settings",
            "--global-option",
            "--no-binary",
            "--only-binary",
        }
    ),
    "docker": frozenset(
        {
            "-H",
            "--host",
            "-c",
            "--context",
            "--config",
            "-l",
            "--log-level",
            "--tlscacert",
            "--tlscert",
            "--tlskey",
        }
    ),
    "cargo": frozenset(
        {
            "--manifest-path",
            "--config",
            "-Z",
            "--target-dir",
            "--color",
            "-j",
            "--jobs",
            "-F",
            "--features",
            "--target",
            "--profile",
            "--message-format",
            "-p",
            "--package",
        }
    ),
    "go": frozenset({"-C"}),
    "gem": frozenset(
        {
            "--source",
            "-s",
            "--install-dir",
            "-i",
            "--bindir",
            "-n",
            "--platform",
            "--http-proxy",
            "-p",
            "--config-file",
            "--build-root",
            "--trust-policy",
        }
    ),
    "yarn": frozenset(
        {
            "--cwd",
            "--mutex",
            "--modules-folder",
            "--cache-folder",
            "--network-timeout",
            "--registry",
            "--network-concurrency",
            "--global-folder",
            "--link-folder",
            "--preferred-cache-folder",
            "--ignore-path",
            "--use-yarnrc",
        }
    ),
    "pnpm": frozenset(
        {
            "--filter",
            "-F",
            "--dir",
            "-C",
            "--registry",
            "--store-dir",
            "--reporter",
            "--config-dir",
            "--state-dir",
            "--global-dir",
            "--cache-dir",
        }
    ),
    "bundle": frozenset(
        {
            "--gemfile",
            "--path",
            "--jobs",
            "-j",
            "--retry",
            "--without",
            "--with",
            "--binstubs",
            "--shebang",
        }
    ),
}


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_SHELL_NAMES = frozenset({"bash", "sh", "zsh"})
_SHELL_VALUE_FLAGS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_SUDO_SHORT_VALUE_CHARS = frozenset(
    {"u", "g", "C", "h", "p", "r", "t", "U", "D", "R", "T"}
)
_SUDO_LONG_VALUE_FLAGS = frozenset(
    {
        "--user",
        "--group",
        "--close-from",
        "--host",
        "--prompt",
        "--role",
        "--type",
        "--other-user",
        "--chdir",
        "--chroot",
        "--command-timeout",
    }
)
_ENV_SHORT_VALUE_CHARS = frozenset({"u", "C"})
_ENV_LONG_VALUE_FLAGS = frozenset(
    {
        "--unset",
        "--chdir",
        "--block-signal",
        "--default-signal",
        "--ignore-signal",
    }
)
_REDIR_FD_DUP_RE = re.compile(r"[0-9]*[<>]&[0-9-]+")
_REDIR_OP_RE = re.compile(r"&>>?|>&|[0-9]*>>|[0-9]*>\||[0-9]*>|[0-9]*<<<?")


def _normalize_posix_path(path: str) -> str:
    """规范化 POSIX 路径（折叠冗余斜杠与 . / ..，并折叠双前导斜杠）。"""
    norm = posixpath.normpath(path)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return norm


def _unwrap_one_prefix(parts: List[str]) -> Optional[List[str]]:
    """剥离最外层单个命令前缀包装器（KEY=VAL / sudo / env / nohup / command）。

    若无外层包装器或剥离后无剩余命令，返回 None。
    """
    if not parts:
        return None

    # 1. 前置环境变量赋值：KEY=VAL [KEY2=VAL2 ...] cmd ...
    if _ENV_ASSIGN_RE.match(parts[0]):
        i = 0
        while i < len(parts) and _ENV_ASSIGN_RE.match(parts[i]):
            i += 1
        return parts[i:] if i < len(parts) else None

    cmd = PurePath(parts[0]).name

    # 2. sudo [options] [--] cmd ...
    if cmd == "sudo":
        i = 1
        while i < len(parts):
            tok = parts[i]
            if tok == "--":
                i += 1
                break
            if tok.startswith("--"):
                if tok in _SUDO_LONG_VALUE_FLAGS:
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("-") and tok != "-":
                # 按 getopt 语义从左到右扫描短选项簇：
                # 遇到取值短选项时，同 token 内有后续字符表示连写值（仅推进 1）；
                # 位于 token 末尾则消费下一个 token（推进 2）。
                consumed_next = False
                for idx, ch in enumerate(tok[1:]):
                    if ch in _SUDO_SHORT_VALUE_CHARS:
                        if idx == len(tok) - 2:
                            consumed_next = True
                        break
                i += 2 if consumed_next else 1
                continue
            break
        return parts[i:] if i < len(parts) else None

    # 3. env [options] [KEY=VAL ...] [--] cmd ...
    if cmd == "env":
        cur_parts = list(parts)
        i = 1
        split_expansions = 0
        while i < len(cur_parts):
            tok = cur_parts[i]
            if tok == "--":
                i += 1
                break
            if tok == "-":
                i += 1
                continue
            if tok == "--split-string" or tok.startswith("--split-string="):
                if split_expansions >= 4:
                    return None
                if tok == "--split-string":
                    if i + 1 >= len(cur_parts):
                        return None
                    split_str = cur_parts[i + 1]
                    rest = cur_parts[i + 2 :]
                else:
                    split_str = tok[len("--split-string=") :]
                    rest = cur_parts[i + 1 :]
                try:
                    split_tokens = shlex.split(split_str)
                except ValueError:
                    split_tokens = split_str.split()
                cur_parts = cur_parts[:i] + split_tokens + rest
                split_expansions += 1
                continue
            if tok.startswith("--"):
                if tok in _ENV_LONG_VALUE_FLAGS:
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("-") and len(tok) > 1:
                consumed_next = False
                did_split = False
                for idx, ch in enumerate(tok[1:]):
                    if ch == "S":
                        if split_expansions >= 4:
                            return None
                        attached = tok[2 + idx :]
                        if attached:
                            split_str = attached
                            rest = cur_parts[i + 1 :]
                        else:
                            if i + 1 >= len(cur_parts):
                                return None
                            split_str = cur_parts[i + 1]
                            rest = cur_parts[i + 2 :]
                        try:
                            split_tokens = shlex.split(split_str)
                        except ValueError:
                            split_tokens = split_str.split()
                        cur_parts = cur_parts[:i] + split_tokens + rest
                        split_expansions += 1
                        did_split = True
                        break
                    if ch in _ENV_SHORT_VALUE_CHARS:
                        if idx == len(tok) - 2:
                            consumed_next = True
                        break
                if did_split:
                    continue
                i += 2 if consumed_next else 1
                continue
            if _ENV_ASSIGN_RE.match(tok):
                i += 1
                continue
            break
        return cur_parts[i:] if i < len(cur_parts) else None

    # 4. nohup [--] cmd ...
    if cmd == "nohup":
        i = 1
        if i < len(parts) and parts[i] == "--":
            i += 1
        return parts[i:] if i < len(parts) else None

    # 5. command [-p|-v|-V] [--] cmd ...
    if cmd == "command":
        i = 1
        while i < len(parts):
            tok = parts[i]
            if tok == "--":
                i += 1
                break
            if (
                tok.startswith("-")
                and len(tok) > 1
                and set(tok[1:]).issubset({"p", "v", "V"})
            ):
                i += 1
                continue
            break
        return parts[i:] if i < len(parts) else None

    return None


def _unwrap_command_prefix(parts: List[str]) -> List[str]:
    """循环剥离所有外层命令包装器（KEY=VAL / sudo / env / nohup / command）。

    若命令本身仅含包装器而无后续命令（如单独的 sudo / env），保持原样返回。
    """
    cur = parts
    while cur:
        nxt = _unwrap_one_prefix(cur)
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def _extract_shell_c_script(
    parts: List[str], *, safe_options_only: bool = False
) -> Optional[str]:
    """从 bash/sh/zsh [-e] [-xc] -c <script> 中提取脚本内容；遇到 -- 后不认 -c。"""
    if len(parts) < 3:
        return None
    if PurePath(parts[0]).name not in _SHELL_NAMES:
        return None

    i = 1
    while i < len(parts):
        tok = parts[i]
        if tok == "--":
            return None
        if safe_options_only and not re.fullmatch(r"-[ceux]+", tok):
            return None
        if tok in _SHELL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            flags = tok[1:]
            if flags.isalpha() and "c" in flags:
                return parts[i + 1] if i + 1 < len(parts) else None
            i += 1
            continue
        if tok.startswith("+") and len(tok) > 1:
            i += 1
            continue
        return None
    return None


_QUOTED_HEREDOC = re.compile(
    r"""<<(?P<tabs>-?)[ \t]*(?:'(?P<single>[^'\n]*)'|"(?P<double>[^"\\\n]*)")"""
    r"(?=[ \t]*(?:\n|$))"
)


def _quoted_body_end(segment: str, script: str, start: int) -> int:
    """Find the closing line of literal stdin for a simple data reader."""
    reader = re.match(
        r"[ \t]*(?:cat|wc|sort|uniq|head|tail)\b(?:[ \t]+[\w./-]+)*[ \t]*", segment
    )
    if not reader:
        return start
    header = _QUOTED_HEREDOC.fullmatch(segment[reader.end() :].rstrip(" \t"))
    if not header:
        return start
    delimiter = header["single"] if header["single"] is not None else header["double"]
    pos = start + 1
    while pos < len(script):
        end = script.find("\n", pos)
        if end < 0:
            end = len(script)
        line = script[pos:end]
        if (line.lstrip("\t") if header["tabs"] else line) == delimiter:
            return end
        pos = end + 1
    return start


def _split_shell_segments(
    script: str, *, bodies: Optional[List[Tuple[int, int]]] = None
) -> List[str]:
    """引号感知地按 shell 控制分隔符（&&, ||, ;, |, 换行）切分脚本文本。"""
    segments: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(script)

    while i < n:
        ch = script[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(script[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue

        if ch == "\n" and "<" in buf:
            end = _quoted_body_end("".join(buf), script, i)
            if end > i:
                if bodies is not None:
                    bodies.append((i, end))
                i = end

        if script[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch in (";", "\n") or (ch == "|" and not (i > 0 and script[i - 1] == ">")):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if (
            ch == "&"
            and (i == 0 or script[i - 1] not in "<>")
            and (i + 1 >= n or script[i + 1] not in ">&")
        ):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _strip_shell_redirections(segment: str) -> str:
    """引号感知地剥离常见 shell 重定向（>/dev/null, 2>/dev/null, 2>&1, &>/dev/null 等）。"""
    out: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(segment)

    while i < n:
        ch = segment[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(segment[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(segment[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue

        at_word_start = i == 0 or segment[i - 1].isspace() or segment[i - 1] in "(){}"

        # 1. fd 复制重定向：2>&1, >&2, <&0, 2>&-
        m_dup = _REDIR_FD_DUP_RE.match(segment, i)
        if m_dup and (not m_dup.group(0)[0].isdigit() or at_word_start):
            out.append(" ")
            i = m_dup.end()
            continue

        # 2. 文件重定向：>/dev/null, 2>/dev/null, >>/tmp/log, &>/dev/null, </dev/null
        m_op = _REDIR_OP_RE.match(segment, i)
        if m_op and (not m_op.group(0)[0].isdigit() or at_word_start):
            j = m_op.end()
            while j < n and segment[j].isspace():
                j += 1
            # 跳过目标路径 token（引号感知）
            t_single = False
            t_double = False
            while j < n:
                tc = segment[j]
                if t_single:
                    if tc == "'":
                        t_single = False
                    j += 1
                    continue
                if t_double:
                    if tc == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if tc == '"':
                        t_double = False
                    j += 1
                    continue
                if tc == "\\" and j + 1 < n:
                    j += 2
                    continue
                if tc == "'":
                    t_single = True
                    j += 1
                    continue
                if tc == '"':
                    t_double = True
                    j += 1
                    continue
                if tc.isspace() or tc in "(){}|;&<>":
                    break
                j += 1
            out.append(" ")
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out).strip()


def _strip_outer_grouping(segment: str) -> str:
    """剥离分段首尾的括号/花括号（处理 (rm -rf /)、{ rm -rf /; } 与子 shell 边界）。"""
    s = segment.strip()
    while s and s[0] in "({":
        s = s[1:].lstrip()
    while s and s[-1] in ")}":
        s = s[:-1].rstrip()
    return s


def _extract_command_substitutions(script: str) -> List[str]:
    """提取脚本中（非单引号内）的 $(...) 与 `...` 命令替换体。"""
    extracted: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(script)

    while i < n:
        ch = script[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            in_double = not in_double
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and script[i + 1] == "(":
            depth = 1
            j = i + 2
            sub_single = False
            sub_double = False
            while j < n and depth > 0:
                sc = script[j]
                if sub_single:
                    if sc == "'":
                        sub_single = False
                elif sub_double:
                    if sc == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if sc == '"':
                        sub_double = False
                else:
                    if sc == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if sc == "'":
                        sub_single = True
                    elif sc == '"':
                        sub_double = True
                    elif sc == "(":
                        depth += 1
                    elif sc == ")":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if depth == 0:
                inner = script[i + 2 : j].strip()
                if inner:
                    extracted.append(inner)
                i = j + 1
                continue
        if ch == "`":
            j = i + 1
            while j < n:
                if script[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if script[j] == "`":
                    break
                j += 1
            if j < n and script[j] == "`":
                inner = script[i + 1 : j].strip()
                if inner:
                    extracted.append(inner)
                i = j + 1
                continue
        i += 1

    return extracted


def _extract_subcommand(cmd: str, args: List[str]) -> Optional[str]:
    """返回第一个子命令参数，跳过取值 flag 的值。"""
    value_flags = _VALUE_FLAGS.get(cmd, frozenset())
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg.startswith("-"):
            skip_value = arg in value_flags
            continue
        return arg
    return None


class RuleEngine:
    """统一规则匹配引擎 - 支持 rules.py 中所有 Match Schema 字段"""

    @staticmethod
    def match_rule(rule: dict, parts: List[str], full_cmd: str) -> Tuple[bool, str]:
        """
        检查命令是否匹配规则。
        返回 (matched, reason)
        """
        if not parts:
            return False, ""

        cmd = PurePath(parts[0]).name
        args = parts[1:]
        reason = rule.get("reason", "")

        # OS 限制
        if "os" in rule and sys.platform != rule["os"]:
            return False, ""

        # --- 主匹配条件（互斥） ---

        # pattern: 全命令字面子串匹配
        if "pattern" in rule:
            return (True, reason) if rule["pattern"] in full_cmd else (False, "")

        # command_prefix: 前缀匹配（mkfs.ext4 等）
        if "command_prefix" in rule:
            return (
                (True, reason)
                if cmd.startswith(rule["command_prefix"])
                else (False, "")
            )

        # command: 精确匹配可执行文件名
        if "command" in rule:
            if cmd != rule["command"]:
                return False, ""
        else:
            return False, ""

        # --- 附加条件（AND 逻辑，全部满足才命中） ---

        # recursive: sudo 等递归检查子命令
        if rule.get("recursive") and len(parts) > 1:
            return True, reason

        # first_arg_in: 第一个参数须在列表中
        if "first_arg_in" in rule:
            if not args or args[0] not in rule["first_arg_in"]:
                return False, ""

        # flags: 含这些 flag 才命中（OR 逻辑）
        if "flags" in rule:
            if not any(arg in rule["flags"] for arg in args):
                return False, ""

        # subcommands: 子命令匹配（第一个非 flag 参数，跳过取值 flag 的值）
        if "subcommands" in rule:
            subcmd = _extract_subcommand(cmd, args)
            if subcmd not in rule["subcommands"]:
                return False, ""

        # target_in: 位置参数在此列表中
        if "target_in" in rule:
            targets = [a for a in args if not a.startswith("-")]
            if not any(
                t == d or t.startswith(d + "/")
                for t in targets
                for d in rule["target_in"]
            ):
                return False, ""

        # args_contain: 参数含这些子串（OR 逻辑）
        if "args_contain" in rule:
            check_args = args
            if cmd == "dd":
                check_args = [
                    (
                        f"of={_normalize_posix_path(a[3:])}"
                        if a.startswith("of=") and a[3:]
                        else a
                    )
                    for a in args
                ]
            found = False
            for pat in rule["args_contain"]:
                if " " in pat:
                    if all(t in check_args for t in pat.split()):
                        found = True
                        break
                else:
                    if any(pat in arg for arg in check_args):
                        found = True
                        break
            if not found:
                return False, ""

        # predicate: 命名谓词，覆盖固定 token 无法穷举的等价写法
        if "predicate" in rule:
            if not _PREDICATES[rule["predicate"]](args):
                return False, ""

        return True, reason


def _rm_has_force(args: List[str]) -> bool:
    """rm 是否带 force 选项：-f、合并短选项（-rf/-Rf/-vrf）、--force 及其缩写。"""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            name = arg[2:]
            # --f/--fo/--for/--forc/--force；rm 的长选项里 f 开头的只有 --force
            if name and "force".startswith(name):
                return True
        elif arg.startswith("-") and len(arg) > 1 and "f" in arg[1:]:
            return True
    return False


def _is_sigkill_spec(spec: str) -> bool:
    """信号说明符是否为 SIGKILL：9、KILL、SIGKILL（大小写不敏感）。"""
    upper = spec.upper()
    return upper in ("KILL", "SIGKILL") or (
        upper.isascii() and upper.isdigit() and upper.lstrip("0") == "9"
    )


def _kill_sigkill_all(args: List[str]) -> bool:
    """kill 是否以 SIGKILL 作用于 pid -1（所有进程）。

    覆盖 procps /bin/kill 与 bash 内建的等价写法：-9、-KILL、-SIGKILL、
    -s KILL、-sKILL、-n 9、--signal=KILL、--signal 9（含 --sig 等缩写），
    以及 -- 之后的 -1。信号与 -1 的先后顺序不限。
    """
    sigkill = False
    target_all = False
    after_dashdash = False
    skip_next = False
    for i, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if after_dashdash:
            target_all = target_all or arg == "-1"
            continue
        if arg == "--":
            after_dashdash = True
        elif arg == "-1":
            target_all = True
        elif arg.startswith("--"):
            name, eq, value = arg[2:].partition("=")
            if name and "signal".startswith(name):
                if eq:
                    sigkill = sigkill or _is_sigkill_spec(value)
                elif i + 1 < len(args):
                    sigkill = sigkill or _is_sigkill_spec(args[i + 1])
                    skip_next = True
        elif arg.startswith("-") and len(arg) > 1:
            body = arg[1:]
            if _is_sigkill_spec(body):  # -9 -KILL -SIGKILL -kill
                sigkill = True
            elif body in ("s", "n"):  # -s KILL / -n 9
                if i + 1 < len(args):
                    sigkill = sigkill or _is_sigkill_spec(args[i + 1])
                    skip_next = True
            elif body[0] in ("s", "n"):  # -sKILL / -n9
                sigkill = sigkill or _is_sigkill_spec(body[1:])
    return sigkill and target_all


_PREDICATES = {
    "rm_force": _rm_has_force,
    "kill_sigkill_all": _kill_sigkill_all,
}


class CommandClassifier:
    def __init__(self) -> None:
        self.engine = RuleEngine()

    @staticmethod
    def _parse_command(command: str) -> List[str]:
        try:
            return shlex.split(command)
        except ValueError:
            return command.split()

    _MAX_WRAPPER_DEPTH = 4

    @staticmethod
    def _extract_shell_commands(
        parts: List[str], *, reject_unsafe_ops: bool = True
    ) -> Optional[List[List[str]]]:
        """从 bash/sh/zsh -c "..." 形式提取内部命令。

        reject_unsafe_ops=True（供 _is_safe 使用）：含不安全操作符时直接返回 None，绝不放行。
        reject_unsafe_ops=False（供 destructive/dangerous 使用）：剥离重定向与外层括号后切分。
        """
        script = _extract_shell_c_script(parts, safe_options_only=reject_unsafe_ops)
        if script is None:
            return None

        if reject_unsafe_ops:
            if any(op in script for op in SHELL_UNSAFE_OPERATORS):
                return None
            result: List[List[str]] = []
            for s in _split_shell_segments(script):
                s = s.strip()
                if s:
                    try:
                        tokens = shlex.split(s)
                    except ValueError:
                        return None
                    if tokens:
                        result.append(tokens)
            return result or None

        bodies: List[Tuple[int, int]] = []
        if "<<" in script:
            _split_shell_segments(script, bodies=bodies)
            for start, end in reversed(bodies):
                script = script[:start] + script[end:]
        scripts_to_parse: List[str] = [script]
        frontier: List[str] = [script]
        for _ in range(CommandClassifier._MAX_WRAPPER_DEPTH):
            next_frontier: List[str] = []
            for item in frontier:
                for sub in _extract_command_substitutions(item):
                    scripts_to_parse.append(sub)
                    next_frontier.append(sub)
            if not next_frontier:
                break
            frontier = next_frontier

        result = []
        for raw_script in scripts_to_parse:
            for seg in _split_shell_segments(raw_script):
                cleaned = _strip_outer_grouping(_strip_shell_redirections(seg))
                cleaned = _strip_shell_redirections(cleaned)
                if not cleaned:
                    continue
                try:
                    tokens = shlex.split(cleaned)
                except ValueError:
                    tokens = cleaned.split()
                if tokens:
                    result.append(tokens)
        return result or None

    def _check_rules(
        self, rules: List[dict], parts: List[str], full_cmd: str
    ) -> Tuple[bool, str]:
        """检查命令是否匹配规则列表"""
        for rule in rules:
            matched, reason = self.engine.match_rule(rule, parts, full_cmd)
            if matched:
                return True, reason
        return False, ""

    def _check_with_shell_wrapper(
        self,
        rules: List[dict],
        parts: List[str],
        full_cmd: str,
        *,
        depth: int = 0,
    ) -> Tuple[bool, str]:
        """检查命令（含前置包装器解包与 shell wrapper 有限深度递归，任一子命令匹配即可）"""
        if not parts:
            return False, ""

        # 逐层剥离前置包装器（KEY=VAL / sudo / env / nohup / command），每层都检查规则
        candidates: List[List[str]] = []
        cur = parts
        while True:
            candidates.append(cur)
            nxt = _unwrap_one_prefix(cur)
            if not nxt or nxt == cur:
                break
            cur = nxt

        for idx, cand in enumerate(candidates):
            cand_cmd = full_cmd if idx == 0 else shlex.join(cand)
            matched, reason = self._check_rules(rules, cand, cand_cmd)
            if matched:
                return True, reason

        if depth >= self._MAX_WRAPPER_DEPTH:
            return False, ""

        unwrapped = candidates[-1]
        all_commands = self._extract_shell_commands(unwrapped, reject_unsafe_ops=False)
        if all_commands:
            for sub_parts in all_commands:
                m, r = self._check_with_shell_wrapper(
                    rules, sub_parts, shlex.join(sub_parts), depth=depth + 1
                )
                if m:
                    return True, r
        return False, ""

    # --- 四层检测 ---

    def _is_destructive(self, parts: List[str], full_cmd: str) -> Tuple[bool, str]:
        """检查是否为毁灭性命令（含前置包装器解包与 shell wrapper 递归）"""
        return self._check_with_shell_wrapper(DESTRUCTIVE_RULES, parts, full_cmd)

    def _is_dangerous(self, parts: List[str], full_cmd: str) -> Tuple[bool, str]:
        """检查是否为危险命令"""
        # sudo 递归：所有 sudo 子命令视为 dangerous（destructive 层已优先检查）
        if parts and PurePath(parts[0]).name == "sudo" and len(parts) > 1:
            return True, f"sudo 提权执行: {' '.join(parts[1:])}"
        return self._check_with_shell_wrapper(DANGEROUS_RULES, parts, full_cmd)

    @staticmethod
    def _is_safe_command(parts: List[str]) -> Tuple[bool, str]:
        """单条命令安全检查（frozenset + 条件规则 + 特殊处理）"""
        if not parts:
            return False, ""
        cmd = PurePath(parts[0]).name
        args = parts[1:]

        # 1. 无条件安全命令
        if cmd in SAFE_COMMANDS:
            return True, f"安全命令: {cmd}"
        if sys.platform == "linux" and cmd in SAFE_COMMANDS_LINUX:
            return True, f"安全命令(Linux): {cmd}"

        # 2. 条件安全命令（deny_args / deny_arg_prefixes 检查）
        for rule in SAFE_CONDITIONAL:
            if cmd != rule["command"]:
                continue
            deny_args = rule.get("deny_args", [])
            deny_prefixes = rule.get("deny_arg_prefixes", [])
            for arg in args:
                # 精确匹配
                if arg in deny_args:
                    return False, ""
                # = 结尾做前缀匹配（--output= 匹配 --output=file.txt）
                if any(arg.startswith(d) for d in deny_args if d.endswith("=")):
                    return False, ""
                # 前缀匹配（-o 匹配 -ofile.txt）
                if any(arg.startswith(p) and len(arg) > len(p) for p in deny_prefixes):
                    return False, ""
            return True, rule.get("reason", f"条件安全: {cmd}")

        # 3. git 特殊处理：非危险 / 非网络子命令视为安全
        if cmd == "git":
            subcmd = _extract_subcommand(cmd, args)
            dangerous_subcmds = {"clean"}
            network_subcmds = {"clone", "fetch", "pull", "push"}
            if subcmd is None or (
                subcmd not in dangerous_subcmds and subcmd not in network_subcmds
            ):
                return True, f"安全 git 操作: git {subcmd or ''}"
            return False, ""

        # 4. sed 特殊处理：无 -i 时为只读
        if cmd == "sed":
            if not any(a == "-i" or a.startswith("-i") for a in args):
                return True, "sed 只读模式"
            return False, ""

        return False, ""

    def _is_safe(self, parts: List[str], full_cmd: str) -> Tuple[bool, str]:
        """安全命令检测（含 shell wrapper 递归，所有子命令须安全）"""
        normalized = ["bash" if p == "zsh" else p for p in parts]
        ok, reason = self._is_safe_command(normalized)
        if ok:
            return True, reason
        # shell wrapper 递归：bash -c "cmd1 && cmd2" 所有子命令都安全才算安全
        all_commands = self._extract_shell_commands(normalized)
        if all_commands:
            for cmd in all_commands:
                m, _ = self._is_safe_command(cmd)
                if not m:
                    return False, ""
            return True, "shell 中所有命令都是安全的"
        return False, ""

    # --- 额外权限 ---

    @staticmethod
    def _convert_grant(grant: Optional[dict]) -> Optional[dict]:
        """将 rules.py 的 grant 格式转为 additional_permissions 格式"""
        if not grant:
            return None
        result = {}
        if grant.get("network"):
            result["network"] = {"enabled": True}
        if grant.get("write_paths"):
            result.setdefault("file_system", {})["write"] = grant["write_paths"]
        return result or None

    def _get_additional_permissions(self, parts: List[str]) -> Optional[dict]:
        """从 PERMISSION_RULES 查找匹配的额外权限（优先匹配更具体的规则）"""
        if not parts:
            return None
        cmd = PurePath(parts[0]).name
        args = parts[1:]

        for rule in PERMISSION_RULES:
            if rule.get("command") != cmd:
                continue
            # 子命令匹配（跳过取值 flag 的值）
            if "subcommands" in rule:
                subcmd = _extract_subcommand(cmd, args)
                if subcmd not in rule["subcommands"]:
                    continue
            # args_contain 匹配（参数须包含指定值）
            if "args_contain" in rule:
                if not any(pat in args for pat in rule["args_contain"]):
                    continue
            return self._convert_grant(rule.get("grant"))
        return None

    # --- 主入口 ---

    def classify(self, command: str) -> Dict[str, Any]:
        """分类命令，返回四层分类结果 + 基础策略 + 额外权限。"""
        parts = self._parse_command(command)

        ok, reason = self._is_destructive(parts, command)
        if ok:
            return {
                "decision": "destructive",
                "reason": reason,
                "command": command,
                "additional_permissions": None,
            }

        ok, reason = self._is_dangerous(parts, command)
        if ok:
            return {
                "decision": "dangerous",
                "reason": reason,
                "command": command,
                "additional_permissions": None,  # dangerous 禁止自动补权限
            }

        ok, reason = self._is_safe(parts, command)
        if ok:
            return {
                "decision": "safe",
                "reason": reason,
                "command": command,
                "additional_permissions": None,  # safe 不需要补权限
            }

        # default: 唯一允许自动补权限的类别
        return {
            "decision": "default",
            "reason": "未匹配已知分类，使用默认沙箱策略",
            "command": command,
            "additional_permissions": self._get_additional_permissions(parts),
        }


def main():
    import argparse

    parser = argparse.ArgumentParser(description="命令安全分类器（四层分类）")
    parser.add_argument("command", help="要分类的命令")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")
    args = parser.parse_args()

    result = CommandClassifier().classify(args.command)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"命令: {args.command}")
        print(f"分类: {result['decision']}")
        print(f"原因: {result['reason']}")
        if result["additional_permissions"]:
            print(
                f"额外权限: {json.dumps(result['additional_permissions'], ensure_ascii=False)}"
            )


if __name__ == "__main__":
    main()
