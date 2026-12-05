#!/usr/bin/env bash
#
# nudge-project-leads.sh — wake every project-lead session for a triage tick.
#
# Pure plumbing: enumerate active project-lead sessions, send each one
# the standard triage nudge. The decision of "what to escalate" stays
# entirely with the project-lead (informed by its rig's project-brief.md).
# This script never reads beads, never decides escalations.
#
# Skip rule. A lead that is already waiting on events (`gc session wait`) is
# woken by gc when those events land, so a fixed tick on top of that is mostly
# a "quiet" round trip. The tick for a lead is skipped only when ALL hold:
#   - it has at least one open wait (`gc wait list`: status "open", state
#     "pending" or "ready");
#   - its `last_active` (from `gc session list`) is less than
#     PATROL_SKIP_RECENT_MIN minutes ago;
#   - this script last ticked it less than PATROL_MAX_GAP_MIN minutes ago.
# Every other case ticks, including every error: a failed or malformed
# `gc wait list`, an empty or unparseable `last_active`, a missing or
# unwritable tick record, or a bad config value. The tick is the safety net,
# because waits are canceled "continuation-stale" when a session restarts.
#
# Config (environment, set it in the order's exec line to override):
#   PATROL_SKIP_RECENT_MIN  default 15: one patrol interval. A lead active within
#                           the last interval counts as live.
#   PATROL_MAX_GAP_MIN      default 60: no lead goes longer than this without a
#                           tick, open waits or not.
#   PATROL_STATE_DIR        where the per-lead last-tick epochs live. Default
#                           <city_path>/.gc/runtime/patrol-project-leads, with
#                           city_path taken from `gc wait list --json`.
# A value of 0 for either window turns skipping off.

set -euo pipefail

# Session template for this pack's project-lead. Rig-scoped sessions carry a
# rig-qualified template (`<rig>/oversight-rig.project-lead`), so match both.
template="oversight-rig.project-lead"

recent_min="${PATROL_SKIP_RECENT_MIN:-15}"
max_gap_min="${PATROL_MAX_GAP_MIN:-60}"
skip_enabled=1
for setting in "PATROL_SKIP_RECENT_MIN=$recent_min" "PATROL_MAX_GAP_MIN=$max_gap_min"; do
  if [[ ! ${setting#*=} =~ ^[0-9]+$ ]]; then
    echo "invalid ${setting%%=*} '${setting#*=}' (want whole minutes); ticking every lead" >&2
    skip_enabled=0
  fi
done

# `gc session list --json` returns an object; the sessions are under `.sessions`.
# Each line: "<id>\t<last_active epoch, or empty when missing/unparseable>".
# jq 1.6 cannot parse fractional seconds, so they are dropped first.
sessions_json=$(gc session list --json)
if ! leads_tsv=$(jq -r --arg t "$template" '
    .sessions[]
    | select(.state == "active")
    | select((.template // "") as $tpl | $tpl == $t or ($tpl | endswith("/" + $t)))
    | [.id, ((try ((.last_active // "") | sub("\\.[0-9]+"; "") | fromdateiso8601) catch null) // "" | tostring)]
    | @tsv' <<<"$sessions_json"); then
  echo "could not read project-lead sessions from gc session list" >&2
  exit 1
fi
leads=()
[[ -n $leads_tsv ]] && mapfile -t leads <<<"$leads_tsv"

if [[ ${#leads[@]} -eq 0 ]]; then
  echo "no active project-lead sessions"
  exit 0
fi

# One `gc wait list` call for the whole city, counted per session. On any
# failure the counts stay empty, every lead has "no open wait", and all tick.
declare -A open_waits=()
state_dir="${PATROL_STATE_DIR:-}"
if [[ $skip_enabled == 1 ]]; then
  waits_err=$(mktemp)
  trap 'rm -f "$waits_err"' EXIT
  if waits_json=$(gc wait list --json 2>"$waits_err") \
    && counts=$(jq -er '
        if .ok == true and (.waits | type) == "array" then . else error("not an ok wait list") end
        | (.city_path // "") as $city
        | ([.waits[]
            | select(.status == "open" and (.state == "pending" or .state == "ready"))
            | .session_id]
           | group_by(.) | map("\(.[0])\t\(length)")) as $rows
        | (["city_path\t\($city)"] + $rows)[]' <<<"$waits_json"); then
    while IFS=$'\t' read -r key value; do
      if [[ $key == city_path ]]; then
        [[ -z $state_dir && -n $value ]] && state_dir="$value/.gc/runtime/patrol-project-leads"
      else
        open_waits[$key]=$value
      fi
    done <<<"$counts"
  else
    echo "gc wait list failed or returned no usable waits; ticking every lead: $(head -c 300 "$waits_err")${waits_json:0:300}" >&2
    skip_enabled=0
  fi
fi

if [[ -n $state_dir ]] && ! mkdir -p "$state_dir" 2>/dev/null; then
  echo "cannot create tick record dir $state_dir; ticking every lead" >&2
  state_dir=""
fi

now=$(date +%s)

# Prints the reason to skip <sid> and returns 0, or returns 1 to tick.
skip_reason() {
  local sid=$1 last_active=$2 waits last_tick
  [[ $skip_enabled == 1 && -n $state_dir ]] || return 1
  waits=${open_waits[$sid]-0}
  (( waits > 0 )) || return 1
  [[ $last_active =~ ^[0-9]+$ ]] || return 1
  (( now >= last_active && now - last_active < recent_min * 60 )) || return 1
  [[ $sid =~ ^[A-Za-z0-9._-]+$ && -r "$state_dir/$sid" ]] || return 1
  last_tick=$(<"$state_dir/$sid") || return 1
  [[ $last_tick =~ ^[0-9]+$ ]] || return 1
  (( now >= last_tick && now - last_tick < max_gap_min * 60 )) || return 1
  echo "$waits open wait(s), active $(( (now - last_active) / 60 ))m ago, last tick $(( (now - last_tick) / 60 ))m ago"
}

# Records a successful tick. A failure only costs a skip later, never a tick.
record_tick() {
  local sid=$1
  [[ -n $state_dir && $sid =~ ^[A-Za-z0-9._-]+$ ]] || return 0
  if ! { printf '%s\n' "$now" >"$state_dir/$sid.tmp" && mv -f "$state_dir/$sid.tmp" "$state_dir/$sid"; } 2>/dev/null; then
    echo "could not record tick for $sid in $state_dir" >&2
  fi
}

# `--delivery queue` delivers at the lead's next boundary instead of waiting
# for it to go idle, so a busy lead cannot hold the order past its timeout.
nudged=0
skipped=0
for lead in "${leads[@]}"; do
  IFS=$'\t' read -r sid last_active <<<"$lead"
  if reason=$(skip_reason "$sid" "$last_active"); then
    echo "skipped $sid: $reason"
    skipped=$((skipped + 1))
    continue
  fi
  if err=$(gc session nudge "$sid" --delivery queue "Triage tick: read your brief, survey your rig, write rollups." 2>&1 >/dev/null); then
    nudged=$((nudged + 1))
    record_tick "$sid"
  else
    echo "nudge failed for $sid: $err" >&2
  fi
done

echo "nudged $nudged project-lead session(s), skipped $skipped waiting on events"
