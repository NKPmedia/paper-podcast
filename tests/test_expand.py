"""Expansion jobs, per-node options, the worker's quick lane and the job page / push for both new job kinds."""

import asyncio
import json

import pytest

from app.db import JobStore
from app.graph import GraphError
from app.jobs import JobError, JobService, Worker
from app.models import EpisodeOptions, Length, ResearchDepth
from app.pipeline import load_context
from app.prompts import PromptStore
from app.push import PushNotifier, PushService
from tests.conftest import FakeClaude, FakeTTS, call_tool, default_responses, mock_downloads
from tests.test_graph_pipeline import fake_episode
from tests.test_library import submit
from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401

NODES = [
    {"title": "Dendriten im Detail", "topic": "Wie wachsen Lithium-Dendriten? (Muster 2024)", "goal": "Ursachen verstehen",
     "covers": ["Keimbildung", "Stromdichte"], "why": "Die größte Hürde aus der Folge.", "kind": "deepens",
     "tags": ["Batterien", "Dendriten"]},
    {"title": "Festelektrolyte", "topic": "Keramische und polymere Festelektrolyte", "goal": "Materialien vergleichen",
     "covers": ["Keramik", "Polymere"], "why": "Das Material dahinter.", "kind": None, "tags": ["Batterien"]},
    {"title": "Grenzflächen", "topic": "Grenzflächen zwischen Elektrode und Elektrolyt", "goal": "Widerstände verstehen",
     "covers": ["Impedanz"], "why": "Hier entscheidet sich die Leistung.", "kind": "builds_on", "tags": []},
]
EXPANSION = {"rationale": "Drei Richtungen, die in der Folge nur angerissen wurden.", "nodes": NODES}


def setup(settings, responses=None):
    store = JobStore(settings.db_path)
    service = JobService(settings, store, PromptStore(settings.prompts_dir))
    claude = FakeClaude({"ExpansionResult": [EXPANSION], **(responses or default_responses())})

    def factory(job_dir):
        ctx = load_context(job_dir, settings, claude=claude, tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    return service, Worker(service, factory), claude


async def run_all(service, worker):
    while (job := service.worker.claim_next("main") or service.worker.claim_next("quick")) is not None:
        await worker.run_job(job)


def finished_base(service, title="Festkörperbatterien"):
    return fake_episode(service, "20260101-000000-base", title)


# ---- the expansion job -------------------------------------------------------------------------------


async def test_expand_creates_planned_nodes_edges_and_tags(settings):
    service, worker, claude = setup(settings)
    base = finished_base(service)
    service.graph.create_tag("Batterien", description="Alles rund um Akkus")
    job = service.expand(base["id"], "deepen", hint="Mehr zur Chemie", episode_options={"research_depth": "deep"})
    assert job.kind == "expand" and job.title == "Vertiefen: Festkörperbatterien" and [j.id for j in service.store.list()] == [base["job_id"]]
    await run_all(service, worker)

    done = service.store.get(job.id)
    assert done.status == "done" and done.message == "3 Vorschläge" and done.title == "Vertiefen: Festkörperbatterien"
    (call,) = claude.calls_for("ExpansionResult")
    assert call.model == settings.research_main_model and "WebSearch" in call.tools and "Read" not in call.tools
    names = {t.name for t in call.custom_tools}
    assert {"graph_search", "graph_node", "create_tag", "tag_node"} <= names and "link_nodes" not in names
    assert "Mehr zur Chemie" in call.prompt and "at most 3 web searches" in call.prompt
    assert "Mini of Festkörperbatterien" in call.prompt and "between 3 and 5" in call.prompt
    assert "Batterien (0): Alles rund um Akkus" in call.prompt  # the tag tree

    planned = service.graph.by_origin(job.id)
    assert [n["title"] for n in planned] == ["Dendriten im Detail", "Festelektrolyte", "Grenzflächen"]
    assert all(n["status"] == "planned" for n in planned)
    kinds = {n["title"]: n["kind"] for n in service.graph.children(base["id"])}
    assert kinds == {"Dendriten im Detail": "deepens", "Festelektrolyte": "deepens", "Grenzflächen": "builds_on"}
    edge = service.graph.edge(base["id"], planned[0]["id"])
    assert edge["created_by"] == "plan" and edge["why"] == "Die größte Hürde aus der Folge."
    assert planned[0]["tags"] == ["Batterien", "Dendriten"] and planned[2]["tags"] == []
    assert service.graph.tag("Dendriten")["created_by"] == "agent"
    assert planned[0]["goal"] == "Ursachen verstehen" and planned[0]["covers"] == ["Keimbildung", "Stromdichte"]
    assert planned[0]["options"]["research_depth"] == "deep" and planned[0]["options"]["length"] == "mittel"

    result = service.result(job.id)
    assert result["mode"] == "deepen" and result["nodes"][0]["node_id"] == planned[0]["id"]
    assert (service.job_dir(job.id) / "expand.json").exists()


async def test_broaden_defaults_to_broadens_and_inherits_the_base_options(settings):
    service, worker, claude = setup(settings)
    base_job, _ = submit(service)  # an episode with length=kurz, depth=quick
    base = service.graph.by_job(base_job.id)
    job = service.expand(base["id"], "broaden", count=3, episode_options={"audience": "newcomer"})
    await run_all(service, worker)  # runs the episode job's research too? no: only expand is queued first
    nodes = service.graph.by_origin(job.id)
    assert {n["title"]: service.graph.edge(base["id"], n["id"])["kind"] for n in nodes} == {
        "Dendriten im Detail": "deepens", "Festelektrolyte": "broadens", "Grenzflächen": "builds_on"}
    options = nodes[0]["options"]
    assert (options["length"], options["research_depth"], options["audience"]) == ("kurz", "quick", "newcomer")
    assert "Propose exactly **3** nodes" in claude.calls_for("ExpansionResult")[0].prompt
    assert "broaden" in claude.calls_for("ExpansionResult")[0].prompt.lower()


async def test_expand_from_a_planned_node_uses_goal_and_covers(settings):
    service, worker, claude = setup(settings)
    planned = service.graph.add_node("Geplant", "Ein geplantes Thema", goal="Das Ziel des Knotens",
                                     covers=["Punkt A"], options={"research_depth": "deep", "length": "lang"})
    child = service.graph.add_node("Geplantes Kind", "Kind", goal="Kind-Ziel")
    service.graph.add_edge(planned["id"], child["id"], "deepens", created_by="plan")
    job = service.expand(planned["id"], "deepen")
    await run_all(service, worker)
    prompt = claude.calls_for("ExpansionResult")[0].prompt
    assert "Das Ziel des Knotens" in prompt and "Punkt A" in prompt and "Geplantes Kind" in prompt  # neighbours
    assert service.graph.by_origin(job.id)[0]["options"]["research_depth"] == "deep"  # from the planned node
    assert service.graph.by_origin(job.id)[0]["options"]["length"] == "lang"


async def test_expand_with_tools_and_validation_retry(settings):
    async def first(call):
        await call_tool(call, "create_tag", name="Elektrolyte", description="Ionenleiter", parent="Batterien")
        await call_tool(call, "tag_node", node_id=base["id"], tags=["Elektrolyte"])
        return {**EXPANSION, "nodes": NODES[:2]}  # too few

    service, worker, claude = setup(settings)
    base = finished_base(service)
    service.graph.create_tag("Batterien")
    claude.responses["ExpansionResult"] = [first, EXPANSION]
    job = service.expand(base["id"], "deepen")
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done"
    first_call, second_call = claude.calls_for("ExpansionResult")
    assert "Propose between 3 and 5 nodes (you returned 2)" in second_call.prompt
    assert second_call.resume == "session-1"
    assert service.graph.tag("Elektrolyte")["parent"] == "Batterien"
    log = [json.loads(line) for line in (service.job_dir(job.id) / "log.jsonl").read_text().splitlines()]
    claude_entries = [e for e in log if e["event"] == "claude"]
    assert claude_entries[0]["tools_used"] == ["create_tag", "tag_node"] and claude_entries[0]["problems"]
    assert len(service.graph.by_origin(job.id)) == 3


async def test_expand_fails_cleanly_after_two_bad_answers_and_a_retry_does_not_duplicate(settings):
    service, worker, claude = setup(settings)
    base = finished_base(service)
    claude.responses["ExpansionResult"] = [{**EXPANSION, "nodes": []}, {**EXPANSION, "nodes": []}, EXPANSION]
    job = service.expand(base["id"], "broaden")
    await run_all(service, worker)
    failed = service.store.get(job.id)
    assert failed.status == "failed" and "keine brauchbaren Vorschläge" in failed.error
    assert service.graph.by_origin(job.id) == []
    service.retry(job.id)
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done" and len(service.graph.by_origin(job.id)) == 3
    service.retry(job.id, "expand")  # again from the stage: the earlier nodes are replaced
    claude.responses["ExpansionResult"] = [EXPANSION]
    await run_all(service, worker)
    assert len(service.graph.by_origin(job.id)) == 3 and len(service.graph.nodes()) == 4
    with pytest.raises(JobError, match="Unbekannte Stufe"):
        service.retry(job.id, "script")


def test_expand_validates_its_input(settings):
    service, _, _ = setup(settings)
    base = finished_base(service)
    with pytest.raises(GraphError, match="Unbekannter Knoten"):
        service.expand("nope", "deepen")
    with pytest.raises(JobError, match="Art der Erweiterung"):
        service.expand(base["id"], "sideways")
    with pytest.raises(JobError, match="Anzahl"):
        service.expand(base["id"], "deepen", count=40)
    with pytest.raises(GraphError, match="Ungültige Optionen"):
        service.expand(base["id"], "deepen", episode_options={"research_depth": "extreme"})
    assert [j.id for j in service.store.list(kind=None)] == [base["job_id"]]  # nothing was created


async def test_expand_of_a_deleted_node_fails_with_a_clear_message(settings):
    service, worker, _ = setup(settings)
    planned = service.graph.add_node("Weg", "Weg")
    job = service.expand(planned["id"], "deepen")
    service.graph.delete_node(planned["id"])
    await run_all(service, worker)
    assert "existiert nicht mehr" in service.store.get(job.id).error


# ---- per-node options --------------------------------------------------------------------------------


def test_update_planned_validates_and_merges_options(settings):
    service, _, _ = setup(settings)
    node = service.graph.add_node("A", "Thema A", options={"research_depth": "deep", "length": "lang"})
    updated = service.update_planned(node["id"], title="Neu", goal="Ziel", options={"research_depth": "quick",
                                                                                     "handout": True, "bogus": 1})
    assert updated["title"] == "Neu" and updated["goal"] == "Ziel" and updated["topic"] == "Thema A"
    assert updated["options"]["research_depth"] == "quick" and updated["options"]["length"] == "lang"
    assert updated["options"]["handout"] is True and "bogus" not in updated["options"]
    for bad in ({"research_depth": "extreme"}, {"length": "riesig"}, {"language": "fr"}, {"tts": "azure"},
                {"source_filter": "x"}, {"audience": "alle"}):
        with pytest.raises(GraphError, match="Ungültige Optionen"):
            service.update_planned(node["id"], options=bad)
    assert service.graph.get(node["id"])["options"]["research_depth"] == "quick"  # nothing half-saved
    with pytest.raises(GraphError):
        service.update_planned(node["id"], title="  ")
    job = service.create_planned(node["id"])
    with pytest.raises(GraphError, match="schon eine Folge"):
        service.update_planned(node["id"], title="Zu spät")
    assert service.request(job.id).topic == "Thema A"


def test_create_planned_with_overrides_stores_them_back(settings):
    service, _, _ = setup(settings)
    node = service.graph.add_node("A", "Thema A", options={"research_depth": "quick", "length": "kurz"})
    with pytest.raises(GraphError, match="Ungültige Optionen"):
        service.create_planned(node["id"], options={"research_depth": "extreme"})
    assert service.graph.get(node["id"])["job_id"] is None
    job = service.create_planned(node["id"], options={"research_depth": "deep"})
    options = service.request(job.id).options
    assert options.research_depth == ResearchDepth.deep and options.length == Length.kurz and options.clarify is False
    assert service.graph.get(node["id"])["options"]["research_depth"] == "deep"  # stored back


def test_create_planned_from_uses_each_nodes_own_depth(settings):
    service, _, _ = setup(settings)
    a = service.graph.add_node("A", "Thema A", options={"research_depth": "quick"})
    b = service.graph.add_node("B", "Thema B", options={"research_depth": "deep"})
    c = service.graph.add_node("C", "Thema C")
    service.graph.add_edge(a["id"], b["id"], "builds_on", created_by="plan")
    service.graph.add_edge(b["id"], c["id"], "deepens", created_by="plan")
    jobs = service.create_planned_from(a["id"])
    depths = {service.request(j.id).topic: service.request(j.id).options.research_depth.value for j in jobs}
    assert depths == {"Thema A": "quick", "Thema B": "deep", "Thema C": "medium"}


# ---- the quick lane --------------------------------------------------------------------------------


def test_claim_next_filters_by_kind(settings):
    store = JobStore(settings.db_path)
    store.add("a", "Folge", kind="episode")
    store.add("b", "Erweitern", kind="expand")
    store.add("c", "Plan", kind="plan")
    assert store.claim_next(kinds=("expand",)).id == "b"
    assert store.claim_next(kinds=("expand",)) is None
    assert store.claim_next(exclude=("expand",)).id == "a"
    assert store.claim_next(exclude=("expand",)).id == "c"
    assert store.claim_next() is None
    store.update("a", status="queued")
    assert store.claim_next().id == "a"  # no filter: as before


def test_worker_lanes_pick_their_own_kinds(settings):
    service, worker, _ = setup(settings)
    base = finished_base(service)
    episode, _ = submit(service)
    service.store.update(episode.id, created_at="2000-01-01T00:00:00+00:00")  # older than the others
    expansion = service.expand(base["id"], "deepen")
    plan = service.plan("Ein Gebiet")
    assert [worker.lane_of(j) for j in (episode, expansion, plan)] == ["main", "quick", "main"]
    assert worker.claim_next("quick").id == expansion.id and worker.claim_next("quick") is None
    assert worker.claim_next("main").id == episode.id and worker.claim_next("main").id == plan.id
    assert worker.current_job_id() is None and worker.running_job_ids() == []


async def wait_for(condition, seconds=10.0):
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


async def test_expansion_runs_while_an_episode_is_busy_and_cancel_works_in_both_lanes(settings):
    gate = asyncio.Event()

    async def blocked_plan(call):  # the episode is stuck in its research plan
        await gate.wait()
        from tests.conftest import PLAN
        return PLAN

    async def blocked_expansion(call):
        await gate.wait()
        return EXPANSION

    responses = default_responses()
    responses["ResearchPlan"] = [blocked_plan]
    service, worker, claude = setup(settings, responses)
    base = finished_base(service)
    episode, _ = submit(service)
    service.store.update(episode.id, created_at="2000-01-01T00:00:00+00:00")  # the episode is the older job
    claude.responses["ExpansionResult"] = [EXPANSION, blocked_expansion]
    first = service.expand(base["id"], "deepen")
    runner = asyncio.create_task(worker.run_forever())
    try:
        await wait_for(lambda: service.store.get(first.id).status == "done")
        assert service.store.get(episode.id).status == "running"  # it did not wait behind the episode
        await wait_for(lambda: worker.current_job_id() == episode.id)

        second = service.expand(base["id"], "broaden")  # now blocked in Claude: running in the quick lane
        await wait_for(lambda: second.id in worker.running_job_ids())
        assert worker.running_job_ids() == [episode.id, second.id] and worker.current_job_id() == episode.id
        third = service.expand(base["id"], "deepen")
        await asyncio.sleep(0.2)
        assert service.store.get(third.id).status == "queued"  # one expansion at a time

        await service.cancel(second.id)
        await wait_for(lambda: service.store.get(second.id).status == "cancelled")
        await wait_for(lambda: service.store.get(third.id).status in ("running", "done", "failed"))
        assert service.store.get(episode.id).status == "running"
        await service.cancel(episode.id)
        await wait_for(lambda: service.store.get(episode.id).status == "cancelled")
        assert worker.current_job_id() is None
    finally:
        gate.set()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


def test_interrupted_jobs_of_both_lanes_are_requeued(settings):
    store = JobStore(settings.db_path)
    store.add("a", "Folge")
    store.add("b", "Erweitern", kind="expand")
    store.claim_next()
    store.claim_next(kinds=("expand",))
    assert store.requeue_interrupted() == 2


# ---- the pages and push ---------------------------------------------------------------------------


def test_job_page_and_push_for_an_expansion(web_settings):
    with make_client(web_settings, responses={"ExpansionResult": [EXPANSION], **default_responses()}) as client:
        login(client)
        app = client.app
        service, worker = app.state.service, app.state.worker
        base = finished_base(service)
        job = service.expand(base["id"], "deepen")
        page = client.get(f"/episodes/{job.id}")
        assert page.status_code == 200 and "Vertiefen: Festkörperbatterien" in page.text and "Wartet" in page.text
        assert client.get(f"/episodes/{job.id}/status.json").json()["status"] == "queued"
        asyncio.run(worker.run_job(service.worker.claim_next("quick")))
        page = client.get(f"/episodes/{job.id}")
        assert "3 Vorschläge" in page.text and "Dendriten im Detail" in page.text and "Grenzflächen" in page.text
        assert "baut auf" in page.text and "vertieft" in page.text and "/graph?focus=" in page.text
        assert "Recherche Normal" in page.text  # the depth of each planned node
        assert "Vertiefen" not in client.get("/").text  # expansions are no episodes
        notifier = next(l for l in worker.listeners if isinstance(l, PushNotifier))
        message = notifier.message(service.store.get(job.id), "done")
        assert message["title"] == "🧭 3 Vorschläge für Festkörperbatterien"
        assert message["url"] == f"/graph?focus={base['id']}" and message["tag"] == job.id
        assert "Drei Richtungen" in message["body"]
        service.store.update(job.id, error="Fehler.")
        assert notifier.message(service.store.get(job.id), "failed")["title"].startswith("❌ Fehler: Vertiefen")
        # failed pages render with a retry button
        service.store.update(job.id, status="failed", stage="expand")
        assert "Fortsetzen" in client.get(f"/episodes/{job.id}").text
        # retry from a stage is validated per kind
        assert client.post(f"/episodes/{job.id}/retry", data={"csrf": csrf(client), "from_stage": "expand"}
                           ).status_code == 200
        assert service.store.get(job.id).status == "queued"
