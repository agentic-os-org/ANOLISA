"""Exercise dependency-ref setup against real local repositories without installs."""

from __future__ import annotations

import os
import subprocess
import venv
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parents[1] / "scripts" / "setup.sh"


def git(repository: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *args],
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def repositories(tmp_path: Path) -> tuple[Path, Path]:
    origins = []
    for name in ("harbor-origin", "dataset-origin"):
        repository = tmp_path / name
        repository.mkdir()
        git(repository, "init")
        git(repository, "symbolic-ref", "HEAD", "refs/heads/main")
        git(repository, "config", "user.name", "Setup Fixture")
        git(repository, "config", "user.email", "setup@fixture.invalid")
        (repository / "version.txt").write_text("selected\n", encoding="utf-8")
        git(repository, "add", "version.txt")
        git(repository, "commit", "-m", "fixture initial")
        git(repository, "tag", "selected")
        (repository / "version.txt").write_text("latest\n", encoding="utf-8")
        git(repository, "commit", "-am", "fixture latest")
        origins.append(repository)
    return origins[0], origins[1]


@pytest.fixture
def setup_environment(
    tmp_path: Path, repositories: tuple[Path, Path]
) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "runner"
    (root / "scripts").mkdir(parents=True)
    # A Windows checkout can use CRLF; Linux shell fixtures need the Git LF text.
    (root / "scripts" / "setup.sh").write_text(
        SETUP.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "pyvenv.cfg").touch()
    (root / ".venv" / "bin" / "activate").write_text("", encoding="utf-8")
    python = root / ".venv" / "bin" / "python"
    python.write_text(
        '#!/bin/sh\n'
        '[ "$*" = "-m pip --version" ] && exit 0\n'
        'if [ "$1" = "-c" ]; then echo "${FIXTURE_PYTHON_VERSION:-3.12.0}"; exit 0; fi\n'
        'printf "%s\\n" "$@" >> "$SETUP_INSTALL_LOG"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    fake_bin = tmp_path / "fixture-bin"
    fake_bin.mkdir()
    for name, body in (
        ("pip", '#!/bin/sh\necho outer-pip >> "$SETUP_INSTALL_LOG"\n'),
        ("git-lfs", "#!/bin/sh\nexit 0\n"),
    ):
        executable = fake_bin / name
        executable.write_text(body, encoding="utf-8")
        executable.chmod(0o755)
    environment = dict(os.environ)
    environment.pop("CONDA_ENV_NAME", None)
    environment.update(
        {
            "PATH": str(fake_bin) + os.pathsep + environment["PATH"],
            "HARBOR_URL": str(repositories[0]),
            "DATASET_URL": str(repositories[1]),
            "HARBOR_REF": "selected",
            "DATASET_REF": "selected",
            "SETUP_INSTALL_LOG": str(root / "install.log"),
            "GIT_TERMINAL_PROMPT": "0",
            "FIXTURE_PYTHON_VERSION": "3.12.0",
        }
    )
    return root, environment


def run_setup(
    root: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(root / "scripts" / "setup.sh")],
        env=environment,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def clone_existing(root: Path, repositories: tuple[Path, Path]) -> None:
    for name, origin in zip(("harbor", "dataset"), repositories, strict=True):
        subprocess.run(
            ["git", "clone", "--quiet", str(origin), str(root / name)], check=True
        )


@pytest.mark.parametrize("link", ["harbor", "dataset"])
def test_shared_worktree_fails_before_checkout(setup_environment, repositories, link):
    root, environment = setup_environment
    clone = root / ("dataset" if link == "harbor" else "harbor")
    git(root, "clone", str(repositories[0]), str(clone))
    (root / link).symlink_to(clone, target_is_directory=True)
    environment["DATASET_REF"] = "main"
    before = git(clone, "rev-parse", "HEAD")

    result = run_setup(root, environment)

    assert result.returncode != 0
    assert "same Git worktree" in result.stderr
    assert git(clone, "rev-parse", "HEAD") == before
    assert not (root / "install.log").exists()


def test_distinct_worktrees_of_one_repository_are_allowed(
    setup_environment, repositories
):
    root, environment = setup_environment
    harbor = root / "harbor"
    git(root, "clone", str(repositories[0]), str(harbor))
    git(harbor, "worktree", "add", "--detach", str(root / "dataset"), "HEAD")

    result = run_setup(root, environment)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "install.log").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_setup_selects_both_requested_refs(setup_environment, repositories, existing):
    root, environment = setup_environment
    if existing:
        clone_existing(root, repositories)
    result = run_setup(root, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    for name, origin in zip(("harbor", "dataset"), repositories, strict=True):
        assert git(root / name, "rev-parse", "HEAD") == git(
            origin, "rev-parse", "selected"
        )
    assert (root / "install.log").read_text(encoding="utf-8").splitlines() == [
        "-m", "pip", "install", "-e", str(root / "harbor")
    ]


@pytest.mark.parametrize(
    "variable",
    ["HARBOR_REF", "DATASET_REF", "HARBOR_URL", "DATASET_URL", "CONDA_ENV_NAME"],
)
def test_empty_override_fails_before_clone_or_install(setup_environment, variable):
    root, environment = setup_environment
    # Keep the test offline even if an empty URL falls back to a public remote.
    environment["GIT_ALLOW_PROTOCOL"] = "file"
    environment[variable] = ""
    result = run_setup(root, environment)
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"{variable} must not be empty" in result.stderr
    assert not (root / "harbor").exists()
    assert not (root / "dataset").exists()
    assert not (root / "install.log").exists()


def test_unset_refs_select_defaults(setup_environment, repositories):
    root, environment = setup_environment
    git(repositories[0], "tag", "v0.15.0", "selected")
    del environment["HARBOR_REF"]
    del environment["DATASET_REF"]
    result = run_setup(root, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    for name, ref in (("harbor", "v0.15.0"), ("dataset", "main")):
        assert git(root / name, "rev-parse", "HEAD") == git(
            root / name, "rev-parse", ref
        )


@pytest.mark.parametrize("existing", [False, True])
def test_old_venv_leaves_both_checkouts_alone(setup_environment, repositories, existing):
    root, environment = setup_environment
    environment["FIXTURE_PYTHON_VERSION"] = "3.11.9"
    if existing:
        clone_existing(root, repositories)

    result = run_setup(root, environment)

    assert result.returncode != 0
    assert "3.11.9" in result.stderr and "Python >= 3.12" in result.stderr
    assert not (root / "install.log").exists()
    for name in ("harbor", "dataset"):
        if existing:
            assert git(root / name, "symbolic-ref", "--short", "HEAD") == "main"
        else:
            assert not (root / name).exists()


def test_pipless_venv_never_falls_back_to_path(setup_environment):
    root, environment = setup_environment
    (root / ".venv").rename(root / "fixture-venv")
    venv.EnvBuilder(with_pip=False).create(root / ".venv")
    environment.pop("PYTHONPATH", None)
    result = run_setup(root, environment)
    assert not (root / "install.log").exists()
    assert result.returncode != 0
    assert ".venv" in result.stderr and "pip" in result.stderr
    assert "Setup complete" not in result.stdout
    assert not (root / "harbor").exists()
    assert not (root / "dataset").exists()


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("variable", ["HARBOR_REF", "DATASET_REF"])
def test_unavailable_ref_fails_before_install(
    setup_environment, repositories, existing, variable
):
    root, environment = setup_environment
    if existing:
        clone_existing(root, repositories)
    environment[variable] = "missing-fixture-ref"
    result = run_setup(root, environment)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "missing-fixture-ref" in result.stdout + result.stderr
    assert "Setup complete" not in result.stdout
    assert not (root / "install.log").exists()


def test_existing_main_dataset_remains_valid(setup_environment, repositories):
    root, environment = setup_environment
    clone_existing(root, repositories)
    environment["DATASET_REF"] = "main"
    result = run_setup(root, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(root / "dataset", "rev-parse", "HEAD") == git(
        repositories[1], "rev-parse", "main"
    )


def test_cached_refs_work_when_local_origins_are_unavailable(
    setup_environment, repositories
):
    root, environment = setup_environment
    clone_existing(root, repositories)
    for name in ("harbor", "dataset"):
        git(
            root / name,
            "remote",
            "set-url",
            "origin",
            str(root / "missing-local-origin"),
        )
    result = run_setup(root, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    for name, origin in zip(("harbor", "dataset"), repositories, strict=True):
        assert git(root / name, "rev-parse", "HEAD") == git(
            origin, "rev-parse", "selected"
        )


@pytest.mark.parametrize("name", ["harbor", "dataset"])
@pytest.mark.parametrize("ref", ["selected", "version.txt", "--force"])
def test_failed_ref_selection_preserves_edits_and_stops_install(
    setup_environment, repositories, name, ref
):
    root, environment = setup_environment
    clone_existing(root, repositories)
    environment[f"{name.upper()}_REF"] = ref
    changed = root / name / "version.txt"
    changed.write_text("user edits\n", encoding="utf-8")
    previous_head = git(root / name, "rev-parse", "HEAD")
    result = run_setup(root, environment)
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"ref '{ref}'" in result.stderr
    assert changed.read_text(encoding="utf-8") == "user edits\n"
    assert git(root / name, "rev-parse", "HEAD") == previous_head
    assert not (root / "install.log").exists()


def test_remote_branch_named_like_a_tracked_file_is_selected(
    setup_environment, repositories
):
    root, environment = setup_environment
    clone_existing(root, repositories)
    for name, origin in zip(("harbor", "dataset"), repositories, strict=True):
        git(origin, "branch", "version.txt", "selected")
        environment[f"{name.upper()}_REF"] = "version.txt"
    result = run_setup(root, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("harbor", "dataset"):
        assert git(root / name, "branch", "--show-current") == "version.txt"
        assert git(root / name, "rev-parse", "HEAD") == git(
            root / name, "rev-parse", "selected"
        )
    assert (root / "install.log").exists()


@pytest.mark.parametrize("name", ["harbor", "dataset"])
def test_dependency_directory_cannot_checkout_parent(setup_environment, repositories, name):
    root, environment = setup_environment
    git(root, "init")
    git(root, "config", "user.name", "Setup Fixture")
    git(root, "config", "user.email", "setup@fixture.invalid")
    git(root, "commit", "--allow-empty", "-m", "old")
    git(root, "tag", "selected")
    git(root, "commit", "--allow-empty", "-m", "current")
    before = git(root, "rev-parse", "HEAD")
    (root / name).mkdir()
    result = run_setup(root, environment)
    assert git(root, "rev-parse", "HEAD") == before
    assert result.returncode != 0
    assert name in result.stderr
    assert not (root / "install.log").exists()
