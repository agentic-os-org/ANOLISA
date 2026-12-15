"""Pinned Scroll compression and per-reply dispatch ownership."""

from unittest.mock import AsyncMock, Mock
from native_resident_support import *
from agentscope.message import UserMsg
from qwenpaw.agents.context.scroll import manager as scroll


class CompactionResidentTests(NativeFixture):
    def scroll_agent(self):
        hooks = [{"event": "compact.before", "step": "observe", "on_error": "report"}]
        middleware, agent, _ = self.setup_agent(None, hooks=hooks)
        manager = scroll.ScrollContextManager(history=None, session_id="session")
        agent._context_manager = manager
        agent.state.reply_id = "native-reply"
        agent.state.context = [UserMsg("user", "current")]
        agent.context_config = SimpleNamespace(trigger_ratio=0.75, reserve_ratio=0.1)
        agent.model = SimpleNamespace(context_size=10000)
        agent._prepare_model_input = AsyncMock(return_value={})
        manager._persist_guarded_async = AsyncMock(return_value=True)
        manager._count_model_input_tokens = AsyncMock(return_value=7800)
        self.calls = []

        async def invoke(payload):
            self.assertEqual(payload["session_id"], "session")
            self.assertEqual(payload["turn_id"], "native-reply")
            self.calls.append(payload["compaction"]["trigger"])
            return 0, b"", b""

        middleware.evaluate = lambda *_: SimpleNamespace(_invoke=invoke)
        middleware.agent, middleware.session = agent, "session"
        agent._compress_context_middlewares = [middleware]

        async def compress(**kwargs):
            await manager.compress(agent, **kwargs)

        agent._compress_context_impl = compress
        return agent, manager

    async def test_scroll_empty_candidates_are_silent_even_above_threshold(self):
        agent, manager = self.scroll_agent()
        manager._count_model_input_tokens.side_effect = [100, 7500, 7800, 7800]
        for _ in range(4):
            await Agent.compress_context(agent)
            self.assertEqual(manager.last_compress["folded"], 0)
            self.assertEqual(manager.last_compress["evicted"], 0)
        self.assertEqual(self.calls, [])
        self.assertNotIn("_batch_fold_completed_tool_results", vars(manager))
        self.assertNotIn("_update_continuation_summary", vars(manager))

    async def test_scroll_observes_once_before_fold_or_nonempty_summary(self):
        for fold, summary in ((True, False), (True, True), (False, True)):
            with self.subTest(fold=fold, summary=summary):
                agent, manager = self.scroll_agent()
                older = UserMsg("user", "old")
                tail = agent.state.context[:]
                agent.state.context.insert(0, older)
                manager._tool_result_fold_candidates = Mock(
                    return_value=[(0, 0, {}, "stub")] if fold else [])
                manager._replace_tool_result_with_pointer = lambda *_: self.calls.append("fold")
                manager._live_tokens = AsyncMock(side_effect=[7800, 100] if fold and summary else [100])
                manager._index_evicted = Mock()
                manager._rebuild_context = Mock()
                manager._prune_bookkeeping_to_live_context = Mock()

                async def summarize(current, middle, **kwargs):
                    self.assertEqual(middle, [older])
                    self.calls.append("summary")

                manager._update_continuation_summary = summarize
                with patch.object(scroll.as_internals, "split_for_compression",
                                  AsyncMock(return_value=([older], tail))):
                    await Agent.compress_context(agent)
                self.assertEqual(self.calls, ["automatic"] + ["fold"] * fold + ["summary"] * summary)
                self.assertIs(manager._update_continuation_summary, summarize)

    async def test_scroll_preserves_failure_and_custom_manager_dispatch(self):
        agent, manager = self.scroll_agent()
        manager._tool_result_fold_candidates = Mock(return_value=[(0, 0, {}, "stub")])

        async def fold(agent, *, tokens):
            self.calls.append("fold")
            return 1, 100

        manager._batch_fold_completed_tool_results = fold
        middleware = agent._compress_context_middlewares[0]
        middleware.evaluate = lambda *_: SimpleNamespace(_invoke=AsyncMock(side_effect=TimeoutError))
        with self.assertLogs(level="ERROR"):
            await Agent.compress_context(agent)
        self.assertIs(manager._batch_fold_completed_tool_results, fold)

        agent._context_manager = SimpleNamespace(_batch_fold_completed_tool_results=fold)

        async def custom(**kwargs):
            await agent._context_manager._batch_fold_completed_tool_results(agent, tokens=9000)

        agent._compress_context_impl = custom
        await Agent.compress_context(agent)
        self.assertEqual(self.calls, ["fold", "fold"])
