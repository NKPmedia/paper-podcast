"""Text-to-speech providers.

A provider turns a validated ``Script`` into audio clips. Each clip belongs to a
chapter; the audio stage stitches them together in order. Providers may produce one
clip per line (Edge) or per chapter chunk (multi-speaker engines such as Gemini).
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import logging

from app.config import Settings
from app.models import Script


log = logging.getLogger(__name__)


@dataclass
class Clip:
    path: Path
    chapter: int
    speaker: str | None = None  # None for multi-speaker clips


# Gets a short German line about the progress ("Zeile 45 von 210", "Kapitel 3 von 8"); sync or async.
TTSProgress = Callable[[str], Awaitable[None] | None]


class TTSProvider(Protocol):
    name: str

    async def synthesize(self, script: Script, out_dir: Path, progress: TTSProgress | None = None) -> list[Clip]: ...


async def emit(progress: TTSProgress | None, text: str) -> None:
    """Report progress; a failing callback never breaks the speech output."""
    if progress is None:
        return
    try:
        maybe = progress(text)
        if inspect.isawaitable(maybe):
            await maybe
    except Exception:
        log.warning("TTS progress callback failed", exc_info=True)


async def synthesize(provider: TTSProvider, script: Script, out_dir: Path,
                     progress: TTSProgress | None = None) -> list[Clip]:
    """Run a provider; ones written before the progress callback existed are called without it."""
    if progress is not None and "progress" in inspect.signature(provider.synthesize).parameters:
        return await provider.synthesize(script, out_dir, progress=progress)
    return await provider.synthesize(script, out_dir)


TTS_LABELS = {"edge": "Edge", "gemini": "Gemini"}


def resolve_tts(settings: Settings, choice: str = "") -> str:
    """The engine an episode starts with: its own choice, else the settings default."""
    choice = choice or settings.tts_provider
    if choice == "auto":
        choice = "gemini" if settings.gemini_api_key else "edge"
    return choice if choice in TTS_LABELS else "edge"


def make_tts(settings: Settings, language: str = "de", choice: str = "") -> TTSProvider:
    """The chosen engine, with the other one as fallback when it fails.

    Edge falls back to Gemini (only with a Gemini key); Gemini falls back to Edge.
    Gemini chosen without a key starts with Edge right away.
    """
    from app.tts.edge import EdgeTTS

    edge = EdgeTTS(settings, language)
    if not settings.gemini_api_key:
        return edge
    from app.tts.gemini import FallbackTTS, GeminiTTS

    gemini = GeminiTTS(settings, language=language)
    if resolve_tts(settings, choice) == "gemini":
        return FallbackTTS(gemini, edge)
    return FallbackTTS(edge, gemini)
