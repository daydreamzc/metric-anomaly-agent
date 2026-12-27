"use strict";

const el = id => document.getElementById(id);
const examples = {
  standard: ["standard", "agent", "2024-01-17 的运营总览和治理周报为什么相差这么多？"],
  cache_indirection: ["cache_indirection", "agent", "2024-01-17 的运营总览和治理周报数字为什么对不上？"],
  batch: ["standard", "rules", "查询 2024-01-17 本地导入历史批次 a93e8169a6124b858cf1152d3a1ab511 是否漏导。"],
  knowledge: ["standard", "hybrid", "查手册：页面使用旧文件时，要怎么沿缓存键取证？"],
};
const states = {confirmed: "已确认", insufficient_evidence: "待补证据", clarification: "待明确报表", reference: "手册答复"};
const causes = {scope: "统计口径", partition: "分区漏导", "scope+partition": "口径与漏导", balanced: "无差额",
                runtime_version: "执行使用旧版", previous_artifact: "页面交付旧文件",
                ingestion_delayed: "导入延迟", source_moved: "数据源迁移"};
let session = sessionStorage.getItem("metric-session") || crypto.randomUUID();
sessionStorage.setItem("metric-session", session);

async function post(path, body) {
  const response = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "请求失败，请检查服务或输入。");
  }
  return response.json();
}

function node(tag, text) {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
}

function details(title, text) {
  const item = node("details", "");
  item.append(node("summary", title), node("pre", text));
  return item;
}

function show(question, result, scope) {
  const card = node("article", "");
  const label=result.availability?.status === "unavailable" ? "模型服务暂不可用" : states[result.status];
  card.append(node("h2", question), node("strong", label), node("p", result.text));
  if (result.availability?.last_error) card.append(details("接口错误与重试记录",JSON.stringify(result.availability.last_error,null,2)));
  if (result.gap != null) card.append(node("p", "差额 " + result.gap.toLocaleString("zh-CN") + " 条"));
  const stats = [result.day, result.tool_trace.length + " 次取证", result.model_calls + " 次模型尝试", result.elapsed_ms + " ms"];
  card.append(node("p", stats.join(" · ")));
  if (result.review?.enabled) {
    const labels = {approved: "通过", returned: "退回补查", exhausted: "未通过", stale: "来源变化", unavailable: "暂不可用", not_requested: "无需审查"};
    card.append(node("p", "独立审查：" + (labels[result.review.status] || result.review.status) +
                     " · " + result.reviewer_model_calls + " 次审查模型尝试"));
    card.append(details("来源复查、重算与审查记录", JSON.stringify(result.review.history, null, 2)));
  }
  if (result.retrieval_trace?.length) {
    const last = result.retrieval_trace.at(-1);
    card.append(node("p", "手册检索：" + last.mode + (last.degraded ? "（向量服务不可用，已降级关键词检索）" : "")));
    card.append(details("检索来源与排名", JSON.stringify({trace: result.retrieval_trace, passages: result.documents}, null, 2)));
  }
  if (result.candidates.length) card.append(node("p", "候选报表 " + result.candidates.join("、")));
  if (result.model_error) card.append(node("p", result.model_error));
  if (result.citations.length) {
    const citations = node("details", "");
    citations.open = true;
    citations.append(node("summary", "引用证据"));
    for (const id of result.citations) {
      const record = result.evidence[id] ?? result.documents.find(item => item.id === id)?.text;
      citations.append(details(id, typeof record === "string" ? record : JSON.stringify(record, null, 2)));
    }
    card.append(citations);
  }
  if (result.decisions.length) {
    const progress = node("details", "");
    progress.append(node("summary", "调查计划、假设与决策"));
    if (result.plan.length) {
      const plan = node("ol", "");
      for (const step of result.plan) plan.append(node("li", step));
      progress.append(plan);
    }
    if (result.hypotheses.length) {
      progress.append(node("p", result.hypotheses.map(item => causes[item.cause] || item.cause).join("、")));
    }
    progress.append(node("pre", JSON.stringify(result.decisions, null, 2)));
    card.append(progress);
  }
  if (result.tool_trace.length) card.append(details("工具轨迹与原始证据", JSON.stringify({calls: result.tool_trace, evidence: result.evidence}, null, 2)));
  if (result.documents.length) card.append(details("检索到的排查手册", result.documents.map(doc => "[" + doc.id + "] " + doc.title + "\n" + doc.text).join("\n\n")));
  if (result.memories.length) card.append(details("历史案例线索", result.memories.map(item => item.day + " " + item.text).join("\n")));
  const download = node("button", "下载调查记录 JSON");
  download.className = "secondary";
  download.addEventListener("click", () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify({question, ...result}, null, 2)], {type: "application/json;charset=utf-8"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "metric-" + result.investigation_id + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  card.append(download);
  if (result.status === "confirmed") {
    const save = node("button", "保存为案例记忆");
    save.className = "secondary";
    save.addEventListener("click", async () => {
      save.disabled = true;
      try {
        await post("/memory", {...scope, investigation_id: result.investigation_id});
        save.textContent = "案例已保存";
      } catch (error) {
        el("status").textContent = error.message;
        save.disabled = false;
      }
    });
    card.append(save);
  }
  el("results").prepend(card);
}

document.querySelectorAll("[data-example]").forEach(button => button.addEventListener("click", () => {
  [el("scenario").value, el("mode").value, el("input").value] = examples[button.dataset.example];
  el("team").disabled = el("mode").value !== "agent";
  el("input").focus();
}));
el("mode").addEventListener("change", () => {
  el("team").disabled = el("mode").value !== "agent";
});
el("new").addEventListener("click", () => {
  session = crypto.randomUUID();
  sessionStorage.setItem("metric-session", session);
  el("results").replaceChildren();
  el("status").textContent = "已新建会话";
});
el("question").addEventListener("submit", async event => {
  event.preventDefault();
  const scope = {session_id: session, scenario: el("scenario").value};
  const question = el("input").value.trim();
  el("submit").disabled = true;
  el("new").disabled = true;
  el("status").textContent = "正在取证…";
  try {
    const job = await post("/tasks", {...scope, question, mode: el("mode").value,
                                        retrieval: el("retrieval").value, team: el("mode").value === "agent" && el("team").checked});
    const active = {id:job.id,question,scope};
    localStorage.setItem("metric-active-task", JSON.stringify(active));
    await watchTask(active);
  } catch (error) {
    el("status").textContent = error.message;
  } finally {
    el("submit").disabled = false;
    el("new").disabled = false;
  }
});

async function watchTask(active) {
  for (;;) {
    const response = await fetch("/tasks/" + active.id);
    if (!response.ok) throw new Error("暂时无法读取任务，稍后可恢复。");
    const job = await response.json();
    if (job.status === "completed") {
      show(active.question, job.result, active.scope);
      localStorage.removeItem("metric-active-task");
      el("resume").hidden = true;
      el("status").textContent = "";
      return;
    }
    if (!["queued", "running"].includes(job.status)) {
      el("status").textContent = job.status === "needs_restart" ? "来源已变化，请重新发起调查。" : "任务中断，可恢复上次任务。";
      el("resume").hidden = job.status === "needs_restart";
      return;
    }
    el("status").textContent = "正在排查，任务进度已保存…";
    await new Promise(resolve => setTimeout(resolve, 800));
  }
}

el("resume").addEventListener("click", async () => {
  const raw = localStorage.getItem("metric-active-task");
  if (!raw) return;
  el("resume").disabled = true;
  try {
    const active = JSON.parse(raw);
    await post("/tasks/" + active.id + "/resume", {});
    await watchTask(active);
  } catch (error) { el("status").textContent = error.message; }
  finally { el("resume").disabled = false; }
});
const savedTask = localStorage.getItem("metric-active-task");
if (savedTask) {
  el("resume").hidden = false;
  try { watchTask(JSON.parse(savedTask)).catch(error => { el("status").textContent = error.message; }); }
  catch { localStorage.removeItem("metric-active-task"); }
}
