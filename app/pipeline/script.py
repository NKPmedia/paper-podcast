"""Stage 2: Claude writes the two-person dialogue → script.json (validated).

The prompt brings in the episode's place in the knowledge graph (``app.graph_context``): a recap that
connects to the parents, no overlap with siblings, a teaser for the first planned child. Claude can Read
the parents' copied research and papers in ``neighbors/`` and has the read-only graph tools.
"""

from __future__ import annotations

import json
import re

from pydantic import ValidationError

from app import graph_context, library
from app.claude import ClaudeCall
from app.models import Script, Source, json_schema
from app.errors import PodcastError
from app.graph_tools import read_tools
from app.pipeline import clarify, custom_title
from app.pipeline.research import papers_for_prompt
from app.prompts import render_stage
from app.titles import clean_title

NAME = "script"
DESCRIPTION = "Claude schreibt das Skript"

TOOLS = ["Read"]
MAX_ATTEMPTS = 3
MIN_LENGTH_RATIO = 0.7
MAX_LENGTH_RATIO = 1.4
MAX_LINE_CHARS = 900

# Written math that must never reach the TTS (spoken explanations are fine).
FORMULA_PATTERN = re.compile(r"[=^∑∫√≤≥≈∂∇]|\\[a-z]+|\b[a-zA-Z]_\{?[a-zA-Z0-9]")
HANDOUT_PATTERN = re.compile(r"handout", re.IGNORECASE)


def is_done(ctx) -> bool:
    return ctx.path("script.json").exists()


def validate(script: Script, target_words: int, handout: bool = False,
             known_episodes: set[str] | None = None) -> list[str]:
    problems = []
    unknown = [r.id for r in script.episode_references if r.id not in (known_episodes or set())]
    if unknown:
        problems.append(
            f"`episode_references` names unknown episodes ({', '.join(unknown)}); use only IDs from the "
            "list of earlier episodes, or leave it empty."
        )
    if len(script.chapters) < 2:
        problems.append("The script needs at least two chapters.")
    speakers = {line.speaker for _, _, line in script.iter_lines()}
    if speakers != {"host", "expert"}:
        problems.append("Both speakers (host and expert) must appear.")
    for ci, li, line in script.iter_lines():
        if not line.text.strip():
            problems.append(f"Chapter {ci + 1}, line {li + 1} is empty.")
        elif FORMULA_PATTERN.search(line.text):
            problems.append(
                f"Chapter {ci + 1}, line {li + 1} contains a written formula or math symbols. "
                "Formulas are never read out; explain the statement in words."
            )
        elif not handout and HANDOUT_PATTERN.search(line.text):
            problems.append(
                f"Chapter {ci + 1}, line {li + 1} refers to a handout, but there is none."
            )
        elif len(line.text) > MAX_LINE_CHARS:
            problems.append(
                f"Chapter {ci + 1}, line {li + 1} is too long ({len(line.text)} characters); "
                "split it into several exchanges."
            )
    if not handout and script.handout_items:
        problems.append("`handout_items` must be empty because there is no handout.")
    words = script.word_count
    if words < target_words * MIN_LENGTH_RATIO:
        problems.append(f"The script is too short: {words} words, the target is about {target_words}.")
    elif words > target_words * MAX_LENGTH_RATIO:
        problems.append(f"The script is too long: {words} words, the target is about {target_words}.")
    return problems


def problems_in_german(problems: list[str]) -> str:
    """Short German summary of the validation problems (they are written in English for Claude)."""
    found = []
    for problem in problems:
        if m := re.search(r"too (short|long): (\d+) words, the target is about (\d+)", problem):
            found.append(f"zu {'kurz' if m.group(1) == 'short' else 'lang'} ({m.group(2)} statt etwa {m.group(3)} Wörter)")
    checks = (("formula", "geschriebene Formeln im gesprochenen Text"), ("handout", "Verweise auf ein Handout, das es "
              "nicht gibt"), ("too long (", "zu lange Redebeiträge"), ("is empty", "leere Redebeiträge"),
              ("Both speakers", "nur eine Stimme spricht"), ("two chapters", "weniger als zwei Kapitel"),
              ("unknown episodes", "Verweise auf Folgen, die es nicht gibt"), ("schema", "Antwort im falschen Format"))
    for needle, text in checks:
        if any(needle in p for p in problems) and text not in found:
            found.append(text)
    return ", ".join(found) or f"{len(problems)} Problem(e)"


async def run(ctx) -> None:
    opts = ctx.request.options
    skills = ctx.skills.stage_skills(NAME, opts.extra_skills)
    ctx.skills.install(ctx.job_dir, skills)
    notes = ctx.path("research.md").read_text(encoding="utf-8")
    sources = [Source(**s) for s in json.loads(ctx.path("sources.json").read_text(encoding="utf-8"))]
    target_words = ctx.prompt_context["target_words"]
    papers = papers_for_prompt(ctx.job_dir)  # with notes on cut text, appendix and reading depth
    # Earlier episodes: only their mini summaries go into the prompt, the long ones are files in library/.
    graph_context.snapshot_neighbors(ctx.job_dir, ctx.settings, ctx.graph)  # refresh (research may have been skipped)
    parents = graph_context.parent_job_ids(ctx.graph, ctx.job_dir.name)
    earlier = library.snapshot(ctx.job_dir, ctx.settings.episodes_dir, include=parents)

    prompt = render_stage(
        "script",
        blocks=ctx.blocks,
        topic=ctx.request.topic,
        research_mode=opts.research_mode,
        extra_instructions=opts.extra_instructions,
        notes=notes,
        sources=sources,
        papers=papers,
        clarifications=clarify.answers_text(ctx.job_dir),
        library=earlier,
        **graph_context.prompt_context(ctx.settings, ctx.graph, ctx.job_dir.name, opts),
        **{**ctx.prompt_context, "language_name": opts.language.english_name},
    )
    graph_tools = read_tools(ctx.graph, ctx.settings.episodes_dir)
    session_id = None
    problems: list[str] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        await ctx.notify(NAME, f"Skript, Versuch {attempt} von {MAX_ATTEMPTS}"
                         + (f": {problems_in_german(problems)}" if problems else ""))
        result = await ctx.run_claude(
            ClaudeCall(
                prompt=prompt,
                cwd=ctx.job_dir,
                tools=TOOLS,
                custom_tools=graph_tools,
                skills=skills,
                system_append=ctx.blocks["system"],
                output_schema=json_schema(Script),
                max_turns=ctx.settings.claude_max_turns_script,
                model=ctx.settings.script_model,
                resume=session_id,
                label="Skript" if attempt == 1 else f"Skript (Überarbeitung {attempt - 1})",
            )
        )
        session_id = result.session_id
        try:
            script = Script.model_validate(result.structured)
            problems = validate(script, target_words, opts.handout, {e["id"] for e in earlier})
        except ValidationError as exc:
            script, problems = None, [f"The JSON does not match the schema: {exc}"]
        ctx.log_claude(
            NAME, ctx.settings.script_model, result,
            attempt=attempt, words=script.word_count if script else None, problems=problems,
        )
        if not problems:
            await ctx.notify(NAME, "Skript wird geprüft und gespeichert")
            # A title the listener chose survives a rerun. A title that is too long is cut here: it must not
            # cost another full script attempt, let alone fail the episode.
            script.title = custom_title(ctx.job_dir) or clean_title(script.title) or clean_title(ctx.request.topic)
            ctx.path("script.json").write_text(
                script.model_dump_json(indent=2), encoding="utf-8"
            )
            await ctx.set_title(script.title)
            return
        prompt = (
            "The script does not meet the requirements yet:\n- "
            + "\n- ".join(problems)
            + "\n\nPlease fix this and return the complete, revised script."
        )
    raise PodcastError(
        f"Claude hat nach {MAX_ATTEMPTS} Versuchen kein brauchbares Skript geliefert. Zuletzt noch: "
        f"{problems_in_german(problems)}. Mit „Fortsetzen“ erneut versuchen; bleibt die Länge das Problem, die "
        "Episode mit einer anderen Länge neu anlegen, sonst die Sprechregeln unter Prompts prüfen.",
        "Remaining problems:\n- " + "\n- ".join(problems),
    )
