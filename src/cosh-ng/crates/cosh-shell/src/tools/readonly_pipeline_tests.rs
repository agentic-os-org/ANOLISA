// Lib-only regressions for the readonly-pipeline option-operand guards,
// the trusted-dirs stage pinning, and the ps-stage broker gating:
// `library_tests!` expands to nothing in the bin target (src/main.rs), so
// these tests never enter the exact lib/bin overlap count, mirroring
// `command_risk_tests.rs`. Keeping them in a dedicated `_tests.rs` module
// also leaves `readonly_pipeline.rs` under the 700-line large-file gate.
library_tests! {
    use super::readonly_pipeline::{
        run_readonly_pipeline, validate_readonly_pipeline, ReadonlyPipelineConfig,
    };

    // Options that take a path or program operand inline (`--output=PATH`,
    // `-oPATH`) or in the next token (`-f FILE`) are invisible to the
    // positional file-operand check: sort would write the pipeline output
    // to an arbitrary path, execute `--compress-program`, spill temp files
    // into `--temporary-directory`, or read operand files via
    // `--files0-from`/`--random-source`; grep/rg would read a pattern
    // file via `-f`. GNU accepts unambiguous abbreviations, so `--out=`
    // and `--o=` are spellings of `--output=` and must be rejected too.
    // Verified against GNU coreutils 9.1: every `--output`/`--out`/`--o`/
    // `-oPATH`/`-noPATH` form below writes the named file.
    #[test]
    fn readonly_pipeline_rejects_filter_stage_path_option_operands() {
        for command in [
            "ps aux | sort --output=/tmp/cosh-pwned",
            "ps aux | sort --out=/tmp/cosh-pwned",
            "ps aux | sort --o=/tmp/cosh-pwned",
            "ps aux | sort -o/tmp/cosh-pwned",
            "ps aux | sort -o=/tmp/cosh-pwned",
            "ps aux | sort -no/tmp/cosh-pwned",
            "ps aux | sort -o -n",
            "ps aux | sort -o",
            "ps aux | sort -do /tmp/cosh-pwned",
            "ps aux | sort --compress-program=/usr/bin/id",
            "ps aux | sort --compress-p=/usr/bin/id",
            "ps aux | sort --temporary-directory=/tmp",
            "ps aux | sort --t=/tmp",
            "ps aux | sort --files0-from=-",
            "ps aux | sort --random-source=/dev/zero",
            "ps aux | wc --files0-from=-",
            "ps aux | uniq -o",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_err(),
                "{command} should be rejected"
            );
        }
    }

    // grep/rg read operand files through more pattern-file spellings than
    // `-f`: grep's `--exclude-from=FILE` and rg's `--ignore-file=FILE`
    // take a path inline or in the next token, and GNU grep resolves
    // unambiguous abbreviations, so `--exclude-f`/`--exclude-fr` reach
    // the same read. The other spellings below are denied as a
    // conservative fail-safe boundary, not as live read vectors: GNU
    // grep has no `--include-from` option (it rejects `--include-from=`
    // and `--include-f=` at option parsing), and ripgrep's clap parser
    // does not resolve long-option abbreviations (`--ignore-f` is an
    // unrecognized flag there), so neither spelling ever reaches a file
    // read. The denied boundary is still the shortest prefix that
    // separates the file options from the harmless same-prefix GLOB
    // options (`--exclude`/`--include` take a pattern;
    // `--ignore-case`/`--ignore-vcs` never take a file).
    #[test]
    fn readonly_pipeline_rejects_search_stage_pattern_file_spellings() {
        for command in [
            "ps aux | grep --exclude-from=/etc/passwd root",
            "ps aux | grep --exclude-from /etc/passwd root",
            "ps aux | grep --exclude-f=/etc/passwd root",
            "ps aux | grep --exclude-fr /etc/passwd root",
            "ps aux | grep --include-from=/etc/passwd root",
            "ps aux | grep --include-f=/etc/passwd root",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_err(),
                "{command} should be rejected"
            );
        }
        // The rg entries must be rejected by the option rules
        // themselves, never incidentally by the trusted-dirs narrowing
        // of #5784: on a host whose rg is PATH-only, a regressed option
        // check would leave these commands to the
        // program-not-in-trusted-dirs gate, and the reason assertion
        // below would catch exactly that.
        for command in [
            "ps aux | rg --ignore-file=/etc/passwd root",
            "ps aux | rg --ignore-file /etc/passwd root",
            "ps aux | rg --ignore-f=/etc/passwd root",
        ] {
            let reason = match validate_readonly_pipeline(command) {
                Err(err) => err.reason,
                Ok(_) => panic!("{command} should be rejected"),
            };
            assert_ne!(
                reason,
                "program-not-in-trusted-dirs",
                "{command}: rejected by the trusted-dirs narrowing, not the option rules"
            );
        }
    }

    // The reject list must stay narrow: ordinary filter flags, value-taking
    // options whose values are not paths (`-k`, `-S`, `-t`, `-d`), and
    // long options that merely start like a denied name of ANOTHER
    // program (`cut`'s `--output-delimiter=`, its `--f=1` spelling of
    // `--fields=1`; grep's `--exclude=`/`--include=` GLOB forms) keep the
    // auto-approve route — the deny tables are per program, and the
    // denied search boundaries start past the harmless same-prefix
    // options.
    #[test]
    fn readonly_pipeline_keeps_ordinary_filter_flags() {
        for command in [
            "ps aux | sort",
            "ps aux | sort -n",
            "ps aux | sort -k2,2 -u",
            "ps aux | sort -t: -k2",
            "ps aux | sort -S4M",
            "ps aux | sort --sort=general-numeric",
            "ps aux | sort -R",
            "ps aux | cut -d= -f1",
            "ps aux | cut -do -f1",
            "ps aux | cut --output-delimiter=, -f1",
            "ps aux | cut --f=1",
            "ps aux | cut --fields=2",
            "ps aux | grep --exclude=systemd root",
            "ps aux | grep --include=sshd root",
            "ps aux | grep --files-with-matches root",
            "ps aux | grep --files-without-match root",
            "ps aux | head -5",
            "ps aux | head -c 4096",
            "ps aux | wc -l",
            "ps aux | uniq -c",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_ok(),
                "{command} should stay allowed"
            );
        }
    }

    // `-f`/`--file` (pattern file) bypass the single-positional allowance:
    // `grep -f /etc/passwd` counts `/etc/passwd` as the pattern operand
    // while grep actually reads it as a pattern source, and the attached
    // form `-fFILE` (accepted by GNU grep) never even reaches the
    // positional count. rg's `--pre` preprocessor and `--hostname-bin`
    // execute a program; the readonly-rules broker path already denies
    // `rg --pre=cat`, and the pipeline gate must not be weaker.
    #[test]
    fn readonly_pipeline_rejects_search_stage_operand_options() {
        for command in [
            "ps aux | grep -f /etc/passwd",
            "ps aux | grep -f/etc/passwd",
            "ps aux | grep -nf /etc/passwd",
            "ps aux | grep -qf /etc/passwd",
            "ps aux | grep -e root -f/etc/passwd",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_err(),
                "{command} should be rejected"
            );
        }
        // Same guard as the pattern-file spellings above: the rg
        // entries must be rejected for the operand-option reason
        // itself, so a regressed option check cannot hide behind the
        // #5784 trusted-dirs narrowing on PATH-only-rg hosts.
        for command in [
            "ps aux | rg -f /etc/passwd",
            "ps aux | rg --file /etc/passwd",
            "ps aux | rg --pre=/tmp/preprocess.sh root",
            "ps aux | rg --hostname-bin=/tmp/resolve.sh root",
        ] {
            let reason = match validate_readonly_pipeline(command) {
                Err(err) => err.reason,
                Ok(_) => panic!("{command} should be rejected"),
            };
            assert_ne!(
                reason,
                "program-not-in-trusted-dirs",
                "{command}: rejected by the trusted-dirs narrowing, not the option rules"
            );
        }
    }

    #[test]
    fn readonly_pipeline_keeps_ordinary_search_flags() {
        for command in [
            "ps aux | grep root",
            "ps aux | grep -i root",
            "ps aux | grep -F root",
            "ps aux | grep -A2 root",
            "ps aux | grep -m5 root",
            "ps aux | grep -dskip root",
            "ps aux | grep --color=auto root",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_ok(),
                "{command} should stay allowed"
            );
        }
        // The rg entries assert the #5784 narrowing instead of plain
        // allow: rg is allowlisted by name, but the pipeline only
        // auto-allows an rg that resolves from the trusted system
        // directories — a PATH-only rg (a cargo install, /usr/local/bin)
        // falls to the AskUser route. The expected verdict therefore
        // tracks where this host's rg resolves, so the test stays
        // deterministic on both kinds of machine (grep needs no such
        // split: it resolves from a trusted directory everywhere).
        let rg_trusted =
            super::readonly_compound::resolve_trusted_executable("rg").is_some();
        for command in [
            "ps aux | rg root",
            "ps aux | rg -i root",
            "ps aux | rg --pretty root",
            "ps aux | rg --heading root",
        ] {
            let verdict = validate_readonly_pipeline(command);
            if rg_trusted {
                assert!(
                    verdict.is_ok(),
                    "{command} should stay allowed when rg resolves from a trusted directory"
                );
            } else {
                match verdict {
                    Err(err) => assert_eq!(
                        err.reason,
                        "program-not-in-trusted-dirs",
                        "{command}: {err:?}"
                    ),
                    Ok(_) => panic!(
                        "{command} must fall to the approval route when rg is PATH-only"
                    ),
                }
            }
        }
    }

    // Ordinary diagnostic pipelines keep the auto-allow route: every
    // stage program resolves from the trusted system directories, so
    // the trusted-dirs requirement narrows only PATH-only programs.
    #[test]
    fn readonly_pipeline_keeps_trusted_programs_auto_allowable() {
        let plan = validate_readonly_pipeline("df -h | grep -v Filesystem | sort | head -1")
            .expect("trusted programs stay auto-allowable");
        let programs: Vec<&str> = plan
            .stages
            .iter()
            .map(|stage| {
                stage
                    .program
                    .file_name()
                    .and_then(|name| name.to_str())
                    .expect("program file name")
            })
            .collect();
        assert_eq!(programs, ["df", "grep", "sort", "head"]);
        assert!(plan.stages.iter().all(|stage| stage.program.is_absolute()));
    }

    // A user-writable directory prepended to PATH (~/.local/bin, an
    // npm global bin dir) must not be able to shadow an allowlisted
    // pipeline program: the validator resolves stage programs from
    // the trusted system directories only, and the executor spawns
    // that resolved path — the contract the compound executor already
    // pins. Against the pre-fix executor (spawning the bare `argv[0]`
    // name through a PATH lookup) this test observes the shadow
    // binary's marker in the captured output.
    //
    // The PATH mutation is process-global, so it is serialized with
    // every other PATH-mutating test through the project-level lock in
    // tools::test_support and restored by an RAII guard: a mid-test
    // panic must not leak the shadowed PATH into every later test that
    // spawns children.
    #[cfg(unix)]
    #[test]
    fn readonly_pipeline_executor_ignores_path_shadowing() {
        use std::io::Write;
        use std::os::unix::fs::PermissionsExt;

        let _restore = super::test_support::path_env_guard();

        let shadow_dir = tempfile::tempdir().expect("shadow dir");
        let fake_head = shadow_dir.path().join("head");
        let mut script = std::fs::File::create(&fake_head).expect("create fake head");
        writeln!(script, "#!/bin/sh").expect("write fake head");
        writeln!(script, "echo PATH_SHADOW_MARKER").expect("write fake head");
        drop(script);
        std::fs::set_permissions(&fake_head, std::fs::Permissions::from_mode(0o755))
            .expect("chmod fake head");

        let original_path = std::env::var_os("PATH").expect("PATH is set");
        let shadowed_path = std::env::join_paths(
            std::iter::once(shadow_dir.path().to_path_buf())
                .chain(std::env::split_paths(&original_path)),
        )
        .expect("build shadowed PATH");
        std::env::set_var("PATH", &shadowed_path);
        let output = run_readonly_pipeline(
            "ps aux | head -1",
            &ReadonlyPipelineConfig {
                output_limit_bytes: 4096,
                ..ReadonlyPipelineConfig::default()
            },
        );
        std::env::set_var("PATH", &original_path);

        let output = output.expect("trusted-dirs programs keep the auto-allow route");
        assert!(
            !output.stdout.contains("PATH_SHADOW_MARKER"),
            "PATH shadow binary executed instead of the validated one: {}",
            output.stdout
        );
        assert!(!output.stdout.trim().is_empty());
        assert_eq!(output.exit_code, Some(0));
    }

    // procps' BSD `e` modifier appends the target process's environment
    // to the command column: an auto-approved `ps auxe | head` stage reads
    // /proc/<pid>/environ of the shell's own process and prints every
    // exported secret into the captured output. The compound/broker paths
    // already reject these forms via `is_readonly_ps`; the pipeline stage
    // shares that predicate instead of accepting any ps argument.
    // Verified on procps-ng 4.0.2: `ps auxe` shows the environment,
    // `ps aux` does not.
    #[test]
    fn readonly_pipeline_rejects_ps_environment_flags() {
        for command in [
            "ps auxe | head -5",
            "ps auxeww | head -5",
            "ps e | head -1",
            "ps eww | head -1",
            "ps eaux | head -1",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_err(),
                "{command} should be rejected"
            );
        }
    }

    #[test]
    fn readonly_pipeline_keeps_broker_safe_ps_diagnostics() {
        for command in [
            "ps aux | head -5",
            "ps -ef | head -1",
            "ps -e -o pid,command | head -3",
            "ps -Ao pid,pcpu,comm -r | head -5",
        ] {
            assert!(
                validate_readonly_pipeline(command).is_ok(),
                "{command} should stay allowed"
            );
        }
    }

    #[test]
    fn readonly_pipeline_rejects_double_quoted_escapes_and_substitutions() {
        for command in [
            r#"df -h | grep "a\""; reboot; echo \" "b""#,
            r#"df -h | grep "$(reboot)""#,
            r#"df -h | grep "`id`""#,
            r#"df -h | grep "foo\$bar""#,
            r#"df -h | grep $'a\''; reboot; echo \' 'b'"#,
        ] {
            let err = validate_readonly_pipeline(command).expect_err(command);
            assert_eq!(err.reason, "unsupported-shell-syntax", "{command}");
        }
        // Single-quoted literal `$`, `\`, and backticks remain valid for grep patterns.
        for command in [
            r#"df -h | grep '^/dev/sda$'"#,
            r#"df -h | grep 'sda\|sdb'"#,
            r#"df -h | grep '`literal`'"#,
        ] {
            assert!(validate_readonly_pipeline(command).is_ok(), "{command}");
        }
    }
}
