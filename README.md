# napi-py ![PyPI - Python Version](https://img.shields.io/pypi/pyversions/napi-py) ![CI](https://github.com/emkor/napi-py/workflows/CI/badge.svg)
CLI tool for downloading and synchronizing subtitles from napiprojekt.pl, fork of [gabrys/napi.py](https://github.com/gabrys/napi.py)

## prerequisites
- Python 3.7 or newer

## installation
- `pip install napi-py` for user-wide installation

## usage as CLI tool
- `napi-py ~/Downloads/MyMovie.mp4` will download and save subtitles next to the video as `~/Downloads/MyMovie.srt`
- Use `--target PATH` to override the default output path; the provided path is used exactly as given.
- Use `--subdir` to save under a `subtitles` directory, and `--suffix pol` to name the file `MyMovie.pol.srt`.
- Use `--signature "Synchro: <i>Bonaducci</i>"` to append that text 3 seconds after the last cue, displayed for 5 seconds.
- Use `--src PATH` to convert and synchronize an existing subtitle file instead of downloading; a directory is searched for matching subtitle names. With `--src` and a video directory, matching subtitle files are selected for each video.
- Use `--lang eng` to request English subtitles and align them as English; `pol` is the default.
- Each file starts with a prominent INFO header followed by lower-priority PROGRESS updates. Use `--debug` for additional implementation-level details.
- Use `--no-sync` to save the downloaded timestamps unchanged, for example `napi-py --hash HASH --no-sync MyMovie.mkv`.
- `napi-py "D:\Videos\Boardwalk Empire S01"` recursively downloads subtitles for videos that are missing one and re-synchronizes existing `<video name>.srt` files. It uses the browser extension/native host by default; use `--no-browser-catalog` to search Napiprojekt directly instead. `--browser-catalog` remains accepted for compatibility.
- If no exact file-hash match exists, the tool searches the Napiprojekt catalog using the video filename, filters candidates to within 45 seconds or 1% of the video runtime, then prefers the closest runtime with download count as a tie-breaker. Use `--catalog-url URL` to search a specific Napiprojekt title page instead.
- Napiprojekt downloads are spaced at least 10 seconds apart. If the service returns HTTP 429, the app waits for the server's `Retry-After` value and retries automatically; if the header is missing, it uses exponential backoff.
- Browser catalog mode requires one-time setup on Windows: open `chrome://extensions`, `edge://extensions`, or `brave://extensions`, enable Developer mode, choose **Load unpacked**, and select `napi\browser_extension` from this checkout. Copy the extension ID shown there, then register the native host with `napi-py-browser-host --extension-id YOUR_EXTENSION_ID`. For Poetry installs, first run `poetry run pip install --no-deps -e .` to create the Windows native-host launcher, then use `poetry run napi-py-browser-host --extension-id YOUR_EXTENSION_ID`. The browser must be your default browser and have the extension enabled. Native-host diagnostics are written to `%LOCALAPPDATA%\napi-py\browser\native-host.log`. If Napiprojekt requests Cloudflare verification, complete it in the browser and press Enter in the terminal; the app continues automatically after seven seconds.
- Install the local OCR and translation tools once with `poetry run pip install -r requirements-ocr.txt`. Embedded image subtitles are then OCR'd with `pgsrip` and aligned against downloaded Polish text using Argos Translate; the first run downloads the OCR and Polish-to-English models. OCR, translation, and matching run locally. The aligner matches translated cue text and preserves cue spacing while correcting global offset/speed. `ffprobe` and `ffmpeg` are required to inspect/extract embedded tracks. Frame-based MicroDVD downloads are converted to SRT using the video's frame rate. The app checks `tools/ffmpeg/bin` before searching `PATH`; that local directory is git-ignored.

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

## in case of issues
- if there are no subs for your movie, there's still hope:
    - open the movie web page on `napiprojekt.pl` in your browser, as in example: `https://www.napiprojekt.pl/napisy1,1,1-dla-55534-Z%C5%82odziejaszki-(2018)`
    - choose subtitles that might match your movie, right-click them and select "Copy link" on link containing hash, which looks like this `napiprojekt:96edd6537d9852a51cbdd5b64fee9194`
    - use flag `--hash YOURHASH` in this tool, i.e. `--hash 96edd6537d9852a51cbdd5b64fee9194` or `--hash napiprojekt:96edd6537d9852a51cbdd5b64fee9194`

## development
- `make install` installs poetry virtualenv
- `make test` runs tests
- `make build` creates installable package
