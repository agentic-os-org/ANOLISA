#!/usr/bin/env python3
"""
沙箱策略生成器 — 一步完成命令分类 + linux-sandbox 命令行生成

输入一条 shell 命令和工作目录，输出：
- destructive → deny（拒绝执行）
- 其他分类   → sandbox（含完整的 linux-sandbox 命令行参数）

用法：
    python3 sandbox_policy.py --cwd /workspace "git status"
    python3 sandbox_policy.py --cwd /workspace "rm -rf /"
"""

import argparse
import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

from agent_sec_cli.sandbox.classify_command import CommandClassifier

# ============================================================================
# linux-sandbox FileSystemSandboxPolicy JSON 构建
# ============================================================================


def _validate_command(command: Any) -> str:
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        raise ValueError("command must be nonempty text without NUL")
    return command


def _command_args(command: str) -> list[str]:
    # Match the classifier's fallback for unmatched quotes.
    try:
        args = shlex.split(command)
    except ValueError:
        args = command.split()
    if not args or not args[0].strip():
        raise ValueError("command must specify an executable")
    return args


def _validate_path(path: str, field: str) -> None:
    # Check POSIX syntax without resolving paths on the policy builder's host.
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", path)
        or ".." in path.split("/")
        or str(PurePosixPath(path)) != path
    ):
        raise ValueError(f"{field} requires a canonical absolute path")


def _permission_section(permissions: dict | None, name: str) -> dict:
    if permissions is None:
        return {}
    if not isinstance(permissions, dict):
        raise ValueError("additional_permissions must be an object")
    section = permissions.get(name)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(f"{name} must be an object")
    return section


def _special_entry(kind: str, access: str) -> dict[str, Any]:
    """构建 Special 类型的 FileSystemSandboxEntry。"""
    return {
        "path": {"type": "special", "value": {"kind": kind}},
        "access": access,
    }


def _absolute_path_entry(path: str, access: str) -> dict[str, Any]:
    """构建绝对路径类型的 FileSystemSandboxEntry。"""
    return {
        "path": {"type": "path", "path": path},
        "access": access,
    }


# 基础策略模板：分类 → FileSystemSandboxPolicy entries
_READ_ONLY_ENTRIES = [
    _special_entry("root", "read"),
]

_WORKSPACE_WRITE_ENTRIES = [
    _special_entry("root", "read"),
    _special_entry("current_working_directory", "write"),
    _special_entry("slash_tmp", "write"),
]


class SandboxPolicyBuilder:
    """根据分类结果 + cwd 生成 linux-sandbox 命令行参数。"""

    LINUX_SANDBOX_BIN = "linux-sandbox"

    @staticmethod
    def build(classification: dict[str, Any], cwd: str) -> dict[str, Any]:
        """
        根据分类结果生成最终的沙箱策略。

        返回格式：
        - destructive: {"decision": "deny", "classification": "destructive", "reason": "..."}
        - 其他:       {"decision": "sandbox", "classification": "...", "reason": "...",
                       "sandbox_argv": [...], "sandbox_command": "..."}
        """
        decision = classification.get("decision")
        if not isinstance(decision, str) or decision not in {
            "destructive",
            "safe",
            "default",
            "dangerous",
        }:
            raise ValueError("unknown command classification decision")
        command = _validate_command(classification.get("command"))
        _validate_path(cwd, "cwd")
        reason = classification["reason"]

        if decision == "destructive":
            return {
                "decision": "deny",
                "classification": "destructive",
                "reason": reason,
            }

        sandbox_mode = "read-only" if decision == "safe" else "workspace-write"

        filesystem_policy = SandboxPolicyBuilder._build_filesystem_policy(
            decision, classification.get("additional_permissions")
        )
        network_policy = SandboxPolicyBuilder._build_network_policy(
            decision, classification.get("additional_permissions")
        )

        sandbox_argv = SandboxPolicyBuilder._build_argv(
            cwd, filesystem_policy, network_policy, command
        )
        sandbox_command = SandboxPolicyBuilder._build_shell_command(
            cwd, filesystem_policy, network_policy, command
        )
        sandbox_summary = SandboxPolicyBuilder._build_summary(
            sandbox_mode, network_policy, filesystem_policy
        )

        return {
            "decision": "sandbox",
            "classification": decision,
            "sandbox_mode": sandbox_mode,
            "reason": reason,
            "sandbox_summary": sandbox_summary,
            "sandbox_argv": sandbox_argv,
            "sandbox_command": sandbox_command,
        }

    @staticmethod
    def _build_filesystem_policy(
        decision: str, additional_permissions: dict | None
    ) -> dict:
        """根据分类和额外权限构建 FileSystemSandboxPolicy JSON。"""
        if decision == "safe":
            entries = list(_READ_ONLY_ENTRIES)
        else:
            entries = list(_WORKSPACE_WRITE_ENTRIES)

        # 仅 default 分类允许合并额外权限
        if decision == "default":
            filesystem = _permission_section(additional_permissions, "file_system")
            for access in ("write", "read"):
                paths = filesystem.get(access)
                if paths is None:
                    continue
                if not isinstance(paths, list):
                    raise ValueError(f"file_system.{access} must be a list")
                for path in paths:
                    _validate_path(path, access)
                    if access == "write" and path == "/":
                        raise ValueError("cannot grant write access to root")
                    entries.append(_absolute_path_entry(path, access))

        return {"kind": "restricted", "entries": entries}

    @staticmethod
    def _build_network_policy(
        decision: str, additional_permissions: dict | None
    ) -> str:
        """根据分类和额外权限确定 NetworkSandboxPolicy。"""
        if decision != "default":
            return "restricted"
        enabled = _permission_section(additional_permissions, "network").get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("network.enabled must be a boolean")
        return "enabled" if enabled is True else "restricted"

    @staticmethod
    def _build_argv(
        cwd: str,
        filesystem_policy: dict,
        network_policy: str,
        command: str,
    ) -> list[str]:
        """拼接 linux-sandbox 命令行参数数组（供 subprocess 使用）。"""
        filesystem_policy_json = json.dumps(filesystem_policy, separators=(",", ":"))
        network_policy_json = json.dumps(network_policy)

        return [
            SandboxPolicyBuilder.LINUX_SANDBOX_BIN,
            "--sandbox-policy-cwd",
            cwd,
            "--file-system-sandbox-policy",
            filesystem_policy_json,
            "--network-sandbox-policy",
            network_policy_json,
            "--",
            *_command_args(command),
        ]

    @staticmethod
    def _build_shell_command(
        cwd: str,
        filesystem_policy: dict,
        network_policy: str,
        command: str,
    ) -> str:
        """生成人类可读的 shell 命令预览（隐藏冗长的 JSON 策略细节）。"""
        entry_count = len(filesystem_policy.get("entries", []))
        preview = (
            shlex.join(_command_args(command)).replace("\n", r"\n").replace("\r", r"\r")
        )
        return (
            f"linux-sandbox"
            f" --sandbox-policy-cwd {shlex.quote(cwd)}"
            f" --file-system-sandbox-policy '<{entry_count} entries>'"
            f" --network-sandbox-policy {network_policy}"
            f" -- {preview}"
        )

    @staticmethod
    def _build_summary(
        sandbox_mode: str,
        network_policy: str,
        filesystem_policy: dict,
    ) -> str:
        """生成人类可读的策略摘要（供 AI 解释使用）。"""
        network_label = "开启" if network_policy == "enabled" else "禁止"

        extra_write_paths = []
        for entry in filesystem_policy.get("entries", []):
            path_info = entry.get("path", {})
            if entry.get("access") == "write" and path_info.get("type") == "path":
                extra_write_paths.append(path_info["path"])

        parts = [f"{sandbox_mode} 模式", f"网络: {network_label}"]
        if extra_write_paths:
            parts.append(f"额外写路径: {', '.join(extra_write_paths)}")

        return " | ".join(parts)


def generate_sandbox_policy(command: str, cwd: str) -> dict[str, Any]:
    """一步完成：命令分类 → 沙箱策略生成。"""
    _validate_command(command)
    classification = CommandClassifier().classify(command)
    return SandboxPolicyBuilder.build(classification, cwd)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="沙箱策略生成器（命令分类 + linux-sandbox 命令行生成）"
    )
    parser.add_argument("command", help="要执行的 shell 命令")
    parser.add_argument("--cwd", required=True, help="命令的工作目录（绝对路径）")
    args = parser.parse_args()

    result = generate_sandbox_policy(args.command, args.cwd)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
