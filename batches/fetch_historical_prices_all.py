import os
import yfinance as yf
import pandas as pd
from supabase import create_client, Client
from dotenv import load_dotenv

def get_supabase_client() -> Client:
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("SUPABASE_URL or SUPABASE_KEY is missing in .env")
    return create_client(url, key)

def fetch_all_historical_prices(years=10):
    print("=== 全銘柄の過去株価データの一括取得を開始します ===")
    supabase = get_supabase_client()
    
    # 全アクティブ銘柄を取得
    print("Supabaseから全銘柄一覧を取得中...")
    active_tickers = set()
    page_size = 1000
    start = 0
    while True:
        res = supabase.table("companies").select("ticker_symbol").eq("status", "ACTIVE").range(start, start + page_size - 1).execute()
        if not res.data:
            break
        active_tickers.update(row['ticker_symbol'] for row in res.data)
        start += page_size
        
    tickers = list(active_tickers)
    print(f"対象銘柄数: {len(tickers)} 件")
    
    yf_symbols = [f"{t}.T" for t in tickers]
    
    os.makedirs('data', exist_ok=True)
    parquet_path = f"data/historical_prices_all_{years}y.parquet"
    
    print(f"\nyfinanceから過去{years}年分のデータを一括ダウンロードしています...")
    print("(※約4000銘柄あるため、10〜20分程度かかる場合があります)")
    
    data = yf.download(yf_symbols, period=f"{years}y", group_by="ticker", auto_adjust=False, threads=True)
    
    if data.empty:
        print("エラー: データのダウンロードに失敗しました。")
        return
        
    print("\nデータの整形中...")
    
    records = []
    # yfinanceのマルチインデックス構造の処理
    for ticker in tickers:
        yf_sym = f"{ticker}.T"
        if yf_sym not in data.columns.levels[0]:
            continue
            
        df_ticker = data[yf_sym].dropna(subset=['Close'])
        if df_ticker.empty:
            continue
            
        for date, row in df_ticker.iterrows():
            date_str = date.strftime('%Y-%m-%d')
            try:
                records.append({
                    "ticker_symbol": ticker,
                    "trade_date": date_str,
                    "open_price": float(row['Open']) if not pd.isna(row['Open']) else None,
                    "high_price": float(row['High']) if not pd.isna(row['High']) else None,
                    "low_price": float(row['Low']) if not pd.isna(row['Low']) else None,
                    "close_price": float(row['Close']),
                    "adjusted_close": float(row['Adj Close']) if 'Adj Close' in row and not pd.isna(row['Adj Close']) else float(row['Close']),
                    "volume": int(row['Volume']) if not pd.isna(row['Volume']) else 0
                })
            except Exception as e:
                pass
                
    df_records = pd.DataFrame(records)
    print(f"総レコード数: {len(df_records)} 件")
    
    print(f"\nParquetファイルとして保存中 ({parquet_path}) ...")
    df_records.to_parquet(parquet_path, index=False)
    
    print("* 保存完了！")

if __name__ == "__main__":
    fetch_all_historical_prices(10)
