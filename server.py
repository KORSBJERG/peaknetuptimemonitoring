import argparse
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.errors import HeaderParseError
from email.headerregistry import Address
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
DAY = 86400
TIMEOUT = 5
WORKERS = 8
SESSION_COOKIE = "__Host-peaknet"
SESSION_AGE = 12 * 3600
EMAIL_SENDER = "monitor@peaknet.dk"
EMAIL_SEND_URL = "https://api.smtp2go.com/v3/email/send"
MONITOR_OPTIONS = {
    "group": "", "timeout": 5, "threshold": 2, "http_status": "200-399",
    "redirects": False, "keyword": "", "alert_mode": "default", "alert_email": "",
    "maintenance_start": 0, "maintenance_end": 0,
}
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/network-header.webp": ("network-header.webp", "image/webp"),
}


def deployed_version():
    for name in ("PEAKNET_BUILD_REVISION", "SOURCE_COMMIT"):
        revision = os.environ.get(name, "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{7,64}", revision):
            return revision[:12]

    digest = hashlib.sha256()
    for path in [Path(__file__), *(ROOT / "web" / name for name, _ in STATIC.values())]:
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return f"build-{digest.hexdigest()[:12]}"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class SafeRedirect(HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ("http", "https"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class EmailAlerts:
    def __init__(self, key, recipient):
        self.key = key
        self.recipient = recipient

    @classmethod
    def from_environment(cls):
        key = os.environ.get("SMTP2GO_API_KEY", "").strip()
        recipient = os.environ.get("PEAKNET_ALERT_EMAIL", "").strip()
        return cls(key, recipient if valid_email(recipient) else "") if key else None

    def send(self, subject, body, recipient):
        request = Request(EMAIL_SEND_URL, json.dumps({
            "sender": EMAIL_SENDER, "to": [recipient], "subject": subject, "text_body": body,
        }).encode(), {"Content-Type": "application/json", "X-Smtp2go-Api-Key": self.key})
        try:
            with build_opener(NoRedirect()).open(request, timeout=10) as response:
                result = json.loads(response.read(65536))
            return result["data"]["succeeded"] == 1
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            return False

    def deliver(self, store, stop):
        while not stop.is_set():
            try:
                with store.connect() as db:
                    recipient = alert_recipient(db, self.recipient)
                    now = int(time.time())
                    alert = db.execute("""
                        UPDATE email_outbox SET attempts = attempts + 1, next_attempt = ?
                        WHERE id = (SELECT id FROM email_outbox ORDER BY id LIMIT 1)
                          AND next_attempt <= ? RETURNING id, subject, body, attempts, recipient
                    """, (now + 60, now)).fetchone()
                if alert is not None:
                    target = alert["recipient"] if alert["recipient"] is not None else recipient
                    sent = not target or self.send(alert["subject"], alert["body"], target)
                    if sent or alert["attempts"] >= 5:
                        with store.connect() as db:
                            db.execute("DELETE FROM email_outbox WHERE id = ?", (alert["id"],))
                        if not sent:
                            print("SMTP2GO email alert failed after five attempts.", flush=True)
                    else:
                        print("SMTP2GO email alert failed; retry queued.", flush=True)
                    continue
            except sqlite3.Error:
                print("Could not process the email alert queue.", flush=True)
            stop.wait(2)


def valid_email(value):
    if not isinstance(value, str) or len(value) > 254 or not value.isascii():
        return False
    try:
        address = Address(addr_spec=value)
        return bool(address.domain) and address.addr_spec == value
    except (ValueError, HeaderParseError):
        return False


def alert_recipient(db, default):
    setting = db.execute("SELECT value FROM app_settings WHERE name = 'alert_email'").fetchone()
    return setting["value"] if setting is not None else default


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def validate_monitor(data):
    name, kind, target = (data.get(key) for key in ("name", "kind", "target"))
    interval = data.get("interval")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("Enter a name between 1 and 80 characters.")
    if type(interval) is not int or not 15 <= interval <= DAY:
        raise ValueError("Choose an interval between 15 seconds and 24 hours.")
    if not isinstance(target, str) or not target.strip() or len(target) > 2048:
        raise ValueError("Enter a valid target.")
    target = target.strip()
    if kind == "http":
        try:
            parts = urlsplit(target)
            if (
                parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.port == 0 or any(c.isspace() or ord(c) < 32 or c == "\\" for c in target)
            ):
                raise ValueError
            # urllib and http.client expect URLs with encoded non-ASCII characters.
            target.encode("ascii")
        except ValueError:
            raise ValueError("Enter a complete HTTP(S) URL without credentials.") from None
    elif kind == "ping":
        try:
            target = str(ipaddress.ip_address(target))
        except ValueError:
            hostname = target.rstrip(".")
            if len(hostname) > 253 or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in hostname.split(".")
            ):
                raise ValueError("Enter a hostname or IP address.") from None
    else:
        raise ValueError("Choose HTTP(S) or Ping.")
    return name.strip(), kind, target, interval


def status_ranges(value):
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError("Enter HTTP codes or ranges such as 200,204,300-399.")
    ranges = []
    for item in value.split(","):
        parts = re.fullmatch(r"([1-5][0-9]{2})(?:\s*-\s*([1-5][0-9]{2}))?", item.strip())
        if not parts or int(parts[1]) > int(parts[2] or parts[1]):
            raise ValueError("Enter HTTP codes or ranges such as 200,204,300-399.")
        ranges.append((int(parts[1]), int(parts[2] or parts[1])))
    return ranges


def validate_options(value, kind, previous=None):
    if not isinstance(value, dict):
        raise ValueError("Invalid monitor options.")
    options = dict(MONITOR_OPTIONS, **(previous or {}))
    options.update({key: value[key] for key in MONITOR_OPTIONS if key in value})
    for key, limit in (("group", 60), ("keyword", 200)):
        if not isinstance(options[key], str) or len(options[key]) > limit:
            raise ValueError(f"Enter a valid {key}.")
        if key == "group":
            options[key] = options[key].strip()
    for key, minimum, maximum in (("timeout", 1, 30), ("threshold", 1, 10)):
        if type(options[key]) is not int or not minimum <= options[key] <= maximum:
            raise ValueError(f"Set {key} between {minimum} and {maximum}.")
    if kind == "http":
        status_ranges(options["http_status"])
        if type(options["redirects"]) is not bool:
            raise ValueError("Invalid redirect setting.")
    else:
        options.update({key: MONITOR_OPTIONS[key] for key in ("http_status", "redirects", "keyword")})
    if options["alert_mode"] not in ("default", "custom", "off"):
        raise ValueError("Choose an email delivery option.")
    if options["alert_mode"] == "custom":
        if not valid_email(options["alert_email"]):
            raise ValueError("Enter a valid monitor alert email.")
    else:
        options["alert_email"] = ""
    start, end = options["maintenance_start"], options["maintenance_end"]
    if not all(type(item) is int and 0 <= item <= 253402300799 for item in (start, end)) or (
        (start or end) and not 0 < start < end
    ):
        raise ValueError("Set both maintenance dates and make the end later than the start.")
    return options


def in_maintenance(options, now):
    return options.get("maintenance_start", 0) <= now < options.get("maintenance_end", 0)


def monitor_report(db, monitor_id, start, end):
    params = {"id": monitor_id, "start": start, "end": end}
    return dict(db.execute("""
        SELECT COUNT(*) AS total, AVG(status = 'up') AS uptime,
               (SELECT COUNT(*) FROM incidents WHERE monitor_id = :id AND opened_at < :end
                AND (resolved_at IS NULL OR resolved_at > :start)) AS incident_count,
               (SELECT COALESCE(SUM(MAX(0, MIN(COALESCE(resolved_at, :end), :end) - MAX(opened_at, :start))), 0)
                FROM incidents WHERE monitor_id = :id AND opened_at < :end
                AND (resolved_at IS NULL OR resolved_at > :start)) AS downtime_seconds
        FROM checks WHERE monitor_id = :id AND checked_at >= :start AND checked_at < :end
        AND status IN ('up', 'down')
    """, params).fetchone())


def http_check(target, timeout=TIMEOUT, accepted="200-399", redirects=False, keyword=""):
    started = time.monotonic()
    try:
        try:
            response = build_opener(SafeRedirect() if redirects else NoRedirect()).open(
                Request(target, headers={"User-Agent": "PeakNet-Uptime/1.0"}), timeout=timeout
            )
        except HTTPError as error:
            response = error
        with response:
            code = response.code
            if not any(start <= code <= stop for start, stop in status_ranges(accepted)):
                return "down", round((time.monotonic() - started) * 1000), f"HTTP {code} (unexpected status)"
            if redirects and 300 <= code < 400 and response.headers.get("Location"):
                return "down", None, f"HTTP {code} (redirect did not complete)"
            if keyword:
                encoding = response.headers.get_content_charset() or "utf-8"
                body = response.read(256 * 1024)
                try:
                    text = body.decode(encoding, errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                if keyword not in text:
                    return "down", round((time.monotonic() - started) * 1000), f"HTTP {code} (required text missing)"
    except (OSError, HTTPException, ValueError) as error:
        return "down", None, str(error)[:200]
    elapsed = round((time.monotonic() - started) * 1000)
    return "up", elapsed, f"HTTP {code}"


def socket_ping(family, address, timeout=TIMEOUT):
    icmp_type, reply_type, protocol = (
        (8, 0, socket.IPPROTO_ICMP) if family == socket.AF_INET
        else (128, 129, socket.IPPROTO_ICMPV6)
    )
    with socket.socket(family, socket.SOCK_DGRAM, protocol) as probe:
        probe.connect(address)
        sequence = 1
        payload = os.urandom(16)
        packet = struct.pack("!BBHHH", icmp_type, 0, 0, 0, sequence) + payload
        started = time.monotonic()
        deadline = started + timeout
        probe.send(packet)
        while (remaining := deadline - time.monotonic()) > 0:
            probe.settimeout(remaining)
            reply = probe.recv(128)
            if len(reply) >= 8:
                kind, code, _, _, received_sequence = struct.unpack("!BBHHH", reply[:8])
                if (kind, code, received_sequence, reply[8:]) == (reply_type, 0, sequence, payload):
                    return "up", round((time.monotonic() - started) * 1000), "ICMP echo reply"
    return "down", None, "No ICMP echo reply"


def ping_check(target, timeout=TIMEOUT):
    if os.name == "nt":
        return windows_ping(target, timeout)
    try:
        family, _, _, _, address = socket.getaddrinfo(target, None, type=socket.SOCK_DGRAM)[0]
        return socket_ping(family, address, timeout)
    except PermissionError:
        command = shutil.which("ping")
        if not command:
            return "unknown", None, "ICMP unavailable. Enable Linux ping sockets or install iputils-ping."
        try:
            result = subprocess.run(
                [command, "-n", "-c", "1", "-W", str(timeout), "--", target],
                capture_output=True, text=True, timeout=timeout + 2,
                env=dict(os.environ, LC_ALL="C"),
            )
        except subprocess.TimeoutExpired:
            return "down", None, "No ICMP echo reply"
        except OSError as error:
            return "unknown", None, str(error)[:200]
        if result.returncode == 0:
            timing = re.search(r"time[=<]([\d.]+)\s*ms", result.stdout)
            return "up", round(float(timing[1])) if timing else None, "ICMP echo reply"
        if result.returncode == 1:
            return "down", None, "No ICMP echo reply"
        return "unknown", None, (result.stderr.strip() or "ICMP probe unavailable")[:200]
    except TimeoutError:
        return "down", None, "No ICMP echo reply"
    except OSError as error:
        return "down", None, str(error)[:200]


def windows_ping(target, timeout=TIMEOUT):
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$probe = New-Object System.Net.NetworkInformation.Ping; "
        f"try {{ $reply = $probe.Send($env:PEAKNET_PING_TARGET, {timeout * 1000}); "
        "Write-Output $reply.Status; Write-Output $reply.RoundtripTime } "
        "finally { $probe.Dispose() }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env=dict(os.environ, PEAKNET_PING_TARGET=target), capture_output=True, text=True,
            timeout=timeout + 5, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return "down", None, "No ICMP echo reply"
    except OSError:
        return "unknown", None, "Could not start the Windows ICMP check."
    lines = result.stdout.splitlines()
    if result.returncode or not lines:
        return "unknown", None, "Windows could not complete the ICMP check."
    if lines[0] == "Success" and len(lines) > 1 and lines[1].isdigit():
        return "up", int(lines[1]), "ICMP echo reply"
    return "down", None, lines[0][:200]


class MonitorStore:
    def __init__(self, path, alerts=None):
        self.path = path
        self.alerts = alerts
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS monitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    target TEXT NOT NULL,
                    interval INTEGER NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    checked_at INTEGER,
                    latency INTEGER,
                    message TEXT,
                    next_check_at INTEGER NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS checks (
                    id INTEGER PRIMARY KEY,
                    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
                    checked_at INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    latency INTEGER,
                    message TEXT
                );
                CREATE INDEX IF NOT EXISTS checks_monitor_time ON checks(monitor_id, checked_at);
                CREATE INDEX IF NOT EXISTS checks_time ON checks(checked_at);
                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY,
                    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
                    opened_at INTEGER NOT NULL,
                    resolved_at INTEGER,
                    reason TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_open_incident
                    ON incidents(monitor_id) WHERE resolved_at IS NULL;
                CREATE TABLE IF NOT EXISTS email_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    next_attempt INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS app_settings (
                    name TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS monitor_shares (
                    monitor_id INTEGER PRIMARY KEY REFERENCES monitors(id) ON DELETE CASCADE,
                    token TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS login_challenge (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    digest TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    requested_at INTEGER NOT NULL,
                    attempts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS login_sessions (
                    digest TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS uptimerobot_monitors (
                    source_id TEXT PRIMARY KEY,
                    monitor_id INTEGER NOT NULL UNIQUE REFERENCES monitors(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS uptimerobot_outages (
                    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
                    opened_at INTEGER NOT NULL,
                    resolved_at INTEGER,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (monitor_id, opened_at)
                );
                CREATE TABLE IF NOT EXISTS uptimerobot_latency (
                    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
                    checked_at INTEGER NOT NULL,
                    latency INTEGER NOT NULL,
                    PRIMARY KEY (monitor_id, checked_at)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            for table, columns in (("monitors", {
                "options": "TEXT NOT NULL DEFAULT '{}'",
                "failures": "INTEGER NOT NULL DEFAULT 0",
            }), ("email_outbox", {"recipient": "TEXT"})):
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                        if column == "failures":
                            db.execute("UPDATE monitors SET failures = 1 WHERE status = 'confirming'")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db

    def dashboard(self):
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN")
            monitors = []
            for row in db.execute("""
                SELECT id, name, kind, target, interval, paused, status, checked_at, latency, message, options
                FROM monitors ORDER BY id DESC
            """):
                monitor = dict(row)
                monitor["options"] = json.loads(monitor["options"])
                monitor["history"] = [
                    dict(check) for check in reversed(db.execute("""
                        SELECT checked_at, status, latency, message FROM checks
                        WHERE monitor_id = ? ORDER BY checked_at DESC, id DESC LIMIT 28
                    """, (row["id"],)).fetchall())
                ]
                monitor["imported_latency"] = [dict(sample) for sample in db.execute("""
                    SELECT checked_at, latency FROM uptimerobot_latency WHERE monitor_id = ?
                    ORDER BY checked_at DESC LIMIT 10
                """, (row["id"],))]
                monitors.append(monitor)
            hourly = [dict(row) for row in db.execute("""
                SELECT checked_at / 3600 * 3600 AS hour, COUNT(*) AS total,
                       SUM(status = 'up') AS up,
                       COUNT(CASE WHEN status = 'up' THEN latency END) AS latency_count,
                       AVG(CASE WHEN status = 'up' THEN latency END) AS latency
                FROM checks WHERE checked_at >= ? AND status IN ('up', 'down') GROUP BY hour
                ORDER BY hour
            """, (now - 7 * DAY,))]
            uptime = db.execute("""
                SELECT AVG(status = 'up') FROM checks
                WHERE checked_at >= ? AND status IN ('up', 'down')
            """, (now - DAY,)).fetchone()[0]
            open_incidents = db.execute("SELECT COUNT(*) FROM incidents WHERE resolved_at IS NULL").fetchone()[0]
            incidents = [dict(row) for row in db.execute("""
                SELECT history.*, monitors.name, monitors.kind FROM (
                    SELECT monitor_id, opened_at, resolved_at, reason, 'peaknet' AS source FROM incidents
                    UNION ALL
                    SELECT monitor_id, opened_at, resolved_at, reason, 'uptimerobot' FROM uptimerobot_outages
                ) AS history JOIN monitors ON monitors.id = history.monitor_id
                ORDER BY (source = 'peaknet' AND resolved_at IS NULL) DESC, opened_at DESC LIMIT 100
            """)]
        return {
            "monitors": monitors, "hourly": hourly, "uptime": uptime,
            "incidents": incidents, "open_incidents": open_incidents,
        }

    def monitor_details(self, monitor_id=None, public_token=None):
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN")
            if public_token is not None:
                shared = db.execute("SELECT monitor_id FROM monitor_shares WHERE token = ?", (public_token,)).fetchone()
                if shared is None:
                    return None
                monitor_id = shared["monitor_id"]
            monitor = db.execute("""
                SELECT id, name, kind, interval, paused, status, checked_at, options FROM monitors WHERE id = ?
            """, (monitor_id,)).fetchone()
            if monitor is None:
                return None
            windows = {
                hours: dict(db.execute("""
                    SELECT COUNT(*) AS total, AVG(status = 'up') AS uptime,
                           AVG(CASE WHEN status = 'up' THEN latency END) AS average,
                           MIN(CASE WHEN status = 'up' THEN latency END) AS minimum,
                           MAX(CASE WHEN status = 'up' THEN latency END) AS maximum
                    FROM checks
                    WHERE monitor_id = ? AND checked_at >= ? AND status IN ('up', 'down')
                """, (monitor_id, now - hours * 3600)).fetchone())
                for hours in (1, 24, 168, 720)
            }
            for hours in (24, 168, 720):
                start = now - hours * 3600
                outage = db.execute("""
                    SELECT COUNT(*) AS incident_count,
                           COALESCE(SUM(MAX(0, MIN(COALESCE(resolved_at, :now), :now) - MAX(opened_at, :start))), 0)
                               AS downtime_seconds
                    FROM incidents WHERE monitor_id = :id AND opened_at <= :now
                    AND (resolved_at IS NULL OR resolved_at > :start)
                """, {"now": now, "start": start, "id": monitor_id}).fetchone()
                windows[hours].update(dict(outage))
            mtbf = db.execute("""
                SELECT AVG(opened_at - previous) FROM (
                    SELECT opened_at, LAG(opened_at) OVER (ORDER BY opened_at, id) AS previous
                    FROM incidents WHERE monitor_id = ? AND opened_at >= ?
                )
            """, (monitor_id, now - 30 * DAY)).fetchone()[0]
            status_since = None
            if not monitor["paused"] and monitor["status"] == "down":
                status_since = db.execute("""
                    SELECT opened_at FROM incidents WHERE monitor_id = ? AND resolved_at IS NULL
                """, (monitor_id,)).fetchone()
            elif not monitor["paused"] and monitor["status"] == "up":
                status_since = db.execute("""
                    SELECT MIN(checked_at) FROM checks WHERE monitor_id = ? AND status = 'up'
                    AND id > COALESCE((SELECT MAX(id) FROM checks WHERE monitor_id = ? AND status <> 'up'), 0)
                """, (monitor_id, monitor_id)).fetchone()
            hourly = [dict(row) for row in db.execute("""
                SELECT checked_at / 3600 * 3600 AS hour, COUNT(*) AS total,
                       SUM(status = 'up') AS up, COUNT(CASE WHEN status = 'up' THEN latency END) AS latency_count,
                       AVG(CASE WHEN status = 'up' THEN latency END) AS latency
                FROM checks WHERE monitor_id = ? AND checked_at >= ? AND status IN ('up', 'down')
                GROUP BY hour ORDER BY hour
            """, (monitor_id, now - 30 * DAY))]
            minute = [dict(row) for row in db.execute("""
                SELECT checked_at / 60 * 60 AS hour, COUNT(*) AS latency_count, AVG(latency) AS latency
                FROM checks WHERE monitor_id = ? AND checked_at >= ? AND status = 'up' AND latency IS NOT NULL
                GROUP BY 1 ORDER BY 1
            """, (monitor_id, now - 3600))]
            incidents = [dict(row) for row in db.execute("""
                SELECT opened_at, resolved_at, reason, 'peaknet' AS source FROM incidents WHERE monitor_id = ?
                UNION ALL
                SELECT opened_at, resolved_at, reason, 'uptimerobot' FROM uptimerobot_outages WHERE monitor_id = ?
                ORDER BY opened_at DESC LIMIT 50
            """, (monitor_id, monitor_id))]
        payload = {
            "windows": windows, "hourly": hourly, "minute": minute, "incidents": incidents,
            "mtbf_seconds": mtbf, "status_since": status_since[0] if status_since else None,
        }
        if public_token is not None:
            payload["monitor"] = dict(monitor)
            del payload["monitor"]["id"]
            payload["monitor"]["maintenance"] = in_maintenance(json.loads(payload["monitor"].pop("options")), now)
            for incident in payload["incidents"]:
                incident["reason"] = "Service outage"
        return payload

    def record(self, monitor, status, latency, message):
        now = int(time.time())
        options = json.loads(monitor.get("options", "{}") if isinstance(monitor, dict) else monitor["options"])
        with self.connect() as db:
            updated = db.execute("""
                UPDATE monitors SET status = CASE
                    WHEN :result = 'down' AND status <> 'down' AND
                        CASE WHEN checked_at < :maintenance_start AND :now >= :maintenance_start
                             THEN 1 ELSE failures + 1 END < :threshold
                        THEN 'confirming'
                    WHEN :result = 'unknown' AND status = 'down' THEN 'down'
                    ELSE :result END,
                    failures = CASE
                        WHEN :result <> 'down' THEN 0
                        WHEN checked_at < :maintenance_start AND :now >= :maintenance_start THEN 1
                        ELSE MIN(failures + 1, 10) END,
                    latency = :latency, message = :message, checked_at = :now,
                    next_check_at = :next
                WHERE id = :id AND revision = :revision AND paused = 0
                  AND NOT (COALESCE(json_extract(options, '$.maintenance_start'), 0) <= :now
                           AND COALESCE(json_extract(options, '$.maintenance_end'), 0) > :now)
                RETURNING status
            """, {
                "result": status, "latency": latency, "message": message, "now": now,
                "next": now + monitor["interval"], "id": monitor["id"], "revision": monitor["revision"],
                "threshold": options.get("threshold", 2),
                "maintenance_start": options.get("maintenance_start", 0),
            }).fetchone()
            if updated is None:
                return
            db.execute("""
                INSERT INTO checks(monitor_id, checked_at, status, latency, message) VALUES (?, ?, ?, ?, ?)
            """, (monitor["id"], now, status, latency, message))
            changed = None
            if status == "down" and updated["status"] == "down":
                changed = db.execute("""
                    INSERT OR IGNORE INTO incidents(monitor_id, opened_at, reason) VALUES (?, ?, ?)
                """, (monitor["id"], now, message))
            elif status == "up":
                changed = db.execute("""
                    UPDATE incidents SET resolved_at = ? WHERE monitor_id = ? AND resolved_at IS NULL
                """, (now, monitor["id"]))
            if self.alerts and changed is not None and changed.rowcount:
                mode = options.get("alert_mode", "default")
                recipient = options["alert_email"] if mode == "custom" else None
                if mode == "off" or not (recipient or alert_recipient(db, self.alerts.recipient)):
                    return
                name = db.execute("SELECT name FROM monitors WHERE id = ?", (monitor["id"],)).fetchone()["name"]
                state = "DOWN" if status == "down" else "RECOVERED"
                subject = f"PeakNet {state}: {' '.join(name.split())}"
                body = f"{name} is {state.lower()}.\nLatest check: {message}\n"
                db.execute("INSERT INTO email_outbox(subject, body, recipient) VALUES (?, ?, ?)", (subject, body, recipient))


class Scheduler:
    def __init__(self, store):
        self.store = store
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="monitor-scheduler")

    def run(self):
        active = {}
        next_cleanup = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            while not self.stop.is_set():
                for key, future in list(active.items()):
                    if future.done():
                        try:
                            future.result()
                        except Exception as error:
                            print(f"Could not save check for monitor {key}: {error}", flush=True)
                        del active[key]
                now = int(time.time())
                try:
                    with self.store.connect() as db:
                        if now >= next_cleanup:
                            db.execute("DELETE FROM checks WHERE checked_at < ?", (now - 30 * DAY,))
                            next_cleanup = now + 3600
                        due = db.execute("""
                            SELECT * FROM monitors WHERE paused = 0 AND next_check_at <= :now
                            AND NOT (COALESCE(json_extract(options, '$.maintenance_start'), 0) <= :now
                                     AND COALESCE(json_extract(options, '$.maintenance_end'), 0) > :now)
                            ORDER BY next_check_at
                        """, {"now": now}).fetchall()
                    for monitor in due:
                        if len(active) >= WORKERS:
                            break
                        if monitor["id"] not in active:
                            active[monitor["id"]] = pool.submit(self.check, monitor)
                except sqlite3.Error as error:
                    print(f"Could not schedule monitors: {error}", flush=True)
                self.stop.wait(1)

    def check(self, monitor):
        options = dict(MONITOR_OPTIONS, **json.loads(monitor["options"]))
        try:
            if monitor["kind"] == "http":
                result = http_check(monitor["target"], options["timeout"], options["http_status"],
                                    options["redirects"], options["keyword"])
            else:
                result = ping_check(monitor["target"], options["timeout"])
        except Exception as error:
            result = "unknown", None, f"Check error: {error}"[:200]
        self.store.record(monitor, *result)


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if re.match(r"^/(?:api/)?s/", self.path):
            self.log_message("%s shared monitor %s %s", self.command, code, size)
        else:
            super().log_request(code, size)

    def host_allowed(self):
        try:
            parsed = urlsplit("//" + self.headers.get("Host", ""))
            allowed = (
                parsed.hostname in self.server.allowed_hosts and parsed.username is None
                and not (parsed.path or parsed.query or parsed.fragment)
            )
        except ValueError:
            allowed = False
        if not allowed:
            self.send_json(400, {"error": "Unrecognized request host."})
        return allowed

    def send_content(self, status, content, body, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data, cookie=None):
        self.send_content(status, "application/json", json.dumps(data).encode(), cookie)

    def session_token(self):
        try:
            value = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            return None
        return value.value if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value.value) else None

    def signed_in(self):
        token = self.session_token()
        if not token or not self.server.login_email:
            return False
        with self.server.store.connect() as db:
            return db.execute("""
                SELECT 1 FROM login_sessions WHERE digest = ? AND email = ? AND expires_at > ?
            """, (token_digest(token), self.server.login_email, int(time.time()))).fetchone() is not None

    def login_digest(self, code):
        return hmac.new(self.server.alerts.key.encode(),
                        f"peaknet-login:{self.server.login_email}:{code}".encode(), hashlib.sha256).hexdigest()

    def auth_action(self, path):
        if not self.server.login_email:
            self.send_json(403, {"error": "Passwordless login is disabled."})
            return
        if path == "/api/auth/logout":
            token = self.session_token()
            if token:
                with self.server.store.connect() as db:
                    db.execute("DELETE FROM login_sessions WHERE digest = ?", (token_digest(token),))
            self.send_json(200, {"ok": True}, f"{SESSION_COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0")
            return
        if not self.server.alerts or not valid_email(self.server.login_email):
            self.send_json(503, {"error": "Sign-in email is unavailable. Check the server configuration."})
            return
        now = int(time.time())
        if path == "/api/auth/request":
            supplied = self.body().get("email")
            accepted = False
            if valid_email(supplied) and supplied.lower() == self.server.login_email.lower():
                code = f"{secrets.randbelow(100_000_000):08d}"
                with self.server.store.connect() as db:
                    accepted = db.execute("""
                        INSERT INTO login_challenge VALUES (1, ?, ?, ?, 0)
                        ON CONFLICT(id) DO UPDATE SET digest = excluded.digest, expires_at = excluded.expires_at,
                            requested_at = excluded.requested_at, attempts = 0
                        WHERE login_challenge.requested_at <= ?
                    """, (self.login_digest(code), now + 600, now, now - 60)).rowcount > 0
                if accepted and not self.server.alerts.send(
                    "Your PeakNet sign-in code",
                    f"Your PeakNet sign-in code is {code}. It expires in 10 minutes.",
                    self.server.login_email,
                ):
                    print("SMTP2GO could not send a PeakNet sign-in code.", flush=True)
            self.send_json(200, {"ok": True})
            return
        code = self.body().get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{8}", code):
            raise ValueError("Enter the eight-digit code.")
        token = None
        with self.server.store.connect() as db:
            challenge = db.execute("""
                UPDATE login_challenge SET attempts = attempts + 1 WHERE id = 1 AND expires_at > ? AND attempts < 5
                RETURNING digest
            """, (now,)).fetchone()
            if challenge and hmac.compare_digest(challenge["digest"], self.login_digest(code)):
                token = secrets.token_urlsafe(32)
                db.execute("DELETE FROM login_challenge")
                db.execute("DELETE FROM login_sessions WHERE expires_at <= ?", (now,))
                db.execute("INSERT INTO login_sessions VALUES (?, ?, ?)",
                           (token_digest(token), self.server.login_email, now + SESSION_AGE))
        if token is None:
            self.send_json(401, {"error": "Invalid or expired code. Request a new code if needed."})
        else:
            self.send_json(200, {"ok": True}, f"{SESSION_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={SESSION_AGE}")

    def do_GET(self):
        if not self.host_allowed():
            return
        url = urlsplit(self.path)
        path = url.path
        share = re.fullmatch(r"/(api/)?s/([A-Za-z0-9_-]{32})", path)
        if share:
            if not share[1]:
                self.send_content(200, STATIC["/"][1], (ROOT / "web" / "index.html").read_bytes())
                return
            try:
                details = self.server.store.monitor_details(public_token=share[2])
                if details is None:
                    self.send_json(404, {"error": "This status link is unavailable."})
                else:
                    self.send_json(200, details)
            except sqlite3.Error:
                self.send_json(503, {"error": "Could not load the status page."})
            return
        if path == "/healthz":
            self.send_json(200, {"ok": True, "version": self.server.version})
            return
        if path == "/api/auth":
            self.send_json(200, {"required": bool(self.server.login_email), "signed_in": self.signed_in()})
            return
        if path.startswith("/api/") and self.server.login_email and not self.signed_in():
            self.send_json(401, {"error": "Sign in to PeakNet first."})
            return
        share_settings = re.fullmatch(r"/api/monitors/(\d{1,18})/share", path)
        if share_settings:
            if not self.signed_in():
                self.send_json(403, {"error": "Sign in to manage status links."})
                return
            with self.server.store.connect() as db:
                row = db.execute("SELECT token FROM monitor_shares WHERE monitor_id = ?", (int(share_settings[1]),)).fetchone()
            self.send_json(200, {"path": f"/s/{row['token']}" if row else None})
            return
        if path == "/api/settings/email":
            if not self.signed_in():
                self.send_json(403, {"error": "Enable passwordless login to edit email settings."})
                return
            with self.server.store.connect() as db:
                default = self.server.alerts.recipient if self.server.alerts else ""
                self.send_json(200, {"recipient": alert_recipient(db, default), "configured": self.server.alerts is not None})
            return
        if path == "/api/admin/status":
            if not self.signed_in():
                self.send_json(403, {"error": "Sign in to use administration tools."})
                return
            with self.server.store.connect() as db:
                counters = dict(db.execute("""
                    SELECT (SELECT COUNT(*) FROM monitors) AS monitors,
                           (SELECT COUNT(*) FROM monitors WHERE paused = 0) AS active,
                           (SELECT MAX(checked_at) FROM checks) AS last_check,
                           (SELECT COUNT(*) FROM incidents WHERE resolved_at IS NULL) AS incidents,
                           (SELECT COUNT(*) FROM email_outbox) AS queued_emails
                """).fetchone())
                counters["email_enabled"] = bool(self.server.alerts and alert_recipient(db, self.server.alerts.recipient))
            self.send_json(200, counters)
            return
        monitor_match = re.fullmatch(r"/api/monitors/(\d{1,18})/details", path)
        report_match = re.fullmatch(r"/api/monitors/(\d{1,18})/report", path)
        if path == "/api/dashboard":
            try:
                dashboard = self.server.store.dashboard()
                dashboard["signed_in"] = bool(self.server.login_email)
                dashboard["version"] = self.server.version
                self.send_json(200, dashboard)
            except sqlite3.Error:
                self.send_json(503, {"error": "Monitoring storage is unavailable."})
        elif report_match:
            try:
                params = parse_qs(url.query, max_num_fields=2)
                start, end = int(params["start"][0]), int(params["end"][0])
                now = int(time.time())
                if not now - 31 * DAY <= start < end or start > now or end > now + DAY:
                    raise ValueError
            except (KeyError, ValueError):
                self.send_json(400, {"error": "Choose dates within the retained 30-day period."})
                return
            with self.server.store.connect() as db:
                monitor_id = int(report_match[1])
                if not db.execute("SELECT 1 FROM monitors WHERE id = ?", (monitor_id,)).fetchone():
                    self.send_json(404, {"error": "Monitor not found."})
                else:
                    self.send_json(200, monitor_report(db, monitor_id, max(start, now - 30 * DAY), min(end, now + 1)))
        elif monitor_match:
            try:
                details = self.server.store.monitor_details(int(monitor_match[1]))
                if details is None:
                    self.send_json(404, {"error": "Monitor not found."})
                else:
                    if self.server.alerts and self.signed_in():
                        with self.server.store.connect() as db:
                            details["notification_email"] = alert_recipient(db, self.server.alerts.recipient)
                    self.send_json(200, details)
            except sqlite3.Error:
                self.send_json(503, {"error": "Monitoring storage is unavailable."})
        elif path in STATIC:
            file, content = STATIC[path]
            self.send_content(200, content, (ROOT / "web" / file).read_bytes())
        else:
            self.send_json(404, {"error": "Page not found."})

    def body(self, max_bytes=8192):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Send a JSON request.")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= max_bytes:
            raise ValueError("Invalid request size.")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("Send a JSON object.")
        return data

    def mutate(self):
        if not self.host_allowed():
            return
        origin = self.headers.get("Origin")
        try:
            cross_origin = origin and urlsplit(origin).netloc != self.headers.get("Host")
        except ValueError:
            cross_origin = True
        if self.headers.get("Sec-Fetch-Site") == "cross-site" or cross_origin:
            self.send_json(403, {"error": "Request origin is not allowed."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Send a JSON request."})
            return
        path = urlsplit(self.path).path
        if self.command == "POST" and path in ("/api/auth/request", "/api/auth/verify", "/api/auth/logout"):
            try:
                self.auth_action(path)
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
            except sqlite3.Error:
                self.send_json(503, {"error": "Sign-in storage is unavailable."})
            return
        authenticated = self.signed_in() if self.server.login_email else False
        if self.server.login_email and not authenticated:
            self.send_json(401, {"error": "Sign in to PeakNet first."})
            return
        match = re.fullmatch(r"/api/monitors/(\d{1,18})(/check)?", path)
        share_settings = re.fullmatch(r"/api/monitors/(\d{1,18})/share", path)
        now = int(time.time())
        try:
            with self.server.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if share_settings and self.command in ("POST", "DELETE"):
                    if not authenticated:
                        self.send_json(403, {"error": "Sign in to manage status links."})
                        return
                    key = int(share_settings[1])
                    if not db.execute("SELECT 1 FROM monitors WHERE id = ?", (key,)).fetchone():
                        outcome = 404, {"error": "Monitor not found."}
                    elif self.command == "DELETE":
                        db.execute("DELETE FROM monitor_shares WHERE monitor_id = ?", (key,))
                        outcome = 200, {"path": None}
                    else:
                        db.execute("INSERT OR IGNORE INTO monitor_shares VALUES (?, ?)", (key, secrets.token_urlsafe(24)))
                        token = db.execute("SELECT token FROM monitor_shares WHERE monitor_id = ?", (key,)).fetchone()[0]
                        outcome = 200, {"path": f"/s/{token}"}
                elif self.command == "POST" and path == "/api/admin/check-all":
                    if not authenticated:
                        self.send_json(403, {"error": "Sign in to use administration tools."})
                        return
                    queued = db.execute("""
                        UPDATE monitors SET next_check_at = :now WHERE paused = 0
                        AND NOT (COALESCE(json_extract(options, '$.maintenance_start'), 0) <= :now
                                 AND COALESCE(json_extract(options, '$.maintenance_end'), 0) > :now)
                    """, {"now": now}).rowcount
                    outcome = 202, {"queued": queued}
                elif self.command == "POST" and path == "/api/settings/email":
                    if not authenticated:
                        self.send_json(403, {"error": "Enable passwordless login to edit email settings."})
                        return
                    recipient = self.body().get("recipient")
                    if recipient != "" and not valid_email(recipient):
                        raise ValueError("Enter one valid recipient email address.")
                    db.execute("""
                        INSERT INTO app_settings VALUES ('alert_email', ?)
                        ON CONFLICT(name) DO UPDATE SET value = excluded.value
                    """, (recipient,))
                    outcome = 200, {"ok": True}
                elif self.command == "POST" and path == "/api/monitors":
                    data = self.body()
                    values = validate_monitor(data)
                    options = validate_options(data.get("options", {}), values[1])
                    if db.execute("SELECT COUNT(*) FROM monitors").fetchone()[0] >= 250:
                        raise ValueError("This instance supports up to 250 monitors.")
                    result = db.execute("""
                        INSERT INTO monitors(name, kind, target, interval, next_check_at, options) VALUES (?, ?, ?, ?, ?, ?)
                    """, (*values, now, json.dumps(options)))
                    outcome = 201, {"id": result.lastrowid}
                elif self.command == "POST" and path == "/api/monitors/import":
                    rows = self.body(1024 * 1024).get("monitors")
                    if not isinstance(rows, list) or not 1 <= len(rows) <= 250:
                        raise ValueError("Import between 1 and 250 monitors at a time.")
                    existing = {
                        tuple(row) for row in db.execute("SELECT name, kind, target FROM monitors")
                    }
                    total = db.execute("SELECT COUNT(*) FROM monitors").fetchone()[0]
                    created = 0
                    for index, row in enumerate(rows, 2):
                        try:
                            if not isinstance(row, dict) or type(row.get("paused")) is not bool:
                                raise ValueError("Invalid monitor or pause state.")
                            values = validate_monitor(row)
                        except ValueError as error:
                            raise ValueError(f"CSV record {index}: {error}") from None
                        if values[:3] in existing:
                            continue
                        if total + created >= 250:
                            raise ValueError("This instance supports up to 250 monitors.")
                        db.execute("""
                            INSERT INTO monitors(name, kind, target, interval, paused, next_check_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                        """, (*values, row["paused"], now))
                        existing.add(values[:3])
                        created += 1
                    outcome = 201, {"created": created, "skipped": len(rows) - created}
                elif match:
                    key = int(match[1])
                    monitor = db.execute("SELECT * FROM monitors WHERE id = ?", (key,)).fetchone()
                    if not monitor:
                        outcome = 404, {"error": "Monitor not found."}
                    elif self.command == "POST" and match[2]:
                        if monitor["paused"]:
                            raise ValueError("Resume this monitor before running a check.")
                        if in_maintenance(json.loads(monitor["options"]), now):
                            raise ValueError("This monitor is in scheduled maintenance.")
                        db.execute("UPDATE monitors SET next_check_at = ? WHERE id = ?", (now, key))
                        outcome = 202, {"ok": True}
                    elif not match[2] and self.command == "DELETE":
                        db.execute("DELETE FROM monitors WHERE id = ?", (key,))
                        outcome = 200, {"ok": True}
                    elif not match[2] and self.command == "PATCH":
                        data = self.body()
                        _, _, _, interval = values = validate_monitor({
                            **dict(monitor), **{k: v for k, v in data.items() if k in ("name", "interval")},
                        })
                        paused = data.get("paused", bool(monitor["paused"]))
                        if type(paused) is not bool:
                            raise ValueError("Invalid pause state.")
                        previous = dict(MONITOR_OPTIONS, **json.loads(monitor["options"]))
                        options = validate_options(data.get("options", {}), monitor["kind"], previous)
                        scheduling_options = ("timeout", "threshold", "http_status", "redirects", "keyword",
                                              "maintenance_start", "maintenance_end")
                        reschedule = (paused != bool(monitor["paused"]) or interval != monitor["interval"] or
                                      any(previous[key] != options[key] for key in scheduling_options))
                        db.execute("""
                            UPDATE monitors SET name = ?, interval = ?, paused = ?, next_check_at = ?,
                                status = CASE WHEN ? AND status = 'confirming' THEN 'pending' ELSE status END,
                                failures = CASE WHEN ? THEN 0 ELSE failures END, options = ?,
                                revision = revision + ? WHERE id = ?
                        """, (values[0], interval, paused, now if reschedule else monitor["next_check_at"],
                              reschedule, reschedule, json.dumps(options), reschedule or options != previous, key))
                        outcome = 200, {"ok": True}
                    else:
                        outcome = 405, {"error": "Method not supported."}
                else:
                    outcome = 404, {"error": "Endpoint not found."}
            self.send_json(*outcome)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except sqlite3.Error:
            self.send_json(503, {"error": "Monitoring storage is unavailable."})

    do_POST = do_PATCH = do_DELETE = mutate


def main():
    parser = argparse.ArgumentParser(description="PeakNet uptime monitor")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8000, type=int)
    parser.add_argument("--database", default=ROOT / "data" / "peaknet.sqlite", type=Path)
    parser.add_argument("--allowed-host", action="append", default=[], help="Additional dashboard hostname")
    args = parser.parse_args()
    alerts = EmailAlerts.from_environment()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.allowed_hosts = {"localhost", "127.0.0.1", *map(str.lower, args.allowed_host)}
        server.login_email = os.environ.get("PEAKNET_LOGIN_EMAIL", "").strip()
        server.version = deployed_version()
        server.alerts = alerts
        server.store = MonitorStore(args.database, alerts=alerts)
        scheduler = Scheduler(server.store)
        scheduler.thread.start()
        delivery = None
        if alerts:
            delivery = threading.Thread(target=alerts.deliver, args=(server.store, scheduler.stop), name="email-alerts")
            delivery.start()
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        print(f"PeakNet listening at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            scheduler.stop.set()
            scheduler.thread.join()
            if delivery:
                delivery.join()


if __name__ == "__main__":
    main()
