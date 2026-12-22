#!/usr/bin/env bash
# detect.sh — Check if OpenClaw is installed and compatible.
# Exit 0 = ready to install, non-0 = not available.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-openclaw}"
COMPONENT="${ANOLISA_COMPONENT:-agent-memory}"
# Read-only readiness probe: when HOME and state-dir overrides are unset,
# degrade to a binary-only check rather than failing before probing OPENCLAW_BIN
# (unlike install.sh/uninstall.sh, which mutate state and require a state dir).
OPENCLAW_HOME="${OPENCLAW_HOME:-${HOME:+$HOME/.openclaw}}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR:-$OPENCLAW_HOME}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR%/}"
OPENCLAW_BIN="${OPENCLAW_BIN:-openclaw}"

if [ -n "$OPENCLAW_STATE_DIR" ] && [ -d "$OPENCLAW_STATE_DIR" ]; then
    echo "[${COMPONENT}] ${AGENT}: detected ${OPENCLAW_STATE_DIR} config directory"
    exit 0
fi

if command -v "$OPENCLAW_BIN" &>/dev/null; then
    echo "[${COMPONENT}] ${AGENT}: detected openclaw binary (${OPENCLAW_BIN})"
    exit 0
fi

if [ -n "$OPENCLAW_STATE_DIR" ]; then
    echo "[${COMPONENT}] ${AGENT}: not detected (neither ${OPENCLAW_STATE_DIR} nor ${OPENCLAW_BIN} binary found)" >&2
else
    echo "[${COMPONENT}] ${AGENT}: not detected (OPENCLAW_STATE_DIR/HOME unset and ${OPENCLAW_BIN} binary not found)" >&2
fi
exit 1
