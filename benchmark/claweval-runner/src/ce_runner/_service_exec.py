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

"""Set the mock service memory limit before executing its command."""

from __future__ import annotations

import os
import signal
import sys
import unicodedata

try:
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def main() -> None:
    """Apply the existing limit and replace this process with the service."""
    command = sys.argv[1:]
    if not command or _has_control_chars(command[0]) or not command[0].strip():
        print(
            "_service_exec: expected a non-empty command to execute without control characters",
            file=sys.stderr,
        )
        sys.exit(2)
    if any("\x00" in arg for arg in command[1:]):
        print("_service_exec: command arguments must not contain NUL bytes", file=sys.stderr)
        sys.exit(2)

    limit = 512 * 1024 * 1024
    if resource is not None and hasattr(resource, "RLIMIT_AS"):
        try:
            _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            rlim_inf = getattr(resource, "RLIM_INFINITY", -1)
            target = min(limit, hard) if (hard != rlim_inf and 0 <= hard < limit) else limit
            resource.setrlimit(resource.RLIMIT_AS, (target, target))
        except (ValueError, OSError) as exc:
            print(
                f"_service_exec: failed to set RLIMIT_AS: {exc}",
                file=sys.stderr,
            )
            sys.exit(1)

    # Match subprocess.Popen's default signal restoration. Python resets
    # these signals while starting this small launcher.
    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                signal.signal(signum, signal.SIG_DFL)
            except (OSError, ValueError):
                pass

    try:
        os.execvp(command[0], command)
    except ValueError as exc:
        print(f"_service_exec: invalid command arguments for {command[0]}: {exc}", file=sys.stderr)
        sys.exit(2)
    except FileNotFoundError:
        print(f"_service_exec: command not found: {command[0]}", file=sys.stderr)
        sys.exit(127)
    except OSError as exc:
        print(f"_service_exec: cannot execute {command[0]}: {exc}", file=sys.stderr)
        sys.exit(126)


if __name__ == "__main__":
    main()
