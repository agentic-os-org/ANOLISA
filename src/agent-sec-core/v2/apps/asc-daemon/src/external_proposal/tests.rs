//! Real local transport tests discovered by the daemon binary's ordinary Rust test harness.
use super::*;
use asc_capability_skill_sec::executor::DirectSkillEnvironment;
use asc_capability_skill_sec::scanner::ScannerRegistry;
use asc_capability_skill_sec::{ManagedSkillDir, SkillSecConfig, SkillSecService};
use std::fs;
use std::io::{BufRead as _, BufReader};
use std::os::unix::fs::PermissionsExt as _;
use std::os::unix::net::UnixListener;
use std::thread;

struct Fixture {
    temporary: tempfile::TempDir,
    listener: UnixListener,
    environment: Environment,
    identity: SkillIdentity,
}

fn deadline() -> Instant {
    Instant::now() + Duration::from_secs(5)
}

impl Fixture {
    fn new() -> Self {
        let temporary = tempfile::tempdir().unwrap();
        fs::set_permissions(temporary.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let socket = temporary.path().join("control.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        fs::set_permissions(&socket, fs::Permissions::from_mode(0o600)).unwrap();
        let identity = SkillIdentity::new(temporary.path().join("skill")).unwrap();
        Self {
            temporary,
            listener,
            environment: Environment {
                socket,
                inner: Arc::new(DirectSkillEnvironment),
            },
            identity,
        }
    }

    fn exchange<R>(
        &self,
        reply: impl FnOnce(&Value) -> Option<Vec<u8>> + Send,
        action: impl FnOnce() -> R,
    ) -> (R, Value) {
        thread::scope(|scope| {
            let peer = scope.spawn(|| {
                let (mut stream, _) = self.listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut bytes = Vec::new();
                BufReader::new(stream.try_clone().unwrap())
                    .read_until(b'\n', &mut bytes)
                    .unwrap();
                let request: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(request.as_object().unwrap().len(), 3);
                assert_eq!(request["protocol"], PROTOCOL);
                assert_eq!(request["canonicalSkillDir"], json!(self.identity));
                let nonce = request["requestId"].as_array().unwrap();
                assert_eq!(nonce.len(), 32);
                assert!(
                    nonce
                        .iter()
                        .all(|byte| byte.as_u64().is_some_and(|v| v < 256))
                );
                if let Some(bytes) = reply(&request) {
                    stream.write_all(&bytes).unwrap();
                }
                request
            });
            let result = action();
            (result, peer.join().unwrap())
        })
    }
}

fn acknowledgement(request: &Value) -> Value {
    let mut ack = request.clone();
    ack["packageViewInstalled"] = json!(true);
    ack["projectionViewInstalled"] = json!(true);
    ack
}

fn frame(ack: &Value) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(ack).unwrap();
    bytes.push(b'\n');
    bytes
}

#[test]
fn accepts_only_identity_nonce_protocol_and_both_view_confirmation() {
    for changed in [
        "valid",
        "protocol",
        "requestId",
        "canonicalSkillDir",
        "packageViewInstalled",
        "projectionViewInstalled",
        "missing",
        "wrong-type",
    ] {
        let fixture = Fixture::new();
        let (result, _) = fixture.exchange(
            |request| {
                let mut ack = acknowledgement(request);
                match changed {
                    "valid" => {}
                    "missing" => {
                        ack.as_object_mut()
                            .unwrap()
                            .remove("projectionViewInstalled");
                    }
                    "wrong-type" => ack["packageViewInstalled"] = json!("true"),
                    "packageViewInstalled" | "projectionViewInstalled" => {
                        ack[changed] = json!(false);
                    }
                    _ => ack[changed] = json!("mismatch"),
                }
                Some(frame(&ack))
            },
            || {
                fixture
                    .environment
                    .reload_external(&fixture.identity, deadline())
            },
        );
        assert_eq!(result.unwrap(), changed == "valid", "{changed}");
    }
}

#[test]
fn rejects_disconnect_malformed_and_oversized_acknowledgements() {
    for reply in [
        None,
        Some(b"not-json\n".to_vec()),
        Some(vec![b'x'; 16 * 1024]),
    ] {
        let fixture = Fixture::new();
        let (result, _) = fixture.exchange(
            |_| reply,
            || {
                fixture
                    .environment
                    .reload_external(&fixture.identity, deadline())
            },
        );
        assert!(result.is_err());
    }
}

#[test]
fn unsafe_endpoints_and_expired_deadlines_fail_before_sending() {
    let mut fixture = Fixture::new();
    assert!(
        fixture
            .environment
            .reload_external(&fixture.identity, Instant::now())
            .is_err()
    );
    fs::set_permissions(
        &fixture.environment.socket,
        fs::Permissions::from_mode(0o666),
    )
    .unwrap();
    assert!(
        fixture
            .environment
            .reload_external(&fixture.identity, deadline())
            .is_err()
    );
    fs::set_permissions(fixture.temporary.path(), fs::Permissions::from_mode(0o755)).unwrap();
    assert!(
        fixture
            .environment
            .reload_external(&fixture.identity, deadline())
            .is_err()
    );
    fixture.environment.socket = PathBuf::from("relative.sock");
    assert!(
        fixture
            .environment
            .reload_external(&fixture.identity, deadline())
            .is_err()
    );
    fixture.environment.socket = fixture.temporary.path().join("missing.sock");
    fs::set_permissions(fixture.temporary.path(), fs::Permissions::from_mode(0o700)).unwrap();
    assert!(
        fixture
            .environment
            .reload_external(&fixture.identity, deadline())
            .is_err()
    );
    fixture.listener.set_nonblocking(true).unwrap();
    assert_eq!(
        fixture.listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[test]
fn published_refresh_remains_pending_across_restart_until_valid_retry() {
    let fixture = Fixture::new();
    let source = fixture.identity.path();
    fs::create_dir(source).unwrap();
    fs::write(
        source.join("SKILL.md"),
        "---\nname: skill\ndescription: test fixture\n---\nSafe",
    )
    .unwrap();
    let original = fs::read(source.join("SKILL.md")).unwrap();
    let state = fixture.temporary.path().join("external");
    let keys = fixture.temporary.path().join("keys");
    for path in [&state, &keys] {
        fs::create_dir(path).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let metadata = fs::metadata(source).unwrap();
    let root = SkillRoot::resolved(fixture.identity.clone(), source.to_owned())
        .unwrap()
        .with_file_identity(metadata.dev(), metadata.ino())
        .unwrap()
        .with_external_state(&state)
        .unwrap();
    let config = SkillSecConfig {
        state_dir: keys,
        managed_skill_dirs: vec![ManagedSkillDir::new(source).unwrap()],
        default_skill_dirs: Vec::new(),
        ownership_isolation: false,
    };
    let service = SkillSecService::new(config.clone(), ScannerRegistry::default()).unwrap();
    service.initialize().unwrap();
    assert_eq!(
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap()["activation"]["contractWritten"],
        true
    );
    let marker = root
        .external_state_directory()
        .unwrap()
        .join(".skill-meta/refresh-pending.json");
    let generation = fs::read(&marker).unwrap();
    let (failed, first) = fixture.exchange(
        |request| {
            let mut ack = acknowledgement(request);
            ack["projectionViewInstalled"] = json!(false);
            Some(frame(&ack))
        },
        || {
            service.refresh_external(&root, deadline(), |identity| {
                fixture.environment.reload_external(identity, deadline())
            })
        },
    );
    assert_eq!(failed.unwrap()["refreshPending"], true);
    assert_eq!(fs::read(&marker).unwrap(), generation);
    drop(service);
    let restarted = SkillSecService::new(config, ScannerRegistry::default()).unwrap();
    assert_eq!(
        restarted.external_decision(&root, deadline()).unwrap()["refreshPending"],
        true
    );
    let (retried, second) = fixture.exchange(
        |request| Some(frame(&acknowledgement(request))),
        || {
            restarted.refresh_external(&root, deadline(), |identity| {
                // A provider can acquire the same lock during a real socket refresh.
                assert_eq!(
                    restarted.external_decision(&root, deadline())?["decision"],
                    "fallback"
                );
                fixture.environment.reload_external(identity, deadline())
            })
        },
    );
    assert_eq!(retried.unwrap()["refreshPending"], false);
    assert_ne!(first["requestId"], second["requestId"]);
    assert!(!marker.exists());
    assert_eq!(
        restarted.external_decision(&root, deadline()).unwrap()["refreshPending"],
        false
    );
    assert_eq!(fs::read(source.join("SKILL.md")).unwrap(), original);
    assert!(!source.join(".skill-meta").exists());
}

#[test]
fn adapter_preserves_existing_resolution_ownership_and_health() {
    struct Inner;
    impl SkillEnvironment for Inner {
        fn resolve(
            &self,
            identity: &SkillIdentity,
            _: Instant,
        ) -> Result<SkillRoot, SkillSecError> {
            SkillRoot::direct(identity.path())
        }
        fn manages(&self, _: &SkillIdentity) -> bool {
            true
        }
        fn owner_uid(&self, _: &SkillIdentity) -> Option<u32> {
            Some(1234)
        }
        fn status(&self) -> Option<Value> {
            Some(json!({"existing":"health"}))
        }
    }
    let mut fixture = Fixture::new();
    fixture.environment.inner = Arc::new(Inner);
    assert_eq!(
        fixture
            .environment
            .resolve(&fixture.identity, deadline())
            .unwrap()
            .identity,
        fixture.identity
    );
    assert!(fixture.environment.manages(&fixture.identity));
    assert_eq!(fixture.environment.owner_uid(&fixture.identity), Some(1234));
    assert_eq!(
        fixture.environment.status(),
        Some(json!({"existing":"health"}))
    );
}
