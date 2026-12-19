#!/usr/bin/env python3
"""Claude Code usage collector. Stdlib only.

POST /v1/logs      OTLP/HTTP JSON logs (optionally gzip). Each event is flattened to one JSON line
                   (resource attrs + record attrs) and appended to <data>/raw/<session.id>.jsonl.gz,
                   one gzip member per batch. claude_code.api_request events become rows in
                   <data>/usage.db; the paired api_response_body adds the API's full `usage` object.
POST /v1/quota     {host, session_id, rate_limits} from quota.sh (the status line's quota data);
                   stored when it differs from the previous row
GET  /api/quota    quota samples in the range (same params; tz unused)
GET  /             summary page (index.html next to this file)
GET  /api/usage    request aggregates per (hour, source, host, service, model, query_source);
                   ?days=N&tz=<IANA zone>; hours are local to tz, the page derives days from them
GET  /api/gaps     events received and missing per (hour, source) (same params). Missing = holes in
                   event.sequence: events Claude Code numbered that never arrived

Usage: server.py [--host 127.0.0.1] [--port 4318] [--data ./data]
"""
import argparse
import gzip
import json
import re
import sqlite3
import threading
import urllib.parse
import zoneinfo
from datetime import datetime
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOUR = "%Y-%m-%d %H"  # bucket key, local to the caller's tz
DIMS = ["source", "host", "service", "model", "query_source"]
SUMS = ["requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
        "cost_usd"]

SCHEMA = """
-- One row per delivered event. UNIQUE drops OTLP retries; the rows feed the gap report.
-- event.sequence is a per-process counter: a resumed session repeats numbers, hence ts in the key.
CREATE TABLE IF NOT EXISTS events (
    session_id TEXT,           -- session.id
    seq INTEGER,               -- event.sequence
    ts TEXT,                   -- event.timestamp
    time REAL,
    event TEXT,
    UNIQUE (session_id, seq, ts)
);
CREATE INDEX IF NOT EXISTS events_time ON events(time);
-- One row per claude_code.api_request event.
CREATE TABLE IF NOT EXISTS requests (
    time REAL,                 -- unix seconds
    host TEXT,                 -- host.name (needs OTEL_RESOURCE_INCLUDE_HOST=1 on the client)
    service TEXT,              -- claude-code | claude-code-desktop
    session_id TEXT,
    request_id TEXT,
    model TEXT,
    query_source TEXT,         -- sdk, repl_main_thread, agent:..., compact, ...
    request_status TEXT,       -- NULL on success in 2.1.350
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER,
    cost_usd REAL,             -- Claude Code's list-price estimate
    duration_ms INTEGER,
    attrs TEXT,                -- the whole flattened event, JSON
    usage TEXT,                -- `usage` from the paired api_response_body, JSON; NULL if missing
    source TEXT                -- client label, OTEL_RESOURCE_ATTRIBUTES=source=<name>
);
CREATE INDEX IF NOT EXISTS requests_time ON requests(time);
CREATE INDEX IF NOT EXISTS requests_request_id ON requests(request_id);
CREATE INDEX IF NOT EXISTS requests_session_id ON requests(session_id);
-- Account quota samples from quota.sh. Account-wide: host/session only say who reported it.
CREATE TABLE IF NOT EXISTS quota (
    time REAL,                 -- server receive time, unix seconds
    host TEXT,
    session_id TEXT,
    five_hour_pct REAL,        -- rate_limits.five_hour.used_percentage, 0..100
    five_hour_resets_at INTEGER,
    seven_day_pct REAL,
    seven_day_resets_at INTEGER,
    rate_limits TEXT           -- the whole object, JSON (also has spend_limit behind a gateway)
);
CREATE INDEX IF NOT EXISTS quota_time ON quota(time);
"""

COLS = ["time", "host.name", "service.name", "session.id", "request_id", "model", "query_source",
        "request_status", "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_creation_tokens", "cost_usd", "duration_ms"]


def attrs(kvs):
    # OTLP AnyValue is {"<type>Value": v}. intValue arrives as a string.
    out = {}
    for kv in kvs:
        (kind, v), = kv["value"].items()
        out[kv["key"]] = int(v) if kind == "intValue" else v
    return out


def flatten(payload):
    for rl in payload["resourceLogs"]:
        resource = attrs(rl["resource"].get("attributes", []))
        for sl in rl["scopeLogs"]:
            for rec in sl["logRecords"]:
                ra = attrs(rec.get("attributes", []))
                # A record attr can shadow a resource attr (tool_decision has its own `source`).
                clash = {f"resource.{k}": resource[k] for k in resource.keys() & ra.keys()}
                yield {"time": int(rec["timeUnixNano"]) / 1e9, "event": rec["body"]["stringValue"],
                       **resource, **ra, **clash}


class Store:
    def __init__(self, data):
        self.raw = data / "raw"
        self.raw.mkdir(parents=True, exist_ok=True)
        self.db_path = data / "usage.db"
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def ingest(self, events):
        with self.lock, self.db:
            by_session = defaultdict(list)
            for e in events:
                sid = str(e.get("session.id"))
                if not self.db.execute(
                        "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?)",
                        (sid, e.get("event.sequence"), e.get("event.timestamp"), e["time"], e["event"])
                        ).rowcount:
                    continue
                # session.id comes off the network and becomes a file name.
                by_session[sid if re.fullmatch(r"[0-9A-Za-z-]{1,64}", sid) else "_other"].append(e)
                if e["event"] == "claude_code.api_request":
                    source = e.get("resource.source", e.get("source"))
                    self.db.execute(f"INSERT INTO requests VALUES ({','.join('?' * 17)})",
                                    [e.get(c) for c in COLS] + [json.dumps(e), None, source])
                elif e["event"] == "claude_code.api_response_body" and e.get("body_truncated") != "true":
                    try:
                        usage = json.loads(e["body"]).get("usage")
                    except json.JSONDecodeError:
                        print(f"unparseable response body, request_id={e.get('request_id')}", flush=True)
                        continue
                    self.db.execute("UPDATE requests SET usage = ? WHERE request_id = ?",
                                    (json.dumps(usage), e.get("request_id")))
            for sid, evs in by_session.items():
                with gzip.open(self.raw / f"{sid}.jsonl.gz", "ab") as f:
                    f.write("".join(json.dumps(e) + "\n" for e in evs).encode())

    def add_quota(self, body):
        rl = body["rate_limits"]
        five, seven = rl.get("five_hour") or {}, rl.get("seven_day") or {}
        vals = [five.get("used_percentage"), five.get("resets_at"),
                seven.get("used_percentage"), seven.get("resets_at")]
        if not all(v is None or isinstance(v, (int, float)) for v in vals):
            raise ValueError("non-numeric rate_limits")
        with self.lock, self.db:
            last = self.db.execute(
                "SELECT five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at "
                "FROM quota ORDER BY time DESC LIMIT 1").fetchone()
            # Use only grows within a window, so an earlier window or a lower % in the same one
            # is stale: an idle session's status line keeps re-sending what it last saw.
            stale = last and any(None not in w and (w[1], w[0]) < (w[3], w[2]) for w in
                                 [(*vals[:2], *last[:2]), (*vals[2:], *last[2:])])
            if not stale and last != tuple(vals):  # both machines report the same account
                self.db.execute("INSERT INTO quota VALUES (unixepoch('subsec'), ?, ?, ?, ?, ?, ?, ?)",
                                [str(body.get("host")), str(body.get("session_id")), *vals,
                                 json.dumps(rl)])

    def quota(self, days, tz):
        """Quota samples in the range, plus the last one before it (the value held at its start)."""
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT time, host, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at
            FROM quota WHERE time >= unixepoch('now', ?1)
                OR time = (SELECT max(time) FROM quota WHERE time < unixepoch('now', ?1))
            ORDER BY time""", (f"-{days} days",)).fetchall()
        db.close()
        return [dict(r) for r in rows]

    def usage(self, days, tz):
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        rows = db.execute("""
            SELECT CAST(time / 900 AS INTEGER) * 900, coalesce(source, host), host, service, model,
                   query_source, count(*), sum(input_tokens), sum(output_tokens),
                   sum(cache_read_tokens), sum(cache_creation_tokens), sum(cost_usd)
            FROM requests WHERE time >= unixepoch('now', ?)
            GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 1""", (f"-{days} days",)).fetchall()
        db.close()
        return [{"bucket": k[0], **dict(zip(DIMS, k[1:])), **dict(zip(SUMS, v))}
                for k, v in localize(rows, len(DIMS), tz).items()]

    def gaps(self, days, tz):
        """Events received and missing per (hour, source). Missing = holes in event.sequence,
        counted at the event after the hole. Within a session, ordered by time, each process's
        sequence runs upward by 1: a jump > 1 is a hole; a drop starts a new process's run
        (resume) and is not. A session's source comes from its requests (NULL if it has none)."""
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        rows = db.execute("""
            WITH src AS (
                SELECT session_id, max(coalesce(source, host)) AS source
                FROM requests GROUP BY session_id),
            o AS (
                SELECT session_id, seq, time, lag(seq) OVER w AS pseq
                FROM events
                WHERE seq IS NOT NULL AND session_id IN
                      (SELECT session_id FROM events WHERE time >= unixepoch('now', ?1))
                WINDOW w AS (PARTITION BY session_id ORDER BY time, seq)),
            u AS (
                SELECT CAST(time / 900 AS INTEGER) * 900 AS t, session_id, 0 AS received,
                       seq - pseq - 1 AS missing
                FROM o WHERE seq > pseq + 1 AND time >= unixepoch('now', ?1)
                UNION ALL
                SELECT CAST(time / 900 AS INTEGER) * 900, session_id, count(*), 0
                FROM events WHERE time >= unixepoch('now', ?1) GROUP BY 1, 2)
            SELECT t, src.source, sum(received), sum(missing)
            FROM u LEFT JOIN src USING (session_id) GROUP BY 1, 2 ORDER BY 1""",
                          (f"-{days} days",)).fetchall()
        db.close()
        return [{"bucket": k[0], "source": k[1], "received": v[0], "missing": v[1]}
                for k, v in localize(rows, 1, tz).items()]


def localize(rows, ndims, tz):
    """Merge rows (slice_start, *dims, *sums) of 15-minute UTC slices into local hours:
    {(hour, *dims): sums}. Every zone offset is a multiple of 15 min, so no slice straddles a
    local hour."""
    out = {}
    for t, *rest in rows:
        key = (datetime.fromtimestamp(t, tz).strftime(HOUR), *rest[:ndims])
        acc = out.setdefault(key, [0] * (len(rest) - ndims))
        for i, v in enumerate(rest[ndims:]):
            acc[i] += v or 0
    return out


class Handler(BaseHTTPRequestHandler):
    store: Store

    def reply(self, code, ctype, data):
        self.send_response(code)
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path not in ("/v1/logs", "/v1/quota"):
            return self.send_error(404)
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        if self.path == "/v1/logs":
            self.store.ingest(list(flatten(json.loads(raw))))
        else:
            try:
                self.store.add_quota(json.loads(raw))
            except (ValueError, KeyError, TypeError, AttributeError):
                return self.send_error(400, "bad quota payload")
        self.reply(200, "application/json", b"{}")

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/":
            self.reply(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        elif path in ("/api/usage", "/api/gaps", "/api/quota"):
            q = urllib.parse.parse_qs(query)
            days = int(q.get("days", ["30"])[0])
            try:
                tz = zoneinfo.ZoneInfo(q.get("tz", ["UTC"])[0])
            except (zoneinfo.ZoneInfoNotFoundError, ValueError):
                return self.send_error(400, "unknown tz")
            fn = {"/api/usage": self.store.usage, "/api/gaps": self.store.gaps,
                  "/api/quota": self.store.quota}[path]
            rows = fn(days, tz)
            self.reply(200, "application/json", json.dumps(rows).encode())
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4318)
    ap.add_argument("--data", type=Path, default=HERE / "data")
    a = ap.parse_args()
    Handler.store = Store(a.data)
    print(f"listening on {a.host}:{a.port}, data in {a.data}", flush=True)
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
