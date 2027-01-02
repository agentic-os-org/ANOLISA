# Sandbox /exec readiness probe contract

`ce_runner.sandbox_helpers._probe_exec()` verifies that a started sandbox
container can execute commands after `/health` responds. Each attempt posts
`{"command": "echo ok", "timeout_seconds": 5}` to `<sandbox_url>/exec` and
retries with the existing backoff `(1, 2, 4, 4, 4)` seconds until
`max_attempts` is reached.

## Retryable failures

Transport errors and unreadable replies count as failed attempts instead of
aborting container startup:

- `httpx.HTTPError` transport and decoding failures
- `httpx.InvalidURL` from a malformed sandbox URL or endpoint
- `OSError` and `PermissionError` while reading a reply or body
- `ValueError` decoding errors, including JSON and Unicode failures
- `RuntimeError` and `RecursionError` from deeply nested or unreadable JSON

A failed attempt logs the existing retry message and sleeps for the next
backoff interval. After the final attempt, `_probe_exec()` raises
`TimeoutError` naming the sandbox URL and attempt count. Non-retryable
exceptions continue to propagate.

## Unchanged reply rules

- A reply succeeds only when `status_code == 200` and the parsed body is a
  mapping whose `stdout.strip() == "ok"`.
- `exit_code` may be absent or `0`; an explicit non-zero value, boolean, or
  non-integer fails the attempt.
- Non-200 replies fail without parsing the body.
- `max_attempts < 1` raises `ValueError` before any request is sent.

## Verification coverage

- `tests/test_sandbox_probe_unreadable_replies.py` covers recursion, OS, permission, status, and JSON body failures plus stdout and exit-code rules.
- `tests/test_sandbox_probe_url_and_os_errors.py` covers invalid URLs, transport errors, backoff schedules, retry limits, and propagation.
