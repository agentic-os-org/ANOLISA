"""Regression tests for destructive command option aliases."""

import unittest

from agent_sec_cli.sandbox.sandbox_policy import generate_sandbox_policy


class TestDestructiveFlagAliases(unittest.TestCase):
    def _assert_policy(self, command: str, classification: str, decision: str) -> None:
        policy = generate_sandbox_policy(command, "/workspace")
        self.assertEqual(policy["classification"], classification, command)
        self.assertEqual(policy["decision"], decision, command)

    def test_rm_force_and_recursive_aliases_deny_critical_targets(self) -> None:
        commands = (
            "rm -Rf /",
            "rm -fR /etc",
            "rm -R -f /",
            "rm -vrf /usr",
            "rm --force --recursive /",
            "rm --recursive --force /home",
            "rm --fo -r /",
            "rm --f --r /var",
            "rm --rec --fo /",
            "rm /boot -r -f",
            "rm -rf -- /",
            "sudo rm -Rf /",
            "sudo rm --force --recursive /",
            "bash -c 'rm -Rf /'",
            "bash -c 'rm --force --recursive /'",
        )

        for command in commands:
            with self.subTest(command=command):
                self._assert_policy(command, "destructive", "deny")

    def test_rm_aliases_keep_noncritical_targets_in_the_sandbox(self) -> None:
        for command in (
            "rm -Rf /tmp/build",
            "rm --force --recursive /tmp/build",
        ):
            with self.subTest(command=command):
                self._assert_policy(command, "dangerous", "sandbox")

    def test_rm_regular_files_and_flag_like_names_are_not_denied(self) -> None:
        for command in (
            "rm report-rf.log",
            "rm -f report-rf.log",
            "rm -- -rf",
            "rm -- -rf /tmp/report",
        ):
            with self.subTest(command=command):
                policy = generate_sandbox_policy(command, "/workspace")
                self.assertNotEqual(policy["classification"], "destructive", command)
                self.assertNotEqual(policy["decision"], "deny", command)

    def test_rm_flags_after_option_terminator_are_operands(self) -> None:
        self._assert_policy("rm -- -rf /", "default", "sandbox")

    def test_kill_sigkill_aliases_deny_the_all_process_target(self) -> None:
        commands = (
            "kill -9 -1",
            "kill -KILL -1",
            "kill -SIGKILL -1",
            "kill -SIGKILL -- -1",
            "kill -s KILL -1",
            "kill -s SIGKILL -1",
            "kill -s 9 -1",
            "kill -sKILL -1",
            "kill -n 9 -1",
            "kill -n9 -1",
            "kill --signal=KILL -1",
            "kill --signal=SIGKILL -- -1",
            "kill --signal SIGKILL -1",
            "kill --signal 9 -1",
            "kill -KILL -- -1",
            "kill -s KILL -- -1",
            "/bin/kill -s9 -1",
            "sudo kill --signal=KILL -1",
            "bash -c 'kill -s KILL -- -1'",
        )

        for command in commands:
            with self.subTest(command=command):
                self._assert_policy(command, "destructive", "deny")

    def test_kill_non_sigkill_signals_and_other_targets_are_not_denied(self) -> None:
        commands = (
            "kill -- -1",
            "kill -s TERM -1",
            "kill --signal=0 -1",
            "kill -0 -1",
            "kill -9 42",
            "kill -s KILL 42",
            "kill -TERM 42",
        )

        for command in commands:
            with self.subTest(command=command):
                policy = generate_sandbox_policy(command, "/workspace")
                self.assertNotEqual(policy["classification"], "destructive", command)
                self.assertNotEqual(policy["decision"], "deny", command)


if __name__ == "__main__":
    unittest.main()
