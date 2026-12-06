"""Regression tests: equivalent destructive rm/kill spellings (issue #11550).

The destructive rules matched only exact literal flag tokens, so
semantically identical spellings (combined short flags, case variants,
long options and abbreviations, kill signal forms) fell through to
`default` and were sandboxed instead of denied.
"""

import unittest

from agent_sec_cli.sandbox.classify_command import CommandClassifier


class TestDestructiveFlagSpellings(unittest.TestCase):
    def setUp(self):
        self.classifier = CommandClassifier()

    def _assert_destructive(self, command):
        result = self.classifier.classify(command)
        self.assertEqual(result["decision"], "destructive", command)

    def test_rm_combined_and_case_variant_flags(self):
        for command in (
            "rm -Rf /",
            "rm -fR /etc",
            "rm -vrf /usr",
            "rm -if /",
        ):
            with self.subTest(command=command):
                self._assert_destructive(command)

    def test_rm_long_options_and_abbreviations(self):
        for command in (
            "rm --force --recursive /",
            "rm --recursive --force /home",
            "rm --fo -r /var",
            "rm --f -r /",
            "rm --r --force /etc",
            "rm --force /",
        ):
            with self.subTest(command=command):
                self._assert_destructive(command)

    def test_rm_destructive_through_wrappers(self):
        for command in (
            "sudo rm -Rf /",
            "bash -c 'rm -Rf /'",
            "/bin/rm -Rf /",
        ):
            with self.subTest(command=command):
                self._assert_destructive(command)

    def test_kill_sigkill_spellings(self):
        for command in (
            "kill -s KILL -1",
            "kill -s 9 -1",
            "kill -SIGKILL -1",
            "kill -sKILL -1",
            "kill -s9 -1",
            "kill -n 9 -1",
            "kill -n KILL -1",
            "kill -s SIGKILL -1",
            "kill --signal=KILL -1",
            "kill --signal 9 -1",
            "kill --signal KILL -1",
            "kill -s KILL -- -1",
            "/bin/kill -s9 -1",
            "bash -c 'kill -s KILL -1'",
        ):
            with self.subTest(command=command):
                self._assert_destructive(command)

    def test_already_destructive_spellings_unchanged(self):
        for command in (
            "rm -rf /",
            "rm -fr /usr",
            "rm -rf -- /",
            "kill -9 -1",
            "kill -KILL -1",
        ):
            with self.subTest(command=command):
                self._assert_destructive(command)

    def test_non_destructive_commands_unchanged(self):
        expected = {
            "rm -rf /tmp/foo": "dangerous",
            "rm /tmp/foo": "default",
            "rm -r /tmp/foo": "dangerous",
            "rm -i /": "default",
            "kill -9 1234": "default",
            "kill -TERM -1": "default",
            "kill -s TERM -1": "default",
            "find . -exec rm {} \\;": "dangerous",
            "sed -i s/x/y/ f": "dangerous",
            "git status": "safe",
        }
        for command, decision in expected.items():
            with self.subTest(command=command):
                self.assertEqual(
                    self.classifier.classify(command)["decision"],
                    decision,
                    command,
                )

    def test_rm_force_without_recursive_on_critical_path(self):
        # -f alone on a critical target was already destructive; keep it.
        self._assert_destructive("rm -f /etc/passwd")


if __name__ == "__main__":
    unittest.main()
