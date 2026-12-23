import argparse
import datetime
import os
import shutil
import sys
import time
from pathlib import Path

# デフォルトの移動元・移動先
DEFAULT_SRC = r"D:\shiduka\OneDrive\development\MyApplication\RadikoSaver\downloads"
DEFAULT_DST = r"G:\マイドライブ\_投資\02_外部ナレッジ\inbox\radiko"

# 対象とする音声拡張子
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".mp4", ".wma"}
# 明確にダウンロード途中とみなす拡張子
TEMP_EXTS = {".part", ".tmp", ".crdownload", ".download", ".ytdl", ".temp"}


def is_file_locked(path: Path) -> bool:
    """他プロセスがファイルを開いて書き込み中かどうかを判定する"""
    try:
        with open(path, "ab"):
            pass
        # Windowsでは同一パスへのrenameで共有ロックを検知しやすい
        os.rename(path, path)
        return False
    except OSError:
        return True


def check_ready_to_move(path: Path, min_age_sec: int, stability_sec: float) -> tuple:
    """ファイルがダウンロード完了して移動可能かを3重チェックする"""
    # 1. 一時拡張子チェック
    lower_name = path.name.lower()
    if path.suffix.lower() in TEMP_EXTS or any(lower_name.endswith(ext) for ext in TEMP_EXTS):
        return False, "一時ファイル拡張子のためスキップ"

    if path.suffix.lower() not in AUDIO_EXTS:
        return False, "音声ファイル以外のためスキップ"

    stat1 = path.stat()
    size1 = stat1.st_size
    if size1 == 0:
        return False, "ファイルサイズ0バイトのためスキップ"

    # 2. 更新日時チェック（直近に更新されたファイルは除外）
    age_sec = time.time() - stat1.st_mtime
    if age_sec < min_age_sec:
        return False, f"更新から{int(age_sec)}秒しか経過していないためスキップ (基準: {min_age_sec}秒)"

    # 3. ロック＆サイズ安定チェック
    if is_file_locked(path):
        return False, "他プロセスが使用中（書き込み中）のためスキップ"

    if stability_sec > 0:
        time.sleep(stability_sec)
        stat2 = path.stat()
        if stat2.st_size != size1 or stat2.st_mtime != stat1.st_mtime:
            return False, "チェック中にサイズ/更新日時が変化したためスキップ"

    return True, "OK"


def safe_move(src: Path, dst_dir: Path) -> Path:
    """同名ファイルの上書きを防ぎつつ移動する"""
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    if dst.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = dst_dir / f"{src.stem}_{stamp}{src.suffix}"
    shutil.move(str(src), str(dst))
    return dst


def main():
    parser = argparse.ArgumentParser(description="RadikoSaverの完了済み音声ファイルをradiko inboxへ安全に移動する")
    parser.add_argument("--src", type=str, default=DEFAULT_SRC, help="移動元フォルダ")
    parser.add_argument("--dst", type=str, default=DEFAULT_DST, help="移動先フォルダ")
    parser.add_argument("--min-age-sec", type=int, default=120, help="最終更新からの最小経過秒数 (デフォルト: 120)")
    parser.add_argument("--stability-sec", type=float, default=3.0, help="サイズ安定確認の待機秒数 (デフォルト: 3.0)")
    parser.add_argument("--dry-run", action="store_true", help="移動せず判定結果のみ表示する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    src_dir = Path(args.src)
    dst_dir = Path(args.dst)

    print("=== RadikoSaver 完了ファイル移動ツール ===")
    print(f"移動元: {src_dir}")
    print(f"移動先: {dst_dir}")

    if not src_dir.exists():
        print(f"! エラー: 移動元フォルダが見つかりません: {src_dir}")
        sys.exit(1)
    if not dst_dir.exists() and not args.dry_run:
        print(f"! エラー: 移動先フォルダが見つかりません: {dst_dir}")
        sys.exit(1)

    files = sorted([p for p in src_dir.iterdir() if p.is_file()])
    if not files:
        print("- 移動対象ファイルはありませんでした。")
        return

    moved_count = 0
    skipped_count = 0

    for path in files:
        size_mb = path.stat().st_size / (1024 * 1024)
        ok, reason = check_ready_to_move(path, args.min_age_sec, args.stability_sec)
        if not ok:
            print(f"  [SKIP] {path.name} ({size_mb:.2f} MB) -> {reason}")
            skipped_count += 1
            continue

        if args.dry_run:
            print(f"  [MOVE予定] {path.name} ({size_mb:.2f} MB)")
            moved_count += 1
        else:
            dst = safe_move(path, dst_dir)
            print(f"  [MOVE完了] {path.name} ({size_mb:.2f} MB) -> {dst.name}")
            moved_count += 1

    print(f"\n* 完了: 移動{'予定' if args.dry_run else ''} {moved_count} 件 / スキップ {skipped_count} 件")


if __name__ == "__main__":
    main()
