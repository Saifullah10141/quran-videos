# Quran Daily 5 Ayat

Makes 1920x1080 MP4 videos. For every verse:

1. Mishary Alafasy recites the Arabic (only the Arabic is on screen),
2. a short pause,
3. the **Urdu translation is spoken** (Shamshad Ali Khan reading Fateh Muhammad Jalandhry's
   translation, from EveryAyah.com) while the Urdu and English text appear.

The spoken Urdu and the Urdu text on screen are the same translation (Jalandhry).

## Install (Windows 11)

1. Install Python 3.10+ (tick **"Add python.exe to PATH"**).
2. `winget install Gyan.FFmpeg`  (then open a NEW terminal)
3. In the project folder: `python -m pip install -r requirements.txt`
4. `python main.py --check`  - tests everything, downloads the free fonts once and draws
   two preview images (`check_preview_short.png`, `check_preview_long.png`). Open them.

Microsoft Edge (already part of Windows 11) draws the Arabic and Urdu text.

## Make videos

| Command | What it does |
|---|---|
| `python main.py` | The **next 5 verses**, continuing where the last one stopped. Run it as often as you like - every run makes a new video. |
| `python main.py --count 10` | The next 10 verses instead of 5. |
| `python main.py --surah 2 --ayat 255` | One specific verse (Surah 2, Ayah 255). |
| `python main.py --surah 2 --ayat 255-260` | A range of verses. |
| `python main.py --surah 112` | A whole surah. |
| `python main.py --daily` | Like the first, but only once per day (this is what the scheduler uses). |

Videos go to `videos\`, e.g. `Quran_S001A001_to_S001A005_AR-UR-EN_UrduAudio.mp4`
(AR = Arabic, UR = Urdu, EN = English, UrduAudio = spoken Urdu translation).

- "Next 5 verses" keeps its own saved position (`next_ayah` in `config.json`).
  Videos made with `--surah` / `--ayat` are **extra** and never change that position.
- Progress moves forward only after the MP4 has been created *and* verified
  (1080p, has audio, decodes without errors). On any failure the position is unchanged.

## Settings (`config.json`)

- `"show_urdu": true/false` and `"show_english": true/false` - which translations appear.
- `"urdu_audio": true/false` - speak the Urdu translation after each recitation (needs `show_urdu`).
  With `false`, all text is shown from the start and only the recitation plays.
- `"urdu_edition"`: `ur.jalandhry` (default). Others available from AlQuran.cloud include
  `ur.ahmedali`, `ur.junagarhi`, `ur.kanzuliman`, `ur.qadri`.
- `"ayat_per_video"`: default 5.
- `"next_ayah"`: absolute verse number to continue from (Al-Fatihah 1 = 1, Al-Baqarah 1 = 8).

## Run automatically every day

In `cmd`, from the project folder:

    schtasks /Create /SC DAILY /ST 06:00 /TN "QuranDaily5" /TR "\"%CD%\run_daily.bat\""
    schtasks /Create /SC ONLOGON /TN "QuranDaily5-Logon" /TR "\"%CD%\run_daily.bat\""

`run_daily.bat` uses `--daily`, so the scheduler makes at most one video per day
(the second task catches up if the PC was off at 06:00). Your own manual runs are unlimited.

## Files

`main.py` (commands, progress, `--check`) - `quran.py` (text + translations) -
`audio.py` (recitation download) - `video.py` (frames, Arabic/Urdu drawing, MP4) -
`config.json` - `videos/` - `cache/` (downloads, safe to delete) - `app.log`

## Bismillah

- The Bismillah is shown (recited, with its Urdu/English translation) in front of the first verse of
  every surah **except Al-Fatihah and At-Tawbah**. In Al-Fatihah, verse 1 *is* the Bismillah
  (that is how the text and audio sources number it); At-Tawbah (9) has none.
- A Bismillah added before a surah is **not a numbered verse**: it is not counted in "5 verses"
  and not in "Verse x / y". Its text, audio and translation are those of verse 1:1.

## Run it free on the web (GitHub Actions)

GitHub gives free servers ("Actions"; unlimited minutes for public repositories). This project
includes the workflow `.github/workflows/quran-video.yml`, which gives you:

- a **daily automatic video** (06:00 Pakistan time), and
- a **"Run workflow" form** in the browser where you type a surah / ayat, then download the MP4.

Setup (once, about 10 minutes):

1. Make a free account on github.com and click **New repository** (name e.g. `quran-videos`,
   **Public**).
2. Upload the project files: **Add file > Upload files**, drag in everything from this folder
   (`main.py`, `quran.py`, `audio.py`, `video.py`, `config.json`, `requirements.txt`, `README.md`,
   `.gitignore`).
3. Add the workflow: **Add file > Create new file**, type the name
   `.github/workflows/quran-video.yml` (the slashes create the folders), paste the contents of
   `quran-video.yml`, and **Commit**.
4. Open the **Actions** tab, choose **Make Quran videos**, press **Run workflow**.
   Leave the boxes empty for the next 5 verses, or enter e.g. surah `2` and ayat `255-260`.
5. When the run finishes (about 5-15 minutes), open it and download **quran-videos** at the bottom.
   Videos are kept for 30 days.

Notes: the "next 5 verses" position is saved back into `config.json` in the repository, so the
daily runs continue where the last one stopped. A free server is slower than your PC, and it is for
your own use - it is not a public website. The recitation comes from third-party servers
(EveryAyah / islamic.network); check their terms before publishing videos publicly.

## Notes

- Very long verses (e.g. 2:282) are split over several screens; Arabic, Urdu and English
  switch together, timed by text length (the translation timing is approximate).
- After verse 6236 the "next verses" start again from Al-Fatihah.
- The Bismillah the API adds in front of verse 1 of most surahs is removed (it is not part of
  that verse and not in its audio). The Quran text is never changed otherwise.
- If a run complains about the browser: close all Edge windows and try again.
