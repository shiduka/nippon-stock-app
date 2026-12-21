import argparse
import datetime
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote
import requests
import yt_dlp

# デフォルトのGoogleドライブ専用フォルダ
DEFAULT_GDRIVE_ROOT = r"G:\マイドライブ\_投資"
RSS_TEMPLATE = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}

# URLから11文字のvideo_idを抽出する正規表現
VIDEO_ID_PATTERN = re.compile(
    r"(?:youtube\.com/watch\?.*?v=|youtube\.com/shorts/|youtu\.be/|youtube\.com/embed/)([A-Za-z0-9_-]{11})"
)
# チャンネルURL抽出用正規表現
CHANNEL_URL_PATTERN = re.compile(
    r"https?://(?:www\.)?youtube\.com/(?:@[\w\.\-%\u3000-\u9FFF]+|channel/UC[\w\-]+)"
)


def get_paths() -> dict:
    """Googleドライブ配下の監視関連パスを返す"""
    root = Path(os.environ.get("INVEST_GDRIVE_ROOT", DEFAULT_GDRIVE_ROOT))
    return {
        "root": root,
        "watch_channels": root / r"02_外部ナレッジ\watch_channels.json",
        "inbox": root / r"02_外部ナレッジ\inbox\後で要約するもの.txt",
        "summaries": root / r"02_外部ナレッジ\summaries",
        "quarantine": root / r"02_外部ナレッジ\quarantine",
        "structured_log": root / r"02_外部ナレッジ\structured\youtube_knowledge_log.jsonl",
    }


def collect_known_video_ids(paths: dict) -> set:
    """inbox・構造化ログ・既存要約・隔離ファイルから既知video_idを全収集する"""
    known = set()

    # 1. inbox
    if paths["inbox"].exists():
        txt = paths["inbox"].read_text(encoding="utf-8", errors="replace")
        known.update(VIDEO_ID_PATTERN.findall(txt))

    # 2. 構造化ログ
    if paths["structured_log"].exists():
        for line in paths["structured_log"].read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                vid = json.loads(line).get("video_id")
                if vid:
                    known.add(vid)
            except json.JSONDecodeError:
                pass

    # 3. 既存の要約・隔離Markdown
    for d in (paths["summaries"], paths["quarantine"]):
        if d.exists():
            for p in d.glob("*.md"):
                txt = p.read_text(encoding="utf-8", errors="replace")
                known.update(VIDEO_ID_PATTERN.findall(txt))

    return known


def resolve_channel_info(url: str) -> dict:
    """yt_dlpを使ってチャンネルURLからchannel_idとチャンネル名を解決する"""
    target = url.rstrip("/")
    if not target.endswith("/videos") and "/channel/" not in target:
        target = target + "/videos"

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": 1,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)

    cid = info.get("channel_id")
    cname = info.get("channel") or info.get("uploader") or info.get("title") or url
    return {"channel_id": cid, "name": cname}


def init_channels_from_summaries(paths: dict):
    """既存要約MDからチャンネルURLを抽出してwatch_channels.jsonを初期生成・追記する"""
    existing_cfg = {"default_lookback_days": 3, "max_total_per_run": 10, "channels": []}
    if paths["watch_channels"].exists():
        existing_cfg = json.loads(paths["watch_channels"].read_text(encoding="utf-8"))

    existing_urls = {unquote(c.get("url", "").rstrip("/")).lower() for c in existing_cfg.get("channels", [])}
    existing_ids = {c.get("channel_id") for c in existing_cfg.get("channels", []) if c.get("channel_id")}

    # 要約MarkdownからURL収集（URLエンコード重複を統合）
    discovered = []
    seen_norm = set()
    if paths["summaries"].exists():
        for p in sorted(paths["summaries"].glob("*.md")):
            txt = p.read_text(encoding="utf-8", errors="replace")
            for u in CHANNEL_URL_PATTERN.findall(txt):
                norm = unquote(u.rstrip("/")).lower()
                if norm not in seen_norm:
                    seen_norm.add(norm)
                    discovered.append(u.rstrip("/"))

    print(f"要約ファイルから検出したユニークチャンネルURL: {len(discovered)} 件")
    added = 0
    for url in discovered:
        norm = unquote(url).lower()
        if norm in existing_urls:
            continue
        try:
            info = resolve_channel_info(url)
            cid = info.get("channel_id")
            if not cid:
                print(f"  ! ID解決不可のためスキップ: {url}")
                continue
            if cid in existing_ids:
                print(f"  - 重複IDのためスキップ: {info['name']} ({cid})")
                continue
            existing_cfg["channels"].append(
                {
                    "name": info["name"],
                    "channel_id": cid,
                    "url": url,
                    "enabled": True,
                }
            )
            existing_urls.add(norm)
            existing_ids.add(cid)
            added += 1
            print(f"  + 追加: {info['name']} ({cid})")
        except Exception as e:
            print(f"  ! 解決エラー ({url}): {e}")

    paths["watch_channels"].parent.mkdir(parents=True, exist_ok=True)
    paths["watch_channels"].write_text(
        json.dumps(existing_cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n* watch_channels.json 更新完了: 新規 {added} 件 / 合計 {len(existing_cfg['channels'])} チャンネル")


def fetch_channel_rss(channel_id: str, timeout: int = 10) -> list:
    """YouTube公式RSSから新着動画一覧（最大15件）を取得する"""
    url = RSS_TEMPLATE.format(channel_id=channel_id)
    res = requests.get(url, timeout=timeout)
    res.raise_for_status()
    root = ET.fromstring(res.text)

    videos = []
    for entry in root.findall("atom:entry", ATOM_NS):
        vid_el = entry.find("yt:videoId", ATOM_NS)
        title_el = entry.find("atom:title", ATOM_NS)
        pub_el = entry.find("atom:published", ATOM_NS)
        if vid_el is None or pub_el is None:
            continue
        vid = vid_el.text.strip()
        title = title_el.text.strip() if title_el is not None and title_el.text else ""
        pub_str = pub_el.text.strip()[:10]
        try:
            pub_date = datetime.date.fromisoformat(pub_str)
        except ValueError:
            continue
        videos.append(
            {
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": title,
                "published_date": pub_date,
            }
        )
    return videos


def check_new_videos(paths: dict, lookback_days_override=None, max_total_override=None, dry_run: bool = False) -> int:
    """監視チャンネルのRSSを確認し、未登録の新着URLをinboxへ追記する"""
    if not paths["watch_channels"].exists():
        print(f"! watch_channels.json が見つかりません: {paths['watch_channels']}")
        return 0

    cfg = json.loads(paths["watch_channels"].read_text(encoding="utf-8"))
    lookback_days = lookback_days_override if lookback_days_override is not None else cfg.get("default_lookback_days", 3)
    max_total = max_total_override if max_total_override is not None else cfg.get("max_total_per_run", 10)
    cutoff_date = datetime.date.today() - datetime.timedelta(days=lookback_days)

    channels = [c for c in cfg.get("channels", []) if c.get("enabled", True) and c.get("channel_id")]
    print(f"監視チャンネル数: {len(channels)} 件 / 対象期間: {cutoff_date} 以降 / 1回上限: {max_total} 件")

    known_ids = collect_known_video_ids(paths)
    print(f"既知のvideo_id（重複除外対象）: {len(known_ids)} 件")

    candidates = []
    error_count = 0
    for ch in channels:
        cname = ch.get("name", ch["channel_id"])
        try:
            videos = fetch_channel_rss(ch["channel_id"])
            for v in videos:
                if v["published_date"] < cutoff_date:
                    continue
                if v["video_id"] in known_ids:
                    continue
                known_ids.add(v["video_id"])
                v["channel"] = cname
                candidates.append(v)
        except Exception as e:
            error_count += 1
            if error_count <= 5:
                print(f"  ! RSS取得エラー [{cname}]: {e}")

    # 新しい公開日順に並べて上限件数まで採用
    candidates.sort(key=lambda x: x["published_date"], reverse=True)
    selected = candidates[:max_total]

    print(f"\n新規候補: {len(candidates)} 件 / 今回追加対象: {len(selected)} 件 (RSSエラー: {error_count} 件)")
    for v in selected:
        print(f"  + [{v['published_date']}] {v['channel']} | {v['title'][:45]} -> {v['url']}")

    if selected and not dry_run:
        paths["inbox"].parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if paths["inbox"].exists() and paths["inbox"].stat().st_size > 0 else ""
        with open(paths["inbox"], "a", encoding="utf-8") as f:
            f.write(prefix + "\n".join(v["url"] for v in selected) + "\n")
        print(f"\n* inbox へ {len(selected)} 件の新着URLを追記しました。")

    return len(selected)


def main():
    parser = argparse.ArgumentParser(description="登録YouTubeチャンネルのRSSを確認し、新着動画URLをinboxへ自動追記する")
    parser.add_argument("--init-from-summaries", action="store_true", help="既存要約MDからチャンネルを抽出してwatch_channels.jsonを更新する")
    parser.add_argument("--days", type=int, default=None, help="遡る日数（未指定時はwatch_channels.jsonの設定値）")
    parser.add_argument("--max-total", type=int, default=None, help="1回の実行でinboxに追加する最大件数")
    parser.add_argument("--dry-run", action="store_true", help="inboxへ書き込まず検出結果のみ表示する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    paths = get_paths()

    if args.init_from_summaries:
        init_channels_from_summaries(paths)
        return

    print("=== YouTube監視チャンネル 新着チェックを開始します ===")
    check_new_videos(
        paths,
        lookback_days_override=args.days,
        max_total_override=args.max_total,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
