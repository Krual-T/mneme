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
    def test_v2_mcp_session_and_contract(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.page("archive/old.md", "南网环境")
        self.page("semantic/draft.md", "南网环境", "status: draft\n")
        self.page("semantic/stale.md", "南网环境", "stale_after: 2020-01-01\n")
        self.page(
            "semantic/sections.md",
            "章节页",
            "generated: {by: bot, at: '2026-12-20T08:00:00+08:00'}\n",
            "# 第一节\n正文第一行\n## 子节\n子节内容\n# 第二节\n正文第二行\n",
        )
        self.page("semantic/old-time.md", "旧记录", "generated: {by: bot, at: '2026-12-10T08:00:00+08:00'}\n")

        async def run():
            params = StdioServerParameters(command=sys.executable, args=[
                "-m", "okf_retrieval.mcp_server", "--root", str(self.root)])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                tools = await session.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools},
                    {"mneme_info", "mneme_search", "mneme_read", "mneme_graph", "mneme_validate"},
                )
                search_tool = next(tool for tool in tools.tools if tool.name == "mneme_search")
                queries_schema = search_tool.inputSchema["properties"]["queries"]
                self.assertEqual(queries_schema.get("type"), "array")
                self.assertEqual(queries_schema.get("maxItems"), 4)
                self.assertNotIn("anyOf", queries_schema)
                for tool in tools.tools:
                    self.assertTrue(tool.annotations.readOnlyHint)
                    self.assertFalse(tool.annotations.destructiveHint)
                    self.assertTrue(tool.annotations.idempotentHint)
                    self.assertFalse(tool.annotations.openWorldHint)

                query = await session.call_tool("mneme_search", {
                    "queries": ["南网环境"], "include_file_path": True,
                })
                items = query.structuredContent["items"]
                self.assertEqual([item["title"] for item in items[:2]], ["南网环境", "会议"])
                self.assertIn("file_path", items[0])
                self.assertNotIn("governance", items[0])
                self.assertNotIn("matched", items[0])
                self.assertNotIn("results", query.structuredContent)

                recent = await session.call_tool("mneme_search", {
                    "scope": "all", "since": "7d", "limit": 20,
                })
                self.assertIn("total_matched", recent.structuredContent)
                self.assertFalse(recent.structuredContent["truncated"])
                recent_items = recent.structuredContent["items"]
                self.assertEqual(
                    [item["updated_at"] for item in recent_items],
                    sorted((item["updated_at"] for item in recent_items), reverse=True),
                )
                self.assertNotIn("/semantic/old-time.md", [item["path"] for item in recent_items])
                self.assertNotIn("file_path", recent_items[0])

                old_window = await session.call_tool("mneme_search", {
                    "since": "2026-12-01", "until": "2026-12-15", "limit": 20,
                })
                self.assertEqual([item["title"] for item in old_window.structuredContent["items"]], ["旧记录"])

                read = await session.call_tool("mneme_read", {
                    "paths": ["/semantic/sections.md", "/semantic/南网%20环境.md"],
                    "mode": "outline",
                })
                self.assertEqual(len(read.structuredContent["pages"]), 2)
                headings = read.structuredContent["pages"][0]["headings"]
                self.assertEqual([heading["title"] for heading in headings], ["第一节", "子节", "第二节"])
                self.assertGreater(headings[0]["chars"], headings[1]["chars"])
                self.assertNotIn("content", read.structuredContent["pages"][0])

                section = await session.call_tool("mneme_read", {
                    "paths": ["/semantic/sections.md"], "mode": "section", "section": "第一",
                })
                content = section.structuredContent["pages"][0]["content"]
                self.assertEqual(content, "# 第一节\n正文第一行\n## 子节\n子节内容\n")
                self.assertIn("\n", content)

                full = await session.call_tool("mneme_read", {
                    "paths": ["/semantic/sections.md"], "mode": "full", "max_chars": 20,
                    "include_file_path": True,
                })
                page = full.structuredContent["pages"][0]
                self.assertTrue(page["truncated"])
                self.assertEqual(len(page["content"]), 20)
                self.assertIn("file_path", page)

                graph = await session.call_tool("mneme_graph", {"path": "/semantic/南网%20环境.md"})
                self.assertEqual(len(graph.structuredContent["backlinks"]), 2)
                self.assertTrue(graph.structuredContent["backlinks"][0]["excerpt"])
                outbound = await session.call_tool("mneme_graph", {"path": "/episodic/meeting.md"})
                self.assertEqual(outbound.structuredContent["outbound"][0]["path"], "/semantic/%E5%8D%97%E7%BD%91%20%E7%8E%AF%E5%A2%83.md")
                self.assertIn("title", outbound.structuredContent["outbound"][0])
                validation = await session.call_tool("mneme_validate", {})
                self.assertTrue(validation.structuredContent["valid"])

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

    def test_p0_bm25f_idf_and_cjk_latin_parity(self):
        # High-frequency generic word in title must not beat rare multi-concept matches.
        for i in range(8):
            self.page(f"semantic/noise-{i}.md", f"思考记录 {i}", "description: 思考\n", "关于系统思考的记录")
        self.page("semantic/thinking-model.md", "思考模型", "description: 大模型思考模式\n", "思考过程与推理链路")
        self.page("semantic/profile.md", "少坤画像", "description: 性格 爱好 阅读 偏好\n", "性格特点、阅读习惯、审美风格与个人偏好")
        hits = core.query_index(self.root, "性格 爱好 阅读 思考 哲学 风格 偏好")["results"]
        self.assertEqual(hits[0]["path"], "semantic/profile.md")

    def test_p0_ascii_alias_uses_word_boundaries(self):
        # Short ASCII alias 'ry' must not falsely match inside 'history_cell'.
        self.page("semantic/person.md", "熔阳", "aliases: [ry]\ndescription: 合作同事\n", "平时协作写 codex 工具")
        self.page(
            "semantic/chat.md",
            "Codex 对话渲染",
            "description: 状态机与工具消息渲染\n",
            "codex 对话渲染状态机工具消息 history_cell 实现细节",
        )
        hits = core.query_index(self.root, "codex 对话渲染 状态机 工具消息 history_cell")["results"]
        self.assertEqual(hits[0]["path"], "semantic/chat.md")
        person_hits = [h for h in hits if h["path"] == "semantic/person.md"]
        if person_hits:
            self.assertNotIn("title-or-alias-phrase", person_hits[0]["matched"])

    def test_p0_episodic_recency_decay_and_event_date_tiebreak(self):
        # Even when batch-rewritten on the same generated.at timestamp, newer episodic dates rank first,
        # while canonical semantic pages stay ahead of equal-relevance episodic logs.
        same_gen = "generated: {by: agent:jarvis, at: '2026-12-15T10:00:00+08:00'}\n"
        self.page("episodic/2026/07/26/sync.md", "周会记录", same_gen, "陈泽负责检索进度")
        self.page("episodic/2026/12/20/sync.md", "周会记录", same_gen, "陈泽负责检索进度")
        self.page("semantic/methods/weekly-guide.md", "Fayu 周报写作方法", same_gen, "周报写作方法与规范")
        self.page("episodic/2026/12/20/fayu-weekly.md", "Fayu 周报写作方法", same_gen, "周报写作方法与规范")

        ep_hits = [
            h["path"]
            for h in core.query_index(self.root, "陈泽", active_prefixes=("episodic",))["results"]
        ]
        self.assertEqual(ep_hits[:2], ["episodic/2026/12/20/sync.md", "episodic/2026/07/26/sync.md"])

        guide_hits = core.query_index(self.root, "Fayu 周报写作方法")["results"]
        self.assertEqual(guide_hits[0]["path"], "semantic/methods/weekly-guide.md")

    def test_p0_oov_latin_typo_fuzzy_expansion(self):
        self.page("semantic/devices/dcf-xingyao.md", "dcf-xingyao", "description: 采方的星曜主机\n", "WSL 与 Agent Yard")
        typo_res = core.query_index(self.root, "xinyao", trace_level="summary")
        self.assertEqual(typo_res["results"][0]["path"], "semantic/devices/dcf-xingyao.md")
        lexical_trace = next(s for s in typo_res["trace"] if s["stage"] == "lexical")
        self.assertIn("xinyao->xingyao", lexical_trace.get("fuzzy_expanded", []))
        # True negatives with no edit-distance-1 vocabulary neighbor remain empty.
        self.assertEqual(core.query_index(self.root, "sub2api")["results"], [])

    def test_p0_stat_fast_path_and_zero_disk_reload_in_mcp_query(self):
        import hashlib
        from okf_retrieval import mcp_server

        self.page("semantic/a.md", "项目甲", "generated: {by: bot, at: '2026-12-20T08:00:00+08:00'}\n", "内容甲")
        self.page("semantic/b.md", "项目乙", "generated: {by: bot, at: '2026-12-21T08:00:00+08:00'}\n", "内容乙")
        core.sync_index(self.root)
        # Advance synced_at_ns past the racy-stat window so unchanged files take the stat fast path.
        _, db_path, _ = core.runtime_paths(self.root)
        future_ns = (10**19)
        with core.connect(db_path) as conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('synced_at_ns', ?)", (str(future_ns),))
            conn.commit()

        with patch.object(hashlib, "sha256", wraps=hashlib.sha256) as mock_sha, \
             patch.object(core, "load_document", wraps=core.load_document) as mock_load:
            browse = mcp_server.search_bundle(self.root, queries=[], scope="semantic", sort_by="updated_at", limit=8)
            search = mcp_server.search_bundle(self.root, queries=["项目乙"], limit=8)
            self.assertEqual(mock_sha.call_count, 0)
            self.assertEqual(mock_load.call_count, 0)
            browse_paths = [item["path"] for item in browse["items"]]
            self.assertLess(browse_paths.index("/semantic/b.md"), browse_paths.index("/semantic/a.md"))
            self.assertEqual(search["items"][0]["path"], "/semantic/b.md")
            self.assertEqual(search["total_matched"], len(search["items"]))
            self.assertGreaterEqual(search["total_matched"], 1)

    def test_p0_multi_query_rrf_fusion_dedup_and_validation(self):
        from okf_retrieval import mcp_server

        self.page(
            "semantic/methods/collaboration.md",
            "团队协作与汇报约定",
            "description: 汇报先给结论，对齐沟通节奏与同步方式\n",
            "协作汇报遵循结论先行原则，跨人沟通对齐背景与决策点。",
        )
        self.page(
            "semantic/only-meeting.md",
            "开会签到记录",
            "description: 会议室预约和开会签到\n",
            "每周开会前确认会议室。",
        )
        self.page(
            "semantic/only-sync.md",
            "同步脚本说明",
            "description: 定时同步任务\n",
            "sync 脚本负责拉取远端变更。",
        )

        res = mcp_server.search_bundle(
            self.root,
            queries=["开会 汇报 沟通", "协作 结论先行", "collaboration sync"],
            limit=8,
        )
        paths = [item["path"] for item in res["items"]]
        # Document supported across multiple query phrasings rises to #1 and appears only once.
        self.assertEqual(paths[0], "/semantic/methods/collaboration.md")
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(res["total_matched"], len(paths))

        # Validation: at most 4 queries, must be list[str].
        with self.assertRaisesRegex(ValueError, "at most 4"):
            mcp_server.search_bundle(self.root, queries=["a", "b", "c", "d", "e"])
        with self.assertRaisesRegex(ValueError, "list of strings"):
            mcp_server.search_bundle(self.root, queries="not-a-list")  # type: ignore[arg-type]
