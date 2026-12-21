"""Planning a branch of the knowledge graph: after a deep research of the field, Claude plans the nodes.

A plan job runs two stages: the normal research stage (depth ``deep``, overview mode, with a hint that it
maps a field and, when planning from a node, what that node covers) and this one. Its input is
``plan_request.json`` in the job directory::

    {"base_node_id": "..." or null (a new field), "count": 0 (Claude decides) or the number of parts,
     "episode_options": {research_depth, length, language, audience, handout, tts, source_filter},
     "revisions": [{"instruction": "...", "at": "...", "applied": false}]}

The result is ``graph_plan.json`` (title, arc, rationale, changes, ``base_node_id``, the ``parts`` with the
``node_id`` of their planned node, and the ``fixed`` parts that were already produced), and the planned
nodes with their edges (``created_by="plan"``) and tags in the graph. A part's ``builds_on`` indices count 0 =
the base node, 1..n = the parts of this plan (only earlier ones); ``links`` name existing nodes it builds on.
The first parent gets the part's ``kind``, further parents ``builds_on``; a part without any parent hangs
below the base node (if there is one).

"Planung anpassen" adds a revision and re-runs only this stage: the research is reused, the nodes of this plan
that are still planned are replaced, the ones already produced stay fixed (Claude sees them as existing parts).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from app.claude import ClaudeCall
from app.errors import PodcastError
from app.graph_context import tag_tree_text
from app.graph_tools import read_tools, tag_tools
from app.models import MAX_PLANNED, MIN_PLANNED, GraphPlanResult, Source, json_schema, option_dict, options_from_dict
from app.pipeline import proposals
from app.pipeline.research import papers_for_prompt
from app.prompts import render_stage

NAME = "graph_plan"
DESCRIPTION = "Claude plant die Folgen"
REQUEST_FILE = "plan_request.json"
RESULT_FILE = "graph_plan.json"
TOOLS = ["Read", "Grep", "WebSearch", "WebFetch"]
MAX_TURNS = 40
MAX_SEARCHES = 5
MAX_ATTEMPTS = 2

# Appended to the research request of a planning job.
RESEARCH_HINT = (
    "This research prepares a whole branch of a podcast's knowledge graph, not a single episode. Map the field "
    "broadly: its foundations, the main lines of work and how they relate, the key papers of each, the current "
    "state of the art, open problems and controversies, so that it can be split into a sequence of episodes that "
    "build on each other."
)


def load_request(job_dir: Path) -> dict:
    return json.loads((job_dir / REQUEST_FILE).read_text(encoding="utf-8"))


def save_request(job_dir: Path, data: dict) -> None:
    (job_dir / REQUEST_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def pending_revisions(job_dir: Path) -> list[str]:
    path = job_dir / REQUEST_FILE
    if not path.exists():
        return []
    return [r["instruction"] for r in load_request(job_dir).get("revisions", []) if not r.get("applied")]


def is_done(ctx) -> bool:
    return ctx.path(RESULT_FILE).exists() and not pending_revisions(ctx.job_dir)


def problems(result: GraphPlanResult, count: int, revising: bool, has_base: bool, known_ids: set[str]) -> list[str]:
    found = []
    n = len(result.parts)
    if count and not revising and n != count:
        found.append(f"Plan exactly {count} parts (you returned {n}).")
    elif not count and not MIN_PLANNED <= n <= MAX_PLANNED and not (revising and n >= 1):
        found.append(f"Plan between {MIN_PLANNED} and {MAX_PLANNED} parts (you returned {n}).")
    for i, part in enumerate(result.parts):
        number = i + 1
        if not part.topic.strip():
            found.append(f"Part {number} has no topic.")
        if not part.title.strip():
            found.append(f"Part {number} has no title.")
        for b in part.builds_on:
            if b == 0 and not has_base:
                found.append(f"Part {number} builds on index 0, but there is no base node; use the number of an "
                             "earlier part or `links`.")
            elif not 0 <= b < number:
                found.append(f"Part {number} has an invalid builds_on index {b}: use 0 for the base node or the "
                             f"number of an earlier part (1 to {i}).")
        for node_id in part.links:
            if node_id not in known_ids:
                found.append(f"Part {number} links to `{node_id}`, which is not an existing node.")
    return found


def _clean(result: GraphPlanResult) -> dict:
    data = result.model_dump()
    for part in data["parts"]:
        part["builds_on"] = list(dict.fromkeys(part["builds_on"]))  # keep the order: the first parent gets `kind`
        part["links"] = list(dict.fromkeys(part["links"]))
        part["covers"] = proposals.clean_list(part["covers"], proposals.MAX_COVERS)
        part["sources"] = proposals.clean_list(part["sources"], proposals.MAX_SOURCES)
        part["tags"] = proposals.clean_list(part["tags"], proposals.MAX_TAGS)
    return data


async def run(ctx) -> None:
    request = load_request(ctx.job_dir)
    graph = ctx.graph
    base_id = request.get("base_node_id")
    base = graph.get(base_id) if base_id else None
    if base_id and base is None:
        raise PodcastError("Der Knoten, ab dem geplant werden sollte, existiert nicht mehr (er wurde gelöscht). "
                           "Starte die Planung an einem anderen Knoten oder als neues Gebiet.")
    origin = ctx.job_dir.name
    shown = [r for r in request.get("revisions", []) if not r.get("applied")]  # all pending ones are shown
    revisions = [r["instruction"] for r in shown]
    revising = bool(revisions) and ctx.path(RESULT_FILE).exists()
    mine = graph.by_origin(origin)
    replacement = proposals.remove_planned(graph, origin, base["id"] if base else None, dry_run=True)
    fixed = [n for n in mine if n["job_id"]] + replacement.kept  # produced or touched: stay as they are
    replaced = replacement.removed
    options = options_from_dict(request.get("episode_options"))
    count = int(request.get("count") or 0)
    sources = [Source(**s) for s in json.loads(ctx.path("sources.json").read_text(encoding="utf-8"))]
    previous = json.loads(ctx.path(RESULT_FILE).read_text(encoding="utf-8")) if revising else {}
    gone = {n["id"] for n in replaced}
    prompt = render_stage(
        "graph_plan", goal=ctx.request.topic, count=count, min_parts=MIN_PLANNED, max_parts=MAX_PLANNED,
        minutes=options.length.minutes, audience=options.audience.value,
        notes=ctx.path("research.md").read_text(encoding="utf-8"), sources=sources,
        papers=papers_for_prompt(ctx.job_dir),
        base=proposals.describe(ctx.settings, graph, base) if base else None,
        library=proposals.catalog(ctx.settings, graph, exclude=gone | ({base["id"]} if base else set())),
        tag_tree=tag_tree_text(graph),
        plan_title=previous.get("title", ""), plan_arc=previous.get("arc", ""),
        existing=[{"id": n["id"], "title": n["title"], "status": n["status"], "goal": n["goal"]} for n in fixed],
        current=[{"title": n["title"], "goal": n["goal"]} for n in replaced] if revising else [],
        history=[r["instruction"] for r in request.get("revisions", []) if r.get("applied")],
        revisions=revisions if revising else [], wishes=revisions if not revising else [],
        searches=MAX_SEARCHES,
        language_name=ctx.request.options.language.english_name,
    )
    model = ctx.settings.research_main_model
    tools = read_tools(graph, ctx.settings.episodes_dir) + tag_tools(graph)
    known_ids = {n["id"] for n in graph.nodes()} - gone
    session_id, found = None, []
    await ctx.notify(NAME, "Claude plant die Folgen" + (" (Überarbeitung)" if revising else ""))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if found:
            await ctx.notify(NAME, f"Planung, Versuch {attempt} von {MAX_ATTEMPTS}: {proposals.retry_reason(found)}")
        result = await ctx.run_claude(ClaudeCall(
            prompt=prompt, cwd=ctx.job_dir, tools=TOOLS, system_append=ctx.blocks["system"], custom_tools=tools,
            output_schema=json_schema(GraphPlanResult), max_turns=MAX_TURNS, model=model, resume=session_id,
            label="Planung" if attempt == 1 else "Planung (Nachbesserung)",
        ))
        session_id = result.session_id
        try:
            plan_result = GraphPlanResult.model_validate(result.structured)
            found = problems(plan_result, count, revising, base is not None, known_ids)
        except ValidationError as exc:
            plan_result, found = None, [f"The JSON does not match the schema: {exc}"]
        ctx.log_claude(NAME, model, result, attempt=attempt, planned=len(plan_result.parts) if plan_result else None,
                       problems=found)
        if not found:
            break
        prompt = "The plan does not meet the requirements yet:\n- " + "\n- ".join(found) + \
                 "\n\nReturn the complete, corrected plan."
    else:
        raise PodcastError(
            f"Claude hat nach {MAX_ATTEMPTS} Versuchen keinen brauchbaren Plan geliefert ({'; '.join(found)}). "
            "Mit „Fortsetzen“ erneut versuchen.", "\n".join(found))

    data = _clean(plan_result)
    await ctx.notify(NAME, f"{len(data['parts'])} Knoten werden angelegt")
    replacement = proposals.remove_planned(graph, origin, base["id"] if base else None)  # replaced; produced/touched ones stay
    node_options = option_dict(options)
    ids: list[str | None] = [base["id"] if base else None]  # index 0 = the base node
    for part_data, part in zip(data["parts"], plan_result.parts):
        node = replacement.carry_over(graph, proposals.add_planned(graph, origin, part, node_options))
        parents = [ids[b] for b in part_data["builds_on"]] + part_data["links"]
        if not parents and base:
            parents = [base["id"]]
        for position, parent in enumerate(dict.fromkeys(parents)):
            proposals.connect(graph, parent, node["id"], part.kind if position == 0 else "builds_on",
                              part.why if position == 0 else "")
        ids.append(node["id"])
        part_data["node_id"] = node["id"]
        part_data["tags"] = graph.node_tags(node["id"])
    data["base_node_id"] = base["id"] if base else None
    data["fixed"] = [{"node_id": n["id"], "title": n["title"], "status": n["status"]} for n in fixed]
    ctx.path(RESULT_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    request = load_request(ctx.job_dir)  # revisions added while Claude worked stay pending
    for revision in request.get("revisions", []):
        if not revision.get("applied") and any(revision.get("instruction") == s["instruction"]
                                               and revision.get("at") == s.get("at") for s in shown):
            revision["applied"] = True
    request["planned_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save_request(ctx.job_dir, request)
    ctx.log.write("graph_plan", stage=NAME, parts=len(data["parts"]), fixed=len(fixed), revision=revising,
                  title=data["title"])
    await ctx.set_title(data["title"])
