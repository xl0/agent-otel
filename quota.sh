#!/usr/bin/env bash
# Report Claude Code quota to agent-otel when it changes.
#
# Reads the status line JSON on stdin (its `rate_limits`: 5h / 7d used % and reset times, only
# present for Pro/Max after the first API response) and prints nothing. Run it next to the real
# status line script, e.g. in ~/.claude/settings.json:
#   "statusLine": {"type": "command", "command":
#     "bash -c 'tee >(bash ~/projects/agent-otel/quota.sh >/dev/null 2>&1) | bash ~/.claude/statusline-command.sh'"}
#
# Sends only when rate_limits differs from the last value the server accepted (kept in a cache
# file), so a failed send is retried on the next render. The send is detached with setsid
# because Claude Code cancels a status line command that is still running when the next update
# comes. Needs jq, curl, setsid (Linux).
# AGENT_OTEL_URL overrides the collector (default http://10.244.154.155:4318).

input=$(cat)
rl=$(jq -c '.rate_limits // empty' <<<"$input") || exit 0
state=${XDG_CACHE_HOME:-$HOME/.cache}/agent-otel-quota
[ -n "$rl" ] && [ "$rl" != "$(cat "$state" 2>/dev/null)" ] || exit 0
body=$(jq -c --arg host "$(hostname -s)" '{host: $host, session_id, rate_limits}' <<<"$input")
setsid -f sh -c 'printf %s "$1" | curl -sf -m 5 -o /dev/null -H "Content-Type: application/json" \
    --data-binary @- "$2/v1/quota" && printf %s "$3" > "$4"' \
  _ "$body" "${AGENT_OTEL_URL:-http://10.244.154.155:4318}" "$rl" "$state" >/dev/null 2>&1
