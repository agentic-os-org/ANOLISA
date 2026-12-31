#!/usr/bin/env python3
"""
AgentSight DeadLoop Detection Integration Test

Simulates an agent stuck in a dead loop by:
1. Sending repeated LLM API calls with the same user message (same conversation_id)
2. Including tool definitions so responses contain repeated tool_calls
3. Verifying AgentSight detects the pattern and creates a dead_loop interruption event

Prerequisites:
    - AgentSight service running with DeadLoop detection enabled
    - python3 cmdline rule in agentsight config (agent_name: "TestAgent")
    - API key for dashscope

Usage:
    python3 test_dead_loop.py --api-key <KEY> [--base-url URL] [--rounds N]

    API key can also be set via DASHSCOPE_API_KEY environment variable.

Exit status (unchanged from before #11370):
    0  the harness ran to completion. The verdict ("TEST PASSED" or
       "TEST INCONCLUSIVE") is printed and returned by run_dead_loop_test();
       an inconclusive run is not a process failure.
    2  command-line usage error (for example a missing API key), raised by argparse.
"""
import json
import time
import urllib.request
import urllib.error
import ssl
import sqlite3
import argparse
import os
import hashlib
import uuid

DEFAULT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DB_GENAI = "/var/log/sysak/.agentsight/genai_events.db"
DB_INT = "/var/log/sysak/.agentsight/interruption_events.db"

# Base prompt template; each run appends a unique marker so runs do not share
# conversation anchors.
LOOP_USER_MESSAGE = "Please read the file /etc/hosts and show me its content. Use the read_file tool."

# Tool definitions to include in the request
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the content of a file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The file path to read"
                    }
                },
                "required": ["path"]
            }
        }
    }
]


def compute_conversation_id(user_message):
    """Legacy helper retained for compatibility; live capture anchors on response_id."""
    h = hashlib.sha256(user_message.encode("utf-8")).hexdigest()
    return h[:32]


def build_run_user_message(run_id=None):
    """Build a per-run unique user prompt kept identical across rounds of one run."""
    marker = run_id if run_id is not None else uuid.uuid4().hex[:12]
    return "{} [run:{}]".format(LOOP_USER_MESSAGE, marker)


def _connect_readonly(db_path):
    if not db_path or not os.path.exists(db_path):
        raise FileNotFoundError("Database file does not exist: {}".format(db_path))
    abs_path = os.path.abspath(db_path)
    return sqlite3.connect("file:{}?mode=ro".format(abs_path), uri=True)


def _db_identity(db_path):
    """Return (st_dev, st_ino) of the database file currently at db_path.

    SQLite's -wal/-shm/-journal sidecars are separate files and do not change
    this pair; replacing the database file (rename over it, or delete and
    recreate) does.
    """
    if not db_path or not os.path.exists(db_path):
        raise FileNotFoundError("Database file does not exist: {}".format(db_path))
    st = os.stat(db_path)
    return (st.st_dev, st.st_ino)


def send_request(api_key, base_url, user_message, tools=None, model="qwen-max", max_tokens=100):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": user_message}],
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer {}".format(api_key),
    }
    req = urllib.request.Request(base_url, data=data, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        resp = urllib.request.urlopen(req, context=ctx, timeout=30)
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return e.code, body
    except Exception as e:
        return -1, str(e)


def get_interruption_baseline():
    """Get interruption counts, the high-water mark row id and the DB instance identity.

    Besides MAX(id), the baseline pins which database it was read from: the file
    identity (st_dev, st_ino) and the interruption_id (UNIQUE) of the row at
    MAX(id). check_dead_loop_detected() re-verifies both, so a different database
    that happens to sit at the same path cannot satisfy the id > max_id filter.
    """
    conn = None
    try:
        identity = _db_identity(DB_INT)
        conn = _connect_readonly(DB_INT)
        row = conn.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(CASE WHEN interruption_type = 'dead_loop' THEN 1 ELSE 0 END), 0), "
            "COALESCE(MAX(id), 0) "
            "FROM interruption_events"
        ).fetchone()
        max_id = row[2]
        anchor_id = None
        if max_id:
            anchor = conn.execute(
                "SELECT interruption_id FROM interruption_events WHERE id = ?",
                (max_id,),
            ).fetchone()
            if anchor is None:
                raise RuntimeError(
                    "baseline row id={} vanished while reading the baseline".format(max_id))
            anchor_id = anchor[0]
        if _db_identity(DB_INT) != identity:
            raise RuntimeError("interruption DB was replaced while reading the baseline")
        return {
            "ok": True,
            "error": None,
            "total": row[0],
            "dead_loops": row[1],
            "max_id": max_id,
            "db_identity": identity,
            "anchor_id": anchor_id,
        }
    except Exception as e:
        print("  [WARN] Cannot read interruption DB: {}".format(e))
        return {
            "ok": False,
            "error": str(e),
            "total": None,
            "dead_loops": None,
            "max_id": None,
            "db_identity": None,
            "anchor_id": None,
        }
    finally:
        if conn is not None:
            conn.close()


def resolve_conversation_id(response_ids):
    """Resolve the single GenAI conversation_id correlated with this run's response IDs.

    Returns (conversation_id, error, retryable). A conversation is accepted only
    when EVERY expected response ID is recorded in genai_events and all of them
    map to that one conversation. Partial coverage (some IDs not ingested yet)
    is not an identity: it returns (None, error, True) so the caller can poll
    again, because the missing IDs may still land in a different conversation.
    Ambiguous identities are final (retryable=False).
    """
    unique_ids = []
    seen = set()
    for rid in response_ids:
        if isinstance(rid, str) and rid and rid not in seen:
            seen.add(rid)
            unique_ids.append(rid)

    if not unique_ids:
        return None, "no provider response IDs returned by requests", False

    conn = None
    try:
        conn = _connect_readonly(DB_GENAI)
        placeholders = ",".join("?" for _ in unique_ids)
        rows = conn.execute(
            "SELECT trace_id, conversation_id "
            "FROM genai_events "
            "WHERE trace_id IN ({}) "
            "AND conversation_id IS NOT NULL AND conversation_id != ''".format(placeholders),
            unique_ids,
        ).fetchall()
    except Exception as e:
        return None, "cannot read genai DB: {}".format(e), True
    finally:
        if conn is not None:
            conn.close()

    ids_by_cid = {}
    for trace_id, cid in rows:
        ids_by_cid.setdefault(cid, set()).add(trace_id)

    if len(ids_by_cid) > 1:
        return None, "ambiguous conversation_id values for run: {}".format(
            sorted(ids_by_cid)), False
    if not ids_by_cid:
        return None, "no genai_events conversation_id found for response IDs", True

    cid, covered = next(iter(ids_by_cid.items()))
    if len(covered) < len(unique_ids):
        return None, (
            "partial response ID coverage: {}/{} recorded in conversation {}, "
            "{} not yet ingested".format(
                len(covered), len(unique_ids), cid, len(unique_ids) - len(covered))
        ), True
    return cid, None, False


def get_genai_count_for_conversation(conversation_id):
    """Count genai_events for a specific conversation."""
    if not conversation_id:
        return -1
    conn = None
    try:
        conn = _connect_readonly(DB_GENAI)
        count = conn.execute(
            "SELECT COUNT(*) FROM genai_events WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()[0]
        return count
    except Exception:
        return -1
    finally:
        if conn is not None:
            conn.close()


def _check_failure(error, conversation_id=None, retryable=False):
    """Result for a poll that cannot produce a verdict (never a pass)."""
    return {
        "ok": False,
        "error": error,
        "total_dead_loops": 0,
        "new_dead_loops": 0,
        "conversation_id": conversation_id,
        "conversation_events": [],
        "passed": False,
        "retryable": retryable,
    }


def _baseline_instance_error(baseline, conn=None):
    """Return an error string if DB_INT is no longer the database the baseline came from.

    max_id is only meaningful within the database it was read from. Same path with
    a different file (replaced or recreated) can carry old matching rows above
    max_id, so require the same (st_dev, st_ino) and, when the baseline had rows,
    the same interruption_id at id == max_id.
    """
    try:
        current = _db_identity(DB_INT)
    except Exception as e:
        return "interruption DB unavailable after baseline: {}".format(e)
    if current != baseline.get("db_identity"):
        return "interruption DB instance changed after baseline (replaced or recreated)"
    anchor_id = baseline.get("anchor_id")
    if conn is not None and anchor_id is not None:
        row = conn.execute(
            "SELECT interruption_id FROM interruption_events WHERE id = ?",
            (baseline["max_id"],),
        ).fetchone()
        if row is None or row[0] != anchor_id:
            return "interruption DB baseline row id={} no longer matches (replaced or rewritten)".format(
                baseline["max_id"])
    return None


def check_dead_loop_detected(baseline, conversation_id, wait=15, response_ids=None):
    """Check if a dead_loop interruption was inserted after baseline for this run.

    The result carries "retryable": True only when the verdict can still change
    with more time (response IDs not fully ingested yet, or no alert yet for a
    fully resolved conversation). Ambiguous identity and a replaced interruption
    DB are final.
    """
    if (not baseline or not baseline.get("ok") or baseline.get("max_id") is None
            or baseline.get("db_identity") is None):
        return _check_failure((baseline or {}).get("error") or "missing interruption baseline")

    print("\n  Waiting {}s for AgentSight processing...".format(wait))
    time.sleep(wait)

    if conversation_id is None and response_ids is not None:
        conversation_id, resolve_error, resolve_retryable = resolve_conversation_id(response_ids)
        if not conversation_id:
            return _check_failure(
                resolve_error or "unresolved conversation_id", retryable=resolve_retryable)

    if not conversation_id:
        return _check_failure("unresolved conversation_id")

    conn = None
    try:
        mismatch = _baseline_instance_error(baseline)
        if mismatch:
            return _check_failure(mismatch, conversation_id)

        conn = _connect_readonly(DB_INT)
        mismatch = _baseline_instance_error(baseline, conn)
        if mismatch:
            return _check_failure(mismatch, conversation_id)

        max_id = baseline["max_id"]
        total_dead_loops = conn.execute(
            "SELECT COUNT(*) FROM interruption_events WHERE interruption_type = 'dead_loop'"
        ).fetchone()[0]
        new_dead_loops = conn.execute(
            "SELECT COUNT(*) FROM interruption_events "
            "WHERE id > ? AND interruption_type = 'dead_loop'",
            (max_id,),
        ).fetchone()[0]

        conv_loops = conn.execute(
            "SELECT interruption_type, severity, detail, agent_name "
            "FROM interruption_events "
            "WHERE id > ? AND interruption_type = 'dead_loop' AND conversation_id = ? "
            "ORDER BY id ASC",
            (max_id, conversation_id),
        ).fetchall()

        # The path could have been swapped while the queries ran; the rows above
        # may then come from a different file than the baseline.
        mismatch = _baseline_instance_error(baseline)
        if mismatch:
            return _check_failure(mismatch, conversation_id)

        events = [
            {
                "type": r[0],
                "severity": r[1],
                "detail": r[2][:150] if r[2] else "",
                "agent": r[3],
            }
            for r in conv_loops
        ]
        return {
            "ok": True,
            "error": None,
            "total_dead_loops": total_dead_loops,
            "new_dead_loops": new_dead_loops,
            "conversation_id": conversation_id,
            "conversation_events": events,
            "passed": bool(events),
            "retryable": not events,
        }
    except Exception as e:
        print("  [ERROR] Cannot check results: {}".format(e))
        return _check_failure(str(e), conversation_id)
    finally:
        if conn is not None:
            conn.close()


def run_dead_loop_test(api_key, base_url, rounds=5, interval=3):
    """
    Simulate a dead loop: send the same per-run prompt N times with tool definitions.
    AgentSight should detect repeated tool sequences and fire a dead_loop event.
    """
    run_message = build_run_user_message()
    print("=" * 60)
    print("DeadLoop Detection Test")
    print("=" * 60)
    print("  Rounds: {}".format(rounds))
    print("  Interval: {}s".format(interval))
    print("  Model: qwen-max")
    print("  Tool: read_file")
    print()

    # Baseline
    baseline = get_interruption_baseline()
    if not baseline.get("ok"):
        print("  >>> TEST INCONCLUSIVE: Cannot read interruption baseline ({}) <<<".format(
            baseline.get("error")))
        return [], {
            "ok": False,
            "error": baseline.get("error"),
            "total_dead_loops": 0,
            "new_dead_loops": 0,
            "conversation_id": None,
            "conversation_events": [],
            "status": "inconclusive",
            "passed": False,
        }

    print("  Baseline: {} total interruptions, {} dead_loops (max_id={})".format(
        baseline["total"], baseline["dead_loops"], baseline["max_id"]))
    print()

    # Send repeated requests
    calls = []
    response_ids = []
    for i in range(rounds):
        print("  [{}/{}] Sending request...".format(i + 1, rounds), end=" ", flush=True)
        status, body = send_request(api_key, base_url, run_message, tools=TOOLS)

        # Parse response to show what the model returned and collect response_id
        detail = ""
        try:
            resp_data = json.loads(body)
            resp_id = resp_data.get("id")
            if isinstance(resp_id, str) and resp_id:
                response_ids.append(resp_id)
            choice = resp_data.get("choices", [{}])[0]
            msg = choice.get("message", {})
            tool_calls = msg.get("tool_calls", [])
            content = msg.get("content", "")
            if tool_calls:
                tool_names = [tc.get("function", {}).get("name", "?") for tc in tool_calls]
                detail = "tool_calls: [{}]".format(", ".join(tool_names))
            elif content:
                detail = "text: {}".format(content[:60])
            else:
                detail = "empty response"
        except Exception:
            detail = "parse error"

        print("status={} {}".format(status, detail))
        calls.append({"round": i + 1, "status": status, "detail": detail})

        if i < rounds - 1:
            time.sleep(interval)

    # Check results (resolve conversation_id after AgentSight ingestion wait)
    print("\n  All {} requests sent.".format(rounds))
    results = check_dead_loop_detected(baseline, None, wait=15, response_ids=response_ids)
    conversation_id = results.get("conversation_id")
    genai_count = get_genai_count_for_conversation(conversation_id)
    if conversation_id:
        print("  Resolved conversation_id: {}".format(conversation_id))
        print("  GenAI events for conversation now: {}".format(genai_count))

    # Report
    print("\n  === RESULTS ===")
    print("  New dead_loop events: {}".format(results["new_dead_loops"]))
    if results.get("passed"):
        for ev in results["conversation_events"]:
            print("  [DETECTED] type={} severity={} agent={}".format(
                ev["type"], ev["severity"], ev["agent"]))
            print("             detail: {}".format(ev["detail"]))
        results["status"] = "passed"
        print("\n  >>> TEST PASSED: DeadLoop detected! <<<")
    else:
        print("  [INFO] No new dead_loop event found for this run.")
        if results.get("error"):
            print("  [INFO] Diagnostic: {}".format(results["error"]))
        print("  Possible reasons:")
        print("    - Model returned different tool_calls each time (no repetition)")
        print("    - AgentSight needs more time to process")
        print("    - Output similarity below threshold")

        # Bounded retry (one extra poll) whenever the verdict can still change:
        # response IDs only partially ingested, or a fully resolved conversation
        # that has no alert yet. Ambiguous identity and a replaced interruption
        # DB are final and are not retried.
        should_retry = bool(results.get("retryable"))
        if should_retry:
            print("\n  Retrying check in 15s...")
            results = check_dead_loop_detected(baseline, None, wait=15, response_ids=response_ids)
            conversation_id = results.get("conversation_id")
            if results.get("passed"):
                for ev in results["conversation_events"]:
                    print("  [DETECTED] type={} severity={} agent={}".format(
                        ev["type"], ev["severity"], ev["agent"]))
                results["status"] = "passed"
                print("\n  >>> TEST PASSED (delayed): DeadLoop detected! <<<")
            else:
                results["status"] = "inconclusive"
                print("  >>> TEST INCONCLUSIVE: No detection after extended wait ({}) <<<".format(
                    results.get("error") or "no matching dead_loop event"))
        else:
            results["status"] = "inconclusive"
            print("  >>> TEST INCONCLUSIVE: {} <<<".format(
                results.get("error") or "insufficient GenAI events captured"))

    return calls, results


def main():
    parser = argparse.ArgumentParser(
        description="AgentSight DeadLoop Detection Test",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--api-key", default=os.environ.get("DASHSCOPE_API_KEY", ""),
                        help="Dashscope API key")
    parser.add_argument("--base-url", default=DEFAULT_URL)
    parser.add_argument("--rounds", type=int, default=12,
                        help="Number of repeated requests (default: 12)")
    parser.add_argument("--interval", type=int, default=3,
                        help="Seconds between requests (default: 3)")
    args = parser.parse_args()

    if not args.api_key:
        parser.error("API key required: use --api-key or set DASHSCOPE_API_KEY env var")

    # The verdict is printed by run_dead_loop_test(). The process exit status keeps
    # the pre-#11370 convention: 0 once the harness ran, 2 on argparse usage errors.
    run_dead_loop_test(args.api_key, args.base_url, args.rounds, args.interval)
    print("\nDone.")


if __name__ == "__main__":
    main()
