import datetime
import json
import os
import shutil
import sys
from pathlib import Path
import pandas as pd
from dotenv import load_dotenv
from supabase import Client, create_client

# バックアップ対象テーブル一覧
TARGET_TABLES = [
    "companies",
    "daily_stock_prices",
    "shareholder_benefits",
    "margin_balances",
    "anomaly_analysis_results",
    "earnings_anomaly_results",
    "favorites",
    "market_indices",
    "company_fundamentals",
    "signal_history",
    "margin_regulations",
    "delisting_watches",
]

# 最新マスタースナップショットとして保存するテーブル一覧
MASTER_SNAPSHOT_TABLES = [
    "companies",
    "shareholder_benefits",
    "favorites",
    "anomaly_analysis_results",
    "earnings_anomaly_results",
    "company_fundamentals",
    "margin_regulations",
    "delisting_watches",
]

# 世代バックアップの保持数
MAX_BACKUP_GENERATIONS = 4


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def fetch_all_rows(supabase: Client, table_name: str, page_size: int = 1000):
    """Supabaseの1000件上限を回避してテーブル全件を取得する"""
    all_rows = []
    start = 0

    while True:
        res = (
            supabase.table(table_name)
            .select("*")
            .range(start, start + page_size - 1)
            .execute()
        )
        if not res.data:
            break
        all_rows.extend(res.data)
        if len(res.data) < page_size:
            break
        start += page_size

    return all_rows


def normalize_for_parquet(df: pd.DataFrame) -> pd.DataFrame:
    """Parquet保存時にエラーになりやすいdict/listカラムをJSON文字列へ変換する"""
    df_out = df.copy()
    for col in df_out.columns:
        if df_out[col].dtype == "object":
            has_nested = df_out[col].apply(lambda x: isinstance(x, (dict, list))).any()
            if has_nested:
                df_out[col] = df_out[col].apply(
                    lambda x: "{}" if x is None or (isinstance(x, float) and pd.isna(x)) else json.dumps(x, ensure_ascii=False)
                )
    return df_out


def file_size_mb(path: Path) -> float:
    """ファイルサイズをMB単位で返す"""
    return path.stat().st_size / (1024 * 1024)


def merge_and_save_parquet(
    df_new: pd.DataFrame,
    out_path: Path,
    key_cols: list,
    sort_cols: list,
):
    """既存のParquetと結合し、重複排除・ソートして永続累積保存する"""
    if out_path.exists():
        df_old = pd.read_parquet(out_path)
        df_merged = pd.concat([df_old, df_new], ignore_index=True)
    else:
        df_merged = df_new.copy()

    # キー列の型を揃えてから重複排除（新しいデータを優先）
    for col in key_cols:
        if col in df_merged.columns:
            df_merged[col] = df_merged[col].astype(str)

    df_merged = df_merged.drop_duplicates(subset=key_cols, keep="last")
    valid_sort_cols = [c for c in sort_cols if c in df_merged.columns]
    if valid_sort_cols:
        df_merged = df_merged.sort_values(valid_sort_cols).reset_index(drop=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    df_merged.to_parquet(out_path, index=False)
    return len(df_merged), file_size_mb(out_path)


def cleanup_old_generations(db_backups_dir: Path, keep_count: int = MAX_BACKUP_GENERATIONS):
    """世代バックアップフォルダが指定数を超えた場合に古いフォルダを削除する"""
    gen_dirs = sorted(
        [d for d in db_backups_dir.iterdir() if d.is_dir() and d.name.isdigit() and len(d.name) == 8]
    )
    if len(gen_dirs) <= keep_count:
        return

    remove_targets = gen_dirs[:-keep_count]
    for target in remove_targets:
        shutil.rmtree(target)
        print(f"  > 古い世代バックアップを削除しました: {target.name}")


def main():
    sys.stdout.reconfigure(line_buffering=True)
    print("=== Googleドライブ バックアップ＆累積処理を開始します ===")

    gdrive_root = Path(os.environ.get("INVEST_GDRIVE_ROOT", r"G:\マイドライブ\_投資"))
    db_root = gdrive_root / "03_データベース累積"
    if not db_root.exists():
        print(f"! エラー: 保存先ディレクトリが見つかりません: {db_root}")
        sys.exit(1)

    master_dir = db_root / "master"
    prices_daily_dir = db_root / "prices_daily"
    margin_dir = db_root / "margin_balances"
    signals_dir = db_root / "signals_history"
    db_backups_dir = db_root / "db_backups"
    today_str = datetime.date.today().strftime("%Y%m%d")
    gen_dir = db_backups_dir / today_str

    for d in [master_dir, prices_daily_dir, margin_dir, signals_dir, gen_dir]:
        d.mkdir(parents=True, exist_ok=True)

    supabase = get_supabase_client()
    summary = []

    for table in TARGET_TABLES:
        print(f"\n[{table}] 全件取得中...")
        try:
            rows = fetch_all_rows(supabase, table)
        except Exception as e:
            print(f"  ! 取得エラー（未作成テーブルの可能性あり、スキップ）: {e}")
            summary.append((f"{table} (skipped)", 0, 0.0))
            continue
        print(f"  - 取得件数: {len(rows)} 件")

        if not rows:
            summary.append((f"{table} (empty)", 0, 0.0))
            continue

        df = normalize_for_parquet(pd.DataFrame(rows))

        # 1. 世代バックアップ（db_backups/YYYYMMDD/<table>.parquet）
        gen_path = gen_dir / f"{table}.parquet"
        df.to_parquet(gen_path, index=False)
        summary.append((f"db_backups/{today_str}/{table}.parquet", len(df), file_size_mb(gen_path)))

        # 2. 最新マスタースナップショット（master/<table>_latest.parquet）
        if table in MASTER_SNAPSHOT_TABLES:
            master_path = master_dir / f"{table}_latest.parquet"
            df.to_parquet(master_path, index=False)
            summary.append((f"master/{table}_latest.parquet", len(df), file_size_mb(master_path)))

        # 3. 永続累積保存
        if table == "daily_stock_prices" and "trade_date" in df.columns:
            df["_year"] = df["trade_date"].astype(str).str.slice(0, 4)
            for year, df_year in df.groupby("_year"):
                df_save = df_year.drop(columns=["_year"])
                out_path = prices_daily_dir / f"prices_{year}.parquet"
                total_rows, size = merge_and_save_parquet(
                    df_save,
                    out_path,
                    key_cols=["ticker_symbol", "trade_date"],
                    sort_cols=["trade_date", "ticker_symbol"],
                )
                summary.append((f"prices_daily/prices_{year}.parquet", total_rows, size))
        elif table == "margin_balances" and "report_date" in df.columns:
            out_path = margin_dir / "margin_balances_all.parquet"
            total_rows, size = merge_and_save_parquet(
                df,
                out_path,
                key_cols=["ticker_symbol", "report_date"],
                sort_cols=["report_date", "ticker_symbol"],
            )
            summary.append(("margin_balances/margin_balances_all.parquet", total_rows, size))
        elif table == "market_indices" and "trade_date" in df.columns:
            out_path = prices_daily_dir / "market_indices_all.parquet"
            total_rows, size = merge_and_save_parquet(
                df,
                out_path,
                key_cols=["symbol", "trade_date"],
                sort_cols=["trade_date", "symbol"],
            )
            summary.append(("prices_daily/market_indices_all.parquet", total_rows, size))
        elif table == "signal_history" and "signal_date" in df.columns:
            out_path = signals_dir / "signal_history_all.parquet"
            total_rows, size = merge_and_save_parquet(
                df,
                out_path,
                key_cols=["signal_date", "ticker_symbol", "strategy_name"],
                sort_cols=["signal_date", "strategy_name", "ticker_symbol"],
            )
            summary.append(("signals_history/signal_history_all.parquet", total_rows, size))

    # 4. 古い世代バックアップの整理
    print("\n世代バックアップの整理チェック...")
    cleanup_old_generations(db_backups_dir, MAX_BACKUP_GENERATIONS)

    # 5. サマリー出力
    print("\n=== 保存完了サマリー ===")
    for rel_path, count, size in summary:
        print(f"  * {rel_path}: {count:,} 件 ({size:.2f} MB)")
    print("\n* Googleドライブへのバックアップ＆累積処理が完了しました！")


if __name__ == "__main__":
    main()
