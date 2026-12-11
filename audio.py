"""audio.py - download and validate audio (one MP3 per verse).

Recitation : Mishary Rashid Alafasy, 128 kbps (two independent public servers, so if one
             is down the other is tried).
Translation: Urdu translation of Fateh Muhammad Jalandhry, read by Shamshad Ali Khan
             (EveryAyah.com) - the same translation that is shown on screen.
Both are one file per verse, so the audio always matches the verse that is displayed.
"""

import logging
import shutil
import subprocess
from pathlib import Path

import requests

log = logging.getLogger("audio")


class AudioError(Exception):
    """Raised when audio cannot be downloaded or is invalid."""


def find_tool(name: str) -> str:
    """Locate ffmpeg / ffprobe on PATH."""
    path = shutil.which(name)
    if not path:
        raise AudioError(
            f"'{name}' was not found. Install FFmpeg and make sure it is on PATH "
            "(Windows: winget install Gyan.FFmpeg, then open a NEW terminal)."
        )
    return path


def probe_duration(path: Path) -> float:
    """Duration of a media file in seconds (0.0 if unreadable)."""
    try:
        out = subprocess.run(
            [find_tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(out.stdout.strip())
    except (ValueError, subprocess.SubprocessError):
        return 0.0


def _is_valid(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 2000 and probe_duration(path) > 0.5


def download_ayah_audio(ayah: dict, url_templates: list, cache_dir: Path, retries: int = 3,
                        kind: str = "ayah") -> Path:
    """Return the path of the validated MP3 for this ayah (downloads if needed).

    kind names the cache file, so recitation ("ayah") and translation ("tr_ur") never mix.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{kind}_{ayah['number']}.mp3"
    if _is_valid(target):
        return target
    target.unlink(missing_ok=True)

    fields = {
        "abs": ayah["number"],
        "s": ayah["surah"], "a": ayah["ayah"],
        "s3": f"{ayah['surah']:03d}", "a3": f"{ayah['ayah']:03d}",
    }
    errors = []
    for template in url_templates:
        url = template.format(**fields)
        for attempt in range(1, retries + 1):
            part = target.with_suffix(".part")
            try:
                with requests.get(url, stream=True, timeout=30) as r:
                    r.raise_for_status()
                    with open(part, "wb") as f:
                        for chunk in r.iter_content(65536):
                            f.write(chunk)
                part.replace(target)
                if _is_valid(target):
                    return target
                target.unlink(missing_ok=True)
                errors.append(f"{url}: file is not valid audio")
                break  # a bad file will not fix itself, try next server
            except requests.RequestException as e:
                part.unlink(missing_ok=True)
                log.warning("Audio download failed (%s) attempt %d/%d", e, attempt, retries)
                errors.append(f"{url}: {e}")
    raise AudioError(
        f"Could not download valid audio for {ayah['surah']}:{ayah['ayah']}.\n  "
        + "\n  ".join(errors[-3:])
    )
