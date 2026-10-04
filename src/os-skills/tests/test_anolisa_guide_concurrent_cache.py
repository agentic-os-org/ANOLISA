import contextlib, fcntl, importlib.util, io, os, sys, tempfile, threading, time, types, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"ag_lock_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    stubs = {p: types.SimpleNamespace(BeautifulSoup=object, markdownify=lambda s, **kw: s) for p in ("requests", "bs4", "markdownify") if name == "crawl_docs" and p not in sys.modules}
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(mod)
    return mod


def _lock_dir(path: Path) -> int:
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _release_later(fd: int, action) -> threading.Thread:
    def _worker():
        time.sleep(0.1)
        action()
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    t = threading.Thread(target=_worker)
    t.start()
    return t


class AnolisaGuideConcurrentCacheLockTests(unittest.TestCase):
    def test_setup_env_waits_reuses_and_keeps_check_nonblocking(self) -> None:
        setup_env = _load("setup_env")
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / ".cache" / "anolisa"
            parent.mkdir(parents=True)
            fd, ready = _lock_dir(parent), {"ok": False}
            with mock.patch.object(setup_env, "USER_CACHE_DIR", parent), mock.patch.object(setup_env, "VENV_DIR", parent / ".venv"), mock.patch.object(setup_env, "check_venv", return_value=False), mock.patch("sys.argv", ["setup_env.py", "--check"]), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as chk:
                    setup_env.main()
                self.assertEqual(chk.exception.code, 1)
            t = _release_later(fd, lambda: ready.__setitem__("ok", True))
            try:
                with mock.patch.object(setup_env, "USER_CACHE_DIR", parent), mock.patch.object(setup_env, "VENV_DIR", parent / ".venv"), mock.patch.object(setup_env, "VENV_LOCK_TIMEOUT", 2.0), mock.patch.object(setup_env, "check_venv", side_effect=lambda: ready["ok"]), mock.patch.object(setup_env, "create_venv", side_effect=AssertionError("must reuse")), mock.patch("sys.argv", ["setup_env.py"]), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        setup_env.main()
                    self.assertEqual(ctx.exception.code, 0)
            finally:
                t.join()

    def test_check_docs_and_crawl_docs_share_output_dir_lock(self) -> None:
        check_docs, crawl_docs = _load("check_docs"), _load("crawl_docs")
        with tempfile.TemporaryDirectory() as td:
            out_dir, other = Path(td) / "guide" / "reference", Path(td) / "other"
            out_dir.mkdir(parents=True); other.mkdir()
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            t = _release_later(_lock_dir(out_dir), lambda: [(out_dir / f"{name}.md").write_text(f"# D\n> **爬取时间**: {now}\n", encoding="utf-8") for name in check_docs.REQUIRED_DOC_NAMES])
            try:
                with mock.patch.object(check_docs, "ensure_venv", return_value=Path("/usr/bin/python3")), mock.patch.object(check_docs, "TIMEOUT", 2), mock.patch.object(check_docs.subprocess, "run", side_effect=AssertionError("must reuse")), contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(check_docs.run_crawl(out_dir))
            finally:
                t.join()
            fd2 = _lock_dir(out_dir)
            try:
                with mock.patch.object(check_docs, "ensure_venv", return_value=Path("/usr/bin/python3")), mock.patch.object(check_docs, "TIMEOUT", 0), contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(check_docs.run_crawl(out_dir))
                with mock.patch.object(crawl_docs, "OUTPUT_LOCK_TIMEOUT", 0.0), mock.patch.object(crawl_docs, "crawl_all_docs", return_value={"failed_count": 0, "total_docs": 13}) as m, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(crawl_docs.main(["--output-dir", str(out_dir)]), 1); m.assert_not_called()
                    with mock.patch.dict(os.environ, {"ANOLISA_GUIDE_LOCK_FD": str(fd2)}):
                        self.assertEqual(crawl_docs.main(["--output-dir", str(out_dir)]), 0)
                    m.assert_called_once_with(out_dir)
                    self.assertEqual(crawl_docs.main(["--output-dir", str(other)]), 0)
            finally:
                fcntl.flock(fd2, fcntl.LOCK_UN); os.close(fd2)


if __name__ == "__main__":
    unittest.main()
