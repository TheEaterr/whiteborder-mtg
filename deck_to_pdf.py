#!/usr/bin/env python3
"""deck_to_pdf.py - print-ready PDF of white-bordered cards from a deck list.

Takes a deck list in the Magic Arena export format:

    Deck
    4 Lightning Bolt
    1 Valki, God of Lies // Tibalt, Cosmic Impostor

    Sideboard
    2 Negate

Each card name is resolved on Scryfall (paper, black border, non-promo,
oldest printing - the same resolution negate_border.py uses for a link) and
negated with negate_border.py's pipeline, so every card in the PDF is the
white-border version. Cards whose oldest printing is Alpha are taken from
Unlimited instead (2ed already has a white border) and used as-is.
Double-faced cards (transform / modal_dfc / double_faced_token) are duplicated:
every copy prints its front AND its back, so the pair can be sleeved together.
With --related, one copy of each card's related tokens / emblems (its Scryfall
all_parts) is added to the PDF as well.

Scale: a real Magic card is 63 x 88 mm. Every image is placed at exactly that
size in PDF points (1 pt = 1/72 inch, so 63 mm = 178.5827 pt) via reportlab's
drawImage(width=..., height=...), never relying on the image's DPI metadata -
in a centered 3x3 grid per page, with an optional gap and thin corner cut
marks: at every corner of every card a 4 mm cross (2 mm on each side), with
each arm extended to the paper edge when no card blocks that direction.
Print at 100% scale ("actual size", NOT "fit to page") and each card measures
63 x 88 mm.

With --backs, a card-back page (back.png next to this script) is inserted after
every front page, mirrored left-right: print double-sided with "flip on long
edge" (the default duplex mode for portrait pages) at 100% scale and each card
back lands exactly behind its front. Front and back pages alternate (page 1 =
fronts, page 2 = their backs, ...), so each page pair shares one sheet.
--x-offset MM / --y-offset MM shift the back pages horizontally / vertically
relative to the fronts to compensate for imperfect double-sided printing.

Several deck lists can be given at once: they are combined into ONE PDF, with
all card images packed with no gaps, and each deck list gets a decklist card on
the top-left slot of its own page (pages 1..N). A decklist card is 65 x 95 mm
(slightly bigger than the cards: its bottom-right corner sits on the slot's,
so it overhangs into the left/top page margins only and never overlaps the
other cards; the trimline crosses follow its own corners). Its border takes the
deck's colors from the deck list's "Colors" field - one color = solid border
of that color, two colors = left/right split with a blend in the middle, three
or more = gold. Its background carries a filigrane of the mana symbol (mono),
Ravnica guild symbol (two colors), wedge/clan or shard symbol (three colors)
or the five-color ring (4+), on a white panel listing the deck title, the
deck and the sideboard in dark gold / charcoal text. With --backs, the back of
each decklist card (at the mirrored slot of its back page) is the art (no
border) of the first card of that deck.

Usage:
    deck_to_pdf.py DECKLIST [DECKLIST ...] [-o out.pdf] [--page a4|letter]
                                 [--gap MM] [--backs] [--x-offset MM]
                                 [--y-offset MM] [--related]
    deck_to_pdf.py -                        # read one deck list from stdin

Requires pillow + numpy + reportlab (provided by the flake devShell:
nix develop --command python3 deck_to_pdf.py deck.txt -o deck.pdf)
"""

import argparse
import io
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as pdfcanvas

import negate_border as nb

# a real Magic card is 63 x 88 mm; every image is placed at exactly this size
# in points (1 pt = 1/72 inch), regardless of the source image's resolution
CARD_W, CARD_H = 63.0 * mm, 88.0 * mm
COLS, ROWS = 3, 3                       # 9 cards per page
PAGE_SIZES = {"a4": A4, "letter": letter}

# the decklist card is slightly bigger than a real card
DECKLIST_W, DECKLIST_H = 65.0 * mm, 95.0 * mm

SECTION_RE = re.compile(r"^(about|deck|sideboard|commander|companion)$", re.IGNORECASE)
CARD_RE = re.compile(r"^(\d+)\s+(.+?)\s*$")


def _aggregate(pairs):
    """Merge duplicate names (same list), keeping first-seen order."""
    out, index = [], {}
    for name, qty in pairs:
        if name in index:
            n, q = out[index[name]]
            out[index[name]] = (n, q + qty)
        else:
            index[name] = len(out)
            out.append((name, qty))
    return out


def parse_decklist(text):
    """Parse an Arena export into (main, sideboard, problems, meta): ordered
    (name, qty) lists (duplicates merged). Section headers (About / Deck /
    Sideboard / Commander / Companion) switch the target list - everything but
    the sideboard counts as main deck. The About block's "Name" / "Colors"
    lines land in meta. Unrecognized non-empty lines are returned as
    problems."""
    main, sideboard = [], []
    target = main
    problems = []
    meta = {"name": None, "colors": ""}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = SECTION_RE.match(line)
        if m:
            sec = m.group(1).lower()
            if sec != "about":
                target = sideboard if sec == "sideboard" else main
            continue
        low = line.lower()
        if low.startswith("name "):
            meta["name"] = line[5:].strip()
            continue
        if low.startswith("colors "):
            meta["colors"] = line[7:].strip()
            continue
        m = CARD_RE.match(line)
        if m and int(m.group(1)) >= 1:
            target.append((m.group(2), int(m.group(1))))
        else:
            problems.append(line)
    return _aggregate(main), _aggregate(sideboard), problems, meta


# ------------------------------------------------------------ decklist card
# mana colors (RGB 0..1) used for the decklist border; C = colorless (gray)
MANA_COLORS = {"W": (0.95, 0.93, 0.84), "U": (0.10, 0.46, 0.72),
               "B": (0.09, 0.08, 0.08), "R": (0.82, 0.14, 0.17),
               "G": (0.05, 0.45, 0.25), "C": (0.62, 0.62, 0.64)}
GOLD = (0.79, 0.62, 0.16)
# two-color pair -> Ravnica guild, three-color set -> wedge (clan) or shard
# (keys are the colors sorted alphabetically, like the lookup builds them)
GUILD_OF = {"UW": "azorius", "BW": "orzhov", "BU": "dimir", "RU": "izzet",
            "BR": "rakdos", "BG": "golgari", "RW": "boros", "GR": "gruul",
            "GW": "selesnya", "GU": "simic"}
CLAN_OF = {"BGW": "abzan", "RUW": "jeskai", "BGU": "sultai", "BRW": "mardu",
           "GRU": "temur"}
SHARD_OF = {"BUW": "esper", "GUW": "bant", "BRU": "grixis", "BGR": "jund",
            "GRW": "naya"}
MANA_SLUG = {"W": "w", "U": "u", "B": "b", "R": "r", "G": "g", "C": "c"}
# mana / guild / clan / colorpie symbols, all from the same source so the
# filigrane style is consistent; shards have no standalone SVG anywhere, so
# they are composed from their three mana symbols in a triangle
SYMBOL_BASE = "https://raw.githubusercontent.com/andrewgioia/mana/master/svg/{}.svg"

_SCRIPT_DIR = Path(__file__).resolve().parent
SYMBOL_CACHE_DIR = (_SCRIPT_DIR / "symbol_cache" if os.access(_SCRIPT_DIR, os.W_OK)
                    else Path.cwd() / "symbol_cache")


def parse_colors(s):
    """The deck's colors from the deck list's Colors field, in written order
    (C = colorless)."""
    return [c for c in re.findall(r"[WUBRGC]", (s or "").upper())]


def decklist_symbol_spec(colors):
    """(cache name, svg slug or None, colors to compose) for the deck's
    colors: mana symbol (1 color, C = the colorless symbol), guild (2),
    clan/wedge or shard triangle (3), five-color ring (4+ or any mix with C,
    which has no guild/clan)."""
    if len(colors) == 1:
        return "mana_" + colors[0], MANA_SLUG[colors[0]], None
    if len(colors) == 2:
        key = "".join(sorted(colors))
        if key in GUILD_OF:
            return "guild_" + GUILD_OF[key], "guild-" + GUILD_OF[key], None
    elif len(colors) == 3:
        key = "".join(sorted(colors))
        if key in CLAN_OF:
            return "clan_" + CLAN_OF[key], "clan-" + CLAN_OF[key], None
        if key in SHARD_OF:
            return "shard_" + key, None, list(key)
    return "colorpie", "watermark-colorpie", None


def _svg_to_rgba(svg_bytes, size=512):
    import cairosvg
    png = cairosvg.svg2png(bytestring=svg_bytes, output_width=size,
                          output_height=size)
    return Image.open(io.BytesIO(png)).convert("RGBA")


def load_symbol(name, slug, compose):
    """RGBA image of a decklist symbol, downloaded once and cached in
    symbol_cache/ (next to the script, or ./symbol_cache when read-only)."""
    path = SYMBOL_CACHE_DIR / f"{name}.png"
    if path.is_file():
        img = Image.open(path)
        img.load()
        return img.convert("RGBA")
    SYMBOL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if compose:
        size = 512
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        s = int(size * 0.52)
        spots = [(size // 2 - s // 2, int(size * 0.05)),
                 (int(size * 0.05), int(size * 0.50)),
                 (size - s - int(size * 0.05), int(size * 0.50))]
        for color, (px, py) in zip(compose, spots):
            m = load_symbol("mana_" + color, MANA_SLUG[color], None)
            canvas.alpha_composite(m.resize((s, s), Image.LANCZOS), (px, py))
        img = canvas
    else:
        img = _svg_to_rgba(nb.http_get(SYMBOL_BASE.format(slug)))
    img.save(path)
    return img


def watermark(img, strength=0.14, recolor=True):
    """Faint filigrane version of a symbol: alpha scaled down; monochrome
    symbols are recolored to black (multicolor ones like the colorpie keep
    their colors)."""
    img = img.copy()
    alpha = img.getchannel("A").point(lambda v: int(v * strength))
    if recolor:
        out = Image.new("RGBA", img.size, (0, 0, 0, 255))
        out.putalpha(alpha)
        return out
    img.putalpha(alpha)
    return img


def card_art_url(card):
    """art_crop image URI of a card (the artwork only, no border)."""
    url = (card.get("image_uris") or {}).get("art_crop")
    if not url:
        for f in card.get("card_faces") or []:
            url = (f.get("image_uris") or {}).get("art_crop")
            if url:
                break
    return url


def decklist_back(card, args):
    """Cover-cropped art of the first deck card, as the decklist card's back
    (downloaded once, cached in card_cache/ by art URL)."""
    url = card_art_url(card) if card else None
    if not url:
        return None
    cached = nb.load_cached_face(url, args)
    if cached is not None:
        img = cached[0]
    else:
        img = Image.open(io.BytesIO(nb.http_get(url))).convert("RGBA")
        nb.save_cached_face(url, args, img, None)
    w_px = 780
    h_px = round(w_px * DECKLIST_H / DECKLIST_W)
    scale = max(w_px / img.width, h_px / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)),
                     Image.LANCZOS)
    left, top = (img.width - w_px) // 2, (img.height - h_px) // 2
    return img.crop((left, top, left + w_px, top + h_px)).convert("RGB")


def _lerp(c1, c2, t):
    return tuple(c1[i] + (c2[i] - c1[i]) * t for i in range(3))


def _wrap(c, text, font, size, max_w):
    """Greedy word wrap of text to max_w at (font, size); a single word wider
    than max_w is hard-split. Returns a non-empty list of lines."""
    lines, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}" if cur else word
        if c.stringWidth(cand, font, size) <= max_w:
            cur = cand
            continue
        if cur:
            lines.append(cur)
        while len(word) > 1 and c.stringWidth(word, font, size) > max_w:
            k = len(word) - 1
            while k > 1 and c.stringWidth(word[:k], font, size) > max_w:
                k -= 1
            lines.append(word[:k])
            word = word[k:]
        cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def draw_decklist_card(c, rect, info):
    """Draw the decklist card (65x95 mm) at rect=(x, y, w, h): colored border
    (mono = solid color, 2 colors = left/right split with a blend band in the
    middle, 3+ = gold), white inner panel with the filigrane symbol, then the
    title, deck and sideboard in dark gold / charcoal."""
    x, y, w, h = rect
    colors = info["colors"]
    r = 2.5 * mm
    path = c.beginPath()
    path.roundRect(x, y, w, h, r)
    c.saveState()
    c.clipPath(path, stroke=0, fill=0)
    if len(colors) == 2:
        c1, c2 = MANA_COLORS[colors[0]], MANA_COLORS[colors[1]]
        c.setFillColorRGB(*c1)
        c.rect(x, y, w / 2 + 0.5, h, stroke=0, fill=1)
        c.setFillColorRGB(*c2)
        c.rect(x + w / 2, y, w / 2 + 0.5, h, stroke=0, fill=1)
        band, n = 10.0 * mm, 48          # blend in the middle
        for i in range(n):
            t = i / (n - 1)
            c.setFillColorRGB(*_lerp(c1, c2, t))
            c.rect(x + w / 2 - band / 2 + t * band, y, band / n + 0.6, h,
                   stroke=0, fill=1)
    else:
        col = MANA_COLORS[colors[0]] if len(colors) == 1 else GOLD
        c.setFillColorRGB(*col)
        c.rect(x, y, w, h, stroke=0, fill=1)
    c.restoreState()
    c.setStrokeColorRGB(0.05, 0.05, 0.05)
    c.setLineWidth(0.7)
    c.roundRect(x, y, w, h, r, stroke=1, fill=0)

    b = 4.0 * mm                         # border width
    px, py, pw, ph = x + b, y + b, w - 2 * b, h - 2 * b
    c.setFillColorRGB(1, 1, 1)
    c.roundRect(px, py, pw, ph, 1.5 * mm, stroke=1, fill=1)

    pad = 3.0 * mm
    ix, iy, iw, ih = px + pad, py + pad, pw - 2 * pad, ph - 2 * pad

    sym = info.get("symbol")
    if sym is not None:
        s = min(iw, ih) * 0.70
        c.drawImage(ImageReader(sym), ix + (iw - s) / 2, iy + (ih - s) / 2,
                    width=s, height=s, mask="auto")

    # title: shrunk to one line, wraps only if it cannot fit at min size
    title = info.get("title") or "Deck"
    tsize = 15.0
    while tsize > 8 and c.stringWidth(title, "Helvetica-Bold", tsize) > iw:
        tsize -= 0.5
    title_lines = _wrap(c, title, "Helvetica-Bold", tsize, iw)
    c.setFillColorRGB(0.55, 0.40, 0.08)
    c.setFont("Helvetica-Bold", tsize)
    tbase = iy + ih - tsize
    for tl in title_lines:
        c.drawCentredString(ix + iw / 2, tbase, tl)
        tbase -= tsize * 1.15
    rule_y = tbase + tsize * 1.15 - 3.5
    c.setStrokeColorRGB(0.65, 0.60, 0.52)
    c.setLineWidth(0.6)
    c.line(ix, rule_y, ix + iw, rule_y)

    # deck + sideboard in 1-2 columns; names wrap onto extra lines instead of
    # being truncated, and the font shrinks until the wrapped lines fit
    deck, sideboard = info.get("deck", []), info.get("sideboard", [])
    ncols = 2 if len(deck) + len(sideboard) > 12 else 1
    area_h = rule_y - 5 - iy
    colw = iw / ncols

    def wrap_entries(entries, fs):
        out = []
        for name, qty in entries:
            q = str(qty)
            qw = c.stringWidth(q, "Helvetica-Bold", fs)
            out.append((q, qw, _wrap(c, name, "Helvetica", fs, colw - qw - 8)))
        return out

    def split_cols(wrapped):
        """Deal entries into ncols columns, balancing wrapped line counts."""
        cols = [[] for _ in range(ncols)]
        heights = [0] * ncols
        for e in wrapped:
            j = min(range(ncols), key=lambda k: heights[k])
            cols[j].append(e)
            heights[j] += len(e[2])
        return cols, max(heights, default=0)

    fs = 8.0
    while True:
        lineh = fs * 1.30
        deck_cols, deck_h = split_cols(wrap_entries(deck, fs))
        sb_cols, sb_h = (split_cols(wrap_entries(sideboard, fs))
                         if sideboard else ([], 0))
        gap = 3 + fs * 0.9 + 2 + sb_h * lineh if sideboard else 0
        if deck_h * lineh + gap + fs <= area_h or fs <= 5.0:
            break
        fs -= 0.25

    def draw_entries(cols, top):
        for j, col in enumerate(cols):
            bx = ix + j * colw
            cy = top
            for q, qw, lines in col:
                base = cy - fs * 0.75
                c.setFillColorRGB(0.58, 0.43, 0.10)
                c.setFont("Helvetica-Bold", fs)
                c.drawString(bx, base, q)
                c.setFillColorRGB(0.22, 0.20, 0.18)
                c.setFont("Helvetica", fs)
                for ln in lines:
                    c.drawString(bx + qw + 4, base, ln)
                    base -= lineh
                cy -= len(lines) * lineh

    draw_entries(deck_cols, rule_y - 5)

    if sideboard:
        sep_y = rule_y - 5 - deck_h * lineh - 3
        c.setStrokeColorRGB(0.65, 0.62, 0.58)
        c.setLineWidth(0.5)
        c.line(ix, sep_y, ix + iw, sep_y)
        c.setFillColorRGB(0.50, 0.47, 0.42)
        c.setFont("Helvetica-BoldOblique", fs * 0.85)
        c.drawString(ix, sep_y - fs * 0.9, "Sideboard")
        draw_entries(sb_cols, sep_y - fs * 0.9 - 2)


def build_entries(deck, args):
    """Expand the deck list into [(label, image)] print entries: qty copies
    of each card, and for double-faced cards BOTH faces per copy (the card is
    duplicated). With args.related, one copy of each related token / emblem of
    every card (its Scryfall all_parts) is added too. Card resolution and
    negation live in negate_border.py (card_by_name / process_card).
    Returns (entries, failed names)."""
    entries = []
    failures = []
    ns = SimpleNamespace(threshold=args.threshold, max_hole=args.max_hole)
    related_seen = set()   # part uris already added, across the whole deck list
    for name, qty in deck:
        card = nb.card_by_name(name)
        if card is None:
            print(f"  warning: no Scryfall printing found for '{name}' - skipped")
            failures.append(name)
            continue
        print(f"=== {qty}x {name}  ->  {card.get('set')}/{card.get('collector_number')} "
              f"({card.get('name')}, layout {card.get('layout')})")
        imgs = nb.process_card(card, ns)
        if not imgs:
            print(f"  warning: no image available for '{name}' - skipped")
            failures.append(name)
            continue
        for label, _img, stats in imgs:
            if stats is not None:
                print(f"  face '{label}': border color {stats.get('border')}, "
                      f"{stats['frac']:.1f}% of card negated, mask: {stats.get('mask')}")
        for _ in range(qty):
            entries.extend((label, img) for label, img, _stats in imgs)
        if not getattr(args, "related", False):
            continue
        for part in nb.related_parts(card):
            pid = part.get("id") or part.get("uri")
            if not pid or pid in related_seen:
                continue
            related_seen.add(pid)
            try:
                rel = nb.related_card(part)
            except SystemExit as e:
                print(f"  warning: related card '{part.get('name')}' of '{name}': {e}")
                continue
            print(f"  related: {rel.get('name')} ({rel.get('layout')}) "
                  f"-> {rel.get('set')}/{rel.get('collector_number')}")
            rimgs = nb.process_card(rel, ns)
            for label, _img, stats in rimgs:
                if stats is not None:
                    print(f"  related face '{label}': border color {stats.get('border')}, "
                          f"{stats['frac']:.1f}% of card negated, mask: {stats.get('mask')}")
            entries.extend((f"{label} (related)", img) for label, img, _ in rimgs)
    return entries, failures


def flatten(img):
    """RGBA -> RGB on white. The negated border is white, so the rounded
    corners flatten to white too (invisible on white paper); JPEG keeps the
    PDF small - the exact physical size is set at draw time, not via DPI."""
    if img.mode == "RGBA":
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.getchannel("A"))
        return bg
    return img.convert("RGB")


def build_pdf(entries, out_path, page_name, gap_mm, guides, backs=False, back_path=None,
              x_offset_mm=0.0, y_offset_mm=0.0, decklists=None):
    """Write the print-ready PDF: 3x3 grid of exactly 63x88 mm cards per page,
    centered, with `gap_mm` between cards and optional cut guides. With
    `backs`, a card-back page is added after each front page, mirrored
    left-right so duplex "flip on long edge" puts each back exactly behind
    its front. `x_offset_mm` / `y_offset_mm` shift content: with `backs`, only
    the back pages (to compensate imperfect double-sided printing); without
    `backs`, all pages. `decklists` is a list of decklist-card info dicts:
    decklists[i] takes the first slot (top-left) of page i+1, bottom-right
    aligned on it (overhanging into the left/top margins only); with `backs`,
    its back (art of that deck's first card, decklist["back"]) is at the
    mirrored slot of back page i+1. Cards are packed after them with no gaps.
    Returns (front_pages, total_pages)."""
    pw, ph = PAGE_SIZES[page_name]
    gap = gap_mm * mm
    x_off = x_offset_mm * mm
    y_off = y_offset_mm * mm
    grid_w = COLS * CARD_W + (COLS - 1) * gap
    grid_h = ROWS * CARD_H + (ROWS - 1) * gap
    if grid_w + abs(x_off) > pw or grid_h + abs(y_off) > ph:
        raise SystemExit(f"error: a {COLS}x{ROWS} grid of 63x88 mm cards with a "
                         f"{gap_mm} mm gap and offsets of {x_offset_mm} mm x / "
                         f"{y_offset_mm} mm y does not fit a {page_name} page")
    ox, oy = (pw - grid_w) / 2.0, (ph - grid_h) / 2.0
    if decklists:
        # the decklist card overhangs its slot by the full (DECKLIST - CARD)
        # toward the page margins (left on the front's top-left slot, right on
        # the back's mirrored top-right slot, top on both); the overhangs must
        # stay on the paper given the offsets
        over_x, over_y = DECKLIST_W - CARD_W, DECKLIST_H - CARD_H
        if (ox - over_x + min(0.0, x_off) < 0
                or ox + grid_w + over_x + max(0.0, x_off) > pw
                or oy + grid_h + over_y + max(0.0, y_off) > ph):
            raise SystemExit(f"error: the 65x95 mm decklist card overhanging its "
                             f"slot does not fit a {page_name} page with offsets "
                             f"of {x_offset_mm} mm x / {y_offset_mm} mm y")
    per_page = COLS * ROWS

    def slot_xy(col, row, dx=0.0, dy=0.0):   # top row first
        return (ox + col * (CARD_W + gap) + dx,
                oy + (ROWS - 1 - row) * (CARD_H + gap) + dy)

    c = pdfcanvas.Canvas(str(out_path), pagesize=PAGE_SIZES[page_name])
    c.setTitle(Path(out_path).stem)
    tmp = Path(tempfile.mkdtemp(prefix="deck_to_pdf_"))
    try:
        jpgs = {}   # (tag, id(image)) -> jpeg file: copies of one card share one image

        def jpeg_of(img, tag):
            key = (tag, id(img))
            if key not in jpgs:
                p = tmp / f"{tag}{len(jpgs):04d}.jpg"
                flatten(img).save(p, "JPEG", quality=92)
                jpgs[key] = p
            return jpgs[key]

        def draw_card(jpg, col, row, dx=0.0, dy=0.0):
            x, y = slot_xy(col, row, dx, dy)
            # exact physical size: width/height in points, image DPI ignored
            c.drawImage(str(jpg), x, y, width=CARD_W, height=CARD_H)

        def draw_guides(slots, dx=0.0, dy=0.0, deck_rect=None):
            # corner cut marks only: at every corner of every occupied card a
            # cross whose arms are 4 mm long (2 mm on each side of the corner).
            # An arm extends to the paper edge when no card blocks that
            # direction; if a card further away blocks, the arm ends at that
            # card's edge. Drawn after the images so the marks stay visible
            # over the white borders (gap=0). deck_rect (the decklist card,
            # bigger than its slot) gets crosses at its own corners, and no
            # mark is drawn through its interior.
            c.setStrokeColorRGB(0.5, 0.5, 0.5)
            c.setLineWidth(0.25)
            occupied = set(slots)
            arm = 2.0 * mm
            sx, sy = CARD_W + gap, CARD_H + gap
            corners = set()
            for col, row in occupied:
                x, y = slot_xy(col, row, dx, dy)
                corners.update(((x, y), (x + CARD_W, y),
                                (x, y + CARD_H), (x + CARD_W, y + CARD_H)))
            if deck_rect:
                dx0, dy0, dw, dh = deck_rect
                corners.update(((dx0, dy0), (dx0 + dw, dy0),
                                (dx0, dy0 + dh), (dx0 + dw, dy0 + dh)))

            def emit_h(cy, xa, xb):
                # drop the part of a horizontal arm that crosses the
                # decklist card's interior (its own edge marks are kept)
                if deck_rect and dy0 < cy < dy0 + dh:
                    if xa < dx0:
                        c.line(xa, cy, min(xb, dx0), cy)
                    if xb > dx0 + dw:
                        c.line(max(xa, dx0 + dw), cy, xb, cy)
                elif xb > xa:
                    c.line(xa, cy, xb, cy)

            def emit_v(cx, ya, yb):
                if deck_rect and dx0 < cx < dx0 + dw:
                    if ya < dy0:
                        c.line(cx, ya, cx, min(yb, dy0))
                    if yb > dy0 + dh:
                        c.line(cx, max(ya, dy0 + dh), cx, yb)
                elif yb > ya:
                    c.line(cx, ya, cx, yb)

            for cx, cy in corners:
                k = round((cx - ox - dx) / sx)      # vertical grid line, 0..COLS
                m = round((cy - oy - dy) / sy)      # horizontal grid line, 0..ROWS
                rows_adj = [r for r in (ROWS - 1 - m, ROWS - m) if 0 <= r < ROWS]
                cols_adj = [c for c in (k - 1, k) if 0 <= c < COLS]

                def h_end(direction):   # -1 = left, +1 = right
                    start = k - 1 if direction < 0 else k
                    for c in range(start, -1 if direction < 0 else COLS, direction):
                        if 0 <= c < COLS and any((c, r) in occupied for r in rows_adj):
                            if c == start:
                                return cx + direction * arm   # 2 mm onto the adjacent card
                            # stop at the blocking card's near edge
                            return ox + (c + 1) * sx + dx if direction < 0 else ox + c * sx + dx
                    return 0.0 if direction < 0 else pw           # paper edge

                def v_end(direction):   # -1 = down, +1 = up
                    start = ROWS - 1 - m if direction > 0 else ROWS - m
                    # row index decreases as y increases, hence -direction
                    for r in range(start, -1 if direction > 0 else ROWS, -direction):
                        if 0 <= r < ROWS and any((c, r) in occupied for c in cols_adj):
                            if r == start:
                                return cy + direction * arm   # 2 mm onto the adjacent card
                            # stop at the blocking card's near edge
                            if direction < 0:
                                return oy + (ROWS - 1 - r) * sy + CARD_H + dy
                            return oy + (ROWS - 1 - r) * sy + dy
                    return 0.0 if direction < 0 else ph           # paper edge

                emit_h(cy, h_end(-1), h_end(1))
                emit_v(cx, v_end(-1), v_end(1))

        back_img = Image.open(back_path) if backs else None
        back_jpg = jpeg_of(back_img, "back") if backs else None
        # with backs, the offsets compensate duplex misalignment: they shift the
        # back pages relative to the front pages; without backs, everything shifts
        front_dx = 0.0 if backs else x_off
        back_dx = x_off if backs else 0.0
        front_dy = 0.0 if backs else y_off
        back_dy = y_off if backs else 0.0
        # decklist cards take slot (0, 0) of the first len(decklists) pages.
        # They are 65x95 mm on a 63x88 mm slot, bottom-right aligned on it, so
        # they overhang into the left/top page margins only - never onto the
        # neighboring cards. All card images are packed after them, no gaps.
        items = [None] * (len(decklists or []) * per_page)
        for p_i, d in enumerate(decklists or []):
            items[p_i * per_page] = ("decklist", d)
        ei = 0
        for i in range(len(items)):
            if items[i] is None and ei < len(entries):
                items[i] = ("card", entries[ei])
                ei += 1
        items.extend(("card", e) for e in entries[ei:])
        front_pages = (len(items) + per_page - 1) // per_page
        for p_idx in range(front_pages):
            if p_idx:
                c.showPage()
            page_items = items[p_idx * per_page:(p_idx + 1) * per_page]
            slots = []
            deck_rect = None
            for i, item in enumerate(page_items):
                if item is None:
                    continue
                col, row = i % COLS, i // COLS
                slots.append((col, row))
                kind, payload = item
                if kind == "decklist":
                    x, y = slot_xy(col, row, front_dx, front_dy)
                    deck_rect = (x + CARD_W - DECKLIST_W, y,
                                 DECKLIST_W, DECKLIST_H)
                    draw_decklist_card(c, deck_rect, payload)
                else:
                    draw_card(jpeg_of(payload[1], "card"), col, row,
                              front_dx, front_dy)
            if guides:
                draw_guides(slots, front_dx, front_dy, deck_rect)
            if backs:
                # duplex "flip on long edge" mirrors the sheet left-right, so the
                # back of the front card at (col, row) goes to (COLS-1-col, row)
                c.showPage()
                back_deck_rect = None
                for i, item in enumerate(page_items):
                    if item is None:
                        continue
                    col, row = i % COLS, i // COLS
                    bcol, brow = COLS - 1 - col, row
                    kind, payload = item
                    if kind == "decklist":
                        x, y = slot_xy(bcol, brow, back_dx, back_dy)
                        # top-right slot: overhang into the right/top margins
                        back_deck_rect = (x, y, DECKLIST_W, DECKLIST_H)
                        art = payload.get("back")
                        if art is not None:
                            # mirrored, so the art reads correctly once the sheet
                            # is flipped on its long edge for duplex printing
                            c.saveState()
                            c.translate(back_deck_rect[0] + DECKLIST_W,
                                        back_deck_rect[1])
                            c.scale(-1, 1)
                            c.drawImage(ImageReader(art), 0, 0,
                                        DECKLIST_W, DECKLIST_H, mask="auto")
                            c.restoreState()
                        else:
                            c.drawImage(str(back_jpg), back_deck_rect[0],
                                        back_deck_rect[1],
                                        width=DECKLIST_W, height=DECKLIST_H)
                    else:
                        draw_card(back_jpg, bcol, brow, back_dx, back_dy)
                if guides:
                    draw_guides([(COLS - 1 - c, r) for c, r in slots],
                                back_dx, back_dy, back_deck_rect)
        c.save()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return front_pages, front_pages * (2 if backs else 1)


def main():
    p = argparse.ArgumentParser(
        prog="deck-to-pdf",
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("decklists", nargs="+", metavar="DECKLIST",
                   help="deck list file(s) in the Magic Arena export format ('-' for "
                        "stdin). Several files are combined into ONE PDF, packed with "
                        "no gaps; each gets its decklist card on the top-left slot of "
                        "its own page (pages 1..N)")
    p.add_argument("-o", "--output",
                   help="output PDF (default: <decklist>.pdf for a single input file, "
                        "deck.pdf otherwise)")
    p.add_argument("--page", choices=sorted(PAGE_SIZES), default="a4",
                   help="paper size of the PDF pages (default: a4)")
    p.add_argument("--gap", type=float, default=0.0,
                   help="gap between cards in mm (default: 0.0)")
    p.add_argument("--no-guides", action="store_true",
                   help="do not draw the corner cut marks on the cards")
    p.add_argument("--no-sideboard", action="store_true",
                   help="print only the main deck, skip the sideboard")
    p.add_argument("--related", action="store_true",
                   help="also add one copy of each card's related tokens / emblems "
                        "(the card's Scryfall all_parts) to the PDF")
    p.add_argument("--backs", action="store_true",
                   help="insert a card-back page (back.png next to this script) after "
                        "each front page, mirrored left-right for double-sided printing "
                        "with 'flip on long edge' - each back lands exactly behind its front")
    p.add_argument("--x-offset", type=float, default=0.0, metavar="MM",
                   help="horizontal offset in mm: with --backs, shifts only the card-back "
                        "pages relative to the fronts to compensate for imperfect "
                        "double-sided printing (positive = right); without --backs, "
                        "shifts all pages (default: 0.0)")
    p.add_argument("--y-offset", type=float, default=0.0, metavar="MM",
                   help="vertical offset in mm, same semantics as --x-offset "
                        "(positive = up) (default: 0.0)")
    nb.add_detection_args(p)
    args = p.parse_args()

    if args.output:
        out = Path(args.output)
    elif len(args.decklists) == 1 and args.decklists[0] != "-":
        out = Path(args.decklists[0]).with_suffix(".pdf")
    else:
        out = Path("deck.pdf")

    back_path = None
    if args.backs:
        back_path = Path(__file__).resolve().parent / "back.png"
        if not back_path.is_file():
            raise SystemExit(f"error: --backs needs back.png next to the script "
                             f"(not found: {back_path})")

    entries, failures, decklists = [], [], []
    for src_arg in args.decklists:
        if src_arg == "-":
            text = sys.stdin.read()
            title_default = out.stem
        else:
            src = Path(src_arg)
            if not src.is_file():
                raise SystemExit(f"error: no such file: {src}")
            text = src.read_text(encoding="utf-8")
            title_default = src.stem
        main_deck, sideboard, problems, meta = parse_decklist(text)
        for line in problems:
            print(f"warning: {src_arg}: unrecognized line skipped: {line!r}")
        deck = main_deck + ([] if args.no_sideboard else sideboard)
        if not deck:
            raise SystemExit(f"error: no cards found in {src_arg}")
        total = sum(q for _, q in deck)
        print(f"{src_arg}: {len(deck)} unique card(s), {total} card(s) in the list"
              + ("" if args.no_sideboard
                 else f" ({sum(q for _, q in sideboard)} in the sideboard)"))

        deck_entries, deck_failures = build_entries(deck, args)
        entries.extend(deck_entries)
        failures.extend(deck_failures)

        # decklist card: title/colors from the About block, filigrane symbol
        # from the colors, and with --backs the art of the first card as its back
        colors = parse_colors(meta.get("colors") or "")
        sym_name, slug, compose = decklist_symbol_spec(colors)
        dl = {
            "title": meta.get("name") or title_default,
            "colors": colors,
            "deck": main_deck,
            "sideboard": [] if args.no_sideboard else sideboard,
            "symbol": watermark(load_symbol(sym_name, slug, compose),
                                recolor=(sym_name != "colorpie")),
            "back": None,
        }
        if args.backs:
            first_card = nb.card_by_name(deck[0][0])
            dl["back"] = decklist_back(first_card, args)
            if dl["back"] is None:
                print(f"  warning: {src_arg}: no art found for the first card - the "
                      "decklist card's back falls back to the card back")
        decklists.append(dl)
        print(f"decklist card in the first slot of page {len(decklists)}: "
              f"'{dl['title']}' (colors {''.join(colors) or 'none'}, "
              f"symbol {sym_name}, 65x95 mm)")
    if not entries:
        raise SystemExit("error: no card could be resolved - nothing to print")

    front_pages, _ = build_pdf(entries, out, args.page, args.gap,
                               guides=not args.no_guides, backs=args.backs,
                               back_path=back_path, x_offset_mm=args.x_offset,
                               y_offset_mm=args.y_offset, decklists=decklists)
    print(f"done: {len(entries)} card image(s) + {len(decklists)} decklist card(s) "
          f"on {front_pages} {args.page} front page(s)"
          + (f" plus {front_pages} card-back page(s)" if args.backs else "")
          + f" ({COLS}x{ROWS} cards per page, each exactly 63x88 mm) -> {out}")
    print("print at 100% scale ('actual size'), not 'fit to page' - "
          "then every card measures 63x88 mm")
    if args.backs:
        print("print double-sided with 'flip on long edge': front and back pages "
              "alternate (page 1 fronts / page 2 their backs), so each card back "
              "lands exactly behind its front")
    if failures:
        print(f"warning: {len(failures)} card name(s) could not be resolved: "
              + ", ".join(failures))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
