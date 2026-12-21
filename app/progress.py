"""Live progress of a job for the web UI: the step it is in, how long it runs, its place in the queue.

The numbers come from the job row (stage, message, activity, timestamps) and the queue; the stages a job
runs depend on its kind and, for episodes, on whether it makes a handout.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.db import Job, JobStore
from app.jobs import QUICK_KINDS
from app.pipeline import stages_for, stages_of_kind


def job_stages(job: Job, job_dir: Path | None) -> list[str]:
    """The stages this job actually runs (an episode without a handout skips that stage)."""
    if job.kind != "episode":
        return list(stages_of_kind(job.kind))
    handout = False
    if job_dir is not None:
        try:
            options = json.loads((job_dir / "request.json").read_text(encoding="utf-8"))["request"]["options"]
            handout = bool(options.get("handout"))
        except (OSError, ValueError, KeyError, TypeError):
            handout = False
    return stages_for(handout)


def queue_info(store: JobStore, job: Job) -> dict:
    """Place of a queued job in its lane (1 = next) and the job running ahead of it there, if any."""
    quick = job.kind in QUICK_KINDS
    lane = {"kinds": QUICK_KINDS} if quick else {"exclude": QUICK_KINDS}
    position = None
    if job.status == "queued":
        queued = [j.id for j in store.lane("queued", **lane)]
        position = queued.index(job.id) + 1 if job.id in queued else None
    running = next((j for j in store.lane("running", **lane) if j.id != job.id), None)
    return {
        "queue_position": position,
        "running_ahead": {"id": running.id, "title": running.display_title} if running and position else None,
    }


def progress_fields(store: JobStore, job: Job, job_dir: Path | None, stage_labels: dict[str, str]) -> dict:
    """The progress part of a job summary (``/episodes/{id}/status.json``, ``/jobs.json``)."""
    fields = {
        "activity": job.activity or "",
        "started_at": job.started_at,
        "stage_started_at": job.stage_started_at,
        "stage_index": 0,
        "stage_count": 0,
        "stages": [],
        "step_text": "",
        "queue_position": None,
        "running_ahead": None,
    }
    if job.status not in ("queued", "running", "waiting"):
        return fields
    stages = job_stages(job, job_dir)
    fields["stages"] = [{"name": s, "label": stage_labels.get(s, s)} for s in stages]
    fields["stage_count"] = len(stages)
    if job.status == "running" and job.stage in stages:
        fields["stage_index"] = stages.index(job.stage) + 1
    if job.status == "queued":
        fields.update(queue_info(store, job))
    fields["step_text"] = step_text(job, fields, stage_labels)
    return fields


def step_text(job: Job, fields: dict, stage_labels: dict[str, str]) -> str:
    """The headline of the progress block: „Schritt 2 von 6: Skript“, „Wartet – Platz 2 in der Warteschlange · davor läuft „…““."""
    if job.status == "queued":
        text = f"Wartet – Platz {fields['queue_position']} in der Warteschlange" if fields["queue_position"] else "Wartet auf den Start"
        if ahead := fields["running_ahead"]:
            title = ahead["title"] if len(ahead["title"]) <= 50 else ahead["title"][:49].rstrip() + "…"
            text += f" · davor läuft „{title}“"
        return text
    if job.status == "waiting":
        return "Wartet auf deine Antworten"
    if fields["stage_index"]:
        return f"Schritt {fields['stage_index']} von {fields['stage_count']}: {stage_labels.get(job.stage, job.stage)}"
    return "Startet …"
