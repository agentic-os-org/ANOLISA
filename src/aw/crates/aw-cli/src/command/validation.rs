//! Validate configuration and policy scope with the public human or JSON report.

use crate::output::{Outcome, ValidationError};
use aw_service::launch_service::config_revision;
use std::{fs::File, io::Read, os::unix::fs::OpenOptionsExt, path::Path};

fn read(path: &str, input: Option<&'static str>) -> Result<Vec<u8>, ValidationError> {
    let io = |source| ValidationError::Io { source, input };
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(path)
        .map_err(io)?;
    if !file.metadata().map_err(io)?.is_file() {
        return Err(io(std::io::Error::other(
            "configuration must be a regular file",
        )));
    }
    let mut bytes = Vec::new();
    file.take(aw_config::MAX_DOCUMENT_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(io)?;
    Ok(bytes)
}

fn validate(options: &super::Validate) -> Result<Outcome, ValidationError> {
    let configuration = |source| ValidationError::Configuration {
        source,
        input: None,
    };
    let validator = aw_config::Validator::new().map_err(configuration)?;
    let candidate_path = Path::new(&options.config);
    let candidate_bytes = read(
        &options.config,
        options.against.as_ref().map(|_| "candidate"),
    )?;
    let candidate_input = options.against.as_ref().map(|_| "candidate");
    let candidate_value = aw_config::parse_value(&candidate_bytes).map_err(|source| {
        ValidationError::Configuration {
            source,
            input: candidate_input,
        }
    })?;
    if candidate_value["apiVersion"] == "aw/v1alpha2"
        && options.binding.is_none()
        && options.against.is_none()
        && crate::configuration::default_binding(candidate_path)
            .symlink_metadata()
            .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound)
    {
        let policy = aw_config::ShortPolicy::parse(&candidate_bytes).map_err(configuration)?;
        return Ok(Outcome::ConfigurationChecked {
            schema_only: true,
            policy_update_scope: false,
            candidate_config_revision: None,
            config_revision: policy.source_sha256(),
            baseline_config_revision: None,
            policy_source_sha256: Some(policy.source_sha256()),
            policy_mapping_sha256: None,
            provider_versions: Default::default(),
            projected_out_steps: Vec::new(),
        });
    }
    let load = |path: &str, input| -> Result<_, ValidationError> {
        let bytes = read(path, input)?;
        let loaded = crate::configuration::from_bytes(
            Path::new(path),
            bytes,
            options.binding.as_deref().map(Path::new),
        )
        .map_err(|source| ValidationError::Deployment { source, input })?;
        let revision = config_revision(&loaded.bytes);
        let parsed = validator
            .parse(&loaded.bytes)
            .map_err(|source| ValidationError::Configuration { source, input })?;
        Ok((parsed, revision, loaded))
    };
    let (candidate, revision, loaded) = load(
        &options.config,
        options.against.as_ref().map(|_| "candidate"),
    )?;
    let baseline_config_revision = if let Some(path) = &options.against {
        let (baseline, baseline_revision, _) = load(path, Some("baseline"))?;
        baseline
            .validate_policy_update(&candidate)
            .map_err(configuration)?;
        Some(baseline_revision)
    } else {
        None
    };
    Ok(Outcome::ConfigurationChecked {
        schema_only: false,
        policy_update_scope: options.against.is_some(),
        candidate_config_revision: options.against.as_ref().map(|_| revision.clone()),
        config_revision: revision,
        baseline_config_revision,
        policy_source_sha256: loaded.source_sha256,
        policy_mapping_sha256: loaded.mapping_sha256,
        provider_versions: loaded.provider_versions,
        projected_out_steps: crate::output::projection::collect(&candidate)
            .map_err(ValidationError::Projection)?,
    })
}

pub(super) fn run(options: super::Validate) -> crate::cli::Result<crate::cli::Exit> {
    let result = validate(&options);
    crate::output::complete_validation(options.output, result)
}
