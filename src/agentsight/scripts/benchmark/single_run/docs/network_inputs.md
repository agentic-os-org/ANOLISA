# Single-run network inputs

`fault_injector.py` and `mock_llm_server.py` validate `--host` and `--port`
through `cli_inputs.py` before they create a request ledger, construct or bind
a server, load certificates, open a connection or write an evidence file.
`fault_injector.py` also validates `--watch-pid`.

## Accepted values

| Option | Accepted | Rejected |
| --- | --- | --- |
| `--host` | Bare ASCII host name or IP address: ASCII letters, digits and `.-_:%` only, no scheme, path, userinfo, brackets or query, e.g. `127.0.0.1`, `localhost` | `""`, `"   "`, `" 127.0.0.1 "`, `"local host"`, `"本地主机"`, `"https://127.0.0.1"`, `"127.0.0.1:8443"`, `"127.0.0.1/24"`, `"[127.0.0.1]"`, `"user@127.0.0.1"`, `"127.0.0.1?x"`, values containing a newline |
| `--host` (mock server) | IPv4 host name or address; IPv6 literals are rejected because `BenchmarkHTTPServer` binds `AF_INET` only | `::1`, `[::1]`, and every value rejected above |
| `--host` (fault injector) | Also accepts a bare IPv6 literal such as `::1` | `[::1]`, and every value rejected above |
| `--port` | Integer TCP port `1`–`65535` | `0`, negative values, `65536` and above |
| `--watch-pid` | Positive integer process id (`fault_injector.py` only) | `0`, negative values |

## Ordering and previous behaviour

Validation runs immediately after argument parsing and before any socket,
ledger or artifact is created. The rejected values used to fail later, or
differently, at each call site:

- `fault_injector.py` passed an out-of-range `--port` to `getaddrinfo`:
  `socket.getaddrinfo("127.0.0.1", 70000)` returns port `4464` on Linux and
  Windows, so the run dialed the wrong port, recorded connection failures,
  wrote an all-failed evidence file and exited `1`. `--port 0` recorded
  `not_sent:ConnectionRefusedError` for each protocol case and
  `failed:ConnectionRefusedError` for `tls_connect_then_close` on Linux, then
  wrote an all-failed evidence file and exited `1`. The injector only dials,
  it never binds, so it could not pick an ephemeral port.
- `mock_llm_server.py --port 0` bound an ephemeral port and still printed
  `https://<host>:0` as the listening URL; `--port 70000` raised an
  `OverflowError` from `socket.bind` while constructing the server.
- `mock_llm_server.py --host ""` bound `0.0.0.0` (all IPv4 interfaces) and
  printed `https://:<port>`; `fault_injector.py --host ""` wrote an all-failed
  evidence file. Callers that need to listen on all interfaces now pass
  `--host 0.0.0.0` explicitly, which is still accepted.
- A host with a scheme, path, userinfo, query, `host:port` or bracketed IPv4
  form reached `getaddrinfo` and raised `gaierror` (`mock_llm_server.py` only
  after `RequestRecorder` had created the ledger directory); `fault_injector.py`
  still wrote an all-failed evidence file in that case. Bracketed IPv6 `[::1]`
  also ended in an all-failed evidence file or `gaierror` at the IPv4-only
  bind; on Windows `getaddrinfo("[::1]", ...)` resolves to `::1`, so the
  injector dialed `::1` before failing.
- `mock_llm_server.py --host ::1` passed no validation and raised `gaierror`
  when the IPv4-only server class tried to bind.
- A negative `--watch-pid` reached `read_process_identity`, which returned
  `None`; the run then recorded `process_alive_before` and
  `process_alive_after` as `false` and exited `1` as a failing run, not as
  "no watcher".

## Regression tests

`scripts/benchmark/tests/test_fault_network_inputs.py` covers both entry
points: rejected values exit before any recorder, server or connection is
created, a previous evidence file stays untouched, and valid hosts, ports and
watcher ids still reach the existing code path.
