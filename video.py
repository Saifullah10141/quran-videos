"""video.py - draw the frames and render the MP4 with FFmpeg.

Arabic and Urdu are drawn by a headless browser (Microsoft Edge, already on Windows):
browsers shape Arabic-script text correctly, so letters join, text runs right-to-left and
Quranic marks sit in the right place. Everything else (background, English, layout) is
drawn with Pillow.

For every verse:
  1. one or more PNG frames are drawn (Arabic, then Urdu, then English),
  2. FFmpeg turns them into a short clip whose length matches the recitation,
     with the audio and a gentle fade in / fade out.
The clips are then joined into a single 1920x1080 MP4 and verified.
"""

import base64
import html
import json
import logging
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

from audio import find_tool, probe_duration

log = logging.getLogger("video")

W, H = 1920, 1080
FPS = 25
CRF = 18            # lower = better quality / bigger file (18 is visually lossless-ish)
PRESET = "veryfast"  # slower presets make smaller files but take longer
LEAD_SECONDS = 0.7  # silence before the recitation starts
TAIL_SECONDS = 1.0  # silence at the very end of a verse
GAP_SECONDS = 0.8   # pause between the Arabic recitation and the Urdu translation audio
FADE_SECONDS = 0.5

GOLD = (224, 192, 104)
CREAM = (255, 248, 225)
MINT = (178, 228, 208)       # Urdu text
SOFT_WHITE = (230, 242, 238)  # English text
DIM = (150, 185, 175)

FONT_DIR = Path(__file__).parent / "fonts"
AMIRI_FILE = FONT_DIR / "AmiriQuran-Regular.ttf"
AMIRI_URLS = [
    "https://raw.githubusercontent.com/google/fonts/main/ofl/amiriquran/AmiriQuran-Regular.ttf",
    "https://github.com/google/fonts/raw/main/ofl/amiriquran/AmiriQuran-Regular.ttf",
]
URDU_FILE = FONT_DIR / "NotoNastaliqUrdu.ttf"
URDU_URLS = [
    "https://raw.githubusercontent.com/google/fonts/main/ofl/notonastaliqurdu/NotoNastaliqUrdu%5Bwght%5D.ttf",
    "https://github.com/google/fonts/raw/main/ofl/notonastaliqurdu/NotoNastaliqUrdu%5Bwght%5D.ttf",
]
ARABIC_FALLBACKS = [  # only used if Amiri Quran is unavailable
    "C:/Windows/Fonts/trado.ttf", "C:/Windows/Fonts/majalla.ttf",
    "C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
ENGLISH_CANDIDATES = [
    "C:/Windows/Fonts/georgia.ttf", "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
]
# CSS font lists. The downloaded font comes first; if it is missing the browser uses
# a Windows font ("Urdu Typesetting" is built into Windows 10/11).
ARABIC_STACK = 'AQ, "Traditional Arabic", "Segoe UI", serif'
URDU_STACK = ('UQ, "Noto Nastaliq Urdu", "Urdu Typesetting", "Jameel Noori Nastaleeq", '
              '"Segoe UI", Tahoma, serif')


class VideoError(Exception):
    """Raised when frames/video cannot be created or fail verification."""


# --------------------------------------------------------------------------
# Fonts
# --------------------------------------------------------------------------
def _download_font(target: Path, urls, what: str) -> bool:
    FONT_DIR.mkdir(exist_ok=True)
    for url in urls:
        try:
            log.info("Downloading the free %s font (one time only)...", what)
            r = requests.get(url, timeout=120)
            r.raise_for_status()
            if len(r.content) > 50_000:
                target.write_bytes(r.content)
                return True
        except requests.RequestException as e:
            log.warning("Font download failed: %s", e)
    return False


def ensure_arabic_font() -> str:
    """Return the Arabic font path, downloading Amiri Quran once if needed."""
    if AMIRI_FILE.exists() and AMIRI_FILE.stat().st_size > 50_000:
        return str(AMIRI_FILE)
    if _download_font(AMIRI_FILE, AMIRI_URLS, "Amiri Quran"):
        return str(AMIRI_FILE)
    for path in ARABIC_FALLBACKS:
        if Path(path).exists():
            log.warning("Using fallback Arabic font %s - Quranic marks may look worse. "
                        "Download AmiriQuran-Regular.ttf into the 'fonts' folder for best results.", path)
            return path
    raise VideoError("No Arabic font found. Put AmiriQuran-Regular.ttf in the 'fonts' folder "
                     "(free: https://fonts.google.com/specimen/Amiri+Quran).")


def ensure_urdu_font():
    """Return the Urdu (Nastaliq) font path, or None to use the fonts built into Windows."""
    if URDU_FILE.exists() and URDU_FILE.stat().st_size > 50_000:
        return str(URDU_FILE)
    if _download_font(URDU_FILE, URDU_URLS, "Noto Nastaliq Urdu"):
        return str(URDU_FILE)
    log.warning("Could not download the Urdu font; using the Urdu font that comes with Windows.")
    return None


def find_english_font() -> str:
    for path in ENGLISH_CANDIDATES:
        if Path(path).exists():
            return path
    raise VideoError("No English font found (expected Georgia/Segoe UI/Arial on Windows).")


# --------------------------------------------------------------------------
# Arabic-script text via a headless browser
# --------------------------------------------------------------------------
def find_browser() -> str:
    """Locate Microsoft Edge (preinstalled on Windows 10/11) or Google Chrome."""
    candidates = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
        base = os.environ.get(env)
        if base:
            candidates += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                           Path(base) / "Google/Chrome/Application/chrome.exe"]
    for name in ("msedge", "chrome", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for path in candidates:
        if path.exists():
            return str(path)
    raise VideoError("Microsoft Edge or Google Chrome is needed to draw the Arabic text, "
                     "but neither was found. Install one of them and run again.")


class ShapedText:
    """Measures and draws Arabic-script text (Arabic, Urdu) with a headless browser.

    Text is drawn white-on-black; that image is used as a mask so Pillow can paint it
    in any colour.
    """

    REF = 100  # words are measured once at this font size, then scaled

    def __init__(self, font_path, work_dir: Path, face: str, family: str,
                 line_height: float, baseline_shift: float):
        self.dir = Path(work_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.browser = find_browser()
        self.family = family
        self.line_height = line_height
        self.baseline_shift = baseline_shift  # baseline sits this fraction of the size below a line's centre
        self.font_css = ""
        if font_path:
            data = base64.b64encode(Path(font_path).read_bytes()).decode("ascii")
            self.font_css = ("@font-face{font-family:" + face + ";src:url(data:font/ttf;base64," + data +
                             ") format('truetype');font-weight:100 900;}")
        self.load_expr = json.dumps("100px " + family)
        self.widths = {}      # word -> advance width at REF size
        self.metrics = None   # (ascent, descent) in font sizes
        self._count = 0

    # -- running the browser -------------------------------------------
    def _browser(self, extra_args, page: Path):
        cmd = [self.browser, "--headless", "--disable-gpu", "--no-first-run", "--disable-extensions",
               "--hide-scrollbars", "--force-device-scale-factor=1", "--virtual-time-budget=8000",
               f"--user-data-dir={(self.dir / 'browser_profile').resolve()}"]
        if os.name != "nt":   # Linux servers (GitHub Actions, Docker): no sandbox / small /dev/shm
            cmd += ["--no-sandbox", "--disable-dev-shm-usage"]
        cmd += extra_args + [page.resolve().as_uri()]
        try:
            return subprocess.run(cmd, capture_output=True, timeout=180)
        except subprocess.TimeoutExpired:
            raise VideoError("The browser did not finish drawing text (timed out). "
                             "Close all Edge/Chrome windows and try again.")

    def _write_page(self, body: str, width: int, height: int) -> Path:
        self._count += 1
        page = self.dir / f"page{self._count}.html"
        page.write_text(
            '<!doctype html><html lang="ar"><head><meta charset="utf-8"><style>' + self.font_css +
            f"html,body{{margin:0;padding:0;background:#000;width:{width}px;height:{height}px;overflow:hidden}}"
            "body{visibility:hidden}"
            ".l{position:absolute;white-space:pre;color:#fff;direction:rtl;"
            f"font-family:{self.family};line-height:{self.line_height};transform:translate(-50%,-50%)}}"
            "</style></head><body>" + body + "</body></html>", encoding="utf-8")
        return page

    # -- measuring -----------------------------------------------------
    def prepare(self, words):
        """Measure every word (and the space) not measured yet, in one browser run."""
        new = sorted({w for w in words if w not in self.widths} | ({" "} - set(self.widths)))
        if not new and self.metrics:
            return
        span_css = json.dumps("position:absolute;white-space:pre;direction:rtl;font:100px " + self.family)
        script = (
            "<script>var WORDS=" + json.dumps(new) + ";"
            "document.fonts.load(" + self.load_expr + ").then(function(){"
            "var out=[];for(var i=0;i<WORDS.length;i++){var s=document.createElement('span');"
            "s.style.cssText=" + span_css + ";"
            "s.textContent=WORDS[i];document.body.appendChild(s);out.push(s.getBoundingClientRect().width);}"
            "var m=document.createElement('canvas').getContext('2d');m.font=" + self.load_expr + ";"
            "var t=m.measureText('\\u0627');"
            "var pre=document.createElement('pre');pre.id='result';"
            "pre.textContent=JSON.stringify({w:out,a:t.fontBoundingBoxAscent,d:t.fontBoundingBoxDescent});"
            "document.body.appendChild(pre);});</script>")
        page = self._write_page(script, 1400, 400)
        r = self._browser(["--dump-dom"], page)
        text = r.stdout.decode("utf-8", errors="replace")
        match = re.search(r'<pre id="result">(.*?)</pre>', text, re.S)
        if not match:
            raise VideoError("The browser could not measure the text (font failed to load?).\n"
                             + r.stderr.decode("utf-8", errors="replace")[-500:])
        data = json.loads(html.unescape(match.group(1)))
        for word, width in zip(new, data["w"]):
            self.widths[word] = width
        self.metrics = (data["a"] / 100.0, data["d"] / 100.0)

    def width(self, text: str, size: int) -> float:
        words = text.split()
        self.prepare(words)
        total = sum(self.widths[w] for w in words) + self.widths[" "] * (len(words) - 1)
        return total * size / self.REF * 1.02 + 0.02 * size  # tiny safety margin

    # -- drawing -------------------------------------------------------
    def draw_lines(self, lines, size, centres_y, x_centre=W // 2) -> Image.Image:
        """Draw centred lines; returns a white-on-black 'L' mask of the whole frame."""
        self.prepare([])
        asc, desc = self.metrics
        divs = []
        for text, cy in zip(lines, centres_y):
            baseline = cy + self.baseline_shift * size
            centre_of_box = baseline - (asc - desc) / 2 * size  # baseline = box centre + (asc-desc)/2
            divs.append(f'<div class="l" style="left:{x_centre}px;top:{centre_of_box:.1f}px;'
                        f'font-size:{int(size)}px">{html.escape(text)}</div>')
        script = ("<script>document.fonts.load(" + self.load_expr + ").then(function(){"
                  "document.body.style.visibility='visible';});</script>")
        page = self._write_page("".join(divs) + script, W, H)
        shot = self.dir / f"shot{self._count}.png"
        shot.unlink(missing_ok=True)
        r = self._browser([f"--screenshot={shot.resolve()}", f"--window-size={W},{H}"], page)
        if not shot.exists():
            raise VideoError("The browser did not produce an image.\n" + r.stderr.decode("utf-8", errors="replace")[-500:])
        with Image.open(shot) as im:
            mask = Image.new("L", (W, H), 0)
            mask.paste(im.convert("L").crop((0, 0, W, H)), (0, 0))  # pad/crop to exactly 1920x1080
        if not mask.getbbox():
            raise VideoError("The browser drew no text (the font did not load).")
        return mask


# --------------------------------------------------------------------------
# Text layout
# --------------------------------------------------------------------------
def wrap_words(words, measure, max_width):
    lines, current = [], []
    for word in words:
        trial = " ".join(current + [word])
        if current and measure(trial) > max_width:
            lines.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        lines.append(" ".join(current))
    return lines


def fit_text(words, measure, sizes, box_w, box_h, line_factor):
    """Largest size at which the wrapped text fits the box -> (size, lines, line_h), else None."""
    for size in sizes:
        lines = wrap_words(words, lambda t: measure(t, size), box_w)
        line_h = size * line_factor
        if len(lines) * line_h <= box_h:
            return size, lines, line_h
    return None


PUNCTUATION = ",;:.!?\u060c\u061b\u061f\u06d4"  # latin + Arabic/Urdu comma, semicolon, ?, full stop


def split_words(words, parts, snap=False):
    """Split a word list into `parts` chunks of similar length.

    With snap=True the cut moves to a nearby punctuation mark if there is one.
    """
    n = len(words)
    cuts = [round(n * i / parts) for i in range(parts + 1)]
    if snap:
        window = max(2, n // (parts * 5))
        for i in range(1, parts):
            for off in sorted(range(-window, window + 1), key=abs):
                j = cuts[i] + off
                if cuts[i - 1] < j < n and words[j - 1][-1:] in PUNCTUATION:
                    cuts[i] = j
                    break
    return [words[cuts[i]:cuts[i + 1]] for i in range(parts)]


def ar_tokens(text: str) -> list:
    """Split Arabic text into words, keeping stop signs (waqf marks such as ۚ) and other
    stand-alone marks together with the word they belong to, so a line can never break
    between a word and its sign."""
    tokens, pending = [], ""
    for tok in text.split():
        if all(unicodedata.category(c)[0] in "MS" for c in tok):   # only marks / symbols
            if tokens:
                tokens[-1] += " " + tok
            else:
                pending = tok          # e.g. the sign at the very start of a verse
        else:
            tokens.append((pending + " " + tok) if pending else tok)
            pending = ""
    if pending:
        tokens.append(pending)
    return tokens


def letter_count(text: str) -> int:
    return sum(1 for c in text if c != " " and not unicodedata.category(c).startswith("M")) or 1


# --------------------------------------------------------------------------
# Frame drawing
# --------------------------------------------------------------------------
TEXT_W = 1560
PANEL = (150, 208, W - 150, 985)         # rounded panel that holds the verse
TOP, BOTTOM, GAP = 273, 968, 44         # vertical space for the text blocks / space between them
AR_SIZES = list(range(100, 55, -4))
UR_SIZES = list(range(58, 33, -2))
EN_SIZES = list(range(46, 27, -2))
AR_LINE, UR_LINE, EN_LINE = 1.85, 2.05, 1.38


def make_layout(show_urdu: bool, show_english: bool) -> dict:
    """Vertical boxes (y0, y1) for each text block and the y of the dividers between them."""
    blocks = ["ar"] + (["ur"] if show_urdu else []) + (["en"] if show_english else [])
    weights = {1: {"ar": 1.0},
               2: {"ar": 0.62, "ur": 0.38, "en": 0.38},
               3: {"ar": 0.45, "ur": 0.31, "en": 0.24}}[len(blocks)]
    free = BOTTOM - TOP - GAP * (len(blocks) - 1)
    layout, y, dividers = {}, TOP, []
    for i, name in enumerate(blocks):
        height = free * weights[name]
        layout[name] = (y, y + height)
        y += height
        if i < len(blocks) - 1:
            dividers.append(y + GAP / 2)
            y += GAP
    layout["dividers"] = dividers
    return layout


def _star(draw, cx, cy, r, color):
    """Eight-pointed star (two overlapping squares)."""
    import math
    for start in (0, 45):
        pts = [(cx + r * math.cos(math.radians(start + 90 * k)),
                cy + r * math.sin(math.radians(start + 90 * k))) for k in range(4)]
        draw.line(pts + [pts[0]], fill=color, width=2)


def make_background() -> Image.Image:
    """Deep green gradient with a subtle geometric star pattern."""
    top, bottom = (13, 74, 61), (4, 28, 24)
    mask = Image.linear_gradient("L").resize((W, H))
    img = Image.composite(Image.new("RGB", (W, H), bottom), Image.new("RGB", (W, H), top), mask)
    img = img.convert("RGBA")
    pattern = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(pattern)
    step = 160
    for gy in range(-1, H // step + 2):
        for gx in range(-1, W // step + 2):
            _star(d, gx * step, gy * step, 62, (212, 175, 55, 40))
            _star(d, gx * step + step / 2, gy * step + step / 2, 30, (212, 175, 55, 34))
    img = Image.alpha_composite(img, pattern)
    vignette = Image.radial_gradient("L").resize((W, H)).point(lambda v: int(v * 0.8))
    img = Image.composite(Image.new("RGBA", (W, H), (0, 0, 0, 255)), img, vignette)
    return img


class FrameRenderer:
    def __init__(self, arabic_font: str, english_font: str, work_dir: Path,
                 show_urdu: bool = True, show_english: bool = True, urdu_font=None):
        self.ar_path, self.en_path = arabic_font, english_font
        self.show_urdu, self.show_english = show_urdu, show_english
        self.layout = make_layout(show_urdu, show_english)
        self.solo_layout = make_layout(False, False)   # Arabic alone: uses the whole panel
        work_dir = Path(work_dir)
        self.arabic = ShapedText(arabic_font, work_dir / "ar", "AQ", ARABIC_STACK, 1.8, 0.30)
        self.urdu = (ShapedText(urdu_font, work_dir / "ur", "UQ", URDU_STACK, 2.2, 0.20)
                     if show_urdu else None)
        self._en_fonts = {}
        self._header_cache = {}
        self._mask_cache = {}
        self.background = make_background()

    def en_font(self, size):
        if size not in self._en_fonts:
            self._en_fonts[size] = ImageFont.truetype(self.en_path, size)
        return self._en_fonts[size]

    def check_glyphs(self, ayat):
        """Refuse to continue if the Arabic font cannot draw every character.

        A missing glyph would show up as an empty box, i.e. a damaged Quran text.
        (Letter shapes - initial/medial/final forms - are made by the font's own
        OpenType rules, so only the plain Unicode characters need to exist.)
        """
        font = ImageFont.truetype(self.ar_path, 48, layout_engine=ImageFont.Layout.BASIC)
        notdef = font.getmask("\uFFFF")
        notdef_sig = (notdef.size, bytes(notdef))
        chars = set()
        for a in ayat:
            chars |= set(a["arabic"]) | set(a["surah_name_ar"]) | set(a.get("title_ar", ""))
        chars = {c for c in chars if not c.isspace() and unicodedata.category(c) != "Cf"}
        missing = []
        for ch in sorted(chars):
            m = font.getmask(ch)
            if (m.size, bytes(m)) == notdef_sig:
                missing.append(f"U+{ord(ch):04X}")
        if missing:
            raise VideoError(
                "The Arabic font is missing characters needed for this text: "
                + ", ".join(missing) + ".\nUse the Amiri Quran font: put AmiriQuran-Regular.ttf "
                "in the 'fonts' folder (free from fonts.google.com/specimen/Amiri+Quran).")

    # -- fitting -------------------------------------------------------
    def _fit(self, kind, words, box=None):
        y0, y1 = box or self.layout[kind]
        if kind == "ar":
            return fit_text(words, self.arabic.width, AR_SIZES, TEXT_W, y1 - y0, AR_LINE)
        if kind == "ur":
            return fit_text(words, self.urdu.width, UR_SIZES, TEXT_W, y1 - y0, UR_LINE)
        return fit_text(words, lambda t, size: self.en_font(size).getlength(t), EN_SIZES,
                        TEXT_W, y1 - y0, EN_LINE)

    def _kinds(self):
        return ["ar"] + (["ur"] if self.show_urdu else []) + (["en"] if self.show_english else [])

    def paginate(self, ayah: dict):
        """Split a verse into pages (dicts with 'ar', 'ur', 'en'); short verses are one page."""
        key = {"ar": "arabic", "ur": "urdu", "en": "english"}
        words = {k: (ar_tokens if k == "ar" else str.split)(ayah[key[k]]) for k in self._kinds()}
        self.arabic.prepare(words["ar"])
        if self.show_urdu:
            self.urdu.prepare(words["ur"])
        for parts in range(1, 80):
            chunks = {k: split_words(w, parts, snap=(k != "ar")) for k, w in words.items()}
            pages = [{k: " ".join(chunks[k][i]) for k in chunks} for i in range(parts)]
            if all(self._fit(k, p[k].split()) for p in pages for k in p):
                return pages
        raise VideoError(f"Verse {ayah['surah']}:{ayah['ayah']} is too long to fit on screen.")

    # -- drawing -------------------------------------------------------
    def _header_mask(self, name_ar):
        if name_ar not in self._header_cache:
            self._header_cache[name_ar] = self.arabic.draw_lines([name_ar], 62, [100])
        return self._header_cache[name_ar]

    def _mask(self, engine, lines, size, centres):
        """Draw (or reuse) a text mask; the 'Arabic only' and 'with translation' frames share it."""
        key = (id(engine), tuple(lines), size, tuple(round(c) for c in centres))
        if key not in self._mask_cache:
            self._mask_cache[key] = engine.draw_lines(lines, size, centres)
        return self._mask_cache[key]

    @staticmethod
    def _centres(box, count, line_h):
        first = (box[0] + box[1]) / 2 - count * line_h / 2 + line_h / 2
        return [first + i * line_h for i in range(count)]

    def render_page(self, ayah, page_text, page, pages, pos, total, out_path, reveal=True):
        """reveal=False draws the verse in Arabic only (translations are shown in a later frame)."""
        img = self.background.copy()
        panel = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(panel)
        pd.rounded_rectangle(PANEL, radius=28, fill=(2, 22, 19, 120), outline=GOLD + (150,), width=2)
        pd.rounded_rectangle((36, 36, W - 36, H - 36), radius=18, outline=GOLD + (170,), width=3)
        img = Image.alpha_composite(img, panel)

        # header: surah name in Arabic (browser) + English title
        # (a Bismillah intro shows the name of the surah it opens)
        intro = bool(ayah.get("is_bismillah"))
        img.paste(GOLD, mask=self._header_mask(ayah.get("title_ar") or ayah["surah_name_ar"]))

        # Arabic verse
        # (while only the Arabic is shown it is larger and centred in the whole panel;
        #  when the translations appear it moves up to make room for them)
        box = self.layout["ar"] if reveal else self.solo_layout["ar"]
        size, lines, line_h = self._fit("ar", ar_tokens(page_text["ar"]), box)
        img.paste(CREAM, mask=self._mask(
            self.arabic, lines, size, self._centres(box, len(lines), line_h)))

        # Urdu translation
        if self.show_urdu and reveal:
            size, lines, line_h = self._fit("ur", page_text["ur"].split())
            img.paste(MINT, mask=self._mask(
                self.urdu, lines, size, self._centres(self.layout["ur"], len(lines), line_h)))

        d = ImageDraw.Draw(img)
        if intro:
            title = f"Surah {ayah['title_en']}  \u2022  Bismillah"
        else:
            title = f"Surah {ayah['surah_name_en']}  \u2022  Ayah {ayah['ayah']} of {ayah['ayat_in_surah']}"
        d.text((W / 2, 162), title, font=self.en_font(34), fill=SOFT_WHITE, anchor="mm")

        # ornamental dividers
        for y in (self.layout["dividers"] if reveal else []):
            d.line((W / 2 - 330, y, W / 2 - 24, y), fill=GOLD, width=2)
            d.line((W / 2 + 24, y, W / 2 + 330, y), fill=GOLD, width=2)
            d.polygon([(W / 2, y - 10), (W / 2 + 10, y), (W / 2, y + 10), (W / 2 - 10, y)], fill=GOLD)

        # English translation
        if self.show_english and reveal:
            size, lines, line_h = self._fit("en", page_text["en"].split())
            font = self.en_font(size)
            for line, y in zip(lines, self._centres(self.layout["en"], len(lines), line_h)):
                d.text((W / 2, y), line, font=font, fill=SOFT_WHITE, anchor="mm")

        # footer
        footer = "Bismillah" if intro else f"Verse {pos} / {total}"
        if pages > 1:
            footer += f"   \u2022   part {page} / {pages}"
        d.text((W / 2, 1014), footer, font=self.en_font(28), fill=DIM, anchor="mm")

        img.convert("RGB").save(out_path)


# --------------------------------------------------------------------------
# FFmpeg
# --------------------------------------------------------------------------
def run_ffmpeg(args):
    cmd = [find_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y"] + [str(a) for a in args]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise VideoError("FFmpeg failed:\n" + r.stderr[-1500:])
    return r.stderr


def _q(path: Path) -> str:
    """Quote a path for an FFmpeg concat list file."""
    return "'" + path.resolve().as_posix().replace("'", "'\\''") + "'"


def build_clip(renderer, ayah, mp3: Path, tr_mp3, idx, pos, total, work: Path) -> tuple:
    """Create the clip for one verse. Returns (clip_path, clip_seconds).

    Without tr_mp3: Arabic recitation, everything on screen from the start.
    With tr_mp3   : Arabic recitation (Arabic text only), a short pause, then the Urdu
                    translation audio while the Urdu + English text appear.
    """
    rec_len = probe_duration(mp3)
    if rec_len <= 0.5:
        raise VideoError(f"Audio for {ayah['surah']}:{ayah['ayah']} is unreadable.")
    tr_len = probe_duration(tr_mp3) if tr_mp3 else 0.0
    if tr_mp3 and tr_len <= 0.3:
        raise VideoError(f"Translation audio for {ayah['surah']}:{ayah['ayah']} is unreadable.")

    pages = renderer.paginate(ayah)
    ar_weights = [letter_count(p["ar"]) for p in pages]
    rec_parts = [rec_len * w / sum(ar_weights) for w in ar_weights]
    rec_parts[0] += LEAD_SECONDS
    if tr_mp3:
        rec_parts[-1] += GAP_SECONDS
        ur_weights = [letter_count(p["ur"]) for p in pages]
        tr_parts = [tr_len * w / sum(ur_weights) for w in ur_weights]
        tr_parts[-1] += TAIL_SECONDS
        sequence = ([(p, i, False, d) for i, (p, d) in enumerate(zip(pages, rec_parts), 1)] +
                    [(p, i, True, d) for i, (p, d) in enumerate(zip(pages, tr_parts), 1)])
        clip_len = LEAD_SECONDS + rec_len + GAP_SECONDS + tr_len + TAIL_SECONDS
    else:
        rec_parts[-1] += TAIL_SECONDS
        sequence = [(p, i, True, d) for i, (p, d) in enumerate(zip(pages, rec_parts), 1)]
        clip_len = LEAD_SECONDS + rec_len + TAIL_SECONDS

    tag = f"{idx:03d}_{ayah['surah']:03d}_{ayah['ayah']:03d}"   # idx keeps clips unique
    lines = []
    frame = None
    for page_text, i, reveal, dur in sequence:
        frame = work / f"frame_{tag}_{i}_{'B' if reveal else 'A'}.png"
        renderer.render_page(ayah, page_text, i, len(pages), pos, total, frame, reveal)
        lines += [f"file {_q(frame)}", f"duration {dur:.3f}"]
    lines.append(f"file {_q(frame)}")  # FFmpeg needs the last file repeated
    list_file = work / f"frames_{tag}.txt"
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    lead_ms = int(LEAD_SECONDS * 1000)
    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    video_graph = (f"[0:v]fps={FPS},scale={W}:{H},format=yuv420p,"
                   f"fade=t=in:st=0:d={FADE_SECONDS},fade=t=out:st={clip_len - FADE_SECONDS:.3f}:d={FADE_SECONDS}[v];")
    inputs = ["-f", "concat", "-safe", "0", "-i", list_file, "-i", mp3]
    if tr_mp3:
        audio_graph = (f"[1:a]{fmt},adelay={lead_ms}|{lead_ms},apad=pad_dur={GAP_SECONDS}[a1];"
                       f"[2:a]{fmt},apad=pad_dur={TAIL_SECONDS}[a2];"
                       "[a1][a2]concat=n=2:v=0:a=1[a]")
        inputs += ["-i", tr_mp3]
    else:
        audio_graph = f"[1:a]{fmt},adelay={lead_ms}|{lead_ms},apad[a]"
    clip = work / f"clip_{tag}.mp4"
    run_ffmpeg(inputs + ["-filter_complex", video_graph + audio_graph, "-map", "[v]", "-map", "[a]",
                         "-c:v", "libx264", "-preset", PRESET, "-crf", CRF, "-tune", "stillimage",
                         "-pix_fmt", "yuv420p", "-r", FPS,
                         "-c:a", "aac", "-b:a", "192k", "-ar", 44100, "-ac", 2,
                         "-t", f"{clip_len:.3f}", clip])
    return clip, clip_len


def build_video(ayat, audio_files, tr_audio_files, out_path: Path, work: Path,
                show_urdu: bool = True, show_english: bool = True) -> float:
    """Render all verses into out_path. Returns the expected duration in seconds."""
    work.mkdir(parents=True, exist_ok=True)
    renderer = FrameRenderer(ensure_arabic_font(), find_english_font(), work / "text",
                             show_urdu, show_english, ensure_urdu_font() if show_urdu else None)
    renderer.check_glyphs(ayat)
    clips, expected = [], 0.0
    tr_audio_files = tr_audio_files or [None] * len(ayat)
    total = sum(1 for a in ayat if not a.get("is_bismillah"))   # a Bismillah intro is not counted as a verse
    pos = 0
    for idx, (ayah, mp3, tr_mp3) in enumerate(zip(ayat, audio_files, tr_audio_files), 1):
        if ayah.get("is_bismillah"):
            log.info("Rendering the Bismillah that opens surah %d ...", ayah["of_surah"])
        else:
            pos += 1
            log.info("Rendering verse %d/%d (%d:%d)...", pos, total, ayah["surah"], ayah["ayah"])
        clip, seconds = build_clip(renderer, ayah, mp3, tr_mp3, idx, pos, total, work)
        clips.append(clip)
        expected += seconds

    list_file = work / "clips.txt"
    list_file.write_text("".join(f"file {_q(c)}\n" for c in clips), encoding="utf-8")
    log.info("Joining clips...")
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy",
                "-movflags", "+faststart", "-f", "mp4", out_path])
    return expected


def verify_video(path: Path, expected_seconds: float = None) -> None:
    """Raise VideoError unless the MP4 is complete, 1080p, has audio and decodes cleanly."""
    if not path.exists() or path.stat().st_size < 10_000:
        raise VideoError("Video file is missing or too small.")
    r = subprocess.run(
        [find_tool("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        info = json.loads(r.stdout)
        streams = {s["codec_type"]: s for s in info["streams"]}
        duration = float(info["format"]["duration"])
    except (ValueError, KeyError):
        raise VideoError("Video could not be read by ffprobe.")
    v = streams.get("video")
    if not v or (v["width"], v["height"]) != (W, H):
        raise VideoError(f"Video is not {W}x{H}.")
    if "audio" not in streams:
        raise VideoError("Video has no audio track.")
    if expected_seconds is not None and abs(duration - expected_seconds) > 1.5:
        raise VideoError(f"Video length {duration:.1f}s differs from expected {expected_seconds:.1f}s.")
    # full decode test: any error text means the file is damaged
    err = run_ffmpeg(["-i", path, "-f", "null", "-"])
    if err.strip():
        raise VideoError("Video failed the decode test:\n" + err[-500:])
    log.info("Verified: %dx%d, %.1f s, %.1f MB", W, H, duration, path.stat().st_size / 1e6)
