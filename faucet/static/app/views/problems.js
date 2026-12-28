// Problem reports: a member's own, or (admins) the queue with one-click fixes.
import { api } from "../api.js";
import { ago, bg, html, mount, tint } from "../dom.js";
import { links } from "../links.js";
import { setProblemsBadge } from "../shell.js";
import { confirmDialog, openModal } from "../ui/modal.js";
import { toast } from "../ui/toast.js";

const LABEL = { open: "Open", fixed: "Fixed", dismissed: "Closed" };
const CLS = { open: "wanted", fixed: "have", dismissed: "skipped" };
const view = { filter: "open" };

export async function render(el, ctx) {
  const admin = ctx.me.role === "admin";
  document.title = "Problems · Faucet";
  const all = (await api.get("/api/problems")).problems;
  const again = () => render(el, ctx);
  if (admin) setProblemsBadge(all.filter((p) => p.status === "open").length);

  const draw = () => {
    const open = all.filter((p) => p.status === "open");
    const list = admin && view.filter === "open" ? open : all;
    mount(el, html`<div class="page">
      <div class="stack"><div class="page-h"><h1>${admin ? "Problems" : "My reports"}</h1></div>
        ${admin ? html`<div class="seg" role="group" aria-label="Filter">
          <button type="button" data-f="open" aria-pressed="${view.filter === "open"}">Open<span class="n">${open.length}</span></button>
          <button type="button" data-f="all" aria-pressed="${view.filter === "all"}">All<span class="n">${all.length}</span></button></div>`
          : html`<p class="muted" style="margin:0">Something won't play, or the sound or subtitles are off? Open the movie or episode and choose <b>Report a problem</b>.</p>`}</div>
      ${list.length ? html`<div class="ftable">${list.map((p) => {
        const to = p.kind === "movie" ? links.movie(p.title_id) : links.show(p.title_id, p.season);
        return html`<div class="frow req">
          <span class="cal-thumb" style="${p.poster ? bg(p.poster) : tint(p.label)}" aria-hidden="true"></span>
          <span class="fname"><b><a href="${to}">${p.label}</a></b>
            <span class="muted">${p.category_label}${admin && p.user ? ` · ${p.user}` : ""} · ${ago(p.ts)}</span>
            ${p.note ? html`<span>“${p.note}”</span>` : ""}
            ${admin && p.status === "open" && p.file ? html`<span class="muted mono" title="${p.release || ""}">${p.release || p.file}</span>` : ""}
            ${p.status !== "open" && p.resolution ? html`<span class="muted">${p.resolution}</span>` : ""}</span>
          <span class="status ${CLS[p.status] || "skipped"}">${LABEL[p.status] || p.status}</span>
          <span class="acts">
            ${admin && p.status === "open" ? html`
              ${(p.fixes || []).includes("regrab") ? html`<button class="btn" type="button" data-regrab="${p.id}" title="Move this file out of the library and fetch a different release">Get a different copy</button>` : ""}
              ${(p.fixes || []).includes("subtitle") ? html`<button class="btn${p.category === "subtitles" ? "" : " line"}" type="button" data-sub="${p.id}">Different subtitle</button>` : ""}
              <button class="btn line" type="button" data-close="${p.id}">Close…</button>` : ""}
            ${admin && p.status !== "open" ? html`<button class="btn line" type="button" data-reopen="${p.id}">Reopen</button>` : ""}
            ${admin || p.status === "open" ? html`<button class="btn line" type="button" data-del="${p.id}">${admin ? "Delete" : "Withdraw"}</button>` : ""}
          </span></div>`;
      })}</div>` : html`<div class="empty">${admin && view.filter === "open" ? "Nothing reported. All quiet." : "No reports yet."}</div>`}
    </div>`);
    el.querySelectorAll("[data-f]").forEach((b) => b.addEventListener("click", () => { view.filter = b.dataset.f; draw(); }));
    const act = async (btn, fn, msg) => {
      btn.disabled = true;
      try { await fn(); toast(msg); again(); } catch (e) { btn.disabled = false; toast(e.message, "err"); }
    };
    const item = (id) => all.find((p) => String(p.id) === String(id));
    el.querySelectorAll("[data-regrab]").forEach((b) => b.addEventListener("click", async () => {
      const p = item(b.dataset.regrab);
      if (!(await confirmDialog("Get a different copy?",
        `${p.label}: the current file is moved to _superseded (not deleted), its release is blocked, and Faucet hunts for another one.`,
        "Get a different copy"))) return;
      act(b, () => api.post(`/api/problems/${p.id}/fix/regrab`), "File set aside. Hunting for another copy.");
    }));
    el.querySelectorAll("[data-sub]").forEach((b) => b.addEventListener("click", () =>
      act(b, () => api.post(`/api/problems/${b.dataset.sub}/fix/subtitle`), "Swapped in a different subtitle.")));
    el.querySelectorAll("[data-reopen]").forEach((b) => b.addEventListener("click", () =>
      act(b, () => api.post(`/api/problems/${b.dataset.reopen}/reopen`), "Reopened.")));
    el.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", () =>
      act(b, () => api.del(`/api/problems/${b.dataset.del}`), admin ? "Deleted." : "Withdrawn.")));
    el.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => closeDialog(item(b.dataset.close), again)));
  };
  draw();
}

function closeDialog(p, done) {
  const m = openModal({ title: "Close this report", sub: p.label, body: html`<div class="stack">
    <label class="check"><input type="radio" name="pc" value="fixed" checked><span>Fixed</span></label>
    <label class="check"><input type="radio" name="pc" value="dismissed"><span>Nothing to fix</span></label>
    <label class="fld">A note for ${p.user || "them"} <span class="muted">(optional)</span>
      <input class="field" data-res maxlength="300" placeholder="Plays fine here — try restarting the app"></label>
    <div class="acts" style="justify-content:flex-end"><button class="btn line" type="button" data-cancel>Cancel</button>
      <button class="btn" type="button" data-save>Close report</button></div></div>` });
  const b = m.body;
  b.querySelector("[data-cancel]").addEventListener("click", () => m.close());
  b.querySelector("[data-save]").addEventListener("click", async () => {
    try {
      await api.post(`/api/problems/${p.id}/close`, { status: b.querySelector('[name="pc"]:checked').value, resolution: b.querySelector("[data-res]").value });
      m.close(); toast("Closed."); done();
    } catch (e) { toast(e.message, "err"); }
  });
}
