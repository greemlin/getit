"""GETIT - YouTube downloader with a persistent queue and live web dashboard.

Runs on Windows, macOS and Linux (Python 3.10+).

Usage:
    getit.py serve [--port 8080]   Start web dashboard + download worker
    getit.py add <url> [url ...]   Enqueue videos
    getit.py run                   Download every pending item at highest quality
    getit.py list                  Show the queue
    getit.py remove <id>           Drop an item
    getit.py retry                 Re-queue failed items
    getit.py clear                 Empty the queue
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import imageio_ffmpeg
import yt_dlp

# when frozen (PyInstaller) keep state next to the exe, not in the temp unpack dir
ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
QUEUE_FILE = ROOT / "queue.json"
CONFIG_FILE = ROOT / "config.json"


def download_dir() -> Path:
    """Current download folder; defaults to ./downloads, changeable anytime."""
    if CONFIG_FILE.exists():
        try:
            d = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("download_dir")
            if d:
                return Path(d)
        except Exception:
            pass
    return ROOT / "downloads"


def set_download_dir(path: str) -> Path:
    cfg = {"download_dir": str(Path(path).expanduser().resolve())}
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    d = Path(cfg["download_dir"])
    d.mkdir(parents=True, exist_ok=True)
    return d
def ffmpeg_dir() -> Path:
    """Return a dir containing an ffmpeg executable yt-dlp can find.

    imageio-ffmpeg ships the binary under a versioned name, so we copy it
    once into ./bin as 'ffmpeg' (or 'ffmpeg.exe' on Windows).
    """
    name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    dst = ROOT / "bin" / name
    if not dst.exists():
        dst.parent.mkdir(exist_ok=True)
        src = imageio_ffmpeg.get_ffmpeg_exe()
        shutil.copy(src, dst)
        dst.chmod(0o755)
    return dst.parent


FFMPEG_DIR = ffmpeg_dir()

YTDLP_BIN = ROOT / "bin" / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")
YTDLP_VER_FILE = ROOT / "bin" / "yt-dlp.version"
DENO_BIN = ROOT / "bin" / ("deno.exe" if sys.platform == "win32" else "deno")
DENO_VER_FILE = ROOT / "bin" / "deno.version"
DENO_RELEASE_API = "https://api.github.com/repos/denoland/deno/releases/latest"
DENO_ASSETS = {
    "win32": "deno-x86_64-pc-windows-msvc.zip",
    "darwin": "deno-aarch64-apple-darwin.zip" if __import__("platform").machine() == "arm64"
              else "deno-x86_64-apple-darwin.zip",
    "linux": "deno-aarch64-unknown-linux-gnu.zip" if __import__("platform").machine()
             in ("aarch64", "arm64") else "deno-x86_64-unknown-linux-gnu.zip",
}


def deno_update_once() -> None:
    """Fetch latest deno runtime into ./bin (needed by yt-dlp's YouTube JS challenges)."""
    import io
    import urllib.request
    import zipfile
    if DENO_BIN.exists() and DENO_VER_FILE.exists():
        return
    try:
        rel = json.loads(urllib.request.urlopen(urllib.request.Request(
            DENO_RELEASE_API, headers={"User-Agent": "getit"}), timeout=10).read())
        tag = rel["tag_name"]
        asset = next(a["browser_download_url"] for a in rel["assets"]
                     if a["name"] == DENO_ASSETS.get(sys.platform))
        data = urllib.request.urlopen(urllib.request.Request(
            asset, headers={"User-Agent": "getit"}), timeout=300).read()
        zf = zipfile.ZipFile(io.BytesIO(data))
        name = next(n for n in zf.namelist() if n.rsplit("/", 1)[-1].startswith("deno"))
        DENO_BIN.parent.mkdir(exist_ok=True)
        tmp = DENO_BIN.with_suffix(".tmp")
        tmp.write_bytes(zf.read(name))
        tmp.chmod(0o755)
        tmp.replace(DENO_BIN)
        DENO_VER_FILE.write_text(tag)
        print(f"[updater] deno {tag} installed", flush=True)
    except Exception as e:
        print(f"[updater] deno install failed: {e}", flush=True)


YTDLP_RELEASE_API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
YTDLP_ASSETS = {"win32": "yt-dlp.exe", "darwin": "yt-dlp_macos", "linux": "yt-dlp"}
UPDATED_VERSION = {"tag": None}  # shown in logs/UI

APP_VERSION = "1.0.0"
APP_RELEASE_API = "https://api.github.com/repos/greemlin/getit/releases/latest"
APP_ASSETS = {"win32": "getit-windows-x64.exe",
              "darwin": "getit-macos-arm64", "linux": "getit-linux-x64"}


def app_update_once() -> bool:
    """Download a newer getit binary and swap it in. Returns True if restarting."""
    if not getattr(sys, "frozen", False):
        return False  # source checkout: update via git
    import urllib.request
    try:
        rel = json.loads(urllib.request.urlopen(urllib.request.Request(
            APP_RELEASE_API, headers={"User-Agent": "getit"}), timeout=10).read())
        tag = rel["tag_name"].lstrip("v")
        def ver(s): return tuple(int(x) for x in s.split("."))
        if ver(tag) <= ver(APP_VERSION):
            return False
        url = next(a["browser_download_url"] for a in rel["assets"]
                   if a["name"] == APP_ASSETS.get(sys.platform))
        data = urllib.request.urlopen(urllib.request.Request(
            url, headers={"User-Agent": "getit"}), timeout=300).read()
        new = Path(sys.executable).with_suffix(".new")
        if sys.platform != "win32":
            new = Path(sys.executable).parent / "getit.new"
        new.write_bytes(data)
        new.chmod(0o755)
        exe = Path(sys.executable)
        if sys.platform == "win32":
            script = exe.parent / "getit-update.bat"
            script.write_text(
                f'@echo off\nping 127.0.0.1 -n 3 >nul\n'
                f'move /y "{new}" "{exe}"\nstart "" "{exe}" serve\n'
                f'del "%~f0"\n')
            subprocess.Popen(["cmd", "/c", str(script)],
                             creationflags=getattr(subprocess,
                                                   "CREATE_NO_WINDOW", 0))
        else:
            script = exe.parent / "getit-update.sh"
            script.write_text(
                f'#!/bin/sh\nsleep 2\nmv "{new}" "{exe}"\nchmod +x "{exe}"\n'
                f'"{exe}" serve &\nrm "$0"\n')
            script.chmod(0o755)
            subprocess.Popen(["/bin/sh", str(script)])
        print(f"[updater] getit {tag} downloaded; restarting...", flush=True)
        return True
    except Exception as e:
        msg = str(e)
        if "404" not in msg:  # 404 = no releases published yet
            print(f"[updater] app update check failed: {msg}", flush=True)
        return False


def app_updater(stop: threading.Event) -> None:
    while not stop.is_set():
        if app_update_once():
            os._exit(0)  # swap script relaunches us
        stop.wait(6 * 3600)


def ytdlp_update_once() -> None:
    """Download the latest yt-dlp standalone binary if ours is older."""
    import urllib.request
    try:
        req = urllib.request.Request(YTDLP_RELEASE_API,
                                     headers={"User-Agent": "getit"})
        rel = json.loads(urllib.request.urlopen(req, timeout=10).read())
        tag = rel["tag_name"]
        if YTDLP_VER_FILE.exists() and YTDLP_VER_FILE.read_text().strip() == tag \
                and YTDLP_BIN.exists():
            UPDATED_VERSION["tag"] = tag
            return
        asset = next(a["browser_download_url"] for a in rel["assets"]
                     if a["name"] == YTDLP_ASSETS.get(sys.platform, "yt-dlp"))
        data = urllib.request.urlopen(urllib.request.Request(
            asset, headers={"User-Agent": "getit"}), timeout=120).read()
        YTDLP_BIN.parent.mkdir(exist_ok=True)
        tmp = YTDLP_BIN.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.chmod(0o755)
        tmp.replace(YTDLP_BIN)
        YTDLP_VER_FILE.write_text(tag)
        UPDATED_VERSION["tag"] = tag
        print(f"[updater] yt-dlp updated to {tag}", flush=True)
    except Exception as e:
        print(f"[updater] yt-dlp update check failed: {e}", flush=True)


def ytdlp_updater(stop: threading.Event) -> None:
    """Check for a newer yt-dlp every 6h."""
    while not stop.is_set():
        deno_update_once()
        ytdlp_update_once()
        stop.wait(6 * 3600)

PENDING, DOWNLOADING, DONE, FAILED = "pending", "downloading", "done", "failed"
_LOCK = threading.Lock()


def load_queue() -> list[dict]:
    with _LOCK:
        if QUEUE_FILE.exists():
            return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        return []


def save_queue(items: list[dict]) -> None:
    with _LOCK:
        QUEUE_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def update_item(item_id: int, **fields) -> None:
    items = load_queue()
    for it in items:
        if it["id"] == item_id:
            it.update(fields)
    save_queue(items)


def next_id(items: list[dict]) -> int:
    return max((it["id"] for it in items), default=0) + 1


def video_key(url: str) -> str:
    """Stable identity of a video URL across watch/youtu.be/shorts variants."""
    import re
    m = (re.search(r"[?&]v=([\w-]+)", url) or re.search(r"youtu\.be/([\w-]+)", url)
         or re.search(r"/(?:shorts|video)/([\w-]+)", url))
    return m.group(1) if m else url


def enqueue(urls: list[str], quality: str = "best") -> list[int]:
    items = load_queue()
    have = {video_key(it["url"]) for it in items}
    ids = []
    nid = next_id(items)
    for url in urls:
        if video_key(url) in have:
            continue  # already queued/downloaded — no duplicates
        have.add(video_key(url))
        items.append({"id": nid, "url": url, "status": PENDING, "progress": 0,
                      "quality": quality,
                      "title": None, "file": None, "error": None})
        ids.append(nid)
        nid += 1
    save_queue(items)
    return ids


def add(urls: list[str], quality: str = "best") -> None:
    for nid, url in zip(enqueue(urls, quality), urls):
        print(f"  queued #{nid} [{quality}]: {url}")


QUALITY_FORMATS = {
    "best":  "bv*+ba/b",
    "2160p": "bv*[height<=2160]+ba/b[height<=2160]",
    "1440p": "bv*[height<=1440]+ba/b[height<=1440]",
    "1080p": "bv*[height<=1080]+ba/b[height<=1080]",
    "720p":  "bv*[height<=720]+ba/b[height<=720]",
    "480p":  "bv*[height<=480]+ba/b[height<=480]",
    "audio": "ba/b",
}


def dailymotion_availability(video_id: str) -> dict:
    import urllib.request
    import urllib.error
    url = "https://api.dailymotion.com/video/" + urllib.parse.quote(video_id, safe="")
    try:
        with urllib.request.urlopen(url + "?fields=id", timeout=10) as response:
            json.load(response)
        return {"available": True, "availability_message": ""}
    except urllib.error.HTTPError as error:
        if error.code in (403, 404, 410):
            return {"available": False,
                    "availability_message": "Video deleted, private, or unavailable on Dailymotion."}
        return {"available": None, "availability_message": "Availability could not be checked."}
    except (OSError, ValueError):
        return {"available": None, "availability_message": "Availability could not be checked."}


def platform_search(query: str, n: int = 25, source: str = "youtube") -> list[dict]:
    import urllib.request
    if source not in ("youtube", "dailymotion", "all"):
        raise ValueError("Unsupported search source")
    results = []
    if source in ("dailymotion", "all"):
        params = urllib.parse.urlencode({"search": query, "limit": min(n, 100),
                                         "fields": "id,title,duration,owner.screenname,url"})
        with urllib.request.urlopen("https://api.dailymotion.com/videos?" + params,
                                    timeout=20) as response:
            data = json.load(response)
        from concurrent.futures import ThreadPoolExecutor
        entries = data.get("list", [])
        with ThreadPoolExecutor(max_workers=6) as pool:
            checks = list(pool.map(dailymotion_availability, (e["id"] for e in entries)))
        results.extend({"title": e.get("title"), "url": e["url"],
                        "duration": e.get("duration"),
                        "uploader": e.get("owner.screenname"), "source": "Dailymotion",
                        **check}
                       for e, check in zip(entries, checks))
    if source in ("youtube", "all"):
        results.extend(dict(e, source="YouTube") for e in search(query, n))
    return results


def search(query: str, n: int = 10) -> list[dict]:
    """Search YouTube by title. Returns [{title,url,duration,uploader}]."""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True,
                           "extract_flat": True}) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in info.get("entries", []):
        url = e.get("url") or ""
        if e.get("id") and "watch?v=" not in url:
            url = f"https://www.youtube.com/watch?v={e['id']}"
        out.append({"title": e.get("title"), "url": url,
                    "duration": e.get("duration"),
                    "uploader": e.get("uploader")})
    return out


def cli_search(query: str) -> None:
    for i, r in enumerate(search(query), 1):
        dur = f"{int(r['duration']//60)}:{int(r['duration']%60):02d}" if r.get("duration") else "?"
        print(f"{i:>2}. {r['title']}  [{dur}]  {r.get('uploader') or ''}")
        print(f"    {r['url']}")


def video_info(url: str) -> dict:
    """Full info for one video: max resolution + approx size of best combo."""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    fmts = info.get("formats", [])
    videos = [f for f in fmts if f.get("vcodec") not in (None, "none")]
    audios = [f for f in fmts if f.get("acodec") not in (None, "none")
              and f.get("vcodec") in (None, "none")]
    best_v = max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0),
                 default={})
    best_a = max(audios, key=lambda f: f.get("tbr") or 0, default={})

    def sz(f):
        return f.get("filesize") or f.get("filesize_approx") or 0

    return {"title": info.get("title"), "duration": info.get("duration"),
            "uploader": info.get("uploader"),
            "max_res": f"{best_v.get('width')}x{best_v.get('height')}"
                       if best_v.get("height") else "?",
            "best_format": f"{best_v.get('format_id','')}+{best_a.get('format_id','')}",
            "est_size": sz(best_v) + sz(best_a) or None}


def format_for(quality: str) -> str:
    """Map a quality name to a yt-dlp format selector.

    'best', '1080p', 'audio', ... or a raw selector like '137+140' / '22'.
    """
    return QUALITY_FORMATS.get(quality.lower(), quality)


def formats(url: str) -> None:
    """List the formats a video offers."""
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    print(f"{info.get('title')}  ({info.get('duration_string', '?')})")
    print(f"{'id':<8}{'ext':<7}{'resolution':<12}{'fps':<5}{'size':<12}note")
    fmts = sorted(info.get("formats", []),
                  key=lambda f: (f.get("height") or 0,
                                 f.get("tbr") or 0), reverse=True)
    for f in fmts:
        size = f.get("filesize") or f.get("filesize_approx")
        sz = f"{size/1e6:.0f}MB" if size else "?"
        res = f.get("resolution") or (f"{f.get('width')}x{f.get('height')}"
                                      if f.get("height") else "audio")
        print(f"{f.get('format_id',''):<8}{f.get('ext',''):<7}{res:<12}"
              f"{str(f.get('fps') or ''):<5}{sz:<12}{f.get('format_note','')}")


def show() -> None:
    items = load_queue()
    if not items:
        print("Queue is empty.")
        return
    for it in items:
        label = it["title"] or it["url"]
        extra = f"  -> {it['file']}" if it.get("file") else ""
        err = f"  ({it['error']})" if it.get("error") else ""
        print(f"  [{it['status']:<10}] #{it['id']:<3} {label}{extra}{err}")


def remove(item_id: int) -> None:
    save_queue([it for it in load_queue() if it["id"] != item_id])
    print(f"Removed #{item_id}.")


def clear() -> None:
    save_queue([])
    print("Queue cleared.")


def clear_history() -> None:
    items = load_queue()
    keep = [it for it in items if it["status"] not in (DONE, FAILED)]
    save_queue(keep)
    print(f"Cleared {len(items) - len(keep)} finished/failed item(s).")


def retry() -> None:
    items = load_queue()
    n = 0
    for it in items:
        if it["status"] == FAILED:
            it.update(status=PENDING, error=None, progress=0)
            n += 1
    save_queue(items)
    print(f"Re-queued {n} item(s).")


def ytdlp_opts(item: dict, verbose: bool) -> dict:
    last_save = [0.0]

    def progress(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes", 0)
            pct = round(100 * done / total, 1) if total else 0
            if verbose:
                print(f"\r    {d.get('_percent_str', '??').strip()} @ "
                      f"{d.get('_speed_str', '').strip()}   ", end="", flush=True)
            now = time.time()
            if now - last_save[0] > 0.5:
                last_save[0] = now
                update_item(item["id"], progress=pct)
        elif d["status"] == "finished":
            if verbose:
                print("\n    merging video+audio...")
            update_item(item["id"], progress=100)

    return {
        "format": format_for(item.get("quality") or "best"),
        "merge_output_format": "mkv",
        "outtmpl": str(download_dir() / "%(title)s.%(ext)s"),
        "ffmpeg_location": str(FFMPEG_DIR),
        "progress_hooks": [progress],
        "retries": 3,
        "quiet": True,
        "no_warnings": True,
    }


def download_binary(item: dict) -> bool:
    """Download via the self-updated yt-dlp binary."""
    outtmpl = str(download_dir() / "%(title)s.%(ext)s")
    cmd = [str(YTDLP_BIN),
           "-f", format_for(item.get("quality") or "best"),
           "--ffmpeg-location", str(FFMPEG_DIR),
           "-o", outtmpl,
           "--merge-output-format", "mkv",
           "--newline", "--no-warnings", "--progress",
           "--progress-delta", "0.5",
           *([f"--js-runtimes", f"deno:{DENO_BIN}"] if DENO_BIN.exists() else []),
           "--progress-template",
           "download:PROGRESS %(progress.downloaded_bytes|0)s %(progress.total_bytes,progress.total_bytes_estimate|0)s %(progress.fragment_index|0)s %(progress.fragment_count|0)s",
           "--ignore-config", "--no-simulate", "--encoding", "utf-8",
           "--print", "after_move:FILEPATH %(filepath)s",
           "--print", "before_dl:TITLE %(title)s",
           item["url"]]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace")
    title = fpath = last_err = None
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("PROGRESS "):
            parts = line.split()
            try:
                done, total = float(parts[1]), float(parts[2])
                fragment, count = float(parts[3]), float(parts[4])
                pct = 100 * fragment / count if count > 0 else 100 * done / total if total > 0 else 0
                update_item(item["id"], progress=round(min(100, pct), 1))
            except (ValueError, IndexError):
                pass
        elif line.startswith("FILEPATH "):
            fpath = line[9:]
        elif line.startswith("[Merger]") and '"' in line:
            fpath = line.split('"')[1]
        elif line.startswith("TITLE "):
            title = line[6:]
        elif line.startswith("ERROR"):
            last_err = line
    proc.wait()
    if proc.returncode == 0 and fpath and fpath != "NA" and Path(fpath).is_file():
        update_item(item["id"], status=DONE, title=title,
                    file=fpath, error=None, progress=100)
        return True
    if proc.returncode == 0:
        last_err = "Downloader did not produce a verified output file."
    message = (last_err or "Download failed. Please try again.")[:200]
    if "[dailymotion]" in message and "not found" in message.lower():
        message = "Video deleted, private, or unavailable on Dailymotion. Choose another result."
    update_item(item["id"], status=FAILED,
                error=message, progress=0)
    return False


def download(item: dict, verbose: bool = True) -> bool:
    update_item(item["id"], status=DOWNLOADING)
    host = urllib.parse.urlparse(item["url"]).hostname or ""
    if host == "dailymotion.com" or host.endswith(".dailymotion.com"):
        check = dailymotion_availability(video_key(item["url"]))
        if check["available"] is False:
            update_item(item["id"], status=FAILED, progress=0, file=None,
                        error=check["availability_message"])
            return False
    if YTDLP_BIN.exists():
        try:
            return download_binary(item)
        except OSError:
            pass  # binary missing/corrupt -> embedded library below
    try:
        with yt_dlp.YoutubeDL(ytdlp_opts(item, verbose)) as ydl:
            info = ydl.extract_info(item["url"], download=True)
            out = str(Path(ydl.prepare_filename(info)).with_suffix(".mkv"))
        update_item(item["id"], status=DONE, title=info.get("title"),
                    file=out, error=None, progress=100)
        return True
    except Exception as e:
        update_item(item["id"], status=FAILED,
                    error=str(e).splitlines()[0][:200], progress=0)
        return False


def run() -> None:
    todo = [it for it in load_queue() if it["status"] in (PENDING, DOWNLOADING)]
    if not todo:
        print("Nothing to download.")
        return
    download_dir().mkdir(parents=True, exist_ok=True)
    ok = 0
    for it in todo:
        print(f"#{it['id']}  {it['url']}")
        if download(it):
            ok += 1
            print(f"    done: {load_queue() and it['id']}")
        else:
            print(f"    FAILED")
        time.sleep(0.5)
    print(f"\nFinished: {ok}/{len(todo)} succeeded. Files in {download_dir()}")


# ------------------------------ web dashboard ------------------------------

LOGO_SVG = ('<svg class="gt-logo" xmlns="http://www.w3.org/2000/svg" '
            'viewBox="0 0 496 148" role="img" aria-label="GETIT logo">'
            '<path class="l-stroke" d="M100 30H20V110H100V72H62M204 30H124V110H204'
            'M124 70H180M228 30H308M268 30V110M396 30H476M436 30V110" fill="none" '
            'stroke-width="18" stroke-linecap="square"/>'
            '<g fill="none" stroke-linecap="square">'
            '<path class="l-accent" d="M352 30V100M328 80L352 104L376 80" '
            'stroke-width="18"/>'
            '<path class="l-bar" d="M326 128H378" stroke-width="8"/></g></svg>')

FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
           "viewBox='0 0 496 148'%3E%3Crect width='496' height='148' rx='24' "
           "fill='%2307060B'/%3E%3Cpath d='M100 30H20V110H100V72H62M204 30H124"
           "V110H204M124 70H180M228 30H308M268 30V110M396 30H476M436 30V110' "
           "fill='none' stroke='%23F3EFFF' stroke-width='18' stroke-linecap='square'"
           "/%3E%3Cg fill='none' stroke-linecap='square'%3E%3Cpath d='M352 30V100"
           "M328 80L352 104L376 80' stroke='%23FF2BD6' stroke-width='18'/>"
           "%3Cpath d='M326 128H378' stroke='%2300E5FF' stroke-width='8'/>"
           "%3C/g%3E%3C/svg%3E")

PAGE = """<!doctype html><html data-theme="dark"><head><meta charset="utf-8">
<title>GETIT</title><link rel="icon" href="__FAVICON__">
<style>
@import url('https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700;900&family=Chakra+Petch:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;700&display=swap');
:root,[data-theme="dark"]{
--gt-font-display:"Orbitron","Eurostile",system-ui,sans-serif;
--gt-font-body:"Chakra Petch","Segoe UI",system-ui,sans-serif;
--gt-font-mono:"JetBrains Mono",ui-monospace,Menlo,Consolas,monospace;
--gt-radius:12px;--gt-radius-sm:8px;--gt-bg:#07060B;--gt-surface:#0F0D17;
--gt-surface-2:#1A1629;--gt-border:#2E2749;--gt-text:#F3EFFF;--gt-muted:#A8A2C4;
--gt-primary:#FF2BD6;--gt-secondary:#00E5FF;--gt-volt:#C6FF3D;--gt-on-primary:#0A0612;
--gt-glow-primary:0 0 0 1px rgba(255,43,214,.65),0 0 22px rgba(255,43,214,.55);
--gt-glow-secondary:0 0 0 1px rgba(0,229,255,.6),0 0 20px rgba(0,229,255,.4);
color-scheme:dark}
[data-theme="light"]{--gt-bg:#F4F1EA;--gt-surface:#FFF;--gt-surface-2:#ECE7F3;
--gt-border:#CFC7DF;--gt-text:#15111F;--gt-muted:#4A4460;--gt-primary:#C2008F;
--gt-secondary:#00707F;--gt-volt:#3B6600;--gt-on-primary:#FFF;
--gt-glow-primary:0 0 0 1px rgba(194,0,143,.5),0 6px 18px rgba(194,0,143,.28);
--gt-glow-secondary:0 0 0 1px rgba(0,112,127,.55),0 6px 16px rgba(0,112,127,.22);
color-scheme:light}
*,*::before,*::after{box-sizing:border-box}
body{margin:0;background:var(--gt-bg);color:var(--gt-text);
font-family:var(--gt-font-body);line-height:1.55;max-width:900px;
margin-left:auto;margin-right:auto;padding:2rem 1rem;
-webkit-font-smoothing:antialiased}
::selection{background:var(--gt-primary);color:var(--gt-on-primary)}
h1{font-family:var(--gt-font-display);font-size:1.1rem;font-weight:700;
display:flex;align-items:center;gap:.9rem;letter-spacing:.05em}
h1 svg{height:44px;width:auto}
.gt-logo .l-stroke{stroke:var(--gt-text)}
.gt-logo .l-accent{stroke:var(--gt-primary)}
.gt-logo .l-bar{stroke:var(--gt-secondary)}
.row{display:flex;gap:.6rem;align-items:center;margin:.45rem 0}
.grow{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
small{color:var(--gt-muted)}
.bar{height:8px;background:var(--gt-surface-2);border:1px solid var(--gt-border);
border-radius:4px;margin-top:.5rem;overflow:hidden}
.bar>i{display:block;height:100%;background:var(--gt-secondary);
box-shadow:var(--gt-glow-secondary);transition:width .4s}
.done{color:var(--gt-volt)}.failed{color:var(--gt-primary)}
.pending{color:var(--gt-muted)}.downloading{color:var(--gt-secondary)}
.connection{display:inline-flex;align-items:center;gap:8px;font-weight:700;
 border:1px solid currentColor;border-radius:999px;padding:3px 10px;font-size:13px}
.connection::before{content:'';width:8px;height:8px;border-radius:50%;background:currentColor}
.connection.done::before{box-shadow:0 0 8px currentColor}
.gt-card{background:var(--gt-surface);border:1px solid var(--gt-border);
border-radius:var(--gt-radius);padding:14px 16px;margin:.5rem 0;
transition:border-color .2s,box-shadow .25s}
.gt-card:hover{border-color:var(--gt-secondary);box-shadow:var(--gt-glow-secondary)}
.gt-input,.gt-select{font-family:var(--gt-font-mono);font-size:14px;
color:var(--gt-text);background:var(--gt-surface-2);
border:1px solid var(--gt-border);border-radius:var(--gt-radius-sm);
padding:10px 12px;min-height:42px;min-width:0;transition:border-color .15s,box-shadow .2s}
.gt-input{flex:1}
.gt-input::placeholder{color:var(--gt-muted)}
.gt-input:hover,.gt-select:hover{border-color:var(--gt-muted)}
.gt-input:focus-visible,.gt-select:focus-visible{outline:none;
border-color:var(--gt-secondary);box-shadow:var(--gt-glow-secondary)}
.gt-btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;
font-family:var(--gt-font-display);font-weight:700;font-size:12px;
letter-spacing:.12em;text-transform:uppercase;white-space:nowrap;
padding:10px 16px;min-height:42px;border-radius:var(--gt-radius-sm);
border:1px solid var(--gt-border);background:var(--gt-surface-2);
color:var(--gt-text);cursor:pointer;
transition:border-color .15s,color .15s,box-shadow .2s,transform .15s}
.gt-btn:hover{border-color:var(--gt-secondary);color:var(--gt-secondary);
box-shadow:var(--gt-glow-secondary)}
.gt-btn:active{transform:translateY(1px)}
.gt-btn:disabled{opacity:.45;cursor:not-allowed;box-shadow:none}
.gt-btn--primary{background:var(--gt-primary);border-color:var(--gt-primary);
color:var(--gt-on-primary)}
.gt-btn--primary:hover{color:var(--gt-on-primary);border-color:var(--gt-primary);
box-shadow:var(--gt-glow-primary)}
.gt-btn--sm{min-height:34px;padding:7px 12px;font-size:11px}
</style></head><body>
<h1>__LOGO__ <span style="font-size:.8rem;color:var(--gt-muted)">download queue</span>
<span class="grow"></span>
<button class="gt-btn gt-btn--sm" onclick="document.documentElement.dataset.theme=
document.documentElement.dataset.theme==='dark'?'light':'dark'">toggle</button></h1>
<form class="row" onsubmit="add(event)"><input class="gt-input" id="u" placeholder="Paste a YouTube URL..." autofocus>
<select class="gt-select" id="qsel"><option>best</option><option>2160p</option><option>1440p</option><option>1080p</option><option>720p</option><option>480p</option><option>audio</option></select>
<button class="gt-btn gt-btn--primary">Add</button></form>
<form class="row" onsubmit="dosearch(event)">
<input class="gt-input" id="s" placeholder="Search videos by title...">
<select class="gt-select" id="source" aria-label="Search platform"><option value="youtube">YouTube</option><option value="dailymotion">Dailymotion</option><option value="all">All sources</option></select>
<button class="gt-btn">Search</button></form>
<div class="row"><label for="minduration">Minimum duration (minutes)</label>
<input class="gt-input" id="minduration" type="number" min="0" step="any" placeholder="Any" oninput="page=0;renderRes()"></div>
<div id="resctl" class="row" style="display:none">
<input class="gt-input" id="filt" placeholder="filter title/uploader..." oninput="page=0;renderRes()">
<select class="gt-select" id="ord" onchange="page=0;renderRes()">
<option value="">order: relevance</option><option value="title">title</option>
<option value="duration">duration</option><option value="uploader">uploader</option></select>
<button class="gt-btn gt-btn--sm" onclick="page--;renderRes()">&lt;</button>
<small id="pg"></small>
<button class="gt-btn gt-btn--sm" onclick="page++;renderRes()">&gt;</button></div>
<div id="res"></div>
<div class="row"><small>Save to:</small>
<input class="gt-input" id="dir" onchange="setdir()"></div>
<div class="row">
<button class="gt-btn gt-btn--sm" onclick="fetch('/api/clear-history',{method:'POST'}).then(poll)">Clear history</button></div>
<div id="q"></div>
<footer class="gt-card"><div class="row" role="status" aria-live="polite">
<span id="connection" class="connection pending">Connecting</span>
<small id="meta">Waiting for server</small></div>
<small id="heartbeat">No successful update yet</small><br><small id="eng"></small></footer>
<footer style="text-align:center;margin-top:1.5rem"><small>enabled by <strong style="color:var(--gt-secondary)">nk</strong></small></footer>
<script>
let polling=false,missedPolls=0,lastSeen=null;
function connectionState(state,label){const el=document.getElementById('connection');
 el.className='connection '+state;el.textContent=label;}
function heartbeat(){document.getElementById('heartbeat').textContent=lastSeen
 ?'Last response '+Math.floor((Date.now()-lastSeen)/1000)+'s ago · '+location.host
 :'Waiting for first response · '+location.host;}
setInterval(heartbeat,1000);
async function setdir(){const d=document.getElementById('dir');
 await fetch('/api/config?download_dir='+encodeURIComponent(d.value),{method:'POST'});}
fetch('/api/config').then(r=>r.json()).then(c=>{document.getElementById('dir').value=c.download_dir;
 document.getElementById('eng').textContent='v'+c.app+' · engine: '+c.engine+(c.ytdlp?' '+c.ytdlp:'');});
async function add(e){e.preventDefault();const u=document.getElementById('u');
 const q=document.getElementById('qsel'),v=u.value;u.value='';
 await fetch('/api/add?url='+encodeURIComponent(v)+'&quality='+q.value,{method:'POST'});poll();}
async function act(id,a){await fetch('/api/'+a+'?id='+id,{method:'POST'});poll();}
let RES=[],page=0,QIDS=new Set();const PER=6;
function vid(u){const m=u.match(/[?&]v=([a-zA-Z0-9_-]+)/)
 ||u.match(/youtu[.]be[/]([a-zA-Z0-9_-]+)/)
 ||u.match(/[/]video[/]([a-zA-Z0-9_-]+)/);return m?m[1]:u;}
function qsync(items){QIDS=new Set(items.map(it=>vid(it.url)));}
async function dosearch(e){e.preventDefault();const s=document.getElementById('s');
 const r=await fetch('/api/search?q='+encodeURIComponent(s.value)+'&n=25&source='+document.getElementById('source').value);
 RES=await r.json();page=0;
 document.getElementById('resctl').style.display=RES.error?'none':'flex';
 renderRes();}
function durationMatches(seconds, minutes){
 const minimum=Math.max(0,Number(minutes)||0)*60;
 return minimum===0||(Number.isFinite(seconds)&&seconds>=minimum);}
function renderRes(){
 const f=(document.getElementById('filt').value||'').toLowerCase(),
       o=document.getElementById('ord').value;
 let v=RES.error?[]:RES.filter(x=>!QIDS.has(vid(x.url)))
 .filter(x=>durationMatches(x.duration,document.getElementById('minduration').value))
 .filter(x=>!f||(x.title||'').toLowerCase().includes(f)||(x.uploader||'').toLowerCase().includes(f));
 if(o==='title')v.sort((a,b)=>(a.title||'').localeCompare(b.title||''));
 if(o==='uploader')v.sort((a,b)=>(a.uploader||'').localeCompare(b.uploader||''));
 if(o==='duration')v.sort((a,b)=>(a.duration||0)-(b.duration||0));
 const np=Math.max(1,Math.ceil(v.length/PER));page=Math.min(Math.max(0,page),np-1);
 document.getElementById('pg').textContent=(page+1)+'/'+np+' ('+v.length+')';
 document.getElementById('res').innerHTML=(RES.error?`<small>${RES.error}</small>`:
  v.slice(page*PER,page*PER+PER).map((x,i)=>{const g=page*PER+i;
  return `<div class="gt-card"><div class="row"><span class="grow">${x.title||''}
   <small>${x.uploader||''}${x.duration?' · '+Math.floor(x.duration/60)+':'+String(Math.floor(x.duration%60)).padStart(2,'0'):''}</small></span>
   <button class="gt-btn gt-btn--sm" onclick="info('${encodeURIComponent(x.url)}',${g})">info</button>
   <button class="gt-btn gt-btn--sm" ${x.available===false?'disabled':''} onclick="addurl('${encodeURIComponent(x.url)}')">+ queue</button>
   <button class="gt-btn gt-btn--primary gt-btn--sm" ${x.available===false?'disabled':''} onclick="getnow('${encodeURIComponent(x.url)}')">GETIT</button></div>
   ${x.availability_message?`<small class="${x.available===false?'failed':'pending'}">${x.availability_message}</small>`:''}
   <div id="inf${g}"></div><small>${x.url}</small></div>`;}).join(''))||'';}
async function info(u,i){const el=document.getElementById('inf'+i);el.innerHTML='<small>...</small>';
 const r=await fetch('/api/info?url='+u),v=await r.json();
 el.innerHTML=v.error?`<small>${v.error}</small>`:
  `<small>max ${v.max_res} | ~${v.est_size?(v.est_size/1e6).toFixed(0)+'MB':'?'} | ${v.duration?Math.floor(v.duration/60)+':'+String(Math.floor(v.duration%60)).padStart(2,'0'):'?'} | best: ${v.best_format}</small>`;}
async function getnow(u){await fetch('/api/getnow?url='+u+'&quality='+document.getElementById('qsel').value,{method:'POST'});poll();}
async function addurl(u){await fetch('/api/add?url='+u+'&quality='+document.getElementById('qsel').value,{method:'POST'});poll();}
async function poll(){
 if(polling)return;polling=true;
 try{
 const r=await fetch('/api/queue',{signal:AbortSignal.timeout(4000),cache:'no-store'});
 if(!r.ok)throw Error('Server returned '+r.status);
 const items=await r.json(),q=document.getElementById('q');
 if(!Array.isArray(items))throw Error('Invalid queue response');
 missedPolls=0;lastSeen=Date.now();connectionState('done','Live');heartbeat();
 qsync(items);
 if(RES.length&&!RES.error&&document.getElementById('resctl').style.display!=='none')renderRes();
 q.innerHTML=items.map(it=>{const lbl=it.title||it.url;
  const btns=(it.status==='pending'||it.status==='failed')?`<button class="gt-btn gt-btn--sm" onclick="act(${it.id},'remove')">x</button>`:'';
  return `<div class="gt-card"><div class="row"><b class="${it.status}">${it.status}</b>
   <span class="grow">#${it.id} ${lbl}</span><small>${it.quality||'best'}</small>${btns}</div>
   ${it.status==='downloading'?`<small>${Number(it.progress||0).toFixed(1)}% (current stream)</small><div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${it.progress||0}"><i style="width:${it.progress||0}%"></i></div>`:''}
   ${it.file?`<small>${it.file}</small><br>`:''}
   ${it.error?`<small>${it.error}</small>`:''}</div>`;}).join('')||'<p><small>Queue is empty.</small></p>';
 const count=s=>items.filter(it=>it.status===s).length;
 document.getElementById('meta').textContent=count('downloading')+' downloading · '+count('pending')+' queued · '+count('done')+' completed · '+count('failed')+' failed';
 }catch(e){missedPolls++;connectionState(missedPolls>=3?'failed':'pending',missedPolls>=3?'Offline':'Reconnecting');
 document.getElementById('meta').textContent='Retrying automatically · displayed queue may be out of date';heartbeat();
 }finally{polling=false;}}
poll();setInterval(poll,1000);
</script></body></html>""".replace("__LOGO__", LOGO_SVG).replace("__FAVICON__", FAVICON)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype="text/html", code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # keep console clean
        pass

    def do_GET(self):
        if self.path.startswith("/api/queue"):
            self._send(json.dumps(load_queue()).encode(), "application/json")
        elif self.path.startswith("/api/search"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = qs.get("q", [""])[0]
            n = int(qs.get("n", ["25"])[0])
            try:
                res = platform_search(q, n, qs.get("source", ["youtube"])[0]) if q else []
                self._send(json.dumps(res).encode(), "application/json")
            except Exception as e:
                self._send(json.dumps({"error": str(e)}).encode(),
                           "application/json")
        elif self.path.startswith("/api/info"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                self._send(json.dumps(video_info(qs["url"][0])).encode(),
                           "application/json")
            except Exception as e:
                self._send(json.dumps({"error": str(e).splitlines()[0][:200]}).encode(),
                           "application/json")
        elif self.path.startswith("/api/config"):
            self._send(json.dumps({"download_dir": str(download_dir()),
                                   "ytdlp": UPDATED_VERSION["tag"],
                                   "engine": "auto-updated" if YTDLP_BIN.exists()
                                             else "embedded",
                                   "app": APP_VERSION}).encode(),
                       "application/json")
        else:
            self._send(PAGE.encode())

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/api/add" and qs.get("url"):
            enqueue([qs["url"][0]], qs.get("quality", ["best"])[0])
        elif u.path == "/api/remove" and qs.get("id"):
            i = int(qs["id"][0])
            save_queue([it for it in load_queue() if it["id"] != i])
        elif u.path == "/api/config" and qs.get("download_dir"):
            set_download_dir(qs["download_dir"][0])
        elif u.path == "/api/clear-history":
            save_queue([it for it in load_queue()
                        if it["status"] not in (DONE, FAILED)])
        elif u.path == "/api/getnow" and qs.get("url"):
            q = qs.get("quality", ["best"])[0]
            iid = enqueue([qs["url"][0]], q)[0]
            update_item(iid, status=DOWNLOADING)
            threading.Thread(target=download,
                             args=({"id": iid, "url": qs["url"][0],
                                    "quality": q},),
                             kwargs={"verbose": False}, daemon=True).start()
        elif u.path == "/api/retry" and qs.get("id"):
            update_item(int(qs["id"][0]), status=PENDING, error=None, progress=0)
        self._send(b'{"ok":true}', "application/json")


def worker(stop: threading.Event):
    while not stop.is_set():
        item = next((it for it in load_queue() if it["status"] == PENDING), None)
        if item is None:
            stop.wait(2.0)
            continue
        ok = download(item, verbose=False)
        print(f"[worker] #{item['id']} {'done' if ok else 'failed'}: {item['url']}",
              flush=True)


def install() -> None:
    """Create a desktop shortcut / app entry that launches the dashboard."""
    frozen = getattr(sys, "frozen", False)
    exe = Path(sys.executable).resolve()
    target = str(exe) if frozen else f'"{exe}" "{Path(__file__).resolve()}"'
    args = "" if frozen else " serve"

    if sys.platform == "win32":
        import subprocess
        def make_lnk(lnk: Path):
            if frozen:
                tp, ta = str(exe), "serve"
            else:
                tp, ta = str(exe), f'"{Path(__file__).resolve()}" serve'
            ps = ("$w=New-Object -ComObject WScript.Shell;"
                  f"$s=$w.CreateShortcut('{lnk}');$s.TargetPath='{tp}';"
                  f"$s.Arguments='{ta}';$s.WorkingDirectory='{ROOT}';$s.Save()")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
        lnk = Path.home() / "Desktop" / "GETIT.lnk"
        start = Path.home() / ("AppData/Roaming/Microsoft/Windows/Start Menu/"
                               "Programs/Startup/GETIT.lnk")
        make_lnk(lnk); make_lnk(start)
        print(f"Shortcuts created:\n  {lnk}\n  {start} (auto-start)")
    elif sys.platform == "darwin":
        app = Path.home() / "Applications" / "GETIT.command"
        app.parent.mkdir(exist_ok=True)
        app.write_text(f"#!/bin/bash\n{target} serve\n", encoding="utf-8")
        app.chmod(0o755)
        print(f"Launcher created: {app}  (double-click it, or drag to Dock)")
    else:  # linux
        desk = Path.home() / ".local/share/applications/getit.desktop"
        desk.parent.mkdir(parents=True, exist_ok=True)
        desk.write_text(
            "[Desktop Entry]\nType=Application\nName=GETIT\n"
            f"Exec={target}{args}\nPath={ROOT}\nTerminal=false\n"
            "Categories=Network;\n", encoding="utf-8")
        desk.chmod(0o755)
        print(f"Launcher created: {desk}  (find 'GETIT' in your app menu)")


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def ask_port(default: int = 8080) -> int:
    while True:
        raw = input(f"Port for the dashboard [{default}]: ").strip()
        if not raw:
            port = default
        elif not raw.isdigit() or not (1 <= int(raw) <= 65535):
            print("  not a valid port number (1-65535)")
            continue
        else:
            port = int(raw)
        if port_free(port):
            return port
        print(f"  port {port} is already in use")


def serve(port: int | None) -> None:
    if port is None:
        port = ask_port()
    elif not port_free(port):
        print(f"Port {port} is in use.")
        port = ask_port()
    download_dir().mkdir(parents=True, exist_ok=True)
    # anything left mid-flight by a previous run goes back to pending
    for it in load_queue():
        if it["status"] == DOWNLOADING:
            update_item(it["id"], status=PENDING, progress=0)
    stop = threading.Event()
    t = threading.Thread(target=worker, args=(stop,), daemon=True)
    t.start()
    threading.Thread(target=ytdlp_updater, args=(stop,), daemon=True).start()
    threading.Thread(target=app_updater, args=(stop,), daemon=True).start()
    url = f"http://localhost:{port}"
    print(f"Dashboard: {url}\nDownloads: {download_dir()}\nCtrl+C to stop.")
    try:
        webbrowser.open(url)
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            import ctypes
            window = ctypes.windll.kernel32.GetConsoleWindow()
            if window:
                ctypes.windll.user32.ShowWindow(window, 6)
    except Exception:
        pass
    try:
        class Server(ThreadingHTTPServer):
            # Windows: forbid a second process hijacking the port
            allow_reuse_address = sys.platform != "win32"

            def server_bind(self):
                if sys.platform == "win32":
                    self.socket.setsockopt(socket.SOL_SOCKET,
                                           socket.SO_EXCLUSIVEADDRUSE, 1)
                super().server_bind()

        Server(("0.0.0.0", port), Handler).serve_forever()
    except KeyboardInterrupt:
        stop.set()


def main() -> None:
    sys.stdout.reconfigure(errors="replace")
    p = argparse.ArgumentParser(prog="getit", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("install", help="Create desktop shortcut / autostart entry")
    a = sub.add_parser("add"); a.add_argument("urls", nargs="+")
    a.add_argument("-q", "--quality", default="best",
                   help="best, 2160p, 1440p, 1080p, 720p, 480p, audio, or a "
                        "raw yt-dlp selector like '137+140'")
    f = sub.add_parser("formats"); f.add_argument("url")
    se = sub.add_parser("search"); se.add_argument("query", nargs="+")
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=None)
    sub.add_parser("run"); sub.add_parser("list")
    r = sub.add_parser("remove"); r.add_argument("id", type=int)
    sub.add_parser("retry"); sub.add_parser("clear")
    sub.add_parser("clear-history")
    sd = sub.add_parser("setdir", help="Show or set the download folder")
    sd.add_argument("path", nargs="?")
    args = p.parse_args()

    # double-clicked exe / bare 'getit.py' -> start the dashboard
    if getattr(args, "cmd", None) is None:
        args.cmd = "serve"
        args.port = None

    {"add": lambda: add(args.urls, args.quality), "run": run, "list": show,
     "install": install,
     "formats": lambda: formats(args.url),
     "search": lambda: cli_search(" ".join(args.query)),
     "remove": lambda: remove(args.id), "retry": retry, "clear": clear,
     "clear-history": clear_history,
     "serve": lambda: serve(args.port),
     "setdir": lambda: print(f"Downloads: {set_download_dir(args.path)}"
                            if args.path else
                            f"Downloads: {download_dir()}")}[args.cmd]()


if __name__ == "__main__":
    main()
