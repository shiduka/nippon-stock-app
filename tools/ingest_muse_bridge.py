import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# デフォルトパス（環境変数で上書き可能）
DEFAULT_BRIDGE_ROOT = r"G:\マイドライブ\_Muse_Bridge"
DEFAULT_INVEST_ROOT = r"G:\マイドライブ\_投資"
BASE_DIR = Path(__file__).resolve().parent

# 1次レッドフラグ検知用キーワード（決定論的チェック）
RED_FLAG_KEYWORDS = [
    ("公式LINE", "line_redirect"),
    ("LINE登録", "line_redirect"),
    ("LINE追加", "line_redirect"),
    ("ライン登録", "line_redirect"),
    ("lin.ee/", "line_redirect"),
    ("オープンチャット", "external_group"),
    ("オプチャ", "external_group"),
    ("DMください", "dm_redirect"),
    ("DMで", "dm_redirect"),
    ("100%勝てる", "exaggerated_claim"),
    ("100％勝てる", "exaggerated_claim"),
    ("絶対上がる", "exaggerated_claim"),
    ("絶対に上がる", "exaggerated_claim"),
    ("確実に儲かる", "exaggerated_claim"),
    ("元本保証", "exaggerated_claim"),
    ("月利", "exaggerated_claim"),
    ("必ず儲かる", "exaggerated_claim"),
    ("海外FX", "unregulated_risk"),
    ("バイナリーオプション", "unregulated_risk"),
]

# YouTube URL抽出パターン
YOUTUBE_URL_PATTERN = re.compile(
    r"https?://(?:www\.)?(?:youtube\.com/(?:watch\?[^\s\)>\]\"']+|shorts/[A-Za-z0-9_-]{11}[^\s\)>\]\"']*)|youtu\.be/[A-Za-z0-9_-]{11}[^\s\)>\]\"']*)"
)
# video_id抽出パターン
VIDEO_ID_PATTERN = re.compile(r"(?:v=|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})")
# 日本株コード抽出パターン（4桁数字、または3桁数字+英字1文字）
TICKER_PATTERN = re.compile(r"(?<!\d)(\d{4}|\d{3}[A-Z])(?!\d)")
# ファイル名の日付解析パターン（例: 2026年12月21日_投資情報_テーマ.md）
JP_DATE_PATTERN = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日_投資情報_(.+)\.md$")


def get_paths() -> dict:
    """Muse Bridgeおよび_投資フォルダの各パスを返す"""
    bridge_root = Path(os.environ.get("MUSE_BRIDGE_ROOT", DEFAULT_BRIDGE_ROOT))
    invest_root = Path(os.environ.get("INVEST_GDRIVE_ROOT", DEFAULT_INVEST_ROOT))
    return {
        "from_muse": bridge_root / "from_Muse",
        "to_muse": bridge_root / "to_Muse",
        "done": bridge_root / "done",
        "inbox": invest_root / r"02_外部ナレッジ\inbox\後で要約するもの.txt",
        "summaries": invest_root / r"02_外部ナレッジ\summaries",
        "quarantine": invest_root / r"02_外部ナレッジ\quarantine",
        "structured_log": invest_root / r"02_外部ナレッジ\structured\muse_knowledge_log.jsonl",
    }


def sanitize_filename(text: str, max_len: int = 40) -> str:
    """Windowsファイル名に使えない文字を除去・整形する"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(text)).strip(" ._")
    return (cleaned or "untitled")[:max_len]


def parse_bridge_filename(filename: str) -> tuple:
    """受け渡しファイル名から (ISO日付, テーマ) を抽出する"""
    m = JP_DATE_PATTERN.match(filename)
    if m:
        y, mo, d, theme = m.groups()
        iso_date = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
        return iso_date, sanitize_filename(theme)
    return datetime.date.today().isoformat(), sanitize_filename(Path(filename).stem)


def detect_red_flags(text: str) -> list:
    """本文中の危険キーワードを1次検知する"""
    lower = text.lower()
    detected = []
    seen = set()
    for kw, cat in RED_FLAG_KEYWORDS:
        if kw.lower() in lower and kw not in seen:
            seen.add(kw)
            detected.append({"keyword": kw, "category": cat})
    return detected


def extract_youtube_urls(text: str) -> list:
    """本文からYouTube URLを重複排除して抽出する"""
    found = YOUTUBE_URL_PATTERN.findall(text)
    unique = []
    seen_ids = set()
    for url in found:
        clean_url = url.rstrip(".,、。)>]」』")
        m_id = VIDEO_ID_PATTERN.search(clean_url)
        key = m_id.group(1) if m_id else clean_url
        if key not in seen_ids:
            seen_ids.add(key)
            unique.append(clean_url)
    return unique


def extract_existing_inbox_ids(inbox_path: Path) -> set:
    """inboxに既に書かれているvideo_idまたはURL集合を取得する"""
    existing = set()
    if not inbox_path.exists():
        return existing
    for line in inbox_path.read_text(encoding="utf-8").splitlines():
        for url in YOUTUBE_URL_PATTERN.findall(line):
            m_id = VIDEO_ID_PATTERN.search(url)
            existing.add(m_id.group(1) if m_id else url)
    return existing


def append_youtube_urls_to_inbox(inbox_path: Path, urls: list, dry_run: bool = False) -> list:
    """未登録のYouTube URLのみinboxへ追記する"""
    if not urls:
        return []
    existing_ids = extract_existing_inbox_ids(inbox_path)
    added = []
    for url in urls:
        m_id = VIDEO_ID_PATTERN.search(url)
        key = m_id.group(1) if m_id else url
        if key not in existing_ids:
            existing_ids.add(key)
            added.append(url)

    if added and not dry_run:
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if inbox_path.exists() and inbox_path.stat().st_size > 0 else ""
        with open(inbox_path, "a", encoding="utf-8") as f:
            f.write(prefix + "\n".join(added) + "\n")
    return added


def move_to_done(src: Path, done_dir: Path) -> Path:
    """処理済みファイルをdone/へ安全に移動する（同名回避あり）"""
    done_dir.mkdir(parents=True, exist_ok=True)
    dst = done_dir / src.name
    if dst.exists():
        dst = done_dir / f"{src.stem}_{datetime.datetime.now().strftime('%H%M%S')}{src.suffix}"
    shutil.move(str(src), str(dst))
    return dst


def extract_ticker_candidates(text: str) -> list:
    """西暦（1900〜2099）等を除外して証券コード候補を抽出する"""
    candidates = []
    seen = set()
    for code in TICKER_PATTERN.findall(text):
        if code.isdigit():
            num = int(code)
            if 1900 <= num <= 2099:
                continue
        if code not in seen:
            seen.add(code)
            candidates.append(code)
    return candidates[:30]


def process_muse_files(dry_run: bool = False, run_youtube: bool = False) -> int:
    """from_Muse内の投資情報ファイルのみを取り込んで振り分ける"""
    paths = get_paths()
    from_dir = paths["from_muse"]
    if not from_dir.exists():
        print(f"! フォルダが見つかりません: {from_dir}")
        return 0

    # ファイル名に「_投資情報_」を含む.mdのみ対象（楽天ROOMやSNSリサーチには触らない）
    targets = sorted(
        [
            p for p in from_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".md" and "_投資情報_" in p.name
        ]
    )

    if not targets:
        print("- from_Muse に未処理の「_投資情報_」ファイルはありませんでした。")
        return 0

    print(f"対象ファイル数: {len(targets)} 件")
    total_added_urls = []

    for src in targets:
        print(f"\n> 処理中: {src.name}")
        content = src.read_text(encoding="utf-8", errors="replace")
        iso_date, theme = parse_bridge_filename(src.name)
        red_flags = detect_red_flags(content)
        yt_urls = extract_youtube_urls(content)
        tickers = extract_ticker_candidates(content)

        # 要警戒キーワードがあれば quarantine/ に隔離、なければ summaries/ に保存
        is_caution = len(red_flags) > 0
        out_dir = paths["quarantine"] if is_caution else paths["summaries"]
        prefix_tag = "【要警戒】" if is_caution else ""
        out_name = f"{iso_date}_Muse_{prefix_tag}{theme}.md"
        out_path = out_dir / out_name

        # 隔離保存時は冒頭に警告注記を付与
        save_content = content
        if is_caution:
            kws = ", ".join(rf["keyword"] for rf in red_flags)
            alert = (
                "> [!CAUTION]\n"
                "> **Muse連携ファイル：1次レッドフラグ検知のため隔離保存**\n"
                f"> 検出キーワード: `{kws}`\n"
                "> ※内容を確認し、安全と判断できるまでマスターへ反映しないでください。\n\n"
            )
            save_content = alert + content

        added_urls = append_youtube_urls_to_inbox(paths["inbox"], yt_urls, dry_run=dry_run)
        total_added_urls.extend(added_urls)

        print(f"  - 保存先種別: {'quarantine (隔離)' if is_caution else 'summaries (通常)'} -> {out_name}")
        print(f"  - YouTube URL: 検出 {len(yt_urls)} 件 / inbox新規追加 {len(added_urls)} 件")
        if red_flags:
            print(f"  ! 1次レッドフラグ検出: {[rf['keyword'] for rf in red_flags]}")
        if tickers:
            print(f"  - 証券コード候補: {tickers[:10]}")

        if not dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path.write_text(save_content, encoding="utf-8")

            record = {
                "processed_at": datetime.datetime.now().isoformat(),
                "source_file": src.name,
                "iso_date": iso_date,
                "theme": theme,
                "is_caution": is_caution,
                "red_flags": red_flags,
                "youtube_urls": yt_urls,
                "added_to_inbox": added_urls,
                "ticker_candidates": tickers,
                "output_file": str(out_path),
            }
            paths["structured_log"].parent.mkdir(parents=True, exist_ok=True)
            with open(paths["structured_log"], "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

            moved_to = move_to_done(src, paths["done"])
            print(f"  * doneへ移動完了: {moved_to.name}")

    if run_youtube and total_added_urls and not dry_run:
        print(f"\n> 抽出したYouTube URL ({len(total_added_urls)}件) を ingest_youtube.py --inbox で解析します...")
        subprocess.run([sys.executable, str(BASE_DIR / "ingest_youtube.py"), "--inbox"], cwd=str(BASE_DIR))

    return len(targets)


def main():
    parser = argparse.ArgumentParser(description="Muse Bridge (from_Muse) から投資情報ファイルを取り込む")
    parser.add_argument("--dry-run", action="store_true", help="保存・移動せず検出結果のみ表示する")
    parser.add_argument("--run-youtube", action="store_true", help="抽出されたYouTube URLをそのままローカルAIで解析する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    print("=== Muse Bridge 投資情報取込を開始します ===")
    count = process_muse_files(dry_run=args.dry_run, run_youtube=args.run_youtube)
    print(f"\n* 完了: {count} 件を処理しました。")


if __name__ == "__main__":
    main()
