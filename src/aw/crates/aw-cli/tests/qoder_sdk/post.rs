//! Ordinary resident Post admission and publication failure regression.

use super::*;
use aw_service::Operation;
use std::time::Instant;

fn post_config(f: &Fixture) -> Value {
    let mut document = setup(f);
    let source = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/qoder_sdk");
    fs::copy(source.join("post-synthetic.mjs"), f.root.join("app.mjs")).unwrap();
    document["spec"]["providers"]["policy"]["transport"]["argv"] =
        json!([f.python, source.join("post-policy.py")]);
    document["spec"]["events"]["tool.before"]["steps"][0]["effects"] = json!(["observe"]);
    document["spec"]["events"]["tool.after"]["steps"][0]["operation"] = json!("check");
    document
}

#[test]
fn strict_post_failures_close_the_query_and_report_continues() {
    for action in ["withhold_result", "report"] {
        let f = Fixture::new();
        let mut document = post_config(&f);
        document["spec"]["events"]["tool.after"]["steps"][0]["on_error"] = json!(action);
        let service = Service::start(&f, &document);
        let mut command = launch(&f);
        command
            .env("QODER_TEST_ROOT", &f.root)
            .env("QODER_POST_CASE", "failure");
        assert_eq!(
            f.successful(command)["withheld"],
            action == "withhold_result"
        );
        assert!(f.root.join("executed").exists());
        service.released(&f);
    }
}

#[test]
fn clipped_bash_failure_only_fails_the_selected_replacement() {
    for tool in ["bash", "file_read"] {
        let f = Fixture::new();
        let mut document = post_config(&f);
        let steps = document["spec"]["events"]["tool.after"]["steps"]
            .as_array_mut()
            .unwrap();
        steps.push(json!({
            "id":"mask","provider":"policy","operation":"check","effects":["observe","replace_result"],
            "match":{"tools":[tool]},"on_error":"withhold_result"
        }));
        let service = Service::start(&f, &document);
        let mut command = launch(&f);
        command
            .env("QODER_TEST_ROOT", &f.root)
            .env("QODER_POST_CASE", "pass")
            .env("QODER_FAILURE", "1")
            .env(
                "QODER_FAILURE_TEXT",
                format!("Exit code 7\n{}[truncated]", "a".repeat(9988)),
            );
        assert_eq!(f.successful(command)["withheld"], tool == "bash");
        let recent = service
            .client
            .call(
                Operation::RecentExecutions,
                Instant::now() + support::TIMEOUT,
            )
            .unwrap();
        let calls = &recent["items"];
        assert_eq!(calls[1]["step_id"], "record");
        assert_eq!(calls[1]["status"], "ok");
        assert_eq!(calls[0]["step_id"], "mask");
        if tool == "bash" {
            assert_eq!(calls[0]["failure"], "incomplete_input");
            assert_eq!(calls[0]["failure_action"], "withhold_result");
        } else {
            assert_eq!(calls[0]["kind"], "skipped");
        }
        service.released(&f);
    }
}

#[test]
fn strict_post_joins_original_callbacks_and_preserves_native_results() {
    let f = Fixture::new();
    let mut command = Command::new("node");
    command
        .current_dir(&f.root)
        .args(["--test", "--test-reporter=tap"])
        .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/qoder_sdk/post.test.mjs"));
    let output = f.run(command);
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("# pass 12"));
}
