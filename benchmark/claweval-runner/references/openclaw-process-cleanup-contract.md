# OpenClaw process cleanup contract

`scripts/check_openclaw_env.py` mirrors `cleanup_mock_services()` in `ce_runner.infra`.

**Matching.** The scan reads untruncated `ps -ww -eo pid,ppid,args` output and
matches only a `mock_services` script or module target, including
`uvicorn`/`gunicorn`, `python -m uvicorn`/`gunicorn`, and `env`/
`_service_exec.py`/`python -m ce_runner._service_exec` wrappers; option values
and inline `-c` scripts merely mentioning `mock_services` do not match, nesting
past three wrappers is ignored, and PID 1, ancestors, `mcp_mock_services`
bridges, and non-target host tools are spared.

**Signaling.** `--fix` sends SIGTERM to matched workers and descendants,
re-reads `ps`, then sends SIGKILL to survivors. `os.killpg` is used only for a
group distinct from PID 1 and the caller's group whose snapshot members are all
non-protected targets; otherwise (including unreadable non-target groups)
signals go per PID.
