"""Turn an SVG drawn by Claude into a print file, and catch layout mistakes.

    review(svg)     what is wrong with the drawing, the words in it, and a preview
    print_file(svg) a transparent PNG, PRINT_PIXELS on its longer side

An SVG is submitted content, so it is not trusted. Only plain drawing elements are
accepted, the renderer (resvg) runs no scripts and has no network access, and it
works in a separate process that is stopped if it takes too long.

Only the fonts in fonts/ can be used. All are under the SIL Open Font License,
which allows printing on products for sale. Fonts installed on the computer are
never used, because their licenses are unknown and other computers lack them.
"""
from __future__ import annotations

import base64
import copy
import functools
import io
import json
import math
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

from src.print_prep import MIN_CONTRAST, SHIRT_RGB, luminance

ROOT = Path(__file__).resolve().parent.parent
FONT_FILES = sorted((ROOT / "fonts").glob("*.ttf"))

PRINT_PIXELS = 4096
PRINT_WIDTH_IN = 9.6             # 80% of a 12 inch print area, as script 06 places it
MAX_PRINT_BYTES = 5_000_000      # Printify's advised limit for a direct upload
TIMEOUT_SECONDS = 90
MAX_ELEMENTS = 3000

_SVG = "http://www.w3.org/2000/svg"
_XLINK = "http://www.w3.org/1999/xlink"
_SHAPES = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon"}
_ALLOWED = _SHAPES | {"svg", "g", "defs", "text", "tspan", "textPath", "use", "clipPath", "mask",
                      "linearGradient", "radialGradient", "stop", "title", "desc"}

_CANVAS = 1000                   # pixels on the longer side when checking the layout
_MIN_FILL = 0.7                  # the art should span this much of the canvas one way
_MIN_TEXT_IN = 0.2               # shorter lettering than this is hard to read on a shirt

ET.register_namespace("", _SVG)
ET.register_namespace("xlink", _XLINK)


class BadDrawing(ValueError):
    """The drawing can't be used. The message says what to change."""


@dataclass
class Review:
    text: str = ""                                       # every word in the drawing
    problems: list[str] = field(default_factory=list)    # must be fixed
    warnings: list[str] = field(default_factory=list)    # a person should look
    readable_on: list[str] = field(default_factory=list)  # shirts where all text shows
    preview: bytes = b""                                 # PNG on white


# ── what callers use: each call runs in its own process ───────────────────────

def _worker(job: dict) -> bytes:
    try:
        done = subprocess.run([sys.executable, "-m", "src.drawing"], cwd=ROOT,
                              input=json.dumps(job).encode("ascii"), capture_output=True,
                              timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise BadDrawing("the drawing took too long to render; simplify it") from None
    if done.returncode == 2:
        raise BadDrawing(json.loads(done.stdout))
    if done.returncode:
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"the renderer stopped: {lines[-1] if lines else done.returncode}")
    return done.stdout


def review(svg: str, shirts: tuple[str, ...] | list[str] = ("White",)) -> Review:
    """Check a drawing. Raises BadDrawing when it can't be drawn at all."""
    found = json.loads(_worker({"do": "review", "svg": svg, "shirts": list(shirts)}))
    return Review(**{**found, "preview": base64.b64decode(found["preview"])})


def print_file(svg: str) -> bytes:
    return _worker({"do": "print", "svg": svg})


# ── fonts ─────────────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def fonts() -> dict[str, frozenset[int]]:
    """Font family → the characters it can draw."""
    from fontTools.ttLib import TTFont

    out = {}
    for path in FONT_FILES:
        with TTFont(path) as font:
            names = font["name"]
            family = names.getDebugName(16) or names.getDebugName(1)
            out[family] = frozenset(font.getBestCmap())
    return out


def rules() -> str:
    """What to tell whoever draws."""
    return (
        "Draw one SVG with a viewBox, for example '0 0 1000 1000'. The height may be up to "
        "1.25 times the width and the width up to 2.5 times the height. The canvas is printed "
        f"{PRINT_WIDTH_IN:g} inches wide on a white shirt, so fill it and keep all art inside it. "
        "Leave the background empty. Use flat, solid colors that show on white. "
        "Allowed: " + ", ".join(sorted(_ALLOWED - {"svg", "title", "desc"})) + ". "
        "No images, <style>, class, filters, transparency or hidden parts. "
        "Put lettering in <text>, never in paths, with one <text> per line, because the words "
        "are compared with the approved slogan. Leave space between text and shape edges. "
        "Fonts: " + ", ".join(sorted(fonts())) + ". "
        "Look at the preview after submitting, fix what is wrong and submit again."
    )


# ── reading the drawing ───────────────────────────────────────────────────────

def _tag(el) -> str:
    return el.tag.removeprefix(f"{{{_SVG}}}")


def _own(el, name: str) -> str | None:
    """A property set on the element itself; style="" wins over attributes."""
    for part in reversed((el.get("style") or "").split(";")):
        key, _, value = part.partition(":")
        if key.strip().lower() == name:
            return value.strip()
    return el.get(name)


def _words(el) -> str:
    return " ".join("".join(el.itertext()).split())


def _short(words: str) -> str:
    return f'"{words if len(words) <= 40 else words[:39] + "…"}"'


class _Drawing:
    def __init__(self, svg: str):
        if re.search(r"<!(doctype|entity)", svg, re.I):
            raise BadDrawing("remove the DOCTYPE")
        try:
            self.root = ET.fromstring(svg)
        except (ET.ParseError, ValueError) as e:
            raise BadDrawing(f"the SVG is not valid XML: {e}") from None
        self.parent = {child: el for el in self.root.iter() for child in el}
        self.ids = {el.get("id"): el for el in self.root.iter() if el.get("id")}
        self._check_elements()
        self.texts = [el for el in self.root.iter(f"{{{_SVG}}}text") if _words(el)]
        self._check_text()
        self.x, self.y, self.w, self.h = self._view()

    def _view(self) -> tuple[float, ...]:
        try:
            x, y, w, h = (float(n) for n in re.split(r"[\s,]+", self.root.get("viewBox", "").strip()))
        except ValueError:
            raise BadDrawing("give the svg a viewBox with four numbers") from None
        if not all(map(math.isfinite, (x, y, w, h))) or w <= 0 or h <= 0:
            raise BadDrawing("the viewBox needs a positive width and height")
        if h > 1.25 * w or w > 2.5 * h:
            raise BadDrawing("the canvas is too tall or too wide: the height may be up to 1.25 "
                             "times the width, and the width up to 2.5 times the height")
        return x, y, w, h

    def up(self, el):
        """The element, then everything around it."""
        while el is not None:
            yield el
            el = self.parent.get(el)

    def inherited(self, el, name: str) -> str | None:
        return next((v for e in self.up(el) if (v := _own(e, name)) is not None), None)

    def _check_elements(self) -> None:
        if self.root.tag != f"{{{_SVG}}}svg":
            raise BadDrawing(f'the outer element must be <svg xmlns="{_SVG}">')
        elements = list(self.root.iter())
        if len(elements) > MAX_ELEMENTS:
            raise BadDrawing(f"the drawing has {len(elements)} elements; the limit is {MAX_ELEMENTS}")
        for el in elements:
            name = _tag(el)
            if name not in _ALLOWED or (name == "svg" and el is not self.root):
                raise BadDrawing(f"<{name}> is not allowed")
            if el.get("class") is not None:
                raise BadDrawing("class is not allowed; put colors and fonts on the elements")
            for prop in ("display", "visibility", "font", "filter"):
                if _own(el, prop) is not None:
                    raise BadDrawing(f"{prop} is not allowed")
            href = el.get("href") or el.get(f"{{{_XLINK}}}href")
            if name in ("use", "textPath") or href:
                target = self.ids.get((href or "").strip().removeprefix("#"))
                if not (href or "").strip().startswith("#") or target is None:
                    raise BadDrawing(f"<{name}> must link to the id of a part of this drawing")
                # A chain of <use> can multiply into millions of shapes.
                if name == "use" and any(_tag(e) in ("use", "text") for e in target.iter()):
                    raise BadDrawing("<use> may only repeat shapes, not text or another <use>")

    def _check_text(self) -> None:
        for text in self.texts:
            name = _short(_words(text))
            for el in self.up(text):
                if _tag(el) in ("defs", "clipPath", "mask"):
                    raise BadDrawing(f"move the text {name} out of <{_tag(el)}>")
                if _own(el, "clip-path") is not None or _own(el, "mask") is not None:
                    raise BadDrawing(f"the text {name} may not be clipped or masked")
            for el in text.iter():
                if _tag(el) == "tspan" and (el.get("y") or el.get("dy") or el.get("x")):
                    raise BadDrawing(f"put each line of {name} in its own <text>")
                drawn = (el.text or "") + "".join(child.tail or "" for child in el)
                if not drawn.strip():
                    continue
                family = (self.inherited(el, "font-family") or "").split(",")[0].strip(" '\"")
                chars = fonts().get(family)
                if chars is None:
                    raise BadDrawing(f"the text {name} uses the font {family or '(none)'}. "
                                     f"Use one of: {', '.join(sorted(fonts()))}")
                if missing := sorted({c for c in drawn if not c.isspace() and ord(c) not in chars}):
                    raise BadDrawing(f"the font {family} can't draw {' '.join(missing)}")

    # ── drawing it ────────────────────────────────────────────────────────────

    def render(self, view=None, longest: int = _CANVAS, *, only=None, hide=()) -> bytes:
        """PNG of the drawing. `only` keeps one element, `hide` leaves some out."""
        x, y, w, h = view or (self.x, self.y, self.w, self.h)
        changed = {}
        if only is not None:
            changed[self.root] = "hidden"
            # Clips and masks stop working when their own shapes are hidden.
            changed.update({e: "visible" for e in self.root.iter() if _tag(e) in ("clipPath", "mask")})
            changed[only] = "visible"
        changed.update({e: "hidden" for e in hide})
        for el, value in changed.items():
            el.set("visibility", value)
        try:
            root = copy.copy(self.root)
            for name in ("x", "y", "preserveAspectRatio"):
                root.attrib.pop(name, None)
            root.set("viewBox", f"{x!r} {y!r} {w!r} {h!r}")
            root.set("width", repr(w))
            root.set("height", repr(h))
            return _rasterize(ET.tostring(root, encoding="unicode"), w, h, longest)
        finally:
            for el in changed:
                el.attrib.pop("visibility", None)

    def pixels(self, *args, **kwargs) -> np.ndarray:
        return _pixels(self.render(*args, **kwargs))

    def falls_off_its_curve(self, text) -> bool:
        """Letters that do not fit on a <textPath> are silently left out. Set the same
        words straight, and see if the curved version has less ink."""
        curves = [e for e in text if _tag(e) == "textPath"]
        if not curves:
            return False
        side = max(self.w, self.h)
        props = ("font-family", "font-size", "font-weight", "font-style", "letter-spacing",
                 "word-spacing", "stroke", "stroke-width", "text-anchor")
        for curve in curves:
            style = {p: v for p in props if (v := self.inherited(curve, p)) is not None}
            curved = ET.Element(f"{{{_SVG}}}text", {**style, "fill": "#000"})
            curved.append(copy.deepcopy(curve))
            curved[0].tail = None
            straight = copy.deepcopy(curved)
            line = straight[0]
            line.tag = f"{{{_SVG}}}tspan"
            line.attrib = {}   # its settings are on the <text> already
            straight.set("x", "0")
            straight.set("y", "0")
            straight.set("text-anchor", "start")
            href = curve.get("href") or curve.get(f"{{{_XLINK}}}href")
            path = copy.deepcopy(self.ids[href.strip().removeprefix("#")])
            views = ((curved, (self.x - 1.5 * side, self.y - 1.5 * side, 4 * side, 4 * side), 2000),
                     (straight, (-0.5 * side, -side / 2, 8 * side, side), 4000))
            ink = []
            for element, (x, y, w, h), longest in views:
                root = ET.Element(f"{{{_SVG}}}svg", {
                    "viewBox": f"{x!r} {y!r} {w!r} {h!r}", "width": repr(w), "height": repr(h)})
                ET.SubElement(root, f"{{{_SVG}}}defs").append(path)
                root.append(element)
                png = _rasterize(ET.tostring(root, encoding="unicode"), w, h, longest)
                ink.append(_pixels(png)[..., 3].astype(np.float64).sum())
            if ink[0] < 0.988 * ink[1]:
                return True
        return False


def _rasterize(svg: str, w: float, h: float, longest: int) -> bytes:
    import resvg_py

    scale = longest / max(w, h)
    try:
        return bytes(resvg_py.svg_to_bytes(
            svg_string=svg, width=max(1, round(w * scale)), height=max(1, round(h * scale)),
            skip_system_fonts=True, font_files=[str(f) for f in FONT_FILES]))
    except ValueError as e:
        raise BadDrawing(f"the drawing can't be rendered: {e}") from None


def _pixels(png: bytes) -> np.ndarray:
    return np.asarray(Image.open(io.BytesIO(png)).convert("RGBA"))


# ── layout checks ─────────────────────────────────────────────────────────────

def _on(rgba: np.ndarray, shirt) -> np.ndarray:
    a = rgba[..., 3:].astype(np.float64) / 255
    return rgba[..., :3] * a + np.asarray(shirt, np.float64) * (1 - a)


def _filter(mask: np.ndarray, kind) -> np.ndarray:
    return np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).filter(kind)) > 128


def _span(mask: np.ndarray) -> tuple[int, int]:
    """Width and height of what is drawn."""
    rows, cols = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    return (cols[-1] - cols[0] + 1, rows[-1] - rows[0] + 1) if len(rows) else (0, 0)


def _readable(mask: np.ndarray, art: np.ndarray) -> bool:
    """True when the outline of the letters stands out from what is around it."""
    light = Image.fromarray(luminance(art).astype(np.float32))
    high = np.asarray(light.filter(ImageFilter.MaxFilter(5)))
    low = np.asarray(light.filter(ImageFilter.MinFilter(5)))
    edge = mask & ~_filter(mask, ImageFilter.MinFilter(3))
    return ((high + 0.05) / (low + 0.05) >= MIN_CONTRAST)[edge].mean() >= 0.9


def _even(mask: np.ndarray, art: np.ndarray, allowed: float) -> bool:
    """True when one color lies behind the whole mask."""
    behind = art[mask]
    return (np.abs(behind - np.median(behind, axis=0)).max(axis=1) > 40).mean() <= allowed


def _review(svg: str, shirts: list[str]) -> Review:
    d = _Drawing(svg)
    out = Review(text=" ".join(_words(t) for t in d.texts), readable_on=list(shirts))
    full = d.pixels()
    preview = io.BytesIO()
    Image.fromarray(_on(full, (255, 255, 255)).round().astype(np.uint8)).save(preview, "PNG")
    out.preview = preview.getvalue()

    alpha = full[..., 3]
    inked = alpha > 25
    if not inked.any():
        out.problems.append("The drawing is empty.")
        return out
    if (alpha < 16).mean() < 0.01:
        out.problems.append("The drawing covers the whole canvas. Remove the background, or it "
                            "prints as a solid box.")
        return out

    # Around the canvas, at half its size on each side.
    side = max(d.w, d.h)
    wide = d.pixels((d.x - d.w / 2, d.y - d.h / 2, 2 * d.w, 2 * d.h), 2 * _CANVAS)[..., 3] > 25
    left, top = round(d.w / 2 / side * _CANVAS), round(d.h / 2 / side * _CANVAS)
    inside = np.zeros_like(wide)
    inside[max(0, top - 2):top + alpha.shape[0] + 2, max(0, left - 2):left + alpha.shape[1] + 2] = True
    if (wide & ~inside).any():
        out.problems.append("Part of the drawing is outside the canvas and would be cut off.")

    width, height = _span(inked)
    fill = max(width / alpha.shape[1], height / alpha.shape[0])
    if fill < _MIN_FILL:
        out.problems.append(f"The drawing fills only {fill:.0%} of the canvas, so it would print "
                            "small. Make it larger or the canvas smaller.")

    # Soft edges are one or two pixels wide, so anything left after shrinking is an area.
    see_through = _filter(inked & (alpha < 230), ImageFilter.MinFilter(5))
    if see_through.sum() > 0.002 * inked.sum():
        out.problems.append("Part of the drawing is see-through, which prints unevenly. "
                            "Use solid colors.")

    _review_text(d, full, shirts, out)
    size = len(d.render(longest=PRINT_PIXELS))
    if size > MAX_PRINT_BYTES:
        out.problems.append(f"The print file is {size / 1e6:.0f} MB; the limit is "
                            f"{MAX_PRINT_BYTES / 1e6:.0f} MB. Use flat colors and less detail.")
    return out


def _review_text(d: _Drawing, full: np.ndarray, shirts: list[str], out: Review) -> None:
    per_inch = full.shape[1] / PRINT_WIDTH_IN
    white = (255, 255, 255)
    behind = _on(d.pixels(hide=d.texts), white)
    lines = []   # [words, mask of each copy]: a shadow or outline repeats its text
    for text in d.texts:
        words = _words(text)
        mask = d.pixels(only=text)[..., 3] > 128
        if not mask.any():
            out.problems.append(f"The text {_short(words)} can't be seen in the drawing.")
            continue
        if d.falls_off_its_curve(text):
            out.problems.append(f"Not all of {_short(words)} fits on its curve, so letters are "
                                "missing. Use a longer curve or smaller text.")
        for other_words, copies in lines:
            shared = max((mask & c).sum() / min(mask.sum(), c.sum()) for c in copies)
            if words == other_words and shared > 0.2:
                copies.append(mask)
                break
            if shared > 0.01:
                out.problems.append(f"The texts {_short(other_words)} and {_short(words)} overlap.")
        else:
            lines.append((words, [mask]))

    hidden_on: dict[str, list[str]] = {}
    for words, copies in lines:
        # Only the part around the text matters, and it is much faster.
        rows = np.flatnonzero(np.any(copies, axis=(0, 2)))
        cols = np.flatnonzero(np.any(copies, axis=(0, 1)))
        near = (slice(max(0, rows[0] - 10), rows[-1] + 11), slice(max(0, cols[0] - 10), cols[-1] + 11))
        copies = [m[near] for m in copies]
        for shirt in shirts:
            rgb = SHIRT_RGB.get(shirt.strip().lower())
            if rgb and not any(_readable(m, _on(full[near], rgb)) for m in copies):
                hidden_on.setdefault(shirt, []).append(words)
        # The last copy is the one on top.
        mask = copies[-1]
        if not _even(mask, behind[near], 0.02):
            out.warnings.append(f"The text {_short(words)} runs across the edge of a shape.")
        elif not _even(_filter(mask, ImageFilter.MaxFilter(13)), behind[near], 0.005):
            out.warnings.append(f"The text {_short(words)} almost touches the edge of a shape.")
        tall = min(_span(mask)) / per_inch
        if tall < _MIN_TEXT_IN:
            out.warnings.append(f"The text {_short(words)} prints only {tall:.2f} inches tall.")
    out.readable_on = [s for s in shirts if s not in hidden_on]
    if shirts and not out.readable_on:
        shirt, words = next(iter(hidden_on.items()))
        out.problems.append(f"Hard to read on a {shirt.strip().lower()} shirt: "
                            f"{', '.join(map(_short, words))}. The text is covered, or its color is "
                            "too close to what is behind it.")


# ── the separate process ──────────────────────────────────────────────────────

def _main() -> int:
    job = json.loads(sys.stdin.buffer.read())
    try:
        if job["do"] == "print":
            data = _Drawing(job["svg"]).render(longest=PRINT_PIXELS)
        else:
            found = _review(job["svg"], job["shirts"])
            found.preview = base64.b64encode(found.preview).decode("ascii")
            data = json.dumps(vars(found)).encode("ascii")
    except BadDrawing as e:
        sys.stdout.buffer.write(json.dumps(str(e)).encode("ascii"))
        return 2
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
