"""Regression tests for sed in-place flag classification (GH-3740).

``sed --in-place`` is the GNU long form of ``sed -i``; both must leave the
read-only shortcut and classify the same way their short spellings do.
"""

import pytest
from agent_sec_cli.sandbox.classify_command import CommandClassifier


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
    # Suffixed spellings are not read-only; because the dangerous rule matches
    # flags exactly, they fall through to the default sandbox tier, exactly like
    # the short form (a pre-existing nuance documented in GH-3740).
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
    ],
)
def test_plain_sed_stays_safe(classifier: CommandClassifier, command: str) -> None:
    assert classifier.classify(command)["decision"] == "safe"
