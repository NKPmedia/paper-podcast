// Progressive enhancements: status polling, the player, confirmations, and everything that makes the
// site an installable app (service worker, push notifications, install prompt, offline episodes).
(function () {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const show = (el, visible) => { if (el) el.hidden = !visible; };
  const loggedIn = document.body.hasAttribute("data-app");
  const standalone = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
  const ios = /iphone|ipad|ipod/i.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const store = {
    get(key, fallback) { try { const v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); } catch (e) { return fallback; } },
    set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* private mode */ } },
    remove(key) { try { localStorage.removeItem(key); } catch (e) { /* ignore */ } },
  };
  const fmt = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

  // --- forms ------------------------------------------------------------------------------

  document.addEventListener("submit", (event) => {
    const form = event.target;
    const button = event.submitter;
    const message = (button && button.dataset.confirm) || form.dataset.confirm;
    if (message && !window.confirm(message)) event.preventDefault();
  });

  // A form that starts something or uploads: the button is disabled and says what happens until the page
  // answers (a second tap would start it twice). The button is disabled after the submit event, so its own
  // name/value still goes along. Forms sent with fetch (data-ajax, see nodes.js) do this themselves.
  const BUSY = "busyLabel";  // data-busy-label holds the original text
  function setBusy(form, submitter) {
    const upload = form.enctype === "multipart/form-data";
    const label = upload ? "Wird hochgeladen …" : "Wird gesendet …";
    const buttons = $$("button:not([type=button]), input[type=submit]", form);
    const main = submitter || buttons[0];
    setTimeout(() => {
      buttons.forEach((b) => { b.disabled = true; });
      if (main && main.tagName === "BUTTON" && !main.dataset[BUSY]) {
        main.dataset[BUSY] = main.textContent;
        main.textContent = label;
      }
    }, 0);
  }
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.hasAttribute("data-logout") || form.hasAttribute("data-ajax") ||
        form.hasAttribute("data-no-busy") || (form.method || "").toLowerCase() !== "post") return;
    setBusy(form, event.submitter);
  });
  // Coming back with the back button must not show a frozen button.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    $$("button[data-busy-label]").forEach((b) => { b.textContent = b.dataset[BUSY]; b.removeAttribute("data-busy-label"); });
    $$("form button:disabled").forEach((b) => { b.disabled = false; });
  });

  // Logging out also forgets the pages and episodes kept on this device.
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (event.defaultPrevented || !form.hasAttribute("data-logout")) return;
    event.preventDefault();
    try {
      if (window.caches) await Promise.all([caches.delete("pages"), caches.delete("audio")]);
    } catch (e) { /* still log out */ }
    store.remove("offline-episodes");
    form.submit();
  });

  document.addEventListener("click", async (event) => {
    const copy = event.target.closest("[data-copy]");
    if (copy) {
      const input = document.querySelector(copy.dataset.copy);
      input.select();
      try { await navigator.clipboard.writeText(input.value); } catch (e) { document.execCommand("copy"); }
      copy.textContent = "Kopiert ✓";
      setTimeout(() => { copy.textContent = "Kopieren"; }, 2000);
      return;
    }
    const target = event.target.closest("[data-seek]");
    const player = document.getElementById("player");
    if (target && player) {
      player.currentTime = parseFloat(target.dataset.seek);
      player.play();
    }
  });

  async function fetchJson(url) {
    const response = await fetch(url, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  async function postJson(url, data) {
    const token = $('meta[name="csrf-token"]');
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token ? token.content : "" },
      body: JSON.stringify(data),
    });
    let body = {};
    try { body = await response.json(); } catch (e) { /* not JSON */ }
    if (!response.ok || body.ok === false) {
      throw new Error(body.error || (response.status === 401 ? "Bitte neu anmelden." : `Fehler ${response.status}`));
    }
    return body;
  }

  // --- live status ---------------------------------------------------------------------------

  // Elapsed time of the step and of the whole job, ticking client-side from the server's timestamps:
  // <span data-since="2026-…" data-prefix="Gesamt: ">.
  const clock = (seconds) => {
    seconds = Math.max(0, Math.floor(seconds));
    const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
    return (h ? `${h}:${String(m).padStart(2, "0")}` : String(m)) + ":" + String(s).padStart(2, "0");
  };
  const tickClocks = () => {
    for (const el of $$("[data-since]")) {
      const start = new Date(el.dataset.since).getTime();
      el.textContent = Number.isFinite(start) ? (el.dataset.prefix || "") + clock((Date.now() - start) / 1000) : "";
    }
  };
  if ($("[data-since]")) { tickClocks(); setInterval(tickClocks, 1000); }

  // Put a job summary (status.json / jobs.json) into the [data-field] parts of a block or list row.
  function applyProgress(root, job) {
    const field = (name) => $(`[data-field="${name}"]`, root);
    const setText = (name, text, hideEmpty) => {
      const el = field(name);
      if (!el) return;
      if (el.textContent !== text) el.textContent = text;
      if (hideEmpty) el.hidden = !text;
    };
    setText("step", job.step_text || "");
    setText("message", job.message || "", true);
    setText("activity", job.activity || "", true);
    const times = field("times");
    if (times) {
      times.hidden = job.status !== "running";
      const [step, total] = $$("[data-since]", times);
      if (step) step.dataset.since = job.stage_started_at || "";
      if (total) total.dataset.since = job.started_at || "";
      tickClocks();
    }
    if (job.status === "running" && job.stage_index) {
      $$("[data-stage]", root).forEach((li, i) => {
        if (li.classList.contains("failed")) return;
        li.classList.toggle("current", i + 1 === job.stage_index);
        li.classList.toggle("done", i + 1 < job.stage_index);
      });
    }
  }

  // Episode / job page: poll while the job is active, reload when it finishes or moves on to another step.
  const episode = $("[data-episode-status]");
  let livePage = false;
  if (episode && ["queued", "running"].includes(episode.dataset.status)) {
    livePage = true;
    let lastStage = episode.dataset.stage || "";
    const tick = async () => {
      try {
        const job = await fetchJson(episode.dataset.episodeStatus);
        if (!job.active) return window.location.reload();
        if (job.stage !== lastStage && lastStage !== "") return window.location.reload();
        lastStage = job.stage;
        applyProgress(episode, job);
        const badge = episode.querySelector('[data-field="status"]');
        if (badge) { badge.textContent = job.status_label; badge.className = "badge " + job.status; }
      } catch (e) { /* keep polling */ }
      setTimeout(tick, 3000);
    };
    setTimeout(tick, 3000);
  }

  // Episode list: update badges and progress while anything is active; reload when a job changes its status.
  const lists = $$("[data-poll]");
  if (lists.length && lists.some((list) => list.querySelector(".badge.queued, .badge.running, .badge.waiting"))) {
    livePage = true;
    const tick = async () => {
      try {
        const data = await fetchJson(lists[0].dataset.poll);
        let active = false;
        for (const job of data.jobs) {
          for (const row of $$(`[data-job-id="${CSS.escape(job.id)}"]`)) {
            const badge = row.querySelector('[data-field="status"]');
            if (badge && !badge.classList.contains(job.status)) return window.location.reload();
            if (badge) badge.textContent = job.status_label + (job.status === "running" && job.stage_label ? " · " + job.stage_label : "");
            applyProgress(row, job);
            row.querySelector(".job-title").textContent = job.title;
          }
          active = active || job.active;
        }
        if (!active) return;
      } catch (e) { /* keep polling */ }
      setTimeout(tick, 4000);
    };
    setTimeout(tick, 4000);
  }

  // Back in the app after a while: show the current state instead of the old one.
  let hiddenAt = 0;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { hiddenAt = Date.now(); return; }
    if (livePage && hiddenAt && Date.now() - hiddenAt > 30000 && navigator.onLine) window.location.reload();
  });

  // Settings page: check keys and services in the background.
  const checks = $("[data-checks]");
  if (checks) {
    const states = ["ok", "warn", "error", "off", "pending"];
    const showCheck = (name, result) => {
      $$(`[data-check-state="${name}"], [data-check="${name}"], [data-check="${name}"] .check-dot`)
        .forEach((el) => { states.forEach((s) => el.classList.remove(s)); el.classList.add(result.state); });
      $$(`[data-check="${name}"] [data-check-message]`).forEach((el) => { el.textContent = result.message; });
      const row = $(`[data-check-row="${name}"]`);
      if (row) row.title = result.message;
    };
    const load = async (force) => {
      if (force) {
        ["claude", "gemini", "edge"].forEach((n) => showCheck(n, { state: "pending", message: "Wird geprüft …" }));
      }
      try {
        const data = await fetchJson(checks.dataset.checks + (force ? "?force=1" : ""));
        Object.entries(data.checks).forEach(([name, result]) => showCheck(name, result));
      } catch (e) { /* page still works without checks */ }
    };
    load(false);
    const button = checks.querySelector("[data-recheck]");
    if (button) {
      button.addEventListener("click", async () => {
        const text = button.textContent;
        button.disabled = true;
        button.textContent = "Wird geprüft …";
        await load(true);
        button.textContent = text;
        button.disabled = false;
      });
    }
  }

  // --- offline ----------------------------------------------------------------------------------

  const offlineBanner = $("[data-offline-banner]");
  const updateOnline = () => show(offlineBanner, !navigator.onLine);
  window.addEventListener("online", updateOnline);
  window.addEventListener("offline", updateOnline);
  updateOnline();

  const OFFLINE_KEY = "offline-episodes";
  const offlineIndex = () => store.get(OFFLINE_KEY, {});
  $$("[data-offline-mark]").forEach((mark) => show(mark, Boolean(offlineIndex()[mark.dataset.offlineMark])));

  const offlineList = $("[data-offline-list]");
  if (offlineList) {
    const items = $("[data-offline-items]", offlineList);
    for (const [id, info] of Object.entries(offlineIndex())) {
      const li = document.createElement("li");
      const link = document.createElement("a");
      link.href = `/episodes/${encodeURIComponent(id)}`;
      link.textContent = info.title || id;
      li.appendChild(link);
      items.appendChild(li);
    }
    show(offlineList, items.children.length > 0);
  }

  async function saveOffline(id, title) {
    const urls = [`/episodes/${id}/audio`];
    const audio = await caches.open("audio");
    const response = await fetch(urls[0], { credentials: "same-origin" });
    if (!response.ok) throw new Error(`Fehler ${response.status}`);
    await audio.put(urls[0], response);
    const pages = await caches.open("pages");
    for (const url of [`/episodes/${id}`, `/episodes/${id}/handout`]) {
      try {
        const page = await fetch(url, { credentials: "same-origin" });
        if (page.ok && !page.redirected) await pages.put(url, page);
      } catch (e) { /* the audio is what matters */ }
    }
    if (navigator.storage && navigator.storage.persist) navigator.storage.persist();
    store.set(OFFLINE_KEY, { ...offlineIndex(), [id]: { title, saved: Date.now() } });
  }

  async function removeOffline(id) {
    await (await caches.open("audio")).delete(`/episodes/${id}/audio`);
    const pages = await caches.open("pages");
    await Promise.all([pages.delete(`/episodes/${id}`), pages.delete(`/episodes/${id}/handout`)]);
    const index = offlineIndex();
    delete index[id];
    store.set(OFFLINE_KEY, index);
  }

  // --- player -----------------------------------------------------------------------------------

  const playerBox = $("[data-player]");
  const audio = $("#player");
  if (playerBox && audio) {
    const id = playerBox.dataset.episodeId;
    const chapters = JSON.parse(playerBox.dataset.chapters || "[]").map((ms) => ms / 1000);
    const chapterTitles = JSON.parse(playerBox.dataset.chapterTitles || "[]");
    const positionKey = `pos:${id}`;
    const rates = [1, 1.25, 1.5, 1.75, 2, 0.75];
    const rateButton = $("[data-rate]", playerBox);
    const resume = $("[data-resume]", playerBox);

    const applyRate = (rate) => {
      audio.playbackRate = rate;
      audio.defaultPlaybackRate = rate;
      rateButton.textContent = `${String(rate).replace(".", ",")}×`;
    };
    applyRate(store.get("rate", 1));
    rateButton.addEventListener("click", () => {
      const next = rates[(rates.indexOf(audio.playbackRate) + 1) % rates.length] || 1;
      store.set("rate", next);
      applyRate(next);
    });
    $$("[data-skip]", playerBox).forEach((button) => button.addEventListener("click", () => {
      audio.currentTime = Math.max(0, Math.min(audio.duration || 0, audio.currentTime + Number(button.dataset.skip)));
    }));

    // Continue where you stopped.
    audio.addEventListener("loadedmetadata", () => {
      const saved = store.get(positionKey, 0);
      if (saved > 5 && saved < audio.duration - 15) {
        audio.currentTime = saved;
        resume.textContent = `Weiter bei ${fmt(saved)} – `;
        const restart = document.createElement("button");
        restart.className = "link";
        restart.type = "button";
        restart.textContent = "von vorn";
        restart.addEventListener("click", () => { audio.currentTime = 0; show(resume, false); });
        resume.appendChild(restart);
        show(resume, true);
      }
      applyRate(store.get("rate", 1));
    }, { once: true });

    const chapterAt = (time) => {
      let index = 0;
      chapters.forEach((start, i) => { if (time >= start) index = i; });
      return index;
    };
    let lastSaved = 0;
    audio.addEventListener("timeupdate", () => {
      if (Math.abs(audio.currentTime - lastSaved) >= 5) {
        lastSaved = audio.currentTime;
        store.set(positionKey, audio.currentTime);
      }
      const current = chapterAt(audio.currentTime);
      $$("[data-chapter]", playerBox).forEach((li) => li.classList.toggle("current", Number(li.dataset.chapter) === current));
      if ("mediaSession" in navigator && navigator.mediaSession.setPositionState && Number.isFinite(audio.duration)) {
        try {
          navigator.mediaSession.setPositionState({ duration: audio.duration, position: audio.currentTime, playbackRate: audio.playbackRate });
        } catch (e) { /* some browsers reject during seeking */ }
      }
    });
    audio.addEventListener("pause", () => store.set(positionKey, audio.currentTime));
    audio.addEventListener("ended", () => store.remove(positionKey));

    // Lock screen and headphone controls, with chapter skips.
    if ("mediaSession" in navigator) {
      const session = navigator.mediaSession;
      audio.addEventListener("play", () => {
        session.metadata = new MediaMetadata({
          title: playerBox.dataset.title,
          artist: playerBox.dataset.artist,
          album: playerBox.dataset.album || chapterTitles[chapterAt(audio.currentTime)] || "",
          artwork: [
            { src: "/icons/icon-192.png", sizes: "192x192", type: "image/png" },
            { src: "/icons/icon-512.png", sizes: "512x512", type: "image/png" },
          ],
        });
      });
      const handlers = {
        play: () => audio.play(),
        pause: () => audio.pause(),
        seekbackward: (d) => { audio.currentTime = Math.max(0, audio.currentTime - (d.seekOffset || 15)); },
        seekforward: (d) => { audio.currentTime = Math.min(audio.duration, audio.currentTime + (d.seekOffset || 30)); },
        seekto: (d) => { audio.currentTime = d.seekTime; },
        previoustrack: () => {
          const i = chapterAt(audio.currentTime);
          audio.currentTime = audio.currentTime - chapters[i] > 3 || i === 0 ? chapters[i] || 0 : chapters[i - 1];
        },
        nexttrack: () => {
          const i = chapterAt(audio.currentTime);
          if (i + 1 < chapters.length) audio.currentTime = chapters[i + 1];
        },
      };
      for (const [action, handler] of Object.entries(handlers)) {
        try { session.setActionHandler(action, handler); } catch (e) { /* not supported here */ }
      }
    }

    // Save for offline listening.
    const offlineButton = $("[data-offline-save]", playerBox);
    if (offlineButton && window.caches && window.isSecureContext) {
      const label = (saved) => { offlineButton.textContent = saved ? "✓ Offline · entfernen" : "📥 Offline speichern"; };
      label(Boolean(offlineIndex()[id]));
      show(offlineButton, true);
      offlineButton.addEventListener("click", async () => {
        const saved = Boolean(offlineIndex()[id]);
        offlineButton.disabled = true;
        offlineButton.textContent = saved ? "Wird entfernt …" : "Wird gespeichert …";
        try {
          if (saved) await removeOffline(id); else await saveOffline(id, playerBox.dataset.title);
          label(!saved);
        } catch (e) {
          label(saved);
          window.alert(`Speichern hat nicht geklappt: ${e.message}`);
        }
        offlineButton.disabled = false;
      });
    }
  }

  // --- installable app ------------------------------------------------------------------------

  if (loggedIn && "serviceWorker" in navigator && window.isSecureContext) {
    // An update replaces the worker; this page was built with the old version's CSS and JS (served by the old
    // worker), so reload it once, unless the user is typing something.
    const updating = Boolean(navigator.serviceWorker.controller);
    let reloaded = false;
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      const typing = document.activeElement && document.activeElement.matches("input, textarea, select");
      if (!updating || reloaded || typing) return;
      reloaded = true;
      window.location.reload();
    });
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => { /* the site works without it */ });
  }

  let installPrompt = null;
  const installButtons = $$("[data-install]");
  const installHint = $("[data-install-hint]");
  const dismissed = (key) => store.get(`dismissed:${key}`, 0) > Date.now() - 14 * 24 * 3600 * 1000;
  const updateInstall = () => {
    show($("[data-installed]"), standalone);
    show($("[data-install-box]"), !standalone);
    show($("[data-install-ios]"), ios && !standalone);
    show($("[data-install-other]"), !ios && !installPrompt && !standalone);
    installButtons.forEach((b) => show(b, Boolean(installPrompt)));
    if (installHint) {
      const canInstall = !standalone && (installPrompt || ios);
      if (ios && !installPrompt) {
        $("[data-install-text]", installHint).textContent =
          "In Safari unten auf „Teilen“ tippen, dann „Zum Home-Bildschirm“. Danach startet die App im Vollbild und kann Mitteilungen schicken.";
      }
      show(installHint, Boolean(canInstall) && !dismissed("install"));
    }
  };
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault();
    installPrompt = event;
    updateInstall();
  });
  window.addEventListener("appinstalled", () => { installPrompt = null; updateInstall(); });
  installButtons.forEach((button) => button.addEventListener("click", async () => {
    if (!installPrompt) return;
    installPrompt.prompt();
    await installPrompt.userChoice;
    installPrompt = null;
    updateInstall();
  }));
  const installDismiss = $("[data-install-dismiss]");
  if (installDismiss) installDismiss.addEventListener("click", () => { store.set("dismissed:install", Date.now()); show(installHint, false); });
  updateInstall();

  // --- push notifications -------------------------------------------------------------------

  const pushKey = $('meta[name="push-key"]');
  const pushSupported = loggedIn && pushKey && window.isSecureContext && "serviceWorker" in navigator &&
    "PushManager" in window && "Notification" in window;

  const keyBytes = (base64) => {
    const padded = (base64 + "=".repeat((4 - (base64.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
  };
  const deviceName = () => {
    const ua = navigator.userAgent;
    const device = /iphone/i.test(ua) ? "iPhone" : /ipad/i.test(ua) || (ios && !/iphone/i.test(ua)) ? "iPad"
      : /android/i.test(ua) ? "Android" : /mac os/i.test(ua) ? "Mac" : /windows/i.test(ua) ? "Windows"
        : /linux/i.test(ua) ? "Linux" : "Gerät";
    const browser = /edg\//i.test(ua) ? "Edge" : /firefox|fxios/i.test(ua) ? "Firefox"
      : /samsungbrowser/i.test(ua) ? "Samsung Internet" : /chrome|crios/i.test(ua) ? "Chrome"
        : /safari/i.test(ua) ? "Safari" : "Browser";
    return `${device} · ${browser}${standalone ? " (App)" : ""}`;
  };
  const currentSubscription = async () => {
    const registration = await navigator.serviceWorker.ready;
    return registration.pushManager.getSubscription();
  };

  async function enablePush() {
    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      throw new Error(permission === "denied"
        ? "Mitteilungen sind für diese Seite blockiert. Erlaube sie in den Browser- bzw. App-Einstellungen."
        : "Ohne deine Erlaubnis kann die App keine Mitteilungen schicken.");
    }
    const registration = await navigator.serviceWorker.ready;
    let subscription = await registration.pushManager.getSubscription();
    if (subscription) {
      const current = subscription.options && subscription.options.applicationServerKey;
      const expected = keyBytes(pushKey.content);
      if (current && new Uint8Array(current).join() !== expected.join()) {
        await subscription.unsubscribe();  // made for another server key
        subscription = null;
      }
    }
    if (!subscription) {
      subscription = await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(pushKey.content) });
    }
    await postJson("/push/subscribe", { subscription: subscription.toJSON(), device: deviceName() });
    store.set("push:synced", Date.now());
    return subscription;
  }

  async function disablePush() {
    const subscription = await currentSubscription();
    if (!subscription) return;
    await postJson("/push/unsubscribe", { endpoint: subscription.endpoint }).catch(() => {});
    await subscription.unsubscribe();
  }

  const panel = $("[data-push-panel]");
  async function renderPushPanel(message, state) {
    if (!panel) return;
    const text = $("[data-push-text]", panel);
    const dot = $(".check-dot", panel);
    const set = (st, msg) => { dot.className = `check-dot ${st}`; text.textContent = msg; };
    const buttons = { enable: $("[data-push-enable]", panel), test: $("[data-push-test]", panel), disable: $("[data-push-disable]", panel) };
    Object.values(buttons).forEach((b) => show(b, false));
    if (!pushSupported) {
      if (!window.isSecureContext) set("error", "Mitteilungen brauchen eine https-Verbindung. Öffne die App über die https-Adresse deines Reverse-Proxys.");
      else if (ios && !standalone) set("warn", "Auf dem iPhone gibt es Mitteilungen nur in der installierten App: Safari → Teilen → Zum Home-Bildschirm, dann die App öffnen und hier einschalten.");
      else set("error", "Dieser Browser unterstützt keine Mitteilungen.");
      return;
    }
    const subscription = await currentSubscription().catch(() => null);
    $$("[data-device]").forEach((li) => show($("[data-this-device]", li), Boolean(subscription && li.dataset.device === subscription.endpoint)));
    if (Notification.permission === "denied") {
      set("error", "Mitteilungen sind für diese Seite blockiert. Erlaube sie in den Website-Einstellungen des Browsers (bzw. in den App-Infos) und lade die Seite neu.");
    } else if (subscription && Notification.permission === "granted") {
      set(state || "ok", message || "Mitteilungen sind auf diesem Gerät eingeschaltet.");
      show(buttons.test, true);
      show(buttons.disable, true);
    } else {
      set(state || "off", message || "Auf diesem Gerät sind Mitteilungen aus.");
      show(buttons.enable, true);
    }
  }

  if (panel) {
    renderPushPanel();
    const run = async (button, action, success) => {
      button.disabled = true;
      try {
        await action();
        await renderPushPanel(success, "ok");
      } catch (e) {
        await renderPushPanel(e.message, "error");
      }
      button.disabled = false;
    };
    const buttons = { enable: $("[data-push-enable]", panel), test: $("[data-push-test]", panel), disable: $("[data-push-disable]", panel) };
    buttons.enable.addEventListener("click", () => run(buttons.enable, async () => { await enablePush(); window.location.reload(); },
      "Eingeschaltet. Tippe auf „Test-Mitteilung senden“, um es auszuprobieren."));
    buttons.test.addEventListener("click", () => run(buttons.test, async () => {
      const subscription = await currentSubscription();
      await postJson("/push/test", { endpoint: subscription.endpoint });
    }, "Test-Mitteilung gesendet – sie sollte gleich erscheinen."));
    buttons.disable.addEventListener("click", () => run(buttons.disable, async () => { await disablePush(); window.location.reload(); },
      "Ausgeschaltet."));
  }

  const pushHint = $("[data-push-hint]");
  if (pushHint && pushSupported && Notification.permission === "default" && !dismissed("push")) {
    show(pushHint, true);
    $("[data-push-enable]", pushHint).addEventListener("click", async (event) => {
      event.target.disabled = true;
      try {
        await enablePush();
        $("[data-push-status]", pushHint).textContent = "✓ Eingeschaltet.";
        setTimeout(() => show(pushHint, false), 1500);
      } catch (e) {
        $("[data-push-status]", pushHint).textContent = e.message;
        event.target.disabled = false;
      }
    });
    $("[data-push-hint-dismiss]", pushHint).addEventListener("click", () => { store.set("dismissed:push", Date.now()); show(pushHint, false); });
  }

  // Keep the server's list of this device current (e.g. after the browser renewed the subscription).
  if (pushSupported && Notification.permission === "granted" && store.get("push:synced", 0) < Date.now() - 24 * 3600 * 1000) {
    currentSubscription().then((subscription) => {
      if (!subscription) return null;
      return postJson("/push/subscribe", { subscription: subscription.toJSON(), device: deviceName() })
        .then(() => store.set("push:synced", Date.now()));
    }).catch(() => { /* try again next time */ });
  }
})();
