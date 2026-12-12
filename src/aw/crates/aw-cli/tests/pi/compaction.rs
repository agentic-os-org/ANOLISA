//! Exercise a full callback and Provider chain on a synthetic Pi session.

use super::{launch, setup, Fixture, Service};
use serde_json::{json, Value};
use std::fs;

#[test]
fn only_the_projected_pi_revision_completes_an_attempt() {
    let f = Fixture::new();
    let mut document = setup(&f);
    for package in ["pi-coding-agent", "pi-agent-core"] {
        let path = f.root.join(format!(
            "node_modules/@earendil-works/{package}/package.json"
        ));
        let mut metadata: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        metadata["version"] = json!("1.3.0");
        fs::write(path, metadata.to_string()).unwrap();
    }
    f.compact_policy(&mut document, true);
    let deployment = f.root.join("aw.deployment.json");
    let mut plan: Value = serde_json::from_slice(&fs::read(&deployment).unwrap()).unwrap();
    for provider in ["record", "fault"] {
        plan["capabilities"][provider]["capabilities"]["save_context"]["bindings"]
            .as_array_mut()
            .unwrap()
            .push(json!({
                "id":"after","event":"compact.after","operation":"compact","effects":["observe"]
            }));
    }
    fs::write(deployment, plan.to_string()).unwrap();
    fs::write(f.root.join("app.mjs"), r#"
import assert from "node:assert/strict";
export function createSession({ sdk }) {
  const session = new sdk.AgentSession();
  session.extensionRunner.hasHandlers = () => false;
  session.extensionRunner.emit = async event => event.type;
  return { session };
}
export async function run(session) {
  const runner = session.extensionRunner;
  const manager = session.sessionManager;
  const done = { type: "session_compact", reason: "manual", compactionEntry: { id: "old", summary: "same" } };
  const leaf = { type: "compaction", id: "new", parentId: "old", summary: "same" };
  let count = 1;
  let projected = "old";
  manager.getEntryCount = () => count;
  manager.getLeafId = () => "old";
  manager.getLeafEntry = () => leaf;
  manager.buildSessionProjection = () => ({ entries: [
    { sourceEntry: { id: projected }, messages: [{ role: "compactionSummary", summary: "same" }] },
  ] });
  assert(runner.hasHandlers("session_compact_failed"));
  await runner.emit(done);
  for (const id of ["old", "new"]) {
    await runner.emit({ type: "session_before_compact", reason: "manual" });
    count++;
    projected = id;
    assert.equal(await runner.emit(done), "session_compact");
    await runner.emit(done);
  }
  console.log(JSON.stringify({ projected }));
}
"#).unwrap();
    let service = Service::start(&f, &document);
    assert_eq!(f.successful(launch(&f)), json!({"projected":"new"}));
    let events = f.compact_events();
    let commits: Vec<_> = events
        .iter()
        .filter(|e| e["name"] == "compact.after")
        .collect();
    assert_eq!(events.len(), 6, "{events:?}");
    assert_eq!(commits.len(), 2);
    assert_eq!(commits[0], commits[1]);
    let commit = commits[0];
    assert_eq!(commit["compaction"]["context_revision"], "new");
    assert_eq!(commit["native"], json!({}));
    assert!(commit.get("compaction_context").is_none());
    assert_eq!(
        events
            .iter()
            .filter(|event| event["name"] == "compact.before"
                && event["compaction"]["id"] == commit["compaction"]["id"])
            .count(),
        2
    );
    service.released(&f);
}
