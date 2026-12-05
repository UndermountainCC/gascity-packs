#!/usr/bin/env python3
"""Validate status inputs and maintain one deterministic executive brief."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import shlex
import string
import subprocess
import sys
import tempfile
from typing import NamedTuple


START = "<!-- executive-status:start -->"
END = "<!-- executive-status:end -->"
HEALTH_LABELS = {
    "on-track": "🟢 On track",
    "at-risk": "🟠 At risk",
    "blocked": "🔴 Blocked",
    "parked": "⚪ Parked",
}
REQUIRED_FIELDS = (
    "project",
    "owner",
    "updated",
    "health",
    "current",
    "next",
    "risk",
)
FIELD_LIMITS = {
    "project": 80,
    "owner": 80,
    "current": 240,
    "next": 240,
    "risk": 240,
}
DEFAULT_STALE_AFTER = dt.timedelta(hours=48)
DEFAULT_MAX_PUBLISH_LENGTH = 3500
MAX_INPUT_BYTES = 64 * 1024
PUBLISH_PLACEHOLDERS = frozenset({"body_file", "title"})
OKF_CONCEPT_TYPE = "ProjectStatus"
OKF_RESERVED_OWNERS = frozenset({"index", "log"})
OKF_LOG_INTRO = (
    "Creation and health-change entries are dated by the owner's input;\n"
    "deprecations and returns are dated by the sync that found them."
)
OKF_BUNDLE_DESCRIPTION = (
    "Current status of each portfolio project, one concept per project owner, "
    "rendered mechanically from the owners' executive-status inputs."
)
OKF_BRIEF_TYPE = "ProjectBrief"
OKF_RESERVED_RIGS = frozenset({"index"})
OKF_BRIEFS_DESCRIPTION = (
    " Owner-written project briefs are tracked by hash and owner acknowledgements, "
    "never by their text."
)
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_BRIEF_BYTES = 1024 * 1024
MAX_ACKS_BYTES = 4 * 1024 * 1024
ACKS_COLUMNS = (
    "fecha_utc",
    "rig",
    "mail_id",
    "cita_textual",
    "que_aprueba",
    "kind",
    "revisit_when",
)
ACK_KINDS = frozenset({"ok", "rejected"})
ACK_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "\\": "\\"}
MAX_REVISIT_WHEN = 240
PR_REF = re.compile(r"pr:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)")
PR_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?"
)
MAIL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}")
# Characters PyYAML's reader accepts unescaped, minus the ones it folds as line
# breaks inside a double-quoted scalar.
YAML_PRINTABLE = re.compile(
    "[\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)


class Status(NamedTuple):
    project: str
    owner: str
    updated: dt.datetime
    health: str
    current: str
    next_step: str
    risk: str


class SyncConfig(NamedTuple):
    input_dir: pathlib.Path
    output: pathlib.Path
    title: str
    sentinel: pathlib.Path
    audit_log: pathlib.Path
    publish_command: str
    stale_after: dt.timedelta
    max_publish_length: int
    publish_timeout: float
    expected_owners: set[str]
    kb_dir: pathlib.Path | None = None
    briefs: dict[str, pathlib.Path] | None = None
    acks_path: pathlib.Path | None = None


class Ack(NamedTuple):
    """One acknowledgement row, reduced to what a brief sidecar renders."""

    rig: str
    at: str
    kind: str
    via: str
    relayed_by: str
    revisit_when: str


class BriefSidecar(NamedTuple):
    """The fields of one briefs/<rig>.md sidecar that the sync reads back."""

    rig: str
    title: str
    sha256: str
    generated_at: str
    text: str


class ProjectConcept(NamedTuple):
    """The fields of one projects/<owner>.md concept that the sync reads back."""

    owner: str
    title: str
    health: str
    status: str
    generated_at: str
    text: str


def parse_fields(text: str) -> dict[str, str]:
    if START not in text or END not in text:
        raise ValueError("missing executive-status fence")
    block = text.split(START, 1)[1].split(END, 1)[0]
    fields: dict[str, str] = {}
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError("invalid field line without a colon")
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key in fields:
            raise ValueError(f"duplicate field: {key}")
        fields[key] = value
    return fields


def parse_updated(value: str) -> dt.datetime:
    try:
        updated = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("updated must be an ISO-8601 timestamp") from exc
    if updated.tzinfo is None:
        raise ValueError("updated must include a timezone")
    return updated


def validate_fields(fields: dict[str, str], path: pathlib.Path) -> dt.datetime:
    for field in REQUIRED_FIELDS:
        if not fields.get(field):
            raise ValueError(f"missing required field: {field}")
    unexpected = sorted(set(fields) - set(REQUIRED_FIELDS))
    if unexpected:
        raise ValueError(f"unexpected field(s): {', '.join(unexpected)}")
    if fields["health"] not in HEALTH_LABELS:
        raise ValueError("invalid health; use on-track, at-risk, blocked, or parked")
    for field, limit in FIELD_LIMITS.items():
        if len(fields[field]) > limit:
            raise ValueError(f"{field} exceeds {limit} characters")
    if path.stem != fields["owner"]:
        raise ValueError("owner must match filename")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", fields["owner"]):
        raise ValueError("owner contains unsupported characters")

    return parse_updated(fields["updated"])


def parse_status(text: str, path: pathlib.Path) -> Status:
    fields = parse_fields(text)
    updated = validate_fields(fields, path)

    return Status(
        project=fields["project"],
        owner=fields["owner"],
        updated=updated,
        health=fields["health"],
        current=fields["current"],
        next_step=fields["next"],
        risk=fields["risk"],
    )


def read_status_input(path: pathlib.Path) -> str:
    if path.is_symlink():
        raise ValueError("symbolic links are not allowed")
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError(f"input exceeds {MAX_INPUT_BYTES} bytes")
    return path.read_text(encoding="utf-8")


def load_statuses(input_dir: pathlib.Path) -> tuple[list[Status], list[str]]:
    if not input_dir.is_dir():
        return [], [f"{input_dir}: input directory does not exist"]
    statuses: list[Status] = []
    errors: list[str] = []
    seen_owners: set[str] = set()
    for path in sorted(input_dir.glob("*.md")):
        try:
            status = parse_status(read_status_input(path), path)
            if status.owner in seen_owners:
                raise ValueError(f"duplicate owner: {status.owner}")
            seen_owners.add(status.owner)
            statuses.append(status)
        except (OSError, ValueError) as exc:
            errors.append(f"{path.name}: {exc}")
    return statuses, errors


def is_stale(
    status: Status,
    now: dt.datetime,
    stale_after: dt.timedelta = DEFAULT_STALE_AFTER,
) -> bool:
    age = now.astimezone(dt.timezone.utc) - status.updated.astimezone(dt.timezone.utc)
    return age > stale_after


def display_health(
    status: Status,
    now: dt.datetime,
    stale_after: dt.timedelta = DEFAULT_STALE_AFTER,
) -> str:
    return (
        "⚪ Stale"
        if is_stale(status, now, stale_after)
        else HEALTH_LABELS[status.health]
    )


def markdown_text(value: str) -> str:
    return html.escape(value, quote=False).replace("\n", " ")


def markdown_cell(value: str) -> str:
    return markdown_text(value).replace("|", "\\|")


def stable_generated_at(statuses: list[Status]) -> str:
    return max(status.updated for status in statuses).isoformat(timespec="minutes")


def risks_to_watch(
    statuses: list[Status],
    now: dt.datetime,
    stale_after: dt.timedelta,
    *,
    include_stale: bool,
) -> list[Status]:
    return [
        status
        for status in statuses
        if status.risk.casefold() != "none"
        and (
            status.health in {"at-risk", "blocked"}
            or (include_stale and is_stale(status, now, stale_after))
        )
        and (include_stale or not is_stale(status, now, stale_after))
    ]


def brief_coverage_lines(
    reporting: int, missing: set[str], errors: list[str]
) -> list[str]:
    lines = [
        "",
        "## Reporting coverage",
        "",
        f"- {reporting} portfolio owners reporting.",
    ]
    if missing:
        lines.append("- Awaiting first update: " + ", ".join(sorted(missing)) + ".")
    if errors:
        lines.append(f"- {len(errors)} malformed input(s); see the sync audit log.")
    return lines


def render_brief(
    statuses: list[Status],
    now: dt.datetime,
    *,
    title: str,
    missing: set[str] | None = None,
    errors: list[str] | None = None,
    stale_after: dt.timedelta = DEFAULT_STALE_AFTER,
) -> str:
    missing = missing or set()
    errors = errors or []
    ordered = sorted(statuses, key=lambda item: item.project.casefold())
    lines = [
        "---",
        "tags: [executive-brief]",
        f"updated: {stable_generated_at(ordered)}",
        "---",
        "",
        f"# {markdown_text(title)}",
        "",
        "> One portfolio view of current focus, planned work, and material risk.",
        "",
        "## Portfolio",
        "",
        "| Project | Health | Current focus | Next |",
        "| --- | --- | --- | --- |",
    ]
    for status in ordered:
        lines.append(
            f"| {markdown_cell(status.project)} | "
            f"{display_health(status, now, stale_after)} | "
            f"{markdown_cell(status.current)} | "
            f"{markdown_cell(status.next_step)} |"
        )

    risks = risks_to_watch(ordered, now, stale_after, include_stale=True)
    lines.extend(["", "## Risks to watch", ""])
    if risks:
        lines.extend(
            f"- **{markdown_text(status.project)}:** {markdown_text(status.risk)}"
            for status in risks
        )
    else:
        lines.append("- No material risks reported.")

    lines.extend(brief_coverage_lines(len(ordered), missing, errors))
    lines.append("")
    return "\n".join(lines)


def shorten(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def health_counts(
    statuses: list[Status], now: dt.datetime, stale_after: dt.timedelta
) -> dict[str, int]:
    return {
        health: sum(
            not is_stale(status, now, stale_after) and status.health == health
            for status in statuses
        )
        for health in HEALTH_LABELS
    }


def summary_coverage_lines(missing: set[str], errors: list[str]) -> list[str]:
    if not missing and not errors:
        return []
    lines = ["", "Reporting coverage:"]
    if missing:
        lines.append(f"- {len(missing)} owner(s) have not reported.")
    if errors:
        lines.append(f"- {len(errors)} input(s) failed validation.")
    return lines


def render_publish_summary(
    statuses: list[Status],
    now: dt.datetime,
    *,
    title: str,
    missing: set[str] | None = None,
    errors: list[str] | None = None,
    stale_after: dt.timedelta = DEFAULT_STALE_AFTER,
    max_length: int = DEFAULT_MAX_PUBLISH_LENGTH,
) -> str:
    missing = missing or set()
    errors = errors or []
    ordered = sorted(statuses, key=lambda item: item.project.casefold())
    counts = health_counts(ordered, now, stale_after)
    stale_count = sum(is_stale(status, now, stale_after) for status in ordered)
    noun = "project" if len(ordered) == 1 else "projects"
    lines = [
        f"# {markdown_text(title)}",
        "",
        f"{len(ordered)} {noun} reporting: {counts['on-track']} on track, "
        f"{counts['at-risk']} at risk, {counts['blocked']} blocked, "
        f"{counts['parked']} parked, {stale_count} stale.",
        "",
    ]
    for status in ordered:
        icon = display_health(status, now, stale_after).split()[0]
        lines.append(
            f"- {icon} **{markdown_text(status.project)}** — "
            f"{markdown_text(shorten(status.current, 100))}"
        )
    risks = risks_to_watch(ordered, now, stale_after, include_stale=False)
    if risks:
        lines.extend(["", "Risks to watch:"])
        lines.extend(
            f"- **{markdown_text(status.project)}** — "
            f"{markdown_text(shorten(status.risk, 140))}"
            for status in risks[:4]
        )
    lines.extend(summary_coverage_lines(missing, errors))
    body = "\n".join(lines)
    return body if len(body) <= max_length else body[: max_length - 1].rstrip() + "…"


def write_if_changed(path: pathlib.Path, content: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == content:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
        encoding="utf-8",
    ) as handle:
        handle.write(content)
        temporary = pathlib.Path(handle.name)
    temporary.replace(path)
    return True


def yaml_quote(value: str) -> str:
    """Return a double-quoted scalar that YAML and JSON both parse to value."""
    parts = ['"']
    for char in value:
        if char in '"\\':
            parts.append("\\" + char)
        elif YAML_PRINTABLE.fullmatch(char):
            parts.append(char)
        else:
            parts.append(f"\\u{ord(char):04x}")
    parts.append('"')
    return "".join(parts)


def okf_inline(value: str) -> str:
    """Escape owner text for an OKF body.

    Owner prose must not create links (W115) or footnotes (W108) and must not
    open a heading, quote, list, code span, or code fence. Backslash escapes
    keep those characters visible as written; inline emphasis is left alone,
    as in the brief.
    """
    text = html.escape(value, quote=False).replace("\r", " ").replace("\n", " ")
    text = re.sub(r"([\\\[\]()^`])", r"\\\1", text)
    return re.sub(r"^([#>*+=~|-])", r"\\\1", text)


def okf_timestamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_concept(status: Status, *, deprecated: bool = False) -> str:
    owner = status.owner
    return "\n".join(
        [
            "---",
            f"type: {OKF_CONCEPT_TYPE}",
            f"title: {yaml_quote(status.project)}",
            f"description: {yaml_quote(status.current)}",
            "tags: [executive-status]",
            f"status: {'deprecated' if deprecated else 'stable'}",
            f"x-gc-health: {yaml_quote(status.health)}",
            "generated: { by: "
            + yaml_quote(f"agent:{owner}")
            + ", at: "
            + yaml_quote(okf_timestamp(status.updated))
            + " }",
            "sources:",
            "  - id: status-input",
            f"    resource: {yaml_quote(f'status-input:{owner}')}",
            f"    title: {yaml_quote(f'Executive-status input from {owner}')}",
            "---",
            "",
            "# Current",
            "",
            okf_inline(status.current),
            "",
            "# Next",
            "",
            okf_inline(status.next_step),
            "",
            "# Risk",
            "",
            okf_inline(status.risk),
            "",
        ]
    )


def frontmatter_value(text: str, key: str) -> str | None:
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        return None
    prefix = f"{key}: "
    for line in lines[1:]:
        if line == "---":
            return None
        if line.startswith(prefix):
            return line[len(prefix) :]
    return None


def read_concept(path: pathlib.Path) -> ProjectConcept:
    """Read back a concept this script wrote; refuse anything else."""
    if path.is_symlink():
        raise ValueError(f"{path}: symbolic links are not allowed in the bundle")
    text = path.read_text(encoding="utf-8")
    try:
        if frontmatter_value(text, "type") != OKF_CONCEPT_TYPE:
            raise ValueError("not a ProjectStatus concept")
        title = json.loads(frontmatter_value(text, "title") or "")
        health = json.loads(frontmatter_value(text, "x-gc-health") or "")
        status = frontmatter_value(text, "status") or ""
        generated = frontmatter_value(text, "generated") or ""
        match = re.search(r', at: "([^"]+)" \}$', generated)
        if not match or status not in {"stable", "deprecated"}:
            raise ValueError("missing status or generated.at")
    except ValueError as exc:
        raise ValueError(
            f"{path}: not a concept written by this script ({exc}); "
            "refusing to overwrite it"
        ) from exc
    return ProjectConcept(path.stem, title, health, status, match.group(1), text)


def deprecate_concept(concept: ProjectConcept) -> str:
    head, separator, body = concept.text.partition("\n---\n")
    head = head.replace("\nstatus: stable\n", "\nstatus: deprecated\n", 1)
    return head + separator + body


def index_entry(concept: ProjectConcept, target: str) -> str:
    detail = (
        "deprecated: status input removed"
        if concept.status == "deprecated"
        else concept.health
    )
    return (
        f"* [{okf_inline(concept.title)}]({target}) - {detail} "
        f"({concept.generated_at[:10]})"
    )


def brief_index_entry(sidecar: BriefSidecar, target: str) -> str:
    return (
        f"* [{okf_inline(sidecar.title)}]({target}) - owner-written, tracked by "
        f"hash and acknowledgements ({sidecar.generated_at[:10]})"
    )


def render_root_index(
    title: str,
    concepts: list[ProjectConcept],
    sidecars: list[BriefSidecar] | None = None,
) -> str:
    description = OKF_BUNDLE_DESCRIPTION + (OKF_BRIEFS_DESCRIPTION if sidecars else "")
    lines = [
        "---",
        'okf_version: "0.3"',
        f"title: {yaml_quote(title)}",
        f"description: {yaml_quote(description)}",
        "---",
        "",
        "# Projects",
        "",
        "Newest update first. Deprecated projects stay listed, marked as such.",
        "",
    ]
    lines.extend(
        index_entry(concept, f"projects/{concept.owner}.md") for concept in concepts
    )
    if sidecars:
        lines.extend(["", "# Briefs", "", "Newest owner edit first.", ""])
        lines.extend(
            brief_index_entry(sidecar, f"briefs/{sidecar.rig}.md")
            for sidecar in sidecars
        )
    lines.extend(
        [
            "",
            "# Folders",
            "",
            "* [projects](projects/) - one concept per project owner",
        ]
    )
    if sidecars:
        lines.append(
            "* [briefs](briefs/) - one sidecar concept per owner-written project brief"
        )
    lines.extend(["* [log](log.md) - history of the project statuses", ""])
    return "\n".join(lines)


def render_projects_index(concepts: list[ProjectConcept]) -> str:
    lines = ["# Projects", ""]
    lines.extend(index_entry(concept, f"{concept.owner}.md") for concept in concepts)
    lines.append("")
    return "\n".join(lines)


def log_link(concept: ProjectConcept) -> str:
    return f"[{okf_inline(concept.title)}](projects/{concept.owner}.md)"


def parse_log(text: str) -> tuple[list[str], dict[str, list[str]]]:
    header: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.rstrip("\n").split("\n"):
        if line.startswith("## "):
            heading = line[3:].strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", heading) or heading in sections:
                raise ValueError(
                    f"log.md has an unexpected heading {heading!r}; "
                    "refusing to rewrite it"
                )
            current = sections[heading] = []
        elif current is None:
            header.append(line)
        elif line.strip():
            current.append(line)
    return header, sections


def render_log(
    existing: str | None, title: str, entries: list[tuple[str, str]]
) -> str | None:
    """Insert (date, entry) pairs into log.md, newest date first."""
    if existing is not None and not entries:
        return None
    if existing is None:
        header = [f"# {okf_inline(title)} log", "", *OKF_LOG_INTRO.split("\n"), ""]
        sections: dict[str, list[str]] = {}
    else:
        header, sections = parse_log(existing)
    for date, entry in reversed(entries):
        sections.setdefault(date, []).insert(0, entry)
    lines = list(header)
    while lines and not lines[-1].strip():
        lines.pop()
    lines.append("")
    for date in sorted(sections, reverse=True):
        lines.extend([f"## {date}", *sections[date], ""])
    return "\n".join(lines)


def unescape_ack_field(value: str) -> str:
    """Undo the acks-file escapes: \\t, \\n, \\r and \\\\. Refuse any other."""
    parts: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "\\":
            parts.append(char)
            index += 1
            continue
        escaped = value[index + 1 : index + 2]
        if escaped not in ACK_ESCAPES:
            raise ValueError("unsupported backslash escape; use \\t, \\n, \\r or \\\\")
        parts.append(ACK_ESCAPES[escaped])
        index += 2
    return "".join(parts)


def parse_ack_reference(value: str) -> tuple[str, str]:
    """Return (via, relayed_by) for a mail_id value: a PR review or a relay."""
    match = PR_REF.fullmatch(value) or PR_URL.fullmatch(value)
    if match:
        return f"pr:{match.group(1)}#{match.group(2)}", ""
    if value.startswith("pr:") or "://" in value:
        raise ValueError(
            "mail_id is neither pr:<owner>/<repo>#<number> nor a GitHub pull URL"
        )
    if not MAIL_ID.fullmatch(value):
        raise ValueError("mail_id has unsupported characters or is longer than 80")
    return "", value


def parse_ack_row(fields: list[str]) -> Ack:
    if len(fields) == len(ACKS_COLUMNS) - 1:
        fields = [*fields, ""]  # an editor stripped the empty revisit_when
    if len(fields) != len(ACKS_COLUMNS):
        raise ValueError(
            f"expected {len(ACKS_COLUMNS)} tab-separated fields, found {len(fields)}"
        )
    row = dict(zip(ACKS_COLUMNS, fields))
    try:
        when = dt.datetime.fromisoformat(row["fecha_utc"])
    except ValueError as exc:
        raise ValueError("fecha_utc must be an ISO-8601 timestamp") from exc
    if when.tzinfo is None:
        raise ValueError("fecha_utc must include a timezone, for example Z")
    if not NAME_PATTERN.fullmatch(row["rig"]):
        raise ValueError("rig is empty or has unsupported characters")
    if row["kind"] not in ACK_KINDS:
        raise ValueError("kind must be ok or rejected")
    via, relayed_by = parse_ack_reference(row["mail_id"])
    for column in ("cita_textual", "que_aprueba"):
        if not unescape_ack_field(row[column]).strip():
            raise ValueError(f"{column} is empty")
    revisit_when = unescape_ack_field(row["revisit_when"]).strip()
    if len(revisit_when) > MAX_REVISIT_WHEN:
        raise ValueError(f"revisit_when exceeds {MAX_REVISIT_WHEN} characters")
    if any(not char.isprintable() for char in revisit_when):
        raise ValueError("revisit_when must be one line of printable text")
    return Ack(
        row["rig"], okf_timestamp(when), row["kind"], via, relayed_by, revisit_when
    )


def load_acks(
    path: pathlib.Path | None, rigs: set[str]
) -> tuple[dict[str, list[Ack]] | None, list[str]]:
    """Read the owner-acks TSV. Bad rows are reported and skipped, never fatal.

    Returns None instead of a mapping when the file as a whole cannot be used
    (missing, unreadable, too large, wrong header): the sidecars then keep the
    events they already show. Rows for rigs that are not configured are
    ignored. The quoted owner text (cita_textual) and the mayor's note
    (que_aprueba) are checked for presence and escaping only; they never leave
    this function.
    """
    if path is None:
        return {}, []
    try:
        if path.stat().st_size > MAX_ACKS_BYTES:
            return None, [
                f"{path.name}: exceeds {MAX_ACKS_BYTES} bytes; previous events kept"
            ]
        data = path.read_bytes()
    except OSError as exc:
        return None, [f"{path.name}: {exc.strerror or exc}; previous events kept"]
    acks: dict[str, set[Ack]] = {}
    errors: list[str] = []
    header_seen = False
    for number, raw_line in enumerate(data.split(b"\n"), 1):
        try:
            line = raw_line.decode("utf-8").removesuffix("\r")
        except UnicodeDecodeError:
            errors.append(f"{path.name} line {number}: not UTF-8; skipped")
            continue
        if not line.strip() or line.startswith("#"):
            continue
        if not header_seen:
            if tuple(line.split("\t")) != ACKS_COLUMNS:
                errors.append(
                    f"{path.name} line {number}: the header must be the columns "
                    f"{', '.join(ACKS_COLUMNS)}, tab-separated; previous events kept"
                )
                return None, errors
            header_seen = True
            continue
        try:
            ack = parse_ack_row(line.split("\t"))
        except ValueError as exc:
            errors.append(f"{path.name} line {number}: {exc}; skipped")
            continue
        if ack.rig in rigs:
            acks.setdefault(ack.rig, set()).add(ack)
    if not header_seen:
        return None, [f"{path.name}: no header row; previous events kept"]
    return {rig: sorted(rows) for rig, rows in acks.items()}, errors


def brief_body(data: bytes) -> bytes:
    """Return the brief after an optional frontmatter block.

    Hashing only the body lets the owner prepend frontmatter later (plan
    option B) without that counting as an edit of the brief.
    """
    lines = data.split(b"\n")
    if lines[0].rstrip(b"\r") == b"---":
        for index in range(1, len(lines)):
            if lines[index].rstrip(b"\r") == b"---":
                return b"\n".join(lines[index + 1 :])
    return data


def read_brief(path: pathlib.Path) -> tuple[str, str]:
    """Return (body sha256, last change) of a brief. The brief is only read."""
    info = path.stat()
    if not path.is_file():
        raise ValueError("not a regular file")
    if info.st_size > MAX_BRIEF_BYTES:
        raise ValueError(f"exceeds {MAX_BRIEF_BYTES} bytes")
    digest = hashlib.sha256(brief_body(path.read_bytes())).hexdigest()
    changed = dt.datetime.fromtimestamp(int(info.st_mtime), dt.timezone.utc)
    return digest, okf_timestamp(changed)


def ack_mapping(ack: Ack) -> str:
    """Render one acknowledgement as the reference's inline mapping."""
    parts = [f"by: {yaml_quote('human:owner')}", f"at: {yaml_quote(ack.at)}"]
    if ack.via:
        parts.append(f"x-gc-via: {yaml_quote(ack.via)}")
    else:
        parts.append(f"x-gc-relayed-by: {yaml_quote('mayor ' + ack.relayed_by)}")
    if ack.kind == "rejected" and ack.revisit_when:
        parts.append(f"x-gc-revisit-when: {yaml_quote(ack.revisit_when)}")
    return "{ " + ", ".join(parts) + " }"


def brief_title(rig: str) -> str:
    return f"Project brief: {rig}"


def ack_lines(acks: list[Ack]) -> list[str]:
    """Render verified, x-gc-rejected and x-gc-revisit-when frontmatter lines.

    verified is always a list, as OKF defines it. x-gc-rejected is the
    reference's single mapping when there is one rejection and a list of the
    same mappings when there are several.
    """
    approvals = list(dict.fromkeys(ack_mapping(a) for a in acks if a.kind == "ok"))
    rejections = list(
        dict.fromkeys(ack_mapping(a) for a in acks if a.kind == "rejected")
    )
    lines: list[str] = []
    if approvals:
        lines.append("verified:")
        lines.extend(f"  - {mapping}" for mapping in approvals)
    if len(rejections) == 1:
        lines.append(f"x-gc-rejected: {rejections[0]}")
    elif rejections:
        lines.append("x-gc-rejected:")
        lines.extend(f"  - {mapping}" for mapping in rejections)
    revisit = [a.revisit_when for a in acks if a.kind == "ok" and a.revisit_when]
    if revisit:
        lines.append(f"x-gc-revisit-when: {yaml_quote(revisit[-1])}")
    return lines


def previous_ack_lines(text: str) -> list[str]:
    """Return the acknowledgement lines of a sidecar this script wrote."""
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("x-gc-brief-"))
    end = next(i for i, line in enumerate(lines) if line == "sources:")
    return lines[start + 1 : end]


def render_brief_sidecar(
    rig: str, digest: str, generated_at: str, events: list[str]
) -> str:
    lines = [
        "---",
        f"type: {OKF_BRIEF_TYPE}",
        f"title: {yaml_quote(brief_title(rig))}",
        "description: "
        + yaml_quote(
            f"Hash and owner acknowledgements of the owner-written project brief "
            f"for {rig}; the brief's text stays outside this bundle."
        ),
        "tags: [project-brief]",
        "status: stable",
        "generated: { by: "
        + yaml_quote("human:owner")
        + ", at: "
        + yaml_quote(generated_at)
        + " }",
        f"x-gc-brief-sha256: {yaml_quote(digest)}",
        *events,
    ]
    lines.extend(
        [
            "sources:",
            "  - id: brief",
            f"    resource: {yaml_quote(f'brief:{rig}')}",
            f"    title: {yaml_quote(f'Owner-written project brief for {rig}')}",
            "---",
            "",
            "# Brief",
            "",
            f"The owner's project brief for {rig} stays outside this bundle, as "
            f"source `brief:{rig}`. This concept records the brief's hash and the "
            "owner's acknowledgements, never its text.",
            "",
        ]
    )
    return "\n".join(lines)


def ack_events(lines: list[str]) -> set[tuple[str, str]]:
    """Return the (key, inline mapping) pairs of acknowledgement lines."""
    events: set[tuple[str, str]] = set()
    key = ""
    for line in lines:
        if line.startswith("  - { "):
            events.add((key, line[4:]))
        elif not line.startswith(" "):
            key, _, value = line.partition(": ")
            key = key.rstrip(":")
            if value.startswith("{ "):
                events.add((key, value))
    return events


def read_brief_sidecar(path: pathlib.Path) -> BriefSidecar:
    """Read back a sidecar this script wrote; refuse anything else."""
    if path.is_symlink():
        raise ValueError(f"{path}: symbolic links are not allowed in the bundle")
    text = path.read_text(encoding="utf-8")
    try:
        if frontmatter_value(text, "type") != OKF_BRIEF_TYPE:
            raise ValueError("not a ProjectBrief sidecar")
        title = json.loads(frontmatter_value(text, "title") or "")
        digest = json.loads(frontmatter_value(text, "x-gc-brief-sha256") or "")
        generated = frontmatter_value(text, "generated") or ""
        match = re.search(r', at: "([^"]+)" \}$', generated)
        if not match or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("missing x-gc-brief-sha256 or generated.at")
        if "\nsources:\n" not in text.partition("\n---\n")[0]:
            raise ValueError("missing sources")
    except ValueError as exc:
        raise ValueError(
            f"{path}: not a sidecar written by this script ({exc}); "
            "refusing to overwrite it"
        ) from exc
    return BriefSidecar(path.stem, title, digest, match.group(1), text)


def ack_log_entry(ack: Ack, link: str) -> str:
    source = (
        f"in a PR review ({ack.via[3:]})"
        if ack.via
        else f"relayed by the mayor ({ack.relayed_by})"
    )
    if ack.kind == "ok":
        return f"* **Approval**: the owner acknowledged {link}, {source}."
    return f"* **Rejection**: the owner rejected an option in {link}, {source}."


def render_brief_sidecars(
    kb_dir: pathlib.Path,
    briefs: dict[str, pathlib.Path],
    acks: dict[str, list[Ack]] | None,
    now: dt.datetime,
    problems: list[str],
) -> tuple[dict[pathlib.Path, str], list[BriefSidecar], list[tuple[str, str]]]:
    """Render briefs/<rig>.md sidecars. Briefs are read, never written.

    acks is None when the acks file could not be used; each sidecar then keeps
    the acknowledgements it already shows. A brief that cannot be read is
    reported in problems and keeps its previous sidecar. Sidecars of rigs that
    are no longer configured are kept as they are.
    """
    folder = kb_dir / "briefs"
    previous: dict[str, BriefSidecar] = {}
    if folder.is_dir():
        for path in sorted(folder.glob("*.md")):
            if path.name != "index.md":
                previous[path.stem] = read_brief_sidecar(path)
    files: dict[pathlib.Path, str] = {}
    sidecars = dict(previous)
    entries: list[tuple[str, str]] = []
    for rig, brief_path in sorted(briefs.items()):
        try:
            digest, changed_at = read_brief(brief_path)
        except (OSError, ValueError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else exc
            problems.append(f"brief {rig}: {reason}; previous sidecar kept")
            continue
        before = previous.get(rig)
        if before is not None and before.sha256 == digest:
            generated_at = before.generated_at
        else:
            generated_at = changed_at
            if before is not None and generated_at <= before.generated_at:
                # The text changed but the file time did not move forward.
                generated_at = okf_timestamp(now)
        rig_acks = [] if acks is None else acks.get(rig, [])
        old_lines = previous_ack_lines(before.text) if before is not None else []
        events = old_lines if acks is None else ack_lines(rig_acks)
        text = render_brief_sidecar(rig, digest, generated_at, events)
        sidecar = BriefSidecar(rig, brief_title(rig), digest, generated_at, text)
        sidecars[rig] = sidecar
        files[folder / f"{rig}.md"] = text
        link = f"[{okf_inline(sidecar.title)}](briefs/{rig}.md)"
        if before is None:
            entries.append(
                (
                    generated_at[:10],
                    f"* **Creation**: {link} is tracked by hash; "
                    "its text stays outside this bundle.",
                )
            )
        elif before.sha256 != digest:
            entries.append(
                (
                    generated_at[:10],
                    f"* **Update**: the owner edited {link}; earlier "
                    "acknowledgements no longer cover it.",
                )
            )
        seen = ack_events(old_lines)
        for ack in rig_acks:
            key = "verified" if ack.kind == "ok" else "x-gc-rejected"
            event = (key, ack_mapping(ack))
            if event not in seen:
                seen.add(event)
                entries.append((ack.at[:10], ack_log_entry(ack, link)))
    ordered = sorted(
        sidecars.values(), key=lambda item: (item.generated_at, item.rig), reverse=True
    )
    if ordered:
        lines = ["# Briefs", ""]
        lines.extend(brief_index_entry(item, f"{item.rig}.md") for item in ordered)
        lines.append("")
        files[folder / "index.md"] = "\n".join(lines)
    return files, ordered, entries


def parse_briefs(raw: str) -> dict[str, pathlib.Path]:
    """Parse EXECUTIVE_STATUS_BRIEFS: rig=path entries split by commas or lines."""
    briefs: dict[str, pathlib.Path] = {}
    for entry in re.split(r"[,\n]", raw):
        entry = entry.strip()
        if not entry:
            continue
        rig, separator, path = entry.partition("=")
        rig, path = rig.strip(), path.strip()
        if not separator or not path:
            raise ValueError("EXECUTIVE_STATUS_BRIEFS entries must be rig=path")
        if not NAME_PATTERN.fullmatch(rig) or rig in OKF_RESERVED_RIGS:
            raise ValueError(f"EXECUTIVE_STATUS_BRIEFS has an invalid rig name {rig!r}")
        if rig in briefs:
            raise ValueError(f"EXECUTIVE_STATUS_BRIEFS repeats the rig {rig!r}")
        briefs[rig] = pathlib.Path(path)
    return briefs


def validate_kb_dir(
    kb_dir: pathlib.Path, input_dir: pathlib.Path, output: pathlib.Path
) -> None:
    """Keep the bundle apart from the inputs and the brief, which are not concepts."""
    kb = kb_dir.resolve()
    inputs = input_dir.resolve()
    if kb == inputs or inputs.is_relative_to(kb) or kb.is_relative_to(inputs):
        raise ValueError("EXECUTIVE_STATUS_KB_DIR must not overlap the input directory")
    if output.resolve().is_relative_to(kb):
        raise ValueError("EXECUTIVE_STATUS_KB_DIR must not contain the brief")


def render_bundle(
    kb_dir: pathlib.Path,
    statuses: list[Status],
    input_stems: set[str],
    now: dt.datetime,
    *,
    title: str,
    briefs: dict[str, pathlib.Path] | None = None,
    acks: dict[str, list[Ack]] | None = None,
    problems: list[str] | None = None,
) -> dict[pathlib.Path, str]:
    """Render every bundle file that differs from disk, without writing.

    Brief sidecars are rendered from briefs (rig -> path) and acks (None keeps
    each sidecar's previous acknowledgements); a brief that cannot be read is
    appended to problems instead of failing the bundle.
    """
    projects = kb_dir / "projects"
    reserved = sorted(OKF_RESERVED_OWNERS & {status.owner for status in statuses})
    if reserved:
        raise ValueError(f"owner name(s) reserved in the bundle: {', '.join(reserved)}")
    previous: dict[str, ProjectConcept] = {}
    if projects.is_dir():
        for path in sorted(projects.glob("*.md")):
            if path.name != "index.md":
                previous[path.stem] = read_concept(path)

    sync_date = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
    files: dict[pathlib.Path, str] = {}
    concepts: dict[str, ProjectConcept] = {}
    entries: list[tuple[str, str]] = []
    for status in sorted(statuses, key=lambda item: item.owner):
        text = render_concept(status)
        concept = ProjectConcept(
            status.owner,
            status.project,
            status.health,
            "stable",
            okf_timestamp(status.updated),
            text,
        )
        concepts[status.owner] = concept
        files[projects / f"{status.owner}.md"] = text
        date = concept.generated_at[:10]
        before = previous.get(status.owner)
        if before is None:
            entries.append(
                (
                    date,
                    f"* **Creation**: {log_link(concept)} started reporting, "
                    f"{status.health}.",
                )
            )
        elif before.status == "deprecated":
            entries.append(
                (
                    sync_date,
                    f"* **Update**: {log_link(concept)} is reporting again, "
                    f"{status.health}.",
                )
            )
        elif before.health != status.health:
            entries.append(
                (
                    date,
                    f"* **Update**: {log_link(concept)} health changed from "
                    f"{before.health} to {status.health}.",
                )
            )
    for owner, before in previous.items():
        if owner in concepts:
            continue
        if owner in input_stems or before.status == "deprecated":
            # A malformed input keeps its previous concept; a deprecated
            # concept is never deprecated twice.
            concepts[owner] = before
            continue
        concept = before._replace(status="deprecated", text=deprecate_concept(before))
        concepts[owner] = concept
        files[projects / f"{owner}.md"] = concept.text
        entries.append(
            (
                sync_date,
                f"* **Deprecation**: {log_link(concept)}: "
                "the owner's status input was removed.",
            )
        )

    brief_files, sidecars, brief_entries = render_brief_sidecars(
        kb_dir, briefs or {}, acks, now, problems if problems is not None else []
    )
    files.update(brief_files)
    entries.extend(brief_entries)

    ordered = sorted(
        concepts.values(),
        key=lambda item: (item.generated_at, item.owner),
        reverse=True,
    )
    files[kb_dir / "index.md"] = render_root_index(title, ordered, sidecars)
    files[projects / "index.md"] = render_projects_index(ordered)
    log_path = kb_dir / "log.md"
    try:
        existing_log: str | None = log_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing_log = None
    log_text = render_log(existing_log, title, entries)
    if log_text is not None:
        files[log_path] = log_text

    changed: dict[pathlib.Path, str] = {}
    for path, content in files.items():
        try:
            if path.read_text(encoding="utf-8") == content:
                continue
        except FileNotFoundError:
            pass
        changed[path] = content
    return changed


def sync_bundle(
    kb_dir: pathlib.Path,
    statuses: list[Status],
    input_stems: set[str],
    now: dt.datetime,
    *,
    title: str,
    briefs: dict[str, pathlib.Path] | None = None,
    acks: dict[str, list[Ack]] | None = None,
    problems: list[str] | None = None,
) -> int:
    changed = render_bundle(
        kb_dir,
        statuses,
        input_stems,
        now,
        title=title,
        briefs=briefs,
        acks=acks,
        problems=problems,
    )
    for path, content in changed.items():
        write_if_changed(path, content)
    return len(changed)


def build_publish_command(
    template: str, *, body_file: pathlib.Path, title: str
) -> list[str]:
    formatter = string.Formatter()
    fields = {
        field_name for _, field_name, _, _ in formatter.parse(template) if field_name
    }
    unsupported = fields - PUBLISH_PLACEHOLDERS
    if unsupported:
        names = ", ".join(sorted(unsupported))
        raise ValueError(f"unsupported publish placeholder(s): {names}")
    if "body_file" not in fields:
        raise ValueError("publish command requires {body_file}")
    values = {"body_file": str(body_file), "title": title}
    return [token.format_map(values) for token in shlex.split(template)]


def publish_summary(template: str, body: str, *, title: str, timeout: float) -> None:
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(body)
        body_path = pathlib.Path(handle.name)
    try:
        command = build_publish_command(template, body_file=body_path, title=title)
        subprocess.run(command, timeout=timeout, check=True)
    finally:
        body_path.unlink(missing_ok=True)


def expected_owners(raw: str) -> set[str]:
    return {owner.strip() for owner in raw.split(",") if owner.strip()}


def log(path: pathlib.Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{timestamp} {message}\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-publish", action="store_true")
    return parser.parse_args()


def load_config() -> SyncConfig:
    input_dir = pathlib.Path(
        os.environ.get("EXECUTIVE_STATUS_INPUT_DIR", "executive-status/inputs")
    )
    output = pathlib.Path(
        os.environ.get("EXECUTIVE_STATUS_OUTPUT", "executive-status/Executive Brief.md")
    )
    title = os.environ.get("EXECUTIVE_STATUS_TITLE", "Executive Status Brief").strip()
    if not title or len(title) > 120 or "\n" in title or "\r" in title:
        raise ValueError("EXECUTIVE_STATUS_TITLE must be one line of 1-120 characters")
    sentinel = pathlib.Path(
        os.environ.get(
            "EXECUTIVE_STATUS_SENTINEL", str(output.with_suffix(".summary.sha256"))
        )
    )
    audit_log = pathlib.Path(
        os.environ.get("EXECUTIVE_STATUS_LOG", str(output.with_suffix(".sync.log")))
    )
    publish_command = os.environ.get("EXECUTIVE_STATUS_PUBLISH_COMMAND", "")
    stale_after = dt.timedelta(
        hours=int(os.environ.get("EXECUTIVE_STATUS_STALE_HOURS", "48"))
    )
    max_length = int(
        os.environ.get(
            "EXECUTIVE_STATUS_MAX_PUBLISH_LENGTH",
            str(DEFAULT_MAX_PUBLISH_LENGTH),
        )
    )
    publish_timeout = float(os.environ.get("EXECUTIVE_STATUS_PUBLISH_TIMEOUT", "90"))
    raw_kb_dir = os.environ.get("EXECUTIVE_STATUS_KB_DIR", "").strip()
    kb_dir = pathlib.Path(raw_kb_dir) if raw_kb_dir else None
    if kb_dir is not None:
        validate_kb_dir(kb_dir, input_dir, output)
    briefs = parse_briefs(os.environ.get("EXECUTIVE_STATUS_BRIEFS", "")) or None
    raw_acks = os.environ.get("EXECUTIVE_STATUS_ACKS", "").strip()
    acks_path = pathlib.Path(raw_acks) if raw_acks else None
    if briefs is not None and kb_dir is None:
        raise ValueError("EXECUTIVE_STATUS_BRIEFS requires EXECUTIVE_STATUS_KB_DIR")
    if acks_path is not None and briefs is None:
        raise ValueError("EXECUTIVE_STATUS_ACKS requires EXECUTIVE_STATUS_BRIEFS")
    if kb_dir is not None:
        kb = kb_dir.resolve()
        for name, path in [*(briefs or {}).items(), ("acks file", acks_path)]:
            if path is not None and path.resolve().is_relative_to(kb):
                raise ValueError(
                    f"{name}: briefs and the acks file must be outside "
                    "EXECUTIVE_STATUS_KB_DIR"
                )
    if stale_after <= dt.timedelta(0):
        raise ValueError("EXECUTIVE_STATUS_STALE_HOURS must be positive")
    if max_length < 200:
        raise ValueError("EXECUTIVE_STATUS_MAX_PUBLISH_LENGTH must be at least 200")
    if publish_timeout <= 0:
        raise ValueError("EXECUTIVE_STATUS_PUBLISH_TIMEOUT must be positive")
    return SyncConfig(
        input_dir=input_dir,
        output=output,
        title=title,
        sentinel=sentinel,
        audit_log=audit_log,
        publish_command=publish_command,
        stale_after=stale_after,
        max_publish_length=max_length,
        publish_timeout=publish_timeout,
        expected_owners=expected_owners(
            os.environ.get("EXECUTIVE_STATUS_EXPECTED_OWNERS", "")
        ),
        kb_dir=kb_dir,
        briefs=briefs,
        acks_path=acks_path,
    )


def publish_if_changed(config: SyncConfig, summary: str, *, disabled: bool) -> bool:
    digest = hashlib.sha256(summary.encode("utf-8")).hexdigest()
    try:
        previous_digest = config.sentinel.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        previous_digest = ""
    if disabled or not config.publish_command or digest == previous_digest:
        return False
    publish_summary(
        config.publish_command,
        summary,
        title=config.title,
        timeout=config.publish_timeout,
    )
    write_if_changed(config.sentinel, digest)
    return True


def run_sync(args: argparse.Namespace, config: SyncConfig) -> int:
    statuses, errors = load_statuses(config.input_dir)
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
        log(config.audit_log, f"input_error={error}")
    if not statuses:
        raise ValueError("no valid executive status inputs; preserving existing brief")
    missing = config.expected_owners - {status.owner for status in statuses}
    now = dt.datetime.now().astimezone()
    brief = render_brief(
        statuses,
        now,
        title=config.title,
        missing=missing,
        errors=errors,
        stale_after=config.stale_after,
    )
    summary = render_publish_summary(
        statuses,
        now,
        title=config.title,
        missing=missing,
        errors=errors,
        stale_after=config.stale_after,
        max_length=config.max_publish_length,
    )
    input_stems = {path.stem for path in config.input_dir.glob("*.md")}
    acks, acks_errors = load_acks(config.acks_path, set(config.briefs or {}))
    for error in acks_errors:
        # Reported, never fatal: the acks file is append-only, so a bad row
        # would otherwise fail every later sync.
        print(f"WARNING: acks: {error}", file=sys.stderr)
        log(config.audit_log, f"acks_error={error}")
    problems: list[str] = []
    bundle_options = {"briefs": config.briefs, "acks": acks, "problems": problems}
    if args.dry_run:
        print(brief)
        print("\n--- Publish preview ---\n")
        print(summary)
        if config.kb_dir is not None:
            pending = render_bundle(
                config.kb_dir,
                statuses,
                input_stems,
                now,
                title=config.title,
                **bundle_options,
            )
            print("\n--- Knowledge bundle preview ---\n")
            for path in sorted(pending):
                print(f"would write {path.relative_to(config.kb_dir).as_posix()}")
            for problem in problems:
                print(f"ERROR: knowledge bundle: {problem}", file=sys.stderr)
        return 1 if errors or problems else 0

    changed = write_if_changed(config.output, brief)
    kb_event = ""
    kb_failed = False
    if config.kb_dir is not None:
        try:
            kb_changed = sync_bundle(
                config.kb_dir,
                statuses,
                input_stems,
                now,
                title=config.title,
                **bundle_options,
            )
            kb_event = f" kb_changed={kb_changed}"
            for problem in problems:
                kb_failed = True
                print(f"ERROR: knowledge bundle: {problem}", file=sys.stderr)
                log(config.audit_log, f"kb_error={problem}")
        except (OSError, ValueError) as exc:
            kb_failed = True
            kb_event = " kb_changed=error"
            print(f"ERROR: knowledge bundle: {exc}", file=sys.stderr)
            log(config.audit_log, f"kb_error={exc}")
    published = publish_if_changed(config, summary, disabled=args.no_publish)
    event = (
        f"reporting={len(statuses)} missing={len(missing)} errors={len(errors)} "
        f"brief_changed={str(changed).lower()} published={str(published).lower()}"
        f"{kb_event}"
        + (f" acks_errors={len(acks_errors)}" if config.acks_path is not None else "")
    )
    log(config.audit_log, event)
    print(event)
    return 1 if errors or kb_failed else 0


def main() -> int:
    args = parse_args()

    try:
        return run_sync(args, load_config())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
