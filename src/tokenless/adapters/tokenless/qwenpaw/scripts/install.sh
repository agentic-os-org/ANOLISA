#!/usr/bin/env bash
# install.sh — Install the tokenless plugin into QwenPaw through its own CLI.
#
# Run QwenPaw's offline installer in an empty temporary profile to validate the
# bundle and install its requirements. QwenPaw 2.0.0 copies the bundle and runs
# pip; its agent-config sync returns immediately for our general plugin (whose
# meta has no tool_name). At startup its loader scans plugin directories rather
# than a separate installation registry. These conclusions are specific to:
# https://github.com/agentscope-ai/QwenPaw/blob/d0b9194d7cb90d6ade1d6f99fadf1a0fb7c7670d/src/qwenpaw/cli/plugin_commands.py#L341-L352
# https://github.com/agentscope-ai/QwenPaw/blob/d0b9194d7cb90d6ade1d6f99fadf1a0fb7c7670d/src/qwenpaw/cli/plugin_commands.py#L552-L640
# https://github.com/agentscope-ai/QwenPaw/blob/d0b9194d7cb90d6ade1d6f99fadf1a0fb7c7670d/src/qwenpaw/plugins/loader.py#L132-L165
# The empty profile also avoids the destructive live-install path. Publish only
# with an exclusive rename; upgrades retain the old directory as a backup.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwenpaw}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
# Only an absolute HOME can supply implicit user paths.
HOME_DIR="${HOME:-}"
case "$HOME_DIR" in
    /*) ;;
    *) HOME_DIR="" ;;
esac
QWENPAW_BIN="${QWENPAW_BIN:-}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
QWENPAW_HOME_DIR="${QWENPAW_HOME:-${HOME_DIR:+${HOME_DIR%/}/.qwenpaw}}"
USER_LOCAL_BIN="${HOME_DIR:+${HOME_DIR%/}/.local/bin:}"
export PATH="${QWENPAW_HOME_DIR:+${QWENPAW_HOME_DIR%/}/bin:}${USER_LOCAL_BIN}/usr/local/bin${PATH:+:$PATH}"

PLUGIN_ID="tokenless"
PLUGIN_SRC="$ADAPTER_DIR/qwenpaw"
OWNER_MARKER="anolisa:qwenpaw:1"

# QwenPaw installs requirements.txt with its own interpreter (the CLI's
# shebang). On a platform without a matching wheel pip installs nothing and
# still exits 0, and a released wheel can export every class name the plugin
# imports while still predating a field the plugin passes: the published 0.8.4
# wheel had no PostToolRequest.command, so a name-level check passed and every
# tool call died with a TypeError. Ask the bundle's own plugin.py what it needs
# and prove the installed wheel provides it. QWENPAW_PYTHON overrides the
# interpreter; a CLI without a Python shebang (frozen build) is left unverified.
check_sdk() {
    local python="${QWENPAW_PYTHON:-}"
    if [ -z "$python" ]; then
        python="$(sed -n '1s/^#![[:space:]]*//p' "$QWENPAW_BIN")"
        case "$python" in
            /usr/bin/env\ *) python="$(command -v "${python#/usr/bin/env }" 2>/dev/null || true)" ;;
        esac
    fi
    if [ -z "$python" ] || [ ! -x "$python" ] || ! "$python" --version 2>&1 | grep -q '^Python '; then
        return 2
    fi
    ANOLISA_PLUGIN_PY="$PLUGIN_SRC/plugin.py" "$python" - <<'PY'
import importlib.util
import os
import sys
import types

plugin_py = os.environ["ANOLISA_PLUGIN_PY"]


def fail(reason):
    # Both callers capture stdout, so the reason lands in the script's own
    # report instead of only in this process' stderr.
    print(reason)
    sys.exit(1)


try:
    import anolisa_tokenless as sdk
except ImportError as error:
    fail(f"anolisa_tokenless is not importable by {sys.executable}: {error}")

if not hasattr(sdk, "RecoveryMethod"):
    fail(f"anolisa_tokenless {sdk.__version__} predates the SDK surface the plugin needs")


def declared_gaps():
    """What the bundled plugin.py declares this wheel to be missing."""
    # plugin.py owns the declaration, so the verdict cannot drift from what the
    # plugin actually constructs. It imports AgentScope at module level, which
    # is QwenPaw's dependency and not this interpreter's, so stub those modules.
    for name, attributes in {
        "agentscope": (),
        "agentscope.message": ("TextBlock", "ToolResultState"),
        "agentscope.middleware": ("MiddlewareBase",),
        "agentscope.tool": ("ToolChunk", "ToolResponse"),
    }.items():
        module = types.ModuleType(name)
        module.__path__ = []
        for attribute in attributes:
            setattr(module, attribute, type(attribute, (), {}))
        sys.modules[name] = module
    spec = importlib.util.spec_from_file_location("tokenless_qwenpaw_plugin", plugin_py)
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    return bundle._missing_sdk_surface(sdk)


try:
    gaps = declared_gaps()
except Exception as error:
    # A guard that cannot load is no verdict: report it on stderr, which the
    # callers do not capture, and leave the decision to the plugin's own
    # registration check.
    gaps = []
    print(f"could not check the SDK surface declared by {plugin_py}: {error}", file=sys.stderr)
if gaps:
    fail(
        f"anolisa_tokenless {sdk.__version__} lacks {', '.join(gaps)}, which the "
        f"tokenless plugin at {plugin_py} requires"
    )
print(sdk.__version__)
PY
}

# The bundle pins the native SDK wheel by direct URL, and that URL is a GitHub
# Release asset for this exact Tokenless version. A version bump can land on
# main before the matching `tokenless/vX.Y.Z` release is published, and then
# `qwenpaw plugin install` dies inside pip with a bare "HTTP error 404" that
# never says which asset is missing. Probe the asset for this host first so the
# failure names the asset, its release tag, and how to close the gap.
#
# The probe is advisory: with no probe tool, no wheel line matching this
# platform, or an unreachable network it stays out of the way and leaves the
# verdict to pip. Only an explicit 404 reads as "this asset cannot be
# downloaded" -- it says nothing about whether the release itself exists.
# ANOLISA_SKIP_WHEEL_PREFLIGHT=1 turns the probe off for offline mirrors.
wheel_url_for_host() {
    local pattern
    case "$(uname -s 2>/dev/null || true)/$(uname -m 2>/dev/null || true)" in
        Linux/x86_64)  pattern='manylinux_2_17_x86_64' ;;
        Linux/aarch64) pattern='manylinux_2_17_aarch64' ;;
        Darwin/arm64)  pattern='macosx_11_0_arm64' ;;
        Darwin/x86_64) pattern='macosx_11_0_x86_64' ;;
        *)             return 0 ;;
    esac
    sed -n "s|^anolisa-tokenless @ \(https://[^ ;]*${pattern}[^ ;]*\.whl\).*|\1|p" \
        "$PLUGIN_SRC/requirements.txt" | head -n 1
}

probe_http_status() {
    local url="$1" timeout="${ANOLISA_TOKENLESS_PROBE_TIMEOUT:-15}"
    if command -v curl >/dev/null 2>&1; then
        # curl prints 000 when it cannot reach the host at all.
        curl -sIL -o /dev/null --max-time "$timeout" -w '%{http_code}' "$url" 2>/dev/null || true
        return 0
    fi
    if command -v python3 >/dev/null 2>&1; then
        python3 - "$url" "$timeout" <<'PY' 2>/dev/null || true
import sys
import threading
import urllib.error
import urllib.request

url, timeout = sys.argv[1], float(sys.argv[2])
verdict = []


def probe():
    request = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            verdict.append(response.status)
    except urllib.error.HTTPError as error:
        verdict.append(error.code)
    except (urllib.error.URLError, OSError, ValueError):
        pass  # unreachable host: no verdict, leave it to pip


# urlopen's timeout bounds each socket operation, not the whole exchange: a
# server or proxy that dribbles response headers, or a chain of slow redirects,
# keeps it busy for many multiples of ANOLISA_TOKENLESS_PROBE_TIMEOUT. curl's
# --max-time is a total cap, so hold the same line here -- past the deadline the
# probe reports nothing and the verdict stays with pip.
worker = threading.Thread(target=probe, daemon=True)
worker.start()
worker.join(timeout)
if verdict and not worker.is_alive():
    print(verdict[0])
PY
        return 0
    fi
    return 1
}

preflight_wheel() {
    if [ "${ANOLISA_SKIP_WHEEL_PREFLIGHT:-0}" = "1" ]; then
        return 0
    fi
    local url status tag
    url="$(wheel_url_for_host)" || return 0
    if [ -z "$url" ]; then
        return 0
    fi
    status="$(probe_http_status "$url")" || return 0
    if [ "$status" = "404" ]; then
        # A lone 404 can also be a truncated redirect chain or a proxy hiccup,
        # and a wrong verdict here blocks an install that would otherwise work,
        # so confirm it before believing it.
        status="$(probe_http_status "$url")" || return 0
    fi
    case "$status" in
        404) ;;
        # Published, still redirecting, or unreachable: no verdict, pip decides.
        2??|3??|000|"") return 0 ;;
        *)
            echo "[${COMPONENT}] Could not verify the SDK wheel at ${url} (probe reported HTTP ${status}); leaving the verdict to pip." >&2
            return 0
            ;;
    esac
    tag="${url#*/tokenless/v}"
    tag="${tag%%/*}"
    cat >&2 <<EOF
[${COMPONENT}] The Tokenless ${tag} Python SDK wheel asset is unavailable (HTTP 404):
[${COMPONENT}]   ${url}
[${COMPONENT}] This package was built from a source tree already at ${tag}, but that asset
[${COMPONENT}] cannot be downloaded. A maintainer must check whether the GitHub Release
[${COMPONENT}] \`tokenless/v${tag}\` exists:
[${COMPONENT}]   - it does not: push the \`tokenless/v${tag}\` tag and approve the \`release\`
[${COMPONENT}]     environment so the publish workflow uploads the wheels;
[${COMPONENT}]   - it does: the upload was incomplete, so delete that release and re-run
[${COMPONENT}]     the publish workflow, which refuses to overwrite an existing release.
[${COMPONENT}] Until the asset is downloadable, install a Tokenless package whose version
[${COMPONENT}] already has published wheels.
[${COMPONENT}] Behind an offline or mirrored network, re-run with
[${COMPONENT}] ANOLISA_SKIP_WHEEL_PREFLIGHT=1 to let pip resolve the wheel itself.
EOF
    return 1
}

echo "[${COMPONENT}] Installing ${AGENT} plugin..."

if [ ! -f "$PLUGIN_SRC/plugin.json" ] || [ ! -f "$PLUGIN_SRC/plugin.py" ] || [ ! -f "$PLUGIN_SRC/requirements.txt" ]; then
    echo "[${COMPONENT}] Missing plugin.json, plugin.py or requirements.txt in $PLUGIN_SRC" >&2
    exit 1
fi

if [ -z "$QWENPAW_BIN" ]; then
    QWENPAW_BIN="$(command -v qwenpaw 2>/dev/null || true)"
fi
if [ -z "$QWENPAW_BIN" ] || [ ! -x "$QWENPAW_BIN" ]; then
    echo "[${COMPONENT}] qwenpaw CLI not found — skipping plugin installation."
    echo "[${COMPONENT}] Install QwenPaw first (https://qwenpaw.agentscope.io/), then run this script again."
    exit 0
fi

# Setup skips an absent CLI, so only require a destination for an install.
QWENPAW_WORKING_DIR="${QWENPAW_WORKING_DIR:-${COPAW_WORKING_DIR:-}}"
if [ -z "$QWENPAW_WORKING_DIR" ]; then
    if [ -z "$HOME_DIR" ]; then
        echo "[${COMPONENT}] QwenPaw working directory is unresolved. Set QWENPAW_WORKING_DIR, COPAW_WORKING_DIR, or an absolute HOME." >&2
        exit 1
    fi
    if [ -d "${HOME_DIR%/}/.copaw" ]; then
        QWENPAW_WORKING_DIR="${HOME_DIR%/}/.copaw"
    else
        QWENPAW_WORKING_DIR="${HOME_DIR%/}/.qwenpaw"
    fi
fi
PLUGIN_DST="${QWENPAW_WORKING_DIR%/}/plugins/${PLUGIN_ID}"

if [ "$DRY_RUN" = "1" ]; then
    echo "DRY-RUN: prepare $PLUGIN_SRC in an isolated QwenPaw profile and safely publish to $PLUGIN_DST"
    exit 0
fi

already_present=0
expected_identity=""
# An empty real directory contains no plugin data; rmdir is atomic and refuses
# to remove a non-empty directory. Do not follow a symlink, including a dangling
# one, even when the caller has opted into replacing an unowned plugin.
if [ -d "$PLUGIN_DST" ] && [ ! -L "$PLUGIN_DST" ]; then
    rmdir "$PLUGIN_DST" 2>/dev/null || true
fi
if [ -e "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
    # Matching files are enough for a no-op, not proof of ownership. Never
    # delete or rewrite the directory, including additional user files.
    if [ -d "$PLUGIN_DST" ] && [ ! -L "$PLUGIN_DST" ]; then
        already_present=1
        for file in plugin.json plugin.py requirements.txt; do
            if [ -L "$PLUGIN_DST/$file" ] || ! cmp -s "$PLUGIN_SRC/$file" "$PLUGIN_DST/$file"; then
                already_present=0
                break
            fi
        done
    fi
    if [ "$already_present" -eq 0 ]; then
        if [ ! -d "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
            echo "[${COMPONENT}] $PLUGIN_DST is not a real directory and was left unchanged." >&2
            exit 1
        fi
        if { [ ! -f "$PLUGIN_DST/.tokenless-owner" ] || [ -L "$PLUGIN_DST/.tokenless-owner" ] ||
             [ "$(cat "$PLUGIN_DST/.tokenless-owner" 2>/dev/null)" != "$OWNER_MARKER" ]; } &&
             [ "${ANOLISA_TOKENLESS_FORCE_ADAPTERS:-0}" != "1" ]; then
            echo "[${COMPONENT}] $PLUGIN_DST already exists and was left unchanged; ownership is unverified." >&2
            echo "[${COMPONENT}] Move it aside, or set ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 to preserve it in a backup and install the new bundle." >&2
            exit 1
        fi
        if ! command -v python3 >/dev/null 2>&1; then
            echo "[${COMPONENT}] Python 3 is required to safely upgrade the plugin." >&2
            exit 1
        fi
        # Remember this particular directory, so a replacement that appears
        # while QwenPaw prepares the bundle is not treated as our upgrade.
        expected_identity="$(python3 - "$PLUGIN_DST" <<'PY'
import os
import stat
import sys

entry = os.lstat(sys.argv[1])
if not stat.S_ISDIR(entry.st_mode):
    sys.exit("Existing plugin is no longer a directory")
print(f"{entry.st_dev}:{entry.st_ino}")
PY
)"
    else
        echo "[${COMPONENT}] Matching plugin files already exist at $PLUGIN_DST; leaving all files unchanged."
    fi
fi

if [ "$already_present" -eq 0 ]; then
    # QwenPaw may replace the destination even without --force when its API is
    # running. An empty profile has no last_api and cannot contact that API.
    if ! preflight_wheel; then
        echo "[${COMPONENT}] Not handing QwenPaw a bundle whose SDK wheel cannot be downloaded." >&2
        exit 1
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "[${COMPONENT}] Python 3 is required to publish the plugin without replacing existing files." >&2
        exit 1
    fi
    mkdir -p "${QWENPAW_WORKING_DIR%/}/plugins"
    stage="$(mktemp -d "${QWENPAW_WORKING_DIR%/}/plugins/.anolisa-tokenless.XXXXXXXX")"
    trap 'rm -rf -- "$stage"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    QWENPAW_WORKING_DIR="$stage" "$QWENPAW_BIN" plugin install "$PLUGIN_SRC"
    staged_plugin="$stage/plugins/$PLUGIN_ID"

    # QwenPaw may report a failed installation with status 0.
    if [ ! -d "$staged_plugin" ] || [ -L "$staged_plugin" ]; then
        echo "[${COMPONENT}] QwenPaw did not install the plugin in its temporary profile." >&2
        exit 1
    fi
    for file in plugin.json plugin.py requirements.txt; do
        if [ -L "$staged_plugin/$file" ] || ! cmp -s "$PLUGIN_SRC/$file" "$staged_plugin/$file"; then
            echo "[${COMPONENT}] QwenPaw did not install the expected $file; see the output above." >&2
            exit 1
        fi
    done
fi

sdk_version="$(check_sdk)" && sdk_status=0 || sdk_status=$?
case "$sdk_status" in
    0) echo "[${COMPONENT}] anolisa_tokenless ${sdk_version} is importable by QwenPaw's Python." ;;
    2)
        echo "[${COMPONENT}] Could not find QwenPaw's Python interpreter; anolisa_tokenless import left unverified." >&2
        if [ "$already_present" -eq 1 ]; then
            echo "[${COMPONENT}] Matching files were retained; this run did not reinstall their dependencies." >&2
        fi
        ;;
    *)
        echo "[${COMPONENT}] ${sdk_version}" >&2
        echo "[${COMPONENT}] Install a matching anolisa_tokenless wheel into QwenPaw's Python environment (see $PLUGIN_SRC/requirements.txt for the supported platforms)." >&2
        exit 1
        ;;
esac

if [ "$already_present" -eq 0 ]; then
    # rename(2) may replace an empty destination directory, so use the native
    # exclusive rename on Linux/macOS. If unavailable, fail closed. Staging is
    # under the destination's parent, so source and target share a filesystem.
    if ! python3 - "$staged_plugin" "$PLUGIN_DST" "$PLUGIN_SRC" "$expected_identity" "${ANOLISA_TOKENLESS_FORCE_ADAPTERS:-0}" "$OWNER_MARKER" <<'PY'
import ctypes
import errno
import filecmp
import os
import signal
import stat
import sys
import tempfile

source, target, original, expected, force, marker = sys.argv[1:]
files = ("plugin.json", "plugin.py", "requirements.txt")
backup_root = None
backup = None
backed_up = False
staged_identity = None


def identity(path):
    entry = os.lstat(path)
    if not stat.S_ISDIR(entry.st_mode):
        raise RuntimeError(f"Not a real directory: {path}")
    return f"{entry.st_dev}:{entry.st_ino}"


def owned(path):
    # Do not accept an ownership marker reached through a symlink.
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(
            ".tokenless-owner", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory
        )
        with os.fdopen(descriptor, "rb") as handle:
            return handle.read(128) == (marker + "\n").encode()
    finally:
        os.close(directory)


def rename_exclusive(old, new):
    old, new = map(os.fsencode, (old, new))
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        try:
            rename = libc.renameat2
        except AttributeError:
            number = {"x86_64": 316, "aarch64": 276}.get(os.uname().machine)
            if number is None:
                raise RuntimeError("no exclusive rename syscall for this architecture")
            try:
                syscall = libc.syscall
            except AttributeError:
                raise RuntimeError("libc exposes neither renameat2 nor syscall") from None
            syscall.restype = ctypes.c_long
            result = syscall(
                ctypes.c_long(number), ctypes.c_long(-100), ctypes.c_char_p(old),
                ctypes.c_long(-100), ctypes.c_char_p(new), ctypes.c_uint(1),
            )
        else:
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            result = rename(-100, old, -100, new, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin":
        try:
            rename = libc.renamex_np
        except AttributeError:
            raise RuntimeError("libc does not expose renamex_np") from None
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(old, new, 4)  # RENAME_EXCL
    else:
        raise RuntimeError("exclusive rename is unsupported on this platform")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), os.fsdecode(new))


def verify(path):
    if identity(path) != staged_identity:
        raise RuntimeError("the published directory changed during installation")
    if not owned(path):
        raise RuntimeError("the ownership marker could not be verified")
    for name in files:
        installed = os.path.join(path, name)
        if os.path.islink(installed) or not filecmp.cmp(
            os.path.join(original, name), installed, shallow=False
        ):
            raise RuntimeError(f"could not verify published {name}")


def interrupt(signum, _frame):
    raise InterruptedError(f"interrupted by signal {signum}")


for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupt)

try:
    staged_identity = identity(source)
    marker_path = os.path.join(source, ".tokenless-owner")
    descriptor = os.open(
        marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644
    )
    with os.fdopen(descriptor, "wb") as handle:
        handle.write((marker + "\n").encode())
    verify(source)

    if expected:
        if identity(target) != expected:
            raise RuntimeError("the existing plugin changed during installation")
        if force != "1" and not owned(target):
            raise RuntimeError("the existing plugin's ownership could not be verified")
        # A hidden container without a direct plugin.json is ignored by both
        # QwenPaw discovery and its plugin list command. Never delete its backup.
        backup_root = tempfile.mkdtemp(
            prefix=".anolisa-tokenless-backup.", dir=os.path.dirname(target)
        )
        backup = os.path.join(backup_root, "tokenless")
        print(f"Preserving the existing plugin at {backup}", flush=True)
        rename_exclusive(target, backup)
        backed_up = True
        if identity(backup) != expected:
            raise RuntimeError("the existing plugin changed while being backed up")
        if force != "1" and not owned(backup):
            raise RuntimeError("the backed-up plugin's ownership could not be verified")

    rename_exclusive(source, target)
    verify(target)
except (Exception, KeyboardInterrupt) as error:
    if isinstance(error, OSError) and error.errno in (errno.EEXIST, errno.ENOTEMPTY):
        print("The plugin destination appeared during installation; it was left unchanged.", file=sys.stderr)
    else:
        print(f"Cannot publish safely: {error}", file=sys.stderr)

    # If interrupted immediately after rename, infer completion only when the
    # backup has the expected identity and the destination is still vacant.
    if backup and os.path.lexists(backup) and not backed_up:
        try:
            backed_up = not os.path.lexists(target) and identity(backup) == expected
        except (OSError, RuntimeError):
            pass
    if backup and backed_up and os.path.lexists(backup):
        # A failed verification can leave our own new directory at the target.
        # Preserve it too before restoring; never move a competing directory.
        try:
            if os.path.lexists(target) and identity(target) == staged_identity:
                quarantine = os.path.join(backup_root, "unverified-new-plugin")
                rename_exclusive(target, quarantine)
                print(f"Unverified new plugin preserved at {quarantine}", file=sys.stderr)
        except (OSError, RuntimeError) as restore_error:
            print(f"Could not preserve the new plugin: {restore_error}", file=sys.stderr)
        try:
            rename_exclusive(backup, target)
            print(f"Previous plugin restored to {target}", file=sys.stderr)
        except (OSError, RuntimeError) as restore_error:
            print(f"Previous plugin remains at {backup}; restore it manually: {restore_error}", file=sys.stderr)
    if backup_root:
        try:
            os.rmdir(backup_root)  # only removes an empty container we created
        except OSError:
            pass
    sys.exit(1)
PY
    then
        echo "[${COMPONENT}] Plugin was not published to $PLUGIN_DST." >&2
        exit 1
    fi
    # Do not trust a successful helper exit alone. A broken interpreter or a
    # concurrent change must not turn a missing or different bundle into a
    # success report. Leave anything now at the destination untouched.
    if [ ! -d "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
        echo "[${COMPONENT}] Could not verify the published plugin at $PLUGIN_DST." >&2
        exit 1
    fi
    for file in plugin.json plugin.py requirements.txt; do
        if [ -L "$PLUGIN_DST/$file" ] || ! cmp -s "$PLUGIN_SRC/$file" "$PLUGIN_DST/$file"; then
            echo "[${COMPONENT}] Could not verify $PLUGIN_DST/$file after publication; it was left unchanged." >&2
            exit 1
        fi
    done
    echo "[${COMPONENT}] ${AGENT} plugin installed to $PLUGIN_DST (from $PLUGIN_SRC)."
fi
echo "[${COMPONENT}] Start or restart QwenPaw to load the plugin."
