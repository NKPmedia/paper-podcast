"""Job service (create, cancel, retry, delete) and the single background worker.

Every interface (web, API, scheduler) creates jobs through ``JobService``, which also keeps the
knowledge graph in step: every episode job has a node (made on submit, or a planned node that the job
takes over), plus the parent edges the user chose. The ``Worker`` runs one job at a time. Jobs interrupted by a restart are queued
again and resume from the artifacts already on disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from typing import Callable, Iterable, Protocol

from app.config import Settings
from app.db import Job, JobStore, now
from app.models import EpisodeRequest
from app.errors import NeedsInput, format_error
from app.graph import STRUCTURAL, GraphError, GraphStore
from app.pipeline import (
    STAGE_NAMES, EpisodeContext, EpisodeLog, clarify, create_job, current_title, load_context, run_pipeline,
)
from app.models import EpisodeOptions
from app.prompts import PromptStore

log = logging.getLogger(__name__)

ContextFactory = Callable[[Path], EpisodeContext]


class JobListener(Protocol):
    """Notified about job events: 'started', 'progress', 'waiting', 'done', 'failed', 'cancelled'."""

    async def job_event(self, job: Job, event: str) -> None: ...


def episode_cost(job_dir: Path) -> float | None:
    """Sum of Claude costs recorded in the job log (API-equivalent USD)."""
    log_file = job_dir / "log.jsonl"
    if not log_file.exists():
        return None
    total = 0.0
    for line in log_file.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry.get("event") == "claude" and entry.get("cost_usd"):
            total += entry["cost_usd"]
    return round(total, 4)


class JobError(RuntimeError):
    pass


class JobService:
    def __init__(self, settings: Settings, store: JobStore, prompts: PromptStore, graph: GraphStore | None = None):
        self.settings = settings
        self.store = store
        self.prompts = prompts
        self.graph = graph or GraphStore(settings.db_path)
        self.worker: Worker | None = None

    def job_dir(self, job_id: str) -> Path:
        path = (self.settings.episodes_dir / job_id).resolve()
        if path.parent != self.settings.episodes_dir.resolve():
            raise JobError("invalid job id")
        return path

    def request(self, job_id: str) -> EpisodeRequest:
        data = json.loads((self.job_dir(job_id) / "request.json").read_text(encoding="utf-8"))
        return EpisodeRequest.model_validate(data["request"])

    def submit(self, request: EpisodeRequest, origin: str = "web", parents: Iterable[tuple[str, str]] = (),
               node_id: str | None = None) -> Job:
        """Create an episode job and its graph node, with the parent edges ``[(parent_node_id, kind), …]``.

        Without ``node_id`` a new node is made (title = the topic, shortened); with it the job takes over
        that planned node. Everything is in place when this returns, so the worker sees the edges from the
        start. A bad parent or node raises ``GraphError`` and leaves neither job nor directory behind.
        """
        parents = [(p, k) for p, k in parents]
        for parent_id, kind in parents:  # validate before anything is created
            if self.graph.get(parent_id) is None:
                raise GraphError(f"Unbekannter Knoten: {parent_id}")
            if kind not in STRUCTURAL:
                raise GraphError(f"Ungültige Verbindungsart „{kind}“. Erlaubt: {', '.join(STRUCTURAL)}.")
        if node_id is not None:
            node = self.graph.get(node_id)
            if node is None:
                raise GraphError(f"Unbekannter Knoten: {node_id}")
            if node["job_id"]:
                raise GraphError("Dieser Knoten ist schon eine Folge.")
            if any(p == node_id for p, _ in parents):
                raise GraphError("Ein Knoten kann nicht mit sich selbst verbunden werden.")
        job_dir = create_job(self.settings, request, self.prompts)
        job = self.store.add(job_dir.name, request.topic, origin)
        added: list[str] = []
        try:
            if node_id is None:
                title = " ".join(request.topic.split())[:120]
                node = self.graph.add_node(title, request.topic, job_id=job.id)
            for parent_id, kind in parents:
                known = self.graph.edge(parent_id, node["id"]) if node_id else None
                self.graph.add_edge(parent_id, node["id"], kind, created_by="user")
                if node_id and not known:
                    added.append(parent_id)
            if node_id is not None:
                node = self.graph.attach_job(node_id, job.id)
        except GraphError:
            if node_id is None:
                if made := self.graph.by_job(job.id):
                    self.graph.delete_node(made["id"])
            else:
                for parent_id in added:
                    self.graph.remove_edge(parent_id, node_id)
            self.store.delete(job.id)
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        self._wake()
        return job

    def retry(self, job_id: str, from_stage: str | None = None) -> None:
        job = self._get(job_id)
        if job.active:
            raise JobError("Job läuft bereits")
        if from_stage is not None and from_stage not in STAGE_NAMES:
            raise JobError(f"Unbekannte Stufe: {from_stage}")
        self.store.update(job_id, status="queued", error="", message="", from_stage=from_stage, finished_at=None)
        self._wake()

    def create_planned(self, node_id: str, origin: str = "web") -> Job:
        """Produce one planned node as an episode: its topic and stored options, no clarifying questions.

        The node keeps its edges, so the episode sees its (finished) parents.
        """
        node = self.graph.get(node_id)
        if node is None:
            raise GraphError(f"Unbekannter Knoten: {node_id}")
        if node["job_id"]:
            raise GraphError("Dieser Knoten ist schon eine Folge.")
        stored = {k: v for k, v in (node["options"] or {}).items() if k in EpisodeOptions.model_fields}
        try:
            options = EpisodeOptions(**{**EpisodeOptions().model_dump(), **stored, "clarify": False})
        except ValueError as exc:
            raise GraphError(f"Die gespeicherten Optionen des Knotens sind ungültig: {exc}") from exc
        return self.submit(EpisodeRequest(topic=node["topic"], options=options), origin=origin, node_id=node_id)

    def create_planned_from(self, node_id: str, origin: str = "web") -> list[Job]:
        """Produce the node (if still planned) and all planned descendants, parents first.

        The queue runs the jobs in creation order, so every episode sees its finished parents."""
        return [self.create_planned(n["id"], origin) for n in self.graph.planned_from(node_id)]

    def remove_planned(self, node_id: str) -> None:
        """Delete a node that is still only planned (with its edges)."""
        node = self.graph.get(node_id)
        if node is None:
            raise GraphError(f"Unbekannter Knoten: {node_id}")
        if node["job_id"]:
            raise GraphError("Nur geplante Knoten lassen sich entfernen; Folgen werden als Episode gelöscht.")
        self.graph.delete_node(node_id)

    def answer(self, job_id: str, answers: list[str]) -> None:
        """Store the answers to the clarifying questions and queue the job again."""
        job = self._get(job_id)
        if job.status != "waiting":
            raise JobError("Diese Episode wartet nicht auf Antworten")
        job_dir = self.job_dir(job_id)
        saved = clarify.save_answers(job_dir, answers)
        EpisodeLog(job_dir / "log.jsonl").write(
            "answers", stage="research", answered=sum(1 for a in saved if a["answer"]), questions=len(saved))
        self.store.update(job_id, status="queued", message="Antworten erhalten", finished_at=None)
        self._wake()

    async def cancel(self, job_id: str) -> None:
        job = self._get(job_id)
        if job.status in ("queued", "waiting"):
            self.store.update(job_id, status="cancelled", finished_at=now())
        elif job.status == "running" and self.worker:
            await self.worker.cancel(job_id)

    def delete(self, job_id: str) -> None:
        job = self._get(job_id)
        if job.active:
            raise JobError("Laufende Jobs zuerst abbrechen")
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
        if node := self.graph.by_job(job_id):
            self.graph.delete_node(node["id"])
        self.store.delete(job_id)

    def _get(self, job_id: str) -> Job:
        job = self.store.get(job_id)
        if job is None:
            raise JobError("Job nicht gefunden")
        return job

    def _wake(self) -> None:
        if self.worker:
            self.worker.wake()


class Worker:
    POLL_SECONDS = 5  # also picks up jobs enqueued by the CLI in another process

    def __init__(self, service: JobService, context_factory: ContextFactory | None = None):
        self.service = service
        self.store = service.store
        self.context_factory = context_factory or (lambda d: load_context(d, service.settings, graph=service.graph))
        self._wake_event = asyncio.Event()
        self._current: tuple[str, asyncio.Task] | None = None
        self._cancel_requested: set[str] = set()
        self.listeners: list[JobListener] = []
        service.worker = self

    async def _emit(self, job_id: str, event: str) -> None:
        job = self.store.get(job_id)
        for listener in self.listeners:
            try:
                await listener.job_event(job, event)
            except Exception:  # a broken notifier must never break the job
                log.exception("Listener %r failed on %s for %s", listener, event, job_id)

    def current_job_id(self) -> str | None:
        return self._current[0] if self._current else None

    def wake(self) -> None:
        self._wake_event.set()

    async def cancel(self, job_id: str) -> None:
        if self._current and self._current[0] == job_id:
            self._cancel_requested.add(job_id)
            self._current[1].cancel()

    async def run_forever(self) -> None:
        requeued = self.store.requeue_interrupted()
        if requeued:
            log.info("Requeued %d interrupted job(s)", requeued)
        while True:
            job = self.store.claim_next()
            if job is None:
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), self.POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            await self.run_job(job)

    async def run_job(self, job: Job) -> None:
        job_dir = self.service.job_dir(job.id)

        async def progress(stage: str, message: str) -> None:
            self.store.update(job.id, stage=stage, message=message)
            await self._emit(job.id, "progress")

        async def set_title(title: str) -> None:
            self.store.update(job.id, title=title)
            await self._emit(job.id, "progress")

        if not job.title and (known := current_title(job_dir)):
            self.store.update(job.id, title=known)
        await self._emit(job.id, "started")
        task = None
        try:
            ctx = self.context_factory(job_dir)
            ctx.on_title = set_title
            task = asyncio.create_task(run_pipeline(ctx, progress=progress, from_stage=job.from_stage, kind=job.kind))
            self._current = (job.id, task)
            await task
        except asyncio.CancelledError:
            if job.id in self._cancel_requested:
                self._cancel_requested.discard(job.id)
                self.store.update(
                    job.id, status="cancelled", message="Abgebrochen", from_stage=None,
                    finished_at=now(), cost_usd=episode_cost(job_dir),
                )
                self._current = None
                await self._emit(job.id, "cancelled")
                return
            # Server shutdown: leave the job 'running'; it is requeued on the next start.
            if task and not task.done():
                task.cancel()
            raise
        except NeedsInput as exc:
            self.store.update(
                job.id, status="waiting", message=f"Wartet auf deine Antworten ({len(exc.questions)} Rückfragen)",
                cost_usd=episode_cost(job_dir),
            )
            self._current = None
            await self._emit(job.id, "waiting")
            return
        except Exception as exc:
            log.exception("Job %s failed", job.id)
            stage = (self.store.get(job.id) or job).stage
            self.store.update(
                job.id, status="failed", error=format_error(exc, stage),
                from_stage=None, finished_at=now(), cost_usd=episode_cost(job_dir),
            )
            self._current = None
            await self._emit(job.id, "failed")
            return
        finally:
            self._current = None

        episode = json.loads((job_dir / "episode.json").read_text(encoding="utf-8"))
        self.store.update(
            job.id, status="done", stage="", message="Fertig", from_stage=None,
            title=episode["title"], duration_s=episode["duration_seconds"],
            finished_at=now(), cost_usd=episode_cost(job_dir),
        )
        if node := self.service.graph.by_job(job.id):
            self.service.graph.update_node(node["id"], title=episode["title"])
        await self._emit(job.id, "done")
