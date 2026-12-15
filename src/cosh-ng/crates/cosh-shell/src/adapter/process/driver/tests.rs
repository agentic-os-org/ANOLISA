use super::*;

struct FailingFinishParser;

impl ProviderStreamParser for FailingFinishParser {
    fn parse_line(&mut self, _line: &str) -> Vec<AgentEvent> {
        Vec::new()
    }

    fn finish(
        &mut self,
        _sink: &mut dyn FnMut(AgentEvent) -> Result<(), AdapterError>,
    ) -> Result<(), AdapterError> {
        Err(AdapterError {
            message: "truncated provider event".to_string(),
        })
    }
}

#[test]
fn parser_finish_error_is_reported_to_the_run_consumer() {
    let (sender, receiver) = mpsc::channel();
    let finalized = finish_provider_parser("test", &mut FailingFinishParser, &sender, |_| Ok(()));

    assert!(!finalized);
    let error = receiver
        .recv()
        .expect("finish error event")
        .expect_err("adapter error");
    assert_eq!(error.message, "truncated provider event");
}

struct BrokenWriter;

impl Write for BrokenWriter {
    fn write(&mut self, _buffer: &[u8]) -> io::Result<usize> {
        Err(io::Error::new(io::ErrorKind::BrokenPipe, "closed"))
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

#[test]
fn control_message_write_propagates_broken_pipe() {
    let error = write_control_message(&mut BrokenWriter, "request").expect_err("broken pipe");
    assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
}

#[test]
fn control_write_failure_cancels_and_reports_the_phase() {
    let cancelled = AtomicBool::new(false);
    let (sender, receiver) = mpsc::channel();

    report_control_write_failure(
        "test",
        &cancelled,
        &sender,
        "initialize request",
        io::Error::new(io::ErrorKind::BrokenPipe, "closed"),
    );

    assert!(cancelled.load(Ordering::SeqCst));
    let error = receiver
        .recv()
        .expect("control write failure event")
        .expect_err("adapter error");
    assert!(error
        .message
        .contains("failed to write provider initialize request"));
    assert!(error.message.contains("closed"));
}

#[cfg(unix)]
mod finish_error_process {
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::path::PathBuf;
    use std::time::{SystemTime, UNIX_EPOCH};

    use super::*;

    struct EmitsCompletionThenFails;

    impl ProviderStreamParser for EmitsCompletionThenFails {
        fn parse_line(&mut self, _line: &str) -> Vec<AgentEvent> {
            vec![AgentEvent::AgentCompleted {
                run_id: "finish-error".to_string(),
                summary: "candidate completion".to_string(),
            }]
        }

        fn finish(
            &mut self,
            _sink: &mut dyn FnMut(AgentEvent) -> Result<(), AdapterError>,
        ) -> Result<(), AdapterError> {
            Err(AdapterError {
                message: "parser finalization failed".to_string(),
            })
        }
    }

    struct FinishErrorProvider;

    impl ProviderDriverSpec for FinishErrorProvider {
        type Parser = EmitsCompletionThenFails;

        const PROVIDER_LABEL: &'static str = "finish-error-test";
        const STREAM_START_MESSAGE: &'static str = "starting finish-error test";
        const CONTROL_START_MESSAGE: &'static str = "starting finish-error test";
        const PLAIN_PROMPT_MODE: ProviderPromptArgMode = ProviderPromptArgMode::None;

        fn parser(_run_id: String, pending_session: Arc<Mutex<Option<String>>>) -> Self::Parser {
            *pending_session.lock().expect("pending session lock") =
                Some("uncommitted-session".to_string());
            EmitsCompletionThenFails
        }

        fn map_capabilities(
            capabilities: control_protocol::ControlProtocolCapabilities,
        ) -> control_protocol::ControlProtocolCapabilities {
            capabilities
        }

        fn serialize_allow(_response: &ApprovalResponse) -> String {
            String::new()
        }
    }

    struct Cleanup {
        script: PathBuf,
        pid_file: PathBuf,
    }

    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.script);
            let _ = fs::remove_file(&self.pid_file);
        }
    }

    #[test]
    fn finish_error_is_reported_reaps_child_and_skips_session_commit() {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system time")
            .as_nanos();
        let base = std::env::temp_dir().join(format!(
            "cosh-driver-finish-error-{}-{nonce}",
            std::process::id()
        ));
        let script = base.with_extension("sh");
        let pid_file = base.with_extension("pid");
        let cleanup = Cleanup {
            script: script.clone(),
            pid_file: pid_file.clone(),
        };
        fs::write(
            &script,
            format!(
                "#!/bin/sh\nprintf '%s\\n' \"$$\" > '{}'\nprintf '%s\\n' 'parser-input'\n",
                pid_file.display()
            ),
        )
        .expect("write provider fixture");
        let mut permissions = fs::metadata(&script)
            .expect("provider fixture metadata")
            .permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(&script, permissions).expect("make provider fixture executable");

        let session_state = Arc::new(Mutex::new(None));
        let handle = start_cancellable_provider_process::<FinishErrorProvider>(
            "finish-error".to_string(),
            PreparedInvocation {
                program: script.display().to_string(),
                args: Vec::new(),
                prompt: String::new(),
            },
            Arc::clone(&session_state),
        );
        let mut errors = Vec::new();
        let mut finished = false;
        while !finished {
            match handle.receiver.recv_timeout(Duration::from_secs(3)) {
                Ok(Ok(_)) => {}
                Ok(Err(error)) => errors.push(error.message),
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    panic!("provider run did not finish; errors: {errors:?}")
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => finished = true,
            }
        }

        assert_eq!(errors, ["parser finalization failed"]);
        assert_eq!(*session_state.lock().expect("session state lock"), None);
        let pid: i32 = fs::read_to_string(&pid_file)
            .expect("provider PID file")
            .trim()
            .parse()
            .expect("provider PID");
        assert_eq!(unsafe { nix::libc::kill(pid, 0) }, -1);
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(nix::libc::ESRCH)
        );
        drop(cleanup);
    }
}
