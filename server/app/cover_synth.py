"""Server-side multi-shot cover synthesis powered by Pillow.

Mirrors the four layout engines in ``src/cover-maker.ts`` (comic-hero, polaroid,
auto, diagonal) while compositing browser-baked transparent typography/badge/watermark
PNG layers so Chinese fonts match the browser preview pixel-for-pixel with zero Linux
font dependencies.
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

RATIOS: dict[str, tuple[int, int]] = {
    '16:9': (1280, 720),
    '3:4': (960, 1280),
    '4:3': (1200, 900),
}

PALETTES: dict[str, tuple[str, str]] = {
    '#ff8fb8': ('#f8a5c2', '#f3c6db'),
    '#f5c16c': ('#2d2318', '#5c4123'),
    '#5ee7df': ('#152d3a', '#2d6a7a'),
    '#ff5d7e': ('#3a1120', '#8a2346'),
    '#ffffff': ('#181b24', '#2c3242'),
}

MAX_COVER_SHOTS = 13
MAX_DIAGONAL_SHOTS = 8
MAX_WEBP_BYTES = 1_900_000


@dataclass(frozen=True)
class _Shot:
    img: Image.Image
    ratio: float
    portrait: bool
    focus_x: float = 0.5
    focus_y: float = 0.30


def _hex_rgb(value: str) -> tuple[int, int, int]:
    raw = value.lstrip('#')
    if len(raw) != 6:
        return (24, 27, 36)
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _open_rgba(raw: bytes) -> Image.Image:
    with Image.open(io.BytesIO(raw)) as img:
        return ImageOps.exif_transpose(img).convert('RGBA')


def _diagonal_gradient(w: int, h: int, hex1: str, hex2: str) -> Image.Image:
    c1 = _hex_rgb(hex1)
    c2 = _hex_rgb(hex2)
    sw, sh = 96, 96
    small = Image.new('RGBA', (sw, sh))
    px = small.load()
    denom = float((sw - 1) + (sh - 1))
    for y in range(sh):
        for x in range(sw):
            t = (x + y) / denom
            # 0 -> c1, 0.5 -> c2, 1.0 -> c1 (matches Canvas 3-stop diagonal gradient)
            u = t * 2.0 if t <= 0.5 else (1.0 - t) * 2.0
            r = int(round(c1[0] + (c2[0] - c1[0]) * u))
            g = int(round(c1[1] + (c2[1] - c1[1]) * u))
            b = int(round(c1[2] + (c2[2] - c1[2]) * u))
            px[x, y] = (r, g, b, 255)
    return small.resize((w, h), Image.Resampling.BILINEAR)


def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    r = max(0, min(int(round(radius)), w // 2, h // 2))
    if r <= 0:
        return Image.new('L', (w, h), 255)
    scale = 2
    hi = Image.new('L', (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=r * scale, fill=255)
    return hi.resize((w, h), Image.Resampling.LANCZOS)


def _crop_cover(shot: _Shot, w: int, h: int) -> Image.Image:
    w = max(1, int(round(w)))
    h = max(1, int(round(h)))
    iw, ih = shot.img.size
    scale = max(w / iw, h / ih)
    sw = w / scale
    sh = h / scale
    sx = max(0.0, min(iw - sw, (iw - sw) * shot.focus_x))
    sy = max(0.0, min(ih - sh, (ih - sh) * shot.focus_y))
    box = (int(round(sx)), int(round(sy)), int(round(sx + sw)), int(round(sy + sh)))
    box = (
        max(0, min(iw - 1, box[0])),
        max(0, min(ih - 1, box[1])),
        max(1, min(iw, box[2])),
        max(1, min(ih, box[3])),
    )
    if box[2] <= box[0]:
        box = (0, box[1], iw, box[3])
    if box[3] <= box[1]:
        box = (box[0], 0, box[2], ih)
    return shot.img.crop(box).resize((w, h), Image.Resampling.LANCZOS)


def _draw_cover_image(canvas: Image.Image, shot: _Shot, x: int, y: int, w: int, h: int, radius: int) -> None:
    w = max(1, int(round(w)))
    h = max(1, int(round(h)))
    fitted = _crop_cover(shot, w, h)
    if radius > 0:
        mask = _rounded_mask(w, h, radius)
        fitted.putalpha(mask)
    canvas.alpha_composite(fitted, dest=(int(round(x)), int(round(y))))


def _blurred_backdrop(shot: _Shot, w: int, h: int, *, blur: int = 26, brightness: float = 0.55, saturate: float = 1.2) -> Image.Image:
    bg = _crop_cover(shot, w + 80, h + 80).crop((40, 40, w + 40, h + 40)).convert('RGB')
    bg = bg.filter(ImageFilter.GaussianBlur(radius=blur))
    bg = ImageEnhance.Color(bg).enhance(saturate)
    bg = ImageEnhance.Brightness(bg).enhance(brightness)
    return bg.convert('RGBA')


def _draw_tilted_frame(
    canvas: Image.Image,
    shot: _Shot,
    cx: float,
    cy: float,
    w: float,
    h: float,
    deg: float,
    border_w: int,
    border_rgba: tuple[int, int, int, int],
    radius: int,
    polaroid_bottom: bool = False,
) -> None:
    iw = max(16, int(round(w)))
    ih = max(16, int(round(h)))
    bw = max(2, int(round(border_w)))
    bot_extra = int(round(bw * 2.1)) if polaroid_bottom else bw
    card_w = iw + bw * 2
    card_h = ih + bw + bot_extra

    card = Image.new('RGBA', (card_w, card_h), (0, 0, 0, 0))
    border_mask = _rounded_mask(card_w, card_h, radius + 3)
    border_layer = Image.new('RGBA', (card_w, card_h), border_rgba)
    border_layer.putalpha(border_mask.point(lambda a: (a * border_rgba[3]) // 255))
    card.alpha_composite(border_layer)

    inner = _crop_cover(shot, iw, ih)
    inner_r = max(2, radius - 2)
    inner.putalpha(_rounded_mask(iw, ih, inner_r))
    card.alpha_composite(inner, dest=(bw, bw))

    pad = 36
    staged = Image.new('RGBA', (card_w + pad * 2, card_h + pad * 2), (0, 0, 0, 0))
    shadow = Image.new('RGBA', (card_w + pad * 2, card_h + pad * 2), (0, 0, 0, 0))
    sh_fill = Image.new('RGBA', (card_w, card_h), (0, 0, 0, 122))
    sh_fill.putalpha(border_mask.point(lambda a: (a * 122) // 255))
    shadow.alpha_composite(sh_fill, dest=(pad, pad + 9))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=14))
    staged.alpha_composite(shadow)
    staged.alpha_composite(card, dest=(pad, pad))

    # Canvas ctx.rotate(+deg) is clockwise; Pillow Image.rotate(+deg) is counter-clockwise.
    rotated = staged.rotate(-deg, resample=Image.Resampling.BICUBIC, expand=True)
    # Card center in staged is (pad + card_w / 2, pad + card_h / 2) = exact center of staged.
    # For polaroid frames the image center is slightly above card center; align to card center cleanly.
    dest_x = int(round(cx - rotated.width / 2))
    dest_y = int(round(cy - rotated.height / 2))
    canvas.alpha_composite(rotated, dest=(dest_x, dest_y))


def _build_comic_row_plan(bg_count: int, is_portrait_canvas: bool) -> list[int]:
    m = max(4, min(12, bg_count))
    if is_portrait_canvas:
        plans = {
            4: [2, 2], 5: [2, 3], 6: [2, 2, 2], 7: [2, 3, 2], 8: [3, 2, 3],
            9: [3, 3, 3], 10: [3, 4, 3], 11: [3, 4, 4], 12: [3, 3, 3, 3],
        }
        return plans.get(m, [3, 3, 3, 3])
    plans = {
        4: [2, 2], 5: [3, 2], 6: [3, 3], 7: [4, 3], 8: [4, 4],
        9: [3, 3, 3], 10: [4, 3, 3], 11: [4, 4, 3], 12: [4, 4, 4],
    }
    return plans.get(m, [4, 4, 4])


def _render_comic_hero(
    shots: list[_Shot],
    w: int,
    h: int,
    accent: str,
    gap: int,
    radius: int,
    under_wm: Image.Image | None,
) -> Image.Image:
    bg1, bg2 = PALETTES.get(accent.lower(), PALETTES['#ff8fb8'])
    canvas = _diagonal_gradient(w, h, bg1, bg2)
    hero = shots[0]
    others = shots[1:MAX_COVER_SHOTS]
    m = len(others)
    bw = max(4, int(round(gap * 0.72)))
    panel_radius = max(3, radius - 4)

    if m == 0:
        canvas = _blurred_backdrop(hero, w, h, blur=26, brightness=0.65, saturate=1.15)
    elif m <= 3:
        if m == 1:
            specs = [
                (w * 0.20, h * 0.50, w * 0.36, h * 0.80, -5.5, others[0]),
                (w * 0.80, h * 0.50, w * 0.36, h * 0.80, 5.5, others[0]),
            ]
        elif m == 2:
            specs = [
                (w * 0.21, h * 0.50, w * 0.38, h * 0.82, -5.5, others[0]),
                (w * 0.79, h * 0.50, w * 0.38, h * 0.82, 5.5, others[1]),
            ]
        else:
            specs = [
                (w * 0.19, h * 0.27, w * 0.35, h * 0.44, -6.0, others[0]),
                (w * 0.20, h * 0.74, w * 0.35, h * 0.44, 4.8, others[1]),
                (w * 0.81, h * 0.50, w * 0.36, h * 0.82, 5.2, others[2]),
            ]
        for cx, cy, sw, sh, deg, shot in specs:
            ar = max(0.65, min(1.65, shot.ratio or 1.0))
            box_ar = sw / sh
            blend_ar = math.exp((math.log(ar) + math.log(box_ar) * 1.4) / 2.4)
            pw = sw
            ph = pw / blend_ar
            if ph > sh:
                ph = sh
                pw = ph * blend_ar
            _draw_tilted_frame(canvas, shot, cx, cy, pw, ph, deg, bw, (255, 255, 255, 235), panel_radius, False)
    else:
        row_plan = _build_comic_row_plan(m, h > w)
        rows = len(row_plan)
        pad_x = max(8.0, gap * 1.1)
        pad_y = max(8.0, gap * 1.1)
        gap_x = max(8.0, gap * 1.35)
        gap_y = max(8.0, gap * 1.35)
        avail_h = h - pad_y * 2 - gap_y * (rows - 1)
        cell_h = avail_h / rows
        raw_slots: list[tuple[float, float, float, float, float, float]] = []
        for r, cols in enumerate(row_plan):
            avail_w = w - pad_x * 2 - gap_x * (cols - 1)
            cell_w = avail_w / cols
            for c in range(cols):
                cx = pad_x + c * (cell_w + gap_x) + cell_w / 2.0
                cy = pad_y + r * (cell_h + gap_y) + cell_h / 2.0
                sign = -1.0 if (r + c) % 2 == 0 else 1.0
                deg = sign * (3.2 + ((r * 3 + c * 5) % 4) * 1.05)
                dist = math.hypot((cx - w / 2.0) / (w * 0.5), (cy - h / 2.0) / (h * 0.5))
                raw_slots.append((cx, cy, cell_w, cell_h, deg, dist))
        by_outer = sorted(raw_slots, key=lambda item: item[5], reverse=True)
        assigned = [(slot, others[i]) for i, slot in enumerate(by_outer) if i < len(others)]
        assigned.sort(key=lambda item: item[0][5])
        for (cx, cy, cell_w, cell_h, deg, _dist), shot in assigned:
            pw = max(60.0, cell_w * 1.03 - bw * 1.2)
            ph = max(60.0, cell_h * 1.03 - bw * 1.2)
            _draw_tilted_frame(canvas, shot, cx, cy, pw, ph, deg, bw, (255, 255, 255, 235), panel_radius, False)

    if under_wm is not None:
        canvas.alpha_composite(under_wm)

    hero_ar = max(0.60, min(1.48, hero.ratio or 1.0))
    dense_factor = 0.90 if m >= 8 else (0.95 if m >= 6 else 1.0)
    max_hero_h = h * 0.82 * dense_factor
    max_hero_w = w * (0.40 if hero.portrait else 0.52) * dense_factor
    hw = max_hero_h * hero_ar
    hh = max_hero_h
    if hw > max_hero_w:
        hw = max_hero_w
        hh = hw / hero_ar
    hero_border = max(9, int(round(w * 0.01)))
    _draw_tilted_frame(canvas, hero, w * 0.5, h * 0.48, hw, hh, -1.2, hero_border, (255, 255, 255, 255), radius + 4, False)
    return canvas


def _render_polaroid(
    shots: list[_Shot],
    w: int,
    h: int,
    radius: int,
    under_wm: Image.Image | None,
) -> Image.Image:
    canvas = _blurred_backdrop(shots[0], w, h, blur=28, brightness=0.46, saturate=1.25)
    picked = shots[:5]
    presets: dict[int, list[tuple[float, float, float, float]]] = {
        1: [(0.50, 0.47, -1.5, 0.72)],
        2: [(0.31, 0.47, -5.5, 0.64), (0.69, 0.46, 4.5, 0.64)],
        3: [(0.21, 0.49, -7.0, 0.58), (0.79, 0.49, 7.0, 0.58), (0.50, 0.45, -1.5, 0.68)],
        4: [(0.17, 0.49, -8.0, 0.56), (0.83, 0.49, 8.0, 0.56), (0.62, 0.44, 3.5, 0.61), (0.38, 0.45, -2.2, 0.67)],
        5: [(0.14, 0.50, -9.0, 0.52), (0.86, 0.50, 9.0, 0.52), (0.31, 0.47, -4.0, 0.58), (0.69, 0.47, 4.5, 0.58), (0.50, 0.44, -1.2, 0.68)],
    }
    slots = presets.get(len(picked), presets[5])
    draw_order = [*picked[1:], picked[0]] if len(picked) >= 3 else picked
    border = max(8, int(round(w * 0.009)))
    for i, shot in enumerate(draw_order):
        if under_wm is not None and i == len(draw_order) - 1:
            canvas.alpha_composite(under_wm)
        cx_f, cy_f, deg, h_f = slots[i]
        ar = max(0.60, min(1.48, shot.ratio or 1.0))
        ph = h * h_f
        pw = min(w * 0.40, ph * ar)
        fh = pw / ar
        _draw_tilted_frame(canvas, shot, w * cx_f, h * cy_f, pw, fh, deg, border, (255, 255, 255, 242), radius, True)
    return canvas


def _build_smart_candidates(n: int, w: int, h: int, gap: int) -> list[tuple[list[tuple[int, int, int, int]], bool]]:
    pad = gap
    iw = w - pad * 2
    ih = h - pad * 2

    def rect(x: float, y: float, rw: float, rh: float) -> tuple[int, int, int, int]:
        return (int(round(x)), int(round(y)), max(1, int(round(rw))), max(1, int(round(rh))))

    cands: list[tuple[list[tuple[int, int, int, int]], bool]] = []
    if n <= 1:
        cands.append(([rect(pad, pad, iw, ih)], False))
        if w > h:
            cw = round(ih * 0.62)
            cands.append(([rect((w - cw) / 2, pad + 16, cw, ih - 32)], True))
        return cands
    if n == 2:
        hw, hh = (iw - gap) / 2, (ih - gap) / 2
        cands.append(([rect(pad, pad, hw, ih), rect(pad + hw + gap, pad, hw, ih)], False))
        cands.append(([rect(pad, pad, iw, hh), rect(pad, pad + hh + gap, iw, hh)], False))
        wa = (iw - gap) * 0.38
        wb = iw - gap - wa
        cands.append(([rect(pad, pad, wa, ih), rect(pad + wa + gap, pad, wb, ih)], False))
        return cands
    if n == 3:
        w3, hh = (iw - gap * 2) / 3, (ih - gap) / 2
        lw1 = (iw - gap) * 0.40
        rw1 = iw - gap - lw1
        cands.append(([rect(pad + i * (w3 + gap), pad, w3, ih) for i in range(3)], False))
        cands.append(([rect(pad, pad, lw1, ih), rect(pad + lw1 + gap, pad, rw1, hh), rect(pad + lw1 + gap, pad + hh + gap, rw1, hh)], False))
        lw2 = (iw - gap * 2) * 0.54
        rw2 = (iw - gap * 2 - lw2) / 2
        cands.append(([rect(pad, pad, lw2, ih), rect(pad + lw2 + gap, pad, rw2, ih), rect(pad + lw2 + gap + rw2 + gap, pad, rw2, ih)], False))
        th = (ih - gap) * 0.58
        bh = ih - gap - th
        hw = (iw - gap) / 2
        cands.append(([rect(pad, pad, iw, th), rect(pad, pad + th + gap, hw, bh), rect(pad + hw + gap, pad + th + gap, hw, bh)], False))
        return cands
    if n == 4:
        hw, hh, w4 = (iw - gap) / 2, (ih - gap) / 2, (iw - gap * 3) / 4
        cands.append(([
            rect(pad, pad, hw, hh), rect(pad + hw + gap, pad, hw, hh),
            rect(pad, pad + hh + gap, hw, hh), rect(pad + hw + gap, pad + hh + gap, hw, hh),
        ], False))
        cands.append(([rect(pad + i * (w4 + gap), pad, w4, ih) for i in range(4)], False))
        sw = (iw - gap * 2) * 0.27
        mw = iw - gap * 2 - sw * 2
        cands.append(([
            rect(pad, pad, sw, ih), rect(pad + sw + gap, pad, mw, hh),
            rect(pad + sw + gap, pad + hh + gap, mw, hh), rect(pad + sw + gap + mw + gap, pad, sw, ih),
        ], False))
        return cands
    if n == 5:
        hh, w5 = (ih - gap) / 2, (iw - gap * 4) / 5
        cands.append(([rect(pad + i * (w5 + gap), pad, w5, ih) for i in range(5)], False))
        top_w, bot_w = (iw - gap) / 2, (iw - gap * 2) / 3
        th = (ih - gap) * 0.56
        bh = ih - gap - th
        cands.append(([
            rect(pad, pad, top_w, th), rect(pad + top_w + gap, pad, top_w, th),
            rect(pad, pad + th + gap, bot_w, bh), rect(pad + bot_w + gap, pad + th + gap, bot_w, bh),
            rect(pad + (bot_w + gap) * 2, pad + th + gap, bot_w, bh),
        ], False))
        pw = (iw - gap * 3) * 0.21
        mw = iw - gap * 3 - pw * 3
        cands.append(([
            rect(pad, pad, pw, ih), rect(pad + pw + gap, pad, pw, ih),
            rect(pad + (pw + gap) * 2, pad, mw, hh), rect(pad + (pw + gap) * 2, pad + hh + gap, mw, hh),
            rect(pad + (pw + gap) * 2 + mw + gap, pad, pw, ih),
        ], False))
        return cands
    hh, w3 = (ih - gap) / 2, (iw - gap * 2) / 3
    cands.append(([
        *[rect(pad + i * (w3 + gap), pad, w3, hh) for i in range(3)],
        *[rect(pad + i * (w3 + gap), pad + hh + gap, w3, hh) for i in range(3)],
    ], False))
    return cands


def _render_auto(
    shots: list[_Shot],
    w: int,
    h: int,
    gap: int,
    radius: int,
    under_wm: Image.Image | None,
) -> Image.Image:
    picked = shots[:6]
    cands = _build_smart_candidates(len(picked), w, h, gap)
    best_score = float('inf')
    best_backdrop = False
    best_pairs: list[tuple[tuple[int, int, int, int], _Shot]] = []
    sorted_shots = sorted(picked, key=lambda s: s.ratio or 1.0)
    for rects, backdrop in cands:
        sorted_slots = sorted(rects, key=lambda r: r[2] / r[3])
        loss = 0.0
        pairs = []
        for slot, shot in zip(sorted_slots, sorted_shots):
            pr = shot.ratio or 1.0
            sr = slot[2] / slot[3]
            loss += abs(math.log(pr / sr))
            pairs.append((slot, shot))
        score = loss / len(picked) + (0.15 if backdrop else 0.0)
        if score < best_score:
            best_score = score
            best_backdrop = backdrop
            best_pairs = pairs
    canvas = (_blurred_backdrop(picked[0], w, h, blur=28, brightness=0.45, saturate=1.0)
              if best_backdrop else Image.new('RGBA', (w, h), (10, 12, 17, 255)))
    for (x, y, rw, rh), shot in best_pairs:
        _draw_cover_image(canvas, shot, x, y, rw, rh, radius)
    if under_wm is not None:
        canvas.alpha_composite(under_wm)
    return canvas


def _draw_diagonal_row(canvas: Image.Image, shots: list[_Shot], top: int, bottom: int, gap: int) -> None:
    w, h = canvas.width, bottom - top
    n = len(shots)
    slant = round(w * 0.065)
    for i, shot in enumerate(shots):
        x1t = 0.0 if i == 0 else (w / n) * i + slant / 2.0
        x1b = 0.0 if i == 0 else (w / n) * i - slant / 2.0
        x2t = float(w) if i == n - 1 else (w / n) * (i + 1) + slant / 2.0
        x2b = float(w) if i == n - 1 else (w / n) * (i + 1) - slant / 2.0
        pts = [(x1t, 0.0), (x2t, 0.0), (x2b, float(h)), (x1b, float(h))]
        min_x = max(0, int(math.floor(min(p[0] for p in pts))))
        max_x = min(w, int(math.ceil(max(p[0] for p in pts))))
        rw = max(1, max_x - min_x)
        fitted = _crop_cover(shot, rw, h)
        scale = 2
        hi_mask = Image.new('L', (rw * scale, h * scale), 0)
        rel_pts = [((px - min_x) * scale, py * scale) for px, py in pts]
        ImageDraw.Draw(hi_mask).polygon(rel_pts, fill=255)
        mask = hi_mask.resize((rw, h), Image.Resampling.LANCZOS)
        fitted.putalpha(mask)
        canvas.alpha_composite(fitted, dest=(min_x, top))
    if n > 1:
        draw = ImageDraw.Draw(canvas)
        line_w = max(4, gap)
        for i in range(1, n):
            draw.line(
                [((w / n) * i + slant / 2.0, top), ((w / n) * i - slant / 2.0, bottom)],
                fill=(13, 15, 20, 255),
                width=line_w,
            )


def _render_diagonal(
    shots: list[_Shot],
    w: int,
    h: int,
    gap: int,
    under_wm: Image.Image | None,
) -> Image.Image:
    canvas = Image.new('RGBA', (w, h), (10, 12, 17, 255))
    # 和编辑台预览一致，横版 7 张分为 4+3，竖版分为 3+2+2。
    count = len(shots)
    rows = 1 if count <= 4 else 3 if h > w and count >= 7 else 2
    start = 0
    draw = ImageDraw.Draw(canvas)
    for row in range(rows):
        columns = math.ceil((count - start) / (rows - row))
        top = round(h * row / rows)
        bottom = round(h * (row + 1) / rows)
        _draw_diagonal_row(canvas, shots[start:start + columns], top, bottom, gap)
        if row:
            draw.line([(0, top), (w, top)], fill=(13, 15, 20, 255), width=max(4, gap))
        start += columns
    if under_wm is not None:
        canvas.alpha_composite(under_wm)
    return canvas


def _fit_layer(raw: bytes, w: int, h: int) -> Image.Image:
    layer = _open_rgba(raw)
    if layer.size != (w, h):
        layer = layer.resize((w, h), Image.Resampling.LANCZOS)
    return layer


def synthesize_cover_webp(
    shot_bytes_list: list[bytes],
    *,
    layout: str,
    ratio: str,
    accent: str,
    gap: int,
    radius: int,
    overlay_bytes: bytes | None = None,
    under_wm_bytes: bytes | None = None,
) -> bytes:
    """Composite un-watermarked frames + baked transparent typography/watermark PNGs into a WebP cover."""
    if not shot_bytes_list:
        raise ValueError('没有可用于自动合成封面的截图。')
    w, h = RATIOS.get(ratio, RATIOS['16:9'])
    shots: list[_Shot] = []
    limit = MAX_DIAGONAL_SHOTS if layout == 'diagonal' else MAX_COVER_SHOTS
    for raw in shot_bytes_list[:limit]:
        im = _open_rgba(raw)
        iw, ih = im.size
        if iw <= 0 or ih <= 0:
            continue
        shots.append(_Shot(img=im, ratio=iw / ih, portrait=ih > iw))
    if not shots:
        raise ValueError('截图无法解码，无法自动合成封面。')

    under_wm = _fit_layer(under_wm_bytes, w, h) if under_wm_bytes else None
    if layout == 'polaroid':
        canvas = _render_polaroid(shots, w, h, radius, under_wm)
    elif layout == 'auto':
        canvas = _render_auto(shots, w, h, gap, radius, under_wm)
    elif layout == 'diagonal':
        canvas = _render_diagonal(shots, w, h, gap, under_wm)
    else:
        canvas = _render_comic_hero(shots, w, h, accent, gap, radius, under_wm)

    if overlay_bytes:
        canvas.alpha_composite(_fit_layer(overlay_bytes, w, h))

    rgb = canvas.convert('RGB')
    for quality in (90, 82, 74):
        buf = io.BytesIO()
        rgb.save(buf, format='WEBP', quality=quality, method=4)
        data = buf.getvalue()
        if len(data) <= MAX_WEBP_BYTES or quality == 74:
            return data
    raise ValueError('合成封面编码失败。')
