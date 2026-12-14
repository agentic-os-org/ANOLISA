#!/usr/bin/env bash
# uninstall.sh — Remove tokenless plugin via OpenClaw official CLI.
#
# TODO(adapter-manifest): keep this explicit script while adapter actions are
# invoked by component Makefile/build-all instead of a shared manifest runner.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-openclaw}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
OPENCLAW_HOME="${OPENCLAW_HOME:-$HOME/.openclaw}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR:-$OPENCLAW_HOME}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR%/}"
OPENCLAW_HOME="${OPENCLAW_HOME%/}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
export PATH="$HOME/.local/bin:${OPENCLAW_STATE_DIR%/}/bin:/usr/local/bin:$PATH"

OPENCLAW_BIN_SPEC="${OPENCLAW_BIN:-openclaw}"
OPENCLAW_BIN="$(command -v "$OPENCLAW_BIN_SPEC" 2>/dev/null || true)"
OPENCLAW_CFG="${OPENCLAW_CONFIG_PATH:-$OPENCLAW_STATE_DIR/openclaw.json}"

echo "[${COMPONENT}] Removing ${AGENT} plugin..."

if [ -n "$OPENCLAW_BIN" ]; then
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: env -u OPENCLAW_HOME OPENCLAW_STATE_DIR=$OPENCLAW_STATE_DIR $OPENCLAW_BIN plugins uninstall tokenless --force"
    else
        # A refusal and an already absent plugin can both return nonzero.
        env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" "$OPENCLAW_BIN" plugins uninstall tokenless --force || true
    fi
fi

# Preview the same evidence as a real no-CLI run without failing the preview.
incomplete=0
preserve() {
    incomplete=1
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: Preserve $1"
    else
        echo "[${COMPONENT}] ERROR: $1" >&2
    fi
}

# A directory name alone cannot establish ownership of a local plugin.
for leftover in "$OPENCLAW_STATE_DIR/plugins/tokenless" "$OPENCLAW_STATE_DIR/extensions/tokenless"; do
    if [ -e "$leftover" ] || [ -L "$leftover" ]; then
        if [ -z "$OPENCLAW_BIN" ]; then
            preserve "$leftover (OpenClaw CLI unavailable, OPENCLAW_BIN=$OPENCLAW_BIN_SPEC)."
        elif [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: If $leftover remains after 'plugins uninstall', stop and keep the adapter and receipt."
        else
            preserve "$leftover is still there after 'plugins uninstall'."
        fi
    fi
done

if [ -n "$OPENCLAW_BIN" ] && [ "$DRY_RUN" = "1" ]; then
    exit 0
fi

if [ -z "$OPENCLAW_BIN" ]; then
    # Users can remove plugin files without clearing the registration. Only
    # grep status 1 means no match. A failed read must keep the retry receipt.
    if [ -e "$OPENCLAW_CFG" ] || [ -L "$OPENCLAW_CFG" ]; then
        status=2
        if [ -f "$OPENCLAW_CFG" ]; then
            status=0
            LC_ALL=C grep -Eq '(^|[^[:alnum:]_-])tokenless([^[:alnum:]_-]|$)' -- "$OPENCLAW_CFG" || status=$?
        fi
        if [ "$status" != 1 ]; then
            reason=""
            if [ "$status" = 0 ]; then
                reason=" A standalone 'tokenless' anywhere in the file, even outside the registration fields, blocks cleanup without the CLI."
            fi
            preserve "$OPENCLAW_CFG: registration cannot be confirmed gone (OpenClaw CLI unavailable, OPENCLAW_BIN=$OPENCLAW_BIN_SPEC).$reason"
        fi
    fi
    if [ "$incomplete" = 0 ]; then
        if [ "$DRY_RUN" = 1 ]; then
            echo "DRY-RUN: No plugin paths and no registration found in $OPENCLAW_CFG."
        else
            echo "[${COMPONENT}] OpenClaw CLI unavailable (OPENCLAW_BIN=$OPENCLAW_BIN_SPEC). No plugin paths and no registration found in $OPENCLAW_CFG."
        fi
        exit 0
    fi
fi

if [ "$incomplete" = 1 ]; then
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: Uninstall would stop and keep the adapter and receipt."
        exit 0
    fi
    echo "[${COMPONENT}] Inspect and back up the profile. Restore the CLI or move aside the plugin paths and clear stale Tokenless registrations in $OPENCLAW_CFG, then retry uninstall." >&2
    exit 1
fi

echo "[${COMPONENT}] No ${AGENT} plugin files remain."
