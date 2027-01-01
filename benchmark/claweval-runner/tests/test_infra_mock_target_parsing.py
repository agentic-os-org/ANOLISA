# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline regression tests for mock-service target parsing in ce_runner.infra."""

from __future__ import annotations

import signal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner import infra


def _ps_snapshot(rows: list[str], *, returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        returncode=returncode,
        stdout="  PID  PPID  PGID COMMAND\n" + "\n".join(rows) + "\n",
        stderr="",
    )


@pytest.mark.parametrize(
    "args",
    [
        # 1. Option-bearing uvicorn / gunicorn targets
        "uvicorn --host 127.0.0.1 --port 8100 mock_services.email.server:app",
        "uvicorn --port 9150 --log-level warning --app-dir /srv/app mock_services.calendar.server:app",
        "uvicorn --host=0.0.0.0 --port=9100 mock_services.gmail:app",
        "uvicorn --reload --port 9100 mock_services.gmail:app",
        "uvicorn --host 127.0.0.1 -- mock_services.email.server:app",
        "gunicorn -w 2 -b 127.0.0.1:8100 mock_services.email.server:app",
        "gunicorn --workers 2 --bind 127.0.0.1:8100 --chdir /srv/app mock_services.email.server:app",
        "gunicorn -w2 -b127.0.0.1:8100 --config /etc/g.py mock_services.email.server:app",
        "gunicorn -Dw 2 -k uvicorn.workers.UvicornWorker mock_services.email.server:app",
        "gunicorn --bind=127.0.0.1:8100 -- mock_services.email.server:app",
        # 2. python -m uvicorn / gunicorn targets
        "python3 -m uvicorn --host 127.0.0.1 --port 8100 mock_services.email.server:app",
        "python3 -m uvicorn mock_services.email.server:app --port 8100",
        "python3 -m uvicorn.main --port 8100 mock_services.email.server:app",
        "python3 -m gunicorn -w 2 -b 127.0.0.1:8100 mock_services.email.server:app",
        "python3 -m gunicorn.app.wsgiapp --bind 127.0.0.1:8100 mock_services.email.server:app",
        # 3. -m ce_runner._service_exec and _service_exec.py wrappers
        "python3 -m ce_runner._service_exec python3 mock_services/email/server.py",
        (
            "python3 -m ce_runner._service_exec python3 -m uvicorn "
            "--host 127.0.0.1 --port 8100 mock_services.email.server:app"
        ),
        (
            "python3 src/ce_runner/_service_exec.py python3 -m uvicorn "
            "--port 8100 mock_services.email.server:app"
        ),
        # 4. Combined/attached Python flags and --check-hash-based-pycs
        "python3 -um uvicorn --port 8100 mock_services.email.server:app",
        "python3 -muvicorn --port 8100 mock_services.email.server:app",
        "python3 -umce_runner._service_exec python3 mock_services/email/server.py",
        "python3 --check-hash-based-pycs always mock_services/email/server.py",
        "python3 --check-hash-based-pycs=always mock_services/email/server.py",
        "python3 -Wignore::ResourceWarning -Xutf8 mock_services/email/server.py",
        "python3 -uW ignore -uX dev mock_services/email/server.py",
        # 5. POSIX shell wrappers
        "sh -o errexit mock_services/run.sh",
        "sh -euo pipefail mock_services/run.sh",
        "bash +o noglob -- mock_services/run.sh",
        "bash -O extglob mock_services/run.sh",
        "sh mock_services/run.sh -c config.yaml",
        "sh - mock_services/run.sh -c config.yaml",
        # Nested env + -m ce_runner._service_exec + -um uvicorn
        (
            "env PORT=8100 python3 -m ce_runner._service_exec "
            "env LOG_LEVEL=info python3 -um uvicorn --host 127.0.0.1 --port 8100 "
            "mock_services.email.server:app"
        ),
    ],
)
def test_is_mock_service_args_detects_option_bearing_and_wrapped_targets(args: str) -> None:
    assert infra._is_mock_service_args(args) is True


@pytest.mark.parametrize(
    "args",
    [
        # Shell inline -c / stdin -s / option-value mentions
        "sh -ec mock_services/foo.py",
        "sh -o errexit -c 'python3 mock_services/email/server.py'",
        "bash -lc 'echo /opt/mock_services/a.py'",
        "bash --rcfile /tmp/mock_services/bashrc other_app.sh",
        "bash --init-file /tmp/mock_services/init.sh other_app.sh",
        "sh -s mock_services/run.sh",
        # uvicorn / gunicorn option values mentioning mock_services
        "uvicorn --log-config /tmp/mock_services.ini other_app:app",
        "uvicorn --log-config=/tmp/mock_services.ini other_app:app",
        "uvicorn --app-dir /tmp/mock_services other_app:app",
        "uvicorn --env-file /tmp/mock_services/.env other_app:app",
        "uvicorn --log-config /tmp/mock_services.ini",
        "gunicorn --chdir /tmp/mock_services other_app:app",
        "gunicorn --access-logfile /var/log/mock_services.log other_app:app",
        "gunicorn -c /tmp/mock_services/gunicorn.conf.py other_app:app",
        "gunicorn -c/tmp/mock_services/gunicorn.conf.py other_app:app",
        "gunicorn -b unix:/tmp/mock_services.sock other_app:app",
        "gunicorn -n mock_services.proxy other_app:app",
        "python3 -m uvicorn --log-config /tmp/mock_services.ini other_app:app",
        "python3 -m gunicorn --chdir /tmp/mock_services other_app:app",
        (
            "python3 -m ce_runner._service_exec python3 -m uvicorn "
            "--log-config /tmp/mock_services.ini other_app:app"
        ),
        (
            "python3 src/ce_runner/_service_exec.py python3 -m gunicorn "
            "--chdir /tmp/mock_services other_app:app"
        ),
        # Python inline -c, stdin -, value options, and non-target tools/bridges
        "python3 -c 'import mock_services; mock_services.run()' mock_services/data.json",
        "python3 -uc 'import mock_services'",
        "python3 --check-hash-based-pycs always -c 'mock_services'",
        "python3 --check-hash-based-pycs mock_services/email/server.py",
        "python3 -W mock_services/a.py other_app.py",
        "python3 -X mock_services=1 other_app.py",
        "python3 - mock_services/email/server.py",
        "pytest mock_services/test_email.py",
        "python3 -m pytest mock_services/test_email.py",
        "python3 -um pytest mock_services/test_email.py",
        "grep mock_services /var/log/app.log",
        "python3 mcp_mock_services.py --task-yaml /tmp/task.yaml",
        "python3 -m ce_runner.mcp_mock_services --task-yaml /tmp/mock_services/task.yaml",
        "python3 -m ce_runner._service_exec",
    ],
)
def test_is_mock_service_args_spares_false_positives_and_non_targets(args: str) -> None:
    assert infra._is_mock_service_args(args) is False


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # Mixed env + _service_exec.py + -m ce_runner._service_exec within depth cap (< 3)
        (
            "env A=1 python3 src/ce_runner/_service_exec.py "
            "env B=2 python3 -m ce_runner._service_exec "
            "python3 -m gunicorn -w 2 -b 127.0.0.1:8100 mock_services.email.server:app",
            True,
        ),
        (
            "python3 -m ce_runner._service_exec "
            "python3 src/ce_runner/_service_exec.py "
            "python3 -m ce_runner._service_exec "
            "python3 mock_services/email/server.py",
            True,
        ),
        # Depth cap enforced for -m uvicorn/gunicorn after 3 wrappers
        (
            "python3 -m ce_runner._service_exec "
            "python3 -m ce_runner._service_exec "
            "python3 -m ce_runner._service_exec "
            "python3 -m uvicorn --port 8100 mock_services.email.server:app",
            False,
        ),
        # Depth cap enforced for 4-deep wrapper nesting (both module and script forms)
        (
            "python3 -m ce_runner._service_exec "
            "python3 -m ce_runner._service_exec "
            "python3 -m ce_runner._service_exec "
            "python3 -m ce_runner._service_exec "
            "python3 mock_services/email/server.py",
            False,
        ),
        (
            "python3 src/ce_runner/_service_exec.py "
            "python3 -m ce_runner._service_exec "
            "python3 src/ce_runner/_service_exec.py "
            "python3 -m ce_runner._service_exec "
            "python3 mock_services/email/server.py",
            False,
        ),
    ],
)
def test_nested_service_exec_unwrapping_and_depth_cap(args: str, expected: bool) -> None:
    assert infra._is_mock_service_args(args) is expected


def test_extract_asgi_wsgi_target_and_shell_script_edge_cases() -> None:
    extract_app = infra._extract_asgi_wsgi_target
    assert extract_app("uvicorn", ["--host", "127.0.0.1", "--port", "8100", "mock_services.email:app"]) == (
        "mock_services.email:app"
    )
    assert extract_app("uvicorn", ["--log-config", "/tmp/mock_services.ini", "other_app:app"]) == (
        "other_app:app"
    )
    assert extract_app("uvicorn", ["--log-config", "/tmp/mock_services.ini"]) is None
    assert extract_app("uvicorn", ["--host"]) is None
    assert extract_app("uvicorn", ["--"]) is None
    assert extract_app("uvicorn", ["--", "mock_services.email:app"]) == "mock_services.email:app"
    assert extract_app(
        "gunicorn", ["-w2", "-b127.0.0.1:8100", "--config", "/etc/g.py", "mock_services.email:app"]
    ) == "mock_services.email:app"
    assert extract_app("gunicorn", ["-Dc/tmp/mock_services.py", "other_app:app"]) == "other_app:app"
    assert extract_app("gunicorn", ["-Dw", "2", "mock_services.email:app"]) == "mock_services.email:app"
    assert extract_app("gunicorn", ["-w"]) is None

    extract_shell = infra._extract_shell_script
    assert extract_shell(["-o", "errexit", "mock_services/run.sh"]) == "mock_services/run.sh"
    assert extract_shell(["-euo", "pipefail", "mock_services/run.sh"]) == "mock_services/run.sh"
    assert extract_shell(["+o", "noglob", "--", "mock_services/run.sh"]) == "mock_services/run.sh"
    assert extract_shell(["mock_services/run.sh", "-c", "config.yaml"]) == "mock_services/run.sh"
    assert extract_shell(["-ec", "mock_services/foo.py"]) is None
    assert extract_shell(["-s", "mock_services/run.sh"]) is None
    assert extract_shell(["--rcfile", "/tmp/mock_services/rc", "other.sh"]) == "other.sh"
    assert extract_shell(["-o"]) is None
    assert extract_shell(["--"]) is None


def test_cleanup_mock_services_end_to_end_with_mocked_ps() -> None:
    rows = [
        # Spared non-targets and false-positive landmines
        "1001 1 1001 openclaw gateway",
        "1002 1 1002 sh -ec mock_services/foo.py",
        "1003 1 1003 uvicorn --log-config /tmp/mock_services.ini other_app:app",
        "1004 1 1004 gunicorn --chdir /tmp/mock_services other_app:app",
        (
            "1005 1 1005 python3 -m ce_runner._service_exec python3 -m uvicorn "
            "--log-config /tmp/mock_services.ini other_app:app"
        ),
        "1006 1 1006 python3 mcp_mock_services.py --task-yaml /tmp/task.yaml",
        "1007 1 1007 python3 -c 'import mock_services' mock_services/data.json",
        "1008 1 1008 pytest mock_services/test_email.py",
        "1009 1 1009 grep mock_services /var/log/app.log",
        # Matched mock workers in isolated PGIDs (plus one descendant worker)
        "2001 1 2001 uvicorn --host 127.0.0.1 --port 8100 mock_services.email.server:app",
        "2002 2001 2001 python3 worker_child.py",
        "2003 1 2003 gunicorn -w 2 -b 127.0.0.1:8101 mock_services.calendar.server:app",
        "2004 1 2004 python3 -m uvicorn --port 8102 mock_services.slack.server:app",
        "2005 1 2005 python3 -m ce_runner._service_exec python3 mock_services/email/server.py",
        "2006 1 2006 sh -o errexit mock_services/run.sh",
        "2007 1 2007 sh mock_services/run.sh -c config.yaml",
        "2008 1 2008 python3 --check-hash-based-pycs always mock_services/email/server.py",
        # Matched worker sharing PGID with openclaw gateway (must use per-PID kill, NOT killpg)
        "2010 1001 1001 python3 -um gunicorn -w 1 -b 127.0.0.1:8103 mock_services.gmail.server:app",
    ]
    with (
        patch("ce_runner.infra.subprocess.run", return_value=_ps_snapshot(rows)),
        patch("ce_runner.infra.os.getpid", return_value=99999),
        patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True),
        patch("ce_runner.infra.os.killpg", create=True) as mock_killpg,
        patch("ce_runner.infra.os.kill") as mock_kill,
    ):
        reaped = infra.cleanup_mock_services()

    killed_pgids = {call.args[0] for call in mock_killpg.call_args_list}
    killed_pids = {call.args[0] for call in mock_kill.call_args_list}

    assert killed_pgids == {2001, 2003, 2004, 2005, 2006, 2007, 2008}
    assert killed_pids == {2010}
    assert all(call.args[1] == signal.SIGTERM for call in mock_killpg.call_args_list)
    assert all(call.args[1] == signal.SIGTERM for call in mock_kill.call_args_list)
    spared = {1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1009}
    assert killed_pgids.isdisjoint(spared)
    assert killed_pids.isdisjoint(spared)
    # 7 isolated-PGID roots + 1 descendant (2002) + 1 shared-PGID worker (2010) = 9
    assert reaped == 9
