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

"""Audit action views stay isolated from captured evidence."""

from __future__ import annotations

import copy
import json

from ce_runner.audit_actions import audit_for_action


def _todo_audit() -> dict:
    return {
        "calls": [
            {
                "endpoint": "/todo/tasks/create",
                "response_body": {
                    "status": "created",
                    "task": {"task_id": "todo_1", "title": "Prepare laptop", "meta": {"priority": 1}},
                },
            },
            {
                "endpoint": "/todo/tasks/create",
                "response_body": {
                    "status": "created",
                    "task": {"task_id": "todo_2", "title": "Book induction", "meta": {"priority": 2}},
                },
            },
        ]
    }


def _gmail_audit() -> dict:
    return {
        "sent_messages": [
            {"to": "ops@example.test", "subject": "Status", "meta": {"folder": "sent"}},
        ],
        "drafts": [{"subject": "Draft"}],
    }


def test_gmail_sent_view_is_a_deep_copy() -> None:
    audits = {"gmail": _gmail_audit(), "other": {"nested": {"value": 1}}}
    original = copy.deepcopy(audits)
    derived = audit_for_action(audits, "gmail", "sent")
    assert derived["gmail"]["sent"] == original["gmail"]["sent_messages"]
    derived["gmail"]["sent"].append({"subject": "Injected"})
    derived["gmail"]["sent"][0]["subject"] = "Changed"
    derived["gmail"]["sent"][0]["meta"]["folder"] = "changed"
    assert audits == original
    assert json.dumps(audits, sort_keys=True) == json.dumps(original, sort_keys=True)


def test_todo_created_tasks_view_copies_every_task_dict() -> None:
    audits = {"todo": _todo_audit()}
    original = copy.deepcopy(audits)
    derived = audit_for_action(audits, "todo", "created_tasks")
    tasks = derived["todo"]["created_tasks"]
    assert [task["title"] for task in tasks] == ["Prepare laptop", "Book induction"]
    tasks[0]["title"] = "Changed"
    tasks[1]["meta"]["priority"] = 99
    tasks[1]["extra"] = "added"
    assert audits == original
    for call in audits["todo"]["calls"]:
        task = call["response_body"]["task"]
        assert task["title"] != "Changed"
        assert task["meta"]["priority"] in {1, 2}
        assert "extra" not in task


def test_other_services_in_derived_view_are_deep_copied() -> None:
    audits = {"gmail": _gmail_audit(), "other": {"nested": {"value": 1}}, "todo": _todo_audit()}
    original = copy.deepcopy(audits)
    derived = audit_for_action(audits, "gmail", "sent")
    assert derived is not audits
    assert derived["other"] is not audits["other"]
    derived["other"]["nested"]["value"] = 2
    derived["todo"]["calls"].clear()
    assert audits == original
    assert audits["other"]["nested"]["value"] == 1
    assert len(audits["todo"]["calls"]) == 2


def test_repeated_views_are_independent() -> None:
    audits = {"gmail": _gmail_audit()}
    first = audit_for_action(audits, "gmail", "sent")
    second = audit_for_action(audits, "gmail", "sent")
    first["gmail"]["sent"][0]["subject"] = "First"
    assert second["gmail"]["sent"][0]["subject"] == "Status"
    assert audits["gmail"]["sent_messages"][0]["subject"] == "Status"
    assert first["gmail"]["sent"] is not second["gmail"]["sent"]


def test_existing_declared_key_is_not_replaced_or_copied() -> None:
    audits = {"gmail": {"sent": [], "sent_messages": [{"subject": "x"}]}}
    result = audit_for_action(audits, "gmail", "sent")
    assert result is audits
    assert result["gmail"]["sent"] == []
    for key in ("sent", "sent_messages"):
        assert key in result["gmail"]


def test_unknown_or_incomplete_audits_are_returned_unchanged() -> None:
    cases = [
        ({"gmail": _gmail_audit()}, "gmail", "drafts"),
        ({"gmail": {"sent_messages": "not-a-list"}}, "gmail", "sent"),
        ({"todo": {"calls": "not-a-list"}}, "todo", "created_tasks"),
        ({"other": {"sent_messages": []}}, "gmail", "sent"),
        ({"gmail": None}, "gmail", "sent"),
        ({"gmail": []}, "gmail", "sent"),
    ]
    for audits, service, key in cases:
        result = audit_for_action(audits, service, key)
        assert result is audits
        assert json.loads(json.dumps(result)) == audits


def test_todo_task_lists_and_nested_mappings_are_copied() -> None:
    audits = {
        "todo": {
            "calls": [
                {
                    "endpoint": "/todo/tasks/create",
                    "response_body": {
                        "status": "created",
                        "task": {"title": "Task", "tags": ["a"], "meta": {"owner": {"name": "x"}}},
                    },
                }
            ]
        }
    }
    original = copy.deepcopy(audits)
    derived = audit_for_action(audits, "todo", "created_tasks")
    task = derived["todo"]["created_tasks"][0]
    task["tags"].append("b")
    task["meta"]["owner"]["name"] = "y"
    for call in audits["todo"]["calls"]:
        if "task" in call["response_body"]:
            assert call["response_body"]["task"]["tags"] == ["a"]
            assert call["response_body"]["task"]["meta"]["owner"]["name"] == "x"
    assert audits == original


def test_empty_sent_list_view_is_a_fresh_list() -> None:
    audits = {"gmail": {"sent_messages": []}}
    derived = audit_for_action(audits, "gmail", "sent")
    assert derived["gmail"]["sent"] == []
    derived["gmail"]["sent"].append({"subject": "new"})
    assert audits["gmail"]["sent_messages"] == []
    assert derived["gmail"]["sent"] is not audits["gmail"]["sent_messages"]


def test_each_action_view_has_independent_outer_mapping() -> None:
    audits = {"gmail": {"sent_messages": [{"subject": "s"}]}, "other": {"x": []}}
    first = audit_for_action(audits, "gmail", "sent")
    second = audit_for_action(audits, "gmail", "sent")
    assert first is not second
    assert first["other"] is not second["other"]
    for view in (first, second):
        assert view is not audits
        assert view["other"] is not audits["other"]
