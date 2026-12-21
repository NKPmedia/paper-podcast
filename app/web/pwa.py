"""The installable web app: manifest, icons and the service worker.

Everything here is public (browsers fetch the manifest and icons without cookies) and
holds nothing secret: the podcast name and an icon made from the uploaded cover, or a
drawn microphone when there is none.
"""

from __future__ import annotations

import hashlib
import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw
from starlette.staticfiles import StaticFiles

ICONS = {  # name -> (size, kind)
    "icon-192": (192, "any"),
    "icon-512": (512, "any"),
    "maskable-512": (512, "maskable"),
    "apple-touch-icon": (180, "apple"),
    "badge-96": (96, "badge"),
}
THEME = "#2f6db5"
BACKGROUND = "#f6f5f2"


def _microphone(size: int, color: str, background: str | None) -> Image.Image:
    """The default icon: a simple microphone, drawn at 4x and scaled down for smooth edges."""
    big = size * 4
    image = Image.new("RGBA", (big, big), background or (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    u = big / 100
    width = max(1, round(6 * u))
    draw.rounded_rectangle((38 * u, 16 * u, 62 * u, 58 * u), radius=12 * u, fill=color)
    draw.arc((27 * u, 30 * u, 73 * u, 70 * u), start=0, end=180, fill=color, width=width)
    draw.line((50 * u, 70 * u, 50 * u, 80 * u), fill=color, width=width)
    draw.rounded_rectangle((36 * u, 78 * u, 64 * u, 84 * u), radius=3 * u, fill=color)
    return image.resize((size, size), Image.LANCZOS)


@lru_cache(maxsize=16)
def _render(name: str, cover_key: str, cover_path: str) -> bytes:
    size, kind = ICONS[name]
    if kind == "badge":  # Android shows only the alpha channel of the small status bar icon
        image = _microphone(size, "white", None)
    elif cover_key:
        cover = Image.open(cover_path).convert("RGB")
        if kind == "maskable":  # keep the cover inside the safe zone (the inner 80 %)
            inner = round(size * 0.8)
            image = Image.new("RGB", (size, size), cover.resize((1, 1)).getpixel((0, 0)))
            image.paste(cover.resize((inner, inner), Image.LANCZOS), ((size - inner) // 2,) * 2)
        else:
            image = cover.resize((size, size), Image.LANCZOS)
    else:
        image = _microphone(size, "white", THEME)
        if kind == "maskable":
            inner = _microphone(round(size * 0.8), "white", THEME)
            image = Image.new("RGBA", (size, size), THEME)
            image.paste(inner, ((size - inner.width) // 2,) * 2)
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def cover_key(cover: Path) -> str:
    try:
        stat = cover.stat()
    except OSError:
        return ""
    return f"{stat.st_mtime_ns}-{stat.st_size}"


def icon_png(name: str, cover: Path) -> bytes:
    return _render(name, cover_key(cover), str(cover))


def manifest(settings, cover: Path) -> dict:
    version = cover_key(cover) or "default"
    name = settings.podcast_name or "Paper Podcast"

    def icon(icon_name: str, purpose: str = "any") -> dict:
        size = ICONS[icon_name][0]
        return {"src": f"/icons/{icon_name}.png?v={version}", "sizes": f"{size}x{size}", "type": "image/png",
                "purpose": purpose}

    return {
        "id": "/",
        "name": name,
        "short_name": name if len(name) <= 14 else name[:13].rstrip() + "…",
        "description": "Podcast-Folgen zu Papern und Forschungsthemen – recherchiert von Claude.",
        "lang": "de",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": BACKGROUND,
        "theme_color": THEME,
        "categories": ["education", "news", "podcasts"],
        "icons": [icon("icon-192"), icon("icon-512"), icon("maskable-512", "maskable")],
        "shortcuts": [
            {"name": "Neue Episode", "url": "/new", "icons": [icon("icon-192")]},
            {"name": "Graph", "url": "/graph", "icons": [icon("icon-192")]},
        ],
        # Android: "share" a link or text from another app to start an episode about it.
        "share_target": {"action": "/share", "method": "GET",
                         "params": {"title": "title", "text": "text", "url": "url"}},
    }


@lru_cache(maxsize=1)
def _static_version(static_dir: str, stamp: tuple) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in Path(static_dir).rglob("*") if p.is_file()):
        digest.update(path.name.encode() + path.read_bytes())
    return digest.hexdigest()[:12]


def static_version(static_dir: Path) -> str:
    """Changes whenever a static file changes, so the service worker refreshes its cache."""
    stamp = tuple((p.name, p.stat().st_mtime_ns) for p in sorted(static_dir.rglob("*")) if p.is_file())
    return _static_version(str(static_dir), stamp)


def asset_url(static_dir: Path, path: str) -> str:
    """URL of a static file with the current version, so a browser never keeps an old copy after an update."""
    return f"/static/{path}?v={static_version(static_dir)}"


class AssetFiles(StaticFiles):
    """Static files with explicit caching: a versioned URL (?v=…) never changes, anything else is revalidated.

    Without a Cache-Control header browsers guess a lifetime from Last-Modified and may keep an old
    style.css for days after an update (and the service worker would copy it into its new cache).
    """

    def file_response(self, full_path, stat_result, scope, status_code: int = 200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        versioned = b"v=" in scope.get("query_string", b"")
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if versioned else "no-cache"
        return response


def service_worker(static_dir: Path) -> str:
    source = (static_dir / "sw.js").read_text(encoding="utf-8")
    return source.replace("__VERSION__", static_version(static_dir))


def share_topic(title: str, text: str, url: str) -> str:
    """Turn what another app shared into an episode topic (links often come twice: in text and url)."""
    parts: list[str] = []
    for part in (title, text, url):
        part = " ".join((part or "").split())
        if part and not any(part in p for p in parts):
            parts = [p for p in parts if p not in part] + [part]
    return "\n".join(parts)[:2000]
