# agent-otel

A small self-hosted collector and usage page for [Claude Code](https://code.claude.com).
It receives the OpenTelemetry events Claude Code can emit, from any number of machines, and shows
where your tokens go.

![Usage page: cost per hour by model, weekly quota, and totals per model](screenshot.png)

- Cost, requests and tokens by source, host, model, query source or service; per day, hour or time of day.
- Hover for breakdowns: a source by model, a model by source, plus list prices per million tokens.
- Subscription quota over time (optional, via the status line).
- Every event is kept raw, including full request and response bodies.
- One Python process, standard library only.

Cost is Claude Code's own estimate at API list prices. On a subscription it's notional, not what you're billed.

## How it works

```
Claude Code (each machine)                     server.py
  telemetry events ----- POST /v1/logs ----->  drop duplicates --> data/raw/*.jsonl.gz  (everything)
  status line                                                 \--> data/usage.db        (usage numbers)
    \-- quota.sh ------- POST /v1/quota ---->  data/usage.db             |
                                                                         v
  browser <------------- GET / and /api/* ---  usage page  <--- sums per hour
```

1. **Claude Code reports on itself.** With telemetry on, it emits an event for each API request (model, tokens,
   cost, timing), tool call and so on, and sends them in batches in the standard OTLP format. Nothing sits
   between Claude Code and the API, so a dead collector can't break your sessions.
2. **The server stores each event once.** Retried batches are recognised by session, event number and timestamp.
   The full event goes to a compressed file per session, and each API request also becomes a database row.
3. **Quota takes a separate path.** It isn't in the telemetry, but Claude Code passes it to the status line
   command. `quota.sh` reads it there and reports it when it changes.
4. **The page does the rest.** It fetches hourly sums in your time zone, does the grouping and charts in the
   browser, and refreshes every 30 seconds.

Claude Code numbers its events, so the server can spot gaps in the numbering. That's the "Missing events"
figure. Events lost at the very end of a session leave no gap, so they aren't counted.

## Before you start

**There is no authentication, and the data is sensitive.** With the settings below, the logs contain your
prompts, code, tool output, and account email and ids. Bind the server to localhost or a private network
you trust (ZeroTier, Tailscale, WireGuard), never to a public address. Traffic is plain HTTP.

Raw logs are never rotated or deleted, so keep an eye on the size of `data/`.

You need:

- Server: Python 3.9+ with SQLite 3.42+.
- Clients: a recent Claude Code (developed against 2.1.350).
- Quota reporting: `jq`, `curl` and `setsid`, so Linux.

## Run the server

```sh
python3 server.py                                 # http://127.0.0.1:4318, data in ./data
python3 server.py --host 10.0.0.5 --port 4318     # on a private network address
```

Open the same address in a browser to see the page.

To keep it running with systemd, first edit the path and address in `agent-otel.service`, then:

```sh
systemctl --user enable --now "$PWD/agent-otel.service"
loginctl enable-linger     # keep running while logged out
```

The unit is linked, not copied. If you move the repo, update the path in the unit and enable it again.

## Set up each machine

Add this to `~/.claude/settings.json`, with your server's address and a name for the machine:

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://10.0.0.5:4318",
    "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
    "OTEL_LOG_RAW_API_BODIES": "1",
    "CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH": "100000000",
    "OTEL_RESOURCE_INCLUDE_HOST": "1",
    "OTEL_RESOURCE_ATTRIBUTES": "source=laptop"
  }
}
```

Use the user settings file: Claude Code ignores `OTEL_*` in project settings. New sessions pick it up.

To collect usage without prompts and code, leave out `OTEL_LOG_RAW_API_BODIES` and
`CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH`. The usage page works the same.

To check it, start a new session, send a prompt, and reload the page: the machine should appear under its
`source` name. Events sent while the server is unreachable can be lost.

## Quota (optional)

Claude Code passes subscription quota to the status line command, so `quota.sh` listens there. Copy it to
`~/.claude/quota.sh`, change the default address in it (or set `AGENT_OTEL_URL`), and wrap your status line
command in `~/.claude/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash -c 'tee >(bash ~/.claude/quota.sh >/dev/null 2>&1) | <your status line command>'"
  }
}
```

Quota is account-wide and only sampled while an interactive session is open.

## Your data

Everything is in `data/` (change it with `--data`):

- `raw/<session id>.jsonl.gz`: every event, one JSON object per line. Read with `zcat`.
- `usage.db`: SQLite, with one row per API request in `requests`, plus `quota` and `events`.

For example, cost per model:

```sh
sqlite3 -readonly data/usage.db \
  "SELECT model, count(*), round(sum(cost_usd), 2) FROM requests GROUP BY model ORDER BY 3 DESC"
```

## Maintenance

Model prices in the tooltips come from the `PRICE` table in `index.html`. Add new models there; the cost
figures don't depend on it.

[CODE.md](CODE.md) covers how it works inside, and [PLAN.md](PLAN.md) what's next.
