"""Planning jobs: deep research, then planned nodes and edges in the graph; revision; the job page."""

import asyncio
import json

import pytest

from fastapi.testclient import TestClient

from app.graph import GraphError
from app.jobs import JobError
from app.pipeline import load_context
from app.push import PushNotifier
from app.web import create_app
from tests.conftest import FakeClaude, FakeTTS, default_responses, mock_downloads
from tests.test_expand import finished_base, run_all, setup
from tests.test_web import csrf, login, web_settings  # noqa: F401


def part(title, topic=None, builds_on=(), links=(), kind="builds_on", tags=("Batterien",), why=""):
    return {"title": title, "topic": topic or f"{title}: ein Thema mit Muster 2024", "goal": f"Ziel von {title}",
            "covers": ["a", "b"], "sources": ["Ein Paper"], "tags": list(tags), "kind": kind, "why": why,
            "builds_on": list(builds_on), "links": list(links)}


def plan_of(*parts, changes=""):
    return {"title": "Batterien von morgen", "arc": "Von den Grundlagen zu offenen Problemen.",
            "rationale": "Erst Ionen, dann Dendriten.", "changes": changes, "parts": list(parts)}


def with_base(base_job_id=None):
    return plan_of(
        part("Wie Ionen wandern", builds_on=[0], why="Die Basis."),
        part("Das Dendriten-Problem", builds_on=[1], kind="deepens", why="Die größte Hürde."),
        part("Natrium statt Lithium", builds_on=[1, 2], kind="broadens", tags=("Batterien", "Natrium"),
             why="Die Alternative."),
        part("Ausblick", kind="broadens", why="Was bleibt offen."),  # builds on nothing: hangs below the base
    )


def plan_setup(settings, plan):
    service, worker, claude = setup(settings, {"GraphPlanResult": [plan], **default_responses()})
    return service, worker, claude


FORM = {"research_depth": "quick", "length": "kurz", "audience": "newcomer"}


async def test_plan_from_a_base_node_creates_nodes_edges_tags_and_options(settings):
    service, worker, claude = plan_setup(settings, with_base())
    base = finished_base(service)
    job = service.plan("Festkörperbatterien verstehen", base["id"], count=4, episode_options=FORM)
    assert job.kind == "plan" and [j.id for j in service.store.list()] == [base["job_id"]]  # not an episode
    await run_all(service, worker)

    done = service.store.get(job.id)
    assert done.status == "done" and done.title == "Batterien von morgen"
    assert done.message == "Planung fertig: 4 Folgen geplant"
    request = json.loads((service.job_dir(job.id) / "request.json").read_text())["request"]["options"]
    assert request["research_mode"] == "overview" and request["research_depth"] == "deep" and not request["clarify"]
    assert "whole branch" in request["extra_instructions"] and "Mini of Festkörperbatterien" in request["extra_instructions"]
    assert "Recent review articles and surveys" in claude.calls_for("ResearchPlan")[0].prompt
    (call,) = claude.calls_for("GraphPlanResult")
    assert call.label == "Planung" and "WebSearch" in call.tools and {t.name for t in call.custom_tools} >= {
        "graph_search", "create_tag"}
    assert "Plan exactly **4** new parts" in call.prompt and "Festkörperbatterien verstehen" in call.prompt
    assert "index **0**" in call.prompt and "Reference of Festkörperbatterien" in call.prompt

    nodes = service.graph.by_origin(job.id)
    ionen, dendriten, natrium, ausblick = nodes
    assert [n["status"] for n in nodes] == ["planned"] * 4 and ionen["goal"] == "Ziel von Wie Ionen wandern"
    g = service.graph
    assert [(e["id"], e["kind"]) for e in g.parents(ionen["id"])] == [(base["id"], "builds_on")]
    assert g.edge(ionen["id"], dendriten["id"])["kind"] == "deepens"
    assert g.edge(ionen["id"], natrium["id"])["kind"] == "broadens"  # the first parent gets the part's kind
    assert g.edge(dendriten["id"], natrium["id"])["kind"] == "builds_on"  # further parents: builds_on
    assert g.edge(base["id"], ausblick["id"])["kind"] == "broadens"  # without parents: below the base
    assert g.edge(base["id"], ionen["id"])["created_by"] == "plan" and g.edge(base["id"], ionen["id"])["why"] == "Die Basis."
    assert natrium["tags"] == ["Batterien", "Natrium"]
    for n in nodes:  # the form's options, the rest from the defaults
        assert (n["options"]["research_depth"], n["options"]["length"], n["options"]["audience"]) == (
            "quick", "kurz", "newcomer")

    result = service.result(job.id)
    assert result["base_node_id"] == base["id"] and [p["node_id"] for p in result["parts"]] == [n["id"] for n in nodes]
    assert result["fixed"] == [] and result["parts"][2]["builds_on"] == [1, 2]


async def test_plan_without_a_base_node_and_with_links_to_existing_nodes(settings):
    service, worker, claude = plan_setup(settings, plan_of(part("Anfang"), part("Zweites", builds_on=[1], kind="deepens")))
    other = finished_base(service, "Schon da")
    claude.responses["GraphPlanResult"] = [plan_of(
        part("Anfang", links=[other["id"]], why="Setzt Schon da voraus."),
        part("Zweites", builds_on=[1], kind="deepens"), part("Los"))]
    job = service.plan("Ein neues Gebiet", None, episode_options={"language": "en"})
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done"
    anfang, zweites, los = service.graph.by_origin(job.id)
    assert [(e["id"], e["kind"]) for e in service.graph.parents(anfang["id"])] == [(other["id"], "builds_on")]
    assert service.graph.parents(los["id"]) == [] and service.graph.parents(zweites["id"])[0]["id"] == anfang["id"]
    assert "no base node" in claude.calls_for("GraphPlanResult")[0].prompt
    assert "Schon da" in claude.calls_for("GraphPlanResult")[0].prompt  # the library
    assert anfang["options"]["language"] == "en" and anfang["options"]["research_depth"] == "medium"
    assert service.result(job.id)["base_node_id"] is None


async def test_invalid_plans_get_one_retry_with_feedback(settings):
    bad = plan_of(part("A", builds_on=[0]), part("B", builds_on=[3]), part("C", links=["nnope"]))
    good = plan_of(part("A"), part("B", builds_on=[1]))
    service, worker, claude = plan_setup(settings, bad)
    claude.responses["GraphPlanResult"] = [bad, good]
    job = service.plan("Ein Gebiet")  # no base: index 0 is invalid
    await run_all(service, worker)
    first, second = claude.calls_for("GraphPlanResult")
    for text in ("builds on index 0, but there is no base node", "invalid builds_on index 3", "`nnope`"):
        assert text in second.prompt
    assert second.resume == "session-" + str(claude.calls.index(first) + 1)
    assert service.store.get(job.id).status == "done" and len(service.graph.by_origin(job.id)) == 2

    # the count must match; a second failure fails the job with a German message, nothing is created
    for key in ("Selection", "ResearchResult"):  # one more research
        claude.responses[key] += default_responses()[key]
    claude.responses["GraphPlanResult"] = [good, good, plan_of(part("A"), part("B"), part("C"))]
    job = service.plan("Noch ein Gebiet", count=3)
    await run_all(service, worker)
    failed = service.store.get(job.id)
    assert failed.status == "failed" and "keinen brauchbaren Plan" in failed.error and "exactly 3 parts" in failed.error
    assert service.graph.by_origin(job.id) == []
    service.retry(job.id)
    await run_all(service, worker)
    assert service.store.get(job.id).status == "done" and len(service.graph.by_origin(job.id)) == 3


async def test_revision_replaces_only_planned_nodes_and_keeps_produced_ones(settings):
    service, worker, claude = plan_setup(settings, with_base())
    base = finished_base(service)
    job = service.plan("Festkörperbatterien verstehen", base["id"], count=4)
    await run_all(service, worker)
    ionen, dendriten, natrium, ausblick = service.graph.by_origin(job.id)
    produced = service.create_planned(ionen["id"])  # the first part becomes an episode
    scouts = len(claude.calls_for("ScoutResult"))
    old_ids = {dendriten["id"], natrium["id"], ausblick["id"]}

    claude.responses["GraphPlanResult"] = [plan_of(
        part("Dendriten neu", builds_on=[], links=[ionen["id"]], kind="deepens", why="Direkt nach den Ionen."),
        part("Robotik", builds_on=[1], kind="broadens"), changes="Natrium gestrichen, Robotik neu.")]
    with pytest.raises(JobError, match="Bitte beschreiben"):
        service.revise_plan(job.id, "  ")
    service.revise_plan(job.id, "Bitte ohne Natrium, mehr Robotik")
    assert service.store.get(job.id).status == "queued" and service.store.get(job.id).from_stage == "graph_plan"
    service.store.update(produced.id, status="cancelled")  # the episode itself is not under test here
    await run_all(service, worker)

    call = claude.calls_for("GraphPlanResult")[-1]
    assert "Bitte ohne Natrium, mehr Robotik" in call.prompt and "Wie Ionen wandern" in call.prompt
    assert "Parts of this plan that already exist" in call.prompt and f"`{ionen['id']}`" in call.prompt
    assert "Das Dendriten-Problem: Ziel von Das Dendriten-Problem" in call.prompt  # the current plan
    assert len(claude.calls_for("ScoutResult")) == scouts  # the research is reused
    nodes = service.graph.by_origin(job.id)
    assert [n["title"] for n in nodes] == ["Wie Ionen wandern", "Dendriten neu", "Robotik"]
    assert not old_ids & {n["id"] for n in nodes} and all(service.graph.get(i) is None for i in old_ids)
    assert nodes[0]["id"] == ionen["id"] and nodes[0]["job_id"] == produced.id  # the produced one is untouched
    neu, robotik = nodes[1], nodes[2]
    assert service.graph.edge(ionen["id"], neu["id"])["kind"] == "deepens"
    assert service.graph.edge(neu["id"], robotik["id"])["kind"] == "broadens"
    assert service.graph.edge(base["id"], ionen["id"]) is not None  # edges of the fixed node survive
    result = service.result(job.id)
    assert result["changes"] == "Natrium gestrichen, Robotik neu." and len(result["parts"]) == 2
    assert result["fixed"] == [{"node_id": ionen["id"], "title": "Wie Ionen wandern", "status": "cancelled"}]
    request = json.loads((service.job_dir(job.id) / "plan_request.json").read_text())
    assert request["revisions"][0]["applied"] is True
    assert service.store.get(job.id).message == "Planung fertig: 2 Folgen geplant"


def test_plan_and_revision_validate_their_input(settings):
    service, _, _ = plan_setup(settings, with_base())
    base = finished_base(service)
    with pytest.raises(JobError, match="beschreiben"):
        service.plan("  ")
    with pytest.raises(GraphError, match="Unbekannter Knoten"):
        service.plan("Ziel", "nope")
    with pytest.raises(JobError, match="Anzahl"):
        service.plan("Ziel", count=-2)
    with pytest.raises(GraphError, match="Ungültige Optionen"):
        service.plan("Ziel", episode_options={"length": "riesig"})
    job = service.plan("Ziel", base["id"])
    with pytest.raises(JobError, match="läuft gerade"):
        service.revise_plan(job.id, "Anders")
    service.store.update(job.id, status="done")
    with pytest.raises(JobError, match="Unbekannte Stufe"):
        service.retry(job.id, "script")  # an episode stage
    service.retry(job.id, "graph_plan")
    service.store.update(job.id, status="done")
    other = finished_base_of_kind(service)
    with pytest.raises(JobError, match="keine Planung"):
        service.revise_plan(other, "Anders")


def finished_base_of_kind(service) -> str:
    return service.expand(service.graph.nodes()[0]["id"], "deepen").id


async def test_plan_of_a_deleted_base_node_fails_with_a_clear_message(settings):
    service, worker, _ = plan_setup(settings, with_base())
    planned = service.graph.add_node("Weg", "Weg")
    job = service.plan("Ziel", planned["id"])
    service.graph.delete_node(planned["id"])
    await run_all(service, worker)
    assert service.store.get(job.id).status == "failed"
    assert "existiert nicht mehr" in service.store.get(job.id).error


def test_plan_page_revision_form_and_push(web_settings):
    claude = FakeClaude({"GraphPlanResult": [with_base(), plan_of(part("Nur eine", builds_on=[0]), changes="Gekürzt.")],
                         **default_responses()})

    def factory(job_dir):
        ctx = load_context(job_dir, web_settings, claude=claude, tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    with TestClient(create_app(web_settings, context_factory=factory, start_worker=False)) as client:
        login(client)
        app = client.app
        service, worker = app.state.service, app.state.worker
        base = finished_base(service)
        job = service.plan("Festkörperbatterien verstehen", base["id"], episode_options=FORM)
        page = client.get(f"/episodes/{job.id}")
        assert page.status_code == 200 and "Festkörperbatterien verstehen" in page.text and "Planung" in page.text

        async def run_plan():
            while (queued := worker.claim_next("main")) is not None:
                await worker.run_job(queued)

        asyncio.run(run_plan())
        page = client.get(f"/episodes/{job.id}")
        assert "Batterien von morgen" in page.text and "Das Dendriten-Problem" in page.text
        assert "Planung fertig: 4 Folgen geplant" in page.text and "Planung anpassen" in page.text
        assert "Recherche Schnell" in page.text and "/graph?focus=" in page.text and "vertieft" in page.text
        assert "Batterien von morgen" not in client.get("/").text  # not in the episode list
        assert client.get("/jobs.json").json()["jobs"] and client.get(f"/episodes/{job.id}/status.json").json()[
            "stage_label"] == ""

        notifier = next(l for l in worker.listeners if isinstance(l, PushNotifier))
        message = notifier.message(service.store.get(job.id), "done")
        assert message["title"] == "🗺️ Planung fertig: Batterien von morgen"
        assert "4 Folgen geplant" in message["body"] and message["url"] == f"/graph?focus={base['id']}"

        client.post(f"/episodes/{job.id}/revise", data={"csrf": csrf(client, f"/episodes/{job.id}"),
                                                         "instruction": "Nur eine Folge"})
        assert service.store.get(job.id).status == "queued"
        asyncio.run(run_plan())
        page = client.get(f"/episodes/{job.id}")
        assert "Gekürzt." in page.text and "Nur eine" in page.text
        assert [n["title"] for n in service.graph.by_origin(job.id)] == ["Nur eine"]
        assert notifier.message(service.store.get(job.id), "done")["body"].startswith("1 Folgen geplant")

        # a failed plan shows its stage and the retry button; the error text is German
        service.store.update(job.id, status="failed", stage="graph_plan", error="Kaputt.")
        failed = client.get(f"/episodes/{job.id}").text
        assert "Beim Schritt <b>Planung</b>" in failed and "Fortsetzen" in failed
        assert notifier.message(service.store.get(job.id), "failed")["title"].startswith("❌ Fehler:")


def test_clean_keeps_the_declared_first_parent():
    # The first parent gets the part's kind and why: removing duplicates must not reorder the parents.
    from app.models import GraphPlanResult
    from app.pipeline.graph_plan import _clean

    result = GraphPlanResult.model_validate(plan_of(
        part("Eins", builds_on=[0]), part("Zwei", builds_on=[1]),
        part("Drei", builds_on=[2, 1, 2], links=["nb", "na", "nb"], kind="deepens")))
    cleaned = _clean(result)["parts"][2]
    assert cleaned["builds_on"] == [2, 1] and cleaned["links"] == ["nb", "na"]
