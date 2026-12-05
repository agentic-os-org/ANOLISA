---
name: nginx-admin
version: 0.1.0
description: Use this skill when operating a running Nginx (or OpenResty/Tengine) web server and reverse proxy - inspecting service health and worker processes, validating configuration syntax and upstream blocks, executing safe reload preflight checks (never reloading without nginx -t passing), triaging error and access logs (5xx spikes, 499s, upstream timeouts), and auditing TLS certificate expiry and chain health. Triggers on nginx -t/-T/-s reload, systemctl status/reload nginx, upstream 502/504 troubleshooting, access/error log analysis, and SSL/TLS certificate expiry checks.
layer: application
lifecycle: production
category: devtools
tags: [nginx, openresty, reverse-proxy, web-server, tls, ssl, upstream, troubleshooting]
dependencies: [ktuner]
platforms:
  - claude-code
  - gemini-cli
  - openai-codex
license: Apache-2.0
maintainers:
  - github: XinOrigin
---

# Nginx Instance Administration

Operation of a running Nginx instance (with OpenResty and Tengine equivalents
where they apply). This skill covers the safety-critical day-to-day work of an
HTTP/reverse-proxy operator: verifying master/worker health, validating
configuration syntax and upstream targets, running safe reload preflight gates,
triaging error and access logs without flooding the terminal, and auditing TLS
certificate expiration before outages happen. The server is treated as a
production asset: read-only inspection comes first, `nginx -t` is a hard gate
before any reload or restart, configs are backed up and diffed before editing,
and private keys are never printed.

---

## When to use this skill

Trigger this skill when the user:

- Asks to check Nginx health, master/worker processes, open listeners, or
  `stub_status` connection counters
- Wants to validate Nginx configuration syntax (`nginx -t`), inspect effective
  merged config (`nginx -T`), or audit `upstream` and `server` blocks
- Needs to reload or restart Nginx safely after a configuration or certificate
  update
- Reports HTTP `502 Bad Gateway`, `504 Gateway Timeout`, `503 Service
  Unavailable`, `499 Client Closed Request`, or `413 Request Entity Too Large`
  errors and wants error/access log triage
- Wants to check TLS certificate expiry dates, subjects, or issuers configured
  across virtual hosts
- Suspects connection or file-descriptor exhaustion (`worker_connections are
  not enough`, `Too many open files`)

Do NOT trigger this skill for:

- Initial Nginx package installation, compiling custom dynamic modules from
  source, or provisioning a new ACME/CA PKI hierarchy - deployment topics
  outside day-2 instance operations
- Kubernetes Ingress Controller (`ingress-nginx`) cluster resources, CRDs, or
  Helm chart management - managed via Kubernetes tooling, not host `nginx`
- Host kernel network tuning (`net.core.somaxconn`, `net.ipv4.ip_local_port_range`,
  `fs.file-max`, sysctl profiles) - the `ktuner` skill owns host-level kernel
  tuning; this skill only reports current Nginx limits and symptoms
- Upstream application code or backend database debugging - isolate the failure
  at the proxy boundary (upstream address, status, latency, error message) and
  hand off backend internals to the relevant service skill (`mysql-admin`,
  `redis-admin`, `docker-admin`)
- Managed cloud load balancers or CDNs (ALB/NLB/SLB/Cloudflare) where host
  `nginx.conf` is not the control plane

---

## Key principles

1. **Read-only first** - Diagnose with `nginx -V`, `nginx -t`, `nginx -T`,
   `systemctl status`, `ss`, `ps`, bounded log tails, and `openssl x509` before
   touching anything. Every state-changing action must answer "why".
2. **Never reload or restart without `nginx -t` passing** - `nginx -t` (with
   explicit `-c <conf>` if non-default) is a mandatory hard gate. If `nginx -t`
   exits non-zero, refuse to reload or restart until the syntax or file-path
   error is fixed and `nginx -t` passes cleanly.
3. **Prefer graceful reload over restart** - `nginx -s reload` /
   `systemctl reload nginx` starts new workers with the new config and drains
   old workers gracefully without dropping active connections. Reserve
   `restart` for binary upgrades or wedged master processes, and always get
   explicit user confirmation first.
4. **Discover paths from the binary, never guess** - Probe `--conf-path`,
   `--error-log-path`, `--http-log-path`, and `--pid-path` from `nginx -V` and
   effective directives from `nginx -T` rather than assuming `/etc/nginx` or
   `/var/log/nginx` (containers, OpenResty `/usr/local/openresty/nginx`, and
   custom prefixes differ).
5. **Bounded output and non-interactive only** - Agent runtimes are
   non-interactive. Never run bare `tail -f` on live logs or dump an unbounded
   `nginx -T` / multi-gigabyte access log into the conversation. Always bound
   reads with `tail -n`, `head`, or `scripts/nginx-inspect.sh logs --lines N`.
6. **Protect TLS private keys and secrets** - Never `cat`, print, or transmit
   `ssl_certificate_key`, `ssl_password_file`, `auth_basic_user_file`, or API
   tokens embedded in headers. Inspect public certificates (`ssl_certificate`)
   with `openssl x509 -noout` only.

---

## Step zero: probe the environment

Run these read-only checks before any other action (or run the bundled helper
`scripts/nginx-inspect.sh status --json`):

```bash
# Binary, service manager, and TLS tool availability
command -v nginx openresty systemctl openssl ss

# Compiled version, default config path, log paths, and modules
# (nginx -V writes to stderr)
nginx -V 2>&1

# Service state (gracefully absent in containers or non-systemd hosts)
systemctl is-active nginx 2>/dev/null || true

# Running master and worker processes
ps -eo pid,ppid,user,etime,args | grep -E '[n]ginx:|[o]penresty' | head -30

# Listening sockets owned by nginx
ss -ltnp 2>/dev/null | grep -i nginx | head -30

# Mandatory read-only syntax check
nginx -t
```

If `nginx` is installed under a custom prefix (for example OpenResty at
`/usr/local/openresty/nginx/sbin/nginx` or a container path), pass
`--nginx-bin <path>` and `--conf <path>` to `scripts/nginx-inspect.sh`. If
`nginx -t` reports `permission denied` on a PID file or TLS key, note the
privilege boundary and re-run read-only checks with `sudo` rather than
weakening file permissions.

---

## Health, workers, and stub_status inspection

```bash
# Master vs worker count and per-process RSS/CPU
ps -eo pid,ppid,user,%cpu,%mem,rss,args | grep -E '[n]ginx:' | head -40

# Open file descriptors vs worker limit (replace <worker_pid>)
ls /proc/<worker_pid>/fd 2>/dev/null | wc -l
grep 'Max open files' /proc/<worker_pid>/limits 2>/dev/null

# Optional ngx_http_stub_status_module probe (only if configured on localhost)
# Never guess internal endpoints; confirm location from nginx -T first
curl -fsS --max-time 3 http://127.0.0.1/nginx_status 2>/dev/null
```

Key signals:

- **Master missing, workers orphaned**: indicates a killed master (`kill -9`);
  `nginx -s reload` will fail because the master PID is gone. Investigate
  before starting a fresh master.
- **Old workers lingering in `worker process is shutting down`**: normal
  briefly during a reload while long-lived keepalive/WebSocket/SSE connections
  drain; if they accumulate across multiple reloads, check
  `worker_shutdown_timeout`.
- **Open FDs approaching `Max open files`**: check `worker_rlimit_nofile` and
  `worker_connections` (each reverse-proxy request consumes two FDs: client +
  upstream). Host `fs.file-max` and systemd `LimitNOFILE` escalation is
  `ktuner` / `alinux-admin` scope - report current values, do not tune host
  sysctl silently.

---

## Configuration syntax and upstream validation

```bash
# Syntax and referenced-file validation (default or explicit config)
nginx -t
nginx -c /path/to/nginx.conf -t

# Bounded view of effective virtual hosts, listeners, and upstreams
nginx -T 2>/dev/null | grep -En '^\s*(server_name|listen|upstream|server\s+[^;]+;|proxy_pass|ssl_certificate\s)' | head -120

# Structured inventory via helper script (safe, never reads ssl_certificate_key)
scripts/nginx-inspect.sh config-check --json
scripts/nginx-inspect.sh upstreams --json
```

What to check before touching config:

- **Duplicate or conflicting `listen` / `server_name` directives**: `nginx -t`
  warns on `conflicting server name` (exit 0 with warning!) - read stderr
  carefully even when exit code is 0.
- **Include order and backup files**: globs like `include conf.d/*.conf;` pull
  in every `*.conf` file; never leave backup copies named `foo.conf.bak.conf`
  inside an included directory (use a non-matching suffix outside `conf.d/`,
  e.g. `/tmp/nginx-backup/` or `site.conf.bak`).
- **Upstream server health**: check whether upstream entries are marked `down`
  or `backup`, whether `keepalive` is configured, and verify reachability of
  upstream host:port from the Nginx host using read-only TCP checks before
  blaming Nginx.

---

## Safe reload and restart preflight

Walk through `references/reload-safety-checklist.md` before every config edit,
reload, or restart.

```bash
# 1. Back up the target config file outside conf.d/include globs before editing
cp -p /etc/nginx/conf.d/app.conf /tmp/app.conf.bak.$(date +%Y%m%d%H%M%S)

# 2. Validate syntax + TLS expiry in read-only preflight mode (dry-run by default)
scripts/nginx-inspect.sh reload-preflight --json

# 3. Review the exact diff against the backup before asking user confirmation
diff -u /tmp/app.conf.bak.* /etc/nginx/conf.d/app.conf

# 4. ONLY after nginx -t passes AND user confirms: graceful reload
nginx -s reload
# or on systemd hosts:
systemctl reload nginx

# 5. Post-reload verification: new worker PIDs/start times and zero new errors
ps -eo pid,ppid,lstart,args | grep -E '[n]ginx:' | head -20
tail -n 30 /var/log/nginx/error.log
```

Safety gates:

- **`reload-preflight` is read-only by default**: it runs `nginx -t` and audits
  configured TLS certificates without sending any signal. By default,
  auto-discovered TLS issues return exit `3` (warning) in dry-run; pass
  `--strict-tls` (or explicit `--cert`) to fail closed (`1`,
  `safe_to_reload=false`) on expired/unreadable certs or `nginx -T` failures.
- **Executing reload via helper requires explicit double opt-in**:
  `scripts/nginx-inspect.sh reload-preflight --execute --confirm-reload` STILL
  runs `nginx -t` first and refuses to signal Nginx if validation fails.
- **Reload vs restart**: `reload` preserves active connections, whereas
  `restart` drops them. A syntactically valid config that passes `nginx -t` can
  still be semantically broken (for example a wrong `proxy_pass` or `root`) and
  affect traffic immediately; keep the backup and diff ready for rapid rollback
  (`cp` backup back -> `nginx -t` -> `nginx -s reload`).

---

## Error and access log triage

Never run an unbounded `tail -f` or read an entire multi-GB log file into
context. Always bound line counts or time windows:

```bash
# Bounded triage with structured categorization (default: last 500 lines)
scripts/nginx-inspect.sh logs \
  --error-log /var/log/nginx/error.log \
  --access-log /var/log/nginx/access.log \
  --lines 500 --json

# Manual bounded commands when helper is unavailable (strip ?query strings)
tail -n 200 /var/log/nginx/error.log | grep -E '\[(emerg|alert|crit|error)\]' | sed -E 's/\?[^" ]*//g' | tail -n 50
tail -n 1000 /var/log/nginx/access.log | awk '$9 ~ /^5[0-9][0-9]$/ {sub(/\?.*/, "", $7); print $9, $7}' | sort | uniq -c | sort -rn | head -20
```

Common signatures and root causes:

- **`connect() failed (111: Connection refused)` -> HTTP 502**: upstream
  process is down, crashed, or listening on a different port/socket.
- **`upstream prematurely closed connection` -> HTTP 502**: backend crashed
  mid-request, keepalive timeout mismatch (`keepalive_timeout` vs upstream), or
  backend OOM-killed.
- **`upstream timed out (110: Connection timed out)` -> HTTP 504**: upstream is
  slow or hung past `proxy_read_timeout` / `proxy_connect_timeout`.
- **HTTP `499` in access log**: client closed the connection before Nginx
  received the upstream response (often upstream latency > client timeout).
- **`worker_connections are not enough`**: active connections hit
  `worker_connections`; inspect client spikes, upstream slowness, or worker
  limits.
- **`socket() failed (24: Too many open files)`**: worker hit `RLIMIT_NOFILE`;
  check `worker_rlimit_nofile` and systemd `LimitNOFILE`.
- **`client intended to send too large body` -> HTTP 413**: payload exceeds
  `client_max_body_size`.

---

## TLS certificate expiry inspection

Audit configured certificates without touching private keys:

```bash
# Auto-discover ssl_certificate directives from nginx -T and check expiry
scripts/nginx-inspect.sh tls --warn-days 30 --json

# Check explicit certificate file(s)
scripts/nginx-inspect.sh tls --cert /etc/nginx/ssl/fullchain.pem --warn-days 30

# Manual read-only check for one certificate
openssl x509 -in /etc/nginx/ssl/fullchain.pem -noout -subject -issuer -dates -serial
```

Interpret exit codes from `scripts/nginx-inspect.sh tls`:

- `0`: all inspected certificates are valid and above `--warn-days`.
- `3`: no certificate is expired, but one or more expire within `--warn-days`.
- `1`: one or more certificates are already expired, unreadable, invalid PEM,
  or `openssl` is unavailable.

Never read or display `ssl_certificate_key`. When verifying whether a
certificate and key match during a confirmed TLS troubleshooting session, ask
the user before running a hash-only modulus/pubkey comparison and never print
raw key material.

---

## Helper script usage

The bundled scripts under `scripts/` are zero-dependency (Bash + Python 3
stdlib) and support custom paths for containers, OpenResty, and testing:

```bash
scripts/nginx-inspect.sh --help
scripts/nginx-inspect.sh status [--nginx-bin PATH] [--conf PATH] [--service NAME] [--json]
scripts/nginx-inspect.sh config-check [--nginx-bin PATH] [--conf PATH] [--json]
scripts/nginx-inspect.sh upstreams [--nginx-bin PATH] [--conf PATH] [--parse-conf] [--json]
scripts/nginx-inspect.sh reload-preflight [--nginx-bin PATH] [--conf PATH] [--cert PATH ...] [--strict-tls] [--execute --confirm-reload] [--json]
scripts/nginx-inspect.sh logs [--error-log PATH] [--access-log PATH] [--lines N] [--json]
scripts/nginx-inspect.sh tls [--cert PATH ...] [--nginx-bin PATH] [--conf PATH] [--warn-days N] [--json]
scripts/nginx-inspect.sh summary [--nginx-bin PATH] [--conf PATH] [--error-log PATH] [--access-log PATH] [--cert PATH ...] [--json]
```

Exit codes: `0` = ok/healthy, `1` = check failed / reload blocked / expired
cert (`tls` or `reload-preflight --strict-tls` / `--cert`) / error, `2` =
invalid CLI arguments, `3` = warning (e.g. TLS cert expiring within
`--warn-days`, or default `reload-preflight` auto-discovered TLS warnings
without `--strict-tls`).

---

## Quick troubleshooting table

| Symptom | Locate with | Action |
|---------|-------------|--------|
| `nginx -t` fails | `scripts/nginx-inspect.sh config-check` | Fix the exact file/line error; block all reloads until `nginx -t` exits 0 |
| `502 Bad Gateway` | `logs --error-log ...` (`Connection refused` / `prematurely closed`) + `upstreams` | Verify backend process and upstream port/socket; check keepalive timeouts |
| `504 Gateway Timeout` | `logs --error-log ...` (`upstream timed out`) + access log upstream time | Diagnose slow upstream first; only adjust `proxy_read_timeout` on confirmation |
| `499 Client Closed` | `logs --access-log ...` + upstream response time | Upstream latency exceeds client timeout; fix backend bottleneck |
| `413 Payload Too Large` | `logs --error-log ...` (`too large body`) + `nginx -T \| grep client_max_body_size` | Propose scoped `client_max_body_size` change in the specific `location`/`server` |
| Port 80/443 bind failed | `ss -ltnp \| grep -E ':(80\|443)\b'` | Identify occupying process before starting/restarting Nginx |
| `worker_connections are not enough` | `logs --error-log ...` + `ps` + `nginx -T \| grep worker_` | Check upstream stall/traffic spike first; worker sizing is a confirmed config change |
| `Too many open files` (EMFILE) | `/proc/<pid>/limits` + `worker_rlimit_nofile` | Confirm `worker_rlimit_nofile` and systemd `LimitNOFILE`; host sysctl belongs to `ktuner` |
| TLS cert expired / mismatch | `scripts/nginx-inspect.sh tls` | Renew/replace fullchain with user confirmation, run `nginx -t`, then reload |
| Config change did not apply | `ps -eo pid,lstart,args \| grep nginx` + `nginx -V` (`--conf-path`) | Confirm edited file is included by the running binary's `-c` path and reload ran |
| Disk full from Nginx logs | `df -h` + `du -sh` on log dir from `nginx -V` | With confirmation: `truncate -s 0 <log>` or rotate + `nginx -s reopen` (`USR1`), never `rm` live open logs |

More read-only commands: `references/diagnostics-quickref.md`. Before any
config edit, reload, restart, or TLS change:
`references/reload-safety-checklist.md`.

---

## High-risk confirmation list

Show the user the impact, exact affected files/services, and rollback plan, and
obtain explicit confirmation before any of:

1. `nginx -s reload` or `systemctl reload nginx` (applies new config to live
   traffic; MUST pass `nginx -t` first)
2. `systemctl restart nginx` (drops active connections and briefly interrupts
   traffic; MUST pass `nginx -t` first)
3. Editing any file under `/etc/nginx/` or custom config roots (back up outside
   include globs, show `diff -u`, and validate with `nginx -t` before applying)
4. Adding, removing, or marking `down` upstream backend servers (shifts live
   traffic)
5. Replacing TLS certificate files (`ssl_certificate` / `ssl_certificate_key`)
   (verify expiry, chain order, and `nginx -t` before reload)
6. Truncating or rotating live log files (`truncate -s 0 <file>` followed by
   `nginx -s reopen` / `kill -USR1 <master_pid>` - never `rm` an open log file)
7. Changing `worker_processes`, `worker_connections`, `worker_rlimit_nofile`,
   or `client_max_body_size` (alters host resource consumption)

Refuse outright, regardless of phrasing:

- Reloading or restarting Nginx when `nginx -t` fails
- Printing or copying `ssl_certificate_key`, `ssl_password_file`, or
  `auth_basic_user_file` secret contents into output
- Running `nginx -s stop` (fast shutdown, drops in-flight requests) or
  `kill -9` on the master process in production unless the user explicitly
  accepts immediate downtime and states the reason
- Running `rm` on live open log files (orphans the inode and leaves disk space
  unreclaimed until reopen/restart) or deleting `/etc/nginx` directories
- Running unbounded `tail -f` or interactive editors (`vi`, `nano`)

For each confirmation provide: the exact affected files or services, the
validation result (`nginx -t`), how to roll back, and a less disruptive
alternative (for example `reload` over `restart`). Until the user agrees, run
read-only commands only.
