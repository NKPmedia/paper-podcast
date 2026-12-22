// Behaviour of the node forms that appear on the graph panel, the episode page and the job page.
// - forms marked data-ajax (tags, edges, options) are sent with fetch and answer with JSON;
//   the page that hosts them decides what to do next (graph.js refreshes the graph; elsewhere the page reloads)
// - the "Anknüpfen an" rows of the new-episode form
(function () {
  "use strict";

  const csrf = () => { const m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ""; };

  function note(form, text, ok) {
    let box = form.parentElement.querySelector(":scope > .form-msg");
    if (!box) {
      box = document.createElement("p");
      box.className = "form-msg";
      form.insertAdjacentElement("afterend", box);
    }
    box.textContent = text;
    box.className = "form-msg " + (ok ? "ok" : "error");
    box.setAttribute("role", ok ? "status" : "alert");
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target.closest && event.target.closest("form[data-ajax]");
    if (!form || event.defaultPrevented) return;
    event.preventDefault();
    const buttons = Array.from(form.querySelectorAll("button"));
    const main = event.submitter || buttons[0];
    const label = main ? main.textContent : "";
    buttons.forEach((b) => { b.disabled = true; });
    if (main) main.textContent = "Wird gesendet …";  // until the server answers
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": csrf() },
        body: new URLSearchParams(new FormData(form)),
        credentials: "same-origin",
      });
      let body = {};
      try { body = await response.json(); } catch (e) { /* not JSON */ }
      if (!response.ok || body.ok === false) {
        note(form, body.error || (response.status === 401 ? "Bitte neu anmelden." : `Fehler ${response.status}`), false);
        return;
      }
      const handled = !form.dispatchEvent(new CustomEvent("ajax-done", {
        bubbles: true, cancelable: true, detail: { message: body.message || "" },
      }));
      if (!handled) {
        try { sessionStorage.setItem("flash", body.message || ""); } catch (e) { /* private mode */ }
        window.location.reload();
      }
    } catch (error) {
      note(form, "Keine Verbindung zum Server. Bitte noch einmal versuchen.", false);
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
      if (main) main.textContent = label;
    }
  });

  // "Titel generieren": asks the server for a suggestion and only FILLS the title input of the same form;
  // nothing is saved until the form's own save button is pressed. Delegated, because the graph panel's
  // content is loaded dynamically.
  const SUGGEST_TIMEOUT_MS = 65000;  // the server gives up after 50 s
  function titleMessage(form, text, kind) {
    const box = form.querySelector("[data-title-msg]");
    if (!box) return;
    box.hidden = !text;
    box.textContent = text;
    box.className = "form-msg" + (kind ? " " + kind : "");
    box.setAttribute("role", kind === "error" ? "alert" : "status");
  }

  document.addEventListener("input", (event) => {
    if (event.target.matches && event.target.matches("[data-keep]")) event.target.dataset.touched = "1";
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest && event.target.closest("[data-title-generate]");
    if (!button) return;
    event.preventDefault();
    const form = button.closest("form");
    const input = form && form.querySelector("[data-title-input]");
    if (!input || button.dataset.busy) return;
    const label = button.textContent;
    const controls = Array.from(form.querySelectorAll("button"));
    const wasDisabled = controls.map((b) => b.disabled);
    button.dataset.busy = "1";
    controls.forEach((b) => { b.disabled = true; });
    button.textContent = "Titel wird generiert …";
    titleMessage(form, "", "");
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), SUGGEST_TIMEOUT_MS);
    try {
      const response = await fetch(button.dataset.titleGenerate, {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": csrf() },
        body: new URLSearchParams(new FormData(form)),
        credentials: "same-origin",
        signal: abort.signal,
      });
      let body = {};
      try { body = await response.json(); } catch (e) { /* not JSON */ }
      if (!response.ok || !body.ok || !body.title) {
        titleMessage(form, body.error || (response.status === 401 ? "Bitte neu anmelden." : `Fehler ${response.status}`), "error");
        return;
      }
      input.value = body.title;
      input.dataset.touched = "1";  // the graph panel keeps it when it refreshes
      titleMessage(form, "Vorschlag eingetragen. Mit „Speichern“ übernehmen oder noch einmal generieren.", "ok");
    } catch (error) {
      titleMessage(form, abort.signal.aborted ? "Claude hat nicht rechtzeitig geantwortet. Versuch es gleich noch einmal."
        : "Keine Verbindung zum Server. Bitte noch einmal versuchen.", "error");
    } finally {
      clearTimeout(timer);
      delete button.dataset.busy;
      button.textContent = label;
      controls.forEach((b, i) => { b.disabled = wasDisabled[i]; });
    }
  });

  // A message kept across the reload that followed an ajax action.
  try {
    const text = sessionStorage.getItem("flash");
    if (text) {
      sessionStorage.removeItem("flash");
      const main = document.querySelector("main");
      if (main) {
        const div = document.createElement("div");
        div.className = "flash";
        div.textContent = text;
        main.prepend(div);
      }
    }
  } catch (e) { /* ignore */ }

  // New episode: reveal one more "Anknüpfen an" row at a time.
  const add = document.querySelector("[data-parent-add]");
  if (add) {
    const rows = () => Array.from(document.querySelectorAll("[data-parent-row].js-extra"));
    add.hidden = rows().length === 0;
    add.addEventListener("click", () => {
      const next = rows()[0];
      if (next) { next.classList.remove("js-extra"); next.querySelector("input").focus(); }
      add.hidden = rows().length === 0;
    });
  }
})();
