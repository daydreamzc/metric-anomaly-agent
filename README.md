# 数据指标异常排查 Agent

基于 FastAPI、LangGraph 和 MCP 的受控数据异常调查工作台。模型选择证据与调查顺序，Python 负责权限、指标重算和证据一致性核验。

## 已实现

- ReAct 调查、澄清、停止与结构化结论；MCP Server 提供只读业务证据。
- BM25、E5 向量和 RRF 混合检索；手册内容与业务事实分开处理。
- 调查员与独立审查员协作，来源重新读取、独立重算及候选摘要绑定。
- SQLite 会话保存、任务账本、可执行数据流水线与中断恢复。
- HTTP 有限重试、共享节流、免费额度冷却和本地日/批次请求预算。
- 公共规划器按调查范围约束参数、限制无进展的重复拒绝，并提供一次有预算的截断格式恢复。

## 快速运行

安装依赖，复制 `.env.example` 为 `.env` 并填写模型配置，然后：

```powershell
.venv/Scripts/python -m uvicorn metric_agent.api:app --host 127.0.0.1 --port 8013
```

浏览器访问 `http://127.0.0.1:8013`。不配置模型也可运行规则模式与离线测试。示例问题：比较 2024-01-17 的市级报表与区级周报，解释计数差异并验证来源。

```powershell
.venv/Scripts/python -B -m unittest test_app test_rag_team test_pipeline_tasks test_gateway_availability test_review_phases test_planner_contracts -q
```

`metric_agent/data/runs.sqlite3` 是有限字段的公开 NYC311 快照与演示批次夹具，仅含工单标识、行政区及聚合/批次元数据；其他交付、缓存和版本记录为模拟业务数据。它们用于复现实验，不能当作真实企业故障证据。

## 环境与测试

使用 Python 3.12。创建虚拟环境后安装 `requirements.txt`。真实模型调用需自行配置 `.env`，不要提交密钥。默认配置项见 `.env.example`。RAG 的本地向量模型为可选依赖，安装与配置见相应 RAG 文档；默认 BM25 模式不需要下载模型。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

工具执行、模型决策、程序核验分别记录。模拟模型测试验证执行路径，不代表真实模型效果。参见 [评测记录](docs/evaluation.md) 、[请求预算](docs/request-budget.md) 和 [公共规划器修复复测](docs/planner-r4.md)。

## 数据与公开范围

这是个人研究与求职展示项目。不要在未审查权限的情况下接入生产数据库、私有仓库或真实客户资料。第三方完整源码、模型权重和运行副本不随本仓库分发；需要时从相应官方发行源获取并遵守其许可证。项目尚未声明整体开源许可证。

[本次本地验证范围](docs/validation.md)
