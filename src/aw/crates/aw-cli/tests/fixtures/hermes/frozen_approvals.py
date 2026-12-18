"""Run the SDK approval case in its supported frozen-source, dependency-only venv."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main(checkout, aw, output):
    revision = "3b421578588243f920886e6fe79a6faa87ea026e"
    aw_root = Path(__file__).resolve().parents[5]
    with tempfile.TemporaryDirectory(prefix="aw-frozen-hermes-") as temp:
        root = Path(temp)
        source, venv = root / "source", root / "venv"
        source.mkdir(mode=0o700)
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv), "UV_LINK_MODE": "copy",
               "PYTHONDONTWRITEBYTECODE": "1"}
        def run(argv, **kw):
            return subprocess.run(argv, env=env, cwd=source, timeout=400, check=True, **kw)

        with tempfile.TemporaryFile() as archive:
            run(["git", "-C", checkout, "archive", revision], stdout=archive)
            archive.seek(0)
            run(["tar", "-xf", "-"], stdin=archive)
        run(["uv", "sync", "--frozen", "--no-default-groups", "--no-dev", "--no-install-project",
             "--python", sys.executable])
        python = venv / "bin/python"
        run(["uv", "pip", "install", "--python", python, aw_root / "sdk/python", "aiohttp==3.14.5"])
        site = Path(run([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                        capture_output=True, text=True).stdout.strip())
        (site / "frozen-hermes.pth").write_text(str(source) + "\n")
        for parent in (source, venv):
            for path in parent.rglob("*"):
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode & ~0o022)
        run([python, Path(__file__).with_name("gateway_live.py").resolve(), "--aw", aw,
             "--hermes", source / "hermes", "--approvals", "--output", output])


if __name__ == "__main__":
    os.umask(0o077)
    main(*map(Path, sys.argv[1:]))
