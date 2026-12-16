"""Capabilities and admission for application-owned language sources."""

import unittest

from aw_sdk import AwError, sources


class SourceProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_presenter_uses_the_default_event_set(self) -> None:
        options = {"on_approval_requested": lambda *_: "cancelled"}
        defaults = list(sources.DEFAULT_EVENTS)
        expected = sources.source_capabilities(**options)
        self.assertIn("ask", expected["events"]["permission.request"])
        for events in (
            defaults,
            [*reversed(defaults), "tool.before"],
            [*defaults, "permission.request"],
        ):
            with self.subTest(events=events):
                self.assertEqual(
                    sources.source_capabilities(events, **options), expected
                )
        self.assertNotIn(
            "permission.request", sources.source_capabilities(defaults)["events"]
        )

    async def test_permission_session_respects_source_events(self) -> None:
        options = {
            "endpoint": "/tmp/unused.sock",
            "target": "app",
            "on_approval_requested": lambda *_: "cancelled",
        }
        source = sources.LanguageSource.create(
            events=list(sources.DEFAULT_EVENTS), **options
        )
        self.addAsyncCleanup(source.close)
        async with source.session(events=["permission.request"]) as session:
            self.assertEqual(session.events, ("permission.request",))

        for event in ("tool.before", "tool.after"):
            with self.subTest(event=event):
                narrow = sources.LanguageSource.create(events=[event], **options)
                self.addAsyncCleanup(narrow.close)
                declared = narrow.instance.capabilities["events"]
                self.assertEqual("ask" in declared[event], event == "tool.before")
                with self.assertRaisesRegex(AwError, "admission_event_unavailable"):
                    narrow.session(events=["permission.request"])
