#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for aliyun-ecs CLI configuration and ECS command docs."""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path
from typing import Dict, List, Set, Tuple

SKILL_DIR = Path(__file__).resolve().parents[1] / "aliyun" / "aliyun-ecs"
SKILL_MD = SKILL_DIR / "SKILL.md"
AUTH_MD = SKILL_DIR / "references" / "authentication.md"

# Verified against official aliyun-cli v3.7.1 (`aliyun configure --help`).
INTERACTIVE_CONFIGURE_FLAGS: Set[str] = {
    "--no-browser",
    "--mode",
    "--profile",
    "-p",
    "--config-path",
    "--ram-role-name",
    "--skip-secure-verify",
    "--sso-session",
    "--cloud-sso-sign-in-url",
    "--cloud-sso-access-config",
    "--cloud-sso-account-id",
    "--oauth-site-type",
    "--endpoint-type",
    "--endpoint",
    "-e",
    "--bearer-token",
    "--bearer-token-header-key",
    "--cli-sign-version",
    "--cli-output",
    "--cli-section",
    "--help-search",
    "--help-all",
    "--help",
    "-h",
}

# Verified against official aliyun-cli v3.7.1 (`aliyun configure set --help`).
CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE: Dict[str, Set[str]] = {
    "EcsRamRole": {"--mode", "--ram-role-name", "--region"},
    "AK": {"--mode", "--access-key-id", "--access-key-secret", "--region"},
    "RamRoleArn": {
        "--mode",
        "--access-key-id",
        "--access-key-secret",
        "--ram-role-arn",
        "--role-session-name",
        "--region",
    },
}


def _section(text: str, heading: str) -> str:
    pattern = re.compile(
        rf"(?m)^(?P<hashes>#{{2,4}}) {re.escape(heading)}\n(?P<body>.*?)(?=^#{{2,4}} |\Z)",
        re.S,
    )
    match = pattern.search(text)
    if not match:
        raise AssertionError(f"missing section heading: {heading}")
    return match.group("body")


def _parse_flags(tokens: List[str]) -> Dict[str, str]:
    flags: Dict[str, str] = {}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.startswith("-"):
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                flags[tok] = ""
                idx += 1
            else:
                flags[tok] = tokens[idx + 1]
                idx += 2
        else:
            idx += 1
    return flags


def _auth_table_commands() -> Dict[str, List[str]]:
    body = _section(SKILL_MD.read_text(encoding="utf-8"), "2. 配置认证")
    commands: Dict[str, List[str]] = {}
    for line in body.splitlines():
        if not line.startswith("|") or "`aliyun " not in line:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        mode = cells[1].split("（", 1)[0].strip()
        cmd_match = re.search(r"`([^`]+)`", cells[2])
        if cmd_match:
            commands[mode] = shlex.split(cmd_match.group(1))
    return commands


def _quick_config_commands() -> List[List[str]]:
    body = _section(SKILL_MD.read_text(encoding="utf-8"), "2. 配置认证")
    block_match = re.search(r"\*\*快速配置示例：\*\*\s*```bash\n(.*?)```", body, re.S)
    if not block_match:
        raise AssertionError("missing quick configuration bash block")
    commands: List[List[str]] = []
    for raw_line in block_match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        commands.append(shlex.split(line))
    return commands


def _all_configure_commands_in_skill_md() -> List[Tuple[int, List[str]]]:
    text = SKILL_MD.read_text(encoding="utf-8")
    found: List[Tuple[int, List[str]]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for backtick in re.findall(r"`(aliyun configure[^`]*)`", line):
            found.append((lineno, shlex.split(backtick)))
        stripped = line.strip()
        if stripped.startswith("aliyun configure"):
            found.append((lineno, shlex.split(stripped)))
    return found


def _create_eni_command() -> List[str]:
    body = _section(SKILL_MD.read_text(encoding="utf-8"), "弹性网卡管理")
    for line in body.splitlines():
        if "CreateNetworkInterface" in line:
            match = re.search(r"`([^`]+)`", line)
            if match:
                return shlex.split(match.group(1))
    raise AssertionError("missing CreateNetworkInterface example in SKILL.md")


class AliyunEcsCliDocsTests(unittest.TestCase):
    def test_auth_table_uses_configure_set_and_required_flags(self) -> None:
        commands = _auth_table_commands()
        self.assertEqual(
            set(commands.keys()), {"EcsRamRole", "AK", "OAuth", "RamRoleArn"}
        )

        for mode, required_flags in CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE.items():
            with self.subTest(mode=mode):
                tokens = commands[mode]
                self.assertEqual(
                    tokens[:3],
                    ["aliyun", "configure", "set"],
                    f"{mode} non-interactive config must use `aliyun configure set`: {tokens}",
                )
                flags = _parse_flags(tokens[3:])
                self.assertEqual(flags.get("--mode"), mode)
                for flag in sorted(required_flags):
                    self.assertIn(flag, flags, f"{mode} missing required flag {flag}: {tokens}")
                    self.assertTrue(flags[flag], f"{mode} empty value for {flag}: {tokens}")

        oauth_tokens = commands["OAuth"]
        self.assertEqual(
            oauth_tokens,
            ["aliyun", "configure", "--mode", "OAuth"],
            "OAuth login is interactive and must stay `aliyun configure --mode OAuth`",
        )

    def test_quick_config_non_interactive_example_uses_configure_set(self) -> None:
        commands = _quick_config_commands()
        self.assertIn(["aliyun", "configure"], commands)

        non_interactive = [cmd for cmd in commands if len(cmd) > 2]
        self.assertEqual(len(non_interactive), 1, commands)
        tokens = non_interactive[0]
        self.assertEqual(
            tokens[:3],
            ["aliyun", "configure", "set"],
            f"quick CLI config must use `aliyun configure set`: {tokens}",
        )
        flags = _parse_flags(tokens[3:])
        mode = flags.get("--mode")
        self.assertIn(mode, CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE)
        self.assertIn("--region", flags)
        self.assertTrue(flags["--region"])
        for req in CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE[mode]:
            self.assertIn(req, flags, f"quick example for {mode} missing {req}: {tokens}")
            self.assertTrue(flags[req], f"quick example for {mode} has empty {req}: {tokens}")

    def test_no_interactive_configure_uses_configure_set_only_flags(self) -> None:
        commands = _all_configure_commands_in_skill_md()
        self.assertGreaterEqual(len(commands), 6)
        for lineno, tokens in commands:
            with self.subTest(lineno=lineno, cmd=" ".join(tokens)):
                self.assertEqual(tokens[:2], ["aliyun", "configure"])
                if len(tokens) >= 3 and tokens[2] == "set":
                    flags = _parse_flags(tokens[3:])
                    self.assertIn("--region", flags, f"line {lineno} configure set lacks --region")
                    mode = flags.get("--mode")
                    if mode in CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE:
                        for req in CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE[mode]:
                            self.assertIn(req, flags, f"line {lineno} {mode} lacks {req}")
                else:
                    flags = _parse_flags(tokens[2:])
                    invalid = sorted(set(flags.keys()) - INTERACTIVE_CONFIGURE_FLAGS)
                    self.assertEqual(
                        invalid,
                        [],
                        f"line {lineno} interactive `aliyun configure` uses invalid flags {invalid}",
                    )
                    if flags.get("--mode") in CONFIGURE_SET_REQUIRED_FLAGS_BY_MODE:
                        self.fail(
                            f"line {lineno} non-interactive {flags['--mode']} command must use `configure set`"
                        )

    def test_create_network_interface_specifies_required_security_group(self) -> None:
        tokens = _create_eni_command()
        self.assertEqual(tokens[:3], ["aliyun", "ecs", "CreateNetworkInterface"])
        flags = _parse_flags(tokens[3:])
        self.assertTrue(flags.get("--RegionId"), tokens)
        self.assertTrue(flags.get("--VSwitchId"), tokens)
        has_single = bool(flags.get("--SecurityGroupId"))
        has_list = any(
            k.startswith("--SecurityGroupIds.") and bool(v) for k, v in flags.items()
        )
        self.assertTrue(
            has_single ^ has_list,
            f"CreateNetworkInterface must specify exactly one of --SecurityGroupId or --SecurityGroupIds.N: {tokens}",
        )

    def test_authentication_reference_synopsis_matches_documented_modes(self) -> None:
        text = AUTH_MD.read_text(encoding="utf-8")
        synopsis_match = re.search(r"aliyun configure --mode \{([^}]+)\}", text)
        self.assertIsNotNone(synopsis_match, "missing mode synopsis in authentication.md")
        synopsis_modes = [m.strip() for m in synopsis_match.group(1).split("|") if m.strip()]

        documented_modes = re.findall(r"(?m)^### \d+\.\s+([A-Za-z][A-Za-z0-9]*)\b", text)
        self.assertGreaterEqual(len(documented_modes), 9)
        self.assertIn("OAuth", synopsis_modes)
        self.assertEqual(
            set(synopsis_modes),
            set(documented_modes),
            f"synopsis {synopsis_modes} does not match documented sections {documented_modes}",
        )


if __name__ == "__main__":
    unittest.main()
