import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from okf_retrieval import core, okf03


class MnemeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
        self.page("semantic/南网 环境.md", "南网环境")
        self.page("episodic/meeting.md", "会议",
                  "sources: {resource: /semantic/南网%20环境.md}\n",
                  "[这里][env]\n\n[env]: ../semantic/南网%20环境.md#配置\n"
                  "\n" + chr(96)*3 + "\n[示例](/semantic/南网%20环境.md)\n" + chr(96)*3)

    def page(self, path, title, header="", body=""):
        p = self.root / path
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(f"---\ntype: Note\ntitle: {title}\n{header}---\n{body}\n")
        return p

    def test_alias_cannot_outweigh_service_port(self):
        self.page("semantic/work.md", "南网开发", "aliases: [南网工作树]\ndescription: 南网开发\n", "# 南网开发\n南网")
        self.page("semantic/web.md", "南网测试 4536", "description: 南网测试 4536\n", "# 南网测试 4536\n服务 4536")
        for query, expected in [("南网工作树", "work"), ("南网 4536", "web")]:
            hit = core.query_index(self.root, query)["results"][0]
            self.assertEqual(hit["path"], f"semantic/{expected}.md")

    def test_incremental_sync_rechecks_only_changed_concepts(self):
        core.sync_index(self.root)
        page = self.page("semantic/new.md", "新记录")
        with patch.object(core, "load_document", wraps=core.load_document) as load:
            self.assertEqual(core.sync_index(self.root)["changed"], 1)
            self.assertEqual(load.call_count, 1)
        page.write_text("plain Markdown asset")
        self.assertEqual(core.sync_index(self.root)["removed"], 1)
        self.assertEqual(core.sync_index(self.root)["documents"], 2)
        self.page("semantic/new.md", "转回概念")
        self.assertEqual(core.sync_index(self.root)["documents"], 3)
        page.write_text("---\ntype: [broken\n---\n")
        with self.assertRaises(ValueError):
            core.sync_index(self.root)

    def test_uri_resolution(self):
        for link in ("/semantic/南网%20环境.md#配置", "../semantic/南网%20环境.md#配置"):
            self.assertEqual(okf03.resolve(self.root, "episodic/x.md", link), ("semantic/南网 环境.md", "配置"))
        (self.root / "symbolic").symlink_to(self.root / "semantic")
        for path in ("../bad.md", "/%2e%2E/x.md", "https://example.org/page.md", "//outside/doc.md",
                     ".okf/bad.md", "/symbolic/南网%20环境.md", "x%00.md", "bad%ZZ.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                core.get_document(self.root, path, "l2")

    def test_concepts_and_dates(self):
        (self.root / "README.md").write_text("no type")
        self.page("semantic/foo.md", "On", "tags: big,small\nverified: {by: 'human:b', at: 2026-03-20}\n"
                  "generated: {by: bot, at: '2026-03-20T08:00:01+08:00'}\nstale_after: invalid\n")
        self.page("semantic/bar.md", "case", "verified: [{by: bot, at: 2026-03-20}, {by: 'human:b', at: '2026-03-19'}]\n"
                  "generated: {by: bot, at: '2026-03-20T08:00:00+08:00'}\n")
        self.page("semantic/new.md", "case", "status: unknown\n")
        v = core.validate_wiki(self.root)
        self.assertTrue(v["valid"])
        self.assertEqual(v["documents"], 5)
        self.assertEqual(len(v["warnings"]), 2)
        r = core.get_document(self.root, "/semantic/foo.md", "l0")
        self.assertTrue(r["stale"])
        self.assertIn("title: On", r["content"])
        self.assertIn("tags: big,small", r["content"])
        self.assertEqual(r["trust"], "unverified")
        q = core.query_index(self.root, "case")["results"]
        self.assertEqual([i["path"] for i in q], ["semantic/bar.md"])
        self.assertEqual(q[0]["governance"]["trust"], "machine-confirmed")
        self.assertTrue(core.status_index(self.root)["fresh"])

    def test_graph_and_incremental_updates(self):
        path = "/semantic/南网%20环境.md"
        links = core.backlinks(self.root, path)["links"]
        self.assertEqual([i["fragment"] for i in links], ["配置", ""])
        self.assertEqual([i["location"] for i in links], ["body:1", "sources[0].resource"])
        self.page("episodic/meeting.md", "会议", "resource: s3://example/external.md\n",
                  "[外部](https://example.org)\n[未写](/missing.md)")
        self.assertEqual(core.backlinks(self.root, path)["links"], [])
        self.page("semantic/old.md", "老名称", f"status: deprecated\nsuperseded_by: {path}\n")
        self.assertEqual(core.backlinks(self.root, path)["links"][0]["location"], "superseded_by")
        (self.root / "semantic/old.md").unlink()
        self.assertEqual(core.backlinks(self.root, path)["links"], [])
        core.runtime_paths(self.root)[1].unlink()
        self.assertTrue(core.sync_index(self.root)["fresh"])

    def test_interruption_and_busy_lock(self):
        core.sync_index(self.root)
        db = core.runtime_paths(self.root)[1]
        before = db.read_bytes()
        self.page("semantic/env.md", "开发实例")
        with patch.object(os, "replace", side_effect=OSError("interruption")), self.assertRaises(OSError):
            core.sync_index(self.root)
        self.assertEqual(db.read_bytes(), before)
        with core.bundle_lock(self.root), self.assertRaises(TimeoutError), core.bundle_lock(self.root, timeout=0):
            self.fail("acquired the same lock twice")
        self.assertEqual(core.sync_index(self.root)["changed"], 1)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "install the mcp extra to test the stdio server")
    def test_real_mcp_session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        self.page("archive/old.md", "南网环境")
        self.page("semantic/draft.md", "南网环境", "status: draft\n")
        self.page("semantic/stale.md", "南网环境", "stale_after: 2020-01-01\n")
        async def run():
            params = StdioServerParameters(command=sys.executable, args=[
                "-m", "okf_retrieval.mcp_server", "--root", str(self.root)])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                result = await session.list_tools()
                self.assertEqual(
                    {tool.name for tool in result.tools},
                    {"mneme_info", "mneme_search", "mneme_read_page", "mneme_backlinks"},
                )
                self.assertTrue(all(tool.annotations.readOnlyHint for tool in result.tools))
                q = await session.call_tool("mneme_search", {"query": "南网环境"})
                hits = q.structuredContent["results"]
                self.assertEqual([h["title"] for h in hits], ["南网环境", "会议"])
                q = await session.call_tool("mneme_search", {"query": "南网环境", "scope": "semantic"})
                self.assertEqual(q.structuredContent["results"], hits[:1])
                drafts = await session.call_tool("mneme_search", {"query": "南网环境", "include_draft": True})
                self.assertIn("draft", [r["status"] for r in drafts.structuredContent["results"]])
                args = {"path": hits[0]["path"]}
                text = await session.call_tool("mneme_read_page", args)
                self.assertIn("title: 南网环境", text.structuredContent["content"])
                refs = await session.call_tool("mneme_backlinks", args)
                self.assertEqual(len(refs.structuredContent["links"]), 2)
                bad = await session.call_tool("mneme_read_page", {"path": "/%2e%2e/unknown.md"})
                self.assertTrue(bad.isError)
                old = await session.call_tool("mneme_search", {"query": "南网环境", "scope": "archive"})
                self.assertEqual(old.structuredContent["results"][0]["path"], "/archive/old.md")
        asyncio.run(run())

    def test_move_with_reviewed_references(self):
        from okf_retrieval.changes import PageEdit, save_pages
        old = "/semantic/南网%20环境.md"
        new = "/semantic/target.md"
        page = core.get_document(self.root, old, "l2")
        meeting = core.get_document(self.root, "/episodic/meeting.md", "l2")
        edits = [
            PageEdit(new, "---\ntype: Note\ntitle: 南网环境\ndescription: 目标\n---\n## 配置\n", None),
            PageEdit(old, f"---\ntype: Note\ntitle: 南网环境\ndescription: 已迁\nstatus: deprecated\nsuperseded_by: {new}\n---\n", page["revision"]),
            PageEdit("/episodic/meeting.md",
                     meeting["content"].replace("title: 会议", "title: 会议\ndescription: 核实环境")
                     .replace(old, new, 2), meeting["revision"]),
        ]
        self.assertEqual(len(save_pages(self.root, edits)["saved"]), 3)
        self.assertEqual(save_pages(self.root, edits)["saved"], [])
        self.assertEqual(core.backlinks(self.root, old)["links"], [])
        self.assertEqual([i["fragment"] for i in core.backlinks(self.root, new)["links"]], ["配置", "", ""])
        self.assertEqual(core.get_document(self.root, old, "l2")["status"], "deprecated")
        self.assertIn("[示例](" + old, core.get_document(self.root, "/episodic/meeting.md", "l2")["content"])

    def test_interrupted_batch_recovery_and_external_conflict(self):
        from okf_retrieval import changes
        content = "---\ntype: Project\ntitle: 计划\ndescription: 进展\n---\n"
        first = self.page("semantic/task.md", "任务")
        original = first.read_text()
        edits = [changes.PageEdit("/semantic/task.md", content, changes.revision(original)),
                 changes.PageEdit("/semantic/more.md", content, None)]
        replace = changes._replace

        def stop(path, text):
            if path.name == "more.md":
                raise SystemExit
            replace(path, text)
        with patch.object(changes, "_replace", side_effect=stop), self.assertRaises(SystemExit):
            changes.save_pages(self.root, edits)
        with self.assertRaisesRegex(ValueError, "interrupted"):
            core.query_index(self.root, "计划")
        first.write_text(original + "other session\n")
        with self.assertRaisesRegex(ValueError, "external edits"):
            changes.recover(self.root)
        self.assertEqual(first.read_text(), original + "other session\n")
        first.write_text(content)
        changes.recover(self.root)
        self.assertEqual(first.read_text(), original)
        self.assertEqual(len(changes.save_pages(self.root, edits)["saved"]), 2)

    def test_concurrent_versions(self):
        from concurrent.futures import ThreadPoolExecutor
        from okf_retrieval.changes import PageEdit, save_pages
        page = "/semantic/plan.md"
        content = "---\ntype: Note\ntitle: 明日计划\ndescription: 讨论\n---\n"
        save_pages(self.root, [PageEdit(page, content, None)])
        rev = core.get_document(self.root, page, "l2")["revision"]
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(save_pages, self.root, [PageEdit(page, content + day, rev)]) for day in ("周三", "周五")]
        self.assertEqual(sum(not job.exception() for job in jobs), 1)
        self.assertIn("version conflict", str(next(job.exception() for job in jobs if job.exception())))

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "install mcp extra for stdio test")
    def test_writable_server_and_second_session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def run():
            args = ["-m", "okf_retrieval.mcp_server", "--root", str(self.root)]
            a = StdioServerParameters(command=sys.executable, args=args + ["--writable"])
            b = StdioServerParameters(command=sys.executable, args=args)
            async with (stdio_client(a) as writer, ClientSession(*writer) as first,
                        stdio_client(b) as reader, ClientSession(*reader) as second):
                await first.initialize()
                await second.initialize()
                tools = await first.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools},
                    {"mneme_info", "mneme_search", "mneme_read_page", "mneme_backlinks", "mneme_save_pages"},
                )
                path = "/semantic/meeting.md"
                edit = dict(path=path, expected=None, content="---\ntype: Meeting\ntitle: 答辩安排\ndescription: 周三\n---\n")
                result = await first.call_tool("mneme_save_pages", {"edits": [edit]})
                self.assertFalse(result.isError, result.content)
                data = await second.call_tool("mneme_read_page", {"path": path})
                edit["content"] = edit["content"].replace("周三", "周五")
                conflict = await first.call_tool("mneme_save_pages", {"edits": [edit]})
                self.assertTrue(conflict.isError)
                edit["expected"] = data.structuredContent["revision"]
                result = await first.call_tool("mneme_save_pages", {"edits": [edit]})
                self.assertFalse(result.isError, result.content)
                data = await second.call_tool("mneme_search", {"query": "答辩安排"})
                self.assertEqual(data.structuredContent["results"][0]["description"], "周五")
        asyncio.run(run())

    def test_03_compatible_metadata(self):
        self.page("semantic/check.md", "核实", """verified: {by: 'human:reviewer', at: '2026-04-12'}
generated: {by: bot, at: '2026-04-12T08:00:00+08:00'}
x-sample: {future: any}
status: []
stale_after: []
""")
        self.page("semantic/unknown.md", "核实", """status: future
verified: {by: user, at: '2026-04-12T08:00:00'}
stale_after: '2026-04-12T08:00:00'
""")
        hits = core.query_index(self.root, "核实")["results"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["governance"]["trust"], "human-reviewed")
        self.assertFalse(hits[0]["governance"]["stale"])
        unknown = core.get_document(self.root, "semantic/unknown.md", "l2")
        self.assertEqual(unknown["status"], "future")
        self.assertTrue(unknown["stale"])
        self.assertEqual(unknown["trust"], "unverified")

    def test_03_links_and_fragments(self):
        uri = "/semantic/南网%20环境.md"
        self.page("semantic/dependency.md", "依赖",
                  f"computation: {uri}\nexecutor: {{resource: {uri}}}\nattester: {{resource: {uri}}}\n",
                  f"[x]({uri}#一)\n\n" + chr(96) + f"[y]({uri}#二)" + chr(96))
        links = core.backlinks(self.root, uri)["links"]
        incoming = [link for link in links if link["source"] == "/semantic/dependency.md"]
        self.assertEqual({link["location"] for link in incoming},
                         {"computation", "executor.resource", "attester.resource", "body:1"})
        self.assertEqual({link["fragment"] for link in incoming}, {"", "一"})

    def test_write_boundaries_and_rollback(self):
        from okf_retrieval import changes
        doc = "---\r\ntype: Project\r\ntitle: 模拟\r\ndescription: 已读\r\n---\r\n"
        path = "/semantic/saved.md"
        for name in ("/index.md", "/semantic/%2e%2e/%2e%2e/test.md", "/log.md",
                     "/semantic/.env.md", "file:///tmp/test.md", "/foo.md#x"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                changes.save_pages(self.root, [changes.PageEdit(name, doc, None)])
        before = core._sync_locked
        calls = 0

        def fail_once(root):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("simulated failure")
            return before(root)

        with patch.object(core, "_sync_locked", side_effect=fail_once), self.assertRaises(OSError):
            changes.save_pages(self.root, [changes.PageEdit(path, doc, None)])
        self.assertFalse((self.root / path[1:]).exists())
        self.assertFalse((self.root / changes.PENDING).exists())
        changes.save_pages(self.root, [changes.PageEdit(path, doc, None)])
        data = core.get_document(self.root, path, "l2")
        self.assertEqual(data["revision"], changes.revision(doc))
        self.assertEqual(data["content"], doc)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "install mcp extra for server")
    def test_server_root_must_be_canonical_and_03(self):
        from okf_retrieval.mcp_server import make_server
        with self.assertRaises(ValueError):
            make_server(Path("."))
        (self.root / "index.md").write_text("---\nokf_version: '0.2'\n---\n")
        with self.assertRaises(ValueError):
            make_server(self.root)

    def test_incremental_sync_compacts_freelist(self):
        import sqlite3
        from contextlib import closing
        for idx in range(5):
            self.page(f"semantic/item-{idx}.md", f"主题 {idx}", body="正文 " * 200)
        core.sync_index(self.root)
        for idx in range(3):
            (self.root / f"semantic/item-{idx}.md").unlink()
        core.sync_index(self.root)
        db = core.runtime_paths(self.root)[1]
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_unchanged_query_and_preserved_timestamp(self):
        core.sync_index(self.root)
        with patch.object(core, "_inspect", side_effect=AssertionError("reparsed unchanged pages")):
            self.assertTrue(core.query_index(self.root, "会议")["results"])
        path = self.root / "episodic/meeting.md"
        st = path.stat()
        path.write_text(path.read_text().replace("会议", "商谈"))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertFalse(core.status_index(self.root)["fresh"])
        self.assertEqual(core.query_index(self.root, "商谈")["results"][0]["title"], "商谈")
        (self.root / "log.md").write_text("## invalid\n")
        with self.assertRaises(ValueError):
            core.query_index(self.root, "商谈")
