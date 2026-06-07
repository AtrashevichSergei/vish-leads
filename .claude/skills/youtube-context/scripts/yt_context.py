#!/usr/bin/env python3
"""YouTube context reader.

Без официального Data API вытаскивает:
  - транскрипт/субтитры видео (json3 timedtext),
  - метаданные видео (title, author, описание, дата),
  - список последних роликов канала (через RSS-фид).

Зависимости: только `requests` (с фолбэком на stdlib urllib).
Если в PATH есть `yt-dlp`, он используется как более надёжный источник
субтитров и метаданных.

Использование:
  yt_context.py channel    <url|handle|UC...>   [--max 15] [--json]
  yt_context.py video      <url|id>             [--lang ru,en] [--json]
  yt_context.py transcript <url|id>             [--lang ru,en] [--json]
  yt_context.py corpus     <url|handle|UC...>   [--max 15] [--lang ru,en] [--json]

`corpus` собирает весь доступный текст канала в один корпус: список роликов
+ транскрипты каждого. Это сырьё для «единой стратегии / слепка автора».
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from html import unescape
from urllib.parse import parse_qs, urlparse

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = 20


# --------------------------------------------------------------------------- #
# HTTP                                                                         #
# --------------------------------------------------------------------------- #
def http_get(url: str) -> str:
    """GET → текст. Сначала requests, потом urllib. Бросает с понятным текстом."""
    headers = {"User-Agent": UA, "Accept-Language": "ru,en;q=0.9"}
    try:
        import requests  # type: ignore

        r = requests.get(url, headers=headers, timeout=TIMEOUT)
        if r.status_code == 403:
            raise RuntimeError(
                f"403 Forbidden от {url} — окружение, похоже, режет доступ "
                f"к YouTube. Используй WebSearch как запасной источник."
            )
        r.raise_for_status()
        return r.text
    except ImportError:
        pass

    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise RuntimeError(
                f"403 Forbidden от {url} — окружение режет доступ к YouTube. "
                f"Используй WebSearch как запасной источник."
            ) from e
        raise


# --------------------------------------------------------------------------- #
# Разбор ссылок                                                                #
# --------------------------------------------------------------------------- #
def parse_video_id(s: str) -> str:
    """Достаёт 11-символьный videoId из любой формы ссылки/строки."""
    s = s.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    u = urlparse(s)
    if u.hostname and "youtu.be" in u.hostname:
        vid = u.path.lstrip("/").split("/")[0]
        if vid:
            return vid
    if u.path.startswith(("/shorts/", "/embed/", "/v/")):
        vid = u.path.split("/")[2]
        if vid:
            return vid
    q = parse_qs(u.query)
    if "v" in q:
        return q["v"][0]
    raise ValueError(f"Не смог распознать videoId в: {s!r}")


# --------------------------------------------------------------------------- #
# Видео: метаданные + субтитры                                                 #
# --------------------------------------------------------------------------- #
def _extract_json_obj(html: str, key: str) -> dict | None:
    """Вытащить JS-объект, присвоенный `var key = {...};`."""
    idx = html.find(key)
    if idx == -1:
        return None
    brace = html.find("{", idx)
    if brace == -1:
        return None
    depth, i, in_str, esc = 0, brace, False, False
    while i < len(html):
        c = html[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(html[brace : i + 1])
                    except json.JSONDecodeError:
                        return None
        i += 1
    return None


def _transcript_from_player(player: dict, langs: list[str]) -> str | None:
    tracks = (
        player.get("captions", {})
        .get("playerCaptionsTracklistRenderer", {})
        .get("captionTracks", [])
    )
    if not tracks:
        return None

    def score(t: dict) -> tuple:
        code = t.get("languageCode", "")
        pref = langs.index(code) if code in langs else len(langs)
        is_asr = t.get("kind") == "asr"  # авто-сгенерированные — ниже приоритет
        return (pref, is_asr)

    track = sorted(tracks, key=score)[0]
    url = track["baseUrl"]
    if "fmt=" not in url:
        url += "&fmt=json3"
    data = json.loads(http_get(url))
    parts: list[str] = []
    for ev in data.get("events", []):
        for seg in ev.get("segs", []) or []:
            parts.append(seg.get("utf8", ""))
    text = "".join(parts)
    text = re.sub(r"[ \t]*\n[ \t]*", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text or None


def _ytdlp_video(video_id: str, langs: list[str]) -> dict | None:
    if not shutil.which("yt-dlp"):
        return None
    try:
        out = subprocess.run(
            ["yt-dlp", "-J", "--no-warnings", f"https://youtu.be/{video_id}"],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
        meta = json.loads(out)
    except (subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return {
        "videoId": video_id,
        "title": meta.get("title"),
        "author": meta.get("uploader") or meta.get("channel"),
        "published": meta.get("upload_date"),
        "duration_s": meta.get("duration"),
        "description": meta.get("description"),
        "transcript": None,  # транскрипт всё равно тянем через timedtext ниже
    }


def fetch_video(video_url: str, langs: list[str]) -> dict:
    video_id = parse_video_id(video_url)
    result = _ytdlp_video(video_id, langs) or {"videoId": video_id}
    html = http_get(f"https://www.youtube.com/watch?v={video_id}&hl=ru")
    player = _extract_json_obj(html, "ytInitialPlayerResponse")
    if player:
        details = player.get("videoDetails", {})
        result.setdefault("title", details.get("title"))
        result.setdefault("author", details.get("author"))
        result.setdefault("description", details.get("shortDescription"))
        result["lengthSeconds"] = details.get("lengthSeconds")
        result["viewCount"] = details.get("viewCount")
        result["keywords"] = details.get("keywords", [])
        try:
            result["transcript"] = _transcript_from_player(player, langs)
        except Exception as e:  # noqa: BLE001
            result["transcript"] = None
            result["transcript_error"] = str(e)
    result.setdefault("transcript", None)
    result["url"] = f"https://www.youtube.com/watch?v={video_id}"
    return result


# --------------------------------------------------------------------------- #
# Канал: resolve + RSS                                                         #
# --------------------------------------------------------------------------- #
def resolve_channel_id(channel: str) -> str:
    channel = channel.strip()
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel):
        return channel
    m = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", channel)
    if m:
        return m.group(1)
    # handle/c/user → грузим страницу и достаём channelId из HTML
    if channel.startswith("@"):
        url = f"https://www.youtube.com/{channel}"
    elif channel.startswith("http"):
        url = channel
    else:
        url = f"https://www.youtube.com/@{channel}"
    html = http_get(url)
    for pat in (
        r'"channelId":"(UC[A-Za-z0-9_-]{22})"',
        r'"externalId":"(UC[A-Za-z0-9_-]{22})"',
        r'channel/(UC[A-Za-z0-9_-]{22})',
    ):
        m = re.search(pat, html)
        if m:
            return m.group(1)
    raise RuntimeError(f"Не нашёл channelId для {channel!r}")


def fetch_channel(channel: str, max_items: int) -> dict:
    cid = resolve_channel_id(channel)
    xml = http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
    root = ET.fromstring(xml)
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    author = root.findtext("a:author/a:name", default=None, namespaces=ns)
    videos = []
    for entry in root.findall("a:entry", ns)[:max_items]:
        vid = entry.findtext("yt:videoId", namespaces=ns)
        desc = entry.findtext("media:group/media:description", default="", namespaces=ns)
        videos.append({
            "videoId": vid,
            "title": entry.findtext("a:title", namespaces=ns),
            "published": entry.findtext("a:published", namespaces=ns),
            "link": f"https://www.youtube.com/watch?v={vid}",
            "description": (desc or "")[:280],
        })
    return {"channelId": cid, "author": author, "count": len(videos), "videos": videos}


# --------------------------------------------------------------------------- #
# Корпус канала: список роликов + все транскрипты в одном объекте              #
# --------------------------------------------------------------------------- #
def fetch_corpus(channel: str, max_items: int, langs: list[str]) -> dict:
    ch = fetch_channel(channel, max_items)
    items, words_total, with_tr = [], 0, 0
    for v in ch["videos"]:
        try:
            data = fetch_video(v["videoId"], langs)
        except Exception as e:  # noqa: BLE001 — один сбойный ролик не валит весь прогон
            data = {"videoId": v["videoId"], "title": v["title"],
                    "transcript": None, "error": str(e)}
        tr = data.get("transcript")
        if tr:
            with_tr += 1
            words_total += len(tr.split())
        items.append({
            "videoId": data["videoId"],
            "title": data.get("title") or v["title"],
            "published": v.get("published"),
            "url": v["link"],
            "transcript": tr,
        })
    return {
        "channelId": ch["channelId"],
        "author": ch["author"],
        "videos_total": len(items),
        "videos_with_transcript": with_tr,
        "words_total": words_total,
        "items": items,
    }


def corpus_to_markdown(c: dict) -> str:
    out = [f"# Корпус канала: {c.get('author')} ({c['channelId']})",
           f"\nРоликов: {c['videos_total']} · с транскриптом: "
           f"{c['videos_with_transcript']} · слов: ~{c['words_total']}\n"]
    for i, v in enumerate(c["items"], 1):
        out.append(f"\n## {i}. {v['title']}")
        out.append(f"{v['url']}  ·  {v.get('published') or ''}")
        out.append(f"\n{v['transcript'] or '_(транскрипт недоступен)_'}\n")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Вывод                                                                        #
# --------------------------------------------------------------------------- #
def print_human(cmd: str, data: dict) -> None:
    if cmd == "channel":
        print(f"Канал: {data.get('author')}  ({data['channelId']})")
        print(f"Роликов в фиде: {data['count']}\n")
        for i, v in enumerate(data["videos"], 1):
            print(f"{i:>2}. {v['title']}")
            print(f"    {v['published']}  {v['link']}")
    else:
        print(f"Видео:    {data.get('title')}")
        print(f"Автор:    {data.get('author')}")
        print(f"URL:      {data.get('url')}")
        if data.get("viewCount"):
            print(f"Просмотры:{data['viewCount']}")
        tr = data.get("transcript")
        if tr:
            print(f"\nТранскрипт ({len(tr)} симв.):\n{tr}")
        else:
            err = data.get("transcript_error")
            print(f"\nТранскрипт: НЕТ{(' — ' + err) if err else ''}")


def main() -> int:
    p = argparse.ArgumentParser(description="YouTube context reader")
    p.add_argument("command", choices=["channel", "video", "transcript", "corpus"])
    p.add_argument("target", help="URL / handle / videoId / channelId")
    p.add_argument("--lang", default="ru,en", help="приоритет языков, напр. ru,en")
    p.add_argument("--max", type=int, default=15, help="кол-во роликов канала")
    p.add_argument("--json", action="store_true", help="JSON-вывод")
    args = p.parse_args()
    langs = [s.strip() for s in args.lang.split(",") if s.strip()]

    try:
        if args.command == "channel":
            data = fetch_channel(args.target, args.max)
        elif args.command == "corpus":
            data = fetch_corpus(args.target, args.max, langs)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print(corpus_to_markdown(data))
            return 0
        else:
            data = fetch_video(args.target, langs)
            if args.command == "transcript":
                tr = data.get("transcript")
                if args.json:
                    print(json.dumps({"videoId": data["videoId"], "transcript": tr},
                                     ensure_ascii=False, indent=2))
                else:
                    print(tr or "Транскрипт недоступен.")
                return 0 if tr else 2
    except Exception as e:  # noqa: BLE001
        print(f"Ошибка: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print_human(args.command, data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
