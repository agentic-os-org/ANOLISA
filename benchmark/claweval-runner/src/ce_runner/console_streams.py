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

"""Console output helpers for standalone ClawEval scripts.

The standalone scripts print Chinese status lines and emoji. On a console
whose encoding cannot represent those glyphs (Chinese Windows ``cp936``,
``LC_ALL=C``, ``PYTHONIOENCODING=ascii``) the default ``strict`` error handler
raises ``UnicodeEncodeError`` and the script exits before doing any work.
Reconfiguring the stream with ``errors="replace"`` keeps the script running
and renders unencodable characters as the stream's replacement character.
"""

from __future__ import annotations

import sys


def configure_stream(stream: object) -> bool:
    """Set replacement errors on *stream*; return whether it was reconfigured."""
    reconfigure = getattr(stream, "reconfigure", None)
    if not callable(reconfigure):
        return False
    try:
        reconfigure(errors="replace")
    except (OSError, ValueError):
        return False
    return True


def configure_output_streams(streams: object = None) -> int:
    """Reconfigure *streams*, or stdout and stderr, and count the successes."""
    targets = (sys.stdout, sys.stderr) if streams is None else streams
    return sum(1 for stream in targets if configure_stream(stream))
