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


TODO_CREATE_RECEIPT = ("created", "task", "/todo/tasks/create")


def _created_tasks(calls: list) -> list[dict]:
    """The pinned Todo mock logs creates but only lists updates and deletions."""
    status, field, endpoint = TODO_CREATE_RECEIPT
    tasks = []
    for call in calls:
        if not isinstance(call, dict) or call.get("endpoint") != endpoint:
            continue
        body = call.get("response_body")
        if not isinstance(body, dict) or body.get("status") != status:
            continue
        task = body.get(field)
        # The onboarding grader counts distinct titles, including a missing
        # title as an empty string. Ignore incomplete receipts.
        if isinstance(task, dict) and isinstance(task.get("title"), str):
            tasks.append(task)
    return tasks


def audit_for_action(audits: dict, service: str, key: str | None) -> dict:
    """Expose declared actions to grading and branch checks without changing the trace."""
    audit = audits.get(service)
    if not isinstance(key, str) or not isinstance(audit, dict) or key in audit:
        return audits
    if service == "gmail" and key == "sent":
        actions = audit.get("sent_messages")
    elif service == "todo" and key == "created_tasks":
        calls = audit.get("calls")
        if not isinstance(calls, list):
            return audits
        actions = _created_tasks(calls)
    else:
        return audits
    if not isinstance(actions, list):
        return audits
    return {**audits, service: {**audit, key: actions}}
