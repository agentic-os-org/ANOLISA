//! Offline edits reuse the same parser and publication boundary as the library.

use crate::output::Outcome;
use aw_package::{config_edit::ConfigurationEditor, Error, Result};
use std::{collections::BTreeMap, fs::File, io::Read, os::unix::fs::OpenOptionsExt, path::Path};

pub(crate) fn execute(action: &str, flags: &BTreeMap<String, String>) -> Result<Option<Outcome>> {
    let required = |name: &str| -> Result<&str> {
        flags
            .get(name)
            .map(String::as_str)
            .ok_or_else(|| Error::Invalid(format!("missing {name}")))
    };
    let path = Path::new(required("--config")?);
    // Validate every action's options before opening any user files.
    match action {
        "native-sources" | "add-native-source" | "remove-native-source" => {
            required("--agent")?;
        }
        "show" => {
            if (flags.contains_key("--provider") && flags.contains_key("--event"))
                || (flags.contains_key("--id") && !flags.contains_key("--event"))
            {
                return Err(Error::Invalid(
                    "select --provider or --event; --id requires --event".into(),
                ));
            }
        }
        "add-provider" | "remove-provider" => {
            required("--name")?;
        }
        "add-event" | "add-hook" | "remove-hook" => {
            required("--event")?;
        }
        _ => {}
    }
    if action.starts_with("add-") {
        required("--definition")?;
    }
    if matches!(action, "remove-hook" | "remove-native-source") {
        required("--id")?;
    }
    if action == "show" {
        let bytes = aw_package::config_edit::read_configuration_bytes(path)?;
        let value =
            aw_config::parse_value(&bytes).map_err(|error| Error::Invalid(error.to_string()))?;
        if flags.contains_key("--agent") || value["apiVersion"] == "aw/v1alpha2" {
            return show_effective(path, bytes, flags);
        }
    }
    let mut editor = ConfigurationEditor::open(path)?;
    match action {
        "native-sources" => {
            let sources = editor.native_sources(required("--agent")?)?;
            println!(
                "{}",
                serde_json::to_string_pretty(&serde_json::json!({
                    "native": "declared_not_loaded", "aw": "not_admitted", "sources": sources
                }))?
            );
            return Ok(None);
        }
        "add-native-source" => {
            editor
                .add_native_source(required("--agent")?, definition(required("--definition")?)?)?;
        }
        "remove-native-source" => {
            editor.remove_native_source(required("--agent")?, required("--id")?)?;
        }
        "show" => {
            let value = if let Some(name) = flags.get("--provider") {
                editor.provider(name)
            } else if let Some(event) = flags.get("--event") {
                if let Some(id) = flags.get("--id") {
                    editor.hook(event, id)
                } else {
                    editor.as_value()["spec"]["events"].get(event)
                }
            } else {
                Some(editor.as_value())
            }
            .ok_or_else(|| Error::Invalid("selected Provider, event or Hook is absent".into()))?;
            println!("{}", serde_json::to_string_pretty(value)?);
            return Ok(None);
        }
        "add-provider" => {
            editor.add_provider(required("--name")?, definition(required("--definition")?)?)?;
        }
        "remove-provider" => {
            editor.remove_provider(required("--name")?)?;
        }
        "add-event" => {
            editor.add_event(required("--event")?, definition(required("--definition")?)?)?;
        }
        "add-hook" => {
            editor.add_hook(required("--event")?, definition(required("--definition")?)?)?;
        }
        "remove-hook" => {
            editor.remove_hook(required("--event")?, required("--id")?)?;
        }
        _ => unreachable!("the typed command selects an existing config action"),
    }
    Ok(Some(Outcome::ConfigurationEdited {
        changed: editor.save()?,
    }))
}

fn show_effective(
    path: &Path,
    bytes: Vec<u8>,
    flags: &BTreeMap<String, String>,
) -> Result<Option<Outcome>> {
    let loaded =
        crate::configuration::from_bytes(path, bytes, flags.get("--binding").map(Path::new))
            .map_err(|error| Error::Invalid(error.to_string()))?;
    let value =
        aw_config::parse_value(&loaded.bytes).map_err(|error| Error::Invalid(error.to_string()))?;
    if let Some(target) = flags.get("--agent") {
        let configuration = aw_config::Validator::new()
            .and_then(|validator| validator.parse(&loaded.bytes))
            .map_err(|error| Error::Invalid(error.to_string()))?;
        let requirements = aw_config::requirements::project(&configuration, target)
            .map_err(|error| Error::Invalid(error.to_string()))?;
        let adapter = configuration.as_value()["spec"]["agents"][target]["adapter"]
            .as_str()
            .ok_or_else(|| Error::Invalid("target Adapter is missing".into()))?;
        let hooks = requirements
            .iter()
            .map(|hook| {
                serde_json::json!({
                    "event":hook.event,
                    "required":hook.required,
                    "budget_ms":hook.budget_ms,
                    "tools":hook.event_tools,
                    "steps":hook.steps.iter().map(|step| serde_json::json!({
                        "id":step.step_id,
                        "provider":step.provider,
                        "effects":step.effects,
                        "on_error":step.on_error,
                        "effective_tools":step.step_tools.iter().filter(|tool| {
                            aw_config::requirements::selectors_overlap(
                                &hook.event_tools,
                                std::slice::from_ref(*tool),
                                adapter,
                            )
                        }).collect::<Vec<_>>(),
                        "configuration":step.configuration(),
                    })).collect::<Vec<_>>(),
                })
            })
            .collect::<Vec<_>>();
        let mut view = serde_json::json!({
            "target":target,
            "effective_revision":aw_service::launch_service::config_revision(&loaded.bytes),
            "provider_versions":loaded.provider_versions,
            "hooks":hooks,
        });
        if let Some(source) = loaded.source_sha256 {
            view["policy_source_sha256"] = source.into();
        }
        if let Some(mapping) = loaded.mapping_sha256 {
            view["policy_mapping_sha256"] = mapping.into();
        }
        println!("{}", serde_json::to_string_pretty(&view)?);
        return Ok(None);
    }
    let selected = if let Some(name) = flags.get("--provider") {
        value["spec"]["providers"].get(name)
    } else if let Some(event) = flags.get("--event") {
        if let Some(id) = flags.get("--id") {
            value["spec"]["events"][event]["steps"]
                .as_array()
                .and_then(|steps| steps.iter().find(|step| step["id"] == id.as_str()))
        } else {
            value["spec"]["events"].get(event)
        }
    } else {
        Some(&value)
    }
    .ok_or_else(|| Error::Invalid("selected Provider, event or Hook is absent".into()))?;
    println!("{}", serde_json::to_string_pretty(selected)?);
    Ok(None)
}

pub(super) fn definition(path: &str) -> Result<serde_json::Value> {
    // A FIFO must not block before the regular-file check can reject it.
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(Error::Invalid("definition must be a regular file".into()));
    }
    let mut bytes = Vec::new();
    file.take(aw_config::MAX_DOCUMENT_BYTES as u64 + 1)
        .read_to_end(&mut bytes)?;
    let value =
        aw_config::parse_value(&bytes).map_err(|error| Error::Invalid(error.to_string()))?;
    if !value.is_object() {
        return Err(Error::Invalid(
            "definition must be a YAML/JSON object".into(),
        ));
    }
    Ok(value)
}
