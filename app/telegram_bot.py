"""Telegram bot: request episodes, plan series, follow their progress, receive the audio.

The bot offers everything the web UI offers for making episodes: all episode
options (including extra wishes, prior knowledge, prompt additions and extra
skills), follow-up episodes, series (with Claude's series planning), answering the
clarifying questions, resuming, re-generating from a stage and deleting.

The bot logic (``TelegramBot``) talks to Telegram only through the small
``Messenger`` interface, so it can be tested without network access. The
python-telegram-bot adapter at the bottom connects it to the real Bot API
(long polling, so no inbound port is needed).

Only chat IDs in ``TELEGRAM_ALLOWED_CHAT_IDS`` are served. With an empty list the
bot runs in setup mode and answers every chat with its chat ID.

Callback data is at most 64 bytes. Job IDs are at most 56 characters, so button
data carries a one-letter kind, the job ID and at most one short argument; menus
that need more remember their context per message (``drafts``, ``plan_drafts``,
``menus``).
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from jinja2 import TemplateSyntaxError, UndefinedError
from pydantic import ValidationError

from app import library
from app.config import Settings
from app.db import Job
from app.errors import split_error
from app.tts import TTS_LABELS, resolve_tts
from app.jobs import JobError, JobService, Worker
from app.models import (
    MAX_PLANNED, MIN_PLANNED, Audience, EpisodeOptions, EpisodeRequest, Language, Length, ResearchDepth, SourceFilter,
)
from app.feed import TEXT as FEED_TEXT, episode_language
from app.pipeline import clarify, series_plan
from app.pipeline.research import depth_hint
from app.pipeline import PLAN_STAGE_NAMES, STAGE_ARTIFACTS, stages_for
from app.prompts import BLOCK_DESCRIPTIONS, BLOCK_TITLES
from app.series import SeriesError, SeriesStore
from app.skills import SkillStore

log = logging.getLogger(__name__)

Button = tuple[str, str]  # (label, callback data)
Keyboard = list[list[Button]]

MAX_AUDIO_BYTES = 49 * 1024 * 1024  # Bot API upload limit is 50 MB
MAX_TOPIC = 2000
MAX_TEXT = 3000  # wishes, prompt additions, series goals and plan changes
STAGE_LABELS = {"research": "Recherche", "script": "Skript", "handout": "Handout", "tts": "Sprachausgabe",
                "audio": "Audio", "memory": "Verknüpfung",
                "series_plan": "Reihenplanung"}
STAGE_CODES = {"research": "r", "script": "s", "handout": "h", "tts": "t", "audio": "a", "memory": "m",
               "series_plan": "p"}
CODE_STAGES = {code: stage for stage, code in STAGE_CODES.items()}
SOURCE_LABELS = {"all": "alle", "peer_reviewed": "nur peer-reviewed", "top": "nur Top-Konferenzen/-Paper"}
SOURCE_BUTTONS = {"all": "Alle", "peer_reviewed": "Peer-reviewed", "top": "Top"}
LENGTH_LABELS = {"kurz": "Kurz (~5 min)", "mittel": "Mittel (~12 min)", "lang": "Lang (~25 min)"}
LENGTH_BUTTONS = {"kurz": "Kurz · 5 min", "mittel": "Mittel · 12 min", "lang": "Lang · 25 min"}
DEPTH_LABELS = {"quick": "Schnell", "medium": "Normal", "deep": "Gründlich"}
DEPTH_HINTS = {d.value: depth_hint(d) + (", dauert länger" if d is ResearchDepth.deep else "") for d in ResearchDepth}
LANGUAGE_LABELS = {"de": "🇩🇪 Deutsch", "en": "🇬🇧 English"}
AUDIENCE_LABELS = {"regular": "kennt die bisherigen Folgen (Bekanntes nur kurz auffrischen, tiefer einsteigen)",
                   "newcomer": "Neueinsteiger (alles erklären, auch was frühere Folgen schon erklärt haben)"}
AUDIENCE_BUTTONS = {"regular": "👥 Kenne die Folgen", "newcomer": "🆕 Neueinsteiger"}
STATUS_ICONS = {"queued": "⏳", "running": "⚙️", "waiting": "❓", "done": "✅", "failed": "❌", "cancelled": "🚫"}
STATUS_LABELS = {"queued": "Wartet", "running": "Läuft", "waiting": "Rückfragen", "done": "Fertig", "failed": "Fehler",
                 "cancelled": "Abgebrochen"}
DRAFT_VIEWS = ("main", "more", "series", "follows", "blocks", "skills")
CLEAR_HINT = "\n<i>Schick „-“, um es zu löschen.</i>"

HELP = (
    "<b>Paper Podcast</b>\n"
    "Schick mir ein Thema oder eine Paper-Beschreibung als Nachricht. Danach wählst du Länge, Recherche-Tiefe, "
    "Sprache und mehr; unter „⚙️ Mehr Optionen“ findest du Wünsche, Vorwissen, Reihe, Folgeepisode, "
    "Prompt-Zusätze und Skills.\n\n"
    "/neu &lt;Thema&gt; – neue Episode\n"
    "/aktuell – laufende Jobs und neueste Episode\n"
    "/liste – die letzten Episoden (zum Antippen: Folgeideen, Reihe, Neu erzeugen, Löschen)\n"
    "/reihen – Reihen ansehen, geplante Folgen anlegen, Planung anpassen\n"
    "/planen &lt;Ziel&gt; – eine Reihe von Claude planen lassen\n"
    "/status – Warteschlange\n"
    "/abbrechen – laufenden Job abbrechen"
)

COMMANDS = [
    ("neu", "Neue Episode zu einem Thema"),
    ("aktuell", "Laufende Jobs und neueste Episode"),
    ("liste", "Die letzten Episoden"),
    ("folge", "Episode aus der Liste senden"),
    ("reihen", "Reihen und geplante Folgen"),
    ("planen", "Reihe von Claude planen lassen"),
    ("status", "Warteschlange anzeigen"),
    ("abbrechen", "Laufenden Job abbrechen"),
    ("hilfe", "Hilfe"),
]
ALIASES = {"start": "hilfe", "help": "hilfe", "new": "neu", "current": "aktuell", "list": "liste",
           "get": "folge", "cancel": "abbrechen", "series": "reihen", "plan": "planen"}


class Messenger(Protocol):
    async def send_text(self, chat_id: int, text: str, keyboard: Keyboard | None = None) -> int: ...

    async def edit_text(self, chat_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None: ...

    async def send_audio(
        self, chat_id: int, path: Path | None, *, file_id: str | None, title: str, performer: str,
        duration: int, caption: str,
    ) -> str: ...

    async def send_document(self, chat_id: int, path: Path | None, *, file_id: str | None, filename: str,
                            caption: str) -> str: ...

    async def answer_callback(self, callback_id: str, text: str = "") -> None: ...


@dataclass
class Draft:
    """A new episode being set up in one message."""

    topic: str
    length: str = Length.mittel.value
    depth: str = ResearchDepth.medium.value
    handout: bool = False
    language: str = Language.de.value
    clarify: bool = True
    tts: str = "edge"
    source_filter: str = "all"
    audience: str = Audience.regular.value
    extra: str = ""
    blocks: dict[str, str] = field(default_factory=dict)  # additions to prompt blocks, this episode only
    skills: list[str] = field(default_factory=list)  # extra skills, this episode only
    series: str = ""  # existing series the episode joins as its next part
    new_series: str = ""  # title of a new series the episode starts
    follows: str = ""  # finished episode this one builds on
    view: str = "main"
    choices: list[str] = field(default_factory=list)  # what the numbered buttons of the current view stand for


@dataclass
class PlanDraft:
    """A series planning being set up in one message (a new series, or the continuation of one)."""

    goal: str
    series_id: str = ""
    title: str = ""
    count: int = 0  # 0: Claude decides
    length: str = Length.mittel.value
    depth: str = ResearchDepth.medium.value
    handout: bool = False
    language: str = Language.de.value
    tts: str = "edge"
    source_filter: str = "all"
    audience: str = Audience.regular.value


@dataclass
class PendingInput:
    """The bot asked for a text message; the next one in this chat is the answer."""

    kind: str
    message_id: int  # the message that asked; tapping one of its buttons withdraws the question
    ref: str = ""  # the draft message ID, series ID or job ID the answer belongs to


@dataclass
class AnswerSession:
    """Clarifying questions of one job, asked one at a time in one message."""

    job_id: str
    questions: list[dict]
    message_id: int = 0
    index: int = 0
    answers: list[str] = field(default_factory=list)


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def fmt_duration(seconds: int | None) -> str:
    return f"{(seconds or 0) // 60}:{(seconds or 0) % 60:02d}"


def short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def mark(label: str, on: bool) -> str:
    return f"✓ {label}" if on else label


class TelegramBot:
    def __init__(self, settings: Settings, service: JobService, worker: Worker, messenger: Messenger):
        self.settings = settings
        self.service = service
        self.store = service.store
        self.worker = worker
        self.messenger = messenger
        self.series_store = SeriesStore(settings.series_path, settings.episodes_dir)
        self.skill_store = SkillStore(settings.skills_dir, settings.data_dir / "skills.json")
        self.drafts: dict[tuple[int, int], Draft] = {}
        self.plan_drafts: dict[tuple[int, int], PlanDraft] = {}
        self.menus: dict[tuple[int, int], str] = {}  # series menu message -> its episode
        self.inputs: dict[int, PendingInput] = {}  # chat_id -> text the bot is waiting for
        self.sessions: dict[int, AnswerSession] = {}  # chat_id -> questions being answered
        self.max_audio_bytes = MAX_AUDIO_BYTES
        self._last_status_text: dict[tuple[int, int], str] = {}

    # --- access ---------------------------------------------------------------------

    @property
    def allowed(self) -> set[int]:
        return self.settings.telegram_chat_ids

    async def check_access(self, chat_id: int) -> bool:
        if chat_id in self.allowed:
            return True
        if not self.allowed:  # setup mode
            await self.messenger.send_text(
                chat_id,
                f"Dieser Bot ist noch nicht eingerichtet.\nDeine Chat-ID: <code>{chat_id}</code>\n"
                "Trage sie in <code>TELEGRAM_ALLOWED_CHAT_IDS</code> ein und starte den Server neu.",
            )
        else:
            log.warning("Ignoring Telegram chat %s (not in TELEGRAM_ALLOWED_CHAT_IDS)", chat_id)
        return False

    # --- incoming -------------------------------------------------------------------

    async def handle_command(self, chat_id: int, command: str, args: list[str]) -> None:
        if not await self.check_access(chat_id):
            return
        self.inputs.pop(chat_id, None)  # a command means the user moved on
        command = ALIASES.get(command.lower(), command.lower())
        handler = {
            "hilfe": lambda: self.messenger.send_text(chat_id, HELP),
            "neu": lambda: self.new_draft(chat_id, " ".join(args)),
            "aktuell": lambda: self.cmd_current(chat_id),
            "liste": lambda: self.cmd_list(chat_id),
            "folge": lambda: self.cmd_get(chat_id, args),
            "reihen": lambda: self.cmd_series(chat_id),
            "planen": lambda: self.cmd_plan(chat_id, " ".join(args)),
            "status": lambda: self.cmd_status(chat_id),
            "abbrechen": lambda: self.cmd_cancel(chat_id),
        }.get(command)
        if handler is None:
            await self.messenger.send_text(chat_id, "Unbekannter Befehl.\n\n" + HELP)
        else:
            await handler()

    async def handle_text(self, chat_id: int, text: str) -> None:
        if not await self.check_access(chat_id):
            return
        session = self.sessions.get(chat_id)
        if session and not self._still_waiting(session):
            self.sessions.pop(chat_id, None)  # answered elsewhere (another chat, the web UI): normal text again
            session = None
        if session and session.index >= len(session.questions):
            session = None
        pending = self.inputs.get(chat_id)
        if pending and not (session and session.message_id > pending.message_id):  # the newer question wins
            self.inputs.pop(chat_id)
            await self._receive_input(chat_id, pending, text.strip())
            return
        if session:
            if session.questions[session.index].get("allow_free_text", True):
                await self._record_answer(chat_id, session, text.strip())
            else:
                await self.messenger.send_text(chat_id, "Bitte wähle eine der Antworten oben aus.")
            return
        await self.new_draft(chat_id, text)

    async def handle_callback(self, chat_id: int, message_id: int, callback_id: str, data: str) -> None:
        if chat_id not in self.allowed:
            await self.messenger.answer_callback(callback_id)
            return
        pending = self.inputs.get(chat_id)
        if pending and pending.message_id == message_id:
            self.inputs.pop(chat_id)  # a button on the asking message withdraws the question
        kind, _, rest = data.partition(":")
        try:
            if kind == "d":
                await self._draft_callback(chat_id, message_id, callback_id, rest)
            elif kind == "p":
                await self._plan_callback(chat_id, message_id, callback_id, rest)
            elif kind == "z":
                await self._series_callback(chat_id, message_id, callback_id, rest)
            elif kind == "E":
                await self._episode_series_callback(chat_id, message_id, callback_id, rest)
            elif kind == "q":
                await self._question_callback(chat_id, message_id, callback_id, rest)
            elif kind == "_":
                await self.messenger.edit_text(chat_id, message_id, "Abgebrochen – nichts geändert.")
                await self.messenger.answer_callback(callback_id)
            elif kind in ("F", "R"):
                job_id, _, arg = rest.rpartition(":")
                job = self.store.get(job_id) if job_id else None
                if job is None:
                    await self.messenger.answer_callback(callback_id, "Nicht mehr verfügbar")
                elif kind == "F":
                    await self._start_follow_up(chat_id, callback_id, job, arg)
                else:
                    await self._regenerate(chat_id, message_id, callback_id, job, arg)
            else:
                await self._job_callback(chat_id, message_id, callback_id, kind, rest)
        except (JobError, SeriesError) as exc:
            await self.messenger.answer_callback(callback_id, str(exc))

    async def _job_callback(self, chat_id: int, message_id: int, callback_id: str, kind: str, job_id: str) -> None:
        job = self.store.get(job_id) if job_id else None
        if kind == "a" and job:
            await self.messenger.answer_callback(callback_id)
            await self.start_questions(chat_id, job)
        elif kind == "r" and job:
            self.service.retry(job_id)
            await self.messenger.answer_callback(callback_id, "Wird fortgesetzt")
            await self._set_status_message(self.store.get(job_id), chat_id, message_id)
        elif kind == "c" and job:  # ask first: a cancelled research run costs time and quota
            text, _ = self.status_text(job)
            await self.messenger.edit_text(chat_id, message_id, text + "\n\n<b>Wirklich abbrechen?</b> "
                                           "Fertige Schritte bleiben erhalten.",
                                           [[("Ja, abbrechen", f"C:{job.id}"), ("Nein, weiterlaufen", f"k:{job.id}")]])
            self._last_status_text.pop((chat_id, message_id), None)
            await self.messenger.answer_callback(callback_id)
        elif kind == "C" and job:
            await self.service.cancel(job_id)
            await self.messenger.answer_callback(callback_id, "Wird abgebrochen")
        elif kind == "k" and job:
            self._last_status_text.pop((chat_id, message_id), None)
            await self._edit_status(job, chat_id, message_id)
            await self.messenger.answer_callback(callback_id)
        elif kind == "g" and job:
            await self.messenger.answer_callback(callback_id, "Wird gesendet")
            await self.send_episode(chat_id, job)
        elif kind == "l":
            await self.messenger.answer_callback(callback_id, "Wird gesendet")
            done = self._done_jobs(1)
            if done:
                await self.send_episode(chat_id, done[0])
        elif kind == "f" and job:
            await self.messenger.answer_callback(callback_id)
            await self.send_follow_ups(chat_id, job)
        elif kind == "o" and job:
            await self.messenger.answer_callback(callback_id)
            await self._ask_new(chat_id, "follow", job.id,
                                f"✍️ <b>Eigene Folgeepisode</b> zu <b>{esc(job.display_title)}</b>\n\n"
                                "Worum soll sie gehen? Sie knüpft an diese Folge an, statt ihre Grundlagen zu "
                                "wiederholen.")
        elif kind == "e" and job:
            await self.messenger.answer_callback(callback_id)
            text, keyboard = self._episode_series_view(job)
            menu_id = await self.messenger.send_text(chat_id, text, keyboard)
            self.menus[(chat_id, menu_id)] = job.id
        elif kind == "n" and job:
            await self.messenger.answer_callback(callback_id)
            await self.send_stage_picker(chat_id, job)
        elif kind == "x" and job:
            await self.messenger.answer_callback(callback_id)
            if job.active:
                raise JobError("Laufende Jobs zuerst abbrechen")
            await self.messenger.send_text(
                chat_id, f"🗑 <b>{esc(job.display_title)}</b> wirklich löschen? Audio, Skript, Handout und Recherche "
                         "werden entfernt.", [[("Ja, löschen", f"X:{job.id}"), ("Nein", "_:")]])
        elif kind == "X" and job:
            self.service.delete(job.id)
            self.series_store.remove_episode(job.id)
            await self.messenger.answer_callback(callback_id, "Gelöscht")
            await self.messenger.edit_text(chat_id, message_id, f"🗑 Gelöscht: {esc(job.display_title)}")
        else:
            await self.messenger.answer_callback(callback_id, "Nicht mehr verfügbar")

    # --- asking for text --------------------------------------------------------------

    async def _ask(self, chat_id: int, message_id: int, kind: str, ref: str, text: str, back: str) -> None:
        """Turn a menu message into a question; its button goes back to the menu."""
        self.inputs[chat_id] = PendingInput(kind, message_id, ref)
        await self.messenger.edit_text(chat_id, message_id, text + "\n\n<i>Schreib es einfach als Nachricht.</i>",
                                       [[("↩ Zurück", back)]])

    async def _ask_new(self, chat_id: int, kind: str, ref: str, text: str) -> None:
        """Ask in a new message, with a button to withdraw the question."""
        message_id = await self.messenger.send_text(
            chat_id, text + "\n\n<i>Schreib es einfach als Nachricht.</i>", [[("✖ Abbrechen", "_:")]])
        self.inputs[chat_id] = PendingInput(kind, message_id, ref)

    async def _receive_input(self, chat_id: int, pending: PendingInput, text: str) -> None:
        limit = MAX_TOPIC if pending.kind in ("draft:topic", "follow", "series_add") else MAX_TEXT
        if not text or len(text) > limit:
            self.inputs[chat_id] = pending  # still waiting
            await self.messenger.send_text(chat_id, f"Das ist zu lang (höchstens {limit} Zeichen). Bitte kürzer."
                                           if text else "Bitte schreib einen Text.")
            return
        kind, ref = pending.kind, pending.ref
        clear = text == "-"
        try:
            if kind.startswith("draft:"):
                await self._draft_input(chat_id, pending, kind.removeprefix("draft:"), text, clear)
            elif kind.startswith("plan:"):
                await self._plan_input(chat_id, pending, kind.removeprefix("plan:"), text, clear)
            elif kind == "plan_new":
                await self.messenger.edit_text(chat_id, pending.message_id, "✓ Ziel übernommen.")
                await self.new_plan_draft(chat_id, text)
            elif kind == "follow":
                job = self.store.get(ref)
                if job is None:
                    raise SeriesError("Die Episode gibt es nicht mehr.")
                await self.messenger.edit_text(chat_id, pending.message_id, "✓ Thema übernommen.")
                await self.new_draft(chat_id, text, parent=job)
            elif kind == "series_add":
                series = self._series(ref)
                await self.messenger.edit_text(chat_id, pending.message_id, "✓ Thema übernommen.")
                await self.new_draft(chat_id, text, series_id=series["id"])
            elif kind == "series_new":
                series = self.series_store.create(text)
                await self.messenger.edit_text(chat_id, pending.message_id,
                                               f"✓ Reihe „{esc(series['title'])}“ angelegt.")
                await self.messenger.send_text(chat_id, *self._series_view(series))
            elif kind in ("series_title", "series_arc"):
                series = self._series(ref)
                if kind == "series_title":
                    self.series_store.update(ref, text, series.get("arc", ""))
                else:
                    self.series_store.update(ref, series["title"], "" if clear else text)
                await self.messenger.edit_text(chat_id, pending.message_id, "✓ Gespeichert.")
                await self.messenger.send_text(chat_id, *self._series_view(self._series(ref)))
            elif kind == "series_revise":
                series = self._series(ref)
                plan_job = self._plan_job(series)
                if plan_job is None:
                    raise SeriesError("Diese Reihe hat noch keine Planung, die angepasst werden könnte.")
                self.service.revise_series_plan(plan_job.id, text)
                await self.messenger.edit_text(
                    chat_id, pending.message_id, "✓ Claude passt die Planung an; die Recherche wird wiederverwendet. "
                                                 "Das dauert meist wenige Minuten.")
                await self._new_status_message(chat_id, self.store.get(plan_job.id))
            elif kind == "episode_series_new":
                job = self.store.get(ref)
                if job is None:
                    raise SeriesError("Die Episode gibt es nicht mehr.")
                series = self.series_store.create(text, "", [job.id])
                await self.messenger.edit_text(
                    chat_id, pending.message_id, f"✓ Reihe „{esc(series['title'])}“ angelegt, "
                                                 f"<b>{esc(job.display_title)}</b> ist Teil 1. Folgeepisoden dieser "
                                                 "Folge setzen die Reihe fort.")
        except (JobError, SeriesError, ValueError) as exc:
            await self.messenger.send_text(chat_id, f"Das hat nicht geklappt: {esc(str(exc))}")

    # --- new episode ------------------------------------------------------------------

    def _draft_text(self, draft: Draft) -> str:
        lines = [
            f"<b>Neue Episode</b>\n{esc(draft.topic)}\n",
            f"Länge: {LENGTH_LABELS[draft.length]}",
            f"Recherche: {DEPTH_LABELS[draft.depth]} ({DEPTH_HINTS[draft.depth]})",
            f"Handout: {'ja (PDF)' if draft.handout else 'nein'}",
            f"Sprache: {LANGUAGE_LABELS[draft.language]}",
            f"Rückfragen: {'erlaubt, falls das Thema unklar ist' if draft.clarify else 'nein'}",
            f"Quellen: {SOURCE_LABELS[draft.source_filter]}",
            f"Stimme: {TTS_LABELS[draft.tts]}"
            + (f" ({TTS_LABELS['gemini' if draft.tts == 'edge' else 'edge']} springt bei Problemen ein)"
               if self.settings.gemini_api_key else ""),
            f"Vorwissen: {AUDIENCE_LABELS[draft.audience]}",
        ]
        if draft.extra:
            lines.append(f"Wünsche: {esc(short(draft.extra, 300))}")
        if draft.follows:
            parent = library.episode(self.settings.episodes_dir, draft.follows)
            lines.append(f"Knüpft an: {esc((parent or {}).get('title', draft.follows))}")
        if draft.series:
            series = self.series_store.get(draft.series)
            if series:
                lines.append(f"Reihe: {esc(series['title'])} (wird Teil {len(series['episodes']) + 1})")
        elif draft.new_series:
            lines.append(f"Reihe: neue Reihe „{esc(draft.new_series)}“ (wird Teil 1)")
        if draft.blocks:
            lines.append("Prompt-Zusätze: " + ", ".join(BLOCK_TITLES.get(n, n) for n in draft.blocks))
        if draft.skills:
            lines.append("Extra-Skills: " + esc(", ".join(draft.skills)))
        return "\n".join(lines)

    def _draft_view(self, draft: Draft) -> tuple[str, Keyboard]:
        text = self._draft_text(draft)
        start = [("▶ Starten", "d:go"), ("✖ Verwerfen", "d:x")]
        back_more = ("↩ Zurück", "d:v:more")
        if draft.view == "more":
            keyboard = [
                [(mark(AUDIENCE_BUTTONS[v], draft.audience == v), f"d:aud:{v}") for v in AUDIENCE_BUTTONS],
                [("✍️ Wünsche", "d:in:extra"), ("✏️ Thema ändern", "d:in:topic")],
                [(mark("📚 Reihe", bool(draft.series or draft.new_series)), "d:v:series"),
                 (mark("🔗 Knüpft an", bool(draft.follows)), "d:v:follows")],
                [(mark("📝 Prompt-Zusätze", bool(draft.blocks)), "d:v:blocks"),
                 (mark("🧩 Skills", bool(draft.skills)), "d:v:skills")],
                [("↩ Zurück", "d:v:main"), ("▶ Starten", "d:go")],
            ]
            return text + "\n\n<i>Weitere Optionen</i>", keyboard
        if draft.view == "series":
            all_series = self.series_store.all()
            keyboard = [[(mark(f"{short(s['title'], 40)} · Teil {len(s['episodes']) + 1}", draft.series == s["id"]),
                          f"d:ser:{s['id']}")] for s in all_series[-20:]]
            keyboard.append([(mark("➕ Neue Reihe", bool(draft.new_series)), "d:in:series"),
                             (mark("Keine Reihe", not draft.series and not draft.new_series), "d:ser:-")])
            keyboard.append([back_more])
            return text + "\n\n<i>Zu welcher Reihe gehört die Episode? Sie wird deren nächster Teil, kennt den roten " \
                          "Faden und die bisherigen Teile.</i>", keyboard
        if draft.view == "follows":
            entries = library.entries(self.settings.episodes_dir, limit=8)
            draft.choices = [e["id"] for e in entries]
            keyboard = [[(mark(short(e["title"], 50), draft.follows == e["id"]), f"d:fol:{i}")]
                        for i, e in enumerate(entries)]
            keyboard.append([(mark("Keine", not draft.follows), "d:fol:-"), back_more])
            hint = ("An welche Folge knüpft die Episode an? Sie baut darauf auf, statt die Grundlagen zu wiederholen."
                    if entries else "Noch keine fertigen Folgen, an die die Episode anknüpfen könnte.")
            return text + f"\n\n<i>{hint}</i>", keyboard
        if draft.view == "blocks":
            names = [n for n in BLOCK_TITLES if n in self.service.prompts.names()]
            buttons = [(mark(BLOCK_TITLES[n], n in draft.blocks), f"d:blk:{n}") for n in names]
            keyboard = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
            if draft.blocks:
                keyboard.append([("🗑 Alle Zusätze löschen", "d:blk:-")])
            keyboard.append([back_more])
            described = "\n".join(f"• <b>{BLOCK_TITLES[n]}</b>: {esc(BLOCK_DESCRIPTIONS.get(n, ''))}" for n in names)
            return (text + "\n\n<i>Ein Zusatz wird nur für diese Episode an den Prompt-Block angehängt – dauerhaft "
                    f"änderst du die Blöcke im Web unter „Prompts“.</i>\n{described}"), keyboard
        if draft.view == "skills":
            skills = self.skill_store.all()
            active = {n for names in self.skill_store.stage_config().values() for n in names}
            draft.choices = [n for n in sorted(skills) if n not in active]
            keyboard = [[(mark(short(n, 40), n in draft.skills), f"d:sk:{i}")] for i, n in enumerate(draft.choices)]
            keyboard.append([back_more])
            described = "\n".join(f"• <b>{esc(n)}</b>: {esc(short(skills[n].description, 140))}" for n in draft.choices)
            hint = ("Zusätzliche Skills für diese Episode:" if draft.choices
                    else "Alle Skills sind ohnehin aktiv.")
            if active:
                hint += f"\nOhnehin aktiv: {esc(', '.join(sorted(active)))}"
            return text + f"\n\n<i>{hint}</i>\n{described}".rstrip(), keyboard
        keyboard = [
            [(mark(LENGTH_BUTTONS[v], draft.length == v), f"d:len:{v}") for v in LENGTH_LABELS],
            [(mark("🔎 " + DEPTH_LABELS[v], draft.depth == v), f"d:dep:{v}") for v in DEPTH_LABELS],
            [(mark("📄 Handout (PDF)", draft.handout), "d:ho"), (mark("❓ Rückfragen", draft.clarify), "d:cl")],
            [(mark("📚 " + label, draft.source_filter == v), f"d:src:{v}") for v, label in SOURCE_BUTTONS.items()],
            [(mark(LANGUAGE_LABELS[v], draft.language == v), f"d:lang:{v}") for v in LANGUAGE_LABELS],
        ]
        if self.settings.gemini_api_key:  # without a key there is only Edge
            keyboard.append([(mark("🔊 " + label, draft.tts == v), f"d:tts:{v}") for v, label in TTS_LABELS.items()])
        keyboard.append([("⚙️ Mehr Optionen", "d:v:more")])
        keyboard.append(start)
        return text, keyboard

    async def new_draft(self, chat_id: int, topic: str, *, parent: Job | None = None, series_id: str = "") -> None:
        topic = topic.strip()
        if not topic:
            await self.messenger.send_text(chat_id, "Worum soll es gehen? Schick mir das Thema, z.B.\n/neu Das Mamba-Paper")
            return
        if len(topic) > MAX_TOPIC:
            await self.messenger.send_text(chat_id, f"Das Thema ist zu lang (max. {MAX_TOPIC} Zeichen).")
            return
        language = self.settings.default_language if self.settings.default_language in LANGUAGE_LABELS else "de"
        draft = Draft(topic=topic, language=language, tts=resolve_tts(self.settings), series=series_id)
        if parent is not None:  # a follow-up: same options as the episode it builds on, and the same series
            options = self.service.request(parent.id).options
            draft.length, draft.depth, draft.handout = options.length.value, options.research_depth.value, options.handout
            draft.language, draft.clarify, draft.audience = options.language.value, options.clarify, options.audience.value
            draft.tts, draft.source_filter = resolve_tts(self.settings, options.tts), options.source_filter.value
            draft.follows = parent.id if library.episode(self.settings.episodes_dir, parent.id) else ""
            if in_series := self.series_store.of_episode(parent.id):
                draft.series = in_series[0]["id"]
        text, keyboard = self._draft_view(draft)
        message_id = await self.messenger.send_text(chat_id, text, keyboard)
        self.drafts[(chat_id, message_id)] = draft

    async def _move_draft(self, chat_id: int, old_id: int, note: str, view: str) -> None:
        """Show the draft again at the bottom of the chat, after the user typed something."""
        draft = self.drafts.pop((chat_id, old_id))
        await self.messenger.edit_text(chat_id, old_id, f"{note} Die Einstellungen stehen jetzt unten.")
        draft.view = view
        text, keyboard = self._draft_view(draft)
        message_id = await self.messenger.send_text(chat_id, text, keyboard)
        self.drafts[(chat_id, message_id)] = draft

    async def _draft_input(self, chat_id: int, pending: PendingInput, what: str, text: str, clear: bool) -> None:
        draft = self.drafts.get((chat_id, int(pending.ref)))
        if draft is None:
            await self.messenger.send_text(chat_id, "Dieser Entwurf ist abgelaufen – bitte das Thema neu senden.")
            return
        view = "more"
        if what == "topic":
            if clear:
                raise ValueError("Das Thema kann nicht leer sein.")
            draft.topic, note = text, "✓ Thema geändert."
        elif what == "extra":
            draft.extra, note = ("", "✓ Wünsche gelöscht.") if clear else (text, "✓ Wünsche übernommen.")
        elif what == "series":
            draft.series = ""
            draft.new_series, note = ("", "✓ Keine neue Reihe.") if clear else (" ".join(text.split())[:120],
                                                                                "✓ Neue Reihe vorgemerkt.")
        elif what.startswith("block:"):
            name, view = what.removeprefix("block:"), "blocks"
            if clear:
                draft.blocks.pop(name, None)
                note = f"✓ Zusatz für „{BLOCK_TITLES.get(name, name)}“ gelöscht."
            else:
                draft.blocks[name], note = text, f"✓ Zusatz für „{BLOCK_TITLES.get(name, name)}“ übernommen."
        else:
            return
        await self._move_draft(chat_id, int(pending.ref), note, view)

    async def _draft_callback(self, chat_id: int, message_id: int, callback_id: str, action: str) -> None:
        draft = self.drafts.get((chat_id, message_id))
        if draft is None:
            await self.messenger.answer_callback(callback_id, "Abgelaufen – bitte neu senden")
            return
        name, _, value = action.partition(":")
        if name == "len" and value in LENGTH_LABELS:
            draft.length = value
        elif name == "dep" and value in DEPTH_LABELS:
            draft.depth = value
        elif name == "ho":
            draft.handout = not draft.handout
        elif name == "cl":
            draft.clarify = not draft.clarify
        elif name == "lang" and value in LANGUAGE_LABELS:
            draft.language = value
        elif name == "src" and value in SOURCE_LABELS:
            draft.source_filter = value
        elif name == "tts" and value in TTS_LABELS and self.settings.gemini_api_key:
            draft.tts = value
        elif name == "aud" and value in AUDIENCE_LABELS:
            draft.audience = value
        elif name == "v" and value in DRAFT_VIEWS:
            draft.view = value
        elif name == "ser":
            if value == "-":
                draft.series = draft.new_series = ""
            elif self.series_store.get(value):
                draft.series, draft.new_series = value, ""
        elif name == "fol":
            if value == "-":
                draft.follows = ""
            elif value.isdigit() and int(value) < len(draft.choices):
                draft.follows = draft.choices[int(value)]
        elif name == "sk" and value.isdigit() and int(value) < len(draft.choices):
            skill = draft.choices[int(value)]
            draft.skills = [s for s in draft.skills if s != skill] if skill in draft.skills else draft.skills + [skill]
        elif name == "blk" and value == "-":
            draft.blocks = {}
        elif name in ("blk", "in"):
            await self.messenger.answer_callback(callback_id)
            await self._ask_draft(chat_id, message_id, draft, value if name == "in" else f"block:{value}")
            return
        elif name == "x":
            del self.drafts[(chat_id, message_id)]
            await self.messenger.edit_text(chat_id, message_id, f"Verworfen: {esc(draft.topic)}")
            await self.messenger.answer_callback(callback_id)
            return
        elif name == "go":
            await self._start_draft(chat_id, message_id, callback_id, draft)
            return
        text, keyboard = self._draft_view(draft)
        await self.messenger.edit_text(chat_id, message_id, text, keyboard)
        await self.messenger.answer_callback(callback_id)

    async def _ask_draft(self, chat_id: int, message_id: int, draft: Draft, what: str) -> None:
        if what == "extra":
            text = ("✍️ <b>Zusätzliche Wünsche</b>\nz.B. „Fokus auf praktische Anwendungen“ oder „mit vielen "
                    "Beispielen aus der Medizin“.")
            if draft.extra:
                text += f"\n\nBisher: {esc(draft.extra)}{CLEAR_HINT}"
            back = "d:v:more"
        elif what == "topic":
            text, back = f"✏️ <b>Thema ändern</b>\nBisher: {esc(draft.topic)}", "d:v:more"
        elif what == "series":
            text = "➕ <b>Neue Reihe</b>\nWie soll die Reihe heißen? Die Episode wird ihr erster Teil."
            back = "d:v:series"
        elif what.startswith("block:") and what.removeprefix("block:") in BLOCK_TITLES:
            name = what.removeprefix("block:")
            text = (f"📝 <b>Zusatz für „{BLOCK_TITLES[name]}“</b>\n{esc(BLOCK_DESCRIPTIONS.get(name, ''))}\n"
                    "Der Text wird nur für diese Episode an den Block angehängt.")
            if name in draft.blocks:
                text += f"\n\nBisher: {esc(draft.blocks[name])}{CLEAR_HINT}"
            back = "d:v:blocks"
        else:
            return
        await self._ask(chat_id, message_id, f"draft:{what}", str(message_id), text, back)

    async def _start_draft(self, chat_id: int, message_id: int, callback_id: str, draft: Draft) -> None:
        if draft.series and not self.series_store.get(draft.series):
            await self.messenger.answer_callback(callback_id, "Die gewählte Reihe gibt es nicht mehr.")
            return
        try:
            request = EpisodeRequest(
                topic=draft.topic,
                options=EpisodeOptions(
                    length=Length(draft.length), research_depth=ResearchDepth(draft.depth), handout=draft.handout,
                    language=Language(draft.language), clarify=draft.clarify, tts=draft.tts,
                    source_filter=SourceFilter(draft.source_filter), audience=Audience(draft.audience),
                    extra_instructions=draft.extra, block_overrides=dict(draft.blocks),
                    extra_skills=[s for s in draft.skills if s in self.skill_store.all()],
                    follows=draft.follows if library.episode(self.settings.episodes_dir, draft.follows) else "",
                ),
            )
            job = self.service.submit(request, origin="telegram")
        except (TemplateSyntaxError, UndefinedError) as exc:
            await self.messenger.answer_callback(callback_id, "Ungültiger Prompt-Zusatz")
            await self.messenger.send_text(
                chat_id, "Konnte die Episode nicht anlegen: Ein Prompt-Zusatz oder ein gespeicherter Prompt-Block "
                         f"enthält ungültige Vorlagen-Syntax mit {{{{ … }}}} oder {{% … %}}: {esc(str(exc))}. "
                         "Geschweifte Klammern als Text bitte vermeiden.")
            return
        except (ValueError, KeyError, ValidationError) as exc:
            await self.messenger.answer_callback(callback_id, "Konnte nicht starten")
            await self.messenger.send_text(chat_id, f"Konnte die Episode nicht anlegen: {esc(str(exc).strip(chr(39)))}")
            return
        del self.drafts[(chat_id, message_id)]
        # Series and status message before the first await, so the worker already knows them when it starts.
        if draft.series:
            self.series_store.add_episode(draft.series, job.id)
        elif draft.new_series:
            self.series_store.create(draft.new_series, "", [job.id])
        self._save_meta(job.id, {"messages": [{"chat_id": chat_id, "message_id": message_id}]})
        await self.messenger.answer_callback(callback_id, "Gestartet")
        await self._set_status_message(job, chat_id, message_id)

    # --- finished episodes: follow-ups, series, re-generate, delete -------------------------

    @staticmethod
    def _episode_actions(job_id: str) -> Keyboard:
        return [[("💡 Folgeideen", f"f:{job_id}"), ("📚 Reihe", f"e:{job_id}")],
                [("🔄 Neu erzeugen", f"n:{job_id}"), ("🗑 Löschen", f"x:{job_id}")]]

    async def send_follow_ups(self, chat_id: int, job: Job) -> None:
        memory = library.load_memory(self.service.job_dir(job.id)) or {}
        suggestions = memory.get("follow_ups", [])
        lines = [f"💡 <b>Folgeideen</b> zu <b>{esc(job.display_title)}</b>"]
        if suggestions:
            lines += [f"\n{i}. <b>{esc(s['title'])}</b>\n{esc(s.get('why', ''))}" for i, s in enumerate(suggestions, 1)]
            lines.append("\nTippe auf eine Nummer: Die Folgeepisode bekommt dieselben Einstellungen, knüpft an diese "
                         "Folge an und setzt ihre Reihe fort. Vor dem Start kannst du alles ändern.")
        else:
            lines.append("Für diese Folge gibt es keine Vorschläge (sie ist noch nicht fertig oder älter als die "
                         "Verknüpfung). Du kannst trotzdem ein eigenes Thema angeben.")
        buttons = [(f"▶ {i}", f"F:{job.id}:{i - 1}") for i in range(1, len(suggestions) + 1)]
        keyboard = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
        keyboard.append([("✍️ Eigenes Thema", f"o:{job.id}")])
        await self.messenger.send_text(chat_id, "\n".join(lines), keyboard)

    async def _start_follow_up(self, chat_id: int, callback_id: str, job: Job, index: str) -> None:
        suggestions = (library.load_memory(self.service.job_dir(job.id)) or {}).get("follow_ups", [])
        if not index.isdigit() or int(index) >= len(suggestions):
            await self.messenger.answer_callback(callback_id, "Diesen Vorschlag gibt es nicht (mehr).")
            return
        await self.messenger.answer_callback(callback_id)
        await self.new_draft(chat_id, suggestions[int(index)]["topic"], parent=job)

    def _episode_series_view(self, job: Job) -> tuple[str, Keyboard]:
        found = self.series_store.of_episode(job.id)
        text = f"📚 <b>Reihe</b> · {esc(job.display_title)}\n"
        if found:
            series, part = found
            text += f"Teil {part} von „{esc(series['title'])}“ ({len(series['episodes'])} Teile)."
        else:
            text += "Gehört zu keiner Reihe."
        text += "\n\n<i>Folgeepisoden einer Folge setzen ihre Reihe fort.</i>"
        keyboard = [[(f"➕ Zu „{short(s['title'], 40)}“", f"E:add:{s['id']}")]
                    for s in self.series_store.all()[-15:] if not found or s["id"] != found[0]["id"]]
        keyboard.append([("🆕 Neue Reihe mit dieser Folge", "E:new")])
        if found:
            keyboard.append([("⬆ Früher", "E:up"), ("⬇ Später", "E:dn"), ("✖ Aus Reihe nehmen", "E:rm")])
        return text, keyboard

    async def _episode_series_callback(self, chat_id: int, message_id: int, callback_id: str, action: str) -> None:
        job = self.store.get(self.menus.get((chat_id, message_id), ""))
        if job is None:
            await self.messenger.answer_callback(callback_id, "Abgelaufen – tippe bei der Folge erneut auf „Reihe“")
            return
        action, _, value = action.partition(":")
        note = ""
        if action == "add":
            self.series_store.add_episode(value, job.id)
            note = "Zur Reihe hinzugefügt"
        elif action == "rm":
            self.series_store.remove_episode(job.id)
            note = "Aus der Reihe genommen"
        elif action in ("up", "dn") and (found := self.series_store.of_episode(job.id)):
            self.series_store.move(found[0]["id"], job.id, -1 if action == "up" else 1)
        elif action == "new":
            await self.messenger.answer_callback(callback_id)
            await self._ask(chat_id, message_id, "episode_series_new", job.id,
                            f"🆕 <b>Neue Reihe</b> mit <b>{esc(job.display_title)}</b> als Teil 1\n"
                            "Wie soll die Reihe heißen?", "E:v")
            return
        await self.messenger.edit_text(chat_id, message_id, *self._episode_series_view(job))
        await self.messenger.answer_callback(callback_id, note)

    async def send_stage_picker(self, chat_id: int, job: Job) -> None:
        if job.kind == "series_plan":
            stages = PLAN_STAGE_NAMES
        else:
            stages = stages_for(self.service.request(job.id).options.handout)
        buttons = [(f"ab {STAGE_LABELS[s]}", f"R:{job.id}:{STAGE_CODES[s]}") for s in stages]
        keyboard = [buttons[i:i + 3] for i in range(0, len(buttons), 3)] + [[("✖ Abbrechen", "_:")]]
        await self.messenger.send_text(
            chat_id, f"🔄 <b>Neu erzeugen</b> · {esc(job.display_title)}\n\nAb welchem Schritt? Dieser Schritt und alle "
                     "danach werden neu erzeugt, die Schritte davor bleiben. „ab Skript“ schreibt z.B. das Gespräch "
                     "neu, ohne neu zu recherchieren.", keyboard)

    async def _regenerate(self, chat_id: int, message_id: int, callback_id: str, job: Job, code: str) -> None:
        stage = CODE_STAGES.get(code)
        if stage is None:
            await self.messenger.answer_callback(callback_id, "Unbekannter Schritt")
            return
        self.service.retry(job.id, stage)
        await self.messenger.answer_callback(callback_id, f"Wird ab {STAGE_LABELS[stage]} neu erzeugt")
        await self._set_status_message(self.store.get(job.id), chat_id, message_id)

    # --- series -------------------------------------------------------------------------

    def _series(self, series_id: str) -> dict:
        series = self.series_store.get(series_id)
        if series is None:
            raise SeriesError("Reihe nicht gefunden.")
        return series

    def _plan_job(self, series: dict) -> Job | None:
        job_id = (series.get("plan") or {}).get("job")
        return self.store.get(job_id) if job_id else None

    def _series_list_view(self) -> tuple[str, Keyboard]:
        all_series = self.series_store.all()
        if not all_series:
            text = ("<b>Reihen</b>\nNoch keine Reihen. Eine Reihe bündelt Folgen in fester Reihenfolge; jeder Teil kennt "
                    "den roten Faden und die bisherigen Teile. Claude kann eine Reihe nach einer gründlichen Recherche "
                    "auch für dich planen.")
        else:
            lines = []
            for s in all_series:
                planned = len((s.get("plan") or {}).get("items") or [])
                plan_job = self._plan_job(s)
                state = " · Planung läuft" if plan_job and plan_job.active else ""
                lines.append(f"• <b>{esc(s['title'])}</b> – {len(s['episodes'])} Folge(n)"
                             + (f", {planned} geplant" if planned else "") + state)
            text = "<b>Reihen</b>\n" + "\n".join(lines)
        keyboard = [[(short(s["title"], 50), f"z:v:{s['id']}")] for s in all_series[-20:]]
        keyboard.append([("🧠 Reihe planen lassen", "z:plan"), ("➕ Leere Reihe", "z:new")])
        return text[:4000], keyboard

    def _series_view(self, series: dict, note: str = "") -> tuple[str, Keyboard]:
        plan = series.get("plan") or {}
        items = plan.get("items") or []
        plan_job = self._plan_job(series)
        lines = [f"📚 <b>{esc(series['title'])}</b>"]
        if series.get("arc"):
            lines.append(f"<i>{esc(short(series['arc'], 600))}</i>")
        if series["episodes"]:
            lines.append("\n<b>Folgen</b>")
            for i, job_id in enumerate(series["episodes"], 1):
                job = self.store.get(job_id)
                icon = STATUS_ICONS[job.status] if job else "•"
                lines.append(f"{i}. {icon} {esc(job.display_title if job else job_id)}")
        if items:
            lines.append("\n<b>Geplant</b>")
            for i, item in enumerate(items, len(series["episodes"]) + 1):
                lines.append(f"{i}. <b>{esc(item['title'])}</b> – {esc(short(item.get('goal', ''), 180))}")
        if not series["episodes"] and not items:
            lines.append("\nNoch keine Folgen.")
        if plan_job and plan_job.status != "done":
            if plan_job.active:
                lines.append(f"\n🧠 Planung: {esc(plan_job.message or 'wartet auf den Start')}")
            elif plan_job.status == "failed":
                lines.append(f"\n🧠 Die Planung ist fehlgeschlagen: {esc(split_error(plan_job.error)[0][:300])}")
            elif plan_job.status == "cancelled":
                lines.append("\n🧠 Die Planung wurde abgebrochen.")
        if plan.get("changes"):
            lines.append(f"\n<b>Zuletzt geändert:</b> {esc(short(plan['changes'], 400))}")
        if note:
            lines.append(f"\n{note}")
        text = "\n".join(lines)
        if len(text) > 4000:
            text = text[:3990] + "…"
        sid = series["id"]
        first = len(series["episodes"]) + 1
        buttons = [(f"▶ Teil {i}", f"z:p:{sid}:{k}") for k, i in enumerate(range(first, first + len(items)))]
        keyboard = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
        if items:
            keyboard.append([("▶▶ Alle anlegen", f"z:pa:{sid}"), ("🗑 Aus Planung …", f"z:rm:{sid}")])
        keyboard.append([(f"➕ Eigene Folge als Teil {first}", f"z:add:{sid}")])
        if plan_job and plan_job.status in ("failed", "cancelled"):
            keyboard.append([("🔁 Planung fortsetzen", f"r:{plan_job.id}")])
        if plan_job and not plan_job.active:
            keyboard.append([("🧭 Planung anpassen", f"z:rv:{sid}")])
        elif not plan_job:
            keyboard.append([("🧠 Fortsetzung planen lassen", f"z:cp:{sid}")])
        keyboard.append([("✏️ Titel", f"z:t:{sid}"), ("🧵 Roter Faden", f"z:arc:{sid}"), ("🗑 Auflösen", f"z:del:{sid}")])
        keyboard.append([("↩ Alle Reihen", "z:l")])
        return text, keyboard

    async def cmd_series(self, chat_id: int) -> None:
        await self.messenger.send_text(chat_id, *self._series_list_view())

    async def _series_callback(self, chat_id: int, message_id: int, callback_id: str, action: str) -> None:
        action, _, rest = action.partition(":")
        sid, _, arg = rest.partition(":")
        if action == "l":
            await self.messenger.edit_text(chat_id, message_id, *self._series_list_view())
        elif action == "new":
            await self._ask(chat_id, message_id, "series_new", "", "➕ <b>Neue Reihe</b>\nWie soll sie heißen?", "z:l")
        elif action == "plan":
            await self._ask(chat_id, message_id, "plan_new", "",
                            "🧠 <b>Reihe planen lassen</b>\nWorum soll es gehen? z.B. „Continual Reinforcement "
                            "Learning: von den Grundlagen über Plasticity Loss bis zum aktuellen Stand“", "z:l")
        else:
            series = self._series(sid)
            if action == "v":
                await self.messenger.edit_text(chat_id, message_id, *self._series_view(series))
            elif action == "p":
                job = self.service.create_planned(sid, int(arg) if arg.isdigit() else -1, origin="telegram")
                self._save_meta(job.id, {"messages": [], "announce": [chat_id]})
                await self.messenger.edit_text(chat_id, message_id, *self._series_view(
                    self._series(sid), f"✓ „{esc(job.display_title)}“ angelegt."))
                await self.messenger.answer_callback(callback_id, "Folge angelegt")
                await self._new_status_message(chat_id, job)
                return
            elif action == "pa":
                count = len((series.get("plan") or {}).get("items") or [])
                text, _ = self._series_view(series)
                await self.messenger.edit_text(
                    chat_id, message_id, text + f"\n\n<b>Alle {count} geplanten Folgen anlegen?</b> Sie entstehen "
                                                "nacheinander in dieser Reihenfolge, jede kennt die vorigen.",
                    [[("Ja, alle anlegen", f"z:PA:{sid}"), ("Nein", f"z:v:{sid}")]])
            elif action == "PA":
                created = []
                for _ in (series.get("plan") or {}).get("items") or []:
                    job = self.service.create_planned(sid, 0, origin="telegram")
                    self._save_meta(job.id, {"messages": [], "announce": [chat_id]})
                    created.append(job)
                await self.messenger.edit_text(chat_id, message_id, *self._series_view(
                    self._series(sid), f"✓ {len(created)} Folgen angelegt. Ich melde mich, sobald jede startet."))
                await self.messenger.answer_callback(callback_id, f"{len(created)} Folgen angelegt")
                return
            elif action == "rm":
                items = (series.get("plan") or {}).get("items") or []
                first = len(series["episodes"]) + 1
                buttons = [(f"🗑 Teil {first + k}", f"z:ri:{sid}:{k}") for k in range(len(items))]
                text, _ = self._series_view(series)
                await self.messenger.edit_text(chat_id, message_id, text + "\n\n<b>Welchen geplanten Teil entfernen?</b>",
                                               [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                                               + [[("↩ Zurück", f"z:v:{sid}")]])
            elif action == "ri":
                items = (series.get("plan") or {}).get("items") or []
                index = int(arg) if arg.isdigit() else -1
                self.series_store.remove_item(sid, index)
                await self.messenger.edit_text(chat_id, message_id, *self._series_view(
                    self._series(sid), f"✓ „{esc(items[index]['title'])}“ aus der Planung entfernt."))
            elif action == "add":
                await self._ask(chat_id, message_id, "series_add", sid,
                                f"➕ <b>Eigene Folge</b> als Teil {len(series['episodes']) + 1} von "
                                f"„{esc(series['title'])}“\nWorum soll sie gehen?", f"z:v:{sid}")
            elif action == "rv":
                await self._ask(chat_id, message_id, "series_revise", sid,
                                f"🧭 <b>Planung anpassen</b> · {esc(series['title'])}\nWas soll sich ändern? Bestehende "
                                "Folgen bleiben, die offenen werden neu geplant. z.B. „Mehr zu Benchmarks, dafür weniger "
                                "Grundlagen“, „Teil 3 aufteilen“ oder „Eine Folge zu Robotik-Anwendungen ergänzen“.",
                                f"z:v:{sid}")
            elif action == "cp":
                plan = self._plan_draft(goal="", series_id=sid)
                self.plan_drafts[(chat_id, message_id)] = plan
                await self.messenger.edit_text(chat_id, message_id, *self._plan_view(plan))
            elif action == "t":
                await self._ask(chat_id, message_id, "series_title", sid,
                                f"✏️ <b>Titel der Reihe</b>\nBisher: {esc(series['title'])}", f"z:v:{sid}")
            elif action == "arc":
                text = "🧵 <b>Roter Faden</b>\nWo beginnt die Reihe, wohin führt sie und warum in dieser Reihenfolge?"
                if series.get("arc"):
                    text += f"\n\nBisher: {esc(series['arc'])}{CLEAR_HINT}"
                await self._ask(chat_id, message_id, "series_arc", sid, text, f"z:v:{sid}")
            elif action == "del":
                text, _ = self._series_view(series)
                await self.messenger.edit_text(
                    chat_id, message_id, text + "\n\n<b>Reihe auflösen?</b> Die Folgen bleiben erhalten, die Planung "
                                                "geht verloren.", [[("Ja, auflösen", f"z:DEL:{sid}"), ("Nein", f"z:v:{sid}")]])
            elif action == "DEL":
                self.series_store.delete(sid)
                text, keyboard = self._series_list_view()
                await self.messenger.edit_text(chat_id, message_id, "✓ Reihe aufgelöst – die Folgen bleiben erhalten.\n\n"
                                               + text, keyboard)
        await self.messenger.answer_callback(callback_id)

    # --- series planning ------------------------------------------------------------------

    def _plan_draft(self, goal: str, series_id: str = "") -> PlanDraft:
        language = self.settings.default_language if self.settings.default_language in LANGUAGE_LABELS else "de"
        return PlanDraft(goal=goal, series_id=series_id, language=language, tts=resolve_tts(self.settings))

    def _plan_view(self, plan: PlanDraft) -> tuple[str, Keyboard]:
        series = self.series_store.get(plan.series_id) if plan.series_id else None
        if series:
            head = f"🧠 <b>Fortsetzung planen</b> · {esc(series['title'])}\n"
            head += (f"Ziel: {esc(short(plan.goal, 1500))}" if plan.goal
                     else "Ziel: aus Titel und rotem Faden (mit „🎯 Ziel“ kannst du es genauer sagen)")
        else:
            head = f"🧠 <b>Reihe planen</b>\n{esc(short(plan.goal, 1500))}\n\nTitel: {esc(plan.title) if plan.title else 'wählt Claude'}"
        text = "\n".join([
            head,
            f"Neue Folgen: {plan.count if plan.count else 'Claude entscheidet'}",
            f"Länge je Folge: {LENGTH_LABELS[plan.length]}",
            f"Recherche je Folge: {DEPTH_LABELS[plan.depth]} ({DEPTH_HINTS[plan.depth]})",
            f"Sprache: {LANGUAGE_LABELS[plan.language]}",
            f"Vorwissen: {AUDIENCE_LABELS[plan.audience]}",
            f"Handout zu jeder Folge: {'ja (PDF)' if plan.handout else 'nein'}",
            f"Quellen (Planung und Folgen): {SOURCE_LABELS[plan.source_filter]}",
            f"Stimme: {TTS_LABELS[plan.tts]}",
            "",
            "<i>Claude recherchiert das Gebiet gründlich, zuerst aktuelle Reviews und Surveys, dann die grundlegenden "
            "Paper jeder Forschungslinie, und plant daraus einen Lernpfad. Das dauert meist 15–30 Minuten. Danach "
            "kannst du den Plan anpassen und die Folgen einzeln oder alle anlegen.</i>",
        ])
        keyboard = [
            [("➖", "p:cnt:-"), (f"Folgen: {plan.count or 'auto'}", "p:cnt:0"), ("➕", "p:cnt:+")],
            [(mark(LENGTH_BUTTONS[v], plan.length == v), f"p:len:{v}") for v in LENGTH_LABELS],
            [(mark("🔎 " + DEPTH_LABELS[v], plan.depth == v), f"p:dep:{v}") for v in DEPTH_LABELS],
            [(mark(LANGUAGE_LABELS[v], plan.language == v), f"p:lang:{v}") for v in LANGUAGE_LABELS],
            [(mark(AUDIENCE_BUTTONS[v], plan.audience == v), f"p:aud:{v}") for v in AUDIENCE_BUTTONS],
            [(mark("📚 " + label, plan.source_filter == v), f"p:src:{v}") for v, label in SOURCE_BUTTONS.items()],
            [(mark("📄 Handout", plan.handout), "p:ho"),
             ("🎯 Ziel", "p:in:goal") if series else ("✏️ Titel", "p:in:title")],
        ]
        if self.settings.gemini_api_key:
            keyboard.append([(mark("🔊 " + label, plan.tts == v), f"p:tts:{v}") for v, label in TTS_LABELS.items()])
        keyboard.append([("▶ Planung starten", "p:go"), ("✖ Verwerfen", "p:x")])
        return text, keyboard

    async def cmd_plan(self, chat_id: int, goal: str) -> None:
        goal = goal.strip()
        if goal:
            await self.new_plan_draft(chat_id, goal)
        else:
            await self._ask_new(chat_id, "plan_new", "",
                                "🧠 <b>Reihe planen lassen</b>\nWorum soll es gehen? z.B. „Continual Reinforcement "
                                "Learning: von den Grundlagen über Plasticity Loss bis zum aktuellen Stand“")

    async def new_plan_draft(self, chat_id: int, goal: str) -> None:
        if len(goal) > MAX_TEXT:
            await self.messenger.send_text(chat_id, f"Das Ziel ist zu lang (max. {MAX_TEXT} Zeichen).")
            return
        plan = self._plan_draft(goal)
        message_id = await self.messenger.send_text(chat_id, *self._plan_view(plan))
        self.plan_drafts[(chat_id, message_id)] = plan

    async def _plan_input(self, chat_id: int, pending: PendingInput, what: str, text: str, clear: bool) -> None:
        old_id = int(pending.ref)
        plan = self.plan_drafts.pop((chat_id, old_id), None)
        if plan is None:
            await self.messenger.send_text(chat_id, "Diese Planung ist abgelaufen – bitte neu beginnen.")
            return
        if what == "goal":
            if clear and not plan.series_id:
                self.plan_drafts[(chat_id, old_id)] = plan
                raise ValueError("Das Ziel kann nicht leer sein.")
            plan.goal = "" if clear else text
        elif what == "title":
            plan.title = "" if clear else " ".join(text.split())[:120]
        await self.messenger.edit_text(chat_id, old_id, "✓ Übernommen. Die Einstellungen stehen jetzt unten.")
        message_id = await self.messenger.send_text(chat_id, *self._plan_view(plan))
        self.plan_drafts[(chat_id, message_id)] = plan

    async def _plan_callback(self, chat_id: int, message_id: int, callback_id: str, action: str) -> None:
        plan = self.plan_drafts.get((chat_id, message_id))
        if plan is None:
            await self.messenger.answer_callback(callback_id, "Abgelaufen – bitte neu beginnen")
            return
        name, _, value = action.partition(":")
        if name == "cnt":
            if value == "+":
                plan.count = MIN_PLANNED if plan.count < MIN_PLANNED else min(MAX_PLANNED, plan.count + 1)
            elif value == "-":
                plan.count = 0 if plan.count <= MIN_PLANNED else plan.count - 1
            else:
                plan.count = 0
        elif name == "len" and value in LENGTH_LABELS:
            plan.length = value
        elif name == "dep" and value in DEPTH_LABELS:
            plan.depth = value
        elif name == "lang" and value in LANGUAGE_LABELS:
            plan.language = value
        elif name == "aud" and value in AUDIENCE_LABELS:
            plan.audience = value
        elif name == "src" and value in SOURCE_LABELS:
            plan.source_filter = value
        elif name == "tts" and value in TTS_LABELS and self.settings.gemini_api_key:
            plan.tts = value
        elif name == "ho":
            plan.handout = not plan.handout
        elif name == "in" and value in ("goal", "title"):
            await self.messenger.answer_callback(callback_id)
            text = ("🎯 <b>Wohin soll die Reihe führen?</b>" if value == "goal"
                    else "✏️ <b>Titel der Reihe</b>\nOhne Titel wählt Claude einen.")
            current = plan.goal if value == "goal" else plan.title
            if current:
                text += f"\n\nBisher: {esc(current)}{CLEAR_HINT}"
            await self._ask(chat_id, message_id, f"plan:{value}", str(message_id), text, "p:back")
            return
        elif name == "x":
            del self.plan_drafts[(chat_id, message_id)]
            series = self.series_store.get(plan.series_id) if plan.series_id else None
            if series:
                await self.messenger.edit_text(chat_id, message_id, *self._series_view(series))
            else:
                await self.messenger.edit_text(chat_id, message_id, f"Verworfen: {esc(plan.goal)}")
            await self.messenger.answer_callback(callback_id)
            return
        elif name == "go":
            await self._start_plan(chat_id, message_id, callback_id, plan)
            return
        await self.messenger.edit_text(chat_id, message_id, *self._plan_view(plan))
        await self.messenger.answer_callback(callback_id)

    async def _start_plan(self, chat_id: int, message_id: int, callback_id: str, plan: PlanDraft) -> None:
        options = {"length": plan.length, "language": plan.language, "audience": plan.audience,
                   "handout": plan.handout, "tts": plan.tts, "research_depth": plan.depth,
                   "source_filter": plan.source_filter}
        try:
            if plan.series_id:
                series = self._series(plan.series_id)
                if self._plan_job(series):
                    raise SeriesError("Diese Reihe hat schon eine Planung – passe sie mit „Planung anpassen“ an.")
                goal = plan.goal or f"{series['title']}. {series.get('arc', '')}".strip()
            else:
                goal = plan.goal
                if not goal.strip():
                    raise JobError("Bitte beschreiben, worum es in der Reihe gehen soll.")
                series = self.series_store.create(plan.title or goal[:60])
            job = self.service.plan_series(series["id"], goal, plan.count, options, origin="telegram")
        except (JobError, SeriesError, ValueError) as exc:
            await self.messenger.answer_callback(callback_id, "Konnte nicht starten")
            await self.messenger.send_text(chat_id, f"Konnte die Planung nicht starten: {esc(str(exc))}")
            return
        del self.plan_drafts[(chat_id, message_id)]
        self._save_meta(job.id, {"messages": [{"chat_id": chat_id, "message_id": message_id}]})
        await self.messenger.answer_callback(callback_id, "Planung gestartet")
        await self._set_status_message(job, chat_id, message_id)

    # --- job status -------------------------------------------------------------------

    def _meta_path(self, job_id: str) -> Path:
        return self.service.job_dir(job_id) / "telegram.json"

    def _meta(self, job_id: str) -> dict:
        path = self._meta_path(job_id)
        meta = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        meta.setdefault("messages", [])
        return meta

    def _save_meta(self, job_id: str, meta: dict) -> None:
        self._meta_path(job_id).write_text(json.dumps(meta), encoding="utf-8")

    def _web_link(self, job_id: str) -> str:
        base = self.settings.public_base_url.rstrip("/")
        return f'\n<a href="{esc(base)}/episodes/{esc(job_id)}">Im Browser öffnen</a>' if base else ""

    def _plan_series_id(self, job: Job) -> str:
        try:
            return series_plan.load_request(self.service.job_dir(job.id)).get("series_id", "")
        except (OSError, ValueError):
            return ""

    def status_text(self, job: Job) -> tuple[str, Keyboard | None]:
        planning = job.kind == "series_plan"
        lines = [f"{STATUS_ICONS[job.status]} <b>{'Reihenplanung: ' if planning else ''}{esc(job.display_title)}</b>"]
        if job.title:
            lines.append(f"<i>{esc(job.topic[:200])}</i>")
        if not planning and (found := self.series_store.of_episode(job.id)):
            lines.append(f"📚 Teil {found[1]} von „{esc(found[0]['title'])}“")
        if job.status in ("queued", "running"):
            if job.status == "queued":
                ahead = sum(1 for j in self.store.list(200, kind=None)
                            if j.status == "queued" and j.created_at < job.created_at)
                running = self.worker.current_job_id()
                position = f" (Position {ahead + 1})" if ahead or running else ""
                lines.append(f"In der Warteschlange{position}")
            else:
                job_dir = self.service.job_dir(job.id)
                stages = PLAN_STAGE_NAMES if planning else stages_for(self.service.request(job.id).options.handout)
                steps = []
                for stage in stages:
                    if (job_dir / STAGE_ARTIFACTS[stage]).exists() and stage != job.stage:
                        steps.append(f"✓ {STAGE_LABELS[stage]}")
                    elif stage == job.stage:
                        steps.append(f"▶ <b>{STAGE_LABELS[stage]}</b>")
                    else:
                        steps.append(STAGE_LABELS[stage])
                lines.append(" · ".join(steps))
                if job.message:
                    lines.append(f"<i>{esc(job.message)}</i>")
            keyboard = [[("✖ Abbrechen", f"c:{job.id}")]]
        elif job.status == "waiting":
            count = len(clarify.pending_questions(self.service.job_dir(job.id)))
            lines.append(f"Claude hat vor der Recherche {count} Rückfrage(n), damit die Episode in die richtige "
                         "Richtung geht.")
            keyboard = [[("❓ Fragen beantworten", f"a:{job.id}"), ("✖ Abbrechen", f"C:{job.id}")]]
        elif job.status == "failed":
            lines.append(f"Fehler beim Schritt <b>{STAGE_LABELS.get(job.stage, 'Start')}</b>. "
                         "„Fortsetzen“ macht dort weiter, fertige Schritte bleiben erhalten.")
            lines.append(esc(split_error(job.error)[0][:600]))
            keyboard = [[("🔁 Fortsetzen", f"r:{job.id}"), ("🔄 Ab Schritt …", f"n:{job.id}")]]
        elif job.status == "cancelled":
            lines.append("Abgebrochen.")
            keyboard = [[("🔁 Fortsetzen", f"r:{job.id}")]]
        elif planning:
            series = self.series_store.get(self._plan_series_id(job))
            planned = len(((series or {}).get("plan") or {}).get("items") or [])
            lines.append(f"Reihe geplant: {planned} neue Folge(n). Sieh dir den Plan an, passe ihn an oder lege die "
                         "Folgen an.")
            keyboard = [[("📚 Planung ansehen", f"z:v:{series['id']}")]] if series else None
        else:
            lines.append(f"Fertig · {fmt_duration(job.duration_s)} min")
            keyboard = None
        return "\n".join(lines) + self._web_link(job.id), keyboard

    async def _set_status_message(self, job: Job, chat_id: int, message_id: int) -> None:
        """Turn an existing message into the live status message of ``job``."""
        meta = self._meta(job.id)
        if not any(m["chat_id"] == chat_id and m["message_id"] == message_id for m in meta["messages"]):
            meta["messages"].append({"chat_id": chat_id, "message_id": message_id})
            self._save_meta(job.id, meta)
        await self._edit_status(job, chat_id, message_id)

    async def _new_status_message(self, chat_id: int, job: Job) -> None:
        text, keyboard = self.status_text(job)
        message_id = await self.messenger.send_text(chat_id, text, keyboard)
        self._last_status_text[(chat_id, message_id)] = text
        await self._set_status_message(job, chat_id, message_id)

    async def _edit_status(self, job: Job, chat_id: int, message_id: int) -> None:
        text, keyboard = self.status_text(job)
        key = (chat_id, message_id)
        if self._last_status_text.get(key) == text:
            return  # Telegram rejects edits that change nothing
        self._last_status_text[key] = text
        await self.messenger.edit_text(chat_id, message_id, text, keyboard)

    # --- worker events (JobListener) ----------------------------------------------------

    async def job_event(self, job: Job, event: str) -> None:
        if job is None:
            return
        meta = self._meta(job.id)
        if event == "started" and not meta["messages"]:
            # Started elsewhere (web UI, CLI), or created here without a status message (several planned parts
            # at once): announce it. Series plans started elsewhere are followed on the web page.
            chats = meta.get("announce") or (
                sorted(self.allowed) if job.kind == "episode" and job.origin != "telegram"
                and self.settings.telegram_notify_all else [])
            for chat_id in chats:
                text, keyboard = self.status_text(job)
                message_id = await self.messenger.send_text(chat_id, text, keyboard)
                self._last_status_text[(chat_id, message_id)] = text
                meta["messages"].append({"chat_id": chat_id, "message_id": message_id})
            if chats:
                self._save_meta(job.id, meta)
            return
        for m in meta["messages"]:
            try:
                await self._edit_status(job, m["chat_id"], m["message_id"])
            except Exception:
                log.exception("Could not update Telegram status for %s", job.id)
        chats = sorted({m["chat_id"] for m in meta["messages"]})
        if event == "done" and job.kind == "series_plan":
            series = self.series_store.get(self._plan_series_id(job))
            for chat_id in chats if series else []:
                await self.messenger.send_text(chat_id, *self._series_view(series))
        elif event == "done":
            for chat_id in chats:
                await self.send_episode(chat_id, job)
        elif event == "waiting":
            for chat_id in chats:
                await self.start_questions(chat_id, job)

    # --- clarifying questions ---------------------------------------------------------------

    def _question_view(self, job: Job, session: AnswerSession) -> tuple[str, Keyboard]:
        i, total = session.index, len(session.questions)
        question = session.questions[i]
        text = f"❓ <b>Rückfrage {i + 1}/{total}</b> · {esc(job.display_title)}\n\n{esc(question['question'])}"
        if question.get("allow_free_text", True):
            text += ("\n\n<i>Oder schreib deine eigene Antwort einfach als Nachricht.</i>" if question["options"]
                     else "\n\n<i>Schreib deine Antwort als Nachricht.</i>")
        keyboard = [[(option[:60], f"q:{i}:{k}")] for k, option in enumerate(question["options"])]
        keyboard.append([("⏭ Überspringen", f"q:{i}:s"), ("⏩ Rest überspringen", f"q:{i}:x")])
        return text, keyboard

    async def start_questions(self, chat_id: int, job: Job) -> None:
        questions = clarify.pending_questions(self.service.job_dir(job.id))
        if job.status != "waiting" or not questions:
            await self.messenger.send_text(chat_id, "Für diese Episode sind keine Fragen mehr offen.")
            return
        session = AnswerSession(job_id=job.id, questions=questions)
        text, keyboard = self._question_view(job, session)
        session.message_id = await self.messenger.send_text(chat_id, text, keyboard)
        self.sessions[chat_id] = session

    async def _question_callback(self, chat_id: int, message_id: int, callback_id: str, action: str) -> None:
        session = self.sessions.get(chat_id)
        index, _, choice = action.partition(":")
        if session is None or session.message_id != message_id or index != str(session.index):
            await self.messenger.answer_callback(callback_id, "Abgelaufen – tippe auf „Fragen beantworten“")
            return
        await self.messenger.answer_callback(callback_id)
        question = session.questions[session.index]
        if choice == "x":
            session.answers += [""] * (len(session.questions) - len(session.answers))
            session.index = len(session.questions)
            await self._finish_questions(chat_id, session)
        elif choice == "s":
            await self._record_answer(chat_id, session, "")
        elif choice.isdigit() and int(choice) < len(question["options"]):
            await self._record_answer(chat_id, session, question["options"][int(choice)])

    async def _record_answer(self, chat_id: int, session: AnswerSession, answer: str) -> None:
        session.answers.append(answer)
        session.index += 1
        if session.index >= len(session.questions):
            await self._finish_questions(chat_id, session)
            return
        job = self.store.get(session.job_id)
        text, keyboard = self._question_view(job, session)
        await self.messenger.edit_text(chat_id, session.message_id, text, keyboard)

    def _still_waiting(self, session: AnswerSession) -> bool:
        job = self.store.get(session.job_id)
        return job is not None and job.status == "waiting"

    async def _finish_questions(self, chat_id: int, session: AnswerSession) -> None:
        for other in [c for c, s in self.sessions.items() if s.job_id == session.job_id]:
            self.sessions.pop(other, None)  # every chat asked about this job is done with it
        try:
            self.service.answer(session.job_id, session.answers)
        except (JobError, ValueError) as exc:
            await self.messenger.edit_text(chat_id, session.message_id, f"Antworten nicht gespeichert: {esc(str(exc))}")
            return
        lines = [f"• {esc(q['question'])}\n  → <b>{esc(a) if a else 'Claude entscheidet'}</b>"
                 for q, a in zip(session.questions, session.answers)]
        await self.messenger.edit_text(chat_id, session.message_id,
                                       "✅ <b>Danke!</b> Die Recherche geht weiter.\n\n" + "\n".join(lines))
        job = self.store.get(session.job_id)
        for m in self._meta(session.job_id)["messages"]:
            await self._edit_status(job, m["chat_id"], m["message_id"])

    # --- sending episodes -----------------------------------------------------------------

    async def send_episode(self, chat_id: int, job: Job) -> None:
        job_dir = self.service.job_dir(job.id)
        episode_file = job_dir / "episode.json"
        audio = job_dir / "episode.mp3"
        if not episode_file.exists() or not audio.exists():
            await self.messenger.send_text(chat_id, "Die Audiodatei dieser Episode fehlt.")
            return
        episode = json.loads(episode_file.read_text(encoding="utf-8"))
        labels = FEED_TEXT[episode_language(episode, job_dir)]  # the episode's language, as in the feed
        caption = f"<b>{esc(episode['title'])}</b>\n\n{esc(episode['summary'])}"
        if len(caption) > 1000:
            caption = caption[:997] + "…"
        if audio.stat().st_size > self.max_audio_bytes:
            await self.messenger.send_text(chat_id, caption + "\n\nDie Datei ist zu groß für Telegram." + self._web_link(job.id))
        else:
            meta = self._meta(job.id)
            file_id = await self.messenger.send_audio(
                chat_id, None if meta.get("audio_file_id") else audio,
                file_id=meta.get("audio_file_id"), title=episode["title"],
                performer=self.settings.podcast_name, duration=episode["duration_seconds"], caption=caption,
            )
            if file_id and file_id != meta.get("audio_file_id"):
                meta["audio_file_id"] = file_id  # re-sends reuse Telegram's copy
                self._save_meta(job.id, meta)
        handout = job_dir / "handout.pdf"
        if handout.exists():
            meta = self._meta(job.id)
            file_id = await self.messenger.send_document(
                chat_id, None if meta.get("handout_file_id") else handout, file_id=meta.get("handout_file_id"),
                filename=f"Handout - {episode['title'][:60]}.pdf", caption=f"📄 {labels['handout']}",
            )
            if file_id and file_id != meta.get("handout_file_id"):
                meta["handout_file_id"] = file_id
                self._save_meta(job.id, meta)
        chapters = "\n".join(f"{fmt_duration(c['start_ms'] // 1000)} {esc(c['title'])}" for c in episode["chapters"])
        sources = "\n".join(
            "• " + esc(s["title"]) + (f" ({esc(s['year'])})" if s.get("year") else "") for s in episode["sources"][:8]
        )
        text = f"<b>{labels['chapters']}</b>\n{chapters}"
        if sources:
            text += f"\n\n<b>{labels['sources']}</b>\n{sources}"
        await self.messenger.send_text(chat_id, text[:4000] + self._web_link(job.id), self._episode_actions(job.id))

    # --- commands -------------------------------------------------------------------------

    def _done_jobs(self, limit: int = 10) -> list[Job]:
        return [j for j in self.store.list(200) if j.status == "done"][:limit]

    def _active_jobs(self) -> list[Job]:
        return sorted((j for j in self.store.list(200, kind=None) if j.active or j.status == "waiting"),
                      key=lambda j: j.created_at)

    async def cmd_current(self, chat_id: int) -> None:
        active = self._active_jobs()
        done = self._done_jobs(1)
        for job in active:
            await self._new_status_message(chat_id, job)
        if active and done:  # checking progress should not re-send a whole episode
            await self.messenger.send_text(
                chat_id, f"Neueste fertige Episode: <b>{esc(done[0].display_title)}</b>",
                [[("▶ Senden", "l:")]],
            )
        elif done:
            await self.send_episode(chat_id, done[0])
        elif not active:
            await self.messenger.send_text(chat_id, "Noch keine fertige Episode. Schick mir ein Thema!")

    async def cmd_list(self, chat_id: int) -> None:
        jobs = self._done_jobs()
        failed = [j for j in self.store.list(50) if j.status in ("failed", "cancelled")][:5]
        if not jobs and not failed:
            await self.messenger.send_text(chat_id, "Noch keine fertigen Episoden. Schick mir ein Thema!")
            return
        lines = [
            f"{i}. {esc(j.display_title)} ({fmt_duration(j.duration_s)}, {j.created_at[8:10]}.{j.created_at[5:7]}.)"
            for i, j in enumerate(jobs, start=1)
        ]
        keyboard = [[(f"▶ {i}", f"g:{j.id}") for i, j in enumerate(jobs[k:k + 5], start=k + 1)]
                    for k in range(0, len(jobs), 5)]
        text = "<b>Letzte Episoden</b>\n" + "\n".join(lines) if jobs else ""
        if failed:
            text += "\n\n<b>Nicht fertig geworden</b>\n" + "\n".join(
                f"{STATUS_ICONS[j.status]} {esc(j.display_title)}" for j in failed)
            keyboard += [[(f"🔁 {j.display_title[:28]}", f"r:{j.id}"), ("🗑", f"x:{j.id}")] for j in failed]
        await self.messenger.send_text(
            chat_id, text.strip() + "\n\nTippe auf eine Nummer zum Senden. Unter der Folge findest du dann Folgeideen, "
                                    "Reihe, Neu erzeugen und Löschen.", keyboard)

    async def cmd_get(self, chat_id: int, args: list[str]) -> None:
        jobs = self._done_jobs()
        try:
            job = jobs[int(args[0]) - 1] if args and int(args[0]) >= 1 else None
        except (ValueError, IndexError):
            job = None
        if job is None:
            await self.messenger.send_text(chat_id, "Bitte eine Nummer aus /liste angeben, z.B. /folge 2")
            return
        await self.send_episode(chat_id, job)

    async def cmd_status(self, chat_id: int) -> None:
        active = self._active_jobs()
        if not active:
            await self.messenger.send_text(chat_id, "Nichts in Arbeit. Schick mir ein Thema!")
            return
        lines = [f"{STATUS_ICONS[j.status]} {'Reihenplanung: ' if j.kind == 'series_plan' else ''}"
                 f"{esc(j.display_title)} – {STATUS_LABELS[j.status]}"
                 + (f" ({STAGE_LABELS.get(j.stage, j.stage)})" if j.status == "running" and j.stage else "")
                 for j in active]
        await self.messenger.send_text(chat_id, "<b>Warteschlange</b>\n" + "\n".join(lines))

    async def cmd_cancel(self, chat_id: int) -> None:
        job_id = self.worker.current_job_id()
        if job_id is None:
            await self.messenger.send_text(chat_id, "Es läuft gerade kein Job.")
            return
        job = self.store.get(job_id)
        await self.messenger.send_text(
            chat_id, f"<b>{esc(job.display_title)}</b> wirklich abbrechen? Fertige Schritte bleiben erhalten.",
            [[("Ja, abbrechen", f"C:{job_id}"), ("Nein", f"k:{job_id}")]],
        )


# --- python-telegram-bot adapter ------------------------------------------------------------


class PTBMessenger:
    def __init__(self, bot):
        self.bot = bot

    @staticmethod
    def _markup(keyboard: Keyboard | None):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        if not keyboard:
            return None
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in keyboard]
        )

    async def send_text(self, chat_id: int, text: str, keyboard: Keyboard | None = None) -> int:
        message = await self.bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=self._markup(keyboard), disable_web_page_preview=True
        )
        return message.message_id

    async def edit_text(self, chat_id: int, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        from telegram.error import BadRequest

        try:
            await self.bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id, parse_mode="HTML",
                reply_markup=self._markup(keyboard), disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def send_audio(self, chat_id, path, *, file_id, title, performer, duration, caption) -> str:
        if file_id:
            message = await self.bot.send_audio(
                chat_id, file_id, caption=caption, parse_mode="HTML", title=title, performer=performer, duration=duration,
            )
        else:
            with open(path, "rb") as audio:
                message = await self.bot.send_audio(
                    chat_id, audio, caption=caption, parse_mode="HTML", title=title, performer=performer,
                    duration=duration, filename=path.name, read_timeout=120, write_timeout=300,
                )
        return message.audio.file_id if message.audio else ""

    async def send_document(self, chat_id, path, *, file_id, filename, caption) -> str:
        if file_id:
            message = await self.bot.send_document(chat_id, file_id, caption=caption)
        else:
            with open(path, "rb") as document:
                message = await self.bot.send_document(
                    chat_id, document, caption=caption, filename=filename, read_timeout=60, write_timeout=120,
                )
        return message.document.file_id if message.document else ""

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        await self.bot.answer_callback_query(callback_id, text=text or None)


class TelegramRunner:
    """Owns the python-telegram-bot Application inside the server's event loop."""

    def __init__(self, settings: Settings, service: JobService, worker: Worker):
        from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

        builder = Application.builder().token(settings.telegram_bot_token)
        if settings.telegram_api_base_url:
            base = settings.telegram_api_base_url.rstrip("/")
            builder = builder.base_url(f"{base}/bot").base_file_url(f"{base}/file/bot")
        self.application = builder.build()
        self.max_audio_bytes = MAX_AUDIO_BYTES if not settings.telegram_api_base_url else 1900 * 1024 * 1024
        self.core = TelegramBot(settings, service, worker, PTBMessenger(self.application.bot))
        self.core.max_audio_bytes = self.max_audio_bytes
        self.worker = worker
        worker.listeners.append(self.core)

        async def on_command(update, context):
            # A generic MessageHandler does not fill context.args, so parse the text here.
            # The rest of the line stays one argument, which keeps a topic's wording intact.
            parts = (update.effective_message.text or "").split(None, 1)
            if not parts:
                return
            command = parts[0].lstrip("/").split("@")[0]
            await self.core.handle_command(update.effective_chat.id, command, parts[1:])

        async def on_text(update, context):
            await self.core.handle_text(update.effective_chat.id, update.effective_message.text or "")

        async def on_callback(update, context):
            query = update.callback_query
            await self.core.handle_callback(
                query.message.chat.id, query.message.message_id, query.id, query.data or ""
            )

        self.application.add_handler(MessageHandler(filters.COMMAND, on_command))
        self.application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
        self.application.add_handler(CallbackQueryHandler(on_callback))

    async def start(self) -> None:
        from telegram import BotCommand

        await self.application.initialize()
        await self.application.start()
        await self.application.updater.start_polling()
        await self.application.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        log.info("Telegram bot @%s started", self.application.bot.username)

    async def stop(self) -> None:
        if self.core in self.worker.listeners:
            self.worker.listeners.remove(self.core)
        if self.application.updater and self.application.updater.running:
            await self.application.updater.stop()
        if self.application.running:
            await self.application.stop()
        if self.application._initialized:
            await self.application.shutdown()
