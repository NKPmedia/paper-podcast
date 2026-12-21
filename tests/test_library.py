import json
import shutil

from app.db import JobStore
from app.jobs import JobService
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth, Script
from app.pipeline import create_job, load_context, run_pipeline
from app.pipeline.script import validate
from app.prompts import PromptStore
from tests.conftest import FakeClaude, FakeTTS, default_responses, make_script, mock_downloads
from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401


def new_job(settings, topic="Festkörperbatterien", **opts):
    request = EpisodeRequest(topic=topic, options=EpisodeOptions(length=Length.kurz,
                                                                 research_depth=ResearchDepth.quick, **opts))
    return create_job(settings, request, PromptStore(settings.prompts_dir))


async def run(settings, job, claude):
    ctx = load_context(job, settings, claude=claude, tts=FakeTTS())
    ctx.download_options = mock_downloads()
    await run_pipeline(ctx)


def make_service(settings) -> JobService:
    return JobService(settings, JobStore(settings.db_path), PromptStore(settings.prompts_dir))


def submit(service, topic="Festkörperbatterien", **kwargs):
    """A queued episode job with its node (and parent edges); returns (job, job_dir)."""
    request = EpisodeRequest(topic=topic, options=EpisodeOptions(length=Length.kurz, research_depth=ResearchDepth.quick))
    job = service.submit(request, **kwargs)
    return job, service.job_dir(job.id)


async def run_and_finish(service, job, claude):
    """Run the pipeline and mark the job done like the worker does."""
    await run(service.settings, service.job_dir(job.id), claude)
    episode = json.loads((service.job_dir(job.id) / "episode.json").read_text())
    service.store.update(job.id, status="done", title=episode["title"])


async def test_episodes_remember_and_link_each_other(settings):
    service = make_service(settings)
    first, first_dir = submit(service)
    claude = FakeClaude(default_responses())
    await run_and_finish(service, first, claude)

    memory = json.loads((first_dir / "memory.json").read_text())
    assert memory["mini_summary"].startswith("Solid-state") and len(memory["follow_ups"]) == 2
    assert memory["references"] == [] and "follows" not in memory
    (call,) = claude.calls_for("EpisodeMemory")
    assert "Wort Wort" in call.prompt and "Earlier episodes" not in call.prompt
    assert "Earlier episodes" not in claude.calls_for("Script")[0].prompt

    # The second episode builds on the first and refers back to it.
    script = make_script(words_per_line=4)
    script["episode_references"] = [{"id": first.id, "how": "Knüpft an die Dendriten an."}]
    second, second_dir = submit(service, topic="Dendriten", parents=[(service.graph.by_job(first.id)["id"], "builds_on")])
    claude = FakeClaude(default_responses(script))
    await run_and_finish(service, second, claude)

    (script_call,) = claude.calls_for("Script")
    assert f"`{first.id}`" in script_call.prompt and "Solid-state batteries" in script_call.prompt
    assert "relay race" in script_call.prompt  # the parent's long summary, in full
    assert (second_dir / "library" / f"{first.id}.md").read_text().count("relay race") == 1
    plan_call = claude.calls_for("ResearchPlan")[0]
    assert "Solid-state batteries" in plan_call.prompt and "relay race" in plan_call.prompt
    assert "Solid-state batteries" in claude.calls_for("EpisodeMemory")[0].prompt

    memory = json.loads((second_dir / "memory.json").read_text())
    assert memory["references"][0]["id"] == first.id


async def test_only_mini_summaries_go_into_the_prompt(settings):
    first = new_job(settings)
    await run(settings, first, FakeClaude(default_responses()))
    second = new_job(settings, topic="Etwas anderes")
    claude = FakeClaude(default_responses())
    await run(settings, second, claude)
    prompt = claude.calls_for("Script")[0].prompt
    assert "Solid-state batteries" in prompt and "relay race" not in prompt
    assert "library/<ID>.md" in prompt


def test_unknown_episode_references_are_rejected():
    data = make_script()
    data["episode_references"] = [{"id": "20990101-000000-gibts-nicht", "how": "x"}]
    script = Script.model_validate(data)
    assert any("unknown episodes" in p for p in validate(script, script.word_count, known_episodes=set()))
    assert validate(script, script.word_count, known_episodes={"20990101-000000-gibts-nicht"}) == []


async def test_memory_failure_does_not_fail_the_episode(settings):
    responses = default_responses()
    responses["EpisodeMemory"] = [lambda call: (_ for _ in ()).throw(RuntimeError("weg"))]
    job = new_job(settings)
    await run(settings, job, FakeClaude(responses))
    assert (job / "episode.mp3").exists() and not (job / "memory.json").exists()
    assert "memory_failed" in (job / "log.jsonl").read_text()

    # Later, only the memory is made (no new speech even when the clips are gone).
    shutil.rmtree(job / "clips")
    tts = FakeTTS()
    ctx = load_context(job, settings, claude=FakeClaude(default_responses()), tts=tts)
    await run_pipeline(ctx, from_stage="memory")
    assert (job / "memory.json").exists() and tts.calls == 0


async def test_follow_up_from_the_website(web_settings):
    with make_client(web_settings) as client:
        service = client.app.state.service
        first, first_dir = submit(service)
        await run_and_finish(service, first, FakeClaude(default_responses()))
        node_id = service.graph.by_job(first.id)["id"]
        login(client)
        page = client.get(f"/episodes/{first.id}")
        assert "Wie geht's weiter?" in page.text and "Dendriten im Detail" in page.text
        assert f"parent={node_id}" in page.text and "Im Graphen" in page.text

        form = client.get(f"/new?topic=Dendriten&parent={node_id}")
        assert f'value="Testepisode · {node_id}"' in form.text and "Anknüpfen an" in form.text
        assert "· n" not in client.get("/new?parent=../../etc").text.split("parent-choices")[0].split("Anknüpfen an")[-1]

        response = client.post(f"/episodes/{first.id}/follow-ups/1", data={"csrf": csrf(client)})
        new_id = response.url.path.rsplit("/", 1)[1]
        request = json.loads((web_settings.episodes_dir / new_id / "request.json").read_text())["request"]
        assert request["topic"] == "Natrium-Ionen-Batterien als günstige Alternative"
        assert request["options"]["length"] == "kurz" and "follows" not in request["options"]
        (parent,) = service.graph.parents(service.graph.by_job(new_id)["id"])
        assert parent["id"] == node_id and parent["kind"] == "builds_on" and parent["created_by"] == "user"
        assert f"/episodes/{first.id}" in client.get(f"/episodes/{new_id}").text  # "Im Graphen" links the parent

        response = client.post(f"/episodes/{first.id}/follow-ups/7", data={"csrf": csrf(client)})
        assert "gibt es nicht" in response.text
