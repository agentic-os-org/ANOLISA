"""Own tool bodies and stream lifetimes at the native Toolkit dispatch seam."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from types import MethodType
from weakref import WeakSet, WeakValueDictionary

from agentscope.middleware import MiddlewareBase
from agentscope.tool import FunctionTool, ToolBase, Toolkit
from aw_sdk import AwError


def _bound_to(method, function, instance):
    return (
        isinstance(method, MethodType)
        and method.__func__ is function
        and method.__self__ is instance
    )


async def _close_toolkit(stream):
    # Toolkit.call_tool yields its final ToolResponse from a finally block.
    # Receive that terminal yield on early exit, then close the suspended frame.
    try:
        await stream.athrow(GeneratorExit())
    except (GeneratorExit, StopAsyncIteration):
        return
    await stream.aclose()


class ToolBindings:
    def __init__(self, carrier):
        self.carrier = carrier
        self.objects = WeakValueDictionary()
        self.installed = WeakValueDictionary()
        self.issued = WeakSet()
        self.closed = False

    def _install(self, obj, field, wrapper):
        wrapper._aw_tid_restore_instance = field in vars(obj)
        setattr(obj, field, wrapper)
        if getattr(obj, field) is not wrapper:
            raise AwError("tid_carrier_unsupported_tool")
        self.installed[id(obj), field] = wrapper
        self.objects[id(obj)] = obj

    def bind(self, toolkit):
        dispatch = getattr(toolkit, "call_tool", None)
        guarded = getattr(dispatch, "_aw_parser_bound", False)
        if guarded:
            # The resident guard captured the carrier's public dispatch at assembly.
            dispatch = getattr(dispatch, "__wrapped__", None)
        installed = self.installed.get((id(toolkit), "call_tool"))
        lookup = getattr(toolkit, "_get_available_tools", None)
        if installed is not None:
            if dispatch is not installed or lookup is not self.installed.get(
                (id(toolkit), "_get_available_tools")
            ):
                raise AwError("tid_carrier_unsupported_toolkit")
            return
        if guarded or not _bound_to(dispatch, Toolkit.call_tool, toolkit):
            raise AwError("tid_carrier_unsupported_toolkit")
        if not callable(lookup) or getattr(lookup, "_aw_tid_lookup", False):
            raise AwError("tid_carrier_unsupported_toolkit")

        selected = ContextVar("aw_tid_tool_call", default=None)

        @wraps(lookup)
        async def available(*args, **kwargs):
            call = selected.get()
            if call is not None:
                selected.set(None)
            entries = await lookup(*args, **kwargs)
            if not self.closed and call is not None and call.name in entries:
                self._bind_tool(entries[call.name].tool)
            return entries

        @wraps(dispatch)
        def tracked(tool_call, state):
            stream = dispatch(tool_call, state)
            if self.closed:
                return stream

            # Toolkit first resolves the active groups, then may look up
            # inactive tools for diagnostics. Only the first lookup dispatches.
            @contextmanager
            def select():
                nonlocal tool_call
                token = selected.set(tool_call)
                tool_call = None
                try:
                    yield
                finally:
                    selected.reset(token)

            return self.carrier.manage_stream(
                stream, enter=select, close=_close_toolkit
            )

        available._aw_tid_lookup = self
        self._install(toolkit, "_get_available_tools", available)
        self._install(toolkit, "call_tool", tracked)

    def _bind_tool(self, tool):
        if type(tool).__call__ is not ToolBase.__call__ or not _bound_to(
            tool.__call__, ToolBase.__call__, tool
        ):
            raise AwError("tid_carrier_unsupported_tool")
        call = getattr(tool, "call", None)
        field = (
            "_func"
            if isinstance(tool, FunctionTool)
            and _bound_to(call, FunctionTool.call, tool)
            else "call"
        )
        body = getattr(tool, field, None)
        if not callable(body):
            raise AwError("tid_carrier_unsupported_tool")
        wrapped = self.carrier.wrap(body)
        if wrapped is not body:
            self._install(tool, field, wrapped)
            self.issued.add(wrapped)

    async def close(self):
        self.carrier.close()
        self.closed = True
        for (key, field), installed in list(self.installed.items()):
            obj = self.objects.get(key)
            if obj is not None and getattr(obj, field, None) is installed:
                if installed._aw_tid_restore_instance:
                    setattr(obj, field, installed.__wrapped__)
                else:
                    delattr(obj, field)
        for wrapper in self.issued:
            wrapper._aw_tid_detach()
        self.issued.clear()
        self.installed.clear()
        self.objects.clear()


class Attribution(MiddlewareBase):
    def __init__(self, bindings, target, cwd, admission):
        self.admission = admission
        self.bindings, self.target, self.cwd = bindings, target, cwd

    def on_reply(self, agent, input_kwargs, next_handler):
        return self.bindings.carrier.manage_stream(next_handler(**input_kwargs))

    async def on_acting(self, agent, input_kwargs, next_handler):
        session = agent.state.session_id
        owner = await self.admission.owner(session) if self.admission else {}
        self.bindings.bind(agent.toolkit)
        carrier = self.bindings.carrier
        carrier.install_executor()
        bound = carrier.bind_request(
            session, adapter="qwenpaw", binding_id=self.target, cwd=self.cwd, **owner
        )
        stream = carrier.manage_stream(next_handler(**input_kwargs), enter=bound)
        try:
            async for item in stream:
                yield item
        finally:
            await stream.aclose()


# The native guard records the exact dispatcher during agent assembly. Install
# our public stream boundary inside that guard, before it captures the method.
_resident_bindings = set()
_resident_hook = None


def register_resident(bindings):
    from ._native import aw_native

    global _resident_hook
    if not _resident_bindings:
        original = aw_native.bind_toolkit

        @wraps(original)
        def bind(agent):
            for middleware in getattr(agent, "_acting_middlewares", ()):
                if (
                    isinstance(middleware, Attribution)
                    and middleware.bindings in _resident_bindings
                ):
                    middleware.bindings.bind(agent.toolkit)
            return original(agent)

        _resident_hook = aw_native.bind_toolkit = bind
    _resident_bindings.add(bindings)


def unregister_resident(bindings):
    from ._native import aw_native

    global _resident_hook
    _resident_bindings.discard(bindings)
    if not _resident_bindings and _resident_hook is not None:
        if aw_native.bind_toolkit is _resident_hook:
            aw_native.bind_toolkit = _resident_hook.__wrapped__
        _resident_hook = None
