"""Read-only report snapshots and operational evidence, independent of the agent."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

DATA = Path(__file__).with_name("data")
DAY = "2024-01-17"
HISTORICAL_DAY = "2019-12-31"
SCENARIOS = ("standard", "worker_uses_old_version", "page_serves_previous_artifact",
             "artifact_link_missing", "cache_indirection")
from .pipeline import SCENARIOS as PIPELINE_SCENARIOS
SCENARIOS += PIPELINE_SCENARIOS


def load(name):
    return json.loads((DATA / name).read_bytes())


def reports():
    return load("cross_report_demo.json")["reports"]


def lookup_batch(day, run_id=""):
    with closing(sqlite3.connect((DATA / "runs.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        sql = "SELECT * FROM reports WHERE day=?"
        args = [day]
        if run_id:
            sql += " AND run_id=?"
            args.append(run_id)
        row = db.execute(sql + " ORDER BY seq DESC LIMIT 1", args).fetchone()
        if row is None:
            return None
        partitions = db.execute("SELECT * FROM partition_log WHERE run_id=? ORDER BY borough", (row["run_id"],))
        return {**dict(row), "partitions": [dict(partition) for partition in partitions]}


def operations(scenario):
    if scenario == "cache_indirection":
        return {
            "execution": {"run_id": "RUN-72", "run_version": "gov-v2", "run_count": 11684,
                          "output_artifact_id": "FILE-219"},
            "render": {"served_count": 2527, "cache_key": "GOV-REGION-V1"},
            "caches": {"GOV-REGION-V1": {"artifact_id": "FILE-197", "cached_count": 2527}},
            "artifacts": {
                "FILE-219": {"built_by": "RUN-72", "artifact_version": "gov-v2", "artifact_count": 11684},
                "FILE-197": {"built_by": "RUN-53", "artifact_version": "gov-v1", "artifact_count": 2527},
            },
        }
    for case in load("conflict_cases.json")["cases"]:
        if case["id"] == scenario:
            return case["records"]
    return {}


def read_record(scenario, day, report_id, kind, identifier=""):
    if scenario in PIPELINE_SCENARIOS:
        from .pipeline import read_record as pipeline_read
        return pipeline_read(scenario, day, report_id, kind, identifier)
    if kind == "ingestion":
        demo = load("ingestion_demo.json")
        row = demo["simulated_reports"].get(day)
        if row:
            return {**row, "source_count": demo["source_snapshot"]["counts"][day]["count"]}
        return None
    if kind == "source":
        if day == HISTORICAL_DAY:
            return {"current": 0, "historical": 5749, "current_id": "erm2-nwe9", "historical_id": "76ig-c548",
                    "provenance": "历史实测快照"}
        return None
    if kind == "filter":
        demo = load("filter_demo.json")
        row = demo["simulated_reports"].get(day)
        if not row:
            return None
        return {"published_at": row["published_at"], "reported_count": row["reported_count"],
                "batch": row["batch"], "versions": demo["simulated_filter_versions"],
                "before": row["previous_filter_version"], "after": row["filter_version"],
                "by_borough": row["warehouse_snapshot"]["by_borough"],
                "source_count": demo["source_snapshot"]["counts"][day]["count"]}
    if day != DAY or report_id not in (catalog := reports()):
        return None
    if kind == "report":
        row = catalog[report_id]
        return {key: row[key] for key in ("reported_count", "published_at", "lineage", "batch")}
    if kind == "release":
        row = catalog[report_id]
        published = datetime.fromisoformat(row["published_at"])
        candidates = row["deployments"]
        if scenario != "standard" and report_id == "district-weekly":
            candidates[-1]["at"] = "2024-01-18T07:00:00-05:00"
        deployed = [item for item in candidates if datetime.fromisoformat(item["at"]) <= published]
        if not deployed:
            return None
        active = max(deployed, key=lambda item: datetime.fromisoformat(item["at"]))
        return {"active_version": active["version"], "deployed_at": active["at"],
                "published_at": row["published_at"], "scope": row["scopes"][active["version"]]}
    if report_id != "district-weekly":
        return None
    records = operations(scenario)
    if kind in ("execution", "render"):
        return records.get(kind)
    return records.get({"cache": "caches", "artifact": "artifacts"}[kind], {}).get(identifier)


def replay(report, release, day):
    if report and report.get("_pipeline"):
        from .pipeline import replay as pipeline_replay
        return pipeline_replay(report, release, day)
    if not report or not release:
        return None
    if datetime.fromisoformat(report["batch"]["completed_at"]) > datetime.fromisoformat(report["published_at"]):
        return None
    snapshot = load("filter_demo.json")["simulated_reports"][day]["warehouse_snapshot"]["by_borough"]
    scope = release["scope"]
    excluded = [area for area in snapshot if scope is not None and area not in scope]
    unloaded = [area for area in report["batch"]["missing_boroughs"] if area in snapshot and area not in excluded]
    scope_loss = sum(snapshot[area] for area in excluded)
    partition_loss = sum(snapshot[area] for area in unloaded)
    return {"count": sum(snapshot.values()) - scope_loss - partition_loss,
            "scope_loss": scope_loss, "partition_loss": partition_loss, "affected": excluded + unloaded}
