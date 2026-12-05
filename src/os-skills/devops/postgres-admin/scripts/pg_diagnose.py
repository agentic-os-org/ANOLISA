#!/usr/bin/env python3
"""Read-only operational diagnostics CLI for PostgreSQL 13-17 instances.

Zero third-party dependencies (Python 3.8+ standard library only).
Enforces read-only transactions, bounded I/O, safe argument handling,
and automatic credential redaction across every subcommand.
"""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_FILE_BYTES = 16 * 1024 * 1024  # 16 MiB cap for log tailing & conf parsing
LOG_CHUNK_BYTES = 64 * 1024
DEFAULT_TIMEOUT_SEC = 10
DEFAULT_CONNECT_TIMEOUT_SEC = 5
DEFAULT_STATEMENT_TIMEOUT_MS = 10000
DEFAULT_LOG_LINES = 200
MAX_LOG_LINES = 5000
DEFAULT_LIMIT = 20
MAX_LIMIT = 200
DEFAULT_LONG_QUERY_SEC = 60

SYSTEMD_UNAVAILABLE_MARKERS = (
    "system has not been booted with systemd",
    "failed to connect to bus",
    "failed to connect to system scope bus",
    "failed to get d-bus connection",
    "could not connect to bus",
    "systemd is not running",
    "cannot operate on",
)
REDACT_FULL_CONF_KEYS = frozenset({"ssl_passphrase_command"})
INCLUDE_DIRECTIVES = frozenset({"include", "include_if_exists", "include_dir"})
BOOL_FALSE = frozenset({"off", "false", "no", "0", "f", "n"})
BOOL_TRUE = frozenset({"on", "true", "yes", "1", "t", "y"})

_SECRET_VALUE_PATTERN = (
    r"(?:''(?:''''|\\.|[^'\\])*''|'(?:''|\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|\S+)"
)
CONNINFO_PASSWORD_RE = re.compile(rf"(?i)(\bpassword\s*=\s*){_SECRET_VALUE_PATTERN}")
URI_PASSWORD_RE = re.compile(r"(?i)(postgres(?:ql)?://[^:@/\s]+:)([^@/\s]+)(@)")
ENV_PGPASSWORD_RE = re.compile(rf"(?i)(\bPGPASSWORD\s*=\s*){_SECRET_VALUE_PATTERN}")
SSL_PASSPHRASE_RE = re.compile(rf"(?i)(\bssl_passphrase_command\s*(?:=|\bTO\b)\s*){_SECRET_VALUE_PATTERN}")
SQL_PASSWORD_RE = re.compile(r"(?i)(\bPASSWORD\s+)(?:'(?:''|[^'])*'|\$\$[^$]*\$\$)")
SIZE_VALUE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
CONF_LINE_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_.-]*)\s*(?:=\s*|\s+)(.+)$")

CRITICAL_CONF_RULES = (
    ("fsync", BOOL_FALSE, "fsync is disabled; OS crash or power loss can corrupt the cluster"),
    ("full_page_writes", BOOL_FALSE, "full_page_writes is disabled; torn pages risk corruption after crash"),
    ("synchronous_commit", BOOL_FALSE, "synchronous_commit is off; recently committed transactions can be lost on crash"),
    ("zero_damaged_pages", BOOL_TRUE, "zero_damaged_pages is enabled; silently zeroes corrupted data blocks"),
    ("autovacuum", BOOL_FALSE, "autovacuum is disabled; high risk of bloat and XID wraparound outage"),
)


class ValidationError(ValueError):
    """Raised when CLI input fails safety or range validation."""


def validate_safe_token(
    value: Optional[str],
    flag_name: str,
    forbid_uri: bool = False,
    forbid_equals: bool = False,
) -> Optional[str]:
    if value is None:
        return None
    if not value or not value.strip():
        raise ValidationError(f"{flag_name} must not be empty")
    if value.startswith("-"):
        raise ValidationError(f"{flag_name} must not start with '-': {redact_secrets(value)!r}")
    if any(ch in value for ch in ("\x00", "\r", "\n")):
        raise ValidationError(f"{flag_name} contains invalid control characters")
    if forbid_uri and "://" in value:
        raise ValidationError(f"{flag_name} must not be a connection URI: {redact_secrets(value)!r}")
    if forbid_equals and "=" in value:
        raise ValidationError(
            f"{flag_name} must not contain '=' (libpq conninfo strings are disallowed): {redact_secrets(value)!r}"
        )
    return value


def is_local_host(host: Optional[str]) -> bool:
    if host is None:
        return True
    stripped = host.strip()
    return stripped.lower() in ("localhost", "127.0.0.1", "::1") or stripped.startswith("/")


def validate_safe_path(value: Optional[str], flag_name: str) -> Optional[str]:
    if value is None:
        return None
    if not value or not value.strip():
        raise ValidationError(f"{flag_name} must not be empty")
    if value.strip() == "-":
        raise ValidationError(f"{flag_name} must be a file path, not '-' (stdin)")
    if any(ch in value for ch in ("\x00", "\r", "\n")):
        raise ValidationError(f"{flag_name} contains invalid control characters")
    return value


def validate_int_range(
    value: Optional[int], flag_name: str, minimum: int = 1, maximum: Optional[int] = None
) -> Optional[int]:
    if value is None:
        return None
    if value < minimum:
        raise ValidationError(f"{flag_name} must be >= {minimum} (got {value})")
    if maximum is not None and value > maximum:
        raise ValidationError(f"{flag_name} must be <= {maximum} (got {value})")
    return value


def redact_secrets(text: str) -> str:
    """Scrub passwords from conninfo strings, URIs, PGPASSWORD assignments, SQL, and env."""
    if not text:
        return text
    out = CONNINFO_PASSWORD_RE.sub(r"\1<redacted>", text)
    out = URI_PASSWORD_RE.sub(r"\1<redacted>\3", out)
    out = ENV_PGPASSWORD_RE.sub(r"\1<redacted>", out)
    out = SSL_PASSPHRASE_RE.sub(r"\1<redacted>", out)
    out = SQL_PASSWORD_RE.sub(r"\1'<redacted>'", out)
    pg_pass = os.environ.get("PGPASSWORD", "")
    if len(pg_pass) >= 4 and pg_pass in out:
        out = out.replace(pg_pass, "<redacted>")
    return out


def resolve_binary(configured: str) -> Optional[str]:
    if os.path.sep in configured:
        return configured if os.path.isfile(configured) else None
    return shutil.which(configured)


def run_cmd(
    argv: Sequence[str],
    timeout: int = DEFAULT_TIMEOUT_SEC,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Run a non-interactive subprocess with shell=False and UTF-8 replace decoding."""
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            timeout=timeout,
            env=env,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", errors="replace"),
            "stderr": redact_secrets(proc.stderr.decode("utf-8", errors="replace")),
            "error": None,
        }
    except FileNotFoundError:
        err = f"binary not found: {argv[0]}"
    except PermissionError:
        err = f"permission denied executing: {argv[0]}"
    except subprocess.TimeoutExpired:
        err = f"command timed out after {timeout}s"
    except OSError as exc:
        err = redact_secrets(str(exc))
    return {"ok": False, "returncode": None, "stdout": "", "stderr": "", "error": err}


def build_pg_env(
    connect_timeout: int,
    statement_timeout_ms: int,
    host: Optional[str] = None,
) -> Dict[str, str]:
    env = dict(os.environ)
    env["PGOPTIONS"] = (
        f"-c default_transaction_read_only=on -c statement_timeout={statement_timeout_ms}"
    )
    env["PGCONNECT_TIMEOUT"] = str(connect_timeout)
    env["PAGER"] = "cat"
    env["PSQL_PAGER"] = "cat"
    if host is not None:
        env.pop("PGHOSTADDR", None)
    return env


def build_conn_args(args: argparse.Namespace) -> List[str]:
    flags: List[str] = []
    for attr, opt in (("host", "-h"), ("port", "-p"), ("user", "-U"), ("database", "-d")):
        val = getattr(args, attr, None)
        if val is not None:
            flags.extend([opt, str(val)])
    return flags


def run_psql_json(args: argparse.Namespace, sql: str) -> Dict[str, Any]:
    """Execute one read-only SQL query returning JSON via psql."""
    psql_path = resolve_binary(args.psql_bin)
    if not psql_path:
        return {"ok": False, "available": False, "data": None, "error": f"psql binary not found ({args.psql_bin})"}

    connect_timeout = min(args.timeout, DEFAULT_CONNECT_TIMEOUT_SEC)
    argv = [
        psql_path, "-X", "-v", "ON_ERROR_STOP=1", "-A", "-t", "-q",
        *build_conn_args(args), "-c", sql,
    ]
    res = run_cmd(
        argv,
        timeout=args.timeout,
        env=build_pg_env(connect_timeout, args.statement_timeout_ms, host=getattr(args, "host", None)),
    )
    if not res["ok"]:
        detail = redact_secrets((res["stderr"] or res["error"] or res["stdout"]).strip())
        return {
            "ok": False, "available": True, "data": None,
            "error": detail or f"psql exited with code {res['returncode']}",
            "returncode": res["returncode"],
        }
    raw = res["stdout"].strip()
    if not raw:
        return {"ok": False, "available": True, "data": None, "error": "psql returned empty output", "returncode": res["returncode"]}
    try:
        return {"ok": True, "available": True, "data": json.loads(raw), "error": None, "returncode": res["returncode"]}
    except json.JSONDecodeError as exc:
        return {"ok": False, "available": True, "data": None, "error": f"failed to parse psql JSON output: {exc}", "returncode": res["returncode"]}


def probe_systemd(
    service: str, systemctl_bin: str = "systemctl", timeout: int = DEFAULT_TIMEOUT_SEC
) -> Dict[str, Any]:
    """Check systemd unit state; degrade cleanly on containers / non-systemd hosts."""
    resolved = resolve_binary(systemctl_bin)
    if not resolved:
        return {"available": False, "service": service, "state": "unavailable", "active": None, "detail": f"systemctl binary not found ({systemctl_bin})"}

    ctl_env = dict(os.environ)
    ctl_env["LC_ALL"] = "C"
    ctl_env["LANG"] = "C"
    res = run_cmd([resolved, "is-active", "--", service], timeout=timeout, env=ctl_env)
    if res["error"]:
        return {"available": False, "service": service, "state": "unavailable", "active": None, "detail": res["error"]}

    combined = f"{res['stdout']}\n{res['stderr']}".lower()
    if res["returncode"] != 0 and any(m in combined for m in SYSTEMD_UNAVAILABLE_MARKERS):
        lines = (res["stderr"] or res["stdout"]).strip().splitlines()
        return {"available": False, "service": service, "state": "unavailable", "active": None, "detail": redact_secrets(lines[0]) if lines else "systemd unavailable"}

    first_line = (res["stdout"].strip() or res["stderr"].strip() or "unknown").splitlines()[0].strip()
    return {
        "available": True,
        "service": service,
        "state": first_line,
        "active": res["returncode"] == 0 and first_line == "active",
        "returncode": res["returncode"],
        "detail": redact_secrets(res["stderr"].strip()) or None,
    }


def probe_pg_isready(args: argparse.Namespace) -> Dict[str, Any]:
    resolved = resolve_binary(args.pg_isready_bin)
    if not resolved:
        return {"available": False, "ready": None, "state": "unavailable", "detail": f"pg_isready binary not found ({args.pg_isready_bin})"}

    connect_timeout = min(args.timeout, DEFAULT_CONNECT_TIMEOUT_SEC)
    pg_env = build_pg_env(
        connect_timeout,
        getattr(args, "statement_timeout_ms", DEFAULT_STATEMENT_TIMEOUT_MS),
        host=getattr(args, "host", None),
    )
    res = run_cmd([resolved, "-t", str(connect_timeout), *build_conn_args(args)], timeout=args.timeout, env=pg_env)
    if res["error"]:
        return {"available": True, "ready": False, "state": "error", "returncode": None, "detail": res["error"]}

    rc = res["returncode"]
    state = {0: "accepting", 1: "rejecting", 2: "no_response", 3: "no_attempt"}.get(rc, "error")
    return {
        "available": True,
        "ready": rc == 0,
        "state": state,
        "returncode": rc,
        "detail": redact_secrets((res["stdout"] or res["stderr"]).strip()),
    }


def _sanitize_records(
    records: Any, fields: Sequence[str], max_len: Optional[int] = None
) -> List[Dict[str, Any]]:
    if not isinstance(records, list):
        return []
    cleaned: List[Dict[str, Any]] = []
    for row in records:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        for field in fields:
            val = item.get(field)
            if isinstance(val, str):
                redacted = redact_secrets(val)
                item[field] = redacted[:max_len] if max_len is not None else redacted
            elif isinstance(val, list):
                items_out = []
                for v in val:
                    if isinstance(v, str):
                        redacted = redact_secrets(v)
                        items_out.append(redacted[:max_len] if max_len is not None else redacted)
                    else:
                        items_out.append(v)
                item[field] = items_out
        cleaned.append(item)
    return cleaned


def do_status(args: argparse.Namespace) -> Dict[str, Any]:
    explicit_service = args.service is not None
    service_name = args.service or "postgresql"
    effective_host = (
        args.host
        if args.host is not None
        else (os.environ.get("PGHOSTADDR") or os.environ.get("PGHOST") or None)
    )
    if not is_local_host(effective_host) and not explicit_service:
        systemd = {
            "available": False,
            "service": service_name,
            "state": "remote",
            "active": None,
            "skipped_remote": True,
            "detail": f"skipped local systemd check for remote host '{redact_secrets(effective_host)}'",
        }
    else:
        systemd = probe_systemd(service_name, args.systemctl_bin, timeout=args.timeout)
    isready = probe_pg_isready(args)
    sql = (
        "SELECT json_build_object("
        "'version', version(), 'server_version_num', current_setting('server_version_num')::int, "
        "'in_recovery', pg_is_in_recovery(), "
        "'uptime_seconds', floor(extract(epoch FROM now() - pg_postmaster_start_time()))::bigint, "
        "'current_database', current_database(), 'current_user', current_user, "
        "'max_connections', current_setting('max_connections')::int, "
        "'active_connections', (SELECT count(*) FILTER (WHERE backend_type = 'client backend') FROM pg_stat_activity), "
        "'total_backends', (SELECT count(*) FROM pg_stat_activity), "
        "'config_file', (SELECT setting FROM pg_settings WHERE name = 'config_file'), "
        "'data_directory', (SELECT setting FROM pg_settings WHERE name = 'data_directory'));"
    )
    db_probe = run_psql_json(args, sql)

    warnings: List[str] = []
    errors: List[str] = []
    systemd_ok = True
    if systemd["available"] and not systemd["active"]:
        systemd_ok = False
        errors.append(f"systemd unit '{systemd['service']}' is {systemd['state']} (not active)")
    elif not systemd["available"] and not systemd.get("skipped_remote"):
        warnings.append(f"systemd unavailable ({systemd.get('detail') or 'non-systemd host'}); relying on pg_isready and SQL probe")

    isready_ok = True
    if isready["available"] and not isready["ready"]:
        isready_ok = False
        detail = f": {isready['detail']}" if isready.get("detail") else ""
        errors.append(f"pg_isready reported '{isready['state']}'{detail}")
    elif not isready["available"]:
        warnings.append(isready.get("detail") or "pg_isready binary not found")

    psql_ok = bool(db_probe["ok"])
    if not psql_ok:
        errors.append(f"SQL probe failed: {db_probe.get('error')}")

    server_info = db_probe["data"] if isinstance(db_probe.get("data"), dict) else None
    if server_info:
        server_info["role"] = "replica" if server_info.get("in_recovery") else "primary"

    return {
        "command": "status",
        "ok": systemd_ok and isready_ok and psql_ok,
        "systemd": systemd,
        "pg_isready": isready,
        "server": server_info,
        "warnings": warnings,
        "errors": errors,
    }


def do_connections(args: argparse.Namespace) -> Dict[str, Any]:
    limit, long_sec = args.limit, args.long_query_sec
    sql = (
        "SELECT json_build_object("
        "'max_connections', current_setting('max_connections')::int, "
        "'superuser_reserved_connections', current_setting('superuser_reserved_connections')::int, "
        "'reserved_connections', coalesce((SELECT setting::int FROM pg_settings WHERE name = 'reserved_connections'), 0), "
        "'client_connections', (SELECT count(*) FILTER (WHERE backend_type = 'client backend') FROM pg_stat_activity), "
        "'background_processes', (SELECT count(*) FILTER (WHERE backend_type <> 'client backend') FROM pg_stat_activity), "
        "'total_connections', (SELECT count(*) FROM pg_stat_activity), "
        "'by_state', coalesce((SELECT json_agg(t) FROM (SELECT coalesce(state, 'background') AS state, count(*) AS count FROM pg_stat_activity GROUP BY 1 ORDER BY 2 DESC) t), '[]'::json), "
        f"'by_user_db', coalesce((SELECT json_agg(t) FROM (SELECT coalesce(usename, '<background>') AS usename, coalesce(datname, '<none>') AS datname, count(*) AS count FROM pg_stat_activity GROUP BY 1, 2 ORDER BY 3 DESC LIMIT {limit}) t), '[]'::json), "
        "'long_running', coalesce((SELECT json_agg(t) FROM (SELECT pid, usename, datname, state, wait_event_type, wait_event, "
        "floor(extract(epoch FROM now() - query_start))::bigint AS duration_sec, "
        "left(regexp_replace(coalesce(query, ''), E'[\\r\\n\\t]+', ' ', 'g'), 1024) AS query_preview "
        f"FROM pg_stat_activity WHERE state = 'active' AND pid <> pg_backend_pid() AND query_start IS NOT NULL AND extract(epoch FROM now() - query_start) >= {long_sec} ORDER BY query_start ASC LIMIT {limit}) t), '[]'::json), "
        "'idle_in_transaction', coalesce((SELECT json_agg(t) FROM (SELECT pid, usename, datname, state, application_name, "
        "floor(extract(epoch FROM now() - coalesce(xact_start, state_change)))::bigint AS xact_sec, "
        "left(regexp_replace(coalesce(query, ''), E'[\\r\\n\\t]+', ' ', 'g'), 1024) AS query_preview "
        f"FROM pg_stat_activity WHERE state LIKE 'idle in transaction%' ORDER BY coalesce(xact_start, state_change) ASC LIMIT {limit}) t), '[]'::json));"
    )
    probe = run_psql_json(args, sql)
    if not probe["ok"] or not isinstance(probe["data"], dict):
        return {"command": "connections", "ok": False, "error": probe.get("error") or "invalid response from psql", "warnings": []}

    data = probe["data"]
    max_conns = int(data.get("max_connections") or 0)
    total_conns = int(data.get("total_connections") or 0)
    client_conns = int(
        data["client_connections"] if data.get("client_connections") is not None else total_conns
    )
    bg_procs = int(
        data["background_processes"]
        if data.get("background_processes") is not None
        else max(0, total_conns - client_conns)
    )
    util = round((100.0 * client_conns / max_conns), 1) if max_conns > 0 else 0.0
    long_running = _sanitize_records(data.get("long_running"), ("query_preview",), max_len=160)
    idle_in_xact = _sanitize_records(data.get("idle_in_transaction"), ("query_preview",), max_len=160)

    warnings: List[str] = []
    if util >= 90.0:
        warnings.append(f"critical connection utilization: {client_conns}/{max_conns} ({util}%)")
    elif util >= 80.0:
        warnings.append(f"high connection utilization: {client_conns}/{max_conns} ({util}%)")
    if long_running:
        warnings.append(f"{len(long_running)} active query(ies) running >= {long_sec}s")
    stale_idle = [r for r in idle_in_xact if (r.get("xact_sec") or 0) >= long_sec]
    if stale_idle:
        warnings.append(f"{len(stale_idle)} idle-in-transaction session(s) open >= {long_sec}s")

    return {
        "command": "connections",
        "ok": True,
        "max_connections": max_conns,
        "superuser_reserved_connections": int(data.get("superuser_reserved_connections") or 0),
        "reserved_connections": int(data.get("reserved_connections") or 0),
        "client_connections": client_conns,
        "background_processes": bg_procs,
        "total_connections": total_conns,
        "utilization_pct": util,
        "by_state": data.get("by_state") or [],
        "by_user_db": data.get("by_user_db") or [],
        "long_running": long_running,
        "idle_in_transaction": idle_in_xact,
        "warnings": warnings,
    }


def do_locks(args: argparse.Namespace) -> Dict[str, Any]:
    limit = args.limit
    sql = (
        "SELECT json_build_object("
        "'blocked_sessions', coalesce((SELECT json_agg(t) FROM (SELECT a.pid AS blocked_pid, a.usename AS blocked_user, "
        "a.datname AS blocked_db, a.state AS blocked_state, "
        "floor(extract(epoch FROM now() - coalesce(a.query_start, a.state_change)))::bigint AS wait_sec, "
        "pg_blocking_pids(a.pid) AS blocking_pids, "
        "left(regexp_replace(coalesce(a.query, ''), E'[\\r\\n\\t]+', ' ', 'g'), 1024) AS blocked_query, "
        "coalesce((SELECT json_agg(left(regexp_replace(coalesce(b.query, ''), E'[\\r\\n\\t]+', ' ', 'g'), 1024)) FROM pg_stat_activity b WHERE b.pid = ANY(pg_blocking_pids(a.pid))), '[]'::json) AS blocking_queries "
        f"FROM pg_stat_activity a WHERE cardinality(pg_blocking_pids(a.pid)) > 0 ORDER BY coalesce(a.query_start, a.state_change) ASC LIMIT {limit}) t), '[]'::json), "
        f"'lock_summary', coalesce((SELECT json_agg(t) FROM (SELECT mode, granted, count(*) AS count FROM pg_locks GROUP BY 1, 2 ORDER BY 2 ASC, 3 DESC LIMIT {limit}) t), '[]'::json), "
        "'oldest_xact', coalesce((SELECT json_agg(t) FROM (SELECT pid, usename, datname, state, "
        "floor(extract(epoch FROM now() - xact_start))::bigint AS xact_sec, "
        "left(regexp_replace(coalesce(query, ''), E'[\\r\\n\\t]+', ' ', 'g'), 1024) AS query_preview "
        f"FROM pg_stat_activity WHERE xact_start IS NOT NULL AND pid <> pg_backend_pid() ORDER BY xact_start ASC LIMIT {limit}) t), '[]'::json));"
    )
    probe = run_psql_json(args, sql)
    if not probe["ok"] or not isinstance(probe["data"], dict):
        return {"command": "locks", "ok": False, "error": probe.get("error") or "invalid response from psql", "warnings": []}

    data = probe["data"]
    blocked = _sanitize_records(data.get("blocked_sessions"), ("blocked_query", "blocking_queries"), max_len=140)
    oldest = _sanitize_records(data.get("oldest_xact"), ("query_preview",), max_len=140)
    lock_summary = data.get("lock_summary") or []
    warnings: List[str] = []
    if blocked:
        warnings.append(f"{len(blocked)} session(s) currently blocked waiting on locks")
    ungranted = sum(int(i.get("count") or 0) for i in lock_summary if isinstance(i, dict) and i.get("granted") is False)
    if ungranted and not blocked:
        warnings.append(f"{ungranted} ungranted lock wait entry(ies) present in pg_locks")

    return {"command": "locks", "ok": True, "blocked_sessions": blocked, "lock_summary": lock_summary, "oldest_xact": oldest, "warnings": warnings}


def do_replication(args: argparse.Namespace) -> Dict[str, Any]:
    limit = args.limit
    sql = (
        "SELECT json_build_object("
        "'in_recovery', pg_is_in_recovery(), 'wal_level', current_setting('wal_level'), "
        "'archive_mode', current_setting('archive_mode'), 'max_wal_senders', current_setting('max_wal_senders')::int, "
        "'max_replication_slots', current_setting('max_replication_slots')::int, "
        "'replicas', coalesce((SELECT json_agg(t) FROM (SELECT pid, usename, application_name, client_addr::text AS client_addr, "
        "state, sync_state, sent_lsn::text AS sent_lsn, write_lsn::text AS write_lsn, flush_lsn::text AS flush_lsn, replay_lsn::text AS replay_lsn, "
        "pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes, round(extract(epoch FROM replay_lag)::numeric, 2) AS replay_lag_sec "
        f"FROM pg_stat_replication ORDER BY pg_wal_lsn_diff(sent_lsn, replay_lsn) DESC NULLS LAST LIMIT {limit}) t), '[]'::json), "
        "'wal_receiver', (SELECT row_to_json(t) FROM (SELECT status, sender_host, sender_port, slot_name, "
        "receive_start_lsn::text AS receive_start_lsn, written_lsn::text AS written_lsn, flushed_lsn::text AS flushed_lsn, conninfo FROM pg_stat_wal_receiver LIMIT 1) t), "
        "'replication_slots', coalesce((SELECT json_agg(t) FROM (SELECT slot_name, slot_type, active, wal_status, "
        "CASE WHEN NOT pg_is_in_recovery() AND restart_lsn IS NOT NULL THEN pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) ELSE NULL END AS retained_wal_bytes "
        f"FROM pg_replication_slots ORDER BY active ASC, slot_name ASC LIMIT {limit}) t), '[]'::json), "
        "'archiver', (SELECT row_to_json(t) FROM (SELECT archived_count, failed_count, last_archived_wal, last_failed_wal, last_failed_time::text AS last_failed_time FROM pg_stat_archiver LIMIT 1) t));"
    )
    probe = run_psql_json(args, sql)
    if not probe["ok"] or not isinstance(probe["data"], dict):
        return {"command": "replication", "ok": False, "error": probe.get("error") or "invalid response from psql", "warnings": []}

    data = probe["data"]
    in_recovery = bool(data.get("in_recovery"))
    wal_receiver = data.get("wal_receiver")
    if isinstance(wal_receiver, dict) and isinstance(wal_receiver.get("conninfo"), str):
        wal_receiver = dict(wal_receiver)
        wal_receiver["conninfo"] = redact_secrets(wal_receiver["conninfo"])

    replicas = data.get("replicas") or []
    slots = data.get("replication_slots") or []
    archiver = data.get("archiver") if isinstance(data.get("archiver"), dict) else None
    warnings: List[str] = []

    if in_recovery and not wal_receiver:
        warnings.append("instance is in recovery but no active pg_stat_wal_receiver row found")
    elif in_recovery and isinstance(wal_receiver, dict) and wal_receiver.get("status") != "streaming":
        warnings.append(f"wal_receiver status is '{wal_receiver.get('status')}' (expected 'streaming')")

    for slot in slots:
        if not isinstance(slot, dict):
            continue
        if slot.get("active") is False:
            ret = slot.get("retained_wal_bytes")
            suffix = f" (retaining {ret} bytes)" if ret is not None else ""
            warnings.append(f"inactive replication slot '{slot.get('slot_name')}' can pin pg_wal{suffix}")
        if slot.get("wal_status") in ("unreserved", "lost"):
            warnings.append(f"replication slot '{slot.get('slot_name')}' has wal_status={slot.get('wal_status')}")

    if archiver and int(archiver.get("failed_count") or 0) > 0:
        last_w = f" (last failed WAL: {archiver.get('last_failed_wal')})" if archiver.get("last_failed_wal") else ""
        warnings.append(f"WAL archiver has {archiver.get('failed_count')} failure(s){last_w}")

    for rep in replicas:
        if isinstance(rep, dict) and isinstance(rep.get("replay_lag_sec"), (int, float)) and rep["replay_lag_sec"] >= 30:
            warnings.append(f"replica '{rep.get('application_name') or rep.get('client_addr')}' replay lag is {rep['replay_lag_sec']}s")

    return {
        "command": "replication",
        "ok": True,
        "role": "replica" if in_recovery else "primary",
        "in_recovery": in_recovery,
        "wal_level": data.get("wal_level"),
        "archive_mode": data.get("archive_mode"),
        "max_wal_senders": data.get("max_wal_senders"),
        "max_replication_slots": data.get("max_replication_slots"),
        "replicas": replicas,
        "wal_receiver": wal_receiver,
        "replication_slots": slots,
        "archiver": archiver,
        "warnings": warnings,
    }


def read_tail_lines(
    path: str,
    max_lines: int = DEFAULT_LOG_LINES,
    max_bytes: int = MAX_FILE_BYTES,
    chunk_size: int = LOG_CHUNK_BYTES,
) -> Dict[str, Any]:
    """O(N) bounded backward chunk tail reader with UTF-8 replace decoding."""
    validate_safe_path(path, "--log")
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValidationError(f"log path is not a regular file: {path}")

    file_size = st.st_size
    if max_lines <= 0:
        return {
            "path": path,
            "file_size": file_size,
            "bytes_read": 0,
            "truncated_by_bytes": False,
            "lines": [],
        }

    chunks: List[bytes] = []
    bytes_read = 0
    newlines = 0
    pos = file_size

    with open(path, "rb") as fh:
        while pos > 0 and newlines <= max_lines and bytes_read < max_bytes:
            to_read = min(chunk_size, pos, max_bytes - bytes_read)
            pos -= to_read
            fh.seek(pos)
            data = fh.read(to_read)
            if not data:
                break
            chunks.append(data)
            bytes_read += len(data)
            newlines += data.count(b"\n")

    truncated_by_bytes = pos > 0 and newlines <= max_lines
    raw = b"".join(reversed(chunks))
    if pos > 0:
        first_nl = raw.find(b"\n")
        if first_nl != -1:
            raw = raw[first_nl + 1 :]

    decoded = raw.decode("utf-8", errors="replace")
    if not decoded:
        lines: List[str] = []
    else:
        parts = decoded.split("\n")
        if parts and parts[-1] == "":
            parts.pop()
        lines = [line.rstrip("\r") for line in parts][-max_lines:]
    return {
        "path": path,
        "file_size": file_size,
        "bytes_read": bytes_read,
        "truncated_by_bytes": truncated_by_bytes,
        "lines": lines,
    }


def analyze_log_lines(lines: Sequence[str], sample_limit: int = DEFAULT_LIMIT) -> Dict[str, Any]:
    counts = {
        "panic": 0, "fatal": 0, "error": 0, "warning": 0,
        "deadlock": 0, "checkpoint_spikes": 0, "connection_errors": 0, "autovacuum_events": 0,
    }
    events: List[Dict[str, str]] = []
    for line in lines:
        low = line.lower()
        tag: Optional[str] = None
        for key, label in (("panic", "PANIC"), ("fatal", "FATAL"), ("error", "ERROR"), ("warning", "WARNING")):
            if f"{key}:" in low:
                counts[key] += 1
                tag = label
                break
        if "deadlock detected" in low:
            counts["deadlock"] += 1
            tag = tag or "DEADLOCK"
        if "checkpoints are occurring too frequently" in low:
            counts["checkpoint_spikes"] += 1
            tag = tag or "CHECKPOINT"
        if any(m in low for m in ("too many clients already", "remaining connection slots are reserved", "password authentication failed", "no pg_hba.conf entry")):
            counts["connection_errors"] += 1
            tag = tag or "CONN_ERR"
        if "automatic vacuum" in low or "wraparound" in low:
            counts["autovacuum_events"] += 1
            if "wraparound" in low:
                tag = tag or "WRAPAROUND"
        if tag is not None:
            events.append({"severity": tag, "message": redact_secrets(line[:4096])[:300]})

    warnings: List[str] = []
    for key, msg in (
        ("panic", "PANIC line(s) in log tail"),
        ("fatal", "FATAL line(s) in log tail"),
        ("deadlock", "deadlock event(s)"),
        ("checkpoint_spikes", "frequent-checkpoint hint(s); inspect max_wal_size"),
        ("connection_errors", "connection/auth error(s)"),
    ):
        if counts[key] > 0:
            warnings.append(f"detected {counts[key]} {msg}")
    return {"counts": counts, "recent_events": events[-sample_limit:], "warnings": warnings}


def _discover_log_path(args: argparse.Namespace) -> Tuple[Optional[str], Optional[str]]:
    sql = (
        "SELECT json_build_object('current_logfile', pg_current_logfile(), "
        "'data_directory', (SELECT setting FROM pg_settings WHERE name = 'data_directory'));"
    )
    probe = run_psql_json(args, sql)
    if not probe["ok"] or not isinstance(probe["data"], dict):
        return None, probe.get("error") or "unable to discover log path via SQL"
    logfile = probe["data"].get("current_logfile")
    data_dir = probe["data"].get("data_directory")
    if not logfile:
        return None, "pg_current_logfile() returned NULL (logging_collector may be off); pass --log"
    return (logfile if os.path.isabs(logfile) or not data_dir else os.path.join(data_dir, logfile)), None


def do_logs(args: argparse.Namespace) -> Dict[str, Any]:
    log_path = args.log
    if not log_path:
        log_path, err = _discover_log_path(args)
        if not log_path:
            return {"command": "logs", "ok": False, "error": err, "warnings": []}
    try:
        tail = read_tail_lines(log_path, max_lines=args.lines, max_bytes=MAX_FILE_BYTES)
    except (OSError, ValidationError) as exc:
        return {"command": "logs", "ok": False, "path": log_path, "error": redact_secrets(str(exc)), "warnings": []}

    analysis = analyze_log_lines(tail["lines"], sample_limit=args.limit)
    warnings = list(analysis["warnings"])
    if tail["truncated_by_bytes"]:
        warnings.append(f"log tail scan hit {MAX_FILE_BYTES // (1024 * 1024)} MiB byte cap")

    return {
        "command": "logs",
        "ok": True,
        "path": tail["path"],
        "file_size": tail["file_size"],
        "bytes_read": tail["bytes_read"],
        "lines_scanned": len(tail["lines"]),
        "truncated_by_bytes": tail["truncated_by_bytes"],
        "counts": analysis["counts"],
        "recent_events": analysis["recent_events"],
        "warnings": warnings,
    }


def _strip_conf_comment(line: str) -> str:
    """Strip inline '#' comments outside single/double quotes (handling '' and \\')."""
    in_single = False
    in_double = False
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "#":
            return line[:i]
        i += 1
    return line


def _unquote_pg_value(raw: str) -> Tuple[str, bool]:
    val = raw.strip()
    if not val:
        return "", False
    if val[0] == "'":
        if len(val) < 2 or val[-1] != "'":
            return val, False
        inner, out, i = val[1:-1], [], 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\":
                if i + 1 >= len(inner):
                    return val, False
                out.append(inner[i + 1])
                i += 2
            elif ch == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                out.append("'")
                i += 2
            elif ch == "'":
                return val, False
            else:
                out.append(ch)
                i += 1
        return "".join(out), True
    if val[0] == '"':
        if len(val) < 2 or val[-1] != '"':
            return val, False
        inner, out, i = val[1:-1], [], 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\":
                if i + 1 >= len(inner):
                    return val, False
                out.append(inner[i + 1])
                i += 2
            elif ch == '"':
                return val, False
            else:
                out.append(ch)
                i += 1
        return "".join(out), True
    return val, True


def _parse_size_to_mb(value: str) -> Optional[float]:
    m = SIZE_VALUE_RE.match(value)
    if not m:
        return None
    factors = {"b": 1.0 / (1024 * 1024), "kb": 1.0 / 1024, "mb": 1.0, "gb": 1024.0, "tb": 1024.0 * 1024.0, "": 1.0 / 1024}
    unit = m.group(2).lower()
    return float(m.group(1)) * factors[unit] if unit in factors else None


def _evaluate_conf_hazards(settings: Dict[str, str]) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []

    def add(severity: str, key: str, value: str, message: str) -> None:
        safe = "<redacted>" if key in REDACT_FULL_CONF_KEYS else redact_secrets(value)
        findings.append({"severity": severity, "key": key, "value": safe, "message": message})

    for key, bad_vals, msg in CRITICAL_CONF_RULES:
        if settings.get(key, "").lower() in bad_vals:
            add("critical", key, settings[key], msg)

    if settings.get("ssl", "").lower() in BOOL_FALSE:
        add("warning", "ssl", settings["ssl"], "TLS transport encryption (ssl) is disabled")
    if settings.get("listen_addresses", "").strip() == "*":
        add("warning", "listen_addresses", settings["listen_addresses"], "listening on all interfaces ('*'); verify pg_hba.conf and firewall rules")
    if settings.get("log_min_duration_statement", "").strip() == "0":
        add("warning", "log_min_duration_statement", settings["log_min_duration_statement"], "log_min_duration_statement = 0 logs every statement and can flood disks")
    if "max_connections" in settings:
        try:
            if int(settings["max_connections"]) > 1000:
                add("warning", "max_connections", settings["max_connections"], "max_connections > 1000; prefer connection pooling (PgBouncer)")
        except ValueError:
            add("critical", "max_connections", settings["max_connections"], "max_connections is not a valid integer")
    if "work_mem" in settings:
        wm_mb = _parse_size_to_mb(settings["work_mem"])
        if wm_mb is not None and wm_mb >= 256.0:
            add("warning", "work_mem", settings["work_mem"], "work_mem >= 256MB applies per sort/hash node per query; verify OOM headroom")
    return findings


def parse_postgresql_conf(path: str, max_bytes: int = MAX_FILE_BYTES) -> Dict[str, Any]:
    """Bounded offline parser and safety auditor for postgresql.conf."""
    validate_safe_path(path, "--conf")
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValidationError(f"config path is not a regular file: {path}")
    if st.st_size > max_bytes:
        raise ValidationError(f"config file exceeds {max_bytes // (1024 * 1024)} MiB safety cap ({st.st_size} bytes)")
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValidationError(f"config file exceeds {max_bytes // (1024 * 1024)} MiB safety cap")

    settings: Dict[str, str] = {}
    seen: Dict[str, List[Tuple[int, str]]] = {}
    includes: List[Dict[str, Any]] = []
    syntax_errors: List[Dict[str, Any]] = []

    for lineno, orig in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
        stripped = _strip_conf_comment(orig).strip()
        if not stripped:
            continue
        match = CONF_LINE_RE.match(stripped)
        if not match:
            syntax_errors.append({"line": lineno, "detail": "expected 'key = value' or directive"})
            continue
        key = match.group(1).strip().lower()
        val, ok_quote = _unquote_pg_value(match.group(2))
        if not ok_quote:
            syntax_errors.append({"line": lineno, "detail": f"malformed or unterminated value for '{key}'"})
            continue
        if key in INCLUDE_DIRECTIVES:
            includes.append({"line": lineno, "directive": key, "target": redact_secrets(val)})
            continue
        safe_val = "<redacted>" if key in REDACT_FULL_CONF_KEYS else redact_secrets(val)
        seen.setdefault(key, []).append((lineno, safe_val))
        settings[key] = safe_val

    duplicates = [
        {"key": k, "lines": [ln for ln, _ in entries], "conflicting": len({v for _, v in entries}) > 1, "effective_value": entries[-1][1]}
        for k, entries in sorted(seen.items())
        if len(entries) > 1
    ]
    findings = _evaluate_conf_hazards(settings)
    warnings: List[str] = []
    if includes:
        warnings.append(f"{len(includes)} include/include_dir directive(s) were not traversed offline; verify included files or run live pg_file_settings check")
    for dup in duplicates:
        kind = "conflicting duplicate" if dup["conflicting"] else "duplicate"
        warnings.append(f"{kind} setting '{dup['key']}' on lines {dup['lines']} (PostgreSQL uses last value: {dup['effective_value']})")
    warnings.extend(f"{f['key']}={f['value']}: {f['message']}" for f in findings if f["severity"] == "warning")

    ok = (not syntax_errors) and not any(f["severity"] == "critical" for f in findings)
    return {
        "command": "config-check",
        "mode": "offline",
        "path": path,
        "ok": ok,
        "settings_count": len(settings),
        "settings": settings,
        "includes": includes,
        "duplicates": duplicates,
        "syntax_errors": syntax_errors,
        "findings": findings,
        "warnings": warnings,
    }


def do_config_check(args: argparse.Namespace) -> Dict[str, Any]:
    if args.conf:
        try:
            return parse_postgresql_conf(args.conf, max_bytes=MAX_FILE_BYTES)
        except (OSError, ValidationError) as exc:
            return {"command": "config-check", "mode": "offline", "path": args.conf, "ok": False, "error": redact_secrets(str(exc)), "warnings": []}

    sql = (
        "SELECT json_build_object("
        "'file_errors', coalesce((SELECT json_agg(t) FROM (SELECT sourcefile, sourceline, name, "
        "CASE WHEN name = 'ssl_passphrase_command' THEN '<redacted>' ELSE setting END AS setting, applied, error "
        "FROM pg_file_settings WHERE error IS NOT NULL LIMIT 50) t), '[]'::json), "
        "'overridden_or_pending', coalesce((SELECT json_agg(t) FROM (SELECT sourcefile, sourceline, name, "
        "CASE WHEN name = 'ssl_passphrase_command' THEN '<redacted>' ELSE setting END AS setting, applied "
        "FROM pg_file_settings WHERE error IS NULL AND NOT applied LIMIT 50) t), '[]'::json), "
        "'pending_restart', coalesce((SELECT json_agg(t) FROM (SELECT name, "
        "CASE WHEN name = 'ssl_passphrase_command' THEN '<redacted>' ELSE setting END AS setting, unit, context "
        "FROM pg_settings WHERE pending_restart ORDER BY name LIMIT 50) t), '[]'::json), "
        "'key_settings', coalesce((SELECT json_object_agg(name, CASE WHEN name = 'ssl_passphrase_command' THEN '<redacted>' ELSE setting END) "
        "FROM pg_settings WHERE name IN ('fsync','full_page_writes','synchronous_commit','zero_damaged_pages',"
        "'autovacuum','ssl','listen_addresses','log_min_duration_statement','max_connections','work_mem','shared_buffers','primary_conninfo')), '{}'::json));"
    )
    probe = run_psql_json(args, sql)
    if not probe["ok"] or not isinstance(probe["data"], dict):
        return {"command": "config-check", "mode": "live", "ok": False, "error": probe.get("error") or "invalid response from psql", "warnings": []}

    data = probe["data"]
    settings = {
        k: ("<redacted>" if k in REDACT_FULL_CONF_KEYS else redact_secrets(str(v)))
        for k, v in (data.get("key_settings") or {}).items()
        if v is not None
    }
    raw_file_rows = _sanitize_records(data.get("file_errors"), ("setting", "error"))
    file_errors = [r for r in raw_file_rows if r.get("error") is not None]
    overridden_or_pending = _sanitize_records(data.get("overridden_or_pending"), ("setting",))
    overridden_or_pending.extend(r for r in raw_file_rows if r.get("error") is None)
    pending_restart = _sanitize_records(data.get("pending_restart"), ("setting",))
    findings = _evaluate_conf_hazards(settings)
    warnings: List[str] = []
    if pending_restart:
        warnings.append(f"{len(pending_restart)} setting(s) pending restart: {', '.join(str(r.get('name')) for r in pending_restart[:10])}")
    warnings.extend(f"{f['key']}={f['value']}: {f['message']}" for f in findings if f["severity"] == "warning")
    ok = (not file_errors) and not any(f["severity"] == "critical" for f in findings)
    return {
        "command": "config-check", "mode": "live", "ok": ok, "settings": settings,
        "file_errors": file_errors, "overridden_or_pending": overridden_or_pending,
        "pending_restart": pending_restart, "findings": findings, "warnings": warnings,
    }


def do_summary(args: argparse.Namespace) -> Dict[str, Any]:
    status = do_status(args)
    connections = do_connections(args)
    locks = do_locks(args)
    replication = do_replication(args)
    logs = do_logs(args) if getattr(args, "log", None) else None
    config_check = do_config_check(args) if getattr(args, "conf", None) else None

    warnings: List[str] = []
    for name, sec in (("status", status), ("connections", connections), ("locks", locks), ("replication", replication), ("logs", logs), ("config-check", config_check)):
        if sec is not None:
            warnings.extend(f"[{name}] {w}" for w in (sec.get("warnings") or []))

    checks = [status, connections, locks, replication] + [s for s in (logs, config_check) if s is not None]
    return {
        "command": "summary",
        "ok": all(bool(s["ok"]) for s in checks),
        "status": status,
        "connections": connections,
        "locks": locks,
        "replication": replication,
        "logs": logs,
        "config_check": config_check,
        "warnings": warnings,
    }


def _fmt_warnings(warnings: Sequence[str]) -> List[str]:
    return (["Warnings:"] + [f"  - {w}" for w in warnings]) if warnings else []


def format_status(res: Dict[str, Any]) -> str:
    sd, ir, srv = res["systemd"], res["pg_isready"], res.get("server")
    sd_suffix = " [skipped for remote host]" if sd.get("skipped_remote") else ("" if sd["available"] else " [unavailable]")
    lines = [
        "=== PostgreSQL Status ===",
        f"Systemd ({sd['service']}): {sd['state']}{sd_suffix}",
        f"pg_isready: {ir['state']}" + (f" ({ir['detail']})" if ir.get("detail") else ""),
    ]
    if srv:
        lines.extend([
            f"Role: {srv.get('role')} (in_recovery={srv.get('in_recovery')}) | Version: {srv.get('version')}",
            f"Connections: {srv.get('active_connections')}/{srv.get('max_connections')} | Uptime: {srv.get('uptime_seconds')}s",
            f"Database: {srv.get('current_database')} | User: {srv.get('current_user')}",
        ])
    if res.get("errors"):
        lines.extend(["Errors:"] + [f"  - {e}" for e in res["errors"]])
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append(f"Result: {'OK' if res['ok'] else 'FAILED'}")
    return "\n".join(lines)


def format_connections(res: Dict[str, Any]) -> str:
    lines = ["=== PostgreSQL Connections ==="]
    if not res["ok"]:
        return "\n".join(lines + [f"Error: {res.get('error')}", "Result: FAILED"])
    lines.append(
        f"Clients: {res['client_connections']}/{res['max_connections']} ({res['utilization_pct']}%) | "
        f"Background: {res['background_processes']} | Total backends: {res['total_connections']}"
    )
    if res["by_state"]:
        lines.append("By state: " + ", ".join(f"{r['state']}={r['count']}" for r in res["by_state"]))
    if res["long_running"]:
        lines.append(f"Long-running active queries ({len(res['long_running'])}):")
        lines.extend(
            f"  - pid={r.get('pid')} user={r.get('usename')} db={r.get('datname')} dur={r.get('duration_sec')}s query={r.get('query_preview')}"
            for r in res["long_running"][:10]
        )
    if res["idle_in_transaction"]:
        lines.append(f"Idle in transaction ({len(res['idle_in_transaction'])}):")
        lines.extend(
            f"  - pid={r.get('pid')} user={r.get('usename')} db={r.get('datname')} age={r.get('xact_sec')}s app={r.get('application_name')}"
            for r in res["idle_in_transaction"][:10]
        )
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append("Result: OK")
    return "\n".join(lines)


def format_locks(res: Dict[str, Any]) -> str:
    lines = ["=== PostgreSQL Locks ==="]
    if not res["ok"]:
        return "\n".join(lines + [f"Error: {res.get('error')}", "Result: FAILED"])
    lines.append(f"Blocked sessions: {len(res['blocked_sessions'])}")
    lines.extend(
        f"  - blocked_pid={b.get('blocked_pid')} user={b.get('blocked_user')} wait={b.get('wait_sec')}s blockers={b.get('blocking_pids')} query={b.get('blocked_query')}"
        for b in res["blocked_sessions"][:10]
    )
    if res["oldest_xact"]:
        lines.append(f"Oldest open transactions ({len(res['oldest_xact'])}):")
        lines.extend(
            f"  - pid={x.get('pid')} user={x.get('usename')} state={x.get('state')} age={x.get('xact_sec')}s"
            for x in res["oldest_xact"][:5]
        )
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append("Result: OK")
    return "\n".join(lines)


def format_replication(res: Dict[str, Any]) -> str:
    lines = ["=== PostgreSQL Replication & WAL ==="]
    if not res["ok"]:
        return "\n".join(lines + [f"Error: {res.get('error')}", "Result: FAILED"])
    lines.append(f"Role: {res['role']} | wal_level={res.get('wal_level')} | archive_mode={res.get('archive_mode')}")
    lines.append(f"Attached replicas: {len(res['replicas'])}")
    lines.extend(
        f"  - app={r.get('application_name')} addr={r.get('client_addr')} state={r.get('state')} sync={r.get('sync_state')} lag_bytes={r.get('replay_lag_bytes')} lag_sec={r.get('replay_lag_sec')}"
        for r in res["replicas"][:10]
    )
    if isinstance(res.get("wal_receiver"), dict):
        wr = res["wal_receiver"]
        lines.append(f"WAL receiver: status={wr.get('status')} sender={wr.get('sender_host')}:{wr.get('sender_port')} slot={wr.get('slot_name')} flushed_lsn={wr.get('flushed_lsn')}")
    lines.append(f"Replication slots: {len(res['replication_slots'])}")
    lines.extend(
        f"  - {s.get('slot_name')} ({s.get('slot_type')}) active={s.get('active')} wal_status={s.get('wal_status')} retained_bytes={s.get('retained_wal_bytes')}"
        for s in res["replication_slots"][:10]
    )
    if isinstance(res.get("archiver"), dict):
        arch = res["archiver"]
        lines.append(f"Archiver: archived={arch.get('archived_count')} failed={arch.get('failed_count')}")
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append("Result: OK")
    return "\n".join(lines)


def format_logs(res: Dict[str, Any]) -> str:
    lines = ["=== PostgreSQL Log Triage ==="]
    if not res["ok"]:
        return "\n".join(lines + [f"Error: {res.get('error')}", "Result: FAILED"])
    c = res["counts"]
    lines.append(f"File: {res['path']} (scanned {res['lines_scanned']} lines, {res['bytes_read']} bytes)")
    lines.append(
        f"Counts: PANIC={c['panic']} FATAL={c['fatal']} ERROR={c['error']} WARNING={c['warning']} "
        f"deadlocks={c['deadlock']} checkpoint_spikes={c['checkpoint_spikes']} conn_errors={c['connection_errors']}"
    )
    if res["recent_events"]:
        lines.append(f"Recent notable events ({len(res['recent_events'])}):")
        lines.extend(f"  [{ev['severity']}] {ev['message']}" for ev in res["recent_events"][-10:])
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append("Result: OK")
    return "\n".join(lines)


def format_config_check(res: Dict[str, Any]) -> str:
    lines = [f"=== PostgreSQL Config Check ({res.get('mode', 'unknown')}) ==="]
    if res.get("error"):
        return "\n".join(lines + [f"Error: {res['error']}", "Result: FAILED"])
    if res.get("path"):
        lines.append(f"File: {res['path']} ({res.get('settings_count', 0)} settings parsed)")
    if res.get("syntax_errors"):
        lines.extend(["Syntax errors:"] + [f"  - line {e['line']}: {e['detail']}" for e in res["syntax_errors"]])
    if res.get("file_errors"):
        lines.extend(["pg_file_settings errors:"] + [f"  - {e.get('sourcefile')}:{e.get('sourceline')} {e.get('name')}: {e.get('error')}" for e in res["file_errors"]])
    if res.get("overridden_or_pending"):
        lines.append(f"Overridden/pending file entries (non-fatal): {len(res['overridden_or_pending'])}")
    if res.get("findings"):
        lines.append(f"Findings ({len(res['findings'])}):")
        lines.extend(f"  [{f['severity'].upper()}] {f['key']}={f['value']}: {f['message']}" for f in res["findings"])
    if res.get("includes"):
        lines.append(f"Includes skipped offline: {len(res['includes'])}")
    lines.extend(_fmt_warnings(res.get("warnings") or []))
    lines.append(f"Result: {'OK' if res['ok'] else 'FAILED'}")
    return "\n".join(lines)


def format_summary(res: Dict[str, Any]) -> str:
    blocks = [
        format_status(res["status"]),
        format_connections(res["connections"]),
        format_locks(res["locks"]),
        format_replication(res["replication"]),
    ]
    if res.get("logs") is not None:
        blocks.append(format_logs(res["logs"]))
    if res.get("config_check") is not None:
        blocks.append(format_config_check(res["config_check"]))
    blocks.append(f"=== Overall Summary: {'OK' if res['ok'] else 'FAILED'} ===")
    if res.get("warnings"):
        blocks.append("\n".join(_fmt_warnings(res["warnings"])))
    return "\n\n".join(blocks)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="Emit structured JSON output")
    common.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC, help="Subprocess timeout in seconds")

    conn = argparse.ArgumentParser(add_help=False)
    conn.add_argument("--host", default=None, help="PostgreSQL host or socket directory")
    conn.add_argument("--port", type=int, default=None, help="PostgreSQL TCP port")
    conn.add_argument("--user", default=None, help="PostgreSQL role/user name")
    conn.add_argument("--database", default=None, help="PostgreSQL database name")
    conn.add_argument("--psql-bin", default="psql", help="Path or name of psql binary")
    conn.add_argument("--statement-timeout-ms", type=int, default=DEFAULT_STATEMENT_TIMEOUT_MS, help="Read-only statement_timeout in ms")

    svc = argparse.ArgumentParser(add_help=False)
    svc.add_argument("--service", default=None, help="Systemd service name (default: postgresql on local hosts)")
    svc.add_argument("--systemctl-bin", default="systemctl", help="Path or name of systemctl binary")
    svc.add_argument("--pg-isready-bin", default="pg_isready", help="Path or name of pg_isready binary")

    lim = argparse.ArgumentParser(add_help=False)
    lim.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Max detail rows/events")

    parser = argparse.ArgumentParser(prog="pg-inspect.sh", description="Read-only operational diagnostics for PostgreSQL 13-17 instances.")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    sub.add_parser("status", parents=[common, conn, svc], help="Check systemd, pg_isready, and server identity")
    p_conn = sub.add_parser("connections", parents=[common, conn, lim], help="Inspect connection watermark, long queries, and idle-in-xact")
    p_conn.add_argument("--long-query-sec", type=int, default=DEFAULT_LONG_QUERY_SEC, help="Long query/idle-in-xact threshold in seconds")
    sub.add_parser("locks", parents=[common, conn, lim], help="Inspect blocking lock chains and oldest transactions")
    sub.add_parser("replication", parents=[common, conn, lim], help="Inspect streaming replication, WAL receiver, slots, and archiver")
    p_logs = sub.add_parser("logs", parents=[common, conn, lim], help="Scan bounded PostgreSQL log tail")
    p_logs.add_argument("--log", default=None, help="Path to PostgreSQL log file")
    p_logs.add_argument("--lines", type=int, default=DEFAULT_LOG_LINES, help="Max trailing log lines to scan")
    p_conf = sub.add_parser("config-check", parents=[common, conn], help="Audit postgresql.conf offline (--conf) or live via pg_file_settings")
    p_conf.add_argument("--conf", default=None, help="Path to postgresql.conf for offline audit")
    p_sum = sub.add_parser("summary", parents=[common, conn, svc, lim], help="Run combined read-only diagnostic summary")
    p_sum.add_argument("--long-query-sec", type=int, default=DEFAULT_LONG_QUERY_SEC, help="Long query threshold in seconds")
    p_sum.add_argument("--log", default=None, help="Optional PostgreSQL log path to include")
    p_sum.add_argument("--lines", type=int, default=DEFAULT_LOG_LINES, help="Max trailing log lines when --log is set")
    p_sum.add_argument("--conf", default=None, help="Optional postgresql.conf path to include")
    return parser


def validate_args(args: argparse.Namespace) -> None:
    for attr, flag, lo, hi in (
        ("timeout", "--timeout", 1, 300),
        ("statement_timeout_ms", "--statement-timeout-ms", 100, 300000),
        ("port", "--port", 1, 65535),
        ("limit", "--limit", 1, MAX_LIMIT),
        ("long_query_sec", "--long-query-sec", 1, 86400),
        ("lines", "--lines", 1, MAX_LOG_LINES),
    ):
        if hasattr(args, attr):
            validate_int_range(getattr(args, attr), flag, minimum=lo, maximum=hi)
    if hasattr(args, "host"):
        validate_safe_token(args.host, "--host", forbid_uri=True)
    if hasattr(args, "user"):
        validate_safe_token(args.user, "--user", forbid_uri=True)
    if hasattr(args, "database"):
        validate_safe_token(args.database, "--database", forbid_uri=True, forbid_equals=True)
    for attr, flag in (
        ("psql_bin", "--psql-bin"), ("service", "--service"),
        ("systemctl_bin", "--systemctl-bin"), ("pg_isready_bin", "--pg-isready-bin"),
    ):
        if hasattr(args, attr):
            validate_safe_token(getattr(args, attr), flag)
    for attr, flag in (("log", "--log"), ("conf", "--conf")):
        if hasattr(args, attr):
            validate_safe_path(getattr(args, attr), flag)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_args(args)
    except ValidationError as exc:
        safe_err = redact_secrets(str(exc))
        if args.json:
            print(json.dumps({"command": args.subcommand, "ok": False, "error": safe_err}, indent=2))
        else:
            print(f"error: {safe_err}", file=sys.stderr)
        return 2

    handlers = {
        "status": (do_status, format_status),
        "connections": (do_connections, format_connections),
        "locks": (do_locks, format_locks),
        "replication": (do_replication, format_replication),
        "logs": (do_logs, format_logs),
        "config-check": (do_config_check, format_config_check),
        "summary": (do_summary, format_summary),
    }
    handler, formatter = handlers[args.subcommand]
    result = handler(args)
    print(json.dumps(result, indent=2) if args.json else formatter(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
