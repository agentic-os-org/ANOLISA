//! Replay captured MSBuild console output through the public BuildLog API.

use std::{fs, path::PathBuf};

use tokenless_ccr::RecoveryMethod;
use tokenless_compressors::{BuildLogCompressor, BuildLogMode, BuildLogOperation, Recoverability};

mod common;
#[path = "common/msbuild_oracle.rs"]
mod msbuild_oracle;

use common::build_log_harness as harness;
use common::ctest_oracle;
use msbuild_oracle::{REFERENCE_PREFIX, decode};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/msbuild")
}

const CAPTURES: [&str; 4] = [
    "classic-warnings-normal",
    "classic-failure-normal",
    "classic-warnings-summary",
    "classic-failure-summary",
];

#[test]
fn native_captures_match_provenance_and_goldens() {
    let fixtures = fixtures();
    harness::verify_provenance_digests(&fixtures, CAPTURES.len());
    for name in CAPTURES {
        let input = fs::read_to_string(fixtures.join(format!("{name}.txt"))).unwrap();
        let expected = fs::read_to_string(fixtures.join(format!("{name}.expected.txt"))).unwrap();
        let output = harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        assert_eq!(output, expected, "{name}");

        let crlf = input.replace('\n', "\r\n");
        let no_recovery =
            BuildLogCompressor.compress_with_recovery(&crlf, None, &RecoveryMethod::None);
        assert_eq!(no_recovery.operations, [BuildLogOperation::Reduction]);
        assert_eq!(no_recovery.recoverability, Recoverability::Lossless);
        assert!(no_recovery.stash_writes.is_empty());
        assert_eq!(decode(&no_recovery.output), crlf);
    }
}

#[test]
fn recognizes_project_suffixes_without_folding_the_echo() {
    for name in ["classic-warnings-summary", "classic-failure-normal"] {
        let raw = fs::read_to_string(fixtures().join(format!("{name}.txt"))).unwrap();
        for project in ["Fixture.PROJ", "Fixture.CsProj", "路径.SlN"] {
            let log = raw.replace("Fixture.proj]", &format!("{project}]"));
            harness::check_lossless(&log, REFERENCE_PREFIX, true, str::to_owned, decode);

            // Windows accepts both spellings, but a reference must restore the
            // original bytes. Change just the final copy of this path.
            let last = log.rfind(project).unwrap();
            let mut changed = log.clone();
            changed.replace_range(last..last + project.len(), &project.to_ascii_lowercase());
            assert!(BuildLogCompressor::detect(&changed));
            let result = BuildLogCompressor.compress(&changed, None);
            assert!(result.operations.is_empty());
            assert_eq!(result.output, changed);
        }
    }
}

#[test]
fn literal_diagnostics_do_not_shift_compiler_references() {
    let task = r"C:\repo\Fixture.CsProj : warning : Check the package versions.";
    let compiler = "Demo.cs(3,4): warning CS0618: Use the supported replacement instead of this legacy API [Fixture.CsProj]";
    let error = r"C:\repo\Fixture.CsProj(8,7): error BX4421: Warnings are prohibited.";
    let engine = "MSBUILD : warning MSB3277: Conflicting versions of the same assembly.";
    let first = format!("{engine}\n{task}\n{compiler}\n{error}\n");
    let summary = format!(
        "Build FAILED.\n\n  {engine}\n  {task}\n  {compiler}\n  {error}\n\n    3 Warning(s)\n    1 Error(s)\n\nTime Elapsed 00:00:00.80\n"
    );
    for tail in [first.clone(), summary.clone()] {
        for ending in ["\n", "\r\n"] {
            let input = format!("{first}\n{tail}").replace('\n', ending);
            let output =
                harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
            assert!(output.contains("[MSBuild repeats diagnostic lines 1 with "));
            assert_eq!(output.matches(engine).count(), 2);
            assert_eq!(output.matches(task).count(), 2);
            assert_eq!(output.matches(error).count(), 2);
        }
    }

    for changed in [
        summary.replace("Check the package", "Check another package"),
        summary.replace("BX4421", "BX4422"),
        summary.replace("MSB3277", "MSB3106"),
        summary.replace("3 Warning(s)", "2 Warning(s)"),
        summary
            .replace(task, &format!("{task}\n  {task}"))
            .replace("3 Warning(s)", "4 Warning(s)"),
    ] {
        let input = format!("{first}\n{changed}");
        let output =
            harness::check_lossless(&input, REFERENCE_PREFIX, false, str::to_owned, decode);
        assert_eq!(output, input);
    }
}

#[test]
fn summary_needs_one_earlier_copy_per_compiler_diagnostic() {
    let a = "Demo.cs(3,4): warning CS0618: Use the supported replacement instead [Fixture.csproj]";
    let b = "Demo.cs(7,8): warning CS0618: Use the supported replacement instead [Fixture.csproj]";
    let summary = format!(
        "Build succeeded.\n\n  {a}\n  {b}\n\n    {a}\n\n    3 Warning(s)\n    0 Error(s)\n\nTime Elapsed 00:00:00.80\n"
    );
    for ending in ["\n", "\r\n"] {
        let complete = format!("{b}\n{a}\n{a}\n{summary}").replace('\n', ending);
        harness::check_lossless(&complete, REFERENCE_PREFIX, true, str::to_owned, decode);

        // The total still matches, but the first group already consumed the only copy of a.
        let missing = format!("{b}\n{a}\n{b}\n{summary}").replace('\n', ending);
        let output =
            harness::check_lossless(&missing, REFERENCE_PREFIX, false, str::to_owned, decode);
        assert_eq!(output, missing);
    }
}

#[test]
fn keeps_existing_references_separate_from_later_builds() {
    let raw = fs::read_to_string(fixtures().join("classic-failure-normal.txt")).unwrap();
    let prior =
        fs::read_to_string(fixtures().join("classic-warnings-normal.expected.txt")).unwrap();
    let literal = "[MSBuild repeats diagnostic lines 1 with 0 leading spaces.]\n";
    for prefix in [prior.as_str(), literal] {
        for ending in ["\n", "\r\n"] {
            let input = format!("{prefix}\n{raw}").replace('\n', ending);
            let result = BuildLogCompressor.compress_with_options(
                &input,
                None,
                &RecoveryMethod::None,
                BuildLogMode::DiagnosticFailure,
            );
            assert!(result.operations.is_empty());
            assert!(result.stash_writes.is_empty());
            assert_eq!(result.output, input);
        }
    }
}

#[test]
fn counts_diagnostics_with_a_logger_prefix_when_numbering_references() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-normal.txt")).unwrap();
    let earlier = "worker: Other.cs(3,7): warning CS0618: Retired API [Other.csproj]";
    for ending in ["\n", "\r\n"] {
        let input = format!("{earlier}\n{raw}").replace('\n', ending);
        let output = harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        assert!(output.contains("[MSBuild repeats diagnostic lines 2,3,"));
    }
}

#[test]
fn preserves_one_msbuild_command_before_minimal_diagnostics() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let golden =
        fs::read_to_string(fixtures().join("classic-warnings-summary.expected.txt")).unwrap();
    for command in [
        "$ msbuild Fixture.proj /v:minimal /clp:Summary",
        "$ MSBuild.exe Fixture.proj",
        "+ dotnet msbuild Fixture.proj",
        "++ msbuild Fixture.proj",
    ] {
        let input = format!("{command}\n{raw}Exit code: 0\n").replace('\n', "\r\n");
        let output = harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        let expected = format!("{command}\n{golden}Exit code: 0\n").replace('\n', "\r\n");
        assert_eq!(output, expected);

        let clipped = format!(
            "{command}\n{}",
            raw.trim_end().strip_suffix("Fixture.proj]").unwrap()
        );
        assert!(BuildLogCompressor::detect(&clipped));
        assert_eq!(BuildLogCompressor.compress(&clipped, None).output, clipped);
    }

    for prefix in [
        "$ msbuild-extra Fixture.proj",
        "$ dotnet msbuilding",
        "note: msbuild Fixture.proj",
        "$ msbuild\n$ msbuild",
    ] {
        let input = format!("{prefix}\n{raw}");
        assert_eq!(BuildLogCompressor.compress(&input, None).output, input);
    }
}

#[test]
fn preserves_one_final_host_exit_status_in_both_logger_modes() {
    for name in CAPTURES {
        let raw = fs::read_to_string(fixtures().join(format!("{name}.txt"))).unwrap();
        let golden = fs::read_to_string(fixtures().join(format!("{name}.expected.txt"))).unwrap();
        let code = u8::from(name.contains("failure"));
        for status in [
            format!("Exit code: {code}\n"),
            format!("Exit status: {code}"),
            format!("\n  EXIT STATUS: {code}\n\n"),
        ] {
            for ending in ["\n", "\r\n"] {
                let input = format!("{raw}{status}").replace('\n', ending);
                let output =
                    harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
                assert_eq!(output, format!("{golden}{status}").replace('\n', ending));
            }
        }

        for tail in [
            "Beginning another build\n",
            "Exit code: 1\nExit status: 0\n",
            "Exit code: unknown\n",
            "Exit code: 0\nBeginning another build\n",
        ] {
            let input = format!("{raw}{tail}");
            let output =
                harness::check_lossless(&input, REFERENCE_PREFIX, false, str::to_owned, decode);
            assert_eq!(output, input);
        }
    }
}

#[test]
fn truncated_minimal_echo_stays_a_build_log_without_edits() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let (first, second) = raw.split_once("\n\n").unwrap();
    for eol in ["\n", "\r\n"] {
        for count in [1, 10, second.lines().count()] {
            let mut lines = second.lines().take(count).collect::<Vec<_>>();
            let partial = lines.pop().unwrap().strip_suffix("Fixture.proj]").unwrap();
            lines.push(partial);
            let input = format!("{first}\n\n{}", lines.join("\n")).replace('\n', eol);
            // Otherwise a CSV detector can fold the separator and change CRLFs.
            assert!(BuildLogCompressor::detect(&input));
            let result =
                BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
            assert!(result.operations.is_empty());
            assert_eq!(result.output, input);
        }
    }
    assert!(!BuildLogCompressor::detect(&format!(
        "{first}\n\nother output"
    )));
}

#[test]
fn minimal_echo_keeps_the_unterminated_record_and_blank_padding_literal() {
    for name in ["classic-warnings-summary", "classic-failure-summary"] {
        let raw = fs::read_to_string(fixtures().join(format!("{name}.txt"))).unwrap();
        for eol in ["\n", "\r\n"] {
            let log = raw.replace('\n', eol);
            let trimmed = log.strip_suffix(eol).unwrap();
            let last = trimmed.lines().next_back().unwrap();
            let output =
                harness::check_lossless(trimmed, REFERENCE_PREFIX, true, str::to_owned, decode);
            assert!(output.ends_with(last));

            let padding = format!("{eol}  {eol}{eol}");
            let padded = format!("{log}{padding}");
            let output =
                harness::check_lossless(&padded, REFERENCE_PREFIX, true, str::to_owned, decode);
            assert!(output.ends_with(&padding));
        }
    }
}

#[test]
fn repeated_diagnostics_restore_each_original_line_ending() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let (diagnostics, repeated) = raw.split_once("\n\n").unwrap();
    assert_eq!(diagnostics, repeated.trim_end_matches('\n'));
    let mixed: String = diagnostics
        .lines()
        .enumerate()
        .map(|(index, line)| format!("{line}{}", if index % 2 == 0 { "\r\n" } else { "\n" }))
        .collect();
    let input = format!("{mixed}\n{mixed}");
    harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
}

#[test]
fn incomplete_msbuild_output_does_not_displace_ctest() {
    let ctest = include_str!("fixtures/build_logs/ctest/brotli_serial.txt");
    let diagnostics = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let first_warning = diagnostics.lines().next().unwrap();
    let combined = format!("{ctest}\n{first_warning}\nBuild succeeded.\nExit code: 0\n");
    let output = harness::check_lossless(
        &combined,
        "CTest templates (",
        true,
        ctest_oracle::strip_sgr,
        ctest_oracle::decode,
    );
    assert!(!output.contains(REFERENCE_PREFIX));
    assert!(output.ends_with(&format!(
        "{first_warning}\nBuild succeeded.\nExit code: 0\n"
    )));
}

#[test]
fn validates_the_full_summary_when_sampling_skips_the_status() {
    // Exceed the line and byte limits separately, with the status in the gap.
    for (count, width) in [(112, 80), (48, 800)] {
        let message = "x".repeat(width);
        let row = format!("File.cs(1,2): warning CS0618: {message} [Example.csproj]\r\n");
        let block = row.repeat(count);
        let input = format!(
            "Build started.\r\n{block}Build succeeded.\r\n{block}\
             {count} Warning(s)\r\n0 Error(s)\r\nTime Elapsed 00:00:01\r\nExit code: 0\r\n"
        );
        harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        for invalid in [
            input.replace("Build succeeded.", "Other output"),
            input.replace("0 Error(s)", "1 Error(s)"),
            input.replacen(
                "Build succeeded.\r\nFile.cs",
                "Build succeeded.\r\nOther.cs",
                1,
            ),
        ] {
            let result = BuildLogCompressor.compress(&invalid, None);
            assert_eq!(result.output, invalid);
            assert!(result.operations.is_empty());
        }
    }
}

#[test]
fn keeps_a_clipped_diagnostic_when_the_sample_skips_the_separator() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let block = raw.split_once("\n\n").unwrap().0.replace('\n', "\r\n");
    let run = format!("{block}\r\n").repeat(6);
    let prefix = format!("{run}\r\n{run}");
    let partial = prefix.strip_suffix("Fixture.proj]\r\n").unwrap();
    let first_cut = format!("{run}{run}\r\n\r\nDiagnostics.cs(6,");
    let next_cut = format!("{run}\r\n{run}Diagnostics.cs(999,");
    for input in [partial, &first_cut, &next_cut] {
        assert!(BuildLogCompressor::detect(input));
        assert_eq!(BuildLogCompressor.compress(input, None).output, input);
    }
    for unrelated in ["other output", "Other.cs(6,", "File.cs(6,5): prose"] {
        assert!(!BuildLogCompressor::detect(&format!("{prefix}{unrelated}")));
    }
}
