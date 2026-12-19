import argparse
import os
import sys
import time
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client


def init_supabase() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def get_active_tickers(supabase: Client, limit=None):
    """Supabaseの企業マスターから上場中の銘柄コード一覧を取得する"""
    print("Supabaseから取得対象の銘柄を読み込んでいます...")

    all_tickers = []
    start = 0
    step = 1000

    # 1000件制限を回避するため、全件取れるまでページネーションループ
    while True:
        res = (
            supabase.table("companies")
            .select("ticker_symbol")
            .eq("status", "ACTIVE")
            .range(start, start + step - 1)
            .execute()
        )
        if not res.data:
            break
        all_tickers.extend([item["ticker_symbol"] for item in res.data])
        if len(res.data) < step:
            break
        start += step

    if limit:
        all_tickers = all_tickers[:limit]

    print(f"取得対象: {len(all_tickers)} 銘柄")
    return all_tickers


def extract_ticker_df(data: pd.DataFrame, ticker: str, chunk_size: int) -> pd.DataFrame:
    """yf.downloadの戻り値から単一銘柄のDataFrameを安全に取り出す"""
    yf_ticker = f"{ticker}.T"
    if data is None or data.empty:
        return pd.DataFrame()

    # マルチインデックスかどうかを判定して抽出
    if isinstance(data.columns, pd.MultiIndex):
        level0 = data.columns.get_level_values(0)
        if yf_ticker in level0:
            return data[yf_ticker].copy()
        return pd.DataFrame()

    # 単一銘柄チャンクでフラットカラムが返った場合
    if chunk_size == 1:
        return data.copy()

    return pd.DataFrame()


def fetch_daily_stock_data(ticker_list, days=5, batch_size=200):
    """yfinanceのバッチダウンロードで直近の株価を取得する"""
    results = []
    fetched_tickers = set()
    total = len(ticker_list)
    total_chunks = (total + batch_size - 1) // batch_size

    # 前日比計算および休場日を考慮して余裕を持った期間を指定
    period_days = days + 7

    for chunk_idx in range(total_chunks):
        start_i = chunk_idx * batch_size
        end_i = min(start_i + batch_size, total)
        chunk_tickers = ticker_list[start_i:end_i]
        yf_symbols = [f"{t}.T" for t in chunk_tickers]

        print(f"  > バッチ {chunk_idx + 1}/{total_chunks} ({start_i + 1}〜{end_i} / {total} 銘柄) を取得中...")

        try:
            data = yf.download(
                tickers=yf_symbols,
                period=f"{period_days}d",
                group_by="ticker",
                auto_adjust=False,
                threads=True,
                progress=False,
            )
        except Exception as e:
            print(f"  ! バッチ {chunk_idx + 1} ダウンロードエラー: {e}")
            time.sleep(1.0)
            continue

        chunk_hit = 0
        for ticker in chunk_tickers:
            try:
                hist = extract_ticker_df(data, ticker, len(chunk_tickers))
                if hist.empty or "Close" not in hist.columns:
                    continue

                # 終値がNaNの行（取引なし・祝日等）を除外
                hist = hist.dropna(subset=["Close"])
                if hist.empty:
                    continue

                # 前日比を算出してから直近days営業日分を抽出
                hist["Price_Change"] = hist["Close"].diff()
                hist = hist.tail(days)

                has_adj = "Adj Close" in hist.columns
                has_valid_row = False

                for index, row in hist.iterrows():
                    close_val = row["Close"]
                    if pd.isna(close_val):
                        continue

                    open_val = row["Open"] if "Open" in row and not pd.isna(row["Open"]) else close_val
                    high_val = row["High"] if "High" in row and not pd.isna(row["High"]) else close_val
                    low_val = row["Low"] if "Low" in row and not pd.isna(row["Low"]) else close_val
                    adj_val = row["Adj Close"] if has_adj and not pd.isna(row["Adj Close"]) else close_val
                    vol_val = int(row["Volume"]) if "Volume" in row and not pd.isna(row["Volume"]) else 0
                    chg_val = float(row["Price_Change"]) if not pd.isna(row["Price_Change"]) else 0.0

                    record = {
                        "ticker_symbol": ticker,
                        "trade_date": str(index.date()),
                        "open_price": float(open_val),
                        "high_price": float(high_val),
                        "low_price": float(low_val),
                        "close_price": float(close_val),
                        "adjusted_close": float(adj_val),
                        "volume": vol_val,
                        "price_change": chg_val,
                        "is_stop_high": False,
                        "is_stop_low": False,
                    }
                    results.append(record)
                    has_valid_row = True

                if has_valid_row:
                    fetched_tickers.add(ticker)
                    chunk_hit += 1
            except Exception as e:
                print(f"  ! [{ticker}] 整形エラー: {e}")

        print(f"    - バッチ {chunk_idx + 1} 完了: {chunk_hit}/{len(chunk_tickers)} 銘柄取得")

        # 極端に取得率が低い場合はレートリミットの可能性が高いため、待機して1回リトライ
        if len(chunk_tickers) >= 10 and chunk_hit < len(chunk_tickers) * 0.5:
            print(f"    ! 取得率が低いため15秒待機してバッチ {chunk_idx + 1} をリトライします...")
            time.sleep(15.0)
            missing_in_chunk = [t for t in chunk_tickers if t not in fetched_tickers]
            if missing_in_chunk:
                try:
                    retry_data = yf.download(
                        tickers=[f"{t}.T" for t in missing_in_chunk],
                        period=f"{period_days}d",
                        group_by="ticker",
                        auto_adjust=False,
                        threads=True,
                        progress=False,
                    )
                    retry_hit = 0
                    for ticker in missing_in_chunk:
                        try:
                            hist = extract_ticker_df(retry_data, ticker, len(missing_in_chunk))
                            if hist.empty or "Close" not in hist.columns:
                                continue
                            hist = hist.dropna(subset=["Close"])
                            if hist.empty:
                                continue
                            hist["Price_Change"] = hist["Close"].diff()
                            hist = hist.tail(days)
                            has_adj = "Adj Close" in hist.columns
                            has_valid_row = False
                            for index, row in hist.iterrows():
                                close_val = row["Close"]
                                if pd.isna(close_val):
                                    continue
                                open_val = row["Open"] if "Open" in row and not pd.isna(row["Open"]) else close_val
                                high_val = row["High"] if "High" in row and not pd.isna(row["High"]) else close_val
                                low_val = row["Low"] if "Low" in row and not pd.isna(row["Low"]) else close_val
                                adj_val = row["Adj Close"] if has_adj and not pd.isna(row["Adj Close"]) else close_val
                                vol_val = int(row["Volume"]) if "Volume" in row and not pd.isna(row["Volume"]) else 0
                                chg_val = float(row["Price_Change"]) if not pd.isna(row["Price_Change"]) else 0.0
                                results.append({
                                    "ticker_symbol": ticker,
                                    "trade_date": str(index.date()),
                                    "open_price": float(open_val),
                                    "high_price": float(high_val),
                                    "low_price": float(low_val),
                                    "close_price": float(close_val),
                                    "adjusted_close": float(adj_val),
                                    "volume": vol_val,
                                    "price_change": chg_val,
                                    "is_stop_high": False,
                                    "is_stop_low": False,
                                })
                                has_valid_row = True
                            if has_valid_row:
                                fetched_tickers.add(ticker)
                                retry_hit += 1
                        except Exception as e:
                            print(f"  ! [{ticker}] リトライ整形エラー: {e}")
                    print(f"    - バッチ {chunk_idx + 1} リトライ完了: +{retry_hit} 銘柄取得")
                except Exception as e:
                    print(f"    ! バッチ {chunk_idx + 1} リトライエラー: {e}")

        # レートリミット回避のための待機
        if chunk_idx + 1 < total_chunks:
            time.sleep(2.5)

    return results, fetched_tickers


def save_stock_prices(supabase: Client, data):
    """取得した株価をSupabaseへ保存(upsert)する"""
    total_count = len(data)
    print(f"\nSupabaseへの保存を開始します (合計 {total_count} レコード)")
    chunk_size = 1000
    success_count = 0

    for i in range(0, total_count, chunk_size):
        chunk = data[i : i + chunk_size]
        try:
            supabase.table("daily_stock_prices").upsert(chunk).execute()
            success_count += len(chunk)
            print(f"  [{success_count} / {total_count}] 件 保存完了...")
            time.sleep(0.3)
        except Exception as e:
            print(f"  ! 保存エラー (offset {i}): {e}")
            raise

    print("* 株価データの保存処理が完了しました！")


def main():
    parser = argparse.ArgumentParser(description="全上場銘柄の日次株価をバッチ取得してSupabaseへ保存する")
    parser.add_argument("--days", type=int, default=5, help="取得する直近営業日数 (デフォルト: 5)")
    parser.add_argument("--batch-size", type=int, default=200, help="1バッチあたりの銘柄数 (デフォルト: 200)")
    parser.add_argument("--limit", type=int, default=None, help="テスト用の最大銘柄数")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    supabase = init_supabase()
    target_tickers = get_active_tickers(supabase, limit=args.limit)

    if not target_tickers:
        print("! 対象銘柄が0件のため終了します。")
        sys.exit(1)

    print(f"\nyfinanceバッチ取得を開始します (直近{args.days}営業日 / {args.batch_size}銘柄単位)...")
    start_time = time.time()
    stock_data, fetched_tickers = fetch_daily_stock_data(
        target_tickers,
        days=args.days,
        batch_size=args.batch_size,
    )
    elapsed = time.time() - start_time

    ratio = (len(fetched_tickers) / len(target_tickers)) * 100
    print(
        f"\n取得結果: {len(fetched_tickers)}/{len(target_tickers)} 銘柄 ({ratio:.1f}%) / "
        f"{len(stock_data)} レコード / 所要時間 {elapsed:.1f} 秒"
    )

    # 取得率が50%未満の場合は異常終了させ、GitHub Actions等で検知できるようにする
    if len(fetched_tickers) < len(target_tickers) * 0.5:
        print("! エラー: 取得銘柄数が対象全体の50%未満のため、異常終了します。")
        sys.exit(1)

    if stock_data:
        save_stock_prices(supabase, stock_data)
    else:
        print("! 保存できる株価データがありませんでした。")
        sys.exit(1)


if __name__ == "__main__":
    main()
