# ws-ckpt design decision log

[中文版](review-decisions_zh.md)

This log records ws-ckpt decisions, trade-offs, and when to revisit them.
The first entries draw on seven PRs closed without merging from December 4
to 9, 2026 (UTC+8) and the v0.7.6 preparation commit `4a0456e8a`.
Later entries include PR #11871, closed without merging on December 10, and
merged PRs that establish the OpenClaw compatibility policy; those merged
references are not counted as unmerged closures.

## Recorded decisions

### Log seccomp filter installation failures and continue serving

2026-12-07 · PR #11378

- **Reason.** The daemon loses its own layer of syscall filtering. Restrictions
  imposed by the host or container still apply. At the time, there was no
  recorded failure during normal startup on a supported deployment. Treating
  it as fatal would stop manual checkpoints, rollback, and scheduled snapshots.
- **Revisit when.** A supported deployment reproduces the failure. Weigh the
  security benefit against the cost of taking the service offline.

### Preserve startup compatibility for existing state files

2026-12-07 · PR #11286

- **Reason.** A provisioned deployment can start with a `state.json` symlink
  whose target has yet to be created. The first save replaces the symlink
  with a regular file. Rejecting such links would prevent these deployments
  from starting. A dangling state-directory symlink already fails earlier.
- **Revisit when.** The second persisted-state format is introduced. Design
  version validation, upgrade, and downgrade behavior together.

### Keep the existing snapshot-list sorting precision

2026-12-09 · PR #12035, issue #12034

- **Reason.** Controlled timestamps reproduced the ordering problem for
  snapshots in one workspace within the same millisecond and verified the
  patch. The closure reported no occurrence in ordinary use. The effect
  is limited to `ws-ckpt-list` row order. Rollback and deletion use snapshot
  IDs, and retention uses full-precision ordering in the daemon.
- **Revisit when.** An occurrence in ordinary use justifies weighing the
  maintenance cost of a second timestamp parser.

### Use separate OpenClaw version floors for installation and removal

2026-12-09 · Merged PRs #11982, #12111, #12118

- **Install.** OpenClaw **2026.4.24** is the installation floor for this
  release and supports setting the hook permission for turn-end checkpoints.
- **Uninstall.** OpenClaw **2026.2.13** is the floor for safe configuration
  writes by the standalone uninstaller. A write still depends on the
  available configuration capabilities.
- **Follow-up changes.** State the compatibility ranges separately when
  proposing a legacy or manual-only install. Check both the standalone
  installer and the ANOLISA adapter when changing a version floor or permission.

### Treat CLI reference examples as independent commands

2026-12-10 · PR #11871

- **Scope.** The CLI reference Examples block, not numbered quick-start
  procedures intended to run in sequence.
- **Reason.** The manual closing review confirmed that each command is an
  independent example. IDs such as `snap-002` are illustrative; the block
  need not create them. A rollback command appearing before its preview is
  not a defect in that context. Reordering or switching to a live-workspace
  diff is an optional improvement, not a required fix.
- **Follow-up changes.** Clarify that commands are independent and IDs are
  illustrative in the introduction. If a block is changed into a sequential
  procedure, recheck snapshot prerequisites and preview-before-apply ordering.

<!-- Append new decision topics above this line. -->

## Adding a decision

1. **Choose the relevant topic.** Add new topics at the end of Recorded decisions.
2. **Put the decision in the heading and the reason in the text.** Include the
   date, scope, and when to revisit it. Give readers enough context to understand
   the entry on its own. A PR or issue number is enough for traceability.
3. **Record revisions.** Keep the earlier rationale and identify its replacement
   by title or date. Record cases with no confirmed decision below.

## Pull request records

- **Workspace setup (#11751).** Closed because #10840 already tracked the
  documentation topic. Direct readers to the plugin that owns the workspace
  setting. At the recorded baseline, both troubleshooting guides still show
  `ws-ckpt config set workspace.path`, although the CLI has no `config set`
  subcommand. Check the merged example before marking this addressed.
- **Unmount instructions (#11758).** The closing comment treated the changes
  as wording. The diff used `findmnt --mountpoint` to check the workspace
  root itself and clarified that `skillfs stop` applies to managed mounts.
  Foreground SkillFS and other FUSE mounts have their own unmount procedures.
  If revisited, validate all three procedures separately.
- **Guarded rollback logs (#11474).** The author closed the PR without a
  public reason. Logging mutating rollback requests and recording why an
  operation was rejected or returned an uncertain outcome remains a proposal.
- **Legacy OpenClaw installation (#12093).** The PR proposed enabling the
  plugin on older versions while skipping the turn-end hook permission.
  The author closed it without a public reason.
- **Snapshot diff examples (#11871).** Closed without merging on December 10
  after manual review found neither a missing illustrative snapshot nor the
  rollback/preview order to be a defect in independent examples. The closing
  comment suggested clarifying the introduction instead; see the decision
  above. The earlier Agent approval did not supersede this manual disposition.
