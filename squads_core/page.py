"""The management page: squads, bots, tasks and status, beside the commands.

Squads core serves it on 127.0.0.1:<page_port> under /squads/, and Caddy publishes it at
https://<address>:65000/squads/. Only the admin gets in:
- **Inside Element** (a widget pinned in the control room): Element hands the page an OpenID token,
  which Squads checks with the homeserver.
- **As a plain page:** the user logs in with their Matrix account. Squads checks the password with
  the homeserver, then logs that Matrix session out again.
Either way the page gets a session token of its own, sent as a Bearer header. There are no cookies,
so there is no CSRF, and it works inside Element's frame.

Everything goes through the same service as the commands (service.Squads), so the same rules apply.
All HTML comes from Jinja2 templates with autoescaping, because bot-written text (task titles,
notes, abouts) is shown on the page.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import aiohttp
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import markdown, toolbox
from .agents import agent
from .attention import DECIDE, LOOK, needing
from .commands import COMMANDS_HELP
from .config import Config
from .errors import ToolError, UserError
from .gateways import runs_as
from .governor import LIMIT_KEYS, tokens
from .keys import PAGE, TOOLS
from .limits import continues
from .manual import Manual
from .messages import abilities, tools_line
from .mxids import localpart
from .registry import OPEN_STATES, Bot, Registry
from .service import ACCESS, Squads, tokenia_name
from .tuning import T
from .wakes import clock, span

log = logging.getLogger("squads.page")

HERE = Path(__file__).resolve().parent / "page"
BASE = "/squads"
HELP_PATH = "/help"  # the manual: no sign-in (Caddy lets only this machine and its networks in)
PARTS = (("Using Squads", 1, 49), ("Reference", 50, 69), ("Running and extending it", 70, 99))  # by chapter NN
_USER: ContextVar[str] = ContextVar("squads_page_user")  # who is signed in, for this request
STATIC = {"app.js": "text/javascript", "app.css": "text/css"}


def plain_model(catalog: dict[str, list[str]] | None) -> str:
    """The model a new bot's form starts on: Claude's plain model (not -max or -flash), else the first
    agent's plain one, as `bot add` without `model=` picks."""
    for vendor, models in sorted((catalog or {}).items(), key=lambda kv: kv[0] != "claude"):
        if models:
            return f"{vendor}/{vendor if vendor in models else models[0]}"
    return ""


ACCESS_HELP = {
    "none": "edits files; Claude asks you (a poll) before running commands; Codex, Cursor and OpenCode run them in a sandbox",
    "ro": "as none, and reads the web",
    "yolo": "runs any command, no sandbox",
}


class Page:
    def __init__(self, config: Config, registry: Registry, squads: Squads, tools, router,
                 quota=None, accounts=None, attention=None):
        self.config = config
        self.attention = attention  # attention.Attention: the Needs you tab
        self.accounts = accounts  # accounts.Accounts: the admin's Accounts page
        self.registry = registry
        self.squads = squads
        self.tools = tools  # SquadTools: task actions and the board
        self.router = router
        self.quota = quota  # Gateways.quota: every Tokenia's plans
        self.agent_models = squads.agent_models
        self.env = Environment(loader=FileSystemLoader(HERE / "templates"),
                               autoescape=select_autoescape(default=True, default_for_string=True))
        self.env.filters["ago"] = ago
        self.env.globals["T"] = T  # Squads' numbers (tuning), for labels
        self.env.globals["elsewhere"] = self.elsewhere  # the mark of a squad on another Tokenia
        self.env.globals["primary_tokenia"] = lambda: self.config.primary_tokenia
        self.env.filters["md"] = lambda text: Markup(markdown.render(text).removeprefix("<p>").removesuffix("</p>"))
        self._http: aiohttp.ClientSession | None = None
        self._signing_in: dict[str, list] = {}  # account -> [its lock, requests holding or waiting for it]
        self._fails: dict[str, list[float]] = {}  # account -> its recent wrong passwords (monotonic times)
        self.manual = Manual(commands=COMMANDS_HELP)

    # the app

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route(BASE, lambda r: RedirectResponse(f"{BASE}/")),
            Route(f"{BASE}/", self.index),
            Route(f"{BASE}/static/{{name}}", self.static),
            Route(f"{BASE}/auth/login", self.login, methods=["POST"]),
            Route(f"{BASE}/auth/openid", self.openid, methods=["POST"]),
            Route(f"{BASE}/auth/logout", self.logout, methods=["POST"]),
            Route(f"{BASE}/v/{{path:path}}", self.view, methods=["GET", "POST"]),
            Route(HELP_PATH, lambda r: RedirectResponse(f"{HELP_PATH}/")),
            Route(f"{HELP_PATH}/", self.help),
            Route(f"{HELP_PATH}/{{slug}}", self.help),
        ], lifespan=self._lifespan)

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app):
        yield
        await self.close()

    async def close(self) -> None:
        if self._http:
            await self._http.close()

    async def index(self, request: Request) -> Response:
        return HTMLResponse((HERE / "index.html").read_text(), headers={"Cache-Control": "no-cache"})

    async def help(self, request: Request) -> Response:
        """The manual: a chapter (/help/<slug>), all of them (/help/all), or the first (/help/)."""
        chapters = await self.manual.chapters()
        slug = request.path_params.get("slug")
        if not chapters:
            return HTMLResponse("The manual is missing (squads_core/data/manual).", status_code=404)
        if slug == "all":
            current, shown, pager = None, chapters, None
            title = "Everything"
        else:
            current = chapters[0] if slug is None else next((c for c in chapters if c.slug == slug), None)
            if current is None:
                return RedirectResponse(f"{HELP_PATH}/")
            i = chapters.index(current)
            shown, pager, title = [current], (chapters[i - 1] if i else None,
                                              chapters[i + 1] if i + 1 < len(chapters) else None), current.title
        parts = [(name, [c for c in chapters if low <= c.number <= high]) for name, low, high in PARTS]
        page = self.env.get_template("help.html").render(
            title=title, parts=[p for p in parts if p[1]], current=current, shown=shown, pager=pager)
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    async def static(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in STATIC:
            return Response("Not found", status_code=404)
        return Response((HERE / name).read_bytes(), media_type=STATIC[name], headers={"Cache-Control": "no-cache"})

    # signing in

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=T.page_timeout))
        return self._http

    async def login(self, request: Request) -> Response:
        try:
            data = await request.json()
            user, password = str(data["user"]).strip(), str(data["password"])
        except Exception:
            return JSONResponse({"error": "Send a user and a password."}, status_code=400)
        if not user.startswith("@"):
            user = f"@{user.lower()}:{self.config.server_name}"
        # One check at a time per account, and few wrong passwords per window; another account's
        # don't count.
        key = user.lower()
        async with self._one_at_a_time(key):
            now = time.monotonic()
            for k in [k for k, fails in self._fails.items() if fails[-1] <= now - T.sign_in_window]:
                del self._fails[k]
            fails = [t for t in self._fails.get(key, []) if t > now - T.sign_in_window]
            if len(fails) >= T.sign_in_fails:
                wait = max(1, round((fails[0] + T.sign_in_window - now) / 60))
                return JSONResponse({"error": f"Too many tries for this account: wait {wait} min and try again."},
                                    status_code=429)
            # The password first: only someone who knows it learns whether the account may use the page.
            if not await self.matrix_login(user, password):
                self._fails[key] = fails + [time.monotonic()]
                await asyncio.sleep(T.fail_delay)
                return JSONResponse({"error": "Wrong user or password."}, status_code=403)
            self._fails.pop(key, None)
        refused = self.refused(user)
        if refused:
            return JSONResponse({"error": refused}, status_code=403)
        return JSONResponse({"token": self.new_session(user)})

    @contextlib.asynccontextmanager
    async def _one_at_a_time(self, key: str):
        """Sign-in checks for one account, one after another; its lock goes once nobody waits on it."""
        entry = self._signing_in.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self._signing_in[key]

    def refused(self, user: str | None) -> str | None:
        """Why this Matrix account can't use the page, if it can't: only Squads accounts can."""
        if user and user == self.config.admin:
            return None
        account = self.registry.account(user) if user else None
        if account is None:
            return "This account can't use the Squads page."
        if account.suspended_at:
            return "This account is suspended."
        return None

    async def openid(self, request: Request) -> Response:
        try:
            token = str((await request.json())["access_token"])
        except Exception:
            return JSONResponse({"error": "Send an OpenID access_token."}, status_code=400)
        user = await self.matrix_openid(token)
        refused = self.refused(user)
        if refused:
            return JSONResponse({"error": refused}, status_code=403)
        return JSONResponse({"token": self.new_session(user)})

    async def logout(self, request: Request) -> Response:
        token = bearer(request)
        if token:
            self.registry.unset(session_key(token))
        return JSONResponse({})

    async def matrix_login(self, user: str, password: str) -> bool:
        """Check a password with the homeserver; the Matrix session it makes is ended at once."""
        body = {"type": "m.login.password", "identifier": {"type": "m.id.user", "user": user},
                "password": password, "initial_device_display_name": "Squads page check"}
        async with self.http.post(f"{self.config.homeserver}/_matrix/client/v3/login", json=body) as resp:
            if resp.status != 200:
                return False
            data = await resp.json()
        if data.get("user_id") != user:
            return False
        try:  # its response released
            async with self.http.post(f"{self.config.homeserver}/_matrix/client/v3/logout",
                                      headers={"Authorization": f"Bearer {data['access_token']}"}):
                pass
        except Exception as e:
            log.warning("couldn't end the login check's Matrix session: %s", e)
        return True

    async def matrix_openid(self, token: str) -> str | None:
        """The Matrix user an OpenID token (from Element, for the widget) belongs to."""
        url = f"{self.config.homeserver}/_matrix/federation/v1/openid/userinfo"
        async with self.http.get(url, params={"access_token": token}) as resp:
            if resp.status != 200:
                return None
            return (await resp.json()).get("sub")

    def new_session(self, user: str) -> str:
        """A page token for `user`, kept as `expiry|user` under the token's hash."""
        token = secrets.token_urlsafe(32)
        now = time.time()
        for key, value in self.registry.keys(PAGE):  # forget expired sessions
            if float(value.split("|")[0]) < now:
                self.registry.unset(key)
        self.registry.set(session_key(token), f"{now + T.session_days * 86400}|{user}")
        return token

    def signed_in(self, request: Request) -> str | None:
        """Who the request's token belongs to, if it's still good and the account may use the page."""
        token = bearer(request)
        value = self.registry.get(session_key(token)) if token else None
        if not value:
            return None
        expires, _, user = value.partition("|")
        user = user or self.config.admin  # sessions from before accounts were the admin's
        if float(expires) < time.time() or self.refused(user):
            return None
        return user

    @property
    def user(self) -> str:
        return _USER.get()

    @property
    def is_admin(self) -> bool:
        return self.user == self.config.admin

    # views: /squads/v/<path>, returning HTML for the page's main area

    async def view(self, request: Request) -> Response:
        user = self.signed_in(request)
        if not user:
            return JSONResponse({"error": "Sign in first."}, status_code=401)
        token = _USER.set(user)
        try:
            parts = [p for p in request.path_params["path"].split("/") if p]
            form = dict(await request.form()) if request.method == "POST" else {}
            if len(parts) > 1 and parts[0] == "squad":
                parts[1] = parts[1].lower()  # names work in any case; links use the lowercase one
                if len(parts) > 3 and parts[2] == "bot":
                    parts[3] = parts[3].lower()
                self.mine(parts[1])
            if parts[:1] in (["accounts"], ["account"]) and not self.is_admin:
                raise NotFound()
            if request.method == "GET":
                return await self.show(parts)
            return await self.act(parts, {k: str(v) for k, v in form.items()})
        except NotFound as e:
            return self.render("message.html", status=404, text=str(e) or "Not found.")
        finally:
            _USER.reset(token)

    def mine(self, name: str):
        """One of the signed-in account's squads; anyone else's is as good as missing."""
        p = self.registry.squad(name)
        if not p or self.config.owner_of(p) != self.user:
            raise NotFound(f"No squad called {name}.")
        return p

    async def show(self, parts: list[str], flash: list[tuple[str, str]] | None = None,
                   location: str | None = None) -> Response:
        match parts:
            case ["squads"]:
                return self.render("squads.html", flash, location, squads=self.squad_cards(),
                                   all_links=self.all_links(), tokenias=self.tokenia_choices())
            case ["status"]:
                return self.render("status.html", flash, location, **await self.status())
            case ["status", "live"]:
                return self.render("status_live.html", flash, location, **await self.status())
            case ["needs"]:
                return self.render("needs.html", flash, location, **self.needs())
            case ["needs", "live"]:
                return self.render("needs_live.html", flash, location, **self.needs())
            case ["squad", name]:
                return self.render("squad.html", flash, location, **self.squad(name))
            case ["squad", name, "live"]:
                return self.render("squad_live.html", flash, location, **self.squad(name))
            case ["squad", name, "docs"]:
                return self.render("docs.html", flash, location, **self.doc_list(name))
            case ["squad", name, "doc", doc_id]:
                return self.render("doc.html", flash, location, **self.doc_view(name, doc_id))
            case ["squad", name, "doc", doc_id, "v", version]:
                return self.render("doc.html", flash, location, **self.doc_view(name, doc_id, version))
            case ["squad", name, "doc", doc_id, "changes", *version] if len(version) <= 1:
                return self.render("doc.html", flash, location,
                                   **self.doc_view(name, doc_id, version[0] if version else None, changes=True))
            case ["squad", name, "bot", "new"]:
                return self.render("bot_form.html", flash, location, **await self.bot_form(name, None))
            case ["squad", name, "bot", bot]:
                return self.render("bot_form.html", flash, location, **await self.bot_form(name, bot))
            case ["accounts"]:
                return self.render("accounts.html", flash, location, **self.account_rows())
        raise NotFound()

    async def act(self, parts: list[str], form: dict[str, str]) -> Response:
        try:
            match parts:
                case ["squads"]:
                    name = form.get("name", "").strip()
                    made, warnings = await self.squads.open_squad(name, {
                        k: form[k].strip() for k in ("about", "workspace", "tokenia") if form.get(k, "").strip()},
                        self.user)
                    return await self.show(["squad", made.name], ok(f"Squad {made.shown} opened. Add its first bot: "
                                                                    "it becomes the captain.", warnings),
                                           f"#/squad/{made.name}")
                case ["liaison", action] if action in ("link", "unlink"):  # from the Squads list
                    a, b = form.get("a", "").strip(), form.get("b", "").strip()
                    if not a or not b:
                        raise UserError("Pick the two squads.")
                    if not self.squads.liaison:
                        raise UserError("Liaison isn't running here.")
                    if action == "unlink":
                        await self.squads.liaison.close(a, b, self.user)
                        return await self.show(["squads"], ok(f"Closed the link between {a} and {b}: its room is "
                                                              "read-only, its history kept."), "#/squads")
                    _, already = await self.squads.liaison.open(a, b, self.user)
                    return await self.show(["squads"], ok(f"{a} and {b} are linked already." if already else
                                                          f"Linked {a} and {b}: their captains talk in the liaison "
                                                          "room, with you. It's in both squads' spaces."), "#/squads")
                case ["squad", name, "bot", "new"]:
                    return await self.save_bot(name, None, form)
                case ["squad", name, "bot", bot]:
                    return await self.save_bot(name, bot, form)
                case ["squad", name, "bot", bot, action]:
                    return await self.bot_action(name, bot, action, form)
                case ["needs", action]:  # an item of the signed-in account's Needs you list
                    if not self.attention:
                        raise NotFound()
                    try:
                        text = await self.attention.act(self.user, form.get("key", ""), action)
                    except UserError as e:
                        return await self.show(["needs"], [("warn", str(e))])
                    return await self.show(["needs"], ok(text))
                case ["squad", name, "task", task_id, action]:
                    if not task_id.isdigit():
                        raise NotFound()
                    text = await self.tools.user_task(name, int(task_id), action, form.get("owner"))
                    return await self.show(["squad", name], ok(text))
                case ["squad", name, "doc", doc_id, "comment"]:
                    doc = self.doc(name, doc_id)
                    version = form.get("version", "")
                    text = await self.tools.documents.comment(
                        doc, self.user_name, form.get("text", ""), int(version) if version.isdigit() else None,
                        form.get("quote"))
                    back = ["squad", name, "doc", doc_id] + (["v", version] if version.isdigit() else [])
                    return await self.show(back, ok(text), "#/" + "/".join(back))
                case ["squad", name, "doc", doc_id, "approve"]:  # the version shown
                    version = form.get("version", "")
                    try:
                        text = await self.tools.documents.approve(self.doc(name, doc_id), self.user_name,
                                                                  int(version) if version.isdigit() else None)
                    except ToolError as e:
                        return await self.show(["squad", name, "doc", doc_id], [("warn", str(e))])
                    return await self.show(["squad", name, "doc", doc_id], ok(text))
                case ["squad", name, "wake", wake_id, "cancel"]:
                    wake = self.registry.wake(int(wake_id)) if wake_id.isdigit() else None
                    if not wake or wake.squad != name:
                        raise NotFound(f"{name} has no wake #{wake_id}.")
                    self.registry.delete_wake(wake.id)
                    return await self.show(["squad", name], ok(f"Cancelled {wake.bot}'s wake #{wake.id}."))
                case ["squad", name, action]:
                    return await self.squad_action(name, action, form)
                case ["accounts"]:
                    account = await self.accounts.create(form.get("name", ""), form.get("password", ""),
                                                         form.get("admin_password", ""), ticked_tokenias(form))
                    return await self.show(["accounts"], ok(
                        f"Account {account.name} created. It signs in as {account.name} with the password "
                        f"you gave; its control room is ready."))
                case ["account", name, action]:
                    return await self.account_action(name, action, form)
        except (UserError, ToolError) as e:
            if parts[:1] in (["accounts"], ["account"]):
                return await self.show(["accounts"], [("warn", str(e))])
            back = parts[:2] if len(parts) > 1 and parts[0] == "squad" and self.registry.squad(parts[1]) \
                else ["squads"]
            return await self.show(back, [("warn", str(e))])
        raise NotFound()

    async def account_action(self, name: str, action: str, form: dict[str, str]) -> Response:
        admin_password = form.get("admin_password", "")
        match action:
            case "purge" if name == "server":  # the clean-up deletes leave for the admin's password
                failed = await self.accounts.purge_now(admin_password)
                return await self.show(["accounts"], ok("The server is cleaned up." if not failed else
                                                        "Cleaned up, except:", failed))
            case "password":
                await self.accounts.reset_password(name, form.get("password", ""), admin_password)
                return await self.show(["accounts"], ok(f"{name}'s password changed."))
            case "suspend":
                paused = await self.accounts.suspend(name, admin_password)
                return await self.show(["accounts"], ok(
                    f"{name} is suspended: it can't sign in until you unsuspend it."
                    + (f" Paused: {', '.join(paused)}." if paused else "")))
            case "unsuspend":
                resumed = await self.accounts.unsuspend(name, admin_password)
                return await self.show(["accounts"], ok(
                    f"{name} can sign in again." + (f" Resumed: {', '.join(resumed)}." if resumed else "")))
            case "tokenias":  # the ones it may use
                paused, resumed = await self.accounts.set_tokenias(name, ticked_tokenias(form) or [],
                                                                   admin_password)
                return await self.show(["accounts"], ok(
                    f"{name}'s Tokenias saved." + (f" Paused: {', '.join(paused)}." if paused else "")
                    + (f" Resumed: {', '.join(resumed)}." if resumed else "")))
            case "delete":
                if form.get("confirm", "").strip() != name:
                    raise UserError(f"Type the account's name, {name}, to delete it.")
                squads = await self.accounts.delete(name, admin_password)
                return await self.show(["accounts"], ok(
                    f"{name} is deleted" + (f", with its squads {', '.join(squads)}" if squads else "") + "."))
        raise NotFound()

    def account_rows(self) -> dict:
        rows = []
        for a in self.registry.accounts():
            squads = self.registry.squads(a.mxid)
            rows.append(dict(account=a, admin=a.mxid == self.config.admin, squads=[p.name for p in squads],
                             tokenias=self.squads.allowed_tokenias(a.mxid)))
        # which Tokenias each account may use, when there's a choice
        all_tokenias = list(self.config.tokenia_specs()) if self.squads.several else []
        # the Tokenias that run as Squads' own Linux user: an account allowed one is trusted like the admin
        # its bots can read the admin's files: it runs as the admin's Linux user, or as root
        as_admin = [name for name, spec in self.config.tokenia_specs().items() if runs_as(spec.url) in (os.getuid(), 0)]
        return dict(rows=rows, server=self.config.server_name, all_tokenias=all_tokenias,
                    primary=self.config.primary_tokenia, as_admin=as_admin, purge=self.accounts.waiting_purge())

    async def squad_action(self, name: str, action: str, form: dict[str, str]) -> Response:
        here = ["squad", name]
        match action:
            case "pause":
                await self.squads.pause_squad(name)
                return await self.show(here, ok("Paused: the bots stopped and won't be asked until you resume."))
            case "resume":
                await self.squads.resume_squad(name)
                return await self.show(here, ok("Resumed."))
            case "settings":
                opts = {k: form.get(k, "").strip() for k in ("about", "workspace")}
                squad = self.registry.squad(name)
                if form.get("name", "").strip() and form["name"].strip() != squad.shown:  # its case
                    opts["name"] = form["name"].strip()
                opts |= {k: form[k].strip() for k in ("on_limit", "direct_chats", "tokenia") if form.get(k, "").strip()}
                # a limit left empty has its default, never one pinned by the form
                opts |= {k: form[k].strip() for k in LIMIT_KEYS if k in form}
                _, warnings = await self.squads.set_squad(name, opts)
                return await self.show(here, ok("Settings saved.", warnings))
            case "link":  # the two captains talk in a room of their own, with the user
                other = form.get("other", "").strip()
                if not other:
                    raise UserError("Pick the squad to link with.")
                if not self.squads.liaison:
                    raise UserError("Liaison isn't running here.")
                link, already = await self.squads.liaison.open(name, other, self.user)
                return await self.show(here, ok(f"{name} and {other} are linked already." if already else
                                                f"Linked {name} and {other}: their captains talk in the liaison "
                                                "room, with you. It's in both squads' spaces."))
            case "unlink":
                other = form.get("other", "").strip()
                if not self.squads.liaison:
                    raise UserError("Liaison isn't running here.")
                await self.squads.liaison.close(name, other, self.user)
                return await self.show(here, ok(f"Closed the link with {other}: its room is read-only, its history "
                                                "kept."))
            case "delete":  # everything, out of Tuwunel's database too
                if form.get("confirm", "").strip().lower() != name:
                    raise UserError(f"Type the squad's name, {name}, to delete it.")
                bots, notes = await self.accounts.delete_squad(name, keep=bool(form.get("keep")))
                return await self.show(["squads"], ok(f"Squad {name} deleted" + (f", with {', '.join(bots)}" if bots
                                                      else "") + ". Its room and space are gone, with their "
                                                      "messages.", notes), "#/squads")
            case "messages":  # old messages out of the room and the database
                keep = form.get("keep_messages", "").strip() or str(T.keep_messages)
                if not keep.isdigit():
                    raise UserError("How many of the latest messages to keep: a whole number, 0 or more.")
                removed, files, warnings = await self.accounts.clear_messages(name, int(keep))
                return await self.show(here, ok(f"Deleted {removed} old message(s); the latest {keep} stay, with "
                                                "open tasks' threads."
                                                + (f" Their {files} file(s) leave the server with the next server "
                                                   "clean-up." if files else ""), warnings))
        raise NotFound()

    async def bot_action(self, name: str, bot: str, action: str, form: dict[str, str] | None = None) -> Response:
        here = ["squad", name]
        match action:
            case "stop":
                stopped = await self.squads.stop_bot(name, bot)
                return await self.show(here, ok(f"Stopped {bot}." if stopped else f"{bot} had nothing running."))
            case "reset":
                await self.squads.reset_bot(name, bot)
                return await self.show(here, ok(f"{bot} starts over: its next turn begins a new session."))
            case "captain":
                await self.squads.set_bot(name, bot, {}, captain=True)
                return await self.show(here, ok(f"{bot} is the captain now."))
            case "remove":
                warnings = await self.squads.remove_bot(name, bot, keep=bool((form or {}).get("keep")))
                return await self.show(here, ok(f"{bot} removed. Its open tasks are open again.", warnings),
                                       f"#/squad/{name}")
        raise NotFound()

    async def save_bot(self, squad: str, bot: str | None, form: dict[str, str]) -> Response:
        opts = {k: form.get(k, "").strip() for k in ("access", "role", "about", "workspace", "scope")}
        opts["prompt"] = form.get("prompt", "")
        if "/" in form.get("model", ""):
            opts["agent"], opts["model"] = form["model"].split("/", 1)
        elif form.get("agent", "").strip():  # Tokenia didn't answer: typed in
            opts["agent"] = form["agent"].strip()
            if form.get("model_text", "").strip():
                opts["model"] = form["model_text"].strip()
        ticked = [k[5:] for k, v in form.items() if k.startswith("tool:") and v]
        mode = form.get("tools_mode")
        if mode == "default" and "tools_shown" in form and set(ticked) != set(filter(None, form["tools_shown"].split(","))):
            mode = "chosen"  # ticks changed but "Its model's defaults" left selected: the ticks are what was meant
        if mode == "default":  # the form had a Tools section
            opts["tools"] = "default"
        elif mode == "chosen":
            opts["tools"] = ",".join(ticked) or "none"
        captain = form.get("captain") == "on"
        session = form.get("session", "").strip()
        try:
            if session and bot is None:  # carry on a CLI conversation: the agent is the conversation's
                if not self.is_admin:
                    raise UserError("Only the admin can import a conversation.")
                vendor = session.split(":", 1)[0]
                if opts.get("agent") != vendor:  # the model picked belongs to another agent: its default
                    opts.pop("model", None)
                opts.pop("agent", None)
                opts["session"] = session
            if bot is None:
                name = form.get("name", "").strip()
                saved, warnings = await self.squads.add_bot(squad, name, opts, captain, prompt_is_text=True)
                text = f"{saved.shown} joined {squad}." + (" It's the captain." if saved.captain else "")
            else:
                typed = form.get("name", "").strip()
                if typed and typed != self.registry.bot(squad, bot).shown:  # its case
                    opts["name"] = typed
                saved, warnings = await self.squads.set_bot(squad, bot, opts, captain, prompt_is_text=True)
                text = f"{saved.shown} saved."
        except UserError as e:  # show the form again, with what was typed
            data = await self.bot_form(squad, bot, form)
            return self.render("bot_form.html", [("warn", str(e))], **data)
        return await self.show(["squad", squad], ok(text, warnings), f"#/squad/{squad}")

    # what the views show

    def elsewhere(self, squad) -> str | None:
        """The Tokenia a squad runs on if it isn't the primary, for the mark beside its name; None
        on the primary. `squad`: its name, or anything with a `name`."""
        name = squad if isinstance(squad, str) else (squad.get("name") if isinstance(squad, dict)
                                                     else getattr(squad, "name", None))
        found = self.registry.squad(name) if name else None
        if not found or not found.tokenia or found.tokenia == self.config.primary_tokenia:
            return None
        return found.tokenia

    def squad_cards(self) -> list[dict]:
        cards = []
        for p in self.registry.squads(self.user):
            bots = self.registry.bots(p.name)
            captain = next((b.shown for b in bots if b.captain), None)
            links = [k.other(p.name) for k in self.registry.links(p.name) if k.state == "open"]
            cards.append(dict(name=p.name, shown=p.shown, about=p.about, state=state_of(p), bots=len(bots), captain=captain,
                              busy=sum(1 for b in bots if self.router.busy(p.name, b.name)), links=links,
                              tokenia=tokenia_name(self.config, p) if self.squads.several else None))
        return cards

    def needs(self) -> dict:
        items = self.attention.items(self.user) if self.attention else []
        rows = [dict(item=i, when=ago(i.since) if i.since else "", page=i.page,
                     href=f"/#/room/{i.room}/{i.event}" if i.room and i.event else None) for i in items]
        return dict(items=[r for r in rows if r["item"].kind in DECIDE], look=[r for r in rows if r["item"].kind in LOOK])

    # documents

    @property
    def user_name(self) -> str:
        return localpart(self.user)

    def doc(self, squad: str, doc_id: str):
        doc = self.registry.doc(int(doc_id)) if doc_id.isdigit() and self.tools.documents else None
        if not doc or doc.squad != squad:
            raise NotFound(f"{squad} has no document #{doc_id}.")
        return doc

    def doc_list(self, squad: str) -> dict:
        return dict(n=squad, docs=[dict(doc=d, when=ago(d.updated_at)) for d in self.registry.docs(squad)])

    def doc_view(self, squad: str, doc_id: str, version: str | None = None, changes: bool = False) -> dict:
        doc = self.doc(squad, doc_id)
        v = int(version) if version and version.isdigit() else doc.version
        if not 1 <= v <= doc.version or (changes and v < 2):
            raise NotFound(f"Document #{doc.id} has no version {version}." if not changes else
                           "The first version has nothing to compare with.")
        text = self.tools.documents.text(doc, v)
        if text is None:
            raise NotFound(f"Version {v} of document #{doc.id} is missing from the squad's files folder.")
        return dict(n=squad, doc=doc, v=v, latest=v == doc.version, changes=changes,
                    lines=self.tools.documents.changes(doc, v) if changes else [],
                    html=Markup(markdown.render(text)), when=ago(doc.updated_at),
                    chat=f"/#/room/{doc.room or self.registry.squad(squad).room_id}/{doc.card}"
                    if doc.card else None)

    def squad(self, name: str) -> dict:
        p = self.registry.squad(name)
        if not p:
            raise NotFound(f"No squad called {name}.")
        bots = []
        box = self.toolbox(name)
        for b in self.registry.bots(name):
            running = self.registry.running_turns(name, b.name)
            worker = self.router.workers.get((name, b.name))
            queued = len(worker.pending) + len(worker.asks) if worker else 0
            ctx = self.router.context_of(name, b.name)
            bots.append(dict(bot=b, abilities=abilities(b), working=bool(running), queued=queued,
                             tools=tools_line(b, box.cached()) if box else "",
                             can_lead=agent(b.agent).tools,
                             in_terminal=(name, b.name) in self.router.in_terminal,
                             since=running[0].started_at if running else None,
                             waiting=worker.waiting if worker else None,  # behind a plan's usage limit
                             context=dict(share=round(100 * ctx["used"] / ctx["window"]), used=tokens(ctx["used"]),
                                          window=tokens(ctx["window"])) if ctx else None))
        tasks = self.registry.tasks(name, OPEN_STATES)
        return dict(squad=p, state=state_of(p), bots=bots, tasks=tasks, docs=self.registry.docs(name)[:T.page_docs],
                    done=len(self.registry.tasks(name, ("done",))),
                    on_limit="continue" if continues(p) else "wait",
                    direct_chats=self.squads.direct_chats_on(p),
                    blocked=self.squads.tokenia_refusal(p),  # the owner can't resume it
                    tokenia=self.tokenia_choices(p, has_bots=bool(bots)),
                    links=self.links(name),
                    turns=self.registry.recent_turns(name, T.page_turns), bot_names=[b["bot"].name for b in bots],
                    **self.conversations(name),
                    wakes=[dict(wake=w, every=span(w.every) if w.every else "",
                                until=clock(w.until) if w.until else "", at=clock(w.due))
                           for w in self.registry.wakes(name)])

    def tokenia_choices(self, squad=None, has_bots: bool = False) -> dict | None:
        """The Tokenias the signed-in account may put a squad on, and the squad's (its own, even if
        no longer allowed). None when there's just one."""
        if not self.squads.several:
            return None
        names = self.squads.allowed_tokenias(self.user)
        if squad is None:
            current = self.config.primary_tokenia if self.config.primary_tokenia in names else (names or [None])[0]
        else:
            current = tokenia_name(self.config, squad)
        return dict(names=names if current in names or current is None else [current, *names], current=current,
                    locked=has_bots)

    def toolbox(self, squad: str):
        """A squad's Tokenia's tool servers."""
        return self.router.toolbox_of(squad)

    def all_links(self) -> list[dict]:
        """Every link between the user's squads, for the Squads list."""
        mine = {p.name: p for p in self.registry.squads(self.user)}
        return [dict(a=mine[k.a], b=mine[k.b], link=k, url=f"/#/room/{k.room_id}")
                for k in self.registry.links() if k.a in mine and k.b in mine]

    def links(self, squad: str) -> dict:
        """Its liaison links, and the squads it could be linked with."""
        liaison = self.squads.liaison
        rows = liaison.directory(squad) if liaison else []
        return dict(on=bool(liaison), linked=[dict(squad=p, link=k) for p, k in rows if k],
                    others=[p for p, k in rows if not k or k.state != "open"],
                    url=lambda room: f"/#/room/{room}")  # in Element, as Needs you opens rooms

    def conversations(self, squad: str) -> dict:
        """Conversations between bots: the latest, and each bot's habits over the last few hundred."""
        recent = self.registry.conversations(squad, limit=T.page_talk_history)
        habits: dict[str, dict] = {}
        for c in recent:
            for bot, n in c.counts.items():
                h = habits.setdefault(bot, dict(bot=bot, talks=0, messages=0, opened=0, extended=0))
                h["talks"] += 1
                h["messages"] += n
            if c.opener in habits:
                habits[c.opener]["opened"] += 1
            for e in c.extended:
                if e.get("bot") in habits:
                    habits[e["bot"]]["extended"] += 1
        for h in habits.values():
            h["average"] = f"{h['messages'] / h['talks']:.1f}" if h["talks"] else "0"
        return dict(talks=[dict(c=c, when=ago(c.updated_at), members=", ".join(c.counts),
                                href=f"/#/room/{c.room_id}/{c.thread}") for c in recent[:T.page_talks]],
                    habits=sorted(habits.values(), key=lambda h: h["bot"]))

    async def bot_form(self, squad: str, name: str | None, typed: dict[str, str] | None = None) -> dict:
        p = self.registry.squad(squad)
        if not p:
            raise NotFound(f"No squad called {squad}.")
        bot = self.registry.bot(squad, name) if name else None
        if name and not bot:
            raise NotFound(f"{squad} has no bot called {name}.")
        try:
            catalog = await self.squads.models_for(squad, self.agent_models)  # its Tokenia's
        except Exception:
            catalog = None
        values = dict(name="", model=plain_model(catalog), access="yolo", role="", about="", prompt="", workspace="", scope="",
                      captain=False, agent="", model_text="", session="")
        if bot:
            values.update(name=bot.shown, model=f"{bot.agent}/{bot.model}", access=bot.access, role=bot.role or "",
                          about=bot.about or "", prompt=bot.prompt or "", workspace=bot.workspace or "",
                          scope=", ".join(bot.scope), captain=bot.captain, agent=bot.agent or "",
                          model_text=bot.model or "")
        if typed:
            values.update({k: v for k, v in typed.items() if k in values and k != "captain"})
            values["captain"] = typed.get("captain") == "on" or (bot.captain if bot else False)
        if bot and catalog:  # a bot keeps its agent: only that agent's models
            catalog = {bot.agent: catalog.get(bot.agent) or [bot.model]}
        return dict(squad=p, bot=bot, values=values, catalog=catalog, access=ACCESS, access_help=ACCESS_HELP,
                    has_captain=self.registry.captain(squad) is not None, can_import=self.is_admin and not bot,
                    tools=await self.tool_choices(p, bot, typed))

    async def tool_choices(self, squad, bot, typed: dict[str, str] | None) -> dict | None:
        """The bot form's Tools section: Tokenia's tool servers this squad's bots may have, which
        the bot has, and any a channel bound to its session outside Squads (kept, not changed here)."""
        if bot and not agent(bot.agent).tools:
            return None
        box = self.toolbox(squad.name)
        catalog = await box.catalog() if box else None
        if catalog is None:
            return None
        offered = catalog.offered()
        default = bot is None or bot.tools is None
        have = set(toolbox.shown(bot.tools if bot else None, bot.model if bot else None, catalog) or [])
        if typed and typed.get("tools_mode"):
            default = typed["tools_mode"] == "default"
            have = {k[5:] for k, v in typed.items() if k.startswith("tool:") and v} if not default else have
        bound: list[str] = []
        if bot and bot.session:
            try:
                now = (await self.router._client(squad).get_session(bot.session)).get("tools")  # its Tokenia's
                raw = self.registry.get(TOOLS + bot.session)
                bound = toolbox.others(now, json.loads(raw) if raw else None, catalog.default_for(bot.model))
            except Exception:
                pass
        probe = bot or Bot(squad=squad.name, name="", mxid="")  # a new bot: any other has it
        rows = []
        for n in offered:
            other = self.squads.holder(probe, n) if catalog.exclusive(n) else None
            taken = self.squads.held_by(probe, other) if other and not (bot and n in (bot.tools or [])) else None
            rows.append(dict(name=n, about=catalog.summary(n), on=(n in have or n in bound) and not taken,
                             bound=n in bound, own=not catalog.servers[n]["builtin"],
                             exclusive=catalog.exclusive(n), taken=taken))
        rows += [dict(name=n, about="", on=True, bound=True, own=True) for n in bound if n not in offered]
        defaults = catalog.default_for(bot.model) if bot else []
        return dict(rows=rows, default=default, defaults=defaults, new=bot is None)

    async def status(self) -> dict:
        plans, error = [], None
        gateways = self.squads.gateways
        several = gateways is not None and len(gateways) > 1
        if self.quota or several:
            try:  # each Tokenia's plans, of those the account may use
                plans = await (gateways.quota(self.squads.allowed_tokenias(self.user)) if several else self.quota())
            except Exception as e:
                error = str(e)
        mine = {p.name for p in self.registry.squads(self.user)}
        running = [t for t in self.registry.running_turns() if t.squad in mine]
        since = datetime.fromtimestamp(time.time() - T.usage_hours * 3600, UTC).isoformat(timespec="seconds")
        usage: dict[str, list] = {}
        for row in self.registry.usage(since):
            if row.squad in mine:
                usage.setdefault(row.squad, []).append(row)
        return dict(plans=plans, quota_error=error, running=running, usage=usage, now=time.time())

    # rendering

    def render(self, template: str, flash: list[tuple[str, str]] | None = None, location: str | None = None,
               status: int = 200, **data) -> HTMLResponse:
        html = self.env.get_template(template).render(flash=flash or [], **data)
        headers = {"Cache-Control": "no-store"}
        user = _USER.get(None)
        if user:
            headers["X-Squads-User"] = localpart(user)  # shown in the page's header
        if user == self.config.admin:
            headers["X-Squads-Admin"] = "1"  # the page shows the Accounts link
        if location:
            headers["X-Squads-Location"] = location
        if user and self.attention:  # the count on the Needs you tab, kept fresh by every view
            try:
                headers["X-Squads-Needs"] = str(len(needing(self.attention.items(user))))
            except Exception:
                log.exception("counting what needs %s", user)
        return HTMLResponse(html, status_code=status, headers=headers)


class NotFound(Exception):
    pass


def ticked_tokenias(form: dict[str, str]) -> list[str] | None:
    """The Tokenias ticked on an Accounts form; None if it had no such boxes (one Tokenia)."""
    if "tokenias_shown" not in form:
        return None
    return [k.removeprefix("tokenia:") for k, v in form.items() if k.startswith("tokenia:") and v]


def ok(text: str, warnings: list[str] | None = None) -> list[tuple[str, str]]:
    return [("ok", text)] + [("warn", w) for w in warnings or []]


def state_of(p) -> str:
    return "paused" if p.paused else "open"


def bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    return auth.removeprefix("Bearer ").strip() or None if auth.startswith("Bearer ") else None


def session_key(token: str) -> str:
    return PAGE + hashlib.sha256(token.encode()).hexdigest()


def ago(stamp: str | float | None) -> str:
    """'3 min ago' for an ISO time (or a Unix time in the future: 'in 2 h')."""
    if stamp is None or stamp == "":
        return ""
    when = stamp if isinstance(stamp, (int, float)) else datetime.fromisoformat(stamp).timestamp()
    delta = time.time() - when
    future, delta = delta < 0, abs(delta)
    if delta < 60:
        text = "now" if not future else "in under a minute"
        return text
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if delta >= size:
            n = int(delta // size)
            return f"in {n} {unit}" if future else f"{n} {unit} ago"
    return ""
