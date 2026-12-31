# terminal-runner setup script

`scripts/setup.sh` prepares `benchmark/terminal-runner` by creating `.venv`,
cloning harbor and the terminal-bench dataset into `benchmark/terminal-runner/`, and
installing harbor in editable mode.

## Usage

```bash
./scripts/setup.sh -h        # or --help
./scripts/setup.sh
```

`-h`/`--help` prints the supported arguments and environment variables and
exits 0 before any clone, checkout, or virtual environment work. Unknown
arguments exit with status 2 and print usage on stderr.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `HARBOR_URL` | `https://github.com/harbor-framework/harbor.git` | Harbor upstream Git URL |
| `HARBOR_REF` | `v0.15.0` | Harbor branch or tag |
| `DATASET_URL` | `https://huggingface.co/datasets/harborframework/terminal-bench-2.0` | Dataset Git URL |
| `DATASET_REF` | `main` | Dataset branch or tag |
| `CONDA_ENV_NAME` | `terminal-runner-py312` | Conda environment created when Python < 3.12. The name is matched against `conda env list` as a literal string, so numeric-looking names such as `01` and `1` (or `3.10` and `3.1`) stay distinct and existing environments are reused instead of recreated. |

Leave a variable unset to use its default. For example, `unset DATASET_REF`
selects `main`. Setting `DATASET_REF=""` is an error.

All five variables reject empty values, leading dashes, whitespace and
control characters. Invalid values cause setup to exit with status 2 before
creating a virtual environment, cloning a repository or selecting a ref.

When Python < 3.12 and `.venv` does not yet exist, `setup.sh` initializes the
conda bash hook from an existing `conda` shell function, `conda` on `PATH` or
`CONDA_EXE` (via `conda info --base` or `conda shell.bash hook`), or standard
install prefixes (`~/miniconda3`, `~/anaconda3`, `~/miniforge3`,
`~/mambaforge`, `/opt/conda`, `/opt/miniconda3`, `/opt/anaconda3`,
`/opt/miniforge3`, `/opt/mambaforge`).

Both `conda activate` and `source .venv/bin/activate` run with `nounset`
(`set -u`) temporarily relaxed and restored immediately afterward, while
non-zero activation failures still abort setup. Existing `.venv` directories
must contain both `pyvenv.cfg` and `bin/activate` (as well as a working `pip`)
before setup activates `.venv` or modifies `harbor/` and `dataset/`.
