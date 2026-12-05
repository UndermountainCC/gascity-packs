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

## Adapters

For a Gas City installation, a dispatch adapter can invoke `gc mail send` with
the `{agent}`, `{subject}`, and `{message}` arguments. A publishing adapter can
invoke any approved channel command that accepts a Markdown file path. Keep
platform-specific identifiers and credentials in the deployment environment,
not in this skill.
