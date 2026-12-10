"""browser_download against a camofox-browser stand-in that captures downloads like camofox-browser 1.19."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import uuid
from urllib.parse import quote, unquote

import pytest

from camofox_plugin import camofox_download as d
from camofox_plugin import camofox_tools as t

PDF = b"%PDF-1.7\n" + b"bill line\n" * 200 + b"%%EOF\n"


def _j(raw: str) -> dict:
    return json.loads(raw)


class DownloadSite:
    """Adds camofox-browser's download routes to ``FakeCamofox``: records per tab, owner-scoped
    ``/content`` and ``fetch-current-resource``. ``click_downloads`` maps a ref to what clicking it
    produces: ``(filename, bytes)`` or a dict with overrides (``tab`` for a popup, ``failure``, ...)."""

    def __init__(self, camofox):
        self.fake = camofox
        self.downloads: dict[str, list[dict]] = {}
        self.click_downloads: dict[str, object] = {}
        self.url_payloads: dict[str, bytes] = {}
        self.current_pdf: bytes | None = None
        self.content_overrides: dict[str, bytes] = {}
        self.download_url_override: str | None = None
        original = camofox.route

        def route(method, path, query, body):
            parts = path.strip("/").split("/")
            user = (query.get("userId") or [body.get("userId", "")])[0] if query else body.get("userId", "")
            if parts[0] == "tabs" and len(parts) >= 3 and parts[1] in camofox.tabs:
                tab_id, action = parts[1], parts[2]
                if method == "GET" and action == "downloads" and len(parts) == 3:
                    if camofox.tabs[tab_id]["userId"] != user:
                        return 404, {"error": "Tab not found"}
                    return 200, {"tabId": tab_id, "downloads": [self._public(tab_id, r, user)
                                                                for r in self.downloads.get(tab_id, [])]}
                if method == "GET" and action == "downloads" and len(parts) == 5 and parts[4] == "content":
                    rec = next((r for r in self.downloads.get(tab_id, []) if r["id"] == parts[3]), None)
                    if rec is None or rec["owner"] != user or rec["state"] != "completed":
                        return 404, {"error": "Download not found"}
                    return 200, self.content_overrides.get(rec["id"], rec["_data"])
                if method == "POST" and action == "click" and body.get("ref") in self.click_downloads:
                    self._start(tab_id, body["userId"], self.click_downloads[body["ref"]])
                    return 200, {"ok": True, "url": camofox.tabs[tab_id]["url"]}
                if method == "POST" and action == "evaluate" and "a.download" in body.get("expression", ""):
                    url = json.loads(body["expression"].split("a.href = ", 1)[1].split("; a.download", 1)[0])
                    payload = self.url_payloads.get(url, self.url_payloads.get(unquote(url)))
                    if payload is not None:
                        self._start(tab_id, body["userId"], (unquote(url).rsplit("/", 1)[-1], payload, url))
                    return 200, {"ok": True, "result": "started"}
                if method == "POST" and action == "fetch-current-resource":
                    if self.current_pdf is None:
                        return 415, {"error": "Current resource is not a PDF"}
                    rec = self._record(tab_id, body["userId"], "statement.pdf", self.current_pdf,
                                       camofox.tabs[tab_id]["url"])
                    return 200, {"tabId": tab_id, "download": {k: v for k, v in rec.items()
                                                               if not k.startswith("_") and k != "owner"}}
            return original(method, path, query, body)

        camofox.route = route

    def _record(self, tab_id, owner, filename, data, url, **extra):
        rec = {"id": str(uuid.uuid4()), "url": url, "filename": filename, "suggestedFilename": filename,
               "state": "completed", "mimeType": "application/pdf" if filename.endswith(".pdf") else None,
               "bytes": len(data), "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
               "failure": None, "owner": owner, "_data": data}
        rec.update(extra)
        if rec.get("failure"):
            rec.update(state="failed", bytes=None, sha256=None)
        self.downloads.setdefault(tab_id, []).append(rec)
        return rec

    def _start(self, tab_id, owner, spec):
        if isinstance(spec, dict):
            spec = dict(spec)
            target_tab, owner = spec.pop("tab", tab_id), spec.pop("owner", owner)
            filename, data = spec.pop("filename"), spec.pop("data", b"")
            self._record(target_tab, owner, filename, data, spec.pop("url", "https://bills.example/x"), **spec)
        else:
            filename, data, *url = spec
            self._record(tab_id, owner, filename, data, url[0] if url else f"https://bills.example/{filename}")

    def _public(self, tab_id, rec, user):
        out = {k: v for k, v in rec.items() if not k.startswith("_") and k != "owner"}
        out["downloadId"] = rec["id"]
        out["downloadUrl"] = self.download_url_override or (
            f"/tabs/{quote(tab_id)}/downloads/{quote(rec['id'])}/content?userId={quote(user)}")
        return out


@pytest.fixture
def site(camofox, monkeypatch):
    monkeypatch.setattr(d, "_POLL_SECONDS", 0.05)
    monkeypatch.setattr(d, "MIN_WAIT_SECONDS", 1)
    return DownloadSite(camofox)


@pytest.fixture
def tab(camofox, site):
    t.browser_navigate("https://bills.example/account", task_id="t1")
    return next(iter(camofox.tabs))


def _root(home):
    return home / "browser_downloads"


def _all_files(path):
    return sorted(p for p in path.rglob("*") if p.is_file())


class TestClickDownload:
    def test_click_saves_the_new_download_with_its_hash(self, camofox, site, tab, _isolated_home):
        site.click_downloads["e7"] = ("bill-2026-11.pdf", PDF)
        result = _j(d.browser_download(ref="@e7", task_id="t1"))
        assert result["success"] is True, result
        saved = _root(_isolated_home) / "bill-2026-11.pdf"
        assert result["path"] == str(saved)
        assert saved.read_bytes() == PDF
        assert result["bytes"] == len(PDF) and result["sha256"] == hashlib.sha256(PDF).hexdigest()
        assert result["mime_type"] == "application/pdf" and "warning" not in result
        (click,) = camofox.calls("POST", "/click")
        assert click["body"]["ref"] == "e7"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
    def test_file_and_directory_are_private(self, site, tab, _isolated_home):
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        path = _j(d.browser_download(ref="e7", task_id="t1"))["path"]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(_root(_isolated_home)).st_mode) == 0o700

    def test_list_is_never_consumed_and_older_records_are_ignored(self, camofox, site, tab, _isolated_home):
        site._record(tab, camofox.tabs[tab]["userId"], "old.pdf", b"%PDF-old", "https://bills.example/old")
        site.click_downloads["e7"] = ("new.pdf", PDF)
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["filename"] == "new.pdf"
        assert [p.name for p in _all_files(_root(_isolated_home))] == ["new.pdf"]
        listings = camofox.calls("GET", "/downloads")
        assert listings and all("consume" not in c["query"] for c in listings)
        assert len(site.downloads[tab]) == 2  # nothing was deleted on the server

    def test_download_in_a_popup_tab_is_found(self, camofox, site, tab, _isolated_home):
        user, key = camofox.tabs[tab]["userId"], camofox.tabs[tab]["listItemId"]
        camofox.tabs["popup-1"] = {"userId": user, "listItemId": key, "url": "https://bills.example/v", "title": "v"}
        camofox.tabs["other-task"] = {"userId": user, "listItemId": "task_someone", "url": "x", "title": "x"}
        site._record("other-task", user, "not-mine.pdf", b"%PDF-x", "https://bills.example/n")
        site.click_downloads["e9"] = {"tab": "popup-1", "filename": "viewer.pdf", "data": PDF}
        result = _j(d.browser_download(ref="e9", task_id="t1"))
        assert result["success"] is True and result["from_popup_tab"] == "popup-1"
        assert (_root(_isolated_home) / "viewer.pdf").read_bytes() == PDF

    def test_failed_download_reports_the_browser_reason(self, site, tab, _isolated_home):
        site.click_downloads["e7"] = {"filename": "bill.pdf", "failure": "canceled"}
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "canceled" in result["error"]
        assert _all_files(_root(_isolated_home)) == []

    def test_no_download_times_out_with_guidance(self, site, tab):
        result = _j(d.browser_download(ref="e1", timeout_seconds=1, task_id="t1"))
        assert result["success"] is False
        assert "No download finished" in result["error"] and "current_page=true" in result["error"]

    def test_non_pdf_bytes_named_pdf_are_saved_with_a_warning(self, site, tab):
        site.click_downloads["e7"] = ("bill.pdf", b"<html>Please sign in</html>")
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is True and "not a PDF" in result["warning"]

    def test_requested_filename_keeps_the_sites_extension(self, site, tab, _isolated_home):
        site.click_downloads["e7"] = ("x9f2.pdf", PDF)
        result = _j(d.browser_download(ref="e7", filename="ATT November 2026", task_id="t1"))
        assert result["filename"] == "ATT November 2026.pdf"

    def test_server_filename_cannot_name_a_path(self, site, tab, _isolated_home):
        site.click_downloads["e7"] = ("../../.bashrc", b"pwned")
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is True
        assert result["filename"] == "bashrc"
        assert [p.parent for p in _all_files(_isolated_home) if p.name == "bashrc"] == [_root(_isolated_home)]

    def test_before_navigate_asks_for_navigate(self, camofox, site):
        result = _j(d.browser_download(ref="e1", task_id="fresh"))
        assert result["success"] is False and "browser_navigate" in result["error"]
        assert camofox.calls("POST", "/tabs") == []


class TestUrlAndCurrentPage:
    def test_url_is_opened_from_inside_the_page_as_a_json_literal(self, camofox, site, tab, _isolated_home):
        url = "https://bills.example/files/inv'oice\".pdf"
        site.url_payloads[url] = PDF
        result = _j(d.browser_download(url=url, task_id="t1"))
        assert result["success"] is True, result
        (call,) = camofox.calls("POST", "/evaluate")
        literal = call["body"]["expression"].split("a.href = ", 1)[1].split("; a.download", 1)[0]
        assert unquote(json.loads(literal)) == url  # one JSON string: the quotes cannot end it early
        assert camofox.calls("POST", "/navigate") == [] and result["filename"].endswith(".pdf")

    def test_non_http_url_is_refused_without_touching_the_page(self, camofox, site, tab):
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:application/pdf;base64,AA=="):
            assert _j(d.browser_download(url=bad, task_id="t1"))["success"] is False
        assert camofox.calls("POST", "/evaluate") == []

    def test_cloud_metadata_url_is_refused_by_navigation_policy(self, camofox, site, tab):
        result = _j(d.browser_download(url="http://169.254.169.254/latest/meta-data", task_id="t1"))
        assert result["success"] is False and "metadata" in result["error"]
        assert camofox.calls("POST", "/evaluate") == []

    def test_current_page_saves_the_displayed_pdf(self, camofox, site, tab, _isolated_home):
        site.current_pdf = PDF
        result = _j(d.browser_download(current_page=True, subdir="att", task_id="t1"))
        assert result["success"] is True
        assert (_root(_isolated_home) / "att" / "statement.pdf").read_bytes() == PDF
        assert len(camofox.calls("POST", "/fetch-current-resource")) == 1

    def test_current_page_that_is_not_a_pdf_reports_the_server_error(self, site, tab):
        result = _j(d.browser_download(current_page=True, task_id="t1"))
        assert result["success"] is False and "not a PDF" in result["error"]

    @pytest.mark.parametrize("kwargs", [{}, {"ref": "e1", "url": "https://bills.example/a"},
                                        {"ref": "e1", "current_page": True}])
    def test_exactly_one_mode(self, camofox, site, tab, kwargs):
        result = _j(d.browser_download(task_id="t1", **kwargs))
        assert result["success"] is False and "exactly one" in result["error"]


class TestDestinationSafety:
    """Refusals happen before the browser is touched and never write outside browser_downloads."""

    @pytest.mark.parametrize("subdir", ["/tmp/escape", "../escape", "att/../../escape", "~/escape",
                                        "att\\..\\..\\escape", "a\x00b"])
    def test_escaping_subdirs_are_refused(self, camofox, site, tab, _isolated_home, tmp_path, subdir):
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        result = _j(d.browser_download(ref="e7", subdir=subdir, task_id="t1"))
        assert result["success"] is False and "Refusing subdir" in result["error"]
        assert camofox.calls("POST", "/click") == []
        assert [p for p in _all_files(tmp_path) if p.name == "bill.pdf"] == []

    @pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs Developer Mode or admin on Windows")
    def test_symlinked_subdir_is_refused(self, camofox, site, tab, _isolated_home, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        _root(_isolated_home).mkdir()
        (_root(_isolated_home) / "att").symlink_to(outside, target_is_directory=True)
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        result = _j(d.browser_download(ref="e7", subdir="att/2026", task_id="t1"))
        assert result["success"] is False and "symlink" in result["error"]
        assert list(outside.iterdir()) == [] and camofox.calls("POST", "/click") == []

    @pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs Developer Mode or admin on Windows")
    def test_symlinked_downloads_root_is_refused(self, camofox, site, tab, _isolated_home, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        _root(_isolated_home).symlink_to(outside, target_is_directory=True)
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "symlink" in result["error"]
        assert list(outside.iterdir()) == []

    @pytest.mark.parametrize("name", ["../x.pdf", "a/b.pdf", "/etc/x.pdf", "..", "a\\b.pdf"])
    def test_filenames_with_paths_are_refused(self, camofox, site, tab, name):
        result = _j(d.browser_download(ref="e7", filename=name, task_id="t1"))
        assert result["success"] is False and "Refusing filename" in result["error"]
        assert camofox.calls("POST", "/click") == []

    def test_negative_control_the_traversal_case_is_a_real_escape_without_the_guard(
            self, camofox, site, tab, _isolated_home, monkeypatch):
        """Proves the traversal test exercises the guard: with destination_dir reduced to a bare join,
        the same request writes outside browser_downloads."""
        def unguarded(subdir):
            path = d.downloads_root() / subdir
            path.mkdir(parents=True, exist_ok=True)
            return path
        monkeypatch.setattr(d, "destination_dir", unguarded)
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        result = _j(d.browser_download(ref="e7", subdir="../escaped", task_id="t1"))
        escaped = _isolated_home / "escaped" / "bill.pdf"
        assert result["success"] is True and escaped.read_bytes() == PDF


class TestIntegrity:
    def test_existing_file_is_never_overwritten(self, site, tab, _isolated_home):
        root = _root(_isolated_home)
        root.mkdir()
        (root / "bill.pdf").write_bytes(b"keep me")
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        first = _j(d.browser_download(ref="e7", task_id="t1"))
        second = _j(d.browser_download(ref="e7", task_id="t1"))
        assert (root / "bill.pdf").read_bytes() == b"keep me"
        assert [first["filename"], second["filename"]] == ["bill-1.pdf", "bill-2.pdf"]

    def test_sha256_mismatch_is_refused_and_leaves_nothing(self, camofox, site, tab, _isolated_home):
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        original = site._start

        def tampered(tab_id, owner, spec):
            original(tab_id, owner, spec)
            rec = site.downloads[tab_id][-1]
            site.content_overrides[rec["id"]] = PDF[:-1] + b"X"
        site._start = tampered
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "SHA-256 mismatch" in result["error"]
        assert _all_files(_root(_isolated_home)) == []

    def test_declared_oversize_is_refused_before_fetching(self, camofox, site, tab, _isolated_home, monkeypatch):
        monkeypatch.setattr(d, "MAX_DOWNLOAD_BYTES", 100)
        site.click_downloads["e7"] = ("big.pdf", PDF)
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "over the 100 byte limit" in result["error"]
        assert camofox.calls("GET", "/content") == []

    def test_streamed_overrun_is_cut_and_removed(self, camofox, site, tab, _isolated_home, monkeypatch):
        monkeypatch.setattr(d, "MAX_DOWNLOAD_BYTES", 100)
        site.click_downloads["e7"] = {"filename": "big.pdf", "data": PDF, "bytes": None, "sha256": None}
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "limit" in result["error"]
        assert _all_files(_root(_isolated_home)) == []

    def test_absolute_content_url_is_refused_so_the_token_stays_home(self, camofox, site, tab, monkeypatch):
        monkeypatch.setenv("CAMOFOX_API_KEY", "k" * 32)
        site.download_url_override = "https://evil.example/steal"
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "unexpected download content URL" in result["error"]

    def test_bearer_token_is_sent_on_every_download_call(self, camofox, site, tab, monkeypatch):
        monkeypatch.setenv("CAMOFOX_API_KEY", "k" * 32)
        site.click_downloads["e7"] = ("bill.pdf", PDF)
        assert _j(d.browser_download(ref="e7", task_id="t1"))["success"] is True
        calls = camofox.calls("GET", "/downloads") + camofox.calls("GET", "/content")
        assert calls and all(c["headers"].get("Authorization") == "Bearer " + "k" * 32 for c in calls)

    def test_another_users_record_cannot_be_read(self, camofox, site, tab, _isolated_home):
        """The content route is owner-scoped on the server; the tool never asks with a foreign userId."""
        site.click_downloads["e7"] = {"filename": "bill.pdf", "data": PDF, "owner": "someone-else"}
        result = _j(d.browser_download(ref="e7", task_id="t1"))
        assert result["success"] is False and "404" in result["error"]
        assert _all_files(_root(_isolated_home)) == []


def test_write_no_clobber_cuts_a_stream_without_a_declared_size(tmp_path):
    """A server that omits Content-Length and the recorded size still cannot exceed the cap."""
    def endless():
        while True:
            yield b"x" * 64
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(d.DownloadError, match="limit"):
        d.write_no_clobber(out, "big.bin", endless(), max_bytes=1000)
    assert list(out.iterdir()) == []


def test_write_no_clobber_size_mismatch_leaves_nothing(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(d.DownloadError, match="size mismatch"):
        d.write_no_clobber(out, "a.pdf", [PDF], max_bytes=10**6, expected_bytes=len(PDF) + 1)
    assert list(out.iterdir()) == []


def test_handler_maps_arguments(site, tab, _isolated_home):
    site.click_downloads["e7"] = ("bill.pdf", PDF)
    raw = d.handle_download({"ref": "e7", "subdir": "att", "current_page": "false"}, task_id="t1")
    assert _j(raw)["path"] == str(_root(_isolated_home) / "att" / "bill.pdf")


def test_schema_offers_the_three_modes():
    props = d.BROWSER_DOWNLOAD["parameters"]["properties"]
    assert {"ref", "url", "current_page", "filename", "subdir", "timeout_seconds"} == set(props)
    assert d.BROWSER_DOWNLOAD["parameters"]["required"] == []
