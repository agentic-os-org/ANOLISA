use crate::state::DaemonState;
use std::sync::Arc;
use ws_ckpt_common::backend::{CreateAdmissionRefused, DiffError};
use ws_ckpt_common::{
    default_auto_cleanup_keep, delete_workspace_policy, load_config_file, save_workspace_policy,
    ConfigReport, DaemonConfig, EffectivePolicy, ErrorCode, FileConfig, GlobalPolicySnapshot,
    GuardedCheckpointRejectionCodeV2, GuardedRollbackRejectionCodeV2, PolicyFieldOp, Request,
    Response, StatusReport, WorkspaceInfo, WorkspacePolicy, CONFIG_FILE_PATH, DEFAULT_AUTO_CLEANUP,
    DEFAULT_AUTO_CLEANUP_INTERVAL_SECS, DEFAULT_HEALTH_CHECK_INTERVAL_SECS,
    DEFAULT_IMG_MAX_PERCENT, DEFAULT_IMG_SIZE_GB, MAX_LIST_PAGE_ITEMS,
};

/// Kernel-derived connection identity available to guarded requests.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct DispatchContext {
    peer_uid: Option<u32>,
}

impl DispatchContext {
    pub(crate) fn new(peer_uid: Option<u32>) -> Self {
        Self { peer_uid }
    }

    pub(crate) fn peer_uid(self) -> Option<u32> {
        self.peer_uid
    }
}

pub async fn dispatch(state: &Arc<DaemonState>, request: Request) -> Response {
    dispatch_with_context(state, request, DispatchContext::default()).await
}

pub(crate) async fn dispatch_with_context(
    state: &Arc<DaemonState>,
    request: Request,
    context: DispatchContext,
) -> Response {
    if let Request::Init { workspace } = &request {
        if let Some(error) = crate::workspace_mgr::validate_init_workspace(workspace) {
            return error;
        }
    }
    if let Some(peer_uid) = context.peer_uid().filter(|&uid| uid != 0) {
        if let Some(denied) = authorize_request(state, &request, peer_uid).await {
            return denied;
        }
    }

    // Every legacy arm that carries a caller-supplied snapshot id joins that
    // id into a path under the snapshots root and uses it as an index key
    // (#4415). The btrfs backends refuse non-single-component ids at the join
    // (`ensure_snapshot_id_is_single_component`), but the raw id still reaches
    // index lookups and a `try_exists` on the joined path first, any backend
    // bound only by the join contract sees it, and blank, over-length or
    // reserved-marker ids pass the backend check and poison the index
    // outright. Refuse the unsafe shapes here, before bootstrap, auto-init or
    // workspace resolution can act on the request.
    //
    // Two contracts, because the caller's string means two different things:
    // - `Checkpoint.id` and `Delete.snapshot` are consumed as complete ids
    //   (creation; exact-match lookup on both delete paths), so they get the
    //   full `validate_snapshot_id`.
    // - `Rollback.to`, `RollbackPreview.to` and `Diff.from`/`to` are lookup
    //   references that `SnapshotIndex::resolve_by_prefix` expands — exact id
    //   or unique prefix. Holding a reference to the full validator would
    //   break legitimate prefix queries (`__live__` uniquely addresses the
    //   valid id `__live__backup`; the CLI parser has never refused it), so
    //   the boundary only rejects shapes no valid id can contain
    //   (`validate_snapshot_ref`), and snapshot_mgr re-validates the resolved
    //   final id before it drives any backend call (`ResolveError::Unsafe` →
    //   `InvalidPath`) — which is also what keeps a pre-poisoned index key
    //   unreachable through an innocuous prefix.
    match &request {
        Request::Checkpoint { id, .. } | Request::Delete { snapshot: id, .. } => {
            if let Err(message) = ws_ckpt_common::validate_snapshot_id(id) {
                return Response::Error {
                    code: ErrorCode::InvalidPath,
                    message,
                };
            }
        }
        Request::Rollback { to: Some(id), .. }
        | Request::RollbackPreview { to: Some(id), .. }
        | Request::Fork { snapshot: id, .. }
        | Request::SnapshotTree { snapshot: id, .. }
        | Request::Diff {
            from: id, to: None, ..
        } => {
            if let Err(message) = ws_ckpt_common::validate_snapshot_ref(id) {
                return Response::Error {
                    code: ErrorCode::InvalidPath,
                    message,
                };
            }
        }
        Request::Diff {
            from, to: Some(to), ..
        } => {
            for id in [from.as_str(), to.as_str()] {
                if let Err(message) = ws_ckpt_common::validate_snapshot_ref(id) {
                    return Response::Error {
                        code: ErrorCode::InvalidPath,
                        message,
                    };
                }
            }
        }
        _ => {}
    }

    // Keep legacy control-bearing IDs addressable for recovery and deletion.
    // Refuse new ones before bootstrap or auto-init can mutate the workspace.
    if let Request::Checkpoint { id, .. } = &request {
        if id.chars().any(char::is_control) {
            return Response::Error {
                code: ErrorCode::InvalidPath,
                message: format!("snapshot id must not contain control characters: {id:?}"),
            };
        }
    }

    let reverse_list = matches!(request, Request::ListPageReverse { .. });
    let non_root_uid = context.peer_uid().filter(|&uid| uid != 0);
    let init_auth = match (&request, context.peer_uid) {
        (Request::Init { workspace }, Some(peer_uid))
        | (Request::Checkpoint { workspace, .. }, Some(peer_uid))
            if peer_uid != 0 && state.resolve_workspace(workspace).await.is_none() =>
        {
            if let Some(error) = crate::workspace_mgr::validate_init_workspace(workspace) {
                return error;
            }
            match capture_init_authorization(workspace, peer_uid) {
                Ok(auth) => Some(auth),
                Err(reason) => return permission_denied_for_request(&request, reason),
            }
        }
        _ => None,
    };
    let result = match request {
        Request::Init { workspace } => {
            // The IPC entry point must reject invalid paths before bootstrap can
            // initialize storage; workspace_mgr repeats this guard for direct
            // callers and future dispatch paths.
            if let Some(error) = crate::workspace_mgr::validate_init_workspace(&workspace) {
                return error;
            }
            match state.ensure_bootstrapped().await {
                Err(e) => Err(e),
                Ok(()) => {
                    crate::workspace_mgr::init_authorized(state, &workspace, init_auth.as_ref())
                        .await
                }
            }
        }
        Request::Checkpoint {
            workspace,
            id,
            message,
            metadata,
            pin,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => match auto_init_workspace(state, &workspace, init_auth.as_ref()).await {
                Ok(Some(err_resp)) => return err_resp,
                Err(e) => Err(e),
                Ok(None) => {
                    crate::snapshot_mgr::checkpoint(state, &workspace, &id, message, metadata, pin)
                        .await
                }
            },
        },
        Request::Rollback {
            workspace,
            to,
            num_ancestors,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::snapshot_mgr::rollback(state, &workspace, to.as_deref(), num_ancestors).await
            }
        },
        Request::RollbackPreview {
            workspace,
            to,
            num_ancestors,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::snapshot_mgr::rollback_preview(
                    state,
                    &workspace,
                    to.as_deref(),
                    num_ancestors,
                )
                .await
            }
        },
        Request::Delete {
            workspace,
            snapshot,
            force,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => match workspace {
                Some(ws) => {
                    crate::workspace_mgr::delete_snapshot(state, &ws, &snapshot, force).await
                }
                None => {
                    // Global lookup scoped to workspaces authorized for the caller UID so
                    // another user's colliding snapshot ID never obscures or hijacks resolution.
                    let peer_uid = context.peer_uid().filter(|&uid| uid != 0);
                    let mut matches: Vec<String> = Vec::new();
                    for entry in state.all_workspaces() {
                        if let Some(uid) = peer_uid {
                            if workspace_owner_uid(&entry).await != Some(uid) {
                                continue;
                            }
                        }
                        let ws = entry.read().await;
                        if ws.index.snapshots.contains_key(&snapshot) {
                            matches.push(ws.path.to_string_lossy().to_string());
                        }
                    }
                    match matches.len() {
                        1 => {
                            let ws_path = matches.into_iter().next().unwrap();
                            crate::workspace_mgr::delete_snapshot(
                                state, &ws_path, &snapshot, force,
                            )
                            .await
                        }
                        n if n > 1 => Ok(Response::Error {
                            code: ErrorCode::SnapshotNotFound,
                            message: format!(
                                "snapshot '{}' matches in multiple workspaces, please specify --workspace/-w",
                                snapshot
                            ),
                        }),
                        _ => Ok(Response::Error {
                            code: ErrorCode::SnapshotNotFound,
                            message: format!("snapshot not found: {}", snapshot),
                        }),
                    }
                }
            },
        },
        Request::List { workspace, .. } => match workspace {
            Some(ws) => crate::snapshot_mgr::list_snapshots(state, &ws, false).await,
            None => crate::snapshot_mgr::list_all_snapshots(state, false).await,
        },
        Request::ListOrphans { workspace } => match workspace {
            Some(ws) => crate::snapshot_mgr::list_snapshots(state, &ws, true).await,
            None => crate::snapshot_mgr::list_all_snapshots(state, true).await,
        },
        Request::ListPage {
            orphans_only,
            workspace,
            limit,
            cursor,
        }
        | Request::ListPageReverse {
            orphans_only,
            workspace,
            limit,
            cursor,
        } => {
            if limit == 0 || limit > MAX_LIST_PAGE_ITEMS {
                return Response::Error {
                    code: ErrorCode::InvalidPath,
                    message: format!("list page limit must be between 1 and {MAX_LIST_PAGE_ITEMS}"),
                };
            }
            crate::snapshot_mgr::list_snapshot_page(
                state,
                workspace.as_deref(),
                limit as usize,
                cursor.as_deref(),
                orphans_only,
                reverse_list,
            )
            .await
        }
        Request::Diff {
            workspace,
            from,
            to,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::snapshot_mgr::diff_snapshots(state, &workspace, &from, to.as_deref()).await
            }
        },
        Request::Status { workspace } => {
            // Inline status query logic
            handle_status(state, workspace.as_deref()).await
        }
        Request::Cleanup { workspace, keep } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => crate::snapshot_mgr::cleanup_snapshots(state, &workspace, keep).await,
        },
        Request::CleanupPreview { workspace, keep } => {
            Ok(crate::cleanup_plan::preview(state, &workspace, keep).await)
        }
        Request::Config => Ok(handle_config(state)),
        Request::ReloadConfig => Ok(handle_reload_config(state).await),
        Request::ReloadGlobalConfig => Ok(handle_reload_global_config(state)),
        Request::ReloadWorkspacePolicy { workspace } => {
            Ok(handle_reload_workspace_policy(state, &workspace).await)
        }
        Request::ConfigOverview => Ok(handle_config_overview(state).await),
        Request::GetWorkspacePolicy { workspace } => {
            Ok(handle_get_workspace_policy(state, &workspace).await)
        }
        Request::ResetWorkspacePolicy { workspace } => {
            Ok(handle_reset_workspace_policy(state, &workspace).await)
        }
        Request::PatchWorkspacePolicy {
            workspace,
            auto_cleanup,
            auto_cleanup_keep,
        } => Ok(
            handle_patch_workspace_policy(state, &workspace, auto_cleanup, auto_cleanup_keep).await,
        ),
        Request::Recover { workspace } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::workspace_mgr::recover_workspace(state, &workspace, non_root_uid).await
            }
        },
        Request::RecoverPreview { workspace } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => crate::recover_preview::preview(state, &workspace, non_root_uid).await,
        },
        Request::RecoverConfirmed { preview } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::workspace_mgr::recover_workspace_confirmed(state, &preview, non_root_uid)
                    .await
            }
        },
        Request::Unregister { workspace } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => crate::workspace_mgr::unregister_missing_workspace(state, &workspace).await,
        },
        Request::HealthAdvisory => Ok(handle_health_advisory(state).await),
        Request::WatcherHealth => Ok(handle_watcher_health(state).await),
        Request::Fork {
            workspace,
            snapshot,
            destination,
        } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => {
                crate::workspace_mgr::fork_as(
                    state,
                    &workspace,
                    &snapshot,
                    &destination,
                    context.peer_uid(),
                )
                .await
            }
        },
        Request::WorkspaceList => {
            let _guard = state.init_lock.lock().await;
            crate::workspace_tree::inventory(state)
                .await
                .map(|nodes| Response::WorkspaceListOk {
                    nodes: nodes.into_values().collect(),
                })
        }
        Request::SnapshotTree {
            workspace,
            snapshot,
            all,
        } => crate::workspace_tree::snapshots(state, &workspace, &snapshot, all).await,
        Request::ManageWorkspace {
            workspace,
            action,
            confirmation,
        } => {
            crate::workspace_actions::manage(
                state,
                &workspace,
                action,
                confirmation,
                context.peer_uid(),
            )
            .await
        }
        Request::WorkspaceTree { workspace, all } => match state.ensure_bootstrapped().await {
            Err(e) => Err(e),
            Ok(()) => crate::workspace_tree::tree(state, &workspace, all).await,
        },
        Request::WorkspaceIdentityV2 { registration_path } => {
            return crate::guarded_checkpoint::workspace_identity(state, &registration_path).await;
        }
        Request::GuardedCheckpointV2 {
            ws_id,
            expected_generation,
            checkpoint_id,
            operation_digest,
            message,
            metadata,
            pin,
        } => {
            return crate::guarded_checkpoint::checkpoint(
                state,
                context.peer_uid(),
                &ws_id,
                expected_generation,
                &checkpoint_id,
                operation_digest,
                message,
                metadata,
                pin,
            )
            .await;
        }
        Request::CheckpointEvidenceV2 {
            ws_id,
            expected_generation,
            checkpoint_id,
            operation_digest,
        } => {
            return crate::guarded_checkpoint::checkpoint_evidence(
                state,
                context.peer_uid(),
                &ws_id,
                expected_generation,
                &checkpoint_id,
                operation_digest,
            )
            .await;
        }
        Request::GuardedRollbackPreviewV2 {
            registered_path,
            ws_id,
            expected_generation,
            target_snapshot_id,
        } => {
            return crate::guarded_checkpoint::rollback_preview(
                state,
                context.peer_uid(),
                &registered_path,
                &ws_id,
                expected_generation,
                &target_snapshot_id,
            )
            .await;
        }
        Request::GuardedRollbackV2 {
            registered_path,
            ws_id,
            expected_generation,
            target_snapshot_id,
            expected_diff_digest,
            operation_id,
            operation_digest,
        } => {
            return crate::guarded_checkpoint::rollback(
                state,
                context.peer_uid(),
                &registered_path,
                &ws_id,
                expected_generation,
                &target_snapshot_id,
                expected_diff_digest,
                &operation_id,
                operation_digest,
            )
            .await;
        }
        Request::GuardedRollbackEvidenceV2 {
            ws_id,
            operation_id,
            operation_digest,
        } => {
            return crate::guarded_checkpoint::rollback_evidence(
                state,
                context.peer_uid(),
                &ws_id,
                &operation_id,
                operation_digest,
            )
            .await;
        }
    };

    let response = match result {
        Ok(response) => response,
        Err(e) => Response::Error {
            code: match e.downcast_ref::<DiffError>() {
                Some(DiffError::UnsupportedWorkspacePath { .. }) => {
                    ErrorCode::UnsupportedWorkspacePath
                }
                None if e.downcast_ref::<CreateAdmissionRefused>().is_some() => {
                    ErrorCode::DiskSpaceInsufficient
                }
                None => ErrorCode::InternalError,
            },
            message: format!("{:#}", e),
        },
    };
    response
}

fn permission_denied(reason: impl Into<String>) -> Response {
    Response::Error {
        code: ErrorCode::PermissionDenied,
        message: format!("permission denied: {}", reason.into()),
    }
}

fn permission_denied_for_request(request: &Request, reason: impl Into<String>) -> Response {
    let message = format!("permission denied: {}", reason.into());
    match request {
        Request::WorkspaceIdentityV2 { .. }
        | Request::GuardedCheckpointV2 { .. }
        | Request::CheckpointEvidenceV2 { .. } => Response::GuardedCheckpointV2Rejected {
            code: GuardedCheckpointRejectionCodeV2::CallerMismatch,
            message,
        },
        Request::GuardedRollbackPreviewV2 { .. }
        | Request::GuardedRollbackV2 { .. }
        | Request::GuardedRollbackEvidenceV2 { .. } => Response::GuardedRollbackV2Rejected {
            code: GuardedRollbackRejectionCodeV2::CallerMismatch,
            message,
        },
        _ => Response::Error {
            code: ErrorCode::PermissionDenied,
            message,
        },
    }
}

/// Resolve the Unix owner UID of a live (or non-symlink) filesystem path.
/// Returns `None` for a dangling symlink (such as a root-owned registration
/// symlink whose live btrfs subvolume is missing) so callers fail closed
/// instead of mistaking the root daemon's symlink for a root-owned workspace.
pub(crate) fn live_or_real_path_owner_uid(path: &std::path::Path) -> Option<u32> {
    use std::os::unix::fs::MetadataExt;
    if let Ok(meta) = std::fs::metadata(path) {
        return Some(meta.uid());
    }
    if let Ok(sym) = std::fs::symlink_metadata(path) {
        if !sym.file_type().is_symlink() {
            return Some(sym.uid());
        }
    }
    None
}

pub(crate) async fn workspace_owner_uid(
    workspace: &Arc<tokio::sync::RwLock<crate::state::WorkspaceState>>,
) -> Option<u32> {
    let (path, recorded_owner) = {
        let ws = workspace.read().await;
        (ws.path.clone(), ws.index.owner_uid)
    };
    if let Some(uid) = recorded_owner {
        tracing::debug!(
            path = %path.display(),
            owner_uid = uid,
            source = "recorded_index",
            "resolved workspace owner"
        );
        return Some(uid);
    }
    if let Some(uid) = live_or_real_path_owner_uid(&path) {
        tracing::debug!(
            path = %path.display(),
            owner_uid = uid,
            source = "live_path",
            "resolved workspace owner"
        );
        return Some(uid);
    }
    tracing::debug!(
        path = %path.display(),
        "workspace owner could not be resolved; failing closed"
    );
    None
}

fn authorize_unregistered_path(
    request: &Request,
    workspace: &str,
    peer_uid: u32,
) -> Option<Response> {
    if matches!(request, Request::Init { .. } | Request::Checkpoint { .. }) {
        if let Some(error) = crate::workspace_mgr::validate_init_workspace(workspace) {
            return Some(error);
        }
    }
    if let Err(reason) =
        crate::backends::btrfs_common::authorize_unregistered_path(workspace, peer_uid)
    {
        return Some(permission_denied_for_request(request, reason));
    }
    None
}

async fn authorize_workspace_path(
    state: &Arc<DaemonState>,
    request: &Request,
    workspace: &str,
    peer_uid: u32,
    check_unregistered: bool,
) -> Option<Response> {
    if let Some(ws_arc) = state.resolve_workspace(workspace).await {
        if workspace_owner_uid(&ws_arc).await != Some(peer_uid) {
            return Some(permission_denied_for_request(
                request,
                format!("caller uid {peer_uid} is not authorized for workspace {workspace:?}"),
            ));
        }
        return None;
    }
    if check_unregistered {
        return authorize_unregistered_path(request, workspace, peer_uid);
    }
    None
}

async fn authorize_workspace_id(
    state: &Arc<DaemonState>,
    request: &Request,
    ws_id: &str,
    peer_uid: u32,
) -> Option<Response> {
    if let Some(ws_arc) = state.get_by_wsid(ws_id) {
        if workspace_owner_uid(&ws_arc).await != Some(peer_uid) {
            return Some(permission_denied_for_request(
                request,
                format!("caller uid {peer_uid} is not authorized for workspace {ws_id:?}"),
            ));
        }
    }
    None
}

async fn authorize_request(
    state: &Arc<DaemonState>,
    request: &Request,
    peer_uid: u32,
) -> Option<Response> {
    match request {
        Request::ReloadConfig | Request::ReloadGlobalConfig => Some(permission_denied(
            "reloading daemon configuration requires root privileges",
        )),
        Request::Init { workspace }
        | Request::Checkpoint { workspace, .. }
        | Request::Recover { workspace }
        | Request::RecoverPreview { workspace } => {
            authorize_workspace_path(state, request, workspace, peer_uid, true).await
        }
        Request::RecoverConfirmed { preview } => {
            if let Some(ws_id) = preview.ws_id.as_deref() {
                authorize_workspace_id(state, request, ws_id, peer_uid).await
            } else {
                authorize_workspace_path(state, request, &preview.registration_path, peer_uid, true)
                    .await
            }
        }
        Request::WorkspaceIdentityV2 {
            registration_path: workspace,
        }
        | Request::Rollback { workspace, .. }
        | Request::RollbackPreview { workspace, .. }
        | Request::Fork { workspace, .. }
        | Request::ManageWorkspace { workspace, .. }
        | Request::Delete {
            workspace: Some(workspace),
            ..
        }
        | Request::Diff { workspace, .. }
        | Request::Cleanup { workspace, .. }
        | Request::CleanupPreview { workspace, .. }
        | Request::ReloadWorkspacePolicy { workspace }
        | Request::GetWorkspacePolicy { workspace }
        | Request::ResetWorkspacePolicy { workspace }
        | Request::PatchWorkspacePolicy { workspace, .. }
        | Request::Unregister { workspace } => {
            authorize_workspace_path(state, request, workspace, peer_uid, false).await
        }
        Request::GuardedCheckpointV2 { ws_id, .. }
        | Request::CheckpointEvidenceV2 { ws_id, .. }
        | Request::GuardedRollbackEvidenceV2 { ws_id, .. } => {
            authorize_workspace_id(state, request, ws_id, peer_uid).await
        }
        Request::GuardedRollbackPreviewV2 {
            registered_path,
            ws_id,
            ..
        }
        | Request::GuardedRollbackV2 {
            registered_path,
            ws_id,
            ..
        } => {
            if let Some(denied) = authorize_workspace_id(state, request, ws_id, peer_uid).await {
                return Some(denied);
            }
            authorize_workspace_path(state, request, registered_path, peer_uid, false).await
        }
        Request::Delete {
            workspace: None, ..
        }
        | Request::List { .. }
        | Request::ListOrphans { .. }
        | Request::ListPage { .. }
        | Request::ListPageReverse { .. }
        | Request::WorkspaceTree { .. }
        | Request::WorkspaceList
        | Request::SnapshotTree { .. }
        | Request::Status { .. }
        | Request::Config
        | Request::ConfigOverview
        | Request::HealthAdvisory
        | Request::WatcherHealth => None,
    }
}

fn capture_init_authorization(
    workspace: &str,
    peer_uid: u32,
) -> Result<crate::workspace_mgr::InitAuthorization, String> {
    use std::os::unix::fs::MetadataExt;
    let trimmed = match workspace.trim_end_matches('/') {
        "" if !workspace.is_empty() => "/",
        s => s,
    };
    crate::backends::btrfs_common::authorize_unregistered_path(trimmed, peer_uid)?;
    let path = std::path::Path::new(trimmed);
    let target_meta = match std::fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return Ok(crate::workspace_mgr::InitAuthorization::NonRootUnseen { peer_uid });
        }
        Err(err) => {
            return Err(format!(
                "cannot inspect workspace path {workspace:?}: {err}"
            ))
        }
    };
    if target_meta.file_type().is_symlink() {
        return Err(format!(
            "non-root caller uid {peer_uid} may not use symlink workspace path {workspace:?}"
        ));
    }
    if target_meta.uid() != peer_uid {
        return Err(format!(
            "caller uid {peer_uid} does not own workspace {workspace:?}"
        ));
    }
    let canonical = std::fs::canonicalize(path)
        .map_err(|err| format!("cannot canonicalize workspace path {workspace:?}: {err}"))?;
    let canon_meta = std::fs::symlink_metadata(&canonical)
        .map_err(|err| format!("cannot inspect canonical workspace {canonical:?}: {err}"))?;
    if canon_meta.file_type().is_symlink() || canon_meta.uid() != peer_uid {
        return Err(format!(
            "caller uid {peer_uid} does not own canonical workspace {canonical:?}"
        ));
    }
    let (parent_dev, parent_ino) = if let Some(canon_parent) = canonical
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
    {
        let parent_meta = std::fs::symlink_metadata(canon_parent).map_err(|err| {
            format!("cannot inspect canonical parent directory of {canonical:?}: {err}")
        })?;
        if parent_meta.uid() != peer_uid {
            return Err(format!(
                "caller uid {peer_uid} does not own canonical parent directory of {canonical:?}"
            ));
        }
        (Some(parent_meta.dev()), Some(parent_meta.ino()))
    } else {
        (None, None)
    };
    Ok(crate::workspace_mgr::InitAuthorization::Pinned(
        crate::workspace_mgr::AuthorizedInitTarget {
            peer_uid,
            canonical_path: canonical,
            target_dev: canon_meta.dev(),
            target_ino: canon_meta.ino(),
            parent_dev,
            parent_ino,
        },
    ))
}

/// Auto-initialize a workspace if it is not yet registered.
/// Returns `Ok(None)` if the workspace is ready (already existed or was just initialized).
/// Returns `Ok(Some(Response))` with an error response if auto-init fails in a user-facing way.
async fn auto_init_workspace(
    state: &Arc<DaemonState>,
    workspace: &str,
    authorized: Option<&crate::workspace_mgr::InitAuthorization>,
) -> anyhow::Result<Option<Response>> {
    if state.resolve_workspace(workspace).await.is_some() {
        return Ok(None); // already initialized
    }
    tracing::info!(
        "workspace not initialized, auto-initializing: {}",
        workspace
    );
    let resp = crate::workspace_mgr::init_authorized(state, workspace, authorized).await?;
    match resp {
        Response::InitOk { ws_id } => {
            tracing::info!("auto-init completed: ws_id={}", ws_id);
            Ok(None)
        }
        // AlreadyInitialized is fine (race condition)
        Response::Error {
            code: ErrorCode::AlreadyInitialized,
            ..
        } => Ok(None),
        // Other errors: propagate as-is
        err_resp @ Response::Error { .. } => Ok(Some(err_resp)),
        // Unexpected response variant (should not happen)
        other => Ok(Some(other)),
    }
}

/// Handle the Status request inline: gather daemon info, workspace list, and filesystem usage.
async fn handle_status(
    state: &Arc<DaemonState>,
    workspace: Option<&str>,
) -> anyhow::Result<Response> {
    let uptime_secs = state.start_time.elapsed().as_secs();

    let workspaces = if let Some(ws_str) = workspace {
        // Single-workspace mode: resolve by ID, absolute path, or relative path
        let arc = match state.resolve_workspace(ws_str).await {
            Some(a) => a,
            None => {
                return Ok(Response::Error {
                    code: ErrorCode::WorkspaceNotFound,
                    message: format!("workspace not found: {}", ws_str),
                });
            }
        };
        // Detached-registration guard: reporting snapshot counts for a stale
        // subvolume would look healthy while the user's directory is not the
        // one being described. Global status stays unguarded so `recover
        // --all` can still enumerate detached workspaces to repair them.
        // During replay the registered path can already have moved. Status
        // must still identify the reserved workspace so it can be repaired.
        let pending = state.mutation_reserved(&arc.read().await.ws_id);
        if !pending {
            if let Some(resp) = state.detached_registration_error(&arc).await {
                return Ok(resp);
            }
        }

        let ws = arc.read().await;
        vec![WorkspaceInfo {
            ws_id: ws.ws_id.clone(),
            path: ws.path.to_string_lossy().to_string(),
            snapshot_count: ws.index.snapshots.len() as u32,
        }]
    } else {
        // Global mode: return all workspaces
        state.get_all_workspace_info().await
    };

    // Try to get filesystem usage; fallback to zeros on error (e.g., macOS)
    let (fs_total_bytes, fs_used_bytes) = match state.backend.get_usage().await {
        Ok((total, used)) => (total, used),
        Err(_) => (0, 0),
    };

    Ok(Response::StatusOk {
        report: StatusReport {
            uptime_secs,
            workspaces,
            fs_total_bytes,
            fs_used_bytes,
        },
    })
}

/// Handle the WatcherHealth request: name the workspaces running without a
/// live file watcher and report inotify queue overflows on the shared
/// watcher instance (#7233).
///
/// A dedicated request rather than a `StatusReport` field: the report
/// crosses the IPC in bincode frames, which encode positionally, so an
/// inserted field would break older clients and the cosh-ng mirror of the
/// status layout (#7592 review).
async fn handle_watcher_health(state: &Arc<DaemonState>) -> Response {
    // Watcher health: a workspace whose watcher failed to start (or was
    // never started) silently loses change detection unless something
    // names it (#7233).
    let workspaces_without_watcher: Vec<String> = state
        .get_all_workspace_info()
        .await
        .into_iter()
        .map(|ws| ws.ws_id)
        .filter(|ws_id| !state.has_watcher(ws_id))
        .collect();
    Response::WatcherHealthOk {
        workspaces_without_watcher,
        watcher_queue_overflows: crate::fs_watcher::shared_queue_overflows().unwrap_or(0),
    }
}

/// Handle the Config request: return the current daemon configuration.
fn handle_config(state: &Arc<DaemonState>) -> Response {
    Response::ConfigOk {
        config: build_config_report(state),
    }
}

fn build_config_report(state: &Arc<DaemonState>) -> ConfigReport {
    let cfg = state.config_snapshot();
    ConfigReport {
        mount_path: state.mount_path.to_string_lossy().to_string(),
        socket_path: state.socket_path.to_string_lossy().to_string(),
        log_level: cfg.log_level,
        auto_cleanup: cfg.auto_cleanup,
        auto_cleanup_keep: cfg.auto_cleanup_keep,
        auto_cleanup_interval_secs: cfg.auto_cleanup_interval_secs,
        health_check_interval_secs: cfg.health_check_interval_secs,
        img_size: cfg.img_size,
        img_max_percent: cfg.img_max_percent,
    }
}

/// Handle ConfigOverview: global cfg + ws override roll-up. Walks every ws
/// under read locks (cheap; no disk I/O — caller should reload first if alignment matters).
async fn handle_config_overview(state: &Arc<DaemonState>) -> Response {
    let config = build_config_report(state);
    let arcs = state.all_workspaces();
    let ws_total = arcs.len();
    let mut ws_with_override = 0;
    for arc in arcs {
        let ws = arc.read().await;
        if !ws.policy.is_empty() {
            ws_with_override += 1;
        }
    }
    Response::ConfigOverviewOk {
        config,
        ws_total,
        ws_with_override,
    }
}

/// Handle the ReloadConfig request: re-read config file and update runtime config.
///
/// NOTE: BtrfsLoop image fields (`img_size`, `img_max_percent`) take effect
/// only during daemon bootstrap. If they differ from the currently loaded values, a
/// warning is emitted to tell the operator that a daemon restart is required for the
/// new values to be applied (via img resize at bootstrap).
///
/// Also rescans every workspace's `policy.toml` so out-of-band edits take
/// effect on reload. Per-ws policies are reloaded **before** the global cfg:
/// the resulting window is `(old cfg, new per-ws)`, which can only over-keep
/// (recoverable), never over-delete.
async fn handle_reload_config(state: &Arc<DaemonState>) -> Response {
    match load_config_file(std::path::Path::new(CONFIG_FILE_PATH)) {
        Ok(file_config) => {
            // Phase 1: refresh per-ws policies (global cfg still OLD — safe,
            // per-ws layers on any global).
            let failures = state.reload_all_workspace_policies().await;
            // Phase 2: apply new global cfg.
            apply_global_config(state, &file_config);
            // Push notification to scheduler loops: break their current sleep
            // (or wake them from a disabled state) so the new config takes
            // effect immediately instead of on the next polling boundary.
            state.config_notify.notify_waiters();
            state.advisory_notify.notify_one();
            if !failures.is_empty() {
                let details = failures
                    .iter()
                    .map(|(ws_id, error)| format!("{ws_id}: {error}"))
                    .collect::<Vec<_>>()
                    .join("; ");
                return Response::Error {
                    code: ErrorCode::InternalError,
                    message: format!(
                        "Failed to reload {} workspace policy file(s): {details}. Valid global and other workspace policies were applied; failed workspaces retain their live in-memory policies.",
                        failures.len()
                    ),
                };
            }
            Response::ReloadConfigOk {
                config: build_config_report(state),
                file: Some(file_config),
            }
        }
        Err(e) => Response::Error {
            code: ErrorCode::InternalError,
            message: format!("Failed to reload config: {}", e),
        },
    }
}

/// Reload one workspace's `policy.toml` — `config -w <ws>` view alignment.
async fn handle_reload_workspace_policy(state: &Arc<DaemonState>, workspace: &str) -> Response {
    let ctx = match resolve_ws_for_policy(state, workspace).await {
        Ok(c) => c,
        Err(resp) => return resp,
    };
    match state.reload_workspace_policy(&ctx.ws_id).await {
        Some(Ok(())) => {
            state.config_notify.notify_waiters();
            Response::ReloadConfigOk {
                config: build_config_report(state),
                // Global file untouched by a per-workspace reload.
                file: None,
            }
        }
        Some(Err(error)) => Response::Error {
            code: ErrorCode::InternalError,
            message: format!(
                "Failed to reload policy for workspace {}: {error}; preserving live in-memory policy. The config view may not match policy.toml.",
                ctx.ws_id
            ),
        },
        None => Response::Error {
            code: ErrorCode::WorkspaceNotFound,
            message: format!(
                "Workspace {} disappeared while reloading its policy",
                ctx.ws_id
            ),
        },
    }
}

/// Reload only the global config — `config -g` view alignment, no per-ws walk.
fn handle_reload_global_config(state: &Arc<DaemonState>) -> Response {
    match load_config_file(std::path::Path::new(CONFIG_FILE_PATH)) {
        Ok(file_config) => {
            apply_global_config(state, &file_config);
            state.config_notify.notify_waiters();
            state.advisory_notify.notify_one();
            Response::ReloadConfigOk {
                config: build_config_report(state),
                file: Some(file_config),
            }
        }
        Err(e) => Response::Error {
            code: ErrorCode::InternalError,
            message: format!("Failed to reload config: {}", e),
        },
    }
}

/// Apply a freshly-loaded `file_config` to the daemon's in-memory state.
/// Caller notifies the scheduler loops after applying the configuration.
fn apply_global_config(state: &Arc<DaemonState>, file_config: &FileConfig) {
    let mut cfg = match state.config.write() {
        Ok(g) => g,
        Err(poisoned) => {
            tracing::warn!("config RwLock poisoned; reload taking write guard anyway");
            poisoned.into_inner()
        }
    };
    cfg.auto_cleanup = file_config.auto_cleanup.unwrap_or(DEFAULT_AUTO_CLEANUP);
    cfg.auto_cleanup_keep = file_config
        .auto_cleanup_keep
        .clone()
        .unwrap_or_else(default_auto_cleanup_keep);
    cfg.auto_cleanup_interval_secs = file_config
        .auto_cleanup_interval_secs
        .unwrap_or(DEFAULT_AUTO_CLEANUP_INTERVAL_SECS);
    cfg.health_check_interval_secs = file_config
        .health_check_interval_secs
        .unwrap_or(DEFAULT_HEALTH_CHECK_INTERVAL_SECS);
    cfg.backend_type = file_config.backend.r#type.clone();

    let new_btrfs_mount = file_config
        .backend
        .btrfs_base
        .as_ref()
        .and_then(|b| b.btrfs_mount.as_ref());
    if new_btrfs_mount != cfg.btrfs_mount.as_ref() {
        tracing::warn!(
            "BtrfsBase btrfs_mount changed from {:?} to {:?}; restart ws-ckpt to apply. \
             The active storage root is unchanged until restart.",
            cfg.btrfs_mount,
            new_btrfs_mount
        );
    }

    // img_* are bootstrap-only: warn if changed but don't mutate cfg
    // (loop image size is fixed until the next restart, where
    // bootstrap reconciles target = min(img_size GiB, total * pct/100)).
    let btrfs_loop = file_config.backend.btrfs_loop.as_ref();
    let new_img_size = btrfs_loop
        .and_then(|b| b.img_size)
        .unwrap_or(DEFAULT_IMG_SIZE_GB);
    let new_img_max_percent = btrfs_loop
        .and_then(|b| b.img_max_percent)
        .unwrap_or(DEFAULT_IMG_MAX_PERCENT * 100.0);
    if new_img_size != cfg.img_size
        || (new_img_max_percent - cfg.img_max_percent).abs() > f64::EPSILON
    {
        tracing::warn!(
            "BtrfsLoop image sizing changed in config file (img_size: {} -> {} GB, \
             img_max_percent: {} -> {}). These are bootstrap-only settings; \
             restart ws-ckpt daemon to apply the new target \
             min(img_size GB, total * img_max_percent%).",
            cfg.img_size,
            new_img_size,
            cfg.img_max_percent,
            new_img_max_percent,
        );
    }

    tracing::info!(
        "Config reloaded: auto_cleanup={}, keep={}, cleanup_interval={}s, health_interval={}s \
         (img fields are bootstrap-only; restart required to apply)",
        cfg.auto_cleanup,
        cfg.auto_cleanup_keep,
        cfg.auto_cleanup_interval_secs,
        cfg.health_check_interval_secs,
    );
}

/// Snapshot global config once and derive both `global` and `effective` from
/// it, so a concurrent `ReloadConfig` can't break `effective = local.or(global)`.
fn render_views(
    state: &Arc<DaemonState>,
    local: &WorkspacePolicy,
) -> (EffectivePolicy, GlobalPolicySnapshot) {
    let cfg_snapshot: DaemonConfig = state.config_snapshot();
    let effective = local.effective_for(&cfg_snapshot);
    let global = GlobalPolicySnapshot::from_config(&cfg_snapshot);
    (effective, global)
}

/// Bundle of values every policy handler needs: the ws Arc (for tiny
/// read/write locks downstream), its stable identifiers, and the per-ws
/// `policy_io_mu` Arc that PATCH/RESET serialize fsync on.
struct PolicyCtx {
    arc: Arc<tokio::sync::RwLock<crate::state::WorkspaceState>>,
    ws_id: String,
    index_dir: std::path::PathBuf,
    policy_io_mu: Arc<tokio::sync::Mutex<()>>,
    // Prevent recover/re-init from replacing this registration during policy I/O.
    _mutation_guard: tokio::sync::OwnedMutexGuard<()>,
}

/// Resolve `workspace` → [`PolicyCtx`], or return a ready-to-send
/// `WorkspaceNotFound` Response. One tiny read lock snapshots ws_id +
/// `policy_io_mu` Arc, so all 4 policy handlers (Get / Reset / Patch /
/// ReloadWorkspacePolicy) share the same boilerplate.
#[allow(clippy::result_large_err)]
async fn resolve_ws_for_policy(
    state: &Arc<DaemonState>,
    workspace: &str,
) -> Result<PolicyCtx, Response> {
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => {
            return Err(Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                message: format!("workspace not found: {}", workspace),
            });
        }
    };
    let Some((_, mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await else {
        return Err(Response::Error {
            code: ErrorCode::WorkspaceNotFound,
            message: format!("workspace not found: {}", workspace),
        });
    };
    if let Some(error) = state.detached_registration_error(&arc).await {
        return Err(error);
    }
    let (ws_id, policy_io_mu) = {
        let ws = arc.read().await;
        (ws.ws_id.clone(), ws.policy_io_mu.clone())
    };
    let index_dir = state.index_dir(&ws_id);
    Ok(PolicyCtx {
        arc,
        ws_id,
        index_dir,
        policy_io_mu,
        _mutation_guard: mutation_guard,
    })
}

/// Handle `GetWorkspacePolicy`: return effective + local + global views
/// (one cfg snapshot keeps `effective` and `global` consistent).
async fn handle_get_workspace_policy(state: &Arc<DaemonState>, workspace: &str) -> Response {
    let ctx = match resolve_ws_for_policy(state, workspace).await {
        Ok(c) => c,
        Err(resp) => return resp,
    };
    let local = ctx.arc.read().await.policy.clone();
    let (effective, global) = render_views(state, &local);
    Response::WorkspacePolicyOk {
        ws_id: ctx.ws_id,
        effective,
        local,
        global,
    }
}

/// Persist the file on a blocking worker without holding the workspace RwLock.
async fn save_policy_blocking(
    index_dir: std::path::PathBuf,
    new_policy: WorkspacePolicy,
) -> Result<(), String> {
    crate::pending_writes::spawn_blocking(move || {
        save_workspace_policy(&index_dir, &new_policy)
            .map_err(|e| format!("save policy.toml: {}", e))
    })
    .await
    .map_err(|e| format!("blocking-task join error: {}", e))?
}

/// Delete the per-ws `policy.toml`; same spawn_blocking discipline as [`save_policy_blocking`].
async fn delete_policy_blocking(index_dir: std::path::PathBuf) -> Result<(), String> {
    crate::pending_writes::spawn_blocking(move || {
        delete_workspace_policy(&index_dir).map_err(|e| format!("delete policy.toml: {}", e))
    })
    .await
    .map_err(|e| format!("blocking-task join error: {}", e))?
}

/// Handle `ResetWorkspacePolicy`: always unlink `policy.toml` (idempotent) and
/// clear the in-memory override — memory and disk can drift, never short-circuit on memory alone.
///
/// Lock discipline (see [[ws-lock-no-fs-loops]]): the ws RwLock is held ONLY
/// for in-memory commit; the unlink + parent fsync runs unlocked. PATCH/RESET
/// serialization uses `policy_io_mu` under the workspace mutation lock so
/// recovery cannot invalidate the registration during policy persistence.
async fn handle_reset_workspace_policy(state: &Arc<DaemonState>, workspace: &str) -> Response {
    let ctx = match resolve_ws_for_policy(state, workspace).await {
        Ok(c) => c,
        Err(resp) => return resp,
    };

    let io_guard = ctx.policy_io_mu.clone().lock_owned().await;
    commit_policy(state, ctx, io_guard, None).await
}

/// Handle `PatchWorkspacePolicy`: server-side read-modify-write per field
/// killing the lost-update race of the CLI's old GET→modify→SET.
///
/// Lock discipline (see [[ws-lock-no-fs-loops]]): the ws RwLock is held only
/// for the few-microsecond memory ops (read snapshot, then write commit).
/// The fsync+rename+parent-fsync runs WITHOUT the ws lock, under a per-ws
/// narrow `policy_io_mu` that serializes PATCH/RESET against each other but
/// does not block checkpoint/list/status. Order is fs-first, memory-second:
/// if `save_policy_blocking` errors we return without touching memory, so
/// memory never leads disk (no rollback needed).
async fn handle_patch_workspace_policy(
    state: &Arc<DaemonState>,
    workspace: &str,
    auto_cleanup: PolicyFieldOp<bool>,
    auto_cleanup_keep: PolicyFieldOp<ws_ckpt_common::CleanupRetention>,
) -> Response {
    let ctx = match resolve_ws_for_policy(state, workspace).await {
        Ok(c) => c,
        Err(resp) => return resp,
    };

    // (1) Serialize PATCH/RESET on this ws via the narrow mutex; concurrent
    //     readers/checkpoint on the ws RwLock are NOT blocked by this.
    let io_guard = ctx.policy_io_mu.clone().lock_owned().await;

    // (2) Tiny read lock: failsafe gate + snapshot for read-modify-write.
    //     Held under io_guard, so two PATCHes can't both observe stale state
    //     and race to write.
    let (mut new_policy, failsafe) = {
        let ws = ctx.arc.read().await;
        (ws.policy.clone(), ws.policy_failsafe)
    };

    // Refuse: in-memory policy is a fail-safe synthetic, not the user's truth.
    // Patching from it would persist the synthetic as truth (e.g. silently
    // turning auto_cleanup=true on disk into false). Force reload/reset first.
    if failsafe {
        return Response::Error {
            code: ErrorCode::InternalError,
            message: format!(
                "workspace {} has a fail-safe policy in memory (real policy.toml \
                 was unreadable at startup). Patching now would overwrite the \
                 on-disk policy with the fail-safe value. Run `ws-ckpt reload` \
                 to re-read the file, or `ws-ckpt config -w {} --reset` to \
                 discard the on-disk override and restart from inherit-global.",
                ctx.ws_id, ctx.ws_id
            ),
        };
    }

    new_policy.auto_cleanup = auto_cleanup.apply(new_policy.auto_cleanup);
    new_policy.auto_cleanup_keep = auto_cleanup_keep.apply(new_policy.auto_cleanup_keep);

    commit_policy(state, ctx, io_guard, Some(new_policy)).await
}

/// Keep both locks through publication. Otherwise cancelling the handler
/// after the disk update lets an active cleanup pass use the previous policy.
async fn commit_policy(
    state: &Arc<DaemonState>,
    ctx: PolicyCtx,
    io_guard: tokio::sync::OwnedMutexGuard<()>,
    update: Option<WorkspacePolicy>,
) -> Response {
    let daemon = state.clone();
    let commit = state.pending_writes.track(async move {
        let _guards = (ctx._mutation_guard, io_guard);
        // An empty patch still writes TOML. Only a reset removes the file.
        let result = match &update {
            Some(policy) => save_policy_blocking(ctx.index_dir, policy.clone())
                .await
                .map_err(|e| format!("Failed to persist policy.toml: {}", e)),
            None => delete_policy_blocking(ctx.index_dir)
                .await
                .map_err(|e| format!("Failed to delete policy.toml: {}", e)),
        };
        if let Err(message) = result {
            return Response::Error {
                code: ErrorCode::InternalError,
                message,
            };
        }

        let reset = update.is_none();
        let local = update.unwrap_or_default();
        #[cfg(test)]
        daemon.policy_commit_ready.notify_waiters();
        {
            let mut ws = ctx.arc.write().await;
            ws.policy = local.clone();
            if reset {
                ws.policy_failsafe = false;
            }
        }
        let (effective, global) = render_views(&daemon, &local);
        daemon.config_notify.notify_waiters();
        Response::WorkspacePolicyOk {
            ws_id: ctx.ws_id,
            effective,
            local,
            global,
        }
    });
    tokio::spawn(commit)
        .await
        .unwrap_or_else(|e| Response::Error {
            code: ErrorCode::InternalError,
            message: format!("policy commit task failed: {}", e),
        })
}

/// Return the most recent complete daemon-side sample without waiting on workspace locks.
async fn handle_health_advisory(state: &Arc<DaemonState>) -> Response {
    match state.health_advisory_snapshot() {
        Some(sample) => Response::HealthAdvisoryOk {
            over_limit_workspace_count: sample.over_limit_workspace_count,
            fs_total_bytes: sample.fs_total_bytes,
            fs_used_bytes: sample.fs_used_bytes,
        },
        None => Response::Error {
            code: ErrorCode::InternalError,
            message: "health advisory sample is unavailable or stale".to_string(),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use ws_ckpt_common::backend::StorageBackend;
    use ws_ckpt_common::{CleanupRetention, DaemonConfig, ErrorCode, Request, Response};

    // ── legacy IPC snapshot-id validation (#4415) ──

    /// Stand-in backend that honours the trait's join contract
    /// (`snapshots_root/ws_id/<id>`) with plain filesystem calls and records
    /// every id it was handed, so an id that survives the dispatcher can be
    /// observed escaping the per-workspace snapshot namespace without a real
    /// btrfs mount. `init_workspace` mirrors the real backends' layout swap
    /// (directory aside, subvolume in place, symlink back) so the
    /// detached-registration and liveness guards accept the registration.
    struct JoinRecordingBackend {
        data_root_path: PathBuf,
        snapshots_root_path: PathBuf,
        creates: std::sync::Mutex<Vec<String>>,
        deletes: std::sync::Mutex<Vec<String>>,
        rollbacks: std::sync::Mutex<Vec<String>>,
        diffs: std::sync::Mutex<Vec<String>>,
    }

    impl JoinRecordingBackend {
        fn new(root: &std::path::Path) -> Self {
            Self {
                data_root_path: root.join("mount/data"),
                snapshots_root_path: root.join("mount/snapshots"),
                creates: std::sync::Mutex::new(Vec::new()),
                deletes: std::sync::Mutex::new(Vec::new()),
                rollbacks: std::sync::Mutex::new(Vec::new()),
                diffs: std::sync::Mutex::new(Vec::new()),
            }
        }

        fn create_ids(&self) -> Vec<String> {
            self.creates.lock().unwrap().clone()
        }

        fn delete_ids(&self) -> Vec<String> {
            self.deletes.lock().unwrap().clone()
        }

        /// Every `from` id a diff/preview call was handed, in call order.
        fn diff_from_ids(&self) -> Vec<String> {
            self.diffs.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl StorageBackend for JoinRecordingBackend {
        fn backend_type(&self) -> ws_ckpt_common::backend::BackendType {
            ws_ckpt_common::backend::BackendType::BtrfsBase
        }
        fn data_root(&self) -> &std::path::Path {
            &self.data_root_path
        }
        fn snapshots_root(&self) -> &std::path::Path {
            &self.snapshots_root_path
        }
        async fn init_workspace(
            &self,
            original_path: &str,
            ws_id: &str,
        ) -> anyhow::Result<ws_ckpt_common::WorkspaceInfo> {
            let original = std::path::Path::new(original_path);
            assert!(original.is_dir(), "init needs a real workspace directory");
            let subvol = self.data_root().join(ws_id);
            tokio::fs::create_dir_all(&subvol).await?;
            tokio::fs::create_dir_all(self.snapshots_root().join(ws_id)).await?;
            let backup = original.with_file_name(format!(
                ".{}.ma19-init-backup",
                original
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("ws")
            ));
            tokio::fs::rename(original, &backup).await?;
            tokio::fs::copy(backup.join("payload"), subvol.join("payload")).await?;
            tokio::fs::symlink(&subvol, original).await?;
            tokio::fs::remove_dir_all(&backup).await?;
            Ok(ws_ckpt_common::WorkspaceInfo {
                ws_id: ws_id.to_string(),
                path: original_path.to_string(),
                snapshot_count: 0,
            })
        }
        async fn create_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
            self.creates.lock().unwrap().push(snapshot_id.to_string());
            tokio::fs::create_dir_all(self.snapshots_root().join(ws_id).join(snapshot_id)).await?;
            Ok(())
        }
        async fn rollback(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<PathBuf> {
            self.rollbacks.lock().unwrap().push(snapshot_id.to_string());
            Ok(self.data_root().join(ws_id))
        }
        async fn delete_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
            self.deletes.lock().unwrap().push(snapshot_id.to_string());
            tokio::fs::remove_dir_all(self.snapshots_root().join(ws_id).join(snapshot_id)).await?;
            Ok(())
        }
        async fn recover_workspace(&self, _: &str, _: &str) -> anyhow::Result<Vec<String>> {
            unimplemented!()
        }
        async fn diff(
            &self,
            _: &str,
            from: &str,
            _: Option<&str>,
        ) -> anyhow::Result<Vec<ws_ckpt_common::DiffEntry>> {
            self.diffs.lock().unwrap().push(from.to_string());
            Ok(Vec::new())
        }
        async fn cleanup_snapshots(
            &self,
            _: &str,
            _: &[String],
        ) -> anyhow::Result<Vec<(String, ws_ckpt_common::backend::SnapshotDeleteOutcome)>> {
            unimplemented!()
        }
        async fn fork(&self, _: &str, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
        }
        async fn gc_generations(
            &self,
            _: &str,
        ) -> anyhow::Result<ws_ckpt_common::backend::GcResult> {
            unimplemented!()
        }
        async fn check_environment(
            &self,
        ) -> anyhow::Result<ws_ckpt_common::backend::EnvironmentStatus> {
            unimplemented!()
        }
        async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
            Ok((1 << 40, 1 << 30))
        }
    }

    fn legacy_id_state(
        temp: &std::path::Path,
        backend: Arc<dyn StorageBackend>,
    ) -> Arc<DaemonState> {
        Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: temp.join("configured-mount"),
                ..test_config()
            },
            backend,
            temp.join("state"),
        ))
    }

    /// A real, non-empty workspace directory the stub backend can adopt.
    fn legacy_workspace(temp: &std::path::Path) -> std::path::PathBuf {
        let ws = temp.join("repo");
        std::fs::create_dir_all(&ws).unwrap();
        std::fs::write(ws.join("payload"), b"workspace data").unwrap();
        ws
    }

    fn checkpoint_request(workspace: &std::path::Path, id: &str) -> Request {
        Request::Checkpoint {
            workspace: workspace.to_string_lossy().into_owned(),
            id: id.to_string(),
            message: None,
            metadata: None,
            pin: false,
        }
    }

    fn expect_invalid_path(response: Response, context: &str) {
        match response {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InvalidPath, "{context}: {message}");
            }
            other => panic!("{context}: expected InvalidPath, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn legacy_checkpoint_refuses_a_traversal_id_before_any_mutation() {
        // #4415's core shape: through the 0666 socket any local caller could
        // hand the daemon an id that joins outside the per-workspace snapshot
        // namespace. The real btrfs backends now refuse non-single-component
        // ids at the join, but only after workspace resolution, auto-init and
        // an index lookup have already run on the raw id; a dispatcher-level
        // refusal must fire before any of that.
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
        let state = legacy_id_state(temp.path(), backend.clone());
        let ws = legacy_workspace(temp.path());

        let response = dispatch(&state, checkpoint_request(&ws, "../escape")).await;

        expect_invalid_path(response, "traversal checkpoint id");
        assert!(
            backend.create_ids().is_empty(),
            "no snapshot may be created for a traversal id"
        );
        assert!(
            !temp.path().join("mount/snapshots/escape").exists(),
            "the joined path must never escape the per-workspace snapshot namespace"
        );
        assert!(
            state.all_workspaces().is_empty(),
            "an unsafe id must not even auto-initialize the workspace"
        );
    }

    #[tokio::test]
    async fn checkpoint_refuses_control_ids_before_auto_init() {
        for id in [
            "evil\nINJECTED-ROW",
            "tab\there",
            "carriage\rreturn",
            "esc\u{1b}[31m",
            "del\u{7f}",
            "c1\u{85}",
        ] {
            let temp = tempfile::tempdir().unwrap();
            let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
            let state = legacy_id_state(temp.path(), backend.clone());
            let ws = legacy_workspace(temp.path());

            let response = dispatch(&state, checkpoint_request(&ws, id)).await;
            match response {
                Response::Error { code, message } => {
                    assert_eq!(code, ErrorCode::InvalidPath, "{id:?}");
                    assert!(message.contains("control characters"), "{message}");
                    assert!(!message.chars().any(char::is_control), "{message:?}");
                }
                other => panic!("expected rejection for {id:?}, got {other:?}"),
            }
            assert!(backend.create_ids().is_empty());
            assert!(state.all_workspaces().is_empty());
            assert!(!ws.symlink_metadata().unwrap().file_type().is_symlink());
            assert_eq!(
                std::fs::read(ws.join("payload")).unwrap(),
                b"workspace data"
            );
            assert!(!backend.data_root().exists());
            assert!(!backend.snapshots_root().exists());
        }
    }

    #[tokio::test]
    async fn legacy_checkpoint_refuses_blank_and_live_marker_ids() {
        // Both shapes pass the backend's single-component check today: a
        // whitespace-only id records a snapshot no CLI can address, and
        // `__live__` collides with the sentinel the index's DAG code
        // special-cases for the writable subvolume.
        for id in [" ", ws_ckpt_common::LIVE_CHILD] {
            let temp = tempfile::tempdir().unwrap();
            let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
            let state = legacy_id_state(temp.path(), backend.clone());
            let ws = legacy_workspace(temp.path());

            let response = dispatch(&state, checkpoint_request(&ws, id)).await;

            expect_invalid_path(response, "blank/live-marker checkpoint id");
            assert!(
                backend.create_ids().is_empty(),
                "no record may be created for {id:?}"
            );
            assert!(
                state.all_workspaces().is_empty(),
                "an unsafe id must not even auto-initialize the workspace"
            );
        }
    }

    #[tokio::test]
    async fn legacy_delete_of_a_pre_poisoned_traversal_key_spares_the_victim() {
        // An index poisoned before the backend choke point existed (or on a
        // deployment without it) still holds traversal keys. Deleting such a
        // key must be refused at the dispatcher: the delete path resolves the
        // joined path with `try_exists` before the backend's own refusal, and
        // a backend bound only by the join contract would remove whatever the
        // key addresses.
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
        let state = legacy_id_state(temp.path(), backend.clone());

        let subvol = temp.path().join("mount/data/ws-victim");
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("payload"), b"live").unwrap();
        // The per-workspace snapshot namespace must exist so the joined
        // traversal path resolves through it to the victim below.
        std::fs::create_dir_all(temp.path().join("mount/snapshots/ws-victim")).unwrap();
        let ws_link = temp.path().join("repo-link");
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();

        let mut index = ws_ckpt_common::SnapshotIndex::new(ws_link.clone());
        index.snapshots.insert(
            "../../victim".to_string(),
            ws_ckpt_common::SnapshotMeta {
                message: None,
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        state
            .register_workspace("ws-victim".to_string(), ws_link, index)
            .unwrap();

        // The directory the poisoned key addresses through the join.
        let victim = temp.path().join("mount/victim");
        std::fs::create_dir_all(&victim).unwrap();
        std::fs::write(victim.join("keep"), b"precious").unwrap();

        let response = dispatch(
            &state,
            Request::Delete {
                workspace: Some("ws-victim".to_string()),
                snapshot: "../../victim".to_string(),
                force: false,
            },
        )
        .await;

        expect_invalid_path(response, "delete of a poisoned traversal key");
        assert!(
            victim.join("keep").exists(),
            "the directory the poisoned key addresses must survive"
        );
        assert!(
            backend.delete_ids().is_empty(),
            "the backend must never be handed a traversal id"
        );
    }

    #[tokio::test]
    async fn every_legacy_arm_refuses_unsafe_ids_before_workspace_resolution() {
        let temp = tempfile::tempdir().unwrap();
        let state = legacy_id_state(
            temp.path(),
            Arc::new(JoinRecordingBackend::new(temp.path())),
        );
        let ws = legacy_workspace(temp.path()).to_string_lossy().into_owned();

        let requests = [
            Request::Checkpoint {
                workspace: ws.clone(),
                id: "a/b".to_string(),
                message: None,
                metadata: None,
                pin: false,
            },
            Request::Delete {
                workspace: Some(ws.clone()),
                snapshot: "..".to_string(),
                force: false,
            },
            Request::Delete {
                workspace: None,
                snapshot: "../escape".to_string(),
                force: false,
            },
            Request::Rollback {
                workspace: ws.clone(),
                to: Some("./x".to_string()),
                num_ancestors: None,
            },
            // Blank references stay refused at the boundary: no CLI-reachable
            // query is blank, and blank ids are the poison family the id
            // validator rejects (`.`, `..` and `__live__` references pass the
            // boundary instead — see the prefix-resolution regression tests).
            Request::Rollback {
                workspace: ws.clone(),
                to: Some(" ".to_string()),
                num_ancestors: None,
            },
            Request::RollbackPreview {
                workspace: ws.clone(),
                to: Some("a\\b".to_string()),
                num_ancestors: None,
            },
            Request::Diff {
                workspace: ws.clone(),
                from: "\0".to_string(),
                to: None,
            },
            Request::Diff {
                workspace: ws,
                from: "ok".to_string(),
                to: Some("../x".to_string()),
            },
        ];
        for request in requests {
            let response = dispatch(&state, request).await;
            expect_invalid_path(response, "unsafe id on a legacy arm");
        }
    }

    /// Minimal valid snapshot record for stub indexes; `parent_id` drives the
    /// ancestor walk.
    fn stub_meta(parent_id: Option<&str>) -> ws_ckpt_common::SnapshotMeta {
        ws_ckpt_common::SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: parent_id.map(str::to_string),
            child_ids: vec![],
        }
    }

    /// Register a stub workspace whose live subvolume, registration symlink
    /// and snapshot index exist, so preview/diff requests run the full
    /// resolution flow (bootstrap → workspace resolution → liveness guard →
    /// prefix resolution → backend) against `JoinRecordingBackend`.
    /// `build_index` populates the snapshot index before registration.
    fn register_stub_workspace_with(
        temp: &std::path::Path,
        state: &DaemonState,
        ws_id: &str,
        build_index: impl FnOnce(&mut ws_ckpt_common::SnapshotIndex),
    ) {
        let subvol = temp.join("mount/data").join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("payload"), b"live").unwrap();
        std::fs::create_dir_all(temp.join("mount/snapshots").join(ws_id)).unwrap();
        let ws_link = temp.join(format!("repo-{ws_id}"));
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();

        let mut index = ws_ckpt_common::SnapshotIndex::new(ws_link.clone());
        build_index(&mut index);
        state
            .register_workspace(ws_id.to_string(), ws_link, index)
            .unwrap();
    }

    /// Register a stub workspace with a flat index (no head, no parent
    /// chains) holding `snapshot_ids`.
    fn register_stub_workspace(
        temp: &std::path::Path,
        state: &DaemonState,
        ws_id: &str,
        snapshot_ids: &[&str],
    ) {
        register_stub_workspace_with(temp, state, ws_id, |index| {
            for id in snapshot_ids {
                index.snapshots.insert(id.to_string(), stub_meta(None));
            }
        });
    }

    #[tokio::test]
    async fn legacy_control_ids_remain_addressable() {
        for id in [
            "evil\nINJECTED-ROW",
            "tab\there",
            "esc\u{1b}[31m",
            "c1\u{85}",
        ] {
            let temp = tempfile::tempdir().unwrap();
            let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
            let state = legacy_id_state(temp.path(), backend.clone());
            register_stub_workspace(temp.path(), &state, "ws-controls", &[id, "normal"]);
            let snapshot = backend.snapshots_root().join("ws-controls").join(id);
            std::fs::create_dir_all(&snapshot).unwrap();

            let preview = dispatch(
                &state,
                Request::RollbackPreview {
                    workspace: "ws-controls".into(),
                    to: Some(id.into()),
                    num_ancestors: None,
                },
            )
            .await;
            assert!(matches!(preview, Response::RollbackPreviewOk { to, .. } if to == id));
            let diff = dispatch(
                &state,
                Request::Diff {
                    workspace: "ws-controls".into(),
                    from: id.into(),
                    to: None,
                },
            )
            .await;
            assert!(matches!(diff, Response::DiffOk { .. }));
            assert_eq!(
                backend.diff_from_ids(),
                vec![id.to_string(), id.to_string()]
            );

            let rollback = dispatch(
                &state,
                Request::Rollback {
                    workspace: "ws-controls".into(),
                    to: Some(id.into()),
                    num_ancestors: None,
                },
            )
            .await;
            assert!(matches!(rollback, Response::RollbackOk { to, .. } if to == id));
            assert_eq!(*backend.rollbacks.lock().unwrap(), vec![id.to_string()]);

            let delete = dispatch(
                &state,
                Request::Delete {
                    workspace: Some("ws-controls".into()),
                    snapshot: id.into(),
                    force: false,
                },
            )
            .await;
            assert!(matches!(delete, Response::DeleteOk { .. }), "{delete:?}");
            assert_eq!(backend.delete_ids(), vec![id.to_string()]);
            assert!(!snapshot.exists());
            let ws = state.resolve_workspace("ws-controls").await.unwrap();
            let ws = ws.read().await;
            assert!(!ws.index.snapshots.contains_key(id));
            assert!(ws.index.snapshots.contains_key("normal"));
        }
    }

    #[tokio::test]
    async fn a_live_marker_prefix_still_resolves_to_a_legitimate_snapshot() {
        // Regression for the P2 review finding: `__live__backup` is a valid
        // snapshot id before and after the boundary guard, and `__live__` is
        // its unique prefix — a query the CLI parser has always accepted and
        // `resolve_by_prefix` has always expanded. Rejecting the reference
        // itself as the reserved marker broke that lookup; only the resolved
        // final id is subject to the reserved-marker rule.
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
        let state = legacy_id_state(temp.path(), backend.clone());
        register_stub_workspace(temp.path(), &state, "ws-live", &["__live__backup"]);

        let response = dispatch(
            &state,
            Request::RollbackPreview {
                workspace: "ws-live".to_string(),
                to: Some(ws_ckpt_common::LIVE_CHILD.to_string()),
                num_ancestors: None,
            },
        )
        .await;
        match response {
            Response::RollbackPreviewOk { to, .. } => assert_eq!(to, "__live__backup"),
            other => panic!("expected RollbackPreviewOk, got {other:?}"),
        }

        let response = dispatch(
            &state,
            Request::Diff {
                workspace: "ws-live".to_string(),
                from: ws_ckpt_common::LIVE_CHILD.to_string(),
                to: None,
            },
        )
        .await;
        match response {
            Response::DiffOk { .. } => {}
            other => panic!("expected DiffOk, got {other:?}"),
        }

        assert_eq!(
            backend.diff_from_ids(),
            vec!["__live__backup".to_string(), "__live__backup".to_string()],
            "the backend must only ever see the resolved id, never the raw reference"
        );
    }

    #[tokio::test]
    async fn a_prefix_reference_cannot_revive_a_poisoned_index_key() {
        // The boundary check on lookup references is deliberately permissive
        // (a reference may be a unique prefix), so the resolved key re-passes
        // the full id validation before it drives any backend call. Each
        // (poisoned key, reference) pair below addresses an index key that
        // predates the backend choke point; the reference itself is a shape
        // the boundary accepts, and the refusal must come from the resolved
        // id — with the backend never seeing either string.
        for (poisoned, reference) in [
            ("__live__", "__live__"),
            ("..", ".."),
            ("../victim", ".."),
            ("snap/../../victim", "snap"),
        ] {
            let temp = tempfile::tempdir().unwrap();
            let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
            let state = legacy_id_state(temp.path(), backend.clone());
            register_stub_workspace(temp.path(), &state, "ws-poison", &[poisoned]);

            let response = dispatch(
                &state,
                Request::RollbackPreview {
                    workspace: "ws-poison".to_string(),
                    to: Some(reference.to_string()),
                    num_ancestors: None,
                },
            )
            .await;
            expect_invalid_path(response, "preview of a poisoned key by reference");

            let response = dispatch(
                &state,
                Request::Diff {
                    workspace: "ws-poison".to_string(),
                    from: reference.to_string(),
                    to: None,
                },
            )
            .await;
            expect_invalid_path(response, "diff of a poisoned key by reference");

            assert!(
                backend.diff_from_ids().is_empty(),
                "the backend must never see the poisoned key {poisoned:?} or the reference {reference:?}"
            );
        }
    }

    #[tokio::test]
    async fn ancestor_selection_refuses_poisoned_index_keys() {
        // `ancestor(n)` returns index keys verbatim (n=1 is the head
        // itself), so the num_ancestors branch of `resolve_rollback_target`
        // re-validates the selected key too: an index poisoned before the
        // guard existed must not smuggle `__live__` or `..` into the backend
        // rollback/preview join through `-n`, while the same key addressed
        // by name is refused.
        fn poisoned_head(index: &mut ws_ckpt_common::SnapshotIndex) {
            index
                .snapshots
                .insert(ws_ckpt_common::LIVE_CHILD.to_string(), stub_meta(None));
            index.head = Some(ws_ckpt_common::LIVE_CHILD.to_string());
        }
        fn poisoned_midchain(index: &mut ws_ckpt_common::SnapshotIndex) {
            index
                .snapshots
                .insert(ws_ckpt_common::LIVE_CHILD.to_string(), stub_meta(None));
            index.snapshots.insert(
                "snap-2".to_string(),
                stub_meta(Some(ws_ckpt_common::LIVE_CHILD)),
            );
            index.head = Some("snap-2".to_string());
        }

        for (case, build_index, n) in [
            (
                "poisoned head",
                poisoned_head as fn(&mut ws_ckpt_common::SnapshotIndex),
                1u32,
            ),
            ("poisoned mid-chain", poisoned_midchain, 2),
        ] {
            let temp = tempfile::tempdir().unwrap();
            let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
            let state = legacy_id_state(temp.path(), backend.clone());
            register_stub_workspace_with(temp.path(), &state, "ws-ancestor", build_index);

            let response = dispatch(
                &state,
                Request::RollbackPreview {
                    workspace: "ws-ancestor".to_string(),
                    to: None,
                    num_ancestors: Some(n),
                },
            )
            .await;
            expect_invalid_path(response, case);
            assert!(
                backend.diff_from_ids().is_empty(),
                "{case}: the backend must never see the poisoned key"
            );
        }
    }

    #[tokio::test]
    async fn ancestor_selection_still_resolves_a_legitimate_chain() {
        // Guard against over-rejection: num_ancestors over clean ids keeps
        // working — n=1 is the head itself, n=2 its parent.
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
        let state = legacy_id_state(temp.path(), backend.clone());
        register_stub_workspace_with(temp.path(), &state, "ws-chain", |index| {
            index
                .snapshots
                .insert("snap-1".to_string(), stub_meta(None));
            index
                .snapshots
                .insert("snap-2".to_string(), stub_meta(Some("snap-1")));
            index.head = Some("snap-2".to_string());
        });

        for (n, expected) in [(1u32, "snap-2"), (2, "snap-1")] {
            let response = dispatch(
                &state,
                Request::RollbackPreview {
                    workspace: "ws-chain".to_string(),
                    to: None,
                    num_ancestors: Some(n),
                },
            )
            .await;
            match response {
                Response::RollbackPreviewOk { to, .. } => assert_eq!(to, expected),
                other => panic!("n={n}: expected RollbackPreviewOk, got {other:?}"),
            }
        }
        assert_eq!(
            backend.diff_from_ids(),
            vec!["snap-2".to_string(), "snap-1".to_string()],
            "the backend must see exactly the selected ancestor ids"
        );
    }

    #[tokio::test]
    async fn a_safe_id_still_reaches_workspace_resolution() {
        // Guard against over-rejection: a well-formed id on an unregistered
        // workspace must keep producing WorkspaceNotFound, not InvalidPath.
        let temp = tempfile::tempdir().unwrap();
        let state = legacy_id_state(
            temp.path(),
            Arc::new(JoinRecordingBackend::new(temp.path())),
        );

        let response = dispatch(
            &state,
            Request::Rollback {
                workspace: "/nonexistent/path/12345".to_string(),
                to: Some("snap-1".to_string()),
                num_ancestors: None,
            },
        )
        .await;
        match response {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            other => panic!("expected WorkspaceNotFound, got {other:?}"),
        }
    }

    fn test_backend() -> Arc<dyn StorageBackend> {
        // Use BtrfsBase to avoid triggering lazy bootstrap in dispatch tests
        Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
            PathBuf::from("/tmp/test-mount"),
            crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
        ))
    }

    fn test_config() -> DaemonConfig {
        DaemonConfig {
            mount_path: PathBuf::from("/tmp/test-mount"),
            socket_path: PathBuf::from("/tmp/test.sock"),
            log_level: "info".to_string(),
            auto_cleanup: false,
            auto_cleanup_keep: CleanupRetention::Count(20),
            auto_cleanup_interval_secs: 86_400,
            health_check_interval_secs: 300,
            backend_type: "auto".to_string(),
            btrfs_mount: None,
            img_size: 30,
            img_max_percent: 40.0,
            min_free_bytes: 512 * 1024 * 1024,
            min_free_percent: 1.0,
        }
    }

    #[test]
    fn reload_keeps_active_btrfs_mount_until_restart() {
        let temp = tempfile::tempdir().unwrap();
        let mut config = test_config();
        config.btrfs_mount = Some(PathBuf::from("/old-mount"));
        let state = Arc::new(DaemonState::new(
            config,
            test_backend(),
            temp.path().to_path_buf(),
        ));
        let original_root = state.backend.data_root().to_path_buf();
        let file = FileConfig {
            backend: ws_ckpt_common::BackendConfig {
                btrfs_base: Some(ws_ckpt_common::BtrfsBaseConfig {
                    btrfs_mount: Some(PathBuf::from("/new-mount")),
                }),
                ..Default::default()
            },
            ..Default::default()
        };
        apply_global_config(&state, &file);
        assert_eq!(
            state.config_snapshot().btrfs_mount.as_deref(),
            Some(std::path::Path::new("/old-mount"))
        );
        assert_eq!(state.backend.data_root(), original_root);
        apply_global_config(&state, &FileConfig::default());
        assert_eq!(
            state.config_snapshot().btrfs_mount.as_deref(),
            Some(std::path::Path::new("/old-mount"))
        );
    }

    // The dispatcher routes all Request variants to handlers. For handlers that
    // call tokio::fs::canonicalize, we can use tempdir to create real paths and
    // test the routing without requiring btrfs.

    #[tokio::test]
    async fn dispatch_init_nonexistent_path_returns_invalid_path() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Init {
            workspace: "/nonexistent/path/12345".to_string(),
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::InvalidPath),
            _ => panic!("expected InvalidPath error from Init"),
        }
    }

    #[tokio::test]
    async fn dispatch_checkpoint_nonexistent_auto_inits_and_returns_invalid_path() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Checkpoint {
            workspace: "/nonexistent/path/12345".to_string(),
            id: "snap-1".to_string(),
            message: None,
            metadata: None,
            pin: false,
        };
        let resp = dispatch(&state, req).await;
        // Auto-init triggers, but path doesn't exist → InvalidPath
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::InvalidPath),
            _ => panic!("expected InvalidPath error from Checkpoint auto-init"),
        }
    }

    #[tokio::test]
    async fn dispatch_rollback_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Rollback {
            workspace: "/nonexistent/path/12345".to_string(),
            to: Some("msg1-step0".to_string()),
            num_ancestors: None,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from Rollback"),
        }
    }

    #[tokio::test]
    async fn dispatch_delete_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Delete {
            workspace: Some("/nonexistent/path/12345".to_string()),
            snapshot: "nonexistent".to_string(),
            force: true,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from Delete"),
        }
    }

    #[tokio::test]
    async fn dispatch_delete_snapshot_not_found_returns_error() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Delete {
            workspace: Some("/nonexistent/ws".to_string()),
            snapshot: "nosuchsnap".to_string(),
            force: false,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::WorkspaceNotFound);
                assert!(message.contains("/nonexistent/ws"));
            }
            _ => panic!("expected WorkspaceNotFound from Delete"),
        }
    }

    #[tokio::test]
    async fn dispatch_checkpoint_unregistered_real_path_auto_inits() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let req = Request::Checkpoint {
            workspace: tmpdir.path().to_string_lossy().to_string(),
            id: "snap-1".to_string(),
            message: None,
            metadata: None,
            pin: false,
        };
        let resp = dispatch(&state, req).await;
        // Auto-init triggers; since backend cannot actually init in test env,
        // we expect an error (InternalError from backend failure), not WorkspaceNotFound
        if let Response::Error { code, .. } = resp {
            assert!(
                code != ErrorCode::WorkspaceNotFound,
                "should not return WorkspaceNotFound; auto-init should have been attempted"
            );
        }
        // If somehow init succeeded, that's also acceptable
    }

    #[tokio::test]
    async fn dispatch_rollback_unregistered_real_path_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let req = Request::Rollback {
            workspace: tmpdir.path().to_string_lossy().to_string(),
            to: Some("msg1-step0".to_string()),
            num_ancestors: None,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound from Rollback on unregistered ws"),
        }
    }

    #[tokio::test]
    async fn dispatch_delete_unregistered_snapshot_returns_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Delete {
            workspace: Some("/nonexistent/ws".to_string()),
            snapshot: "abc123".to_string(),
            force: true,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound from Delete on unregistered workspace"),
        }
    }

    // Test that dispatch wraps anyhow errors into InternalError
    // (cannot easily trigger without mocking, so we verify the pattern)
    #[test]
    fn dispatch_error_wrapping_pattern() {
        // Verify that the error wrapping produces correct Response
        let err_resp = Response::Error {
            code: ErrorCode::InternalError,
            message: format!("{:#}", anyhow::anyhow!("test error")),
        };
        match err_resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError);
                assert!(message.contains("test error"));
            }
            _ => panic!("expected Error variant"),
        }
    }

    // ── Phase 2 dispatch tests ──

    #[tokio::test]
    async fn dispatch_list_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::List {
            workspace: Some("/nonexistent/path/12345".to_string()),
            format: None,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from List"),
        }
    }

    #[tokio::test]
    async fn dispatch_list_unregistered_path_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let req = Request::List {
            workspace: Some(tmpdir.path().to_string_lossy().to_string()),
            format: None,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound from List"),
        }
    }

    #[tokio::test]
    async fn dispatch_diff_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Diff {
            workspace: "/nonexistent/path/12345".to_string(),
            from: "msg1-step0".to_string(),
            to: Some("msg2-step0".to_string()),
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from Diff"),
        }
    }

    #[tokio::test]
    async fn dispatch_status_returns_status_ok() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Status { workspace: None };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::StatusOk { report } => {
                assert!(report.workspaces.is_empty());
            }
            _ => panic!("expected StatusOk, got {:?}", resp),
        }
    }

    #[tokio::test]
    async fn dispatch_status_with_nonexistent_workspace_returns_error() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Status {
            workspace: Some("/nonexistent/path/12345".to_string()),
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound, got {:?}", resp),
        }
    }

    #[tokio::test]
    async fn dispatch_status_with_unregistered_real_path_returns_error() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let req = Request::Status {
            workspace: Some(tmpdir.path().to_string_lossy().to_string()),
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound, got {:?}", resp),
        }
    }

    #[tokio::test]
    async fn dispatch_cleanup_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Cleanup {
            workspace: "/nonexistent/path/12345".to_string(),
            keep: None,
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from Cleanup"),
        }
    }

    // ── Detached-registration guard at the dispatch layer ──
    //
    // Real topology: BtrfsBaseBackend on a tempdir (data_root =
    // `<tmp>/data/ws-ckpt-data`), a `ws-<id>` directory inside it as the
    // live-subvolume stand-in, and a workspace symlink pointing at it.

    /// Returns (state, ws_id, workspace symlink, tempdir to keep alive).
    fn live_topology(ws_id: &str) -> (Arc<DaemonState>, String, PathBuf, tempfile::TempDir) {
        let temp = tempfile::tempdir().unwrap();
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                temp.path().join("data"),
                crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
            ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            temp.path().join("state"),
        ));
        let subvol = state.backend.data_root().join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_link = temp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                ws_link.clone(),
                ws_ckpt_common::SnapshotIndex::new(ws_link.clone()),
            )
            .unwrap();
        (state, ws_id.to_string(), ws_link, temp)
    }

    fn assert_detach_hint(resp: Response, op: &str) {
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError, "{op}: {message}");
                assert!(message.contains("recover"), "{op}: {message}");
                assert!(message.contains("regular directory"), "{op}: {message}");
            }
            other => panic!("{op}: expected detach error, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn dispatch_checkpoint_refuses_detached_registration() {
        let (state, _ws_id, ws_link, _temp) = live_topology("ws-dispatch");
        // Detach: replace the symlink with a plain directory (issue #3059 repro).
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();

        let resp = dispatch(
            &state,
            Request::Checkpoint {
                workspace: ws_link.to_string_lossy().to_string(),
                id: "snap-1".to_string(),
                message: None,
                metadata: None,
                pin: false,
            },
        )
        .await;
        // The checkpoint path must fail loudly instead of auto-initing over
        // the replacement directory or snapshotting the stale subvolume.
        assert_detach_hint(resp, "dispatch checkpoint");
    }

    #[tokio::test]
    async fn dispatch_equivalent_paths_refuse_retargeted_registration() {
        let (state, ws_a, link_a, temp) = live_topology("ws-A");
        let live_b = state.backend.data_root().join("ws-B");
        let link_b = temp.path().join("repo-B");
        std::fs::create_dir(&live_b).unwrap();
        std::os::unix::fs::symlink(&live_b, &link_b).unwrap();
        state
            .register_workspace(
                "ws-B".into(),
                link_b.clone(),
                ws_ckpt_common::SnapshotIndex::new(link_b.clone()),
            )
            .unwrap();
        std::fs::remove_file(&link_a).unwrap();
        std::os::unix::fs::symlink(&live_b, &link_a).unwrap();
        std::fs::create_dir(temp.path().join("tmp")).unwrap();
        let parent_alias = temp.path().join("parent-alias");
        std::os::unix::fs::symlink(temp.path(), &parent_alias).unwrap();
        let mut relative = PathBuf::new();
        for _ in std::env::current_dir().unwrap().components().skip(1) {
            relative.push("..");
        }
        relative.push(link_a.strip_prefix("/").unwrap());
        for path in [
            temp.path().join("tmp/../ws-link"),
            parent_alias.join("ws-link"),
            relative,
        ] {
            let workspace = path.to_string_lossy().to_string();
            let requests = [
                Request::Checkpoint {
                    workspace: workspace.clone(),
                    id: "must-not-create".into(),
                    message: None,
                    metadata: None,
                    pin: false,
                },
                Request::Rollback {
                    workspace,
                    to: Some("must-not-restore".into()),
                    num_ancestors: None,
                },
            ];
            for request in requests {
                let response = dispatch(&state, request).await;
                assert!(
                    matches!(response, Response::Error { code: ErrorCode::InternalError, ref message }
                    if message.contains(&format!("ws_id={ws_a}")) && message.contains("recover")),
                    "{path:?}: {response:?}"
                );
            }
        }
        let b = state.get_by_wsid("ws-B").unwrap();
        assert!(b.read().await.index.snapshots.is_empty());
        assert!(std::fs::read_dir(&live_b).unwrap().next().is_none());
        assert_eq!(std::fs::read_link(&link_b).unwrap(), live_b);

        // A symlink before '..' changes its parent semantically: lexical
        // cancellation would incorrectly select the detached registration A.
        let elsewhere = temp.path().join("elsewhere");
        std::fs::create_dir_all(elsewhere.join("child")).unwrap();
        std::os::unix::fs::symlink(&live_b, elsewhere.join("ws-link")).unwrap();
        let jump = temp.path().join("jump");
        std::os::unix::fs::symlink(elsewhere.join("child"), &jump).unwrap();
        let workspace = jump.join("../ws-link").to_string_lossy().to_string();
        let resolved = state.resolve_workspace(&workspace).await.unwrap();
        assert_eq!(resolved.read().await.ws_id, "ws-B");
        assert!(matches!(
            dispatch(
                &state,
                Request::Checkpoint {
                    workspace,
                    id: "valid-alias".into(),
                    message: None,
                    metadata: None,
                    pin: false,
                }
            )
            .await,
            Response::CheckpointSkipped { .. }
        ));
    }

    #[tokio::test]
    async fn dispatch_checkpoint_healthy_registration_proceeds_past_guard() {
        let (state, _ws_id, _ws_link, _temp) = live_topology("ws-dispatch-live");
        let empty_ws = tempfile::tempdir().unwrap();
        let resp = dispatch(
            &state,
            Request::Checkpoint {
                workspace: empty_ws.path().to_string_lossy().to_string(),
                id: "snap-1".to_string(),
                message: None,
                metadata: None,
                pin: false,
            },
        )
        .await;
        // Auto-init on an unregistered directory must still be attempted: it
        // reaches the real backend (which fails outside btrfs, legitimately as
        // InternalError), never the detach guard.
        match resp {
            Response::Error { code, message } => {
                assert_ne!(code, ErrorCode::WorkspaceNotFound, "{message}");
                assert!(
                    !message.contains("ws-ckpt recover"),
                    "must not look like a detach error: {message}"
                );
            }
            other => panic!("expected an error from the backend, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn dispatch_status_single_workspace_refuses_detached_registration() {
        let (state, _ws_id, ws_link, _temp) = live_topology("ws-status");
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();

        let resp = dispatch(
            &state,
            Request::Status {
                workspace: Some(ws_link.to_string_lossy().to_string()),
            },
        )
        .await;
        assert_detach_hint(resp, "dispatch status -w");
    }

    #[tokio::test]
    async fn dispatch_status_global_stays_unguarded() {
        let (state, _ws_id, ws_link, _temp) = live_topology("ws-global");
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();

        // Global status must keep listing detached workspaces: `recover --all`
        // uses it to enumerate the workspaces it repairs.
        let resp = dispatch(&state, Request::Status { workspace: None }).await;
        match resp {
            Response::StatusOk { report } => {
                assert_eq!(report.workspaces.len(), 1);
                assert_eq!(report.workspaces[0].ws_id, "ws-global");
            }
            other => panic!("expected StatusOk, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn watcher_health_names_workspaces_without_a_live_watcher() {
        // #7233: a watcher that failed to start (or was never started) used
        // to be invisible; the watcher-health surface must name the degraded
        // workspaces. It is a dedicated request so the bincode status layout
        // stays byte-compatible with older clients (#7592 review).
        let (state, _ws_id, _ws_link, _temp) = live_topology("ws-no-watch");
        let resp = dispatch(&state, Request::WatcherHealth).await;
        let Response::WatcherHealthOk {
            workspaces_without_watcher,
            watcher_queue_overflows,
        } = resp
        else {
            panic!("{resp:?}")
        };
        assert_eq!(
            workspaces_without_watcher,
            vec!["ws-no-watch".to_string()],
            "watcher health must name workspaces running without a file watcher"
        );
        assert_eq!(
            watcher_queue_overflows, 0,
            "no inotify queue overflow has occurred in this daemon"
        );
    }

    #[tokio::test]
    async fn watcher_health_omits_workspaces_with_a_live_watcher() {
        let (state, ws_id, ws_link, _temp) = live_topology("ws-live-watch");
        state.register_watcher(
            ws_id.clone(),
            crate::fs_watcher::WorkspaceWatcher::start(&ws_link).unwrap(),
        );
        let resp = dispatch(&state, Request::WatcherHealth).await;
        let Response::WatcherHealthOk {
            workspaces_without_watcher,
            ..
        } = resp
        else {
            panic!("{resp:?}")
        };
        assert!(
            workspaces_without_watcher.is_empty(),
            "a workspace with a live watcher must not be listed degraded: {workspaces_without_watcher:?}"
        );
    }

    fn recovery_snapshot() -> ws_ckpt_common::SnapshotMeta {
        ws_ckpt_common::SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: Vec::new(),
        }
    }

    #[tokio::test]
    async fn recovery_preview_resolves_aliases_and_detached_registration_without_mutation() {
        let (state, ws_id, ws_link, temp) = live_topology("ws-preview");
        let arc = state.get_by_wsid(&ws_id).unwrap();
        arc.write()
            .await
            .insert_snapshot("snap-1".into(), recovery_snapshot());
        let snapshot_dir = state.backend.snapshots_root().join(&ws_id);
        std::fs::create_dir_all(snapshot_dir.join("snap-1")).unwrap();
        std::fs::create_dir(snapshot_dir.join("unindexed-snapshot")).unwrap();
        let parent_alias = temp.path().join("parent-alias");
        std::os::unix::fs::symlink(temp.path(), &parent_alias).unwrap();
        std::fs::create_dir(temp.path().join("tmp")).unwrap();
        let alias = temp.path().join("workspace-alias");
        std::os::unix::fs::symlink(&ws_link, &alias).unwrap();
        let mut relative = PathBuf::new();
        for _ in std::env::current_dir().unwrap().components().skip(1) {
            relative.push("..");
        }
        relative.push(ws_link.strip_prefix("/").unwrap());
        let paths = [
            ws_id.clone(),
            ws_link.display().to_string(),
            alias.display().to_string(),
            parent_alias.join("ws-link").display().to_string(),
            temp.path().join("tmp/../ws-link").display().to_string(),
            relative.display().to_string(),
            state.backend.data_root().join(&ws_id).display().to_string(),
        ];
        let mut baseline = None;
        for workspace in paths {
            let response = dispatch(&state, Request::RecoverPreview { workspace }).await;
            let Response::RecoverPreviewOk { preview } = response else {
                panic!("expected recovery preview: {response:?}");
            };
            assert_eq!(preview.ws_id.as_deref(), Some(ws_id.as_str()));
            assert_eq!(preview.registration_path, ws_link.display().to_string());
            assert_eq!(preview.snapshot_count, 2);
            if let Some(expected) = &baseline {
                assert_eq!(&preview, expected);
            }
            baseline = Some(preview);
        }
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();
        let response = dispatch(
            &state,
            Request::RecoverPreview {
                workspace: parent_alias.join("ws-link").display().to_string(),
            },
        )
        .await;
        assert!(
            matches!(response, Response::RecoverPreviewOk { ref preview } if Some(preview) == baseline.as_ref())
        );
        let response = dispatch(&state, Request::Status { workspace: None }).await;
        assert!(matches!(response, Response::StatusOk { report }
            if report.workspaces.len() == 1 && report.workspaces[0].snapshot_count == 1));
        assert_eq!(arc.read().await.index.snapshots.len(), 1);
        assert_eq!(state.all_workspaces().len(), 1);
        assert!(ws_link.is_dir());
    }

    #[tokio::test]
    async fn confirmed_recovery_refuses_snapshot_changes_before_backend_execution() {
        let (state, ws_id, _, _temp) = live_topology("ws-stale-preview");
        let response = dispatch(
            &state,
            Request::RecoverPreview {
                workspace: ws_id.clone(),
            },
        )
        .await;
        let Response::RecoverPreviewOk { preview } = response else {
            panic!("{response:?}")
        };
        let arc = state.get_by_wsid(&ws_id).unwrap();
        arc.write()
            .await
            .insert_snapshot("new-snapshot".into(), recovery_snapshot());
        let response = dispatch(&state, Request::RecoverConfirmed { preview }).await;
        assert!(
            matches!(
                response,
                Response::Error {
                    code: ErrorCode::ConfirmationRequired,
                    ..
                }
            ),
            "{response:?}"
        );
        assert!(state.get_by_wsid(&ws_id).is_some());
        assert!(state.backend.data_root().join(ws_id).is_dir());
        assert_eq!(arc.read().await.index.snapshots.len(), 1);
    }

    #[tokio::test]
    async fn orphan_recovery_preview_refuses_replaced_backup_then_restores_confirmed_copy() {
        let (state, _, _, temp) = live_topology("ws-unrelated");
        let original = temp.path().join("orphan");
        let backup = PathBuf::from(crate::backends::btrfs_common::backup_path_for(
            original.to_str().unwrap(),
        ));
        std::fs::create_dir(&backup).unwrap();
        std::fs::write(backup.join("old-data"), "original").unwrap();
        let parent_alias = temp.path().join("parent-alias");
        std::os::unix::fs::symlink(temp.path(), &parent_alias).unwrap();
        let request = Request::RecoverPreview {
            workspace: parent_alias.join("orphan").display().to_string(),
        };
        let response = dispatch(&state, request.clone()).await;
        let Response::RecoverPreviewOk { preview } = response else {
            panic!("{response:?}")
        };
        assert_eq!(preview.ws_id, None);
        assert_eq!(preview.registration_path, original.display().to_string());
        assert_eq!(preview.snapshot_count, 0);
        assert!(!original.exists());
        let preserved = temp.path().join("preserved-backup");
        std::fs::rename(&backup, &preserved).unwrap();
        std::fs::create_dir(&backup).unwrap();
        std::fs::write(backup.join("new-data"), "replacement").unwrap();
        let response = dispatch(&state, Request::RecoverConfirmed { preview }).await;
        assert!(
            matches!(
                response,
                Response::Error {
                    code: ErrorCode::ConfirmationRequired,
                    ..
                }
            ),
            "{response:?}"
        );
        assert!(backup.join("new-data").is_file());
        assert!(!original.exists());
        let response = dispatch(&state, request).await;
        let Response::RecoverPreviewOk { preview } = response else {
            panic!("{response:?}")
        };
        let response = dispatch(&state, Request::RecoverConfirmed { preview }).await;
        assert!(
            matches!(response, Response::RecoverWithWarning { workspace, .. }
            if workspace == original.display().to_string())
        );
        assert_eq!(
            std::fs::read_to_string(original.join("new-data")).unwrap(),
            "replacement"
        );
        assert!(preserved.join("old-data").is_file());
        assert!(!backup.exists());
        assert_eq!(state.all_workspaces().len(), 1);
    }

    #[tokio::test]
    async fn policy_requests_refuse_detached_registration_and_keep_policy_unchanged() {
        let (state, ws_id, ws_link, _temp) = live_topology("ws-policy-detached");
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();
        for request in [
            Request::GetWorkspacePolicy {
                workspace: ws_id.clone(),
            },
            Request::ResetWorkspacePolicy {
                workspace: ws_id.clone(),
            },
            Request::ReloadWorkspacePolicy {
                workspace: ws_id.clone(),
            },
            Request::PatchWorkspacePolicy {
                workspace: ws_id.clone(),
                auto_cleanup: PolicyFieldOp::Set(true),
                auto_cleanup_keep: PolicyFieldOp::Unchanged,
            },
        ] {
            assert_detach_hint(dispatch(&state, request).await, "policy request");
        }
        assert!(state
            .get_by_wsid(&ws_id)
            .unwrap()
            .read()
            .await
            .policy
            .is_empty());
        assert!(!state.index_dir(&ws_id).join("policy.toml").exists());
    }

    #[tokio::test]
    async fn policy_context_holds_lifecycle_lock_until_request_finishes() {
        let (state, ws_id, _, _temp) = live_topology("ws-policy-lock");
        let ctx = resolve_ws_for_policy(&state, &ws_id).await.unwrap();
        assert!(tokio::time::timeout(
            std::time::Duration::from_millis(20),
            state.lock_wsid(&ws_id)
        )
        .await
        .is_err());
        drop(ctx);
        let guard =
            tokio::time::timeout(std::time::Duration::from_secs(1), state.lock_wsid(&ws_id))
                .await
                .unwrap();
        drop(guard);
    }

    #[tokio::test]
    async fn dispatch_config_returns_config_ok() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Config;
        let resp = dispatch(&state, req).await;
        match resp {
            Response::ConfigOk { config } => {
                assert_eq!(config.mount_path, "/tmp/test-mount");
                assert_eq!(config.auto_cleanup_keep, CleanupRetention::Count(20));
                assert_eq!(config.auto_cleanup_interval_secs, 86_400);
            }
            _ => panic!("expected ConfigOk, got {:?}", resp),
        }
    }

    #[tokio::test]
    async fn dispatch_reload_config_returns_reload_config_ok() {
        // ReloadConfig reads /etc/ws-ckpt/config.toml; if missing, uses defaults
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::ReloadConfig;
        let resp = dispatch(&state, req).await;
        assert!(matches!(resp, Response::ReloadConfigOk { .. }));
    }

    #[tokio::test]
    async fn dispatch_reload_config_reports_workspace_policy_failures() {
        let (state, ws_id, _, _temp) = live_topology("ws-full-reload-error");
        let retained = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(7)),
        };
        state.get_by_wsid(&ws_id).unwrap().write().await.policy = retained.clone();
        std::fs::create_dir_all(state.index_dir(&ws_id)).unwrap();
        std::fs::write(
            state.index_dir(&ws_id).join("policy.toml"),
            "auto_cleanup_keep = \"bogus\"\n",
        )
        .unwrap();

        match dispatch(&state, Request::ReloadConfig).await {
            Response::Error {
                code: ErrorCode::InternalError,
                message,
            } => {
                assert!(message.contains(&ws_id), "{message}");
                assert!(message.contains("policy.toml"), "{message}");
                assert!(
                    message.contains("Valid global and other workspace policies were applied"),
                    "{message}"
                );
                assert!(
                    message.contains("retain their live in-memory policies"),
                    "{message}"
                );
            }
            other => panic!("expected aggregate policy reload error, got {other:?}"),
        }
        assert_eq!(
            state.get_by_wsid(&ws_id).unwrap().read().await.policy,
            retained
        );
    }

    #[tokio::test]
    async fn dispatch_reload_workspace_policy_reports_invalid_disk_policy() {
        let (state, ws_id, _, _temp) = live_topology("ws-policy-reload-error");
        let retained = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(7)),
        };
        save_workspace_policy(&state.index_dir(&ws_id), &retained).unwrap();
        assert!(matches!(
            dispatch(
                &state,
                Request::ReloadWorkspacePolicy {
                    workspace: ws_id.clone(),
                },
            )
            .await,
            Response::ReloadConfigOk { .. }
        ));
        std::fs::write(
            state.index_dir(&ws_id).join("policy.toml"),
            "auto_cleanup_keep = \"bogus\"\n",
        )
        .unwrap();

        match dispatch(
            &state,
            Request::ReloadWorkspacePolicy {
                workspace: ws_id.clone(),
            },
        )
        .await
        {
            Response::Error {
                code: ErrorCode::InternalError,
                message,
            } => {
                assert!(message.contains(&ws_id), "{message}");
                assert!(message.contains("policy.toml"), "{message}");
                assert!(
                    message.contains("preserving live in-memory policy"),
                    "{message}"
                );
            }
            other => panic!("expected policy reload error, got {other:?}"),
        }
        assert_eq!(
            state.get_by_wsid(&ws_id).unwrap().read().await.policy,
            retained
        );

        save_workspace_policy(&state.index_dir(&ws_id), &retained).unwrap();
        assert!(matches!(
            dispatch(&state, Request::ReloadWorkspacePolicy { workspace: ws_id },).await,
            Response::ReloadConfigOk { .. }
        ));
    }

    #[tokio::test]
    async fn dispatch_recover_nonexistent_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::Recover {
            workspace: "/nonexistent/path/12345".to_string(),
        };
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error from Recover"),
        }
    }

    // ── Per-workspace policy dispatch tests ──

    #[tokio::test]
    async fn dispatch_get_workspace_policy_unregistered_returns_workspace_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::GetWorkspacePolicy {
            workspace: "/nonexistent/ws".to_string(),
        };
        match dispatch(&state, req).await {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            other => panic!("expected WorkspaceNotFound, got {:?}", other),
        }
    }

    #[tokio::test]
    async fn dispatch_get_workspace_policy_returns_global_default_for_clean_ws() {
        let (state, _, _, _temp) = live_topology("ws-clean");
        let req = Request::GetWorkspacePolicy {
            workspace: "ws-clean".to_string(),
        };
        match dispatch(&state, req).await {
            Response::WorkspacePolicyOk {
                ws_id,
                effective,
                local,
                global,
            } => {
                assert_eq!(ws_id, "ws-clean");
                assert!(local.is_empty(), "fresh ws should have no local override");
                // effective inherits from global (here: auto_cleanup=false, Count(20))
                assert_eq!(effective.auto_cleanup, global.auto_cleanup);
                assert_eq!(effective.auto_cleanup_keep, global.auto_cleanup_keep);
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }
    }

    #[tokio::test]
    async fn dispatch_patch_then_get_workspace_policy_roundtrip() {
        let (state, _, _, _temp) = live_topology("ws-patchget");

        // Patch sets both fields (Patch is the only write path, Reset the only delete path).
        let patch_req = Request::PatchWorkspacePolicy {
            workspace: "ws-patchget".to_string(),
            auto_cleanup: PolicyFieldOp::Set(true),
            auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(3)),
        };
        match dispatch(&state, patch_req).await {
            Response::WorkspacePolicyOk {
                effective, local, ..
            } => {
                assert!(effective.auto_cleanup);
                assert_eq!(effective.auto_cleanup_keep, CleanupRetention::Count(3));
                assert_eq!(local.auto_cleanup_keep, Some(CleanupRetention::Count(3)));
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }

        // Verify policy.toml was actually written to disk under index_dir.
        let index_dir = state.index_dir("ws-patchget");
        let on_disk = ws_ckpt_common::load_workspace_policy_or_default(&index_dir).unwrap();
        assert_eq!(on_disk.auto_cleanup, Some(true));
        assert_eq!(on_disk.auto_cleanup_keep, Some(CleanupRetention::Count(3)));

        // GetWorkspacePolicy should reflect the same state.
        let get_req = Request::GetWorkspacePolicy {
            workspace: "ws-patchget".to_string(),
        };
        match dispatch(&state, get_req).await {
            Response::WorkspacePolicyOk { local, .. } => {
                assert_eq!(local.auto_cleanup, Some(true));
                assert_eq!(local.auto_cleanup_keep, Some(CleanupRetention::Count(3)));
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }
    }

    #[tokio::test]
    async fn dispatch_reset_workspace_policy_deletes_file_and_inherits_global() {
        let (state, _, _, _temp) = live_topology("ws-reset");

        // First Patch a real policy so there's a file to delete.
        let _ = dispatch(
            &state,
            Request::PatchWorkspacePolicy {
                workspace: "ws-reset".to_string(),
                auto_cleanup: PolicyFieldOp::Set(true),
                auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(9)),
            },
        )
        .await;
        assert!(state.index_dir("ws-reset").join("policy.toml").exists());

        // Reset → file should be gone, in-memory policy is empty.
        let reset_req = Request::ResetWorkspacePolicy {
            workspace: "ws-reset".to_string(),
        };
        match dispatch(&state, reset_req).await {
            Response::WorkspacePolicyOk { local, .. } => {
                assert!(local.is_empty());
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }
        assert!(
            !state.index_dir("ws-reset").join("policy.toml").exists(),
            "reset must remove policy.toml"
        );
    }

    #[tokio::test]
    async fn dispatch_reset_workspace_policy_is_idempotent_on_empty_policy() {
        // Calling Reset on a ws with no override must still succeed and converge
        // (file absent, memory default) — disk is always touched, ENOENT short-circuits.
        let (state, _, _, _temp) = live_topology("ws-reset-noop");
        // No prior Patch — policy is default, file does not exist.
        assert!(!state
            .index_dir("ws-reset-noop")
            .join("policy.toml")
            .exists());

        let reset_req = Request::ResetWorkspacePolicy {
            workspace: "ws-reset-noop".to_string(),
        };
        match dispatch(&state, reset_req).await {
            Response::WorkspacePolicyOk { local, .. } => {
                assert!(local.is_empty());
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }
        // Still no file. Idempotency is the whole guarantee.
        assert!(!state
            .index_dir("ws-reset-noop")
            .join("policy.toml")
            .exists());
    }

    #[tokio::test]
    async fn dispatch_patch_workspace_policy_refuses_when_failsafe() {
        // Boot-time fail-safe must not be mistaken for user intent: PATCH that
        // doesn't explicitly set auto_cleanup would silently persist Some(false).
        let (state, _, _, _temp) = live_topology("ws-failsafe");
        {
            let arc = state.get_by_wsid("ws-failsafe").unwrap();
            let mut ws = arc.write().await;
            ws.policy = WorkspacePolicy {
                auto_cleanup: Some(false),
                auto_cleanup_keep: None,
            };
            ws.policy_failsafe = true;
        }

        let patch_req = Request::PatchWorkspacePolicy {
            workspace: "ws-failsafe".to_string(),
            auto_cleanup: PolicyFieldOp::Unchanged,
            auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(50)),
        };
        match dispatch(&state, patch_req).await {
            Response::Error {
                code: ErrorCode::InternalError,
                message,
            } => {
                assert!(
                    message.contains("fail-safe") && message.contains("--reset"),
                    "error message should explain the fail-safe state and remediation, got: {}",
                    message
                );
            }
            other => panic!("expected InternalError refusing patch, got {:?}", other),
        }

        // Reset clears the fail-safe marker, and a follow-up PATCH then succeeds.
        let reset_req = Request::ResetWorkspacePolicy {
            workspace: "ws-failsafe".to_string(),
        };
        assert!(matches!(
            dispatch(&state, reset_req).await,
            Response::WorkspacePolicyOk { .. }
        ));
        let patch_after_reset = Request::PatchWorkspacePolicy {
            workspace: "ws-failsafe".to_string(),
            auto_cleanup: PolicyFieldOp::Unchanged,
            auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(50)),
        };
        assert!(matches!(
            dispatch(&state, patch_after_reset).await,
            Response::WorkspacePolicyOk { .. }
        ));
    }

    #[tokio::test]
    async fn cancelled_policy_write_keeps_memory_in_sync() {
        use tokio::time::{timeout, Duration};

        for reset in [false, true] {
            let (state, id, _, _temp) = live_topology("ws-policy-drain");
            let workspace = state.resolve_workspace(&id).await.unwrap();
            let patch = Request::PatchWorkspacePolicy {
                workspace: id.clone(),
                auto_cleanup: PolicyFieldOp::Set(false),
                auto_cleanup_keep: PolicyFieldOp::Unchanged,
            };
            let request = if reset {
                assert!(matches!(
                    dispatch(&state, patch).await,
                    Response::WorkspacePolicyOk { .. }
                ));
                Request::ResetWorkspacePolicy {
                    workspace: id.clone(),
                }
            } else {
                patch
            };

            // Subscribe after the setup PATCH. Hold the read lock so the
            // commit cannot publish to memory before we cancel the handler.
            let reader = workspace.read().await;
            let ready = state.policy_commit_ready.notified();
            let daemon = state.clone();
            let mut handler = tokio::spawn(
                state
                    .pending_writes
                    .track(async move { dispatch(&daemon, request).await }),
            );
            tokio::select! {
                _ = ready => {}
                result = &mut handler => {
                    panic!("policy handler exited before commit (reset={reset}): {result:?}")
                }
                _ = tokio::time::sleep(Duration::from_secs(30)) => {
                    panic!("timed out waiting for policy persistence (reset={reset})")
                }
            }
            let dir = state.index_dir(&id);
            let on_disk = ws_ckpt_common::load_workspace_policy_or_default(&dir).unwrap();
            assert_eq!(on_disk.auto_cleanup, (!reset).then_some(false));
            assert_ne!(reader.policy.auto_cleanup, on_disk.auto_cleanup);
            handler.abort();
            assert!(handler.await.unwrap_err().is_cancelled());
            tokio::select! {
                biased;
                _ = state.pending_writes.wait() => panic!("drain missed the policy commit"),
                _ = std::future::ready(()) => {}
            }
            drop(reader);
            timeout(Duration::from_secs(5), state.pending_writes.wait())
                .await
                .unwrap();
            assert_eq!(workspace.read().await.policy, on_disk);
        }
    }

    #[tokio::test]
    async fn dispatch_patch_workspace_policy_sequential_accumulates() {
        // Smoke test for Patch semantics under sequential application.
        // The concurrent guarantee is exercised separately below.
        let (state, _, _, _temp) = live_topology("ws-patch-seq");

        let r1 = dispatch(
            &state,
            Request::PatchWorkspacePolicy {
                workspace: "ws-patch-seq".to_string(),
                auto_cleanup: PolicyFieldOp::Set(true),
                auto_cleanup_keep: PolicyFieldOp::Unchanged,
            },
        )
        .await;
        match r1 {
            Response::WorkspacePolicyOk { local, .. } => {
                assert_eq!(local.auto_cleanup, Some(true));
                assert_eq!(local.auto_cleanup_keep, None);
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }

        let r2 = dispatch(
            &state,
            Request::PatchWorkspacePolicy {
                workspace: "ws-patch-seq".to_string(),
                auto_cleanup: PolicyFieldOp::Unchanged,
                auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(11)),
            },
        )
        .await;
        match r2 {
            Response::WorkspacePolicyOk { local, .. } => {
                assert_eq!(local.auto_cleanup, Some(true));
                assert_eq!(local.auto_cleanup_keep, Some(CleanupRetention::Count(11)));
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }

        // Patch 3: flip auto_cleanup off via Set(false), leave keep alone
        // (per-field "clear" has no IPC; whole-policy removal is Reset).
        let r3 = dispatch(
            &state,
            Request::PatchWorkspacePolicy {
                workspace: "ws-patch-seq".to_string(),
                auto_cleanup: PolicyFieldOp::Set(false),
                auto_cleanup_keep: PolicyFieldOp::Unchanged,
            },
        )
        .await;
        match r3 {
            Response::WorkspacePolicyOk { local, .. } => {
                assert_eq!(local.auto_cleanup, Some(false));
                assert_eq!(local.auto_cleanup_keep, Some(CleanupRetention::Count(11)));
            }
            other => panic!("expected WorkspacePolicyOk, got {:?}", other),
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn dispatch_patch_workspace_policy_concurrent_no_lost_updates() {
        // Issue #14: spawn two real concurrent Patches on disjoint fields and
        // assert both edits survive (a sequential test would pass even without
        // the lock). Multi-thread runtime so they actually race on the RwLock.
        let (state, _, _, _temp) = live_topology("ws-patch-conc");

        // Several iterations to reduce schedule-luck flakiness: without the
        // lock, at least one is likely to expose the race.
        for i in 0..16 {
            // Reset the policy so each iteration starts from a clean slate.
            let _ = dispatch(
                &state,
                Request::ResetWorkspacePolicy {
                    workspace: "ws-patch-conc".to_string(),
                },
            )
            .await;

            let s1 = state.clone();
            let s2 = state.clone();
            let h1 = tokio::spawn(async move {
                dispatch(
                    &s1,
                    Request::PatchWorkspacePolicy {
                        workspace: "ws-patch-conc".to_string(),
                        auto_cleanup: PolicyFieldOp::Set(true),
                        auto_cleanup_keep: PolicyFieldOp::Unchanged,
                    },
                )
                .await
            });
            let h2 = tokio::spawn(async move {
                dispatch(
                    &s2,
                    Request::PatchWorkspacePolicy {
                        workspace: "ws-patch-conc".to_string(),
                        auto_cleanup: PolicyFieldOp::Unchanged,
                        auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(11)),
                    },
                )
                .await
            });
            let (_r1, _r2) = tokio::join!(h1, h2);

            // Final state must show BOTH edits — the point of the per-ws rmw
            // lock; the legacy GET→modify→SET would lose one on interleave.
            let get = dispatch(
                &state,
                Request::GetWorkspacePolicy {
                    workspace: "ws-patch-conc".to_string(),
                },
            )
            .await;
            match get {
                Response::WorkspacePolicyOk { local, .. } => {
                    assert_eq!(
                        local.auto_cleanup,
                        Some(true),
                        "iter {}: concurrent enable+keep lost auto_cleanup",
                        i
                    );
                    assert_eq!(
                        local.auto_cleanup_keep,
                        Some(CleanupRetention::Count(11)),
                        "iter {}: concurrent enable+keep lost keep",
                        i
                    );
                }
                other => panic!("expected WorkspacePolicyOk, got {:?}", other),
            }
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn dispatch_patch_and_reset_concurrent_serialize_via_policy_io_mu() {
        // `policy_io_mu` exists to serialize PATCH ↔ RESET on the same ws so
        // each cycle ends in a deterministic state. We race one PATCH and one
        // RESET; whichever wins the mutex first commits its memory before the
        // other proceeds. The final result is whatever the *second* op writes
        // — never a torn state, never a deadlock.
        let (state, _, _, _temp) = live_topology("ws-patch-vs-reset");

        // 16 iters: enough for both interleavings (patch-then-reset and
        // reset-then-patch) to actually occur under different schedules.
        let timeout = std::time::Duration::from_secs(5);
        for i in 0..16 {
            // Seed each iter from a known non-empty state so PATCH and RESET
            // produce visibly different memory.
            let _ = dispatch(
                &state,
                Request::PatchWorkspacePolicy {
                    workspace: "ws-patch-vs-reset".to_string(),
                    auto_cleanup: PolicyFieldOp::Set(true),
                    auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(7)),
                },
            )
            .await;

            let s1 = state.clone();
            let s2 = state.clone();
            let patch = tokio::spawn(async move {
                dispatch(
                    &s1,
                    Request::PatchWorkspacePolicy {
                        workspace: "ws-patch-vs-reset".to_string(),
                        auto_cleanup: PolicyFieldOp::Set(false),
                        auto_cleanup_keep: PolicyFieldOp::Set(CleanupRetention::Count(3)),
                    },
                )
                .await
            });
            let reset = tokio::spawn(async move {
                dispatch(
                    &s2,
                    Request::ResetWorkspacePolicy {
                        workspace: "ws-patch-vs-reset".to_string(),
                    },
                )
                .await
            });
            // No deadlock: both must complete within the timeout.
            let joined = tokio::time::timeout(timeout, async { tokio::join!(patch, reset) })
                .await
                .expect("iter {i}: PATCH+RESET timed out — possible deadlock under policy_io_mu");
            // Both must succeed (failsafe is off; backend stub is OK).
            for r in [&joined.0, &joined.1] {
                let resp = r.as_ref().expect("spawn joined cleanly");
                assert!(
                    matches!(resp, Response::WorkspacePolicyOk { .. }),
                    "iter {}: expected WorkspacePolicyOk, got {:?}",
                    i,
                    resp
                );
            }

            // Final disk + memory must reflect EXACTLY one of the two ops
            // (the second one to commit under io_guard). Whether that's
            // PATCH(false,Count(3)) or RESET(empty) depends on schedule —
            // but the two states are disjoint, so we can probe.
            let get = dispatch(
                &state,
                Request::GetWorkspacePolicy {
                    workspace: "ws-patch-vs-reset".to_string(),
                },
            )
            .await;
            match get {
                Response::WorkspacePolicyOk { local, .. } => {
                    let is_patch_winner = local.auto_cleanup == Some(false)
                        && local.auto_cleanup_keep == Some(CleanupRetention::Count(3));
                    let is_reset_winner = local.is_empty();
                    assert!(
                        is_patch_winner || is_reset_winner,
                        "iter {}: state is neither patch-winner nor reset-winner: {:?}",
                        i,
                        local
                    );
                }
                other => panic!("iter {}: expected WorkspacePolicyOk, got {:?}", i, other),
            }
        }
    }

    #[tokio::test]
    async fn dispatch_health_advisory_reports_unavailable_until_first_refresh() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        let req = Request::HealthAdvisory;
        let resp = dispatch(&state, req).await;
        match resp {
            Response::Error { message, .. } => {
                assert_eq!(message, "health advisory sample is unavailable or stale");
            }
            _ => panic!("expected unavailable advisory error, got {:?}", resp),
        }
    }

    #[tokio::test]
    async fn health_advisory_uses_cache_when_periodic_diagnostics_are_disabled() {
        let mut config = test_config();
        config.health_check_interval_secs = 0;
        let state = Arc::new(DaemonState::new(
            config,
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        state.seed_health_advisory_snapshot(2, 1_000, 750, std::time::Duration::ZERO);

        assert!(matches!(
            dispatch(&state, Request::HealthAdvisory).await,
            Response::HealthAdvisoryOk {
                over_limit_workspace_count: 2,
                fs_total_bytes: 1_000,
                fs_used_bytes: 750,
            }
        ));
        state.seed_health_advisory_snapshot(
            2,
            1_000,
            750,
            std::time::Duration::from_secs(
                ws_ckpt_common::DEFAULT_HEALTH_CHECK_INTERVAL_SECS * 2 + 1,
            ),
        );
        assert!(matches!(
            dispatch(&state, Request::HealthAdvisory).await,
            Response::Error { .. }
        ));
    }

    #[tokio::test]
    async fn health_advisory_keeps_fresh_sample_after_busy_refresh() {
        let temp = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        state
            .register_workspace(
                "locked-ws".to_string(),
                temp.path().to_path_buf(),
                ws_ckpt_common::SnapshotIndex::new(temp.path().to_path_buf()),
            )
            .unwrap();
        state.seed_health_advisory_snapshot(2, 1_000, 750, std::time::Duration::ZERO);
        let workspace = state.all_workspaces().pop().unwrap();
        let _write_guard = workspace.write().await;
        assert!(state
            .refresh_health_advisory_with_timeout(std::time::Duration::from_millis(20))
            .await
            .is_err());

        let response = tokio::time::timeout(
            std::time::Duration::from_millis(50),
            dispatch(&state, Request::HealthAdvisory),
        )
        .await
        .expect("advisory must not wait for workspace locks");
        assert!(matches!(
            response,
            Response::HealthAdvisoryOk {
                over_limit_workspace_count: 2,
                fs_total_bytes: 1_000,
                fs_used_bytes: 750,
            }
        ));
    }

    #[tokio::test]
    async fn health_advisory_rejects_stale_samples() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            PathBuf::from("/tmp/test-state"),
        ));
        state.seed_health_advisory_snapshot(0, 1_000, 750, std::time::Duration::from_secs(601));

        let response = dispatch(&state, Request::HealthAdvisory).await;
        assert!(matches!(response, Response::Error { .. }));
    }

    #[tokio::test]
    async fn non_owner_peer_uid_is_denied_across_v1_v2_and_admin_requests() {
        let temp = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                temp.path().join("data"),
                crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
            )),
            temp.path().join("state"),
        ));
        let subvol = state.backend.data_root().join("ws-owned");
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_dir = temp.path().join("owned-ws");
        std::os::unix::fs::symlink(&subvol, &ws_dir).unwrap();
        let ws_path = ws_dir.to_string_lossy().to_string();
        let owner_uid =
            live_or_real_path_owner_uid(&ws_dir).expect("temp dir should have unix uid");
        let other_uid = if owner_uid == 65_534 { 65_533 } else { 65_534 };

        state
            .register_workspace(
                "ws-owned".to_string(),
                ws_dir.clone(),
                ws_ckpt_common::SnapshotIndex::new(ws_dir.clone()),
            )
            .unwrap();

        let other_ctx = DispatchContext::new(Some(other_uid));
        let denied_v1_requests = vec![
            Request::Fork {
                workspace: ws_path.clone(),
                snapshot: "snap-1".into(),
                destination: temp.path().join("candidate").to_string_lossy().into_owned(),
            },
            Request::ManageWorkspace {
                workspace: "ws-owned".into(),
                action: ws_ckpt_common::WorkspaceAction::Prune,
                confirmation: None,
            },
            Request::ReloadConfig,
            Request::ReloadGlobalConfig,
            Request::Init {
                workspace: ws_path.clone(),
            },
            Request::Checkpoint {
                workspace: ws_path.clone(),
                id: "snap-1".to_string(),
                message: None,
                metadata: None,
                pin: false,
            },
            Request::Rollback {
                workspace: ws_path.clone(),
                to: Some("snap-1".to_string()),
                num_ancestors: None,
            },
            Request::Delete {
                workspace: Some(ws_path.clone()),
                snapshot: "snap-1".to_string(),
                force: false,
            },
            Request::Diff {
                workspace: ws_path.clone(),
                from: "snap-1".to_string(),
                to: None,
            },
            Request::RollbackPreview {
                workspace: ws_path.clone(),
                to: Some("snap-1".to_string()),
                num_ancestors: None,
            },
            Request::PatchWorkspacePolicy {
                workspace: ws_path.clone(),
                auto_cleanup: PolicyFieldOp::default(),
                auto_cleanup_keep: PolicyFieldOp::default(),
            },
        ];

        for req in denied_v1_requests {
            let resp = dispatch_with_context(&state, req, other_ctx).await;
            assert!(
                matches!(
                    &resp,
                    Response::Error {
                        code: ErrorCode::PermissionDenied,
                        message,
                    } if message.contains("permission denied")
                ),
                "expected V1 permission denied for non-owner, got {resp:?}"
            );
        }

        // V2 checkpoint/identity/evidence denials stay in the typed V2 rejection contract
        // so governed adapters classify them as KnownNoEffect rather than PossiblyApplied.
        let denied_v2_ckpt_requests = vec![
            Request::WorkspaceIdentityV2 {
                registration_path: ws_path.clone(),
            },
            Request::GuardedCheckpointV2 {
                ws_id: "ws-owned".to_string(),
                expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes(
                    [0; 32],
                ),
                checkpoint_id: "snap-1".to_string(),
                operation_digest: [0; 32],
                message: None,
                metadata: None,
                pin: false,
            },
            Request::CheckpointEvidenceV2 {
                ws_id: "ws-owned".to_string(),
                expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes(
                    [0; 32],
                ),
                checkpoint_id: "snap-1".to_string(),
                operation_digest: [0; 32],
            },
        ];
        for req in denied_v2_ckpt_requests {
            let resp = dispatch_with_context(&state, req, other_ctx).await;
            assert!(
                matches!(
                    &resp,
                    Response::GuardedCheckpointV2Rejected {
                        code: GuardedCheckpointRejectionCodeV2::CallerMismatch,
                        message,
                    } if message.contains("permission denied")
                ),
                "expected typed GuardedCheckpointV2Rejected(CallerMismatch), got {resp:?}"
            );
        }

        let denied_v2_rollback_requests = vec![
            Request::GuardedRollbackPreviewV2 {
                registered_path: ws_path.clone(),
                ws_id: "ws-owned".to_string(),
                expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes(
                    [0; 32],
                ),
                target_snapshot_id: "snap-1".to_string(),
            },
            Request::GuardedRollbackV2 {
                registered_path: ws_path.clone(),
                ws_id: "ws-owned".to_string(),
                expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes(
                    [0; 32],
                ),
                target_snapshot_id: "snap-1".to_string(),
                expected_diff_digest: [0; 32],
                operation_id: "op-1".to_string(),
                operation_digest: [0; 32],
            },
            Request::GuardedRollbackEvidenceV2 {
                ws_id: "ws-owned".to_string(),
                operation_id: "op-1".to_string(),
                operation_digest: [0; 32],
            },
        ];
        for req in denied_v2_rollback_requests {
            let resp = dispatch_with_context(&state, req, other_ctx).await;
            assert!(
                matches!(
                    &resp,
                    Response::GuardedRollbackV2Rejected {
                        code: GuardedRollbackRejectionCodeV2::CallerMismatch,
                        message,
                    } if message.contains("permission denied")
                ),
                "expected typed GuardedRollbackV2Rejected(CallerMismatch), got {resp:?}"
            );
        }

        // Static namespace metadata reads remain readable across UIDs (like Unix ls).
        for req in [
            Request::List {
                workspace: Some(ws_path.clone()),
                format: None,
            },
            Request::List {
                workspace: None,
                format: None,
            },
            Request::ListOrphans {
                workspace: Some(ws_path.clone()),
            },
            Request::ListOrphans { workspace: None },
        ] {
            let resp = dispatch_with_context(&state, req, other_ctx).await;
            assert!(
                matches!(resp, Response::ListOk { .. }),
                "expected ListOk for namespace metadata read, got {resp:?}"
            );
        }
        for req in [
            Request::ListPage {
                workspace: Some(ws_path.clone()),
                limit: 10,
                cursor: None,
                orphans_only: false,
            },
            Request::ListPage {
                workspace: None,
                limit: 10,
                cursor: None,
                orphans_only: false,
            },
            Request::ListPageReverse {
                workspace: Some(ws_path.clone()),
                limit: 10,
                cursor: None,
                orphans_only: false,
            },
            Request::ListPageReverse {
                workspace: None,
                limit: 10,
                cursor: None,
                orphans_only: false,
            },
        ] {
            let resp = dispatch_with_context(&state, req, other_ctx).await;
            assert!(
                matches!(resp, Response::ListPageOk { .. }),
                "expected ListPageOk for namespace page read, got {resp:?}"
            );
        }
        let scoped_status = dispatch_with_context(
            &state,
            Request::Status {
                workspace: Some(ws_path.clone()),
            },
            other_ctx,
        )
        .await;
        assert!(
            matches!(scoped_status, Response::StatusOk { .. }),
            "expected StatusOk for scoped namespace status read, got {scoped_status:?}"
        );

        let unscoped =
            dispatch_with_context(&state, Request::Status { workspace: None }, other_ctx).await;
        match unscoped {
            Response::StatusOk { report } => assert_eq!(report.workspaces.len(), 1),
            other => panic!("expected StatusOk, got {other:?}"),
        }

        assert!(matches!(
            dispatch_with_context(&state, Request::WorkspaceList, other_ctx).await,
            Response::WorkspaceListOk { nodes } if nodes.len() == 1
        ));

        // Unregistered directory owned by another UID cannot be initialized.
        let unreg_dir = temp.path().join("unreg-ws");
        std::fs::create_dir_all(&unreg_dir).unwrap();
        let unreg_resp = dispatch_with_context(
            &state,
            Request::Init {
                workspace: unreg_dir.to_string_lossy().to_string(),
            },
            other_ctx,
        )
        .await;
        assert!(matches!(
            unreg_resp,
            Response::Error {
                code: ErrorCode::PermissionDenied,
                message,
            } if message.contains("permission denied")
        ));

        // Owner UID and root (0) retain access to unscoped status and pass auth on scoped status.
        for allowed_uid in [owner_uid, 0] {
            let unscoped_allowed = dispatch_with_context(
                &state,
                Request::Status { workspace: None },
                DispatchContext::new(Some(allowed_uid)),
            )
            .await;
            match unscoped_allowed {
                Response::StatusOk { report } => assert_eq!(report.workspaces.len(), 1),
                other => panic!("expected StatusOk for uid {allowed_uid}, got {other:?}"),
            }
        }
    }

    #[tokio::test]
    async fn cleanup_preview_requires_the_workspace_owner() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(JoinRecordingBackend::new(temp.path()));
        let live = backend.data_root().join("ws-abc123");
        std::fs::create_dir_all(&live).unwrap();
        let link = temp.path().join("ws");
        std::os::unix::fs::symlink(&live, &link).unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            temp.path().join("state"),
        ));
        state.mark_bootstrapped();
        let mut index = ws_ckpt_common::SnapshotIndex::new(link.clone());
        index.owner_uid = Some(1000);
        state
            .register_workspace("ws-abc123".into(), link.clone(), index)
            .unwrap();
        let owner = workspace_owner_uid(&state.get_by_wsid("ws-abc123").unwrap())
            .await
            .unwrap();

        for workspace in ["ws-abc123", link.to_str().unwrap()] {
            for uid in [0, owner, owner + 1] {
                let request = Request::CleanupPreview {
                    workspace: workspace.into(),
                    keep: Some(0),
                };
                let response =
                    dispatch_with_context(&state, request, DispatchContext::new(Some(uid))).await;
                if uid == 0 || uid == owner {
                    assert!(
                        matches!(response, Response::CleanupPreviewOk { .. }),
                        "{uid}: {response:?}"
                    );
                } else {
                    assert!(
                        matches!(
                            response,
                            Response::Error {
                                code: ErrorCode::PermissionDenied,
                                ..
                            }
                        ),
                        "{uid}: {response:?}"
                    );
                }
            }
        }

        let request = Request::CleanupPreview {
            workspace: temp.path().join("unknown").to_str().unwrap().into(),
            keep: None,
        };
        assert!(matches!(
            dispatch(&state, request).await,
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                ..
            }
        ));
    }

    #[tokio::test]
    async fn missing_live_target_dangling_symlink_preserves_owner_access() {
        use std::os::unix::fs::symlink;

        let temp = tempfile::tempdir().unwrap();
        let owner_uid =
            live_or_real_path_owner_uid(temp.path()).expect("temp dir should have unix uid");
        let other_uid = if owner_uid == 65_534 { 65_533 } else { 65_534 };

        // Case 1: Persisted `owner_uid` survives even if the live subvolume target
        // is missing and the registration symlink is dangling.
        let ws_persisted = temp.path().join("ws-persisted");
        symlink(temp.path().join("missing-subvol-1"), &ws_persisted).unwrap();
        let mut idx_persisted = ws_ckpt_common::SnapshotIndex::new(ws_persisted.clone());
        idx_persisted.owner_uid = Some(other_uid);

        // Case 2: Legacy upgraded registration (`owner_uid: None`) with a dangling
        // symlink fails closed (`None`) for non-root callers instead of guessing
        // ownership from `path.parent()`, while root (UID 0) retains admin access.
        let ws_upgraded = temp.path().join("ws-upgraded");
        symlink(temp.path().join("missing-subvol-2"), &ws_upgraded).unwrap();
        let idx_upgraded = ws_ckpt_common::SnapshotIndex::new(ws_upgraded.clone());

        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            temp.path().join("state"),
        ));
        state
            .register_workspace("ws-p".to_string(), ws_persisted.clone(), idx_persisted)
            .unwrap();
        state
            .register_workspace("ws-u".to_string(), ws_upgraded.clone(), idx_upgraded)
            .unwrap();

        let p_arc = state.get_by_wsid("ws-p").unwrap();
        assert_eq!(workspace_owner_uid(&p_arc).await, Some(other_uid));
        let u_arc = state.get_by_wsid("ws-u").unwrap();
        assert_eq!(workspace_owner_uid(&u_arc).await, None);

        // Case 1: Persisted owner (`other_uid`) is NOT denied RecoverPreview when live is missing.
        let persisted_owner_preview = dispatch_with_context(
            &state,
            Request::RecoverPreview {
                workspace: ws_persisted.to_string_lossy().to_string(),
            },
            DispatchContext::new(Some(other_uid)),
        )
        .await;
        assert!(
            !matches!(
                &persisted_owner_preview,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ),
            "persisted owner must not be denied RecoverPreview when live target is missing: {persisted_owner_preview:?}"
        );

        // Case 2: Legacy missing-owner dangling symlink denies non-root callers (fail-closed)
        // and allows root (UID 0) recovery/unregister.
        let non_root_preview = dispatch_with_context(
            &state,
            Request::RecoverPreview {
                workspace: ws_upgraded.to_string_lossy().to_string(),
            },
            DispatchContext::new(Some(owner_uid)),
        )
        .await;
        if owner_uid != 0 {
            assert!(matches!(
                non_root_preview,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    message,
                } if message.contains("permission denied")
            ));
        }
        let non_owner_unreg = dispatch_with_context(
            &state,
            Request::Unregister {
                workspace: ws_upgraded.to_string_lossy().to_string(),
            },
            DispatchContext::new(Some(other_uid)),
        )
        .await;
        assert!(matches!(
            non_owner_unreg,
            Response::Error {
                code: ErrorCode::PermissionDenied,
                message,
            } if message.contains("permission denied")
        ));
        let root_preview = dispatch_with_context(
            &state,
            Request::RecoverPreview {
                workspace: ws_upgraded.to_string_lossy().to_string(),
            },
            DispatchContext::new(Some(0)),
        )
        .await;
        assert!(
            !matches!(
                &root_preview,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ),
            "root must retain admin access on legacy missing-owner workspace: {root_preview:?}"
        );
    }

    #[tokio::test]
    async fn unregistered_symlink_path_is_denied_for_non_root_init() {
        use std::os::unix::fs::symlink;

        let temp = tempfile::tempdir().unwrap();
        let target = temp.path().join("victim-dir");
        std::fs::create_dir(&target).unwrap();
        let link = temp.path().join("attacker-link");
        symlink(&target, &link).unwrap();

        let owner_uid = live_or_real_path_owner_uid(&target).unwrap();
        let caller_uid = if owner_uid == 0 { 1000 } else { owner_uid };

        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            temp.path().join("state"),
        ));
        let resp = dispatch_with_context(
            &state,
            Request::Init {
                workspace: link.to_string_lossy().to_string(),
            },
            DispatchContext::new(Some(caller_uid)),
        )
        .await;
        assert!(
            matches!(
                resp,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ),
            "non-root init through unregistered symlink must be denied with PermissionDenied, got {resp:?}"
        );
    }

    #[tokio::test]
    async fn global_delete_uses_caller_ownership_scope_for_resolution_and_ambiguity() {
        use chrono::Utc;
        use ws_ckpt_common::SnapshotMeta;

        let temp = tempfile::tempdir().unwrap();
        let ws_a1 = temp.path().join("ws-a1");
        let ws_b1 = temp.path().join("ws-b1");
        let uid_a = 10_011;
        let uid_b = 10_012;
        let meta = SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: vec![],
        };

        let mut idx_a1 = ws_ckpt_common::SnapshotIndex::new(ws_a1.clone());
        idx_a1.owner_uid = Some(uid_a);
        idx_a1
            .snapshots
            .insert("shared-snap".to_string(), meta.clone());

        let mut idx_b1 = ws_ckpt_common::SnapshotIndex::new(ws_b1.clone());
        idx_b1.owner_uid = Some(uid_b);
        idx_b1
            .snapshots
            .insert("shared-snap".to_string(), meta.clone());

        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            temp.path().join("state"),
        ));
        state
            .register_workspace("ws-a1".to_string(), ws_a1, idx_a1)
            .unwrap();
        state
            .register_workspace("ws-b1".to_string(), ws_b1, idx_b1)
            .unwrap();

        // Register a second workspace for uid_a with the same snapshot ID -> must report ambiguity.
        let ws_a2 = temp.path().join("ws-a2");
        let mut idx_a2 = ws_ckpt_common::SnapshotIndex::new(ws_a2.clone());
        idx_a2.owner_uid = Some(uid_a);
        idx_a2.snapshots.insert("shared-snap".to_string(), meta);
        state
            .register_workspace("ws-a2".to_string(), ws_a2, idx_a2)
            .unwrap();

        let ambiguous = dispatch_with_context(
            &state,
            Request::Delete {
                workspace: None,
                snapshot: "shared-snap".to_string(),
                force: false,
            },
            DispatchContext::new(Some(uid_a)),
        )
        .await;
        assert!(
            matches!(
                &ambiguous,
                Response::Error {
                    code: ErrorCode::SnapshotNotFound,
                    message,
                } if message.contains("multiple workspaces")
            ),
            "expected ambiguity error for caller owning two matching workspaces, got {ambiguous:?}"
        );

        // Meanwhile uid_b owns only ONE workspace with `shared-snap`, so global delete
        // must NOT fail with "snapshot not found" or "multiple workspaces" due to uid_a's copies.
        let resp_b = dispatch_with_context(
            &state,
            Request::Delete {
                workspace: None,
                snapshot: "shared-snap".to_string(),
                force: false,
            },
            DispatchContext::new(Some(uid_b)),
        )
        .await;
        assert!(
            !matches!(
                &resp_b,
                Response::Error { message, .. }
                    if message.contains("snapshot not found")
                        || message.contains("multiple workspaces")
            ),
            "uid_b's unique snapshot match must resolve cleanly despite uid_a's same-ID snapshots: {resp_b:?}"
        );
    }

    #[tokio::test]
    async fn workspace_owner_uid_prefers_recorded_owner_and_fails_closed_on_dangling_without_record(
    ) {
        let dir = tempfile::tempdir().unwrap();
        let state = DaemonState::new(
            ws_ckpt_common::DaemonConfig::default(),
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                dir.path().join("data"),
                dir.path().join("test.img"),
            )),
            dir.path().join("state"),
        );

        let target = dir.path().join("target-dir");
        std::fs::create_dir(&target).unwrap();
        let link = dir.path().join("ws-link");
        std::os::unix::fs::symlink(&target, &link).unwrap();

        // 1. Authoritative recorded_owner must take precedence over symlink target ownership.
        let expected_uid = 424242;
        let mut idx = ws_ckpt_common::SnapshotIndex::new(link.clone());
        idx.owner_uid = Some(expected_uid);
        state
            .register_workspace("ws-rec".into(), link.clone(), idx)
            .unwrap();
        let ws_rec = state.get_by_wsid("ws-rec").unwrap();
        assert_eq!(workspace_owner_uid(&ws_rec).await, Some(expected_uid));

        // 2. Dangling symlink with no recorded_owner must fail closed (`None`) instead of
        //    falling back to `path.parent()` ownership.
        let dangling = dir.path().join("ws-dangling");
        std::os::unix::fs::symlink(dir.path().join("missing-subvol"), &dangling).unwrap();
        let mut idx_none = ws_ckpt_common::SnapshotIndex::new(dangling.clone());
        idx_none.owner_uid = None;
        state
            .register_workspace("ws-none".into(), dangling, idx_none)
            .unwrap();
        let ws_none = state.get_by_wsid("ws-none").unwrap();
        assert_eq!(workspace_owner_uid(&ws_none).await, None);
    }

    #[tokio::test]
    async fn non_root_orphan_recovery_enforces_ownership_and_rejects_parent_symlinks() {
        use std::os::unix::fs::{symlink, MetadataExt};

        let dir = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                dir.path().join("data"),
                crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
            )),
            dir.path().join("state"),
        ));
        let owned_parent = dir.path().join("owned");
        let ws = owned_parent.join("proj");
        let bak = owned_parent.join("proj.pre-init-bak");
        std::fs::create_dir_all(&bak).unwrap();
        std::fs::write(bak.join("secret.txt"), "keep").unwrap();
        let owner_uid = std::fs::symlink_metadata(&owned_parent).unwrap().uid();
        let attacker_uid = if owner_uid == 65_534 { 65_533 } else { 65_534 };
        let ws_str = ws.to_string_lossy().to_string();

        for req in [
            Request::RecoverPreview {
                workspace: ws_str.clone(),
            },
            Request::Recover {
                workspace: ws_str.clone(),
            },
            Request::RecoverConfirmed {
                preview: ws_ckpt_common::RecoveryPreview {
                    ws_id: None,
                    registration_path: ws_str.clone(),
                    snapshot_count: 0,
                    confirmation_digest: [0; 32],
                },
            },
            Request::Init {
                workspace: ws_str.clone(),
            },
            Request::Checkpoint {
                workspace: ws_str.clone(),
                id: "s1".into(),
                message: None,
                metadata: Default::default(),
                pin: false,
            },
        ] {
            let resp = dispatch_with_context(
                &state,
                req,
                DispatchContext {
                    peer_uid: Some(attacker_uid),
                },
            )
            .await;
            assert!(
                matches!(
                    resp,
                    Response::Error {
                        code: ErrorCode::PermissionDenied,
                        ..
                    }
                ),
                "foreign caller must be denied: {resp:?}"
            );
        }

        let alias_root = dir.path().join("alias-root");
        std::fs::create_dir_all(&alias_root).unwrap();
        symlink(&owned_parent, alias_root.join("sym")).unwrap();
        let via_symlink = alias_root.join("sym/proj").to_string_lossy().to_string();
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::Recover {
                    workspace: via_symlink
                },
                DispatchContext {
                    peer_uid: Some(owner_uid)
                },
            )
            .await,
            Response::Error {
                code: ErrorCode::PermissionDenied,
                ..
            }
        ));
        assert!(bak.join("secret.txt").is_file());

        // Owner preview + confirmed recovery succeeds when owner_uid != 0; root (0) always succeeds.
        let effective_peer = (owner_uid != 0).then_some(owner_uid).or(Some(0));
        let Response::RecoverPreviewOk { preview } = dispatch_with_context(
            &state,
            Request::RecoverPreview {
                workspace: ws_str.clone(),
            },
            DispatchContext {
                peer_uid: effective_peer,
            },
        )
        .await
        else {
            panic!("expected RecoverPreviewOk for authorized caller");
        };
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::RecoverConfirmed { preview },
                DispatchContext {
                    peer_uid: effective_peer
                },
            )
            .await,
            Response::RecoverWithWarning { .. }
        ));
        assert!(ws.join("secret.txt").is_file());
    }

    #[tokio::test]
    async fn non_root_preserves_v2_identity_init_syntax_and_stale_recovery_codes() {
        use std::os::unix::fs::MetadataExt;
        use ws_ckpt_common::GuardedCheckpointRejectionCodeV2;

        let dir = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                dir.path().join("data"),
                crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
            )),
            dir.path().join("state"),
        ));
        let caller_uid = std::fs::symlink_metadata(dir.path())
            .unwrap()
            .uid()
            .max(1000);
        let foreign_uid = caller_uid + 1;

        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::Init {
                    workspace: "relative/ws".into()
                },
                DispatchContext {
                    peer_uid: Some(caller_uid)
                },
            )
            .await,
            Response::Error {
                code: ErrorCode::InvalidPath,
                ..
            }
        ));
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::WorkspaceIdentityV2 {
                    registration_path: dir.path().join("missing").to_string_lossy().into(),
                },
                DispatchContext {
                    peer_uid: Some(foreign_uid)
                },
            )
            .await,
            Response::GuardedCheckpointV2Rejected {
                code: GuardedCheckpointRejectionCodeV2::WorkspaceNotFound,
                ..
            }
        ));
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::WorkspaceIdentityV2 {
                    registration_path: "relative/path".into(),
                },
                DispatchContext {
                    peer_uid: Some(foreign_uid)
                },
            )
            .await,
            Response::GuardedCheckpointV2Rejected {
                code: GuardedCheckpointRejectionCodeV2::InvalidRegistrationPath,
                ..
            }
        ));

        let reg_path = dir.path().join("reg");
        std::fs::create_dir(&reg_path).unwrap();
        let mut idx = ws_ckpt_common::SnapshotIndex::new(reg_path.clone());
        idx.owner_uid = Some(caller_uid);
        state
            .register_workspace("ws-owned".into(), reg_path.clone(), idx)
            .unwrap();
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::WorkspaceIdentityV2 {
                    registration_path: reg_path.to_string_lossy().into(),
                },
                DispatchContext {
                    peer_uid: Some(foreign_uid)
                },
            )
            .await,
            Response::GuardedCheckpointV2Rejected {
                code: GuardedCheckpointRejectionCodeV2::CallerMismatch,
                ..
            }
        ));

        // Stale registered preview must return WorkspaceNotFound without orphan fallback.
        let bak = dir.path().join("reg.pre-init-bak");
        std::fs::create_dir_all(&bak).unwrap();
        state.unregister_workspace("ws-owned").await;
        let stale_preview = ws_ckpt_common::RecoveryPreview {
            ws_id: Some("ws-owned".into()),
            registration_path: reg_path.to_string_lossy().into(),
            snapshot_count: 0,
            confirmation_digest: [0; 32],
        };
        assert!(matches!(
            dispatch_with_context(
                &state,
                Request::RecoverConfirmed {
                    preview: stale_preview
                },
                DispatchContext {
                    peer_uid: Some(caller_uid)
                },
            )
            .await,
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                ..
            }
        ));
        assert!(bak.is_dir());
    }
}
