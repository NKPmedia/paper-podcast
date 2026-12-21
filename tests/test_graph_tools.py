import json

import pytest

from app.claude import ToolError
from app.db import JobStore
from app.graph import GraphStore
from app.graph_tools import link_tools, read_tools, tag_tools
from app.claude import ClaudeCall
from tests.conftest import FakeClaude, call_tool


@pytest.fixture
def graph(settings):
    return GraphStore(settings.db_path)


def make_call(*groups):
    return ClaudeCall(prompt="p", cwd=None, tools=[], custom_tools=[t for g in groups for t in g])


def finished(graph, settings, title, research="", **memory):
    job_id = f"2024-{title}"
    JobStore(graph.path).add(job_id, title)
    JobStore(graph.path).update(job_id, status="done")
    d = settings.episodes_dir / job_id
    d.mkdir(parents=True)
    (d / "memory.json").write_text(json.dumps(memory))
    (d / "episode.json").write_text(json.dumps({"title": title}))
    if research:
        (d / "research.md").write_text(research)
    return graph.add_node(title, title, job_id=job_id)


async def test_read_tools(graph, settings):
    tools = read_tools(graph, settings.episodes_dir)
    assert [t.name for t in tools] == ["graph_search", "graph_node", "graph_neighbors", "graph_research", "list_tags"]
    call = make_call(tools)
    a = finished(graph, settings, "Dendriten", research="\n".join(f"line {i}" for i in range(10)),
                 mini_summary="Lithium dendrites explained", reference_summary="- Result A", key_concepts=["dendrites"])
    b = graph.add_node("Natrium", "Natrium-Ionen", goal="Alternative", covers=["Kosten"])
    graph.add_edge(a["id"], b["id"], "broadens", "other chemistry")
    c = graph.add_node("Zink", "Zink")
    graph.add_edge(b["id"], c["id"], "deepens")
    graph.create_tag("Batterien")
    graph.create_tag("Festkörper", parent="Batterien")
    graph.tag_node(a["id"], ["Festkörper"])

    assert (await call_tool(call, "list_tags")).splitlines() == ["- Batterien (0)", "  - Festkörper (1)"]
    found = await call_tool(call, "graph_search", query="lithium")
    assert found == f"{a['id']} · done · Dendriten · Festkörper"
    assert a["id"] in await call_tool(call, "graph_search", tag="Batterien")  # includes sub-tags
    assert await call_tool(call, "graph_search", query="nothing-here") == "No matching nodes."
    with pytest.raises(ToolError, match="Unknown tag"):
        await call_tool(call, "graph_search", tag="Batterie")
    with pytest.raises(ToolError):
        await call_tool(call, "graph_search")

    text = await call_tool(call, "graph_node", node_id=a["id"])
    assert "Lithium dendrites explained" in text and "- Result A" in text and "dendrites" in text
    assert f"{b['id']} · planned · Natrium" in text and "broadens" in text
    planned = await call_tool(call, "graph_node", node_id=b["id"])
    assert "Planned goal: Alternative" in planned and "Kosten" in planned
    with pytest.raises(ToolError, match="Unknown node"):
        await call_tool(call, "graph_node", node_id="nXXXX")

    one = await call_tool(call, "graph_neighbors", node_id=a["id"])
    assert b["id"] in one and c["id"] not in one
    two = await call_tool(call, "graph_neighbors", node_id=a["id"], depth=9)
    assert c["id"] in two and two.splitlines()[1].startswith("d2")
    assert await call_tool(call, "graph_neighbors", node_id=graph.add_node("x", "x")["id"]) == "No neighbours."

    page = await call_tool(call, "graph_research", node_id=a["id"], offset=2, limit=3)
    assert page.splitlines() == ["Lines 3-5 of 10; next: offset=5", "line 2", "line 3", "line 4"]
    assert "; end" in await call_tool(call, "graph_research", node_id=a["id"], offset=8)
    with pytest.raises(ToolError, match="planned"):
        await call_tool(call, "graph_research", node_id=b["id"])
    with pytest.raises(ToolError, match="past the end"):
        await call_tool(call, "graph_research", node_id=a["id"], offset=50)


async def test_search_is_capped(graph, settings):
    call = make_call(read_tools(graph, settings.episodes_dir))
    for i in range(25):
        graph.add_node(f"Ep {i}", "topic")
    lines = (await call_tool(call, "graph_search", query="ep")).splitlines()
    assert len(lines) == 21 and "5 more" in lines[-1]


async def test_tag_tools(graph):
    call = make_call(tag_tools(graph))
    assert not {"delete_tag"} & {t.name for t in call.custom_tools}
    n = graph.add_node("A", "A")
    assert "created" in await call_tool(call, "create_tag", name="Reinforcement Learning", description="RL")
    assert "already exists" in await call_tool(call, "create_tag", name="reinforcement learning")
    assert "Reinforcement Learning › Deep RL" in await call_tool(
        call, "create_tag", name="Deep RL", parent="Reinforcement Learning")
    with pytest.raises(ToolError, match="Unknown parent tag"):
        await call_tool(call, "create_tag", name="X", parent="Nope")
    with pytest.raises(ToolError) as err:
        await call_tool(call, "tag_node", node_id=n["id"], tags=["Reinforcment Learning"])
    assert "Similar existing tags: Reinforcement Learning" in str(err.value) and "create_tag first" in str(err.value)
    assert graph.node_tags(n["id"]) == []  # nothing attached on failure
    assert (await call_tool(call, "tag_node", node_id=n["id"], tags=["reinforcement learning", "Deep RL"])
            ).endswith("Deep RL, Reinforcement Learning")
    assert (await call_tool(call, "untag_node", node_id=n["id"], tags=["Deep RL"])).endswith("Reinforcement Learning")
    with pytest.raises(ToolError):
        await call_tool(call, "tag_node", node_id=n["id"], tags=[])
    with pytest.raises(ToolError, match="Kreis|selbst|Untertag"):
        await call_tool(call, "set_tag_parent", name="Reinforcement Learning", parent="Deep RL")
    await call_tool(call, "rename_tag", name="Deep RL", new_name="Deep Reinforcement Learning")
    await call_tool(call, "describe_tag", name="Deep Reinforcement Learning", description="deep nets")
    assert graph.tag("Deep Reinforcement Learning")["description"] == "deep nets"
    assert "Path is now: Deep Reinforcement Learning" in await call_tool(
        call, "set_tag_parent", name="Deep Reinforcement Learning", parent="")
    assert "Merged" in await call_tool(call, "merge_tags", source="Deep Reinforcement Learning",
                                       target="Reinforcement Learning")
    with pytest.raises(ToolError):
        await call_tool(call, "merge_tags", source="Nope", target="Reinforcement Learning")


async def test_link_tools(graph):
    cur, other, third = (graph.add_node(t, t) for t in ("Cur", "Other", "Third"))
    call = make_call(link_tools(graph, cur["id"]))
    assert "Linked" in await call_tool(call, "link_nodes", other_id=other["id"], kind="deepens", why="w",
                                       direction="from")
    edge = graph.edge(other["id"], cur["id"])
    assert (edge["kind"], edge["created_by"], edge["why"]) == ("deepens", "agent", "w")
    assert "Already linked" in await call_tool(call, "link_nodes", other_id=other["id"], kind="builds_on", why="w",
                                               direction="to")
    await call_tool(call, "link_nodes", other_id=third["id"], kind="builds_on", why="w", direction="to")
    assert graph.edge(cur["id"], third["id"])
    fourth = graph.add_node("Fourth", "Fourth")
    graph.add_edge(third["id"], fourth["id"], "deepens")
    with pytest.raises(ToolError, match="Kreis"):
        await call_tool(call, "link_nodes", other_id=fourth["id"], kind="builds_on", why="w", direction="from")
    for bad in ({"other_id": cur["id"]}, {"other_id": "nZZ"}, {"kind": "mentions"}, {"direction": "up"}, {"why": ""}):
        args = {"other_id": third["id"], "kind": "builds_on", "why": "w", "direction": "to", **bad}
        with pytest.raises(ToolError):
            await call_tool(call, "link_nodes", **args)
    # only agent-created edges can be removed
    graph.add_edge(other["id"], third["id"], "builds_on", created_by="user")
    with pytest.raises(ToolError, match="No agent-created"):
        await call_tool(call, "unlink_nodes", other_id=graph.add_node("U", "U")["id"])
    await call_tool(call, "unlink_nodes", other_id=other["id"])
    assert graph.edge(other["id"], cur["id"]) is None and graph.edge(other["id"], third["id"])


async def test_fake_claude_runs_async_responses_with_tools(graph):
    n = graph.add_node("A", "A")

    async def respond(call):
        await call_tool(call, "create_tag", name="Physik")
        await call_tool(call, "tag_node", node_id=n["id"], tags=["Physik"])
        await call_tool(call, "create_tag", name="Chemie")
        return {"ok": True}

    claude = FakeClaude({"Out": [respond]})
    call = ClaudeCall(prompt="p", cwd=None, tools=[], custom_tools=tag_tools(graph),
                      output_schema={"schema": {"title": "Out"}})
    result = await claude.run(call)
    assert result.structured == {"ok": True} and result.tools_used == ["create_tag", "tag_node"]
    assert graph.node_tags(n["id"]) == ["Physik"]
