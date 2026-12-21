"""Thin wrapper around the Claude Agent SDK.

Every call runs Claude Code headless in a job directory with an explicit tool
allowlist and structured (JSON schema) output. The ``ClaudeRunner`` protocol lets
tests substitute a fake.
"""

from __future__ import annotations

import asyncio
import logging
import os
import inspect
import re
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from app.config import SECRET_ENV_VARS
from app.errors import PodcastError

log = logging.getLogger(__name__)


class ClaudeError(PodcastError):
    def __init__(self, message: str, details: str = "", transient: bool = False):
        super().__init__(message, details)
        self.cause = message  # the reason without the name of the call (to group equal failures)
        self.transient = transient  # worth retrying after a pause

    def for_call(self, label: str, attempts: int = 1) -> "ClaudeError":
        """Name the failed call and say that it was already retried."""
        message = f"{label}: {self.cause}" if label else self.cause
        if attempts > 1:
            message += f" (Automatisch {attempts}-mal versucht.)"
        self.message = message
        self.args = (message,)
        return self


# (regex over the raw error and Claude's stderr, summary shown to the user, transient?)
CAUSES = (
    (r"invalid api key|invalid bearer|authentication|unauthorized|\b401\b|oauth token|not logged in|/login"
     r"|token (has )?expired",
     "Claude konnte sich nicht anmelden: Der Claude-Token ist ungültig oder abgelaufen. Erzeuge auf deinem Rechner "
     "mit `claude setup-token` einen neuen und trag ihn unter Einstellungen → Claude ein.", False),
    (r"usage limit|quota",
     "Das Claude-Nutzungslimit deines Abos ist erreicht.{reset} Danach mit „Fortsetzen“ weitermachen; fertige "
     "Schritte bleiben erhalten.", False),
    (r"rate.?limit|\b429\b|too many requests",
     "Claude hat zu viele Anfragen kurz hintereinander abgelehnt (Ratenlimit). In ein paar Minuten mit „Fortsetzen“ "
     "weitermachen. Passiert das öfter, unter Einstellungen → Claude weniger parallele Aufrufe einstellen.", True),
    (r"overloaded|\b529\b|internal server error|\b50[023]\b",
     "Die Claude-Server sind gerade überlastet oder gestört (das liegt bei Anthropic, nicht an deinem Server). "
     "In einigen Minuten mit „Fortsetzen“ erneut versuchen; status.anthropic.com zeigt Störungen.", True),
    (r"enotfound|econnrefused|econnreset|etimedout|getaddrinfo|network error|connection error|unable to connect"
     r"|fetch failed",
     "Dein Server erreicht Claude nicht (Netzwerkproblem: Verbindung abgelehnt, abgebrochen oder DNS-Fehler). Prüfe "
     "die Internetverbindung und DNS des Servers bzw. des Docker-Netzwerks, dann „Fortsetzen“.", True),
    (r"exit code:? ?(-9|137)\b|sigkill|out of memory|enomem|heap out of memory|\bkilled\b",
     "Claude Code wurde vom System beendet, vermutlich weil der Arbeitsspeicher nicht reichte. Unter Einstellungen → "
     "Claude weniger parallele Aufrufe einstellen (bei 4 GB RAM höchstens 3) oder dem Server mehr RAM geben, dann "
     "„Fortsetzen“.", True),
    (r"model not found|invalid model|not_found_error",
     "Das eingestellte Claude-Modell gibt es nicht oder dein Abo hat keinen Zugriff darauf. Prüfe die Modellnamen "
     "unter Einstellungen → Claude (z.B. haiku, sonnet, opus).", False),
    (r"error_max_turns|max_turns|maximum number of turns",
     "Claude hat das Rundenlimit erreicht, bevor die Antwort fertig war (zu viele Such- oder Leseschritte). Mit "
     "„Fortsetzen“ erneut versuchen; passiert das wieder, unter Einstellungen → Claude mehr Runden erlauben.", False),
    (r"clinotfound|claude code not found",
     "Claude Code wurde im Container nicht gefunden. Das Image ist vermutlich beschädigt – bitte neu ziehen "
     "(`docker compose pull && docker compose up -d`).", False),
)

# What an unrecognized failure looks like, in words (first match wins).
RAW_REASONS = (
    (r"subtype=error_during_execution", "Claude Code ist während der Arbeit abgestürzt"),
    (r"subtype=error_max_budget", "Claude Code hat sein Kostenlimit erreicht"),
    (r"exit code:? ?(-?\d+)", "Claude Code wurde unerwartet beendet (Exit-Code {0})"),
    (r"without a result message", "Claude Code hat sich ohne Ergebnis beendet"),
    (r"timeout|timed out", "Claude Code hat zu lange nicht geantwortet"),
)


def _reset_time(text: str) -> str:
    """' Wieder verfügbar ab 15:00 Uhr.' from 'usage limit reached|<epoch>', else ''."""
    match = re.search(r"limit reached\|(\d{10})", text)
    if not match:
        return ""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        when = datetime.fromtimestamp(int(match.group(1)), ZoneInfo(os.environ.get("TZ") or "Europe/Berlin"))
    except (ValueError, KeyError, OSError):
        return ""
    return f" Wieder verfügbar ab {when:%H:%M} Uhr ({when:%d.%m.})."


def _unknown(raw: str, haystack: str) -> str:
    for pattern, text in RAW_REASONS:
        match = re.search(pattern, haystack)
        if match:
            reason = text.format(*match.groups())
            break
    else:
        first = next((line.strip() for line in raw.splitlines() if line.strip()), "unbekannter Fehler")
        reason = f"Claude Code meldet „{first[:200]}“"
    return (f"{reason}. Das ist meist ein einmaliger Aussetzer: mit „Fortsetzen“ erneut versuchen. Tritt es "
            "wiederholt auf, stehen die Einzelheiten unter „Technische Details“.")


def claude_error(raw: str, stderr: list[str] | None = None) -> ClaudeError:
    """Turn a raw Claude failure into a ClaudeError with a clear summary."""
    tail = "\n".join(stderr or [])[-3000:]
    haystack = f"{raw}\n{tail}".lower()
    found = next(((text, retry) for pattern, text, retry in CAUSES if re.search(pattern, haystack)), None)
    if found:
        summary, transient = found[0].replace("{reset}", _reset_time(haystack)), found[1]
    else:  # unknown crashes are usually one-offs: worth one more try
        summary, transient = _unknown(raw, haystack), True
    details = raw + (f"\n\nClaude Code output (last lines):\n{tail}" if tail.strip() else "")
    return ClaudeError(summary, details, transient)


def explain(error: str) -> str:
    """Short summary for a raw Claude error (used for checks and messages)."""
    return claude_error(error).message


def claude_auth_configured() -> bool:
    """True if Claude Code has credentials: a token in the environment or a login in its config dir."""
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY"):
        return True
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    return (config_dir / ".credentials.json").exists()


class ToolError(Exception):
    """Raised by a custom tool handler; the message goes back to Claude as a tool error."""


TOOL_SERVER = "podcast"  # custom tools appear to Claude as mcp__podcast__<name>


@dataclass
class ToolSpec:
    """A custom tool Claude may call during one ``ClaudeCall`` (served in-process over MCP)."""

    name: str  # e.g. "search_tags"
    description: str
    input_schema: dict  # JSON schema of the arguments (type: object)
    handler: Callable[[dict], Awaitable[str] | str]  # returns the text Claude sees


async def run_tool(spec: ToolSpec, args: dict) -> str:
    """Call a handler (sync or async); ToolError and other exceptions propagate."""
    result = spec.handler(args or {})
    if inspect.isawaitable(result):
        result = await result
    return str(result)


@dataclass
class ClaudeCall:
    prompt: str
    cwd: Path
    tools: list[str]
    skills: list[str] = field(default_factory=list)
    system_append: str = ""
    output_schema: dict | None = None
    max_turns: int | None = None
    model: str | None = None
    resume: str | None = None  # session id to continue
    label: str = ""  # names the call in error messages, e.g. "Scout „Kritik“" or "Skript"
    retry: bool = True  # retry transient failures after a pause (off for quick checks)
    custom_tools: list[ToolSpec] = field(default_factory=list)  # served as mcp__podcast__<name>
    # Gets a short German line for what Claude does right now (sync or async). Errors in it are ignored.
    on_activity: Callable[[str], Awaitable[None] | None] | None = None


@dataclass
class ClaudeResult:
    structured: Any
    text: str
    session_id: str
    cost_usd: float | None
    num_turns: int
    skills_used: list[str]
    tools_used: list[str] = field(default_factory=list)  # custom tool names, in order of first use
    # Token usage summed over all turns and models: input, output, cache_read, cache_write.
    tokens: dict[str, int] = field(default_factory=dict)


class ClaudeRunner(Protocol):
    async def run(self, call: ClaudeCall) -> ClaudeResult: ...


def _quote(text: Any, limit: int = 70) -> str:
    text = " ".join(str(text or "").split())
    return f"„{text[:limit].rstrip()}{'…' if len(text) > limit else ''}“"


def _relative(path: str, cwd: Path) -> str:
    try:
        return str(Path(path).relative_to(cwd))
    except ValueError:
        return path


def _graph_activity(name: str, args: dict) -> str:
    """A line for one of the graph tools (``graph_*``, tags, links); Claude calls them with ``node_id`` etc."""
    query = args.get("query") or args.get("tag") or args.get("name") or ""
    lines = {
        "graph_search": f"sucht im Graphen nach {_quote(query)}" if query else "durchsucht den Graphen",
        "graph_node": "schaut im Graphen einen Knoten an",
        "graph_neighbors": "schaut im Graphen nach den Nachbarn eines Knotens",
        "graph_research": "liest die Recherche einer früheren Folge",
        "list_tags": "schaut sich die Tags an",
        "create_tag": f"legt den Tag {_quote(args.get('name'))} an",
        "tag_node": f"vergibt Tags {_quote(', '.join(map(str, args.get('tags') or [])))}"
        if args.get("tags") else "vergibt Tags",
        "untag_node": "entfernt Tags",
        "rename_tag": f"benennt den Tag {_quote(args.get('name'))} um",
        "set_tag_parent": f"ordnet den Tag {_quote(args.get('name'))} ein",
        "describe_tag": f"beschreibt den Tag {_quote(args.get('name'))}",
        "merge_tags": "führt Tags zusammen",
        "link_nodes": "verknüpft die Folge mit einem verwandten Knoten",
        "unlink_nodes": "löst eine Verknüpfung",
    }
    return lines.get(name, f"nutzt das Werkzeug {name}")


def describe_tool(name: str, args: dict | None, cwd: Path | None = None) -> str:
    """A short German line for one tool use of Claude, e.g. „sucht im Web: „…““."""
    args = args if isinstance(args, dict) else {}
    prefix = f"mcp__{TOOL_SERVER}__"
    if name.startswith(prefix):
        return _graph_activity(name[len(prefix):], args)
    if name == "WebSearch":
        return f"sucht im Web: {_quote(args.get('query'))}"
    if name == "WebFetch":
        url = str(args.get("url", ""))
        host = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
        return f"öffnet {host or 'eine Webseite'}"
    if name == "Read":
        path = _relative(str(args.get("file_path", "")), cwd) if cwd else str(args.get("file_path", ""))
        offset = args.get("offset")
        return f"liest {path or 'eine Datei'}" + (f" (ab Zeile {offset})" if offset else "")
    if name in ("Grep", "Glob"):
        return f"durchsucht {_quote(args.get('pattern'))}"
    if name == "Skill":
        return f"nutzt Skill {args.get('skill', '')}".strip()
    if name in ("Write", "Edit"):
        return "schreibt eine Datei"
    if name == "Bash":
        return "führt einen Befehl aus"
    if name == "StructuredOutput":
        return "schreibt die Antwort"
    return f"nutzt {name}"


async def emit_activity(callback: Callable[[str], Awaitable[None] | None] | None, text: str) -> None:
    """Call an activity callback (sync or async); whatever it raises must never break a Claude call."""
    if callback is None:
        return
    try:
        maybe = callback(text)
        if inspect.isawaitable(maybe):
            await maybe
    except Exception:
        log.warning("activity callback failed", exc_info=True)


def scrubbed_env() -> dict[str, str]:
    """Blank out app secrets so the Claude subprocess never sees them."""
    return {name: "" for name in SECRET_ENV_VARS if name in os.environ}


def build_sdk_tools(specs: list[ToolSpec]) -> list:
    """ToolSpecs as SDK MCP tools. A failing handler (ToolError or any exception) becomes a tool
    result with ``is_error`` so Claude can react; it never crashes the call."""
    from claude_agent_sdk import tool

    def wrap(spec: ToolSpec):
        async def handler(args: dict) -> dict:
            try:
                text = await run_tool(spec, args)
                return {"content": [{"type": "text", "text": text}]}
            except ToolError as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "is_error": True}
            except Exception as exc:  # a bug in a handler must not end the Claude call
                log.exception("custom tool %s failed", spec.name)
                return {"content": [{"type": "text", "text": f"Tool failed: {type(exc).__name__}: {exc}"}],
                        "is_error": True}

        return tool(spec.name, spec.description, spec.input_schema)(handler)

    return [wrap(spec) for spec in specs]


_slots: dict[tuple[int, int], asyncio.Semaphore] = {}


def _shared_slots(limit: int) -> asyncio.Semaphore:
    """One semaphore per event loop and limit, shared by every runner with that limit.

    The worker runs two lanes at once (episodes and plans; quick expansions), each spawning Claude Code
    processes of ~300–500 MB. The setting ``claude_max_parallel`` caps them all together, not per job.
    """
    key = (id(asyncio.get_running_loop()), limit)
    if key not in _slots:
        _slots[key] = asyncio.Semaphore(limit)
    return _slots[key]


class AgentSDKRunner:
    # Pauses before retrying a transient failure (rate limit, overload, network, crash).
    RETRY_DELAYS = (30, 90)

    def __init__(self, max_parallel: int | None = None):
        # At most this many calls run at once across all runners with the same limit (None: no limit).
        self.max_parallel = max(1, max_parallel) if max_parallel else None

    async def _run_limited(self, call: ClaudeCall) -> ClaudeResult:
        if self.max_parallel is None:
            return await self._run_once(call)
        async with _shared_slots(self.max_parallel):  # held while Claude Code runs, not during retry pauses
            return await self._run_once(call)

    async def run(self, call: ClaudeCall) -> ClaudeResult:
        notes = []
        for attempt in range(len(self.RETRY_DELAYS) + 1):
            try:
                return await self._run_limited(call)
            except ClaudeError as exc:
                if not (exc.transient and call.retry) or attempt == len(self.RETRY_DELAYS):
                    if notes:
                        exc.details = "\n\n".join([*notes, exc.details])
                    raise exc.for_call(call.label, attempt + 1) from exc.__cause__
                delay = self.RETRY_DELAYS[attempt]
                notes.append(f"Attempt {attempt + 1} failed ({exc.message}), retried after {delay}s:\n{exc.details}")
                log.warning("Claude call failed (%s), retrying in %ss", exc.message, delay)
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _run_once(self, call: ClaudeCall) -> ClaudeResult:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            ResultMessage,
            ToolUseBlock,
            query,
        )

        stderr_lines: deque[str] = deque(maxlen=40)

        def on_stderr(line: str) -> None:
            log.debug("claude: %s", line)
            stderr_lines.append(line.rstrip())

        tools = list(call.tools)
        if call.skills and "Skill" not in tools:
            tools.append("Skill")
        # Custom tools (see claude_agent_sdk.create_sdk_mcp_server): ``tools=`` only selects the *built-in*
        # tools, it does not hide MCP tools, so the in-process "podcast" server is offered next to them
        # (``tools=[]`` plus an MCP server works). Under permission_mode="dontAsk" anything not listed in
        # ``allowed_tools`` is denied, so each tool is allowed by its full name mcp__podcast__<name>.
        mcp_servers = {}
        allowed = [t for t in tools if t != "Skill"]
        if call.custom_tools:
            from claude_agent_sdk import create_sdk_mcp_server

            mcp_servers[TOOL_SERVER] = create_sdk_mcp_server(TOOL_SERVER, tools=build_sdk_tools(call.custom_tools))
            allowed += [f"mcp__{TOOL_SERVER}__{t.name}" for t in call.custom_tools]
        options = ClaudeAgentOptions(
            cwd=str(call.cwd),
            tools=tools,
            allowed_tools=allowed,
            mcp_servers=mcp_servers,
            skills=call.skills or [],
            setting_sources=["project"],
            permission_mode="dontAsk",
            system_prompt={"type": "preset", "preset": "claude_code", "append": call.system_append},
            output_format=call.output_schema,
            max_turns=call.max_turns,
            model=call.model,
            resume=call.resume,
            env=scrubbed_env(),
            stderr=on_stderr,
        )

        result: ResultMessage | None = None
        skills_used: list[str] = []
        tools_used: list[str] = []
        prefix = f"mcp__{TOOL_SERVER}__"
        turn = 0
        await emit_activity(call.on_activity, "Claude denkt nach …")
        try:
            async for message in query(prompt=call.prompt, options=options):
                if isinstance(message, AssistantMessage):
                    turn += 1
                    uses = [b for b in message.content if isinstance(b, ToolUseBlock)]
                    for block in uses or [None]:
                        line = describe_tool(block.name, block.input, call.cwd) if block else "denkt nach …"
                        await emit_activity(call.on_activity, f"Runde {turn}: {line}")
                    for block in message.content:
                        if isinstance(block, ToolUseBlock):
                            log.info("claude tool: %s %s", block.name, _short(block.input))
                            skill = str(block.input.get("skill", "")) if block.name == "Skill" else ""
                            if skill and skill not in skills_used:
                                skills_used.append(skill)
                            if block.name.startswith(prefix) and block.name[len(prefix):] not in tools_used:
                                tools_used.append(block.name[len(prefix):])
                elif isinstance(message, ResultMessage):
                    result = message
        except ClaudeError:
            raise
        except Exception as exc:  # CLI crashed, could not start, auth failed before the first turn …
            raise claude_error(f"{type(exc).__name__}: {exc}", list(stderr_lines)) from exc

        if result is None:
            raise claude_error("Claude Code ended without a result message", list(stderr_lines))
        if result.is_error:
            raise claude_error(
                f"Claude failed: subtype={result.subtype}, stop={result.terminal_reason}, "
                f"api_status={result.api_error_status}, errors={result.errors or result.result}",
                list(stderr_lines),
            )
        if call.output_schema and result.structured_output is None:
            raise ClaudeError(
                "Claude hat geantwortet, aber nicht im verlangten JSON-Format, sodass der Server die Antwort nicht "
                "auswerten kann. Mit „Fortsetzen“ erneut versuchen.",
                f"result text: {(result.result or '')[:2000]}", transient=True)
        return ClaudeResult(
            structured=result.structured_output,
            text=result.result or "",
            session_id=result.session_id,
            cost_usd=result.total_cost_usd,
            num_turns=result.num_turns,
            skills_used=skills_used,
            tools_used=tools_used,
            tokens=token_usage(result.model_usage, result.usage),
        )


TOKEN_KEYS = {
    "input": ("inputTokens", "input_tokens"),
    "output": ("outputTokens", "output_tokens"),
    "cache_read": ("cacheReadInputTokens", "cache_read_input_tokens"),
    "cache_write": ("cacheCreationInputTokens", "cache_creation_input_tokens"),
}


def token_usage(model_usage: dict | None, usage: dict | None) -> dict[str, int]:
    """Tokens of one Claude Code run. ``model_usage`` (per model, camelCase) also counts
    helper models, so it wins over the plain ``usage`` dict when present."""
    if model_usage:
        rows = list(model_usage.values())
        index = 0
    elif usage:
        rows = [usage]
        index = 1
    else:
        return {}
    totals = {key: 0 for key in TOKEN_KEYS}
    for row in rows:
        for key, names in TOKEN_KEYS.items():
            value = row.get(names[index]) if isinstance(row, dict) else None
            if isinstance(value, (int, float)):
                totals[key] += int(value)
    return totals


def _short(value: Any, limit: int = 160) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"
