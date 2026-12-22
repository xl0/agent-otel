# Handoff: Claude Code usage logger via OpenTelemetry

Written 2026-12-16 on the user's laptop. The next session runs on the user's server.

## Goal

Log every Claude Code model call made on the user's machines (laptop and server), independently of
Claude Code itself, and get a usage summary out of it.

Target design, as discussed (see "Decided" vs "Proposed, not confirmed" below):
one small process on the server that receives Claude Code's OTel events, keeps the raw events
(including full request/response bodies) as compressed per-session files, puts per-call usage stats
into a database, and serves a web page that summarises usage.

## What exists

- `otel_log.py` (copied alongside this file): ~60-line stdlib OTLP/HTTP JSON receiver.
  Accepts `POST /v1/logs`, flattens each log record (resource attributes + record attributes) into
  one JSON line, appends to a `.jsonl`. Binds `127.0.0.1` only. Read it first; it is the starting point.
- Nothing else is built. No settings were changed on the laptop; telemetry is not enabled anywhere yet.
- Test output from the laptop runs was left in a session scratch directory on the laptop and is not
  available on the server. Re-run to get samples.

The laptop directory this came from is a scratch folder with unrelated files. On the server this
should become its own project directory; ask the user where. The user's global instructions ask for
`CODE.md` and `PLAN.md` once a project has content, so create them when the build starts.

## Background: why OTel and not a proxy

The user first wanted an HTTP proxy between Claude Code and the API. Checked Anthropic's terms:
nothing found that prohibits a local pass-through logging proxy for one's own traffic, but OTel
turned out to be the better route:

- It is an official, documented feature, so no terms question at all.
- Claude Desktop sets `ANTHROPIC_BASE_URL` itself for local Code tab sessions and overrides the
  user's value, so a base-URL proxy would not see Desktop traffic. OTel works there.
- The only things a proxy would add are raw SSE framing and HTTP headers. The user does not need them.
  Thinking content is redacted in OTel bodies; the user has said that is fine.

## Verified by test (Claude Code 2.1.350, headless `claude -p`)

- Summed `claude_code.api_request` events matched Claude Code's own `modelUsage` exactly
  (tokens and cost), for a run with a main thread plus one subagent.
- Every event carries `session.id`, including startup events. Subagent calls share the parent's
  `session.id` and are distinguished by `query_source` (`sdk` for a headless main thread,
  `agent:builtin:general-purpose` for the subagent).
- `OTEL_RESOURCE_INCLUDE_HOST=1` adds `host.name` and `host.id` to the resource block. The receiver
  already merges resource attributes into each line, so it shows up per event. Without it there is
  only `host.arch`.
- `OTEL_LOG_RAW_API_BODIES=file:<dir>` writes untruncated request and response JSON plus an
  `index.jsonl`, and works with no exporter or receiver configured at all.
- Raw bodies contain the system prompt, tool definitions, user prompt, tool results, response text
  and tool-call inputs. Thinking blocks are present with content `<REDACTED>`.
- Follow-up requests within a session are deltas: they carry `previous_message_id`, only the new
  messages, and no tool list. First request of a session was ~125 KB; follow-ups ~15 KB.
- The response body's `usage` object is the full API one (`output_tokens_details.thinking_tokens`,
  `service_tier`, `server_tool_use`, per-lifetime cache creation). The `api_request` event has only
  input, output, cache read, cache creation (plus 5m/1h split), cost and timing.
- Events include the user's email, account UUID and organization id by default.

## Not verified

- Interactive sessions. Docs say that since 2.1.349 background requests (quota check, model
  validation, API key check, compaction) and cancelled/failed responses also log `api_request`,
  tagged via `query_source` and `request_status`.
- Claude Desktop Code tab sessions. Docs say they are Claude Code underneath, report
  `service.name=claude-code-desktop`, and should get the variables from the `env` block of
  `~/.claude/settings.json` because Desktop does not reliably inherit shell exports.
- Inline bodies (`OTEL_LOG_RAW_API_BODIES=1`) at multi-megabyte size with a raised
  `CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH`. Unknown: whether that variable has an upper bound, and
  whether the exporter's timeout or queue drops very large batches. Test this first, by forcing a
  large request and checking it arrives with no `body_truncated` flag and parses as JSON.
- Completeness against the wire. The cross-check was against Claude Code's own accounting.
- `OTEL_LOG_USER_PROMPTS` and `OTEL_LOG_ASSISTANT_RESPONSES` were not tried (not needed if raw
  bodies are on).

## Decided by the user

- Use OTel, not a proxy.
- The receiver runs on the server. Clients log full bodies inline with a raised content limit.
- The server is reachable over ZeroTier. No public exposure.
- Raw logs are stored per session, compressed.
- Stats go into a database; a web app queries it for a usage summary.
- Events must be distinguishable by machine (laptop vs server).

## Proposed, not confirmed

- One stdlib Python process (`http.server` + `sqlite3` + `gzip`), no dependencies. The user's rules
  require asking before adding any dependency and pinning exact versions.
- Raw storage as `raw/<session.id>.jsonl.gz`, appending one gzip member per batch. This avoids a
  rotation step: there is no session-end event and a resumed session can write again later.
- Insert a SQLite row per `api_request` event at receive time, no separate ETL.
- The same process serves one HTML page plus a few aggregate JSON endpoints (by day, host, model,
  `query_source`).
- Bind to the server's ZeroTier address only and skip a bearer token, on the assumption that only
  the user's devices are on that network.

## Open questions for the user

1. What "rotation" means for the per-session raw logs: retention (delete after N days), a size cap
   on long sessions, or just the compression. Asked, not answered.
2. Whether losing events is acceptable while the server is unreachable from the laptop. The
   exporter queues in memory and drops; the alternative is a local spooling receiver per machine.
3. Whether to enable telemetry globally in `~/.claude/settings.json` on each machine. Asked twice,
   not answered. This changes persistent config, so get an explicit yes.
4. Whether other people's devices are on the ZeroTier network (decides the bearer token).
5. Where the project lives on the server.

## Implementation notes

- OTLP JSON shape: `resourceLogs[].resource.attributes`, then `scopeLogs[].logRecords[]` with
  `timeUnixNano`, `body.stringValue` (the event name, such as `claude_code.api_request`) and
  `attributes`. Attribute values are `{"<type>Value": v}`; `intValue` arrives as a string.
- Pairing: `api_request` and `api_response_body` share `request_id`; `api_request_body` and
  `api_response_body` share `request_body_id`.
- Deduplication: OTLP retries can deliver a batch twice. `event.sequence` is a per-process counter,
  so `(session.id, event.sequence)` alone can collide if a session is resumed in a new process.
  Include `event.timestamp` in the key.
- A truncated inline body is not valid JSON and is marked `body_truncated: "true"`. Record that.
- The inline content limit is counted in UTF-16 code units.
- `cost_usd` is a list-price estimate; on a subscription it is notional. Say so on the summary page.
- Version floors: 2.1.349 for background-request logging and `request_status`, 2.1.326 for
  `OTEL_RESOURCE_INCLUDE_HOST`, 2.1.274 for `request_body_id`. Check the server's `claude --version`.
- Claude Code ignores `OTEL_*` variables in project-level `.claude/settings.json`; they must be in
  the shell, user settings or managed settings. It also does not pass them to subprocesses.
- When stopping a test receiver, kill it by PID. `pkill -f otel_log.py` from the same shell also
  matches and kills the calling shell.

Client environment for the target design (the receiver address is the server's ZeroTier IP):

```
CLAUDE_CODE_ENABLE_TELEMETRY=1
OTEL_LOGS_EXPORTER=otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/json
OTEL_EXPORTER_OTLP_ENDPOINT=http://<server-zerotier-ip>:4318
OTEL_LOG_RAW_API_BODIES=1
CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH=<large; upper bound untested>
OTEL_RESOURCE_INCLUDE_HOST=1
```

## References

- Monitoring and all event attributes: https://code.claude.com/docs/en/monitoring-usage.md
- Desktop environment variables and telemetry: https://code.claude.com/docs/en/desktop.md
- Gateways and `ANTHROPIC_BASE_URL`: https://code.claude.com/docs/en/llm-gateway
- Credential-use terms: https://code.claude.com/docs/en/legal-and-compliance

## Suggested skills

- `claude-api`: if anything needs model ids or pricing, for example to label or sanity-check costs.
- `update-config`: when adding the telemetry variables to `~/.claude/settings.json`.
- `dataviz`: before building charts on the summary page.
- `agent-browser`: to check the summary page in a browser.
- `review`: once the receiver, database and page are written.
- `commit`: before any git commit.
