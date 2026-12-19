import os
import streamlit as st
from dotenv import load_dotenv
from supabase import Client, create_client


@st.cache_resource
def init_supabase() -> Client:
    """Supabaseクライアントをキャッシュ付きで初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url:
        try:
            url = st.secrets["SUPABASE_URL"]
            key = st.secrets["SUPABASE_KEY"]
        except Exception:
            pass
    if not url or not key:
        st.error("エラー: Supabaseの接続情報（SUPABASE_URL / SUPABASE_KEY）が見つかりません。")
        st.stop()
    return create_client(url, key)


def fetch_all_rows(supabase: Client, table: str, cols: str = "*", eq_filters: dict = None, page_size: int = 1000) -> list:
    """Supabaseの1000件上限を回避してテーブル全件を取得する"""
    all_rows = []
    start = 0
    while True:
        query = supabase.table(table).select(cols)
        if eq_filters:
            for k, v in eq_filters.items():
                query = query.eq(k, v)
        res = query.range(start, start + page_size - 1).execute()
        if not res.data:
            break
        all_rows.extend(res.data)
        if len(res.data) < page_size:
            break
        start += page_size
    return all_rows


def fetch_in_chunks(supabase: Client, table: str, cols: str, in_col: str, values: list, eq_filters: dict = None, chunk_size: int = 150) -> list:
    """IN句のURL長制限を回避しつつ分割取得する"""
    if not values:
        return []
    unique_vals = list(dict.fromkeys(values))
    results = []
    for i in range(0, len(unique_vals), chunk_size):
        chunk = unique_vals[i : i + chunk_size]
        query = supabase.table(table).select(cols).in_(in_col, chunk)
        if eq_filters:
            for k, v in eq_filters.items():
                query = query.eq(k, v)
        res = query.execute()
        if res.data:
            results.extend(res.data)
    return results


@st.cache_data(ttl=300)
def get_latest_market_indices(_supabase: Client) -> list:
    """各市場指数の最新営業日レコード一覧を取得する"""
    try:
        res = (
            _supabase.table("market_indices")
            .select("*")
            .order("trade_date", desc=True)
            .limit(100)
            .execute()
        )
        if not res.data:
            return []
        # シンボルごとに最新の1件だけを抽出
        latest_by_sym = {}
        for row in res.data:
            sym = row.get("symbol")
            if sym and sym not in latest_by_sym:
                latest_by_sym[sym] = row
        # 表示順を固定
        order = ["^N225", "1306.T", "2516.T", "^GSPC", "^IXIC", "^DJI", "JPY=X", "^TNX", "^VIX"]
        ordered = [latest_by_sym[s] for s in order if s in latest_by_sym]
        for s, row in latest_by_sym.items():
            if s not in order:
                ordered.append(row)
        return ordered
    except Exception:
        return []


@st.cache_data(ttl=300)
def get_latest_trade_dates(_supabase: Client, n: int = 2) -> list:
    """daily_stock_pricesから直近n営業日の日付一覧を降順で返す"""
    dates = []
    cursor = None
    for _ in range(n):
        query = _supabase.table("daily_stock_prices").select("trade_date")
        if cursor:
            query = query.lt("trade_date", cursor)
        res = query.order("trade_date", desc=True).limit(1).execute()
        if not res.data:
            break
        d = res.data[0]["trade_date"]
        dates.append(d)
        cursor = d
    return dates


@st.cache_data(ttl=300)
def get_latest_margin_date(_supabase: Client):
    """margin_balancesの最新基準日を取得する"""
    try:
        res = (
            _supabase.table("margin_balances")
            .select("report_date")
            .order("report_date", desc=True)
            .limit(1)
            .execute()
        )
        return res.data[0]["report_date"] if res.data else None
    except Exception:
        return None


@st.cache_data(ttl=300)
def get_today_signals(_supabase: Client) -> tuple:
    """signal_historyの最新日シグナル全件と日付を返す"""
    try:
        latest_res = (
            _supabase.table("signal_history")
            .select("signal_date")
            .order("signal_date", desc=True)
            .limit(1)
            .execute()
        )
        if not latest_res.data:
            return None, []
        latest_date = latest_res.data[0]["signal_date"]
        rows = fetch_all_rows(_supabase, "signal_history", "*", eq_filters={"signal_date": latest_date})
        return latest_date, rows
    except Exception:
        return None, []


@st.cache_data(ttl=120)
def get_favorites_with_details(_supabase: Client) -> list:
    """お気に入り銘柄に企業名・最新株価・信用倍率・次回決算日を結合して返す"""
    try:
        fav_res = _supabase.table("favorites").select("ticker_symbol").execute()
        if not fav_res.data:
            return []
        tickers = [r["ticker_symbol"] for r in fav_res.data]

        comps = fetch_in_chunks(
            _supabase,
            "companies",
            "ticker_symbol, company_name, sector_33, next_earnings_date, dividend_yield",
            "ticker_symbol",
            tickers,
        )
        comp_map = {c["ticker_symbol"]: c for c in comps}

        dates = get_latest_trade_dates(_supabase, n=1)
        price_map = {}
        if dates:
            prices = fetch_in_chunks(
                _supabase,
                "daily_stock_prices",
                "ticker_symbol, trade_date, close_price, price_change, volume",
                "ticker_symbol",
                tickers,
                eq_filters={"trade_date": dates[0]},
            )
            price_map = {p["ticker_symbol"]: p for p in prices}

        margin_date = get_latest_margin_date(_supabase)
        margin_map = {}
        if margin_date:
            margins = fetch_in_chunks(
                _supabase,
                "margin_balances",
                "ticker_symbol, report_date, margin_ratio, margin_buy_volume_change",
                "ticker_symbol",
                tickers,
                eq_filters={"report_date": margin_date},
            )
            margin_map = {m["ticker_symbol"]: m for m in margins}

        details = []
        for t in tickers:
            c = comp_map.get(t, {})
            p = price_map.get(t, {})
            m = margin_map.get(t, {})
            close_price = p.get("close_price")
            price_change = p.get("price_change")
            pct_change = None
            if close_price is not None and price_change is not None and (close_price - price_change) > 0:
                pct_change = (price_change / (close_price - price_change)) * 100.0
            details.append(
                {
                    "ticker_symbol": t,
                    "company_name": c.get("company_name", t),
                    "sector_33": c.get("sector_33", "-"),
                    "close_price": close_price,
                    "price_change": price_change,
                    "pct_change": pct_change,
                    "margin_ratio": m.get("margin_ratio"),
                    "dividend_yield": c.get("dividend_yield"),
                    "next_earnings_date": c.get("next_earnings_date"),
                }
            )
        return details
    except Exception:
        return []


def get_table_count(_supabase: Client, table: str, eq_col: str = None, eq_val=None):
    """テーブル件数を安全に取得する（未作成テーブル時はNoneを返す）"""
    try:
        query = _supabase.table(table).select("*", count="exact").limit(1)
        if eq_col is not None:
            query = query.eq(eq_col, eq_val)
        res = query.execute()
        return res.count
    except Exception:
        return None


def get_table_latest_value(_supabase: Client, table: str, col: str):
    """テーブル指定列の最新値を安全に取得する"""
    try:
        res = _supabase.table(table).select(col).order(col, desc=True).limit(1).execute()
        if res.data:
            return res.data[0].get(col)
        return None
    except Exception:
        return None
