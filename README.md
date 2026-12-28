# napi-py ![PyPI - Python Version](https://img.shields.io/pypi/pyversions/napi-py) ![CI](https://github.com/emkor/napi-py/workflows/CI/badge.svg)
CLI tool for downloading and synchronizing subtitles from napiprojekt.pl, fork of [gabrys/napi.py](https://github.com/gabrys/napi.py)

## prerequisites
- Python 3.13 (also required by WhisperX)
- [PDM](https://pdm-project.org/latest/#installation)

## installation
- `pip install napi-py` for user-wide installation
- Use `pip install "napi-py[ocr]"` to include local OCR and Polish-to-English translation support.

## usage as CLI tool
- `napi-py ~/Downloads/MyMovie.mp4` will download and save subtitles next to the video as `~/Downloads/MyMovie.srt`
- Use `--target PATH` to override the default output path; the provided path is used exactly as given.
- Use `--subdir` to save under a `subtitles` directory, and `--suffix pol` to name the file `MyMovie.pol.srt`.
- Use `--signature "Synchro: <i>Your Name</i>"` to append that text 3 seconds after the last cue, displayed for 5 seconds.
- Use `--src PATH` to convert and synchronize an existing subtitle file instead of downloading; a directory is searched for matching subtitle names. With `--src` and a video directory, matching subtitle files are selected for each video.
- Use `--lang eng` to request English subtitles and align them as English; `pol` is the default.
- Use `--save-extracted` to save embedded English and language-unknown text subtitle candidates as `<video>.eng.srt`, `<video>.eng.2.srt`, etc.; with `--subdir`, they are saved in the `subtitles` directory.
- Use `--extract` to extract embedded text tracks and OCR image-based tracks when present, without downloading subtitles. The first text track uses `<video>.srt` by default, with numbered files for additional tracks; OCR results use `<video>.ocr.srt`. Add `--suffix NAME` to include a suffix in extracted filenames.
- Use `--update` to skip videos with a normal `.srt`, retry `.processing.srt` or `.unverified.srt` files, and download subtitles for videos that have no subtitle yet. The command prints a per-file result summary when finished.
- Each file starts with a prominent INFO header followed by lower-priority PROGRESS updates. Use `--debug` for additional implementation-level details.
- Use `--no-sync` to save the downloaded timestamps unchanged, for example `napi-py --hash HASH --no-sync MyMovie.mkv`.
- New downloads are staged as `<video>.processing.srt`; only subtitles aligned to an original track are promoted to the normal output name. Downloads without a successful alignment, including `--no-sync` output, are saved as `<video>.unverified.srt`.
- `napi-py "D:\Videos\Series Name S01"` recursively downloads subtitles for videos that are missing one and re-synchronizes existing `<video name>.srt` files. It uses the browser extension/native host by default; use `--no-browser-catalog` to search Napiprojekt directly instead. `--browser-catalog` remains accepted for compatibility.
- Directory processing uses separate pipelines: subtitle extraction runs one video at a time, downloads/searches run up to two videos at once, and OCR/synchronization process ready videos one at a time. PGS OCR scales its CPU worker count to available CPUs (up to pgsrip's 50-worker limit); Napiprojekt downloads remain rate-limited.
- If no exact file-hash match exists, the tool searches the Napiprojekt catalog using the video filename, using Filmweb's matching title to disambiguate Napiprojekt title results when available. Filmweb lookup is optional; if unavailable, Napiprojekt title/year matching remains the fallback. The selected Napiprojekt page URL is logged. Subtitle candidates are filtered to within 45 seconds or 1% of the video runtime, then ranked by runtime with download count as a tie-breaker. Use `--catalog-url URL` to search a specific Napiprojekt title page instead; for a directory, that page is shared across its episodes. Use `--year 2003` to specify the year for automated catalog search.
- Napiprojekt downloads are spaced at least 10 seconds apart. If the service returns HTTP 429, the app waits for the server's `Retry-After` value and retries automatically; if the header is missing, it uses exponential backoff.
- Browser catalog mode requires one-time setup on Windows: open `chrome://extensions`, `edge://extensions`, or `brave://extensions`, enable Developer mode, choose **Load unpacked**, and select `napi\browser_extension` from this checkout. Copy the extension ID shown there, then register the native host with `pdm run napi-py-browser-host --extension-id YOUR_EXTENSION_ID`. The browser must be your default browser and have the extension enabled. Native-host diagnostics are written to `%LOCALAPPDATA%\napi-py\browser\native-host.log`. If Napiprojekt requests Cloudflare verification, complete it in the browser and press Enter in the terminal; the app continues automatically after seven seconds.
- When no embedded English subtitle track is available, synchronization can use a local WhisperX `large-v3-turbo` English transcript. `make configure` installs WhisperX in the project environment and configures CUDA PyTorch when an NVIDIA GPU is present; GPU transcription uses float16 and a batch size of 16, with up to 32 CPU threads. User-wide installs can use `pip install "napi-py[whisperx]"` (CPU unless CUDA PyTorch is installed separately). WhisperX downloads its model on first use. English audio is explicitly transcribed as English; other audio is translated to English. Polish cue text is translated locally for transcript comparison. When an embedded English subtitle track is available, matched cues refine timing locally against its more precise starts. If content matching still fails, installed `alass` can adjust timing, but that result remains `.unverified.srt` because timing alone cannot prove the subtitle content matches.
- Embedded image subtitles are OCR'd with `pgsrip` and aligned against downloaded Polish text using Argos Translate. `make configure` installs these dependencies and, when `nvidia-smi` detects an NVIDIA GPU on Windows, creates an isolated DirectML OCR environment alongside the CPU translation environment. Otherwise OCR runs on CPU. The first run downloads the OCR and Polish-to-English models. OCR, translation, and matching run locally. The aligner matches translated cue text and uses matched English cue starts for local timing refinement, with global offset/speed correction as a fallback. `ffprobe` and `ffmpeg` are required to inspect/extract embedded tracks. Frame-based MicroDVD downloads are converted to SRT using the video's frame rate. The app checks `tools/ffmpeg/bin` before searching `PATH`; that local directory is git-ignored.

## usage as lib
```python
from napi import NapiPy

movie_path = "~/Downloads/MyMovie.mp4"

napi = NapiPy()
movie_hash = napi.calc_hash(movie_path)
source_encoding, target_encoding, tmp_file = napi.download_subs(movie_hash)
subs_path = napi.move_subs_to_movie(tmp_file, movie_path)
print(subs_path)
```

The library helper saves an `.srt` file next to the video by default.

## development
- `make configure` uses the pinned Python 3.13 environment, syncs project, development, OCR, translation, and WhisperX dependencies from `pdm.lock`, and sets up isolated GPU OCR when an NVIDIA GPU is detected on Windows.
- `make test` runs tests
- `make build` creates installable package
