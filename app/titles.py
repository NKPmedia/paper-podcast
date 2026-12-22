"""The "Titel generieren" button: one cheap Claude call that suggests a title for an episode or planned node.

The call has no tools and only a few turns, runs on the model of the small jobs (``research_scout_model``)
and follows the same title rule as the pipeline prompts (``app.models.TITLE_RULE``). It is a quick helper
for the web UI, so it must not wait in the shared process queue behind a 30-minute episode job: it gets its
own runner without the parallel limit, and at most one such call runs at a time per app. Nothing is changed
by a suggestion; saving is ``JobService.set_title``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from app.claude import AgentSDKRunner, ClaudeCall, ClaudeError, ClaudeRunner, claude_auth_configured
from app.config import Settings
from app.errors import PodcastError
from app.models import MAX_TITLE_CHARS, Language, TitleSuggestion, json_schema
from app.prompts import render_stage

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 50
MAX_TURNS = 4  # the structured answer takes a tool turn; leaves room for one correction
STAGE = "title"
MAX_TEXT = 1500  # characters of topic or summary sent along (a pasted long request stays cheap)


class TitleError(PodcastError):
    """A suggestion that could not be made; the message is German and shown next to the form."""


def clean_title(text: str) -> str:
    """One line, no quotes or trailing full stop, at most ``MAX_TITLE_CHARS`` (cut at a word end)."""
    quotes = "\"'„“”‚‘’«»"
    title = " ".join((text or "").split()).strip(quotes + " ")
    title = re.sub(r"(?<!\.)\.$", "", title).strip(quotes + " ")
    if len(title) > MAX_TITLE_CHARS:
        cut = title[:MAX_TITLE_CHARS]
        title = (cut.rsplit(" ", 1)[0] if " " in cut[MAX_TITLE_CHARS // 2:] else cut).rstrip(" :,;–-")
    return title


def _short(text: str, limit: int = MAX_TEXT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


class TitleSuggester:
    def __init__(self, settings: Settings, runner: ClaudeRunner | None = None, timeout: float = TIMEOUT_SECONDS):
        self.settings = settings
        self.injected = runner is not None
        # No parallel limit (see the module docstring); no retries: the listener can simply press the button again.
        self.runner = runner or AgentSDKRunner(max_parallel=None)
        self.timeout = timeout
        self._lock = asyncio.Lock()

    @property
    def model(self) -> str:
        return self.settings.research_scout_model  # the cheapest model setting, also used for the scouts

    async def suggest(self, *, topic: str, language: Language, research_mode: str = "episode", current: str = "",
                      summary: str = "", chapters: list[str] | None = None, goal: str = "",
                      covers: list[str] | None = None):
        """The cleaned suggestion and the ``ClaudeResult`` (for the cost). Raises ``TitleError``."""
        topic = _short(topic)
        if not topic.strip():
            raise TitleError("Ohne Thema lässt sich kein Titel erzeugen. Bitte trag zuerst ein Thema ein.")
        if not self.injected and not claude_auth_configured():
            raise TitleError("Claude ist nicht eingerichtet: Es fehlt der Claude-Token. Trag ihn unter "
                             "Einstellungen → Claude ein.")
        if self._lock.locked():
            raise TitleError("Es wird gerade schon ein Titel generiert. Bitte einen Moment warten und noch "
                             "einmal drücken.")
        prompt = render_stage(
            "title", topic=topic, language_name=language.english_name, research_mode=research_mode,
            current=" ".join((current or "").split())[:200], summary=_short(summary, 800),
            chapters=[" ".join(c.split())[:100] for c in (chapters or [])][:12], goal=_short(goal, 600),
            covers=[" ".join(c.split())[:150] for c in (covers or [])][:8],
        )
        cwd = self.settings.data_dir / "title-calls"
        cwd.mkdir(parents=True, exist_ok=True)
        call = ClaudeCall(prompt=prompt, cwd=cwd, tools=[], output_schema=json_schema(TitleSuggestion),
                          max_turns=MAX_TURNS, model=self.model, label="Titel", retry=False)
        async with self._lock:
            try:
                result = await asyncio.wait_for(self.runner.run(call), self.timeout)
            except asyncio.TimeoutError:
                raise TitleError("Claude hat nicht rechtzeitig geantwortet (nach 50 Sekunden abgebrochen). "
                                 "Versuch es gleich noch einmal.") from None
            except ClaudeError as exc:
                raise TitleError(f"Der Titel konnte nicht erzeugt werden. {exc.message}", exc.details) from exc
            except PodcastError:
                raise
            except Exception as exc:  # a crashed runner must not become a 500
                log.exception("title suggestion failed")
                raise TitleError(f"Der Titel konnte nicht erzeugt werden ({type(exc).__name__}). Versuch es "
                                 "gleich noch einmal.") from exc
        try:
            title = clean_title(TitleSuggestion.model_validate(result.structured).title)
        except ValueError:
            title = ""
        if not title:
            raise TitleError("Claude hat keinen brauchbaren Titel geliefert. Drück noch einmal auf „Titel "
                             "generieren“.", getattr(result, "text", ""))
        return title, result


def log_cost(job_dir: Path, model: str, result) -> None:
    """Record the call in the job's log.jsonl like every other Claude call (the shown costs stay right)."""
    from app.pipeline import EpisodeLog

    EpisodeLog(job_dir / "log.jsonl").write(
        "claude", stage=STAGE, model=model, cost_usd=result.cost_usd, turns=result.num_turns,
        tokens=getattr(result, "tokens", {}) or {}, skills_used=[], tools_used=[], step="title")
