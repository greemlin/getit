# GETIT

YouTube (and ~1000 other sites) downloader with a persistent queue and
live web dashboard. Runs on **Windows, macOS and Linux**.

## End-user install (no Python needed)

Download the binary for your OS from Releases, then run:

```
getit install     # creates desktop shortcut + autostart entry
getit             # double-click also works: starts the dashboard
```

Everything is bundled — Python, yt-dlp and ffmpeg included.
State (queue, config, downloads) lives next to the binary.

**Zero maintenance:** while the dashboard runs, GETIT checks yt-dlp's
releases every 6h and downloads the newest standalone binary into `bin/`
automatically — YouTube changes are picked up without a rebuild or any
user action. If the update fails, the embedded engine keeps working.

## Build a binary yourself

```bash
pip install -r requirements.txt
pyinstaller --onefile --name getit --collect-all yt_dlp \
  --collect-binaries imageio_ffmpeg --clean -y getit.py
# artifact in dist/  (build on each OS: PyInstaller does not cross-compile)
```

Tag a release (`git tag v1.0 && git push --tags`) and CI builds
Windows/macOS/Linux binaries and attaches them to the GitHub Release.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install yt-dlp imageio-ffmpeg
```

`imageio-ffmpeg` ships a static ffmpeg binary, so there's **nothing else to install** on any OS.

## Usage

```bash
python getit.py serve              # web dashboard + auto download worker (port 8080)
python getit.py serve --port 9000

# or pure CLI:
python getit.py formats <url>       # list available qualities for a video
python getit.py add <url> [...]    # enqueue videos (best quality)
python getit.py add <url> -q 1080p # pick quality: 2160p/1440p/1080p/720p/480p/audio
python getit.py add <url> -q 137+140  # or a raw yt-dlp format selector
python getit.py run                # process the queue
python getit.py list               # show status
python getit.py retry              # re-queue failures
python getit.py remove <id>
python getit.py clear
python getit.py setdir               # show current download folder
python getit.py setdir D:\Videos     # change it — new downloads go there
```

The download folder can also be changed from the dashboard's "Save to" field.
The setting is stored in `config.json` and applies to all future downloads
(already-downloaded files stay where they are).

- Dashboard at `http://localhost:8080` — paste URLs, live progress bars, statuses update every second.
- Videos download at **highest available quality** (`best video + best audio`, merged to `.mkv` by ffmpeg — lossless, no re-encode).
- Files land in `downloads/`. Queue persists in `queue.json`, so restarting resumes where it left off.
- The `serve` worker processes the queue continuously — add URLs from the browser or CLI while it runs.

## Notes

- `.mkv` container is used because YouTube's best codecs (VP9/AV1 + Opus) often can't go into `.mp4` without re-encoding. Every modern player (VLC, mpv, Plex) plays `.mkv`.
- To require `.mp4` output, change `merge_output_format` in `getit.py` to `"mp4"` — yt-dlp will then pick the best mp4-compatible streams.
