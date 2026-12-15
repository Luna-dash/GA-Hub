"""Tests for optional UI font pack manager and appearance routes."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routes.appearance import router as appearance_router
from server.services import font_service


def _woff2_bytes(tag: bytes = b"test") -> bytes:
    return b"wOF2" + b"\x00" * 16 + tag


def _make_client(tmp_path: Path, monkeypatch) -> TestClient:
    root = tmp_path / "fonts"
    monkeypatch.setattr(font_service, "default_font_manager", lambda: font_service.FontManager(root))
    app = FastAPI()
    app.include_router(appearance_router)
    return TestClient(app)


def test_font_catalog_defaults_and_preferences(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    r = client.get("/api/appearance/fonts")
    assert r.status_code == 200
    body = r.json()
    assert "active_pack" not in body
    assert "bold_style" not in body
    assert body["active_cjk_pack"] == "system"
    assert body["active_latin_pack"] == "system"
    assert body["active_mono_pack"] == "system"
    assert body["ui_font_pack"] == "system"
    assert body["body_weight"] == 400
    assert body["bold_weight"] == 600
    ids = [p["id"] for p in body["packs"]]
    assert ids == [
        "harmonyos-sans-sc",
        "noto-sans-sc",
        "misans",
        "noto-serif-sc",
        "lxgw-wenkai-screen",
        "inter",
        "geist",
        "plus-jakarta-sans",
        "ibm-plex-sans",
        "jetbrains-mono",
        "geist-mono",
        "fira-code",
    ]
    assert {p["id"] for p in body["packs"] if p["role"] == "cjk"} == {
        "harmonyos-sans-sc", "noto-sans-sc", "misans", "noto-serif-sc", "lxgw-wenkai-screen",
    }
    assert {p["id"] for p in body["packs"] if p["role"] == "latin"} == {
        "inter", "geist", "plus-jakarta-sans", "ibm-plex-sans",
    }
    assert {p["id"] for p in body["packs"] if p["role"] == "mono"} == {
        "jetbrains-mono", "geist-mono", "fira-code",
    }
    assert all(not p["installed"] for p in body["packs"])
    misans = next(p for p in body["packs"] if p["id"] == "misans")
    assert misans["variable"] is True
    assert misans["weight_range"] == "150 700"

    r3 = client.put(
        "/api/appearance/fonts/preferences",
        json={"body_weight": 435, "bold_weight": 625},
    )
    assert r3.status_code == 200
    assert r3.json()["body_weight"] == 435
    assert r3.json()["bold_weight"] == 625

    bad_weight = client.put("/api/appearance/fonts/preferences", json={"body_weight": 999})
    assert bad_weight.status_code == 422

    follow = client.put("/api/appearance/fonts/preferences", json={"ui_font_pack": "follow-chat"})
    assert follow.status_code == 200
    assert follow.json()["ui_font_pack"] == "follow-chat"

    uninstalled_ui = client.put("/api/appearance/fonts/preferences", json={"ui_font_pack": "harmonyos-sans-sc"})
    assert uninstalled_ui.status_code == 400


def test_legacy_preferences_migration_and_bold_style_ignored(tmp_path):
    mgr = font_service.FontManager(tmp_path / "fonts")
    mgr.root.mkdir(parents=True, exist_ok=True)

    mgr.prefs_path.write_text(
        json.dumps({"active_pack": "latin-only", "bold_style": "standard"}),
        encoding="utf-8",
    )
    migrated = mgr._prefs()
    assert migrated == {
        "active_cjk_pack": "system",
        "active_latin_pack": "inter",
        "active_mono_pack": "jetbrains-mono",
        "ui_font_pack": "system",
        "body_weight": 400,
        "bold_weight": 600,
    }

    cdir = mgr.packs_dir / "custom"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "custom.woff2").write_bytes(_woff2_bytes(b"custom"))
    font_service.atomic_json(cdir / "manifest.json", {
        "pack_id": "custom",
        "name": "custom",
        "role": "cjk",
        "mode": "enhanced",
        "faces": [{"family": "GA CJK Sans", "file": "custom.woff2", "weight": "100 900", "style": "normal", "format": "woff2"}],
    })
    mgr.prefs_path.write_text(
        json.dumps({"active_pack": "custom", "bold_style": "standard"}),
        encoding="utf-8",
    )
    state = mgr.state()
    assert "active_pack" not in state
    assert "bold_style" not in state
    assert state["active_cjk_pack"] == "custom"
    assert state["active_latin_pack"] == "system"
    assert state["bold_weight"] == 600

    gdir = mgr.packs_dir / "geist"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "geist.woff2").write_bytes(_woff2_bytes(b"geist"))
    font_service.atomic_json(gdir / "manifest.json", {
        "pack_id": "geist",
        "name": "geist",
        "role": "latin",
        "mode": "latin-enhanced",
        "faces": [{"family": "GA Latin Sans", "file": "geist.woff2", "weight": "100 900", "style": "normal", "format": "woff2"}],
    })
    mgr.prefs_path.write_text(json.dumps({"active_pack": "geist"}), encoding="utf-8")
    assert mgr.state()["active_latin_pack"] == "geist"


def test_catalog_sources_and_urls_integrity():
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    assert len(font_service.CATALOG) == 12
    for spec in font_service.CATALOG:
        assert spec.role in font_service.FONT_ROLES
        assert spec.summary
        assert spec.license
        assert spec.approx_bytes > 0
        src = spec.source
        if isinstance(src, font_service.DirectAssetsSource):
            assert src.assets
            for asset in src.assets:
                assert len(asset.urls) == 2
                assert all(u.startswith("https://") for u in asset.urls)
                assert sha_re.match(asset.sha256)
                assert asset.size > 0
        elif isinstance(src, font_service.TarballCssSource):
            assert len(src.urls) == 2 and all(u.startswith("https://") and u.endswith(".tgz") for u in src.urls)
            assert sha_re.match(src.sha256)
            assert len(src.preview_css_urls) == 2 and all(u.endswith(".css") for u in src.preview_css_urls)
            assert len(src.preview_bases) == 2 and all(u.endswith("/") for u in src.preview_bases)
        elif isinstance(src, font_service.RemoteCssSource):
            assert len(src.base_urls) == 2 and all(u.startswith("https://") for u in src.base_urls)
            assert src.css_variants
        else:
            raise AssertionError(f"Unknown source type for {spec.id}: {type(src)}")


def test_import_local_font_validates_and_serves_files(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)

    bad = client.post(
        "/api/appearance/fonts/import",
        files={"file": ("evil.woff2", b"NOTAFONT1234567890", "font/woff2")},
    )
    assert bad.status_code == 400

    bad_ext = client.post(
        "/api/appearance/fonts/import",
        files={"file": ("script.exe", _woff2_bytes(), "application/octet-stream")},
    )
    assert bad_ext.status_code == 400

    good_bytes = _woff2_bytes(b"mycustomfont")
    ok = client.post(
        "/api/appearance/fonts/import",
        files={"file": ("MySans.woff2", good_bytes, "font/woff2")},
    )
    assert ok.status_code == 200
    state = ok.json()
    assert state["active_cjk_pack"] == "custom"
    custom = next(p for p in state["packs"] if p["id"] == "custom")
    assert custom["installed"] and custom["active"]

    manifest = client.get("/api/appearance/fonts/packs/custom/manifest")
    assert manifest.status_code == 200
    faces = manifest.json()["faces"]
    assert len(faces) == 1
    fname = faces[0]["file"]

    served = client.get(f"/api/appearance/fonts/packs/custom/files/{fname}")
    assert served.status_code == 200
    assert served.content == good_bytes
    assert "immutable" in served.headers.get("cache-control", "")

    traversal = client.get("/api/appearance/fonts/packs/custom/files/..%2Fpreferences.json")
    assert traversal.status_code in (400, 404)

    # Switching back to system keeps custom installed, deleting custom restores system cleanly.
    sys_resp = client.post("/api/appearance/fonts/activate", json={"pack_id": "system"})
    assert sys_resp.status_code == 200
    assert sys_resp.json()["active_cjk_pack"] == "system"

    client.post("/api/appearance/fonts/activate", json={"pack_id": "custom"})
    ui_custom = client.put("/api/appearance/fonts/preferences", json={"ui_font_pack": "custom"})
    assert ui_custom.status_code == 200
    assert ui_custom.json()["ui_font_pack"] == "custom"
    deleted = client.delete("/api/appearance/fonts/custom")
    assert deleted.status_code == 200
    assert deleted.json()["active_cjk_pack"] == "system"
    assert deleted.json()["ui_font_pack"] == "system"
    assert all(p["id"] != "custom" for p in deleted.json()["packs"])


def test_activate_uninstalled_returns_404(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    r = client.post("/api/appearance/fonts/activate", json={"pack_id": "harmonyos-sans-sc"})
    assert r.status_code == 404


def test_latin_only_download_verifies_sha256_and_installs(tmp_path):
    inter_spec = font_service.CATALOG_BY_ID["inter"]
    assert isinstance(inter_spec.source, font_service.DirectAssetsSource)
    blobs_by_url: dict[str, bytes] = {}
    patched_assets: list[font_service.FontAsset] = []
    for asset in inter_spec.source.assets:
        blob = _woff2_bytes(asset.file.encode("ascii"))
        digest = hashlib.sha256(blob).hexdigest()
        patched = replace(asset, sha256=digest, size=len(blob))
        patched_assets.append(patched)
        for u in asset.urls:
            blobs_by_url[u] = blob

    class FakeResp:
        def __init__(self, content: bytes):
            self._content = content
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def raise_for_status(self):
            return None
        def iter_content(self, chunk_size=65536):
            yield self._content

    patched_spec = replace(inter_spec, source=font_service.DirectAssetsSource(assets=tuple(patched_assets)))
    with mock.patch.object(
        font_service.requests.Session,
        "get",
        side_effect=lambda _self, u, **kw: FakeResp(blobs_by_url[u]),
        autospec=True,
    ):
        stage = tmp_path / "stage"
        stage.mkdir()
        manifest = font_service._install_spec(patched_spec, stage, lambda _n: None)
        assert manifest["role"] == "latin"
        assert manifest["mode"] == "latin-enhanced"
        assert len(manifest["faces"]) == 2
        for asset in patched_assets:
            assert (stage / asset.file).is_file()


def test_independent_cjk_latin_mono_activation_slots(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    mgr = font_service.FontManager(tmp_path / "fonts")
    monkeypatch.setattr(font_service, "default_font_manager", lambda: mgr)

    for pid, family in [("noto-serif-sc", "GA CJK Sans"), ("geist", "GA Latin Sans"), ("fira-code", "GA Mono")]:
        pdir = mgr.packs_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        fname = f"{pid}.woff2"
        (pdir / fname).write_bytes(_woff2_bytes(pid.encode("ascii")))
        font_service.atomic_json(pdir / "manifest.json", {
            "pack_id": pid,
            "name": pid,
            "role": font_service.CATALOG_BY_ID[pid].role,
            "mode": font_service.CATALOG_BY_ID[pid].mode,
            "faces": [{"family": family, "file": fname, "weight": "100 900", "style": "normal", "format": "woff2"}],
        })

    client.post("/api/appearance/fonts/activate", json={"pack_id": "noto-serif-sc"})
    client.post("/api/appearance/fonts/activate", json={"pack_id": "geist"})
    s = client.post("/api/appearance/fonts/activate", json={"pack_id": "fira-code"}).json()
    assert s["active_cjk_pack"] == "noto-serif-sc"
    assert s["active_latin_pack"] == "geist"
    assert s["active_mono_pack"] == "fira-code"

    # Resetting only latin keeps cjk & mono active
    s2 = client.post("/api/appearance/fonts/activate", json={"pack_id": "system", "role": "latin"}).json()
    assert s2["active_cjk_pack"] == "noto-serif-sc"
    assert s2["active_latin_pack"] == "system"
    assert s2["active_mono_pack"] == "fira-code"

    # Resetting without role clears all slots cleanly
    s3 = client.post("/api/appearance/fonts/activate", json={"pack_id": "system"}).json()
    assert s3["active_cjk_pack"] == "system"
    assert s3["active_latin_pack"] == "system"
    assert s3["active_mono_pack"] == "system"


def test_download_all_installs_uninstalled_packs_without_changing_active_slots(tmp_path, monkeypatch):
    mgr = font_service.FontManager(tmp_path / "fonts")
    monkeypatch.setattr(font_service, "default_font_manager", lambda: mgr)
    app = FastAPI()
    app.include_router(appearance_router)
    client = TestClient(app)

    installed_calls: list[str] = []

    def fake_install(pack_id: str, stage: Path, on_chunk):
        installed_calls.append(pack_id)
        on_chunk(16)
        fname = f"{pack_id}.woff2"
        (stage / fname).write_bytes(_woff2_bytes(pack_id.encode("ascii")))
        spec = font_service.CATALOG_BY_ID[pack_id]
        return {
            "pack_id": pack_id,
            "name": spec.name,
            "role": spec.role,
            "mode": spec.mode,
            "faces": [{"family": "GA Mono", "file": fname, "weight": "400", "style": "normal", "format": "woff2"}],
        }

    monkeypatch.setattr(font_service, "_install_pack", fake_install)

    resp = client.post("/api/appearance/fonts/download-all", json={"role": "mono"})
    assert resp.status_code == 200

    deadline = time.monotonic() + 5
    task = None
    while time.monotonic() < deadline:
        task = mgr.download_status()
        if task and task.get("phase") in {"ready", "error"}:
            break
        time.sleep(0.05)

    assert task is not None and task["phase"] == "ready", task
    assert task["pack_id"] == "all"
    assert task["queue_total"] == 3
    assert set(installed_calls) == {"jetbrains-mono", "geist-mono", "fira-code"}

    state = client.get("/api/appearance/fonts").json()
    assert state["active_mono_pack"] == "system"
    mono_packs = [p for p in state["packs"] if p["role"] == "mono"]
    assert all(p["installed"] for p in mono_packs)


def test_concurrent_misans_chunks_serialize_progress_writes(tmp_path, monkeypatch):
    mgr = font_service.FontManager(tmp_path / "fonts")
    atomic_json = font_service.atomic_json
    in_write = threading.Lock()
    mid_download = threading.Event()
    all_workers_ready = threading.Barrier(6)
    done = threading.Event()
    totals = []

    def record_json(path, data):
        if path == mgr.task_path and mid_download.is_set():
            assert in_write.acquire(blocking=False), "overlapping progress writes"
            try:
                original = data["received_bytes"]
                time.sleep(0.03)
                assert data["received_bytes"] == original, "progress mutated mid-write"
                totals.append(original)
                return atomic_json(path, data)
            finally:
                in_write.release()
        result = atomic_json(path, data)
        if path == mgr.task_path and data.get("phase") in {"ready", "error"}:
            done.set()
        return result

    def install(pack_id, _stage, on_chunk):
        assert pack_id == "misans"

        def download(_):
            all_workers_ready.wait(timeout=3)
            on_chunk(8)

        mid_download.set()
        try:
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(download, range(6)))
            time.sleep(0.21)  # Allow a final in-progress snapshot after throttling.
            on_chunk(0)
        finally:
            mid_download.clear()
        return {"faces": []}

    monkeypatch.setattr(font_service, "atomic_json", record_json)
    monkeypatch.setattr(font_service, "_install_pack", install)
    mgr.start_download("misans")
    assert done.wait(5), mgr.download_status()
    task = mgr.download_status()
    assert task["phase"] == "ready", task
    assert totals[0] == 8
    assert totals[-1] == 48


def test_preview_manifest_and_preview_files_before_install(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    sample_slice = _woff2_bytes(b"serif-slice")
    css_payload = (
        b"@font-face{font-family:'Noto Serif SC';font-weight:100 900;"
        b"src:url(./files/noto-serif-sc-0-wght-normal.woff2) format('woff2');"
        b"unicode-range:U+4E00-4E10;}"
    )
    src = font_service.CATALOG_BY_ID["noto-serif-sc"].source
    assert isinstance(src, font_service.TarballCssSource)
    slice_urls = {
        u + "noto-serif-sc-0-wght-normal.woff2": sample_slice
        for u in src.preview_bases
    }
    css_urls = {u: css_payload for u in src.preview_css_urls}

    def fake_download(urls, **_kw):
        for u in urls:
            if u in css_urls:
                return css_urls[u]
            if u in slice_urls:
                return slice_urls[u]
        raise AssertionError(f"Unexpected preview URLs: {urls}")

    monkeypatch.setattr(font_service, "_download_bytes", fake_download)

    m_resp = client.get("/api/appearance/fonts/packs/noto-serif-sc/preview-manifest")
    assert m_resp.status_code == 200
    faces = m_resp.json()["faces"]
    assert any(f["file"] == "noto-serif-sc-0-wght-normal.woff2" and f["unicodeRange"] == "U+4E00-4E10" for f in faces)

    f_resp = client.get("/api/appearance/fonts/packs/noto-serif-sc/preview-files/noto-serif-sc-0-wght-normal.woff2")
    assert f_resp.status_code == 200
    assert f_resp.content == sample_slice

    # Reject unknown / unwhitelisted preview filenames and path traversal.
    assert client.get("/api/appearance/fonts/packs/noto-serif-sc/preview-files/unknown.woff2").status_code == 404
    assert client.get("/api/appearance/fonts/packs/noto-serif-sc/preview-files/..%2Fmanifest.json").status_code in (400, 404)
