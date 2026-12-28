//! An SDK Scope freezes one owner per tool phase, before the first dispatch.
use super::*;

fn fixture_command() -> (Fixture, Value) {
    with_policy(|_| {})
}

fn with_policy(edit: impl FnOnce(&mut Value)) -> (Fixture, Value) {
    let mut f = Fixture::new();
    let mut config: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    config["spec"]["agents"]["target"] = json!({"adapter":"sdk","argv":["/bin/true"]});
    edit(&mut config["spec"]);
    f.runtime = Runtime::new(
        serde_json::to_vec(&config).unwrap(),
        &f.directory.path().join("audit"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    let mut cmd = serde_json::to_value(command(&f, "sources", Availability::Required)).unwrap();
    cmd["capabilities"] = json!({"adapter":"sdk","version":"aw-hook-source/v1","entrypoint":"application",
        "events":{"tool.before":["observe","block"],"tool.after":["observe"]}});
    let hook = json!({"mode":"observe","effects":["observe"],"failure_actions":[]});
    let source = |kind: &str, hooks: Value| {
        json!({
            "version":"aw-source-capability/v1alpha1","source_id":kind,"kind":kind,
            "adapter":"sdk","contract":"aw-hook-source/v1","entrypoint":"application","hooks":hooks
        })
    };
    cmd["tool_sources"] = json!([
        source("js", json!({"tool.before":hook,"tool.after":hook})),
        source("native", json!({"tool.before":hook}))
    ]);
    (f, cmd)
}

#[test]
fn assignments_fence_dispatch_and_cleanup_on_the_same_scope() {
    let (f, cmd) = fixture_command();
    let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
    let policy = f.runtime.scope_policy(&id).unwrap();
    assert_eq!(
        policy["tool_owners"],
        json!({"tool.before":"native","tool.after":"js"})
    );
    let send = |owner: Option<&str>, close| {
        let mut payload = json!({"api_version":"aw-hook-source/v1","event":"tool.before",
            "session_id":"one","call_id":"same","name":"echo","input":{}});
        if let Some(owner) = owner {
            payload["aw_tool_source"] = json!(owner);
        }
        f.runtime.sdk_callback(
            &id,
            "tool.before",
            "observe",
            payload,
            close,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    for owner in [None, Some("js"), Some("unknown")] {
        code(send(owner, false), "sdk_tool_source_mismatch");
        code(send(owner, true), "sdk_tool_source_mismatch");
    }
    send(Some("native"), false).unwrap();
    send(Some("native"), true).unwrap();
}

#[test]
fn reject_ambiguous_foreign_unavailable_or_overstated_sources() {
    let (f, cmd) = fixture_command();
    for (i, (path, value)) in [
        ("/tool_sources/0/source_id", json!("native")),
        ("/tool_sources/0/kind", json!("sight")),
        ("/tool_sources/0/adapter", json!("other")),
        ("/tool_sources/0/entrypoint", json!("other")),
        (
            "/tool_sources/0/hooks/tool.after/effects",
            json!(["replace_result"]),
        ),
        (
            "/tool_sources/0/hooks/tool.before",
            json!({"mode":"control","effects":["replace_input"],"failure_actions":[]}),
        ),
        ("/availability", json!("native_fallback")),
    ]
    .into_iter()
    .enumerate()
    {
        let mut invalid = cmd.clone();
        invalid["key"]["request_id"] = json!(format!("invalid-{i}"));
        *invalid.pointer_mut(path).unwrap() = value;
        assert!(
            f.call(serde_json::from_value(invalid).unwrap()).is_err(),
            "{path}"
        );
    }
    let mut missing = cmd;
    missing["tool_sources"][0]["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    code(
        f.call(serde_json::from_value(missing).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

#[test]
fn implicit_tool_observers_have_owners_only_when_the_route_exists() {
    for explicit in [false, true] {
        let (f, cmd) = with_policy(|spec| {
            if explicit {
                spec["execution"]["explicit_hooks"] = json!(true);
            }
            spec["events"] = json!({"tool.after":{"enabled": false, "steps":[]}});
        });
        let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
        let policy = f.runtime.scope_policy(&id).unwrap();
        let expected = if explicit {
            json!({})
        } else {
            json!({"tool.before":"native","tool.after":"js"})
        };
        assert_eq!(policy["tool_owners"], expected);
    }
}

#[test]
fn missing_capability_for_an_implicit_observer_rejects_registration() {
    let (f, mut cmd) = with_policy(|spec| spec["events"] = json!({}));
    cmd["tool_sources"][0]["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    code(
        f.call(serde_json::from_value(cmd).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

fn optional_replacement() -> Value {
    json!({"id":"compact","provider":"policy","operation":"compact",
        "effects":["replace_result"],"on_error":"report","assurance":"best_effort"})
}

#[test]
fn one_owner_must_cover_every_admitted_step_in_the_phase() {
    let (f, mut cmd) = with_policy(|spec| {
        spec["events"]["tool.after"]["steps"] = json!([
            {"id":"inspect","provider":"policy","operation":"observe",
             "effects":["observe"],"on_error":"withhold_result","assurance":"enforce"},
            optional_replacement()
        ]);
    });
    cmd["capabilities"]["failure_actions"] = json!({"tool.after":["withhold_result"]});
    cmd["tool_sources"][0]["hooks"]["tool.after"] = json!({
        "mode":"control","effects":["observe"],"failure_actions":["withhold_result"]
    });
    cmd["tool_sources"][1]["hooks"]["tool.after"] =
        json!({"mode":"observe","effects":["observe"],"failure_actions":[]});
    let (_, id) = registered_task(&f, serde_json::from_value(cmd.clone()).unwrap());
    assert_eq!(
        f.runtime.scope_policy(&id).unwrap()["tool_owners"]["tool.after"],
        "js"
    );

    // Core now admits the replacement, but only the native callback can apply it.
    cmd["key"]["request_id"] = json!("split");
    cmd["capabilities"]["events"]["tool.after"] = json!(["observe", "replace_result"]);
    cmd["tool_sources"][1]["hooks"]["tool.after"] = json!({
        "mode":"control","effects":["observe","replace_result"],"failure_actions":[]
    });
    code(
        f.call(serde_json::from_value(cmd).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

#[test]
fn explicit_hooks_omit_a_phase_with_only_an_unavailable_optional_step() {
    let (f, cmd) = with_policy(|spec| {
        spec["execution"]["explicit_hooks"] = json!(true);
        spec["events"]["tool.after"] = json!({"enabled":true,"steps":[optional_replacement()]});
    });
    let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
    assert_eq!(
        f.runtime.scope_policy(&id).unwrap()["tool_owners"],
        json!({"tool.before":"native"})
    );
}

#[test]
fn scope_owners_follow_the_steps_left_after_provider_discovery() {
    for inspect in [true, false] {
        let (f, mut cmd) = with_policy(|spec| {
            spec["execution"]["explicit_hooks"] = json!(true);
            spec["providers"]["optional"] = spec["providers"]["policy"].clone();
            spec["providers"]["optional"]["transport"]["argv"] = json!(["/bin/false"]);
            let mut compact = optional_replacement();
            compact["provider"] = json!("optional");
            let mut steps = vec![compact];
            if inspect {
                steps.insert(
                    0,
                    json!({"id":"inspect","provider":"policy","operation":"observe",
                    "effects":["observe"],"on_error":"report","assurance":"enforce"}),
                );
            }
            spec["events"]["tool.after"] = json!({"enabled":true,"steps":steps});
        });
        cmd["capabilities"]["events"]["tool.after"] = json!(["observe", "replace_result"]);
        cmd["tool_sources"][1]["hooks"]["tool.after"] =
            cmd["tool_sources"][0]["hooks"]["tool.after"].clone();
        cmd["tool_sources"][0]["hooks"]["tool.after"] = json!({
            "mode":"control","effects":["observe","replace_result"],"failure_actions":[]
        });
        let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
        let policy = f.runtime.scope_policy(&id).unwrap();
        let mut expected = json!({"tool.before":"native"});
        if inspect {
            expected["tool.after"] = json!("native");
        }
        assert_eq!(policy["tool_owners"], expected);
    }
}

fn result_writers(writers: &[(&str, &str)], budget: Option<u64>) -> (Fixture, String, Value) {
    let (f, mut cmd) = with_policy(|spec| {
        let mut steps = Vec::new();
        for (index, &(mode, assurance)) in writers.iter().enumerate() {
            let i = index + 1;
            let name = format!("writer-{i}");
            if mode == "observer" {
                steps.push(json!({"id":name,"provider":"policy","operation":"observe",
                    "effects":["observe"],"on_error":"report"}));
                continue;
            }
            let mut provider = spec["providers"]["policy"].clone();
            provider["config"] = json!({"mode":mode});
            // Leave room for an optional first writer and its cleanup.
            provider["timeout_ms"] = json!(if mode == "timeout" && budget.is_none() {
                750
            } else {
                2500
            });
            spec["providers"][&name] = provider;
            let mut step = json!({"id":name,"provider":name,"operation":"transform",
                "effects":["replace_result"],
                "on_error":if assurance == "enforce" {"withhold_result"} else {"report"}});
            if !assurance.is_empty() {
                step["assurance"] = json!(assurance);
            }
            if mode == "skip" {
                step["match"] = json!({"tools":["native:sdk:other"]});
            }
            steps.push(step);
        }
        spec["events"]["tool.after"]["steps"] = json!(steps);
        if let Some(ms) = budget {
            spec["events"]["tool.after"]["budget_ms"] = json!(ms);
        }
    });
    cmd["capabilities"]["events"]["tool.after"] = json!(["observe", "replace_result"]);
    cmd["capabilities"]["failure_actions"] = json!({"tool.after":["withhold_result"]});
    cmd["tool_sources"][0]["hooks"]["tool.after"] = json!({
        "mode":"control","effects":["observe","replace_result"],"failure_actions":["withhold_result"]
    });
    let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
    let payload = json!({"api_version":"aw-hook-source/v1","event":"tool.after",
        "aw_tool_source":"js","session_id":"session","call_id":"call","name":"echo","input":{},
        "result":{"text":"sensitive output","status":42}});
    (f, id, payload)
}

#[test]
fn sdk_chains_result_writers_and_only_releases_checked_text() {
    for (first, second, strict, expected) in [
        ("mask", "compact", 0, "short [REDACTED]"),
        ("mask", "skip", 0, "[REDACTED]"),
        ("mask", "none", 1, "[REDACTED]"),
        ("mask", "fail", 1, "[REDACTED]"),
        ("mask", "timeout", 1, "[REDACTED]"),
        ("mask", "fail", 2, "withhold"),
        ("fail", "compact", 1, "withhold"),
    ] {
        let assurance = |i| {
            if strict == i {
                "enforce"
            } else {
                "best_effort"
            }
        };
        let (f, id, payload) =
            result_writers(&[(first, assurance(1)), (second, assurance(2))], None);
        let invoke = |step| {
            f.runtime
                .sdk_callback(
                    &id,
                    "tool.after",
                    step,
                    payload.clone(),
                    false,
                    Instant::now() + Duration::from_secs(6),
                    None,
                )
                .unwrap()
        };
        let reply = if first == "fail" {
            invoke("writer-1")
        } else if second == "compact" {
            std::thread::scope(|threads| {
                let last = threads.spawn(|| invoke("writer-2"));
                std::thread::sleep(Duration::from_millis(40));
                assert!(!last.is_finished());
                assert!(invoke("writer-1").get("directive").is_none());
                last.join().unwrap()
            })
        } else {
            assert!(invoke("writer-1").get("directive").is_none());
            invoke("writer-2")
        };
        if expected == "withhold" {
            assert_eq!(reply["directive"], json!({"type":"withhold_result"}));
        } else {
            assert_eq!(
                reply["directive"],
                json!({"type":"replace_result","result":{"text":expected,"status":42}})
            );
        }
        let log = fs::read_to_string(f.directory.path().join("transforms.jsonl")).unwrap();
        let requests: Vec<Value> = log
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(
            requests.len(),
            if first == "fail" || second == "skip" {
                1
            } else {
                2
            }
        );
        if requests.len() == 2 {
            let next = &requests[1];
            assert!(!next.to_string().contains("sensitive output"));
            assert_eq!(
                next["event"]["tool"]["result"],
                json!({"text":"[REDACTED]","status":42})
            );
            assert_eq!(
                next["event"]["tool"]["result_projection"]["text"],
                "[REDACTED]"
            );
            assert_ne!(requests[0]["input_digest"], next["input_digest"]);
            aw_provider::Protocol::new()
                .unwrap()
                .parse_request(&serde_json::to_vec(next).unwrap())
                .unwrap();
        }
    }
}

#[test]
fn sdk_settles_checked_results_after_event_timeout() {
    for (first, assurance, last) in [
        ("mask", "best_effort", None),
        ("mask", "best_effort", Some("skip")),
        ("none", "best_effort", None),
        ("mask", "", None),
        ("mask", "", Some("skip")),
        ("mask", "", Some("compact")),
        ("mask", "enforce", None),
    ] {
        let mut writers = vec![(first, "enforce"), ("timeout", assurance)];
        if let Some(mode) = last {
            writers.push((mode, "enforce"));
        }
        let (f, id, payload) = result_writers(&writers, Some(1000));
        let invoke = |step| {
            f.runtime
                .sdk_callback(
                    &id,
                    "tool.after",
                    step,
                    payload.clone(),
                    false,
                    Instant::now() + Duration::from_secs(6),
                    None,
                )
                .unwrap()
        };
        assert!(invoke("writer-1").get("directive").is_none());
        let key = f
            .runtime
            .events
            .lock()
            .unwrap()
            .keys()
            .next()
            .unwrap()
            .clone();
        let reply = if last == Some("skip") && assurance.is_empty() {
            thread::scope(|scope| {
                let queued = scope.spawn(|| invoke("writer-3"));
                wait_for(|| f.runtime.calls.load(Ordering::Acquire) == 1);
                assert!(invoke("writer-2").get("directive").is_none());
                queued.join().unwrap()
            })
        } else if last.is_some() {
            assert!(invoke("writer-2").get("directive").is_none());
            invoke("writer-3")
        } else {
            invoke("writer-2")
        };
        let expected = if last == Some("compact") || assurance == "enforce" {
            json!({"type":"withhold_result"})
        } else if first == "none" {
            Value::Null
        } else {
            json!({"type":"replace_result","result":{"text":"[REDACTED]","status":42}})
        };
        assert_eq!(reply["directive"], expected);
        let log = fs::read_to_string(f.directory.path().join("transforms.jsonl")).unwrap();
        assert_eq!(log.lines().count(), 2);
        if first == "mask" {
            assert!(!log.lines().last().unwrap().contains("sensitive output"));
        }
        let audit = f.runtime.audit.read(&key).unwrap();
        let completed: Vec<_> = audit["records"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| &row["record"])
            .filter(|row| row["phase"] == "completed")
            .collect();
        assert_eq!(completed.len(), writers.len());
        assert_eq!(completed[1]["failure_detail"], "deadline_exceeded");
        if last == Some("skip") {
            assert_eq!(completed[2]["kind"], "skipped");
        }
        assert!(f.runtime.events.lock().unwrap().is_empty());
    }
}

#[test]
fn sdk_does_not_release_checked_results_after_caller_expiry_or_cancellation() {
    for reason in [
        "event_caller",
        "step_caller",
        "close",
        "stop",
        "retire_deadline",
        "retire_stop",
    ] {
        let retiring = matches!(reason, "retire_deadline" | "retire_stop");
        let (f, id, payload) = result_writers(
            &[("mask", "enforce"), ("timeout", "best_effort")],
            Some(if retiring { 800 } else { 5000 }),
        );
        let invoke = |step, close, deadline| {
            f.runtime.sdk_callback(
                &id,
                "tool.after",
                step,
                payload.clone(),
                close,
                deadline,
                None,
            )
        };
        let deadline = Instant::now() + Duration::from_secs(6);
        let short = Instant::now() + Duration::from_secs(1);
        let first_deadline = match reason {
            "event_caller" => short,
            "retire_deadline" => Instant::now() + Duration::from_secs(2),
            _ => deadline,
        };
        assert!(invoke("writer-1", false, first_deadline)
            .unwrap()
            .get("directive")
            .is_none());
        thread::scope(|scope| {
            let step_deadline = if reason == "step_caller" {
                short
            } else {
                deadline
            };
            let tail = scope.spawn(move || invoke("writer-2", false, step_deadline));
            let log = f.directory.path().join("transforms.jsonl");
            wait_for(|| fs::read_to_string(&log).unwrap().lines().count() == 2);
            if retiring {
                // Hold removal after the final reply has been deferred. The
                // closed record confirms that the callback worker has joined.
                let events = f.runtime.events.lock().unwrap();
                let key = events.keys().next().unwrap();
                wait_for(|| f.runtime.audit.read(key).unwrap()["terminal"] == true);
                assert!(!tail.is_finished());
                assert!(Instant::now() < first_deadline);
                if reason == "retire_stop" {
                    f.runtime.stopped.store(true, Ordering::Release);
                } else {
                    thread::sleep(first_deadline.saturating_duration_since(Instant::now()));
                }
                drop(events);
                code(tail.join().unwrap(), "event_cancelled_or_expired");
                return;
            }
            match reason {
                "stop" => f.runtime.stopped.store(true, Ordering::Release),
                "close" => {
                    invoke("writer-2", true, deadline).unwrap();
                }
                _ => {}
            }
            assert!(tail.join().unwrap().is_err(), "{reason}");
        });
        wait_for(|| f.runtime.events.lock().unwrap().is_empty());
    }
}

#[test]
fn sdk_queued_writer_rejects_only_failed_dependencies() {
    for (middle, budget) in [("none", 3000), ("timeout", 900), ("observer", 3000)] {
        let writers = if middle == "observer" {
            [
                ("observer", ""),
                ("mask", "enforce"),
                ("none", ""),
                ("skip", "best_effort"),
            ]
        } else {
            [
                ("mask", "enforce"),
                (middle, ""),
                ("fail", "enforce"),
                ("skip", "best_effort"),
            ]
        };
        let (f, id, payload) = result_writers(&writers, Some(budget));
        let invoke = |step| {
            f.runtime.sdk_callback(
                &id,
                "tool.after",
                step,
                payload.clone(),
                false,
                Instant::now() + Duration::from_secs(6),
                None,
            )
        };
        thread::scope(|scope| {
            let queued = scope.spawn(|| invoke("writer-4"));
            wait_for(|| f.runtime.calls.load(Ordering::Acquire) == 1);
            let failed = if middle == "observer" {
                "writer-1"
            } else {
                "writer-3"
            };
            for step in ["writer-1", "writer-2", "writer-3"] {
                if step == failed {
                    f.runtime
                        .resources
                        .fail_call_spawn
                        .store(true, Ordering::Release);
                    code(invoke(step), "call_limit");
                } else {
                    assert!(invoke(step).unwrap().get("directive").is_none());
                }
            }
            let result = queued.join().unwrap();
            if middle == "observer" {
                assert_eq!(
                    result.unwrap()["directive"],
                    json!({"type":"replace_result","result":{"text":"[REDACTED]","status":42}})
                );
            } else {
                code(result, "result_predecessor_failed");
            }
        });
        assert_eq!(
            fs::read_to_string(f.directory.path().join("transforms.jsonl"))
                .unwrap()
                .lines()
                .count(),
            2
        );
    }
}
