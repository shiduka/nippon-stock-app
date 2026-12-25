import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st
from supabase import Client
from ui.db import fetch_in_chunks, get_latest_market_indices
from ui.scoring import evaluate_red_flags, format_market_cap
from ui.scoring_models import get_action_label, score_long, score_mid, score_short


def _build_pro_chart(df_prices: pd.DataFrame):
    """ローソク足＋移動平均線(5/25/75日)＋出来高バーの2段チャートを生成する"""
    df = df_prices.sort_values("trade_date").copy()
    df["MA5"] = df["close_price"].rolling(window=5).mean()
    df["MA25"] = df["close_price"].rolling(window=25).mean()
    df["MA75"] = df["close_price"].rolling(window=75).mean()

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.72, 0.28],
    )

    fig.add_trace(
        go.Candlestick(
            x=df["trade_date"],
            open=df["open_price"],
            high=df["high_price"],
            low=df["low_price"],
            close=df["close_price"],
            name="株価",
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(x=df["trade_date"], y=df["MA5"], mode="lines", name="5日線", line=dict(width=1.3, color="#ffd166")),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(x=df["trade_date"], y=df["MA25"], mode="lines", name="25日線", line=dict(width=1.5, color="#4cc9f0")),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(x=df["trade_date"], y=df["MA75"], mode="lines", name="75日線", line=dict(width=1.5, color="#f72585")),
        row=1,
        col=1,
    )

    # 陽線・陰線で出来高バーの色を分ける
    vol_colors = [
        "rgba(0, 200, 83, 0.65)" if c >= o else "rgba(255, 75, 75, 0.65)"
        for o, c in zip(df["open_price"], df["close_price"])
    ]
    fig.add_trace(
        go.Bar(x=df["trade_date"], y=df["volume"], name="出来高", marker_color=vol_colors),
        row=2,
        col=1,
    )

    fig.update_layout(
        xaxis_rangeslider_visible=False,
        margin=dict(l=0, r=0, t=20, b=0),
        height=500,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
    )
    fig.update_yaxes(title_text="株価 (円)", row=1, col=1)
    fig.update_yaxes(title_text="出来高", row=2, col=1)
    return fig


def _fmt_num(val, suffix: str = "", digits: int = 2, plus: bool = False) -> str:
    """数値を安全に表示文字列へ整形する"""
    if val is None or pd.isna(val):
        return "-"
    fmt = f"+,.{digits}f" if plus else f",.{digits}f"
    return f"{float(val):{fmt}}{suffix}"


def _render_score_card(col, title: str, res: dict):
    """3時間軸スコアとアクション目安の1カードを描画する"""
    rank = res["rank"]
    score_v = res["score"]
    action = get_action_label(res)
    color = {"S": "#00c853", "A": "#4cc9f0", "B": "#ffa421", "C": "#ff7f50", "除外": "#ff4b4b"}.get(rank, "#888")
    score_txt = "0点 (除外)" if res["disqualified"] else (f"{score_v:.1f}点 ({rank})" if score_v is not None else "算出不可")
    with col:
        st.markdown(
            f"""
            <div style="text-align:center; border:1px solid {color}; border-radius:10px; padding:8px 10px; margin-bottom:8px;">
                <div style="font-size:0.8rem; opacity:0.85;">{title}</div>
                <div style="font-size:1.35rem; font-weight:700; color:{color};">{score_txt}</div>
                <div style="font-size:0.85rem; margin-top:2px;">{action}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        if res["ng_reasons"]:
            for ng_msg in res["ng_reasons"]:
                st.caption(f"⛔ {ng_msg}")
        elif res["breakdown"]:
            b_txt = " / ".join(f"{k}: {v}" for k, v in res["breakdown"].items())
            st.caption(b_txt)


def render_stock_quick_preview(supabase: Client, ticker: str, key_prefix: str = "preview", company_obj: dict = None):
    """指定銘柄のスコア・地雷・主要指標・チャート・優待・アノマリーを共通描画する"""
    ticker = str(ticker).strip()
    if not ticker:
        return

    if company_obj is None:
        comp_res = supabase.table("companies").select("*").eq("ticker_symbol", ticker).execute()
        if not comp_res.data:
            st.warning(f"銘柄コード {ticker} が見つかりませんでした。")
            return
        company = comp_res.data[0]
    else:
        company = company_obj

    fav_res = supabase.table("favorites").select("ticker_symbol").execute()
    fav_tickers = [f["ticker_symbol"] for f in fav_res.data] if fav_res.data else []

    prices_res = (
        supabase.table("daily_stock_prices")
        .select("*")
        .eq("ticker_symbol", ticker)
        .order("trade_date", desc=True)
        .limit(200)
        .execute()
    )
    price_data = prices_res.data or []
    latest_price = price_data[0] if price_data else None

    margin_res = (
        supabase.table("margin_balances")
        .select("*")
        .eq("ticker_symbol", ticker)
        .order("report_date", desc=True)
        .limit(1)
        .execute()
    )
    margin_data = margin_res.data[0] if margin_res.data else None

    fundamental = None
    try:
        fund_res = supabase.table("company_fundamentals").select("*").eq("ticker_symbol", ticker).execute()
        fundamental = fund_res.data[0] if fund_res.data else None
    except Exception:
        fundamental = None

    benefit_res = (
        supabase.table("shareholder_benefits")
        .select("*")
        .eq("ticker_symbol", ticker)
        .eq("is_active", True)
        .execute()
    )
    benefits_data = benefit_res.data or []
    anom_res = supabase.table("anomaly_analysis_results").select("*").eq("ticker_symbol", ticker).execute()
    benefit_anom = anom_res.data[0] if anom_res.data else None
    e_anom_res = supabase.table("earnings_anomaly_results").select("*").eq("ticker_symbol", ticker).execute()
    earnings_anom = e_anom_res.data[0] if e_anom_res.data else None

    # 市場指数からVIXと日経5日騰落率を取得
    index_info = {}
    try:
        idx_latest = get_latest_market_indices(supabase)
        for row in idx_latest:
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
            c_now = float(n_res.data[0]["close_price"])
            c_prev = float(n_res.data[5]["close_price"])
            if c_prev > 0:
                index_info["n225_ret_5d"] = (c_now / c_prev - 1.0) * 100.0
    except Exception:
        pass

    # 売禁・増担保規制および上場廃止ウォッチの事前取得（スコアNG判定とアラート表示に兼用）
    dl_watches = []
    try:
        dl_res = (
            supabase.table("delisting_watches")
            .select("watch_type, designated_date, note")
            .eq("ticker_symbol", ticker)
            .eq("status", "ACTIVE")
            .execute()
        )
        dl_watches = dl_res.data or []
    except Exception:
        dl_watches = []

    margin_regs = []
    try:
        reg_res = (
            supabase.table("margin_regulations")
            .select("regulation_type, regulation_date, margin_rate, source, note")
            .eq("ticker_symbol", ticker)
            .eq("status", "ACTIVE")
            .order("regulation_date", desc=True)
            .execute()
        )
        margin_regs = reg_res.data or []
    except Exception:
        margin_regs = []

    df_prices_raw = pd.DataFrame(price_data) if price_data else pd.DataFrame()
    s_short = score_short(
        company, df_prices_raw, margin_data, index_info,
        earnings_anom, benefit_anom, benefits_data,
        delisting_watches=dl_watches, margin_regs=margin_regs,
    )
    s_mid = score_mid(company, df_prices_raw, fundamental, margin_data, delisting_watches=dl_watches)
    s_long = score_long(company, df_prices_raw, fundamental, benefits_data, delisting_watches=dl_watches)
    red_flags = evaluate_red_flags(company, fundamental, latest_price, margin_data)

    # ヘッダー＆お気に入りトグル
    h_left, h_right = st.columns([5.4, 1.6])
    with h_left:
        st.markdown(f"### {company['company_name']} ({ticker})")
        st.caption(f"{company.get('market', '不明')} | {company.get('sector_33', '不明')}")
    with h_right:
        st.markdown("<div style='margin-top: 8px;'></div>", unsafe_allow_html=True)
        is_fav = ticker in fav_tickers
        if is_fav:
            if st.button("★ お気に入り解除", key=f"{key_prefix}_unfav_{ticker}", use_container_width=True):
                supabase.table("favorites").delete().eq("ticker_symbol", ticker).execute()
                st.cache_data.clear()
                st.rerun()
        else:
            if st.button("☆ お気に入り追加", key=f"{key_prefix}_addfav_{ticker}", use_container_width=True):
                supabase.table("favorites").insert({"ticker_symbol": ticker}).execute()
                st.cache_data.clear()
                st.rerun()

    # 3時間軸スコアカード
    sc1, sc2, sc3 = st.columns(3)
    _render_score_card(sc1, "⚡ 短期（数日〜数週間）", s_short)
    _render_score_card(sc2, "📈 中期（数ヶ月〜1年）", s_mid)
    _render_score_card(sc3, "🛡️ 長期（1年以上）", s_long)

    with st.expander("✅ エントリー前の目視確認チェックリスト（自動判定外）", expanded=False):
        chk1, chk2, chk3 = st.columns(3)
        with chk1:
            st.markdown("**⚡ 短期**")
            for item in s_short["checklist"]:
                st.checkbox(item, key=f"{key_prefix}_chk_s_{ticker}_{item[:8]}")
        with chk2:
            st.markdown("**📈 中期**")
            for item in s_mid["checklist"]:
                st.checkbox(item, key=f"{key_prefix}_chk_m_{ticker}_{item[:8]}")
        with chk3:
            st.markdown("**🛡️ 長期**")
            for item in s_long["checklist"]:
                st.checkbox(item, key=f"{key_prefix}_chk_l_{ticker}_{item[:8]}")

    if red_flags:
        st.warning("⚠️ **警戒・地雷フラグ:**\n" + "\n".join(f"- {rf}" for rf in red_flags))

    # 売禁・増担保規制および上場廃止ウォッチのアラート表示
    if dl_watches:
        msgs = [
            f"{d['watch_type']}（指定/公表: {d.get('designated_date') or '-'}）{(' / ' + d['note']) if d.get('note') else ''}"
            for d in dl_watches
        ]
        st.error("🚨 **上場廃止ウォッチ該当:**\n" + "\n".join(f"- {m}" for m in msgs))

    if margin_regs:
        msgs = []
        for r in margin_regs:
            rate_str = f" ({r['margin_rate']:.0f}%)" if r.get("margin_rate") else ""
            msgs.append(f"[{r.get('source', '')}] **{r['regulation_type']}{rate_str}**（{r.get('regulation_date') or '-'}）")
        st.warning("🚧 **信用取引規制（売禁・増担保等）実施中:**\n" + "\n".join(f"- {m}" for m in msgs))

    # 主要KPI
    col1, col2, col3, col4 = st.columns(4)
    if latest_price:
        prev_close = latest_price["close_price"] - latest_price["price_change"]
        pct_change = (latest_price["price_change"] / prev_close * 100) if prev_close else 0
        col1.metric(
            label=f"終値 ({latest_price['trade_date']})",
            value=f"{latest_price['close_price']:,.1f} 円",
            delta=f"{latest_price['price_change']:+,.1f} ({pct_change:+.2f}%)",
        )
    else:
        col1.metric(label="終値", value="データなし")

    div_yield = None
    if fundamental and fundamental.get("dividend_yield") is not None:
        div_yield = fundamental["dividend_yield"]
    elif company.get("dividend_yield") is not None:
        div_yield = company["dividend_yield"]
    col2.metric(
        label="配当利回り",
        value=f"{div_yield:.2f} %" if div_yield and div_yield > 0 else "無配 / 未取得",
    )

    if margin_data:
        ratio_str = f"{margin_data['margin_ratio']} 倍" if margin_data.get("margin_ratio") is not None else "--- 倍"
        col3.metric(label=f"信用倍率 ({margin_data['report_date']})", value=ratio_str)
    else:
        col3.metric(label="信用倍率", value="データなし")

    earnings_date = company.get("next_earnings_date")
    col4.metric(label="次回決算", value=earnings_date if earnings_date else "未定")

    # 財務・バリュエーション指標カード
    if fundamental:
        st.markdown("#### 💼 財務・バリュエーション指標")
        f1, f2, f3, f4, f5, f6 = st.columns(6)
        f1.metric("時価総額", format_market_cap(fundamental.get("market_cap")))
        f2.metric("PER (実績)", _fmt_num(fundamental.get("trailing_pe"), " 倍"))
        f3.metric("PBR", _fmt_num(fundamental.get("pbr"), " 倍"))
        f4.metric("ROE", _fmt_num(fundamental.get("roe"), " %", digits=1))
        f5.metric("営業利益率", _fmt_num(fundamental.get("operating_margin"), " %", digits=1))
        f6.metric("売上成長率", _fmt_num(fundamental.get("revenue_growth"), " %", digits=1, plus=True))

        w_high = fundamental.get("week52_high")
        w_low = fundamental.get("week52_low")
        if latest_price and w_high and w_low and w_high > w_low:
            pos = max(0.0, min(1.0, (latest_price["close_price"] - w_low) / (w_high - w_low)))
            st.caption(f"52週レンジ位置: 安値 {w_low:,.1f}円 〜 高値 {w_high:,.1f}円（現在位置 {pos*100:.0f}%）")
            st.progress(pos)

    # 2段チャート
    st.markdown("---")
    st.markdown("#### 📊 株価チャート（ローソク足＋移動平均線＋出来高）")
    if price_data:
        fig = _build_pro_chart(pd.DataFrame(price_data))
        st.plotly_chart(fig, use_container_width=True, key=f"{key_prefix}_chart_{ticker}")
    else:
        st.warning("この銘柄の株価データはまだ取得されていません。")

    if benefits_data:
        st.markdown("---")
        st.markdown("#### 🎁 株主優待情報")
        for ben in benefits_data:
            st.info(f"【{ben['record_month']}月権利】 {ben.get('min_shares', '-')}株以上: {ben.get('benefit_summary', '')}")

    if benefit_anom or earnings_anom:
        st.markdown("---")
        ac1, ac2 = st.columns(2)
        with ac1:
            if benefit_anom:
                st.markdown("#### 🎯 優待権利月アノマリー（過去10年）")
                if benefit_anom.get("best_buy_offset"):
                    st.info(f"最適仕込み時期: 権利確定月の **{benefit_anom['best_buy_offset']}ヶ月前** 月末")
                rows = []
                for i in range(1, 7):
                    w, a = benefit_anom.get(f"win_rate_{i}m"), benefit_anom.get(f"avg_return_{i}m")
                    if w is not None and a is not None:
                        rows.append({"買い時期": f"{i}ヶ月前", "勝率": f"{w*100:.1f}%", "平均リターン": f"{a*100:+.2f}%"})
                if rows:
                    st.table(pd.DataFrame(rows))
                    st.caption(f"※分析対象年数: {benefit_anom.get('analyzed_years', 'N/A')}年分")
        with ac2:
            if earnings_anom:
                st.markdown("#### 📅 決算発表アノマリー（期待買い）")
                if earnings_anom.get("best_buy_offset"):
                    st.info(f"最適仕込み時期: 発表月の **{earnings_anom['best_buy_offset']}ヶ月前** 月末（前月末売り）")
                rows = []
                for k in range(1, 4):
                    w, a = earnings_anom.get(f"win_rate_{k}m"), earnings_anom.get(f"avg_return_{k}m")
                    if w is not None and a is not None:
                        rows.append({"買い時期": f"{k}ヶ月前", "勝率": f"{w*100:.1f}%", "平均リターン": f"{a*100:+.2f}%"})
                if rows:
                    st.table(pd.DataFrame(rows))
                    st.caption(f"※分析対象年数: {earnings_anom.get('analyzed_years', 'N/A')}年分")


def render_detail_tab(supabase: Client):
    """個別銘柄プロ分析タブを描画する"""
    st.subheader("🔍 個別銘柄プロ分析")
    if "selected_ticker_direct" not in st.session_state:
        st.session_state["selected_ticker_direct"] = None

    col_search, col_btn, col_clear = st.columns([4, 1, 0.7])
    with col_search:
        search_query = st.text_input(
            "銘柄コード または 企業名で検索",
            placeholder="例: 7203 または トヨタ",
            value="",
            key="detail_search_input",
        )
    with col_btn:
        st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
        st.button("🔍 検索", use_container_width=True, key="detail_search_btn")
    with col_clear:
        st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
        if st.button("クリア", use_container_width=True, key="detail_clear_btn"):
            st.session_state["selected_ticker_direct"] = None
            st.rerun()

    direct_ticker = st.session_state["selected_ticker_direct"]
    if search_query:
        direct_ticker = None
        st.session_state["selected_ticker_direct"] = None

    fav_res = supabase.table("favorites").select("ticker_symbol").execute()
    fav_tickers = [f["ticker_symbol"] for f in fav_res.data] if fav_res.data else []
    if fav_tickers:
        comps = fetch_in_chunks(supabase, "companies", "ticker_symbol, company_name", "ticker_symbol", fav_tickers)
        comp_dict = {c["ticker_symbol"]: c["company_name"] for c in comps}
        st.caption("⭐ お気に入りクイック選択:")
        cols = st.columns(min(len(fav_tickers), 8))
        for i, t in enumerate(fav_tickers):
            with cols[i % len(cols)]:
                n = comp_dict.get(t, "")
                label = f"{n[:8]}\n({t})" if n else t
                if st.button(label, key=f"detail_fav_btn_{t}", use_container_width=True):
                    st.session_state["selected_ticker_direct"] = t
                    st.rerun()

    query_str = direct_ticker if direct_ticker else search_query
    if not query_str:
        st.info("銘柄コードまたは企業名を入力するか、上のお気に入りボタンから銘柄を選択してください。")
        return

    with st.spinner("銘柄データを取得中..."):
        if str(query_str).isdigit():
            response = supabase.table("companies").select("*").eq("ticker_symbol", str(query_str)).execute()
        else:
            response = supabase.table("companies").select("*").ilike("company_name", f"%{query_str}%").execute()

        data = response.data if response else []
        if not data:
            st.warning(f"「{query_str}」に一致する銘柄が見つかりませんでした。")
            return

        company = data[0]
        render_stock_quick_preview(supabase, company["ticker_symbol"], key_prefix="detail", company_obj=company)

        if len(data) > 1:
            st.markdown("---")
            st.markdown("**他の検索候補:**")
            df_others = pd.DataFrame(data[1:])[["ticker_symbol", "company_name", "market", "sector_33"]]
            df_others.columns = ["コード", "銘柄名", "市場", "業種"]
            st.dataframe(df_others, hide_index=True, use_container_width=True)
