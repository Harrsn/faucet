// Settings → Users & requests: members, roles, approval, password resets,
// sign-ups and invite links, and the security log.
import { api, qs } from "../../api.js";
import { ago, html, mount, raw, stamp } from "../../dom.js";
import { confirmDialog, openModal } from "../../ui/modal.js";
import { wireMenu } from "../../ui/menu.js";
import { toast } from "../../ui/toast.js";

const access = (u) => {
  try { const a = JSON.parse(u.library_access || "null"); return Array.isArray(a) && a.length ? a : null; }
  catch { return null; }
};
let libs = [];
let mailOn = false;

export async function render(el, ctx) {
  const [d, l, inv, mail] = await Promise.all([api.get("/api/admin/users"), api.get("/api/libraries"),
    api.get("/api/admin/invites"), api.get("/api/mail").catch(() => ({ ready: false }))]);
  libs = l.libraries;
  mailOn = !!mail.ready;
  const live = inv.invites.filter((i) => i.state === "active");
  const spent = inv.invites.filter((i) => i.state !== "active").slice(0, 5);
  const libNames = (ids) => (ids && ids.length ? ids.map((id) => (libs.find((x) => x.id === id) || {}).name || "?").join(", ") : "every library");
  const irow = (i) => html`<div class="pk-row">
    <span class="fname"><b>${i.note || `Invite #${i.id}`}</b>
      <span class="muted">${i.state === "active" ? `${i.max_uses - i.uses} of ${i.max_uses} use${i.max_uses === 1 ? "" : "s"} left · expires ${new Date(i.expires_ts).toLocaleDateString()}`
        : `${i.state}${i.uses ? ` · used ${i.uses}×` : ""}`} · sees ${libNames(i.library_access)}${i.can_autoapprove ? " · requests auto-approved" : ""}</span></span>
    ${i.state === "active" ? html`<span class="acts"><button class="btn line small" type="button" data-irevoke="${i.id}">Revoke</button></span>` : ""}</div>`;
  const me = ctx.me.id;
  const pending = d.users.filter((u) => u.status === "pending");
  const row = (u) => html`<div class="urow">
    <span class="avatar" aria-hidden="true">${u.username.slice(0, 1).toUpperCase()}</span>
    <span class="uname"><b>${u.username}${u.id === me ? html` <span class="tagpill">you</span>` : ""}</b>
      <span class="muted">${u.email || "no email"} · ${u.last_login ? `last seen ${ago(u.last_login)}` : "never signed in"}</span></span>
    <span class="ubadges"><span class="status ${u.status === "active" ? "have" : u.status === "pending" ? "upgrade" : "skipped"}">${u.status}</span>
      <span class="tagpill">${u.role === "admin" ? "Admin" : "Member"}</span>
      ${u.mfa ? html`<span class="tagpill good">2FA</span>` : u.role === "admin" ? html`<span class="tagpill warn">no 2FA yet</span>` : ""}
      ${u.role !== "admin" && u.can_autoapprove ? html`<span class="tagpill good">requests auto-approved</span>` : ""}
      ${u.role !== "admin" && access(u) ? html`<span class="tagpill">sees ${access(u).map((id) => (libs.find((l) => l.id === id) || {}).name || "?").join(", ")}</span>` : ""}</span>
    <details class="menu"><summary aria-label="Actions for ${u.username}">${raw('<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>')}</summary>
      <div class="items">
        ${u.status === "pending" ? html`<button type="button" data-a="approve" data-u="${u.id}">Approve</button>` : ""}
        ${u.id !== me && u.status === "active" ? html`<button type="button" data-a="disable" data-u="${u.id}">Disable</button>` : ""}
        ${u.status === "disabled" ? html`<button type="button" data-a="enable" data-u="${u.id}">Enable</button>` : ""}
        ${u.id !== me ? html`<button type="button" data-a="role" data-u="${u.id}">${u.role === "admin" ? "Make member" : "Make admin"}</button>` : ""}
        ${u.role !== "admin" ? html`<button type="button" data-a="trust" data-u="${u.id}">${u.can_autoapprove ? "Review their requests" : "Auto-approve their requests"}</button>` : ""}
        ${u.role !== "admin" ? html`<button type="button" data-a="libs" data-u="${u.id}">Library access…</button>` : ""}
        <button type="button" data-a="reset" data-u="${u.id}">Password reset link…</button>
        ${u.status === "active" ? html`<button type="button" data-a="signout" data-u="${u.id}">Sign out everywhere…</button>` : ""}
        ${u.role !== "admin" ? html`<button type="button" data-a="limit" data-u="${u.id}">Request limit…</button>` : ""}
        ${u.mfa && u.id !== me ? html`<button type="button" data-a="mfa" data-u="${u.id}">Reset two-factor & passkeys…</button>` : ""}
        ${u.id !== me ? html`<button type="button" class="danger" data-a="delete" data-u="${u.id}">Delete…</button>` : ""}
      </div></details></div>`;
  mount(el, html`<div class="stack">
    <div class="sec-intro"><div><h2>Users & requests</h2>
      <p class="muted">Members browse and request; admins manage. A member's requests wait for approval unless you auto-approve them.</p></div></div>
    ${pending.length ? html`<div class="panel" style="border-color:rgb(217 164 65 / .4)"><b>${pending.length} account${pending.length === 1 ? "" : "s"} waiting for approval.</b></div>` : ""}
    <div class="ftable">${d.users.map(row)}</div>
    <section class="panel stack" aria-labelledby="inv-h">
      <div class="integ-h"><h3 id="inv-h">Sign-ups & invites</h3>
        <button class="btn" type="button" data-invite>New invite link</button></div>
      <label class="check"><input type="checkbox" data-regopen${inv.registration_open ? raw(" checked") : ""}>
        <span>Let anyone request an account from the sign-in page <span class="muted">· requests wait here for your approval</span></span></label>
      <p class="muted" style="margin:0">An invite link lets one person create their own account and sign in straight away, already limited to the libraries you choose. With requests turned off, invites are the only way in.</p>
      ${live.length ? html`<div class="pk-list">${live.map(irow)}</div>` : html`<p class="muted" style="margin:0">No invite links waiting to be used.</p>`}
      ${spent.length ? html`<details class="more"><summary>Used, expired and revoked</summary><div class="pk-list" style="margin-top:10px">${spent.map(irow)}</div></details>` : ""}
    </section>
    <section class="panel stack" aria-labelledby="log-h">
      <div class="integ-h"><h3 id="log-h">Security log</h3>
        <input class="field" type="search" placeholder="Filter: a name, an address, “failed”…" aria-label="Filter the security log" data-logq style="max-width:280px"></div>
      <p class="muted" style="margin:0">Sign-ins, failed sign-ins, password and two-factor changes, and what admins change about accounts. Kept for the time set under Maintenance.</p>
      <div data-log><p class="muted" style="margin:0">Loading…</p></div>
    </section>
    <div class="panel"><h3>Create an account</h3>
      <form class="form2" data-create autocomplete="off" data-bwignore data-lpignore="true" data-1p-ignore>
        <label class="fld">Username<input class="field" name="faucet-new-username" data-c="username" autocomplete="off" data-bwignore data-lpignore="true" data-1p-ignore required minlength="3" maxlength="32"></label>
        <label class="fld">Temporary password<input class="field" type="password" name="faucet-new-password" data-c="password" autocomplete="new-password" data-bwignore data-lpignore="true" data-1p-ignore required minlength="10"></label>
        <label class="fld">Email (optional)<input class="field" type="email" name="faucet-new-email" data-c="email" autocomplete="off" data-bwignore></label>
        <label class="fld">Role<select class="field" data-c="role"><option value="user">Member</option><option value="admin">Admin</option></select></label>
        <div class="acts"><button class="btn" type="submit">Create</button></div>
      </form></div>
  </div>`);

  el.querySelectorAll("details.menu").forEach(wireMenu);
  el.querySelectorAll("[data-a]").forEach((b) => b.addEventListener("click", async () => {
    const u = d.users.find((x) => x.id === +b.dataset.u);
    const a = b.dataset.a;
    b.closest("details").open = false;
    try {
      if (a === "approve" || a === "enable") await api.post(`/api/admin/users/${u.id}/status?${qs({ status: "active" })}`);
      else if (a === "disable") await api.post(`/api/admin/users/${u.id}/status?${qs({ status: "disabled" })}`);
      else if (a === "role") await api.post(`/api/admin/users/${u.id}/role?${qs({ role: u.role === "admin" ? "user" : "admin" })}`);
      else if (a === "trust") await api.post(`/api/admin/users/${u.id}/autoapprove?${qs({ enabled: u.can_autoapprove ? 0 : 1 })}`);
      else if (a === "delete") {
        if (!await confirmDialog(`Delete ${u.username}?`, "Their account and sessions are removed. Requests they made stay.", "Delete", true)) return;
        await api.del(`/api/admin/users/${u.id}`);
      } else if (a === "mfa") {
        if (!await confirmDialog(`Reset ${u.username}'s two-factor sign-in?`, "For a lost phone: their passkeys are removed and they sign in with just their password" + (u.role === "admin" ? " and are asked to set it up again straight away." : ", and can set it up again from their account."), "Reset", true)) return;
        await api.post(`/api/admin/users/${u.id}/2fa/reset`);
      } else if (a === "limit") {
        requestLimit(u, () => render(el, ctx));
        return;
      } else if (a === "signout") {
        if (!await confirmDialog(`Sign ${u.username} out everywhere?`, u.id === me ? "Every browser and device is signed out, this one included." : "Every browser and device they're signed in on is signed out. Their password still works.", "Sign out", true)) return;
        const r = await api.post(`/api/admin/users/${u.id}/sessions/revoke`);
        toast(`Ended ${r.revoked} session${r.revoked === 1 ? "" : "s"}.`);
        if (u.id === me) { location.href = "/login"; return; }
        return;
      } else if (a === "libs") {
        libraryAccess(u, () => render(el, ctx));
        return;
      } else if (a === "reset") {
        const r = await api.post(`/api/admin/users/${u.id}/reset`);
        const link = `${location.origin}${r.reset_path}`;
        const m = openModal({ title: `Reset link for ${u.username}`, body: html`<p class="muted" style="margin:0 0 10px">Send this to them; it works once and expires.</p>
          <input class="field mono" style="width:100%" readonly value="${link}" data-link>
          <div class="acts" style="justify-content:flex-end;margin-top:12px">
            ${r.can_email ? html`<button class="btn line" type="button" data-mail>Email it to ${u.email}</button>` : ""}
            <button class="btn" type="button" data-copy>Copy link</button></div>` });
        const mb = m.body.querySelector("[data-mail]");
        if (mb) mb.addEventListener("click", async () => {
          mb.disabled = true;
          try {
            // a fresh link goes in the email; the one shown here keeps working too
            const s = await api.post(`/api/admin/users/${u.id}/reset?email=true`);
            if (s.emailed) { toast(`Sent to ${s.emailed_to}.`); m.close(); } else { toast(s.email_error, "err"); mb.disabled = false; }
          } catch (err) { toast(err.message, "err"); mb.disabled = false; }
        });
        m.body.querySelector("[data-copy]").addEventListener("click", async () => {
          try { await navigator.clipboard.writeText(link); toast("Copied."); }
          catch { m.body.querySelector("[data-link]").select(); }
        });
        return;
      }
      toast("Updated.");
      render(el, ctx);
    } catch (err) { toast(err.message, "err"); }
  }));
  el.querySelector("[data-regopen]").addEventListener("change", async (e) => {
    try {
      const r = await api.put("/api/admin/registration", { open: e.target.checked });
      toast(r.registration_open ? "Anyone can request an account." : "Sign-ups closed: invite only.");
    } catch (err) { e.target.checked = !e.target.checked; toast(err.message, "err"); }
  });
  el.querySelector("[data-invite]").addEventListener("click", () => newInvite(() => render(el, ctx)));
  el.querySelectorAll("[data-irevoke]").forEach((b) => b.addEventListener("click", async () => {
    if (!await confirmDialog("Revoke this invite link?", "It stops working at once. Accounts already created with it are not affected.", "Revoke", true)) return;
    try { await api.del(`/api/admin/invites/${b.dataset.irevoke}`); toast("Invite revoked."); render(el, ctx); }
    catch (err) { toast(err.message, "err"); }
  }));
  const logBox = el.querySelector("[data-log]");
  let logTimer = null;
  const loadLog = async (q = "") => {
    try {
      const r = await api.get(`/api/admin/audit?${qs({ limit: 100, q })}`);
      mount(logBox, r.events.length ? html`<div class="pk-list auditlog">${r.events.map((e) => html`<div class="pk-row">
          <span class="fname"><b>${EVENTS[e.action] || e.action}${e.target ? html` <span class="muted">· ${e.target}</span>` : ""}</b>
            <span class="muted">${stamp(e.ts)}${e.actor && e.actor !== e.target ? ` · by ${e.actor}` : ""}${e.ip ? ` · ${e.ip}` : ""}${e.detail ? ` · ${e.detail}` : ""}</span></span>
          ${/failed/.test(e.action) ? html`<span class="tagpill warn">failed</span>` : ""}</div>`)}</div>`
        : html`<p class="muted" style="margin:0">${q ? "Nothing matches." : "Nothing recorded yet."}</p>`);
    } catch (err) { mount(logBox, html`<p class="lib-warn" style="margin:0">${err.message}</p>`); }
  };
  el.querySelector("[data-logq]").addEventListener("input", (e) => {
    clearTimeout(logTimer);
    logTimer = setTimeout(() => loadLog(e.target.value.trim()), 250);
  });
  loadLog();
  el.querySelector("[data-create]").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = (k) => el.querySelector(`[data-c="${k}"]`).value.trim();
    try {
      await api.post("/api/admin/users", { username: f("username"), password: el.querySelector('[data-c="password"]').value,
        email: f("email") || null, role: f("role"), status: "active" });
      toast(`Created ${f("username")}.`);
      render(el, ctx);
    } catch (err) { toast(err.message, "err"); }
  });
}

const EVENTS = {
  "auth.login": "Signed in", "auth.login_failed": "Failed sign-in", "auth.mfa_failed": "Wrong two-factor code",
  "auth.logout": "Signed out", "auth.register": "Signed up", "auth.password_changed": "Password changed",
  "auth.password_reset": "Password reset", "mfa.enabled": "Two-factor turned on", "mfa.disabled": "Two-factor turned off",
  "mfa.reset": "Two-factor reset", "passkey.added": "Passkey added", "passkey.removed": "Passkey removed",
  "session.revoked": "Session signed out", "session.revoked_others": "Other sessions signed out",
  "session.revoked_all": "Signed out everywhere", "user.created": "Account created", "user.status": "Account status changed",
  "user.role": "Role changed", "user.deleted": "Account deleted", "user.reset_link": "Reset link created",
  "user.autoapprove": "Request auto-approval changed", "user.request_limit": "Request limit changed", "problem.fix": "Problem report fixed", "invite.emailed": "Invite emailed", "user.reset_emailed": "Reset link emailed", "user.email": "Email address changed", "user.libraries": "Library access changed",
  "invite.created": "Invite created", "invite.revoked": "Invite revoked", "invite.used": "Joined with an invite",
  "settings.registration": "Sign-ups setting changed",
};

function requestLimit(u, done) {
  const cur = u.request_limit;
  const m = openModal({ title: `Request limit · ${u.username}`, body: html`<div class="stack">
    <label class="check"><input type="radio" name="rl" value="general"${cur == null ? raw(" checked") : ""}><span>The general limit <span class="muted">· Settings → General → Requests</span></span></label>
    <label class="check"><input type="radio" name="rl" value="none"${cur != null && cur < 0 ? raw(" checked") : ""}><span>No limit</span></label>
    <label class="check"><input type="radio" name="rl" value="own"${cur != null && cur >= 0 ? raw(" checked") : ""}><span>Their own limit:
      <input class="field" type="number" min="0" max="500" data-n value="${cur != null && cur >= 0 ? cur : 5}" style="width:90px;display:inline-block;margin-left:8px"> <span class="muted">per period (0 = can't request)</span></span></label>
    <div class="acts" style="justify-content:flex-end"><button class="btn line" type="button" data-cancel>Cancel</button>
      <button class="btn" type="button" data-save>Save</button></div></div>` });
  const b = m.body;
  b.querySelector("[data-cancel]").addEventListener("click", () => m.close());
  b.querySelector("[data-save]").addEventListener("click", async () => {
    const which = b.querySelector('[name="rl"]:checked').value;
    const limit = which === "general" ? null : which === "none" ? -1 : Number(b.querySelector("[data-n]").value);
    try { await api.post(`/api/admin/users/${u.id}/request-limit`, { limit }); m.close(); toast("Saved."); done(); }
    catch (err) { toast(err.message, "err"); }
  });
}

function newInvite(done) {
  const opt = (kind) => html`<option value="">The default ${kind === "tv" ? "TV" : "Movies"} library</option>
    ${libs.filter((l) => l.kind === kind).map((l) => html`<option value="${l.id}">${l.name}</option>`)}`;
  const m = openModal({ title: "New invite link", body: html`<div class="stack">
    <p class="muted" style="margin:0">Whoever opens the link picks a username and password and is signed in straight away as a member. The link is shown once.</p>
    <div class="form2">
      <label class="fld">Who it's for <span class="muted">(only you see this)</span><input class="field" data-note maxlength="80" placeholder="Mamaw" data-autofocus></label>
      <label class="fld">Expires after<select class="field" data-days><option value="1">1 day</option><option value="7" selected>7 days</option><option value="30">30 days</option></select></label>
      <label class="fld">Can be used<select class="field" data-uses><option value="1" selected>Once</option><option value="2">Twice</option><option value="5">5 times</option><option value="10">10 times</option></select></label>
    </div>
    <label class="check"><input type="checkbox" data-all checked><span>They see every library</span></label>
    <fieldset class="fset" data-list><legend>Only these</legend>
      ${libs.map((l) => html`<label class="check"><input type="checkbox" data-lib="${l.id}" checked><span>${l.name} <span class="muted">· ${l.kind === "tv" ? "TV" : "Movies"}</span></span></label>`)}
    </fieldset>
    <div class="form2">
      <label class="fld">TV requests go to<select class="field" data-rtv>${opt("tv")}</select></label>
      <label class="fld">Movie requests go to<select class="field" data-rmv>${opt("movie")}</select></label>
    </div>
    <label class="check"><input type="checkbox" data-auto><span>Auto-approve their requests</span></label>
    ${mailOn ? html`<label class="fld">Email the link to <span class="muted">(optional; you still get the link to copy)</span>
      <input class="field" type="email" data-mailto placeholder="name@example.com"></label>` : ""}
    <div class="acts" style="justify-content:flex-end"><button class="btn line" type="button" data-cancel>Cancel</button>
      <button class="btn" type="button" data-save>Create link</button></div></div>` });
  const b = m.body;
  const all = b.querySelector("[data-all]");
  const sync = () => { b.querySelector("[data-list]").disabled = all.checked; };
  all.addEventListener("change", sync);
  sync();
  b.querySelector("[data-cancel]").addEventListener("click", () => m.close());
  b.querySelector("[data-save]").addEventListener("click", async () => {
    const ids = all.checked ? null : [...b.querySelectorAll("[data-lib]:checked")].map((x) => Number(x.dataset.lib));
    if (ids && !ids.length) { toast("Pick at least one library, or tick every library.", "err"); return; }
    const num = (x) => (x.value ? Number(x.value) : null);
    try {
      const r = await api.post("/api/admin/invites", { note: b.querySelector("[data-note]").value.trim(),
        days: Number(b.querySelector("[data-days]").value), max_uses: Number(b.querySelector("[data-uses]").value),
        libraries: ids, request_tv_library: num(b.querySelector("[data-rtv]")),
        request_movie_library: num(b.querySelector("[data-rmv]")), autoapprove: b.querySelector("[data-auto]").checked,
        email: b.querySelector("[data-mailto]") ? b.querySelector("[data-mailto]").value.trim() || null : null });
      m.close();
      const link = `${location.origin}${r.path}`;
      if (r.emailed) toast(`Invite sent to ${r.emailed_to}.`);
      else if (r.email_error) toast(`The email wasn't sent: ${r.email_error}`, "err");
      const s = openModal({ title: "Invite link", onClose: done, body: html`<p class="muted" style="margin:0 0 10px">${r.emailed ? `Emailed to ${r.emailed_to}. Here it is as well.` : "Send this to them."} It isn't shown again; if it's lost, revoke it and make another.</p>
        <input class="field mono" style="width:100%" readonly value="${link}" data-link>
        <div class="acts" style="justify-content:flex-end;margin-top:12px"><button class="btn" type="button" data-copy>Copy link</button></div>` });
      s.body.querySelector("[data-copy]").addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(link); toast("Copied."); }
        catch { s.body.querySelector("[data-link]").select(); }
      });
    } catch (err) { toast(err.message, "err"); }
  });
}

function libraryAccess(u, done) {
  const cur = access(u);
  const opt = (kind, chosen) => html`<option value="">The default ${kind === "tv" ? "TV" : "Movies"} library</option>
    ${libs.filter((l) => l.kind === kind).map((l) => html`<option value="${l.id}"${chosen === l.id ? raw(" selected") : ""}>${l.name}</option>`)}`;
  const m = openModal({ title: `Library access · ${u.username}`, body: html`<div class="stack">
    <p class="muted" style="margin:0">What ${u.username} sees in Faucet — the sidebar, Home, Calendar, search and every show and movie page. Admins always see everything.</p>
    <label class="check"><input type="checkbox" data-all${cur ? "" : raw(" checked")}><span>Every library</span></label>
    <fieldset class="fset" data-list><legend>Only these</legend>
      ${libs.map((l) => html`<label class="check"><input type="checkbox" data-lib="${l.id}"${!cur || cur.includes(l.id) ? raw(" checked") : ""}><span>${l.name} <span class="muted">· ${l.kind === "tv" ? "TV" : "Movies"}</span></span></label>`)}
    </fieldset>
    <div class="form2">
      <label class="fld">TV requests go to<select class="field" data-rtv>${opt("tv", u.request_tv_library)}</select></label>
      <label class="fld">Movie requests go to<select class="field" data-rmv>${opt("movie", u.request_movie_library)}</select></label>
    </div>
    <p class="muted" style="margin:0;font-size:12.5px">When they can only see one library of a kind, their requests go there even if this is left on the default.</p>
    <div class="acts" style="justify-content:flex-end"><button class="btn line" type="button" data-cancel>Cancel</button>
      <button class="btn" type="button" data-save>Save</button></div></div>` });
  const b = m.body;
  const all = b.querySelector("[data-all]");
  const sync = () => { b.querySelector("[data-list]").disabled = all.checked; };
  all.addEventListener("change", sync);
  sync();
  b.querySelector("[data-cancel]").addEventListener("click", () => m.close());
  b.querySelector("[data-save]").addEventListener("click", async () => {
    const ids = all.checked ? null : [...b.querySelectorAll("[data-lib]:checked")].map((x) => Number(x.dataset.lib));
    if (ids && !ids.length) { toast("Pick at least one library, or tick Every library.", "err"); return; }
    const num = (x) => (x.value ? Number(x.value) : null);
    try {
      await api.put(`/api/admin/users/${u.id}/libraries`, { libraries: ids,
        request_tv_library: num(b.querySelector("[data-rtv]")), request_movie_library: num(b.querySelector("[data-rmv]")) });
      toast(`Saved ${u.username}'s library access.`);
      m.close();
      done();
    } catch (err) { toast(err.message, "err"); }
  });
}
