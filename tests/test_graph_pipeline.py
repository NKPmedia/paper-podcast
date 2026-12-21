"""The knowledge graph in the episode pipeline: submit, planned nodes, neighbour context, tagging, wipe."""

import json

import pytest

from app import graph_context
from app.db import JobStore
from app.graph import GraphError
from app.jobs import JobService
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth
from app.prompts import PromptStore
from app.web import create_app
from tests.conftest import FakeClaude, MEMORY, call_tool, default_responses, make_script
from tests.test_library import make_service, run_and_finish, submit


def node_of(service, job):
    return service.graph.by_job(job.id)


def fake_episode(service, name, title, status="done", reference="", research=True):
    """A finished episode made of files only: job row, memory, research notes and one paper."""
    job_dir = service.settings.episodes_dir / name
    (job_dir / "papers").mkdir(parents=True)
    (job_dir / "episode.json").write_text(json.dumps({"title": title, "created_at": "2026-01-01T00:00:00"}))
    (job_dir / "memory.json").write_text(json.dumps({
        "mini_summary": f"Mini of {title}", "reference_summary": reference or f"Reference of {title}",
        "key_concepts": ["k"], "follow_ups": []}))
    if research:
        (job_dir / "research.md").write_text(f"# {title}\n\nNotes")
    (job_dir / "papers" / "p1.md").write_text(f"# Paper of {title}\n\ntext")
    (job_dir / "papers" / "p1.appendix.md").write_text("# Appendix\n")
    service.store.add(name, title)
    service.store.update(name, status=status, title=title)
    return service.graph.add_node(title, title, job_id=name)


# ---- submit, planned nodes, delete ----------------------------------------------------------------


def test_submit_creates_node_and_parent_edges(settings):
    service = make_service(settings)
    first, _ = submit(service, topic="Festkörperbatterien " + "x" * 200)
    parent = node_of(service, first)
    assert parent["status"] == "queued" and len(parent["title"]) == 120 and parent["topic"].startswith("Festk")

    second, _ = submit(service, topic="Dendriten", parents=[(parent["id"], "deepens")])
    node = node_of(service, second)
    (edge,) = service.graph.parents(node["id"])
    assert (edge["id"], edge["kind"], edge["created_by"], edge["why"]) == (parent["id"], "deepens", "user", "")


def test_submit_attaches_to_a_planned_node(settings):
    service = make_service(settings)
    base, _ = submit(service)
    base_node = node_of(service, base)
    planned = service.graph.add_node("Geplant", "Das geplante Thema", goal="Ziel")
    service.graph.add_edge(base_node["id"], planned["id"], "broadens", created_by="plan")

    job, _ = submit(service, topic="Das geplante Thema", node_id=planned["id"], parents=[(base_node["id"], "deepens")])
    node = service.graph.get(planned["id"])
    assert node["job_id"] == job.id and service.graph.by_job(job.id)["id"] == planned["id"]
    assert node["goal"] == "Ziel"
    (edge,) = service.graph.parents(planned["id"])
    assert edge["kind"] == "deepens" and edge["created_by"] == "user"  # the user's choice replaces the plan's
    assert len(service.graph.nodes()) == 2  # no extra node


def test_invalid_parents_leave_nothing_behind(settings):
    service = make_service(settings)
    first, _ = submit(service)
    request = EpisodeRequest(topic="Neu", options=EpisodeOptions(length=Length.kurz))
    before = (len(service.store.list(1000, kind=None)), len(list(settings.episodes_dir.iterdir())), len(service.graph.nodes()))

    with pytest.raises(GraphError, match="Unbekannter Knoten"):
        service.submit(request, parents=[("nope", "builds_on")])
    with pytest.raises(GraphError, match="Verbindungsart"):
        service.submit(request, parents=[(node_of(service, first)["id"], "mentions")])
    planned = service.graph.add_node("Geplant", "Thema")
    child = service.graph.add_node("Kind", "Kind-Thema")
    service.graph.add_edge(planned["id"], child["id"], "builds_on")
    with pytest.raises(GraphError, match="Kreis"):  # the planned node would build on its own child
        service.submit(request, node_id=planned["id"], parents=[(node_of(service, first)["id"], "builds_on"),
                                                               (child["id"], "builds_on")])
    with pytest.raises(GraphError, match="Unbekannter Knoten"):
        service.submit(request, node_id="nope")
    with pytest.raises(GraphError, match="schon eine Folge"):
        service.submit(request, node_id=node_of(service, first)["id"])

    assert (len(service.store.list(1000, kind=None)), len(list(settings.episodes_dir.iterdir())),
            len(service.graph.nodes())) == (before[0], before[1], before[2] + 2)  # only the two planned nodes
    assert service.graph.get(planned["id"])["job_id"] is None
    assert service.graph.parents(planned["id"]) == []  # the edge added before the failure was rolled back


def test_delete_removes_the_node(settings):
    service = make_service(settings)
    first, _ = submit(service)
    second, _ = submit(service, parents=[(node_of(service, first)["id"], "builds_on")])
    service.store.update(second.id, status="done")
    service.delete(second.id)
    assert service.graph.by_job(second.id) is None and service.graph.edges() == []
    assert [n["job_id"] for n in service.graph.nodes()] == [first.id]


def test_create_planned_and_planned_from_follow_the_graph(settings):
    service = make_service(settings)
    graph = service.graph
    a = graph.add_node("A", "Thema A", goal="Ziel A", options={"length": "kurz", "audience": "newcomer",
                                                              "handout": True, "bogus": 1})
    b = graph.add_node("B", "Thema B")
    c = graph.add_node("C", "Thema C")
    d = graph.add_node("D", "Thema D")
    graph.add_edge(a["id"], b["id"], "builds_on", created_by="plan")
    graph.add_edge(b["id"], c["id"], "deepens", created_by="plan")
    graph.add_edge(a["id"], d["id"], "broadens", created_by="plan")

    jobs = service.create_planned_from(a["id"])
    topics = [service.request(j.id).topic for j in jobs]
    assert topics[0] == "Thema A" and topics.index("Thema B") < topics.index("Thema C") and len(topics) == 4
    first = service.request(jobs[0].id).options
    assert first.length == Length.kurz and first.audience.value == "newcomer" and first.handout
    assert first.clarify is False and first.research_depth == ResearchDepth.medium  # defaults fill the rest
    assert all(graph.get(n["id"])["job_id"] for n in (a, b, c, d))
    assert [graph.get(n["id"])["job_id"] for n in (a, b)] == [jobs[0].id, jobs[topics.index("Thema B")].id]
    with pytest.raises(GraphError, match="schon eine Folge"):
        service.create_planned(a["id"])
    assert service.create_planned_from(a["id"]) == []  # nothing planned is left

    e = graph.add_node("E", "Thema E")
    service.remove_planned(e["id"])
    assert graph.get(e["id"]) is None
    with pytest.raises(GraphError, match="Nur geplante"):
        service.remove_planned(a["id"])


# ---- neighbour context and the neighbors/ copy ----------------------------------------------------------


def test_neighbor_context_and_copy(settings):
    service = make_service(settings)
    graph = service.graph
    parent = fake_episode(service, "20260101-000000-eltern", "Eltern", reference="Relay race analogy")
    planned_parent = graph.add_node("Noch nicht", "T", goal="Später")
    sibling = fake_episode(service, "20260102-000000-geschwister", "Geschwister")
    child_plan = graph.add_node("Kommt noch", "Kind", goal="Das Kind-Ziel", covers=["a"])
    job, job_dir = submit(service, topic="Neu", parents=[(parent["id"], "deepens"), (planned_parent["id"], "builds_on")])
    me = node_of(service, job)
    graph.add_edge(parent["id"], sibling["id"], "builds_on")
    graph.add_edge(sibling["id"], me["id"], "mentions")  # mentions never count as context
    graph.add_edge(me["id"], child_plan["id"], "builds_on", created_by="plan")
    graph.update_node(me["id"], goal="Mein Ziel", covers=["x"])
    graph.create_tag("Batterien")
    graph.tag_node(me["id"], ["Batterien"])

    copied = graph_context.snapshot_neighbors(job_dir, settings, graph)
    assert copied == [{"node_id": parent["id"], "job_id": "20260101-000000-eltern",
                       "files": ["research.md", "papers/p1.appendix.md", "papers/p1.md"]}]
    base = job_dir / "neighbors" / parent["id"]
    assert (base / "research.md").read_text().startswith("# Eltern") and (base / "papers" / "p1.md").exists()

    context = graph_context.neighbor_context(settings, graph, job.id)
    by_id = {p["id"]: p for p in context["parents"]}
    done, open_ = by_id[parent["id"]], by_id[planned_parent["id"]]
    assert done["kind"] == "deepens" and done["finished"] and done["reference"] == "Relay race analogy"
    assert done["mini"] == "Mini of Eltern" and done["research"] == f"neighbors/{parent['id']}/research.md"
    assert {"file": f"neighbors/{parent['id']}/papers/p1.md", "title": "Paper of Eltern"} in done["papers"]
    assert not open_["finished"] and open_["goal"] == "Später" and "reference" not in open_
    assert [s["title"] for s in context["siblings"]] == ["Geschwister"]
    assert context["planned_children"][0]["goal"] == "Das Kind-Ziel" and context["children"] == []
    assert context["own"]["goal"] == "Mein Ziel" and context["tags"] == ["Batterien"]
    assert graph_context.neighbor_context(settings, graph, "unknown-job")["parents"] == []


def test_snapshot_takes_four_parents_and_prefers_builds_on_and_deepens(settings):
    service = make_service(settings)
    broad = [fake_episode(service, f"2026010{i}-000000-b{i}", f"Breit {i}") for i in (1, 2, 3)]
    close = [fake_episode(service, f"2026011{i}-000000-c{i}", f"Nah {i}") for i in (1, 2, 3)]
    parents = [(n["id"], "broadens") for n in broad] + [(n["id"], "builds_on" if i else "deepens")
                                                       for i, n in enumerate(close)]
    job, job_dir = submit(service, parents=parents)
    (job_dir / "neighbors").mkdir()
    (job_dir / "neighbors" / "stale.txt").write_text("old")

    copied = graph_context.snapshot_neighbors(job_dir, settings, service.graph)
    ids = [c["node_id"] for c in copied]
    assert set(ids[:3]) == {n["id"] for n in close} and ids[3] in {n["id"] for n in broad}
    assert not (job_dir / "neighbors" / "stale.txt").exists()  # refreshed
    assert len(list((job_dir / "neighbors").iterdir())) == 4
    assert graph_context.snapshot_neighbors(settings.episodes_dir / "x", settings, service.graph) == []


# ---- prompts --------------------------------------------------------------------------------------------


async def test_prompts_use_parents_planned_children_and_own_goal(settings):
    service = make_service(settings)
    first, _ = submit(service)
    await run_and_finish(service, first, FakeClaude(default_responses()))
    first_node = node_of(service, first)
    planned = service.graph.add_node("Das Dendriten-Problem", "Dendriten", goal="Verstehen, woran es noch hakt.",
                                     covers=["Dendriten"],
                                     options={"length": "kurz", "research_depth": "quick"})

    second, second_dir = submit(service, topic="Natrium", parents=[(first_node["id"], "deepens")])
    service.graph.add_edge(node_of(service, second)["id"], planned["id"], "builds_on", created_by="plan")
    claude = FakeClaude(default_responses())
    await run_and_finish(service, second, claude)

    plan_call = claude.calls_for("ResearchPlan")[0]
    assert "relay race" in plan_call.prompt and "goes deeper into" in plan_call.prompt
    assert f"neighbors/{first_node['id']}/research.md" in plan_call.prompt
    assert f"neighbors/{first_node['id']}/papers/" in plan_call.prompt and "Das Dendriten-Problem" in plan_call.prompt
    assert plan_call.tools == ["Read"]
    assert {t.name for t in plan_call.custom_tools} == {"graph_search", "graph_node", "graph_neighbors",
                                                        "graph_research", "list_tags"}
    assert "Earlier episodes this one builds on" in claude.calls_for("ResearchResult")[0].prompt
    script_call = claude.calls_for("Script")[0]
    assert "relay race" in script_call.prompt and "Open with a short recap" in script_call.prompt
    assert "Verstehen, woran es noch hakt." in script_call.prompt and 'points to the first of them, "Das Dendriten-Problem"' in script_call.prompt
    assert {t.name for t in script_call.custom_tools} >= {"graph_search", "graph_research"}
    assert f"`{first.id}`" in script_call.prompt  # the ID to list in episode_references
    assert (second_dir / "neighbors" / first_node["id"] / "research.md").exists()

    # The planned node, once produced, knows its own goal and its finished parent.
    third = service.create_planned(planned["id"])
    claude = FakeClaude(default_responses())
    await run_and_finish(service, third, claude)
    prompt = claude.calls_for("Script")[0].prompt
    assert "This episode is a planned node" in prompt and "Verstehen, woran es noch hakt." in prompt
    assert f"`{second.id}`" in prompt  # its parent, the episode just made


async def test_episode_without_parents_gets_no_graph_section(settings):
    service = make_service(settings)
    job, _ = submit(service)
    claude = FakeClaude(default_responses())
    await run_and_finish(service, job, claude)
    for schema in ("ResearchPlan", "Script"):
        assert "knowledge graph" not in claude.calls_for(schema)[0].prompt.replace("read-only tools", "")


# ---- memory stage: tags, links, mentions --------------------------------------------------------------


async def test_memory_stage_tags_and_links_through_tools(settings):
    service = make_service(settings)
    other, _ = submit(service, topic="Andere Folge")
    await run_and_finish(service, other, FakeClaude(default_responses()))
    other_node = node_of(service, other)
    service.graph.create_tag("Energie", "Energy topics")
    job, job_dir = submit(service, topic="Batterien")
    node = node_of(service, job)
    seen = {}

    async def memory(call):
        seen["tools"] = {t.name for t in call.custom_tools}
        seen["prompt"] = call.prompt
        await call_tool(call, "create_tag", name="Festkörperbatterien", description="Solid-state cells",
                        parent="Energie")
        await call_tool(call, "tag_node", node_id=node["id"], tags=["Festkörperbatterien", "Energie"])
        await call_tool(call, "link_nodes", other_id=other_node["id"], kind="broadens", direction="from",
                        why="Neighbouring topic.")
        return MEMORY

    responses = default_responses()
    responses["EpisodeMemory"] = [memory]
    await run_and_finish(service, job, FakeClaude(responses))

    assert {"graph_search", "create_tag", "tag_node", "merge_tags", "link_nodes", "unlink_nodes"} <= seen["tools"]
    assert "Energie (0): Energy topics" in seen["prompt"] and f"`{node['id']}`" in seen["prompt"] and "3 to 8 tags" in seen["prompt"]
    assert service.graph.node_tags(node["id"]) == ["Energie", "Festkörperbatterien"]
    assert service.graph.tag("Festkörperbatterien")["parent"] == "Energie"
    (edge,) = service.graph.parents(node["id"])
    assert (edge["id"], edge["kind"], edge["created_by"]) == (other_node["id"], "broadens", "agent")
    log = [json.loads(line) for line in (job_dir / "log.jsonl").read_text().splitlines()]
    entry = next(e for e in log if e["event"] == "claude" and e["stage"] == "memory")
    assert entry["tools_used"] == ["create_tag", "tag_node", "link_nodes"]
    assert not any(e["event"] == "fallback_tags" for e in log)


async def test_memory_stage_adds_mentions_and_fallback_tags(settings):
    service = make_service(settings)
    first, _ = submit(service)
    await run_and_finish(service, first, FakeClaude(default_responses()))
    script = make_script(words_per_line=4)
    script["episode_references"] = [{"id": first.id, "how": "Greift die Dendriten auf."}]
    second, second_dir = submit(service, topic="Etwas anderes")
    await run_and_finish(service, second, FakeClaude(default_responses(script)))

    first_node, second_node = node_of(service, first), node_of(service, second)
    edge = service.graph.edge(first_node["id"], second_node["id"])
    assert (edge["kind"], edge["created_by"], edge["why"]) == ("mentions", "auto", "Greift die Dendriten auf.")
    assert service.graph.node_tags(second_node["id"]) == ["dendrites", "solid electrolyte"]  # key concepts
    assert "fallback_tags" in (second_dir / "log.jsonl").read_text()
    assert service.graph.node_tags(first_node["id"]) == ["dendrites", "solid electrolyte"]  # same vocabulary

    # A structural edge is never replaced by a mention.
    third, _ = submit(service, topic="Dritte", parents=[(first_node["id"], "builds_on")])
    await run_and_finish(service, third, FakeClaude(default_responses(script)))
    assert service.graph.edge(first_node["id"], node_of(service, third)["id"])["kind"] == "builds_on"


async def test_memory_stage_survives_a_broken_tool_flow(settings):
    service = make_service(settings)
    job, job_dir = submit(service)

    async def memory(call):
        with pytest.raises(Exception):
            await call_tool(call, "tag_node", node_id="nope", tags=["x"])
        return MEMORY

    responses = default_responses()
    responses["EpisodeMemory"] = [memory]
    await run_and_finish(service, job, FakeClaude(responses))
    assert (job_dir / "memory.json").exists()


# ---- wipe at app start -------------------------------------------------------------------------------


def test_app_start_wipes_legacy_data_once(settings):
    marker = settings.data_dir / ".graph-v1"
    marker.unlink()
    old = settings.episodes_dir / "20250101-000000-alt"
    old.mkdir(parents=True)
    (old / "episode.mp3").write_bytes(b"x")
    (settings.data_dir / "series.json").write_text("{}")
    JobStore(settings.db_path).add(old.name, "Alt")

    app = create_app(settings, start_worker=False)
    assert not old.exists() and not (settings.data_dir / "series.json").exists()
    assert marker.exists() and app.state.service.store.list(1000, kind=None) == []

    again = settings.episodes_dir / "20260101-000000-neu"
    again.mkdir()
    create_app(settings, start_worker=False)
    assert again.exists()  # with the marker present nothing is deleted


def test_new_episode_form_passes_the_parent_to_the_graph(settings):
    from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401
    from app.auth import hash_password

    web = settings.model_copy(update={"web_password_hash": hash_password("richtig-langes-passwort"),
                                      "cookie_secure": False})
    with make_client(web) as client:
        login(client)
        graph = client.app.state.service.graph
        base = graph.add_node("Basis", "Basis-Thema")
        response = client.post("/episodes", data={"csrf": csrf(client), "topic": "Mehr dazu", "parent": base["id"],
                                                  "kind": "deepens"})
        node = graph.by_job(response.url.path.rsplit("/", 1)[1])
        (edge,) = graph.parents(node["id"])
        assert (edge["id"], edge["kind"]) == (base["id"], "deepens")

        response = client.post("/episodes", data={"csrf": csrf(client), "topic": "Falsch", "parent": "nope"},
                               follow_redirects=False)
        assert response.headers["location"] == "/new" and len(graph.nodes()) == 2
