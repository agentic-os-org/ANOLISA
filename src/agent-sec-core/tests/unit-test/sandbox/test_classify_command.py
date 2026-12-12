"""Regression tests for sed in-place flag classification (GH-3740).

``sed --in-place`` is the GNU long form of ``sed -i``; both must leave the
read-only shortcut and classify the same way their short spellings do. Option
parsing must respect sed's getopt boundaries: values of ``-e``/``-f``/``-l``
and ``--expression``/``--file``/``--line-length`` are not options, ``--``
ends option parsing only in an option position, and getopt permutes so options
after a script or file are still options. Long options resolve as getopt_long
prefixes over sed's full table, so an abbreviation keeps its argument arity
(GH-3740 review 6111051051, review 6184517551).
"""

import pytest
from agent_sec_cli.sandbox.classify_command import CommandClassifier
from agent_sec_cli.sandbox.sandbox_policy import SandboxPolicyBuilder


@pytest.fixture
def classifier() -> CommandClassifier:
    return CommandClassifier()


@pytest.mark.parametrize(
    "command",
    [
        'sed -i "s/a/b/" f.txt',
        'sed --in-place "s/a/b/" f.txt',
    ],
)
def test_exact_in_place_forms_are_dangerous(
    classifier: CommandClassifier, command: str
) -> None:
    assert classifier.classify(command)["decision"] == "dangerous"


@pytest.mark.parametrize(
    "command",
    [
        'sed -i.bak "s/a/b/" f.txt',
        'sed --in-place=.bak "s/a/b/" f.txt',
    ],
)
def test_suffixed_in_place_forms_land_in_default(
    classifier: CommandClassifier, command: str
) -> None:
    # Suffixed spellings are not read-only; because the exact tier matches only
    # the unsuffixed flag, they fall through to the default sandbox tier, exactly
    # like the short form (a pre-existing nuance documented in GH-3740).
    assert classifier.classify(command)["decision"] == "default"


@pytest.mark.parametrize(
    "command",
    [
        'sed --i "s/a/b/" f.txt',
        'sed --in "s/a/b/" f.txt',
        'sed --in-pl "s/a/b/" f.txt',
        'sed --in=.bak "s/a/b/" f.txt',
        'bash -c "sed --in s/a/b/ f.txt"',
    ],
)
def test_abbreviated_in_place_forms_are_not_safe(
    classifier: CommandClassifier, command: str
) -> None:
    # sed parses --in-place via getopt_long, which accepts any unambiguous
    # prefix, so abbreviated long options must not take the read-only tier.
    assert classifier.classify(command)["decision"] == "default"


@pytest.mark.parametrize(
    "command",
    [
        'sed "s/a/b/" f.txt',
        "sed -n p f.txt",
        "sed -e --in f.txt",
        "sed -e --in-place f.txt",
        "sed --expression --in f.txt",
        "sed -- -i f.txt",
        "sed -n -- -i f.txt",
    ],
)
def test_plain_and_option_value_forms_stay_safe(
    classifier: CommandClassifier, command: str
) -> None:
    # A token that only resembles an abbreviated option is the value of -e/
    # --expression (or a positional after --), so it is not in-place editing.
    assert classifier.classify(command)["decision"] == "safe"


@pytest.mark.parametrize(
    "command",
    [
        'sed -e "s/a/b/" -i f.txt',
        'sed --expression "s/a/b/" --in-place f.txt',
        "sed -e -- -i f.txt",
        "sed -ni p f.txt",
    ],
)
def test_value_bearing_options_do_not_hide_real_in_place(
    classifier: CommandClassifier, command: str
) -> None:
    # The -e/--expression value is skipped, so a later real in-place option is
    # still detected instead of being missed as read-only. A clustered -ni is
    # in-place too.
    assert classifier.classify(command)["decision"] == "dangerous"


@pytest.mark.parametrize(
    "command",
    [
        "sed s/a/b/ -i t.txt",
        "sed s/a/b/ --in-place t.txt",
        "sed -n s/a/b/ t.txt -i",
        'bash -c "sed s/a/b/ -i t.txt"',
    ],
)
def test_in_place_after_positionals_is_dangerous(
    classifier: CommandClassifier, command: str
) -> None:
    # GNU getopt permutes: options are still options after the script or a
    # file operand, so the scan must not stop at the first positional.
    assert classifier.classify(command)["decision"] == "dangerous"


@pytest.mark.parametrize(
    "command",
    [
        "sed --fi -- -i t.txt",
        "sed --l 10 --in-place t.txt",
    ],
)
def test_abbreviated_value_options_do_not_swallow_real_in_place(
    classifier: CommandClassifier, command: str
) -> None:
    # --fi is --file and --l is --line-length, so their value slot is skipped;
    # the in-place option after it is still a real option.
    assert classifier.classify(command)["decision"] == "dangerous"


@pytest.mark.parametrize(
    "command",
    [
        "sed --fi --in-place in.txt",
        "sed --fil --in-place in.txt",
        "sed --ex --in-place f.txt",
        "sed --fi -i f.txt",
    ],
)
def test_abbreviated_value_options_consume_their_value(
    classifier: CommandClassifier, command: str
) -> None:
    # The abbreviated option's next token is its value, even when it looks
    # like an in-place option, so these stay read-only.
    assert classifier.classify(command)["decision"] == "safe"


@pytest.mark.parametrize(
    ("command", "expected_decision", "expected_mode"),
    [
        ('sed "s/a/b/" f.txt', "safe", "read-only"),
        ('sed --in-place "s/a/b/" f.txt', "dangerous", "workspace-write"),
        ('sed --in-place=.bak "s/a/b/" f.txt', "default", "workspace-write"),
        ("sed s/a/b/ -i t.txt", "dangerous", "workspace-write"),
        ("sed --fi -- -i t.txt", "dangerous", "workspace-write"),
        ("sed --fi --in-place in.txt", "safe", "read-only"),
    ],
)
def test_sandbox_mode_matches_classification(
    command: str, expected_decision: str, expected_mode: str
) -> None:
    # Pin the downstream mode chosen by sandbox_policy.py for representative
    # read-only and in-place invocations, not just the classification token.
    classification = CommandClassifier().classify(command)
    policy = SandboxPolicyBuilder.build(classification, "/workspace")
    assert classification["decision"] == expected_decision
    assert policy["sandbox_mode"] == expected_mode
