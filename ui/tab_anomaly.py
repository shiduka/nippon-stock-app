import datetime
import pandas as pd
import streamlit as st
from supabase import Client
from ui.db import fetch_all_rows, fetch_in_chunks


def render_anomaly_tab(supabase: Client):
    """アノマリー・成績検証タブを描画する"""
    menu_col, content_col = st.columns([1.05, 3.95])
    with menu_col:
        st.markdown("**🔮 分析メニュー**")
        mode = st.radio(
            "統計データを選択",
            [
                "📊 シグナル成績表 (検証)",
                "🎯 優待権利月アノマリー",
                "📅 決算発表アノマリー",
            ],
            label_visibility="collapsed",
        )

    with content_col:
        if mode == "📊 シグナル成績表 (検証)":
            st.subheader("📊 シグナル成績表（フォワードテスト自動集計）")
            st.write("毎日記録した各戦略シグナルの **5営業日後・20営業日後・60営業日後** の勝率と平均リターンを自動集計します。")
            with st.spinner("シグナル履歴を集計中..."):
                try:
                    rows = fetch_all_rows(supabase, "signal_history", "*")
                except Exception:
                    st.warning("signal_history テーブルがまだ利用できません。")
                    return
                if not rows:
                    st.info("まだシグナル履歴がありません。record_and_evaluate_signals.py を実行してください。")
                    return

                df = pd.DataFrame(rows)
                summary_rows = []
                for strategy, grp in df.groupby("strategy_name"):
                    rec = {"戦略名": strategy, "記録総数": len(grp)}
                    for h in (5, 20, 60):
                        valid = grp[f"return_{h}d"].dropna()
                        if len(valid) > 0:
                            rec[f"{h}日勝率"] = f"{(valid > 0).mean() * 100:.1f}% (n={len(valid)})"
                            rec[f"{h}日平均"] = f"{valid.mean():+.2f}%"
                        else:
                            rec[f"{h}日勝率"] = "検証待ち"
                            rec[f"{h}日平均"] = "-"
                    summary_rows.append(rec)

                st.dataframe(pd.DataFrame(summary_rows), hide_index=True, use_container_width=True)

                st.markdown("---")
                st.markdown("#### 🕒 最新の記録シグナル（上位100件）")
                strategies = ["すべて"] + sorted(df["strategy_name"].unique().tolist())
                sel_strat = st.selectbox("戦略で絞り込み", strategies)
                df_view = df.copy()
                if sel_strat != "すべて":
                    df_view = df_view[df_view["strategy_name"] == sel_strat]
                df_view = df_view.sort_values(["signal_date", "strategy_name"], ascending=[False, True]).head(100)
                comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name", "ticker_symbol", df_view["ticker_symbol"].tolist())
                comp_map = {c["ticker_symbol"]: c["company_name"] for c in comps}
                df_disp = pd.DataFrame(
                    {
                        "記録日": df_view["signal_date"],
                        "戦略": df_view["strategy_name"],
                        "コード": df_view["ticker_symbol"],
                        "銘柄名": df_view["ticker_symbol"].map(comp_map).fillna("-"),
                        "記録時終値": df_view["entry_price"].apply(lambda x: f"{x:,.1f}" if pd.notna(x) else "-"),
                        "5日後(%)": df_view["return_5d"].apply(lambda x: f"{x:+.2f}%" if pd.notna(x) else "-"),
                        "20日後(%)": df_view["return_20d"].apply(lambda x: f"{x:+.2f}%" if pd.notna(x) else "-"),
                        "60日後(%)": df_view["return_60d"].apply(lambda x: f"{x:+.2f}%" if pd.notna(x) else "-"),
                    }
                )
                st.dataframe(df_disp, hide_index=True, use_container_width=True)

        elif mode == "🎯 優待権利月アノマリー":
            st.subheader("🎯 優待権利月の株価上昇アノマリー")
            st.write("過去10年間の株価データから、権利確定月に向けて株価が上がりやすい銘柄をランキング表示します。")
            col1, col2 = st.columns(2)
            sort_by = col1.selectbox("ランキングの基準", ["平均リターンが高い順", "勝率が高い順"])
            buy_offset = col2.selectbox("仕込みタイミング", ["3ヶ月前 (標準)", "1ヶ月前", "2ヶ月前", "4ヶ月前", "5ヶ月前", "6ヶ月前"])
            offset_map = {"1ヶ月前": 1, "2ヶ月前": 2, "3ヶ月前": 3, "4ヶ月前": 4, "5ヶ月前": 5, "6ヶ月前": 6, "3ヶ月前 (標準)": 3}
            offset_val = offset_map[buy_offset]

            if st.button("ランキングを表示"):
                with st.spinner("アノマリーデータを取得中..."):
                    order_col = f"avg_return_{offset_val}m" if sort_by == "平均リターンが高い順" else f"win_rate_{offset_val}m"
                    anom_res = (
                        supabase.table("anomaly_analysis_results")
                        .select(f"ticker_symbol, analyzed_years, win_rate_{offset_val}m, avg_return_{offset_val}m")
                        .order(order_col, desc=True)
                        .limit(100)
                        .execute()
                    )
                    if not anom_res.data:
                        st.warning("アノマリーデータがありません。")
                        return
                    tickers = [d["ticker_symbol"] for d in anom_res.data]
                    comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name", "ticker_symbol", tickers)
                    bens = fetch_in_chunks(supabase, "shareholder_benefits", "ticker_symbol, record_month", "ticker_symbol", tickers)
                    df_m = pd.merge(pd.DataFrame(anom_res.data), pd.DataFrame(comps), on="ticker_symbol", how="left")
                    df_m = pd.merge(df_m, pd.DataFrame(bens), on="ticker_symbol", how="left")
                    df_disp = df_m[["ticker_symbol", "company_name", "record_month", "analyzed_years", f"win_rate_{offset_val}m", f"avg_return_{offset_val}m"]]
                    df_disp.columns = ["コード", "銘柄名", "権利月", "データ年数", "勝率", "平均リターン"]
                    df_disp["勝率"] = df_disp["勝率"].apply(lambda x: f"{x*100:.1f} %" if pd.notna(x) else "-")
                    df_disp["平均リターン"] = df_disp["平均リターン"].apply(lambda x: f"{x*100:+.2f} %" if pd.notna(x) else "-")
                    st.dataframe(df_disp, hide_index=True, use_container_width=True)

        elif mode == "📅 決算発表アノマリー":
            st.subheader("📅 決算発表アノマリー (期待買い)")
            st.write("過去10年間の株価データから、決算発表月の**前月末に売却**した場合の勝率・平均リターンをランキング表示します。")
            col1, col2, col3 = st.columns(3)
            sort_by_e = col1.selectbox("ランキングの基準 ", ["平均リターンが高い順", "勝率が高い順"])
            buy_offset_e = col2.selectbox("仕込みタイミング ", ["1ヶ月前", "2ヶ月前", "3ヶ月前"])
            target_period_e = col3.selectbox("次回決算日の対象", ["今後2ヶ月以内", "今後3ヶ月以内", "すべて (過去分含む)"])
            offset_val_e = {"1ヶ月前": 1, "2ヶ月前": 2, "3ヶ月前": 3}[buy_offset_e]

            if st.button("決算アノマリーを表示"):
                with st.spinner("決算アノマリーデータを取得・集計中..."):
                    anom_rows = fetch_all_rows(
                        supabase,
                        "earnings_anomaly_results",
                        f"ticker_symbol, target_month, analyzed_years, win_rate_{offset_val_e}m, avg_return_{offset_val_e}m",
                    )
                    if not anom_rows:
                        st.info("データがありません。分析バッチを実行してください。")
                        return
                    comp_res = (
                        supabase.table("companies")
                        .select("ticker_symbol, company_name, next_earnings_date")
                        .not_.is_("next_earnings_date", "null")
                        .execute()
                    )
                    df_m = pd.merge(pd.DataFrame(anom_rows), pd.DataFrame(comp_res.data or []), on="ticker_symbol", how="inner")
                    if target_period_e != "すべて (過去分含む)":
                        today = datetime.date.today()
                        days = 60 if target_period_e == "今後2ヶ月以内" else 90
                        future_date = today + datetime.timedelta(days=days)
                        df_m["next_dt"] = pd.to_datetime(df_m["next_earnings_date"]).dt.date
                        df_m = df_m[(df_m["next_dt"] >= today) & (df_m["next_dt"] <= future_date)]
                    if df_m.empty:
                        st.info(f"{target_period_e} に決算発表が予定されている銘柄は見つかりませんでした。")
                        return
                    order_col_e = f"avg_return_{offset_val_e}m" if sort_by_e == "平均リターンが高い順" else f"win_rate_{offset_val_e}m"
                    df_m = df_m.sort_values(order_col_e, ascending=False).head(100)
                    df_disp = df_m[["ticker_symbol", "company_name", "target_month", "next_earnings_date", "analyzed_years", f"win_rate_{offset_val_e}m", f"avg_return_{offset_val_e}m"]]
                    df_disp.columns = ["コード", "銘柄名", "決算発表月", "次回決算日", "データ年数", "勝率", "平均リターン"]
                    df_disp["勝率"] = df_disp["勝率"].apply(lambda x: f"{x*100:.1f} %" if pd.notna(x) else "-")
                    df_disp["平均リターン"] = df_disp["平均リターン"].apply(lambda x: f"{x*100:+.2f} %" if pd.notna(x) else "-")
                    st.dataframe(df_disp, hide_index=True, use_container_width=True)
