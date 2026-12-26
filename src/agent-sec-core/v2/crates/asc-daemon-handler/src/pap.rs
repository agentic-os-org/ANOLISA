//! PAP protocol adapter invoked by the daemon dispatcher.

use std::sync::Arc;

use asc_daemon_core::{PolicyAdministration, PolicyAdministrationError, Principal, ResourcePage};
use asc_daemon_protocol::method::{BindingMethod, PapMethod, PolicyMethod, ScopeMethod};
use asc_daemon_protocol::{
    CreatePolicyParams, DaemonResponse, ListParams, ListResult, MAX_DAEMON_ERROR_MESSAGE_BYTES,
    RequestId, ResourceParams, RevisionParams, UpdatePolicyParams, error_code, next_list_offset,
};

const INVALID_PARAMETER_MESSAGE: &str = "request parameters are invalid";

/// PAP-specific protocol adapter with repository/compiler types erased.
pub(super) struct PapHandler {
    application: Arc<dyn PolicyAdministration>,
}

impl PapHandler {
    pub(super) fn new(application: impl PolicyAdministration + 'static) -> Self {
        Self {
            application: Arc::new(application),
        }
    }

    pub(super) fn handle(
        &self,
        request_id: RequestId,
        principal: &Principal,
        method: PapMethod,
        params: serde_json::Value,
    ) -> DaemonResponse {
        Self::respond(
            request_id,
            dispatch(method, params, self.application.as_ref(), principal),
        )
    }

    pub(super) fn snapshot(
        &self,
        request_id: RequestId,
        principal: &Principal,
        params: &serde_json::Value,
    ) -> DaemonResponse {
        let result = if params == &serde_json::json!({}) {
            self.application
                .authorization_snapshot(principal)
                .map_err(PapDispatchError::Application)
                .and_then(encode)
        } else {
            Err(PapDispatchError::BadRequest(
                INVALID_PARAMETER_MESSAGE.into(),
            ))
        };
        Self::respond(request_id, result)
    }

    fn respond(
        request_id: RequestId,
        result: Result<serde_json::Value, PapDispatchError>,
    ) -> DaemonResponse {
        match result {
            // TODO(policy-response-bounds): full PreparedPolicy and BindingView results can exceed
            // the transport response limit after a mutation has committed. Before a durable
            // Repository is exposed, bound public result shapes and verify every mutation result
            // against the response budget before commit.
            Ok(result) => DaemonResponse::success(request_id, result),
            Err(PapDispatchError::BadRequest(message)) => {
                DaemonResponse::error(request_id, error_code::INVALID_REQUEST, &message)
            }
            Err(PapDispatchError::Application(error)) => {
                let (code, message) = project_application_error(&error);
                DaemonResponse::error(request_id, code, &message)
            }
            Err(PapDispatchError::Projection) => DaemonResponse::error(
                request_id,
                error_code::INTERNAL,
                "policy state could not be encoded",
            ),
        }
    }
}

fn dispatch(
    method: PapMethod,
    params: serde_json::Value,
    application: &dyn PolicyAdministration,
    principal: &Principal,
) -> Result<serde_json::Value, PapDispatchError> {
    match method {
        PapMethod::Policy(method) => dispatch_policy(method, params, application, principal),
        PapMethod::Scope(method) => dispatch_scope(method, params, application, principal),
        PapMethod::Binding(method) => dispatch_binding(method, params, application, principal),
    }
}

fn dispatch_policy(
    method: PolicyMethod,
    params: serde_json::Value,
    application: &dyn PolicyAdministration,
    principal: &Principal,
) -> Result<serde_json::Value, PapDispatchError> {
    match method {
        PolicyMethod::Create => {
            let input: CreatePolicyParams = decode(params)?;
            encode(application.create_policy(principal, &input.policy_name, &input.template)?)
        }
        PolicyMethod::Update => {
            let input: UpdatePolicyParams = decode(params)?;
            encode(application.update_policy(
                principal,
                &input.policy_id,
                &input.policy_name,
                &input.template,
            )?)
        }
        PolicyMethod::Get => {
            let input: RevisionParams = decode(params)?;
            encode(application.get_policy(principal, &input.id, input.revision)?)
        }
        PolicyMethod::List => {
            let input: ListParams = decode(params)?;
            encode_page(
                input.offset,
                application.list_policies(principal, input.limit, input.offset)?,
            )
        }
        PolicyMethod::Delete => {
            let input: RevisionParams = decode(params)?;
            encode(application.delete_policy_revision(principal, &input.id, input.revision)?)
        }
    }
}

fn dispatch_scope(
    method: ScopeMethod,
    params: serde_json::Value,
    application: &dyn PolicyAdministration,
    principal: &Principal,
) -> Result<serde_json::Value, PapDispatchError> {
    match method {
        ScopeMethod::Get => {
            let input: ResourceParams = decode(params)?;
            encode(application.get_scope(principal, &input.id)?)
        }
        ScopeMethod::List => {
            let input: ListParams = decode(params)?;
            encode_page(
                input.offset,
                application.list_scopes(principal, input.limit, input.offset)?,
            )
        }
    }
}

fn dispatch_binding(
    method: BindingMethod,
    params: serde_json::Value,
    application: &dyn PolicyAdministration,
    principal: &Principal,
) -> Result<serde_json::Value, PapDispatchError> {
    match method {
        BindingMethod::Get => {
            let input: ResourceParams = decode(params)?;
            encode(application.get_binding(principal, &input.id)?)
        }
        BindingMethod::List => {
            let input: ListParams = decode(params)?;
            encode_page(
                input.offset,
                application.list_bindings(principal, input.limit, input.offset)?,
            )
        }
    }
}

fn decode<T: serde::de::DeserializeOwned>(
    params: serde_json::Value,
) -> Result<T, PapDispatchError> {
    serde_json::from_value(params)
        .map_err(|error| PapDispatchError::BadRequest(bounded_parameter_error(&error)))
}

fn bounded_parameter_error(error: &serde_json::Error) -> String {
    let message = error.to_string();
    if message.len() > MAX_DAEMON_ERROR_MESSAGE_BYTES {
        INVALID_PARAMETER_MESSAGE.to_owned()
    } else {
        message
    }
}

fn encode<T: serde::Serialize>(value: T) -> Result<serde_json::Value, PapDispatchError> {
    serde_json::to_value(value).map_err(|_| PapDispatchError::Projection)
}

fn encode_page<T: serde::Serialize>(
    offset: u32,
    page: ResourcePage<T>,
) -> Result<serde_json::Value, PapDispatchError> {
    let next_offset = next_list_offset(offset, page.items.len(), page.total);
    encode(ListResult {
        items: page.items,
        total: page.total,
        next_offset,
    })
}

#[derive(Debug)]
enum PapDispatchError {
    BadRequest(String),
    Application(PolicyAdministrationError),
    Projection,
}

impl From<PolicyAdministrationError> for PapDispatchError {
    fn from(value: PolicyAdministrationError) -> Self {
        Self::Application(value)
    }
}

fn project_application_error(error: &PolicyAdministrationError) -> (&'static str, String) {
    let code = match error {
        PolicyAdministrationError::Unavailable => error_code::UNAVAILABLE,
        PolicyAdministrationError::Forbidden => error_code::PERMISSION_DENIED,
        PolicyAdministrationError::InvalidArgument(_) => error_code::INVALID_ARGUMENT,
        PolicyAdministrationError::Conflict | PolicyAdministrationError::OperationInProgress => {
            error_code::CONFLICT
        }
        PolicyAdministrationError::NotFound(_) => error_code::NOT_FOUND,
        PolicyAdministrationError::ResourceExhausted => error_code::RESOURCE_EXHAUSTED,
        PolicyAdministrationError::Internal
        | PolicyAdministrationError::SchedulingRejected { .. } => error_code::INTERNAL,
    };
    (code, error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parameter_errors_are_specific_but_do_not_reflect_oversized_input() {
        let invalid_limit = decode::<ListParams>(serde_json::json!({"limit": 0}));
        let Err(PapDispatchError::BadRequest(message)) = invalid_limit else {
            panic!("an invalid pagination limit must fail parameter decoding");
        };
        assert_eq!(message, "limit must be between 1 and 1000");

        let long_field = "x".repeat(MAX_DAEMON_ERROR_MESSAGE_BYTES * 2);
        let mut params = serde_json::Map::new();
        params.insert(long_field, serde_json::Value::Null);
        let oversized = decode::<ListParams>(serde_json::Value::Object(params));
        let Err(PapDispatchError::BadRequest(message)) = oversized else {
            panic!("an unknown parameter must fail decoding");
        };
        assert_eq!(message, INVALID_PARAMETER_MESSAGE);
    }

    #[test]
    fn application_error_projection_is_complete_and_sanitized() {
        assert_eq!(
            project_application_error(&PolicyAdministrationError::Unavailable),
            (
                error_code::UNAVAILABLE,
                "reconciliation runtime is unavailable".to_owned()
            )
        );
        assert_eq!(
            project_application_error(&PolicyAdministrationError::Forbidden),
            (
                error_code::PERMISSION_DENIED,
                "principal is not authorized to administer policy".to_owned()
            )
        );
        assert_eq!(
            project_application_error(&PolicyAdministrationError::Internal),
            (
                error_code::INTERNAL,
                "policy state could not be processed".to_owned()
            )
        );
    }
    #[test]
    fn unconfirmed_scheduling_failure_preserves_reason_and_does_not_claim_termination() {
        for reason in [
            asc_daemon_core::EnqueueError::Full,
            asc_daemon_core::EnqueueError::Stopped,
        ] {
            let error = PolicyAdministrationError::SchedulingRejected {
                id: serde_json::from_value(serde_json::json!(
                    "10000000-0000-4000-8000-000000000001"
                ))
                .unwrap(),
                revision: serde_json::from_value(serde_json::json!(1)).unwrap(),
                reason,
            };
            let (code, message) = project_application_error(&error);
            assert_eq!(code, error_code::INTERNAL);
            assert!(message.contains(&reason.to_string()));
            assert!(message.contains("background reconciliation may still run"));
            assert!(!message.contains("request failed"));
        }
    }

    #[test]
    fn encode_page_emits_next_offset_only_when_more_items_remain() {
        let truncated = encode_page(
            0,
            ResourcePage {
                items: vec!["a", "b", "c"],
                total: 5,
            },
        )
        .unwrap();
        assert_eq!(
            truncated,
            serde_json::json!({"items": ["a", "b", "c"], "total": 5, "nextOffset": 3})
        );

        let last = encode_page(
            3,
            ResourcePage {
                items: vec!["d", "e"],
                total: 5,
            },
        )
        .unwrap();
        assert_eq!(last, serde_json::json!({"items": ["d", "e"], "total": 5}));
        assert!(last.get("nextOffset").is_none());

        let empty = encode_page(
            0,
            ResourcePage::<&str> {
                items: vec![],
                total: 5,
            },
        )
        .unwrap();
        assert_eq!(empty, serde_json::json!({"items": [], "total": 5}));
        assert!(empty.get("nextOffset").is_none());
    }
}
