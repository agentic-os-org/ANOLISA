"""Own tool bodies and stream lifetimes at the native Toolkit dispatch seam."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache, wraps
from hashlib import sha256
from inspect import getblock
from types import CodeType, FunctionType, MethodType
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


# SHA-256 of the dispatcher source blocks in QwenPaw 2.1.0 and 2.2.2.post1.
# Review new dispatch paths before updating these pins.
_DISPATCH_SOURCES = {
    "_policy_tool_call": {
        "c11dc797694697a64cd68a816cd07deef4312fed51e3ca0bce4403f7d64db7f2",
    },
    "DriverCapabilityTool.__call__": {
        "64bce264e4c2f249605c39fbc95fa7cbbb775460ae10b5443287a7c23d76e2cc",
    },
    "DriverManager.invoke_capability": {
        "b3d908ecda80cd080a421197c4bd9d9a5a8fec8989651bcebed3b8e77f1c42b4",
    },
    "DriverManager._get_handler": {
        "7f9d43f664b5befb05a1d0e2f3ae4ad86b9b51beab314513c20d54aa6edb6e45",
    },
    "parse_capability_id": {
        "a0a43590e5ae09b9643b6852de06da01da1d0c59ddbc392883e0bcb296db272e",
    },
    "MCPDriverHandler.invoke_capability": {
        "1e757c8dd9457a7d35479a7ac19a028878d2fd48d9cea6eae64a6efd1022a32f",
        "b176788ecaf932862e400c40d9a2f55e5dce74452b74d35f47942a0540faa940",
    },
    "MCPDriverHandler._guarded_execute": {
        "ec9e8267a417b04c5236711287638e5e15f857be18e97404ab889ae7556ab959",
    },
}


@cache
def _stock_dispatch(module, qualname):
    # Compile and hash the same snapshot. A loader may trust unchecked bytecode.
    try:
        spec = module.__spec__
        source = spec.loader.get_source(module.__name__)
        code = compile(
            source, spec.origin or module.__name__, "exec", dont_inherit=True
        )
        function = module
        for name in qualname.split("."):
            code = next(
                c
                for c in code.co_consts
                if isinstance(c, CodeType) and c.co_name == name
            )
            function = getattr(function, name)
        lines = source.splitlines(keepends=True)
        block = "".join(getblock(lines[code.co_firstlineno - 1 :]))
        digest = sha256(block.encode()).hexdigest()
    except (
        AttributeError,
        ImportError,
        OSError,
        StopIteration,
        SyntaxError,
        TypeError,
    ) as error:
        raise AwError("tid_carrier_unsupported_tool") from error
    if (
        digest not in _DISPATCH_SOURCES[qualname]
        or type(function) is not FunctionType
        or function.__code__ != code
        or function.__globals__ is not vars(module)
        or function.__module__ != module.__name__
        or function.__qualname__ != qualname
        or hasattr(function, "__wrapped__")
    ):
        raise AwError("tid_carrier_unsupported_tool")
    return function, function.__code__


def _verify_dispatch(module, qualname, dispatch):
    original, code = _stock_dispatch(module, qualname)
    if (
        dispatch is not original
        or dispatch.__code__ is not code
        or dispatch.__module__ != module.__name__
        or dispatch.__qualname__ != qualname
        or hasattr(dispatch, "__wrapped__")
    ):
        raise AwError("tid_carrier_unsupported_tool")


def _driver_target(tool):
    try:
        from qwenpaw.drivers import capabilities, manager as driver_manager
        from qwenpaw.drivers.handlers import mcp as mcp_handler
    except ImportError as error:
        raise AwError("tid_carrier_unsupported_tool") from error
    for module, qualname, target in (
        (
            driver_manager,
            "DriverManager.invoke_capability",
            getattr(driver_manager.DriverManager, "invoke_capability", None),
        ),
        (
            driver_manager,
            "DriverManager._get_handler",
            getattr(driver_manager.DriverManager, "_get_handler", None),
        ),
        (
            capabilities,
            "parse_capability_id",
            getattr(capabilities, "parse_capability_id", None),
        ),
        (
            mcp_handler,
            "MCPDriverHandler.invoke_capability",
            getattr(mcp_handler.MCPDriverHandler, "invoke_capability", None),
        ),
        (
            mcp_handler,
            "MCPDriverHandler._guarded_execute",
            getattr(mcp_handler.MCPDriverHandler, "_guarded_execute", None),
        ),
    ):
        _verify_dispatch(module, qualname, target)
    invoker = getattr(tool, "_invoker", None)
    manager = getattr(invoker, "__self__", None)
    capability = getattr(tool, "_capability", None)
    if (
        type(manager) is not driver_manager.DriverManager
        or not _bound_to(
            invoker, driver_manager.DriverManager.invoke_capability, manager
        )
        or not _bound_to(
            getattr(manager, "_get_handler", None),
            driver_manager.DriverManager._get_handler,
            manager,
        )
        or driver_manager.parse_capability_id is not capabilities.parse_capability_id
        or mcp_handler.parse_capability_id is not capabilities.parse_capability_id
        or type(capability) is not capabilities.DriverCapability
        or type(capability.capability_id) is not str
        or type(getattr(manager, "_handlers", None)) is not dict
    ):
        raise AwError("tid_carrier_unsupported_tool")
    try:
        _, name, _, _, _ = capabilities.parse_capability_id(capability.capability_id)
    except ValueError as error:
        raise AwError("tid_carrier_unsupported_tool") from error
    handler = manager._handlers.get(name)
    if (
        type(handler) is not mcp_handler.MCPDriverHandler
        or not _bound_to(
            getattr(handler, "invoke_capability", None),
            mcp_handler.MCPDriverHandler.invoke_capability,
            handler,
        )
        or not _bound_to(
            getattr(handler, "_guarded_execute", None),
            mcp_handler.MCPDriverHandler._guarded_execute,
            handler,
        )
    ):
        raise AwError("tid_carrier_unsupported_tool")
    return handler, "_execute"


def _body_target(tool):
    dispatch = type(tool).__call__
    if not _bound_to(tool.__call__, dispatch, tool):
        raise AwError("tid_carrier_unsupported_tool")
    if isinstance(tool, FunctionTool):
        if (
            dispatch is not ToolBase.__call__
            or type(tool).__init__ is not FunctionTool.__init__
        ):
            try:
                from qwenpaw.governance import tool_adapter
            except ImportError:
                tool_adapter = None
            # PolicyGuardedTool creates a fresh subclass for each wrapped function.
            if dispatch is getattr(tool_adapter, "_policy_tool_call", None):
                _verify_dispatch(tool_adapter, "_policy_tool_call", dispatch)
            elif dispatch is not ToolBase.__call__ or type(tool).__init__ is getattr(
                tool_adapter, "_policy_tool_init", None
            ):
                raise AwError("tid_carrier_unsupported_tool")
        return (
            tool,
            "_func"
            if _bound_to(getattr(tool, "call", None), FunctionTool.call, tool)
            else "call",
        )

    try:
        from qwenpaw.drivers.adapters import agentscope_tool
    except ImportError:
        agentscope_tool = None
    if agentscope_tool and type(tool) is getattr(
        agentscope_tool, "DriverCapabilityTool", None
    ):
        _verify_dispatch(agentscope_tool, "DriverCapabilityTool.__call__", dispatch)
        return _driver_target(tool)
    if dispatch is not ToolBase.__call__:
        raise AwError("tid_carrier_unsupported_tool")
    return tool, "call"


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
        target, field = _body_target(tool)
        body = getattr(target, field, None)
        if not callable(body):
            raise AwError("tid_carrier_unsupported_tool")
        wrapped = self.carrier.wrap(body)
        if wrapped is not body:
            self._install(target, field, wrapped)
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
