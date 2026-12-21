"""Custom tools that let Claude read the knowledge graph and manage tags and links.

Three groups, each returning a list of ``ToolSpec`` (they appear to Claude as ``mcp__podcast__<name>``):

* ``read_tools``  – read-only navigation (search, node details, neighbours, research notes, tag tree)
* ``tag_tools``   – manage the shared tag vocabulary and tag nodes (no delete: only the user deletes tags)
* ``link_tools``  – let the episode being produced link itself to related nodes

Tool texts are English and compact (one line per node: ``id · status · title · tags``). Mistakes raise
``ToolError`` with a message that tells Claude how to fix the call.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from pathlib import Path

from app.claude import ToolError, ToolSpec
from app.graph import STRUCTURAL, GraphError, GraphStore
from app.library import load_memory

MAX_SEARCH_LINES = 20
MAX_DEPTH = 3
RESEARCH_PAGE = 300  # default lines per graph_research call
MAX_NEIGHBOR_LINES = 40


def _schema(properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


def _str(description: str) -> dict:
    return {"type": "string", "description": description}


def _guarded(fn: Callable[[dict], str]) -> Callable[[dict], str]:
    """GraphError (German, user-grade) becomes a ToolError for Claude."""

    def run(args: dict) -> str:
        try:
            return fn(args)
        except GraphError as exc:
            raise ToolError(str(exc)) from exc

    return run


def _line(node: dict) -> str:
    tags = ", ".join(node.get("tags") or []) or "-"
    return f"{node['id']} · {node['status']} · {node['title']} · {tags}"


def _names(value, what: str = "tags") -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise ToolError(f"'{what}' must be a non-empty list of strings.")
    return value


def _node_or_error(graph: GraphStore, node_id) -> dict:
    node = graph.get(str(node_id or "").strip())
    if not node:
        raise ToolError(f"Unknown node '{node_id}'. Find node ids with graph_search or graph_neighbors.")
    return node


def _tag_or_error(graph: GraphStore, name, what: str = "tag") -> dict:
    found = graph.find_tag(str(name or ""))
    if not found:
        similar = [t["name"] for t in graph.search_tags(str(name or ""))]
        hint = f" Similar existing tags: {', '.join(similar)}." if similar else " There are no similar tags."
        raise ToolError(f"Unknown {what} '{name}'.{hint} Create it with create_tag first if it is really new.")
    return found


def _memory(episodes_dir: Path, node: dict) -> dict:
    return (load_memory(episodes_dir / node["job_id"]) or {}) if node.get("job_id") else {}


# ---- read-only tools ---------------------------------------------------------------------------


def read_tools(graph: GraphStore, episodes_dir: Path) -> list[ToolSpec]:
    """Read-only graph navigation for research, script, expansion and planning calls."""

    def search(args: dict) -> str:
        query = str(args.get("query") or "").strip().lower()
        tag = str(args.get("tag") or "").strip()
        if not query and not tag:
            raise ToolError("Give a query, a tag, or both.")
        nodes = graph.nodes_with_tag(_tag_or_error(graph, tag)["name"]) if tag else graph.nodes()
        if query:
            words = query.split()

            def haystack(node: dict) -> str:
                memory = _memory(episodes_dir, node)
                parts = [node["title"], node["topic"], node["goal"], " ".join(node["tags"]),
                         memory.get("mini_summary", ""), " ".join(memory.get("key_concepts", []))]
                return " ".join(parts).lower()

            nodes = [n for n in nodes if all(w in haystack(n) for w in words)]
        if not nodes:
            return "No matching nodes."
        lines = [_line(n) for n in nodes[:MAX_SEARCH_LINES]]
        if len(nodes) > MAX_SEARCH_LINES:
            lines.append(f"… {len(nodes) - MAX_SEARCH_LINES} more; narrow the search.")
        return "\n".join(lines)

    def node(args: dict) -> str:
        n = _node_or_error(graph, args.get("node_id"))
        out = [f"{n['id']} · {n['status']} · {n['title']}", f"Topic: {n['topic']}",
               f"Tags: {', '.join(n['tags']) or '-'}"]
        for label, items in (("Builds on (parents)", graph.parents(n["id"])), ("Leads to (children)", graph.children(n["id"]))):
            if items:
                out.append(f"{label}:")
                out += [f"  - {_line(i)} [{i['kind']}{': ' + i['why'] if i['why'] else ''}]" for i in items]
        if n["status"] == "planned":
            if n["goal"]:
                out.append(f"Planned goal: {n['goal']}")
            if n["covers"]:
                out.append("Planned to cover: " + "; ".join(n["covers"]))
        memory = _memory(episodes_dir, n)
        if memory.get("mini_summary"):
            out.append(f"Summary: {memory['mini_summary']}")
        if memory.get("reference_summary"):
            out.append(f"Reference summary:\n{memory['reference_summary']}")
        if memory.get("key_concepts"):
            out.append("Key concepts: " + ", ".join(memory["key_concepts"]))
        if n["job_id"] and (episodes_dir / n["job_id"] / "research.md").is_file():
            out.append("Research notes available via graph_research.")
        return "\n".join(out)

    def neighbors(args: dict) -> str:
        n = _node_or_error(graph, args.get("node_id"))
        try:
            depth = int(args.get("depth") or 1)
        except (TypeError, ValueError):
            raise ToolError("'depth' must be a number from 1 to 3.") from None
        depth = max(1, min(depth, MAX_DEPTH))
        around = graph.neighborhood(n["id"], depth)
        nodes = {x["id"]: x for x in around["nodes"]}
        seen, queue, lines = {n["id"]: 0}, deque([n["id"]]), []
        while queue:
            current = queue.popleft()
            if seen[current] >= depth:
                continue
            for e in around["edges"]:
                if current not in (e["src"], e["dst"]):
                    continue
                other = e["dst"] if e["src"] == current else e["src"]
                if other in seen:
                    continue
                seen[other] = seen[current] + 1
                queue.append(other)
                arrow = f"{other} → {current}" if e["dst"] == current else f"{current} → {other}"
                lines.append(f"d{seen[other]} · {_line(nodes[other])} · {e['kind']} ({arrow})"
                             + (f": {e['why']}" if e["why"] else ""))
        if not lines:
            return "No neighbours."
        if len(lines) > MAX_NEIGHBOR_LINES:
            lines = lines[:MAX_NEIGHBOR_LINES] + ["… more neighbours omitted; use a smaller depth."]
        return "\n".join(lines)

    def research(args: dict) -> str:
        n = _node_or_error(graph, args.get("node_id"))
        if not n["job_id"]:
            raise ToolError(f"Node {n['id']} is only planned; it has no research notes yet.")
        path = episodes_dir / n["job_id"] / "research.md"
        if not path.is_file():
            raise ToolError(f"Node {n['id']} has no research notes (episode not researched yet or failed).")
        try:
            offset = max(0, int(args.get("offset") or 0))
            limit = max(1, int(args.get("limit") or RESEARCH_PAGE))
        except (TypeError, ValueError):
            raise ToolError("'offset' and 'limit' must be numbers.") from None
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        page = lines[offset:offset + limit]
        if not page:
            raise ToolError(f"Offset {offset} is past the end ({len(lines)} lines).")
        end = offset + len(page)
        head = f"Lines {offset + 1}-{end} of {len(lines)}" + (f"; next: offset={end}" if end < len(lines) else "; end")
        return head + "\n" + "\n".join(page)

    def list_tags(args: dict) -> str:
        tags = graph.tags()
        if not tags:
            return "No tags yet."
        children: dict = {}
        for t in tags:
            children.setdefault(t["parent_id"], []).append(t)
        out: list[str] = []

        def walk(parent_id, depth: int) -> None:
            for t in children.get(parent_id, []):
                out.append(f"{'  ' * depth}- {t['name']} ({t['count']})" + (f": {t['description']}" if t["description"] else ""))
                walk(t["id"], depth + 1)

        walk(None, 0)
        return "\n".join(out)

    return [
        ToolSpec("graph_search", "Search the podcast knowledge graph. Matches title, topic, planned goal, tags and "
                 "summaries of finished episodes; `tag` also includes sub-tags. Max 20 lines: id · status · title · tags.",
                 _schema({"query": _str("Words that must all appear (optional if tag is given)"),
                          "tag": _str("Tag name (optional)")}), _guarded(search)),
        ToolSpec("graph_node", "Details of one node: status, tags, parents/children with edge kinds, planned goal, and "
                 "for finished episodes the summaries and key concepts.",
                 _schema({"node_id": _str("Node id, e.g. n1a2b3c4d")}, ["node_id"]), _guarded(node)),
        ToolSpec("graph_neighbors", "Nodes around a node, up to 3 hops (undirected), one line each with the edge kind.",
                 _schema({"node_id": _str("Node id"),
                          "depth": {"type": "integer", "description": "Hops, 1-3 (default 1)"}}, ["node_id"]),
                 _guarded(neighbors)),
        ToolSpec("graph_research", "Read the research notes (research.md) of a finished episode, paged by lines.",
                 _schema({"node_id": _str("Node id"),
                          "offset": {"type": "integer", "description": "First line, 0-based (default 0)"},
                          "limit": {"type": "integer", "description": f"Lines per page (default {RESEARCH_PAGE})"}},
                         ["node_id"]), _guarded(research)),
        ToolSpec("list_tags", "The tag tree with node counts and descriptions.", _schema({}), _guarded(list_tags)),
    ]


# ---- tag management ------------------------------------------------------------------------------


def tag_tools(graph: GraphStore) -> list[ToolSpec]:
    """Manage the shared tag vocabulary and tag nodes. Tags must exist before they are attached."""

    def create(args: dict) -> str:
        parent = str(args.get("parent") or "").strip()
        if parent:
            _tag_or_error(graph, parent, "parent tag")
        existed = graph.find_tag(str(args.get("name") or "")) is not None
        tag = graph.create_tag(args.get("name"), str(args.get("description") or ""), parent or None)
        return f"Tag '{tag['name']}' {'already exists' if existed else 'created'} (path: {tag['path']})."

    def tag_node(args: dict) -> str:
        node = _node_or_error(graph, args.get("node_id"))
        names = _names(args.get("tags"))
        for name in names:
            _tag_or_error(graph, name)
        return f"Tags of {node['id']}: {', '.join(graph.tag_node(node['id'], names))}"

    def untag_node(args: dict) -> str:
        node = _node_or_error(graph, args.get("node_id"))
        return f"Tags of {node['id']}: {', '.join(graph.untag_node(node['id'], _names(args.get('tags')))) or '-'}"

    def rename(args: dict) -> str:
        tag = _tag_or_error(graph, args.get("name"))
        return f"Renamed to '{graph.rename_tag(tag['name'], args.get('new_name'))['name']}'."

    def set_parent(args: dict) -> str:
        tag = _tag_or_error(graph, args.get("name"))
        parent = str(args.get("parent") or "").strip()
        if parent:
            _tag_or_error(graph, parent, "parent tag")
        return f"Path is now: {graph.set_tag_parent(tag['name'], parent or None)['path']}"

    def describe(args: dict) -> str:
        tag = _tag_or_error(graph, args.get("name"))
        graph.describe_tag(tag["name"], str(args.get("description") or ""))
        return f"Description of '{tag['name']}' updated."

    def merge(args: dict) -> str:
        source, target = _tag_or_error(graph, args.get("source"), "source tag"), _tag_or_error(graph, args.get("target"), "target tag")
        merged = graph.merge_tags(source["name"], target["name"])
        return f"Merged '{source['name']}' into '{merged['name']}' ({merged['count']} nodes)."

    return [
        ToolSpec("create_tag", "Create a tag (optionally under a parent tag). Idempotent: an existing name is returned "
                 "unchanged. Check list_tags first and reuse existing tags where they fit.",
                 _schema({"name": _str("Tag name, max 60 characters"), "description": _str("What the tag covers"),
                          "parent": _str("Existing parent tag name, or empty for top level")}, ["name"]),
                 _guarded(create)),
        ToolSpec("tag_node", "Attach existing tags to a node (create new ones with create_tag first).",
                 _schema({"node_id": _str("Node id"), "tags": {"type": "array", "items": {"type": "string"}}},
                         ["node_id", "tags"]), _guarded(tag_node)),
        ToolSpec("untag_node", "Remove tags from a node.",
                 _schema({"node_id": _str("Node id"), "tags": {"type": "array", "items": {"type": "string"}}},
                         ["node_id", "tags"]), _guarded(untag_node)),
        ToolSpec("rename_tag", "Rename a tag.", _schema({"name": _str("Current name"), "new_name": _str("New name")},
                                                       ["name", "new_name"]), _guarded(rename)),
        ToolSpec("set_tag_parent", "Move a tag under another tag (empty parent = top level).",
                 _schema({"name": _str("Tag name"), "parent": _str("Parent tag name or empty")}, ["name"]),
                 _guarded(set_parent)),
        ToolSpec("describe_tag", "Set a tag's description.",
                 _schema({"name": _str("Tag name"), "description": _str("Description")}, ["name", "description"]),
                 _guarded(describe)),
        ToolSpec("merge_tags", "Merge the source tag into the target tag (nodes and sub-tags move; source is deleted).",
                 _schema({"source": _str("Tag to remove"), "target": _str("Tag to keep")}, ["source", "target"]),
                 _guarded(merge)),
    ]


# ---- linking the current node --------------------------------------------------------------------


def link_tools(graph: GraphStore, node_id: str) -> list[ToolSpec]:
    """Let Claude link the node being produced (``node_id``) to related existing nodes."""

    def other(args: dict) -> dict:
        found = _node_or_error(graph, args.get("other_id"))
        if found["id"] == node_id:
            raise ToolError("Cannot link a node to itself; other_id must be a different node.")
        return found

    def link(args: dict) -> str:
        target = other(args)
        kind, direction = args.get("kind"), args.get("direction")
        if kind not in STRUCTURAL:
            raise ToolError(f"'kind' must be one of: {', '.join(STRUCTURAL)}.")
        if direction not in ("from", "to"):
            raise ToolError("'direction' must be 'from' (other → this episode: this builds on/deepens/broadens "
                            "other) or 'to' (this episode → other).")
        why = str(args.get("why") or "").strip()
        if not why:
            raise ToolError("Give a one-sentence reason in 'why'.")
        for src, dst in ((target["id"], node_id), (node_id, target["id"])):
            existing = graph.edge(src, dst)
            if existing and existing["kind"] != "mentions":
                return f"Already linked ({src} → {dst}, {existing['kind']}); nothing changed."
        src, dst = (target["id"], node_id) if direction == "from" else (node_id, target["id"])
        try:
            graph.add_edge(src, dst, kind, why, created_by="agent")
        except GraphError as exc:
            raise ToolError(str(exc)) from exc
        return f"Linked {src} → {dst} ({kind})."

    def unlink(args: dict) -> str:
        target = other(args)
        removed = 0
        for src, dst in ((target["id"], node_id), (node_id, target["id"])):
            existing = graph.edge(src, dst)
            if existing and existing["created_by"] == "agent":
                removed += graph.remove_edge(src, dst)
        if not removed:
            raise ToolError("No agent-created link between these two nodes; links made by the user or the plan "
                            "cannot be removed.")
        return f"Removed the link between {node_id} and {target['id']}."

    return [
        ToolSpec("link_nodes", "Link this episode to a related existing node. direction 'from': the other node is "
                 "the basis (other → this: this episode builds on / deepens / broadens it); 'to': this → other. "
                 "Link only genuinely related nodes (at most 3).",
                 _schema({"other_id": _str("Node id of the other node"),
                          "kind": {"type": "string", "enum": list(STRUCTURAL)},
                          "why": _str("One sentence: why they are related"),
                          "direction": {"type": "string", "enum": ["from", "to"]}},
                         ["other_id", "kind", "why", "direction"]), _guarded(link)),
        ToolSpec("unlink_nodes", "Remove a link between this episode and another node, only if you created it.",
                 _schema({"other_id": _str("Node id of the other node")}, ["other_id"]), _guarded(unlink)),
    ]
