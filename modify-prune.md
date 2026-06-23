# CodeWiki 改造记录：从「全量文档生成」到「按 trace 的局部模块定位」

## 1. 背景与目标

**原始 CodeWiki**：读取整个代码仓库 → Tree-sitter 建依赖图（Phase 1）→ LLM 聚类成模块树（Phase 2）→ 多智能体逐模块生成文档（Phase 3）→ 汇总 `overview.md`。

**问题**：对大仓库（如 transformers，18,748 个组件 / 4,014 个叶子节点）这是**数小时级**的开销——瓶颈是 Phase 2 对每个组件**串行**调一次 LLM 生成摘要（实测外推 ~3.3 小时），Phase 3 更贵。

**本次目标**：给定一条漏洞 trace，输入是**漏洞触发位置**（trace 全路径上的节点——source / 中间 / sink 对应的组件），**判定这些漏洞点落在 CodeWiki 划分的哪个模块**，并产出与 CodeWiki 原生 `module_tree.json` 同结构的局部模块树。不跑全量，把时间从数小时压到**秒级**。

---

## 2. 核心思路：path-local 局部聚类

CodeWiki 的 `cluster_modules()` 本就接受任意 `leaf_nodes` 列表，那个数小时瓶颈来自“全量 4,014 组件 + 逐个串行摘要”。

**关键洞察**：只要把输入换成「**漏洞触发位置**(trace 全路径节点对应的组件)及其邻域的几十个组件」，**复用同一套** `format_cluster_prompt` + `call_llm` + `<GROUPED_COMPONENTS>` 解析，就是天然的局部聚类——**1 次 LLM 调用、秒级**，且产出的模块名是 CodeWiki 原生风格（非 deepwiki）。

> 种子(seed)= trace 图里**所有**节点(source / 中间 / sink)映射到的组件,不是只取 sink；sink 仅在最后用于强制定位与标注。

依赖图（Phase 1，70s）**构建一次并缓存**，所有 trace 复用，无 per-trace 成本。

---

## 3. 改动清单

### 3.1 CodeWiki 本体：`codewiki/src/be/cluster_modules.py`（新增函数，未改动原有全量逻辑）

| 函数 | 作用 |
|---|---|
| `_build_reverse_index(components)` | 构建 `组件 → 依赖它的组件` 反向索引，供邻域扩展与 sink 兜底 |
| `expand_local_neighborhood(seed_ids, components, hops, ...)` | 从种子（trace 各节点对应组件）出发，沿依赖图**双向 N 跳** + 同文件兄弟，收集局部组件集；受 `MAX_CLUSTER_PROMPT_TOKENS` token 预算约束 |
| `_format_components_compact(...)` | 紧凑格式化：每组件源码截断（默认 1200 字符），**超大类用签名+docstring+截断头**代替全源码，避免 prompt 膨胀拖慢 LLM |
| `_parse_grouped_components(response)` | 复用 CodeWiki 原生 `<GROUPED_COMPONENTS>` 解析（`ast.literal_eval`） |
| `_guarantee_assignment(must_assign, ...)` | **保证 sink 必被分配模块**：LLM 允许丢弃“非核心”组件，sink 可能落空 → 回落到“邻居票数最多的模块”，再不行用“文件名_module”单簇 |
| `cluster_local_path(seed_ids, ..., must_assign)` | 局部聚类主函数：邻域扩展 → 紧凑格式 → 1 次 LLM → 解析 → 保证 sink 归属。返回 `{local_components, modules, component_to_module}` |
| `local_module_tree(seed_ids, ..., max_depth)` | 产出**与 CodeWiki `module_tree.json` 同 schema** 的局部树 `{name: {path, components, children}}`；仅当子模块仍超 `MAX_TOKEN_PER_MODULE` 时才递归细分（与全量逻辑一致） |
| `find_in_module_tree(tree, component_id)` | 返回 sink 在树中的路径 `[root … 所在模块]` |

### 3.2 新增 `triage/` 包（驱动层，不依赖 CodeWiki 的 agent/LLM-聚类重链路）

| 文件 | 作用 |
|---|---|
| `llm_client.py` | 共享的 OpenAI 兼容客户端；端点从环境变量读（`LLM_API_KEY`/`API_KEY`、`LLM_BASE_URL`/`OPENAI_BASE_URL`，自动补 `/v1`；模型 `MAIN_MODEL`，默认 `gpt-5.4-mini`） |
| `locate.py` | **主入口**：加载缓存依赖图为 `Node` → trace 节点 FQN 映射组件 → `local_module_tree` → 输出每漏洞的局部模块树；支持 `--exp` 单实验 / `--root` 批量；**同邻域聚类结果按种子缓存**避免重复；可生成 `overview.md` |
| `overview.py` | 由 **README** 生成 `overview.md`，**复用 CodeWiki 原生 `REPO_OVERVIEW_PROMPT` + `<OVERVIEW>` 提取逻辑**（结构与原生一致），仅把 `repo_structure` 槽换成清洗后的 README |

> 说明：`classify.py / scoring.py / report.py / module_map.py / labeler.py / impact.py / batch.py` 是早期“业务影响判定”探索阶段的产物（曾用 deepwiki 的 `project_modules.json`）。**最终方案（locate + 局部聚类 + overview）不使用 deepwiki**，这些文件保留但不在主路径上。

### 3.3 输入(种子)与 FQN 映射规则

- **输入是「漏洞触发位置」**:`_trace_seeds`(`locate.py`)收集 trace 图里**所有**节点(source / 中间 / sink)对应的组件作为种子集,局部邻域从整条路径长出来,而非只从 sink。sink 仅额外用于 `must_assign`(强制定位)和 `sink_module_path`(标注落点)。
- trace 节点 `fqn`(如 `src.transformers.models.rag.retrieval_rag.LegacyIndex._load_passages`,方法级)→ CodeWiki 组件(类级 `…LegacyIndex`):**逐段去尾**直到命中依赖图的 key。
- `file_missing` 的退化节点(`fqn` 形如 `文件名:行号`,不在图里)→ 无法解析,标注 `note`,跳过。这是 trace 数据本身的局限。

---

## 4. 输出格式

输出目录由 `--out` 指定（本次用根目录 `out/`）：

```
out/
├── overview.md                                  # 仓库总览（README→CodeWiki 原生 prompt，1 次 LLM）
├── summary.json                                 # 全实验汇总：experiment → vulns[] → module_path
└── <experiment>/
    ├── locate_summary.json                      # 该实验的 漏洞→模块 索引
    └── module_tree__trace{i}__{sink}.json       # 每个 sink 一份局部 module_tree
```

每个 `module_tree__*.json`（**带 sink 上下文包裹，因下游自行消费**）：

```json
{
  "experiment": "...",
  "sink_component": "src.transformers.trainer.Trainer",
  "sink_file": "trainer.py",
  "sink_line": 3568,
  "sink_module_path": ["trainer_core"],          // sink 落在树里哪个模块
  "module_tree": {                               // 与 CodeWiki module_tree.json 同 schema
    "trainer_core": {"path": "...", "components": [...], "children": {}},
    "...": { ... }
  }
}
```

**与 CodeWiki 原生 `module_tree.json` 的差异**：
- 节点结构 `{path, components, children}` **完全一致**（已逐项校验，0 结构错误）。
- 外层多了 `{experiment, sink_component, sink_file, sink_line, sink_module_path}` 包裹——**有意为之**，便于下游按漏洞消费。CodeWiki 原生顶层直接是模块字典。
- `overview.md` 结构对齐 CodeWiki 原生（purpose / 端到端 mermaid 架构 / 核心模块引用）。

---

## 5. 用法

```bash
# 环境（OpenAI 兼容端点）
source .env
export LLM_API_KEY="$API_KEY" LLM_BASE_URL="${OPENAI_BASE_URL%/}/v1" \
       MAIN_MODEL=gpt-5.4-mini CLUSTER_MODEL=gpt-5.4-mini

# 一次性：构建依赖图（每仓库一次，已缓存于 output/dependency_graphs/）
#   python -m codewiki.src.be.main --repo-path <repo>

# 批量定位 + 生成 overview
python -m triage.locate \
  --root <数据集目录> --glob 'exp_*' \
  --graph output/dependency_graphs/<repo>_dependency_graph.json \
  --repo <仓库路径> \
  --out <输出目录>
```

参数全部参数化（`--root/--graph/--out/--repo/--hops`），凭据+模型走环境变量，**不绑定 transformers**。

---

## 6. 验证结果（5 个 transformers CVE，16 个 sink）

| 实验 | sink → CodeWiki 局部模块 | 耗时 |
|---|---|---|
| cve_2023_6730 / 7018 | `retrieval_rag.py` → `rag_retrieval`（各 2/4 解析，2 个 deprecated sink 不可解析） | 5–7s |
| cve_2024_12720 | `tokenization_nougat.py` → `nougat_tokenization` | ~4s |
| cve_2025_6051 | `number_normalizer.py` ×6 → `clvp_*`（1 次聚类 + 5 次缓存命中） | ~3s |
| cve_2026_1839 | `trainer.py` → `trainer_core` | ~12–24s |

**时间对比**：全量 Phase 2 外推 **~3.3 小时** → 局部聚类 **典型 3–6s/漏洞**（依赖图缓存 0.5s 复用）。

### 6.1 原始 CodeWiki（全量）vs 更新后（按 trace 局部）用时对比

下表针对 **transformers**（18,748 组件 / 4,014 叶子节点 / 53MB / 2,779 py 文件）。原始 CodeWiki 的 Phase 2/3 为**实测速率外推**（全量从未跑完，Phase 2 实测 ~4.3s/次串行 LLM 调用、26 桶、~2,800 次摘要调用后停止）；更新后为**实测**。

| 阶段 | 原始 CodeWiki（全量，预期） | 更新后（按 trace 局部，实测） |
|---|---|---|
| Phase 1 依赖分析 | ~70s（一次性，实测） | 同上，**构建一次并缓存复用**；triage 加载图+反向索引 **0.5s** |
| Phase 2 模块聚类 | **~3.3 小时**（~2,800 次串行 LLM 摘要 + 聚类，外推） | **不跑全量**；改为每漏洞 1 次局部聚类 LLM 调用 |
| Phase 3 文档生成 | **~3–5 小时**（逐模块多智能体递归，外推） | **整段砍掉**（不需要全仓库文档） |
| `overview.md` | 需先跑完 Phase 3 再聚合子模块 | README→原生 prompt，**1 次 LLM，~10s** |
| **端到端总计** | **≈ 7–10 小时**（乐观、无重试） | **≈ 49s**（5 实验 / 16 sink，含 overview） |

**单位成本对比**：

| 指标 | 原始 CodeWiki | 更新后 |
|---|---|---|
| LLM 调用数（全程） | 数千次 | 每漏洞 1 次（同邻域缓存）+ overview 1 次 |
| 每漏洞定位耗时 | —（无此粒度，需全量产出后查） | **3–6s 典型**（偶发模型尾延迟 12–24s） |
| 5 个 CVE / 16 sink 实测 | 不可行（数小时且易中途失败） | **48.8s**（含依赖图加载 0.5s + overview） |

> 量级：端到端从 **~小时级** 降到 **~秒级**，约 **2–3 个数量级** 的提速；代价是范围收窄为「sink 所在局部模块」而非「全仓库文档」。

---

## 7. 已知局限

1. **模块命名不确定**：局部聚类每次现起名，同一 sink 可能叫 `rag_retrieval` 或 `retrieval_rag_module`。**位置稳定，名字会变**。`path` 字段是确定性的，可作稳定键。
2. **deprecated/file_missing sink**：FQN 为 `文件名:行号`、不在依赖图中 → 无法定位。需要 trace 提供可解析的 FQN，或加“文件名+行号→组件”兜底（未实现）。
3. **依赖图跨文件解析偏稀疏**（40,483 边 / 18,748 组件），邻域扩展可能漏边；对“定位 sink 所在模块”影响小，对“影响范围”类分析才敏感。
4. **LLM 尾延迟**：`gpt-5.4-mini` 偶发单次调用很慢（同输入 4s vs 156s），非逻辑问题。

---

## 8. 目录说明：`output/` vs `out/`

- **`codewiki_modify/output/`**：**CodeWiki 自身**的工作目录（由 `config.py` 的 `OUTPUT_BASE_DIR='output'` 决定）。其中 `output/dependency_graphs/transformers_dependency_graph.json` 是 Phase 1 产物，**triage 的必需输入**；`output/docs/transformers-docs/` 是那次中途停止的 Phase 2 残留。
- **`<root>/out/`**：**triage 的最终产物**目录（由 `--out` 指定）。
