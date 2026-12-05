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


def render_root_index(title: str, concepts: list[ProjectConcept]) -> str:
    lines = [
        "---",
        'okf_version: "0.3"',
        f"title: {yaml_quote(title)}",
        f"description: {yaml_quote(OKF_BUNDLE_DESCRIPTION)}",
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
    lines.extend(
        [
            "",
            "# Folders",
            "",
            "* [projects](projects/) - one concept per project owner",
            "* [log](log.md) - history of the project statuses",
            "",
        ]
    )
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
) -> dict[pathlib.Path, str]:
    """Render every bundle file that differs from disk, without writing."""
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

    ordered = sorted(
        concepts.values(),
        key=lambda item: (item.generated_at, item.owner),
        reverse=True,
    )
    files[kb_dir / "index.md"] = render_root_index(title, ordered)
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
) -> int:
    changed = render_bundle(kb_dir, statuses, input_stems, now, title=title)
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
    if args.dry_run:
        print(brief)
        print("\n--- Publish preview ---\n")
        print(summary)
        if config.kb_dir is not None:
            pending = render_bundle(
                config.kb_dir, statuses, input_stems, now, title=config.title
            )
            print("\n--- Knowledge bundle preview ---\n")
            for path in sorted(pending):
                print(f"would write {path.relative_to(config.kb_dir).as_posix()}")
        return 1 if errors else 0

    changed = write_if_changed(config.output, brief)
    kb_event = ""
    kb_failed = False
    if config.kb_dir is not None:
        try:
            kb_changed = sync_bundle(
                config.kb_dir, statuses, input_stems, now, title=config.title
            )
            kb_event = f" kb_changed={kb_changed}"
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
