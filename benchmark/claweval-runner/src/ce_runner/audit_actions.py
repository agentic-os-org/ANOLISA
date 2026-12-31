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

import copy


TODO_CREATE_RECEIPT = ("created", "task", "/todo/tasks/create")


def _copy_action_item(item: object) -> object:
    if not isinstance(item, dict):
        raise TypeError("audit action item must be a mapping")
    copied = copy.deepcopy(item)
    if not isinstance(copied, dict):
        raise TypeError("copied audit action item must be a mapping")
    return copied


def _copy_action_list(actions: list) -> list:
    copied = copy.deepcopy(actions)
    if not isinstance(copied, list):
        raise TypeError("copied audit action list must be a list")
    return copied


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
            tasks.append(_copy_action_item(task))
    return tasks


def _valid_action_request(audits: object, service: object, key: object) -> bool:
    if not isinstance(audits, dict):
        return False
    if not isinstance(service, str):
        return False
    return isinstance(key, str)


def _lookup_action_audit(audits: dict, service: str, key: str) -> dict | None:
    audit = audits.get(service)
    if not isinstance(audit, dict) or key in audit:
        return None
    return audit


def _declared_actions(audit: dict, service: str, key: str) -> list | None:
    if service == "gmail" and key == "sent":
        actions = audit.get("sent_messages")
        return _copy_action_list(actions) if isinstance(actions, list) else None
    if service == "todo" and key == "created_tasks":
        calls = audit.get("calls")
        if not isinstance(calls, list):
            return None
        return _created_tasks(calls)
    return None


def _isolated_audits(audits: dict, service: str, key: str, actions: list) -> dict:
    copied = copy.deepcopy(audits)
    service_audit = copied.get(service)
    if not isinstance(service_audit, dict):
        service_audit = {}
        copied[service] = service_audit
    service_audit[key] = actions
    return copied


def audit_for_action(audits: dict, service: str, key: str | None) -> dict:
    """Expose declared actions to grading and branch checks without changing the trace."""
    if not _valid_action_request(audits, service, key):
        return audits
    audit = _lookup_action_audit(audits, service, key)  # type: ignore[arg-type]
    if audit is None:
        return audits
    actions = _declared_actions(audit, service, key)  # type: ignore[arg-type]
    if not isinstance(actions, list):
        return audits
    return _isolated_audits(audits, service, key, actions)
