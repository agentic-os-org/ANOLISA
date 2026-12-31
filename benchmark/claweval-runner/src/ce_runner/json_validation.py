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

"""Lossless JSON decoding for values that ClawEval will serialize again."""

import json
import math
from decimal import Decimal, InvalidOperation
from typing import Any


def _reject_constant(_token: str) -> float:
    raise ValueError("it contains NaN or Infinity, which standard JSON does not allow")


def _parse_exact_float(token: str) -> float:
    value = float(token)
    try:
        # Compare values, not text: 1.10 and 1e2 may be reformatted safely.
        exact = math.isfinite(value) and Decimal(token) == Decimal(json.dumps(value))
    except InvalidOperation:
        exact = False
    if not exact:
        raise ValueError(
            "it contains a number that cannot be rewritten without changing its value"
        )
    return value


def _reject_repeated_keys(pairs: list[tuple[str, Any]]) -> dict:
    """Refuse an object that would lose all but the last value of a key."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        # Do not name the key: errors may end up in shared logs.
        raise ValueError(
            "it contains an object with a repeated key, "
            "and rewriting it would keep only the last value"
        )
    return fields


def ensure_utf8_text(value: Any, *, label: str = "value") -> None:
    """Reject strings or object keys that cannot be written as UTF-8.

    JSON escapes can decode to lone UTF-16 surrogates even in an ASCII file.
    Valid surrogate pairs were already combined by the JSON decoder and encode
    normally, so only unpaired surrogates fail here.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    f"{label} contains text that cannot be encoded as UTF-8"
                ) from None
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append(key)
                stack.append(child)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def loads_for_rewrite(raw: str | bytes) -> Any:
    """Refuse duplicate names, unencodable text and numbers that would change."""
    value = json.loads(
        raw,
        object_pairs_hook=_reject_repeated_keys,
        parse_float=_parse_exact_float,
        parse_constant=_reject_constant,
    )
    ensure_utf8_text(value, label="it")
    return value
