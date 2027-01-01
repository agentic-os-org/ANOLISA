#!/usr/bin/env bash
# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# ---------------------------------------------------------------------------
# terminal-runner setup — clone harbor + dataset, install harbor in venv.
#
# Environment variables (all optional):
#   HARBOR_URL     Harbor upstream Git URL
#                  (default: https://github.com/harbor-framework/harbor.git)
#   HARBOR_REF     Harbor branch/tag (default: v0.15.0)
#   DATASET_URL    Dataset Git URL
#                  (default: https://huggingface.co/datasets/harborframework/terminal-bench-2.0)
#   DATASET_REF    Dataset branch/tag (default: main)
#   CONDA_ENV_NAME Conda env created when Python < 3.12
#                  (default: terminal-runner-py312)
# ---------------------------------------------------------------------------
set -euo pipefail

usage() {
    cat <<'USAGE'
Usage: ./scripts/setup.sh [-h|--help]

Clone harbor + the terminal-bench dataset next to this script, create .venv,
and install harbor in editable mode.

Environment variables (all optional):
  HARBOR_URL     Harbor upstream Git URL
  HARBOR_REF     Harbor branch/tag (default: v0.15.0)
  DATASET_URL    Dataset Git URL
  DATASET_REF    Dataset branch/tag (default: main)
  CONDA_ENV_NAME Conda env created when Python < 3.12 (default: terminal-runner-py312)
USAGE
}

parse_args() {
    local help=0
    while [ $# -gt 0 ]; do
        case "$1" in
            -h|--help)
                help=1
                ;;
            --)
                shift
                if [ $# -ne 0 ]; then
                    printf 'ERROR: unexpected argument: %s\n' "$1" >&2
                    usage >&2
                    exit 2
                fi
                break
                ;;
            *)
                printf 'ERROR: unexpected argument: %s\n' "$1" >&2
                usage >&2
                exit 2
                ;;
        esac
        shift
    done
    if [ "$help" -eq 1 ]; then
        usage
        exit 0
    fi
}

validate_ref() {
    local name="$1" value="$2"
    if [ -z "$value" ]; then
        printf 'ERROR: %s must not be empty.\n' "$name" >&2
        exit 2
    fi
    if [[ "$value" == -* ]]; then
        printf "ERROR: %s: could not select ref '%s' (must not start with a dash).\n" "$name" "$value" >&2
        exit 2
    fi
    if [[ "$value" =~ [[:space:][:cntrl:]] ]]; then
        printf 'ERROR: %s must not contain whitespace or control characters.\n' "$name" >&2
        exit 2
    fi
}

# URLs and conda env names are passed to git clone and conda as separate
# arguments, so a value that starts with a dash is parsed as an option:
# HARBOR_URL="--upload-pack=..." makes git clone treat $ROOT_DIR/harbor as
# the source repository instead of rejecting the URL.
validate_argument() {
    local name="$1" value="$2"
    if [ -z "$value" ]; then
        printf 'ERROR: %s must not be empty.\n' "$name" >&2
        exit 2
    fi
    if [[ "$value" == -* ]]; then
        printf "ERROR: %s must not start with a dash: '%s'.\n" "$name" "$value" >&2
        exit 2
    fi
    if [[ "$value" =~ [[:space:][:cntrl:]] ]]; then
        printf 'ERROR: %s must not contain whitespace or control characters.\n' "$name" >&2
        exit 2
    fi
}

parse_args "$@"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
VENV_DIR="$ROOT_DIR/.venv"

HARBOR_URL="${HARBOR_URL-https://github.com/harbor-framework/harbor.git}"
HARBOR_REF="${HARBOR_REF-v0.15.0}"
DATASET_URL="${DATASET_URL-https://huggingface.co/datasets/harborframework/terminal-bench-2.0}"
DATASET_REF="${DATASET_REF-main}"

validate_ref HARBOR_REF "$HARBOR_REF"
validate_ref DATASET_REF "$DATASET_REF"
validate_argument HARBOR_URL "$HARBOR_URL"
validate_argument DATASET_URL "$DATASET_URL"

echo "==> terminal-runner setup"
echo "    Harbor:   $HARBOR_URL  ($HARBOR_REF)"
echo "    Dataset:  $DATASET_URL  ($DATASET_REF)"

# --- Virtual environment ---
# harbor requires Python >= 3.12.  If the system python3 is too old,
# try to use conda (Miniconda / Anaconda / Miniforge / Mambaforge) to provision a 3.12 env.
_min_python_version() {
    local ver="$1" req="$2"  # e.g. "3.11.6" "3.12"
    local major minor
    major="${ver%%.*}"; ver="${ver#*.}"
    minor="${ver%%.*}"
    local r_major r_minor
    r_major="${req%%.*}"; req="${req#*.}"
    r_minor="${req%%.*}"
    [ "$major" -gt "$r_major" ] && return 0
    [ "$major" -eq "$r_major" ] && [ "$minor" -ge "$r_minor" ] && return 0
    return 1
}

CONDA_ENV_NAME="${CONDA_ENV_NAME-terminal-runner-py312}"
validate_argument CONDA_ENV_NAME "$CONDA_ENV_NAME"

if [ ! -d "$VENV_DIR" ]; then
    # Detect available python3
    PY_VERSION="$(python3 -c 'import platform; print(platform.python_version())' 2>/dev/null || echo 0)"
    echo "==> Detected Python $PY_VERSION"

    if _min_python_version "$PY_VERSION" 3.12; then
        echo "==> Python >= 3.12, using system python3"
        python3 -m venv "$VENV_DIR"
    else
        echo "==> Python < 3.12 detected, attempting conda fallback ..."

        _conda_is_initialized() {
            [ "$(type -t conda 2>/dev/null || true)" = "function" ]
        }

        _conda_source_sh() {
            local conda_sh="$1"
            local had_nounset=0 rc=0
            [ -f "$conda_sh" ] || return 1
            case "$-" in *u*) had_nounset=1; set +u ;; esac
            # shellcheck disable=SC1090
            source "$conda_sh" 2>/dev/null || rc=$?
            if [ "$had_nounset" -eq 1 ]; then
                set -u
            fi
            if [ "$rc" -ne 0 ]; then
                unset -f conda 2>/dev/null || true
                return "$rc"
            fi
            _conda_is_initialized
        }

        _conda_init_from_bin() {
            local conda_bin="$1"
            local conda_base="" hook=""
            [ -n "$conda_bin" ] && [ -f "$conda_bin" ] && [ -x "$conda_bin" ] || return 1

            if conda_base="$("$conda_bin" info --base 2>/dev/null)"; then
                conda_base="${conda_base%$'\r'}"
                if [ -n "$conda_base" ] && _conda_source_sh "$conda_base/etc/profile.d/conda.sh"; then
                    return 0
                fi
            fi

            if hook="$("$conda_bin" shell.bash hook 2>/dev/null)" && [ -n "$hook" ]; then
                local had_nounset=0 rc=0
                case "$-" in *u*) had_nounset=1; set +u ;; esac
                eval "$hook" 2>/dev/null || rc=$?
                if [ "$had_nounset" -eq 1 ]; then
                    set -u
                fi
                if [ "$rc" -eq 0 ] && _conda_is_initialized; then
                    return 0
                fi
                unset -f conda 2>/dev/null || true
            fi

            return 1
        }

        # Load the conda bash shell hook so `conda activate` works in non-interactive shells.
        _conda_init() {
            local conda_bin="" prefix=""
            local -a prefixes=()

            if _conda_is_initialized; then
                return 0
            fi

            if conda_bin="$(type -P conda 2>/dev/null)" && _conda_init_from_bin "$conda_bin"; then
                return 0
            fi

            if [ -n "${CONDA_EXE:-}" ] && [ "$CONDA_EXE" != "$conda_bin" ] && _conda_init_from_bin "$CONDA_EXE"; then
                return 0
            fi

            if [ -n "${HOME:-}" ]; then
                prefixes+=(
                    "$HOME/miniconda3"
                    "$HOME/anaconda3"
                    "$HOME/miniforge3"
                    "$HOME/mambaforge"
                )
            fi
            prefixes+=(
                "/opt/conda"
                "/opt/miniconda3"
                "/opt/anaconda3"
                "/opt/miniforge3"
                "/opt/mambaforge"
            )

            for prefix in "${prefixes[@]}"; do
                if _conda_source_sh "$prefix/etc/profile.d/conda.sh"; then
                    return 0
                fi
                if _conda_init_from_bin "$prefix/bin/conda" || _conda_init_from_bin "$prefix/condabin/conda"; then
                    return 0
                fi
            done

            return 1
        }

        if ! _conda_init; then
            echo "ERROR: Python >= 3.12 is required (found $PY_VERSION)" >&2
            echo "       conda not found or shell hook unavailable.  Install Miniconda:" >&2
            echo "         curl -sLO https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh" >&2
            echo "         bash Miniconda3-latest-Linux-x86_64.sh -b -p ~/miniconda3" >&2
            exit 1
        fi

        # Accept TOS non-interactively (newer conda versions)
        conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main 2>/dev/null || true
        conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r  2>/dev/null || true

        CONDA_ENVS="$(conda env list)"
        if ! CONDA_ENV_NAME="$CONDA_ENV_NAME" awk '!/^#/ && ($1 "") == ENVIRON["CONDA_ENV_NAME"] { found = 1 } END { exit !found }' <<< "$CONDA_ENVS"; then
            echo "==> Creating conda env '$CONDA_ENV_NAME' with Python 3.12 ..."
            conda create -y -n "$CONDA_ENV_NAME" python=3.12
        fi

        echo "==> Activating conda env '$CONDA_ENV_NAME' ..."
        _setup_had_nounset=0
        _setup_activate_rc=0
        case "$-" in *u*) _setup_had_nounset=1; set +u ;; esac
        conda activate "$CONDA_ENV_NAME" || _setup_activate_rc=$?
        if [ "${_setup_had_nounset:-0}" -eq 1 ]; then
            set -u
        fi
        if [ "$_setup_activate_rc" -ne 0 ]; then
            exit "$_setup_activate_rc"
        fi
        python3 -m venv "$VENV_DIR"
    fi
fi

_fail_invalid_venv() {
    echo "ERROR: $VENV_DIR needs a working Python with pip. Repair or recreate the virtual environment and retry." >&2
    exit 1
}

if [[ ! -f "$VENV_DIR/pyvenv.cfg" || ! -f "$VENV_DIR/bin/activate" ]]; then
    _fail_invalid_venv
fi

echo "==> Activating virtual environment ..."
_setup_had_nounset=0
_setup_activate_rc=0
case "$-" in *u*) _setup_had_nounset=1; set +u ;; esac
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate" || _setup_activate_rc=$?
if [ "${_setup_had_nounset:-0}" -eq 1 ]; then
    set -u
fi
if [ "$_setup_activate_rc" -ne 0 ]; then
    exit "$_setup_activate_rc"
fi

# Activation prepends bin to PATH. If pip is missing, a bare pip can
# still install Harbor into the caller's environment.
VENV_PYTHON="$VENV_DIR/bin/python"
if ! "$VENV_PYTHON" -m pip --version >/dev/null 2>&1; then
    _fail_invalid_venv
fi

# A reused venv can predate the host Python or come from an older conda env.
VENV_VERSION="$("$VENV_PYTHON" -c 'import platform; print(platform.python_version())')" || _fail_invalid_venv
if ! _min_python_version "$VENV_VERSION" 3.12; then
    echo "ERROR: $VENV_DIR uses Python $VENV_VERSION. Recreate it with Python >= 3.12 and retry." >&2
    exit 1
fi

# Keep the ref out of Git's option and path modes. A missing ref that names
# a tracked file would otherwise restore that file and discard local edits.
checkout_ref() {
    local repo="$1" ref="$2"
    [[ "$ref" != -* ]] && git -C "$repo" checkout "$ref" --
}

# Git walks up to the parent checkout when a dependency directory is
# present but has no repository. Check ownership before fetching too.
require_repo_root() {
    local repo="$1" top
    if ! top="$(git -C "$repo" rev-parse --show-toplevel)" || [[ ! "$repo" -ef "$top" ]]; then
        echo "ERROR: $repo is not a Git worktree root; installation stopped." >&2
        exit 1
    fi
}

# --- Harbor ---
if [ -d "$ROOT_DIR/harbor" ]; then
    require_repo_root "$ROOT_DIR/harbor"
    echo "==> harbor/ exists, checking out $HARBOR_REF ..."
    git -C "$ROOT_DIR/harbor" fetch --tags origin 2>/dev/null || true
else
    echo "==> Cloning harbor from $HARBOR_URL ..."
    git clone -- "$HARBOR_URL" "$ROOT_DIR/harbor"
fi
# Check after cloning too: a dangling dataset link can now resolve to Harbor.
# Separate worktrees of the same repository can select refs independently.
if [[ "$ROOT_DIR/harbor" -ef "$ROOT_DIR/dataset" ]]; then
    echo "ERROR: harbor/ and dataset/ refer to the same Git worktree; installation stopped." >&2
    exit 1
fi
if ! checkout_ref "$ROOT_DIR/harbor" "$HARBOR_REF"; then
    echo "ERROR: could not select Harbor ref '$HARBOR_REF'; installation stopped." >&2
    exit 1
fi

# --- Dataset ---
if [ -d "$ROOT_DIR/dataset" ]; then
    require_repo_root "$ROOT_DIR/dataset"
    echo "==> dataset/ exists, checking out $DATASET_REF ..."
    git -C "$ROOT_DIR/dataset" fetch --tags origin 2>/dev/null || true
else
    if ! command -v git-lfs &>/dev/null; then
        echo "ERROR: git-lfs is required to clone the dataset." >&2
        echo "       Install it first:  https://git-lfs.com" >&2
        exit 1
    fi
    echo "==> Cloning dataset from HuggingFace (requires git-lfs) ..."
    git clone -- "$DATASET_URL" "$ROOT_DIR/dataset"
fi
if ! checkout_ref "$ROOT_DIR/dataset" "$DATASET_REF"; then
    echo "ERROR: could not select Dataset ref '$DATASET_REF'; installation stopped." >&2
    exit 1
fi

echo "==> Installing harbor (pip install -e) ..."
"$VENV_PYTHON" -m pip install -e "$ROOT_DIR/harbor"

echo ""
echo "==> Setup complete."
echo "    Activate venv:  source .venv/bin/activate"
echo ""
echo "  External mode (this repo's adapter, OpenClaw on host):"
echo "    source .venv/bin/activate && export PYTHONPATH=$(pwd)"
echo "    harbor run --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent \\"
echo "               -p dataset/<task> -m openai/<model> ..."
echo ""
echo "  Installed mode (harbor's built-in openclaw, auto-installed in container):"
echo "    harbor run --agent openclaw \\"
echo "               -p dataset/<task> -m openai/<model> --agent-kwarg thinking=off ..."
