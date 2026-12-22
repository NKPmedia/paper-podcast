# Paper Podcast

A self-hosted server that turns a topic or paper description into a German or English
two-person podcast (chosen per episode): Claude Code researches the topic on the web, writes a dialogue
between a curious host and an expert, and a free online TTS speaks it.

See [PLAN.md](PLAN.md) for the full design. Implemented so far:
- the core pipeline and the handout;
- the password-protected web UI, installable on the phone as an app, with push
  notifications;
- the knowledge graph of all episodes, with tags;
- the podcast feed.

> **Upgrading from a version with series ("Reihen"):** the first start of this
> version deletes **all existing episodes, jobs and series**, irreversibly. It
> writes the marker `/data/.graph-v1` so this happens only once. Settings, prompts,
> skills, uploads, push subscriptions and the feed token stay. Back up
> `/data/episodes` first if you want to keep the MP3s. The Telegram bot is gone;
> stored Telegram settings are ignored.

Episode titles are short labels built from the topic's own key terms ("Überblick: Offline RL",
"Offline RL: Conservative Q-Learning"), following one rule (`TITLE_RULE` in `app/models.py`). On the episode page
(**Titel ändern**) and in the form of a planned node in the graph, **✨ Titel generieren** asks Claude (the small
scout model, one call at a time, independent of the episode queue) for a new suggestion; it only fills the field,
**Speichern** applies it everywhere (list, graph, feed, `script.json`/`episode.json` and the title tag of the MP3;
the handout PDF keeps its old title).

## Prebuilt image (GitHub Actions)

On every push, GitHub Actions runs the tests and, if they pass, builds the Docker image
and pushes it to the GitHub Container Registry
(`.github/workflows/docker.yml`):

| Tag | When |
|---|---|
| `ghcr.io/nkpmedia/paper-podcast:latest` | `main` |
| `:<branch>` | Every other branch |
| `:sha-<commit>` | Every build |
| `:1.2.3` / `:1.2` | Git tags like `v1.2.3` |

Pull requests are built but not pushed.

To run the prebuilt image, use [`docker-compose.example.yml`](docker-compose.example.yml):
copy it to `docker-compose.yml`, then run `docker compose up -d`.
Update with `docker compose pull && docker compose up -d`.

If the package is private, log in on the server once with a token that has
`read:packages`. Alternatively, make the package public under GitHub → Packages →
paper-podcast → Package settings.

### Automatic update in Portainer

After every successful build on `main` (the branch tagged `latest`), the workflow's `deploy` job tells Portainer
through its API to pull the new `latest` image and redeploy the stack. This works with
the free Community Edition (stack webhooks would need the Business Edition).

1. In Portainer: **My account → Access tokens → Add access token**, copy the token.
2. Open the stack; its ID is in the address bar: `…/stacks/<ID>?…`.
3. In GitHub → repository **Settings → Secrets and variables → Actions**, add the
   secrets:

   | Secret | Example |
   |---|---|
   | `PORTAINER_URL` | `https://portainer.example.org:9443` |
   | `PORTAINER_API_KEY` | the access token |
   | `PORTAINER_STACK_ID` | `7` |

   With a self-signed certificate, also add the **variable** (not secret)
   `PORTAINER_INSECURE` = `true`.

Notes:
- Portainer must be reachable from GitHub's runners (the internet).
- The job keeps the stack's file and environment variables as they are in Portainer
  and only adds "pull image". Stacks from the web editor, an upload or a Git
  repository all work.
- If the package is private, add the GHCR login under Portainer → **Registries**, so it
  can pull the image.
- Without the secrets the job is skipped with a notice; other branches and pull
  requests never deploy. Wrong token, unknown stack ID or an unreachable Portainer
  fail the job with a clear message.
- Data lives in the `paper-podcast-data` volume and survives the redeploy. A running
  episode is interrupted and resumes from its last finished step after the restart.

## Quick start (Docker, build locally)

```bash
docker compose build
docker compose up -d
docker compose logs app | grep -A1 Ersteinrichtung   # shows the one-time setup code
```

Open the web UI. On the first visit a short **setup dialog** asks for:

| Field | |
|---|---|
| Setup code | Printed in the server log, so nobody else who reaches your fresh server can claim it |
| Password | For the web UI |
| Claude token | Run `claude setup-token` once on your own machine |
| Podcast name, host and expert names | |
| Allow plain-HTTP login | Only offered over HTTP; for testing without a proxy |

**Where settings are stored:**
- All configuration lives in the local SQLite database `app.sqlite3`, readable only by
  the owner. There is no `.env` file.
- The database sits in the `paper-podcast-data` volume, together with the episodes,
  prompts, skills and uploads.
- The setup dialog asks only for the essentials.
- Everything else is on the **Einstellungen** page, in sections: Podcast, Claude
  (token and models), Stimmen, Audio, Recherche limits, Zugang & Netzwerk,
  and Passwort.
- Changes apply immediately.
- **Connection checks:** when the settings page opens, it checks in the background
  whether the Claude token works (one tiny request with the scout model), whether
  the Gemini key and model are valid, and whether Edge TTS is reachable.
  - Each section shows the result with a clear message.
  - Results are cached and re-checked when the relevant settings change, or via
    "Erneut prüfen".
  - A failed check also shows a banner on the start page.
- To reset a forgotten password:
  `docker compose exec paper-podcast python -m app.cli set-password`.

**Networking:**
- The web UI listens on `127.0.0.1:8000`. Point your reverse proxy (HTTPS) at it.
- If the proxy runs on another machine or in another Docker network, change the
  `ports:` entry.

**Where episodes go:** `/data/episodes/<datum>-<thema>/` inside the volume, with the
finished audio as `episode.mp3`.

## Web UI

| Page | What you can do |
|---|---|
| Episodes (start page) | The list of all episodes with live status, plus what is running right now. |
| New episode (`/new`) | Start an episode: topic, length, research depth, language (German or English), extra wishes, and optional additions to prompt blocks or extra skills for this episode only. **Anknüpfen an:** optionally one or more existing nodes it builds on, goes deeper into or broadens. |
| Graph (`/graph`) | The knowledge graph of all episodes (see below). Pan and zoom, filter by tag (a tag includes its sub-tags), search, and a focus mode showing a node with its neighbours (`?focus=<node>`). Tapping a node opens a panel (a bottom sheet on the phone) with its tags, summary or goal, edges, options and all actions. "Gebiet planen" plans a new field. |
| Tags (`/tags`) | The tag tree with counts and descriptions: rename, describe, move under another tag, merge or delete. A tag opens the graph filtered by it. |
| Episode | **Im Graphen:** tags, parents, children and planned children (each planned child with its research depth and "Folge erstellen"), plus the actions Vertiefen, Erweitern and Reihe ab hier planen. Follow-up suggestions can be started right away or kept as planned nodes. See live progress per stage, the research plan and how each paper was read. Play the episode with a chapter list and download the MP3. Read the script, research notes and sources. See the **Claude usage** (total tokens: input, output, cache reads and writes, plus the API-equivalent cost, and every call with model, turns and tokens) and the **process log** ("Ablauf": every stage, Claude call, download, retry and error with timestamps). See the research details: candidates, selection and which full texts were downloaded. Cancel, resume after an error, re-generate from a stage, or delete. |
| More (`/more`) | Turn push notifications on or off, see and remove registered devices, install the app, and reach prompts, skills, connections and settings. |
| Prompts | Edit the prompt blocks with preview and syntax check, and reset them to the default. |
| Skills | Choose which skills each stage uses. View the bundled skills; editing one creates your own copy, which you can reset later. Create new skills or import a `.zip`. |

**Job handling:**
- Episodes and planning jobs run one at a time; further jobs wait in a queue.
- Expansions ("Vertiefen", "Erweitern") run in a second, quick lane. They never
  wait behind a running episode, and at most one runs at a time.
- **Einstellungen → Claude → Parallele Claude-Aufrufe** caps the Claude Code
  processes of both lanes together.
- After a restart, an interrupted job continues from its last finished step.
- **Live progress:** every running job shows "Schritt x von y" (only the stages it
  really runs), a concrete message ("Lade Paper 3 von 7", "Skript, Versuch 2 von 3: zu
  kurz …", "Sprachausgabe: Zeile 45 von 210"), what Claude is doing right now
  ("sucht im Web: …", "liest papers/x.md", "Runde 7") and the elapsed time of the
  step and the job. Waiting jobs show their place in their lane ("Wartet – Platz 2,
  vor dir läuft …"). The episode page, the job page, the list and the graph page
  update live; `/episodes/<id>/status.json` and `/jobs.json` carry the same data.
  The CLI (`app.cli new` / `resume`) prints the activity lines as well.

**Security:**
- One password, stored as a scrypt hash.
- Login is throttled after 5 failed attempts.
- All forms carry CSRF tokens.
- Session cookies are `SameSite=Lax`.
- Research notes are rendered without raw HTML.
- Sessions last 180 days so the installed app stays logged in; logging out ends it.
- Push endpoints must be `https`; payloads are end-to-end encrypted (RFC 8291) and
  only contain the title, a short summary and a link. Dead subscriptions (404/410)
  are removed automatically.

## Knowledge graph

All episodes hang in one big graph. There are no series any more: a "series" is
simply a branch of the graph.

**Nodes:**
- A node is an episode (finished, queued, running or failed) or a **planned**
  episode that does not exist yet.
- A planned node keeps its own episode options: **research depth** (Schnell /
  Normal / Gründlich), length, language, prior knowledge, handout, voice and
  sources.
- You can change these options per node at any time, and once more when you
  produce the episode.

**Edges:** directed, from the more basic node to the one that goes on from it. Each
edge has a short reason. There are four kinds:

| Kind | Meaning |
|---|---|
| baut auf | builds on |
| vertieft | goes deeper into a sub-topic |
| erweitert | broadens to a neighbouring topic |
| erwähnt | the episode mentions an earlier one; set automatically from the script |

The first three can never form a cycle.

**Tags:**
- There is one shared vocabulary, which can be hierarchical (e.g.
  `Machine Learning › Reinforcement Learning › Continual RL`).
- Claude manages it through its own tools: it searches, creates, renames, moves and
  merges tags, and tags every episode and every planned node.
- It reuses existing tags first. You can rename, move, merge and delete tags
  yourself on the Tags page.

**Growing the graph from a node:**
- **Vertiefen** / **Erweitern** (quick, 1–3 minutes): Claude looks at the node, its
  neighbours, the podcast memory and the tag tree, runs at most 3 web searches,
  and proposes 3–5 planned nodes. You can give a hint and the number.
- **Reihe ab hier planen** (thorough, 15–30 minutes): a deep overview research of
  the field around the node. Then Claude plans a whole branch: parts with goals,
  key points, sources, tags and what builds on what.
  - You can revise the plan in your own words.
  - Parts that were already produced stay fixed.
  - **Neues Gebiet planen** does the same without a base node.
- Produce a planned node, or **all planned nodes below one**. All planned nodes
  below one are produced parents first, so every episode can use its finished
  parents.

**Episodes use their neighbours.** When an episode is made, it gets:
- the **parents'** long summaries, key concepts and tags;
- the parents' **research notes and papers**, copied to `neighbors/<node>/`. The
  research builds on them instead of repeating them, and the script opens with a
  short recap ("last time …");
- the **siblings** (other children of the parents), in one line each, to avoid
  overlap;
- the **planned children**, so the episode does not pre-empt them; the closing
  teaser points to the first one;
- **graph tools** (search by text or tag, read any node's summary or research
  notes, walk the neighbours), so Claude can look further than one step.

A normal episode without a parent is still possible. Afterwards Claude tags it and
links it to related nodes; you can remove those links.

**Deleting and revising:**
- Deleting an episode that others build on, or that came from a plan, keeps its
  node as a planned node with the episode's options, so the branch stays
  connected.
- Revising a plan or retrying an expansion replaces only the proposed nodes you
  have not built on. Nodes with your own edges or children stay.
- A re-proposed node with the same title keeps the options and tags you gave the
  old one.

**Offline:** the graph libraries are bundled and cached by the app, but the graph
data needs a connection.

## Phone app (PWA)

The web UI is an installable web app and the main way to use Paper Podcast. On a
phone it shows a tab bar at the bottom (Episoden · Neu · Graph · Mehr).

**Requirements:**
- The server must be reached over **HTTPS** (e.g. behind a reverse proxy or a
  tunnel). Browsers only install apps and send notifications on secure origins;
  `http://localhost` works for testing on the computer itself.
- Set `PUBLIC_BASE_URL` to that HTTPS address.
- The server needs outbound access to the browsers' push services
  (`fcm.googleapis.com`, `*.push.apple.com`, `updates.push.services.mozilla.com` …).

**Install:**
- *Android (Chrome, Edge, Samsung Internet):* open the address, log in and tap
  **Installieren** on the start page, or use the browser menu → *App installieren*.
- *iPhone / iPad (Safari):* Share button → *Zum Home-Bildschirm*. Push
  notifications on iOS need iOS 16.4 or newer and only work in the installed app.

**Notifications:** Under **Mehr → Mitteilungen** each device can turn them on.
You get one when:
- Claude has questions about an episode;
- an episode is finished;
- a job fails;
- a plan is ready;
- the proposals of an expansion are ready.

Tapping it opens the matching page; plans and expansions open the graph, focused on
the node. The VAPID key is generated once on first start and stored with the
other secrets in the database; changing it invalidates all device subscriptions.

**Player:** skip −15 s / +30 s, chapter jumps, playback speed, the last position
is remembered per episode, and lock-screen controls (Media Session). An episode
can be **saved offline** on the device; the start page, episode pages and saved
audio keep working without a connection.

**Sharing:** On Android the installed app appears in the share menu. Sharing a
link or text (e.g. a paper from the browser) opens a new episode with that as the
topic. Logging out deletes the cached pages and offline episodes on that device.

**Icons:** generated from the podcast cover if one is uploaded, otherwise a
default microphone icon.

## Podcast feed

The **Verbindungen** page shows your private feed URL, with a copy button.
- Subscribe to it in AntennaPod, Pocket Casts or Apple Podcasts ("follow a show
  by URL"), and new episodes appear automatically.
- Each episode includes its chapters (Podcasting 2.0), show notes with sources,
  and a handout link.
- The URL contains a secret token. For a new one, delete `/data/feed_token` in the volume (or set
  `FEED_TOKEN`) and restart.

## CLI

Inside the running container:

```bash
# Queue an episode for the server (it shows up in the web UI)
docker compose exec app python -m app.cli enqueue "Neue Festkörperbatterien" --length kurz

# Or run one directly in the foreground, without the queue
docker compose exec app python -m app.cli new "Neue Festkörperbatterien" \
    --length mittel          # kurz (~5 min) | mittel (~12 min) | lang (~25 min)
    --depth medium           # quick | medium | deep research
    --language en            # de | en (default: the setting default_language)
    --no-questions           # never ask clarifying questions before the research
    --extra "Fokus auf Anwendungen in E-Autos"
    --block "style=Etwas mehr Humor."   # append to a prompt block for this episode
    --skill mein-skill       # enable an extra skill

# Resume, or re-run from a stage (research | script | tts | audio)
docker compose exec app python -m app.cli resume /data/episodes/<id> --from-stage script

docker compose exec app python -m app.cli prompts   # list prompt blocks (* = customized)
docker compose exec app python -m app.cli skills    # list skills
```

## Pipeline

| Stage | What happens | Output |
|---|---|---|
| research | 0. **Clarifying questions** (see below). 1. **Plan:** Opus writes a research brief (focus, key questions) and one task per scout. 2. **Scouts** (Haiku, in parallel) search and rank candidates. 3. **Selection:** Opus ranks the sources to read. 4. Our code **downloads and measures** the full texts (arXiv HTML → PDF → open-access PDF). 5. A **reading budget** decides from the measured lengths how many papers are read, and which completely. 6. **Reading:** Opus reads them (completely or the key sections), cross-checks them, fills gaps with a few searches and writes the notes in English | `clarify.json`, `plan.json`, `scouts/`, `candidates.json`, `selection.json`, `papers/`, `reading.json`, `research.md`, `sources.json` |
| script | Claude writes the dialogue from the notes and looks up details in `papers/` when needed; the result is checked (length, speakers, no formulas) and retried with feedback | `script.json` |
| handout (optional) | Claude writes the handout body in **LaTeX**, with properly typeset formulas, tables and a glossary, plus matplotlib code for 1–3 figures. Our code renders the figures as vector PDFs in a sandbox and compiles the document with **pdflatex** under a fixed preamble. If compilation fails, Claude gets the error log and up to two repair rounds. Everything the script points to ("steht im Handout") is included | `handout/` (incl. `handout.tex`), `handout.pdf` |
| tts | **Gemini** multi-speaker TTS (one request per chapter, both voices in one natural take) when `GEMINI_API_KEY` is set. When its free quota runs out, it switches to **Edge TTS** for the whole episode, so voices are never mixed. Without a key it uses Edge TTS: one clip per line, free, no key. Finished clips are reused on resume. | `clips/` |
| audio | Clips joined with pauses, optional intro/outro, loudness normalized to -16 LUFS, MP3 with ID3 tags and chapters | `episode.mp3`, `episode.json` |
| memory | Claude summarizes the episode (a one-line mini summary for every later prompt, a longer reference summary for referring back), suggests follow-ups, **tags** it with its tag tools and **links** it to up to 3 related nodes. Script references to earlier episodes become "erwähnt" edges. Failures here never fail the episode | `memory.json`, tags and edges in the graph |

**Clarifying questions.** Before the research starts, the main model looks at the
topic (with up to 3 quick web searches) and decides whether it is clear. If it is not
(an ambiguous name, a very broad topic, several candidate core papers, unclear
audience), it asks **up to 10 questions**, each with 2–5 premade answers and, where it
makes sense, a free-text answer. The episode then pauses with status **Rückfragen**:
- **Web UI:** the episode page shows the questions as a form. "Ohne Antworten weiter"
  lets Claude decide on its own.
- **CLI (`new`, `resume`):** the questions are asked in the terminal.

The answers go into every later Claude call (scouts, selection, reading, script) and
are shown on the episode page. A clear topic gets no questions. Switch this off per
episode with "Rückfragen erlauben" (web) or
`--no-questions` (CLI). Everything is stored in `clarify.json`.

Research depth sets the effort (`PROFILES` in `app/pipeline/research.py`):

| Depth | Scouts (the plan picks) | Searches per scout | Sources ranked | Papers read at most | Reading budget |
|---|---|---|---|---|---|
| `quick` | 1–2 | 5 | 4 | 3 | ~45k tokens |
| `medium` | 2–4 | 5 | 7 | 5 | ~90k tokens |
| `deep` | 3–6 | 7 | 10 | 7 | ~130k tokens |

**Main text first, and nothing is cut silently.** Every downloaded paper is split into
its main text (`papers/<id>.md`) and, if it has one, its appendix
(`papers/<id>.appendix.md`); the reference list is removed. The length cap
(`paper_max_chars`) applies to the main text alone, so the main part almost always
fits completely. Only if the main text itself is longer is it cut, at a paragraph
break, with a visible `[… TRUNCATED …]` marker. Whatever an agent does not get is
stated in three places:
- at the top of the file itself;
- in the research prompt, as "Coverage" for each paper;
- in the script and handout prompts, together with whether the research read the
  paper completely or only its key sections.

The research notes also mark sources that were read only selectively or whose
main text was cut. The episode page shows "Hauptteil gekürzt", "Anhang separat" and
"Literaturliste entfernt" per paper.

**How many papers are read depends on their length.** After the download, every main
text is measured (about 4 characters per token; a typical paper is 8k–15k tokens, long ones
are capped at 35k by `paper_max_chars`). In the order the selection ranked them:
- the first paper (the core paper) is always read completely;
- the next ones are read completely while the budget lasts;
- a paper too long for the rest of the budget is read selectively (abstract,
  introduction, method, results, conclusion; about a fifth plus 8k tokens);
- a source without full text costs about 4k tokens (targeted WebFetch questions);
- everything after that, or beyond the paper limit, is not read.

So a topic with short papers gets more of them; one with long papers gets fewer.
The episode page shows the length and reading mode of every paper under
"So wurde recherchiert", together with the plan.

**Why this design.** It follows how established deep-research systems work:
- Anthropic's [multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system):
  - a lead agent plans first and gives each subagent a self-contained task (objective,
    where to start, what is out of scope);
  - effort scales with how complex the topic is;
  - searches start broad and then narrow;
  - subagents write their results to files and pass back only short references.
- OpenAI and Gemini deep research: clarifying questions, then a written research plan.
- [STORM](https://arxiv.org/abs/2402.14207): research from several distinct perspectives,
  here one per scout.
- [PaperQA2](https://github.com/Future-House/paper-qa): citation traversal (a scout
  perspective for deep research).

One model reads all selected papers in a single context. The reading budget keeps
the papers, the prompt and the notes together inside Claude's context window, so
nothing read early gets compacted away.

`research.md` is the handover to the script step:
- Every claim is cited with a pointer into the full text, e.g.
  `[Gu 2023, papers/arxiv_2312.00752.md:210-245]`.
- A section **Podcast material** collects examples, analogies, surprising
  findings and quotes.
- The notes are in English; the script agent writes the episode in the chosen language.
- The script agent reads the notes and opens the cited passages when it needs
  depth or checks facts.

Every stage is skipped if its output already exists, and so is every research step.

**Episode title:** chosen by the AI. It appears as soon as the research is done, and
the script's final title replaces it.

**Errors:** a failed episode shows a short summary of the cause, e.g. "Claude konnte
sich nicht anmelden …" or "alle 3 Scouts …". Under "Technische Details" you find the
original error text, Claude Code's last output lines and the full stack trace. `log.jsonl` records timings,
progress messages, Claude cost, turns and tokens, and which skills Claude actually used;
the episode page shows it as the process log.

## Customizing

**Prompt blocks.** Copy a file from `app/prompts/defaults/` to `/data/prompts/`
and edit it. Blocks are Jinja2 templates with `{{ host_name }}`, `{{ expert_name }}`,
`{{ podcast_name }}`, `{{ minutes }}`, `{{ target_words }}` and
`{{ research_depth }}`, `{{ handout }}`, `{{ language }}` (`de`/`en`) and
`{{ language_name }}` (`German`/`English`) available.

**Language.** All prompts, prompt blocks and skills that Claude sees are in English.
Research notes, the selection focus and reasons are written in English. Everything
listeners hear or read (title, show notes, chapters, dialogue, handout) is written in
the language chosen for the episode. German and English episodes use their own Edge
voices (Einstellungen → Stimmen); Gemini voices speak both. Prompt blocks you
customized before this change stay as you wrote them; use "Zurücksetzen" on the
Prompts page to get the new English defaults.

| Block | Controls |
|---|---|
| `system` | Global rules: episode language, no invented numbers, citing sources |
| `personas` | Host and expert |
| `style` | Tone, audience, humor |
| `structure` | Episode outline and target length |
| `research` | How to research, and depth |
| `script_rules` | Writing for the ear |
| `handout` | Handout (milestone 4) |

**Skills.** Claude Code Agent Skills in `app/skills/`:

| Skill | Content |
|---|---|
| `paper-research` | arXiv, Semantic Scholar and OpenAlex APIs |
| `podcast-dialogue` | Natural spoken dialogue, German or English (formerly `german-podcast-dialogue`; old names in `skills.json` keep working) |
| `tts-friendly-text` | Writing text that TTS pronounces correctly |
| `fact-check` | Checking the script against the research |
| `handout-plots` | Plot style guide for the handout |

- **Add your own:** put a folder with a `SKILL.md` into `/data/skills/<name>/`. The
  same name as a bundled skill overrides it.
- **Choose skills per stage:** use `/data/skills.json`:

  ```json
  {"stages": {"research": ["paper-research", "mein-skill"]}}
  ```

**Intro, outro and cover.** Upload these under **Verbindungen → Klang & Cover**:
- Audio is checked and converted; jingles can be at most 60 s.
- The cover is cropped to a square 1400 × 1400 JPEG.
- They are used for new episodes, the MP3 tags and the feed.

## Security notes

- Claude gets no `Bash` tool. Research uses only WebSearch, WebFetch, Read and Grep;
  scripting uses only Read.
- Handout plot code comes from Claude and is treated as untrusted:
  - An allow-list check before it runs: only `matplotlib`, `numpy` and `math`; no file,
    network or introspection functions.
  - A separate isolated Python process with an empty environment and CPU, memory
    and file-size limits.
- The LaTeX body from Claude is untrusted too:
  - It is checked before compiling: no preamble, packages, macro definitions,
    file access (`\input`, `\write` …), `\csname` or `^^` escapes.
  - `pdflatex` runs with shell escape off and kpathsea's paranoid file access
    (no absolute paths, no `..`), in a temporary folder, with an empty environment
    and limits.
- Papers are downloaded by our code, not by Claude:
  - only public `https` addresses, checked again on every redirect;
  - a size limit, 20 MB by default.
- App secrets are blanked out in the environment of the Claude subprocess.
- The container runs as a non-root user.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest        # needs ffmpeg on PATH
```

The tests use a fake Claude and a fake TTS, so they need no network or tokens.
