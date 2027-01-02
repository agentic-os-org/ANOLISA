"""Render service assets for the selected installation paths."""

import argparse
from contextlib import suppress
import os
import shlex
import sys
import tempfile
from pathlib import Path


def _reject_control_chars(value: str, flag: str, parser: argparse.ArgumentParser) -> None:
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        parser.error(f"{flag} must not contain newline or NUL characters")


def _write_text_atomic(destination: Path, text: str, mode: int) -> None:
    """Publish rendered asset atomically with explicit UTF-8 and target permissions."""
    if destination.is_symlink():
        raise ValueError(f"refusing to write through symlink: {destination}")
    if destination.exists() and destination.is_dir():
        raise ValueError(f"destination path is a directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, destination)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindir", required=True, help="Binary directory used by service units")
    worker = parser.add_mutually_exclusive_group()
    worker.add_argument("--binary", default="agentsight", help="Supervisor worker command")
    worker.add_argument(
        "--sibling-binary",
        action="store_true",
        help="Resolve the raw supervisor's worker beside the installed launcher",
    )
    parser.add_argument("--launcher", required=True, type=Path)
    parser.add_argument("--unitdir", required=True, type=Path)
    parser.add_argument(
        "--config", help="Explicit worker configuration file for source installation"
    )
    arguments = parser.parse_args()
    _reject_control_chars(arguments.bindir, "--bindir", parser)
    if arguments.binary is not None:
        _reject_control_chars(arguments.binary, "--binary", parser)
        if not arguments.sibling_binary and not arguments.binary.strip():
            parser.error("--binary must not be empty")
    if arguments.config is not None:
        _reject_control_chars(arguments.config, "--config", parser)
    bindir = arguments.bindir.rstrip("/")
    if not arguments.bindir.startswith("/") and bindir != "{bindir}":
        parser.error("--bindir must be an absolute directory or the literal {bindir}")
    if arguments.config is not None and not Path(arguments.config).is_absolute():
        parser.error("--config must be an absolute file path")
    command = (
        '"$(dirname -- "$0")/agentsight"'
        if arguments.sibling_binary
        else shlex.quote(arguments.binary or "agentsight")
    )
    replacements = {
        "@BINDIR@": bindir,
        "@AGENTSIGHT_COMMAND@": command,
        "@CONFIG_ARGUMENT@": (
            " --config " + shlex.quote(arguments.config) if arguments.config is not None else ""
        ),
    }
    templates = Path(__file__).resolve().parent
    outputs = (
        ("agentsight-start.sh.in", arguments.launcher, 0o755),
        ("agentsight.service.in", arguments.unitdir / "agentsight.service", 0o644),
        (
            "agentsight-enforcer.service.in",
            arguments.unitdir / "agentsight-enforcer.service",
            0o644,
        ),
    )
    rendered = []
    for name, destination, mode in outputs:
        text = (templates / name).read_text(encoding="utf-8")
        for placeholder, value in replacements.items():
            text = text.replace(placeholder, value)
        rendered.append((destination, mode, text))
    try:
        for destination, mode, text in rendered:
            _write_text_atomic(destination, text, mode)
    except (OSError, ValueError) as error:
        sys.exit(f"ERROR: cannot render systemd assets: {error}")


if __name__ == "__main__":
    main()
