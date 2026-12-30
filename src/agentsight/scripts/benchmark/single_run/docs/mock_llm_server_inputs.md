# Mock LLM server endpoint inputs

`mock_llm_server.py` validates `--host` and `--port` before it builds the TLS
context, the request recorder or the HTTP server socket.

## Accepted values

| Option | Accepted | Rejected |
| --- | --- | --- |
| `--host` | Non-empty host text without surrounding or inner whitespace and without control characters, e.g. `127.0.0.1`, `::1`, `localhost` | `""`, `"   "`, `" 127.0.0.1 "`, `"local host"`, values containing a newline |
| `--port` | Integer TCP port `1`–`65535` | `0` (an ephemeral port would be chosen while the printed URL still showed `:0`), negative values, `65536` and above |

## Ordering

The check runs right after argument parsing, so a bad endpoint exits with a
readable message and leaves the request ledger directory untouched instead of
failing later inside `BenchmarkHTTPServer` or `ssl`.

## Regression tests

`scripts/benchmark/tests/test_mock_server_endpoint_inputs.py` covers the
rejected values for both options and confirms that valid endpoints still reach
the existing server startup path.
