//! Shared fixtures for native integration unit tests.

use aw_core::admission::{AdmittedStep, StepExecution};
use serde_json::Value;
use std::{
    fs,
    path::{Path, PathBuf},
};

pub(crate) fn target_tempdir(name: &str) -> tempfile::TempDir {
    let parent = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../target")
        .join(name);
    fs::create_dir_all(&parent).unwrap();
    tempfile::tempdir_in(parent).unwrap()
}

pub(crate) struct Artifacts(pub(crate) PathBuf);

impl Artifacts {
    pub(crate) fn create(path: PathBuf) -> Self {
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    pub(crate) fn json(&self, name: &str) -> Value {
        serde_json::from_slice(&fs::read(self.0.join(name)).unwrap()).unwrap()
    }
}

impl crate::LaunchFiles for Artifacts {
    fn directory(&self) -> &std::path::Path {
        &self.0
    }
}

impl Drop for Artifacts {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

pub(crate) fn recording_step(event: &str, id: &str, provider: &str, effect: &str) -> AdmittedStep {
    AdmittedStep {
        assurance: None,
        post_permission: false,
        event: event.into(),
        step_id: id.into(),
        provider: provider.into(),
        event_tools: vec!["*".into()],
        step_tools: vec!["*".into()],
        on_error: "report".into(),
        execution: StepExecution::Provider {
            operation: "record".into(),
            effects: vec![effect.into()],
        },
    }
}

pub(crate) fn replacement_steps() -> [AdmittedStep; 2] {
    [
        recording_step("tool.after", "observe", "fixture", "observe"),
        recording_step("tool.after", "compress", "fixture", "replace_result"),
    ]
}

pub(crate) fn replacement_steps_with_native() -> [AdmittedStep; 3] {
    [
        recording_step("tool.after", "observe", "observe", "observe"),
        AdmittedStep {
            execution: StepExecution::Native,
            ..recording_step("tool.after", "user", "user", "observe")
        },
        recording_step("tool.after", "compress", "compress", "replace_result"),
    ]
}

pub(crate) fn minimal_document() -> Value {
    aw_config::Validator::new()
        .unwrap()
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone()
}

pub(crate) fn final_gate_document(adapter: &str, steps: Value) -> Value {
    use serde_json::json;
    let mut document = minimal_document();
    document["spec"]["agents"] = json!({"sdk":{"adapter":adapter,"argv":["/bin/true"]}});
    document["spec"]["providers"] = json!({"policy":{
        "protocol":"aw-provider/v1alpha2","config":{},"timeout_ms":1000,"max_output_bytes":4096,
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]}
    }});
    document["spec"]["events"] =
        json!({"security.violation":{"enabled":true,"required":false,"steps":steps}});
    document
}

pub(crate) fn final_gate_step(mode: &str, on_error: &str) -> serde_json::Value {
    serde_json::json!({
        "id":"check","provider":"policy","operation":"check","mode":mode,
        "effects":["observe","block"],"on_error":on_error
    })
}

pub(crate) fn skill_step(adapter: &str) -> AdmittedStep {
    AdmittedStep {
        assurance: None,
        post_permission: false,
        event: "tool.before".into(),
        step_id: "skill".into(),
        provider: "security".into(),
        event_tools: vec!["*".into()],
        step_tools: vec![format!("native:{adapter}:Skill")],
        on_error: "block".into(),
        execution: StepExecution::Provider {
            operation: "check_skill".into(),
            effects: vec!["observe".into(), "block".into()],
        },
    }
}
