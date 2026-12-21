import json

import pytest

from app.db import JobStore
from app.graph import GraphError, GraphStore, wipe_legacy_data


@pytest.fixture
def graph(tmp_path):
    return GraphStore(tmp_path / "db.sqlite")  # no JobStore created beforehand: the jobs table must be made


def node(graph, title, **kw):
    return graph.add_node(title, kw.pop("topic", title), **kw)


def test_node_roundtrip_and_planned_status(graph):
    n = node(graph, "A", goal="g", covers=["x", "y"], sources=["s"], options={"audience": "newcomer"}, origin="job1")
    assert n["id"].startswith("n") and len(n["id"]) == 9
    assert n["status"] == "planned" and n["job_id"] is None
    assert (n["covers"], n["sources"], n["options"], n["tags"]) == (["x", "y"], ["s"], {"audience": "newcomer"}, [])
    assert graph.by_origin("job1")[0]["id"] == n["id"]
    assert graph.update_node(n["id"], goal="new", covers=["z"])["covers"] == ["z"]
    with pytest.raises(GraphError):
        graph.update_node(n["id"], bogus=1)
    with pytest.raises(GraphError):
        graph.update_node("nope", title="x")


def test_status_and_title_come_from_job(graph):
    jobs = JobStore(graph.path)
    jobs.add("j1", "topic")
    n = node(graph, "Planned title")
    assert graph.attach_job(n["id"], "j1")["status"] == "queued"
    assert graph.get(n["id"])["title"] == "Planned title"
    jobs.update("j1", status="done", title="Real title")
    got = graph.by_job("j1")
    assert (got["status"], got["title"]) == ("done", "Real title")
    with pytest.raises(GraphError):
        graph.attach_job(n["id"], "j2")  # already an episode
    other = node(graph, "B")
    with pytest.raises(GraphError):
        graph.attach_job(other["id"], "j1")  # job already has a node
    with pytest.raises(GraphError):
        node(graph, "C", job_id="j1")


def test_edges_rules(graph):
    a, b, c = (node(graph, t) for t in "ABC")
    e = graph.add_edge(a["id"], b["id"], "builds_on", "why", created_by="agent")
    assert (e["src"], e["dst"], e["kind"], e["why"], e["created_by"]) == (a["id"], b["id"], "builds_on", "why", "agent")
    graph.add_edge(b["id"], c["id"], "deepens")
    with pytest.raises(GraphError, match="Kreis"):
        graph.add_edge(c["id"], a["id"], "broadens")
    with pytest.raises(GraphError):
        graph.add_edge(a["id"], a["id"], "builds_on")
    with pytest.raises(GraphError):
        graph.add_edge(a["id"], b["id"], "likes")
    with pytest.raises(GraphError):
        graph.add_edge(a["id"], "nope", "builds_on")
    # mentions ignore the cycle check and never replace a structural edge
    assert graph.add_edge(c["id"], a["id"], "mentions")["kind"] == "mentions"
    assert graph.add_edge(a["id"], b["id"], "mentions")["kind"] == "builds_on"
    # a structural edge replaces a mentions edge (but must not close a cycle)
    with pytest.raises(GraphError):
        graph.add_edge(c["id"], a["id"], "builds_on")
    assert len(graph.edges()) == 3
    assert graph.remove_edge(c["id"], a["id"]) and not graph.remove_edge(c["id"], a["id"])
    graph.add_edge(a["id"], c["id"], "mentions")
    assert graph.add_edge(a["id"], c["id"], "deepens")["kind"] == "deepens"


def test_parents_children_neighborhood(graph):
    a, b, c, d = (node(graph, t) for t in "ABCD")
    graph.add_edge(a["id"], b["id"], "builds_on", "w1")
    graph.add_edge(b["id"], c["id"], "deepens")
    graph.add_edge(c["id"], d["id"], "broadens")
    assert [(p["id"], p["kind"], p["why"]) for p in graph.parents(b["id"])] == [(a["id"], "builds_on", "w1")]
    assert [p["id"] for p in graph.children(b["id"])] == [c["id"]]
    ids = lambda hood: sorted(n["title"] for n in hood["nodes"])  # noqa: E731
    assert ids(graph.neighborhood(b["id"])) == ["A", "B", "C"]
    assert ids(graph.neighborhood(b["id"], 2)) == ["A", "B", "C", "D"]
    assert ids(graph.neighborhood(a["id"], 0)) == ["A"]
    assert len(graph.neighborhood(b["id"])["edges"]) == 2


def test_planned_from_topological_and_delete(graph):
    jobs = JobStore(graph.path)
    jobs.add("j1", "t")
    done = node(graph, "Done")
    graph.attach_job(done["id"], "j1")
    p1, p2, p3 = (node(graph, t) for t in ("P1", "P2", "P3"))
    graph.add_edge(done["id"], p3["id"], "builds_on")
    graph.add_edge(p3["id"], p2["id"], "builds_on")  # p3 must come before p2
    graph.add_edge(p2["id"], p1["id"], "deepens")
    assert [n["title"] for n in graph.planned_from(done["id"])] == ["P3", "P2", "P1"]
    assert [n["title"] for n in graph.planned_from(p2["id"])] == ["P2", "P1"]
    graph.create_tag("T")
    graph.tag_node(p2["id"], ["T"])
    graph.delete_node(p2["id"])
    assert graph.get(p2["id"]) is None
    assert all(p2["id"] not in (e["src"], e["dst"]) for e in graph.edges())
    assert graph.tag("T")["count"] == 0


def test_tag_names_and_idempotence(graph):
    t = graph.create_tag("  Machine   Learning ", "desc")
    assert t["name"] == "Machine Learning"
    assert graph.create_tag("machine learning")["id"] == t["id"]
    assert graph.tag("MACHINE LEARNING")["id"] == t["id"] and graph.tag(t["id"])["name"] == "Machine Learning"
    for bad in ("", "   ", "x" * 61):
        with pytest.raises(GraphError):
            graph.create_tag(bad)
    with pytest.raises(GraphError):
        graph.tag("missing")
    with pytest.raises(GraphError):
        graph.create_tag("X", parent="missing")


def test_tag_hierarchy_and_nodes_with_tag(graph):
    ml = graph.create_tag("Machine Learning")
    rl = graph.create_tag("Reinforcement Learning", parent="Machine Learning")
    crl = graph.create_tag("Continual RL", parent=rl["id"])
    assert crl["path"] == "Machine Learning › Reinforcement Learning › Continual RL"
    assert crl["parent"] == "Reinforcement Learning"
    with pytest.raises(GraphError):
        graph.set_tag_parent("Machine Learning", "Continual RL")
    with pytest.raises(GraphError):
        graph.set_tag_parent("Machine Learning", "Machine Learning")
    a, b = node(graph, "A"), node(graph, "B")
    assert graph.tag_node(a["id"], ["Continual RL", "continual rl"]) == ["Continual RL"]
    graph.tag_node(b["id"], ["Machine Learning"])
    assert [n["title"] for n in graph.nodes_with_tag("Machine Learning")] == ["A", "B"]
    assert [n["title"] for n in graph.nodes_with_tag("Reinforcement Learning")] == ["A"]
    assert graph.nodes()[0]["tags"] == ["Continual RL"]
    with pytest.raises(GraphError):
        graph.tag_node(a["id"], ["Unknown"])
    assert graph.untag_node(a["id"], ["Continual RL", "Unknown"]) == []
    assert graph.set_tag_parent("Continual RL", None)["path"] == "Continual RL"
    graph.describe_tag("Continual RL", "never stops learning")
    assert graph.rename_tag("Continual RL", "Lifelong RL")["description"] == "never stops learning"
    with pytest.raises(GraphError):
        graph.rename_tag("Lifelong RL", "machine learning")


def test_search_tags_finds_similar(graph):
    graph.create_tag("Reinforcement Learning")
    graph.create_tag("Battery Chemistry", "solid-state cells")
    assert graph.search_tags("reinforcement")[0]["name"] == "Reinforcement Learning"
    assert graph.search_tags("Reinforcment Learning")[0]["name"] == "Reinforcement Learning"
    assert graph.search_tags("solid")[0]["name"] == "Battery Chemistry"
    assert graph.search_tags("zzzz") == [] and graph.search_tags("") == []


def test_merge_and_delete_tags(graph):
    top = graph.create_tag("Top")
    src = graph.create_tag("Source", parent="Top")
    kid = graph.create_tag("Kid", parent="Source")
    tgt = graph.create_tag("Target")
    a, b = node(graph, "A"), node(graph, "B")
    graph.tag_node(a["id"], ["Source", "Target"])
    graph.tag_node(b["id"], ["Source"])
    merged = graph.merge_tags("Source", "Target")
    assert merged["count"] == 2 and graph.find_tag("Source") is None
    assert graph.tag("Kid")["parent"] == "Target"
    assert graph.node_tags(a["id"]) == ["Target"]
    with pytest.raises(GraphError):
        graph.merge_tags("Target", "Target")
    # delete: children move to the parent, links go away
    graph.set_tag_parent("Target", "Top")
    graph.delete_tag("Target")
    assert graph.tag("Kid")["parent"] == "Top" and graph.node_tags(b["id"]) == []
    assert top["id"] and kid["id"] and tgt["id"] and src["id"]


def test_merge_into_descendant_keeps_tree_acyclic(graph):
    graph.create_tag("A")
    graph.create_tag("B", parent="A")
    graph.create_tag("C", parent="B")
    graph.merge_tags("A", "C")
    assert graph.tag("C")["path"] == "C"
    assert graph.tag("B")["path"] == "C › B"


def test_wipe_legacy_data(settings):
    marker = settings.data_dir / ".graph-v1"
    marker.unlink()
    jobs = JobStore(settings.db_path)
    jobs.add("20240101-a", "t")
    for name in ("20240101-a", "20240102-b"):
        (settings.episodes_dir / name).mkdir(parents=True)
        (settings.episodes_dir / name / "x.txt").write_text("x")
    (settings.data_dir / "series.json").write_text("{}")
    (settings.data_dir / "series.tmp").write_text("{}")
    assert wipe_legacy_data(settings, jobs) == 2
    assert marker.exists() and not any(settings.episodes_dir.iterdir())
    assert jobs.list(kind=None) == []
    assert not (settings.data_dir / "series.json").exists() and not (settings.data_dir / "series.tmp").exists()
    # second run is a no-op
    jobs.add("new", "t")
    (settings.episodes_dir / "new").mkdir()
    assert wipe_legacy_data(settings, jobs) == 0
    assert jobs.get("new") and (settings.episodes_dir / "new").exists()


def test_wipe_fresh_install_writes_marker(tmp_path):
    from app.config import Settings

    settings = Settings(data_dir=tmp_path / "fresh")
    jobs = JobStore(settings.db_path)
    assert wipe_legacy_data(settings, jobs) == 0
    assert (settings.data_dir / ".graph-v1").exists()
    assert json.dumps({}) == "{}"
