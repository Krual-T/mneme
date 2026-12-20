# 读写与本地核查

Markdown 文件是 Mneme 的唯一真相源，派生索引 `.okf/index.sqlite3` 会在下次检索或查入链时自动增量同步。`index.md` 和 `log.md` 是保留导航/日志文件名，不作为普通概念页写入。

## 检索与直接编辑

- **检索与定位**：先用 `mneme_info` 拿当前记忆库根路径 `root`，或用 `mneme_search` 检索（默认返回 `semantic` 与 `episodic` 前 3 条，`limit` 可设 `1`–`20`；查重/认人传 `include_draft=true`，查历史传 `scope="archive"`）。返回结果同时包含包内路径 `path` 和磁盘绝对路径 `file_path`。
- **读原文与替代链**：`mneme_read_page` 返回正文和 `file_path`。遇到 `status: deprecated` 时，沿 `superseded_by` 一直追到当前有效页；若目标缺失、成环或去向不唯一，先指出缺口再处理。
- **直接写入与编辑**：使用当前宿主的原生文件编辑/写入工具直接修改 `file_path`（或按 `root` 下路径新建 `.md`），保留未知 frontmatter 字段和已有 `sources`。改名、合并或拆页前先用 `mneme_backlinks` 查清入链，一并更新新页、旧页的 `deprecated` 存根以及受影响的入链页面。
- **改后校验**：涉及多页联动、改名或新建结构页后，调用 `mneme_validate` 确认 OKF 0.3 页头和链接零错误。

## 本地 CLI 核查

需要脱离 MCP 手工校验或同步压缩索引时，设置 `BUNDLE` 为记忆包绝对路径并运行：

```bash
wiki-retrieval validate --wiki-root "${BUNDLE:?请先指定记忆包绝对路径}" --format json
wiki-retrieval sync --wiki-root "${BUNDLE:?请先指定记忆包绝对路径}"
```

## 持久原件引用

- 需要长期引用的大体积原件（PDF 原文、录音、快照包等）存放在本机对象存储，业务资产留在各自项目或服务器。
- 上传后按返回的固定 `versionId` URI 回读核验并逐字节比对；回读失败或版本冲突时改用新键或保留待查说明，不把未核验链接写成已核验。
- 归档某页时，先确认没有其他页面仍在引用它所指的共享原件。
