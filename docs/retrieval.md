# 检索契约与实现

记忆引擎提供有界的关键词、向量及 RRF 融合检索。实现位于 Engine 的 `services/retrieval.py`；SQL 与模型 HTTP 请求分别由基础设施适配器执行。MCP 只转换参数与响应。

## 模式与数据流

默认 `session` 只对 L0 生成词法和向量候选。重排后在一致的数据库快照内复核并补充 L1、L2 证据。直接查询上层时不发送外部模型请求。详见[三层会话记忆](session-memory.md)。


| mode | 行为 | 外部请求 |
| --- | --- | --- |
| hybrid（默认） | 词法候选与 Query Embedding 余弦召回经 RRF 融合 | 使用配置的百炼或 TEI 后端 |
| keyword | PostgreSQL FTS、子串与 pg_trgm，或 SQLite FTS5 BM25 与子串回退 | 不生成 Query Embedding |
| literal | 大小写不敏感的精确子串，候选按更新时间倒序 | 不生成 Query Embedding |

三种模式都会应用身份、scope、领域、层级、类型、有效时间、发生时间与 JSONB 条件。若启用可选 Rerank，三种模式都会对候选执行重排；默认关闭。

```mermaid
flowchart LR
    A[查询与过滤] --> B[SQL 范围内词法召回]
    A --> C[Query Embedding]
    C --> D[SQL 范围内向量召回]
    B --> E[RRF 去重融合]
    D --> E
    E --> X[时效排序]
    X --> F[复核后可选 Rerank]
    F --> G[重新核对当前可见性和版本]
    G --> I[按剩余预算附上画像与实体线索]
    I --> H[内容、来源、通道、分数、降级原因]
```

每个通道候选预算为 `max(limit, RETRIEVAL_CANDIDATE_LIMIT)`，上限 200；结果 limit 为 1～100。RRF 按各通道排名计算 `sum(1 / (k + rank))`，不相加原始相似度。Node ID 去重，同分按 UUID 确定顺序。TEI 默认重排融合后的前 8 条，可用 `RETRIEVAL_RERANK_MAX_CANDIDATES` 修改。未被重排的候选保留原相对顺序。

候选在 SQL 内应用 user/namespace/scope 等过滤后才 LIMIT；不会跨用户取 Top-K 再过滤。模型调用不持有数据库事务。模型调用结束后重新检查候选状态和版本，避免已删除、失效或版本变化的旧候选被返回。操作完成后的并发变更仍需调用方按需重新读取。

## 中文、精确字段与时间

FTS 使用 PostgreSQL `simple` 配置、`websearch_to_tsquery`、`ts_rank_cd` 和 GIN；它不是 BM25，也不提供中文分词。中文由转义后的字面子串和 pg_trgm 补充，词法排名依次考虑子串命中、FTS 排名、trigram 相似度和更新时间。百分号、下划线和反斜线不会变成子串通道中的通配符；keyword/hybrid 的 FTS 部分仍支持其查询语法。

SQLite FTS5 以连续汉字二元组及英文、数字词建立索引。查询仅拼装最多 64 个加引号的规范化词，抑制长问题中只靠“活动”等通用词产生的命中。完整子串优先，随后按 BM25 排名。无匹配、短词或没有 FTS5 时使用子串回退。PostgreSQL 保留原生全文与 trigram 排序，在整句无命中时补充词法回退。两个后端都支持通过 `attributes.aliases` 精确查找别名。启用向量检索时，SQLite 在当前授权范围内计算精确余弦距离，适合本地数据量。

`attributes`、`domain_payload` 使用 JSONB 包含匹配，适合实体、订单 ID、金额等精确条件。金额应沿用调用方既定表示，JSON 数值与字符串不同。`occurred_after/before` 是含边界的发生时间范围；未知发生时间不匹配这些条件。时间必须带时区。

`as_of` 默认当前 UTC，过滤 `valid_from <= as_of < valid_until`（空边界不限）。它只判断当前节点的有效区间，不是历史版本快照。只返回 active 节点。`get` 仍可读取可见的 stale 节点以核对历史。

真实中文小语料、结构化过滤和租户隔离已通过 PostgreSQL 集成测试；尚未完成真实模型语义效果、中文分词需求或大数据性能评测。当前保持较小候选预算，不据此声称召回率已达标。

## 降级与观测

Embedding 关闭或百炼缺少凭证时，hybrid 返回 `mode=keyword`、`embedding_not_configured`。查询 Embedding 失败返回 `embedding_unavailable`，向量存储失败返回 `vector_unavailable`，原文仍可经关键词检索。可选重排缺少配置或失败分别记录 `rerank_not_configured`、`rerank_unavailable`，保留融合排序。词法存储失败时会返回错误。

结果保留 `source_ids`、调整后的 `score`、`channels`、`channel_scores`。词法通道值为排名，向量通道值为余弦距离，重排值为模型分数；不同通道原值不可直接比较，RRF 分数也不是置信度。literal 未重排时仍以原候选顺序返回。

Trace 记录词法召回、查询向量、向量召回、融合、可选重排的独立 Span，以及候选数、模型、用量、耗时和降级原因。正文、查询、Prompt 与密钥不写入 Trace。

## 旧版证据与扩展

以下主题分组和图扩展仅在 `legacy` 模式运行。

- `keyword` 和 `hybrid` 可使用以下扩展。`literal` 仍按原文查找，不扩展、不去重、不做时效加权。
- 开启 `RETRIEVAL_GRAPH_ENABLED` 后，取前 5 个 L0 种子，每个节点最多 5 个邻居、最远两跳。每跳复用访问、时间及业务过滤。语义、共同实体和关联事件可双向遍历，因果与时序只沿记录方向，矛盾、替代和层级边不参与传播。个性化 PageRank 阻尼系数为 0.8，最多 64 次迭代。超出 100 毫秒计算预算、未收敛或存储异常时退回直接命中。该预算在每跳后检查，不中断正在执行的 SQL。
- 查询点名非默认领域时优先选一个 L2 分组，否则尝试 `attributes.topics` 中的 L1 标签。标签最少两个字符。每组限同一范围和领域，选取 2～8 条有效 L0。返回的 `group` 含层级、标签和响应中的来源 ID，不写入摘要副本。调用者的结果上限继续生效。
- 规范化正文和同一来源均只计一次。来源依次取 `source_ref` 中的 `turn_id`、`event_id`、`job_id`、`source_id` 或 `submission_hash`，可带 `session_id` 区分会话。缺少来源的记录仍能直接查到和参与主题整理，但不计入领域或画像的独立证据。来源由宿主提供，服务无法验证叙述的真实性。
- `RETRIEVAL_LIFECYCLE_ENABLED` 默认启用。当前检索按记忆类型、记录或最近确认时间、置信度与重要性加权，保留最强直接命中在扩展结果之前。指定 `as_of` 时跳过加权。重排可调整最终顺序。`review_reasons` 标明长期未确认、低置信度或已有复核标记。
- 重排前后复核范围、状态、版本和经过的路径。派生结论的任一来源不可见、失效、待更新或版本发生变化时，整条结论退出召回。最后按正文和原始来源去重，避免同时返回摘要与相同的原文。
