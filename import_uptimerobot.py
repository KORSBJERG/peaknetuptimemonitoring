"""Read monitor settings and available history from the UptimeRobot v2 API."""
import argparse
import getpass
import json
import sqlite3
import sys
import time
from collections import Counter
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from server import MonitorStore, NoRedirect, ROOT, validate_monitor

API = "https://api.uptimerobot.com/v2/getMonitors"
PAGE_SIZE = 50
MONITOR_LIMIT = 250
KINDS = {1: "http", 3: "ping"}


def request_page(key, offset):
    body = urlencode({
        "api_key": key,
        "format": "json",
        "offset": offset,
        "limit": PAGE_SIZE,
        "logs": 1,
        "logs_limit": 50,
        "response_times": 1,
        "response_times_limit": 100,
    }).encode()
    request = Request(API, body, {"Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            body = response.read(8_000_001)
        if len(body) > 8_000_000:
            raise ValueError("UptimeRobot response exceeded the supported size.")
        payload = json.loads(body)
    except HTTPError as error:
        error.close()
        raise ValueError(f"UptimeRobot returned HTTP {error.code}. Check account access and retry.") from None
    except (URLError, TimeoutError, HTTPException):
        raise ValueError("Could not reach the UptimeRobot API. Check network access and HTTPS trust.") from None
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("UptimeRobot returned an unreadable API response.") from None
    if not isinstance(payload, dict) or payload.get("stat") != "ok":
        raise ValueError("UptimeRobot rejected the request. Check that the API key covers all account monitors.")
    return payload


def monitor_list(payload):
    rows = payload.get("monitors") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Expected a JSON monitor list or an UptimeRobot getMonitors response.")
    return rows


def fetch_monitors(key):
    rows = []
    while True:
        page = request_page(key, len(rows))
        items = monitor_list(page)
        pagination = page.get("pagination", {})
        total = number(pagination.get("total")) if isinstance(pagination, dict) else None
        rows.extend(items)
        if (total is not None and len(rows) >= total) or (total is None and len(items) < PAGE_SIZE):
            break
        if not items:
            raise ValueError("UptimeRobot pagination ended early. No monitors were imported.")
        if len(rows) > 10000:
            raise ValueError("UptimeRobot pagination exceeded the supported size.")
    ids = [number(row.get("id")) for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("UptimeRobot returned duplicate monitor IDs. Retry the export.")
    return rows


def number(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 18:
        return int(value)
    return None


def dated_entries(entries):
    if not isinstance(entries, list):
        return
    for item in entries:
        if isinstance(item, dict):
            at = number(item.get("datetime"))
            if at is not None and 0 < at < 253402300800:
                yield at, item


def outages(logs):
    opened = None
    for at, entry in sorted(dated_entries(logs), key=lambda item: item[0]):
        event = number(entry.get("type"))
        if event == 1:
            if opened is None:
                reason = entry.get("reason")
                detail = reason.get("detail") if isinstance(reason, dict) else None
                opened = (at, detail[:200] if isinstance(detail, str) and detail.strip() else "Monitor went down")
        elif event == 2 and opened:
            yield opened[0], at, opened[1]
            opened = None
    if opened:
        yield opened[0], None, opened[1]


def latency_samples(samples):
    for at, entry in dated_entries(samples):
        latency = number(entry.get("value"))
        if latency is not None and 0 <= latency <= 86400000:
            yield at, latency


def import_monitors(store, rows, dry_run):
    counts = Counter()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT COUNT(*) FROM monitors").fetchone()[0]
        for source in rows:
            source_id = number(source.get("id"))
            kind = KINDS.get(number(source.get("type")))
            if kind is None:
                counts["unsupported"] += 1
                continue
            try:
                if source_id is None or source_id <= 0:
                    raise ValueError("Invalid source ID.")
                name, _, target, interval = validate_monitor({
                    "name": source.get("friendly_name"),
                    "kind": kind,
                    "target": source.get("url"),
                    "interval": number(source.get("interval")),
                })
            except ValueError:
                counts["invalid"] += 1
                continue
            link = db.execute("SELECT monitor_id FROM uptimerobot_monitors WHERE source_id = ?", (str(source_id),)).fetchone()
            if link:
                monitor_id = link["monitor_id"]
                counts["already imported"] += 1
            else:
                matches = db.execute("""
                    SELECT id FROM monitors WHERE name = ? AND kind = ? AND target = ?
                    AND NOT EXISTS (SELECT 1 FROM uptimerobot_monitors WHERE monitor_id = monitors.id)
                    LIMIT 2
                """, (name, kind, target)).fetchall()
                if len(matches) > 1:
                    counts["ambiguous existing match"] += 1
                    continue
                if matches:
                    monitor_id = matches[0]["id"]
                    counts["linked existing"] += 1
                else:
                    if existing >= MONITOR_LIMIT:
                        raise ValueError(f"Import exceeds PeakNet's {MONITOR_LIMIT}-monitor limit. No data was changed.")
                    monitor_id = db.execute("""
                        INSERT INTO monitors(name, kind, target, interval, paused, next_check_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (name, kind, target, interval, number(source.get("status")) == 0, int(time.time()))).lastrowid
                    existing += 1
                    counts["created"] += 1
                db.execute("INSERT INTO uptimerobot_monitors VALUES (?, ?)", (str(source_id), monitor_id))
            for record in outages(source.get("logs")):
                counts["outages added or updated"] += db.execute("""
                    INSERT INTO uptimerobot_outages(monitor_id, opened_at, resolved_at, reason) VALUES (?, ?, ?, ?)
                    ON CONFLICT(monitor_id, opened_at) DO UPDATE SET
                        resolved_at = COALESCE(excluded.resolved_at, uptimerobot_outages.resolved_at),
                        reason = excluded.reason
                    WHERE (excluded.resolved_at IS NOT NULL AND uptimerobot_outages.resolved_at IS NOT excluded.resolved_at)
                    OR uptimerobot_outages.reason <> excluded.reason
                """, (monitor_id, *record)).rowcount
            for record in latency_samples(source.get("response_times")):
                counts["latency samples added"] += db.execute("""
                    INSERT OR IGNORE INTO uptimerobot_latency(monitor_id, checked_at, latency) VALUES (?, ?, ?)
                """, (monitor_id, *record)).rowcount
        if dry_run:
            db.rollback()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=ROOT / "data" / "peaknet.sqlite")
    parser.add_argument("--from-json", type=Path, help="Read a saved getMonitors response or JSON monitor array")
    parser.add_argument("--key-stdin", action="store_true", help="Read the key from standard input for trusted secret tooling")
    parser.add_argument("--dry-run", action="store_true", help="Preview counts without importing monitors or history")
    args = parser.parse_args()
    if args.from_json and args.key_stdin:
        parser.error("Use either a JSON export or a key.")
    if not args.from_json and not args.key_stdin and not sys.stdin.isatty():
        parser.error("Use an interactive terminal, --key-stdin with trusted secret tooling, or --from-json.")
    try:
        if args.from_json:
            with args.from_json.open(encoding="utf-8") as export:
                payload = json.load(export)
            rows = monitor_list(payload)
            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            if isinstance(pagination, dict) and (number(pagination.get("total")) or 0) > len(rows):
                raise ValueError("The export only contains part of the account. Combine all pages into one JSON monitor array.")
        else:
            key = (sys.stdin.readline() if args.key_stdin else getpass.getpass("UptimeRobot API key: ")).strip()
            if not key:
                raise ValueError("An API key is required.")
            rows = fetch_monitors(key)
        counts = import_monitors(MonitorStore(args.database), rows, args.dry_run)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print(f"{'Dry run' if args.dry_run else 'Import complete'} · {len(rows)} source monitors")
    for label, count in counts.items():
        if count:
            print(f"  {count} {label}")


if __name__ == "__main__":
    main()
