// Requests: members see theirs and can ask for more (within their limit, if
// one is set); admins approve or decline (pending first). Requests that have
// landed in the library are "Available", flagged "new" until seen.
import { api, qs } from "../api.js";
import { ago, bg, html, mount, tint } from "../dom.js";
import { links } from "../links.js";
import { confirmDialog } from "../ui/modal.js";
import { open as openPalette } from "../ui/palette.js";
import { toast } from "../ui/toast.js";

export const title = "Requests";

const view = { filter: "pending" };
const LABEL = { pending: "Waiting", approved: "Approved", auto_approved: "Approved", declined: "Declined", fulfilled: "Available" };
const CLS = { pending: "upgrade", approved: "downloading", auto_approved: "downloading", declined: "skipped", fulfilled: "have" };

export async function render(el, ctx) {
  const admin = ctx.me.role === "admin";
  const d = await api.get(`/api/requests?${qs({ scope: admin ? "auto" : "mine" })}`);
  const all = d.requests;
  if (!admin) view.filter = "all";
  const q = d.quota || {};
  const per = q.days === 1 ? "today" : q.days === 7 ? "this week" : `in any ${q.days} days`;
  const fresh = all.filter((r) => r.status === "fulfilled" && !r.ready_seen && r.user_id === ctx.me.id);
  if (fresh.length) {
    // they've now seen what's ready: clear the sidebar badge (the "new" tags
    // stay for this visit)
    api.post("/api/requests/seen").then(() => ctx.refreshNav()).catch(() => {});
  }
  const draw = () => {
    const list = view.filter === "pending" ? all.filter((r) => r.status === "pending") : all;
    mount(el, html`<div class="page">
      <div class="stack"><div class="page-h"><h1>${admin ? "Requests" : "My requests"}</h1>
        <button class="btn" type="button" data-new>Request something</button></div>
        ${admin ? html`<div class="seg" role="group" aria-label="Filter">
          <button type="button" data-f="pending" aria-pressed="${view.filter === "pending"}">Waiting<span class="n">${all.filter((r) => r.status === "pending").length}</span></button>
          <button type="button" data-f="all" aria-pressed="${view.filter === "all"}">All<span class="n">${all.length}</span></button></div>` : ""}
        ${q.blocked ? html`<p class="muted" style="margin:0">Requests are turned off for your account.</p>` : ""}
        ${q.limit ? html`<p class="muted" style="margin:0">${q.left > 0 ? `${q.left} of ${q.limit} request${q.limit === 1 ? "" : "s"} left ${per}.`
          : `You've used your ${q.limit} request${q.limit === 1 ? "" : "s"} ${per}.${q.next ? ` The next one opens up ${new Date(q.next).toLocaleString(undefined, { weekday: "long", hour: "numeric", minute: "2-digit" })}.` : ""}`}</p>` : ""}</div>
      ${list.length ? html`<div class="ftable">${list.map((r) => {
        const lib = r.series_id ? links.show(r.series_id) : r.movie_id ? links.movie(r.movie_id) : null;
        return html`<div class="frow req">
          <span class="cal-thumb" style="${r.poster ? bg(r.poster) : tint(r.title)}" aria-hidden="true"></span>
          <span class="fname"><b>${lib ? html`<a href="${lib}">${r.title}</a>` : r.title}${r.year ? ` (${r.year})` : ""}</b>
            <span class="muted">${r.media_type === "movie" ? "Movie" : r.seasons ? `TV · season${r.seasons.length === 1 ? "" : "s"} ${r.seasons.join(", ")}` : "TV"}${admin && r.user ? ` · ${r.user}` : ""}${!admin && r.voted ? " · you added your vote" : ""} · ${ago(r.ts)}</span></span>
          ${r.votes ? html`<span class="tagpill" title="${r.votes} other ${r.votes === 1 ? "person wants" : "people want"} this too">+${r.votes}</span>` : ""}
          ${fresh.includes(r) ? html`<span class="tagpill good">new</span>` : ""}
          <span class="status ${CLS[r.status] || "skipped"}">${LABEL[r.status] || r.status}</span>
          ${admin ? html`<span class="acts">${r.status === "pending" ? html`<button class="btn" type="button" data-ok="${r.id}">Approve</button>
              <button class="btn line" type="button" data-no="${r.id}">Decline</button>` : ""}
            <button class="btn line" type="button" data-del="${r.id}" aria-label="Delete request">Delete</button></span>` : ""}
        </div>`;
      })}</div>` : html`<div class="empty">${view.filter === "pending" ? "Nothing waiting for approval." : "No requests yet."}</div>`}
    </div>`);
    const add = el.querySelector("[data-new]");
    if (q.blocked || (q.limit && q.left <= 0)) { add.disabled = true; add.title = "You've reached your request limit for now."; }
    add.addEventListener("click", () => openPalette(ctx.me, "tmdb"));
    el.querySelectorAll("[data-f]").forEach((b) => b.addEventListener("click", () => { view.filter = b.dataset.f; draw(); }));
    const act = async (fn, msg) => { try { await fn(); toast(msg); render(el, ctx); } catch (e) { toast(e.message, "err"); } };
    el.querySelectorAll("[data-ok]").forEach((b) => b.addEventListener("click", () =>
      act(() => api.post(`/api/requests/${b.dataset.ok}/approve`), "Approved — it's monitored now.")));
    el.querySelectorAll("[data-no]").forEach((b) => b.addEventListener("click", () =>
      act(() => api.post(`/api/requests/${b.dataset.no}/decline`), "Declined.")));
    el.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", async () => {
      if (await confirmDialog("Delete request?", "It disappears from the list. Anything already monitored stays.", "Delete", true))
        act(() => api.del(`/api/requests/${b.dataset.del}`), "Deleted.");
    }));
  };
  draw();
}
