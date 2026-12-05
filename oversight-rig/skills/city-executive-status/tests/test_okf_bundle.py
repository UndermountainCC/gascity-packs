#!/usr/bin/env python3
"""Tests for the opt-in OKF v0.3 project-status bundle (EXECUTIVE_STATUS_KB_DIR)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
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
SPEC = importlib.util.spec_from_file_location("executive_status_sync_okf", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)")
FOOTNOTE = re.compile(r"\[\^([^\]\s]+)\]")
# Every field carries a colon, quotes, a link, a footnote and a pipe.
HOSTILE = {
    "project": 'Research: "alpha" [x](y) [^n] | no',
    "current": '# 123: "q" [link](../escape.md) [^fn] `code` \\ | pipe',
    "next_step": '```fence: "q" [x](next.md) [^n] | > quote',
    "risk": '[^risk]: "q" [r](risk.md) | no',
}


def status_text(
    *,
    project: str = "Research",
    owner: str = "research-pl",
    updated: str = "2026-12-01T10:00:00-04:00",
    health: str = "on-track",
    current: str = "Validating the new evaluation path.",
    next_step: str = "Run the larger comparison.",
    risk: str = "none",
) -> str:
    return (
        "---\ntags: [executive-status-input]\n---\n"
        "<!-- executive-status:start -->\n"
        f"project: {project}\nowner: {owner}\nupdated: {updated}\n"
        f"health: {health}\ncurrent: {current}\nnext: {next_step}\nrisk: {risk}\n"
        "<!-- executive-status:end -->\n"
    )


def snapshot(root: pathlib.Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class BundleCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.kb = self.root / "kb"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_input(self, **fields: str) -> pathlib.Path:
        owner = fields.get("owner", "research-pl")
        path = self.inputs / f"{owner}.md"
        path.write_text(status_text(**fields), encoding="utf-8")
        return path

    def sync(self, now: dt.datetime = NOW) -> int:
        statuses, _ = MODULE.load_statuses(self.inputs)
        stems = {path.stem for path in self.inputs.glob("*.md")}
        changed = MODULE.sync_bundle(self.kb, statuses, stems, now, title="Portfolio")
        self.validate(now)
        return changed

    def validate(self, now: dt.datetime) -> None:
        """Run the OKF reference validator with --strict when OKF_VALIDATOR is set."""
        validator = os.environ.get("OKF_VALIDATOR")
        if not validator:
            return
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

    def read(self, name: str) -> str:
        return (self.kb / name).read_text(encoding="utf-8")

    def frontmatter(self, name: str, key: str) -> str:
        value = MODULE.frontmatter_value(self.read(name), key)
        assert value is not None
        return value

    def log_entries(self) -> list[str]:
        return [
            line for line in self.read("log.md").splitlines() if line.startswith("* ")
        ]


class RenderBundleTest(BundleCase):
    def test_first_sync_writes_index_log_and_one_concept_per_owner(self) -> None:
        self.write_input()
        self.write_input(
            owner="platform-pl",
            project="Platform",
            health="at-risk",
            updated="2026-12-02T09:00:00Z",
            risk="Capacity is short.",
        )

        self.assertEqual(self.sync(), 5)

        self.assertEqual(
            sorted(snapshot(self.kb)),
            [
                "index.md",
                "log.md",
                "projects/index.md",
                "projects/platform-pl.md",
                "projects/research-pl.md",
            ],
        )
        concept = self.read("projects/research-pl.md")
        self.assertTrue(concept.startswith("---\ntype: ProjectStatus\n"))
        self.assertIn('\ntitle: "Research"\n', concept)
        self.assertIn('\ndescription: "Validating the new evaluation path."\n', concept)
        self.assertIn("\ntags: [executive-status]\nstatus: stable\n", concept)
        self.assertIn('\nx-gc-health: "on-track"\n', concept)
        self.assertIn(
            '\ngenerated: { by: "agent:research-pl", at: "2026-12-01T14:00:00Z" }\n',
            concept,
        )
        self.assertIn('    resource: "status-input:research-pl"\n', concept)
        self.assertNotIn("verified", concept)
        self.assertNotIn("stale_after", concept)
        self.assertIn("# Current\n\nValidating the new evaluation path.\n", concept)
        self.assertIn("# Next\n\nRun the larger comparison.\n", concept)
        self.assertIn("# Risk\n\nnone\n", concept)

        index = self.read("index.md")
        self.assertTrue(
            index.startswith('---\nokf_version: "0.3"\ntitle: "Portfolio"\n')
        )
        self.assertLess(index.index("platform-pl.md"), index.index("research-pl.md"))
        self.assertFalse(self.read("projects/index.md").startswith("---"))
        self.assertFalse(self.read("log.md").startswith("---"))
        self.assertEqual(
            self.log_entries(),
            [
                "* **Creation**: [Platform](projects/platform-pl.md) started reporting, at-risk.",
                "* **Creation**: [Research](projects/research-pl.md) started reporting, on-track.",
            ],
        )
        self.assertIn("## 2026-12-02", self.read("log.md"))

    def test_rerun_on_same_inputs_writes_nothing(self) -> None:
        self.write_input()
        self.sync()
        before = snapshot(self.kb)
        mtimes = {path: path.stat().st_mtime_ns for path in self.kb.rglob("*.md")}

        self.assertEqual(self.sync(), 0)

        self.assertEqual(snapshot(self.kb), before)
        self.assertEqual(
            {path: path.stat().st_mtime_ns for path in self.kb.rglob("*.md")}, mtimes
        )

    def test_hostile_owner_text_is_verbatim_and_cannot_link_or_footnote(self) -> None:
        self.write_input(**HOSTILE)
        self.write_input(
            owner="platform-pl",
            project="no",
            current="123",
            next_step="null",
            risk="true",
        )

        self.sync()

        concept = self.read("projects/research-pl.md")
        self.assertEqual(
            json.loads(self.frontmatter("projects/research-pl.md", "title")),
            HOSTILE["project"],
        )
        self.assertEqual(
            json.loads(self.frontmatter("projects/research-pl.md", "description")),
            HOSTILE["current"],
        )
        self.assertEqual(
            json.loads(self.frontmatter("projects/platform-pl.md", "title")), "no"
        )
        self.assertIn(
            '\n\\# 123: "q" \\[link\\]\\(../escape.md\\) \\[\\^fn\\] \\`code\\` '
            "\\\\ | pipe\n",
            concept,
        )
        self.assertIn(
            '\n\\`\\`\\`fence: "q" \\[x\\]\\(next.md\\) \\[\\^n\\] | &gt; quote\n',
            concept,
        )
        self.assertIn('\n\\[\\^risk\\]: "q" \\[r\\]\\(risk.md\\) | no\n', concept)
        for name in (
            "index.md",
            "log.md",
            "projects/index.md",
            "projects/research-pl.md",
        ):
            body = self.read(name).split("\n---\n", 1)[-1]
            targets = {target for target in LINK.findall(body)}
            self.assertLessEqual(
                targets,
                {
                    "projects/research-pl.md",
                    "projects/platform-pl.md",
                    "research-pl.md",
                    "platform-pl.md",
                    "projects/",
                    "log.md",
                },
                name,
            )
            self.assertEqual(FOOTNOTE.findall(body), [], name)
        self.assertIn(
            '[Research: "alpha" \\[x\\]\\(y\\) \\[\\^n\\] | no](projects/research-pl.md)',
            self.read("index.md"),
        )

    def test_yaml_quote_round_trips_control_and_line_break_characters(self) -> None:
        for value in (
            'a "b" \\ c',
            "no",
            "123",
            "tab\there",
            "bell\x07",
            "nel\x85",
            "ls ps ",
            "del\x7f",
            "emoji \U0001f7e2",
            "ﬀ￾",
        ):
            quoted = MODULE.yaml_quote(value)
            self.assertEqual(json.loads(quoted), value)
            self.assertNotRegex(quoted, "[\x00-\x1f\x7f-\x9f  ￾]")

    def test_zero_valid_inputs_leave_the_bundle_untouched(self) -> None:
        self.write_input()
        self.sync()
        before = snapshot(self.kb)
        (self.inputs / "research-pl.md").write_text("not a status\n", encoding="utf-8")
        environment = {
            **os.environ,
            "EXECUTIVE_STATUS_INPUT_DIR": str(self.inputs),
            "EXECUTIVE_STATUS_OUTPUT": str(self.root / "vault" / "Brief.md"),
            "EXECUTIVE_STATUS_KB_DIR": str(self.kb),
        }

        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--no-publish"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("no valid executive status inputs", result.stderr)
        self.assertEqual(snapshot(self.kb), before)

    def test_reserved_owner_names_fail_before_any_write(self) -> None:
        for owner in ("index", "log"):
            with self.subTest(owner=owner):
                self.write_input(owner=owner)
                with self.assertRaisesRegex(ValueError, "reserved"):
                    self.sync()
                self.assertEqual(snapshot(self.kb), {})
                (self.inputs / f"{owner}.md").unlink()

    def test_foreign_concept_file_is_not_overwritten(self) -> None:
        self.write_input()
        foreign = self.kb / "projects" / "research-pl.md"
        foreign.parent.mkdir(parents=True)
        foreign.write_text("---\ntype: Note\n---\nhand written\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            self.sync()
        self.assertEqual(
            foreign.read_text(encoding="utf-8"), "---\ntype: Note\n---\nhand written\n"
        )
        self.assertFalse((self.kb / "index.md").exists())


class LogAndDeprecationTest(BundleCase):
    def test_health_change_logs_one_update_and_content_edit_logs_none(self) -> None:
        self.write_input()
        self.sync()
        self.write_input(
            current="Different words, same health.", updated="2026-12-02T10:00:00Z"
        )
        self.assertGreater(self.sync(), 0)
        self.assertEqual(len(self.log_entries()), 1)

        self.write_input(health="blocked", updated="2026-12-03T10:00:00Z")
        self.sync()
        self.sync()

        self.assertEqual(
            self.log_entries(),
            [
                "* **Update**: [Research](projects/research-pl.md) health changed "
                "from on-track to blocked.",
                "* **Creation**: [Research](projects/research-pl.md) started reporting, "
                "on-track.",
            ],
        )
        self.assertEqual(
            self.frontmatter("projects/research-pl.md", "x-gc-health"), '"blocked"'
        )

    def test_removed_input_deprecates_once_and_keeps_the_concept_listed(self) -> None:
        self.write_input()
        self.write_input(owner="platform-pl", project="Platform")
        self.sync()
        stable = self.read("projects/platform-pl.md")
        (self.inputs / "platform-pl.md").unlink()

        self.sync()
        self.assertEqual(self.sync(NOW + dt.timedelta(days=3)), 0)

        deprecated = self.read("projects/platform-pl.md")
        self.assertEqual(
            deprecated,
            stable.replace("\nstatus: stable\n", "\nstatus: deprecated\n", 1),
        )
        self.assertEqual(
            self.log_entries()[0],
            "* **Deprecation**: [Platform](projects/platform-pl.md): "
            "the owner's status input was removed.",
        )
        self.assertEqual(sum("Deprecation" in line for line in self.log_entries()), 1)
        self.assertIn("## 2026-12-05", self.read("log.md"))
        self.assertIn(
            "[Platform](projects/platform-pl.md) - deprecated: status input " "removed",
            self.read("index.md"),
        )

    def test_returning_input_is_logged_once_and_becomes_stable(self) -> None:
        self.write_input()
        self.sync()
        path = self.inputs / "research-pl.md"
        path.unlink()
        self.sync()
        self.write_input(updated="2026-12-06T10:00:00Z")

        self.sync(NOW + dt.timedelta(days=2))
        self.sync(NOW + dt.timedelta(days=2))

        self.assertEqual(
            self.frontmatter("projects/research-pl.md", "status"), "stable"
        )
        self.assertEqual(
            self.log_entries()[0],
            "* **Update**: [Research](projects/research-pl.md) is reporting "
            "again, on-track.",
        )
        self.assertEqual(len(self.log_entries()), 3)
        self.assertEqual(self.read("log.md").split("## ", 2)[1][:10], "2026-12-07")

    def test_malformed_input_keeps_previous_concept_without_logging(self) -> None:
        self.write_input()
        self.write_input(owner="platform-pl", project="Platform")
        self.sync()
        before = self.read("projects/platform-pl.md")
        log_before = self.read("log.md")
        (self.inputs / "platform-pl.md").write_text(
            status_text(owner="platform-pl", health="great"), encoding="utf-8"
        )

        self.sync()

        self.assertEqual(self.read("projects/platform-pl.md"), before)
        self.assertEqual(self.read("log.md"), log_before)
        self.assertIn("projects/platform-pl.md", self.read("index.md"))
        self.assertIn("platform-pl.md", self.read("projects/index.md"))

    def test_late_entries_are_inserted_newest_date_first(self) -> None:
        self.write_input(updated="2026-12-03T10:00:00Z")
        self.sync()
        (self.inputs / "research-pl.md").unlink()
        self.write_input(
            owner="platform-pl", project="Platform", updated="2026-12-04T10:00:00Z"
        )
        self.sync()
        self.write_input(owner="ops-pl", project="Ops", updated="2026-11-30T10:00:00Z")

        self.sync()

        dates = [
            line[3:]
            for line in self.read("log.md").splitlines()
            if line.startswith("## ")
        ]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertEqual(
            dates, ["2026-12-05", "2026-12-04", "2026-12-03", "2026-11-30"]
        )

    def test_log_with_unexpected_heading_is_not_rewritten(self) -> None:
        self.write_input()
        self.sync()
        log_path = self.kb / "log.md"
        log_path.write_text(
            log_path.read_text(encoding="utf-8") + "## Notes\n", encoding="utf-8"
        )
        self.write_input(health="parked", updated="2026-12-02T10:00:00Z")

        with self.assertRaisesRegex(ValueError, "unexpected heading"):
            self.sync()
        self.assertEqual(
            self.frontmatter("projects/research-pl.md", "x-gc-health"), '"on-track"'
        )


class ConfigurationTest(unittest.TestCase):
    def environment(self, root: pathlib.Path, **extra: str) -> dict[str, str]:
        return {
            "EXECUTIVE_STATUS_INPUT_DIR": str(root / "inputs"),
            "EXECUTIVE_STATUS_OUTPUT": str(root / "vault" / "Brief.md"),
            **extra,
        }

    def test_kb_dir_is_off_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            with mock.patch.dict(os.environ, self.environment(root), clear=True):
                self.assertIsNone(MODULE.load_config().kb_dir)

    def test_kb_dir_must_not_overlap_inputs_or_contain_the_brief(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            for kb, message in (
                (root / "inputs", "input directory"),
                (root / "inputs" / "kb", "input directory"),
                (root, "input directory"),
                (root / "vault", "contain the brief"),
            ):
                with self.subTest(kb=kb), mock.patch.dict(
                    os.environ,
                    self.environment(root, EXECUTIVE_STATUS_KB_DIR=str(kb)),
                    clear=True,
                ), self.assertRaisesRegex(ValueError, message):
                    MODULE.load_config()
            sibling = root / "vault" / "KB"
            with mock.patch.dict(
                os.environ,
                self.environment(root, EXECUTIVE_STATUS_KB_DIR=str(sibling)),
                clear=True,
            ):
                self.assertEqual(MODULE.load_config().kb_dir, sibling)


class CommandLineTest(unittest.TestCase):
    def run_sync(
        self, environment: dict[str, str], *args: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env={**os.environ, **environment},
            check=False,
        )

    def test_brief_summary_and_sentinel_are_identical_with_and_without_kb(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "research-pl.md").write_text(status_text(), encoding="utf-8")
            publisher = root / "publisher.py"
            publisher.write_text(
                "import pathlib, shutil, sys\n"
                "shutil.copy(sys.argv[2], sys.argv[1])\n",
                encoding="utf-8",
            )
            outputs = {}
            for label in ("unset", "set"):
                run_dir = root / label
                environment = {
                    "EXECUTIVE_STATUS_INPUT_DIR": str(inputs),
                    "EXECUTIVE_STATUS_OUTPUT": str(run_dir / "vault" / "Brief.md"),
                    "EXECUTIVE_STATUS_SENTINEL": str(run_dir / "summary.sha256"),
                    "EXECUTIVE_STATUS_LOG": str(run_dir / "sync.log"),
                    "EXECUTIVE_STATUS_PUBLISH_COMMAND": (
                        f"{sys.executable} {publisher} {run_dir / 'published.md'} "
                        "{body_file}"
                    ),
                    "EXECUTIVE_STATUS_KB_DIR": (
                        str(run_dir / "kb") if label == "set" else ""
                    ),
                }
                result = self.run_sync(environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs[label] = (
                    result.stdout,
                    {
                        name: (run_dir / name).read_bytes()
                        for name in ("vault/Brief.md", "summary.sha256", "published.md")
                    },
                )
            self.assertEqual(outputs["unset"][1], outputs["set"][1])
            self.assertNotIn("kb_changed", outputs["unset"][0])
            self.assertIn("kb_changed=4", outputs["set"][0])
            self.assertFalse((root / "unset" / "kb").exists())
            self.assertNotIn(
                "kb", (root / "unset" / "sync.log").read_text(encoding="utf-8")
            )

    def test_bundle_failure_still_writes_the_brief_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "research-pl.md").write_text(status_text(), encoding="utf-8")
            foreign = root / "kb" / "projects" / "research-pl.md"
            foreign.parent.mkdir(parents=True)
            foreign.write_text("hand written\n", encoding="utf-8")
            environment = {
                "EXECUTIVE_STATUS_INPUT_DIR": str(inputs),
                "EXECUTIVE_STATUS_OUTPUT": str(root / "vault" / "Brief.md"),
                "EXECUTIVE_STATUS_LOG": str(root / "sync.log"),
                "EXECUTIVE_STATUS_KB_DIR": str(root / "kb"),
            }

            result = self.run_sync(environment, "--no-publish")

            self.assertEqual(result.returncode, 1)
            self.assertIn("kb_changed=error", result.stdout)
            self.assertIn("refusing to overwrite", result.stderr)
            self.assertTrue((root / "vault" / "Brief.md").is_file())
            self.assertIn("kb_error=", (root / "sync.log").read_text(encoding="utf-8"))
            self.assertEqual(foreign.read_text(encoding="utf-8"), "hand written\n")
            self.assertFalse((root / "kb" / "index.md").exists())

    def test_dry_run_previews_the_bundle_without_writing_it(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "research-pl.md").write_text(status_text(), encoding="utf-8")
            environment = {
                "EXECUTIVE_STATUS_INPUT_DIR": str(inputs),
                "EXECUTIVE_STATUS_OUTPUT": str(root / "vault" / "Brief.md"),
                "EXECUTIVE_STATUS_KB_DIR": str(root / "kb"),
            }

            result = self.run_sync(environment, "--dry-run")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("would write projects/research-pl.md", result.stdout)
            self.assertFalse((root / "kb").exists())


if __name__ == "__main__":
    unittest.main()
