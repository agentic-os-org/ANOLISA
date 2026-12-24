//! Project independently admitted identity and application-reported event facts.

use crate::Error;
use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

/// Origin of an identity assertion, independent of its scope.
#[derive(Clone, Copy, Debug, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Provenance {
    /// Asserted by the trusted configuration owner or managed launcher.
    PlatformConfirmed,
    /// Corroborated against the current operating-system peer identity.
    PeerVerified,
    /// Supplied by a framework or application at its semantic boundary.
    ApplicationReported,
    /// No evidence is available for this identity.
    Unknown,
}

/// A verified root process in the Service's Linux procfs view.
#[derive(Debug, Serialize)]
pub struct LinuxProcess {
    /// Process ID in this view.
    pub pid: u32,
    /// Field 22 of the process stat record, in clock ticks since boot.
    pub start_ticks: u64,
    /// Target's PID namespace link.
    pub pid_namespace: String,
    /// Kernel boot UUID.
    pub boot_id: String,
}

impl LinuxProcess {
    /// Attach the source of the root instance association to this reference.
    pub fn managed_target(&self, provenance: Provenance) -> Value {
        json!({"kind": "linux_process", "reference": self, "provenance": provenance})
    }
}

/// Instance and task context established by the trusted Host's runtime.
#[derive(Clone, Debug)]
pub struct IdentityContext {
    /// Root Agent instance, shared by its child task scopes.
    pub instance_id: String,
    /// Opaque identifier of the verified process generation, if known.
    pub startup_generation: Option<String>,
    /// Source of the instance association.
    pub provenance: Provenance,
    /// Service-assigned task scope, when the event runs in a child scope.
    pub task_id: Option<String>,
}

fn project(
    event: &Value,
    revision: &Value,
    context: Option<&IdentityContext>,
    process: Option<&LinuxProcess>,
) -> Value {
    let agent = &event["agent"];
    let event_instance = agent["instance_id"].as_str();
    let instance = context
        .map(|ctx| ctx.instance_id.as_str())
        .or(event_instance);
    let startup = context.and_then(|ctx| ctx.startup_generation.as_deref());
    let task = context.and_then(|ctx| ctx.task_id.as_deref());
    let native_session = event["session_id"].as_str();
    let session_generation = native_session.and_then(|session| {
        let context = context?;
        Some(digest(&json!([context.instance_id, startup, session])))
    });
    let invocation = invocation(event, task);
    json!({
        "configuration": {
            "config_revision": revision,
            "deployment_id": null,
            "provenance": if context.is_some() {
                Provenance::PlatformConfirmed
            } else {
                Provenance::Unknown
            },
        },
        "instance": {
            "target": agent["binding_id"],
            "instance_id": instance,
            "startup_generation": startup,
            "managed_target": context.zip(process).map(|(ctx, p)| p.managed_target(ctx.provenance)),
            "provenance": context.map_or(reported(instance.is_some()), |ctx| ctx.provenance),
        },
        "session": {
            "instance_id": instance.filter(|_| native_session.is_some()),
            "native_session_id": native_session,
            "binding_generation": session_generation,
            "provenance": reported(native_session.is_some()),
        },
        "invocation": invocation,
    })
}

fn invocation(event: &Value, task_id: Option<&str>) -> Value {
    let tool = &event["tool"];
    let call_id = tool["call_id"].as_str();
    let tool_name = tool["name"].as_str();
    let input_digest = tool.get("input").map(digest);
    let input_digest = input_digest.or_else(|| event.get("input").map(digest));
    json!({
        "task_id": task_id,
        "call_id": call_id,
        "tool_name": tool_name,
        "input_sha256": input_digest,
        "provenance": reported(call_id.is_some() || tool_name.is_some() || input_digest.is_some()),
    })
}

fn reported(present: bool) -> Provenance {
    if present {
        Provenance::ApplicationReported
    } else {
        Provenance::Unknown
    }
}

fn digest(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string().as_bytes()))
}

pub(crate) fn complete_local(
    request: &mut Value,
    context: Option<&IdentityContext>,
    process: Option<&LinuxProcess>,
) {
    if request["method"] == "invoke" && request.get("identity").is_none() {
        request["identity"] = project(
            &request["event"],
            &request["config_revision"],
            context,
            process,
        );
    }
}

pub(crate) fn check(request: &Value) -> Result<(), Error> {
    let identity = &request["identity"];
    let instance = &identity["instance"];
    let session = &identity["session"];
    let target = &instance["managed_target"];
    if target["reference"].is_object()
        && (target["provenance"] != instance["provenance"]
            || instance["instance_id"].is_null()
            || instance["startup_generation"].is_null())
    {
        return Err(Error::Invalid("process identity mismatch"));
    }
    if identity["configuration"]["config_revision"] != request["config_revision"]
        || (session["native_session_id"].is_null() && !session["instance_id"].is_null())
        || (!session["native_session_id"].is_null()
            && session["instance_id"] != instance["instance_id"])
    {
        return Err(Error::Invalid("invocation identity mismatch"));
    }
    if request["method"] == "invoke" {
        let event = &request["event"];
        let task = identity["invocation"]["task_id"].as_str();
        let scope = task.or_else(|| instance["instance_id"].as_str());
        if instance["target"] != event["agent"]["binding_id"]
            || scope != event["agent"]["instance_id"].as_str()
            || session["native_session_id"] != event["session_id"]
            || identity["invocation"] != invocation(event, task)
        {
            return Err(Error::Invalid("invocation identity mismatch"));
        }
    } else {
        let scope = identity["invocation"]["task_id"]
            .as_str()
            .or_else(|| instance["instance_id"].as_str());
        if scope != request["binding"]["instance_id"].as_str() {
            return Err(Error::Invalid("obligation identity mismatch"));
        }
    }
    Ok(())
}
