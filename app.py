import streamlit as st
from ui.db import init_supabase
from ui.tab_admin import render_admin_tab
from ui.tab_anomaly import render_anomaly_tab
from ui.tab_briefing import render_briefing_tab
from ui.tab_detail import render_detail_tab
from ui.tab_screener import render_screener_tab

# ページ設定（プロ仕様のワイドレイアウト）
st.set_page_config(
    page_title="日本株投資・発掘プラットフォーム",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# 視認性を高める軽量カスタムCSS
st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
    }
    div[data-testid="stMetric"] {
        background: rgba(255, 255, 255, 0.03);
        border: 1px solid rgba(128, 128, 128, 0.22);
        border-radius: 10px;
        padding: 10px 14px;
    }
    div[data-testid="stTabs"] button[role="tab"] {
        font-size: 0.98rem;
        font-weight: 600;
        padding: 0.5rem 1rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Supabase接続初期化
supabase = init_supabase()

st.title("📈 日本株投資・発掘プラットフォーム")

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    [
        "🌅 デイリー・ブリーフィング",
        "🔍 個別銘柄プロ分析",
        "🎯 戦略スクリーナー",
        "🔮 アノマリー・成績検証",
        "⚙️ システム管理",
    ]
)

with tab1:
    render_briefing_tab(supabase)

with tab2:
    render_detail_tab(supabase)

with tab3:
    render_screener_tab(supabase)

with tab4:
    render_anomaly_tab(supabase)

with tab5:
    render_admin_tab(supabase)
