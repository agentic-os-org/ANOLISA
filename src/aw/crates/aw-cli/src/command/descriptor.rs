//! Compile bounded deployment hints from the same configuration used by Service.

use aw_adapter::deployment::APPLICATION_HOOKS;
use aw_core::descriptor::{Availability, CompileOptions};
use clap::{builder::PossibleValuesParser, Args};
use std::io::Write;

#[derive(Args, Debug, PartialEq)]
pub(super) struct Options {
    /// Deployment configuration to bind by its exact bytes
    #[arg(long, value_name = "FILE")]
    config: String,
    /// Target name declared in the configuration
    #[arg(long, value_name = "TARGET")]
    agent: String,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<std::path::PathBuf>,
    /// Write the exact expanded JSON snapshot for SDK registration
    #[arg(long, value_name = "ABS_FILE")]
    write_config: Option<std::path::PathBuf>,
    /// Installed SDK integration whose capability ceiling must admit the policy
    #[arg(long, value_parser = PossibleValuesParser::new(aw_adapter::deployment::profile_names()))]
    profile: Option<String>,
}

pub(super) fn run(options: Options) -> crate::cli::Result<crate::cli::Exit> {
    let path = std::path::Path::new(&options.config);
    let bytes = aw_package::config_edit::read_configuration_bytes(path)?;
    let bytes = crate::configuration::from_bytes(path, bytes, options.binding.as_deref())?.bytes;
    let input = aw_core::admission::AdmissionEngine::new()?.load(&bytes, &options.agent)?;
    let profile = options.profile.as_deref();
    let descriptor = if !input.profiles().is_empty() {
        if profile.is_some_and(|name| name != APPLICATION_HOOKS) {
            return Err(
                "configured instrumentation profiles cannot use a native deployment profile".into(),
            );
        }
        crate::cli::profile_launch::compile(input)?.descriptor
    } else {
        let name =
            profile.ok_or("--profile is required for targets without instrumentation profiles")?;
        let requirements = aw_config::requirements::project(input.configuration(), &options.agent)?;
        let input_enabled = requirements
            .iter()
            .any(|event| event.event == "input.submit");
        let profile = aw_adapter::deployment::profile(name, input_enabled)?;
        if profile
            .capabilities
            .events
            .values()
            .flatten()
            .any(|e| e == "ask")
        {
            aw_adapter::select(&profile.capabilities.adapter)?
                .validate_approval_scope(&requirements)?;
        }
        let required = profile.requires_service || requirements.iter().any(|event| event.required);
        let availability = if required {
            Availability::Required
        } else {
            Availability::NativeFallback
        };
        let candidate = input.preflight(profile.capabilities)?;
        if name == APPLICATION_HOOKS {
            crate::cli::profile_launch::compile_for_service(&candidate, availability)?
        } else {
            aw_core::descriptor::from_candidate(
                &candidate,
                availability,
                CompileOptions {
                    session_start_hint: profile.session_start_hint,
                },
                None,
            )?
        }
    };
    if let Some(path) = &options.write_config {
        aw_package::config_edit::write_deployment(path, &bytes)?;
    }
    let mut output = serde_json::to_vec_pretty(&descriptor)?;
    output.push(b'\n');
    std::io::stdout().lock().write_all(&output)?;
    Ok(crate::cli::Exit::Code(0))
}
