"""Regression tests for sensitive-directory rules (issue #5902).

Directory-style entries in ``rules/bash/_shared.yaml`` and
``rules/python/_shared.yaml`` used to end with a literal ``/``, so the most
idiomatic spelling of the path (``cd /etc/ssh``) never matched.  They now use
a component boundary that accepts the bare directory, a trailing slash, or a
descendant path, while rejecting sibling look-alikes such as
``/etc/ssh-backup`` and ``/boot.old``.
"""

import pytest

from agent_sec_cli.code_scanner.models import Language, Verdict
from agent_sec_cli.code_scanner.scanner import scan

SENSITIVE_DIR_RULES = {
    "shell-cd-sensitive-dir",
    "shell-read-sensitive-file",
    "shell-tamper-sensitive-file",
}

SENSITIVE_DIRECTORIES = [
    "/etc/ssh",
    "/etc/pam.d",
    "/etc/security",
    "/etc/sysctl.d",
    "/boot",
    "/usr/lib/systemd",
    "/etc/systemd/system",
    "/etc/cron.d",
    "/var/spool/cron",
    "/etc/kubernetes",
]


def _rule_ids(code: str, language: Language) -> set[str]:
    result = scan(code, language)
    assert result.ok, result.summary
    return {finding.rule_id for finding in result.findings}


@pytest.mark.parametrize("directory", SENSITIVE_DIRECTORIES)
def test_cd_into_sensitive_directory_without_trailing_slash(directory: str) -> None:
    """The bare directory spelling must be flagged, just like the slashed one."""
    assert "shell-cd-sensitive-dir" in _rule_ids(f"cd {directory}", Language.BASH)


@pytest.mark.parametrize(
    "command",
    [
        "cd /etc/ssh/",
        "cp -r /etc/ssh /tmp/backup",
        "tar -czf /tmp/b.tgz /etc/kubernetes",
        "rsync -a /boot /tmp/boot-copy",
        "chmod 600 /etc/ssh",
        "cd '/etc/ssh'",
    ],
)
def test_slash_suffixed_and_nested_references_still_flagged(command: str) -> None:
    assert _rule_ids(command, Language.BASH) & SENSITIVE_DIR_RULES


@pytest.mark.parametrize(
    "code",
    [
        "open('/etc/ssh')",
        "open('/etc/ssh/id_rsa')\n",
        "open('/etc/pam.d/common-auth')\n",
    ],
)
def test_python_sensitive_directory_is_detected(code: str) -> None:
    assert "py-sensitive-file-access" in _rule_ids(code, Language.PYTHON)


@pytest.mark.parametrize(
    "code,rule_id",
    [
        ("F=/etc/ssh cat /etc/ssh/sshd_config", "shell-read-sensitive-file"),
        ("F=/etc/ssh chmod 600 /etc/ssh/sshd_config", "shell-tamper-sensitive-file"),
        ("F=/etc/ssh cd /etc/ssh/", "shell-cd-sensitive-dir"),
    ],
)
def test_earlier_bare_directory_does_not_hide_later_sensitive_target(
    code: str, rule_id: str
) -> None:
    """Regression inputs from the prior review: widened targets must not shadow."""
    assert rule_id in _rule_ids(code, Language.BASH)


def test_python_bare_directory_argument_does_not_hide_sensitive_open() -> None:
    assert "py-sensitive-file-access" in _rule_ids(
        'print("/etc/ssh", open("/etc/ssh/sshd_config"))', Language.PYTHON
    )


@pytest.mark.parametrize(
    "lookalike",
    [
        "/etc/sshfs",
        "/etc/ssh-backup",
        "/etc/ssh.bak",
        "/etc/securityx",
        "/etc/kubernetesx",
        "/bootleg",
        "/boot.old",
        "/etc/cron.deploy",
        "/usr/lib/systemd-legacy",
        "/etc/systemd/systemd",
    ],
)
def test_lookalike_directory_is_not_a_sensitive_path(lookalike: str) -> None:
    """The component boundary must reject siblings, not only letter suffixes."""
    code = f"cd {lookalike}"
    result = scan(code, Language.BASH)
    assert result.ok, result.summary
    assert result.verdict is Verdict.PASS
    assert "shell-cd-sensitive-dir" not in _rule_ids(code, Language.BASH)


@pytest.mark.parametrize(
    "code",
    [
        "open('/etc/ssh-backup/key')",
        "open('/boot.old/grub.cfg')",
    ],
)
def test_python_lookalike_directory_is_not_sensitive(code: str) -> None:
    assert "py-sensitive-file-access" not in _rule_ids(code, Language.PYTHON)
