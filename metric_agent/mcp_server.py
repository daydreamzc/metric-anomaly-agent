"""Local stdio server for read-only batch and report evidence."""

import argparse
from datetime import date
from typing import Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from . import evidence


class EvidenceResponse(BaseModel):
    status: Literal["ok", "missing"]
    record: dict | None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=evidence.SCENARIOS, default="standard")
    args = parser.parse_args()
    server = FastMCP("metric-investigation", log_level="WARNING")

    @server.tool()
    def lookup_nyc311_import_batch(day: date, run_id: str = "") -> EvidenceResponse:
        """Look up a published local batch. Omit run_id to read the latest batch."""
        row = evidence.lookup_batch(day.isoformat(), run_id)
        return EvidenceResponse(status="ok" if row else "missing", record=row)

    @server.tool()
    def read_metric_evidence(
        day: date,
        report_id: str,
        kind: Literal["report", "release", "ingestion", "source", "filter", "execution", "render", "cache", "artifact"],
        identifier: str = "",
    ) -> EvidenceResponse:
        """Read an operational record: report, release, ingestion, source snapshot, filter, execution,
        rendered delivery, cache, or delivered artifact. Cache/artifact identifiers must come from acquired evidence."""
        row = evidence.read_record(args.scenario, day.isoformat(), report_id, kind, identifier)
        return EvidenceResponse(status="ok" if row is not None else "missing", record=row)

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
