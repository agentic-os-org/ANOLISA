//! Workspace inventory, local snapshot trees and preview-bound operations.

use std::io::{self, IsTerminal, Write};

use anyhow::{bail, ensure, Result};
use clap::{Args, Subcommand};
use ws_ckpt_common::{
    escape_terminal_text as escape, Request, Response, WorkspaceAction, WorkspacePlan,
    WorkspaceTreeNode,
};

use crate::{emit_json, resolve_workspace_arg, send_request_to_daemon, workspace_value_parser};

#[derive(Subcommand)]
pub(super) enum Command {
    /// List registered workspaces, including forks
    List {
        #[arg(long, default_value = "text", value_parser = ["text","json"])]
        format: String,
    },
    /// Permanently delete one fork and its checkpoints, preserving descendants
    Delete(Options),
}

#[derive(Args)]
pub(super) struct Options {
    /// Required workspace ID or path
    #[arg(short='w', long, value_parser=workspace_value_parser())]
    workspace: String,
    /// Show the exact proposed change without reserving or changing anything
    #[arg(long, conflicts_with = "confirm")]
    dry_run: bool,
    /// Explicitly approve the digest of a prior dry run
    #[arg(long, value_name = "DIGEST")]
    confirm: Option<String>,
    #[arg(long, default_value = "text", value_parser = ["text","json"])]
    format: String,
}

async fn request(req: Request) -> Result<Response> {
    match send_request_to_daemon(&req).await? {
        Response::Error { code, message } => bail!("[{code:?}] {}", escape(&message)),
        other => Ok(other),
    }
}

async fn list() -> Result<Vec<WorkspaceTreeNode>> {
    let Response::WorkspaceListOk { nodes } = request(Request::WorkspaceList).await? else {
        bail!("unexpected workspace list response");
    };
    Ok(nodes)
}

pub(super) fn describe(node: &WorkspaceTreeNode) -> String {
    let mut text = String::new();
    if node.recovery_pending {
        text.push_str("  [recovery pending, check daemon logs and restart after repair]");
    }
    if let (Some(parent), Some(snapshot)) = (&node.source_ws_id, &node.source_snapshot_id) {
        text.push_str(&format!("  from {}/{}", escape(parent), escape(snapshot)));
        if !node.source_available {
            text.push_str(" [unavailable]");
        }
    }
    if let Some(hop) = &node.reconnected_from {
        text.push_str(&format!(
            "  via {}/{}",
            escape(&hop.ws_id),
            escape(&hop.snapshot_id)
        ));
    }
    if let Some(at) = node.retained_at {
        text.push_str(&format!("  [preferred since {at}]"));
    }
    text
}

pub(super) async fn run(command: Command) -> Result<()> {
    match command {
        Command::List { format } => {
            let nodes = list().await?;
            if format == "json" {
                emit_json(serde_json::json!({"workspaces": nodes}));
            } else {
                for node in &nodes {
                    println!(
                        "{} {}{}",
                        escape(&node.ws_id),
                        escape(&node.path),
                        describe(node)
                    );
                }
            }
            Ok(())
        }
        Command::Delete(opts) => manage(opts, WorkspaceAction::Delete).await,
    }
}

pub(super) async fn promote(opts: Options, prune: bool) -> Result<()> {
    manage(
        opts,
        if prune {
            WorkspaceAction::Prune
        } else {
            WorkspaceAction::Promote
        },
    )
    .await
}

async fn submit(
    workspace: &str,
    action: WorkspaceAction,
    confirmation: Option<String>,
) -> Result<Box<WorkspacePlan>> {
    let execute = confirmation.is_some();
    let response = request(Request::ManageWorkspace {
        workspace: workspace.into(),
        action,
        confirmation,
    })
    .await?;
    let Response::WorkspacePlanOk { plan, applied } = response else {
        bail!("unexpected workspace operation response");
    };
    ensure!(
        execute == applied && action == plan.action,
        "workspace operation response mismatch"
    );
    Ok(plan)
}

fn show(plan: &WorkspacePlan) {
    eprintln!(
        "{:?} {} {}",
        plan.action,
        escape(&plan.target.ws_id),
        escape(&plan.target.path)
    );
    if let Some(old) = &plan.previous {
        eprintln!("Previous preference: {}", escape(old));
    }
    if plan.action == WorkspaceAction::Prune {
        eprintln!("Keep at {}", escape(&plan.root.path));
    }
    for node in &plan.remove {
        eprintln!(
            "Delete {} {} ({} checkpoints)",
            escape(&node.ws_id),
            escape(&node.path),
            node.snapshot_count
        );
    }
    if !plan.remove.is_empty() {
        eprintln!("Deletion is irreversible.");
    }
}

async fn manage(opts: Options, action: WorkspaceAction) -> Result<()> {
    let workspace = resolve_workspace_arg(&opts.workspace)?;
    let mut plan = submit(&workspace, action, None).await?;
    if opts.format != "json" || (!opts.dry_run && !plan.remove.is_empty()) {
        show(&plan);
    }
    if !opts.dry_run {
        if let Some(provided) = opts.confirm {
            ensure!(provided == plan.digest, "plan changed, run --dry-run again");
        } else if !plan.remove.is_empty() {
            ensure!(
                io::stdin().is_terminal() && io::stderr().is_terminal(),
                "no confirmation, use --dry-run and then --confirm DIGEST"
            );
            eprint!("Type DELETE to proceed: ");
            io::stderr().flush()?;
            let mut input = String::new();
            io::stdin().read_line(&mut input)?;
            ensure!(input.trim() == "DELETE", "cancelled without changes");
        }
        plan = submit(&workspace, action, Some(plan.digest)).await?;
        if action != WorkspaceAction::Delete {
            if let Some(old) = plan
                .previous
                .as_ref()
                .filter(|id| **id != plan.target.ws_id)
            {
                eprintln!("Replaced preference for {}", escape(old));
            }
        }
    }
    if opts.format == "json" {
        emit_json(serde_json::json!({"plan": plan, "applied": !opts.dry_run}));
    } else if opts.dry_run {
        println!("Preview digest: {}", plan.digest);
    } else {
        println!("Completed {:?} for {}", action, escape(&plan.target.ws_id));
    }
    Ok(())
}

pub(super) async fn snapshots(
    workspace: String,
    snapshot: String,
    all: bool,
    format: &str,
) -> Result<()> {
    let Response::SnapshotTreeOk { ws_id, nodes } = request(Request::SnapshotTree {
        workspace,
        snapshot,
        all,
    })
    .await?
    else {
        bail!("unexpected snapshot tree response");
    };
    if format == "json" {
        emit_json(serde_json::json!({"ws_id":ws_id,"nodes":nodes}));
    } else {
        println!("Snapshots of {}", escape(&ws_id));
        for node in nodes {
            let labels = [
                (node.target, " *"),
                (node.head, " [head]"),
                (node.initial, " [initial]"),
                (!node.available, " [unavailable]"),
            ]
            .into_iter()
            .filter_map(|(flag, label)| flag.then_some(label))
            .collect::<String>();
            println!(
                "{}- {}{}",
                "  ".repeat(node.depth as usize),
                escape(&node.id),
                labels
            );
        }
    }
    Ok(())
}
