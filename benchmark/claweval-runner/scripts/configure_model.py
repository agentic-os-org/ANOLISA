#!/usr/bin/env python3

# Copyright 2026 Alibaba Cloud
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

"""Configure model settings for claw-eval YAML config files.

Defaults are static values from config.yaml; only api_key is required
from user input. Interactive mode prompts for all values with defaults.

Usage:
    # Interactive (defaults from config.yaml static values)
    python3 scripts/configure_model.py

    # CLI mode
    python3 scripts/configure_model.py --api-key sk-xxx

    # Keep the key out of the command line
    MODEL_API_KEY=sk-xxx python3 scripts/configure_model.py --non-interactive
"""

import argparse
import errno
import math
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from config_paths import (  # noqa: E402
    expand_config_path as _expand_config_path,
    validate_dir_target as _validate_dir_target,
    validate_file_target as _validate_file_target,
)
from credential_validation import CredentialError, clean_credential  # noqa: E402

try:
    import yaml
except ImportError:
    print("Error: pyyaml required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG_DIR = REPO_DIR / "claw-eval"

# Static defaults from config.yaml
_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
_DEFAULT_MODEL_ID = "qwen3.6-plus"
_DEFAULT_JUDGE_MODEL_ID = "qwen3.6-plus"

CONFIG_FILES = [
    "config.yaml",
    "config_general.yaml",
    "config_multimodal.yaml",
    "config_user_agent.yaml",
]

# These configs always get a user_agent_model section.
_USER_AGENT_CONFIG_FILES = {"config.yaml", "config_user_agent.yaml"}


class ConfigFileError(ValueError):
    """Raised when a YAML config file cannot be read or is not a mapping."""


class _DuplicateKeyError(yaml.YAMLError):
    """A YAML mapping that lists the same key more than once."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects repeated keys, of which PyYAML keeps only the last."""

    def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
        # Check here, before merge keys are expanded: a key that overrides one
        # inherited through "<<" is not a duplicate.
        node = super().compose_mapping_node(anchor)
        first_lines: dict[object, int] = {}
        for key_node, _ in node.value:
            # PyYAML applies every "<<", and rejects keys that are not scalars.
            if key_node.tag == "tag:yaml.org,2002:merge" or not isinstance(
                key_node, yaml.ScalarNode
            ):
                continue
            if key_node.tag == "tag:yaml.org,2002:value":
                key = key_node.value  # a plain "=", which PyYAML reads as a string
            else:
                # Compare values, because "1" and "0x1" are the same key.
                key = self.construct_object(key_node)
            line, column = key_node.start_mark.line + 1, key_node.start_mark.column + 1
            if key in first_lines:
                # Leave the key out of the message: it may hold private data.
                raise _DuplicateKeyError(
                    f"duplicate key at line {line}, column {column} "
                    f"(first used at line {first_lines[key]})"
                )
            first_lines[key] = line
        return node


class _ConfigFloat(float):
    """Keep numeric key comparisons while carrying the original YAML digits."""

    literal: str


class _ConfigDumper(yaml.SafeDumper):
    """Limit the custom float representation to model config updates."""


def _load_float(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> float:
    value = loader.construct_yaml_float(node)
    if math.isnan(value):
        # PyYAML reuses one NaN object so repeated NaN keys compare by identity.
        return value
    number = _ConfigFloat(value)
    number.literal = node.value
    return number


def _dump_float(dumper: _ConfigDumper, number: _ConfigFloat) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:float", number.literal)


_UniqueKeyLoader.add_constructor("tag:yaml.org,2002:float", _load_float)
_ConfigDumper.add_representer(_ConfigFloat, _dump_float)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(errors="replace")


def _clean_optional_str(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_credential(field: str, value: str | None) -> str:
    try:
        return clean_credential(field, value)
    except CredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _expand_path(path: str | Path, *, label: str = "config path") -> Path:
    try:
        return _expand_config_path(path, label=label)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("cannot expand home directory"):
            msg = "C" + msg[1:]
        raise ConfigFileError(msg) from exc


def _validate_config_file(expanded: Path, *, raw: str | Path) -> None:
    try:
        _validate_file_target(expanded, raw=raw, label="Config path")
    except (ValueError, OSError) as exc:
        raise ConfigFileError(str(exc)) from exc


def _resolve_config_dir(config_dir: str | Path) -> Path:
    """Resolve a non-blank config directory before any file is read or written."""
    resolved = _expand_path(config_dir, label="--config-dir")
    try:
        _validate_dir_target(resolved, label="--config-dir")
    except (ValueError, OSError) as exc:
        raise ConfigFileError(str(exc)) from exc
    return resolved


def _read_yaml_text(path: Path) -> str:
    """Read a YAML file without exposing low-level I/O errors to callers."""
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigFileError(f"Failed to read YAML config {path}: {exc}") from exc


def _parse_yaml_text(text: str, path: Path):
    """Parse YAML and turn parser recursion failures into a clean config error."""
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)
    except RecursionError as exc:
        raise ConfigFileError(
            f"Failed to read YAML config {path}: YAML nesting is too deep"
        ) from exc
    except yaml.YAMLError as exc:
        raise ConfigFileError(f"Failed to read YAML config {path}: {exc}") from exc


def _validate_yaml_mapping(loaded, path: Path) -> dict:
    """Validate the top-level YAML value expected by the config updater."""
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigFileError(
            f"Expected YAML mapping at top level of {path}, got {type(loaded).__name__}"
        )
    return loaded


def load_yaml(path: Path | str) -> dict:
    expanded = _expand_path(path)
    _validate_config_file(expanded, raw=path)
    if not expanded.exists() and not expanded.is_symlink():
        return {}
    text = _read_yaml_text(expanded)
    return _validate_yaml_mapping(_parse_yaml_text(text, expanded), expanded)


def save_yaml(path: Path | str, data: dict) -> None:
    expanded = _expand_path(path)
    _validate_config_file(expanded, raw=path)
    target = expanded.resolve() if expanded.is_symlink() else expanded
    if target.is_dir():
        raise ConfigFileError(f"Config path is a directory: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            yaml.dump(
                data,
                f,
                Dumper=_ConfigDumper,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )
            f.flush()
            os.fsync(f.fileno())
        with suppress(OSError):
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def prompt_input(label: str, default: str = "", hide_default: bool = False) -> str:
    """Prompt user for input with optional default."""
    display_default = "***" if hide_default and default else default
    if display_default:
        val = input(f"  {label} [{display_default}]: ").strip()
    else:
        val = input(f"  {label}: ").strip()
    return val if val else default


def _updated_config_data(expanded_path: Path, model: dict, judge: dict,
                         user_agent_model: dict | None = None,
                         names: Iterable[str] = ()) -> dict:
    """Return updated YAML data without writing it to disk.

    ``names`` lists every config name that shares this file; by default only
    the name of ``expanded_path`` decides whether to add ``user_agent_model``.
    """
    config_names = set(names) or {expanded_path.name}
    data = load_yaml(expanded_path)

    # YAML aliases can share mappings across roles; each update needs its own copy.
    model_config = data.get("model")
    model_config = dict(model_config) if isinstance(model_config, dict) else {}
    model_config.update(
        {
            "api_key": model["api_key"],
            "base_url": model["base_url"],
            "model_id": model["model_id"],
        }
    )
    if model_config.get("input_modalities") is None:
        model_config["input_modalities"] = ["text", "image"]
    data["model"] = model_config

    judge_config = data.get("judge")
    judge_config = dict(judge_config) if isinstance(judge_config, dict) else {}
    judge_config.update(
        {
            "api_key": judge["api_key"],
            "base_url": judge["base_url"],
            "model_id": judge["model_id"],
        }
    )
    if judge_config.get("enabled") is None:
        judge_config["enabled"] = True
    data["judge"] = judge_config

    if user_agent_model:
        if "user_agent_model" in data or config_names & _USER_AGENT_CONFIG_FILES:
            user_agent_config = data.get("user_agent_model")
            user_agent_config = (
                dict(user_agent_config) if isinstance(user_agent_config, dict) else {}
            )
            user_agent_config.update(
                {
                    "api_key": user_agent_model["api_key"],
                    "base_url": user_agent_model["base_url"],
                    "model_id": user_agent_model["model_id"],
                }
            )
            data["user_agent_model"] = user_agent_config

    return data


def update_config_file(path: Path | str, model: dict, judge: dict,
                       user_agent_model: dict = None):
    """Update a single YAML config file with new model settings."""
    expanded_path = _expand_path(path)
    data = _updated_config_data(expanded_path, model, judge, user_agent_model)
    save_yaml(expanded_path, data)


def _stage_original(target: Path) -> tuple[Path, int] | None:
    """Keep a restorable file beside the destination before the first save."""
    try:
        original = target.open("rb")
    except FileNotFoundError:
        return None

    with original:
        mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".restore", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as staged:
                shutil.copyfileobj(original, staged)
                staged.flush()
                os.fsync(staged.fileno())
            return Path(name), mode
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(name)
            raise


def _restore_target(target: Path, snapshot: tuple[Path, int] | None) -> None:
    """Roll back without allocating a new file. Keep a blocked recovery copy private."""
    if snapshot is None:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            print(f"Could not remove new config {target}: {exc}", file=sys.stderr)
        return

    backup, mode = snapshot
    try:
        os.replace(backup, target)
    except OSError as exc:
        print(f"Could not restore {target}: {exc}. Original saved at {backup}", file=sys.stderr)
        return
    try:
        os.chmod(target, mode)
    except OSError as exc:
        print(f"Restored {target} but could not restore permissions: {exc}", file=sys.stderr)


def update_config_files(paths: list[Path | str], model: dict, judge: dict,
                        user_agent_model: dict | None = None) -> None:
    """Validate every config file before writing, and roll back on a later failure.

    Paths that resolve to the same file are updated together and written once.
    """
    shared: dict[str, list[Path]] = {}
    for path in paths:
        expanded_path = _expand_path(path)
        _validate_config_file(expanded_path, raw=path)
        # realpath() also accepts a symlink loop, which load_yaml() then reports.
        shared.setdefault(os.path.realpath(expanded_path), []).append(expanded_path)

    prepared: list[tuple[Path, dict, Path]] = []
    for aliases in shared.values():
        expanded_path = aliases[0]
        data = _updated_config_data(
            expanded_path, model, judge, user_agent_model,
            names=[alias.name for alias in aliases],
        )
        target = expanded_path.resolve() if expanded_path.is_symlink() else expanded_path
        prepared.append((expanded_path, data, target))

    # Only files followed by another save can need rollback. Reserve their
    # original bytes up front, while there is still space to do so.
    backups: dict[Path, tuple[Path, int] | None] = {}
    written: list[Path] = []
    try:
        for _, _, target in prepared[:-1]:
            backups[target] = _stage_original(target)
        for expanded_path, data, target in prepared:
            save_yaml(expanded_path, data)
            if target in backups:
                written.append(target)
    except BaseException:
        for target in reversed(written):
            # Do not delete the recovery copy if even the rename is blocked.
            _restore_target(target, backups.pop(target))
        raise
    finally:
        for snapshot in backups.values():
            if snapshot is not None:
                backup, _ = snapshot
                try:
                    backup.unlink(missing_ok=True)
                except OSError as exc:
                    print(f"Could not remove rollback copy {backup}: {exc}", file=sys.stderr)


def run_interactive(config_dir: Path | str, api_key: str = None):
    """Run interactive configuration."""
    try:
        config_dir = _resolve_config_dir(config_dir)
    except ConfigFileError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    print("=" * 60)
    print(" claw-eval Model Configuration")
    print("=" * 60)
    print("\nDefaults from config.yaml:")
    print(f"  Model:    {_DEFAULT_MODEL_ID}")
    print(f"  Judge:    {_DEFAULT_JUDGE_MODEL_ID}")
    print(f"  Base URL: {_redact_url(_DEFAULT_BASE_URL)}")

    try:
        # API key is required
        api_key = _clean_optional_str(api_key)
        if not api_key:
            print("\nAPI Key is required:")
            api_key = prompt_input("API Key", hide_default=False)
            if not api_key:
                print("Error: API key is required", file=sys.stderr)
                sys.exit(1)

        # Ask if all roles use same API key
        print("\nUse same API key for all roles? [Y/n]: ", end="")
        same_key = input().strip().lower()
        use_same_key = same_key in ("", "y", "yes")

        judge_api_key = (
            api_key
            if use_same_key
            else prompt_input("Judge API Key", default=api_key, hide_default=True)
        )
        ua_api_key = (
            api_key
            if use_same_key
            else prompt_input("User Agent API Key", default=api_key, hide_default=True)
        )

        model_default = _clean_credential("MODEL_ID", os.environ.get("MODEL_ID")) or _DEFAULT_MODEL_ID
        base_url_default = (
            _clean_credential("MODEL_BASE_URL", os.environ.get("MODEL_BASE_URL"))
            or _DEFAULT_BASE_URL
        )
        judge_default = (
            _clean_credential("JUDGE_MODEL_ID", os.environ.get("JUDGE_MODEL_ID"))
            or _DEFAULT_JUDGE_MODEL_ID
        )

        # Model config with defaults
        print("\n-- Model (agent under test) --")
        model_id = prompt_input("Model ID", model_default)
        base_url = _prompt_base_url(base_url_default)
        model = {"api_key": api_key, "base_url": base_url, "model_id": model_id}

        # Judge config with defaults
        print("\n-- Judge --")
        judge_model_id = prompt_input("Model ID", judge_default)
        judge_base_url = _prompt_base_url(base_url_default)
        judge = {"api_key": judge_api_key, "base_url": judge_base_url, "model_id": judge_model_id}

        # User agent config with defaults
        print("\n-- User Agent --")
        ua_model_id = prompt_input("Model ID", model_default)
        ua_base_url = _prompt_base_url(base_url_default)
        ua_model = {"api_key": ua_api_key, "base_url": ua_base_url, "model_id": ua_model_id}
        model["api_key"] = _clean_credential("API Key", api_key)
        model["base_url"] = _clean_credential("Model Base URL", base_url)
        model["model_id"] = _clean_credential("Model ID", model_id)
        judge["api_key"] = _clean_credential("Judge API Key", judge_api_key)
        judge["base_url"] = _clean_credential("Judge Base URL", judge_base_url)
        judge["model_id"] = _clean_credential("Judge Model ID", judge_model_id)
        ua_model["api_key"] = _clean_credential("User Agent API Key", ua_api_key)
        ua_model["base_url"] = _clean_credential("User Agent Base URL", ua_base_url)
        ua_model["model_id"] = _clean_credential("User Agent Model ID", ua_model_id)
    except (EOFError, KeyboardInterrupt):
        print("\nError: interactive input aborted", file=sys.stderr)
        sys.exit(1)

    # Apply to all config files
    print(f"\nUpdating config files in {config_dir}...")
    selected: list[Path] = []
    skipped: list[str] = []
    for fname in CONFIG_FILES:
        fpath = config_dir / fname
        if fpath.exists() or fpath.is_symlink() or fname == "config.yaml":
            selected.append(fpath)
        else:
            skipped.append(fname)
    try:
        update_config_files(selected, model, judge, ua_model)
    except (ConfigFileError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    for fpath in selected:
        print(f"  Updated: {fpath.name}")
    for fname in skipped:
        print(f"  Skipped (not found): {fname}")

    print("\nConfiguration complete.")
    print_summary(model, judge, ua_model)


def run_cli(args):
    """Run CLI-based configuration."""
    try:
        config_dir = _resolve_config_dir(args.config_dir)
    except ConfigFileError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.api_key is None and args.non_interactive:
        api_key = _clean_credential("MODEL_API_KEY", os.environ.get("MODEL_API_KEY"))
        missing = "MODEL_API_KEY is required with --non-interactive"
    else:
        api_key = _clean_credential("--api-key", args.api_key)
        missing = "--api-key is required in CLI mode"
    if not api_key:
        print(f"Error: {missing}", file=sys.stderr)
        sys.exit(1)

    base_url = (
        _clean_credential("--base-url", args.base_url)
        or _clean_credential("MODEL_BASE_URL", os.environ.get("MODEL_BASE_URL"))
        or _DEFAULT_BASE_URL
    )
    model_id = (
        _clean_credential("--model-id", args.model_id)
        or _clean_credential("MODEL_ID", os.environ.get("MODEL_ID"))
        or _DEFAULT_MODEL_ID
    )
    judge_model_id = (
        _clean_credential("--judge-model-id", args.judge_model_id)
        or _clean_credential("JUDGE_MODEL_ID", os.environ.get("JUDGE_MODEL_ID"))
        or _DEFAULT_JUDGE_MODEL_ID
    )

    model = {
        "api_key": api_key,
        "base_url": base_url,
        "model_id": model_id,
    }

    judge = {
        "api_key": api_key,
        "base_url": base_url,
        "model_id": judge_model_id,
        "enabled": True,
    }

    ua_model = {
        "api_key": api_key,
        "base_url": base_url,
        "model_id": model_id,
    }

    # Apply
    selected = [
        config_dir / fname
        for fname in CONFIG_FILES
        if (config_dir / fname).exists() or (config_dir / fname).is_symlink() or fname == "config.yaml"
    ]
    if not selected:
        print(f"No config files found in {config_dir}", file=sys.stderr)
        sys.exit(1)
    try:
        update_config_files(selected, model, judge, ua_model)
    except (ConfigFileError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    for fpath in selected:
        print(f"Updated: {fpath}")

    print_summary(model, judge, ua_model)


_CREDENTIAL_NAME = re.compile(
    r"(?:^|[^a-z0-9])(?:keys?|apikey|(?:aws)?accesskey(?:id)?|tokens?|"
    r"(?:access|refresh|id|api|auth|bearer)token|secrets?|(?:api|client)secret|"
    r"passwords?|passwd|pwd|auth|oauth|authorization|sig|signatures?|"
    r"credentials?)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)


def _redact_params(text: str) -> str:
    """Decode names for matching only. Keep original spelling, order and separators."""
    fields = re.split(r"([&;])", text)
    for index in range(0, len(fields), 2):
        name, sep, value = fields[index].partition("=")
        if sep and value and _CREDENTIAL_NAME.search(unquote_plus(name)):
            fields[index] = name + "=***"
    return "".join(fields)


def _prompt_base_url(default: str) -> str:
    """Keep the unmasked default out of the prompt and the mask out of YAML."""
    return prompt_input(f"Base URL [{_redact_url(default)}]") or default


def _redact_url(url: object) -> str:
    """Mask credentials in the displayed URL, including fragment parameters."""
    if not isinstance(url, str):
        return "<invalid-url>"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query = _redact_params(parts.query)
    fragment = _redact_params(parts.fragment)
    if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def print_summary(model: dict, judge: dict, user_agent_model: dict):
    """Print a summary of the configured models."""
    print("\n" + "-" * 60)
    print(f"  Model (agent):      {model['model_id']} @ {_redact_url(model['base_url'])}")
    print(f"  Judge (grader):     {judge['model_id']} @ {_redact_url(judge['base_url'])}")
    print(
        f"  User Agent:         {user_agent_model['model_id']} "
        f"@ {_redact_url(user_agent_model['base_url'])}"
    )
    print("-" * 60)


def main():
    parser = argparse.ArgumentParser(
        description="Configure model settings for claw-eval",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Interactive (static defaults, prompts for all values)
  %(prog)s

  # CLI with API key only (uses static defaults for rest)
  %(prog)s --api-key sk-xxx

  # Override model and base URL
  %(prog)s --api-key sk-xxx --model-id qwen-max --base-url https://api.example.com/v1
        """,
    )
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR),
                        help=f"Path to claw-eval directory (default: {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--api-key", help="API key (required unless --non-interactive is used)")
    parser.add_argument("--non-interactive", action="store_true",
                        help="Do not prompt; read the key from MODEL_API_KEY if --api-key is not given")
    parser.add_argument("--base-url", help=f"Base URL (default: {_DEFAULT_BASE_URL})")
    parser.add_argument("--model-id", help=f"Model ID (default: {_DEFAULT_MODEL_ID})")
    parser.add_argument("--judge-model-id", help=f"Judge model ID (default: {_DEFAULT_JUDGE_MODEL_ID})")

    _configure_stdio()
    args = parser.parse_args()

    has_cli_args = any(
        val is not None
        for val in (args.api_key, args.base_url, args.model_id, args.judge_model_id)
    )

    if has_cli_args or args.non_interactive:
        run_cli(args)
    else:
        run_interactive(args.config_dir, api_key=args.api_key)


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    try:
        sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass
    # Python flushes stdout and stderr at shutdown; point both at devnull so
    # a closed pipe cannot raise again and change the exit status.
    for stream in (sys.stdout, sys.stderr):
        try:
            with open(os.devnull, "wb") as devnull:
                os.dup2(devnull.fileno(), stream.fileno())
        except (AttributeError, OSError, ValueError):
            pass
    return 1


def _run_cli() -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    pending = None
    try:
        main()
    except OSError as error:
        if error.errno == errno.EPIPE or (os.name == "nt" and error.errno == errno.EINVAL and error.filename is None):
            return _report_stdout_failure("model configuration summary", error)
        raise
    except SystemExit as error:
        pending = error
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except (OSError, ValueError) as error:
            return _report_stdout_failure("model configuration summary", error)
    if pending is not None:
        raise pending
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
