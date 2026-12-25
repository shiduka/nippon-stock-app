import datetime
import pandas as pd
import streamlit as st
from supabase import Client
from ui.db import (
    fetch_all_rows,
    get_latest_margin_date,
    get_latest_market_indices,
    get_latest_trade_dates,
    get_today_signals,
)
from ui.scoring_models import get_action_label, score_long, score_mid, score_short
from ui.tab_detail import render_stock_quick_preview


def _compute_scores(
    supabase: Client,
    horizon: str,
    exclude_delisting: bool,
    exclude_extra_margin: bool,
    exclude_earnings: bool,
) -> tuple:
    """指定時間軸で全対象銘柄を採点し (DataFrame, 除外件数) を返す"""
    comps = fetch_all_rows(
        supabase,
        "companies",
        "ticker_symbol, company_name, sector_33, status, next_earnings_date, dividend_yield",
    )
    comp_map = {c["ticker_symbol"]: c for c in comps if c.get("status") == "ACTIVE"}
    funds = fetch_all_rows(supabase, "company_fundamentals", "*")
    fund_map = {f["ticker_symbol"]: f for f in funds}
    m_date = get_latest_margin_date(supabase)
    margin_map = {}
    if m_date:
        m_rows = fetch_all_rows(supabase, "margin_balances", "*", eq_filters={"report_date": m_date})
        margin_map = {m["ticker_symbol"]: m for m in m_rows}

    dates = get_latest_trade_dates(supabase, n=1)
    latest_price_map = {}
    if dates:
        p_rows = fetch_all_rows(
            supabase,
            "daily_stock_prices",
            "ticker_symbol, trade_date, open_price, close_price, volume",
            eq_filters={"trade_date": dates[0]},
        )
        latest_price_map = {p["ticker_symbol"]: p for p in p_rows}

    ben_map = {}
    if "長期" in horizon or "短期" in horizon:
        bens = fetch_all_rows(
            supabase,
            "shareholder_benefits",
            "ticker_symbol, record_month, min_shares",
            eq_filters={"is_active": True},
        )
        for b in bens:
            ben_map.setdefault(b["ticker_symbol"], []).append(b)

    dl_map = {}
    try:
        for d in fetch_all_rows(supabase, "delisting_watches", "ticker_symbol, watch_type", eq_filters={"status": "ACTIVE"}):
            dl_map.setdefault(d["ticker_symbol"], []).append(d)
    except Exception:
        pass

    reg_map = {}
    try:
        for r in fetch_all_rows(supabase, "margin_regulations", "ticker_symbol, regulation_type, margin_rate", eq_filters={"status": "ACTIVE"}):
            reg_map.setdefault(r["ticker_symbol"], []).append(r)
    except Exception:
        pass

    today = datetime.date.today()
    next_week = today + datetime.timedelta(days=7)
    earnings_7d = set()
    if exclude_earnings:
        for t, c in comp_map.items():
            ned = c.get("next_earnings_date")
            if ned and today.isoformat() <= str(ned)[:10] <= next_week.isoformat():
                earnings_7d.add(t)

    rows = []
    ng_count = 0

    if "短期" in horizon:
        index_info = {}
        for row in get_latest_market_indices(supabase):
            if row.get("symbol") == "^VIX":
                index_info["vix"] = row.get("close_price")
        n_res = (
            supabase.table("market_indices")
            .select("trade_date, close_price")
            .eq("symbol", "^N225")
            .order("trade_date", desc=True)
            .limit(6)
            .execute()
        )
        if n_res.data and len(n_res.data) >= 6:
            c_now, c_prev = float(n_res.data[0]["close_price"]), float(n_res.data[5]["close_price"])
            if c_prev > 0:
                index_info["n225_ret_5d"] = (c_now / c_prev - 1.0) * 100.0

        _, sig_rows = get_today_signals(supabase)
        cand_set = {r["ticker_symbol"] for r in sig_rows if r["ticker_symbol"] in comp_map}
        vol_sorted = sorted(
            latest_price_map.values(),
            key=lambda p: (p.get("close_price") or 0) * (p.get("volume") or 0),
            reverse=True,
        )
        for p in vol_sorted[:150]:
            if p["ticker_symbol"] in comp_map:
                cand_set.add(p["ticker_symbol"])
        cand_tickers = sorted(cand_set)[:300]

        cutoff = (today - datetime.timedelta(days=130)).isoformat()
        hist_by_t = {}
        for i in range(0, len(cand_tickers), 50):
            chunk_t = cand_tickers[i : i + 50]
            p_start = 0
            while True:
                pr = (
                    supabase.table("daily_stock_prices")
                    .select("ticker_symbol, trade_date, open_price, close_price, volume")
                    .in_("ticker_symbol", chunk_t)
                    .gte("trade_date", cutoff)
                    .range(p_start, p_start + 999)
                    .execute()
                )
                if not pr.data:
                    break
                for row in pr.data:
                    hist_by_t.setdefault(row["ticker_symbol"], []).append(row)
                if len(pr.data) < 1000:
                    break
                p_start += 1000

        e_anom_map = {r["ticker_symbol"]: r for r in fetch_all_rows(supabase, "earnings_anomaly_results", "*")}
        b_anom_map = {r["ticker_symbol"]: r for r in fetch_all_rows(supabase, "anomaly_analysis_results", "*")}

        for t in cand_tickers:
            if exclude_earnings and t in earnings_7d:
                continue
            if exclude_extra_margin and any(r.get("regulation_type") == "増担保" for r in reg_map.get(t, [])):
                continue
            res = score_short(
                comp_map[t],
                pd.DataFrame(hist_by_t.get(t, [])),
                margin_map.get(t),
                index_info,
                e_anom_map.get(t),
                b_anom_map.get(t),
                ben_map.get(t, []),
                delisting_watches=dl_map.get(t),
                margin_regs=reg_map.get(t),
            )
            if res["disqualified"]:
                ng_count += 1
                if exclude_delisting and dl_map.get(t):
                    continue
            if res["score"] is not None:
                detail = (
                    " / ".join(res["ng_reasons"])
                    if res["disqualified"]
                    else " / ".join(f"{k}:{v}" for k, v in res["breakdown"].items())
                )
                rows.append(
                    {
                        "ticker_symbol": t,
                        "company_name": comp_map[t]["company_name"],
                        "sector_33": comp_map[t].get("sector_33", "-"),
                        "score": res["score"],
                        "rank": res["rank"],
                        "action": get_action_label(res),
                        "disqualified": res["disqualified"],
                        "close_price": (latest_price_map.get(t) or {}).get("close_price"),
                        "detail": detail,
                    }
                )
    else:
        is_mid = "中期" in horizon
        for t, comp in comp_map.items():
            if exclude_earnings and t in earnings_7d:
                continue
            if exclude_extra_margin and any(r.get("regulation_type") == "増担保" for r in reg_map.get(t, [])):
                continue
            p = latest_price_map.get(t)
            df_p = pd.DataFrame([p]) if p else pd.DataFrame()
            if is_mid:
                res = score_mid(comp, df_p, fund_map.get(t), margin_map.get(t), delisting_watches=dl_map.get(t))
            else:
                res = score_long(comp, df_p, fund_map.get(t), ben_map.get(t, []), delisting_watches=dl_map.get(t))
            if res["disqualified"]:
                ng_count += 1
                if exclude_delisting and dl_map.get(t):
                    continue
            if res["score"] is not None:
                detail = (
                    " / ".join(res["ng_reasons"])
                    if res["disqualified"]
                    else " / ".join(f"{k}:{v}" for k, v in res["breakdown"].items())
                )
                rows.append(
                    {
                        "ticker_symbol": t,
                        "company_name": comp["company_name"],
                        "sector_33": comp.get("sector_33", "-"),
                        "score": res["score"],
                        "rank": res["rank"],
                        "action": get_action_label(res),
                        "disqualified": res["disqualified"],
                        "close_price": p.get("close_price") if p else None,
                        "detail": detail,
                    }
                )

    return pd.DataFrame(rows), ng_count


def render_score_hub_tab(supabase: Client):
    """主役タブ：スコアで選ぶ（買い／様子見／見送り／警戒・撤退検討）を描画する"""
    st.subheader("🏆 スコアで選ぶ（短期・中期・長期 100点満点）")
    st.caption(
        "これまで蓄積した株価・移動平均・出来高・信用残・財務指標・配当・優待・アノマリー・規制・上場廃止ウォッチを統合採点しています。"
    )

    c1, c2, c3 = st.columns([1.8, 1.5, 0.8])
    horizon = c1.selectbox("評価する時間軸", ["中期（数ヶ月〜1年）", "長期（1年以上）", "短期（数日〜数週間）"], key="hub_horizon")
    action_filter = c2.selectbox(
        "アクションで絞り込み",
        ["🟢 買い検討 (65点以上)", "🟡 様子見以上 (50点以上)", "🔴 警戒・撤退検討 (NG除外)", "すべて表示"],
        key="hub_action_filter",
    )
    top_n = c3.selectbox("表示件数", [30, 50, 100], index=1, key="hub_top_n")

    f1, f2, f3, f4 = st.columns([1.3, 1.2, 1.2, 1.3])
    exclude_delisting = f1.checkbox("🛡️ 上場廃止ウォッチ除外", value=True, key="hub_ex_dl")
    exclude_extra_margin = f2.checkbox("🚧 増担保規制除外", value=False, key="hub_ex_mg")
    exclude_earnings = f3.checkbox("📅 決算7日以内除外", value=False, key="hub_ex_er")
    run_btn = f4.button("🔄 スコアを算出・更新", type="primary", use_container_width=True, key="hub_run_btn")

    cache_key = "hub_score_cache"
    params = (horizon, exclude_delisting, exclude_extra_margin, exclude_earnings)

    if run_btn:
        with st.spinner(f"{horizon}のスコアを一括算出中..."):
            df_all, ng_cnt = _compute_scores(
                supabase, horizon, exclude_delisting, exclude_extra_margin, exclude_earnings
            )
            st.session_state[cache_key] = {
                "params": params,
                "df_all": df_all,
                "ng_cnt": ng_cnt,
            }

    cached = st.session_state.get(cache_key)
    if not cached or cached.get("params") != params:
        st.info("条件を選んで **「🔄 スコアを算出・更新」** を押すと、買い候補／様子見／警戒・撤退検討の一覧が表示されます。")
        return

    df_all = cached["df_all"]
    ng_cnt = cached["ng_cnt"]
    if df_all.empty:
        st.info("該当する銘柄データがありませんでした。")
        return

    # 件数サマリーカード
    buy_n = int((df_all["action"] == "🟢 買い検討").sum())
    watch_n = int((df_all["action"] == "🟡 様子見・押し目待ち").sum())
    skip_n = int((df_all["action"] == "⚪ 見送り").sum())
    alert_n = int((df_all["action"] == "🔴 警戒・撤退検討").sum())

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("🟢 買い検討 (65点以上)", f"{buy_n:,} 銘柄")
    m2.metric("🟡 様子見・押し目待ち", f"{watch_n:,} 銘柄")
    m3.metric("⚪ 見送り (49点以下)", f"{skip_n:,} 銘柄")
    m4.metric("🔴 警戒・撤退検討 (NG)", f"{alert_n:,} 銘柄")

    # アクション絞り込み
    if action_filter.startswith("🟢"):
        df_view = df_all[df_all["action"] == "🟢 買い検討"]
    elif action_filter.startswith("🟡"):
        df_view = df_all[df_all["action"].isin(["🟢 買い検討", "🟡 様子見・押し目待ち"])]
    elif action_filter.startswith("🔴"):
        df_view = df_all[df_all["action"] == "🔴 警戒・撤退検討"]
    else:
        df_view = df_all

    if df_view.empty:
        st.info(f"「{action_filter}」に該当する銘柄はありませんでした。")
        return

    df_view = df_view.sort_values(["score", "ticker_symbol"], ascending=[False, True]).head(top_n)
    df_disp = pd.DataFrame(
        {
            "コード": df_view["ticker_symbol"],
            "銘柄名": df_view["company_name"],
            "業種": df_view["sector_33"],
            "アクション目安": df_view["action"],
            "スコア": df_view["score"],
            "ランク": df_view["rank"],
            "終値(円)": df_view["close_price"].apply(lambda x: f"{x:,.1f}" if pd.notna(x) else "-"),
            "根拠 / NG理由": df_view["detail"],
        }
    )

    st.success(f"表示中: **{len(df_disp)}銘柄** / 全体算出 {len(df_all):,}銘柄（NG除外累計 {ng_cnt:,}銘柄）")
    st.caption("💡 行をクリック／タップすると、下にチャート・3時間軸スコア・お気に入りボタンが表示されます。")

    event = st.dataframe(
        df_disp,
        hide_index=True,
        use_container_width=True,
        on_select="rerun",
        selection_mode="single-row",
        key="hub_score_table",
    )
    csv_bytes = df_disp.to_csv(index=False).encode("utf-8-sig")
    st.download_button("📥 CSVダウンロード", csv_bytes, file_name="score_hub.csv", mime="text/csv", key="hub_dl_btn")

    selected_rows = event.selection.rows if event and getattr(event, "selection", None) else []
    if selected_rows:
        row_idx = selected_rows[0]
        if 0 <= row_idx < len(df_disp):
            ticker = str(df_disp.iloc[row_idx]["コード"])
            st.markdown("---")
            with st.spinner(f"{ticker} の詳細・チャートを読み込み中..."):
                render_stock_quick_preview(supabase, ticker, key_prefix="hub_prev")
