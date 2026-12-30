import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "training-coach-agent"))

import dietpi_activity_worker
from activity_notifications import ActivityNotificationWorker
from sync_pipeline import TrainingDataPipeline, build_pipeline_from_env


class DietPiActivityTests(unittest.TestCase):
    def test_pipeline_runs_without_embedding_dependency_and_accepts_pooler_only(self):
        env = {
            "INTERVALS_ATHLETE_ID": "i123",
            "INTERVALS_API_KEY": "key",
            "SUPABASE_POOLER_DB_URI": "postgresql://pooler/db",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.dict(sys.modules, {"sentence_transformers": None}),
            patch("sync_pipeline.psycopg2.connect") as connect,
        ):
            pipeline = build_pipeline_from_env(generate_embeddings=False)
        self.assertIsNone(pipeline.encoder)
        connect.assert_called_once_with("postgresql://pooler/db")

    def test_single_activity_sync_uses_its_date_even_if_old(self):
        pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
        pipeline.icu_client = MagicMock()
        pipeline.icu_client.get_activity.return_value = {
            "id": "i123", "start_date_local": "2020-02-01T10:00:00"
        }
        pipeline.encoder = None
        pipeline.generate_embeddings = False
        pipeline._store_activities = MagicMock()
        pipeline.sync_daily_wellness = MagicMock()

        pipeline.sync_activity("i123")

        pipeline._store_activities.assert_called_once_with(
            [pipeline.icu_client.get_activity.return_value]
        )
        self.assertEqual(pipeline.sync_daily_wellness.call_args.args[0].isoformat(), "2020-02-01")
        self.assertEqual(pipeline.sync_daily_wellness.call_args.args[1].isoformat(), "2020-02-01")

    def test_sync_closes_pipeline_after_failure(self):
        pipeline = MagicMock()
        pipeline.sync_activity.side_effect = RuntimeError("offline")
        with patch.object(dietpi_activity_worker, "build_pipeline_from_env", return_value=pipeline):
            with self.assertRaises(RuntimeError):
                dietpi_activity_worker._sync("i123")
        pipeline.close.assert_called_once()

    def test_event_syncs_even_when_metrics_already_exist_before_email(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        memory.get_activity_by_id.return_value = {
            "activity_name": "Run", "moving_time_seconds": 600
        }
        memory.complete_activity_event.return_value = True
        sync = MagicMock()
        worker = ActivityNotificationWorker(
            memory, email_config={"api_key": "key", "sender": "a", "recipient": "b"},
            sync_activity=sync,
        )
        with patch("activity_notifications.send_activity_email", new=AsyncMock()) as send:
            asyncio.run(worker.process_one())
        sync.assert_called_once_with("i123")
        send.assert_awaited_once()
        memory.complete_activity_event.assert_called_once()

    def test_failed_event_sync_retries_without_sending_email(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        sync = MagicMock(side_effect=RuntimeError("offline"))
        worker = ActivityNotificationWorker(
            memory, email_config={"api_key": "key", "sender": "a", "recipient": "b"},
            sync_activity=sync,
        )
        with patch("activity_notifications.send_activity_email", new=AsyncMock()) as send:
            asyncio.run(worker.process_one())
        send.assert_not_awaited()
        memory.retry_activity_event.assert_called_once_with("i123", "offline", 60)
        memory.complete_activity_event.assert_not_called()


if __name__ == "__main__":
    unittest.main()
