import datetime
import os
import sys
import pandas as pd
from dotenv import load_dotenv
from supabase import Client, create_client

# 検証対象の営業日ホライズン
HORIZONS = [5, 20, 60]


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def fetch_all_rows_for_date(supabase: Client, table: str, date_col: str, date_val: str, cols: str = "*"):
    """特定日付のデータを1000件制限を回避して全件取得する"""
    rows = []
    start = 0
    step = 1000
    while True:
        res = (
            supabase.table(table)
            .select(cols)
            .eq(date_col, date_val)
            .range(start, start + step - 1)
            .execute()
        )
        if not res.data:
            break
        rows.extend(res.data)
        if len(res.data) < step:
            break
        start += step
    return rows


def fetch_all_rows(supabase: Client, table: str, cols: str = "*"):
    """テーブル全件を1000件制限を回避して取得する"""
    rows = []
    start = 0
    step = 1000
    while True:
        res = supabase.table(table).select(cols).range(start, start + step - 1).execute()
        if not res.data:
            break
        rows.extend(res.data)
        if len(res.data) < step:
            break
        start += step
    return rows


def record_today_signals(supabase: Client):
    """直近営業日のデータから各戦略シグナルを抽出し signal_history に記録する"""
    print("=== 1. 本日のシグナル抽出・記録 ===")

    # 直近2営業日の日付を取得（order DESC + 重複排除のため多めに取得）
    dates_res = (
        supabase.table("daily_stock_prices")
        .select("trade_date")
        .order("trade_date", desc=True)
        .limit(1000)
        .execute()
    )
    if not dates_res.data:
        print("! daily_stock_prices にデータがありません。")
        return 0

    latest_date = dates_res.data[0]["trade_date"]
    # 最新日より前の直近営業日を取得
    prev_res = (
        supabase.table("daily_stock_prices")
        .select("trade_date")
        .lt("trade_date", latest_date)
        .order("trade_date", desc=True)
        .limit(1)
        .execute()
    )
    if not prev_res.data:
        print("! 前営業日データが見つからないためスキップします。")
        return 0
    prev_date = prev_res.data[0]["trade_date"]
    print(f"  対象営業日: 当日={latest_date} / 前日={prev_date}")

    latest_rows = fetch_all_rows_for_date(
        supabase,
        "daily_stock_prices",
        "trade_date",
        latest_date,
        "ticker_symbol, close_price, volume, price_change",
    )
    prev_rows = fetch_all_rows_for_date(
        supabase,
        "daily_stock_prices",
        "trade_date",
        prev_date,
        "ticker_symbol, volume",
    )

    df_l = pd.DataFrame(latest_rows)
    df_p = pd.DataFrame(prev_rows).rename(columns={"volume": "prev_volume"})
    if df_l.empty or df_p.empty:
        print("! 株価データが不足しているためシグナル記録をスキップします。")
        return 0

    df_price = pd.merge(df_l, df_p, on="ticker_symbol", how="inner")
    price_map = dict(zip(df_l["ticker_symbol"], df_l["close_price"]))

    records = []

    # 戦略1: 出来高急増（前日出来高>=10,000 かつ 当日>=前日*3）
    df_surge = df_price[(df_price["prev_volume"] >= 10000) & (df_price["volume"] >= df_price["prev_volume"] * 3)]
    for _, row in df_surge.iterrows():
        ratio = round(float(row["volume"]) / float(row["prev_volume"]), 2) if row["prev_volume"] > 0 else None
        records.append({
            "signal_date": latest_date,
            "ticker_symbol": row["ticker_symbol"],
            "strategy_name": "出来高急増",
            "entry_price": float(row["close_price"]) if pd.notna(row["close_price"]) else None,
            "score": ratio,
            "metadata": {"volume": int(row["volume"]), "prev_volume": int(row["prev_volume"]), "volume_ratio": ratio},
        })

    # 戦略2: 閑散底打ち（前日出来高<10,000 かつ 当日>=50,000 かつ 前日比>0）
    df_wake = df_price[
        (df_price["prev_volume"] < 10000)
        & (df_price["volume"] >= 50000)
        & (df_price["price_change"] > 0)
    ]
    for _, row in df_wake.iterrows():
        records.append({
            "signal_date": latest_date,
            "ticker_symbol": row["ticker_symbol"],
            "strategy_name": "閑散底打ち",
            "entry_price": float(row["close_price"]) if pd.notna(row["close_price"]) else None,
            "score": float(row["volume"]),
            "metadata": {"volume": int(row["volume"]), "prev_volume": int(row["prev_volume"]), "price_change": float(row["price_change"])},
        })

    # 最新の信用残高を取得
    margin_date_res = (
        supabase.table("margin_balances")
        .select("report_date")
        .order("report_date", desc=True)
        .limit(1)
        .execute()
    )
    if margin_date_res.data:
        m_date = margin_date_res.data[0]["report_date"]
        margin_rows = fetch_all_rows_for_date(supabase, "margin_balances", "report_date", m_date)
        df_m = pd.DataFrame(margin_rows)
        if not df_m.empty:
            # 戦略3: 踏み上げ期待（信用倍率<1.0 かつ 売残>=50,000）
            df_squeeze = df_m[(df_m["margin_ratio"].notna()) & (df_m["margin_ratio"] < 1.0) & (df_m["margin_sell_volume"] >= 50000)]
            for _, row in df_squeeze.iterrows():
                t = row["ticker_symbol"]
                entry = price_map.get(t)
                if entry is None or pd.isna(entry):
                    continue
                records.append({
                    "signal_date": latest_date,
                    "ticker_symbol": t,
                    "strategy_name": "踏み上げ期待",
                    "entry_price": float(entry),
                    "score": float(row["margin_ratio"]),
                    "metadata": {
                        "report_date": m_date,
                        "margin_ratio": float(row["margin_ratio"]),
                        "margin_sell_volume": int(row["margin_sell_volume"]),
                    },
                })

            # 戦略4: しこり玉解消（買残前週比<=-50,000）
            df_clear = df_m[(df_m["margin_buy_volume_change"].notna()) & (df_m["margin_buy_volume_change"] <= -50000)]
            for _, row in df_clear.iterrows():
                t = row["ticker_symbol"]
                entry = price_map.get(t)
                if entry is None or pd.isna(entry):
                    continue
                records.append({
                    "signal_date": latest_date,
                    "ticker_symbol": t,
                    "strategy_name": "しこり玉解消",
                    "entry_price": float(entry),
                    "score": float(row["margin_buy_volume_change"]),
                    "metadata": {
                        "report_date": m_date,
                        "margin_buy_volume_change": int(row["margin_buy_volume_change"]),
                        "margin_buy_volume": int(row["margin_buy_volume"]) if pd.notna(row["margin_buy_volume"]) else None,
                    },
                })

    # 戦略5: 4K企業候補（company_fundamentals にデータがある場合）
    try:
        fund_rows = fetch_all_rows(
            supabase,
            "company_fundamentals",
            "ticker_symbol, revenue_growth, operating_margin, market_cap, trailing_pe, pbr, roe",
        )
        if fund_rows:
            df_f = pd.DataFrame(fund_rows)
            df_4k = df_f[
                (df_f["revenue_growth"].notna())
                & (df_f["operating_margin"].notna())
                & (df_f["market_cap"].notna())
                & (df_f["revenue_growth"] >= 10.0)
                & (df_f["operating_margin"] >= 10.0)
                & (df_f["market_cap"] <= 300_000_000_000)
            ]
            for _, row in df_4k.iterrows():
                t = row["ticker_symbol"]
                entry = price_map.get(t)
                if entry is None or pd.isna(entry):
                    continue
                score_val = round(float(row["revenue_growth"]) + float(row["operating_margin"]), 2)
                records.append({
                    "signal_date": latest_date,
                    "ticker_symbol": t,
                    "strategy_name": "4K企業候補",
                    "entry_price": float(entry),
                    "score": score_val,
                    "metadata": {
                        "revenue_growth": float(row["revenue_growth"]),
                        "operating_margin": float(row["operating_margin"]),
                        "market_cap": int(row["market_cap"]),
                    },
                })
    except Exception as e:
        print(f"  ! company_fundamentals 参照をスキップ: {e}")

    if not records:
        print("  - 本日該当するシグナルはありませんでした。")
        return 0

    # 500件単位でupsert（重複時は最新値で更新）
    chunk_size = 500
    saved = 0
    for i in range(0, len(records), chunk_size):
        chunk = records[i : i + chunk_size]
        supabase.table("signal_history").upsert(
            chunk,
            on_conflict="signal_date,ticker_symbol,strategy_name",
        ).execute()
        saved += len(chunk)

    print(f"  * シグナル記録完了: {saved} 件 (対象日: {latest_date})")
    return saved


def evaluate_pending_signals(supabase: Client):
    """未検証の過去シグナルに対して5/20/60営業日後の株価と騰落率を算出・更新する"""
    print("\n=== 2. 過去シグナルの勝敗自動検証 ===")

    # いずれかのホライズンが未計算のシグナルを取得
    pending = []
    start = 0
    step = 1000
    while True:
        res = (
            supabase.table("signal_history")
            .select("signal_id, signal_date, ticker_symbol, entry_price, price_5d, return_5d, price_20d, return_20d, price_60d, return_60d")
            .or_("return_5d.is.null,return_20d.is.null,return_60d.is.null")
            .range(start, start + step - 1)
            .execute()
        )
        if not res.data:
            break
        pending.extend(res.data)
        if len(res.data) < step:
            break
        start += step

    if not pending:
        print("  - 未検証のシグナルはありません。")
        return 0

    print(f"  - 未検証シグナル数: {len(pending)} 件")

    # 対象銘柄の最小シグナル日以降の株価をまとめて取得
    tickers = sorted(set(r["ticker_symbol"] for r in pending))
    min_date = min(r["signal_date"] for r in pending)

    price_by_ticker = {}
    for i in range(0, len(tickers), 100):
        chunk_t = tickers[i : i + 100]
        p_start = 0
        while True:
            p_res = (
                supabase.table("daily_stock_prices")
                .select("ticker_symbol, trade_date, close_price")
                .in_("ticker_symbol", chunk_t)
                .gt("trade_date", min_date)
                .order("trade_date", desc=False)
                .range(p_start, p_start + 999)
                .execute()
            )
            if not p_res.data:
                break
            for row in p_res.data:
                price_by_ticker.setdefault(row["ticker_symbol"], []).append(
                    (row["trade_date"], float(row["close_price"]))
                )
            if len(p_res.data) < 1000:
                break
            p_start += 1000

    # 各銘柄の履歴を日付昇順に保証
    for t in price_by_ticker:
        price_by_ticker[t].sort(key=lambda x: x[0])

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    updated_count = 0

    for sig in pending:
        entry = sig.get("entry_price")
        if not entry or entry <= 0:
            continue

        future_rows = [
            (d, p) for d, p in price_by_ticker.get(sig["ticker_symbol"], [])
            if d > sig["signal_date"]
        ]
        if not future_rows:
            continue

        update_fields = {}
        for h in HORIZONS:
            ret_col = f"return_{h}d"
            price_col = f"price_{h}d"
            if sig.get(ret_col) is None and len(future_rows) >= h:
                target_price = future_rows[h - 1][1]
                ret_pct = ((target_price - entry) / entry) * 100.0
                update_fields[price_col] = round(target_price, 4)
                update_fields[ret_col] = round(ret_pct, 2)

        if update_fields:
            update_fields["evaluated_at"] = now_iso
            supabase.table("signal_history").update(update_fields).eq("signal_id", sig["signal_id"]).execute()
            updated_count += 1

    print(f"  * 検証更新完了: {updated_count} 件")
    return updated_count


def print_summary(supabase: Client):
    """戦略ごとの記録数・検証済み件数・勝率・平均リターンを表示する"""
    print("\n=== 3. 戦略別シグナル成績サマリー ===")
    all_rows = fetch_all_rows(
        supabase,
        "signal_history",
        "strategy_name, return_5d, return_20d, return_60d",
    )
    if not all_rows:
        print("  - signal_history にまだデータがありません。")
        return

    df = pd.DataFrame(all_rows)
    for strategy, grp in df.groupby("strategy_name"):
        total = len(grp)
        parts = [f"記録={total}件"]
        for h in HORIZONS:
            col = f"return_{h}d"
            valid = grp[col].dropna()
            if len(valid) > 0:
                win_rate = (valid > 0).mean() * 100.0
                avg_ret = valid.mean()
                parts.append(f"{h}日: n={len(valid)} 勝率={win_rate:.1f}% 平均={avg_ret:+.2f}%")
            else:
                parts.append(f"{h}日: 未到達")
        print(f"  * {strategy}: " + " / ".join(parts))


def main():
    sys.stdout.reconfigure(line_buffering=True)
    supabase = get_supabase_client()
    record_today_signals(supabase)
    evaluate_pending_signals(supabase)
    print_summary(supabase)


if __name__ == "__main__":
    main()
