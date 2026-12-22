"""Episode generation pipeline: research → script → handout → tts → audio → memory.

Two other job kinds reuse the machinery: a *plan* job runs research → graph_plan, an *expand* job only
expand (see ``stages_of_kind``).

Every stage writes its artifacts into the job directory and is skipped when they
already exist, so an interrupted job resumes where it stopped and a single stage
can be re-run with ``from_stage``.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from app.claude import AgentSDKRunner, ClaudeCall, ClaudeRunner, emit_activity
from app.config import Settings
from app.errors import NeedsInput, log_text
from app.graph import GraphStore
from app.models import EpisodeRequest
from app.prompts import PromptStore
from app.skills import SkillStore
from app.tts import TTSProvider, make_tts

ProgressCallback = Callable[[str, str], Awaitable[None] | None]
ActivityCallback = Callable[[str], Awaitable[None] | None]
ACTIVITY_INTERVAL = 2.0  # seconds: at most one activity update per job in this time


class EpisodeLog:
    def __init__(self, path: Path):
        self.path = path

    def write(self, event: str, **data) -> None:
        entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **data}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


@dataclass
class EpisodeContext:
    job_dir: Path
    request: EpisodeRequest
    blocks: dict[str, str]
    prompt_context: dict
    settings: Settings
    skills: SkillStore
    claude: ClaudeRunner
    tts: TTSProvider
    # Extra keyword arguments for app.papers.download_all (tests inject an HTTP client).
    download_options: dict = field(default_factory=dict)
    # The knowledge graph (the same SQLite file as the jobs); made from the settings when not given.
    graph: GraphStore | None = None
    progress: ProgressCallback | None = None
    # Called with the episode title as soon as the AI has chosen one (research, then script).
    on_title: Callable[[str], Awaitable[None] | None] | None = None
    # Called with what Claude does right now (a tool use), at most once per ACTIVITY_INTERVAL.
    on_activity: ActivityCallback | None = None
    log: EpisodeLog = field(init=False)
    _last_activity: float | None = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self.log = EpisodeLog(self.job_dir / "log.jsonl")
        if self.graph is None:
            self.graph = GraphStore(self.settings.db_path)

    async def notify(self, stage: str, message: str, log: bool = True) -> None:
        """Report the current step. ``log=False`` for frequent updates (they stay out of log.jsonl)."""
        if log:
            self.log.write("progress", stage=stage, message=message)
        self._last_activity = None  # the next activity line is shown at once
        if self.progress:
            maybe = self.progress(stage, message)
            if maybe is not None:
                await maybe

    async def activity(self, text: str, label: str = "") -> None:
        """What Claude does right now, e.g. „sucht im Web: …“; with ``label`` (a parallel scout) as a prefix.

        Stored apart from the message and throttled: the first line of a step passes at once, then at most
        one per ACTIVITY_INTERVAL. Never logged, never raises."""
        if self.on_activity is None:
            return
        moment = time.monotonic()
        if self._last_activity is not None and moment - self._last_activity < ACTIVITY_INTERVAL:
            return
        self._last_activity = moment
        await emit_activity(self.on_activity, f"{label}: {text}" if label else text)

    async def run_claude(self, call: ClaudeCall, label: str = ""):
        """Run a Claude call with its activity lines going to ``activity`` (``label`` prefixes them)."""
        if call.on_activity is None:
            call.on_activity = lambda text: self.activity(text, label)
        return await self.claude.run(call)

    def log_claude(self, stage: str, model: str, result, **extra) -> None:
        """One ``claude`` log entry per call: model, cost, turns, tokens, skills."""
        self.log.write(
            "claude", stage=stage, model=model, cost_usd=result.cost_usd, turns=result.num_turns,
            tokens=getattr(result, "tokens", {}) or {}, skills_used=result.skills_used,
            tools_used=getattr(result, "tools_used", []), **extra,
        )

    async def set_title(self, title: str) -> None:
        title = custom_title(self.job_dir) or " ".join((title or "").split())[:120]
        if title and self.on_title:
            maybe = self.on_title(title)
            if maybe is not None:
                await maybe

    def path(self, name: str) -> Path:
        return self.job_dir / name


CUSTOM_TITLE_FILE = "custom_title.txt"


def custom_title(job_dir: Path) -> str:
    """The title the listener set by hand ('' if none); it wins over every title Claude writes."""
    try:
        return " ".join((job_dir / CUSTOM_TITLE_FILE).read_text(encoding="utf-8").split())
    except OSError:
        return ""


def current_title(job_dir: Path) -> str:
    """The best title known so far: the listener's own, else from the script, else from the research notes."""
    if custom := custom_title(job_dir):
        return custom
    script = job_dir / "script.json"
    if script.exists():
        return json.loads(script.read_text(encoding="utf-8")).get("title", "")
    research = job_dir / "research.md"
    if research.exists():
        first = research.read_text(encoding="utf-8").split("\n", 1)[0]
        return first.removeprefix("# ").strip()
    return ""


def slugify(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text.replace("ß", "ss")).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:max_len].rstrip("-") or "episode"


def prompt_context(settings: Settings, request: EpisodeRequest) -> dict:
    minutes = request.options.length.minutes
    return {
        "podcast_name": settings.podcast_name,
        "host_name": settings.host_name,
        "expert_name": settings.expert_name,
        "minutes": minutes,
        "target_words": minutes * settings.words_per_minute,
        "research_depth": request.options.research_depth.value,
        "language": request.options.language.value,
        "language_name": request.options.language.english_name,
        "handout": request.options.handout,
    }


def create_job(settings: Settings, request: EpisodeRequest, prompts: PromptStore) -> Path:
    """Create a job directory with a frozen copy of the request and resolved prompts."""
    ctx = prompt_context(settings, request)
    blocks = prompts.resolve(ctx, request.options.block_overrides)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{slugify(request.topic)}"
    job_dir = settings.episodes_dir / base
    for n in range(2, 100):  # several episodes with a similar topic in the same second (a planned branch)
        if not job_dir.exists():
            break
        job_dir = settings.episodes_dir / f"{base}-{n}"
    job_dir.mkdir(parents=True, exist_ok=False)
    (job_dir / "request.json").write_text(
        json.dumps(
            {"request": request.model_dump(mode="json"), "context": ctx, "blocks": blocks},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return job_dir


def load_context(
    job_dir: Path,
    settings: Settings,
    claude: ClaudeRunner | None = None,
    tts: TTSProvider | None = None,
    graph: GraphStore | None = None,
) -> EpisodeContext:
    data = json.loads((job_dir / "request.json").read_text(encoding="utf-8"))
    request = EpisodeRequest.model_validate(data["request"])
    return EpisodeContext(
        job_dir=job_dir,
        request=request,
        blocks=data["blocks"],
        prompt_context=data["context"],
        settings=settings,
        skills=SkillStore(settings.skills_dir, settings.data_dir / "skills.json"),
        claude=claude or AgentSDKRunner(max_parallel=settings.claude_max_parallel),
        tts=tts or make_tts(settings, request.options.language.value, request.options.tts),
        graph=graph,
    )


def _stages(kind: str = "episode"):
    from app.pipeline import audio, expand, graph_plan, handout, memory, research, script, speech

    if kind == "plan":
        return [research, graph_plan]
    if kind == "expand":
        return [expand]
    return [research, script, handout, speech, audio, memory]


STAGE_NAMES = ["research", "script", "handout", "tts", "audio", "memory"]
PLAN_STAGE_NAMES = ["research", "graph_plan"]
EXPAND_STAGE_NAMES = ["expand"]
KIND_STAGE_NAMES = {"episode": STAGE_NAMES, "plan": PLAN_STAGE_NAMES, "expand": EXPAND_STAGE_NAMES}
# The file whose existence marks a stage as finished.
STAGE_ARTIFACTS = {
    "research": "research.md",
    "script": "script.json",
    "handout": "handout.pdf",
    "tts": "clips/manifest.json",
    "audio": "episode.mp3",
    "memory": "memory.json",
    "graph_plan": "graph_plan.json",
    "expand": "expand.json",
}
# The result file of the job kinds that are no episodes.
RESULT_FILES = {"plan": "graph_plan.json", "expand": "expand.json"}


def stages_of_kind(kind: str) -> list[str]:
    """Stage names of a job kind (``episode``, ``plan`` or ``expand``)."""
    return KIND_STAGE_NAMES[kind]


def stages_for(handout: bool) -> list[str]:
    """The stages an episode actually runs (the handout is optional)."""
    return [s for s in STAGE_NAMES if handout or s != "handout"]


async def run_pipeline(
    ctx: EpisodeContext,
    progress: ProgressCallback | None = None,
    from_stage: str | None = None,
    kind: str = "episode",
) -> Path:
    stages = _stages(kind)
    names = [s.NAME for s in stages]
    if from_stage is not None and from_stage not in names:
        raise ValueError(f"Unknown stage {from_stage!r}; choose from {names}")
    ctx.progress = progress
    force = False
    for stage in stages:
        force = force or stage.NAME == from_stage
        if hasattr(stage, "enabled") and not stage.enabled(ctx):
            continue  # optional stage switched off for this episode
        if not force and stage.is_done(ctx):
            ctx.log.write("stage_skipped", stage=stage.NAME)
            continue
        if force and hasattr(stage, "reset"):
            stage.reset(ctx)  # drop intermediate artifacts so nothing stale is reused
        await ctx.notify(stage.NAME, stage.DESCRIPTION)
        ctx.log.write("stage_start", stage=stage.NAME)
        started = time.monotonic()
        try:
            await stage.run(ctx)
        except NeedsInput as exc:
            ctx.log.write("waiting", stage=stage.NAME, questions=len(exc.questions))
            raise
        except Exception as exc:
            ctx.log.write("stage_error", stage=stage.NAME, error=log_text(exc))
            raise
        ctx.log.write("stage_done", stage=stage.NAME, seconds=round(time.monotonic() - started, 1))
    return ctx.path(RESULT_FILES.get(kind, "episode.mp3"))
