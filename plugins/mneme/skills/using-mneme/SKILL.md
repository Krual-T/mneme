---
name: using-mneme
description: 使用 Mneme 个人长期记忆系统延续跨会话经历与认识。需要接续上次约定、查找项目/设备/人物背景、记录新发现、修正旧判断或整理遗忘时使用。
---

# Mneme 记忆使用

Mneme 是基于 OKF 0.3 的本地 Markdown 长期记忆系统，记忆包分层结构如下：

| 目录 | 放什么 | 回答什么问题 |
| --- | --- | --- |
| `episodic/YYYY/MM/DD/` | 对话、排查、实验、会议与生活经历 | 当时发生了什么、谁说的、当时条件是什么 |
| `semantic/` | `entities/`、`concepts/`、`methods/` 与近期入口 `recent.md` | 现在怎么理解、接下来按什么规则与位置选 |
| `archive/` | 明确退出现用、仅供回查的历史记录 | 过去曾用过什么、为什么停用 |

## 工具怎么用

检索与校验优先用 Mneme MCP（所有 `path` 从包根 `/` 起，如 `/semantic/entities/you.md`），写入和编辑直接用宿主原生文件工具改返回的 `file_path`（`.okf/` 索引会在下次检索时自动增量同步）：

- `mneme_info(vault=null)`：查看当前生效的记忆库根路径 `root`、解析来源及已配置的命名记忆库（`vaults`）。
- `mneme_search(queries=[], scope="all", sort_by=null, since=null, until=null, limit=8, include_draft=false, include_file_path=false, vault=null)`：按相关性或更新时间检索。传 1–4 条同一意图的同义/双语改写由服务端 RRF 融合去重，传空列表 `[]` 列出近期记忆；无关主题并发拆查。需要宿主编辑时传 `include_file_path=true`。
- `mneme_read(paths, mode="full", section=null, max_chars=12000, include_file_path=false, vault=null)`：批量读取 1–5 页，支持完整 Markdown、标题树或单节切片。需要宿主编辑时传 `include_file_path=true`。
- `mneme_graph(path, vault=null)`：改名、拆页或停用前查入链，同时检查入链和出链。
- `mneme_validate(vault=null)`：修改或新建 Markdown 页面后校验 OKF 0.3 页头、链接与结构完整性。细节见 [读写与本地核查](references/local.md)。

启用 `[embedding]` 后，`mneme_search` 会在词法结果上叠加已落盘的语义向量；`[rerank] mode = "auto"` 只对歧义候选调用门控重排。长文档命中章节时结果带 `matched_section`，可原样传给 `mneme_read(mode="section", section=...)`。配置与建库命令见 [读写与本地核查](references/local.md)。

## 每次协作的四步动作

1. **先接背景**：新会话读入注入的 `self.md`、`you.md`、`collaboration.md`、`recent.md`；缺上下文时主动用 `mneme_search` 查相关项目、设备或最近经历。
2. **先核对再动手**：动作前区分长期规则、当次临时要求和未确认推测；涉及代码或部署时，从项目页按“用途 → 组件 → 仓库副本 → 设备/工作树 → 现场核对”确认目标，细节见 [判断与定位](references/judgment.md)。
3. **写完经历顺手挂好入口**：一次排查、会议、实验或值得留念的事先落 `episodic/`；仅将本人明订偏好、稳定关系变化、可复用方法或翻转旧判断的结论更新进 `semantic/`，并**同步在相关项目页或 `recent.md` 挂上链接**。普通一次性问答或临时调试日志不入库。
4. **关键分歧只问一问**：新证据动摇原有决定且还缺决定下一步的现实时，先说清哪里变了，再把最关键的这 1 个问题抛给用户；材料够就直接判断。

## 硬边界

- 只保存经核验或用户本人陈述的信息；不捏造出处、授权或操作结果，把握不准保留未知。
- 对外文稿或交接说明只带对应读者需要且对回原话的内容，不混入私人经历与未确认推断。
- 日常记忆维护安静完成；涉及修改长期规则、停用重要记忆或保存遇阻时说明情况。

## 按场景查细则

| 遇到什么情况 | 看哪份细则 |
| --- | --- |
| 批保存冲突、中断恢复、CLI 校验同步与 RustFS 原件 | [读写与本地核查](references/local.md) |
| 目录放哪、Frontmatter、`verified` 顺手记录、出处写法与拆合改名 | [写作、结构与拆分](references/writing.md) |
| 规则与例外冲突、时间/证据分层、开发定位、认人与学习演化 | [判断与定位](references/judgment.md) |
| 会话接续、`recent.md`、多会话隔离、复盘整理与四级遗忘 | [接续、边界与遗忘](references/lifecycle.md) |
