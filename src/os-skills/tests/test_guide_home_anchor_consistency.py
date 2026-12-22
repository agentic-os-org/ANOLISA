#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The anolisa-guide scripts must agree on one cache root when HOME is empty.

check_docs.py resolved an empty HOME against the caller's cwd while
setup_env.py (spawned with cwd=SCRIPT_DIR) resolved it against the script
directory, so the parent looked for a venv the child never created and every
run silently re-prepped the cache.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPTS = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"


@contextlib.contextmanager
def patched_home(value: str):
    saved = os.environ.get("HOME")
    os.environ["HOME"] = value
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved


def _load(name: str) -> types.ModuleType:
    """Import the script fresh so its module constants are recomputed."""
    spec = importlib.util.spec_from_file_location(f"guide_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HomeAnchorTests(unittest.TestCase):
    def test_empty_home_resolves_one_cache_root(self) -> None:
        with patched_home(""):
            check_docs = _load("check_docs")
            setup_env = _load("setup_env")
            self.assertTrue(check_docs.USER_CACHE_DIR.is_absolute())
            self.assertEqual(
                check_docs.USER_CACHE_DIR,
                setup_env.USER_CACHE_DIR,
                "check_docs and setup_env must use the same cache root",
            )
            self.assertNotEqual(
                check_docs.USER_CACHE_DIR.parent.name,
                "cache",
                "an empty HOME must not fall back to the current working directory",
            )

    def test_empty_home_is_forwarded_to_the_child_as_an_absolute_path(self) -> None:
        with patched_home(""):
            check_docs = _load("check_docs")
            env = check_docs._build_subprocess_env()
            self.assertTrue(
                os.path.isabs(env["HOME"]),
                f"the child would resolve HOME={env['HOME']!r} against its own cwd",
            )
            self.assertEqual(Path(env["HOME"]), check_docs._resolve_user_home())
            self.assertEqual(
                Path(env["HOME"]) / ".cache" / "anolisa",
                check_docs.USER_CACHE_DIR,
                "the child must find the same cache root the parent uses",
            )
            with patched_home(env["HOME"]):
                setup_env = _load("setup_env")
            self.assertEqual(setup_env.USER_CACHE_DIR, check_docs.USER_CACHE_DIR)


if __name__ == "__main__":
    unittest.main()
