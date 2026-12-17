import json
from types import SimpleNamespace

import pytest

from app.db import JobStore
from app.jobs import JobService, Worker
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth
from app.pipeline import load_context
from app.prompts import PromptStore
from app.telegram_bot import TelegramBot
from tests.conftest import FakeClaude, FakeTTS, default_responses, mock_downloads

CHAT = 4242


class FakeMessenger:
    def __init__(self):
        self.sent, self.edits, self.audio, self.answers, self.documents = [], [], [], [], []
        self._next_id = 100

    async def send_text(self, chat_id, text, keyboard=None):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "id": self._next_id, "text": text, "keyboard": keyboard})
        return self._next_id

    async def edit_text(self, chat_id, message_id, text, keyboard=None):
        self.edits.append({"chat_id": chat_id, "id": message_id, "text": text, "keyboard": keyboard})

    async def send_audio(self, chat_id, path, *, file_id, title, performer, duration, caption):
        self.audio.append({"chat_id": chat_id, "path": path, "file_id": file_id, "title": title, "caption": caption})
        return file_id or "FILE123"

    async def send_document(self, chat_id, path, *, file_id, filename, caption):
        self.documents.append({"chat_id": chat_id, "path": path, "file_id": file_id, "filename": filename})
        return file_id or "DOC1"

    async def answer_callback(self, callback_id, text=""):
        self.answers.append(text)


@pytest.fixture
def env(settings):
    settings = settings.model_copy(update={"telegram_allowed_chat_ids": str(CHAT), "public_base_url": "https://pod.example"})
    store = JobStore(settings.db_path)
    service = JobService(settings, store, PromptStore(settings.prompts_dir))

    def factory(job_dir, responses=None):
        ctx = load_context(job_dir, settings, claude=FakeClaude(responses or default_responses()), tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    worker = Worker(service, factory)
    messenger = FakeMessenger()
    bot = TelegramBot(settings, service, worker, messenger)
    worker.listeners.append(bot)
    return SimpleNamespace(settings=settings, store=store, service=service, worker=worker, bot=bot, m=messenger)


async def run_next(env):
    job = env.store.claim_next()
    await env.worker.run_job(job)
    return env.store.get(job.id)


def buttons(message):
    return [data for row in message["keyboard"] or [] for _, data in row]


async def test_setup_mode_and_access_control(env):
    await env.bot.handle_text(999, "Hallo")
    assert env.m.sent == []  # unknown chat is ignored when an allow-list exists

    env.bot.settings = env.settings.model_copy(update={"telegram_allowed_chat_ids": ""})
    await env.bot.handle_command(999, "start", [])
    assert "Deine Chat-ID: <code>999</code>" in env.m.sent[-1]["text"]


async def test_new_episode_flow_until_audio(env):
    await env.bot.handle_text(CHAT, "Das <Mamba> Paper")
    draft = env.m.sent[-1]
    assert "Das &lt;Mamba&gt; Paper" in draft["text"]
    assert {"d:len:kurz", "d:dep:quick", "d:go", "d:x"} <= set(buttons(draft))

    await env.bot.handle_callback(CHAT, draft["id"], "cb1", "d:len:kurz")
    await env.bot.handle_callback(CHAT, draft["id"], "cb2", "d:dep:quick")
    assert "✓ Kurz · 5 min" in str(env.m.edits[-1]["keyboard"]) and "✓ 🔎 Schnell" in str(env.m.edits[-1]["keyboard"])
    assert "Recherche: Schnell (1–2 Scouts, bis 3 Paper" in env.m.edits[-1]["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb3", "d:go")

    (job,) = env.store.list()
    assert job.origin == "telegram" and job.status == "queued"
    request = json.loads((env.service.job_dir(job.id) / "request.json").read_text())
    assert request["request"]["options"]["length"] == "kurz"
    assert request["request"]["options"]["research_depth"] == "quick"
    assert "In der Warteschlange" in env.m.edits[-1]["text"]
    assert f"c:{job.id}" in buttons(env.m.edits[-1])

    sent_before = len(env.m.sent)
    done = await run_next(env)
    assert done.status == "done"
    # progress edits went to the draft message, no duplicate announcement was sent
    progress = [e for e in env.m.edits if e["id"] == draft["id"]]
    assert any("▶ <b>Recherche</b>" in e["text"] for e in progress)
    assert any("✓ Recherche · ✓ Skript · ▶ <b>Sprachausgabe</b>" in e["text"] for e in progress)
    assert progress[-1]["text"].startswith("✅ <b>Testepisode</b>")
    assert "https://pod.example/episodes/" in progress[-1]["text"]

    (audio,) = env.m.audio
    assert audio["path"].name == "episode.mp3" and audio["file_id"] is None
    assert audio["title"] == "Testepisode" and "Eine kurze Testepisode." in audio["caption"]
    chapters = env.m.sent[sent_before:]
    assert len(chapters) == 1 and "0:00 Kapitel 1" in chapters[0]["text"] and "Ein Paper (2024)" in chapters[0]["text"]

    # Re-sending uses the cached Telegram file id.
    await env.bot.handle_command(CHAT, "folge", ["1"])
    assert env.m.audio[-1]["file_id"] == "FILE123" and env.m.audio[-1]["path"] is None


async def test_draft_discard_and_expired(env):
    await env.bot.handle_command(CHAT, "neu", ["Quantencomputer"])
    draft = env.m.sent[-1]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:x")
    assert env.m.edits[-1]["text"] == "Verworfen: Quantencomputer"
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    assert "Abgelaufen" in env.m.answers[-1]
    assert env.store.list() == []

    await env.bot.handle_command(CHAT, "neu", [])
    assert "Worum soll es gehen?" in env.m.sent[-1]["text"]


async def test_web_job_is_announced_and_delivered(env):
    env.service.submit(EpisodeRequest(topic="Vom Web", options=EpisodeOptions(length=Length.kurz,
                                                                         research_depth=ResearchDepth.quick)))
    await run_next(env)
    announce = env.m.sent[0]
    assert announce["chat_id"] == CHAT and "Vom Web" in announce["text"]
    assert env.m.edits[-1]["id"] == announce["id"] and env.m.edits[-1]["text"].startswith("✅")
    assert len(env.m.audio) == 1

    env.bot.settings = env.settings.model_copy(update={"telegram_notify_all": False})
    env.m.sent.clear()
    env.service.submit(EpisodeRequest(topic="Leise", options=EpisodeOptions(length=Length.kurz,
                                                                       research_depth=ResearchDepth.quick)))
    await run_next(env)
    assert env.m.sent == [] and len(env.m.audio) == 1


async def test_failed_job_can_be_resumed_from_telegram(env):
    responses = default_responses()
    responses["ScoutResult"] = [lambda call: (_ for _ in ()).throw(RuntimeError("kaputt"))] * 3
    env.worker.context_factory = lambda d: (lambda ctx: (setattr(ctx, "download_options", mock_downloads()), ctx)[1])(
        load_context(d, env.settings, claude=FakeClaude(responses), tts=FakeTTS()))
    env.service.submit(EpisodeRequest(topic="Wird scheitern"))
    failed = await run_next(env)
    assert failed.status == "failed"
    last = env.m.edits[-1]
    assert last["text"].startswith("❌") and "Recherche ist fehlgeschlagen" in last["text"] and "kaputt" in last["text"]
    assert "Traceback" not in last["text"]  # technical details stay in the web UI
    assert buttons(last) == [f"r:{failed.id}", f"n:{failed.id}"]  # resume, or re-run from a chosen step

    await env.bot.handle_callback(CHAT, last["id"], "cb", f"r:{failed.id}")
    assert env.store.get(failed.id).status == "queued"
    assert env.m.answers[-1] == "Wird fortgesetzt" and env.m.edits[-1]["text"].startswith("⏳")


async def test_list_current_status_cancel(env):
    await env.bot.handle_command(CHAT, "aktuell", [])
    assert "Noch keine fertige Episode" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "liste", [])
    assert "Noch keine fertigen" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "status", [])
    assert "Nichts in Arbeit" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "abbrechen", [])
    assert "kein Job" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "folge", ["7"])
    assert "Nummer aus /liste" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "quatsch", [])
    assert env.m.sent[-1]["text"].startswith("Unbekannter Befehl")

    env.service.submit(EpisodeRequest(topic="Erste", options=EpisodeOptions(length=Length.kurz, research_depth=ResearchDepth.quick)))
    await run_next(env)
    env.service.submit(EpisodeRequest(topic="Zweite wartet"))
    env.m.sent.clear(); env.m.audio.clear()

    await env.bot.handle_command(CHAT, "status", [])
    assert "⏳ Zweite wartet – Wartet" in env.m.sent[-1]["text"]
    await env.bot.handle_command(CHAT, "liste", [])
    listing = env.m.sent[-1]
    assert "1. Testepisode (0:" in listing["text"]
    first_done = env.store.list()[1]
    assert buttons(listing) == [f"g:{first_done.id}"]
    await env.bot.handle_callback(CHAT, listing["id"], "cb", f"g:{first_done.id}")
    assert len(env.m.audio) == 1
    env.m.audio.clear()

    # While a job is active, /aktuell shows status and offers the latest episode instead of re-sending it
    await env.bot.handle_command(CHAT, "current", [])  # English alias
    texts = [s["text"] for s in env.m.sent]
    assert any("Zweite wartet" in t and "In der Warteschlange" in t for t in texts)
    offer = env.m.sent[-1]
    assert "Neueste fertige Episode" in offer["text"] and buttons(offer) == ["l:"] and env.m.audio == []
    await env.bot.handle_callback(CHAT, offer["id"], "cb", "l:")
    assert len(env.m.audio) == 1 and env.m.audio[0]["title"] == "Testepisode"


def test_ptb_adapter_dispatch(env):
    """The python-telegram-bot handlers parse updates and call the bot core (no network)."""
    import asyncio

    from app.telegram_bot import TelegramRunner

    settings = env.settings.model_copy(update={"telegram_bot_token": "123456:TEST"})
    runner = TelegramRunner(settings, env.service, env.worker)
    runner.core.messenger = env.m
    handlers = runner.application.handlers[0]
    on_command, on_text, on_callback = (h.callback for h in handlers)

    message = SimpleNamespace(text="/neu@PodBot Mamba", message_id=5, chat=SimpleNamespace(id=CHAT))
    update = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=CHAT))
    asyncio.run(on_command(update, SimpleNamespace(args=None)))
    assert "<b>Neue Episode</b>\nMamba" in env.m.sent[-1]["text"]

    message.text = "Freitext-Thema"
    asyncio.run(on_text(update, SimpleNamespace(args=None)))
    draft = env.m.sent[-1]
    assert "Freitext-Thema" in draft["text"]

    query = SimpleNamespace(id="q1", data="d:len:lang",
                            message=SimpleNamespace(chat=SimpleNamespace(id=CHAT), message_id=draft["id"]))
    asyncio.run(on_callback(SimpleNamespace(callback_query=query), None))
    assert "Lang (~25 min)" in env.m.edits[-1]["text"]
    assert runner.core in env.worker.listeners


def test_end_to_end_with_real_adapter(env):
    """Real python-telegram-bot polling against a fake Bot API, inside the web server's lifespan."""
    import socket

    from fastapi.testclient import TestClient

    from app.auth import hash_password
    from app.web import create_app
    from tests.fake_telegram import FakeTelegramServer

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    fake = FakeTelegramServer(port)
    fake.start()
    settings = env.settings.model_copy(update={
        "telegram_bot_token": "123456:TEST",
        "telegram_api_base_url": f"http://127.0.0.1:{port}",
        "web_password_hash": hash_password("x" * 12),
    })

    def factory(job_dir):
        ctx = load_context(job_dir, settings, claude=FakeClaude(default_responses()), tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    try:
        with TestClient(create_app(settings, context_factory=factory)):
            fake.wait_for(lambda c: c[0] == "setMyCommands")
            fake.push_message(CHAT, "/neu Mamba & Co")
            method, draft = fake.wait_for(lambda c: c[0] == "sendMessage" and "Neue Episode" in c[1]["text"])
            assert "Mamba &amp; Co" in draft["text"] and draft["parse_mode"] == "HTML"
            assert "d:go" in str(draft["reply_markup"])
            draft_id = 1001

            fake.push_callback(CHAT, draft_id, "d:len:kurz")
            fake.push_callback(CHAT, draft_id, "d:dep:quick")
            fake.push_callback(CHAT, draft_id, "d:go")
            _, audio = fake.wait_for(lambda c: c[0] == "sendAudio", timeout=60)
            assert audio["audio"]["filename"] == "episode.mp3" and audio["audio"]["size"] > 1000
            assert audio["title"] == "Testepisode" and audio["performer"] == "Paper Podcast"
            fake.wait_for(lambda c: c[0] == "sendMessage" and "<b>Kapitel</b>" in c[1]["text"])
            edits = [c[1]["text"] for c in fake.calls if c[0] == "editMessageText" and int(c[1]["message_id"]) == draft_id]
            assert any("▶ <b>Recherche</b>" in t for t in edits) and edits[-1].startswith("✅")

            # /folge 1 re-sends via the cached file id (no upload)
            fake.push_message(CHAT, "/folge 1")
            _, again = fake.wait_for(lambda c: c[0] == "sendAudio" and c[1].get("audio") == "AUDIO-FILE-ID")
            assert again["title"] == "Testepisode"
    finally:
        fake.stop()


async def test_handout_toggle_and_delivery(env):
    await env.bot.handle_text(CHAT, "Mit Handout")
    draft = env.m.sent[-1]
    assert "Handout: nein" in draft["text"] and "d:ho" in buttons(draft)
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:len:kurz")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:dep:quick")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:ho")
    assert "Handout: ja (PDF)" in env.m.edits[-1]["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    done = await run_next(env)
    assert done.status == "done"
    assert any("▶ <b>Handout</b>" in e["text"] for e in env.m.edits)
    (doc,) = env.m.documents
    assert doc["path"].name == "handout.pdf" and doc["filename"].startswith("Handout - ")
    await env.bot.handle_command(CHAT, "folge", ["1"])
    assert env.m.documents[-1]["file_id"] == "DOC1" and env.m.documents[-1]["path"] is None


async def test_cancel_needs_confirmation(env):
    env.service.submit(EpisodeRequest(topic="Lange Recherche"))
    job = env.store.claim_next()
    env.worker._current = (job.id, None)  # pretend it is running

    await env.bot.handle_callback(CHAT, 555, "cb", f"c:{job.id}")
    ask = env.m.edits[-1]
    assert "Wirklich abbrechen?" in ask["text"] and buttons(ask) == [f"C:{job.id}", f"k:{job.id}"]
    await env.bot.handle_callback(CHAT, 555, "cb", f"k:{job.id}")
    assert "Wirklich" not in env.m.edits[-1]["text"] and f"c:{job.id}" in buttons(env.m.edits[-1])

    cancelled = []

    async def fake_cancel(job_id):
        cancelled.append(job_id)

    env.service.cancel = fake_cancel
    await env.bot.handle_command(CHAT, "abbrechen", [])
    assert buttons(env.m.sent[-1]) == [f"C:{job.id}", f"k:{job.id}"] and cancelled == []
    await env.bot.handle_callback(CHAT, env.m.sent[-1]["id"], "cb", f"C:{job.id}")
    assert cancelled == [job.id]


# --- everything the web UI can do for making episodes --------------------------------------


def last_message(env):
    """The newest message the bot sent or edited."""
    return max(env.m.sent + env.m.edits, key=lambda m: m["id"]) if env.m.edits else env.m.sent[-1]


def options_of(env, job_id):
    return json.loads((env.service.job_dir(job_id) / "request.json").read_text())["request"]["options"]


async def test_more_options_wishes_prompt_additions_and_skills(env):
    skill = env.settings.skills_dir / "mein-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: mein-skill\ndescription: Ein Test-Skill\n---\nInhalt\n")

    await env.bot.handle_text(CHAT, "Festkörperbatterien")
    draft = env.m.sent[-1]
    assert "d:v:more" in buttons(draft) and "Vorwissen: kennt die bisherigen Folgen" in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:more")
    more = env.m.edits[-1]
    assert {"d:aud:newcomer", "d:in:extra", "d:in:topic", "d:v:series", "d:v:follows", "d:v:blocks",
            "d:v:skills", "d:go"} <= set(buttons(more))
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:aud:newcomer")
    assert "Vorwissen: Neueinsteiger" in env.m.edits[-1]["text"]

    # Wishes: the draft message asks, the next text answers, the draft moves to the bottom.
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:in:extra")
    assert "Zusätzliche Wünsche" in env.m.edits[-1]["text"] and buttons(env.m.edits[-1]) == ["d:v:more"]
    await env.bot.handle_text(CHAT, "Viele Beispiele aus E-Autos")
    assert "Einstellungen stehen jetzt unten" in env.m.edits[-1]["text"] and env.m.edits[-1]["id"] == draft["id"]
    draft = env.m.sent[-1]
    assert "Wünsche: Viele Beispiele aus E-Autos" in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    assert "Abgelaufen" not in " ".join(env.m.answers)  # the moved draft is the live one
    (job,) = env.store.list()
    env.store.delete(job.id)

    # Prompt additions and extra skills; a withdrawn question does not swallow the next message.
    await env.bot.handle_text(CHAT, "Zweites Thema")
    draft = env.m.sent[-1]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:blocks")
    blocks = env.m.edits[-1]
    assert "d:blk:style" in buttons(blocks) and "Ton, Humor" in blocks["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:blk:style")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:blocks")  # back: question withdrawn
    assert env.bot.inputs == {}
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:blk:style")
    await env.bot.handle_text(CHAT, "Etwas mehr Humor.")
    draft = env.m.sent[-1]
    assert "Prompt-Zusätze: Stil" in draft["text"] and "✓ Stil" in str(draft["keyboard"])  # back in the blocks view
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:skills")
    skills = env.m.edits[-1]
    assert buttons(skills) == ["d:sk:0", "d:v:more"] and "mein-skill" in skills["text"]
    assert "Ohnehin aktiv: " in skills["text"] and "paper-research" in skills["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:sk:0")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:more")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:in:topic")
    await env.bot.handle_text(CHAT, "Drittes Thema")
    draft = env.m.sent[-1]
    assert "<b>Neue Episode</b>\nDrittes Thema" in draft["text"] and "Extra-Skills: mein-skill" in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    (job,) = env.store.list()
    options = options_of(env, job.id)
    assert job.topic == "Drittes Thema" and options["block_overrides"] == {"style": "Etwas mehr Humor."}
    assert options["extra_skills"] == ["mein-skill"] and options["extra_instructions"] == ""

    # Answers from earlier drafts were stored as well.
    await env.bot.handle_text(CHAT, "Viertes")
    await env.bot.handle_callback(CHAT, env.m.sent[-1]["id"], "cb", "d:v:more")
    await env.bot.handle_callback(CHAT, env.m.sent[-1]["id"], "cb", "d:aud:newcomer")
    await env.bot.handle_callback(CHAT, env.m.sent[-1]["id"], "cb", "d:go")
    assert options_of(env, env.store.list()[0].id)["audience"] == "newcomer"


async def test_follow_ups_and_series_of_a_finished_episode(env):
    env.service.submit(EpisodeRequest(topic="Erste", options=EpisodeOptions(length=Length.kurz,
                                                                        research_depth=ResearchDepth.quick)),
                       origin="telegram")
    first = await run_next(env)
    await env.bot.send_episode(CHAT, first)
    actions = env.m.sent[-1]
    assert "Kapitel" in actions["text"]
    assert buttons(actions) == [f"f:{first.id}", f"e:{first.id}", f"n:{first.id}", f"x:{first.id}"]

    # Put the episode into a new series.
    await env.bot.handle_callback(CHAT, actions["id"], "cb", f"e:{first.id}")
    menu = env.m.sent[-1]
    assert "Gehört zu keiner Reihe" in menu["text"] and buttons(menu) == ["E:new"]
    await env.bot.handle_callback(CHAT, menu["id"], "cb", "E:new")
    await env.bot.handle_text(CHAT, "Batterien")
    assert "Reihe „Batterien“ angelegt" in env.m.edits[-1]["text"]
    series = env.bot.series_store.all()[0]
    assert series["episodes"] == [first.id]

    # A suggested follow-up opens a draft with the same options, linked to the episode and its series.
    await env.bot.handle_callback(CHAT, actions["id"], "cb", f"f:{first.id}")
    ideas = env.m.sent[-1]
    assert "Dendriten im Detail" in ideas["text"] and "Vertieft die größte Hürde" in ideas["text"]
    assert buttons(ideas) == [f"F:{first.id}:0", f"F:{first.id}:1", f"o:{first.id}"]
    await env.bot.handle_callback(CHAT, ideas["id"], "cb", f"F:{first.id}:1")
    draft = env.m.sent[-1]
    assert "Natrium-Ionen-Batterien als günstige Alternative" in draft["text"]
    assert "Knüpft an: Testepisode" in draft["text"] and "Reihe: Batterien (wird Teil 2)" in draft["text"]
    assert "✓ Kurz · 5 min" in str(draft["keyboard"]) and "✓ 🔎 Schnell" in str(draft["keyboard"])
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    second = env.store.list()[0]
    assert options_of(env, second.id)["follows"] == first.id
    assert env.bot.series_store.get(series["id"])["episodes"] == [first.id, second.id]
    assert "📚 Teil 2 von „Batterien“" in env.m.edits[-1]["text"]

    # An own follow-up topic, and an episode for a chosen series from the draft.
    await env.bot.handle_callback(CHAT, ideas["id"], "cb", f"o:{first.id}")
    await env.bot.handle_text(CHAT, "Recycling von Festkörperbatterien")
    draft = env.m.sent[-1]
    assert "Knüpft an: Testepisode" in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:more")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:follows")
    assert f"d:fol:0" in buttons(env.m.edits[-1])
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:fol:-")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:v:series")
    assert f"d:ser:{series['id']}" in buttons(env.m.edits[-1])
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:ser:-")
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:in:series")
    await env.bot.handle_text(CHAT, "Recycling-Reihe")
    draft = env.m.sent[-1]
    assert "neue Reihe „Recycling-Reihe“ (wird Teil 1)" in draft["text"] and "Knüpft an" not in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "d:go")
    third = env.store.list()[0]
    assert options_of(env, third.id)["follows"] == ""
    assert [s["episodes"] for s in env.bot.series_store.all()] == [[first.id, second.id], [third.id]]

    # Reorder and leave a series from the episode menu.
    await env.bot.handle_callback(CHAT, actions["id"], "cb", f"e:{second.id}")
    menu = env.m.sent[-1]
    assert "Teil 2 von „Batterien“" in menu["text"] and "E:up" in buttons(menu)
    await env.bot.handle_callback(CHAT, menu["id"], "cb", "E:up")
    assert env.bot.series_store.get(series["id"])["episodes"] == [second.id, first.id]
    await env.bot.handle_callback(CHAT, menu["id"], "cb", "E:rm")
    assert env.bot.series_store.get(series["id"])["episodes"] == [first.id]
    await env.bot.handle_callback(CHAT, menu["id"], "cb", f"E:add:{series['id']}")
    assert env.bot.series_store.get(series["id"])["episodes"] == [first.id, second.id]


async def test_regenerate_from_a_stage_and_delete(env):
    topic = "Ein sehr langes Thema über Festkörperbatterien und Dendriten in Elektroautos"
    env.service.submit(EpisodeRequest(topic=topic, options=EpisodeOptions(length=Length.kurz,
                                                                      research_depth=ResearchDepth.quick)))
    job = await run_next(env)
    assert len(job.id) == 56  # the longest job ID: every button still fits Telegram's 64 bytes
    await env.bot.send_episode(CHAT, job)
    await env.bot.handle_callback(CHAT, env.m.sent[-1]["id"], "cb", f"n:{job.id}")
    picker = env.m.sent[-1]
    assert [d.rsplit(":", 1)[1] for d in buttons(picker)] == ["r", "s", "t", "a", "m", ""]
    assert all(len(d.encode()) <= 64 for m in env.m.sent + env.m.edits for d in buttons(m))

    await env.bot.handle_callback(CHAT, picker["id"], "cb", f"R:{job.id}:s")
    assert env.store.get(job.id).status == "queued" and env.store.get(job.id).from_stage == "script"
    assert env.m.answers[-1] == "Wird ab Skript neu erzeugt" and env.m.edits[-1]["id"] == picker["id"]
    await env.bot.handle_callback(CHAT, picker["id"], "cb", f"x:{job.id}")
    assert env.m.answers[-1] == "Laufende Jobs zuerst abbrechen"
    redone = await run_next(env)
    assert redone.status == "done" and env.m.edits[-1]["text"].startswith("✅")

    await env.bot.handle_callback(CHAT, picker["id"], "cb", f"x:{job.id}")
    confirm = env.m.sent[-1]
    assert "wirklich löschen" in confirm["text"] and buttons(confirm) == [f"X:{job.id}", "_:"]
    await env.bot.handle_callback(CHAT, confirm["id"], "cb", "_:")
    assert env.store.get(job.id) is not None
    await env.bot.handle_callback(CHAT, confirm["id"], "cb", f"X:{job.id}")
    assert env.store.get(job.id) is None and not env.service.job_dir(job.id).exists()
    assert env.m.edits[-1]["text"].startswith("🗑 Gelöscht")


async def test_plan_a_series_and_create_its_parts(env):
    await env.bot.handle_command(CHAT, "planen", [])
    ask = env.m.sent[-1]
    assert "Worum soll es gehen?" in ask["text"]
    await env.bot.handle_text(CHAT, "Festkörperbatterien verstehen")
    draft = env.m.sent[-1]
    assert "🧠 <b>Reihe planen</b>\nFestkörperbatterien verstehen" in draft["text"]
    assert "Neue Folgen: Claude entscheidet" in draft["text"]
    for action in ("p:cnt:+", "p:cnt:+", "p:len:kurz", "p:dep:quick", "p:aud:newcomer"):
        await env.bot.handle_callback(CHAT, draft["id"], "cb", action)
    assert "Neue Folgen: 3" in env.m.edits[-1]["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "p:in:title")
    await env.bot.handle_text(CHAT, "Akkus")
    draft = env.m.sent[-1]
    assert "Titel: Akkus" in draft["text"]
    await env.bot.handle_callback(CHAT, draft["id"], "cb", "p:go")

    (plan_job,) = env.store.list(kind="series_plan")
    assert plan_job.origin == "telegram" and env.m.edits[-1]["text"].startswith("⏳ <b>Reihenplanung: ")
    series = env.bot.series_store.all()[0]
    assert series["title"] == "Akkus" and series["plan"]["job"] == plan_job.id

    done = await run_next(env)
    assert done.status == "done"
    status = [e for e in env.m.edits if e["id"] == draft["id"]]
    assert any("▶ <b>Recherche</b> · Reihenplanung" in e["text"] for e in status)
    assert "Reihe geplant: 3 neue Folge(n)" in status[-1]["text"] and buttons(status[-1]) == [f"z:v:{series['id']}"]
    view = env.m.sent[-1]  # the plan arrives on its own
    sid = series["id"]
    assert "📚 <b>Batterien von morgen</b>" in view["text"] and "1. <b>Wie Ionen wandern</b>" in view["text"]
    assert {f"z:p:{sid}:0", f"z:p:{sid}:1", f"z:p:{sid}:2", f"z:pa:{sid}", f"z:rv:{sid}"} <= set(buttons(view))

    # One planned part becomes an episode with the planning's options.
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:p:{sid}:0")
    part = env.store.list()[0]
    options = options_of(env, part.id)
    assert (options["length"], options["research_depth"], options["audience"]) == ("kurz", "quick", "newcomer")
    assert env.bot.series_store.get(sid)["episodes"] == [part.id]
    assert "✓ „Grundlagen fester Elektrolyte" in env.m.edits[-1]["text"] and "▶ Teil 2" in str(env.m.edits[-1])
    assert env.m.sent[-1]["text"].startswith("⏳") and "📚 Teil 1 von „Batterien von morgen“" in env.m.sent[-1]["text"]

    # Change the plan in own words.
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:rv:{sid}")
    assert "Planung anpassen" in env.m.edits[-1]["text"]
    await env.bot.handle_text(CHAT, "Mehr zu Natrium")
    replan = env.store.get(plan_job.id)
    assert replan.status == "queued" and replan.from_stage == "series_plan"
    assert env.m.sent[-1]["text"].startswith("⏳ <b>Reihenplanung")
    env.store.update(plan_job.id, status="done")

    # Remove a planned part, then create all the rest at once; each is announced when it starts.
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:rm:{sid}")
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:ri:{sid}:0")
    assert "aus der Planung entfernt" in env.m.edits[-1]["text"]
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:pa:{sid}")
    assert "Alle 1 geplanten Folgen anlegen?" in env.m.edits[-1]["text"]
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:PA:{sid}")
    assert len(env.bot.series_store.get(sid)["episodes"]) == 2
    assert not (env.bot.series_store.get(sid)["plan"]["items"])
    env.m.sent.clear()
    env.store.update(part.id, status="cancelled")
    last = await run_next(env)
    assert last.id == env.bot.series_store.get(sid)["episodes"][1]
    assert env.m.sent[0]["text"].startswith("⚙️") and len(env.m.audio) == 1


async def test_series_overview_and_editing(env):
    await env.bot.handle_command(CHAT, "reihen", [])
    listing = env.m.sent[-1]
    assert "Noch keine Reihen" in listing["text"] and buttons(listing) == ["z:plan", "z:new"]
    await env.bot.handle_callback(CHAT, listing["id"], "cb", "z:new")
    await env.bot.handle_text(CHAT, "Quanten")
    view = env.m.sent[-1]
    sid = env.bot.series_store.all()[0]["id"]
    assert "📚 <b>Quanten</b>" in view["text"] and f"z:cp:{sid}" in buttons(view)

    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:arc:{sid}")
    await env.bot.handle_text(CHAT, "Von Qubits zu Algorithmen")
    view = env.m.sent[-1]
    assert "<i>Von Qubits zu Algorithmen</i>" in view["text"]
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:add:{sid}")
    await env.bot.handle_text(CHAT, "Was ist ein Qubit?")
    draft = env.m.sent[-1]
    assert "Reihe: Quanten (wird Teil 1)" in draft["text"]

    # Plan the continuation: the goal comes from title and thread unless given.
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:cp:{sid}")
    plan = env.m.edits[-1]
    assert "Fortsetzung planen" in plan["text"] and "p:in:goal" in buttons(plan)
    await env.bot.handle_callback(CHAT, view["id"], "cb", "p:x")
    assert env.m.edits[-1]["text"].startswith("📚 <b>Quanten</b>")
    await env.bot.handle_callback(CHAT, view["id"], "cb", f"z:cp:{sid}")
    await env.bot.handle_callback(CHAT, view["id"], "cb", "p:go")
    (plan_job,) = env.store.list(kind="series_plan")
    assert plan_job.topic == "Quanten. Von Qubits zu Algorithmen"

    await env.bot.handle_callback(CHAT, listing["id"], "cb", f"z:del:{sid}")
    await env.bot.handle_callback(CHAT, listing["id"], "cb", f"z:DEL:{sid}")
    assert env.bot.series_store.all() == [] and "Reihe aufgelöst" in env.m.edits[-1]["text"]
