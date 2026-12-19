from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from okf_retrieval import cli


PAGE = """---
type: Example
title: 火星恢复
description: 火星会话恢复流程
abstract: 断线后从 checkpoint 恢复。
tags: [resume]
aliases: [Mars recovery]
status: stable
---

# 火星恢复

恢复正文。
"""


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = Path(self.temporary.name)
        self.wiki = self.project / "wiki"
        self.wiki.mkdir()
        (self.wiki / "index.md").write_text("# Index\n", encoding="utf-8")
        (self.wiki / "flow.md").write_text(PAGE, encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def invoke(self, arguments: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        previous = Path.cwd()
        try:
            if cwd:
                os.chdir(cwd)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(arguments)
        finally:
            os.chdir(previous)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_auto_discovery_json_and_text(self) -> None:
        code, output, error = self.invoke(["query", "火星恢复"], cwd=self.project)
        payload = json.loads(output)
        query_text_code, query_text_output, query_text_error = self.invoke(
            ["query", "火星恢复", "--limit", "3", "--format", "text"], cwd=self.project
        )
        text_code, text_output, _ = self.invoke(
            ["get", "flow.md", "--level", "l1", "--format", "text"], cwd=self.wiki
        )

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(payload["results"][0]["path"], "flow.md")
        self.assertEqual((query_text_code, query_text_error), (0, ""))
        self.assertIn("1. 火星恢复 [flow.md]", query_text_output)
        self.assertIn("status=stable", query_text_output)
        self.assertNotIn('"results"', query_text_output)
        self.assertEqual(text_code, 0)
        self.assertIn("火星会话恢复流程", text_output)

    def test_explicit_root_validate_sync_status_and_errors(self) -> None:
        for command in ("validate", "sync", "status"):
            code, output, error = self.invoke([command, "--wiki-root", str(self.wiki)])
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(output)["schema_version"], 1)
        code, _, error = self.invoke(
            ["get", "../outside.md", "--level", "l2", "--wiki-root", str(self.wiki)]
        )
        self.assertEqual(code, 2)
        self.assertIn("invalid Wiki path", error)

    def test_configured_default_scope_keeps_journal_available_only_on_request(self) -> None:
        evergreen = ("identity", "infrastructure", "projects", "topics",
                     "decisions", "ideas", "people", "sources")
        (self.wiki / ".okf-retrieval.yaml").write_text(
            "default_path_prefixes:\n" + "".join(f"  - {part}\n" for part in evergreen),
            encoding="utf-8",
        )
        evergreen_pages = {f"{part}/entry.md" for part in evergreen}
        journal_pages = {f"journal/{part}/entry.md" for part in
                         ("days", "weeks", "months", "experiments", "investigations", "reviews", "delivery")}
        for name in evergreen_pages | journal_pages | {"projects-old/entry.md", "Projects/other.md"}:
            path = self.wiki / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(PAGE, encoding="utf-8")
        for path in ("log.md", "journal/log.md"):
            (self.wiki / path).write_text("# 火星恢复\n\n## 2026-11-29\n\n火星恢复\n", encoding="utf-8")

        def query(*flags):
            code, stdout, error = self.invoke(["query", "火星恢复", "--limit", "50", *flags], cwd=self.project)
            self.assertEqual((code, error), (0, ""))
            result = json.loads(stdout)
            return {item["path"] for item in result["results"]}, result["trace"][1]["candidate_count"]

        self.assertEqual(query(), (evergreen_pages, len(evergreen_pages)))
        self.assertEqual(query("--include-journal"),
                         (evergreen_pages | journal_pages, len(evergreen_pages | journal_pages)))
        self.assertEqual(query("--path-prefix", "journal/weeks"), ({"journal/weeks/entry.md"}, 1))
        self.assertEqual(query("--include-journal", "--path-prefix", "journal/days/entry.md"),
                         ({"journal/days/entry.md"}, 1))
        code, stdout, _ = self.invoke(["get", "journal/experiments/entry.md", "--level", "l2"], cwd=self.project)
        self.assertEqual(code, 0)
        self.assertIn("恢复正文", stdout)

    def test_version(self) -> None:
        with self.assertRaises(SystemExit) as exit_context:
            self.invoke(["--version"])
        self.assertEqual(exit_context.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
