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

The current public origin is `https://webui.err-hass.duckdns.org:8443`.
Do not omit `:8443` in either the issuer or allowed origin. The bridge also
derives its default host/origin allowlists from the configured issuer.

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

## Public URL and external port migration

The router now forwards external TCP **8443** to NGINX's internal TCP **443**.
Do not change the NGINX `listen 443 ssl` directives or the internal upstream
ports. The repository's public MCP URL is now
`https://webui.err-hass.duckdns.org:8443/mcp`.

### Root cause and corrected discovery

The bridge passes `MCP_OAUTH_ISSUER_URL` and its derived `/mcp` resource to
the MCP SDK. The old default omitted the external port, and both local
dotenv files inspected during this audit left that variable unset. Public
requests on 8443 returned HTTP 401 with portless `resource_metadata`, and
both metadata documents advertised portless URLs. Forwarded headers alone
cannot correct these explicitly configured values.

The tracked proxy previously used `Host 127.0.0.1` for MCP/OAuth and `$host`
for Open WebUI; neither preserved the client's complete authority.
[`../deploy/openwebui.conf`](../deploy/openwebui.conf) now uses `$http_host`
for `Host` and `X-Forwarded-Host`, preserves the HTTPS scheme, and explicitly
sets `X-Forwarded-Port 8443`. NAT does not tell NGINX the external port:
`$server_port` would still be 443. The forwarded-port setting assumes this
8443 deployment; adjust it if the external mapping changes.

With the configured origin, discovery must return:

| Value | Expected public URL |
|---|---|
| `WWW-Authenticate` resource metadata | `https://webui.err-hass.duckdns.org:8443/.well-known/oauth-protected-resource/mcp` |
| Root protected-resource discovery alias | `https://webui.err-hass.duckdns.org:8443/.well-known/oauth-protected-resource` |
| Protected resource identifier / token audience | `https://webui.err-hass.duckdns.org:8443/mcp` |
| Authorization server issuer | `https://webui.err-hass.duckdns.org:8443/` |
| Authorization endpoint | `https://webui.err-hass.duckdns.org:8443/authorize` |
| Token endpoint | `https://webui.err-hass.duckdns.org:8443/token` |
| Dynamic registration endpoint | `https://webui.err-hass.duckdns.org:8443/register` |
| Owner consent | `https://webui.err-hass.duckdns.org:8443/oauth/consent?tx=...` |

The SDK normalizes the issuer to a trailing slash. Keep the issuer returned
by discovery consistent; the non-default port must remain present everywhere.
Both protected-resource paths return the same JSON. Proxy the root alias to
the bridge too: Open WebUI otherwise returns HTML with HTTP 200 there, which
can break clients using root discovery. Authorization metadata advertises the
supported public-client `none` method alongside the two client-secret methods.
The provider validates authorization resources and persisted grant audiences,
and bearer authentication validates the current MCP resource. The installed
SDK's token handler takes the audience from the authorization code or refresh
token; it does not independently validate the optional token-request
`resource` parameter. That parameter cannot retarget an issued token.

### Project-wide impact assessment

| Area | Finding and action |
|---|---|
| MCP and OAuth | Set the issuer in the active systemd environment file, restart the bridge, and update/recreate ChatGPT/Claude/Sites connections. Default allowlists follow the issuer; explicit `MCP_ALLOWED_ORIGINS` values must use the new exact origin. Explicit host lists must allow the host with `:8443`. |
| Persisted OAuth state | Existing SQLite client registrations can remain if client callbacks are unchanged. Old-resource tokens/codes/consent requests are rejected; obtain fresh consent and tokens. Do not relabel old tokens or delete the whole database. Back up it privately before deployment. The local static bearer token is unchanged and uses the current resource. |
| OAuth callbacks / Sites | Client redirect URIs belong to the client, not the MCP server; do not append 8443 to ChatGPT/Claude/Sites callbacks automatically. Change registrations only if their actual callback changes. `MCP_SYNC_DASHBOARD_CALLBACK` remains an exact client-callback check; the sync helper uses the current MCP resource and a loopback coach URL. |
| Open WebUI | Its deployed container/configuration is not tracked here. Set its public `WEBUI_URL` to `https://webui.err-hass.duckdns.org:8443` and review persisted/admin external URLs, OAuth provider callbacks, and version-specific origin settings. Container-side API URLs (`host.containers.internal:8101/v1`) and model IDs do not change. Restart/recreate only the relevant container after preserving its data. |
| Home Assistant | The router calls configurable `HOME_ASSISTANT_URL` (default local port 8123), so LAN calls do not change. Review Home Assistant's externally managed `external_url`, app URLs, `trusted_proxies`, CORS, REST commands, automations and agent integration `agent_url` if they use the changed public authority. Trusted proxies identify the proxy IP/network, not 8443. The HA add-on's own virtual host is not included in this repository. |
| Training Coach / API bridges | Chat, sync, model endpoints and health checks use loopback/LAN ports 8000, 8100, 8101 and 8102. Do not replace these with the public URL. Outbound OpenAI, Supabase, Intervals.icu and Resend endpoints are independent. Custom environment overrides using the old public origin need manual review. |
| Intervals webhook / OAuth | A second vhost, `intervals-webhook.err-hass.duckdns.org`, listens internally on 443. If it shares the same external mapping, change the registered webhook to `https://intervals-webhook.err-hass.duckdns.org:8443/webhooks/intervals/activity`, register the exact `:8443/oauth/callback` URL in the approved Intervals app, and set `INTERVALS_OAUTH_REDIRECT_URI` to that callback in the receiver's environment. Authorization and token exchange both use the setting. Its default remains the old callback for deployments not migrating this hostname. Use the port-bearing `/oauth/start` URL and restart any in-progress OAuth flow. |
| WebSocket / SSE | Open WebUI proxy Upgrade/Connection headers remain intact; browser-relative URLs retain 8443. MCP Streamable HTTP/SSE retains HTTP/1.1, disabled buffering and the existing timeout. Update externally configured absolute `wss://`/HTTPS URLs; no hardcoded local public WebSocket URL was found. Validate live streaming after reload. |
| CORS / hosts | Origins include non-default ports. `https://host` and `https://host:8443` are different origins. No project-wide CORS middleware was found in the Python APIs; the SDK supplies CORS on its client-facing discovery/token/registration endpoints. MCP transport origin checks remain separate. Do not add permissive CORS as an OAuth workaround. Review external browser apps and container/HA origin policies separately. |
| Cookies / sessions | Cookies are host/path scoped, not port scoped; this change alone does not require changing Domain, Path, Secure or SameSite. Browser storage and CORS are origin scoped, so users may need to sign in again. Reconnect MCP sessions after reauthorization. Cross-site OAuth/cookie settings still need live browser checks. |
| HTTP redirects | The tracked vhosts have no port-80 redirect server. Audit the HA add-on's generated redirect config: an absolute redirect to `https://$host$request_uri` would lose 8443. Existing HTTPS-relative paths preserve it. HSTS does not discover a custom HTTPS port; share/bookmark the complete new URL. Do not assume portless URLs can redirect when external 443 is unavailable. |
| TLS / renewal / DNS | Certificates validate DNS names, not TCP ports; the same certificate can serve 8443. DNS/DDNS records still contain addresses, not ports. Renewal configuration is outside this repo: verify DNS-01 credentials/jobs if used. HTTP-01 still needs public port 80; TLS-ALPN-01 needs public 443 and cannot be moved to 8443. Verify renewal and NGINX certificate reload independently. |
| Containers / deployment | No Compose or Open WebUI container definition is tracked. Systemd units and scripts retain internal bind/upstream ports. Review active environment files, HA proxy includes, add-on settings, firewall/NAT rules, IPv6 reachability and external monitoring. `stack.sh check` and `check-mcp.py` default to local URLs and cannot prove public discovery; `MCP_CHECK_URL` can select the new public endpoint. |
| Background work | The Pi worker polls Intervals/Supabase and sends email; Telegram uses polling, not a local inbound webhook. Weekly recap calls the local coach API. These do not depend on external 443. Broken Intervals webhooks can delay notifications until polling catches up, so verify both paths. Externally managed HA sleep-report REST commands and cron jobs are not tracked and require a host-side check. |
| NTC / static assets | The handoff page and privacy policy are hosted on GitHub Pages; Nike deep links and Intervals workout links are independent of this origin. No update is needed. Historical planning documents may describe the old topology; use this deployment guide for current URLs. |

The Training Coach changes are inside the `training-coach-agent` submodule.
Deploy its changed files/revision as well as this repository; updating the
parent alone will not publish uncommitted submodule changes.

### Deployment and verification

1. Update the **active** bridge environment (`.env` for the desktop unit;
   `~/.config/personal-agent/mcp.env` for DietPi), setting the issuer and any
   explicit allowlists to the new authority. Module imports read these
   settings once, so restart `personal-agent-mcp-bridge.service`.
2. Deploy the NGINX include to the Home Assistant add-on's configured include
   directory. Preserve upstream LAN addresses appropriate to the actual host.
   Validate the complete generated config with `nginx -t` inside that add-on,
   then reload/restart it. Keep public 8443 mapped to internal 443.
3. Apply the separate Open WebUI, Home Assistant and Intervals app-setting
   changes above where applicable. Do not rotate unrelated API/database
   credentials solely because the port changed.
4. From outside the LAN, check these unauthenticated endpoints:

   ```bash
   curl -sS -D - -o /dev/null https://webui.err-hass.duckdns.org:8443/mcp
   curl --fail https://webui.err-hass.duckdns.org:8443/.well-known/oauth-protected-resource/mcp
   curl --fail https://webui.err-hass.duckdns.org:8443/.well-known/oauth-authorization-server
   ```

   `/mcp` must return 401 with the port-bearing metadata URL. The documents
   must return 200 with the exact values above, not HTML, proxy redirects or
   a different issuer. A reachable 401 alone is insufficient.
5. Recreate the remote connector, complete PKCE consent, list tools and run
   a read-only tool. Verify refresh, Open WebUI login/chat/WebSocket streaming,
   Home Assistant remote access, and a real Intervals activity notification.

Repository tests cover discovery, registration, PKCE, refresh, resource
binding, stale grants and configured Intervals callbacks. Live NGINX reload,
container settings, TLS renewal and authenticated external integrations
require deployment access. At the original audit time the public service still advertised
the old URLs, the local bridge unit was inactive, no local containers were
running, and the Docker daemon/NGINX binary were unavailable; no remote
deployment or proxy reload was performed.

### Deployment verified on December 19, 2026

- Deployed the bridge fixes to the DietPi checkout, updated its private MCP
  issuer/origin/host settings, and restarted only the MCP bridge. Source,
  environment and SQLite backups were retained privately on the Pi.
- Preserved the Home Assistant proxy's existing Pi upstream addresses,
  validated both changed includes with NGINX, and restarted the NGINX add-on.
  Original includes were backed up outside the active include directory.
- Verified public discovery, dynamic registration, owner consent, PKCE token
  exchange, refresh rotation, OAuth-authenticated initialization with 28
  tools, and a read-only `get_latest_metrics` call. The temporary verification
  client and its grants were removed afterward.
- With approval, restarted Open WebUI using its original image, settings and
  named data volume, adding the new `WEBUI_URL`. Its original stopped
  container and a full private data backup were retained. Public page/health
  checks returned 200, and the WebSocket upgrade returned 101.
- The Intervals receiver and activity worker stayed active. Public webhook
  ingress rejected an invalid secret with 401. The owner subsequently reported
  updating the Intervals app webhook and callback registrations to port 8443.
  The Pi receiver's `INTERVALS_OAUTH_REDIRECT_URI` was updated, its environment
  backed up privately, and only the receiver restarted. The public OAuth start
  redirect contains the new callback, and an authenticated empty webhook
  returned 200. A live OAuth exchange exposed a receiver bug: Intervals
  returned `ACTIVITY:WRITE`, which implies read access, but the receiver only
  accepted `ACTIVITY:READ`. The fix was tested, deployed with a private source
  backup, and the owner confirmed a subsequent authorization succeeded. The
  receiver does not store the resulting temporary token; reauthorization may
  replace an existing OAuth token for this app.
- The owner reported receiving an email for a new non-Strava activity; its
  queue entry reached `done` and its metrics were present. The queue does not
  record whether the webhook or polling created the entry, so real webhook
  delivery and TLS renewal remain unverified.

Direct Automatic and Manual ChatGPT connector creation still failed after
these checks. Query-free diagnostic logging showed no corresponding
ChatGPT HTTP request reaching NGINX. This does not establish whether
the cause was client-side port handling, TLS/SNI, or another pre-HTTP issue.
The subsequent private-plugin tunnel deployment below succeeded.

## OpenAI Secure MCP Tunnel for a private plugin

The corrected 8443 endpoint passes direct OAuth and MCP checks, but ChatGPT
can still fail before making any HTTP request to it. The Home Assistant
add-on rejects TLS without SNI; reports of nonstandard-port discovery
failures are not an official guarantee that ChatGPT supports only 443.
For private plugins, OpenAI provides a supported outbound-only
[Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
It is not a route for public plugin submission or distribution.

1. Create a tunnel in
   [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels)
   and associate it with the target ChatGPT workspace. The operator needs
   Tunnels Read + Use; creating/editing tunnels also requires Manage.
2. Install the current official Linux ARM64 `tunnel-client` release on the
   Pi, verifying its published SHA256 checksum. Follow the
   [official onboarding guide](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md)
   rather than keeping a hardcoded release URL in the runbook.
3. Create the private runtime-key file:

   ```bash
   cp deploy/dietpi/tunnel.env.example "$HOME/.config/personal-agent/tunnel.env"
   chmod 600 "$HOME/.config/personal-agent/tunnel.env"
   ```

   Edit it privately with a runtime API key having Read + Use for the
   tunnel's organization. Do not put a key in chat, command arguments,
   checked-in files, or the MCP bridge's environment.
4. Generate a profile with `tunnel-client init --sample sample_mcp_with_dcr
   --profile personal-agent --tunnel-id <tunnel_id> --mcp-server-url
   http://127.0.0.1:8102/mcp`. Use the Pi's configured LAN listener instead
   of loopback if the bridge is LAN-bound. Keep its health listener on
   loopback. For the current deployment, set these generated profile fields:

   ```yaml
   mcp:
     oauth_trusted_origins:
       - https://webui.err-hass.duckdns.org:8443
     startup_wait_timeout: 60s
   harpoon:
     oauth_forward_origins:
       - https://webui.err-hass.duckdns.org:8443
   health:
     listen_addr: 127.0.0.1:8182
   ```

   Merge these into the existing sections; preserve the generated main
   MCP binding, tunnel ID, and `env:CONTROL_PLANE_API_KEY` secret reference.
5. Run diagnostics with the private runtime file loaded by systemd:

   ```bash
   systemd-run --user --wait --pipe --collect \
     --property=EnvironmentFile="$HOME/.config/personal-agent/tunnel.env" \
     "$HOME/.local/bin/tunnel-client" doctor --profile personal-agent \
       --health.listen-addr 127.0.0.1:0 --explain
   ```

   This checks configuration and local discovery; it does not by itself
   prove successful authenticated polling. The ephemeral health port avoids
   conflicting with an already-running tunnel service.
6. Install and start the user service:

   ```bash
   cp deploy/dietpi/personal-agent-mcp-tunnel.service "$HOME/.config/systemd/user/"
   systemctl --user daemon-reload
   systemctl --user enable --now personal-agent-mcp-tunnel.service
   ```

   Verify both `/healthz` and `/readyz` at the profile's loopback health URL,
   and check that polling is authenticated. Keep the service running while
   creating the plugin and making calls. The unit starts after the MCP
   bridge and follows its explicit stops/restarts.
   Before each start, it checks the public OAuth resource and authorization
   metadata using `MCP_OAUTH_ISSUER_URL` from `mcp.env`. If discovery is
   unavailable, systemd retries every 15 seconds without a start limit;
   inspect the tunnel journal if it remains unavailable. This avoids starting
   with incomplete metadata after a reboot, but cannot guarantee availability
   if the public endpoint fails after the check.
7. In ChatGPT's Add custom MCP server dialog, select **Connection: Tunnel**,
   select the same tunnel, and configure OAuth. Confirm workspace association
   if it is not listed. Verify a real read-only tool call before considering
   setup complete.

The consent page uses the MCP owner's credentials, not Open WebUI credentials
or the OpenAI API key. The default username is `owner`; its password is
`MCP_OAUTH_PASSWORD` in the private MCP environment file, falling back to
`MCP_BRIDGE_TOKEN` only if unset. Authorization requests expire after ten
minutes and permit at most five failed login attempts; start a fresh request
after expiry or lockout. View/edit these values privately.

OAuth resource discovery can traverse the tunnel. The authorization server
and public browser authorization endpoint are not automatically tunneled;
check the actual registration/token routing and OAuth flow rather than
assuming tunnel readiness proves login works. Preserve the existing public
8443 configuration while validating the private route.

### Tunnel deployment verified on December 19, 2026

- Installed the verified official ARM64 client v0.0.23 and generated a
  `personal-agent` profile pointing to the existing Pi LAN MCP listener.
- With explicit approval, reused the project's runtime OpenAI key in a
  separate mode-600 file on the Pi. No admin key, literal profile key,
  bridge credential changes, or permission changes were needed.
- Enabled the user service; verified authenticated read-only tunnel lookup,
  successful polling with zero consecutive failures, complete OAuth
  discovery, and HTTP 200 loopback health/readiness.
- ChatGPT reached the owner authorization page through the tunnel. The first
  login failed because credentials mismatched, not because the transaction
  expired or the resource changed. After using the configured MCP owner
  credentials, the operator confirmed authorization and a real tool call
  both succeeded in ChatGPT.
- The public 8443 URLs remain configured for the separate OAuth browser/API
  endpoints and Open WebUI. The direct ChatGPT pre-HTTP failure is not
  claimed to be fixed by the tunnel.
- Removed the temporary query-free NGINX diagnostic logging, validated the
  cleaned include, and restarted the add-on. Rechecked both resource metadata
  paths, every advertised OAuth URL, the unauthenticated MCP challenge,
  Open WebUI page/health, and tunnel readiness. Rollback backups remain private.
- Final metrics showed 67 completed/accepted response deliveries and no
  terminal delivery failures. One historical `server/discover` HTTP 400
  remained in cumulative dispatch metrics; subsequent initialization and
  tool listing returned 200. Readiness is not a claim that every discovery
  probe succeeded.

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
webhook and OAuth URLs remain unchanged for an upstream-only move. If the
external port also changes, update the Intervals app and receiver environment
as described in the public URL migration section above. Do not run two instances of the webhook receiver behind a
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
