"""What an episode knows about its neighbours in the knowledge graph.

Used by the research plan, the script and the memory stage. Two parts:

* ``neighbor_context`` builds the prompt variable ``graph``: the finished **parents** in full (kind and
  reason of the edge, mini and reference summary, key concepts, tags, and the files copied for them), the
  unfinished parents with title and goal only, finished **siblings** (other children of the parents) and
  **children** in one line each, **planned children** (so the episode does not pre-empt them and the
  closing teaser points to the first one), the node's own plan (goal/covers, when it came from a plan)
  and its tags. ``mentions`` edges are left out: the library of all episodes already covers them.
* ``tag_tree_text`` renders the tag vocabulary for prompts (the memory stage shows it to Claude).
* ``snapshot_neighbors`` copies the finished parents' ``research.md`` and ``papers/*.md`` (main texts and
  appendices) into ``<job_dir>/neighbors/<node_id>/``, so Claude can ``Read`` them (it reads only inside
  the job directory). The copy is refreshed on every call; at most four parents are copied, and
  ``builds_on``/``deepens`` parents win over ``broadens`` ones.

An episode without a node in the graph (e.g. made with the CLI) simply has an empty context.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from app import library
from app.graph import STRUCTURAL, GraphStore

NEIGHBORS_DIR = "neighbors"
MAX_PARENTS = 4  # parents whose research and papers are copied
MAX_SIBLINGS = 8
MAX_CHILDREN = 8
KIND_PRIORITY = {"builds_on": 0, "deepens": 0, "broadens": 1}


def _empty() -> dict:
    return {"parents": [], "siblings": [], "children": [], "planned_children": [], "own": None, "tags": []}


def _line(node: dict, memory: dict | None) -> str:
    return (memory or {}).get("mini") or node["title"]


def _structural(items: list[dict]) -> list[dict]:
    return [i for i in items if i["kind"] in STRUCTURAL]


def _chosen_parents(parents: list[dict]) -> list[dict]:
    """The finished parents whose files are copied: at most four, ``broadens`` last."""
    done = [p for p in parents if p["status"] == "done"]
    return sorted(done, key=lambda p: KIND_PRIORITY.get(p["kind"], 2))[:MAX_PARENTS]


def _source_files(job_dir: Path) -> list[Path]:
    """research.md and papers/*.md of a finished episode, as paths relative to its directory."""
    found = [Path("research.md")] if (job_dir / "research.md").exists() else []
    papers = job_dir / "papers"
    if papers.is_dir():
        found += [Path("papers") / p.name for p in sorted(papers.glob("*.md"))]
    return found


def _paper_title(path: Path) -> str:
    try:
        first = path.read_text(encoding="utf-8").split("\n", 1)[0]
    except OSError:
        return path.stem
    return first.removeprefix("# ").strip() or path.stem


def neighbor_context(settings, graph: GraphStore, job_id: str) -> dict:
    """The prompt variable ``graph`` for the episode of ``job_id`` (see the module docstring)."""
    node = graph.by_job(job_id)
    if node is None:
        return _empty()
    episodes = settings.episodes_dir
    context = _empty()
    context["tags"] = node["tags"]
    if node["goal"] or node["covers"]:
        context["own"] = {"goal": node["goal"], "covers": node["covers"], "sources": node["sources"]}

    parents = _structural(graph.parents(node["id"]))
    copied = {p["id"] for p in _chosen_parents(parents)}
    for parent in parents:
        item = {"id": parent["id"], "job_id": parent["job_id"], "kind": parent["kind"], "why": parent["why"], "title": parent["title"],
                "finished": parent["status"] == "done", "goal": parent["goal"], "tags": parent["tags"]}
        if item["finished"]:
            memory = library.episode(episodes, parent["job_id"]) or {}
            item.update(mini=memory.get("mini", ""), reference=memory.get("reference", ""),
                        key_concepts=memory.get("key_concepts", []),
                        research="", papers=[])
            if parent["id"] in copied:
                job_dir = episodes / parent["job_id"]
                base = Path(NEIGHBORS_DIR) / parent["id"]
                own_dir = episodes / job_id  # only list what was really copied into this episode
                for rel in _source_files(job_dir):
                    if not (own_dir / base / rel).exists():
                        continue
                    if rel.name == "research.md":
                        item["research"] = str(base / rel)
                    else:
                        item["papers"].append({"file": str(base / rel), "title": _paper_title(job_dir / rel)})
        context["parents"].append(item)

    seen = {node["id"]} | {p["id"] for p in parents}
    for parent in parents:
        for sibling in _structural(graph.children(parent["id"])):
            if sibling["id"] in seen or sibling["status"] != "done":
                continue
            seen.add(sibling["id"])
            memory = library.episode(episodes, sibling["job_id"])
            context["siblings"].append({"id": sibling["id"], "kind": sibling["kind"], "title": sibling["title"],
                                        "mini": _line(sibling, memory)})
    context["siblings"] = context["siblings"][:MAX_SIBLINGS]

    for child in _structural(graph.children(node["id"])):
        if child["status"] == "done":
            context["children"].append({"id": child["id"], "kind": child["kind"], "title": child["title"],
                                        "mini": _line(child, library.episode(episodes, child["job_id"]))})
        else:  # planned, queued, running, waiting or failed: still upcoming
            context["planned_children"].append({"id": child["id"], "kind": child["kind"], "title": child["title"],
                                                "goal": child["goal"], "covers": child["covers"]})
    context["children"] = context["children"][:MAX_CHILDREN]
    return context


def parent_job_ids(graph: GraphStore, job_id: str) -> list[str]:
    """Job ids of the finished structural parents of an episode (empty without a node)."""
    node = graph.by_job(job_id)
    if node is None:
        return []
    return [p["job_id"] for p in _structural(graph.parents(node["id"])) if p["status"] == "done" and p["job_id"]]


def snapshot_neighbors(job_dir: Path, settings, graph: GraphStore) -> list[dict]:
    """Copy the research and papers of the finished parents into ``<job_dir>/neighbors/<node_id>/``.

    The old copy is removed first. Returns ``[{"node_id", "job_id", "files": [relative paths]}]``."""
    target = job_dir / NEIGHBORS_DIR
    shutil.rmtree(target, ignore_errors=True)
    node = graph.by_job(job_dir.name)
    if node is None:
        return []
    copied = []
    for parent in _chosen_parents(_structural(graph.parents(node["id"]))):
        source = settings.episodes_dir / parent["job_id"]
        files = _source_files(source)
        for rel in files:
            destination = target / parent["id"] / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, destination)
        if files:
            copied.append({"node_id": parent["id"], "job_id": parent["job_id"], "files": [str(f) for f in files]})
    return copied


def tag_tree_text(graph: GraphStore) -> str:
    """The tag tree as an indented list: ``- name (count): description``; empty string without tags."""
    children: dict = {}
    for tag in graph.tags():
        children.setdefault(tag["parent_id"], []).append(tag)
    out: list[str] = []

    def walk(parent_id, depth: int) -> None:
        for tag in children.get(parent_id, []):
            out.append(f"{'  ' * depth}- {tag['name']} ({tag['count']})"
                       + (f": {tag['description']}" if tag["description"] else ""))
            walk(tag["id"], depth + 1)

    walk(None, 0)
    return "\n".join(out)


def prompt_context(settings, graph: GraphStore, job_id: str, options) -> dict:
    """Template variables the plan and script prompts share: ``graph`` and ``audience``."""
    return {"graph": neighbor_context(settings, graph, job_id), "audience": options.audience.value}
