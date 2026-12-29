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

"""OpenClaw agent ids stay distinct and bounded for long or uppercase ids."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "src"))

from swe_runner.agents.openclaw.identifiers import (
    build_openclaw_agent_id,
    safe_session_component,
)
from swe_runner.agents.openclaw.sandbox import build_openclaw_agent_scope_key

_AGENT_ID_RE = re.compile(r"^[a-z0-9_-]{1,63}$")


def test_short_lowercase_ids_keep_their_readable_form() -> None:
    assert build_openclaw_agent_id("django__django-13448") == "django__django-13448"
    assert build_openclaw_agent_id("django/django#13448") == "django-django-13448"


def test_boundary_length_keeps_the_bare_id_and_one_more_gets_a_digest() -> None:
    at_limit = "a" * 63
    over_limit = "a" * 64

    assert build_openclaw_agent_id(at_limit) == at_limit
    hashed = build_openclaw_agent_id(over_limit)
    assert hashed != at_limit
    assert len(hashed) <= 63
    assert _AGENT_ID_RE.fullmatch(hashed)


def test_long_ids_that_share_a_prefix_stay_distinct() -> None:
    first = "dataset__" + "a" * 60 + "-1"
    second = "dataset__" + "a" * 60 + "-2"

    first_id = build_openclaw_agent_id(first)
    second_id = build_openclaw_agent_id(second)

    assert first_id != second_id
    assert len(first_id) <= 63
    assert len(second_id) <= 63
    assert _AGENT_ID_RE.fullmatch(first_id)
    assert _AGENT_ID_RE.fullmatch(second_id)
    assert build_openclaw_agent_scope_key(first_id) != build_openclaw_agent_scope_key(
        second_id
    )


def test_long_ids_keep_a_readable_prefix_and_a_stable_digest() -> None:
    long_id = "dataset__" + "a" * 300
    agent_id = build_openclaw_agent_id(long_id)
    expected_digest = hashlib.sha256(long_id.encode("utf-8")).hexdigest()[:8]

    assert agent_id.endswith(f"-{expected_digest}")
    assert agent_id == build_openclaw_agent_id(long_id)
    assert agent_id.startswith("dataset__")


def test_uppercase_ids_do_not_collide_with_their_lowercase_twin() -> None:
    upper_id = build_openclaw_agent_id("Django__Django-1")
    lower_id = build_openclaw_agent_id("django__django-1")

    assert lower_id == "django__django-1"
    assert upper_id != lower_id
    assert _AGENT_ID_RE.fullmatch(upper_id)
    assert upper_id.startswith("django__django-1-")


def test_non_ascii_and_punctuation_ids_are_bounded_and_case_safe() -> None:
    unicode_id = "Ünïcode__" + "b" * 80
    agent_id = build_openclaw_agent_id(unicode_id)

    assert len(agent_id) <= 63
    assert _AGENT_ID_RE.fullmatch(agent_id)
    assert agent_id != build_openclaw_agent_id(unicode_id.lower())


def test_short_non_ascii_ids_are_sanitized_to_ascii_with_a_digest() -> None:
    first = build_openclaw_agent_id("ünïcode-1")
    second = build_openclaw_agent_id("unicode-1")

    assert _AGENT_ID_RE.fullmatch(first)
    assert first != second
    assert second == "unicode-1"


def test_punctuation_only_ids_fall_back_to_a_digested_agent_prefix() -> None:
    first = build_openclaw_agent_id("###")
    second = build_openclaw_agent_id("???")

    assert first.startswith("agent-")
    assert second.startswith("agent-")
    assert first != second
    assert _AGENT_ID_RE.fullmatch(first)


def test_stripped_edge_separators_do_not_collide_with_the_bare_id() -> None:
    assert build_openclaw_agent_id("foo") == "foo"
    for wrapped in ("_foo_", "foo-", "-foo", "foo_"):
        agent_id = build_openclaw_agent_id(wrapped)
        assert agent_id != "foo"
        assert agent_id.startswith("foo-")
        assert _AGENT_ID_RE.fullmatch(agent_id)


def test_long_id_whose_sanitized_form_is_short_still_gets_a_digest() -> None:
    padded = "-" * 70 + "a" * 60
    agent_id = build_openclaw_agent_id(padded)

    assert len(agent_id) <= 63
    assert _AGENT_ID_RE.fullmatch(agent_id)
    assert agent_id != build_openclaw_agent_id("a" * 60)
    assert agent_id.endswith(
        "-" + hashlib.sha256(padded.encode("utf-8")).hexdigest()[:8]
    )


def test_all_distinct_long_ids_map_to_distinct_agents() -> None:
    instance_ids = ["task__" + "z" * 70 + f"-{index}" for index in range(25)]
    agent_ids = [build_openclaw_agent_id(instance_id) for instance_id in instance_ids]

    assert len(set(agent_ids)) == len(agent_ids)
    assert all(len(agent_id) <= 63 for agent_id in agent_ids)


def test_session_component_stays_bounded_for_the_same_long_ids() -> None:
    first = "dataset__" + "a" * 200 + "-1"
    second = "dataset__" + "a" * 200 + "-2"

    assert safe_session_component(first) != safe_session_component(second)
    assert safe_session_component(first) != build_openclaw_agent_id(first)


def test_short_profile_owners_get_separate_sandbox_scopes() -> None:
    # A profile owner file can disambiguate directories, but Docker sees only
    # the scope key. These inputs are all accepted by the OpenClaw adapter.
    owners = (
        "org-repo__1",
        "org/repo__1",
        "org:repo__1",
        "org.repo__1",
        "org repo__1",
    )
    scopes: dict[str, str] = {}
    for owner in owners:
        agent = build_openclaw_agent_id(owner)
        scope = build_openclaw_agent_scope_key(agent)
        assert scope not in scopes, (owner, scopes.get(scope))
        scopes[scope] = owner

    assert build_openclaw_agent_id(owners[0]) == owners[0]


def test_inner_punctuation_uses_the_original_spelling_for_the_digest() -> None:
    expected = {
        "a/b": "a-b-c14cddc0",
        "a+b": "a-b-300273da",
        "a.b": "a-b-2e7336dc",
        "a-b": "a-b",
        "a_b": "a_b",
    }
    for raw, agent in expected.items():
        assert build_openclaw_agent_id(raw) == agent
        assert build_openclaw_agent_id(agent) == agent


def test_distinct_separator_positions_survive_the_same_sanitized_prefix() -> None:
    groups = (
        ("lib/test-case", "lib-test/case", "lib/test/case", "lib-test-case"),
        ("pkg+v1.2", "pkg.v1+2", "pkg-v1-2", "pkg:v1/2"),
        ("x--y", "x+-y", "x-+y", "x++y", "x..y"),
    )
    for group in groups:
        agents = [build_openclaw_agent_id(raw) for raw in group]
        assert len(set(agents)) == len(group), group
        for agent in agents:
            assert _AGENT_ID_RE.fullmatch(agent)


def test_mixed_case_and_separator_changes_keep_distinct_agents() -> None:
    for separator in ("/", ".", " ", "+"):
        raw = f"lib{separator}v2"
        variants = (raw, raw.upper(), raw.title(), "lib-v2", "Lib-V2")
        agents = {build_openclaw_agent_id(value) for value in variants}
        assert len(agents) == len(variants)
        assert "lib-v2" in agents
        for agent in agents - {"lib-v2"}:
            assert re.fullmatch(r"lib-v2-[a-f0-9]{8}", agent)


def test_sanitized_agent_names_do_not_change_profile_candidates() -> None:
    # Existing profile discovery and redo depend on the original stem.
    for raw, stem in (
        ("org/repo__1", "org-repo__1"),
        ("lib:patch", "lib-patch"),
        ("lib.v2", "lib.v2"),
        ("patch v3", "patch-v3"),
    ):
        assert safe_session_component(raw) == stem
        agent = build_openclaw_agent_id(raw)
        assert agent != stem
        assert agent != build_openclaw_agent_id(stem.replace(".", "-"))


def test_lossy_ids_use_the_same_budget_on_both_sides_of_the_limit() -> None:
    for length in (53, 54, 55, 62, 63, 64, 65, 200):
        raw = "a/b" + "x" * (length - 3)
        literal = raw.replace("/", "-")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        agent = build_openclaw_agent_id(raw)

        assert agent == f"{literal[:54]}-{digest}", length
        assert len(agent) == min(length + 9, 63)
        assert agent != build_openclaw_agent_id(literal)
        assert _AGENT_ID_RE.fullmatch(agent)


def test_loss_after_the_prefix_cutoff_still_changes_the_scope() -> None:
    prefix = "x" * 54
    for tail in ("1", "yy", "z" * 8):
        raw_ids = [f"{prefix}{separator}{tail}" for separator in ("-", "/", ":", ".")]
        agents = [build_openclaw_agent_id(raw) for raw in raw_ids]
        assert agents[0] == raw_ids[0]
        assert len(set(agents)) == len(raw_ids)
        for raw, agent in zip(raw_ids, agents, strict=True):
            if raw != agent:
                assert agent == f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"
