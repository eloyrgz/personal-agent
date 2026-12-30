import asyncio
import json
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


TRAINING_COACH_DIR = Path(__file__).resolve().parents[1] / "training-coach-agent"
sys.path.insert(0, str(TRAINING_COACH_DIR))

from injury_agent import _extract_medical_history_signals, _extract_symptom_signals
from sync_pipeline import TrainingDataPipeline
from agent_memory import SupabaseAgentMemory
import coach_tools
import activity_analysis
import activity_notifications
import plan_tools
from activity_notifications import ActivityNotificationWorker, format_activity_summary


class RunningLibraryToolTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.fetchall.return_value = [
            ("run-rf5", "RF5 Foundation", "Foundation", 45, "Easy", "Base fitness")
        ]
        self.client = MagicMock()
        self.client.get_workouts.return_value = [
            {"id": 1, "folder_id": 99, "name": "RF5 Wrong folder", "type": "Run"},
            {"id": 2, "folder_id": 42, "name": "RF05 Foundation", "type": "Run",
             "moving_time": 2700, "description": " 3x ",
             "workout_doc": {"steps": [{"reps": 3, "text": "repeat 3x"}]}},
        ]
        self.client.create_events_bulk.return_value = [{"id": 123}]
        self.enterContext(patch.object(plan_tools, "_get_db", return_value=self.db))
        self.enterContext(patch.object(plan_tools.IntervalsClient, "from_env", return_value=self.client))
        self.enterContext(patch.dict("os.environ", {"INTERVALS_WORKOUT_FOLDER_ID": "42"}))

    def test_search_returns_only_matches_from_configured_folder(self):
        results = plan_tools.search_running_workouts.invoke({"query": "RF5"})

        self.assertEqual(results[0]["workout_uid"], "run-rf5")
        self.assertEqual(results[0]["intervals_workout_id"], 2)
        self.client.create_events_bulk.assert_not_called()
        self.db.close.assert_called_once()

    def test_search_omits_matches_without_valid_intervals_id(self):
        self.client.get_workouts.return_value[1]["id"] = "../invalid"

        self.assertEqual(plan_tools.search_running_workouts.invoke({"query": "RF5"}), [])

    def test_details_returns_structure_and_reports_duration_discrepancy(self):
        self.client.get_workout.return_value = {
            "id": 2, "name": "RF05 Foundation", "type": "Run",
            "moving_time": 180, "workout_doc": {
                "duration": 180,
                "steps": [
                    {"duration": 60, "pace": 5},
                    {"reps": 2, "steps": [{"duration": 30}]},
                ],
            },
        }

        result = plan_tools.get_running_workout_details.invoke({"intervals_workout_id": 2})

        self.client.get_workout.assert_called_once_with("2")
        self.assertEqual(result["fixed_steps_duration_seconds"], 120)
        self.assertTrue(result["duration_discrepancy"])
        self.assertEqual(result["steps"][0]["intensity_target_status"], "provided")
        self.assertEqual(result["steps"][1]["steps"][0]["intensity_target_status"], "not_provided")
        self.assertNotIn("intensity_target_status", result["workout_doc"]["steps"][0])

    def test_details_keeps_open_ended_and_distance_durations_unknown(self):
        for step in ({"distance": 1000, "duration": 300}, {"duration": 30, "until_lap_press": True}):
            with self.subTest(step=step):
                self.client.get_workout.return_value = {
                    "id": 2, "type": "TrailRun", "workout_doc": {"steps": [step]},
                }

                result = plan_tools.get_running_workout_details.invoke({"intervals_workout_id": "2"})

                self.assertIsNone(result["fixed_steps_duration_seconds"])
                self.assertIsNone(result["duration_discrepancy"])

    def test_details_rejects_invalid_id_and_malformed_responses(self):
        result = plan_tools.get_running_workout_details.invoke({"intervals_workout_id": "../2"})
        self.assertIn("error", result)
        self.client.get_workout.assert_not_called()
        for remote in ({"id": 3, "type": "Run"}, {"id": 2, "type": "Ride"},
                       {"id": 2, "type": "Run", "workout_doc": {"steps": "invalid"}}):
            with self.subTest(remote=remote):
                self.client.get_workout.return_value = remote
                result = plan_tools.get_running_workout_details.invoke({"intervals_workout_id": 2})
                self.assertIn("error", result)

    def test_details_reports_intervals_failures(self):
        self.client.get_workout.side_effect = plan_tools.IntervalsAPIError("not found", status_code=404)
        result = plan_tools.get_running_workout_details.invoke({"intervals_workout_id": 2})
        self.assertIn("not found", result["error"])

    def test_schedule_preserves_library_structure_and_uses_requested_date(self):
        result = plan_tools.schedule_running_workout.invoke({
            "workout_uid": "run-rf5", "target_date": "2026-10-20",
        })

        self.assertEqual(result["status"], "scheduled")
        event = self.client.create_events_bulk.call_args.args[0][0]
        self.assertEqual(event["name"], "RF05 Foundation")
        self.assertEqual(event["start_date_local"], "2026-10-20T00:00:00")
        self.assertEqual(event["moving_time"], 2700)
        self.assertEqual(event["description"], "3x")
        self.assertEqual(event["workout_doc"]["steps"][0]["text"], "3x")
        self.assertEqual(event["external_id"], "running_run-rf5_2026-10-20")
        self.assertTrue(self.client.create_events_bulk.call_args.kwargs["upsert"])

    def test_search_applies_parameterized_metadata_filters(self):
        plan_tools.search_running_workouts.invoke({
            "query": "RF5", "workout_type": "Foundation", "duration_max": 45,
        })

        sql, params = self.db.fetchall.call_args.args
        self.assertIn("workout_type ILIKE %s", sql)
        self.assertIn("duration_minutes <= %s", sql)
        self.assertEqual(params, ("%RF5%", "%Foundation%", 45.0))

    def test_schedule_refuses_missing_or_ambiguous_running_match(self):
        for remotes in (
            self.client.get_workouts.return_value[:1],
            self.client.get_workouts.return_value[1:] * 2,
            [{"id": 3, "folder_id": 42, "name": "RF5 Foundation", "type": "Ride"}],
        ):
            with self.subTest(remotes=remotes):
                self.client.get_workouts.return_value = remotes
                result = plan_tools.schedule_running_workout.invoke({
                    "workout_uid": "run-rf5", "target_date": "2026-10-20",
                })
                self.assertIn("error", result)
                self.client.create_events_bulk.assert_not_called()

    def test_schedule_refuses_unknown_local_workout(self):
        self.db.fetchall.return_value = []

        result = plan_tools.schedule_running_workout.invoke({
            "workout_uid": "unknown", "target_date": "2026-10-20",
        })

        self.assertIn("error", result)
        self.client.create_events_bulk.assert_not_called()
        self.db.close.assert_called_once()

    def test_schedule_refuses_invalid_date_or_folder(self):
        result = plan_tools.schedule_running_workout.invoke({
            "workout_uid": "run-rf5", "target_date": "2026-02-30",
        })
        self.assertIn("error", result)
        with patch.dict("os.environ", {"INTERVALS_WORKOUT_FOLDER_ID": ""}):
            result = plan_tools.search_running_workouts.invoke({})
        self.assertIn("error", result[0])
        self.client.create_events_bulk.assert_not_called()
        self.db.fetchall.assert_not_called()

    def test_schedule_reports_api_failure_without_confirmation(self):
        self.client.create_events_bulk.side_effect = plan_tools.IntervalsAPIError("unavailable")

        result = plan_tools.schedule_running_workout.invoke({
            "workout_uid": "run-rf5", "target_date": "2026-10-20",
        })

        self.assertIn("error", result)
        self.assertNotIn("status", result)

    def test_search_escapes_like_wildcards(self):
        plan_tools.search_running_workouts.invoke({"query": "100%_run"})

        params = self.db.fetchall.call_args.args[1]
        self.assertEqual(params, ("%100\\%\\_run%",))

    def test_schedule_refuses_timezone_offset_time(self):
        result = plan_tools.schedule_running_workout.invoke({
            "workout_uid": "run-rf5", "target_date": "2026-10-20", "time_of_day": "08:00+02:00",
        })

        self.assertIn("error", result)
        self.client.create_events_bulk.assert_not_called()

    def test_running_tools_are_exposed_to_chat_agent(self):
        self.assertIn(plan_tools.search_running_workouts, plan_tools.PLAN_TOOLS)
        self.assertIn(plan_tools.get_running_workout_details, plan_tools.PLAN_TOOLS)
        self.assertIn(plan_tools.schedule_running_workout, plan_tools.PLAN_TOOLS)


class IntervalsClientContractTests(unittest.TestCase):
    def test_activity_message_uses_content_payload(self):
        client = plan_tools.IntervalsClient(athlete_id="i123", api_key="test-key")
        response = MagicMock()
        response.content = b'{"id":"message-1"}'
        response.json.return_value = {"id": "message-1"}
        client._session.request = MagicMock(return_value=response)

        client.post_activity_message("activity-123", "test note")

        self.assertEqual(client._session.request.call_args.kwargs["json"], {"content": "test note"})


class InjurySignalTests(unittest.TestCase):
    def test_extracts_severity_swelling_and_red_flags(self):
        result = _extract_symptom_signals(
            "Dolor 7/10, inflamación y hormigueo; cada día empeora y no puedo apoyar"
        )

        self.assertEqual(result["severity_0_10"], 7)
        self.assertTrue(result["swelling"])
        self.assertEqual(
            result["red_flags"],
            ["neurological symptoms", "cannot bear weight", "progressive worsening"],
        )

    def test_extracts_prior_injury_and_surgery_history(self):
        result = _extract_medical_history_signals("Neuroma previo y cirugía del pie")

        self.assertEqual(
            result,
            {
                "has_history": True,
                "relevant_prior_injury": True,
                "recent_surgery": True,
            },
        )


class SyncPipelineHelperTests(unittest.TestCase):
    def test_extract_host_handles_valid_and_invalid_uris(self):
        self.assertEqual(
            TrainingDataPipeline._extract_host("postgresql://user:pass@db.example/postgres"),
            "db.example",
        )
        self.assertIsNone(TrainingDataPipeline._extract_host("not-a-uri"))

    def test_sync_daily_wellness_maps_intervals_fields(self):
        pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
        pipeline.athlete_id = "i123"
        pipeline.icu_client = MagicMock()
        pipeline.icu_client._get.return_value = [
            {
                "id": "2026-10-07",
                "tempWeight": True,
                "weight": 73.0,
                "steps": 8450,
                "restingHR": 49,
                "sleepSecs": 25200,
                "sleepScore": 82,
                "avgSleepingHR": 45,
            },
            {
                "id": "2026-10-08",
                "tempWeight": True,
                "steps": 8600,
                "restingHR": 48,
                "sleepSecs": 23400,
                "sleepScore": 75,
                "avgSleepingHR": 47,
            },
            {"id": "not-a-date", "steps": 10},
            {"steps": 20},
        ]
        pipeline.db_conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        context = MagicMock()
        context.__enter__.return_value = cursor
        pipeline.db_conn.cursor.return_value = context

        count = pipeline.sync_daily_wellness(
            date.fromisoformat("2026-10-01"),
            date.fromisoformat("2026-10-08"),
        )

        self.assertEqual(count, 2)
        pipeline.icu_client._get.assert_called_once_with(
            "/api/v1/athlete/i123/wellness",
            params={"oldest": "2026-10-01", "newest": "2026-10-08"},
        )
        upserts = [
            call.args[1] for call in cursor.execute.call_args_list
            if "INSERT INTO daily_wellness" in call.args[0]
        ]
        self.assertEqual(len(upserts), 2)
        self.assertEqual(
            upserts[0],
            (date.fromisoformat("2026-10-07"), 73.0, 8450, 49, 25200, 82, 45, True),
        )
        self.assertEqual(
            upserts[1],
            (date.fromisoformat("2026-10-08"), None, 8600, 48, 23400, 75, 47, True),
        )
        pipeline.db_conn.commit.assert_called_once()


class WellnessQueryTests(unittest.TestCase):
    def setUp(self):
        self.memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        self.cursor = MagicMock()
        self.memory._cursor = MagicMock()
        self.memory._cursor.return_value.__enter__.return_value = self.cursor
        self.cursor.fetchall.return_value = [
            {"wellness_date": "2026-10-04", "steps": 0, "resting_hr": Decimal("48.5"),
             "sleep_seconds": None},
            {"wellness_date": "2026-10-05", "steps": 1000, "resting_hr": None,
             "sleep_seconds": 25200},
            {"wellness_date": "2026-11-01", "steps": None, "resting_hr": Decimal("51.5"),
             "sleep_seconds": 21600},
        ]
        self.enterContext(patch.object(coach_tools, "memory", self.memory))

    def test_daily_records_and_statistics_preserve_nulls_and_zeros(self):
        result = coach_tools.query_wellness.invoke({
            "start_date": "2026-10-01", "end_date": "2026-11-02",
            "metrics": ["steps", "resting_hr", "sleep_seconds"],
        })

        self.assertEqual(result["summary"], {
            "steps": {"avg": 500, "min": 0, "max": 1000, "days_with_data": 2},
            "resting_hr": {"avg": 50, "min": 48.5, "max": 51.5, "days_with_data": 2},
            "sleep_seconds": {"avg": 23400, "min": 21600, "max": 25200, "days_with_data": 2},
        })
        self.assertIsNone(result["records"][0]["sleep_seconds"])
        self.assertEqual(result["records"][0]["steps"], 0)
        self.assertEqual(result["units"]["sleep_seconds"], "seconds")
        self.assertEqual(len(result["groups"]), 3)
        self.assertEqual(result["groups"][0]["period_start"], "2026-10-04")
        self.assertEqual(result["groups"][0]["metrics"]["sleep_seconds"]["days_with_data"], 0)
        json.dumps(result, allow_nan=False)
        sql, params = self.cursor.execute.call_args.args
        self.assertIn("FROM daily_wellness", sql)
        self.assertIn("wellness_date BETWEEN %s AND %s", sql)
        self.assertEqual(params, (date(2026, 10, 1), date(2026, 11, 2)))

    def test_week_and_month_grouping_keep_raw_records_and_selected_metrics(self):
        for grouping, starts, counts in (
            ("week", ["2026-09-28", "2026-10-05", "2026-10-26"], [1, 1, 0]),
            ("month", ["2026-10-01", "2026-11-01"], [2, 0]),
        ):
            with self.subTest(grouping=grouping):
                result = self.memory.query_wellness(
                    "2026-10-01", "2026-11-02", ["steps", "steps"], grouping,
                )
                self.assertEqual([group["period_start"] for group in result["groups"]], starts)
                self.assertEqual(
                    [group["metrics"]["steps"]["days_with_data"] for group in result["groups"]],
                    counts,
                )
                self.assertEqual(len(result["records"]), 3)
                self.assertEqual(set(result["records"][0]), {"wellness_date", "steps"})
                self.assertEqual(result["groups"][-1]["metrics"]["steps"], {
                    "avg": None, "min": None, "max": None, "days_with_data": 0,
                })

    def test_empty_range_defaults_to_all_metrics_without_fabricated_values(self):
        self.cursor.fetchall.return_value = []
        result = self.memory.query_wellness("2026-10-01", "2026-10-02")

        self.assertEqual(result["records"], [])
        self.assertEqual(result["groups"], [])
        self.assertEqual(len(result["summary"]), 6)
        for summary in result["summary"].values():
            self.assertEqual(summary, {"avg": None, "min": None, "max": None, "days_with_data": 0})

    def test_invalid_arguments_report_errors_without_querying(self):
        for arguments in (
            {"start_date": "2026-02-30"},
            {"start_date": "20261001"},
            {"end_date": "2026-09-30"},
            {"metrics": []},
            {"metrics": ["unknown"]},
            {"group_by": "year"},
        ):
            with self.subTest(arguments=arguments):
                result = coach_tools.query_wellness.invoke({
                    "start_date": "2026-10-01", "end_date": "2026-10-31", **arguments,
                })
                self.assertIn("error", result)
                self.assertNotIn("records", result)
        self.memory._cursor.assert_not_called()

    def test_database_failure_is_not_returned_as_missing_data(self):
        self.cursor.execute.side_effect = RuntimeError("database unavailable")

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            coach_tools.query_wellness.invoke({
                "start_date": "2026-10-01", "end_date": "2026-10-31",
            })


class ActivityMemoryTests(unittest.TestCase):
    def test_get_daily_wellness_returns_values_by_date(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        cursor = MagicMock()
        cursor.fetchall.return_value = [{
            "wellness_date": "2026-10-07",
            "weight_kg": 73.0,
            "steps": 8450,
            "resting_hr": 49,
            "sleep_seconds": 25200,
            "sleep_score": 82,
            "avg_sleep_hr": 45,
        }]
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        result = memory.get_daily_wellness(
            date.fromisoformat("2026-10-05"),
            date.fromisoformat("2026-10-11"),
        )

        self.assertEqual(result["2026-10-07"]["sleep_seconds"], 25200)
        self.assertIn("FROM daily_wellness", cursor.execute.call_args.args[0])
        self.assertEqual(
            cursor.execute.call_args.args[1],
            (date.fromisoformat("2026-10-05"), date.fromisoformat("2026-10-11")),
        )

    def test_get_activity_by_id_queries_exact_intervals_id(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            "activity_id": "i123",
            "activity_name": "Morning Run",
        }
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        result = memory.get_activity_by_id("i123")

        self.assertEqual(result["activity_id"], "i123")
        self.assertEqual(cursor.execute.call_args.args[1], ("i123",))
        self.assertIn("WHERE activity_id = %s", cursor.execute.call_args.args[0])

    def test_get_activity_by_id_returns_none_when_missing(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertIsNone(memory.get_activity_by_id("missing"))

    def test_get_activities_without_events_filters_by_recency_and_rpe(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"activity_id": "i123"}]
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertEqual(memory.get_activities_without_events(2), ["i123"])
        self.assertEqual(cursor.execute.call_args.args[1], (2,))
        sql = cursor.execute.call_args.args[0]
        self.assertIn("NOT EXISTS", sql)
        self.assertIn("metric.rpe IS NULL", sql)
        self.assertIn("metric.moving_time_seconds >= 300", sql)

    def test_enqueue_activity_event_reports_new_event(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {"activity_id": "i123"}
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertTrue(memory.enqueue_activity_event("i123"))
        self.assertEqual(cursor.execute.call_args.args[1], ("i123",))
        memory.conn.commit.assert_called_once()

    def test_enqueue_activity_event_reports_duplicate(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertFalse(memory.enqueue_activity_event("i123"))
        memory.conn.commit.assert_called_once()

    def test_enqueue_activity_event_reports_database_error(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        memory._cursor = MagicMock(side_effect=RuntimeError("database unavailable"))

        self.assertIsNone(memory.enqueue_activity_event("i123"))
        memory.conn.rollback.assert_called_once()

    def test_claim_next_activity_event_uses_skip_locked(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {"activity_id": "i123", "attempts": 1}
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        event = memory.claim_next_activity_event()

        self.assertEqual(event["activity_id"], "i123")
        self.assertIn("FOR UPDATE SKIP LOCKED", cursor.execute.call_args.args[0])
        memory.conn.commit.assert_called_once()

    def test_complete_activity_event_persists_delivery_details(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.rowcount = 1
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        updated = memory.complete_activity_event(
            "i123", "awaiting_feedback", "summary", 123, 456
        )

        self.assertTrue(updated)
        self.assertEqual(
            cursor.execute.call_args.args[1],
            ("awaiting_feedback", "summary", 123, 456, "i123"),
        )

    def test_complete_activity_event_rejects_unknown_status(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)

        with self.assertRaises(ValueError):
            memory.complete_activity_event("i123", "queued")

    def test_retry_activity_event_schedules_retry(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.rowcount = 1
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertTrue(memory.retry_activity_event("i123", "temporary error", 30))
        self.assertEqual(cursor.execute.call_args.args[1], (30, "temporary error", "i123"))

    def test_set_pending_input_upserts_by_chat_id(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.rowcount = 1
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertTrue(memory.set_pending_input(123, "i123", "2030-01-01T00:30:00Z"))
        self.assertEqual(cursor.execute.call_args.args[1], (123, "i123", "2030-01-01T00:30:00Z", "i123"))
        self.assertIn("ON CONFLICT (chat_id) DO UPDATE", cursor.execute.call_args.args[0])
        self.assertIn("status = 'awaiting_feedback'", cursor.execute.call_args.args[0])

    def test_get_pending_input_filters_expired_records(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {"activity_id": "i123", "expecting": "note"}
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        result = memory.get_pending_input(123)

        self.assertEqual(result["activity_id"], "i123")
        self.assertEqual(cursor.execute.call_count, 2)
        self.assertIn("expires_at <= now()", cursor.execute.call_args_list[0].args[0])
        self.assertIn("expires_at > now()", cursor.execute.call_args_list[1].args[0])

    def test_save_activity_note_updates_one_notification_event(self):
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.rowcount = 1
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        self.assertTrue(memory.save_activity_note("i123", "Felt strong"))
        self.assertEqual(cursor.execute.call_args.args[1], ("Felt strong", "i123"))
        self.assertIn("WHERE activity_id = %s", cursor.execute.call_args.args[0])


class ActivityRpeTests(unittest.TestCase):
    def test_save_activity_rpe_updates_exact_activity(self):
        client = MagicMock()
        activity = {"activity_id": "i123", "activity_name": "Morning Run"}
        with (
            patch.object(coach_tools.memory, "get_activity_by_id", return_value=activity),
            patch.object(coach_tools.memory, "update_rpe_local", return_value=True) as update_local,
        ):
            result = coach_tools.save_activity_rpe("i123", 7, client)

        client.update_activity.assert_called_once_with("i123", {"icu_rpe": 7})
        update_local.assert_called_once_with("i123", 7)
        self.assertTrue(result["intervals_icu_updated"])
        self.assertTrue(result["local_db_updated"])
        self.assertEqual(result["activity"], "Morning Run")


class ActivityAnalysisTests(unittest.TestCase):
    @staticmethod
    def _run_data():
        # 2 km steady run at 4 m/s; HR rises in the second half; one 10 m climb in km 2.
        n = 500
        streams = {
            "time": list(range(n)),
            "distance": [i * 4.0 for i in range(n)],
            "velocity_smooth": [4.0] * n,
            "heartrate": [140] * 250 + [154] * 250,
            "cadence": [85] * n,
            "altitude": [100.0] * 260 + [100.0 + min(i, 10) for i in range(240)],
        }
        detail = {
            "id": "i42", "type": "Run", "name": "Tempo", "distance": 1996.0,
            "moving_time": 500, "average_speed": 4.0, "average_heartrate": 147,
            "average_cadence": 85, "icu_hr_zones": [130, 150, 170], "icu_hr_zone_times": [0, 250, 250],
        }
        intervals = {"icu_intervals": [
            {"type": "WORK", "moving_time": 500, "distance": 1996, "average_speed": 4.0,
             "average_heartrate": 147, "average_cadence": 85, "average_gradient": 0.005},
        ]}
        return detail, streams, intervals

    def test_summary_derives_splits_drift_and_running_cadence(self):
        result = activity_analysis.summarize_activity(*self._run_data())

        self.assertEqual(result["overview"]["pace"], "4:10/km")
        self.assertEqual(result["overview"]["avg_cadence_spm"], 170)
        self.assertEqual(result["split_unit"], "km")
        self.assertEqual([s["distance_m"] for s in result["splits"]], [996, 1000])
        self.assertEqual([s["elev_gain_m"] for s in result["splits"]], [0, 10])
        self.assertEqual(result["halves"]["hr_drift_pct"], 10.0)
        self.assertEqual(result["halves"]["aerobic_decoupling_pct"], 9.1)
        self.assertEqual(result["hr_zones"][1]["pct"], 50.0)
        self.assertEqual(result["intervals"][0]["avg_gradient_pct"], 0.5)

    def test_summary_uses_time_splits_without_distance(self):
        streams = {"time": list(range(1800)), "heartrate": [90] * 1800}
        result = activity_analysis.summarize_activity({"type": "WeightTraining"}, streams, {})

        self.assertEqual(result["split_unit"], "5 min")
        self.assertEqual(len(result["splits"]), 6)
        self.assertNotIn("pace", result["overview"])

    def test_altimeter_noise_below_threshold_is_not_climbing(self):
        increments = activity_analysis._climb_increments([100.0, 101.0, 100.0, 101.0, 100.0])
        self.assertEqual(sum(g for g, _ in increments), 0)

    def test_fetch_uses_public_client_methods(self):
        client = MagicMock()
        client.get_activity.return_value = {"id": "i9"}
        client.get_activity_streams.return_value = [{"type": "heartrate", "data": [120, 121]}]
        client.get_activity_intervals.return_value = {"icu_intervals": []}

        detail, streams, intervals = activity_analysis.fetch_activity_data(client, "i9")

        client.get_activity_streams.assert_called_once_with("i9", activity_analysis.STREAM_TYPES)
        self.assertEqual(detail["id"], "i9")
        self.assertEqual(streams, {"heartrate": [120, 121]})
        self.assertEqual(intervals, {"icu_intervals": []})

    def test_tool_picks_named_activity_and_lists_others(self):
        client = MagicMock()
        client.get_activities.return_value = [
            {"id": "i1", "name": "Morning Weight Training", "type": "WeightTraining", "moving_time": 2300},
            {"id": "i2", "name": "Lunch Run", "type": "Run", "moving_time": 1900},
        ]
        detail, streams, intervals = self._run_data()
        with (
            patch.object(coach_tools.IntervalsClient, "from_env", return_value=client),
            patch.object(coach_tools, "fetch_activity_data", return_value=(detail, streams, intervals)) as fetch,
        ):
            result = coach_tools.analyze_activity.invoke({"target_date": "2026-10-21", "activity_name": "run"})

        fetch.assert_called_once_with(client, "i2")
        self.assertEqual(result["other_activities_same_day"][0]["activity_id"], "i1")

    def test_tool_reports_when_activity_name_hint_matches_nothing(self):
        client = MagicMock()
        client.get_activities.return_value = [
            {"id": "i1", "name": "Morning Weight Training", "type": "WeightTraining", "moving_time": 2300},
        ]
        detail, streams, intervals = self._run_data()
        with (
            patch.object(coach_tools.IntervalsClient, "from_env", return_value=client),
            patch.object(coach_tools, "fetch_activity_data", return_value=(detail, streams, intervals)),
        ):
            result = coach_tools.analyze_activity.invoke({"target_date": "2026-10-21", "activity_name": "swim"})

        self.assertIn("No activity matched 'swim'", result["note"])

    def test_tool_handles_no_activities_and_api_errors(self):
        client = MagicMock()
        with patch.object(coach_tools.IntervalsClient, "from_env", return_value=client):
            client.get_activities.return_value = []
            empty = coach_tools.analyze_activity.invoke({"target_date": "2026-10-21"})
            client.get_activities.side_effect = coach_tools.IntervalsAPIError("down")
            failed = coach_tools.analyze_activity.invoke({"target_date": "2026-10-21"})

        self.assertIn("No recorded activities", empty["error"])
        self.assertIn("Failed to fetch activities", failed["error"])

    def test_tool_rejects_malformed_activity_id(self):
        with patch.object(coach_tools.IntervalsClient, "from_env", return_value=MagicMock()):
            result = coach_tools.analyze_activity.invoke({"activity_id": "../athlete/i1"})
        self.assertIn("Invalid activity ID", result["error"])


class ActivityNotificationWorkerTests(unittest.TestCase):
    def test_summary_includes_available_activity_metrics(self):
        summary = format_activity_summary({
            "activity_name": "Morning Run",
            "activity_type": "Run",
            "activity_date": "2026-10-04T07:15:00",
            "distance_meters": 10250,
            "moving_time_seconds": 3660,
            "elevation_gain_meters": 125,
            "icu_load": 72,
        })

        self.assertIn("Morning Run", summary)
        self.assertIn("10.25 km", summary)
        self.assertIn("1 h 1 min", summary)
        self.assertIn("Carga: 72", summary)

    def test_worker_syncs_and_enqueues_recent_activities(self):
        memory = MagicMock()
        memory.get_activities_without_events.return_value = ["i123", "i456"]
        sync_recent = MagicMock()
        worker = ActivityNotificationWorker(memory, MagicMock(), 123, sync_recent)

        asyncio.run(worker.discover_recent_activities())

        sync_recent.assert_called_once_with()
        memory.get_activities_without_events.assert_called_once_with(2)
        self.assertEqual(memory.enqueue_activity_event.call_count, 2)
        memory.enqueue_activity_event.assert_any_call("i123")
        memory.enqueue_activity_event.assert_any_call("i456")

    def test_worker_sends_keyboard_and_persists_message(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        memory.get_activity_by_id.return_value = {
            "activity_id": "i123",
            "activity_name": "Morning Run",
            "moving_time_seconds": 3600,
        }
        memory.complete_activity_event.return_value = True
        bot = MagicMock()
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=456))
        worker = ActivityNotificationWorker(memory, bot, 123)

        self.assertTrue(asyncio.run(worker.process_one()))

        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.kwargs["chat_id"], 123)
        completed_args = memory.complete_activity_event.call_args.args
        self.assertEqual(completed_args[:2], ("i123", "awaiting_feedback"))
        self.assertIn("Morning Run", completed_args[2])
        self.assertIn("1 h 0 min", completed_args[2])
        self.assertEqual(completed_args[3:], (123, 456))

    def test_worker_emails_activity_when_email_is_the_only_channel(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        memory.get_activity_by_id.return_value = {
            "activity_id": "i123",
            "activity_name": "Morning Run",
            "moving_time_seconds": 3600,
        }
        memory.complete_activity_event.return_value = True
        email_config = {
            "api_key": "test-key",
            "sender": "Training Coach <coach@example.com>",
            "recipient": "athlete@example.com",
        }
        worker = ActivityNotificationWorker(memory, email_config=email_config)

        with patch(
            "activity_notifications.send_activity_email", new=AsyncMock()
        ) as send_email:
            self.assertTrue(asyncio.run(worker.process_one()))

        send_email.assert_awaited_once_with(
            **email_config,
            activity_id="i123",
            summary="Morning Run\nActividad · \nDuración: 1 h 0 min",
        )
        memory.complete_activity_event.assert_called_once_with(
            "i123",
            "done",
            "Morning Run\nActividad · \nDuración: 1 h 0 min",
            None,
            None,
        )

    def test_worker_skips_short_yoga_even_when_email_is_configured(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        memory.get_activity_by_id.return_value = {
            "activity_id": "i123",
            "activity_name": "Night Yoga",
            "activity_type": "Yoga",
            "moving_time_seconds": 45,
        }
        memory.complete_activity_event.return_value = True
        worker = ActivityNotificationWorker(
            memory,
            email_config={
                "api_key": "test-key",
                "sender": "coach@example.com",
                "recipient": "athlete@example.com",
            },
        )

        with patch(
            "activity_notifications.send_activity_email", new=AsyncMock()
        ) as send_email:
            self.assertTrue(asyncio.run(worker.process_one()))

        send_email.assert_not_awaited()
        self.assertEqual(
            memory.complete_activity_event.call_args.args[:2],
            ("i123", "done"),
        )

    def test_activity_email_uses_chatgpt_trigger_subject_and_idempotency_key(self):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.post = AsyncMock(
            return_value=MagicMock(
                is_error=False,
                json=MagicMock(return_value={"id": "email_123"}),
            )
        )

        with patch("activity_notifications.httpx.AsyncClient", return_value=client):
            asyncio.run(
                activity_notifications.send_activity_email(
                    "test-key",
                    "Training Coach <coach@example.com>",
                    "athlete@example.com",
                    "i123",
                    "Morning Run\nDuración: 1 h",
                )
            )

        request = client.post.await_args
        self.assertEqual(request.args[0], "https://api.resend.com/emails")
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertTrue(request.kwargs["headers"]["Idempotency-Key"].startswith(
            "training-coach-activity-"
        ))
        self.assertEqual(request.kwargs["json"]["subject"], "TRAINING_COACH_NEW_ACTIVITY")
        self.assertEqual(request.kwargs["json"]["to"], ["athlete@example.com"])
        self.assertIn("Activity ID: i123", request.kwargs["json"]["text"])
        self.assertIn("Morning Run", request.kwargs["json"]["text"])

    def test_worker_marks_short_activity_done_without_sending(self):
        memory = MagicMock()
        memory.claim_next_activity_event.return_value = {"activity_id": "i123", "attempts": 1}
        memory.get_activity_by_id.return_value = {"moving_time_seconds": 299}
        memory.complete_activity_event.return_value = True
        bot = MagicMock()
        worker = ActivityNotificationWorker(memory, bot, 123)

        self.assertTrue(asyncio.run(worker.process_one()))

        memory.complete_activity_event.assert_called_once_with("i123", "done")
        bot.send_message.assert_not_called()

    def test_save_activity_rpe_rejects_unknown_activity(self):
        with patch.object(coach_tools.memory, "get_activity_by_id", return_value=None):
            result = coach_tools.save_activity_rpe("missing", 7, MagicMock())

        self.assertIn("error", result)

    def test_save_activity_rpe_rejects_invalid_value(self):
        with patch.object(coach_tools.memory, "get_activity_by_id") as get_activity:
            result = coach_tools.save_activity_rpe("i123", 11, MagicMock())

        self.assertIn("error", result)
        get_activity.assert_not_called()

    def test_save_activity_note_writes_to_exact_intervals_activity(self):
        client = MagicMock()
        with patch.object(coach_tools.memory, "save_activity_note", return_value=True):
            result = coach_tools.save_activity_note("i123", "Felt strong", client)

        client.post_activity_message.assert_called_once_with("i123", "Felt strong")
        self.assertTrue(result["local_saved"])
        self.assertTrue(result["intervals_icu_updated"])


if __name__ == "__main__":
    unittest.main()