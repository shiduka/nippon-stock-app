import argparse
import datetime
import os
import subprocess
import sys
from pathlib import Path
from dotenv import load_dotenv
from supabase import Client, create_client

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
BATCHES_DIR = ROOT_DIR / "batches"


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv(ROOT_DIR / ".env")
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def get_expected_latest_price_date(now: datetime.datetime) -> datetime.date:
    """現在時刻から期待される最新の東証営業日（簡易判定：土日除外）を返す"""
    d = now.date()
    # 当日が平日の16時未満なら前日を参照対象にする
    if d.weekday() < 5 and now.hour < 16:
        d -= datetime.timedelta(days=1)
    # 土日の場合は直近の金曜日に戻す
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d


def get_expected_latest_margin_date(today: datetime.date) -> datetime.date:
    """信用残高の最新期待基準日を返す（毎週金曜分が翌週火曜夕方に公開される想定）"""
    # 今日から4日以上前の最新金曜日を算出
    target = today - datetime.timedelta(days=4)
    while target.weekday() != 4:
        target -= datetime.timedelta(days=1)
    return target


def get_latest_date_from_db(supabase: Client, table_name: str, date_col: str):
    """指定テーブルの最新日付をdate型で取得する"""
    res = supabase.table(table_name).select(date_col).order(date_col, desc=True).limit(1).execute()
    if not res.data or not res.data[0].get(date_col):
        return None
    raw = str(res.data[0][date_col])[:10]
    return datetime.date.fromisoformat(raw)


def run_python_script(script_rel_path: str, extra_args=None):
    """同じPython実行環境で子スクリプトをプロジェクトルート基準で実行する"""
    script_path = ROOT_DIR / script_rel_path
    cmd = [sys.executable, str(script_path)]
    if extra_args:
        cmd.extend(extra_args)
    print(f"\n> 実行: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=str(ROOT_DIR))
    if result.returncode != 0:
        raise RuntimeError(f"{script_rel_path} が異常終了しました (code={result.returncode})")


def table_exists(supabase: Client, table_name: str) -> bool:
    """指定テーブルがSupabaseに存在して参照可能か確認する"""
    try:
        supabase.table(table_name).select("*").limit(1).execute()
        return True
    except Exception:
        return False


def is_ollama_running() -> bool:
    """ローカルOllamaサーバーが起動しているか確認する"""
    try:
        import urllib.request
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="夜起動時に不足データ更新とGoogleドライブバックアップを一括実行する")
    parser.add_argument("--force", action="store_true", help="最新であっても株価と信用残高を強制再取得する")
    parser.add_argument("--skip-backup", action="store_true", help="Googleドライブバックアップをスキップする")
    parser.add_argument("--skip-youtube", action="store_true", help="YouTubeのローカルAI要約をスキップする")
    parser.add_argument("--youtube-limit", type=int, default=3, help="1回の同期でローカルAI要約する最大件数 (デフォルト: 3)")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    now = datetime.datetime.now()
    print(f"=== 夜間統合同期ランナー開始 ({now.strftime('%Y-%m-%d %H:%M:%S')}) ===")

    supabase = get_supabase_client()

    # 1. 日次株価の鮮度チェックと更新
    latest_price_date = get_latest_date_from_db(supabase, "daily_stock_prices", "trade_date")
    expected_price_date = get_expected_latest_price_date(now)
    print(f"\n[日次株価] DB最新: {latest_price_date} / 期待最新: {expected_price_date}")
    if args.force or latest_price_date is None or latest_price_date < expected_price_date:
        print("  -> 日次株価を更新します...")
        run_python_script("batches/fetch_stock_prices.py", ["--days", "5"])
    else:
        print("  -> 最新のためスキップします。")

    # 2. 市場指数の鮮度チェックと更新（テーブル未作成ならスキップ）
    if table_exists(supabase, "market_indices"):
        latest_idx_date = get_latest_date_from_db(supabase, "market_indices", "trade_date")
        print(f"\n[市場指数] DB最新: {latest_idx_date} / 期待最新: {expected_price_date}")
        if args.force or latest_idx_date is None or latest_idx_date < expected_price_date:
            print("  -> 市場指数を更新します...")
            period = "1y" if latest_idx_date is None else "1mo"
            run_python_script("batches/fetch_market_indices.py", ["--period", period])
        else:
            print("  -> 最新のためスキップします。")
    else:
        print("\n[市場指数] market_indices テーブル未作成のためスキップします。")

    # 3. シグナル記録・勝敗自動検証（テーブル未作成ならスキップ）
    if table_exists(supabase, "signal_history"):
        print("\n[シグナル記録・検証] 本日シグナルの記録と過去分の答え合わせを実行します...")
        run_python_script("batches/record_and_evaluate_signals.py")
    else:
        print("\n[シグナル記録・検証] signal_history テーブル未作成のためスキップします。")

    # 4. 信用残高の鮮度チェックと更新
    latest_margin_date = get_latest_date_from_db(supabase, "margin_balances", "report_date")
    expected_margin_date = get_expected_latest_margin_date(now.date())
    print(f"\n[信用残高] DB最新: {latest_margin_date} / 期待最新: {expected_margin_date}")
    if args.force or latest_margin_date is None or latest_margin_date < expected_margin_date:
        print("  -> 信用残高を更新します...")
        run_python_script("batches/fetch_margin_balance.py")
    else:
        print("  -> 最新のためスキップします。")

    # 4.5. 売禁・増担保規制 / 上場廃止ウォッチの更新（テーブル作成済みの場合のみ）
    if table_exists(supabase, "margin_regulations") and table_exists(supabase, "delisting_watches"):
        print("\n[規制・上場廃止ウォッチ] JPX/日証金から最新情報を更新します...")
        try:
            run_python_script("batches/fetch_regulations_and_delisting.py")
        except Exception as e:
            print(f"  ! 規制・上場廃止ウォッチ更新でエラーが発生しましたが、同期を続行します: {e}")
    else:
        print("\n[規制・上場廃止ウォッチ] テーブル未作成のためスキップします。")

    # 5. Muse Bridge から投資情報ファイルを取り込み（_投資情報_*.md のみ対象）
    bridge_dir = Path(os.environ.get("MUSE_BRIDGE_ROOT", r"G:\マイドライブ\_Muse_Bridge")) / "from_Muse"
    if bridge_dir.exists():
        print("\n[Muse連携] from_Muse 内の投資情報ファイルをチェックします...")
        run_python_script("tools/ingest_muse_bridge.py")
    else:
        print("\n[Muse連携] _Muse_Bridge/from_Muse が見つからないためスキップします。")

    # 6. 登録YouTubeチャンネルの新着動画URLをinboxへ自動追加
    watch_cfg = Path(os.environ.get("INVEST_GDRIVE_ROOT", r"G:\マイドライブ\_投資")) / r"02_外部ナレッジ\watch_channels.json"
    if watch_cfg.exists():
        print("\n[YouTube新着監視] 登録チャンネルのRSSを確認してinboxへ追加します...")
        run_python_script("tools/check_youtube_channels.py")
    else:
        print("\n[YouTube新着監視] watch_channels.json が見つからないためスキップします。")

    # 7. ローカルAI(Ollama)によるYouTube未処理URLの自動要約（1回最大N件）
    if args.skip_youtube:
        print("\n[YouTube自動要約] --skip-youtube 指定のためスキップします。")
    elif is_ollama_running():
        print(f"\n[YouTube自動要約] Ollamaでinboxの未処理URLを最大 {args.youtube_limit} 件要約します...")
        try:
            run_python_script("tools/ingest_youtube.py", ["--inbox", "--limit", str(args.youtube_limit)])
        except Exception as e:
            print(f"  ! YouTube自動要約でエラーが発生しましたが、同期を続行します: {e}")
    else:
        print("\n[YouTube自動要約] Ollamaサーバーが未起動のためスキップします。")

    # 8. radiko/音声ファイルの文字起こし＆自動要約（inbox/radiko にファイルがある場合のみ）
    radiko_dir = Path(os.environ.get("INVEST_GDRIVE_ROOT", r"G:\マイドライブ\_投資")) / r"02_外部ナレッジ\inbox\radiko"
    if radiko_dir.exists() and is_ollama_running():
        print("\n[radiko/音声取込] inbox/radiko の未処理ファイルをチェックします...")
        try:
            run_python_script("tools/ingest_audio.py")
        except Exception as e:
            print(f"  ! radiko/音声取込でエラーが発生しましたが、同期を続行します: {e}")

    # 9. Googleドライブへのバックアップ＆累積
    if args.skip_backup:
        print("\n[バックアップ] --skip-backup 指定のためスキップします。")
    else:
        print("\n[バックアップ] Googleドライブへバックアップ＆累積保存します...")
        run_python_script("batches/backup_to_gdrive.py")

    print("\n* すべての夜間同期処理が正常に完了しました！")


if __name__ == "__main__":
    main()
