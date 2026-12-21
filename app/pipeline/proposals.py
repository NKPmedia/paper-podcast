"""Shared by the expansion and planning stages: turn Claude's proposals into planned graph nodes.

A proposal becomes a *planned* node (no job yet) whose ``origin`` is the id of the job that proposed it,
with its tags (missing ones are created as agent tags) and the episode options it will be produced with.
Re-running a stage first removes the nodes of the same origin that are still planned, so a retry or a
revision never leaves duplicates; nodes that were produced in the meantime stay.
"""

from __future__ import annotations

import logging

from app import library
from app.graph import GraphError, GraphStore

log = logging.getLogger(__name__)

MAX_TAGS = 6
MAX_CATALOG = 80  # nodes shown to Claude as the library
MAX_COVERS, MAX_SOURCES = 8, 6


def clean_list(items, limit: int) -> list[str]:
    """Stripped, non-empty strings (single-line), at most ``limit``."""
    return [" ".join(str(i).split()) for i in items if str(i).strip()][:limit]


def remove_planned(graph: GraphStore, origin: str) -> int:
    """Delete the still-planned nodes proposed by ``origin``; returns how many."""
    planned = [n for n in graph.by_origin(origin) if not n["job_id"]]
    for node in planned:
        graph.delete_node(node["id"])
    return len(planned)


def tag_node(graph: GraphStore, node_id: str, names) -> list[str]:
    """Tag a node, creating the tags that do not exist yet (agent tags, top level). Bad names are skipped."""
    found = []
    for name in clean_list(names, MAX_TAGS):
        try:
            found.append(graph.create_tag(name, created_by="agent")["name"])
        except GraphError:
            log.info("Skipped an unusable tag name: %r", name)
    if found:
        graph.tag_node(node_id, found)
    return found


def add_planned(graph: GraphStore, origin: str, proposal, options: dict) -> dict:
    """The planned node for one proposal (``ExpandedNode`` or ``PlannedPart``), with its tags."""
    node = graph.add_node(
        " ".join(proposal.title.split())[:120] or proposal.topic[:120], proposal.topic.strip(),
        goal=proposal.goal.strip(), covers=clean_list(proposal.covers, MAX_COVERS),
        sources=clean_list(getattr(proposal, "sources", []), MAX_SOURCES), options=options, origin=origin)
    tag_node(graph, node["id"], proposal.tags)
    return node


def connect(graph: GraphStore, src: str, dst: str, kind: str, why: str = "") -> bool:
    """A planned edge; a refused one (cycle, duplicate) is only logged."""
    try:
        graph.add_edge(src, dst, kind, " ".join(why.split()), created_by="plan")
        return True
    except GraphError as exc:
        log.warning("Edge %s → %s skipped: %s", src, dst, exc)
        return False


def catalog(settings, graph: GraphStore, exclude: set[str] = frozenset(), limit: int = MAX_CATALOG) -> list[dict]:
    """The library for a prompt: every node (newest first) as id, status, title, tags and, for finished
    episodes, the mini summary."""
    items = []
    for node in reversed(graph.nodes()):
        if node["id"] in exclude:
            continue
        memory = library.episode(settings.episodes_dir, node["job_id"]) if node["job_id"] else None
        items.append({"id": node["id"], "status": node["status"], "title": node["title"], "tags": node["tags"],
                      "mini": (memory or {}).get("mini") or node["goal"]})
        if len(items) >= limit:
            break
    return items


def describe(settings, graph: GraphStore, node: dict) -> dict:
    """What a prompt shows about the base node: its text (goal/covers when planned, summaries when finished),
    tags and the neighbours with kind and reason (planned ones included)."""
    memory = library.episode(settings.episodes_dir, node["job_id"]) if node["job_id"] else None
    memory = memory or {}

    def neighbour(item: dict) -> dict:
        return {"id": item["id"], "title": item["title"], "kind": item["kind"], "why": item["why"],
                "status": item["status"], "goal": item["goal"]}

    return {
        "id": node["id"], "title": node["title"], "topic": node["topic"], "status": node["status"],
        "goal": node["goal"], "covers": node["covers"], "tags": node["tags"],
        "mini": memory.get("mini", ""), "reference": memory.get("reference", ""),
        "key_concepts": memory.get("key_concepts", []),
        "parents": [neighbour(p) for p in graph.parents(node["id"]) if p["kind"] != "mentions"],
        "children": [neighbour(c) for c in graph.children(node["id"]) if c["kind"] != "mentions"],
    }


def describe_text(settings, graph: GraphStore, node: dict, limit: int = 3500) -> str:
    """``describe`` as plain text, for the research hint of a planning job."""
    d = describe(settings, graph, node)
    lines = [f"Base node: {d['title']} ({d['status']}). {d['topic']}"]
    if d["goal"]:
        lines.append(f"Goal: {d['goal']}")
    if d["mini"]:
        lines.append(f"Summary: {d['mini']}")
    if d["reference"]:
        lines.append(f"Detailed summary:\n{d['reference']}")
    if d["key_concepts"]:
        lines.append("Key concepts: " + ", ".join(d["key_concepts"]))
    if d["parents"]:
        lines.append("It builds on: " + "; ".join(p["title"] for p in d["parents"]))
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit].rstrip() + " …"
