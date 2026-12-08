//! Bridge ACP v1 `session/request_permission` params and results. The caller
//! correlates each JSON-RPC exchange with the authenticated pending AW request.
//! ACP v1 returns the same `selected` result for manual and automatic choices.
//! Production hosts must enable this route only with a trusted client configured
//! to display the full snapshot losslessly and require an authorized user to
//! select an option manually for each request. Otherwise keep the route disabled.

use super::{native_input, ApprovalDecision, ApprovalResponse, VERSION};
use crate::{require, Error, Registry};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;

impl Registry {
    /// Projects the validated AW call to ACP request params for a host UI.
    ///
    /// # Errors
    /// Rejects invalid AW envelopes and invalid native input snapshots.
    pub fn acp_permission_request(&self, request: &Value) -> Result<Value, Error> {
        self.validate("approval-request-v1alpha1", request)?;
        let call = &request["toolCall"];
        let raw_input = native_input(request)?;
        let snapshot = call["rawInputJson"]
            .as_str()
            .ok_or(Error::InvalidDocument)?;
        let mut scope = json!({"cwd": call["cwd"]});
        for (source, field) in [
            (call, "nativeName"),
            (call, "requestedPermissions"),
            (request, "reasonCode"),
            (request, "reason"),
        ] {
            if let Some(value) = source.get(field) {
                scope[field] = value.clone();
            }
        }
        // Serialize scope independently so user-provided labels and multiline reasons
        // stay quoted. Append the input verbatim to preserve its numeric spelling.
        let text = format!("Approval scope\n{scope:#}\n\nTool input (JSON)\n{snapshot}");
        let mut params = json!({
            "sessionId": request["sessionId"],
            "toolCall": {
                "toolCallId": call["toolCallId"],
                "title": call["name"],
                "content": [{"type":"content", "content":{"type":"text", "text":text}}]
            },
            "options": [
                {"optionId":"allow-once", "kind":"allow_once", "name":"Allow once"},
                {"optionId":"reject-once", "kind":"reject_once", "name":"Reject once"}
            ]
        });
        if let Some(cwd) = call["cwd"].as_str() {
            params["toolCall"]["locations"] = json!([{"path": cwd}]);
        }
        params["toolCall"]["rawInput"] = raw_input;
        Ok(params)
    }
}

/// Opaque IDs retained by the Adapter for exactly one native ACP exchange.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SingleUseOptions {
    allow: String,
    reject: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct PermissionOption<'a> {
    option_id: &'a str,
    kind: &'a str,
    #[serde(rename = "name")]
    _name: &'a str,
}

impl SingleUseOptions {
    /// Extracts one allow-once and one reject-once choice in any order.
    /// Persistent choices are withheld. ACP metadata has no decision authority.
    ///
    /// # Errors
    /// Rejects malformed options, duplicate IDs, and missing or ambiguous choices.
    pub fn from_native(options: &[Value]) -> Result<Self, Error> {
        let mut seen = HashSet::new();
        let (mut allow, mut reject) = (None, None);
        for option in options {
            require(option.is_object(), "expected ACP permission option object")?;
            let option =
                PermissionOption::deserialize(option).map_err(|_| Error::InvalidDocument)?;
            require(
                seen.insert(option.option_id),
                "duplicate ACP permission option ID",
            )?;
            let slot = match option.kind {
                "allow_once" => &mut allow,
                "reject_once" => &mut reject,
                "allow_always" | "reject_always" => continue,
                _ => return Err(Error::Invariant("unknown ACP permission option kind")),
            };
            require(
                slot.replace(option.option_id).is_none(),
                "ambiguous ACP single-use option",
            )?;
        }
        Ok(Self {
            allow: allow
                .ok_or(Error::Invariant("missing ACP allow_once option"))?
                .into(),
            reject: reject
                .ok_or(Error::Invariant("missing ACP reject_once option"))?
                .into(),
        })
    }

    /// Converts the decision back to the result expected by the original Agent.
    pub fn response(&self, decision: ApprovalDecision) -> Value {
        let id = match decision {
            ApprovalDecision::AllowOnce => &self.allow,
            ApprovalDecision::RejectOnce => &self.reject,
            ApprovalDecision::Cancelled => return json!({"outcome":{"outcome":"cancelled"}}),
        };
        json!({"outcome":{"outcome":"selected","optionId":id}})
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PermissionResponse<'a> {
    #[serde(borrow)]
    outcome: Outcome<'a>,
    _meta: Option<serde::de::IgnoredAny>,
}

#[derive(Deserialize)]
#[serde(tag = "outcome", rename_all = "snake_case", deny_unknown_fields)]
enum Outcome<'a> {
    Selected {
        #[serde(rename = "optionId")]
        option_id: &'a str,
        _meta: Option<serde::de::IgnoredAny>,
    },
    Cancelled {
        _meta: Option<serde::de::IgnoredAny>,
    },
}

/// Resolves an ACP client's result using the ID and options retained by the host.
///
/// # Errors
/// Rejects malformed results, persistent or ambiguous offers and unoffered IDs.
pub fn resolve_response(
    request_id: &str,
    offered: &[Value],
    response: &Value,
) -> Result<ApprovalResponse, Error> {
    require(
        offered.len() == 2,
        "host must offer exactly two single-use ACP options",
    )?;
    let options = SingleUseOptions::from_native(offered)?;
    require(
        response.is_object(),
        "expected ACP permission response object",
    )?;
    let result = PermissionResponse::deserialize(response).map_err(|_| Error::InvalidDocument)?;
    let decision = match result.outcome {
        Outcome::Cancelled { .. } => ApprovalDecision::Cancelled,
        Outcome::Selected { option_id, .. } if option_id == options.allow => {
            ApprovalDecision::AllowOnce
        }
        Outcome::Selected { option_id, .. } if option_id == options.reject => {
            ApprovalDecision::RejectOnce
        }
        Outcome::Selected { .. } => {
            return Err(Error::Invariant("unoffered ACP permission option"))
        }
    };
    Ok(ApprovalResponse {
        version: VERSION.into(),
        request_id: request_id.into(),
        decision,
    })
}
