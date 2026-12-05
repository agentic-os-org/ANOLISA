#!/usr/bin/env python3
"""Deterministic, read-only-first operational diagnostics for Nginx instances.

Zero third-party dependencies (Python 3 standard library only). Supports
custom binary and config overrides (--nginx-bin, --conf, --error-log,
--access-log, --cert) for containers, OpenResty/Tengine installs, and
deterministic testing.
"""

import argparse
import collections
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_WARN = 3

MAX_LOG_LINES = 10000
MAX_READ_BYTES = 16 * 1024 * 1024
DEFAULT_LOG_LINES = 500
DEFAULT_WARN_DAYS = 30
DEFAULT_TIMEOUT = 15

VERSION_LINE_RE = re.compile(r"^(nginx|openresty|tengine)\s+version:\s*(.+)$", re.IGNORECASE)
SYSTEMD_UNAVAILABLE_RE = re.compile(
    r"system has not been booted with systemd|failed to connect to (?:system scope )?bus|failed to get d-bus connection",
    re.IGNORECASE,
)
ERROR_SEVERITY_RE = re.compile(r"\[(debug|info|notice|warn|error|crit|alert|emerg)\]")


def _has_ordered(haystack: str, first: str, second: str) -> bool:
    idx = haystack.find(first)
    return idx != -1 and haystack.find(second, idx + len(first)) != -1


ERROR_SIGNATURES: Sequence[Tuple[str, Callable[[str], bool]]] = (
    ("upstream_timeout", lambda ln: "upstream timed out" in ln),
    ("upstream_connect_refused", lambda ln: _has_ordered(ln, "connect() failed ", "connection refused") or "no live upstreams" in ln),
    ("upstream_premature_close", lambda ln: "upstream prematurely closed connection" in ln),
    ("worker_connections_exhausted", lambda ln: "worker_connections are not enough" in ln),
    ("too_many_open_files", lambda ln: "too many open files" in ln or _has_ordered(ln, "open() ", " failed (24:")),
    ("ssl_handshake_error", lambda ln: "ssl_do_handshake() failed" in ln or "ssl_read() failed" in ln or 'no "ssl_certificate"' in ln),
    ("permission_denied", lambda ln: "permission denied" in ln or "failed (13:" in ln),
    ("client_body_too_large", lambda ln: "client intended to send too large body" in ln),
)
ACCESS_LOG_RE = re.compile(
    r'"(?P<method>[A-Z]+)\s+(?P<path>\S+)(?:\s+HTTP/[0-9.]+)?"\s+(?P<status>[0-9]{3})\b'
)
NOTABLE_STATUSES = ("429", "499", "500", "502", "503", "504")
_ERR_LOG_QUOTED_URI_RE = re.compile(r'(?i)(\b(?:request|referrer|upstream):\s*")([^"]*)(")')
_ERR_LOG_URI_QUERY_RE = re.compile(r"\?[^\s\"]*")
_ERR_LOG_QUOTED_OR_TOKEN = (
    r'(?:"(?:\\.|[^"\\])*(?:"|$)|\'(?:\\.|[^\'\\])*(?:\'|$)|[^\s"\',;]+)'
)
_ERR_LOG_COOKIE_ATOM = (
    r'(?:"(?:\\.|[^"\\])*(?:"|$)|\'(?:\\.|[^\'\\])*(?:\'|$)|[^\s"\';,])'
)
_ERR_LOG_AUTH_RE = re.compile(
    rf'(?i)\b(authorization\s*:\s*(?:(?:bearer|basic|token)\s+)?){_ERR_LOG_QUOTED_OR_TOKEN}'
)
_ERR_LOG_COOKIE_RE = re.compile(
    rf'(?i)\b((?:set-)?cookie\s*:\s*)(?:{_ERR_LOG_COOKIE_ATOM})+(?:\s*;\s*(?:{_ERR_LOG_COOKIE_ATOM})+)*'
)
_ERR_LOG_SECRET_KV_RE = re.compile(
    r'(?i)(\b(?:access_token|refresh_token|id_token|token|code|secret|client_secret|password|passwd|api_key|apikey)\s*[=:]\s*)'
    r'(?:"[^"]*"|\'[^\']*\'|[^\s&"\',;]+)'
)


def _validate_non_empty(value: str, flag_name: str) -> str:
    if not value or "\x00" in value:
        raise ValueError(f"{flag_name} must be non-empty without NUL bytes")
    return value


def resolve_binary(binary: str) -> Optional[str]:
    """Resolve an executable path safely without invoking a shell."""
    if not binary or "\x00" in binary:
        return None
    if os.path.sep in binary or (os.path.altsep and os.path.altsep in binary):
        path = Path(binary)
        return str(path) if (path.is_file() and os.access(path, os.X_OK)) else None
    return shutil.which(binary)


def run_cmd(argv: Sequence[str], timeout: int = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """Run an external command safely with list argv and bounded timeout."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False, env=env
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", errors="replace"),
            "stderr": proc.stderr.decode("utf-8", errors="replace"),
            "timed_out": False,
            "error": None,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": -1, "stdout": "", "stderr": "", "timed_out": True,
                "error": f"command timed out after {timeout}s"}
    except OSError as exc:
        return {"ok": False, "exit_code": -1, "stdout": "", "stderr": "", "timed_out": False,
                "error": str(exc)}


def parse_nginx_v(text: str) -> Dict[str, Any]:
    """Parse `nginx -V` output (Nginx/OpenResty/Tengine) with shlex quoting."""
    info: Dict[str, Any] = {
        "version": None, "prefix": None, "conf_path": None,
        "error_log_path": None, "http_log_path": None, "pid_path": None,
        "module_count": 0, "modules": [],
    }
    flag_map = {
        "--prefix=": "prefix", "--conf-path=": "conf_path",
        "--error-log-path=": "error_log_path", "--http-log-path=": "http_log_path",
        "--pid-path=": "pid_path",
    }
    for line in text.splitlines():
        stripped = line.strip()
        vm = VERSION_LINE_RE.match(stripped)
        if vm:
            info["version"] = vm.group(2).strip()
        elif stripped.lower().startswith("configure arguments:"):
            args_str = stripped.split(":", 1)[1].strip()
            try:
                tokens = shlex.split(args_str)
            except ValueError:
                tokens = args_str.split()
            for tok in tokens:
                for prefix_flag, key in flag_map.items():
                    if tok.startswith(prefix_flag):
                        info[key] = tok.split("=", 1)[1]
                        break
                else:
                    flag_name = tok.split("=", 1)[0]
                    if flag_name in ("--add-module", "--add-dynamic-module") or (
                        flag_name.startswith("--with-")
                        and "_module" in flag_name
                        and flag_name not in ("--with-cc-opt", "--with-ld-opt")
                    ):
                        info["modules"].append(tok)
    info["module_count"] = len(info["modules"])
    return info


def nginx_base_argv(resolved_nginx: str, conf: Optional[str]) -> List[str]:
    return [resolved_nginx, "-c", conf] if conf else [resolved_nginx]


def do_config_check(nginx_bin: str, conf: Optional[str], timeout: int) -> Tuple[int, Dict[str, Any]]:
    resolved = resolve_binary(nginx_bin)
    if not resolved:
        return EXIT_FAIL, {
            "ok": False, "nginx_available": False, "nginx_bin": nginx_bin,
            "conf": conf, "error": f"nginx binary not found or not executable: {nginx_bin}",
        }
    res = run_cmd(nginx_base_argv(resolved, conf) + ["-t"], timeout=timeout)
    combined = (res["stdout"] + "\n" + res["stderr"]).strip()
    warnings = [ln.strip() for ln in combined.splitlines() if "[warn]" in ln.lower()]
    payload: Dict[str, Any] = {
        "ok": res["ok"], "nginx_available": True, "nginx_bin": resolved,
        "conf": conf, "exit_code": res["exit_code"], "warnings": warnings, "output": combined,
    }
    if res["error"]:
        payload["error"] = res["error"]
    return (EXIT_OK if res["ok"] else EXIT_FAIL), payload


def do_status(
    nginx_bin: str, systemctl_bin: str, service: str, conf: Optional[str], timeout: int
) -> Tuple[int, Dict[str, Any]]:
    resolved_nginx = resolve_binary(nginx_bin)
    if not resolved_nginx:
        return EXIT_FAIL, {
            "ok": False, "nginx_available": False, "nginx_bin": nginx_bin,
            "error": f"nginx binary not found or not executable: {nginx_bin}",
        }
    v_res = run_cmd([resolved_nginx, "-V"], timeout=timeout)
    build_info = parse_nginx_v((v_res["stdout"] + "\n" + v_res["stderr"]).strip())

    resolved_sc = resolve_binary(systemctl_bin)
    if resolved_sc:
        sc_res = run_cmd([resolved_sc, "is-active", "--", service], timeout=timeout)
        combined_sc = (sc_res["stdout"] + "\n" + sc_res["stderr"]).strip()
        if SYSTEMD_UNAVAILABLE_RE.search(combined_sc):
            systemd_info: Dict[str, Any] = {
                "available": False, "service": service, "active": None, "state": "unavailable"
            }
        else:
            state_str = sc_res["stdout"].strip() or sc_res["stderr"].strip() or "unknown"
            systemd_info = {
                "available": True, "service": service,
                "active": sc_res["ok"] and state_str == "active", "state": state_str,
            }
    else:
        systemd_info = {"available": False, "service": service, "active": None, "state": "unavailable"}

    cfg_code, cfg_info = do_config_check(resolved_nginx, conf, timeout)
    service_ok = (not systemd_info["available"]) or bool(systemd_info["active"])
    overall_ok = v_res["ok"] and (cfg_code == EXIT_OK) and service_ok

    return (EXIT_OK if overall_ok else EXIT_FAIL), {
        "ok": overall_ok, "nginx_available": True, "nginx_bin": resolved_nginx,
        "build": build_info, "systemd": systemd_info, "config_check": cfg_info,
    }


def _match_lua_long_open(text: str, pos: int) -> Optional[int]:
    """Return Lua long bracket '=' count if text[pos:] starts with '[=*['."""
    n = len(text)
    if pos >= n or text[pos] != "[":
        return None
    j = pos + 1
    while j < n and text[j] == "=":
        j += 1
    if j < n and text[j] == "[":
        return j - pos - 1
    return None


def _tokenize_nginx_config(text: str) -> List[str]:
    """Tokenize Nginx config; resilient to ${var}, mid-word #/quotes, and *_by_lua_block."""
    tokens: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    in_comment = False
    in_var = False
    i = 0
    n = len(text)

    def flush() -> None:
        if buf:
            tokens.append("".join(buf))
            buf.clear()

    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
            i += 1
            continue
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if in_var:
            if ch == "}":
                buf.append(ch)
                in_var = False
                i += 1
                continue
            if ch in ";\n\r\t ":
                in_var = False
            else:
                buf.append(ch)
                i += 1
                continue

        if ch == "#" and not buf:
            in_comment = True
            i += 1
            continue
        if ch in ("'", '"') and not buf:
            quote = ch
            i += 1
            continue
        if ch == "{" and buf and buf[-1] == "$":
            buf.append(ch)
            in_var = True
            i += 1
            continue
        if ch in "{};":
            flush()
            if ch == "{" and tokens and tokens[-1].endswith("_by_lua_block"):
                depth, lq = 1, None
                i += 1
                while i < n and depth > 0:
                    c2 = text[i]
                    if lq:
                        if c2 == "\\" and i + 1 < n:
                            i += 2
                            continue
                        if c2 == lq:
                            lq = None
                        i += 1
                        continue
                    if c2 in ("'", '"'):
                        lq = c2
                        i += 1
                        continue
                    if c2 == "-" and i + 1 < n and text[i + 1] == "-":
                        eq = _match_lua_long_open(text, i + 2)
                        if eq is not None:
                            close_pat = "]" + ("=" * eq) + "]"
                            end_idx = text.find(close_pat, i + 4 + eq)
                            i = n if end_idx == -1 else end_idx + len(close_pat)
                        else:
                            nl = text.find("\n", i + 2)
                            i = n if nl == -1 else nl + 1
                        continue
                    if c2 == "[":
                        eq = _match_lua_long_open(text, i)
                        if eq is not None:
                            close_pat = "]" + ("=" * eq) + "]"
                            end_idx = text.find(close_pat, i + 2 + eq)
                            i = n if end_idx == -1 else end_idx + len(close_pat)
                            continue
                    if c2 == "{":
                        depth += 1
                    elif c2 == "}":
                        depth -= 1
                    i += 1
                tokens.append(";")
                continue
            tokens.append(ch)
            i += 1
            continue
        if ch.isspace():
            flush()
            i += 1
            continue
        buf.append(ch)
        i += 1
    flush()
    return tokens


def parse_nginx_config_text(text: str) -> Dict[str, Any]:
    """Extract upstreams, servers, include directives, and public ssl_certificate paths.

    Never reads or exposes ssl_certificate_key file contents.
    """
    tokens = _tokenize_nginx_config(text)
    upstreams: List[Dict[str, Any]] = []
    servers: List[Dict[str, Any]] = []
    includes: List[str] = []
    ssl_certs: List[str] = []
    seen_certs = set()
    stack: List[Tuple[str, Optional[Dict[str, Any]]]] = []
    stmt: List[str] = []

    def ctx(kind: str) -> Optional[Dict[str, Any]]:
        for btype, state in reversed(stack):
            if btype == kind:
                return state
        return None

    for tok in tokens:
        if tok == "{":
            if stmt and stmt[0] == "upstream" and len(stmt) >= 2:
                entry: Dict[str, Any] = {"name": stmt[1], "servers": [], "keepalive": None}
                upstreams.append(entry)
                stack.append(("upstream", entry))
            elif stmt and stmt[0] == "server":
                entry = {"listen": [], "server_name": [], "proxy_pass": [],
                         "ssl_certificate": [], "has_ssl_key": False}
                servers.append(entry)
                stack.append(("server", entry))
            else:
                stack.append((stmt[0] if stmt else "anonymous", None))
            stmt = []
        elif tok == "}":
            if stack:
                stack.pop()
            stmt = []
        elif tok == ";":
            if stmt:
                directive, args = stmt[0], stmt[1:]
                up_ctx, srv_ctx = ctx("upstream"), ctx("server")
                if directive == "include" and args:
                    includes.append(args[0])
                if up_ctx is not None:
                    if directive == "server" and args:
                        params = args[1:]
                        up_ctx["servers"].append({
                            "address": args[0], "params": params,
                            "backup": "backup" in params, "down": "down" in params,
                        })
                    elif directive == "keepalive" and args:
                        up_ctx["keepalive"] = args[0]
                if srv_ctx is not None:
                    if directive == "listen" and args:
                        srv_ctx["listen"].append(" ".join(args))
                    elif directive == "server_name" and args:
                        srv_ctx["server_name"].extend(args)
                    elif directive == "proxy_pass" and args:
                        srv_ctx["proxy_pass"].append(args[0])
                    elif directive == "ssl_certificate" and args and args[0] not in srv_ctx["ssl_certificate"]:
                        srv_ctx["ssl_certificate"].append(args[0])
                    elif directive == "ssl_certificate_key" and args:
                        srv_ctx["has_ssl_key"] = True
                if directive == "ssl_certificate" and args and args[0] not in seen_certs:
                    seen_certs.add(args[0])
                    ssl_certs.append(args[0])
            stmt = []
        else:
            stmt.append(tok)

    return {"upstreams": upstreams, "servers": servers,
            "ssl_certificates": ssl_certs, "includes": includes}


def load_effective_config(
    nginx_bin: str, conf: Optional[str], parse_conf: bool, timeout: int
) -> Tuple[bool, str, str, Optional[str]]:
    """Return (ok, source_label, config_text, error_message)."""
    if parse_conf:
        if not conf:
            return False, "file", "", "--parse-conf requires --conf PATH"
        conf_path = Path(conf)
        if not conf_path.is_file():
            return False, "file", "", f"config file not found: {conf}"
        try:
            if conf_path.stat().st_size > MAX_READ_BYTES:
                return False, f"file:{conf}", "", f"config file exceeds {MAX_READ_BYTES} bytes limit: {conf}"
            text = conf_path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            return False, f"file:{conf}", "", f"failed to read config file {conf}: {exc}"
        return True, f"file:{conf}", text, None

    resolved = resolve_binary(nginx_bin)
    if not resolved:
        return False, "nginx -T", "", f"nginx binary not found or not executable: {nginx_bin}"
    res = run_cmd(nginx_base_argv(resolved, conf) + ["-T"], timeout=timeout)
    if not res["ok"]:
        err = res["error"] or res["stderr"].strip() or f"nginx -T exited {res['exit_code']}"
        return False, "nginx -T", "", err
    return True, "nginx -T", res["stdout"], None


def do_upstreams(
    nginx_bin: str, conf: Optional[str], parse_conf: bool, timeout: int
) -> Tuple[int, Dict[str, Any]]:
    ok, source, text, err = load_effective_config(nginx_bin, conf, parse_conf, timeout)
    if not ok:
        return EXIT_FAIL, {"ok": False, "source": source, "error": err}
    parsed = parse_nginx_config_text(text)
    warnings: List[str] = []
    if parse_conf and parsed["includes"]:
        warnings.append(
            "offline --parse-conf does not expand include directives: "
            + ", ".join(parsed["includes"][:10])
        )
    return EXIT_OK, {
        "ok": True, "source": source,
        "upstream_count": len(parsed["upstreams"]), "server_count": len(parsed["servers"]),
        "upstreams": parsed["upstreams"], "servers": parsed["servers"],
        "ssl_certificates": parsed["ssl_certificates"], "warnings": warnings,
    }


def read_tail_lines(path: Path, max_lines: int) -> List[str]:
    """Read at most `max_lines` from EOF in O(N) chunks with a 16 MiB cap."""
    if max_lines <= 0:
        return []
    chunk_size = 8192
    chunks: List[bytes] = []
    total_bytes = 0
    newlines = 0
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        if pos == 0:
            return []
        while pos > 0 and newlines <= max_lines and total_bytes < MAX_READ_BYTES:
            step = min(chunk_size, pos, MAX_READ_BYTES - total_bytes)
            pos -= step
            handle.seek(pos)
            chunk = handle.read(step)
            chunks.append(chunk)
            total_bytes += len(chunk)
            newlines += chunk.count(b"\n")
    buffer = b"".join(reversed(chunks))
    text = buffer.decode("utf-8", errors="replace")
    if text.endswith("\n"):
        text = text[:-1]
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    return lines[-max_lines:]


def redact_error_log_line(line: str) -> str:
    """Strip query strings in logged URIs and redact auth/cookie/token secrets."""
    line = _ERR_LOG_QUOTED_URI_RE.sub(
        lambda m: m.group(1) + _ERR_LOG_URI_QUERY_RE.sub("", m.group(2)) + m.group(3),
        line,
    )
    line = _ERR_LOG_AUTH_RE.sub(r"\1[REDACTED]", line)
    line = _ERR_LOG_COOKIE_RE.sub(r"\1[REDACTED]", line)
    line = _ERR_LOG_SECRET_KV_RE.sub(r"\1[REDACTED]", line)
    return line


def analyze_error_log(path_str: str, lines_limit: int, max_samples: int) -> Tuple[bool, Dict[str, Any]]:
    path = Path(path_str)
    if not path.is_file():
        return False, {"ok": False, "path": path_str, "error": f"error log not found: {path_str}"}
    try:
        lines = read_tail_lines(path, lines_limit)
    except OSError as exc:
        return False, {"ok": False, "path": path_str, "error": f"unable to read error log {path_str}: {exc}"}

    severities: collections.Counter = collections.Counter()
    categories: collections.Counter = collections.Counter()
    samples: List[str] = []
    for line in lines:
        sm = ERROR_SEVERITY_RE.search(line)
        sev = sm.group(1) if sm else None
        if sev:
            severities[sev] += 1
        lower_line = line.lower()
        matched = False
        for sig_name, sig_fn in ERROR_SIGNATURES:
            if sig_fn(lower_line):
                categories[sig_name] += 1
                matched = True
        if (sev in ("emerg", "alert", "crit", "error") or matched) and len(samples) < max_samples:
            samples.append(redact_error_log_line(line)[:300])
    return True, {
        "ok": True, "path": path_str, "lines_inspected": len(lines),
        "severity_counts": dict(severities), "categories": dict(categories), "samples": samples,
    }


def analyze_access_log(path_str: str, lines_limit: int, top_n: int = 10) -> Tuple[bool, Dict[str, Any]]:
    path = Path(path_str)
    if not path.is_file():
        return False, {"ok": False, "path": path_str, "error": f"access log not found: {path_str}"}
    try:
        lines = read_tail_lines(path, lines_limit)
    except OSError as exc:
        return False, {"ok": False, "path": path_str, "error": f"unable to read access log {path_str}: {exc}"}

    classes: collections.Counter = collections.Counter()
    notable: collections.Counter = collections.Counter()
    failing: collections.Counter = collections.Counter()
    parsed = unparsed = 0
    for line in lines:
        m = ACCESS_LOG_RE.search(line)
        if not m:
            if line.strip():
                unparsed += 1
            continue
        parsed += 1
        status = m.group("status")
        req_path = m.group("path").split("?", 1)[0]
        classes[f"{status[0]}xx" if status[0] in "12345" else "other"] += 1
        if status in NOTABLE_STATUSES:
            notable[status] += 1
        if status.startswith("5") or status == "499":
            failing[(status, req_path)] += 1

    rate_5xx = round((classes.get("5xx", 0) / parsed) * 100.0, 2) if parsed else 0.0
    return True, {
        "ok": True, "path": path_str, "lines_inspected": len(lines),
        "parsed_requests": parsed, "unparsed_lines": unparsed,
        "status_classes": dict(classes), "notable_statuses": dict(notable),
        "error_5xx_rate_percent": rate_5xx,
        "top_failing_paths": [
            {"status": st, "path": p, "count": cnt} for (st, p), cnt in failing.most_common(top_n)
        ],
    }


def do_logs(
    error_log: Optional[str], access_log: Optional[str], lines_limit: int, max_samples: int
) -> Tuple[int, Dict[str, Any]]:
    if not error_log and not access_log:
        return EXIT_USAGE, {"ok": False, "error": "logs requires at least one of --error-log or --access-log"}
    ok = True
    payload: Dict[str, Any] = {"ok": True, "lines_limit": lines_limit}
    if error_log:
        e_ok, payload["error_log"] = analyze_error_log(error_log, lines_limit, max_samples)
        ok = ok and e_ok
    if access_log:
        a_ok, payload["access_log"] = analyze_access_log(access_log, lines_limit)
        ok = ok and a_ok
    payload["ok"] = ok
    return (EXIT_OK if ok else EXIT_FAIL), payload


def _is_dynamic_cert(cert_path: str) -> bool:
    return "$" in cert_path or cert_path.startswith(("data:", "engine:"))


def _cert_base_dirs(
    nginx_bin: str, conf: Optional[str], parse_conf: bool, timeout: int,
    build_info: Optional[Dict[str, Any]] = None,
) -> List[Path]:
    dirs: List[Path] = []
    if conf:
        conf_path = Path(conf)
        dirs.append(conf_path.parent)
        dirs.append(conf_path.resolve().parent)
    if build_info is None and not parse_conf:
        resolved = resolve_binary(nginx_bin)
        if resolved:
            v_res = run_cmd([resolved, "-V"], timeout=timeout)
            if v_res["ok"]:
                build_info = parse_nginx_v((v_res["stdout"] + "\n" + v_res["stderr"]).strip())
    if build_info:
        if build_info.get("conf_path"):
            dirs.append(Path(build_info["conf_path"]).parent)
        if build_info.get("prefix"):
            dirs.append(Path(build_info["prefix"]))
    return list(dict.fromkeys(dirs))


def _resolve_cert_path(cert_path: str, base_dirs: Sequence[Path]) -> str:
    if os.path.isabs(cert_path) or cert_path == "-" or _is_dynamic_cert(cert_path):
        return cert_path
    for base in base_dirs:
        candidate = base / cert_path
        if candidate.is_file():
            return str(candidate)
    if base_dirs:
        return str(base_dirs[0] / cert_path)
    return cert_path


def _discover_tls_certs_detail(
    certs: Sequence[str],
    nginx_bin: str,
    conf: Optional[str],
    parse_conf: bool,
    timeout: int,
    pre_upstreams: Optional[Dict[str, Any]] = None,
    build_info: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, List[str], List[str], Optional[str]]:
    """Shared TLS cert discovery with include warnings."""
    explicit = list(dict.fromkeys(certs))
    if explicit:
        return True, "explicit", explicit, [], None
    warnings: List[str] = []
    if pre_upstreams is not None:
        if not pre_upstreams.get("ok"):
            return False, pre_upstreams.get("source", "nginx -T"), [], [], pre_upstreams.get("error")
        source = pre_upstreams.get("source", "nginx -T")
        raw_certs = list(pre_upstreams.get("ssl_certificates", []))
        warnings = list(pre_upstreams.get("warnings", []))
    else:
        ok, source, text, err = load_effective_config(nginx_bin, conf, parse_conf, timeout)
        if not ok:
            return False, source, [], [], err
        parsed = parse_nginx_config_text(text)
        raw_certs = parsed["ssl_certificates"]
        if parse_conf and parsed["includes"]:
            warnings.append(
                "offline --parse-conf does not expand include directives: "
                + ", ".join(parsed["includes"][:10])
            )
    base_dirs = _cert_base_dirs(nginx_bin, conf, parse_conf, timeout, build_info=build_info)
    resolved_certs = [_resolve_cert_path(c, base_dirs) for c in raw_certs]
    return True, source, list(dict.fromkeys(resolved_certs)), warnings, None


def discover_tls_certs(
    certs: Sequence[str],
    nginx_bin: str,
    conf: Optional[str],
    parse_conf: bool,
    timeout: int,
    pre_upstreams: Optional[Dict[str, Any]] = None,
    build_info: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, List[str], Optional[str]]:
    """Shared TLS cert discovery for tls, reload-preflight, and summary."""
    ok, source, resolved, _warnings, err = _discover_tls_certs_detail(
        certs, nginx_bin, conf, parse_conf, timeout, pre_upstreams=pre_upstreams, build_info=build_info
    )
    return ok, source, resolved, err


def parse_openssl_date(raw: str) -> datetime.datetime:
    """Parse OpenSSL x509 date strings into timezone-aware UTC datetimes."""
    cleaned = " ".join(raw.strip().split())
    for fmt in ("%b %d %H:%M:%S %Y GMT", "%b %d %H:%M:%S %Y UTC", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S GMT"):
        try:
            return datetime.datetime.strptime(cleaned, fmt).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"unsupported OpenSSL date format: {raw!r}")


def inspect_certificate(
    cert_path: str, resolved_openssl: str, warn_days: int, timeout: int,
    now_utc: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    if _is_dynamic_cert(cert_path):
        return {"path": cert_path, "status": "skipped_dynamic",
                "reason": "dynamic variable or non-file ssl_certificate directive"}
    if cert_path == "-":
        return {"path": cert_path, "status": "error", "error": "certificate path '-' is not allowed"}
    path = Path(cert_path)
    if not path.is_file():
        return {"path": cert_path, "status": "error", "error": f"certificate file not found: {cert_path}"}
    safe_in = f"./{cert_path}" if cert_path.startswith("-") else cert_path
    res = run_cmd(
        [resolved_openssl, "x509", "-in", safe_in, "-noout", "-subject", "-issuer", "-startdate", "-enddate", "-serial"],
        timeout=timeout,
    )
    if not res["ok"]:
        err = res["error"] or res["stderr"].strip() or f"openssl exited {res['exit_code']}"
        return {"path": cert_path, "status": "error", "error": err}

    fields = {
        k.strip().lower(): v.strip()
        for ln in res["stdout"].splitlines() if "=" in ln
        for k, v in (ln.split("=", 1),)
    }
    if "notafter" not in fields:
        return {"path": cert_path, "status": "error", "error": "openssl output missing notAfter date"}
    try:
        not_after = parse_openssl_date(fields["notafter"])
        not_before = parse_openssl_date(fields["notbefore"]) if "notbefore" in fields else None
    except ValueError as exc:
        return {"path": cert_path, "status": "error", "error": str(exc)}

    now = now_utc or datetime.datetime.now(datetime.timezone.utc)
    delta_seconds = (not_after - now).total_seconds()
    days_remaining = round(delta_seconds / 86400.0, 1)
    if delta_seconds < 0:
        status = "expired"
    elif not_before is not None and now < not_before:
        status = "not_yet_valid"
    elif delta_seconds <= warn_days * 86400:
        status = "expiring_soon"
    else:
        status = "ok"

    return {
        "path": cert_path, "status": status,
        "subject": fields.get("subject"), "issuer": fields.get("issuer"),
        "serial": fields.get("serial"),
        "not_before": not_before.isoformat() if not_before is not None else None,
        "not_after": not_after.isoformat(), "days_remaining": days_remaining,
    }


def do_tls(
    certs: Sequence[str], nginx_bin: str, conf: Optional[str], parse_conf: bool,
    openssl_bin: str, warn_days: int, timeout: int,
    pre_upstreams: Optional[Dict[str, Any]] = None, build_info: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    resolved_openssl = resolve_binary(openssl_bin)
    if not resolved_openssl:
        return EXIT_FAIL, {
            "ok": False, "openssl_available": False,
            "error": f"openssl binary not found or not executable: {openssl_bin}",
        }
    ok_disc, source, cert_paths, warnings, err = _discover_tls_certs_detail(
        certs, nginx_bin, conf, parse_conf, timeout, pre_upstreams=pre_upstreams, build_info=build_info
    )
    if not ok_disc:
        return EXIT_FAIL, {"ok": False, "openssl_available": True, "source": source, "error": err}
    if not cert_paths:
        return EXIT_OK, {
            "ok": True, "openssl_available": True, "source": source,
            "warn_days": warn_days, "status": "no_certificates", "certificates": [],
            "warnings": warnings,
        }

    results = [inspect_certificate(p, resolved_openssl, warn_days, timeout) for p in cert_paths]
    has_fail = any(r["status"] in ("expired", "not_yet_valid", "error") for r in results)
    has_warn = any(r["status"] == "expiring_soon" for r in results)
    code, overall = (EXIT_FAIL, "fail") if has_fail else ((EXIT_WARN, "warn") if has_warn else (EXIT_OK, "ok"))
    return code, {
        "ok": not has_fail, "openssl_available": True, "source": source,
        "warn_days": warn_days, "status": overall, "certificates": results,
        "warnings": warnings,
    }


def _reload_resp(
    ok: bool, dry_run: bool, safe: bool, reloaded: bool, reason: Optional[str],
    cfg_info: Dict[str, Any], tls_info: Optional[Dict[str, Any]], **extra: Any,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": ok, "dry_run": dry_run, "safe_to_reload": safe, "reloaded": reloaded,
        "blocked_reason": reason, "config_check": cfg_info, "tls": tls_info,
    }
    out.update(extra)
    return out


def do_reload_preflight(
    nginx_bin: str, conf: Optional[str], certs: Sequence[str], openssl_bin: str,
    warn_days: int, strict_tls: bool, execute: bool, confirm_reload: bool, timeout: int,
) -> Tuple[int, Dict[str, Any]]:
    # Hard gate #1: nginx -t MUST pass before any reload is considered.
    cfg_code, cfg_info = do_config_check(nginx_bin, conf, timeout)
    if cfg_code != EXIT_OK:
        return EXIT_FAIL, _reload_resp(
            False, not execute, False, False, "nginx -t failed; reload refused", cfg_info, None
        )

    # Gate #2: TLS inspection (fail-closed when --strict-tls or explicit --cert is requested).
    tls_required = bool(strict_tls or certs)
    tls_info: Optional[Dict[str, Any]] = None
    tls_code = EXIT_OK
    resolved_openssl = resolve_binary(openssl_bin)

    if tls_required and not resolved_openssl:
        tls_err = {"ok": False, "openssl_available": False, "error": f"openssl not found: {openssl_bin}"}
        return EXIT_FAIL, _reload_resp(
            False, not execute, False, False,
            f"openssl binary not found ({openssl_bin}); TLS check required", cfg_info, tls_err,
        )

    if resolved_openssl:
        ok_disc, source, cert_paths, disc_err = discover_tls_certs(certs, nginx_bin, conf, False, timeout)
        if not ok_disc:
            if strict_tls:
                tls_err = {"ok": False, "openssl_available": True, "source": source, "error": disc_err}
                return EXIT_FAIL, _reload_resp(
                    False, not execute, False, False,
                    f"TLS certificate discovery failed under --strict-tls: {disc_err}", cfg_info, tls_err,
                )
            tls_code = EXIT_WARN
            tls_info = {
                "ok": False,
                "openssl_available": True,
                "source": source,
                "status": "warn",
                "error": disc_err,
            }
        elif cert_paths:
            tls_code, tls_info = do_tls(cert_paths, nginx_bin, conf, False, openssl_bin, warn_days, timeout)
            tls_info["source"] = source

    if tls_required and tls_info and not tls_info.get("ok", True):
        reason = "TLS certificate check failed under --strict-tls" if strict_tls else "explicit TLS certificate check failed"
        return EXIT_FAIL, _reload_resp(False, not execute, False, False, reason, cfg_info, tls_info)

    if not execute:
        code = EXIT_WARN if tls_code in (EXIT_WARN, EXIT_FAIL) else EXIT_OK
        return code, _reload_resp(True, True, True, False, None, cfg_info, tls_info)
    if not confirm_reload:
        return EXIT_USAGE, _reload_resp(
            False, True, True, False, "reload execution requires both --execute and --confirm-reload", cfg_info, tls_info
        )

    reload_res = run_cmd(nginx_base_argv(cfg_info["nginx_bin"], conf) + ["-s", "reload"], timeout=timeout)
    reload_out = (reload_res["stdout"] + "\n" + reload_res["stderr"]).strip()
    return (EXIT_OK if reload_res["ok"] else EXIT_FAIL), _reload_resp(
        reload_res["ok"], False, True, reload_res["ok"],
        None if reload_res["ok"] else "nginx -s reload failed", cfg_info, tls_info,
        reload_exit_code=reload_res["exit_code"], reload_output=reload_out,
    )


def do_summary(
    nginx_bin: str, systemctl_bin: str, service: str, conf: Optional[str], parse_conf: bool,
    error_log: Optional[str], access_log: Optional[str], lines_limit: int, max_samples: int,
    certs: Sequence[str], openssl_bin: str, warn_days: int, timeout: int,
) -> Tuple[int, Dict[str, Any]]:
    st_code, st_info = do_status(nginx_bin, systemctl_bin, service, conf, timeout)
    up_code, up_info = do_upstreams(nginx_bin, conf, parse_conf, timeout)

    logs_code, logs_info = (EXIT_OK, None)
    if error_log or access_log:
        logs_code, logs_info = do_logs(error_log, access_log, lines_limit, max_samples)

    tls_code, tls_info = (EXIT_OK, None)
    if certs or (up_code == EXIT_OK and up_info.get("ssl_certificates")):
        tls_code, tls_info = do_tls(
            certs, nginx_bin, conf, parse_conf, openssl_bin, warn_days, timeout,
            pre_upstreams=up_info, build_info=st_info.get("build"),
        )

    codes = [st_code, up_code, logs_code, tls_code]
    overall_code = EXIT_FAIL if EXIT_FAIL in codes else (EXIT_WARN if EXIT_WARN in codes else EXIT_OK)
    overall_status = "fail" if overall_code == EXIT_FAIL else ("warn" if overall_code == EXIT_WARN else "ok")
    return overall_code, {
        "ok": overall_code != EXIT_FAIL, "overall_status": overall_status,
        "status": st_info, "upstreams": up_info, "logs": logs_info, "tls": tls_info,
    }


def format_human(command: str, data: Dict[str, Any]) -> str:
    """Render concise, bounded human-readable output for every subcommand."""
    lines: List[str] = []
    if command == "status":
        lines.append(f"nginx: {'OK' if data.get('ok') else 'FAIL'}")
        if data.get("error"):
            return f"nginx: FAIL\n  error: {data['error']}"
        build, sc, cfg = data.get("build", {}), data.get("systemd", {}), data.get("config_check", {})
        lines.extend([
            f"  binary: {data.get('nginx_bin')}",
            f"  version: {build.get('version') or 'unknown'}",
            f"  systemd ({sc.get('service')}): {sc.get('state')}",
            f"  config_check: {'PASS' if cfg.get('ok') else 'FAIL'}",
        ])
        if build.get("conf_path"):
            lines.insert(3, f"  default_conf: {build['conf_path']}")
        if cfg.get("warnings"):
            lines.append(f"  config_warnings: {len(cfg['warnings'])}")
    elif command == "config-check":
        lines.append(f"config-check: {'PASS' if data.get('ok') else 'FAIL'}")
        if data.get("error"):
            lines.append(f"  error: {data['error']}")
        if data.get("output"):
            lines.append(data["output"])
    elif command == "upstreams":
        lines.append(f"upstreams: {data.get('upstream_count', 0)}, servers: {data.get('server_count', 0)}")
        if data.get("error"):
            lines.append(f"  error: {data['error']}")
        for w in data.get("warnings", []):
            lines.append(f"  warning: {w}")
        for up in data.get("upstreams", []):
            srvs = ", ".join(s["address"] + (f" ({' '.join(s['params'])})" if s["params"] else "") for s in up["servers"])
            lines.append(f"  upstream {up['name']}: {srvs or '(empty)'}")
        for idx, srv in enumerate(data.get("servers", []), start=1):
            lines.append(f"  server[{idx}] {' '.join(srv['server_name']) or '_'} listen=[{', '.join(srv['listen']) or '(none)'}]")
    elif command == "reload-preflight":
        lines.append(
            f"reload-preflight: safe_to_reload={data.get('safe_to_reload')} "
            f"reloaded={data.get('reloaded')} dry_run={data.get('dry_run')}"
        )
        if data.get("blocked_reason"):
            lines.append(f"  blocked: {data['blocked_reason']}")
        cfg = data.get("config_check") or {}
        if cfg.get("error"):
            lines.append(f"  config_error: {cfg['error']}")
        if cfg.get("output"):
            lines.append(f"  nginx -t: {cfg['output'].splitlines()[0]}")
        if data.get("tls") is not None:
            for tls_ln in format_human("tls", data["tls"]).splitlines():
                lines.append(f"  {tls_ln}")
        if data.get("reload_output"):
            lines.append(f"  reload_output: {data['reload_output']}")
    elif command == "logs":
        lines.append(f"logs: {'OK' if data.get('ok') else 'FAIL'}")
        if data.get("error"):
            lines.append(f"  error: {data['error']}")
        if "error_log" in data:
            el = data["error_log"]
            lines.append(
                f"  error_log: FAIL ({el.get('error')})" if not el.get("ok") else
                f"  error_log ({el['path']}): {el['lines_inspected']} lines, "
                f"severities={el['severity_counts']}, categories={el['categories']}"
            )
        if "access_log" in data:
            al = data["access_log"]
            lines.append(
                f"  access_log: FAIL ({al.get('error')})" if not al.get("ok") else
                f"  access_log ({al['path']}): {al['parsed_requests']} reqs, "
                f"classes={al['status_classes']}, 5xx_rate={al['error_5xx_rate_percent']}%"
            )
    elif command == "tls":
        lines.append(f"tls: {data.get('status', 'fail').upper()} (source={data.get('source', 'n/a')})")
        if data.get("error"):
            lines.append(f"  error: {data['error']}")
        for w in data.get("warnings", []):
            lines.append(f"  warning: {w}")
        for cert in data.get("certificates", []):
            if cert["status"] == "error":
                lines.append(f"  [ERROR] {cert['path']}: {cert.get('error')}")
            elif cert["status"] == "skipped_dynamic":
                lines.append(f"  [SKIPPED_DYNAMIC] {cert['path']}: {cert.get('reason')}")
            else:
                extra = f" not_before={cert['not_before']}" if cert["status"] == "not_yet_valid" and cert.get("not_before") else ""
                lines.append(
                    f"  [{cert['status'].upper()}] {cert['path']} "
                    f"days_remaining={cert['days_remaining']} not_after={cert['not_after']}{extra}"
                )
    elif command in ("summary", "all"):
        label = data.get("overall_status")
        hdr = label.upper() if label else ("OK" if data.get("ok") else "FAIL")
        lines.append(f"summary: {hdr}")
        lines.append(format_human("status", data.get("status") or {}))
        lines.append(format_human("upstreams", data.get("upstreams") or {}))
        if data.get("logs") is not None:
            lines.append(format_human("logs", data["logs"]))
        if data.get("tls") is not None:
            lines.append(format_human("tls", data["tls"]))
    return "\n".join(lines)


def _make_common_parser(*, with_defaults: bool) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=(False if with_defaults else argparse.SUPPRESS), help="Emit machine-readable JSON")
    common.add_argument("--nginx-bin", default=("nginx" if with_defaults else argparse.SUPPRESS), help="Path or name of nginx binary (default: nginx)")
    common.add_argument("--systemctl-bin", default=("systemctl" if with_defaults else argparse.SUPPRESS), help="Path or name of systemctl binary")
    common.add_argument("--openssl-bin", default=("openssl" if with_defaults else argparse.SUPPRESS), help="Path or name of openssl binary")
    common.add_argument("--service", default=("nginx" if with_defaults else argparse.SUPPRESS), help="Systemd service name (default: nginx)")
    common.add_argument("--conf", default=(None if with_defaults else argparse.SUPPRESS), help="Explicit Nginx config path (-c PATH)")
    common.add_argument("--timeout", type=int, default=(DEFAULT_TIMEOUT if with_defaults else argparse.SUPPRESS), help=f"Command timeout seconds (default: {DEFAULT_TIMEOUT})")
    return common


def build_parser() -> argparse.ArgumentParser:
    parse_conf_p = argparse.ArgumentParser(add_help=False)
    parse_conf_p.add_argument("--parse-conf", action="store_true", help="Parse --conf directly without nginx -T")

    tls_p = argparse.ArgumentParser(add_help=False)
    tls_p.add_argument("--cert", action="append", default=[], help="Explicit TLS certificate path (repeatable)")
    tls_p.add_argument("--warn-days", type=int, default=DEFAULT_WARN_DAYS, help=f"Warn if expiring within N days (default: {DEFAULT_WARN_DAYS})")

    logs_p = argparse.ArgumentParser(add_help=False)
    logs_p.add_argument("--error-log", default=None, help="Path to Nginx error log")
    logs_p.add_argument("--access-log", default=None, help="Path to Nginx access log")
    logs_p.add_argument("--lines", type=int, default=DEFAULT_LOG_LINES, help=f"Tail line bound (1..{MAX_LOG_LINES})")
    logs_p.add_argument("--max-samples", type=int, default=10, help="Max error sample lines (default: 10)")

    parser = argparse.ArgumentParser(
        prog="nginx-inspect",
        description="Read-only-first Nginx operational diagnostics and reload preflight tool.",
        parents=[_make_common_parser(with_defaults=True)],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", parents=[_make_common_parser(with_defaults=False)], help="Check Nginx version, build paths, systemd status, and nginx -t")
    sub.add_parser("config-check", parents=[_make_common_parser(with_defaults=False)], help="Run nginx -t syntax validation")
    sub.add_parser("upstreams", parents=[_make_common_parser(with_defaults=False), parse_conf_p], help="Extract upstream and server blocks")

    p_reload = sub.add_parser("reload-preflight", parents=[_make_common_parser(with_defaults=False), tls_p], help="Validate nginx -t and TLS certs; optional gated reload")
    p_reload.add_argument("--strict-tls", action="store_true", help="Block reload if TLS discovery or cert check fails")
    p_reload.add_argument("--execute", action="store_true", help="Execute nginx -s reload (requires --confirm-reload)")
    p_reload.add_argument("--confirm-reload", action="store_true", help="Explicit operator confirmation alongside --execute")

    sub.add_parser("logs", parents=[_make_common_parser(with_defaults=False), logs_p], help="Bounded triage of Nginx error and/or access logs")
    sub.add_parser("tls", parents=[_make_common_parser(with_defaults=False), parse_conf_p, tls_p], help="Inspect TLS certificate expiry via openssl x509")
    sub.add_parser("summary", aliases=["all"], parents=[_make_common_parser(with_defaults=False), parse_conf_p, logs_p, tls_p], help="Combined read-only diagnostics snapshot")
    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.timeout <= 0 or args.timeout > 300:
        raise ValueError("--timeout must be between 1 and 300 seconds")
    for val, name in (
        (args.nginx_bin, "--nginx-bin"), (args.systemctl_bin, "--systemctl-bin"),
        (args.openssl_bin, "--openssl-bin"), (args.service, "--service"),
    ):
        _validate_non_empty(val, name)
    if args.service.startswith("-"):
        raise ValueError("--service must not start with '-'")
    if args.conf is not None:
        _validate_non_empty(args.conf, "--conf")
    if getattr(args, "parse_conf", False) and not args.conf:
        raise ValueError("--parse-conf requires --conf PATH")
    if hasattr(args, "lines") and (args.lines < 1 or args.lines > MAX_LOG_LINES):
        raise ValueError(f"--lines must be between 1 and {MAX_LOG_LINES}")
    if hasattr(args, "max_samples") and (args.max_samples < 0 or args.max_samples > 200):
        raise ValueError("--max-samples must be between 0 and 200")
    if hasattr(args, "warn_days") and args.warn_days < 0:
        raise ValueError("--warn-days must be >= 0")
    if hasattr(args, "error_log") and args.error_log is not None:
        _validate_non_empty(args.error_log, "--error-log")
    if hasattr(args, "access_log") and args.access_log is not None:
        _validate_non_empty(args.access_log, "--access-log")
    for c in getattr(args, "cert", []):
        _validate_non_empty(c, "--cert")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        validate_args(args)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    cmd = args.command
    if cmd == "status":
        code, data = do_status(args.nginx_bin, args.systemctl_bin, args.service, args.conf, args.timeout)
    elif cmd == "config-check":
        code, data = do_config_check(args.nginx_bin, args.conf, args.timeout)
    elif cmd == "upstreams":
        code, data = do_upstreams(args.nginx_bin, args.conf, args.parse_conf, args.timeout)
    elif cmd == "reload-preflight":
        code, data = do_reload_preflight(
            args.nginx_bin, args.conf, args.cert, args.openssl_bin, args.warn_days,
            args.strict_tls, args.execute, args.confirm_reload, args.timeout,
        )
    elif cmd == "logs":
        code, data = do_logs(args.error_log, args.access_log, args.lines, args.max_samples)
    elif cmd == "tls":
        code, data = do_tls(args.cert, args.nginx_bin, args.conf, args.parse_conf, args.openssl_bin, args.warn_days, args.timeout)
    elif cmd in ("summary", "all"):
        code, data = do_summary(
            args.nginx_bin, args.systemctl_bin, args.service, args.conf, args.parse_conf,
            args.error_log, args.access_log, args.lines, args.max_samples,
            args.cert, args.openssl_bin, args.warn_days, args.timeout,
        )
    else:
        return EXIT_USAGE

    print(json.dumps(data, indent=2, sort_keys=True) if args.json else format_human(cmd, data))
    return code


if __name__ == "__main__":
    sys.exit(main())
