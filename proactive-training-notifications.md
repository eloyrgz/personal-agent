# Proactive Training Notifications

This document describes the current implementation of activity notifications and
weekly recaps for the Training Coach. It replaces the earlier design proposal:
the activity webhook is a FastAPI service, not a Supabase Edge Function.

## Activity notification flow

1. Suunto syncs a workout to Intervals.icu and Intervals.icu analyzes it.
2. Intervals.icu sends an `ACTIVITY_ANALYZED` event to the public HTTPS webhook.
3. The webhook receiver validates the shared secret, filters for the configured
   athlete, and extracts valid activity IDs. Other event types and athletes are
   ignored.
4. The receiver inserts each activity ID into Supabase's `activity_events`
   ledger. Its unique activity ID makes insertion idempotent: duplicate
   deliveries are acknowledged without creating another queue item.
5. After the database commit, the receiver responds to Intervals.icu. A worker
   running inside the Training Coach API claims queued events and sends email
   notifications through Resend when email settings are configured.
6. The worker reads activity metrics and emails a deterministic summary with
   the subject `TRAINING_COACH_NEW_ACTIVITY`, so the configured ChatGPT task can
   process it. When Telegram is configured, it also sends the summary with RPE
   (1–10) and “Añadir nota” buttons. The automatic summary itself does not call
   an LLM. Activities shorter than five minutes are marked complete without a
   notification.

Email delivery is not retroactive: activity events already completed before
Resend was configured are not sent again automatically.

Webhook notifications can be delayed by Intervals.icu, and imported Strava
activities do not trigger these events. A polling sync runs every 15 minutes as
a fallback for missed webhooks.

## Telegram feedback

The bot uses Telegram long polling to receive commands, messages, and button
callbacks. The API's activity worker uses the bot token to send notifications;
Telegram itself is not configured to call a Telegram webhook.

### RPE

1. The user taps an RPE button on the activity message.
2. The bot checks that the callback came from the configured user in their
   private chat, validates the rating, and saves it to local activity data.
3. It attempts to update `icu_rpe` for that same activity in Intervals.icu and
   edits the Telegram message with the result. If Intervals.icu is unavailable,
   the local save is still reported separately from the sync failure.

### Notes

1. The user taps “Añadir nota”; the bot records the selected activity as the
   chat's pending note target for 30 minutes.
2. The next text message in that private chat is saved locally and posted to
   that exact activity in Intervals.icu.
3. Pending input only associates the next message with an activity. The note
   itself is stored with the activity data, not in a separate notes table.

The pending target is per chat, so choosing “Añadir nota” for another activity
replaces the previous pending target for that chat.

## Queue, retries, and delivery

The `activity_events` table is both the deduplication ledger and the durable
notification queue. The worker claims rows atomically so concurrent workers do
not normally process the same event. Rows left in `processing` for more than
five minutes can be reclaimed after a crash.

Failed sends are retried with exponential backoff, capped at one hour, for up
to eight claims. After that, the event is marked failed for operator review.
Resend receives a stable per-activity idempotency key to avoid duplicate emails
when a delivery is retried. Telegram delivery remains at-least-once: if Telegram
accepts a message but the database write recording delivery fails, a retry may
send a duplicate.

## Weekly email recap

A scheduled user-level systemd timer calls the Training Coach API on Sundays at
21:00 Europe/Madrid. The API accepts the previous week's Monday as `week_start`,
syncs the required data, generates the recap, and sends it by email through
Resend. A `weekly_recaps` row keyed by week start prevents normal duplicate
sends; the email provider also receives a stable idempotency key.

## Services and configuration

- `intervals-webhook.service` runs the webhook-only FastAPI receiver on the
  desktop at `192.168.0.2:8010`. Home Assistant NGINX exposes only the webhook
  and OAuth paths over HTTPS.
- `training-coach-api.service` starts the activity notification worker when
  `TELEGRAM_BOT_TOKEN` and exactly one valid `TELEGRAM_ALLOWED_USER_IDS` value
  are configured.
- `training-coach-telegram.service` runs the conversational bot and its
  long-polling handlers.
- `sql/proactive_notifications.sql` defines the notification, pending-input,
  and weekly-recap tables.

Relevant environment settings include:

- `INTERVALS_WEBHOOK_SECRET`: must match the secret configured for the
  Intervals.icu app webhook. Intervals.icu sends it in the JSON body, not in an
  Authorization header.
- `INTERVALS_WEBHOOK_ATHLETE_ID`: athlete ID used to filter incoming webhook
  events. The OAuth setup flow verifies the `ACTIVITY:READ` grant and displays
  this ID; the temporary OAuth access token is not stored.
- `SUPABASE_POOLER_DB_URI` or `SUPABASE_DB_URI`: database connection for the
  receiver and worker.
- `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS`: bot credentials and
  notification recipient. Feedback buttons are accepted only from the
  allowlisted user in their private chat.
- `INTERVALS_API_KEY` and `INTERVALS_ATHLETE_ID`: credentials used by the
  existing sync and activity writeback client.
- `RESEND_API_KEY`, `WEEKLY_RECAP_EMAIL_FROM`, and `WEEKLY_RECAP_EMAIL_TO`:
  email configuration for both activity notifications and the weekly recap.
  Set the recipient to the inbox monitored by the ChatGPT task and use a sender
  from a verified Resend domain.

Keep credentials in the service environment; do not put them in this document,
chat messages, or logs.

## Further details

See [`training-coach-agent/docs/PROACTIVE_NOTIFICATIONS.md`](training-coach-agent/docs/PROACTIVE_NOTIFICATIONS.md)
for deployment steps, schema details, service checks, validation commands, and
troubleshooting.
