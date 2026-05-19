"""OCR fallback for UIA elements with no Name.

A lot of WPF / custom-drawn controls (icon-only toolbar buttons, designer
buttons, "Help" pills with no a11y label) come out of UIA as
`Custom`/`Button` with `Name=""`. They are interactable — they have an
InvokePattern or ValuePattern — but the legend can't describe them, so
Claude has no way to pick them by index.

This helper runs OCR over each candidate's bounding rect and feeds the
recognized text back as the element's name (prefixed with `[OCR]` so the
agent loop can tell it's not a real UIA label).

Backend priority:
  1. Windows native WinRT OCR via `winsdk` / `winrt` — best quality, no
     extra binaries to install, but Windows 10+ only.
  2. `pytesseract` — cross-platform fallback. Requires the user to have
     installed Tesseract separately.
  3. No-op — the helper does nothing; observer keeps the element with an
     empty name.

The chosen backend is picked at first use and remembered for the life of
the process.
"""

from __future__ import annotations

import io
import threading
from typing import Optional

from PIL import Image

from . import logger
from .types import BoundingRect


# Crop padding around the element rect — gives OCR a few pixels of margin so
# the very edge of the label isn't clipped by sub-pixel rounding.
_CROP_PADDING = 4


class OCRHelper:
    """Thread-safe-ish OCR adapter. Lazily picks a backend on first call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # _backend is one of: None (not tried), "winrt", "tesseract", "none" (no working backend)
        self._backend: Optional[str] = None
        self._winrt_engine = None
        self._tesseract = None

    def read_rect(self, screenshot: Image.Image, rect: BoundingRect) -> str:
        """OCR the given rect of the screenshot. Returns '' on any failure."""
        with self._lock:
            if self._backend is None:
                self._pick_backend()
            if self._backend == "none":
                return ""

        try:
            crop = self._crop(screenshot, rect)
        except Exception as exc:  # noqa: BLE001
            logger.debug("OCR crop failed: %s", exc)
            return ""

        if self._backend == "winrt":
            return self._read_winrt(crop)
        if self._backend == "tesseract":
            return self._read_tesseract(crop)
        return ""

    # ── backend selection ───────────────────────────────────────────────────

    def _pick_backend(self) -> None:
        # Try WinRT first — it ships with Windows and has near-zero startup cost.
        try:
            from winsdk.windows.media.ocr import OcrEngine  # type: ignore  # noqa: F401
            from winsdk.windows.globalization import Language  # type: ignore  # noqa: F401
            # Don't fully construct the engine yet — that's fast but can fail on
            # systems where the OCR language pack isn't installed.
            self._backend = "winrt"
            logger.info("OCR backend: WinRT (Windows.Media.Ocr)")
            return
        except Exception:  # noqa: BLE001
            pass

        try:
            import pytesseract  # type: ignore
            self._tesseract = pytesseract
            self._backend = "tesseract"
            logger.info("OCR backend: pytesseract")
            return
        except Exception:  # noqa: BLE001
            pass

        logger.debug("OCR: no backend available; OCR fallback disabled this run")
        self._backend = "none"

    # ── WinRT path ──────────────────────────────────────────────────────────

    def _read_winrt(self, crop: Image.Image) -> str:
        try:
            if self._winrt_engine is None:
                self._winrt_engine = _build_winrt_engine()
            if self._winrt_engine is None:
                return ""
            return _winrt_recognize(self._winrt_engine, crop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("WinRT OCR failed: %s", exc)
            return ""

    # ── Tesseract path ──────────────────────────────────────────────────────

    def _read_tesseract(self, crop: Image.Image) -> str:
        try:
            text = self._tesseract.image_to_string(crop, config="--psm 7")  # type: ignore[union-attr]
            return _clean_ocr_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Tesseract OCR failed: %s", exc)
            return ""

    # ── crop ────────────────────────────────────────────────────────────────

    @staticmethod
    def _crop(img: Image.Image, rect: BoundingRect) -> Image.Image:
        left = max(0, rect.left - _CROP_PADDING)
        top = max(0, rect.top - _CROP_PADDING)
        right = min(img.width, rect.right + _CROP_PADDING)
        bottom = min(img.height, rect.bottom + _CROP_PADDING)
        return img.crop((left, top, right, bottom))


# ── module-level WinRT helpers (kept out of class to keep type hints clean) ─


def _build_winrt_engine():
    """Construct a WinRT OcrEngine, preferring the user's preferred language.

    Returns None if no usable engine could be built.
    """
    try:
        from winsdk.windows.media.ocr import OcrEngine  # type: ignore
        from winsdk.windows.globalization import Language  # type: ignore
    except Exception:  # noqa: BLE001
        return None

    # `try_create_from_user_profile_languages` returns the best installed
    # engine for the current user; this is the recommended entry point.
    try:
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is not None:
            return engine
    except Exception:  # noqa: BLE001
        pass

    # Last resort — request en-US explicitly.
    try:
        return OcrEngine.try_create_from_language(Language("en-US"))
    except Exception:  # noqa: BLE001
        return None


def _winrt_recognize(engine, crop: Image.Image) -> str:
    """Run a WinRT OcrEngine over a PIL crop and return the recognized text.

    WinRT wants a SoftwareBitmap; we get there via an in-memory PNG roundtrip
    through `Windows.Graphics.Imaging.BitmapDecoder`. Slower than passing raw
    pixels, but each OCR call is already millisecond-scale, and this keeps
    us off pywintypes / direct COM marshalling.
    """
    try:
        from winsdk.windows.graphics.imaging import BitmapDecoder  # type: ignore
        from winsdk.windows.storage.streams import (  # type: ignore
            DataWriter, InMemoryRandomAccessStream,
        )
        import asyncio
    except Exception:  # noqa: BLE001
        return ""

    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    async def _recognize() -> str:
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(list(png_bytes))
        await writer.store_async()
        await writer.flush_async()
        writer.detach_stream()
        stream.seek(0)

        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
        return _clean_ocr_text(getattr(result, "text", "") or "")

    try:
        return asyncio.run(_recognize())
    except RuntimeError:
        # We're already inside an event loop (rare for the agent, but defend
        # against it anyway). Fall back to a new loop in a thread.
        import threading
        result_box: list[str] = [""]

        def _runner() -> None:
            try:
                result_box[0] = asyncio.run(_recognize())
            except Exception:  # noqa: BLE001
                pass

        th = threading.Thread(target=_runner, daemon=True)
        th.start()
        th.join(timeout=2.0)
        return result_box[0]


def _clean_ocr_text(text: str) -> str:
    """Tidy up OCR output for use as a UI label."""
    text = (text or "").strip()
    if not text:
        return ""
    # Collapse internal whitespace; OCR often emits newlines mid-button.
    text = " ".join(text.split())
    # Cap length so a misfire (full paragraph recognized) doesn't blow up the legend.
    if len(text) > 40:
        text = text[:37] + "..."
    return text
