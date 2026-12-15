"""Attach an application-owned Gateway and hold its first protected tool."""

import asyncio
from contextvars import ContextVar
import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event, Lock, Thread
import time

from .aw_gateway_lifecycle import remaining

LOG = logging.getLogger(__name__)
_current_turn = ContextVar("aw_hermes_turn", default=None)


class Attachment:
    def __init__(self, config, ctx, load, verify_hooks):
        self.config = config
        self.binary = os.environ.get("AW_HERMES_GATEWAY_BINARY", "/usr/bin/aw")
        self.target = os.environ.get("AW_HERMES_GATEWAY_TARGET", "hermes")
        self.wait_option = os.environ.get("AW_HERMES_GATEWAY_WAIT_MS", "3000")
        self.wait_ms = 3000
        self.ctx, self.load, self.verify_hooks = ctx, load, verify_hooks
        self.settled = Event()
        self.pending_release = None
        self.thread = None
        self.launch = None
        self._lock = Lock()
        self._closing = False
        self._retry_start = False
        self._preparations = set()

    def install(self, install_guards, add_turn, remove_turn, idle):
        from gateway import run_runtime

        publish = run_runtime.publish_gateway_runtime_ready
        settle = run_runtime.settle_gateway_runtime

        def ready(runner):
            if runner.config.multiplex_profiles:
                raise RuntimeError("AW Hermes attach requires a dedicated Gateway profile")
            install_guards()
            publish(runner)
            self.start()

        async def shutdown(runner, budget=None, reason=None):
            await settle(runner, budget, reason)
            await asyncio.to_thread(self.close, idle)

        install_turns(lambda *ids: Turn(self, *ids), add_turn, remove_turn)
        run_runtime.publish_gateway_runtime_ready = ready
        run_runtime.settle_gateway_runtime = shutdown

    def start(self):
        with self._lock:
            if self._closing:
                return
            if self.thread is not None and not (self.settled.is_set() and self._retry_start):
                return
            self._retry_start = False
            self.settled.clear()
            self.thread = Thread(target=self.prepare, name="aw-hermes-attach", daemon=True)
            self.thread.start()

    def prepare(self):
        started = time.monotonic_ns()
        LOG.info("AW Hermes attach started ns=%d", started)
        try:
            wait_ms = int(self.wait_option)
            if not (Path(self.config).is_absolute() and Path(self.binary).is_absolute()
                    and 100 <= wait_ms <= 60000):
                raise ValueError("invalid AW Hermes Gateway attach options")
            self.wait_ms = wait_ms
            self.launch = self.register(Path.cwd().resolve(), 90)
            LOG.info("AW Hermes attach ready ns=%d", time.monotonic_ns())
        except Exception:
            LOG.error("AW Hermes Gateway attachment failed; tools remain blocked")
        finally:
            self.settled.set()

    def lifecycle_events(self):
        if not self.settled.is_set():
            self.settled.wait(remaining(self.wait_ms / 1000))
        return self.launch[1].get("workspace_lifecycle", ()) if self.launch else ()

    def register(self, cwd, timeout):
        from hermes_cli.plugins import _resolve_hook_callback_timeout
        from .aw_identity import runtime_revision
        from hermes_constants import get_hermes_home

        callback_timeout = _resolve_hook_callback_timeout()
        profile = get_hermes_home().resolve()
        revision = runtime_revision()
        with self._lock:
            if self._closing:
                raise RuntimeError("AW Hermes Gateway is stopping")
            try:
                child = subprocess.Popen(
                    [self.binary, "instance", "prepare", "--config", self.config, "--agent",
                     self.target, "--native-profile", str(profile), "--gateway-revision", revision,
                     "--gateway-hook-timeout", str(callback_timeout)],
                    cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError:
                # Only a failed spawn proves the registration was never submitted.
                self._retry_start = True
                raise
            self._preparations.add(child)
        try:
            out, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.cancel(child)
            raise
        finally:
            with self._lock:
                self._preparations.discard(child)
        if child.returncode:
            raise RuntimeError("AW native registration failed")
        receipt = json.loads(out)
        binding_path = receipt["binding"]
        try:
            path = receipt["environment"]["AW_HERMES_LAUNCH"]
            launch = self.load(path)
            if (Path(launch["binary"]) != Path(self.binary).resolve() or launch["binding"] != binding_path
                    or Path(launch["cwd"]) != cwd or Path(launch["profile"]) != profile
                    or launch["revision"] != revision or launch["submissions"]):
                raise ValueError("AW Hermes Gateway launch identity differs")
            if (callback_timeout > 0 and {"session.start", "turn.stop"}.intersection(
                    launch.get("workspace_lifecycle", ()))
                    and callback_timeout < self.wait_ms / 1000 + 60):
                raise ValueError("Hermes lifecycle callbacks require the Gateway attach wait "
                                 "plus 60 seconds or an unlimited hook_callback_timeout")
            self.verify_hooks()
            self.lifecycle(binding_path, "ready")
            return path, launch
        except Exception:
            self.release(binding_path)
            raise

    @staticmethod
    def cancel(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        child.communicate()

    def lifecycle(self, binding, phase, key=""):
        subprocess.run(
            [self.binary, "bridge", "--adapter", "hermes", "--binding", binding],
            input=json.dumps({"phase": phase, "key": key, "pid": os.getpid()}).encode(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)

    def release(self, binding):
        try:
            subprocess.run([self.binary, "instance", "release", "--binding", binding],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=12, check=True)
        except (OSError, subprocess.SubprocessError):
            LOG.warning("AW Hermes binding cleanup was not confirmed")

    def workspace(self, action, binding, timeout, value=None):
        return subprocess.run(
            [self.binary, "bridge", "--adapter", "hermes", "--binding", binding,
             "--gateway-scope", action],
            input=json.dumps(value).encode() if value is not None else b"",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout

    def close(self, idle):
        with self._lock:
            self._closing = True
            for child in self._preparations:
                if child.poll() is None:
                    child.terminate()
        if self.thread is not None:
            self.thread.join(timeout=5)
        if self.settled.is_set() and self.launch is not None and idle():
            self.release(self.launch[1]["binding"])
            with self._lock:
                pending, self.pending_release = self.pending_release, None
            if pending is not None:
                pending.close()

    def retire_workspace(self, scope):
        # Retry one private receipt after another turn drains. Root release also
        # drains all children, including any whose individual reply was lost.
        pending = None
        if scope is not None:
            try:
                self.workspace("close", scope.name, 10)
            except Exception:
                LOG.warning("AW Hermes workspace release pending")
                pending = scope
            else:
                scope.close()
        with self._lock:
            if self._closing and pending is not None:
                pending.close()
                pending = None
            previous, self.pending_release = self.pending_release, pending
        if previous is not None:
            try:
                self.workspace("close", previous.name, 10)
            except Exception:
                LOG.warning("AW Hermes workspace cleanup deferred to root release")
            finally:
                previous.close()


def install_turns(make_turn, add_turn, remove_turn):
    from gateway import session_finite, session_runtime_workers
    from gateway.session_managed_worker import managed_policy

    execute = session_finite.execute_finite_admission
    start_worker = session_runtime_workers.start_turn_worker

    def track_worker(runner, worker, holder, run_sync):
        start_worker(runner, worker, holder, run_sync)
        turn = _current_turn.get()
        if turn is not None:
            turn.workers.append(worker.worker_done)

    async def protected(authority, ref, row):
        # Keep refusal inside Hermes' native claim and settlement boundary.
        if managed_policy(authority, ref) is not None:
            raise RuntimeError("AW Hermes attach does not support out-of-process turns")
        turn = make_turn(ref.session_id, row.get("request_id") or row["admission_id"],
                         row["admission_id"])
        add_turn(turn)
        token = _current_turn.set(turn)
        try:
            return await execute(authority, ref, row)
        finally:
            _current_turn.reset(token)

            async def finish():
                # Cancelling a Gateway waiter does not stop its executor thread.
                while any(not worker.is_set() for worker in turn.workers):
                    await asyncio.sleep(.05)
                # A drained turn owns a private receipt. Retire the mapping before
                # waiting on AW so a slow release cannot reject the next native turn.
                await asyncio.to_thread(turn.seal)
                remove_turn(turn)
                try:
                    await asyncio.to_thread(turn.finish)
                except Exception:
                    LOG.warning("AW Hermes attachment release was not confirmed")

            cleanup = session_runtime_workers.track_mutation(authority, finish())
            try:
                await asyncio.wait_for(asyncio.shield(cleanup), 5)
            except TimeoutError:
                LOG.warning("AW Hermes turn cleanup is still waiting for native completion")

    session_finite.execute_finite_admission = protected
    session_runtime_workers.start_turn_worker = track_worker
    return lambda: (session_finite.execute_finite_admission is protected and
                    session_runtime_workers.start_turn_worker is track_worker)


class Turn:
    def __init__(self, owner, session, request, admission):
        self.owner, self.session, self.request, self.admission = owner, session, request, admission
        self.lock = Lock()
        self.workers = []
        self.binding = None
        self.scope = None
        self.attempted = False
        self.finished = False

    def workspace(self):
        cwd = self.owner.ctx.session_cwd()
        if not cwd or not Path(cwd).is_absolute():
            raise ValueError("Hermes Gateway requires an absolute session workspace")
        return str(Path(cwd).resolve(strict=True))

    def resolve(self, make_binding):
        with self.lock:
            if self.finished:
                raise RuntimeError("AW Hermes Gateway turn has finished")
            if not self.attempted:
                self.attempted = True
                self.admit(make_binding)
            if self.binding is None:
                raise RuntimeError("AW Hermes attachment is unavailable")
            return self.binding

    @classmethod
    def observe_close(cls, owner, session, cwd, event, native):
        # The native finalizer has the session ID, but no active turn or workspace context.
        from .aw_gateway import Binding
        if event not in owner.lifecycle_events():
            return
        closing = cls(owner, session, "", "")
        try:
            closing.admit(Binding, workspace=cwd)
            if closing.binding is None:
                raise RuntimeError("AW Hermes session close could not be admitted")
            closing.binding.observe(event, native)
        finally:
            try:
                closing.finish()
            except Exception:
                LOG.warning("AW Hermes session release was not confirmed")

    def admit(self, make_binding, workspace=None):
        started = time.monotonic_ns()
        # Reserve the maximum reloadable event budget (55 s) and bridge cleanup (4 s).
        wait = self.owner.wait_ms / 1000
        deadline = time.monotonic() + remaining(wait, reserve=59)
        if self.owner.launch is None and self.owner.settled.is_set() and self.owner._retry_start:
            self.owner.start()
        self.owner.settled.wait(max(0, deadline - time.monotonic()))
        try:
            if self.owner.launch is None:
                return
            cwd = Path(workspace or self.workspace())
            path, launch = self.owner.launch
            left = deadline - time.monotonic()
            if left <= 0:
                return
            receipt = self.owner.workspace("open", launch["binding"], left, str(cwd))
            # Keep the Scope private to the plugin and its callback subprocesses.
            self.scope = tempfile.NamedTemporaryFile(
                prefix="workspace-", dir=Path(launch["binding"]).parent)
            self.scope.write(receipt)
            self.scope.flush()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            options = {}
            events = launch.get("workspace_lifecycle", [])
            if events or launch.get("reloadable"):
                reply = json.loads(self.owner.workspace("activate-lifecycle", self.scope.name, left, events))
                self.scope.seek(0)
                self.scope.truncate()
                self.scope.write(json.dumps(reply["binding"]).encode())
                self.scope.flush()
                options["lifecycle_hooks"] = reply["hooks"]
                options["result_plan"] = reply["result_plan"]
                if "before_plan" in reply:
                    options["before_plan"] = reply["before_plan"]
            else:
                self.owner.workspace("activate", self.scope.name, left)
            binding = make_binding(path, launch, self.owner.ctx, self.owner.load,
                                   workspace=cwd, scope=self.scope.name, **options)
            binding.identity = self.session
            binding.request_id, binding.admission_id = self.request, self.admission
            if workspace is None:
                binding.check()
            self.binding = binding
        except (OSError, ValueError, LookupError, RuntimeError, subprocess.SubprocessError):
            raise RuntimeError("AW Hermes request could not be admitted") from None
        finally:
            LOG.info("AW Hermes first tool wait start_ns=%d end_ns=%d ready=%s",
                     started, time.monotonic_ns(), self.binding is not None)

    def seal(self):
        with self.lock:
            self.finished = True

    def finish(self):
        self.seal()
        self.owner.retire_workspace(self.scope)
