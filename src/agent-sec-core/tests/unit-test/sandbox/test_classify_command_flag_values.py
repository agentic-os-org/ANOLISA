"""Regression tests: flag values must not be read as subcommands."""

import unittest

from agent_sec_cli.sandbox.classify_command import CommandClassifier

NETWORK_GRANT = {"network": {"enabled": True}}


class TestFlagValuesAsSubcommands(unittest.TestCase):
    def setUp(self):
        self.classifier = CommandClassifier()

    def _assert_default_with_network(self, command):
        result = self.classifier.classify(command)
        self.assertEqual(result["decision"], "default", command)
        self.assertEqual(result["additional_permissions"], NETWORK_GRANT, command)

    def test_git_value_flags_keep_subcommand(self):
        for command in (
            "git -C /repo push",
            "git --work-tree /repo pull",
            "git --git-dir /repo/.git fetch",
            "git -c http.proxy=x clone https://example.com/repo",
        ):
            with self.subTest(command=command):
                self._assert_default_with_network(command)

    def test_git_clean_with_value_flag_is_dangerous(self):
        for command in ("git -C /repo clean -fd", "git --work-tree /repo clean -xdf"):
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "dangerous", command)

    def test_value_flags_keep_subcommand_per_command(self):
        commands = (
            "npm --registry https://registry.example install pkg",
            "npm --scope team install pkg",
            "pip --index-url https://pypi.example/simple install pkg",
            "pip3 -i https://pypi.example/simple download pkg",
            "cargo --manifest-path /repo/Cargo.toml build",
            "go -C /repo install example.com/cmd",
            "gem --source https://gems.example install rake",
            "yarn --cwd /repo install",
            "pnpm --filter app install",
            "bundle --gemfile /repo/Gemfile install",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                self.assertEqual(result["decision"], "default", command)
                self.assertEqual(
                    result["additional_permissions"],
                    {"network": {"enabled": True}},
                    command,
                )

    def test_docker_value_flag_keeps_subcommand(self):
        result = self.classifier.classify(
            "docker --host unix:///var/run/docker.sock run image"
        )
        self.assertEqual(result["decision"], "default")
        self.assertEqual(
            result["additional_permissions"],
            {
                "network": {"enabled": True},
                "file_system": {"write": ["/var/lib/docker"]},
            },
        )

    def test_attached_flag_values_unchanged(self):
        for command in (
            "git --git-dir=/repo/.git status",
            "git -C/repo status",
            "npm --registry=https://registry.example install pkg",
        ):
            with self.subTest(command=command):
                result = self.classifier.classify(command)
                if "install" in command:
                    self._assert_default_with_network(command)
                else:
                    self.assertEqual(result["decision"], "safe", command)

    def test_unchanged_classification(self):
        expected = {
            "git push": "default",
            "git clean -fd": "dangerous",
            "git status": "safe",
            "git -C /repo log": "safe",
            "npm install": "default",
        }
        for command, decision in expected.items():
            with self.subTest(command=command):
                self.assertEqual(
                    self.classifier.classify(command)["decision"], decision, command
                )


if __name__ == "__main__":
    unittest.main()
