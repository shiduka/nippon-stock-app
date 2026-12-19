import argparse
import datetime
import math
import os
import sys
import time
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def get_active_tickers(supabase: Client):
    """Supabaseからアクティブな銘柄コード一覧を取得する"""
    tickers = []
    page_size = 1000
    start = 0
    while True:
        res = (
            supabase.table("companies")
            .select("ticker_symbol")
            .eq("status", "ACTIVE")
            .range(start, start + page_size - 1)
            .execute()
        )
        if not res.data:
            break
        tickers.extend(row["ticker_symbol"] for row in res.data)
        if len(res.data) < page_size:
            break
        start += page_size
    return tickers


def get_existing_fundamental_tickers(supabase: Client):
    """すでにcompany_fundamentalsに登録済みの銘柄コード集合を取得する"""
    existing = set()
    page_size = 1000
    start = 0
    while True:
        res = (
            supabase.table("company_fundamentals")
            .select("ticker_symbol")
            .range(start, start + page_size - 1)
            .execute()
        )
        if not res.data:
            break
        existing.update(row["ticker_symbol"] for row in res.data)
        if len(res.data) < page_size:
            break
        start += page_size
    return existing


def normalize_number(val, scale: float = 1.0, as_int: bool = False):
    """異常値(NaN/Inf/None)を除外してスケーリングする"""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    scaled = f * scale
    if as_int:
        return int(round(scaled))
    return round(scaled, 4)


def extract_fundamental_record(ticker: str, info: dict) -> dict:
    """yfinanceのinfo辞書からcompany_fundamentals用の1レコードを生成する"""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    # dividendYieldはyfinanceが%直値（例: 3.02 = 3.02%）を返すため100倍しない
    return {
        "ticker_symbol": ticker,
        "market_cap": normalize_number(info.get("marketCap"), as_int=True),
        "trailing_pe": normalize_number(info.get("trailingPE")),
        "forward_pe": normalize_number(info.get("forwardPE")),
        "pbr": normalize_number(info.get("priceToBook")),
        "roe": normalize_number(info.get("returnOnEquity"), scale=100.0),
        "operating_margin": normalize_number(info.get("operatingMargins"), scale=100.0),
        "profit_margin": normalize_number(info.get("profitMargins"), scale=100.0),
        "revenue_growth": normalize_number(info.get("revenueGrowth"), scale=100.0),
        "earnings_growth": normalize_number(info.get("earningsGrowth"), scale=100.0),
        "debt_to_equity": normalize_number(info.get("debtToEquity")),
        "current_ratio": normalize_number(info.get("currentRatio")),
        "dividend_yield": normalize_number(info.get("dividendYield"), scale=1.0),
        "payout_ratio": normalize_number(info.get("payoutRatio"), scale=100.0),
        "week52_high": normalize_number(info.get("fiftyTwoWeekHigh")),
        "week52_low": normalize_number(info.get("fiftyTwoWeekLow")),
        "updated_at": now_iso,
    }


def flush_batch(supabase: Client, buffer: list):
    """バッファに溜まったレコードをSupabaseへupsertする"""
    if not buffer:
        return 0
    supabase.table("company_fundamentals").upsert(buffer).execute()
    count = len(buffer)
    buffer.clear()
    return count


def main():
    parser = argparse.ArgumentParser(description="全銘柄の財務・バリュエーション指標を取得してSupabaseへ保存する")
    parser.add_argument("--only-missing", action="store_true", help="すでに登録済みの銘柄をスキップする")
    parser.add_argument("--limit", type=int, default=None, help="テスト用の最大取得銘柄数")
    parser.add_argument("--sleep", type=float, default=0.35, help="銘柄間の待機秒数 (デフォルト: 0.35)")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    supabase = get_supabase_client()

    target_tickers = get_active_tickers(supabase)
    if args.only_missing:
        existing = get_existing_fundamental_tickers(supabase)
        target_tickers = [t for t in target_tickers if t not in existing]
        print(f"--only-missing 指定: 登録済み {len(existing)} 銘柄をスキップ")

    if args.limit is not None:
        target_tickers = target_tickers[: args.limit]

    total = len(target_tickers)
    print(f"財務指標の取得対象: {total} 銘柄 (sleep={args.sleep}s)")
    if total == 0:
        print("* 対象銘柄がないため終了します。")
        return

    buffer = []
    saved_total = 0
    error_count = 0
    skip_count = 0

    for i, ticker in enumerate(target_tickers, start=1):
        try:
            info = yf.Ticker(f"{ticker}.T").info
            if not info or not isinstance(info, dict):
                skip_count += 1
            else:
                rec = extract_fundamental_record(ticker, info)
                # 最低限いずれかの財務指標が取れた場合のみ保存
                metric_keys = [
                    "market_cap", "trailing_pe", "pbr", "roe",
                    "operating_margin", "revenue_growth", "week52_high",
                ]
                if any(rec[k] is not None for k in metric_keys):
                    buffer.append(rec)
                else:
                    skip_count += 1
        except Exception as e:
            error_count += 1
            if error_count <= 20:
                print(f"  ! [{ticker}] 取得エラー: {e}")

        # 100件ごとにバッチ保存
        if len(buffer) >= 100:
            saved_total += flush_batch(supabase, buffer)
            print(f"  > 進捗 {i}/{total} 銘柄 (保存累計: {saved_total} 件 / スキップ: {skip_count} / エラー: {error_count})")

        if args.sleep > 0 and i < total:
            time.sleep(args.sleep)

    # 端数を保存
    if buffer:
        saved_total += flush_batch(supabase, buffer)

    print(
        f"\n* 財務指標の取得完了: 保存 {saved_total} 件 / "
        f"スキップ {skip_count} 件 / エラー {error_count} 件"
    )


if __name__ == "__main__":
    main()
