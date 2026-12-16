"""Claude's last-mile binding for application-owned SDK workers.

The public SDK Task carries the resident producer contract; this module only
declares Claude's profile and capability ceiling, validates route installation
with the resident Bridge and selects Claude's per-event drain ownership.
"""

from aw_sdk import AwError
from aw_sdk.task_scope import TaskScope

# A Hook contract identity, not a package version: deployment descriptors are
# compiled offline and the same profile covers every admitted SDK release.
PROFILE = {"adapter": "claude-sdk", "version": "resident-hooks/v1", "entrypoint": "sdk-worker"}


APPROVAL_PROFILE = {**PROFILE, "version": "resident-approvals/0.2.88-2.1.161"}


def capabilities(input_enabled: bool, interactive: bool = False) -> dict:
    """Capability ceiling installed by the resident Bridge for this worker."""
    events = {
        "compact.before": ["observe"],
        "session.start": ["observe"],
        "turn.stop": ["observe", "block"],
        "session.end": ["observe"],
        "tool.before": ["observe", "block", "replace_input"],
        "tool.after": ["observe", "replace_result"],
    }
    if input_enabled:
        events = {"input.submit": ["observe", "block"], **events}
    if interactive:
        events["tool.before"] = ["observe", "block", "ask"]
        events["permission.request"] = ["observe", "block", "ask"]
    return {**(APPROVAL_PROFILE if interactive else PROFILE), "events": events}


def validate_routes(routes: dict) -> bool:
    """Reject a policy snapshot the resident Bridge cannot install."""
    from .aw_claude import Bridge

    Bridge({"hooks": routes["hooks"]}, launch_bound=False)
    return True


class SdkScope(TaskScope):
    """Resident Claude Scope carried by the public SDK Task."""

    @property
    def interactive(self) -> bool:
        return self.instance.capabilities["version"] == APPROVAL_PROFILE["version"]

    async def invoke(self, hook: dict, payload: dict) -> tuple[int, bytes]:
        from .aw_scope import diagnostics

        native_block = (
            hook["event"] == "tool.before" and hook["on_error"] == "block"
            and payload.get("hook_event_name") == "PreToolUse"
        )
        try:
            # Submission owns its turn drain. Native PreToolUse needs the close
            # acknowledgement before it can recover from a failed blocking step.
            code, stdout, stderr = await self.invoke_native(
                hook, payload, drain_on_failure=hook["event"] != "input.submit" and not native_block
            )
        except BaseException as error:
            if not native_block:
                raise
            if not isinstance(error, AwError) or error.code != "sdk_provider_check_failed":
                await self.admission.task.abort_event(hook, payload)
                raise
            from .aw_invocations import settle

            try:
                await settle(self.admission.task.close_event(hook, payload))
                await self.validate()
            except Exception as cleanup_error:
                self.invalidate(cleanup_error)
                raise
            # ResidentBridge must still retire this invocation before replying.
            return 2, b'"AW could not confirm this tool check"'
        diagnostics(stderr)
        return code, stdout
