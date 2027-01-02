// Detector contract tests: one positive case per taxonomy class, plus the
// adversarial orderings the detector documents (a log containing a traceback
// stays a build log; a diff full of error lines stays a diff).

use super::*;

#[test]
fn isolated_maven_download_does_not_override_other_content_routes() {
    let download = "Downloaded from central: https://repo.maven.apache.org/maven2/org/example/sample/1.0/sample-1.0.pom (22 kB at 34 kB/s)\n";
    for (before, after, expected) in [
        ("Transfer example:\n".to_owned(), "", ContentType::PlainText),
        (
            "# Transfer example\n```text\n".to_owned(),
            "```\n",
            ContentType::PlainText,
        ),
        (
            format!("name,count\n{}", "sample,42\n".repeat(400)),
            "",
            ContentType::Tabular,
        ),
        (
            "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n".to_owned(),
            "",
            ContentType::SourceCode,
        ),
    ] {
        assert_eq!(detect(&format!("{before}{after}")), expected);
        assert_eq!(detect(&format!("{before}{download}{after}")), expected);
    }
}

#[test]
fn maven_examples_do_not_override_the_enclosing_document() {
    let download = "Downloaded from central: https://repo.maven.apache.org/maven2/org/example/sample/1.0/sample-1.0.pom (22 kB at 34 kB/s)\n";
    let phase = "[INFO] --- compiler:3.13.0:compile (default-compile) @ sample ---\n";
    for prefix in ["", "[INFO] "] {
        for count in [2, 30, 400] {
            let transfers = format!("{prefix}{download}").repeat(count);
            for body in [
                transfers.clone(),
                format!("{phase}{transfers}"),
                format!("$ mvn verify\n{phase}{transfers}exit code: 0\n"),
            ] {
                for (before, after, expected) in [
                    ("Transfer example:\n".to_owned(), "", ContentType::PlainText),
                    (
                        "+ /usr/bin/cat README.md\n".to_owned(),
                        "",
                        ContentType::PlainText,
                    ),
                    (
                        "+ env cat README.md\n".to_owned(),
                        "",
                        ContentType::PlainText,
                    ),
                    (
                        "WARNING: Quoted Maven log below:\n".to_owned(),
                        "",
                        ContentType::PlainText,
                    ),
                    (
                        "[INFO] Scanning for projects...\n```text\n".to_owned(),
                        "```\n",
                        ContentType::PlainText,
                    ),
                    (
                        "# Maven example\n```text\n".to_owned(),
                        "```\n",
                        ContentType::PlainText,
                    ),
                    ("~~~text\n".to_owned(), "~~~\n", ContentType::PlainText),
                    (
                        format!("name,count\n{}", "sample,42\n".repeat(400)),
                        "",
                        ContentType::Tabular,
                    ),
                    (
                        "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n"
                            .to_owned(),
                        "",
                        ContentType::SourceCode,
                    ),
                ] {
                    let input = format!("{before}{body}{after}");
                    assert_eq!(
                        detect(&input),
                        expected,
                        "prefix={prefix:?}, count={count}, before={before:?}"
                    );
                }
            }
            assert!(!tokenless_compressors::BuildLogCompressor::detect(
                &transfers
            ));
        }
    }
}

#[test]
fn detects_json() {
    assert_eq!(
        detect(r#"[{"id": 1, "state": "open"}, {"id": 2, "state": "closed"}]"#),
        ContentType::Json
    );
    assert_eq!(
        detect("{\n  \"items\": [1, 2, 3],\n  \"total\": 3\n}"),
        ContentType::Json
    );
    for valid in [
        "{}",
        "{ \n\t }",
        "[]",
        "[   ]",
        "[0]",
        "[-0.5e+2, 1]",
        "[0e0]",
        "[true]",
        "[false, null]",
        "[\"a\"]",
        "[[1]]",
        "[ \n  123 , 456 \n ]",
        "[]\n[{\"id\": 1}, {\"id\": 2}]\n",
        "{}\n{\"id\": 1}\n",
        "[0]\n[{\"id\": 1}]\n",
        "[true]\n[{\"id\": 1}]\n",
    ] {
        assert_eq!(detect(valid), ContentType::Json, "{valid:?}");
    }
    let padded_object = format!("{{{}\"k\": 1}}", " ".repeat(MAX_SCAN_BYTES));
    let padded_array = format!("[{}1]", " ".repeat(MAX_SCAN_BYTES));
    assert_eq!(detect(&padded_object), ContentType::Json);
    assert_eq!(detect(&padded_array), ContentType::Json);

    for truncated_jsonl in [
        format!("[1{}]\ntrue\n[]\n", " ".repeat(MAX_SCAN_BYTES - 5)),
        format!("{{{}}}\ntrue\n{{}}\n", " ".repeat(MAX_SCAN_BYTES - 4)),
        format!("[1{}]\n1e+5\n[]\n", " ".repeat(MAX_SCAN_BYTES - 7)),
        format!("[1{}]\n1e5\n[]\n", " ".repeat(MAX_SCAN_BYTES - 6)),
        format!("[1{}]\n1.5\n[]\n", " ".repeat(MAX_SCAN_BYTES - 6)),
        format!("[1{}]\n-5\n[]\n", " ".repeat(MAX_SCAN_BYTES - 5)),
    ] {
        assert_eq!(
            detect(&truncated_jsonl),
            ContentType::Json,
            "len={}",
            truncated_jsonl.len()
        );
    }
}

#[test]
fn bracketed_non_json_and_build_warnings_do_not_hijack_json_detection() {
    for non_json in [
        "[] foo [-Wfoo]",
        "[0] foo [-Wfoo]",
        "[true] foo [-Wfoo]",
        "[trueish]",
        "[01]",
        "[1.]",
        "[1e]",
        "{ int x = 1; }",
        "{} foo {bar}",
        "[1]\nt\n[]",
        "[1]\n1e+\n[]",
        "[1]\n1e\n[]",
        "[1]\n1.\n[]",
    ] {
        assert_ne!(detect(non_json), ContentType::Json, "{non_json:?}");
    }
    let invalid_truncated_jsonl = format!("[1{}]\ntx\n[]\n", " ".repeat(MAX_SCAN_BYTES - 6));
    assert_ne!(detect(&invalid_truncated_jsonl), ContentType::Json);

    let ninja_verbose_with_warning = concat!(
        "[1/4] /usr/bin/cc -O3 -Wall -MD -MT obj/a.c.o -MF obj/a.c.o.d -o obj/a.c.o -c /work/src/a.c\n",
        "[2/4] /usr/bin/cc -O3 -Wall -MD -MT obj/b.c.o -MF obj/b.c.o.d -o obj/b.c.o -c /work/src/b.c\n",
        "[3/4] /usr/bin/cc -O3 -Wall -MD -MT obj/c.c.o -MF obj/c.c.o.d -o obj/c.c.o -c /work/src/c.c\n",
        "[4/4] /usr/bin/cc -O3 -Wall -MD -MT obj/d.c.o -MF obj/d.c.o.d -o obj/d.c.o -c /work/src/d.c\n",
        "/work/src/d.c:12:5: warning: unused variable 'x' [-Wunused-variable]\n",
    );
    assert_eq!(detect(ninja_verbose_with_warning), ContentType::BuildLog);

    let ninja_progress_with_warning = concat!(
        "[1/4] Building C object obj/a.c.o\n",
        "[2/4] Building C object obj/b.c.o\n",
        "[3/4] Building C object obj/c.c.o\n",
        "[4/4] Building C object obj/d.c.o\n",
        "/work/src/d.c:12:5: warning: unused variable 'x' [-Wunused-variable]\n",
    );
    assert_eq!(detect(ninja_progress_with_warning), ContentType::BuildLog);

    let cmake_percent_with_warning = concat!(
        "[ 25%] Building C object obj/a.c.o\n",
        "[ 50%] Building C object obj/b.c.o\n",
        "[ 75%] Building C object obj/c.c.o\n",
        "[100%] Building C object obj/d.c.o\n",
        "/work/src/d.c:12:5: warning: unused variable 'x' [-Wunused-variable]\n",
    );
    assert_eq!(detect(cmake_percent_with_warning), ContentType::BuildLog);
}

#[test]
fn detects_search_results() {
    let grep = "src/main.rs:10:fn main() {\n\
                src/lib.rs:42:    let value = compute();\n\
                tests/it.rs:7:fn it_works() {\n\
                src/main.rs:11:    run();";
    assert_eq!(detect(grep), ContentType::SearchResults);
}

#[test]
fn detects_windows_drive_path_search_results() {
    let windows_grep = concat!(
        r"C:\work\src\main.rs:12:match value {",
        "\n",
        r"D:/repo/lib.rs:7:pub fn run() {}",
        "\n",
        r"C:\work\tests\case.rs:101:assert!(ok);",
    );
    assert_eq!(detect(windows_grep), ContentType::SearchResults);
}

#[test]
fn rejects_invalid_windows_drive_search_results() {
    let below_threshold = concat!(
        r"C:\work\src\main.rs:12:match value {",
        "\n",
        r"D:/repo/lib.rs:7:pub fn run() {}",
        "\n",
        r"C:\work\tests\case.rs:101:assert!(ok);",
        "\n",
        r"C:\work\src\other.rs:no line here",
    );
    assert_ne!(detect(below_threshold), ContentType::SearchResults);

    let missing_trailing_colon = concat!(
        r"C:\work\src\main.rs:12",
        "\n",
        r"D:/repo/lib.rs:7",
        "\n",
        r"C:\work\tests\case.rs:101",
    );
    assert_ne!(detect(missing_trailing_colon), ContentType::SearchResults);

    let non_drive_prefixes = concat!(
        "::/x:1:y\n",
        "ab://host/p:1:x\n",
        r"\d+:1:2",
        "\n",
        r"1:\work\a.rs:1:x",
    );
    assert_ne!(detect(non_drive_prefixes), ContentType::SearchResults);

    let plain_windows_paths = concat!(
        r"C:\work\src\a.rs",
        "\n",
        r"C:\work\src\b.rs",
        "\n",
        r"C:\work\src\c.rs",
    );
    assert_eq!(detect(plain_windows_paths), ContentType::PlainText);
}

#[test]
fn windows_compiler_diagnostics_stay_build_log() {
    let compiler_log = concat!(
        r"C:\proj\src\a.c:12:5: warning: unused variable 'x' [-Wunused-variable]",
        "\n",
        r"C:\proj\src\b.c:30:9: fatal error: missing.h: No such file or directory",
        "\n",
        r"C:\proj\src\c.c:45: note: declared here",
        "\n",
        r"C:/repo/long_directory_name/src/remarks.c:2:25: remark: 'add1' inlined into 'foo' [-Rpass=inline]",
        "\n",
        r"C:\proj\src\d.cpp:50:1: error: expected ';' before '}' token",
    );
    assert_eq!(detect(compiler_log), ContentType::BuildLog);

    let c_column_grep = concat!(
        r"C:\repo\src\app.c:12:5:int needle = 1;",
        "\n",
        r"C:\repo\src\app.c:13:5: * needle",
        "\n",
        r"C:\repo\src\app.c:14:  int needle2 = 2;",
    );
    assert_eq!(detect(c_column_grep), ContentType::SearchResults);

    let c_plain_grep = concat!(
        r"C:\repo\src\app.c:12:int needle = 1;",
        "\n",
        r"C:\repo\src\app.c:13:error: not a diagnostic",
        "\n",
        r"C:\repo\src\app.c:14:  remark: indented yaml or comment",
    );
    assert_eq!(detect(c_plain_grep), ContentType::SearchResults);
}

#[test]
fn windows_go_diagnostics_stay_build_log() {
    let go_log = concat!(
        r"C:\repo\long_directory_name\pkg\main.go:1:2: undefined: value",
        "\n",
        r"C:\repo\long_directory_name\pkg\main.go:2:2: undefined: value",
        "\n",
        r"C:\repo\long_directory_name\pkg\main.go:3:2: undefined: value",
    );
    assert_eq!(detect(go_log), ContentType::BuildLog);

    let go_column_grep = concat!(
        r"C:\repo\long_directory_name\pkg\main.go:3:5:var needle01 = 1",
        "\n",
        "C:\\repo\\long_directory_name\\pkg\\main.go:4:1:\tvar needle02 = 2",
        "\n",
        r"C:\repo\long_directory_name\pkg\main.go:5:1:  var needle03 = 3",
    );
    assert_eq!(detect(go_column_grep), ContentType::SearchResults);

    let go_grep = concat!(
        r"C:\repo\long_directory_name\pkg\main.go:10:func main() {",
        "\n",
        r"C:\repo\long_directory_name\pkg\util.go:20:    return ok",
        "\n",
        r"C:\repo\long_directory_name\pkg\util.go:21:}",
    );
    assert_eq!(detect(go_grep), ContentType::SearchResults);
}

#[test]
fn error_prefixed_search_matches_stay_search_results() {
    let posix_unindented = concat!(
        "src/configuration/production_services/long_directory_name/nested/errors.yaml:1:error: disabled\n",
        "src/configuration/production_services/long_directory_name/nested/errors.yaml:2:error: disabled\n",
        "src/configuration/production_services/long_directory_name/nested/errors.yaml:3:error: disabled",
    );
    assert_eq!(detect(posix_unindented), ContentType::SearchResults);

    let posix_indented = concat!(
        "config/services/internationalization/production/messages.yaml:1:  error: Unable to start service 0\n",
        "config/services/internationalization/production/messages.yaml:2:  error: Unable to start service 0\n",
        "config/services/internationalization/production/messages.yaml:3:  error: Unable to start service 0",
    );
    assert_eq!(detect(posix_indented), ContentType::SearchResults);

    let windows_yaml = concat!(
        r"C:\repo\config\errors.yaml:1:error: disabled",
        "\n",
        r"C:\repo\config\errors.yaml:2:error: disabled",
        "\n",
        r"C:\repo\config\errors.yaml:3:error: disabled",
    );
    assert_eq!(detect(windows_yaml), ContentType::SearchResults);
}

#[test]
fn detects_build_log() {
    let cargo = "   \u{1b}[1m\u{1b}[32mCompiling\u{1b}[0m serde v1.0.229\n\
                 warning: unused variable: `seam`\n\
                     Finished `release` profile [optimized] target(s) in 42.18s";
    assert_eq!(detect(cargo), ContentType::BuildLog);
}

#[test]
fn detects_make_style_build_log() {
    let make = "make: Entering directory '/work/project'\n\
                cc -O2 -c src/main.c -o build/main.o\n\
                ar rcs build/libapp.a build/main.o\n\
                make: Leaving directory '/work/project'";
    assert_eq!(detect(make), ContentType::BuildLog);
}

#[test]
fn go_test_rows_are_build_logs_before_generic_tabular_data() {
    let go = (0..30)
        .map(|index| format!("ok  \tgithub.com/acme/pkg{index:02}\t0.{index:03}s\n"))
        .collect::<String>();
    assert_eq!(detect(&go), ContentType::BuildLog);
}

#[test]
fn log_containing_a_traceback_stays_build_log() {
    let pytest = "$ pytest -q\n\
                  ...F\n\
                  =================================== FAILURES ===================================\n\
                  Traceback (most recent call last):\n\
                    File \"test_hooks.py\", line 118, in test_threshold\n\
                  AssertionError: assert 2048 == 4096\n\
                  1 failed, 74 passed in 6.41s";
    assert_eq!(detect(pytest), ContentType::BuildLog);
}

#[test]
fn detects_stack_traces_that_start_as_one() {
    let python = "Traceback (most recent call last):\n\
                  \x20 File \"app.py\", line 3, in <module>\n\
                  ValueError: bad input";
    assert_eq!(detect(python), ContentType::StackTrace);

    let rust = "thread 'main' panicked at src/main.rs:4:5:\nindex out of bounds";
    assert_eq!(detect(rust), ContentType::StackTrace);

    let java = "Exception in thread \"main\" java.lang.NullPointerException\n\
                \tat com.example.Main.main(Main.java:14)";
    assert_eq!(detect(java), ContentType::StackTrace);

    let go = "panic: runtime error: invalid memory address\n\ngoroutine 1 [running]:";
    assert_eq!(detect(go), ContentType::StackTrace);
}

#[test]
fn detects_diffs_over_their_own_error_lines() {
    let git = "commit 585fbdb9\nAuthor: dev <d@example.com>\n\n    fix\n\n\
               diff --git a/src/lib.rs b/src/lib.rs\n\
               --- a/src/lib.rs\n\
               +++ b/src/lib.rs\n\
               @@ -1,3 +1,3 @@\n\
               -    error: old\n\
               +    error: new";
    assert_eq!(detect(git), ContentType::Diff);

    let bare = "--- before.txt\n+++ after.txt\n@@ -1 +1 @@\n-old\n+new";
    assert_eq!(detect(bare), ContentType::Diff);
}

#[test]
fn detects_ansi_colored_and_combined_diffs_including_snapshot_diffs() {
    let colored_git = "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
                       \x1b[1m--- a/src/lib.rs\x1b[m\n\
                       \x1b[1m+++ b/src/lib.rs\x1b[m\n\
                       \x1b[36m@@ -1,3 +1,3 @@\x1b[m\n\
                       \x1b[31m-old\x1b[m\n\
                       \x1b[32m+new\x1b[m\n";
    assert_eq!(detect(colored_git), ContentType::Diff);

    let colored_show = "\x1b[33mcommit 585fbdb9\x1b[m\n\
                        Author: dev <d@example.com>\n\
                        Date:   Thu Dec 3 14:00:00 2026 +0800\n\n\
                            fix\n\n\
                        \x1b[1mdiff --git a/f b/f\x1b[m\n";
    assert_eq!(detect(colored_show), ContentType::Diff);

    let colored_bare = "\x1b[1m--- before.txt\x1b[m\n\
                        \x1b[1m+++ after.txt\x1b[m\n\
                        \x1b[36m@@ -1,2 +1,2 @@\x1b[m\n\
                        -old\n+new\n";
    assert_eq!(detect(colored_bare), ContentType::Diff);

    let combined = "diff --cc src/main.rs\nindex 111,222..333\n--- a/src/main.rs\n+++ b/src/main.rs\n@@@ -1,2 -1,2 +1,2 @@@\n";
    assert_eq!(detect(combined), ContentType::Diff);
    assert_eq!(
        detect(&format!("\x1b[1m{combined}\x1b[m")),
        ContentType::Diff
    );

    let colored_snapshot_diff = "\x1b[1mdiff --git a/snap.yml b/snap.yml\x1b[m\n\
        \x1b[1m--- a/snap.yml\x1b[m\n\
        \x1b[1m+++ b/snap.yml\x1b[m\n\
        \x1b[36m@@ -1,3 +1,3 @@\x1b[m\n \
        - link \"x\" [ref=e1]\n\
        \x1b[32m+- link \"y\" [ref=e2]\x1b[m\n \
        - link \"z\" [ref=e3]\n";
    assert_eq!(detect(colored_snapshot_diff), ContentType::Diff);

    // Recursive `diff -ru` with >200 leading `Only in` lines still routes to Diff
    // within the 64 KiB scan prefix.
    let mut recursive = String::new();
    for i in 0..220 {
        recursive.push_str(&format!("Only in dir_b: extra_{i}.txt\n"));
    }
    recursive.push_str(colored_bare);
    assert_eq!(detect(&recursive), ContentType::Diff);

    // A `git format-patch` message quoting a column-zero snapshot block stays Diff.
    let format_patch_with_snapshot = concat!(
        "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
        "From: Alice <alice@example.com>\n",
        "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
        "Subject: [PATCH] describe snapshot fixture\n",
        "\n",
        "### Snapshot\n",
        "```yaml\n",
        "- link \"x\" [ref=e1]\n",
        "```\n",
        "---\n",
        "diff --git a/f b/f\n",
        "--- a/f\n",
        "+++ b/f\n",
        "@@ -1 +1 @@\n",
        "-old\n",
        "+new\n",
    );
    assert_eq!(detect(format_patch_with_snapshot), ContentType::Diff);

    // HTML quoting `diff --cc example.txt` without combined section metadata stays Html.
    let html_quoting_cc =
        "<!DOCTYPE html><html><body><pre>\ndiff --cc example.txt\n</pre></body></html>";
    assert_eq!(detect(html_quoting_cc), ContentType::Html);
}

#[test]
fn detects_html_documents_but_not_fragments() {
    assert_eq!(
        detect("<!DOCTYPE html>\n<html><body>hi</body></html>"),
        ContentType::Html
    );
    // Ambiguous fragments are not classified as HTML (roadmap M4 policy).
    assert_ne!(detect("<div>partial</div>"), ContentType::Html);
}

#[test]
fn a_leading_mark_does_not_hide_the_other_domains() {
    // The mark is format, not content, for every domain's reader — the
    // HTML tokenizer just already had it fixed. Each of these is the
    // twin of the same document without the mark.
    assert_eq!(
        detect("\u{feff}diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-x\n+y\n"),
        ContentType::Diff
    );
    assert_eq!(
        detect(
            "\u{feff}Traceback (most recent call last):\n  File \"t.py\", line 1\nValueError: boom\n"
        ),
        ContentType::StackTrace
    );
    assert_eq!(
        detect("\u{feff}{\"items\": [{\"name\": \"a\", \"description\": \"ddd\"}]}\n"),
        ContentType::Json
    );
    assert_eq!(
        detect("\u{feff}| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n"),
        ContentType::Tabular
    );
    // A second mark is content: still nothing detectable.
    assert_eq!(
        detect("\u{feff}\u{feff}plain words"),
        ContentType::PlainText
    );
}

#[test]
fn detects_a_page_opened_by_a_byte_order_mark() {
    // The tokenizer ignores one leading BOM, so the page behind it is the same
    // document the renderer reads. U+FEFF is not whitespace, so trimming alone
    // leaves the mark in front of the doctype and the page is never routed to
    // the HTML domain.
    for page in [
        "\u{feff}<!DOCTYPE html>\n<html><body>hi</body></html>",
        "\u{feff}<!doctype HTML>\n<html><body>hi</body></html>",
        "\u{feff}<html><body>hi</body></html>",
        "\u{feff}\n<!DOCTYPE html>\n<html><body>hi</body></html>",
    ] {
        assert_eq!(detect(page), ContentType::Html, "{page:?}");
    }
    // Only the first mark is a BOM: behind a second one, or behind any other
    // content, the doctype no longer opens the document.
    assert_ne!(
        detect("\u{feff}\u{feff}<!DOCTYPE html>\n<html><body>hi</body></html>"),
        ContentType::Html
    );
    assert_ne!(
        detect("\n\u{feff}<!DOCTYPE html>\n<html><body>hi</body></html>"),
        ContentType::Html
    );
    // The mark does not turn a fragment or prose into a page.
    assert_ne!(detect("\u{feff}<div>partial</div>"), ContentType::Html);
    assert_ne!(detect("\u{feff}plain words"), ContentType::Html);
}

#[test]
fn html_fragments_inside_other_domains_do_not_make_them_html() {
    let page = "<!DOCTYPE html>\n<html lang=\"en\">\n<body><main><p>Widget reference</p></main></body>\n</html>";
    let prefixed_grep = page
        .lines()
        .enumerate()
        .map(|(index, line)| format!("site/index.html:{}:{line}\n", index + 1))
        .collect::<String>();
    assert_eq!(detect(&prefixed_grep), ContentType::SearchResults);
    let numbered_grep = page
        .lines()
        .enumerate()
        .map(|(index, line)| format!("{}:{line}\n", index + 1))
        .collect::<String>();
    assert_ne!(detect(&numbered_grep), ContentType::Html);
    assert_eq!(
        detect(&format!(
            "{{\"status\": 200, \"body\": {}}}",
            serde_json::to_string(page).unwrap()
        )),
        ContentType::Json
    );
    let jest = format!(
        "$ npm test\n\n> widget@1.4.0 test\n> jest --ci\n\nFAIL src/render.test.js\n  ● render › markup\n\n    - Snapshot  - 1\n    + Received  + 1\n\n    - {page}\n    + <div class=\"widget\"></div>\n\nTests:       1 failed, 7 passed, 8 total\nTime:        2.41 s\n"
    );
    assert_eq!(detect(&jest), ContentType::BuildLog);
    let diff = format!(
        "diff --git a/site/index.html b/site/index.html\nindex 1111111..2222222 100644\n--- a/site/index.html\n+++ b/site/index.html\n@@ -1,3 +1,3 @@\n {}\n",
        page.replace('\n', "\n ")
    );
    assert_eq!(detect(&diff), ContentType::Diff);
    let traceback = format!(
        "Traceback (most recent call last):\n  File \"fetch.py\", line 8, in main\n    raise RuntimeError(body)\nRuntimeError: {}\n",
        page.replace('\n', "")
    );
    assert_eq!(detect(&traceback), ContentType::StackTrace);
    let csv = format!(
        "id,title,snippet\n{}",
        (0..40)
            .map(|index| format!("{index},Row {index},<p>Widget <b>{index}</b> summary</p>\n"))
            .collect::<String>()
    );
    assert_eq!(detect(&csv), ContentType::Tabular);
    let sfc = "<template>\n  <div class=\"widget\">{{ title }}</div>\n</template>\n<script setup>\nconst title = 'Widget'\n</script>\n";
    assert_ne!(detect(sfc), ContentType::Html);
    let svg = "<?xml version=\"1.0\"?>\n<svg xmlns=\"http://www.w3.org/2000/svg\"><rect width=\"1\" height=\"1\"/></svg>\n";
    assert_ne!(detect(svg), ContentType::Html);
}

#[test]
fn detects_tabular_content() {
    for input in [
        "name,value\nalice,1\nbob,2",
        "name,value\ralice,1\rbob,2",
        "name,value\n\"alice, a\",1\n\"bob\nb\",2",
        "name\tvalue\nalice\t001\nbob\t002",
    ] {
        assert_eq!(detect(input), ContentType::Tabular);
    }
    assert_eq!(
        detect("name,age,city\nalice,30,berlin\nbob,25,tokyo"),
        ContentType::Tabular
    );
    assert_eq!(detect("a\tb\nc\td\ne\tf"), ContentType::Tabular);
    assert_eq!(
        detect("| col | n |\n|---|---:|\n| x | 1 |"),
        ContentType::Tabular
    );
    assert_eq!(
        detect("| col | n |  \r\n|---|---:|\r\n| a\\|b | 1 |  \r\n"),
        ContentType::Tabular
    );
    // Horizontal rule below a single pipe row or mixed prose/fences must not become Tabular.
    assert_eq!(detect("| a | b |\n---\nSome prose"), ContentType::PlainText);
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n\nFollow-up prose."),
        ContentType::PlainText
    );
    let table_then_json = format!(
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n```json\n{}\n```",
        r#"{"items": [1, 2, 3]}"#
    );
    assert_ne!(detect(&table_then_json), ContentType::Tabular);
    let table_then_tilde = "| a | b |\n|---|---|\n| 1 | 2 |\n\n   ~~~rust\nfn f() {}\n   ~~~";
    assert_ne!(detect(table_then_tilde), ContentType::Tabular);
    // Standalone GFM table with multi-byte cells and escaped pipes stays Tabular.
    assert_eq!(
        detect("| label | value |\n|---|---|\n| café \\| 中 | 42 |\n"),
        ContentType::Tabular
    );
    // Regression: exhausting MAX_SCAN_LINES must not pop a trailing prose line and
    // misclassify a large table + prose document as a standalone table.
    let mut overflow_then_prose = String::from("| a | b |\n|---|---|\n");
    for i in 0..197 {
        overflow_then_prose.push_str(&format!("| {i} | {i} |\n"));
    }
    overflow_then_prose.push_str("Notes:\ntrailing prose that must break the table");
    assert_eq!(detect(&overflow_then_prose), ContentType::PlainText);
    // Over-window table followed by fenced JSON must fall through cleanly rather
    // than blocking mixed-content routing.
    let mut big_table_then_json = String::from("| a | b |\n|---|---|\n");
    for i in 0..250 {
        big_table_then_json.push_str(&format!("| {i} | {i} |\n"));
    }
    big_table_then_json.push_str("\n```json\n{\"items\": [1, 2, 3]}\n```\n");
    assert_ne!(detect(&big_table_then_json), ContentType::Tabular);

    // GFM Example 199: optional edge pipes on data row.
    assert_eq!(
        detect("| baz | bar |\n| --- | --- |\nhello | world"),
        ContentType::Tabular
    );
    // GFM Example 204: data rows with fewer or more cells than header.
    assert_eq!(
        detect("| foo | bar |\n| --- | --- |\n| baz |\n| boo | foo | goo |"),
        ContentType::Tabular
    );

    // Block boundary checks: interior blank lines break table blocks.
    assert_eq!(
        detect("| a | b |\n\n|---|---|\n| 1 | 2 |"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n\n| c | d |\n|---|---|\n| 3 | 4 |"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n\npipe | in | prose"),
        ContentType::PlainText
    );
    // GFM tab stop rule: space + tab evaluates to column 4, starting an indented code block.
    assert_eq!(
        detect(" \t| a | b |\n \t|---|---|\n \t| 1 | \"2\" |"),
        ContentType::PlainText
    );
    // Block boundaries (GFM §4.6 & §4.12): blockquotes, headings, HTML blocks (types 1–6),
    // fences, or lists after a table break Tabular; inline Type-7 HTML stays part of the row.
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n> follow-up | quoted"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n# result | notes"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n<div>follow-up | notes</div>"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n<!-- follow-up | notes -->"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("| a | b |\n|---|---|\n| 1 | 2 |\n<span>inline | ok</span>"),
        ContentType::Tabular
    );
    // Standalone TSV with pipe-bearing records (including a `---|---` row) stays Tabular.
    let mut tsv_with_pipe_record = String::from("col1\tcol2\n---\t|---\n");
    for i in 0..8 {
        tsv_with_pipe_record.push_str(&format!("k{i}\tv{i}\n"));
    }
    assert_eq!(detect(&tsv_with_pipe_record), ContentType::Tabular);
    assert_eq!(
        detect("name\tnotes\r\nalice\t|short\r\n---\t|---\r\nbob\tshort\r\n"),
        ContentType::Tabular
    );

    // 64 KiB byte budget: separator after a >64 KiB quoted CSV line must not alter classification.
    let csv_byte_prefix = format!("name,notes\na,short\nb,short\nc,\"{}\n", "x".repeat(65_536));
    let csv_with_sep_past_64k = format!("{csv_byte_prefix}|---|---|\nend\"\n");
    let csv_with_word_past_64k = format!("{csv_byte_prefix}divider\nend\"\n");
    assert_eq!(
        detect(&csv_with_sep_past_64k),
        detect(&csv_with_word_past_64k)
    );
    assert_eq!(detect(&csv_with_sep_past_64k), ContentType::Tabular);
}

#[test]
fn markdown_table_guard_handles_ambiguous_headers() {
    for header in [
        r"| id | path\\|name |",
        r"- [x] | id | path\\|name |",
        "- [ ] | x | y |",
        "- [x] | y |", // literal first cell rather than a checkbox
    ] {
        let table = format!("{header}\n  | --- | --- |\n");
        assert!(starts_with_markdown_table(&table), "{table:?}");
    }
    for header in [
        r"| id | path\\|name | extra |",
        "[x] | x | y |",
        "- [y] | x | y |",
        "- [x]| x | y |",
    ] {
        let table = format!("{header}\n  | --- | --- |\n");
        assert!(!starts_with_markdown_table(&table), "{table:?}");
    }
}

#[test]
fn markdown_table_guard_preserves_non_ascii_header_padding() {
    for (header, delimiter) in [
        ("\u{a0}\t|\tprice", "--- | ---"),
        ("price\t|\t\u{3000}", "--- | ---"),
        ("> \u{2009} | price", "> --- | ---"),
        ("- [x] \u{202f} | price", "  --- | ---"),
        ("\u{feff}\u{a0} | price", "--- | ---"),
        ("\u{feff}\u{a0} | price", "| --- |"),
        ("\u{feff} | price |", "| --- |"),
        ("\u{feff}\t|\tprice", "--- | ---"),
    ] {
        let input = format!("{header}\r\n{delimiter}\r\n");
        assert!(starts_with_markdown_table(&input), "{input:?}");
    }
    assert!(!starts_with_markdown_table(" \t| price\n--- | ---\n"));
    assert!(!starts_with_markdown_table(
        "\u{a0} | price\n--- | --- | ---\n"
    ));
}

#[test]
fn markdown_table_guard_requires_adjacent_matching_rows() {
    for input in [
        "> | id | status |\r\n\r\n> | --- | --- |\r\n",
        "> | id | status |\n| --- | --- |\n",
        "| id | status |\r| --- |\r",
    ] {
        assert!(!starts_with_markdown_table(input), "{input:?}");
    }
}

#[test]
fn markdown_table_guard_checks_list_continuations_at_each_quote_depth() {
    for (header, delimiter) in [
        ("- - ", "    "),
        ("1. > + ", "   >   "),
        ("123456789) ", "           "),
    ] {
        let table = format!("{header}| x | y |\n{delimiter}| - | - |\n");
        assert!(starts_with_markdown_table(&table), "{table:?}");
    }
    for (header, delimiter) in [
        ("- ", ""),
        ("12. ", "   "),
        ("123456789) ", "          "),
        ("- - ", "  "),
        ("1. > + ", "  >    "),
        ("1. > + ", "    >  "),
        ("1. > ", "   "),
        ("- ", "- "),
    ] {
        let table = format!("{header}| x | y |\n{delimiter}| - | - |\n");
        assert!(!starts_with_markdown_table(&table), "{table:?}");
    }
}

#[test]
fn markdown_table_guard_uses_only_complete_rows_within_the_scan() {
    let header = "| id | status |\r";
    let delimiter = "| --- | --- |";
    let padding = MAX_SCAN_BYTES - header.len() - delimiter.len();

    assert!(starts_with_markdown_table(&format!("{header}{delimiter}")));
    let complete = format!("{header}{delimiter}{}\rnext", " ".repeat(padding - 1));
    assert!(starts_with_markdown_table(&complete));
    let truncated = format!("{header}{delimiter}{} unexpected", " ".repeat(padding));
    assert!(!starts_with_markdown_table(&truncated));
}

#[test]
fn detects_markdown_table_with_inline_backticks_in_first_cell() {
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    assert_eq!(
        detect(&format!("{table}```label``` | details\n")),
        ContentType::Tabular
    );
}

#[test]
fn preserves_pipe_free_gfm_data_row_as_standalone_table() {
    // GFM §4.12: a row without pipes renders as a data row with trailing empty
    // cells. Without a blank line it stays part of the table.
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    let array_row = format!("[{}1]\n", "                1,".repeat(20));
    assert_eq!(detect(&format!("{table}{array_row}")), ContentType::Tabular);
}

#[test]
fn blank_line_separated_array_after_table_is_not_standalone() {
    // A blank line ends the table; the array becomes a separate paragraph that
    // may be compressed, so the document is not a standalone table.
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    let array_row = format!("[{}1]\n", "                1,".repeat(20));
    assert_eq!(
        detect(&format!("{table}\n{array_row}")),
        ContentType::PlainText
    );
}

#[test]
fn zero_pipe_and_setext_heading_documents_are_not_standalone_tables() {
    let padded = format!("[{}1]\n", "                1,".repeat(20));
    for (name, doc) in [
        ("setext_h2_padded", format!("Summary\n-------\n{padded}")),
        (
            "piped_header_setext_h2_padded",
            format!("| a |\n---\n{padded}"),
        ),
        ("alpha_beta", "alpha\n---\nbeta\ngamma".to_owned()),
        ("triple_dashes", "---\n---\n---".to_owned()),
        ("summary_h2_alone", "Summary\n-------\n".to_owned()),
        ("piped_header_alone", "| a |\n---\n".to_owned()),
    ] {
        assert_eq!(
            detect(&doc),
            ContentType::PlainText,
            "failed zero-pipe/setext case {name}: {doc:?}"
        );
    }
}

#[test]
fn thematic_breaks_and_block_interrupts_after_valid_table_break_tabular() {
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    let padded = format!("[{}1]\n", "                1,".repeat(20));
    for sep in ["---", "***", "___", "_ _ _"] {
        assert_eq!(
            detect(&format!("{table}{sep}\n{padded}")),
            ContentType::PlainText,
            "thematic break {sep} followed by array must route as plain text"
        );
        assert_eq!(
            detect(&format!("{table}{sep}\n")),
            ContentType::PlainText,
            "thematic break {sep} after table must route as plain text"
        );
    }
    // Lone pipe after table or alone
    assert_eq!(
        detect(&format!("{table}|\n{padded}")),
        ContentType::PlainText
    );
    assert_eq!(detect(&format!("{table}|\n")), ContentType::PlainText);
    assert_eq!(detect("|\n"), ContentType::PlainText);

    // CommonMark ordered list item interrupts table
    assert_eq!(
        detect(&format!("{table}10. item\n")),
        ContentType::PlainText
    );
}

#[test]
fn hyphen_controls_in_gfm_tables() {
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    // Two-hyphen row is not a thematic break (CommonMark §4.9 requires 3+ markers)
    // and stays a valid pipe-free data row inside the table.
    assert_eq!(detect(&format!("{table}--\n")), ContentType::Tabular);
    // Delimiter rows with pipes stay valid GFM tables.
    assert_eq!(
        detect("col1 | col2\n---|---\n1 | 2\n"),
        ContentType::Tabular
    );
    assert_eq!(
        detect("| col1 | col2 |\n|---|---|\n| 1 | 2 |\n"),
        ContentType::Tabular
    );
}

#[test]
fn escaped_pipe_body_rows_and_single_col_tables_stay_tabular() {
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    let padded = format!("[{}1]\n", "                1,".repeat(20));

    // GFM example 200: body row containing only escaped pipes (`left \| right`).
    assert_eq!(
        detect(&format!("{table}left \\| right\n{padded}")),
        ContentType::Tabular
    );
    assert_eq!(
        detect(&format!("{table}| left \\| right |\n{padded}")),
        ContentType::Tabular
    );

    // One-column tables (including pipe-free headers paired with a
    // colon-containing alignment delimiter).
    for one_col in [
        format!("| a |\n:---:\n{padded}"),
        format!("| a |\n:---\n{padded}"),
        format!("| a |\n---:\n{padded}"),
        format!("| a |\n|:---:|\n{padded}"),
        format!("a\n|:---:|\n{padded}"),
        format!("a\n|---|\n{padded}"),
        format!("Summary\n:---:\n{padded}"),
        format!("Summary\n:---\n{padded}"),
        format!("Summary\n---:\n{padded}"),
        format!("Summary\n:-:\n{padded}"),
        format!("Summary\n:--\n{padded}"),
        format!("Summary\n:-\n{padded}"),
        format!("Total revenue\n:---:\n{padded}"),
        format!("left \\| right\n:---:\n{padded}"),
    ] {
        assert_eq!(detect(&one_col), ContentType::Tabular, "{one_col:?}");
    }

    // Setext headings (no alignment colon) and mismatched column counts remain PlainText.
    for non_table in [
        format!("Summary\n---\n{padded}"),
        format!("Summary\n-------\n{padded}"),
        format!("Summary\n--\n{padded}"),
        format!("Summary\n-\n{padded}"),
        format!("| a |\n---\n{padded}"),
        format!("| a |\n--\n{padded}"),
        format!("| a | b |\n:---:\n{padded}"),
    ] {
        assert_eq!(detect(&non_table), ContentType::PlainText, "{non_table:?}");
    }
}

#[test]
fn fenced_code_with_pipes_interrupts_markdown_table() {
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    for opener in ["```text | details", "~~~text | details"] {
        // An unclosed fence extends to EOF, even when every line has pipes.
        assert_eq!(
            detect(&format!("{table}{opener}\n| code | body |\n")),
            ContentType::PlainText
        );
    }
}

#[test]
fn tab_padded_one_column_gfm_table_before_fence_exits_delimited_fallback() {
    let fence = "\n```json\n{\"items\": [1, 2, 3]}\n```\n";
    for (header, delim, row) in [
        ("| a |\t\n", ":---:\t\n", "| x |\t\n"),
        ("| a |\t\n", ":---\t\n", "| x |\t\n"),
        ("| a |\t\n", "---:\t\n", "| x |\t\n"),
        ("| a |\t\n", ":-\t\n", "| x |\t\n"),
        ("a\t\n", "|:---:|\t\n", "| x |\t\n"),
        ("a\t\n", "|---|\t\n", "| x |\t\n"),
        ("Summary\t\n", ":---:\t\n", "x\t\n"),
    ] {
        // 10 leading tab-terminated records pass TabularCompressor::detect,
        // but the trailing fence breaks rectangular TSV and the one-column
        // GFM table evidence must route the document to PlainText.
        let mut table = String::from(header);
        table.push_str(delim);
        for _ in 0..8 {
            table.push_str(row);
        }
        assert_eq!(
            detect(&format!("{table}{fence}")),
            ContentType::PlainText,
            "mixed one-column GFM + fence should route to PlainText: {header:?} / {delim:?}"
        );
        // Without the trailing fence, the standalone table stays Tabular.
        assert_eq!(
            detect(&table),
            ContentType::Tabular,
            "standalone tab-padded one-column table must stay Tabular: {header:?} / {delim:?}"
        );
    }

    // Valid rectangular TSV containing one-column-like markers stays Tabular.
    let mut rect_tsv = String::from("col\tmeta\n:---:\taligned\n");
    for i in 0..8 {
        rect_tsv.push_str(&format!("row{i}\tval{i}\n"));
    }
    assert_eq!(detect(&rect_tsv), ContentType::Tabular);

    // Quoted multiline CSV containing a one-column GFM table stays Tabular.
    let quoted_csv = "id,note\r\n1,\"| a |\r\n:---:\r\n| x |\"\r\n2,short\r\n3,short\r\n";
    assert_eq!(detect(quoted_csv), ContentType::Tabular);
}

#[test]
fn recognizes_a_leading_python_import_block_without_promoting_prose() {
    for header in [
        "from typing import Any\nfrom pathlib import Path\nimport json\n",
        "\u{feff}import io\r\nfrom os.path import join\r\n\r\nimport sys\r\n",
        "from os.path import join as path_join\nimport json as js\nimport sys\n",
        "import os.path as p # paths\nfrom\ttyping import  Any\nimport sys#version\n",
    ] {
        assert_eq!(detect(header), ContentType::SourceCode, "{header:?}");
    }
    for text in [
        "from typing import Any\nimport json\n",
        "import users\nimport data\nimport reports\n",
        "from warehouse import all records\nimport json\nimport sys\n",
        "from 4bad import Any\nimport json\nimport sys\n",
        "from a..b import name\nimport re\nimport os\n",
        "  from os import path\nimport sys\nimport json\n",
        "from os import path as # alias\nimport sys\nimport json\n",
        "from os import path as x.y\nimport sys\nimport json\n",
        "from os import path as p more\nimport sys\nimport json\n",
        "import users as csv\nimport data\nimport reports\n",
        "# from os import path\nimport sys\nimport json\n",
        "Notes:\nfrom typing import Any\nfrom pathlib import Path\nimport json\n",
    ] {
        assert_ne!(detect(text), ContentType::SourceCode, "{text:?}");
    }
}

#[test]
fn source_markers_in_fenced_examples_do_not_count() {
    let declarations = "import os\nimport sys\nimport csv\nimport re\nimport json\n";
    for (open, close) in [("```python", "```"), ("  ~~~~python", "   ~~~~~")] {
        let quoted = format!("# Notes\n{open}\n{declarations}{close}\n");
        assert_eq!(detect(&quoted), ContentType::PlainText);
        let module = format!("{quoted}{declarations}");
        assert_eq!(detect(&module), ContentType::SourceCode);
    }
    // A different marker, a shorter run or an indented code line cannot
    // close the sample. An unclosed sample protects the rest of the scan.
    for invalid in ["~~~", "```", "    ````", "```` more"] {
        let quoted = format!("````python\n{invalid}\n{declarations}");
        assert_eq!(detect(&quoted), ContentType::PlainText, "{invalid}");
    }
}

#[test]
fn detects_source_code_on_strong_signals_only() {
    assert_eq!(
        detect("#!/usr/bin/env bash\necho hi"),
        ContentType::SourceCode
    );
    let rust = "use std::fs;\n\
                pub struct Config;\n\
                impl Config {\n\
                fn load() {}\n\
                pub fn save() {}\n\
                use std::io;";
    assert_eq!(detect(rust), ContentType::SourceCode);
    // One keyword in prose is not code.
    assert_eq!(
        detect("please use the new API for this import step"),
        ContentType::PlainText
    );
}

#[test]
fn source_declarations_take_precedence_over_rectangular_commas() {
    let input = (0..100)
        .map(|i| format!("def function_{i:03}(a, b): return a + b\n"))
        .collect::<String>();
    assert_eq!(detect(&input), ContentType::SourceCode);
}

#[test]
fn readable_prose_is_plain_text() {
    assert_eq!(
        detect("压缩按无损、可取回有损、截断三级阶梯递进。检测器必须廉价且确定。"),
        ContentType::PlainText
    );
    assert_eq!(detect("just a short sentence"), ContentType::PlainText);
}

#[test]
fn prose_carrying_build_words_is_not_a_build_log() {
    let mut doc = String::new();
    doc.push_str("Toolchain notes for new contributors.\n\n");
    doc.push_str("We build with gcc on every supported platform. The make: prefix in\n");
    doc.push_str("the transcript below is the recursive build announcing itself.\n\n");
    for i in 0..36 {
        doc.push_str(&format!(
            "Paragraph {i} explains one configuration knob in prose.\n"
        ));
    }
    assert_eq!(detect(&doc), ContentType::PlainText);

    let single = doc.replace("make: ", "recursive ");
    assert_eq!(detect(&single), ContentType::PlainText);
}

#[test]
fn empty_and_binary_are_unknown() {
    assert_eq!(detect(""), ContentType::Unknown);
    assert_eq!(detect("   \n\t  "), ContentType::Unknown);
    let binary = "\u{0}\u{1}\u{2}abc".repeat(50);
    assert_eq!(detect(&binary), ContentType::Unknown);
}

#[test]
fn large_json_beyond_the_scan_window_stays_json() {
    let mut big = String::from("[\n");
    while big.len() <= MAX_SCAN_BYTES {
        big.push_str("  {\"id\": 1, \"state\": \"open\"},\n");
    }
    big.push_str("  {\"id\": 2}\n]");
    assert_eq!(detect(&big), ContentType::Json);
}

#[test]
fn whitespace_padding_beyond_the_tail_window_is_not_json() {
    let padded = format!("{{\"k\": 1}}{}", " ".repeat(MAX_SCAN_BYTES + 1));
    assert_ne!(detect(&padded), ContentType::Json);
}

#[test]
fn timestamped_logs_are_not_search_results() {
    let log = "12:30:00 starting worker\n12:30:01 ready\n12:30:05 done";
    assert_ne!(detect(log), ContentType::SearchResults);
}

#[test]
fn detection_is_deterministic_and_bounded() {
    let large = "some plain prose line about nothing in particular\n".repeat(100_000);
    let first = detect(&large);
    assert_eq!(first, detect(&large));
    assert_eq!(first, ContentType::PlainText);
}

#[test]
fn detects_plain_path_lists_without_misclassifying_numbers_or_mixed_output() {
    for prefix in [
        "/workspace/project with spaces/",
        "./project/",
        "../project/",
        "src/",
    ] {
        let paths: String = (0..10).map(|i| format!("{prefix}file {i}.rs\n")).collect();
        assert_eq!(detect(&paths), ContentType::SearchResults);
        assert_ne!(
            detect(&format!("{paths}---\n755 uploads/\n")),
            ContentType::SearchResults
        );
    }
    assert_ne!(detect("60\n"), ContentType::SearchResults);
    assert_ne!(
        detect("https://example.com/a\nhttps://example.com/b\nhttps://example.com/c\n"),
        ContentType::SearchResults
    );
    assert_ne!(
        detect("// comment /a\n// comment /b\n// comment /c\n"),
        ContentType::SearchResults
    );
    assert_eq!(
        detect("src/a.rs,1\nsrc/b.rs,2\nsrc/c.rs,3\n"),
        ContentType::Tabular
    );
}

#[test]
fn path_list_detection_only_probes_complete_records_at_the_byte_limit() {
    for (ending, boundary, remaining) in [
        ("\n", " ", "file.json\n"),
        ("\r\n", "\r", "\n"),
        ("\n", "", "中文/file.json\n"),
    ] {
        let head = format!("/workspace/project with spaces/中文/file.json{ending}").repeat(60);
        let prefix = "/workspace/";
        // Put a space, the CR of CRLF, or the first byte of a Unicode scalar
        // exactly at the byte limit without changing any full path record.
        let padding = MAX_SCAN_BYTES - head.len() - prefix.len() - 1;
        let input = format!(
            "{head}{prefix}{}{boundary}{remaining}{head}",
            "a".repeat(padding)
        );
        assert!(input.len() > MAX_SCAN_BYTES);
        assert_eq!(
            detect(&input),
            ContentType::SearchResults,
            "{ending:?} {boundary:?}"
        );
    }
}

#[test]
fn wire_values_are_stable_and_unique() {
    let all = [
        (ContentType::Json, "json"),
        (ContentType::SearchResults, "search_results"),
        (ContentType::BuildLog, "build_log"),
        (ContentType::StackTrace, "stack_trace"),
        (ContentType::Diff, "diff"),
        (ContentType::Html, "html"),
        (ContentType::Tabular, "tabular"),
        (ContentType::SourceCode, "source_code"),
        (ContentType::PlainText, "plain_text"),
        (ContentType::Unknown, "unknown"),
    ];
    for (ty, wire) in all {
        assert_eq!(ty.wire_str(), wire);
    }
    let mut wires: Vec<&str> = all.iter().map(|(ty, _)| ty.wire_str()).collect();
    wires.sort_unstable();
    wires.dedup();
    assert_eq!(wires.len(), all.len());
}

#[test]
fn detects_maven_with_and_without_downloads() {
    for content in [
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/maven/jsoup_batch.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/maven/commons_warm.txt"
        ),
    ] {
        assert_eq!(detect(content), ContentType::BuildLog);
    }
}

#[test]
fn detects_gradle_cold_and_incremental_logs() {
    for content in [
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/gradle/caffeine_cold.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/gradle/resilience4j_incremental.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/gradle/mockito_cold_excerpt.txt"
        ),
    ] {
        assert_eq!(detect(content), ContentType::BuildLog);
    }
}

#[test]
fn isolated_gradle_markers_and_quoted_examples_do_not_override_enclosing_documents() {
    let tasks = (0..12)
        .map(|i| format!("> Task :mod-{i}:compileJava UP-TO-DATE\n"))
        .collect::<String>();
    let valid_log = format!("{tasks}BUILD SUCCESSFUL in 2s\n12 actionable tasks: 12 up-to-date\n");
    for (before, after, expected) in [
        ("Build excerpt:\n".to_owned(), "", ContentType::PlainText),
        (
            "+ /usr/bin/cat README.md\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "WARNING: Quoted Gradle log below:\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "# Gradle example\n```text\n".to_owned(),
            "```\n",
            ContentType::PlainText,
        ),
        ("~~~text\n".to_owned(), "~~~\n", ContentType::PlainText),
        (
            format!("name,count\n{}", "sample,42\n".repeat(400)),
            "",
            ContentType::Tabular,
        ),
        (
            "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n".to_owned(),
            "",
            ContentType::SourceCode,
        ),
    ] {
        assert_eq!(detect(&format!("{before}{valid_log}{after}")), expected);
    }
    for isolated in [
        "> Task :app:compileJava\n",
        "> Configure project :\nBuilding version '1.0'\n",
        "BUILD SUCCESSFUL in 1s\n",
    ] {
        assert_eq!(detect(isolated), ContentType::PlainText, "{isolated:?}");
    }
}

#[test]
fn detects_serial_parallel_and_failure_ctest_logs() {
    for content in [
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/ctest/brotli_serial.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/ctest/brotli_parallel.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/ctest/libgit2_offline_failure.txt"
        ),
    ] {
        assert_eq!(detect(content), ContentType::BuildLog);
    }
}

#[test]
fn isolated_ctest_markers_and_quoted_examples_do_not_override_enclosing_documents() {
    let valid_log = concat!(
        "Test project /work/build\n",
        "      Start  1: suite/a\n",
        " 1/2 Test  #1: suite/a ..........................   Passed    0.01 sec\n",
        "      Start  2: suite/b\n",
        " 2/2 Test  #2: suite/b ..........................   Passed    0.01 sec\n",
        "\n",
        "100% tests passed, 0 tests failed out of 2\n",
    );
    for (before, after, expected) in [
        (
            "CTest output example:\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "+ /usr/bin/cat ctest.log\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "# CTest example\n```text\n".to_owned(),
            "```\n",
            ContentType::PlainText,
        ),
        ("~~~text\n".to_owned(), "~~~\n", ContentType::PlainText),
        (
            format!("name,count\n{}", "sample,42\n".repeat(400)),
            "",
            ContentType::Tabular,
        ),
        (
            "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n".to_owned(),
            "",
            ContentType::SourceCode,
        ),
    ] {
        assert_eq!(detect(&format!("{before}{valid_log}{after}")), expected);
    }
    for isolated in [
        "Test project /work/build\n",
        "      Start  1: suite/a\n",
        "100% tests passed, 0 tests failed out of 1\n",
    ] {
        assert_eq!(detect(isolated), ContentType::PlainText, "{isolated:?}");
    }
}

#[test]
fn detects_ninja_and_cmake_make_build_logs_and_isolates_quotes() {
    for content in [
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_ninja_cold.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_make_cold.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/fmt_ninja_cold.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/fmt_make_incremental.txt"
        ),
    ] {
        assert_eq!(detect(content), ContentType::BuildLog);
    }

    let valid_log = concat!(
        "[1/3] Building CXX object CMakeFiles/app.dir/a.cpp.o\n",
        "[2/3] Building CXX object CMakeFiles/app.dir/b.cpp.o\n",
        "[3/3] Linking CXX executable app\n",
    );
    for (before, after, expected) in [
        (
            "Ninja build example:\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "+ /usr/bin/cat ninja.log\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "# Build example\n```text\n".to_owned(),
            "```\n",
            ContentType::PlainText,
        ),
        ("~~~text\n".to_owned(), "~~~\n", ContentType::PlainText),
        (
            format!("name,count\n{}", "sample,42\n".repeat(400)),
            "",
            ContentType::Tabular,
        ),
        (
            "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n".to_owned(),
            "",
            ContentType::SourceCode,
        ),
    ] {
        assert_eq!(detect(&format!("{before}{valid_log}{after}")), expected);
    }
    for isolated in [
        "[1/1] Building CXX object CMakeFiles/app.dir/a.cpp.o\n",
        "[100%] Built target app\n",
        "[1/2] Check configuration\n[2/2] Done\n",
    ] {
        assert_eq!(detect(isolated), ContentType::PlainText, "{isolated:?}");
    }
}

#[test]
fn detects_cc_compile_logs_and_isolates_quotes() {
    for content in [
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_make_verbose.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_ninja_verbose.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/fmt_ninja_verbose.txt"
        ),
        include_str!(
            "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/zstd_make_lib_v1_gcc.txt"
        ),
    ] {
        assert_eq!(detect(content), ContentType::BuildLog);
    }

    let valid_log = concat!(
        "[1/2] /usr/bin/cc -O3 -MD -MT CMakeFiles/app.dir/a.c.o -MF CMakeFiles/app.dir/a.c.o.d -o CMakeFiles/app.dir/a.c.o -c /work/src/a.c\n",
        "[2/2] /usr/bin/cc -O3 -MD -MT CMakeFiles/app.dir/b.c.o -MF CMakeFiles/app.dir/b.c.o.d -o CMakeFiles/app.dir/b.c.o -c /work/src/b.c\n",
    );
    for (before, after, expected) in [
        (
            "Verbose compiler output:\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "+ /usr/bin/cat build.log\n".to_owned(),
            "",
            ContentType::PlainText,
        ),
        (
            "# Build example\n```text\n".to_owned(),
            "```\n",
            ContentType::PlainText,
        ),
        ("~~~text\n".to_owned(), "~~~\n", ContentType::PlainText),
        (
            format!("name,count\n{}", "sample,42\n".repeat(400)),
            "",
            ContentType::Tabular,
        ),
        (
            "use std::io;\nuse std::fmt;\nuse std::fs;\nuse std::env;\nfn main() {}\n".to_owned(),
            "",
            ContentType::SourceCode,
        ),
    ] {
        assert_eq!(detect(&format!("{before}{valid_log}{after}")), expected);
    }
    for isolated in [
        "[1/1] /usr/bin/cc -O3 -MD -c /work/src/a.c -o a.o\n",
        &valid_log.replace('\n', "\r\n"),
    ] {
        assert_eq!(detect(isolated), ContentType::PlainText, "{isolated:?}");
    }
}

// ---- Browser accessibility snapshots ----

const PW_SNAPSHOT: &str = "### Page\n- Page URL: https://example.com/\n- Page Title: Example\n### Snapshot\n```yaml\n- generic [ref=e1]:\n  - link \"Home\" [ref=e2] [cursor=pointer]:\n    - /url: https://example.com/\n  - button \"Go\" [ref=e3]\n```";

const CDT_SNAPSHOT: &str = "## Latest page snapshot\nuid=1_0 RootWebArea \"Example\" url=\"https://example.com/\"\n  uid=1_1 link \"Home\" url=\"https://example.com/\"\n  uid=1_2 button \"Go\" focusable\n  uid=1_6 \" | \"";

#[test]
fn detects_browser_snapshots_in_both_subformats() {
    assert_eq!(detect(PW_SNAPSHOT), ContentType::BrowserSnapshot);
    assert_eq!(detect(CDT_SNAPSHOT), ContentType::BrowserSnapshot);
    let bare_pw = "- generic [ref=e1]:\n  - link \"Home\" [ref=e2] [cursor=pointer]:\n    - /url: https://example.com/\n  - button \"Go\" [ref=e3]\n";
    assert_eq!(detect(bare_pw), ContentType::BrowserSnapshot);
    let bare_cdt =
        "uid=1_0 RootWebArea \"x\"\nuid=1_1 link \"a\"\nuid=1_2 link \"b\"\nuid=1_3 \" | \"";
    assert_eq!(detect(bare_cdt), ContentType::BrowserSnapshot);
}

#[test]
fn detects_cdt_action_responses_with_snapshot_attached() {
    let input = format!(
        "Successfully clicked on the element\nPage navigated to https://example.com/next.\n{CDT_SNAPSHOT}"
    );
    assert_eq!(detect(&input), ContentType::BrowserSnapshot);
}

#[test]
fn detects_pw_snapshots_after_action_preambles() {
    // Playwright's response builder can emit `### Open tabs` and
    // `### Ran Playwright code` sections before `### Page`/`### Snapshot`, so
    // the first line is not always `### Page`; anchor on the snapshot section.
    let open_tabs =
        format!("### Open tabs\n- tab 0: (current) [Example](https://example.com/)\n{PW_SNAPSHOT}");
    assert_eq!(detect(&open_tabs), ContentType::BrowserSnapshot);
    let ran_code = format!(
        "### Ran Playwright code\n```js\nawait page.getByRole('button').click();\n```\n{PW_SNAPSHOT}"
    );
    assert_eq!(detect(&ran_code), ContentType::BrowserSnapshot);
}

#[test]
fn wrapped_playwright_quoted_in_html_stays_html() {
    let html = format!("<!DOCTYPE html>\n<html><body><pre>\n{PW_SNAPSHOT}\n</pre></body></html>");
    assert_eq!(detect(&html), ContentType::Html);
}

#[test]
fn wrapped_playwright_quoted_in_cargo_test_stays_build_log() {
    let cargo_test = format!(
        "running 1 test\ntest tests::snapshot ... FAILED\n\nfailures:\n\n\
         ---- tests::snapshot stdout ----\n{PW_SNAPSHOT}\n\nfailures:\n    tests::snapshot\n\n\
         test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
    );
    assert_eq!(detect(&cargo_test), ContentType::BuildLog);
}

#[test]
fn wrapped_playwright_markers_in_markdown_stay_plain_text() {
    let markdown = "### Notes\n```yaml\nsection: 2\n```\nSee [ref=section-2].\n### Snapshot\n";
    assert_eq!(detect(markdown), ContentType::PlainText);
    let indented_head = format!("  {PW_SNAPSHOT}");
    assert_eq!(detect(&indented_head), ContentType::PlainText);
}

#[test]
fn wrapped_playwright_requires_a_closed_snapshot_fence_with_an_element_ref() {
    for input in [
        "### Snapshot\nA description of the example.\n```yaml\n- button [ref=e1]\n```",
        "### Snapshot\n\n### Example\n```yaml\n- button [ref=e1]\n```",
        "### Snapshot\nSee the example:\n```yaml\n- button [ref=e1]\n```\n### Snapshot\n```yaml\n- button [ref=e2]\n```",
        "### Page\n  ### Snapshot\n```yaml\n- button [ref=e1]\n```",
        "### Snapshot\n```yaml\n- button [ref=section-2]\n```\n- button [ref=e1]",
        "### Snapshot\n ```yaml\n- button [ref=e1]\n```",
        "### Snapshot\n```yaml \n- button [ref=e1]\n```",
        "### Snapshot\n```yaml\n- button [ref=e1]",
        "### Snapshot\n```yaml\n- button [ref=e1]\n  ```",
        "### Snapshot\r\n```yaml\r\n- button [ref=e1]\r\n```\r\n",
        "### Snapshot\n```yaml\n- button [ref=e1]\n- button [ref=e2]\r\n```",
    ] {
        assert_eq!(detect(input), ContentType::PlainText, "{input:?}");
    }
}

#[test]
fn wrapped_playwright_allows_blank_lines_frame_refs_and_repeated_sections() {
    let snapshot = "### Snapshot\n\n```yaml\n- button [ref=f2e3]\n```";
    for input in [
        snapshot.to_owned(),
        format!("\n \t\n### Snapshot\n\n{snapshot}"),
        format!("### Snapshot\nSnapshot description.\n{snapshot}"),
        format!("### Page\r\n- Page Title: Example\r\n{snapshot}\r\n"),
    ] {
        assert_eq!(detect(&input), ContentType::BrowserSnapshot, "{input:?}");
    }
}

#[test]
fn wrapped_playwright_larger_than_scan_window_stays_browser_snapshot() {
    let mut large = String::from(
        "### Page\n- Page URL: https://example.com/\n### Snapshot\n```yaml\n- generic [ref=e1]:\n",
    );
    let mut i = 2;
    while large.len() <= MAX_SCAN_BYTES + 4096 {
        large.push_str(&format!(
            "  - link \"Item {i} with a longer accessible name to exceed scan window\" [ref=e{i}]\n"
        ));
        i += 1;
    }
    large.push_str("```\n");
    assert!(large.len() > MAX_SCAN_BYTES);
    assert_eq!(detect(&large), ContentType::BrowserSnapshot);
}

#[test]
fn snapshot_quoting_diff_text_stays_a_snapshot() {
    let input = PW_SNAPSHOT.replace(
        "- button \"Go\" [ref=e3]",
        "- paragraph [ref=e3]: diff --git a/x b/x",
    );
    assert_eq!(detect(&input), ContentType::BrowserSnapshot);
}

#[test]
fn echoed_git_diff_with_snapshot_context_stays_diff() {
    // A command preamble bypasses the head-anchored diff guard, and the hunk
    // context carries `### Snapshot`, a YAML fence, and `[ref=]`. The heading
    // is a diff context row (leading space), not a column-0 section heading,
    // so the snapshot detector must decline and leave it on the Diff route.
    let diff = "diff --git a/snapshot.md b/snapshot.md\n--- a/snapshot.md\n+++ b/snapshot.md\n@@ -1,6 +1,6 @@\n ### Page\n ### Snapshot\n ```yaml\n - link \"x\" [ref=e1]\n+- link \"y\" [ref=e2]\n - link \"z\" [ref=e3]\n ```\n";
    let input = format!("$ git diff snapshot.md\n{diff}");
    assert_eq!(detect(&input), ContentType::Diff);
    assert_eq!(detect(diff), ContentType::Diff);
}

#[test]
fn diffs_of_snapshot_files_stay_diffs() {
    let diff = "diff --git a/snap.yml b/snap.yml\n--- a/snap.yml\n+++ b/snap.yml\n@@ -1,3 +1,3 @@\n - link \"x\" [ref=e1]\n+- link \"y\" [ref=e2]\n - link \"z\" [ref=e3]\n";
    assert_eq!(detect(diff), ContentType::Diff);
    let preamble = format!("$ git diff snap.yml\n{diff}");
    assert_eq!(detect(&preamble), ContentType::Diff);
    let cdt_diff = "diff --git a/snap.txt b/snap.txt\n--- a/snap.txt\n+++ b/snap.txt\n@@ -1,3 +1,3 @@\n uid=1_1 link \"x\"\n+uid=1_2 link \"y\"\n uid=1_3 link \"z\"\n";
    assert_eq!(detect(cdt_diff), ContentType::Diff);
}

#[test]
fn ci_logs_and_prose_mentioning_refs_do_not_become_snapshots() {
    let ci =
        "running 3 tests\ntest tests::a PASSED\ntest tests::b PASSED\ntest result: ok. 3 passed\n";
    assert_eq!(detect(ci), ContentType::BuildLog);
    let prose =
        "See [ref=e1] and uid=1_2 in the documentation for details.\nThey are not snapshots.\n";
    assert_eq!(detect(prose), ContentType::PlainText);
}

#[test]
fn detects_playwright_browser_find_results_and_guards_false_positives() {
    let find_result = "### Result\n- link \"Story 1\" [ref=e10] [cursor=pointer]:\n  - /url: https://example.com/1\n----\n- link \"Story 2\" [ref=e11] [cursor=pointer]:\n  - /url: https://example.com/2\n----\n- link \"Story 3\" [ref=e12] [cursor=pointer]:\n  - /url: https://example.com/3";
    assert_eq!(detect(find_result), ContentType::BrowserSnapshot);
    let two_match_find =
        "### Result\n- link \"Only one\" [ref=e1]\n----\n- link \"Only two\" [ref=e2]";
    assert_eq!(detect(two_match_find), ContentType::BrowserSnapshot);
    let with_preamble_and_bom = format!(
        "\u{feff}### Page\n- Page URL: https://example.com/\n{find_result}\n### Events\n- ready"
    );
    assert_eq!(detect(&with_preamble_and_bom), ContentType::BrowserSnapshot);

    let upstream_find = "### Result\nFound 2 matches for \"example\":\n\n- link \"Story 1\" [ref=e10]\n----\n- link \"Story 2\" [ref=e11]";
    assert_eq!(detect(upstream_find), ContentType::BrowserSnapshot);

    let crlf_header_blanks = upstream_find
        .replacen("### Result\n", "### Result\n\r\n", 1)
        .replacen(":\n\n", ":\n\r\n", 1);
    assert_eq!(detect(&crlf_header_blanks), ContentType::BrowserSnapshot);

    let gap_find = "### Result\nFound 2 matches for \"example\":\n\n- toolbar:\n  ...\n  - link \"Story 1\" [ref=e10]\n----\n- toolbar:\n  ...\n  - link \"Story 2\" [ref=e11]";
    assert_eq!(detect(gap_find), ContentType::BrowserSnapshot);

    let ref_in_name_find = "### Result\nFound 2 matches for \"ref\":\n\n- link \"Sample [ref=e999]\" [ref=e10]\n----\n- link \"Other [ref=e999]\" [ref=e11]";
    assert_eq!(detect(ref_in_name_find), ContentType::BrowserSnapshot);

    let only_literal_ref_in_name =
        "### Result\n- link \"Doc [ref=e1]\"\n----\n- link \"Doc [ref=e2]\"";
    assert_eq!(detect(only_literal_ref_in_name), ContentType::PlainText);

    let folded_heading_in_name = "### Result\n- link \"Title\n  ### Not a real section\n  rest of text\" [ref=e10]\n----\n- link \"Story 2\" [ref=e11]";
    assert_eq!(detect(folded_heading_in_name), ContentType::BrowserSnapshot);

    let duplicate_ref_only = "### Result\n- link \"Same\" [ref=e1]\n----\n- link \"Same\" [ref=e1]";
    assert_eq!(detect(duplicate_ref_only), ContentType::PlainText);

    let crlf_find =
        "### Result\r\n- link \"Story 1\" [ref=e10]\r\n----\r\n- link \"Story 2\" [ref=e11]";
    assert_eq!(detect(crlf_find), ContentType::PlainText);

    let prose_result = "### Result\nMatching [ref=e1] [ref=e2] [ref=e3] failed.\n----\nSee docs.";
    assert_eq!(detect(prose_result), ContentType::PlainText);

    let json_result = "### Result\n[\"alpha\", \"beta\"]";
    assert_eq!(detect(json_result), ContentType::PlainText);

    let diff_result = "$ git diff result.md\ndiff --git a/result.md b/result.md\n--- a/result.md\n+++ b/result.md\n@@ -1,5 +1,5 @@\n ### Result\n - link \"A\" [ref=e1]\n ----\n+- link \"B\" [ref=e2]\n - link \"C\" [ref=e3]\n";
    assert_eq!(detect(diff_result), ContentType::Diff);

    let html_quoting_find =
        format!("<!DOCTYPE html><html><body><pre>\n{find_result}\n</pre></body></html>");
    assert_eq!(detect(&html_quoting_find), ContentType::Html);

    let log_quoting_find = format!(
        "$ cargo test\nrunning 2 tests\ntest case_a ... FAILED\n\nfailures:\n---- case_a stdout ----\n{find_result}\n\ntest result: FAILED. 1 passed; 1 failed; 0 ignored\n"
    );
    assert_eq!(detect(&log_quoting_find), ContentType::BuildLog);
}

#[test]
fn detects_english_git_status_and_preserves_precedence_and_false_positive_guards() {
    let standard = "On branch main\nYour branch is up to date with 'origin/main'.\n\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n\tmodified:   src/lib.rs\n";
    assert_eq!(detect(standard), ContentType::VcsStatus);

    let trimmed = standard.trim_end();
    assert_eq!(detect(trimmed), ContentType::VcsStatus);

    let colored = "\x1b[31mHEAD detached at \x1b[mb1cc644\nnothing to commit, working tree clean";
    assert_eq!(detect(colored), ContentType::VcsStatus);

    let detached_from =
        "HEAD detached from b1cc644\nChanges to be committed:\n\tmodified:   a.rs\n";
    assert_eq!(detect(detached_from), ContentType::VcsStatus);

    let no_branch = "Not currently on any branch.\nnothing to commit, working tree clean\n";
    assert_eq!(detect(no_branch), ContentType::VcsStatus);

    let interactive_rebase = "\x1b[31minteractive rebase in progress; onto \x1b[m97a2b9c\nLast command done (1 command done):\n   pick b1cc644 # feat\n";
    assert_eq!(detect(interactive_rebase), ContentType::VcsStatus);

    let apply_rebase =
        "rebase in progress; onto 53f1ed0\nYou are currently rebasing branch 'rb2' on '53f1ed0'.\n";
    assert_eq!(detect(apply_rebase), ContentType::VcsStatus);

    // Diff precedence: `git status -v` and diffs quoting `On branch main` stay Diff.
    let status_verbose = "On branch main\nChanges to be committed:\n\tmodified:   a.rs\n\ndiff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+new\n";
    assert_eq!(detect(status_verbose), ContentType::Diff);

    // BrowserSnapshot precedence: snapshots showing terminal output stay BrowserSnapshot.
    let snapshot_with_status = "### Page\n- Page URL: https://example.com/\n### Snapshot\n```yaml\n- code [ref=e1]: \"On branch main\"\n- code [ref=e2]: \"Changes to be committed:\"\n- code [ref=e3]: \"modified: a.rs\"\n```";
    assert_eq!(detect(snapshot_with_status), ContentType::BrowserSnapshot);

    // Reject single-line prose, `--short`/`--porcelain`, and non-English locales.
    assert_eq!(
        detect("On branch main, we decided to deploy after lunch.\nChanges to be committed:\n"),
        ContentType::PlainText
    );
    assert_eq!(detect("On branch main\n"), ContentType::PlainText);
    assert_eq!(
        detect("## main...origin/main\n M src/lib.rs\n?? untracked.txt\n"),
        ContentType::PlainText
    );
    assert_eq!(
        detect("位于分支 main\n您的分支与上游分支 'origin/main' 一致。\n"),
        ContentType::PlainText
    );

    // Compound `git status && cargo check` (even with >200 status lines) must
    // not be preempted as VcsStatus so BuildLog still claims it.
    let mut compound_build = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..220 {
        compound_build.push_str(&format!("\tmodified:   src/mod_{i:03}.rs\n"));
    }
    compound_build.push_str(
        "\n   Compiling demo v0.1.0 (/work/demo)\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.42s\n",
    );
    assert_eq!(detect(&compound_build), ContentType::BuildLog);

    // Pure `git status` exceeding the 64 KiB scan prefix still detects as VcsStatus.
    let mut huge_status = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..1600 {
        huge_status.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    assert!(huge_status.len() > MAX_SCAN_BYTES);
    assert_eq!(detect(&huge_status), ContentType::VcsStatus);

    // >64 KiB status prefix followed by build output must fall through to BuildLog.
    let huge_compound = format!(
        "{huge_status}\n   Compiling demo v0.1.0 (/work/demo)\nerror[E0308]: mismatched types\n  --> src/main.rs:12:5\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.42s\n"
    );
    assert_eq!(detect(&huge_compound), ContentType::BuildLog);

    // >64 KiB staged status followed by tab-indented build lines must not be
    // accepted as raw status entries; BuildLog retains ownership.
    let mut huge_tab_compound = String::from(
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n",
    );
    for i in 0..1700 {
        huge_tab_compound.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    for i in 0..200 {
        huge_tab_compound.push_str(&format!(
            "\tCompiling dep_{i:04} v0.1.0 (/work/dep_{i:04})\n"
        ));
    }
    assert_eq!(detect(&huge_tab_compound), ContentType::BuildLog);

    // >64 KiB status + non-status middle + >64 KiB status tail must never be
    // claimed as VcsStatus.
    let huge_middle_compound = format!(
        "{huge_status}\n   Compiling demo v0.1.0 (/work/demo)\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.42s\n\n{huge_status}"
    );
    assert_eq!(detect(&huge_middle_compound), ContentType::PlainText);

    // >1 MiB pure git status stays bounded and falls through to PlainText.
    let mut over_1mib = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..17_000 {
        over_1mib.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:05}.rs\n"
        ));
    }
    assert!(over_1mib.len() > 1024 * 1024);
    assert_eq!(detect(&over_1mib), ContentType::PlainText);
}

#[test]
fn detects_vcs_log_and_defers_diffs_and_compound_outputs() {
    let log = concat!(
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22 (HEAD -> main)\n",
        "Author: Alice <alice@example.com>\n",
        "Date:   Tue Dec 8 14:51:40 2026 +0800\n",
        "\n",
        "    fix(tokenless): compact git log cleanly\n",
        "\n",
        " src/lib.rs | 12 ++++++------\n",
        " 1 file changed, 6 insertions(+), 6 deletions(-)\n"
    );
    assert_eq!(detect(log), ContentType::VcsLog);
    assert_eq!(detect(&format!("\u{feff}{log}")), ContentType::VcsLog);

    // `git log -p` / `git show` with a patch must remain Diff.
    let log_with_patch = format!(
        "{log}\ndiff --git a/src/lib.rs b/src/lib.rs\nindex 111..222 100644\n--- a/src/lib.rs\n+++ b/src/lib.rs\n@@ -1 +1 @@\n-old\n+new\n"
    );
    assert_eq!(detect(&log_with_patch), ContentType::Diff);

    // Compound `git log && cargo build` falls through to BuildLog.
    let compound = format!(
        "{log}\n   Compiling demo v0.1.0 (/work/demo)\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.42s\n"
    );
    assert_eq!(detect(&compound), ContentType::BuildLog);

    // `--graph` and `--name-only` stay PlainText.
    assert_eq!(
        detect(
            "* commit 640d226c932ccd7921788bfa59a698e9b1687a22\n| Author: Alice <a@b.c>\n| Date:   Tue Dec 8 14:51:40 2026 +0800\n|\n|     subject\n"
        ),
        ContentType::PlainText
    );
    assert_eq!(
        detect(
            "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\nsrc/lib.rs\n"
        ),
        ContentType::PlainText
    );
}
