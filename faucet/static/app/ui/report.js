// "Report a problem" with an episode or movie that's in the library.
import { api } from "../api.js";
import { html } from "../dom.js";
import { openModal } from "./modal.js";
import { toast } from "./toast.js";

const CHOICES = [
  ["video", "Won't play or looks bad"],
  ["audio", "No sound or the wrong language"],
  ["subtitles", "Subtitles missing or wrong"],
  ["wrong", "It's the wrong episode or movie"],
  ["other", "Something else"],
];

// target: { kind: "episode" | "movie", title_id, season?, episode?, label }
export function reportProblem(target) {
  const m = openModal({ title: "Report a problem", sub: target.label, body: html`<div class="stack">
    ${CHOICES.map(([v, l]) => html`<label class="check"><input type="radio" name="pr-cat" value="${v}"><span>${l}</span></label>`)}
    <label class="fld">Anything that would help <span class="muted">(optional)</span>
      <textarea class="field" data-note rows="3" maxlength="300" placeholder="Where it happens, which device…"></textarea></label>
    <div class="acts" style="justify-content:flex-end"><button class="btn line" type="button" data-cancel>Cancel</button>
      <button class="btn" type="button" data-send>Send report</button></div></div>` });
  const b = m.body;
  b.querySelector('[name="pr-cat"]').checked = true;
  b.querySelector("[data-cancel]").addEventListener("click", () => m.close());
  b.querySelector("[data-send]").addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const r = await api.post("/api/problems", {
        kind: target.kind, title_id: target.title_id, season: target.season ?? null, episode: target.episode ?? null,
        category: b.querySelector('[name="pr-cat"]:checked').value, note: b.querySelector("[data-note]").value });
      m.close();
      toast(r.status === "already_reported" ? "You've already reported that. It's still on the list." : "Reported. Thanks — the admin will take a look.");
    } catch (err) { e.target.disabled = false; toast(err.message, "err"); }
  });
}
