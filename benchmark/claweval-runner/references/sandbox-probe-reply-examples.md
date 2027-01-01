# Sandbox /exec readiness probe examples

The probe posts to `<sandbox_url>/exec` with
`{"command": "echo ok", "timeout_seconds": 5}` and sleeps between failures
using the backoff tuple `(1, 2, 4, 4, 4)`.

## Reply outcomes

| Reply | Outcome |
|---|---|
| `200 {"stdout": "ok"}` | success |
| `200 {"stdout": " ok\n", "exit_code": 0}` | success |
| `200 {"stdout": "ok", "exit_code": 1}` | failed attempt |
| `200 {"stdout": 123}` | failed attempt |
| `200 ["not", "a", "dict"]` | failed attempt |
| `503 {"error": "starting"}` | failed attempt, body not parsed |

## Unreadable reply failures

| Failure | Outcome |
|---|---|
| `response.json()` raises `RecursionError` | failed attempt |
| `response.json()` raises `OSError` or `PermissionError` | failed attempt |
| `status_code` access raises `PermissionError` | failed attempt |
| `httpx.post()` raises `httpx.InvalidURL` | failed attempt |
| `httpx.post()` raises `httpx.ConnectError` | failed attempt |
| `httpx.post()` raises `TypeError` | propagates immediately |

## Attempt limits

- Two failed attempts with `max_attempts=2` sleep once for 1 second and then
  raise `TimeoutError` mentioning `after 2 attempts`.
- Six failed attempts with `max_attempts=6` sleep `[1, 2, 4, 4, 4]`.
