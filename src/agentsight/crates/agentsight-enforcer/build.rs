// 可选 cgroup 组件只针对本机内核构建；不改变默认或 attested Host 产物。
use std::{env, fs, path::PathBuf, process::Command};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-env-changed=CLANG");
    println!("cargo:rerun-if-changed=bpf/cgroup_file_guard.bpf.c");
    println!("cargo:rerun-if-changed=bpf/cgroup_identity.bpf.c");
    println!("cargo:rerun-if-changed=bpf/cgroup_observed.bpf.c");
    println!("cargo:rerun-if-changed=bpf/file_identity.bpf.c");
    println!("cargo:rerun-if-changed=bpf/session_guard.h");
    println!("cargo:rerun-if-changed=bpf/cgroup_session_guard.bpf.c");
    println!("cargo:rerun-if-changed=bpf/session_identity.bpf.c");
    if env::var_os("CARGO_FEATURE_CGROUP_FILE_GUARD").is_none() {
        return Ok(());
    }
    if env::var("HOST")? != env::var("TARGET")? || env::var("CARGO_CFG_TARGET_OS")? != "linux" {
        return Err("cgroup-file-guard preview requires a native Linux build".into());
    }
    let out = PathBuf::from(env::var("OUT_DIR")?);
    let header = Command::new("bpftool")
        .args([
            "btf",
            "dump",
            "file",
            "/sys/kernel/btf/vmlinux",
            "format",
            "c",
        ])
        .output()?;
    if !header.status.success() {
        return Err(format!(
            "read kernel BTF: {}",
            String::from_utf8_lossy(&header.stderr)
        )
        .into());
    }
    let text = String::from_utf8(header.stdout)?;
    let rename = text
        .lines()
        .find(|line| line.contains("(*path_rename)"))
        .ok_or("missing path_rename BTF signature")?;
    let rename_has_flags = match rename.matches(',').count() {
        3 => false,
        4 => true,
        _ => return Err("unsupported path_rename BTF signature".into()),
    };
    fs::write(out.join("vmlinux.h"), text)?;
    println!("cargo:rerun-if-changed=/sys/kernel/btf/vmlinux");
    let arch = match env::var("CARGO_CFG_TARGET_ARCH")?.as_str() {
        "x86_64" => "x86",
        "aarch64" => "arm64",
        _ => return Err("unsupported cgroup-file-guard architecture".into()),
    };
    let strip_debug = env::var("DEBUG").as_deref() == Ok("false");
    let strip = env::var_os("LLVM_STRIP").unwrap_or_else(|| "llvm-strip".into());
    println!("cargo:rerun-if-env-changed=LLVM_STRIP");
    let clang = env::var_os("CLANG").unwrap_or_else(|| "clang".into());
    let mut sources = vec![
        "cgroup_file_guard",
        "cgroup_identity",
        "file_identity",
        "cgroup_observed",
    ];
    if env::var_os("CARGO_FEATURE_CGROUP_SESSION_GUARD").is_some() {
        sources.extend(["cgroup_session_guard", "session_identity"]);
    }
    for source in sources {
        let mut compiler = Command::new(&clang);
        if matches!(source, "cgroup_file_guard" | "cgroup_session_guard") && rename_has_flags {
            compiler.arg("-DRENAME_HAS_FLAGS");
        }
        let status = compiler
            .args(["-O2", "-g", "-Wall", "-Werror", "-target", "bpf"])
            .arg(format!("-D__TARGET_ARCH_{arch}"))
            .arg(format!("-I{}", out.display()))
            .args(["-c", &format!("bpf/{source}.bpf.c"), "-o"])
            .arg(out.join(format!("{source}.bpf.o")))
            .status()?;
        if !status.success() {
            return Err(format!("{source} BPF compile failed: {status}").into());
        }
        // Embedded DWARF is paged in by libbpf. Keep BTF and CO-RE relocations.
        if strip_debug {
            match Command::new(&strip)
                .arg("--strip-debug")
                .arg(out.join(format!("{source}.bpf.o")))
                .status()
            {
                Ok(status) if !status.success() => {
                    return Err(format!("strip {source} BPF debug info: {status}").into());
                }
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                    println!("cargo:warning=llvm-strip unavailable, retaining {source} DWARF");
                }
                Err(error) => return Err(error.into()),
                Ok(_) => {}
            }
        }
    }
    Ok(())
}
