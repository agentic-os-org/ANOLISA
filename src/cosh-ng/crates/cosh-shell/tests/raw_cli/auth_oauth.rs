use super::*;

const CORE: &str = r#"#!/usr/bin/env python3
import json, os, sys, time
def send(value):
    print(json.dumps(value), flush=True)
def record(value):
    with open(os.environ['OAUTH_TEST_LOG'], 'a') as log:
        log.write(json.dumps(value) + '\n')
if '--oauth-login-task' in sys.argv:
    mode = sys.argv[sys.argv.index('--oauth-login-task') + 1]
    attempt = '38eee57d-8c52-4337-bf2d-190d97c5ecde'
    record({'task':'start','mode':mode})
    send({'phase':'waiting'})
    if os.environ.get('OAUTH_TEST_FAILURE'):
        send({'phase':'failed','code':os.environ['OAUTH_TEST_FAILURE']})
        sys.exit(0)
    if os.environ.get('OAUTH_TEST_NO_COMMIT') == '1':
        send({'phase':'failed','code':'Cosh.OAuth.StateUnavailable','commit_not_started':True})
        sys.exit(0)
    if os.environ.get('OAUTH_TEST_CLEANUP') == '1':
        sys.stdin.read()
        record({'task':'eof'})
        time.sleep(0.1)
        record({'task':'reaped'})
        sys.exit(0)
    plan={'writer_pid':os.getpid(),'generation':1,'slot':'candidate-'+attempt,'starting_sha256':'b'*64,'candidate_sha256':'c'*64}
    send({'phase':'saving','plan':plan} if os.environ.get('OAUTH_TEST_COMMIT_PLAN') == '1' else {'phase':'saving'})
    if os.environ.get('OAUTH_TEST_UNKNOWN_SAVE') == '1':
        sys.exit(0)
    send({'phase':'done','generation':1,'domain':'a'*64})
    sys.exit(0)
if '--registry' in sys.argv:
    request=json.loads(sys.stdin.readline())
    if request.get('action') == 'oauth_commit_state':
        record({'resolution':request.get('params')})
        send({'type':'registry_response','request_id':request['request_id'],'success':True,'data':{'outcome':os.environ.get('OAUTH_TEST_COMMIT_OUTCOME','unknown')}})
        sys.exit(0)
    send({'type':'registry_response','request_id':request['request_id'],'success':True,'data':{'templates':[],'saved_providers':[],'effective_auth_required':True,'oauth_source':'not_selected','oauth_login_task_v1':os.environ.get('OAUTH_TEST_TASK')=='1','config_write_guard':'v1','ecs_trial':{'available':False,'active':False,'model':'auto'}}})
    sys.exit(0)
init=json.loads(sys.stdin.readline())
send({'type':'control_response','response':{'subtype':'success','request_id':init['request_id'],'response':{'subtype':'initialize','protocol_version':1,'capabilities':{'can_handle_ecs_trial_v1':True,'oauth_login_task_v1':os.environ.get('OAUTH_TEST_TASK')=='1'}}}})
for line in sys.stdin:
    request=json.loads(line); record(request)
    if request.get('type')=='user':
        ids=['aliyun_oauth_browser','cosh_configure_model'] if os.environ.get('OAUTH_TEST_PICKER')=='1' else ['aliyun_oauth']
        send({'type':'control_request','request_id':'oauth-first-question-fixture','request':{'subtype':'auth_required','reason':'not_configured','providers':[{'id':provider_id,'label':provider_id,'fields':[]} for provider_id in ids]}})
    elif request.get('type')=='control_response':
        if request['response']['response'].get('provider_id')=='cosh_configure_model':
            send({'type':'control_request','request_id':'other-model-config','request':{'subtype':'auth_required','reason':'not_configured','providers':[{'id':'fixture_model','label':'Fixture model','fields':[{'name':'api_key','label':'API Key','secret':True,'required':True}]}]}})
        elif request['response']['response'].get('provider_id')=='fixture_model':
            send({'type':'assistant','message':{'content':[{'type':'text','text':'OTHER_MODEL_ORIGINAL_QUESTION_ANSWER'}]}})
            send({'type':'result','subtype':'success','session_id':'first-question-session','is_error':False})
        if request['response']['response'].get('provider_id')=='aliyun_oauth':
            send({'type':'assistant','message':{'content':[{'type':'text','text':'FIRST_QUESTION_ANSWER'}]}})
            send({'type':'result','subtype':'success','session_id':'first-question-session','is_error':False})
    elif request.get('request',{}).get('subtype')=='interrupt':
        send({'type':'result','subtype':'error','session_id':'first-question-session','is_error':True,'errors':['AuthenticationCancelled']})
"#;

fn run_oauth(envs: &[(&str, &str)], steps: &[(&str, &[u8])]) -> (String, Vec<serde_json::Value>) {
    let directory = tempfile::tempdir().unwrap();
    let home = directory.path();
    fs::write(home.join(".hushlogin"), "").unwrap();
    let core = home.join("oauth-core");
    let log = home.join("oauth.log");
    write_executable(&core, CORE);
    let mut variables = vec![
        ("HOME", home.to_str().unwrap()),
        ("COSH_CORE_PATH", core.to_str().unwrap()),
        ("OAUTH_TEST_LOG", log.to_str().unwrap()),
    ];
    variables.extend_from_slice(envs);
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "cosh-core",
        &[],
        &variables,
        Path::new(env!("CARGO_MANIFEST_DIR")),
        steps,
    );
    let requests = fs::read_to_string(&log)
        .unwrap_or_default()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    (compact_terminal_words(&output), requests)
}

#[test]
fn first_use_oauth_failure_keeps_safe_categories_and_actionable_guidance() {
    for (code, marker) in [
        (
            "Sysom.Identity.SysomNotActivated",
            "Open OS Console to activate SysOM",
        ),
        (
            "Sysom.Identity.PermissionDenied",
            "Check the SysOM service-linked role",
        ),
        ("Cosh.OAuth.PortInUse", "Local callback port is busy"),
        (
            "Cosh.OAuth.SecretStoreUnavailable",
            "System secret storage is unavailable",
        ),
        ("Cosh.OAuth.GenerationChanged", "Sign-in was superseded"),
        ("Cosh.OAuth.Timeout", "Sign-in timed out"),
        ("not-a-safe-code-secret", "Local sign-in did not complete"),
    ] {
        let (output, requests) = run_oauth(
            &[
                ("OAUTH_TEST_PICKER", "1"),
                ("OAUTH_TEST_TASK", "1"),
                ("OAUTH_TEST_FAILURE", code),
            ],
            &[
                ("cosh-osc$", b"?? failure guidance fixture\n"),
                ("Choose AI access", b"\n"),
                (marker, b"\x03"),
                ("Agent cancelled", b""),
            ],
        );
        assert!(output.contains(marker), "{output}");
        assert!(!output.contains("not-a-safe-code-secret"));
        assert!(!output.contains("FIRST_QUESTION_ANSWER"));
        assert_eq!(
            requests
                .iter()
                .filter(|request| request["task"] == "start")
                .count(),
            1
        );
        assert!(!requests
            .iter()
            .any(|request| request["command"]["action"] == "confirm"));
    }
}

#[test]
fn first_use_oauth_cancel_retains_question_with_explicit_agent_retry_instructions() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1"), ("OAUTH_TEST_TASK", "1")],
        &[
            ("cosh-osc$", b"?? retained OAuth question\n"),
            ("Choose AI access", b"\x03"),
            ("Ask it again with ??", b""),
        ],
    );
    assert!(output.contains("The question was not sent"), "{output}");
    assert!(output.contains("retained OAuth question"), "{output}");
    assert!(output.contains("Ask it again with ??"), "{output}");
    assert!(!requests.iter().any(|request| request["task"] == "start"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
    assert!(!output.contains("FIRST_QUESTION_ANSWER"));
}

#[test]
fn first_use_oauth_unknown_commit_only_resolves_the_original_reference_without_replay() {
    for outcome in ["not_committed", "committed", "superseded"] {
        let (output, requests) = run_oauth(
            &[
                ("OAUTH_TEST_PICKER", "1"),
                ("OAUTH_TEST_TASK", "1"),
                ("OAUTH_TEST_UNKNOWN_SAVE", "1"),
                ("OAUTH_TEST_COMMIT_PLAN", "1"),
                ("OAUTH_TEST_COMMIT_OUTCOME", outcome),
            ],
            &[
                ("cosh-osc$", b"/auth\n"),
                ("阿里云账号登录", b"\n"),
                ("Sign-in save result is unknown", b"\x1b"),
                ("cosh-osc$", b"/auth\n"),
                ("Provider Management", b"\x03"),
            ],
        );
        assert!(!output.contains("FIRST_QUESTION_ANSWER"));
        let resolutions: Vec<_> = requests
            .iter()
            .filter_map(|request| request.get("resolution"))
            .collect();
        assert_eq!(resolutions.len(), 1);
        assert_eq!(resolutions[0]["generation"], 1);
        assert_eq!(resolutions[0]["starting_sha256"], "b".repeat(64));
        assert_eq!(
            requests
                .iter()
                .filter(|request| request["task"] == "start")
                .count(),
            1
        );
        assert!(!requests
            .iter()
            .any(|request| request["response"]["response"]["provider_id"] == "aliyun_oauth"));
    }
}

#[test]
fn first_use_oauth_known_precommit_failure_does_not_create_an_unknown_save_gate() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_TASK", "1"), ("OAUTH_TEST_NO_COMMIT", "1")],
        &[
            ("cosh-osc$", b"/auth\n"),
            ("阿里云账号登录", b"\n"),
            ("Local sign-in state could not be read or written", b"\x1b"),
            ("cosh-osc$", b""),
        ],
    );
    assert!(
        !output.contains("Sign-in save result is unknown"),
        "{output}"
    );
    assert!(!requests
        .iter()
        .any(|request| request.get("resolution").is_some()));
    assert!(!requests.iter().any(|request| request["type"] == "user"));
}

#[test]
fn first_use_private_oauth_task_authorizes_once_and_resumes_original_question() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1"), ("OAUTH_TEST_TASK", "1")],
        &[
            ("cosh-osc$", b"?? private OAuth fixture\n"),
            ("Choose AI access", b"\n"),
            ("FIRST_QUESTION_ANSWER", b""),
        ],
    );
    assert!(!output.contains("Confirm Alibaba Cloud account"));
    assert!(output.contains("browser-authorized account"));
    assert!(!output.contains("Another browser"));
    assert!(!output.contains("38eee57d"));
    let task_starts: Vec<_> = requests
        .iter()
        .filter(|request| request["task"] == "start")
        .collect();
    assert_eq!(task_starts.len(), 1);
    assert_eq!(task_starts[0]["mode"], "browser");
    let decisions: Vec<_> = requests
        .iter()
        .filter(|request| request["task"] == "command")
        .collect();
    assert!(decisions.is_empty());
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
    let completions: Vec<_> = requests
        .iter()
        .filter(|request| request["response"]["response"]["provider_id"] == "aliyun_oauth")
        .collect();
    assert_eq!(completions.len(), 1);
    assert_eq!(
        completions[0]["response"]["response"]["values"]["oauth_generation"],
        "1"
    );
    assert_eq!(
        completions[0]["response"]["request_id"],
        "oauth-first-question-fixture"
    );
}

#[test]
fn first_use_private_oauth_task_any_account_completes_without_prompt() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1"), ("OAUTH_TEST_TASK", "1")],
        &[
            ("cosh-osc$", b"?? matched account fixture\n"),
            ("Choose AI access", b"\n"),
            ("FIRST_QUESTION_ANSWER", b""),
        ],
    );
    assert!(!output.contains("Confirm Alibaba Cloud account"));
    assert!(requests.iter().any(|request| request["mode"] == "browser"));
    assert!(!requests.iter().any(|request| request["task"] == "command"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["response"]["response"]["provider_id"] == "aliyun_oauth")
            .count(),
        1
    );
}

#[test]
fn first_use_private_oauth_task_unknown_commit_cancels_without_retry() {
    let (output, requests) = run_oauth(
        &[
            ("OAUTH_TEST_PICKER", "1"),
            ("OAUTH_TEST_TASK", "1"),
            ("OAUTH_TEST_UNKNOWN_SAVE", "1"),
        ],
        &[
            ("cosh-osc$", b"?? unknown commit fixture\n"),
            ("Choose AI access", b"\n"),
            ("Sign-in save result is unknown", b"\x1b"),
            ("Agent cancelled", b""),
        ],
    );
    assert!(!output.contains("FIRST_QUESTION_ANSWER"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["task"] == "start")
            .count(),
        1
    );
    assert!(!requests
        .iter()
        .any(|request| { request["response"]["response"]["provider_id"] == "aliyun_oauth" }));
}

#[test]
fn first_use_private_oauth_task_reselection_waits_for_cleanup() {
    let (_, requests) = run_oauth(
        &[
            ("OAUTH_TEST_PICKER", "1"),
            ("OAUTH_TEST_TASK", "1"),
            ("OAUTH_TEST_CLEANUP", "1"),
        ],
        &[
            ("cosh-osc$", b"?? cleanup fixture\n"),
            ("Choose AI access", b"\n"),
            ("Browser launch requested", b"\x1b"),
            ("Agent cancelled", b""),
        ],
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["task"] == "start")
            .count(),
        1
    );
    assert!(requests.iter().any(|request| request["task"] == "reaped"));
    assert!(!requests.iter().any(|request| {
        request["command"]["action"] == "confirm"
            || request["response"]["response"]["provider_id"] == "aliyun_oauth"
    }));
}

#[test]
fn management_private_oauth_task_authorizes_without_sending_a_question() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_TASK", "1")],
        &[
            ("cosh-osc$", b"/auth\n"),
            ("阿里云账号登录", b"\n"),
            ("Alibaba Cloud sign-in saved.", b""),
        ],
    );
    assert!(!output.contains("send the question"));
    assert!(!output.contains("Confirm Alibaba Cloud account"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["task"] == "start")
            .count(),
        1
    );
    assert!(requests.iter().any(|request| request["mode"] == "browser"));
    assert!(!requests.iter().any(|request| request["type"] == "user"));
    assert!(!requests
        .iter()
        .any(|request| request["response"]["response"]["provider_id"] == "aliyun_oauth"));
}

#[test]
#[cfg(target_os = "macos")]
fn first_question_plain_chinese_on_zsh_does_not_require_agent_prefix() {
    let (output, requests) = run_oauth(
        &[
            ("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            ("COSH_SHELL_RAW_SHELL", "zsh"),
            ("OAUTH_TEST_PICKER", "1"),
        ],
        &[
            ("cosh-osc$", "你能干什么\n".as_bytes()),
            ("Choose AI access", b"\x03"),
            ("Agent cancelled", b""),
        ],
    );
    assert!(!output.contains("command not found"), "{output}");
    let users: Vec<_> = requests
        .iter()
        .filter(|request| request["type"] == "user")
        .collect();
    assert_eq!(users.len(), 1);
    assert!(users[0].to_string().contains("你能干什么"));
}

#[test]
fn first_use_picker_does_not_start_browser_before_selection() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1")],
        &[
            ("cosh-osc$", "?? 你好\n".as_bytes()),
            ("Choose AI access", b"\x03"),
            ("Agent cancelled", b""),
        ],
    );
    assert!(
        output.contains("Default browser")
            && !output.contains("Another browser")
            && output.contains("Configure another model"),
        "{output}"
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
    assert!(!requests
        .iter()
        .any(|request| request["response"]["response"]["provider_id"] == "aliyun_oauth"));
}

#[test]
fn remote_first_use_cancels_without_authorizing_or_sending() {
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1"), ("SSH_CONNECTION", "fixture")],
        &[
            ("cosh-osc$", b"?? remote first-use fixture\n"),
            ("Choose AI access", b"\x1b[D\n"),
            ("No browser opened", b"\x1b"),
            (
                "Agent cancelled",
                b"printf 'OAUTH_%s\\n' NATIVE_INPUT_RESTORED\n",
            ),
            ("OAUTH_NATIVE_INPUT_RESTORED", b""),
        ],
    );
    assert!(
        output.contains("> [1] Alibaba Cloud · Default browser"),
        "{output}"
    );
    assert!(
        output.contains("your question was") && output.contains("not sent."),
        "{output}"
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
    assert!(!requests
        .iter()
        .any(|request| request["type"] == "control_response"));
}

#[test]
fn first_use_configure_model_continues_original_question_once() {
    let select_model: &[u8] = if cfg!(any(target_os = "linux", target_os = "macos")) {
        b"\x1b[C\n"
    } else {
        b"\n"
    };
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1")],
        &[
            ("cosh-osc$", "?? 你好\n".as_bytes()),
            ("Choose AI access", select_model),
            ("Fixture model", b"\n"),
            ("Enter API Key", b"synthetic-key\n"),
            ("OTHER_MODEL_ORIGINAL_QUESTION_ANSWER", b""),
        ],
    );
    assert!(output.contains("OTHER_MODEL_ORIGINAL_QUESTION_ANSWER"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
    assert_eq!(
        requests
            .iter()
            .filter(
                |request| request["response"]["response"]["provider_id"] == "cosh_configure_model"
            )
            .count(),
        1
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["response"]["response"]["provider_id"] == "fixture_model")
            .count(),
        1
    );
}

#[test]
fn first_use_capability_notice_rearms_choice_and_allows_other_model() {
    let select_browser: &[u8] = b"\n";
    let notice = if cfg!(any(target_os = "linux", target_os = "macos")) {
        "Browser login is not available in this entry"
    } else {
        "Browser login is unavailable here"
    };
    let (output, requests) = run_oauth(
        &[("OAUTH_TEST_PICKER", "1")],
        &[
            ("cosh-osc$", "?? 你好\n".as_bytes()),
            ("Choose AI access", select_browser),
            (notice, b"\x1b[C\n"),
            ("Fixture model", b"\n"),
            ("Enter API Key", b"synthetic-key\n"),
            ("OTHER_MODEL_ORIGINAL_QUESTION_ANSWER", b""),
        ],
    );
    assert!(output.contains("OTHER_MODEL_ORIGINAL_QUESTION_ANSWER"));
    assert_eq!(
        requests
            .iter()
            .filter(|request| request["type"] == "user")
            .count(),
        1
    );
}
