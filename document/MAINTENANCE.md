I'm sorry for not offering an English ver of this document but it's just too much work for me.
If you want to read in English, use a translator.
> This document is written by AI.

# MAICA 后端维护说明

## 运行结构

`maica_starter.py` 负责配置、初始化、连接创建和服务生命周期。WebSocket 主链路位于 `maica_ws.py`，HTTP 补充接口位于 `maica_http.py`。每个请求通过 `FullSocketsContainer` 聚合用户状态、模型连接与向量连接。

生成流程依次为：请求模型校验 → 会话/存档/触发器加载 → `pre_core_pipelines`（MFocus、MPostal、MSpire、MVista）→ 核心模型 → `post_core_pipelines`（MTrigger、质量检查、缓存和会话持久化）。数据库模型与会话工厂位于 `maica_utils/database_*.py`，版本迁移位于 `initializer/migrations/`。

## 不变量

* 必须先调用 `maica.init()`，再调用异步 `maica.start_all()`；命令行入口会自动完成两步。
* 认证数据库只读，业务数据库可写。SQLite 的两个数据库文件不得相同。
* `online_dict` 的修改必须在 `online_dict_guard` 内完成；清理连接时仅删除仍指向自身的条目。
* `DbBoundObject` 必须通过 `acquire_dbo()` / `acquire_session()` 使用，以保证同一用户和会话串行写入。
* LLM 输出统一由 `llm_request()` 解析 Responses API 的流式与非流式事件。
* LLM 输入统一使用 Responses API 格式；多模态内容块必须为 `input_text` / `input_image`，不得重新引入 Chat Completions 的 `text` / `image_url` 内容块。
* schema 迁移全部成功后才能推进 `.initialized` 中的版本。

## 用量审计

`maica_utils/usage_utils.py` 提供内部读写方法。请求入口用 `async with usage_scope(user_id)` 绑定已验证的用户，子任务继承同一组计数。调用 `record_usage(source, name, **metrics)` 累加正整数，按每次记录时的服务器本地日期分组。退出时用一个短事务原子累加到 `usage_statistics`，写入失败只记警告。`await read_usage(user_id, day)` 返回以 `(source, name, metric)` 为键的已提交计数，省略日期时读取今天。没有记录的计数按零处理。

* 模型以连接名和模型名区分。常规输入 `input_tokens`、缓存输入 `cached_input_tokens` 和输出 `output_tokens` 可相加。`reasoning_tokens` 已包含在输出中。生成端点只返回总数时记为 `unclassified_tokens`。
* 缺少用量报告的响应计入 `missing_usage`。流提前终止时，缺失的输入和输出按每 3 个 UTF-8 字节约 1 个 token 估算，分别记入 `estimated_input_tokens` 和 `estimated_output_tokens`。审计表只保存计数，不保存请求或响应内容。
* MFocus 按 `AUDITED_TOOLS` 中的工具分别统计 `success` 和 `failure`。MSpire 按 `mspire / search` 记录页面、分类和初始关键词检索。伪分类内的两次并行查询合计一次。
* 聊天服务每小时清理一次。`MAICA_KEEP_USAGE` 表示包含今天在内的保留天数，设为 `0` 时永久保留。

## 验证

```bash
python -m pytest -q
python -m ruff check maica tests examples
python -m compileall -q maica tests examples
python -m pip check
```

测试必须保持离线、确定且无外部副作用。需要模型、Milvus 或 SSH 的检查放在 `examples/`，不要以 `test_*.py` 命名。涉及数据库的测试默认使用内存 SQLite，并在 `finally` 中恢复 `DatabaseUtils` 的全局工厂。需要独立连接的并发事务测试使用 `tmp_path` 下的 SQLite 文件。

## 发布检查

版本来源仅为 `maica/env_basis` 的 `MAICA_CURR_VERSION`。新增或修改数据库结构时，必须新增幂等迁移并同步提升版本；不要修改已发布迁移的触发版本。构建后应执行 `twine check` 并检查 wheel 只包含 `maica*` 包、`env_basis` 和两种 SERP 二进制。

视觉 URL 仍由模型服务实际抓取。外部请求只能通过顶层 `vision` 字段提交图片；特别是 `chat_session=-1`，不得接受历史项内嵌的图片 URL 或模型图片内容块。`MAICA_MVISTA_TRUSTED` 支持主机名、IP、CIDR、`!` 拒绝规则及 `!*` 默认拒绝；主机规则校验与模型服务实际抓取之间仍存在 DNS 变化窗口，因此还应在网络层阻断模型容器访问云元数据、数据库和管理网段。预编译 SERP 二进制属于独立外部组件，升级时应核对其来源和校验值。

认证日志只记录访问令牌的 SHA-256 短指纹、长度、账号标识和密码长度，并区分令牌解析、账号查找与密码校验阶段。该信息可用于关联客户端请求和排查填错凭据，但不能代替客户端原始输入；不要恢复完整令牌或明文密码日志。
