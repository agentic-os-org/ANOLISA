//! Snapshot the exact profile documents used for offline and runtime admission.

use crate::admission::AdmissionError;
use aw_config::{instrumentation::ToolBoundary, Configuration};
use aw_contracts::hook_plan::{is_application_tool, ApplicationTools};
use aw_contracts::instrumentation::{builtin, validate_set, InstrumentationProfile, Origin};
use aw_contracts::{deployment::InstrumentationBinding, source::SourceCapability};
use rustix::fs::{open, openat, Mode, OFlags};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Read,
    os::unix::fs::MetadataExt,
    path::{Component, Path},
};

const MAX_BYTES: u64 = 1024 * 1024;

/// One target's exact SDK payload and the Hook ceiling derived from it.
pub struct Profiles {
    documents: BTreeMap<String, String>,
    has_custom: bool,
    application_tools: ApplicationTools,
    projection: Option<(SourceCapability, InstrumentationBinding)>,
}

impl Profiles {
    /// Opens only explicitly pinned inputs for the selected target.
    ///
    /// # Errors
    /// Rejects unsafe files, digest or provenance mismatches, and incompatible profile sets.
    pub fn load(config: &Configuration, target: &str) -> Result<Self, AdmissionError> {
        let agent = config.as_value()["spec"]["agents"]
            .get(target)
            .ok_or(AdmissionError::Rejected("unknown configured Agent target"))?;
        let mut contracts = aw_config::instrumentation::profiles(target, agent)?;
        let mut documents = BTreeMap::new();
        let mut digests = BTreeMap::new();
        for profile in &contracts {
            let bytes = profile
                .to_canonical_bytes()
                .map_err(|_| AdmissionError::Rejected("invalid builtin profile"))?;
            digests.insert(
                profile.id().to_owned(),
                format!("{:x}", Sha256::digest(&bytes)),
            );
            documents.insert(
                profile.id().to_owned(),
                String::from_utf8(bytes)
                    .map_err(|_| AdmissionError::Rejected("invalid builtin profile encoding"))?,
            );
        }
        let mut custom = Vec::new();
        for file in agent["sdk"]["profile_files"]
            .as_array()
            .into_iter()
            .flatten()
        {
            let path = file["path"]
                .as_str()
                .ok_or(AdmissionError::Rejected("missing profile file path"))?;
            let document = read_private(Path::new(path))?;
            let digest = format!("{:x}", Sha256::digest(&document));
            if file["sha256"] != digest {
                return Err(AdmissionError::Rejected("source_profile_binding_mismatch"));
            }
            let profile = InstrumentationProfile::parse(&document)
                .map_err(|_| AdmissionError::Rejected("invalid custom instrumentation profile"))?;
            if profile.origin() != Origin::Custom
                || builtin::contains(profile.id()).map_err(AdmissionError::Rejected)?
            {
                return Err(AdmissionError::Rejected(
                    "custom profile origin or ID conflicts with builtin catalogue",
                ));
            }
            let document = String::from_utf8(document)
                .map_err(|_| AdmissionError::Rejected("invalid custom profile encoding"))?;
            digests.insert(profile.id().to_owned(), digest);
            documents.insert(profile.id().to_owned(), document);
            custom.push(profile);
        }
        if !custom.is_empty() {
            contracts.extend(&custom);
            contracts.sort_by_key(|profile| profile.id());
            validate_set(&contracts).map_err(AdmissionError::Rejected)?;
        }
        let adapter = agent["adapter"]
            .as_str()
            .ok_or(AdmissionError::Rejected("missing adapter"))?;
        let mut application_tools = ApplicationTools::new();
        let boundary = ToolBoundary::for_adapter(adapter)?;
        if boundary.is_native() {
            for profile in &custom {
                boundary
                    .validate_custom(profile)
                    .map_err(AdmissionError::Rejected)?;
                bind_tools(&mut application_tools, profile, adapter)?;
            }
        }
        let source = super::source(&contracts, adapter)
            .map_err(|_| AdmissionError::Rejected("invalid instrumentation capability"))?;
        let projection = source.map(|source| {
            let binding = super::bind_digests(contracts[0].runtime(), digests, &source);
            (source, binding)
        });
        Ok(Self {
            documents,
            application_tools,
            has_custom: !custom.is_empty(),
            projection,
        })
    }

    pub(crate) fn is_hybrid(&self) -> bool {
        !self.application_tools.is_empty()
    }

    pub(crate) fn application_tools(&self) -> &ApplicationTools {
        &self.application_tools
    }

    /// The shared Hook ceiling for the configured Adapter.
    pub fn source(&self) -> Option<&SourceCapability> {
        self.projection.as_ref().map(|(source, _)| source)
    }

    pub(crate) fn binding(&self) -> Option<&InstrumentationBinding> {
        self.projection.as_ref().map(|(_, binding)| binding)
    }

    /// Require the entire deployed set when any target comes from a custom file.
    pub fn registration_digests(&self) -> Option<&BTreeMap<String, String>> {
        self.binding()
            .filter(|_| self.has_custom)
            .map(|binding| &binding.profiles)
    }

    /// Exact UTF-8 documents bound by the deployment descriptor.
    pub fn documents(&self) -> &BTreeMap<String, String> {
        &self.documents
    }

    /// Whether this target uses ordinary startup without instrumentation.
    pub fn is_empty(&self) -> bool {
        self.documents.is_empty()
    }
}

// A dynamic tool name cannot prove disjoint ownership at admission time.
fn bind_tools(
    tools: &mut ApplicationTools,
    profile: &InstrumentationProfile,
    adapter: &str,
) -> Result<(), AdmissionError> {
    use AdmissionError::Rejected;
    if profile.id() == adapter {
        return Err(Rejected("custom source conflicts with native adapter"));
    }
    for (target, single) in profile.per_target() {
        let source = super::source(&[&single], adapter)
            .map_err(|_| Rejected("invalid application tool capability"))?
            .ok_or(Rejected("invalid application tool profile"))?;
        let name = target
            .field("tool_name")
            .and_then(|f| f.const_value())
            .filter(|name| is_application_tool(name))
            .ok_or(Rejected(
                "native targets require a constant app.<name> tool",
            ))?;
        // validate_set already makes each target a distinct function. The plan
        // dispatches by name, so a name must identify one target across phases.
        if tools.values().any(|owners| owners.contains_key(name)) {
            return Err(Rejected("duplicate application tool name across functions"));
        }
        for event in target.hooks().keys() {
            let hook = source
                .hook(event)
                .filter(|hook| {
                    matches!(event.as_str(), "tool.before" | "tool.after")
                        && hook.mode == aw_contracts::source::HookAuthority::Control
                })
                .ok_or(Rejected("application tools require explicit tool control"))?;
            let owner = crate::resolver::to_selected(&source, hook, true);
            tools
                .entry(event.clone())
                .or_default()
                .insert(name.into(), owner);
        }
    }
    Ok(())
}

fn read_private(path: &Path) -> Result<Vec<u8>, AdmissionError> {
    let invalid = || AdmissionError::Rejected("invalid private instrumentation profile file");
    let mut parts = path.components();
    if parts.next() != Some(Component::RootDir) {
        return Err(invalid());
    }
    let Some(Component::Normal(name)) = parts.next_back() else {
        return Err(invalid());
    };
    let directories = OFlags::PATH | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let mut directory = open("/", directories, Mode::empty()).map_err(|_| invalid())?;
    for part in parts {
        let Component::Normal(parent) = part else {
            return Err(invalid());
        };
        directory = openat(directory, parent, directories, Mode::empty()).map_err(|_| invalid())?;
    }
    let fd = openat(
        directory,
        name,
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )
    .map_err(|_| invalid())?;
    let file = File::from(fd);
    let metadata = file.metadata().map_err(|_| invalid())?;
    if !metadata.is_file()
        || metadata.uid() != rustix::process::geteuid().as_raw()
        || !matches!(metadata.mode() & 0o7777, 0o400 | 0o600)
        || metadata.len() > MAX_BYTES
    {
        return Err(invalid());
    }
    let mut bytes = Vec::new();
    (&file)
        .take(MAX_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| invalid())?;
    let after = file.metadata().map_err(|_| invalid())?;
    if bytes.len() as u64 != metadata.len()
        || (metadata.ctime(), metadata.ctime_nsec()) != (after.ctime(), after.ctime_nsec())
    {
        return Err(invalid());
    }
    Ok(bytes)
}
