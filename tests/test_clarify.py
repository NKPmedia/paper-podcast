import json
from types import SimpleNamespace

import pytest

from app.db import JobStore
from app.jobs import JobService, Worker
from app.models import ClarificationRequest, EpisodeOptions, EpisodeRequest, Length, ResearchDepth
from app.pipeline import clarify, load_context
from app.prompts import PromptStore
from tests.conftest import FakeClaude, FakeTTS, default_responses, mock_downloads
from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401  (fixture)

SHORT = EpisodeOptions(length=Length.kurz, research_depth=ResearchDepth.quick)
QUESTIONS = {
    "needs_clarification": True,
    "reason": "Mamba names several things.",
    "questions": [
        {"question": "Welches Mamba ist gemeint?", "options": ["Das Sprachmodell (Gu & Dao 2023)", "Die Schlange"],
         "allow_free_text": True},
        {"question": "Für wen ist die Folge?", "options": ["Einsteiger", "Fachleute"], "allow_free_text": False},
    ],
}


@pytest.fixture
def env(settings):
    store = JobStore(settings.db_path)
    service = JobService(settings, store, PromptStore(settings.prompts_dir))

    def factory(job_dir):
        ctx = load_context(job_dir, settings, claude=FakeClaude(default_responses()), tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    worker = Worker(service, factory)
    return SimpleNamespace(settings=settings, store=store, service=service, worker=worker)


async def run_next(env):
    job = env.store.claim_next()
    await env.worker.run_job(job)
    return env.store.get(job.id)


def responses_with_questions():
    responses = default_responses()
    responses["ClarificationRequest"] = [QUESTIONS]
    return responses


def test_clean_limits_and_normalizes():
    many = ClarificationRequest(needs_clarification=True, reason="r", questions=[
        {"question": f"Frage {i}", "options": ["a", " ", "b"]} for i in range(14)
    ] + [{"question": "", "options": ["x"]}])
    data = clarify._clean(many)
    assert len(data["questions"]) == 10 and data["questions"][0]["options"] == ["a", "b"]
    assert data["answers"] is None
    clear = clarify._clean(ClarificationRequest(needs_clarification=True, reason="r", questions=[]))
    assert clear["needs_clarification"] is False and clear["answers"] == []


async def test_job_waits_for_answers_and_uses_them(env):
    env.worker.context_factory = lambda d: _ctx(env, d, responses_with_questions())
    job = env.service.submit(EpisodeRequest(topic="Mamba", options=SHORT), origin="web")

    waiting = await run_next(env)
    assert waiting.status == "waiting" and "2 Rückfragen" in waiting.message
    job_dir = env.service.job_dir(job.id)
    assert not (job_dir / "candidates.json").exists()  # nothing researched yet
    assert len(clarify.pending_questions(job_dir)) == 2

    env.service.answer(job.id, ["Das Sprachmodell (Gu & Dao 2023)", ""])
    assert env.store.get(job.id).status == "queued"
    claude = FakeClaude(default_responses())
    env.worker.context_factory = lambda d: _ctx(env, d, claude=claude)
    done = await run_next(env)
    assert done.status == "done"
    assert claude.calls_for("ClarificationRequest") == []  # not asked twice
    scout = claude.calls_for("ScoutResult")[0]
    assert "Answers from the listener" in scout.prompt and "Gu & Dao 2023" in scout.prompt
    assert "decide sensibly yourself" in scout.prompt
    assert "Gu & Dao 2023" in claude.calls_for("Script")[0].prompt
    events = [json.loads(line)["event"] for line in (job_dir / "log.jsonl").read_text().splitlines()]
    assert {"clarify", "waiting", "answers"} <= set(events)


async def test_clarify_switched_off(env):
    claude = FakeClaude(responses_with_questions())
    env.worker.context_factory = lambda d: _ctx(env, d, claude=claude)
    env.service.submit(EpisodeRequest(topic="Mamba", options=SHORT.model_copy(update={"clarify": False})))
    assert (await run_next(env)).status == "done"
    assert claude.calls_for("ClarificationRequest") == []


def test_web_answer_form(web_settings):  # noqa: F811
    import asyncio

    with make_client(web_settings, start_worker=True, responses=responses_with_questions()) as client:
        login(client)
        response = client.post("/episodes", data={"csrf": csrf(client), "topic": "Mamba", "length": "kurz",
                                                  "depth": "quick", "clarify": "on"})
        job_id = response.url.path.rsplit("/", 1)[1]
        for _ in range(200):
            if client.get(f"/episodes/{job_id}/status.json").json()["status"] == "waiting":
                break
            asyncio.run(asyncio.sleep(0.05))
        page = client.get(f"/episodes/{job_id}")
        assert "Rückfragen von Claude" in page.text and "Welches Mamba ist gemeint?" in page.text
        assert 'name="q0_text"' in page.text and 'name="q1_text"' not in page.text  # free text only where allowed
        assert 'name="q0" value="" checked' in page.text  # nothing preselected: untouched means Claude decides
        assert 'value="Die Schlange" checked' not in page.text

        client.post(f"/episodes/{job_id}/answers", data={
            "csrf": csrf(client, f"/episodes/{job_id}"), "q0": "Die Schlange", "q0_text": "", "q1": ""})
        for _ in range(200):
            status = client.get(f"/episodes/{job_id}/status.json").json()
            if status["status"] == "done":
                break
            asyncio.run(asyncio.sleep(0.05))
        assert status["status"] == "done"
        page = client.get(f"/episodes/{job_id}")
        assert "Rückfragen (2)" in page.text and "Die Schlange" in page.text and "Antworten erhalten" in page.text
        answers = clarify.load(web_settings.episodes_dir / job_id)["answers"]
        assert [a["answer"] for a in answers] == ["Die Schlange", ""]  # the untouched question is left to Claude


def _ctx(env, job_dir, responses=None, claude=None):
    ctx = load_context(job_dir, env.settings, claude=claude or FakeClaude(responses or default_responses()),
                       tts=FakeTTS())
    ctx.download_options = mock_downloads()
    return ctx


def test_episode_page_tolerates_indexes_from_before_the_upgrade(web_settings):  # noqa: F811
    from app.db import JobStore

    with make_client(web_settings) as client:
        login(client)
        job_dir = web_settings.episodes_dir / "20260101-000000-alt"
        (job_dir / "papers").mkdir(parents=True)
        (job_dir / "request.json").write_text(json.dumps({"request": {"topic": "Alt", "options": {}}}))
        (job_dir / "papers/index.json").write_text(json.dumps([
            {"id": "arxiv:1", "title": "Alt", "file": "papers/arxiv_1.md", "lines": 10, "truncated": True,
             "source_url": "", "format": "html", "error": ""}]))  # no omitted_chars / appendix fields yet
        (job_dir / "reading.json").write_text(json.dumps([
            {"id": "arxiv:1", "title": "Alt", "file": "papers/arxiv_1.md", "tokens": 9000, "mode": "full",
             "cost": 9000, "reason": "Kernpaper"}]))
        (job_dir / "candidates.json").write_text(json.dumps([
            {"id": "arxiv:1", "title": "Alt", "score": 9, "reason": "r", "found_by": ["core"]}]))
        JobStore(web_settings.db_path).add(job_dir.name, "Alt")
        page = client.get(f"/episodes/{job_dir.name}")
        assert page.status_code == 200 and "Hauptteil gekürzt" in page.text
