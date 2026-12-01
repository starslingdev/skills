"""Serial matrix dispatch and sizing."""

from __future__ import annotations

from . import Pattern


def detect(doc: dict, raw: str):
    # Load shared scanner primitives at dispatch time, after scan has built
    # its detector table from this record.
    from scan import Hit, _jobs_from_doc, _line_of_in_job

    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        if isinstance(strategy, dict) and str(strategy.get("max-parallel")) == "1":
            yield Hit(
                line=_line_of_in_job(raw, job_name, "max-parallel: 1"),
                affected_jobs=[job_name],
                evidence=f"job `{job_name}` declares `strategy.max-parallel: 1`",
                match_text=job_name,
            )


PATTERN = Pattern(
    id="OPT23",
    kind="per-file",
    detect=detect,
    sizing={"model": "parallel-rebalance"},
    absence_steps=False,
)
