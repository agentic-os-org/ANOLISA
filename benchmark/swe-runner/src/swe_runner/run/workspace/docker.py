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

"""Docker container lifecycle manager."""

from __future__ import annotations

import contextlib
import logging
import math
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from swe_runner.common.commands import run_command
from swe_runner.common.models import validate_docker_pull_registry
from swe_runner.common.path_validation import has_control_chars, resolve_replaceable_directory_path
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    default_work_dir,
    normalize_image_name,
    safe_docker_name,
)
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules

logger = logging.getLogger(__name__)

DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS = 1200
DEFAULT_DOCKER_START_TIMEOUT_SECONDS = 120
DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS = 300

__all__ = [
    "DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS",
    "DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS",
    "DEFAULT_DOCKER_START_TIMEOUT_SECONDS",
    "DockerManager",
    "prepare_workspace_from_image",
    "pull_docker_image",
]


def _safe_docker_name(name: str) -> str:
    """Sanitize *name* so it is a valid Docker container name.

    Docker container names must match ``[a-zA-Z0-9][a-zA-Z0-9_.-]*``.
    """
    return safe_docker_name(name)


def _default_work_dir(instance_id: str) -> Path:
    return default_work_dir(instance_id)


def _remove_path(path: Path) -> bool:
    """Best-effort removal of a directory, file, symlink, or junction; return whether removed."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return False

    try:
        is_link = stat.S_ISLNK(st.st_mode) or path.is_junction()
        if is_link or not stat.S_ISDIR(st.st_mode):
            with contextlib.suppress(OSError):
                path.unlink()
        else:
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        return False

    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _force_remove_container(
    container_name: str,
    *,
    instance_id: str,
    log_event: str = "DOCKER_CLEANUP_FAILED",
    success_event: str | None = None,
) -> BaseException | None:
    """Best-effort ``docker rm -f`` that never masks a caller's exception.

    ``Exception`` failures are logged and swallowed (returning ``None``).
    Non-``Exception`` ``BaseException`` interrupts are logged best-effort and
    returned so callers can finish local cleanup without losing the interrupt
    or replacing a primary failure.
    """
    try:
        result = run_command(["docker", "rm", "-f", container_name], timeout=30)
    except Exception as exc:
        with contextlib.suppress(BaseException):
            if log_event == "DOCKER_REMOVE_STALE_SKIP":
                logger.debug(
                    "%s instance=%s container=%s error=%s",
                    log_event,
                    instance_id,
                    container_name,
                    exc,
                )
            else:
                logger.warning(
                    "%s instance=%s container=%s error=%s",
                    log_event,
                    instance_id,
                    container_name,
                    exc,
                )
        return None
    except BaseException as exc:
        with contextlib.suppress(BaseException):
            logger.warning(
                "%s instance=%s container=%s error=%s",
                log_event,
                instance_id,
                container_name,
                exc,
            )
        return exc

    if success_event is not None and not (
        isinstance(getattr(result, "returncode", None), int) and result.returncode != 0
    ):
        with contextlib.suppress(BaseException):
            logger.info("%s instance=%s container=%s", success_event, instance_id, container_name)
    return None


def _validated_image_name(image_name: str) -> str:
    if not image_name.strip():
        raise ValueError("Docker image name must not be empty")
    if has_control_chars(image_name):
        raise ValueError("Docker image name must not contain control characters")
    return normalize_image_name(image_name)


def _validate_positive_timeout(value: int | float, name: str) -> int | float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"Docker {name} must be a positive finite number, got {value!r}")
    return value


def pull_docker_image(
    image_name: str,
    *,
    pull_registry: str | None = None,
    pull_timeout: int | float = DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
) -> None:
    """Use the requested image, allowing an identified local cache when the pull fails."""
    canonical_image = _validated_image_name(image_name)
    normalized_registry = validate_docker_pull_registry(pull_registry)
    validated_pull_timeout = _validate_positive_timeout(pull_timeout, "pull_timeout")
    pull_image_name = build_pull_image_name(canonical_image, normalized_registry)
    pull_error: str | None = None
    try:
        pull = run_command(["docker", "pull", pull_image_name], timeout=validated_pull_timeout)
    except subprocess.TimeoutExpired:
        pull_error = f"timed out after {validated_pull_timeout}s"
    else:
        if pull.returncode:
            pull_error = pull.stderr.strip() or f"exit code {pull.returncode}"

    source = pull_image_name
    if pull_error is not None:
        # Offline runs can use either a prepared local tag or the mirror's
        # cached image. Prefer the canonical tag that the container will run.
        for ref in dict.fromkeys((canonical_image, pull_image_name)):
            try:
                cached = run_command(["docker", "image", "inspect", "--format", "{{.Id}}", ref], timeout=30)
            except subprocess.TimeoutExpired:
                continue
            image_id = cached.stdout.strip()
            if cached.returncode == 0 and image_id:
                logger.warning(
                    "Pull of %s failed (%s); found cached %s (%s)",
                    pull_image_name,
                    pull_error,
                    ref,
                    image_id,
                )
                if ref == canonical_image:
                    return
                source = image_id
                break
        else:
            raise RuntimeError(f"Cannot pull {pull_image_name} and no usable local image was found: {pull_error}")

    if source != canonical_image:
        try:
            tag = run_command(["docker", "tag", source, canonical_image], timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Cannot tag {source} as {canonical_image}: timed out after 30s") from exc
        if tag.returncode:
            tag_error = tag.stderr.strip() or f"exit code {tag.returncode}"
            raise RuntimeError(f"Cannot tag {source} as {canonical_image}: {tag_error}")


def prepare_workspace_from_image(
    image_name: str,
    *,
    instance_id: str,
    work_dir: Path | str | None = None,
    pull_timeout: int | float = DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
    pull_registry: str | None = None,
    reset_workspace: Callable[[], None] | None = None,
    create_timeout: int | float = DEFAULT_DOCKER_START_TIMEOUT_SECONDS,
    copy_timeout: int | float = DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS,
) -> Path:
    """Copy `/testbed` from a SWE-bench image into a host work directory."""
    target_dir = (
        resolve_replaceable_directory_path(work_dir, label="work_dir")
        if work_dir is not None
        else _default_work_dir(instance_id)
    )
    container_name = f"swe-prep-{_safe_docker_name(instance_id)}"

    canonical_image = _validated_image_name(image_name)
    validated_pull_timeout = _validate_positive_timeout(pull_timeout, "pull_timeout")
    validated_create_timeout = _validate_positive_timeout(create_timeout, "create_timeout")
    validated_copy_timeout = _validate_positive_timeout(copy_timeout, "copy_timeout")
    pull_docker_image(
        canonical_image,
        pull_registry=pull_registry,
        pull_timeout=validated_pull_timeout,
    )
    # Adapters may also own state outside the checkout. Keep it until
    # the requested image or a usable offline fallback is available.
    if reset_workspace is not None:
        reset_workspace()
    _remove_path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        stale_interrupt = _force_remove_container(
            container_name,
            instance_id=instance_id,
            log_event="DOCKER_REMOVE_STALE_SKIP",
        )
        if stale_interrupt is not None:
            raise stale_interrupt

        cleanup_interrupt: BaseException | None = None
        try:
            run_command(
                ["docker", "create", "--name", container_name, canonical_image, "sleep", "1"],
                timeout=validated_create_timeout,
                check=True,
            )
            run_command(
                ["docker", "cp", f"{container_name}:/testbed/.", str(target_dir)],
                timeout=validated_copy_timeout,
                check=True,
            )
        finally:
            cleanup_interrupt = _force_remove_container(
                container_name,
                instance_id=instance_id,
            )
        if cleanup_interrupt is not None:
            raise cleanup_interrupt
        install_repo_exclude_rules(target_dir, instance_id=instance_id)
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_path(target_dir)
        raise
    return target_dir


class DockerManager:
    """Manages a Docker container for running SWE-bench tasks.

    Handles pulling images, starting/stopping containers, copying /testbed
    content to the host, and executing commands inside the container.
    """

    def __init__(
        self,
        image_name: str,
        *,
        instance_id: str = "unknown",
        work_dir: Path | str | None = None,
        container_timeout: str = "2h",
        pull_timeout: int | float = DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
        pull_registry: str | None = None,
        start_timeout: int | float = DEFAULT_DOCKER_START_TIMEOUT_SECONDS,
        copy_timeout: int | float = DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS,
    ) -> None:
        self.image_name = _validated_image_name(image_name)
        self.instance_id = instance_id
        self.work_dir = (
            resolve_replaceable_directory_path(work_dir, label="work_dir")
            if work_dir is not None
            else _default_work_dir(instance_id)
        )
        self.container_timeout = container_timeout
        self.pull_timeout = _validate_positive_timeout(pull_timeout, "pull_timeout")
        self.start_timeout = _validate_positive_timeout(start_timeout, "start_timeout")
        self.copy_timeout = _validate_positive_timeout(copy_timeout, "copy_timeout")
        self.pull_registry = pull_registry
        self._container_id: str | None = None
        self._container_name = f"swe-{_safe_docker_name(instance_id)}"

    @property
    def container_id(self) -> str | None:
        """Return the running container ID, or None if not started."""
        return self._container_id

    @property
    def container_name(self) -> str:
        """Return the container name."""
        return self._container_name

    def _remove_stale_container(self) -> None:
        """Remove any existing container with our name so reruns don't conflict."""
        interrupt = _force_remove_container(
            self.container_name,
            instance_id=self.instance_id,
            log_event="DOCKER_REMOVE_STALE_SKIP",
        )
        if interrupt is not None:
            raise interrupt

    def start(self) -> Path:
        """Pull image, start container, copy /testbed to work_dir, return work_dir."""
        self.work_dir = resolve_replaceable_directory_path(self.work_dir, label="work_dir")
        canonical_image = _validated_image_name(self.image_name)
        pull_timeout = _validate_positive_timeout(self.pull_timeout, "pull_timeout")
        start_timeout = _validate_positive_timeout(self.start_timeout, "start_timeout")
        copy_timeout = _validate_positive_timeout(self.copy_timeout, "copy_timeout")
        logger.info(
            "DOCKER_START instance=%s image=%s pull_registry=%s container=%s work_dir=%s "
            "pull_timeout=%ss start_timeout=%ss copy_timeout=%ss container_timeout=%s",
            self.instance_id,
            canonical_image,
            self.pull_registry,
            self.container_name,
            self.work_dir,
            pull_timeout,
            start_timeout,
            copy_timeout,
            self.container_timeout,
        )
        pull_docker_image(
            canonical_image,
            pull_registry=self.pull_registry,
            pull_timeout=pull_timeout,
        )
        logger.info("DOCKER_IMAGE_READY instance=%s image=%s", self.instance_id, canonical_image)

        # Remove any stale container first so its bind mount is released before
        # clearing work_dir and so reruns don't clash with a leftover container.
        self._remove_stale_container()

        _remove_path(self.work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)

        try:
            result = run_command(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    self.container_name,
                    "-v",
                    f"{self.work_dir}:{self.work_dir}",
                    "-w",
                    str(self.work_dir),
                    "--rm",
                    canonical_image,
                    "sleep",
                    self.container_timeout,
                ],
                timeout=start_timeout,
                check=True,
            )

            container_id = result.stdout.strip()
            if not container_id:
                raise RuntimeError(f"docker run returned empty container id for {self.container_name}")
            self._container_id = container_id
            logger.info(
                "DOCKER_RUN_DONE instance=%s container=%s container_id=%s",
                self.instance_id,
                self.container_name,
                self._container_id,
            )

            run_command(
                ["docker", "cp", f"{self._container_id}:/testbed/.", str(self.work_dir)],
                timeout=copy_timeout,
                check=True,
            )
            logger.info(
                "DOCKER_COPY_DONE instance=%s container=%s work_dir=%s",
                self.instance_id,
                self.container_name,
                self.work_dir,
            )

            install_repo_exclude_rules(self.work_dir, instance_id=self.instance_id)
        except BaseException:
            # The cleanup callback that removes the container is only
            # registered after start() returns (CoshAdapter.prepare), so
            # remove both the container and any partial work_dir here —
            # including when `docker run` itself fails or is interrupted
            # after the daemon already created the container. Cleanup errors
            # must never replace the primary failure.
            _force_remove_container(
                self.container_name,
                instance_id=self.instance_id,
            )
            self._container_id = None
            with contextlib.suppress(OSError):
                _remove_path(self.work_dir)
            raise

        return self.work_dir

    def execute(self, command: str, timeout: int = 60) -> dict[str, Any]:
        """Execute command inside container in the mounted work_dir.

        Returns a dict with keys: output, returncode, exception_info.
        """
        if self._container_id is None:
            raise RuntimeError("Container not started")

        logger.info(
            "DOCKER_EXEC_START instance=%s container=%s container_id=%s timeout=%ss command=%s",
            self.instance_id,
            self.container_name,
            self._container_id,
            timeout,
            command,
        )
        try:
            result = run_command(
                [
                    "docker",
                    "exec",
                    "-w",
                    str(self.work_dir),
                    self._container_id,
                    "bash",
                    "-c",
                    command,
                ],
                timeout=timeout,
            )
            logger.info(
                "DOCKER_EXEC_END instance=%s container=%s returncode=%s stdout_bytes=%s stderr_bytes=%s",
                self.instance_id,
                self.container_name,
                result.returncode,
                len(result.stdout),
                len(result.stderr),
            )
            return {
                "output": result.stdout,
                "returncode": result.returncode,
                "exception_info": result.stderr,
            }
        except subprocess.TimeoutExpired:
            logger.warning(
                "DOCKER_EXEC_TIMEOUT instance=%s container=%s timeout=%ss",
                self.instance_id,
                self.container_name,
                timeout,
            )
            return {
                "output": "",
                "returncode": -1,
                "exception_info": f"Command timed out after {timeout}s",
            }
        except Exception as exc:
            logger.exception("DOCKER_EXEC_ERROR instance=%s container=%s", self.instance_id, self.container_name)
            return {
                "output": "",
                "returncode": -1,
                "exception_info": str(exc),
            }

    def cleanup(self, timeout: int = 60) -> None:
        """Stop container, remove work_dir."""
        logger.info(
            "DOCKER_CLEANUP_START instance=%s container=%s container_id=%s work_dir=%s timeout=%ss",
            self.instance_id,
            self.container_name,
            self._container_id,
            self.work_dir,
            timeout,
        )
        pending_interrupt: BaseException | None = None
        try:
            try:
                run_command(
                    ["docker", "stop", "--time", str(timeout), self.container_name],
                    timeout=timeout + 30,
                    check=True,
                )
            except BaseException as exc:
                with contextlib.suppress(BaseException):
                    logger.warning(
                        "DOCKER_STOP_FAILED instance=%s container=%s error=%s fallback=rm -f",
                        self.instance_id,
                        self.container_name,
                        exc,
                    )
                rm_interrupt = _force_remove_container(
                    self.container_name,
                    instance_id=self.instance_id,
                    success_event="DOCKER_REMOVE_DONE",
                )
                if not isinstance(exc, Exception):
                    pending_interrupt = exc
                elif rm_interrupt is not None:
                    pending_interrupt = rm_interrupt
            else:
                logger.info("DOCKER_STOP_DONE instance=%s container=%s", self.instance_id, self.container_name)
        finally:
            self._container_id = None
            with contextlib.suppress(OSError):
                if _remove_path(self.work_dir):
                    with contextlib.suppress(BaseException):
                        logger.info("DOCKER_WORKDIR_REMOVED instance=%s work_dir=%s", self.instance_id, self.work_dir)

        if pending_interrupt is not None:
            raise pending_interrupt

    def __enter__(self) -> DockerManager:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        self.cleanup()
