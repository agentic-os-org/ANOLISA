# Benchmark worker JSON safety

The resident L2/L3 headroom workers and the L1 component helper read JSON from
line-oriented inputs. Deeply nested lines, oversized integer literals, malformed
syntax, and non-object values are treated as bad requests: the worker returns an
error response and continues serving later lines. The L1 search-header decoder
likewise ignores unreadable `File=` headers and keeps processing the remaining
output.
