# 读写与本地核查

正式记忆位于仓库根目录 `memory/`，由工作区配置的 `mneme-mcp`（可写模式）提供读写。`index.md` 和 `log.md` 是保留导航/日志文件名，不能作为普通概念页写入。

## 通过 MCP 读写

- **检索与查重**：`mneme_search` 默认返回 `semantic` 与 `episodic` 里未过期、稳定的前 3 条结果（`limit` 可设 `1`–`20`）。辨认同名人物、查重或接续未完笔记时传 `include_draft=true`；找历史记录用 `scope="archive"`。
- **读原文与替代链**：`mneme_read_page` 返回正文和 `revision`。遇到 `status: deprecated` 时，沿 `superseded_by` 一直追到当前有效页；若目标缺失、成环或去向不唯一，先指出缺口再处理。
- **整批保存与版本控制**：`mneme_save_pages` 需要完整 `content` 和上次读到的 `revision` 作为 `expected`（新建传 `null`），保存前保留未知字段和已有 `sources`。遇版本冲突时重读原页，理解其他会话的修改后合并重提。
- **结构调整**：改名、合并或拆页前先用 `mneme_backlinks` 查清入链（含历史引用，区分历史叙述与仍在使用的链接）。在同一批里提交新页、旧页的 `deprecated` 存根以及需要修正的入链页面，提交后回读核对。

## 崩溃恢复与本地 CLI 核查

- `mneme_save_pages` 写入前会把原稿和待写摘要记在 `memory/.mneme-pending.json`，写完并刷新 `.okf/index.sqlite3` 后删除；中途失败会自动尝试回滚。若因异常中断遗留了 `.mneme-pending.json`，重启可写 MCP 服务会自动恢复；若恢复期间发现第三方修改，工具会报错保现场，需人工核对冲突。
- 清理 `.okf/` 前先停服务，且保留 `.mneme-pending.json`。需要脱离 MCP 手工校验或同步压缩索引时，设置 `BUNDLE` 为记忆包绝对路径并运行：

```bash
projects/okf-retrieval/.venv/bin/wiki-retrieval validate --wiki-root "${BUNDLE:?请先指定记忆包绝对路径}" --format json
projects/okf-retrieval/.venv/bin/wiki-retrieval sync --wiki-root "${BUNDLE:?请先指定记忆包绝对路径}"
```

## 持久原件引用

- 需要长期引用的大体积原件（PDF 原文、录音、快照包等）存放在本机 RustFS，业务资产留在各自项目或服务器。
- 接入时使用 `scripts/object_store.py put ... --immutable`，上传后按返回的固定 `versionId` URI 回读核验并逐字节比对；回读失败或版本冲突时改用新键或保留待查说明，不把未核验链接写成已核验。
- 归档某页时，先确认没有其他页面仍在引用它所指的共享原件。
