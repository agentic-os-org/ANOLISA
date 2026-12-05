"""Regression tests for the devops/nginx-admin operational skill and helpers."""

from __future__ import annotations

import datetime
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "devops" / "nginx-admin"
SKILL_MD = SKILL_DIR / "SKILL.md"
WRAPPER_SH = SKILL_DIR / "scripts" / "nginx-inspect.sh"
DIAGNOSE_PY = SKILL_DIR / "scripts" / "nginx_diagnose.py"
PACKAGE_PY = ROOT / "packaging" / "raw" / "package.py"


def _load_nginx_diagnose():
    sys.dont_write_bytecode = True
    d = str(DIAGNOSE_PY.parent)
    added = d not in sys.path
    if added:
        sys.path.insert(0, d)
    try:
        import nginx_diagnose
        return nginx_diagnose
    finally:
        if added and d in sys.path:
            sys.path.remove(d)


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _fmt_openssl_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%b %d %H:%M:%S %Y GMT")


class NginxAdminSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _run_py(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(DIAGNOSE_PY), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def _run_sh(
        self, *args: str, wrapper: Path = WRAPPER_SH, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(wrapper), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def _create_mock_nginx(
        self,
        *,
        version_stderr: str = (
            "nginx version: nginx/1.26.2\n"
            "configure arguments: --prefix=/etc/nginx --conf-path=/etc/nginx/nginx.conf "
            "--error-log-path=/var/log/nginx/error.log --http-log-path=/var/log/nginx/access.log "
            "--pid-path=/run/nginx.pid --with-http_ssl_module --with-http_stub_status_module\n"
        ),
        test_rc: int = 0,
        test_stderr: str = (
            "nginx: the configuration file /etc/nginx/nginx.conf syntax is ok\n"
            "nginx: configuration file /etc/nginx/nginx.conf test is successful\n"
        ),
        dump_rc: int = 0,
        dump_stdout: str = "",
        dump_stderr: str = "",
        reload_rc: int = 0,
        log_file: Path | None = None,
        name: str = "mock-nginx",
    ) -> Path:
        invocations = log_file or (self.tmp / f"{name}_invocations.log")
        script = f"""#!{sys.executable}
import sys
args = sys.argv[1:]
with open({str(invocations)!r}, "a", encoding="utf-8") as fh:
    fh.write(repr(args) + "\\n")

if "-V" in args:
    sys.stderr.write({version_stderr!r})
    sys.exit(0)
if "-t" in args:
    sys.stderr.write({test_stderr!r})
    sys.exit({test_rc})
if "-T" in args:
    sys.stdout.write({dump_stdout!r})
    sys.stderr.write({dump_stderr!r})
    sys.exit({dump_rc})
if "-s" in args and "reload" in args:
    sys.stdout.write("reloaded\\n")
    sys.exit({reload_rc})
sys.stderr.write("unexpected args: " + repr(args) + "\\n")
sys.exit(2)
"""
        return _make_executable(self.tmp / name, script)

    def _create_mock_systemctl(
        self,
        stdout: str = "active\n",
        stderr: str = "",
        rc: int = 0,
        log_file: Path | None = None,
        name: str = "mock-systemctl",
    ) -> Path:
        invocations = log_file or (self.tmp / f"{name}_invocations.log")
        script = f"""#!{sys.executable}
import sys
with open({str(invocations)!r}, "a", encoding="utf-8") as fh:
    fh.write(repr(sys.argv[1:]) + "\\n")
sys.stdout.write({stdout!r})
sys.stderr.write({stderr!r})
sys.exit({rc})
"""
        return _make_executable(self.tmp / name, script)

    def _create_mock_openssl(self, expiry_map: dict[str, object], name: str = "mock-openssl") -> Path:
        script = f"""#!{sys.executable}
import sys
args = sys.argv[1:]
cert = None
for i, a in enumerate(args):
    if a == "-in" and i + 1 < len(args):
        cert = args[i + 1]
mapping = {expiry_map!r}
if cert not in mapping:
    sys.stderr.write("unable to load certificate: " + repr(cert) + "\\n")
    sys.exit(1)
val = mapping[cert]
if val == "ERROR":
    sys.stderr.write("Expecting: TRUSTED CERTIFICATE\\n")
    sys.exit(1)
if isinstance(val, (tuple, list)):
    not_before, not_after = val
else:
    not_before, not_after = "Jan 01 00:00:00 2025 GMT", val
sys.stdout.write(
    "subject=CN = example.com\\n"
    "issuer=CN = Test CA\\n"
    f"notBefore={{not_before}}\\n"
    f"notAfter={{not_after}}\\n"
    "serial=01AB23CD\\n"
)
sys.exit(0)
"""
        return _make_executable(self.tmp / name, script)

    def test_skill_layout_frontmatter_and_permissions(self) -> None:
        self.assertTrue(SKILL_MD.is_file())
        self.assertTrue((SKILL_DIR / "references" / "diagnostics-quickref.md").is_file())
        self.assertTrue((SKILL_DIR / "references" / "reload-safety-checklist.md").is_file())
        self.assertTrue(WRAPPER_SH.is_file())
        self.assertTrue(DIAGNOSE_PY.is_file())

        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter = text.split("---\n", 2)[1]
        for expected in (
            "name: nginx-admin",
            "version: 0.1.0",
            "layer: application",
            "lifecycle: production",
            "license: Apache-2.0",
        ):
            self.assertIn(expected, frontmatter)

        for script in (WRAPPER_SH, DIAGNOSE_PY):
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertNotEqual(mode & stat.S_IXUSR, 0, f"{script} must be owner-executable, got {oct(mode)}")
            self.assertEqual(mode & 0o002, 0, f"{script} must not be world-writable, got {oct(mode)}")

        bash_check = subprocess.run(["bash", "-n", str(WRAPPER_SH)], capture_output=True, text=True, check=False)
        self.assertEqual(bash_check.returncode, 0, bash_check.stderr)

        raw_toml = (ROOT / "component.toml").read_text(encoding="utf-8")
        manifest = tomllib.loads(raw_toml)
        adapters_by_fw = {
            adapter["framework"]: adapter
            for adapter in manifest["adapters"]
            if isinstance(adapter, dict) and "framework" in adapter
        }
        self.assertTrue({"openclaw", "hermes"}.issubset(adapters_by_fw))
        for fw in ("openclaw", "hermes"):
            matches = [
                skill
                for skill in adapters_by_fw[fw].get(fw, {}).get("skills", [])
                if isinstance(skill, dict) and skill.get("name") == "nginx-admin"
            ]
            self.assertEqual(
                matches,
                [{"name": "nginx-admin", "source": "{datadir}/skills/nginx-admin/"}],
            )

    def test_status_healthy_dead_service_and_container_systemd(self) -> None:
        mock_nginx = self._create_mock_nginx()
        sc_log = self.tmp / "sc_calls.log"
        mock_sc_active = self._create_mock_systemctl("active\n", "", 0, log_file=sc_log, name="sc-active")

        res = self._run_py("status", "--nginx-bin", str(mock_nginx), "--systemctl-bin", str(mock_sc_active), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["build"]["version"], "nginx/1.26.2")
        self.assertEqual(data["build"]["module_count"], 2)
        self.assertTrue(data["systemd"]["available"])
        self.assertTrue(data["systemd"]["active"])
        # Verify `--` separator is passed before service name
        self.assertIn(repr(["is-active", "--", "nginx"]), sc_log.read_text(encoding="utf-8"))

        # Dead systemd service (live systemd, inactive/failed) MUST fail status (exit 1)
        for state in ("inactive", "failed"):
            mock_sc_dead = self._create_mock_systemctl(f"{state}\n", "", 3, name=f"sc-{state}")
            r_dead = self._run_py("status", "--nginx-bin", str(mock_nginx), "--systemctl-bin", str(mock_sc_dead), "--json")
            self.assertEqual(r_dead.returncode, 1)
            d_dead = json.loads(r_dead.stdout)
            self.assertFalse(d_dead["ok"])
            self.assertTrue(d_dead["systemd"]["available"])
            self.assertFalse(d_dead["systemd"]["active"])
            self.assertEqual(d_dead["systemd"]["state"], state)

        # Container / non-systemd host errors degrade gracefully to unavailable (exit 0)
        for err_msg in (
            "System has not been booted with systemd as init system (PID 1). Can't operate.\n",
            "Failed to connect to bus: No such file or directory\n",
            "Failed to get D-Bus connection: Operation not permitted\n",
            "Failed to connect to system scope bus via local transport: No such file or directory\n",
        ):
            mock_sc_ctr = self._create_mock_systemctl("", err_msg, 1, name="sc-ctr")
            r_ctr = self._run_py("status", "--nginx-bin", str(mock_nginx), "--systemctl-bin", str(mock_sc_ctr), "--json")
            self.assertEqual(r_ctr.returncode, 0, r_ctr.stderr)
            d_ctr = json.loads(r_ctr.stdout)
            self.assertTrue(d_ctr["ok"])
            self.assertFalse(d_ctr["systemd"]["available"])
            self.assertEqual(d_ctr["systemd"]["state"], "unavailable")

        # Missing systemctl degrades gracefully
        r_nosc = self._run_py("status", "--nginx-bin", str(mock_nginx), "--systemctl-bin", str(self.tmp / "missing-sc"), "--json")
        self.assertEqual(r_nosc.returncode, 0, r_nosc.stderr)
        self.assertFalse(json.loads(r_nosc.stdout)["systemd"]["available"])

        # Missing nginx fails cleanly
        r_nongx = self._run_py("status", "--nginx-bin", str(self.tmp / "missing-ngx"), "--json")
        self.assertEqual(r_nongx.returncode, 1)
        self.assertFalse(json.loads(r_nongx.stdout)["nginx_available"])

    def test_parse_nginx_v_tengine_and_shlex_quoted_args(self) -> None:
        mock_tengine = self._create_mock_nginx(
            version_stderr=(
                "Tengine version: Tengine/3.1.0 (nginx/1.24.0)\n"
                "configure arguments: --prefix='/opt/my nginx' "
                "--conf-path='/opt/my nginx/nginx.conf' "
                "--with-cc-opt='-O2 -fstack-protector-strong' "
                "--with-http_ssl_module --with-http_v2_module\n"
            ),
            name="mock-tengine",
        )
        res = self._run_py(
            "status", "--nginx-bin", str(mock_tengine), "--systemctl-bin", str(self.tmp / "none"), "--json"
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        build = json.loads(res.stdout)["build"]
        self.assertEqual(build["version"], "Tengine/3.1.0 (nginx/1.24.0)")
        self.assertEqual(build["prefix"], "/opt/my nginx")
        self.assertEqual(build["conf_path"], "/opt/my nginx/nginx.conf")
        self.assertEqual(build["module_count"], 2)

    def test_config_check_warnings_failure_and_spaced_conf(self) -> None:
        invocations = self.tmp / "cfg_calls.log"
        mock_warn = self._create_mock_nginx(
            test_rc=0,
            test_stderr=(
                'nginx: [warn] conflicting server name "api.local" on 0.0.0.0:80, ignored\n'
                "nginx: configuration file /etc/nginx/nginx.conf test is successful\n"
            ),
            log_file=invocations,
        )
        spaced_conf = self.tmp / "dir with spaces" / "my nginx.conf"
        spaced_conf.parent.mkdir(parents=True)
        spaced_conf.write_text("events {}\n", encoding="utf-8")

        res = self._run_py("config-check", "--nginx-bin", str(mock_warn), "--conf", str(spaced_conf), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["warnings"]), 1)
        self.assertIn(repr(["-c", str(spaced_conf), "-t"]), invocations.read_text(encoding="utf-8"))

        mock_fail = self._create_mock_nginx(test_rc=1, test_stderr='nginx: [emerg] unexpected "}"\n', name="mock-fail")
        res_fail = self._run_py("config-check", "--nginx-bin", str(mock_fail), "--json")
        self.assertEqual(res_fail.returncode, 1)
        self.assertFalse(json.loads(res_fail.stdout)["ok"])

    def test_upstreams_lua_block_apostrophe_include_warning_and_key_redaction(self) -> None:
        secret_sentinel = "SUPER-SECRET-PRIVATE-KEY-MATERIAL-DO-NOT-PRINT"
        key_file = self.tmp / "privkey.pem"
        key_file.write_text(f"-----BEGIN PRIVATE KEY-----\n{secret_sentinel}\n-----END PRIVATE KEY-----\n", encoding="utf-8")
        cert_file = self.tmp / "fullchain.pem"
        cert_file.write_text("dummy cert\n", encoding="utf-8")

        sample_conf = f"""
http {{
    include conf.d/*.conf;
    upstream app_backend {{
        server 10.0.0.10:8080 weight=3;
        server 10.0.0.11:8080 backup;
        server 10.0.0.12:8080 down;
        keepalive 32;
    }}
    server {{
        listen 443 ssl;
        server_name api.example.com;
        add_header X-Note it's-fine;
        ssl_certificate {cert_file};
        ssl_certificate_key {key_file};
        location /lua {{
            content_by_lua_block {{
                -- Lua comment with unbalanced ' quote and }} brace
                ngx.say("{{'unbalanced'")
            }}
        }}
        location / {{
            proxy_pass http://app_backend;
        }}
    }}
}}
"""
        mock_nginx = self._create_mock_nginx(dump_stdout=sample_conf)
        res = self._run_py("upstreams", "--nginx-bin", str(mock_nginx), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(secret_sentinel, res.stdout)
        self.assertNotIn(secret_sentinel, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["upstream_count"], 1)
        self.assertEqual(data["server_count"], 1)
        self.assertEqual(data["servers"][0]["proxy_pass"], ["http://app_backend"])
        self.assertTrue(data["servers"][0]["has_ssl_key"])
        self.assertEqual(data["warnings"], [])

        # Offline --parse-conf surfaces include warning
        conf_path = self.tmp / "offline.conf"
        conf_path.write_text(sample_conf, encoding="utf-8")
        res_file = self._run_py("upstreams", "--conf", str(conf_path), "--parse-conf", "--json")
        self.assertEqual(res_file.returncode, 0, res_file.stderr)
        file_data = json.loads(res_file.stdout)
        self.assertEqual(file_data["upstream_count"], 1)
        self.assertEqual(len(file_data["warnings"]), 1)
        self.assertIn("include", file_data["warnings"][0])

    def test_reload_preflight_gates_and_fail_closed_tls(self) -> None:
        # 1. nginx -t failure blocks reload even with --execute --confirm-reload
        inv_fail = self.tmp / "reload_blocked.log"
        mock_fail = self._create_mock_nginx(test_rc=1, test_stderr="syntax error\n", log_file=inv_fail, name="ngx-fail")
        r_blk = self._run_py("reload-preflight", "--nginx-bin", str(mock_fail), "--execute", "--confirm-reload", "--json")
        self.assertEqual(r_blk.returncode, 1)
        self.assertFalse(json.loads(r_blk.stdout)["safe_to_reload"])
        self.assertNotIn("'reload'", inv_fail.read_text(encoding="utf-8"))

        # 2. --strict-tls MUST fail closed when openssl is missing
        inv_s1 = self.tmp / "strict_nossl.log"
        mock_ok = self._create_mock_nginx(test_rc=0, log_file=inv_s1, name="ngx-ok")
        r_s1 = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_ok), "--openssl-bin", str(self.tmp / "no-ssl"),
            "--strict-tls", "--execute", "--confirm-reload", "--json",
        )
        self.assertEqual(r_s1.returncode, 1)
        self.assertFalse(json.loads(r_s1.stdout)["safe_to_reload"])
        self.assertNotIn("'reload'", inv_s1.read_text(encoding="utf-8"))

        # 3. explicit --cert MUST fail closed when openssl is missing
        cert = self.tmp / "c.pem"
        cert.write_text("dummy\n", encoding="utf-8")
        r_c1 = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_ok), "--openssl-bin", str(self.tmp / "no-ssl"),
            "--cert", str(cert), "--execute", "--confirm-reload", "--json",
        )
        self.assertEqual(r_c1.returncode, 1)
        self.assertFalse(json.loads(r_c1.stdout)["safe_to_reload"])
        self.assertNotIn("'reload'", inv_s1.read_text(encoding="utf-8"))

        # 4. --strict-tls MUST fail closed when nginx -T discovery fails
        inv_s2 = self.tmp / "strict_nodump.log"
        mock_nodump = self._create_mock_nginx(test_rc=0, dump_rc=1, dump_stderr="permission denied\n", log_file=inv_s2, name="ngx-nodump")
        mock_ssl = self._create_mock_openssl({})
        r_s2 = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_nodump), "--openssl-bin", str(mock_ssl),
            "--strict-tls", "--execute", "--confirm-reload", "--json",
        )
        self.assertEqual(r_s2.returncode, 1)
        self.assertFalse(json.loads(r_s2.stdout)["safe_to_reload"])
        self.assertNotIn("'reload'", inv_s2.read_text(encoding="utf-8"))

        # 4b. Non-strict dry-run surfaces TLS discovery failure as EXIT_WARN (3)
        r_s2_warn = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_nodump), "--openssl-bin", str(mock_ssl), "--json",
        )
        self.assertEqual(r_s2_warn.returncode, 3, r_s2_warn.stderr)
        d_s2_warn = json.loads(r_s2_warn.stdout)
        self.assertTrue(d_s2_warn["ok"])
        self.assertTrue(d_s2_warn["safe_to_reload"])
        self.assertEqual(d_s2_warn["tls"]["status"], "warn")
        self.assertFalse(d_s2_warn["tls"]["ok"])
        self.assertIn("permission denied", d_s2_warn["tls"]["error"])

        r_s2_human = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_nodump), "--openssl-bin", str(mock_ssl),
        )
        self.assertEqual(r_s2_human.returncode, 3, r_s2_human.stderr)
        self.assertIn("tls: WARN", r_s2_human.stdout)
        self.assertIn("permission denied", r_s2_human.stdout)

        # 5. Dry-run, missing --confirm-reload gate, and confirmed execute
        r_dry = self._run_py("reload-preflight", "--nginx-bin", str(mock_ok), "--json")
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertTrue(json.loads(r_dry.stdout)["dry_run"])
        self.assertNotIn("'reload'", inv_s1.read_text(encoding="utf-8"))

        r_nc = self._run_py("reload-preflight", "--nginx-bin", str(mock_ok), "--execute", "--json")
        self.assertEqual(r_nc.returncode, 2)
        self.assertNotIn("'reload'", inv_s1.read_text(encoding="utf-8"))

        r_ex = self._run_py("reload-preflight", "--nginx-bin", str(mock_ok), "--execute", "--confirm-reload", "--json")
        self.assertEqual(r_ex.returncode, 0, r_ex.stderr)
        self.assertTrue(json.loads(r_ex.stdout)["reloaded"])
        self.assertIn("'reload'", inv_s1.read_text(encoding="utf-8"))

    def test_logs_triage_non_utf8_and_linear_multichunk_tail(self) -> None:
        error_log = self.tmp / "error.log"
        # Build >40 KiB error log where the last 5 lines span >16 KiB across multiple 8 KiB chunks
        filler = [f"2026/12/05 09:00:00 [notice] 1#0: filler line {i:04d} " + ("x" * 60) + "\n" for i in range(400)]
        pad = b" " + (b"A" * 4500)
        tail_events = (
            b"2026/12/05 10:00:01 [warn] 101#0: 1024 worker_connections are not enough" + pad + b"\n"
            b"2026/12/05 10:00:02 [error] 101#0: *5 upstream timed out (110: Connection timed out)" + pad + b"\n"
            b"2026/12/05 10:00:03 [error] 101#0: *6 connect() failed (111: Connection refused)" + pad + b"\n"
            b'2026/12/05 10:00:04 [crit] 101#0: *7 open() "/var/www" failed (24: Too many open files)' + pad + b"\n"
            b"2026/12/05 10:00:05 [error] 101#0: *8 client intended to send too large body: \xff\xfe\n"
        )
        self.assertGreater(len(tail_events), 16 * 1024)
        error_log.write_bytes("".join(filler).encode("utf-8") + tail_events)
        self.assertGreater(error_log.stat().st_size, 32 * 1024)

        access_log = self.tmp / "access.log"
        access_log.write_text(
            '10.0.0.1 - - [05/Dec/2026:10:00:01 +0000] "GET /health HTTP/1.1" 200 2 "-" "probe"\n'
            '10.0.0.2 - - [05/Dec/2026:10:00:02 +0000] "GET /api/orders?id=1 HTTP/1.1" 502 559 "-" "curl"\n'
            '10.0.0.3 - - [05/Dec/2026:10:00:03 +0000] "GET /api/orders?id=2 HTTP/1.1" 504 569 "-" "curl"\n'
            '10.0.0.4 - - [05/Dec/2026:10:00:04 +0000] "POST /api/pay HTTP/1.1" 499 0 "-" "app"\n'
            '10.0.0.5 - - [05/Dec/2026:10:00:05 +0000] "GET /missing HTTP/1.1" 404 153 "-" "curl"\n',
            encoding="utf-8",
        )

        res = self._run_py("logs", "--error-log", str(error_log), "--access-log", str(access_log), "--lines", "5", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        el = data["error_log"]
        self.assertEqual(el["lines_inspected"], 5)
        self.assertEqual(el["severity_counts"], {"warn": 1, "error": 3, "crit": 1})
        self.assertEqual(el["categories"]["upstream_timeout"], 1)
        self.assertEqual(el["categories"]["too_many_open_files"], 1)
        self.assertEqual(data["access_log"]["error_5xx_rate_percent"], 40.0)
        self.assertEqual(data["access_log"]["notable_statuses"]["499"], 1)

        r_miss = self._run_py("logs", "--error-log", str(self.tmp / "nope.log"), "--json")
        self.assertEqual(r_miss.returncode, 1)

    def test_tls_expiry_relative_resolution_dynamic_skip_and_dash_guard(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        prefix_dir = self.tmp / "ngx-prefix"
        (prefix_dir / "certs").mkdir(parents=True)
        rel_cert = prefix_dir / "certs" / "rel.pem"
        soon_cert = self.tmp / "soon.pem"
        exp_cert = self.tmp / "exp.pem"
        for p in (rel_cert, soon_cert, exp_cert):
            p.write_text("dummy\n", encoding="utf-8")

        mock_ssl = self._create_mock_openssl(
            {
                str(rel_cert): _fmt_openssl_utc(now + datetime.timedelta(days=90)),
                str(soon_cert): _fmt_openssl_utc(now + datetime.timedelta(days=10)),
                str(exp_cert): _fmt_openssl_utc(now - datetime.timedelta(days=3)),
            }
        )

        # Relative ssl_certificate resolves against --prefix; dynamic directives skip cleanly
        mock_nginx = self._create_mock_nginx(
            version_stderr=f"nginx version: nginx/1.26.2\nconfigure arguments: --prefix={prefix_dir}\n",
            dump_stdout=(
                "server {\n"
                "    listen 443 ssl;\n"
                "    ssl_certificate certs/rel.pem;\n"
                "    ssl_certificate /etc/ssl/$ssl_server_name.crt;\n"
                "    ssl_certificate data:$cert_pem;\n"
                "    ssl_certificate engine:pkcs11:id_01;\n"
                "}\n"
            ),
            name="ngx-rel",
        )
        r_rel = self._run_py("tls", "--nginx-bin", str(mock_nginx), "--openssl-bin", str(mock_ssl), "--json")
        self.assertEqual(r_rel.returncode, 0, r_rel.stderr)
        d_rel = json.loads(r_rel.stdout)
        self.assertEqual(d_rel["status"], "ok")
        self.assertEqual(d_rel["source"], "nginx -T")
        statuses = {c["path"]: c["status"] for c in d_rel["certificates"]}
        self.assertEqual(statuses[str(rel_cert)], "ok")
        self.assertEqual(statuses["/etc/ssl/$ssl_server_name.crt"], "skipped_dynamic")
        self.assertEqual(statuses["data:$cert_pem"], "skipped_dynamic")
        self.assertEqual(statuses["engine:pkcs11:id_01"], "skipped_dynamic")

        # Expiring soon -> exit 3; expired -> exit 1; `-` rejected cleanly -> exit 1
        r_warn = self._run_py("tls", "--openssl-bin", str(mock_ssl), "--cert", str(soon_cert), "--warn-days", "30", "--json")
        self.assertEqual(r_warn.returncode, 3)
        r_exp = self._run_py("tls", "--openssl-bin", str(mock_ssl), "--cert", str(exp_cert), "--json")
        self.assertEqual(r_exp.returncode, 1)
        r_dash = self._run_py("tls", "--openssl-bin", str(mock_ssl), "--cert", "-", "--json")
        self.assertEqual(r_dash.returncode, 1)
        self.assertIn("not allowed", json.loads(r_dash.stdout)["certificates"][0]["error"])

    def test_summary_json_and_human_output(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = self.tmp / "site.pem"
        cert.write_text("dummy\n", encoding="utf-8")
        err_log = self.tmp / "err.log"
        err_log.write_text("2026/12/05 10:00:00 [notice] 1#0: started\n", encoding="utf-8")
        mock_nginx = self._create_mock_nginx(dump_stdout=f"server {{ listen 443 ssl; ssl_certificate {cert}; }}\n")
        mock_sc = self._create_mock_systemctl("active\n", "", 0)
        mock_ssl = self._create_mock_openssl({str(cert): _fmt_openssl_utc(now + datetime.timedelta(days=60))})

        common = [
            "summary", "--nginx-bin", str(mock_nginx), "--systemctl-bin", str(mock_sc),
            "--openssl-bin", str(mock_ssl), "--error-log", str(err_log),
        ]
        r_json = self._run_py(*common, "--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        data = json.loads(r_json.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["tls"]["source"], "nginx -T")

        r_human = self._run_py(*common)
        self.assertEqual(r_human.returncode, 0, r_human.stderr)
        self.assertFalse(r_human.stdout.lstrip().startswith("{"))
        self.assertIn("summary: OK", r_human.stdout)
        self.assertIn("tls: OK (source=nginx -T)", r_human.stdout)

    def test_invalid_cli_arguments_and_service_injection_guard(self) -> None:
        for argv in (
            ("logs",),
            ("logs", "--error-log", "/tmp/a", "--lines", "0"),
            ("logs", "--error-log", "/tmp/a", "--lines", "999999"),
            ("tls", "--warn-days", "-1"),
            ("status", "--timeout", "0"),
            ("status", "--service", "--help"),
            ("status", "--service", "-q"),
            ("unknown-subcommand",),
        ):
            with self.subTest(argv=argv):
                res = self._run_py(*argv)
                self.assertEqual(res.returncode, 2, f"{argv}: {res.stdout} {res.stderr}")

    def test_shell_wrapper_symlink_spaced_paths_and_missing_python(self) -> None:
        r_help = self._run_sh("--help")
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        self.assertIn("reload-preflight", r_help.stdout)

        # Symlinked wrapper in another directory still locates nginx_diagnose.py
        link_dir = self.tmp / "bin-link"
        link_dir.mkdir()
        symlink_wrapper = link_dir / "nginx-inspect"
        symlink_wrapper.symlink_to(WRAPPER_SH)

        invocations = self.tmp / "sh_calls.log"
        mock_nginx = self._create_mock_nginx(log_file=invocations)
        spaced_conf = self.tmp / "space dir" / "nginx custom.conf"
        spaced_conf.parent.mkdir(parents=True)
        spaced_conf.write_text("events {}\n", encoding="utf-8")

        r_ok = self._run_sh(
            "config-check", "--nginx-bin", str(mock_nginx), "--conf", str(spaced_conf), "--json",
            wrapper=symlink_wrapper,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertTrue(json.loads(r_ok.stdout)["ok"])
        self.assertIn(str(spaced_conf), invocations.read_text(encoding="utf-8"))

        env = dict(os.environ, NGINX_ADMIN_PYTHON="/nonexistent/python3-missing")
        r_nopy = self._run_sh("status", env=env)
        self.assertEqual(r_nopy.returncode, 1)
        self.assertIn("python3 runtime not found", r_nopy.stderr)

    def test_raw_packaging_includes_nginx_admin_cleanly(self) -> None:
        source = self.tmp / "pkg-src"
        dest_skill = source / "devops" / "nginx-admin"
        (source / "packaging").mkdir(parents=True)
        (source / "component.toml").write_text((ROOT / "component.toml").read_text(encoding="utf-8"), encoding="utf-8")
        (source / "packaging" / "released-skills.txt").write_text("devops/nginx-admin\n", encoding="utf-8")
        for rel in (
            "SKILL.md",
            "references/diagnostics-quickref.md",
            "references/reload-safety-checklist.md",
            "scripts/nginx-inspect.sh",
            "scripts/nginx_diagnose.py",
        ):
            target = dest_skill / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((SKILL_DIR / rel).read_bytes())

        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)

        version = tomllib.loads((ROOT / "component.toml").read_text(encoding="utf-8"))["component"]["version"]
        out_dir = self.tmp / "pkg-out"
        res = subprocess.run(
            [
                sys.executable, "-B", str(PACKAGE_PY), "--source-dir", str(source),
                "--output-dir", str(out_dir), "--version", version,
                "--target-arch", "x86_64", "--epoch", "1234567890",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        archive = out_dir / f"os-skills-{version}-linux-x86_64.tar.gz"
        with tarfile.open(archive) as tar:
            files = {m.name.removeprefix("./"): m for m in tar.getmembers() if m.isfile()}
            self.assertEqual(files["share/anolisa/skills/nginx-admin/SKILL.md"].mode, 0o644)
            self.assertEqual(files["share/anolisa/skills/nginx-admin/scripts/nginx-inspect.sh"].mode, 0o755)
            self.assertEqual(files["share/anolisa/skills/nginx-admin/scripts/nginx_diagnose.py"].mode, 0o755)
            contract = tar.extractfile(files[".anolisa/component.toml"]).read().decode("utf-8")
            self.assertIn('name = "nginx-admin"', contract)

        sbom = json.loads((out_dir / f"{archive.name}.cdx.json").read_text(encoding="utf-8"))
        self.assertEqual({c["name"] for c in sbom["components"]}, set(files))

    def test_pre_subcommand_common_flags_and_parse_conf_usage(self) -> None:
        nginx_diagnose = _load_nginx_diagnose()

        parser = nginx_diagnose.build_parser()
        pre = parser.parse_args(["--json", "--conf", "/etc/nginx/staging.conf", "reload-preflight"])
        post = parser.parse_args(["reload-preflight", "--json", "--conf", "/etc/nginx/staging.conf"])
        self.assertTrue(pre.json)
        self.assertEqual(pre.conf, "/etc/nginx/staging.conf")
        self.assertTrue(post.json)
        self.assertEqual(post.conf, "/etc/nginx/staging.conf")

        r_bad = self._run_py("--json", "status", "--timeout", "0")
        self.assertEqual(r_bad.returncode, 2)
        self.assertFalse(json.loads(r_bad.stdout)["ok"])
        self.assertEqual(r_bad.stderr, "")

        for subcmd in ("upstreams", "tls", "summary"):
            r_pc = self._run_py(subcmd, "--parse-conf", "--json")
            self.assertEqual(r_pc.returncode, 2)
            self.assertIn("--parse-conf requires --conf", json.loads(r_pc.stdout)["error"])

    def test_error_log_sample_redaction_before_slicing(self) -> None:
        err_log = self.tmp / "secrets_err.log"
        pad = "a" * 240
        err_log.write_text(
            '2026/12/05 10:00:01 [error] 1#0: *1 upstream failed, request: "GET /cb?code=SECRET_OAUTH_CODE&token=Bearer_XYZ HTTP/1.1", '
            'upstream: "http://10.0.0.1:8080/hook?api_key=K123", referrer: "https://auth.example.com/login?ticket=ST-999"\n'
            f'2026/12/05 10:00:02 [error] 1#0: *2 {pad} Authorization: Bearer SECRET_JWT_AT_END Cookie: sid=SECRET_COOKIE_VAL; csrf=C999 token=TOK_VAL code=CODE_VAL\n',
            encoding="utf-8",
        )
        res = self._run_py("logs", "--error-log", str(err_log), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        samples = json.loads(res.stdout)["error_log"]["samples"]
        self.assertEqual(len(samples), 2)
        joined = "\n".join(samples)
        for secret in ("SECRET_OAUTH_CODE", "Bearer_XYZ", "K123", "ST-999", "SECRET_JWT_AT_END", "SECRET_COOKIE_VAL", "TOK_VAL", "CODE_VAL"):
            self.assertNotIn(secret, joined)
        self.assertIn('request: "GET /cb HTTP/1.1"', samples[0])
        self.assertIn('upstream: "http://10.0.0.1:8080/hook"', samples[0])
        self.assertIn('referrer: "https://auth.example.com/login"', samples[0])
        self.assertLessEqual(len(samples[1]), 300)

    def test_config_parser_vars_hash_lua_long_brackets_and_tls_includes(self) -> None:
        cert = self.tmp / "after_hash.pem"
        cert.write_text("dummy\n", encoding="utf-8")
        conf = self.tmp / "complex.conf"
        conf.write_text(
            f"""
http {{
    include conf.d/*.conf;
    init_by_lua_block {{
        --[[
        {{ unbalanced open brace in lua long comment
        ]]
        local tpl = [=[
            }} unbalanced close brace in lua long string {{
        ]=]
    }}
    upstream dyn_up {{
        server 10.0.0.5:8080;
    }}
    server {{
        listen 443 ssl;
        server_name app.example.com;
        ssl_certificate /etc/ssl/${{ssl_server_name}}.crt;
        return 301 https://example.com/#section;
        ssl_certificate {cert};
        location / {{
            proxy_pass http://${{backend}};
        }}
    }}
}}
""",
            encoding="utf-8",
        )
        r_up = self._run_py("upstreams", "--conf", str(conf), "--parse-conf", "--json")
        self.assertEqual(r_up.returncode, 0, r_up.stderr)
        d_up = json.loads(r_up.stdout)
        self.assertEqual(d_up["upstream_count"], 1)
        self.assertEqual(d_up["server_count"], 1)
        self.assertEqual(d_up["servers"][0]["proxy_pass"], ["http://${backend}"])
        self.assertEqual(d_up["ssl_certificates"], ["/etc/ssl/${ssl_server_name}.crt", str(cert)])

        now = datetime.datetime.now(datetime.timezone.utc)
        mock_ssl = self._create_mock_openssl({str(cert): _fmt_openssl_utc(now + datetime.timedelta(days=60))})
        r_tls = self._run_py("tls", "--conf", str(conf), "--parse-conf", "--openssl-bin", str(mock_ssl), "--json")
        self.assertEqual(r_tls.returncode, 0, r_tls.stderr)
        d_tls = json.loads(r_tls.stdout)
        self.assertEqual(len(d_tls["warnings"]), 1)
        self.assertIn("include", d_tls["warnings"][0])
        statuses = {c["path"]: c["status"] for c in d_tls["certificates"]}
        self.assertEqual(statuses["/etc/ssl/${ssl_server_name}.crt"], "skipped_dynamic")
        self.assertEqual(statuses[str(cert)], "ok")

        inc_only = self.tmp / "inc_only.conf"
        inc_only.write_text("http {\n    include conf.d/*.conf;\n}\n", encoding="utf-8")
        r_inc = self._run_py("tls", "--conf", str(inc_only), "--parse-conf", "--openssl-bin", str(mock_ssl), "--json")
        self.assertEqual(r_inc.returncode, 0, r_inc.stderr)
        d_inc = json.loads(r_inc.stdout)
        self.assertEqual(d_inc["status"], "no_certificates")
        self.assertEqual(len(d_inc["warnings"]), 1)
        self.assertIn("conf.d/*.conf", d_inc["warnings"][0])

    def test_nginx_v_module_filter_and_lc_all_c(self) -> None:
        lc_file = self.tmp / "lc_all.txt"
        mock_openresty = _make_executable(
            self.tmp / "mock-openresty",
            f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if "-V" in args:
    with open({str(lc_file)!r}, "w", encoding="utf-8") as fh:
        fh.write(os.environ.get("LC_ALL", ""))
    sys.stderr.write(
        "nginx version: openresty/1.25.3.1\\n"
        "configure arguments: --with-cc-opt='-O2 -I/opt/my_module/inc' "
        "--with-ld-opt='-L/opt/other_module/lib' "
        "--add-module=../ngx_http_lua_module "
        "--add-dynamic-module=../dyn_mod "
        "--with-http_ssl_module\\n"
    )
    sys.exit(0)
sys.exit(0)
""",
        )
        res = self._run_py("status", "--nginx-bin", str(mock_openresty), "--systemctl-bin", str(self.tmp / "none"), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(lc_file.read_text(encoding="utf-8"), "C")
        build = json.loads(res.stdout)["build"]
        self.assertEqual(
            build["modules"],
            ["--add-module=../ngx_http_lua_module", "--add-dynamic-module=../dyn_mod", "--with-http_ssl_module"],
        )
        self.assertEqual(build["module_count"], 3)

    def test_error_signature_linear_time_and_cr_line_split(self) -> None:
        nginx_diagnose = _load_nginx_diagnose()

        adv_log = self.tmp / "adv_err.log"
        adv_log.write_text(
            "2026/12/05 10:00:00 [error] 1#0: " + ("connect() failed " * 5000) + "\n"
            + "2026/12/05 10:00:01 [error] 1#0: " + ("open() " * 10000) + "\n",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        ok, payload = nginx_diagnose.analyze_error_log(str(adv_log), 100, 5)
        elapsed = time.monotonic() - t0
        self.assertTrue(ok)
        self.assertLess(elapsed, 0.2, f"analyze_error_log took too long: {elapsed:.4f}s")
        self.assertEqual(payload["categories"], {})

        cr_log = self.tmp / "cr_err.log"
        cr_log.write_bytes(b"2026/12/05 10:00:00 [error] 1#0: real error\n" + (b"x\r" * 5) + b"\n")
        lines = nginx_diagnose.read_tail_lines(cr_log, 2)
        self.assertEqual(len(lines), 2)
        self.assertIn("real error", lines[0])

    def test_cdpath_wrapper_human_outputs_and_live_expired_cert_block(self) -> None:
        env = dict(os.environ, CDPATH=".:/tmp")
        r_cd = subprocess.run(
            ["bash", "scripts/nginx-inspect.sh", "--help"],
            cwd=str(SKILL_DIR),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(r_cd.returncode, 0, r_cd.stderr)
        self.assertIn("reload-preflight", r_cd.stdout)

        now = datetime.datetime.now(datetime.timezone.utc)
        soon_cert = self.tmp / "soon.pem"
        exp_cert = self.tmp / "exp.pem"
        soon_cert.write_text("dummy\n", encoding="utf-8")
        exp_cert.write_text("dummy\n", encoding="utf-8")
        mock_ssl = self._create_mock_openssl(
            {
                str(soon_cert): _fmt_openssl_utc(now + datetime.timedelta(days=5)),
                str(exp_cert): _fmt_openssl_utc(now - datetime.timedelta(days=2)),
            }
        )
        inv = self.tmp / "strict_exp.log"
        mock_ngx = self._create_mock_nginx(
            dump_stdout=f"server {{ listen 443 ssl; ssl_certificate {exp_cert}; }}\n",
            log_file=inv,
            name="ngx-exp",
        )
        # Live expired cert MUST block reload under --strict-tls and explicit --cert
        r_st = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_ngx), "--openssl-bin", str(mock_ssl),
            "--strict-tls", "--execute", "--confirm-reload",
        )
        self.assertEqual(r_st.returncode, 1)
        self.assertIn("tls: FAIL", r_st.stdout)
        self.assertIn("[EXPIRED]", r_st.stdout)
        self.assertNotIn("'reload'", inv.read_text(encoding="utf-8"))

        r_ex = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_ngx), "--openssl-bin", str(mock_ssl),
            "--cert", str(exp_cert), "--execute", "--confirm-reload", "--json",
        )
        self.assertEqual(r_ex.returncode, 1)
        self.assertFalse(json.loads(r_ex.stdout)["safe_to_reload"])
        self.assertNotIn("'reload'", inv.read_text(encoding="utf-8"))

        # Summary human header renders WARN on EXIT_WARN
        mock_sc = self._create_mock_systemctl("active\n", "", 0)
        r_sum_warn = self._run_py(
            "summary", "--nginx-bin", str(mock_ngx), "--systemctl-bin", str(mock_sc),
            "--openssl-bin", str(mock_ssl), "--cert", str(soon_cert),
        )
        self.assertEqual(r_sum_warn.returncode, 3)
        self.assertIn("summary: WARN", r_sum_warn.stdout)

        # reload-preflight human output renders config_error and reload_output
        r_miss_ngx = self._run_py("reload-preflight", "--nginx-bin", str(self.tmp / "missing-nginx"))
        self.assertEqual(r_miss_ngx.returncode, 1)
        self.assertIn("config_error:", r_miss_ngx.stdout)

        mock_rel_fail = self._create_mock_nginx(reload_rc=1, name="ngx-relfail")
        r_rf = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_rel_fail), "--openssl-bin", str(self.tmp / "none"),
            "--execute", "--confirm-reload",
        )
        self.assertEqual(r_rf.returncode, 1)
        self.assertIn("reload_output: reloaded", r_rf.stdout)

    def test_quoted_cookie_redaction_not_before_future_cert_and_symlink_conf_dir(self) -> None:
        # 1. Quoted Cookie / Set-Cookie values and multi-pair cookies must redact completely
        err_log = self.tmp / "quoted_cookie_err.log"
        err_log.write_text(
            '2026/12/05 10:00:01 [error] 1#0: *1 Cookie: session="fixture-secret"\n'
            '2026/12/05 10:00:02 [error] 1#0: *2 Cookie: a=1; b="secret"; c=\'single-secret\'\n'
            '2026/12/05 10:00:03 [error] 1#0: *3 Set-Cookie: session="set-cookie-secret"; Path=/; HttpOnly\n'
            '2026/12/05 10:00:04 [error] 1#0: *4 Authorization: Bearer "auth-quoted-secret" Cookie: raw=1; tok="nested;semi"\n',
            encoding="utf-8",
        )
        r_log = self._run_py("logs", "--error-log", str(err_log), "--json")
        self.assertEqual(r_log.returncode, 0, r_log.stderr)
        samples = json.loads(r_log.stdout)["error_log"]["samples"]
        self.assertEqual(len(samples), 4)
        joined = "\n".join(samples)
        for secret in ("fixture-secret", "secret", "single-secret", "set-cookie-secret", "auth-quoted-secret", "nested;semi"):
            self.assertNotIn(secret, joined)

        # 2. Future notBefore certificate MUST fail do_tls and reload-preflight --strict-tls
        now = datetime.datetime.now(datetime.timezone.utc)
        future_cert = self.tmp / "future.pem"
        future_cert.write_text("dummy\n", encoding="utf-8")
        mock_ssl_future = self._create_mock_openssl(
            {
                str(future_cert): (
                    _fmt_openssl_utc(now + datetime.timedelta(days=10)),
                    _fmt_openssl_utc(now + datetime.timedelta(days=100)),
                )
            }
        )
        r_tls = self._run_py("tls", "--openssl-bin", str(mock_ssl_future), "--cert", str(future_cert), "--json")
        self.assertEqual(r_tls.returncode, 1)
        tls_data = json.loads(r_tls.stdout)
        self.assertFalse(tls_data["ok"])
        self.assertEqual(tls_data["status"], "fail")
        self.assertEqual(tls_data["certificates"][0]["status"], "not_yet_valid")

        inv = self.tmp / "future_reload.log"
        mock_ngx_future = self._create_mock_nginx(
            dump_stdout=f"server {{ listen 443 ssl; ssl_certificate {future_cert}; }}\n",
            log_file=inv,
            name="ngx-future",
        )
        r_strict = self._run_py(
            "reload-preflight", "--nginx-bin", str(mock_ngx_future), "--openssl-bin", str(mock_ssl_future),
            "--strict-tls", "--execute", "--confirm-reload", "--json",
        )
        self.assertEqual(r_strict.returncode, 1)
        strict_data = json.loads(r_strict.stdout)
        self.assertFalse(strict_data["ok"])
        self.assertFalse(strict_data["safe_to_reload"])
        self.assertNotIn("'reload'", inv.read_text(encoding="utf-8"))

        # 3. Symlinked --conf preserves logical Path(conf).parent before .resolve().parent
        real_dir = self.tmp / "real_etc"
        link_dir = self.tmp / "symlink_etc"
        (real_dir / "certs").mkdir(parents=True)
        (link_dir / "certs").mkdir(parents=True)
        real_conf = real_dir / "nginx.conf"
        real_conf.write_text("server { listen 443 ssl; ssl_certificate certs/site.pem; }\n", encoding="utf-8")
        link_conf = link_dir / "nginx.conf"
        link_conf.symlink_to(real_conf)

        link_cert = link_dir / "certs" / "site.pem"
        real_cert = real_dir / "certs" / "site.pem"
        link_cert.write_text("link-cert\n", encoding="utf-8")
        real_cert.write_text("real-cert\n", encoding="utf-8")

        mock_ssl_sym = self._create_mock_openssl(
            {
                str(link_cert): _fmt_openssl_utc(now + datetime.timedelta(days=90)),
                str(real_cert): _fmt_openssl_utc(now - datetime.timedelta(days=5)),
            },
            name="mock-openssl-sym",
        )
        r_sym = self._run_py(
            "tls", "--conf", str(link_conf), "--parse-conf", "--openssl-bin", str(mock_ssl_sym), "--json"
        )
        self.assertEqual(r_sym.returncode, 0, r_sym.stdout + r_sym.stderr)
        sym_data = json.loads(r_sym.stdout)
        self.assertTrue(sym_data["ok"])
        self.assertEqual(sym_data["certificates"][0]["path"], str(link_cert))
        self.assertEqual(sym_data["certificates"][0]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
