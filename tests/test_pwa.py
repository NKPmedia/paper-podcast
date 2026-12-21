"""The installable web app: manifest, service worker, icons, share target and push notifications."""

import asyncio
import io
import json
import os

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from PIL import Image

from app import push
from app.errors import DETAILS_MARKER
from app.config import load_settings
from app.models import EpisodeOptions, EpisodeRequest, Length, ResearchDepth
from app.push import PushNotifier, PushService
from app.web import create_app, pwa
from tests.conftest import FakeClaude, FakeTTS, default_responses, mock_downloads
from tests.test_web import csrf, login, web_settings  # noqa: F401
from app.pipeline import load_context
from fastapi.testclient import TestClient


class Device:
    """A browser's side of a push subscription: it can decrypt what the server sends."""

    def __init__(self, endpoint="https://push.example.net/send/abc"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = endpoint
        public = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                    serialization.PublicFormat.UncompressedPoint)
        self.subscription = {"endpoint": endpoint, "keys": {"p256dh": push.b64u(public), "auth": push.b64u(self.auth)}}

    def decrypt(self, body: bytes) -> dict:
        salt, record_size, id_len = body[:16], int.from_bytes(body[16:20], "big"), body[20]
        server_public = body[21:21 + id_len]
        assert record_size == 4096 and id_len == 65
        ua_public = push.b64u_decode(self.subscription["keys"]["p256dh"])
        shared = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_public))
        hkdf = lambda salt, ikm, info, n: HKDF(hashes.SHA256(), n, salt, info).derive(ikm)  # noqa: E731
        ikm = hkdf(self.auth, shared, b"WebPush: info\x00" + ua_public + server_public, 32)
        cek = hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
        plain = AESGCM(cek).decrypt(nonce, body[21 + id_len:], None)
        assert plain.endswith(b"\x02")
        return json.loads(plain[:-1])


class PushServer:
    """Stands in for the browser vendors' push services."""

    def __init__(self, status=201):
        self.status = status
        self.requests: list[httpx.Request] = []

    def transport(self):
        def handle(request: httpx.Request):
            self.requests.append(request)
            return httpx.Response(self.status)
        return httpx.MockTransport(handle)


def app_client(settings, server: PushServer, start_worker=False):
    def factory(job_dir):
        ctx = load_context(job_dir, settings, claude=FakeClaude(default_responses()), tts=FakeTTS())
        ctx.download_options = mock_downloads()
        return ctx

    service = PushService(settings, transport=server.transport())
    app = create_app(settings, context_factory=factory, start_worker=start_worker, push_service=service)
    for listener in app.state.worker.listeners:
        if isinstance(listener, PushNotifier):
            listener.background = False  # send before the test looks
    return TestClient(app)


def token_of(client):
    return csrf(client, "/more")


def test_manifest_service_worker_and_icons_are_public(web_settings):
    with app_client(web_settings, PushServer()) as client:
        manifest = client.get("/manifest.webmanifest")
        assert manifest.status_code == 200 and manifest.headers["content-type"].startswith("application/manifest+json")
        data = manifest.json()
        assert data["name"] == "Paper Podcast" and data["display"] == "standalone" and data["start_url"] == "/"
        assert {i["sizes"] for i in data["icons"]} == {"192x192", "512x512"}
        assert any(i["purpose"] == "maskable" for i in data["icons"])
        assert data["share_target"]["action"] == "/share" and data["shortcuts"][0]["url"] == "/new"

        sw = client.get("/sw.js")
        assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
        assert "__VERSION__" not in sw.text and "static-" in sw.text and sw.headers["cache-control"] == "no-cache"

        for name, size in (("icon-192", 192), ("icon-512", 512), ("maskable-512", 512), ("apple-touch-icon", 180),
                           ("badge-96", 96)):
            response = client.get(f"/icons/{name}.png")
            assert response.status_code == 200 and response.headers["content-type"] == "image/png"
            assert Image.open(io.BytesIO(response.content)).size == (size, size)
        assert client.get("/icons/../secret.png").status_code == 404
        assert client.get("/icons/nope.png").status_code == 404
        assert "Du bist offline" in client.get("/offline").text

        # An uploaded cover becomes the icon, and the manifest points to the new version.
        version = data["icons"][0]["src"].split("?v=")[1]
        web_settings.assets_dir.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1400, 1400), (200, 30, 30)).save(web_settings.assets_dir / "cover.jpg")
        assert client.get("/manifest.webmanifest").json()["icons"][0]["src"].split("?v=")[1] != version
        icon = Image.open(io.BytesIO(client.get("/icons/icon-192.png").content)).convert("RGB")
        assert icon.getpixel((96, 96))[0] > 150

        # Pages for logged-in users link the manifest and register nothing without a login.
        login(client)
        page = client.get("/").text
        assert '<link rel="manifest" href="/manifest.webmanifest">' in page and 'name="push-key"' in page
        assert 'class="tabbar"' in page and 'href="/new"' in page


def test_static_files_are_versioned_so_phones_never_keep_an_old_copy(web_settings):
    # Without a Cache-Control header, phones kept the previous style.css for days after an update (and the
    # service worker copied it into its new cache), so the graph canvas had no height and stayed invisible.
    with app_client(web_settings, PushServer()) as client:
        login(client)
        version = pwa.static_version(pwa.Path(pwa.__file__).parent / "static")
        page = client.get("/").text
        assert f'href="/static/style.css?v={version}"' in page and f'src="/static/app.js?v={version}"' in page
        assert "/static/style.css\"" not in page

        versioned = client.get(f"/static/style.css?v={version}")
        assert versioned.status_code == 200 and "immutable" in versioned.headers["cache-control"]
        plain = client.get("/static/style.css")
        assert plain.headers["cache-control"] == "no-cache"
        again = client.get("/static/style.css", headers={"If-None-Match": plain.headers["etag"]})
        assert again.status_code == 304

        sw = client.get("/sw.js").text
        assert f"const VERSION = \"{version}\"" in sw and 'cache: "reload"' in sw


def test_start_page_lists_and_new_page_has_the_form(web_settings):
    with app_client(web_settings, PushServer()) as client:
        login(client)
        start = client.get("/").text
        assert "＋ Neue Episode" in start and 'action="/episodes"' not in start
        form = client.get("/new?topic=Mamba&parent=nope").text
        assert 'action="/episodes"' in form and ">Mamba</textarea>" in form
        old = client.get("/?topic=Mamba%20Paper&parent=abc", follow_redirects=False)
        assert old.status_code == 303 and old.headers["location"] == "/new?topic=Mamba%20Paper&parent=abc"
        bad = client.post("/episodes", data={"csrf": csrf(client), "topic": ""}, follow_redirects=False)
        assert bad.headers["location"] == "/new"


def test_share_target_keeps_the_shared_link_through_the_login(web_settings):
    with app_client(web_settings, PushServer()) as client:
        response = client.get("/share?title=Mamba&text=Lies%20das%20https://arxiv.org/abs/2312.00752"
                              "&url=https://arxiv.org/abs/2312.00752", follow_redirects=False)
        assert response.headers["location"].startswith("/login?next=/share%3Ftitle%3DMamba")
        login_page = client.get(response.headers["location"]).text
        next_value = login_page.split('name="next" value="')[1].split('"')[0]
        done = client.post("/login", data={"password": "richtig-langes-passwort", "csrf": csrf(client, "/login"),
                                           "next": next_value.replace("&amp;", "&")})
        assert done.url.path == "/new"
        assert "Mamba\nLies das https://arxiv.org/abs/2312.00752</textarea>" in done.text

    assert pwa.share_topic("", "https://a.org/x", "https://a.org/x") == "https://a.org/x"
    assert pwa.share_topic("Titel", "", "https://a.org") == "Titel\nhttps://a.org"


def test_push_subscription_test_and_removal(web_settings):
    server = PushServer()
    device = Device()
    with app_client(web_settings, server) as client:
        assert client.post("/push/subscribe", json={}).status_code == 401
        login(client)
        token = token_of(client)
        headers = {"X-CSRF-Token": token}
        assert client.post("/push/subscribe", json={"subscription": device.subscription}).status_code == 400  # no CSRF
        bad = client.post("/push/subscribe", headers=headers,
                          json={"subscription": {**device.subscription, "endpoint": "http://intern/x"}})
        assert bad.status_code == 400 and "https://" in bad.json()["error"]
        ok = client.post("/push/subscribe", headers=headers, json={"subscription": device.subscription,
                                                                   "device": "Android · Chrome (App)"})
        assert ok.json()["ok"]
        client.post("/push/subscribe", headers=headers, json={"subscription": device.subscription})  # no duplicate
        assert len(client.app.state.push.subscriptions.all()) == 1
        assert "Android · Chrome (App)" not in client.get("/more").text  # renamed by the second call
        assert "push.example.net" in client.get("/more").text

        result = client.post("/push/test", headers=headers, json={"endpoint": device.endpoint})
        assert result.json() == {"ok": True}
        (request,) = server.requests
        assert request.headers["content-encoding"] == "aes128gcm" and request.headers["ttl"] == "86400"
        assert request.headers["authorization"].startswith("vapid t=")
        assert request.headers["authorization"].endswith("k=" + client.app.state.push.public_key)
        message = device.decrypt(request.content)
        assert message["title"] == "🔔 Paper Podcast" and message["url"] == "/more"

        # A push service that forgot the device: the subscription goes away.
        server.status = 410
        gone = client.post("/push/test", headers=headers, json={"endpoint": device.endpoint})
        assert gone.status_code == 400 and "Abo gelöscht" in gone.json()["error"]
        assert client.app.state.push.subscriptions.all() == []

        server.status = 201
        entry = client.post("/push/subscribe", headers=headers, json={"subscription": device.subscription}).json()
        client.post(f"/push/devices/{entry['id']}/delete", data={"csrf": token})
        assert client.app.state.push.subscriptions.all() == []
        client.post("/push/subscribe", headers=headers, json={"subscription": device.subscription})
        assert client.post("/push/unsubscribe", headers=headers, json={"endpoint": device.endpoint}).json()["removed"]


def test_job_events_become_notifications(web_settings):
    server = PushServer()
    device = Device()
    with app_client(web_settings, server) as client:
        login(client)
        client.app.state.push.subscriptions.add(device.subscription, "Test")
        service, worker = client.app.state.service, client.app.state.worker
        service.submit(EpisodeRequest(topic="Batterien", options=EpisodeOptions(length=Length.kurz,
                                                                            research_depth=ResearchDepth.quick)))
        job = service.store.claim_next()
        asyncio.run(worker.run_job(job))
        (done,) = [device.decrypt(r.content) for r in server.requests]
        assert done["title"] == "🎧 Neue Folge: Testepisode" and done["url"] == f"/episodes/{job.id}"
        assert "Eine kurze Testepisode." in done["body"] and done["tag"] == job.id

        notifier = next(l for l in worker.listeners if isinstance(l, PushNotifier))
        stored = service.store.get(job.id)
        service.store.update(job.id, error="Die Recherche ist fehlgeschlagen." + DETAILS_MARKER + "Traceback …")
        failed = notifier.message(service.store.get(job.id), "failed")
        assert failed["title"] == "❌ Fehler: Testepisode" and "Traceback" not in failed["body"]
        assert notifier.message(stored, "started") is None and notifier.message(stored, "progress") is None
        waiting = notifier.message(stored, "waiting")
        assert waiting["title"].startswith("❓ Rückfragen") and waiting["urgency"] == "high"
        assert len(json.dumps(notifier.message(stored, "done") | {"body": "x" * 5000})) > 4000
        assert len(push._clip("x" * 5000)) == push.MAX_BODY  # long texts are cut before encrypting


def test_vapid_key_is_generated_once(tmp_path):
    first = load_settings(tmp_path)
    second = load_settings(tmp_path)
    assert first.vapid_private_key and first.vapid_private_key == second.vapid_private_key
    assert len(push.b64u_decode(push.public_key(first.vapid_private_key))) == 65
