# SPDX-License-Identifier: Apache-2.0
"""Hermes gateway detection must parse .env tokens and boolean flags safely."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


def _script_without_main() -> str:
    source = SCRIPT.read_text(encoding="utf-8").rstrip()
    if not source.endswith("\nmain"):
        raise AssertionError("install.sh must end with a top-level main call")
    return source[: -len("main")]


@unittest.skipUnless(BASH, "requires Bash")
class HermesGatewayEnvTests(unittest.TestCase):
    def _run_gateway(
        self, env_bytes: bytes, *, create_whatsapp_session: bool = False
    ) -> subprocess.CompletedProcess:
        harness = (
            _script_without_main()
            + "\ncan_use_tty() { return 1; }\nIS_INTERACTIVE=false\nmaybe_start_gateway\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_bytes(env_bytes)
            if create_whatsapp_session:
                session = root / "whatsapp" / "session" / "creds.json"
                session.parent.mkdir(parents=True)
                session.write_text("{}", encoding="utf-8")
            env = {"HOME": directory, "PATH": os.environ["PATH"]}
            result = subprocess.run(
                [BASH, "-s", "--", "--hermes-home", directory],
                cwd=root,
                input=harness.encode("utf-8"),
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / "pwned").exists())
            return result

    def _read_env_value(self, env_bytes: bytes, key: str) -> str:
        harness = (
            _script_without_main() + f'\n_read_env_value "$HERMES_HOME/.env" "{key}"\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_bytes(env_bytes)
            env = {"HOME": directory, "PATH": os.environ["PATH"]}
            result = subprocess.run(
                [BASH, "-s", "--", "--hermes-home", directory],
                cwd=root,
                input=harness.encode("utf-8"),
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / "pwned").exists())
            return result.stdout.decode("utf-8")

    def test_disabled_whatsapp_values_do_not_trigger_gateway(self) -> None:
        cases = (
            b"WHATSAPP_ENABLED=false\n",
            b"WHATSAPP_ENABLED=FALSE\n",
            b"WHATSAPP_ENABLED=0\n",
            b"WHATSAPP_ENABLED=no\n",
            b"WHATSAPP_ENABLED=off\n",
            b'WHATSAPP_ENABLED=""\n',
            b"WHATSAPP_ENABLED=''\n",
            b'WHATSAPP_ENABLED="false"\n',
            b"WHATSAPP_ENABLED=false # disabled\n",
            b"export WHATSAPP_ENABLED=false\n",
            b"WHATSAPP_ENABLED=   \n",
            b"# WHATSAPP_ENABLED=true\n",
        )
        for content in cases:
            with self.subTest(content=content):
                result = self._run_gateway(content)
                output = result.stdout.decode("utf-8")
                self.assertEqual(output, "")

    def test_empty_and_placeholder_tokens_do_not_trigger_gateway(self) -> None:
        cases = (
            b'TELEGRAM_BOT_TOKEN=""\n',
            b"SLACK_BOT_TOKEN=''\n",
            b'DISCORD_BOT_TOKEN="your-token-here"\n',
            b"SLACK_APP_TOKEN='your-token-here' # don't start\n",
            b"TELEGRAM_BOT_TOKEN=   \n",
            b"TELEGRAM_BOT_TOKEN= # comment\n",
            b'TELEGRAM_BOT_TOKEN="   "\n',
            b"TELEGRAM_BOT_TOKEN=your-token-here\r\n",
            b"MY_TELEGRAM_BOT_TOKEN=real-token\n",
            b"TELEGRAM_BOT_TOKEN_OLD=real-token\n",
            b"WHATSAPP_ENABLED_EXTRA=true\n",
            b'DINGTALK_CLIENT_ID=""\n',
            b"DINGTALK_CLIENT_SECRET='your-token-here'\n",
            b"FEISHU_APP_ID=   \n",
            b"FEISHU_APP_SECRET= # comment\n",
            b"WECOM_BOT_ID=your-token-here\n",
            b'WECOM_SECRET="   "\n',
        )
        for content in cases:
            with self.subTest(content=content):
                result = self._run_gateway(content)
                output = result.stdout.decode("utf-8")
                self.assertEqual(output, "")

    def test_cn_messaging_credentials_trigger_gateway(self) -> None:
        cases = (
            b"DINGTALK_CLIENT_ID=ding-id\nDINGTALK_CLIENT_SECRET=ding-secret\n",
            b"FEISHU_APP_ID=cli_app\nFEISHU_APP_SECRET=feishu-secret\n",
            b"WECOM_BOT_ID=wecom-id\nWECOM_SECRET=wecom-secret\n",
        )
        for content in cases:
            with self.subTest(content=content):
                result = self._run_gateway(content)
                output = result.stdout.decode("utf-8")
                self.assertIn("Messaging platform token detected!", output)

    def test_enabled_whatsapp_variants_trigger_gateway_and_pairing(
        self,
    ) -> None:
        cases = (
            b"WHATSAPP_ENABLED=true\n",
            b"WHATSAPP_ENABLED=TRUE\n",
            b'WHATSAPP_ENABLED="true"\n',
            b"WHATSAPP_ENABLED='true'\n",
            b"WHATSAPP_ENABLED=1\n",
            b"WHATSAPP_ENABLED=yes\n",
            b"WHATSAPP_ENABLED=on\n",
            b"WHATSAPP_ENABLED=true # enable\n",
            b"WHATSAPP_ENABLED=true\r\n",
            b"export WHATSAPP_ENABLED=true\n",
            b'  WHATSAPP_ENABLED = " true " # spaced\n',
            b"WHATSAPP_ENABLED=true",
        )
        for content in cases:
            with self.subTest(content=content):
                result = self._run_gateway(content)
                output = result.stdout.decode("utf-8")
                self.assertIn("Messaging platform token detected!", output)
                self.assertIn("WhatsApp pairing skipped", output)

    def test_whatsapp_with_existing_session_skips_pairing(self) -> None:
        result = self._run_gateway(
            b"WHATSAPP_ENABLED=true\n", create_whatsapp_session=True
        )
        output = result.stdout.decode("utf-8")
        self.assertIn("Messaging platform token detected!", output)
        self.assertNotIn("WhatsApp pairing", output)

    def test_last_definition_wins_for_duplicate_keys(self) -> None:
        enabled = self._run_gateway(
            b"WHATSAPP_ENABLED=false\nWHATSAPP_ENABLED=true\n"
        ).stdout.decode("utf-8")
        self.assertIn("Messaging platform token detected!", enabled)
        self.assertIn("WhatsApp pairing skipped", enabled)

        disabled = self._run_gateway(
            b"WHATSAPP_ENABLED=true\nWHATSAPP_ENABLED=false\n"
        ).stdout.decode("utf-8")
        self.assertEqual(disabled, "")

        cleared = self._run_gateway(
            b'TELEGRAM_BOT_TOKEN=real-token\nTELEGRAM_BOT_TOKEN=""\n'
        ).stdout.decode("utf-8")
        self.assertEqual(cleared, "")

        overridden = self._run_gateway(
            b"TELEGRAM_BOT_TOKEN=your-token-here\nTELEGRAM_BOT_TOKEN=real-token\n"
        ).stdout.decode("utf-8")
        self.assertIn("Messaging platform token detected!", overridden)
        self.assertNotIn("WhatsApp pairing", overridden)

    def test_token_combined_with_whatsapp_flag(self) -> None:
        whatsapp_off = self._run_gateway(
            b"TELEGRAM_BOT_TOKEN=123:abc\nWHATSAPP_ENABLED=false\n"
        ).stdout.decode("utf-8")
        self.assertIn("Messaging platform token detected!", whatsapp_off)
        self.assertNotIn("WhatsApp pairing", whatsapp_off)

        whatsapp_on = self._run_gateway(
            b"TELEGRAM_BOT_TOKEN=123:abc\nWHATSAPP_ENABLED=true\n"
        ).stdout.decode("utf-8")
        self.assertIn("Messaging platform token detected!", whatsapp_on)
        self.assertIn("WhatsApp pairing skipped", whatsapp_on)

    def test_read_env_value_handles_quotes_comments_and_special_chars(
        self,
    ) -> None:
        cases = (
            (
                b"TELEGRAM_BOT_TOKEN=123:abc=def#ghi # trailing comment\n",
                "TELEGRAM_BOT_TOKEN",
                "123:abc=def#ghi",
            ),
            (
                b'TELEGRAM_BOT_TOKEN="abc # \\"def\\" \\\\" # comment\n',
                "TELEGRAM_BOT_TOKEN",
                'abc # "def" \\',
            ),
            (
                b"SLACK_BOT_TOKEN='tok#1' # don't touch\n",
                "SLACK_BOT_TOKEN",
                "tok#1",
            ),
            (
                b'DISCORD_BOT_TOKEN="$(touch pwned)*?[a]"\n',
                "DISCORD_BOT_TOKEN",
                "$(touch pwned)*?[a]",
            ),
            (
                b"export\tTELEGRAM_BOT_TOKEN=tabbed-export\r\n",
                "TELEGRAM_BOT_TOKEN",
                "tabbed-export",
            ),
            (
                b"OTHER_KEY=value\n",
                "TELEGRAM_BOT_TOKEN",
                "",
            ),
        )
        for content, key, expected in cases:
            with self.subTest(key=key, expected=expected):
                self.assertEqual(self._read_env_value(content, key), expected)

    def test_missing_env_file_is_ignored(self) -> None:
        harness = (
            _script_without_main()
            + "\ncan_use_tty() { return 1; }\nIS_INTERACTIVE=false\nmaybe_start_gateway\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            env = {"HOME": directory, "PATH": os.environ["PATH"]}
            result = subprocess.run(
                [BASH, "-s", "--", "--hermes-home", directory],
                cwd=directory,
                input=harness.encode("utf-8"),
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.decode("utf-8"), "")
