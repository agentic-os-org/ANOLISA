use super::*;
use std::os::unix::ffi::OsStringExt;

fn os(args: &[&str]) -> Vec<OsString> {
    args.iter().map(OsString::from).collect()
}

fn classify(argv0: &str, args: &[&str], tty: (bool, bool, bool)) -> Invocation {
    classify_invocation(OsStr::new(argv0), &os(args), tty.0, tty.1, tty.2)
}

const ALL_TTY: (bool, bool, bool) = (true, true, true);

fn exec_args(invocation: Invocation) -> Vec<OsString> {
    match invocation {
        Invocation::ExecShell(plan) => plan.args,
        Invocation::Help => panic!("unexpected root help"),
        Invocation::Version => panic!("unexpected root version"),
        Invocation::Tui(entry) => panic!("expected ExecShell, got Tui({entry:?})"),
        Invocation::UsageError(error) => panic!("unexpected usage error: {error}"),
        Invocation::Guide(args) => panic!("unexpected guide command: {args:?}"),
        Invocation::HealthWorker => panic!("unexpected health worker"),
        Invocation::LoginShellPlanWorker => panic!("unexpected login shell plan worker"),
        Invocation::LoginInvitationWorker => panic!("unexpected login invitation worker"),
        Invocation::LoginEditor => panic!("unexpected login editor"),
        Invocation::LoginGuideWorker(path) => panic!("unexpected login guide worker: {path}"),
        Invocation::LoginLifecycle(args) => panic!("unexpected lifecycle: {args:?}"),
        Invocation::Health(args) => panic!("unexpected health command: {args:?}"),
        Invocation::PublicHeadless(plan) => panic!("unexpected public headless: {plan:?}"),
        Invocation::AliyunCliCredentials => panic!("unexpected credential process"),
        Invocation::Login(args) => panic!("unexpected login command: {args:?}"),
        Invocation::ShellIntegration(operation) => {
            panic!("unexpected shell integration: {operation}")
        }
    }
}

#[test]
fn classify_row_1_bare_terminal_enters_tui() {
    assert_eq!(
        classify("cosh", &[], ALL_TTY),
        Invocation::Tui(TuiEntry {
            ..TuiEntry::default()
        })
    );
}

#[test]
fn classify_row_2_bare_without_all_three_terminals_execs_shell() {
    for stdin_tty in [true, false] {
        for stdout_tty in [true, false] {
            for stderr_tty in [true, false] {
                if stdin_tty && stdout_tty && stderr_tty {
                    continue;
                }
                let invocation = classify("cosh", &[], (stdin_tty, stdout_tty, stderr_tty));
                assert_eq!(
                    exec_args(invocation),
                    Vec::<OsString>::new(),
                    "fd topology ({stdin_tty},{stdout_tty},{stderr_tty})"
                );
            }
        }
    }
}

#[test]
fn classify_row_3_login_argv0_sets_login_and_preserves_arg0() {
    assert_eq!(
        classify("-cosh", &[], ALL_TTY),
        Invocation::Tui(TuiEntry {
            login_argv0: true,
            launch_options: LaunchOptions {
                login: true,
                ..LaunchOptions::default()
            },
            ..TuiEntry::default()
        })
    );
    match classify("-cosh", &["-c", "id"], ALL_TTY) {
        Invocation::ExecShell(plan) => assert_eq!(plan.arg0, OsString::from("-cosh")),
        other => panic!("expected ExecShell, got {other:?}"),
    }
}

#[test]
fn classify_row_4_login_flags_enter_tui_and_pass_through_on_exec() {
    for flag in ["-l", "--login"] {
        assert_eq!(
            classify("cosh", &[flag], ALL_TTY),
            Invocation::Tui(TuiEntry {
                launch_options: LaunchOptions {
                    login: true,
                    ..LaunchOptions::default()
                },
                ..TuiEntry::default()
            })
        );
        assert_eq!(
            exec_args(classify("cosh", &[flag], (false, false, false))),
            os(&[flag])
        );
    }
}

#[test]
fn classify_rows_5_6_command_string_and_combined_flags_exec_verbatim() {
    for args in [
        vec!["-c", "printf ok"],
        vec!["-lc", "printf ok"],
        vec!["-cl", "printf ok"],
        vec!["-ic", "printf ok"],
        vec!["-i", "-c", "printf ok"],
    ] {
        assert_eq!(
            exec_args(classify("cosh", &args, ALL_TTY)),
            os(&args),
            "args {args:?}"
        );
    }
}

#[test]
fn classify_rows_7_8_bash_options_exec_verbatim() {
    for args in [
        vec!["--posix", "-c", "set -o"],
        vec!["--norc", "-i"],
        vec!["--noprofile", "--norc", "-i"],
        vec!["--restricted", "-c", "cd /"],
        vec!["--dump-strings", "-c", "true"],
        vec!["--debugger", "-c", "true"],
        vec!["--noediting", "-i"],
        vec!["--rcfile", "/tmp/rc", "-i"],
        vec!["-O", "extglob", "-c", "shopt -q extglob"],
        vec!["+O", "extglob", "-c", "shopt -q extglob"],
    ] {
        assert_eq!(
            exec_args(classify("cosh", &args, ALL_TTY)),
            os(&args),
            "args {args:?}"
        );
    }
}

#[test]
fn classify_rows_9_to_13_operands_and_edge_options_exec_verbatim() {
    for args in [
        vec!["-s", "name", "a", "b"],
        vec!["/definitely/not/present"],
        vec!["script.sh", "arg1"],
        vec!["--definitely-invalid"],
        vec!["-c"],
        vec!["--", "operand"],
    ] {
        assert_eq!(
            exec_args(classify("cosh", &args, ALL_TTY)),
            os(&args),
            "args {args:?}"
        );
    }
}

#[test]
fn classify_row_14_force_interactive_flags_exec_even_on_terminals() {
    for args in [
        vec!["-i"],
        vec!["--norc", "-i"],
        vec!["--noprofile", "--norc", "-i"],
        vec!["--login", "-i"],
    ] {
        let invocation = classify("cosh", &args, ALL_TTY);
        assert!(
            matches!(invocation, Invocation::ExecShell(_)),
            "args {args:?} classified {invocation:?}"
        );
    }
}

#[test]
fn classify_row_15_shell_override_is_consumed_before_the_trigger_only() {
    match classify("cosh", &["--shell", "zsh", "-c", "true"], ALL_TTY) {
        Invocation::ExecShell(plan) => {
            assert_eq!(plan.shell_override, Some(OsString::from("zsh")));
            assert_eq!(plan.args, os(&["-c", "true"]));
        }
        other => panic!("expected ExecShell, got {other:?}"),
    }
    // Past the trigger the remainder is inner-shell argv ($0/$@ under
    // `-c`), so a later `--shell` is data, not a cosh flag.
    assert_eq!(
        exec_args(classify("cosh", &["-c", "true", "--shell", "zsh"], ALL_TTY)),
        os(&["-c", "true", "--shell", "zsh"])
    );
}

#[test]
fn classify_shell_guard_never_consumes_options_or_empty_values() {
    // A `--shell` without a usable value is not a cosh flag anymore: it
    // goes to the inner shell verbatim (invalid option, exit 2) instead
    // of eating the next token or silently vanishing.
    for args in [
        vec!["--shell"],
        vec!["--shell", "-c", "echo hi"],
        vec!["--shell", "--isolated"],
        vec!["--shell="],
    ] {
        match classify("cosh", &args, ALL_TTY) {
            Invocation::ExecShell(plan) => {
                assert_eq!(plan.shell_override, None, "args {args:?}");
                assert_eq!(plan.args, os(&args), "args {args:?}");
            }
            other => panic!("expected ExecShell for {args:?}, got {other:?}"),
        }
    }
}

#[test]
fn classify_row_20_future_flags_exec_verbatim() {
    for args in [vec!["--future-flag"], vec!["--version", "--future-flag"]] {
        assert_eq!(
            exec_args(classify("cosh", &args, ALL_TTY)),
            os(&args),
            "args {args:?}"
        );
    }
}

#[test]
fn classify_row_19_non_utf8_argv_execs_verbatim() {
    let raw = OsString::from_vec(b"\xff\xfe".to_vec());
    let args = vec![raw.clone()];
    match classify_invocation(OsStr::new("cosh"), &args, true, true, true) {
        Invocation::ExecShell(plan) => assert_eq!(plan.args, vec![raw]),
        other => panic!("expected ExecShell, got {other:?}"),
    }
}

#[test]
fn invariant_i1_tui_requires_all_three_terminals_for_every_allowlist_shape() {
    for args in [
        vec![],
        vec!["-l"],
        vec!["--login"],
        vec!["--resume"],
        vec!["--isolated"],
        vec!["--shell", "zsh"],
    ] {
        for stdin_tty in [true, false] {
            for stdout_tty in [true, false] {
                for stderr_tty in [true, false] {
                    let invocation = classify("cosh", &args, (stdin_tty, stdout_tty, stderr_tty));
                    assert_eq!(
                        matches!(invocation, Invocation::Tui(_)),
                        stdin_tty && stdout_tty && stderr_tty,
                        "args {args:?} fd topology ({stdin_tty},{stdout_tty},{stderr_tty})"
                    );
                }
            }
        }
    }
}

#[test]
fn invariant_i2_i4_arguments_survive_byte_for_byte_in_order() {
    let args = os(&["-l", "-lc", "", "printf %s", "--", "-c", "später"]);
    match classify_invocation(OsStr::new("cosh"), &args, true, true, true) {
        Invocation::ExecShell(plan) => assert_eq!(plan.args, args),
        other => panic!("expected ExecShell, got {other:?}"),
    }
}

#[test]
fn invariant_i3_arg0_is_preserved_verbatim() {
    for argv0 in ["cosh", "-cosh", "/usr/bin/cosh"] {
        match classify(argv0, &["-c", "true"], ALL_TTY) {
            Invocation::ExecShell(plan) => assert_eq!(plan.arg0, OsString::from(argv0)),
            other => panic!("expected ExecShell, got {other:?}"),
        }
    }
    let raw0 = OsString::from_vec(b"-c\xffosh".to_vec());
    match classify_invocation(&raw0, &os(&["-c", "true"]), true, true, true) {
        Invocation::ExecShell(plan) => assert_eq!(plan.arg0, raw0),
        other => panic!("expected ExecShell, got {other:?}"),
    }
}

#[test]
fn login_invocation_is_carried_by_the_classification_result() {
    for (argv0, args, login) in [
        ("-cosh", vec![], true),
        ("cosh", vec!["-l"], true),
        ("cosh", vec!["--isolated", "--login"], true),
        ("/usr/bin/cosh", vec![], false),
    ] {
        let Invocation::Tui(entry) = classify(argv0, &args, ALL_TTY) else {
            panic!("expected Tui")
        };
        assert_eq!(entry.launch_options.login, login);
    }
}
