# Paper Podcast Server — Plan

A small self-hosted Docker service. You describe a topic (which may name specific
papers); Claude Code researches it and writes a German two-person podcast script
(expert + curious host); a free online TTS turns it into a polished MP3. An
optional PDF handout with Python-generated plots can be produced alongside.
You control it from a password-protected website.

Status: **all milestones implemented** (email and REST API dropped on request) — see README.md. Next: periodic digest episodes (design in section 7).

---

## 1. Decisions so far

| Topic | Decision |
|---|---|
| Claude auth | Subscription token (`claude setup-token` → `CLAUDE_CODE_OAUTH_TOKEN`), personal use |
| Claude runtime | Claude Agent SDK for Python (bundles the Claude Code CLI) |
| Language | German or English per episode; all prompts and skills for Claude in English |
| Input | Free-text topic description (may mention papers, authors, arXiv IDs, URLs) |
| Research | Always runs first; depth `quick` / `medium` (default) / `deep` per request. Parallel Haiku scouts return a ranked shortlist, Opus picks papers, our code downloads the full texts, and Opus reads all of them |
| Length | Per request: `kurz` (~5 min), `mittel` (~12 min), `lang` (~25 min) |
| Review | Fully automatic — no manual script approval step |
| TTS | Chosen per episode (web form): **Edge TTS** or **Gemini TTS** (free tier, needs a key); the other engine speaks the whole episode when the chosen one fails (never mixed). The settings only set the preselection |
| Handout | Optional PDF (Markdown + matplotlib plots → PDF) |
| Prompt editing | Named prompt blocks, editable in the web UI, reset-to-default, per-request override |
| Skills | Claude Code Agent Skills (`SKILL.md` folders) that Claude loads on demand; bundled defaults plus your own, managed in the web UI |
| Users | Single user: one web password |
| Hosting | One exposed port behind your existing reverse proxy; 4 GB RAM / 2 vCPU |
| Connectors | Web UI, private podcast RSS feed (email and REST API dropped on request) |
| Later | Periodic "new relevant papers" digest episodes (designed for, not built) |

## 2. Lessons from existing projects

| Project | What we take from it |
|---|---|
| Podcastfy | Declarative, user-editable conversation config (roles, style, structure); Edge TTS as free engine |
| Open Notebook / podcast-creator | Keep every stage's artifact on disk (outline, transcript, clips); speaker profiles; retries |
| NVIDIA pdf-to-podcast | Staged generation: outline → segments → dialogue → revision; job/status API |
| Together AI / Open NotebookLM | Schema-validated JSON script with a planning "scratchpad" first |
| Meta NotebookLlama | Separate "write for the ear" pass adapted to the TTS engine |
| Azzedde paper_to_podcast | Plan per section to reduce hallucination; enhancement pass removes repetition |
| zarazhangrui personalized-podcast | Claude Code itself as the writer, prompt kept in an editable Markdown file |

What almost none of them do, and we will: **a web research step before writing**,
**a sources list**, **loudness-normalized audio with chapters**, **a handout with
plots**, and **chat and feed delivery**.

## 3. Architecture

One application container plus a data volume. Kept deliberately small: no Redis,
no Postgres, no separate worker service.

```
                ┌──────────────────── app container ─────────────────────┐
 Browser ──────▶│ FastAPI (web UI + RSS feed)                            │
                │ Scheduler (APScheduler; cleanup now, digests later)    │
                │        │ all create Jobs                               │
                │        ▼                                               │
                │ Job queue (SQLite) ──▶ Worker (1 job at a time)        │
                │                          │                             │
                │   Pipeline: research → script → handout → tts → audio  │
                │        │ Claude Agent SDK      │ edge-tts / Gemini     │
                │        ▼                       ▼ ffmpeg                │
                │ Notifiers: Web Push                                    │
                └────────────────────────────┬───────────────────────────┘
                                             ▼
                         /data  (SQLite, episodes/, prompts/, settings)
```

Everything runs in **one Python process** (asyncio): FastAPI via uvicorn, the
scheduler and a single worker task. The queue lives in SQLite,
so jobs survive restarts; a job that was interrupted resumes from its last
completed stage.

### Key abstractions (these make later features plug in cleanly)

- **Job**: `{id, origin (web|api|schedule), topic, options, status, stage, progress, error, created_at, finished_at}`.
  Every interface only creates jobs and reads their state.
- **Pipeline stage**: `run(job_dir, options) → artifacts`. Stages are idempotent
  and skipped if their artifact already exists (makes resume and re-runs cheap).
- **TTSProvider**: `synthesize(lines, voices) → clips` (Edge, Gemini; later others).
- **Notifier**: `episode_ready(episode)` / `job_failed(job)` (Web Push, Email, Webhook).
- **Source** (for later): `fetch_new(since, query) → [PaperRef]` (arXiv, Semantic Scholar, RSS).

## 4. Generation pipeline

Every job has its own directory `data/episodes/<id>/`:

```
.claude/skills/   snapshot of the skills enabled for this job
request.json      topic + options + resolved prompt blocks
library/        long summaries of earlier episodes (snapshot for the script)
memory.json       mini + reference summary, key concepts, follow-up suggestions
research.md       research notes (Claude)
sources.json      [{title, authors, year, url, why_relevant}]
script.json       validated dialogue script
handout.md        handout text (optional)
plots.py          plotting code (optional)
figures/*.png     generated plots
handout.pdf       rendered handout
clips/*.mp3       per-line or per-chunk TTS output
episode.mp3       final audio (ID3 tags + chapters + cover)
log.jsonl         stage timings, Claude cost/turns, errors
```

### Stage 1 — Research: plan → scouts → selection → measured reading → synthesis

Modelled on established deep-research systems:
- Anthropic's multi-agent research system: a lead model plans and delegates
  self-contained tasks to cheaper parallel workers, effort scales with complexity,
  searches start wide then narrow, and workers write results to files.
- OpenAI and Gemini deep research: clarifying questions, then a research plan.
- STORM: perspective-guided research.
- PaperQA2: citation traversal.

Our Python code orchestrates the steps, not an LLM, so they are deterministic,
testable and resumable.

**0. Clarifying questions** (main model, a few web searches)
- If the topic is ambiguous or too broad, the job pauses (status `waiting`) with up to
  10 questions, each with premade answers and optional free text. Answers come from
  the web UI or the CLI and are passed to every later Claude call.

**1. Plan** (main model, no tools) → `plan.json`
- Focus, 3–8 key questions, and one task per scout: title, objective, where to
  start searching, what is out of scope.
- The number of scouts is chosen by the plan within the depth's range (`quick` 1–2,
  `medium` 2–4, `deep` 3–6).

**2. Scouts** (default **Haiku**, parallel) → `scouts/<task>.json`, `candidates.json`
- One per task, using `WebSearch`, `WebFetch` and the `paper-research` skill (arXiv,
  Semantic Scholar, OpenAlex), with a search budget.
- They rank rather than filter: candidates with IDs, metadata from the APIs, a 0–10
  score, a reason and a verbatim quote.
- Merged and deduplicated by arXiv ID, DOI or title; capped at 30.

**3. Selection** (main model) → `selection.json`
- Ranks up to 4/7/10 sources in order of how indispensable they are. The prompt
  explains the reading budget, so the core paper goes first.

**4. Download** (our code) → `papers/*.md`, `papers/index.json`
- arXiv HTML → PDF → open-access PDF via OpenAlex, converted to Markdown, capped at
  150k characters.

**5. Reading budget** (our code) → `reading.json`
- Every paper is measured (characters / 4 ≈ tokens).
- In ranked order:
  - the first paper is read completely;
  - the next ones completely while the budget (45k / 90k / 130k tokens) lasts;
  - a paper too long for the rest is read selectively;
  - a source without full text is read with a few WebFetch questions;
  - the rest are skipped; at most 3/5/7 papers are read.
- The budget keeps everything inside one context window.

**6. Reading and notes** (main model) → `research.md`, `sources.json`
- Greps each paper's outline, then reads it completely or selectively.
- Cross-checks the sources and fills gaps with at most 5 searches.
- Writes English notes organized by key question, with a `[Tag, file:lines]`
  reference on every claim, plus the podcast material.

**Handover to the script step.**
- Research and script stay separate calls: this keeps the script context small,
  makes retries cheap, and lets you regenerate the script without re-reading.
- The notes are not the only bridge. The script agent has `Read` access to
  `papers/` and follows the pointers when a chapter needs depth.
- The `fact-check` skill verifies central numbers against the cited paper passages.
  If a note and the paper disagree, the paper wins.

**Configuration** (settings, later also editable in the web UI):
- Scout model `haiku`, main model `opus`, script model `opus`.
- Scout range, searches, shortlist size, paper limit and reading budget per depth
  (`PROFILES`).
- `max_turns` per role.

**Logging:** `log.jsonl` records cost, turns and model for each call and role.

**Guardrails:**
- No `Bash`. The web is reached only through `WebSearch` and `WebFetch`; papers
  are downloaded by our code.
- Downloads are limited in size (for example 20 MB per PDF) and allowed only over
  `https`.
- Scouts that fail are logged, and research continues as long as at least one
  scout succeeds.

### Stage 2 — Script (Claude Agent SDK)
- Input: `research.md` and the prompt blocks `personas`, `style`, `structure`,
  `script_rules`, `length`.
- Two steps inside one session:
  1. Outline with chapters.
  2. Full dialogue, followed by a self-review pass (accuracy against the research,
     no repetition, natural German spoken language).
- Output via JSON schema:
  ```json
  {"title": "...", "summary": "...",
   "chapters": [{"title": "...", "lines": [
       {"speaker": "host|expert", "text": "...", "style": "neugierig"}]}]}
  ```
- Server-side validation checks the speaker values, the word count against the target
  length (~130 words/min), and a maximum line length. Retry once with feedback on failure.
- Rules for writing for the ear: spell out formulas, units and abbreviations; no
  Markdown; short sentences; the host asks the questions a listener would ask.

### Stage 3 — Handout (optional)
- Runs after the script, so it covers everything the conversation points to.
- Claude writes the **LaTeX body** (key ideas, typeset formulas with explanations,
  tables, glossary, sources) and matplotlib code for 1–3 figures. The figures use data
  from the research and are marked "schematisch" when approximate.
- **Our code**, not Claude, runs the plot code: AST allow-list, isolated
  subprocess, empty environment, resource limits. Figures are saved as vector PDF.
  Broken plots get one repair round.
- The body is checked, since commands for preamble, packages, macros and file
  access are forbidden. It is wrapped in our fixed preamble and compiled with
  `pdflatex`:
  - shell escape off and paranoid file access;
  - run twice, so the page count resolves.
- Compile errors go back to Claude with a log excerpt, for up to two repair rounds.

### Stage 4 — TTS
- **Edge TTS** (default, free, no key): one clip per line.
  - Default voices: host `de-DE-SeraphinaMultilingualNeural`, expert
    `de-DE-FlorianMultilingualNeural`; alternatives Katja/Conrad.
  - `style` maps to small rate/pitch tweaks. Limited concurrency (3), retries with
    backoff.
- **Gemini TTS** (if `GEMINI_API_KEY` is set): native two-speaker synthesis in chunks
  of about 1 chapter, with per-speaker voice and a style prompt. If quota or rate
  limit errors occur, the job falls back to Edge for the remaining chunks. Mixing
  engines within one episode should be avoided, so either restart the whole episode
  in Edge or make this configurable.

### Stage 5 — Audio post-processing (ffmpeg)
- Concatenate clips with short natural pauses: longer at speaker changes and between
  chapters.
- Optional intro/outro jingle from `data/assets/`.
- Two-pass `loudnorm` to −16 LUFS; mono MP3, 64–96 kbps. A 25-minute episode is about
  15 MB.
- ID3 tags (title, date, description with sources), chapter markers, cover image.

### Stage 6 — Memory and follow-ups (podcast memory)
- After the audio, Claude reads the finished script and writes `memory.json`:
  - `mini_summary`: one sentence; **only this** goes into later prompts, for every
    earlier episode (newest 60).
  - `reference_summary`: 200–400 words for a later script writer — claims and numbers,
    which concepts were explained and with which analogies, terms, open questions.
  - `key_concepts` and up to 5 `follow_ups` (title, topic, why).
- The plan and script prompts list the earlier episodes (mini summaries). The script
  stage copies the long summaries to `library/<id>.md`; Claude reads only the ones it
  refers to and lists them in the script's `episode_references` (validated IDs).
- The web UI shows the suggestions ("Starten" with the same options and this episode as
  `builds_on` parent, or "Als geplant übernehmen" as a planned child node).
- Since the knowledge graph (below), the stage also **tags** the episode and **links**
  it to related nodes through custom tools, and turns `episode_references` into
  `mentions` edges.
- Non-fatal: if this step fails, the episode is still done; "ab Verknüpfung neu
  erzeugen" (also for older episodes) runs only this step.

### Prior knowledge
- `options.audience`: `regular` (default; the listener knows the earlier episodes, so
  concepts explained there are refreshed in a sentence or two with a callback to the
  old analogy, and the time goes into depth) or `newcomer` (everything explained,
  earlier episodes only as pointers). The library lines carry each episode's key
  concepts so the script can tell what was explained already.

### Knowledge graph (replaces series)
Series and follow-ups were merged into one graph of all episodes. The first start of
this version wipes all pre-graph episodes, jobs and `series.json` once
(`graph.wipe_legacy_data`, marker `<data>/.graph-v1`).

- **Store** (`app/graph.py`, tables in the job database): `graph_nodes` (an episode job,
  or a planned episode with topic, goal, covers, sources and its own episode
  `options`, e.g. the research depth), `graph_edges` (directed `src → dst`, one per
  pair, kind `builds_on` | `deepens` | `broadens` | `mentions` with a reason; the
  structural kinds stay acyclic), `graph_tags` (unique case-insensitively, optional
  parent tag) and `graph_node_tags`.
- **Custom tools** (`app/claude.py` `ToolSpec`, served in-process as the MCP server
  `podcast`; `app/graph_tools.py`): read tools (search, node, neighbours, research
  notes, tag tree) for the research plan, reading, script, memory, expansion and
  planning calls; tag tools (create, tag/untag, rename, move, describe, merge; no
  delete) for memory, expansion and planning; link tools for the memory stage.
- **Neighbour knowledge** (`app/graph_context.py`): parents in full (reference summary,
  key concepts, tags, and their `research.md` and `papers/` copied to
  `neighbors/<node>/`, at most 4), siblings and finished children in one line,
  planned children (not pre-empted; teaser), the node's own planned goal. The script
  opens with a recap of the parents when there are any.
- **Expansion** (job kind `expand`, stage `expand`): "Vertiefen"/"Erweitern" propose
  3–5 planned nodes from the memory and at most 3 searches. It runs in a second
  worker lane, so it never waits behind an episode. `claude_max_parallel` caps the
  Claude Code processes of both lanes together.
- **Planning** (job kind `plan`, stages `research` → `graph_plan`): the former series
  planning, from a base node or for a new field. Deep overview research, then parts
  with `builds_on` indices (0 = base node), optional links to existing nodes, kind
  and tags. "Planung anpassen" re-runs only `graph_plan` and replaces the plan's
  still-planned nodes; produced ones stay fixed.
- **Producing** planned nodes: one at a time, or a node with all its planned
  descendants, parents first; each with its own options, which can be changed per
  node and once more when producing it.
- **Web**: `/graph` (Cytoscape.js + dagre, vendored; tag filter, search, focus mode,
  node panel with all actions), `/tags`, the episode page's graph section, and "Anknüpfen
  an" on the new-episode form.

### Source restrictions and overview mode
- `options.source_filter`: `all`, `peer_reviewed` (journal or conference, accepted
  arXiv versions count; no plain preprints) or `top` (main track of a top venue of
  the field, or a top paper by citations). Scouts report `venue`, `peer_reviewed`,
  `top_tier`, `is_review` and `citations` from the API metadata (guidance in the
  `paper-research` skill, `reference/venues.md`); our code drops every candidate
  that does not qualify before the selection and logs what it dropped. If none is
  left, the research stops with a clear message.
- `options.research_mode = "overview"` (always for planning jobs): recent reviews
  and surveys first. The plan always has a review scout, and a recent review (≤ 4
  years) is put first in the reading order if the selection missed it.

### Robustness
- Claude failures are classified; transient ones (rate limit, overload, network,
  killed process, unknown crash) are retried after 30 s and 90 s. At most
  `claude_max_parallel` (default 3) Claude processes run at once.
- Scouts are retried differently: a scout that fails for a transient reason waits
  until another scout has ended (so it restarts with one process fewer running,
  which is what helps when memory ran out), at most twice. Each such failure also
  lowers the number of scouts running at once for the rest of that research. If no
  other scout is left, it retries alone after 30 s.
- Edge TTS waits out throttling (5–120 s between up to 6 attempts) and cancels the
  remaining requests when a line finally fails; finished clips are kept.
- Stage and scout failures log the full technical details, since the job's error
  field is cleared on resume.

## 5. Customizable prompts

- Defaults ship in the image: `app/prompts/defaults/*.md` (Jinja2).
- Overrides live in `data/prompts/*.md`. An override replaces its default block.
- Blocks:

  | Block | Content |
  |---|---|
  | `personas` | Names, backgrounds, speaking style of host & expert (default: Lena, curious science journalist; Dr. Jonas, expert) |
  | `style` | Tone, humor level, formality (du/Sie), audience level |
  | `structure` | Intro/hook, chapters, recap, outro/sign-off, podcast name |
  | `research` | How to research, which sources to prefer, depth rules |
  | `script_rules` | Write for the ear, TTS-specific constraints, accuracy rules |
  | `handout` | Handout structure and plot guidance |
  | `system` | Global rules (German output, cite sources, no invented numbers) |

- Web UI: a list of blocks, textarea editor, preview of the fully assembled prompt,
  "reset to default", and a diff against the default.
- Per request: an "advanced" section on the website (for example
  `stil: locker`), which is appended to the relevant block for that job.
- `request.json` stores the resolved prompt so every episode is reproducible.

## 5a. Skills for Claude

Prompt blocks and skills do different jobs:
- **Prompt blocks** say *what* to produce and in which style. They are always
  included in the prompt.
- **Skills** are reusable *how-to* knowledge: instructions, reference files and
  optionally scripts. Claude loads a skill only when it is relevant, so a skill can
  hold far more detail than a prompt without costing context on every call.

**How they are wired in:**
- Skills use the standard Claude Code format: `<name>/SKILL.md` with front-matter
  (`name`, `description`), plus optional `reference/*.md` and `scripts/*`.
- Bundled defaults ship in `app/skills/`. Your own skills, or overrides of the
  bundled ones, live in `data/skills/`, which takes precedence.
- At job start, the enabled skills are copied into `<job_dir>/.claude/skills/`. This
  keeps a snapshot, so each episode is reproducible.
- The Agent SDK runs with `setting_sources=["project"]` and the `Skill` tool allowed,
  so Claude discovers the skills automatically.
- Each pipeline stage has a list of which skills it enables. A skill can also be
  switched on for a single request.

**Bundled skills (first version):**

| Skill | Used in | Content |
|---|---|---|
| `paper-research` | research | Using the arXiv API, Semantic Scholar API and OpenAlex through WebFetch (endpoints and query syntax in `reference/`); finding the original paper, citations and follow-ups; judging source quality |
| `podcast-dialogue` | script | Spoken dialogue style (German or English): how to phrase questions, fillers used sparingly, analogies, how to handle du/Sie, bad and good examples |
| `tts-friendly-text` | script | Rules and lexicon (`reference/pronunciation.md`) for numbers, units, formulas, English terms and abbreviations as they should be spoken by Edge or Gemini |
| `fact-check` | script (review) | Checklist to verify each claim and number in the script against `research.md` / `sources.json` |
| `handout-plots` | handout | matplotlib style guide (fonts, colors, sizes for A4), plot types per content (timeline, comparison, bar, schematic), labelling when data is approximate |
| `digest-ranking` | *(later)* digest | How to score new papers against your interests |

**Managing skills:**
- The web UI has a **Skills** page: list skills, enable or disable them per stage,
  edit `SKILL.md` and its reference files, create a new skill, reset a bundled skill,
  and upload a skill as a zip (for example one from `anthropics/skills`).
- Episode logs record which skills Claude actually loaded, so you can see whether a
  skill is used.

**Scripts in skills and safety:**
- By default Claude has no `Bash`, so scripts inside skills are not executed; only
  their instructions and reference files are used.
- A skill can be marked `allow_scripts: true` in the UI. For that stage Claude then
  gets `Bash` restricted to `python .claude/skills/<name>/scripts/*`, running with the
  clean environment (no secrets), the job directory as its working folder and a
  timeout.
- Plot rendering stays with our own runner, as described in Stage 3.

## 6. Interfaces

### Website (FastAPI + Jinja2 + htmx, no JS build step)
- Login with a single password (bcrypt hash from env), signed session cookie, login
  rate limit.
- Pages:
  - **New episode**: topic, length, research depth, handout on/off, optional extra
    instructions.
  - **Episodes**: list, live status of the running job, audio player, script, sources,
    handout download, delete/regenerate.
  - **Prompts**: block editor.
  - **Settings**: voices, TTS engine, notification targets, RSS link.

### Other connectors
- **Podcast RSS**: `/feed/<secret-token>.xml` with iTunes tags, subscribable in
  AntennaPod, Pocket Casts and similar apps. Audio URLs carry the same token.
- Email notifications and a REST API with webhooks were dropped on request.

## 7. Future: periodic digest episodes (design only)

What already exists or will be prepared:
- Job `origin=schedule`.
- The in-process scheduler.
- The `Source` interface.
- The notifier fan-out.
- The RSS feed.

Later additions:
- **Table `subscriptions`**: `{name, interests (free text), sources (arXiv categories,
  keywords), cron, length, enabled}`.
- **Table `seen_papers`**: `{source, paper_id, first_seen, used_in_episode}` for
  deduplication.
- **Digest flow**:
  1. Fetch candidates from the sources since the last run.
  2. Claude ranks them against `interests`.
  3. The top N go into the normal pipeline with a `digest` structure block ("3 papers
     this week").
  4. Store the used IDs.
- Web UI: a subscriptions page.

No change to the pipeline is needed. It is just a new job producer and a prompt block.

## 8. Docker setup

```
paper-podcast/
├── Dockerfile            python:3.12-slim + ffmpeg + TeX Live (pdflatex)
├── docker-compose.yml    one service `app`, volume ./data:/data, port 8000
├── app/
│   ├── main.py           starts web, scheduler, worker
│   ├── config.py         settings stored in SQLite (edited in the web UI)
│   ├── db.py             SQLite (SQLModel)
│   ├── jobs.py           queue + worker + resume
│   ├── pipeline/         research.py script.py handout.py tts/ audio.py
│   ├── claude.py         Agent SDK wrapper (tools, schema, cost logging)
│   ├── prompts/          defaults/*.md + loader
│   ├── skills/           bundled Agent Skills (<name>/SKILL.md, reference/, scripts/)
│   ├── web/              routes, templates, static
││   └── feed.py
└── tests/
```

Configuration:
- It lives in SQLite (`/data/app.sqlite3`, owner-only), not in environment variables.
- The first-run setup dialog asks for the essentials: setup code, password, Claude
  token, podcast and speaker names.
- The settings page covers everything else, in sections.
- Only `DATA_DIR` comes from the environment.

Runtime details:
- The container runs as a non-root user.
- The Claude subprocess gets a minimal environment containing only its token, never
  the SMTP or other secrets.
- Resources: about 1 GB RAM for the Claude session, and ffmpeg is light, so this fits
  a 4 GB VPS with headroom.
- Cleanup: old clips are deleted after success; there is an optional retention policy.

## 9. Milestones

1. **Core pipeline (CLI)**: config, prompt blocks, skill loading with the bundled
   skills, research → script → Edge TTS → ffmpeg, runnable as
   `python -m app.cli "Thema"`. Includes Docker image and compose file.
2. **Job queue + web UI**: login, new episode, episode list and player, prompt
   editor, skills page.
3. **Handout**: Markdown + plots → PDF, delivered via web.
4. **Connectors**: RSS feed.
5. **Polish**: Gemini TTS provider with fallback, jingle, chapters, cover, retries,
   tests.
6. *(Later)* Periodic digest episodes.

## 10. Risks & open points

- **Edge TTS is unofficial**: it could break or be rate-limited. It sits behind the
  TTS interface, so it can be swapped for Gemini, OpenAI or local engines.
- **Gemini free tier**: the daily limits are small and change over time, so treat it
  as best-effort.
- **Subscription quota**: deep research plus long scripts use a noticeable part of
  the plan's usage limits. Cost and turns are logged per job, and `max_turns` is
  capped per stage.
- **Subscription token terms**: fine for a personal, single-user server. If the
  server is ever opened to others, switch to `ANTHROPIC_API_KEY`.
- **Accuracy**: the prompts require every number to come from `research.md`, and the
  sources are listed in the episode notes and handout. Hallucination is reduced, not
  eliminated.
- **Topic-only input**: PDF upload or direct links could be added later as another
  input type without touching the pipeline, since research just gets extra material.
