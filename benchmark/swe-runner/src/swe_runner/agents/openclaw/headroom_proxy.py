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

"""Proxy-side observation of Headroom compression for a single OpenClaw run.

Headroom does its work in a separate proxy process, so the only place its effect
is observable is that proxy's own counters. Everything on the agent side --
config entries, an installed extension, a held context-engine slot -- proves at
most that the arm was *configured*; a misrouted base URL leaves all of those
true while the arm silently degrades to a second baseline. That failure happened
three times before the counters were consulted, which is why activation is
gated on this module rather than on agent-side state alone.

Attribution is per-instance only when instances run sequentially (``--workers
1``): the counters are process-global, so a concurrent run interleaves other
instances into the same delta. Callers running concurrently must treat the delta
as arm-level.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import urllib.parse
import urllib.request
from pathlib import Path

from swe_runner.agents.openclaw.evidence_probes import safe_is_file
from swe_runner.common.dataset_json import loads_unique_json
from swe_runner.common.path_validation import has_control_chars, resolve_file_path

logger = logging.getLogger(__name__)

_HEADROOM_PLUGIN_ID = "headroom"
_STATS_TIMEOUT_SECONDS = 5.0
_STDLIB_URLOPEN = urllib.request.urlopen

# /stats paths pinned against a live proxy (headroom 0.42.x). The CLI help for
# --log-file suggests tokens_before/tokens_after names that the payload does not
# use, so every field read here is one that was observed, not one that was
# documented.
_TOTAL_REQUESTS_PATH = ("requests", "total")
_COMPRESSED_REQUESTS_PATH = ("summary", "compression", "requests_compressed")
_TOKENS_REMOVED_PATH = ("summary", "compression", "total_tokens_removed")
_TOKENS_BEFORE_PATH = ("summary", "compression", "total_tokens_before_with_cli_filtering")


def _validate_http_proxy_url(raw_url: object) -> tuple[str | None, str | None]:
    """Validate and normalize an HTTP(S) proxy base URL before opening it."""
    if not isinstance(raw_url, str):
        return None, "proxy_url must be a string"
    if has_control_chars(raw_url):
        return None, "proxy_url contains whitespace or control characters"
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return None, "proxy_url must not be empty"
    if any(ch.isspace() for ch in cleaned):
        return None, "proxy_url contains whitespace or control characters"

    try:
        parsed = urllib.parse.urlsplit(cleaned)
        hostname = parsed.hostname
        # Older Python 3.12 releases accept trailing text after an IPv6 literal.
        if parsed.netloc.startswith("["):
            suffix = parsed.netloc.partition("]")[2]
            if suffix and not suffix.startswith(":"):
                return None, "proxy_url is not a valid URL"
    except ValueError:
        return None, "proxy_url is not a valid URL"
    if parsed.scheme.lower() not in {"http", "https"}:
        return None, f"unsupported proxy_url scheme: {parsed.scheme or '<missing>'}"
    if not hostname:
        return None, "proxy_url must include a host"
    if parsed.username is not None or parsed.password is not None:
        return None, "proxy_url must not include embedded credentials"
    if "?" in cleaned or "#" in cleaned or parsed.query or parsed.fragment:
        return None, "proxy_url must not include query parameters or fragments"
    try:
        port = parsed.port
    except ValueError:
        return None, "proxy_url contains an invalid port"
    if port is not None and port == 0:
        return None, "proxy_url contains an invalid port"
    return cleaned, None


def _is_loopback_host(hostname: str) -> bool:
    lowered = hostname.lower().removesuffix(".")
    if lowered == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _canonicalize_proxy_url(raw_url: object) -> str | None:
    """Return a canonical identity string for an HTTP(S) proxy base URL."""
    normalized, _ = _validate_http_proxy_url(raw_url)
    if normalized is None:
        return None
    parsed = urllib.parse.urlsplit(normalized)
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname
    if hostname is None:
        return None
    host_part, sep, zone_part = hostname.partition("%")
    raw_host = f"{host_part.lower()}{sep}{zone_part}"
    try:
        addr = ipaddress.ip_address(raw_host)
    except ValueError:
        if sep:
            return None
        host = raw_host.removesuffix(".")
        if not host or host.endswith("."):
            return None
        if host != raw_host:
            if host.rsplit(".", 1)[-1].isdigit():
                return None
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                return None
        # RFC 6761 reserves `localhost` / `localhost.` as the same loopback host,
        # whereas ordinary DNS names depend on search domains unless rooted with
        # a trailing `.`. Keep the absolute-name marker distinct in attribution.
        canonical_host = "localhost" if host == "localhost" else raw_host
    else:
        canonical_host = f"[{addr.compressed}]" if isinstance(addr, ipaddress.IPv6Address) else str(addr)
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    path = parsed.path.rstrip("/")
    return f"{scheme}://{canonical_host}:{effective_port}{path}"


def resolve_proxy_url(config_path: Path | str) -> str | None:
    """Return the Headroom proxy URL declared in a per-instance OpenClaw config.

    Read from the plugin entry rather than from a runner flag so the probe can
    never disagree with the proxy the arm was actually pointed at.
    """
    resolved_config_path = resolve_file_path(config_path, label="config_path")
    if not safe_is_file(resolved_config_path):
        return None
    try:
        config = loads_unique_json(resolved_config_path.read_text(encoding="utf-8-sig"), source=str(resolved_config_path), decoder=json.loads)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(config, dict):
        return None

    plugins = config.get("plugins")
    entries = plugins.get("entries") if isinstance(plugins, dict) else None
    entry = entries.get(_HEADROOM_PLUGIN_ID) if isinstance(entries, dict) else None
    entry_config = entry.get("config") if isinstance(entry, dict) else None
    proxy_url = entry_config.get("proxyUrl") if isinstance(entry_config, dict) else None
    normalized, _ = _validate_http_proxy_url(proxy_url)
    return normalized


def _dig(payload: object, path: tuple[str, ...]) -> int | None:
    current = payload
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, int) and not isinstance(current, bool) else None


def fetch_proxy_counters(proxy_url: str) -> dict[str, object]:
    """Snapshot the counters needed to prove compression happened.

    Returns a snapshot that always records ``reachable``; an unreachable proxy is
    reported rather than raised so a probe failure cannot fail the run itself,
    while still being visible as missing activation evidence.
    """
    snapshot: dict[str, object] = {
        "proxy_url": proxy_url,
        "reachable": False,
        "error": None,
        "requests_total": None,
        "requests_compressed": None,
        "tokens_removed": None,
        "tokens_before": None,
    }
    normalized_url, url_error = _validate_http_proxy_url(proxy_url)
    if normalized_url is None:
        snapshot["error"] = f"ValueError: {url_error}"
        return snapshot

    url = f"{normalized_url}/stats"
    hostname = urllib.parse.urlsplit(normalized_url).hostname or ""
    try:
        if _is_loopback_host(hostname) and urllib.request.urlopen is _STDLIB_URLOPEN:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            response_cm = opener.open(url, timeout=_STATS_TIMEOUT_SECONDS)
        else:
            response_cm = urllib.request.urlopen(url, timeout=_STATS_TIMEOUT_SECONDS)  # noqa: S310
        with response_cm as response:
            status = getattr(response, "status", None)
            if isinstance(status, int) and not isinstance(status, bool) and not (200 <= status < 300):
                snapshot["error"] = f"HTTPError: HTTP {status}"
                return snapshot
            payload = loads_unique_json(response.read().decode("utf-8-sig"), source="proxy stats", decoder=json.loads)
    except (http.client.HTTPException, OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
        snapshot["error"] = f"{type(exc).__name__}: {exc}"
        return snapshot

    if not isinstance(payload, dict):
        snapshot["error"] = f"ValueError: expected JSON object from proxy stats, got {type(payload).__name__}"
        return snapshot

    snapshot["reachable"] = True
    snapshot["requests_total"] = _dig(payload, _TOTAL_REQUESTS_PATH)
    snapshot["requests_compressed"] = _dig(payload, _COMPRESSED_REQUESTS_PATH)
    snapshot["tokens_removed"] = _dig(payload, _TOKENS_REMOVED_PATH)
    snapshot["tokens_before"] = _dig(payload, _TOKENS_BEFORE_PATH)
    return snapshot


def _delta(before: dict[str, object], after: dict[str, object], key: str) -> int | None:
    lhs = after.get(key)
    rhs = before.get(key)
    if not isinstance(lhs, int) or isinstance(lhs, bool) or not isinstance(rhs, int) or isinstance(rhs, bool):
        return None
    return lhs - rhs


def _is_negative_counter(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value < 0


def proxy_compression_delta(
    before: dict[str, object] | None,
    after: dict[str, object] | None,
) -> dict[str, object]:
    """Diff two counter snapshots taken around one agent invocation.

    ``traffic_observed`` and ``compression_observed`` are separated because they
    fail for opposite reasons: no traffic means the arm never reached the proxy,
    whereas traffic without compression means routing worked and compression did
    not. Collapsing them into one boolean is what let a misrouted arm read as a
    plain "no compression" result.
    """
    summary: dict[str, object] = {
        "before": before,
        "after": after,
        "requests_total": None,
        "requests_compressed": None,
        "tokens_removed": None,
        "tokens_before": None,
        "traffic_observed": False,
        "compression_observed": False,
    }
    if not isinstance(before, dict) or not isinstance(after, dict):
        return summary
    if before.get("reachable") is not True or after.get("reachable") is not True:
        return summary

    # Reject snapshots collected from different (or invalid/asymmetric) proxy
    # endpoints so counters from two separate proxies never produce a fake delta.
    # Legacy callers that omit proxy_url from both snapshots remain supported.
    if "proxy_url" in before or "proxy_url" in after:
        before_canonical = _canonicalize_proxy_url(before.get("proxy_url"))
        after_canonical = _canonicalize_proxy_url(after.get("proxy_url"))
        if before_canonical is None or after_canonical is None or before_canonical != after_canonical:
            return summary

    for key in ("requests_total", "requests_compressed", "tokens_removed", "tokens_before"):
        summary[key] = _delta(before, after, key)

    total = summary["requests_total"]
    compressed = summary["requests_compressed"]
    # A negative delta on any monotonic counter means the proxy restarted
    # mid-instance and its counters reset; that is not evidence of anything,
    # so it must not read as success even if total requests later surpassed the
    # pre-restart count.
    counter_reset = any(
        _is_negative_counter(summary[key])
        or _is_negative_counter(before.get(key))
        or _is_negative_counter(after.get(key))
        for key in ("requests_total", "requests_compressed", "tokens_removed", "tokens_before")
    )
    traffic_observed = (not counter_reset) and isinstance(total, int) and not isinstance(total, bool) and total > 0
    compression_observed = (
        traffic_observed
        and isinstance(total, int)
        and isinstance(compressed, int)
        and not isinstance(compressed, bool)
        and 0 < compressed <= total
    )
    summary["traffic_observed"] = traffic_observed
    summary["compression_observed"] = compression_observed
    return summary
