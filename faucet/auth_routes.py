"""FastAPI auth wiring: dependencies, CSRF, and endpoints.

Connects the auth core (faucet/auth.py) to the web app:
- current_user / require_user / require_admin dependencies resolve the signed
  session cookie to a user and enforce access.
- CSRF: state-changing requests must echo the csrf cookie in an X-CSRF header
  (double-submit cookie pattern). Safe for a cookie-based session app.
- Endpoints for register / login / logout / me / change-password, plus admin
  user management and password-reset flows.

Route gating model (per operator choice): login required for everything;
management endpoints are admin-only; other authenticated users get the rest.
"""
from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from . import auth

router = APIRouter()
log = logging.getLogger("faucet.auth")

CSRF_COOKIE = "faucet_csrf"


# ── dependencies ────────────────────────────────────────────────────────────

def current_user(request: Request) -> dict | None:
    cookie = request.cookies.get(auth.SESSION_COOKIE)
    return auth.session_user(cookie)


def require_user(request: Request) -> dict:
    u = current_user(request)
    if not u:
        raise HTTPException(401, "Authentication required.")
    return u


def require_admin(request: Request) -> dict:
    u = require_user(request)
    if u.get("role") != "admin":
        raise HTTPException(403, "Admin access required.")
    return u


def verify_csrf(request: Request) -> None:
    """Double-submit CSRF check for state-changing requests."""
    cookie = request.cookies.get(CSRF_COOKIE)
    header = request.headers.get("x-csrf-token")
    if not cookie or not header or not secrets.compare_digest(cookie, header):
        raise HTTPException(403, "CSRF check failed.")


def _set_session_cookies(response: Response, signed: str, secure: bool) -> None:
    response.set_cookie(auth.SESSION_COOKIE, signed, httponly=True, samesite="lax",
                        secure=secure, max_age=auth.SESSION_DAYS * 86400, path="/")
    # CSRF token is readable by JS (not httponly) so the frontend can echo it
    csrf = secrets.token_urlsafe(24)
    response.set_cookie(CSRF_COOKIE, csrf, httponly=False, samesite="lax",
                        secure=secure, max_age=auth.SESSION_DAYS * 86400, path="/")


def _secure_request(request: Request) -> bool:
    # proxy TLS termination is honoured only from a trusted proxy (netutil)
    from . import netutil
    return netutil.is_https(request)


def _ip(request: Request) -> str:
    from . import netutil
    return netutil.client_ip(request)


def _audit(action: str, request: Request, actor: dict | None = None,
           target: dict | None = None, detail: str = "") -> None:
    """One line in the security log (faucet.audit)."""
    from . import audit
    audit.record(action, actor=actor, target=target, detail=detail, ip=_ip(request))


def _target(uid: int) -> dict:
    return auth.get_user(uid) or {"id": uid, "username": f"#{uid}"}


def _retry_after(seconds: float) -> HTTPException:
    import math
    return HTTPException(429, auth.LOCKED,
                         headers={"Retry-After": str(max(1, math.ceil(seconds)))})


# ── models ──────────────────────────────────────────────────────────────────

class RegisterIn(BaseModel):
    username: str
    password: str
    email: str | None = None
    invite: str | None = None


class LoginIn(BaseModel):
    username: str
    password: str


class ChangePwIn(BaseModel):
    current_password: str
    new_password: str


class AdminCreateIn(BaseModel):
    username: str
    password: str
    email: str | None = None
    role: str = "user"
    status: str = "active"


class ResetConsumeIn(BaseModel):
    token: str
    new_password: str


class RequestIn(BaseModel):
    media_type: str
    tmdb_id: int
    title: str
    year: int | None = None
    poster: str | None = None
    seasons: list[int] | None = None           # TV: only these seasons (None = the whole show)


class RequestLimitIn(BaseModel):
    limit: int | None = None                    # None = the general limit, -1 = no limit


# ── request / approval flow ─────────────────────────────────────────────────

def _tell_requester(req_id: int, decider: dict, title: str, body: str) -> None:
    """Push the outcome of a request to whoever asked (unless they decided it
    themselves)."""
    from . import db, webpush
    with db.connect() as c:
        r = c.execute("SELECT user_id, title FROM requests WHERE id=?", (req_id,)).fetchone()
    from . import requests_flow
    for uid in ([r["user_id"]] if r else []) + requests_flow.voters(req_id):
        if uid and uid != decider.get("id"):         # whoever asked, and whoever +1'd
            webpush.notify_async(webpush.notify_user, uid, title,
                                 body.format(title=r["title"]), "/#/requests", f"request-{req_id}")


@router.post("/api/requests")
def create_request_ep(body: RequestIn, request: Request,
                      user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import requests_flow
    if body.media_type not in ("tv", "series", "movie"):
        raise HTTPException(400, "media_type must be 'tv' or 'movie'.")
    out = requests_flow.create_request(
        user, body.media_type, body.tmdb_id, body.title, body.year, body.poster,
        seasons=body.seasons)
    if out.get("status") == "unknown_title":
        raise HTTPException(400, out["error"])
    if out.get("status") == "limit_reached":
        raise HTTPException(429, out["error"])
    if out.get("status") == "pending":
        from . import webpush
        webpush.notify_async(webpush.notify_admins, "New request",
                             f"{user['username']} asked for {body.title}", "/#/requests",
                             "requests", except_user=user["id"])
    return out


@router.get("/api/requests")
def list_requests_ep(request: Request, scope: str = "auto",
                     user: dict = Depends(require_user)):
    from . import requests_flow
    return {"requests": requests_flow.list_requests(user, scope),
            "quota": requests_flow.quota(user)}


@router.post("/api/requests/{req_id}/vote")
def request_vote_ep(req_id: int, request: Request, user: dict = Depends(require_user)):
    """+1 someone else's open request."""
    verify_csrf(request)
    from . import requests_flow
    out = requests_flow.vote(req_id, user)
    if out["status"] == "not_found":
        raise HTTPException(404, "That request isn't open.")
    return out


@router.delete("/api/requests/{req_id}/vote")
def request_unvote_ep(req_id: int, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import requests_flow
    return {"removed": requests_flow.unvote(req_id, user)}


@router.post("/api/admin/users/{uid}/request-limit")
def admin_set_request_limit(uid: int, body: RequestLimitIn, request: Request,
                            admin: dict = Depends(require_admin)):
    """A member's own request limit: a number, -1 for none, null for the
    general limit (Settings → General)."""
    verify_csrf(request)
    if not auth.get_user(uid):
        raise HTTPException(404, "No such user")
    if body.limit is not None and not -1 <= body.limit <= 500:
        raise HTTPException(400, "A limit is between 0 and 500 (or -1 for none).")
    from . import db
    with db.connect() as c:
        c.execute("UPDATE users SET request_limit=? WHERE id=?", (body.limit, uid))
    _audit("user.request_limit", request, admin, _target(uid),
           "the general limit" if body.limit is None else "no limit" if body.limit < 0 else str(body.limit))
    return {"status": "ok"}


@router.post("/api/requests/seen")
def requests_seen_ep(request: Request, user: dict = Depends(require_user)):
    """The requester has looked at their list: clear the "ready" badge."""
    verify_csrf(request)
    from . import requests_flow
    return {"seen": requests_flow.mark_seen(user)}


@router.get("/api/requests/pending_count")
def pending_count_ep(admin: dict = Depends(require_admin)):
    from . import requests_flow
    return {"pending": requests_flow.pending_count()}


@router.post("/api/requests/{req_id}/approve")
def approve_request_ep(req_id: int, request: Request,
                       admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import requests_flow
    out = requests_flow.approve_request(req_id, decider=admin)
    if out.get("status") == "approved":
        _tell_requester(req_id, admin, "Request approved", "{title} is on its way.")
    return out


@router.post("/api/requests/{req_id}/decline")
def decline_request_ep(req_id: int, request: Request,
                       admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import requests_flow
    out = requests_flow.decline_request(req_id, decider=admin)
    if out.get("status") == "declined":
        _tell_requester(req_id, admin, "Request declined", "{title} won't be added.")
    return out


@router.delete("/api/requests/{req_id}")
def delete_request_ep(req_id: int, request: Request,
                      admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import requests_flow
    requests_flow.delete_request(req_id)
    return {"status": "ok"}


class LibraryAccessBody(BaseModel):
    libraries: list[int] | None = None          # None / [] = every library
    request_tv_library: int | None = None
    request_movie_library: int | None = None


@router.put("/api/admin/users/{uid}/libraries")
def admin_set_libraries(uid: int, body: LibraryAccessBody, request: Request,
                        admin: dict = Depends(require_admin)):
    """Limit a member to some libraries and choose where their approved
    requests are filed. Admins always see everything."""
    verify_csrf(request)
    from . import access
    try:
        access.set_access(uid, body.libraries, body.request_tv_library,
                          body.request_movie_library)
    except LookupError:
        raise HTTPException(404, "No such user")
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("user.libraries", request, admin, _target(uid),
           "every library" if not body.libraries else f"{len(body.libraries)} librar"
           f"{'y' if len(body.libraries) == 1 else 'ies'}")
    return {"status": "ok"}


@router.post("/api/admin/users/{uid}/2fa/reset")
def admin_reset_mfa(uid: int, request: Request, admin: dict = Depends(require_admin)):
    """Turn off someone's two-factor sign-in and remove their passkeys (lost
    phone). Admins are asked to set two-factor up again at next sign-in."""
    verify_csrf(request)
    from . import mfa, passkeys
    if not auth.get_user(uid):
        raise HTTPException(404, "No such user")
    mfa.disable(uid)
    passkeys.remove_all(uid)          # a lost phone took its passkeys with it
    log.info("two-factor sign-in reset for user %s by %s", uid, admin["username"])
    _audit("mfa.reset", request, admin, _target(uid), "two-factor and passkeys removed by an admin")
    return {"status": "ok"}


@router.post("/api/admin/users/{uid}/autoapprove")
def admin_set_autoapprove(uid: int, request: Request, enabled: int,
                          admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import db as _db
    with _db.connect() as c:
        c.execute("UPDATE users SET can_autoapprove=? WHERE id=?",
                  (1 if enabled else 0, uid))
    _audit("user.autoapprove", request, admin, _target(uid), "on" if enabled else "off")
    return {"status": "ok"}


# ── Fix Match (admin) ────────────────────────────────────────────────────────
@router.get("/api/admin/match-search")
def admin_match_search(q: str, kind: str,
                       admin: dict = Depends(require_admin)):
    """TMDb candidates for the Fix Match picker. kind: 'show' | 'movie'."""
    from . import fixmatch
    if kind not in ("show", "movie"):
        return {"error": "kind must be 'show' or 'movie'"}
    return {"results": fixmatch.search(q, kind)}


@router.post("/api/admin/title/{kind}/{item_id}/status")
async def admin_set_title_status(kind: str, item_id: int, request: Request,
                           admin: dict = Depends(require_admin)):
    """Set a title's library status: monitored | in_library | ignored.
    Namespaced under /title/ so the {kind} param can't shadow sibling admin
    routes like /api/admin/users/{uid}/status."""
    verify_csrf(request)
    from . import fixmatch
    if kind not in ("show", "movie"):
        return {"error": "kind must be 'show' or 'movie'"}
    body = await request.json()
    res = fixmatch.set_status(kind, item_id, body.get("status", ""))
    return res


@router.post("/api/admin/title/{kind}/{item_id}/fixmatch")
async def admin_fix_match(kind: str, item_id: int, request: Request,
                          admin: dict = Depends(require_admin)):
    """Re-link a title to a different TMDb entry, re-reconciling immediately."""
    verify_csrf(request)
    from . import fixmatch
    if kind not in ("show", "movie"):
        return {"error": "kind must be 'show' or 'movie'"}
    body = await request.json()
    tmdb_id = body.get("tmdb_id")
    if not tmdb_id:
        return {"error": "tmdb_id required"}
    return fixmatch.fix_match(kind, item_id, int(tmdb_id))


# ── File browser (admin) — scoped to a single configured root ────────────────
@router.get("/api/admin/files/list")
def admin_files_list(path: str = "", admin: dict = Depends(require_admin)):
    from . import filebrowser
    return filebrowser.list_dir(path)


@router.post("/api/admin/files/move")
async def admin_files_move(request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import filebrowser
    body = await request.json()
    return filebrowser.move(body.get("src", ""), body.get("dest_dir", ""),
                            body.get("name") or None)


@router.post("/api/admin/files/mkdir")
async def admin_files_mkdir(request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import filebrowser
    body = await request.json()
    return filebrowser.mkdir(body.get("parent", ""), body.get("name", ""))


@router.post("/api/admin/movie/{movie_id}/link-file")
async def admin_link_movie_file(movie_id: int, request: Request,
                                admin: dict = Depends(require_admin)):
    """Point a movie at a file the admin selected in the browser (no move)."""
    verify_csrf(request)
    from . import filebrowser, fixmatch
    body = await request.json()
    abs_path = filebrowser.resolve_abs(body.get("rel", ""))
    if not abs_path:
        return {"error": "file not found or outside the allowed root"}
    return fixmatch.link_movie_file(movie_id, abs_path)


# ── public auth endpoints ───────────────────────────────────────────────────

@router.get("/api/auth/me")
def auth_me(request: Request):
    u = current_user(request)
    if not u:
        from . import invites
        return {"authenticated": False, "setup_needed": auth.user_count() == 0,
                "registration_open": invites.registration_open()}
    from . import mfa
    on = mfa.enabled(u["id"])
    return {"authenticated": True, "user": {
        "id": u["id"], "username": u["username"], "email": u.get("email"),
        "role": u["role"], "status": u["status"], "mfa": on},
        "mfa_setup_required": mfa.required_for(u) and not on}


@router.post("/api/auth/register")
def auth_register(body: RegisterIn, request: Request):
    from . import netutil
    ip = netutil.client_ip(request)
    wait = netutil.register_blocked(ip)
    if wait:
        raise _retry_after(wait)
    netutil.register_hit(ip)
    from . import invites
    first_run = auth.user_count() == 0
    invite = None
    if body.invite and not first_run:
        invite = invites.claim(body.invite)
        if not invite:
            raise HTTPException(400, "That invite link isn't valid any more. Ask for a new one.")
    elif not first_run and not invites.registration_open():
        raise HTTPException(403, "Sign-ups are closed. Ask the admin for an invite link.")
    # an invited account is in straight away; anyone else waits for approval
    uid, err = auth.create_user(body.username, body.password, body.email,
                                status="active" if invite else "pending")
    if err:
        if invite:
            invites.release(invite["id"])       # the link wasn't used after all
        raise HTTPException(400, err)
    user = auth.get_user(uid) or {}
    first = user.get("role") == "admin"
    # first user is auto-admin+active; others are pending
    if first:
        _audit("auth.register", request, user, detail="first account (admin)")
        return {"status": "ok", "admin_created": True,
                "message": "Admin account created. You can log in now."}
    if invite:
        invites.apply(invite, uid)
        _audit("invite.used", request, user, detail=invite.get("note") or f"invite #{invite['id']}")
        return {"status": "ok", "invited": True,
                "message": "Account created. You can sign in now."}
    _audit("auth.register", request, user, detail="waiting for approval")
    from . import webpush
    webpush.notify_async(webpush.notify_admins, "Account waiting for approval",
                         f"{user.get('username')} asked for an account", "/#/settings/users", "accounts")
    return {"status": "ok", "pending": True,
            "message": "Account created and awaiting admin approval."}


class InviteCheckIn(BaseModel):
    token: str


@router.post("/api/auth/invite/check")
def auth_invite_check(body: InviteCheckIn, request: Request):
    """Is this invite link still good? (So the sign-up page can say so before
    someone fills the form in.) Throttled like registration."""
    from . import invites, netutil
    if netutil.register_blocked(_ip(request)):
        return {"valid": False}
    ok = invites.usable(body.token)
    if not ok:
        netutil.register_hit(_ip(request))       # guessing tokens uses up sign-up attempts
    return {"valid": ok}


@router.post("/api/auth/login")
def auth_login(body: LoginIn, request: Request, response: Response):
    from . import netutil
    ip = netutil.client_ip(request)
    wait = netutil.login_blocked(ip, body.username)
    if wait:
        raise _retry_after(wait)
    user, err = auth.authenticate(body.username, body.password)
    if err:
        if err == auth.LOCKED:
            raise _retry_after(auth.LOCK_MINUTES * 60)
        if err == "Invalid username or password.":
            netutil.login_failed(ip, body.username)
            log.warning("failed login for %r from %s", body.username[:60], ip)
            known = auth.get_user_by_name(body.username)
            if known:                           # made-up usernames aren't logged: that's just noise
                _audit("auth.login_failed", request, None, known, "wrong password")
        raise HTTPException(401, err)
    from . import mfa
    if mfa.enabled(user["id"]) and request.headers.get("x-faucet-auth") != "2":
        # a sign-in page from before two-factor existed would take the
        # "enter your code" answer as success and bounce back to itself
        raise HTTPException(409, "Faucet was updated — refresh this page to sign in.")
    if mfa.enabled(user["id"]):
        # password is right; the session waits for the code (a short-lived,
        # signed ticket carries the step across)
        return {"status": "mfa_required", "ticket": mfa.issue_ticket(user["id"])}
    netutil.login_succeeded(ip, body.username)
    ua = request.headers.get("user-agent", "")
    signed = auth.create_session(user["id"], ip, ua)
    _set_session_cookies(response, signed, _secure_request(request))
    _audit("auth.login", request, user, detail="password")
    return {"status": "ok", "user": {"username": user["username"], "role": user["role"]},
            "mfa_setup_required": mfa.required_for(user)}


class MfaLoginIn(BaseModel):
    ticket: str
    code: str


@router.post("/api/auth/login/mfa")
def auth_login_mfa(body: MfaLoginIn, request: Request, response: Response):
    """Second step: an authenticator code (or a recovery code) for the ticket
    the password step returned."""
    from . import mfa, netutil
    ip = netutil.client_ip(request)
    uid = mfa.redeem_ticket(body.ticket)
    user = auth.get_user(uid) if uid else None
    if not user or user.get("status") != "active":
        raise HTTPException(401, "That sign-in expired — enter your password again.")
    wait = netutil.login_blocked(ip, user["username"])
    if wait:
        raise _retry_after(wait)
    if auth.is_locked(user):
        raise _retry_after(auth.LOCK_MINUTES * 60)
    # each ticket is good for a handful of guesses, whatever address they
    # come from; after that the password step has to be repeated
    if netutil.mfa_ticket_blocked(body.ticket):
        raise HTTPException(401, "That sign-in expired — enter your password again.")
    kind = mfa.verify(user["id"], body.code)
    if not kind:
        netutil.login_failed(ip, user["username"])
        netutil.mfa_ticket_failed(body.ticket)
        auth.note_failure(user["id"])           # counts toward the account lock
        _audit("auth.mfa_failed", request, None, user, "wrong two-factor code")
        log.warning("wrong two-factor code for %r from %s", user["username"][:60], ip)
        raise HTTPException(401, "That code didn't work. Codes change every 30 seconds.")
    netutil.login_succeeded(ip, user["username"])
    auth.clear_failures(user["id"])
    signed = auth.create_session(user["id"], ip, request.headers.get("user-agent", ""))
    _set_session_cookies(response, signed, _secure_request(request))
    _audit("auth.login", request, user,
           detail="password + recovery code" if kind == "recovery" else "password + code")
    left = mfa.status(user["id"])["recovery_left"]
    return {"status": "ok", "user": {"username": user["username"], "role": user["role"]},
            "used": kind, "recovery_left": left}


# ── passkeys ──
def _rp(request: Request) -> tuple[str, str]:
    """(relying-party id, expected origin) — the host and URL the browser used."""
    from . import netutil
    host = request.headers.get("host") or request.url.netloc
    scheme = "https" if netutil.is_https(request) else "http"
    return host.split(":")[0], f"{scheme}://{host}"


class PasskeyLoginIn(BaseModel):
    challenge_id: str
    credential: dict


@router.post("/api/auth/passkey/options")
def auth_passkey_options(request: Request):
    from . import passkeys
    return passkeys.authentication_options(_rp(request)[0])


@router.post("/api/auth/passkey")
def auth_passkey(body: PasskeyLoginIn, request: Request, response: Response):
    """Sign in with a passkey: the device checked who you are (biometrics or
    PIN), so this is both factors — no password, no code."""
    from . import netutil, passkeys
    ip = netutil.client_ip(request)
    wait = netutil.login_blocked(ip, "")
    if wait:
        raise _retry_after(wait)
    rp_id, origin = _rp(request)
    user = passkeys.authenticate(body.challenge_id, body.credential, rp_id, origin)
    if not user:
        netutil.login_failed(ip, "")
        log.warning("failed passkey sign-in from %s", ip)
        raise HTTPException(401, "That passkey didn't work here. Try again, or sign in with your password.")
    netutil.login_succeeded(ip, user["username"])
    signed = auth.create_session(user["id"], ip, request.headers.get("user-agent", ""))
    _set_session_cookies(response, signed, _secure_request(request))
    _audit("auth.login", request, user, detail="passkey")
    from . import mfa
    return {"status": "ok", "user": {"username": user["username"], "role": user["role"]},
            "mfa_setup_required": mfa.required_for(user) and not mfa.enabled(user["id"])}


class PasskeyAddIn(BaseModel):
    challenge_id: str
    credential: dict
    name: str = ""


class PasskeyRenameIn(BaseModel):
    name: str


@router.get("/api/me/passkeys")
def me_passkeys(user: dict = Depends(require_user)):
    from . import passkeys
    return {"passkeys": passkeys.list_for(user["id"])}


@router.post("/api/me/passkeys/options")
def me_passkey_options(body: MfaPasswordIn, request: Request, user: dict = Depends(require_user)):
    """Adding a passkey needs the password, like setting up two-factor."""
    verify_csrf(request)
    from . import passkeys
    if not auth.verify_password(body.password, user["pw_hash"]):
        raise HTTPException(400, "Password is incorrect.")
    return passkeys.registration_options(user, _rp(request)[0])


@router.post("/api/me/passkeys")
def me_passkey_add(body: PasskeyAddIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import passkeys
    rp_id, origin = _rp(request)
    try:
        out = passkeys.register(user, body.challenge_id, body.credential, body.name, rp_id, origin)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                       # noqa: BLE001 - verification failures
        log.warning("passkey registration failed for %s: %s", user["username"], e)
        raise HTTPException(400, "Your device's answer didn't check out — try again.")
    log.info("passkey %r added for %s", out["name"], user["username"])
    _audit("passkey.added", request, user, detail=out["name"])
    return out


@router.patch("/api/me/passkeys/{pid}")
def me_passkey_rename(pid: int, body: PasskeyRenameIn, request: Request,
                      user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import passkeys
    try:
        if not passkeys.rename(user["id"], pid, body.name):
            raise HTTPException(404, "No such passkey")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "ok"}


@router.delete("/api/me/passkeys/{pid}")
def me_passkey_remove(pid: int, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import passkeys
    if not passkeys.remove(user["id"], pid):
        raise HTTPException(404, "No such passkey")
    log.info("passkey %s removed by %s", pid, user["username"])
    _audit("passkey.removed", request, user)
    return {"status": "ok"}


# ── two-factor management (the signed-in user's own) ──
class MfaPasswordIn(BaseModel):
    password: str


class MfaEnableIn(BaseModel):
    code: str


@router.get("/api/me/2fa")
def me_mfa(user: dict = Depends(require_user)):
    from . import mfa
    return {**mfa.status(user["id"]), "required": mfa.required_for(user)}


@router.post("/api/me/2fa/setup")
def me_mfa_setup(body: MfaPasswordIn, request: Request, user: dict = Depends(require_user)):
    """Start setup: a new secret as a QR code (and as text). Needs the
    password, so a borrowed signed-in browser can't bind its own phone."""
    verify_csrf(request)
    from . import mfa
    if not auth.verify_password(body.password, user["pw_hash"]):
        raise HTTPException(400, "Password is incorrect.")
    secret = mfa.begin(user["id"])
    uri = mfa.otpauth_uri(secret, user["username"], request.url.hostname or "faucet")
    return {"secret": secret, "uri": uri, "qr_svg": mfa.qr_svg(uri)}


@router.post("/api/me/2fa/enable")
def me_mfa_enable(body: MfaEnableIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import mfa
    codes = mfa.confirm(user["id"], body.code)
    if codes is None:
        raise HTTPException(400, "That code didn't match — check the time on your phone and try the next one.")
    log.info("two-factor sign-in enabled for %s", user["username"])
    _audit("mfa.enabled", request, user)
    return {"enabled": True, "recovery_codes": codes}


@router.post("/api/me/2fa/recovery")
def me_mfa_recovery(body: MfaPasswordIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import mfa
    if not auth.verify_password(body.password, user["pw_hash"]):
        raise HTTPException(400, "Password is incorrect.")
    if not mfa.enabled(user["id"]):
        raise HTTPException(400, "Two-factor sign-in isn't on.")
    return {"recovery_codes": mfa.new_recovery_codes(user["id"])}


@router.post("/api/me/2fa/disable")
def me_mfa_disable(body: MfaPasswordIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import mfa
    if mfa.required_for(user):
        raise HTTPException(400, "Admins must keep two-factor sign-in on. Set it up again "
                                 "on a new device instead.")
    if not auth.verify_password(body.password, user["pw_hash"]):
        raise HTTPException(400, "Password is incorrect.")
    mfa.disable(user["id"])
    log.info("two-factor sign-in disabled by %s", user["username"])
    _audit("mfa.disabled", request, user)
    return {"enabled": False}


@router.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    who = current_user(request)
    if who:
        _audit("auth.logout", request, who)
    auth.destroy_session(request.cookies.get(auth.SESSION_COOKIE))
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"status": "ok"}


@router.post("/api/auth/change-password")
def auth_change_password(body: ChangePwIn, request: Request, response: Response,
                         user: dict = Depends(require_user)):
    verify_csrf(request)
    if not auth.verify_password(body.current_password, user["pw_hash"]):
        raise HTTPException(400, "Current password is incorrect.")
    err = auth.set_password(user["id"], body.new_password)
    if err:
        raise HTTPException(400, err)
    # password change revoked all sessions (incl. this one) — issue a fresh one
    from . import netutil
    ip = netutil.client_ip(request)
    signed = auth.create_session(user["id"], ip, request.headers.get("user-agent", ""))
    _set_session_cookies(response, signed, _secure_request(request))
    _audit("auth.password_changed", request, user, detail="other devices signed out")
    return {"status": "ok"}


@router.post("/api/auth/reset/consume")
def auth_reset_consume(body: ResetConsumeIn, request: Request):
    uid = auth.reset_token_user(body.token)
    err = auth.consume_reset_token(body.token, body.new_password)
    if err:
        raise HTTPException(400, err)
    if uid:
        _audit("auth.password_reset", request, None, _target(uid), "set with a reset link")
    return {"status": "ok"}


# ── notifications on this device (Web Push) ─────────────────────────────────

class PushSubIn(BaseModel):
    endpoint: str
    p256dh: str
    auth: str


class PushEndpointIn(BaseModel):
    endpoint: str


@router.get("/api/me/push")
def me_push(user: dict = Depends(require_user)):
    """The key a browser subscribes with, and the endpoints already on."""
    from . import webpush
    return {"public_key": webpush.public_key(),
            "endpoints": [s["endpoint"] for s in webpush.subscriptions(user["id"])]}


@router.post("/api/me/push/subscribe")
def me_push_subscribe(body: PushSubIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import db, webpush
    try:
        webpush.subscribe(user["id"], body.endpoint, body.p256dh, body.auth,
                          request.headers.get("user-agent", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    # push services want a contact for the sender: this site's own address
    if _secure_request(request) and request.url.hostname:
        db.set_setting("_vapid_subject", f"https://{request.url.hostname}")
    return {"status": "ok"}


@router.post("/api/me/push/unsubscribe")
def me_push_unsubscribe(body: PushEndpointIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import webpush
    return {"removed": webpush.unsubscribe(user["id"], body.endpoint)}


@router.post("/api/me/push/test")
def me_push_test(request: Request, user: dict = Depends(require_user)):
    """Send a test notification to this account's devices."""
    verify_csrf(request)
    from . import webpush
    out = webpush.notify_user(user["id"], "Faucet", "Notifications are working on this device.",
                              "/#/account", "test")
    if not (out["sent"] or out["gone"] or out["failed"]):
        raise HTTPException(400, "No device has notifications turned on.")
    return out


# ── where you're signed in ──────────────────────────────────────────────────

@router.get("/api/me/sessions")
def me_sessions(request: Request, user: dict = Depends(require_user)):
    """This account's live sessions (this device first) and its recent
    sign-in activity."""
    from . import audit
    return {"sessions": auth.list_sessions(user["id"], request.cookies.get(auth.SESSION_COOKIE)),
            "activity": [{k: e[k] for k in ("ts", "action", "detail", "ip")}
                         for e in audit.recent(25, user_id=user["id"])]}


@router.post("/api/me/sessions/revoke-others")
def me_sessions_revoke_others(request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    n = auth.revoke_other_sessions(user["id"], request.cookies.get(auth.SESSION_COOKIE))
    _audit("session.revoked_others", request, user, detail=f"{n} other session{'' if n == 1 else 's'}")
    return {"status": "ok", "revoked": n}


@router.delete("/api/me/sessions/{sid}")
def me_session_revoke(sid: str, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    if not auth.revoke_session(user["id"], sid):
        raise HTTPException(404, "No such session")
    _audit("session.revoked", request, user)
    return {"status": "ok"}


@router.post("/api/admin/users/{uid}/sessions/revoke")
def admin_revoke_sessions(uid: int, request: Request, admin: dict = Depends(require_admin)):
    """Sign a user out everywhere (a lost or shared device)."""
    verify_csrf(request)
    if not auth.get_user(uid):
        raise HTTPException(404, "No such user")
    n = auth.revoke_user_sessions(uid)
    _audit("session.revoked_all", request, admin, _target(uid),
           f"{n} session{'' if n == 1 else 's'} ended by an admin")
    return {"status": "ok", "revoked": n}


# ── sign-ups, invites and the security log (admin) ──────────────────────────

class RegistrationIn(BaseModel):
    open: bool


class InviteIn(BaseModel):
    note: str = ""
    days: int = 7
    max_uses: int = 1
    libraries: list[int] | None = None           # None / [] = every library
    request_tv_library: int | None = None
    request_movie_library: int | None = None
    autoapprove: bool = False
    email: str | None = None                     # send the link here as well as showing it


@router.get("/api/admin/invites")
def admin_invites(admin: dict = Depends(require_admin)):
    from . import invites
    return {"registration_open": invites.registration_open(), "invites": invites.list_all()}


@router.put("/api/admin/registration")
def admin_set_registration(body: RegistrationIn, request: Request,
                           admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import invites
    invites.set_registration_open(body.open)
    _audit("settings.registration", request, admin, {},
           "open: anyone can request an account" if body.open else "closed: invite only")
    return {"registration_open": invites.registration_open()}


@router.post("/api/admin/invites")
def admin_invite_create(body: InviteIn, request: Request, admin: dict = Depends(require_admin)):
    """Create an invite. The link's token is in this response and nowhere
    else: only its hash is stored."""
    verify_csrf(request)
    from . import invites
    try:
        iid, token = invites.create(admin, body.note, body.days, body.max_uses, body.libraries,
                                    body.request_tv_library, body.request_movie_library,
                                    body.autoapprove)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("invite.created", request, admin, {},
           f"{body.note.strip()[:80] or f'invite #{iid}'} · {body.max_uses} use"
           f"{'' if body.max_uses == 1 else 's'}, {body.days} day{'' if body.days == 1 else 's'}")
    out = {"status": "ok", "id": iid, "token": token, "path": f"/register?invite={token}"}
    to = (body.email or "").strip()
    if to:
        from . import mailer
        cfg = mailer.config()
        out.update(_mail_now(to, *mailer.invite_message(_base(request) + out["path"], body.days, cfg["from_name"])))
        if out["emailed"]:
            _audit("invite.emailed", request, admin, {}, f"invite #{iid} sent by email")
    return out


@router.delete("/api/admin/invites/{iid}")
def admin_invite_revoke(iid: int, request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import invites
    inv = invites.get(iid)
    if not inv or not invites.revoke(iid):
        raise HTTPException(404, "No such invite")
    _audit("invite.revoked", request, admin, {}, inv.get("note") or f"invite #{iid}")
    return {"status": "ok"}


@router.get("/api/admin/audit")
def admin_audit(limit: int = 200, q: str = "", admin: dict = Depends(require_admin)):
    from . import audit
    return {"events": audit.recent(limit, q[:100])}


# ── admin user management ───────────────────────────────────────────────────

@router.get("/api/admin/users")
def admin_users(admin: dict = Depends(require_admin)):
    return {"users": auth.list_users()}


@router.post("/api/admin/users")
def admin_create_user(body: AdminCreateIn, request: Request,
                      admin: dict = Depends(require_admin)):
    verify_csrf(request)
    if body.role not in ("admin", "user") or body.status not in ("pending", "active", "disabled"):
        raise HTTPException(400, "Unknown role or status.")
    uid, err = auth.create_user(body.username, body.password, body.email,
                                role=body.role, status=body.status)
    if err:
        raise HTTPException(400, err)
    _audit("user.created", request, admin, _target(uid), f"{body.role}, {body.status}")
    return {"status": "ok", "id": uid}


@router.post("/api/admin/users/{uid}/status")
def admin_set_status(uid: int, request: Request, status: str,
                     admin: dict = Depends(require_admin)):
    verify_csrf(request)
    if uid == admin["id"] and status != "active":
        raise HTTPException(400, "You can't disable your own account.")
    auth.set_status(uid, status)
    _audit("user.status", request, admin, _target(uid), status)
    return {"status": "ok"}


@router.post("/api/admin/users/{uid}/role")
def admin_set_role(uid: int, request: Request, role: str,
                   admin: dict = Depends(require_admin)):
    verify_csrf(request)
    if uid == admin["id"] and role != "admin":
        raise HTTPException(400, "You can't remove your own admin role.")
    auth.set_role(uid, role)
    _audit("user.role", request, admin, _target(uid), role)
    return {"status": "ok"}


@router.post("/api/admin/users/{uid}/reset")
def admin_reset_password(uid: int, request: Request, email: bool = False,
                         admin: dict = Depends(require_admin)):
    """A one-time reset link for this user, returned to the admin to hand
    over. With ?email=true it is also sent to the address on the account."""
    verify_csrf(request)
    u = auth.get_user(uid)
    if not u:
        raise HTTPException(404, "User not found")
    from . import mailer
    token = auth.create_reset_token(uid)
    _audit("user.reset_link", request, admin, _target(uid), "password reset link created")
    out = {"status": "ok", "token": token, "reset_path": f"/reset?token={token}",
           "can_email": bool(mailer.enabled() and mailer.valid_address(u.get("email")))}
    if email:
        if not u.get("email"):
            out.update(emailed=False, email_error="This account has no email address.")
        else:
            out.update(_mail_now(u["email"], *mailer.reset_message(
                u["username"], _base(request) + out["reset_path"], mailer.config()["from_name"])))
            if out["emailed"]:
                _audit("user.reset_emailed", request, admin, _target(uid), "reset link sent by email")
    return out


@router.delete("/api/admin/users/{uid}")
def admin_delete_user(uid: int, request: Request,
                      admin: dict = Depends(require_admin)):
    verify_csrf(request)
    if uid == admin["id"]:
        raise HTTPException(400, "You can't delete your own account.")
    gone = _target(uid)
    auth.delete_user(uid)
    from . import webpush
    webpush.forget_user(uid)
    _audit("user.deleted", request, admin, gone)
    return {"status": "ok"}


# ── problem reports ─────────────────────────────────────────────────────────

class ProblemIn(BaseModel):
    kind: str
    title_id: int
    category: str
    note: str = ""
    season: int | None = None
    episode: int | None = None


class ProblemCloseIn(BaseModel):
    status: str = "fixed"
    resolution: str = ""


def _problem(fn, *a, **k):
    from . import problems
    try:
        return fn(*a, **k)
    except problems.ProblemError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/api/problems")
def problems_list(user: dict = Depends(require_user)):
    from . import problems
    return {"problems": problems.list_for(user), "categories": problems.CATEGORIES}


@router.post("/api/problems")
def problems_report(body: ProblemIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import problems
    return _problem(problems.report, user, body.kind, body.title_id, body.category, body.note,
                    body.season, body.episode)


@router.delete("/api/problems/{pid}")
def problems_delete(pid: int, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import problems
    if not problems.delete(pid, user):
        raise HTTPException(404, "Report not found")
    return {"deleted": True}


@router.post("/api/problems/{pid}/close")
def problems_close(pid: int, body: ProblemCloseIn, request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import problems
    return _problem(problems.close, pid, admin, body.status, body.resolution)


@router.post("/api/problems/{pid}/reopen")
def problems_reopen(pid: int, request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import problems
    return _problem(problems.reopen, pid)


@router.post("/api/problems/{pid}/fix/{action}")
def problems_fix(pid: int, action: str, request: Request, admin: dict = Depends(require_admin)):
    verify_csrf(request)
    from . import problems
    if action == "regrab":
        out = _problem(problems.fix_regrab, pid, admin)
    elif action == "subtitle":
        out = _problem(problems.fix_subtitle, pid, admin)
    else:
        raise HTTPException(404, "Unknown fix")
    _audit("problem.fix", request, actor=admin, detail=f"{action} #{pid}")
    return out


# ── email ───────────────────────────────────────────────────────────────────

def _base(request: Request) -> str:
    """Where links in an email should point: the address saved with the mail
    settings, else the one this request came in on."""
    from . import mailer, netutil
    saved = mailer.config()["public_url"]
    if saved:
        return saved
    host = request.headers.get("host") or request.url.netloc
    return f"{'https' if netutil.is_https(request) else 'http'}://{host}"


def _mail_now(to: str, subject: str, text: str, page: str) -> dict:
    """Send while the admin waits, so the dialog can say whether it went."""
    from . import mailer
    if not mailer.enabled():
        return {"emailed": False, "email_error": "Email isn't switched on (Settings → Integrations → Email)."}
    try:
        mailer.send(to, subject, text, page)
    except mailer.MailError as e:
        return {"emailed": False, "email_error": str(e)}
    return {"emailed": True, "emailed_to": to}


class MyEmailIn(BaseModel):
    email: str | None = None
    notify: bool | None = None


@router.get("/api/me/email")
def my_email(user: dict = Depends(require_user)):
    from . import mailer
    u = auth.get_user(user["id"]) or {}
    return {"email": u.get("email") or "", "notify": u.get("email_notify") != 0, "mail_on": mailer.enabled()}


@router.put("/api/me/email")
def my_email_save(body: MyEmailIn, request: Request, user: dict = Depends(require_user)):
    verify_csrf(request)
    from . import db, mailer
    if body.email is not None:
        addr = body.email.strip()
        if addr and not mailer.valid_address(addr):
            raise HTTPException(400, "That isn't a valid email address.")
        with db.connect() as c:
            c.execute("UPDATE users SET email=? WHERE id=?", (addr or None, user["id"]))
        _audit("user.email", request, user, user, "email address changed" if addr else "email address removed")
    if body.notify is not None:
        with db.connect() as c:
            c.execute("UPDATE users SET email_notify=? WHERE id=?", (1 if body.notify else 0, user["id"]))
    return my_email(user)
