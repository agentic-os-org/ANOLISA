use super::*;

#[test]
fn root_version_is_reserved_only_for_the_exact_installed_invocation() {
    let version = [OsString::from("--version")];
    for argv0 in ["cosh", "-cosh", "/usr/bin/cosh"] {
        for stdin in [false, true] {
            for stdout in [false, true] {
                for stderr in [false, true] {
                    assert_eq!(
                        classify_invocation(OsStr::new(argv0), &version, stdin, stdout, stderr),
                        Invocation::Version,
                        "argv0 {argv0}"
                    );
                }
            }
        }
    }
    for args in [
        vec!["-V"],
        vec!["--version", "extra"],
        vec!["--version=x"],
        vec!["-c", "printf version", "--version"],
        vec!["--shell", "bash", "--version"],
    ] {
        let args: Vec<_> = args.into_iter().map(OsString::from).collect();
        assert!(
            matches!(
                classify_invocation(OsStr::new("cosh"), &args, true, true, true),
                Invocation::ExecShell(_)
            ),
            "args {args:?} must stay shell-owned"
        );
    }
    assert!(matches!(
        classify_invocation(OsStr::new("cosh-shell"), &version, true, true, true),
        Invocation::ExecShell(_)
    ));
}
