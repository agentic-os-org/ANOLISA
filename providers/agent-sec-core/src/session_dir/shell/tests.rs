use super::{argv_escapes, escapes, INVALID};
use crate::test_session_dir::SessionDir;
use std::fs;
use std::os::unix::fs::symlink;

#[test]
fn non_shell_c_flags_keep_apostrophes_literal_and_check_paths() {
    let dir = SessionDir::new();
    let root = dir.path();
    fs::write(root.join("John's notes"), "hello").unwrap();
    fs::write(root.join("notes"), "don't stop").unwrap();

    for cmd in [
        r#"wc -c "John's notes""#,
        r#"grep -c "don't" notes"#,
        r#"wc -lc "John's notes" && grep -ic "don't" notes"#,
        r#"curl -c cookies.txt "https://example.org/don't""#,
        r#"tar -czf archive.tgz "John's notes""#,
        r#"git commit -c ORIG_HEAD -m "don't break""#,
        r#"python3 -c "print(\"don't\")""#,
        r#"env FOO=1 command -p timeout 5 wc -c "John's notes""#,
        r#"exec -c wc -c "John's notes""#,
        r#"command -v bash -c "John's notes""#,
        r#"echo bash -c "John's notes""#,
        r#"bash -c 'true' | wc -c "John's notes""#,
        r#"bash --norc "John's notes""#,
        r#"bash -- -c "John's notes""#,
        r#"bash run.sh -c "John's notes""#,
        r#"sh -c 'wc -c "$1"' sh "John's notes""#,
        r#"sh -c 'echo "$@"' sh -c "John's notes""#,
        r#"bash -c "" "John's notes""#,
        r#"wc -c $'John\'s notes'"#,
        r#"grep -c 'don't notes"#,
    ] {
        assert_eq!(escapes(cmd, root, root, 0), Ok(false), "{cmd}");
    }

    for cmd in [
        r#"wc -c /etc/passwd"#,
        r#"grep -c "don't" ../outside"#,
        r#"wc -c "John's ../../../etc/passwd""#,
        r#"curl -c ../cookies.txt https://example.org"#,
        r#"tar -czf ../out.tgz notes"#,
        r#"sh -c 'cat "$1"' sh ../outside"#,
    ] {
        assert_eq!(escapes(cmd, root, root, 0), Ok(true), "{cmd}");
    }

    symlink("/etc/passwd", root.join("linked's note")).unwrap();
    assert_eq!(escapes(r#"wc -c "linked's note""#, root, root, 0), Ok(true));
}

#[test]
fn shell_interpreters_and_wrappers_recursively_check_c_scripts() {
    let dir = SessionDir::new();
    let root = dir.path();
    fs::create_dir_all(root.join("bin")).unwrap();
    fs::write(root.join("bin/sh"), "").unwrap();
    fs::write(root.join("bin/bash"), "").unwrap();

    for cmd in [
        r#"bash -c "cat /etc/passwd""#,
        r#"/bin/sh -lc 'cat "../a b"'"#,
        r#"./bin/sh -lc 'cat "../a b"'"#,
        r#"./bin/bash --norc -o pipefail -c 'cat ../outside'"#,
        r#"env FOO=1 bash -O extglob -c "cat ../outside""#,
        r#"env -i -u FOO -- VAR=1 sh -e -c "cat ../outside""#,
        r#"env -S 'bash -c "cat ../outside"'"#,
        r#"wc -c "John's notes"; sh -lc 'cat "../a b"'"#,
        r#"env -uDATA bash -c 'cat ../outside'"#,
        r#"env --block-signal bash -c 'cat ../outside'"#,
        r#"zsh -c 'cat ../secret'"#,
        r#"zsh -onoglob -c 'cat ../secret'"#,
        r#"dash -c 'cat ../secret'"#,
        r#"ash -c 'cat ../secret'"#,
        r#"ksh -c 'cat ../secret'"#,
        r#"mksh -c 'cat ../secret'"#,
        r#"yash --command='cat ../secret'"#,
        r#"csh -fc 'cat ../secret'"#,
        r#"tcsh -c 'cat ../secret'"#,
        r#"fish -c 'echo ok' --command='cat ../secret'"#,
        r#"fish -c'cat ../secret'"#,
        r#"fish -c 'cat ../secret'"#,
        r#"fish --command 'cat ../secret'"#,
        r#"command -p nohup nice -n 5 stdbuf -oL timeout -k 1 10 bash -ce 'cat ../outside'"#,
        r#"bash -co pipefail 'cat ../outside'"#,
        r#"bash +O extglob +o posix -c 'cat ../outside'"#,
        r#"bash -c -- 'cat ../outside'"#,
        r#"2>/dev/null bash 2>&1 -c 'cat ../outside'"#,
        r#"if true; then bash -c 'cat ../outside'; fi"#,
    ] {
        assert_eq!(escapes(cmd, root, root, 0), Ok(true), "{cmd}");
    }

    assert_eq!(
        escapes(r#"./bin/sh -lc 'wc -c "John'\''s notes"'"#, root, root, 0),
        Ok(false)
    );
}

#[test]
fn argv_slices_and_malformed_quotes_fail_closed() {
    let dir = SessionDir::new();
    let root = dir.path();

    assert_eq!(
        argv_escapes(["wc", "-c", "John's notes"], root, root, 0),
        Ok(false)
    );
    assert_eq!(
        argv_escapes(["wc", "-c", "../outside"], root, root, 0),
        Ok(true)
    );
    assert_eq!(
        argv_escapes(["bash", "-lc", "cat /etc/passwd"], root, root, 0),
        Ok(true)
    );
    assert_eq!(
        argv_escapes(["bash", "-c", "cat 'unclosed"], root, root, 0),
        Err(INVALID)
    );

    for bad in [
        r#"wc -c "John's notes"#,
        r#"grep -c 'don\'t' notes"#,
        r#"grep -c 'dont notes"#,
        r#"wc -c notes\"#,
        r#"bash -c "cat 'unclosed""#,
        r#"/bin/sh -lc "cat 'unclosed""#,
        r#"cat /etc/passwd; echo "unclosed"#,
        r#"bash -c 'bash -c "bash -c '\''bash -c \"bash -c '\''bash -c \\\"bash -c '\''bash -c \\\\\\\"bash -c '\''echo hi'\''\\\\\\\"'\''\\\"'\''\"'\''"'"#,
    ] {
        assert_eq!(escapes(bad, root, root, 0), Err(INVALID), "{bad}");
    }
}
