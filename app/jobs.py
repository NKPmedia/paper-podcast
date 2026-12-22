"""Job service (create, cancel, retry, delete) and the background worker.

Every interface (web, API, scheduler) creates jobs through ``JobService``, which also keeps the
knowledge graph in step: every episode job has a node (made on submit, or a planned node that the job
takes over), plus the parent edges the user chose. Three kinds of jobs exist: ``episode``, ``plan``
(research → plan a branch of the graph) and ``expand`` (quick proposals around one node).

The ``Worker`` has two lanes: the main lane runs one episode or plan job at a time, the quick lane runs
one ``expand`` job at a time, so a quick expansion never waits behind a 30-minute episode. Jobs
interrupted by a restart are queued again and resume from the artifacts already on disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Protocol

from app.config import Settings
from app.db import Job, JobStore, now
from app.errors import NeedsInput, format_error
from app.graph import STRUCTURAL, GraphError, GraphStore
from app.models import (
    EPISODE_OPTION_KEYS, EpisodeOptions, EpisodeRequest, ResearchDepth, option_dict, options_from_dict,
)
from app.pipeline import (
    CUSTOM_TITLE_FILE, RESULT_FILES, EpisodeContext, EpisodeLog, clarify, create_job, current_title, load_context,
    run_pipeline, stages_of_kind,
)
from app.pipeline import expand as expand_stage
from app.pipeline import graph_plan, proposals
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


MAX_TITLE = 120  # characters of a title set by hand


def _write_json_atomic(path: Path, data: dict) -> None:
    """Replace a JSON file in one step, so a crash never leaves a half-written one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _retag_mp3(path: Path, title: str) -> None:
    """Set the title tag of an MP3 by stream copy (no re-encoding): chapters, cover and the other tags stay.

    ``-copyts`` keeps the chapter marks exact (without it ffmpeg shifts them by the encoder delay, ~25 ms).
    Writes a temporary file next to it and replaces the original only when ffmpeg succeeded."""
    tmp = path.with_name("episode.retag.mp3")
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(path), "-copyts", "-map", "0", "-c", "copy",
             "-map_metadata", "0", "-map_chapters", "0", "-metadata", f"title={title}",
             "-id3v2_version", "3", "-write_id3v1", "1", str(tmp)],
            capture_output=True, text=True, timeout=300)
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError(proc.stderr[-500:] or "ffmpeg wrote no file")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


MAX_COUNT = 12  # most nodes a user may ask an expansion or plan for
QUICK_KINDS = ("expand",)  # jobs of the worker's quick lane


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

    async def set_title(self, job_id: str, title: str) -> str:
        """Set the title of an episode that is not running, and make every place agree: the job (list, player),
        its graph node, ``script.json`` and ``episode.json`` (the feed, the library, a later resume), and the
        title tag of ``episode.mp3``. Returns the cleaned title.

        The handout PDF is not rebuilt. A failing ffmpeg keeps the old MP3 (and is logged); the title is
        saved all the same. ``custom_title.txt`` makes the title survive a rerun of the research or script stage."""
        job = self._get(job_id)
        if job.kind != "episode":
            raise JobError("Nur Episoden haben einen Titel, den man hier ändern kann.")
        if job.active:
            raise JobError("Die Episode läuft gerade – der Titel lässt sich ändern, sobald sie fertig ist.")
        title = " ".join((title or "").split())
        if not title:
            raise JobError("Bitte gib einen Titel ein.")
        if len(title) > MAX_TITLE:
            raise JobError(f"Der Titel darf höchstens {MAX_TITLE} Zeichen lang sein (jetzt {len(title)}).")
        job_dir = self.job_dir(job_id)
        for name in ("script.json", "episode.json"):
            path = job_dir / name
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except ValueError as exc:
                    raise JobError(f"{name} ist beschädigt; der Titel wurde nicht geändert.") from exc
                if isinstance(data, dict):
                    data["title"] = title
                    _write_json_atomic(path, data)
        (job_dir / CUSTOM_TITLE_FILE).write_text(title, encoding="utf-8")
        self.store.update(job_id, title=title)
        if node := self.graph.by_job(job_id):
            self.graph.update_node(node["id"], title=title)
        mp3 = job_dir / "episode.mp3"
        if mp3.exists():
            try:
                await asyncio.to_thread(_retag_mp3, mp3, title)
            except Exception as exc:  # the old MP3 stays; the title is saved anyway
                log.warning("Could not retag %s: %s", mp3, exc)
                EpisodeLog(job_dir / "log.jsonl").write("title_retag_failed", stage="audio", error=str(exc)[:500])
        return title

    def retry(self, job_id: str, from_stage: str | None = None) -> None:
        job = self._get(job_id)
        if job.active:
            raise JobError("Job läuft bereits")
        if from_stage is not None and from_stage not in stages_of_kind(job.kind):
            raise JobError(f"Unbekannte Stufe: {from_stage}")
        self.store.update(job_id, status="queued", error="", message="", activity=None, from_stage=from_stage,
                          finished_at=None)
        self._wake()

    def _options(self, data: dict | None, base: dict | None = None) -> dict:
        """Validated episode options (the ``EPISODE_OPTION_KEYS``) from ``base`` overlaid with ``data``."""
        merged = {**(base or {}), **{k: v for k, v in (data or {}).items() if k in EPISODE_OPTION_KEYS}}
        try:
            return option_dict(options_from_dict(merged))
        except ValueError as exc:
            raise GraphError("Ungültige Optionen (Recherche-Tiefe, Länge, Sprache, Vorwissen, Stimme oder "
                             f"Quellenfilter): {exc}") from exc

    def _inherited_options(self, node: dict | None, given: dict | None) -> dict:
        """Options for new planned nodes: the defaults, then the base node's own options (the request of its
        episode, or the options stored on a planned node), then the ones given by the form."""
        defaults = option_dict(EpisodeOptions(language=self.settings.default_language))
        inherited: dict = {}
        if node is not None:
            if node["job_id"]:
                try:
                    inherited = option_dict(self.request(node["job_id"]).options)
                except (OSError, ValueError, KeyError):
                    inherited = {}
            if not inherited:
                inherited = {k: v for k, v in (node["options"] or {}).items() if k in EPISODE_OPTION_KEYS}
        return self._options(given, {**defaults, **inherited})

    def _planned(self, node_id: str) -> dict:
        node = self.graph.get(node_id)
        if node is None:
            raise GraphError(f"Unbekannter Knoten: {node_id}")
        if node["job_id"]:
            raise GraphError("Dieser Knoten ist schon eine Folge.")
        return node

    def update_planned(self, node_id: str, title: str | None = None, topic: str | None = None,
                       goal: str | None = None, options: dict | None = None) -> dict:
        """Change a planned node: title, topic, goal and/or episode options (merged into the stored ones).

        Invalid options raise ``GraphError``; so does a node that is already an episode."""
        node = self._planned(node_id)
        fields: dict = {}
        if title is not None:
            fields["title"] = title
        if topic is not None:
            fields["topic"] = topic
        if goal is not None:
            fields["goal"] = goal.strip()
        if options is not None:
            fields["options"] = self._options(options, node["options"])
        return self.graph.update_node(node_id, **fields) if fields else node

    def add_planned(self, parent_node_id: str, title: str, topic: str, goal: str = "", kind: str = "builds_on",
                    why: str = "", options: dict | None = None) -> dict:
        """Add one planned node under an existing node (e.g. a follow-up suggestion the user wants to keep).

        The edge goes from the parent to the new node; its options are the parent's own, overlaid with
        ``options``. Returns the new node; a bad parent or kind raises ``GraphError`` and adds nothing."""
        parent = self.graph.get(parent_node_id)
        if parent is None:
            raise GraphError(f"Unbekannter Knoten: {parent_node_id}")
        if kind not in STRUCTURAL:
            raise GraphError(f"Ungültige Verbindungsart „{kind}“. Erlaubt: {', '.join(STRUCTURAL)}.")
        stored = self._inherited_options(parent, options)
        node = self.graph.add_node(" ".join(title.split())[:120] or topic, topic, goal=goal.strip(), options=stored)
        try:
            self.graph.add_edge(parent_node_id, node["id"], kind, why=why.strip(), created_by="user")
        except GraphError:
            self.graph.delete_node(node["id"])
            raise
        return self.graph.get(node["id"])

    def create_planned(self, node_id: str, origin: str = "web", options: dict | None = None) -> Job:
        """Produce one planned node as an episode: its topic and stored options, no clarifying questions.

        ``options`` (as in ``update_planned``) override the stored ones and are stored back first. The node
        keeps its edges, so the episode sees its (finished) parents.
        """
        node = self._planned(node_id)
        if options:
            node = self.graph.update_node(node_id, options=self._options(options, node["options"]))
        try:
            episode_options = options_from_dict(node["options"], clarify=False)
        except ValueError as exc:
            raise GraphError(f"Die gespeicherten Optionen des Knotens sind ungültig: {exc}") from exc
        return self.submit(EpisodeRequest(topic=node["topic"], options=episode_options), origin=origin,
                           node_id=node_id)

    def expand(self, node_id: str, mode: str, hint: str = "", count: int = 0, episode_options: dict | None = None,
               origin: str = "web") -> Job:
        """Start a quick expansion job: Claude proposes planned nodes ``deepen``ing or ``broaden``ing a node.

        ``count`` 0 lets Claude choose (3 to 5). ``episode_options`` are the options the proposed nodes get,
        on top of the base node's own. The base node may be finished or still planned."""
        node = self.graph.get(node_id)
        if node is None:
            raise GraphError(f"Unbekannter Knoten: {node_id}")
        if mode not in expand_stage.MODES:
            raise JobError("Unbekannte Art der Erweiterung (Vertiefen oder Erweitern).")
        count = self._count(count)
        options = self._inherited_options(node, episode_options)
        title = f"{expand_stage.MODE_LABELS[mode]}: {node['title']}"
        request = EpisodeRequest(topic=title, options=options_from_dict(options, clarify=False))
        job_dir = create_job(self.settings, request, self.prompts)
        expand_stage.save_request(job_dir, {"node_id": node_id, "mode": mode, "hint": " ".join(hint.split())[:1000],
                                            "count": count, "episode_options": options})
        job = self.store.add(job_dir.name, title, origin, kind="expand")
        self.store.update(job.id, title=title[:120])
        self._wake()
        return self.store.get(job.id)

    def plan(self, goal: str, base_node_id: str | None = None, count: int = 0, episode_options: dict | None = None,
             origin: str = "web") -> Job:
        """Start a planning job: deep research of the goal, then a plan of planned nodes and edges.

        With ``base_node_id`` the plan continues from that node (its summary goes into the research); without
        one it opens a new area. ``count`` 0 lets Claude choose (2 to 12 parts)."""
        goal = goal.strip()
        if not goal:
            raise JobError("Bitte beschreiben, was geplant werden soll.")
        base = None
        if base_node_id:
            base = self.graph.get(base_node_id)
            if base is None:
                raise GraphError(f"Unbekannter Knoten: {base_node_id}")
        count = self._count(count)
        options = self._inherited_options(base, episode_options)
        hint = graph_plan.RESEARCH_HINT
        if base:
            hint += ("\n\nThe plan continues from an existing episode of the podcast; do not repeat what it "
                     "covers.\n\n" + proposals.describe_text(self.settings, self.graph, base))
        request = EpisodeRequest(topic=goal, options=options_from_dict(
            options, research_depth=ResearchDepth.deep, clarify=False, research_mode="overview",
            extra_instructions=hint))
        job_dir = create_job(self.settings, request, self.prompts)
        graph_plan.save_request(job_dir, {"base_node_id": base_node_id or None, "count": count,
                                          "episode_options": options, "revisions": []})
        job = self.store.add(job_dir.name, goal, origin, kind="plan")
        self._wake()
        return job

    def revise_plan(self, job_id: str, instruction: str) -> None:
        """Change an existing plan with the listener's own words; the research is reused and only the
        nodes of the plan that are still planned are made again."""
        instruction = " ".join(instruction.split())[:3000]
        if not instruction:
            raise JobError("Bitte beschreiben, was an der Planung geändert werden soll.")
        job = self._get(job_id)
        if job.kind != "plan":
            raise JobError("Das ist keine Planung.")
        if job.active:
            raise JobError("Die Planung läuft gerade – bitte warten, bis sie fertig ist.")
        job_dir = self.job_dir(job_id)
        request = graph_plan.load_request(job_dir)
        request["revisions"].append({"instruction": instruction, "at": now(), "applied": False})
        graph_plan.save_request(job_dir, request)
        # Without a finished research the whole planning resumes; otherwise only the plan is redone.
        done = (job_dir / "research.md").exists() and (job_dir / graph_plan.RESULT_FILE).exists()
        self.retry(job_id, "graph_plan" if done else None)

    def result(self, job_id: str) -> dict | None:
        """The result file of a finished plan or expand job (``graph_plan.json`` / ``expand.json``), else None."""
        job = self._get(job_id)
        name = RESULT_FILES.get(job.kind)
        path = self.job_dir(job_id) / name if name else None
        if path is None or not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _count(count) -> int:
        try:
            count = int(count or 0)
        except (TypeError, ValueError):
            raise JobError("Die Anzahl muss eine Zahl sein.") from None
        if not 0 <= count <= MAX_COUNT:
            raise JobError(f"Die Anzahl muss zwischen 1 und {MAX_COUNT} liegen (0 = Claude entscheidet).")
        return count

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
        self.store.update(job_id, status="queued", activity=None, message="Antworten erhalten", finished_at=None)
        self._wake()

    async def cancel(self, job_id: str) -> None:
        job = self._get(job_id)
        if job.status in ("queued", "waiting"):
            self.store.update(job_id, status="cancelled", finished_at=now())
        elif job.status == "running" and self.worker:
            await self.worker.cancel(job_id)

    def delete(self, job_id: str) -> dict | None:
        """Delete a job and its files. Its node goes too, unless the episode came from a plan or others build
        on it: then the node becomes a planned node again (with the episode's options), so the branch stays
        connected and the episode can be made again. Returns that node, or None."""
        job = self._get(job_id)
        if job.active:
            raise JobError("Laufende Jobs zuerst abbrechen")
        kept = None
        if node := self.graph.by_job(job_id):
            has_children = any(c["kind"] in STRUCTURAL for c in self.graph.children(node["id"]))
            if job.kind == "episode" and (node["origin"] or node["goal"] or has_children):
                try:
                    options = option_dict(self.request(job_id).options)
                except (OSError, ValueError, KeyError):
                    options = None
                kept = self.graph.detach_job(node["id"], options=options)
            else:
                self.graph.delete_node(node["id"])
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
        self.store.delete(job_id)
        return kept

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
    LANES = ("main", "quick")  # main: episodes and plans, one at a time; quick: expansions, one at a time

    def __init__(self, service: JobService, context_factory: ContextFactory | None = None):
        self.service = service
        self.store = service.store
        self.context_factory = context_factory or (lambda d: load_context(d, service.settings, graph=service.graph))
        self._wake_events = {lane: asyncio.Event() for lane in self.LANES}
        self._running: dict[str, tuple[str, asyncio.Task]] = {}  # lane -> (job id, its task)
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

    @staticmethod
    def lane_of(job: Job) -> str:
        return "quick" if job.kind in QUICK_KINDS else "main"

    def claim_next(self, lane: str = "main") -> Job | None:
        """Claim the oldest queued job for a lane: the quick lane takes only ``expand`` jobs, the main lane
        everything else."""
        if lane == "quick":
            return self.store.claim_next(kinds=QUICK_KINDS)
        return self.store.claim_next(exclude=QUICK_KINDS)

    def current_job_id(self) -> str | None:
        """The job the main lane is running (an episode or a plan), if any."""
        return self._running["main"][0] if "main" in self._running else None

    def running_job_ids(self) -> list[str]:
        """Jobs running right now in either lane (main lane first)."""
        return [self._running[lane][0] for lane in self.LANES if lane in self._running]

    def wake(self) -> None:
        for event in self._wake_events.values():
            event.set()

    async def cancel(self, job_id: str) -> None:
        for job, task in list(self._running.values()):
            if job == job_id:
                self._cancel_requested.add(job_id)
                task.cancel()

    async def run_forever(self) -> None:
        requeued = self.store.requeue_interrupted()
        if requeued:
            log.info("Requeued %d interrupted job(s)", requeued)
        await asyncio.gather(*(self._lane(lane) for lane in self.LANES))

    async def _lane(self, lane: str) -> None:
        event = self._wake_events[lane]
        while True:
            job = self.claim_next(lane)
            if job is None:
                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), self.POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            await self.run_job(job)

    async def run_job(self, job: Job) -> None:
        job_dir = self.service.job_dir(job.id)
        lane = self.lane_of(job)

        async def progress(stage: str, message: str) -> None:
            values = {"stage": stage, "message": message, "activity": None}  # a new step: the old line is stale
            if (self.store.get(job.id) or job).stage != stage:
                values["stage_started_at"] = now()
            self.store.update(job.id, **values)
            await self._emit(job.id, "progress")

        async def activity(text: str) -> None:
            self.store.update(job.id, activity=text[:200])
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
            ctx.on_activity = activity
            task = asyncio.create_task(run_pipeline(ctx, progress=progress, from_stage=job.from_stage, kind=job.kind))
            self._running[lane] = (job.id, task)
            await task
        except asyncio.CancelledError:
            if job.id in self._cancel_requested:
                self._cancel_requested.discard(job.id)
                self.store.update(
                    job.id, status="cancelled", activity=None, message="Abgebrochen", from_stage=None,
                    finished_at=now(), cost_usd=episode_cost(job_dir),
                )
                self._running.pop(lane, None)
                await self._emit(job.id, "cancelled")
                return
            # Server shutdown: leave the job 'running'; it is requeued on the next start.
            if task and not task.done():
                task.cancel()
            raise
        except NeedsInput as exc:
            self.store.update(
                job.id, status="waiting", activity=None, message=f"Wartet auf deine Antworten ({len(exc.questions)} Rückfragen)",
                cost_usd=episode_cost(job_dir),
            )
            self._running.pop(lane, None)
            await self._emit(job.id, "waiting")
            return
        except Exception as exc:
            log.exception("Job %s failed", job.id)
            stage = (self.store.get(job.id) or job).stage
            self.store.update(
                job.id, status="failed", activity=None, error=format_error(exc, stage),
                from_stage=None, finished_at=now(), cost_usd=episode_cost(job_dir),
            )
            self._running.pop(lane, None)
            await self._emit(job.id, "failed")
            return
        finally:
            self._running.pop(lane, None)

        try:
            self._finish(job, job_dir)
        except Exception as exc:  # e.g. a broken result file: fail this job, never the lane
            log.exception("Finishing job %s failed", job.id)
            self.store.update(job.id, status="failed", activity=None, error=format_error(exc, job.stage), from_stage=None,
                              finished_at=now(), cost_usd=episode_cost(job_dir))
            await self._emit(job.id, "failed")
            return
        await self._emit(job.id, "done")

    def _finish(self, job: Job, job_dir: Path) -> None:
        """Mark a job whose stages all ran as done, with its title and summary message."""
        if job.kind == "plan":
            plan = json.loads((job_dir / graph_plan.RESULT_FILE).read_text(encoding="utf-8"))
            self.store.update(
                job.id, status="done", stage="", activity=None, message=f"Planung fertig: {len(plan['parts'])} Folgen geplant",
                from_stage=None, title=plan["title"][:120], finished_at=now(), cost_usd=episode_cost(job_dir),
            )
        elif job.kind == "expand":
            result = json.loads((job_dir / expand_stage.RESULT_FILE).read_text(encoding="utf-8"))
            self.store.update(
                job.id, status="done", stage="", activity=None, message=f"{len(result['nodes'])} Vorschläge", from_stage=None,
                finished_at=now(), cost_usd=episode_cost(job_dir),
            )
        else:
            episode = json.loads((job_dir / "episode.json").read_text(encoding="utf-8"))
            self.store.update(
                job.id, status="done", stage="", activity=None, message="Fertig", from_stage=None,
                title=episode["title"], duration_s=episode["duration_seconds"],
                finished_at=now(), cost_usd=episode_cost(job_dir),
            )
            if (node := self.service.graph.by_job(job.id)) and episode["title"].strip():
                self.service.graph.update_node(node["id"], title=episode["title"])
