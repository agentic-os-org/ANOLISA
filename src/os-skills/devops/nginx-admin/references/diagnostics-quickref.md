# Nginx diagnostics quick reference

Read-only commands, ordered service -> config -> logs -> TLS -> limits. Safe to
run on production hosts at any time.

## Service and process state

| Command | Purpose |
|---------|---------|
| `nginx -V 2>&1` | Version, configure flags, default `--conf-path`, log paths, compiled modules |
| `systemctl status nginx --no-pager` | Service unit status, main PID, recent unit events |
| `ps -eo pid,ppid,user,%cpu,%mem,rss,lstart,args \| grep -E '[n]ginx:'` | Master and worker processes, start times (confirms reload), memory footprint |
| `ss -ltnp \| grep -i nginx` | Listening TCP ports and sockets owned by Nginx |
| `curl -fsS --max-time 3 http://127.0.0.1/nginx_status` | `stub_status` active/reading/writing/waiting counters (only if enabled) |

## Configuration and upstreams

| Command | Purpose |
|---------|---------|
| `nginx -t` | Validate default configuration syntax and referenced file existence |
| `nginx -c /path/to/nginx.conf -t` | Validate an explicit configuration file |
| `nginx -T 2>/dev/null \| grep -En '^\s*(server_name\|listen\|upstream\|proxy_pass)' \| head -120` | Bounded summary of virtual hosts, listeners, and proxy targets |
| `scripts/nginx-inspect.sh config-check --json` | Structured syntax validation result |
| `scripts/nginx-inspect.sh upstreams --json` | Structured upstream and server block inventory (redacts private keys) |
| `scripts/nginx-inspect.sh reload-preflight --json` | Read-only preflight combining `nginx -t` and TLS expiry audit |

## Bounded log triage

| Command | Purpose |
|---------|---------|
| `scripts/nginx-inspect.sh logs --error-log /var/log/nginx/error.log --access-log /var/log/nginx/access.log --lines 500 --json` | Categorized error signatures, severity counts, and HTTP status breakdown |
| `tail -n 200 /var/log/nginx/error.log \| grep -E '\[(emerg\|alert\|crit\|error)\]' \| sed -E 's/\?[^" ]*//g' \| tail -n 50` | Recent high-severity error lines (query strings stripped) |
| `tail -n 1000 /var/log/nginx/access.log \| awk '$9 ~ /^5[0-9][0-9]$/ {sub(/\?.*/, "", $7); print $9, $7}' \| sort \| uniq -c \| sort -rn \| head -20` | Top 5xx status/path pairs in the last 1000 requests (query stripped) |
| `tail -n 1000 /var/log/nginx/access.log \| awk '$9 == 499 {sub(/\?.*/, "", $7); print $7}' \| sort \| uniq -c \| sort -rn \| head -20` | Top paths experiencing client aborts (499, query stripped) |
| `df -h /var/log/nginx && du -sh /var/log/nginx/* 2>/dev/null \| sort -h \| tail -20` | Disk usage of Nginx log directory |

## TLS certificate inspection (public certs only)

| Command | Purpose |
|---------|---------|
| `scripts/nginx-inspect.sh tls --warn-days 30 --json` | Audit all `ssl_certificate` files discovered from `nginx -T` |
| `scripts/nginx-inspect.sh tls --cert /etc/nginx/ssl/fullchain.pem --warn-days 30` | Audit a specific PEM certificate file |
| `openssl x509 -in /etc/nginx/ssl/fullchain.pem -noout -subject -issuer -dates -serial` | Inspect subject, issuer, validity window, and serial |
| `openssl s_client -servername example.com -connect 127.0.0.1:443 </dev/null 2>/dev/null \| openssl x509 -noout -dates -subject` | Verify the live certificate actually served on port 443 |

## File descriptor and worker limits

| Command | Purpose |
|---------|---------|
| `grep 'Max open files' /proc/<worker_pid>/limits` | Effective `RLIMIT_NOFILE` of a running Nginx worker |
| `ls /proc/<worker_pid>/fd \| wc -l` | Current open file descriptors on one worker |
| `systemctl show nginx -p LimitNOFILE -p MainPID -p ExecReload` | Effective systemd limits and reload command |
