# SPDX-License-Identifier: Apache-2.0
"""Regression tests for redirect validation in crawl_docs.get_page_content()."""

from __future__ import annotations

import contextlib
import io
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

import test_crawl_docs as support  # noqa: E402


class _RedirectResponse(support._FakeResponse):
    def __init__(self, status_code: int, location: str | None = None, **kwargs) -> None:
        super().__init__(status_code=status_code, **kwargs)
        self.headers = {"Location": location} if location is not None else {}


class CrawlDocsRedirectValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()

    def _public_addrinfo(self, host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def test_rejects_non_https_and_non_public_redirects(self) -> None:
        bad_targets = [
            "http://help.aliyun.com/zh/alinux/faq",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://169.254.169.254/latest/meta-data/",
            "https://127.0.0.1/admin",
            "https://10.0.0.5/internal",
            "https://[::1]/admin",
            "https://[::ffff:127.0.0.1]/admin",
            "https://user:pass@docs.example.com/page",
        ]
        for target in bad_targets:
            with self.subTest(target=target):
                final_urls: dict[str, str] = {}
                with (
                    mock.patch.object(
                        self.crawl_docs.requests,
                        "get",
                        return_value=_RedirectResponse(302, target),
                    ) as get_mock,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    result = self.crawl_docs.get_page_content("/zh/alinux/faq", final_urls)
                self.assertIsNone(result)
                self.assertEqual(final_urls, {})
                self.assertEqual(get_mock.call_count, 1)
                self.assertIs(get_mock.call_args.kwargs.get("allow_redirects"), False)

    def test_rejects_hostname_resolving_to_private_ip(self) -> None:
        final_urls: dict[str, str] = {}
        private_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 443))]
        with (
            mock.patch.object(
                self.crawl_docs.requests,
                "get",
                return_value=_RedirectResponse(302, "https://internal.example/doc"),
            ) as get_mock,
            mock.patch.object(self.crawl_docs.socket, "getaddrinfo", return_value=private_info),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = self.crawl_docs.get_page_content("/zh/alinux/faq", final_urls)
        self.assertIsNone(result)
        self.assertEqual(final_urls, {})
        self.assertEqual(get_mock.call_count, 1)

    def test_follows_public_https_redirect_and_records_final_url(self) -> None:
        target = "https://docs.example.com/v2/faq"
        final_urls: dict[str, str] = {}
        responses = [
            _RedirectResponse(302, target),
            support._FakeResponse(200, "<html>ok</html>", url=target),
        ]
        with (
            mock.patch.object(self.crawl_docs.requests, "get", side_effect=responses) as get_mock,
            mock.patch.object(
                self.crawl_docs.socket, "getaddrinfo", side_effect=self._public_addrinfo
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = self.crawl_docs.get_page_content("/zh/alinux/faq", final_urls)
        self.assertEqual(result, "<html>ok</html>")
        self.assertEqual(final_urls["/zh/alinux/faq"], target)
        self.assertEqual(get_mock.call_count, 2)
        for call in get_mock.call_args_list:
            self.assertIs(call.kwargs.get("allow_redirects"), False)

    def test_rejects_missing_location_and_excessive_redirects(self) -> None:
        with (
            mock.patch.object(
                self.crawl_docs.requests, "get", return_value=_RedirectResponse(302, None)
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(self.crawl_docs.get_page_content("/zh/alinux/faq"))

        loop_responses = [
            _RedirectResponse(302, f"https://docs.example.com/hop-{i}")
            for i in range(self.crawl_docs.MAX_REDIRECTS + 2)
        ]
        with (
            mock.patch.object(
                self.crawl_docs.requests, "get", side_effect=loop_responses
            ) as get_mock,
            mock.patch.object(
                self.crawl_docs.socket, "getaddrinfo", side_effect=self._public_addrinfo
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(self.crawl_docs.get_page_content("/zh/alinux/faq"))
        self.assertEqual(get_mock.call_count, self.crawl_docs.MAX_REDIRECTS + 1)

    def test_rejected_redirect_credentials_never_appear_in_output_or_write_page(self) -> None:
        user_marker = "redirect-user-sentinel"
        pass_marker = "redirect-pass-sentinel"
        credentialed_targets = [
            f"https://{user_marker}:{pass_marker}@docs.example.com/page\n",
            f"http://{user_marker}:{pass_marker}@docs.example.com/page",
            f"https://{user_marker}:{pass_marker}@docs.example.com/page",
            f"https://{user_marker}:{pass_marker}@127.0.0.1/admin",
            f"javascript:{user_marker}:{pass_marker}@evil",
            f"{user_marker}:{pass_marker}@docs.example.com/page",
            f"https://[fe80::1%{user_marker}:{pass_marker}]/admin",
            f"https://[::1%25{user_marker}:{pass_marker}]/admin",
            f"https://[{user_marker}:{pass_marker}%25zone]/admin",
            f"https://[%25{user_marker}:{pass_marker}]/admin",
            f"https://{user_marker}%25{pass_marker}.example/admin",
            f"https://[bad{user_marker}:{pass_marker}/admin",
            f"https://docs.example.com:{user_marker}:{pass_marker}/page",
        ]
        for target in credentialed_targets:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                final_urls: dict[str, str] = {}
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with (
                    mock.patch.object(
                        self.crawl_docs.requests,
                        "get",
                        return_value=_RedirectResponse(302, target),
                    ),
                    contextlib.redirect_stdout(stdout_buf),
                    contextlib.redirect_stderr(stderr_buf),
                ):
                    result = self.crawl_docs.get_page_content("/zh/alinux/faq", final_urls)
                self.assertIsNone(result)
                self.assertEqual(final_urls, {})
                combined = stdout_buf.getvalue() + stderr_buf.getvalue()
                self.assertNotIn(user_marker, combined)
                self.assertNotIn(pass_marker, combined)

                # Also verify through crawl_all_docs() that no page is written.
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with (
                    mock.patch.object(
                        self.crawl_docs, "DOC_URLS", [("faq", "/zh/alinux/faq")]
                    ),
                    mock.patch.object(
                        self.crawl_docs.requests,
                        "get",
                        return_value=_RedirectResponse(302, target),
                    ),
                    mock.patch.object(self.crawl_docs.time, "sleep"),
                    contextlib.redirect_stdout(stdout_buf),
                    contextlib.redirect_stderr(stderr_buf),
                ):
                    summary = self.crawl_docs.crawl_all_docs(directory)
                self.assertEqual(summary["failed_count"], 1)
                self.assertFalse((Path(directory) / "faq.md").exists())
                combined = stdout_buf.getvalue() + stderr_buf.getvalue()
                self.assertNotIn(user_marker, combined)
                self.assertNotIn(pass_marker, combined)

    def test_missing_location_after_query_hop_omits_query_marker(self) -> None:
        query_marker = "redirect-query-sentinel"
        hop_url = f"https://docs.example.com/v2/faq?token={query_marker}"
        responses = [
            _RedirectResponse(302, hop_url),
            _RedirectResponse(302, None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            final_urls: dict[str, str] = {}
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(self.crawl_docs.requests, "get", side_effect=responses),
                mock.patch.object(
                    self.crawl_docs.socket, "getaddrinfo", side_effect=self._public_addrinfo
                ),
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
            ):
                result = self.crawl_docs.get_page_content("/zh/alinux/faq", final_urls)
            self.assertIsNone(result)
            self.assertEqual(final_urls, {})
            combined = stdout_buf.getvalue() + stderr_buf.getvalue()
            self.assertNotIn(query_marker, combined)

            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(self.crawl_docs, "DOC_URLS", [("faq", "/zh/alinux/faq")]),
                mock.patch.object(
                    self.crawl_docs.requests,
                    "get",
                    side_effect=[_RedirectResponse(302, hop_url), _RedirectResponse(302, None)],
                ),
                mock.patch.object(
                    self.crawl_docs.socket, "getaddrinfo", side_effect=self._public_addrinfo
                ),
                mock.patch.object(self.crawl_docs.time, "sleep"),
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
            ):
                summary = self.crawl_docs.crawl_all_docs(directory)
            self.assertEqual(summary["failed_count"], 1)
            self.assertFalse((Path(directory) / "faq.md").exists())
            combined = stdout_buf.getvalue() + stderr_buf.getvalue()
            self.assertNotIn(query_marker, combined)


if __name__ == "__main__":
    unittest.main()
