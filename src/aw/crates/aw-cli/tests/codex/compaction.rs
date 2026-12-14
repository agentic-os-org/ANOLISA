//! Admission against an existing Codex installation without PreCompact.

use super::*;

#[test]
fn optional_pre_compact_only_checks_inventory_on_supported_entrypoints() {
    let f = Fixture::new();
    let mut doc = setup(&f);
    // The existing installation predates PreCompact.
    install(&f);
    f.compact_observers(&mut doc);
    f.save(&doc);
    let service = Service::start(&f, &doc);

    let mut tui = command(&f, "run");
    tui.env("FAKE_CODEX_VERSION", "0.166.0");
    let output = f.run(tui);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(f.root.join("codex-started").exists());
    assert!(!f.root.join("codex-probe-args").exists());
    assert!(f.compact_events().is_empty());
    service.released(&f);

    let mut exec = command(&f, "run");
    exec.args(["--", "exec", "--ephemeral"]);
    let output = f.run(exec);
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr)
        .contains("Codex compact.before requires exactly one installed AW hook"));
}

#[test]
fn required_pre_compact_rejects_an_unsupported_tui() {
    let f = Fixture::new();
    let mut doc = setup(&f);
    install(&f);
    doc["spec"]["events"] = json!({"compact.before":{"enabled":true,"required":true,
        "steps":[{"id":"before","provider":"policy","operation":"compact",
                  "effects":["observe"],"on_error":"report"}]}});
    f.save(&doc);
    let service = Service::start(&f, &doc);
    let output = f.run(command(&f, "run"));
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr)
        .contains("Codex compact.before requires exactly one installed AW hook"));
    assert!(!f.root.join("codex-started").exists());
    assert_eq!(service.status()["bindings"], 0);
}
