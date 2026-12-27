# 指标异常排查 Agent：混合检索与独立审查

## 已实现的扩展

原来的 ReAct 调查员继续负责理解问题、确定范围、查证据和提出根因。新增检索组件和独立审查员，不改变已有四种调查模式的含义。默认仍为单 Agent + BM25；在网页中可以选择检索方式和“独立审查与补查”。

| 组件 | 能力 |
| --- | --- |
| 手册检索 | SQLite FTS5/BM25、E5 向量余弦检索、RRF 排名融合；按内容哈希增量建索引；片段来源、偏移与版本可追踪 |
| 调查 Agent | 根据观察调用只读 MCP、Python 重算及 `search_runbook`；提出带引用的候选结论 |
| 审查 Agent | 使用独立上下文调用 `verify_claim`；同意，或带程序反馈退回补查 |
| 程序核验 | 再取来源、独立重算、核对版本与实际交付链；批准绑定本轮候选和证据摘要 |
| 记录与界面 | 保存调查、检索、审查轨迹；分别统计两种 Agent 的模型调用；下载完整 JSON |

手册和历史案例只能提供查证线索，不能直接证明本轮根因。审查员不能改写来源、自己签发核验结果或替调查员宣布根因。

## 框架和工具

```mermaid
flowchart TD
  Q[用户问题] --> P[准备本轮状态]
  P --> R[BM25 / 向量 / RRF 检索]
  R --> I[调查 Agent]
  I --> T[MCP 取证 / Python 重算 / 主动检索]
  T --> I
  I -->|候选根因与引用| V[审查 Agent]
  V --> A[verify_claim：来源复查与独立重算]
  A --> V
  V -->|退回补查| I
  V -->|批准绑定当前证据| G[最终程序校验]
  G --> O[带证据的结论]
  V -->|来源变化或预算耗尽| U[待补证据]
```

仅 `submit_finding` 在开启团队模式时进入审查。澄清、手册答复和主动停止保留原流程。单 Agent、规则和含缓存链的规则基线均可继续对照。

MCP 工具由实际 Server 通过 `tools/list` 公布 Schema：

- `read_metric_evidence`：读报表、发布、执行、页面交付、缓存与文件等只读记录。
- `lookup_nyc311_import_batch`：读本地导入批次。

程序本地工具通过 Function Calling 暴露：

- 调查员：设定范围、修订假设、`replay_metric`、`search_runbook`、提交结论、澄清与停止。
- 审查员：`verify_claim`、`approve`、`request_recheck`。

`verify_claim` 内部会再次调用 MCP，但它本身是 Host 的复合核验工具。并非每个 Function Calling 工具都是 MCP 工具。

## 审查如何验证真实性

1. 审查上下文只包含候选结论、范围、证据与参考手册，不传调查员的决策过程。
2. 程序按依赖顺序重新读取已授权的原始证据。缓存键必须来自页面；文件必须是实际交付文件，不能拿当前执行输出文件替代。
3. 对重新取得的原始记录独立重算，不把调查员保存的 replay 当成新测量。重算被篡改、引用不全或根因不符都不能通过。
4. 原始记录与调查快照不一致时标记 `stale`，停止确认，要求重新发起调查。
5. 核验成功才签发 `verification_id`。批准必须引用这个 ID，并绑定本轮调查 ID、场景、范围、事实和候选结论的 SHA-256 摘要。改动相关内容，原批准失效。
6. 最多两轮审查，每轮四次审查模型调用；调查员仍受 16 次决策预算约束。无法通过时返回证据不足。

审查员与调查员使用同一模型接口，角色和上下文分离；这不意味着模型错误彼此独立。可靠性约束主要来自来源复查与程序校验。

## 本机运行

在 `.` 运行：

```powershell
.\Start-Agent.ps1 -WithRag
```

这个参数会启动本地 CPU 嵌入服务、检查或补建向量索引，再启动网页服务。访问 `http://127.0.0.1:8013`，选择“混合检索”和“独立审查与补查”。尝试“缓存交付冲突”案例，展开检索与审查记录。

也可分开执行：

```powershell
.\Start-RAG.ps1 -Background
.\.venv\Scripts\python.exe -B rag_cli.py index
.\.venv\Scripts\python.exe -B rag_cli.py search --query "页面只有缓存键，如何追溯交付文件" --mode hybrid
.\Start-Agent.ps1
```

`rag_runtime.json` 是本机路径配置：使用已经下载的 multilingual-e5-small 和已有的 torch/transformers 环境，不需租 GPU。换电脑需调整 Python 与模型路径。服务只监听 `127.0.0.1:8015`。`requirements-rag.txt` 描述独立嵌入环境的依赖。

API 请求示例：

```json
{
  "session_id": "demo-review",
  "question": "2024-01-17 的运营总览和治理周报数字为什么对不上？",
  "scenario": "cache_indirection",
  "mode": "agent",
  "retrieval": "hybrid",
  "team": true
}
```

`mode=hybrid` 是原有“模型选表 + 规则取证”；`retrieval=hybrid` 才是混合检索，两者互相独立。纯向量模式缺索引或服务时明确失败；混合模式可降级 BM25，同时返回 `degraded/reason`，界面也显示降级。

## 测试

```powershell
.\.venv\Scripts\python.exe -B -m unittest test_app test_rag_team -v
.\.venv\Scripts\python.exe -B rag_cli.py evaluate --output .data/rag-eval-new.json
.\.venv\Scripts\python.exe -B evaluate_team.py --output .data/team-eval-new.json
```

最后一条默认使用脚本模型决策，真实走 HTTP、LangGraph、SQLite、MCP 取证和本地检索。输出明确标注 `scripted_decisions_real_mcp`，不能当作真实大模型成功率。

`evaluate_team.py --live` 会使用所配置的模型接口，并把手册与本轮业务证据发给该接口。本次扩展没有执行这项外部模型测试。

## 当前边界

- 知识库是 5 节自行编写的演示排查手册，20 条检索问题也是人工编写的小样本；没有模拟大型企业文档库。
- 向量以 SQLite 保存并精确计算余弦相似度，适合小样本原型；大语料需要专用向量索引并重新验证延迟、召回和更新一致性。
- 出处与引用检查验证“引用是否存在且属于当前检索”；不能据此声称自然语言回答的每句话都已完成语义事实核验。
- 来源重新读取与摘要绑定不提供跨多个实时服务的数据库一致性快照；高频变化时需要源端版本号或快照读。
- 保留单进程串行请求锁、SQLite Checkpointer 和受控演示证据。当前不是多租户生产服务，规则分类也仅支持项目内的已定义故障类型。
- 模型调用次数不是 token 或费用统计。本次没有对新增协作流程测真实 LLM 的成功率和费用。

后续应先扩充匿名化故障样本、真实模型对照与人工盲评，再决定是否加入重排、多数据源与专用向量库。
