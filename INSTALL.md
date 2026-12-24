# Trip Tracker Installation

For an existing Mileage Logger deployment, complete
[the 1.5.0 rename guide](UPGRADE-1.5.md) before using these installation steps.

This app is intended to run as a Docker Compose stack on an Ubuntu server. The stack includes:

- `postgres`: optional, default-on bundled PostgreSQL database through the `local-postgres`
  Compose profile.
- `ttapp`: FastAPI Trip Tracker app.
- `ttnginx`: web service reverse proxy that serves the web app on HTTP port `80`.
- `cloudflared`: Cloudflare Tunnel connector for public HTTPS access.
- Daily Michigan gas price snapshots run as a background scheduler in the app container.
- Console-only app logging for Docker or Swarm log collection.
- A host app-data bind mount for automatic backups and health-monitor state.

## Requirements

- Ubuntu server with network access.
- Docker Engine with the Docker Compose plugin.
- A DNS name or static IP address for OwnTracks to reach the server.
- Port `80` open to the network where your phone will connect.

For internet-facing use, put HTTPS in front of this stack before using it with real location data.
OwnTracks HTTP mode uses Basic Auth plus payload encryption, but credentials and metadata should
still travel over TLS.

## Install Docker On Ubuntu

If Docker is not installed yet, install it from Docker's Ubuntu repository or from Ubuntu packages.
The simplest package-based install is:

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
```

Confirm Docker Compose works:

```bash
docker compose version
```

If you want to run Docker without `sudo`, add your user to the `docker` group and log out/in:

```bash
sudo usermod -aG docker "$USER"
```

## Get The App

Clone the repository on the server:

```bash
git clone https://github.com/cosmicc/Trip-Tracker.git
cd Trip-Tracker
```

## Create Configuration

Generate a production `.env` file:

```bash
./scripts/init_docker_env.sh
```

This creates `.env` from `.env.docker.example` and generates values for:

- `SECRET_KEY`
- `WEB_LOGIN_PASSWORD`
- `WEB_API_KEY`
- `POSTGRES_PASSWORD`
- `OWNTRACKS_PASSWORD`
- `OWNTRACKS_ENCRYPTION_KEY`

The generated `.env` keeps `COMPOSE_PROFILES=local-postgres`, which deploys the bundled
PostgreSQL container. For a central PostgreSQL server, set `COMPOSE_PROFILES=` and update
`DATABASE_URL` before deploying.

It also runs `scripts/prepare_host_directories.sh`, which uses `mkdir -p` to create
`HOST_DATA_DIR` and the separate `HOST_BACKUP_DIR`. Run the same reusable script after changing
either path. Use `sudo` when your account cannot create the configured directories:

```bash
sudo ./scripts/prepare_host_directories.sh .env
```

When upgrading from v1.3.3 or older, retain automatic backups from the former log-backed backup
directory and move them into the configured `HOST_BACKUP_DIR` before the first start. The
[1.5.0 rename guide](UPGRADE-1.5.md) covers both the legacy and current host paths. Earlier login
audit log files are no longer read or written; new login audits begin in PostgreSQL after the
migration.

Before upgrading from a release that still has the server-side OwnTracks buffer, keep PostgreSQL
online and confirm both Diagnostics queue counts are zero. Do not deploy v1.4.0 or later
while either old queue contains data, because the new release intentionally has no replay worker.
After the upgrade is verified, the old host `owntracks-buffer` directory and Docker
`owntracks_buffer_fallback` volume are unused and can be archived or removed.

Review the file before starting, and set `CLOUDFLARED_TUNNEL_TOKEN` to the token from the
Cloudflare dashboard:

```bash
nano .env
```

Important values:

```env
HTTP_PORT=80
WEB_TRUSTED_PROXY_CIDRS=
WEB_ALLOWED_CIDRS=
SECRET_KEY=<generated-session-secret>
WEB_LOGIN_USERNAME=admin
WEB_LOGIN_PASSWORD=<generated-web-password>
WEB_SESSION_COOKIE_SECURE=true
WEB_SESSION_IDLE_SECONDS=86400
WEB_SESSION_MAX_SECONDS=1209600
WEB_LOGIN_MAX_ATTEMPTS=5
WEB_LOGIN_LOCKOUT_SECONDS=300
PASSKEY_RP_NAME=Trip Tracker
PASSKEY_RP_ID=
PASSKEY_ORIGIN=
CLOUDFLARE_IP_BLOCKING_ENABLED=false
CLOUDFLARE_API_TOKEN=
CLOUDFLARE_ACCOUNT_ID=
CLOUDFLARE_ZONE_ID=
CLOUDFLARE_WEB_HOSTNAME=
CLOUDFLARE_IP_LIST_ID=
CLOUDFLARE_IP_BLOCK_ALLOWLIST=
CLOUDFLARE_AUTO_BLOCK_FAILED_LOGIN_ATTEMPTS=5
CLOUDFLARE_AUTO_BLOCK_HOURS=24
PUSHOVER_ENABLED=false
PUSHOVER_TOKEN=
PUSHOVER_USER=
PUSHOVER_APP_KEY=
PUSHOVER_USER_KEY=
PUSHOVER_DEVICE=
PUSHOVER_PRIORITY=0
APP_HEALTH_MONITOR_INTERVAL_SECONDS=60
APP_HEALTH_REMINDER_INTERVAL_SECONDS=3600
APP_HEALTH_DB_LATENCY_WARNING_MS=500
APP_HEALTH_DB_LATENCY_CRITICAL_MS=2000
APP_HEALTH_DB_LATENCY_SUSTAINED_SECONDS=15
APP_HEALTH_DISK_WARNING_FREE_MB=1000
APP_HEALTH_DISK_CRITICAL_FREE_MB=250
APP_HEALTH_STATE_PATH=/data/app-health-state.json
OWNTRACKS_USERNAME=owntracks
OWNTRACKS_PASSWORD=<generated-password>
OWNTRACKS_SYNC_WAYPOINTS=true
AUTOMATIC_TRIP_PROCESSING_ENABLED=true
AUTOMATIC_TRIP_PROCESSING_INTERVAL_SECONDS=60
OWNTRACKS_PURGE_ENABLED=true
OWNTRACKS_LOCATION_RETENTION_DAYS=90
APP_DATA_DIR=/data
HOST_DATA_DIR=/var/lib/trip-tracker
HOST_BACKUP_DIR=/var/lib/trip-tracker/backups
POSTGRES_DATA_VOLUME=trip-tracker-postgres-data
AUTOMATIC_BACKUPS_ENABLED=true
AUTOMATIC_BACKUP_DIR=/data/backups
AUTOMATIC_BACKUP_RETRY_SECONDS=60
AUTOMATIC_BACKUP_RETENTION=standard
MAX_BACKUP_RESTORE_BYTES=262144000
LOG_LEVEL=info
GAS_PRICE_SOURCE=aaa_current
VEHICLE_MPG=25.0
REPORT_DISPLAY_NAME=
GAS_SNAPSHOT_ENABLED=true
GAS_SNAPSHOT_INTERVAL_SECONDS=86400
GAS_SNAPSHOT_RUN_ON_STARTUP=true
CLOUDFLARED_TUNNEL_TOKEN=
CLOUDFLARED_LOG_LEVEL=info
CLOUDFLARED_METRICS=
CLOUDFLARED_TRANSPORT_PROTOCOL=auto
```

Production requires `SECRET_KEY`, both web credentials, `WEB_API_KEY`, the OwnTracks encryption
key and both OwnTracks Basic Auth credentials. Missing required values or a signing key still set
to `change-me` stop startup. Keep Compose on its loopback binding and use the public HTTPS URL
through Cloudflare Tunnel. Review [Browser login and upgrade](#browser-login-and-upgrade) before
deploying.

The generated `OWNTRACKS_USERNAME`, `OWNTRACKS_PASSWORD`, and `OWNTRACKS_ENCRYPTION_KEY` are what
you enter in OwnTracks HTTP mode. Do not reuse `OWNTRACKS_ENCRYPTION_KEY` as `WEB_API_KEY`; the
latter is only for non-OwnTracks API routes through `Authorization: Bearer <WEB_API_KEY>`.

## Public Web And API Exposure

The web service container exposes rendered web pages and the OwnTracks ingestion API. The public web service only
forwards these API requests:

- `POST /api/owntracks`
- `POST /api/owntracks/`
- `POST /api/pub`
- `POST /api/pub/`

All other `/api/` routes, `/docs`, `/redoc`, and `/openapi.json` return `404` through the web service.
Internal app health checks still call `/api/health` directly inside the app container. Non-OwnTracks
API routes still require `Authorization: Bearer <WEB_API_KEY>` when called from inside the Docker
network or another trusted internal path.

The web service serves custom styled error pages for 400, 401, 403, 404, 405, 408, 413, 429,
500, 502, 503, and 504 responses. The pages explain the error and include a link back to `/login`.
App-generated JSON API errors are not globally intercepted, so API clients such as OwnTracks can
still receive machine-readable responses from the app.

## Browser login and upgrade

1. Keep a private backup and verify access to the deployment settings and current web password.
   Deploy the updated `ttapp` **and** `ttnginx` together. For Swarm use the matching
   [1.6.0 images and stack settings](#docker-swarm-stack-deployment). Keep `ttapp` private
   and restrict direct access to both services to trusted workloads.
2. Set `SECRET_KEY` to a unique random value. The first-install script generates one. For an
   existing installation, generate a replacement in a password manager without regenerating
   the entire environment. A key shorter than 32 characters, with fewer than 8 distinct
   characters, or equal to `WEB_LOGIN_PASSWORD` disables production browser login. An example
   web password also disables login. These additional checks leave OwnTracks ingestion running.
3. Use HTTPS at the browser and preserve the public Host including any non-default port. Browser
   sign-in requests must come from that same origin. Production always sets secure cookies,
   even if an older environment sets `WEB_SESSION_COOKIE_SECURE=false`. Set the optional
   passkey origin and review [visitor filtering](#trusted-tunnel-peers-and-visitor-filtering)
   before updating, particularly if you already use `WEB_ALLOWED_CIDRS` or automatic blocking.
4. Recreate both services with the new settings. The normal startup migration adds server-side
   sessions, challenges and login throttles. Existing browser sessions expire on upgrade.
   Sign in at the public URL, verify logout, check Device Sign-In if enabled, and confirm
   recent OwnTracks events still arrive. Keep the existing OwnTracks credentials, encryption
   key and device URL. No Cloudflare Access changes are required.

### Sessions, passkeys and recovery

Normal sessions expire after 24 hours idle (`WEB_SESSION_IDLE_SECONDS=86400`) or 14 days total
(`WEB_SESSION_MAX_SECONDS=1209600`). Set the idle limit between 60 and 2,592,000 seconds
and the maximum between 900 and 2,592,000 seconds. Invalid limits disable browser access
while keeping ingestion available. Logout revokes the server session. Changing the configured
username, password or signing key invalidates existing sessions. Select **This is a public
device** for password-only sign-in with a 15-minute idle timeout. Logout and timeout request
browser site-data cleanup. This mode disables passkey management, signing out all devices and
restores.

For Device Sign-In, set `PASSKEY_ORIGIN=https://trips.example.com` using your exact public
origin, including a non-default port if needed, without a path. With this setting blank,
production supports password sign-in only. Leave `PASSKEY_RP_ID` blank to derive it from the
origin hostname, or set it to that exact hostname without a port. `PASSKEY_RP_NAME` is the
prompt label. Existing passkeys must belong to the configured username and work for this
hostname. The authenticator must verify you, for example with a PIN or biometric.

Use Diagnostics on a trusted device. Confirm each passkey addition or removal and **Sign out
of all devices** with the current password or a fresh verification using an existing passkey.
Use the password for the first enrollment. A recognized browser can prompt once automatically
at sign-in. Canceling still leaves password sign-in available. [Restoring a backup](#backups)
requires the password and typed confirmation.

If a passkey is unavailable, sign in with the password. For a lost password, replace
`WEB_LOGIN_PASSWORD` in your deployment settings, redeploy the app and review registered
keys. A password change alone does not revoke a passkey. Remove lost keys in Diagnostics.
Before rolling back to older cookie handling or restoring a database snapshot, rotate
`SECRET_KEY` to a fresh value and keep it out of old configuration restores so previously
revoked cookies cannot become valid again.

### Trusted tunnel peers and visitor filtering

**Default, `WEB_TRUSTED_PROXY_CIDRS` blank.** Password and configured passkey login remain
available. nginx ignores forwarded visitor addresses. Diagnostics cannot attribute these
requests to a verified IP, `WEB_ALLOWED_CIDRS` is inactive and automatic Cloudflare blocking
is disabled. Repeated failures trigger per-browser backoff. A new browser or cleared cookies
can reset that protection. An overall nginx request limit still applies.

**Swarm:** use the fixed subnet of the [dedicated tunnel overlay](#swarm-tunnel-network).
Per-task IP addresses and the peers nginx sees through the service VIP can change independently.
Never trust the backend network, a shared overlay or Cloudflare's public edge ranges.

**Standalone Compose:** compare nginx access logs for your browser request with the isolated
Docker network configuration. Compose may show the host bridge gateway. Only trust an address
if every sender behind it is a trusted connector that overwrites `CF-Connecting-IP`.
Keep the setting blank if other workloads can appear under that address.

Set `WEB_TRUSTED_PROXY_CIDRS` identically for `ttnginx` and `ttapp` using specific IPs or
narrow CIDRs. Optionally set `WEB_ALLOWED_CIDRS` on nginx to the **visitor** IPs or networks
allowed to reach the browser interface. This standalone example uses documentation addresses.
Replace them before use.

```env
WEB_TRUSTED_PROXY_CIDRS=192.0.2.10/32,192.0.2.11/32
WEB_ALLOWED_CIDRS=203.0.113.0/24
```

With trusted peers configured, nginx requires a listed peer and a single valid
`CF-Connecting-IP`. A blank visitor list allows all visitors through those peers. Invalid
CIDR settings in this mode deny browser access and log a warning. Direct browser requests
to nginx also fail without a verified address. Before relying on filtering, check an allowed
and a denied browser network and compare your successful login IP in Diagnostics. These
controls leave the four OwnTracks POST paths and their retry responses unchanged.

See [Cloudflare browser blocks](#cloudflare-browser-blocks) for the optional WAF setup.

`WEB_LOGIN_MAX_ATTEMPTS` and `WEB_LOGIN_LOCKOUT_SECONDS` default to five failed attempts and
a five-minute lockout. With verified addresses, password and passkey checks share a visitor
budget. nginx limits authentication traffic to 20 requests per second overall with a burst
of 40, plus 2 per second per verified address with a burst of 12. It caps password login
bodies at 16 KiB and passkey and session management requests at 64 KiB. The larger backup
upload allowance remains separate.

### Cloudflare browser blocks

Version 1.5.5 replaces zone-wide IP Access Rules for **both** automatic and manual blocks.
Older releases can still create broad blocks while running. Before upgrading, review any old
Trip Tracker rules and remove unwanted ones through the old Diagnostics page. Old rules
persist independently. The new app never changes them, even after a backup restore.

1. Create a dedicated Cloudflare account [IP list](https://developers.cloudflare.com/waf/tools/lists/)
   named `trip_tracker_web_blocks`. Keep it empty initially and never reuse it in another rule.
2. Add one enabled **Block** custom rule on the zone. Replace only the example hostname in
   this expression. Use the expression editor to preserve the exact paths.

```text
(http.host eq "trips.example.com" and ip.src in $trip_tracker_web_blocks and not (http.request.uri.path in {"/api/owntracks" "/api/owntracks/" "/api/pub" "/api/pub/"}))
```

3. Set `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_ZONE_ID` and `CLOUDFLARE_IP_LIST_ID` to their
   32-character IDs. Set `CLOUDFLARE_WEB_HOSTNAME` to the same hostname as the rule, without
   a scheme, port or path. Provide a dedicated `CLOUDFLARE_API_TOKEN` with
   [Account Filter Lists Edit](https://developers.cloudflare.com/api/rules/lists/items/methods/create/)
   for this account and [Zone WAF Read](https://developers.cloudflare.com/waf/custom-rules/custom-rulesets/)
   for this zone. Keep it separate from the tunnel token. No firewall edit permission is
   needed. The token can modify other lists on that account, so protect it as a secret.
   Before adding an IP, the app checks the zone's custom rules for exactly one enabled
   Block rule using this list and the exact expression above. Any change, even formatting,
   can stop new blocks. The app can still remove its own entries after a rule change.
4. Enable `CLOUDFLARE_IP_BLOCKING_ENABLED=true` on the new app. Set
   `CLOUDFLARE_IP_BLOCK_ALLOWLIST` to trusted IPs or CIDRs separated by commas.
   Automatic blocking starts at `CLOUDFLARE_AUTO_BLOCK_FAILED_LOGIN_ATTEMPTS` consecutive
   failed sign-ins from a verified visitor. Locked-out retries and failed security
   confirmations do not create blocks. Configure the same trusted peers on both services.
5. After deploying, compare a successful login IP in Diagnostics with your public IP. Add and
   remove a reserved test IP such as `192.0.2.123` in Diagnostics and verify the matching list
   entry appears and disappears. Confirm recent OwnTracks uploads continue.

The path check ignores query strings. It excludes upload requests from this rule only.
Other Cloudflare rules, nginx restrictions and OwnTracks authentication remain in effect.
The app keeps manual reasons locally and changes one list item at a time. If an update
times out, check the list before retrying. Review historical zone rule IDs separately.
To stop enforcement, disable this custom rule and turn off the app flag. The flag alone
does not remove existing entries. Keep blocking disabled if rolling back to an older app.

#### Automatic block expiry in 1.5.7

Set `CLOUDFLARE_AUTO_BLOCK_HOURS` on `ttapp` to a whole number of hours from 1 to 8760.
The default is 24. Invalid values log a warning and fall back to 24 so device uploads can
continue. The app calculates deadlines from the original UTC creation time, including for
existing automatic browser blocks. Shortening this setting can make a block due immediately.
Restarting the app does not renew a block.

With blocking enabled and configured, the app checks at startup and about once a minute.
Overdue entries are eligible on the first check. Large backlogs are processed in batches of
ten. Cloudflare or database outages can delay removal. The app retries and keeps the local
record until it confirms the matching item is gone. Leave the app and token enabled for cleanup.
Historical zone rules and items on other lists require separate review.

**Diagnostics → Cloudflare Blocked IPs** shows the local expiry time or **Removal pending**.
To keep an automatic block permanently, submit its IP and a reason in the manual block form.
Manual blocks stay until you remove them. For early recovery, sign in from a different
network and remove the original IP there. The separate login lockout can still apply.

## Start The Stack

Build and start everything:

```bash
docker compose up -d --build
```

Check status:

```bash
docker compose ps
```

Expected result:

- `postgres` healthy.
- `ttapp` healthy.
- `ttnginx` running.
- `cloudflared` running.

Open the public HTTPS address in your browser, replacing the example hostname with yours.

```text
https://trips.example.com/
```

The app container runs database migrations automatically on startup.

## Portainer Stack Install

Portainer can deploy this repository directly from GitHub using `docker-compose.yml`.
The Compose file does not use `env_file`, so Portainer does not need a `.env` file mounted beside
the stack.

In Portainer:

1. Go to `Stacks`.
2. Add a new stack.
3. Choose the Git repository option.
4. Repository URL:

```text
https://github.com/cosmicc/Trip-Tracker.git
```

5. Compose path:

```text
docker-compose.yml
```

6. Import or enter the environment variables from `.env.docker.example`.
7. Change these required secret values before deploying:
   - `SECRET_KEY`
   - `WEB_LOGIN_PASSWORD` for the configured `WEB_LOGIN_USERNAME`
   - `WEB_API_KEY`
   - `DATABASE_URL`
   - `OWNTRACKS_PASSWORD`
   - `OWNTRACKS_ENCRYPTION_KEY`
   - `CLOUDFLARED_TUNNEL_TOKEN`
   - `POSTGRES_PASSWORD` when using the default bundled PostgreSQL profile
8. Review [browser login](#browser-login-and-upgrade), including optional passkeys and verified
   visitor IP filtering.
9. Deploy the stack.

If you change `POSTGRES_PASSWORD`, make sure `DATABASE_URL` uses the same password:

```env
POSTGRES_PASSWORD=your-db-password
DATABASE_URL=postgresql+psycopg://triptracker:your-db-password@postgres:5432/trip_tracker
```

To use a central PostgreSQL server on your network, set `COMPOSE_PROFILES=` so Compose skips the
bundled `postgres` service, then point `DATABASE_URL` at the remote server:

```env
COMPOSE_PROFILES=
DATABASE_URL=postgresql+psycopg://triptracker:your-db-password@central-db-host:5432/trip_tracker
```

The app waits for and runs migrations against the configured `DATABASE_URL`. When
`COMPOSE_PROFILES=` is blank, `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` are ignored by
Compose because the bundled PostgreSQL container is not deployed. For a network database, tune
`DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW`, `DATABASE_POOL_TIMEOUT_SECONDS`,
`DATABASE_POOL_RECYCLE_SECONDS`, `DATABASE_CONNECT_TIMEOUT_SECONDS`, and `DB_WAIT_TIMEOUT_SECONDS`
only if the central server or network latency requires different limits.
If the database password contains URL-reserved characters, encode it before adding it to
`DATABASE_URL`; for example, `@` becomes `%40`, `:` becomes `%3A`, `/` becomes `%2F`, and `%`
becomes `%25`.

If the configured database is unreachable at startup, Docker starts the app in outage mode instead
of stopping the container. Browser pages show a responsive service-unavailable page, non-OwnTracks
API routes return `503` JSON, and OwnTracks HTTP requests receive a fast retryable `503` with
`Retry-After: 30`. The OwnTracks mobile app retains unsuccessful messages and resends them later.
Before a recovered endpoint accepts a message, the app verifies Alembic migrations, stores the
payload in PostgreSQL, and only then returns `200`. Exact HTTP retries do not create duplicate raw
events. Automatic trip processing, gas snapshots, and automatic backups pause their
database-writing passes while PostgreSQL is unreachable.
Keep `APP_HEALTHCHECK_START_PERIOD` longer than `DB_WAIT_TIMEOUT_SECONDS`. This gives the
entrypoint time to wait for PostgreSQL and then start limp mode before Docker or Swarm counts
healthcheck failures against the app task.

The app will receive configuration from the environment variables imported into the Portainer
stack.

## Docker Swarm Stack Deployment

Use `docker-stack.yml` only for Docker Swarm. Keep `docker-compose.yml` for normal Compose or
Portainer standalone stacks.

### Swarm tunnel network

Starting with 1.5.6, create a dedicated external overlay once on a Swarm manager. The stack
references it by name, so it survives stack removal and recreation. Skip creation if it already
exists with the correct settings. Check Docker networks and LAN/VPN routes first. Choose an
unused private /24 for this deployment and keep it reserved. Replace the example subnet below.

```bash
export WEB_TRUSTED_PROXY_CIDRS=192.0.2.0/24
docker network create --driver overlay --scope swarm --subnet "$WEB_TRUSTED_PROXY_CIDRS" trip-tracker-tunnel
docker network inspect trip-tracker-tunnel --format '{{.Driver}} {{.Scope}} {{.Attachable}} {{json .IPAM.Config}}'
```

Verify `overlay swarm false` and the exact subnet you selected. Leave manual attachment disabled.
Keep this network exclusive to the two tunnel connectors and nginx. Swarm administrators can
attach other services, so check membership before trusting the subnet. Use a separate network
name and subnet for each additional installation. Keep outbound connectivity for the connectors.

| Service | trip-tracker-tunnel | trip-tracker-internal |
|---|---|---|
| cloudflared (two replicas) | Yes | No |
| ttnginx | Yes | Yes |
| ttapp and optional postgres | No | Yes |

### Portainer upgrade and images

1. Save a backup and the old stack settings. Update the **existing** stack using
   [docker-stack.yml](docker-stack.yml). Preserve your volumes, database, secrets and tunnel.
   If customized, merge the network memberships above and the top-level external network
   definition. Keep both replicas and the origin `http://ttnginx`. No ports are published.
2. Set `WEB_TRUSTED_PROXY_CIDRS` in Portainer to the exact dedicated subnet from the inspection
   above. The stack passes it to both nginx and the app. Replace both old /32 entries.
   Leave `WEB_ALLOWED_CIDRS` unchanged. A blank trusted setting disables automatic blocking.
3. Set the two image tags below and update the stack in place. The network and service
   changes must be deployed together. Allow for a short interruption during the switch.
   Keep the OwnTracks URL, Basic Auth, encryption key and WAF exclusions unchanged.
4. Verify all four tasks are running, the login page opens, Diagnostics shows your visitor
   IP, and the next OwnTracks upload arrives. No database migration is required from 1.5.5.

nginx uses Docker DNS to resolve `ttapp:8000` at runtime. During app startup, a missing
upstream returns retryable JSON (503 with `Retry-After: 30`) on the four OwnTracks POST paths.
nginx recovers without a restart. If a browser returns 403, check the configured subnet against
the actual tunnel network and the peers nginx sees. Do not broaden trust to the backend.
For rollback to 1.5.5, restore the prior stack and both image tags together. Recheck the old
peer addresses before using them. Keep the external overlay for the next upgrade.

Swarm does not build images during `docker stack deploy`, does not support Compose profiles, and
does not preserve the normal Compose loopback-only nginx port binding. The Swarm stack therefore
uses image tags and overlay networking. The `Build and publish Swarm images` GitHub workflow
publishes the app and nginx images to GHCR with the package version, `latest`, and an immutable
commit-SHA tag. For [the login upgrade](#browser-login-and-upgrade), set both image variables
in the existing Portainer stack.

```bash
APP_IMAGE=ghcr.io/cosmicc/trip-tracker-app:1.6.0
NGINX_IMAGE=ghcr.io/cosmicc/trip-tracker-nginx:1.6.0
```

**Upgrading from 1.5.8** requires both 1.6.0 images. No database or backup format
change is required. Add `AUTOMATIC_BACKUP_RETENTION` to `ttapp.environment` as
shown under [Automatic backup cleanup](#automatic-backup-cleanup) to opt in.
The default still prunes immediately. To roll back, wait for maintenance to end,
remove the optional guard mount and setting, and redeploy both 1.5.8 tags.
Older releases may delete expired files at startup.

**Upgrading from 1.5.7** requires only the two image changes above. Keep the same stack,
database, volumes and settings. No schema migration is needed. After redeploying, check
the version in the app and compare current-month mileage and reimbursement on Dashboard
and Work Trips. Reload both pages after the background processor finishes its first pass.
The first request for an uncached month may take longer. To roll back, set both tags back
to `1.5.7` and redeploy the same stack. The in-memory summaries need no cleanup.

From 1.5.6, keep the existing overlay, trusted subnet, token, WAF rule and OwnTracks settings.
The two image updates enable [24-hour expiry](#automatic-block-expiry-in-157) by default.
To make the lifetime editable in Portainer, add the `CLOUDFLARE_AUTO_BLOCK_HOURS` mapping
below under `ttapp.environment`. No migration is needed. Rolling both tags back to 1.5.6
stops cleanup and does not recreate removed blocks.

When upgrading from 1.5.3 or 1.5.4, also follow the [browser upgrade](#browser-login-and-upgrade) and [WAF setup](#cloudflare-browser-blocks).
Keep the existing stack name, PostgreSQL configuration, mounts, OwnTracks settings and tunnel.
For customized stacks, merge these environment mappings in addition to the network changes.
Portainer variables only reach a container when the stack file passes them through.

```yaml
services:
  ttapp:
    environment:
      CLOUDFLARE_ACCOUNT_ID: "${CLOUDFLARE_ACCOUNT_ID:-}"
      CLOUDFLARE_ZONE_ID: "${CLOUDFLARE_ZONE_ID:-}"
      CLOUDFLARE_WEB_HOSTNAME: "${CLOUDFLARE_WEB_HOSTNAME:-}"
      CLOUDFLARE_IP_LIST_ID: "${CLOUDFLARE_IP_LIST_ID:-}"
      CLOUDFLARE_AUTO_BLOCK_HOURS: "${CLOUDFLARE_AUTO_BLOCK_HOURS:-24}"
      WEB_SESSION_COOKIE_SECURE: "${WEB_SESSION_COOKIE_SECURE:-true}"
      WEB_SESSION_IDLE_SECONDS: "${WEB_SESSION_IDLE_SECONDS:-86400}"
      WEB_SESSION_MAX_SECONDS: "${WEB_SESSION_MAX_SECONDS:-1209600}"
      WEB_TRUSTED_PROXY_CIDRS: "${WEB_TRUSTED_PROXY_CIDRS:-}"
  ttnginx:
    environment:
      WEB_TRUSTED_PROXY_CIDRS: "${WEB_TRUSTED_PROXY_CIDRS:-}"
```

These mappings have defaults. Set `PASSKEY_ORIGIN` for Device Sign-In. Check
[trusted peers](#trusted-tunnel-peers-and-visitor-filtering) **before** updating if you use
visitor filtering or automatic blocks. The single app and nginx tasks use stop-first updates,
so allow for a short interruption. After redeploying, verify both images, sign in again
and check that recent OwnTracks events arrive.

If the GHCR packages are private, configure GHCR registry credentials in Portainer or authenticate
the Swarm deployment with a GitHub token that can read packages.

`docker stack deploy` does not accept `--env-file`. In Portainer Swarm mode, enter the variables
from `.env.docker.example` in the stack environment editor. From the command line, export the
needed variables in the shell before deploying.

Remote PostgreSQL Swarm deployment:

```bash
export APP_IMAGE=ghcr.io/cosmicc/trip-tracker-app:1.6.0
export NGINX_IMAGE=ghcr.io/cosmicc/trip-tracker-nginx:1.6.0
export DATABASE_URL=postgresql+psycopg://triptracker:url_encoded_password@central-db-host:5432/trip_tracker
docker stack deploy -c docker-stack.yml trip-tracker
```

Bundled PostgreSQL Swarm deployment:

```bash
export APP_IMAGE=ghcr.io/cosmicc/trip-tracker-app:1.6.0
export NGINX_IMAGE=ghcr.io/cosmicc/trip-tracker-nginx:1.6.0
export DATABASE_URL=postgresql+psycopg://triptracker:your-db-password@postgres:5432/trip_tracker
docker stack deploy -c docker-stack.yml -c docker-stack.local-postgres.yml trip-tracker
```

For Swarm, configure the Cloudflare Tunnel public hostname origin service as:

```text
http://ttnginx
```

This service-name change does not rename the existing Portainer environment variables. Continue
using `APP_IMAGE`, `NGINX_IMAGE`, `APP_UID`, `APP_GID`, `HOST_DATA_DIR`, and `HOST_BACKUP_DIR`.
Existing 1.4.4 deployments must change the Cloudflare Tunnel origin from `http://mlnginx` to
`http://ttnginx`. Swarm replaces the former `<stack>_mlapp` and `<stack>_mlnginx` services with
`<stack>_ttapp` and `<stack>_ttnginx`; a short interruption is expected during that replacement.
The stack runs two `cloudflared` replicas with at most one per node, a five-second restart delay,
and start-first rolling updates. No additional tunnel token is required; both replicas use the
existing `CLOUDFLARED_TUNNEL_TOKEN`.

The Swarm stack intentionally does not publish nginx directly. If you add a published port later,
remember Swarm publishes it on the node interface, not as the normal Compose-only
`127.0.0.1:${HTTP_PORT}` binding.

Keep `HOST_DATA_DIR` and `HOST_BACKUP_DIR` available on every Swarm node that can run the `ttapp`
task. The optional
`postgres_data` named volume is node-local unless your Swarm volume driver provides shared storage.
The Swarm `ttapp` task runs as `${APP_UID:-1000}:${APP_GID:-100}`. Set `APP_UID` and `APP_GID` in the
Portainer stack environment when your shared-storage ownership differs. On every eligible node,
create missing paths and parents using the values exported from Portainer or saved in `.env`:

```bash
sudo ./scripts/prepare_host_directories.sh .env
```

Ensure both host directories are writable by the configured container identity. Follow
[UPGRADE-1.5.md](UPGRADE-1.5.md) when moving an existing shared-storage layout; the app does not
move host files automatically.

Open Diagnostics at your public HTTPS address.

```text
https://trips.example.com/diagnostics
```

It shows app status, recent database records, and database-backed web-login audits.

## Configure OwnTracks

In OwnTracks on Android:

1. Set connection mode to `HTTP`.
2. Set the URL to:

```text
http://your-server/api/owntracks
```

3. Set HTTP Basic Auth credentials:
   - Username: value of `OWNTRACKS_USERNAME` in `.env`
   - Password: value of `OWNTRACKS_PASSWORD` in `.env`
4. Set payload encryption:
   - Encryption key: value of `OWNTRACKS_ENCRYPTION_KEY` in `.env`
5. Set Identification:
   - Username: your name or short ID, for example `ian`
   - Device name: your phone name, for example `pixel`
   - Tracker ID: two letters, for example `IP`
6. Set monitoring mode to `Move`.
7. Grant location permission `Allow all the time`.
8. Disable Android battery optimization for OwnTracks.
9. Publish a test payload or trigger a waypoint transition to confirm the server receives OwnTracks.

For work waypoints, add OwnTracks regions/waypoints on the phone. Keep OwnTracks location
reporting enabled so the app receives location updates between waypoint transitions. OwnTracks
sends its HTTP payloads to the configured endpoint, where the app processes supported waypoint,
transition, and location messages.

You can also use the Recorder-compatible endpoint:

```text
http://your-server/api/pub
```

The app supports both `/api/owntracks` and `/api/pub`, including their trailing-slash aliases.

## Waypoint Trip Detection

Trips are generated from OwnTracks waypoint transition events.

Default behavior:

- A trip is created from a waypoint `leave` event followed by another waypoint `enter` event.
- The destination `enter` event must be confirmed by at least
  `OWNTRACKS_WAYPOINT_DWELL_MINUTES` minutes of later OwnTracks coordinate data inside that saved
  waypoint's radius. The default is 5 minutes so driving through a waypoint does not create a trip.
  OwnTracks region labels by themselves do not confirm a visit.
- `Home` is the exact waypoint name for home.
- `Home` to `Home` is never a trip.
- Trips between the same non-home waypoint are kept.
- If an `enter` event arrives without a matching `leave`, the app infers the origin from the
  previous waypoint. If there is no previous waypoint and the destination is not `Home`, the app
  assumes the missed origin was `Home`.

Trip generation is automatic. Every incoming OwnTracks location or transition payload is stored in
`owntracks_locations` and immediately triggers trip recalculation for that payload's
`LOCAL_TIMEZONE` day. Generated trip rows are stored in `trips`.
OwnTracks `tst` event time is the authoritative timestamp for trip dates and ordering; the server
receive time is kept separately for diagnostics because phone data can be buffered.
The server can run on UTC; app day/month selection, dashboard time, and gas
snapshot dates use `LOCAL_TIMEZONE`, default `America/Detroit` for EST/EDT.

Generated mileage uses this order:

1. OwnTracks location path distance from the location updates received between the waypoint
   `leave` and `enter` events.
2. Waypoint-to-waypoint distance when OwnTracks path data is not available.

If a trip window has only transition events and no location updates between them, the app falls
back to waypoint distance. Odometer values are never used to calculate trip distance, Dashboard
trip plus non-trip totals, or monthly trip plus non-trip totals. Edit a trip's miles on the
`Trips` page when the generated mileage needs correction. A distance correction resequences that month's displayed
start and end odometers in chronological trip order. Deleting a trip from the
`Trips` page also saves an exact deleted-trip record so only that same OwnTracks transition pair
is not generated again; future trips with the same route are still generated normally.
The checkpoint odometer is advanced from OwnTracks path distance between received points even when
those points do not become a trip. Each processed OwnTracks location row stores the rolling
odometer value for that point, and generated trips use those rolling values for start and end
odometers. The trip end odometer is always advanced from the start odometer by the stored trip
distance so the odometer display follows the trip miles. Segments fully inside the same saved
waypoint are ignored to reduce stationary GPS drift. Manual odometer entries on Diagnostics reset
the checkpoint to the entered value and OwnTracks distance continues from that new rolling value.

## Cloudflare Tunnel

The Compose file includes `cloudflared` as a normal required service for a remotely managed
Cloudflare Tunnel. The `cloudflared` container uses host networking so it can reach the host-bound
web service listener. In the Cloudflare dashboard, publish the application route to the host listener:

```text
http://127.0.0.1:80
```

The Compose stack always publishes the web service on `127.0.0.1:${HTTP_PORT:-80}`. To use a different
local tunnel port, set:

```env
HTTP_PORT=2082
```

Then set the Cloudflare Tunnel service URL to:

```text
http://127.0.0.1:2082
```

Configure [trusted tunnel peers](#trusted-tunnel-peers-and-visitor-filtering) separately if you
need verified visitor IPs for login audits, filtering or automatic blocking.

Then set:

```env
CLOUDFLARED_TUNNEL_TOKEN=your-cloudflare-tunnel-token
CLOUDFLARED_LOG_LEVEL=info
CLOUDFLARED_METRICS=
CLOUDFLARED_TRANSPORT_PROTOCOL=auto
```

Start the normal stack:

```bash
docker compose up -d --build
```

The web app also starts a background processor. It recalculates the current local day on a short
interval and finalizes completed local days. After trip processing updates its checkpoint,
processed OwnTracks location/event rows older than `OWNTRACKS_LOCATION_RETENTION_DAYS` are purged
automatically, with an enforced minimum retention of 90 days. Trips, odometer fields, waypoints,
reports, gas price records, monthly OwnTracks summary rollups, backups, and other derived app data
are not removed by this purge.

Configuration:

```env
OWNTRACKS_SYNC_WAYPOINTS=true
OWNTRACKS_DEFAULT_SITE_RADIUS_M=150
LOCAL_TIMEZONE=America/Detroit
AUTOMATIC_TRIP_PROCESSING_ENABLED=true
AUTOMATIC_TRIP_PROCESSING_INTERVAL_SECONDS=60
OWNTRACKS_PURGE_ENABLED=true
OWNTRACKS_LOCATION_RETENTION_DAYS=90
OWNTRACKS_WAYPOINT_DWELL_MINUTES=5
OWNTRACKS_TRAVEL_DISTANCE_M=50.0
WEB_TRUSTED_PROXY_CIDRS=
WEB_ALLOWED_CIDRS=
WEB_LOGIN_USERNAME=admin
WEB_LOGIN_PASSWORD=<generated-web-password>
WEB_SESSION_COOKIE_SECURE=true
WEB_SESSION_IDLE_SECONDS=86400
WEB_SESSION_MAX_SECONDS=1209600
WEB_LOGIN_MAX_ATTEMPTS=5
WEB_LOGIN_LOCKOUT_SECONDS=300
PASSKEY_RP_NAME=Trip Tracker
PASSKEY_RP_ID=
PASSKEY_ORIGIN=
CLOUDFLARE_IP_BLOCKING_ENABLED=false
CLOUDFLARE_API_TOKEN=
CLOUDFLARE_ACCOUNT_ID=
CLOUDFLARE_ZONE_ID=
CLOUDFLARE_WEB_HOSTNAME=
CLOUDFLARE_IP_LIST_ID=
CLOUDFLARE_IP_BLOCK_ALLOWLIST=
CLOUDFLARE_AUTO_BLOCK_FAILED_LOGIN_ATTEMPTS=5
CLOUDFLARE_AUTO_BLOCK_HOURS=24
PUSHOVER_ENABLED=false
PUSHOVER_TOKEN=
PUSHOVER_USER=
PUSHOVER_APP_KEY=
PUSHOVER_USER_KEY=
PUSHOVER_DEVICE=
PUSHOVER_PRIORITY=0
APP_HEALTH_MONITOR_INTERVAL_SECONDS=60
APP_HEALTH_REMINDER_INTERVAL_SECONDS=3600
APP_HEALTH_DB_LATENCY_WARNING_MS=500
APP_HEALTH_DB_LATENCY_CRITICAL_MS=2000
APP_HEALTH_DB_LATENCY_SUSTAINED_SECONDS=15
APP_HEALTH_DISK_WARNING_FREE_MB=1000
APP_HEALTH_DISK_CRITICAL_FREE_MB=250
APP_HEALTH_STATE_PATH=/data/app-health-state.json
HTTP_PORT=80
APP_DATA_DIR=/data
HOST_DATA_DIR=/var/lib/trip-tracker
HOST_BACKUP_DIR=/var/lib/trip-tracker/backups
AUTOMATIC_BACKUPS_ENABLED=true
AUTOMATIC_BACKUP_DIR=/data/backups
AUTOMATIC_BACKUP_RETRY_SECONDS=60
AUTOMATIC_BACKUP_RETENTION=standard
MAX_BACKUP_RESTORE_BYTES=262144000
```

When `OWNTRACKS_SYNC_WAYPOINTS=true`, published OwnTracks waypoint payloads create or update app
waypoints. Location `inregions` values are only used to match already-saved waypoints; they do not
create new waypoints.

See [Browser login and upgrade](#browser-login-and-upgrade) for session and passkey settings.
Diagnostics shows successful logins, failures and temporary lockouts from PostgreSQL audit
records. New failures omit the submitted username and password length. Historical audit
records remain readable. Raw submitted passwords are never stored.

Manual and automatic browser IP blocks use a dedicated Cloudflare list. Before enabling
`CLOUDFLARE_IP_BLOCKING_ENABLED`, follow [Cloudflare browser blocks](#cloudflare-browser-blocks).
The rule excludes all four OwnTracks upload paths. Automatic blocking requires trusted peers
and a verified visitor IP. A successful login resets that visitor's failure count.

Set `PUSHOVER_ENABLED=true`, `PUSHOVER_TOKEN` to your Pushover app API token, and `PUSHOVER_USER`
to your user/group key to receive app-health notifications. `PUSHOVER_APP_KEY` and
`PUSHOVER_USER_KEY` are accepted aliases. The app watches database availability and latency,
free disk space, active web-login lockouts, and app-managed Cloudflare blocks. High latency must
remain above its warning or critical threshold for
`APP_HEALTH_DB_LATENCY_SUSTAINED_SECONDS` before Pushover sends an alert. Disk warning and critical
alerts use `APP_HEALTH_DISK_WARNING_FREE_MB` and `APP_HEALTH_DISK_CRITICAL_FREE_MB`, not a disk-used
percentage. It sends one
degraded/unavailable notification when the issue
set changes, repeats the current unhealthy state every
`APP_HEALTH_REMINDER_INTERVAL_SECONDS` (3,600 seconds by default), and sends one restored
notification when all monitored checks are healthy.
The Diagnostics page marks travel when recent OwnTracks movement outside saved waypoints covers at
least `OWNTRACKS_TRAVEL_DISTANCE_M` meters.

## Test Ingestion

From the server, send a test point:

```bash
source .env
python - <<'PY'
import base64
import json
import os
import urllib.request
from datetime import datetime, UTC

from nacl.secret import SecretBox

key = os.environ["OWNTRACKS_ENCRYPTION_KEY"].encode("utf-8").ljust(SecretBox.KEY_SIZE, b"\0")
payload = {
    "_type": "location",
    "lat": 42.3314,
    "lon": -83.0458,
    "tst": int(datetime.now(UTC).timestamp()),
    "tid": "IP",
    "topic": "owntracks/test/phone",
}
encrypted = SecretBox(key).encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
body = json.dumps({
    "_type": "encrypted",
    "data": base64.b64encode(bytes(encrypted)).decode("ascii"),
}).encode("utf-8")
request = urllib.request.Request(
    f"http://127.0.0.1:{os.environ.get('HTTP_PORT', '80')}/api/owntracks",
    data=body,
    method="POST",
    headers={
        "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(
            f"{os.environ['OWNTRACKS_USERNAME']}:{os.environ['OWNTRACKS_PASSWORD']}".encode()
        ).decode("ascii"),
    },
)
print(urllib.request.urlopen(request, timeout=10).status)
PY
```

Expected response:

```json
[]
```

Sign in through the public HTTPS address to view the newest stored point in Diagnostics.

```text
https://trips.example.com/diagnostics
```

## Configure Waypoints And Reports

1. Open your public HTTPS address and sign in.
2. Add work waypoints in OwnTracks and publish them to the server.
3. Go to `Waypoints` to review saved waypoints or export an OwnTracks waypoint backup.
4. Configure OwnTracks to send waypoint transition events and normal location updates.
5. Review automatically generated trips from the `Trips` page.
6. Open `Trips`, choose the report month/year, add manual trips, and correct waypoints or miles if
   needed.
7. Confirm `VEHICLE_MPG` is set correctly and add or fetch the monthly gas price for that month.
8. Click `Download PDF Report` to generate and download the PDF.

The PDF can be generated for any retained month that has trips and a saved monthly gas price or
daily gas snapshots for that month. The automatic OwnTracks purge removes only processed raw
OwnTracks rows after the retention window and keeps generated trips locked in.
Set `REPORT_DISPLAY_NAME` in `.env` when the downloaded PDF should identify the report submitter;
when set, the name appears under the PDF title as `Submitted by:`.
The PDF report title shows the selected report month as a month name and year, such as
`Mileage Log - June 2026`.
The PDF summary highlights the final total reimbursement dollar amount with a yellow background.

Reimbursement is calculated as:

```text
total trip miles / VEHICLE_MPG = reimbursement gallons
reimbursement gallons * Michigan monthly average gas price = total reimbursement
```

PDF reports use a portrait page layout and are generated only when you click `Download PDF Report`;
they are streamed to the browser and are not saved on the server.

Runtime, request, worker, trip-calculation, and debug logs are written only to container
stdout/stderr. Use `docker compose logs -f ttapp` for Compose or
`docker service logs -f <stack>_ttapp` for Swarm. No application log file is created.
Log timestamps are formatted in `LOCAL_TIMEZONE`, and Docker Compose also sets the container `TZ`
value from `LOCAL_TIMEZONE`.
Set `LOG_LEVEL` to `debug`, `info`, or `warning`. Error log lines are always included.

## Gas Price Snapshot Scheduler

The app container runs the gas price snapshot scheduler when `GAS_SNAPSHOT_ENABLED=true`. It uses
the same command that remains available for manual or host-timer runs:

```bash
trip-tracker gas-snapshot
```

By default Docker runs one snapshot on app startup and then every 24 hours.

Relevant `.env` settings:

```env
GAS_PRICE_SOURCE=aaa_current
GAS_SNAPSHOT_ENABLED=true
GAS_SNAPSHOT_INTERVAL_SECONDS=86400
GAS_SNAPSHOT_RUN_ON_STARTUP=true
```

View gas snapshot logs with the normal app logs:

```bash
docker compose logs -f ttapp
```

You can disable the in-app scheduler with `GAS_SNAPSHOT_ENABLED=false` and use a host systemd
timer instead of cron. For example, a timer can run
`docker compose exec -T ttapp trip-tracker gas-snapshot` every 24 hours while the app container
keeps serving requests. Do not try to run systemd inside the app container; the Docker image runs a
single application process.

Optional host service:

```ini
# /etc/systemd/system/trip-tracker-gas-snapshot.service
[Unit]
Description=Trip Tracker gas price snapshot
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=/opt/Trip-Tracker
ExecStart=/usr/bin/docker compose exec -T ttapp trip-tracker gas-snapshot
```

Optional host timer:

```ini
# /etc/systemd/system/trip-tracker-gas-snapshot.timer
[Unit]
Description=Run Trip Tracker gas price snapshot every 24 hours

[Timer]
OnBootSec=15min
OnUnitActiveSec=24h
Persistent=true
Unit=trip-tracker-gas-snapshot.service

[Install]
WantedBy=timers.target
```

Use the actual repository path for `WorkingDirectory`, then enable the timer:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now trip-tracker-gas-snapshot.timer
```

You can view database-backed web-login audit records from the in-app `Diagnostics` page and use
Docker's log commands for application output.

## HTTPS

Do not expose real location data over plain HTTP on the internet.

Recommended options:

- Put this stack behind an existing reverse proxy that handles Let's Encrypt.
- Use Cloudflare Tunnel, Tailscale Funnel, Caddy, Traefik, or another TLS terminator.
- Extend `deploy/nginx` later to include certificates directly.

If TLS terminates outside this Compose stack, proxy traffic to this stack's `HTTP_PORT`.

## Maintenance

View logs:

```bash
docker compose logs -f ttapp
docker compose logs -f ttnginx
docker compose logs -f postgres  # only when COMPOSE_PROFILES=local-postgres
```

Restart:

```bash
docker compose restart
```

Stop:

```bash
docker compose down
```

`docker compose down` stops and removes containers but keeps named volumes. When
`COMPOSE_PROFILES=local-postgres`, that includes the named PostgreSQL volume. Do not run
`docker compose down -v` or Docker volume prune unless you have a verified full backup and intend
to delete local persisted data.

Update from GitHub:

```bash
git pull
docker compose up -d --build
```

With the default `local-postgres` profile, normal rebuilds keep database rows because PostgreSQL
stores data in the named Docker volume `postgres_data` mounted at `/var/lib/postgresql/data`. In
Portainer, keep the same stack name when redeploying; changing the Compose project or stack name
can make Docker create a different `postgres_data` volume and look like a fresh install. Remote
PostgreSQL deployments should back up and maintain the database on the central database server.

## Backups

Use **Download Full Backup** in Diagnostics before updates or database work. The `.json.gz`
includes app data, registered passkey records and an OwnTracks waypoint export. It excludes
browser sessions, WebAuthn challenges and login throttles. Store it privately and restore
only trusted files.

To restore an upload or retained backup, use a trusted session, enter the current web password
and type `RESTORE`. The app validates the backup and replaces app data in one transaction.
This invalidates previous browser sessions and challenges. Review the restored passkeys since
an older backup may include a key you removed later.

The app also creates one automatic startup full-data backup and then 6-hour full-data backups by
default. In Docker they are stored under `/data/backups`, backed by the dedicated
`HOST_BACKUP_DIR` on the host, unless `AUTOMATIC_BACKUP_DIR` is set to another private path.
Storage failures, including stale file handles, pause backup creation and retry every
`AUTOMATIC_BACKUP_RETRY_SECONDS` until a backup succeeds. Diagnostics labels startup
backups and lists retained files for download or restore. Retention keeps the newest four
automatic backups plus one daily backup for each of the prior two days.

Back up the bundled PostgreSQL container:

```bash
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > trip_tracker.sql
```

This command only applies when `COMPOSE_PROFILES=local-postgres`. For remote PostgreSQL,
run `pg_dump` or your preferred backup process on the central database server. The in-app backup is
the preferred quick recovery file for this application. `pg_dump` remains useful for low-level
PostgreSQL administration or migration outside the app.

Check the configured volume name before any bundled PostgreSQL migration:

```bash
docker volume ls
```

## Troubleshooting

Check container health:

```bash
docker compose ps
```

Check app startup and migration logs:

```bash
docker compose logs ttapp
```

Validate the Compose web service proxy. With trusted tunnel peers configured, a direct
loopback request to `/` should return `403`. Use the public HTTPS URL for browser sign-in.

```bash
curl -i "http://127.0.0.1:${HTTP_PORT:-80}/"
curl -i "http://127.0.0.1:${HTTP_PORT:-80}/api/health" # Expected public result: 404
```

If OwnTracks returns unauthorized, confirm `.env` values and restart:

```bash
grep OWNTRACKS .env
grep WEB_API_KEY .env
docker compose restart ttapp
```

If ports conflict, change `HTTP_PORT` in `.env`:

```env
HTTP_PORT=8080
```

Then restart:

```bash
docker compose up -d
```

If browser requests return `403 Forbidden`, check the public HTTPS origin and Host, the
[trusted connector and visitor lists](#trusted-tunnel-peers-and-visitor-filtering), and nginx
startup warnings. Recheck connector addresses after redeployment. If browser login is disabled,
check production credentials and the [signing key requirements](#browser-login-and-upgrade).
OwnTracks ingestion should remain reachable. Other public API routes are intentionally blocked.

If app logs show `Could not parse SQLAlchemy URL from given URL string`, the `DATABASE_URL` value
is malformed. Check that it uses the SQLAlchemy PostgreSQL form and that the password is
URL-encoded:

```env
DATABASE_URL=postgresql+psycopg://db_user:url_encoded_password@db-host:5432/database_name
```

You can encode a password without printing any other secrets:

```bash
python3 -c 'from urllib.parse import quote; import getpass; print(quote(getpass.getpass(), safe=""))'
```

## Automatic backup cleanup

Set `AUTOMATIC_BACKUP_RETENTION` in the stack environment or Compose .env.
Existing Portainer stacks must also pass the setting through to the app.
For example, merge this into the existing service while preserving its other settings.

```yaml
services:
  ttapp:
    environment:
      AUTOMATIC_BACKUP_RETENTION: "paused"
```

- `standard` (default) applies normal retention immediately after a successful backup.
- `paused` skips all automatic pruning, including startup and emergency backups.
  Use this during setup. Check available space regularly as files accumulate.
- `coordinated` requires a fresh idle signal under a shared lock. If approval fails,
  backup creation still succeeds. After release, the next successful backup recomputes
  the newest four and one daily for each of the previous two days before pruning.
  No independent cleanup timer runs. Check Diagnostics → Automatic Backups for
  expired files. Review those files and save any needed copies before resuming.

### Storage coordinator contract

The app is a consumer only. A compatible producer is required separately.
Mount a dedicated trusted directory read-only into each app task, for example
`/mnt/backup-coordination:/run/trip-tracker-retention:ro` under `ttapp.volumes`.
Keep it outside the backup tree. Do not expose host administration directories.
Use synchronized clocks and Linux storage with verified cross-host flock exclusion
and coherent reads. Avoid local-only locks or cached replicas.

The coordinator owns a stable regular file named `guard` (0644, one link).
It must never replace or unlink the file. Under an exclusive flock, write and
flush exactly `idle <10-digit Unix seconds>\n` with a final LF only when safe.
Refresh every minute. Before maintenance, stop idle updates, take the exclusive
lock, wait for readers to drain, write and persist a non-idle state and retain
exclusion through maintenance. On restart confirm the durable hold and worker
state before issuing idle again. If exclusion or invalidation fails, block
maintenance. Never simulate approval with an unconditional timer.

The app takes a nonblocking shared flock before reading and holds it through the
last deletion. Missing, malformed, future or at least 120-second-old signals
defer cleanup. Validate lock contention in both directions on every eligible
host with disposable data before activation. Verify backups accumulate during
a hold and expired files clear on the next approved backup. If the lock test
fails or storage can lose locks, use `paused`. Monitor space and investigate
the producer, mount and clock if the backlog persists.
