//! A raw update must not trip over, or leave behind, directories that only
//! the previous version used.

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Output;

use anolisa_platform::fs_layout::FsLayout;

mod common;

const COMPONENT: &str = "layout-demo";

struct Fixture {
    tmp: tempfile::TempDir,
    layout: FsLayout,
}

impl Fixture {
    fn new() -> Self {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = tmp.path();
        let layout = FsLayout::user_with_overrides(
            root.join("home"),
            Some(root.join("data")),
            Some(root.join("config")),
            Some(root.join("state")),
            Some(root.join("cache")),
            Some(root.join("runtime")),
        );
        Self { tmp, layout }
    }

    /// Publish one version with a data file at each `datadir/target`.
    fn publish(&self, version: &str, targets: &[&str]) {
        use sha2::{Digest, Sha256};
        let files: String = targets
            .iter()
            .map(|target| {
                format!(
                    "[[component.layout.files]]\nsource = \"data\"\ntarget = \"{{datadir}}/{target}\"\nmode = \"0644\"\n"
                )
            })
            .collect();
        let manifest = format!(
            r#"[component]
name = "{COMPONENT}"
version = "{version}"

[component.layout]
modes = ["user"]

{files}"#
        );
        let artifact = tar_gz(&[
            (".anolisa/component.toml", manifest.as_bytes()),
            ("data", version.as_bytes()),
        ]);
        let repo = self.tmp.path().join("repo/v1");
        fs::create_dir_all(&repo).expect("repo dir");
        let archive = format!("{COMPONENT}-{version}.tar.gz");
        fs::write(repo.join(&archive), &artifact).expect("artifact");
        let env = anolisa_env::EnvService::detect();
        let index = format!(
            r#"schema_version = 1
channel = "stable"
publisher = "test"

[[entries]]
component = "{COMPONENT}"
version = "{version}"
channel = "stable"
artifact_type = "tar_gz"
backend = "raw"
url = "{archive}"
os = "{os}"
arch = "{arch}"
install_modes = ["user"]
sha256 = "{sha:x}"
"#,
            os = env.os,
            arch = env.arch,
            sha = Sha256::digest(&artifact),
        );
        fs::write(repo.join("index.toml"), index).expect("index");
        fs::write(
            repo.join("components-v2.toml"),
            format!(
                "schema_version = 2\n[[components]]\nname = \"{COMPONENT}\"\ntargets = [{{ os = \"{}\", arch = \"{}\" }}]\n",
                env.os, env.arch
            ),
        )
        .expect("component index");
        fs::create_dir_all(&self.layout.etc_dir).expect("etc dir");
        fs::write(
            self.layout.etc_dir.join("repo.toml"),
            format!(
                "schema_version = 1\ndefault_backend = \"raw\"\n[backends.raw]\nbase_url = \"file://{}\"\n",
                repo.display()
            ),
        )
        .expect("repo.toml");
    }

    fn run(&self, command: &str) {
        let output = self.output(command);
        assert!(output.status.success(), "{command}: {output:?}");
    }

    fn output(&self, command: &str) -> Output {
        let path = |name: &str| self.tmp.path().join(name);
        let prefix = path("system");
        common::run_with_path_env(
            &[
                "--install-mode",
                "user",
                "--prefix",
                prefix.to_str().expect("prefix"),
                command,
                COMPONENT,
            ],
            &[
                ("HOME", path("home").as_path()),
                ("XDG_DATA_HOME", path("data").as_path()),
                ("XDG_CONFIG_HOME", path("config").as_path()),
                ("XDG_STATE_HOME", path("state").as_path()),
                ("XDG_CACHE_HOME", path("cache").as_path()),
                ("XDG_RUNTIME_DIR", path("runtime").as_path()),
            ],
        )
    }

    fn data(&self, target: &str) -> PathBuf {
        self.layout.datadir.join(target)
    }

    fn mode(&self, dir: &str) -> u32 {
        let meta = fs::metadata(self.data(dir)).expect("directory");
        meta.permissions().mode() & 0o7777
    }

    fn set_mode(&self, dir: &str, mode: u32) {
        fs::set_permissions(self.data(dir), fs::Permissions::from_mode(mode)).expect("set mode");
    }
}

fn tar_gz(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    let mut tar = tar::Builder::new(encoder);
    for (path, data) in entries {
        let mut header = tar::Header::new_gnu();
        header.set_size(data.len() as u64);
        header.set_mode(0o644);
        header.set_cksum();
        tar.append_data(&mut header, Path::new(path), *data)
            .expect("tar entry");
    }
    tar.into_inner().expect("tar").finish().expect("gzip")
}

#[test]
fn update_replaces_a_directory_with_a_file() {
    let fixture = Fixture::new();
    fixture.publish("1.0.0", &["demo/res/data"]);
    fixture.run("install");
    assert!(fixture.data("demo/res/data").is_file());

    fixture.publish("2.0.0", &["demo/res"]);
    // `demo` is empty for a moment but still needed, so it must not be
    // recreated with default permissions.
    fixture.set_mode("demo", 0o750);
    fixture.run("update");
    assert_eq!(fs::read(fixture.data("demo/res")).expect("file"), b"2.0.0");
    assert_eq!(fixture.mode("demo"), 0o750);
}

#[test]
fn failed_update_restores_the_previous_directories() {
    let fixture = Fixture::new();
    fixture.publish("1.0.0", &["demo/res/deep/data"]);
    fixture.run("install");
    let dirs = [
        ("demo", 0o750),
        ("demo/res", 0o700),
        ("demo/res/deep", 0o711),
    ];
    for (dir, mode) in dirs {
        fixture.set_mode(dir, mode);
    }

    // The last file cannot be placed: its directory is not writable.
    fixture.publish("2.0.0", &["demo/res", "fresh/sub/data", "locked/data"]);
    fs::create_dir(fixture.data("locked")).expect("locked dir");
    fixture.set_mode("locked", 0o555);
    let output = fixture.output("update");
    assert!(!output.status.success(), "{output:?}");

    let restored = fs::read(fixture.data("demo/res/deep/data")).expect("restored file");
    assert_eq!(restored, b"1.0.0");
    for (dir, mode) in dirs {
        assert_eq!(fixture.mode(dir), mode, "{dir}: {output:?}");
    }
    assert!(!fixture.data("fresh").exists(), "{output:?}");
    assert_eq!(fixture.mode("locked"), 0o555);
}

#[test]
fn update_removes_only_directories_the_new_version_left_empty() {
    let fixture = Fixture::new();
    fixture.publish("1.0.0", &["demo/old/data"]);
    fixture.run("install");

    fixture.publish("2.0.0", &["demo/new/data"]);
    fixture.run("update");
    assert!(!fixture.data("demo/old").exists());
    assert!(fixture.data("demo/new/data").is_file());

    fs::write(fixture.data("demo/new/user.txt"), b"mine").expect("user file");
    fixture.publish("3.0.0", &["demo/data"]);
    fixture.run("update");
    assert!(fixture.data("demo/new/user.txt").is_file());
}
