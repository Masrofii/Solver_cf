"""forward_drain.py -- fast path: don't download at all, forward the file.

If FORWARD_BOT_USERNAME is set, queued `forward` rows are copied to that
receiver account with a second Pyrogram client.  Zero bandwidth on our side,
the receiver does the pulling.  Anything that cannot be forwarded is marked
back to `queued` so the slow path can pick it up later.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Dict, Optional

import db_dump

BATCH = 50


async def _copy_one(client: Any, receiver: str, job: Dict[str, Any]) -> Dict[str, Any]:
    ref = job.get("item_ref") or ""
    chat_part, _, msg_part = ref.partition(":")
    if not chat_part.isdigit() or not msg_part.isdigit():
        return {"ok": False, "error": "bad item_ref"}
    try:
        sent = await client.copy_message(
            chat_id=receiver, from_chat_id=int(chat_part),
            message_id=int(msg_part), disable_notification=True,
        )
        return {"ok": True, "message_id": getattr(sent, "id", None)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


async def forward_batch(client: Any, receiver: str, n: int = BATCH,
                        worker_id: Optional[str] = None) -> Dict[str, Any]:
    worker_id = worker_id or f"fwd_{db_dump.host_tag()}_{os.getpid()}"
    batch = db_dump.claim_queue_batch(n=n, worker_id=worker_id, kinds=["forward"])
    ok = 0
    errors = []
    for job in batch:
        res = await _copy_one(client, receiver, job)
        if res["ok"]:
            ok += 1
            db_dump.mark_queue_done_and_ingested(job["id"], [], source="forwarded")
        else:
            errors.append(res.get("error"))
            db_dump.mark_queue_requeued(
                job["id"], f"forward failed: {res.get('error')}")
    return {"claimed": len(batch), "forwarded": ok, "errors": errors[:5]}


def enqueue_forward(chat_id: int, message_id: int, label: str = "") -> int:
    return db_dump.enqueue(f"forward:{chat_id}:{message_id}", kind="forward",
                           ref=f"{chat_id}:{message_id}", )


def run_forever(receiver: Optional[str] = None, idle_sleep: float = 3.0,
                max_batches: Optional[int] = None) -> None:  # pragma: no cover
    """Claim forward rows and copy them to the receiver bot, forever."""
    import tg_downloader

    receiver = receiver or (os.environ.get("FORWARD_BOT_USERNAME") or "").strip()
    if not receiver:
        raise SystemExit("FORWARD_BOT_USERNAME not set")
    worker_id = f"fwd_{db_dump.host_tag()}_{os.getpid()}"

    async def _loop() -> None:
        client = tg_downloader.user_client("forwarder")
        batches = 0
        async with client:
            while True:
                stats = await forward_batch(client, receiver, worker_id=worker_id)
                batches += 1
                if stats["claimed"]:
                    print(f"[forward] {stats['forwarded']}/{stats['claimed']} copied"
                          f" → {receiver}", flush=True)
                else:
                    await asyncio.sleep(idle_sleep)
                if max_batches and batches >= max_batches:
                    return

    asyncio.run(_loop())


def main() -> None:  # pragma: no cover - worker entrypoint
    run_forever()


if __name__ == "__main__":  # pragma: no cover
    main()
