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

"""Receipt-shape and helper coverage for audit action isolation."""

from __future__ import annotations

import pytest

from ce_runner import audit_actions as module
from ce_runner.audit_actions import TODO_CREATE_RECEIPT, audit_for_action


def _call(endpoint: str, status: str, task: object) -> dict:
    return {"endpoint": endpoint, "response_body": {"status": status, "task": task}}


def test_copy_helpers_reject_wrong_shapes() -> None:
    for value in (None, [], "text", 42):
        with pytest.raises(TypeError, match="mapping"):
            module._copy_action_item(value)
    for value in ("text", {"key": "value"}, 42, None):
        with pytest.raises(TypeError, match="list"):
            module._copy_action_list(value)


def test_declared_actions_gmail_copies_list_and_nested_items() -> None:
    audit = {"sent_messages": [{"subject": "one", "meta": {"k": 1}}]}
    actions = module._declared_actions(audit, "gmail", "sent")
    assert isinstance(actions, list)
    assert actions == audit["sent_messages"]
    assert actions is not audit["sent_messages"]
    actions[0]["meta"]["k"] = 2
    assert audit["sent_messages"][0]["meta"]["k"] == 1


def test_declared_actions_todo_filters_and_copies_receipts() -> None:
    status, _field, endpoint = TODO_CREATE_RECEIPT
    calls = [
        None,
        {"endpoint": endpoint},
        _call(endpoint, "failed", {"title": "skipped"}),
        _call(endpoint, status, {"title": 7}),
        _call(endpoint, status, {"title": "kept", "meta": {"x": 1}}),
        _call("/todo/tasks/update", status, {"title": "wrong endpoint"}),
    ]
    audit = {"calls": calls}
    actions = module._declared_actions(audit, "todo", "created_tasks")
    assert actions == [{"title": "kept", "meta": {"x": 1}}]
    assert actions[0] is not calls[4]["response_body"]["task"]
    actions[0]["meta"]["x"] = 9
    assert calls[4]["response_body"]["task"]["meta"]["x"] == 1


def test_declared_actions_returns_none_for_unknown_or_bad_shapes() -> None:
    for audit, service, key in (
        ({"sent_messages": []}, "gmail", "drafts"),
        ({"sent_messages": "bad"}, "gmail", "sent"),
        ({"calls": "bad"}, "todo", "created_tasks"),
        ({"calls": []}, "todo", "updated_tasks"),
        ({}, "other", "sent"),
    ):
        assert module._declared_actions(audit, service, key) is None


def test_isolated_audits_copies_all_services_and_preserves_key() -> None:
    source = {"gmail": {"sent_messages": [{"a": 1}], "drafts": []}, "extra": {"nested": {"v": 1}}}
    actions = [{"a": 2}]
    copied = module._isolated_audits(source, "gmail", "sent", actions)
    assert copied is not source
    assert copied["gmail"]["sent"] == actions
    assert copied["gmail"]["sent_messages"] == source["gmail"]["sent_messages"]
    copied["extra"]["nested"]["v"] = 9
    copied["gmail"]["sent_messages"][0]["a"] = 7
    assert source == {"gmail": {"sent_messages": [{"a": 1}], "drafts": []}, "extra": {"nested": {"v": 1}}}
    for key in ("gmail", "extra"):
        assert copied[key] is not source[key]


def test_audit_for_action_rejects_non_mapping_and_non_string_arguments() -> None:
    audits = {"gmail": {"sent_messages": []}}
    for bad in (None, [], "audits", 42):
        assert audit_for_action(bad, "gmail", "sent") is bad  # type: ignore[arg-type]
    for key in (None, 1, ["sent"], {"sent": True}):
        assert audit_for_action(audits, "gmail", key) is audits  # type: ignore[arg-type]
    for service in (None, 1, ["gmail"]):
        assert audit_for_action(audits, service, "sent") is audits  # type: ignore[arg-type]


def test_mutation_after_view_does_not_change_other_derived_services() -> None:
    audits = {"gmail": {"sent_messages": [{"subject": "s"}]}, "todo": {"calls": []}}
    view = audit_for_action(audits, "gmail", "sent")
    view["todo"]["calls"].append({"endpoint": "injected"})
    assert audits["todo"]["calls"] == []
    for service in ("gmail", "todo"):
        assert service in view
        assert view[service] is not audits[service]


def test_valid_action_request_checks_all_three_arguments() -> None:
    assert module._valid_action_request({}, "gmail", "sent") is True
    for args in ((None, "gmail", "sent"), ({}, None, "sent"), ({}, "gmail", None), ([], "gmail", "sent")):
        assert module._valid_action_request(*args) is False


def test_lookup_action_audit_returns_only_missing_key_dict() -> None:
    audits = {"gmail": {"sent_messages": []}, "existing": {"sent": []}, "bad": []}
    assert module._lookup_action_audit(audits, "gmail", "sent") == {"sent_messages": []}
    for service in ("existing", "bad", "missing"):
        assert module._lookup_action_audit(audits, service, "sent") is None


def test_created_tasks_handles_empty_and_multiple_receipts() -> None:
    status, _field, endpoint = TODO_CREATE_RECEIPT
    assert module._created_tasks([]) == []
    calls = [_call(endpoint, status, {"title": f"task-{index}"}) for index in range(3)]
    tasks = module._created_tasks(calls)
    assert [task["title"] for task in tasks] == ["task-0", "task-1", "task-2"]
    for task in tasks:
        if task["title"].startswith("task-"):
            assert "task_id" not in task
