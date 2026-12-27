"""DIABLO Music command handlers (command/API layer only; no extra game login)."""
import asyncio
import json
import os
import time
from pathlib import Path

_SEARCH_RESULTS = {}
_QUEUES = {}
_VOLUMES = {}
_CURRENT = {}


def _key(chat_id, uid):
    return str(chat_id or uid)


def _playlist_path(uid):
    root = Path(os.environ.get("DIABLO_DATA_DIR", "data")) / "music_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"queue_{uid}.json"


def _load_queue(uid):
    try:
        data = json.loads(_playlist_path(uid).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_queue(uid, queue):
    try:
        _playlist_path(uid).write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[MUSIC QUEUE SAVE] {exc}")


def _search_sync(query):
    from yt_dlp import YoutubeDL
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True,
            "noplaylist": True, "default_search": "ytsearch5"}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
    entries = info.get("entries") or []
    out = []
    for item in entries[:5]:
        if not item:
            continue
        vid = item.get("id")
        url = item.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        if not url:
            continue
        out.append({"id": vid, "title": item.get("title") or "Unknown", "url": url,
                    "duration": item.get("duration_string") or item.get("duration") or "?"})
    return out


async def handle_music_command(message, uid, chat_id, chat_type, key, iv, sender_uid=None):
    """Return True when a music command was handled; False for normal TCP commands."""
    raw = (message or "").strip()
    low = raw.lower()
    room_key = _key(chat_id, uid)
    queue = _QUEUES.setdefault(str(uid), _load_queue(uid))

    async def reply(text):
        from bot_core import safe_send_message
        await safe_send_message(chat_type, text, sender_uid or uid, chat_id, key, iv)

    if low in ("/music", "/musichelp", "/music_help"):
        await reply(
            "[FFFF00]DIABLO MUSIC COMMANDS\n"
            "[00FFFF]/search <song> - Search YouTube\n"
            "[00FFFF]!1 to !5 - Select a search result\n"
            "[00FFFF]/play [number] - Show/select audio source\n"
            "[00FFFF]/queue - Show queue | /remove <number> - Remove item\n"
            "[00FFFF]/skip - Select next queued song | /np - Current selection\n"
            "[00FFFF]/say <text> - Generate TTS speech audio\n"
            "[00FFFF]/volup [amount] | /voldown [amount] - Set volume level\n"
            "[00FFFF]/pause /resume /stop - Voice playback controls\n"
            "[00FFFF]/status /ping - Bot/API status\n"
            "[AAAAAA]Note: This command-only build has no Team Voice playback engine."
        )
        return True

    if low.startswith("/search "):
        query = raw[8:].strip()
        if not query:
            await reply("[FFFF00]Usage: /search <song>")
            return True
        await reply(f"[00FFFF]Searching YouTube: {query}")
        try:
            results = await asyncio.to_thread(_search_sync, query)
            _SEARCH_RESULTS[room_key] = results
            if not results:
                await reply("[FF0000]No results found.")
            else:
                lines = [f"[FFFF00]Search results: {query}"]
                for i, item in enumerate(results, 1):
                    title = str(item["title"]).replace("\n", " ")[:48]
                    lines.append(f"[FFFFFF]{i}. [00FFFF]{title} [AAAAAA]({item['duration']})")
                lines.append("[00FF00]Reply !1-!5 to add a song to queue.")
                await reply("\n".join(lines))
        except Exception as exc:
            print(f"[MUSIC SEARCH ERROR] {exc}")
            await reply("[FF0000]YouTube search failed. Check yt-dlp installation/network.")
        return True

    if low == "/search":
        await reply("[FFFF00]Usage: /search <song>")
        return True

    if low in ("!1", "!2", "!3", "!4", "!5") and room_key in _SEARCH_RESULTS:
        results = _SEARCH_RESULTS.get(room_key, [])
        idx = int(low[1:]) - 1
        if idx < len(results):
            item = results[idx]
            queue.append(item)
            _save_queue(uid, queue)
            _SEARCH_RESULTS.pop(room_key, None)
            await reply(f"[00FF00]Added to queue: [00FFFF]{str(item['title'])[:55]}\n[FFFFFF]Queue: {len(queue)}")
        else:
            await reply("[FF0000]Invalid selection number.")
        return True

    if low in ("/queue", "/playlist"):
        if not queue:
            await reply("[FFFF00]Queue is empty. Use /search <song>.")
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

    if low == "/play":
        if not queue:
            await reply("[FFFF00]Queue is empty. Use /search <song>.")
        else:
            lines = ["[FFFF00]DIABLO MUSIC QUEUE"]
            lines += [f"[FFFFFF]{i}. [00FFFF]{str(item.get('title','Unknown'))[:48]}" for i, item in enumerate(queue[:15], 1)]
            lines.append("[AAAAAA]Use /play <number> to show its source URL.")
            await reply("\n".join(lines))
        return True

    if low.startswith("/play "):
        arg = raw.split(maxsplit=1)[1].strip()
        if not arg.isdigit() or not (1 <= int(arg) <= len(queue)):
            await reply(f"[FF0000]Usage: /play <number> (1-{len(queue)})")
        else:
            item = queue[int(arg) - 1]
            _CURRENT[str(uid)] = item
            await reply(f"[00FF00]Selected: [00FFFF]{str(item.get('title','Unknown'))[:55]}\n[FFFFFF]Source: {item.get('url','')}\n[AAAAAA]Audio playback is not available in this command-only build.")
        return True

    if low == "/say" or low.startswith("/say "):
        text = raw[4:].strip()
        if not text:
            await reply("[FFFF00]Usage: /say <text>")
            return True
        if len(text) > 500:
            await reply("[FF0000]Text too long. Maximum 500 characters.")
            return True
        try:
            import edge_tts
            out_dir = Path(os.environ.get("DIABLO_DATA_DIR", "data")) / "music_cache"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_file = out_dir / f"say_{uid}_{int(time.time())}.mp3"
            tts = edge_tts.Communicate(text, "en-US-ChristopherNeural", rate="-10%", pitch="-15Hz")
            await tts.save(str(out_file))
            await reply(f"[00FF00]TTS audio generated successfully: {out_file.name}\n[AAAAAA]Voice playback requires the Team Voice engine, which is not included in this command-only build.")
        except Exception as exc:
            print(f"[MUSIC TTS ERROR] {exc}")
            await reply("[FF0000]TTS generation failed. Check edge-tts/network installation.")
        return True

    if low == "/skip":
        if not queue:
            await reply("[FFFF00]Queue is empty. Use /search <song>.")
        else:
            item = queue.pop(0)
            _CURRENT[str(uid)] = item
            _save_queue(uid, queue)
            await reply(f"[00FFFF]Next selected: {str(item.get('title','Unknown'))[:55]}\n[AAAAAA]Use /play <number> to inspect the source; playback engine is not connected.")
        return True

    if low in ("/pause", "/resume", "/stop"):
        await reply("[FFFF00]Team Voice playback engine is not connected in this command-only build.")
        return True

    if low.startswith("/volup") or low.startswith("/voldown"):
        parts = raw.split()
        try:
            amount = int(parts[1]) if len(parts) > 1 else 15
        except ValueError:
            amount = 15
        current = _VOLUMES.get(str(uid), 100)
        current = min(500, max(10, current + (amount if low.startswith("/volup") else -amount)))
        _VOLUMES[str(uid)] = current
        await reply(f"[00FF00]Volume setting: {current}% (applies when a voice playback engine is connected).")
        return True

    if low in ("/status", "/ping"):
        await reply(f"[00FF00]Music command/API layer online | Queue: {len(queue)} | TTS: available if edge-tts installed | Voice playback: not connected.")
        return True

    if low in ("/np", "/nowplaying"):
        current = _CURRENT.get(str(uid))
        if current:
            await reply(f"[00FFFF]Selected: {str(current.get('title','Unknown'))[:55]}")
        elif queue:
            await reply(f"[00FFFF]Next in queue: {str(queue[0].get('title','Unknown'))[:55]}")
        else:
            await reply("[FFFF00]Queue is empty.")
        return True

    if low == "/pingmusic":
        start = time.monotonic()
        await reply(f"[00FF00]Music API ready | {int((time.monotonic()-start)*1000)}ms")
        return True

    return False
