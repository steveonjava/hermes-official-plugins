"""browser_download for the Camofox backend: start a download in the task's tab and save the file.

camofox-browser (>= 1.19) captures every download of a managed tab server-side. It keeps the bytes
for 15 minutes and serves them only to the owning ``userId`` at
``GET /tabs/<tab>/downloads/<id>/content``. This tool:

1. starts the download in one of three ways: click an element (``ref``), open a link from inside the
   page so the page's cookies apply (``url``), or take the PDF the tab is showing
   (``current_page``, via ``POST /tabs/<tab>/fetch-current-resource``);
2. waits for a record that was not there before, on the task's tab or on a popup it opened (popups
   inherit the tab's ``listItemId``);
3. streams that record's bytes with a size cap, checks them against the server's SHA-256 and byte
   count, and saves the file under the profile's ``browser_downloads`` directory. An existing file is
   never overwritten.

The download list is read without ``consume``. Reading here never deletes a record another caller
has not read yet, and records this call did not start are ignored.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional
from urllib.parse import quote, unquote, urlsplit

import requests

from . import camofox_client as client
from . import camofox_policy as policy
from .camofox_tools import _dumps, _fail, _run_on_tab, _tab_gone

DOWNLOADS_DIRNAME = "browser_downloads"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # camofox-browser MAX_DOWNLOAD_ARTIFACT_BYTES
DEFAULT_WAIT_SECONDS = 60
MIN_WAIT_SECONDS = 5
MAX_WAIT_SECONDS = 300
_POLL_SECONDS = 0.5
_CHUNK = 64 * 1024
_MAX_NAME_BYTES = 180
_COMPLETED_STATES = {"completed", "complete", "finished"}
_UNSAFE_NAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')

BROWSER_DOWNLOAD = {
    "name": "browser_download",
    "description": (
        "Download a file from the current browser page and save it on this machine. Give exactly one of: "
        "ref (click the element from browser_snapshot that starts the download, e.g. a 'Download PDF' "
        "button or link), url (open that link from inside the page so the site's login applies; use this "
        "for direct file links and never browser_navigate to a file URL), or current_page=true (save the "
        "PDF the tab is displaying). Waits for the download to finish and returns the saved path, size and "
        "SHA-256. Files go to the profile's browser_downloads directory, or a subdirectory of it, and "
        "never overwrite an existing file. Requires browser_navigate first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "ref": {
                "type": "string",
                "description": "Element ref from browser_snapshot that starts the download (e.g. '@e12').",
            },
            "url": {
                "type": "string",
                "description": "http(s) link to download, opened from inside the current page.",
            },
            "current_page": {
                "type": "boolean",
                "description": "Save the PDF the tab currently displays.",
            },
            "filename": {
                "type": "string",
                "description": "Name to save as (default: the site's file name). A bare file name without directories.",
            },
            "subdir": {
                "type": "string",
                "description": "Relative subdirectory of browser_downloads, e.g. 'att/2026-11'. '..' and absolute paths are refused.",
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "How long to wait for the download to finish (default 60, max 300).",
            },
        },
        "required": [],
    },
}


class DownloadError(Exception):
    """A refusal or failure reported to the model as the tool error."""


# ---- Destination and file name safety ----

def downloads_root() -> Path:
    """``<HERMES_HOME>/browser_downloads`` (created 0700); refused when it is a symlink."""
    from hermes_constants import get_hermes_home
    root = Path(get_hermes_home()) / DOWNLOADS_DIRNAME
    if root.is_symlink():
        raise DownloadError(f"Refusing download directory {root}: it is a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root.resolve(strict=True)


def destination_dir(subdir: Optional[str]) -> Path:
    """The directory to save into: the downloads root or a relative subdirectory of it.

    Absolute paths, ``..``, backslashes, NULs and symlinked components are refused, never
    redirected; the resolved result must still be inside the root."""
    root = downloads_root()
    if subdir is None or not str(subdir).strip():
        return root
    raw = str(subdir).strip()
    if "\x00" in raw or "\\" in raw:
        raise DownloadError("Refusing subdir: backslashes and NUL characters are not allowed")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or raw.startswith("~"):
        raise DownloadError(f"Refusing subdir {raw!r}: it must be relative to {DOWNLOADS_DIRNAME}")
    if any(part == ".." for part in rel.parts):
        raise DownloadError(f"Refusing subdir {raw!r}: '..' is not allowed")
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise DownloadError(f"Refusing subdir {raw!r}: {part!r} is a symlink")
        current.mkdir(mode=0o700, exist_ok=True)
        if current.is_symlink() or not current.is_dir():
            raise DownloadError(f"Refusing subdir {raw!r}: {part!r} is not a directory")
    resolved = current.resolve(strict=True)
    if resolved != root and root not in resolved.parents:
        raise DownloadError(f"Refusing subdir {raw!r}: it resolves outside {DOWNLOADS_DIRNAME}")
    return resolved


def _clip_name(name: str) -> str:
    """Keep the name under the byte limit, preserving a short extension."""
    if len(name.encode("utf-8")) <= _MAX_NAME_BYTES:
        return name
    stem, dot, ext = name.rpartition(".")
    suffix = f".{ext}" if dot and stem and len(ext) <= 16 else ""
    base = name[: len(name) - len(suffix)] if suffix else name
    while base and len((base + suffix).encode("utf-8")) > _MAX_NAME_BYTES:
        base = base[:-1]
    return (base or "download") + suffix


def sanitize_filename(name: Any, fallback: str) -> str:
    """A server- or page-supplied name reduced to one safe path component."""
    text = unicodedata.normalize("NFC", str(name or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = _UNSAFE_NAME_CHARS.sub("_", text)
    text = "".join(ch for ch in text if ch.isprintable()).strip().lstrip(".").strip()
    if not text:
        text = fallback
    return _clip_name(text)


def requested_filename(filename: Optional[str]) -> Optional[str]:
    """Validate the caller's ``filename``: a bare name, refused (not rewritten) when it has a path."""
    if filename is None or not str(filename).strip():
        return None
    raw = str(filename).strip()
    if "/" in raw or "\\" in raw or "\x00" in raw or raw in {".", ".."}:
        raise DownloadError(f"Refusing filename {raw!r}: give a bare file name without directories")
    return sanitize_filename(raw, "download")


def _name_from_url(url: Any) -> str:
    try:
        return unquote(PurePosixPath(urlsplit(str(url or "")).path).name)
    except ValueError:
        return ""


def _final_name(requested: Optional[str], record: dict, download_id: str) -> str:
    server_name = sanitize_filename(
        record.get("filename") or record.get("suggestedFilename") or _name_from_url(record.get("url")),
        f"download-{download_id[:8]}")
    if not requested:
        return server_name
    if "." not in requested.strip(".") and "." in server_name:
        requested = _clip_name(requested + "." + server_name.rsplit(".", 1)[1])  # keep the site's extension
    return requested


# ---- Writing ----

def write_no_clobber(directory: Path, name: str, chunks: Iterable[bytes], *, max_bytes: int,
                     expected_sha256: Optional[str] = None, expected_bytes: Optional[int] = None
                     ) -> tuple[Path, int, str, bytes]:
    """Stream ``chunks`` into ``directory`` under ``name`` (or ``name-N``), mode 0600.

    The bytes land in a hidden temporary file first; a cap overrun or a size/SHA-256 mismatch
    deletes it. The final name is claimed with a hard link, which fails instead of replacing an
    existing file. Returns ``(path, bytes, sha256, first_bytes)``."""
    digest, size, head = hashlib.sha256(), 0, b""
    fd, tmp_name = tempfile.mkstemp(prefix=".partial-", dir=str(directory))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise DownloadError(f"Download exceeds the {max_bytes} byte limit")
                if len(head) < 8:
                    head += chunk[: 8 - len(head)]
                digest.update(chunk)
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        sha = digest.hexdigest()
        if isinstance(expected_bytes, int) and expected_bytes >= 0 and size != expected_bytes:
            raise DownloadError(f"Download size mismatch: received {size} bytes, Camofox recorded {expected_bytes}")
        if expected_sha256 and sha != str(expected_sha256).lower():
            raise DownloadError("Download SHA-256 mismatch between Camofox's record and the received bytes")
        stem, dot, ext = name.rpartition(".")
        if not dot or not stem:
            stem, ext = name, ""
        for n in range(1000):
            candidate = directory / (name if n == 0 else (f"{stem}-{n}.{ext}" if ext else f"{stem}-{n}"))
            try:
                os.link(tmp, candidate)
                return candidate, size, sha, head
            except FileExistsError:
                continue
        raise DownloadError(f"No free file name for {name!r} in {directory}")
    finally:
        tmp.unlink(missing_ok=True)


# ---- Camofox calls ----

def _list_downloads(session: dict[str, Any], tab_id: str) -> list[dict]:
    """The tab's download records (never ``consume``). A vanished popup counts as empty; the
    task's own tab raising 404/410 propagates so ``_run_on_tab`` can report the replaced tab."""
    try:
        data = client.get(f"/tabs/{quote(tab_id, safe='')}/downloads", params=client.user_params(session), timeout=10)
    except requests.HTTPError as exc:
        if tab_id != session["tab_id"] and _tab_gone(exc):
            return []
        raise
    items = data.get("downloads") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _candidate_tabs(session: dict[str, Any]) -> list[str]:
    """The task's tab plus live tabs carrying its session key (popups the tab opened)."""
    tabs = [session["tab_id"]]
    try:
        listed = client.get("/tabs", params=client.user_params(session), timeout=5).get("tabs", [])
    except Exception:
        return tabs
    for tab in listed if isinstance(listed, list) else []:
        tab_id = tab.get("tabId") if isinstance(tab, dict) else None
        if tab_id and tab_id not in tabs and tab.get("listItemId") == session.get("session_key"):
            tabs.append(tab_id)
    return tabs


def _record_id(record: dict) -> str:
    return str(record.get("id") or record.get("downloadId") or "")


def _snapshot_ids(session: dict[str, Any]) -> set[tuple[str, str]]:
    return {(tab, _record_id(rec)) for tab in _candidate_tabs(session)
            for rec in _list_downloads(session, tab) if _record_id(rec)}


def _wait_for_new_record(session: dict[str, Any], before: set[tuple[str, str]],
                         wait_seconds: float) -> Optional[tuple[str, dict]]:
    """First record not in ``before``; a completed one wins over a failed one seen in the same pass."""
    deadline = time.monotonic() + wait_seconds
    while True:
        failed = None
        for tab in _candidate_tabs(session):
            for rec in _list_downloads(session, tab):
                rid = _record_id(rec)
                if not rid or (tab, rid) in before:
                    continue
                state = str(rec.get("state") or "").lower()
                if rec.get("failure") or state == "failed":
                    failed = failed or (tab, rec)
                elif state in _COMPLETED_STATES or not state:
                    return tab, rec
        if failed:
            return failed
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_SECONDS)


def _observed_summary(session: dict[str, Any]) -> list[dict]:
    out = []
    for tab in _candidate_tabs(session):
        for rec in _list_downloads(session, tab):
            out.append({"filename": rec.get("filename"), "state": rec.get("state"),
                        "failure": rec.get("failure")})
    return out[-10:]


def _content_path(session: dict[str, Any], tab_id: str, record: dict) -> str:
    """The record's own content route; only a same-server relative ``/tabs/...`` path is used, so the
    bearer token is never sent to a host named by the record."""
    path = record.get("downloadUrl") or record.get("contentUrl")
    if path:
        parts = urlsplit(str(path))
        if parts.scheme or parts.netloc or not parts.path.startswith("/tabs/"):
            raise DownloadError("Camofox returned an unexpected download content URL; refusing to fetch it")
        return str(path)
    return (f"/tabs/{quote(tab_id, safe='')}/downloads/{quote(_record_id(record), safe='')}/content"
            f"?userId={quote(str(session['user_id']), safe='')}")


def _url_trigger_expression(url: str, filename: Optional[str]) -> str:
    """A fixed in-page script: a hidden ``<a download>`` for ``url``, clicked once. The values are
    JSON literals, never spliced as code."""
    return ("(() => { const a = document.createElement('a'); a.href = " + json.dumps(url)
            + "; a.download = " + json.dumps(filename or "")
            + "; a.rel = 'noopener'; a.style.display = 'none'; (document.body || document.documentElement)"
            ".appendChild(a); a.click(); a.remove(); return 'started'; })()")


def _wait_seconds(value: Any) -> float:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return float(DEFAULT_WAIT_SECONDS)
    return float(min(max(seconds, MIN_WAIT_SECONDS), MAX_WAIT_SECONDS))


def _save_record(session: dict[str, Any], tab_id: str, record: dict, dest: Path,
                 requested: Optional[str]) -> dict[str, Any]:
    download_id = _record_id(record)
    declared = record.get("bytes") if isinstance(record.get("bytes"), int) else None
    if declared is not None and declared > MAX_DOWNLOAD_BYTES:
        raise DownloadError(f"Download is {declared} bytes, over the {MAX_DOWNLOAD_BYTES} byte limit")
    response = client.request("get", _content_path(session, tab_id, record), timeout=60, stream=True)
    try:
        length = response.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
            raise DownloadError(f"Download is {length} bytes, over the {MAX_DOWNLOAD_BYTES} byte limit")
        path, size, sha, head = write_no_clobber(
            dest, _final_name(requested, record, download_id), response.iter_content(_CHUNK),
            max_bytes=MAX_DOWNLOAD_BYTES, expected_sha256=record.get("sha256"), expected_bytes=declared)
    finally:
        response.close()
    result: dict[str, Any] = {
        "success": True, "path": str(path), "filename": path.name, "bytes": size, "sha256": sha,
        "mime_type": record.get("mimeType"), "download_id": download_id,
        "source_url": policy.redact_text(str(record.get("url") or "")),
    }
    if tab_id != session["tab_id"]:
        result["from_popup_tab"] = tab_id
    if path.suffix.lower() == ".pdf" and not head.startswith(b"%PDF"):
        result["warning"] = "Saved as .pdf but the bytes are not a PDF (often a login or error page)."
    return result


# ---- Tool ----

def browser_download(ref: Optional[str] = None, url: Optional[str] = None, current_page: bool = False,
                     filename: Optional[str] = None, subdir: Optional[str] = None,
                     timeout_seconds: Any = None, task_id: Optional[str] = None) -> str:
    modes = [bool(ref and str(ref).strip()), bool(url and str(url).strip()), bool(current_page)]
    if sum(modes) != 1:
        return _fail("Give exactly one of ref, url or current_page=true.")
    target = ""
    try:  # every refusal happens before the browser is touched
        dest = destination_dir(subdir)
        requested = requested_filename(filename)
        if url:
            target = str(url).strip()
            if urlsplit(target).scheme.lower() not in {"http", "https"}:
                return _fail("url must be an http(s) link.")
            target, policy_error = policy.navigation_policy_error(target)
            if policy_error is not None:
                return _dumps(policy_error)
        session = client.get_session(task_id)
        if not session["tab_id"]:
            return _fail(client.NO_SESSION_ERROR)
        wait = _wait_seconds(timeout_seconds)

        def body(sess: dict[str, Any]) -> str:
            if current_page:
                data = client.post(client.tab_path(sess, "fetch-current-resource"), {"userId": sess["user_id"]},
                                   timeout=90)
                record = data.get("download") if isinstance(data, dict) else None
                if not isinstance(record, dict) or not _record_id(record):
                    raise DownloadError("Camofox did not return a captured resource for the current page")
                return _dumps(_save_record(sess, sess["tab_id"], record, dest, requested))
            before = _snapshot_ids(sess)
            if ref:
                client.post(client.tab_path(sess, "click"), {"userId": sess["user_id"], "ref": str(ref).strip().lstrip("@")})
            else:
                client.post(client.tab_path(sess, "evaluate"),
                            {"userId": sess["user_id"], "expression": _url_trigger_expression(target, requested)})
            found = _wait_for_new_record(sess, before, wait)
            if found is None:
                return _fail(
                    f"No download finished within {int(wait)} s. Camofox records on this tab: "
                    f"{json.dumps(_observed_summary(sess))}. If the click opened the file in the tab, "
                    "use browser_download(current_page=true) for a PDF; if a menu appeared, "
                    "browser_snapshot and pass the menu item's ref.")
            tab_id, record = found
            if record.get("failure") or str(record.get("state") or "").lower() == "failed":
                return _fail(f"The browser reported the download failed: {record.get('failure') or 'unknown error'}")
            return _dumps(_save_record(sess, tab_id, record, dest, requested))

        return _run_on_tab(session, body)
    except DownloadError as exc:
        return _fail(str(exc))
    except requests.HTTPError as exc:
        return _fail(f"Download failed: {exc}")
    except requests.ConnectionError:
        return _dumps({"success": False, "error": client.connection_error_message()})
    except Exception as exc:  # noqa: BLE001 -- the model gets the reason, never a traceback
        return _fail(str(exc))


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes"}


def handle_download(args: dict, **kw: Any) -> str:
    def opt(key: str) -> Optional[str]:
        value = args.get(key)
        return None if value is None else str(value)
    return browser_download(ref=opt("ref"), url=opt("url"), current_page=_truthy(args.get("current_page")),
                            filename=opt("filename"), subdir=opt("subdir"),
                            timeout_seconds=args.get("timeout_seconds"), task_id=kw.get("task_id"))
