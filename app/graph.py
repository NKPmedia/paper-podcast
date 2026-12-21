"""The knowledge graph: every episode is a node, edges say how episodes relate.

There are no series, only nodes (finished episodes or still *planned* ones) and edges. Tags form a
shared, optionally hierarchical vocabulary that Claude manages itself through tools (see
``graph_tools``). Everything lives in the same SQLite file as the jobs, so node queries can join
``jobs`` for status and title.

Edge direction: ``src`` is the earlier / more basic node, ``dst`` the one that builds on, deepens,
broadens or mentions it. *Parents* of X are the ``src`` of edges ending in X, *children* the reverse.
The structural kinds must stay acyclic; ``mentions`` edges (added automatically from script
references) are exempt and never replace a structural edge.

Node dict: ``id, job_id, title, topic, goal, covers, sources, options, origin, created_at, status,
tags`` (``status``: ``planned`` without a job, else the job status; ``tags``: list of names).
Edge dict: ``src, dst, kind, why, created_by, created_at``.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import shutil
import sqlite3
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from app.db import JobStore, now

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_nodes (
    id TEXT PRIMARY KEY,
    job_id TEXT UNIQUE,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    covers TEXT NOT NULL DEFAULT '[]',
    sources TEXT NOT NULL DEFAULT '[]',
    options TEXT NOT NULL DEFAULT '{}',
    origin TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_edges (
    src TEXT NOT NULL REFERENCES graph_nodes(id),
    dst TEXT NOT NULL REFERENCES graph_nodes(id),
    kind TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL,
    PRIMARY KEY (src, dst)
);
CREATE TABLE IF NOT EXISTS graph_tags (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    parent_id INTEGER REFERENCES graph_tags(id),
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_node_tags (
    node_id TEXT NOT NULL REFERENCES graph_nodes(id),
    tag_id INTEGER NOT NULL REFERENCES graph_tags(id),
    PRIMARY KEY (node_id, tag_id)
);
"""

STRUCTURAL = ("builds_on", "deepens", "broadens")
EDGE_KINDS = (*STRUCTURAL, "mentions")
EDGE_LABELS = {"builds_on": "baut auf", "deepens": "vertieft", "broadens": "erweitert", "mentions": "erwähnt"}
MAX_TAG_LEN = 60
TAG_PATH_SEP = " › "
MARKER = ".graph-v1"
NODE_FIELDS = ("title", "topic", "goal", "covers", "sources", "options", "origin")
JSON_FIELDS = {"covers": list, "sources": list, "options": dict}


class GraphError(ValueError):
    """Something the user or the agent did wrong; the message is German and fit to show."""


def normalize_tag_name(name: str) -> str:
    """Trim, collapse inner whitespace; at most 60 chars, not empty."""
    cleaned = re.sub(r"\s+", " ", str(name or "")).strip()
    if not cleaned:
        raise GraphError("Der Tag-Name darf nicht leer sein.")
    if len(cleaned) > MAX_TAG_LEN:
        raise GraphError(f"Der Tag-Name ist zu lang (höchstens {MAX_TAG_LEN} Zeichen): „{cleaned[:30]}…“")
    return cleaned


class GraphStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        JobStore(path)  # makes sure the jobs table exists for the status/title joins
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)  # autocommit
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # ---- nodes -------------------------------------------------------------------------------

    _NODE_SQL = (
        "SELECT n.id, n.job_id, COALESCE(NULLIF(j.title, ''), n.title) AS title, n.topic, n.goal, n.covers, "
        "n.sources, n.options, n.origin, n.created_at, "
        "CASE WHEN n.job_id IS NULL THEN 'planned' ELSE COALESCE(j.status, 'planned') END AS status "
        "FROM graph_nodes n LEFT JOIN jobs j ON j.id = n.job_id"
    )

    def _tags_by_node(self, conn, node_ids: Iterable[str] | None = None) -> dict[str, list[str]]:
        rows = conn.execute(
            "SELECT nt.node_id, t.name FROM graph_node_tags nt JOIN graph_tags t ON t.id = nt.tag_id "
            "ORDER BY t.name COLLATE NOCASE").fetchall()
        wanted = None if node_ids is None else set(node_ids)
        out: dict[str, list[str]] = {}
        for row in rows:
            if wanted is None or row["node_id"] in wanted:
                out.setdefault(row["node_id"], []).append(row["name"])
        return out

    def _nodes(self, conn, where: str = "", params: tuple = ()) -> list[dict]:
        rows = conn.execute(f"{self._NODE_SQL} {where} ORDER BY n.rowid", params).fetchall()
        tags = self._tags_by_node(conn, [r["id"] for r in rows])
        out = []
        for row in rows:
            node = dict(row)
            for key, kind in JSON_FIELDS.items():
                try:
                    value = json.loads(node[key])
                except ValueError:
                    value = kind()
                node[key] = value if isinstance(value, kind) else kind()
            node["tags"] = tags.get(node["id"], [])
            out.append(node)
        return out

    def _node(self, conn, node_id: str) -> dict:
        found = self._nodes(conn, "WHERE n.id = ?", (node_id,))
        if not found:
            raise GraphError(f"Unbekannter Knoten: {node_id}")
        return found[0]

    def add_node(self, title: str, topic: str, goal: str = "", covers: Iterable[str] = (),
                 sources: Iterable[str] = (), options: dict | None = None, origin: str = "",
                 job_id: str | None = None) -> dict:
        """Create a node (planned while ``job_id`` is None). Returns the node dict."""
        title, topic = (title or "").strip(), (topic or "").strip()
        if not (title or topic):
            raise GraphError("Ein Knoten braucht einen Titel oder ein Thema.")
        node_id = "n" + uuid.uuid4().hex[:8]
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO graph_nodes (id, job_id, title, topic, goal, covers, sources, options, origin, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (node_id, job_id, title or topic, topic or title, goal or "",
                     json.dumps(list(covers), ensure_ascii=False), json.dumps(list(sources), ensure_ascii=False),
                     json.dumps(options or {}, ensure_ascii=False), origin or "", now()))
        except sqlite3.IntegrityError as exc:
            raise GraphError(f"Zu dieser Folge gibt es schon einen Knoten ({job_id}).") from exc
        return self.get(node_id)

    def get(self, node_id: str) -> dict | None:
        """The node dict or None."""
        with self._connect() as conn:
            found = self._nodes(conn, "WHERE n.id = ?", (node_id,))
        return found[0] if found else None

    def by_job(self, job_id: str) -> dict | None:
        with self._connect() as conn:
            found = self._nodes(conn, "WHERE n.job_id = ?", (job_id,))
        return found[0] if found else None

    def by_origin(self, job_id: str) -> list[dict]:
        """Nodes proposed by an expand/plan job."""
        with self._connect() as conn:
            return self._nodes(conn, "WHERE n.origin = ?", (job_id,))

    def nodes(self) -> list[dict]:
        """All nodes (oldest first) with status, title and tag names."""
        with self._connect() as conn:
            return self._nodes(conn)

    def update_node(self, node_id: str, **fields) -> dict:
        """Change title/topic/goal/covers/sources/options/origin. Returns the node dict."""
        unknown = set(fields) - set(NODE_FIELDS)
        if unknown:
            raise GraphError(f"Diese Felder lassen sich nicht ändern: {', '.join(sorted(unknown))}")
        values = {}
        for key, value in fields.items():
            if key in JSON_FIELDS:
                value = json.dumps(list(value) if JSON_FIELDS[key] is list else dict(value), ensure_ascii=False)
            elif key in ("title", "topic"):
                value = (value or "").strip()
                if not value:
                    raise GraphError("Titel und Thema dürfen nicht leer sein.")
            values[key] = value
        with self._transaction() as conn:
            self._node(conn, node_id)
            if values:
                conn.execute(f"UPDATE graph_nodes SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                             (*values.values(), node_id))
            return self._node(conn, node_id)

    def attach_job(self, node_id: str, job_id: str) -> dict:
        """A planned node becomes the episode of ``job_id``."""
        try:
            with self._transaction() as conn:
                node = self._node(conn, node_id)
                if node["job_id"]:
                    raise GraphError("Dieser Knoten ist schon eine Folge.")
                conn.execute("UPDATE graph_nodes SET job_id = ? WHERE id = ?", (job_id, node_id))
                return self._node(conn, node_id)
        except sqlite3.IntegrityError as exc:
            raise GraphError(f"Zu dieser Folge gibt es schon einen Knoten ({job_id}).") from exc

    def detach_job(self, node_id: str, options: dict | None = None, title: str | None = None) -> dict:
        """An episode node becomes a planned node again (``job_id`` NULL), optionally with new options/title.

        Edges and tags stay. Used when the episode is deleted but others build on it or it came from a plan."""
        values: dict = {}
        if options is not None:
            values["options"] = json.dumps(dict(options), ensure_ascii=False)
        if title is not None:
            if not title.strip():
                raise GraphError("Titel und Thema dürfen nicht leer sein.")
            values["title"] = title.strip()
        with self._transaction() as conn:
            node = self._node(conn, node_id)
            if not node["job_id"]:
                raise GraphError("Dieser Knoten ist schon geplant.")
            sets = ", ".join(["job_id = NULL", *(f"{k} = ?" for k in values)])
            conn.execute(f"UPDATE graph_nodes SET {sets} WHERE id = ?", (*values.values(), node_id))
            return self._node(conn, node_id)

    def delete_node(self, node_id: str) -> None:
        """Delete a node with its edges and tag links (the job is not touched)."""
        with self._transaction() as conn:
            self._node(conn, node_id)
            conn.execute("DELETE FROM graph_edges WHERE src = ? OR dst = ?", (node_id, node_id))
            conn.execute("DELETE FROM graph_node_tags WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM graph_nodes WHERE id = ?", (node_id,))

    def planned_from(self, node_id: str) -> list[dict]:
        """The node (if planned) plus all planned descendants over structural edges, parents first."""
        with self._connect() as conn:
            self._node(conn, node_id)
            edges = conn.execute(
                f"SELECT src, dst FROM graph_edges WHERE kind IN ({_marks(STRUCTURAL)})", STRUCTURAL).fetchall()
            nodes = {n["id"]: n for n in self._nodes(conn)}
        children: dict[str, list[str]] = {}
        for edge in edges:
            children.setdefault(edge["src"], []).append(edge["dst"])
        reach, queue = {node_id}, deque([node_id])
        while queue:
            for child in children.get(queue.popleft(), []):
                if child not in reach:
                    reach.add(child)
                    queue.append(child)
        chosen = {i for i in reach if nodes[i]["status"] == "planned"}
        indegree = {i: 0 for i in chosen}
        for edge in edges:
            if edge["src"] in chosen and edge["dst"] in chosen:
                indegree[edge["dst"]] += 1
        position = {i: k for k, i in enumerate(nodes)}  # insertion order breaks ties
        order = sorted(chosen, key=position.get)
        result: list[str] = []
        ready = [i for i in order if indegree[i] == 0]
        while ready:
            current = ready.pop(0)
            result.append(current)
            for child in children.get(current, []):
                if child in chosen:
                    indegree[child] -= 1
                    if indegree[child] == 0:
                        ready.append(child)
            ready.sort(key=position.get)
        return [nodes[i] for i in result]

    # ---- edges -------------------------------------------------------------------------------

    def _reaches(self, conn, start: str, goal: str) -> bool:
        """True if ``goal`` is reachable from ``start`` over structural edges."""
        seen, queue = {start}, deque([start])
        while queue:
            current = queue.popleft()
            if current == goal:
                return True
            for row in conn.execute(
                    f"SELECT dst FROM graph_edges WHERE src = ? AND kind IN ({_marks(STRUCTURAL)})",
                    (current, *STRUCTURAL)):
                if row["dst"] not in seen:
                    seen.add(row["dst"])
                    queue.append(row["dst"])
        return False

    def add_edge(self, src: str, dst: str, kind: str, why: str = "", created_by: str = "user") -> dict:
        """Create (or update) the edge src → dst. Returns the edge dict.

        An existing structural edge is never replaced by ``mentions`` (it is returned unchanged); a
        structural edge replaces a ``mentions`` one. Raises GraphError for unknown nodes/kinds,
        self-loops and edges that would close a cycle over the structural kinds.
        """
        if kind not in EDGE_KINDS:
            raise GraphError(f"Unbekannte Verbindungsart „{kind}“. Erlaubt: {', '.join(EDGE_KINDS)}.")
        if src == dst:
            raise GraphError("Ein Knoten kann nicht mit sich selbst verbunden werden.")
        with self._transaction() as conn:
            for node_id in (src, dst):
                self._node(conn, node_id)
            existing = conn.execute("SELECT * FROM graph_edges WHERE src = ? AND dst = ?", (src, dst)).fetchone()
            if existing and existing["kind"] in STRUCTURAL and kind == "mentions":
                return dict(existing)
            if kind in STRUCTURAL and self._reaches(conn, dst, src):
                raise GraphError("Diese Verbindung würde einen Kreis im Graphen erzeugen "
                                 "(die Folge würde indirekt auf sich selbst aufbauen).")
            conn.execute(
                "INSERT INTO graph_edges (src, dst, kind, why, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(src, dst) DO UPDATE SET kind = excluded.kind, why = excluded.why, "
                "created_by = excluded.created_by",
                (src, dst, kind, why or "", created_by, now()))
            return dict(conn.execute("SELECT * FROM graph_edges WHERE src = ? AND dst = ?", (src, dst)).fetchone())

    def remove_edge(self, src: str, dst: str) -> bool:
        """True if an edge was removed."""
        with self._connect() as conn:
            return conn.execute("DELETE FROM graph_edges WHERE src = ? AND dst = ?", (src, dst)).rowcount > 0

    def edge(self, src: str, dst: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM graph_edges WHERE src = ? AND dst = ?", (src, dst)).fetchone()
        return dict(row) if row else None

    def edges(self) -> list[dict]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM graph_edges ORDER BY created_at, src, dst")]

    def _neighbours(self, node_id: str, side: str) -> list[dict]:
        own, other = ("dst", "src") if side == "parents" else ("src", "dst")
        with self._connect() as conn:
            self._node(conn, node_id)
            edges = conn.execute(f"SELECT * FROM graph_edges WHERE {own} = ? ORDER BY created_at, rowid",
                                 (node_id,)).fetchall()
            nodes = {n["id"]: n for n in self._nodes(conn)}
        return [{**nodes[e[other]], "kind": e["kind"], "why": e["why"], "created_by": e["created_by"]}
                for e in edges]

    def parents(self, node_id: str) -> list[dict]:
        """Nodes this one builds on: node dicts plus ``kind, why, created_by`` of the connecting edge."""
        return self._neighbours(node_id, "parents")

    def children(self, node_id: str) -> list[dict]:
        """Nodes that build on this one (same item shape as ``parents``)."""
        return self._neighbours(node_id, "children")

    def neighborhood(self, node_id: str, depth: int = 1) -> dict:
        """``{"nodes": [...], "edges": [...]}`` within ``depth`` undirected hops (the node included)."""
        with self._connect() as conn:
            self._node(conn, node_id)
            edges = [dict(r) for r in conn.execute("SELECT * FROM graph_edges")]
            nodes = {n["id"]: n for n in self._nodes(conn)}
        adjacent: dict[str, set[str]] = {}
        for edge in edges:
            adjacent.setdefault(edge["src"], set()).add(edge["dst"])
            adjacent.setdefault(edge["dst"], set()).add(edge["src"])
        seen, queue = {node_id: 0}, deque([node_id])
        while queue:
            current = queue.popleft()
            if seen[current] >= depth:
                continue
            for other in adjacent.get(current, ()):
                if other not in seen:
                    seen[other] = seen[current] + 1
                    queue.append(other)
        return {"nodes": [n for i, n in nodes.items() if i in seen],
                "edges": [e for e in edges if e["src"] in seen and e["dst"] in seen]}

    # ---- tags --------------------------------------------------------------------------------

    def _tag_row(self, conn, ref: str | int) -> sqlite3.Row:
        # An int is an id; a string is a name first (a tag may be called "2024"), else an id.
        if isinstance(ref, int) and not isinstance(ref, bool):
            row = conn.execute("SELECT * FROM graph_tags WHERE id = ?", (ref,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM graph_tags WHERE name = ?", (re.sub(r"\s+", " ", str(ref)).strip(),)
                               ).fetchone()
            if row is None and isinstance(ref, str) and ref.isdigit():
                row = conn.execute("SELECT * FROM graph_tags WHERE id = ?", (int(ref),)).fetchone()
        if row is None:
            raise GraphError(f"Unbekannter Tag: {ref}")
        return row

    def _tag_dicts(self, conn) -> list[dict]:
        rows = conn.execute("SELECT * FROM graph_tags ORDER BY name COLLATE NOCASE").fetchall()
        by_id = {r["id"]: r for r in rows}
        counts = {r["tag_id"]: r["n"] for r in conn.execute(
            "SELECT tag_id, COUNT(*) AS n FROM graph_node_tags GROUP BY tag_id")}
        out = []
        for row in rows:
            chain, current, guard = [row["name"]], row["parent_id"], 0
            while current and guard < 50:
                chain.append(by_id[current]["name"])
                current, guard = by_id[current]["parent_id"], guard + 1
            out.append({
                "id": row["id"], "name": row["name"], "parent_id": row["parent_id"],
                "parent": by_id[row["parent_id"]]["name"] if row["parent_id"] else None,
                "path": TAG_PATH_SEP.join(reversed(chain)), "description": row["description"],
                "created_by": row["created_by"], "count": counts.get(row["id"], 0)})
        return out

    def _tag_dict(self, conn, tag_id: int) -> dict:
        return next(t for t in self._tag_dicts(conn) if t["id"] == tag_id)

    def _descendants(self, conn, tag_id: int) -> set[int]:
        """The tag and all its sub-tags."""
        result, queue = {tag_id}, deque([tag_id])
        while queue:
            for row in conn.execute("SELECT id FROM graph_tags WHERE parent_id = ?", (queue.popleft(),)):
                if row["id"] not in result:
                    result.add(row["id"])
                    queue.append(row["id"])
        return result

    def tags(self) -> list[dict]:
        """All tags, by name: ``id, name, parent_id, parent (name|None), path, description, created_by,
        count`` (``count`` = nodes tagged directly with it)."""
        with self._connect() as conn:
            return self._tag_dicts(conn)

    def tag(self, ref: str | int) -> dict:
        """One tag by name (case-insensitive) or id; GraphError if unknown."""
        with self._connect() as conn:
            return self._tag_dict(conn, self._tag_row(conn, ref)["id"])

    def find_tag(self, ref: str | int) -> dict | None:
        try:
            return self.tag(ref)
        except GraphError:
            return None

    def search_tags(self, query: str, limit: int = 8) -> list[dict]:
        """Tags whose name/description contain the query, then names that look similar."""
        needle = re.sub(r"\s+", " ", query or "").strip().lower()
        if not needle:
            return []
        every = self.tags()
        hits = [t for t in every if needle in t["name"].lower()]
        hits += [t for t in every if t not in hits and needle in t["description"].lower()]
        names = {t["name"].lower(): t for t in every}
        for close in difflib.get_close_matches(needle, list(names), n=limit, cutoff=0.6):
            if names[close] not in hits:
                hits.append(names[close])
        return hits[:limit]

    def create_tag(self, name: str, description: str = "", parent: str | int | None = None,
                   created_by: str = "agent") -> dict:
        """Create a tag; an existing name returns the existing tag unchanged (idempotent)."""
        name = normalize_tag_name(name)
        with self._transaction() as conn:
            row = conn.execute("SELECT id FROM graph_tags WHERE name = ?", (name,)).fetchone()
            if row:
                return self._tag_dict(conn, row["id"])
            parent_id = self._tag_row(conn, parent)["id"] if parent not in (None, "") else None
            cursor = conn.execute(
                "INSERT INTO graph_tags (name, parent_id, description, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, parent_id, (description or "").strip(), created_by, now()))
            return self._tag_dict(conn, cursor.lastrowid)

    def rename_tag(self, tag: str | int, new_name: str) -> dict:
        new_name = normalize_tag_name(new_name)
        with self._transaction() as conn:
            row = self._tag_row(conn, tag)
            clash = conn.execute("SELECT id FROM graph_tags WHERE name = ? AND id != ?", (new_name, row["id"])
                                 ).fetchone()
            if clash:
                raise GraphError(f"Einen Tag „{new_name}“ gibt es schon. Zum Zusammenführen „Tags zusammenführen“ "
                                 "benutzen.")
            conn.execute("UPDATE graph_tags SET name = ? WHERE id = ?", (new_name, row["id"]))
            return self._tag_dict(conn, row["id"])

    def set_tag_parent(self, tag: str | int, parent: str | int | None) -> dict:
        """Move a tag under another one (``None`` / "" = top level); no cycles."""
        with self._transaction() as conn:
            row = self._tag_row(conn, tag)
            parent_id = None
            if parent not in (None, ""):
                parent_id = self._tag_row(conn, parent)["id"]
                if parent_id in self._descendants(conn, row["id"]):
                    raise GraphError("Ein Tag kann nicht unter sich selbst oder einem seiner Untertags liegen.")
            conn.execute("UPDATE graph_tags SET parent_id = ? WHERE id = ?", (parent_id, row["id"]))
            return self._tag_dict(conn, row["id"])

    def describe_tag(self, tag: str | int, description: str) -> dict:
        with self._transaction() as conn:
            row = self._tag_row(conn, tag)
            conn.execute("UPDATE graph_tags SET description = ? WHERE id = ?", ((description or "").strip(), row["id"]))
            return self._tag_dict(conn, row["id"])

    def merge_tags(self, source: str | int, target: str | int) -> dict:
        """Move node links and sub-tags of ``source`` to ``target``, delete ``source``. Returns the target."""
        with self._transaction() as conn:
            src, dst = self._tag_row(conn, source), self._tag_row(conn, target)
            if src["id"] == dst["id"]:
                raise GraphError("Quelle und Ziel sind derselbe Tag.")
            if dst["id"] in self._descendants(conn, src["id"]):
                # target lives below source: lift it out first so the move creates no cycle
                conn.execute("UPDATE graph_tags SET parent_id = ? WHERE id = ?", (src["parent_id"], dst["id"]))
            conn.execute("UPDATE OR IGNORE graph_node_tags SET tag_id = ? WHERE tag_id = ?", (dst["id"], src["id"]))
            conn.execute("DELETE FROM graph_node_tags WHERE tag_id = ?", (src["id"],))
            conn.execute("UPDATE graph_tags SET parent_id = ? WHERE parent_id = ? AND id != ?",
                         (dst["id"], src["id"], dst["id"]))
            conn.execute("DELETE FROM graph_tags WHERE id = ?", (src["id"],))
            return self._tag_dict(conn, dst["id"])

    def delete_tag(self, tag: str | int) -> None:
        """Remove the tag and its links; its sub-tags move to its parent."""
        with self._transaction() as conn:
            row = self._tag_row(conn, tag)
            conn.execute("UPDATE graph_tags SET parent_id = ? WHERE parent_id = ?", (row["parent_id"], row["id"]))
            conn.execute("DELETE FROM graph_node_tags WHERE tag_id = ?", (row["id"],))
            conn.execute("DELETE FROM graph_tags WHERE id = ?", (row["id"],))

    def tag_node(self, node_id: str, names: Iterable[str | int]) -> list[str]:
        """Attach existing tags (GraphError for unknown ones). Returns the node's tag names."""
        with self._transaction() as conn:
            self._node(conn, node_id)
            for name in names:
                conn.execute("INSERT OR IGNORE INTO graph_node_tags (node_id, tag_id) VALUES (?, ?)",
                             (node_id, self._tag_row(conn, name)["id"]))
            return self._tags_by_node(conn, [node_id]).get(node_id, [])

    def untag_node(self, node_id: str, names: Iterable[str | int]) -> list[str]:
        """Detach tags (unknown or unattached ones are ignored). Returns the node's tag names."""
        with self._transaction() as conn:
            self._node(conn, node_id)
            for name in names:
                try:
                    tag_id = self._tag_row(conn, name)["id"]
                except GraphError:
                    continue
                conn.execute("DELETE FROM graph_node_tags WHERE node_id = ? AND tag_id = ?", (node_id, tag_id))
            return self._tags_by_node(conn, [node_id]).get(node_id, [])

    def node_tags(self, node_id: str) -> list[str]:
        with self._connect() as conn:
            self._node(conn, node_id)
            return self._tags_by_node(conn, [node_id]).get(node_id, [])

    def nodes_with_tag(self, tag: str | int) -> list[dict]:
        """Nodes tagged with the tag or any of its sub-tags."""
        with self._connect() as conn:
            ids = self._descendants(conn, self._tag_row(conn, tag)["id"])
            return self._nodes(
                conn, f"WHERE n.id IN (SELECT node_id FROM graph_node_tags WHERE tag_id IN ({_marks(ids)}))",
                tuple(ids))


def _marks(values) -> str:
    return ", ".join("?" for _ in values)


def wipe_legacy_data(settings, job_store: JobStore) -> int:
    """Delete all pre-graph data once (episodes, jobs, series); returns the episode dirs deleted.

    Runs only while ``<data_dir>/.graph-v1`` does not exist and writes it afterwards. A fresh install
    has nothing to delete and just writes the marker. Irreversible by design.
    """
    marker = settings.data_dir / MARKER
    if marker.exists():
        return 0
    deleted = 0
    if settings.episodes_dir.is_dir():
        for entry in settings.episodes_dir.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
                deleted += 1
            else:
                entry.unlink(missing_ok=True)
    with job_store._connect() as conn:
        conn.execute("DELETE FROM jobs")
    for name in ("series.json", "series.tmp"):
        (settings.data_dir / name).unlink(missing_ok=True)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    marker.write_text("graph knowledge base introduced; legacy episodes, jobs and series were deleted\n")
    if deleted:
        log.warning("Knowledge graph update: deleted %d legacy episodes, all jobs and series", deleted)
    return deleted
