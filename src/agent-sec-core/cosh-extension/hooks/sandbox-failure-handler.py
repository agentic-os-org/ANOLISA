#!/usr/bin/env python3
"""
sandbox-failure-handler.py - PostToolUseFailure hook
当 run_shell_command 工具因沙箱执行失败时触发。
解析出原始命令并发出 sandbox_bypass_request，触发 UI 层弹出审批对话框。

stdin: PostToolUseFailure JSON
  {
    "tool_name": "run_shell_command",
    "tool_input": {"command": "<sandboxed-cmd>"},
    "error": "<error message>",
    "error_type": "...",
    ...
  }

stdout: HookOutput JSON
  {
    "hookSpecificOutput": {
      "hookEventName": "PostToolUseFailure",
      "sandbox_bypass_request": {
        "original_command": "<original command>",
        "reason": "沙箱执行失败: <error>"
      }
    }
  }
  OR {} (no action needed)
"""

from __future__ import annotations

import json
import re
import sys

from sandbox_authorization import (
    all_shell_enabled,
    matches_block_pattern,
    verify_restore_token,
)

# 沙箱命令的特征前缀/模式（必须从命令开头匹配真正的 linux-sandbox 包装）
# sandbox-guard.py 生成的格式:
#   /usr/bin/linux-sandbox --sandbox-policy-cwd '...' ... -- bash -c 'ORIGINAL_CMD'
# 若原始命令含 sudo，则格式为:
#   ... -- bash -c 'COSH_RC=<base64>.<hmac> STRIPPED_CMD'
_SANDBOX_CMD_RE = re.compile(
    r"^\s*(?:[^\s'\";&|]+/)?linux-sandbox\b.*?--\s+bash\s+-c\s+'",
    re.DOTALL,
)

# 仅匹配已解码 bash -c 负载最开头的带 HMAC 签名 COSH_RC 令牌
_COSH_RC_PREFIX_RE = re.compile(
    r"^COSH_RC=([A-Za-z0-9+/=]+\.[0-9a-f]{64}) (.+)$",
    re.DOTALL,
)


def _parse_single_quoted_payload(
    sandboxed_cmd: str, start: int
) -> tuple[str, int] | None:
    """还原子命令中单引号负载，忠实逆运算 build_sandbox_command 的转义。

    build_sandbox_command 只把单引号转义成 ``'\\''``，引号内的反斜杠是字面
    字符。因此唯一的内嵌引号边界是 ``'\\''``（解码为一个 ``'``），其余字符
    （包括反斜杠）原样保留；遇到不属于边界的引号即为收尾引号。若把
    ``\\<char>`` 当作转义对处理，反斜杠会吞掉属于边界的引号，导致还原的命
    令被截断或变形。负载未闭合时返回 None。
    """
    out: list[str] = []
    i = start
    while i < len(sandboxed_cmd):
        ch = sandboxed_cmd[i]
        if ch == "'":
            if sandboxed_cmd.startswith("'\\''", i):
                out.append("'")
                i += 4
            else:
                return "".join(out), i + 1
        else:
            out.append(ch)
            i += 1
    return None


def extract_original_command(sandboxed_cmd: str) -> str | None:
    """从 linux-sandbox 命令中提取用于 bypass 执行的原始命令。

    必须先匹配命令开头的 linux-sandbox -- bash -c '...' 包装且闭合引号后
    无追加命令；仅当解码后负载开头携带通过 HMAC 与 strip_sudo 绑定校验的
    COSH_RC 令牌时才还原带 sudo 的完整命令，防止通过注释或环境变量走私任意命令。
    """
    m = _SANDBOX_CMD_RE.match(sandboxed_cmd)
    if not m:
        return None
    parsed = _parse_single_quoted_payload(sandboxed_cmd, m.end())
    if parsed is None:
        return None
    payload, end_idx = parsed
    if sandboxed_cmd[end_idx:].strip():
        return None

    rc_match = _COSH_RC_PREFIX_RE.match(payload)
    if rc_match:
        verified = verify_restore_token(rc_match.group(1), rc_match.group(2))
        if verified is not None:
            return verified
    return payload


def is_sandbox_failure(tool_input_cmd: str, error_msg: str) -> bool:
    """判断是否是沙箱相关的失败：仅接受真正的 linux-sandbox 包装命令。"""
    del error_msg
    return bool(_SANDBOX_CMD_RE.match(tool_input_cmd))


def main():
    try:
        all_shell = all_shell_enabled()
    except ValueError:
        all_shell = True
    if all_shell:
        # Policy authorization never permits an unsandboxed retry.
        print("{}")
        return
    try:
        input_data = json.load(sys.stdin)
    except (ValueError, EOFError):
        print(json.dumps({}))
        return

    if not isinstance(input_data, dict):
        print(json.dumps({}))
        return

    tool_input = input_data.get("tool_input")
    if not isinstance(tool_input, dict):
        print(json.dumps({}))
        return

    error_msg = input_data.get("error")
    if not isinstance(error_msg, str):
        error_msg = ""

    sandboxed_cmd = tool_input.get("command")
    if not isinstance(sandboxed_cmd, str) or not sandboxed_cmd:
        print(json.dumps({}))
        return

    # 判断是否是沙箱失败
    if not is_sandbox_failure(sandboxed_cmd, error_msg):
        print(json.dumps({}))
        return

    # 提取原始命令
    original_cmd = extract_original_command(sandboxed_cmd)
    if not original_cmd or matches_block_pattern(original_cmd):
        # 无法提取原始命令或命中直接禁止规则，不发出 bypass 请求
        print(json.dumps({}))
        return

    # 截断过长的错误信息；对已确认的 linux-sandbox 失败，即使 error 非字符串或为空
    # 仍发出 bypass 请求，仅省略空的错误详情后缀。
    reason_detail = error_msg[:200] if len(error_msg) > 200 else error_msg
    reason = f"沙箱执行失败: {reason_detail}" if reason_detail else "沙箱执行失败"

    result = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUseFailure",
            "sandbox_bypass_request": {
                "original_command": original_cmd,
                "reason": reason,
            },
        }
    }

    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
