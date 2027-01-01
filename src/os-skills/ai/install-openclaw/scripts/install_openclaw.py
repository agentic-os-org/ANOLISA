#!/usr/bin/env python3
"""
Non-interactive OpenClaw installer/configuration helper for Alibaba Cloud Model Studio.

The script prepares Node.js/OpenClaw, writes ~/.openclaw/openclaw.json using
the OpenClaw Anthropic provider shape documented by Alibaba Cloud Model Studio,
and starts the local gateway service.
"""

import argparse
import errno
import http.client
import ipaddress
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple, Optional, Union


DEFAULT_CONFIG_PATH = Path("~/.openclaw/openclaw.json")

# OpenClaw reads its configuration and state directory overrides from these
# variables; the installer stamps both into every child command and clears
# inherited OPENCLAW_HOME so plugins, gateway, and probes share the same
# profile directory.
CONFIG_ENV_VAR = "OPENCLAW_CONFIG_PATH"
STATE_DIR_ENV_VAR = "OPENCLAW_STATE_DIR"
HOME_ENV_VAR = "OPENCLAW_HOME"

BILLING_ALIASES = {
    "payg": "payg",
    "standard": "payg",
    "dashscope": "payg",
    "postpaid": "payg",
    "pay-as-you-go": "payg",
    "coding": "coding",
    "coding-plan": "coding",
    "token": "token",
    "token-plan": "token",
}

REGION_ALIASES = {
    "china": "china",
    "cn": "china",
    "beijing": "china",
    "global": "singapore",
    "intl": "singapore",
    "international": "singapore",
    "singapore": "singapore",
    "sg": "singapore",
}

BILLING_PLANS = {
    "payg": {
        "name": "Pay-as-you-go",
        "provider_id": "bailian",
        "default_model": "qwen3.6-plus",
        "api_key_url": "https://help.aliyun.com/zh/model-studio/get-api-key",
        "model_catalog_url": "https://bailian.console.aliyun.com/?tab=model#/model-market",
        "base_urls": {
            "china": "https://dashscope.aliyuncs.com/apps/anthropic",
            "singapore": "https://dashscope-intl.aliyuncs.com/apps/anthropic",
        },
        "models": [
            "qwen3.6-plus",
            "MiniMax-M2.5",
            "glm-5",
            "deepseek-v3.2",
        ],
        "key_env": ["BAILIAN_API_KEY", "DASHSCOPE_API_KEY", "QWEN_API_KEY"],
    },
    "coding": {
        "name": "Coding Plan",
        "provider_id": "bailian-coding-plan",
        "default_model": "qwen3.6-plus",
        "api_key_url": "https://bailian.console.aliyun.com/cn-beijing/?tab=model#/efm/coding_plan",
        "model_catalog_url": "https://help.aliyun.com/zh/model-studio/coding-plan",
        "base_urls": {
            "china": "https://coding.dashscope.aliyuncs.com/apps/anthropic",
        },
        "models": [
            "qwen3.6-plus",
            "qwen3.5-plus",
            "qwen3-max-2026-01-23",
            "qwen3-coder-next",
            "qwen3-coder-plus",
            "MiniMax-M2.5",
            "glm-5",
            "glm-4.7",
            "kimi-k2.5",
        ],
        "key_env": ["CODING_PLAN_API_KEY", "QWEN_API_KEY", "BAILIAN_API_KEY"],
    },
    "token": {
        "name": "Token Plan",
        "provider_id": "bailian-token-plan",
        "default_model": "qwen3.6-plus",
        "api_key_url": "https://bailian.console.aliyun.com/?tab=plan#/efm/subscription/overview",
        "model_catalog_url": "https://help.aliyun.com/zh/model-studio/token-plan-overview",
        "base_urls": {
            "china": "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic",
        },
        "models": [
            "qwen3.7-max",
            "qwen3.6-plus",
            "qwen3.6-flash",
            "deepseek-v4-pro",
            "deepseek-v4-flash",
            "deepseek-v3.2",
            "kimi-k2.6",
            "kimi-k2.5",
            "glm-5.1",
            "glm-5",
            "MiniMax-M2.5",
        ],
        "key_env": ["BAILIAN_TOKEN_PLAN_API_KEY", "TOKEN_PLAN_API_KEY", "BAILIAN_API_KEY"],
    },
}

MODEL_DEFAULTS = {
    "qwen3.7-max": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "qwen3.6-plus": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "qwen3.6-flash": {"contextWindow": 1_000_000, "maxTokens": 32_768},
    "qwen3.5-plus": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "qwen3-max-2026-01-23": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "qwen3-coder-next": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "qwen3-coder-plus": {"contextWindow": 1_000_000, "maxTokens": 65_536},
    "deepseek-v4-pro": {"contextWindow": 163_840, "maxTokens": 32_768},
    "deepseek-v4-flash": {"contextWindow": 163_840, "maxTokens": 16_384},
    "deepseek-v3.2": {"contextWindow": 163_840, "maxTokens": 16_384},
    "kimi-k2.6": {"contextWindow": 262_144, "maxTokens": 32_768},
    "kimi-k2.5": {"contextWindow": 262_144, "maxTokens": 16_384},
    "glm-5.1": {"contextWindow": 202_752, "maxTokens": 16_384},
    "glm-5": {"contextWindow": 202_752, "maxTokens": 16_384},
    "glm-4.7": {"contextWindow": 128_000, "maxTokens": 16_384},
    "MiniMax-M2.5": {"contextWindow": 204_800, "maxTokens": 131_072},
}

VISION_MODELS = {
    "qwen3.6-plus",
    "qwen3.6-flash",
    "qwen3.5-plus",
    "qwen3-coder-plus",
    "kimi-k2.6",
    "kimi-k2.5",
}

OPENAI_THINKING_FORMAT_MODELS = {
    "qwen3.7-max",
    "qwen3.6-plus",
    "qwen3.6-flash",
    "qwen3.5-plus",
    "qwen3-max-2026-01-23",
    "qwen3-coder-next",
    "qwen3-coder-plus",
    "deepseek-v3.2",
    "kimi-k2.6",
    "kimi-k2.5",
    "glm-5.1",
    "glm-5",
    "glm-4.7",
}

DINGTALK_PLUGIN_PACKAGE = "@soimy/dingtalk"
DINGTALK_CHANNEL_ID = "dingtalk"

EXISTING_CONFIG_SOURCE = "the existing OpenClaw config"
GENERATED_CONFIG_SOURCE = "the generated OpenClaw config"

PREFLIGHT_REPLY_LIMIT = 64 * 1024


def deep_merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def ordered_unique(items):
    result = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def extra_skill_dirs(config: dict) -> list:
    skills = config.get("skills")
    load = skills.get("load") if isinstance(skills, dict) else None
    directories = load.get("extraDirs") if isinstance(load, dict) else None
    if isinstance(directories, list) and all(
        isinstance(directory, str) for directory in directories
    ):
        return directories
    return []


def validate_existing_extra_dirs(config: dict, source: str) -> None:
    """Refuse an existing ``extraDirs`` that new directories cannot join.

    ``extra_skill_dirs`` reads a malformed value as no directories, so a merge
    would drop the valid paths next to the bad entry. A null value holds no
    paths. Refuse to replace a non-object parent while appending paths.
    """
    section = config
    for key, field in (("skills", "skills"), ("load", "skills.load")):
        section = section.get(key)
        if section is None:
            return
        if not isinstance(section, dict):
            raise SystemExit(
                f'Invalid OpenClaw config in {source}: "{field}" must be a JSON '
                f"object, found {describe_json_shape(section)}. "
                "Fix the value, then rerun the installer."
            )
    directories = section.get("extraDirs")
    if directories is None:
        return
    if not isinstance(directories, list):
        problem = (
            '"skills.load.extraDirs" must be a JSON array of paths, found '
            f"{describe_json_shape(directories)}"
        )
    else:
        for index, directory in enumerate(directories):
            if not isinstance(directory, str):
                problem = (
                    f'"skills.load.extraDirs[{index}]" must be a path string, '
                    f"found {describe_json_shape(directory)}"
                )
                break
        else:
            return
    raise SystemExit(
        f"Invalid OpenClaw config in {source}: {problem}. Fix the value, "
        "keeping the paths you need, then rerun the installer."
    )


def find_dropped_provider_model_refs(existing, config, merged):
    """Return agent model refs whose provider definition this run dropped.

    A ref is reported only when its provider is configured in this run, the
    model was listed under that provider in the existing config, it is no
    longer listed in the merged config, and the ref is still present in
    the default catalog or a model selection. Ignore malformed values.
    """

    def providers(value):
        if not isinstance(value, dict):
            return {}
        models = value.get("models")
        if not isinstance(models, dict):
            return {}
        result = models.get("providers")
        return result if isinstance(result, dict) else {}

    def model_ids(provider_config):
        if not isinstance(provider_config, dict):
            return set()
        models = provider_config.get("models")
        if not isinstance(models, list):
            return set()
        result = set()
        for entry in models:
            model_id = entry.get("id") if isinstance(entry, dict) else entry
            if isinstance(model_id, str) and model_id:
                result.add(model_id)
        return result

    agent_models = set()

    def add_selection(selection: object) -> None:
        if isinstance(selection, str):
            agent_models.add(selection)
        elif isinstance(selection, dict):
            primary = selection.get("primary")
            if isinstance(primary, str):
                agent_models.add(primary)
            fallbacks = selection.get("fallbacks")
            if isinstance(fallbacks, list):
                agent_models.update(ref for ref in fallbacks if isinstance(ref, str))

    def add_agent_models(agent: dict) -> None:
        add_selection(agent.get("model"))
        add_selection(agent.get("utilityModel"))
        decision = agent.get("decisionModel")
        if isinstance(decision, str):
            agent_models.add(decision)
        subagents = agent.get("subagents")
        if isinstance(subagents, dict):
            add_selection(subagents.get("model"))
        heartbeat = agent.get("heartbeat")
        if isinstance(heartbeat, dict):
            heartbeat_model = heartbeat.get("model")
            if isinstance(heartbeat_model, str):
                agent_models.add(heartbeat_model)

    if isinstance(merged, dict):
        agents = merged.get("agents")
        defaults = agents.get("defaults") if isinstance(agents, dict) else None
        models = defaults.get("models") if isinstance(defaults, dict) else None
        if isinstance(models, dict):
            agent_models.update(models)
        if isinstance(defaults, dict):
            add_agent_models(defaults)
            add_selection(defaults.get("imageModel"))
            add_selection(defaults.get("pdfModel"))
            media = defaults.get("mediaModels")
            if isinstance(media, dict):
                for kind in ("image", "music", "video"):
                    add_selection(media.get(kind))
        entries = agents.get("entries") if isinstance(agents, dict) else None
        if isinstance(entries, dict):
            for agent in entries.values():
                if isinstance(agent, dict):
                    add_agent_models(agent)
        agent_list = agents.get("list") if isinstance(agents, dict) else None
        if isinstance(agent_list, list):
            for agent in agent_list:
                if isinstance(agent, dict):
                    add_agent_models(agent)

    existing_providers = providers(existing)
    merged_providers = providers(merged)
    dropped = []
    for provider in providers(config):
        if not isinstance(provider, str) or provider not in existing_providers:
            continue
        merged_ids = model_ids(merged_providers.get(provider))
        for model_id in model_ids(existing_providers[provider]) - merged_ids:
            ref = f"{provider}/{model_id}"
            if ref in agent_models:
                dropped.append(ref)
    return sorted(dropped)


def describe_json_shape(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, (int, float)):
        return "a number"
    return f"a {type(value).__name__}"


def validate_plugin_allow(config, source):
    """Return ``plugins.allow`` of a config, rejecting malformed shapes.

    Returns None when the config carries no plugin allowlist. A non-object
    ``plugins`` value and any ``plugins.allow`` value that is not a list of
    plugin name strings raise a configuration error instead of being
    dereferenced or unpacked character by character.
    """
    if not isinstance(config, dict) or "plugins" not in config:
        return None

    plugins = config["plugins"]
    if not isinstance(plugins, dict):
        raise SystemExit(
            f'Invalid OpenClaw config in {source}: "plugins" must be a JSON '
            f"object, found {describe_json_shape(plugins)}. Fix or remove the "
            "value, then rerun the installer."
        )
    if "allow" not in plugins:
        return None

    allow = plugins["allow"]
    if not isinstance(allow, list):
        raise SystemExit(
            f'Invalid OpenClaw config in {source}: "plugins.allow" must be a '
            f"JSON array of plugin names, found {describe_json_shape(allow)}. "
            "Fix or remove the value, then rerun the installer."
        )
    for entry in allow:
        if not isinstance(entry, str):
            raise SystemExit(
                f'Invalid OpenClaw config in {source}: every "plugins.allow" '
                "entry must be a plugin name string, found "
                f"{describe_json_shape(entry)}. Fix or remove the value, then "
                "rerun the installer."
            )
    return allow


def merge_plugin_allow(existing, merged):
    existing_allow = validate_plugin_allow(existing, EXISTING_CONFIG_SOURCE)
    merged_allow = validate_plugin_allow(merged, GENERATED_CONFIG_SOURCE)
    if merged_allow is None:
        return merged

    merged.setdefault("plugins", {})["allow"] = ordered_unique(
        [*(existing_allow or []), *merged_allow]
    )
    return merged


def normalize_billing(value):
    key = (value or "payg").strip().lower()
    if key not in BILLING_ALIASES:
        raise SystemExit(
            f"Unsupported billing plan: {value}. Choose payg, coding, or token."
        )
    return BILLING_ALIASES[key]


def normalize_region(value):
    key = (value or "china").strip().lower()
    if key not in REGION_ALIASES:
        raise SystemExit(
            f"Unsupported region: {value}. Choose china or singapore/global."
        )
    return REGION_ALIASES[key]


def strip_provider_prefix(model_id):
    value = model_id.strip()
    return value.split("/", 1)[1].strip() if "/" in value else value


def _is_control_char(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F or 0xDC80 <= code <= 0xDCFF


def _has_ascii_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _has_path_control_chars(value: str) -> bool:
    if _has_ascii_control_chars(value):
        return True
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in value):
        return False
    try:
        raw = value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return True
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return any(0x80 <= byte <= 0x9F for byte in raw)
    return _has_ascii_control_chars(decoded)


def _has_c1_control_chars(value: str) -> bool:
    return any(
        0x80 <= ord(ch) <= 0x9F or 0xDC80 <= ord(ch) <= 0xDC9F for ch in value
    )


def _has_forbidden_id_chars(value: str) -> bool:
    return any(ch.isspace() or _is_control_char(ch) for ch in value)


def validate_provider_id(value, flag="--provider-id"):
    if not isinstance(value, str):
        raise SystemExit(f"Invalid value for {flag}: expected a non-empty string, got {value!r}.")
    if _has_c1_control_chars(value):
        raise SystemExit(
            f"Invalid value for {flag}: provider ID {value!r} must not contain "
            "whitespace or control characters."
        )
    normalized = value.strip()
    if not normalized:
        raise SystemExit(
            f"Invalid value for {flag}: provider ID must not be empty or whitespace-only. "
            f"Pass a plain identifier such as 'bailian' or omit {flag} for the plan default."
        )
    if "/" in normalized:
        raise SystemExit(
            f"Invalid value for {flag}: provider ID {normalized!r} must not contain '/'. "
            "Pass the provider name only without a model suffix."
        )
    if _has_forbidden_id_chars(normalized):
        raise SystemExit(
            f"Invalid value for {flag}: provider ID {normalized!r} must not contain "
            "whitespace or control characters."
        )
    return normalized


def validate_model_id(value, flag):
    if not isinstance(value, str):
        raise SystemExit(f"Invalid value for {flag}: expected a non-empty string, got {value!r}.")
    if _has_c1_control_chars(value):
        raise SystemExit(
            f"Invalid value for {flag}: model ID {value!r} must not contain "
            "whitespace or control characters."
        )
    stripped = value.strip()
    if "/" in stripped:
        prefix, remainder = stripped.split("/", 1)
        prefix = prefix.strip()
        normalized = remainder.strip()
        if not normalized:
            raise SystemExit(
                f"Invalid value for {flag}: model ID segment is empty after stripping "
                f"the provider prefix from {value!r}. Pass '<model>' or '<provider>/<model>'."
            )
        if not prefix:
            raise SystemExit(
                f"Invalid value for {flag}: provider prefix before '/' must not be empty "
                f"in {value!r}. Pass '<model>' or '<provider>/<model>'."
            )
        if _has_forbidden_id_chars(prefix):
            raise SystemExit(
                f"Invalid value for {flag}: provider prefix {prefix!r} must not contain "
                "whitespace or control characters."
            )
    else:
        normalized = stripped
        if not normalized:
            raise SystemExit(
                f"Invalid value for {flag}: model ID must not be empty or whitespace-only "
                f"(got {value!r}). Pass '<model>' or '<provider>/<model>'."
            )
    if _has_forbidden_id_chars(normalized):
        raise SystemExit(
            f"Invalid value for {flag}: model ID {normalized!r} must not contain "
            "whitespace or control characters."
        )
    return normalized


def _clean_api_key(raw, source=None):
    if not raw:
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or _is_control_char(ch) for ch in cleaned):
        origin = f" from {source}" if source else ""
        raise SystemExit(
            f"Invalid API key{origin}: key must not contain internal whitespace or "
            "control characters. Recopy the key without embedded spaces, newlines, "
            "or control characters, then rerun the installer."
        )
    return cleaned


def resolve_api_key(args, plan):
    if args.api_key_env:
        value = _clean_api_key(
            os.environ.get(args.api_key_env, ""),
            source=f"environment variable {args.api_key_env}",
        )
        if not value:
            raise SystemExit(
                f"Environment variable {args.api_key_env} is empty or missing. "
                f"Get the {plan['name']} API key from: {plan['api_key_url']}"
            )
        return value

    candidates = [
        ("--api-key", args.api_key),
        ("--qwen-api-key", args.qwen_api_key),
        ("--bailian-api-key", args.bailian_api_key),
        ("--dashscope-api-key", args.dashscope_api_key),
        ("--modelstudio-api-key", args.modelstudio_api_key),
    ]
    for name in (
        *plan["key_env"],
        "ALIYUN_API_KEY", "BAILIAN_API_KEY", "DASHSCOPE_API_KEY",
        "QWEN_API_KEY", "MODELSTUDIO_API_KEY",
    ):
        candidates.append((f"environment variable {name}", os.environ.get(name, "")))
    for source, candidate in candidates:
        cleaned = _clean_api_key(candidate, source=source)
        if cleaned:
            return cleaned
    env_hint = ", ".join(plan["key_env"])
    raise SystemExit(
        "API key is required. "
        f"Pass --api-key or set one of: {env_hint}. "
        f"Get the {plan['name']} API key from: {plan['api_key_url']}"
    )


_FORBIDDEN_HOST_CHAR = re.compile(r"[\x00-\x20\x7f#%/:<>?@\[\\\]^|]")
_ANSI_SGR_SEQUENCE = re.compile(r"\x1b\[[0-9;:]*m")


def _is_invalid_ipv4_host(host):
    """Tell whether Node's URL parser would reject a decoded host as a bad IPv4 address.

    A host whose last label is a number is always read as IPv4 there. Short,
    octal and hexadecimal forms such as 127.1 are valid. Non-ASCII hosts are
    IDNA-mapped first, as the URL parser does.
    """
    if not host.isascii():
        # Node's URL parser IDNA-maps the host before IPv4 parsing, dropping
        # unconditionally ignored format chars and folding compatibility digits.
        host = _strip_idna_ignored(host)
        host = unicodedata.normalize("NFKC", host).lower()
        host = host.replace("\u3002", ".")
    labels = host.lower().split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    if not re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        return False
    if len(labels) > 4:
        return True
    numbers = []
    for label in labels:
        # Leading zeros mean octal. Ten decimal digits already exceed any address.
        match = re.fullmatch(r"0x([0-9a-f]*)|0([0-7]*)|([1-9][0-9]{0,9})", label)
        if not match:
            return True
        hexadecimal, octal, decimal = match.groups()
        if decimal:
            numbers.append(int(decimal))
        elif octal is not None:
            numbers.append(int(octal or "0", 8))
        else:
            numbers.append(int(hexadecimal or "0", 16))
    # The last number fills every byte that the earlier ones leave open.
    return (
        any(number > 255 for number in numbers[:-1])
        or numbers[-1] >= 256 ** (5 - len(numbers))
    )


_IDNA_STRIPPED_FORMAT_CHARS = frozenset(
    "\u00ad\u200b\u2060\u2064\ufeff\U0001bca0\U0001bca1\U0001bca2\U0001bca3"
)
_IDNA_IGNORED_FORMAT_CHARS = _IDNA_STRIPPED_FORMAT_CHARS | frozenset("\u200c\u200d")
_IDNA_DISALLOWED_CATEGORIES = frozenset(("Cc", "Cf", "Co", "Cs", "Zl", "Zp", "Zs"))
_IDNA_MAPPED_DOT_CHARS = frozenset("\u2024\u2025\u2026\ufe12\ufe19\ufe30\ufe52")


def _strip_idna_ignored(host):
    """Remove format characters that UTS #46 IDNA mapping unconditionally ignores."""
    return "".join(char for char in host if char not in _IDNA_STRIPPED_FORMAT_CHARS)


def _valid_punycode_label(label):
    """Return True when an ``xn--`` label decodes to a canonical UTS #46 U-label."""
    body = label[4:]
    if not body or not body.isascii():
        return False
    try:
        decoded = body.encode("ascii").decode("punycode")
    except (UnicodeError, ValueError):
        return False
    if not decoded or decoded.isascii():
        return False
    if decoded != decoded.lower():
        return False
    if unicodedata.normalize("NFKC", decoded) != decoded:
        return False
    if (
        "." in decoded
        or "\u3002" in decoded
        or _FORBIDDEN_HOST_CHAR.search(decoded)
        or any(char.isspace() for char in decoded)
        or any(char in _IDNA_STRIPPED_FORMAT_CHARS for char in decoded)
        or _has_idna_disallowed_host_char(decoded)
    ):
        return False
    try:
        reencoded = decoded.encode("punycode").decode("ascii")
    except (UnicodeError, ValueError):
        return False
    return reencoded == body


def _has_idna_disallowed_host_char(host):
    """Reject host characters that WHATWG IDNA processing refuses to map.

    The ignored format characters are dropped by IDNA mapping, and ZWNJ/ZWJ
    are context-dependent (UTS46 CheckContextJ), so both are left to the
    runtime. Other format controls, C1 controls, private-use and separator
    characters, and the compatibility dot characters UTS46 maps to "." are
    rejected; Node's URL parser rejects these classes as well.
    """
    for char in host:
        if char in _IDNA_IGNORED_FORMAT_CHARS:
            continue
        if char in _IDNA_MAPPED_DOT_CHARS:
            return True
        if unicodedata.category(char) in _IDNA_DISALLOWED_CATEGORIES:
            return True
    return False


def validate_base_url(value, flag="--base-url"):
    if not isinstance(value, str):
        raise SystemExit(f"Invalid value for {flag}: expected a non-empty http:// or https:// URL, got {value!r}.")
    normalized = value.strip()
    if not normalized:
        raise SystemExit(
            f"Invalid value for {flag}: base URL must not be empty or whitespace-only. "
            f"Pass an http:// or https:// endpoint URL or omit {flag} for the plan default."
        )
    if any(ch.isspace() or _is_control_char(ch) for ch in normalized):
        raise SystemExit(
            f"Invalid value for {flag}: base URL must not contain internal whitespace or control characters. "
            "Pass a clean http:// or https:// endpoint URL."
        )
    display_url = _redact_url_userinfo(normalized)
    try:
        parsed = urllib.parse.urlsplit(normalized)
    except ValueError as exc:
        raise SystemExit(
            f"Invalid value for {flag}: could not parse URL {display_url!r} ({_redact_url_userinfo(str(exc))}). "
            "Pass a valid http:// or https:// endpoint URL."
        ) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise SystemExit(
            f"Invalid value for {flag}: base URL {display_url!r} must use http:// or https:// with a non-empty host."
        )
    if "\\" in parsed.netloc:
        raise SystemExit(
            f"Invalid value for {flag}: could not parse URL {display_url!r} (backslash in URL authority). "
            "Pass a valid http:// or https:// endpoint URL."
        )
    userinfo, _, hostport = parsed.netloc.rpartition("@")
    if "[" in userinfo or "]" in userinfo:
        raise SystemExit(
            f"Invalid value for {flag}: could not parse URL {display_url!r} (invalid brackets in userinfo). "
            "Pass a valid http:// or https:// endpoint URL."
        )
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (unmatched '[' in host). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        bracket_host, rest = hostport[1:end], hostport[end + 1:]
        if not bracket_host or "[" in bracket_host or "[" in rest or "]" in rest or (rest and not rest.startswith(":")):
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (malformed bracketed host). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        if "%" in bracket_host:
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (IPv6 zone identifier is not allowed). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        try:
            ipaddress.IPv6Address(bracket_host)
        except ValueError as exc:
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (invalid IPv6 host: {exc}). "
                "Pass a valid http:// or https:// endpoint URL."
            ) from exc
    elif "[" in hostport or "]" in hostport:
        raise SystemExit(
            f"Invalid value for {flag}: could not parse URL {display_url!r} (unexpected bracket in host). "
            "Pass a valid http:// or https:// endpoint URL."
        )
    try:
        hostname = parsed.hostname
    except ValueError as exc:
        raise SystemExit(
            f"Invalid value for {flag}: could not parse URL {display_url!r} ({_redact_url_userinfo(str(exc))}). "
            "Pass a valid http:// or https:// endpoint URL."
        ) from exc
    if not hostname:
        raise SystemExit(
            f"Invalid value for {flag}: base URL {display_url!r} must use http:// or https:// with a non-empty host."
        )
    if not hostport.startswith("["):
        try:
            decoded_host = urllib.parse.unquote(hostname, errors="strict")
        except UnicodeDecodeError as exc:
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (invalid percent-encoding in host). "
                "Pass a valid http:// or https:// endpoint URL."
            ) from exc
        if _has_idna_disallowed_host_char(decoded_host):
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (forbidden or disallowed character in host). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        stripped_host = _strip_idna_ignored(decoded_host)
        if not stripped_host:
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (host is empty after IDNA normalization). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        # WHATWG URL parsers IDNA-map the host before the forbidden host code
        # point check, so fullwidth forms such as U+FF3B "[" become forbidden
        # ASCII characters. NFKC folds those fullwidth variants the same way.
        mapped_host = unicodedata.normalize("NFKC", stripped_host)
        if (
            not mapped_host
            or _FORBIDDEN_HOST_CHAR.search(mapped_host)
            or any(char.isspace() for char in mapped_host)
        ):
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} (forbidden or disallowed character in host). "
                "Pass a valid http:// or https:// endpoint URL."
            )
        folded_host = mapped_host.lower().replace("\u3002", ".")
        for label in folded_host.split("."):
            if label.startswith("xn--") and not _valid_punycode_label(label):
                raise SystemExit(
                    f"Invalid value for {flag}: could not parse URL {display_url!r} (invalid Punycode label in host). "
                    "Pass a valid http:// or https:// endpoint URL."
                )
        if _is_invalid_ipv4_host(decoded_host):
            raise SystemExit(
                f"Invalid value for {flag}: could not parse URL {display_url!r} "
                "(invalid IPv4 address in host; check each number, and put a colon before the port). "
                "Pass a valid http:// or https:// endpoint URL."
            )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise SystemExit(
            f"Invalid value for {flag}: base URL {display_url!r} has an invalid port ({exc}). "
            "Pass a valid http:// or https:// endpoint URL."
        ) from exc
    return normalized


def resolve_base_url(args, plan, region):
    if args.base_url:
        return validate_base_url(args.base_url)
    base_urls = plan["base_urls"]
    if region not in base_urls:
        supported = ", ".join(sorted(base_urls))
        raise SystemExit(
            f"{plan['name']} does not define region {region}. "
            f"Supported regions: {supported}. Use --base-url to override if needed."
        )
    return base_urls[region]


def harden_output_streams():
    """Keep diagnostics printable when the caller's stdout/stderr is not UTF-8.

    A non-UTF-8 stdout (PYTHONIOENCODING=ascii, or LC_ALL=C without
    PYTHONUTF8 on older hosts) turned any non-ASCII path in the progress
    output into an uncaught UnicodeEncodeError -- after the config had
    already been merged and written. The sibling guide scripts degrade the
    same way with backslashreplace.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            continue


def validate_provider_api(value, flag="--provider-api"):
    """Reject empty, whitespace-only, or whitespace/control-character provider API values.

    A typo such as "anthropic" silently disabled the model pre-flight check
    while the empty value was written to models.providers.<id>.api. An
    embedded space such as "anthropic messages" was written verbatim and
    skipped the same pre-flight check.
    """
    if not isinstance(value, str):
        raise SystemExit(f"Invalid value for {flag}: expected a non-empty string, got {value!r}.")
    normalized = value.strip()
    if not normalized:
        raise SystemExit(
            f"Invalid value for {flag}: provider API must not be empty or whitespace-only. "
            f"Pass 'anthropic-messages' (default) or 'openai-completions'."
        )
    if _has_forbidden_id_chars(normalized):
        raise SystemExit(
            f"Invalid value for {flag}: provider API {normalized!r} must not contain "
            "whitespace or control characters."
        )
    return normalized


def validate_api_key_for_billing(billing, api_key, plan):
    api_key = api_key.strip()
    if billing == "coding" and api_key.startswith("sk-") and not api_key.startswith("sk-sp-"):
        raise SystemExit(
            "The provided API key does not look like a Coding Plan dedicated key. "
            "Use --billing payg for a normal Alibaba Cloud Model Studio/DashScope key, "
            f"or get the Coding Plan key from: {plan['api_key_url']}"
        )


def validate_positive_int(value, flag):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SystemExit(
            f"Invalid value for {flag}: expected a positive integer greater than 0, got {value!r}."
        )
    return value


def build_model(model_id, args, *, strip_prefix=True):
    if strip_prefix:
        model_id = strip_provider_prefix(model_id)
    defaults = MODEL_DEFAULTS.get(model_id)
    if defaults is None:
        context_window = validate_positive_int(args.context_window, "--context-window")
        max_tokens = validate_positive_int(args.max_tokens, "--max-tokens")
        if max_tokens > context_window:
            raise SystemExit(
                f"Invalid token limits for custom model {model_id!r}: "
                f"--max-tokens ({max_tokens}) must not exceed --context-window ({context_window}). "
                "Pass a smaller --max-tokens or a larger --context-window."
            )
        defaults = {
            "contextWindow": context_window,
            "maxTokens": max_tokens,
        }
    model = {
        "id": model_id,
        "name": model_id,
        "reasoning": args.reasoning,
        "input": ["text", "image"] if model_id in VISION_MODELS else ["text"],
        "contextWindow": defaults["contextWindow"],
        "maxTokens": defaults["maxTokens"],
        "cost": {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
        },
    }
    if model_id in OPENAI_THINKING_FORMAT_MODELS:
        model["compat"] = {"thinkingFormat": "openai"}
    return model


def validate_dingtalk_policy(value, flag):
    """Reject empty, whitespace-only, or whitespace/control-character DingTalk values.

    These land verbatim in channels.dingtalk; an empty policy or a control
    character in the message type is not something OpenClaw can interpret,
    and an empty dm/group policy silently disables the channel's routing. An
    embedded space such as "open allowlist" is not a policy OpenClaw knows.
    """
    if not isinstance(value, str):
        raise SystemExit(f"Invalid value for {flag}: expected a non-empty string, got {value!r}.")
    normalized = value.strip()
    if not normalized:
        raise SystemExit(
            f"Invalid value for {flag}: must not be empty or whitespace-only. "
            "Pass a plain value such as 'open' (dm/group policy) or 'markdown' (message type)."
        )
    if _has_forbidden_id_chars(normalized):
        raise SystemExit(
            f"Invalid value for {flag}: {normalized!r} must not contain whitespace or "
            "control characters."
        )
    return normalized


def clean_dingtalk_credential(value, flag):
    """Trim a DingTalk credential; reject whitespace-only or whitespace/control input.

    The value is never echoed, since it may be the client secret.
    """
    normalized = value.strip()
    if not normalized:
        raise SystemExit(f"Invalid value for {flag}: must not be empty or whitespace-only.")
    if _has_forbidden_id_chars(normalized):
        raise SystemExit(
            f"Invalid value for {flag}: must not contain whitespace or control characters."
        )
    return normalized


def build_dingtalk_channel(args):
    client_id = clean_dingtalk_credential(args.dingtalk_client_id, "--dingtalk-client-id")
    robot_code = args.dingtalk_robot_code.strip()
    return {
        "enabled": True,
        "clientId": client_id,
        "clientSecret": clean_dingtalk_credential(args.dingtalk_client_secret, "--dingtalk-client-secret"),
        "robotCode": clean_dingtalk_credential(robot_code, "--dingtalk-robot-code") if robot_code else client_id,
        "dmPolicy": validate_dingtalk_policy(args.dingtalk_dm_policy, "--dingtalk-dm-policy"),
        "groupPolicy": validate_dingtalk_policy(args.dingtalk_group_policy, "--dingtalk-group-policy"),
        "messageType": validate_dingtalk_policy(args.dingtalk_message_type, "--dingtalk-message-type"),
    }


def build_config(args):
    billing = normalize_billing(args.billing)
    provider_api = validate_provider_api(args.provider_api)
    region = normalize_region(args.region)
    plan = BILLING_PLANS[billing]
    provider_id = validate_provider_id(plan["provider_id"] if args.provider_id is None or args.provider_id == "" else args.provider_id)
    model_id = validate_model_id(plan["default_model"] if args.model_id is None or args.model_id == "" else args.model_id, "--model-id")
    extra_models = [validate_model_id(m, "--extra-model") for m in args.extra_model]
    validate_positive_int(args.context_window, "--context-window")
    validate_positive_int(args.max_tokens, "--max-tokens")
    validate_positive_int(args.max_concurrent, "--max-concurrent")
    validate_positive_int(args.subagent_max_concurrent, "--subagent-max-concurrent")
    base_url = resolve_base_url(args, plan, region)
    api_key = resolve_api_key(args, plan)
    validate_api_key_for_billing(billing, api_key, plan)
    model_refs = ordered_unique([model_id, *extra_models, *plan["models"]])

    primary_ref = f"{provider_id}/{model_id}"
    config = {
        "models": {
            "mode": "merge",
            "providers": {
                provider_id: {
                    "baseUrl": base_url,
                    "apiKey": api_key,
                    "api": provider_api,
                    "models": [build_model(model, args, strip_prefix=False) for model in model_refs],
                },
            },
        },
        "agents": {
            "defaults": {
                "model": {
                    "primary": primary_ref,
                },
                "models": {f"{provider_id}/{model}": {} for model in model_refs},
                "maxConcurrent": args.max_concurrent,
                "subagents": {
                    "maxConcurrent": args.subagent_max_concurrent,
                },
            }
        },
        "commands": {
            "native": "auto",
            "nativeSkills": "auto",
            "restart": True,
        },
        "session": {
            "dmScope": "per-channel-peer",
        },
        "gateway": {
            "mode": "local",
            "bind": "loopback",
        },
    }

    if args.gateway_auth_mode != "keep":
        config["gateway"]["auth"] = {"mode": args.gateway_auth_mode}

    extra_dirs = ordered_unique(args.skills_extra_dir)
    if extra_dirs:
        config["skills"] = {
            "load": {
                "extraDirs": extra_dirs,
            }
        }

    if args.dingtalk_client_id or args.dingtalk_client_secret:
        if not args.dingtalk_client_id or not args.dingtalk_client_secret:
            raise SystemExit(
                "Both --dingtalk-client-id and --dingtalk-client-secret are required when configuring DingTalk."
            )
        config["plugins"] = {
            "enabled": True,
            "allow": [DINGTALK_CHANNEL_ID],
            "entries": {
                DINGTALK_CHANNEL_ID: {
                    "enabled": True,
                }
            },
        }
        config["channels"] = {
            DINGTALK_CHANNEL_ID: build_dingtalk_channel(args),
        }

    return config, {
        "billing": billing,
        "region": region,
        "provider_id": provider_id,
        "base_url": base_url,
        "api": provider_api,
        "primary_model": primary_ref,
        "model_id": model_id,
        "api_key": api_key,
        "api_key_url": plan["api_key_url"],
        "model_catalog_url": plan["model_catalog_url"],
    }


def anthropic_messages_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"endpoint URL must use http:// or https:// with a host: {_redact_url_userinfo(base_url)}"
        )
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path += "/messages"
    elif not path.endswith("/v1/messages"):
        path += "/v1/messages"
    return parsed._replace(path=path, fragment="").geturl()


def extract_error_message(body):
    if not body:
        return ""
    fallback = body.strip()[:500]
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return fallback
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            for key in ("message", "msg", "description"):
                value = error.get(key)
                if value:
                    try:
                        return str(value)
                    except (ValueError, RecursionError):
                        return fallback
        if isinstance(error, str) and error:
            return error[:500]
        for key in ("message", "msg", "description", "request_id"):
            value = parsed.get(key)
            if value:
                try:
                    return str(value)
                except (ValueError, RecursionError):
                    return fallback
    try:
        return json.dumps(parsed, ensure_ascii=False)[:500]
    except (TypeError, ValueError, RecursionError):
        return fallback


def _read_preflight_reply(response, limit=PREFLIGHT_REPLY_LIMIT):
    """Read a bounded model reply and report whether the bound was exceeded.

    A pre-flight response is diagnostic input, so it must not be allowed to
    allocate without a limit. Reading one extra byte distinguishes a complete
    JSON document at the limit from a document that was truncated locally.
    """
    raw = response.read(limit + 1)
    if raw is None:
        raw = b""
    if isinstance(raw, str):
        return raw[:limit], len(raw) > limit
    if not isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw)
    truncated = len(raw) > limit
    return bytes(raw[:limit]).decode("utf-8", errors="replace"), truncated


def _explicit_model_error(body, *, complete=True):
    """Return a bounded provider message for a complete explicit error body.

    Only a top-level ``type=error`` or ``error`` object/string is actionable.
    Ordinary message text, including text that mentions an unknown model, is
    deliberately left to the normal successful-response path.
    """
    if not complete or not body:
        return ""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    error = parsed.get("error")
    if parsed.get("type") != "error" and not isinstance(error, (dict, str)):
        return ""
    message = extract_error_message(body)
    return message[:500] if message else "endpoint returned an explicit model error"


def _preflight_failure_text(status, display_url, metadata, message, hint=None):
    """Build the common pre-flight failure text without exposing credentials."""
    detail = f"\n  provider message: {message}" if message else ""
    resolved_hint = hint or preflight_hint(status, metadata)
    return (
        "Model pre-flight check failed before writing OpenClaw config.\n"
        f"  HTTP {status} from {display_url}{detail}\n"
        f"  hint: {resolved_hint}\n"
        "Fix the values or rerun with --skip-preflight only if you want "
        "to defer validation to OpenClaw Gateway startup."
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so pre-flight never forwards x-api-key elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def preflight_hint(status, metadata):
    plan_name = BILLING_PLANS[metadata["billing"]]["name"]
    if 300 <= status < 400:
        return (
            f"The endpoint returned a redirect (HTTP {status}). "
            "Pre-flight refuses to follow redirects to avoid forwarding x-api-key; "
            "pass the final endpoint URL via --base-url."
        )
    if status in (401, 403):
        return (
            "Authentication failed. Check that the API key belongs to "
            f"{plan_name} and matches baseUrl {_redact_url_userinfo(metadata['base_url'])}. "
            f"Get the correct key from: {metadata['api_key_url']}"
        )
    if status == 404:
        return (
            "Endpoint or model was not found. Check --base-url and --model-id; "
            f"model catalog: {metadata['model_catalog_url']}"
        )
    if status == 400:
        return (
            "The endpoint rejected the request shape or model id. Check that "
            f"model {metadata['model_id']} is available for {plan_name}."
        )
    if status == 429:
        return (
            "The endpoint is reachable but returned rate limit or quota errors. "
            "Check quota, billing status, or retry later."
        )
    return "Check API key, baseUrl, model id, and network reachability."


def preflight_model_call(args, metadata):
    if args.skip_preflight:
        print("\n--- Skipping model pre-flight check (--skip-preflight) ---\n")
        return
    if metadata["api"] != "anthropic-messages":
        print(
            "\n--- Skipping model pre-flight check "
            f"(unsupported provider api: {metadata['api']}) ---\n"
        )
        return

    print("\n--- Model endpoint pre-flight check ---\n")
    url = metadata["base_url"]
    display_url = _redact_url_userinfo(url)
    payload = {
        "model": metadata["model_id"],
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }
    body = json.dumps(payload).encode("utf-8")
    try:
        url = anthropic_messages_url(url)
        display_url = _redact_url_userinfo(url)
        print(f"  endpoint={display_url}")
        print(f"  model={metadata['model_id']}")
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "install-openclaw-preflight/1.0",
                "anthropic-version": "2023-06-01",
                "x-api-key": metadata["api_key"],
            },
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=args.preflight_timeout) as response:
            reply_body, reply_truncated = _read_preflight_reply(response)
        model_error = _explicit_model_error(reply_body, complete=not reply_truncated)
        if model_error:
            hint = (
                "The endpoint returned an explicit model error with HTTP 200. "
                f"Check --model-id {metadata['model_id']} and the compatible "
                "anthropic-messages endpoint."
            )
            raise SystemExit(
                _preflight_failure_text(200, display_url, metadata, model_error, hint)
            )
    except urllib.error.HTTPError as exc:
        try:
            with exc:
                error_body, truncated = _read_preflight_reply(exc)
                # A sized read can return early without raising IncompleteRead.
                # HTTPResponse tracks unconsumed Content-Length in length.
                if isinstance(exc.fp, http.client.HTTPResponse) and exc.fp.length:
                    truncated = True
        except (OSError, http.client.HTTPException):
            message = ""
        else:
            message = "" if truncated else extract_error_message(error_body)[:500]
        raise SystemExit(
            _preflight_failure_text(exc.code, display_url, metadata, message)
        ) from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # urlopen reports failures before the status line as URLError (an
        # OSError). A connection that closes or sends a non-HTTP reply while
        # the response is read raises HTTPException, and a --base-url without
        # a scheme or with a non-numeric port is rejected with ValueError or
        # InvalidURL. None of them reached this message before.
        reason = _redact_url_userinfo(str(getattr(exc, "reason", exc)))
        raise SystemExit(
            "Model pre-flight check failed before writing OpenClaw config.\n"
            f"  endpoint: {display_url}\n"
            f"  error: {reason}\n"
            "Check --base-url, DNS/proxy/network access, or rerun with "
            "--skip-preflight to defer validation."
        ) from exc

    print("  [OK] API key, baseUrl, and model id accepted by endpoint")


def restrict_to_owner(path):
    """Best-effort owner-only mode for a credential file.

    Filesystems without POSIX modes must not fail the install, hence the
    swallowed OSError.
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _create_private_staging(parent: Path) -> "tuple[int, str]":
    """Reserve a private temporary file in the destination directory."""
    # mkstemp normalizes its directory. Resolve symlinks before collapsing
    # '..' so a relative traversal still stages beside the real destination.
    directory = os.fspath(parent)
    if os.pardir in parent.parts:
        directory = os.path.realpath(directory)
    # The destination may already use every byte of the filename limit.
    return tempfile.mkstemp(dir=directory, prefix=".", suffix=".tmp")


def _write_private_file(target_path, mode, writer, *, before_replace=None):
    """Atomically publish a private (0600-from-creation) file via mkstemp + replace.

    Everything this installer writes under the OpenClaw state directory can hold
    a cleartext API key or an operator token. Creating the staging inode via
    ``tempfile.mkstemp`` (``O_CREAT | O_EXCL | 0600``) avoids both a pre-chmod
    world-readable window and following/clobbering a predictable ``<name>.tmp``
    file or symlink, and ``os.replace`` atomically swaps the target (or replaces
    a symlinked backup path instead of writing secrets through it).
    """
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = None
    staging = None
    try:
        fd, staging = _create_private_staging(target.parent)
        open_kwargs = {"encoding": "utf-8"} if "b" not in mode else {}
        with os.fdopen(fd, mode, **open_kwargs) as fh:
            fd = None
            writer(fh)
        # Closing the staged file can still fail while flushing buffered data.
        if before_replace is not None:
            before_replace()
        os.replace(staging, target)
        staging = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging is not None:
            try:
                os.unlink(staging)
            except OSError:
                pass


def write_private_bytes(target_path, payload):
    """Atomically write ``payload`` bytes to ``target_path`` with mode 0600."""
    _write_private_file(target_path, "wb", lambda fh: fh.write(payload))


def write_private_json(target_path, data, *, before_replace=None, allow_nan=False):
    """Atomically serialize ``data`` as UTF-8 JSON to ``target_path`` with mode 0600."""

    def _dump(fh):
        json.dump(data, fh, indent=2, ensure_ascii=False, allow_nan=allow_nan)
        fh.write("\n")

    _write_private_file(target_path, "w", _dump, before_replace=before_replace)


def _try_config_lock(config_path: Path) -> int:
    # The config may not exist yet, and every replacement changes its inode.
    # Use a reservation that survives both creation and replacement.
    if os.name == "nt":
        guard = config_path.with_name(f".{config_path.name}.install.lock")
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
        return os.open(guard, flags, 0o600)

    import fcntl

    fd = os.open(config_path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock_config(config_path: Path) -> int:
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 2
        while True:
            try:
                return _try_config_lock(config_path)
            except (BlockingIOError, FileExistsError):
                if time.monotonic() >= deadline:
                    raise SystemExit(
                        f"OpenClaw config busy: {config_path}. "
                        "Retry after the other installer finishes."
                    ) from None
                time.sleep(0.025)
    except OSError as exc:
        raise SystemExit(f"Cannot lock OpenClaw config {config_path}: {exc}") from exc


def _unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate object key")
    return obj


def _reject_nonfinite(_token: str) -> None:
    raise ValueError("number is not finite")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        _reject_nonfinite(token)
    # Rewriting an existing config must not change a number the user chose.
    # Compare the decimal values as written: binary 0.1 is inexact, but the
    # JSON writer emits "0.1" again, so it and equivalent spellings are safe.
    try:
        original = Decimal(token)
    except InvalidOperation:
        raise ValueError("JSON number would lose precision") from None
    if original != Decimal(json.dumps(value)):
        raise ValueError("JSON number would lose precision")
    return value


def _exceeds_name_limit(path: Path, limit: int) -> bool:
    """Check a single filename in the filesystem's encoding."""
    if limit <= 0 or len(os.fsencode(path.name)) <= limit:
        return False
    if sys.platform != "darwin" or path.name.isascii():
        return True

    # APFS can accept more UTF-8 bytes than PC_NAME_MAX. Let the directory
    # confirm an overlong name without following an existing backup symlink.
    try:
        path.lstat()
    except OSError as exc:
        return exc.errno == errno.ENAMETOOLONG
    return False


def _config_backup_path(config_path: Path) -> Path:
    """Keep the complete backup name beside the user-selected config path."""
    backup = config_path.with_name(config_path.name + ".bak")
    try:
        limit = os.pathconf(backup.parent, "PC_NAME_MAX")
    except (AttributeError, OSError, ValueError):
        # If the limit is unavailable, let the filesystem decide at replace.
        return backup
    if _exceeds_name_limit(backup, limit):
        raise SystemExit(
            f"Cannot write OpenClaw config {config_path}: the backup filename "
            f"including .bak exceeds the directory's name limit ({limit}). "
            "Shorten the --config filename and retry."
        )
    return backup


def _save_previous_backup(path: Path, saved: Path, mode: int) -> None:
    if stat.S_ISLNK(mode):
        os.symlink(os.readlink(path), saved)
        return
    try:
        os.link(path, saved)
    except OSError:
        # Filesystems such as exFAT cannot keep a second name for the same file.
        with path.open("rb") as source:
            fd = os.open(saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as copy:
                shutil.copyfileobj(source, copy)


@contextmanager
def _rotate_config_backup(path: Path, current: bytes):
    """Keep the previous recovery copy until the staged config is published."""
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENAMETOOLONG):
            raise
        mode = 0
    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
        # Preserve the first backup even if the config rename fails.
        write_private_bytes(path, current)
        yield
        return

    directory = Path(tempfile.mkdtemp(prefix=".bak-", dir=os.path.realpath(path.parent)))
    saved = directory / "previous"
    keep = False
    try:
        _save_previous_backup(path, saved, mode)
        write_private_bytes(path, current)
        published = None
        try:
            published = path.lstat()
            yield
        except OSError:
            # Preserve both the original error and any independent backup edit.
            try:
                now = path.lstat()
                if (
                    published is None
                    or not stat.S_ISREG(now.st_mode)
                    or not os.path.samestat(now, published)
                    or now.st_size != len(current)
                    or path.read_bytes() != current
                    or not os.path.samestat(path.lstat(), published)
                ):
                    raise OSError("backup changed after rotation")
                os.replace(saved, path)
            except OSError as exc:
                keep = True
                print(
                    f"Warning: cannot restore {path}: {exc}. Previous backup kept at {saved}",
                    file=sys.stderr,
                )
            raise
    finally:
        if not keep:
            try:
                saved.unlink(missing_ok=True)
                directory.rmdir()
            except OSError as exc:
                print(f"Warning: could not clean up {directory}: {exc}", file=sys.stderr)


def _merge_config_locked(
    config: dict, config_path: Path, write_target: Path = None
) -> "tuple[dict, dict]":
    """Read only after acquiring the lock and publish before releasing it."""
    target_path = config_path if write_target is None else write_target
    existing = {}
    raw_existing = None
    try:
        config_stat = target_path.stat()
    except FileNotFoundError:
        config_stat = None
    except OSError as exc:
        if target_path.is_symlink() and exc.errno in (errno.ENOTDIR, errno.ELOOP):
            config_stat = None
        else:
            raise SystemExit(
                f"Cannot read OpenClaw config {config_path}: {exc}. "
                "Fix the path or permissions, then rerun the installer."
            ) from exc
    if config_stat is not None and not stat.S_ISREG(config_stat.st_mode):
        raise SystemExit(
            f"Cannot read OpenClaw config {config_path}: not a regular file. "
            "Fix the path or permissions, then rerun the installer."
        )
    if config_stat is not None:
        try:
            raw_existing = target_path.read_bytes()
        except FileNotFoundError:
            raw_existing = None
        except OSError as exc:
            raise SystemExit(
                f"Cannot read OpenClaw config {config_path}: {exc}. "
                "Fix the path or permissions, then rerun the installer."
            ) from exc

    if raw_existing is not None:
        try:
            existing = json.loads(
                raw_existing.decode("utf-8-sig"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_nonfinite,
                parse_float=_finite_float,
            )
        except UnicodeDecodeError as exc:
            raise SystemExit(
                f"Cannot decode {config_path} as UTF-8: {exc}. "
                "Fix the file, then rerun the installer."
            ) from exc
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Invalid JSON in {config_path}: {exc}") from exc
        except ValueError as exc:
            # Rewriting would lose or corrupt a value. The reason names no
            # keys or values, since the file can hold credentials.
            raise SystemExit(
                f"Cannot safely update OpenClaw config {config_path}: {exc}. "
                "Fix the file, then rerun the installer."
            ) from exc
        except RecursionError:
            raise SystemExit(
                f"Cannot safely update OpenClaw config {config_path}: "
                "JSON nesting is too deep. Fix the file, then rerun the installer."
            ) from None
        if not isinstance(existing, dict):
            raise SystemExit(
                f"Invalid OpenClaw config in {config_path}: top-level JSON "
                f"value must be an object, found {describe_json_shape(existing)}. "
                "Fix or remove the file, then rerun the installer."
            )
        # Reject malformed plugins / plugins.allow shapes up front, so the
        # installer never backs up or overwrites the file with a config it
        # could not merge.
        validate_plugin_allow(existing, str(config_path))

    config_skills = config.get("skills")
    config_load = config_skills.get("load") if isinstance(config_skills, dict) else None
    sets_extra_dirs = isinstance(config_load, dict) and "extraDirs" in config_load
    if sets_extra_dirs:
        validate_existing_extra_dirs(existing, str(config_path))

    try:
        merged = deep_merge(existing, config)
    except RecursionError:
        raise SystemExit(
            f"Cannot safely update OpenClaw config {config_path}: "
            "config nesting is too deep. Fix the file, then rerun the installer."
        ) from None
    merged = merge_plugin_allow(existing, merged)

    previous_dirs = extra_skill_dirs(existing)
    added_dirs = extra_skill_dirs(config)
    if previous_dirs and (added_dirs or sets_extra_dirs):
        directories = list(previous_dirs)
        for directory in added_dirs:
            if directory and directory not in directories:
                directories.append(directory)
        merged["skills"]["load"]["extraDirs"] = directories

    backup_path = _config_backup_path(config_path) if raw_existing is not None else None

    def backup_existing():
        if backup_path is not None:
            backups.enter_context(_rotate_config_backup(backup_path, raw_existing))

    try:
        with ExitStack() as backups:
            write_private_json(target_path, merged, before_replace=backup_existing, allow_nan=False)
    except UnicodeEncodeError:
        raise SystemExit(
            f"Cannot write OpenClaw config {config_path}: unpaired Unicode surrogate"
        ) from None
    except ValueError:
        raise SystemExit(
            f"Cannot write OpenClaw config {config_path}: number is not finite"
        ) from None
    except RecursionError:
        raise SystemExit(
            f"Cannot write OpenClaw config {config_path}: config nesting is too deep"
        ) from None
    return existing, merged


def apply_config(config, config_path, *, dry_run=False):
    config_text = validate_config_path(config_path)
    _reject_unfollowable_dots(config_text)
    config_path = Path(config_text)
    write_target = _resolve_config_write_target(config_path)
    print("\n--- Writing OpenClaw config ---\n")
    if dry_run:
        print(f"  # dry-run: would write OpenClaw config to {config_path}")
        for key in config:
            print(f"  [OK] {key}")
        return

    lock = _lock_config(write_target)
    try:
        existing, merged = _merge_config_locked(config, config_path, write_target)
    finally:
        os.close(lock)

    dropped_refs = find_dropped_provider_model_refs(existing, config, merged)
    if dropped_refs:
        print(
            "  [WARN] Provider model definitions not listed in this run: "
            + ", ".join(dropped_refs)
            + ". Their agent references were left unchanged; "
            "re-run with --extra-model <model-id> to list them again if "
            "still desired."
        )

    for key in config:
        print(f"  [OK] {key}")

    print(f"\nConfig written: {config_path}")


def validate_config_path(value):
    """Reject empty, NUL-containing, or directory-style --config paths."""
    if value is None:
        raise SystemExit("Invalid --config path: path must not be empty.")
    try:
        text = os.fspath(value)
    except TypeError as exc:
        raise SystemExit(f"Invalid --config path: expected a path string, got {type(value).__name__}.") from exc
    if not isinstance(text, str):
        raise SystemExit(f"Invalid --config path: expected a text path, got {type(text).__name__}.")
    if not text or not text.strip():
        raise SystemExit("Invalid --config path: path must not be empty or whitespace-only.")
    if "\x00" in text:
        raise SystemExit("Invalid --config path: path must not contain NUL bytes.")
    if _has_path_control_chars(text):
        raise SystemExit("Invalid --config path: path must not contain control characters.")

    separators = (os.sep, os.altsep) if os.altsep else (os.sep,)
    if text.endswith(separators):
        raise SystemExit(f"Invalid --config path {text!r}: path must be a file path, not a directory.")

    if _is_current_user_tilde(text):
        relative = text[2:].replace("\\", "/")
        if not relative or relative.endswith("/") or relative.rsplit("/", 1)[-1] in ("", ".", ".."):
            raise SystemExit(f"Invalid --config path {text!r}: path must be a file path, not a directory.")

    normalized = text.replace(os.altsep, os.sep) if os.altsep else text
    _, tail = os.path.splitdrive(normalized)
    last_segment = tail.rsplit(os.sep, 1)[-1]
    if not tail or last_segment in (".", ".."):
        raise SystemExit(f"Invalid --config path {text!r}: path must be a file path, not a directory.")
    return text


def _reject_unfollowable_dots(path_text: str) -> None:
    """Reject intermediate '.' or '..' segments whose prefix cannot be searched."""
    separators = os.sep + (os.altsep or "")
    parts = re.split(f"[{re.escape(separators)}]", path_text)
    for index, part in enumerate(parts):
        if part not in (".", "..") or index == 0:
            continue
        prefix = os.sep.join(parts[:index]) or os.sep
        if os.name == "nt" and prefix.endswith(":"):
            prefix += os.sep
        try:
            os.stat(os.path.join(prefix, os.curdir))
        except OSError as exc:
            raise SystemExit(
                f"Invalid --config path {path_text!r}: path traverses a missing, "
                f"non-directory, or unsearchable component ({exc})."
            ) from exc


def _reject_backup_dependency(config_path: Path) -> None:
    """Do not replace a .bak entry needed to reach the selected config."""
    backup = config_path.with_name(config_path.name + ".bak")
    try:
        slot = backup.lstat()
    except OSError as exc:
        # The normal write path reports the filename budget on an actual update.
        if exc.errno in (errno.ENOENT, errno.ENAMETOOLONG):
            return
        raise

    # Comparing resolved targets misses directory links and would also reject
    # two independent links to the same file. Inspect the entries on the
    # config's route without following an unrelated backup link.
    parent = config_path.parent
    pending = [config_path.name]
    links = 0
    while pending:
        entry = parent / pending.pop()
        info = entry.lstat()
        # A separate hard link to this inode survives replacement of the slot.
        if os.path.samestat(info, slot) and (
            info.st_nlink == 1
            or (
                os.path.normcase(entry.name) == os.path.normcase(backup.name)
                and entry.parent.samefile(backup.parent)
            )
        ):
            raise SystemExit(
                f"Cannot update --config {config_path}: it depends on its backup path "
                f"{backup}. Choose a config path independent of the backup."
            )
        if stat.S_ISLNK(info.st_mode):
            # stat() already followed this chain. Bound a concurrent change to a loop.
            links += 1
            if links > 64:
                raise OSError(errno.ELOOP, "too many symbolic links", config_path)
            pending.extend(reversed(Path(os.readlink(entry)).parts))
        else:
            parent = entry


def _resolve_config_write_target(config_path: Path) -> Path:
    """Resolve the lock/write target for ``config_path`` and reject unusable paths."""
    try:
        lstat_info = os.lstat(config_path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return config_path
        raise SystemExit(
            f"Cannot read OpenClaw config {config_path}: {exc}. "
            "Fix the path or permissions, then rerun the installer."
        ) from exc

    if stat.S_ISLNK(lstat_info.st_mode):
        try:
            target_stat = os.stat(config_path)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return config_path
            raise SystemExit(
                f"Cannot read OpenClaw config {config_path}: {exc}. "
                "Fix the path or permissions, then rerun the installer."
            ) from exc
        if not stat.S_ISREG(target_stat.st_mode):
            raise SystemExit(
                f"Cannot read OpenClaw config {config_path}: not a regular file. "
                "Fix the path or permissions, then rerun the installer."
            )
        try:
            _reject_backup_dependency(config_path)
        except OSError as exc:
            raise SystemExit(
                f"Cannot check backup path for --config {config_path}: {exc}"
            ) from exc
        return Path(os.path.realpath(os.fspath(config_path)))

    if not stat.S_ISREG(lstat_info.st_mode):
        raise SystemExit(
            f"Cannot read OpenClaw config {config_path}: not a regular file. "
            "Fix the path or permissions, then rerun the installer."
        )
    return config_path


def resolved_config_path(args):
    """Return the validated config path selected by --config.

    ``~`` is expanded but the spelling is otherwise kept as given, so a symlinked
    config path stays the path the user selected and matches what apply_config writes.
    """
    expanded_text = _expand_config_path_text(validate_config_path(args.config))
    if "\x00" in expanded_text:
        raise SystemExit("Invalid --config path: expanded path must not contain NUL bytes.")
    _reject_unfollowable_dots(expanded_text)
    expanded = Path(expanded_text)
    _resolve_config_write_target(expanded)
    return expanded


def _has_home_control_chars(value):
    if any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in value):
        return True
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in value):
        return False
    try:
        raw = value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return True
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return any(0x80 <= byte <= 0x9F for byte in raw)
    return any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in decoded)


def _home_resolves_to_root(home):
    if not home or not Path(home).is_absolute():
        return False
    if os.path.normpath(home).strip("/") == "":
        return True
    try:
        return str(Path(home).resolve()) == "/"
    except (OSError, RuntimeError):
        return False


def _validate_home_control_chars():
    home = os.environ.get("HOME", "")
    if _has_home_control_chars(home):
        raise SystemExit("Error: HOME must not contain control characters.")
    if _home_resolves_to_root(home):
        raise SystemExit("Error: HOME must not resolve to /.")


def _expand_config_path_text(value) -> str:
    _validate_home_control_chars()
    text = os.fspath(value)
    home = os.environ.get("HOME", "")
    home_path = Path(home)
    if home and home_path.is_absolute() and _is_current_user_tilde(text):
        relative = text[2:].replace("\\", "/").lstrip("/")
        if not relative:
            return os.fspath(home_path)
        return os.path.join(os.fspath(home_path), *relative.split("/"))
    return os.path.expanduser(text)


def expand_config_path(value):
    """Expand a current-user ``~`` path, preferring an absolute ``HOME``.

    Since Python 3.8, ``os.path.expanduser`` on Windows does not consult
    ``HOME``. It uses ``USERPROFILE``, then ``HOMEDRIVE`` + ``HOMEPATH``.
    An isolated absolute ``HOME`` would otherwise be ignored, and this
    installer would write OpenClaw files into the interactive profile.
    A missing or relative ``HOME``, and any ``~other`` path, keep that
    platform result.
    """
    return Path(_expand_config_path_text(value))


def _is_current_user_tilde(text):
    return text == "~" or (len(text) > 1 and text[0] == "~" and text[1] in "/\\")


def _anchor_path(path):
    # A gateway service can start outside the installer's working directory.
    # OpenClaw collapses ".." lexically, which can skip a directory symlink
    # traversed by Python. Resolve through the last ".." and keep later links.
    selected = path.absolute()
    for parent in selected.parents:
        if parent.name == os.pardir:
            selected = parent.resolve() / selected.relative_to(parent)
            break
    return selected


def _anchored_config_path(args):
    return _anchor_path(resolved_config_path(args))


def _shell_env_prefix(unset_vars, set_vars):
    parts = []
    if unset_vars:
        parts.append("env")
        for name in unset_vars:
            parts.extend(["-u", name])
    for name, value in set_vars:
        parts.append(f"{name}={shlex.quote(str(value))}")
    return (" ".join(parts) + " ") if parts else ""


def openclaw_state_dir(args):
    """Return the OpenClaw state directory paired with the selected --config."""
    return _anchored_config_path(args).parent


def openclaw_env(args, *, base=None):
    """Return the environment for an OpenClaw child command.

    Version probes run before the config is written. They need the same
    absolute config and state-directory paths as later plugin, gateway and
    agent commands, even when the caller already exported OPENCLAW_CONFIG_PATH,
    OPENCLAW_STATE_DIR, or OPENCLAW_HOME.
    """
    env = dict(os.environ if base is None else base)
    selected = _anchored_config_path(args)
    env[CONFIG_ENV_VAR] = str(selected)
    env[STATE_DIR_ENV_VAR] = str(selected.parent)
    env.pop(HOME_ENV_VAR, None)
    return env


def _has_path_sep(value):
    return bool(value) and (os.sep in value or bool(os.altsep and os.altsep in value))


def _augment_path(base_path, extra_dirs):
    entries = [entry for entry in (base_path or "").split(os.pathsep) if entry]
    added = [d for d in extra_dirs if d and d not in entries]
    if not added:
        return os.pathsep.join(entries), False
    return os.pathsep.join([*entries, *dict.fromkeys(added)]), True


def _command_env(cmd, resolved_cmd, env=None):
    if not cmd or not resolved_cmd:
        return env
    base_path = os.environ.get("PATH", "") if env is None else env.get("PATH", "")
    base_entries = set(filter(None, base_path.split(os.pathsep)))
    extra_dirs = []
    resolved_exe = str(resolved_cmd[0])
    if resolved_exe != str(cmd[0]) and _has_path_sep(resolved_exe):
        resolved_dir = str(Path(resolved_exe).parent)
        if resolved_dir not in base_entries:
            extra_dirs.append(resolved_dir)
    if extra_dirs or Path(str(cmd[0])).name in ("npm", "openclaw", "node"):
        node_bin = find_command("node", path_env=base_path)
        if _has_path_sep(node_bin):
            extra_dirs.append(str(Path(node_bin).parent))
    augmented_path, changed = _augment_path(base_path, extra_dirs)
    if not changed:
        return env
    updated = dict(os.environ if env is None else env)
    updated["PATH"] = augmented_path
    return updated


class _PreparedCommand(NamedTuple):
    """An executable and the child environment used to locate its dependencies."""

    argv: list
    env: Optional[dict]


def _prepare_command(cmd: list, *, env: Optional[dict] = None) -> _PreparedCommand:
    """Resolve the launcher and extend its PATH from the same environment."""
    resolved = resolve_command(cmd, env=env)
    return _PreparedCommand(resolved, _command_env(cmd, resolved, env=env))


def _redact_url_userinfo(value: str) -> str:
    # A URL can also appear inside an option such as --registry=https://...
    return re.sub(r"//[^/?#\s]*@", "//***@", value)


def run_command(cmd, *, env=None, dry_run=False, check=True, timeout=None, capture_output=False):
    resolved_cmd, run_env = _prepare_command(cmd, env=env)
    display_cmd = [_redact_url_userinfo(arg) for arg in resolved_cmd]
    print("  $ " + " ".join(display_cmd), flush=True)
    if dry_run:
        return subprocess.CompletedProcess(display_cmd, 0)
    result = subprocess.run(
        resolved_cmd,
        env=run_env,
        check=False,
        timeout=timeout,
        capture_output=capture_output,
        text=capture_output,
        encoding="utf-8" if capture_output else None,
        errors="replace" if capture_output else None,
    )
    # check_returncode() includes result.args in the exception and CLI error.
    result.args = display_cmd
    if check:
        result.check_returncode()
    return result


def find_command(name, *, path_env=None):
    if not name:
        return ""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    search_dirs = raw_path.split(os.pathsep)
    search_dirs.extend(["/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    for directory in search_dirs:
        if not directory:
            continue
        try:
            candidate = Path(directory) / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except (OSError, ValueError):
            continue
    return ""


def resolve_command(cmd, *, env=None):
    if not cmd or _has_path_sep(str(cmd[0])):
        return cmd
    path_env = env.get("PATH", "") if env is not None else None
    resolved = find_command(str(cmd[0]), path_env=path_env)
    return [resolved, *cmd[1:]] if resolved else cmd


def command_exists(name):
    return bool(find_command(name))


def command_output(
    cmd: Union[list, _PreparedCommand], *, require_success: bool = False
) -> str:
    """Capture a probe using the caller's environment unless already prepared."""
    probe = cmd if isinstance(cmd, _PreparedCommand) else _prepare_command(cmd)
    try:
        result = subprocess.run(
            probe.argv,
            env=probe.env,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode == 0:
        return (result.stdout or "").strip()
    if require_success:
        return ""
    return (result.stdout or result.stderr or "").strip()


_OPENCLAW_VERSION = re.compile(
    r"(?:(?i:openclaw)[ \t]+)?"
    r"(?:(?:(?i:cli)[ \t]+)?(?i:version)[ \t]+)?"
    r"[vV]?[0-9]+([.][0-9]+)+"
    r"(?:[-+][0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)*"
    r"(?:[ \t]+\([^)]*\))?"
)


def _valid_openclaw_version(value):
    first = value.splitlines()[0].strip() if value else ""
    return bool(_OPENCLAW_VERSION.fullmatch(first))


def openclaw_version(args: argparse.Namespace, *, require_success: bool) -> str:
    """Probe the selected config with the launcher available at this stage."""
    probe = _prepare_command(["openclaw", "--version"], env=openclaw_env(args))
    version = command_output(probe, require_success=require_success)
    if not _valid_openclaw_version(version):
        return ""
    return version.splitlines()[0].strip()


def node_major():
    value = command_output(
        ["node", "-p", "Number(process.versions.node.split('.')[0])"],
        require_success=True,
    )
    try:
        return int(value)
    except ValueError:
        return 0


_NPM_VERSION = re.compile(r"[A-Za-z0-9._+-]*[0-9-][A-Za-z0-9._+-]*")


def _valid_npm_version(value):
    first = value.splitlines()[0].strip() if value else ""
    return bool(_NPM_VERSION.fullmatch(first))


def npm_probe():
    """Return (usable, status) for the npm launcher.

    A usable npm exits zero and prints a version to stdout; stderr warnings
    are allowed. The status keeps the diagnostic text for failed probes.
    """
    if not command_exists("npm"):
        return False, "missing"
    version = command_output(["npm", "--version"], require_success=True)
    if _valid_npm_version(version):
        return True, version
    return False, version or command_output(["npm", "--version"]) or "unknown"


def _is_root():
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def sudo_command(cmd: list, *, extra_env: tuple = (), preserve_env: tuple = ()) -> list:
    resolved_cmd = resolve_command(cmd)
    prefix = []
    if not _is_root():
        sudo_bin = find_command("sudo")
        if not sudo_bin:
            raise SystemExit("sudo is required for package installation.")
        prefix.append(sudo_bin)
        # Only names belong in sudo arguments. Proxy URLs can contain credentials.
        names = [name for name in PROXY_ENV_NAMES if os.environ.get(name)]
        names.extend(preserve_env)
        if names:
            prefix.append("--preserve-env=" + ",".join(names))
    if extra_env:
        prefix.extend([find_command("env") or "env", *extra_env])
    return [*prefix, *resolved_cmd]


def system_package_manager() -> str:
    for manager in ("dnf", "yum", "apt-get"):
        if command_exists(manager):
            return manager
    return ""


def has_package_manager() -> bool:
    return bool(system_package_manager())


OPENCLAW_REUSE_ERROR = (
    "Cannot reuse OpenClaw. Check 'openclaw --version' or retry "
    "with --force-install-openclaw to reinstall it."
)


def dependency_precheck(args):
    print("\n--- Dependency precheck ---\n")
    print(f"  python={sys.version.split()[0]}")

    if args.skip_install_openclaw and args.skip_gateway and not args.install_dingtalk_plugin:
        print("  install_openclaw=skipped")
        print("\nDependency precheck passed.")
        return

    issues = []
    actions = []

    has_node = command_exists("node")
    major = node_major() if has_node else 0
    node_ok = major >= 22
    npm_ok, npm_status = npm_probe()
    has_openclaw = command_exists("openclaw")
    # A pending Node upgrade or a forced reinstall may repair the launcher.
    require_cli = not args.dry_run and (
        args.skip_install_openclaw or (node_ok and not args.force_install_openclaw)
    )
    can_sudo = _is_root() or command_exists("sudo")

    node_status = (
        f"{command_output(['node', '--version'])} major={major}"
        if has_node
        else "missing"
    )
    openclaw_status = (
        openclaw_version(args, require_success=require_cli) if has_openclaw else "missing"
    )
    package_manager = system_package_manager()

    print(f"  node={node_status}")
    print(f"  npm={npm_status}")
    print(f"  openclaw={openclaw_status or 'unknown'}")
    print(f"  package_manager={package_manager or 'missing'}")
    print(f"  sudo={'available' if can_sudo else 'missing'}")
    print(f"  npm_registry={_redact_url_userinfo(args.npm_registry or 'default')}")

    if args.skip_install_openclaw:
        print("  install_openclaw=skipped")
        if require_cli and not has_openclaw:
            issues.append(
                "OpenClaw is required for Gateway or DingTalk plugin setup, "
                "but --skip-install-openclaw was passed and no CLI was found."
            )
        elif require_cli and not openclaw_status:
            issues.append(
                "Cannot reuse OpenClaw with --skip-install-openclaw. "
                "Run 'openclaw --version' and verify it exits successfully "
                "and prints a version to stdout."
            )
    else:
        npm_available_after_actions = npm_ok
        if node_ok and npm_ok:
            print("  node_npm=ok")
        elif args.no_install_node:
            if node_ok and command_exists("npm"):
                issues.append(
                    "npm is installed but 'npm --version' failed. "
                    "Repair npm or rerun without --no-install-node."
                )
            else:
                issues.append("Node.js v22+ and npm are required, but --no-install-node was passed.")
        elif not package_manager:
            issues.append(
                "Node.js/npm are missing or too old, and no dnf/yum/apt-get "
                "package manager was found."
            )
        elif not can_sudo:
            issues.append("Node.js/npm installation needs root or sudo.")
        else:
            needed = (
                "npm" if package_manager == "apt-get" and node_ok else "Node.js/npm"
            )
            actions.append(f"Install {needed} with {package_manager}.")
            npm_available_after_actions = True

        if has_openclaw and not args.force_install_openclaw:
            if require_cli and not openclaw_status:
                issues.append(OPENCLAW_REUSE_ERROR)
            else:
                print("  openclaw_cli=ok")
        elif not npm_available_after_actions:
            issues.append("OpenClaw is missing and npm is not available to install it.")
        elif not can_sudo:
            issues.append("OpenClaw global npm installation needs root or sudo.")
        else:
            package = _redact_url_userinfo(args.openclaw_package)
            actions.append(f"Install {package} with npm.")

    if not args.skip_gateway:
        if command_exists("ps"):
            print("  ps=ok")
        else:
            issues.append("ps is required for gateway port ownership checks.")
        if command_exists("fuser") or command_exists("lsof"):
            print("  port_tools=ok")
        else:
            print("  port_tools=missing; stale gateway port inspection will be limited")

    if actions:
        print("\n  Planned automatic fixes:")
        for action in actions:
            print(f"  - {action}")

    if issues:
        print("\n  Missing dependencies that cannot be fixed automatically:")
        for issue in issues:
            print(f"  - {issue}")
        raise SystemExit("Dependency precheck failed. Fix the items above and rerun.")

    print("\nDependency precheck passed.")


def print_api_key_guidance(args):
    billing = normalize_billing(args.billing)
    plan = BILLING_PLANS[billing]
    print("\nNext step:")
    print(f"  Get the {plan['name']} API key from: {plan['api_key_url']}")
    print("  Then rerun with --api-key or --api-key-env.")


def install_node_with_system_package_manager(args):
    manager = system_package_manager()
    if not manager:
        raise SystemExit("Node.js/npm require a dnf/yum/apt-get package manager.")
    packages = ["nodejs", "nodejs-npm"]
    extra_env = ()
    if manager == "apt-get":
        packages = ["npm"] if node_major() >= 22 else ["nodejs", "npm"]
        extra_env = ("DEBIAN_FRONTEND=noninteractive",)
        run_command(
            sudo_command([manager, "update"], extra_env=extra_env), dry_run=args.dry_run
        )
    run_command(
        sudo_command([manager, "install", "-y", *packages], extra_env=extra_env),
        dry_run=args.dry_run,
    )


def ensure_node_and_npm(args):
    print("\n--- Checking Node.js and npm ---\n")
    if command_exists("node"):
        print(f"  node={command_output(['node', '--version']) or 'unknown'} major={node_major()}")
    else:
        print("  node=missing")

    npm_ok, npm_status = npm_probe()
    print(f"  npm={npm_status}")

    if node_major() >= 22 and npm_ok:
        print("  [OK] Node.js/npm requirement satisfied")
        return

    if args.no_install_node:
        raise SystemExit("Node.js v22+ and npm are required.")

    print("  # installing Node.js/npm with system package manager")
    install_node_with_system_package_manager(args)
    if args.dry_run:
        print("  # dry-run: skipped Node.js/npm post-install verification")
        return

    if not command_exists("node") or not command_exists("npm"):
        raise SystemExit("Node.js/npm is still missing after package installation.")
    if not npm_probe()[0]:
        raise SystemExit("npm is still unusable after package installation: 'npm --version' failed.")
    if node_major() < 22:
        raise SystemExit(f"Node.js v22+ is required, found {command_output(['node', '--version'])}.")
    print("  [OK] Node.js/npm installed")


def npm_install_openclaw(args):
    env = os.environ.copy()
    if args.npm_registry:
        env["NPM_CONFIG_REGISTRY"] = args.npm_registry

    if _is_root():
        run_command(
            ["npm", "install", "-g", args.openclaw_package],
            env=env,
            dry_run=args.dry_run,
        )
        return

    npm_bin = find_command("npm") or "npm"
    node_bin = find_command("node")
    extra_dirs = [str(Path(p).parent) for p in (npm_bin, node_bin) if _has_path_sep(p)]
    sudo_path, _ = _augment_path(os.environ.get("PATH", ""), extra_dirs)

    cmd = sudo_command(
        [npm_bin, "install", "-g", args.openclaw_package],
        extra_env=(f"PATH={sudo_path}",) if extra_dirs and sudo_path else (),
        preserve_env=("NPM_CONFIG_REGISTRY",) if args.npm_registry else (),
    )
    run_command(cmd, env=env, dry_run=args.dry_run)


def ensure_openclaw(args):
    print("\n--- Checking OpenClaw ---\n")
    if command_exists("openclaw") and not args.force_install_openclaw:
        version = openclaw_version(args, require_success=True)
        if not version and not args.dry_run:
            raise SystemExit(OPENCLAW_REUSE_ERROR)
        print(f"  openclaw={version or 'unknown'}")
        print("  [OK] OpenClaw requirement satisfied")
        return

    if not args.dry_run and not npm_probe()[0]:
        if command_exists("npm"):
            raise SystemExit("npm is required to install OpenClaw, but 'npm --version' failed.")
        raise SystemExit("npm is required to install OpenClaw.")

    print("  # installing OpenClaw")
    npm_install_openclaw(args)
    if args.dry_run:
        print("  # dry-run: skipped OpenClaw post-install verification")
        return

    if not command_exists("openclaw"):
        raise SystemExit("openclaw is still missing after npm install.")
    version = openclaw_version(args, require_success=True)
    if not version:
        raise SystemExit(
            "Cannot verify OpenClaw after npm install. Check 'openclaw --version' "
            "and make sure PATH selects the installed CLI."
        )
    print(f"  [OK] OpenClaw installed: {version}")


def tail_file(path, max_bytes=4000):
    try:
        with path.open("rb") as fh:
            try:
                fh.seek(-max_bytes, os.SEEK_END)
            except OSError:
                fh.seek(0)
            # A running gateway may append another burst after the seek.
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except FileNotFoundError:
        # The gateway may rotate its fallback log while we report diagnostics.
        return ""
    except OSError as exc:
        print(f"Cannot read gateway log: {exc}", file=sys.stderr)
        return ""


def gateway_port_listeners(args):
    current_pid = os.getpid()

    def _parse_pids(stdout):
        parsed = []
        for token in (stdout or "").split():
            if not (token.isascii() and token.isdigit()):
                continue
            pid_num = int(token)
            if pid_num <= 0 or pid_num == current_pid:
                continue
            pid = str(pid_num)
            if pid not in parsed:
                parsed.append(pid)
        return parsed

    lsof = find_command("lsof")
    lsof_failed = False
    if lsof:
        try:
            result = run_command(
                [lsof, "-tiTCP:" + str(args.gateway_port), "-sTCP:LISTEN"],
                check=False,
                timeout=args.gateway_status_timeout,
                capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
            lsof_failed = True
        if result is not None:
            if result.returncode in (0, 1):
                return _parse_pids(result.stdout)
            lsof_failed = True

    fuser = find_command("fuser")
    if not fuser:
        if lsof_failed:
            print("  # lsof failed; fuser not found")
        else:
            print("  # neither lsof nor fuser found; skipped stale gateway port inspection")
        return []
    try:
        result = run_command(
            [fuser, "-n", "tcp", str(args.gateway_port)],
            check=False,
            timeout=args.gateway_status_timeout,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return _parse_pids(result.stdout)


def process_command(pid):
    pid_text = str(pid)
    for argv in (
        ["ps", "-ww", "-p", pid_text, "-o", "command="],
        ["ps", "-p", pid_text, "-o", "command="],
    ):
        try:
            result = subprocess.run(
                resolve_command(argv),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if result.returncode == 0:
            return (result.stdout or "").strip()
        if not (result.stderr or "").strip():
            return ""
    return ""


_OPENCLAW_EXEC_NAMES = frozenset({"openclaw", "openclaw-gateway"})
_OPENCLAW_SCRIPT_NAMES = frozenset(
    {
        "openclaw",
        "openclaw.mjs",
        "openclaw.js",
        "openclaw.cjs",
        "openclaw-gateway",
        "openclaw-gateway.mjs",
        "openclaw-gateway.js",
        "openclaw-gateway.cjs",
    }
)
_NODE_RUNTIME_NAMES = frozenset({"node", "nodejs"})
_NODE_VALUE_FLAGS = frozenset(
    {
        "-C",
        "--allow-fs-read",
        "--allow-fs-write",
        "--bench-gc",
        "--bench-isolation",
        "--bench-name-pattern",
        "--bench-reporter",
        "--bench-reporter-destination",
        "--bench-samples",
        "--bench-warmup",
        "--conditions",
        "--cpu-prof-dir",
        "--cpu-prof-interval",
        "--cpu-prof-name",
        "--debug-port",
        "--diagnostic-dir",
        "--disable-proto",
        "--disable-warning",
        "--dns-result-order",
        "--env-file",
        "--env-file-if-exists",
        "--experimental-config-file",
        "--experimental-default-type",
        "--experimental-loader",
        "--experimental-package-map",
        "--experimental-policy",
        "--experimental-test-isolation",
        "--experimental-test-tag-filter",
        "--heap-prof-dir",
        "--heap-prof-interval",
        "--heap-prof-name",
        "--heapsnapshot-near-heap-limit",
        "--heapsnapshot-signal",
        "--icu-data-dir",
        "--import",
        "--input-type",
        "--inspect-port",
        "--inspect-publish-uid",
        "--localstorage-file",
        "--loader",
        "--max-http-header-size",
        "--max-old-space-size-percentage",
        "--openssl-config",
        "--process-timeout",
        "-r",
        "--require",
        "--redirect-warnings",
        "--report-dir",
        "--report-directory",
        "--report-filename",
        "--report-signal",
        "--secure-heap",
        "--secure-heap-min",
        "--snapshot-blob",
        "--test-concurrency",
        "--test-coverage-branches",
        "--test-coverage-exclude",
        "--test-coverage-functions",
        "--test-coverage-include",
        "--test-coverage-lines",
        "--test-global-setup",
        "--test-isolation",
        "--test-name-pattern",
        "--test-random-seed",
        "--test-reporter",
        "--test-reporter-destination",
        "--test-rerun-failures",
        "--test-shard",
        "--test-skip-pattern",
        "--test-timeout",
        "--title",
        "--tls-cipher-list",
        "--tls-groups",
        "--tls-keylog",
        "--trace-event-categories",
        "--trace-event-file-pattern",
        "--trace-require-module",
        "--unhandled-rejections",
        "--use-largepages",
        "--v8-pool-size",
        "--watch-path",
    }
)
_NODE_INLINE_CODE_FLAGS = frozenset({"-e", "--eval", "-p", "--print", "-c", "--check"})
# Node modes whose following arguments are not a script to launch.
_NODE_SCRIPTLESS_MODES = frozenset(
    {
        "--build-sea",
        "--build-snapshot",
        "--build-snapshot-config",
        "--experimental-sea-config",
        "--run",
        "--test",
    }
)


def _is_openclaw_node_script(script):
    normalized = posixpath.normpath(script.replace("\\", "/"))
    parts = [part.lower() for part in normalized.split("/") if part]
    if not parts:
        return False
    if parts[-1] in _OPENCLAW_SCRIPT_NAMES:
        return True
    for pos, part in enumerate(parts[:-1]):
        if part == "node_modules" and pos + 1 < len(parts) - 1:
            if parts[pos + 1] in ("openclaw", "@openclaw"):
                return True
    return False


def is_openclaw_listener_command(command):
    """Return True only when a ps command line launches OpenClaw itself."""
    if not command or not command.strip():
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if not tokens:
        return False

    idx = 0
    if posixpath.basename(tokens[idx].replace("\\", "/")).lower() == "env":
        idx += 1
        split_used = False
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--":
                idx += 1
                break
            if not split_used:
                split_value = None
                if tok in ("-S", "--split-string"):
                    idx += 1
                    if idx >= len(tokens):
                        break
                    split_value = tokens[idx]
                elif tok.startswith("--split-string="):
                    split_value = tok.split("=", 1)[1]
                elif tok.startswith("-S") and len(tok) > 2:
                    split_value = tok[2:]
                if split_value is not None:
                    split_used = True
                    try:
                        extra = shlex.split(split_value)
                    except ValueError:
                        extra = split_value.split()
                    tokens = tokens[:idx] + extra + tokens[idx + 1 :]
                    continue
            if tok in ("-u", "--unset", "-C", "--chdir", "-a", "--argv0", "-P"):
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            if "=" in tok and not tok.startswith((".", "/")):
                idx += 1
                continue
            break
    if idx >= len(tokens):
        return False

    exe_name = posixpath.basename(tokens[idx].replace("\\", "/")).lower()
    if exe_name in _OPENCLAW_EXEC_NAMES:
        return True
    if exe_name in _NODE_RUNTIME_NAMES:
        j = idx + 1
        while j < len(tokens):
            tok = tokens[j]
            if tok == "--":
                j += 1
                break
            if tok in _NODE_INLINE_CODE_FLAGS or tok.startswith(("--eval=", "--print=")):
                return False
            if tok.split("=", 1)[0] in _NODE_SCRIPTLESS_MODES:
                return False
            if tok in _NODE_VALUE_FLAGS:
                j += 2
                continue
            if tok.startswith("-"):
                j += 1
                continue
            break
        if j < len(tokens):
            return _is_openclaw_node_script(tokens[j])
    return False


def clear_openclaw_gateway_port(args):
    if args.dry_run:
        return

    pids = gateway_port_listeners(args)
    if not pids:
        return

    openclaw_listeners = []
    non_openclaw = []
    for pid in pids:
        command = process_command(pid)
        if not command:
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                continue
            except PermissionError as exc:
                raise SystemExit(
                    f"Cannot inspect or stop listener pid {pid} on port {args.gateway_port}: {exc}. "
                    "Stop that process with sufficient privileges or rerun with --gateway-port to choose another port."
                ) from exc
        if not is_openclaw_listener_command(command):
            non_openclaw.append((pid, command or "unknown"))
        else:
            openclaw_listeners.append((pid, command))

    if non_openclaw:
        print(f"Port {args.gateway_port} is already in use by a non-OpenClaw process:")
        for pid, command in non_openclaw:
            print(f"  pid {pid}: {command}")
        raise SystemExit(
            "Stop that process or rerun with --gateway-port to choose another port."
        )

    if not openclaw_listeners:
        return

    stopped_any = False
    for pid, command in openclaw_listeners:
        print(f"  # stopping stale OpenClaw listener pid {pid}: {command}")
        try:
            os.kill(int(pid), 15)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            raise SystemExit(
                f"Cannot stop stale OpenClaw listener pid {pid} on port {args.gateway_port}: {exc}. "
                "Stop that process with sufficient privileges or rerun with --gateway-port to choose another port."
            ) from exc
        else:
            stopped_any = True
    if stopped_any:
        deadline = time.monotonic() + min(5, max(1, getattr(args, "gateway_status_timeout", 5)))
        remaining = [pid for pid, _ in openclaw_listeners]
        while remaining and time.monotonic() < deadline:
            still_alive = []
            for pid in remaining:
                try:
                    os.kill(int(pid), 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    still_alive.append(pid)
                else:
                    still_alive.append(pid)
            remaining = still_alive
            if not remaining:
                break
            time.sleep(0.1)
        leftover_pids = gateway_port_listeners(args)
        if leftover_pids:
            remaining_set = set(remaining)
            if all(pid in remaining_set for pid in leftover_pids):
                raise SystemExit(
                    f"Timed out waiting for stale OpenClaw listener pid(s) {', '.join(leftover_pids)} "
                    f"to release port {args.gateway_port}. Stop them manually or rerun with --gateway-port."
                )
            raise SystemExit(
                f"Port {args.gateway_port} is still in use by listener pid(s) {', '.join(leftover_pids)} "
                f"after stopping stale OpenClaw listener(s). Stop them manually or rerun with --gateway-port."
            )


def print_gateway_logs(args):
    try:
        # Without --quiet, even an empty journal can print "-- No entries --".
        result = run_command(
            [
                "journalctl",
                "--user",
                "-u",
                "openclaw-gateway.service",
                "-n",
                "120",
                "--no-pager",
                "--quiet",
            ],
            check=False,
            timeout=args.gateway_status_timeout,
            capture_output=True,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    except OSError as exc:
        print(f"journalctl unavailable: {exc}", file=sys.stderr)
    else:
        journal = (result.stdout or "").strip()
        warning = (result.stderr or "").strip()
        if warning:
            print(warning, file=sys.stderr)
        if journal:
            print(journal)
            if result.returncode == 0:
                return

    try:
        log_tail = tail_file(expand_config_path(args.gateway_log))
    except OSError as exc:
        print(f"Cannot read gateway log: {exc}", file=sys.stderr)
        return
    if log_tail:
        print(log_tail)


def gateway_check_env(args):
    """Target the selected local gateway port for lifecycle and check commands."""
    env = dict(openclaw_env(args))
    # An explicit URL takes precedence over the port. Let OpenClaw build
    # the loopback URL so it still honors TLS in the selected config.
    env.pop("OPENCLAW_GATEWAY_URL", None)
    env["OPENCLAW_GATEWAY_PORT"] = str(args.gateway_port)
    return env


def wait_gateway_ready(args):
    if args.dry_run:
        return True

    deadline = time.monotonic() + args.gateway_ready_timeout
    # Leave room for retries even when the entire wait is under two seconds.
    interval = min(2, args.gateway_ready_timeout / 4)
    last_output = ""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with socket.create_connection(
                ("127.0.0.1", args.gateway_port),
                timeout=min(remaining, 2, max(1, args.gateway_status_timeout)),
            ):
                print("Gateway port is listening.")
                return True
        except OSError as exc:
            last_output = str(exc)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    print("Gateway port did not listen before timeout. Recent socket output:")
    print(last_output.strip() or "(no status output)")
    try:
        result = run_command(
            ["openclaw", "gateway", "status", "--deep"],
            env=gateway_check_env(args),
            check=False,
            timeout=args.gateway_status_timeout,
            capture_output=True,
        )
        status_output = (result.stdout or "") + (result.stderr or "")
        if status_output.strip():
            print("Recent gateway status:")
            print(status_output.strip())
    except subprocess.TimeoutExpired:
        print("openclaw gateway status --deep timed out")
    except OSError as exc:
        print(f"openclaw gateway status --deep unavailable: {exc}")
    print("Recent gateway service logs:")
    print_gateway_logs(args)
    return False


def completed_output(result):
    return (result.stdout or "") + (result.stderr or "")


def _plain_smoke_text(text: str) -> str:
    """Strip terminal style controls and collapse whitespace for marker scans."""
    return " ".join(_ANSI_SGR_SEQUENCE.sub("", text or "").split())


def _smoke_has_marker(result: subprocess.CompletedProcess, *markers: str) -> bool:
    # Joining unrelated stdout and stderr fragments can trigger a pairing reset.
    for stream in (result.stdout, result.stderr):
        text = _plain_smoke_text(stream).lower()
        if any(marker in text for marker in markers):
            return True
    return False


def gateway_smoke_succeeded(result):
    return result.returncode == 0 and not _smoke_has_marker(
        result,
        "embedded fallback",
        "missing scope",
        "pairing required",
        "scope upgrade pending approval",
        "gateway disconnected",
    )


def gateway_scope_blocked(result):
    return _smoke_has_marker(
        result,
        "missing scope: operator.write",
        "pairing required",
        "scope upgrade pending approval",
    )


def device_auth_path(args):
    return openclaw_state_dir(args) / "identity" / "device-auth.json"


def paired_devices_path(args):
    return openclaw_state_dir(args) / "devices" / "paired.json"


def has_write_scope(scopes):
    return "operator.write" in scopes or "operator.admin" in scopes


def device_operator_scopes(device):
    scopes = []
    for key in ("scopes", "approvedScopes"):
        value = device.get(key)
        if isinstance(value, list):
            scopes.extend(value)
    tokens = device.get("tokens")
    if isinstance(tokens, dict):
        operator = tokens.get("operator")
        if isinstance(operator, dict) and isinstance(operator.get("scopes"), list):
            scopes.extend(operator["scopes"])
    return scopes


def _describe_json_write_error(exc):
    if isinstance(exc, UnicodeEncodeError):
        return "unpaired Unicode surrogate"
    if isinstance(exc, RecursionError):
        return "maximum recursion depth exceeded"
    return "unserializable JSON value"


def _load_strict_json(text):
    return json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=_reject_nonfinite,
        parse_float=_finite_float,
    )


def clear_read_only_operator_pairings(args):
    path = paired_devices_path(args)
    try:
        data = _load_strict_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return
    if not isinstance(data, dict):
        return

    changed = False
    for device_id, device in list(data.items()):
        if not isinstance(device, dict):
            continue
        roles = device.get("roles") if isinstance(device.get("roles"), list) else []
        is_operator = device.get("role") == "operator" or "operator" in roles
        if is_operator and not has_write_scope(device_operator_scopes(device)):
            del data[device_id]
            changed = True

    if changed:
        # A retained pairing entry carries its operator token: stage private
        # from creation and publish atomically.
        try:
            write_private_json(path, data)
        except OSError as exc:
            print(f"Warning: could not update read-only operator pairings {path}: {exc}", file=sys.stderr)
            return
        except (UnicodeEncodeError, ValueError, RecursionError) as exc:
            print(
                f"Warning: could not update read-only operator pairings {path}: "
                f"{_describe_json_write_error(exc)}",
                file=sys.stderr,
            )
            return
        print(f"  cleared read-only operator pairing: {path}")


def cached_operator_has_write_scope(args):
    path = device_auth_path(args)
    try:
        data = _load_strict_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False

    scopes = []
    if isinstance(data.get("tokens"), dict):
        operator = data["tokens"].get("operator")
        if isinstance(operator, dict) and isinstance(operator.get("scopes"), list):
            scopes = operator["scopes"]
    elif data.get("role") == "operator" and isinstance(data.get("scopes"), list):
        scopes = data["scopes"]
    return has_write_scope(scopes)


def _backup_and_remove_unreadable_device_auth(path, raw):
    backup = path.with_name(path.name + ".bak")
    # The unreadable-but-retained bytes still carry the operator tokens;
    # back up before unlinking so tokens are never dropped if backup fails.
    try:
        write_private_bytes(backup, raw)
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"Warning: could not clear unreadable cached device auth {path}: {exc}", file=sys.stderr)
        return
    print(f"  cleared unreadable cached device auth: {path}")


def clear_cached_operator_device_auth(args):
    path = device_auth_path(args)
    try:
        raw = path.read_bytes()
    except OSError:
        return
    try:
        data = _load_strict_json(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        _backup_and_remove_unreadable_device_auth(path, raw)
        return
    if not isinstance(data, dict):
        _backup_and_remove_unreadable_device_auth(path, raw)
        return

    changed = False
    if isinstance(data.get("tokens"), dict) and "operator" in data["tokens"]:
        del data["tokens"]["operator"]
        changed = True
    elif data.get("role") == "operator":
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"Warning: could not remove cached operator device auth {path}: {exc}", file=sys.stderr)
            return
        print(f"  cleared cached operator device auth: {path}")
        return

    if changed:
        # Device auth holds operator tokens: stage private from creation.
        try:
            write_private_json(path, data)
        except OSError as exc:
            print(f"Warning: could not update cached operator device auth {path}: {exc}", file=sys.stderr)
            return
        except (UnicodeEncodeError, ValueError, RecursionError):
            _backup_and_remove_unreadable_device_auth(path, raw)
            return
        print(f"  cleared cached operator device auth: {path}")


def run_gateway_write_smoke(args, timeout):
    cmd = ["openclaw", "agent", "--message", "hello", "--agent", "main"]
    try:
        return run_command(
            cmd,
            env=gateway_check_env(args),
            check=False,
            timeout=timeout,
            capture_output=True,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.output or ""
        stderr = exc.stderr or f"Gateway write-scope smoke test timed out after {timeout}s"
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        return subprocess.CompletedProcess(cmd, 124, stdout=output, stderr=stderr)
    except OSError as exc:
        return subprocess.CompletedProcess(
            cmd,
            127,
            stdout="",
            stderr=f"openclaw agent smoke test unavailable: {exc}",
        )


def print_smoke_output(result):
    output = completed_output(result).strip()
    if output:
        print(output)


def ensure_gateway_write_scope(args):
    if args.dry_run:
        return
    if args.skip_gateway_write_check:
        print("\n--- Skipping gateway write-scope check (--skip-gateway-write-check) ---\n")
        return

    print("\n--- Verifying Gateway operator write scope ---\n")

    if not cached_operator_has_write_scope(args):
        clear_cached_operator_device_auth(args)
        clear_read_only_operator_pairings(args)

    deadline = time.monotonic() + args.gateway_write_check_timeout
    result = subprocess.CompletedProcess([], 1, stdout="", stderr="smoke test not run")
    pairing_reset = False

    while time.monotonic() < deadline:
        remaining = max(1, int(deadline - time.monotonic()))
        result = run_gateway_write_smoke(args, timeout=min(30, remaining))
        if gateway_smoke_succeeded(result):
            print("Gateway write-scope smoke test passed.")
            return

        if gateway_scope_blocked(result) and not pairing_reset:
            print("Gateway write scope is blocked by stale local operator pairing; resetting it.")
            clear_cached_operator_device_auth(args)
            clear_read_only_operator_pairings(args)
            pairing_reset = True

        if time.monotonic() + 2 >= deadline:
            break
        time.sleep(2)

    print("Gateway write-scope smoke test failed. Recent output:")
    print_smoke_output(result)
    raise SystemExit(
        "OpenClaw Gateway port is listening, but the local operator device cannot "
        "send messages before the write-scope check timeout."
    )


def install_openclaw(args):
    ensure_node_and_npm(args)
    ensure_openclaw(args)


def find_tokenless_adapter_dir():
    """Locate the tokenless adapter directory containing agent plugin install scripts."""
    candidates = [
        os.environ.get("ANOLISA_TOKENLESS_ADAPTER_DIR", ""),
        "/usr/share/anolisa/adapters/tokenless",
        str(expand_config_path("~/.local/share/anolisa/adapters/tokenless")),
    ]
    # Also try relative to the script's own location (source tree layout)
    script_dir = Path(__file__).resolve().parent
    source_candidate = script_dir / ".." / ".." / ".." / ".." / "tokenless" / "adapters" / "tokenless"
    candidates.append(str(source_candidate))

    first_incomplete = None
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        try:
            if not p.is_dir() or not (p / "manifest.json").is_file():
                continue
        except OSError:
            continue

        script = p / "openclaw" / "scripts" / "install.sh"
        try:
            if stat.S_ISREG(script.stat().st_mode):
                return p
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            # Keep the caller's diagnostic for an inaccessible script.
            return p
        if first_incomplete is None:
            first_incomplete = p
    return first_incomplete


def install_tokenless_plugin(args):
    """Install the tokenless OpenClaw plugin via the tokenless adapter install script."""
    if args.skip_tokenless:
        print("\n--- Skipping tokenless plugin (--skip-tokenless) ---\n")
        return

    print("\n--- Installing tokenless OpenClaw plugin ---\n")

    adapter_dir = find_tokenless_adapter_dir()
    if adapter_dir is None:
        print("  tokenless adapter not found — skipping tokenless plugin installation.")
        print("  Install tokenless first, then run:")
        print("    make -C src/tokenless openclaw-install")
        return

    install_script = adapter_dir / "openclaw" / "scripts" / "install.sh"
    try:
        has_install_script = install_script.is_file()
    except OSError as exc:
        print(f"  cannot inspect tokenless install script {install_script}: {exc}")
        return
    if not has_install_script:
        print(f"  tokenless install script not found: {install_script}")
        return

    print(f"  tokenless adapter: {adapter_dir}")
    env = openclaw_env(args)
    env["ANOLISA_ADAPTER_DIR"] = str(adapter_dir)
    env["ANOLISA_COMPONENT"] = "tokenless"
    env["ANOLISA_TARGET"] = "openclaw"
    try:
        run_command(
            ["bash", str(install_script)],
            env=env,
            dry_run=args.dry_run,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"  tokenless plugin installation failed: {exc}")
        print("  You can install it later with:")
        retry_vars = [
            (key, env[key])
            for key in (CONFIG_ENV_VAR, STATE_DIR_ENV_VAR, "ANOLISA_ADAPTER_DIR")
            if env.get(key)
        ]
        retry_unset = [HOME_ENV_VAR] if env.get(STATE_DIR_ENV_VAR) else []
        retry_prefix = _shell_env_prefix(retry_unset, retry_vars)
        print(f"    {retry_prefix}bash {shlex.quote(str(install_script))}")


def install_dingtalk_plugin(args):
    env = openclaw_env(args)
    if args.npm_registry:
        env["NPM_CONFIG_REGISTRY"] = args.npm_registry
    run_command(
        ["openclaw", "plugins", "install", DINGTALK_PLUGIN_PACKAGE],
        env=env,
        dry_run=args.dry_run,
    )


def _run_gateway_step(cmd, env, args):
    try:
        return run_command(
            cmd,
            env=env,
            dry_run=args.dry_run,
            check=False,
            timeout=args.gateway_command_timeout,
        )
    except subprocess.TimeoutExpired:
        print(
            f"Warning: {' '.join(cmd)} timed out after {args.gateway_command_timeout}s; continuing",
            file=sys.stderr,
        )
        return None


def start_gateway(args):
    env = gateway_check_env(args)
    if args.doctor_fix:
        _run_gateway_step(["openclaw", "doctor", "--fix"], env, args)
    _run_gateway_step(["openclaw", "gateway", "stop"], env, args)
    clear_openclaw_gateway_port(args)
    _run_gateway_step(
        ["openclaw", "gateway", "install", "--port", str(args.gateway_port)],
        env,
        args,
    )
    _run_gateway_step(["openclaw", "gateway", "restart"], env, args)
    if wait_gateway_ready(args) is False:
        raise SystemExit(
            f"OpenClaw Gateway port {args.gateway_port} did not listen "
            f"within {args.gateway_ready_timeout}s."
        )
    ensure_gateway_write_scope(args)


def print_summary(metadata, args):
    print("\nSelected Alibaba Cloud Model Studio plan:")
    print(f"  billing: {metadata['billing']}")
    print(f"  region: {metadata['region']}")
    print(f"  provider: {metadata['provider_id']}")
    print(f"  api: {metadata['api']}")
    print(f"  baseUrl: {_redact_url_userinfo(metadata['base_url'])}")
    print(f"  primary: {metadata['primary_model']}")
    print(f"  API key source: {metadata['api_key_url']}")
    print(f"  model catalog: {metadata['model_catalog_url']}")

    child_env = openclaw_env(args, base={})
    config_path = child_env[CONFIG_ENV_VAR]
    state_dir = child_env[STATE_DIR_ENV_VAR]
    default_config = _anchor_path(expand_config_path(DEFAULT_CONFIG_PATH))
    default_path = str(default_config)
    default_state_dir = str(default_config.parent)
    inherited_path = os.environ.get(CONFIG_ENV_VAR)
    inherited_state_dir = os.environ.get(STATE_DIR_ENV_VAR)
    inherited_home = os.environ.get(HOME_ENV_VAR)

    unset_vars = []
    set_vars = []
    if config_path != default_path or (inherited_path and inherited_path != config_path):
        set_vars.append((CONFIG_ENV_VAR, config_path))
    if (
        state_dir != default_state_dir
        or (inherited_state_dir and inherited_state_dir != state_dir)
        or inherited_home
    ):
        unset_vars.append(HOME_ENV_VAR)
        set_vars.append((STATE_DIR_ENV_VAR, state_dir))

    prefix = _shell_env_prefix(unset_vars, set_vars)

    # The gateway was just installed on the selected port, so copied
    # gateway checks must not inherit a stale endpoint from the shell:
    # pin the port and drop any URL override, mirroring
    # gateway_check_env(). With --skip-gateway the existing endpoint
    # stays in charge, so leave those commands untouched.
    if args.skip_gateway:
        gateway_prefix = prefix
    else:
        gateway_prefix = _shell_env_prefix(
            [*unset_vars, "OPENCLAW_GATEWAY_URL"],
            [*set_vars, ("OPENCLAW_GATEWAY_PORT", str(args.gateway_port))],
        )

    print("\nUseful checks:")
    if prefix:
        print("  # POSIX shell examples using the selected config and state directory.")
    print(f"  {prefix}openclaw models list")
    print(f'  {gateway_prefix}openclaw agent --message "hello" --agent main')
    print(f"  {gateway_prefix}openclaw gateway health")
    print(f"  {gateway_prefix}openclaw status")
    print("  # If agent output says EMBEDDED FALLBACK, rerun the installer or fix gateway.")
    print("\nFirst real task tip:")
    print(f"  {prefix}openclaw onboard --skip-bootstrap")
    print(
        "  # Run this if you want first real tasks to start without the "
        "BOOTSTRAP.md introduction flow interrupting them."
    )
    print(
        "  # You can still fill in or adjust IDENTITY.md, USER.md, and SOUL.md later "
        "under the OpenClaw workspace."
    )
    if args.dingtalk_client_id and args.dingtalk_client_secret:
        print(f"  {gateway_prefix}openclaw channels status --probe")


def positive_runtime_seconds(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def tcp_gateway_port(value: str) -> int:
    port = positive_runtime_seconds(value)
    if port > 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def parse_args():
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Install and configure OpenClaw non-interactively for Alibaba Cloud Model Studio."
    )

    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument(
        "--billing",
        default="payg",
        choices=sorted(BILLING_ALIASES),
        help="Alibaba Cloud Model Studio billing mode.",
    )
    parser.add_argument("--region", default="china")
    parser.add_argument("--provider-id", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--provider-api", default="anthropic-messages")
    parser.add_argument("--model-id", default="")
    parser.add_argument("--extra-model", action="append", default=[])

    parser.add_argument("--api-key", default="")
    parser.add_argument(
        "--api-key-env",
        default="",
        help="Read API key from the named environment variable.",
    )
    parser.add_argument("--bailian-api-key", default="")
    parser.add_argument("--qwen-api-key", default="")
    parser.add_argument("--modelstudio-api-key", default="")
    parser.add_argument("--dashscope-api-key", default="")

    parser.add_argument("--context-window", type=int, default=1_000_000)
    parser.add_argument("--max-tokens", type=int, default=65_536)
    parser.add_argument("--reasoning", action="store_true")
    parser.add_argument("--max-concurrent", type=int, default=4)
    parser.add_argument("--subagent-max-concurrent", type=int, default=8)
    parser.add_argument(
        "--gateway-auth-mode",
        default="none",
        choices=["none", "token", "keep"],
        help="Use none for local single-machine setup; use keep to preserve existing gateway.auth.",
    )
    parser.add_argument(
        "--skills-extra-dir",
        action="append",
        default=[],
        help="Append a directory to the configured skill directories (repeatable).",
    )

    parser.add_argument("--skip-install-openclaw", action="store_true")
    parser.add_argument("--force-install-openclaw", action="store_true")
    parser.add_argument("--no-install-node", action="store_true")
    parser.add_argument("--openclaw-package", default="openclaw@latest")
    parser.add_argument(
        "--npm-registry",
        default=os.environ.get("NPM_CONFIG_REGISTRY", "https://registry.npmmirror.com"),
    )
    parser.add_argument("--install-dingtalk-plugin", action="store_true")
    parser.add_argument("--skip-gateway", action="store_true")
    parser.add_argument("--gateway-port", type=tcp_gateway_port, default=18789)
    parser.add_argument("--gateway-command-timeout", type=positive_runtime_seconds, default=30)
    parser.add_argument("--gateway-ready-timeout", type=positive_runtime_seconds, default=30)
    parser.add_argument("--gateway-status-timeout", type=positive_runtime_seconds, default=8)
    parser.add_argument("--gateway-write-check-timeout", type=positive_runtime_seconds, default=60)
    parser.add_argument(
        "--skip-gateway-write-check",
        action="store_true",
        help="Skip the post-start local operator write-scope smoke test.",
    )
    parser.add_argument(
        "--gateway-log",
        default=str(Path("~/.openclaw/setup-gateway-start.log")),
    )
    parser.add_argument("--doctor-fix", action="store_true")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Preview the full flow without local changes. Model pre-flight "
            "still runs unless --skip-preflight is set."
        ),
    )
    parser.add_argument(
        "--precheck-only",
        action="store_true",
        help="Only check basic environment dependencies; do not require API keys or install anything.",
    )
    parser.add_argument(
        "--skip-tokenless",
        action="store_true",
        help="Do not install the tokenless OpenClaw plugin after OpenClaw installation.",
    )
    parser.add_argument(
        "--skip-preflight",
        action="store_true",
        help="Skip the model endpoint API check before writing config and starting Gateway.",
    )
    parser.add_argument(
        "--preflight-timeout",
        type=positive_runtime_seconds,
        default=20,
        help="Seconds to wait for the model endpoint pre-flight API call.",
    )

    parser.add_argument("--dingtalk-client-id", default="")
    parser.add_argument("--dingtalk-client-secret", default="")
    parser.add_argument("--dingtalk-robot-code", default="")
    parser.add_argument("--dingtalk-dm-policy", default="open")
    parser.add_argument("--dingtalk-group-policy", default="open")
    parser.add_argument("--dingtalk-message-type", default="markdown")

    args = parser.parse_args()

    if not 1 <= args.gateway_port <= 65535:
        parser.error(
            f"--gateway-port must be between 1 and 65535, got {args.gateway_port}"
        )
    if args.gateway_ready_timeout < 0:
        parser.error(
            "--gateway-ready-timeout must be 0 or greater, "
            f"got {args.gateway_ready_timeout}"
        )
    for flag, value in (
        ("--max-concurrent", args.max_concurrent),
        ("--subagent-max-concurrent", args.subagent_max_concurrent),
        ("--gateway-command-timeout", args.gateway_command_timeout),
        ("--gateway-status-timeout", args.gateway_status_timeout),
        ("--gateway-write-check-timeout", args.gateway_write_check_timeout),
        ("--preflight-timeout", args.preflight_timeout),
    ):
        if value <= 0:
            parser.error(f"{flag} must be a positive integer, got {value}")

    package = args.openclaw_package.strip()
    if not package:
        parser.error("--openclaw-package must not be empty or whitespace-only")
    if package.startswith("-"):
        parser.error("--openclaw-package must not start with '-'")
    if any(ch.isspace() or _is_control_char(ch) for ch in package):
        parser.error("--openclaw-package must not contain whitespace or control characters")
    args.openclaw_package = package

    path_options = [("--gateway-log", args.gateway_log)]
    path_options.extend(("--skills-extra-dir", item) for item in args.skills_extra_dir)
    for flag, value in path_options:
        if _has_path_control_chars(value):
            parser.error(f"{flag} must not contain control characters")

    return args


def _install_signal_handlers():
    """Turn HUP/TERM into SystemExit so staging cleanup finally blocks run."""
    def _terminate(signum, _frame):
        signal.signal(signum, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for name in ("SIGHUP", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _terminate)
        except (OSError, ValueError):
            pass


def main():
    harden_output_streams()
    args = parse_args()
    config_path = resolved_config_path(args)

    dependency_precheck(args)
    if args.precheck_only:
        print_api_key_guidance(args)
        return

    config, metadata = build_config(args)
    preflight_model_call(args, metadata)

    if not args.skip_install_openclaw:
        install_openclaw(args)
        install_tokenless_plugin(args)

    try:
        apply_config(config, config_path, dry_run=args.dry_run)
    except OSError as exc:
        raise SystemExit(
            f"Cannot write OpenClaw config {config_path}: {exc}. "
            "Fix the path or permissions, then rerun the installer."
        ) from exc

    if args.install_dingtalk_plugin:
        install_dingtalk_plugin(args)

    if not args.skip_gateway:
        start_gateway(args)

    print_summary(metadata, args)


def _silence_stdout() -> None:
    """Point fd 1 at devnull so the shutdown flush cannot raise again."""
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        # When fd 1 was already closed, os.open() returns fd 1 itself;
        # dup2/close would close it again and the shutdown flush of the
        # buffered output would fail with exit status 120.
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    _silence_stdout()
    return 1


def _run_cli() -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        main()
    except BrokenPipeError as error:
        return _report_stdout_failure("installer output", error)
    except SystemExit as error:
        if error.code not in (None, 0):
            # Keep the original message and status, but do not let buffered
            # stdout that can no longer flush turn the exit status into 120.
            try:
                sys.stdout.flush()
            except (AttributeError, OSError, ValueError):
                _silence_stdout()
            raise
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("installer output", error)
    return 0


if __name__ == "__main__":
    _install_signal_handlers()
    try:
        code = _run_cli()
    except subprocess.CalledProcessError as exc:
        print(f"Command failed with exit code {exc.returncode}: {exc.cmd}", file=sys.stderr)
        raise SystemExit(exc.returncode)
    raise SystemExit(code)
