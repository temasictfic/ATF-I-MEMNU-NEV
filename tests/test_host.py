"""Tests for the desktop host logic that doesn't need Windows/WebView2."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))


class RecordingEvents:
    def __init__(self) -> None:
        self.items: list[tuple[str, Any]] = []

    def publish(self, channel: str, payload: Any = None) -> None:
        self.items.append((channel, payload))

    def channels(self) -> list[str]:
        return [c for c, _ in self.items]


# --------------------------------------------------------------------------
# Tiny HTTP server with Range support (GitHub API / release assets stand-in)
# --------------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, bytes] = {}
    hits: list[tuple[str, str | None]] = []

    def log_message(self, *args: Any) -> None:  # silence
        pass

    def do_GET(self) -> None:  # noqa: N802
        body = self.routes.get(self.path)
        self.hits.append((self.path, self.headers.get("Range")))
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng[6:].split("-")[0])
            chunk = body[start:]
            self.send_response(206)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def server():
    _Handler.routes = {}
    _Handler.hits = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


# --------------------------------------------------------------------------
# Updater
# --------------------------------------------------------------------------


def test_version_compare() -> None:
    from atfi_app.updater import is_newer

    assert is_newer("3.0.1", "3.0.0")
    assert is_newer("v3.1", "3.0.9")
    assert not is_newer("3.0.0", "3.0.0")
    assert not is_newer("2.17.1", "3.0.0")
    assert not is_newer("garbage", "3.0.0")


def _release(base: str, version: str, installer: bytes, *, good_sum: bool = True) -> dict[str, bytes]:
    name = f"Kaynakca-Kontrol-Sistemi-Setup-{version}.exe"
    digest = hashlib.sha256(installer if good_sum else b"other").hexdigest()
    release = {
        "tag_name": f"v{version}",
        "body": "notes",
        "assets": [
            {"name": name, "browser_download_url": f"{base}/dl/{name}"},
            {"name": "SHA256SUMS", "browser_download_url": f"{base}/dl/SHA256SUMS"},
        ],
    }
    return {
        "/repos/x/y/releases/latest": json.dumps(release).encode(),
        f"/dl/{name}": installer,
        "/dl/SHA256SUMS": f"{digest}  {name}\n".encode(),
    }


def _updater(tmp_path: Path, base: str, events: RecordingEvents, current: str = "3.0.0"):
    from atfi_app.updater import Updater

    return Updater(
        events,  # type: ignore[arg-type]
        tmp_path / "updates",
        enabled=True,
        repo="x/y",
        current_version=current,
        api_url_template=base + "/repos/{repo}/releases/latest",
    )


def test_update_available_download_and_verify(tmp_path: Path, server) -> None:
    _, base = server
    installer = os.urandom(300_000)
    _Handler.routes = _release(base, "3.1.0", installer)
    events = RecordingEvents()
    up = _updater(tmp_path, base, events)

    assert up.check() is True
    assert events.items[-1] == ("update:available", {"version": "3.1.0", "releaseNotes": "notes"})
    assert up.state()["stage"] == "available"

    up.download()
    for _ in range(100):
        if up.state()["stage"] == "ready":
            break
        time.sleep(0.05)
    assert up.state()["stage"] == "ready"
    assert "update:downloaded" in events.channels()
    assert any(c == "update:progress" for c in events.channels())
    assert up.installer_path().read_bytes() == installer


def test_update_checksum_mismatch_is_reported(tmp_path: Path, server) -> None:
    _, base = server
    _Handler.routes = _release(base, "3.1.0", os.urandom(1000), good_sum=False)
    events = RecordingEvents()
    up = _updater(tmp_path, base, events)
    assert up.check()
    up.download()
    for _ in range(100):
        if up.state()["stage"] == "error":
            break
        time.sleep(0.05)
    assert up.state()["stage"] == "error"
    assert "update:error" in events.channels()  # user-initiated: always surfaced
    assert up.installer_path() is None


def test_no_update_when_current(tmp_path: Path, server) -> None:
    _, base = server
    _Handler.routes = _release(base, "3.0.0", b"x")
    events = RecordingEvents()
    up = _updater(tmp_path, base, events)
    assert up.check() is False
    assert events.channels() == ["update:notAvailable"]


def test_cancel_disables_install_on_quit(tmp_path: Path, server) -> None:
    _, base = server
    events = RecordingEvents()
    up = _updater(tmp_path, base, events)
    up.cancel()
    assert up.install_on_quit is False


# --------------------------------------------------------------------------
# Model manager
# --------------------------------------------------------------------------


def _manifest(base: str, files: dict[str, bytes], version: str = "v1") -> dict[str, Any]:
    return {
        "name": "m",
        "version": version,
        "files": [
            {
                "name": n,
                "size": len(b),
                "sha256": hashlib.sha256(b).hexdigest(),
                "urls": [f"{base}/missing/{n}", f"{base}/model/{n}"],
            }
            for n, b in files.items()
        ],
    }


def test_model_download_with_mirror_fallback_and_marker(tmp_path: Path, server) -> None:
    from atfi_app.model_manager import ModelManager

    _, base = server
    files = {"model.onnx": os.urandom(500_000), "config.json": b'{"id2label": {"0": "O"}}'}
    _Handler.routes = {f"/model/{n}": b for n, b in files.items()}
    events = RecordingEvents()
    mm = ModelManager(events, tmp_path / "models", manifest=_manifest(base, files), legacy_dirs=[])  # type: ignore[arg-type]
    assert mm.ready_path() is None

    ready: list[Path] = []
    mm.start(on_ready=ready.append)
    mm._thread.join(10)  # noqa: SLF001
    assert mm.status() == {"state": "ready"}
    assert ready == [mm.model_dir]
    assert mm.ready_path() == mm.model_dir
    assert (mm.model_dir / "model.onnx").read_bytes() == files["model.onnx"]
    states = [p["state"] for c, p in events.items if c == "model:status"]
    assert "downloading" in states and states[-1] == "ready"


def test_model_resume_partial_download(tmp_path: Path, server) -> None:
    from atfi_app.model_manager import ModelManager

    _, base = server
    blob = os.urandom(400_000)
    files = {"model.onnx": blob}
    manifest = _manifest(base, files)
    manifest["files"][0]["urls"] = [f"{base}/model/model.onnx"]
    _Handler.routes = {"/model/model.onnx": blob}
    mm = ModelManager(RecordingEvents(), tmp_path / "models", manifest=manifest, legacy_dirs=[])  # type: ignore[arg-type]
    mm.model_dir.mkdir(parents=True)
    (mm.model_dir / "model.onnx.part").write_bytes(blob[:150_000])
    mm.start(on_ready=lambda p: None)
    mm._thread.join(10)  # noqa: SLF001
    assert mm.status()["state"] == "ready"
    assert ("/model/model.onnx", "bytes=150000-") in _Handler.hits


def test_model_adopts_legacy_electron_copy(tmp_path: Path, server) -> None:
    from atfi_app.model_manager import ModelManager

    _, base = server
    files = {"model.onnx": os.urandom(1000)}
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "model.onnx").write_bytes(files["model.onnx"])
    mm = ModelManager(RecordingEvents(), tmp_path / "models", manifest=_manifest(base, files), legacy_dirs=[legacy])  # type: ignore[arg-type]
    mm.start(on_ready=lambda p: None)
    mm._thread.join(10)  # noqa: SLF001
    assert mm.status()["state"] == "ready"
    assert _Handler.hits == []  # nothing downloaded


def test_model_bad_hash_is_an_error(tmp_path: Path, server) -> None:
    from atfi_app.model_manager import ModelManager

    _, base = server
    files = {"model.onnx": b"expected"}
    _Handler.routes = {"/model/model.onnx": b"tampered"}
    manifest = _manifest(base, files)
    manifest["files"][0]["size"] = len(b"tampered")
    mm = ModelManager(RecordingEvents(), tmp_path / "models", manifest=manifest, legacy_dirs=[])  # type: ignore[arg-type]
    mm.start(on_ready=lambda p: None)
    mm._thread.join(10)  # noqa: SLF001
    assert mm.status()["state"] == "error"
    assert not (mm.model_dir / "model.onnx").exists()


def test_bundled_manifest_is_consistent() -> None:
    from atfi_app.model_manager import EXCLUSION_MANIFEST_PATH, load_manifest

    for path in (None, EXCLUSION_MANIFEST_PATH):
        m = load_manifest() if path is None else load_manifest(path)
        names = {f["name"] for f in m["files"]}
        assert {"config.json", "tokenizer.json"} <= names
        assert any(n.endswith(".onnx") for n in names)
        for f in m["files"]:
            assert len(f["sha256"]) == 64 and f["size"] > 0 and f["urls"]


def test_model_start_skips_cleanup_when_already_ready(tmp_path: Path) -> None:
    from atfi_app.model_manager import MARKER, ModelManager, manifest_digest

    files = {"model.onnx": b"ok"}
    manifest = _manifest("http://127.0.0.1:1", files, version="v2")
    models_root = tmp_path / "models"
    ready_dir = models_root / "m" / "v2"
    old_dir = models_root / "m" / "v1"
    ready_dir.mkdir(parents=True)
    old_dir.mkdir(parents=True)
    (ready_dir / "model.onnx").write_bytes(b"ok")
    (ready_dir / MARKER).write_text(manifest_digest(manifest), encoding="utf-8")

    mm = ModelManager(RecordingEvents(), models_root, manifest=manifest, legacy_dirs=[])  # type: ignore[arg-type]
    mm.start(on_ready=lambda p: None)
    assert mm.status() == {"state": "ready"}
    # Cleanup of old model versions is handled during installer setup, not on every launch.
    assert old_dir.is_dir()


def test_installer_include_covers_both_models_and_macros(tmp_path: Path) -> None:
    import re

    sys.path.insert(0, str(ROOT / "scripts"))
    import release_tools

    out = tmp_path / "app.iss"
    release_tools.cmd_installer_include(str(out))
    generated = out.read_text(encoding="utf-8")
    assert '#define ModelName "citeparse-32m-int8"' in generated
    assert '#define ExclusionModelName "bekko-a25m-exclusion-int8"' in generated
    assert '#define ModelsTotalMB "' in generated

    installer_text = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    defined = set(re.findall(r"^#define\s+(\w+)\b", generated + "\n" + installer_text, flags=re.MULTILINE))
    used = set(re.findall(r"\{#(\w+)\}", installer_text))
    assert used <= defined, f"Undefined Inno Setup macros: {sorted(used - defined)}"
    assert "procedure CleanupObsoleteModels()" in installer_text
    assert "CleanupOldModelVersions(" in installer_text
    assert "procedure CleanupOldInstallers()" in installer_text
    assert "CleanupOldInstallers();" in installer_text
    # Setup stays fast & offline: models are downloaded by the app in the background.
    assert "TDownloadWizardPage" not in installer_text
    assert "DownloadNerModel" not in installer_text
    assert "DownloadExclusionModel" not in installer_text
    # Uninstall offers separate choices for settings/data vs downloaded models.
    assert "UninstallRemoveSettings" in installer_text
    assert "UninstallRemoveModels" in installer_text


def test_release_tools_model_assets_supports_ner_and_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    import release_tools
    from atfi_app import net

    downloaded: list[tuple[str, str]] = []

    def _fake_download(url: str, dest: Path, *, expected_sha256=None, expected_size=None, **kwargs):
        downloaded.append((dest.name, url))
        dest.write_bytes(b"x")
        return dest

    monkeypatch.setattr(net, "download_file", _fake_download)

    for which, expected_tag in (
        ("ner", "model-citeparse-32m-int8-v1"),
        ("exclusion", "model-bekko-a25m-exclusion-int8-v1"),
    ):
        downloaded.clear()
        release_tools.cmd_model_assets(str(tmp_path / which), which)
        meta = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert meta["tag"] == expected_tag
        assert len(downloaded) == 3
        # Must download from mirrors (not the GitHub release URL being published).
        assert all("github.com/temasictfic/ATF-I-MEMNU-NEV/releases/download/" not in u for _, u in downloaded)

    with pytest.raises(SystemExit):
        release_tools.cmd_model_assets(str(tmp_path / "bad"), "unknown")


# --------------------------------------------------------------------------
# Session store
# --------------------------------------------------------------------------


def test_session_rotation_keeps_last_list_across_empty_runs(tmp_path: Path) -> None:
    from atfi_app.session_store import SessionStore

    f = tmp_path / "s.json"
    s = SessionStore(f)
    assert s.rotate() == []
    s.save_current([{"path": "C:/a.pdf", "name": "a.pdf", "importedAt": 1}])
    assert [e["path"] for e in SessionStore(f).rotate()] == ["C:/a.pdf"]
    # A run without imports must not wipe the list (it used to).
    assert [e["path"] for e in SessionStore(f).rotate()] == ["C:/a.pdf"]
    s2 = SessionStore(f)
    s2.rotate()
    s2.save_current([{"path": "C:/b.pdf"}, {"bad": 1}, "x"])
    assert [e["path"] for e in SessionStore(f).rotate()] == ["C:/b.pdf"]


# --------------------------------------------------------------------------
# Host API (router + services) through the real backend app
# --------------------------------------------------------------------------


@pytest.fixture()
def host_client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ATFI_USER_DATA_DIR", str(tmp_path / "ud"))
    monkeypatch.setenv("ATFI_LOCAL_DATA_DIR", str(tmp_path / "ld"))
    monkeypatch.setenv("ATFI_DEV_PICK_PDFS", os.pathsep.join(["/x/a.pdf", "/x/b.pdf"]))
    from fastapi.testclient import TestClient

    from atfi_app.host_api import HostServices, build_router
    from atfi_app.model_manager import ModelManager
    from atfi_app.platform_base import DevBrowserPlatform
    from atfi_app.session_store import SessionStore
    from atfi_app.updater import Updater
    from main import create_app

    events = RecordingEvents()
    services = HostServices(
        DevBrowserPlatform(),
        session=SessionStore(tmp_path / "s.json"),
        updater=Updater(events, tmp_path / "u", enabled=False),  # type: ignore[arg-type]
        model=ModelManager(events, tmp_path / "m", legacy_dirs=[]),  # type: ignore[arg-type]
    )
    app = create_app(token="t", extra_routers=[build_router(services)])
    with TestClient(app, base_url="http://127.0.0.1:9000") as client:
        yield client, services


def _rpc(client, method: str, *args: Any, token: str = "t"):
    return client.post(f"/__host/rpc/{method}", json={"args": list(args)}, headers={"X-Atfi-Token": token})


def test_host_rpc_requires_token(host_client) -> None:
    client, _ = host_client
    assert _rpc(client, "selectPdfs", token="wrong").status_code == 401
    assert client.get("/__host/pdf", params={"path": "/x.pdf"}).status_code == 401


def test_host_rpc_dialog_and_unknown_method(host_client) -> None:
    client, _ = host_client
    assert _rpc(client, "selectPdfs").json() == {"result": ["/x/a.pdf", "/x/b.pdf"]}
    assert _rpc(client, "focusMain").status_code == 200
    assert _rpc(client, "noSuchThing").status_code == 404


def test_host_list_pdfs_sorted_like_locale_compare(host_client, tmp_path: Path) -> None:
    client, _ = host_client
    d = tmp_path / "pdfs"
    d.mkdir()
    for name in ["b.pdf", "Ä.pdf", "a.PDF", "c.txt", "Z.pdf"]:
        (d / name).write_bytes(b"%PDF")
    (d / "sub.pdf").mkdir()
    names = [Path(p).name for p in _rpc(client, "listPdfsInDirectory", str(d)).json()["result"]]
    assert names == ["a.PDF", "Ä.pdf", "b.pdf", "Z.pdf"]
    assert _rpc(client, "listPdfsInDirectory", str(d / "missing")).json()["result"] == []


def test_host_pdf_read_write_roundtrip(host_client, tmp_path: Path) -> None:
    client, _ = host_client
    target = tmp_path / "out.pdf"
    payload = b"%PDF-1.7\n" + os.urandom(200_000)
    r = client.put("/__host/pdf", params={"path": str(target)}, content=payload, headers={"X-Atfi-Token": "t"})
    assert r.status_code == 200
    assert target.read_bytes() == payload
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []  # no temp left
    r = client.get("/__host/pdf", params={"path": str(target)}, headers={"X-Atfi-Token": "t"})
    assert r.status_code == 200 and r.content == payload


def test_host_pdf_rejects_non_pdf_and_relative(host_client, tmp_path: Path) -> None:
    client, _ = host_client
    h = {"X-Atfi-Token": "t"}
    assert client.get("/__host/pdf", params={"path": str(tmp_path / "x.txt")}, headers=h).status_code == 400
    assert client.get("/__host/pdf", params={"path": "rel.pdf"}, headers=h).status_code == 400
    assert client.put("/__host/pdf", params={"path": str(tmp_path / "evil.exe")}, content=b"x", headers=h).status_code == 400


def test_open_external_only_allows_web_links(host_client, monkeypatch) -> None:
    client, _ = host_client
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    assert _rpc(client, "openExternal", "https://example.org").status_code == 200
    assert _rpc(client, "openExternal", "file:///C:/Windows/System32/calc.exe").status_code == 400
    assert _rpc(client, "openExternal", "ms-settings:privacy").status_code == 400
    assert opened == ["https://example.org"]


def test_exclusion_list_fetch_and_offline_cache(host_client, server, monkeypatch) -> None:
    client, _ = host_client
    _, base = server
    _Handler.routes = {"/list.tsv": "a\tb\n".encode()}
    first = _rpc(client, "fetchExclusionList", f"{base}/list.tsv").json()["result"]
    assert first["text"] == "a\tb\n"
    assert first["fromCache"] is False
    assert first["lastUpdated"]
    # cache_only returns local cached text immediately without hitting network
    hits_before = len(_Handler.hits)
    cached_only = _rpc(client, "fetchExclusionList", f"{base}/list.tsv", True).json()["result"]
    assert cached_only["text"] == "a\tb\n"
    assert cached_only["fromCache"] is True
    assert cached_only["lastUpdated"] == first["lastUpdated"]
    assert len(_Handler.hits) == hits_before
    # Same URL going unreachable falls back to its own cached copy
    _Handler.routes = {}
    offline = _rpc(client, "fetchExclusionList", f"{base}/list.tsv").json()["result"]
    assert offline["fromCache"] is True and offline["text"] == "a\tb\n"
    assert offline["lastUpdated"] == first["lastUpdated"]
    # A different failing URL must not silently serve the previous URL's cache
    other = _rpc(client, "fetchExclusionList", f"{base}/gone.tsv").json()["result"]
    assert other["fromCache"] is False and other["text"] is None
    assert other.get("error")


# --------------------------------------------------------------------------
# Backend host: real uvicorn on a pre-bound socket, graceful stop
# --------------------------------------------------------------------------


def test_backend_host_serves_ui_and_stops(tmp_path: Path, monkeypatch) -> None:
    import urllib.request

    from atfi_app.backend_host import BackendHost, prepare_backend_import

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    prepare_backend_import(ROOT / "backend", output_dir=tmp_path / "out", model_dir=None)
    loops: list[Any] = []
    host = BackendHost(
        frontend_dir=dist,
        boot_info=lambda: {"port": host.port, "token": host.token},
        extra_routers=[],
        on_loop_ready=loops.append,
    )
    host.start()
    host.wait_started(timeout=30)
    try:
        html = urllib.request.urlopen(host.url, timeout=5).read().decode()  # noqa: S310
        assert f'"token": "{host.token}"' in html
        assert loops, "lifespan must hand the loop to the host"
        if sys.platform == "win32":
            assert isinstance(loops[0], asyncio.SelectorEventLoop)
        req = urllib.request.Request(host.url + "api/settings", headers={"X-Atfi-Token": host.token})
        assert urllib.request.urlopen(req, timeout=5).status == 200  # noqa: S310
    finally:
        host.stop()
    assert not host._thread.is_alive()  # noqa: SLF001


# --------------------------------------------------------------------------
# Single instance + drop queue
# --------------------------------------------------------------------------


def test_single_instance_activation(tmp_path: Path) -> None:
    import uuid

    from atfi_app.single_instance import SingleInstance

    suffix = f"test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    first = SingleInstance(tmp_path, name_suffix=suffix)
    assert first.notify_existing() is False
    activated = threading.Event()
    first.listen(activated.set)
    try:
        assert SingleInstance(tmp_path, name_suffix=suffix).notify_existing() is True
        assert activated.wait(5)
    finally:
        first.close()


def test_drop_queue_waits_for_paths() -> None:
    from atfi_app.native.platform import _DropQueue

    q = _DropQueue()
    threading.Timer(0.1, lambda: q.push(["C:/a.pdf", "C:/b.pdf"])).start()
    assert q.take(2, timeout=2) == ["C:/a.pdf", "C:/b.pdf"]
    assert q.take(1, timeout=0.05) == []


def test_is_portable_uses_uninstaller_presence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from atfi_app import paths

    monkeypatch.setattr(paths, "install_dir", lambda: tmp_path)

    monkeypatch.setattr(paths, "IS_FROZEN", False)
    assert paths.is_portable() is False

    monkeypatch.setattr(paths, "IS_FROZEN", True)
    assert paths.is_portable() is True

    (tmp_path / "unins000.exe").write_bytes(b"")
    assert paths.is_portable() is False


def test_fetch_exclusion_list_uses_etag_304(host_client) -> None:
    _, services = host_client

    state = {"etag": '"v1"', "body": b"nature.com\nOECD\tOther\n", "hits": 0, "inm": []}

    class EtagHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            state["hits"] += 1
            inm = self.headers.get("If-None-Match")
            state["inm"].append(inm)
            if inm == state["etag"]:
                self.send_response(304)
                self.send_header("ETag", state["etag"])
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("ETag", state["etag"])
            self.send_header("Content-Length", str(len(state["body"])))
            self.end_headers()
            self.wfile.write(state["body"])

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EtagHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/sheet.tsv"

    try:
        # 1. Cold fetch downloads from server and saves cache + metadata
        r1 = services.fetch_exclusion_list(url)
        assert r1["text"] == "nature.com\nOECD\tOther\n"
        assert r1["fromCache"] is False
        assert r1["lastUpdated"]
        assert state["hits"] == 1

        # 2. Subsequent check sends If-None-Match and honors 304 Not Modified
        r2 = services.fetch_exclusion_list(url)
        assert r2["text"] == r1["text"]
        assert r2["fromCache"] is False
        assert r2["notModified"] is True
        assert state["hits"] == 2
        assert state["inm"][-1] == '"v1"'

        # 3. When server content changes, next check immediately downloads the new text
        state["etag"] = '"v2"'
        state["body"] = b"nature.com\nscience.org\n"
        r3 = services.fetch_exclusion_list(url)
        assert r3["text"] == "nature.com\nscience.org\n"
        assert r3["fromCache"] is False
        assert state["hits"] == 3
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_fetch_text_conditional_closes_304_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.error import HTTPError

    from atfi_app import net

    closed = False

    class _TrackingHTTPError(HTTPError):
        def close(self) -> None:
            nonlocal closed
            closed = True

    def _raise_304(*args: Any, **kwargs: Any):
        raise _TrackingHTTPError(
            "https://example.com/sheet.tsv",
            304,
            "Not Modified",
            {"ETag": '"v9"'},  # type: ignore[arg-type]
            None,
        )

    monkeypatch.setattr(net, "open_url", _raise_304)
    text, etag, lm = net.fetch_text_conditional("https://example.com/sheet.tsv", etag='"v8"')
    assert text is None
    assert etag == '"v9"'
    assert lm is None
    assert closed is True


def test_host_services_exclusion_model_status_and_retry(tmp_path: Path) -> None:
    from atfi_app.host_api import HostServices
    from atfi_app.platform_base import DevBrowserPlatform
    from atfi_app.session_store import SessionStore
    from atfi_app.updater import Updater

    class _FakeModel:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self.retried = 0

        def status(self) -> dict[str, Any]:
            return dict(self._state)

        def retry(self) -> None:
            self.retried += 1

    ner = _FakeModel({"state": "ready"})
    excl = _FakeModel({"state": "downloading", "percent": 42.0})
    services = HostServices(
        DevBrowserPlatform(),
        session=SessionStore(tmp_path / "session.json"),
        updater=Updater(RecordingEvents(), tmp_path / "updates", enabled=False),  # type: ignore[arg-type]
        model=ner,  # type: ignore[arg-type]
        exclusion_model=excl,  # type: ignore[arg-type]
    )
    assert services.dispatch("getExclusionModelStatus", []) == {"state": "downloading", "percent": 42.0}
    services.dispatch("retryModelDownload", [])
    assert ner.retried == 1
    assert excl.retried == 1


def test_backend_host_defers_and_triggers_model_preload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import main as backend_main
    from atfi_app.backend_host import BackendHost, prepare_backend_import

    called = threading.Event()

    async def _fake_preload() -> None:
        called.set()

    monkeypatch.setattr(backend_main, "preload_models", _fake_preload)

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    prepare_backend_import(ROOT / "backend", output_dir=tmp_path / "out", model_dir=None)
    host = BackendHost(
        frontend_dir=dist,
        boot_info=lambda: {"port": host.port, "token": host.token},
        extra_routers=[],
        defer_model_preload=True,
    )
    host.start()
    host.wait_started(timeout=30)
    try:
        # Must not preload until explicitly triggered.
        assert not called.wait(0.15)
        host.trigger_model_preload()
        assert called.wait(5.0)
    finally:
        host.stop()


def test_backend_host_startup_failure_notifies_callback(tmp_path: Path) -> None:
    from atfi_app.backend_host import BackendHost, prepare_backend_import

    prepare_backend_import(ROOT / "backend", output_dir=tmp_path / "out", model_dir=None)
    failed = threading.Event()
    errors: list[BaseException] = []

    def bad_factory():
        raise RuntimeError("boom during router build")

    def on_fail(exc: BaseException) -> None:
        errors.append(exc)
        failed.set()

    host = BackendHost(
        frontend_dir=None,
        boot_info=lambda: {},
        extra_routers_factory=bad_factory,
        on_startup_failed=on_fail,
    )
    host.start()
    try:
        assert failed.wait(10.0)
        assert errors and "boom during router build" in str(errors[0])
        with pytest.raises(RuntimeError, match="boom during router build"):
            host.wait_started(timeout=5.0)
    finally:
        host.stop()


def test_bind_loopback_socket_prefers_stable_port_with_fallback() -> None:
    from atfi_app.backend_host import bind_loopback_socket

    # Pick a free port to act as our preferred port so the test never collides
    # with any running app instance.
    probe = bind_loopback_socket(0)
    preferred = probe.getsockname()[1]
    probe.close()

    first = bind_loopback_socket(0, preferred_port=preferred)
    try:
        assert first.getsockname()[1] == preferred
        # When preferred is occupied, must transparently fall back to another port.
        second = bind_loopback_socket(0, preferred_port=preferred)
        try:
            assert second.getsockname()[1] != preferred
            assert second.getsockname()[1] > 0
        finally:
            second.close()
    finally:
        first.close()


def test_static_assets_carry_immutable_cache_headers(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from main import create_app

    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    (dist / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (assets / "index-abc123.js").write_text("console.log(1);", encoding="utf-8")

    app = create_app(token="t", frontend_dir=dist, boot_info=lambda: {"token": "t"})
    with TestClient(app, base_url="http://127.0.0.1:47821") as client:
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert r_index.headers.get("cache-control") == "no-store"

        r_asset = client.get("/assets/index-abc123.js")
        assert r_asset.status_code == 200
        assert "immutable" in (r_asset.headers.get("cache-control") or "")

        r_fav = client.get("/favicon.ico")
        assert r_fav.status_code == 200
        assert "max-age=" in (r_fav.headers.get("cache-control") or "")


def test_guest_view_emit_find_uses_one_based_active_match_index(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import types

    stub_modules = {
        "Microsoft": types.ModuleType("Microsoft"),
        "Microsoft.Web": types.ModuleType("Microsoft.Web"),
        "Microsoft.Web.WebView2": types.ModuleType("Microsoft.Web.WebView2"),
        "Microsoft.Web.WebView2.Core": types.ModuleType("Microsoft.Web.WebView2.Core"),
        "Microsoft.Web.WebView2.WinForms": types.ModuleType("Microsoft.Web.WebView2.WinForms"),
        "System": types.ModuleType("System"),
        "System.Drawing": types.ModuleType("System.Drawing"),
        "System.Reflection": types.ModuleType("System.Reflection"),
        "System.Windows": types.ModuleType("System.Windows"),
        "System.Windows.Forms": types.ModuleType("System.Windows.Forms"),
    }
    for name in (
        "CoreWebView2KeyEventKind",
        "CoreWebView2MoveFocusReason",
        "CoreWebView2WebErrorStatus",
        "CoreWebView2WebResourceContext",
    ):
        setattr(stub_modules["Microsoft.Web.WebView2.Core"], name, object())
    setattr(stub_modules["Microsoft.Web.WebView2.WinForms"], "WebView2", object())
    setattr(stub_modules["System"], "Action", object())
    for name in ("Point", "Rectangle", "Region", "Size"):
        setattr(stub_modules["System.Drawing"], name, object())
    setattr(stub_modules["System.Reflection"], "BindingFlags", object())
    setattr(stub_modules["System.Windows.Forms"], "Timer", object())

    for mod_name, mod in stub_modules.items():
        monkeypatch.setitem(sys.modules, mod_name, mod)
    monkeypatch.delitem(sys.modules, "atfi_app.native.guest_view", raising=False)
    monkeypatch.delitem(sys.modules, "atfi_app.native.ui_thread", raising=False)

    guest_view = importlib.import_module("atfi_app.native.guest_view")
    try:
        assert guest_view._normalize_find_counts(1, 1) == (1, 1)  # noqa: SLF001
        assert guest_view._normalize_find_counts(3, 1) == (3, 1)  # noqa: SLF001
        assert guest_view._normalize_find_counts(3, 3) == (3, 3)  # noqa: SLF001
        assert guest_view._normalize_find_counts(0, 0) == (0, 0)  # noqa: SLF001
        assert guest_view._normalize_find_counts(0, -1) == (0, 0)  # noqa: SLF001
        assert guest_view._normalize_find_counts(1, 3) == (1, 1)  # noqa: SLF001
        assert guest_view._normalize_find_counts(3, -1) == (3, 0)  # noqa: SLF001

        # Exercise GuestView._emit_find end-to-end without instantiating WinForms controls.
        view = object.__new__(guest_view.GuestView)
        events = RecordingEvents()
        view.id = "v1"
        view.closed = False
        view._find_request_id = 7  # noqa: SLF001
        view.manager = types.SimpleNamespace(events=events)
        view.ctrl = types.SimpleNamespace(ZoomFactor=1.0)
        find = types.SimpleNamespace(MatchCount=1, ActiveMatchIndex=1)
        view.core = types.SimpleNamespace(
            Find=find,
            Source="https://www.google.com/search?q=test",
            CanGoBack=False,
            CanGoForward=False,
        )

        view._emit_find()  # noqa: SLF001
        assert events.items[-1][0] == "webview"
        assert events.items[-1][1]["type"] == "found-in-page"
        assert events.items[-1][1]["result"] == {
            "requestId": 7,
            "matches": 1,
            "activeMatchOrdinal": 1,
            "finalUpdate": True,
        }

        find.MatchCount = 0
        find.ActiveMatchIndex = 0
        view._emit_find()  # noqa: SLF001
        assert events.items[-1][1]["result"]["matches"] == 0
        assert events.items[-1][1]["result"]["activeMatchOrdinal"] == 0
    finally:
        sys.modules.pop("atfi_app.native.guest_view", None)
        sys.modules.pop("atfi_app.native.ui_thread", None)


def test_guest_view_skips_redundant_initial_about_blank_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import threading
    import types

    stub_modules = {
        "Microsoft": types.ModuleType("Microsoft"),
        "Microsoft.Web": types.ModuleType("Microsoft.Web"),
        "Microsoft.Web.WebView2": types.ModuleType("Microsoft.Web.WebView2"),
        "Microsoft.Web.WebView2.Core": types.ModuleType("Microsoft.Web.WebView2.Core"),
        "Microsoft.Web.WebView2.WinForms": types.ModuleType("Microsoft.Web.WebView2.WinForms"),
        "System": types.ModuleType("System"),
        "System.Drawing": types.ModuleType("System.Drawing"),
        "System.Reflection": types.ModuleType("System.Reflection"),
        "System.Windows": types.ModuleType("System.Windows"),
        "System.Windows.Forms": types.ModuleType("System.Windows.Forms"),
    }
    for name in (
        "CoreWebView2KeyEventKind",
        "CoreWebView2MoveFocusReason",
        "CoreWebView2WebErrorStatus",
        "CoreWebView2WebResourceContext",
    ):
        setattr(stub_modules["Microsoft.Web.WebView2.Core"], name, object())
    setattr(stub_modules["Microsoft.Web.WebView2.WinForms"], "WebView2", object())
    setattr(stub_modules["System"], "Action", object())
    for name in ("Point", "Rectangle", "Region", "Size"):
        setattr(stub_modules["System.Drawing"], name, object())
    setattr(stub_modules["System.Reflection"], "BindingFlags", object())
    setattr(stub_modules["System.Windows.Forms"], "Timer", object())

    for mod_name, mod in stub_modules.items():
        monkeypatch.setitem(sys.modules, mod_name, mod)
    monkeypatch.delitem(sys.modules, "atfi_app.native.guest_view", raising=False)
    monkeypatch.delitem(sys.modules, "atfi_app.native.ui_thread", raising=False)

    guest_view = importlib.import_module("atfi_app.native.guest_view")
    try:

        class _Event:
            def __iadd__(self, _handler: object) -> "_Event":
                return self

        def _make_view(initial_src: str, current_src: str = "about:blank"):
            navigated: list[tuple[str, bool]] = []
            view = object.__new__(guest_view.GuestView)
            view.id = "v1"
            view.closed = False
            view.failed = None
            view.profile = None
            view._initial_src = initial_src  # noqa: SLF001
            view.ready = threading.Event()
            view.manager = types.SimpleNamespace(events=RecordingEvents())

            core = types.SimpleNamespace(
                Source=current_src,
                Settings=types.SimpleNamespace(),
                ContentLoading=_Event(),
                NavigationStarting=_Event(),
                NavigationCompleted=_Event(),
                DOMContentLoaded=_Event(),
                SourceChanged=_Event(),
                HistoryChanged=_Event(),
                NewWindowRequested=_Event(),
                Find=types.SimpleNamespace(
                    MatchCountChanged=_Event(),
                    ActiveMatchIndexChanged=_Event(),
                ),
                AddScriptToExecuteOnDocumentCreatedAsync=lambda _s: None,
                Navigate=lambda url: navigated.append((url, view.ready.is_set())),
            )
            view.ctrl = types.SimpleNamespace(
                CoreWebView2=core,
                ZoomFactorChanged=_Event(),
                GetType=lambda: types.SimpleNamespace(GetField=lambda *_a: None),
            )
            return view, navigated

        # Already on about:blank: must not issue a redundant Navigate("about:blank").
        blank_view, blank_navs = _make_view("about:blank", current_src="about:blank")
        blank_view._on_initialized(None, types.SimpleNamespace(IsSuccess=True))  # noqa: SLF001
        assert blank_view.ready.is_set()
        assert blank_navs == []

        # Non-blank URL: must navigate BEFORE signaling ready.
        url_view, url_navs = _make_view("https://scholar.google.com/", current_src="about:blank")
        url_view._on_initialized(None, types.SimpleNamespace(IsSuccess=True))  # noqa: SLF001
        assert url_view.ready.is_set()
        assert url_navs == [("https://scholar.google.com/", False)]
    finally:
        sys.modules.pop("atfi_app.native.guest_view", None)
        sys.modules.pop("atfi_app.native.ui_thread", None)


def test_secret_redacting_filter_masks_ws_token() -> None:
    import logging

    from atfi_app.logging_setup import _SecretRedactingFilter

    f = _SecretRedactingFilter()
    rec = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "WebSocket %s" [accepted]',
        args=("127.0.0.1:64871", "/api/ws?token=super_secret_token_123"),
        exc_info=None,
    )
    assert f.filter(rec) is True
    assert "super_secret_token_123" not in rec.getMessage()
    assert "token=***" in rec.getMessage()


def test_backend_host_stops_quickly_during_blocking_host_rpc(tmp_path: Path) -> None:
    import urllib.request

    from atfi_app.backend_host import BackendHost, prepare_backend_import
    from atfi_app.host_api import HostServices, build_router
    from atfi_app.platform_base import DevBrowserPlatform
    from atfi_app.session_store import SessionStore
    from atfi_app.updater import Updater

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    prepare_backend_import(ROOT / "backend", output_dir=tmp_path / "out", model_dir=None)

    entered = threading.Event()
    release = threading.Event()

    class _SlowServices(HostServices):
        def slow_block(self) -> str:
            entered.set()
            release.wait(10.0)
            return "done"

    def _build_routers():
        from atfi_app.model_manager import ModelManager

        events = RecordingEvents()
        services = _SlowServices(
            DevBrowserPlatform(),
            session=SessionStore(tmp_path / "session.json"),
            updater=Updater(events, tmp_path / "updates", enabled=False),
            model=ModelManager(events, tmp_path / "models"),
        )
        services._methods["slowBlock"] = services.slow_block  # noqa: SLF001
        return [build_router(services)]

    host = BackendHost(
        frontend_dir=dist,
        boot_info=lambda: {"port": host.port, "token": host.token},
        extra_routers_factory=_build_routers,
    )
    host.start()
    host.wait_started(timeout=30)

    def _call_rpc() -> None:
        req = urllib.request.Request(
            host.url + "__host/rpc/slowBlock",
            data=b'{"args": []}',
            headers={"Content-Type": "application/json", "X-Atfi-Token": host.token},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)  # noqa: S310
        except Exception:  # noqa: BLE001
            pass

    caller = threading.Thread(target=_call_rpc, daemon=True)
    caller.start()
    try:
        assert entered.wait(5.0), "RPC never reached handler"
        t0 = time.monotonic()
        host.stop(timeout=10.0)
        elapsed = time.monotonic() - t0
        # Must unwind immediately on shutdown instead of waiting for uvicorn's 5 s timeout.
        assert elapsed < 3.0, f"BackendHost.stop() stalled for {elapsed:.2f}s during blocking RPC"
    finally:
        release.set()
        caller.join(timeout=2.0)


def test_bring_form_to_front_preserves_maximized_state() -> None:
    import types

    from atfi_app.native.platform import _SW_RESTORE, _bring_form_to_front

    winforms = types.SimpleNamespace(
        FormWindowState=types.SimpleNamespace(Normal=0, Minimized=1, Maximized=2),
    )

    class _Handle:
        def __init__(self, value: int) -> None:
            self._value = value

        def ToInt64(self) -> int:  # noqa: N802
            return self._value

    class _FakeForm:
        def __init__(self, *, state: int, visible: bool = True) -> None:
            self.Handle = _Handle(0x1234)
            self._state = state
            self.state_assignments: list[int] = []
            self.Visible = visible
            self.shown = 0
            self.activated = 0

        @property
        def WindowState(self) -> int:  # noqa: N802
            return self._state

        @WindowState.setter
        def WindowState(self, value: int) -> None:  # noqa: N802
            self.state_assignments.append(value)
            self._state = value

        def Show(self) -> None:  # noqa: N802
            self.shown += 1
            self.Visible = True

        def Activate(self) -> None:  # noqa: N802
            self.activated += 1

    class _FakeUser32:
        def __init__(self, *, iconic: bool) -> None:
            self.iconic = iconic
            self.show_window_calls: list[tuple[int | None, int]] = []
            self.foreground_calls: list[int | None] = []

        def IsIconic(self, hwnd: Any) -> int:  # noqa: N802
            return 1 if self.iconic else 0

        def ShowWindow(self, hwnd: Any, cmd: int) -> int:  # noqa: N802
            self.show_window_calls.append((hwnd.value, cmd))
            return 1

        def SetForegroundWindow(self, hwnd: Any) -> int:  # noqa: N802
            self.foreground_calls.append(hwnd.value)
            return 1

    # 1. Minimized window (e.g. minimized from maximized) must be restored via
    #    Win32 SW_RESTORE without overwriting WindowState = Normal.
    form_min = _FakeForm(state=winforms.FormWindowState.Minimized)
    u32_min = _FakeUser32(iconic=True)
    _bring_form_to_front(form_min, winforms=winforms, user32=u32_min)
    assert u32_min.show_window_calls == [(0x1234, _SW_RESTORE)]
    assert form_min.state_assignments == []
    assert form_min.shown == 0
    assert u32_min.foreground_calls == [0x1234]
    assert form_min.activated == 1

    # 2. Already visible maximized window must NOT be passed SW_RESTORE (which
    #    would un-maximize it) and must not have WindowState or Show() poked.
    form_max = _FakeForm(state=winforms.FormWindowState.Maximized)
    u32_max = _FakeUser32(iconic=False)
    _bring_form_to_front(form_max, winforms=winforms, user32=u32_max)
    assert u32_max.show_window_calls == []
    assert form_max.state_assignments == []
    assert form_max.shown == 0
    assert u32_max.foreground_calls == [0x1234]
    assert form_max.activated == 1

    # 3. Hidden window is shown without touching WindowState.
    form_hidden = _FakeForm(state=winforms.FormWindowState.Maximized, visible=False)
    u32_hidden = _FakeUser32(iconic=False)
    _bring_form_to_front(form_hidden, winforms=winforms, user32=u32_hidden)
    assert u32_hidden.show_window_calls == []
    assert form_hidden.state_assignments == []
    assert form_hidden.shown == 1
    assert u32_hidden.foreground_calls == [0x1234]
    assert form_hidden.activated == 1
