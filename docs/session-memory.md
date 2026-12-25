# 三层会话记忆

默认 `MEM_PLUGIN_MEMORY_ARCHITECTURE=session`。核心规则来自 Lepus Agent 的会话引擎（`a030433`）。插件使用自己的数据库、授权和 MCP 接口，不读取 Lepus 的聊天记录和配置。

| 层级 | 如何产生 | 如何核对 |
| --- | --- | --- |
| L0 会话卡片 | Agent 显式写入，或宿主整理同一会话已获授权的用户原话。保留计划、条件、时间、类型及版本。 | `memories` 中的 ID 可交给 `memory.get`。未知会话的旧笔记仍可查。 |
| L1 跨会话线索 | 在当前可见的卡片中匹配同类型、同名实体。至少两个会话，优先取不同会话，最多三条。 | `connections[].sources` 给出会话、ID、版本和时间。同名只提供查找线索，不能据此替另一会话补全指代。 |
| L2 长期画像 | 以手写文件、本人声明、人工确认、独立的本人证据为优先顺序，从 L0 直接计算。 | `profiles[].sources` 指明采用的卡片。通过对应的 profile 工具读取原始 Markdown。 |

## 通过 MCP 写入和查找

同一凭证代表同一访问范围。为两次真实对话使用不同的 `session_id`。会话 ID 只用于溯源，权限仍由凭证、用户、空间、Agent 和范围控制。下列两个对象分别作为两次 `memory.record` 的参数。

```json
{"content":"我家在杭州。周六打算坐飞机回去。","memory_type":"plan","session_id":"chat-a","turn_id":"u2","attributes":{"title":"回家计划","entities":[{"type":"place","name":"杭州"}]}}
```

```json
{"content":"我搬到了杭州。","memory_type":"event","session_id":"chat-b","turn_id":"u1","attributes":{"entities":[{"type":"place","name":"杭州"}]}}
```

`memory.search` 传入 `{"query":"杭州","limit":3}` 可同时看到卡片与线索。仅有「周六去那边」时，传入「杭州」标签也无法建立连接。实体类型限 `project`、`person`、`place`、`organization`、`work`。名称需出现在原文，按 NFKC、大小写折叠和词边界匹配。多个名称、同名多义或剩余预算不足时跳过自动展开。

- 不传 `level` 时，先召回 L0，再在同一份有效证据上组织线索和相关画像。实体查询至多检查 16 个名称与类型组合，每个目标至多检查近期 64 条记录。
- `level=0` 只查卡片。指定 `level=1` 或 `2` 时直接查线索或画像，不请求向量或重排服务。两者都返回相应证据卡，数量受 `limit` 限制。`literal` 只适用于 L0。
- `feedback` 纠正会产生新 ID，旧引文与旧审批不移交给新内容。遗忘会清理原文及索引。归档、失效、撤回或失去权限的来源不能继续支撑线索和画像。

## 受信任的宿主如何整理对话

独立 MCP 服务看不到整个会话。宿主确定授权、发言角色和会话边界，将已完成的用户发言交给本地 Python 的 `memory.consolidate(access, session_id, turns, episodes=...)` 或下方命令。每次最多 24 轮、24,000 个 UTF-8 字节，每轮至多支持三张卡。使用可选的 `stated_at` 时，所有发言须带按时间排序的 ISO 8601 时区时间。未提供时间时使用写入时刻。

以下示例使用合成数据，会写入当前配置的数据库。在插件目录执行。

```bash
uv run --no-sync mem-plugin session capture <<'JSON'
{"session_id":"demo-a","turns":[{"turn_id":"u1","user":"我家在杭州。"},{"turn_id":"u2","user":"周六打算坐飞机回去。"}],"episodes":[{"title":"回家计划","kind":"plan","sources":[1,2],"entities":[{"type":"place","name":"杭州"}]}]}
JSON
```

已提供 `episodes` 时不调用提取模型。省略该字段并指定 `capture --extract`，或通过 Python 传入 `episodes=None`，会将本批用户发言发送给插件配置的 LLM，单批调用一次。调用期间不持有数据库锁。来源序号从 1 开始，必须唯一且有序。可选的 `quotes` 要与来源逐一对应且能在原话中唯一定位为完整句。正文直接拼接原话，保存来源位置和原始发言摘要值。模型生成的自由摘要不能替换正文。校验失败整批回滚。纯假设跳过。敏感内容过滤有局限，宿主应在发送前脱敏。

## 画像如何生效

`memory_type=preference` 的卡片可带 `attributes.signal`，例如 `饮品=红茶`。整理输入中的 `kind=preference` 和 `signal` 采用同一规则。完整原话须能证明是本人持久偏好。仅从当前 Agent 的私有证据形成画像，临时任务、计划和他人的选择不计入。实际判断采用保守的中英文规则。

- 受信任的宿主输入中，两次不同会话的不同表达支持同一偏好时，状态为 `supported`。例如「我喜欢红茶」与「我平时选择红茶」。明确的长期调整可标为 `updated`。后来的相反证据会暂停先前自动推断。
- 普通 MCP 笔记仅能提出 `inferred` 候选。两份独立证据经本地审核才可成为 `confirmed`。拒绝对同一偏好持续有效。声明、审批和宿主原话导入均未注册为 Agent 工具。
- 手写 `USER.md` 的 `键=值`、`键：值` 或 `键: 值` 会压制数据库同键画像。个人和运行画像分别由 `memory.profile.get`、`memory.run_profile.get` 读取。搜索不会回传文件正文，也不会把文件交给重排模型。自动推断不改写文件。
- 查询「我的偏好」或具体偏好键可查看生效项。使用以下本地命令检查包括暂停和待审在内的全部候选。确认或拒绝时使用刚刚列出的 ID。已变化的来源需要重新查看。

```bash
uv run --no-sync mem-plugin session profiles
uv run --no-sync mem-plugin session declare '回答语言=中文'
uv run --no-sync mem-plugin session confirm <候选ID>
uv run --no-sync mem-plugin session reject <候选ID>
```

## 升级与兼容

停止旧进程后再升级。SQLite 自动从 v1～v3 升到 v4，PostgreSQL 在插件目录执行 `uv run --no-sync alembic upgrade head` 到 `0013`。新表只保存卡片索引、实体及审核依据，不回放历史对话、不伪造会话、不重算已有向量。切换后重启 API、Worker 和 Scheduler，确保各进程使用同一模式。

`legacy` 仍可读取以前持久化的 L1～L3 和使用旧审核命令。只有该模式会执行旧图关联、分层整合及 PageRank。切换模式不会删除原始笔记。已有显式卡片、向量服务、重排、生命周期和命名空间隔离继续使用插件原有机制。会话采集时机、对话回放、工具执行记录、聊天界面和提示词组装由宿主管理。
