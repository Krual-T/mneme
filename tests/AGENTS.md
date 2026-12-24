# Mneme 测试约定

通用测试设计、内部禁 Mock 铁律与开发/测试并发读写分离协议遵循 `write-tests` Skill；本文件仅记录本仓库专属规则与事实。

1. **测试目录与层级映射**：`tests/test_*.py` 使用 pytest；`test_vector.py` 覆盖向量纯逻辑、真实 SQLite、核心检索、MCP 与 CLI 的集成契约。
2. **框架、运行命令与资源约束**：定向运行 `python3 -m pytest -q tests/test_vector.py`，全量运行 `pytest -q`；验收还需分别设置 `MNEME_EMBEDDING_ENABLED=0 MNEME_RERANK_MODE=off`，以及无 numpy 环境导入检查。
3. **已有共享测试设施与工厂**：存量测试中的临时 Bundle 工厂和 `core.sync_index` 约定可复用；本文件自带 `tmp_path` Bundle 工厂与本地 `ThreadingHTTPServer` 外部 API Fixture。
4. **允许与禁止的替身边界**：Embedding/Rerank 仅允许由 `127.0.0.1` 回环 HTTP 服务替代；`VectorStore`、SQLite、`core`、MCP、CLI 和锁必须调用真实实现，禁止 monkeypatch 内部核心组件。
5. **本仓高危坑点与环境红线**：每个向量用例隔离 `XDG_CONFIG_HOME`、API key 环境变量与 `tmp_path`；不得访问公网、打印或持久化真实密钥；`.okf/vectors.sqlite3` 与 `vectors.lock` 应保持 `0600` 且不得为符号链接。
6. **本仓自带测试技能与治理脚本**：通用规则见 `/home/Shaokun.Tang/Projects/Krual-Skills/skills/write-tests/SKILL.md` 及其 `references/checklists.md`；无额外测试治理脚本。
