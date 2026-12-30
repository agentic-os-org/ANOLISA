use super::*;
use asc_pap::{PapError, ScopeBindingSink, ScopeDiscovery, ScopeDiscoverySeed};
use asc_policy_types::identifiers::ResourceId;
use serde_json::json;
use std::io::Write;
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::thread;

const UID: &str = "8745b87b-ecac-4c19-a698-010eb39642a8";
// Serialize only tests that install a scripted sidecar in the shared weak slot.
static SIDECAR: Mutex<()> = Mutex::new(());

#[test]
fn unified_discovery_resolves_siblings_from_pod_and_qos_mounts() {
    let tmp = tempfile::tempdir().unwrap();
    let observer = "a".repeat(64);
    let target = "b".repeat(64);
    let slice = UID.replace('-', "_");
    for (qos, pod, systemd) in [
        ("kubepods", format!("pod{UID}"), false),
        ("besteffort", format!("pod{UID}"), false),
        ("burstable", format!("pod{UID}"), false),
        ("kubepods.slice", format!("kubepods-pod{slice}.slice"), true),
        (
            "kubepods-besteffort.slice",
            format!("kubepods-besteffort-pod{slice}.slice"),
            true,
        ),
        (
            "kubepods-burstable.slice",
            format!("kubepods-burstable-pod{slice}.slice"),
            true,
        ),
    ] {
        let parent = tmp.path().join(qos);
        let root = parent.join(&pod);
        let child = |id: &str| {
            if systemd {
                root.join(format!("cri-containerd-{id}.scope"))
            } else {
                root.join(id)
            }
        };
        fs::create_dir_all(child(&observer)).unwrap();
        fs::create_dir(child(&target)).unwrap();
        let expected = fs::metadata(child(&target)).unwrap().ino();
        for (dir, name) in [(&parent, qos), (&root, pod.as_str())] {
            let resolve =
                |name, id| unified_id_at(File::open(dir).unwrap().into(), name, UID, &observer, id);
            assert_eq!(resolve(name, &target).unwrap(), expected, "{name}");
            assert!(resolve(name, &observer).is_err());
            assert!(resolve("unrelated", &target).is_err());
            assert!(unified_id(dir, UID, &observer, &target).is_err());
        }
    }
}

#[test]
fn probe_requires_hierarchy_and_absolute_level_from_one_record() {
    for (name, hierarchy) in [
        ("v1_memory", CgroupHierarchy::MemoryV1),
        ("v2_unified", CgroupHierarchy::UnifiedV2),
    ] {
        let line = format!("{name} {} 4095\n", u64::MAX);
        assert_eq!(Probe::parse(&line).unwrap(), (hierarchy, u64::MAX, 4095));
    }
    for bad in [
        "17\n",
        "v1_memory 17\n",
        "v2_unified 17 0\n",
        "v1_memory 17 4096\n",
        "v2_unified 17 1",
        "v2_unified 17 1 4\n",
        "unknown 17 4\n",
        "v1_memory 1 4\n",
        "capacity exceeded\n",
        "unsupported layout\n",
    ] {
        assert!(Probe::parse(bad).is_err(), "{bad}");
    }
    assert_eq!(
        Probe::parse("target unavailable\n").unwrap_err().kind(),
        io::ErrorKind::NotFound
    );
}

#[test]
fn only_the_named_running_container_and_native_observer_supply_ids() {
    let agent = "a".repeat(64);
    let own = "b".repeat(64);
    let entry = |name: &str, id: &str| json!({"name":name,"containerID":format!("containerd://{id}"),"state":{"running":{}},"ready":false});
    let mut pod = json!({"containerStatuses":[entry("sibling",&own),entry("agent",&agent)],"initContainerStatuses":[entry("osharness",&own)]});
    let statuses: Status = serde_json::from_value(pod.clone()).unwrap();
    assert_eq!(statuses.target("agent").unwrap(), Some(agent.as_str()));
    assert_eq!(statuses.observer("osharness").unwrap(), own);
    pod["containerStatuses"][1]["containerID"] = json!("containerd://a");
    let statuses: Status = serde_json::from_value(pod.clone()).unwrap();
    assert!(statuses.target("agent").is_err());
    pod["containerStatuses"][1]["state"] = json!({"waiting":{}});
    assert!(
        serde_json::from_value::<Status>(pod.clone())
            .unwrap()
            .target("agent")
            .is_err()
    );
    pod["containerStatuses"][1]["state"] = json!({"terminated":{}});
    assert!(
        serde_json::from_value::<Status>(pod)
            .unwrap()
            .target("agent")
            .unwrap()
            .is_none()
    );
}

fn scripted_source(
    replies: Vec<(u16, serde_json::Value)>,
) -> (
    Source,
    tempfile::NamedTempFile,
    thread::JoinHandle<Vec<String>>,
) {
    let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let addr = listener.local_addr().unwrap();
    let mut token = tempfile::NamedTempFile::new().unwrap();
    write!(token, "fixture").unwrap();
    let source = Source {
        namespace: "default".into(),
        pod_name: "pod-a".into(),
        uid: UID.into(),
        name: "agent".into(),
        observer: "osharness".into(),
        api: format!("http://{addr}"),
        token_file: token.path().into(),
        http: Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(2))
            .build()
            .unwrap(),
        directory: None,
        helper: SNAPSHOT_HELPER.into(),
        probe: Mutex::new(None),
    };
    let server = thread::spawn(move || {
        let mut requests = Vec::new();
        for (code, body) in replies {
            let (mut conn, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(conn.try_clone().unwrap());
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            requests.push(line.clone());
            loop {
                line.clear();
                reader.read_line(&mut line).unwrap();
                if line == "\r\n" {
                    break;
                }
            }
            let body = body.to_string();
            write!(
                conn,
                "HTTP/1.1 {code} Test\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            )
            .unwrap();
        }
        requests
    });
    (source, token, server)
}

#[test]
fn named_watch_relist_distinguishes_forbidden_absence_and_uid_replacement() {
    let (source, _token, server) = scripted_source(vec![
        (410, json!({})),
        (200, json!({"type":"ERROR","object":{"code":410}})),
        (200, json!({"type":"MODIFIED","object":{}})),
        (403, json!({})),
        (
            404,
            json!({"reason":"NotFound","details":{"kind":"pods","name":"another-pod"}}),
        ),
        (
            404,
            json!({"reason":"NotFound","details":{"kind":"pods","name":"pod-a"}}),
        ),
        (
            200,
            json!({"metadata":{"namespace":"default","name":"pod-a","uid":"a168fab6-f93d-4e62-b3ef-809658be4a40","resourceVersion":"12"}}),
        ),
    ]);
    assert!(source.watch("11").unwrap());
    assert!(source.watch("11").unwrap());
    assert!(!source.watch("11").unwrap());
    assert!(source.pod().is_err());
    assert!(source.pod().is_err());
    assert!(source.pod().unwrap().is_none());
    assert!(source.observe(None, None).is_err());
    let pod = source.pod().unwrap();
    assert_eq!(
        source.observe(pod.as_ref(), None).unwrap(),
        (None, "12".into())
    );
    let requests = server.join().unwrap();
    assert!(
        requests[0].contains("fieldSelector=metadata.name%3Dpod-a")
            && requests[0].contains("resourceVersion=11")
    );
    assert!(
        requests[3..]
            .iter()
            .all(|r| r.starts_with("GET /api/v1/namespaces/default/pods/pod-a "))
    );
}

#[test]
fn worker_reports_redacted_errors_and_waits_for_confirmed_observations() {
    struct Sink {
        issues: Mutex<Vec<ContainerIssue>>,
        done: AtomicBool,
    }
    impl ScopeBindingSink for Sink {
        fn automatic_scope_generation(&self, _: &ResourceId) -> Result<Option<u64>, PapError> {
            assert!(self.issues.lock().unwrap().len() <= 3);
            Ok(Some(7))
        }
        fn report_container_issue(
            &self,
            _: &ResourceId,
            generation: Option<u64>,
            issue: ContainerIssue,
        ) {
            assert_eq!(generation, Some(7));
            self.issues.lock().unwrap().push(issue);
        }
        fn sync_cgroup_instance(
            &self,
            _: &ResourceId,
            identity: Option<&CgroupIdentity>,
            generation: Option<u64>,
            recheck: bool,
        ) -> Result<(), PapError> {
            assert!(identity.is_none());
            assert_eq!(generation, Some(7));
            assert!(recheck);
            self.done.store(true, Ordering::Release);
            Ok(())
        }
        fn sync_instances(
            &self,
            _: &ResourceId,
            _: &[asc_policy_types::process_discovery::ProcessIdentity],
        ) -> Result<(), PapError> {
            unreachable!()
        }
    }
    let pod = |status| {
        (
            200,
            json!({"metadata":{"namespace":"default","name":"pod-a","uid":UID,"resourceVersion":"12"},"status":status}),
        )
    };
    let changed = (200, json!({"type":"MODIFIED","object":{}}));
    let running = |name, digit: &str| json!({"name":name,"containerID":format!("containerd://{}",digit.repeat(64)),"state":{"running":{}}});
    let (mut source, _token, server) = scripted_source(vec![
        (403, json!({"message":"private details"})),
        pod(json!({})),
        changed.clone(),
        pod(
            json!({"containerStatuses":[running("agent","a")],"initContainerStatuses":[running("osharness","b")]}),
        ),
        changed,
        pod(json!({"containerStatuses":[{"name":"agent","state":{"terminated":{}}}]})),
    ]);
    // A regular directory cannot supply a trusted kernel snapshot.
    let dir = tempfile::tempdir().unwrap();
    source.directory = Some(dir.path().into());
    let sink = Sink {
        issues: Mutex::default(),
        done: false.into(),
    };
    source.run(
        &ResourceId::new("scope").unwrap(),
        &sink,
        &sink.done,
        Duration::ZERO,
        true,
    );
    assert!(matches!(
        sink.issues.lock().unwrap().as_slice(),
        [
            ContainerIssue::Failed("Kubernetes Pod GET permission denied"),
            ContainerIssue::Waiting,
            ContainerIssue::Failed("not a cgroup v2 filesystem")
        ]
    ));
    assert!(source.probe.lock().unwrap().is_none());
    assert_eq!(server.join().unwrap().len(), 6);
}

fn running_pod(target: &str, observer: &str) -> (u16, serde_json::Value) {
    let entry = |name, digit: &str| json!({"name":name,"containerID":format!("containerd://{}",digit.repeat(64)),"state":{"running":{}}});
    (
        200,
        json!({
            "metadata":{"namespace":"default","name":"pod-a","uid":UID,"resourceVersion":"12"},
            "status":{"containerStatuses":[entry("agent",target),entry("osharness",observer)]}
        }),
    )
}

fn helper(source: &mut Source, script: &str) -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    source.helper = dir.path().join("snapshot");
    fs::write(&source.helper, format!("#!/bin/sh\nset -eu\n{script}\n")).unwrap();
    fs::set_permissions(&source.helper, fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

fn wait_until(mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for discovery");
        thread::sleep(Duration::from_millis(10));
    }
}

// Supply the trusted selector without changing the test process's environment.
struct Discovery {
    selector: ScopeSelector,
    registry: crate::ScopeDiscoveryRegistry,
}

impl ScopeDiscovery for Discovery {
    fn configured_container(&self) -> Result<ScopeSelector, PapError> {
        Ok(self.selector.clone())
    }

    fn start(&self, seed: &ScopeDiscoverySeed) -> Result<(), PapError> {
        self.registry.start(seed)
    }

    fn stop(&self, id: &ResourceId) -> Result<(), PapError> {
        self.registry.stop(id)
    }
}

#[test]
fn policies_share_discovery_and_in_flight_verification_owns_the_last_reference() {
    use asc_pap::PapService;
    use asc_policy_repository_sqlite::SqlitePolicyRepository;
    use asc_policy_types::authoring::PolicySource;
    use asc_policy_types::binding::BindingInstance;
    use asc_policy_types::cedar::CedarPolicySource;

    let _sidecar = SIDECAR.lock().unwrap();
    // Two GETs for discovery, one failed watch and two GETs for verification.
    let mut replies = vec![running_pod("a", "b"); 5];
    replies[2] = (403, json!({}));
    let (mut source, _token, server) = scripted_source(replies);
    let dir = helper(
        &mut source,
        r#"
        while read -r target; do
            if test -f "$0.pid"; then
                echo $$ > "$0.verifying"
                while ! test -f "$0.resume"; do sleep 0.01; done
            fi
            echo $$ > "$0.pid"
            echo 'v1_memory 171 4'
        done
        echo $$ > "$0.closed"
        "#,
    );
    let source = Arc::new(source);
    *SOURCE.lock().unwrap() = Arc::downgrade(&source);
    let pap = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()));
    let discovery = Arc::new(Discovery {
        selector: source.selector(),
        registry: crate::ScopeDiscoveryRegistry::new(Arc::new(pap.clone())),
    });
    let pap = pap
        .with_scope_discovery(discovery.clone())
        .with_automatic_scopes(
            Ok(std::collections::BTreeMap::new()),
            &[asc_policy_translator_agentsight::selection::SELECTOR],
            || {},
        );
    let policy = PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has kubernetes && principal.kubernetes.containerName == "agent" && resource.path == "/secret" };"#.into(),
    });
    let first = pap.create_policy("first", &policy).unwrap();
    let second = pap.create_policy("second", &policy).unwrap();
    pap.recover_scopes().unwrap();
    drop(source);
    // Finish the watch before the resolver starts consuming scripted GETs.
    wait_until(|| {
        pap.policy_details(&first.policy_id, first.revision)
            .unwrap()
            .automatic_diagnostics
            .iter()
            .any(|row| row.reason.as_deref() == Some("Kubernetes Pod watch failed"))
    });
    assert_eq!(pap.list_bindings(10, 0).unwrap().total, 2);
    assert_eq!(pap.list_scopes(10, 0).unwrap().total, 1);
    let binding = pap.list_bindings(10, 0).unwrap().items.remove(0);
    let BindingInstance::Cgroup(expected) = binding.spec.scope.instance else {
        panic!("expected a container instance");
    };
    let pid = fs::read_to_string(dir.path().join("snapshot.pid")).unwrap();
    let process = PathBuf::from(format!("/proc/{}", pid.trim()));
    pap.delete_policy_revision(&first.policy_id, first.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert!(process.exists());

    let resolving = thread::spawn(move || crate::scope_discovery::resolve_cgroup(&expected));
    wait_until(|| {
        fs::read_to_string(dir.path().join("snapshot.verifying")).is_ok_and(|seen| seen == pid)
    });
    pap.delete_policy_revision(&second.policy_id, second.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert!(process.exists());
    fs::write(dir.path().join("snapshot.resume"), "").unwrap();
    assert_eq!(
        resolving.join().unwrap().unwrap(),
        Some(CgroupRegistration::Observed { root_level: 4 })
    );
    assert!(!process.exists());
    assert_eq!(
        fs::read_to_string(dir.path().join("snapshot.closed")).unwrap(),
        pid
    );
    assert!(SOURCE.lock().unwrap().upgrade().is_none());
    discovery.registry.shutdown().unwrap();
    assert_eq!(server.join().unwrap().len(), 5);
}

#[test]
fn stopping_a_stalled_query_reaps_the_child_and_a_recreated_scope_can_scan() {
    use asc_policy_types::scope::{PreparedScope, ScopeStatus};

    struct Sink(std::sync::mpsc::Sender<CgroupIdentity>);
    impl ScopeBindingSink for Sink {
        fn sync_instances(
            &self,
            _: &ResourceId,
            _: &[asc_policy_types::process_discovery::ProcessIdentity],
        ) -> Result<(), PapError> {
            unreachable!()
        }
        fn automatic_scope_generation(&self, _: &ResourceId) -> Result<Option<u64>, PapError> {
            Ok(Some(8))
        }
        fn sync_cgroup_instance(
            &self,
            _: &ResourceId,
            identity: Option<&CgroupIdentity>,
            generation: Option<u64>,
            recheck: bool,
        ) -> Result<(), PapError> {
            assert_eq!(generation, Some(8));
            assert!(!recheck);
            self.0.send(identity.unwrap().clone()).unwrap();
            Ok(())
        }
    }

    let _sidecar = SIDECAR.lock().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    let registry = crate::ScopeDiscoveryRegistry::new(Arc::new(Sink(tx)));
    for stalled in [true, false] {
        let requests = if stalled { 1 } else { 2 };
        let (mut source, _token, server) = scripted_source(vec![running_pod("a", "b"); requests]);
        let script = if stalled {
            r#"read -r target; printf 'v1_memory '; echo $$ > "$0.pid"; exec sleep 30"#
        } else {
            r#"read -r target; echo $$ > "$0.pid"; echo 'v1_memory 172 4'; read -r next"#
        };
        let dir = helper(&mut source, script);
        let source = Arc::new(source);
        *SOURCE.lock().unwrap() = Arc::downgrade(&source);
        let seed = ScopeDiscoverySeed {
            scope: PreparedScope {
                scope_id: ResourceId::new("recreated").unwrap(),
                selector: source.selector(),
                policy_snapshots: vec![],
                owner_uid: None,
                status: ScopeStatus::Active,
            },
            cgroup: None,
            pinned_process: None,
            instances: vec![],
        };
        registry.start(&seed).unwrap();
        drop(source);
        let pid_file = dir.path().join("snapshot.pid");
        wait_until(|| fs::read_to_string(&pid_file).is_ok_and(|pid| !pid.is_empty()));
        let pid = fs::read_to_string(pid_file).unwrap();
        let process = PathBuf::from(format!("/proc/{}", pid.trim()));
        assert!(process.exists());
        if stalled {
            let start = Instant::now();
            registry.stop(&seed.scope_id).unwrap();
            assert!(start.elapsed() < Duration::from_secs(2));
            assert!(rx.try_recv().is_err());
        } else {
            let identity = rx.recv_timeout(Duration::from_secs(5)).unwrap();
            assert_eq!(identity.cgroup_id, 172);
            registry.shutdown().unwrap();
        }
        assert!(!process.exists());
        assert!(SOURCE.lock().unwrap().upgrade().is_none());
        assert_eq!(server.join().unwrap().len(), requests);
    }
}

#[test]
fn failed_probe_and_racing_container_change_never_confirm_absence() {
    let (mut source, _token, server) =
        scripted_source(vec![running_pod("c", "b"), running_pod("c", "d")]);
    let dir = helper(
        &mut source,
        r#"
        if ! test -f "$0.failed"; then
            read -r target
            echo $$ > "$0.failed"
            exit 1
        fi
        while read -r target; do echo 'v1_memory 173 4'; done
        "#,
    );
    let pod =
        |target, observer| serde_json::from_value::<Pod>(running_pod(target, observer).1).unwrap();
    let first = pod("a", "b");
    assert!(source.observe(Some(&first), None).is_err());
    let pid = fs::read_to_string(dir.path().join("snapshot.failed")).unwrap();
    assert!(!Path::new(&format!("/proc/{}", pid.trim())).exists());
    assert!(source.observe(Some(&first), None).is_err());
    let previous = source.probe.lock().unwrap().as_ref().unwrap().child.id();
    let (current, _) = source.observe(Some(&pod("c", "d")), None).unwrap();
    assert_eq!(current.unwrap().identity.cgroup_id, 173);
    assert!(!Path::new(&format!("/proc/{previous}")).exists());
    assert_eq!(server.join().unwrap().len(), 2);
}

#[test]
fn standalone_verification_times_out_and_discards_an_incomplete_response() {
    let (mut source, _token, server) = scripted_source(vec![]);
    let dir = helper(
        &mut source,
        r#"
        read -r target
        echo $$ > "$0.pid"
        printf 'v1_memory 171'
        exec sleep 30
        "#,
    );
    let pod = serde_json::from_value::<Pod>(running_pod("a", "b").1).unwrap();
    let error = source.observe(Some(&pod), None).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    let pid = fs::read_to_string(dir.path().join("snapshot.pid")).unwrap();
    assert!(!Path::new(&format!("/proc/{}", pid.trim())).exists());
    assert!(server.join().unwrap().is_empty());
}
