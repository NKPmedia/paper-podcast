"""The podcast's memory: what earlier episodes covered, so new ones can refer to them.

After an episode is finished, the ``memory`` stage stores ``memory.json`` in its job
directory: a one-sentence mini summary, a longer reference summary written for
referring back, key concepts and up to five follow-up suggestions. How episodes relate (parents,
siblings, planned children, tags) is the knowledge graph's business: see ``app.graph_context``.

Prompts only ever include the **mini summaries** of all earlier episodes. The long
summaries are copied into ``<job_dir>/library/<id>.md`` so that Claude can read the
few it actually refers to (``Read`` works inside the job directory only)::

    library/index.json        [{id, title, date, mini}, ...]
    library/<episode-id>.md   the reference summary of one earlier episode
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable
from pathlib import Path

MEMORY_FILE = "memory.json"
LIBRARY_DIR = "library"
MAX_EPISODES = 60  # mini summaries in a prompt (one line each, ~50 tokens)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_memory(job_dir: Path) -> dict | None:
    return _read(job_dir / MEMORY_FILE)


def _entry(job_dir: Path) -> dict | None:
    memory = load_memory(job_dir)
    episode = _read(job_dir / "episode.json")
    if not memory or not episode:
        return None  # not finished, or made before episodes had a memory
    return {
        "id": job_dir.name,
        "title": episode.get("title", ""),
        "date": (episode.get("created_at") or "")[:10],
        "language": episode.get("language", ""),
        "mini": memory.get("mini_summary", ""),
        "reference": memory.get("reference_summary", ""),
        "key_concepts": memory.get("key_concepts", []),
        "references": memory.get("references", []),
    }


def episode(episodes_dir: Path, episode_id: str) -> dict | None:
    """One finished episode with a memory, or None."""
    if not episode_id or "/" in episode_id or episode_id.startswith("."):
        return None
    return _entry(episodes_dir / episode_id)


def entries(episodes_dir: Path, exclude: str = "", limit: int | None = None,
            include: Iterable[str] = ()) -> list[dict]:
    """Finished episodes with a memory, newest first (job IDs start with a timestamp).

    The ``limit`` newest ones, plus the ``include`` ids (e.g. the parents of an episode) even if older."""
    if not episodes_dir.exists():
        return []
    limit = MAX_EPISODES if limit is None else limit
    wanted = set(include)
    found = []
    newest = 0
    for job_dir in sorted((d for d in episodes_dir.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True):
        if job_dir.name == exclude:
            continue
        within = newest < limit
        if not within and job_dir.name not in wanted:
            if newest >= limit and not wanted:
                break
            continue
        entry = _entry(job_dir)
        if entry:
            found.append(entry)
            newest += within
    return found


def snapshot(job_dir: Path, episodes_dir: Path, include: Iterable[str] = ()) -> list[dict]:
    """Copy the library into the job directory; returns the entries (newest first).

    ``include``: ids that are part of it even beyond the newest ``MAX_EPISODES`` (finished parents)."""
    library = entries(episodes_dir, exclude=job_dir.name, include=include)
    target = job_dir / LIBRARY_DIR
    shutil.rmtree(target, ignore_errors=True)
    if not library:
        return []
    target.mkdir(parents=True)
    for e in library:
        (target / f"{e['id']}.md").write_text(
            f"# {e['title']} ({e['date']})\n\n{e['reference'].strip()}\n", encoding="utf-8")
    index = [{k: e[k] for k in ("id", "title", "date", "mini")} for e in library]
    (target / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    return library
