"""Pixel checks on the OSD diagnostic PNG without a camera or a video decoder."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest
from fastapi import HTTPException

from app.api.routes import osd_debug
from app.hardware.ffmpeg import Crop


def _frame(monkeypatch, frame, crop, templates=None):
    read = AsyncMock(return_value=(None, frame, crop, SimpleNamespace(templates=templates), None))
    monkeypatch.setattr(osd_debug, "_read", read)
    return read


async def _image():
    response = await osd_debug.osd_debug_image(1, None, t=2.5)
    assert response.status_code == 200
    assert response.media_type == "image/png"
    assert response.headers["cache-control"] == "private, max-age=60"
    assert response.body.startswith(b"\x89PNG\r\n\x1a\n")
    return cv2.imdecode(np.frombuffer(response.body, np.uint8), cv2.IMREAD_COLOR)


def _assert_caption(image, top, label, colour):
    expected = np.full((34, image.shape[1], 3), (20, 16, 16), np.uint8)
    cv2.putText(expected, label, (6, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.48, colour, 1, cv2.LINE_AA)
    np.testing.assert_array_equal(image[top : top + 34], expected)


async def test_colour_preview_keeps_bgr_and_reports_the_actual_decoder_strip(monkeypatch):
    frame = np.full((100, 640, 3), (39, 97, 173), np.uint8)
    frame[74:88, 10:30, 0] = 255
    original = frame.copy()
    templates = object()
    read = _frame(monkeypatch, frame, Crop(x=0, y=70, width=640, height=20), templates)

    def decode(strip, loaded):
        assert loaded is templates
        np.testing.assert_array_equal(strip, original[70:90, :, 0])
        return strip > 100, "12:34:56", 0.876

    monkeypatch.setattr(osd_debug, "decode_strip", decode)
    image = await _image()
    read.assert_awaited_once_with(1, None, 2.5)
    np.testing.assert_array_equal(frame, original)
    assert image.shape == (100 + 20 + 20 + 4 * 44, 640, 3)
    assert tuple(image[34 + 2, 24]) == (39, 97, 173)
    assert tuple(image[34 + 70, 24]) == (64, 64, 255)
    assert tuple(image[34 + 69, 24]) == (39, 97, 173)
    assert tuple(image[34 + 79, 60]) == (39, 97, 173)
    expected = np.repeat(original[70:90, :, :1], 3, axis=2)
    np.testing.assert_array_equal(image[178:198], expected)
    np.testing.assert_array_equal(image[242:262], np.where(expected > 100, 255, 0))
    _assert_caption(image, 0, "frame: the red box is the region being read", (180, 160, 150))
    _assert_caption(image, 144, "cropped strip, as decoded", (180, 160, 150))
    _assert_caption(
        image, 208, "after thresholding: what the classifier actually sees", (180, 160, 150)
    )
    _assert_caption(image, 272, "decoded: 12:34:56    confidence 0.88", (170, 255, 150))


async def test_grayscale_custom_region_scales_only_the_preview(monkeypatch):
    frame = np.full((160, 1280), 37, dtype=np.uint8)
    frame[90:110, 301:319] = 250
    crop = Crop(x=240, y=80, width=640, height=40)
    _frame(monkeypatch, frame, crop)
    image = await _image()
    assert image.shape == (80 + 40 + 40 + 4 * 44, 640, 3)
    assert tuple(image[34 + 40, 120]) == (64, 64, 255)
    assert tuple(image[34 + 40, 119]) == (37, 37, 37)
    assert tuple(image[34 + 59, 439]) == (64, 64, 255)
    assert tuple(image[34 + 1, 2]) == (37, 37, 37)
    strip = frame[80:120, 240:880]
    mask = osd_debug.binarise(strip)
    assert mask.any()
    np.testing.assert_array_equal(image[158:198], np.repeat(strip[:, :, None], 3, axis=2))
    np.testing.assert_array_equal(image[242:282], np.repeat(mask[:, :, None] * 255, 3, axis=2))
    _assert_caption(image, 292, "decoded: (nothing decoded)    confidence 0.00", (140, 140, 255))


@pytest.mark.parametrize("frame", [None, np.zeros((10, 10), np.uint8)])
async def test_missing_frame_or_out_of_bounds_region_returns_422(monkeypatch, frame):
    _frame(monkeypatch, frame, Crop(x=20, y=20, width=4, height=4))
    with pytest.raises(HTTPException) as error:
        await osd_debug.osd_debug_image(1, None, t=2.5)
    assert error.value.status_code == 422


@pytest.mark.parametrize("raises", [False, True])
async def test_png_encoding_failure_never_returns_a_broken_image(monkeypatch, raises):
    _frame(monkeypatch, np.zeros((50, 160), np.uint8), Crop(x=0, y=1, width=160, height=20))

    def fail(*args):
        if raises:
            raise cv2.error("internal encoder details")
        return False, None

    monkeypatch.setattr(cv2, "imencode", fail)
    with pytest.raises(HTTPException) as error:
        await osd_debug.osd_debug_image(1, None, t=2.5)
    assert error.value.status_code == 500
    assert "internal encoder details" not in error.value.detail
