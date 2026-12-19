# 写作、结构与拆分

动笔前先想：下次接手时少坤或 Jarvis 会怎么问这个问题？把结论写进最容易被这个问题搜到的页面；同一事实只在一处权威维护，其余页面链接过去。

## 目录与内容分工

- **`episodic/YYYY/MM/DD.md`（可按事件建 `DD/` 子目录）**：按 Jarvis 获知该事的本地日期记录事件、对话、排查和实验结果，标清发生时间、获知时间、时区与出处。即使结论后来改了，当时视角和过程留在原处，在旁补充新链接说明后来何时发现变化。
- **`semantic/`**：只保留当前仍可复用的理解、关系、规则与适用条件：

```text
/semantic/
  entities/
    self.md / you.md                 Jarvis 与少坤的稳定入口（长出细节可建 self/、you/ 子页）
    people/   organizations/         人物与组织（身份未明先建 draft）
    devices/   repositories/         设备与代码仓库各自维护事实
    projects/   infrastructure/      项目用途实例、部署与基础设施环境
    library/   resources/   life/    阅读/学习材料、可复用资源与生活记录
  concepts/                          概念、原理与技术调研
  methods/                           跨项目可复用的判断与实践方法（含 decisions/）
  recent.md                          当前仍在牵动工作的近期关注入口
```

- **实体命名优先用稳定指认名称**：把随时间变化的用途、绑定和职责写在关联关系里（如松风可同时跑多个项目；人物离开组织后保留原人物页和任职经历，别名用于检索）。

## 出处点开之前就能认出

链接文字和 `sources[].title` 必须让人不点开就知道材料从哪来、支持哪句话：

- **别这样写**：`[来源](conversation://codex/...)`、`[会议记录](/episodic/2026/12/16/meeting.md)`
- **应该这样写**：`[少坤谈 Krual 名字来历的对话](conversation://lifekernel/2026-10-10-krual-name)`、`[陈泽在 DATGS 群说明知识库分工](/episodic/...)`、`[DeepLab 在原图验证集上的分级结果](/episodic/...)`

转述他人说法、本人原话和 Jarvis 推断要写清归属；同一次对话支持整段内容时，在段尾引用一次即可。

## OKF 0.3 格式与 `verified` 约定

- 包根 `index.md` 声明 `okf_version: "0.3"`。普通概念页必填 `type`、`title`、`description`，其中 `description` 应独立可读，保留临时、过去、推测或待核实限定语。
- 页面以包内路径标识（新链接一律写 `/semantic/...` 开头，省去 `memory`，路径区分大小写，空格按 `%20` 编码），不设永久 ID。
- `status` 默认 `stable`；身份未明或草稿用 `draft`；停用旧页保留标题、简短去向说明，并设 `status: deprecated` 与 `superseded_by: /新路径.md`。
- 实质改写正文时更新 `generated.by` 与 `generated.at`（只修链接不刷时间）。`generated.at`、`verified.at`、`stale_after` 一律用带时区的完整 ISO 8601 时间（如 `2026-12-17T12:20:00+08:00`）。
- **`verified` 顺手记录**：平时不专门为了补标 `verified` 去批量审阅或让人手改 `.md`；仅当本人于对话或复盘中当场确认过该页结论时，由助手在保存时顺手加上 `verified: {by: human:<核实人>, at: <ISO时间>}`。

## 拆页、合并与改名

- 正文去页头后超过 8,000 字符，或某一段被反复单独更新/查询时检查拆分。拆分后父页仍须能直接回答“是什么、当前结论、适用条件和子页入口”，子页能独立回答自己的问题。
- 几张过碎的小页总得合着看才能回答一个问题时合并。
- 改名/合并时必须盘点同级子树、`mneme_backlinks` 入链（含标题 `#片段`）和 `recent.md`；旧路径留 `deprecated` + `superseded_by` 桩页，不复用旧路径名，避免产生循环跳转。
