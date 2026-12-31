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

"""Adapter for OpenClaw local runs with one profile per SWE-bench instance."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from swe_runner.agents import AgentAdapter, AgentTimeoutError, PreparedAgentRun, register_agent
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts
from swe_runner.agents.openclaw.client import OpenClawClient
from swe_runner.agents.openclaw.headroom_evidence import write_headroom_evidence
from swe_runner.agents.openclaw.headroom_proxy import (
    fetch_proxy_counters,
    proxy_compression_delta,
    resolve_proxy_url,
)
from swe_runner.agents.openclaw.identifiers import (
    build_openclaw_agent_id,
    build_openclaw_session_id,
    safe_session_component,
)
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager, validate_profile_instance_id
from swe_runner.agents.openclaw.prompts import build_openclaw_agents_text, build_openclaw_prompt
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    validate_staged_openclaw_profile,
)
from swe_runner.agents.openclaw.tokenless_evidence import write_tokenless_evidence
from swe_runner.common.models import AgentResult, Settings, SWEInstance
from swe_runner.common.path_validation import has_control_chars, resolve_io_path
from swe_runner.run.io.artifacts import RunArtifacts, merge_metadata
from swe_runner.run.prompting.prompt_resources import (
    load_optional_builtin_skill_text,
    validate_instance_id,
)
from swe_runner.run.workspace.docker import (
    prepare_workspace_from_image,
)
from swe_runner.run.workspace.docker_refs import default_workspace_root, get_docker_image_name
from swe_runner.run.workspace.git import get_git_revision

logger = logging.getLogger(__name__)
_DEFAULT_LOCAL_AGENT_ID = "swebench"
_DIAGNOSTIC_IO_LOCK = threading.Lock()
_MAX_DIAGNOSTIC_CANDIDATES = 1024
_MAX_EVIDENCE_PROBE_BYTES = 262_144


def _make_path_writable(target: Path, root_abs: str, repaired: set[str]) -> bool:
    """Restore owner permissions for a non-symlink entry inside *root_abs*."""
    target_abs = os.path.abspath(target)
    if target_abs in repaired:
        return False
    try:
        if os.path.commonpath([root_abs, target_abs]) != root_abs or target.is_symlink() or target.is_junction():
            return False
        mode = os.lstat(target).st_mode
        current = stat.S_IMODE(mode)
        new_mode = current | (stat.S_IRWXU if stat.S_ISDIR(mode) else (stat.S_IRUSR | stat.S_IWUSR))
        if new_mode == current:
            return False
        os.chmod(target, new_mode)
    except (OSError, ValueError):
        return False
    repaired.add(target_abs)
    return True


def clean_openclaw_workspace_root(workspace_root: Path) -> None:
    """Remove stale OpenClaw workspace state (directory, file, symlink, or junction)."""
    is_link = workspace_root.is_symlink() or workspace_root.is_junction()
    if is_link or (workspace_root.exists() and not workspace_root.is_dir()):
        with contextlib.suppress(OSError):
            try:
                workspace_root.unlink()
            except PermissionError:
                if not is_link:
                    os.chmod(workspace_root, stat.S_IRUSR | stat.S_IWUSR)
                    workspace_root.unlink()
        return
    if not workspace_root.exists():
        return

    root_abs, repaired_paths = os.path.abspath(workspace_root), set[str]()
    while workspace_root.exists():
        repaired = False

        def _onexc(func: Callable[..., Any], raw_path: str, exc: BaseException) -> None:
            nonlocal repaired
            if not isinstance(exc, PermissionError):
                return
            target = Path(os.fsdecode(raw_path))
            if _make_path_writable(target.parent, root_abs, repaired_paths) | _make_path_writable(
                target, root_abs, repaired_paths
            ):
                repaired = True
                if func in (os.unlink, os.remove, os.rmdir):
                    with contextlib.suppress(OSError):
                        func(raw_path)

        shutil.rmtree(workspace_root, onexc=_onexc)
        if not repaired:
            break


def _agent_id_from_model(model: str) -> str:
    cleaned = model.strip()
    if not cleaned or cleaned == "openclaw":
        return _DEFAULT_LOCAL_AGENT_ID
    candidate = cleaned.rsplit("/", 1)[-1].strip() if "/" in cleaned else cleaned
    return candidate or _DEFAULT_LOCAL_AGENT_ID


def _last_path_segment(raw: str, seps: tuple[str, ...]) -> str:
    last_sep = max((raw.rfind(sep) for sep in seps), default=-1)
    return raw[last_sep + 1 :] if last_sep >= 0 else raw


def _is_existing_dir(path_str: str) -> bool:
    try:
        return Path(path_str).is_dir()
    except OSError:
        return False


def _resolve_openclaw_cli_path(cli_path: str | Path) -> str:
    """Validate *cli_path* and expand a leading ``~`` without stripping ``./``."""
    if not isinstance(cli_path, (str, os.PathLike)):
        raise ValueError(f"cli_path must be a path string or Path, got {type(cli_path).__name__}")
    raw = os.fspath(cli_path)
    if not isinstance(raw, str) or not raw.strip() or has_control_chars(raw):
        raise ValueError(f"cli_path must be a non-empty path without control characters: {raw!r}")
    seps = tuple(sep for sep in (os.sep, os.altsep) if sep)
    last_seg = _last_path_segment(raw, seps)
    if raw == "~" or last_seg in {"", ".", ".."} or (os.name == "nt" and raw.endswith(":")):
        raise ValueError(f"cli_path must not be a directory path: {raw!r}")
    has_explicit_sep = any(sep in raw for sep in seps) or (os.name == "nt" and ":" in raw)
    if raw.startswith("~") or str(Path(raw)).startswith("~"):
        resolved = str(resolve_io_path(raw, label="cli_path"))
        has_explicit_sep = True
    else:
        resolved = raw
    if has_explicit_sep and _is_existing_dir(resolved):
        raise ValueError(f"cli_path must not be a directory path: {raw!r}")
    return resolved


def _safe_is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return False


def _extract_timeout_partial_output(message: str) -> str:
    marker = "; partial output: "
    _, found, tail = message.partition(marker)
    if not found or tail == "<none captured>":
        return ""
    return tail


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _classify_regular_candidate(candidate: Path, is_owner: Callable[[int], bool]) -> str:
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return "available"
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            return "too_long"
        raise
    if stat.S_ISLNK(st.st_mode) or _safe_is_link(candidate):
        return "available"
    if not stat.S_ISREG(st.st_mode):
        return "occupied"
    try:
        fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return "occupied"
    return "owned" if is_owner(fd) else "occupied"


def _is_error_log_owner(fd: int, header_bytes: bytes) -> bool:
    try:
        with os.fdopen(fd, "rb") as handle:
            return handle.readline(len(header_bytes) + 64).rstrip(b"\r\n") == header_bytes
    except OSError:
        return False


def _is_evidence_json_owner(fd: int, instance_id: str) -> bool:
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_MAX_EVIDENCE_PROBE_BYTES + 1)
        if len(raw) > _MAX_EVIDENCE_PROBE_BYTES:
            return False
        payload = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and payload.get("instance_id") == instance_id


def _existing_numbered_candidates(target_dir: Path, numbered_prefix: str, suffix: str) -> list[int]:
    numbers: list[int] = []
    try:
        with os.scandir(target_dir) as entries:
            for entry in entries:
                name = entry.name
                if not (name.startswith(numbered_prefix) and name.endswith(suffix)):
                    continue
                middle = name[len(numbered_prefix) : -len(suffix)]
                if middle.isascii() and middle.isdigit() and not middle.startswith("0"):
                    numbers.append(int(middle))
    except OSError:
        for counter in range(1, _MAX_DIAGNOSTIC_CANDIDATES + 1):
            try:
                os.lstat(target_dir / f"{numbered_prefix}{counter}{suffix}")
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    return numbers
                return numbers
            numbers.append(counter)
        return numbers
    numbers.sort()
    return numbers


def _resolve_diagnostic_target_path(
    target_dir: Path,
    instance_id: str,
    suffix: str,
    classify_fn: Callable[[Path], str],
) -> tuple[Path, int]:
    stem = safe_session_component(instance_id)
    digest = hashlib.sha256(instance_id.encode("utf-8", errors="backslashreplace")).hexdigest()
    short_stem = _truncate_utf8_bytes(stem, 160).rstrip("-._") or "instance"

    base_candidates: list[Path] = []
    seen_names: set[str] = set()
    for name in (
        f"{stem}{suffix}",
        f"{stem}-{digest[:8]}{suffix}",
        f"{short_stem}-{digest[:16]}{suffix}",
        f"{short_stem}-{digest[:32]}{suffix}",
        f"id-{digest[:32]}{suffix}",
    ):
        if name not in seen_names:
            seen_names.add(name)
            base_candidates.append(target_dir / name)

    first_available: tuple[Path, int] | None = None
    for idx, candidate in enumerate(base_candidates):
        state = classify_fn(candidate)
        if state == "owned":
            return candidate, idx
        if state == "available" and first_available is None:
            first_available = (candidate, idx)

    numbered_prefix = f"{short_stem}-{digest[:16]}-"
    for counter in _existing_numbered_candidates(target_dir, numbered_prefix, suffix):
        numbered = target_dir / f"{numbered_prefix}{counter}{suffix}"
        if classify_fn(numbered) == "owned":
            return numbered, -1

    if first_available is not None:
        return first_available

    for counter in range(1, _MAX_DIAGNOSTIC_CANDIDATES + 1):
        numbered = target_dir / f"{numbered_prefix}{counter}{suffix}"
        state = classify_fn(numbered)
        if state in {"owned", "available"}:
            return numbered, -1

    raise OSError(f"exhausted OpenClaw diagnostic fallback candidates for {instance_id!r}")


def _write_openclaw_error_log(output_dir: Path, instance_id: str, session_id: str, raw_output: str) -> Path | None:
    if _safe_is_link(output_dir):
        logger.warning("Refusing to write OpenClaw error log into symlinked output directory: %s", output_dir)
        return None
    error_dir = output_dir / "openclaw-errors"
    if _safe_is_link(error_dir):
        logger.warning("Refusing to write OpenClaw error log into symlinked directory: %s", error_dir)
        return None

    header_bytes = f"instance_id={instance_id}".encode("utf-8", errors="backslashreplace")
    tmp_path: Path | None = None
    error_path = error_dir / f"{safe_session_component(instance_id)}.log"
    try:
        with _DIAGNOSTIC_IO_LOCK:
            error_dir.mkdir(parents=True, exist_ok=True)
            if _safe_is_link(error_dir) or not error_dir.is_dir():
                raise OSError(f"error log directory is not a regular directory: {error_dir}")
            error_path, _ = _resolve_diagnostic_target_path(
                error_dir,
                instance_id,
                ".log",
                lambda cand: _classify_regular_candidate(
                    cand, lambda fd: _is_error_log_owner(fd, header_bytes)
                ),
            )
            payload = f"instance_id={instance_id}\nsession_id={session_id}\n\n{raw_output}"
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                errors="backslashreplace",
                newline="\n",
                dir=error_dir,
                prefix=".openclaw-err.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
            os.replace(tmp_path, error_path)
            tmp_path = None
    except OSError:
        logger.exception("OPENCLAW_ERROR_LOG_WRITE_FAILED instance=%s file=%s", instance_id, error_path)
        return None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
    return error_path


def _invoke_collision_safe_evidence_writer(
    *,
    output_dir: Path,
    subdir: str,
    path_key: str,
    instance_id: str,
    writer: Callable[[Path], dict[str, str]],
) -> dict[str, str]:
    with _DIAGNOSTIC_IO_LOCK:
        if _safe_is_link(output_dir):
            return writer(output_dir)
        evidence_dir = output_dir / subdir
        if _safe_is_link(evidence_dir):
            return writer(output_dir)
        evidence_dir_exists = False
        with contextlib.suppress(OSError):
            evidence_dir_exists = evidence_dir.exists()
        if not evidence_dir_exists:
            primary_name = f"{safe_session_component(instance_id)}.json"
            if len(primary_name.encode("utf-8")) <= 240:
                return writer(output_dir)

        try:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            if _safe_is_link(evidence_dir) or not evidence_dir.is_dir():
                return writer(output_dir)
            target_path, base_idx = _resolve_diagnostic_target_path(
                evidence_dir,
                instance_id,
                ".json",
                lambda cand: _classify_regular_candidate(
                    cand, lambda fd: _is_evidence_json_owner(fd, instance_id)
                ),
            )
            if base_idx == 0 and not _safe_is_link(target_path):
                return writer(output_dir)

            stage_root: Path | None = None
            try:
                stage_root = Path(tempfile.mkdtemp(prefix=".ev.", dir=evidence_dir))
                updates = dict(writer(stage_root))
                raw_written = updates.get(path_key, "")
                if raw_written:
                    staged_file = Path(raw_written)
                    if staged_file.is_file():
                        os.replace(staged_file, target_path)
                        updates[path_key] = str(target_path)
                return updates
            finally:
                if stage_root is not None:
                    shutil.rmtree(stage_root, ignore_errors=True)
        except OSError:
            with tempfile.TemporaryDirectory(prefix="openclaw-ev-") as fallback_tmp:
                updates = dict(writer(Path(fallback_tmp)))
            if path_key in updates:
                updates[path_key] = ""
            return updates


def _string_bool(value: bool) -> str:
    return "true" if value else "false"


def _resolve_openclaw_agents_text(settings: Settings) -> tuple[str, str | None]:
    if settings.agent.use_skill and settings.agent.per_case_prompt:
        raise RuntimeError("OpenClaw supports only one prompt guidance mode: --use-skill or --per-case-prompt")
    if settings.agent.use_skill:
        skill_text = load_optional_builtin_skill_text(skills_dir=settings.agent.skills_dir)
        if skill_text:
            return "skill", build_openclaw_agents_text(skill_text=skill_text)
        return "skill-unavailable", build_openclaw_agents_text()
    if settings.agent.per_case_prompt:
        return "per-case-prompt", build_openclaw_agents_text()
    return "common", build_openclaw_agents_text()


class OpenClawAdapter(AgentAdapter):
    """Run OpenClaw locally with one isolated profile per instance."""

    def __init__(
        self,
        *,
        model: str = "openclaw",
        base_config_path: Path | None = None,
        cli_path: str | Path = "openclaw",
        profile_link_root: Path | None = None,
    ) -> None:
        self._agent_id = _agent_id_from_model(model)
        self._base_config_path = base_config_path
        self._cli_path = _resolve_openclaw_cli_path(cli_path)
        self._profile_link_root = profile_link_root

    @property
    def name(self) -> str:
        return "openclaw"

    @property
    def agent_id(self) -> str:
        return self._agent_id

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        validate_profile_instance_id(instance.instance_id)
        validate_instance_id(instance.instance_id)
        image_name = get_docker_image_name(instance)
        workspace_root = default_workspace_root(instance.instance_id)
        openclaw_workspace_root = workspace_root / "openclaw-workspace"
        injection_mode, agents_text = _resolve_openclaw_agents_text(settings)
        prompt = build_openclaw_prompt(
            instance,
            use_per_case_prompt=settings.agent.per_case_prompt,
            prompts_dir=settings.agent.prompts_dir,
        )
        profile_manager = OpenClawCaseProfileManager(
            output_dir=settings.output.output_dir,
            base_config_path=settings.agent.base_config or self._base_config_path,
            profile_link_root=self._profile_link_root,
        )
        profile_manager.resolve_base_config_path()
        work_dir = prepare_workspace_from_image(
            image_name,
            instance_id=instance.instance_id,
            work_dir=workspace_root / "repo",
            pull_registry=settings.agent.docker_pull_registry,
            reset_workspace=lambda: clean_openclaw_workspace_root(workspace_root),
        )

        def remove_workspace() -> None:
            clean_openclaw_workspace_root(workspace_root)

        cleanup_callbacks: list[Callable[[], None]] = [remove_workspace]
        try:
            base_revision = get_git_revision(work_dir)

            profile = profile_manager.prepare(
                instance.instance_id,
                prepare_staged=lambda staged: validate_staged_openclaw_profile(
                    staged,
                    tokenless=settings.agent.tokenless,
                    headroom=settings.agent.headroom,
                    temperature=settings.agent.temperature,
                    seed=settings.agent.seed,
                ),
            )

            def remove_profile_link() -> None:
                profile_manager.cleanup_link(profile)

            cleanup_callbacks.append(remove_profile_link)
            runtime_agent_id = build_openclaw_agent_id(instance.instance_id)

            sandbox_manager = OpenClawSandboxManager(
                config_path=profile.config_path,
                profile=profile.name,
                cli_path=self._cli_path,
                tokenless=settings.agent.tokenless,
                headroom=settings.agent.headroom,
                temperature=settings.agent.temperature,
                seed=settings.agent.seed,
            )

            def remove_sandbox() -> None:
                sandbox_manager.remove_agent_containers(runtime_agent_id)

            cleanup_callbacks.append(remove_sandbox)
            sandbox_manager.configure(
                OpenClawSandboxSpec(
                    agent_id=runtime_agent_id,
                    image_name=image_name,
                    workspace_root=openclaw_workspace_root,
                    testbed_dir=work_dir,
                    agents_text=agents_text,
                )
            )
            session_id = build_openclaw_session_id(instance.instance_id)

            run_artifacts = RunArtifacts(
                agent_id=runtime_agent_id,
                docker_image_name=image_name,
                session_id=session_id,
            )
            openclaw_artifacts = OpenClawArtifacts(
                base_agent_id=self._agent_id,
                openclaw_profile=profile.name,
                openclaw_profile_dir=str(profile.directory),
                openclaw_config_path=str(profile.config_path),
                openclaw_workspace_root=str(openclaw_workspace_root),
                openclaw_injection_mode=injection_mode,
                openclaw_tokenless_requested=_string_bool(settings.agent.tokenless),
                openclaw_headroom_requested=_string_bool(settings.agent.headroom),
            )
            if agents_text is not None:
                openclaw_artifacts = openclaw_artifacts.with_updates(
                    openclaw_agents_path=str(openclaw_workspace_root / "AGENTS.md")
                )

            return PreparedAgentRun(
                instance=instance,
                settings=settings,
                work_dir=work_dir,
                prompt=prompt,
                timeout=settings.agent.timeout,
                max_turns=settings.agent.step_limit,
                base_revision=base_revision,
                metadata=merge_metadata(run_artifacts.to_metadata(), openclaw_artifacts.to_metadata()),
                cleanup_callbacks=cleanup_callbacks,
            )
        except BaseException:
            while cleanup_callbacks:
                callback = cleanup_callbacks.pop()
                try:
                    callback()
                except BaseException:
                    with contextlib.suppress(BaseException):
                        logger.exception("OPENCLAW_PREPARE_CLEANUP_FAILED instance=%s", instance.instance_id)
            raise

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        prompt = prepared.prompt
        instance_id = prepared.instance.instance_id
        timeout = prepared.timeout
        max_turns = prepared.max_turns
        prepared_run_artifacts = RunArtifacts.from_metadata(prepared.metadata)
        prepared_openclaw_artifacts = OpenClawArtifacts.from_metadata(prepared.metadata)
        effective_agent_id = prepared_run_artifacts.agent_id or self._agent_id
        profile_name = prepared_openclaw_artifacts.openclaw_profile
        if not profile_name or not profile_name.strip():
            raise RuntimeError("OpenClaw prepared run is missing openclaw_profile")
        profile_name = profile_name.strip()
        session_id = prepared_run_artifacts.session_id or build_openclaw_session_id(instance_id)
        thread_name = threading.current_thread().name

        logger.info(
            "OPENCLAW_REQUEST_START instance=%s session=%s profile=%s thread=%s agent_id=%s timeout=%ss step_limit_ignored=%s",
            instance_id,
            session_id,
            profile_name,
            thread_name,
            effective_agent_id,
            timeout,
            max_turns,
        )

        # Snapshot the Headroom proxy counters around the invocation: they are
        # the only place the arm's treatment is observable, and a delta taken
        # after the fact cannot tell this instance's traffic from the run's.
        headroom_proxy_url: str | None = None
        headroom_counters_before: dict[str, object] | None = None
        if prepared_openclaw_artifacts.openclaw_headroom_requested == "true":
            config_path = prepared_openclaw_artifacts.config_file_path
            if config_path is not None:
                try:
                    headroom_proxy_url = resolve_proxy_url(config_path)
                    if headroom_proxy_url is not None:
                        headroom_counters_before = fetch_proxy_counters(headroom_proxy_url)
                except Exception:
                    logger.exception("OPENCLAW_HEADROOM_BEFORE_PROBE_FAILED instance=%s", instance_id)
                    headroom_proxy_url = None
                    headroom_counters_before = None

        def _collect_diagnostics(
            *,
            raw_output: str,
            evidence_output: str,
            returncode_label: str,
            write_error_log: bool,
        ) -> tuple[dict[str, str], Path | None]:
            diag_metadata = RunArtifacts(
                agent_id=str(effective_agent_id),
                session_id=str(session_id),
            ).to_metadata()
            diag_metadata = merge_metadata(
                diag_metadata,
                OpenClawArtifacts(
                    openclaw_profile=str(profile_name),
                    openclaw_returncode=returncode_label,
                ).to_metadata(),
            )
            err_log: Path | None = None
            if write_error_log:
                err_log = _write_openclaw_error_log(
                    prepared.settings.output.output_dir,
                    instance_id,
                    str(session_id),
                    raw_output,
                )
                if err_log is not None:
                    diag_metadata["openclaw_error_log"] = str(err_log)
                logger.error(
                    "OPENCLAW_REQUEST_FAILED instance=%s session=%s profile=%s returncode=%s error_log=%s",
                    instance_id,
                    session_id,
                    profile_name,
                    returncode_label,
                    err_log,
                )

            if prepared_openclaw_artifacts.openclaw_tokenless_requested == "true":
                try:
                    merged_meta = {**prepared.metadata, **diag_metadata}
                    diag_metadata.update(
                        _invoke_collision_safe_evidence_writer(
                            output_dir=prepared.settings.output.output_dir,
                            subdir="openclaw-tokenless-evidence",
                            path_key="openclaw_tokenless_evidence_path",
                            instance_id=instance_id,
                            writer=lambda target_out: write_tokenless_evidence(
                                output_dir=target_out,
                                instance_id=instance_id,
                                metadata=merged_meta,
                                raw_output=evidence_output,
                            ),
                        )
                    )
                except Exception:
                    logger.exception("OPENCLAW_TOKENLESS_EVIDENCE_FAILED instance=%s", instance_id)
                    diag_metadata["openclaw_tokenless_evidence_error"] = "failed"

            if prepared_openclaw_artifacts.openclaw_headroom_requested == "true":
                try:
                    counters_after = (
                        fetch_proxy_counters(headroom_proxy_url) if headroom_proxy_url is not None else None
                    )
                    merged_meta = {**prepared.metadata, **diag_metadata}
                    delta = proxy_compression_delta(headroom_counters_before, counters_after)
                    diag_metadata.update(
                        _invoke_collision_safe_evidence_writer(
                            output_dir=prepared.settings.output.output_dir,
                            subdir="openclaw-headroom-evidence",
                            path_key="openclaw_headroom_evidence_path",
                            instance_id=instance_id,
                            writer=lambda target_out: write_headroom_evidence(
                                output_dir=target_out,
                                instance_id=instance_id,
                                metadata=merged_meta,
                                proxy_delta=delta,
                                workers=prepared.settings.agent.workers,
                            ),
                        )
                    )
                except Exception:
                    logger.exception("OPENCLAW_HEADROOM_EVIDENCE_FAILED instance=%s", instance_id)
                    diag_metadata["openclaw_headroom_evidence_error"] = "failed"

            return diag_metadata, err_log

        config_file_path = prepared_openclaw_artifacts.config_file_path
        profile_dir_path = prepared_openclaw_artifacts.profile_dir_path
        if config_file_path is not None and profile_dir_path is not None:
            client = OpenClawClient(
                profile=profile_name,
                agent_id=effective_agent_id,
                cli_path=self._cli_path,
                config_path=config_file_path,
                state_dir=profile_dir_path,
            )
        elif config_file_path is not None:
            client = OpenClawClient(
                profile=profile_name,
                agent_id=effective_agent_id,
                cli_path=self._cli_path,
                config_path=config_file_path,
            )
        elif profile_dir_path is not None:
            client = OpenClawClient(
                profile=profile_name,
                agent_id=effective_agent_id,
                cli_path=self._cli_path,
                state_dir=profile_dir_path,
            )
        else:
            client = OpenClawClient(
                profile=profile_name,
                agent_id=effective_agent_id,
                cli_path=self._cli_path,
            )
        try:
            outcome = client.run_prompt(
                prompt,
                session_id=session_id,
                timeout=timeout,
                max_steps=max_turns,
            )
        except AgentTimeoutError as exc:
            timeout_message = str(exc)
            timeout_metadata, _ = _collect_diagnostics(
                raw_output=timeout_message,
                evidence_output=_extract_timeout_partial_output(timeout_message),
                returncode_label="timeout",
                write_error_log=True,
            )
            prepared.metadata = merge_metadata(prepared.metadata, timeout_metadata)
            raise

        logger.info(
            "OPENCLAW_REQUEST_END instance=%s session=%s profile=%s thread=%s returncode=%s duration=%.2fs",
            instance_id,
            session_id,
            profile_name,
            thread_name,
            outcome.returncode,
            outcome.duration_seconds,
        )

        # A zero CLI exit can still carry an aborted or failed agent turn.
        failed = outcome.returncode != 0 or outcome.error is not None
        metadata, error_log = _collect_diagnostics(
            raw_output=outcome.raw_output,
            evidence_output=outcome.raw_output,
            returncode_label=str(outcome.returncode),
            write_error_log=failed,
        )
        error = outcome.error
        if error_log is not None:
            if outcome.returncode != 0:
                error = f"OpenClaw local exited with return code {outcome.returncode}"
            error = f"{error}; see {error_log}"

        return AgentResult(
            raw_output=outcome.raw_output,
            patch=None,
            success=not failed,
            duration_seconds=outcome.duration_seconds,
            error=error,
            metadata=metadata,
        )


register_agent("openclaw", OpenClawAdapter)
