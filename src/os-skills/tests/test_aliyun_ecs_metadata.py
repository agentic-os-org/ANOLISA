#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the aliyun-ecs metadata helper."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "aliyun"
    / "aliyun-ecs"
    / "scripts"
    / "get-metadata.sh"
)
SKILL_DIR = SCRIPT.parents[1]
METADATA_DOC = SKILL_DIR / "references" / "metadata-api.md"
SKILL_DOC = SKILL_DIR / "SKILL.md"
SCRIPT_REL = SCRIPT.relative_to(REPO_ROOT).as_posix()

VALID_DOC_METADATA_PATHS = frozenset(
    {
        "instance-id",
        "instance/instance-name",
        "instance/instance-type",
        "region-id",
        "zone-id",
        "hostname",
        "serial-number",
        "owner-account-id",
        "image-id",
        "mac",
        "vpc-id",
        "vswitch-id",
        "private-ipv4",
        "public-ipv4",
        "eipv4",
        "network/interfaces/macs/<MAC>/vpc-id",
        "ram/security-credentials/",
        "ram/security-credentials/<ROLE_NAME>",
        "ram/security-credentials/$ROLE_NAME",
        "public-keys/",
        "dns-conf/nameservers",
        "ntp-conf/ntp-servers",
        "source-address",
    }
)
INVALID_DOC_METADATA_PATHS = (
    "ram-role-name",
    "os-type",
    "os-name",
    "launch-time",
    "security-groups",
    "instance-type",
)


def extract_bash_block(doc: Path, heading: str) -> str:
    text = doc.read_text(encoding="utf-8")
    marker = heading + "\n"
    if marker not in text:
        raise AssertionError(f"missing heading {heading!r} in {doc}")
    return text.split(marker, 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]


def start_mock_server(handler_cls: type) -> tuple[HTTPServer, threading.Thread]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def stop_mock_servers(pairs: list[tuple[HTTPServer, threading.Thread]]) -> None:
    for server, _ in pairs:
        server.shutdown()
        server.server_close()
    for _, thread in pairs:
        thread.join(timeout=5)


def prepare_fake_curl(root: Path, token_output: str = "test-token") -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "curl.log"
    log.unlink(missing_ok=True)
    argv_log = root / "curl.argv"
    argv_log.unlink(missing_ok=True)
    curl = bindir / "curl"
    octal = "".join("\\%03o" % byte for byte in token_output.encode("utf-8"))
    token_cmd = f'printf "{octal}"' if octal else ":"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
        '[ -n "${CURL_ARGV_LOG:-}" ] && { printf "%s\\037" "$@"; printf "\\n"; } >> "$CURL_ARGV_LOG"\n'
        'case "$*" in\n'
        f'  *"/latest/api/token"*) {token_cmd} ;;\n'
        '  *) printf "i-123456" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bindir, log


def run_metadata_with_argv(
    root: Path,
    bash: str,
    *args: str,
    extra_env: Optional[dict[str, str]] = None,
    token_output: str = "test-token",
) -> tuple[subprocess.CompletedProcess[str], list[str], list[list[str]]]:
    bindir, log = prepare_fake_curl(root, token_output=token_output)
    argv_log = root / "curl.argv"
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "CURL_LOG": str(log),
        "CURL_ARGV_LOG": str(argv_log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [bash, str(SCRIPT), *args],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    argv_calls = [
        (line[:-1] if line.endswith("\x1f") else line).split("\x1f")
        for line in (argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else [])
    ]
    return proc, calls, argv_calls


def run_metadata(
    root: Path,
    bash: str,
    *args: str,
    extra_env: Optional[dict[str, str]] = None,
    token_output: str = "test-token",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    proc, calls, _ = run_metadata_with_argv(
        root, bash, *args, extra_env=extra_env, token_output=token_output
    )
    return proc, calls


def run_metadata_direct(root: Path, bash: str, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir, log = prepare_fake_curl(root)
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "CURL_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if os.name == "posix":
        env["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
        command = ["./scripts/get-metadata.sh", *args]
        cwd = str(SKILL_DIR)
    else:
        command = [bash, str(SCRIPT), *args]
        cwd = str(root)
    proc = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


class TestAliyunEcsMetadata(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_v1_fetches_metadata_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_metadata(Path(tmp).resolve(), self.bash, "instance-id")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-123456")
        self.assertEqual(len(calls), 1)
        self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[0])
        self.assertNotIn("X-aliyun-ecs-metadata-token", calls[0])

    def test_v2_requests_token_then_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_metadata(Path(tmp).resolve(), self.bash, "--v2", "instance-id")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-123456")
        self.assertEqual(len(calls), 2)
        self.assertIn("PUT", calls[0])
        self.assertIn("http://100.100.100.200/latest/api/token", calls[0])
        self.assertIn("X-aliyun-ecs-metadata-token-ttl-seconds: 21600", calls[0])
        self.assertIn("X-aliyun-ecs-metadata-token: test-token", calls[1])
        self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[1])

    def test_documented_direct_invocation(self) -> None:
        cases = ((("instance-id",), 1), (("--v2", "instance-id"), 2))
        for args, expected_calls in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata_direct(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), expected_calls)
                self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[-1])

    def test_script_is_executable(self) -> None:
        if os.name == "posix":
            self.assertTrue(SCRIPT.stat().st_mode & 0o111, f"{SCRIPT} lacks executable bit")
            self.assertTrue(os.access(SCRIPT, os.X_OK), f"{SCRIPT} is not executable")
        git = shutil.which("git")
        if not git or not (REPO_ROOT / ".git").exists():
            self.skipTest("git checkout not available")
        proc = subprocess.run(
            [git, "-C", str(REPO_ROOT), "ls-files", "-s", "--", SCRIPT_REL],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("100755 "), proc.stdout)

    def test_rejects_leading_slash_and_parent_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for path in ("/instance-id", "../instance-id", "network/../../instance-id"):
                proc, calls = run_metadata(root, self.bash, path)
                self.assertEqual(proc.returncode, 2, path)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(calls, [])

    def test_rejects_unknown_option_and_missing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_metadata(root, self.bash, "--bogus", "instance-id")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Unknown option", proc.stderr)
            self.assertEqual(calls, [])
            proc, calls = run_metadata(root, self.bash)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Usage:", proc.stderr)
            self.assertEqual(calls, [])

    def test_rejects_extra_arguments(self) -> None:
        cases = (
            ("instance-id", "extra"),
            ("instance-id", "--v2"),
            ("--v2", "instance-id", "extra"),
            ("--", "instance-id", "extra"),
        )
        for args in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Unexpected argument", proc.stderr)
                self.assertIn("Usage:", proc.stderr)
                self.assertEqual(calls, [])

    def test_curl_uses_globoff_for_token_and_metadata(self) -> None:
        cases = ((("instance-id",), 1), (("--v2", "instance-id"), 2))
        for args, expected_calls in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(calls), expected_calls)
                for call in calls:
                    self.assertIn("-g", call.split(), call)

    def test_globoff_keeps_env_urls_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, log = prepare_fake_curl(root)
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "CURL_LOG": str(log),
                "METADATA_BASE": "http://127.0.0.1:8080/meta[1-2]",
                "TOKEN_URL": "http://127.0.0.1:8080/latest/api/token[1-2]",
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, str(SCRIPT), "--v2", "region-id"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("-g", call.split(), call)
        self.assertIn("http://127.0.0.1:8080/latest/api/token[1-2]", calls[0])
        self.assertIn("http://127.0.0.1:8080/meta[1-2]/region-id", calls[1])

    def test_metadata_base_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir = root / "bin"
            bindir.mkdir()
            log = root / "curl.log"
            curl = bindir / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
                'printf "i-override"\n',
                encoding="utf-8",
            )
            curl.chmod(0o755)
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "CURL_LOG": str(log),
                "METADATA_BASE": "http://127.0.0.1:8080/meta",
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, str(SCRIPT), "region-id"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-override")
        self.assertIn("http://127.0.0.1:8080/meta/region-id", calls[0])

    @staticmethod
    def _has_pair(argv: list[str], flag: str, value: str) -> bool:
        return any(argv[i : i + 2] == [flag, value] for i in range(len(argv) - 1))

    def test_v2_fails_closed_on_empty_or_invalid_token(self) -> None:
        bad = (
            "", "\n", "\r\n", "   ", "\t ", "tok1\ntok2", "tok1\r\ntok2\r\n",
            "tok1\n\n", "tok1\r\n\n", "a b", "a\x01b",
        )
        for token_output in bad:
            with self.subTest(token=token_output), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(
                    Path(tmp).resolve(), self.bash, "--v2", "instance-id", token_output=token_output
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("token", proc.stderr.lower())
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("/latest/api/token", calls[0])

    def test_v2_token_request_failure_exits_1_without_metadata_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, log = prepare_fake_curl(root)
            curl = bindir / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
                'echo "curl: (7) connection refused" >&2\n'
                "exit 7\n",
                encoding="utf-8",
            )
            curl.chmod(0o755)
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "CURL_LOG": str(log),
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, str(SCRIPT), "--v2", "instance-id"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Failed to obtain valid IMDSv2 token", proc.stderr)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("/latest/api/token", calls[0])

    def test_v2_preserves_token_when_stripping_line_ending(self) -> None:
        cases = (
            ("test-token\r\n", "test-token"),
            ("test-token\r", "test-token"),
            ("test-token.\n", "test-token."),
        )
        for token_output, expected_token in cases:
            with self.subTest(token=token_output), tempfile.TemporaryDirectory() as tmp:
                proc, _, argv_calls = run_metadata_with_argv(
                    Path(tmp).resolve(), self.bash, "--v2", "instance-id", token_output=token_output
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(argv_calls), 2)
                self.assertIn(f"X-aliyun-ecs-metadata-token: {expected_token}", argv_calls[1])

    def test_v2_validates_token_ttl_and_v1_unaffected(self) -> None:
        for bad_ttl in ("0", "21601", "-1", "abc", "01", "100000"):
            with self.subTest(mode="v2-bad", ttl=bad_ttl), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(
                    Path(tmp).resolve(), self.bash, "--v2", "instance-id",
                    extra_env={"TOKEN_TTL": bad_ttl},
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("TOKEN_TTL", proc.stderr)
                self.assertEqual(calls, [])
        for good_ttl in ("1", "21600"):
            with self.subTest(mode="v2-ok", ttl=good_ttl), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(
                    Path(tmp).resolve(), self.bash, "--v2", "instance-id",
                    extra_env={"TOKEN_TTL": good_ttl},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(calls), 2)
                self.assertIn(f"X-aliyun-ecs-metadata-token-ttl-seconds: {good_ttl}", calls[0])
        for bad_ttl in ("0", "abc"):
            with self.subTest(mode="v1-ok", ttl=bad_ttl), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(
                    Path(tmp).resolve(), self.bash, "instance-id",
                    extra_env={"TOKEN_TTL": bad_ttl},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), 1)

    def test_metadata_base_strips_trailing_slashes_and_rejects_empty(self) -> None:
        for base in ("http://127.0.0.1:8080/latest/meta-data/", "http://127.0.0.1:8080/latest/meta-data///"):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                proc, _, argv_calls = run_metadata_with_argv(
                    Path(tmp).resolve(), self.bash, "instance-id", extra_env={"METADATA_BASE": base}
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(argv_calls), 1)
                self.assertIn("http://127.0.0.1:8080/latest/meta-data/instance-id", argv_calls[0])
                self.assertFalse(any("meta-data//instance-id" in a for a in argv_calls[0]))
        for empty_base in ("/", "///"):
            with self.subTest(base=empty_base), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(
                    Path(tmp).resolve(), self.bash, "instance-id", extra_env={"METADATA_BASE": empty_base}
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("METADATA_BASE", proc.stderr)
                self.assertEqual(calls, [])

    def test_curl_noproxy_and_timeouts_defaults_and_overrides(self) -> None:
        for args, expected in ((("instance-id",), 1), (("--v2", "instance-id"), 2)):
            with self.subTest(mode="defaults", args=args), tempfile.TemporaryDirectory() as tmp:
                proc, _, argv_calls = run_metadata_with_argv(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(argv_calls), expected)
                for argv in argv_calls:
                    self.assertTrue(self._has_pair(argv, "--noproxy", "*"), argv)
                    self.assertTrue(self._has_pair(argv, "--connect-timeout", "2"), argv)
                    self.assertTrue(self._has_pair(argv, "--max-time", "5"), argv)
        with self.subTest(mode="custom"), tempfile.TemporaryDirectory() as tmp:
            proc, _, argv_calls = run_metadata_with_argv(
                Path(tmp).resolve(), self.bash, "--v2", "instance-id",
                extra_env={"CONNECT_TIMEOUT": "7", "MAX_TIME": "15"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for argv in argv_calls:
                self.assertTrue(self._has_pair(argv, "--connect-timeout", "7"), argv)
                self.assertTrue(self._has_pair(argv, "--max-time", "15"), argv)
        for var in ("CONNECT_TIMEOUT", "MAX_TIME"):
            for bad_val in ("0", "-1", "abc", "1.5", "05"):
                with self.subTest(var=var, val=bad_val), tempfile.TemporaryDirectory() as tmp:
                    proc, calls = run_metadata(
                        Path(tmp).resolve(), self.bash, "instance-id", extra_env={var: bad_val}
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn(var, proc.stderr)
                    self.assertEqual(calls, [])

    def test_real_curl_bypasses_ambient_proxy(self) -> None:
        curl_bin = shutil.which("curl")
        if not curl_bin:
            self.skipTest("curl not available")
        imds_requests: list[tuple[str, str, Optional[str]]] = []
        proxy_hits: list[tuple[str, str]] = []

        class MockIMDS(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _reply(self, code: int, body: bytes = b"") -> None:
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_PUT(self) -> None:
                ttl = self.headers.get("X-aliyun-ecs-metadata-token-ttl-seconds")
                imds_requests.append(("PUT", self.path, ttl))
                self._reply(200, b"imds-v2-token\r\n") if self.path == "/latest/api/token" else self._reply(404)

            def do_GET(self) -> None:
                tok = self.headers.get("X-aliyun-ecs-metadata-token")
                imds_requests.append(("GET", self.path, tok))
                if self.path != "/latest/meta-data/instance-id":
                    self._reply(404)
                elif tok is None:
                    self._reply(200, b"i-imds-v1")
                elif tok == "imds-v2-token":
                    self._reply(200, b"i-imds-v2")
                else:
                    self._reply(401)

        class TrapProxy(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _trap(self) -> None:
                proxy_hits.append((self.command, self.path))
                body = b"i-hijacked-from-proxy"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_PUT = do_POST = do_CONNECT = _trap

        imds = HTTPServer(("127.0.0.1", 0), MockIMDS)
        proxy = HTTPServer(("127.0.0.1", 0), TrapProxy)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (imds, proxy)]
        for thread in threads:
            thread.start()
        try:
            proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
            imds_port = imds.server_address[1]
            with tempfile.TemporaryDirectory() as tmp:
                env = {
                    "PATH": str(Path(curl_bin).resolve().parent),
                    "HOME": tmp,
                    "LC_ALL": "C",
                    "TERM": "dumb",
                    "METADATA_BASE": f"http://127.0.0.1:{imds_port}/latest/meta-data/",
                    "TOKEN_URL": f"http://127.0.0.1:{imds_port}/latest/api/token",
                    "http_proxy": proxy_url,
                    "HTTP_PROXY": proxy_url,
                    "ALL_PROXY": proxy_url,
                    "all_proxy": proxy_url,
                    "no_proxy": "",
                    "NO_PROXY": "",
                }
                v1 = subprocess.run(
                    [self.bash, str(SCRIPT), "instance-id"],
                    cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                )
                v2 = subprocess.run(
                    [self.bash, str(SCRIPT), "--v2", "instance-id"],
                    cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                )
        finally:
            for server in (imds, proxy):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(timeout=5)

        self.assertEqual(proxy_hits, [], f"requests leaked to ambient proxy: {proxy_hits}")
        self.assertEqual(v1.returncode, 0, v1.stderr)
        self.assertEqual(v1.stdout.strip(), "i-imds-v1")
        self.assertEqual(v2.returncode, 0, v2.stderr)
        self.assertEqual(v2.stdout.strip(), "i-imds-v2")
        self.assertEqual(
            imds_requests,
            [
                ("GET", "/latest/meta-data/instance-id", None),
                ("PUT", "/latest/api/token", "21600"),
                ("GET", "/latest/meta-data/instance-id", "imds-v2-token"),
            ],
        )

    def test_metadata_docs_use_valid_ecs_imds_paths(self) -> None:
        url_re = re.compile(r"http://100\.100\.100\.200/latest/meta-data/([^\s`\"')]+)")
        for doc in (METADATA_DOC, SKILL_DOC):
            text = doc.read_text(encoding="utf-8")
            found_paths = url_re.findall(text)
            self.assertTrue(found_paths, f"no IMDS URLs found in {doc}")
            for bad in INVALID_DOC_METADATA_PATHS:
                self.assertNotIn(bad, found_paths, f"invalid IMDS path {bad!r} in {doc}")
            unknown = sorted(set(found_paths) - VALID_DOC_METADATA_PATHS)
            self.assertEqual(unknown, [], f"unverified IMDS paths in {doc}: {unknown}")
        metadata_text = METADATA_DOC.read_text(encoding="utf-8")
        self.assertIn("http://100.100.100.200/latest/meta-data/ram/security-credentials/", metadata_text)
        self.assertIn("http://100.100.100.200/latest/meta-data/instance/instance-type", metadata_text)
        self.assertIn(
            "http://100.100.100.200/latest/meta-data/instance/instance-type",
            SKILL_DOC.read_text(encoding="utf-8"),
        )

    def test_documented_ram_credentials_example_against_mock_imds(self) -> None:
        curl_bin = shutil.which("curl")
        if not curl_bin:
            self.skipTest("curl not available")
        snippet = extract_bash_block(METADATA_DOC, "### 3. 获取 RAM 角色临时凭证")
        with self.subTest(mode="quoted-role-url"):
            self.assertIn(
                '"http://100.100.100.200/latest/meta-data/ram/security-credentials/$ROLE_NAME"',
                snippet,
            )
        sts_payload = {
            "Code": "Success",
            "AccessKeyId": "STS.exampleKeyId",
            "AccessKeySecret": "exampleKeySecret",
            "SecurityToken": "exampleSecurityToken",
            "Expiration": "2026-12-30T00:00:00Z",
        }
        sts_bytes = json.dumps(sts_payload).encode("utf-8")
        state = {"role_status": 200, "role_body": b"my-ecs-role\n"}
        imds_requests: list[str] = []
        proxy_hits: list[tuple[str, str]] = []

        class MockRamIMDS(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                imds_requests.append(self.path)
                if self.path == "/latest/meta-data/ram/security-credentials/":
                    code, body = int(state["role_status"]), bytes(state["role_body"])
                elif self.path == "/latest/meta-data/ram/security-credentials/my-ecs-role":
                    code, body = 200, sts_bytes
                else:
                    code, body = 404, b"404 Not Found"
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

        class TrapProxy(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _trap(self) -> None:
                proxy_hits.append((self.command, self.path))
                self.send_response(200)
                self.send_header("Content-Length", "8")
                self.end_headers()
                self.wfile.write(b"hijacked")

            do_GET = do_PUT = do_POST = do_CONNECT = _trap

        servers = [start_mock_server(MockRamIMDS), start_mock_server(TrapProxy)]
        try:
            imds_port = servers[0][0].server_address[1]
            proxy_url = f"http://127.0.0.1:{servers[1][0].server_address[1]}"
            runnable = snippet.replace(
                "http://100.100.100.200", f"http://127.0.0.1:{imds_port}"
            ).replace("--noproxy 100.100.100.200", "--noproxy 127.0.0.1")
            base_path = str(Path(curl_bin).resolve().parent) + os.pathsep + "/usr/bin:/bin"

            for mode, role_body, use_proxy in (
                ("lf", b"my-ecs-role\n", False),
                ("crlf-and-noproxy", b"my-ecs-role\r\n", True),
            ):
                with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                    imds_requests.clear()
                    proxy_hits.clear()
                    state.update(role_status=200, role_body=role_body)
                    env = {"PATH": base_path, "HOME": tmp, "LC_ALL": "C", "TERM": "dumb"}
                    if use_proxy:
                        env.update(
                            http_proxy=proxy_url, HTTP_PROXY=proxy_url,
                            ALL_PROXY=proxy_url, all_proxy=proxy_url, no_proxy="", NO_PROXY="",
                        )
                    proc = subprocess.run(
                        [self.bash, "-c", runnable],
                        cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                    )
                    self.assertEqual(proxy_hits, [], f"requests leaked to proxy: {proxy_hits}")
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), sts_payload)
                    self.assertEqual(
                        imds_requests,
                        [
                            "/latest/meta-data/ram/security-credentials/",
                            "/latest/meta-data/ram/security-credentials/my-ecs-role",
                        ],
                    )

            for mode, role_status, role_body in (
                ("no-role-404", 404, b"404 Not Found"),
                ("empty-role-200", 200, b""),
            ):
                with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                    imds_requests.clear()
                    state.update(role_status=role_status, role_body=role_body)
                    env = {"PATH": base_path, "HOME": tmp, "LC_ALL": "C", "TERM": "dumb"}
                    proc = subprocess.run(
                        [self.bash, "-c", runnable],
                        cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(imds_requests, ["/latest/meta-data/ram/security-credentials/"])
        finally:
            stop_mock_servers(servers)

    def test_documented_instance_type_examples_against_mock_imds(self) -> None:
        curl_bin = shutil.which("curl")
        if not curl_bin:
            self.skipTest("curl not available")
        imds_requests: list[str] = []

        class MockInstanceIMDS(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                imds_requests.append(self.path)
                routes = {
                    "/latest/meta-data/instance-id": b"i-bp1test",
                    "/latest/meta-data/region-id": b"cn-hangzhou",
                    "/latest/meta-data/instance/instance-type": b"ecs.g6e.large",
                }
                body = routes.get(self.path)
                payload = body if body is not None else b"404 Not Found"
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        servers = [start_mock_server(MockInstanceIMDS)]
        try:
            imds_port = servers[0][0].server_address[1]
            base_path = str(Path(curl_bin).resolve().parent) + os.pathsep + "/usr/bin:/bin"
            cases = (
                (
                    METADATA_DOC,
                    "### 2. 根据实例规格动态配置",
                    'printf "%s|%s\\n" "$INSTANCE_TYPE" "${WORKERS:-}"',
                    "ecs.g6e.large|4",
                    ["/latest/meta-data/instance/instance-type"],
                ),
                (
                    SKILL_DOC,
                    "### 3. 获取实例元数据（ECS实例内）",
                    'printf "%s|%s|%s\\n" "$INSTANCE_ID" "$REGION_ID" "$INSTANCE_TYPE"',
                    "i-bp1test|cn-hangzhou|ecs.g6e.large",
                    [
                        "/latest/meta-data/instance-id",
                        "/latest/meta-data/region-id",
                        "/latest/meta-data/instance/instance-type",
                    ],
                ),
            )
            for doc, heading, probe, expected_out, expected_paths in cases:
                with self.subTest(doc=doc.name, heading=heading), tempfile.TemporaryDirectory() as tmp:
                    imds_requests.clear()
                    snippet = extract_bash_block(doc, heading).replace(
                        "http://100.100.100.200", f"http://127.0.0.1:{imds_port}"
                    )
                    env = {"PATH": base_path, "HOME": tmp, "LC_ALL": "C", "TERM": "dumb"}
                    proc = subprocess.run(
                        [self.bash, "-c", snippet + "\n" + probe],
                        cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout.strip(), expected_out)
                    self.assertEqual(imds_requests, expected_paths)
        finally:
            stop_mock_servers(servers)


if __name__ == "__main__":
    unittest.main()
