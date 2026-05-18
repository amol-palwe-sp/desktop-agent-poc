"""Set-of-Marks: draw numbered red boxes over UIA element bounding rects.

The annotated screenshot is what Claude actually sees. Each interactable
element gets a colored box and a numeric tag in the corner — Claude only has
to pick the tag, not guess coordinates.
"""

from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont

from .types import Observation, UIAElement


# Repeating palette: cycling colors makes overlapping numbers distinguishable
# without us tracking element categories explicitly.
_PALETTE: tuple[tuple[int, int, int], ...] = (
    (220, 38, 38),    # red
    (37, 99, 235),    # blue
    (22, 163, 74),    # green
    (217, 119, 6),    # amber
    (147, 51, 234),   # purple
    (219, 39, 119),   # pink
    (8, 145, 178),    # cyan
    (101, 163, 13),   # lime
)


class Annotator:
    """Draw a Set-of-Marks overlay onto an observation's screenshot."""

    def __init__(self, *, max_screenshot_width: int) -> None:
        self.max_screenshot_width = max_screenshot_width
        self._font_cache: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

    def annotate(self, observation: Observation) -> Observation:
        """Return a new Observation with `annotated_png` populated."""
        img = Image.open(io.BytesIO(observation.screenshot_png)).convert("RGB")

        for element in observation.elements:
            color_idx = (element.index - 1) % len(_PALETTE)
            self._draw_element_marker(img, element, _PALETTE[color_idx])

        # Resize the annotated copy to cap tokens / latency sent to Bedrock.
        # We never downsize the original — that one stays at full resolution
        # so executors hit the right physical coords.
        if img.width > self.max_screenshot_width:
            ratio = self.max_screenshot_width / img.width
            new_size = (self.max_screenshot_width, int(img.height * ratio))
            img = img.resize(new_size, Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False, compress_level=1)
        return Observation(
            screenshot_png=observation.screenshot_png,
            annotated_png=buf.getvalue(),
            elements=observation.elements,
            screen_width=observation.screen_width,
            screen_height=observation.screen_height,
        )

    # ── per-element drawing ──────────────────────────────────────────────────

    def _draw_element_marker(
        self,
        img: Image.Image,
        element: UIAElement,
        color: tuple[int, int, int],
    ) -> None:
        draw = ImageDraw.Draw(img, mode="RGBA")
        r = element.rect

        # Bounding box — opaque outline, no fill (don't obscure the underlying UI)
        draw.rectangle(
            [(r.left, r.top), (r.right - 1, r.bottom - 1)],
            outline=color + (255,),
            width=3,
        )

        # Number tag — solid pill in the top-left of the box, sized to the digits
        label = str(element.index)
        font_size = self._choose_font_size(r.width, r.height)
        font = self._load_font(font_size)

        text_bbox = draw.textbbox((0, 0), label, font=font)
        text_w = text_bbox[2] - text_bbox[0]
        text_h = text_bbox[3] - text_bbox[1]
        pad_x, pad_y = 4, 2
        tag_w = text_w + pad_x * 2
        tag_h = text_h + pad_y * 2

        # Anchor the tag just outside the top-left corner so it doesn't overlap
        # the element itself, but clamp it back into the screen if we're near
        # the top/left edge.
        tag_x = max(0, r.left)
        tag_y = max(0, r.top - tag_h) if r.top - tag_h >= 0 else r.top

        draw.rectangle(
            [(tag_x, tag_y), (tag_x + tag_w, tag_y + tag_h)],
            fill=color + (235,),
            outline=(255, 255, 255, 255),
            width=1,
        )
        draw.text(
            (tag_x + pad_x, tag_y + pad_y - text_bbox[1]),
            label,
            fill=(255, 255, 255, 255),
            font=font,
        )

    # ── font handling ────────────────────────────────────────────────────────

    def _choose_font_size(self, w: int, h: int) -> int:
        """Pick a tag font size proportional to the element's smaller side."""
        base = min(w, h) // 3
        return max(12, min(28, base))

    def _load_font(self, size: int):
        if size in self._font_cache:
            return self._font_cache[size]
        try:
            # Try common bundled fonts first — works on Windows and macOS
            font = ImageFont.truetype("arial.ttf", size)
        except OSError:
            try:
                font = ImageFont.truetype("DejaVuSans-Bold.ttf", size)
            except OSError:
                font = ImageFont.load_default()
        self._font_cache[size] = font
        return font
