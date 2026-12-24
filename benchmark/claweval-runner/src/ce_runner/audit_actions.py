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

"""Translate mock audit fields without rewriting the captured evidence."""

from __future__ import annotations


def audit_for_action(audits: dict, service: str, key: str | None) -> dict:
    """The pinned Gmail mock reports the task action 'sent' as 'sent_messages'."""
    if service != "gmail" or key != "sent":
        return audits
    gmail = audits.get("gmail")
    if not isinstance(gmail, dict) or "sent" in gmail:
        return audits
    messages = gmail.get("sent_messages")
    if not isinstance(messages, list):
        return audits
    return {**audits, "gmail": {**gmail, "sent": messages}}
