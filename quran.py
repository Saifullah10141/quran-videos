"""quran.py - fetch verified Quran text (Arabic + translations).

Source: the free AlQuran.cloud API (https://alquran.cloud/api).
  * Arabic  : edition "quran-uthmani"  (Uthmani script, from the Tanzil project)
  * English : edition "en.sahih"       (Saheeh International)
  * Urdu    : edition "ur.jalandhry"   (Fateh Muhammad Jalandhry)

The Quran text is NEVER generated or edited by this program. The only processing is
removing the "Bismillah" that the API puts in front of the first verse of most surahs
(it is not part of that verse and is not in that verse's recitation audio) and an
invisible byte-order mark.
"""

import json
import logging
import time
import unicodedata
from pathlib import Path

import requests

log = logging.getLogger("quran")

# Number of verses in each of the 114 surahs (fixed facts, used to turn
# "surah:ayah" into the absolute verse number 1..6236 and to check the API's answer).
AYAT_PER_SURAH = [
    7, 286, 200, 176, 120, 165, 206, 75, 129, 109, 123, 111, 43, 52, 99, 128, 111, 110, 98, 135,
    112, 78, 118, 64, 77, 227, 93, 88, 69, 60, 34, 30, 73, 54, 45, 83, 182, 88, 75, 85, 54, 53,
    89, 59, 37, 35, 38, 29, 18, 45, 60, 49, 62, 55, 78, 96, 29, 22, 24, 13, 14, 11, 11, 18, 12,
    12, 30, 52, 52, 44, 28, 28, 20, 56, 40, 31, 50, 40, 46, 42, 29, 19, 36, 25, 22, 17, 19, 26,
    30, 20, 15, 21, 11, 8, 8, 19, 5, 8, 8, 11, 11, 8, 3, 9, 5, 4, 7, 3, 6, 3, 5, 4, 5, 6,
]
TOTAL_AYAT = sum(AYAT_PER_SURAH)
assert len(AYAT_PER_SURAH) == 114 and TOTAL_AYAT == 6236

API_URL = "https://api.alquran.cloud/v1/ayah/{n}/editions/{editions}"


class QuranError(Exception):
    """Raised when verse text cannot be fetched or is invalid."""


def to_absolute(surah: int, ayah: int) -> int:
    """(surah, ayah) -> absolute verse number 1..6236."""
    if not 1 <= surah <= 114:
        raise QuranError(f"Surah number must be 1..114, not {surah}.")
    if not 1 <= ayah <= AYAT_PER_SURAH[surah - 1]:
        raise QuranError(f"Surah {surah} has {AYAT_PER_SURAH[surah - 1]} ayat; ayah {ayah} does not exist.")
    return sum(AYAT_PER_SURAH[:surah - 1]) + ayah


def from_absolute(n: int) -> tuple:
    """Absolute verse number -> (surah, ayah)."""
    if not 1 <= n <= TOTAL_AYAT:
        raise QuranError(f"Ayah number {n} is outside 1..{TOTAL_AYAT}")
    for surah, count in enumerate(AYAT_PER_SURAH, 1):
        if n <= count:
            return surah, n
        n -= count


# --------------------------------------------------------------------------
# Text cleaning
# --------------------------------------------------------------------------
def _clean(text: str) -> str:
    """Remove the invisible byte-order mark (U+FEFF) some API responses start with."""
    return text.replace("\ufeff", "").strip()


def _normalize(word: str) -> str:
    """Strip diacritics / Quranic marks so words can be compared safely."""
    word = word.replace("\u0671", "\u0627")  # alef wasla -> alef
    return "".join(
        c for c in word
        if not unicodedata.category(c).startswith("M") and c != "\u0640"
    )


_BISMILLAH = "بسم الله الرحمن الرحيم"


def strip_bismillah(text: str, surah: int, ayah_in_surah: int) -> str:
    """Remove a leading Bismillah from verse 1 (except Al-Fatihah and At-Tawbah)."""
    if ayah_in_surah != 1 or surah in (1, 9):
        return text
    words = text.split()
    if len(words) > 4 and " ".join(_normalize(w) for w in words[:4]) == _BISMILLAH:
        return " ".join(words[4:])
    return text


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------
def _get_json(url: str, retries: int = 4, timeout: int = 20) -> dict:
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(url, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last_error = e
            wait = 2 ** attempt
            log.warning("Request failed (%s). Attempt %d/%d, retrying in %ds...",
                        e, attempt, retries, wait)
            time.sleep(wait)
    raise QuranError(f"Could not reach the Quran API: {last_error}")


def fetch_ayah(n: int, editions: dict, cache_dir: Path) -> dict:
    """Return info for the verse with absolute number n (1..6236).

    editions = {"ar": "quran-uthmani", "en": "en.sahih" or None, "ur": "ur.jalandhry" or None}
    Results are cached in cache_dir so a retry never downloads twice.
    """
    surah_no, ayah_no = from_absolute(n)
    wanted = {k: v for k, v in editions.items() if v}
    ids = [wanted["ar"]] + [wanted[k] for k in ("en", "ur") if k in wanted]

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / ("_".join(ids) + f"_{n}.json")
    if cache_file.exists():
        try:
            info = json.loads(cache_file.read_text(encoding="utf-8"))
            for key in ("arabic", "english", "urdu"):
                if info.get(key):
                    info[key] = _clean(info[key])
            return info
        except (ValueError, KeyError):
            cache_file.unlink()  # corrupt cache, download again

    payload = _get_json(API_URL.format(n=n, editions=",".join(ids)))
    try:
        if payload["code"] != 200:
            raise KeyError("code")
        items = {item["edition"]["identifier"]: item for item in payload["data"]}
        ar = items[wanted["ar"]]
        for item in (items[i] for i in ids):
            if item["number"] != n:
                raise ValueError("ayah number mismatch")
        surah = ar["surah"]
        if (surah["number"], ar["numberInSurah"]) != (surah_no, ayah_no):
            raise ValueError(f"API says {surah['number']}:{ar['numberInSurah']}, expected {surah_no}:{ayah_no}")
        info = {
            "number": n,
            "surah": surah["number"],
            "surah_name_ar": surah["name"],
            "surah_name_en": surah["englishName"],
            "ayah": ar["numberInSurah"],
            "ayat_in_surah": surah["numberOfAyahs"],
            "arabic": strip_bismillah(_clean(ar["text"]), surah["number"], ar["numberInSurah"]).strip(),
            "english": _clean(items[wanted["en"]]["text"]) if "en" in wanted else None,
            "urdu": _clean(items[wanted["ur"]]["text"]) if "ur" in wanted else None,
        }
        for key in ("arabic", "english", "urdu"):
            if (key == "arabic" or key in ("english", "urdu") and info[key] is not None) and not info[key]:
                raise ValueError(f"empty {key} text")
    except (KeyError, ValueError, TypeError) as e:
        raise QuranError(f"Unexpected API response for ayah {n}: {e}")

    cache_file.write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    return info
