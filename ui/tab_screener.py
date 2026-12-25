import datetime
import pandas as pd
import streamlit as st
from supabase import Client
from ui.db import (
    fetch_all_rows,
    fetch_in_chunks,
    get_latest_margin_date,
    get_latest_market_indices,
    get_latest_trade_dates,
    get_today_signals,
)
from ui.scoring import format_market_cap
from ui.tab_detail import render_stock_quick_preview


def _apply_earnings_exclusion(
    supabase: Client,
    df: pd.DataFrame,
    exclude_earnings: bool,
    exclude_delisting: bool = False,
    exclude_extra_margin: bool = False,
) -> pd.DataFrame:
    """安全フィルタ（決算7日以内・上場廃止ウォッチ・増担保規制）を一括適用する"""
    if df.empty or "ticker_symbol" not in df.columns:
        return df
    out = df

    if exclude_earnings:
        today = datetime.date.today()
        next_week = today + datetime.timedelta(days=7)
        e_res = (
            supabase.table("companies")
            .select("ticker_symbol")
            .gte("next_earnings_date", today.isoformat())
            .lte("next_earnings_date", next_week.isoformat())
            .execute()
        )
        e_tickers = {r["ticker_symbol"] for r in (e_res.data or [])}
        if e_tickers:
            out = out[~out["ticker_symbol"].isin(e_tickers)]

    if exclude_delisting:
        try:
            dl_rows = fetch_all_rows(supabase, "delisting_watches", "ticker_symbol", eq_filters={"status": "ACTIVE"})
            dl_tickers = {r["ticker_symbol"] for r in dl_rows}
            if dl_tickers:
                out = out[~out["ticker_symbol"].isin(dl_tickers)]
        except Exception:
            pass

    if exclude_extra_margin:
        try:
            reg_rows = fetch_all_rows(
                supabase,
                "margin_regulations",
                "ticker_symbol",
                eq_filters={"status": "ACTIVE", "regulation_type": "増担保"},
            )
            reg_tickers = {r["ticker_symbol"] for r in reg_rows}
            if reg_tickers:
                out = out[~out["ticker_symbol"].isin(reg_tickers)]
        except Exception:
            pass

    return out.copy()


def _show_result_table(supabase: Client, df_display: pd.DataFrame, filename: str, message: str, table_key: str):
    """検索結果テーブル（行クリックでチャート表示）とCSVダウンロードボタンを共通表示する"""
    st.success(message)
    st.caption("💡 行をクリック／タップすると、下にその銘柄のチャート・3時間軸スコア・お気に入りボタンが表示されます。")

    event = st.dataframe(
        df_display,
        hide_index=True,
        use_container_width=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"tbl_{table_key}",
    )

    csv_bytes = df_display.to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        label="📥 CSVダウンロード",
        data=csv_bytes,
        file_name=filename,
        mime="text/csv",
        key=f"dl_{table_key}",
    )

    # 選択された行があればチャート＆詳細をその場に表示
    selected_rows = event.selection.rows if event and getattr(event, "selection", None) else []
    if selected_rows and "コード" in df_display.columns:
        row_idx = selected_rows[0]
        if 0 <= row_idx < len(df_display):
            ticker = str(df_display.iloc[row_idx]["コード"])
            st.markdown("---")
            with st.spinner(f"{ticker} の詳細・チャートを読み込み中..."):
                render_stock_quick_preview(supabase, ticker, key_prefix=f"scr_{table_key}")


def _render_intraday_candidates(
    supabase: Client,
    exclude_earnings: bool,
    exclude_delisting: bool,
    exclude_extra_margin: bool,
):
    """複数戦略・流動性・値幅を組み合わせた日中トレード候補一覧を描画する"""
    st.subheader("☀️ 日中トレード候補（複数戦略 × 流動性 × 値幅）")
    st.write(
        "日中取引に向く戦略（出来高急増・踏み上げ期待・しこり玉解消など）の重複に加え、"
        "板の厚さ（売買代金）と直近の日中値幅から翌営業日の監視候補を抽出します。"
    )
    st.info(
        "※ 過去10年バックテストでは「翌日寄付きで無条件に機械買い＋固定損切り/利確」の平均期待値はマイナス傾向（保守判定）でした。"
        "この一覧は**寄付き後5〜15分の値動きや押し目・高値抜けを確認する監視リスト**としてご活用ください。"
    )

    c1, c2, c3, c4 = st.columns(4)
    min_val_oku = c1.number_input("最低売買代金 (億円)", min_value=0.5, max_value=100.0, value=3.0, step=0.5)
    min_strat_cnt = c2.selectbox("最低ヒット戦略数", [1, 2, 3], index=0, help="重複数が多い順に上位表示されます")
    sl_pct = c3.number_input("損切り目安 (%)", min_value=0.5, max_value=10.0, value=2.0, step=0.5)
    tp_pct = c4.number_input("利確目安 (%)", min_value=1.0, max_value=20.0, value=4.0, step=0.5)

    # 日中向けを優先しつつ、必要に応じて全戦略も選べるようにする
    all_strats = ["出来高急増", "踏み上げ期待", "しこり玉解消", "4K企業候補", "閑散底打ち"]
    target_strats = st.multiselect(
        "対象とする戦略（複数選択可）",
        options=all_strats,
        default=["出来高急増", "踏み上げ期待", "しこり玉解消"],
        help="値幅と注目度が出やすい短期・需給系戦略を初期選択しています。",
    )
    if not target_strats:
        st.warning("対象戦略を1つ以上選択してください。")
        return

    with st.spinner("日中トレード候補を集計中..."):
        sig_date, sig_rows = get_today_signals(supabase)
        if not sig_rows:
            st.info("シグナル履歴がありません。record_and_evaluate_signals.py を実行してください。")
            return

        df_sig = pd.DataFrame(sig_rows)
        df_sig = df_sig[df_sig["strategy_name"].isin(target_strats)].copy()
        if df_sig.empty:
            st.info("選択した戦略に該当するシグナルがありませんでした。")
            return

        grp = (
            df_sig.groupby("ticker_symbol")
            .agg(
                strategy_count=("strategy_name", "nunique"),
                strategies=("strategy_name", lambda s: " / ".join(sorted(set(s)))),
            )
            .reset_index()
        )
        df_cand = grp[grp["strategy_count"] >= min_strat_cnt].copy()
        if df_cand.empty:
            st.info(f"ヒット戦略数 {min_strat_cnt} 以上の候補は見つかりませんでした。条件を緩めてお試しください。")
            return

        # 安全フィルタを適用（上場廃止ウォッチ・増担保規制・決算7日以内）
        df_cand = _apply_earnings_exclusion(supabase, df_cand, exclude_earnings, exclude_delisting, exclude_extra_margin)
        if df_cand.empty:
            st.info("安全フィルタ適用後に残る候補がありませんでした。")
            return

        cand_tickers = df_cand["ticker_symbol"].tolist()
        dates = get_latest_trade_dates(supabase, n=5)
        if not dates:
            st.info("株価データが見つかりませんでした。")
            return

        latest_date = dates[0]
        oldest_date = dates[-1]
        # 直近5営業日の日足を取得して売買代金と平均日中レンジ(%)を算出
        p_rows = []
        for i in range(0, len(cand_tickers), 150):
            chunk = cand_tickers[i : i + 150]
            res = (
                supabase.table("daily_stock_prices")
                .select("ticker_symbol, trade_date, open_price, high_price, low_price, close_price, volume")
                .in_("ticker_symbol", chunk)
                .gte("trade_date", oldest_date)
                .lte("trade_date", latest_date)
                .execute()
            )
            if res.data:
                p_rows.extend(res.data)

        if not p_rows:
            st.info("対象銘柄の直近株価データが見つかりませんでした。")
            return

        df_p = pd.DataFrame(p_rows)
        for col in ["open_price", "high_price", "low_price", "close_price", "volume"]:
            df_p[col] = pd.to_numeric(df_p[col], errors="coerce")

        # 銘柄ごとの直近5営業日平均レンジ(%)を計算
        df_p["intraday_range_pct"] = (
            (df_p["high_price"] - df_p["low_price"]) / df_p["close_price"].replace(0, pd.NA) * 100.0
        )
        df_range = (
            df_p.groupby("ticker_symbol")["intraday_range_pct"]
            .mean()
            .reset_index()
            .rename(columns={"intraday_range_pct": "avg_range_5d"})
        )
        df_latest = df_p[df_p["trade_date"] == latest_date][["ticker_symbol", "close_price", "volume"]].copy()
        df_latest["val_oku"] = (df_latest["close_price"] * df_latest["volume"]) / 100_000_000.0

        comps = fetch_in_chunks(
            supabase,
            "companies",
            "ticker_symbol, company_name, sector_33, next_earnings_date",
            "ticker_symbol",
            cand_tickers,
        )
        df_m = pd.merge(df_cand, df_latest, on="ticker_symbol", how="inner")
        df_m = pd.merge(df_m, df_range, on="ticker_symbol", how="left")
        df_m = pd.merge(df_m, pd.DataFrame(comps), on="ticker_symbol", how="left")

        # 流動性フィルタ（売買代金）を適用
        df_m = df_m[df_m["val_oku"].fillna(0) >= min_val_oku].copy()
        if df_m.empty:
            st.info(f"売買代金 {min_val_oku:.1f}億円 以上の候補は見つかりませんでした。")
            return

        # 損切り・利確の参考価格（終値基準）を算出
        df_m["sl_price"] = (df_m["close_price"] * (1.0 - sl_pct / 100.0)).round(1)
        df_m["tp_price"] = (df_m["close_price"] * (1.0 + tp_pct / 100.0)).round(1)
        df_m = df_m.sort_values(
            ["strategy_count", "avg_range_5d", "val_oku"],
            ascending=[False, False, False],
            na_position="last",
        )

        df_disp = pd.DataFrame(
            {
                "コード": df_m["ticker_symbol"],
                "銘柄名": df_m["company_name"].fillna("-"),
                "業種": df_m["sector_33"].fillna("-"),
                "終値(円)": df_m["close_price"].round(1),
                "売買代金(億円)": df_m["val_oku"].round(1),
                "5日平均値幅(%)": df_m["avg_range_5d"].round(2),
                "重複数": df_m["strategy_count"],
                "ヒット戦略": df_m["strategies"],
                f"損切り目安(-{sl_pct:g}%)": df_m["sl_price"],
                f"利確目安(+{tp_pct:g}%)": df_m["tp_price"],
                "次回決算日": df_m["next_earnings_date"].fillna("-"),
            }
        )
        _show_result_table(
            supabase,
            df_disp,
            f"intraday_candidates_{sig_date}.csv",
            f"日中監視候補: **{len(df_disp)}銘柄** (シグナル基準日: {sig_date} / 株価基準日: {latest_date})",
            "intraday_candidates",
        )


def render_screener_tab(supabase: Client):
    """戦略スクリーナータブを描画する"""
    menu_col, content_col = st.columns([1.05, 3.95])
    with menu_col:
        st.markdown("**🛠️ 詳細スクリーナー**")
        analysis_mode = st.radio(
            "条件を選択",
            [
                "☀️ 日中トレード候補",
                "🔥 コンフルエンス (複数重複)",
                "💎 4K企業 (高成長×高収益)",
                "🛡️ 割安高配当 (バリュー)",
                "🎁 株主優待スクリーナー",
                "📈 踏み上げ期待 (好取組)",
                "📉 しこり玉解消 (買い残減少)",
                "🚨 売禁・増担保規制",
                "⚠️ 上場廃止ウォッチ",
                "📊 出来高急増 (ブレイクアウト)",
                "💤 閑散からの底打ち (初動)",
                "📅 1週間以内に決算発表",
                "💰 5万円以下で買える",
            ],
            label_visibility="collapsed",
        )
        st.markdown("---")
        exclude_delisting = st.checkbox("🛡️ 上場廃止ウォッチを除外", value=True, help="監理・整理・改善期間該当銘柄を自動で除外します")
        exclude_extra_margin = st.checkbox("🚧 増担保規制を除外", value=False, help="JPX増担保規制中の銘柄を除外します（売禁は踏み上げ材料になり得るため対象外）")
        exclude_earnings = st.checkbox("📅 決算7日以内を除外", value=False, help="決算跨ぎの急変動リスクを避けます")

    with content_col:
        if analysis_mode == "☀️ 日中トレード候補":
            _render_intraday_candidates(
                supabase,
                exclude_earnings=exclude_earnings,
                exclude_delisting=exclude_delisting,
                exclude_extra_margin=exclude_extra_margin,
            )

        elif analysis_mode == "🔥 コンフルエンス (複数重複)":
            st.subheader("🔥 コンフルエンス（複数シグナル重複）")
            st.write("最新営業日に2つ以上の戦略で同時にヒットした銘柄を抽出します。複数の優位性が重なる局面を捉えます。")
            sig_date, sig_rows = get_today_signals(supabase)
            if not sig_rows:
                st.info("シグナル履歴がありません。record_and_evaluate_signals.py を実行してください。")
                return
            df_sig = pd.DataFrame(sig_rows)
            grp = (
                df_sig.groupby("ticker_symbol")
                .agg(
                    strategy_count=("strategy_name", "nunique"),
                    strategies=("strategy_name", lambda s: " / ".join(sorted(set(s)))),
                    entry_price=("entry_price", "first"),
                )
                .reset_index()
            )
            df_conf = grp[grp["strategy_count"] >= 2].copy()
            df_conf = _apply_earnings_exclusion(supabase, df_conf, exclude_earnings, exclude_delisting, exclude_extra_margin)
            if df_conf.empty:
                st.info("条件に該当するコンフルエンス銘柄はありませんでした。")
                return
            comps = fetch_in_chunks(
                supabase,
                "companies",
                "ticker_symbol, company_name, sector_33, next_earnings_date",
                "ticker_symbol",
                df_conf["ticker_symbol"].tolist(),
            )
            df_m = pd.merge(df_conf, pd.DataFrame(comps), on="ticker_symbol", how="left")
            df_m = df_m.sort_values(["strategy_count", "ticker_symbol"], ascending=[False, True])
            df_disp = df_m[["ticker_symbol", "company_name", "sector_33", "strategy_count", "strategies", "entry_price", "next_earnings_date"]]
            df_disp.columns = ["コード", "銘柄名", "業種", "重複数", "該当戦略", "終値 (円)", "次回決算日"]
            _show_result_table(supabase, df_disp, f"confluence_{sig_date}.csv", f"該当銘柄: **{len(df_disp)}銘柄** (基準日: {sig_date})", "confluence")

        elif analysis_mode == "💎 4K企業 (高成長×高収益)":
            st.subheader("💎 4K企業（高成長×高収益・中小型）")
            st.write("売上成長率・営業利益率・時価総額の基準から、業績の強い中小型成長候補を発掘します。")
            c1, c2, c3, c4 = st.columns(4)
            min_growth = c1.slider("最低売上成長率 (%)", -10, 50, 10, 5)
            min_opm = c2.slider("最低営業利益率 (%)", 0, 40, 10, 2)
            max_cap_oku = c3.slider("最大時価総額 (億円)", 100, 10000, 3000, 100)
            min_roe = c4.slider("最低ROE (%)", 0, 30, 8, 2)

            with st.spinner("財務データを抽出中..."):
                try:
                    fund_rows = fetch_all_rows(supabase, "company_fundamentals", "*")
                except Exception:
                    st.warning("company_fundamentals テーブルがまだ利用できません。")
                    return
                if not fund_rows:
                    st.info("財務データがまだ登録されていません（fetch_fundamentals.py を実行してください）。")
                    return
                df_f = pd.DataFrame(fund_rows)
                max_cap_yen = max_cap_oku * 100_000_000
                df_hit = df_f[
                    (df_f["revenue_growth"].notna())
                    & (df_f["operating_margin"].notna())
                    & (df_f["market_cap"].notna())
                    & (df_f["revenue_growth"] >= min_growth)
                    & (df_f["operating_margin"] >= min_opm)
                    & (df_f["market_cap"] <= max_cap_yen)
                ].copy()
                if min_roe > 0:
                    df_hit = df_hit[(df_hit["roe"].notna()) & (df_hit["roe"] >= min_roe)]
                df_hit = _apply_earnings_exclusion(supabase, df_hit, exclude_earnings, exclude_delisting, exclude_extra_margin)
                if df_hit.empty:
                    st.info("条件に一致する銘柄は見つかりませんでした。")
                    return
                comps = fetch_in_chunks(
                    supabase,
                    "companies",
                    "ticker_symbol, company_name, sector_33, next_earnings_date",
                    "ticker_symbol",
                    df_hit["ticker_symbol"].tolist(),
                )
                df_m = pd.merge(df_hit, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = df_m.sort_values(["revenue_growth", "operating_margin"], ascending=[False, False])
                df_disp = pd.DataFrame(
                    {
                        "コード": df_m["ticker_symbol"],
                        "銘柄名": df_m["company_name"],
                        "業種": df_m["sector_33"],
                        "時価総額": df_m["market_cap"].apply(format_market_cap),
                        "売上成長(%)": df_m["revenue_growth"].round(1),
                        "営業利益率(%)": df_m["operating_margin"].round(1),
                        "ROE(%)": df_m["roe"].round(1),
                        "PER": df_m["trailing_pe"].round(1),
                        "PBR": df_m["pbr"].round(2),
                        "次回決算日": df_m["next_earnings_date"].fillna("-"),
                    }
                )
                _show_result_table(supabase, df_disp, "4k_growth_stocks.csv", f"該当銘柄: **{len(df_disp)}銘柄** (全登録 {len(df_f):,} 社中)", "4k_growth")

        elif analysis_mode == "🛡️ 割安高配当 (バリュー)":
            st.subheader("🛡️ 割安高配当（バリューインカム）")
            st.write("配当利回り・PBR・PERの基準で、下値が堅くインカムを狙いやすい銘柄を抽出します。")
            c1, c2, c3 = st.columns(3)
            min_div = c1.slider("最低配当利回り (%)", 1.0, 8.0, 3.5, 0.5)
            max_pbr = c2.slider("最大PBR (倍)", 0.5, 5.0, 1.5, 0.1)
            max_pe = c3.slider("最大PER (倍)", 5, 40, 15, 1)

            with st.spinner("割安高配当銘柄を抽出中..."):
                try:
                    fund_rows = fetch_all_rows(supabase, "company_fundamentals", "*")
                except Exception:
                    st.warning("company_fundamentals テーブルがまだ利用できません。")
                    return
                if not fund_rows:
                    st.info("財務データがまだ登録されていません（fetch_fundamentals.py を実行してください）。")
                    return
                df_f = pd.DataFrame(fund_rows)
                df_hit = df_f[
                    (df_f["dividend_yield"].notna())
                    & (df_f["pbr"].notna())
                    & (df_f["trailing_pe"].notna())
                    & (df_f["dividend_yield"] >= min_div)
                    & (df_f["pbr"] > 0)
                    & (df_f["pbr"] <= max_pbr)
                    & (df_f["trailing_pe"] > 0)
                    & (df_f["trailing_pe"] <= max_pe)
                ].copy()
                df_hit = _apply_earnings_exclusion(supabase, df_hit, exclude_earnings, exclude_delisting, exclude_extra_margin)
                if df_hit.empty:
                    st.info("条件に一致する銘柄は見つかりませんでした。")
                    return
                comps = fetch_in_chunks(
                    supabase,
                    "companies",
                    "ticker_symbol, company_name, sector_33, next_earnings_date",
                    "ticker_symbol",
                    df_hit["ticker_symbol"].tolist(),
                )
                df_m = pd.merge(df_hit, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = df_m.sort_values("dividend_yield", ascending=False)
                df_disp = pd.DataFrame(
                    {
                        "コード": df_m["ticker_symbol"],
                        "銘柄名": df_m["company_name"],
                        "業種": df_m["sector_33"],
                        "配当利回り(%)": df_m["dividend_yield"].round(2),
                        "PER": df_m["trailing_pe"].round(1),
                        "PBR": df_m["pbr"].round(2),
                        "ROE(%)": df_m["roe"].round(1),
                        "時価総額": df_m["market_cap"].apply(format_market_cap),
                        "次回決算日": df_m["next_earnings_date"].fillna("-"),
                    }
                )
                _show_result_table(supabase, df_disp, "value_high_dividend.csv", f"該当銘柄: **{len(df_disp)}銘柄** (全登録 {len(df_f):,} 社中)", "value_div")

        elif analysis_mode == "🎁 株主優待スクリーナー":
            st.subheader("🎁 株主優待スクリーナー")
            st.write("権利確定月を選んで、優待銘柄を検索します。")
            target_month = st.selectbox("権利確定月を選択", list(range(1, 13)), index=datetime.date.today().month - 1)
            if st.button("優待銘柄を検索"):
                with st.spinner("検索中..."):
                    ben_res = supabase.table("shareholder_benefits").select("*").eq("record_month", target_month).eq("is_active", True).execute()
                    if not ben_res.data:
                        st.info(f"{target_month}月に権利確定する優待銘柄は見つかりませんでした。")
                        return
                    df_ben = pd.DataFrame(ben_res.data)
                    tickers = df_ben["ticker_symbol"].tolist()
                    comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name", "ticker_symbol", tickers)
                    dates = get_latest_trade_dates(supabase, n=1)
                    df_prices = pd.DataFrame(columns=["ticker_symbol", "close_price"])
                    if dates:
                        prices = fetch_in_chunks(
                            supabase,
                            "daily_stock_prices",
                            "ticker_symbol, close_price",
                            "ticker_symbol",
                            tickers,
                            eq_filters={"trade_date": dates[0]},
                        )
                        if prices:
                            df_prices = pd.DataFrame(prices)
                    df_m = pd.merge(df_ben, pd.DataFrame(comps), on="ticker_symbol", how="left")
                    df_m = pd.merge(df_m, df_prices, on="ticker_symbol", how="left")
                    df_m = _apply_earnings_exclusion(supabase, df_m, exclude_earnings, exclude_delisting, exclude_extra_margin)
                    df_disp = df_m[["ticker_symbol", "company_name", "min_shares", "close_price", "benefit_summary"]]
                    df_disp.columns = ["コード", "銘柄名", "最低株数", "終値 (円)", "優待内容"]
                    st.session_state["cached_benefits"] = {
                        "month": target_month,
                        "df": df_disp,
                        "msg": f"{target_month}月権利確定の優待銘柄: **{len(df_disp)}銘柄**",
                    }
            cached_ben = st.session_state.get("cached_benefits")
            if cached_ben and cached_ben.get("month") == target_month:
                _show_result_table(supabase, cached_ben["df"], f"benefits_{target_month}m.csv", cached_ben["msg"], f"benefits_{target_month}")

        elif analysis_mode == "📈 踏み上げ期待 (好取組)":
            st.subheader("📈 踏み上げ（ショートスクイズ）狙い")
            st.write("信用倍率1.0倍未満（売残 > 買残）で、売残高が50,000株以上の銘柄（直近優待銘柄は除外）。")
            with st.spinner("データ取得中..."):
                latest_report_date = get_latest_margin_date(supabase)
                if not latest_report_date:
                    st.info("信用残高データがありません。")
                    return
                margin_res = (
                    supabase.table("margin_balances")
                    .select("*")
                    .eq("report_date", latest_report_date)
                    .lt("margin_ratio", 1.0)
                    .gte("margin_sell_volume", 50000)
                    .execute()
                )
                if not margin_res.data:
                    st.info("条件に一致する銘柄は見つかりませんでした。")
                    return
                df_margin = pd.DataFrame(margin_res.data)
                tickers = df_margin["ticker_symbol"].tolist()
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name, sector_33", "ticker_symbol", tickers)
                dates = get_latest_trade_dates(supabase, n=1)
                df_prices = pd.DataFrame(columns=["ticker_symbol", "close_price"])
                if dates:
                    prices = fetch_in_chunks(
                        supabase,
                        "daily_stock_prices",
                        "ticker_symbol, close_price",
                        "ticker_symbol",
                        tickers,
                        eq_filters={"trade_date": dates[0]},
                    )
                    if prices:
                        df_prices = pd.DataFrame(prices)
                today = datetime.date.today()
                ben_res = supabase.table("shareholder_benefits").select("ticker_symbol").in_("record_month", [today.month, (today.month % 12) + 1]).execute()
                ben_tickers = {d["ticker_symbol"] for d in (ben_res.data or [])}
                df_m = pd.merge(df_margin, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = pd.merge(df_m, df_prices, on="ticker_symbol", how="left")
                df_m = df_m[~df_m["ticker_symbol"].isin(ben_tickers)].copy()
                df_m = _apply_earnings_exclusion(supabase, df_m, exclude_earnings, exclude_delisting, exclude_extra_margin)
                df_m = df_m.sort_values("margin_ratio", ascending=True)
                df_disp = df_m[["ticker_symbol", "company_name", "sector_33", "margin_ratio", "margin_sell_volume", "margin_buy_volume", "close_price"]]
                df_disp.columns = ["コード", "銘柄名", "業種", "信用倍率", "売残", "買残", "終値 (円)"]
                _show_result_table(supabase, df_disp, f"short_squeeze_{latest_report_date}.csv", f"該当銘柄: **{len(df_disp)}銘柄** (信用基準日: {latest_report_date})", "short_squeeze")

        elif analysis_mode == "📉 しこり玉解消 (買い残減少)":
            st.subheader("📉 しこり玉解消（アク抜け）狙い")
            st.write("信用買い残の前週比が大幅マイナス（-50,000株以下）の銘柄。")
            with st.spinner("データ取得中..."):
                latest_report_date = get_latest_margin_date(supabase)
                if not latest_report_date:
                    st.info("信用残高データがありません。")
                    return
                margin_res = (
                    supabase.table("margin_balances")
                    .select("*")
                    .eq("report_date", latest_report_date)
                    .lte("margin_buy_volume_change", -50000)
                    .execute()
                )
                if not margin_res.data:
                    st.info("データがありません。")
                    return
                df_margin = pd.DataFrame(margin_res.data)
                tickers = df_margin["ticker_symbol"].tolist()
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name, sector_33", "ticker_symbol", tickers)
                dates = get_latest_trade_dates(supabase, n=1)
                df_prices = pd.DataFrame(columns=["ticker_symbol", "close_price"])
                if dates:
                    prices = fetch_in_chunks(
                        supabase,
                        "daily_stock_prices",
                        "ticker_symbol, close_price",
                        "ticker_symbol",
                        tickers,
                        eq_filters={"trade_date": dates[0]},
                    )
                    if prices:
                        df_prices = pd.DataFrame(prices)
                df_m = pd.merge(df_margin, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = pd.merge(df_m, df_prices, on="ticker_symbol", how="left")
                df_m = _apply_earnings_exclusion(supabase, df_m, exclude_earnings, exclude_delisting, exclude_extra_margin)
                df_m = df_m.sort_values("margin_buy_volume_change", ascending=True)
                df_disp = df_m[["ticker_symbol", "company_name", "sector_33", "margin_buy_volume", "margin_buy_volume_change", "margin_ratio", "close_price"]]
                df_disp.columns = ["コード", "銘柄名", "業種", "買残", "前週比 (株)", "信用倍率", "終値 (円)"]
                _show_result_table(supabase, df_disp, f"margin_clear_{latest_report_date}.csv", f"該当銘柄: **{len(df_disp)}銘柄** (信用基準日: {latest_report_date})", "margin_clear")

        elif analysis_mode == "🚨 売禁・増担保規制":
            st.subheader("🚨 売禁・貸株注意喚起・増担保規制モニター")
            st.write("日証金（JSF）・JPXが公表している規制実施中（`ACTIVE`）の銘柄一覧です。")
            with st.spinner("規制情報を取得中..."):
                try:
                    reg_rows = fetch_all_rows(supabase, "margin_regulations", "*", eq_filters={"status": "ACTIVE"})
                except Exception:
                    st.warning("margin_regulations テーブルがまだ作成されていません（002 SQLを実行してください）。")
                    return
                if not reg_rows:
                    st.info("現在、実施中の規制データはありません（fetch_regulations_and_delisting.py を実行してください）。")
                    return
                df_r = pd.DataFrame(reg_rows)
                type_opts = ["すべて"] + sorted(df_r["regulation_type"].dropna().unique().tolist())
                sel_type = st.selectbox("規制種別で絞り込み", type_opts)
                if sel_type != "すべて":
                    df_r = df_r[df_r["regulation_type"] == sel_type]
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name, sector_33", "ticker_symbol", df_r["ticker_symbol"].tolist())
                df_m = pd.merge(df_r, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = df_m.sort_values("regulation_date", ascending=False)
                df_disp = pd.DataFrame({
                    "コード": df_m["ticker_symbol"],
                    "銘柄名": df_m["company_name"].fillna("-"),
                    "業種": df_m["sector_33"].fillna("-"),
                    "規制種別": df_m["regulation_type"],
                    "保証金率(%)": df_m["margin_rate"].apply(lambda x: f"{x:.0f}%" if pd.notna(x) else "-"),
                    "出典": df_m["source"],
                    "実施/通知日": df_m["regulation_date"],
                    "備考": df_m["note"].fillna("-"),
                })
                _show_result_table(supabase, df_disp, "margin_regulations.csv", f"規制実施中: **{len(df_disp)}件**", "margin_regs")

        elif analysis_mode == "⚠️ 上場廃止ウォッチ":
            st.subheader("⚠️ 上場廃止ウォッチ（監理・整理・改善期間）")
            st.write("JPX公表の監理銘柄・整理銘柄・上場維持基準の改善期間該当銘柄です。中長期投資の地雷回避に活用できます。")
            with st.spinner("ウォッチ一覧を取得中..."):
                try:
                    dl_rows = fetch_all_rows(supabase, "delisting_watches", "*", eq_filters={"status": "ACTIVE"})
                except Exception:
                    st.warning("delisting_watches テーブルがまだ作成されていません（002 SQLを実行してください）。")
                    return
                if not dl_rows:
                    st.info("現在、該当データはありません（fetch_regulations_and_delisting.py を実行してください）。")
                    return
                df_d = pd.DataFrame(dl_rows)
                type_opts = ["すべて"] + sorted(df_d["watch_type"].dropna().unique().tolist())
                sel_type = st.selectbox("区分で絞り込み", type_opts)
                if sel_type != "すべて":
                    df_d = df_d[df_d["watch_type"] == sel_type]
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name, sector_33", "ticker_symbol", df_d["ticker_symbol"].tolist())
                df_m = pd.merge(df_d, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = df_m.sort_values(["watch_type", "designated_date"], ascending=[True, False])
                df_disp = pd.DataFrame({
                    "コード": df_m["ticker_symbol"],
                    "銘柄名": df_m["company_name"].fillna("-"),
                    "業種": df_m["sector_33"].fillna("-"),
                    "区分": df_m["watch_type"],
                    "市場": df_m["market"].fillna("-"),
                    "指定/公表日": df_m["designated_date"].fillna("-"),
                    "備考": df_m["note"].fillna("-"),
                })
                _show_result_table(supabase, df_disp, "delisting_watches.csv", f"ウォッチ対象: **{len(df_disp)}件**", "delisting_watches")

        elif analysis_mode in ("📊 出来高急増 (ブレイクアウト)", "💤 閑散からの底打ち (初動)"):
            is_surge = analysis_mode == "📊 出来高急増 (ブレイクアウト)"
            if is_surge:
                st.subheader("📊 出来高急増（ブレイクアウト）")
                st.write("前営業日比で出来高が3倍以上に急増した銘柄（前日出来高1万株以上）。")
            else:
                st.subheader("💤 閑散からの底打ち（初動狙い）")
                st.write("前営業日出来高が1万株未満から当日5万株以上へ急増し、かつ前日比プラスの銘柄。")
            with st.spinner("全銘柄の直近株価データを解析中..."):
                dates = get_latest_trade_dates(supabase, n=2)
                if len(dates) < 2:
                    st.warning("直近2営業日分のデータが不足しています。")
                    return
                l_date, p_date = dates[0], dates[1]
                latest_rows = fetch_all_rows(supabase, "daily_stock_prices", "ticker_symbol, close_price, volume, price_change", eq_filters={"trade_date": l_date})
                prev_rows = fetch_all_rows(supabase, "daily_stock_prices", "ticker_symbol, volume", eq_filters={"trade_date": p_date})
                df_m = pd.merge(
                    pd.DataFrame(latest_rows),
                    pd.DataFrame(prev_rows).rename(columns={"volume": "prev_volume"}),
                    on="ticker_symbol",
                    how="inner",
                )
                if is_surge:
                    df_f = df_m[(df_m["prev_volume"] >= 10000) & (df_m["volume"] >= df_m["prev_volume"] * 3)].copy()
                    df_f["倍率"] = (df_f["volume"] / df_f["prev_volume"]).round(2)
                    df_f = df_f.sort_values("倍率", ascending=False)
                else:
                    df_f = df_m[(df_m["prev_volume"] < 10000) & (df_m["volume"] >= 50000) & (df_m["price_change"] > 0)].copy()
                    df_f = df_f.sort_values("volume", ascending=False)
                df_f = _apply_earnings_exclusion(supabase, df_f, exclude_earnings, exclude_delisting, exclude_extra_margin)
                if df_f.empty:
                    st.info("該当銘柄はありませんでした。")
                    return
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name, sector_33", "ticker_symbol", df_f["ticker_symbol"].tolist())
                df_d = pd.merge(df_f, pd.DataFrame(comps), on="ticker_symbol", how="left")
                if is_surge:
                    df_disp = df_d[["ticker_symbol", "company_name", "sector_33", "close_price", "price_change", "prev_volume", "volume", "倍率"]]
                    df_disp.columns = ["コード", "銘柄名", "業種", "終値 (円)", "前日比", "前日出来高", "本日出来高", "出来高倍率"]
                else:
                    df_disp = df_d[["ticker_symbol", "company_name", "sector_33", "close_price", "price_change", "prev_volume", "volume"]]
                    df_disp.columns = ["コード", "銘柄名", "業種", "終値 (円)", "前日比", "前日出来高", "本日出来高"]
                _show_result_table(supabase, df_disp, f"volume_screen_{l_date}.csv", f"該当銘柄: **{len(df_disp)}銘柄** (対象日: {l_date} vs {p_date})", "volume_surge" if is_surge else "volume_wake")

        elif analysis_mode == "📅 1週間以内に決算発表":
            st.subheader("📅 1週間以内に決算発表")
            with st.spinner("データ取得中..."):
                today = datetime.date.today()
                next_week = today + datetime.timedelta(days=7)
                comp_res = (
                    supabase.table("companies")
                    .select("ticker_symbol, company_name, sector_33, next_earnings_date")
                    .gte("next_earnings_date", today.isoformat())
                    .lte("next_earnings_date", next_week.isoformat())
                    .order("next_earnings_date", desc=False)
                    .execute()
                )
                if not comp_res.data:
                    st.info("1週間以内に決算発表が予定されている銘柄は見つかりませんでした。")
                    return
                df_comps = pd.DataFrame(comp_res.data)
                dates = get_latest_trade_dates(supabase, n=1)
                df_prices = pd.DataFrame(columns=["ticker_symbol", "close_price", "price_change"])
                if dates:
                    prices = fetch_in_chunks(
                        supabase,
                        "daily_stock_prices",
                        "ticker_symbol, close_price, price_change",
                        "ticker_symbol",
                        df_comps["ticker_symbol"].tolist(),
                        eq_filters={"trade_date": dates[0]},
                    )
                    if prices:
                        df_prices = pd.DataFrame(prices)
                df_m = pd.merge(df_comps, df_prices, on="ticker_symbol", how="left")
                df_disp = df_m[["ticker_symbol", "company_name", "sector_33", "next_earnings_date", "close_price", "price_change"]]
                df_disp.columns = ["コード", "銘柄名", "業種", "次回決算日", "終値 (円)", "前日比 (円)"]
                _show_result_table(supabase, df_disp, "upcoming_earnings_7d.csv", f"該当銘柄: **{len(df_disp)}銘柄**", "earnings_7d")

        elif analysis_mode == "💰 5万円以下で買える":
            st.subheader("💰 5万円以下で買える少額投資")
            with st.spinner("データ取得中..."):
                dates = get_latest_trade_dates(supabase, n=1)
                if not dates:
                    st.warning("データ不足")
                    return
                l_date = dates[0]
                price_res = (
                    supabase.table("daily_stock_prices")
                    .select("ticker_symbol, close_price, price_change, volume")
                    .eq("trade_date", l_date)
                    .lte("close_price", 500)
                    .gte("volume", 50000)
                    .order("volume", desc=True)
                    .limit(100)
                    .execute()
                )
                if not price_res.data:
                    st.info("該当銘柄なし")
                    return
                df_p = pd.DataFrame(price_res.data)
                comps = fetch_in_chunks(
                    supabase,
                    "companies",
                    "ticker_symbol, company_name, sector_33, dividend_yield",
                    "ticker_symbol",
                    df_p["ticker_symbol"].tolist(),
                )
                df_m = pd.merge(df_p, pd.DataFrame(comps), on="ticker_symbol", how="left")
                df_m = _apply_earnings_exclusion(supabase, df_m, exclude_earnings, exclude_delisting, exclude_extra_margin)
                df_disp = df_m[["ticker_symbol", "company_name", "sector_33", "close_price", "price_change", "volume", "dividend_yield"]]
                df_disp.columns = ["コード", "銘柄名", "業種", "終値 (円)", "前日比", "出来高", "配当利回り(%)"]
                _show_result_table(supabase, df_disp, f"under_50k_{l_date}.csv", f"該当銘柄: **{len(df_disp)}銘柄** (※出来高5万株以上 / {l_date})", "under_50k")
