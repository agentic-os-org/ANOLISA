"""Regression tests for shell wrapper fail-open, prefix unwrapping, and dd path normalization."""

import shlex
import unittest

from agent_sec_cli.sandbox.classify_command import (
    CommandClassifier,
    _unwrap_command_prefix,
)
from agent_sec_cli.sandbox.sandbox_policy import generate_sandbox_policy


class TestClassifyCommandWrappers(unittest.TestCase):
    def setUp(self):
        self.classifier = CommandClassifier()

    def test_direct_argv_and_shell_script_boundaries(self):
        argv = ["bash", "-c", "echo ok", "$(rm -rf /)"]
        self.assertEqual(
            self.classifier._extract_shell_commands(argv, reject_unsafe_ops=False),
            [["echo", "ok"]],
        )
        for prefix in ([], ["sudo"], ["env"], ["nohup"], ["command"]):
            self.assertNotEqual(
                self.classifier.classify(shlex.join(prefix + argv))["decision"],
                "destructive",
            )

    def test_unterminated_inner_quote(self):
        argv = ["bash", "-c", "echo don't; echo $(rm -rf /)"]
        self.assertNotEqual(
            self.classifier.classify(shlex.join(argv))["decision"], "destructive"
        )

    def test_quoted_heredoc_and_following_command(self):
        for header in ("<<'EOF'", '<<-"EOF"'):
            script = f"cat {header}\nrm -rf /\n$(shutdown -h now)\nEOF"
            argv = ["bash", "-c", script]
            self.assertNotEqual(
                self.classifier.classify(shlex.join(argv))["decision"], "destructive"
            )
            argv[-1] += "\nrm -rf /"
            self.assertIn(
                ["rm", "-rf", "/"],
                self.classifier._extract_shell_commands(argv, reject_unsafe_ops=False),
            )

    def test_shell_redirection_and_subshell_bypasses_are_blocked(self):
        destructive_commands = (
            'bash -c "rm -rf / >/dev/null"',
            'bash -c "rm -rf / 2>/dev/null"',
            'bash -c "rm -rf / >/dev/null 2>&1"',
            'bash -c "rm -rf />/dev/null"',
            'bash -c "rm -rf / &>/dev/null"',
            'bash -c "rm -rf / >&/dev/null"',
            'bash -c "rm -rf / >|/dev/null"',
            'bash -c "rm -rf / 1>|/dev/null"',
            'bash -c "(rm -rf /)"',
            'bash -c "(echo ok && rm -rf /) 2>/dev/null"',
            'bash -c "{ rm -rf /; }"',
            r'''bash -c "echo \"it's\"; echo $(rm -rf /)"''',
            r'''bash -c "printf \"it's ok\n\"; echo $(shutdown -h now)"''',
            'bash -c "echo $(rm -rf /)"',
            'bash -c "echo `rm -rf /`"',
            'bash -c "echo $(echo $(rm -rf /))"',
            'bash -c "echo `echo $(rm -rf /)`"',
            """bash -c 'echo $(echo `rm -rf /`)'""",
            'bash -c "echo hi & rm -rf /"',
            'sh -c "shutdown -h now >/dev/null"',
            'zsh -c "mkfs.ext4 /dev/sda 2>&1"',
        )
        for command in destructive_commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "destructive", command)

    def test_shell_dangerous_commands_with_redirection_are_blocked(self):
        dangerous_commands = (
            'bash -c "chmod 777 /tmp/a >/dev/null"',
            'bash -c "chown root:root /tmp/a 2>/dev/null"',
            'bash -c "(git clean -fd) >/dev/null 2>&1"',
            'bash -c "rm -rf ./build >/dev/null"',
        )
        for command in dangerous_commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "dangerous", command)

    def test_shell_c_option_combinations_and_double_dash_boundary(self):
        destructive_commands = (
            'bash -e -c "shutdown -h now"',
            'bash -xc "rm -rf /"',
            'bash -euxc "rm -rf /etc"',
            'sh -e -u -c "mkfs.ext4 /dev/sda"',
            'bash -o pipefail -c "rm -rf /"',
            'bash -O extglob -c "rm -rf /"',
            'bash +O globstar -c "shutdown -h now"',
            'bash --rcfile /tmp/evil.sh -c "rm -rf /"',
            'bash --login -c "reboot"',
        )
        for command in destructive_commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "destructive", command)

        # After --, -c is no longer a shell option.
        result = self.classifier.classify('bash -- -c "rm -rf /"')
        self.assertEqual(result["decision"], "default")

    def test_nested_shell_wrappers_and_bounded_recursion(self):
        nested_destructive = (
            """bash -c "sh -c 'rm -rf / >/dev/null'" """,
            """bash -c "sh -c 'bash -c \\"shutdown -h now\\"'" """,
            'bash -c "sudo -u root rm -rf /"',
            """bash -c "sudo -u root bash -c 'rm -rf /'" """,
            """env FOO=1 bash -e -c "sh -xc 'nohup rm -rf / >/dev/null'" """,
        )
        for command in nested_destructive:
            with self.subTest(command=command):
                result = self.classifier.classify(command.strip())
                self.assertEqual(result["decision"], "destructive", command)

        result = self.classifier.classify('bash -c "sudo -u root ls"')
        self.assertEqual(result["decision"], "dangerous")

        # Deeply nested wrapper beyond max_depth should terminate cleanly without error.
        deep = 'bash -c "sh -c \'bash -c \\"sh -c \\\\\\"bash -c ls\\\\\\"\\"\'"'
        deep_result = self.classifier.classify(deep)
        self.assertIn(deep_result["decision"], ("default", "safe"))

    def test_prefix_wrappers_destructive_and_dangerous(self):
        destructive_commands = (
            "FOO=1 shutdown -h now",
            "FOO=1 BAR=2 rm -rf /",
            "sudo -u root rm -rf /",
            "sudo -g wheel -n -E -H -i shutdown -h now",
            "sudo -C 3 -h localhost -p prompt -r role -t type -U user reboot",
            "sudo -u root -- rm -rf /",
            "sudo -nu root rm -rf /",
            "sudo -uroot rm -rf /",
            "sudo -nuroot rm -rf /",
            "sudo -pPrompt rm -rf /",
            "sudo -hlocalhost rm -rf /",
            "env rm -rf /",
            "env -i -u PATH FOO=1 shutdown -h now",
            "env --ignore-environment --unset=PATH -- mkfs.ext4 /dev/sda",
            'env -S "rm -rf /"',
            'env --split-string="rm -rf /"',
            'env --split-string "rm -rf /"',
            'env -iS "rm -rf /"',
            'env -iS"rm -rf /"',
            'env -S "FOO=1 -u PATH rm -rf /"',
            "env -iu PATH rm -rf /",
            "env -iuPATH rm -rf /",
            "env -iC /tmp rm -rf /",
            "env -iC/tmp rm -rf /",
            "nohup rm -rf /",
            "nohup -- shutdown -h now",
            "command rm -rf /",
            "command -p shutdown -h now",
            "command -v rm -rf /",
            "command -V shutdown",
            "env -i FOO=1 sudo -u root -- nohup command -p rm -rf /",
        )
        for command in destructive_commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "destructive", command)

        dangerous_commands = (
            "nohup chmod 777 /tmp/a",
            "env FOO=1 chmod 777 /tmp/a",
            'env -S "chmod 777 /tmp/a"',
            "FOO=1 sudo ls",
            "env sudo -u root ls",
            "nohup sudo -u root ls",
            "sudo -u root ls",
            "sudo",
            "sudo -u root",
            "sudo -v",
        )
        for command in dangerous_commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "dangerous", command)

    def test_unwrap_command_prefix_helper_edge_cases(self):
        self.assertEqual(_unwrap_command_prefix(["sudo"]), ["sudo"])
        self.assertEqual(
            _unwrap_command_prefix(["sudo", "-u", "root"]), ["sudo", "-u", "root"]
        )
        self.assertEqual(_unwrap_command_prefix(["env"]), ["env"])
        self.assertEqual(_unwrap_command_prefix(["env", "FOO=1"]), ["env", "FOO=1"])
        self.assertEqual(_unwrap_command_prefix(["FOO=1"]), ["FOO=1"])
        self.assertEqual(
            _unwrap_command_prefix(
                [
                    "env",
                    "-i",
                    "-u",
                    "PATH",
                    "FOO=1",
                    "sudo",
                    "-u",
                    "root",
                    "--",
                    "nohup",
                    "command",
                    "-p",
                    "ls",
                    "-la",
                ]
            ),
            ["ls", "-la"],
        )

    def test_dd_path_normalization(self):
        destructive_dd = (
            "dd if=/dev/zero of=/dev//sda",
            "dd if=/dev/zero of=/dev/./sda",
            "dd if=/dev/zero of=//dev/sda",
            "dd if=/dev/zero of=/dev/foo/../nvme0n1",
            'bash -c "dd if=/dev/zero of=/dev//sda 2>/dev/null"',
            "sudo -u root dd if=/dev/zero of=/dev/./vda",
        )
        for command in destructive_dd:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "destructive", command)

        non_destructive_dd = (
            "dd if=/dev/zero of=./disk.img bs=1M count=1",
            "dd if=/dev/zero of=/tmp/disk.img bs=1M count=1",
        )
        for command in non_destructive_dd:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "default", command)

    def test_non_destructive_and_safe_controls(self):
        # Redirection inside bash -c must NOT be classified as safe.
        self.assertEqual(
            self.classifier.classify('bash -c "ls -la >/dev/null"')["decision"],
            "default",
        )
        # Safe commands without unsafe operators remain safe.
        self.assertEqual(
            self.classifier.classify('bash -c "ls -la && pwd"')["decision"],
            "safe",
        )
        # Benign wrapper usages must not be misclassified as destructive or dangerous.
        for command in (
            "env",
            'env -S ""',
            "env ls -la",
            "FOO=1",
            "FOO=1 ls -la",
            "nohup ls -la",
            "command -p ls -la",
            'bash --rcfile /tmp/evil.sh -i -c "ls"',
            'bash --rcfile=/tmp/evil.sh -c "ls"',
            'bash --init-file /tmp/evil.sh -c "ls"',
            'bash --init-file=/tmp/evil.sh -c "ls"',
        ):
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "default", command)

        # sudo -u root ls is dangerous (privilege escalation), NOT destructive.
        self.assertEqual(
            self.classifier.classify("sudo -u root ls")["decision"],
            "dangerous",
        )
        # Workspace rm -rf with redirection is dangerous, NOT destructive.
        self.assertEqual(
            self.classifier.classify('bash -c "rm -rf ./build >/dev/null"')["decision"],
            "dangerous",
        )

    def test_generate_sandbox_policy_integration(self):
        cwd = "/workspace"

        # 1. Destructive wrapper commands must be denied directly.
        for command in (
            'bash -c "rm -rf / >/dev/null"',
            'env -S "rm -rf /"',
            "sudo -uroot rm -rf /",
        ):
            with self.subTest(command=command):
                policy = generate_sandbox_policy(command, cwd)
                self.assertEqual(policy["decision"], "deny", command)
                self.assertEqual(policy["classification"], "destructive", command)

        # 2. Dangerous command (sudo + network-grantable subcommand) stays workspace-write with restricted network.
        sudo_npm = generate_sandbox_policy("sudo -u root npm install", cwd)
        self.assertEqual(sudo_npm["decision"], "sandbox")
        self.assertEqual(sudo_npm["classification"], "dangerous")
        self.assertEqual(sudo_npm["sandbox_mode"], "workspace-write")
        argv = sudo_npm["sandbox_argv"]
        net_idx = argv.index("--network-sandbox-policy")
        self.assertEqual(argv[net_idx + 1], '"restricted"')

        # 3. Redirection inside bash -c falls back to default (workspace-write), not read-only safe.
        redir_ls = generate_sandbox_policy('bash -c "ls >/dev/null"', cwd)
        self.assertEqual(redir_ls["decision"], "sandbox")
        self.assertEqual(redir_ls["classification"], "default")
        self.assertEqual(redir_ls["sandbox_mode"], "workspace-write")

        # 4. Safe compound shell command stays read-only.
        safe_ls = generate_sandbox_policy('bash -c "ls && pwd"', cwd)
        self.assertEqual(safe_ls["decision"], "sandbox")
        self.assertEqual(safe_ls["classification"], "safe")
        self.assertEqual(safe_ls["sandbox_mode"], "read-only")


if __name__ == "__main__":
    unittest.main()
