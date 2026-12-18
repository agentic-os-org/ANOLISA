use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use async_trait::async_trait;
use tempfile::TempDir;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio_util::sync::CancellationToken;
use ws_ckpt_common::backend::{
    BackendType, CreateAdmissionRefused, DiffError, EnvironmentStatus, GcResult, StorageBackend,
};
use ws_ckpt_common::{
    decode_payload, encode_frame, ChangeType, DaemonConfig, DiffEntry, GuardedCheckpointOutcomeV2,
    GuardedCheckpointRejectionCodeV2, GuardedRollbackOutcomeV2, GuardedRollbackRejectionCodeV2,
    Request, Response, SnapshotIndex, SnapshotMeta, WorkspaceGenerationTokenV2, WorkspaceInfo,
    GUARDED_CHECKPOINT_EVIDENCE_LIMIT_V2, GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2,
};

use super::{
    checkpoint, checkpoint_evidence, index_with_evidence_slot, index_with_rollback_slot, rollback,
    rollback_diff_digest, rollback_evidence, rollback_preview, workspace_identity,
};
use crate::dispatcher;
use crate::state::DaemonState;

const WS_ID: &str = "ws-abcdef";
const CHECKPOINT_ID: &str = "checkpoint-1";
const TARGET_ID: &str = "target-snapshot-full-id";
const OPERATION_ID: &str = "switch-operation-1";
const DIGEST: [u8; 32] = [9; 32];
const OPERATION_DIGEST: [u8; 32] = [11; 32];

struct TestBackend {
    data_root: PathBuf,
    snapshots_root: PathBuf,
    generation: WorkspaceGenerationTokenV2,
    bootstrap_calls: AtomicUsize,
    generation_calls: AtomicUsize,
    create_calls: AtomicUsize,
    diff_calls: AtomicUsize,
    rollback_calls: AtomicUsize,
    fail_resulting_generation: AtomicBool,
    rollback_error: Mutex<Option<String>>,
    admission_refused: AtomicBool,
    diff_error: Mutex<Option<anyhow::Error>>,
    current_diff: Mutex<Vec<DiffEntry>>,
    diff_after_first: Mutex<Option<Vec<DiffEntry>>>,
}

impl TestBackend {
    fn new(root: &Path) -> Self {
        Self {
            data_root: root.join("data"),
            snapshots_root: root.join("snapshots"),
            generation: WorkspaceGenerationTokenV2::from_bytes([7; 32]),
            bootstrap_calls: AtomicUsize::new(0),
            generation_calls: AtomicUsize::new(0),
            create_calls: AtomicUsize::new(0),
            diff_calls: AtomicUsize::new(0),
            rollback_calls: AtomicUsize::new(0),
            fail_resulting_generation: AtomicBool::new(false),
            rollback_error: Mutex::new(None),
            admission_refused: AtomicBool::new(false),
            diff_error: Mutex::new(None),
            current_diff: Mutex::new(vec![DiffEntry {
                path: "1.txt".to_string(),
                change_type: ChangeType::Deleted,
                detail: None,
            }]),
            diff_after_first: Mutex::new(None),
        }
    }
}

#[async_trait]
impl StorageBackend for TestBackend {
    fn backend_type(&self) -> BackendType {
        BackendType::BtrfsBase
    }

    fn data_root(&self) -> &Path {
        &self.data_root
    }

    fn snapshots_root(&self) -> &Path {
        &self.snapshots_root
    }

    async fn init_workspace(&self, _: &str, _: &str) -> anyhow::Result<WorkspaceInfo> {
        anyhow::bail!("init_workspace must not be called by guarded requests")
    }

    async fn create_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
        self.create_calls.fetch_add(1, Ordering::SeqCst);
        if self.admission_refused.load(Ordering::SeqCst) {
            return Err(CreateAdmissionRefused("refusing to create subvolume".to_string()).into());
        }
        Ok(())
    }

    async fn rollback(&self, _: &str, _: &str) -> anyhow::Result<PathBuf> {
        self.rollback_calls.fetch_add(1, Ordering::SeqCst);
        if self.admission_refused.load(Ordering::SeqCst) {
            return Err(CreateAdmissionRefused("refusing to create subvolume".to_string()).into());
        }
        if let Some(message) = self.rollback_error.lock().unwrap().clone() {
            anyhow::bail!(message);
        }
        Ok(self.data_root.clone())
    }

    async fn delete_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
        anyhow::bail!("unused test backend operation")
    }

    async fn recover_workspace(&self, _: &str, _: &str) -> anyhow::Result<Vec<String>> {
        anyhow::bail!("unused test backend operation")
    }

    async fn diff(
        &self,
        _: &str,
        _: &str,
        _: Option<&str>,
    ) -> anyhow::Result<Vec<ws_ckpt_common::DiffEntry>> {
        let call = self.diff_calls.fetch_add(1, Ordering::SeqCst);
        if let Some(error) = self.diff_error.lock().unwrap().take() {
            return Err(error.context("test backend diff"));
        }
        if call > 0 {
            if let Some(changes) = self.diff_after_first.lock().unwrap().clone() {
                return Ok(changes);
            }
        }
        Ok(self.current_diff.lock().unwrap().clone())
    }

    async fn cleanup_snapshots(
        &self,
        _: &str,
        _: &[String],
    ) -> anyhow::Result<Vec<(String, ws_ckpt_common::backend::SnapshotDeleteOutcome)>> {
        anyhow::bail!("unused test backend operation")
    }

    async fn fork(&self, _: &str, _: &str, _: &str) -> anyhow::Result<()> {
        anyhow::bail!("unused test backend operation")
    }

    async fn gc_generations(&self, _: &str) -> anyhow::Result<GcResult> {
        anyhow::bail!("unused test backend operation")
    }

    async fn check_environment(&self) -> anyhow::Result<EnvironmentStatus> {
        anyhow::bail!("unused test backend operation")
    }

    async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
        anyhow::bail!("unused test backend operation")
    }

    async fn bootstrap(&self, _: &DaemonConfig) -> anyhow::Result<()> {
        self.bootstrap_calls.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }

    async fn live_generation(&self, _: &str) -> anyhow::Result<WorkspaceGenerationTokenV2> {
        self.generation_calls.fetch_add(1, Ordering::SeqCst);
        if self.rollback_calls.load(Ordering::SeqCst) > 0
            && self.fail_resulting_generation.swap(false, Ordering::SeqCst)
        {
            anyhow::bail!("injected generation read failure");
        }
        Ok(self.generation)
    }
}

struct Fixture {
    _temp: TempDir,
    state: Arc<DaemonState>,
    backend: Arc<TestBackend>,
    workspace_path: PathBuf,
}

impl Fixture {
    fn new(nonempty: bool) -> Self {
        let temp = tempfile::tempdir().expect("tempdir");
        let workspace_path = temp.path().join("workspace");
        let backend = Arc::new(TestBackend::new(temp.path()));
        let live_path = backend.data_root.join(WS_ID);
        std::fs::create_dir_all(&live_path).expect("live workspace directory");
        if nonempty {
            std::fs::write(live_path.join("file.txt"), "content").expect("workspace file");
        }
        symlink(&live_path, &workspace_path).expect("registered workspace symlink");
        let config = DaemonConfig {
            socket_path: temp.path().join("daemon.sock"),
            ..DaemonConfig::default()
        };
        let state = Arc::new(DaemonState::new(
            config,
            backend.clone(),
            temp.path().join("state"),
        ));
        state
            .register_workspace(
                WS_ID.to_string(),
                workspace_path.clone(),
                SnapshotIndex::new(workspace_path.clone()),
            )
            .unwrap();
        Self {
            _temp: temp,
            state,
            backend,
            workspace_path,
        }
    }

    async fn add_target_snapshot(&self) {
        self.add_snapshot(TARGET_ID).await;
    }

    async fn add_snapshot(&self, id: &str) {
        let workspace = self.state.get_by_wsid(WS_ID).expect("registered workspace");
        let mut workspace = workspace.write().await;
        workspace.insert_snapshot(
            id.to_string(),
            SnapshotMeta {
                message: Some("target".to_string()),
                metadata: None,
                pinned: true,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        workspace.index.head = Some(id.to_string());
    }
}

fn assert_rejected(response: Response, expected: GuardedCheckpointRejectionCodeV2) {
    match response {
        Response::GuardedCheckpointV2Rejected { code, .. } => assert_eq!(code, expected),
        other => panic!("expected guarded rejection {expected:?}, got {other:?}"),
    }
}

fn assert_rollback_rejected(response: Response, expected: GuardedRollbackRejectionCodeV2) {
    match response {
        Response::GuardedRollbackV2Rejected { code, .. } => assert_eq!(code, expected),
        other => panic!("expected guarded rollback rejection {expected:?}, got {other:?}"),
    }
}

async fn preview_digest(fixture: &Fixture, caller_uid: u32) -> [u8; 32] {
    match rollback_preview(
        &fixture.state,
        Some(caller_uid),
        fixture.workspace_path.to_str().expect("utf8 path"),
        WS_ID,
        fixture.backend.generation,
        TARGET_ID,
    )
    .await
    {
        Response::GuardedRollbackPreviewV2Ok { diff_digest, .. } => diff_digest,
        other => panic!("expected guarded rollback preview, got {other:?}"),
    }
}

async fn switch(fixture: &Fixture, caller_uid: u32, diff_digest: [u8; 32]) -> Response {
    rollback(
        &fixture.state,
        Some(caller_uid),
        fixture.workspace_path.to_str().expect("utf8 path"),
        WS_ID,
        fixture.backend.generation,
        TARGET_ID,
        diff_digest,
        OPERATION_ID,
        OPERATION_DIGEST,
    )
    .await
}

async fn create_checkpoint(fixture: &Fixture, caller_uid: u32) -> Response {
    checkpoint(
        &fixture.state,
        Some(caller_uid),
        WS_ID,
        fixture.backend.generation,
        CHECKPOINT_ID,
        DIGEST,
        Some("message".to_string()),
        Some(r#"{"key":"value"}"#.to_string()),
        false,
    )
    .await
}

async fn assert_snapshot_page(state: &Arc<DaemonState>, expected: &[&str]) {
    for scope in [None, Some(WS_ID)] {
        let response =
            crate::snapshot_mgr::list_snapshot_page(state, scope, 10, None, false, false)
                .await
                .expect("snapshot page");
        let Response::ListPageOk {
            snapshots,
            next_cursor,
        } = response
        else {
            panic!("expected a snapshot page: {response:?}");
        };
        let ids = snapshots
            .iter()
            .map(|item| match item {
                ws_ckpt_common::SnapshotListItem::Full(entry) => entry.id.as_str(),
                ws_ckpt_common::SnapshotListItem::Summary(entry) => entry.id.as_str(),
            })
            .collect::<Vec<_>>();
        assert_eq!(ids, expected);
        assert!(next_cursor.is_none());
    }
}

#[tokio::test]
async fn identity_uses_exact_absolute_registration_without_bootstrap() {
    let fixture = Fixture::new(true);
    let response = workspace_identity(
        &fixture.state,
        fixture.workspace_path.to_str().expect("utf8 path"),
    )
    .await;

    match response {
        Response::WorkspaceIdentityV2Ok {
            ws_id,
            registered_path,
            generation,
            ..
        } => {
            assert_eq!(ws_id, WS_ID);
            assert_eq!(registered_path, fixture.workspace_path.to_string_lossy());
            assert_eq!(generation, fixture.backend.generation);
        }
        other => panic!("expected identity, got {other:?}"),
    }
    assert_eq!(fixture.backend.bootstrap_calls.load(Ordering::SeqCst), 0);

    for invalid_path in [
        "",
        "workspace",
        "./workspace",
        "/tmp/../workspace",
        "/tmp/ws\0",
    ] {
        assert_rejected(
            workspace_identity(&fixture.state, invalid_path).await,
            GuardedCheckpointRejectionCodeV2::InvalidRegistrationPath,
        );
    }

    let invalid_path = fixture._temp.path().join("invalid-workspace-id");
    std::fs::create_dir(&invalid_path).expect("invalid-id workspace directory");
    fixture
        .state
        .register_workspace(
            "legacy-invalid".to_string(),
            invalid_path.clone(),
            SnapshotIndex::new(invalid_path.clone()),
        )
        .unwrap();
    assert_rejected(
        workspace_identity(
            &fixture.state,
            invalid_path.to_str().expect("utf8 invalid-id path"),
        )
        .await,
        GuardedCheckpointRejectionCodeV2::InvalidWorkspaceId,
    );
}

#[tokio::test]
async fn guarded_request_never_auto_initializes_or_bootstraps() {
    let fixture = Fixture::new(true);
    assert_rejected(
        checkpoint(
            &fixture.state,
            Some(1000),
            "ws-123456",
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
            None,
            None,
            false,
        )
        .await,
        GuardedCheckpointRejectionCodeV2::WorkspaceNotFound,
    );
    assert_eq!(fixture.backend.bootstrap_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn replaced_registration_path_never_drives_checkpoint_state() {
    let fixture = Fixture::new(true);
    std::fs::remove_file(&fixture.workspace_path).expect("remove registered symlink");
    let replacement = fixture._temp.path().join("replacement");
    std::fs::create_dir(&replacement).expect("replacement directory");
    symlink(&replacement, &fixture.workspace_path).expect("replacement symlink");

    assert_rejected(
        workspace_identity(
            &fixture.state,
            fixture.workspace_path.to_str().expect("utf8 path"),
        )
        .await,
        GuardedCheckpointRejectionCodeV2::WorkspaceNotFound,
    );
    assert_rejected(
        create_checkpoint(&fixture, 1000).await,
        GuardedCheckpointRejectionCodeV2::InvalidRegistrationPath,
    );
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn stale_generation_and_invalid_metadata_do_not_create_snapshot() {
    let fixture = Fixture::new(true);
    assert_rejected(
        checkpoint(
            &fixture.state,
            Some(1000),
            WS_ID,
            WorkspaceGenerationTokenV2::from_bytes([8; 32]),
            CHECKPOINT_ID,
            DIGEST,
            None,
            None,
            false,
        )
        .await,
        GuardedCheckpointRejectionCodeV2::GenerationMismatch,
    );
    assert_rejected(
        checkpoint(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
            None,
            Some("{".to_string()),
            false,
        )
        .await,
        GuardedCheckpointRejectionCodeV2::InvalidMetadata,
    );
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn dispatcher_rejects_guarded_request_without_peer_context() {
    let fixture = Fixture::new(true);
    let response = dispatcher::dispatch(
        &fixture.state,
        Request::GuardedCheckpointV2 {
            ws_id: WS_ID.to_string(),
            expected_generation: fixture.backend.generation,
            checkpoint_id: CHECKPOINT_ID.to_string(),
            operation_digest: DIGEST,
            message: None,
            metadata: None,
            pin: false,
        },
    )
    .await;
    assert_rejected(
        response,
        GuardedCheckpointRejectionCodeV2::PeerCredentialsUnavailable,
    );
}

#[tokio::test]
async fn listener_binds_kernel_peer_uid_for_guarded_round_trip() {
    let fixture = Fixture::new(false);
    let cancel = CancellationToken::new();
    let listener_state = fixture.state.clone();
    let listener_cancel = cancel.clone();
    let listener = tokio::spawn(async move {
        crate::listener::run_listener(listener_state, listener_cancel).await
    });

    let mut client = tokio::time::timeout(std::time::Duration::from_secs(2), async {
        loop {
            match tokio::net::UnixStream::connect(&fixture.state.socket_path).await {
                Ok(client) => break client,
                Err(_) if listener.is_finished() => panic!("listener exited before accepting"),
                Err(_) => tokio::task::yield_now().await,
            }
        }
    })
    .await
    .expect("listener socket did not become ready");
    let request = Request::GuardedCheckpointV2 {
        ws_id: WS_ID.to_string(),
        expected_generation: fixture.backend.generation,
        checkpoint_id: CHECKPOINT_ID.to_string(),
        operation_digest: DIGEST,
        message: None,
        metadata: None,
        pin: false,
    };
    client
        .write_all(&encode_frame(&request).expect("encode request"))
        .await
        .expect("send request");
    let len = client.read_u32_le().await.expect("response length");
    let mut payload = vec![0; len as usize];
    client
        .read_exact(&mut payload)
        .await
        .expect("response payload");
    let response: Response = decode_payload(&payload).expect("decode response");
    match response {
        Response::GuardedCheckpointV2Ok { evidence } => {
            assert_eq!(evidence.caller_uid, nix::unistd::geteuid().as_raw());
            assert!(matches!(
                evidence.outcome,
                GuardedCheckpointOutcomeV2::Created { .. }
            ));
        }
        other => panic!("expected guarded response, got {other:?}"),
    }

    cancel.cancel();
    listener.await.expect("listener task").expect("listener");
}

#[tokio::test]
async fn empty_workspace_checkpoint_is_created_and_published_after_durable_save() {
    let fixture = Fixture::new(false);
    let response = create_checkpoint(&fixture, 1000).await;
    match response {
        Response::GuardedCheckpointV2Ok { evidence } => assert!(matches!(
            evidence.outcome,
            GuardedCheckpointOutcomeV2::Created { .. }
        )),
        other => panic!("expected created evidence, got {other:?}"),
    }
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let workspace = workspace.read().await;
    assert!(workspace.index.snapshots.contains_key(CHECKPOINT_ID));
    assert!(workspace
        .index
        .governed_evidence
        .contains_key(CHECKPOINT_ID));
    drop(workspace);
    assert_snapshot_page(&fixture.state, &[CHECKPOINT_ID]).await;
}

#[tokio::test]
async fn empty_workspace_save_failure_does_not_publish_evidence_in_memory() {
    let fixture = Fixture::new(false);
    std::fs::create_dir_all(
        fixture
            .state
            .index_dir(WS_ID)
            .parent()
            .expect("index parent"),
    )
    .expect("create index parent");
    std::fs::write(fixture.state.index_dir(WS_ID), "not a directory")
        .expect("create index path obstruction");

    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::Error { .. }
    ));
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let workspace = workspace.read().await;
    assert!(!workspace.index.snapshots.contains_key(CHECKPOINT_ID));
    assert!(!workspace
        .index
        .governed_evidence
        .contains_key(CHECKPOINT_ID));
    drop(workspace);
    assert_snapshot_page(&fixture.state, &[]).await;
}

#[tokio::test]
async fn exact_duplicate_is_idempotent_and_conflicting_digest_is_rejected() {
    let fixture = Fixture::new(true);
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);

    assert_rejected(
        checkpoint(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            [3; 32],
            None,
            None,
            false,
        )
        .await,
        GuardedCheckpointRejectionCodeV2::OperationConflict,
    );
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);
    assert_snapshot_page(&fixture.state, &[CHECKPOINT_ID]).await;
}

#[tokio::test]
async fn pending_removal_rejects_new_guarded_writes_without_reserving_receipts() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    let digest = preview_digest(&fixture, 1000).await;
    fixture
        .state
        .reserved_members
        .insert(WS_ID.to_string(), "/registered".into());

    assert_rejected(
        create_checkpoint(&fixture, 1000).await,
        GuardedCheckpointRejectionCodeV2::WriteLockConflict,
    );
    assert_rollback_rejected(
        switch(&fixture, 1000, digest).await,
        GuardedRollbackRejectionCodeV2::WriteLockConflict,
    );
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
    let workspace = fixture.state.get_by_wsid(WS_ID).unwrap();
    let workspace = workspace.read().await;
    assert!(workspace.index.governed_evidence.is_empty());
    assert!(workspace.index.guarded_rollbacks.is_empty());
    assert!(!workspace.index.snapshots.contains_key(CHECKPOINT_ID));
}

#[tokio::test]
async fn pending_removal_keeps_guarded_receipts_readable_and_retries_idempotent() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    let digest = preview_digest(&fixture, 1000).await;
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
    fixture
        .state
        .reserved_members
        .insert(WS_ID.to_string(), "/registered".into());

    assert!(matches!(
        checkpoint_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST
        )
        .await,
        Response::CheckpointEvidenceV2Ok { evidence: Some(_) }
    ));
    assert!(matches!(
        rollback_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            OPERATION_ID,
            OPERATION_DIGEST
        )
        .await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: Some(_) }
    ));
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
}

/// #7234: a refused space admission is a known-no-effect rejection and the
/// same checkpoint can be retried once space is reclaimed.
#[tokio::test]
async fn refused_create_admission_rejects_checkpoint_and_allows_retry() {
    let fixture = Fixture::new(true);
    fixture
        .backend
        .admission_refused
        .store(true, Ordering::SeqCst);
    match create_checkpoint(&fixture, 1000).await {
        Response::GuardedCheckpointV2Rejected { code, message } => {
            assert_eq!(code, GuardedCheckpointRejectionCodeV2::InsufficientSpace);
            assert!(message.contains("refusing to create subvolume"));
        }
        other => panic!("expected guarded rejection, got {other:?}"),
    }

    fixture
        .backend
        .admission_refused
        .store(false, Ordering::SeqCst);
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
}

/// #7234: a refused space admission releases the rollback reservation instead
/// of recording an uncertain outcome, so the operation can be retried.
#[tokio::test]
async fn refused_create_admission_rejects_rollback_and_allows_retry() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    *fixture.backend.diff_error.lock().unwrap() =
        Some(CreateAdmissionRefused("refusing to create subvolume".to_string()).into());
    assert_rollback_rejected(
        rollback_preview(
            &fixture.state,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            fixture.backend.generation,
            TARGET_ID,
        )
        .await,
        GuardedRollbackRejectionCodeV2::InsufficientSpace,
    );
    fixture
        .backend
        .admission_refused
        .store(true, Ordering::SeqCst);
    let digest = preview_digest(&fixture, 1000).await;

    assert_rollback_rejected(
        switch(&fixture, 1000, digest).await,
        GuardedRollbackRejectionCodeV2::InsufficientSpace,
    );
    assert!(matches!(
        rollback_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            OPERATION_ID,
            OPERATION_DIGEST,
        )
        .await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: None }
    ));
    // Reserving and aborting a rollback replaces receipts, not snapshot identities.
    assert_snapshot_page(&fixture.state, &[TARGET_ID]).await;

    fixture
        .backend
        .admission_refused
        .store(false, Ordering::SeqCst);
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 2);
    assert_snapshot_page(&fixture.state, &[TARGET_ID]).await;
}

#[test]
fn evidence_limit_evicts_skipped_or_confirmed_missing_records() {
    use ws_ckpt_common::{GuardedCheckpointEvidenceV2, SnapshotMeta};

    let generation = WorkspaceGenerationTokenV2::from_bytes([7; 32]);
    let mut skipped = SnapshotIndex::new(PathBuf::from("/workspace"));
    for index in 0..GUARDED_CHECKPOINT_EVIDENCE_LIMIT_V2 {
        let checkpoint_id = format!("skip-{index}");
        skipped.governed_evidence.insert(
            checkpoint_id.clone(),
            GuardedCheckpointEvidenceV2 {
                ws_id: WS_ID.to_string(),
                registered_path: "/workspace".to_string(),
                generation,
                checkpoint_id,
                operation_digest: [index as u8; 32],
                caller_uid: 1000,
                outcome: GuardedCheckpointOutcomeV2::Skipped {
                    reason: "empty".to_string(),
                },
            },
        );
    }
    let with_slot = index_with_evidence_slot(&skipped).expect("skips are evictable");
    assert_eq!(
        with_slot.governed_evidence.len(),
        GUARDED_CHECKPOINT_EVIDENCE_LIMIT_V2 - 1
    );

    let mut created = SnapshotIndex::new(PathBuf::from("/workspace"));
    for index in 0..GUARDED_CHECKPOINT_EVIDENCE_LIMIT_V2 {
        let checkpoint_id = format!("created-{index}");
        created.snapshots.insert(
            checkpoint_id.clone(),
            SnapshotMeta {
                message: None,
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        created.governed_evidence.insert(
            checkpoint_id.clone(),
            GuardedCheckpointEvidenceV2 {
                ws_id: WS_ID.to_string(),
                registered_path: "/workspace".to_string(),
                generation,
                checkpoint_id: checkpoint_id.clone(),
                operation_digest: [index as u8; 32],
                caller_uid: 1000,
                outcome: GuardedCheckpointOutcomeV2::Created {
                    snapshot_id: checkpoint_id,
                },
            },
        );
    }
    assert!(index_with_evidence_slot(&created).is_none());
    created.snapshots.remove("created-0");
    assert!(
        index_with_evidence_slot(&created).is_none(),
        "temporarily detached Created evidence must not be evicted"
    );
    created.snapshots.insert(
        "created-0".to_string(),
        SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: chrono::Utc::now(),
            missing: true,
            parent_id: None,
            child_ids: vec![],
        },
    );
    assert_eq!(
        index_with_evidence_slot(&created)
            .expect("confirmed missing Created evidence is evictable")
            .governed_evidence
            .len(),
        GUARDED_CHECKPOINT_EVIDENCE_LIMIT_V2 - 1
    );
}

fn rollback_receipt(
    index: usize,
    outcome: GuardedRollbackOutcomeV2,
) -> (String, ws_ckpt_common::GuardedRollbackEvidenceV2) {
    let operation_id = format!("old-switch-{index:03}");
    (
        operation_id.clone(),
        ws_ckpt_common::GuardedRollbackEvidenceV2 {
            ws_id: WS_ID.to_string(),
            registered_path: "/workspace".to_string(),
            expected_generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            target_snapshot_id: TARGET_ID.to_string(),
            expected_diff_digest: [0; 32],
            operation_id,
            operation_digest: [index as u8; 32],
            caller_uid: 1000,
            outcome,
        },
    )
}

#[test]
fn rollback_limit_evicts_only_superseded_succeeded_receipts() {
    let live = WorkspaceGenerationTokenV2::from_bytes([7; 32]);
    let superseded = WorkspaceGenerationTokenV2::from_bytes([8; 32]);
    let mut index = SnapshotIndex::new(PathBuf::from("/workspace"));
    for slot in 0..256 {
        if slot == 255 {
            assert!(index_with_rollback_slot(&index, &live).is_some());
        }
        let outcome = match slot % 3 {
            0 => GuardedRollbackOutcomeV2::Started,
            1 => GuardedRollbackOutcomeV2::Unknown {
                reason: "unproven".to_string(),
            },
            _ => GuardedRollbackOutcomeV2::Succeeded {
                resulting_generation: live,
            },
        };
        let (id, evidence) = rollback_receipt(slot, outcome);
        index.guarded_rollbacks.insert(id, evidence);
    }
    assert!(
        index_with_rollback_slot(&index, &live).is_none(),
        "started, unknown and current-generation receipts must be kept"
    );

    let (id, evidence) = rollback_receipt(
        0,
        GuardedRollbackOutcomeV2::Succeeded {
            resulting_generation: superseded,
        },
    );
    index.guarded_rollbacks.insert(id.clone(), evidence);
    let with_slot = index_with_rollback_slot(&index, &live).expect("superseded receipt");
    assert_eq!(
        with_slot.guarded_rollbacks.len(),
        GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2 - 1
    );
    assert!(!with_slot.guarded_rollbacks.contains_key(&id));
}

async fn fill_rollback_receipts(fixture: &Fixture, outcome: GuardedRollbackOutcomeV2) {
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let mut workspace = workspace.write().await;
    for slot in 0..GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2 {
        let (id, evidence) = rollback_receipt(slot, outcome.clone());
        workspace.index.guarded_rollbacks.insert(id, evidence);
    }
}

#[tokio::test]
async fn guarded_rollback_reuses_slots_of_superseded_receipts() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    fill_rollback_receipts(
        &fixture,
        GuardedRollbackOutcomeV2::Succeeded {
            resulting_generation: WorkspaceGenerationTokenV2::from_bytes([8; 32]),
        },
    )
    .await;
    let digest = preview_digest(&fixture, 1000).await;

    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let index = &workspace.read().await.index;
    assert_eq!(
        index.guarded_rollbacks.len(),
        GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2
    );
    assert!(index.guarded_rollbacks.contains_key(OPERATION_ID));
}

async fn old_receipt_evidence(fixture: &Fixture) -> Response {
    // rollback_receipt(0, ..) records operation id old-switch-000 with digest [0; 32].
    rollback_evidence(&fixture.state, Some(1000), WS_ID, "old-switch-000", [0; 32]).await
}

#[tokio::test]
async fn evicted_rollback_receipt_reads_null_and_its_replay_is_rejected() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    fill_rollback_receipts(
        &fixture,
        GuardedRollbackOutcomeV2::Succeeded {
            resulting_generation: WorkspaceGenerationTokenV2::from_bytes([8; 32]),
        },
    )
    .await;
    assert!(matches!(
        old_receipt_evidence(&fixture).await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: Some(_) }
    ));
    let digest = preview_digest(&fixture, 1000).await;
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));

    // The smallest superseded operation id was evicted to admit the new one.
    assert!(matches!(
        old_receipt_evidence(&fixture).await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: None }
    ));
    // Replaying the evicted request carries its pre-rollback generation, so it
    // fails the generation check before any backend work.
    assert_rollback_rejected(
        rollback(
            &fixture.state,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            TARGET_ID,
            [0; 32],
            "old-switch-000",
            [0; 32],
        )
        .await,
        GuardedRollbackRejectionCodeV2::GenerationMismatch,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn guarded_rollback_capacity_still_rejects_unresolved_receipts() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    fill_rollback_receipts(&fixture, GuardedRollbackOutcomeV2::Started).await;
    let digest = preview_digest(&fixture, 1000).await;

    assert_rollback_rejected(
        switch(&fixture, 1000, digest).await,
        GuardedRollbackRejectionCodeV2::EvidenceCapacityReached,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
}

async fn index_rollback_ids(fixture: &Fixture) -> (usize, bool, bool) {
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let index = &workspace.read().await.index;
    (
        index.guarded_rollbacks.len(),
        index.guarded_rollbacks.contains_key("old-switch-000"),
        index.guarded_rollbacks.contains_key(OPERATION_ID),
    )
}

#[tokio::test]
async fn aborted_guarded_rollback_restores_evicted_receipt() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    fill_rollback_receipts(
        &fixture,
        GuardedRollbackOutcomeV2::Succeeded {
            resulting_generation: WorkspaceGenerationTokenV2::from_bytes([8; 32]),
        },
    )
    .await;
    let digest = preview_digest(&fixture, 1000).await;

    // A refused space admission aborts after the reservation (and its
    // eviction) was persisted, but before the backend rolls anything back.
    fixture
        .backend
        .admission_refused
        .store(true, Ordering::SeqCst);
    for _ in 0..2 {
        assert_rollback_rejected(
            switch(&fixture, 1000, digest).await,
            GuardedRollbackRejectionCodeV2::InsufficientSpace,
        );
    }
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 2);
    assert_eq!(
        index_rollback_ids(&fixture).await,
        (GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2, true, false),
        "failed attempts must not consume rollback receipts"
    );
    assert!(matches!(
        old_receipt_evidence(&fixture).await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: Some(_) }
    ));
    let durable = crate::index_store::load(&fixture.state.index_dir(WS_ID))
        .await
        .expect("durable index");
    assert_eq!(
        durable.guarded_rollbacks.len(),
        GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2
    );
    assert!(durable.guarded_rollbacks.contains_key("old-switch-000"));
    assert!(!durable.guarded_rollbacks.contains_key(OPERATION_ID));

    // A rollback that does run still evicts the superseded receipt.
    fixture
        .backend
        .admission_refused
        .store(false, Ordering::SeqCst);
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert_eq!(
        index_rollback_ids(&fixture).await,
        (GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2, false, true)
    );
}

#[tokio::test]
async fn diff_mismatch_after_reservation_restores_evicted_receipt() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    fill_rollback_receipts(
        &fixture,
        GuardedRollbackOutcomeV2::Succeeded {
            resulting_generation: WorkspaceGenerationTokenV2::from_bytes([8; 32]),
        },
    )
    .await;
    *fixture.backend.diff_after_first.lock().unwrap() = Some(vec![DiffEntry {
        path: "2.txt".to_string(),
        change_type: ChangeType::Added,
        detail: Some("mutated after preview".to_string()),
    }]);
    let digest = preview_digest(&fixture, 1000).await;

    assert_rollback_rejected(
        switch(&fixture, 1000, digest).await,
        GuardedRollbackRejectionCodeV2::DiffMismatch,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
    assert_eq!(
        index_rollback_ids(&fixture).await,
        (GUARDED_ROLLBACK_EVIDENCE_LIMIT_V2, true, false)
    );
}

#[tokio::test]
async fn evidence_survives_a_legacy_save_and_fresh_state_load() {
    let fixture = Fixture::new(true);
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));

    let index_dir = fixture.state.index_dir(WS_ID);
    let current_index = fixture
        .state
        .get_by_wsid(WS_ID)
        .expect("registered")
        .read()
        .await
        .index
        .clone();
    crate::index_store::save(&index_dir, &current_index)
        .await
        .expect("legacy save");
    let loaded = crate::index_store::load(&index_dir)
        .await
        .expect("fresh index load");

    let restarted = Arc::new(DaemonState::new(
        DaemonConfig {
            socket_path: fixture._temp.path().join("restarted.sock"),
            ..DaemonConfig::default()
        },
        fixture.backend.clone(),
        fixture._temp.path().join("restarted-state"),
    ));
    restarted
        .register_workspace(WS_ID.to_string(), fixture.workspace_path.clone(), loaded)
        .unwrap();
    assert!(matches!(
        checkpoint_evidence(
            &restarted,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
        )
        .await,
        Response::CheckpointEvidenceV2Ok { evidence: Some(_) }
    ));
    assert_snapshot_page(&restarted, &[CHECKPOINT_ID]).await;
}

#[tokio::test]
async fn evidence_requires_exact_binding_and_hides_missing_created_snapshot() {
    let fixture = Fixture::new(true);
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));

    assert_rejected(
        checkpoint_evidence(
            &fixture.state,
            Some(1001),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
        )
        .await,
        GuardedCheckpointRejectionCodeV2::CallerMismatch,
    );
    assert_rejected(
        checkpoint_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            [4; 32],
        )
        .await,
        GuardedCheckpointRejectionCodeV2::OperationConflict,
    );

    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    workspace
        .write()
        .await
        .index
        .snapshots
        .get_mut(CHECKPOINT_ID)
        .expect("snapshot meta")
        .missing = true;
    assert!(matches!(
        checkpoint_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
        )
        .await,
        Response::CheckpointEvidenceV2Ok { evidence: None }
    ));
}

#[tokio::test]
async fn evidence_does_not_compare_against_current_live_generation() {
    let fixture = Fixture::new(false);
    assert!(matches!(
        create_checkpoint(&fixture, 1000).await,
        Response::GuardedCheckpointV2Ok { .. }
    ));
    let generation_calls = fixture.backend.generation_calls.load(Ordering::SeqCst);

    assert!(matches!(
        checkpoint_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            fixture.backend.generation,
            CHECKPOINT_ID,
            DIGEST,
        )
        .await,
        Response::CheckpointEvidenceV2Ok { evidence: Some(_) }
    ));
    assert_eq!(
        fixture.backend.generation_calls.load(Ordering::SeqCst),
        generation_calls
    );
}

#[tokio::test]
async fn identity_rechecks_mapping_after_lifecycle_lock_wait() {
    let fixture = Fixture::new(true);
    let guard = fixture.state.lock_wsid(WS_ID).await;
    let state = fixture.state.clone();
    let path = fixture.workspace_path.to_string_lossy().into_owned();
    let lookup = tokio::spawn(async move { workspace_identity(&state, &path).await });
    tokio::task::yield_now().await;
    assert!(!lookup.is_finished());

    fixture.state.unregister_workspace(WS_ID).await;
    drop(guard);
    assert_rejected(
        lookup.await.expect("identity task"),
        GuardedCheckpointRejectionCodeV2::WorkspaceNotFound,
    );
}

#[tokio::test]
async fn post_backend_save_failure_does_not_publish_created_evidence_in_memory() {
    let fixture = Fixture::new(true);
    std::fs::create_dir_all(
        fixture
            .state
            .index_dir(WS_ID)
            .parent()
            .expect("index parent"),
    )
    .expect("create index parent");
    std::fs::write(fixture.state.index_dir(WS_ID), "not a directory")
        .expect("create index path obstruction");

    let response = create_checkpoint(&fixture, 1000).await;
    assert!(matches!(response, Response::Error { .. }));
    assert_eq!(fixture.backend.create_calls.load(Ordering::SeqCst), 1);
    let workspace = fixture.state.get_by_wsid(WS_ID).expect("registered");
    let workspace = workspace.read().await;
    assert!(!workspace.index.snapshots.contains_key(CHECKPOINT_ID));
    assert!(!workspace
        .index
        .governed_evidence
        .contains_key(CHECKPOINT_ID));
    drop(workspace);
    assert_snapshot_page(&fixture.state, &[]).await;
}

#[tokio::test]
async fn guarded_rollback_succeeds_with_exact_preview_and_durable_bindings() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    let digest = preview_digest(&fixture, 1000).await;

    let response = switch(&fixture, 1000, digest).await;
    let evidence = match response {
        Response::GuardedRollbackV2Ok { evidence } => evidence,
        other => panic!("expected guarded rollback success, got {other:?}"),
    };
    assert_eq!(evidence.ws_id, WS_ID);
    assert_eq!(
        evidence.registered_path,
        fixture.workspace_path.to_string_lossy()
    );
    assert_eq!(evidence.expected_generation, fixture.backend.generation);
    assert_eq!(evidence.target_snapshot_id, TARGET_ID);
    assert_eq!(evidence.expected_diff_digest, digest);
    assert_eq!(evidence.operation_id, OPERATION_ID);
    assert_eq!(evidence.operation_digest, OPERATION_DIGEST);
    assert_eq!(evidence.caller_uid, 1000);
    assert!(matches!(
        evidence.outcome,
        GuardedRollbackOutcomeV2::Succeeded { .. }
    ));
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);

    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));
    assert_eq!(
        fixture.backend.rollback_calls.load(Ordering::SeqCst),
        1,
        "an exact replay must return evidence without invoking rollback again"
    );
    assert!(matches!(
        rollback_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            OPERATION_ID,
            OPERATION_DIGEST,
        )
        .await,
        Response::GuardedRollbackEvidenceV2Ok { evidence: Some(_) }
    ));
    assert_snapshot_page(&fixture.state, &[TARGET_ID]).await;
}

#[tokio::test]
async fn guarded_rollback_accepts_legacy_snapshot_id_without_prefix_matching() {
    let fixture = Fixture::new(true);
    let target = "重构前 baseline";
    fixture.add_snapshot(target).await;
    let path = fixture.workspace_path.to_str().expect("utf8 path");
    let generation = fixture.backend.generation;
    let preview = |id| rollback_preview(&fixture.state, Some(1000), path, WS_ID, generation, id);

    assert_rollback_rejected(
        preview("重构前").await,
        GuardedRollbackRejectionCodeV2::SnapshotNotFound,
    );
    assert_rollback_rejected(
        preview("../重构前 baseline").await,
        GuardedRollbackRejectionCodeV2::InvalidSnapshotId,
    );
    let Response::GuardedRollbackPreviewV2Ok {
        target_snapshot_id,
        diff_digest,
        ..
    } = preview(target).await
    else {
        panic!("expected a preview for the complete legacy snapshot ID");
    };
    assert_eq!(target_snapshot_id, target);
    let response = rollback(
        &fixture.state,
        Some(1000),
        path,
        WS_ID,
        generation,
        target,
        diff_digest,
        OPERATION_ID,
        OPERATION_DIGEST,
    )
    .await;
    assert!(
        matches!(response, Response::GuardedRollbackV2Ok { evidence }
        if evidence.target_snapshot_id == target)
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn mutation_after_preview_rejects_guarded_rollback_before_backend() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    *fixture.backend.diff_after_first.lock().unwrap() = Some(vec![DiffEntry {
        path: "2.txt".to_string(),
        change_type: ChangeType::Added,
        detail: Some("mutated after preview".to_string()),
    }]);
    let digest = preview_digest(&fixture, 1000).await;

    assert_rollback_rejected(
        switch(&fixture, 1000, digest).await,
        GuardedRollbackRejectionCodeV2::DiffMismatch,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
    let workspace = fixture
        .state
        .get_by_wsid(WS_ID)
        .expect("registered workspace");
    assert!(!workspace
        .read()
        .await
        .index
        .guarded_rollbacks
        .contains_key(OPERATION_ID));
}

#[tokio::test]
async fn guarded_rollback_classifies_diff_errors_before_backend() {
    for unsupported_path in [true, false] {
        for execute in [false, true] {
            let fixture = Fixture::new(true);
            fixture.add_target_snapshot().await;
            let digest = if execute {
                preview_digest(&fixture, 1000).await
            } else {
                [0; 32]
            };
            let (error, expected) = if unsupported_path {
                (
                    anyhow::Error::new(DiffError::UnsupportedWorkspacePath {
                        operation: "rename",
                        field: "destination",
                        token: r"./snap/bad\377".to_string(),
                    }),
                    GuardedRollbackRejectionCodeV2::UnsupportedWorkspacePath,
                )
            } else {
                (
                    anyhow::anyhow!("btrfs receive --dump failed"),
                    GuardedRollbackRejectionCodeV2::DaemonNotReady,
                )
            };
            *fixture.backend.diff_error.lock().unwrap() = Some(error);
            let response = if execute {
                switch(&fixture, 1000, digest).await
            } else {
                rollback_preview(
                    &fixture.state,
                    Some(1000),
                    fixture.workspace_path.to_str().unwrap(),
                    WS_ID,
                    fixture.backend.generation,
                    TARGET_ID,
                )
                .await
            };
            let Response::GuardedRollbackV2Rejected { code, message } = response else {
                panic!("expected typed rejection: {response:?}");
            };
            assert_eq!(code, expected);
            if unsupported_path {
                assert!(message.contains("rename destination"), "{message}");
                assert!(message.contains(r"./snap/bad\\377"), "{message}");
            }
            assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
            let workspace = fixture.state.get_by_wsid(WS_ID).unwrap();
            assert!(workspace.read().await.index.guarded_rollbacks.is_empty());
            if execute {
                let persisted = crate::index_store::load(&fixture.state.index_dir(WS_ID))
                    .await
                    .unwrap();
                assert!(persisted.guarded_rollbacks.is_empty());
            }
        }
    }
}

#[tokio::test]
async fn legacy_diff_requests_preserve_path_error_classification() {
    // CLI clients must receive the same deterministic classification as guarded callers.
    for unsupported_path in [true, false] {
        for request in [
            Request::Diff {
                workspace: WS_ID.to_string(),
                from: TARGET_ID.to_string(),
                to: None,
            },
            Request::Diff {
                workspace: WS_ID.to_string(),
                from: TARGET_ID.to_string(),
                to: Some(TARGET_ID.to_string()),
            },
            Request::RollbackPreview {
                workspace: WS_ID.to_string(),
                to: Some(TARGET_ID.to_string()),
                num_ancestors: None,
            },
        ] {
            let fixture = Fixture::new(true);
            fixture.add_target_snapshot().await;
            let path_error = DiffError::UnsupportedWorkspacePath {
                operation: "mkfile",
                field: "path",
                token: r"./snap/bad\377".to_string(),
            };
            let (error, expected) = if unsupported_path {
                (
                    anyhow::Error::new(path_error),
                    ws_ckpt_common::ErrorCode::UnsupportedWorkspacePath,
                )
            } else {
                // Matching diagnostic text alone must not classify an internal error.
                (
                    anyhow::anyhow!(path_error.to_string()),
                    ws_ckpt_common::ErrorCode::InternalError,
                )
            };
            *fixture.backend.diff_error.lock().unwrap() = Some(error);
            let response = dispatcher::dispatch(&fixture.state, request).await;
            let frame = encode_frame(&response).unwrap();
            let response: Response = decode_payload(&frame[4..]).unwrap();
            let Response::Error { code, message } = response else {
                panic!("expected a legacy error response: {response:?}");
            };
            assert_eq!(code, expected);
            assert!(message.contains("mkfile path cannot be represented as UTF-8"));
            assert!(message.contains(r"./snap/bad\\377"));
            assert_eq!(fixture.backend.diff_calls.load(Ordering::SeqCst), 1);
            assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
        }
    }
}

#[tokio::test]
async fn legacy_requests_report_refused_create_admission_as_disk_space() {
    // CLI clients must be able to tell space pressure from a daemon bug (#7234).
    for request in [
        Request::Checkpoint {
            workspace: WS_ID.to_string(),
            id: "legacy-ckpt".to_string(),
            message: None,
            metadata: None,
            pin: false,
        },
        Request::Rollback {
            workspace: WS_ID.to_string(),
            to: Some(TARGET_ID.to_string()),
            num_ancestors: None,
        },
        Request::Diff {
            workspace: WS_ID.to_string(),
            from: TARGET_ID.to_string(),
            to: None,
        },
    ] {
        let fixture = Fixture::new(true);
        fixture.add_target_snapshot().await;
        fixture
            .backend
            .admission_refused
            .store(true, Ordering::SeqCst);
        *fixture.backend.diff_error.lock().unwrap() =
            Some(CreateAdmissionRefused("refusing to create subvolume".to_string()).into());
        let response = dispatcher::dispatch(&fixture.state, request).await;
        let Response::Error { code, message } = response else {
            panic!("expected a legacy error response: {response:?}");
        };
        assert_eq!(code, ws_ckpt_common::ErrorCode::DiskSpaceInsufficient);
        assert!(message.contains("refusing to create subvolume"));
    }
}

#[tokio::test]
async fn guarded_rollback_rejects_wrong_generation_digest_and_full_id() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    let digest = preview_digest(&fixture, 1000).await;

    assert_rollback_rejected(
        rollback(
            &fixture.state,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            WorkspaceGenerationTokenV2::from_bytes([8; 32]),
            TARGET_ID,
            digest,
            "wrong-generation",
            OPERATION_DIGEST,
        )
        .await,
        GuardedRollbackRejectionCodeV2::GenerationMismatch,
    );
    assert_rollback_rejected(
        rollback(
            &fixture.state,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            fixture.backend.generation,
            TARGET_ID,
            [0xff; 32],
            "wrong-digest",
            OPERATION_DIGEST,
        )
        .await,
        GuardedRollbackRejectionCodeV2::DiffMismatch,
    );
    assert_rollback_rejected(
        rollback(
            &fixture.state,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            fixture.backend.generation,
            "target-snapshot",
            digest,
            "prefix-target",
            OPERATION_DIGEST,
        )
        .await,
        GuardedRollbackRejectionCodeV2::SnapshotNotFound,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn guarded_rollback_evidence_is_bound_to_kernel_peer_uid() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    let digest = preview_digest(&fixture, 1000).await;
    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Ok { .. }
    ));

    assert_rollback_rejected(
        switch(&fixture, 1001, digest).await,
        GuardedRollbackRejectionCodeV2::CallerMismatch,
    );
    assert_rollback_rejected(
        rollback_evidence(
            &fixture.state,
            Some(1001),
            WS_ID,
            OPERATION_ID,
            OPERATION_DIGEST,
        )
        .await,
        GuardedRollbackRejectionCodeV2::CallerMismatch,
    );
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn guarded_rollback_moves_head_only_on_confirmed_switch() {
    use ws_ckpt_common::LIVE_CHILD;

    // Both failures produce Unknown, but only a completed switch changes ancestry.
    for (backend_error, expected_head) in [
        (Some("switch unconfirmed"), CHECKPOINT_ID),
        (None, TARGET_ID),
    ] {
        let fixture = Fixture::new(true);
        fixture.add_target_snapshot().await;
        assert!(matches!(
            create_checkpoint(&fixture, 1000).await,
            Response::GuardedCheckpointV2Ok { .. }
        ));
        let digest = preview_digest(&fixture, 1000).await;
        *fixture.backend.rollback_error.lock().unwrap() = backend_error.map(String::from);
        fixture
            .backend
            .fail_resulting_generation
            .store(true, Ordering::SeqCst);

        let evidence = match switch(&fixture, 1000, digest).await {
            Response::GuardedRollbackV2Uncertain { evidence } => evidence,
            other => panic!("expected an uncertain rollback, got {other:?}"),
        };
        assert!(matches!(
            evidence.outcome,
            GuardedRollbackOutcomeV2::Unknown { .. }
        ));
        let workspace = fixture.state.get_by_wsid(WS_ID).unwrap();
        let saved = crate::index_store::load(&fixture.state.index_dir(WS_ID))
            .await
            .unwrap();
        for index in [&workspace.read().await.index, &saved] {
            assert_eq!(index.guarded_rollbacks[OPERATION_ID], evidence);
            assert_eq!(index.head.as_deref(), Some(expected_head));
            for id in [CHECKPOINT_ID, TARGET_ID] {
                let markers = index.snapshots[id]
                    .child_ids
                    .iter()
                    .filter(|c| *c == LIVE_CHILD)
                    .count();
                assert_eq!(markers, usize::from(id == expected_head));
            }
        }

        assert!(matches!(
            switch(&fixture, 1000, digest).await,
            Response::GuardedRollbackV2Uncertain { evidence: replay } if replay == evidence
        ));
        assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);

        let next =
            crate::snapshot_mgr::checkpoint(&fixture.state, WS_ID, "next", None, None, false)
                .await
                .unwrap();
        assert!(matches!(next, Response::CheckpointOk { .. }), "{next:?}");
        let ws = workspace.read().await;
        assert_eq!(
            ws.index.snapshots["next"].parent_id.as_deref(),
            Some(expected_head)
        );
    }
}

#[tokio::test]
async fn uncertain_guarded_rollback_is_durable_and_never_replayed() {
    let fixture = Fixture::new(true);
    fixture.add_target_snapshot().await;
    *fixture.backend.rollback_error.lock().unwrap() =
        Some("backend completion is unknown".to_string());
    let digest = preview_digest(&fixture, 1000).await;

    let first = switch(&fixture, 1000, digest).await;
    match first {
        Response::GuardedRollbackV2Uncertain { evidence } => assert!(matches!(
            evidence.outcome,
            GuardedRollbackOutcomeV2::Unknown { .. }
        )),
        other => panic!("expected uncertain guarded rollback, got {other:?}"),
    }
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);

    assert!(matches!(
        switch(&fixture, 1000, digest).await,
        Response::GuardedRollbackV2Uncertain { .. }
    ));
    assert_eq!(
        fixture.backend.rollback_calls.load(Ordering::SeqCst),
        1,
        "an uncertain operation must never invoke the backend again"
    );
    assert!(matches!(
        rollback_evidence(
            &fixture.state,
            Some(1000),
            WS_ID,
            OPERATION_ID,
            OPERATION_DIGEST,
        )
        .await,
        Response::GuardedRollbackEvidenceV2Ok {
            evidence: Some(ws_ckpt_common::GuardedRollbackEvidenceV2 {
                outcome: GuardedRollbackOutcomeV2::Unknown { .. },
                ..
            })
        }
    ));

    let loaded = crate::index_store::load(&fixture.state.index_dir(WS_ID))
        .await
        .expect("load durable rollback evidence");
    let restarted = Arc::new(DaemonState::new(
        DaemonConfig {
            socket_path: fixture._temp.path().join("rollback-restarted.sock"),
            ..DaemonConfig::default()
        },
        fixture.backend.clone(),
        fixture._temp.path().join("rollback-restarted-state"),
    ));
    restarted
        .register_workspace(WS_ID.to_string(), fixture.workspace_path.clone(), loaded)
        .unwrap();
    assert!(matches!(
        rollback(
            &restarted,
            Some(1000),
            fixture.workspace_path.to_str().expect("utf8 path"),
            WS_ID,
            fixture.backend.generation,
            TARGET_ID,
            digest,
            OPERATION_ID,
            OPERATION_DIGEST,
        )
        .await,
        Response::GuardedRollbackV2Uncertain { .. }
    ));
    assert_eq!(fixture.backend.rollback_calls.load(Ordering::SeqCst), 1);
}

#[test]
fn guarded_rollback_diff_digest_is_order_independent_and_content_sensitive() {
    let first = DiffEntry {
        path: "b.txt".to_string(),
        change_type: ChangeType::Modified,
        detail: Some("old -> new".to_string()),
    };
    let second = DiffEntry {
        path: "a.txt".to_string(),
        change_type: ChangeType::Deleted,
        detail: None,
    };
    assert_eq!(
        rollback_diff_digest(&[first.clone(), second.clone()]),
        rollback_diff_digest(&[second.clone(), first.clone()])
    );
    assert_ne!(
        rollback_diff_digest(&[first, second.clone()]),
        rollback_diff_digest(&[second])
    );
}
