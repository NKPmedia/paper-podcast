"""Regression tests for the review fixes: queue order, upcoming children, plan/expand replacement, pending
revisions, parents beyond the library limit, stale neighbour files and ``GraphStore.detach_job``."""

import json

import pytest

from app import graph_context, library
from app.db import JobStore
from app.graph import GraphError
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth
from app.pipeline import load_context, run_pipeline
from app.pipeline import proposals
from tests.conftest import FakeClaude, FakeTTS, default_responses, make_script, mock_downloads
from tests.test_expand import NODES, EXPANSION, finished_base, run_all, setup
from tests.test_graph_plan import FORM, part, plan_of, plan_setup, with_base
from tests.test_graph_pipeline import fake_episode, node_of
from tests.test_library import make_service, run_and_finish, submit


# ---- 1. queue order -------------------------------------------------------------------------------


def test_claim_next_follows_insertion_order_within_the_same_second(settings):
    store = JobStore(settings.db_path)
    store.add("z-parent", "Eltern")
    store.add("a-child", "Kind")
    with store._connect() as conn:
        conn.execute("UPDATE jobs SET created_at = '2026-01-01T00:00:00'")
    assert store.claim_next().id == "z-parent"
    assert store.claim_next().id == "a-child"


# ---- 2. upcoming children -------------------------------------------------------------------------


def test_every_unfinished_child_is_an_upcoming_child(settings):
    service = make_service(settings)
    graph = service.graph
    parent = fake_episode(service, "20260101-000000-eltern", "Eltern")
    job, _ = submit(service, topic="Ich", parents=[(parent["id"], "builds_on")])
    me = node_of(service, job)
    kids = {}
    for status in ("planned", "queued", "running", "waiting", "failed"):
        child = graph.add_node(f"Kind {status}", "T", goal=f"Ziel {status}", covers=["c"], origin="x")
        if status != "planned":
            service.store.add(f"job-{status}", status)
            service.store.update(f"job-{status}", status=status)
            graph.attach_job(child["id"], f"job-{status}")
        graph.add_edge(me["id"], child["id"], "deepens", created_by="plan")
        kids[status] = child
    context = graph_context.neighbor_context(settings, graph, job.id)
    assert sorted(c["title"] for c in context["planned_children"]) == sorted(f"Kind {s}" for s in kids)
    queued = next(c for c in context["planned_children"] if c["title"] == "Kind queued")
    assert queued["goal"] == "Ziel queued" and queued["covers"] == ["c"] and queued["kind"] == "deepens"
    assert context["children"] == []


# ---- 3. plan revision / expansion retry keep the user's work --------------------------------------


def test_remove_planned_keeps_touched_nodes_and_carries_options(settings):
    service = make_service(settings)
    graph = service.graph
    base = graph.add_node("Basis", "B")
    plain = graph.add_node("Schlicht", "S", origin="o", options={"research_depth": "deep"})
    user_edge = graph.add_node("Mit Kante", "K", origin="o")
    with_child = graph.add_node("Mit Kind", "C", origin="o")
    other = graph.add_node("Fremd", "F")
    graph.add_edge(base["id"], plain["id"], "builds_on", created_by="plan")
    graph.add_edge(base["id"], user_edge["id"], "builds_on", created_by="plan")
    graph.add_edge(other["id"], user_edge["id"], "mentions")  # a user's edge
    graph.add_edge(base["id"], with_child["id"], "builds_on", created_by="plan")
    graph.add_edge(with_child["id"], other["id"], "builds_on", created_by="plan")  # a child outside the set
    graph.tag_node(plain["id"], [graph.create_tag("Alt")["name"]])

    result = proposals.remove_planned(graph, "o", base["id"])
    assert {n["title"] for n in result.kept} == {"Mit Kante", "Mit Kind"} and int(result) == 1
    assert graph.get(plain["id"]) is None and graph.get(user_edge["id"]) and graph.get(with_child["id"])

    new = graph.add_node("  schlicht ", "neu", options={"research_depth": "quick"})
    new = result.carry_over(graph, new)
    assert new["options"] == {"research_depth": "deep"} and new["tags"] == ["Alt"]


async def test_plan_revision_keeps_touched_nodes_and_carries_options_and_tags(settings):
    service, worker, claude = plan_setup(settings, with_base())
    base = finished_base(service)
    job = service.plan("Festkörperbatterien verstehen", base["id"], count=4, episode_options=FORM)
    await run_all(service, worker)
    ionen, dendriten, natrium, ausblick = service.graph.by_origin(job.id)
    service.graph.update_node(dendriten["id"], options={**dendriten["options"], "research_depth": "deep"})
    service.graph.create_tag("Extra")
    service.graph.tag_node(dendriten["id"], ["Extra"])
    service.graph.add_edge(natrium["id"], service.graph.add_node("Meins", "M")["id"], "builds_on")  # user's child
    produced = service.create_planned(ionen["id"])
    service.store.update(produced.id, status="cancelled")

    claude.responses["GraphPlanResult"] = [plan_of(
        part("  das dendriten-problem ", builds_on=[], links=[ionen["id"]], kind="deepens"),
        part("Robotik", builds_on=[1], kind="broadens"))]
    service.revise_plan(job.id, "Mehr Robotik")
    await run_all(service, worker)

    call = claude.calls_for("GraphPlanResult")[-1]
    assert "Parts of this plan that already exist" in call.prompt
    assert f"`{natrium['id']}`" in call.prompt.split("Parts of this plan that already exist")[1].split("# The library")[0]
    nodes = service.graph.by_origin(job.id)
    assert service.graph.get(natrium["id"]) is not None and service.graph.get(ausblick["id"]) is None
    neu = next(n for n in nodes if n["title"].startswith("  das") or n["title"].lower().startswith("das dendriten"))
    assert neu["id"] != dendriten["id"] and neu["options"]["research_depth"] == "deep"
    assert "Extra" in neu["tags"] and "Batterien" in neu["tags"]
    assert {f["node_id"] for f in service.result(job.id)["fixed"]} == {ionen["id"], natrium["id"]}


async def test_expand_retry_keeps_touched_nodes_and_carries_options(settings):
    service, worker, claude = setup(settings)
    base = finished_base(service)
    job = service.expand(base["id"], "deepen")
    await run_all(service, worker)
    first, second, third = service.graph.by_origin(job.id)
    service.graph.update_node(second["id"], options={"research_depth": "deep"})
    service.graph.tag_node(second["id"], [service.graph.create_tag("Mein Tag")["name"]])
    mine = service.graph.add_node("Meins", "M")
    service.graph.add_edge(first["id"], mine["id"], "builds_on")  # the user builds on the first proposal

    claude.responses["ExpansionResult"] = [EXPANSION]
    service.retry(job.id, "expand")
    await run_all(service, worker)
    ids = [n["id"] for n in service.graph.by_origin(job.id)]
    assert first["id"] in ids and second["id"] not in ids and third["id"] not in ids
    new_second = next(n for n in service.graph.by_origin(job.id) if n["title"] == second["title"])
    assert new_second["options"]["research_depth"] == "deep" and "Mein Tag" in new_second["tags"]
    assert sum(n["title"] == first["title"] for n in service.graph.by_origin(job.id)) == 2  # kept + new proposal
    prompt = claude.calls_for("ExpansionResult")[-1].prompt
    assert f"`{first['id']}`" in prompt  # listed as an existing child of the base
    assert [k["node_id"] for k in service.result(job.id)["kept"]] == [first["id"]]


# ---- 4. pending revisions are always shown --------------------------------------------------------


async def test_pending_revision_without_a_previous_plan_is_shown_and_applied(settings):
    bad = plan_of(part("Nur eine"))  # count=4 → fails validation twice, no graph_plan.json
    service, worker, claude = plan_setup(settings, bad)
    claude.responses["GraphPlanResult"] = [bad, bad]
    base = finished_base(service)
    job = service.plan("Festkörperbatterien verstehen", base["id"], count=4, episode_options=FORM)
    await run_all(service, worker)
    assert service.store.get(job.id).status == "failed"
    request_path = service.job_dir(job.id) / "plan_request.json"
    request = json.loads(request_path.read_text())
    request["revisions"].append({"instruction": "Bitte ohne Natrium", "at": "t", "applied": False})
    request_path.write_text(json.dumps(request))

    claude.responses["GraphPlanResult"] = [with_base()]
    service.retry(job.id)
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done"
    assert "Bitte ohne Natrium" in claude.calls_for("GraphPlanResult")[-1].prompt
    assert json.loads(request_path.read_text())["revisions"][0]["applied"] is True


# ---- 5. parents beyond the library limit ----------------------------------------------------------


def test_library_entries_include_requested_old_episodes(settings, monkeypatch):
    service = make_service(settings)
    fake_episode(service, "20260101-000000-alt", "Alt")
    fake_episode(service, "20260102-000000-neu", "Neu")
    monkeypatch.setattr(library, "MAX_EPISODES", 1)
    assert [e["id"] for e in library.entries(settings.episodes_dir)] == ["20260102-000000-neu"]
    both = library.entries(settings.episodes_dir, include=["20260101-000000-alt"])
    assert [e["id"] for e in both] == ["20260102-000000-neu", "20260101-000000-alt"]
    job_dir = settings.episodes_dir / "20260103-000000-job"
    job_dir.mkdir()
    library.snapshot(job_dir, settings.episodes_dir, include=["20260101-000000-alt"])
    assert (job_dir / "library" / "20260101-000000-alt.md").exists()


async def test_script_accepts_an_old_parent_outside_the_newest_episodes(settings, monkeypatch):
    service = make_service(settings)
    parent = fake_episode(service, "20260101-000000-alt", "Alt")
    fake_episode(service, "20260102-000000-neu", "Neu")
    monkeypatch.setattr(library, "MAX_EPISODES", 1)
    job, job_dir = submit(service, topic="Kind", parents=[(parent["id"], "builds_on")])
    data = make_script(words_per_line=4)
    data["episode_references"] = [{"id": "20260101-000000-alt", "how": "baut darauf auf"}]
    claude = FakeClaude(default_responses(data))
    await run_and_finish(service, job, claude)
    assert (job_dir / "library" / "20260101-000000-alt.md").exists()
    assert json.loads((job_dir / "memory.json").read_text())["references"][0]["id"] == "20260101-000000-alt"


# ---- 6. stale neighbour paths on resume -----------------------------------------------------------


async def test_retry_from_script_refreshes_neighbours_finished_later(settings):
    service = make_service(settings)
    parent = fake_episode(service, "20260101-000000-eltern", "Eltern", status="running")
    job, job_dir = submit(service, topic="Kind", parents=[(parent["id"], "builds_on")])
    claude = FakeClaude(default_responses())
    await run_and_finish(service, job, claude)  # the parent was unfinished: nothing was copied
    assert not (job_dir / "neighbors").exists()

    service.store.update("20260101-000000-eltern", status="done")  # the parent finishes afterwards
    context = graph_context.neighbor_context(settings, service.graph, job.id)
    assert context["parents"][0]["research"] == "" and context["parents"][0]["papers"] == []  # not copied yet

    claude.responses["Script"] = [make_script(words_per_line=4)]
    claude.responses["EpisodeMemory"] = default_responses()["EpisodeMemory"]
    ctx = load_context(job_dir, settings, claude=claude, tts=FakeTTS())
    ctx.download_options = mock_downloads()
    await run_pipeline(ctx, from_stage="script")
    prompt = claude.calls_for("Script")[-1].prompt
    rel = f"neighbors/{parent['id']}/research.md"
    assert rel in prompt and (job_dir / rel).exists()


# ---- 7. detach_job --------------------------------------------------------------------------------


def test_detach_job_turns_an_episode_back_into_a_planned_node(settings):
    service = make_service(settings)
    graph = service.graph
    node = fake_episode(service, "20260101-000000-folge", "Folge")
    child = graph.add_node("Kind", "K")
    graph.add_edge(node["id"], child["id"], "builds_on")
    graph.create_tag("T")
    graph.tag_node(node["id"], ["T"])
    detached = graph.detach_job(node["id"], options={"research_depth": "deep"}, title=" Neuer Titel ")
    assert detached["job_id"] is None and detached["status"] == "planned" and detached["title"] == "Neuer Titel"
    assert detached["options"] == {"research_depth": "deep"} and detached["tags"] == ["T"]
    assert graph.edge(node["id"], child["id"]) is not None and graph.by_job("20260101-000000-folge") is None
    with pytest.raises(GraphError):
        graph.detach_job(node["id"])  # already planned
    with pytest.raises(GraphError):
        graph.detach_job("unbekannt")
    again = graph.attach_job(node["id"], "20260101-000000-folge")  # can be produced again
    assert again["job_id"] == "20260101-000000-folge"


# ---- 8. deleting an episode keeps the branch connected ------------------------------------------


def test_deleting_an_episode_that_others_build_on_keeps_its_node_as_planned(settings):
    service = make_service(settings)
    graph = service.graph
    job, job_dir = submit(service, topic="Grundlagen")
    service.store.update(job.id, status="failed")
    node = node_of(service, job)
    child = graph.add_node("Vertiefung", "Mehr dazu")
    graph.add_edge(node["id"], child["id"], "deepens")

    kept = service.delete(job.id)

    assert kept["id"] == node["id"] and kept["status"] == "planned" and kept["job_id"] is None
    assert kept["options"]["research_depth"] == "quick"  # the episode's own options stay with the node
    assert [p["id"] for p in graph.parents(child["id"])] == [node["id"]]
    assert service.store.get(job.id) is None and not job_dir.exists()


def test_deleting_a_standalone_episode_removes_its_node(settings):
    service = make_service(settings)
    job, _ = submit(service, topic="Allein")
    service.store.update(job.id, status="failed")
    node = node_of(service, job)
    assert service.delete(job.id) is None
    assert service.graph.get(node["id"]) is None


# ---- 9. a broken result never stops a worker lane --------------------------------------------------


async def test_a_failure_while_finishing_fails_the_job_not_the_lane(settings):
    from app.jobs import Worker

    service = make_service(settings)
    job, job_dir = submit(service, topic="Kaputt")
    worker = Worker(service, context_factory=lambda d: load_context(
        d, settings, claude=FakeClaude(default_responses()), tts=FakeTTS(), graph=service.graph))

    async def no_stages(ctx, progress=None, from_stage=None, kind="episode"):
        (ctx.job_dir / "episode.json").write_text("{not json")

    import app.jobs as jobs_module
    original, jobs_module.run_pipeline = jobs_module.run_pipeline, no_stages
    try:
        await worker.run_job(service.store.claim_next())
    finally:
        jobs_module.run_pipeline = original
    assert service.store.get(job.id).status == "failed"
    assert worker.running_job_ids() == []
