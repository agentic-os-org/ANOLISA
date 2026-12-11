from agent_sec_cli.sandbox.classify_command import CommandClassifier


def test_sudo_with_flags_still_blocks_destructive_commands():
    clf = CommandClassifier()
    for cmd in (
        "sudo -E rm -rf /",
        "sudo -u root rm -rf /",
        "sudo -n --user root rm -rf /",
        "sudo -- rm -rf /",
    ):
        res = clf.classify(cmd)
        assert res["decision"] == "destructive", cmd


def test_is_safe_preserves_zsh_in_arguments():
    clf = CommandClassifier()
    res = clf.classify("zsh -c 'echo zsh'")
    assert res["decision"] == "safe"
