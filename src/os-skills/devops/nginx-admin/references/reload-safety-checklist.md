# Reload and configuration safety checklist

Walk through this checklist before editing any Nginx configuration file,
reloading or restarting the service, swapping TLS certificates, or rotating
logs. If any item fails, stop and return to read-only diagnostics.

## Before editing configuration

- [ ] Target config file confirmed to be included by the running binary
      (`nginx -V` `--conf-path` and `nginx -T` `# configuration file ...:`
      headers)
- [ ] Backup created with permissions preserved (`cp -p`) OUTSIDE any
      `include *.conf;` glob directory (for example `/tmp/nginx-backup/` or
      with a `.bak` suffix that does not match `*.conf`)
- [ ] Exact `diff -u` between backup and proposed edit reviewed with the user
- [ ] No hardcoded secrets, upstream credentials, or private key material added
      to world-readable config files

## Before reload (`nginx -s reload` / `systemctl reload nginx`)

- [ ] `nginx -t` (with explicit `-c <conf>` if non-default) passed with exit
      code `0`
- [ ] `nginx -t` stderr checked for warnings (such as `conflicting server name`
      or deprecated directives), not just exit status
- [ ] `scripts/nginx-inspect.sh reload-preflight --json` reports
      `safe_to_reload: true` and no expired TLS certificates
- [ ] Running master PID confirmed alive (`ps -eo pid,ppid,args | grep '[n]ginx:'`)
- [ ] Explicit user confirmation obtained with the rollback command ready
      (`cp -p <backup> <target> && nginx -t && nginx -s reload`)

## Before restart (`systemctl restart nginx`)

- [ ] Confirmed that graceful `reload` is insufficient (for example, binary
      upgrade, listen socket option change requiring rebind, or dead master)
- [ ] `nginx -t` passed with exit code `0`
- [ ] User explicitly acknowledged the brief connection drop caused by restart

## Before swapping TLS certificates

- [ ] New certificate chain verified with `scripts/nginx-inspect.sh tls --cert <path>`
      (valid dates, expected subject/SAN, non-expired)
- [ ] Private key file permissions restricted (e.g. `0600` owned by root) and
      key contents NEVER printed to output
- [ ] `nginx -t` passed after pointing config at the new certificate path

## Before log truncation or rotation

- [ ] Log path confirmed from `nginx -V` / `nginx -T` and disk pressure verified
      with `df -h`
- [ ] Using `truncate -s 0 <log>` (or logrotate + `nginx -s reopen` /
      `kill -USR1 <master_pid>`), NEVER `rm` on an open log file
- [ ] User confirmed loss of the truncated log tail (or archived copy saved)

## After reload or change

- [ ] Worker start times updated (`ps -eo pid,ppid,lstart,args | grep '[n]ginx:'`)
      and no workers stuck indefinitely in `shutting down`
- [ ] Recent error log tail (`tail -n 30 <error_log>`) shows no new
      `emerg`/`alert`/`crit`/`error` entries
- [ ] Target HTTP/HTTPS endpoint responds as expected

## Never (refuse outright, no checklist)

- Reloading or restarting Nginx when `nginx -t` fails
- Printing `ssl_certificate_key`, `ssl_password_file`, or
  `auth_basic_user_file` contents
- Running `nginx -s stop` or `kill -9` on the master process in production
  without explicit outage acceptance
- Deleting live open log files with `rm` or removing `/etc/nginx`
- Running unbounded `tail -f` or interactive editors
