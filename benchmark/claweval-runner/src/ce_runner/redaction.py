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

"""Redact credentials embedded in model endpoint URLs before logging."""

from __future__ import annotations

import re
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_CREDENTIAL_PARAM = re.compile(
    r"(?:^|[^a-z0-9])(?:keys?|apikey|(?:aws)?accesskey(?:id)?|tokens?|"
    r"(?:access|refresh|id|api|auth|bearer)token|secrets?|(?:api|client)secret|"
    r"passwords?|passwd|pwd|auth|oauth|authorization|sig|signatures?|"
    r"credentials?)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def redact_params(text: str) -> str:
    """Decode names for matching only. Keep original spelling, order and separators."""
    fields = re.split(r"([&;])", text)
    for index in range(0, len(fields), 2):
        name, sep, value = fields[index].partition("=")
        if sep and value and _CREDENTIAL_PARAM.search(unquote_plus(name)):
            fields[index] = name + "=***"
    return "".join(fields)


def redact_url(url: object) -> str:
    """Mask userinfo and credential parameters in query or fragment."""
    if not isinstance(url, str):
        return "<invalid-url>"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query = redact_params(parts.query)
    fragment = redact_params(parts.fragment)
    if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def redact_text(text: str) -> str:
    """Mask credentials in every URL embedded in free-form log text."""
    if not isinstance(text, str):
        return text
    return _URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), text)
