"""Web routes of the knowledge graph: the ``/graph`` page and its data, node actions, the tag manager.

The graph page is one Cytoscape canvas (``static/graph.js``) fed by ``/graph.json``. Tapping a node loads
``/graph/nodes/<id>/panel`` – a server-rendered fragment (``_node_panel.html``) built from the same Jinja
macros the episode page uses (``_graph_macros.html``), so tags, edges, options and the expand/plan forms
look and work the same everywhere. Small in-panel actions (tags, edges, options) are ordinary form posts
that ``static/nodes.js`` sends with ``fetch``; without JavaScript they redirect with a flash message.
Every mutation checks the CSRF token and turns ``GraphError`` / ``JobError`` into a German message, never a 500.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app import library
from app.db import JobStore
from app.graph import EDGE_LABELS, STRUCTURAL, GraphError, GraphStore
from app.jobs import JobError, JobService, episode_cost
from app.models import EPISODE_OPTION_KEYS, EpisodeOptions, Language, option_dict
from app.titles import TitleError, TitleSuggester, log_cost

NODE_ID = re.compile(r"\b(n[0-9a-f]{8})\b")
COUNT_CHOICES = {"expand": (0, 3, 4, 5), "plan": (0, 4, 6, 8, 10, 12)}


def safe_next(value: str, default: str) -> str:
    """A local path from a form field, else the default (no open redirects)."""
    value = (value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") else default


def form_options(form) -> dict:
    """Episode options present in a posted form (``research_depth``, ``length``, … and the handout checkbox).

    Fields that are missing stay out, so a form with only the depth select changes only the depth."""
    out: dict = {}
    for key in EPISODE_OPTION_KEYS:
        if key == "handout":
            if values := form.getlist("handout"):  # hidden "0" first, then the checkbox "1"
                out["handout"] = str(values[-1]) in ("1", "on", "true")
        elif key in form:
            out[key] = str(form.get(key, "")).strip()
    return out


def topological(graph: GraphStore, node_ids: set[str]) -> list[str]:
    """The given (planned) nodes, parents first over structural edges; ties keep the creation order."""
    order = {n["id"]: i for i, n in enumerate(graph.nodes())}
    ids = sorted(node_ids, key=lambda i: order.get(i, 0))
    edges = [(e["src"], e["dst"]) for e in graph.edges() if e["kind"] in STRUCTURAL
             and e["src"] in node_ids and e["dst"] in node_ids]
    indegree = {i: sum(1 for _, d in edges if d == i) for i in ids}
    ready, result = [i for i in ids if indegree[i] == 0], []
    while ready:
        current = ready.pop(0)
        result.append(current)
        for src, dst in edges:
            if src == current:
                indegree[dst] -= 1
                if indegree[dst] == 0:
                    ready.append(dst)
        ready.sort(key=lambda i: order.get(i, 0))
    return result


def register(app: FastAPI, *, settings, service: JobService, store: JobStore, templates, render: Callable,
             require_user: Callable, check_csrf: Callable, csrf_token: Callable, flash: Callable,
             redirect: Callable, labels: dict, status_labels: dict, job_summary: Callable,
             titles: TitleSuggester) -> None:
    graph = service.graph

    # --- data -------------------------------------------------------------------------------

    def read_json(path: Path, default=None):
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
        except (OSError, ValueError):
            return default

    def stored_options(node: dict) -> dict:
        """The options an episode was (or a planned node will be) made with."""
        if node["job_id"]:
            try:
                return option_dict(service.request(node["job_id"]).options)
            except (OSError, ValueError, KeyError, JobError):
                return {}
        return {k: v for k, v in (node["options"] or {}).items() if k in EPISODE_OPTION_KEYS}

    def form_defaults(node: dict | None) -> dict:
        """Option values for the form fields: the settings' defaults, then the node's own options."""
        base = option_dict(EpisodeOptions(language=settings.default_language))
        return {**base, **(stored_options(node) if node else {})}

    def mini_summary(node: dict) -> str:
        if not node["job_id"]:
            return ""
        try:
            return (library.load_memory(service.job_dir(node["job_id"])) or {}).get("mini_summary", "")
        except (JobError, OSError, ValueError):
            return ""

    def active_jobs() -> list[dict]:
        """Running or queued expansions and plans with the node they started from."""
        out = []
        for kind, request_file, key in (("expand", "expand_request.json", "node_id"),
                                        ("plan", "plan_request.json", "base_node_id")):
            for job in store.list(50, kind=kind):
                if not job.active:
                    continue
                try:
                    request = read_json(service.job_dir(job.id) / request_file, {})
                except JobError:
                    request = {}
                out.append({"id": job.id, "kind": kind, "status": job.status, "title": job.display_title,
                            "message": job.message, "base": request.get(key) or "",
                            "label": "Planung" if kind == "plan" else
                            ("Vertiefen" if request.get("mode") == "deepen" else "Erweitern")})
        return out

    def live_jobs() -> list[dict]:
        """Progress of every running or queued job (episodes, plans, expansions), for the status line and
        the panels of the graph page. Each has the node it belongs to: ``node_id`` (an episode's own node)
        or ``base`` (the node an expansion or plan starts from)."""
        out = []
        for job in store.list(100, kind=None):
            if not job.active:
                continue
            summary = job_summary(job)
            if job.kind == "episode":
                node = graph.by_job(job.id)
                summary["node_id"] = node["id"] if node else ""
            else:
                try:
                    request = read_json(service.job_dir(job.id) / (
                        "plan_request.json" if job.kind == "plan" else "expand_request.json"), {})
                except JobError:
                    request = {}
                summary["node_id"] = request.get("base_node_id" if job.kind == "plan" else "node_id") or ""
            out.append(summary)
        return out

    def tag_tree(tags: list[dict]) -> list[dict]:
        by_parent: dict = {}
        for tag in tags:
            by_parent.setdefault(tag["parent_id"], []).append(tag)

        def build(parent_id) -> list[dict]:
            return [{**t, "children": build(t["id"])} for t in by_parent.get(parent_id, [])]

        return build(None)

    def ordered_tags(tags: list[dict]) -> list[dict]:
        """All tags in tree order with their depth, for selects and the tag page."""
        out: list[dict] = []

        def walk(items: list[dict], depth: int) -> None:
            for item in items:
                out.append({**{k: v for k, v in item.items() if k != "children"}, "depth": depth})
                walk(item["children"], depth + 1)

        walk(tag_tree(tags), 0)
        return out

    def graph_data() -> dict:
        nodes = graph.nodes()
        jobs = active_jobs()
        busy = {j["base"] for j in jobs}
        tags = graph.tags()
        return {
            "nodes": [{
                "id": n["id"], "title": n["title"], "status": n["status"],
                "status_label": status_labels.get(n["status"], n["status"]), "tags": n["tags"],
                "job_id": n["job_id"], "topic": n["topic"], "goal": n["goal"], "covers": n["covers"],
                "options": stored_options(n), "mini": mini_summary(n), "origin": n["origin"],
                "busy": n["id"] in busy, "created_at": n["created_at"],
            } for n in nodes],
            "edges": [{"src": e["src"], "dst": e["dst"], "kind": e["kind"], "label": EDGE_LABELS[e["kind"]],
                       "why": e["why"], "created_by": e["created_by"]} for e in graph.edges()],
            "tags": tags,
            "tag_tree": tag_tree(tags),
            "jobs": jobs,
            "live": live_jobs(),
            "edge_labels": EDGE_LABELS,
        }

    def node_view(node: dict) -> dict:
        """Everything the panel / episode-page macros show about one node."""
        node_id = node["id"]
        children = graph.children(node_id)
        planned_below = graph.planned_from(node_id)
        options = stored_options(node)
        return {
            "n": node, "tags": node["tags"], "parents": graph.parents(node_id), "children": children,
            "planned_children": [c for c in children if c["status"] == "planned"],
            "options": options, "form": form_defaults(node), "mini": mini_summary(node),
            "jobs": [j for j in active_jobs() if j["base"] == node_id],
            "planned_count": len(planned_below),
            "all_tags": [t["name"] for t in graph.tags()],
            "choices": [{"id": n["id"], "label": f"{n['title']} · {n['id']}"} for n in graph.nodes()
                        if n["id"] != node_id],
        }

    templates.env.globals["edge_labels"] = EDGE_LABELS
    templates.env.globals["node_view"] = node_view
    templates.env.globals["form_defaults"] = form_defaults
    templates.env.globals["option_labels"] = labels
    templates.env.globals["count_choices"] = COUNT_CHOICES
    templates.env.globals["node_status_labels"] = status_labels
    templates.env.globals["edge_kinds"] = {k: EDGE_LABELS[k] for k in STRUCTURAL}
    templates.env.globals["node_choices"] = lambda: [
        {"id": n["id"], "label": f"{n['title']} · {n['id']}"} for n in graph.nodes()]

    def resolve_node(value: str) -> dict | None:
        """A node from a form value: its id, ``Title · id`` (the datalist choice) or an exact unique title."""
        value = (value or "").strip()
        if not value:
            return None
        if match := NODE_ID.search(value):
            return graph.get(match.group(1))
        hits = [n for n in graph.nodes() if n["title"].lower() == value.lower()]
        return hits[0] if len(hits) == 1 else None

    app.state.resolve_node = resolve_node

    # --- the page --------------------------------------------------------------------------------

    @app.get("/graph")
    async def graph_page(request: Request, focus: str = "", tag: str = ""):
        require_user(request)
        nodes = graph.nodes()
        focus_node = graph.get(focus) if focus else None
        tags = graph.tags()
        if tag and not any(t["name"].lower() == tag.lower() for t in tags):
            flash(request, f"Den Tag „{tag}“ gibt es nicht.", "error")
            tag = ""
        return render(
            request, "graph.html", empty=not nodes, focus=focus_node["id"] if focus_node else "",
            focus_title=focus_node["title"] if focus_node else "", tag=tag, tags=ordered_tags(tags),
            edge_labels=EDGE_LABELS,
        )

    @app.get("/graph.json")
    async def graph_json(request: Request):
        require_user(request)
        return JSONResponse(graph_data(), headers={"Cache-Control": "no-store"})

    @app.get("/graph/nodes/{node_id}/panel")
    async def node_panel(request: Request, node_id: str):
        require_user(request)
        node = graph.get(node_id)
        if node is None:
            return Response("Diesen Knoten gibt es nicht (mehr).", status_code=404)
        return templates.TemplateResponse(
            request, "_node_panel.html", {"csrf": csrf_token(request), "view": node_view(node), "request": request})

    # --- mutations -----------------------------------------------------------------------------------

    def wants_json(request: Request) -> bool:
        return "application/json" in request.headers.get("accept", "")

    async def mutate(request: Request, work: Callable, default_next: str | Callable[[], str]):
        """Check login and CSRF, run ``work(form)`` and answer with a flash + redirect, or JSON for ``fetch``.

        ``work`` returns the success message, or ``(message, url)`` to send the user somewhere else."""
        require_user(request)
        form = await request.form()
        check_csrf(request, str(form.get("csrf", "")) or request.headers.get("x-csrf-token", ""))
        ok, url = True, None
        try:
            result = work(form)
            if inspect.isawaitable(result):
                result = await result
            message, url = result if isinstance(result, tuple) else (result, None)
        except (GraphError, JobError) as exc:
            ok, message = False, str(exc)
        target = url or safe_next(str(form.get("next", "")),
                                  default_next() if callable(default_next) else default_next)
        if wants_json(request):
            return JSONResponse({"ok": ok, "message" if ok else "error": message, "next": target},
                                status_code=200 if ok else 400)
        flash(request, message, "info" if ok else "error")
        return redirect(target)

    def focus_url(node_id: str) -> str:
        return f"/graph?focus={node_id}"

    def known(node_id: str) -> dict:
        node = graph.get(node_id)
        if node is None:
            raise GraphError("Diesen Knoten gibt es nicht (mehr).")
        return node

    @app.post("/graph/nodes/{node_id}/tags")
    async def node_tags(request: Request, node_id: str):
        def work(form):
            known(node_id)
            name = " ".join(str(form.get("name", "")).split())
            if not name:
                raise GraphError("Bitte einen Tag-Namen eingeben.")
            if str(form.get("action", "add")) == "remove":
                graph.untag_node(node_id, [name])
                return f"Tag „{name}“ entfernt."
            created = graph.find_tag(name) is None
            graph.create_tag(name, created_by="user")
            graph.tag_node(node_id, [name])
            return f"Tag „{name}“ {'neu angelegt und ' if created else ''}hinzugefügt."

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/edges")
    async def edge_add(request: Request):
        """Add an edge between the node ``node`` and the node chosen in ``other``.

        ``direction`` "parent": the other node is the earlier one (this node builds on / deepens / broadens it);
        "child": this node is the earlier one."""
        holder: dict = {}

        def work(form):
            node = known(str(form.get("node", "")))
            holder["id"] = node["id"]
            other = resolve_node(str(form.get("other", "")))
            if other is None:
                raise GraphError("Bitte den anderen Knoten aus der Liste wählen (Titel eingeben und auswählen).")
            src, dst = (other, node) if str(form.get("direction", "parent")) == "parent" else (node, other)
            graph.add_edge(src["id"], dst["id"], str(form.get("kind", "builds_on")),
                           why=" ".join(str(form.get("why", "")).split())[:300], created_by="user")
            return f"Verbindung „{src['title']}“ → „{dst['title']}“ gespeichert."

        return await mutate(request, work, lambda: focus_url(holder.get("id", "")) if holder else "/graph")

    @app.post("/graph/edges/remove")
    async def edge_remove(request: Request):
        holder: dict = {}

        def work(form):
            src, dst = str(form.get("src", "")), str(form.get("dst", ""))
            holder["id"] = str(form.get("node", "")) or src
            if not graph.remove_edge(src, dst):
                raise GraphError("Diese Verbindung gibt es nicht (mehr).")
            return "Verbindung entfernt."

        return await mutate(request, work, lambda: focus_url(holder.get("id", "")))

    @app.post("/graph/nodes/{node_id}/options")
    async def node_options(request: Request, node_id: str):
        """Change a planned node: title, topic, goal and episode options (a produced episode is refused)."""
        def work(form):
            service.update_planned(
                node_id, title=str(form["title"]).strip() or None if "title" in form else None,
                topic=str(form["topic"]).strip() or None if "topic" in form else None,
                goal=str(form["goal"]) if "goal" in form else None, options=form_options(form) or None)
            return "Gespeichert."

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/nodes/{node_id}/expand")
    async def node_expand(request: Request, node_id: str):
        def work(form):
            mode = str(form.get("mode", ""))
            job = service.expand(node_id, mode, hint=str(form.get("hint", "")), count=form.get("count", 0),
                                 episode_options=form_options(form))
            return ("Ich suche Vorschläge zum Vertiefen – das dauert meist 1–3 Minuten."
                    if mode == "deepen" else
                    "Ich suche Vorschläge zum Erweitern – das dauert meist 1–3 Minuten."), focus_url(node_id)

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/nodes/{node_id}/plan")
    async def node_plan(request: Request, node_id: str):
        def work(form):
            known(node_id)
            service.plan(str(form.get("goal", "")), base_node_id=node_id, count=form.get("count", 0),
                         episode_options=form_options(form))
            return "Planung gestartet – mit gründlicher Recherche dauert sie meist 15–30 Minuten."

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/plan")
    async def area_plan(request: Request):
        def work(form):
            service.plan(str(form.get("goal", "")), count=form.get("count", 0), episode_options=form_options(form))
            return "Planung gestartet – mit gründlicher Recherche dauert sie meist 15–30 Minuten."

        return await mutate(request, work, "/graph")

    @app.post("/graph/nodes/{node_id}/create")
    async def node_create(request: Request, node_id: str):
        def work(form):
            job = service.create_planned(node_id, options=form_options(form) or None)
            return f"Folge „{job.display_title}“ wird erstellt.", None

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/nodes/{node_id}/create-all")
    async def node_create_all(request: Request, node_id: str):
        def work(form):
            jobs = service.create_planned_from(node_id)
            if not jobs:
                raise GraphError("Hier ist nichts Geplantes mehr, das sich erstellen ließe.")
            return f"{len(jobs)} Folge(n) in der Warteschlange – sie entstehen nacheinander, Eltern zuerst."

        return await mutate(request, work, focus_url(node_id))

    @app.post("/graph/nodes/{node_id}/remove")
    async def node_remove(request: Request, node_id: str):
        holder: dict = {}

        def work(form):
            node = known(node_id)
            parents = graph.parents(node_id)
            holder["next"] = focus_url(parents[0]["id"]) if parents else "/graph"
            service.remove_planned(node_id)
            return f"„{node['title']}“ entfernt."

        return await mutate(request, work, lambda: holder.get("next", "/graph"))

    @app.post("/episodes/{job_id}/create-all")
    async def job_create_all(request: Request, job_id: str):
        """Produce every still-planned node a plan/expand job proposed (parents first)."""
        def work(form):
            ids = {n["id"] for n in graph.by_origin(job_id) if n["status"] == "planned"}
            for node_id in list(ids):
                ids |= {n["id"] for n in graph.planned_from(node_id)}
            if not ids:
                raise GraphError("Alles aus diesem Auftrag ist schon erstellt oder entfernt.")
            jobs = [service.create_planned(i) for i in topological(graph, ids)]
            return f"{len(jobs)} Folge(n) in der Warteschlange – sie entstehen nacheinander, Eltern zuerst."

        return await mutate(request, work, f"/episodes/{job_id}")

    @app.post("/episodes/{job_id}/follow-ups/{index}/plan")
    async def follow_up_plan(request: Request, job_id: str, index: int):
        """Keep a follow-up suggestion as a planned node under this episode instead of producing it now."""
        def work(form):
            node = graph.by_job(job_id)
            job = store.get(job_id)
            if node is None or job is None:
                raise GraphError("Diese Folge gibt es nicht (mehr).")
            suggestions = (library.load_memory(service.job_dir(job_id)) or {}).get("follow_ups", [])
            if not 0 <= index < len(suggestions):
                raise GraphError("Diesen Vorschlag gibt es nicht (mehr).")
            item = suggestions[index]
            service.add_planned(node["id"], item["title"], item["topic"], goal=item.get("why", ""),
                                kind="builds_on", why=item.get("why", ""))
            return f"„{item['title']}“ ist jetzt als geplante Folge im Graphen."

        return await mutate(request, work, f"/episodes/{job_id}")

    # --- titles ---------------------------------------------------------------------------------------

    def title_failure(message: str, status: int) -> JSONResponse:
        return JSONResponse({"ok": False, "error": message}, status_code=status)

    async def suggest_title(request: Request, prepare: Callable) -> JSONResponse:
        """The shared part of the two suggestion endpoints: login, CSRF, one Claude call, JSON ``{ok, title}``.

        ``prepare(form)`` returns ``(arguments for TitleSuggester.suggest, on_done(model, result))`` or raises
        ``LookupError`` (404) / ``JobError`` / ``GraphError`` (400). A suggestion changes nothing."""
        if not request.session.get("user"):
            return title_failure("Bitte neu anmelden.", 401)
        form = await request.form()
        check_csrf(request, str(form.get("csrf", "")) or request.headers.get("x-csrf-token", ""))
        try:
            arguments, on_done = prepare(form)
        except LookupError as exc:
            return title_failure(str(exc), 404)
        except (GraphError, JobError) as exc:
            return title_failure(str(exc), 400)
        try:
            title, result = await titles.suggest(**arguments)
        except TitleError as exc:
            return title_failure(exc.message, 502 if exc.details else 400)
        on_done(titles.model, result)
        return JSONResponse({"ok": True, "title": title})

    @app.post("/episodes/{job_id}/title/suggest")
    async def episode_title_suggest(request: Request, job_id: str):
        def prepare(form):
            job = store.get(job_id)
            if job is None:
                raise LookupError("Episode nicht gefunden.")
            if job.kind != "episode":
                raise JobError("Nur Episoden haben einen Titel, den man hier ändern kann.")
            if job.active:
                raise JobError("Die Episode läuft gerade – der Titel lässt sich ändern, sobald sie fertig ist.")
            job_dir = service.job_dir(job_id)
            options = service.request(job_id).options
            episode = read_json(job_dir / "episode.json") or read_json(job_dir / "script.json") or {}
            current = " ".join(str(form.get("title", "")).split()) or job.display_title

            def on_done(model, result):  # the cost belongs to the episode like every other call
                log_cost(job_dir, model, result)
                store.update(job_id, cost_usd=episode_cost(job_dir))

            return dict(
                topic=job.topic, language=options.language, research_mode=options.research_mode, current=current,
                summary=str(episode.get("summary", "")),
                chapters=[str(c.get("title", "")) for c in episode.get("chapters", []) if isinstance(c, dict)],
            ), on_done

        return await suggest_title(request, prepare)

    @app.post("/graph/nodes/{node_id}/title/suggest")
    async def node_title_suggest(request: Request, node_id: str):
        """A title for a planned node from what is typed in its form (topic, goal), else from the stored values."""
        def prepare(form):
            node = graph.get(node_id)
            if node is None:
                raise LookupError("Diesen Knoten gibt es nicht (mehr).")
            if node["job_id"]:
                raise GraphError("Das ist schon eine Folge; ihren Titel änderst du auf der Seite der Episode.")
            try:
                language = Language(str(form.get("language", "")) or stored_options(node).get("language")
                                    or settings.default_language)
            except ValueError:
                language = Language(settings.default_language)
            return dict(
                topic=str(form.get("topic", "")).strip() or node["topic"], language=language,
                current=" ".join(str(form.get("title", "")).split()) or node["title"],
                goal=str(form.get("goal", "")).strip() if "goal" in form else node["goal"], covers=node["covers"],
            ), lambda model, result: None

        return await suggest_title(request, prepare)

    @app.post("/episodes/{job_id}/title")
    async def episode_title_save(request: Request, job_id: str):
        """Save a title typed or generated on the episode page (``JobService.set_title``)."""
        if store.get(job_id) is None:
            require_user(request)
            form = await request.form()
            check_csrf(request, str(form.get("csrf", "")) or request.headers.get("x-csrf-token", ""))
            if wants_json(request):
                return title_failure("Episode nicht gefunden.", 404)
            return render(request, "error.html", 404, message="Episode nicht gefunden.")

        async def work(form):
            title = await service.set_title(job_id, str(form.get("title", "")))
            return f"Titel geändert: „{title}“."

        return await mutate(request, work, f"/episodes/{job_id}")

    # --- tags ---------------------------------------------------------------------------------------

    @app.get("/tags")
    async def tags_page(request: Request):
        require_user(request)
        every = graph.tags()
        totals = {}
        for tag in every:
            totals[tag["id"]] = len(graph.nodes_with_tag(tag["id"]))
        return render(request, "tags.html", tree=ordered_tags(every), totals=totals, empty=not every,
                      node_count=len(graph.nodes()))

    def tag_work(request: Request, work: Callable):
        return mutate(request, work, "/tags")

    @app.post("/tags")
    async def tag_create(request: Request):
        def work(form):
            parent = str(form.get("parent", "")).strip() or None
            tag = graph.create_tag(str(form.get("name", "")), str(form.get("description", "")).strip(),
                                   parent=parent, created_by="user")
            return f"Tag „{tag['name']}“ angelegt."

        return await tag_work(request, work)

    @app.post("/tags/{tag_id}/edit")
    async def tag_edit(request: Request, tag_id: int):
        """Rename, describe and/or move a tag (``parent`` empty = top level)."""
        def work(form):
            tag = graph.tag(tag_id)
            if "name" in form and str(form["name"]).strip() != tag["name"]:
                tag = graph.rename_tag(tag_id, str(form["name"]))
            if "description" in form:
                tag = graph.describe_tag(tag_id, str(form["description"]).strip())
            if "parent" in form:
                parent = str(form["parent"]).strip() or None
                if (tag["parent"] or None) != parent:
                    tag = graph.set_tag_parent(tag_id, parent)
            return f"Tag „{tag['name']}“ gespeichert."

        return await tag_work(request, work)

    @app.post("/tags/{tag_id}/merge")
    async def tag_merge(request: Request, tag_id: int):
        def work(form):
            source = graph.tag(tag_id)
            target = str(form.get("target", "")).strip()
            if not target:
                raise GraphError("Bitte den Tag wählen, in den zusammengeführt werden soll.")
            merged = graph.merge_tags(tag_id, target)
            return f"„{source['name']}“ ist jetzt in „{merged['name']}“ aufgegangen."

        return await tag_work(request, work)

    @app.post("/tags/{tag_id}/delete")
    async def tag_delete(request: Request, tag_id: int):
        def work(form):
            tag = graph.tag(tag_id)
            graph.delete_tag(tag_id)
            return f"Tag „{tag['name']}“ gelöscht."

        return await tag_work(request, work)
