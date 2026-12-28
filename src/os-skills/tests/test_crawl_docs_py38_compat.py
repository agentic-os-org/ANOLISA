# Copyright 2026 Alibaba Cloud Linux Team
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Python 3.8+ compatibility regression tests for the ANOLISA guide crawler."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import typing
import unittest
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
)
_BUILTIN_GENERICS = frozenset({"dict", "list", "tuple", "set", "frozenset", "type"})


def _iter_annotations(tree: ast.AST) -> Iterator[Tuple[int, ast.AST]]:
    """Yield (lineno, annotation_node) for every annotation in an AST."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                yield node.lineno, node.returns
            args = (
                list(getattr(node.args, "posonlyargs", []))
                + list(node.args.args)
                + list(node.args.kwonlyargs)
            )
            for arg in args:
                if arg.annotation is not None:
                    yield arg.lineno, arg.annotation
            for extra in (node.args.vararg, node.args.kwarg):
                if extra is not None and extra.annotation is not None:
                    yield extra.lineno, extra.annotation
        elif isinstance(node, ast.AnnAssign):
            yield node.lineno, node.annotation


class _StubTag:
    """Minimal BeautifulSoup Tag double for stdlib-only Python 3.8+ tests."""

    def __init__(
        self,
        name: str,
        attrs: Optional[Dict[str, Any]] = None,
        children: Optional[List["_StubTag"]] = None,
    ) -> None:
        self.name = name
        self.attrs = dict(attrs or {})
        self._children = list(children or [])

    def has_attr(self, key: str) -> bool:
        return key in self.attrs

    def get(self, key: str, default: Any = None) -> Any:
        return self.attrs.get(key, default)

    def find_all(self, name: str, recursive: bool = True) -> List["_StubTag"]:
        return [child for child in self._children if child.name == name]


def _load_crawl_docs_module() -> Any:
    spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_py38", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module spec from {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CrawlDocsPy38CompatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tree = ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT))

    def test_enables_future_annotations(self) -> None:
        has_future = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in self.tree.body
        )
        self.assertTrue(has_future, "crawl_docs.py must enable postponed annotations")

    def test_annotations_avoid_pep604_union_syntax(self) -> None:
        offenders = [
            lineno
            for lineno, ann in _iter_annotations(self.tree)
            if any(isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr) for sub in ast.walk(ann))
        ]
        self.assertEqual(offenders, [], f"PEP 604 '|' annotations on lines: {offenders}")

    def test_annotations_avoid_pep585_builtin_generics(self) -> None:
        offenders = [
            (lineno, sub.value.id)
            for lineno, ann in _iter_annotations(self.tree)
            for sub in ast.walk(ann)
            if isinstance(sub, ast.Subscript)
            and isinstance(sub.value, ast.Name)
            and sub.value.id in _BUILTIN_GENERICS
        ]
        self.assertEqual(offenders, [], f"PEP 585 builtin generic annotations: {offenders}")

    def test_cli_help_succeeds_without_crawl_dependencies(self) -> None:
        env = os.environ.copy()
        with tempfile.TemporaryDirectory() as blocker:
            root = Path(blocker)
            for pkg in ("markdownify", "requests", "bs4"):
                (root / pkg).mkdir()
                (root / pkg / "__init__.py").write_text(
                    f"raise ImportError('blocked {pkg}')\n", encoding="utf-8"
                )
            env["PYTHONPATH"] = str(root)
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--help"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())
        self.assertIn("--output-dir", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_direct_import_ordered_list_helpers_and_type_hints(self) -> None:
        mod = _load_crawl_docs_module()

        self.assertEqual(mod._html_int_attribute(_StubTag("li", {"value": " +12 "}), "value"), 12)
        self.assertEqual(mod._html_int_attribute(_StubTag("ol", {"start": "-3"}), "start"), -3)
        self.assertIsNone(mod._html_int_attribute(_StubTag("li"), "value"))
        self.assertIsNone(mod._html_int_attribute(_StubTag("li", {"value": "bad"}), "value"))
        self.assertIsNone(mod._html_int_attribute(_StubTag("li", {"value": 5}), "value"))

        first, reset, following = _StubTag("li"), _StubTag("li", {"value": "9"}), _StubTag("li")
        ordered = _StubTag("ol", {"start": "4"}, [first, reset, following])
        self.assertEqual(
            mod._ordered_item_numbers(ordered),
            {id(first): 4, id(reset): 9, id(following): 10},
        )

        rev_a, rev_b = _StubTag("li"), _StubTag("li")
        self.assertEqual(
            mod._ordered_item_numbers(_StubTag("ol", {"reversed": ""}, [rev_a, rev_b])),
            {id(rev_a): 2, id(rev_b): 1},
        )

        self.assertEqual(typing.get_type_hints(mod._html_int_attribute)["return"], Optional[int])
        self.assertEqual(typing.get_type_hints(mod._ordered_item_numbers)["return"], Dict[int, int])


if __name__ == "__main__":
    unittest.main()
