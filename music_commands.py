"""DIABLO music commands: YouTube search, persistent queue and audio downloads.

This module deliberately does not claim in-game voice playback: the current TCP
client has no audio/Team Voice transport implementation.
"""
import asyncio
import json
import os
import re
import time
from pathlib import Path

_SEARCH_RESULTS = {}
_QUEUES = {}
_VOLUMES = {}
_CURRENT = {}


def _key(chat_id, uid):
    return str(chat_id or uid)


def _music_dir():
    root = Path(os.environ.get("DIABLO_DATA_DIR", "data")) / "music_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _playlist_path(uid):
    return _music_dir() / f"queue_{uid}.json"


def _downloads_path(uid):
    return _music_dir() / f"downloads_{uid}.json"


def _load_json(path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, type(default)) else default
    except Exception:
        return default


def _load_queue(uid):
    return _load_json(_playlist_path(uid), [])


def _save_queue(uid, queue):
    try:
        _playlist_path(uid).write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[MUSIC QUEUE SAVE] {exc}")


def _load_downloads(uid):
    return _load_json(_downloads_path(uid), [])


def _save_downloads(uid, items):
    _downloads_path(uid).write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _search_sync(query):
    from yt_dlp import YoutubeDL

    query = query.strip()
    if not query:
        return []
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "noplaylist": True,
        "ignoreerrors": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 2,
        "remote_components": ["ejs:github"],
        "default_search": "ytsearch5",
    }
    errors = []
    # Use SoundCloud as a fallback when YouTube blocks unauthenticated hosting IPs.
    for target, source in ((f"ytsearch5:{query}", "YouTube"), (f"scsearch5:{query}", "SoundCloud")):
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
            entries = (info or {}).get("entries") or []
            out = []
            for item in entries:
                if not item:
                    continue
                vid = item.get("id")
                url = item.get("webpage_url") or item.get("url")
                if not url and vid and source == "YouTube":
                    url = f"https://www.youtube.com/watch?v={vid}"
                if not url:
                    continue
                out.append({
                    "id": str(vid or ""),
                    "title": str(item.get("title") or "Unknown"),
                    "url": url,
                    "duration": item.get("duration_string") or item.get("duration") or "?",
                    "source": source,
                })
                if len(out) == 5:
                    break
            if out:
                return out
        except Exception as exc:
            errors.append(f"{source}: {exc}")
    if errors:
        raise RuntimeError(" | ".join(errors))
    return []


def _download_sync(item, uid):
    from yt_dlp import YoutubeDL

    folder = _music_dir() / f"user_{re.sub(r'[^0-9A-Za-z_-]', '_', str(uid))}"
    folder.mkdir(parents=True, exist_ok=True)
    common = {
        "format": "bestaudio/best",
        "outtmpl": str(folder / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "extractor_retries": 3,
        "remote_components": ["ejs:github"],
    }
    # Optional private cookies file for YouTube; never commit cookies to GitHub.
    cookies_file = os.environ.get("YTDLP_COOKIES_FILE") or os.environ.get("YOUTUBE_COOKIES_FILE")
    if cookies_file and os.path.isfile(cookies_file):
        common["cookiefile"] = cookies_file
    # Prefer MP3 when FFmpeg exists; fall back to the original audio container
    # on hosts where FFmpeg is not installed.
    info = None
    prepared = None
    try:
        opts = dict(common)
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(item["url"], download=True)
            prepared = ydl.prepare_filename(info)
    except Exception as exc:
        if "ffmpeg" in str(exc).lower() or "postprocessor" in str(exc).lower():
            print(f"[MUSIC] FFmpeg unavailable; saving original audio: {exc}")
            with YoutubeDL(common) as ydl:
                info = ydl.extract_info(item["url"], download=True)
                prepared = ydl.prepare_filename(info)
        elif "youtube" in str(item.get("url", "")).lower() or "sign in to confirm" in str(exc).lower() or "not a bot" in str(exc).lower():
            # Hosting IPs are frequently challenged by YouTube. Try the same title on SoundCloud.
            fallback_query = f"scsearch5:{item.get('title', '')}"
            print(f"[MUSIC] YouTube blocked this request; trying SoundCloud: {fallback_query}")
            # Search SoundCloud with full entries (flat search results may omit
            # webpage_url), then try several candidates instead of failing on
            # the first unavailable/region-blocked track.
            fallback_opts = dict(common)
            fallback_opts.pop("postprocessors", None)
            fallback_opts["extract_flat"] = False
            fallback_opts["default_search"] = "scsearch10"
            fallback_opts["ignoreerrors"] = True
            with YoutubeDL(fallback_opts) as ydl:
                fallback = ydl.extract_info(fallback_query, download=False)
                choices = []
                for candidate in (fallback or {}).get("entries", []) or []:
                    if not candidate:
                        continue
                    candidate_url = candidate.get("webpage_url") or candidate.get("original_url") or candidate.get("url")
                    if isinstance(candidate_url, str) and candidate_url.startswith("http"):
                        choices.append((candidate_url, candidate))
                if not choices:
                    raise RuntimeError("YouTube challenged this host and SoundCloud returned no usable track URLs") from exc
                last_error = None
                for candidate_url, candidate in choices[:5]:
                    try:
                        with YoutubeDL(common) as ydl:
                            info = ydl.extract_info(candidate_url, download=True)
                            prepared = ydl.prepare_filename(info)
                        break
                    except Exception as fallback_exc:
                        last_error = fallback_exc
                else:
                    raise RuntimeError(f"SoundCloud candidates could not be downloaded: {last_error}") from exc
        else:
            raise

    path = Path(prepared)
    mp3_path = path.with_suffix(".mp3")
    if mp3_path.exists():
        path = mp3_path
    elif not path.exists():
        candidates = sorted(folder.glob(f"{info.get('id', '*')}.*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            raise FileNotFoundError("yt-dlp completed but no audio file was created")
        path = candidates[0]
    return {
        "id": str(info.get("id") or item.get("id") or ""),
        "title": str(info.get("title") or item.get("title") or path.stem),
        "path": str(path),
        "url": str(info.get("webpage_url") or item.get("url") or ""),
        "duration": info.get("duration_string") or info.get("duration") or "?",
        "downloaded_at": int(time.time()),
    }

async def handle_music_command(message, uid, chat_id, chat_type, key, iv, sender_uid=None):
    """Return True when a music command was handled; False for normal TCP commands."""
    raw = (message or "").strip()
    low = raw.lower()
    room_key = _key(chat_id, uid)
    user_key = str(uid)
    queue = _QUEUES.setdefault(user_key, _load_queue(uid))
    downloads = _load_downloads(uid)

    async def reply(text):
        from bot_core import safe_send_message
        await safe_send_message(chat_type, text, sender_uid or uid, chat_id, key, iv)

    async def search(query):
        await reply(f"[00FFFF]Searching YouTube: {query}")
        try:
            results = await asyncio.to_thread(_search_sync, query)
            _SEARCH_RESULTS[room_key] = results
            if not results:
                await reply("[FF0000]No results found. Try the full song title or artist name.")
                return
            lines = [f"[FFFF00]DIABLO MUSIC RESULTS: {query}"]
            for i, item in enumerate(results, 1):
                title = item["title"].replace("\n", " ")[:55]
                lines.append(f"[FFFFFF]{i}. [00FFFF]{title} [AAAAAA]({item['duration']})")
            lines.append("[00FF00]Select/download with !1, !2, !3, !4 or !5.")
            await reply("\n".join(lines))
        except Exception as exc:
            print(f"[MUSIC SEARCH ERROR] {type(exc).__name__}: {exc}")
            await reply("[FF0000]Search failed on YouTube and SoundCloud. Check yt-dlp update and host network.")
    
    async def download_result(index):
        results = _SEARCH_RESULTS.get(room_key, [])
        if not results:
            await reply("[FFFF00]No active search. Use /play <song name> first.")
            return
        if index < 1 or index > len(results):
            await reply(f"[FF0000]Choose a result from 1 to {len(results)}.")
            return
        item = results[index - 1]
        await reply(f"[00FFFF]Downloading: {item['title'][:55]}")
        try:
            downloaded = await asyncio.to_thread(_download_sync, item, uid)
            downloads = _load_downloads(uid)
            downloads = [d for d in downloads if d.get("id") != downloaded.get("id")]
            downloads.insert(0, downloaded)
            _save_downloads(uid, downloads[:50])
            queue.append(downloaded)
            _save_queue(uid, queue)
            _CURRENT[user_key] = downloaded
            playback_note = ""
            try:
                import bot_core as voice_core
                voice = getattr(voice_core, "_voice_client", None)
                if voice is not None and getattr(voice, "running", False):
                    volume = max(0.1, min(5.0, _VOLUMES.get(user_key, 100) / 100.0))
                    if await voice_core.voice_play_file(downloaded["path"], volume=volume):
                        playback_note = "\\n[00FF00]Playing now in Team Voice."
                    else:
                        playback_note = "\\n[FF0000]Downloaded, but playback failed. Check FFmpeg/libopus."
                else:
                    playback_note = "\\n[FFFF00]Downloaded. Accept the team invite, then use /play 1 to play it."
            except Exception as play_exc:
                print(f"[MUSIC AUTOPLAY ERROR] {type(play_exc).__name__}: {play_exc}")
                playback_note = "\\n[FF0000]Downloaded, but playback failed. Check Team Voice logs."
            await reply(
                f"[00FF00]Downloaded successfully: [00FFFF]{downloaded['title'][:55]}\\n"
                f"[FFFFFF]Saved: {Path(downloaded['path']).name}\\n"
                f"[FFFFFF]Saved list: /downloads\\n"
                f"[FFFFFF]Play saved item: /play {downloads.index(downloaded) + 1}"
                f"{playback_note}"
            )
        except Exception as exc:
            print(f"[MUSIC DOWNLOAD ERROR] {type(exc).__name__}: {exc}")
            await reply("[FF0000]Download failed. YouTube may be blocking this host; SoundCloud fallback was also unavailable. Check host logs.")

    if low in ("/music", "/musichelp", "/music_help"):
        await reply(
            "[FFFF00]DIABLO MUSIC COMMANDS\n"
            "[00FFFF]/play <song> - Search YouTube\n"
            "[00FFFF]/play - Show current search results\n"
            "[00FFFF]!1 to !5 - Select/download a search result\n"
            "[00FFFF]/search <song> - Search YouTube\n"
            "[00FFFF]/downloads - Show downloaded songs\n"
            "[00FFFF]/queue - Show download queue\n"
            "[00FFFF]/remove <number> - Remove queue item\n"
            "[00FFFF]/skip /np /say <text>\n"
            "[AAAAAA]TTS speaks in the connected Team Voice room. Accept a team invite first."
        )
        return True

    # Accept both /play 1 and compact /play1 syntax for saved downloads.
    compact_play = re.fullmatch(r"/play([1-9][0-9]*)", low)
    if compact_play or low.startswith("/play "):
        # /play1 has no whitespace argument; /play 1 does.
        arg = compact_play.group(1) if compact_play else raw.split(maxsplit=1)[1].strip()
        if arg.isdigit():
            index = int(arg)
            saved = _load_downloads(uid)
            if index < 1 or index > len(saved):
                await reply(f"[FF0000]Downloaded song not found. Use /downloads (1-{len(saved)}).")
                return True
            item = saved[index - 1]
            path = Path(str(item.get("path", "")))
            if not path.is_file():
                await reply("[FF0000]Saved audio file is missing. Select it again with !1 to !5.")
                return True
            try:
                import bot_core as voice_core
                voice = getattr(voice_core, "_voice_client", None)
                if voice is None or not getattr(voice, "running", False):
                    await reply("[FFFF00]Team Voice is not connected. Accept the team invite first.")
                else:
                    volume = max(0.1, min(5.0, _VOLUMES.get(user_key, 100) / 100.0))
                    played = await voice_core.voice_play_file(str(path), volume=volume)
                    if played:
                        _CURRENT[user_key] = item
                        await reply(f"[00FF00]Now playing: [00FFFF]{item.get('title','Unknown')}")
                    else:
                        await reply("[FF0000]Playback failed. Check FFmpeg/libopus and Team Voice logs.")
            except Exception as exc:
                print(f"[MUSIC PLAY ERROR] {type(exc).__name__}: {exc}")
                await reply("[FF0000]Playback failed. Check Team Voice connection and FFmpeg/libopus.")
        else:
            await search(arg)
        return True

    if low == "/play":
        results = _SEARCH_RESULTS.get(room_key, [])
        if results:
            lines = ["[FFFF00]LATEST YOUTUBE SEARCH RESULTS"]
            lines += [f"[FFFFFF]{i}. [00FFFF]{x['title'][:55]}" for i, x in enumerate(results, 1)]
            lines.append("[00FF00]Use !1 to !5 to select/download a result.")
            await reply("\n".join(lines))
        elif queue:
            lines = ["[FFFF00]DIABLO DOWNLOAD QUEUE"]
            lines += [f"[FFFFFF]{i}. [00FFFF]{str(x.get('title','Unknown'))[:50]}" for i, x in enumerate(queue[:15], 1)]
            lines.append("[AAAAAA]Use /downloads to view saved audio files.")
            await reply("\n".join(lines))
        else:
            await reply("[FFFF00]Use /play <song name> to search and download music.")
        return True

    if low.startswith("/search "):
        await search(raw.split(maxsplit=1)[1].strip())
        return True
    if low == "/search":
        await reply("[FFFF00]Usage: /search <song>")
        return True

    if low in ("!1", "!2", "!3", "!4", "!5"):
        idx = int(low[1:])
        await download_result(idx)
        return True

    if low in ("/downloads", "/downloaded"):
        downloads = _load_downloads(uid)
        if not downloads:
            await reply("[FFFF00]No downloaded songs yet. Use /play <song name>.")
        else:
            lines = ["[FFFF00]DOWNLOADED SONGS"]
            for i, item in enumerate(downloads[:15], 1):
                lines.append(f"[FFFFFF]{i}. [00FFFF]{str(item.get('title','Unknown'))[:52]}")
            lines.append("[00FF00]Play a saved song with /play <number> (example: /play 1).")
            await reply("\n".join(lines))
        return True

    if low in ("/queue", "/playlist"):
        if not queue:
            await reply("[FFFF00]Queue is empty. Use /play <song name>.")
        else:
            lines = ["[FFFF00]DIABLO MUSIC QUEUE"]
            lines += [f"[FFFFFF]{i}. [00FFFF]{str(item.get('title','Unknown'))[:48]}" for i, item in enumerate(queue[:15], 1)]
            await reply("\n".join(lines))
        return True

    if low.startswith("/remove "):
        arg = raw.split(maxsplit=1)[1].strip()
        if not arg.isdigit() or not (1 <= int(arg) <= len(queue)):
            await reply(f"[FF0000]Usage: /remove <number> (1-{len(queue)})")
        else:
            removed = queue.pop(int(arg) - 1)
            _save_queue(uid, queue)
            await reply(f"[00FF00]Removed: {str(removed.get('title','Unknown'))[:55]}")
        return True

    if low == "/skip":
        if not queue:
            await reply("[FFFF00]Queue is empty.")
        else:
            item = queue.pop(0)
            _save_queue(uid, queue)
            _CURRENT[user_key] = item
            await reply(f"[00FFFF]Selected next download: {str(item.get('title','Unknown'))[:55]}\n[AAAAAA]Voice playback transport is not available in this build.")
        return True

    if low in ("/say",) or low.startswith("/say "):
        text_value = raw[4:].strip()
        if not text_value:
            await reply("[FFFF00]Usage: /say <text>")
            return True
        if len(text_value) > 500:
            await reply("[FF0000]Text too long. Maximum 500 characters.")
            return True
        out_file = _music_dir() / f"say_{user_key}_{time.time_ns()}.mp3"
        try:
            import edge_tts
            import bot_core as voice_core

            voice_name = os.environ.get("DIABLO_TTS_VOICE") or ("bn-BD-PradeepNeural" if re.search(r"[\u0980-\u09FF]", text_value) else "en-US-ChristopherNeural")
            tts = edge_tts.Communicate(text_value, voice_name, rate="-10%", pitch="-15Hz")
            await tts.save(str(out_file))
            if not out_file.exists() or out_file.stat().st_size < 256:
                raise RuntimeError("TTS returned an empty audio file")

            # Wait up to 15 seconds for the Team Voice handshake after invite acceptance.
            voice = None
            for _ in range(30):
                voice = getattr(voice_core, "_voice_client", None)
                if voice is not None and getattr(voice, "running", False) and getattr(voice, "transport", None):
                    break
                voice = None
                await asyncio.sleep(0.5)

            if voice is None:
                await reply("[FFFF00]TTS created, but Team Voice is not connected. Accept the team invite and try /say again.")
                return True

            volume = max(0.1, min(5.0, _VOLUMES.get(user_key, 100) / 100.0))
            played = await voice_core.voice_play_file(str(out_file), volume=volume)
            if played:
                await reply(f"[00FF00]Speaking in Team Voice: [00FFFF]{text_value[:90]}")
            else:
                await reply("[FF0000]Could not send TTS audio to Team Voice. Check FFmpeg/libopus and voice connection logs.")
        except Exception as exc:
            print(f"[MUSIC TTS ERROR] {type(exc).__name__}: {exc}")
            await reply("[FF0000]Say failed. Check edge-tts, FFmpeg/libopus and Team Voice logs.")
        finally:
            try:
                out_file.unlink(missing_ok=True)
            except Exception:
                pass
        return True

    if low in ("/pause", "/resume", "/stop"):
        try:
            import bot_core as voice_core
            voice = getattr(voice_core, "_voice_client", None)
            if voice is None or not getattr(voice, "running", False):
                await reply("[FFFF00]Team Voice is not connected.")
            elif low == "/pause":
                voice.paused = True
                await reply("[00FF00]Voice playback paused.")
            elif low == "/resume":
                voice.paused = False
                await reply("[00FF00]Voice playback resumed.")
            else:
                voice.queue.clear()
                voice.paused = False
                await reply("[00FF00]Voice playback stopped.")
        except Exception as exc:
            print(f"[MUSIC VOICE CONTROL ERROR] {exc}")
            await reply("[FF0000]Voice control failed. Check voice connection logs.")
        return True

    if low.startswith("/volup") or low.startswith("/voldown"):
        parts = raw.split()
        try:
            amount = int(parts[1]) if len(parts) > 1 else 15
        except ValueError:
            amount = 15
        current = _VOLUMES.get(user_key, 100)
        current = min(500, max(10, current + (amount if low.startswith("/volup") else -amount)))
        _VOLUMES[user_key] = current
        await reply(f"[00FF00]TTS volume set to {current}%.")
        return True

    if low in ("/status", "/ping", "/pingmusic"):
        try:
            import bot_core as voice_core
            voice = getattr(voice_core, "_voice_client", None)
            voice_status = "connected" if voice is not None and getattr(voice, "running", False) else "not connected"
        except Exception:
            voice_status = "not connected"
        await reply(f"[00FF00]Music online | Queue: {len(queue)} | Downloads: {len(_load_downloads(uid))} | Team Voice: {voice_status}.")
        return True

    if low in ("/np", "/nowplaying"):
        current = _CURRENT.get(user_key)
        if current:
            await reply(f"[00FFFF]Selected/downloaded: {str(current.get('title','Unknown'))[:55]}")
        elif queue:
            await reply(f"[00FFFF]Next in queue: {str(queue[0].get('title','Unknown'))[:55]}")
        else:
            await reply("[FFFF00]Nothing selected.")
        return True

    return False
