"""Stage 6: remember the episode, tag it, link it into the graph, suggest follow-ups → memory.json.

Claude summarizes the finished script twice (a one-line mini summary that every
later prompt sees, and a longer reference summary that a later script writer reads
only when it refers back), names the key concepts and suggests up to five
follow-up episodes. In the same call it manages the knowledge graph through tools: it tags the
episode (3–8 tags, reusing the shared vocabulary) and links it to up to three related nodes.
Afterwards the code adds ``mentions`` edges for the episodes the script referred to and, if
Claude left the node untagged, tags it with its key concepts.

The episode is already finished, so a failure here is logged and does not fail the job;
"Neu erzeugen ab Verknüpfung" runs this step again.
"""

from __future__ import annotations

import json

from app import graph_context, library
from app.claude import ClaudeCall
from app.graph import GraphError
from app.graph_tools import link_tools, read_tools, tag_tools
from app.models import MAX_FOLLOW_UPS, EpisodeMemory, Script, Source, json_schema
from app.prompts import render_stage

NAME = "memory"
DESCRIPTION = "Claude fasst die Folge zusammen und schlägt Folgeepisoden vor"

MAX_TURNS = 24  # summaries plus the tool calls for tags and links
MAX_FALLBACK_TAGS = 5
MINI_CHARS = 300


def is_done(ctx) -> bool:
    return ctx.path(library.MEMORY_FILE).exists()


def dialogue_text(script: Script, names: dict[str, str]) -> str:
    parts = []
    for chapter in script.chapters:
        parts.append(f"## {chapter.title}")
        parts.extend(f"{names[line.speaker]}: {line.text}" for line in chapter.lines)
    return "\n\n".join(parts)


def _clean(memory: EpisodeMemory) -> dict:
    data = memory.model_dump()
    data["mini_summary"] = " ".join(memory.mini_summary.split())[:MINI_CHARS]
    data["key_concepts"] = [c.strip() for c in memory.key_concepts if c.strip()][:10]
    data["follow_ups"] = [
        {k: " ".join(getattr(f, k).split()) for k in ("title", "topic", "why")}
        for f in memory.follow_ups if f.topic.strip()
    ][:MAX_FOLLOW_UPS]
    return data


def update_graph(ctx, node: dict, script: Script, memory: dict) -> None:
    """The code's part of the graph update: ``mentions`` edges and fallback tags."""
    graph = ctx.graph
    for ref in script.episode_references:
        target = graph.by_job(ref.id)
        if target and target["id"] != node["id"]:
            try:
                graph.add_edge(target["id"], node["id"], "mentions", " ".join(ref.how.split()), created_by="auto")
            except GraphError:
                pass
    if not graph.node_tags(node["id"]):  # Claude tagged nothing: fall back to the key concepts
        names = []
        for concept in memory["key_concepts"][:MAX_FALLBACK_TAGS]:
            try:
                names.append(graph.create_tag(concept, created_by="agent")["name"])
            except GraphError:
                continue
        if names:
            graph.tag_node(node["id"], names)
            ctx.log.write("fallback_tags", stage=NAME, tags=names)


async def run(ctx) -> None:
    script = Script.model_validate_json(ctx.path("script.json").read_text(encoding="utf-8"))
    sources = [Source(**s) for s in json.loads(ctx.path("sources.json").read_text(encoding="utf-8"))]
    opts = ctx.request.options
    known = library.entries(ctx.settings.episodes_dir, exclude=ctx.job_dir.name,
                            include=graph_context.parent_job_ids(ctx.graph, ctx.job_dir.name))
    node = ctx.graph.by_job(ctx.job_dir.name)  # None for an episode made outside the web app (CLI)
    neighbours = graph_context.neighbor_context(ctx.settings, ctx.graph, ctx.job_dir.name)
    prompt = render_stage(
        "memory",
        topic=ctx.request.topic,
        title=script.title,
        summary=script.summary,
        dialogue=dialogue_text(script, {"host": ctx.prompt_context["host_name"],
                                        "expert": ctx.prompt_context["expert_name"]}),
        sources=sources,
        library=known,
        node=node,
        graph=neighbours,
        linked=ctx.graph.parents(node["id"]) + ctx.graph.children(node["id"]) if node else [],
        tag_tree=graph_context.tag_tree_text(ctx.graph),
        max_follow_ups=MAX_FOLLOW_UPS,
        language_name=opts.language.english_name,
    )
    model = ctx.settings.script_model
    graph_tools = read_tools(ctx.graph, ctx.settings.episodes_dir)
    if node:
        graph_tools += tag_tools(ctx.graph) + link_tools(ctx.graph, node["id"])
    await ctx.notify(NAME, "Claude fasst die Folge zusammen" + (", vergibt Tags und verknüpft sie" if node else ""))
    try:
        result = await ctx.run_claude(ClaudeCall(
            prompt=prompt, cwd=ctx.job_dir, tools=[], system_append=ctx.blocks["system"],
            custom_tools=graph_tools,
            output_schema=json_schema(EpisodeMemory), max_turns=MAX_TURNS, model=model,
            label="Zusammenfassung und Folgevorschläge",
        ))
        memory = _clean(EpisodeMemory.model_validate(result.structured))
    except Exception as exc:  # the audio is done; never fail the episode here
        ctx.log.write("memory_failed", stage=NAME, error=f"{type(exc).__name__}: {exc}"[:2000])
        return
    ctx.log_claude(NAME, model, result, follow_ups=len(memory["follow_ups"]))
    known_ids = {e["id"] for e in known}
    memory["references"] = [r.model_dump() for r in script.episode_references if r.id in known_ids]
    memory["language"] = opts.language.value
    if node:
        await ctx.notify(NAME, "Tags und Verknüpfungen werden eingetragen")
        try:
            update_graph(ctx, node, script, memory)
        except Exception as exc:  # the graph is a bonus; the memory file below is what counts
            ctx.log.write("graph_update_failed", stage=NAME, error=f"{type(exc).__name__}: {exc}"[:2000])
    ctx.path(library.MEMORY_FILE).write_text(json.dumps(memory, ensure_ascii=False, indent=2), encoding="utf-8")
