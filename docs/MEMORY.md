# AI 记忆库（Memory）

记忆与沙箱共用同一个 `AISB_HOME` 与同一个 SQLite 数据库（但表独立），设计目标是：**写入便宜、中文可搜、召回混合、上下文省 token、可导出迁移**。实现位于 `aisb/memory/store.py` 与 `aisb/memory/embeddings.py`，全部是纯标准库。

## 数据模型

每条记忆（`memories` 表）：

| 字段 | 说明 |
| --- | --- |
| `id` | `mem_…` 稳定 ID，上下文包里以 `[mem_xxx]` 形式出现，便于之后 `memory.forget` |
| `namespace` | 逻辑分区，默认 `default`；检索默认跨全部 namespace，可用 `namespace` 过滤 |
| `key` | 可选。同 `(namespace, key)` 唯一，重复 `put` 即更新（upsert） |
| `kind` | `fact` `preference` `episodic` `procedure` `artifact` `note` `entity` `task` 之一（默认 `fact`） |
| `content` / `summary` | 正文 / 摘要（缺省取正文前 140 字） |
| `tags` | 归一化（小写、去重、去空白）的字符串数组，检索时可用 `tags` 过滤 |
| `importance` | 0–1，默认 0.5；更新时取较大值，参与 FTS/LIKE 打分 |
| `source` | 来源标记（如文件路径、URL、工具名） |
| `meta` | 任意 JSON 对象 |
| `content_hash` | 正文 SHA-256 前 32 位，用于同 namespace 内去重 |
| `created_at` / `updated_at` | Unix 秒 |
| `expires_at` | TTL 截止时间；`ttl_seconds` 设置。默认检索排除过期项 |
| `access_count` / `last_accessed` | 读取时累加/更新 |
| `embedding` | 256 维 float32（`memory.embedding_dim` 可改），读写时自动维护 |

另有 `memory_links(src, dst, relation)` 存记忆间的**有向**关系（如 `caused_by`、`part_of`、`contradicts`）；`memories_fts` 是 FTS5 虚拟表 + 触发器，与 `memories` 自动同步。

## 写入：`memory.put`

```json
{
  "tool": "memory.put",
  "arguments": {
    "content": "用户偏好：回答用简体中文，代码注释用英文。",
    "namespace": "profile", "key": "user.lang.pref", "kind": "preference",
    "tags": ["preference", "language"], "importance": 0.9,
    "ttl_seconds": 0, "source": "chat:2027-01-01", "meta": {}
  }
}
```

规则：

- **空内容**报 `E_INVALID_INPUT`；非法 `kind` 报错并列出可选值。
- 带 `key` → 按 `(namespace, key)` upsert（`action="updated"`），合并 tags（并集）、importance 取大、TTL 取更晚者。
- 不带 `key` 且 `dedupe=true`（默认）→ 同 namespace 内相同正文且未过期的记录会被更新而非新增。
- 返回值：`{"memory": {...}, "action": "created" | "updated"}`。
- 可选 `embedding: [float…]`：调用方自带向量（例如外部 embedding 模型），长度需与 `embedding_dim` 一致；aisb 不做远程调用。

## 检索：`memory.search`

```json
{
  "query": "中文偏好", "namespace": "profile", "mode": "hybrid",
  "limit": 10, "tags": ["preference"], "kind": "preference", "include_expired": false
}
```

`mode`：

| 模式 | 行为 |
| --- | --- |
| `hybrid`（默认） | FTS5 + LIKE 回退 + 向量召回，RRF 融合 |
| `fts` | 关键词：FTS5 phrase（查询去空白后 ≥3 字符）→ 无命中时 `LIKE '%query%'` |
| `vector` | 仅 hashing 向量余弦（阈值 0.15 且至少共享 2 个维度） |
| `recent` | 忽略 query，按 `updated_at` 倒序 |

返回：`count`、`items[]`（每条含 `score`、`matched_by: ["fts","vector"]`、`expired` 等）、`total_scanned`。检索会更新 `access_count/last_accessed`。

### FTS5 索引

- 优先使用 SQLite 内置 **`trigram`** 分词器：对 CJK、代码标识符、路径等任意子串都能命中（如 `简体中文`、`snapshot_restore`），无需 ICU。
- 本机 SQLite 不支持 trigram 时自动退回 `unicode61`，此时 FTS 按词/空白分词，中文靠 `LIKE` 回退（`system.doctor` 的 `storage.fts_tokenizer` 会显示实际使用的分词器）。
- 查询去空白后少于 3 个字符（例如 `沙箱`）无法走 trigram phrase，自动回退到 `LIKE`。
- 排序用 `bm25(memories_fts, 4.0, 1.5, 1.0)`（正文权重最高，摘要其次，tags 最低）。

### 向量召回（hashing embedder）

`HashingEmbedder`（默认 256 维，`memory.embedding_dim` 可改）：

- 特征：CJK 字符 unigram `c1:` + 相邻 CJK bigram `c2:`；拉丁/数字/路径类词 `w:`（小写，最多 600 个）+ 长度 ≥4 的词的 3-gram `g3:`。
- 每个特征经 `blake2b` 哈希到某一维并带符号累加，最后 L2 归一化；存储为 float32。
- 余弦相似度阈值 `0.15`，并要求查询与记忆至少共享 2 个桶（查询只有 1 个非零桶时共享 1 个即可）——这是为了避免 `9911` 这类短查询因单桶碰撞误中无关记忆。
- 这是**零依赖的语义近似**，不是神经网络嵌入：对模糊词形、中文近义子串有效；真正的跨语言/强语义召回请通过 `put(embedding=…)` 注入外部向量，或依赖 FTS 关键词。

### 融合（RRF）

```
score(m) = Σ_list  ( 1 / (60 + rank_list(m) + 1) + 0.02 * min(1, raw_score) )
```

`rank` 从 0 开始；FTS 与向量各贡献一份。融合后取前 `limit` 条。

### 过滤

- `namespace`、`kind` 精确过滤；`tags` 为 AND（每条都要出现在 `tags` JSON 里）。
- `include_expired=false`（默认）排除 `expires_at <= now`。

## 上下文包：`memory.context`

```json
{"query": "部署回滚流程", "budget_tokens": 1200, "limit": 20}
```

- 内部执行一次 `hybrid` 检索，把结果拼成可直接粘进提示词的文本：

  ```
  # Memory context for: 部署回滚流程
  - [mem_ab12] (ops/procedure; score=0.03279 tags:deploy) 回滚时先执行 pkg.rollback …
  ```

- 预算按 `token_estimate` 累计（启发式：每个 CJK 字符约 1 token，其余字符约 3.6 字符 1 token，再加 1）；超出预算的条目不再加入；若第一条就超预算，会截断到剩余预算（至少保留 80 字符）并标记 `truncated=true`。
- 返回：`text`、`tokens_estimate`、`budget_tokens`、`used`（采用条数）、`items[]`（id/score/truncated/content）。
- `budget_tokens` 限制在 100–32000；默认来自 `memory.default_budget_tokens`（1600）。

## 维护操作

| 工具 | 说明 |
| --- | --- |
| `memory.get {id}` 或 `{namespace,key}` | 取单条并累加访问计数 |
| `memory.list {namespace,kind,tag,limit,offset}` | 分页列表（含过期项，按更新时间倒序） |
| `memory.forget {id}` / `{ids}` / `{namespace,key}` | 按 ID 或 key 删除；**不提供按 namespace 批量清空**，防误删 |
| `memory.link {src,dst,relation}` | 建立有向关系（两端都必须存在） |
| `memory.related {id}` | 列出指向/被指向的关系记忆 |
| `memory.consolidate` | 删除过期项、删除同 namespace 同 hash 的重复项（保留 rowid 最大者）、`FTS optimize`、`PRAGMA optimize` + `incremental_vacuum`；返回 `expired_removed`、`duplicates_removed` |
| `memory.stats` | 总数、过期数、按 namespace/kind 计数、FTS 分词器、向量维度、DB 大小、链接数 |
| `memory.journal {limit}` | 最近 `memory.*` 事件（created/updated/forget/import/consolidate）时间线 |

## 导入导出

`memory.export {namespace?, fmt:"json"|"jsonl"}`：

- JSON：`{"version":1,"exported_at":"…","count":N,"memories":[{id,namespace,key,kind,content,summary,tags,importance,source,meta,created_at,updated_at,expires_at,access_count,last_accessed,content_hash,embedding:null}]}`
- JSONL：每行一条记忆对象。
- **不导出 `embedding`**（置 null），导入时按当前 embedder 重建，保证跨维度/跨版本可迁移；`expires_at` 字段保留在文件里，但导入不恢复 TTL（导入即长期有效）。

`memory.import {data, namespace?, on_conflict:"skip"|"overwrite"}`：

- `data` 可为 JSON 字符串（整段对象/数组/JSONL 文本）或对象数组（MCP/HTTP 场景）。
- 同 namespace 内内容 hash 已存在：`skip`（默认）跳过并计入 `skipped`；`overwrite` 删除旧条目后写入新条目。
- 返回 `{imported, skipped, total}`。

## 存储与性能

- 单库 SQLite，WAL 模式，记忆读不会阻塞沙箱写入。
- 检索是“全表取最多 5000 条算余弦”——个人/单机 Agent 规模（万条以内）足够快；更大规模请缩小 `namespace` 或改用外部向量库（`put(embedding=…)` 与 `embedding` 列已为此留好接口）。
- 过期记忆默认不可见，但直到 `memory.consolidate` 或显式 `forget` 才会从磁盘删除。
- 备份/迁移：直接拷贝 `AISB_HOME`（DB + `config.json`），或用 `memory.export`/`import`。

## 给 Agent 的使用建议

1. **只记可复用的结论**：用户偏好、项目事实、成功过的流程（`procedure`）、产物位置（`artifact`）。不要把命令的完整 stdout 写进记忆——放大文件并用 `artifact` 记路径。
2. **用 `key` 表达“同一件事的最新状态”**（如 `project.aisb.status`），避免堆叠过时事实。
3. **先 `memory.context` 再开工**：一次调用拿到预算内的背景，比多次 `search` 省 token。
4. **TTL 用于短期状态**（临时验证码、一次性下载链接），长期事实不要设 TTL。
5. **namespace 隔离场景**：`profile`（用户偏好）、`project.<name>`（项目事实）、`sandbox.<sid>`（沙箱相关笔记）、`default`。
6. **任务结束**写一条 `episodic` 总结“做了什么、验证了什么、什么没跑成”，比零散记录更有用。
