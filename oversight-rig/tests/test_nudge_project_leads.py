from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import time

import pytest


PACK_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PACK_ROOT / "assets" / "scripts" / "nudge-project-leads.sh"


def session(
    session_id: str, template: str, state: str = "active", last_active: str = ""
) -> dict[str, object]:
    rig = template.split("/", 1)[0] if "/" in template else ""
    return {
        "id": session_id,
        "name": f"session-{session_id}",
        "template": template,
        "provider": "claude",
        "state": state,
        "rig": rig,
        "agent_name": template,
        "last_active": last_active,
        "attached": False,
        "closed": False,
    }


def session_list_payload(sessions: list[dict[str, object]]) -> dict[str, object]:
    # The shape `gc session list --json` emits: an object, not a bare array.
    return {
        "schema_version": 1,
        "ok": True,
        "filters": {},
        "sessions": sessions,
        "summary": {"total": len(sessions)},
    }


def iso_minutes_ago(minutes: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes * 60))


def wait(
    session_id: str, state: str = "pending", status: str = "open", wait_id: str = ""
) -> dict[str, object]:
    return {
        "id": wait_id or f"wait-{session_id}-{state}",
        "session_id": session_id,
        "session_name": f"session-{session_id}",
        "state": state,
        "kind": "deps",
        "dep_ids": ["xx-1"],
        "dep_mode": "all",
        "status": status,
        "created_at": iso_minutes_ago(30),
    }


def wait_list_payload(waits: list[dict[str, object]], city_path: str = "") -> dict[str, object]:
    # The shape `gc wait list --json` emits.
    return {"schema_version": "1", "ok": True, "city_path": city_path, "waits": waits}


# Stub gc: serves the payload for `session list --json` and records every
# `session nudge` as "<id>\t<delivery>\t<message>". It parses `session nudge`
# like the real CLI (`gc session nudge <id-or-alias> <message...> [--delivery
# mode]`) and rejects unknown flags and missing arguments, so a call the real
# gc would refuse fails here too. Ids in NUDGE_STUB_FAIL_IDS fail on stderr.
# `wait list --json` serves NUDGE_STUB_WAITS verbatim (any text, to test
# malformed output) or, with NUDGE_STUB_WAITS_FAIL set, fails like a gc that
# cannot reach its controller. NUDGE_STUB_SESSIONS_FAIL does the same for
# `session list`.
STUB_GC = """\
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1-} ${2-}" == "session list" ]]; then
  if [[ -n "${NUDGE_STUB_SESSIONS_FAIL-}" ]]; then
    echo "gc: controller unreachable" >&2
    exit 1
  fi
  cat "$NUDGE_STUB_PAYLOAD"
elif [[ "${1-} ${2-} ${3-}" == "wait list --json" ]]; then
  if [[ -n "${NUDGE_STUB_WAITS_FAIL-}" ]]; then
    echo "gc: controller unreachable" >&2
    exit 1
  fi
  cat "$NUDGE_STUB_WAITS"
elif [[ "${1-} ${2-}" == "session nudge" ]]; then
  shift 2
  delivery="wait-idle"
  args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --delivery)
        if [[ $# -lt 2 ]]; then
          echo "gc: flag needs an argument: --delivery" >&2
          exit 1
        fi
        delivery="$2"
        shift 2
        ;;
      --delivery=*)
        delivery="${1#--delivery=}"
        shift
        ;;
      -*)
        echo "gc: unknown flag: $1" >&2
        exit 1
        ;;
      *)
        args+=("$1")
        shift
        ;;
    esac
  done
  case "$delivery" in
    immediate | wait-idle | queue) ;;
    *)
      echo "gc: invalid delivery mode: $delivery" >&2
      exit 1
      ;;
  esac
  if [[ ${#args[@]} -lt 2 ]]; then
    echo "gc: requires at least 2 arg(s), only received ${#args[@]}" >&2
    exit 1
  fi
  if [[ " ${NUDGE_STUB_FAIL_IDS-} " == *" ${args[0]} "* ]]; then
    echo "gc: session ${args[0]} is not running" >&2
    exit 1
  fi
  printf '%s\t%s\t%s\n' "${args[0]}" "$delivery" "${args[*]:1}" >> "$NUDGE_STUB_LOG"
else
  echo "unexpected gc call: $*" >&2
  exit 2
fi
"""


def run_nudge(
    tmp_path: Path,
    payload: dict[str, object],
    fail_ids: tuple[str, ...] = (),
    waits: dict[str, object] | str | None = None,
    extra_env: dict[str, str] | None = None,
    state_dir: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[tuple[str, str, str]]]:
    if shutil.which("jq") is None:
        # A skip in CI would let the suite go green without exercising the
        # script, so only local runs may skip.
        if os.environ.get("CI"):
            pytest.fail("jq is required to run nudge-project-leads.sh and CI is set")
        pytest.skip("jq is required to run nudge-project-leads.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    payload_file = tmp_path / "sessions.json"
    payload_file.write_text(json.dumps(payload), encoding="utf-8")
    waits_file = tmp_path / "waits.json"
    if waits is None:
        waits = wait_list_payload([])
    waits_file.write_text(
        waits if isinstance(waits, str) else json.dumps(waits), encoding="utf-8"
    )
    nudge_log = tmp_path / "nudges.log"
    nudge_log.unlink(missing_ok=True)

    stub = bin_dir / "gc"
    stub.write_text(STUB_GC, encoding="utf-8")
    stub.chmod(0o755)

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GC_", "BEADS_", "PATROL_"))
    }
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["NUDGE_STUB_PAYLOAD"] = str(payload_file)
    env["NUDGE_STUB_WAITS"] = str(waits_file)
    env["NUDGE_STUB_LOG"] = str(nudge_log)
    env["NUDGE_STUB_FAIL_IDS"] = " ".join(fail_ids)
    env["PATROL_STATE_DIR"] = str(state_dir or tmp_path / "state")
    env.update(extra_env or {})

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    lines = nudge_log.read_text(encoding="utf-8").splitlines() if nudge_log.exists() else []
    nudges = [tuple(line.split("\t", 2)) for line in lines]
    return result, nudges


def record_tick(state_dir: Path, session_id: str, minutes_ago: float) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / session_id).write_text(f"{int(time.time() - minutes_ago * 60)}\n", encoding="utf-8")


def recorded_tick_age_seconds(state_dir: Path, session_id: str) -> float:
    return time.time() - int((state_dir / session_id).read_text(encoding="utf-8"))


def test_nudges_active_project_leads_with_and_without_rig_prefix(tmp_path: Path) -> None:
    payload = session_list_payload(
        [
            session("rig-lead", "rematu/oversight-rig.project-lead"),
            session("city-lead", "oversight-rig.project-lead"),
            session("sleeping-lead", "feedlot/oversight-rig.project-lead", state="asleep"),
            session("worker", "rematu/gc.implementation-worker"),
            session("lookalike", "rematu/not-oversight-rig.project-lead"),
        ]
    )

    result, nudges = run_nudge(tmp_path, payload)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert sorted(sid for sid, _, _ in nudges) == ["city-lead", "rig-lead"]
    for _, delivery, message in nudges:
        # queue, so a busy lead cannot hold the order past its timeout.
        assert delivery == "queue"
        assert message.startswith("Triage tick:")
    assert "nudged 2 project-lead session(s)" in result.stdout


def test_reports_when_no_project_lead_is_active(tmp_path: Path) -> None:
    payload = session_list_payload(
        [
            session("sleeping-lead", "rematu/oversight-rig.project-lead", state="asleep"),
            session("worker", "rematu/gc.implementation-worker"),
        ]
    )

    result, nudges = run_nudge(tmp_path, payload)

    assert result.returncode == 0, result.stderr
    assert nudges == []
    assert "no active project-lead sessions" in result.stdout


def test_reports_why_a_nudge_failed(tmp_path: Path) -> None:
    payload = session_list_payload(
        [
            session("rig-lead", "rematu/oversight-rig.project-lead"),
            session("gone-lead", "feedlot/oversight-rig.project-lead"),
        ]
    )

    result, nudges = run_nudge(tmp_path, payload, fail_ids=("gone-lead",))

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["rig-lead"]
    assert "nudge failed for gone-lead: gc: session gone-lead is not running" in result.stderr
    assert "nudged 1 project-lead session(s)" in result.stdout


# --- skip a lead that is already waiting on events -------------------------

LEAD = "rematu/oversight-rig.project-lead"


def test_open_wait_and_recent_activity_skips_the_tick(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=20)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(5))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert nudges == []
    assert "skipped busy-lead: 1 open wait(s), active 5m ago, last tick 20m ago" in result.stdout
    assert "nudged 0 project-lead session(s), skipped 1 waiting on events" in result.stdout
    # A skip is not a tick: the record keeps the old time, so the 60 min
    # fallback still counts from the last real tick.
    assert 19 * 60 < recorded_tick_age_seconds(state, "busy-lead") < 21 * 60


def test_open_wait_but_last_tick_over_max_gap_ticks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=61)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert recorded_tick_age_seconds(state, "busy-lead") < 60


def test_no_open_wait_ticks_even_when_recently_active(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "plain-lead", minutes_ago=5)
    payload = session_list_payload([session("plain-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload(
        [
            wait("other-lead"),
            # Waits that are no longer open do not count.
            wait("plain-lead", state="canceled", status="closed"),
            wait("plain-lead", state="delivered", status="closed"),
        ]
    )

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["plain-lead"]
    assert "nudged 1 project-lead session(s), skipped 0 waiting on events" in result.stdout


def test_ready_wait_counts_as_open(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=10)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(2))])
    waits = wait_list_payload([wait("busy-lead", state="ready")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert nudges == []


def test_open_wait_but_idle_longer_than_recent_window_ticks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "idle-lead", minutes_ago=20)
    payload = session_list_payload([session("idle-lead", LEAD, last_active=iso_minutes_ago(16))])
    waits = wait_list_payload([wait("idle-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["idle-lead"]


def test_gc_wait_list_error_ticks_every_lead(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=5)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])

    result, nudges = run_nudge(
        tmp_path, payload, extra_env={"NUDGE_STUB_WAITS_FAIL": "1"}
    )

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert "gc wait list failed" in result.stderr
    assert "gc: controller unreachable" in result.stderr


@pytest.mark.parametrize(
    "waits",
    [
        "not json at all",
        json.dumps({"ok": False, "error": {"code": "command_failed"}}),
        json.dumps({"ok": True, "waits": "nope"}),
    ],
    ids=["not-json", "ok-false", "waits-not-array"],
)
def test_malformed_wait_list_ticks_every_lead(tmp_path: Path, waits: str) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=5)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert "gc wait list failed or returned no usable waits" in result.stderr


@pytest.mark.parametrize("last_active", ["", "yesterday", "2999-01-01T00:00:00Z"])
def test_missing_bad_or_future_last_active_ticks(tmp_path: Path, last_active: str) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=5)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=last_active)])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]


def test_fractional_last_active_is_understood(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=5)
    stamp = iso_minutes_ago(2).replace("Z", ".123456789Z")
    payload = session_list_payload([session("busy-lead", LEAD, last_active=stamp)])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)

    assert result.returncode == 0, result.stderr
    assert nudges == []


def test_first_run_without_tick_record_ticks_and_records(tmp_path: Path) -> None:
    state = tmp_path / "state"
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits)
    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert recorded_tick_age_seconds(state, "busy-lead") < 60

    # The next patrol, with the lead still waiting and active, skips it.
    result, nudges = run_nudge(tmp_path, payload, waits=waits)
    assert result.returncode == 0, result.stderr
    assert nudges == []
    assert "skipped busy-lead" in result.stdout


def test_failed_nudge_is_not_recorded_as_a_tick(tmp_path: Path) -> None:
    state = tmp_path / "state"
    payload = session_list_payload([session("gone-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("gone-lead")])

    result, nudges = run_nudge(tmp_path, payload, fail_ids=("gone-lead",), waits=waits)

    assert result.returncode == 0, result.stderr
    assert nudges == []
    assert not (state / "gone-lead").exists()


def test_state_dir_defaults_under_the_city_path(tmp_path: Path) -> None:
    city = tmp_path / "city"
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("busy-lead")], city_path=str(city))

    result, nudges = run_nudge(
        tmp_path, payload, waits=waits, extra_env={"PATROL_STATE_DIR": ""}
    )

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert (city / ".gc" / "runtime" / "patrol-project-leads" / "busy-lead").is_file()


def test_unwritable_state_dir_ticks_and_says_so(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("", encoding="utf-8")
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits, state_dir=blocker / "state")

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]
    assert "cannot create tick record dir" in result.stderr


@pytest.mark.parametrize(
    "env",
    [
        {"PATROL_SKIP_RECENT_MIN": "fifteen"},
        {"PATROL_MAX_GAP_MIN": "-5"},
        {"PATROL_SKIP_RECENT_MIN": "0"},
        {"PATROL_MAX_GAP_MIN": "0"},
    ],
    ids=["recent-not-number", "gap-negative", "recent-zero", "gap-zero"],
)
def test_bad_or_zero_config_ticks(tmp_path: Path, env: dict[str, str]) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=5)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(1))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(tmp_path, payload, waits=waits, extra_env=env)

    assert result.returncode == 0, result.stderr
    assert [sid for sid, _, _ in nudges] == ["busy-lead"]


def test_configured_windows_are_honoured(tmp_path: Path) -> None:
    state = tmp_path / "state"
    record_tick(state, "busy-lead", minutes_ago=90)
    payload = session_list_payload([session("busy-lead", LEAD, last_active=iso_minutes_ago(25))])
    waits = wait_list_payload([wait("busy-lead")])

    result, nudges = run_nudge(
        tmp_path,
        payload,
        waits=waits,
        extra_env={"PATROL_SKIP_RECENT_MIN": "30", "PATROL_MAX_GAP_MIN": "120"},
    )

    assert result.returncode == 0, result.stderr
    assert nudges == []


def test_gc_session_list_error_fails_the_order(tmp_path: Path) -> None:
    # gc errors are never read as "no leads" (gcp-50c): the order run fails
    # loudly instead of reporting success while nudging nobody.
    payload = session_list_payload([session("busy-lead", LEAD)])

    result, nudges = run_nudge(
        tmp_path, payload, extra_env={"NUDGE_STUB_SESSIONS_FAIL": "1"}
    )

    assert result.returncode != 0
    assert nudges == []
    assert "no active project-lead sessions" not in result.stdout
    assert "gc: controller unreachable" in result.stderr
