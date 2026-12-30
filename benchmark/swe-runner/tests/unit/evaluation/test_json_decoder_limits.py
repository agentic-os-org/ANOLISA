# Copyright 2026 Alibaba Cloud
# SPDX-License-Identifier: Apache-2.0
"""Exercise JSON validation before SWE-bench can publish or grade predictions."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from typer.testing import CliRunner

from swe_runner.evaluation import service

_PREDICTION = '{"instance_id":"i1","model_name_or_path":"model","model_patch":"diff"}'
_ROW = '{"instance_id":"i1"}'


class JsonDecoderLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = Mock()
        modules = {
            "swebench": SimpleNamespace(run_evaluation=self.backend),
            "swebench.harness.constants": SimpleNamespace(
                RUN_EVALUATION_LOG_DIR=Path("logs/run_evaluation"),
                LOG_REPORT="report.json",
                LOG_INSTANCE="run_instance.log",
                LOG_TEST_OUTPUT="test_output.txt",
            ),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.object(service, "_install_swebench_rootless_copy_patch"))
        self.probe = self.enterContext(patch.object(service, "_ensure_docker_host_for_rootless_context"))

    def _prepare(self, suffix: str = ".json") -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.output = self.root / "evaluate"
        self.output.mkdir()
        self.latest = self.output / "predictions.normalized.json"
        self.latest.write_bytes(b"previous")
        self.run_dir = self.output / "logs/run_evaluation/manual"
        self.predictions = self.root / f"preds{suffix}"
        self.dataset = self.root / f"tasks{suffix}"
        for path, row in ((self.predictions, _PREDICTION), (self.dataset, _ROW)):
            path.write_text(f"[{row}]" if suffix == ".json" else f"{row}\n", encoding="utf-8")

    def _evaluate(self) -> None:
        service.run_evaluation(self.predictions, self.output, subset=str(self.dataset), run_id="manual")

    def _assert_no_side_effects(self) -> None:
        self.probe.assert_not_called()
        self.backend.assert_not_called()
        self.assertEqual(self.latest.read_bytes(), b"previous")
        self.assertFalse((self.output / "prediction-inputs").exists())
        self.assertFalse((self.run_dir / "local-dataset.sha256").exists())

    def _assert_rejected(self, name: str, payload: str, cause: type[Exception]) -> None:
        self._prepare(Path(name).suffix)
        saved = {"run.json": self.run_dir / "run.json", "report.json": self.run_dir / "model/i1/report.json"}
        path = saved.get(name, self.root / name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".jsonl":
            # Even after a usable prediction or a matching ID, the next row must be decoded.
            payload = path.read_text(encoding="utf-8") + payload
        path.write_text(payload, encoding="utf-8")
        with self.assertRaises(service.PredictionInputError) as raised:
            self._evaluate()
        error = raised.exception
        self.assertIs(type(error.__cause__), cause)
        message = str(error)
        if path == self.predictions:
            self.assertIn("Could not read predictions", message)
            self.assertIn(str(path), message)
        elif path == self.dataset and cause is json.JSONDecodeError:
            self.assertIn("local dataset", message)
        else:
            self.assertIn("--run-id", message)
            if path == self.dataset:
                self.assertIn("local dataset", message)
            else:
                self.assertIn(path.name, message)
                self.assertIn("manual", message)
        if cause is RecursionError and name not in saved:
            self.assertIn("JSON nesting", message)
            self.assertIn(str(path), message)
        self._assert_no_side_effects()
        self.assertEqual(path.read_text(encoding="utf-8"), payload)

    def _check_inputs(self, payload: str, cause: type[Exception]) -> None:
        for name in ("preds.json", "preds.jsonl", "tasks.json", "tasks.jsonl", "run.json", "report.json"):
            with self.subTest(name=name):
                self._assert_rejected(name, payload, cause)

    def test_real_decoder_limit(self) -> None:
        deep = '{"extra":' + "[" * 20_000 + "0" + "]" * 20_000 + "}"
        try:
            json.loads(deep)
        except RecursionError:
            self._check_inputs(deep, RecursionError)
        else:
            # Newer decoders may accept this depth. The runner imposes no separate limit.
            self._prepare()
            self.dataset.write_text(f'[{{"instance_id":"i1","metadata":{deep}}}]', encoding="utf-8")
            self._evaluate()
            self.backend.assert_called_once()

    def test_decoder_failure_on_any_python_version(self) -> None:
        # Exercise both json.loads and incremental decoding at their common boundary.
        original = json.JSONDecoder.raw_decode

        def decode(decoder: json.JSONDecoder, s: str, idx: int = 0) -> tuple[Any, int]:
            if s == '{"extra":0}':
                raise RecursionError("decoder limit")
            return original(decoder, s, idx)

        with patch.object(json.JSONDecoder, "raw_decode", decode):
            self._check_inputs('{"extra":0}', RecursionError)

    def test_malformed_json(self) -> None:
        self._check_inputs("{", json.JSONDecodeError)

    def test_duplicate_saved_fields(self) -> None:
        for name in ("report.json", "run.json"):
            with self.subTest(name=name):
                self._assert_rejected(name, '{"a":1,"a":2}', ValueError)

    def test_cli_names_the_predictions_file(self) -> None:
        self._prepare()
        with patch.dict(sys.modules, {"datasets": Mock(), "json5": Mock()}):
            from swe_runner.cli import app

            args = ["evaluate", "-p", str(self.predictions), "-o", str(self.root)]
            with (
                patch("swe_runner.cli_commands.setup_logging"),
                patch.object(json.JSONDecoder, "raw_decode", side_effect=RecursionError),
            ):
                result = CliRunner().invoke(app, args)
        self.assertEqual(result.exit_code, 1)
        self.assertIsInstance(result.exception, SystemExit)
        self.assertIn(self.predictions.name, result.output.replace("\n", ""))
        self.assertIn("JSON nesting", " ".join(result.output.split()))
        self._assert_no_side_effects()

    def test_valid_jsonl_publishes_predictions_and_dataset_digest(self) -> None:
        self._prepare(".jsonl")
        with patch.object(json, "dumps", wraps=json.dumps) as encode:
            self._evaluate()
        encode.assert_called_once_with({"i1": json.loads(_PREDICTION)}, indent=2, allow_nan=False)
        self.backend.assert_called_once()
        self.assertEqual(self.backend.call_args.kwargs["instance_ids"], ["i1"])
        self.assertEqual(json.loads(self.latest.read_bytes()), {"i1": json.loads(_PREDICTION)})
        self.assertTrue((self.run_dir / "local-dataset.sha256").is_file())

    def test_encoder_limit_precedes_dataset_digest_and_probe(self) -> None:
        for suffix in (".json", ".jsonl"):
            with self.subTest(suffix=suffix):
                self._prepare(suffix)
                error = RecursionError("encoder limit")
                with (
                    patch.object(json, "dumps", side_effect=error),
                    self.assertRaises(service.PredictionInputError) as raised,
                ):
                    self._evaluate()
                self.assertIs(raised.exception.__cause__, error)
                self.assertIn("encode normalized predictions", str(raised.exception))
                self.assertIn(str(self.predictions), str(raised.exception))
                self._assert_no_side_effects()

    def test_dataset_open_recursion_is_not_a_json_error(self) -> None:
        for suffix in (".json", ".jsonl"):
            with self.subTest(suffix=suffix):
                self._prepare(suffix)
                error = RecursionError("open")
                with patch.object(Path, "open", side_effect=error), self.assertRaises(RecursionError) as raised:
                    list(service._local_instance_ids(self.dataset))
                self.assertIs(raised.exception, error)

    def test_stream_recursion_is_not_a_json_error(self) -> None:
        for suffix in (".json", ".jsonl"):
            with self.subTest(suffix=suffix):
                self._prepare(suffix)
                error = RecursionError("read")
                with patch.object(Path, "open") as opened:
                    stream = opened.return_value.__enter__.return_value
                    stream.read.side_effect = error
                    stream.__iter__.side_effect = error
                    with self.assertRaises(RecursionError) as predictions:
                        service._load_normalized_predictions(self.predictions)
                    with self.assertRaises(RecursionError) as dataset:
                        list(service._local_instance_ids(self.dataset))
                self.assertIs(predictions.exception, error)
                self.assertIs(dataset.exception, error)

    def test_saved_file_read_recursion_is_not_a_json_error(self) -> None:
        for name in ("run.json", "model/i1/report.json"):
            with self.subTest(name=name):
                self._prepare()
                path = self.run_dir / name
                path.parent.mkdir(parents=True)
                path.write_text("{}", encoding="utf-8")
                error = RecursionError("read_text")
                with (
                    patch.object(Path, "read_text", autospec=True, side_effect=error) as read,
                    self.assertRaises(RecursionError) as raised,
                ):
                    self._evaluate()
                read.assert_called_once_with(path, encoding="utf-8-sig")
                self.assertIs(raised.exception, error)
                self._assert_no_side_effects()

    def test_parquet_recursion_is_not_a_json_error(self) -> None:
        self._prepare()
        self.dataset = self.root / "tasks.parquet"
        self.dataset.touch()
        parquet = SimpleNamespace(ParquetFile=Mock(side_effect=RecursionError("parquet")))
        with patch.dict(sys.modules, {"pyarrow.parquet": parquet}), self.assertRaisesRegex(RecursionError, "parquet"):
            self._evaluate()
        self.backend.assert_not_called()

    def test_backend_recursion_is_not_a_json_error(self) -> None:
        self._prepare()
        self.backend.side_effect = RecursionError("grading")
        with self.assertRaisesRegex(RecursionError, "grading"):
            self._evaluate()
