"""Lightweight Intervals.icu sync and email notification worker."""

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "training-coach-agent"))

from dotenv import load_dotenv

load_dotenv()

from activity_notifications import ActivityNotificationWorker
from agent_memory import SupabaseAgentMemory
from sync_pipeline import build_pipeline_from_env


def _sync(activity_id: str | None = None) -> None:
    pipeline = build_pipeline_from_env(generate_embeddings=False)
    try:
        if activity_id is None:
            pipeline.sync_activities(days_back=2)
        else:
            pipeline.sync_activity(activity_id)
    finally:
        pipeline.close()


async def main() -> None:
    config = {
        "api_key": os.getenv("RESEND_API_KEY", "").strip(),
        "sender": os.getenv("WEEKLY_RECAP_EMAIL_FROM", "").strip(),
        "recipient": os.getenv("WEEKLY_RECAP_EMAIL_TO", "").strip(),
    }
    if not all(config.values()):
        raise ValueError("RESEND_API_KEY, WEEKLY_RECAP_EMAIL_FROM, and WEEKLY_RECAP_EMAIL_TO are required")
    if not all(os.getenv(name) for name in ("INTERVALS_ATHLETE_ID", "INTERVALS_API_KEY")):
        raise ValueError("INTERVALS_ATHLETE_ID and INTERVALS_API_KEY are required")
    if not (os.getenv("SUPABASE_POOLER_DB_URI") or os.getenv("SUPABASE_DB_URI")):
        raise ValueError("A Supabase database URI is required")

    memory = SupabaseAgentMemory()
    try:
        worker = ActivityNotificationWorker(
            memory,
            sync_missing_activity=_sync,
            sync_activity=_sync,
            email_config=config,
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await worker.run(stop)
    finally:
        memory.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
