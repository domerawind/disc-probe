"""WebUI backend, HTTP routes, and preview renderer tests for spatial-ladder colour."""
from __future__ import annotations

import base64
import http.client
import io
import json
import os
from pathlib import Path
from threading import Thread

import numpy as np
from PIL import Image
import pytest

from discprobe import editor_preview, ladder_model, ladder_solver, webui


def _make_rgba_layer(w: int = 32, h: int = 32, rgb=(210, 70, 50), alpha=255) -> dict:
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[..., 0] = rgb[0]
    arr[..., 1] = rgb[1]
    arr[..., 2] = rgb[2]
    arr[..., 3] = alpha
    return {
        "id": 1,
        "kind": "image",
        "visible": True,
        "x": 0.0,
        "y": 0.0,
        "width": 120.0,
        "height": 120.0,
        "rot": 0.0,
        "opacity": 1.0,
        "w": w,
        "h": h,
        "raster": {
            "width": w,
            "height": h,
            "rgba": base64.b64encode(arr.tobytes()).decode("ascii"),
        },
    }


def _make_ladder_doc(field_size: int = 80, viewing="eye") -> dict:
    return {
        "version": 2,
        "media": "dvd",
        "cell": 0.02,
        "annulus_mm": [24, 58],
        "layers": [_make_rgba_layer()],
        "assignments": [
            {
                "id": "a1",
                "layer": 1,
                "colour": {
                    "method": "spatial-ladder",
                    "viewing": viewing,
                    "stability": 0.5,
                    "field_size": field_size,
                },
            }
        ],
    }


def _sample_dcs_json() -> dict:
    return {
        "UMin": 0.0,
        "UStep": 0.1,
        "White": [0.95047, 1.0, 1.08883],
        "Exposure": 1.0,
        "OffResponse": [[0.01, 0.01, 0.01], [0.01, 0.01, 0.01]],
        "Slots": [
            {"PeriodT": 20.0, "Count": 3, "Gain": 1.0},
            {"PeriodT": 14.0, "Count": 4, "Gain": 1.0},
        ],
        "Carriers": [
            {"PeriodT": 20.0, "Response": [[0.4, 0.2, 0.1], [0.35, 0.18, 0.09]], "Bytes": "66" * 91},
            {"PeriodT": 17.0, "Response": [[0.2, 0.4, 0.15], [0.18, 0.35, 0.12]], "Bytes": "66" * 91},
            {"PeriodT": 14.0, "Response": [[0.1, 0.2, 0.5], [0.09, 0.18, 0.45]], "Bytes": "66" * 91},
        ],
    }


def test_ladder_model_info_and_synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    backend = webui.Backend(root=tmp_path, drive_provider=lambda: [])
    try:
        initial = backend.ladder_model_info()
        assert initial == {"loaded": False, "name": None, "path": None, "synthetic": False}

        info = backend.set_ladder_model({"synthetic": True})
        assert info["loaded"] is True
        assert info["carriers"] == 89
        assert info["slots"] == 30
        assert info["spatial"] is True
        assert info["synthetic"] is True
        assert Path(info["path"]).is_file()
        assert os.environ.get("DISCPROBE_LADDER_MODEL") == info["path"]
        assert backend.editor_renderer.ladder_model == info["path"]

        # Repeated calls hit the cache and return identical info
        assert backend.ladder_model_info() == info
    finally:
        backend.close()
        monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)


def test_ladder_model_upload_validation_and_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    backend = webui.Backend(root=tmp_path, drive_provider=lambda: [])
    try:
        # Reject invalid suffix
        with pytest.raises(webui.APIError) as exc_suffix:
            backend.set_ladder_model({
                "filename": "model.txt",
                "data_b64": base64.b64encode(b"{}").decode("ascii"),
            })
        assert exc_suffix.value.status == 400

        # Reject corrupt JSON payload and leave no temp file behind
        with pytest.raises(webui.APIError) as exc_corrupt:
            backend.set_ladder_model({
                "filename": "broken.json",
                "data_b64": base64.b64encode(b"{not-valid-json").decode("ascii"),
            })
        assert exc_corrupt.value.status == 400
        designs_dir = tmp_path / "designs"
        if designs_dir.exists():
            assert list(designs_dir.glob("ladder-*")) == []

        # Reject corrupt NPZ payload
        with pytest.raises(webui.APIError) as exc_npz:
            backend.set_ladder_model({
                "filename": "broken.npz",
                "data_b64": base64.b64encode(b"not-an-npz").decode("ascii"),
            })
        assert exc_npz.value.status == 400

        # Reject missing action fields
        with pytest.raises(webui.APIError) as exc_empty:
            backend.set_ladder_model({})
        assert exc_empty.value.status == 400

        # Valid DCS JSON upload
        raw_json = json.dumps(_sample_dcs_json()).encode("utf-8")
        uploaded = backend.set_ladder_model({
            "filename": "my-dcs.json",
            "data_b64": base64.b64encode(raw_json).decode("ascii"),
        })
        assert uploaded["loaded"] is True
        assert uploaded["carriers"] == 3
        assert uploaded["slots"] == 2
        assert uploaded["cycle_length"] == 7
        assert uploaded["spatial"] is True
        assert uploaded["synthetic"] is False
        assert Path(uploaded["path"]).is_file()

        # Clear active model
        cleared = backend.set_ladder_model({"clear": True})
        assert cleared == {"loaded": False, "name": None, "path": None, "synthetic": False}
        assert backend.editor_renderer.ladder_model is None
        assert "DISCPROBE_LADDER_MODEL" not in os.environ
    finally:
        backend.close()
        monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)


def test_compose_document_writes_ladder_npz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    backend = webui.Backend(root=tmp_path, drive_provider=lambda: [])
    try:
        backend.set_ladder_model({"synthetic": True})
        doc = _make_ladder_doc(field_size=80, viewing="eye")
        result = backend.compose_document(doc)
        assert "ladder_file" in result
        ladder_path = tmp_path / result["ladder_file"]
        assert ladder_path.is_file()
        assert ladder_path.name.endswith(".ladder.npz")
        bands, mask, meta = ladder_solver.load_field(ladder_path)
        assert bands.shape == (80, 80, 3)
        assert mask.shape == (80, 80)
        assert mask.any()
        assert meta["viewing"]["mode"] == "eye"
    finally:
        backend.close()
        monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)


def test_compose_document_refuses_a_ladder_colour_with_no_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A ladder colour on a hidden layer solves no field; the work must not fall back to a plain build."""
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    backend = webui.Backend(root=tmp_path, drive_provider=lambda: [])
    try:
        backend.set_ladder_model({"synthetic": True})
        doc = _make_ladder_doc(field_size=80, viewing="eye")
        doc["layers"][0]["visible"] = False
        with pytest.raises(webui.APIError, match="no ladder field was written"):
            backend.compose_document(doc)
        assert not list((tmp_path / "designs").glob("*.ladder.npz"))
    finally:
        backend.close()
        monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)


def test_ladder_http_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    backend = webui.Backend(root=tmp_path, drive_provider=lambda: [])
    with webui.Server(backend, port=0) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            conn.request("GET", "/api/ladder-model")
            res = conn.getresponse()
            assert res.status == 200
            assert json.loads(res.read())["loaded"] is False

            conn.request(
                "POST",
                "/api/ladder-model",
                json.dumps({"synthetic": True}),
                {"Content-Type": "application/json"},
            )
            res = conn.getresponse()
            body = json.loads(res.read())
            assert res.status == 200
            assert body["loaded"] is True
            assert body["carriers"] == 89

            conn.request("GET", "/api/ladder-model")
            res = conn.getresponse()
            assert res.status == 200
            assert json.loads(res.read()) == body

            conn.request(
                "POST",
                "/api/ladder-model",
                json.dumps({"clear": True}),
                {"Content-Type": "application/json"},
            )
            res = conn.getresponse()
            assert res.status == 200
            assert json.loads(res.read())["loaded"] is False
        finally:
            conn.close()
            server.shutdown()
            runner.join(timeout=5)
            monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)


def test_renderer_set_ladder_model_burn_and_lamp(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCPROBE_LADDER_MODEL", raising=False)
    doc = _make_ladder_doc(field_size=80, viewing="eye")
    renderer = editor_preview.Renderer(ladder_model=None)

    # Burn view without a loaded ladder model falls back cleanly to burn_map
    burn_fallback_png, meta_fb = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "burn"})
    assert meta_fb["cache_hit"] is False
    fb_arr = np.asarray(Image.open(io.BytesIO(burn_fallback_png)))
    assert fb_arr.shape == (240, 240, 3)

    # Set a synthetic model: caches clear and burn view composites the ladder picture
    model = ladder_model.synthetic_model(n_slots=30, n_carriers=89)
    renderer.set_ladder_model(model)
    assert renderer.ladder_model is model
    assert len(renderer.images) == 0
    assert len(renderer.ladder_fields) == 0

    burn_png, meta_burn = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "burn"})
    assert meta_burn["cache_hit"] is False
    burn_arr = np.asarray(Image.open(io.BytesIO(burn_png)))
    assert np.any(burn_arr != fb_arr), "burn view with ladder model must render ladder picture over burn_map"

    # Lamp view works and hits cache on repeat
    lamp_png1, meta_lamp1 = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "lamp"})
    assert meta_lamp1["cache_hit"] is False
    assert lamp_png1[:8] == b"\x89PNG\r\n\x1a\n"
    lamp_png2, meta_lamp2 = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "lamp"})
    assert meta_lamp2["cache_hit"] is True
    assert lamp_png2 == lamp_png1
