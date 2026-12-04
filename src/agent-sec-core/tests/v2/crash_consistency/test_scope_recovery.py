"""Accepted assignments recover autonomously, including lost target processes."""

from tests.v2.crash_consistency.conftest import until


def test_scope_recovers_discovery_and_preserves_binding_across_two_crashes(recovery):
    recovery.restart()
    policy = recovery.policy()
    scope = recovery.assignment(policy)
    assert recovery.daemon.request("binding", "list")["total"] == 0
    updated = recovery.daemon.request(
        "policy",
        "update",
        "--policy-id",
        policy["policyId"],
        "--name",
        "updated",
        "--file",
        str(recovery.directory / "policy.cedar"),
    )
    assert updated["revision"] == 2
    recovery.crash()
    recovery.spawn()
    recovery.restart()
    binding = recovery.ready(1)[0]
    assert binding["spec"]["policy"]["policyId"] == policy["policyId"]
    assert binding["spec"]["policy"]["revision"] == updated["revision"]
    assert recovery.assignment(updated)["scopeId"] == scope["scopeId"]
    assert len(recovery.remote.posts()) == 1
    recovery.crash()
    recovery.restart()
    assert recovery.ready(1) == [binding]
    assert len(recovery.remote.posts()) == 1, "READY was reapplied after restart"
    recovery.withdraw(updated)
    recovery.clean()


def test_process_exit_during_crash_cleans_binding_and_rematches_only_new_instances(
    recovery,
):
    gate = recovery.remote.pause("health")
    recovery.restart()
    target = recovery.spawn()
    policy = recovery.policy()
    scope = recovery.assignment(policy)
    gate.wait()
    scopes, bindings = recovery.saved()
    assert scopes[0][2] is None, "a recurring matcher must not pin a PID"
    assert len(bindings) == 1 and bindings[0][1] == "APPLYING"
    recovery.crash()
    target.terminate()
    target.wait(timeout=5)
    recovery.restart()
    gate.release.set()
    until(
        lambda remaining: recovery.daemon.request("binding", "list", timeout=remaining),
        lambda value: value["total"] == 0,
    )
    restored = recovery.daemon.request("scope", "get", "--scope-id", scope["scopeId"])
    assert restored == scope and restored["status"] == "ACTIVE"
    assert not recovery.remote.posts(), "an exited instance was applied after restart"
    assert not recovery.remote.present()
    successor = recovery.spawn()
    assert recovery.ready(1)[0]["spec"]["scope"]["process"]["pid"] == successor.pid
    recovery.withdraw(policy)
    recovery.clean()
