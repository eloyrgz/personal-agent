# MCP and activity services on DietPi / Raspberry Pi 3

The base deployment runs the direct MCP tools for ChatGPT. ChatGPT remains
the model/client; the Pi runs the MCP bridge and its data/tool dependencies,
not the Personal Agent router, Open WebUI, Training Coach chat API, or Telegram
chatbot. The tools access Supabase and Intervals.icu directly. The optional
`/mcp/infrastructure/sync` callback is not enabled and requires the local
Training Coach API.

The optional activity sync and email services below run separately from the MCP
bridge and do not require the desktop coach API or embedding model.

## Pi 3 architecture and embedding requirements

DietPi provides an ARMv8 64-bit image for Raspberry Pi 3. Use the 64-bit image
for this Python stack; the current full Training Coach requirements include
PyTorch and SentenceTransformers, which are unnecessary for ordinary MCP data
and plan tools.

`MCP_ENABLE_EMBEDDING_TOOLS=false` omits `search_training_logs` but keeps
`add_training_note`: notes are stored without embeddings and can still be posted
to Intervals.icu. They are not searchable semantically until a separate process
generates the missing embeddings. The existing Training Coach sync pipeline can
generate pending embeddings when run in an environment with the model installed.
`SupabaseAgentMemory` loads SentenceTransformers only if an embedding method is called. The MCP
requirements file intentionally excludes the embedding/LLM stack. Do not set
the flag to `true` on the Pi unless SentenceTransformers and its model have
been installed and their memory/CPU cost has been tested.

## Preserve the existing Pi first

The current Pi also runs Transmission and cron jobs. Do not overwrite its SD
card during the first deployment attempt.

1. Record the Pi model, available storage, Transmission service type, its
   configuration and download data locations, user and system crontabs, and
   any `/etc/cron.*` jobs. Review cron commands for secrets and machine-specific
   paths before moving them.
2. Make and verify a separate backup of Transmission configuration/data and
   cron definitions. Keep the existing bootable card as a rollback.
3. Write the DietPi ARMv8 64-bit image to a second SD card and test the MCP
   installation there. Restore Transmission and cron only after reviewing
   their paths and dependencies. Do not blindly replay old cron entries.

For a Raspberry Pi 3, use the official `DietPi_RPi234-ARMv8-Trixie.img.xz`
image (Pi 2/3/4, 64-bit) from the
[DietPi image directory](https://dietpi.com/downloads/images/). Download its
`.sha256` file alongside it, then verify and test the archive before writing:

```bash
sha256sum -c DietPi_RPi234-ARMv8-Trixie.img.xz.sha256
xz -t DietPi_RPi234-ARMv8-Trixie.img.xz
```

Identify the second card with `lsblk` and confirm its model and capacity before
unmounting its partitions. Substitute its whole-device path (for example,
`/dev/sdX`, not `/dev/sdX1`) below; writing the image erases that device:

```bash
sudo umount /dev/sdX1 /dev/sdX2
xzcat DietPi_RPi234-ARMv8-Trixie.img.xz |
  sudo dd of=/dev/sdX bs=4M status=progress conv=fsync
```

## Install the MCP service

Clone this repository with its submodules in the DietPi user's home directory:

```bash
sudo apt update
sudo apt install -y git python3 python3-venv python3-dev build-essential libpq-dev dbus dbus-user-session
git clone --recurse-submodules https://github.com/eloyrgz/personal-agent.git
cd personal-agent
python3 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install --upgrade pip
.venv-mcp/bin/python -m pip install -r requirements-mcp.txt
```

The plan-generator submodule is private; the Pi needs authorized Git access to
clone it. Local, uncommitted deployment changes are not included in a clone.

Create a private configuration file outside the repository:

```bash
mkdir -p "$HOME/.config/personal-agent"
cp deploy/dietpi/mcp.env.example "$HOME/.config/personal-agent/mcp.env"
chmod 600 "$HOME/.config/personal-agent/mcp.env"
```

Replace every placeholder in `mcp.env`. Set `MCP_OAUTH_ISSUER_URL` to the
public HTTPS origin used by ChatGPT. Set `MCP_ALLOWED_HOSTS` to include the
public host (and any proxy port used in the `Host` header) and
`MCP_ALLOWED_ORIGINS` to its HTTPS origin; the defaults in the main bridge
target the existing `webui.err-hass.duckdns.org` host. Use unique random values
for `MCP_BRIDGE_TOKEN` and `MCP_OAUTH_PASSWORD`; the token is not the database
password. Do not add OpenAI or Telegram credentials to this MCP-only
configuration.

Link the ignored project `.env` to this same private file so the tool modules
and systemd read identical settings:

```bash
ln -s "$HOME/.config/personal-agent/mcp.env" .env
```

Generate random secrets locally rather than pasting them into source files:

```bash
openssl rand -hex 32
```

Run this once for each secret and put the results in `mcp.env`.

DietPi may mask `systemd-logind` to save resources. The user service needs
D-Bus and logind running, plus lingering; enabling these adds system overhead:

```bash
sudo systemctl start dbus
sudo systemctl unmask systemd-logind
sudo systemctl start systemd-logind
sudo loginctl enable-linger "$USER"
```

Install the user service and enable it at boot. Dropbear SSH sessions may not
set the user bus variables, so set them explicitly:

```bash
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
mkdir -p "$HOME/.config/systemd/user"
cp deploy/dietpi/personal-agent-mcp-bridge.service \
  "$HOME/.config/systemd/user/personal-agent-mcp-bridge.service"
systemctl --user daemon-reload
systemctl --user enable --now personal-agent-mcp-bridge.service
```

Check service logs with
`journalctl --user -u personal-agent-mcp-bridge.service -n 80` and verify
`curl http://127.0.0.1:8102/health` returns HTTP 200.

## Remote ChatGPT connection

Keep the bridge bound to loopback. If the HTTPS reverse proxy runs on the Pi,
forward `/mcp` and the MCP OAuth discovery/authorization routes to
`127.0.0.1:8102`, preserving the public host and HTTPS scheme. A proxy on a
different machine cannot reach the Pi's loopback address: it needs a secure
tunnel to the Pi or another explicitly secured network arrangement. A LAN
listener is an alternative only on a trusted network: traffic between the
proxy and Pi is unencrypted, and the Pi's address must remain stable. Bind
only to the Pi's LAN address, allow its host and port in `MCP_ALLOWED_HOSTS`,
and restrict access to the proxy where possible. Do not forward port 8102
from the Internet.

Add the public `/mcp` URL as a remote MCP connector in ChatGPT and complete
owner OAuth consent. OAuth registrations belong to the bridge's local
database: after moving from another server, remove and recreate the connector
to register it with the Pi.

After authorization, initialize an MCP session and verify the expected
Training Coach, plan-management, and NTC tools are listed. Confirm
`search_training_logs` is absent and `add_training_note` is present in the
lightweight profile. Test read-only queries before testing Intervals.icu write/scheduling
tools.

For the local protocol check after startup or updates:

```bash
.venv-mcp/bin/python deploy/dietpi/check-mcp.py
```

For a LAN-only listener, set `MCP_CHECK_URL` to
`http://<pi-lan-address>:8102/mcp` when running the check.

## Updating

Pull repository and submodule updates, install any changed
`requirements-mcp.txt`, then restart the bridge. These commands require a
clean checkout and Git access to the private submodule; they do not update
files copied from a local working tree or a submodule archive:

```bash
git pull --recurse-submodules
.venv-mcp/bin/python -m pip install -r requirements-mcp.txt
systemctl --user restart personal-agent-mcp-bridge.service
```

Run the MCP checks after updates. Retain the current SD card until the 64-bit
installation, Transmission restoration, cron review, and remote ChatGPT
connector have all been verified.

## Activity webhook, sync, and email on the Pi

As of December 10, 2026, the activity service and its submodule changes were
copied manually to the Pi and are not included in this repository revision.
A fresh clone alone cannot reproduce this activity deployment.

The optional services receive the existing `ACTIVITY_ANALYZED` webhook and
process its durable Supabase queue on the Pi. Each queued activity is fetched
by ID and upserted before the email is sent, including older activities.
Every 15 minutes a two-day sync also fetches missed activities, including
Strava imports; fallback emails are queued only for activities of at least five
minutes without RPE or an existing event. Activities under five minutes are not
emailed. Existing event IDs are deduplicated; failed processing retries with
backoff, up to eight attempts. Inspect `activity_events.last_error` and requeue
exhausted rows after fixing the underlying problem.

This deployment sends activity email only. It does not run the Telegram bot,
its RPE/note buttons, the weekly recap, or the coach API. Notes are stored
without embeddings; a separate full-stack sync is needed to generate them.
The MCP bridge remains independent of these two services.

Before deploying, make sure the Pi checkout contains the corresponding
changes in **both** this repository and its `training-coach-agent` submodule.
An ordinary clone or pull will not include uncommitted changes in either
repository. Apply `training-coach-agent/sql/proactive_notifications.sql` to
Supabase if it has not already been applied.

Install the activity dependencies in a separate virtual environment so they
cannot change the MCP bridge's packages:

```bash
cd "$HOME/personal-agent"
python3 -m venv .venv-activity
.venv-activity/bin/python -m pip install -r deploy/dietpi/requirements-activity.txt
```

Add these settings to the existing private `~/.config/personal-agent/mcp.env`
(already linked to the root `.env`), preserving its Intervals and database
settings. Set the bind host to the Pi's stable LAN address reachable by the
Home Assistant NGINX proxy, or `127.0.0.1` only if the proxy shares the Pi's
network namespace. Do not bind to a public interface or forward port 8010
from the Internet.

```dotenv
INTERVALS_WEBHOOK_BIND_HOST=192.168.0.Pi
INTERVALS_WEBHOOK_SECRET=replace_with_intervals_app_webhook_secret
INTERVALS_WEBHOOK_ATHLETE_ID=replace_with_oauth_athlete_id
INTERVALS_OAUTH_CLIENT_ID=replace_with_oauth_client_id
INTERVALS_OAUTH_CLIENT_SECRET=replace_with_oauth_client_secret
RESEND_API_KEY=replace_with_resend_api_key
WEEKLY_RECAP_EMAIL_FROM="Training Coach <verified-sender@example.com>"
WEEKLY_RECAP_EMAIL_TO=recipient@example.com
```

Replace the example bind address with an actual IP address. Use the existing
app's webhook secret and OAuth athlete ID; the OAuth athlete ID can differ
from `INTERVALS_ATHLETE_ID`. The OAuth credentials are needed for a new
authorization, not normal event delivery. Keep the file mode `600`; do not
copy secrets into the repository. Do not create a second
`training-coach-agent/.env`: the existing modules load dotenv files with
override enabled, which could override the systemd environment.

Enable the two user services:

```bash
cp deploy/dietpi/intervals-webhook.service deploy/dietpi/intervals-activity-worker.service \
  "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now intervals-webhook.service intervals-activity-worker.service
systemctl --user is-active intervals-webhook.service intervals-activity-worker.service
curl --fail "http://<pi-lan-address>:8010/health"
```

Use the user-bus and lingering setup above if necessary. Ensure the Pi
firewall permits port 8010 only from the proxy. The health endpoint checks
the receiver process, not database, email, or end-to-end delivery.

For cutover, stop the desktop `intervals-webhook.service` and
`training-coach-api.service` (the latter contains the old queue consumer).
Avoid running both queue consumers: they compete for the same events and the
desktop may send Telegram notifications or use a different sync configuration.
Then update the three upstream addresses in the Home Assistant NGINX
`/share/nginx_proxy/intervals-webhook.conf` from the desktop to
`http://<pi-lan-address>:8010`, preserving each path, TLS, method restrictions,
and callback access-log suppression. Restart the NGINX add-on. The public
webhook and OAuth URLs remain unchanged, so the Intervals app need not be
reconfigured. Do not run two instances of the webhook receiver behind a
load balancer: OAuth state is held in one process.

Verify the public webhook route with an authenticated empty event envelope,
then verify a real new activity reaches `training_metrics`, the event reaches
`done`, and its email arrives. Do not put the webhook secret in shell history
or logs. Check `journalctl --user -u intervals-webhook.service` and
`journalctl --user -u intervals-activity-worker.service` on failure.
To roll back, stop the two Pi services, restore the proxy's desktop upstream,
and restart the desktop services. Database event history remains shared.

After updating code or requirements, reinstall `deploy/dietpi/requirements-activity.txt`
in `.venv-activity` and restart both Pi activity services. Update and restart
the MCP bridge separately as appropriate.

## Morning sleep report

The Home Assistant automation `Training Coach - Sleep Report` runs independently
of the activity webhook and the desktop coach API. It triggers one minute before
the phone's next alarm, waits 16 minutes, and calls
`rest_command.training_coach_sleep_report`. That command sends a
`TRAINING_COACH_SLEEP_REPORT` email through Resend; the downstream ChatGPT task
is separate from Home Assistant. The Pi's activity worker refreshes wellness
records every 15 minutes, and the MCP bridge exposes `query_wellness`.

The Home Assistant trace on December 10, 2026 showed the REST action completing
at 06:45. This verifies the automation reached its action, not email delivery or
the downstream ChatGPT task. Check the email and task history to verify those
steps; also check the Pi worker's journal for recent successful wellness syncs.
The automation is configured for a single execution, so overlapping alarm
triggers while the 16-minute delay is running are skipped.
