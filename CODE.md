# agent-otel

Collects Claude Code's OpenTelemetry log events from the user's machines (laptop, server) over
ZeroTier, keeps every event raw, and serves a usage summary page. Python stdlib only, no deps.

## Files

- `server.py`: the whole service: OTLP/HTTP JSON receiver, storage, summary API.
- `index.html`: summary page (vanilla JS + hand-drawn SVG). Served as-is at `/`.
- `quota.sh`: status line companion. Reads the status line JSON, POSTs `rate_limits` (5h / 7d
  used %, reset times) to `/v1/quota` when it changed since the last accepted send. Each machine
  runs its own copy (`~/.claude/quota.sh` on the server) next to its status line script via
  `tee >(...)` (only one statusLine command exists).
- `agent-otel.service`: systemd user unit. Binds 10.244.154.155:4318 (ZeroTier only, no auth).

## Data flow

`POST /v1/logs` (gzip-encoded JSON is accepted) -> each log record is flattened to
`{time, event, ...resource attrs, ...record attrs}` -> deduplicated -> stored. All under one lock.

- Flattening: when a record attr shadows a resource attr (`tool_decision` has its own `source`),
  the resource value is also kept as `resource.<key>`.
- `events` table: one row per delivered event, UNIQUE (session.id, event.sequence,
  event.timestamp). This drops OTLP retries. The sequence alone repeats when a session is resumed
  in a new process.
- Raw: `data/raw/<session.id>.jsonl.gz`, one gzip member appended per batch (`zcat` reads it whole).
  No rotation, by design. Invalid session ids (it becomes a file name) go to `_other.jsonl.gz`.
- `data/usage.db` `requests`: one row per `claude_code.api_request`, with indexed columns plus the
  full event JSON (`attrs`). The paired `api_response_body` (same `request_id`) fills in `usage`:
  the API's full usage object (thinking tokens, service tier, server tool use). `source` is the
  client's label from `OTEL_RESOURCE_ATTRIBUTES` (added by ALTER; keep it the last column).
- `POST /v1/quota` -> `quota` table, one row per change *within a session*. An idle session's
  status line keeps re-showing the figure from its last API response, so only a change within a
  session is news; the latest row overall is the current account-wide value. Values can't be
  compared across sessions: a partial reset lowers % without moving `resets_at`.
  Time is the server's receive time.
  `GET /api/quota` returns the samples in range plus the last one before it. The page draws step
  lines (0-100%; a value drops to 0 at its `resets_at`) over the usage chart's time span.
  Above them, a meter per window as Claude's usage screen shows it: latest %, reset time, and a
  "now" tick at the elapsed share of the window (window start = `resets_at` - 5 h / 7 d).
- Real data (Ultra plan): `rate_limits` has only `seven_day`, in whole percent; no `five_hour`.
- `GET /api/gaps` (same params): events received and missing per (hour, source). Missing =
  holes in `event.sequence`, counted at the event after the hole. A session's source comes from
  its requests. The page shows (folded by default) a small chart per source with losses (its missing ÷ its own
  events; such rates don't stack), plus a per-source table and an overall % tile.
  The counter belongs to the process, not the session (after `/clear` the new session
  continues it), so within a session, ordered by time,
  a jump > 1 is a gap and a drop is a new process's run. A gap can't tell network loss from an
  event that was numbered but never exported; tail loss is invisible.
- Times: telemetry is UTC (epoch `timeUnixNano`, `event.timestamp` ends in `Z`), stored as epoch.
  Nothing is local until display.
- `GET /api/usage?days=N&tz=<IANA>`: sums per (local hour, source, host, service, model,
  query_source). SQL pre-sums 15-min UTC slices (all zone offsets are multiples of 15 min),
  `localize()` names hours via `zoneinfo`. JSON replies are gzipped when accepted.
- The page folds hours into days / hours of day and pivots by dimension client-side, so only a
  range change refetches. `source` falls back to `host` where there's no label. Series colors
  follow request count order (stable across metric changes); sources share one order.
  Models instead go by output list price (the page's `PRICE` table, $/MTok from the pricing docs),
  then name, so their order and colors don't shift as counts change. Update it for new models.
- Hovering a usage bar segment breaks it down by model (split by source) or by source (split by model).
  Hovering a legend entry shows its cost over the range, with the same breakdown,
  plus the per-MTok list prices for a model.
- The page polls its endpoints every 30 s, hidden or not, and on becoming visible. Range, metric, split, bucket
  and the missing-events fold persist in localStorage.

## Client configuration

This lives in the `env` block of `~/.claude/settings.json` on each machine. Desktop doesn't
reliably inherit shell exports, and project settings ignore `OTEL_*`.

```
CLAUDE_CODE_ENABLE_TELEMETRY=1
OTEL_LOGS_EXPORTER=otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/json
OTEL_EXPORTER_OTLP_ENDPOINT=http://10.244.154.155:4318
OTEL_EXPORTER_OTLP_COMPRESSION=gzip
OTEL_LOG_RAW_API_BODIES=1
CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH=100000000
OTEL_RESOURCE_INCLUDE_HOST=1
OTEL_RESOURCE_ATTRIBUTES=source=<server|laptop>   # becomes requests.source
```

`env` in settings.json overrides the shell for the same keys, so a one-off redirect of
`OTEL_EXPORTER_OTLP_ENDPOINT` from the shell doesn't work while it's set there.

## Verified facts (Claude Code 2.1.350)

- Inline bodies arrive whole up to at least 7.9 MB (a request carrying images), untruncated and
  valid JSON. Text-only requests are capped by the context window: Claude Code refuses a prompt
  that is too long before it sends anything.
- The exporter sends one POST per batch and honours gzip compression.
- `api_request` has tokens (incl. 5m/1h cache split), `cost_usd`, timings, `query_source`,
  `effort`, `cache_outcome`, `context_window_size`. Refusals also emit `api_refusal`.
- `cost_usd` is a list-price estimate, notional on a subscription (the page says so).
- Desktop (`service.name=claude-code-desktop`) picks up the endpoint from settings.json env but
  not `OTEL_RESOURCE_ATTRIBUTES`; its events have no `source`.
- Events carry the user's email, account and org ids; they're stored as-is.
