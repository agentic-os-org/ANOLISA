"""Read trusted deployment hints; the digest binds bytes, not publisher authority."""

import errno
import hashlib
import json
import operator
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, Unpack

from aw_sdk.configuration import claude_transport_hints
from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk.client import Task
    from aw_sdk.sight_session_writer import SightSessionCarrier

LIMIT = 4 * 1024 * 1024
# Unicode White_Space excludes the U+001C–U+001F controls removed by str.strip().
WHITE_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004"
    "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
FIELDS = {
    "version",
    "configuration_sha256",
    "target",
    "profile",
    "endpoint",
    "wait_for_input_submit",
    "availability",
}


NATIVE_ACLS = (
    "system.nfs4_acl",
    "system.nfs4_dacl",
    "system.richacl",
    "system.cifs_acl",
    "system.cifs_ntsd",
    "system.cifs_ntsd_full",
    "system.smb3_acl",
    "system.smb3_ntsd",
    "system.smb3_ntsd_full",
)


def check_filesystems(*descriptors: int) -> None:
    # Kernel mount IDs avoid architecture-dependent libc statfs structure layouts.
    pending = set()
    for descriptor in descriptors:
        with open(f"/proc/self/fdinfo/{descriptor}") as info:
            ids = [
                line.partition(":")[2].strip()
                for line in info
                if line.startswith("mnt_id:")
            ]
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError()
        pending.add(ids[0])
    with open(
        "/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape"
    ) as mounts:
        for line in mounts:
            mount_id, _, details = line.partition(" ")
            if mount_id not in pending:
                continue
            filesystem = details.partition(" - ")[2].partition(" ")[0]
            if filesystem not in {
                "ext2",
                "ext3",
                "ext4",
                "xfs",
                "btrfs",
                "tmpfs",
                "overlay",
            }:
                raise ValueError()
            pending.remove(mount_id)
            if not pending:
                return
    raise ValueError()


def reject_acls(descriptor: int, *, directory: bool = False) -> None:
    attributes = NATIVE_ACLS if directory else ("system.posix_acl_access", *NATIVE_ACLS)
    for attribute in attributes:
        try:
            os.getxattr(f"/proc/self/fd/{descriptor}", attribute)
        except OSError as error:
            if error.errno not in (errno.ENODATA, errno.EOPNOTSUPP):
                raise
        else:
            raise ValueError()


def identity(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
    )


def read_file(path: str) -> bytes:
    return _read_file(path)[0]


def _read_file(path: str, limit: int = LIMIT) -> tuple[bytes, int]:
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or ".." in path.split("/")
    ):
        raise AwError("sdk_descriptor_file_invalid")
    parent = None
    try:
        parts = Path(path).parts[1:]
        if not parts:
            raise ValueError()
        expected_parent = os.stat(Path(path).parent)
        flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent = os.open("/", flags)
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        parent_info = os.fstat(parent)
        if (
            (parent_info.st_dev, parent_info.st_ino)
            != (expected_parent.st_dev, expected_parent.st_ino)
            or parent_info.st_uid != os.geteuid()
            or parent_info.st_mode & 0o022
        ):
            raise ValueError()
        descriptor = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent,
        )
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > limit
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o7022
                or info.st_nlink != 1
            ):
                raise ValueError()
            check_filesystems(parent, stream.fileno())
            reject_acls(parent, directory=True)
            data = stream.read(limit + 1)
            reject_acls(stream.fileno())
            reject_acls(parent, directory=True)
            current_parent = os.fstat(parent)
            if (
                len(data) > limit
                or len(data) != info.st_size
                or identity(info) != identity(os.fstat(stream.fileno()))
                or identity(info)
                != identity(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False))
                or current_parent.st_uid != os.geteuid()
                or current_parent.st_mode & 0o022
            ):
                raise ValueError()
            return data, info.st_mode
    except (OSError, ValueError):
        raise AwError("sdk_descriptor_file_invalid") from None
    finally:
        if parent is not None:
            os.close(parent)


def object_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


SDK_PROFILE = {
    "adapter": "sdk",
    "version": "aw-hook-source/v1",
    "entrypoint": "application",
}
SDK_EVENTS = {
    "session.start": {"observe"},
    "turn.stop": {"observe", "block"},
    "session.end": {"observe"},
    "input.submit": {"observe", "block"},
    "tool.before": {"observe", "block", "ask", "replace_input"},
    "permission.request": {"observe", "block", "ask"},
    "tool.after": {"observe", "replace_result"},
}


def validate_instrumentation(binding: object, profile: dict) -> None:
    if (
        profile != SDK_PROFILE
        or not isinstance(binding, dict)
        or set(binding) != {"runtime", "profiles", "events", "failure_actions"}
        or binding["runtime"] not in ("python", "js")
    ):
        raise ValueError()
    profiles, events, actions = (
        binding[key] for key in ("profiles", "events", "failure_actions")
    )
    if (
        not isinstance(profiles, dict)
        or not 1 <= len(profiles) <= 16
        or any(
            not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            for name, digest in profiles.items()
        )
        or not isinstance(events, dict)
    ):
        raise ValueError()
    for event, effects in events.items():
        if (
            event not in SDK_EVENTS
            or not isinstance(effects, list)
            or "observe" not in effects
            or len(effects) != len(set(effects))
            or not set(effects) <= SDK_EVENTS[event]
        ):
            raise ValueError()
    if actions != {} and (
        actions != {"tool.after": ["withhold_result"]} or "tool.after" not in events
    ):
        raise ValueError()


def load_descriptor(
    config_file: str,
    descriptor_file: str,
    profile: dict,
    target: str | None,
    *,
    requires_service: bool = False,
    include_configuration: bool = False,
) -> dict:
    """Use deployment-owned files only; runtime admission remains Service-owned."""
    encoded, mode = _read_file(descriptor_file)
    try:
        value = json.loads(encoded.decode("utf-8"), object_pairs_hook=object_fields)
        optional = {
            "observe_session_start",
            "tool_policy",
            "allow_plaintext_http_hosts",
            "model_transport",
            "instrumentation_profiles",
        }
        if not isinstance(value, dict) or set(value) - optional != FIELDS:
            raise ValueError()
        actual_profile = value["profile"]
        if not isinstance(actual_profile, dict) or set(actual_profile) != {
            "adapter",
            "version",
            "entrypoint",
        }:
            raise ValueError()
        strings = [
            value[key]
            for key in (
                "version",
                "configuration_sha256",
                "target",
                "endpoint",
                "availability",
            )
        ]
        strings.extend(actual_profile.values())
        if any(
            not isinstance(text, str) or re.search(r"[\ud800-\udfff]", text)
            for text in strings
        ):
            raise ValueError()
        if (
            value["version"] != "aw-deployment/v1alpha1"
            or not re.fullmatch(r"[a-f0-9]{64}", value["configuration_sha256"])
            or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", value["target"])
            or not value["endpoint"].startswith("/")
            or "\0" in value["endpoint"]
            or type(value["wait_for_input_submit"]) is not bool
            or type(value.get("observe_session_start", False)) is not bool
            or value["availability"] not in {"required", "native_fallback"}
            or any(not text.strip(WHITE_SPACE) for text in actual_profile.values())
        ):
            raise ValueError()
        hints = claude_transport_hints(value, actual_profile)
        if "tool_policy" in value:
            policy = value["tool_policy"]
            if (not isinstance(policy, dict) or any(
                event not in {"tool.before", "tool.after"} or not isinstance(modes, dict)
                or not modes or any(
                    mode not in {"enforce", "best_effort"} or not isinstance(tools, list)
                    or not tools or any(not isinstance(tool, str) or not tool for tool in tools)
                    for mode, tools in modes.items()
                ) for event, modes in policy.items()
            )):
                raise ValueError()
            if value["availability"] == "native_fallback" and any("enforce" in modes for modes in policy.values()):
                raise ValueError()
            hints["tool_policy"] = policy
        if "instrumentation_profiles" in value:
            binding = value["instrumentation_profiles"]
            validate_instrumentation(binding, actual_profile)
            hints["instrumentation_profiles"] = binding
    except (ValueError, TypeError, RecursionError):
        raise AwError("sdk_descriptor_invalid") from None
    if actual_profile != profile or (
        requires_service and "tool_policy" not in value and value["availability"] != "required"
    ):
        raise AwError("sdk_descriptor_profile_mismatch")
    if (
        hints.get("allow_plaintext_http_hosts")
        or hints.get("model_transport") == "direct"
        or "instrumentation_profiles" in hints
    ) and mode & 0o222:
        raise AwError("sdk_descriptor_read_only_required")
    if target is not None and target != value["target"]:
        raise AwError("sdk_descriptor_target_mismatch")
    configuration = read_file(config_file)
    if hashlib.sha256(configuration).hexdigest() != value["configuration_sha256"]:
        raise AwError("sdk_descriptor_stale")
    return {
        **({"configuration": configuration.decode("utf-8")} if include_configuration else {}),
        **hints,
        **({"session_start_enabled": True} if value.get("observe_session_start") else {}),
        "target": value["target"],
        "endpoint": value["endpoint"],
        "input_enabled": value["wait_for_input_submit"],
        "availability": value["availability"],
    }


COMPARATOR = re.compile(r"(>=|<=|>|<|==)([0-9]+(?:\.[0-9]+){0,3})")
# PEP 440 spellings are accepted, with comparisons defined over release segments.
INSTALLED_VERSION = re.compile(
    r"v?(?:(0*[0-9]+)!)?([0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?:alpha|a|beta|b|preview|pre|rc|c)[-_.]?[0-9]*)?"
    r"(?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?"
    r"(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?",
    re.ASCII | re.IGNORECASE,
)
COMPARISONS = {
    ">=": operator.ge,
    "<=": operator.le,
    ">": operator.gt,
    "<": operator.lt,
    "==": operator.eq,
}


def valid_range(versions: str) -> bool:
    if not isinstance(versions, str) or not 0 < len(versions) <= 128:
        return False
    parts = versions.split(",")
    return len(parts) <= 8 and all(COMPARATOR.fullmatch(part) for part in parts)


def _release(version: str) -> tuple[int, ...]:
    segments = [int(part) for part in version.split(".")]
    while segments and segments[-1] == 0:
        segments.pop()
    return tuple(segments)


def version_matches(installed: str, versions: str) -> bool:
    """Compare PEP 440 release segments numerically, padding with implicit zeros."""
    if not isinstance(installed, str):
        return False
    match = INSTALLED_VERSION.fullmatch(installed.strip())
    if not match:
        return False
    try:
        if match[1] and int(match[1]):
            return False
        actual = _release(match[2])
        for comparator in versions.split(","):
            expected = COMPARATOR.fullmatch(comparator)
            if expected is None or not COMPARISONS[expected[1]](
                actual, _release(expected[2])
            ):
                return False
    except ValueError:
        return False
    return True


def bind_release(document: dict, installed: str) -> None:
    """Resolve the private parsed targets before probing loaded or deferred seams."""
    if not version_matches(installed, document["package"]["versions"]):
        raise AwError("source_probe_package_mismatch")
    for target in document["targets"]:
        pins = target.get("code_sha256")
        if isinstance(pins, dict):
            if installed not in pins:
                raise AwError("source_probe_package_mismatch")
            target["code_sha256"] = pins[installed]


class SightDeployment(TypedDict, total=False):
    """Trusted worker settings. A Task or an AW ID alone leaves Sight disabled."""

    enabled: bool
    task: "Task"
    aw_instance_id: str
    peer_uid: int
    socket_path: str
    registration_id: str
    instance_key: str
    timeout_ms: int
    fd: int
    handoff: list


def sight_enabled(options: SightDeployment) -> bool:
    """Only explicit carrier settings or AW_SIGHT_CARRIER_ENABLED=1 opt in."""
    if "enabled" in options:
        if type(options["enabled"]) is not bool:
            raise AwError("tid_carrier_invalid_call")
        return options["enabled"]
    if options.keys() - SightDeployment.__annotations__.keys():
        raise AwError("tid_carrier_invalid_call")
    if options.keys() - {"task", "aw_instance_id"}:
        return True
    flag = os.environ.get("AW_SIGHT_CARRIER_ENABLED", "0")
    if flag not in ("0", "1"):
        raise AwError("tid_carrier_invalid_call")
    return flag == "1"


def sight_peer_uid(options: SightDeployment) -> int:
    if "peer_uid" in options:
        return options["peer_uid"]
    value = os.environ.get("AW_SIGHT_CARRIER_PEER_UID", "")
    if not re.fullmatch(r"[0-9]{1,10}", value):
        raise AwError("tid_carrier_invalid_call")
    return int(value)


def open_optional_session_carrier(
    **options: Unpack[SightDeployment],
) -> "SightSessionCarrier | None":
    """Skip even the optional Linux writer import on unconfigured workers."""
    if not sight_enabled(options):
        return None
    from aw_sdk.sight_session_writer import SightSessionCarrier

    return SightSessionCarrier.from_deployment(**options)
