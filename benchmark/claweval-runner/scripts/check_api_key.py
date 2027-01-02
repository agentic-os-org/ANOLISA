#!/usr/bin/env python3

# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Quickly verify model API keys are usable.

By default, reads claw-eval/config.yaml and tests every distinct
(api_key, base_url, model_id) triple referenced by ``model``, ``judge``,
and ``user_agent_model``. When the config has a ``user_agent_model``
section, missing or blank fields in it fall back to the YAML ``judge``
section before probing; ``JUDGE_*`` environment variables are not
resolved. Each triple is exercised with a minimal chat.completions
request via the OpenAI SDK.

Usage:
    # Test all roles configured in claw-eval/config.yaml
    python3 scripts/check_api_key.py

    # Test a specific config file
    python3 scripts/check_api_key.py --config claw-eval/config_general.yaml

    # Test arbitrary credentials directly (skips yaml)
    python3 scripts/check_api_key.py --api-key sk-xxx \\
        --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \\
        --model-id qwen3.6-plus

Exit codes:
    0 - All tested keys responded successfully
    1 - At least one key failed
    2 - Invalid arguments / config not found
"""
from __future__ import annotations
import argparse
import math
import sys
import time
from pathlib import Path
from typing import Iterable
from credential_validation import CredentialError, clean_credential
from probe_paths import (
    expand_config_path as _expand_path,
    validate_config_target as _validate_config_target,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "ce_runner"))
try:
    from redaction import redact_text as _redact_text, redact_url as _redact_url
finally:
    sys.path.pop(0)

try:
    import yaml
except ImportError:
    print("Error: pyyaml required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(2)


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects repeated mapping keys instead of keeping the last."""

    def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        first_lines: dict[object, int] = {}
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge" or not isinstance(
                key_node, yaml.ScalarNode
            ):
                continue
            if key_node.tag == "tag:yaml.org,2002:value":
                key = key_node.value
            else:
                key = self.construct_object(key_node)
            line, column = key_node.start_mark.line + 1, key_node.start_mark.column + 1
            if key in first_lines:
                raise yaml.YAMLError(
                    f"duplicate key at line {line}, column {column} "
                    f"(first used at line {first_lines[key]})"
                )
            first_lines[key] = line
        return node


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG = REPO_DIR / "claw-eval" / "config.yaml"

ROLE_KEYS = ("model", "judge", "user_agent_model")


def _configure_stdio_safe() -> None:
    """Prevent UnicodeEncodeError when printing non-ASCII replies under ASCII locales."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def _mask(api_key: object) -> str:
    if api_key is None:
        return "<empty>"
    text = str(api_key).strip()
    if not text:
        return "<empty>"
    if len(text) <= 12:
        return "***"
    return f"{text[:4]}...{text[-4:]}"


def _redact_error(error: object, target: dict) -> str:
    """Mask the target endpoint and key if a probe error echoes them."""
    text = str(error)
    base_url = target.get("base_url")
    if isinstance(base_url, str) and base_url:
        text = text.replace(base_url, _redact_url(base_url))
    api_key = target.get("api_key")
    if isinstance(api_key, str) and api_key:
        text = text.replace(api_key, _mask(api_key))
    return _redact_text(text)


def _clean_credential_field(role: str, field: str, value: object) -> str:
    """Validate and strip one string credential field from YAML config."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(
            f"section '{role}' field '{field}' must be a string, got {type(value).__name__}"
        )
    try:
        return clean_credential(f"section '{role}' field '{field}'", value)
    except CredentialError as exc:
        raise ValueError(str(exc)) from exc


def collect_targets_from_config(path: Path | str) -> list[dict]:
    """Return one entry per role in the yaml that has all required fields."""
    resolved = _expand_path(path)
    _validate_config_target(resolved, raw=path)
    if not resolved.exists():
        raise FileNotFoundError(resolved)
    with open(resolved, encoding="utf-8") as f:
        data = yaml.load(f, Loader=_UniqueKeyLoader)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(
            f"config root must be a YAML mapping, got {type(data).__name__}"
        )

    cleaned: dict[str, dict[str, str]] = {}
    for role in ROLE_KEYS:
        section = data.get(role)
        if section is None:
            continue
        if not isinstance(section, dict):
            raise ValueError(
                f"section '{role}' must be a mapping, got {type(section).__name__}"
            )
        cleaned[role] = {
            field: _clean_credential_field(role, field, section.get(field))
            for field in ("api_key", "base_url", "model_id")
        }

    targets: list[dict] = []
    for role in ROLE_KEYS:
        if role not in cleaned:
            continue
        parts = cleaned[role]
        if role == "user_agent_model":
            judge = cleaned.get("judge", {})
            parts = {
                field: parts[field] or judge.get(field, "")
                for field in ("api_key", "base_url", "model_id")
            }
        if not all(parts.values()):
            continue
        targets.append({"role": role, **parts})
    return targets


def dedupe_targets(targets: Iterable[dict]) -> list[dict]:
    """Keep one entry per unique (api_key, base_url, model_id), merging roles."""
    seen: dict[tuple, dict] = {}
    for t in targets:
        key = (t["api_key"], t["base_url"], t["model_id"])
        if key in seen:
            seen[key]["role"] += f"+{t['role']}"
        else:
            seen[key] = dict(t)
    return list(seen.values())


def test_one(target: dict, timeout: float, max_tokens: int) -> dict:
    """Send a tiny chat completion. Returns a result dict."""
    try:
        from openai import OpenAI
    except ImportError:
        return {
            "ok": False,
            "error": "openai package not installed (pip install openai)",
            "latency_ms": 0,
            "reply": "",
        }

    start = time.monotonic()
    try:
        client = OpenAI(
            api_key=target["api_key"],
            base_url=target["base_url"],
            timeout=timeout,
            max_retries=0,
        )
        resp = client.chat.completions.create(
            model=target["model_id"],
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=max_tokens,
            temperature=0,
        )
        latency_ms = int((time.monotonic() - start) * 1000)
        choices = getattr(resp, "choices", None)
        if not choices:
            gateway_err = getattr(resp, "error", None)
            detail = (
                f"gateway error: {gateway_err}"
                if gateway_err
                else "empty choices in completion response"
            )
            return {
                "ok": False,
                "error": detail,
                "latency_ms": latency_ms,
                "reply": "",
            }
        message = getattr(choices[0], "message", None)
        if message is None:
            return {
                "ok": False,
                "error": "missing message in completion choice",
                "latency_ms": latency_ms,
                "reply": "",
            }
        raw_content = getattr(message, "content", None)
        if isinstance(raw_content, list):
            parts = [
                str(part.get("text", ""))
                for part in raw_content
                if isinstance(part, dict) and part.get("text") is not None
            ]
            reply = " ".join(p for p in parts if p).strip()
        else:
            reply = (str(raw_content) if raw_content is not None else "").strip()
        return {"ok": True, "error": "", "latency_ms": latency_ms, "reply": reply}
    except Exception as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "latency_ms": latency_ms,
            "reply": "",
        }


def run(targets: list[dict], timeout: float, max_tokens: int) -> int:
    if not targets:
        print("No targets to test.", file=sys.stderr)
        return 2

    failures = 0
    for t in targets:
        header = (
            f"[{t['role']}] {t['model_id']} @ {_redact_url(t['base_url'])} "
            f"(key={_mask(t['api_key'])})"
        )
        print(header)
        result = test_one(t, timeout=timeout, max_tokens=max_tokens)
        if result["ok"]:
            preview = result["reply"][:60].replace("\n", " ")
            print(f"  OK    {result['latency_ms']} ms  reply={preview!r}")
        else:
            failures += 1
            print(f"  FAIL  {result['latency_ms']} ms  {_redact_error(result['error'], t)}")
        print()

    total = len(targets)
    passed = total - failures
    print(f"Summary: {passed}/{total} passed")
    return 0 if failures == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Quickly verify model API keys with a tiny chat completion.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Test all roles in claw-eval/config.yaml
  %(prog)s

  # Test a specific yaml
  %(prog)s --config claw-eval/config_general.yaml

  # Direct credentials (skips yaml)
  %(prog)s --api-key sk-xxx --base-url https://api.example.com/v1 --model-id qwen3.6-plus
        """,
    )
    parser.add_argument("--config", default=None,
                        help=f"YAML config to read (default: {DEFAULT_CONFIG})")
    parser.add_argument("--api-key", help="Test this key directly (skips YAML).")
    parser.add_argument("--base-url", help="Base URL when using --api-key.")
    parser.add_argument("--model-id", help="Model ID when using --api-key.")
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="Per-request timeout in seconds (default: 15).")
    parser.add_argument("--max-tokens", type=int, default=5,
                        help="max_tokens for the probe (default: 5).")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="Test every role even if credentials are identical.")
    args = parser.parse_args(argv)
    _configure_stdio_safe()

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("Error: --timeout must be a finite positive number", file=sys.stderr)
        return 2
    if args.max_tokens <= 0:
        print("Error: --max-tokens must be a positive integer", file=sys.stderr)
        return 2

    explicit_config: Path | None = None
    if args.config is not None:
        try:
            explicit_config = _expand_path(args.config)
            _validate_config_target(explicit_config, raw=args.config)
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    if any(flag is not None for flag in (args.api_key, args.base_url, args.model_id)):
        try:
            api_key = clean_credential("--api-key", args.api_key or "")
            base_url = clean_credential("--base-url", args.base_url or "")
            model_id = clean_credential("--model-id", args.model_id or "")
        except CredentialError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if not api_key:
            if args.api_key is None:
                print(
                    "Error: --api-key is required with --base-url or --model-id",
                    file=sys.stderr,
                )
            else:
                print("Error: --api-key must not be empty", file=sys.stderr)
            return 2
        if not (base_url and model_id):
            print("Error: --base-url and --model-id are required with --api-key",
                  file=sys.stderr)
            return 2
        targets = [{
            "role": "cli",
            "api_key": api_key,
            "base_url": base_url,
            "model_id": model_id,
        }]
    else:
        config_path = explicit_config if explicit_config is not None else DEFAULT_CONFIG
        try:
            targets = collect_targets_from_config(config_path)
        except FileNotFoundError as exc:
            print(f"Error: config not found: {exc}", file=sys.stderr)
            return 2
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            print(f"Error: invalid config: {exc}", file=sys.stderr)
            return 2
        except RecursionError:
            print(f"Error: invalid config: YAML nesting is too deep in {config_path}", file=sys.stderr)
            return 2
        if not targets:
            print(f"Error: no model/judge/user_agent_model entries in {config_path}",
                  file=sys.stderr)
            return 2
        if not args.no_dedupe:
            targets = dedupe_targets(targets)

    return run(targets, timeout=args.timeout, max_tokens=args.max_tokens)


if __name__ == "__main__":
    sys.exit(main())
