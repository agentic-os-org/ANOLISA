"""The AW gate covers private storage, runtime leases and distributor tooling."""

import json
from pathlib import Path
import tomllib
from unittest.mock import patch

from test_ci_checks import AW, GateFixture, gate


class StoreBoundaryGateTests(GateFixture):
    def test_store_and_runtime_remain_inside_framework_crates(self) -> None:
        repo = AW.parents[1]
        manifest = tomllib.loads((AW / "Cargo.toml").read_text())
        dependencies = manifest["workspace"]["dependencies"]
        self.assertNotIn("local-package", dependencies)
        self.assertNotIn("local-package-runtime", dependencies)
        for crate in ("aw-package", "aw-exec"):
            manifest = tomllib.loads((AW / "crates" / crate / "Cargo.toml").read_text())
            self.assertNotIn("local-package", manifest.get("dependencies", {}))
            self.assertNotIn("local-package-runtime", manifest.get("dependencies", {}))
        source = (AW / "crates/aw-package/src/lib.rs").read_text()
        self.assertIn("mod store;", source)
        self.assertNotIn("pub mod store;", source)
        for workflow in ("aw-ci.yml", "aw-integration.yml"):
            text = (repo / ".github/workflows" / workflow).read_text()
            self.assertNotIn("distribution/crates/", text)
            self.assertIn("providers/agent-sec-core", text)
            self.assertIn("providers/tokenless", text)
            self.assertIn("providers/ask", text)

    def test_ws_ckpt_selection_uses_the_complete_pr_diff(self) -> None:
        base, head = "a" * 40, "b" * 40
        event = {"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}
        unrelated = ["src/aw/crates/aw-service/tests/internal.rs", "providers/ask/src/main.rs"]
        for path in unrelated:
            with self.subTest(path=path), patch.object(gate, "git", return_value=path):
                plan = gate.scope("pull_request", event, head)
                self.assertTrue(plan.selected)
                self.assertFalse(plan.ws_ckpt)
        for path in (
            "providers/ws-ckpt/src/main.rs", "src/aw/crates/aw-provider/src/lib.rs",
            "src/aw/crates/aw-provider/schemas/request.json", "src/aw/Cargo.toml",
            "distribution/Makefile", "distribution/packaging/aw/templates/ws-ckpt.json",
            "src/ws-ckpt/src/skills/ws-ckpt/SKILL.md", "src/aw/scripts/check_inventory.py",
            "providers/ws-ckpt/Cargo.lock\0" + unrelated[0],
        ):
            with self.subTest(path=path), patch.object(gate, "git", return_value=path):
                plan = gate.scope("pull_request", event, head)
                self.assertTrue(plan.selected)
                self.assertTrue(plan.ws_ckpt)

    def test_all_workspaces_have_full_checks_and_compiled_inventory(self) -> None:
        self.assert_provider_checks(daily=False, event="pull_request", flag="false")

    def test_only_an_explicit_pr_skip_omits_ws_ckpt_compilation(self) -> None:
        for event, flag in (("pull_request", "false"), ("pull_request", "true"),
                            ("pull_request", ""), ("merge_group", "false")):
            with self.subTest(event=event, flag=flag):
                self.assert_provider_checks(daily=True, event=event, flag=flag)

    def assert_provider_checks(self, daily: bool, event: str, flag: str) -> None:
        repo = self.root
        aw = repo / "src/aw"
        providers = [
            repo / "providers" / name
            for name in ("agent-sec-core", "tokenless", "ask", "semantic-arbiter", "ws-ckpt")
        ]
        calls = []

        def run(command: list[str], cwd: Path, **kwargs: object) -> str:
            calls.append((command, cwd))
            if command[:2] == ["cargo", "metadata"]:
                return json.dumps(
                    {"workspace_root": str(cwd), "packages": [], "workspace_members": []}
                )
            return ""

        env = {"GITHUB_EVENT_NAME": event, "AW_CHECK_WS_CKPT": flag}
        with patch.dict(gate.os.environ, env), patch.object(gate, "REPO", repo), patch.object(
            gate, "AW", aw
        ), patch.object(gate, "candidate", return_value="a" * 40), patch.object(
            gate, "selftest"
        ), patch.object(
            gate, "run", side_effect=run
        ), patch.object(
            gate, "structure"
        ) as layout, patch.object(
            gate, "package_permissions"
        ), patch.object(
            gate, "check_inventory"
        ) as inventory, patch(
            "check_native.load"
        ):
            gate.check(daily=daily)
        layout_rows = layout.call_args.args[0]["provider_workspaces"]
        self.assertEqual([Path(row["workspace_root"]) for row in layout_rows], providers)
        selected = providers
        if daily and event == "pull_request" and flag == "false":
            selected = providers[:-1]
            self.assertEqual([args[:2] for args, cwd in calls if cwd == providers[-1]],
                             [["cargo", "metadata"]])
        for root in [aw, *selected]:
            for command in (["fmt", "clippy", "test"] if daily else ["fmt", "clippy", "test", "doc"]):
                self.assertTrue(
                    any(args[:2] == ["cargo", command] and cwd == root for args, cwd in calls),
                    f"missing {command} for {root}",
                )
        self.assertIn((["make", "check-switch"], repo / "providers/ask"), calls)
        metadata = inventory.call_args.args[0]
        self.assertNotIn("shared_workspaces", metadata)
        self.assertEqual([Path(row["workspace_root"]) for row in metadata["provider_workspaces"]], selected)
        cargo_roots = {cwd for args, cwd in calls if args[0] == "cargo"}
        self.assertEqual(cargo_roots, {aw, *providers})

    def test_delivery_scripts_are_checked_without_a_framework_binary(self) -> None:
        source = (AW / "scripts/check.py").read_text()
        self.assertIn('"distribution/packaging/aw/tests"', source)
        manifest = tomllib.loads((AW / "crates/aw-package/Cargo.toml").read_text())
        self.assertNotIn("bin", manifest)
        self.assertFalse((AW / "crates/aw-package/src/bin").exists())
