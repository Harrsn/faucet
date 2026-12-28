# Changelog

## 2.17.0 — 2026-12-28

### Added

- **Email over SMTP** (Settings → Integrations → *Email*). Works with any
  SMTP service: server, SSL/TLS or STARTTLS, username, password or API key,
  from address and name, and the address links should point to. *Send test*
  tries what is typed without switching mail on. Standard library only; no
  new dependency. Off until a server and from address are saved and *Send
  email* is ticked.
- **Invites by email.** With mail on, *New invite link* has an optional
  "Email the link to" field. The link is still shown to copy.
- **Reset links by email.** The reset dialog offers *Email it to <address>*
  when the account has one.
- **"Your request is ready" by email** to the requester and everyone who
  voted, alongside the push. Members set their address and turn these off
  under Account → *Email*.

### Notes

- The mail password is write-only (never returned by the API), is dropped
  when the server name changes, and is refused over an unencrypted
  connection. Like other connection secrets it is in the settings backup.
- Send failures come back as a plain reason (rejected login, refused
  sender, unreachable server) and never include the password. A failed
  background send shows on the Email card.
- New nullable column `users.email_notify`.

## 2.16.0 — 2026-12-28

### Added

- **Report a problem.** Every episode that is on disk has a flag button, and
  the movie page has *Report a problem*: won't play or looks bad, no sound
  or wrong language, subtitles missing or wrong, wrong episode or movie, or
  something else, with an optional note. Members see their own reports
  under **Problems** in the sidebar and can withdraw an open one.
- **A problems queue for admins** (sidebar → Problems, with a count of open
  reports and a push when one arrives). Each open report shows who sent it,
  the file and the release it came from, and one-click fixes:
  - *Get a different copy*: the file and its sidecars move to
    `_superseded/` (nothing is deleted), the release stays blocklisted, and
    the title goes back on the wanted list, even for a show set to "future
    only" or limited to other seasons. For an episode a hunt starts at once.
  - *Different subtitle* (when an OpenSubtitles key is saved): replaces
    `<video>.<lang>.srt` with the next-best result. Faucet now remembers
    which subtitle files it has used per video, so the same one is never
    handed back.
  - *Close…* as fixed or nothing-to-fix, with a note. The reporter gets a
    push either way. Closed reports can be reopened.
- Fixes are written to the security log (`problem.fix`).

### Notes

- A member can only report titles in libraries they can see, has at most
  10 reports open at a time, and a repeat of the same complaint about the
  same title updates the existing report.
- New tables `problems` and `subtitle_used`, created on first use.

## 2.15.0 — 2026-12-28

### Added

- **Request votes.** Asking for something another member already has
  waiting no longer ends in "already requested": it adds your vote to
  theirs. The request shows `+N`, an admin's waiting list is ordered
  most-wanted first, the request appears under *My requests* for everyone
  who voted, and they all get the "ready to watch" push. A vote never uses
  up a request limit. `POST` / `DELETE /api/requests/{id}/vote`.
- **A request limit per member** (Users → ⋯ → *Request limit…*): the general
  limit, no limit, or a number of their own for the same period. Zero turns
  requesting off for that member (they can still vote). Recorded in the
  security log.
- **Season requests.** Requesting a show with more than one season asks
  *the whole show* or *only some seasons*. An approved season request
  monitors just those seasons: nothing else is hunted, and the request is
  ready once those seasons are in. The show page says which seasons are
  monitored, with *Monitor every season* for admins
  (`POST /api/series/{id}/seasons`).
  - Asking for further seasons (or all) of a show limited this way is a new
    request; approving it widens what is monitored. A show monitored in
    full is never narrowed by a request.

### Changed

- `requests.seasons`, `series.seasons_only` and `users.request_limit` are
  new nullable columns, added on start. Existing shows and requests are
  unaffected (null = everything / the general limit).

## 2.14.0 — 2026-12-27

### Added

- **Subtitles from OpenSubtitles** (Settings → Integrations → *Subtitles*).
  With an API key saved and *Fetch missing subtitles automatically* on,
  Faucet finds library files with no subtitle beside them in your
  languages, fetches one, and saves it as `<video name>.<lang>.srt`, which
  Plex picks up as an external subtitle (the folder is rescanned at once
  when Plex is connected). *Fetch a few now* runs a pass on demand.
  - Gentle on the daily download limit: 3 files per check
    (`SUBTITLE_MAX_PER_RUN`), newest first; when OpenSubtitles says the
    day's downloads are used up, nothing is tried until the reset time it
    gives. Adding your account's username and password raises the limit.
  - A file with nothing available is retried a week later, three times at
    most. A file that already has a subtitle beside it (`.en.srt`,
    `.English.srt`, `.en.forced.srt`…) is never asked about.
  - The best match is a human-made subtitle over a machine-translated one,
    then a regular one over hearing-impaired, then the most downloaded.
  - The key and password are write-only, like the other keys. Only download
    links on OpenSubtitles' own domains are followed, and a file over 2 MB
    is refused.
  - Faucet can't see subtitle tracks inside a video file, so a file with
    embedded subtitles still gets an external one.
  - `GET/PUT /api/subtitles`, `POST /api/subtitles/test`,
    `POST /api/subtitles/run`.

## 2.13.0 — 2026-12-27

### Added

- **Plex watchlist sync** (Settings → Integrations → Plex → *Watchlist*).
  Switch on *Monitor what I add to my Plex watchlist* and bookmarking a
  title in any Plex app makes Faucet monitor it, as if it had been added
  here. Off until switched on; *Sync now* reads the list on demand either
  way.
  - It is the watchlist of the Plex account the token belongs to, read from
    plex.tv (so Faucet needs outbound internet for it).
  - Each title is acted on once: remove it from Faucet while it's still
    bookmarked and it isn't added again.
  - Up to 10 titles are added per pass (`WATCHLIST_MAX_PER_SYNC`), so a long
    existing watchlist arrives over a few checks, not all at once.
  - Titles are matched by TMDb id, falling back to the item's Plex metadata
    and then a title-and-year search; anything unmatched is counted and
    left alone. A failed read is shown in Settings and never stops a tick.
  - `PUT /api/plex/watchlist`, `POST /api/plex/watchlist/sync`; `watchlist`
    on `GET /api/plex`.

## 2.12.0 — 2026-12-27

### Added

- **Notifications on your devices** (Account → *Notifications on this
  device*). Turn them on in any browser, or in the installed app, and
  Faucet tells you:
  - when something you asked for is approved, declined, or ready to watch;
  - if you're an admin, when a request or a new account is waiting.

  Each browser and device is switched on separately; *Send a test* checks
  it. On an iPhone or iPad, Faucet has to be added to the Home Screen first.
  - No new dependency: VAPID (RFC 8292) and message encryption (RFC 8291)
    are done with `cryptography`, which passkeys already use. The server's
    key pair is made on first use. Messages are encrypted to the browser, so
    the push service relays bytes it can't read.
  - A subscription's address comes from the browser and Faucet then posts
    to it, so only the real push services are accepted (Google, Mozilla,
    Apple, Microsoft; https, default port): a member can't aim Faucet at an
    address inside your network.
  - A device the push service says is gone is forgotten; up to 10 devices
    per account; subscriptions are left out of database backups and removed
    with the account.
  - `GET /api/me/push`, `POST /api/me/push/subscribe`, `/unsubscribe`,
    `/test`.

## 2.11.0 — 2026-12-27

### Added

- **Collections.** A movie that belongs to a TMDb collection shows it on its
  page: every film in release order, which are on disk, which are wanted and
  which aren't here, each one that is here linking to its own page. Admins
  get *Monitor the other N*, which monitors the missing films (ones not
  released yet included) with the same quality profile. Members only learn
  about films in libraries they can see. A TMDb outage leaves the strip
  off rather than breaking the page. `GET /api/movies/collections/{id}`,
  `POST /api/movies/collections/{id}/monitor`; `collection` on the movie
  detail response.

## 2.10.0 — 2026-12-27

### Added

- **The hunt looks for what's being watched first.** With Plex connected,
  the next three missing episodes after the last one watched, for any show
  watched in the last 30 days, go to the front of the hunt queue — ahead of
  the rest of the backlog, even if they have been searched before. Only
  missing episodes jump the queue, not quality upgrades. On by default;
  Settings → Hunting → *Look for what's being watched first*
  (`HUNT_WATCHING_FIRST`; `WATCHING_ACTIVE_DAYS`, `WATCHING_AHEAD`).
- **Watched movies** (Settings → Maintenance, with Plex connected): movies
  watched more than 30 days ago (*List watched movies for cleanup after*),
  biggest first, with what they'd free. Tick some and *Retire selected*:
  the file and its subtitles move to `_superseded/` beside the library,
  exactly as retired duplicates do, and the movie stops being monitored so
  it isn't downloaded again. Nothing is ever removed on its own, and
  "watched" is the one Plex account Faucet is connected to: it can't see
  what anyone else has watched. `GET /api/library/watched`,
  `POST /api/library/watched/retire`.

## 2.9.0 — 2026-12-27

### Added

- **Seed before removing** (Settings → General → *Downloads*). *Remove
  torrents once sorted* used to mean the moment a download was filed, so
  nothing was ever seeded. Set *seed first, to a ratio of* and/or *or for …
  hours* and a sorted torrent is kept in the client and removed, with its
  data, when it reaches either goal, whichever comes first. Both at 0 (the
  default) is the old behaviour, so nothing changes on upgrade.
  - While a goal is set the sorter never moves a release into the library,
    whatever `MEDIASORT_MODE` says: it hardlinks where the filesystem allows
    and copies otherwise, so the torrent keeps its data. A copied release
    takes its space twice until it is removed.
  - Only cleanly sorted downloads are held. Anything quarantined or flagged
    as suspicious is removed at once, as before.
  - The catch-up sweep leaves held releases alone, and holds the torrent of
    any release it files that the hook missed.
  - Clearing the goal removes whatever is being held on the next tick;
    turning *Remove torrents once sorted* off leaves it in the client.
  - Activity shows "filed, now seeding", and the removal says what was
    reached ("seeded to a ratio of 2.1", "seeded for 48 h").

## 2.8.0 — 2026-12-27

### Added

- **Requests become "Available".** A request stayed "Approved" forever,
  whether or not anything had arrived. Every scheduler tick now checks
  approved requests: a movie is available once its file is in the library;
  a show once it has at least one episode and nothing that has aired is
  still missing (pending quality upgrades don't hold it back). The requester
  sees a badge on **Requests** in the sidebar and a *new* tag on the title
  until they've looked. `POST /api/requests/seen`; `requests_badge` on
  `/api/nav`.
- **"Request ready" notifications.** A new notification event, *available*
  (Settings → Integrations → Notifications; off until ticked), sends the
  title, with its poster on Discord, and who asked for it.
- **Request limits** (Settings → General → *Requests*): how many requests
  each member can make in any number of days (7 by default). 0, the
  default, means no limit, so nothing changes on upgrade. Admins aren't
  limited; declined requests, and titles already in the library or already
  requested, don't count. Over the limit the request is refused (HTTP 429)
  with when the next one opens up, and the Requests page shows what's left.
  `quota` on `GET /api/requests`.
- Admins see the number of requests waiting for a decision as a badge on
  **Requests** too.

## 2.7.0 — 2026-12-27

### Added

- **Invite links** (Settings → Users & requests → *Sign-ups & invites*).
  Create a link for someone; they pick a username and password and are
  signed in straight away as a member — no approval step — already limited
  to the libraries you chose, with their "requests go to" libraries and
  auto-approval set. A link works once by default (up to 50 times), expires
  (1–90 days, 7 by default) and can be revoked. Only a hash of it is stored,
  so it is shown once. Invites never create admins. If every library a
  limited invite named has since been deleted, the new account is created
  disabled rather than seeing everything. `GET/POST /api/admin/invites`,
  `DELETE /api/admin/invites/{id}`, `POST /api/auth/invite/check`.
- **Sign-ups can be closed.** *Let anyone request an account from the
  sign-in page* is still on by default (nothing changes on upgrade); turn it
  off and an invite is the only way in — the sign-in page drops "Request an
  account" and `/api/auth/register` answers 403. The first account on a new
  install is always allowed. `PUT /api/admin/registration`.
- **Where you're signed in** (Account). Every browser and device signed in
  to your account — which it is, its address, when it signed in and was
  last active — with *Sign out* for each and *Sign out everywhere else*.
  Admins get *Sign out everywhere…* per user on the Users page.
  `GET /api/me/sessions`, `DELETE /api/me/sessions/{id}`,
  `POST /api/me/sessions/revoke-others`,
  `POST /api/admin/users/{id}/sessions/revoke`.
- **Security log** (Settings → Users & requests): sign-ins and how (password,
  code, recovery code, passkey), failed sign-ins and wrong two-factor codes
  for accounts that exist, sign-outs, password and two-factor changes,
  passkeys, sessions ended, and everything an admin does to accounts,
  invites and the sign-up setting — who, to whom, from which address.
  Filterable. Each user sees their own account's recent activity on their
  Account page. Kept 180 days (Settings → Maintenance → *Keep the security
  log for*) and capped at 50,000 rows. Passwords and tokens are never
  recorded. `GET /api/admin/audit`.

### Changed

- *Add user* accepts only real roles and statuses (it stored whatever it
  was sent).
- The sign-in page's background passkey offer no longer shows "This is an
  invalid domain" when Faucet is opened by IP address.

## 2.6.1 — 2026-12-27

### Security

- **Sign-in no longer tells real usernames from made-up ones by response
  time.** A username that doesn't exist was meant to cost the same bcrypt
  check as a wrong password, but the placeholder hash wasn't a valid one, so
  bcrypt rejected it instantly: ~5 ms against ~240 ms for a real account. It
  is now a real hash.
- **Wrong two-factor codes count against the account.** They only counted
  against the caller's address, and a correct password reset the account's
  failure count before every batch of guesses, so the account lock could
  never trip on them. Now a wrong code counts like a wrong password, the
  count is cleared only by a completed sign-in, and each password step is
  good for five wrong codes (`MFA_TICKET_MAX_FAILED`) before the password
  has to be entered again.
- **Discover respects library access.** A member limited to some libraries
  saw the "in library" badge (and the internal id) on titles held in
  libraries hidden from them.
- TMDb lookups members can call (`/api/meta/details`, `/api/meta/search`)
  accept only `tv`, `movie` (and `multi` for search): the kind is part of
  the cache key, so a free-form one let any member write unlimited cache
  rows.

### Fixed

- **Passwords longer than 72 bytes returned an error page** on register,
  change password, reset and "add user": bcrypt 5 (what the pinned
  dependencies install) raises on them where older versions silently used the first 72 bytes. They are
  now refused with a clear message, and a long password set before the pin
  signs in again (it is checked against its first 72 bytes, as it was
  hashed).
- **A failed Gotify or webhook notification is reported as failed.** The
  response status was never checked, so *Send test* said "sent" to a 404.
- Tests: the file-browser test kept its settings in the default `/config`
  when the suite ran as root, which broke the next run.


### Added

- **Install Faucet as an app.** A web app manifest and icons (a regular one,
  a maskable one Android crops to its own shape, and an Apple touch icon)
  make it installable: *Add to Home Screen* on a phone, or the install
  button in Chrome/Edge — it opens full-screen with its own icon, and
  long-pressing the icon offers Calendar, Requests and Activity. A small
  service worker serves the content-hashed scripts, styles and icons from a
  cache (each deploy gets a fresh one) and shows an "offline" page instead
  of the browser's error when the server can't be reached; the API is never
  cached. `GET /manifest.webmanifest`, `GET /sw.js`.

## 2.6.0 — 2026-10-12

### Added

- **Hard-to-find episodes get found.** Old episodes are often only on
  releases with a seeder or two — below a quality profile's minimum — so
  every search found them and turned them all down, indefinitely (most of
  American Dad's missing seasons 2–10 episodes). Once an episode aired at
  least 7 days ago and has been searched 4 times without a grab, the hunter
  accepts releases down to 1 seeder. Better-seeded releases still win, a
  grab that never starts is dropped and blocklisted by the stall handler,
  and upgrades are never relaxed. Grab history notes "long-missing, accepted
  down to 1 seeder". Settings → Hunting → *Hard-to-find episodes* (on by
  default; thresholds adjustable).
- **Preferred-format rules** in quality profiles (Settings → Quality
  profiles → *Formats*): codec (prefer HEVC/x265 for smaller files or
  H.264/x264 for players that can't decode HEVC, or either *only*), HDR
  (prefer, avoid or never), preferred release groups, never-from groups, and
  never-with words (`HC`, `KORSUB`, `DUBBED`…, whole words only). "Prefer"
  ranks a release higher — enough to beat a better source, never a better
  resolution; "only"/"never" refuses the rest with the reason shown in
  release search and the hunt log ("format rules"). Releases are now parsed
  for codec, HDR and release group. `formats` on `/api/profiles`.
- Episode-order mapping was dropped from the plan: TMDb and TVDB number all
  399 American Dad episodes identically — its gaps were thin seeding, which
  the change above addresses.

## 2.5.0 — 2026-10-11

### Added

- **Plex** (Settings → Integrations → Media server · Plex): address and
  token (write-only), with *Test*. When the hook or the sweep files a
  download, Faucet asks Plex to scan **just the folders that changed**, so
  new episodes and movies appear in Plex within seconds — Plex can't watch a
  network share for changes itself, so until now they waited for its next
  scheduled scan. Each Faucet library is paired with a Plex library and the
  path Plex sees it at, automatically by matching folder names (exact case
  and the shallower path win ties; a true tie pairs nothing), or by hand,
  including "don't pair". *Scan now* per library, and the last scans with
  any errors. Plex being down never fails a sort. Windows Plex paths work.
  `GET /api/plex`, `POST /api/plex/test`, `PUT /api/plex/pairs`,
  `POST /api/plex/scan`.
- **Watched status from Plex.** Every 30 minutes (and on *Sync now* in the
  Plex card) Faucet reads what's been watched in every paired Plex library,
  matched to Faucet's shows and movies by TMDb id (folder names don't
  matter). Show pages mark watched episodes and count them per season;
  movie pages show *Watched* (×n). It mirrors Plex, so un-watching there
  clears it here. It's the watch history of the Plex account the token
  belongs to. `POST /api/plex/watched/sync`.

## 2.4.0 — 2026-10-11

### Added

- **Two-factor sign-in with an authenticator app** (TOTP: Bitwarden,
  1Password, Google or Microsoft Authenticator). Set it up from **Account**
  (click your name in the sidebar): scan a QR code, confirm a code, save ten
  one-time recovery codes. Sign-in becomes password → code; a recovery code
  works in place of a code (each once). Codes can't be replayed, wrong ones
  count toward sign-in throttling, and setting up or changing it needs the
  password.
- **Required for admins.** An admin without it can sign in but only reach
  the setup page until it's on (`FAUCET_REQUIRE_ADMIN_2FA=0` to turn the
  requirement off). Optional for members.
- Admins can reset someone's two-factor (Users & requests → ⋯ → Reset
  two-factor) for a lost phone; locked out yourself, on the server:
  `docker exec faucet python -m faucet.mfa disable <username>`.
- **Account page**: two-factor and password in one place.
- **Passkeys.** Account → Passkeys → *Add a passkey* (password first), then
  sign in with Face ID, Touch ID, Windows Hello, a security key or a
  password manager's passkey: *Sign in with a passkey* on the sign-in page,
  or pick it from the username field's autofill — no password, no code.
  The device verifies the person (biometric or PIN, required), so a passkey
  is both factors. Faucet checks the origin (phishing-resistant), a
  one-time, five-minute server challenge and the signature counter, and
  refuses devices that can't verify the user. Account lists each passkey
  (synced or single-device, last used) to rename or remove; an admin's
  *Reset two-factor & passkeys* removes them for a lost phone. Admins
  still need authenticator codes set up — passkeys sit on top.
  `POST /api/auth/passkey/options`, `POST /api/auth/passkey`,
  `GET/POST /api/me/passkeys`, `POST /api/me/passkeys/options`,
  `PATCH/DELETE /api/me/passkeys/{id}`. New dependency: `webauthn` (Duo's
  py_webauthn), pinned with its own dependencies.

- **Grab history** (Activity → Grabs): every grab of the last 30 days —
  automatic, season pack or manual — with the show or movie it was for,
  tracker, seeders and size, *why it was picked* (for automatic grabs: how
  many releases were found, how many survived, and what was skipped — e.g.
  "picked from 4 of 11 found; skipped 2 wrong show, 5 too few seeders") and
  what became of it: done, a problem (stalled, failed, flagged, couldn't be
  added), removed, or still downloading. Filterable. `GET /api/grabs`.
- **Blocklist** (Activity → Blocklist): every release Faucet won't grab
  again, "Went wrong" first (stalled, failed, flagged), with *Allow again*
  for one blocked by mistake. `GET /api/blocklist`,
  `DELETE /api/blocklist/{id}`.

### Changed

- **Dependencies are pinned, with hashes.** The ranges moved to
  `requirements.in` / `requirements-dev.in`; `requirements.txt` and
  `requirements-dev.txt` are compiled from them (`uv pip compile --universal`,
  valid on Python 3.10–3.12) with exact versions and hashes, and the image and
  CI install with `--require-hashes`. A rebuild can no longer pick up a new
  major release on its own (2.3.0's image had silently moved to Starlette
  1.x); CI fails if the lock files drift from the `.in` files, and
  Dependabot proposes upgrades (pip weekly, the base image weekly, Actions
  monthly) as pull requests.

### Fixed

- A sign-in page loaded before two-factor existed sent the password, took
  "now enter your code" as success, and bounced back to itself in a loop.
  The sign-in page now tells the server it knows the code step; an older
  page signing in to a two-factor account gets "Faucet was updated —
  refresh this page to sign in" instead.
- CI's lock-file check re-resolved dependencies from scratch, so it failed
  whenever any library published a new release (pydantic 2.14.1 did, a day
  after pinning) even with nothing changed. It now resolves starting from the
  committed locks and only fails when a `.in` file was edited without
  regenerating its lock.
- **⋯ menus were cut off** inside lists with rounded corners (Settings →
  Users & requests). Menus now float above the page and open upward when
  there isn't room below.
- A two-factor test could fail about one run in ten (it asked for "the same"
  code again after enough time to roll into the next 30-second step); it
  now replays the exact code it used.
- The code field's auto-submit only works on the code step: a password
  manager filling the (hidden) field as the page loads no longer submits the
  form. Its listeners were also being attached inside `render()`.
- If the sign-in script ever fails to run, the browser's own form submit is
  a POST (the password can't end up in the address bar) and leads back to
  the sign-in page with a "try again" message.

## 2.3.0 — 2026-10-11

### Added

- **Per-user library access.** An admin can limit a member to some
  libraries (Settings → Users & requests → ⋯ → Library access): the
  sidebar, Home, Calendar, search, the TV and movie lists and every show and
  movie page then only show those — enforced by the server, which answers
  404 for anything hidden. A member's approved requests are filed into
  their "requests go to" library (or, when they can see only one library of
  a kind, that one). Requesting a title that's already in a library they
  can't see says so without revealing where. Admins always see everything;
  members with no limit see everything, as before.
  `PUT /api/admin/users/{id}/libraries`.
- **Calendar feed.** Calendar → "Subscribe on your phone" creates a private
  link (`/cal/<token>.ics`) for Apple, Google or Outlook calendars: every
  episode of your shows from two weeks back to three months ahead as an
  all-day event, refreshing every few hours, limited to the libraries you
  can see. Only a hash of the link is stored, so it's shown once; making a
  new one revokes the old, and a disabled account's link stops working.
  `GET/POST/DELETE /api/me/calendar`.
- **Alerts.** Faucet tells you when something needs attention — once when
  it starts, once when it clears — through your notification targets, and
  shows it on Home while it lasts: an indexer failing every search for an
  hour, a library's (or the downloads folder's) disk under 10% free, the
  download client not answering for 10 minutes, the same episode or movie
  stalling three times in a day, and Faucet restarting after an unclean
  exit (killed, out of memory, power loss — not a deploy). Each check and
  its threshold is in Settings → Integrations → Alerts, with "Check now".
  Checks run every five minutes. `GET /api/alerts`, `POST /api/alerts/check`.

## 2.2.1 — 2026-10-11

### Changed

- **New icon**: the app's gold drop on a dark tile, as the browser favicon
  and the README logo. The favicon is served from the content-hashed
  `/app/<version>/` path like the UI modules, so a new icon shows on the next
  load instead of after the browser's (and Cloudflare's) favicon cache
  expires; `/favicon.svg` and `/static/favicon.svg` still work.

## Unreleased (documentation, shipped with 2.2.1)

### Changed

- **New README**, with new screenshots (shot list in `docs/screenshots/`).
- **The bundled `docker-compose.yml` uses one data mount** (`./data` → `/data`,
  with `media/` and `torrents/` inside) for Faucet and Transmission, so a
  finished download moves into the library by rename instead of a full copy.
  `.env.example` is cut down to what the environment is still for
  (`SESSION_SECRET`, compose paths, proxy and sign-in hardening, operations);
  everything else is set in the setup wizard. Existing installs keep their own
  compose files and are unaffected.
- `docs/HOOKS.md` points at `deploy/cascade-hook-wrapper.sh` and path mappings;
  the old path-rewriting `docs/faucet-hook-wrapper.sh` is gone.

## 2.2.0 — 2026-10-11

### Added

- **Every library is its own section in the sidebar**, like Plex: "TV
  Shows", "Mamaw's Shows", "Movies", "Mamaw's Movies", each with its title
  count, each opening a grid of only that library's titles (filters and sort
  remembered per section). A title belongs to the library it's filed into, so
  a relative's shows no longer mix into yours. Show and movie pages put their
  library in the breadcrumb and highlight its section; the sidebar updates
  when a title's "Save to" changes or a library is added. Members see the
  same sections. `GET /api/nav`; `/api/series` and `/api/movies` carry each
  title's library.

## 2.1.0 — 2026-10-11

### Added

- **Each show and movie has a library it's filed into** ("Save to", like
  Sonarr/Radarr root folders) — for a separate collection such as a
  relative's own Plex libraries. Titles whose files live in a non-default
  library are assigned to it automatically (shows by their linked folder,
  movies by their file); a choice made by hand is never overridden. The
  completion hook and sweep route each finished download to its title's
  library; anything unmatched or ambiguous goes to the defaults.
  `POST /api/series/{id}/library`, `POST /api/movies/{id}/library`.
- **Import titles per library** (Settings → Libraries): adopt one
  library's shows or movies without touching the rest of what's on disk, and
  choose what happens next — just track them, get new episodes, or hunt the
  back catalogue. `POST /api/libraries/{id}/import`,
  `GET /api/libraries/import`.

## 2.0.2 — 2026-10-11

### Fixed

- **Every finished download was copied into the library over the network.**
  Inside the container `/downloads` and `/library` are separate bind mounts
  (even of the same NAS share), so the sorter's rename failed and it fell
  back to copy + delete — gigabytes through the share, with Transmission's
  RPC stalling meanwhile. Faucet now shows, per library, whether moves are an
  **instant rename** or a **copy**, read from the kernel's mount table
  (Settings → Libraries and → Path mappings), so libraries and downloads can
  be put on one mount.

### Added

- **Finished downloads folder** setting (`COMPLETE_DIR`, Settings → Path
  mappings): where completed downloads land as Faucet sees it. `DOWNLOAD_DIR`
  stays what Faucet tells the *client*; it used to double as both.
- **Re-pointing a library keeps what Faucet knows** when the new folder is
  the same one through another mount (`/library/tvshows` →
  `/nas/media/tvshows`): every file record and show-folder link is carried
  over, so nothing is rescanned or re-hunted. A genuinely different folder
  drops the old folder's records and is scanned fresh.
- `deploy/cascade-hook-wrapper.sh` hands Faucet the path as Transmission
  reports it; Settings → Path mappings translates it.

## 2.0.1 — 2026-10-10

### Fixed

- **Home and Activity could take a minute or more to load.** They asked the
  download client for its transfer list inside the request. Transmission
  answers RPC on the thread that does its disk I/O, so while a finished
  download was being copied onto the NAS the page waited out the client
  timeout (90s on this install). The list now comes from a background
  poller (every `TRANSFERS_POLL_SECONDS`, 5; at most a 10s wait per poll;
  idle after a minute without readers): pages read the last good list
  instantly and say so when the client is slow. Grabs and pause / resume /
  remove trigger an immediate refresh. A cold cache (just after a restart)
  wakes the poller at once instead of letting the first page wait out its
  interval.

## 2.0.0 — 2026-10-10

A new interface and a new configuration model. **Upgrading:** settings that
lived in `faucet.env` or the environment are imported into the database on
first start and the environment is ignored for them afterwards (a startup
warning names any it skips); `/classic` is gone.

### Added

- **First-run setup.** A fresh install opens on "Welcome to Faucet": create
  the admin account, then a guided setup — libraries, download client, path
  mapping, indexer, TMDb, and importing what's already on disk (in the
  background; big libraries take minutes). Any step can be skipped or
  finished later, and everything is changeable in Settings afterwards.
  Existing, configured installs never see it.
  `GET /api/setup/state`, `POST /api/setup/import`, `POST /api/setup/complete`.
- **New sign-in page** in the app's design: sign in, request an account,
  set a password from a reset link.
- **Fix location** for movies in the new UI: point a movie at a file Faucet
  didn't recognise, from a file picker.

### Removed

- **The classic UI (`/classic`).** Everything it did is in the new UI, except
  the file browser's move/mkdir tools and the legacy Auto-grab query
  subscriptions page (their APIs remain; existing subscriptions still run).

### Security

- **Strict script policy:** `script-src 'self'` — no inline script anywhere,
  so an HTML-injection bug can't run script. A test fails the build if any
  page carries an inline `<script>` or `on…=` handler.

- **New UI, step 4a: the remaining pages.** **Discover** (TMDb lists as
  rails for TV and movies; titles you have link to their page, the rest
  get Monitor or Request on the card), **Calendar** (last week and the
  next three, by day, filterable), **Requests** (members see theirs; admins
  approve, decline or delete, waiting first), **Activity** (live downloads
  with pause / resume / remove, history, event log) and **Wanted** (every
  title the hunter is after, what's due now and when each is searched
  next). Nothing in the new UI opens the classic one any more.
  `GET /api/wanted/summary`.

- **New UI, step 3b: the rest of Settings.** **General** (default audio
  language and quality profile, plus everyday behaviour), **Quality
  profiles** (list and editor), **Users & requests** (approve, disable,
  roles, auto-approve a member's requests, password-reset links, create
  accounts), **Hunting**, and **Maintenance & backup** (database size and
  backup, duplicate files and retiring them, retention). Settings no longer
  sends anything to the classic UI.
- **Behaviour settings live in the store.** The hunting, retry, stall,
  search, refresh and retention values that were environment variables are
  edited on those pages, validated against sensible ranges, and apply on
  the next scheduler tick without a restart. Values set in the environment
  are imported once (an existing store adopts them on first start of this
  version); after that the environment is ignored for them, with a warning.
  `GET/PUT /api/settings/tunables`.

### Changed

- Quality profiles are validated (known resolutions and sources, sane
  ranges, a real language code). Deleting one moves its shows and movies to
  the default profile, clears it as the default if it was, and the last
  profile can't be deleted. `GET /api/profiles/options`.
- The create-account form tells password managers to keep out (Bitwarden
  used to fill the admin's own credentials into it).
- `deploy/stack.yml` drops `HUNT_MAX_ACTIVE`, `HUNT_MAX_PER_RUN` (they were
  the defaults) and the unused `DEFAULT_LANGUAGE`.

- **New UI, step 3a: Settings.** A full Settings page with its own section
  list. **Libraries**: library cards (folder, file count, last scan,
  unreachable / read-only warnings), add and edit with a folder picker over
  the container's mounts, remove, scan all; and **Show folders**: every show
  folder with the show it's linked to — link or relink by hand, or monitor
  a show from TMDb and link it in one step. **Integrations**: Jackett (with
  per-indexer health over 24h and Probe now), download client, TMDb, and
  notifications — each with a live Test. **Path mappings**: edit the table
  and translate a test path. Sections not moved yet open the classic UI.
- `GET /api/libraries/browse`, `GET/PUT /api/settings/notifications`,
  `POST /api/settings/notifications/test`, `POST /api/settings/test-tmdb`.

### Changed

- **The app title is fixed: Faucet.** `APP_TITLE` is no longer a setting;
  a stored value is ignored.
- **Notification targets are write-only**, like keys and passwords: the
  API shows each one's service and host, never the webhook path or token.
  The classic settings form no longer edits them (so it can't blank them).

### Fixed

- **A deploy could leave browsers on the previous UI for hours.** Cloudflare's
  Browser Cache TTL rewrote the modules' `no-cache` to `max-age=14400`, so
  6.2 shipped while browsers kept running 6.1's JavaScript (TV Shows still
  opened the classic page). The shell now loads every module and stylesheet
  from `/app/<content hash>/…`: each deploy that changes the UI gets new
  URLs, cached forever; an old page left open across a deploy keeps working.

### Added

- **New UI, step 2: TV Shows and Movies.** Poster grids with filters
  (missing, complete, continuing, ended, not monitored / on disk, wanted,
  upgrading), sort and a title filter. Show pages: backdrop header, genres
  and status, completion, Hunt missing, monitor mode and quality profile,
  Fix match and Remove in a ⋯ menu; season cards; episode rows with TMDb
  stills, air dates and a status each (on disk / downloading / missing with
  the next search time / unaired / not monitored); per-episode and
  season-pack release search; Hunt log and Files tabs. Movie pages: what's
  on disk (quality, source, size, path), what the hunter is doing, release
  search, hunt log. `GET /api/series/{id}/detail`,
  `GET /api/movies/{id}/releases`, `POST /api/movies/{id}/grab`.
- Home groups a season pack into one card ("S02 · 7 episodes") that opens
  the show at that season; chips on posters are opaque; "still hunting"
  never shows 100% while something is wanted.

### Fixed

- Episode stills: seasons cached before stills were kept are re-fetched,
  and pages read stills from the cache only (missing ones are fetched in
  the background) so Home and show pages never wait on TMDb.
- The Shows list counts aired, non-special episodes — the same total the
  show page shows.

- **New UI, step 1 (Direction A).** A sidebar shell (Library · Browse ·
  Manage — members see only the first two), a ⌘K / `/` search palette
  (your library instantly, TMDb with one-click Monitor or Request, and for
  admins releases across every indexer on demand), and a new Home: the
  newest arrival as a hero with its backdrop, then rails — recently added
  episodes with TMDb stills, downloads (live), movies, and shows still
  being hunted — with arrow buttons instead of a bare scrollbar. Native
  ES modules, no build step, no dependencies; every value is escaped by the
  one template helper that touches the DOM. Works on phones (drawer menu).
  `GET /api/home`.
- **The previous UI stays at `/classic`** while the rest is rebuilt; pages
  the new UI doesn't have yet open there (deep links such as
  `/classic#show/12`).

- **Libraries.** Folders Faucet scans and files into are records
  (`name`, TV or Movies, folder, which one new downloads go to) instead of
  the fixed `LIBRARY_ROOT/tvshows` + `LIBRARY_ROOT/movies`. An existing
  install starts with exactly those two (they keep following
  `LIBRARY_ROOT` until edited), so nothing moves. Add as many as you like,
  anywhere the container can see; they can't nest. The scanner walks all of
  them; a library whose folder is unreachable keeps its rows instead of
  "losing" its files. The hook and sweep hand the sorter the default
  libraries. Removing a library never touches files.
  `GET/POST /api/libraries`, `PATCH/DELETE /api/libraries/{id}`,
  `POST /api/libraries/scan` (background).
- **Show folders are linked to series by id.** A folder is matched to a
  series once — automatically when the names agree (year tags and
  punctuation ignored; ambiguous names are left for you), or by hand — and
  every file in it is stamped with the series. Ownership checks use the
  link first and fall back to name matching only for unlinked folders, and
  a folder linked to one series never counts for a similarly-named other.
  A renamed TMDb title no longer un-owns a show. Manual links win and
  survive rescans. `GET /api/libraries/folders`,
  `PUT /api/libraries/{id}/links`.
- **Path mappings** between the download client's paths and Faucet's
  (`/mnt/nas/torrents` → `/nas/torrents`). The completion hook maps a path
  it can't see, so the host wrapper no longer has to rewrite paths.
  `GET/PUT /api/path-mappings`, `GET /api/path-mappings/test`.

### Changed

- The dashboard's episode count is canonical episodes owned (as the Shows
  page counts them), not every file whose folder resembles a monitored show.
- "Settings imported…" is logged once logging is up (it was lost before).

- **Settings live in the database.** Connections, paths, behavior and
  notifications are stored in `cascade.db` (now mode 0600) instead of
  `faucet.env`. On first start every value from the old file — or from the
  environment — is imported once and the file is renamed
  `faucet.env.imported`; after that the database is the only source and an
  environment value for a setting is ignored with a startup warning. This
  ends the "changed it in compose, nothing happened" layering, and is the
  base for the setup wizard.
- **TV searches skip movie-only indexers and vice versa**, from the
  categories in each indexer's caps.
- **Stragglers don't hold a search.** Once most indexers have answered, the
  rest get `SEARCH_STRAGGLER_SECONDS` (10) more and are then left behind
  (they finish in the background). A cold Cloudflare solve used to make
  every search take 12s for no results.
- **Indexer health shows each indexer over 24h**: searches, average and
  p95 latency, results per search, empty and failed counts, and flags an
  indexer that never returns anything.

- **Every indexer is searched on its own, in parallel.** Jackett's aggregate
  `all` endpoint made each search as slow as the slowest indexer (a
  Cloudflare challenge being solved held up every result) and failed the
  whole search when one indexer timed out. Each configured indexer is now
  queried directly, all at once, with its own `SEARCH_TIMEOUT` (60s); a slow
  or broken one costs only its own results, reported per search ("8
  indexers searched, 1 failed" in the interactive search).
- **Structured queries.** Using each indexer's Torznab caps: `tvsearch` with
  `season`/`ep` (and TVDB/IMDb/TMDb id when the indexer supports it),
  `movie` by IMDb id; text-only indexers get the classic "Title S01E02" /
  "Title Year". TV searches are limited to TV categories and movie
  searches to movie categories. External ids come from TMDb (cached 30
  days).
- Results from several indexers are merged by info-hash, keeping the
  best-seeded copy.
- The indexer list (1h) and caps (24h) are cached; the indexer probe and a
  Jackett settings change refresh them.

## 1.6.1 — 2026-10-10

### Fixed

- **Indexer links that redirect to a magnet now add.** Jackett's download
  link for a public tracker answers `302 Location: magnet:?…`; following
  that with `requests` raised "No connection adapters were found", so the
  grab failed. Trackers whose results carry no magnet URL (EZTV and 1337x
  among them) could never be grabbed from. Redirects are now followed by
  hand for Transmission and Deluge, and a response that isn't a torrent
  file is refused instead of being sent to the client.
- **A failed add backs the want off** like a fruitless search. It used to be
  retried every tick, writing a `grab_failed` history row each time —
  38,731 rows (50 MB of the 53 MB database) in September.
- **History retention**: `HISTORY_DAYS` (365), and `HISTORY_FAILED_DAYS` (14)
  for failure noise; title/detail capped at 500 characters. The first tick
  after upgrading removes the backlog and the daily VACUUM reclaims it.

## 1.6.0 — 2026-10-10

Full-repo review: hunt correctness, security hardening, ops visibility.

### Added

- **Database backup** from Settings → Advanced: a consistent online copy of
  `cascade.db` (SQLite backup API) with sessions, reset tokens and the TMDb
  cache left out. The same panel shows the database size and its largest
  tables. `GET /api/settings/backup`.
- **`/metrics`** in the Prometheus text format, no client library: wants by
  status/reason, library counts, history and hunt outcomes over 24h, search
  results/latency, per-indexer probe status, disk free, DB size, last cycle.
  Bearer `METRICS_TOKEN` or an admin session; 404 when neither is set up.

- **Hunt log.** Every hunt attempt is recorded: query, how many results the
  indexer returned, how many were rejected and why (already tried, wrong
  title, pack, not an upgrade, seeders, size, resolution, cam, language),
  what was grabbed (tracker, seeders) and when the next search is due.
  "Hunt log" on show and movie pages; the per-episode search modal shows
  the episode's want state and last attempt. `GET /api/wanted/log`.
- **Indexer health** (Dashboard → Services → indexer health). Per-search
  telemetry over 24h (latency, failures by kind, results per tracker); a
  per-indexer probe that queries each Jackett indexer on its own — the
  aggregate endpoint waits for the slowest one, so a single hung tracker
  shows up as timeouts on every search — daily and on demand; and hunter
  grab outcomes per tracker (stalled vs completed).
- **Duplicate copies** are recorded by the scanner, listed in the scan
  report with their size, and can be retired to `_superseded/` (reversible,
  same folder layout). They are no longer re-parsed on every scan.
  `GET /api/library/duplicates`, `POST /api/library/duplicates/retire`.

### Changed

- **Jackett's own error text** is shown in the indexer probe, the hunt log and
  search errors ("eztv: Challenge detected but FlareSolverr is not
  configured") instead of "400 Client Error: Bad Request".
- **The indexer probe allows for FlareSolverr**: 60s per indexer, two at a
  time, and it runs in the background (the UI polls) — a full probe can
  outlast a reverse proxy's request timeout.
- **Housekeeping each tick**: expired TMDb cache rows are pruned, the
  database is VACUUMed (at most daily) when mostly free pages,
  `events.jsonl` rotates at 5 MiB, and Activity reads only the end of it.
- **The sweep logs a leftover it can never sort once**, not every tick.
- **Lint is enforced**: ruff (pinned) with a correctness rule set runs on
  `faucet/` and `tests/` and fails CI.
- **Ranking favours live swarms.** Seeders count logarithmically, and a
  release under `HUNT_HEALTHY_SEEDERS` (5) ranks below a healthy release one
  resolution step lower — most backlog grabs were near-dead torrents that
  stalled. Trackers whose recent hunter grabs mostly stalled are ranked down.

### Security

- **Credentials are redacted** from error messages, history, the Settings
  connection test and logs. `requests` errors embed the full URL, so a
  Jackett timeout used to surface `apikey=<key>`; client errors could carry
  `user:password@`. A logging filter masks anything that slips through.
- **Requests take title, year and poster from TMDb**, not from the browser.
  Members could previously put arbitrary text and image URLs in front of an
  admin. The UI only renders `image.tmdb.org` image URLs (an escaped
  `&#39;` inside `url('…')` is decoded back to a quote before CSS parses it).
- **Login throttling is per IP and per (IP, username).** The old per-account
  lock let anyone lock the admin out with 5 wrong passwords, and its
  distinct message confirmed which usernames exist. Throttled attempts get a
  generic 429 with `Retry-After`; the account-wide lock remains only as a
  backstop at 50 failures. Self-registration is limited per IP.
- **Real client IPs behind a proxy.** Forwarding headers are honoured only
  from `TRUSTED_PROXIES` (`auto` = the container's gateway). Sessions record
  the real address, and cookies get `Secure` behind Cloudflare Tunnel —
  before, Caddy's `X-Forwarded-Proto: http` left them without it.
- **`faucet.env` is written atomically with mode 0600** (existing files are
  tightened on start) and values containing a newline are rejected — one
  used to inject arbitrary variables, `SESSION_SECRET` included.
- **`PATCH /api/settings` only writes known keys**, validated; the TMDb key
  is write-only like the other secrets.
- **Security headers** on every response: CSP pinning all origins,
  `frame-ancestors 'none'`, `nosniff`, `Referrer-Policy`.
- **First-run race closed**: concurrent registrations on an empty database
  can no longer all become admin.
- **The connection test no longer sends saved credentials to a new URL**;
  testing a different Jackett/client URL requires re-entering the secret.
- **Members no longer see library file paths** in movie details.

### Fixed

- **Episode lists now refresh.** A show's episodes were read from TMDb once,
  when it was added, so new seasons, new episodes and TBA episodes that later
  got an air date never became wants or reached the calendar. Monitored shows
  are re-read every `SERIES_REFRESH_HOURS` (12; ended shows weekly), at most
  `SERIES_REFRESH_PER_TICK` (5) per tick. Episodes TMDb stops listing are
  dropped with their wants — only for seasons TMDb actually answered for.
- **Ignored / in-library titles are no longer hunted.** Unmonitoring a title
  left its wants in place and the hunter kept grabbing it. Its wants are now
  dropped immediately, every reconcile purges leftovers, and the hunter skips
  wants of unmonitored or paused titles.
- **Indexer load is bounded.** Every want was searched on every tick until the
  grab cap was hit — hundreds of queries per cycle for a backlog with no
  releases. Fruitless searches now back off exponentially (capped at 6h for
  recent episodes, 72h otherwise), each tick makes at most
  `HUNT_MAX_SEARCHES` (40) queries, and the newest episodes are searched
  first. A manual per-show hunt ignores the backoff. Indexer errors don't
  count as a miss.
- **One cycle at a time.** The scheduler tick and the "check now" button could
  run concurrently and grab two releases for the same want; a second caller is
  now refused.
- **Multi-episode files count for every episode** they contain
  (`S01E01E02`, `S01E03-E04`); only the first was recorded, so the rest were
  hunted forever. A multi-episode file is never retired as superseded.
- **Stuck grabs are re-queued** after `GRAB_RETRY_HOURS` even when reconcile
  doesn't revisit the episode.
- **Telegram notifications** use escaped HTML instead of Markdown, which
  rejected most release names (`_`, `*`) with HTTP 400; ntfy titles go in a
  query parameter (headers are latin-1). Notification HTTP errors are now
  logged instead of silently ignored.

## 1.5.0

### Added

- **Movie quality upgrades.** The scanner records each movie file's source
  (cam-family rips detected from the name) and keeps the best file per
  movie. Reconcile flags owned movies for upgrade when the file is a
  CAM/TS/telesync or below the profile's target resolution; the hunter
  grabs a better copy (per-movie, never packs). Movie cards show an
  "upgrading" chip; the detail page marks cam files. Honors
  `HUNT_UPGRADES=0`.
- **Discover page.** TMDb trending / popular / upcoming poster walls
  (6-hour cache). Titles already monitored are badged and deep-link to
  their detail page; everything else is one click to add (admin) or
  request (users).
- **Calendar.** Every episode airing across monitored shows — past week
  through the next two — grouped by day with on-disk / grabbed / missing /
  upcoming status. Click through to the show. Readable by all users.
- **Season-pack interactive search.** The hourglass on season headers:
  verified packs for that exact season, profile-ranked, one-click grab
  that flips the whole season's wants.
- **Discord notifications are rich embeds** with the poster as thumbnail;
  add `added` to `NOTIFY_ON` to get grab notifications from the hunter.
- **The catch-up sweep runs automatically** each scheduler tick
  (`SWEEP_ENABLED=0` to opt out) — no more manual `docker exec` cron.
- README refreshed with new-UI screenshots and features.

## 1.4.0

### Added

- **Per-episode interactive search** (the Sonarr hourglass). Every aired
  episode row in show detail has a search button; it opens a modal listing
  releases for that exact episode — title-verified (no spin-offs), season
  packs excluded, and **episode-number-verified** (a search for S03E02 can
  never show or grab an S03E07 release; multi-episode releases like
  S01E01-03 count for each episode they cover). Ranked by the show's
  profile with profile-failing releases listed but marked, and a one-click
  **grab** that also flips the wanted row and blocklists the release so the
  background hunter won't double-grab.
- New endpoints: `GET /api/series/{id}/episodes/{s}/{e}/releases` and
  `POST .../grab` (admin-only).

### Fixed

- The background hunter now also verifies the episode NUMBER on every
  candidate release, not just the show title.

## 1.3.1

### Fixed

- **Hunts double-check the disk at grab time.** The wanted table can hold
  stale rows (a want flipped back by the stall handler, or rows created while
  the NAS mount hiccuped) — episodes/movies already on disk were re-grabbed
  from them. Every episode and movie want is now verified against the live
  library inventory immediately before searching; stale wants are deleted,
  not downloaded. Applies to the season-pack pre-pass too.
- **Prune safety valve.** On a CIFS/NFS mount, one sick scan could make a
  whole subtree "vanish", prune its rows, and mark owned episodes missing.
  If more than `PRUNE_MAX_FRACTION` (default 20%) of known files look gone
  at once, pruning is skipped for that scan and a warning is logged.

## 1.3.0

### Changed — full UI overhaul (poster-first)

- **Shows and Movies are now poster grids** — TMDb art with completion bars
  along the card edge, status chips (monitored/complete/paused · in
  library/wanted), hover quick-hunt, plus filter, status and sort controls.
  Titles without art get a deterministic gradient placeholder.
- **Detail pages got a cinematic hero**: full-width TMDb backdrop (fetched at
  w1280 now instead of w342), big poster, facts row (year, seasons, rating,
  genres), overview, and all management controls inline. Below: a completion
  strip and per-season accordions with episode rows (on disk / missing /
  unaired pills, detected quality, air dates). Newest season first; the first
  incomplete season starts open. Remove moved into the detail hero.
- **Dashboard rebuilt**: stat tiles (storage bar, services, throughput,
  library, wanted, members), download rows with progress + inline stall
  warning, recent history, and two poster rails — "Hunting next" and
  "Recently added shows".
- Nav polish: avatar button with your initial, brand click goes home, and
  `/` focuses search from anywhere.
- All functionality preserved: search (title + release modes), requests,
  users, settings, profiles, auto-grab, activity drawer, file browser, fix
  match/location, mobile bottom nav + sheet, light/dark theme.

## 1.2.1

### Fixed

- **Season packs re-downloaded seasons already on disk.** The pack pre-pass
  fired for ANY season with 2+ wanted episodes — including quality-*upgrade*
  wants — without checking ownership. A 720p library under a 1080p profile
  re-downloaded entire owned seasons (e.g. a 14 GB S04 pack for 2 missing
  episodes). Packs now require the season to be ≥90% missing, and upgrade
  wants only ever hunt per-episode.
- New env `HUNT_UPGRADES=0` disables quality-upgrade hunting entirely
  (missing episodes still hunt).

## 1.2.0

### Added

- **Stalled-download handling** (`faucet/stalls.py`). Every scheduler tick
  snapshots each downloading transfer's progress. A transfer with zero
  progress for `STALL_HOURS` (default 4) is removed from the client with its
  partial data, its release stays blocklisted in the grabbed table, and every
  want it was grabbed for flips straight back to `wanted` — the same tick's
  hunt then grabs a different release. Season packs re-queue the whole
  grabbed season. `STALL_ACTION=flag` logs/notifies without acting. Stall
  events appear in history as `stalled` and notify when `failed` is in
  `NOTIFY_ON`. Seeding/queued/checking transfers are never touched.

## 1.1.0

### Fixed

- **Hunting could grab the wrong show.** Indexer search is substring-based, so
  hunting *Trailer Park Boys* also returned *Trailer Park Boys: Out of the
  Park*, *…The Animated Series*, and every other spin-off — and the
  best-seeded one won. A new release-title verifier (`faucet/releasematch.py`)
  now requires the release's title portion to equal the monitored title
  (watermarks, trailing years, and country tags tolerated; supersets
  rejected). Applied to episode hunts, season-pack hunts, and movie hunts.
- **Season packs must now match the exact season.** A pack whose season number
  couldn't be parsed was previously accepted for *any* season.
- **Deleted files no longer haunt the library.** The scanner prunes DB rows
  whose files vanished from disk, so removed episodes/movies get re-hunted
  instead of being counted as owned forever.
- **Failed grabs retry.** A want stuck in `grabbed` with nothing on disk flips
  back to `wanted` after `GRAB_RETRY_HOURS` (default 48) instead of orphaning
  the episode permanently.
- **TBA episodes aren't hunted.** Episodes with no air date were treated as
  aired and searched forever.
- **Wanted-table duplicates.** Wants are now keyed on (series, season,
  episode) — TMDb retitling an episode used to duplicate the want and hunt it
  twice. Existing duplicates are collapsed on startup.
- **Language detection false positives.** *It (2017)* was detected as Italian
  (the `it` token) and filtered out of English profiles; dual-audio `ITA ENG`
  releases were treated as foreign. Short language tags now require an
  uppercase tag positioned after the title, and dual-audio with English
  passes.
- **Movie matching.** `have_movie` compares normalized titles (punctuation/
  case-insensitive) with year fuzz; the importer distinguishes same-title
  remakes (*Dune* 1984 vs 2021) and no longer blind-links the top TMDb result
  when nothing actually matches the folder name.
- **Cam releases are rejected** (CAM/TS/TC/screener) for profile-driven
  automatic grabs unless a profile explicitly lists `CAM`. A bare `TS` token
  is no longer mistaken for a `.ts` file extension.
- **Sorter robustness.** One unparseable file no longer aborts sorting the
  rest of a release; multi-season range names can't crash the planner; leftover
  cleanup never deletes folders still holding subtitle files.
- **Re-adding a title no longer wipes its quality profile** when the new add
  carries none (e.g. approving a user request).

### Security

- **First-run lockdown.** With zero users in the DB, only the login/register
  surface is reachable. Previously an empty (or wiped/unmounted) database left
  the *entire* admin API open, unauthenticated.
- **CSRF protection is now app-wide** for every state-changing API call
  (`/api/add`, torrent actions, settings, profiles, library ops…), not just
  the auth router.
- **`/api/settings` no longer leaks the session-signing secret** or ships the
  entire TMDb response cache to the browser.
- **`/health` is minimal for anonymous callers**; internal reachability detail
  (hostnames, error strings) is admin-only.
- Expired sessions and used reset tokens are purged on each scheduler tick.
- `pyproject.toml` now declares `bcrypt` and `itsdangerous` (a pip install of
  the package previously produced a broken auth stack).

### Changed

- `/api/series` computes have/total/wanted in one pass instead of re-reading
  the whole library inventory per show.
- TMDb years are returned as integers.
- New env: `GRAB_RETRY_HOURS` (see `.env.example`).
