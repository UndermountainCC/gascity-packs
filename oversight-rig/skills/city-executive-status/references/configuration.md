# Configuration

## Data flow

```text
scheduled request
  -> one model-authored Markdown input per owner
  -> structural validation
  -> deterministic portfolio brief in the vault
  -> optional content-hash-deduplicated publisher
```

The input files are the semantic boundary. The requester supplies the exact
schema; the aggregator never infers health or rewrites project meaning.

## Environment variables

| Variable | Used by | Default | Purpose |
| --- | --- | --- | --- |
| `EXECUTIVE_STATUS_INPUT_DIR` | both | `executive-status/inputs` | Owner input directory |
| `EXECUTIVE_STATUS_AGENTS_DIR` | requester | unset | Discover `*-pl/agent.toml` owners |
| `EXECUTIVE_STATUS_DISPATCH_COMMAND` | requester | unset | Shell-free command template containing `{agent}` and `{message}`; `{subject}` is optional |
| `EXECUTIVE_STATUS_SUBJECT` | requester | `DIRECTIVE: EXECUTIVE_STATUS` | Dispatch subject |
| `EXECUTIVE_STATUS_DISPATCH_TIMEOUT` | requester | `30` | Per-owner command timeout in seconds |
| `EXECUTIVE_STATUS_OUTPUT` | sync | `executive-status/Executive Brief.md` | Aggregate Markdown path, normally inside the vault |
| `EXECUTIVE_STATUS_TITLE` | sync | `Executive Status Brief` | Brief and publish-summary title |
| `EXECUTIVE_STATUS_EXPECTED_OWNERS` | sync | unset | Comma-separated owners used for coverage reporting |
| `EXECUTIVE_STATUS_STALE_HOURS` | sync | `48` | Age at which an input is shown as stale |
| `EXECUTIVE_STATUS_PUBLISH_COMMAND` | sync | unset | Shell-free command template requiring `{body_file}`; `{title}` is optional |
| `EXECUTIVE_STATUS_PUBLISH_TIMEOUT` | sync | `90` | Publisher timeout in seconds |
| `EXECUTIVE_STATUS_MAX_PUBLISH_LENGTH` | sync | `3500` | Maximum summary length |
| `EXECUTIVE_STATUS_SENTINEL` | sync | beside output | Last successfully published summary hash |
| `EXECUTIVE_STATUS_LOG` | sync | beside output | Append-only audit log |
| `EXECUTIVE_STATUS_KB_DIR` | sync | unset (off) | Optional OKF v0.3 project-status bundle directory; see below |
| `EXECUTIVE_STATUS_BRIEFS` | sync | unset (off) | `rig=path` entries for owner-written project briefs, tracked as bundle sidecars; needs `EXECUTIVE_STATUS_KB_DIR` |
| `EXECUTIVE_STATUS_ACKS` | sync | unset | Owner-acks TSV file that the sync reads for brief sidecars; needs `EXECUTIVE_STATUS_BRIEFS` |

Command templates are split with `shlex` and executed directly. Shell syntax,
pipes, redirects, substitutions, and environment expansion are intentionally not
evaluated. Use a small adapter executable when an integration needs them.

## Installation

1. Copy `assets/executive-status.env.example` outside the skill and set local
   paths and command adapters.
2. Create the configured input directory.
3. Create one input from `assets/status-input-template.md` per expected owner.
4. Run both scripts in dry-run mode.
5. Run the sync with `--no-publish` and inspect the generated Markdown in the
   vault.
6. Configure publishing only with explicit authorization for that destination.
7. Install the two scheduler examples, replace their placeholder script paths
   with the copied or provider-materialized skill directory, and adjust their
   cadence. Leave enough time between request and aggregation for agents to
   write their inputs.

## Input contract

Each input must have both fences and exactly these fields:

```text
project, owner, updated, health, current, next, risk
```

`owner` must match the filename. `updated` must be an ISO-8601 timestamp with a
timezone. Health is one of `on-track`, `at-risk`, `blocked`, or `parked`.
Project and owner are limited to 80 characters; current, next, and risk are
limited to 240 characters each.

Inputs must be regular Markdown files no larger than 64 KiB. Symbolic links are
rejected so an input directory cannot redirect the reader elsewhere. Raw HTML
characters are escaped before owner content enters the brief or publish summary.

Use `blocked` only when the project cannot make useful progress. Use `at-risk`
when progress continues but an outcome is threatened. Use `parked` for deliberate
inactivity. Keep internal work IDs, paths, branches, queue counts, and incident
mechanics out of the brief.

## Optional OKF project-status bundle

Set `EXECUTIVE_STATUS_KB_DIR` to also maintain an
Open Knowledge Format (OKF) v0.3
bundle. When it is unset nothing changes: the brief, publish summary, sentinel,
and audit line are byte-identical to a run without it, and no directory is
created.

The bundle must be its own directory. It may not be, contain, or sit inside the
input directory, and it may not contain the brief, because neither the inputs
nor the brief are OKF concepts. In a vault, use a sibling folder such as
`Executive-Status/KB/`.

```text
<kb>/index.md              okf_version "0.3"; projects, newest update first
<kb>/log.md                Creation, Update and Deprecation entries, newest date first
<kb>/projects/index.md     the same project list, without frontmatter
<kb>/projects/<owner>.md   one ProjectStatus concept per owner input
```

Each concept is rendered mechanically from one valid input:

- `type: ProjectStatus`; `title` is `project` and `description` is `current`,
  both as quoted YAML strings holding the owner's text unchanged.
- `status: stable`, or `deprecated` once the owner's input file is removed. A
  deprecated concept is kept and listed, never deleted. If the input returns,
  the concept becomes `stable` again.
- `x-gc-health` holds the owner's health. Health is not OKF `status`.
- `generated` is `{ by: "agent:<owner>", at: <input updated, in UTC> }`. The
  wall clock is never used, so a rerun on the same inputs writes nothing.
- `sources` names the input as `status-input:<owner>`. There is no
  `stale_after` (the brief already shows `Stale`) and no `verified`: inputs
  come from agents, and the script never records a human review.
- The body has `# Current`, `# Next` and `# Risk` sections holding the owner's
  text. Raw HTML is escaped as in the brief, and Markdown link, footnote, code
  and leading block syntax is backslash-escaped, so owner text cannot create
  links, footnotes, code or headings. Inline emphasis renders as in the brief.

`log.md` gains one entry per transition and nothing on a rerun:

- **Creation**: the first concept for an owner, dated by the input's `updated`.
- **Update**: the health changed, dated by `updated`; or a deprecated owner
  reports again, dated by the sync. Text edits with unchanged health are not
  logged.
- **Deprecation**: the owner's input file is gone, dated by the sync.

Every bundle file is rendered in memory first and then written atomically, and
only when it changed. With zero valid inputs the bundle is left untouched, as
the brief is. A malformed input leaves that owner's previous concept as it was;
it is not deprecated. The owner names `index` and `log` are refused. The
script refuses to overwrite a concept that it did not write, or a `log.md`
with a `##` heading that is not a date. A
bundle failure is reported and logged as `kb_error=...` and makes the sync exit
nonzero; the brief is still written and the publisher still runs.

Check a bundle with the OKF reference validator
(`open-knowledge-format` `skills/okf-generate/scripts/validate.py`, which needs
PyYAML); it is not bundled with this skill:

```bash
python3 -I validate.py --strict /path/to/kb
```

Expect 0 errors and 0 warnings. To include that check in the unit tests, set
`OKF_VALIDATOR=/path/to/validate.py` before running them.

## Optional brief sidecars and the owner-acks file

Set `EXECUTIVE_STATUS_BRIEFS` to also track owner-written project briefs in the
bundle. It is off by default and needs `EXECUTIVE_STATUS_KB_DIR`. When it is
unset, the bundle, the brief, the publish summary and the audit line are
exactly what they are without it.

```text
EXECUTIVE_STATUS_BRIEFS=feedlot=/path/to/rigs/feedlot/project-brief.md,other=/path/to/other/.gc/project-brief.md
EXECUTIVE_STATUS_ACKS=/path/to/runtime/owner-acks.tsv
```

Entries are `rig=path`, separated by commas or newlines, so a path cannot
contain a comma. A rig name uses letters, digits, `.`, `_` and `-`, and
`index` is reserved. Briefs and the acks file must be outside the bundle.

### What the sync writes

The sync never opens a brief or the acks file for writing; it only reads
them. For each configured rig it writes one sidecar concept,
`<kb>/briefs/<rig>.md`, plus `<kb>/briefs/index.md`, a `# Briefs` section in
the root index, and log entries:

- `type: ProjectBrief`, `status: stable`, and `generated` set to
  `{ by: "human:owner", at: <the brief's last change> }`. The last change is
  the file's modification time, taken when the brief's text changes. A brief
  whose text is unchanged keeps its earlier time, so touching the file does
  nothing. If the text changed but the file time did not move forward, the
  sync time is used.
- `x-gc-brief-sha256` is the sha256 of the brief's body: the bytes after an
  optional frontmatter block, or the whole file if it has none. Adding
  frontmatter later is therefore not an edit.
- `sources` names the brief as `brief:<rig>`. The body is one paragraph that
  points to that source. It never quotes the brief. From the acks file, only
  `fecha_utc`, `mail_id`, `kind` and, of the free-text columns, only
  `revisit_when` reach the bundle; `cita_textual` and `que_aprueba` never do.
- `verified`, `x-gc-rejected` and `x-gc-revisit-when` come from the acks file,
  as described below.

An owner edit after an acknowledgement moves `generated.at` past every
`verified.at`, so OKF consumers read the brief as unverified (validator info
`I204`) until the owner acknowledges it again. No extra logic is involved.

The log gains **Creation** when a sidecar first appears and **Update** when the
brief's text changes, both dated by the brief's last change. It also gains
**Approval** or **Rejection** once for each new acknowledgement, dated by its
`fecha_utc`.

A brief that cannot be read is reported as `kb_error=brief <rig>: ...`, keeps
its previous sidecar, and makes the sync exit nonzero; the rest of the bundle is
still written. A sidecar whose rig is removed from the variable is kept as it
is. The script refuses to overwrite a `briefs/` file that it did not write.

### Owner-acks file format

The mayor keeps this file; the sync only reads it. Every row is one owner
acknowledgement of one rig's project brief. The file is for brief
acknowledgements only: each `ok` row for a configured rig becomes a human
`verified` event on that rig's brief, whatever the row is about. Do not log
other owner OKs here.

- **Path:** any path outside the bundle, set with `EXECUTIVE_STATUS_ACKS`, for
  example `/path/to/runtime/owner-acks.tsv`. Keep the live path in deployment
  configuration, not in this skill.
- **Encoding:** UTF-8, one row per line, LF line endings (a trailing CR is
  tolerated). Blank lines and lines starting with `#` are ignored.
- **Append-only:** never edit or delete a row. To correct one, append a new
  row; the malformed row stays reported.
- **Header:** the first other line must be exactly these seven column names
  separated by single tabs:
  `fecha_utc`, `rig`, `mail_id`, `cita_textual`, `que_aprueba`, `kind`,
  `revisit_when`.

| Column | Required | Meaning |
| --- | --- | --- |
| `fecha_utc` | yes | When the owner acted (the OK, review or rejection), not when the row was written. ISO-8601 with a timezone, normally UTC with `Z`, such as `2026-12-05T19:20:00Z`. A late row with the time it was written would make an edit made after the OK look verified. |
| `rig` | yes | The rig whose brief is acknowledged, matching an `EXECUTIVE_STATUS_BRIEFS` name. Rows for other rigs are ignored. |
| `mail_id` | yes | Where the act happened. A mail or session id (letters, digits, `.`, `_`, `:`, `-`, at most 80) means the mayor relayed it: convention (b). `pr:<owner>/<repo>#<number>` or `https://github.com/<owner>/<repo>/pull/<number>` means the owner reviewed a PR: convention (a). `<repo>` always includes its owner. |
| `cita_textual` | yes | The owner's words, verbatim. Kept for the audit trail only; never copied into the bundle or the logs. |
| `que_aprueba` | yes | The mayor's short note of what was approved or rejected. Kept in this file only. |
| `kind` | yes | `ok` or `rejected`. Added for convention (c): a rejection is not a verification. |
| `revisit_when` | no | The owner's condition for reopening, one line of at most 240 characters. Added for convention (d), because OKF dates (`stale_after`) must not be invented. It may be left empty, and the trailing tab may be dropped. |

**Escaping.** Columns are separated by tabs, so a field cannot hold a raw tab or
newline. In `cita_textual`, `que_aprueba` and `revisit_when`, write `\t` for a
tab, `\n` for a newline, `\r` for a carriage return and `\\` for a backslash.
Escape the backslash first. Any other backslash sequence makes the row
malformed. `revisit_when` must still be a single line after unescaping.

**Example rows**, one per case: a relayed OK, a PR review with a revisit
condition, and a rejection. Columns are separated by single tab characters.

```tsv
fecha_utc	rig	mail_id	cita_textual	que_aprueba	kind	revisit_when
2026-12-05T19:20:00Z	feedlot	gcm-k71c8	dale, el brief va así\n(segunda línea)	brief scope: Alertmanager first	ok	
2026-12-05T19:40:00Z	feedlot	pr:UndermountainCC/feedlot#21	LGTM	brief section 2 as reviewed in the PR	ok	the owner decides how webhooks reach the city
2026-12-05T20:05:00Z	feedlot	gcm-l92ai	no, Python no	option: Python service instead of Go	rejected	a second language is needed for another pack
```

**How a row renders.** Each case uses the same inline mapping as the
reference bundle:

- `ok` relayed (b): a `verified` list entry
  `{ by: "human:owner", at: "<fecha_utc>", x-gc-relayed-by: "mayor <mail_id>" }`.
- `ok` PR review (a): a `verified` list entry
  `{ by: "human:owner", at: "<fecha_utc>", x-gc-via: "pr:<owner>/<repo>#<number>" }`.
  A PR URL is normalized to the `pr:` form.
- `rejected` (c): `x-gc-rejected`, with the same mapping and, if given,
  `x-gc-revisit-when` inside it. One rejection is a single mapping, as in the
  reference. Several become a list of such mappings, because a brief can have
  more than one rejected option.
- `revisit_when` on an `ok` row (d): the newest such condition becomes the
  top-level `x-gc-revisit-when`.

Identical rows count once. The script never writes `verified` from anything
but an `ok` row.

**Malformed rows are reported and skipped, never fatal.** Each one goes to
stderr and to the audit log as
`acks_error=<file> line <n>: <reason>; skipped`, with the owner's words left
out. The audit line also counts them as `acks_errors=<n>`. They do not change
the exit code: the file is append-only, so one bad row would otherwise fail
every later sync. If the file as a whole cannot be used (missing, unreadable,
larger than 4 MiB, or a wrong header), that is reported the same way and every
sidecar keeps the acknowledgements it already shows.

## Adapters

For a Gas City installation, a dispatch adapter can invoke `gc mail send` with
the `{agent}`, `{subject}`, and `{message}` arguments. A publishing adapter can
invoke any approved channel command that accepts a Markdown file path. Keep
platform-specific identifiers and credentials in the deployment environment,
not in this skill.
