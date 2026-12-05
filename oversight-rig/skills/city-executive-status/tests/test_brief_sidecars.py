#!/usr/bin/env python3
"""Tests for OKF brief sidecars and the owner-acks file (EXECUTIVE_STATUS_BRIEFS)."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_DIR = pathlib.Path(__file__).parents[1]
SCRIPT = SKILL_DIR / "scripts" / "executive_status_sync.py"
SPEC = importlib.util.spec_from_file_location("executive_status_sync_briefs", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
BRIEF_TEXT = "# Feedlot\n\nOWNER-ONLY-PROSE: the owner's words stay in the brief.\n"
QUOTE = "OWNER-QUOTE-MARKER"
HEADER = "\t".join(MODULE.ACKS_COLUMNS)
STATUS = (
    "<!-- executive-status:start -->\n"
    "project: Research\nowner: research-pl\nupdated: 2026-12-01T10:00:00Z\n"
    "health: on-track\ncurrent: Working.\nnext: More.\nrisk: none\n"
    "<!-- executive-status:end -->\n"
)


def epoch(value: str) -> float:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def row(
    when: str,
    mail_id: str,
    kind: str = "ok",
    *,
    rig: str = "feedlot",
    quote: str = QUOTE,
    about: str = "the brief",
    revisit: str = "",
) -> str:
    return "\t".join([when, rig, mail_id, quote, about, kind, revisit])


def fingerprint(path: pathlib.Path) -> tuple[int, str]:
    return path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(root: pathlib.Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class SidecarCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        (self.inputs / "research-pl.md").write_text(STATUS, encoding="utf-8")
        self.kb = self.root / "kb"
        self.brief = self.root / "rig" / "project-brief.md"
        self.brief.parent.mkdir()
        self.write_brief(BRIEF_TEXT, "2026-12-01T00:00:00Z")
        self.acks = self.root / "owner-acks.tsv"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_brief(self, text: str, mtime: str) -> None:
        self.brief.write_text(text, encoding="utf-8")
        os.utime(self.brief, (epoch(mtime), epoch(mtime)))

    def write_acks(self, *rows: str, header: str = HEADER) -> None:
        self.acks.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")

    def sync(self, now: dt.datetime = NOW) -> tuple[int, list[str], list[str]]:
        statuses, _ = MODULE.load_statuses(self.inputs)
        acks, acks_errors = MODULE.load_acks(
            self.acks if self.acks.exists() else None, {"feedlot"}
        )
        problems: list[str] = []
        changed = MODULE.sync_bundle(
            self.kb,
            statuses,
            {"research-pl"},
            now,
            title="Portfolio",
            briefs={"feedlot": self.brief},
            acks=acks,
            problems=problems,
        )
        self.validate(now)
        return changed, acks_errors, problems

    def run_validator(self, now: dt.datetime) -> str | None:
        validator = os.environ.get("OKF_VALIDATOR")
        if not validator:
            return None
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                validator,
                "--strict",
                str(self.kb),
                "--now",
                now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 errors, 0 warnings", result.stdout)
        return result.stdout

    def validate(self, now: dt.datetime) -> None:
        self.run_validator(now)

    def sidecar(self) -> str:
        return (self.kb / "briefs" / "feedlot.md").read_text(encoding="utf-8")

    def frontmatter(self, key: str) -> str | None:
        return MODULE.frontmatter_value(self.sidecar(), key)

    def log_entries(self) -> list[str]:
        text = (self.kb / "log.md").read_text(encoding="utf-8")
        return [line for line in text.splitlines() if line.startswith("* ")]

    def times(self) -> tuple[str, list[str]]:
        generated = re.search(r'at: "([^"]+)"', self.frontmatter("generated") or "")
        assert generated is not None
        verified = re.findall(
            r'^  - \{ by: "human:owner", at: "([^"]+)"',
            self.sidecar().partition("verified:\n")[2].partition("\nsources:")[0],
            re.MULTILINE,
        )
        return generated.group(1), verified


class SidecarRenderingTest(SidecarCase):
    def test_conventions_a_to_d_render_as_in_the_reference(self) -> None:
        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-relay1", revisit="the budget changes"),
            row("2026-12-03T09:30:00+00:00", "https://github.com/Org/repo/pull/12"),
            row("2026-12-03T10:00:00Z", "pr:Org/repo#13"),
            row("2026-12-03T11:00:00Z", "gcm-relay2", "rejected", revisit="Q2"),
        )

        changed, errors, problems = self.sync()

        self.assertEqual((errors, problems), ([], []))
        self.assertEqual(changed, 6)
        text = self.sidecar()
        self.assertIn("type: ProjectBrief\n", text)
        self.assertIn(
            'generated: { by: "human:owner", at: "2026-12-01T00:00:00Z" }', text
        )
        self.assertIn(
            "verified:\n"
            '  - { by: "human:owner", at: "2026-12-02T10:00:00Z", '
            'x-gc-relayed-by: "mayor gcm-relay1" }\n'
            '  - { by: "human:owner", at: "2026-12-03T09:30:00Z", '
            'x-gc-via: "pr:Org/repo#12" }\n'
            '  - { by: "human:owner", at: "2026-12-03T10:00:00Z", '
            'x-gc-via: "pr:Org/repo#13" }\n'
            'x-gc-rejected: { by: "human:owner", at: "2026-12-03T11:00:00Z", '
            'x-gc-relayed-by: "mayor gcm-relay2", x-gc-revisit-when: "Q2" }\n'
            'x-gc-revisit-when: "the budget changes"\n'
            "sources:\n",
            text,
        )
        digest = hashlib.sha256(BRIEF_TEXT.encode()).hexdigest()
        self.assertEqual(self.frontmatter("x-gc-brief-sha256"), f'"{digest}"')
        self.assertEqual(self.frontmatter("status"), "stable")

    def test_several_rejections_become_a_list_of_the_same_mappings(self) -> None:
        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-a", "rejected"),
            row("2026-12-02T11:00:00Z", "gcm-b", "rejected"),
        )

        self.sync()

        self.assertIn(
            "x-gc-rejected:\n"
            '  - { by: "human:owner", at: "2026-12-02T10:00:00Z", '
            'x-gc-relayed-by: "mayor gcm-a" }\n'
            '  - { by: "human:owner", at: "2026-12-02T11:00:00Z", '
            'x-gc-relayed-by: "mayor gcm-b" }\n',
            self.sidecar(),
        )
        self.assertNotIn("verified:", self.sidecar())

    def test_bundle_never_quotes_the_brief_or_the_owner_quote(self) -> None:
        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-a", about="ABOUT-MARKER"),
        )

        self.sync()

        for name, content in snapshot(self.kb).items():
            text = content.decode("utf-8")
            self.assertNotIn("OWNER-ONLY-PROSE", text, name)
            self.assertNotIn(QUOTE, text, name)
            self.assertNotIn("ABOUT-MARKER", text, name)

    def test_index_lists_the_brief_and_the_folder(self) -> None:
        self.sync()

        index = (self.kb / "index.md").read_text(encoding="utf-8")
        self.assertIn(
            "# Briefs\n\nNewest owner edit first.\n\n"
            "* [Project brief: feedlot](briefs/feedlot.md) - owner-written, "
            "tracked by hash and acknowledgements (2026-12-01)\n",
            index,
        )
        self.assertIn("* [briefs](briefs/) - ", index)
        self.assertEqual(
            (self.kb / "briefs" / "index.md").read_text(encoding="utf-8"),
            "# Briefs\n\n* [Project brief: feedlot](feedlot.md) - owner-written, "
            "tracked by hash and acknowledgements (2026-12-01)\n",
        )

    def test_no_acknowledgement_means_no_verified(self) -> None:
        self.sync()

        self.assertNotIn("verified", self.sidecar())
        self.assertNotIn("x-gc-rejected", self.sidecar())


class BriefReadOnlyTest(SidecarCase):
    def test_brief_and_acks_file_are_never_written(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"))
        before = (fingerprint(self.brief), fingerprint(self.acks))

        self.sync()
        self.sync()

        self.assertEqual((fingerprint(self.brief), fingerprint(self.acks)), before)

    def test_rerun_and_touch_write_nothing(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"))
        self.sync()
        os.utime(self.brief, (epoch("2026-12-04T00:00:00Z"),) * 2)

        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.times()[0], "2026-12-01T00:00:00Z")

    def test_prepended_frontmatter_is_not_an_edit(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"))
        self.sync()
        digest = self.frontmatter("x-gc-brief-sha256")

        self.write_brief("---\ntype: Brief\n---\n" + BRIEF_TEXT, "2026-12-04T00:00:00Z")

        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.frontmatter("x-gc-brief-sha256"), digest)


class EditAfterAckTest(SidecarCase):
    def test_edit_after_ack_reads_as_unverified_and_logs_one_update(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"))
        self.sync()
        generated, verified = self.times()
        self.assertGreaterEqual(max(verified), generated)

        self.write_brief(BRIEF_TEXT + "One more line.\n", "2026-12-04T08:00:00Z")
        self.sync()

        generated, verified = self.times()
        self.assertEqual(generated, "2026-12-04T08:00:00Z")
        self.assertTrue(all(at < generated for at in verified))
        updates = [entry for entry in self.log_entries() if "edited" in entry]
        self.assertEqual(len(updates), 1)
        output = self.run_validator(NOW)
        if output is not None:
            self.assertIn("I204", output)
        self.assertEqual(self.sync()[0], 0)

    def test_edit_with_an_old_file_time_is_dated_by_the_sync(self) -> None:
        self.sync()

        self.write_brief(BRIEF_TEXT + "Restored copy.\n", "2026-11-30T00:00:00Z")
        self.sync()

        self.assertEqual(self.times()[0], "2026-12-05T12:00:00Z")

    def test_new_ack_after_the_edit_verifies_again(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"))
        self.sync()
        self.write_brief(BRIEF_TEXT + "Edit.\n", "2026-12-04T08:00:00Z")
        self.sync()

        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-a"),
            row("2026-12-04T09:00:00Z", "pr:Org/repo#3"),
        )
        self.sync()

        generated, verified = self.times()
        self.assertGreaterEqual(max(verified), generated)
        approvals = [entry for entry in self.log_entries() if "Approval" in entry]
        self.assertEqual(len(approvals), 2)
        output = self.run_validator(NOW)
        if output is not None:
            self.assertNotIn("I204", output)


class AcksFileTest(SidecarCase):
    def test_malformed_rows_are_reported_and_skipped(self) -> None:
        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-a"),
            "not a row",
            row("yesterday", "gcm-b"),
            row("2026-12-02T10:00:00", "gcm-b"),
            row("2026-12-02T10:00:00Z", "gcm-b", "maybe"),
            row("2026-12-02T10:00:00Z", "pr:repo-without-owner#4"),
            row("2026-12-02T10:00:00Z", "https://example.com/pull/4"),
            row("2026-12-02T10:00:00Z", "gcm b"),
            row("2026-12-02T10:00:00Z", "gcm-b", quote=""),
            row("2026-12-02T10:00:00Z", "gcm-b", quote="bad \\x escape"),
            row("2026-12-02T10:00:00Z", "gcm-b", about=" "),
            row("2026-12-02T10:00:00Z", "gcm-b", revisit="x" * 241),
            row("2026-12-02T10:00:00Z", "gcm-b", revisit="two\\nlines"),
            row("2026-12-02T10:00:00Z", "gcm-b", rig="bad rig"),
            row("2026-12-03T10:00:00Z", "gcm-c"),
        )

        _, errors, problems = self.sync()

        self.assertEqual(problems, [])
        self.assertEqual(len(errors), 13, errors)
        self.assertTrue(all(error.endswith("; skipped") for error in errors))
        self.assertTrue(all(QUOTE not in error for error in errors))
        self.assertEqual(len(self.times()[1]), 2)

    def test_escapes_and_line_endings(self) -> None:
        self.assertEqual(
            MODULE.unescape_ack_field("a\\tb\\nc\\rd\\\\e"), "a\tb\nc\rd\\e"
        )
        self.acks.write_bytes(
            (
                HEADER
                + "\r\n# a comment\r\n\r\n"
                + row("2026-12-02T10:00:00Z", "gcm-a", quote='dijo:\\t\\"ok\\"')
                + "\r\n"
            ).encode()
        )
        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})
        self.assertEqual(len(errors), 1)  # \" is not a supported escape

        self.acks.write_bytes(
            (
                HEADER
                + "\r\n# a comment\r\n\r\n"
                + row("2026-12-02T10:00:00Z", "gcm-a", quote="dijo:\\t\\\\ok\\n")
                + "\r\n"
            ).encode()
        )
        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})
        self.assertEqual(errors, [])
        assert acks is not None
        self.assertEqual(len(acks["feedlot"]), 1)

    def test_row_without_trailing_empty_revisit_when_is_accepted(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a").rsplit("\t", 1)[0])

        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})

        self.assertEqual(errors, [])
        assert acks is not None
        self.assertEqual(acks["feedlot"][0].revisit_when, "")

    def test_rows_for_other_rigs_are_ignored_and_duplicates_collapse(self) -> None:
        self.write_acks(
            row("2026-12-02T10:00:00Z", "gcm-a", rig="other"),
            row("2026-12-02T10:00:00Z", "gcm-a"),
            row("2026-12-02T10:00:00Z", "gcm-a"),
        )

        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})

        self.assertEqual(errors, [])
        assert acks is not None
        self.assertEqual(list(acks), ["feedlot"])
        self.assertEqual(len(acks["feedlot"]), 1)

    def test_unusable_acks_file_keeps_previous_events_and_logs_each_once(self) -> None:
        rows = (
            row("2026-12-02T10:00:00Z", "gcm-a", revisit="later"),
            row("2026-12-02T11:00:00Z", "gcm-b", "rejected"),
        )
        self.write_acks(*rows)
        self.sync()
        good = self.sidecar()

        self.write_acks(*rows, header="date\trig")
        _, errors, _ = self.sync()
        self.assertEqual(len(errors), 1)
        self.assertIn("previous events kept", errors[0])
        self.assertEqual(self.sidecar(), good)

        self.acks.unlink()
        statuses, _ = MODULE.load_statuses(self.inputs)
        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})
        self.assertIsNone(acks)
        self.assertIn("previous events kept", errors[0])
        MODULE.sync_bundle(
            self.kb,
            statuses,
            {"research-pl"},
            NOW,
            title="Portfolio",
            briefs={"feedlot": self.brief},
            acks=acks,
        )
        self.assertEqual(self.sidecar(), good)

        self.write_acks(*rows)
        self.assertEqual(self.sync()[0], 0)
        kinds = [entry.split("**")[1] for entry in self.log_entries()]
        self.assertEqual(kinds.count("Approval"), 1)
        self.assertEqual(kinds.count("Rejection"), 1)

    def test_documented_example_rows_parse_one_per_kind(self) -> None:
        text = (SKILL_DIR / "references" / "configuration.md").read_text(
            encoding="utf-8"
        )
        blocks = re.findall(r"```tsv\n(.*?)```", text, re.DOTALL)
        self.assertEqual(len(blocks), 1)
        self.acks.write_text(blocks[0], encoding="utf-8")

        acks, errors = MODULE.load_acks(self.acks, {"feedlot"})

        self.assertEqual(errors, [])
        assert acks is not None
        rows = acks["feedlot"]
        self.assertEqual(
            sorted((ack.kind, bool(ack.via)) for ack in rows),
            [("ok", False), ("ok", True), ("rejected", False)],
        )
        self.assertTrue(any(ack.revisit_when for ack in rows))


class FailureTest(SidecarCase):
    def test_unreadable_brief_keeps_its_sidecar_and_is_reported(self) -> None:
        self.sync()
        before = snapshot(self.kb)
        self.brief.unlink()

        changed, _, problems = self.sync()

        self.assertEqual(changed, 0)
        self.assertEqual(snapshot(self.kb), before)
        self.assertEqual(len(problems), 1)
        self.assertIn("brief feedlot", problems[0])

    def test_foreign_sidecar_is_not_overwritten(self) -> None:
        foreign = self.kb / "briefs" / "feedlot.md"
        foreign.parent.mkdir(parents=True)
        foreign.write_text("---\ntype: Note\n---\n\nmine\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            self.sync()
        self.assertEqual(
            foreign.read_text(encoding="utf-8"), "---\ntype: Note\n---\n\nmine\n"
        )

    def test_unconfigured_rig_keeps_its_sidecar_listed(self) -> None:
        self.sync()
        sidecar = self.sidecar()
        statuses, _ = MODULE.load_statuses(self.inputs)

        changed = MODULE.sync_bundle(
            self.kb, statuses, {"research-pl"}, NOW, title="Portfolio"
        )

        self.assertEqual(changed, 0)
        self.assertEqual(self.sidecar(), sidecar)


class ConfigurationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.env = {
            "EXECUTIVE_STATUS_INPUT_DIR": str(self.root / "inputs"),
            "EXECUTIVE_STATUS_OUTPUT": str(self.root / "out" / "Brief.md"),
            "EXECUTIVE_STATUS_KB_DIR": str(self.root / "kb"),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def load(self, **extra: str) -> object:
        with mock.patch.dict(os.environ, {**self.env, **extra}, clear=True):
            return MODULE.load_config()

    def test_briefs_and_acks_are_off_by_default(self) -> None:
        config = self.load()

        self.assertIsNone(config.briefs)
        self.assertIsNone(config.acks_path)

    def test_parse_briefs(self) -> None:
        self.assertEqual(
            MODULE.parse_briefs(" a=/x/a.md, b.c=/y/b c.md\nd=rel.md "),
            {
                "a": pathlib.Path("/x/a.md"),
                "b.c": pathlib.Path("/y/b c.md"),
                "d": pathlib.Path("rel.md"),
            },
        )
        for raw in ("a", "a=", "index=/x", "bad rig=/x", "a=/x,a=/y"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                MODULE.parse_briefs(raw)

    def test_dependencies_and_placement_are_enforced(self) -> None:
        brief = str(self.root / "brief.md")
        cases = {
            "requires EXECUTIVE_STATUS_KB_DIR": {
                "EXECUTIVE_STATUS_KB_DIR": "",
                "EXECUTIVE_STATUS_BRIEFS": f"a={brief}",
            },
            "requires EXECUTIVE_STATUS_BRIEFS": {
                "EXECUTIVE_STATUS_ACKS": str(self.root / "acks.tsv"),
            },
            "outside EXECUTIVE_STATUS_KB_DIR": {
                "EXECUTIVE_STATUS_BRIEFS": f"a={self.root / 'kb' / 'b.md'}",
            },
        }
        for message, extra in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(
                ValueError, message
            ):
                self.load(**extra)
        with self.assertRaisesRegex(ValueError, "outside EXECUTIVE_STATUS_KB_DIR"):
            self.load(
                EXECUTIVE_STATUS_BRIEFS=f"a={brief}",
                EXECUTIVE_STATUS_ACKS=str(self.root / "kb" / "acks.tsv"),
            )


class EndToEndTest(SidecarCase):
    def run_script(self, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "EXECUTIVE_STATUS_INPUT_DIR": str(self.inputs),
            "EXECUTIVE_STATUS_OUTPUT": str(self.root / "out" / "Brief.md"),
            "EXECUTIVE_STATUS_KB_DIR": str(self.kb),
            **extra,
        }
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--no-publish"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_malformed_acks_row_is_logged_but_not_fatal(self) -> None:
        self.write_acks(row("2026-12-02T10:00:00Z", "gcm-a"), "broken")
        before = (fingerprint(self.brief), fingerprint(self.acks))

        result = self.run_script(
            EXECUTIVE_STATUS_BRIEFS=f"feedlot={self.brief}",
            EXECUTIVE_STATUS_ACKS=str(self.acks),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: acks:", result.stderr)
        self.assertIn("acks_errors=1", result.stdout)
        audit = (self.root / "out" / "Brief.sync.log").read_text(encoding="utf-8")
        self.assertIn("acks_error=owner-acks.tsv line 3:", audit)
        self.assertNotIn(QUOTE, audit)
        self.assertIn("verified:", self.sidecar())
        self.assertEqual((fingerprint(self.brief), fingerprint(self.acks)), before)

    def test_missing_brief_exits_nonzero_but_writes_the_rest(self) -> None:
        result = self.run_script(
            EXECUTIVE_STATUS_BRIEFS=f"feedlot={self.root / 'missing.md'}"
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: knowledge bundle: brief feedlot", result.stderr)
        self.assertTrue((self.kb / "projects" / "research-pl.md").is_file())
        self.assertFalse((self.kb / "briefs").exists())

    def test_without_briefs_the_bundle_and_audit_line_are_unchanged(self) -> None:
        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("acks_errors", result.stdout)
        self.assertFalse((self.kb / "briefs").exists())
        index = (self.kb / "index.md").read_text(encoding="utf-8")
        self.assertNotIn("Briefs", index)
        self.assertNotIn("briefs", index)

    def test_dry_run_previews_sidecars_without_writing(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--dry-run"],
            env={
                "PATH": os.environ.get("PATH", ""),
                "EXECUTIVE_STATUS_INPUT_DIR": str(self.inputs),
                "EXECUTIVE_STATUS_OUTPUT": str(self.root / "out" / "Brief.md"),
                "EXECUTIVE_STATUS_KB_DIR": str(self.kb),
                "EXECUTIVE_STATUS_BRIEFS": f"feedlot={self.brief}",
            },
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would write briefs/feedlot.md", result.stdout)
        self.assertFalse(self.kb.exists())


if __name__ == "__main__":
    unittest.main()
