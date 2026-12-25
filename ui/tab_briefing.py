import pandas as pd
import streamlit as st
from supabase import Client
from ui.db import (
    fetch_in_chunks,
    get_favorites_with_details,
    get_latest_market_indices,
    get_today_signals,
)
from ui.scoring_models import get_action_label, score_long, score_mid, score_short


def _attach_favorite_scores(supabase: Client, favs: list, indices: list) -> list:
    """お気に入り銘柄（少数）に対して短期・中期・長期スコアとアクション目安を付与する"""
    if not favs:
        return favs
    tickers = [f["ticker_symbol"] for f in favs]
    comps = {c["ticker_symbol"]: c for c in fetch_in_chunks(supabase, "companies", "*", "ticker_symbol", tickers)}
    funds = {}
    try:
        funds = {r["ticker_symbol"]: r for r in fetch_in_chunks(supabase, "company_fundamentals", "*", "ticker_symbol", tickers)}
    except Exception:
        pass
    margins = {}
    try:
        m_res = supabase.table("margin_balances").select("report_date").order("report_date", desc=True).limit(1).execute()
        if m_res.data:
            margins = {
                r["ticker_symbol"]: r
                for r in fetch_in_chunks(supabase, "margin_balances", "*", "ticker_symbol", tickers, eq_filters={"report_date": m_res.data[0]["report_date"]})
            }
    except Exception:
        pass
    bens = {}
    try:
        for b in fetch_in_chunks(supabase, "shareholder_benefits", "*", "ticker_symbol", tickers, eq_filters={"is_active": True}):
            bens.setdefault(b["ticker_symbol"], []).append(b)
    except Exception:
        pass
    dl_map = {}
    try:
        for d in fetch_in_chunks(supabase, "delisting_watches", "*", "ticker_symbol", tickers, eq_filters={"status": "ACTIVE"}):
            dl_map.setdefault(d["ticker_symbol"], []).append(d)
    except Exception:
        pass
    reg_map = {}
    try:
        for r in fetch_in_chunks(supabase, "margin_regulations", "*", "ticker_symbol", tickers, eq_filters={"status": "ACTIVE"}):
            reg_map.setdefault(r["ticker_symbol"], []).append(r)
    except Exception:
        pass

    index_info = {}
    for row in indices:
        if row.get("symbol") == "^VIX":
            index_info["vix"] = row.get("close_price")
    try:
        n_res = supabase.table("market_indices").select("trade_date, close_price").eq("symbol", "^N225").order("trade_date", desc=True).limit(6).execute()
        if n_res.data and len(n_res.data) >= 6:
            c_now, c_prev = float(n_res.data[0]["close_price"]), float(n_res.data[5]["close_price"])
            if c_prev > 0:
                index_info["n225_ret_5d"] = (c_now / c_prev - 1.0) * 100.0
    except Exception:
        pass

    enriched = []
    for f in favs:
        t = f["ticker_symbol"]
        pr = supabase.table("daily_stock_prices").select("trade_date, open_price, close_price, volume").eq("ticker_symbol", t).order("trade_date", desc=True).limit(90).execute()
        df_p = pd.DataFrame(pr.data or [])
        c = comps.get(t, {"ticker_symbol": t, "status": "ACTIVE"})
        ss = score_short(c, df_p, margins.get(t), index_info, benefits=bens.get(t, []), delisting_watches=dl_map.get(t), margin_regs=reg_map.get(t))
        sm = score_mid(c, df_p, funds.get(t), margins.get(t), delisting_watches=dl_map.get(t))
        sl = score_long(c, df_p, funds.get(t), bens.get(t, []), delisting_watches=dl_map.get(t))
        # 代表アクション（NGがあるか、最高スコアで目安表示）
        item = dict(f)
        item["score_s"] = "除外" if ss["disqualified"] else (f"{ss['score']:.0f}" if ss["score"] is not None else "-")
        item["score_m"] = "除外" if sm["disqualified"] else (f"{sm['score']:.0f}" if sm["score"] is not None else "-")
        item["score_l"] = "除外" if sl["disqualified"] else (f"{sl['score']:.0f}" if sl["score"] is not None else "-")
        if dl_map.get(t):
            item["action"] = "🔴 上場廃止警戒"
        else:
            item["action"] = get_action_label(sm)
        enriched.append(item)
    return enriched


def _render_market_mood(indices: list):
    """日経平均とVIX水準から地合い温度計を表示する"""
    idx_map = {r["symbol"]: r for r in indices}
    n225 = idx_map.get("^N225")
    vix = idx_map.get("^VIX")

    vix_val = vix.get("close_price") if vix else None
    n225_pct = n225.get("change_pct") if n225 else None

    if vix_val is not None and vix_val >= 25:
        mood_label, mood_color, mood_desc = "警戒（リスクオフ）", "#ff4b4b", "VIXが25を超えており変動が大きい相場です。急落拾いは慎重に。"
    elif n225_pct is not None and n225_pct <= -1.5:
        mood_label, mood_color, mood_desc = "軟調（押し目・警戒）", "#ffa421", "日経平均が大きく調整中。高値掴みを避け、下値支持と需給を確認。"
    elif (n225_pct is not None and n225_pct >= 0.8) and (vix_val is None or vix_val < 20):
        mood_label, mood_color, mood_desc = "リスクオン（強気）", "#00c853", "指数が堅調かつボラティリティが落ち着いています。順張り・ブレイク狙いが機能しやすい環境。"
    else:
        mood_label, mood_color, mood_desc = "中立（選別相場）", "#4da6ff", "方向感が限定的。複数根拠が重なる銘柄（コンフルエンス）を厳選。"

    st.markdown(
        f"""
        <div style="border-left: 6px solid {mood_color}; background: rgba(255,255,255,0.04); padding: 12px 18px; border-radius: 8px; margin-bottom: 16px;">
            <div style="font-size: 0.85rem; opacity: 0.8;">本日の地合い判定</div>
            <div style="font-size: 1.35rem; font-weight: 700; color: {mood_color};">{mood_label}</div>
            <div style="font-size: 0.9rem; margin-top: 2px;">{mood_desc}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_briefing_tab(supabase: Client):
    """デイリー・ブリーフィングタブを描画する"""
    st.subheader("🌅 デイリー・ブリーフィング")
    st.caption("市場環境・保有/お気に入り監視・本日コンフルエンス銘柄を1画面で確認できます。")

    indices = get_latest_market_indices(supabase)
    if indices:
        _render_market_mood(indices)

        st.markdown("#### 🌐 マーケット指数")
        cols_per_row = 3
        for start in range(0, len(indices), cols_per_row):
            row_items = indices[start : start + cols_per_row]
            cols = st.columns(cols_per_row)
            for col, item in zip(cols, row_items):
                sym = item.get("symbol", "")
                name = item.get("index_name") or sym
                close_v = item.get("close_price")
                chg_v = item.get("price_change")
                pct_v = item.get("change_pct")
                t_date = item.get("trade_date", "")

                if close_v is None:
                    col.metric(label=f"{name}", value="-")
                    continue

                if sym in ("^TNX", "^VIX", "JPY=X"):
                    val_str = f"{close_v:,.2f}"
                else:
                    val_str = f"{close_v:,.1f}"

                delta_str = None
                if chg_v is not None and pct_v is not None:
                    delta_str = f"{chg_v:+,.2f} ({pct_v:+.2f}%)"

                # VIXと金利の上昇は株にとって逆風のため色反転
                delta_color = "inverse" if sym in ("^VIX", "^TNX") else "normal"
                col.metric(
                    label=f"{name} ({t_date})",
                    value=val_str,
                    delta=delta_str,
                    delta_color=delta_color,
                )
    else:
        st.info("市場指数データがまだ登録されていません（fetch_market_indices.py を実行してください）。")

    st.markdown("---")
    left_col, right_col = st.columns([1.2, 1.0])

    with left_col:
        st.markdown("#### ⭐ お気に入り / 監視銘柄")
        favs = get_favorites_with_details(supabase)
        if favs:
            # ワンクリック選択ボタン群
            btn_cols = st.columns(min(len(favs), 5))
            for i, f in enumerate(favs):
                with btn_cols[i % len(btn_cols)]:
                    label = f"{f['company_name'][:6]}\n({f['ticker_symbol']})"
                    if st.button(label, key=f"brief_fav_{f['ticker_symbol']}", use_container_width=True):
                        st.session_state["selected_ticker_direct"] = f["ticker_symbol"]
                        st.toast(f"{f['company_name']} ({f['ticker_symbol']}) を選択しました。「🔍 個別銘柄プロ分析」タブを開いてください。")

            favs = _attach_favorite_scores(supabase, favs, indices)
            df_fav = pd.DataFrame(favs)
            df_fav_disp = pd.DataFrame(
                {
                    "コード": df_fav["ticker_symbol"],
                    "銘柄名": df_fav["company_name"],
                    "終値": df_fav["close_price"].apply(lambda x: f"{x:,.1f}" if pd.notna(x) else "-"),
                    "前日比(%)": df_fav["pct_change"].apply(lambda x: f"{x:+.2f}%" if pd.notna(x) else "-"),
                    "短": df_fav["score_s"],
                    "中": df_fav["score_m"],
                    "長": df_fav["score_l"],
                    "中期目安": df_fav["action"],
                }
            )
            st.dataframe(df_fav_disp, hide_index=True, use_container_width=True)
        else:
            st.info("お気に入り銘柄はまだありません。「🔍 個別銘柄プロ分析」タブから追加できます。")

    with right_col:
        sig_date, sig_rows = get_today_signals(supabase)
        st.markdown(f"#### 🔥 本日のシグナル概要 {f'({sig_date})' if sig_date else ''}")
        if sig_rows:
            df_sig = pd.DataFrame(sig_rows)
            counts = df_sig["strategy_name"].value_counts().reset_index()
            counts.columns = ["戦略", "ヒット件数"]
            st.dataframe(counts, hide_index=True, use_container_width=True)

            # 2戦略以上に同時ヒットしたコンフルエンス銘柄
            grp = (
                df_sig.groupby("ticker_symbol")
                .agg(
                    strategy_count=("strategy_name", "nunique"),
                    strategies=("strategy_name", lambda s: " / ".join(sorted(set(s)))),
                    entry_price=("entry_price", "first"),
                )
                .reset_index()
            )
            df_conf = grp[grp["strategy_count"] >= 2].sort_values(["strategy_count", "ticker_symbol"], ascending=[False, True])
            st.markdown(f"**🎯 コンフルエンス銘柄（2戦略以上重複）: {len(df_conf)}銘柄**")
            if not df_conf.empty:
                top_conf = df_conf.head(15).copy()
                comps = fetch_in_chunks(
                    supabase,
                    "companies",
                    "ticker_symbol, company_name",
                    "ticker_symbol",
                    top_conf["ticker_symbol"].tolist(),
                )
                comp_map = {c["ticker_symbol"]: c["company_name"] for c in comps}
                top_conf["銘柄名"] = top_conf["ticker_symbol"].map(comp_map).fillna("-")
                disp = pd.DataFrame(
                    {
                        "コード": top_conf["ticker_symbol"],
                        "銘柄名": top_conf["銘柄名"],
                        "重複数": top_conf["strategy_count"],
                        "該当戦略": top_conf["strategies"],
                        "終値": top_conf["entry_price"].apply(lambda x: f"{x:,.1f}" if pd.notna(x) else "-"),
                    }
                )
                st.dataframe(disp, hide_index=True, use_container_width=True)
            else:
                st.caption("本日は2戦略以上に重複ヒットした銘柄はありません。")
        else:
            st.info("シグナル履歴がまだありません（record_and_evaluate_signals.py を実行してください）。")
