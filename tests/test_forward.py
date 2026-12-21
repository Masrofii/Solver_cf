"""Forward fast-path: copies instead of downloads, and falls back safely."""

from __future__ import annotations

import asyncio
import unittest

from _util import TempDB
import db_dump
import forward_drain


class StubClient:
    """Records copy_message calls instead of touching Telegram."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = []

    async def copy_message(self, **kwargs):
        if self.fail:
            raise RuntimeError("CHAT_FORWARDS_RESTRICTED")
        self.calls.append(kwargs)

        class Sent:
            id = 1

        return Sent()


class TestForwardPath(unittest.TestCase):
    def test_copies_only_forward_rows(self):
        with TempDB():
            forward_drain.enqueue_forward(111, 222)
            forward_drain.enqueue_forward(333, 444)
            db_dump.enqueue("/tmp/a.txt", kind="file")  # must not be claimed

            client = StubClient()
            stats = asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))

            self.assertEqual(stats["claimed"], 2)
            self.assertEqual(stats["forwarded"], 2)
            self.assertEqual(len(client.calls), 2)
            self.assertTrue(all(c["chat_id"] == "receiver_bot" for c in client.calls))
            self.assertEqual(db_dump.queue_stats()["done"], 2)

            # nothing left to hand out
            again = asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))
            self.assertEqual(again["claimed"], 0)

    def test_failure_requeues_then_park_after_cap(self):
        with TempDB():
            forward_drain.enqueue_forward(7, 7)
            client = StubClient(fail=True)

            asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))
            self.assertEqual(db_dump.queue_stats()["queued"], 1)

            asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))
            self.assertEqual(db_dump.queue_stats()["queued"], 1)

            # third attempt: no more bouncing, it parks as failed and is visible
            asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))
            stats = db_dump.queue_stats()
            self.assertEqual((stats["queued"], stats["failed"]), (0, 1))

            self.assertEqual(
                asyncio.run(forward_drain.forward_batch(client, "receiver_bot"))["claimed"], 0
            )


if __name__ == "__main__":
    unittest.main()
