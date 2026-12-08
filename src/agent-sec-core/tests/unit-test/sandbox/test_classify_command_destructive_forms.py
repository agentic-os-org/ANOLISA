"""Regression tests: equivalent spellings of destructive rm/kill must be denied.

The destructive layer used to match exact tokens only (``-rf``/``-fr`` for rm,
``-9 -1``/``-KILL -1`` for kill), so ``rm -Rf /`` or ``kill -s KILL -1`` fell
through to ``default``/``dangerous`` and were run in a sandbox instead of denied.
"""

import unittest

from agent_sec_cli.sandbox.classify_command import CommandClassifier
from agent_sec_cli.sandbox.sandbox_policy import generate_sandbox_policy

CWD = "/home/user/proj"

# Spellings already covered before the fix (controls).
KNOWN_DESTRUCTIVE = (
    "rm -rf /",
    "rm -fr /usr",
    "rm -rf -- /",
    "rm -f /etc",
    "kill -9 -1",
    "kill -KILL -1",
)

RM_FORMS = (
    "rm -Rf /",
    "rm -fR /etc",
    "rm -vrf /usr",
    "rm -rfv /var",
    "rm -r -f /boot",
    "rm -f -r /home",
    "rm --force --recursive /",
    "rm --recursive --force /home",
    "rm --force -r /lib64",
    "rm --fo -r /var",
    "rm --f -R /root",
    "rm -f -- /",
    "/bin/rm -Rf /",
)

KILL_FORMS = (
    "kill -s KILL -1",
    "kill -s 9 -1",
    "kill -sKILL -1",
    "kill -s9 -1",
    "kill -n 9 -1",
    "kill -SIGKILL -1",
    "kill -sigkill -1",
    "kill --signal=KILL -1",
    "kill --signal KILL -1",
    "kill --signal 9 -1",
    "kill --sig=9 -1",
    "kill -s KILL -- -1",
    "kill -9 -- -1",
    "kill -1 -s KILL",
    "/bin/kill -s9 -1",
)

WRAPPED_FORMS = (
    "sudo rm -Rf /",
    "sudo rm --force --recursive /etc",
    "bash -c 'rm -Rf /'",
    "sh -c 'echo hi && rm --force -r /usr'",
    "sudo kill -s KILL -1",
    "bash -c 'kill -s KILL -1'",
    "sudo bash -c 'kill --signal=9 -1'",
)

# Must NOT be denied: not a force-delete of a critical dir / not SIGKILL to all.
NOT_DESTRUCTIVE = (
    "rm file.txt",
    "rm -r /etc/foo",
    "rm -Rf ./build",
    "rm --force ./build",
    "rm -rf /tmp/build",
    "rm -R /etc",
    "rm --recursive /etc",
    "rm -- -f /",
    "rm -r -- --force /",
    "kill -9 123",
    "kill -s KILL 123",
    "kill --signal=KILL 123",
    "kill -s TERM -1",
    "kill --signal=TERM -1",
    "kill -n 15 -1",
    "kill -15 -1",
    "kill -1",
    "kill -l",
    "kill -s0 123",
    "kill -" + "9" * 5000 + " -1",
    "kill --signal=" + "9" * 5000 + " -1",
)


class TestDestructiveSpellings(unittest.TestCase):
    def setUp(self):
        self.classifier = CommandClassifier()

    def _assert_denied(self, command):
        result = self.classifier.classify(command)
        self.assertEqual(result["decision"], "destructive", command)
        policy = generate_sandbox_policy(command, CWD)
        self.assertEqual(policy["decision"], "deny", command)

    def test_known_forms_still_denied(self):
        for command in KNOWN_DESTRUCTIVE:
            with self.subTest(command=command):
                self._assert_denied(command)

    def test_rm_force_recursive_variants_denied(self):
        for command in RM_FORMS:
            with self.subTest(command=command):
                self._assert_denied(command)

    def test_kill_sigkill_all_variants_denied(self):
        for command in KILL_FORMS:
            with self.subTest(command=command):
                self._assert_denied(command)

    def test_wrapped_variants_denied(self):
        for command in WRAPPED_FORMS:
            with self.subTest(command=command):
                self._assert_denied(command)

    def test_benign_lookalikes_not_denied(self):
        for command in NOT_DESTRUCTIVE:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertNotEqual(result["decision"], "destructive", command)
                policy = generate_sandbox_policy(command, CWD)
                self.assertEqual(policy["decision"], "sandbox", command)

    def test_existing_dangerous_layer_unchanged(self):
        for command in ("rm -rf ./build", "rm -f a.txt", "rm -r dir"):
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "dangerous", command)


if __name__ == "__main__":
    unittest.main()
