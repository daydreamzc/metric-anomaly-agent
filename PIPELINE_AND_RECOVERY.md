# 可执行指标流水线与任务恢复

## 数据和运行链

流水线读取项目已有 `metric_agent/data/runs.sqlite3` 中已完整发布的工单批次：11,689 条实际公开工单记录，使用工单 ID 和行政区字段。每次构建生成独立目录，保留原始批次 ID、原快照文件摘要和本次记录摘要。

```text
已有公开工单快照 → source_records → warehouse 分区入库
→ 按实际版本执行 SQL 聚合 → JSON 文件产物 → caches
→ pages 页面读数 → MCP 证据查询 → Agent 调查与独立复核
```

这里的数据库、聚合、产物与缓存均实际生成；故障由测试程序明确注入。不是生产系统事故。旧演示中的 11,684 条为另一份观测/演示快照，不能混作本次流水线的分母。

## 六种案例

| 场景 | 实际操作 | 预期归因 |
| --- | --- | --- |
| pipeline_healthy | 两表均按全量范围运行 | balanced |
| pipeline_scope | 治理表实际生效范围为 QUEENS | scope |
| pipeline_partition | 治理表入库时缺失 QUEENS | partition |
| pipeline_runtime | 生效版本为全量，执行仍使用旧范围 | runtime_version |
| pipeline_cache | 当前执行正确，缓存交付上一版本文件 | previous_artifact |
| pipeline_missing | 缓存指向的实际文件缺失 | 证据不足 |

每次重建案例都会生成新的快照目录并更新活动指针。已经启动的调查若发现指针切换、来源改变，不能继续确认原结论。

## 使用

本次已在 `.data/pipelines` 建好六种案例。启动 `Start-Agent.ps1 -WithRag` 后，在网页选择“实际流水线：旧缓存 / 漏导分区 / 旧执行版本”。是否启用模型及外部服务，沿用现有配置和授权范围。

也可单独重新生成：

```powershell
cd .
.\.venv\Scripts\python.exe -B -m metric_agent.pipeline build --scenario pipeline_cache
.\.venv\Scripts\python.exe -B -m metric_agent.pipeline repair-check --scenario pipeline_cache
```

`repair-check` 支持 cache、runtime、partition 三种故障。它复制流水线数据库和文件，在一次性副本中实际补齐分区或重新聚合并刷新缓存，再验证页面、缓存与源端数量一致。原流水线数据库的摘要必须保持不变，结果明确标记 `executed_repair_on_disposable_copy`。这不是对正式数据库自动修复。

## 任务持久化与恢复

网页提交改为后台任务，返回后可通过任务 ID 查询状态；刷新页面仍可读取结果。服务重启后，未完成任务标记为 interrupted，网页显示恢复按钮。

| 接口 | 用途 |
| --- | --- |
| POST /tasks | 提交任务，返回任务 ID；支持 Idempotency-Key 请求头 |
| GET /tasks/{id} | 查询状态、结果与错误 |
| GET /tasks | 查询最近任务 |
| POST /tasks/{id}/resume | 继续中断或执行异常的任务 |
| POST /chat | 保留原同步入口；新增后台任务入口才有任务列表和恢复按钮 |

相同幂等键与相同请求返回同一任务；相同键用于不同请求会被拒绝。任务状态使用独立 SQLite 表，LangGraph 使用已有 SQLite Checkpointer，并明确同步保存每个步骤。

恢复前重新通过 MCP 查询已取得的原始记录，并复算已存在的 replay。来源变化时状态为 needs_restart，要求重新调查；不能沿用原批准。完成任务重复请求 resume 直接返回已有结果。

同一数据目录使用操作系统文件锁，只允许一个服务实例拥有任务目录。当前仍是单服务原型，没有实现分布式任务调度。

进程在外部模型请求尚未返回时被强制结束，该次请求是否已在服务端完成可能未知。恢复可重复这个未完成请求；已完成并同步保存的模型/工具步骤不会主动重放。不能据此宣称外部 HTTP exactly-once。

## 验证

```powershell
.\.venv\Scripts\python.exe -B -m unittest test_pipeline_tasks -v
```

测试涵盖六种流水线归因、三个副本修复、源记录篡改检测、实际 MCP 联通、幂等提交、任务结果跨重启保存、强制结束子进程后的恢复，以及来源变化时拒绝恢复。模型决策是明确的测试替身，不代表真实模型成功率。

原始流水线验证结果：`.data/executable-pipeline-validation.json`。
