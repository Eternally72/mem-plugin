# MCP 接口

通过 MCP Streamable HTTP 提供记忆操作。数据库工具调用统一的 NoteAPI，响应保留结构化记忆、检索通道和来源信息。个人画像工具读写配置中的 Markdown 文件。

## 连接与身份

宿主配置 MEM_PLUGIN_MCP_URL 和 MEM_PLUGIN_MCP_TOKEN，或添加 Authorization: Bearer 请求头。Token 不放在 URL 或工具参数中。无效凭证返回 401，session ID 不能替代凭证。

该凭证映射到服务端 MEM_PLUGIN_USER_ID、MEM_PLUGIN_AGENT_ID、MEM_PLUGIN_NAMESPACES 与 MEM_PLUGIN_DOMAINS。工具中的 namespace 必须位于白名单；未授权分组拒绝访问。省略或 null 的 namespace 使用服务端绑定值，普通入口为 MEM_PLUGIN_NAMESPACES 的首个值（默认 default），测试入口为本轮独立空间。显式 namespace 仍检查白名单。默认 scope 为 agent_private；domain_shared 还需领域授权。

GET /health 不要求 Token，只表示进程存活。没有重复的 REST CRUD 入口，也没有 stdio。

## 工具

默认使用[三层会话记忆](session-memory.md)。`memory.record` 允许在顶层或 `source_ref` 中注明会话与发言，两处同时提供时值应一致。`attributes.title` 提供标题，`attributes.entities` 提供有原文依据的实体，`attributes.signal` 表达待核对的偏好。旧客户端仍可只传 `content`。

`memory.search` 的 `memories` 始终包含可访问的 L0 卡片。`connections` 返回 L1 线索，`profiles` 返回相关且生效的 L2 画像。`level=1/2` 只查相应层级及其证据，`level=3` 在会话模式下无效。画像文件不可读时，`profile_unavailable` 表示此次跳过 L2，其他层仍可用。

| 工具 | 必填参数 | 其他参数 | 返回 |
| --- | --- | --- | --- |
| memory.record | content | namespace（可省略）、scope=agent_private、domain=general、memory_type=event、idempotency_key、attributes、domain_payload、source_ref、occurred_at、valid_from、valid_until、expires_at、related_ids、session_id、turn_id | Memory |
| memory.get | memory_id | namespace（可省略） | Memory |
| memory.search | query | namespace（可省略）、limit=20、mode=hybrid、scope、domain、level、memory_type、occurred_after/before、as_of、attributes、domain_payload | memories、mode、degraded_reasons、connections、profiles、group |
| memory.feedback | memory_id、action | namespace（可省略）、content、idempotency_key | action、memory、可选 replacement |
| memory.forget | memory_id | namespace（可省略） | deleted 布尔值 |
| memory.archive | memory_id | namespace（可省略）、repair=false | 校验并提交后的 Memory |
| memory.restore | memory_id | namespace（可省略） | 恢复后的 Memory |

Memory 保留 ID、正文、namespace、scope、层级、类型、领域、置信度、版本、生命周期与 Embedding 状态，以及系统/事实时间；读取或搜索派生节点时返回直接 source_ids。未知事实时间为空。内部用户身份不需要由 Agent 传入。

record 在 Note、Audit、Outbox 提交后返回，embedding_status=pending 不等于已经向量化。同一用户/namespace/Agent 下，同一幂等键和同一输入复用记录，不同输入冲突。正文去除两端空白，默认最多 16000 字符；结构化字段各自最多 16000 个 JSON 编码字符，要求有限 JSON 对象。基础准入拦截明确的私钥、Bearer 凭证和结构化密钥字段；这不是完整敏感信息识别器。时间必须带时区，未知值保持空。

`related_ids` 可传最多 8 个当前可见且活动的原子记忆 ID。服务在写入事务中创建 `related_event` 关系，任一目标不可用时整次写入回滚。幂等指纹包含去重排序后的 ID。可用字符串数组 `attributes.aliases` 和 `attributes.topics` 标注别名与主题。纠正时保留这两个字段和原有 `source_ref`，不自动转移旧关系。

search 默认 hybrid，词法和向量召回后按 RRF 融合。mode=keyword 使用 FTS/子串/trigram，mode=literal 使用字面子串；limit 为 1～100，空查询无效。模式、结构化与时间过滤、中文支持、降级语义见 [retrieval.md](retrieval.md)。缺少 Embedding Key 时仍可正常使用关键词检索，响应明确给出原因。

Memory 补充 attributes、domain_payload 与 source_ref；搜索条目还包含 score、channels 和 channel_scores。score 是融合与本地调整后的排序分数。按返回顺序使用结果，可选模型重排分数单独列在 channel_scores.rerank 中。图扩展路径见 path 和 path_relations，复核提示见 review_reasons。group 只引用当前响应内的证据 ID。直接 record/get 的 score 为空、channels 为空。派生结果仍保留直接 source_ids。模型请求期间失效或版本变化的候选不返回。

以下派生条目和 L3 规则适用于 `legacy` 模式。

Memory 另包含 context、context_revision、is_dirty。context 是自动关系产生的可追溯标注，不替代 content；is_dirty 表示派生内容等待重新整合，Worker 已支持自动刷新。memory.get 的 relations 返回最多 100 条双方可见的语义关系及其方向、confidence、context_note 和 created_by_event；其他操作的 relations 默认为空。自动边不包括 supersedes。

get/search 的派生条目包含 atomic_source_ids（递归去重的 L0 来源）和 conflict_resolution（该版本的冲突/不确定性处理说明），source_ids 表示直接来源。L0 的 atomic_source_ids 是自身 ID。来源按生成时的 source_version 快照解析，不根据最新子节点内容重写历史。memory.forget 删除明确派生目标后保留无正文的 UUID 标记，防止相同自动分组身份被后台重建；需要遗忘事实本身时定位原始 L0。来源、版本与整合状态见 [数据模型](memory-data-model.md)。

L3 推断仅在本地通过 `profile-review` 审核。未经确认、已拒绝或证据已失效的 L3 无法通过 search 或 get 读取。MCP 的反馈、归档和恢复工具仅供 L0～L2 使用。个人和运行画像的 Markdown 工具保留各自的凭证边界。

反馈操作如下。

- confirm：清除 needs_review 并记录确认时间，不覆盖原文，也不自动恢复 stale 状态。
- reject：将目标及依赖其内容的派生记忆标记 stale。
- correct：要求 content，为原始 L0 创建新事实，返回 replacement 的新 ID；原事实保留并标记 stale，派生结果失效。同一纠正幂等键可安全复用；需要继续纠正时使用最新 replacement ID。

forget 同步删除目标的纠正链及依赖它的派生记忆，清理相关版本、关系、向量、Outbox 和旧 Audit，保留不含正文的删除审计。其他无关来源节点保留。不存在或不可见时 deleted=false；失败回滚，不返回伪成功。该承诺覆盖本系统数据库，不代表数据库物理介质、WAL 或外部备份已安全擦除；归档文件及同键临时文件也在成功返回前清理；文件删除失败时保留数据库原始数据，操作失败，可重试。

旧的五个下划线工具名称及正文覆盖语义已经退役，请客户端重连并重新发现工具。

Memory 另返回 expires_at、archived_status、needs_review、last_decay_at、restored_at。归档从普通搜索移出，get 按 ID 仍可追溯。restore 校验副本后恢复，过期/被否定/dirty 的事实保持 stale；缺失或损坏副本返回 archive_error，可明确使用 archive 的 repair=true 重建。恢复不覆盖原始事实。完整语义见 [生命周期](memory-lifecycle.md)。

## 个人画像

只有部署者的 `MEM_PLUGIN_MCP_TOKEN` 可以编辑其个人画像。作为 quant-benchmark 子模块运行时默认保存到仓库根目录的 `.mem-plugin/USER.md`，独立运行时使用服务账号的 `~/mem-plugin/USER.md`。可用 `MEM_PLUGIN_USER_PROFILE_PATH` 指定其他路径。

| 工具 | 参数 | 返回 |
| --- | --- | --- |
| `memory.profile.get` | 无 | `markdown`。文件缺失时为空字符串 |
| `memory.profile.patch` | `section`、`action`、按操作提供 `content` 或 `old_content` | `markdown`、`changed` |

`section` 为「沟通偏好」「工作偏好」或「长期约定」。`add` 提供一条单行的 `content`，`update` 提供旧条目的完整 `old_content` 和新 `content`，`remove` 提供 `old_content`。条目文本省略列表符号。新增相同条目返回 `changed=false`，更正或删除时找不到唯一旧条目会返回 `conflict`，此时先重新读取画像。其他栏目和手写备注留在原文件中。

## 运行画像

`memory.run_profile.get` 和 `memory.run_profile.patch` 使用相同的参数和返回格式。服务根据评测凭证选择本轮的 `<run-id>/USER.md`，调用方无需传入文件路径。作为 quant-benchmark 子模块运行时，画像保存到仓库根目录的 `.mem-plugin/<run-id>/USER.md`。

## 错误

invalid_input、not_found、access_denied、conflict、storage_error、provider_error、archive_error 转换为 MCP ToolError。错误不暴露 SQL、Key 或堆栈。查不到与看不到某个 ID 不泄露其内容。

FastMCP Client 默认对工具错误抛异常；设置 raise_on_error=False 时检查 is_error。写入超时可能已经提交，使用原幂等键核对，不盲目创建新请求。
