#!/usr/bin/env python3
"""Regression tests for dropped provider model refs on OpenClaw reruns.

Re-running the installer for the same provider without a previously listed
``--extra-model`` replaces that provider's model array (lists overwrite in
``deep_merge``) while ``agents.defaults.models`` keeps the old key. The
installer must warn about the exact key without deleting it or its alias,
without restoring the old provider definition, and without warning for
untouched providers or refs that were never defined in this file.
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_dropped_refs_under_test", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load_installer()


def make_args(*extra_argv):
    argv = [
        "install_openclaw.py",
        "--api-key",
        "test-placeholder-key",
        "--skip-preflight",
        *extra_argv,
    ]
    with patch.object(sys, "argv", argv):
        return installer.parse_args()


class DroppedModelRefsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "openclaw.json"

    def apply(self, *extra_argv, dry_run=False):
        config, _metadata = installer.build_config(make_args(*extra_argv))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            installer.apply_config(config, self.config_path, dry_run=dry_run)
        return output.getvalue()

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def provider_model_ids(self, data, provider="bailian"):
        return [
            entry["id"]
            for entry in data["models"]["providers"][provider]["models"]
        ]

    def test_rerun_omitting_extra_model_warns_and_preserves_ref_and_backup(self):
        self.apply("--extra-model", "lab-x")
        data = self.read_config()
        data["agents"]["defaults"]["models"]["bailian/lab-x"] = {
            "alias": "example-x"
        }
        self.config_path.write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        before = self.config_path.read_bytes()

        output = self.apply()

        self.assertIn("[WARN]", output)
        self.assertIn("bailian/lab-x", output)
        self.assertIn("--extra-model", output)
        merged = self.read_config()
        self.assertNotIn("lab-x", self.provider_model_ids(merged))
        self.assertEqual(
            merged["agents"]["defaults"]["models"]["bailian/lab-x"],
            {"alias": "example-x"},
        )
        backup = self.config_path.with_name(self.config_path.name + ".bak")
        self.assertEqual(backup.read_bytes(), before)

    def test_rerun_warns_about_fallback_without_catalog_entry(self):
        self.apply("--extra-model", "lab-x")
        data = self.read_config()
        defaults = data["agents"]["defaults"]
        del defaults["models"]["bailian/lab-x"]
        fallbacks = ["bailian/lab-x", "bailian/external", "other/lab-x"]
        defaults["model"]["fallbacks"] = fallbacks
        self.config_path.write_text(json.dumps(data), encoding="utf-8")

        output = self.apply()

        self.assertIn("[WARN]", output)
        self.assertEqual(output.count("bailian/lab-x"), 1)
        self.assertNotIn("bailian/external", output)
        self.assertNotIn("other/lab-x", output)
        merged = self.read_config()
        self.assertNotIn("lab-x", self.provider_model_ids(merged))
        self.assertEqual(merged["agents"]["defaults"]["model"]["fallbacks"], fallbacks)

    def test_rerun_warns_about_agent_overrides_without_default_references(self):
        for selection in (
            "bailian/lab-x",
            {"primary": "bailian/lab-x"},
            {"primary": "bailian/glm-5", "fallbacks": ["bailian/lab-x"]},
        ):
            with self.subTest(selection=selection):
                self.apply("--extra-model", "lab-x")
                data = self.read_config()
                data["agents"]["defaults"]["models"].pop("bailian/lab-x")
                entries = {
                    "research": {"model": selection},
                    "review": {
                        "model": {
                            "fallbacks": ["bailian/external", "other/lab-x", None],
                        }
                    },
                    "invalid": None,
                }
                data["agents"]["entries"] = entries
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertIn("[WARN]", output)
                self.assertEqual(output.count("bailian/lab-x"), 1)
                self.assertNotIn("bailian/external", output)
                self.assertNotIn("other/lab-x", output)
                merged = self.read_config()
                self.assertNotIn("lab-x", self.provider_model_ids(merged))
                self.assertEqual(merged["agents"]["entries"], entries)

    def test_rerun_checks_tool_models_without_catalog_entries(self):
        ref = "bailian/lab-x"
        self.apply("--extra-model", "lab-x")
        data = self.read_config()
        data["agents"]["defaults"]["models"].pop(ref)
        initial = json.dumps(data)
        for key, selection in (
            ("imageModel", ref),
            ("pdfModel", {"primary": "bailian/glm-5", "fallbacks": [ref]}),
            ("mediaModels", {"image": {"primary": ref}, "video": {"primary": ref}}),
            ("utilityModel", {"primary": ref}),
            ("decisionModel", ref),
            ("entries", {"research": {"utilityModel": ref}}),
            ("entries", {"review": {"decisionModel": ref}}),
        ):
            with self.subTest(key=key, selection=selection):
                data = json.loads(initial)
                agents = data["agents"]
                target = agents if key == "entries" else agents["defaults"]
                target[key] = selection
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertEqual(output.count(ref), 1)
                self.assertIn("--extra-model", output)
                merged = self.read_config()
                self.assertNotIn("lab-x", self.provider_model_ids(merged))
                agents = merged["agents"]
                target = agents if key == "entries" else agents["defaults"]
                self.assertEqual(target[key], selection)

    def test_rerun_ignores_non_selection_fields(self):
        self.apply("--extra-model", "lab-x")
        data = self.read_config()
        defaults = data["agents"]["defaults"]
        ref = "bailian/lab-x"
        defaults["models"].pop(ref)
        defaults["mediaModels"] = {"metadata": ref, "music": {"label": ref}}
        defaults["decisionModel"] = {"primary": ref}
        defaults["imageModel"] = {"fallbacks": ref}
        self.config_path.write_text(json.dumps(data), encoding="utf-8")

        self.assertNotIn(ref, self.apply())

    def test_rerun_warns_about_agents_list_models_without_catalog_entry(self):
        ref = "bailian/lab-x"
        self.apply("--extra-model", "lab-x")
        base_data = self.read_config()
        base_data["agents"]["defaults"]["models"].pop(ref)
        initial = json.dumps(base_data)

        cases = (
            ("model-str", {"id": "worker", "model": ref}),
            ("model-primary", {"id": "worker", "model": {"primary": ref}}),
            (
                "model-fallback",
                {
                    "id": "worker",
                    "model": {"primary": "bailian/glm-5", "fallbacks": [ref]},
                },
            ),
            ("utility-str", {"id": "worker", "utilityModel": ref}),
            (
                "utility-fallback",
                {
                    "id": "worker",
                    "utilityModel": {
                        "primary": "bailian/glm-5",
                        "fallbacks": [ref],
                    },
                },
            ),
            ("decision-str", {"id": "worker", "decisionModel": ref}),
            ("subagents-str", {"id": "worker", "subagents": {"model": ref}}),
            (
                "subagents-primary",
                {"id": "worker", "subagents": {"model": {"primary": ref}}},
            ),
            (
                "subagents-fallback",
                {
                    "id": "worker",
                    "subagents": {
                        "model": {
                            "primary": "bailian/glm-5",
                            "fallbacks": [ref],
                        }
                    },
                },
            ),
            (
                "heartbeat-str",
                {
                    "id": "worker",
                    "heartbeat": {"every": "30m", "model": ref},
                },
            ),
        )

        for label, entry in cases:
            with self.subTest(case=label):
                data = json.loads(initial)
                agent_list = [
                    None,
                    ref,
                    42,
                    entry,
                    {
                        "id": "other",
                        "model": "other/lab-x",
                        "subagents": {"model": "bailian/external"},
                        "heartbeat": {"model": "other/lab-x"},
                    },
                ]
                data["agents"]["list"] = agent_list
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertIn("[WARN]", output)
                self.assertEqual(output.count(ref), 1)
                self.assertIn("--extra-model", output)
                self.assertNotIn("bailian/external", output)
                self.assertNotIn("other/lab-x", output)
                merged = self.read_config()
                self.assertNotIn("lab-x", self.provider_model_ids(merged))
                self.assertEqual(merged["agents"]["list"], agent_list)

    def test_rerun_warns_about_subagents_and_heartbeat_in_defaults_and_entries(
        self,
    ):
        ref = "bailian/lab-x"
        self.apply("--extra-model", "lab-x")
        base_data = self.read_config()
        base_data["agents"]["defaults"]["models"].pop(ref)
        initial = json.dumps(base_data)

        subagent_selections = (
            ("str", ref),
            ("primary", {"primary": ref}),
            ("fallback", {"primary": "bailian/glm-5", "fallbacks": [ref]}),
        )
        for label, selection in subagent_selections:
            with self.subTest(scope="defaults.subagents", shape=label):
                data = json.loads(initial)
                data["agents"]["defaults"]["subagents"]["model"] = selection
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertIn("[WARN]", output)
                self.assertEqual(output.count(ref), 1)
                self.assertIn("--extra-model", output)
                merged = self.read_config()
                self.assertNotIn("lab-x", self.provider_model_ids(merged))
                self.assertEqual(
                    merged["agents"]["defaults"]["subagents"]["model"],
                    selection,
                )
                self.assertIn(
                    "maxConcurrent",
                    merged["agents"]["defaults"]["subagents"],
                )

            with self.subTest(scope="entries.subagents", shape=label):
                data = json.loads(initial)
                entries = {"research": {"subagents": {"model": selection}}}
                data["agents"]["entries"] = entries
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertIn("[WARN]", output)
                self.assertEqual(output.count(ref), 1)
                self.assertIn("--extra-model", output)
                merged = self.read_config()
                self.assertNotIn("lab-x", self.provider_model_ids(merged))
                self.assertEqual(merged["agents"]["entries"], entries)

        with self.subTest(scope="defaults.heartbeat"):
            data = json.loads(initial)
            heartbeat = {"every": "30m", "model": ref}
            data["agents"]["defaults"]["heartbeat"] = heartbeat
            self.config_path.write_text(json.dumps(data), encoding="utf-8")

            output = self.apply()

            self.assertIn("[WARN]", output)
            self.assertEqual(output.count(ref), 1)
            self.assertIn("--extra-model", output)
            merged = self.read_config()
            self.assertNotIn("lab-x", self.provider_model_ids(merged))
            self.assertEqual(
                merged["agents"]["defaults"]["heartbeat"], heartbeat
            )

        with self.subTest(scope="entries.heartbeat"):
            data = json.loads(initial)
            entries = {"monitor": {"heartbeat": {"every": "15m", "model": ref}}}
            data["agents"]["entries"] = entries
            self.config_path.write_text(json.dumps(data), encoding="utf-8")

            output = self.apply()

            self.assertIn("[WARN]", output)
            self.assertEqual(output.count(ref), 1)
            self.assertIn("--extra-model", output)
            merged = self.read_config()
            self.assertNotIn("lab-x", self.provider_model_ids(merged))
            self.assertEqual(merged["agents"]["entries"], entries)

    def test_rerun_warns_once_when_ref_spans_defaults_entries_and_list(self):
        ref = "bailian/lab-x"
        self.apply("--extra-model", "lab-x")
        data = self.read_config()
        data["agents"]["defaults"]["models"].pop(ref)
        data["agents"]["defaults"]["subagents"]["model"] = ref
        data["agents"]["defaults"]["heartbeat"] = {"every": "30m", "model": ref}
        entries = {
            "research": {
                "subagents": {"model": {"primary": ref}},
                "heartbeat": {"model": ref},
            }
        }
        agent_list = [
            {
                "id": "worker-a",
                "model": ref,
                "subagents": {
                    "model": {"primary": "bailian/glm-5", "fallbacks": [ref]}
                },
            },
            {
                "id": "worker-b",
                "heartbeat": {"every": "10m", "model": ref},
            },
        ]
        data["agents"]["entries"] = entries
        data["agents"]["list"] = agent_list
        self.config_path.write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        before = self.config_path.read_bytes()

        output = self.apply()

        self.assertIn("[WARN]", output)
        self.assertEqual(output.count(ref), 1)
        self.assertIn("--extra-model", output)
        merged = self.read_config()
        self.assertNotIn("lab-x", self.provider_model_ids(merged))
        self.assertEqual(
            merged["agents"]["defaults"]["subagents"]["model"], ref
        )
        self.assertEqual(
            merged["agents"]["defaults"]["heartbeat"],
            {"every": "30m", "model": ref},
        )
        self.assertEqual(merged["agents"]["entries"], entries)
        self.assertEqual(merged["agents"]["list"], agent_list)
        backup = self.config_path.with_name(self.config_path.name + ".bak")
        self.assertEqual(backup.read_bytes(), before)

    def test_rerun_ignores_malformed_agents_list_subagents_and_heartbeat(self):
        ref = "bailian/lab-x"
        self.apply("--extra-model", "lab-x")
        base_data = self.read_config()
        base_data["agents"]["defaults"]["models"].pop(ref)
        initial = json.dumps(base_data)

        malformed_cases = (
            ("list-str", {"list": ref}),
            ("list-dict", {"list": {"id": "worker", "model": ref}}),
            ("list-int", {"list": 42}),
            ("list-non-dict-items", {"list": [None, ref, 42, [ref]]}),
            (
                "list-bad-nested",
                {
                    "list": [
                        {
                            "id": "worker",
                            "subagents": ref,
                            "heartbeat": ref,
                            "decisionModel": {"primary": ref},
                        },
                        {
                            "id": "worker-2",
                            "subagents": {
                                "model": {"fallbacks": ref, "label": ref}
                            },
                            "heartbeat": {"model": {"primary": ref}},
                        },
                        {
                            "id": "worker-3",
                            "subagents": [ref],
                            "heartbeat": {"model": [ref]},
                        },
                        {
                            "id": "unrelated",
                            "model": "other/lab-x",
                            "subagents": {"model": "other/lab-x"},
                            "heartbeat": {"model": "bailian/external"},
                        },
                    ]
                },
            ),
            (
                "entries-bad-nested",
                {
                    "entries": {
                        "a": {"subagents": ref, "heartbeat": [ref]},
                        "b": {
                            "subagents": {"model": 123},
                            "heartbeat": {"model": {"primary": ref}},
                        },
                        "c": {
                            "subagents": {"model": "other/lab-x"},
                            "heartbeat": {"model": "bailian/external"},
                        },
                    }
                },
            ),
            (
                "defaults-bad-heartbeat-and-subagents",
                {
                    "defaults_patch": {
                        "heartbeat": {"model": {"primary": ref}},
                        "subagents": {
                            "maxConcurrent": 8,
                            "model": {"fallbacks": ref},
                        },
                    }
                },
            ),
            (
                "defaults-non-dict-heartbeat",
                {"defaults_patch": {"heartbeat": ref}},
            ),
        )

        for label, patch_spec in malformed_cases:
            with self.subTest(case=label):
                data = json.loads(initial)
                if "defaults_patch" in patch_spec:
                    data["agents"]["defaults"].update(
                        patch_spec["defaults_patch"]
                    )
                else:
                    data["agents"].update(patch_spec)
                self.config_path.write_text(json.dumps(data), encoding="utf-8")

                output = self.apply()

                self.assertIn("Config written", output)
                self.assertNotIn("[WARN]", output)
                self.assertNotIn(ref, output)

        # Direct helper check for malformed defaults.subagents (deep_merge
        # overwrites a non-dict defaults.subagents during apply_config).
        existing = {
            "models": {"providers": {"bailian": {"models": [{"id": "lab-x"}]}}}
        }
        config = {"models": {"providers": {"bailian": {"models": []}}}}
        merged = {
            "models": {"providers": {"bailian": {"models": [{"id": "glm-5"}]}}},
            "agents": {
                "defaults": {
                    "subagents": ref,
                    "heartbeat": [ref],
                },
                "entries": {"a": {"heartbeat": {"model": 42}}},
                "list": "not-a-list",
            },
        }
        self.assertEqual(
            installer.find_dropped_provider_model_refs(existing, config, merged),
            [],
        )

    def test_helper_returns_sorted_dropped_refs(self):
        existing = {
            "models": {
                "providers": {
                    "bailian": {"models": [{"id": "lab-z"}, {"id": "lab-x"}]}
                }
            }
        }
        config = {"models": {"providers": {"bailian": {"models": []}}}}
        merged = {
            "models": {"providers": {"bailian": {"models": [{"id": "glm-5"}]}}},
            "agents": {
                "defaults": {
                    "models": {"bailian/lab-z": {}, "bailian/lab-x": {}}
                }
            },
        }
        self.assertEqual(
            installer.find_dropped_provider_model_refs(existing, config, merged),
            ["bailian/lab-x", "bailian/lab-z"],
        )

    def test_rerun_with_extra_model_or_builtin_emits_no_warning(self):
        self.apply("--extra-model", "lab-x")
        output = self.apply("--extra-model", "lab-x")
        self.assertNotIn("[WARN]", output)
        self.assertIn("lab-x", self.provider_model_ids(self.read_config()))

        # glm-5 is a built-in payg model: omitting it as an extra model
        # still leaves its provider definition in the generated list.
        self.apply("--extra-model", "glm-5")
        output = self.apply()
        self.assertNotIn("[WARN]", output)
        self.assertIn("glm-5", self.provider_model_ids(self.read_config()))

    def test_switching_provider_does_not_warn_about_untouched_provider(self):
        self.apply("--extra-model", "lab-x")
        output = self.apply("--provider-id", "other-provider")
        self.assertNotIn("[WARN]", output)
        merged = self.read_config()
        self.assertIn("lab-x", self.provider_model_ids(merged))
        self.assertIn(
            "bailian/lab-x", merged["agents"]["defaults"]["models"]
        )

    def test_never_defined_ref_does_not_warn(self):
        self.apply()
        data = self.read_config()
        data["agents"]["defaults"]["models"]["bailian/external-x"] = {
            "alias": "external"
        }
        self.config_path.write_text(json.dumps(data), encoding="utf-8")

        output = self.apply()

        self.assertNotIn("[WARN]", output)
        self.assertEqual(
            self.read_config()["agents"]["defaults"]["models"][
                "bailian/external-x"
            ],
            {"alias": "external"},
        )

    def test_dry_run_and_malformed_existing_values_do_not_crash_or_warn(self):
        self.apply("--extra-model", "lab-x")
        before = self.config_path.read_bytes()
        output = self.apply(dry_run=True)
        self.assertNotIn("[WARN]", output)
        self.assertEqual(self.config_path.read_bytes(), before)

        malformed_samples = [
            {"models": "bad", "agents": []},
            {
                "models": {"providers": []},
                "agents": {"defaults": {"models": []}},
            },
            {
                "models": {
                    "providers": {
                        "bailian": {"models": {"id": "lab-x"}},
                    }
                },
                "agents": {"defaults": "bad"},
            },
            {
                "models": {
                    "providers": {
                        "bailian": {
                            "models": [None, 42, {}, {"id": None}, {"id": "lab-x"}]
                        }
                    }
                },
                "agents": {"defaults": {"models": {"bailian/lab-x": {}}}},
            },
        ]
        for sample in malformed_samples:
            with self.subTest(sample=sample):
                self.config_path.write_text(json.dumps(sample), encoding="utf-8")
                output = self.apply()
                # Only the last sample has a well-formed dropped ref; the
                # malformed shapes must simply not crash. It may warn.
                self.assertIn("Config written", output)

    def test_extra_model_strips_provider_prefix(self):
        config, _metadata = installer.build_config(
            make_args(
                "--extra-model",
                "bailian/qwen3.6-plus",
                "--extra-model",
                "bailian/lab-x",
                "--extra-model",
                "lab-x",
            )
        )
        ids = [
            entry["id"]
            for entry in config["models"]["providers"]["bailian"]["models"]
        ]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("qwen3.6-plus", ids)
        self.assertIn("lab-x", ids)
        self.assertNotIn("bailian/qwen3.6-plus", ids)
        agent_models = config["agents"]["defaults"]["models"]
        self.assertIn("bailian/qwen3.6-plus", agent_models)
        self.assertIn("bailian/lab-x", agent_models)
        self.assertNotIn("bailian/bailian/qwen3.6-plus", agent_models)
        self.assertNotIn("bailian/bailian/lab-x", agent_models)

    def test_rerun_with_empty_skills_extra_dir_keeps_existing_dirs_and_model_refs(self):
        self.apply("--extra-model", "lab-x", "--skills-extra-dir", "/fixture/alpha")
        data = self.read_config()
        data["agents"]["defaults"]["models"]["bailian/lab-x"] = {"alias": "example-x"}
        data["skills"]["load"]["watch"] = False
        self.config_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        before = self.config_path.read_bytes()

        output = self.apply("--skills-extra-dir", "")
        self.assertIn("[WARN]", output)
        self.assertIn("bailian/lab-x", output)
        merged = self.read_config()
        self.assertEqual(merged["agents"]["defaults"]["models"]["bailian/lab-x"], {"alias": "example-x"})
        self.assertEqual(merged["skills"]["load"], {"extraDirs": ["/fixture/alpha"], "watch": False})
        self.assertEqual(self.config_path.with_name(self.config_path.name + ".bak").read_bytes(), before)

    def test_direct_apply_config_with_empty_extra_dirs_preserves_existing_skills_load(self):
        self.config_path.write_text(
            json.dumps({"skills": {"load": {"extraDirs": ["/fixture/alpha", "/fixture/beta"], "watch": False}}}),
            encoding="utf-8",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            installer.apply_config({"skills": {"load": {"extraDirs": []}}}, self.config_path)
            self.assertEqual(
                self.read_config()["skills"]["load"],
                {"extraDirs": ["/fixture/alpha", "/fixture/beta"], "watch": False},
            )
            installer.apply_config({"skills": {"load": {"extraDirs": ["", "/fixture/gamma"]}}}, self.config_path)
        self.assertEqual(
            self.read_config()["skills"]["load"],
            {"extraDirs": ["/fixture/alpha", "/fixture/beta", "/fixture/gamma"], "watch": False},
        )

    def test_custom_extra_model_token_bounds_fail_before_modifying_existing_config(self):
        self.apply("--extra-model", "lab-x", "--context-window", "32768", "--max-tokens", "8192")
        before = self.config_path.read_bytes()
        models_by_id = {
            entry["id"]: entry
            for entry in self.read_config()["models"]["providers"]["bailian"]["models"]
        }
        self.assertEqual(models_by_id["lab-x"]["contextWindow"], 32768)
        self.assertEqual(models_by_id["lab-x"]["maxTokens"], 8192)
        self.assertEqual(models_by_id["glm-5"]["contextWindow"], 202752)
        self.assertEqual(models_by_id["glm-5"]["maxTokens"], 16384)
        with self.assertRaises(SystemExit) as raised:
            installer.build_config(make_args("--extra-model", "lab-x", "--context-window", "32768"))
        message = str(raised.exception)
        self.assertIn("lab-x", message)
        self.assertIn("--max-tokens", message)
        self.assertIn("--context-window", message)
        self.assertEqual(self.config_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
