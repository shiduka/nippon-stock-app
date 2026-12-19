import argparse
import math
import os
import sys
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client

# 取得対象の市場指数・マクロ指標一覧（シンボル: 日本語表示名）
TARGET_INDICES = {
    "^N225": "日経平均株価",
    "1306.T": "TOPIX連動ETF",
    "2516.T": "東証グロース250ETF",
    "^GSPC": "S&P500",
    "^IXIC": "NASDAQ総合",
    "^DJI": "NYダウ",
    "JPY=X": "ドル円",
    "^TNX": "米10年債利回り",
    "^VIX": "VIX恐怖指数",
}


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def safe_float(val):
    """NaN・無限大をNoneに正規化してfloatで返す"""
    if val is None or pd.isna(val):
        return None
    f = float(val)
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def fetch_market_indices(period: str = "1mo"):
    """yfinanceから対象9指数を一括取得してレコードリストを生成する"""
    symbols = list(TARGET_INDICES.keys())
    print(f"yfinanceから市場指数 {len(symbols)} 件を取得中 (period={period})...")

    data = yf.download(
        tickers=symbols,
        period=period,
        group_by="ticker",
        auto_adjust=False,
        threads=True,
        progress=False,
    )

    if data is None or data.empty:
        print("! エラー: 市場指数データの取得結果が空でした。")
        return []

    records = []
    for sym, name in TARGET_INDICES.items():
        if isinstance(data.columns, pd.MultiIndex):
            if sym not in data.columns.get_level_values(0):
                print(f"  ! [{sym}] {name}: データが見つかりません")
                continue
            df_sym = data[sym].copy()
        else:
            df_sym = data.copy()

        df_sym = df_sym.dropna(subset=["Close"])
        if df_sym.empty:
            print(f"  ! [{sym}] {name}: 有効な終値行がありません")
            continue

        # 前日比および騰落率（%）を算出
        df_sym["Prev_Close"] = df_sym["Close"].shift(1)
        df_sym["Price_Change"] = df_sym["Close"] - df_sym["Prev_Close"]
        df_sym["Change_Pct"] = (df_sym["Price_Change"] / df_sym["Prev_Close"]) * 100.0

        count = 0
        for idx, row in df_sym.iterrows():
            close_val = safe_float(row.get("Close"))
            if close_val is None:
                continue

            open_val = safe_float(row.get("Open"))
            high_val = safe_float(row.get("High"))
            low_val = safe_float(row.get("Low"))
            chg_val = safe_float(row.get("Price_Change"))
            pct_val = safe_float(row.get("Change_Pct"))
            raw_vol = row.get("Volume")
            vol_val = int(raw_vol) if raw_vol is not None and not pd.isna(raw_vol) else 0

            records.append(
                {
                    "symbol": sym,
                    "trade_date": str(idx.date()),
                    "index_name": name,
                    "open_price": open_val,
                    "high_price": high_val,
                    "low_price": low_val,
                    "close_price": close_val,
                    "price_change": chg_val,
                    "change_pct": pct_val,
                    "volume": vol_val,
                }
            )
            count += 1

        last_date = str(df_sym.index[-1].date())
        last_close = float(df_sym["Close"].iloc[-1])
        print(f"  > [{sym}] {name}: {count} 行取得 (最新 {last_date} / {last_close:,.2f})")

    return records


def save_market_indices(supabase: Client, records):
    """取得した市場指数データをSupabaseへ保存(upsert)する"""
    total = len(records)
    print(f"\nSupabase market_indices への保存開始 (合計 {total} 件)...")
    chunk_size = 500
    saved = 0
    for i in range(0, total, chunk_size):
        chunk = records[i : i + chunk_size]
        supabase.table("market_indices").upsert(chunk).execute()
        saved += len(chunk)
        print(f"  [{saved}/{total}] 件 保存完了")
    print("* 市場指数データの保存が完了しました！")


def main():
    parser = argparse.ArgumentParser(description="市場指数・マクロ指標を取得してSupabaseへ保存する")
    parser.add_argument("--period", type=str, default="1mo", help="取得期間 (例: 1mo, 3mo, 1y)")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    supabase = get_supabase_client()
    records = fetch_market_indices(period=args.period)
    if not records:
        sys.exit(1)
    save_market_indices(supabase, records)


if __name__ == "__main__":
    main()
