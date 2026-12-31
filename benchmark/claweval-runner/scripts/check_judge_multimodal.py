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

"""Check whether a judge model supports multimodal (vision) input.

Sends a tiny 1x1 red PNG and asks what color it is. If the model can
"see" the image it responds with a color name; otherwise "NO_IMAGE".

Usage:
    python scripts/check_judge_multimodal.py --config claw-eval/config.yaml
    python scripts/check_judge_multimodal.py --model qwen3.6-plus --api-key sk-xxx
    JUDGE_MODEL_ID=qwen-vl-max python scripts/check_judge_multimodal.py

Exit codes:
    0 - Judge model supports multimodal (vision) input
    1 - Judge model does NOT support multimodal input or error occurred
"""
from __future__ import annotations
import argparse
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from credential_validation import CredentialError, clean_credential
from probe_paths import (
    expand_config_path as _expand_config_path,
    validate_config_target as _validate_config_target,
)

# Phrases emitted by text-only models or image-stripping proxies that refuse
# vision inputs without echoing the exact ``NO_IMAGE`` token.
_NO_VISION_PATTERNS = (
    re.compile(r"\bno[_ ]+image\b"),
    re.compile(r"\bno[_ ]+picture\b"),
    re.compile(r"\bno[_ ]+visual\b"),
    re.compile(r"\b(?:cannot|can't|unable to)\s+(?:see|view|process|read|access|inspect)\b"),
    re.compile(r"\bdo(?:n't| not)\s+(?:see|have access to)\s+(?:any|the|an)\s+(?:image|picture|visual)"),
    re.compile(r"\btext[- ]only\b"),
    re.compile(r"\bimage\s+(?:was|is)\s+not\s+(?:provided|attached|visible|included)\b"),
)


def _redact_url(url: object) -> str:
    """Strip embedded userinfo credentials from a URL before printing."""
    if not isinstance(url, str):
        return "<invalid-url>"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment))


def _configure_stdio_safe() -> None:
    """Prevent UnicodeEncodeError when printing non-ASCII text under ASCII locales."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def _extract_response_text(resp) -> str:
    """Safely extract text content from an OpenAI chat completion response."""
    choices = getattr(resp, "choices", None)
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    if message is None:
        return ""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return " ".join(parts)
    return ""

# ── Tiny 1x1 red PNG (base64) ──────────────────────────────────────────
TINY_RED_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)

PROBE_PROMPT = (
    "You are a vision capability probe. Look at the image and answer "
    "ONLY with the single word for its color. If you cannot see any "
    "image, answer ONLY: NO_IMAGE"
)


_DEFAULT_TIMEOUT = 30.0


def _validate_timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("--timeout must be a positive finite number")
    timeout = float(value)
    if timeout != timeout or timeout <= 0 or timeout == float("inf"):
        raise ValueError("--timeout must be a positive finite number")
    return timeout


def check_multimodal(model: str, base_url: str, api_key: str,
                     client_factory=None, *, timeout: float = _DEFAULT_TIMEOUT) -> bool:
    """Test whether *model* can process image inputs.

    Args:
        model: Judge model ID.
        base_url: API base URL.
        api_key: API key.
        client_factory: Optional callable(model, base_url, api_key) -> client.
            Injected for testability; defaults to ``openai.OpenAI``.
        timeout: Request timeout in seconds passed to ``openai.OpenAI``.

    Returns True if the model appears to support vision, False otherwise.
    """
    validated_timeout = _validate_timeout(timeout)
    if client_factory is None:
        try:
            from openai import OpenAI
        except ImportError:
            raise RuntimeError("openai package not available")
        client_factory = lambda m, b, k: OpenAI(
            api_key=k, base_url=b, timeout=validated_timeout
        )  # noqa: E731

    client = client_factory(model, base_url, api_key)

    resp = client.chat.completions.create(
        model=model,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": PROBE_PROMPT},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{TINY_RED_PNG_B64}"}},
            ],
        }],
        temperature=0.0,
        max_tokens=16,
    )
    text = _extract_response_text(resp).strip().lower()

    if not text:
        return False
    if "no_image" in text or any(p.search(text) for p in _NO_VISION_PATTERNS):
        return False
    return True


def _clean_yaml_str(field: str, value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        print(
            f"[ERROR] Invalid 'judge.{field}' value: expected string, got {type(value).__name__}"
        )
        sys.exit(1)
    try:
        return clean_credential(f"judge.{field}", value)
    except CredentialError as exc:
        print(f"[ERROR] Invalid 'judge.{field}' value: {exc}")
        sys.exit(1)


def _validate_optional_cli_value(flag: str, value: str | None) -> str | None:
    """Return trimmed *value* when explicitly passed, or exit 1 if blank."""
    if value is None:
        return None
    try:
        cleaned = clean_credential(flag, value)
    except CredentialError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(1)
    if not cleaned:
        print(f"[ERROR] {flag} must not be empty.")
        sys.exit(1)
    return cleaned


def _load_config_yaml(config_path: str | Path) -> dict:
    """Load judge config from a claw-eval config YAML file."""
    try:
        import yaml
    except ImportError:
        print("[ERROR] pyyaml required; install with: pip install pyyaml")
        sys.exit(1)
    try:
        resolved = _expand_config_path(config_path)
        _validate_config_target(resolved, raw=config_path)
    except (ValueError, OSError) as exc:
        print(f"[ERROR] {exc}")
        sys.exit(1)
    class _UniqueKeyLoader(yaml.SafeLoader):
        """SafeLoader that rejects repeated mapping keys instead of keeping the last."""

        def compose_mapping_node(self, anchor):
            node = super().compose_mapping_node(anchor)
            first_lines = {}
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

    try:
        with open(resolved, encoding="utf-8") as f:
            data = yaml.load(f, Loader=_UniqueKeyLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        print(f"[ERROR] Failed to load config {resolved}: {exc}")
        sys.exit(1)
    except RecursionError:
        print(f"[ERROR] Failed to load config {resolved}: YAML nesting is too deep")
        sys.exit(1)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        print(
            f"[ERROR] Invalid config {resolved}: root must be a YAML mapping"
        )
        sys.exit(1)
    judge = data.get("judge")
    if judge is None:
        judge = {}
    if not isinstance(judge, dict):
        print(
            f"[ERROR] Invalid 'judge' section in {resolved}: expected a YAML mapping"
        )
        sys.exit(1)
    return {
        "model": _clean_yaml_str("model_id", judge.get("model_id")),
        "base_url": _clean_yaml_str("base_url", judge.get("base_url")),
        "api_key": _clean_yaml_str("api_key", judge.get("api_key")),
    }


def main(argv: list[str] | None = None):
    """CLI entry point."""
    _configure_stdio_safe()
    parser = argparse.ArgumentParser(
        description="Check whether a judge model supports multimodal (vision) input",
        allow_abbrev=False,
    )
    parser.add_argument("--config", help="Path to claw-eval config YAML")
    parser.add_argument("--model", help="Judge model ID")
    parser.add_argument("--base-url", help="Judge API base URL")
    parser.add_argument("--api-key", help="Judge API key")
    parser.add_argument(
        "--timeout",
        type=float,
        default=_DEFAULT_TIMEOUT,
        help=f"Request timeout in seconds (default: {_DEFAULT_TIMEOUT})",
    )
    args = parser.parse_args(argv)
    try:
        timeout = _validate_timeout(args.timeout)
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(1)

    resolved_config: Path | None = None
    if args.config is not None:
        try:
            resolved_config = _expand_config_path(args.config)
            _validate_config_target(resolved_config, raw=args.config)
        except (ValueError, OSError) as exc:
            print(f"[ERROR] {exc}")
            sys.exit(1)

    cli_model = _validate_optional_cli_value("--model", args.model)
    cli_base_url = _validate_optional_cli_value("--base-url", args.base_url)
    cli_api_key = _validate_optional_cli_value("--api-key", args.api_key)

    if resolved_config is not None:
        cfg = _load_config_yaml(resolved_config)
        model = cli_model if cli_model is not None else cfg["model"]
        base_url = cli_base_url if cli_base_url is not None else cfg["base_url"]
        api_key = cli_api_key if cli_api_key is not None else cfg["api_key"]
    else:
        def env_credential(name: str, value: str) -> str:
            try:
                return clean_credential(name, value)
            except CredentialError as exc:
                print(f"[ERROR] {exc}")
                sys.exit(1)

        model = (
            cli_model
            if cli_model is not None
            else env_credential("JUDGE_MODEL_ID", os.environ.get("JUDGE_MODEL_ID", ""))
        )
        base_url = (
            cli_base_url
            if cli_base_url is not None
            else env_credential("JUDGE_BASE_URL", os.environ.get("JUDGE_BASE_URL", ""))
        )
        api_key = (
            cli_api_key
            if cli_api_key is not None
            else env_credential("JUDGE_API_KEY", os.environ.get("JUDGE_API_KEY", ""))
        )

    if not model:
        print("[ERROR] Judge model not specified.")
        sys.exit(1)
    if not api_key:
        print("[ERROR] API key not specified.")
        sys.exit(1)
    if not base_url:
        base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    print(f"Judge model: {model}")
    print(f"Base URL:    {_redact_url(base_url)}")
    print()

    try:
        ok = check_multimodal(model, base_url, api_key, timeout=timeout)
    except Exception as exc:
        detail = str(exc)
        if base_url:
            detail = detail.replace(base_url, _redact_url(base_url))
        print(f"  Error: {detail}")
        sys.exit(1)

    print()
    if ok:
        print("PASS: Judge model supports multimodal (vision) input.")
        sys.exit(0)
    else:
        print("FAIL: Judge model does NOT support multimodal input.")
        print("  Visual grading will return 0.0 for all screenshot-based tasks.")
        sys.exit(1)


if __name__ == "__main__":
    main()
