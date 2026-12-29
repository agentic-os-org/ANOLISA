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
| `CONDA_ENV_NAME` | `terminal-runner-py312` | Conda environment created when Python < 3.12 |

`HARBOR_REF` and `DATASET_REF` must be non-empty, must not start with `-`,
and must not contain whitespace or control characters. Violations exit with
status 2 before any clone, checkout, or venv work. The script header and this
file both record the pinned Harbor default `v0.15.0`.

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
