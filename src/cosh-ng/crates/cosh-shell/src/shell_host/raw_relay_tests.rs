use super::input_events::latest_capture_submission_generation;
use super::*;
use crate::raw_input::UserPtyInputGeneration;

const TEST_MARKER_TOKEN: &str = "test-marker-token";

#[test]
fn relay_wake_bytes_are_coalesced_and_fully_drained() {
    let (master, _master_writer) = nix::unistd::pipe().expect("master pipe");
    let (mut wake_reader, mut wake_writer) = UnixStream::pair().expect("wake pair");
    let (mut resize_reader, _resize_writer) = UnixStream::pair().expect("resize pair");
    wake_reader.set_nonblocking(true).expect("nonblocking wake");
    resize_reader
        .set_nonblocking(true)
        .expect("nonblocking resize");
    wake_writer
        .set_nonblocking(true)
        .expect("nonblocking writer");
    wake_writer.write_all(&[1; 128]).expect("queue wakes");

    let activity = wait_for_relay_activity(
        master.as_raw_fd(),
        &mut wake_reader,
        &mut resize_reader,
        Duration::from_millis(50),
    )
    .expect("wait for wake");
    assert_eq!(
        activity,
        RelayActivity {
            pty: false,
            wake: true,
            resize: false,
        }
    );

    let drained = wait_for_relay_activity(
        master.as_raw_fd(),
        &mut wake_reader,
        &mut resize_reader,
        Duration::from_millis(2),
    )
    .expect("wait after drain");
    assert_eq!(drained, RelayActivity::default());
}

#[test]
fn relay_wait_returns_when_pty_becomes_readable() {
    let (master, master_writer) = nix::unistd::pipe().expect("master pipe");
    let (mut wake_reader, _wake_writer) = UnixStream::pair().expect("wake pair");
    let (mut resize_reader, _resize_writer) = UnixStream::pair().expect("resize pair");
    wake_reader.set_nonblocking(true).expect("nonblocking wake");
    resize_reader
        .set_nonblocking(true)
        .expect("nonblocking resize");
    nix::unistd::write(&master_writer, b"output").expect("write master output");

    let activity = wait_for_relay_activity(
        master.as_raw_fd(),
        &mut wake_reader,
        &mut resize_reader,
        Duration::from_secs(1),
    )
    .expect("wait for pty");
    assert!(activity.pty);
    assert!(!activity.wake);
    assert!(!activity.resize);
}

#[test]
fn relay_wait_distinguishes_resize_from_regular_wake() {
    let (master, _master_writer) = nix::unistd::pipe().expect("master pipe");
    let (mut wake_reader, _wake_writer) = UnixStream::pair().expect("wake pair");
    let (mut resize_reader, mut resize_writer) = UnixStream::pair().expect("resize pair");
    wake_reader.set_nonblocking(true).expect("nonblocking wake");
    resize_reader
        .set_nonblocking(true)
        .expect("nonblocking resize");
    resize_writer.write_all(&[1]).expect("queue resize");

    let activity = wait_for_relay_activity(
        master.as_raw_fd(),
        &mut wake_reader,
        &mut resize_reader,
        Duration::from_secs(1),
    )
    .expect("wait for resize");
    assert!(!activity.pty);
    assert!(!activity.wake);
    assert!(activity.resize);
}

fn parser_for_test(name: &str) -> OscParser {
    let dir = std::env::temp_dir().join(format!("cosh-raw-relay-{name}"));
    OscParser::new(name.to_string(), dir, TEST_MARKER_TOKEN.to_string())
}

fn tracker_for_test() -> (UserPtyInputGeneration, PromptReplayTracker) {
    let generation = UserPtyInputGeneration::default();
    let tracker = PromptReplayTracker::new(generation.clone());
    (generation, tracker)
}

fn feed_shell_ready(parser: &mut OscParser) {
    let mut marker = Vec::new();
    marker.extend_from_slice(b"\x1b]1337;COSH;");
    marker.extend_from_slice(
        br#"{"event":"precmd","token":"test-marker-token","status":0,"cwd":"/tmp"}"#,
    );
    marker.push(b'\x07');
    parser.feed(&marker).expect("feed precmd");
}

fn feed_enhanced_prompt_ready(parser: &mut OscParser) {
    parser
        .feed(
            b"\x1b]1337;COSH;{\"event\":\"precmd\",\"token\":\"test-marker-token\",\"status\":0,\"cwd\":\"/tmp\",\"prompt_ready\":true}\x07",
        )
        .expect("feed enhanced prompt ready");
}

#[test]
fn prompt_snapshot_publishes_only_after_pty_is_drained() {
    for (name, drained, expected) in [
        ("not-drained", false, b"".as_slice()),
        ("drained", true, b"prompt> ".as_slice()),
    ] {
        let mut parser = parser_for_test(name);
        let generation = UserPtyInputGeneration::default();
        parser.set_prompt_epoch_exchange(generation.prompt_epoch_exchange());
        feed_enhanced_prompt_ready(&mut parser);
        parser.feed(b"prompt> ").expect("feed prompt");

        publish_prompt_snapshot_if_drained(&parser, drained);
        generation.bump();
        parser
            .feed(b"\x1b]1337;COSH;{\"e\":\"slash_guard\",\"t\":\"test-marker-token\"}\x07")
            .expect("arm slash guard");

        assert_eq!(
            parser
                .pending_slash_guard_prompt_for_test()
                .expect("pending slash guard"),
            expected
        );
    }
}

#[test]
fn buffered_pty_output_stays_before_queued_candidate_redraw() {
    let mut parser = parser_for_test("buffered-output-before-redraw");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut display_start = 0usize;
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    parser
        .feed(b"BACKGROUND\r\n")
        .expect("feed buffered PTY output");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateRedraw {
            input: b"/cancel".to_vec(),
            hint: None,
        })
        .expect("queue candidate redraw");
    write_pending_display(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("write older PTY output");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("draw queued candidate");

    assert_eq!(output, b"BACKGROUND\r\n\r\x1b[2Kprompt> /cancel");
}

#[test]
fn suggestion_redraw_moves_over_list_and_blank_row_and_keeps_one_prompt() {
    let presentation = PromptPresentation::new(false);
    let lines = vec![
        "┃ Cosh AI  可以直接提问".to_string(),
        "  › 1. q1".to_string(),
        "  Tab 填入".to_string(),
    ];
    let mut output = Vec::new();
    super::input_events::redraw_suggestion_list(
        &mut output,
        &lines,
        "prompt> ",
        "q1",
        &presentation,
    )
    .unwrap();
    let text = String::from_utf8_lossy(&output);
    assert!(text.starts_with("\x1b[?7l\x1b[4A"));
    assert!(text.contains("\n\r\x1b[2Kprompt> "));
    assert!(text.ends_with("\x1b[?7h"));
    assert_eq!(text.matches("┃ Cosh AI").count(), 1);
}

#[test]
fn prompt_local_cycle_shows_number_and_question_once() {
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut parser = parser_for_test("surface-local");
    let mut output = Vec::new();
    let mut echoed = 0;
    let (_, mut replay) = tracker_for_test();
    let mut presentation = PromptPresentation::new(false);
    let payload = crate::raw_input::SuggestionSurfacePayload {
        variants: vec![vec!["a".to_string()], vec!["b".to_string()]],
        labels: vec!["1.".to_string(), "2.".to_string()],
        ids: vec!["c0".to_string(), "c1".to_string()],
        rows: 40,
        width: 80,
        height: 24,
    };
    presentation.selection_surface_mut().publish(
        payload,
        0,
        3,
        "prompt> ",
        parser.display_position(),
    );
    sender
        .send(crate::raw_input::RawInputEvent::PromptGhostCycle {
            text: "q1".to_string(),
            suggestion_id: Some("c1".to_string()),
            generation: 3,
        })
        .unwrap();
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut replay,
        &mut presentation,
    )
    .unwrap();
    let text = String::from_utf8_lossy(&output);
    assert!(text.contains(" › 2. q1"), "{text}");
    assert_eq!(text.matches("q1").count(), 1);
}

#[test]
fn capture_ack_generation_expires_at_terminal_event() {
    let mut parser = parser_for_test("capture-ack-lifecycle");
    parser.push_capture_event(
        crate::types::ShellCaptureLifecycle::Submitted,
        7,
        Some("question"),
        Some("question-1"),
    );
    assert_eq!(
        latest_capture_submission_generation(&parser.events),
        Some(7)
    );

    parser.push_capture_event(crate::types::ShellCaptureLifecycle::Drained, 7, None, None);
    assert_eq!(latest_capture_submission_generation(&parser.events), None);
}

#[test]
fn handoff_prompt_restore_strips_duplicate_prompt_echo() {
    let mut parser = parser_for_test("handoff-prompt-restore");
    feed_shell_ready(&mut parser);
    parser.feed(b"bash-4.4$ ").expect("feed prompt");
    let mut display_start = parser.display.len();
    let (_generation, mut prompt_replay) = tracker_for_test();
    let mut prompt_presentation = PromptPresentation::new(false);
    let mut output = Vec::new();

    restore_prompt_display_before_handoff(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("restore prompt");

    assert_eq!(String::from_utf8_lossy(&output), "bash-4.4$ ");
    assert!(prompt_replay.is_armed());

    parser
        .feed(b"bash-4.4$ echo ok\r\n")
        .expect("feed echoed handoff");
    write_pending_display(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("write echoed handoff");

    assert_eq!(String::from_utf8_lossy(&output), "bash-4.4$ echo ok\r\n");
    assert!(!prompt_replay.is_armed());
}

#[test]
fn user_pty_input_expires_armed_prompt_replay_before_echo_is_parsed() {
    let mut parser = parser_for_test("user-input-expires-replay");
    feed_shell_ready(&mut parser);
    parser.feed(b"prompt> \x1b[?2004h").expect("feed prompt");
    let mut display_start = parser.display.len();
    let (generation, mut prompt_replay) = tracker_for_test();
    let mut prompt_presentation = PromptPresentation::new(false);
    let mut output = Vec::new();

    restore_prompt_display_before_handoff(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("restore prompt");
    assert!(prompt_replay.is_armed());

    // A real empty Enter: the relay bumps the generation before writing to
    // the PTY, so its echo (bracketed-paste toggle + CRLF + fresh prompt)
    // must not be deduplicated as the replayed prompt.
    generation.bump();
    parser
        .feed(b"\x1b[?2004l\r\r\n")
        .expect("feed empty enter accept");
    write_pending_display(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("write empty enter accept");
    parser
        .feed(b"prompt> \x1b[?2004h")
        .expect("feed fresh prompt");
    write_pending_display(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("write fresh prompt");

    assert_eq!(
        String::from_utf8_lossy(&output),
        "prompt> \x1b[?2004h\x1b[?2004l\r\r\nprompt> \x1b[?2004h"
    );
    assert!(!prompt_replay.is_armed());
}

#[test]
fn relay_write_event_expires_armed_prompt_replay() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());

    // The write event for a user keystroke travels through the event
    // channel ahead of the echo bytes it triggers.
    prompt_replay.observe_user_write(generation.bump(), 1);

    assert!(!prompt_replay.is_armed());
}

#[test]
fn pty_user_writes_emit_independent_prompt_evidence_barriers() {
    // Production wiring must invalidate both cwd evidence and prompt occupancy
    // even when submit detection cannot see a custom `accept-line` binding.
    // Cwd evidence is restored only by `ShellReady`, while every precmd restores
    // prompt occupancy and independently re-arms that barrier.
    let mut parser = parser_for_test("pty-write-cwd-barrier");
    let (generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    let barrier_count = |parser: &OscParser, component| {
        parser
            .events
            .iter()
            .filter(|event| {
                event.component.as_deref() == Some(component)
                    && event.message.as_deref() == Some("write")
            })
            .count()
    };

    for _ in 0..2 {
        sender
            .send(crate::raw_input::RawInputEvent::PtyUserWrite {
                generation: generation.bump(),
                line_submits: 0,
            })
            .expect("queue pty write");
    }
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain pty writes");
    assert_eq!(
        barrier_count(&parser, "shell_pty_input"),
        1,
        "consecutive writes must collapse into one cwd barrier event"
    );

    // A fresh command-less prompt report re-arms the barrier, so the
    // next write emits a new invalidation event.
    feed_shell_ready(&mut parser);
    sender
        .send(crate::raw_input::RawInputEvent::PtyUserWrite {
            generation: generation.bump(),
            line_submits: 0,
        })
        .expect("queue post-prompt write");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain post-prompt write");
    assert_eq!(
        barrier_count(&parser, "shell_pty_input"),
        2,
        "a command-less prompt report must re-arm the cwd barrier"
    );

    parser
        .feed(
            b"\x1b]1337;COSH;{\"event\":\"preexec\",\"token\":\"test-marker-token\",\"command\":\"true\",\"cwd\":\"/tmp\"}\x07",
        )
        .expect("feed preexec");
    feed_shell_ready(&mut parser);
    sender
        .send(crate::raw_input::RawInputEvent::PtyUserWrite {
            generation: generation.bump(),
            line_submits: 0,
        })
        .expect("queue post-command write");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain post-command write");

    assert_eq!(
        barrier_count(&parser, "shell_pty_input"),
        2,
        "command completion must not restore invalidated cwd evidence"
    );
    assert_eq!(
        barrier_count(&parser, "shell_prompt_input"),
        3,
        "command completion must re-arm the prompt occupancy barrier"
    );
}

#[test]
fn composer_slash_retains_workspace_before_the_next_shell_ready() {
    let mut parser = parser_for_test("composer-workspace");
    let (generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    sender
        .send(RawInputEvent::PtyUserWrite {
            generation: generation.bump(),
            line_submits: 0,
        })
        .unwrap();
    sender
        .send(RawInputEvent::PromptDraftSubmit {
            id: "composer-1".into(),
            text: "/health".into(),
            slash: true,
            workspace_cwd: Some("/workspace/project".into()),
        })
        .unwrap();
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut Vec::new(),
        "prompt$ ",
        &mut 0,
        &mut prompt_replay,
        &mut PromptPresentation::new(false),
    )
    .unwrap();
    assert!(!parser
        .events
        .iter()
        .any(|event| event.kind == ShellEventKind::ShellReady));
    let intercepts = parser
        .events
        .iter()
        .filter(|event| event.component.as_deref() == Some("slash"))
        .collect::<Vec<_>>();
    assert_eq!(intercepts.len(), 1);
    assert_eq!(intercepts[0].input.as_deref(), Some("/health"));
    assert_eq!(intercepts[0].cwd.as_deref(), Some("/workspace/project"));
}

#[test]
fn candidate_hint_uses_terminfo_cursor_save_restore() {
    let mut parser = parser_for_test("candidate-cursor-restore");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    sender
        .send(crate::raw_input::RawInputEvent::CandidateRedraw {
            input: b"/m".to_vec(),
            hint: Some("/mode approval [recommend|auto|trust]".to_string()),
        })
        .expect("queue candidate redraw");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("draw candidate hint");

    assert_eq!(
        output,
        b"\x1b[K/m\x1b7\x1b[?7l\x1b[2m /mode approval [recommend|auto|trust]\x1b[0m\x1b[?7h\x1b8"
    );
    assert_eq!(echoed, 2);
    assert!(!output.windows(3).any(|window| window == b"\x1b[s"));
    assert!(!output.windows(3).any(|window| window == b"\x1b[u"));
}

#[test]
fn isolated_candidate_repaints_do_not_add_status_lines() {
    let mut parser = parser_for_test("candidate-prompt-owner");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    // Status symbols enabled: candidate redraws must still not publish.
    let mut prompt_presentation = PromptPresentation::new(true);

    sender
        .send(crate::raw_input::RawInputEvent::CandidateRedraw {
            input: "你好".as_bytes().to_vec(),
            hint: None,
        })
        .expect("queue candidate redraw");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateCommit(
            "你好".as_bytes().to_vec(),
        ))
        .expect("queue candidate commit");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");

    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("draw isolated candidate states");

    assert_eq!(
        String::from_utf8(output).expect("utf8 output"),
        "\r\x1b[2Kprompt> 你好\r\x1b[2Kprompt> 你好\r\n\r\x1b[2Kprompt> "
    );
}

#[test]
fn path_prompt_intercept_timing_matches_line_owner() {
    let mut parser = parser_for_test("path-prompt-boundary");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    sender
        .send(crate::raw_input::RawInputEvent::NativePathPromptIntercept {
            input: "打开./missing".to_string(),
            cwd: "/tmp".to_string(),
            sensitive: false,
            hold_until_prompt_boundary: Some(0),
        })
        .expect("queue path prompt intercept");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain path prompt intercept");

    assert!(
        !parser
            .events
            .iter()
            .any(|event| event.kind == ShellEventKind::UserInputIntercepted),
        "intercept became visible before the shell echo reached its prompt boundary"
    );

    feed_enhanced_prompt_ready(&mut parser);
    let intercept = parser
        .events
        .iter()
        .find(|event| event.kind == ShellEventKind::UserInputIntercepted)
        .expect("intercept after prompt boundary");
    assert_eq!(intercept.input.as_deref(), Some("打开./missing"));
    assert_eq!(intercept.cwd.as_deref(), Some("/tmp"));

    sender
        .send(crate::raw_input::RawInputEvent::NativePathPromptIntercept {
            input: "candidate".to_string(),
            cwd: "/tmp".to_string(),
            sensitive: false,
            hold_until_prompt_boundary: None,
        })
        .expect("queue committed candidate intercept");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain committed candidate intercept");
    assert_eq!(
        parser
            .events
            .iter()
            .filter(|event| event.kind == ShellEventKind::UserInputIntercepted)
            .count(),
        2,
        "CandidateCommit already owns the candidate's fresh line"
    );
}

#[test]
fn path_prompt_intercept_releases_when_boundary_precedes_drain() {
    let mut parser = parser_for_test("path-prompt-boundary-before-drain");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    sender
        .send(crate::raw_input::RawInputEvent::NativePathPromptIntercept {
            input: "打开./missing".to_string(),
            cwd: "/tmp".to_string(),
            sensitive: true,
            hold_until_prompt_boundary: Some(0),
        })
        .expect("queue path prompt intercept");
    feed_enhanced_prompt_ready(&mut parser);
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "prompt> ",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("drain path prompt intercept after its boundary");

    let intercepts: Vec<_> = parser
        .events
        .iter()
        .filter(|event| event.kind == ShellEventKind::UserInputIntercepted)
        .collect();
    assert_eq!(
        intercepts.len(),
        1,
        "a held intercept must not wait for an unrelated second prompt boundary"
    );
    assert_eq!(intercepts[0].input.as_deref(), Some("打开./missing"));
    assert_eq!(intercepts[0].cwd.as_deref(), Some("/tmp"));
    assert!(intercepts[0]
        .routing
        .as_ref()
        .is_some_and(|routing| routing.sensitive));
}

// A wrapped hint tail would land below the erase-to-EOL reach of the next
// redraw/commit, so the hint write must keep auto-wrap disabled in both
// the native and the prompt-owned branches.
#[test]
fn candidate_hint_disables_autowrap_in_both_branches() {
    for prompt in ["", "prompt> "] {
        let mut parser = parser_for_test("candidate-hint-autowrap");
        let (_generation, mut prompt_replay) = tracker_for_test();
        let (sender, receiver) = std::sync::mpsc::channel();
        let mut output = Vec::new();
        let mut echoed = 0usize;
        let mut prompt_presentation = PromptPresentation::new(false);

        sender
            .send(crate::raw_input::RawInputEvent::CandidateRedraw {
                input: b"/s".to_vec(),
                hint: Some("/status · /stats · /session · /skills".to_string()),
            })
            .expect("queue candidate redraw");
        drain_raw_input_events(
            &receiver,
            &mut parser,
            &mut output,
            prompt,
            &mut echoed,
            &mut prompt_replay,
            &mut prompt_presentation,
        )
        .expect("draw candidate hint");

        let rendered = String::from_utf8(output).expect("utf8 output");
        let disable = rendered.find("\x1b[?7l").expect("auto-wrap disabled");
        let hint = rendered.find("/status · /stats").expect("hint rendered");
        let enable = rendered.find("\x1b[?7h").expect("auto-wrap restored");
        assert!(
            disable < hint && hint < enable,
            "hint must render inside the no-wrap window: {rendered:?}"
        );
    }
}

// A prompt ghost can be longer than the remaining terminal row. Its clear
// restores the saved prompt cursor and erases that physical line, so a wrapped
// tail would survive below the next draft as stale screen content.
#[test]
fn prompt_ghost_disables_autowrap_before_restoring_the_cursor() {
    let mut output = Vec::new();

    write_prompt_ghost(
        &mut output,
        "Analyze and handle the previous input that did not run successfully",
        false,
    )
    .expect("render prompt ghost");

    let rendered = String::from_utf8(output).expect("utf8 output");
    let disable = rendered.find("\x1b[?7l").expect("auto-wrap disabled");
    let ghost = rendered.find("Analyze and handle").expect("ghost rendered");
    let enable = rendered.find("\x1b[?7h").expect("auto-wrap restored");
    let restore = rendered.find(RESTORE_CURSOR).expect("cursor restored");
    assert!(
        disable < ghost && ghost < enable && enable < restore,
        "ghost must render inside the no-wrap window: {rendered:?}"
    );
}

struct OneShotFailingWriter {
    output: Vec<u8>,
    fail_after: usize,
    failed: bool,
}

impl Write for OneShotFailingWriter {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if !self.failed && self.output.len() >= self.fail_after {
            self.failed = true;
            return Err(io::Error::other("injected prompt ghost failure"));
        }
        if !self.failed && self.output.len() + bytes.len() > self.fail_after {
            let accepted = self.fail_after - self.output.len();
            self.output.extend_from_slice(&bytes[..accepted]);
            return Ok(accepted);
        }
        self.output.extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

#[test]
fn prompt_ghost_restores_terminal_after_a_recoverable_partial_write() {
    let fail_after = b"\x1b7\x1b[?7l\x1b[2mAnalyze".len();
    let mut output = OneShotFailingWriter {
        output: Vec::new(),
        fail_after,
        failed: false,
    };

    let error = write_prompt_ghost(
        &mut output,
        "Analyze and handle the previous input that did not run successfully",
        false,
    )
    .expect_err("body write must preserve the injected error");

    assert_eq!(error.to_string(), "injected prompt ghost failure");
    assert!(output.failed, "writer must exercise its one-shot failure");
    assert!(
        output.output.ends_with(b"\x1b[0m\x1b[?7h\x1b8"),
        "recoverable error must restore SGR, autowrap, and cursor: {:?}",
        String::from_utf8_lossy(&output.output)
    );
}

#[test]
fn overlay_does_not_restore_an_unpaired_cursor_after_save_failure() {
    let mut output = OneShotFailingWriter {
        output: Vec::new(),
        fail_after: 0,
        failed: false,
    };

    let error = write_no_wrap_overlay(&mut output, |output| output.write_all(b"body"))
        .expect_err("cursor save must preserve the injected error");

    assert_eq!(error.to_string(), "injected prompt ghost failure");
    assert_eq!(output.output, b"\x1b[0m\x1b[?7h");
    assert!(
        !output.output.windows(2).any(|bytes| bytes == b"\x1b8"),
        "a failed DECSC must not consume an older cursor save"
    );
}

#[test]
fn overlay_returns_first_cleanup_error_after_restoring_later_state() {
    let body = b"\x1b[2m cleanup";
    let fail_after = SAVE_CURSOR.len() + b"\x1b[?7l".len() + body.len();
    let mut output = OneShotFailingWriter {
        output: Vec::new(),
        fail_after,
        failed: false,
    };

    let error = write_no_wrap_overlay(&mut output, |output| output.write_all(body))
        .expect_err("first cleanup write must preserve the injected error");

    assert_eq!(error.to_string(), "injected prompt ghost failure");
    assert!(output.failed, "writer must exercise its cleanup failure");
    assert!(
        output.output.ends_with(b"\x1b[?7h\x1b8"),
        "later cleanup must restore autowrap and cursor: {:?}",
        String::from_utf8_lossy(&output.output)
    );
}

#[test]
fn prompt_restore_refuses_to_arm_while_user_input_response_is_unparsed() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // An empty Enter reached the PTY inside the Delay window; no prompt
    // boundary has confirmed its response was parsed yet.
    generation.bump();

    prompt_replay.arm_for_replay(b"prompt> ");

    assert!(!prompt_replay.is_armed());
}

#[test]
fn handoff_refuses_to_arm_over_pending_user_input() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // A user write raced in after the output loop's last event drain and
    // before the handoff prompt restore runs: bump -> arm -> user echo.
    generation.bump();
    prompt_replay.arm_for_replay(b"prompt> \x1b[?2004h");
    assert!(!prompt_replay.is_armed());

    // The user's accept-line echo must pass through untouched.
    assert_eq!(
        prompt_replay.strip(b"\x1b[?2004l\r\r\n"),
        b"\x1b[?2004l\r\r\n"
    );
    assert_eq!(
        prompt_replay.strip(b"prompt> \x1b[?2004h"),
        b"prompt> \x1b[?2004h"
    );
}

#[test]
fn prompt_restore_arms_again_after_the_response_reaches_a_prompt_boundary() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    // precmd boundary: the Enter response is fully parsed.
    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");

    assert!(prompt_replay.is_armed());
}

#[test]
fn typeahead_submission_blocks_arm_until_its_own_prompt_boundary() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // A command line, then an empty Enter typed ahead while it runs; both
    // write events are drained before the command's precmd arrives.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 1);

    // The command's precmd only accounts for the command's own submission,
    // so a command insight or handoff must not arm over the queued Enter.
    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    // The empty Enter's own boundary settles the ledger.
    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn uncounted_input_holds_occupancy_through_a_quiet_painted_prompt() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 0);
    assert!(prompt_replay.observe_prompt_boundary());

    // A prefix key bound to accept-line fires only after the line editor's
    // key timeout, so even a long quiet painted prompt proves nothing about
    // the unclassified input; the counted submit alone is written off.
    prompt_replay.set_idle_reconcile_window(Duration::ZERO);
    assert!(!prompt_replay.reconcile_idle_at_prompt(false, true, None));
    assert!(!prompt_replay.has_unconsumed_submit());
    assert!(prompt_replay.observe_prompt_boundary());
}

#[test]
fn uncounted_write_holds_prompt_occupancy_in_every_shell() {
    // zsh `bindkey` widgets are as invisible to byte counting as Readline
    // `bind` ones, so no shell may treat a zero-count write as pure editing.
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::ZERO);

    prompt_replay.observe_user_write(generation.bump(), 0);
    assert!(prompt_replay.observe_prompt_boundary());
    // Nothing can release the hold, so the relay must not schedule idle
    // wakeups for it either.
    assert_eq!(
        prompt_replay.idle_reconcile_remaining(false, true, None),
        None
    );
    assert!(!prompt_replay.reconcile_idle_at_prompt(false, true, None));
    assert!(prompt_replay.observe_prompt_boundary());
}

#[test]
fn consecutive_uncounted_submissions_hold_through_every_command_boundary() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.observe_user_write(generation.bump(), 1);
    // One coalesced PTY write may contain any number of custom accept-line
    // keys, so it deliberately records no guessed submission count.
    prompt_replay.observe_user_write(generation.bump(), 0);

    // The foreground command and both queued commands each produce a
    // boundary, but none is proof that the line editor exhausted the queue.
    for _ in 0..3 {
        assert!(prompt_replay.observe_prompt_boundary());
        assert!(!prompt_replay.reconcile_idle_at_prompt(true, true, None));
    }

    // Idling at the last prompt is no proof either.
    prompt_replay.set_idle_reconcile_window(Duration::ZERO);
    assert!(!prompt_replay.reconcile_idle_at_prompt(false, true, None));
    assert!(prompt_replay.observe_prompt_boundary());
}

#[test]
fn idle_write_off_restores_replay_dedup_but_keeps_held_occupancy() {
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::ZERO);

    // `read value` plus a typed reply consumed by `read`: the reply's counted
    // submit never gets a boundary, and the typed keys are unclassified.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 0);
    prompt_replay.observe_user_write(generation.bump(), 1);
    assert!(prompt_replay.observe_prompt_boundary());
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    // The write-off recovers dedup without claiming the prompt is free.
    assert!(!prompt_replay.reconcile_idle_at_prompt(false, true, None));
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
    assert!(prompt_replay.observe_prompt_boundary());
}

#[test]
fn held_occupancy_still_arms_replay_and_passes_accept_line_responses() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.observe_user_write(generation.bump(), 0);
    assert!(prompt_replay.observe_prompt_boundary());

    // Plain editing keys look exactly like custom accept-line keys; arming
    // keeps a panel restore from repainting the prompt twice.
    prompt_replay.arm_for_replay(b"prompt> \x1b[?2004h");
    assert!(prompt_replay.is_armed());

    // A hidden accept-line response opens with the paste disable, so the
    // fail-open strip leaves it and the following prompt paint intact.
    assert_eq!(
        prompt_replay.strip(b"\x1b[?2004l\r\r\n"),
        b"\x1b[?2004l\r\r\n"
    );
    assert_eq!(
        prompt_replay.strip(b"prompt> \x1b[?2004h"),
        b"prompt> \x1b[?2004h"
    );
}

#[test]
fn several_enters_in_one_write_block_arm_until_all_boundaries_arrive() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // One relay write carrying two accept-line keys (e.g. "\r\r").
    prompt_replay.observe_user_write(generation.bump(), 2);

    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn boundary_without_a_matching_submission_is_ignored() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // A Ctrl-C style prompt repaint yields a boundary with no submission.
    prompt_replay.observe_prompt_boundary();

    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn intercepted_submission_does_not_block_arming_over_its_repaint() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // A recalled slash line is submitted and killed by the DEBUG trap; its
    // precmd has not arrived when the panel's RestorePrompt fires, but its
    // only remaining response is the repaint the arm exists to strip.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_intercept_cut();

    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn typeahead_enter_still_blocks_arming_alongside_an_intercept() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // Recalled slash + empty Enter in one write: only the slash line was
    // intercepted; the Enter's response is still pending.
    prompt_replay.observe_user_write(generation.bump(), 2);
    prompt_replay.observe_intercept_cut();

    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());
}

#[test]
fn uncounted_custom_accept_line_intercept_never_swallows_typeahead_enter() {
    let (generation, mut prompt_replay) = tracker_for_test();

    // `.inputrc` binds C-x to accept-line: the intercepted slash line's
    // submission is invisible to the byte counter, so the typeahead Enter in
    // the same write is the only counted submit and the intercept cut lets
    // the panel restore arm over it.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_intercept_cut();
    prompt_replay.arm_for_replay(b"prompt> \x1b[?2004h");
    assert!(prompt_replay.is_armed());

    // Bash's post-intercept repaint opens with the prompt and is deduped.
    assert_eq!(prompt_replay.strip(b"prompt> \x1b[?2004h"), b"");
    // The queued Enter's response never opens with the prompt bytes, so the
    // mis-attributed arm cannot swallow it: toggle, CRLF, and the fresh
    // prompt all reach the terminal verbatim.
    assert_eq!(
        prompt_replay.strip(b"\x1b[?2004l\r\r\n"),
        b"\x1b[?2004l\r\r\n"
    );
    assert_eq!(
        prompt_replay.strip(b"prompt> \x1b[?2004h"),
        b"prompt> \x1b[?2004h"
    );
}

#[test]
fn foreground_consumed_submission_is_written_off_at_an_idle_prompt() {
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::from_millis(0));

    // `read value` (one submit) plus "hello\r" consumed by `read` itself:
    // only the command's precmd arrives, leaving a permanent +1 balance.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_prompt_boundary();

    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    // Shell idles at the painted prompt: the orphaned submission is
    // reconciled and replay dedup recovers for the rest of the session.
    prompt_replay.reconcile_idle_at_prompt(false, true, None);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn idle_reconcile_is_refused_while_a_command_is_running() {
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::from_millis(0));

    // Command submitted, then a typeahead Enter while it runs.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_prompt_boundary();

    // A long-running command keeps the PTY silent, but the typeahead Enter
    // is still queued: it must not be written off.
    prompt_replay.reconcile_idle_at_prompt(true, true, None);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());
}

#[test]
fn idle_reconcile_is_refused_until_the_prompt_is_painted() {
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::from_millis(0));

    // Command plus a typeahead Enter; the command's precmd marker arrived
    // but the user's slow PROMPT_COMMAND still runs, so no prompt bytes are
    // painted and readline has not consumed the queued Enter yet.
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_user_write(generation.bump(), 1);
    prompt_replay.observe_prompt_boundary();

    // However long the silence lasts, the ledger must survive until the
    // shell actually paints a prompt: a precmd marker alone is not consent.
    prompt_replay.reconcile_idle_at_prompt(false, false, None);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    // Once the prompt is painted, readline echoes the queued Enter and its
    // own boundary settles the ledger through the normal path.
    prompt_replay.observe_prompt_boundary();
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn idle_reconcile_waits_for_pty_and_relay_silence() {
    let (generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.observe_user_write(generation.bump(), 1);

    // A write just drained: the reconcile window has not elapsed, so the
    // pending submission survives (its echo may still be in flight).
    prompt_replay.reconcile_idle_at_prompt(false, true, Some(Instant::now()));
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());

    prompt_replay.set_idle_reconcile_window(Duration::from_millis(0));
    prompt_replay.reconcile_idle_at_prompt(false, true, None);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(prompt_replay.is_armed());
}

#[test]
fn idle_reconcile_is_refused_while_a_write_is_undrained() {
    let (generation, mut prompt_replay) = tracker_for_test();
    prompt_replay.set_idle_reconcile_window(Duration::from_millis(0));

    prompt_replay.observe_user_write(generation.bump(), 1);
    // A second write bumped the shared generation but its event has not
    // been drained yet: the ledger is not settled.
    generation.bump();

    prompt_replay.reconcile_idle_at_prompt(false, true, None);
    prompt_replay.arm_for_replay(b"prompt> ");
    assert!(!prompt_replay.is_armed());
}

#[test]
fn prompt_restore_arms_when_no_user_input_followed_the_intercept() {
    let (_generation, mut prompt_replay) = tracker_for_test();

    prompt_replay.arm_for_replay(b"prompt> ");

    assert!(prompt_replay.is_armed());
}

#[test]
fn prompt_restore_waits_through_passive_observer_cycles() {
    let restore = RawObserverAction::RestorePrompt {
        ghost_text: Some("analyze failure".to_string()),
        ghost_route: Default::default(),
        suggestion_surface: None,
    };
    let mut pending = None;
    remember_pending_prompt_restore(&restore, &mut pending);

    assert_eq!(
        merge_pending_prompt_restore(RawObserverAction::Continue, &mut pending),
        restore
    );
    assert!(pending.is_none());
}

#[test]
fn active_observer_action_supersedes_waiting_prompt_restore() {
    let restore = RawObserverAction::RestorePrompt {
        ghost_text: Some("analyze failure".to_string()),
        ghost_route: Default::default(),
        suggestion_surface: None,
    };
    let mut pending = Some(restore);

    let observed = RawObserverAction::HoldShellOutput;
    assert_eq!(
        merge_pending_prompt_restore(observed.clone(), &mut pending),
        observed
    );
    assert!(pending.is_none());
}

#[test]
fn foreground_passthrough_cancels_waiting_prompt_restore() {
    let restore = RawObserverAction::RestorePrompt {
        ghost_text: Some("analyze failure".to_string()),
        ghost_route: Default::default(),
        suggestion_surface: None,
    };
    let mut pending = Some(restore);

    assert_eq!(
        merge_pending_prompt_restore(RawObserverAction::RawPassthrough, &mut pending),
        RawObserverAction::RawPassthrough
    );
    assert!(pending.is_none());
}

#[test]
fn unwrapped_candidate_erase_keeps_the_backspace_path() {
    let mut parser = parser_for_test("candidate-unwrapped-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 5usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);

    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("clear unwrapped candidate");

    assert_eq!(
        output,
        b"\x08 \x08\x08 \x08\x08 \x08\x08 \x08\x08 \x08\x1b[K"
    );
    assert_eq!(echoed, 0);
}

#[test]
fn unknown_terminal_width_never_clears_rows_above_the_cursor() {
    let mut parser = parser_for_test("candidate-unknown-width-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 46usize;
    let mut prompt_presentation = PromptPresentation::new(false);

    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("clear candidate with unknown width");

    assert!(!output.windows(3).any(|window| window == b"\x1b[A"));
    assert_eq!(echoed, 0);
}

#[test]
fn wrapped_candidate_erase_clears_the_rows_above_the_cursor() {
    let mut parser = parser_for_test("candidate-wrapped-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    // With no captured prompt, only an echo wider than the terminal proves
    // that it wrapped. The whole-row clear cannot restore that unknown prompt.
    let mut echoed = 46usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);
    prompt_presentation.set_native_candidate_echoed_extra_rows(1);

    assert!(parser.last_prompt_display().is_empty());
    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("clear wrapped candidate");

    assert_eq!(output, b"\r\x1b[2K\x1b[A\r\x1b[2K");
    assert_eq!(echoed, 0);
}

#[test]
fn uncaptured_prompt_width_never_guesses_extra_rows() {
    let mut parser = parser_for_test("candidate-uncaptured-prompt-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    // A 35-column echo may or may not wrap depending on the unknown prompt.
    let mut echoed = 35usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);

    assert!(parser.last_prompt_display().is_empty());
    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("clear candidate with uncaptured prompt");

    assert!(!output.windows(3).any(|window| window == b"\x1b[A"));
    assert_eq!(echoed, 0);
}

#[test]
fn captured_prompt_width_counts_toward_the_wrapped_echo_rows() {
    let mut parser = parser_for_test("candidate-captured-prompt-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 35usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);
    prompt_presentation.set_native_candidate_echoed_extra_rows(1);

    feed_shell_ready(&mut parser);
    parser.feed(b"prompt-10>").expect("feed PS1 paint");
    assert_eq!(parser.last_prompt_display(), b"prompt-10>");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateClearLine)
        .expect("queue candidate clear");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("clear candidate with captured prompt");

    assert_eq!(
        output
            .windows(3)
            .filter(|window| *window == b"\x1b[A")
            .count(),
        1
    );
    assert!(output.windows(10).any(|window| window == b"prompt-10>"));
    assert_eq!(echoed, 0);
}

#[test]
fn wrapped_candidate_redraw_erases_every_echo_row() {
    let mut parser = parser_for_test("candidate-wrapped-redraw-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 35usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);
    prompt_presentation.set_native_candidate_echoed_extra_rows(1);

    feed_shell_ready(&mut parser);
    parser.feed(b"prompt-10>").expect("feed PS1 paint");
    assert_eq!(parser.last_prompt_display(), b"prompt-10>");
    assert!(echoed > 0);
    assert!(b"prompt-10>".len() + echoed > 40);
    sender
        .send(crate::raw_input::RawInputEvent::CandidateRedraw {
            input: b"new".to_vec(),
            hint: None,
        })
        .expect("queue wrapped candidate redraw");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("redraw wrapped candidate");

    assert_eq!(output, b"\r\x1b[2K\x1b[A\r\x1b[2Kprompt-10>new");
    assert_eq!(echoed, 3);
}

#[test]
fn wrapped_candidate_commit_erases_every_echo_row() {
    let mut parser = parser_for_test("candidate-wrapped-commit-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 35usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);
    prompt_presentation.set_native_candidate_echoed_extra_rows(1);

    feed_shell_ready(&mut parser);
    parser.feed(b"prompt-10>").expect("feed PS1 paint");
    assert_eq!(parser.last_prompt_display(), b"prompt-10>");
    assert!(echoed > 0);
    assert!(b"prompt-10>".len() + echoed > 40);
    sender
        .send(crate::raw_input::RawInputEvent::CandidateCommit(
            b"new".to_vec(),
        ))
        .expect("queue wrapped candidate commit");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("commit wrapped candidate");

    assert_eq!(output, b"\r\x1b[2K\x1b[A\r\x1b[2Kprompt-10>new\r\n");
    assert_eq!(echoed, 0);
}

#[test]
fn wide_candidate_commit_erases_early_right_margin_wrap() {
    let mut parser = parser_for_test("candidate-wide-right-margin-erase");
    let (_generation, mut prompt_replay) = tracker_for_test();
    let (sender, receiver) = std::sync::mpsc::channel();
    let mut output = Vec::new();
    let mut echoed = 0usize;
    let mut prompt_presentation = PromptPresentation::new(false);
    prompt_presentation.set_terminal_columns(40);
    let prompt = "123456789012345678901234567890123";
    let mut old_input = b"/mode ".to_vec();
    old_input.extend("界".as_bytes());
    old_input.extend(b"a".repeat(39));

    feed_shell_ready(&mut parser);
    parser.feed(prompt.as_bytes()).expect("feed PS1 paint");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateRedraw {
            input: old_input,
            hint: None,
        })
        .expect("queue wide candidate redraw");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("draw wide candidate");
    sender
        .send(crate::raw_input::RawInputEvent::CandidateCommit(
            b"new".to_vec(),
        ))
        .expect("queue wide candidate commit");
    drain_raw_input_events(
        &receiver,
        &mut parser,
        &mut output,
        "",
        &mut echoed,
        &mut prompt_replay,
        &mut prompt_presentation,
    )
    .expect("commit wide candidate");

    let mut actual = vt100::Parser::new(5, 40, 0);
    actual.process(prompt.as_bytes());
    actual.process(&output);
    let mut expected = vt100::Parser::new(5, 40, 0);
    expected.process(prompt.as_bytes());
    expected.process(b"new\r\n");
    assert_eq!(actual.screen().contents(), expected.screen().contents());
    assert_eq!(
        actual.screen().cursor_position(),
        expected.screen().cursor_position()
    );
}

#[test]
fn prompt_fragment_after_restore_keeps_ghost_last_on_screen() {
    for (stale_replay, pending) in [(false, true), (true, true), (true, false)] {
        for ghost in [None, Some("objdump")] {
            assert_prompt_fragment_restore(stale_replay, pending, ghost);
        }
    }
}

fn assert_prompt_fragment_restore(stale_replay: bool, pending: bool, ghost: Option<&str>) {
    let mut parser = parser_for_test("fragmented-prompt-ghost");
    feed_shell_ready(&mut parser);
    parser
        .feed(b"\x1b]0;root@host\x07")
        .expect("feed title fragment");
    let mut output = Vec::new();
    let mut display_start = 0;
    let (_generation, mut prompt_replay) = tracker_for_test();
    if stale_replay {
        parser.feed(b"[root@host]# ").expect("feed cached prompt");
        prompt_replay.arm_for_replay(parser.last_prompt_display());
        parser
            .feed(b"\x1b[?1h\x1b=\x1b[?2004h")
            .expect("feed zsh mode tail");
    }
    if !pending {
        display_start = parser.display_position();
    }
    let input_mode = Arc::new(Mutex::new(RawInputMode::Passthrough));
    let mut pending_terminal_restore = PendingTerminalRecovery::default();
    let mut prompt_presentation = PromptPresentation::new(false);
    let mut null = File::open("/dev/null").expect("open null");

    let action = resolve_pty_emit(
        &mut null,
        1,
        -1,
        &mut parser,
        &mut output,
        &input_mode,
        RawObserverAction::RestorePrompt {
            ghost_text: ghost.map(str::to_string),
            ghost_route: Default::default(),
            suggestion_surface: None,
        },
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
        &mut pending_terminal_restore,
        Path::new("/tmp/cosh-test-recovery"),
        Path::new("/tmp/cosh-test-handoff"),
        false,
    )
    .expect("restore prompt");
    assert_eq!(action, RawObserverAction::Continue);
    if stale_replay {
        assert!(
            String::from_utf8_lossy(&output)
                .matches("[root@host]# ")
                .count()
                == 1,
            "a new restore must not deduplicate the prompt against an earlier ghost: {:?}",
            output
        );
    }

    if !pending {
        assert!(prompt_replay.is_armed());
        assert!(prompt_replay.strip(parser.last_prompt_display()).is_empty());
    }

    parser
        .feed(b"\x1b[?2004h[root@host]# ")
        .expect("feed prompt fragment");
    write_pending_display_preserving_prompt_ghost(
        &parser,
        &mut output,
        &mut display_start,
        &mut prompt_replay,
        &mut prompt_presentation,
        &input_mode,
    )
    .expect("write prompt fragment");

    if ghost.is_some() {
        assert!(
            output.ends_with(b"\x1b7\x1b[?7l\x1b[2m objdump\x1b[0m\x1b[?7h\x1b8"),
            "{}",
            String::from_utf8_lossy(&output)
        );
    } else {
        assert!(output.ends_with(b"[root@host]# "));
    }
}

#[test]
fn capture_batch_is_drained_under_mode_lock_before_observe() {
    let mode = Arc::new(Mutex::new(RawInputMode::Hold));
    let (sender, receiver) = std::sync::mpsc::channel();
    sender
        .send(RawInputEvent::CardApprove("inline-approval".to_string()))
        .expect("queue approval action");
    let mut parser = parser_for_test("inline-capture-batch");
    let mut output = Vec::new();
    let (_, mut replay) = tracker_for_test();
    let mut presentation = PromptPresentation::new(false);
    let mut echoed = 0;
    let action = observe_with_input_mode_lock(
        &mut |view: ShellEventView<'_>, _: &mut Vec<u8>| {
            assert!(mode.try_lock().is_err(), "observe must hold the mode lock");
            assert!(view
                .events()
                .iter()
                .any(|event| event.message.as_deref() == Some("approve")));
            Ok(RawObserverAction::RawPassthrough)
        },
        &mut parser,
        &mut output,
        &mode,
        &mut |parser, output| {
            assert!(mode.try_lock().is_err(), "drain must hold the mode lock");
            assert!(!drain_raw_input_events(
                &receiver,
                parser,
                output,
                "prompt> ",
                &mut echoed,
                &mut replay,
                &mut presentation,
            )?);
            Ok(())
        },
    )
    .expect("consume the complete capture batch");
    assert_eq!(action, RawObserverAction::RawPassthrough);
    assert!(matches!(
        *mode.try_lock().expect("mode lock released after update"),
        RawInputMode::RawPassthrough
    ));
}
