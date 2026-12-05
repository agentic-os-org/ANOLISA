"""Regression, security-invariant, and packaging tests for devops/postgres-admin."""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "devops" / "postgres-admin"
SKILL_MD = SKILL_DIR / "SKILL.md"
REF_QUICKREF = SKILL_DIR / "references" / "diagnostics-quickref.md"
REF_CHECKLIST = SKILL_DIR / "references" / "tuning-safety-checklist.md"
INSPECT_SH = SKILL_DIR / "scripts" / "pg-inspect.sh"
DIAGNOSE_PY = SKILL_DIR / "scripts" / "pg_diagnose.py"
PACKAGE_PY = ROOT / "packaging" / "raw" / "package.py"


def _load_diagnose_module():
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("pg_diagnose_test_mod", DIAGNOSE_PY)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _parse_frontmatter(markdown: str) -> dict:
    lines = markdown.splitlines()
    assert lines and lines[0].strip() == "---", "missing opening YAML frontmatter delimiter"
    end = lines.index("---", 1)
    result = {}
    current_list_key = None
    for raw in lines[1:end]:
        if not raw.strip():
            continue
        if raw.startswith("  - "):
            assert current_list_key is not None
            result[current_list_key].append(raw.strip()[2:].strip())
            continue
        current_list_key = None
        key, _, val = raw.partition(":")
        key, val = key.strip(), val.strip()
        if not val:
            result[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            result[key] = [item.strip() for item in val[1:-1].split(",") if item.strip()]
        else:
            result[key] = val
    return result


class PostgresAdminStructureAndPackagingTests(unittest.TestCase):
    def test_permissions_are_umask_safe(self):
        for script in (INSPECT_SH, DIAGNOSE_PY):
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertEqual(mode & 0o700, 0o700, f"{script.name} must be owner-rwx: {oct(mode)}")
            self.assertEqual(mode & 0o002, 0, f"{script.name} must not be world-writable: {oct(mode)}")
        for doc in (SKILL_MD, REF_QUICKREF, REF_CHECKLIST):
            mode = stat.S_IMODE(doc.stat().st_mode)
            self.assertEqual(mode & 0o111, 0, f"{doc.name} must not be executable: {oct(mode)}")
            self.assertEqual(mode & 0o002, 0, f"{doc.name} must not be world-writable: {oct(mode)}")

    def test_skill_frontmatter_and_references(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        fm = _parse_frontmatter(text)
        self.assertEqual(fm["name"], "postgres-admin")
        self.assertEqual(fm["version"], "0.1.0")
        self.assertEqual(fm["layer"], "application")
        self.assertEqual(fm["lifecycle"], "production")
        self.assertEqual(fm["category"], "devtools")
        self.assertEqual(fm["dependencies"], ["ktuner"])
        self.assertEqual(fm["license"], "Apache-2.0")
        self.assertIn("postgresql", fm["tags"])
        self.assertEqual(fm["platforms"], ["claude-code", "gemini-cli", "openai-codex"])
        self.assertTrue(fm["maintainers"])
        for marker in ("default_transaction_read_only=on", "pg_reload_conf()", "pg_stat_checkpointer"):
            self.assertIn(marker, text)
        self.assertTrue(REF_QUICKREF.read_text(encoding="utf-8").strip())
        self.assertTrue(REF_CHECKLIST.read_text(encoding="utf-8").strip())

    def test_manifest_and_bilingual_readme_registration(self):
        manifest = tomllib.loads((ROOT / "component.toml").read_text(encoding="utf-8"))
        adapters = {entry["framework"]: entry for entry in manifest.get("adapters", [])}
        for fw in ("openclaw", "hermes"):
            skills = adapters.get(fw, {}).get(fw, {}).get("skills", [])
            matches = [s for s in skills if s.get("name") == "postgres-admin"]
            self.assertEqual(len(matches), 1, f"expected 1 postgres-admin entry in {fw}")
            self.assertEqual(matches[0]["source"], "{datadir}/skills/postgres-admin/")

        for readme_name, heading in (("README.md", "### DevOps"), ("README_zh.md", "### 开发运维")):
            content = (ROOT / readme_name).read_text(encoding="utf-8")
            section = content.split(heading, 1)[1].split("### ", 1)[0]
            names = [line.split("**")[1] for line in section.splitlines() if line.startswith("- **")]
            self.assertIn("postgres-admin", names, f"missing in {readme_name}")

    def test_raw_packaging_and_cyclonedx_sbom_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp) / "src", Path(tmp) / "out"
            (root / "packaging").mkdir(parents=True)
            shutil.copy2(ROOT / "component.toml", root / "component.toml")
            shutil.copytree(
                SKILL_DIR,
                root / "devops" / "postgres-admin",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (root / "packaging" / "released-skills.txt").write_text("devops/postgres-admin\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)

            version = tomllib.loads((root / "component.toml").read_text(encoding="utf-8"))["component"]["version"]
            res = subprocess.run(
                [sys.executable, "-B", str(PACKAGE_PY), "--source-dir", str(root), "--output-dir", str(out),
                 "--version", version, "--target-arch", "x86_64", "--epoch", "1234567890"],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            archive = out / f"os-skills-{version}-linux-x86_64.tar.gz"
            with tarfile.open(archive) as tar:
                files = {m.name.removeprefix("./"): m for m in tar.getmembers() if m.isfile()}
            expected = {
                ".anolisa/component.toml",
                "share/anolisa/skills/postgres-admin/SKILL.md",
                "share/anolisa/skills/postgres-admin/references/diagnostics-quickref.md",
                "share/anolisa/skills/postgres-admin/references/tuning-safety-checklist.md",
                "share/anolisa/skills/postgres-admin/scripts/pg-inspect.sh",
                "share/anolisa/skills/postgres-admin/scripts/pg_diagnose.py",
            }
            self.assertEqual(set(files), expected)
            for name, member in files.items():
                self.assertEqual(member.mode, 0o755 if name.endswith((".sh", ".py")) else 0o644)
            sbom = json.loads((out / f"{archive.name}.cdx.json").read_text(encoding="utf-8"))
            self.assertEqual({c["name"] for c in sbom["components"]}, expected)


class PostgresDiagnoseSafetyAndBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = Path(self.tmp.name)
        self.bin_dir = self.workdir / "bin"
        self.bin_dir.mkdir()
        self.mod = _load_diagnose_module()

    def _run_wrapper(self, argv, env_extra=None, wrapper=None):
        env = dict(os.environ)
        env["PG_ADMIN_PYTHON"] = sys.executable
        if env_extra:
            env.update(env_extra)
        return subprocess.run([str(wrapper or INSPECT_SH), *argv], capture_output=True, text=True, env=env)

    def _make_psql_stub(self, response_map: dict, record_file: Path = None) -> Path:
        payload_json = json.dumps(response_map)
        script = textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            record = {str(record_file)!r}
            if record and record != 'None':
                entry = {{
                    "argv": sys.argv[1:],
                    "PGOPTIONS": os.environ.get("PGOPTIONS"),
                    "PGCONNECT_TIMEOUT": os.environ.get("PGCONNECT_TIMEOUT"),
                    "PAGER": os.environ.get("PAGER"),
                }}
                with open(record, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\\n")
            sql = sys.argv[sys.argv.index("-c") + 1] if "-c" in sys.argv else ""
            responses = json.loads({payload_json!r})
            for marker, payload in responses.items():
                if marker in sql:
                    if isinstance(payload, dict) and "__stderr__" in payload:
                        sys.stderr.write(payload["__stderr__"])
                        sys.exit(payload.get("__rc__", 1))
                    print(json.dumps(payload))
                    sys.exit(0)
            sys.stderr.write("unexpected SQL in stub\\n")
            sys.exit(2)
            """
        )
        return _write_executable(self.bin_dir / "psql", script)

    def _make_isready_stub(self, rc: int = 0, stdout: str = "/var/run/postgresql:5432 - accepting connections\n") -> Path:
        return _write_executable(
            self.bin_dir / "pg_isready",
            f"#!{sys.executable}\nimport sys\nsys.stdout.write({stdout!r})\nsys.exit({rc})\n",
        )

    def _make_systemctl_stub(self, rc: int = 0, stdout: str = "active\n", stderr: str = "", record_file: Path = None) -> Path:
        script = textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            record = {str(record_file)!r}
            if record and record != 'None':
                with open(record, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(sys.argv[1:]) + "\\n")
            sys.stdout.write({stdout!r})
            sys.stderr.write({stderr!r})
            sys.exit({rc})
            """
        )
        return _write_executable(self.bin_dir / "systemctl", script)

    def test_symlinked_wrapper_and_readonly_pgoptions_enforcement(self):
        record_psql = self.workdir / "psql_calls.jsonl"
        record_ctl = self.workdir / "ctl_calls.jsonl"
        psql_stub = self._make_psql_stub(
            {
                "pg_postmaster_start_time": {
                    "version": "PostgreSQL 16.4 on x86_64-pc-linux-gnu", "server_version_num": 160004,
                    "in_recovery": False, "uptime_seconds": 86400, "current_database": "postgres",
                    "current_user": "monitor", "max_connections": 200, "active_connections": 12,
                    "config_file": "/etc/postgresql/16/main/postgresql.conf",
                    "data_directory": "/var/lib/postgresql/16/main",
                }
            },
            record_file=record_psql,
        )
        symlink = self.workdir / "pg-inspect-link"
        symlink.symlink_to(INSPECT_SH)

        res = self._run_wrapper(
            [
                "status", "--json", "--service", "postgresql@16-main", "--host", "127.0.0.1",
                "--port", "5432", "--user", "monitor", "--database", "postgres",
                "--statement-timeout-ms", "4500", "--psql-bin", str(psql_stub),
                "--pg-isready-bin", str(self._make_isready_stub(rc=0)),
                "--systemctl-bin", str(self._make_systemctl_stub(rc=0, stdout="active\n", record_file=record_ctl)),
            ],
            env_extra={"PGOPTIONS": "-c default_transaction_read_only=off", "PGPASSWORD": "SuperSecretEnvPassword99!"},
            wrapper=symlink,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["server"]["role"], "primary")
        self.assertNotIn("SuperSecretEnvPassword99!", res.stdout + res.stderr)

        psql_call = json.loads(record_psql.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(psql_call["PGOPTIONS"], "-c default_transaction_read_only=on -c statement_timeout=4500")
        self.assertEqual(psql_call["PGCONNECT_TIMEOUT"], "5")
        self.assertIn("-X", psql_call["argv"])
        self.assertIn("ON_ERROR_STOP=1", psql_call["argv"])
        self.assertEqual(
            json.loads(record_ctl.read_text(encoding="utf-8").splitlines()[0]),
            ["is-active", "--", "postgresql@16-main"],
        )

    def test_arg_injection_and_stdin_dash_guards(self):
        for argv in (
            ["status", "--service=-evil"], ["status", "--host=-h"], ["status", "--user=-U"],
            ["status", "--database=-d"], ["config-check", "--conf", "-"], ["logs", "--log", "-"],
            ["status", "--port", "70000"],
        ):
            res = self._run_wrapper(argv)
            self.assertEqual(res.returncode, 2, f"expected exit 2 for {argv}, got {res.returncode}")

    def test_container_systemd_degrades_while_dead_service_and_isready_fail_status(self):
        psql_stub = self._make_psql_stub(
            {
                "pg_postmaster_start_time": {
                    "version": "PostgreSQL 17.0", "server_version_num": 170000, "in_recovery": False,
                    "uptime_seconds": 120, "current_database": "postgres", "current_user": "postgres",
                    "max_connections": 100, "active_connections": 3, "config_file": None, "data_directory": None,
                }
            }
        )
        ok_isready = self._make_isready_stub(rc=0)

        for err_msg in (
            "System has not been booted with systemd as init system (PID 1). Can't operate.\n",
            "Failed to connect to bus: No such file or directory\n",
        ):
            ctl = self._make_systemctl_stub(rc=1, stdout="", stderr=err_msg)
            res = self._run_wrapper(["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(ctl)])
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertTrue(data["ok"])
            self.assertFalse(data["systemd"]["available"])
            self.assertEqual(data["systemd"]["state"], "unavailable")

        for dead_state in ("inactive", "failed"):
            dead_ctl = self._make_systemctl_stub(rc=3, stdout=f"{dead_state}\n")
            res = self._run_wrapper(["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(dead_ctl)])
            self.assertEqual(res.returncode, 1, f"dead state {dead_state} must fail")
            payload = json.loads(res.stdout)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["systemd"]["available"])
            self.assertEqual(payload["systemd"]["state"], dead_state)

        bad_isready = self._make_isready_stub(rc=1, stdout="localhost:5432 - rejecting connections\n")
        live_ctl = self._make_systemctl_stub(rc=0, stdout="active\n")
        res = self._run_wrapper(["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(bad_isready), "--systemctl-bin", str(live_ctl)])
        self.assertEqual(res.returncode, 1)
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["pg_isready"]["state"], "rejecting")

    def test_secret_redaction_in_replication_errors_and_pgpassword(self):
        secret_pw, env_pw = "ReplicaSecret#2026", "EnvOnlySecret!88"
        psql_stub = self._make_psql_stub(
            {
                "pg_stat_replication": {
                    "in_recovery": True, "wal_level": "replica", "archive_mode": "on",
                    "max_wal_senders": 10, "max_replication_slots": 10, "replicas": [],
                    "wal_receiver": {
                        "status": "streaming", "sender_host": "10.0.0.10", "sender_port": 5432,
                        "slot_name": "slot_a", "receive_start_lsn": "0/3000000", "written_lsn": "0/3001000",
                        "flushed_lsn": "0/3001000", "conninfo": f"user=repl password='{secret_pw}' host=10.0.0.10",
                    },
                    "replication_slots": [
                        {"slot_name": "stale_cdc", "slot_type": "logical", "active": False, "wal_status": "extended", "retained_wal_bytes": 536870912}
                    ],
                    "archiver": {"archived_count": 40, "failed_count": 2, "last_archived_wal": "0001", "last_failed_wal": "0002", "last_failed_time": "2026-12-05"},
                },
                "pg_postmaster_start_time": {
                    "__stderr__": f"psql: error: connection to postgresql://admin:{secret_pw}@10.0.0.10/db failed PGPASSWORD={env_pw}\n",
                    "__rc__": 2,
                },
            }
        )
        res = self._run_wrapper(["replication", "--json", "--psql-bin", str(psql_stub)], env_extra={"PGPASSWORD": env_pw})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(secret_pw, res.stdout)
        self.assertNotIn(env_pw, res.stdout)
        data = json.loads(res.stdout)
        self.assertIn("password=<redacted>", data["wal_receiver"]["conninfo"])
        self.assertTrue(any("stale_cdc" in w for w in data["warnings"]))
        self.assertTrue(any("archiver" in w.lower() for w in data["warnings"]))

        err_res = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(self._make_isready_stub(rc=0)),
             "--systemctl-bin", str(self._make_systemctl_stub(rc=0, stdout="active\n"))],
            env_extra={"PGPASSWORD": env_pw},
        )
        self.assertEqual(err_res.returncode, 1)
        self.assertNotIn(secret_pw, err_res.stdout + err_res.stderr)
        self.assertNotIn(env_pw, err_res.stdout + err_res.stderr)
        self.assertIn("<redacted>", err_res.stdout)

    def test_bounded_log_tail_utf8_replace_and_signal_extraction(self):
        log_file = self.workdir / "postgresql.log"
        filler = b"2026-12-05 09:00:00 UTC [100] LOG:  normal statement activity line\n" * 3500
        tail_bytes = (
            b"2026-12-05 10:00:01 UTC [201] ERROR:  deadlock detected \xff\xfe bad bytes\n"
            b"2026-12-05 10:00:02 UTC [202] LOG:  checkpoints are occurring too frequently (12 seconds apart)\n"
            b"2026-12-05 10:00:03 UTC [203] FATAL:  sorry, too many clients already\n"
            b"2026-12-05 10:00:04 UTC [204] PANIC:  could not write to file pg_wal/0001: No space left\n"
            b"2026-12-05 10:00:05 UTC [205] ERROR:  primary_conninfo password=LeakMeNot123 failed\n"
        )
        log_file.write_bytes(filler + tail_bytes)

        res = self._run_wrapper(["logs", "--json", "--log", str(log_file), "--lines", "20"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("LeakMeNot123", res.stdout)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["lines_scanned"], 20)
        self.assertEqual((data["counts"]["panic"], data["counts"]["fatal"], data["counts"]["error"]), (1, 1, 2))
        self.assertEqual((data["counts"]["deadlock"], data["counts"]["checkpoint_spikes"], data["counts"]["connection_errors"]), (1, 1, 1))
        self.assertLess(data["bytes_read"], len(filler) + len(tail_bytes))

        capped = self.mod.read_tail_lines(str(log_file), max_lines=5000, max_bytes=1024, chunk_size=256)
        self.assertTrue(capped["truncated_by_bytes"])
        self.assertLessEqual(capped["bytes_read"], 1024)

    def test_offline_config_check_hazards_comments_duplicates_includes_and_redaction(self):
        conf = self.workdir / "postgresql.conf"
        conf.write_text(
            textwrap.dedent(
                """\
                # Production postgresql.conf fixture
                listen_addresses = '*' # inline comment outside quotes
                max_connections = 200
                max_connections = 1500 # conflicting duplicate
                fsync = off
                synchronous_commit = off
                full_page_writes = off
                zero_damaged_pages = on
                autovacuum = off
                ssl_passphrase_command = 'echo TopSecretPassphrase!'
                primary_conninfo 'host=10.0.0.5 port=5432 user=repl password=''Quoted#Secret99'''
                include 'extra.conf'
                include_dir = 'conf.d'
                """
            ),
            encoding="utf-8",
        )
        res = self._run_wrapper(["config-check", "--json", "--conf", str(conf)])
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("TopSecretPassphrase!", res.stdout)
        self.assertNotIn("Quoted#Secret99", res.stdout)
        data = json.loads(res.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["settings"]["ssl_passphrase_command"], "<redacted>")
        self.assertIn("password=<redacted>", data["settings"]["primary_conninfo"])
        self.assertEqual(data["settings"]["max_connections"], "1500")
        self.assertEqual(len(data["includes"]), 2)
        self.assertTrue(any("include/include_dir" in w for w in data["warnings"]))
        self.assertTrue(any(d["key"] == "max_connections" and d["conflicting"] for d in data["duplicates"]))
        critical_keys = {f["key"] for f in data["findings"] if f["severity"] == "critical"}
        self.assertEqual(critical_keys, {"fsync", "synchronous_commit", "full_page_writes", "zero_damaged_pages", "autovacuum"})

        safe_conf = self.workdir / "safe.conf"
        safe_conf.write_text("max_connections = 200\nfsync = on\nautovacuum = on\n", encoding="utf-8")
        self.assertEqual(self._run_wrapper(["config-check", "--json", "--conf", str(safe_conf)]).returncode, 0)

        with self.assertRaises(self.mod.ValidationError):
            self.mod.parse_postgresql_conf(str(conf), max_bytes=32)

    def test_summary_human_and_json_modes_cover_all_sections(self):
        psql_stub = self._make_psql_stub(
            {
                "pg_postmaster_start_time": {
                    "version": "PostgreSQL 16.4", "server_version_num": 160004, "in_recovery": False,
                    "uptime_seconds": 3600, "current_database": "appdb", "current_user": "monitor",
                    "max_connections": 100, "active_connections": 85, "config_file": "/etc/postgresql.conf", "data_directory": "/var/lib/pg",
                },
                "superuser_reserved_connections": {
                    "max_connections": 100, "superuser_reserved_connections": 3, "reserved_connections": 0, "total_connections": 85,
                    "by_state": [{"state": "active", "count": 10}, {"state": "idle", "count": 75}],
                    "by_user_db": [{"usename": "app", "datname": "appdb", "count": 80}],
                    "long_running": [{"pid": 4242, "usename": "app", "datname": "appdb", "state": "active", "wait_event_type": "Lock", "wait_event": "relation", "duration_sec": 125, "query_preview": "SELECT * FROM orders"}],
                    "idle_in_transaction": [{"pid": 5151, "usename": "app", "datname": "appdb", "state": "idle in transaction", "application_name": "worker", "xact_sec": 300, "query_preview": "UPDATE orders SET status = 'pending'"}],
                },
                "pg_blocking_pids": {
                    "blocked_sessions": [{"blocked_pid": 4242, "blocked_user": "app", "blocked_db": "appdb", "blocked_state": "active", "wait_sec": 120, "blocking_pids": [5151], "blocked_query": "SELECT * FROM orders", "blocking_queries": ["UPDATE orders SET status = 'pending'"]}],
                    "lock_summary": [{"mode": "RowExclusiveLock", "granted": True, "count": 4}],
                    "oldest_xact": [{"pid": 5151, "usename": "app", "datname": "appdb", "state": "idle in transaction", "xact_sec": 300, "query_preview": "UPDATE orders SET status = 'pending'"}],
                },
                "pg_stat_replication": {
                    "in_recovery": False, "wal_level": "replica", "archive_mode": "on", "max_wal_senders": 10, "max_replication_slots": 10,
                    "replicas": [{"pid": 777, "usename": "repl", "application_name": "replica1", "client_addr": "10.0.0.12", "state": "streaming", "sync_state": "async", "sent_lsn": "0/4000000", "write_lsn": "0/4000000", "flush_lsn": "0/4000000", "replay_lsn": "0/3F00000", "replay_lag_bytes": 1048576, "replay_lag_sec": 2.5}],
                    "wal_receiver": None, "replication_slots": [],
                    "archiver": {"archived_count": 10, "failed_count": 0, "last_archived_wal": "000A", "last_failed_wal": None, "last_failed_time": None},
                },
            }
        )
        flags = [
            "--psql-bin", str(psql_stub), "--pg-isready-bin", str(self._make_isready_stub(rc=0)),
            "--systemctl-bin", str(self._make_systemctl_stub(rc=0, stdout="active\n")),
        ]
        json_res = self._run_wrapper(["summary", "--json", *flags])
        self.assertEqual(json_res.returncode, 0, json_res.stderr)
        data = json.loads(json_res.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["connections"]["utilization_pct"], 85.0)
        self.assertEqual(len(data["locks"]["blocked_sessions"]), 1)
        self.assertEqual(len(data["replication"]["replicas"]), 1)

        human_res = self._run_wrapper(["summary", *flags])
        self.assertEqual(human_res.returncode, 0, human_res.stderr)
        self.assertFalse(human_res.stdout.lstrip().startswith("{"))
        for heading in (
            "=== PostgreSQL Status ===", "=== PostgreSQL Connections ===",
            "=== PostgreSQL Locks ===", "=== PostgreSQL Replication & WAL ===",
            "=== Overall Summary: OK ===",
        ):
            self.assertIn(heading, human_res.stdout)

    def test_live_config_check_redacts_secrets_and_flags_file_errors(self):
        psql_stub = self._make_psql_stub(
            {
                "pg_file_settings": {
                    "file_errors": [
                        {
                            "sourcefile": "/etc/postgresql/16/main/postgresql.conf",
                            "sourceline": 42,
                            "name": "max_connections",
                            "setting": "badvalue",
                            "applied": False,
                            "error": "invalid value for parameter",
                        }
                    ],
                    "pending_restart": [
                        {"name": "shared_buffers", "setting": "4GB", "unit": "8kB", "context": "postmaster"}
                    ],
                    "key_settings": {
                        "fsync": "on",
                        "ssl_passphrase_command": "echo LiveSecretKey!",
                        "primary_conninfo": "host=10.0.0.1 password=LiveReplSecret!",
                    },
                }
            }
        )
        res = self._run_wrapper(["config-check", "--json", "--psql-bin", str(psql_stub)])
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("LiveSecretKey!", res.stdout)
        self.assertNotIn("LiveReplSecret!", res.stdout)
        data = json.loads(res.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["mode"], "live")
        self.assertEqual(data["settings"]["ssl_passphrase_command"], "<redacted>")
        self.assertIn("password=<redacted>", data["settings"]["primary_conninfo"])
        self.assertTrue(any("pending restart" in w for w in data["warnings"]))

        human = self._run_wrapper(["config-check", "--psql-bin", str(psql_stub)])
        self.assertEqual(human.returncode, 1)
        self.assertIn("=== PostgreSQL Config Check (live) ===", human.stdout)
        self.assertIn("Result: FAILED", human.stdout)

    def test_live_config_check_does_not_fail_on_nonfatal_overrides_or_pending_rows(self):
        psql_stub = self._make_psql_stub(
            {
                "pg_file_settings": {
                    "file_errors": [],
                    "overridden_or_pending": [
                        {
                            "sourcefile": "/etc/postgresql/16/main/postgresql.conf",
                            "sourceline": 12,
                            "name": "work_mem",
                            "setting": "4MB",
                            "applied": False,
                        }
                    ],
                    "pending_restart": [
                        {"name": "shared_buffers", "setting": "4GB", "unit": "8kB", "context": "postmaster"}
                    ],
                    "key_settings": {"fsync": "on", "autovacuum": "on"},
                }
            }
        )
        res = self._run_wrapper(["config-check", "--json", "--psql-bin", str(psql_stub)])
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["file_errors"], [])
        self.assertEqual(len(data["overridden_or_pending"]), 1)

        human = self._run_wrapper(["config-check", "--psql-bin", str(psql_stub)])
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertNotIn("pg_file_settings errors:", human.stdout)
        self.assertNotIn(": None", human.stdout)
        self.assertIn("Overridden/pending file entries (non-fatal): 1", human.stdout)
        self.assertIn("Result: OK", human.stdout)

    def test_database_conninfo_uri_bypass_rejected_and_redacted(self):
        cases = [
            (
                ["status", "--database", "dbname=postgres options='-c default_transaction_read_only=off'"],
                None,
            ),
            (
                ["status", "--json", "--database", "postgresql://u:SuperSecretUri99@h/d"],
                "SuperSecretUri99",
            ),
            (
                ["status", "--database", "postgresql://u:PlainUriSecret77@h/d"],
                "PlainUriSecret77",
            ),
            (
                ["status", "--host", "postgresql://u:HostUriSecret55@h/d"],
                "HostUriSecret55",
            ),
            (
                ["status", "--user", "postgresql://u:UserUriSecret33@h/d"],
                "UserUriSecret33",
            ),
        ]
        for argv, secret in cases:
            res = self._run_wrapper(argv)
            self.assertEqual(res.returncode, 2, f"expected exit 2 for {argv}, got {res.returncode}")
            if secret:
                self.assertNotIn(secret, res.stdout + res.stderr)
                self.assertIn("<redacted>", res.stdout + res.stderr)

    def test_log_redaction_runs_before_300_char_truncation_and_handles_escaped_pgpassword(self):
        log_file = self.workdir / "long_secret.log"
        pad = "x" * 282
        uri_line = f"2026-12-05 ERROR: {pad} postgresql://admin:SuperSecretPass987@db.internal/app failed\n"
        pw_line = f"2026-12-05 ERROR: {pad} primary_conninfo password='my secret pass 456' host=db\n"
        env_line = "2026-12-05 ERROR: env PGPASSWORD='foo\\'bar_secret' psql failed\n"
        log_file.write_text(uri_line + pw_line + env_line, encoding="utf-8")

        res = self._run_wrapper(["logs", "--json", "--log", str(log_file), "--lines", "10"])
        self.assertEqual(res.returncode, 0, res.stderr)
        for leak in ("SuperSecret", "Pass987", "my secret", "pass 456", "bar_secret"):
            self.assertNotIn(leak, res.stdout)
        data = json.loads(res.stdout)
        self.assertEqual(len(data["recent_events"]), 3)
        for ev in data["recent_events"]:
            self.assertLessEqual(len(ev["message"]), 300)

        # Direct unit check for escaped quotes in ENV_PGPASSWORD_RE
        self.assertEqual(
            self.mod.redact_secrets("PGPASSWORD='foo\\'bar' PGPASSWORD=\"baz\\\"qux\""),
            "PGPASSWORD=<redacted> PGPASSWORD=<redacted>",
        )

    def test_unquote_rejects_dangling_backslash_and_client_backend_utilization_and_remote_host(self):
        # P2-1: unescaped trailing backslash in single/double quoted config values
        bad_conf = self.workdir / "bad_escape.conf"
        bad_conf.write_text("application_name = 'bar\\'\nlog_line_prefix = \"baz\\\"\n", encoding="utf-8")
        res = self._run_wrapper(["config-check", "--json", "--conf", str(bad_conf)])
        self.assertEqual(res.returncode, 1)
        data = json.loads(res.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(len(data["syntax_errors"]), 2)
        self.assertEqual(self.mod._unquote_pg_value("'bar\\\\'"), ("bar\\", True))

        # P2-3: client_connections vs background_processes utilization accuracy
        psql_stub = self._make_psql_stub(
            {
                "pg_postmaster_start_time": {
                    "version": "PostgreSQL 16.4", "server_version_num": 160004, "in_recovery": False,
                    "uptime_seconds": 600, "current_database": "postgres", "current_user": "monitor",
                    "max_connections": 100, "active_connections": 20, "total_backends": 27,
                    "config_file": None, "data_directory": None,
                },
                "superuser_reserved_connections": {
                    "max_connections": 100, "superuser_reserved_connections": 3, "reserved_connections": 0,
                    "client_connections": 75, "background_processes": 8, "total_connections": 83,
                    "by_state": [{"state": "idle", "count": 75}, {"state": "background", "count": 8}],
                    "by_user_db": [], "long_running": [], "idle_in_transaction": [],
                },
            }
        )
        conn_res = self._run_wrapper(["connections", "--json", "--psql-bin", str(psql_stub)])
        self.assertEqual(conn_res.returncode, 0, conn_res.stderr)
        cdata = json.loads(conn_res.stdout)
        self.assertEqual(cdata["client_connections"], 75)
        self.assertEqual(cdata["background_processes"], 8)
        self.assertEqual(cdata["total_connections"], 83)
        self.assertEqual(cdata["utilization_pct"], 75.0)
        self.assertEqual(cdata["warnings"], [])  # 75% client load must NOT trigger >=80% warning

        # P2-4: remote --host without explicit --service skips local systemctl
        dead_local_ctl = self._make_systemctl_stub(rc=3, stdout="inactive\n")
        remote_res = self._run_wrapper(
            [
                "status", "--json", "--host", "10.20.30.40",
                "--psql-bin", str(psql_stub),
                "--pg-isready-bin", str(self._make_isready_stub(rc=0)),
                "--systemctl-bin", str(dead_local_ctl),
            ]
        )
        self.assertEqual(remote_res.returncode, 0, remote_res.stderr)
        rdata = json.loads(remote_res.stdout)
        self.assertTrue(rdata["ok"])
        self.assertEqual(rdata["systemd"]["state"], "remote")
        self.assertTrue(rdata["systemd"]["skipped_remote"])

        # Explicit --service on remote --host still honors the operator's request
        explicit_res = self._run_wrapper(
            [
                "status", "--json", "--host", "10.20.30.40", "--service", "postgresql",
                "--psql-bin", str(psql_stub),
                "--pg-isready-bin", str(self._make_isready_stub(rc=0)),
                "--systemctl-bin", str(dead_local_ctl),
            ]
        )
        self.assertEqual(explicit_res.returncode, 1)
        self.assertEqual(json.loads(explicit_res.stdout)["systemd"]["state"], "inactive")

    def test_redact_secrets_linear_time_doubled_quotes_and_ssl_passphrase(self):
        for prefix in (
            "ERROR: password='",
            "ERROR: PGPASSWORD='",
            "ERROR: ssl_passphrase_command='",
            "ERROR: ssl_passphrase_command TO '",
            "ERROR: password=''",
        ):
            payload = prefix + ("\\a" * 30)
            t0 = time.monotonic()
            out = self.mod.redact_secrets(payload)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(elapsed_ms, 20.0, f"ReDoS regression on {prefix}: {elapsed_ms:.2f}ms")
            self.assertIn("<redacted>", out)

        alter_sql = "ALTER SYSTEM SET primary_conninfo = 'host=10.0.0.1 password=''SuperSecret123''';"
        redacted_alter = self.mod.redact_secrets(alter_sql)
        self.assertNotIn("SuperSecret123", redacted_alter)
        self.assertEqual(
            redacted_alter,
            "ALTER SYSTEM SET primary_conninfo = 'host=10.0.0.1 password=<redacted>';",
        )

        ssl_sql = (
            "ALTER SYSTEM SET ssl_passphrase_command = 'echo TopSecretPass'; "
            "ALTER SYSTEM SET ssl_passphrase_command TO 'echo ToSecretPass'; "
            "ALTER SYSTEM SET primary_conninfo TO 'host=10.0.0.1 password=''ToReplSecret'''; "
            "ssl_passphrase_command=\"echo SecondPass\" ssl_passphrase_command=plain_cmd"
        )
        redacted_ssl = self.mod.redact_secrets(ssl_sql)
        for leak in ("TopSecretPass", "ToSecretPass", "ToReplSecret", "SecondPass", "plain_cmd"):
            self.assertNotIn(leak, redacted_ssl)
        self.assertEqual(redacted_ssl.count("<redacted>"), 5)

        # analyze_log_lines bounds line[:4096] before redaction & 300-char slicing
        huge_line = "2026-12-05 ERROR: " + ("\\a" * 3000) + " password=TailSecret"
        t0 = time.monotonic()
        analysis = self.mod.analyze_log_lines([huge_line])
        self.assertLess((time.monotonic() - t0) * 1000.0, 20.0)
        self.assertEqual(analysis["counts"]["error"], 1)
        self.assertLessEqual(len(analysis["recent_events"][0]["message"]), 300)

    def test_read_tail_lines_strict_newline_max_lines_zero_and_multi_chunk(self):
        log_file = self.workdir / "control_chars.log"
        log_file.write_bytes(
            b"2026-12-05 ERROR: line one\rprogress\n"
            b"2026-12-05 LOG: line two\r\n"
            + "2026-12-05 LOG: line three\u2028kept\n".encode("utf-8")
        )
        self.assertEqual(self.mod.read_tail_lines(str(log_file), max_lines=0)["lines"], [])
        self.assertEqual(self.mod.read_tail_lines(str(log_file), max_lines=-5)["lines"], [])

        tail2 = self.mod.read_tail_lines(str(log_file), max_lines=2)
        self.assertEqual(
            tail2["lines"],
            ["2026-12-05 LOG: line two", "2026-12-05 LOG: line three\u2028kept"],
        )
        tail3 = self.mod.read_tail_lines(str(log_file), max_lines=3)
        self.assertEqual(tail3["lines"][0], "2026-12-05 ERROR: line one\rprogress")

        # Real multi-64KiB-chunk tail stitching test
        multi_file = self.workdir / "multi_chunk.log"
        line_tmpl = "2026-12-05 LOG: seq={:05d} " + ("x" * 100) + "\n"
        total_lines = 2200  # ~280 KiB (> 4 * 64 KiB LOG_CHUNK_BYTES)
        multi_file.write_text("".join(line_tmpl.format(i) for i in range(total_lines)), encoding="utf-8")
        stitched = self.mod.read_tail_lines(str(multi_file), max_lines=50)
        self.assertEqual(len(stitched["lines"]), 50)
        self.assertFalse(stitched["truncated_by_bytes"])
        self.assertLess(stitched["bytes_read"], multi_file.stat().st_size)
        self.assertTrue(stitched["lines"][0].startswith("2026-12-05 LOG: seq=02150 "))
        self.assertTrue(stitched["lines"][-1].startswith("2026-12-05 LOG: seq=02199 "))

    def test_container_systemd_rhel_255_locale_and_pghost_remote_skip(self):
        psql_stub = self._make_psql_stub(
            {
                "pg_postmaster_start_time": {
                    "version": "PostgreSQL 17.0", "server_version_num": 170000, "in_recovery": False,
                    "uptime_seconds": 120, "current_database": "postgres", "current_user": "postgres",
                    "max_connections": 100, "active_connections": 3, "config_file": None, "data_directory": None,
                }
            }
        )
        ok_isready = self._make_isready_stub(rc=0)
        env_record = self.workdir / "ctl_env.json"
        ctl_stub = _write_executable(
            self.workdir / "systemctl_env",
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import json, os, sys
                from pathlib import Path
                Path({str(env_record)!r}).write_text(json.dumps({{"LC_ALL": os.environ.get("LC_ALL"), "LANG": os.environ.get("LANG")}}))
                sys.stderr.write("Failed to connect to system scope bus via local transport: No such file or directory\\n")
                sys.exit(1)
                """
            ),
        )
        for msg in (
            "Failed to get D-Bus connection: Operation not permitted\n",
            "Failed to connect to system scope bus via local transport: No such file or directory\n",
        ):
            ctl = self._make_systemctl_stub(rc=1, stdout="", stderr=msg)
            res = self._run_wrapper(
                ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(ctl)]
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertFalse(data["systemd"]["available"])
            self.assertEqual(data["systemd"]["state"], "unavailable")

        res_env = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(ctl_stub)],
            env_extra={"LC_ALL": "zh_CN.UTF-8", "LANG": "zh_CN.UTF-8"},
        )
        self.assertEqual(res_env.returncode, 0, res_env.stderr)
        recorded = json.loads(env_record.read_text(encoding="utf-8"))
        self.assertEqual(recorded, {"LC_ALL": "C", "LANG": "C"})

        dead_ctl = self._make_systemctl_stub(rc=3, stdout="inactive\n")
        pghost_res = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(dead_ctl)],
            env_extra={"PGHOST": "10.20.30.40"},
        )
        self.assertEqual(pghost_res.returncode, 0, pghost_res.stderr)
        pdata = json.loads(pghost_res.stdout)
        self.assertEqual(pdata["systemd"]["state"], "remote")
        self.assertTrue(pdata["systemd"]["skipped_remote"])

        pghostaddr_res = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(dead_ctl)],
            env_extra={"PGHOSTADDR": "10.20.30.50"},
        )
        self.assertEqual(pghostaddr_res.returncode, 0, pghostaddr_res.stderr)
        padata = json.loads(pghostaddr_res.stdout)
        self.assertEqual(padata["systemd"]["state"], "remote")
        self.assertTrue(padata["systemd"]["skipped_remote"])

        pghostaddr_local_res = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(ok_isready), "--systemctl-bin", str(dead_ctl)],
            env_extra={"PGHOSTADDR": "127.0.0.1", "PGHOST": "10.20.30.40"},
        )
        self.assertEqual(pghostaddr_local_res.returncode, 1)
        self.assertEqual(json.loads(pghostaddr_local_res.stdout)["systemd"]["state"], "inactive")

    def test_loader_suppresses_bytecode_and_restores_flag(self):
        prev = sys.dont_write_bytecode
        _ = _load_diagnose_module()
        self.assertEqual(sys.dont_write_bytecode, prev)
        self.assertFalse((SKILL_DIR / "scripts" / "__pycache__").exists())

    def test_connections_and_locks_redact_before_160_140_truncation_and_cdpath_safe(self):
        pad = "SELECT * FROM t WHERE note='" + ("x" * 170) + "' AND "
        long_secret_query = f"{pad}password='DeepTailSecret999'"
        psql_stub = self._make_psql_stub(
            {
                "superuser_reserved_connections": {
                    "max_connections": 100, "superuser_reserved_connections": 3, "reserved_connections": 0,
                    "client_connections": 5, "background_processes": 2, "total_connections": 7,
                    "by_state": [], "by_user_db": [],
                    "long_running": [{"pid": 11, "usename": "u", "datname": "d", "state": "active", "duration_sec": 90, "query_preview": long_secret_query}],
                    "idle_in_transaction": [],
                },
                "pg_blocking_pids": {
                    "blocked_sessions": [{
                        "blocked_pid": 11, "blocked_user": "u", "blocked_db": "d", "blocked_state": "active",
                        "wait_sec": 30, "blocking_pids": [12],
                        "blocked_query": long_secret_query,
                        "blocking_queries": [long_secret_query],
                    }],
                    "lock_summary": [], "oldest_xact": [],
                },
            }
        )
        conn_res = self._run_wrapper(["connections", "--json", "--psql-bin", str(psql_stub)])
        self.assertEqual(conn_res.returncode, 0, conn_res.stderr)
        self.assertNotIn("DeepTailSecret999", conn_res.stdout)
        q_prev = json.loads(conn_res.stdout)["long_running"][0]["query_preview"]
        self.assertLessEqual(len(q_prev), 160)

        locks_res = self._run_wrapper(["locks", "--json", "--psql-bin", str(psql_stub)])
        self.assertEqual(locks_res.returncode, 0, locks_res.stderr)
        self.assertNotIn("DeepTailSecret999", locks_res.stdout)
        b_sess = json.loads(locks_res.stdout)["blocked_sessions"][0]
        self.assertLessEqual(len(b_sess["blocked_query"]), 140)
        self.assertLessEqual(len(b_sess["blocking_queries"][0]), 140)

        # CDPATH must not break pg-inspect.sh JSON output
        cdpath_res = self._run_wrapper(["--help"], env_extra={"CDPATH": "/tmp:/var"})
        self.assertEqual(cdpath_res.returncode, 0, cdpath_res.stderr)
        self.assertIn("pg-inspect.sh", cdpath_res.stdout)

    def test_sql_password_redaction_and_pghostaddr_unset_with_explicit_host(self):
        # 1. SQL CREATE/ALTER ROLE/USER PASSWORD '...' and $$...$$ redaction without backtracking
        samples = [
            "ALTER ROLE app PASSWORD 'TopSecret!'",
            "CREATE USER svc WITH ENCRYPTED PASSWORD 'it''s_A_Secret99'",
            "CREATE ROLE rep WITH LOGIN PASSWORD $$DollarSecret42$$",
        ]
        for s in samples:
            red = self.mod.redact_secrets(s)
            self.assertIn("PASSWORD '<redacted>'", red)
            self.assertNotIn("TopSecret!", red)
            self.assertNotIn("it''s_A_Secret99", red)
            self.assertNotIn("DollarSecret42", red)

        # Non-backtracking worst-case input with unclosed quote
        t0 = time.monotonic()
        adv = "ALTER ROLE app PASSWORD '" + ("x" * 100000)
        _ = self.mod.redact_secrets(adv)
        self.assertLess(time.monotonic() - t0, 0.2)

        # 2. PGHOSTADDR must be popped from subprocess env for both psql and pg_isready when --host is passed
        env_log = self.workdir / "pghostaddr_env.jsonl"
        psql_stub = _write_executable(
            self.bin_dir / "psql",
            f"""#!{sys.executable}
import json, os, sys
with open({str(env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"bin": "psql", "PGHOSTADDR": os.environ.get("PGHOSTADDR")}}) + "\\n")
print(json.dumps({{
    "version": "PostgreSQL 16.4", "server_version_num": 160004, "in_recovery": False,
    "uptime_seconds": 100, "current_database": "postgres", "current_user": "u",
    "max_connections": 100, "active_connections": 1, "total_backends": 2,
    "config_file": "/etc/pg.conf", "data_directory": "/var/lib/pg"
}}))
""",
        )
        isready_stub = _write_executable(
            self.bin_dir / "pg_isready",
            f"""#!{sys.executable}
import json, os, sys
with open({str(env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"bin": "pg_isready", "PGHOSTADDR": os.environ.get("PGHOSTADDR")}}) + "\\n")
print("accepting connections")
""",
        )
        ctl_stub = self._make_systemctl_stub(rc=0, stdout="active\n")

        # Without --host, PGHOSTADDR passes through; with --host, PGHOSTADDR is stripped
        r_no_host = self._run_wrapper(
            ["status", "--json", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(isready_stub), "--systemctl-bin", str(ctl_stub)],
            env_extra={"PGHOSTADDR": "10.99.99.99"},
        )
        self.assertEqual(r_no_host.returncode, 0, r_no_host.stderr)

        r_with_host = self._run_wrapper(
            ["status", "--json", "--host", "db.internal", "--psql-bin", str(psql_stub), "--pg-isready-bin", str(isready_stub), "--systemctl-bin", str(ctl_stub)],
            env_extra={"PGHOSTADDR": "10.99.99.99"},
        )
        self.assertEqual(r_with_host.returncode, 0, r_with_host.stderr)

        records = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0], {"bin": "pg_isready", "PGHOSTADDR": "10.99.99.99"})
        self.assertEqual(records[1], {"bin": "psql", "PGHOSTADDR": "10.99.99.99"})
        self.assertEqual(records[2], {"bin": "pg_isready", "PGHOSTADDR": None})
        self.assertEqual(records[3], {"bin": "psql", "PGHOSTADDR": None})


if __name__ == "__main__":
    unittest.main()
