# Plan

Log every Claude Code model call on the user's machines, independently of Claude Code, and
summarise usage per host, model and query source. Losing events while the server is unreachable
is accepted. No auth: the ZeroTier network is trusted.

## TODO

- [x] Large inline bodies tested (7.9 MB ok), receiver + raw store + SQLite + summary page.
- [x] Telemetry env in `~/.claude/settings.json` on the server.
- [x] Service installed and running (systemd user unit, linger on).
- [ ] Same env block in the laptop's `~/.claude/settings.json`, with `source=laptop`.
- [ ] Verify interactive sessions (background `query_source` types, `request_status` on
      failures/cancellations) and Desktop Code tab sessions (`service.name=claude-code-desktop`).
- [x] Gap report (`event.sequence` holes) on the page; `source` clash and Desktop label fixed.
- [ ] Tell gap causes apart: compare request ids with local transcripts
      (`~/.claude/projects/*/<session>.jsonl`) on this server. If it's network loss, consider a
      local spooling relay per machine.
- [x] Quota: `quota.sh` -> `/v1/quota` -> page chart; wired into the status line on both machines.
- [ ] Time-of-day cost-per-% comparison. Ultra reports only the 7-day window in whole %, so it
      needs weeks of data.
- [ ] Maybe later: a per-session view (SSE only if a live per-request feed is wanted); rebuild `usage.db` from raw if the schema changes.
