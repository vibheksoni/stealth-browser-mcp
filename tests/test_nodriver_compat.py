"""Tests for nodriver compatibility patches."""

import asyncio
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nodriver import cdp
from nodriver.core.connection import ProtocolException, Transaction

from stealth_browser_mcp.browser_manager import BrowserManager
from stealth_browser_mcp.models import BrowserOptions

RUN_BROWSER_TESTS = os.getenv("STEALTH_BROWSER_TESTS", "").strip().lower() in {"1", "true", "yes"}


class LateReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_after_cancel_is_dropped(self):
        for reply in ({"result": {}}, {"error": {"code": -1, "message": "late"}}):
            with self.subTest(reply=reply):
                transaction = Transaction(cdp.page.stop_loading())
                transaction.cancel()
                transaction(**reply)
                self.assertTrue(transaction.cancelled())

    async def test_pending_replies_still_complete(self):
        transaction = Transaction(cdp.target.create_target("about:blank"))
        transaction(result={"targetId": "abc"})
        self.assertEqual(await transaction, "abc")

        failed = Transaction(cdp.page.stop_loading())
        failed(error={"code": -1, "message": "failed"})
        with self.assertRaises(ProtocolException):
            await failed


@unittest.skipUnless(
    RUN_BROWSER_TESTS,
    "Set STEALTH_BROWSER_TESTS=1 to run tests that launch a real browser.",
)
class LateReplyBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_tab_works_after_a_command_times_out(self):
        manager = BrowserManager()
        instance = await manager.spawn_browser(BrowserOptions(headless=True))
        try:
            tab = await manager.get_tab(instance.instance_id)
            slow = cdp.runtime.evaluate(
                "new Promise(resolve => setTimeout(resolve, 600))", await_promise=True
            )
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(tab.send(slow), 0.2)
            await asyncio.sleep(1)
            self.assertEqual(await asyncio.wait_for(tab.evaluate("1 + 1"), 5), 2)
        finally:
            await manager.close_instance(instance.instance_id)


if __name__ == "__main__":
    unittest.main()
