import argparse
import contextlib
import ipaddress
import json
import os
import re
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
DAY = 86400
TIMEOUT = 5
WORKERS = 8
EMAIL_SENDER = "monitor@peaknet.dk"
EMAIL_SEND_URL = "https://api.smtp2go.com/v3/email/send"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class EmailAlerts:
    def __init__(self, key, recipient):
        self.key = key
        self.recipient = recipient

    @classmethod
    def from_environment(cls):
        key = os.environ.get("SMTP2GO_API_KEY", "").strip()
        recipient = os.environ.get("PEAKNET_ALERT_EMAIL", "").strip()
        if not key and not recipient:
            return None
        try:
            address = Address(addr_spec=recipient)
            if not key or not address.domain or address.addr_spec != recipient:
                raise ValueError
        except (ValueError, HeaderParseError):
            print("Email alerts disabled: set SMTP2GO_API_KEY and one valid PEAKNET_ALERT_EMAIL.", flush=True)
            return None
        return cls(key, recipient)

    def send(self, subject, body):
        request = Request(EMAIL_SEND_URL, json.dumps({
            "sender": EMAIL_SENDER, "to": [self.recipient], "subject": subject, "text_body": body,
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
                    now = int(time.time())
                    alert = db.execute("""
                        UPDATE email_outbox SET attempts = attempts + 1, next_attempt = ?
                        WHERE id = (SELECT id FROM email_outbox ORDER BY id LIMIT 1)
                          AND next_attempt <= ? RETURNING id, subject, body, attempts
                    """, (now + 60, now)).fetchone()
                if alert is not None:
                    sent = self.send(alert["subject"], alert["body"])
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


def http_check(target):
    started = time.monotonic()
    try:
        with build_opener(NoRedirect()).open(
            Request(target, headers={"User-Agent": "PeakNet-Uptime/1.0"}), timeout=TIMEOUT
        ) as response:
            code = response.status
    except HTTPError as error:
        code = error.code
        error.close()
    except (OSError, HTTPException, ValueError) as error:
        return "down", None, str(error)[:200]
    elapsed = round((time.monotonic() - started) * 1000)
    return ("up" if 200 <= code < 400 else "down"), elapsed, f"HTTP {code}"


def socket_ping(family, address):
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
        deadline = started + TIMEOUT
        probe.send(packet)
        while (remaining := deadline - time.monotonic()) > 0:
            probe.settimeout(remaining)
            reply = probe.recv(128)
            if len(reply) >= 8:
                kind, code, _, _, received_sequence = struct.unpack("!BBHHH", reply[:8])
                if (kind, code, received_sequence, reply[8:]) == (reply_type, 0, sequence, payload):
                    return "up", round((time.monotonic() - started) * 1000), "ICMP echo reply"
    return "down", None, "No ICMP echo reply"


def ping_check(target):
    if os.name == "nt":
        return windows_ping(target)
    try:
        family, _, _, _, address = socket.getaddrinfo(target, None, type=socket.SOCK_DGRAM)[0]
        return socket_ping(family, address)
    except PermissionError:
        command = shutil.which("ping")
        if not command:
            return "unknown", None, "ICMP unavailable. Enable Linux ping sockets or install iputils-ping."
        try:
            result = subprocess.run(
                [command, "-n", "-c", "1", "-W", str(TIMEOUT), "--", target],
                capture_output=True, text=True, timeout=TIMEOUT + 2,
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


def windows_ping(target):
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$probe = New-Object System.Net.NetworkInformation.Ping; "
        "try { $reply = $probe.Send($env:PEAKNET_PING_TARGET, 5000); "
        "Write-Output $reply.Status; Write-Output $reply.RoundtripTime } "
        "finally { $probe.Dispose() }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env=dict(os.environ, PEAKNET_PING_TARGET=target), capture_output=True, text=True,
            timeout=TIMEOUT + 5, creationflags=subprocess.CREATE_NO_WINDOW,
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
    def __init__(self, path, email_enabled=False):
        self.path = path
        self.email_enabled = email_enabled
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
                SELECT id, name, kind, target, interval, paused, status, checked_at, latency, message
                FROM monitors ORDER BY id DESC
            """):
                monitor = dict(row)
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

    def monitor_details(self, monitor_id):
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM monitors WHERE id = ?", (monitor_id,)).fetchone():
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
                for hours in (24, 168, 720)
            }
            hourly = [dict(row) for row in db.execute("""
                SELECT checked_at / 3600 * 3600 AS hour, COUNT(*) AS total,
                       SUM(status = 'up') AS up, COUNT(CASE WHEN status = 'up' THEN latency END) AS latency_count,
                       AVG(CASE WHEN status = 'up' THEN latency END) AS latency
                FROM checks WHERE monitor_id = ? AND checked_at >= ? AND status IN ('up', 'down')
                GROUP BY hour ORDER BY hour
            """, (monitor_id, now - 30 * DAY))]
            incidents = [dict(row) for row in db.execute("""
                SELECT opened_at, resolved_at, reason, 'peaknet' AS source FROM incidents WHERE monitor_id = ?
                UNION ALL
                SELECT opened_at, resolved_at, reason, 'uptimerobot' FROM uptimerobot_outages WHERE monitor_id = ?
                ORDER BY opened_at DESC LIMIT 50
            """, (monitor_id, monitor_id))]
        return {"windows": windows, "hourly": hourly, "incidents": incidents}

    def record(self, monitor, status, latency, message):
        now = int(time.time())
        with self.connect() as db:
            updated = db.execute("""
                UPDATE monitors SET status = CASE
                    WHEN :result = 'down' AND status NOT IN ('confirming', 'down') THEN 'confirming'
                    WHEN :result = 'unknown' AND status = 'down' THEN 'down'
                    ELSE :result END,
                    latency = :latency, message = :message, checked_at = :now,
                    next_check_at = :next
                WHERE id = :id AND revision = :revision AND paused = 0
                RETURNING status
            """, {
                "result": status, "latency": latency, "message": message, "now": now,
                "next": now + monitor["interval"], "id": monitor["id"], "revision": monitor["revision"],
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
            if self.email_enabled and changed is not None and changed.rowcount:
                name = db.execute("SELECT name FROM monitors WHERE id = ?", (monitor["id"],)).fetchone()["name"]
                state = "DOWN" if status == "down" else "RECOVERED"
                subject = f"PeakNet {state}: {' '.join(name.split())}"
                body = f"{name} is {state.lower()}.\nLatest check: {message}\n"
                db.execute("INSERT INTO email_outbox(subject, body) VALUES (?, ?)", (subject, body))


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
                            SELECT * FROM monitors WHERE paused = 0 AND next_check_at <= ? ORDER BY next_check_at
                        """, (now,)).fetchall()
                    for monitor in due:
                        if len(active) >= WORKERS:
                            break
                        if monitor["id"] not in active:
                            active[monitor["id"]] = pool.submit(self.check, monitor)
                except sqlite3.Error as error:
                    print(f"Could not schedule monitors: {error}", flush=True)
                self.stop.wait(1)

    def check(self, monitor):
        probe = http_check if monitor["kind"] == "http" else ping_check
        try:
            result = probe(monitor["target"])
        except Exception as error:
            result = "unknown", None, f"Check error: {error}"[:200]
        self.store.record(monitor, *result)


class Handler(BaseHTTPRequestHandler):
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

    def send_content(self, status, content, body):
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data):
        self.send_content(status, "application/json", json.dumps(data).encode())

    def do_GET(self):
        if not self.host_allowed():
            return
        path = urlsplit(self.path).path
        monitor_match = re.fullmatch(r"/api/monitors/(\d{1,18})/details", path)
        if path == "/api/dashboard":
            try:
                self.send_json(200, self.server.store.dashboard())
            except sqlite3.Error:
                self.send_json(503, {"error": "Monitoring storage is unavailable."})
        elif monitor_match:
            try:
                details = self.server.store.monitor_details(int(monitor_match[1]))
                if details is None:
                    self.send_json(404, {"error": "Monitor not found."})
                else:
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
        match = re.fullmatch(r"/api/monitors/(\d{1,18})(/check)?", path)
        now = int(time.time())
        try:
            with self.server.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if self.command == "POST" and path == "/api/monitors":
                    values = validate_monitor(self.body())
                    if db.execute("SELECT COUNT(*) FROM monitors").fetchone()[0] >= 250:
                        raise ValueError("This instance supports up to 250 monitors.")
                    result = db.execute("""
                        INSERT INTO monitors(name, kind, target, interval, next_check_at) VALUES (?, ?, ?, ?, ?)
                    """, (*values, now))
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
                        reschedule = paused != bool(monitor["paused"]) or interval != monitor["interval"]
                        db.execute("""
                            UPDATE monitors SET name = ?, interval = ?, paused = ?, next_check_at = ?,
                                status = CASE WHEN ? AND status = 'confirming' THEN 'pending' ELSE status END,
                                revision = revision + ? WHERE id = ?
                        """, (values[0], interval, paused, now if reschedule else monitor["next_check_at"],
                              reschedule, reschedule, key))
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
        server.store = MonitorStore(args.database, email_enabled=alerts is not None)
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
