//! Validate configuration and policy scope with the public human or JSON report.

use crate::configuration::{self, Binding};
use crate::output::{Outcome, ValidationError};
use aw_service::launch_service::config_revision;
use std::fs::File;
use std::io::{self, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

// Read one extra byte so the caller can report an oversized document.
fn read_document(path: &Path, kind: &str) -> io::Result<Vec<u8>> {
    // A FIFO can block on open before we can check the file descriptor.
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::other(format!("{kind} must be a regular file")));
    }
    let mut bytes = Vec::new();
    file.take(aw_config::MAX_DOCUMENT_BYTES as u64 + 1)
        .read_to_end(&mut bytes)?;
    Ok(bytes)
}

fn read_binding(path: &Path) -> crate::cli::Result<Vec<u8>> {
    let bytes = read_document(path, "deployment binding")?;
    if bytes.len() > aw_config::MAX_DOCUMENT_BYTES {
        return Err("file exceeds byte limit".into());
    }
    Ok(bytes)
}

fn read(path: &Path, input: Option<&'static str>) -> Result<Vec<u8>, ValidationError> {
    read_document(path, "configuration").map_err(|source| ValidationError::Io { source, input })
}

fn validate(options: &super::Validate) -> Result<Outcome, ValidationError> {
    let configuration = |source| ValidationError::Configuration {
        source,
        input: None,
    };
    let validator = aw_config::Validator::new().map_err(configuration)?;
    let candidate_path = Path::new(&options.config);
    let candidate_input = options.against.as_ref().map(|_| "candidate");
    let candidate_bytes = read(candidate_path, candidate_input)?;
    let candidate_value = aw_config::parse_value(&candidate_bytes).map_err(|source| {
        ValidationError::Configuration {
            source,
            input: candidate_input,
        }
    })?;
    if candidate_value["apiVersion"] == "aw/v1alpha2"
        && options.binding.is_none()
        && options.against.is_none()
        && aw_config::default_binding(candidate_path)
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
    let load = |path, bytes, binding, input| -> Result<_, ValidationError> {
        let loaded = configuration::expand(path, bytes, binding, read_binding)
            .map_err(|source| ValidationError::Deployment { source, input })?;
        let revision = config_revision(&loaded.bytes);
        let parsed = validator
            .parse(&loaded.bytes)
            .map_err(|source| ValidationError::Configuration { source, input })?;
        Ok((parsed, revision, loaded))
    };
    let (candidate, revision, loaded) = load(
        candidate_path,
        candidate_bytes,
        Binding::Selectable(options.binding.as_deref().map(Path::new)),
        candidate_input,
    )?;
    let baseline_config_revision = if let Some(path) = &options.against {
        let path = Path::new(path);
        let input = Some("baseline");
        let (baseline, baseline_revision, _) =
            load(path, read(path, input)?, Binding::Baseline, input)?;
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
