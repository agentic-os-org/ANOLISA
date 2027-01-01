//! Exercise deferred shadow step draining, child-to-parent transfer, and bridge leases.

use super::*;

fn shadow_task(name: &str, config: Value) -> (Fixture, RegistrationHandle, String, Value) {
    let operation = if name == "input.submit" {
        "submit"
    } else {
        "model"
    };
    let f = with_provider_config(None, |document| {
        document["spec"]["agents"]["target"]["adapter"] = json!("sdk");
        document["spec"]["providers"]["policy"]["config"] = config;
        document["spec"]["events"] = json!({name: {
            "enabled":true, "required":true, "budget_ms":5000,
            "steps":[
                {"id":"first","provider":"policy","operation":operation,
                "effects":["observe"],"on_error":"report","mode":"shadow"},
                {"id":"next","provider":"policy","operation":operation,
                "effects":["observe"],"on_error":"report","mode":"shadow"}
            ]
        }});
    });
    let mut registration = command(&f, "shadow-close", Availability::Required);
    if let RegistrationCommand::RegisterSdk { capabilities, .. } = &mut registration {
        capabilities.adapter = "sdk".into();
        capabilities.version = "aw-hook-source/v1".into();
        capabilities.entrypoint = "application".into();
        capabilities.events = BTreeMap::from([(name.into(), vec!["observe".into()])]);
    }
    let (root, id) = registered_task(&f, registration);
    let mut native = json!({"api_version":"aw-hook-source/v1","event":name,
        "session_id":"session","turn_id":"turn"});
    if name == "input.submit" {
        native["text"] = json!("test");
    } else {
        native["model_request"] = json!({"request_id":"request","attempt":1,
            "api":"chat-completions","model":"allowed","body_sha256":"a".repeat(64)});
    }
    (f, root, id, native)
}

fn shadow_records(f: &Fixture) -> Vec<Value> {
    wait_until(|| {
        let dir = f.directory.path().join("provider-audit/shadow");
        let file = fs::read_dir(dir).ok()?.next()?.ok()?.path();
        let records = f.runtime.audit.read(file.file_stem()?.to_str()?).ok()?;
        let chain = records["shadow_records"].as_array()?;
        (chain.last()?["record"]["phase"] == "closed").then(|| {
            chain[1..chain.len() - 1]
                .iter()
                .map(|entry| entry["record"].clone())
                .collect()
        })
    })
}

fn assert_evaluated(f: &Fixture, name: &str, id: &str) {
    let records = shadow_records(f);
    assert_eq!(records.len(), 2, "{records:?}");
    for record in records {
        assert_eq!(record["status"], "ok", "{record}");
        assert_eq!(record["step_trace"]["mode"], "shadow");
    }
    let calls = requests(f);
    assert_eq!(calls.len(), 2);
    for call in calls {
        assert_eq!(call["event"]["name"], name);
        assert_eq!(call["binding"]["instance_id"], id);
        assert_eq!(call["binding"]["task_version"], id);
        assert_eq!(call["binding"]["workspace_id"], "test-workspace");
    }
}

#[test]
fn sdk_release_drains_reserved_shadow_steps() {
    for (name, release_child) in [
        ("model.before_request", true),
        ("input.submit", true),
        ("model.before_request", false),
        ("input.submit", false),
    ] {
        let (f, root, id, native) = shadow_task(name, json!({}));
        let result = invoke(&f, sdk_event(&id, name, "first", native, false));
        assert_eq!(result["code"], 0);
        if release_child {
            invoke(
                &f,
                Operation::ReleaseInstance {
                    instance_id: id.clone(),
                },
            );
            assert!(f
                .runtime
                .instances
                .lock()
                .is_ok_and(|instances| !instances.contains_key(&id)));
        }
        invoke(
            &f,
            Operation::ReleaseInstance {
                instance_id: root.binding.instance_id,
            },
        );
        assert!(f.runtime.shadow.lock().is_ok_and(|slot| slot.is_none()));
        assert_evaluated(&f, name, &id);
    }
}

#[test]
fn closing_registration_after_gate_timeout() -> crate::Result<()> {
    let name = "input.submit";
    let (f, root, id, native) =
        shadow_task(name, json!({"scenario":"wait", "ignore_sigterm":true}));
    invoke(&f, sdk_event(&id, name, "first", native, false));
    wait_for(|| f.directory.path().join("ignoring-sigterm").exists());
    let parent = root.binding.instance_id.clone();
    let peer = Process::read(std::process::id())?;
    let record = f.runtime.registration_handle(&root, &peer)?;
    let gate = crate::runtime::lock_state(&f.runtime.instances)?;
    let until = Instant::now() + Duration::from_millis(300);
    thread::scope(|threads| {
        threads.spawn(|| {
            code(
                f.runtime.registration(
                    RegistrationCommand::Release { handle: root },
                    &peer,
                    until,
                    &AtomicBool::new(false),
                ),
                "instance_release_timeout",
            );
        });
        wait_for(|| {
            record
                .snapshot
                .lock()
                .is_ok_and(|snapshot| snapshot["state"] == "closing")
        });
        thread::sleep(until.saturating_duration_since(Instant::now()) + Duration::from_millis(20));
        drop(gate);
    });
    assert!(record.cancellation.load(Ordering::Acquire));
    assert!(f.open(&parent).is_err());
    fs::write(f.directory.path().join("release-unused"), "")?;
    wait_for(|| f.runtime.shadow.lock().is_ok_and(|slot| slot.is_none()));
    f.runtime.maintain_scopes()?;
    assert!(matches!(
        f.query("shadow-close")["state"].as_str(),
        Some("closing" | "released")
    ));
    assert!(f.open(&parent).is_err());
    Ok(())
}

#[test]
fn registration_release_fences_foreground_while_draining_the_child() -> crate::Result<()> {
    let name = "input.submit";
    let (f, root, id, native) = shadow_task(name, json!({"scenario":"wait"}));
    invoke(&f, sdk_event(&id, name, "first", native.clone(), false));
    let parent = root.binding.instance_id.clone();
    thread::scope(|threads| {
        threads.spawn(|| {
            wait_for(|| {
                f.runtime.instances.lock().is_ok_and(|instances| {
                    instances
                        .get(&id)
                        .and_then(Option::as_ref)
                        .is_some_and(|instance| instance.closing)
                })
            });
            assert!(f.open(&parent).is_err());
            code(
                f.runtime.handle(
                    sdk_event(&id, name, "first", native, false),
                    deadline(),
                    &AtomicBool::new(false),
                ),
                "scope_unavailable",
            );
            assert!(fs::write(f.directory.path().join("release-unused"), "").is_ok());
        });
        f.call(RegistrationCommand::Release { handle: root })
    })?;
    assert_evaluated(&f, name, &id);
    Ok(())
}

#[test]
fn manual_close_requires_settled_callbacks() -> std::result::Result<(), Box<dyn std::error::Error>>
{
    for (settled, close_scope) in [(false, false), (true, false), (true, true)] {
        let name = "input.submit";
        let (f, _, id, native) = shadow_task(name, json!({"scenario":"wait"}));
        let event = aw_adapter::select("sdk")?.normalize(
            &aw_adapter::NativeContext {
                target: "target".into(),
                instance_id: id.clone(),
                cwd: f.directory.path().into(),
            },
            name,
            &native,
        )?;
        let opened = invoke(
            &f,
            Operation::OpenEvent {
                instance_id: id.clone(),
                event,
                result_status: None,
            },
        );
        let key = opened["event_id"].as_str().ok_or("missing event ID")?;
        if settled {
            invoke(
                &f,
                Operation::InvokeStep {
                    instance_id: id.clone(),
                    event_id: key.into(),
                    step_id: "first".into(),
                    native_environment: None,
                },
            );
        }
        if close_scope {
            invoke(
                &f,
                Operation::ReleaseInstance {
                    instance_id: id.clone(),
                },
            );
        } else {
            let closed = invoke(
                &f,
                Operation::CloseEvent {
                    instance_id: id.clone(),
                    event_id: key.into(),
                },
            );
            assert_eq!(closed["closed"], true);
        }
        if settled {
            // The Provider can finish only after the caller receives the close reply.
            fs::write(f.directory.path().join("release-unused"), "")?;
            assert_evaluated(&f, name, &id);
        } else {
            assert_eq!(shadow_records(&f)[0]["reason"], "callback_incomplete");
            assert!(requests(&f).is_empty());
        }
        if !close_scope {
            invoke(&f, Operation::ReleaseInstance { instance_id: id });
        }
    }
    Ok(())
}

#[test]
fn release_cancels_hung_shadow_with_time_to_reap_the_child() -> crate::Result<()> {
    for seconds in [1, 2] {
        let name = "model.before_request";
        let (f, root, id, native) =
            shadow_task(name, json!({"scenario":"wait","ignore_sigterm":true}));
        invoke(&f, sdk_event(&id, name, "first", native, false));
        wait_for(|| f.directory.path().join("ignoring-sigterm").exists());
        invoke(
            &f,
            Operation::ReleaseInstance {
                instance_id: id.clone(),
            },
        );
        let key = crate::runtime::lock_state(&f.runtime.shadow)?
            .as_ref()
            .map(|event| event.key.clone())
            .ok_or_else(|| crate::rejected("missing_shadow"))?;
        f.runtime.check_provider_admission(&id, None, &key)?;
        assert!(f
            .runtime
            .check_provider_admission(&id, None, "other")
            .is_err());
        assert!(f.runtime.check_execution_admission(&id, None).is_err());
        let until = Instant::now() + Duration::from_secs(seconds);
        let result = f.runtime.handle(
            Operation::ReleaseInstance {
                instance_id: root.binding.instance_id,
            },
            until,
            &AtomicBool::new(false),
        )?;
        assert_eq!(result["released"], true);
        assert!(Instant::now() < until);
        assert!(f.runtime.shadow.lock().is_ok_and(|slot| slot.is_none()));
        let records = shadow_records(&f);
        assert_eq!(records[0]["failure_detail"], "cancelled");
        assert_eq!(records[1]["reason"], "event_closed");
        assert_eq!(requests(&f).len(), 1);
    }
    Ok(())
}

#[test]
fn transferred_shadow_preserves_watched_bridge_deadline() -> crate::Result<()> {
    let name = "input.submit";
    let pid = std::process::id();

    let (f, root, id, native) = shadow_task(name, json!({}));
    f.runtime.watch_scope(&id, pid)?;
    let result = invoke(&f, sdk_event(&id, name, "first", native, false));
    assert_eq!(result["code"], 0);
    invoke(
        &f,
        Operation::ReleaseInstance {
            instance_id: id.clone(),
        },
    );
    invoke(
        &f,
        Operation::ReleaseInstance {
            instance_id: root.binding.instance_id,
        },
    );
    assert_evaluated(&f, name, &id);

    for run_maintenance in [false, true] {
        let (f, root, id, native) =
            shadow_task(name, json!({"scenario":"wait","ignore_sigterm":true}));
        f.runtime.watch_scope(&id, pid)?;
        let bridge_until = Instant::now() + Duration::from_millis(120);
        f.runtime.set_scope_bridge_deadline(&id, bridge_until);
        invoke(&f, sdk_event(&id, name, "first", native, false));
        wait_for(|| f.directory.path().join("ignoring-sigterm").exists());
        invoke(
            &f,
            Operation::ReleaseInstance {
                instance_id: id.clone(),
            },
        );
        assert!(Instant::now() < bridge_until);
        assert!(f
            .runtime
            .instances
            .lock()
            .is_ok_and(|instances| !instances.contains_key(&id)));
        assert_eq!(f.runtime.maintenance()?.deadline, Some(bridge_until));
        thread::sleep(
            bridge_until.saturating_duration_since(Instant::now()) + Duration::from_millis(20),
        );
        if run_maintenance {
            f.runtime.maintain_scopes()?;
        }
        fs::write(f.directory.path().join("release-unused"), "")?;
        let records = shadow_records(&f);
        assert_eq!(requests(&f).len(), 1);
        assert_eq!(records[1]["reason"], "event_closed");
        invoke(
            &f,
            Operation::ReleaseInstance {
                instance_id: root.binding.instance_id,
            },
        );
    }

    let (f, root, id, native) = shadow_task(name, json!({"scenario":"wait","ignore_sigterm":true}));
    f.runtime.watch_scope(&id, pid)?;
    invoke(&f, sdk_event(&id, name, "first", native, false));
    wait_for(|| f.directory.path().join("ignoring-sigterm").exists());
    let pin = Arc::clone(
        &crate::runtime::lock_state(&f.runtime.instances)?
            .get(&id)
            .and_then(Option::as_ref)
            .ok_or_else(|| crate::rejected("missing_child"))?
            .approval_cleanup_unconfirmed,
    );
    code(
        f.runtime
            .release_instance(&id, Instant::now() + Duration::from_millis(100)),
        "instance_release_timeout",
    );
    let key = crate::runtime::lock_state(&f.runtime.shadow)?
        .as_ref()
        .map(|event| event.key.clone())
        .ok_or_else(|| crate::rejected("missing_shadow"))?;
    f.runtime.expire_scope_bridge(&id);
    assert!(f.runtime.check_provider_admission(&id, None, &key).is_err());
    f.runtime.maintain_scopes()?;
    assert!(crate::runtime::lock_state(&f.runtime.instances)?.contains_key(&id));
    assert!(f.runtime.check_provider_admission(&id, None, &key).is_err());
    fs::write(f.directory.path().join("release-unused"), "")?;
    let records = shadow_records(&f);
    assert_eq!(requests(&f).len(), 1);
    assert_eq!(records[1]["reason"], "event_closed");
    drop(pin);
    invoke(
        &f,
        Operation::ReleaseInstance {
            instance_id: root.binding.instance_id,
        },
    );
    Ok(())
}

#[test]
fn transferred_worker_exit_finishes_active_step_without_starting_next(
) -> std::result::Result<(), Box<dyn std::error::Error>> {
    let name = "input.submit";
    let (f, root, _, native) = shadow_task(name, json!({"scenario":"wait","ignore_sigterm":true}));
    let mut worker = std::process::Command::new("sleep").arg("8").spawn()?;
    let cwd = f
        .directory
        .path()
        .to_str()
        .ok_or("non-utf8 path")?
        .to_owned();
    let scope = invoke(
        &f,
        Operation::OpenScope {
            parent_id: root.binding.instance_id.clone(),
            pid: worker.id(),
            cwd,
            environment: BTreeMap::new(),
        },
    );
    let id = scope["instance_id"].as_str().ok_or("missing scope ID")?;
    f.runtime.scope_policy(id)?;
    f.runtime.acknowledge_scope(id, deadline())?;
    f.runtime.watch_scope(id, worker.id())?;
    invoke(&f, sdk_event(id, name, "first", native, false));
    wait_for(|| f.directory.path().join("ignoring-sigterm").exists());
    invoke(
        &f,
        Operation::ReleaseInstance {
            instance_id: id.into(),
        },
    );
    let slot = crate::runtime::lock_state(&f.runtime.shadow)?
        .clone()
        .ok_or("missing shadow")?;
    assert!(slot
        .released_scope
        .as_ref()
        .is_some_and(|released| released.check().is_ok()));
    worker.kill()?;
    worker.wait()?;
    assert!(slot
        .released_scope
        .as_ref()
        .is_some_and(|released| released.check().is_err()));
    for _ in 0..4 {
        let _ = f.runtime.maintenance()?;
        f.runtime.maintain_scopes()?;
    }
    assert!(!slot.cancelled.load(Ordering::Acquire));
    fs::write(f.directory.path().join("release-unused"), "")?;
    let records = shadow_records(&f);
    assert_eq!(records[0]["status"], "ok");
    assert_eq!(records[1]["reason"], "event_closed");
    assert_eq!(requests(&f).len(), 1);
    invoke(
        &f,
        Operation::ReleaseInstance {
            instance_id: root.binding.instance_id,
        },
    );
    Ok(())
}
