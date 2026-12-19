import tempfile
import unittest
from pathlib import Path

from okf_retrieval.context import context


class ContextTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.root = self.work / "memory"
        (self.root / "semantic").mkdir(parents=True)
        (self.root / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
        self.recent = self.root / "semantic/recent.md"
        self.event = {
            "cwd": str(self.work),
            "hook_event_name": "UserPromptSubmit",
            "prompt": "早上好",
        }

    def write(self, value, extra=""):
        self.recent.write_text(
            f"---\ntype: Note\ntitle: 约定\ndescription: {value}\nverified: {{by: human:tester, at: 2020-02-01}}\n{extra}\n---\nPRIVATE_BODY"
        )

    def recall(self):
        return str(context(self.root, self.work, self.event))

    def test_updated_removed_or_expired(self):
        self.write("WED")
        self.assertIn("WED", self.recall())
        self.assertNotIn("PRIVATE_BODY", self.recall())
        self.write("FRI")
        self.assertNotIn("WED", self.recall())
        self.assertIn("FRI", self.recall())
        for header in [
            "status: draft",
            "stale_after: 2021-01-01",
            "status: deprecated",
        ]:
            self.write("FRI", header)
            self.assertNotIn("FRI", self.recall())
        self.recent.unlink()
        self.assertNotIn("FRI", self.recall())

    def test_unreviewed_and_other_workspace(self):
        self.write("CHECK", "generated: {by: agent:sample, at: 2021-01-01}")
        self.assertNotIn("CHECK", self.recall())
        self.assertIn("recent.md", self.recall())
        self.write("PRIVATE")
        self.event["cwd"] = str(self.root)
        self.assertEqual(self.recall(), "{}")

    def test_malformed_generation_does_not_restore_old_review(self):
        for value in ("{at: null}", "{}", "{at: 2021-01-01}", "{by: ' ', at: 2021-01-01}"):
            with self.subTest(value=value):
                self.write("CHANGED", f"generated: {value}")
                self.assertNotIn("CHANGED", self.recall())

    def test_prompt_recall_threshold_recalls_partial_match_and_skips_noise(self):
        target = self.root / "semantic/cache.md"
        target.write_text(
            "---\ntype: Note\ntitle: 修复 Usage unavailable 并给余额加上后台缓存\n"
            "description: 上游慢所以做服务端缓存\n---\n服务端缓存细节\n",
            encoding="utf-8",
        )
        noise = self.root / "semantic/morning.md"
        noise.write_text(
            "---\ntype: Note\ntitle: 日常记录\ndescription: 早间会议\n---\n今天早上讨论了几个方案\n",
            encoding="utf-8",
        )
        self.event["prompt"] = "为什么余额最后要做服务端缓存"
        recalled = self.recall()
        self.assertIn("/semantic/cache.md", recalled)
        self.assertNotIn("/semantic/morning.md", recalled)
        self.event["prompt"] = "早上好"
        self.assertNotIn("/semantic/morning.md", self.recall())

    def test_include_unverified_flag_exposes_metadata_only_when_opted_in(self):
        self.write("UNREVIEWED", "generated: {by: agent:sample, at: 2021-01-01}")
        self.assertNotIn("UNREVIEWED", self.recall())
        opted_in = str(
            context(self.root, self.work, self.event, include_unverified=True)
        )
        self.assertIn("UNREVIEWED", opted_in)
        self.assertIn('"trust": "unverified"', opted_in)
        self.assertNotIn("PRIVATE_BODY", opted_in)
        self.write("EXPIRED", "status: draft")
        self.assertNotIn(
            "EXPIRED",
            str(context(self.root, self.work, self.event, include_unverified=True)),
        )

