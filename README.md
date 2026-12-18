# Paper Podcast

A self-hosted server that turns a topic or paper description into a German or English
two-person podcast (chosen per episode): Claude Code researches the topic on the web, writes a dialogue
between a curious host and an expert, and a free online TTS speaks it.

See [PLAN.md](PLAN.md) for the full design. The core pipeline, the handout, the
password-protected web UI (installable on the phone as an app, with push notifications),
the optional Telegram bot and the podcast feed are implemented.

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
| Telegram bot token (optional) | |
| Allow plain-HTTP login | Only offered over HTTP; for testing without a proxy |

**Where settings are stored:**
- All configuration lives in the local SQLite database `app.sqlite3`, readable only by
  the owner. There is no `.env` file.
- The database sits in the `paper-podcast-data` volume, together with the episodes,
  prompts, skills and uploads.
- The setup dialog asks only for the essentials.
- Everything else is on the **Einstellungen** page, in sections: Podcast, Claude
  (token and models), Stimmen, Audio, Telegram, Recherche limits, Zugang & Netzwerk,
  and Passwort.
- Changes apply immediately, and a Telegram change restarts the bot.
- **Connection checks:** when the settings page opens, it checks in the background
  whether the Claude token works (one tiny request with the scout model), whether
  the Gemini key and model are valid, whether the Telegram bot token works (and a
  chat ID is set), and whether Edge TTS is reachable.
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
| New episode (`/new`) | Start an episode: topic, length, research depth, language (German or English), extra wishes, and optional additions to prompt blocks or extra skills for this episode only. |
| Episode | See live progress per stage, the research plan and how each paper was read. Play the episode with a chapter list and download the MP3. Read the script, research notes and sources. See the **Claude usage** (total tokens: input, output, cache reads and writes, plus the API-equivalent cost, and every call with model, turns and tokens) and the **process log** ("Ablauf": every stage, Claude call, download, retry and error with timestamps). See the research details: candidates, selection and which full texts were downloaded. Cancel, resume after an error, re-generate from a stage, or delete. |
| More (`/more`) | Turn push notifications on or off, see and remove registered devices, install the app, and reach prompts, skills, connections and settings. |
| Prompts | Edit the prompt blocks with preview and syntax check, and reset them to the default. |
| Skills | Choose which skills each stage uses. View the bundled skills; editing one creates your own copy, which you can reset later. Create new skills or import a `.zip`. |

**Job handling:**
- One job runs at a time; further jobs wait in a queue.
- After a restart, an interrupted job continues from its last finished step.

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
- Telegram: only chats listed in `TELEGRAM_ALLOWED_CHAT_IDS` are served. The bot
  token is removed from Claude's environment like every other secret.

## Phone app (PWA)

The web UI is an installable web app and the main way to use Paper Podcast. On a
phone it shows a tab bar at the bottom (Episoden · Neu · Reihen · Mehr).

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
You get one when Claude has questions about an episode, when an episode is
finished, when a job fails, and when a series plan is ready. Tapping it opens the
matching page. The VAPID key is generated once on first start and stored with the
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

## Telegram bot

The bot is optional; it can do everything the web app can do to generate
episodes, but the web app is the main channel.

**Setup:**
1. Create a bot with [@BotFather](https://t.me/BotFather) and put its token into
   the setup dialog or under **Einstellungen**.
2. Leave the chat IDs empty. The bot starts immediately, without a restart.
3. Write anything to your bot. It replies with your chat ID.
4. Enter that ID under **Einstellungen → Telegram → Erlaubte Chat-IDs**. From then on
   the bot ignores every other chat.

The bot uses long polling, so it needs no inbound port or webhook.

The bot can do everything the web UI can do to make episodes and series.

| Command | What it does |
|---|---|
| any text, or `/neu <Thema>` | Starts a new episode. Buttons for length, research depth, handout, clarifying questions, sources, language and voice, then **▶ Starten**. **⚙️ Mehr Optionen** adds prior knowledge (Vorwissen), extra wishes, changing the topic, the series the episode joins (or a new one), the episode it builds on, prompt additions for this episode, and extra skills. If Claude has questions, the bot asks them one at a time. |
| `/aktuell` | Live status of running or waiting jobs, including series plannings. While something is running, you get a **▶ Senden** button for the newest episode instead of the whole episode again. |
| `/liste` | The last 10 episodes; tap a number to receive one. Episodes that did not finish come with a **🔁** resume button and **🗑** to delete them. (`/folge <Nr>` still works.) |
| `/reihen` | All series. Open one to see its parts and the planned parts, then create one planned part or all of them, remove planned parts, add your own episode as the next part, change the plan in your own words, let Claude plan the continuation, edit the title and common thread, or dissolve the series. |
| `/planen <Ziel>` | Let Claude plan a new series: number of new parts (or Claude decides), title, and the options for its episodes (length, research depth, language, prior knowledge, handout, sources, voice). The bot follows the planning and sends the plan when it is done. |
| `/status` | The queue. |
| `/abbrechen` | Cancel the running job, after a confirmation. |

When the bot asks for text (wishes, a prompt addition, a title, a plan change …),
just send it as a message; **↩ Zurück** or **✖ Abbrechen** withdraws the question.
Send `-` to clear a value.

**While an episode runs:**
- The bot edits one status message as the stages advance, e.g.
  ✓ Recherche · ▶ **Skript** · Sprache · Audio. For a part of a series it also shows
  which part it is.
- The message has an **✖ Abbrechen** button, which asks for confirmation first.
- When the episode is done, the MP3 arrives as an audio message with title and
  summary, followed by chapters and sources. That message has four buttons:
  - **💡 Folgeideen:** Claude's follow-up suggestions. Tapping one opens a new episode
    with the same options that builds on this one and continues its series; you can
    change everything before the start. Or give your own topic.
  - **📚 Reihe:** add the episode to a series, start a new series with it, move it
    earlier or later, or take it out.
  - **🔄 Neu erzeugen:** re-run from a chosen step (e.g. "ab Skript" writes the
    dialogue again without new research).
  - **🗑 Löschen**, after a confirmation.
- If a job fails, the message names the step that failed and shows a **🔁 Fortsetzen** button, which resumes at that step, and **🔄 Ab Schritt …**.

**Episodes started from the web UI** are announced and delivered the same way
unless `TELEGRAM_NOTIFY_ALL=false`.

**Size limit:** Telegram bots can upload at most 50 MB, which is well above a
25-minute episode. For larger files, point `TELEGRAM_API_BASE_URL` at a
self-hosted Bot API server.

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

**Clarifying questions.** Before the research starts, the main model looks at the
topic (with up to 3 quick web searches) and decides whether it is clear. If it is not
(an ambiguous name, a very broad topic, several candidate core papers, unclear
audience), it asks **up to 10 questions**, each with 2–5 premade answers and, where it
makes sense, a free-text answer. The episode then pauses with status **Rückfragen**:
- **Web UI:** the episode page shows the questions as a form. "Ohne Antworten weiter"
  lets Claude decide on its own.
- **Telegram:** the bot asks the questions one at a time with answer buttons; type a
  message to answer in your own words. "Überspringen" leaves a question to Claude.
- **CLI (`new`, `resume`):** the questions are asked in the terminal.

The answers go into every later Claude call (scouts, selection, reading, script) and
are shown on the episode page. A clear topic gets no questions. Switch this off per
episode with "Rückfragen erlauben" (web), the ❓ button (Telegram) or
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
