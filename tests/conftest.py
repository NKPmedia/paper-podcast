from __future__ import annotations

import inspect
import subprocess
from pathlib import Path

import pytest

from app.claude import ClaudeCall, ClaudeResult, run_tool
from app.config import Settings
from app.models import Script
from app.tts import Clip


def make_script(words_per_line: int = 12, chapters: int = 3, lines: int = 4) -> dict:
    return {
        "title": "Testepisode",
        "summary": "Eine kurze Testepisode.",
        "chapters": [
            {
                "title": f"Kapitel {c + 1}",
                "lines": [
                    {"speaker": "host" if i % 2 == 0 else "expert", "text": " ".join(["Wort"] * words_per_line)}
                    for i in range(lines)
                ],
            }
            for c in range(chapters)
        ],
    }


RESEARCH = {
    "title_suggestion": "Testthema",
    "notes": "## Kernaussagen\n- Ergebnis A [Muster 2024, papers/arxiv_2401.00001.md:5-9]",
    "podcast_material": "- Analogie: wie ein Staffellauf [Muster 2024, papers/arxiv_2401.00001.md:12-14]",
    "sources": [{"title": "Ein Paper", "authors": "Muster", "year": "2024", "url": "https://example.org"}],
}


SCOUT = {
    "candidates": [
        {"title": "Ein Paper", "authors": "Muster", "year": "2024", "arxiv_id": "2401.00001v2",
         "score": 9, "reason": "Kernarbeit", "quote": "We show A."},
        {"title": "Kritik am Paper", "doi": "10.1000/xyz", "url": "https://example.org/kritik",
         "score": 5, "reason": "Kritik"},
    ]
}
SELECTION = {"focus": "Ergebnis A", "selected": [{"id": "arxiv:2401.00001", "reason": "Kern"}]}
PLAN = {
    "focus": "Ergebnis A und seine Grenzen",
    "key_questions": ["Was zeigt das Paper?", "Wie funktioniert die Methode?", "Wo sind die Grenzen?"],
    "tasks": [
        {"title": "Core work", "objective": "Find the core paper", "search_hints": "transformer", "avoid": ""},
        {"title": "Foundations", "objective": "Prior work", "search_hints": "attention", "avoid": "core"},
        {"title": "Critique", "objective": "Replications, limitations, opposing views", "search_hints": "critique",
         "avoid": ""},
    ],
}


HANDOUT = {
    "latex_body": "\\section{Die Kernidee}\nDie Kernidee in Kürze -- 50\\,\\% schneller.\n\n"
                  "\\plot{ergebnis}\n\n\\section{Formel}\n\\begin{equation}\n"
                  "\\mathrm{softmax}\\left(\\frac{QK^\\top}{\\sqrt{d}}\\right)V\n\\end{equation}\n"
                  "In Worten: ein gewichteter Mittelwert.\n\n\\section{Quellen}\n"
                  "\\begin{itemize}\\item Ein Paper (2024) \\url{https://example.org}\\end{itemize}\n",
    "plots": [
        {"name": "Ergebnis", "caption": "Ergebnis A (Muster 2024)",
         "code": "plt.bar(['Alt', 'Neu'], [3, 5], color=['#9AA0A6', '#2F6DB5'])\nplt.title('Neu ist besser')"},
        {"name": "zweite", "caption": "Schematisch", "code": "import os\nos.listdir('/')"},
    ],
}
PLOT_FIX = {"plots": [{"name": "zweite", "caption": "Schematisch",
                       "code": "import numpy as np\nx = np.linspace(0, 1, 20)\nplt.plot(x, x**2)"}]}


MEMORY = {
    "mini_summary": "Solid-state batteries: why lithium dendrites still limit them, per Muster 2024.",
    "reference_summary": "- Result A: 50 % faster charging [Muster 2024]\n- Analogy used: a relay race for ions",
    "key_concepts": ["solid electrolyte", "dendrites"],
    "follow_ups": [
        {"title": "Dendriten im Detail", "topic": "Wie entstehen Lithium-Dendriten in Festkörperbatterien?",
         "why": "Vertieft die größte Hürde aus dieser Folge."},
        {"title": "Natrium statt Lithium", "topic": "Natrium-Ionen-Batterien als günstige Alternative",
         "why": "Der Gegenentwurf zu dieser Folge."},
    ],
}


SERIES_PLAN = {
    "title": "Batterien von morgen",
    "arc": "Von den Grundlagen der Festkörperbatterie bis zu offenen Problemen.",
    "rationale": "Erst Grundlagen, dann Probleme, dann Alternativen.",
    "changes": "",
    "episodes": [
        {"title": "Wie Ionen wandern", "topic": "Grundlagen fester Elektrolyte (Muster 2024)",
         "goal": "Verstehen, warum feste Elektrolyte sicherer sind.", "covers": ["Ionenleitung", "Sicherheit"],
         "builds_on": [], "sources": ["Ein Paper"]},
        {"title": "Das Dendriten-Problem", "topic": "Lithium-Dendriten in Festkörperbatterien",
         "goal": "Verstehen, woran es noch hakt.", "covers": ["Dendriten"], "builds_on": [1, 7], "sources": []},
        {"title": "Natrium statt Lithium", "topic": "Natrium-Ionen-Batterien als Alternative",
         "goal": "Die Alternative einordnen.", "covers": ["Kosten"], "builds_on": [1], "sources": []},
    ],
}


def default_responses(script: dict | None = None) -> dict:
    return {
        "SeriesPlanResult": [SERIES_PLAN] * 3,
        "EpisodeMemory": [MEMORY] * 3,
        "ClarificationRequest": [{"needs_clarification": False, "reason": "Clear topic.", "questions": []}] * 5,
        "Handout": [HANDOUT],
        "PlotFixes": [PLOT_FIX],
        "ScoutResult": [SCOUT] * 10,
        "Selection": [SELECTION],
        "ResearchPlan": [PLAN] * 3,
        "ResearchResult": [RESEARCH],
        "Script": [script or make_script(words_per_line=4)],
    }


async def call_tool(call: ClaudeCall, name: str, /, **args) -> str:
    """Invoke a custom tool of a recorded ``ClaudeCall`` like Claude would; returns the text.

    A ``ToolError`` from the handler propagates (use ``pytest.raises(ToolError)``)."""
    spec = next((t for t in call.custom_tools if t.name == name), None)
    if spec is None:
        raise AssertionError(f"call has no custom tool {name!r}: {[t.name for t in call.custom_tools]}")
    called = call.__dict__.setdefault("tools_called", [])
    if name not in called:
        called.append(name)
    return await run_tool(spec, args)


class FakeClaude:
    """Answers by requested output schema (scouts run in parallel, so order varies).

    ``responses`` maps a schema title to a list of outputs consumed in order; an
    output may be a callable taking the ``ClaudeCall`` (sync or async). An async one can simulate Claude
    using ``call.custom_tools`` via ``call_tool``; the tools it called end up in ``tools_used``.
    """

    def __init__(self, responses: dict[str, list]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[ClaudeCall] = []

    def calls_for(self, schema: str) -> list[ClaudeCall]:
        return [c for c in self.calls if c.output_schema and c.output_schema["schema"]["title"] == schema]

    async def run(self, call: ClaudeCall) -> ClaudeResult:
        self.calls.append(call)
        output = self.responses[call.output_schema["schema"]["title"]].pop(0)
        if callable(output):
            output = output(call)
            if inspect.isawaitable(output):
                output = await output
        return ClaudeResult(
            structured=output,
            text="",
            session_id=f"session-{len(self.calls)}",
            cost_usd=0.01,
            num_turns=3,
            skills_used=list(call.skills[:1]),
            tools_used=list(getattr(call, "tools_called", [])),
            tokens={"input": 1000, "output": 200, "cache_read": 5000, "cache_write": 300},
        )


class FakeTTS:
    """Writes short sine tones (different pitch per speaker) with ffmpeg."""

    name = "fake"

    def __init__(self):
        self.calls = 0

    async def synthesize(self, script: Script, out_dir: Path) -> list[Clip]:
        self.calls += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        clips = []
        for ci, li, line in script.iter_lines():
            path = out_dir / f"c{ci:02d}_l{li:03d}.mp3"
            freq = 440 if line.speaker == "host" else 220
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                 f"sine=frequency={freq}:duration=0.4", "-c:a", "libmp3lame", str(path)],
                check=True,
            )
            clips.append(Clip(path=path, chapter=ci, speaker=line.speaker))
        return clips


@pytest.fixture
def settings(tmp_path) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / ".graph-v1").write_text("")  # the legacy wipe must never run in tests
    return Settings(data_dir=data_dir, words_per_minute=10)


ARXIV_HTML = """<html><head><title>x</title><script>var a=1;</script></head><body>
<nav>Navigation</nav>
<article class="ltx_document">
<h1 class="ltx_title">Ein Paper</h1>
<section><h2>1 Introduction</h2>
<p>We propose a method whose cost scales as <math alttext="O(n^{2})"><mi>O</mi></math> in the length.</p>
""" + "\n".join(f"<p>Paragraph {i}: " + "Result A holds across all settings. " * 12 + "</p>" for i in range(8)) + """
<table><tr><th>Model</th><th>BLEU</th></tr><tr><td>Ours</td><td>28.4</td></tr></table>
</section>
<section class="ltx_bibliography"><h2>References</h2><p>Very long reference list</p></section>
</article></body></html>"""


def mock_downloads(routes: dict | None = None) -> dict:
    """download_options for the pipeline context: an httpx client with canned responses."""
    import httpx

    routes = routes if routes is not None else {
        "https://arxiv.org/html/2401.00001": (200, "text/html; charset=utf-8", ARXIV_HTML.encode()),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        status, ctype, body = routes.get(str(request.url), (404, "text/plain", b"not found"))
        headers = {"content-type": ctype}
        if status in (301, 302):
            headers["location"] = body.decode()
            body = b""
        return httpx.Response(status, headers=headers, content=body)

    return {"client": httpx.AsyncClient(transport=httpx.MockTransport(handler)), "check_urls": False}
