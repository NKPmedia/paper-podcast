"""Expansion: quick proposals for new planned nodes around one node of the knowledge graph.

An expand job has this one stage. Its input is ``expand_request.json`` in the job directory::

    {"node_id": "...", "mode": "deepen" | "broaden", "hint": "", "count": 0 (3 to 5) or the number wanted,
     "episode_options": {research_depth, length, language, audience, handout, tts, source_filter}}

One Claude call (a few web searches, the read-only graph tools and the tag tools) proposes the nodes; the
code then creates them as planned nodes (``origin`` = this job, ``options`` = ``episode_options``), the
edges from the base node (``created_by="plan"``) and their tags. The result is ``expand.json``::

    {"node_id", "mode", "hint", "rationale", "nodes": [{"node_id", "title", "topic", "goal", "covers", "why",
     "kind", "tags"}], "kept": [{"node_id", "title"}]}

A retry removes the proposals of the earlier attempt that are still planned and untouched; ones the user connected
to other nodes are kept (``kept``, shown to Claude as existing children of the base node), and a new proposal with
the title of a removed one inherits its options and tags.

Quick lane: the worker runs expand jobs separately from episodes, so they never wait behind one.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from app.claude import ClaudeCall
from app.errors import PodcastError
from app.graph_context import tag_tree_text
from app.graph_tools import read_tools, tag_tools
from app.models import (
    MAX_EXPANDED, MIN_EXPANDED, ExpansionResult, json_schema, option_dict, options_from_dict,
)
from app.pipeline import proposals
from app.prompts import render_stage

NAME = "expand"
DESCRIPTION = "Claude sucht Vorschläge rund um den Knoten"
REQUEST_FILE = "expand_request.json"
RESULT_FILE = "expand.json"
TOOLS = ["WebSearch", "WebFetch"]
MAX_TURNS = 30
MAX_SEARCHES = 3
MAX_ATTEMPTS = 2
MODES = ("deepen", "broaden")
DEFAULT_KIND = {"deepen": "deepens", "broaden": "broadens"}
MODE_LABELS = {"deepen": "Vertiefen", "broaden": "Erweitern"}


def load_request(job_dir: Path) -> dict:
    return json.loads((job_dir / REQUEST_FILE).read_text(encoding="utf-8"))


def save_request(job_dir: Path, data: dict) -> None:
    (job_dir / REQUEST_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_done(ctx) -> bool:
    return ctx.path(RESULT_FILE).exists()


def problems(result: ExpansionResult, count: int) -> list[str]:
    found = []
    n = len(result.nodes)
    if count and n != count:
        found.append(f"Propose exactly {count} nodes (you returned {n}).")
    elif not count and not MIN_EXPANDED <= n <= MAX_EXPANDED:
        found.append(f"Propose between {MIN_EXPANDED} and {MAX_EXPANDED} nodes (you returned {n}).")
    for i, node in enumerate(result.nodes):
        if not node.topic.strip():
            found.append(f"Node {i + 1} has no topic.")
        if not node.title.strip():
            found.append(f"Node {i + 1} has no title.")
    return found


async def run(ctx) -> None:
    request = load_request(ctx.job_dir)
    graph = ctx.graph
    base = graph.get(request["node_id"])
    if base is None:
        raise PodcastError("Der Knoten, zu dem Vorschläge gesucht werden sollten, existiert nicht mehr (er wurde "
                           "gelöscht). Starte die Erweiterung an einem anderen Knoten.")
    mode, count = request["mode"], int(request.get("count") or 0)
    options = options_from_dict(request.get("episode_options"))
    origin = ctx.job_dir.name
    replacement = proposals.remove_planned(graph, origin, base["id"])  # a retry starts over; touched nodes stay
    base_info = proposals.describe(ctx.settings, graph, base)
    prompt = render_stage(
        "expand", mode=mode, hint=request.get("hint", ""), count=count,
        min_nodes=MIN_EXPANDED, max_nodes=MAX_EXPANDED, minutes=options.length.minutes, audience=options.audience.value,
        base=base_info, library=proposals.catalog(ctx.settings, graph, exclude={base["id"]} | {n["id"] for n in replacement.kept}),
        tag_tree=tag_tree_text(graph), searches=MAX_SEARCHES, language_name=options.language.english_name,
    )
    model = ctx.settings.research_main_model
    tools = read_tools(graph, ctx.settings.episodes_dir) + tag_tools(graph)
    label = f"{MODE_LABELS[mode]}: Vorschläge"
    session_id, found = None, []
    await ctx.notify(NAME, f"Claude sucht Vorschläge zum Knoten „{base['title'][:60]}“")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if found:
            await ctx.notify(NAME, f"Vorschläge, Versuch {attempt} von {MAX_ATTEMPTS}: {proposals.retry_reason(found)}")
        result = await ctx.run_claude(ClaudeCall(
            prompt=prompt, cwd=ctx.job_dir, tools=TOOLS, system_append=ctx.blocks["system"], custom_tools=tools,
            output_schema=json_schema(ExpansionResult), max_turns=MAX_TURNS, model=model, resume=session_id,
            label=label if attempt == 1 else f"{label} (Nachbesserung)",
        ))
        session_id = result.session_id
        try:
            expansion = ExpansionResult.model_validate(result.structured)
            found = problems(expansion, count)
        except ValidationError as exc:
            expansion, found = None, [f"The JSON does not match the schema: {exc}"]
        ctx.log_claude(NAME, model, result, attempt=attempt, proposed=len(expansion.nodes) if expansion else None,
                       problems=found)
        if not found:
            break
        prompt = "The proposals do not meet the requirements yet:\n- " + "\n- ".join(found) + \
                 "\n\nReturn the complete, corrected list."
    else:
        raise PodcastError(
            f"Claude hat nach {MAX_ATTEMPTS} Versuchen keine brauchbaren Vorschläge geliefert ({'; '.join(found)}). "
            "Mit „Fortsetzen“ erneut versuchen.", "\n".join(found))

    await ctx.notify(NAME, f"{len(expansion.nodes)} Knoten werden angelegt")
    node_options = option_dict(options)
    created = []
    for proposal in expansion.nodes:
        node = replacement.carry_over(graph, proposals.add_planned(graph, origin, proposal, node_options))
        kind = proposal.kind or DEFAULT_KIND[mode]
        proposals.connect(graph, base["id"], node["id"], kind, proposal.why)
        created.append({
            "node_id": node["id"], "title": node["title"], "topic": node["topic"], "goal": node["goal"],
            "covers": node["covers"], "why": " ".join(proposal.why.split()), "kind": kind,
            "tags": graph.node_tags(node["id"]),
        })
    data = {"node_id": base["id"], "mode": mode, "hint": request.get("hint", ""),
            "rationale": expansion.rationale.strip(), "nodes": created,
            "kept": [{"node_id": n["id"], "title": n["title"]} for n in replacement.kept]}
    ctx.path(RESULT_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    ctx.log.write("expand", stage=NAME, node=base["id"], mode=mode, created=len(created))
    await ctx.set_title(f"{MODE_LABELS[mode]}: {base['title']}")
