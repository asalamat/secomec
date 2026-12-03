"""Read SharePoint Online libraries through Microsoft Graph and index them in Knowledge."""
import base64
import hashlib
import json
import os
import re
import secrets
import threading
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from uuid import UUID

import company
import knowledge
import store


GRAPH = "https://graph.microsoft.com/v1.0"
IDENTITY = "https://login.microsoftonline.com"
SCOPE = "https://graph.microsoft.com/Sites.Read.All"
CALLBACK = "/api/knowledge/sharepoint/callback"
ACTIVE = {"sign_in", "authorizing", "ready", "importing"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_sharepoint_versions (
    source_key TEXT PRIMARY KEY, etag TEXT NOT NULL
);
"""
_jobs = {}
_pending = {}
_lock = threading.RLock()


class SharePointError(ValueError):
    pass


class GraphError(SharePointError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Cancelled(Exception):
    pass


def _site(value):
    url = urlsplit(value)
    host = url.netloc.lower()
    path = unquote(url.path).strip("/")
    if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.sharepoint\.com", host)
            or url.query or url.fragment or "\\" in path
            or any(part in {".", ".."} or part.startswith(":") for part in path.split("/"))):
        raise SharePointError("Enter a SharePoint Online site URL such as https://contoso.sharepoint.com/sites/IT.")
    return host, path


def _selection(body):
    def field(name, default=""):
        value = body.get(name)
        if value is None or value == "":
            value = default
        if not isinstance(value, str) or len(value) > 2048:
            raise SharePointError("Enter valid SharePoint connection details.")
        return value.strip()

    host, site = _site(field("url"))
    folder = field("folder").strip("/")
    if "\\" in folder or any(part in {".", ".."} for part in folder.split("/")):
        raise SharePointError("Enter a folder relative to the document library.")
    try:
        tenant = str(UUID(field("tenant", os.getenv("SOCOMEC_SHAREPOINT_TENANT_ID", ""))))
        client = str(UUID(field("client", os.getenv("SOCOMEC_SHAREPOINT_CLIENT_ID", ""))))
    except ValueError as exc:
        raise SharePointError("Enter the Microsoft Entra directory and application IDs.") from exc
    return host, site, field("library"), folder, tenant, client, field("username")


def _redirect_uri(req):
    return f"http://localhost:{req.server.server_port}{CALLBACK}"


def _microsoft(url, values):
    request = Request(url, urlencode(values).encode(), {"Accept": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                payload = json.loads(exc.read(16384))
            except (UnicodeError, ValueError):
                payload = {}
        return {"error": str(payload.get("error") or f"HTTP {exc.code}")}


class DownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or not re.fullmatch(
            r"[a-z0-9.-]+\.(sharepoint\.com|1drv\.com)", url.netloc, re.I,
        ):
            raise SharePointError("Microsoft Graph returned an unrecognized download address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Graph:
    def __init__(self, token, cancel):
        self.token = token
        self.cancel = cancel
        self.downloads = build_opener(DownloadRedirect())

    def get(self, address, download=False):
        url = GRAPH + address if address.startswith("/") else address
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "graph.microsoft.com" or not parts.path.startswith("/v1.0/"):
            raise SharePointError("Microsoft Graph returned an unrecognized page address.")
        req = Request(url, headers={"Accept": "*/*" if download else "application/json"})
        # A Graph content request redirects to a signed download URL. The
        # bearer token belongs only on the initial Microsoft Graph request.
        req.add_unredirected_header("Authorization", "Bearer " + self.token)
        for attempt in range(4):
            if self.cancel.is_set():
                raise Cancelled
            try:
                opener = self.downloads.open if download else urlopen
                with opener(req, timeout=25) as response:
                    return response.read(knowledge.MAX_BYTES + 1) if download else json.load(response)
            except HTTPError as exc:
                with exc:
                    status, delay = exc.code, exc.headers.get("Retry-After", "")
                if status in (429, 503) and attempt < 3:
                    pause = min(60, max(1, int(delay))) if delay.isascii() and delay.isdigit() and len(delay) < 9 else 2 ** (attempt + 1)
                    if self.cancel.wait(pause):
                        raise Cancelled
                    continue
                message = {
                    401: "Microsoft sign-in expired. Sign in again to continue the import.",
                    403: "Microsoft Graph denied access. Check the app permission and your SharePoint access.",
                    404: "Microsoft Graph could not find the selected site, library, folder, or file.",
                }.get(status, f"Microsoft Graph returned HTTP {status}.")
                raise GraphError(status, message) from None

    def items(self, address):
        while address:
            page = self.get(address)
            yield from page["value"]
            address = page.get("@odata.nextLink")


class Job:
    def __init__(self, slug, selection, redirect):
        self.slug = slug
        self.cancel = threading.Event()
        self.begin = threading.Event()
        self.authorization = threading.Event()
        self.auth_code = None
        self.oauth_state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(48)
        self.redirect = redirect
        host, site, library, folder, tenant, client, username = selection
        self.identity = f"{IDENTITY}/{tenant}/oauth2/v2.0"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        parameters = {
            "client_id": client, "redirect_uri": redirect, "scope": SCOPE,
            "response_type": "code", "response_mode": "query", "prompt": "login",
            "state": self.oauth_state, "code_challenge": challenge, "code_challenge_method": "S256",
        }
        if username:
            parameters["login_hint"] = username
        site_url = f"https://{host}/{quote(site, safe='/')}"
        self.state = {
            "status": "sign_in", "sign_in_url": f"{self.identity}/authorize?{urlencode(parameters)}",
            "imported": 0, "unchanged": 0, "skipped": 0, "failed": 0, "errors": [],
            "target": " / ".join(part for part in (site_url.rstrip("/"), library or "Default library", folder) if part),
        }

    def update(self, **changes):
        with _lock:
            self.state.update(changes)

    def count(self, key, error=None):
        with _lock:
            self.state[key] += 1
            if error and len(self.state["errors"]) < 15:
                self.state["errors"].append(error)

    def public(self):
        with _lock:
            result = dict(self.state, errors=self.state["errors"][:])
            if result["status"] != "sign_in":
                result["sign_in_url"] = None
            return result

    def sign_in(self, client):
        finished = self.authorization.wait(600)
        with _lock:
            _pending.pop(self.oauth_state, None)
            code, self.auth_code = self.auth_code, None
        if self.cancel.is_set():
            raise Cancelled
        if not finished:
            raise SharePointError("Microsoft sign-in timed out. Start again.")
        if not code:
            raise SharePointError("Microsoft sign-in was cancelled or denied.")
        verifier, self.verifier = self.verifier, None
        reply = _microsoft(self.identity + "/token", {
            "client_id": client, "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.redirect, "code_verifier": verifier, "scope": SCOPE,
        })
        if not reply.get("access_token"):
            error = reply.get("error", "unknown error")
            raise SharePointError(f"Microsoft could not complete sign-in ({error}). Check the Entra app and redirect URI.")
        return reply["access_token"], int(reply.get("expires_in", 3600))

    def run(self, selection):
        host, site, library, folder, _, client, _ = selection
        try:
            token, lifetime = self.sign_in(client)
            if self.cancel.is_set():
                raise Cancelled
            self.update(status="ready", sign_in_url=None)
            confirmed = self.begin.wait(max(1, min(lifetime, 86400)))
            if self.cancel.is_set():
                raise Cancelled
            if not confirmed:
                raise SharePointError("Microsoft sign-in expired before import. Sign in again.")
            graph = Graph(token, self.cancel)
            with company.use(self.slug):
                self.scan(graph, host, site, library, folder)
            self.update(status="complete")
        except Cancelled:
            self.update(status="cancelled")
        except SharePointError as exc:
            self.update(status="failed", message=str(exc))
        except (URLError, OSError, ValueError, TypeError, KeyError) as exc:
            message = "Could not connect to Microsoft or read its response."
            if isinstance(exc, URLError) and "CERTIFICATE_VERIFY_FAILED" in str(exc.reason):
                message = "This PC could not verify Microsoft’s TLS certificate. Check Windows certificate trust or the network proxy."
            self.update(status="failed", message=message)
        except Exception:
            self.update(status="failed", message="The SharePoint import could not finish. Try again to resume.")
            raise
        finally:
            self.verifier = None
            self.update(sign_in_url=None)

    def scan(self, graph, host, site, library, folder):
        address = f"/sites/{host}:/{quote(site, safe='/')}" if site else f"/sites/{host}"
        site_id = quote(graph.get(address)["id"], safe=",")
        if library:
            drive = next((d for d in graph.items(f"/sites/{site_id}/drives")
                          if d["name"].casefold() == library.casefold()), None)
            if drive is None:
                raise SharePointError(f"Could not find the document library {library}.")
        else:
            drive = graph.get(f"/sites/{site_id}/drive")
        prefix = f'/drives/{quote(drive["id"], safe="")}'
        root = f"/root:/{quote(folder, safe='/')}:" if folder else "/root"
        queue = [(prefix + root + "/children", folder)]
        visited = set()
        store.ensure(SCHEMA, "knowledge_sharepoint")
        while queue:
            address, relative = queue.pop()
            for item in graph.items(address):
                if self.cancel.is_set():
                    raise Cancelled
                if "remoteItem" in item or "deleted" in item:
                    self.count("skipped")
                    continue
                item_id = item["id"]
                if item_id in visited:
                    continue
                visited.add(item_id)
                name = item["name"]
                path = f"{relative}/{name}" if relative else name
                item_address = prefix + "/items/" + quote(item_id, safe="")
                if "folder" in item:
                    queue.append((item_address + "/children", path))
                elif "file" in item:
                    source = f'{host}/{site + "/" if site else ""}{drive["name"]}/{path}'
                    self.import_file(graph, prefix, item_address, item, source)

    def import_file(self, graph, prefix, address, item, source):
        name = item["name"]
        if Path(name).suffix.lower() not in knowledge.FORMATS:
            self.count("skipped")
            return
        if item.get("size", 0) > knowledge.MAX_BYTES:
            self.count("failed", f"{name} exceeds the 15 MiB document limit.")
            return
        key = "sharepoint:" + prefix + "/" + item["id"]
        etag = item.get("eTag")
        version = store.one("SELECT etag FROM knowledge_sharepoint_versions WHERE source_key=?", (key,))
        if etag and version and version["etag"] == etag:
            self.count("unchanged")
            return
        try:
            data = graph.get(address + "/content", download=True)
            if self.cancel.is_set():
                raise Cancelled
            _, changed = knowledge.import_document(name, data, source=source, source_key=key)
        except knowledge.DocumentError as exc:
            self.count("failed", f"{name} | {exc}")
            return
        except GraphError as exc:
            if exc.status not in (403, 404):
                raise
            self.count("failed", f"{name} | {exc}")
            return
        if etag:
            store.execute("INSERT INTO knowledge_sharepoint_versions(source_key,etag) VALUES(?,?) "
                          "ON CONFLICT(source_key) DO UPDATE SET etag=excluded.etag", (key, etag))
        self.count("imported" if changed else "unchanged")


def register(route, ApiError):
    from server import Raw

    def same_screen(req):
        origin = req.headers.get("Origin")
        host = (req.headers.get("Host") or "").lower()
        if origin and origin.lower() not in (f"http://{host}", f"https://{host}"):
            raise ApiError(403, "Open the SOCOMEC Knowledge screen to start or cancel an import.")

    @route("GET", "/api/knowledge/sharepoint")
    def status(req, query, body):
        with _lock:
            job = _jobs.get(company.current_slug())
            return {"job": job.public() if job else None,
                    "redirect_uri": _redirect_uri(req),
                    "tenant": os.getenv("SOCOMEC_SHAREPOINT_TENANT_ID", ""),
                    "client": os.getenv("SOCOMEC_SHAREPOINT_CLIENT_ID", "")}

    @route("POST", "/api/knowledge/sharepoint")
    def start(req, query, body):
        same_screen(req)
        try:
            selection = _selection(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        slug = company.current_slug()
        with _lock:
            current = _jobs.get(slug)
            if current and current.state["status"] in ACTIVE:
                raise ApiError(409, "A SharePoint import is already running for this company.")
            job = _jobs[slug] = Job(slug, selection, _redirect_uri(req))
            _pending[job.oauth_state] = job
            threading.Thread(target=job.run, args=(selection,), daemon=True, name=f"sharepoint-{slug}").start()
        return {"job": job.public()}

    @route("GET", CALLBACK)
    def callback(req, query, body):
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if not query:
            page = (b"<!doctype html><meta charset=utf-8><title>SOCOMEC SharePoint</title>"
                    b"<h1>Return to SOCOMEC</h1><p>Check the SharePoint connection in the Knowledge tab.</p>")
            return Raw(page, "text/html; charset=utf-8", headers)
        state = query.get("state", "")
        code = query.get("code", "")
        with _lock:
            job = _pending.get(state)
            if not job or job.cancel.is_set() or job.state["status"] != "sign_in":
                raise ApiError(400, "This Microsoft sign-in request has expired or was already used.")
            _pending.pop(state)
            job.auth_code = code if 0 < len(code) <= 8192 and "error" not in query else None
            job.update(status="authorizing", sign_in_url=None)
            job.authorization.set()
        return Raw(b"", headers={**headers, "Location": CALLBACK}, status=303)

    @route("POST", "/api/knowledge/sharepoint/cancel")
    def cancel(req, query, body):
        same_screen(req)
        with _lock:
            job = _jobs.get(company.current_slug())
            if job:
                job.cancel.set()
                job.authorization.set()
                job.begin.set()
            return {"job": job.public() if job else None}

    @route("POST", "/api/knowledge/sharepoint/import")
    def begin_import(req, query, body):
        same_screen(req)
        with _lock:
            job = _jobs.get(company.current_slug())
            if not job or job.state["status"] != "ready" or job.cancel.is_set():
                raise ApiError(409, "Sign in with Microsoft before importing to RAG.")
            job.update(status="importing")
            job.begin.set()
            return {"job": job.public()}
