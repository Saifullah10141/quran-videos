"""Quran Daily 5 Ayat - makes 1080p MP4 videos with Arabic, Urdu and English text + recitation.

Usage:
    python main.py                          next 5 verses (as many times a day as you like)
    python main.py --count 10               next 10 verses
    python main.py --surah 2 --ayat 255     one specific verse (Surah 2, Ayah 255)
    python main.py --surah 2 --ayat 255-260 a range of verses
    python main.py --surah 112              a whole surah
    python main.py --daily                  next 5 verses, but only once per day (for Task Scheduler)
    python main.py --check                  test FFmpeg, fonts, browser, internet; draws preview images

"Next 5 verses" continues where the last such video stopped. Videos made with --surah/--ayat
are extra: they never change that saved position.
"""

import argparse
import json
import logging
import os
import shutil
import sys
from datetime import date
from pathlib import Path

import requests

import audio
import quran
import video

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
VIDEO_DIR = BASE / "videos"
CACHE_DIR = BASE / "cache"
WORK_DIR = BASE / "work"

DEFAULTS = {
    "next_ayah": 1,
    "last_video_date": None,
    "last_video_file": None,
    "ayat_per_video": 5,
    "show_urdu": True,
    "show_english": True,
    "urdu_audio": True,
    "arabic_edition": "quran-uthmani",
    "urdu_edition": "ur.jalandhry",
    "translation_edition": "en.sahih",
    "audio_urls": [
        "https://cdn.islamic.network/quran/audio/128/ar.alafasy/{abs}.mp3",
        "https://everyayah.com/data/Alafasy_128kbps/{s3}{a3}.mp3",
    ],
    "urdu_audio_urls": [
        "https://everyayah.com/data/translations/urdu_shamshad_ali_khan_46kbps/{s3}{a3}.mp3",
    ],
}

log = logging.getLogger("main")


# --------------------------------------------------------------------------
# Config / progress (one small JSON file, written safely)
# --------------------------------------------------------------------------
def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except ValueError:
            sys.exit("config.json is damaged (invalid JSON). Fix it or delete it to start over.")
    return cfg


def save_config(cfg: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)  # atomic: the file is never half-written


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def editions(cfg: dict) -> dict:
    return {"ar": cfg["arabic_edition"],
            "en": cfg["translation_edition"] if cfg["show_english"] else None,
            "ur": cfg["urdu_edition"] if cfg["show_urdu"] else None}


def ref(ayah: dict) -> str:
    return f"S{ayah['surah']:03d}A{ayah['ayah']:03d}"


def name_suffix(cfg: dict) -> str:
    """Different text combinations get different file names, so they never overwrite each other."""
    return ("_AR" + ("-UR" if cfg["show_urdu"] else "") + ("-EN" if cfg["show_english"] else "")
            + ("_UrduAudio" if urdu_audio_on(cfg) else ""))


def urdu_audio_on(cfg: dict) -> bool:
    """The Urdu translation is spoken only when its text is shown too."""
    return bool(cfg["show_urdu"] and cfg["urdu_audio"])


def with_bismillah(verses: list, cfg: dict) -> list:
    """Put the Bismillah in front of the first verse of every surah except Al-Fatihah and At-Tawbah.

    * Al-Fatihah: its verse 1 IS the Bismillah (that is how the text and audio sources number it).
    * At-Tawbah (9) has no Bismillah.
    The added Bismillah is not a numbered verse: it is not counted in "5 verses" or in the
    "Verse x / y" counter. Its text, recitation and translation are those of verse 1:1.
    """
    items, source = [], None
    for v in verses:
        if v["ayah"] == 1 and v["surah"] not in (1, 9):
            source = source or quran.fetch_ayah(1, editions(cfg), CACHE_DIR / "text")
            items.append(dict(source, is_bismillah=True, of_surah=v["surah"],
                              title_ar=v["surah_name_ar"], title_en=v["surah_name_en"]))
        items.append(v)
    return items


def parse_ayat(text: str, surah: int) -> tuple:
    """'255' -> (255, 255); '255-260' -> (255, 260); None -> the whole surah."""
    if not 1 <= surah <= 114:
        raise quran.QuranError(f"Surah number must be 1..114, not {surah}.")
    count = quran.AYAT_PER_SURAH[surah - 1]
    if text is None:
        return 1, count
    try:
        parts = [int(p) for p in text.replace(" ", "").split("-")]
        if len(parts) not in (1, 2):
            raise ValueError
    except ValueError:
        raise quran.QuranError(f"--ayat must look like 255 or 255-260, not '{text}'.")
    first, last = parts[0], parts[-1]
    if not 1 <= first <= last <= count:
        raise quran.QuranError(f"Surah {surah} has {count} ayat; '{text}' is not a valid range.")
    return first, last


def make_video(cfg: dict, first: int, count: int, reuse_existing: bool) -> tuple:
    """Build (or reuse) the video for verses first..first+count-1.

    Returns (video_path, number_of_the_verse_after_the_last_one).
    """
    log.info("Fetching verses %d to %d ...", first, first + count - 1)
    verses = [quran.fetch_ayah(n, editions(cfg), CACHE_DIR / "text") for n in range(first, first + count)]
    ayat = with_bismillah(verses, cfg)   # verses plus the Bismillah that opens each surah
    out = VIDEO_DIR / f"Quran_{ref(verses[0])}_to_{ref(verses[-1])}{name_suffix(cfg)}.mp4"
    VIDEO_DIR.mkdir(exist_ok=True)

    # If this exact video already exists and is valid (e.g. the PC crashed right before
    # progress was saved), reuse it instead of creating a duplicate.
    if reuse_existing:
        try:
            video.verify_video(out)
            log.info("Found an existing valid video: %s", out.name)
            return out, first + count
        except (video.VideoError, audio.AudioError):
            out.unlink(missing_ok=True)

    if len(ayat) > len(verses):
        log.info("Adding the Bismillah before %d surah(s) that start in this video.", len(ayat) - len(verses))
    log.info("Downloading recitation audio ...")
    mp3s = [audio.download_ayah_audio(a, cfg["audio_urls"], CACHE_DIR / "audio") for a in ayat]
    tr_mp3s = None
    if urdu_audio_on(cfg):
        log.info("Downloading Urdu translation audio ...")
        tr_mp3s = [audio.download_ayah_audio(a, cfg["urdu_audio_urls"], CACHE_DIR / "audio", kind="tr_ur")
                   for a in ayat]

    shutil.rmtree(WORK_DIR, ignore_errors=True)
    tmp_out = WORK_DIR / "output.mp4"
    expected = video.build_video(ayat, mp3s, tr_mp3s, tmp_out, WORK_DIR, cfg["show_urdu"], cfg["show_english"])
    video.verify_video(tmp_out, expected)           # verify BEFORE publishing the file
    os.replace(tmp_out, out)
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    return out, first + count


# --------------------------------------------------------------------------
# --check
# --------------------------------------------------------------------------
def run_check(cfg: dict) -> int:
    ok = True

    def report(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'OK' if good else 'FAIL'}] {name} {detail}")

    print("Checking your setup...")
    for tool in ("ffmpeg", "ffprobe"):
        try:
            report(tool, True, audio.find_tool(tool))
        except audio.AudioError as e:
            report(tool, False, f"\n       {e}")
    try:
        report("Browser for Arabic/Urdu text", True, video.find_browser())
    except video.VideoError as e:
        report("Browser for Arabic/Urdu text", False, f"\n       {e}")
    try:
        report("Arabic font", True, video.ensure_arabic_font())
        report("English font", True, video.find_english_font())
        urdu_font = video.ensure_urdu_font() if cfg["show_urdu"] else None
        if cfg["show_urdu"]:
            report("Urdu font", True, urdu_font or "(using the Urdu font built into Windows)")
    except video.VideoError as e:
        report("Fonts", False, f"\n       {e}")
        urdu_font = None
    try:
        sample = quran.fetch_ayah(1, editions(cfg), CACHE_DIR / "text")
        report("Quran text API", True)
        long_one = quran.fetch_ayah(quran.to_absolute(2, 282), editions(cfg), CACHE_DIR / "text")  # longest verse
        renderer = video.FrameRenderer(video.ensure_arabic_font(), video.find_english_font(),
                                       WORK_DIR / "check", cfg["show_urdu"], cfg["show_english"], urdu_font)
        renderer.check_glyphs([sample, long_one])
        report("Font has all Quranic characters", True)
        for name, a in (("check_preview_short.png", sample), ("check_preview_long.png", long_one)):
            renderer.render_page(a, renderer.paginate(a)[0], 1, 1, 1, 5, BASE / name)
        report("Preview images", True, "-> open check_preview_short.png and check_preview_long.png")
        a1 = audio.download_ayah_audio(sample, cfg["audio_urls"], CACHE_DIR / "audio")
        report("Recitation audio", True, f"({audio.probe_duration(a1):.1f} s)")
        if urdu_audio_on(cfg):
            a2 = audio.download_ayah_audio(sample, cfg["urdu_audio_urls"], CACHE_DIR / "audio", kind="tr_ur")
            report("Urdu translation audio", True, f"({audio.probe_duration(a2):.1f} s)")
    except (quran.QuranError, audio.AudioError, video.VideoError, requests.RequestException) as e:
        report("Internet / API / preview", False, f"\n       {e}")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    print("\nAll good!" if ok else "\nFix the FAIL items above, then run --check again.")
    return 0 if ok else 1


# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Make Quran videos (Arabic + Urdu + English + recitation).")
    parser.add_argument("--check", action="store_true", help="test the setup and draw preview images")
    parser.add_argument("--daily", action="store_true",
                        help="next verses, but only once per day (use this in Task Scheduler)")
    parser.add_argument("--count", type=int, help="how many verses in this video (default: ayat_per_video, 5)")
    parser.add_argument("--surah", type=int, help="make a video of a specific surah (1-114)")
    parser.add_argument("--ayat", help="with --surah: one verse (255) or a range (255-260); default: whole surah")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(BASE / "app.log", encoding="utf-8")])
    cfg = load_config()

    if args.check:
        return run_check(cfg)
    if args.ayat and not args.surah:
        parser.error("--ayat needs --surah (for example: --surah 2 --ayat 255)")

    custom = args.surah is not None
    try:
        if custom:
            first_ayah, last_ayah = parse_ayat(args.ayat, args.surah)
            first = quran.to_absolute(args.surah, first_ayah)
            count = last_ayah - first_ayah + 1
            log.info("Special video: Surah %d, ayat %d-%d (%d verses)", args.surah, first_ayah, last_ayah, count)
        else:
            today = date.today().isoformat()
            if args.daily and cfg["last_video_date"] == today:
                log.info("Today's video is already done (%s). Nothing to do.", cfg["last_video_file"])
                return 0
            first = int(cfg["next_ayah"])
            if not 1 <= first <= quran.TOTAL_AYAT:
                raise quran.QuranError(f"next_ayah in config.json must be 1..{quran.TOTAL_AYAT}, not {first}")
            count = min(args.count or int(cfg["ayat_per_video"]), quran.TOTAL_AYAT - first + 1)
        out, next_ayah = make_video(cfg, first, count, reuse_existing=not custom)
    except (quran.QuranError, audio.AudioError, video.VideoError, requests.RequestException, OSError) as e:
        log.error("FAILED - saved progress was NOT changed.\n%s", e)
        return 1

    if custom:   # extra video: the saved "next 5 verses" position stays as it was
        log.info("SUCCESS: %s", out)
        return 0

    # Only now - the video exists and passed verification - is progress saved.
    if next_ayah > quran.TOTAL_AYAT:
        log.info("The whole Quran is complete! Starting again from Al-Fatihah.")
        next_ayah = 1
    cfg["next_ayah"] = next_ayah
    cfg["last_video_date"] = date.today().isoformat()
    cfg["last_video_file"] = out.name
    save_config(cfg)
    log.info("SUCCESS: %s  (next verse number: %d)", out, next_ayah)
    return 0


if __name__ == "__main__":
    sys.exit(main())
