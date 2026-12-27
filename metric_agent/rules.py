"""Deterministic investigation baseline and shared evidence requirements."""

from datetime import datetime

from .evidence import replay


def finding(status, text, cause=None, gap=None):
    return {"status": status, "text": text, "cause": cause, "gap": gap}


def record_key(report_id, kind, identifier=""):
    return "/".join(part for part in (report_id, kind, identifier) if part)


def replays(state):
    facts = state["facts"]
    return {report: replay(facts[record_key(report, "report")], facts[record_key(report, "release")], state["day"])
            for report in state["report_ids"]}


def fixed_next(state):
    facts = state["facts"]
    for report in state["conflicts"]:
        page = facts.get(record_key(report, "render")) or {}
        artifact = page.get("served_artifact_id")
        if state["mode"] == "linked_rules":
            cache_key = page.get("cache_key")
            if cache_key and record_key(report, "cache", cache_key) not in facts:
                return report, "cache", cache_key
            artifact = linked_artifact(report, facts)
        if artifact and record_key(report, "artifact", artifact) not in facts:
            return report, "artifact", artifact
    return None


def linked_artifact(report, facts):
    page = facts.get(record_key(report, "render")) or {}
    if page.get("served_artifact_id"):
        return page["served_artifact_id"]
    cache_key = page.get("cache_key")
    if cache_key:
        cache = facts.get(record_key(report, "cache", cache_key)) or {}
        if cache.get("cached_count") == page.get("served_count"):
            return cache.get("artifact_id")
    return None


def classify_cross(state, values=None):
    facts = state["facts"]
    ids = state["report_ids"]
    rows = [facts[record_key(report, "report")] for report in ids]
    if any(row is None for row in rows):
        return finding("insufficient_evidence", "缺少同期报表记录。")
    gap = abs(rows[0]["reported_count"] - rows[1]["reported_count"])
    values = replays(state) if values is None else values
    missing = [report for report, value in values.items() if value is None]
    if missing:
        return finding("insufficient_evidence", "需补查发布记录或批次完成时间：" + "、".join(missing), gap=gap)
    if not state["conflicts"]:
        first, second = (values[report] for report in ids)
        scope = second["scope_loss"] - first["scope_loss"]
        partition = second["partition_loss"] - first["partition_loss"]
        cause = "+".join(label for label, delta in (("scope", scope), ("partition", partition)) if delta) or "balanced"
        return finding("confirmed", f"两表相差 {gap:,} 条。按报表顺序比较，统计口径分量 {scope:,} 条，"
                       f"口径内漏导分量 {partition:,} 条，两表重算均复现页面值。", cause, gap)
    if len(state["conflicts"]) > 1:
        return finding("insufficient_evidence", "两张报表均出现重算冲突，需核对各自的执行与交付来源。", gap=gap)
    report = state["conflicts"][0]
    execution = facts.get(record_key(report, "execution")) or {}
    page = facts.get(record_key(report, "render")) or {}
    delivered = linked_artifact(report, facts)
    artifact = facts.get(record_key(report, "artifact", delivered)) if delivered else None
    if not artifact or not execution.get("run_id"):
        pointer = delivered or page.get("cache_key") or report
        return finding("insufficient_evidence", f"重算与页面冲突，需补齐 {pointer} 的执行或交付来源记录。", gap=gap)
    current = execution["output_artifact_id"]
    version = facts[record_key(report, "release")]["active_version"]
    same_count = artifact["artifact_count"] == page["served_count"] == facts[record_key(report, "report")]["reported_count"]
    same_run = artifact["built_by"] == execution["run_id"]
    if same_count and same_run and delivered == current and artifact["artifact_version"] == execution["run_version"] != version and execution["run_count"] == page["served_count"]:
        return finding("confirmed", f"页面交付 {delivered}。它来自当前运行 {execution['run_id']}，"
                       f"运行使用 {execution['run_version']}，发布记录中的有效版本为 {version}。", "runtime_version", gap)
    if same_count and not same_run and delivered != current and execution["run_version"] == version and execution["run_count"] == values[report]["count"] and artifact["artifact_version"] != version:
        return finding("confirmed", f"当前运行产物 {current} 使用 {version} 并正确出数。"
                       f"页面交付 {delivered} 由另一轮运行生成，沿交付链确认页面返回了旧版本文件。", "previous_artifact", gap)
    return finding("insufficient_evidence", "已取得交付记录，执行、版本与文件来源仍需对齐。", gap=gap)


def classify_single(intent, record):
    if not record:
        return finding("insufficient_evidence", "该日期或批次缺少记录，请核对输入和账本。")
    if intent == "source":
        return finding("confirmed", f"历史实测显示现行数据集 {record['current']} 条，历史数据集 "
                       f"{record['historical']:,} 条。结合迁移公告，当前数据源不覆盖这一天。", "source_moved")
    if intent == "batch":
        gap = record["source_rows"] - record["report_rows"]
        missing = [row["borough"] for row in record["partitions"] if row["loaded_rows"] < row["source_rows"]]
        return finding("confirmed", f"批次 {record['run_id']} 源端 {record['source_rows']:,} 条，出数 "
                       f"{record['report_rows']:,} 条，差 {gap:,} 条。缺失分区 {'、'.join(missing) or '无'}。",
                       "partition" if missing else "balanced", gap)
    batch = record.get("batch")
    if intent == "filter":
        before, after = (record["versions"][record[key]] for key in ("before", "after"))
        counts = record["by_borough"]
        old, new = (sum(count for area, count in counts.items() if version["borough"] in (None, area))
                    for version in (before, after))
        published = datetime.fromisoformat(record["published_at"])
        if (batch and batch["status"] == "succeeded" and old > new == record["reported_count"]
                and batch["loaded_count"] == record["source_count"] == sum(counts.values())
                and datetime.fromisoformat(batch["completed_at"]) <= published
                and datetime.fromisoformat(before["effective_at"]) < datetime.fromisoformat(after["effective_at"]) <= published):
            return finding("confirmed", f"同一批次按旧版重算 {old:,} 条，按新版重算 {new:,} 条，"
                           "新版重算复现了日报。", "scope", old - new)
        return finding("insufficient_evidence", "还需核对批次、筛选版本和页面计数。")
    if batch and batch["status"] == "succeeded" and record["reported_count"] == 0 and batch["loaded_count"] == record["source_count"] > 0:
        published = datetime.fromisoformat(record["published_at"])
        if datetime.fromisoformat(batch["started_at"]) <= published < datetime.fromisoformat(batch["completed_at"]):
            return finding("confirmed", f"该日报在批次完成前出数。批次最终导入 {batch['loaded_count']:,} 条。",
                           "ingestion_delayed", record["source_count"])
    return finding("insufficient_evidence", "核对该日批次执行状态、完成时间和导入行数后再确认原因。")
