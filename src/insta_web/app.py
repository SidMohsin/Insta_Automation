"""FastAPI application for the onboarding vertical slice."""
import hmac
import logging
import math
import secrets
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.middleware.sessions import SessionMiddleware

from insta_sync.errors import MetaApiError

from . import audit, google_oidc
from . import ingestion as ing
from . import meta_callbacks
from . import milestones as ms
from . import models as m
from . import services as svc
from . import worker as wk
from .google_oidc import GoogleOAuth
from .db import as_utc, make_engine, make_session_factory, utcnow
from .meta_connector import GraphClient, MetaOAuth, build_login_url
from .security import CryptoError, TokenCipher, install_log_redaction, redact
from .settings import REQUIRED_META_PERMISSIONS, Settings, load_settings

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
               graph_factory=None, oauth=None, google_oauth=None) -> FastAPI:
    settings = settings or load_settings()
    install_log_redaction()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))

    app = FastAPI(title="Instagram Reporting", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                       session_cookie="ir_session", same_site="lax",
                       https_only=not settings.is_development, max_age=8 * 3600)
    app.state.settings = settings

    @app.middleware("http")
    async def canonical_local_host(request: Request, call_next):
        if request.method in ("GET", "HEAD"):
            target = local_host_redirect(request.headers.get("host", ""), request.url.path,
                                         request.url.query, settings.meta_redirect_uri)
            if target:
                return RedirectResponse(target, status_code=307)
        return await call_next(request)

    app.state.graph_factory = graph_factory or (
        lambda token: GraphClient(token, settings.graph_version))
    app.state.oauth = oauth or MetaOAuth(settings)
    app.state.google_oauth = google_oauth or GoogleOAuth(settings)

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

    @app.exception_handler(svc.AccessDenied)
    async def _denied(request, exc):
        return render(request, "error.html", status_code=404,
                      title="Not found", message="This item does not exist or you do not have access to it.")

    @app.exception_handler(CsrfError)
    async def _csrf(request, exc):
        return render(request, "error.html", status_code=403,
                      title="Form expired", message="Please reload the page and try again.")

    # ------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        return render(request, "login.html")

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
            return render(request, "error.html", status_code=401, title="Sign-in failed",
                          message=f"Google sign-in could not be completed ({reason}). Start again from Sign in.")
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
        return render(request, "dashboard.html", user=user, rows=rows, connections=connections,
                      expiry=expiry, cycle=cycle[0] if cycle and svc.is_admin(user) else None,
                      can_toggle=svc.can_manage_clients(user))

    # ------------------------------------------------------------ clients & brands
    @app.get("/clients", response_class=HTMLResponse)
    def clients_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        users = list(db.scalars(select(m.User).order_by(m.User.email))) if svc.is_admin(user) else []
        members = {}
        for c in svc.visible_clients(db, user):
            members[c.id] = svc.users_with_client_access(db, c.id)
        return render(request, "clients.html", user=user, clients=svc.visible_clients(db, user),
                      members=members, all_users=users, can_manage=svc.can_manage_clients(user))

    @app.post("/clients", dependencies=[Depends(check_csrf)])
    def create_client(request: Request, name: str = Form(...), user=Depends(current_user),
                      db=Depends(get_db)):
        if not svc.can_manage_clients(user):
            raise svc.AccessDenied("create client")
        name = name.strip()
        if not name:
            flash(request, "error", "Client name is required.")
            return RedirectResponse("/clients", status_code=303)
        client = m.Client(name=name)
        db.add(client)
        try:
            db.flush()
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
        if not svc.is_admin(user):
            raise svc.AccessDenied("membership")
        svc.require_client(db, user, client_id)
        if db.get(m.User, user_id) is None:
            raise svc.AccessDenied("user")
        exists = db.scalar(select(m.ClientMembership).where(m.ClientMembership.user_id == user_id,
                                                            m.ClientMembership.client_id == client_id))
        if not exists:
            db.add(m.ClientMembership(user_id=user_id, client_id=client_id))
            db.commit()
            audit.record(db, "membership.add", actor=user, entity_type="user", entity_id=user_id,
                         client_id=client_id)
        flash(request, "ok", "Member added.")
        return RedirectResponse("/clients", status_code=303)

    # ------------------------------------------------------------ Meta OAuth
    def _config_problems() -> list[str]:
        problems = settings.missing_meta_settings()
        try:
            cipher()
        except CryptoError as e:
            problems.append(f"TOKEN_ENCRYPTION_KEY ({e})")
        return problems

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
                      required=REQUIRED_META_PERMISSIONS,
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
        return render(request, "media.html", user=user, a=acc, views=views, totals=totals,
                      runs=runs, errors=errors, max_media=settings.ingest_max_media,
                      milestones=milestones, too_late=too_late, ms_hours=(ms.MILESTONE_HOURS, ms.LATE_HOURS))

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
            payload = meta_callbacks.parse_signed_request(sr, settings.meta_app_secret)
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
            payload = meta_callbacks.parse_signed_request(sr, settings.meta_app_secret, require_issued_at=True)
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
