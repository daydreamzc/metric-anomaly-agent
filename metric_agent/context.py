"""Assemble compact working context from fresh evidence and retrievable notes."""

import json

LIMIT = 6500


def assemble(question, day, report_ids, evidence, documents, memories, recent, budget=LIMIT, *, investigation=None):
    header = {"question": question, "day": day, "report_ids": report_ids}
    if investigation is not None:
        header["investigation"] = investigation
    blocks = [json.dumps(header, ensure_ascii=False)]
    remaining = budget - len(blocks[0])
    sections = (("evidence", list(evidence.items())), ("runbooks", documents), ("history", recent),
                ("past_cases_for_reference", memories))
    for title, items in sections:
        for item in items:
            text = title + " " + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            if len(text) + 1 <= remaining:
                blocks.append(text)
                remaining -= len(text) + 1
    return "\n".join(blocks)
