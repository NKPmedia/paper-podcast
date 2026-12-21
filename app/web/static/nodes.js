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
