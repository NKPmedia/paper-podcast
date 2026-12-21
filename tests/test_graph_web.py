"""The knowledge graph in the web UI: /graph, /graph.json, node actions, tags page, episode and job pages."""

import json
import re

import pytest

from app.models import EpisodeRequest
from tests.test_graph_pipeline import fake_episode
from tests.test_web import csrf, login, make_client, web_settings  # noqa: F401

OPTS = {"research_depth": "medium", "length": "mittel", "language": "de", "audience": "regular", "handout": False,
        "tts": "", "source_filter": "all"}


@pytest.fixture
def client(web_settings):
    with make_client(web_settings) as c:
        login(c)
        yield c


@pytest.fixture
def seeded(client):
    """An episode `base` (with a memory and a follow-up), a planned child chain and tags."""
    service = client.app.state.service
    base = fake_episode(service, "20260101-000000-base", "Festkörperbatterien")
    memory = service.job_dir(base["job_id"]) / "memory.json"
    memory.write_text(json.dumps({"mini_summary": "Mini FK", "reference_summary": "R", "key_concepts": ["k"],
                                  "follow_ups": [{"title": "Dendriten", "topic": "Lithium-Dendriten", "why": "Größte Hürde."}]}))
    request = EpisodeRequest(topic="Festkörperbatterien")
    (service.job_dir(base["job_id"]) / "request.json").write_text(json.dumps({"request": request.model_dump(mode="json")}))
    g = service.graph
    p1 = g.add_node("Elektrolyte", "Festelektrolyte", goal="Materialien", options=OPTS)
    p2 = g.add_node("Grenzflächen", "Grenzflächen", options=OPTS)
    g.add_edge(base["id"], p1["id"], "deepens", "Material")
    g.add_edge(p1["id"], p2["id"], "builds_on", "")
    g.tag_node(base["id"], [g.create_tag("Batterien")["name"]])
    return {"service": service, "g": g, "base": base, "p1": p1, "p2": p2}


def post(client, url, **data):
    return client.post(url, data={"csrf": csrf(client, "/graph"), **data}, follow_redirects=False)


def ajax(client, url, **data):
    return client.post(url, data=data, headers={"Accept": "application/json", "X-CSRF-Token": csrf(client, "/graph")})


def flash_text(client):
    return client.get("/graph").text


def test_graph_requires_login(web_settings):
    with make_client(web_settings) as c:
        assert c.get("/graph", follow_redirects=False).status_code == 303
        assert c.get("/graph.json").status_code == 401
        assert c.get("/tags", follow_redirects=False).status_code == 303
        assert c.post("/graph/plan", data={"goal": "x"}, follow_redirects=False).status_code == 303


def test_empty_graph_explains_how_to_start(client):
    page = client.get("/graph")
    assert "Der Graph ist noch leer" in page.text and "Neues Gebiet planen" in page.text
    assert client.get("/graph.json").json()["nodes"] == []


def test_graph_json_shape_and_page(client, seeded):
    page = client.get(f"/graph?focus={seeded['p1']['id']}&tag=Batterien")
    assert 'data-focus="%s"' % seeded["p1"]["id"] in page.text and "/static/vendor/cytoscape.min.js" in page.text
    assert "Graph</a>" in page.text and "Neues Gebiet" not in page.text.split("data-area-plan")[0]
    data = client.get("/graph.json").json()
    assert {n["id"] for n in data["nodes"]} == {seeded[k]["id"] for k in ("base", "p1", "p2")}
    base = next(n for n in data["nodes"] if n["id"] == seeded["base"]["id"])
    assert base["status"] == "done" and base["mini"] == "Mini FK" and base["tags"] == ["Batterien"]
    assert base["options"]["research_depth"] == "medium" and base["job_id"]
    planned = next(n for n in data["nodes"] if n["id"] == seeded["p1"]["id"])
    assert planned["status"] == "planned" and planned["goal"] == "Materialien" and planned["options"] == OPTS
    assert {(e["kind"], e["label"]) for e in data["edges"]} == {("deepens", "vertieft"), ("builds_on", "baut auf")}
    assert data["tags"][0]["name"] == "Batterien" and data["tag_tree"][0]["children"] == []
    assert data["jobs"] == []


def test_panel_fragment(client, seeded):
    p1 = seeded["p1"]["id"]
    html = client.get(f"/graph/nodes/{p1}/panel").text
    for text in ("Elektrolyte", "Folge erstellen", "Recherche-Tiefe", "Vertiefen", "Erweitern", "Reihe ab hier planen",
                 "Entfernen", "Alle 2 geplanten ab hier erstellen", "Verbindung hinzufügen"):
        assert text in html
    done = client.get(f"/graph/nodes/{seeded['base']['id']}/panel").text
    assert "Neue Folge, die hier anknüpft" in done and "Zur Folge" in done and "Mini FK" in done
    assert "Entfernen" not in done
    assert client.get("/graph/nodes/nope/panel").status_code == 404


def test_tags_add_remove(client, seeded):
    p1 = seeded["p1"]["id"]
    response = ajax(client, f"/graph/nodes/{p1}/tags", action="add", name="  Neuer   Tag ")
    assert response.json()["ok"] and "neu angelegt" in response.json()["message"]
    assert seeded["g"].get(p1)["tags"] == ["Neuer Tag"]
    assert seeded["g"].tag("Neuer Tag")["created_by"] == "user"
    assert ajax(client, f"/graph/nodes/{p1}/tags", action="add", name="batterien").json()["ok"]  # existing, any case
    assert sorted(seeded["g"].get(p1)["tags"]) == ["Batterien", "Neuer Tag"]
    ajax(client, f"/graph/nodes/{p1}/tags", action="remove", name="Neuer Tag")
    assert seeded["g"].get(p1)["tags"] == ["Batterien"]
    bad = ajax(client, f"/graph/nodes/{p1}/tags", action="add", name="  ")
    assert bad.status_code == 400 and "Tag-Namen" in bad.json()["error"]
    assert ajax(client, "/graph/nodes/nope/tags", action="add", name="x").status_code == 400


def test_edges_add_remove_and_cycle(client, seeded):
    g, base, p1, p2 = seeded["g"], seeded["base"]["id"], seeded["p1"]["id"], seeded["p2"]["id"]
    # p2 is chosen by its datalist label; the other node is the earlier one ("parent")
    ok = ajax(client, "/graph/edges", node=p2, other=f"Festkörperbatterien · {base}", direction="parent",
              kind="builds_on", why="Grundlagen")
    assert ok.json()["ok"] and g.edge(base, p2)["why"] == "Grundlagen"
    # direction "child": p2 → base would close a cycle
    cycle = ajax(client, "/graph/edges", node=p2, other=base, direction="child", kind="builds_on")
    assert cycle.status_code == 400 and cycle.json()["error"]
    assert ajax(client, "/graph/edges", node=p2, other="gibt es nicht", kind="builds_on").status_code == 400
    assert ajax(client, "/graph/edges", node=p2, other=base, direction="parent", kind="quatsch").status_code == 400
    assert ajax(client, "/graph/edges/remove", src=base, dst=p2, node=p2).json()["ok"]
    assert g.edge(base, p2) is None
    assert ajax(client, "/graph/edges/remove", src=base, dst=p2).status_code == 400


def test_options_update_for_planned_only(client, seeded):
    g, p1 = seeded["g"], seeded["p1"]["id"]
    response = ajax(client, f"/graph/nodes/{p1}/options", title="Neu", research_depth="deep", length="kurz",
                    handout=["0", "1"])
    assert response.json()["ok"]
    node = g.get(p1)
    assert node["title"] == "Neu" and node["options"]["research_depth"] == "deep" and node["options"]["length"] == "kurz"
    assert node["options"]["handout"] is True and node["options"]["language"] == "de"
    bad = ajax(client, f"/graph/nodes/{p1}/options", research_depth="extrem")
    assert bad.status_code == 400 and "Ungültige Optionen" in bad.json()["error"]
    produced = ajax(client, f"/graph/nodes/{seeded['base']['id']}/options", research_depth="deep")
    assert produced.status_code == 400 and "schon eine Folge" in produced.json()["error"]


def test_create_planned_with_depth_create_all_and_remove(client, seeded):
    service, g, p1, p2 = seeded["service"], seeded["g"], seeded["p1"]["id"], seeded["p2"]["id"]
    response = post(client, f"/graph/nodes/{p1}/create", research_depth="deep", next=f"/graph?focus={p1}")
    assert response.status_code == 303 and response.headers["location"] == f"/graph?focus={p1}"
    job = service.store.get(g.get(p1)["job_id"])
    assert job and service.request(job.id).options.research_depth.value == "deep"
    assert g.get(p1)["options"]["research_depth"] == "deep"
    # create all below the (now queued) base: p2 only is still planned
    response = post(client, f"/graph/nodes/{p1}/create-all")
    assert response.status_code == 303 and g.get(p2)["job_id"]
    assert "Warteschlange" in flash_text(client)
    again = post(client, f"/graph/nodes/{p1}/create-all")
    assert again.status_code == 303 and "nichts Geplantes" in flash_text(client)
    # produced nodes cannot be removed
    post(client, f"/graph/nodes/{p1}/remove")
    assert g.get(p1) is not None and "Nur geplante Knoten" in flash_text(client)
    extra = g.add_node("Extra", "Extra")
    g.add_edge(seeded["base"]["id"], extra["id"], "broadens", "")
    response = post(client, f"/graph/nodes/{extra['id']}/remove")
    assert g.get(extra["id"]) is None and response.headers["location"] == f"/graph?focus={seeded['base']['id']}"


def test_expand_and_plan_forms_make_jobs_with_chosen_options(client, seeded):
    service, g, base = seeded["service"], seeded["g"], seeded["base"]["id"]
    response = post(client, f"/graph/nodes/{base}/expand", mode="deepen", hint="Anwendungen", count="4",
                    research_depth="deep", length="kurz", language="en", source_filter="top", handout="0")
    assert response.status_code == 303 and response.headers["location"] == f"/graph?focus={base}"
    (job,) = service.store.list(10, kind="expand")
    request = json.loads((service.job_dir(job.id) / "expand_request.json").read_text())
    assert request["node_id"] == base and request["mode"] == "deepen" and request["count"] == 4
    assert request["hint"] == "Anwendungen"
    assert request["episode_options"]["research_depth"] == "deep" and request["episode_options"]["source_filter"] == "top"
    page = client.get(f"/graph/nodes/{base}/panel").text
    assert "Vertiefen" in page and "läuft" in page.replace("wartet", "läuft") and f"/episodes/{job.id}" in page
    assert client.get("/graph.json").json()["jobs"][0]["base"] == base

    post(client, f"/graph/nodes/{base}/expand", mode="sideways")
    assert "Unbekannte Art" in flash_text(client)
    post(client, f"/graph/nodes/{base}/expand", mode="broaden", research_depth="gigantisch")
    assert "Ungültige Optionen" in flash_text(client)

    response = post(client, f"/graph/nodes/{base}/plan", goal="Wie geht es weiter?", count="6",
                    research_depth="quick", source_filter="peer_reviewed")
    assert response.status_code == 303
    (plan,) = service.store.list(10, kind="plan")
    plan_request = json.loads((service.job_dir(plan.id) / "plan_request.json").read_text())
    assert plan_request["base_node_id"] == base and plan_request["count"] == 6
    assert plan_request["episode_options"]["research_depth"] == "quick"
    assert plan_request["episode_options"]["source_filter"] == "peer_reviewed"

    post(client, "/graph/plan", goal="Ein ganz neues Gebiet", research_depth="medium")
    areas = [j for j in service.store.list(10, kind="plan") if j.id != plan.id]
    assert json.loads((service.job_dir(areas[0].id) / "plan_request.json").read_text())["base_node_id"] is None
    post(client, "/graph/plan", goal="   ")
    assert "beschreiben" in flash_text(client)


def test_csrf_is_required(client, seeded):
    p1 = seeded["p1"]["id"]
    assert client.post(f"/graph/nodes/{p1}/remove", data={"csrf": "falsch"}).status_code == 400
    assert seeded["g"].get(p1) is not None
    bad = client.post(f"/graph/nodes/{p1}/tags", data={"action": "add", "name": "x"},
                      headers={"Accept": "application/json", "X-CSRF-Token": "falsch"})
    assert bad.status_code == 400 and bad.json()["ok"] is False
    assert client.post("/tags", data={"name": "x"}).status_code == 400


def test_next_redirect_is_local_only(client, seeded):
    p1 = seeded["p1"]["id"]
    response = post(client, f"/graph/nodes/{p1}/options", title="T", next="//evil.example")
    assert response.headers["location"] == f"/graph?focus={p1}"


def test_tags_page_and_actions(client, seeded):
    g = seeded["g"]
    g.create_tag("Chemie", "Stoffe")
    page = client.get("/tags").text
    assert "Batterien" in page and "Chemie" in page and "/graph?tag=Chemie" in page
    ml, chem = g.tag("Batterien"), g.tag("Chemie")
    post(client, "/tags", name="Anoden", parent="Batterien", description="Elektroden")
    assert g.tag("Anoden")["parent"] == "Batterien" and g.tag("Anoden")["created_by"] == "user"
    post(client, f"/tags/{chem['id']}/edit", name="Chemie & Stoffe", description="Neu", parent="Batterien")
    tag = g.tag(chem["id"])
    assert (tag["name"], tag["description"], tag["parent"]) == ("Chemie & Stoffe", "Neu", "Batterien")
    post(client, f"/tags/{chem['id']}/edit", name="Chemie & Stoffe", parent="")
    assert g.tag(chem["id"])["parent"] is None
    post(client, f"/tags/{ml['id']}/edit", name="Batterien", parent="Anoden")  # cycle
    assert "Tag" in flash_text(client) and g.tag("Batterien")["parent"] is None
    post(client, f"/tags/{g.tag('Anoden')['id']}/merge", target="Chemie & Stoffe")
    assert g.find_tag("Anoden") is None
    post(client, f"/tags/{ml['id']}/merge", target="")
    assert g.find_tag("Batterien")
    post(client, f"/tags/{ml['id']}/delete")
    assert g.find_tag("Batterien") is None and g.get(seeded["base"]["id"])["tags"] == []
    assert client.get("/graph?tag=Batterien").status_code == 200  # unknown tag only flashes


def test_index_tag_chips_and_filter(client, seeded):
    other = fake_episode(seeded["service"], "20260102-000000-other", "Andere Folge")
    page = client.get("/").text
    assert "/?tag=Batterien" in page
    filtered = client.get("/?tag=Batterien").text
    assert "Festkörperbatterien" in filtered and "Andere Folge" not in filtered and "alle zeigen" in filtered
    assert other["id"]


def test_episode_page_graph_section(client, seeded):
    base, p1 = seeded["base"], seeded["p1"]
    page = client.get(f"/episodes/{base['job_id']}").text
    assert "Im Graphen" in page and f"/graph?focus={base['id']}" in page and "Im Graphen zeigen" in page
    assert "Batterien" in page and "Geplante Folgen" in page and "Elektrolyte" in page and "vertieft diese Folge" in page
    assert "Recherche: Normal" in page and f"/graph/nodes/{p1['id']}/create" in page
    assert "Vertiefen" in page and "Reihe ab hier planen" in page
    child = client.get(f"/episodes/{seeded['service'].graph.get(p1['id'])['job_id'] or base['job_id']}").text
    assert child


def test_follow_up_start_and_keep_as_planned(client, seeded):
    base, g, service = seeded["base"], seeded["g"], seeded["service"]
    page = client.get(f"/episodes/{base['job_id']}").text
    assert "Starten" in page and "Als geplant übernehmen" in page
    before = len(g.nodes())
    response = post(client, f"/episodes/{base['job_id']}/follow-ups/0/plan")
    assert response.status_code == 303
    assert len(g.nodes()) == before + 1
    node = next(n for n in g.children(base["id"]) if n["title"] == "Dendriten")
    assert node["status"] == "planned" and node["kind"] == "builds_on" and node["why"] == "Größte Hürde."
    assert node["topic"] == "Lithium-Dendriten" and node["options"]["research_depth"] == "medium"
    post(client, f"/episodes/{base['job_id']}/follow-ups/9/plan")
    assert "gibt es nicht" in flash_text(client)
    assert service.add_planned(base["id"], "X", "Y", kind="deepens")["options"]
    from app.graph import GraphError
    with pytest.raises(GraphError):
        service.add_planned(base["id"], "X", "Y", kind="mentions")
    with pytest.raises(GraphError):
        service.add_planned("nope", "X", "Y")


def test_job_page_for_expansion_with_nodes(client, seeded):
    service, g, base = seeded["service"], seeded["g"], seeded["base"]
    from app.pipeline import expand as expand_stage
    job = service.expand(base["id"], "deepen", episode_options={"research_depth": "quick"})
    nodes = [g.get(seeded["p1"]["id"]), g.get(seeded["p2"]["id"])]
    for n in nodes:
        g.update_node(n["id"], origin=job.id)
    (service.job_dir(job.id) / expand_stage.RESULT_FILE).write_text(json.dumps({
        "node_id": base["id"], "mode": "deepen", "rationale": "Weil.",
        "nodes": [{"node_id": n["id"], "title": n["title"], "topic": n["topic"], "goal": "Ziel", "covers": ["a"],
                   "why": "Darum", "kind": "deepens", "tags": ["Batterien"]} for n in nodes]}))
    service.store.update(job.id, status="done")
    page = client.get(f"/episodes/{job.id}").text
    assert "2 Vorschläge" in page and "Alle 2 erstellen" in page and "Im Graphen zeigen" in page
    assert page.count("Folge erstellen") == 2 and "Recherche: Normal" in page
    response = post(client, f"/episodes/{job.id}/create-all")
    assert response.status_code == 303 and all(g.get(n["id"])["job_id"] for n in nodes)
    page = client.get(f"/episodes/{job.id}").text
    assert "Alle 2 erstellen" not in page
    post(client, f"/episodes/{job.id}/create-all")
    assert "schon erstellt" in flash_text(client)


def test_new_form_with_several_parents(client, seeded):
    base, p1 = seeded["base"], seeded["p1"]
    page = client.get(f"/new?parent={base['id']}&kind=deepens").text
    assert page.count('name="parent"') == 4 and f'value="Festkörperbatterien · {base["id"]}"' in page
    assert re.search(r'<option value="deepens" selected>', page) and "parent-choices" in page
    token = csrf(client, "/new")
    bad = client.post("/episodes", data={"csrf": token, "topic": "X", "parent": ["gibt es nicht"], "kind": ["builds_on"]},
                      follow_redirects=False)
    assert bad.headers["location"] == "/new" and "gibt es nicht" in client.get("/new").text
    response = client.post("/episodes", data={
        "csrf": token, "topic": "Zwei Eltern", "length": "kurz", "depth": "quick",
        "parent": [f"Festkörperbatterien · {base['id']}", p1["id"], ""], "kind": ["deepens", "broadens", "builds_on"],
    }, follow_redirects=False)
    assert response.status_code == 303
    job_id = response.headers["location"].rsplit("/", 1)[1]
    node = seeded["g"].by_job(job_id)
    assert {(p["id"], p["kind"]) for p in seeded["g"].parents(node["id"])} == {(base["id"], "deepens"), (p1["id"], "broadens")}
    # no parents: a standalone episode
    alone = client.post("/episodes", data={"csrf": token, "topic": "Allein", "parent": ["", ""], "kind": ["builds_on", "builds_on"]},
                        follow_redirects=False)
    assert seeded["g"].parents(seeded["g"].by_job(alone.headers["location"].rsplit("/", 1)[1])["id"]) == []


def test_navigation_manifest_and_service_worker(client, seeded):
    page = client.get("/").text
    assert '<a href="/graph"' in page and "Reihen" not in page and "/series" not in page
    assert "Tags" in client.get("/more").text and "/tags" in client.get("/more").text
    manifest = client.get("/manifest.webmanifest").json()
    assert {"name": "Graph", "url": "/graph"} == {k: manifest["shortcuts"][1][k] for k in ("name", "url")}
    sw = client.get("/sw.js").text
    for name in ("cytoscape.min.js", "cytoscape-dagre.min.js", "graph.js", "nodes.js"):
        assert name in sw
    for name in ("cytoscape.min.js", "cytoscape-dagre.min.js", "LICENSE.cytoscape", "README.md"):
        assert client.get(f"/static/vendor/{name}").status_code == 200


def test_a_second_flash_message_before_the_next_page_is_kept(client, seeded):
    """Starlette stores the session only when it was modified; appending to the pending list was not."""
    token = csrf(client, "/new")
    ok = client.post("/episodes", data={"csrf": token, "topic": "Gut", "length": "kurz", "depth": "quick"},
                     follow_redirects=False)
    assert ok.status_code == 303
    client.post("/episodes", data={"csrf": token, "topic": "X", "parent": ["gibt es nicht"], "kind": ["builds_on"]},
                follow_redirects=False)
    assert "gibt es nicht" in client.get("/new").text
