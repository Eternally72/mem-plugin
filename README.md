# mem-plugin

面向 Personal Agent 的独立记忆服务，提供基于 MCP Streamable HTTP 的持久化记忆接口。

系统以原子记忆为基础，结合语义关联、L0–L3 层级整合与混合检索，为 Agent 提供可追溯的历史信息。Python 服务通过 uv 在本机运行，默认使用 SQLite，也支持 PostgreSQL 与 pgvector。

[系统架构](#系统架构) · [使用指南](#使用指南)

## 系统架构

### 架构概览

系统采用分层架构，接入协议、记忆业务与基础设施实现相互分离。记忆引擎通过 Port 契约访问外部能力，依赖组装集中在 `bootstrap/`，支持通过 MCP 或 Python 应用调用。

```mermaid
flowchart TB
    Agent["Personal Agent · Memory Skill"] -->|"Streamable HTTP · Bearer Token"| API

    subgraph Service["mem-plugin"]
        API["API / MCP Server"] --> Engine["Memory Engine"]
        Worker["Worker"] --> Engine
        Scheduler["Scheduler"] -->|"创建周期任务"| Engine
    end

    Engine -->|"持久化 · 检索 · Outbox"| DB[("SQLite / PostgreSQL")]
    DB -->|"领取异步任务"| Worker
    Engine -->|"模型适配器"| Models["Embedding · LLM · 可选 Rerank"]
    Engine -->|"归档适配器"| Archive["文件归档存储"]
```

| 层次 | 对应模块 | 职责 |
| --- | --- | --- |
| 接入层 | `interfaces/` | MCP 工具、认证、参数校验、身份上下文与健康检查 |
| 记忆核心 | `engine/` | 记忆读写、纠正与删除、检索、关联、层级整合和生命周期管理 |
| 基础设施层 | `infrastructure/` | SQLite、PostgreSQL、检索、模型服务、Outbox、归档与观测数据存储 |
| 运行支撑 | `bootstrap/`、`config/`、`workers/`、`scheduler/`、`observability/` | 依赖组装、配置、任务执行、周期调度与 Trace / Span 上下文 |

运行时由 API、Worker 和 Scheduler 三个独立进程组成，共享所选数据库。API 提供同步记忆接口，Worker 消费 Outbox，执行向量生成、关联与整合，Scheduler 定期提交整合及生命周期任务。`start.sh` 统一管理三个进程。

### 记忆模型与处理流程

| 层级 | 记忆类型 | 内容 |
| --- | --- | --- |
| L0 | Atomic Note | 可独立理解和验证的事实、事件、计划或决策 |
| L1 | Topic Memory | 同一主题或局部事件的聚合 |
| L2 | Domain Memory | 跨主题的领域模式与稳定认识 |
| L3 | User Profile | 有持续证据支持的长期偏好、习惯与目标 |

检索时可以直接从当前有效的 L0 组织 L1 主题或 L2 领域证据，无需等待后台摘要。已有的持久化 L1–L3 仍通过版本化来源图追溯到 L0。数据库中的 L3 推断需要本地审核，独立于个人和评测轮次的 `USER.md`。会话回放、授权和提示词组装由宿主控制。

- **可靠写入**：原子记忆、Audit 与 Outbox 在同一事务提交，模型处理在后台执行。
- **混合检索**：向量与关键词候选通过 RRF 融合，支持时间及结构化字段过滤；向量服务不可用时可降级为关键词检索。
- **事实演进**：纠正产生新事实并保留原始记录；归档、恢复与删除使用独立操作。
- **访问隔离**：按用户、namespace 与 scope 限定访问范围；独立测试轮次使用各自的 namespace。
- **链路观测**：记录记忆操作、后台任务和模型调用的 Trace / Span，以及数据变更 Audit。

### Agent 使用协议

[Memory Skill](skills/mem-plugin/SKILL.md) 定义 Agent 的记忆使用流程：在已授权任务开始时召回背景，形成可复用结论后保存，最终结果可见后补充结果记忆。Skill 由 Agent 宿主加载，MCP 服务负责提供工具与执行记忆操作。

### 无模型检索与画像审核

关闭 `EMBEDDING_ENABLED` 和 `RETRIEVAL_RERANK_ENABLED` 后，检索仍能使用中文词法索引、别名、主题和领域证据。写入时可以提供 `attributes.aliases`、`attributes.topics`、`domain` 和 `source_ref.turn_id`。确有联系的原始笔记可以用 `related_ids` 连接。详见[检索规则](docs/retrieval.md)。

在插件目录下用部署者配置检查默认空间的待审 L3 推断。每行包含 ID、版本、内容及证据 ID。选择确认或拒绝之一，将占位符替换为列表中的值。

```bash
uv run --no-sync mem-plugin profile-review list
uv run --no-sync mem-plugin profile-review confirm <ID> <版本>
uv run --no-sync mem-plugin profile-review reject <ID> <版本>
```

指定其他已授权空间时，在 `profile-review` 后加 `--namespace <名称>`。只有当前待审版本可以处理。确认需要至少两条来源独立且仍有效的原始证据。来源失效或画像重新发布后，旧确认不再适用。拒绝会阻止同一自动分组 ID 重新发布。MCP 工具无法自行审批 L3，审核不会改写 Markdown。

## 使用指南

### 运行要求

- Linux 或 WSL，具备 Bash 环境。
- Python 3.12+ 与 uv。本地 SQLite 需要 Python 内置的 SQLite 3.38 或更新版本。
- 选择 PostgreSQL 的容器部署时需要 Docker 与 Docker Compose。
- 向量检索可连接百炼 Embedding 或本地 TEI。关联与层级整合使用配置中的 LLM。

以下命令均在仓库根目录执行。

### 1. 安装依赖

```bash
uv sync --locked --extra mcp --extra sqlite
uv run --no-sync python scripts/init_env.py
```

初始化脚本根据 [.env.example](.env.example) 创建或补全 `.env`，生成 MCP Token、数据库密码及连接地址，并保留已有配置。

### 2. 配置服务与模型

编辑 `.env`，填写所选提供商的 API Key，并确认服务地址与模型配置。

| 配置 | 说明 |
| --- | --- |
| `MEM_PLUGIN_MCP_URL` | Agent 访问地址，默认 `http://127.0.0.1:8000/mcp` |
| `MEM_PLUGIN_MCP_TOKEN` | MCP Bearer Token，由初始化脚本生成 |
| `MEM_PLUGIN_HOST`、`MEM_PLUGIN_PORT` | 服务监听地址，默认 `127.0.0.1:8000` |
| `MEM_PLUGIN_DB_BACKEND` | 默认 `sqlite`，使用 PostgreSQL 时设为 `postgresql` |
| `MEM_PLUGIN_SQLITE_PATH` | SQLite 数据库路径，默认 `data/sqlite/memory.sqlite3`，相对路径以插件目录为基准 |
| `DATABASE_URL` | 选用 PostgreSQL 时的本机连接地址 |
| `MEM_PLUGIN_USER_ID`、`MEM_PLUGIN_AGENT_ID` | 当前凭证绑定的用户与 Agent 身份 |
| `MEM_PLUGIN_NAMESPACES`、`MEM_PLUGIN_DOMAINS` | namespace 白名单与领域授权 |
| `MEM_PLUGIN_USER_PROFILE_PATH` | 个人画像文件。作为 quant-benchmark 子模块运行时使用仓库根目录的 `.mem-plugin/USER.md`，独立运行时默认 `~/mem-plugin/USER.md` |
| `EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY`、`EMBEDDING_MODEL`、`EMBEDDING_DIMENSION` | 百炼向量服务配置 |
| `EMBEDDING_ENABLED` | 设为 `false` 后使用关键词检索，暂停向量任务与基于向量的新关联 |
| `LLM_PROVIDER` | 支持 `deepseek`、`bailian` 和 `openai_compatible` |
| `MEM_PLUGIN_OPENAI_BASE_URL`、`MEM_PLUGIN_OPENAI_MODEL`、`MEM_PLUGIN_OPENAI_API_KEY`、`MEM_PLUGIN_OPENAI_TEMPERATURE` | 在插件自己的 `.env` 中设置记忆模型的接口地址、名称、密钥和温度 |
| `DEEPSEEK_LLM_BASE_URL`、`DEEPSEEK_LLM_API_KEY`、`DEEPSEEK_LLM_MODEL` | DeepSeek LLM 配置 |
| `BAILIAN_LLM_BASE_URL`、`BAILIAN_LLM_API_KEY`、`BAILIAN_LLM_MODEL` | 百炼 LLM 配置 |
| `RETRIEVAL_GRAPH_ENABLED` | 默认关闭。按已有 L0 关系进行两跳个性化 PageRank 扩展，独立于后台自动建图开关 `GRAPH_ENABLED` |
| `RETRIEVAL_LIFECYCLE_ENABLED` | 默认开启。结合重要性、置信度与时效调整当前查询的排序，不回写评分 |
| `RETRIEVAL_RERANK_ENABLED` | 可选重排开关，使用各自后端的独立配置 |

Embedding、LLM 与 Rerank 分别管理凭证。模型思考模式、超时和处理预算等参数见 `.env.example`。

关闭 Embedding 后，已有记忆及索引会保留。记忆仍可按关键词或 ID 读取，重排由自己的开关控制。新记忆无需排队生成向量。

`.env`、`data/` 和 `dev/` 仅保留在本地，不纳入版本控制。

#### 可选本地 TEI

在 `.env` 选择需要启用的后端。Embedding 和重排可以独立切换。

```dotenv
EMBEDDING_ENABLED=true
EMBEDDING_PROVIDER=tei
RERANK_PROVIDER=tei
RETRIEVAL_RERANK_ENABLED=true
```

样例中的 `TEI_EMBEDDING_*` 指向 `http://127.0.0.1:18081/v1`，模型为 `BAAI/bge-small-zh-v1.5`，维度为 512。客户端调用 `/v1/embeddings`，服务若返回模型名，该名称须与配置一致。`TEI_RERANK_*` 指向 `http://127.0.0.1:18082`，其 `/rerank` 服务应加载 `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`。启用认证时，在各自的 `*_API_KEY` 中填写本地 Bearer Token。TEI 默认重排融合召回的前 8 条，可用 `RETRIEVAL_RERANK_MAX_CANDIDATES` 修改。

切换后端时先停止使用旧配置的服务进程。PostgreSQL 执行 `uv run --no-sync alembic upgrade head`。SQLite 在启动时升级本地结构。按同一模型和维度重新启动 API 和所有 Worker，再为需要继续向量检索的笔记排队重算。旧向量保存在原模型空间，笔记仍可通过词法检索找到。

```bash
uv run --no-sync mem-plugin reembed --namespace default --limit 100
```

每次默认最多排队 100 条。已有新向量或已排队的笔记会跳过，Worker 在后台处理其余任务。将 `default` 换成实际数据库中的命名空间。

### 3. 启动服务

```bash
./start.sh
```

SQLite 首次启动自动初始化，旧库在启动时事务升级到版本 3。升级前请先停止旧版服务并备份数据库。支持 FTS5 时会为已有的有效笔记建立词法索引，无需重算向量。已建索引的库需继续使用带 FTS5 的 SQLite。数据库与诊断文件保存在 `mem-plugin/data/sqlite/`，归档按 `ARCHIVE_DIR` 保存。所有工具继续根据 MCP 凭证限制可访问的身份和命名空间。测试凭证各自对应独立命名空间。

切换数据库前先停止服务，并在 `.env` 中修改 `MEM_PLUGIN_DB_BACKEND`。两种数据库各自保留自己的数据和 MCP 凭证。续跑已有评测时使用该轮原来的数据库，切换后以新的 `run_id` 启动评测。

使用容器里的 PostgreSQL 时，设为 `postgresql`，填好 `DATABASE_URL`，再运行 `./start.sh --with-postgres`。脚本安装 PostgreSQL 依赖、启动容器并应用 Alembic 迁移。容器默认映射至 `127.0.0.1:55433`。使用已有 PostgreSQL 时，安装 `--extra mcp --extra postgres` 后运行 `uv run --no-sync alembic upgrade head`，再执行 `./start.sh`。

### 4. 验证

启动器依次创建 API、Worker 和 Scheduler 进程，完成带认证的 MCP 工具发现后输出 `"status": "ready"`。

在另一个终端检查 HTTP 存活状态，并验证工具发现与只读搜索：

```bash
curl --fail http://127.0.0.1:8000/health
uv run --no-sync python examples/client.py
```

`/health` 仅表示 HTTP 进程存活。客户端示例中的搜索会按配置使用检索模型。

终端持续显示带进程角色和 Trace ID 的日志，文件默认位于 `data/runtime/`。从插件目录运行 `./stop.sh`，或在启动终端按 Ctrl+C，可正常停止 API、Worker 和 Scheduler。PostgreSQL 部署的数据库容器需要单独停止。

### 5. 连接 Agent

在 Agent 的 MCP 客户端配置中填写：

| 项目 | 配置值 |
| --- | --- |
| 传输方式 | Streamable HTTP |
| 服务 URL | `.env` 中的 `MEM_PLUGIN_MCP_URL` |
| 认证请求头 | `Authorization: Bearer <MEM_PLUGIN_MCP_TOKEN 的实际值>` |
| Skill | 加载完整 `skills/mem-plugin/`，包含 `SKILL.md` 与 `references/` |

远程访问时，通过 HTTPS 地址暴露 MCP，并配置对应的服务监听或反向代理。默认回环地址适用于同机连接。

服务提供以下工具；调用参数以客户端发现的 Schema 为准：

| 工具 | 功能 |
| --- | --- |
| `memory.record` | 提交一条原子事实、事件或决策 |
| `memory.search` | 检索相关记忆与来源 |
| `memory.get` | 按 ID 获取记忆详情 |
| `memory.feedback` | 确认、否定或纠正记忆；纠正返回新记忆 ID |
| `memory.forget` | 删除指定事实及相关副本 |
| `memory.archive` | 将记忆归档 |
| `memory.restore` | 恢复已归档记忆 |
| `memory.profile.get` | 读取已确认的长期用户偏好 |
| `memory.profile.patch` | 逐条新增、更正或删除个人画像条目 |
| `memory.run_profile.get`、`memory.run_profile.patch` | 通过评测凭证读写本轮画像 |

用户与 Agent 身份由服务端凭证绑定。通常省略工具参数中的 `namespace`，使用服务端默认空间。一次 `memory.record` 对应一条 Note，调用方负责区分可独立检索或纠正的事实。

部署者凭证可调用 `memory.profile.get` 和 `memory.profile.patch` 访问个人画像。读取空画像时返回空文本，首次保存时自动创建 `USER.md`。默认栏目为「沟通偏好」「工作偏好」「长期约定」。宿主加载 Memory Skill 后可以在个人会话开始时读取画像，并在用户明确要求保存、更正或忘记长期偏好时按条更新。[画像工具参数](docs/api.md#个人画像)

### 6. 隔离测试轮次

常驻服务可以在同一个 MCP URL 上为不同用户、服务或实验提供独立记忆。由运维端为每个标签签发一份凭证。

```bash
uv run --no-sync mem-plugin credentials issue --label research-round-a \
  --ttl-hours 168 --output data/credentials/research-round-a.json
```

客户端读取私有连接文件中的 URL，并在每次 MCP HTTP 请求中发送 `Authorization` Bearer 请求头。Token 在服务端绑定标签和命名空间。工具参数 `namespace` 可以省略，也可以使用凭证绑定的标签。服务拒绝其它空间。部署到其他机器可访问的地址时，使用 HTTPS，并将公开的 MCP URL 填到 `MEM_PLUGIN_MCP_URL`。

默认有效期为 7 天。轮换立即使旧 Token 失效，并保留标签对应的记忆。撤销后，该标签需要重新轮换才能访问。原有 `MEM_PLUGIN_MCP_TOKEN` 对应部署者自己的配置空间。

quant-benchmark 的轨迹凭证也可以读写绑定的运行画像。文件在父仓库的 `.mem-plugin/<run-id>/USER.md`，首次写入时创建。

```bash
uv run --no-sync mem-plugin credentials rotate --label research-round-a \
  --ttl-hours 168 --output data/credentials/research-round-a.json
uv run --no-sync mem-plugin credentials revoke --label research-round-a
```
