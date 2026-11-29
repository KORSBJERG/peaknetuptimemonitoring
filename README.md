# PeakNet

PeakNet is a self-hosted uptime dashboard for websites, APIs, and network devices. The server runs checks in the background and keeps monitor settings, results, and incidents in SQLite.

## Run with Docker Compose

```sh
PEAKNET_BUILD_REVISION=$(git rev-parse HEAD) docker compose up -d --build
```

Open `http://localhost:8000` and select **Add monitor**. Both HTTP(S) and ICMP Ping are enabled in the supplied Compose configuration. Docker stores your data in the `peaknet-data` volume. Use `docker compose logs -f peaknet` to view server logs and `docker compose down` to stop the application while keeping the data.

The dashboard header and `/healthz` report the short Git commit when the build revision is supplied. Otherwise they report a `build-` identifier calculated from the server code and dashboard assets. Set `PEAKNET_BUILD_REVISION` to the commit SHA when building from a source archive.

### Run inside Codex Cloud

```sh
PEAKNET_BUILD_REVISION=$(git rev-parse HEAD) PEAKNET_PORT=8090 docker compose -f compose.yaml -f compose.cloud.yaml up -d --build
```

This binds to port 8090 on the cloud machine's loopback interface and uses its trusted CA bundle for HTTPS checks. The cloud environment's network policy still determines which targets are reachable.

## Run directly on Linux

Use Python 3.12 or later. No third-party Python packages are needed.

```sh
PEAKNET_BUILD_REVISION=$(git rev-parse HEAD) python3 server.py
```

This listens on `127.0.0.1:8000` and creates `data/peaknet.sqlite`. Use `--port` or `--database` to change those defaults. For Ping, allow the service's group ID in Linux's `net.ipv4.ping_group_range` or make a working Linux `iputils` ping binary available to the service. A missing ICMP permission appears as **Check error** in the dashboard. Use Compose to grant ICMP echo access to the application's container group.

## Import monitors from CSV

Select **Import CSV** in the dashboard and choose a UTF-8, comma-separated file with these columns:

```csv
name,type,target,interval_seconds,paused
Customer portal,http,https://portal.example.com,60,false
Office router,ping,router.example.net,300,true
```

With the monitoring engine online, the import saves monitors in SQLite and skips matching names, types, and targets. On a static deployment, the imported list is saved in the current browser for viewing. Live checks require the engine. The CSV format imports monitor settings. Use the SQLite snapshot to carry over old incidents and latency history.

## Import from UptimeRobot

Use an account-wide read-only API key. The importer prompts for it without echoing it and sends it only to UptimeRobot over HTTPS.

```sh
docker compose exec peaknet python import_uptimerobot.py --database /data/peaknet.sqlite --dry-run
```

Remove `--dry-run` to write the import. In Codex Cloud, add `api.uptimerobot.com` to the environment's allowed hosts and apply the change to the chat. With a direct Python installation, use `python3 import_uptimerobot.py` and pass `--database` if the server uses a custom database.

You can also import a saved API export. Include all pages, along with any monitor logs and response times. To import from a file using Docker without copying the file into the container, run:

```sh
docker compose exec -T peaknet python import_uptimerobot.py --database /data/peaknet.sqlite --from-json /dev/stdin < export.json
```

The importer reads every monitor page and copies the name, target, interval and paused state for supported HTTP(S) and Ping monitors. It asks the API for up to 50 log events and 100 response-time samples per monitor, subject to the provider's plan and history limits. Incidents identify UptimeRobot as their source, and each monitor shows its ten most recent imported latency samples in its details. The live uptime calculation uses PeakNet's own checks. A rerun adds history without creating duplicate monitors or replacing local edits.

Other monitor types, custom HTTP settings, notification contacts, status pages and the provider's account configuration are outside this import. PeakNet uses its own HTTP and ICMP check behavior.

## Monitoring behavior

- **HTTP(S)** sends a GET and measures time to response headers. HTTP 200–399 counts as successful. Redirects are recorded as received. HTTPS certificate validation is enabled.
- **Ping** sends an ICMP echo request to an IPv4 address, IPv6 address, or hostname. The PeakNet host must have a route to the target, and the target must permit ICMP echo replies.
- Checks start automatically after you add a monitor. You can choose an interval from 15 seconds to 24 hours, pause the schedule, or select **Check now** in the monitor details.
- The dashboard reports 24-hour uptime as the percentage of successful checks with a definitive up/down result. The first failed check shows **Confirming failure**. Two consecutive failed checks open an incident, and the first successful check resolves it. A probe error interrupts confirmation and leaves an existing incident open. Check results are kept for 30 days.
- The dashboard shows labeled sample data in a new workspace. Sample monitors never send network traffic and disappear when you add a live monitor.

PeakNet runs from one monitoring location and records incidents in the dashboard. The local dashboard has no built-in login or outbound notifications. Keep it on loopback or put it behind an authenticated HTTPS reverse proxy for remote use. Use `--allowed-host dashboard.example.com` if the proxy preserves a custom dashboard hostname. Grant dashboard access only to operators who may probe targets reachable from the server.
