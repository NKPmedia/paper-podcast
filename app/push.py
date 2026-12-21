"""Push notifications to the installed web app, without any third-party account.

Each browser that allows notifications gives us a *subscription*: an endpoint at its
vendor's push service (Google, Mozilla, Apple) and two keys to encrypt for it. We
identify this server to the push service with VAPID (RFC 8292, a JWT signed with a
P-256 key generated on first start) and encrypt every message for the device with
``aes128gcm`` (RFC 8291 on top of RFC 8188), so the push service cannot read it.

Subscriptions live in ``<data>/push_subscriptions.json``. A push service answering
404 or 410 means the subscription is gone (app uninstalled, permission revoked); it is
removed then.

``PushNotifier`` is a job listener: it announces clarifying questions, finished
episodes, finished plans and expansions (they open the graph at the new nodes), and failures.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

SUBSCRIPTIONS_FILE = "push_subscriptions.json"
MAX_SUBSCRIPTIONS = 50
MAX_BODY = 240  # characters of notification text; the encrypted payload must stay below ~4 KB
RECORD_SIZE = 4096
_lock = threading.Lock()


class PushError(ValueError):
    pass


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# --- keys and VAPID -------------------------------------------------------------------


def new_private_key() -> str:
    """A new VAPID key: the raw P-256 private value, base64url."""
    key = ec.generate_private_key(ec.SECP256R1())
    return b64u(key.private_numbers().private_value.to_bytes(32, "big"))


def _private_key(raw: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(b64u_decode(raw), "big"), ec.SECP256R1())


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def public_key(raw: str) -> str:
    """The application server key browsers need to subscribe (uncompressed point, base64url)."""
    return b64u(_point(_private_key(raw).public_key()))


def vapid_authorization(private_raw: str, endpoint: str, subject: str, now: float | None = None) -> str:
    url = urlparse(endpoint)
    claims = {"aud": f"{url.scheme}://{url.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject}
    signing_input = ".".join(b64u(json.dumps(part, separators=(",", ":")).encode())
                             for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    der = _private_key(private_raw).sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    token = f"{signing_input}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={token}, k={public_key(private_raw)}"


# --- encryption (RFC 8291) --------------------------------------------------------------


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: str, auth: str, *, salt: bytes | None = None,
            server_key: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """Encrypt ``payload`` for one subscription; returns the aes128gcm message body."""
    ua_public = b64u_decode(p256dh)
    auth_secret = b64u_decode(auth)
    if len(ua_public) != 65 or len(auth_secret) < 16:
        raise PushError("Ungültige Schlüssel im Abo")
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(server_key.public_key())
    shared = server_key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    record = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)  # 0x02: the last (and only) record
    return salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_public)]) + as_public + record


# --- subscriptions ----------------------------------------------------------------------


def subscription_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()[:12]


class SubscriptionStore:
    def __init__(self, path: Path):
        self.path = path

    def all(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save(self, data: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def add(self, subscription: dict, device: str = "") -> dict:
        endpoint = str(subscription.get("endpoint", ""))
        keys = subscription.get("keys") or {}
        url = urlparse(endpoint)
        if url.scheme != "https" or not url.hostname or len(endpoint) > 2000:
            raise PushError("Ungültiges Abo: Die Adresse des Push-Dienstes muss mit https:// beginnen.")
        p256dh, auth = str(keys.get("p256dh", "")), str(keys.get("auth", ""))
        try:
            if len(b64u_decode(p256dh)) != 65 or len(b64u_decode(auth)) < 16:
                raise ValueError
        except ValueError:
            raise PushError("Ungültiges Abo: Die Schlüssel fehlen oder sind beschädigt.") from None
        entry = {"id": subscription_id(endpoint), "endpoint": endpoint, "p256dh": p256dh, "auth": auth,
                 "device": " ".join(device.split())[:80] or url.hostname,
                 "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        with _lock:
            data = [s for s in self.all() if s["endpoint"] != endpoint]
            data.append(entry)
            self._save(data[-MAX_SUBSCRIPTIONS:])
        return entry

    def remove(self, endpoint_or_id: str) -> bool:
        with _lock:
            data = self.all()
            kept = [s for s in data if endpoint_or_id not in (s["endpoint"], s["id"])]
            if len(kept) != len(data):
                self._save(kept)
            return len(kept) != len(data)

    def get(self, endpoint: str) -> dict | None:
        return next((s for s in self.all() if s["endpoint"] == endpoint), None)


# --- sending ------------------------------------------------------------------------------


class PushService:
    def __init__(self, settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.subscriptions = SubscriptionStore(settings.data_dir / SUBSCRIPTIONS_FILE)
        self.transport = transport

    @property
    def public_key(self) -> str:
        return public_key(self.settings.vapid_private_key)

    @property
    def subject(self) -> str:
        """Who runs this server, for the push service (Apple insists on a valid one)."""
        base = self.settings.public_base_url.strip()
        if base.startswith("https://"):
            return base.rstrip("/")
        return "mailto:paper-podcast@example.com"

    async def send(self, message: dict, only: list[dict] | None = None) -> dict:
        """Send ``message`` (title, body, url, tag) to every device, or to ``only``. Returns counts."""
        message = {**message, "body": _clip(message.get("body", ""))}
        payload = json.dumps(message, ensure_ascii=False).encode()
        targets = self.subscriptions.all() if only is None else only
        result = {"sent": 0, "failed": 0, "removed": 0}
        if not targets:
            return result
        async with httpx.AsyncClient(timeout=15, transport=self.transport) as client:
            outcomes = await asyncio.gather(*(self._post(client, s, payload, message) for s in targets))
        for subscription, outcome in zip(targets, outcomes):
            result[outcome] += 1
            if outcome == "removed":
                self.subscriptions.remove(subscription["endpoint"])
        return result

    async def _post(self, client: httpx.AsyncClient, subscription: dict, payload: bytes, message: dict) -> str:
        endpoint = subscription["endpoint"]
        try:
            body = encrypt(payload, subscription["p256dh"], subscription["auth"])
            response = await client.post(endpoint, content=body, headers={
                "Authorization": vapid_authorization(self.settings.vapid_private_key, endpoint, self.subject),
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(message.get("ttl", 24 * 3600)),
                "Urgency": message.get("urgency", "normal"),
                **({"Topic": message["topic"]} if message.get("topic") else {}),
            })
        except (httpx.HTTPError, PushError, ValueError) as exc:
            log.warning("Push to %s failed: %s", urlparse(endpoint).hostname, exc)
            return "failed"
        if response.status_code in (404, 410):
            log.info("Push subscription at %s is gone; removing it", urlparse(endpoint).hostname)
            return "removed"
        if response.status_code >= 300:
            log.warning("Push to %s answered %s: %s", urlparse(endpoint).hostname, response.status_code,
                        response.text[:300])
            return "failed"
        return "sent"


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= MAX_BODY else text[:MAX_BODY - 1].rstrip() + "…"


# --- job events ---------------------------------------------------------------------------


class PushNotifier:
    """Tells every subscribed device when an episode needs answers, is done, or failed."""

    def __init__(self, push: PushService, service, background: bool = True):
        self.push = push
        self.service = service
        self.background = background
        self._tasks: set[asyncio.Task] = set()

    def message(self, job, event: str) -> dict | None:
        from app.errors import split_error
        from app.pipeline import clarify

        if job is None:
            return None
        title = job.display_title
        url = f"/episodes/{job.id}"
        job_dir = self.service.job_dir(job.id)
        if event == "waiting":
            count = len(clarify.pending_questions(job_dir))
            return {"title": f"❓ Rückfragen: {title}", "url": url, "tag": job.id, "urgency": "high",
                    "body": f"Claude hat {count} Frage(n), bevor die Recherche startet. Tippe, um zu antworten."}
        if event == "failed":
            return {"title": f"❌ Fehler: {title}", "url": url, "tag": job.id,
                    "body": split_error(job.error)[0] + " – Tippe, um fortzusetzen."}
        if event != "done":
            return None
        if job.kind in ("plan", "expand"):
            return self._graph_message(job)
        try:
            episode = json.loads((job_dir / "episode.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            episode = {}
        minutes = (job.duration_s or 0) // 60
        return {"title": f"🎧 Neue Folge: {title}", "url": url, "tag": job.id,
                "body": (f"{minutes} min · " if minutes else "") + (episode.get("summary") or "Jetzt anhören.")}

    def _graph_message(self, job) -> dict | None:
        """A finished plan or expansion; tapping it opens the graph at the base node (or the first new one)."""
        try:
            result = self.service.result(job.id) or {}
        except (OSError, ValueError):
            return None
        proposed = result.get("parts" if job.kind == "plan" else "nodes", [])
        focus = result.get("base_node_id" if job.kind == "plan" else "node_id") or \
            next((p["node_id"] for p in proposed if p.get("node_id")), "")
        url = f"/graph?focus={focus}" if focus else "/graph"
        if job.kind == "plan":
            return {"title": f"🗺️ Planung fertig: {job.display_title}", "url": url, "tag": job.id,
                    "body": f"{len(proposed)} Folgen geplant. Tippe, um sie im Graphen zu sehen."}
        base = self.service.graph.get(focus) if focus else None
        return {"title": f"🧭 {len(proposed)} Vorschläge für {(base or {}).get('title') or job.display_title}",
                "url": url, "tag": job.id, "body": result.get("rationale") or "Tippe, um sie im Graphen zu sehen."}

    async def job_event(self, job, event: str) -> None:
        message = self.message(job, event)
        if message is None or not self.push.subscriptions.all():
            return
        if not self.background:
            await self.push.send(message)
            return
        task = asyncio.create_task(self.push.send(message))  # never hold up the worker
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
