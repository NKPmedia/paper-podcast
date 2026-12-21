"""Live progress: Claude's activity lines, throttling, step messages, status data and the progress blocks."""

import json

import claude_agent_sdk
import httpx
import pytest
from claude_agent_sdk import AssistantMessage, TextBlock, ToolUseBlock

from app.claude import AgentSDKRunner, ClaudeCall, describe_tool
from app.db import JobStore
from app.jobs import JobService, Worker
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth, Script
from app.pipeline import create_job, load_context, run_pipeline
from app.prompts import PromptStore
from app.tts import synthesize
from app.tts.edge import EdgeTTS
from app.tts.gemini import FallbackTTS, GeminiTTS
from tests.conftest import FakeClaude, FakeTTS, default_responses, make_script, mock_downloads
from tests.test_claude_tools import result_message
from tests.test_expand import NODES, run_all, setup
from tests.test_graph_pipeline import fake_episode
from tests.test_pipeline import context, new_job
from tests.test_tts_choice import Broken
from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401


def tool(name, **args):
    return ToolUseBlock(id=name, name=name, input=args)


# ---- the runner ----------------------------------------------------------------------------------------


def test_describe_tool_lines(tmp_path):
    assert describe_tool("WebSearch", {"query": "solid state batteries"}, tmp_path) == "sucht im Web: „solid state batteries“"
    assert describe_tool("WebFetch", {"url": "https://www.arxiv.org/abs/2401.1"}, tmp_path) == "öffnet arxiv.org"
    assert describe_tool("Read", {"file_path": str(tmp_path / "papers/x.md"), "offset": 200}, tmp_path) \
        == "liest papers/x.md (ab Zeile 200)"
    assert describe_tool("Read", {"file_path": "papers/x.md"}, tmp_path) == "liest papers/x.md"
    assert describe_tool("Grep", {"pattern": "dendrit"}, tmp_path) == "durchsucht „dendrit“"
    assert describe_tool("Skill", {"skill": "fact-check"}, tmp_path) == "nutzt Skill fact-check"
    assert describe_tool("mcp__podcast__graph_search", {"query": "Natrium"}) == "sucht im Graphen nach „Natrium“"
    assert describe_tool("mcp__podcast__tag_node", {"tags": ["A", "B"]}) == "vergibt Tags „A, B“"
    assert describe_tool("mcp__podcast__link_nodes", {}) == "verknüpft die Folge mit einem verwandten Knoten"
    long = describe_tool("WebSearch", {"query": "x " * 100})
    assert long.endswith("…“") and len(long) < 100


async def test_runner_reports_start_turns_and_tool_uses(monkeypatch, tmp_path):
    async def fake_query(*, prompt, options):
        yield AssistantMessage(content=[tool("WebSearch", query="Festkörperbatterien")], model="m")
        yield AssistantMessage(content=[tool("WebFetch", url="https://arxiv.org/abs/1"),
                                        tool("Skill", skill="fact-check")], model="m")
        yield AssistantMessage(content=[TextBlock(text="Moment")], model="m")
        yield result_message()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    lines = []
    await AgentSDKRunner().run(ClaudeCall(prompt="p", cwd=tmp_path, tools=[], on_activity=lines.append))
    assert lines == [
        "Claude denkt nach …",
        "Runde 1: sucht im Web: „Festkörperbatterien“",
        "Runde 2: öffnet arxiv.org",
        "Runde 2: nutzt Skill fact-check",
        "Runde 3: denkt nach …",
    ]


async def test_a_failing_or_async_callback_never_breaks_the_call(monkeypatch, tmp_path):
    async def fake_query(*, prompt, options):
        yield AssistantMessage(content=[tool("Read", file_path="a.md")], model="m")
        yield result_message()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)

    def boom(text):
        raise RuntimeError("callback bug")

    result = await AgentSDKRunner().run(ClaudeCall(prompt="p", cwd=tmp_path, tools=[], on_activity=boom))
    assert result.session_id == "s"
    seen = []

    async def later(text):
        seen.append(text)
        raise ValueError("async callback bug")

    await AgentSDKRunner().run(ClaudeCall(prompt="p", cwd=tmp_path, tools=[], on_activity=later))
    assert seen == ["Claude denkt nach …", "Runde 1: liest a.md"]


# ---- the context: throttling and the pipeline wiring ---------------------------------------------------------


async def test_activity_is_throttled_and_the_first_line_passes(settings, monkeypatch):
    ctx = context(settings, new_job(settings), FakeClaude(default_responses()))
    lines, clock = [], [100.0]
    ctx.on_activity = lines.append
    monkeypatch.setattr("app.pipeline.time.monotonic", lambda: clock[0])
    await ctx.activity("eins")
    clock[0] += 0.5
    await ctx.activity("zwei")  # too soon
    clock[0] += 2
    await ctx.activity("drei", label="Scout „Kritik“")
    await ctx.activity("vier")
    assert lines == ["eins", "Scout „Kritik“: drei"]
    await ctx.notify("script", "Neuer Schritt")  # a new step shows its first line at once
    await ctx.activity("fünf")
    assert lines[-1] == "fünf"


async def test_pipeline_calls_report_activity_with_the_scout_title(settings, monkeypatch):
    monkeypatch.setattr("app.pipeline.ACTIVITY_INTERVAL", 0)
    ctx = context(settings, new_job(settings, research_depth=ResearchDepth.quick), FakeClaude(default_responses()))
    lines = []
    ctx.on_activity = lines.append
    await run_pipeline(ctx)
    assert any(line.startswith("Scout „") and line.endswith("“: Claude denkt nach …") for line in lines)
    assert "Claude denkt nach …" in lines  # the unlabelled calls (plan, script, …)


class Recorder:
    """A worker listener keeping a snapshot of the job row at every event."""

    def __init__(self):
        self.snapshots = []

    async def job_event(self, job, event):
        self.snapshots.append((event, job.stage, job.message, job.activity, job.stage_started_at))


async def test_worker_stores_activity_and_clears_it_with_the_next_step(settings):
    service = JobService(settings, JobStore(settings.db_path), PromptStore(settings.prompts_dir))
    worker = Worker(service, lambda d: _ctx(settings, d))
    recorder = Recorder()
    worker.listeners.append(recorder)
    request = EpisodeRequest(topic="Thema", options=EpisodeOptions(length=Length.kurz, research_depth=ResearchDepth.quick))
    job = service.submit(request)
    await worker.run_job(worker.claim_next("main"))

    shown = [s for s in recorder.snapshots if s[3]]
    assert shown and any(s[3].startswith("Scout „") for s in shown)
    assert any(s[3] == "Claude denkt nach …" and s[1] == "script" for s in shown)
    # the line is gone as soon as the message changes
    index = next(i for i, s in enumerate(recorder.snapshots) if s[3] and s[1] == "script")
    after = recorder.snapshots[index + 1]
    assert after[3] is None or after[2] != recorder.snapshots[index][2]
    finished = service.store.get(job.id)
    assert finished.status == "done" and finished.activity is None
    stage_starts = {s[1]: s[4] for s in recorder.snapshots if s[1]}
    assert stage_starts["research"] and stage_starts["script"]  # every stage has its own start time


def _ctx(settings, job_dir):
    ctx = load_context(job_dir, settings, claude=FakeClaude(default_responses()), tts=FakeTTS())
    ctx.download_options = mock_downloads()
    return ctx


async def test_activity_clears_when_a_stage_changes_and_stage_start_moves(settings):
    store = JobStore(settings.db_path)
    service = JobService(settings, store, PromptStore(settings.prompts_dir))
    worker = Worker(service, lambda d: _ctx(settings, d))
    job = service.submit(EpisodeRequest(topic="T", options=EpisodeOptions(length=Length.kurz)))
    running = worker.claim_next("main")
    assert running.stage_started_at and running.activity is None
    store.update(job.id, stage="research", activity="sucht im Web: „x“", stage_started_at="2026-01-01T00:00:00+00:00")
    assert store.get(job.id).activity == "sucht im Web: „x“"
    store.update(job.id, stage="script", message="Skript", activity=None)
    assert store.get(job.id).activity is None


# ---- step messages -------------------------------------------------------------------------------------------


async def test_script_retry_says_attempt_and_reason(settings):
    responses = default_responses()
    responses["Script"] = [make_script(words_per_line=1), make_script(words_per_line=4)]
    ctx = context(settings, new_job(settings), FakeClaude(responses))
    steps = []
    await run_pipeline(ctx, progress=lambda stage, message: steps.append((stage, message)))
    messages = [m for s, m in steps if s == "script"]
    assert "Skript, Versuch 1 von 3" in messages
    retry = next(m for m in messages if m.startswith("Skript, Versuch 2 von 3: "))
    assert "zu kurz" in retry and "statt etwa" in retry


async def test_research_downloads_and_tts_report_counts(settings):
    ctx = context(settings, new_job(settings, research_depth=ResearchDepth.quick), FakeClaude(default_responses()))
    steps = []
    await run_pipeline(ctx, progress=lambda stage, message: steps.append((stage, message)))
    messages = [m for _, m in steps]
    assert any(m.startswith("Lade Paper 1 von 1: ") for m in messages)
    assert any(m == "Zeile 12 von 12" for m in messages)
    assert "Clips werden zusammengefügt: 1 von 12" in messages
    assert "Lautheit wird gemessen und angeglichen" in messages
    assert "MP3 wird geschrieben (mit Kapitelmarken und Cover)" in messages
    assert "Claude fasst die Folge zusammen" in messages  # no node in the graph for an episode made by hand
    log = (ctx.job_dir / "log.jsonl").read_text()
    assert "Zeile 5 von 12" not in log and "Clips werden zusammengefügt" not in log  # frequent steps stay out of the log


async def test_handout_steps(settings):
    from tests.test_handout import handout_job

    ctx = load_context(handout_job(settings), settings, claude=FakeClaude(default_responses()), tts=FakeTTS())
    ctx.download_options = mock_downloads()
    steps = []
    await run_pipeline(ctx, progress=lambda stage, message: steps.append(message))
    assert "Claude schreibt das Handout" in steps
    assert "Abbildung 1 von 2 wird gezeichnet: ergebnis" in steps
    assert "1 Abbildung(en) werden repariert (Claude)" in steps
    assert "LaTeX wird gesetzt (Versuch 1 von 3)" in steps


async def test_expand_retry_and_creation_messages(settings):
    service, worker, claude = setup(settings)
    claude.responses["ExpansionResult"] = [{"rationale": "zu wenig", "nodes": NODES[:1]},
                                           {"rationale": "ok", "nodes": NODES}]
    base = fake_episode(service, "20260101-000000-base", "Festkörperbatterien")
    recorder = Recorder()
    worker.listeners.append(recorder)
    job = service.expand(base["id"], "deepen")
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done"
    messages = [s[2] for s in recorder.snapshots]
    assert any(m.startswith("Claude sucht Vorschläge zum Knoten „Festkörperbatterien“") for m in messages)
    assert "Vorschläge, Versuch 2 von 2: falsche Anzahl" in messages
    assert "3 Knoten werden angelegt" in messages


async def test_graph_plan_retry_and_creation_messages(settings):
    from tests.test_graph_plan import part, plan_of, plan_setup

    bad = plan_of(part("A", builds_on=[0]), part("B", builds_on=[3]))
    good = plan_of(part("A"), part("B", builds_on=[1]))
    service, worker, claude = plan_setup(settings, bad)
    claude.responses["GraphPlanResult"] = [bad, good]
    recorder = Recorder()
    worker.listeners.append(recorder)
    service.plan("Ein Gebiet")
    await run_all(service, worker)
    messages = [s[2] for s in recorder.snapshots]
    assert "Claude plant die Folgen" in messages
    assert any(m.startswith("Planung, Versuch 2 von 2: ungültige Verbindungen") for m in messages)
    assert "2 Knoten werden angelegt" in messages


# ---- TTS progress ---------------------------------------------------------------------------------------------


async def test_fake_and_edge_tts_report_lines(settings, tmp_path):
    script = Script.model_validate(make_script(words_per_line=4))
    lines = []
    await FakeTTS().synthesize(script, tmp_path / "fake", progress=lines.append)
    assert lines[0] == "Zeile 1 von 12" and lines[-1] == "Zeile 12 von 12"

    edge = EdgeTTS(settings)

    async def write(text, voice, style, path):
        path.write_bytes(b"x")

    edge._synthesize_line = write
    seen = []

    async def progress(text):  # async callbacks work too
        seen.append(text)

    await edge.synthesize(script, tmp_path / "edge", progress=progress)
    assert seen[0] == "Zeile 0 von 12" and seen[-1] == "Zeile 12 von 12" and len(seen) == 13
    seen.clear()
    await edge.synthesize(script, tmp_path / "edge", progress=progress)  # resumed: all clips are there
    assert seen == ["Zeile 12 von 12"]


async def test_a_failing_tts_callback_is_ignored_and_old_providers_work(tmp_path):
    script = Script.model_validate(make_script(words_per_line=4))

    def boom(text):
        raise RuntimeError("x")

    clips = await FakeTTS().synthesize(script, tmp_path / "a", progress=None)
    assert len(clips) == 12
    from app.tts import emit
    await emit(boom, "Zeile 1")  # must not raise
    # a provider without the progress parameter (older ones) is called without it
    broken = Broken("edge")
    with pytest.raises(Exception):
        await synthesize(broken, script, tmp_path / "b", lambda text: None)
    assert broken.calls == 1


async def test_gemini_reports_chapters_and_the_fallback_switch(settings, tmp_path):
    from tests.test_gemini import pcm_response

    settings = settings.model_copy(update={"gemini_api_key": "key"})
    gemini = GeminiTTS(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pcm_response())))
    script = Script.model_validate(make_script(words_per_line=4))
    lines = []
    await gemini.synthesize(script, tmp_path / "g", progress=lines.append)
    assert lines == ["Kapitel 1 von 3", "Kapitel 2 von 3", "Kapitel 3 von 3"]

    fallback_lines = []
    fallback = FallbackTTS(Broken("gemini", "Kontingent leer"), FakeTTS())
    await fallback.synthesize(script, tmp_path / "f", progress=fallback_lines.append)
    assert fallback_lines[0] == "Gemini ist ausgefallen – Fake übernimmt und spricht alles neu"
    assert fallback_lines[-1] == "Zeile 12 von 12"


# ---- status data ---------------------------------------------------------------------------------------------


def submit_episode(client, topic, handout=False):
    data = {"csrf": csrf(client), "topic": topic, "length": "kurz", "depth": "quick"}
    if handout:
        data["handout"] = "on"
    response = client.post("/episodes", data=data, follow_redirects=False)
    return response.headers["location"].rsplit("/", 1)[1]


def test_status_json_has_progress_and_queue_positions_per_lane(web_settings):
    with make_client(web_settings) as client:
        login(client)
        service = client.app.state.service
        store = service.store
        first, second = submit_episode(client, "Erste"), submit_episode(client, "Zweite", handout=True)
        base = fake_episode(service, "20260101-000000-base", "Basis")
        expand = service.expand(base["id"], "deepen")

        one, two = (client.get(f"/episodes/{i}/status.json").json() for i in (first, second))
        assert one["status"] == "queued" and one["queue_position"] == 1 and one["running_ahead"] is None
        assert one["stage_count"] == 5 and [s["name"] for s in one["stages"]] == ["research", "script", "tts", "audio", "memory"]
        assert two["queue_position"] == 2 and two["stage_count"] == 6 and "handout" in [s["name"] for s in two["stages"]]
        assert two["step_text"] == "Wartet – Platz 2 in der Warteschlange"
        ex = client.get(f"/episodes/{expand.id}/status.json").json()
        assert ex["kind"] == "expand" and ex["queue_position"] == 1 and ex["stage_count"] == 1  # its own lane

        running = worker_claim(service, "main")
        store.update(running.id, stage="script", message="Skript, Versuch 1 von 3", activity="Runde 2: liest a.md")
        done = client.get(f"/episodes/{first}/status.json").json()
        assert done["stage_index"] == 2 and done["stage_count"] == 5 and done["step_text"] == "Schritt 2 von 5: Skript"
        assert done["activity"] == "Runde 2: liest a.md" and done["started_at"] and done["stage_started_at"]
        assert done["queue_position"] is None
        waiting = client.get(f"/episodes/{second}/status.json").json()
        assert waiting["queue_position"] == 1 and waiting["running_ahead"]["id"] == first
        assert waiting["step_text"] == "Wartet – Platz 1 in der Warteschlange · davor läuft „Erste“"
        assert client.get(f"/episodes/{expand.id}/status.json").json()["running_ahead"] is None  # other lane

        listing = {j["id"]: j for j in client.get("/jobs.json").json()["jobs"]}
        assert listing[first]["activity"] == "Runde 2: liest a.md" and listing[second]["queue_position"] == 1
        assert listing[first]["stage_label"] == "Skript" and "stage_count" in listing[first]


def worker_claim(service, lane):
    return service.worker.claim_next(lane)


def test_finished_jobs_have_empty_progress(web_settings):
    with make_client(web_settings) as client:
        login(client)
        service = client.app.state.service
        node = fake_episode(service, "20260101-000000-fertig", "Fertig")
        status = client.get(f"/episodes/{node['job_id']}/status.json").json()
        assert status["status"] == "done" and status["stage_count"] == 0 and status["queue_position"] is None
        assert status["activity"] == "" and status["stages"] == []


# ---- the pages ------------------------------------------------------------------------------------------------


def test_pages_render_the_progress_block_and_queue(web_settings):
    with make_client(web_settings) as client:
        login(client)
        service = client.app.state.service
        first, second = submit_episode(client, "Erste Folge"), submit_episode(client, "Zweite Folge")
        running = worker_claim(service, "main")
        service.store.update(running.id, stage="tts", message="Zeile 4 von 12", activity="Runde 1: sucht im Web: „x“")

        page = client.get(f"/episodes/{first}").text
        assert 'data-progress' in page and "Schritt 3 von 5: Sprachausgabe" in page
        assert "Zeile 4 von 12" in page and "Runde 1: sucht im Web" in page and 'data-since="' in page
        assert 'data-stage="research"' in page and 'data-stage="tts"' in page
        queued = client.get(f"/episodes/{second}").text
        assert "Wartet – Platz 1 in der Warteschlange · davor läuft „Erste Folge“" in queued

        index = client.get("/").text
        assert "job-progress" in index and "Schritt 3 von 5: Sprachausgabe" in index
        assert "Wartet – Platz 1 in der Warteschlange · davor läuft „Erste Folge“" in index

        base = fake_episode(service, "20260101-000000-base", "Basis")
        expand = service.expand(base["id"], "deepen")
        job_page = client.get(f"/episodes/{expand.id}").text
        assert "data-progress" in job_page and "Wartet – Platz 1" in job_page and 'data-stage="expand"' in job_page


def test_graph_json_has_live_jobs(web_settings):
    with make_client(web_settings) as client:
        login(client)
        service = client.app.state.service
        episode = submit_episode(client, "Eine Folge")
        base = fake_episode(service, "20260101-000000-base", "Basis")
        expand = service.expand(base["id"], "broaden")
        running = worker_claim(service, "main")
        service.store.update(running.id, stage="research", message="Lade Paper 2 von 5: X")
        live = {j["id"]: j for j in client.get("/graph.json").json()["live"]}
        assert live[episode]["node_id"] == service.graph.by_job(episode)["id"]
        assert live[episode]["message"] == "Lade Paper 2 von 5: X" and live[episode]["step_text"].startswith("Schritt 1 von 5")
        assert live[expand.id]["node_id"] == base["id"] and live[expand.id]["queue_position"] == 1
        panel = client.get(f"/graph/nodes/{service.graph.by_job(episode)['id']}/panel").text
        assert f'data-live-job="{episode}"' in panel


# ---- scripts ---------------------------------------------------------------------------------------------------


def test_static_scripts_keep_forms_busy():
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "app/web/static"
    app_js, nodes_js = (static / "app.js").read_text(), (static / "nodes.js").read_text()
    assert "Wird gesendet …" in app_js and "Wird hochgeladen …" in app_js and "Wird gesendet …" in nodes_js
    assert "Wird geprüft …" in app_js
