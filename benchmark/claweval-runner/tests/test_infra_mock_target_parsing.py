"""Regression tests for HTTP mock-service command-line parsing in ce_runner.infra."""

import pytest

from ce_runner.infra import _is_mock_service_args


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # uvicorn / gunicorn option-value flags must not swallow the app target
        ("uvicorn --host 127.0.0.1 --port 8080 mock_services.app:app", True),
        ("gunicorn -w 2 -b 0.0.0.0:8000 mock_services.wsgi:app", True),
        ("python -m uvicorn --host 127.0.0.1 mock_services.app:app", True),
        ("python -mgunicorn --bind 0.0.0.0:8000 mock_services.wsgi:app", True),
        # Non-mock app with mock_services appearing in an option value must not match
        ("uvicorn --log-config /tmp/mock_services.ini other_app:app", False),
        ("gunicorn -c /tmp/mock_services.py other_app:app", False),
        # POSIX shell flags with option arguments or combined -ec/-sc
        ("sh -o errexit mock_services/run.sh", True),
        ("bash --rcfile /tmp/mock_services.rc other_script.sh", False),
        ("sh -ec 'echo mock_services'", False),
        # Python --check-hash-based-pycs takes an argument
        ("python --check-hash-based-pycs default mock_services/run.py", True),
        ("python --check-hash-based-pycs mock_services other.py", False),
        # Combined Python -um / -Bm
        ("python -um uvicorn --port 8080 mock_services.app:app", True),
    ],
)
def test_is_mock_service_args_option_parsing(args: str, expected: bool) -> None:
    assert _is_mock_service_args(args) is expected
