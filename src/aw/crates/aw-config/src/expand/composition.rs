//! Compose ordered event steps from installed manifests and policy-local hooks.

use super::*;

pub(super) fn validate_manifest(value: &Value) -> Result<(), Error> {
    static VALIDATOR: OnceLock<Result<jsonschema::Validator, ()>> = OnceLock::new();
    let schema = VALIDATOR
        .get_or_init(|| {
            let schema: Value = serde_json::from_str(include_str!(
                "../../schemas/provider-capabilities-v1alpha1.schema.json"
            ))
            .map_err(|_| ())?;
            jsonschema::draft202012::options()
                .offline()
                .build(&schema)
                .map_err(|_| ())
        })
        .as_ref()
        .map_err(|_| Error::InvalidSchema)?;
    schema.validate(value).map_err(|e| {
        deployment_error(
            format!("/capabilities{}", e.instance_path()),
            e.masked().to_string(),
        )
    })
}

type Groups = BTreeMap<BTreeSet<String>, Vec<String>>;
struct Dialect {
    tools: BTreeSet<(String, String)>,
    groups: Groups,
}

// A deployment may have no Shell bindings. Resolve them only when a selected
// tool class or a rendered Provider template needs them.
struct ShellMappings<'a> {
    deployment: &'a Deployment,
    catalog: &'a BTreeMap<&'a str, &'a AdapterPolicy>,
    dialect: Option<Dialect>,
}

impl ShellMappings<'_> {
    fn get(&mut self) -> Result<&Dialect, Error> {
        if let Some(ref dialect) = self.dialect {
            return Ok(dialect);
        }
        let mut selectors = BTreeMap::new();
        let tools = collect_tools(self.deployment, self.catalog, &mut selectors)?;
        let mut groups = Groups::new();
        for (target, selection) in selectors {
            groups.entry(selection).or_default().push(target);
        }
        Ok(self.dialect.insert(Dialect { tools, groups }))
    }
}

// The only interpreted template values describe the Adapter-owned shell dialect.
// Other keys and values belong entirely to the Provider.
fn render(value: &Value, shell: &mut ShellMappings<'_>) -> Result<Value, Error> {
    if let Some(items) = value.as_array() {
        return items
            .iter()
            .map(|v| render(v, shell))
            .collect::<Result<Vec<_>, _>>()
            .map(Value::Array);
    }
    let Some(fields) = value.as_object() else {
        return Ok(value.clone());
    };
    if let Some(template) = fields.get("$shell_tools") {
        let fields = template
            .as_object()
            .filter(|_| fields.len() == 1)
            .ok_or_else(|| deployment_error("/config", "invalid per-tool template"))?;
        // Only a Provider template needs one command pointer per tool name.
        let mut rendered = Map::new();
        for (name, pointer) in &shell.get()?.tools {
            let mut row = fields.clone();
            for value in row.values_mut() {
                if value == "$input_pointer" {
                    *value = json!(pointer);
                }
            }
            let row = Value::Object(row);
            if rendered.get(name).is_some_and(|existing| existing != &row) {
                return Err(deployment_error(
                    "/targets",
                    format!("Provider tool {name} has conflicting command pointers"),
                ));
            }
            rendered.insert(name.clone(), row);
        }
        return Ok(Value::Object(rendered));
    }
    let mut out = Map::new();
    for (key, value) in fields {
        out.insert(key.clone(), render(value, shell)?);
    }
    Ok(Value::Object(out))
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Order {
    ProviderEnforce,
    CustomEnforce,
    BestEffort,
}

struct EventStep {
    order: Order,
    value: Value,
}

// The shared flag must never require a target that only has best-effort steps.
// Projection still enforces each applicable step on mixed targets.
fn required_for_all_targets(steps: &[EventStep], agents: &Value) -> Result<bool, Error> {
    if !steps.iter().any(|step| step.order != Order::BestEffort) {
        return Ok(false);
    }
    let event_tools = ["*".to_owned()];
    'targets: for (target, agent) in agents.as_object().ok_or(Error::InvalidSchema)? {
        let adapter = agent["adapter"].as_str().ok_or(Error::InvalidSchema)?;
        let mut applies = false;
        for step in steps {
            if crate::requirements::matching_step_tools(&step.value, target, adapter, &event_tools)?
                .is_some()
            {
                if step.order != Order::BestEffort {
                    continue 'targets;
                }
                applies = true;
            }
        }
        if applies {
            return Ok(false);
        }
    }
    Ok(true)
}

fn insert(
    events: &mut BTreeMap<String, Vec<EventStep>>,
    event: &str,
    mut step: Value,
    mode: &Value,
    custom: bool,
    tools: &[Value],
    shell: &mut ShellMappings<'_>,
) -> Result<(), Error> {
    let enforced = mode == "enforce";
    let action = if !enforced {
        "report"
    } else if event == "tool.after" {
        "withhold_result"
    } else if event == "tool.before" || crate::validation::decision_event(event) {
        "block"
    } else {
        "report"
    };
    step["on_error"] = json!(action);
    step["assurance"] = mode.clone();
    if !enforced {
        step["effects"]
            .as_array_mut()
            .ok_or(Error::InvalidSchema)?
            .retain(|e| e != "block" && e != "ask" && e != "replace_input");
        if step["effects"].as_array().is_some_and(Vec::is_empty) {
            step["effects"] = json!(["observe"]);
        }
    }
    let order = match (enforced, custom) {
        (false, _) => Order::BestEffort,
        (true, true) => Order::CustomEnforce,
        (true, false) => Order::ProviderEnforce,
    };
    let steps = events.entry(event.into()).or_default();
    if tools.iter().any(|t| t == "shell") {
        if tools.len() != 1 {
            return Err(deployment_error(
                "tools",
                "shell must be the only tool class",
            ));
        }
        let groups = &shell.get()?.groups;
        for (selectors, targets) in groups {
            let mut scoped = step.clone();
            scoped["match"] = json!({"tools":selectors});
            if groups.len() > 1 {
                let id = step["id"].as_str().ok_or(Error::InvalidSchema)?;
                let identity = serde_json::to_vec(&(id, selectors))?;
                scoped["id"] = json!(format!(
                    "group-{}",
                    aw_contracts::canonical::digest(&identity)
                ));
                scoped["match"]["agents"] = json!(targets);
            }
            steps.push(EventStep {
                order,
                value: scoped,
            });
        }
    } else {
        if !tools.is_empty() && tools != [json!("*")] {
            step["match"] = json!({"tools":tools});
        }
        steps.push(EventStep { order, value: step });
    }
    Ok(())
}

fn custom_step(
    event: &str,
    index: usize,
    id: &str,
    row: &Value,
    effective: &mut Value,
) -> Result<Value, Error> {
    let Some(argv) = row.get("command") else {
        return Ok(json!({
            "id": id, "provider": row["provider"], "operation": row["operation"],
            "effects": row.get("effects").cloned().unwrap_or_else(|| json!(["observe"])),
        }));
    };
    if !argv[0]
        .as_str()
        .is_some_and(|path| std::path::Path::new(path).is_absolute())
    {
        return Err(deployment_error(
            id,
            "command must start with an absolute executable",
        ));
    }
    let provider = format!("hook-{event}-{index}");
    let providers = effective["spec"]["providers"]
        .as_object_mut()
        .ok_or(Error::InvalidSchema)?;
    if providers.contains_key(&provider) {
        return Err(deployment_error(id, "command Provider ID already exists"));
    }
    let mut command = json!({
        "transport": {"type":"stdio", "location":"agent", "argv":argv},
        "timeout_ms":row.get("timeout_ms").cloned().unwrap_or_else(|| json!(1000)),
        "max_output_bytes":crate::MAX_BOOLEAN_BYTES,
    });
    if let Some(reply) = row.get("reply") {
        command["reply"] = reply.clone();
        command["max_output_bytes"] = json!(crate::MAX_DECISION_BYTES);
    }
    providers.insert(provider.clone(), command);
    let default_effect = if row["mode"] == "enforce" && event == "tool.before" {
        "block"
    } else {
        "observe"
    };
    Ok(json!({
        "id":id, "provider":provider, "effects":[row["effect"].as_str().unwrap_or(default_effect)],
        "reason_code":row["reason_code"].as_str().unwrap_or(id),
    }))
}

// Manifest IDs are local to one capability. Keep common names readable and
// hash the tuple when a separator would be ambiguous or the ID too long.
fn binding_id(provider: &str, capability: &str, binding: &str) -> Result<String, Error> {
    let id = format!("{provider}.{capability}.{binding}");
    if id.len() <= 128 && !provider.contains('.') && !capability.contains('.') {
        return Ok(id);
    }
    let identity = serde_json::to_vec(&(provider, capability, binding))?;
    Ok(format!(
        "binding-{}",
        aw_contracts::canonical::digest(&identity)
    ))
}

pub(super) fn compile(
    policy: &ShortPolicy,
    deployment: &Deployment,
    catalog: &BTreeMap<&str, &AdapterPolicy>,
    effective: &mut Value,
    versions: &mut BTreeMap<String, String>,
    fingerprint: &mut Map<String, Value>,
) -> Result<(), Error> {
    let mut events = BTreeMap::new();
    let mut manifests = Map::new();
    let specs = &deployment.document["capabilities"];
    let selected = policy.as_value()["providers"]
        .as_object()
        .ok_or(Error::InvalidSchema)?;
    let hooks = policy.as_value()["hooks"].as_object();
    let mut shell = ShellMappings {
        deployment,
        catalog,
        dialect: None,
    };
    for (id, selections) in &policy.order {
        let manifest = specs.get(id).ok_or_else(|| {
            deployment_error(format!("/providers/{id}"), "missing Provider manifest")
        })?;
        if selections.is_empty() {
            continue;
        }
        manifests.insert(id.clone(), manifest.clone());
        let version = manifest["version"].as_str().ok_or(Error::InvalidSchema)?;
        versions.insert(id.clone(), version.to_owned());
        let mut overrides = Map::new();
        for key in selections {
            let selection = &selected[id][key];
            let mode = selection.get("mode").unwrap_or(selection);
            let path = format!("/providers/{id}/{key}");
            let cap = &manifest["capabilities"][key];
            if !cap["modes"].as_array().is_some_and(|a| a.contains(mode)) {
                return Err(deployment_error(
                    path,
                    "unknown capability or unsupported assurance mode",
                ));
            }
            for fragment in [
                &cap["config"],
                &cap["mode_config"][mode.as_str().ok_or(Error::InvalidSchema)?],
            ] {
                for (k, v) in fragment.as_object().into_iter().flatten() {
                    let rendered = render(v, &mut shell)?;
                    if overrides
                        .insert(k.clone(), rendered.clone())
                        .is_some_and(|old| old != rendered)
                    {
                        return Err(deployment_error(
                            &path,
                            "capabilities require conflicting private configuration",
                        ));
                    }
                }
            }
            for binding in cap["bindings"].as_array().ok_or(Error::InvalidSchema)? {
                let local = binding["id"].as_str().ok_or(Error::InvalidSchema)?;
                let mut step = json!({
                    "id":binding_id(id, key, local)?, "provider":id,
                    "operation":binding["operation"], "effects":binding["effects"],
                });
                if binding["optional_tool_input"] == true {
                    step["optional_tool_input"] = json!(true);
                }
                if let Some(excluded) = selection.get("exclude_tools") {
                    if cap["tool_class"] != "all"
                        || !matches!(
                            binding["event"].as_str(),
                            Some("tool.before" | "tool.after")
                        )
                    {
                        return Err(deployment_error(
                            &path,
                            "exclude_tools requires all-tool bindings on tool.before or tool.after",
                        ));
                    }
                    step["match"] = json!({"exclude_tools": excluded});
                }
                let tools = if cap["tool_class"] == "shell" {
                    vec![json!("shell")]
                } else {
                    vec![]
                };
                insert(
                    &mut events,
                    binding["event"].as_str().ok_or(Error::InvalidSchema)?,
                    step,
                    mode,
                    false,
                    &tools,
                    &mut shell,
                )?;
            }
        }
        let mut config = effective["spec"]["providers"][id]["config"]
            .as_object()
            .cloned()
            .unwrap_or_default();
        if let Some(defaults) = manifest["config"].as_object() {
            for (key, value) in defaults {
                if !overrides.contains_key(key) {
                    config.insert(key.clone(), render(value, &mut shell)?);
                }
            }
        }
        config.extend(overrides);
        effective["spec"]["providers"][id]["config"] = Value::Object(config);
    }
    fingerprint.insert("manifests".into(), Value::Object(manifests));
    for (event, rows) in hooks.into_iter().flatten() {
        for (index, row) in rows
            .as_array()
            .ok_or(Error::InvalidSchema)?
            .iter()
            .enumerate()
        {
            let id = row["id"].as_str().ok_or(Error::InvalidSchema)?;
            let step = custom_step(event, index, id, row, effective)?;
            insert(
                &mut events,
                event,
                step,
                &row["mode"],
                true,
                row["tools"]
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default(),
                &mut shell,
            )?;
        }
    }
    if let Some(dialect) = shell.dialect {
        fingerprint.insert("shell_tools".into(), json!(dialect.tools));
        fingerprint.insert(
            "selections".into(),
            json!(dialect.groups.iter().collect::<Vec<_>>()),
        );
    }
    for (event, mut steps) in events {
        // Stable sorting keeps all result writers in declaration order across modes.
        steps.sort_by_key(|step| {
            let replaces = step.value["effects"]
                .as_array()
                .is_some_and(|effects| effects.iter().any(|effect| effect == "replace_result"));
            (replaces, (!replaces).then_some(step.order))
        });
        let spec = &effective["spec"];
        let required = required_for_all_targets(&steps, &spec["agents"])?;
        let mut budget = 0;
        for step in &steps {
            let id = step.value["provider"]
                .as_str()
                .ok_or(Error::InvalidSchema)?;
            if let Some(provider) = spec["providers"].get(id) {
                budget += crate::requirements::positive(&provider["timeout_ms"])?;
            }
        }
        let mut binding = json!({
            "enabled":true, "required":required,
            "steps":steps.into_iter().map(|s|s.value).collect::<Vec<_>>()
        });
        let budget = budget.min(crate::DEFAULT_MAX_BUDGET_MS);
        if budget > crate::requirements::positive(&spec["execution"]["default_event_budget_ms"])? {
            binding["budget_ms"] = json!(budget);
        }
        effective["spec"]["events"][event] = binding;
    }
    Ok(())
}
