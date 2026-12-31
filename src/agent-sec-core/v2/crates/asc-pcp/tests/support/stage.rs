//! Expected per-route results for the scripted PEP clients.
pub fn stage(
    route: &str,
    deploy: Option<asc_policy_types::binding::DeployStatus>,
) -> asc_policy_types::binding::DeploymentStatus {
    asc_policy_types::binding::DeploymentStatus {
        route: route.into(),
        translate: Some(asc_policy_types::binding::TranslateStatus::Succeeded),
        deploy,
    }
}
