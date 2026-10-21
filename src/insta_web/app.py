"""FastAPI application for the onboarding vertical slice."""
import hmac
import logging
from datetime import date, timedelta
import math
import secrets
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.middleware.sessions import SessionMiddleware

from insta_sync.errors import MetaApiError, SheetsError

from . import audit, google_oidc
from . import ingestion as ing
from . import meta_callbacks
from . import milestones as ms
from . import models as m
from . import services as svc
from . import applier as ap
from . import health as hl
from . import reports as rp
from . import planner as pl
from . import sheet_sync as ss
from . import sheet_ux as ux
from . import passwords as pw
from . import metric_history as mh
from . import sheet_inspect as si
from . import sources as src_svc
from . import worker as wk
from .sheet_inspect import SheetsReader
from .sheet_writer import SheetsWriter
from .google_oidc import GoogleOAuth
from .db import as_utc, make_engine, make_session_factory, utcnow
from .meta_connector import (GraphFactories, InstagramOAuth, MetaOAuth, build_instagram_login_url,
                             build_login_url, default_graph_factories)
from .security import CryptoError, TokenCipher, install_log_redaction, redact
from .settings import REQUIRED_INSTAGRAM_PERMISSIONS, REQUIRED_META_PERMISSIONS, Settings, load_settings

log = logging.getLogger("insta_web")
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def format_metric(value) -> str:
    """Display a stored metric value: integral values with thousands separators and
    no decimals (2518185.0 -> '2,518,185'); fractional values keep up to 4 decimals
    without trailing zeros (12.5 -> '12.5'). None -> '' (callers show status instead)."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


TEMPLATES.env.filters["metric"] = format_metric
TEMPLATES.env.filters["local"] = ux.local_time   # "21 Oct, 3:30 PM IST"
TEMPLATES.env.filters["localfull"] = ux.local_full    # "2026-10-21 15:30 IST"
TEMPLATES.env.filters["localdate"] = ux.local_date
TEMPLATES.env.filters["localclock"] = ux.local_clock

EXPIRY_WARN_DAYS = 14


def token_expiry_state(expires_at, now=None) -> dict:
    """Facebook long-lived user tokens (~60 days) cannot be refreshed server-side; the
    documented path is the login flow again, i.e. Reconnect. So we warn ahead of expiry."""
    if expires_at is None:
        return {"state": "unknown", "days": None}
    now = now or utcnow()
    days = (as_utc(expires_at) - now).total_seconds() / 86400
    if days <= 0:
        return {"state": "expired", "days": 0}
    return {"state": "expiring" if days <= EXPIRY_WARN_DAYS else "ok", "days": int(days)}
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


class LoginRequired(Exception):
    pass


class PasswordChangeRequired(Exception):
    """Signed in with a temporary password: only the change-password page is open."""


def local_host_redirect(host_header: str, path: str, query: str, redirect_uri: str) -> str | None:
    """If the request came in on 127.0.0.1:<port> while the configured OAuth redirect
    URI uses localhost:<same port>, return the same path+query on localhost so the
    session cookie matches the host Meta redirects back to. The target scheme/host/
    port come only from the configured redirect URI (never from the request), so
    this cannot redirect anywhere else."""
    target = urlsplit(redirect_uri)
    if target.hostname != "localhost" or not target.port:
        return None
    if host_header.strip().lower() != f"127.0.0.1:{target.port}":
        return None
    # Collapse leading slashes: keeps the path relative to our own origin.
    safe_path = "/" + path.lstrip("/")
    return urlunsplit((target.scheme, f"localhost:{target.port}", safe_path, query, ""))


class CsrfError(Exception):
    pass


def create_app(settings: Settings | None = None, *, session_factory=None,
               graph_factory=None, oauth=None, google_oauth=None, sheets_reader_factory=None,
               sheets_writer_factory=None, instagram_oauth=None, instagram_graph_factory=None) -> FastAPI:
    settings = settings or load_settings()
    install_log_redaction()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))

    app = FastAPI(title="Instagram Reporting", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                       session_cookie="ir_session", same_site="lax",
                       https_only=not settings.is_development, max_age=8 * 3600)
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.middleware("http")
    async def canonical_local_host(request: Request, call_next):
        if request.method in ("GET", "HEAD"):
            target = local_host_redirect(request.headers.get("host", ""), request.url.path,
                                         request.url.query, settings.meta_redirect_uri)
            if target:
                return RedirectResponse(target, status_code=307)
        return await call_next(request)

    # One factory per connection provider; calling it directly is the Facebook Login client.
    defaults = default_graph_factories(settings)
    app.state.graph_factory = GraphFactories(graph_factory or defaults.facebook,
                                             instagram_graph_factory or graph_factory or defaults.instagram)
    app.state.oauth = oauth or MetaOAuth(settings)
    app.state.instagram_oauth = instagram_oauth or InstagramOAuth(settings)
    app.state.google_oauth = google_oauth or GoogleOAuth(settings)
    # Read-only Sheets access (spreadsheets.readonly scope) for Phase 5/6.
    app.state.sheets_reader_factory = sheets_reader_factory or (
        lambda sid: SheetsReader(settings.google_service_account_file, sid))
    # Phase 8 writer (read-write scope). Only used by the guarded apply, which refuses to run
    # unless SHEETS_WRITE_ENABLED is on and writes are allowed and approved for the sheet.
    app.state.sheets_writer_factory = sheets_writer_factory or (
        lambda sid: SheetsWriter(settings.google_service_account_file, sid))

    # ------------------------------------------------------------ dependencies
    def get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    def current_user(request: Request, db=Depends(get_db)) -> m.User:
        uid = request.session.get("user_id")
        user = db.get(m.User, uid) if uid else None
        if user is None or not user.is_active:
            raise LoginRequired()
        if (user.must_change_password and request.session.get("auth") == "password"
                and request.url.path not in ("/account/password", "/logout")):
            raise PasswordChangeRequired()
        return user

    def csrf_token(request: Request) -> str:
        tok = request.session.get("csrf")
        if not tok:
            tok = request.session["csrf"] = secrets.token_urlsafe(32)
        return tok

    async def check_csrf(request: Request):
        form = await request.form()
        sent = form.get("csrf_token") or request.headers.get("x-csrf-token", "")
        expected = request.session.get("csrf", "")
        if not expected or not hmac.compare_digest(str(sent), expected):
            raise CsrfError()

    def cipher() -> TokenCipher:
        return TokenCipher(settings.token_encryption_key)

    def render(request, name, status_code=200, **ctx):
        ctx.setdefault("user", None)
        ctx["csrf"] = csrf_token(request)
        ctx["settings"] = settings
        ctx["flash"] = request.session.pop("flash", None)
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status_code)

    def flash(request, kind, text):
        request.session["flash"] = {"kind": kind, "text": text}

    # ------------------------------------------------------------ error handlers
    @app.exception_handler(LoginRequired)
    async def _login_required(request, exc):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(PasswordChangeRequired)
    async def _password_change_required(request, exc):
        return RedirectResponse("/account/password", status_code=303)

    def _session_user(request):
        """Signed-in, active user for page chrome on error pages (None otherwise)."""
        uid = request.session.get("user_id")
        if not uid:
            return None
        with session_factory() as db:
            user = db.get(m.User, uid)
            if user is None or not user.is_active:
                return None
            db.expunge(user)
            return user

    @app.exception_handler(svc.AccessDenied)
    async def _denied(request, exc):
        return render(request, "error.html", status_code=404, user=_session_user(request),
                      title="Not found", message="This item does not exist or you do not have access to it. If you need it, ask an admin or your studio manager to give you access to the client it belongs to.")

    @app.exception_handler(CsrfError)
    async def _csrf(request, exc):
        return render(request, "error.html", status_code=403,
                      title="Form expired", message="Please reload the page and try again.")

    # ------------------------------------------------------------ liveness (no sign-in, no data)
    @app.get("/healthz")
    def healthz(db=Depends(get_db)):
        from . import ops
        summary = ops.health_summary(db)
        return JSONResponse(summary, status_code=200 if summary["status"] == "ok" else 503)

    # ------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        return render(request, "login.html")

    @app.post("/login/password", dependencies=[Depends(check_csrf)])
    def password_login(request: Request, email: str = Form(...), password: str = Form(...), db=Depends(get_db)):
        """Invite-only email + password sign-in. One generic message for unknown email, wrong
        password, no password set or deactivated user (no hint which). 5 misses lock 15 minutes."""
        email, now = email.strip().lower(), utcnow()
        generic = "Email or password is not correct. If you don't have a password, ask your admin."

        def fail(reason, message=generic, target=None):
            audit.record(db, "auth.password_login", actor_label="anonymous", outcome="failed",
                         entity_type="user" if target else None, entity_id=target.id if target else None,
                         details={"reason": reason})
            flash(request, "error", message)
            return RedirectResponse("/login", status_code=303)

        user = db.scalar(select(m.User).where(m.User.email == email))
        if user is None or not user.password_hash or not user.is_active:
            pw.burn_time(password)
            return fail("unknown_or_unavailable")
        if user.locked_until and as_utc(user.locked_until) > now:
            pw.burn_time(password)
            return fail("locked", "Too many wrong attempts. Wait 15 minutes, then try again.", user)
        if not pw.verify_password(password, user.password_hash):
            user.failed_logins = (user.failed_logins or 0) + 1
            locked = user.failed_logins >= pw.LOCK_AFTER
            if locked:
                user.locked_until, user.failed_logins = now + pw.LOCK_FOR, 0
            db.commit()
            return fail("locked_now" if locked else "wrong_password",
                        "Too many wrong attempts. Wait 15 minutes, then try again." if locked else generic, user)
        if user.must_change_password and user.password_expires_at and as_utc(user.password_expires_at) < now:
            return fail("temporary_expired", "This temporary password has expired. Ask your admin for a new one.", user)
        user.failed_logins, user.locked_until = 0, None
        db.commit()
        request.session.clear()                       # new session on login (no fixation)
        request.session["user_id"], request.session["auth"] = user.id, "password"
        audit.record(db, "auth.password_login", actor=user, entity_type="user", entity_id=user.id,
                     details={"temporary": bool(user.must_change_password)})
        return RedirectResponse("/account/password" if user.must_change_password else "/", status_code=303)

    @app.get("/account/password", response_class=HTMLResponse)
    def password_page(request: Request, user=Depends(current_user)):
        return render(request, "password.html", user=user, forced=user.must_change_password, problems=[])

    @app.post("/account/password", response_class=HTMLResponse, dependencies=[Depends(check_csrf)])
    def password_change(request: Request, current: str = Form(""), new: str = Form(...), confirm: str = Form(...),
                        user=Depends(current_user), db=Depends(get_db)):
        problems = []
        if user.password_hash and not pw.verify_password(current, user.password_hash):
            problems.append("Your current password is not correct.")
        if new != confirm:
            problems.append("The two new passwords are not the same.")
        problems += pw.password_problems(new, user.email)
        if user.password_hash and new == current:
            problems.append("Choose a password different from the current one.")
        if problems:
            return render(request, "password.html", status_code=400, user=user,
                          forced=user.must_change_password, problems=problems)
        user.password_hash, user.password_set_at = pw.hash_password(new), utcnow()
        user.must_change_password, user.password_expires_at = False, None
        user.failed_logins, user.locked_until = 0, None
        db.commit()
        audit.record(db, "user.password_changed", actor=user, entity_type="user", entity_id=user.id)
        request.session.clear()                       # fresh session after a password change
        request.session["user_id"], request.session["auth"] = user.id, "password"
        flash(request, "ok", "Your password is saved. Use it next time you sign in with your email.")
        return RedirectResponse("/", status_code=303)

    if settings.dev_login_enabled:
        def _loopback_only(request: Request):
            host = request.client.host if request.client else ""
            if host not in LOOPBACK:
                raise svc.AccessDenied("dev login")

        @app.get("/dev/login", response_class=HTMLResponse)
        def dev_login_page(request: Request, db=Depends(get_db)):
            _loopback_only(request)
            users = list(db.scalars(select(m.User).order_by(m.User.email)))
            return render(request, "dev_login.html", users=users, roles=m.ROLES)

        @app.post("/dev/login", dependencies=[Depends(check_csrf)])
        def dev_login(request: Request, email: str = Form(...), name: str = Form(""),
                      role: str = Form("CREATOR"), db=Depends(get_db)):
            _loopback_only(request)
            email = email.strip().lower()
            if role not in m.ROLES or "@" not in email:
                flash(request, "error", "Enter a valid email and role.")
                return RedirectResponse("/dev/login", status_code=303)
            user = db.scalar(select(m.User).where(m.User.email == email))
            if user is None:
                user = m.User(email=email, name=name.strip() or email.split("@")[0], role=role)
                db.add(user)
                db.commit()
            request.session.clear()
            request.session["user_id"] = user.id
            log.warning("DEV LOGIN used for %s (development only)", email)
            audit.record(db, "auth.dev_login", actor=user, entity_type="user", entity_id=user.id)
            return RedirectResponse("/", status_code=303)

    @app.get("/auth/google/start")
    def google_start(request: Request):
        if not settings.google_configured:
            return render(request, "error.html", status_code=503, title="Google sign-in not configured",
                          message="Missing: " + ", ".join(settings.missing_google_settings()))
        return RedirectResponse(google_oidc.begin(request.session, settings), status_code=303)

    @app.get("/auth/google/callback", response_class=HTMLResponse)
    def google_callback(request: Request, state: str | None = None, code: str | None = None,
                        error: str | None = None, db=Depends(get_db)):
        def fail(reason):
            log.warning("Google sign-in rejected: %s", reason)
            audit.record(db, "auth.google_login", actor_label="anonymous", outcome="failed",
                         details={"reason": reason})
            message = {
                "not_invited": "This Google account has not been added to Instagram Reporting. "
                               "Ask an admin to add your email on the Users page, then sign in again.",
                "user_disabled": "Your access has been turned off. Ask an admin if this is a mistake.",
                "wrong_domain": f"Only @{settings.google_workspace_domain} accounts can sign in here.",
            }.get(reason, "Google sign-in could not be completed. Start again from Sign in.") + f" (code: {reason})"
            return render(request, "error.html", status_code=401, title="Sign-in failed", message=message)
        if not settings.google_configured:
            return fail("not_configured")
        try:
            nonce, verifier = google_oidc.take_flow(request.session, state)
            if error or not code:
                return fail(f"google_error:{error or 'no_code'}")
            claims = app.state.google_oauth.verify(app.state.google_oauth.exchange_code(code, verifier))
            email, subject = google_oidc.validate_claims(claims, client_id=settings.google_client_id,
                                                         domain=settings.google_workspace_domain, nonce=nonce)
            # Identified by `sub`; email only links a verified identity once (see resolve_user).
            user, how = google_oidc.resolve_user(db, email, subject, str(claims.get("name") or ""))
        except google_oidc.OidcError as e:
            db.rollback()
            return fail(e.reason)
        request.session.clear()  # new session on login (no fixation)
        request.session["user_id"] = user.id
        audit.record(db, "auth.google_login", actor=user, entity_type="user", entity_id=user.id,
                     details={"identity": how})
        return RedirectResponse("/", status_code=303)

    @app.post("/logout", dependencies=[Depends(check_csrf)])
    def logout(request: Request, db=Depends(get_db)):
        uid = request.session.get("user_id")
        user = db.get(m.User, uid) if uid else None
        if user:
            audit.record(db, "auth.logout", actor=user, entity_type="user", entity_id=user.id)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # ------------------------------------------------------------ dashboard
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, user=Depends(current_user), db=Depends(get_db)):
        accounts = svc.visible_accounts(db, user)
        rows = [(a, svc.latest_result(db, a.id), ing.latest_run(db, a.id)) for a in accounts]
        connections = list(db.scalars(select(m.MetaConnection).where(
            m.MetaConnection.owner_user_id == user.id).order_by(m.MetaConnection.id)))
        expiry = {c.id: token_expiry_state(c.token_expires_at) for c in connections}
        cycle = wk.latest_cycles(db, 1)
        ids = svc.accessible_client_ids(db, user)
        q = select(m.SheetSource).order_by(m.SheetSource.id)
        if ids is not None:
            q = q.where(m.SheetSource.client_id.in_(ids or {-1}))
        sheets = list(db.scalars(q))
        sheet_states = {s.id: ux.sheet_state(settings, s) for s in sheets}
        has_clients = bool(svc.visible_clients(db, user))
        checklist = [   # (done, text, link)
            (has_clients, "Create a client" if svc.can_manage_clients(user) else "Get access to a client (ask a manager)",
             "/clients" if svc.can_manage_clients(user) else None),
            (bool(rows), "Connect an Instagram account", "/connect" if has_clients else None),
            (bool(sheets), "Connect a Google Sheet", "/sources" if has_clients else None),
            (any(st["steps"]["approval"] for st in sheet_states.values()),
             "Turn on filling for a sheet" + ("" if svc.can_manage_clients(user) else " (a manager approves it)"),
             f"/sources/{sheets[0].id}" if sheets else None),
        ]
        return render(request, "dashboard.html", user=user, rows=rows, connections=connections,
                      expiry=expiry, cycle=cycle[0] if cycle and svc.is_admin(user) else None,
                      can_toggle=svc.can_manage_clients(user), has_clients=has_clients,
                      sheets=sheets, sheet_states=sheet_states, checklist=checklist)

    # ------------------------------------------------------------ clients & brands
    @app.get("/clients", response_class=HTMLResponse)
    def clients_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        clients = svc.visible_clients(db, user)
        members = {c.id: svc.client_members(db, c.id) for c in clients}
        removable = {c.id: {u.id for u in members[c.id] if svc.can_manage_membership(db, user, c.id, u)}
                     for c in clients}
        return render(request, "clients.html", user=user, clients=clients, members=members,
                      removable=removable, all_users=svc.assignable_users(db, user),
                      can_manage=svc.can_manage_clients(user))

    @app.post("/clients", dependencies=[Depends(check_csrf)])
    def create_client(request: Request, name: str = Form(...), timezone: str = Form(m.DEFAULT_CLIENT_TZ),
                      user=Depends(current_user), db=Depends(get_db)):
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("create client")
        name, timezone = name.strip(), (timezone or m.DEFAULT_CLIENT_TZ).strip()
        if not name:
            flash(request, "error", "Client name is required.")
            return RedirectResponse("/clients", status_code=303)
        if not rp.valid_timezone(timezone):
            flash(request, "error", f"'{timezone}' is not a valid timezone (use a name like Asia/Kolkata).")
            return RedirectResponse("/clients", status_code=303)
        client = m.Client(name=name, timezone=timezone)
        db.add(client)
        try:
            db.flush()
            # Every client starts with one brand of the same name, so accounts can be filed at once
            # (more brands can be added on this page later).
            db.add(m.Brand(client_id=client.id, name=name))
            if not svc.is_admin(user):
                db.add(m.ClientMembership(user_id=user.id, client_id=client.id))
            db.commit()
            audit.record(db, "client.create", actor=user, entity_type="client", entity_id=client.id,
                         client_id=client.id, details={"name": name})
            flash(request, "ok", f"Client '{name}' created.")
        except IntegrityError:
            db.rollback()
            flash(request, "error", f"A client named '{name}' already exists.")
        return RedirectResponse("/clients", status_code=303)

    @app.post("/clients/{client_id}/brands", dependencies=[Depends(check_csrf)])
    def create_brand(request: Request, client_id: int, name: str = Form(...),
                     user=Depends(current_user), db=Depends(get_db)):
        svc.require_client(db, user, client_id)
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("create brand")
        name = name.strip()
        if name:
            brand = m.Brand(client_id=client_id, name=name)
            db.add(brand)
            try:
                db.commit()
                audit.record(db, "brand.create", actor=user, entity_type="brand", entity_id=brand.id,
                             client_id=client_id, details={"name": name})
                flash(request, "ok", f"Brand '{name}' added.")
            except IntegrityError:
                db.rollback()
                flash(request, "error", f"Brand '{name}' already exists for this client.")
        return RedirectResponse("/clients", status_code=303)

    @app.post("/clients/{client_id}/members", dependencies=[Depends(check_csrf)])
    def add_member(request: Request, client_id: int, user_id: int = Form(...),
                   user=Depends(current_user), db=Depends(get_db)):
        svc.require_client(db, user, client_id)
        target = db.get(m.User, user_id)
        if target is None or not svc.can_manage_membership(db, user, client_id, target):
            raise svc.AccessDenied("membership")
        if not target.is_active:
            flash(request, "error", f"{target.email} is deactivated. Reactivate the user first.")
            return RedirectResponse("/clients", status_code=303)
        exists = db.scalar(select(m.ClientMembership).where(m.ClientMembership.user_id == user_id,
                                                            m.ClientMembership.client_id == client_id))
        if not exists and target.role != "ADMIN":
            db.add(m.ClientMembership(user_id=user_id, client_id=client_id))
            db.commit()
            audit.record(db, "membership.add", actor=user, entity_type="user", entity_id=user_id,
                         client_id=client_id)
        flash(request, "ok", "Member added.")
        return RedirectResponse("/clients", status_code=303)

    @app.post("/clients/{client_id}/members/{user_id}/remove", dependencies=[Depends(check_csrf)])
    def remove_member(request: Request, client_id: int, user_id: int,
                      user=Depends(current_user), db=Depends(get_db)):
        client = svc.require_client(db, user, client_id)
        target = db.get(m.User, user_id)
        if target is None or not svc.can_manage_membership(db, user, client_id, target):
            raise svc.AccessDenied("membership")
        ms = db.scalar(select(m.ClientMembership).where(m.ClientMembership.user_id == user_id,
                                                        m.ClientMembership.client_id == client_id))
        if ms is not None:
            db.delete(ms)
            # An assignee must keep access to the account's client; clear stale assignments.
            unassigned = list(db.scalars(select(m.InstagramAccount).where(
                m.InstagramAccount.client_id == client_id, m.InstagramAccount.assigned_user_id == user_id)))
            for acc in unassigned:
                acc.assigned_user_id = None
            db.commit()
            audit.record(db, "membership.remove", actor=user, entity_type="user", entity_id=user_id,
                         client_id=client_id, details={"accounts_unassigned": len(unassigned)})
        flash(request, "ok", f"Removed {target.email} from {client.name}.")
        return RedirectResponse("/clients", status_code=303)

    # ------------------------------------------------------------ users (ADMIN) and own account
    def _require_admin(user):
        if not svc.is_admin(user):
            raise svc.AccessDenied("users")

    @app.get("/users", response_class=HTMLResponse)
    def users_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        _require_admin(user)
        users = list(db.scalars(select(m.User).order_by(m.User.is_active.desc(), m.User.email)))
        idents = {i.user_id: i for i in db.scalars(select(m.UserIdentity))}
        memberships = {}
        for ms, cname in db.execute(select(m.ClientMembership, m.Client.name)
                                    .join(m.Client, m.Client.id == m.ClientMembership.client_id)
                                    .order_by(m.Client.name)):
            memberships.setdefault(ms.user_id, []).append(cname)
        return render(request, "users.html", user=user, users=users, idents=idents,
                      memberships=memberships, roles=m.ROLES)

    @app.post("/users", dependencies=[Depends(check_csrf)])
    def create_user(request: Request, email: str = Form(...), role: str = Form("CREATOR"),
                    with_password: str = Form(""), user=Depends(current_user), db=Depends(get_db)):
        """Pre-provision a team member. They sign in with Google using this exact email (the first
        verified sign-in links the identity), or, with `with_password`, with a temporary password
        shown once now and replaced by the person at first sign-in."""
        _require_admin(user)
        email = email.strip().lower()
        domain = settings.google_workspace_domain
        if role not in m.ROLES or email.count("@") != 1 or email.startswith("@") or email.endswith("@") \
                or " " in email:
            flash(request, "error", "Enter a valid email address and role.")
            return RedirectResponse("/users", status_code=303)
        if domain and email.rsplit("@", 1)[1] != domain:
            flash(request, "error", f"Only @{domain} accounts can sign in; '{email}' could never log in.")
            return RedirectResponse("/users", status_code=303)
        if db.scalar(select(m.User).where(m.User.email == email)) is not None:
            flash(request, "error", f"{email} already exists.")
            return RedirectResponse("/users", status_code=303)
        new = m.User(email=email, name=email.split("@")[0], role=role)
        db.add(new)
        db.commit()
        audit.record(db, "user.create", actor=user, entity_type="user", entity_id=new.id,
                     details={"role": role})
        if with_password:
            return _issue_temporary_password(request, db, user, new)
        flash(request, "ok", f"Added {email} as {role}. Give them client access on the Clients page.")
        return RedirectResponse("/users", status_code=303)

    @app.post("/users/{user_id}/role", dependencies=[Depends(check_csrf)])
    def change_role(request: Request, user_id: int, role: str = Form(...),
                    user=Depends(current_user), db=Depends(get_db)):
        _require_admin(user)
        target = db.get(m.User, user_id)
        if target is None:
            raise svc.AccessDenied("user")
        if role not in m.ROLES:
            flash(request, "error", "Unknown role.")
        elif target.id == user.id:
            flash(request, "error", "You cannot change your own role (ask another admin).")
        elif target.role != role:
            old, target.role = target.role, role
            db.commit()
            audit.record(db, "user.set_role", actor=user, entity_type="user", entity_id=target.id,
                         details={"from": old, "to": role})
            flash(request, "ok", f"{target.email}: {old} -> {role}.")
        return RedirectResponse("/users", status_code=303)

    def _issue_temporary_password(request, db, admin, target):
        """Set a fresh temporary password and show it ONCE (rendered, never stored in the session)."""
        temp = pw.temporary_password()
        target.password_hash, target.password_set_at = pw.hash_password(temp), utcnow()
        target.must_change_password, target.password_expires_at = True, utcnow() + pw.TEMP_VALID_FOR
        target.failed_logins, target.locked_until = 0, None
        db.commit()
        audit.record(db, "user.temporary_password", actor=admin, entity_type="user", entity_id=target.id,
                     details={"expires": str(target.password_expires_at)})
        resp = render(request, "temp_password.html", user=admin, target=target, temp=temp,
                      sign_in_url=str(request.base_url).rstrip("/") + "/login")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/users/{user_id}/temp-password", response_class=HTMLResponse, dependencies=[Depends(check_csrf)])
    def user_temp_password(request: Request, user_id: int, user=Depends(current_user), db=Depends(get_db)):
        _require_admin(user)
        target = db.get(m.User, user_id)
        if target is None or target.id == user.id:
            raise svc.AccessDenied("user")
        if not target.is_active:
            flash(request, "error", "Reactivate the user first.")
            return RedirectResponse("/users", status_code=303)
        return _issue_temporary_password(request, db, user, target)

    @app.post("/users/{user_id}/remove-password", dependencies=[Depends(check_csrf)])
    def user_remove_password(request: Request, user_id: int, user=Depends(current_user), db=Depends(get_db)):
        _require_admin(user)
        target = db.get(m.User, user_id)
        if target is None or target.id == user.id:
            raise svc.AccessDenied("user")
        target.password_hash = target.password_set_at = target.password_expires_at = target.locked_until = None
        target.must_change_password, target.failed_logins = False, 0
        db.commit()
        audit.record(db, "user.password_removed", actor=user, entity_type="user", entity_id=target.id)
        flash(request, "ok", f"{target.email} can no longer sign in with a password (Google sign-in still works).")
        return RedirectResponse("/users", status_code=303)

    @app.post("/users/{user_id}/{action}", dependencies=[Depends(check_csrf)])
    def set_active(request: Request, user_id: int, action: str,
                   user=Depends(current_user), db=Depends(get_db)):
        _require_admin(user)
        target = db.get(m.User, user_id)
        if action not in ("deactivate", "activate") or target is None:
            raise svc.AccessDenied("user")
        if target.id == user.id:
            flash(request, "error", "You cannot deactivate your own account.")
            return RedirectResponse("/users", status_code=303)
        active = action == "activate"
        if target.is_active != active:
            target.is_active = active
            db.commit()
            audit.record(db, f"user.{action}", actor=user, entity_type="user", entity_id=target.id)
        flash(request, "ok", f"{target.email} reactivated." if active
              else f"{target.email} deactivated. Their open sessions stop working immediately.")
        return RedirectResponse("/users", status_code=303)

    @app.get("/account", response_class=HTMLResponse)
    def account_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        ident = db.scalar(select(m.UserIdentity).where(m.UserIdentity.user_id == user.id))
        assigned = list(db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.assigned_user_id == user.id)
                                   .order_by(m.InstagramAccount.ig_username)))
        return render(request, "account.html", user=user, ident=ident, clients=svc.visible_clients(db, user),
                      assigned=assigned, is_admin=svc.is_admin(user),
                      can_manage=svc.can_manage_clients(user))

    # ------------------------------------------------------------ Meta OAuth
    def _config_problems() -> list[str]:
        problems = settings.missing_meta_settings()
        try:
            cipher()
        except CryptoError as e:
            problems.append(f"TOKEN_ENCRYPTION_KEY ({e})")
        return problems

    def _instagram_problems() -> list[str]:
        problems = settings.missing_instagram_settings()
        try:
            cipher()
        except CryptoError as e:
            problems.append(f"TOKEN_ENCRYPTION_KEY ({e})")
        return problems

    @app.get("/connect", response_class=HTMLResponse)
    def connect_choice(request: Request, user=Depends(current_user), db=Depends(get_db)):
        return render(request, "connect.html", user=user, has_clients=bool(svc.visible_clients(db, user)),
                      instagram_ready=not _instagram_problems(), facebook_ready=not _config_problems())

    @app.get("/connect/instagram")
    def connect_instagram(request: Request, user=Depends(current_user), db=Depends(get_db)):
        problems = _instagram_problems()
        if problems:
            return render(request, "connect_unconfigured.html", user=user, problems=problems,
                          provider="instagram", status_code=503)
        state = svc.create_oauth_state(db, user)
        return RedirectResponse(build_instagram_login_url(settings, state), status_code=303)

    @app.get("/auth/instagram/callback", response_class=HTMLResponse)
    def instagram_callback(request: Request, state: str | None = None, code: str | None = None,
                           error: str | None = None, error_reason: str | None = None,
                           error_description: str | None = None,
                           user=Depends(current_user), db=Depends(get_db)):
        try:
            svc.consume_oauth_state(db, user, state)
        except svc.StateError as e:
            log.warning("Instagram callback rejected: state %s", e.reason)
            return render(request, "error.html", status_code=400, user=user, title="Login link invalid",
                          message=f"The Instagram login could not be verified (state {e.reason}). "
                                  "Start again from Connect Instagram.")
        if error or not code:
            denied = error == "access_denied" or error_reason == "user_denied"
            audit.record(db, "instagram.connect", actor=user, outcome="cancelled" if denied else "failed",
                         details={"error": redact(error or "no_code")})
            return render(request, "error.html", status_code=400, user=user,
                          title="Instagram connection cancelled" if denied else "Instagram connection failed",
                          message=("Instagram access was not approved, so nothing was connected. Start again from "
                                   "Connect Instagram and choose Allow for every requested permission."
                                   if denied else redact(error_description or error or
                                                         "Instagram returned no authorization code.")))
        problems = _instagram_problems()
        if problems:
            return render(request, "connect_unconfigured.html", user=user, problems=problems,
                          provider="instagram", status_code=503)
        try:
            token = app.state.instagram_oauth.exchange_code(code)
            graph = app.state.graph_factory.for_provider(m.PROVIDER_INSTAGRAM)(token.access_token)
            outcome = svc.complete_instagram_connection(db, cipher(), user, token, graph)
        except svc.ConnectError as e:
            db.rollback()
            audit.record(db, "instagram.connect", actor=user, outcome="rejected", details={"reason": str(e)[:200]})
            return render(request, "error.html", status_code=400, user=user,
                          title="This Instagram account cannot be connected", message=str(e))
        except MetaApiError as e:
            db.rollback()
            log.warning("Instagram connection failed: %s", e.kind)
            audit.record(db, "instagram.connect", actor=user, outcome="failed",
                         details={"kind": e.kind, "error_code": e.code})
            return render(request, "error.html", status_code=502, user=user,
                          title="Instagram connection failed", message=redact(str(e)))
        audit.record(db, "instagram.connect", actor=user, entity_type="meta_connection",
                     entity_id=outcome.connection.id,
                     outcome="ok" if not outcome.missing else "missing_permissions",
                     details={"ig_user_id": outcome.connection.fb_user_id, "missing_permissions": outcome.missing})
        return RedirectResponse(f"/connections/{outcome.connection.id}", status_code=303)

    @app.get("/connect/meta")
    def connect_meta(request: Request, user=Depends(current_user), db=Depends(get_db)):
        problems = _config_problems()
        if problems:
            return render(request, "connect_unconfigured.html", user=user, problems=problems,
                          status_code=503)
        state = svc.create_oauth_state(db, user)
        return RedirectResponse(build_login_url(settings, state), status_code=303)

    @app.get("/auth/meta/callback", response_class=HTMLResponse)
    def meta_callback(request: Request, state: str | None = None, code: str | None = None,
                      error: str | None = None, error_description: str | None = None,
                      user=Depends(current_user), db=Depends(get_db)):
        try:
            svc.consume_oauth_state(db, user, state)
        except svc.StateError as e:
            log.warning("OAuth callback rejected: state %s", e.reason)
            return render(request, "error.html", status_code=400, user=user, title="Login link invalid",
                          message=f"The Instagram login could not be verified (state {e.reason}). "
                                  "Start again from Connect Instagram.")
        if error or not code:
            return render(request, "error.html", status_code=400, user=user,
                          title="Instagram connection cancelled",
                          message=redact(error_description or error or "No authorization code was returned."))
        problems = _config_problems()
        if problems:
            return render(request, "connect_unconfigured.html", user=user, problems=problems,
                          status_code=503)
        try:
            token = app.state.oauth.exchange_code(code)
            outcome = svc.complete_connection(db, cipher(), user, token,
                                              app.state.graph_factory(token.access_token))
        except MetaApiError as e:
            db.rollback()
            log.warning("Meta connection failed: %s", e.kind)
            audit.record(db, "meta.connect", actor=user, outcome="failed",
                         details={"kind": e.kind, "error_code": e.code})
            return render(request, "error.html", status_code=502, user=user,
                          title="Instagram connection failed", message=redact(str(e)))
        audit.record(db, "meta.connect", actor=user, entity_type="meta_connection",
                     entity_id=outcome.connection.id,
                     outcome="ok" if not outcome.missing else "missing_permissions",
                     details={"discovered": len(outcome.discovered), "missing_permissions": outcome.missing})
        return RedirectResponse(f"/connections/{outcome.connection.id}", status_code=303)

    @app.get("/connections/{connection_id}", response_class=HTMLResponse)
    def connection_page(request: Request, connection_id: int, user=Depends(current_user),
                        db=Depends(get_db)):
        conn = svc.require_connection(db, user, connection_id)
        discovered = list(db.scalars(select(m.DiscoveredAccount).where(
            m.DiscoveredAccount.connection_id == conn.id).order_by(m.DiscoveredAccount.ig_username)))
        existing = {a.ig_user_id: a for a in db.scalars(select(m.InstagramAccount).where(
            m.InstagramAccount.ig_user_id.in_([d.ig_user_id for d in discovered] or ["-"])))}
        clients = svc.visible_clients(db, user)
        assignees = {c.id: svc.users_with_client_access(db, c.id) for c in clients}
        return render(request, "connection.html", user=user, conn=conn, discovered=discovered,
                      existing=existing, clients=clients, assignees=assignees,
                      required=(REQUIRED_INSTAGRAM_PERMISSIONS if conn.provider == m.PROVIDER_INSTAGRAM
                                else REQUIRED_META_PERMISSIONS),
                      can_view=lambda cid: svc.can_access_client(db, user, cid))

    @app.post("/connections/{connection_id}/select", dependencies=[Depends(check_csrf)])
    async def select_accounts(request: Request, connection_id: int, user=Depends(current_user),
                              db=Depends(get_db)):
        form = await request.form()
        selections = []
        for key in form.keys():
            if not key.startswith("select_"):
                continue
            did = int(key.removeprefix("select_"))
            brand_id = form.get(f"brand_{did}")
            if not brand_id:
                flash(request, "error", "Choose a client/brand for every selected account.")
                return RedirectResponse(f"/connections/{connection_id}", status_code=303)
            brand = db.get(m.Brand, int(brand_id))
            if brand is None:
                raise svc.AccessDenied("brand")
            assignee = form.get(f"assignee_{did}")
            selections.append(svc.Selection(did, brand.client_id, brand.id,
                                            int(assignee) if assignee else None))
        try:
            accs = svc.select_accounts(db, user, connection_id, selections)
        except svc.SelectionError as e:
            db.rollback()
            flash(request, "error", str(e))
            return RedirectResponse(f"/connections/{connection_id}", status_code=303)
        for a in accs:
            audit.record(db, "account.select", actor=user, entity_type="instagram_account", entity_id=a.id,
                         client_id=a.client_id, details={"username": a.ig_username, "brand_id": a.brand_id,
                                                         "assigned_user_id": a.assigned_user_id,
                                                         "enabled": a.enabled}, commit=False)
        db.commit()
        flash(request, "ok", f"Connected {len(accs)} account(s). Run a test fetch to verify access.")
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------ test fetch
    @app.post("/accounts/{account_id}/test", dependencies=[Depends(check_csrf)])
    def test_account(request: Request, account_id: int, user=Depends(current_user),
                     db=Depends(get_db)):
        acc = svc.require_account(db, user, account_id)
        can_toggle = svc.can_manage_clients(user)
        if not acc.enabled:
            flash(request, "error", f"@{acc.ig_username} is disabled; enable it before fetching.")
            if request.headers.get("hx-request"):
                return render(request, "_account_row.html", user=user, a=acc, r=svc.latest_result(db, acc.id),
                              run=ing.latest_run(db, acc.id), can_toggle=can_toggle)
            return RedirectResponse("/", status_code=303)
        try:
            c = cipher()
        except CryptoError as e:
            result = svc._mark_failure(db, acc, "credential", f"{e}")
        else:
            result = svc.run_test_fetch(db, c, acc, app.state.graph_factory)
        if request.headers.get("hx-request"):
            return render(request, "_account_row.html", user=user, a=acc, r=result,
                          run=ing.latest_run(db, acc.id), can_toggle=can_toggle)
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------ account controls
    def _toggle(request, account_id, user, db, enabled: bool):
        acc = svc.require_account(db, user, account_id)
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("account control")
        if acc.enabled != enabled:
            acc.enabled = enabled
            db.commit()
            audit.record(db, "account.enable" if enabled else "account.disable", actor=user,
                         entity_type="instagram_account", entity_id=acc.id, client_id=acc.client_id,
                         details={"username": acc.ig_username})
        flash(request, "ok", f"@{acc.ig_username} {'enabled' if enabled else 'disabled'}.")
        return RedirectResponse("/", status_code=303)

    @app.post("/accounts/{account_id}/disable", dependencies=[Depends(check_csrf)])
    def disable_account(request: Request, account_id: int, user=Depends(current_user), db=Depends(get_db)):
        return _toggle(request, account_id, user, db, False)

    @app.post("/accounts/{account_id}/enable", dependencies=[Depends(check_csrf)])
    def enable_account(request: Request, account_id: int, user=Depends(current_user), db=Depends(get_db)):
        return _toggle(request, account_id, user, db, True)

    # ------------------------------------------------------------ media ingestion
    @app.post("/accounts/{account_id}/ingest", dependencies=[Depends(check_csrf)])
    def ingest_account(request: Request, account_id: int, user=Depends(current_user),
                       db=Depends(get_db)):
        acc = svc.require_account(db, user, account_id)
        if not acc.enabled:
            flash(request, "error", f"@{acc.ig_username} is disabled; enable it before running ingestion.")
            return RedirectResponse(f"/accounts/{account_id}/media", status_code=303)
        try:
            c = cipher()
        except CryptoError as e:
            flash(request, "error", f"Cannot run ingestion: {e}")
            return RedirectResponse(f"/accounts/{account_id}/media", status_code=303)
        try:
            run = ing.run_media_ingestion(db, c, acc, user, app.state.graph_factory,
                                          max_media=settings.ingest_max_media)
        except ing.AccountBusy as e:
            flash(request, "error", str(e))
            return RedirectResponse(f"/accounts/{account_id}/media", status_code=303)
        audit.record(db, "ingestion.manual", actor=user, entity_type="sync_run", entity_id=run.id,
                     client_id=acc.client_id, outcome={m.RUN_SUCCESS: "ok"}.get(run.status, run.status),
                     details={"account_id": acc.id, "status": run.status,
                              "media_processed": run.media_processed, "snapshots_ok": run.snapshots_ok})
        kind = "ok" if run.status == m.RUN_SUCCESS else "error"
        flash(request, kind, f"Ingestion {run.status}: {run.media_discovered} media listed "
                             f"({run.media_created} new), {run.media_processed} processed, "
                             f"{run.snapshots_ok} metric values stored."
                             + (f" {run.error_summary}" if run.error_summary else ""))
        return RedirectResponse(f"/accounts/{account_id}/media", status_code=303)

    @app.get("/accounts/{account_id}/media", response_class=HTMLResponse)
    def account_media(request: Request, account_id: int, user=Depends(current_user),
                      db=Depends(get_db)):
        acc = svc.require_account(db, user, account_id)
        views, totals = ing.media_overview(db, acc.id)
        runs = ing.recent_runs(db, acc.id)
        errors = ing.run_errors(db, runs[0].id) if runs else []
        milestones = {v.media.id: ms.milestone_for(db, v.media.id) for v in views}
        too_late = {v.media.id for v in views if v.media.published_at and v.media.first_seen_at
                    and ms.age_hours(v.media.published_at, v.media.first_seen_at) >= ms.LATE_HOURS}
        history = {v.media.id: mh.pairs(db, v.media.id, ("views", "reach", "total_interactions")) for v in views}
        return render(request, "media.html", user=user, a=acc, views=views, totals=totals,
                      runs=runs, errors=errors, max_media=settings.ingest_max_media, history=history,
                      milestones=milestones, too_late=too_late, ms_hours=(ms.MILESTONE_HOURS, ms.LATE_HOURS))


    # ------------------------------------------------------------ Phase 5/6: sheet sources (read-only)
    def _require_source(db, user, source_id):
        source = db.get(m.SheetSource, source_id)
        if source is None or not svc.can_access_client(db, user, source.client_id):
            raise svc.AccessDenied("source")
        return source

    def _service_account_email() -> str:
        """Public identifier of the app's Google service account (not a secret), shown so people
        know whom to share their sheet with."""
        try:
            import json
            with open(settings.google_service_account_file, encoding="utf-8") as fh:
                return str(json.load(fh).get("client_email", ""))
        except (OSError, ValueError, TypeError):
            return ""

    app.state.service_account_email = _service_account_email()

    def _sheet_error_text(e: SheetsError) -> str:
        who = app.state.service_account_email or "the service account email"
        hint = {"permission": f"Share the sheet with the service account ({who}) as Editor.",
                "not_found": f"Check the URL, and share the sheet with the service account ({who}) as Editor.",
                "api_disabled": "Enable the Google Sheets API for the service account's Cloud project.",
                "auth": "Check GOOGLE_SERVICE_ACCOUNT_FILE in .env."}.get(e.kind, "")
        return f"Google Sheets: {redact(str(e))[:300]} {hint}".strip()

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        ids = svc.accessible_client_ids(db, user)
        q = select(m.SheetSource).order_by(m.SheetSource.id)
        if ids is not None:
            q = q.where(m.SheetSource.client_id.in_(ids or {-1}))
        sources = list(db.scalars(q))
        return render(request, "sources.html", user=user, sources=sources,
                      states={s.id: ux.sheet_state(settings, s) for s in sources},
                      clients=svc.visible_clients(db, user), can_manage=True,  # members set up their sheets
                      service_account_email=app.state.service_account_email)

    @app.post("/sources/validate", response_class=HTMLResponse, dependencies=[Depends(check_csrf)])
    def source_validate(request: Request, client_id: int = Form(...), sheet: str = Form(...),
                        user=Depends(current_user), db=Depends(get_db)):
        svc.require_client(db, user, client_id)
        try:
            sid = si.parse_spreadsheet_ref(sheet)
            meta = src_svc.validate_access(app.state.sheets_reader_factory(sid))
        except ValueError as e:
            flash(request, "error", str(e))
            return RedirectResponse("/sources", status_code=303)
        except SheetsError as e:
            flash(request, "error", _sheet_error_text(e))
            return RedirectResponse("/sources", status_code=303)
        return render(request, "source_tabs.html", user=user, client=db.get(m.Client, client_id),
                      spreadsheet_id=sid, meta=meta)

    @app.post("/sources", dependencies=[Depends(check_csrf)])
    def source_create(request: Request, client_id: int = Form(...), spreadsheet_id: str = Form(...),
                      title: str = Form(""), tab: str = Form(...),
                      user=Depends(current_user), db=Depends(get_db)):
        svc.require_client(db, user, client_id)
        try:
            # Always connected read-only; a manager allows writes later on the sheet's page.
            source = src_svc.create_source(db, user, client_id, si.parse_spreadsheet_ref(spreadsheet_id), title,
                                           tab, app.state.sheets_reader_factory(spreadsheet_id))
        except (ValueError, src_svc.SourceError) as e:
            db.rollback()
            flash(request, "error", str(e))
            return RedirectResponse("/sources", status_code=303)
        except SheetsError as e:
            flash(request, "error", _sheet_error_text(e))
            return RedirectResponse("/sources", status_code=303)
        audit.record(db, "source.connect", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=client_id, details={"tab": tab, "writes_allowed": False})
        return RedirectResponse(f"/sources/{source.id}", status_code=303)

    @app.get("/sources/{source_id}", response_class=HTMLResponse)
    def source_page(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        """The simple sheet page: one status in plain words and four setup steps."""
        source = _require_source(db, user, source_id)
        confirmed = {mp.column_index: mp.field for mp in src_svc.mappings(db, source.id).values()}
        suggested = not confirmed
        choices = confirmed or ux.suggested_choices(source.inspection)
        plan_settings = pl.effective_settings(source)
        manager = svc.can_manage_clients(user)
        # What still stops a manager's approval, apart from "Allow writes" (which approving turns on).
        to_approve = [b for b in ss.approval_blockers(source) if b != src_svc.WRITES_NOT_ALLOWED]
        return render(request, "sheet.html", user=user, source=source, state=ux.sheet_state(settings, source),
                      summary=ux.column_summary(choices, source.inspection, plan_settings["window"]),
                      suggested=suggested, plan_settings=plan_settings, last_sync=ss.latest_run(db, source.id),
                      tz=source.client.timezone, intervals=ss.INTERVALS, sheet_windows=pl.sheet_windows(source),
                      window_labels=ms.WINDOW_LABELS, can_approve=manager, to_approve=to_approve,
                      service_account_email=app.state.service_account_email)

    @app.post("/sources/{source_id}/use-suggested", dependencies=[Depends(check_csrf)])
    def use_suggested_columns(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        """Step 1 in one click: confirm only the confident suggestions (same checks as the table)."""
        source = _require_source(db, user, source_id)
        choices = ux.suggested_choices(source.inspection)
        try:
            rows = src_svc.confirm_mapping(db, user, source, choices)
        except src_svc.SourceError as e:
            db.rollback()
            flash(request, "error", f"{e} Use 'Change columns' to pick them yourself.")
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        audit.record(db, "source.mapping_confirm", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id,
                     details={"fields": [f"{r.column_letter}={r.field}" for r in rows], "how": "suggested"})
        revoked = _revoke_writes(db, source, user, "mapping changed")
        if not source.sync_enabled:      # start checking on schedule: test runs only until approved
            source.sync_enabled, source.next_sync_at = True, utcnow()
            source.sync_settings_updated_at, source.sync_settings_updated_by_user_id = utcnow(), user.id
            db.commit()
        flash(request, "ok", "Columns saved." + (" Approval was withdrawn because the columns changed." if revoked else ""))
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/start-filling", dependencies=[Depends(check_csrf)])
    def start_filling(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        """Manager/admin: "Allow writes" + "Approve writes" in one step, with exactly the same
        checks (recent test run, same header layout, valid mapping and age). The server-wide
        SHEETS_WRITE_ENABLED switch still decides whether anything is written."""
        source = _require_source(db, user, source_id)
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("start filling")
        problems = [b for b in ss.approval_blockers(source) if b != src_svc.WRITES_NOT_ALLOWED]
        if problems:
            flash(request, "error", "Filling can't be turned on yet: " + " ".join(problems))
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        if not source.writes_allowed:
            source.protected = False
            db.commit()
            audit.record(db, "sheet.writes_allowed", actor=user, entity_type="sheet_source", entity_id=source.id,
                         client_id=source.client_id, details={"spreadsheet_id": source.spreadsheet_id,
                                                              "tab": source.tab_name})
        source.sync_mode, source.write_approved_at = "write", utcnow()
        source.write_approved_by_user_id, source.write_approved_fingerprint = user.id, source.header_fingerprint
        if not source.sync_enabled:
            source.sync_enabled, source.next_sync_at = True, utcnow()
        db.commit()
        audit.record(db, "sheet.write_approved", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"fingerprint": source.header_fingerprint,
                                                          "dry_run_at": str(source.last_dry_run_at)})
        flash(request, "ok", "Approved. Filling is on for this sheet." if settings.sheets_write_enabled else
              "Approved. Filling starts as soon as an admin switches writing on for the app.")
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.get("/sources/{source_id}/advanced", response_class=HTMLResponse)
    def source_advanced(request: Request, source_id: int, status: str | None = None,
                        user=Depends(current_user), db=Depends(get_db)):
        """Every detail and expert option (column table, link scan, previews, definitions)."""
        source = _require_source(db, user, source_id)
        scan = src_svc.latest_scan(db, source.id)
        rows = src_svc.scan_links_rows(db, scan.id, status) if scan else []
        accounts = {a.id: a for a in db.scalars(select(m.InstagramAccount))}
        plans = list(db.scalars(select(m.WritePlan).where(m.WritePlan.source_id == source.id)
                                .order_by(m.WritePlan.id.desc()).limit(5)))
        last_sync = ss.latest_run(db, source.id)
        return render(request, "source.html", user=user, source=source, fields=si.FIELDS,
                      mapping={mp.column_index: mp for mp in src_svc.mappings(db, source.id).values()},
                      scan=scan, rows=rows, status_filter=status, accounts=accounts,
                      can_manage=True, can_allow_writes=svc.can_manage_clients(user),
                      plan_settings=pl.effective_settings(source),
                      reach_options=pl.REACH_OPTIONS, engagement_options=pl.ENGAGEMENT_OPTIONS, plans=plans,
                      last_sync=last_sync, write_blockers=ss.write_blockers(settings, source),
                      approval_blockers=ss.approval_blockers(source), intervals=ss.INTERVALS,
                      lifetime_policies=ss.LIFETIME_POLICIES, live_fields=src_svc.LIVE_FIELDS,
                      seven_day_fields=src_svc.METRIC_FIELDS, addable=ss.addable_fields(db, source),
                      sheet_windows=pl.sheet_windows(source), window_labels=ms.WINDOW_LABELS,
                      window_problem=pl.window_problem(source),
                      ninety_day_fields=si.NINETY_DAY_FIELDS,
                      add_blockers=ss.add_blockers(settings, source))

    @app.post("/sources/{source_id}/inspect", dependencies=[Depends(check_csrf)])
    def source_inspect(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        try:
            src_svc.inspect_source(db, source, app.state.sheets_reader_factory(source.spreadsheet_id))
            flash(request, "ok" if source.status != "drifted" else "error",
                  "Sheet re-inspected." if source.status != "drifted"
                  else "The header row changed since the mapping was confirmed. Review and confirm again.")
        except SheetsError as e:
            flash(request, "error", _sheet_error_text(e))
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/mapping", dependencies=[Depends(check_csrf)])
    async def source_mapping(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        form = await request.form()
        choices = {}
        for key, value in form.items():
            if key.startswith("field_"):
                try:
                    choices[int(key.removeprefix("field_"))] = str(value)
                except ValueError:
                    continue
        try:
            rows = src_svc.confirm_mapping(db, user, source, choices)
        except src_svc.SourceError as e:
            db.rollback()
            flash(request, "error", str(e))
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        audit.record(db, "source.mapping_confirm", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id,
                     details={"fields": [f"{r.column_letter}={r.field}" for r in rows]})
        revoked = _revoke_writes(db, source, user, "mapping changed")
        flash(request, "ok", f"Mapping confirmed ({len(rows)} columns)."
              + (" Write approval was withdrawn; run a dry run and approve again." if revoked else ""))
        return RedirectResponse(f"/sources/{source_id}", status_code=303)


    # ------------------------------------------------------------ automatic sheet sync
    def _revoke_writes(db, source, user, why) -> bool:
        if source.sync_mode != "write":
            return False
        source.sync_mode = "dry_run"
        source.write_approved_at = source.write_approved_by_user_id = source.write_approved_fingerprint = None
        db.commit()
        audit.record(db, "sheet.write_revoked", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"reason": why})
        return True

    @app.post("/sources/{source_id}/sync-settings", dependencies=[Depends(check_csrf)])
    def sync_settings(request: Request, source_id: int, sync_enabled: str = Form(""),
                      sync_interval_minutes: int = Form(ss.DEFAULT_INTERVAL), lifetime_policy: str = Form("refresh"),
                      auto_write_7d: str = Form(""), value_window: str = Form(""),
                      user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        if sync_interval_minutes not in ss.INTERVALS or lifetime_policy not in ss.LIFETIME_POLICIES:
            flash(request, "error", "Choose a valid interval and lifetime policy.")
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        current_window = pl.effective_settings(source)["window"]
        # Changing TO a window this sheet may not use is refused (1 day: test mode + test sheet only).
        # Re-submitting the saved value unchanged is fine even if it is unavailable: it stays saved
        # and blocked until a manager/admin explicitly chooses another age.
        if value_window and value_window != current_window and value_window not in pl.sheet_windows(source):
            flash(request, "error", "Choose a valid measurement age (7 or 30 days; 1 day only on test sheets "
                                    "with test mode on).")
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        old = {"enabled": source.sync_enabled, "interval": source.sync_interval_minutes,
               "lifetime_policy": source.lifetime_policy, "auto_write_7d": source.auto_write_7d,
               "window": current_window}
        enable = bool(sync_enabled)
        if enable and not source.sync_enabled:
            source.next_sync_at = utcnow()          # due at the next worker cycle
        elif enable and source.sync_interval_minutes != sync_interval_minutes and source.last_sync_at:
            source.next_sync_at = as_utc(source.last_sync_at) + timedelta(minutes=sync_interval_minutes)
        source.sync_enabled, source.sync_interval_minutes = enable, sync_interval_minutes
        source.lifetime_policy, source.auto_write_7d = lifetime_policy, bool(auto_write_7d)
        window_changed = bool(value_window) and value_window != current_window
        if window_changed:
            source.plan_settings = {**(source.plan_settings or {}), "window": value_window}
        source.sync_settings_updated_at, source.sync_settings_updated_by_user_id = utcnow(), user.id
        db.commit()
        new = {"enabled": source.sync_enabled, "interval": source.sync_interval_minutes,
               "lifetime_policy": source.lifetime_policy, "auto_write_7d": source.auto_write_7d,
               "window": pl.effective_settings(source)["window"]}
        audit.record(db, "sheet.sync_settings", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"from": str(old), "to": str(new)})
        # Different numbers (or numbers that were not in the reviewed dry run) would be written:
        # a manager must look at a dry run again. Unchanged values never withdraw the approval.
        auto_changed = old["auto_write_7d"] != source.auto_write_7d
        why = ("measurement age changed" if window_changed else
               "automatic milestone writing changed" if auto_changed else None)
        revoked = bool(why) and _revoke_writes(db, source, user, why)
        flash(request, "ok", "Automatic sync settings saved."
              + (f" Write approval was withdrawn ({why}): run a dry run and ask a manager to approve again."
                 if revoked else ""))
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/sync-now", dependencies=[Depends(check_csrf)])
    def sync_now(request: Request, source_id: int, background: BackgroundTasks, user=Depends(current_user),
                 db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        try:
            c = cipher()
        except CryptoError as e:
            flash(request, "error", f"Stored credentials cannot be read ({e}).")
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        # The lock and the 'running' run are taken HERE, so a second click (or the worker) is
        # refused at once; only the work runs after the response, always releasing the lock.
        started = ss.start_run(db, source, trigger="manual", user=user)
        if started is None:
            flash(request, "error", "This sheet is being synchronized right now. Try again in a few minutes.")
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        background.add_task(_sync_in_background, started, c)
        flash(request, "ok", "Sync started. This page updates by itself until it finishes; you can leave it.")
        return RedirectResponse(f"/sheet-syncs/{started.run_id}", status_code=303)

    def _sync_in_background(started, c):
        try:
            with session_factory() as db:
                ss.execute_run(db, started, cipher=c, settings=settings, graph_factory=app.state.graph_factory,
                               reader_factory=app.state.sheets_reader_factory,
                               writer_factory=app.state.sheets_writer_factory)
        except Exception as e:  # noqa: BLE001 - never crash the server; the run page shows the outcome
            log.exception("Background sheet sync %s failed (%s)", started.run_id, type(e).__name__)

    @app.post("/sources/{source_id}/approve-writes", dependencies=[Depends(check_csrf)])
    def approve_writes(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        if not svc.can_manage_clients(user):      # managers/admins approve; anyone may go back to dry run
            raise svc.AccessDenied("approve writes")
        problems = ss.approval_blockers(source)
        if problems:
            flash(request, "error", "Writes cannot be approved yet: " + " ".join(problems))
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        source.sync_mode, source.write_approved_at = "write", utcnow()
        source.write_approved_by_user_id, source.write_approved_fingerprint = user.id, source.header_fingerprint
        db.commit()
        audit.record(db, "sheet.write_approved", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"fingerprint": source.header_fingerprint,
                                                          "dry_run_at": str(source.last_dry_run_at)})
        still = ss.write_blockers(settings, source)
        flash(request, "ok", "Writes approved for this sheet." + (" Still blocked: " + " ".join(still) if still else ""))
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/revoke-writes", dependencies=[Depends(check_csrf)])
    def revoke_writes(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        _revoke_writes(db, source, user, "revoked by user")
        flash(request, "ok", "Filling is paused: runs are test runs again (nothing is written).")
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/allow-writes", dependencies=[Depends(check_csrf)])
    def allow_writes(request: Request, source_id: int, allow: str = Form(""),
                     user=Depends(current_user), db=Depends(get_db)):
        """"Allow writes to this sheet" (off by default). Managers/admins only. Turning it on
        writes nothing: the sheet still needs a dry run, write approval and the server switch.
        Turning it off withdraws any approval immediately."""
        source = _require_source(db, user, source_id)
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("allow writes")
        on = allow == "1"
        if on == source.writes_allowed:
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        if not on:
            _revoke_writes(db, source, user, "writes no longer allowed")
        source.protected = not on
        db.commit()
        audit.record(db, "sheet.writes_allowed" if on else "sheet.writes_disallowed", actor=user,
                     entity_type="sheet_source", entity_id=source.id, client_id=source.client_id,
                     details={"spreadsheet_id": source.spreadsheet_id, "tab": source.tab_name})
        flash(request, "ok", "Writes are allowed for this sheet. Run a dry run and approve writes before anything is written."
              if on else "Writes are no longer allowed for this sheet. It is read-only again.")
        return RedirectResponse(f"/sources/{source_id}", status_code=303)

    @app.post("/sources/{source_id}/add-columns", dependencies=[Depends(check_csrf)])
    async def add_columns(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        form = await request.form()
        fields = [k.removeprefix("add_") for k in form.keys() if k.startswith("add_")]
        try:
            cells = ss.add_columns(db, source, user, fields, settings,
                                   app.state.sheets_reader_factory(source.spreadsheet_id),
                                   app.state.sheets_writer_factory(source.spreadsheet_id))
        except (ss.SetupError, src_svc.SourceError) as e:
            db.rollback()
            flash(request, "error", str(e))
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        except SheetsError as e:
            db.rollback()
            flash(request, "error", _sheet_error_text(e))
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        audit.record(db, "sheet.columns_added", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"cells": cells, "fields": fields})
        revoked = _revoke_writes(db, source, user, "columns added")
        flash(request, "ok", f"Added and mapped {len(cells)} column(s) ({cells[0]}–{cells[-1]})."
              + (" Run Sync now (dry run) and approve writes again." if revoked else " Run Sync now to preview."))
        return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)

    @app.get("/sheet-syncs/{run_id}", response_class=HTMLResponse)
    def sheet_sync_page(request: Request, run_id: int, outcome: str | None = None,
                        user=Depends(current_user), db=Depends(get_db)):
        run = db.get(m.SheetSyncRun, run_id)
        if run is None:
            raise svc.AccessDenied("sheet sync")
        source = _require_source(db, user, run.source_id)
        items = ss.run_items(db, run.id)
        shown = [i for i in items if outcome is None or i.outcome == outcome]
        accounts = {a.id: a for a in db.scalars(select(m.InstagramAccount).where(
            m.InstagramAccount.client_id == source.client_id))}
        outcomes = {}
        for i in items:
            outcomes[i.outcome] = outcomes.get(i.outcome, 0) + 1
        stale = run.status == "running" and as_utc(run.started_at) < utcnow() - ss.LOCK_TTL
        return render(request, "sheet_sync.html", user=user, run=run, source=source, items=shown,
                      outcomes=outcomes, outcome_filter=outcome, accounts=accounts, fields=si.FIELDS,
                      stale=stale)

    @app.post("/sources/{source_id}/scan", dependencies=[Depends(check_csrf)])
    def source_scan(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        try:
            scan = src_svc.scan_links(db, user, source, app.state.sheets_reader_factory(source.spreadsheet_id))
        except src_svc.SourceError as e:
            flash(request, "error", str(e))
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        except SheetsError as e:
            flash(request, "error", _sheet_error_text(e))
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        audit.record(db, "source.link_scan", actor=user, entity_type="link_scan", entity_id=scan.id,
                     client_id=source.client_id, details={k: v for k, v in scan.counts.items() if v})
        flash(request, "ok", f"Scanned {scan.counts.get('total', 0)} links: {scan.counts.get('matched', 0)} matched.")
        return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)


    # ------------------------------------------------------------ Phase 7: dry-run planner (no writes)
    @app.post("/sources/{source_id}/plan-settings", dependencies=[Depends(check_csrf)])
    def source_plan_settings(request: Request, source_id: int, reach_metric: str = Form("reach"),
                             engagement_metric: str = Form("total_interactions"), include_late: str = Form(""),
                             allow_ageless_columns: str = Form(""), user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        if not svc.can_manage_clients(user):     # what the metrics mean is a manager/admin decision
            raise svc.AccessDenied("planning settings")
        if reach_metric not in pl.REACH_OPTIONS or engagement_metric not in pl.ENGAGEMENT_OPTIONS:
            flash(request, "error", "Unknown metric definition.")
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        before = {k: pl.effective_settings(source)[k] for k in pl.PLANNING_KEYS}
        after = {"reach_metric": reach_metric, "engagement_metric": engagement_metric,
                 "include_late": bool(include_late), "allow_ageless_columns": bool(allow_ageless_columns)}
        if after == before:
            flash(request, "ok", "Planning settings unchanged.")
            return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)
        source.plan_settings = {**(source.plan_settings or {}), **after}   # keeps the measurement age
        db.commit()
        audit.record(db, "source.plan_settings", actor=user, entity_type="sheet_source", entity_id=source.id,
                     client_id=source.client_id, details={"from": str(before), "to": str(after)})
        revoked = _revoke_writes(db, source, user, "planning settings changed")
        flash(request, "ok", "Planning settings saved (provisional, pending business confirmation)."
              + (" Write approval was withdrawn: run a dry run and approve again." if revoked else ""))
        return RedirectResponse(f"/sources/{source_id}/advanced", status_code=303)

    @app.post("/sources/{source_id}/plan", dependencies=[Depends(check_csrf)])
    def source_plan(request: Request, source_id: int, user=Depends(current_user), db=Depends(get_db)):
        source = _require_source(db, user, source_id)
        try:
            plan = pl.build_plan(db, user, source, app.state.sheets_reader_factory(source.spreadsheet_id))
        except pl.PlanError as e:
            db.rollback()
            flash(request, "error", str(e))
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        except SheetsError as e:
            flash(request, "error", _sheet_error_text(e))
            return RedirectResponse(f"/sources/{source_id}", status_code=303)
        audit.record(db, "plan.dry_run", actor=user, entity_type="write_plan", entity_id=plan.id,
                     client_id=source.client_id, details={k: v for k, v in plan.counts.items() if v})
        return RedirectResponse(f"/plans/{plan.id}", status_code=303)

    @app.get("/plans/{plan_id}", response_class=HTMLResponse)
    def plan_page(request: Request, plan_id: int, decision: str | None = None,
                  user=Depends(current_user), db=Depends(get_db)):
        plan = db.get(m.WritePlan, plan_id)
        if plan is None:
            raise svc.AccessDenied("plan")
        source = _require_source(db, user, plan.source_id)
        q = select(m.WritePlanItem).where(m.WritePlanItem.plan_id == plan.id)
        if decision:
            q = q.where(m.WritePlanItem.decision == decision)
        items = list(db.scalars(q.order_by(m.WritePlanItem.row_number, m.WritePlanItem.column_index)))
        accounts = {a.id: a for a in db.scalars(select(m.InstagramAccount))}
        runs = list(db.scalars(select(m.ApplyRun).where(m.ApplyRun.plan_id == plan.id).order_by(m.ApplyRun.id.desc())))
        return render(request, "plan.html", user=user, plan=plan, source=source, items=items,
                      decision_filter=decision, decisions=pl.DECISIONS, accounts=accounts,
                      blockers=ap.blockers(settings, source, plan), runs=runs,
                      can_manage=True, done_ids=ap.done_item_ids(db, plan.id))

    # ------------------------------------------------------------ Phase 8: guarded apply (test copies only)
    @app.post("/plans/{plan_id}/apply", dependencies=[Depends(check_csrf)])
    def plan_apply(request: Request, plan_id: int, expected_proposals: int = Form(...), reviewed: str = Form(""),
                   user=Depends(current_user), db=Depends(get_db)):
        plan = db.get(m.WritePlan, plan_id)
        if plan is None:
            raise svc.AccessDenied("plan")
        source = _require_source(db, user, plan.source_id)
        if not reviewed:
            flash(request, "error", "Tick the box confirming you reviewed every proposed cell.")
            return RedirectResponse(f"/plans/{plan_id}", status_code=303)
        try:
            run = ap.apply_plan(db, user, plan, app.state.sheets_writer_factory(source.spreadsheet_id), settings,
                                expected_proposals=expected_proposals)
        except ap.ApplyBlocked as e:
            db.rollback()
            audit.record(db, "plan.apply", actor=user, entity_type="write_plan", entity_id=plan.id,
                         client_id=source.client_id, outcome="blocked", details={"reason": str(e)[:300]})
            flash(request, "error", f"Apply blocked: {e}")
            return RedirectResponse(f"/plans/{plan_id}", status_code=303)
        audit.record(db, "plan.apply", actor=user, entity_type="apply_run", entity_id=run.id,
                     client_id=source.client_id, outcome=run.status,
                     details={k: v for k, v in run.counts.items() if v})
        return RedirectResponse(f"/applies/{run.id}", status_code=303)

    @app.get("/applies/{run_id}", response_class=HTMLResponse)
    def apply_page(request: Request, run_id: int, user=Depends(current_user), db=Depends(get_db)):
        run = db.get(m.ApplyRun, run_id)
        if run is None:
            raise svc.AccessDenied("apply run")
        source = _require_source(db, user, run.source_id)
        return render(request, "apply.html", user=user, run=run, source=source, entries=ap.ledger(db, run.id))


    @app.post("/clients/{client_id}/timezone", dependencies=[Depends(check_csrf)])
    def client_timezone(request: Request, client_id: int, timezone: str = Form(...),
                        user=Depends(current_user), db=Depends(get_db)):
        client = svc.require_client(db, user, client_id)
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("client timezone")
        timezone = timezone.strip()
        if not rp.valid_timezone(timezone):
            flash(request, "error", f"'{timezone}' is not a valid timezone (use a name like Asia/Kolkata).")
            return RedirectResponse("/clients", status_code=303)
        old, client.timezone = client.timezone, timezone
        db.commit()
        audit.record(db, "client.timezone", actor=user, entity_type="client", entity_id=client.id,
                     client_id=client.id, details={"from": old, "to": timezone})
        flash(request, "ok", f"Timezone for '{client.name}' set to {timezone}.")
        return RedirectResponse("/clients", status_code=303)

    # ------------------------------------------------------------ Phase 9: reports + health (read-only)
    def _filters(request: Request) -> rp.Filters:
        q = request.query_params

        def num(k):
            try:
                return int(q.get(k)) if q.get(k) else None
            except ValueError:
                return None

        def day(k):
            try:
                return date.fromisoformat(q.get(k)) if q.get(k) else None
            except ValueError:
                return None
        return rp.Filters(client_id=num("client_id"), brand_id=num("brand_id"), account_id=num("account_id"),
                          assignee_id=num("assignee_id"), content_type=(q.get("content_type") or None),
                          date_from=day("date_from"), date_to=day("date_to"))

    def _filter_options(db, user):
        clients = svc.visible_clients(db, user)
        accounts = svc.visible_accounts(db, user)
        assignees = sorted({a.assigned_user for a in accounts if a.assigned_user}, key=lambda u: u.email)
        types = sorted({t for (t,) in db.execute(select(m.Media.media_product_type).where(
            m.Media.account_id.in_([a.id for a in accounts] or [-1])).distinct()) if t})
        return {"clients": clients, "brands": [b for c in clients for b in c.brands], "accounts": accounts,
                "assignees": assignees, "types": types}

    @app.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request, view: str = "posts", sort: str = rp.DEFAULT_RANKING,
                     user=Depends(current_user), db=Depends(get_db)):
        f = _filters(request)
        rows = rp.post_rows(db, user, f)
        view = view if view in ("posts", "week", "month", "top") else "posts"
        summary = rp.summaries(rows, view) if view in ("week", "month") else []
        sort = sort if sort in rp.RANKINGS else rp.DEFAULT_RANKING
        top, unranked = rp.top_posts(rows, sort) if view == "top" else ([], 0)
        return render(request, "reports.html", user=user, view=view, f=f, rows=rows, summary=summary,
                      top=top, unranked=unranked, sort=sort, rankings=rp.RANKINGS, er=rp.engagement_rate,
                      metrics=rp.METRICS, labels=rp.LABELS, note=rp.ENGAGEMENT_NOTE,
                      query=request.url.query, **_filter_options(db, user))

    def _csv(text: str, name: str) -> Response:
        return Response(content=text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/reports/posts.csv")
    def reports_posts_csv(request: Request, user=Depends(current_user), db=Depends(get_db)):
        return _csv(rp.posts_csv(rp.post_rows(db, user, _filters(request))), "instagram-posts.csv")

    @app.get("/reports/summary.csv")
    def reports_summary_csv(request: Request, period: str = "month", user=Depends(current_user), db=Depends(get_db)):
        if period not in ("week", "month"):
            period = "month"
        rows = rp.summaries(rp.post_rows(db, user, _filters(request)), period)
        return _csv(rp.summary_csv(rows), f"instagram-{period}ly-summary.csv")

    @app.get("/health", response_class=HTMLResponse)
    def health_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        return render(request, "health.html", user=user, alerts=hl.alerts(db, user), is_admin=svc.is_admin(user))

    # ------------------------------------------------------------ audit log
    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        entries = audit.visible_entries(db, user, svc.accessible_client_ids(db, user))
        return render(request, "audit.html", user=user, entries=entries,
                      cycles=wk.latest_cycles(db) if svc.is_admin(user) else [])

    # ------------------------------------------------------------ Meta platform callbacks
    # Called server-to-server by Meta; authenticated by the HMAC signed_request, not by
    # session or CSRF. Production requires a public HTTPS URL configured in the Meta app.
    @app.post("/meta/deauthorize")
    async def meta_deauthorize(request: Request, db=Depends(get_db)):
        # Format UNRESOLVED (see meta_callbacks docstring): issued_at checked only if present.
        form = await request.form()
        sr = form.get("signed_request")
        try:
            payload = meta_callbacks.parse_signed_request_any(
                sr, (settings.meta_app_secret, settings.instagram_app_secret))
        except meta_callbacks.SignedRequestError as e:
            audit.record(db, "meta.deauthorize", actor_label="meta", outcome="rejected", details={"reason": str(e)})
            return JSONResponse({"error": "invalid signed_request"}, status_code=400)
        affected, replay = meta_callbacks.handle_deauthorize(db, sr, payload)
        audit.record(db, "meta.deauthorize", actor_label="meta", entity_type="meta_connection",
                     outcome="replay" if replay else "ok", details={"connections_affected": affected})
        return JSONResponse({"ok": True})

    @app.post("/meta/data-deletion")
    async def meta_data_deletion(request: Request, db=Depends(get_db)):
        form = await request.form()
        sr = form.get("signed_request")
        try:
            payload = meta_callbacks.parse_signed_request_any(
                sr, (settings.meta_app_secret, settings.instagram_app_secret), require_issued_at=True)
        except meta_callbacks.SignedRequestError as e:
            audit.record(db, "meta.data_deletion", actor_label="meta", outcome="rejected", details={"reason": str(e)})
            return JSONResponse({"error": "invalid signed_request"}, status_code=400)
        req, affected, replay = meta_callbacks.handle_data_deletion(db, sr, payload)
        audit.record(db, "meta.data_deletion", actor_label="meta", entity_type="meta_deletion_request",
                     entity_id=req.id, outcome="replay" if replay else "ok",
                     details={"connections_affected": affected})
        base = urlunsplit(urlsplit(settings.meta_redirect_uri)._replace(path="", query="", fragment=""))
        return JSONResponse({"url": f"{base}/meta/data-deletion/status/{req.confirmation_code}",
                             "confirmation_code": req.confirmation_code})

    @app.get("/meta/data-deletion/status/{code}", response_class=HTMLResponse)
    def meta_deletion_status(request: Request, code: str, db=Depends(get_db)):
        req = db.scalar(select(m.MetaDeletionRequest).where(m.MetaDeletionRequest.confirmation_code == code))
        msg = (f"Request {code}: {req.status}. Stored Facebook login data for this user has been deleted."
               if req else "Unknown confirmation code.")
        return render(request, "error.html", status_code=200 if req else 404,
                      title="Data deletion status", message=msg)

    return app
