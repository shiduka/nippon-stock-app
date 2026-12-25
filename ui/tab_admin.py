import pandas as pd
import streamlit as st
from supabase import Client
from ui.db import get_table_count, get_table_latest_value


def render_admin_tab(supabase: Client):
    """システム管理・データ鮮度タブを描画する"""
    st.subheader("⚙️ システム管理・データステータス")
    st.write("全10テーブルの登録件数・最新更新日および自動／ローカル運用コマンドを確認できます。")

    with st.spinner("ステータスを取得中..."):
        table_specs = [
            ("companies", "📋 企業マスタ", None, "毎月更新"),
            ("daily_stock_prices", "📊 日次株価", "trade_date", "平日18:00 (GitHub Actions)"),
            ("market_indices", "🌐 市場指数 (9指数)", "trade_date", "平日18:00 (GitHub Actions)"),
            ("company_fundamentals", "💼 財務・バリュエーション", "updated_at", "ローカル / 月次更新"),
            ("margin_balances", "💹 信用残高", "report_date", "ローカル実行 (WAF回避)"),
            ("margin_regulations", "🚨 売禁・増担保規制", "regulation_date", "夜間同期 (JPX/日証金)"),
            ("delisting_watches", "⚠️ 上場廃止ウォッチ", "designated_date", "夜間同期 (JPX)"),
            ("shareholder_benefits", "🎁 株主優待", None, "毎月15日 (GitHub Actions)"),
            ("signal_history", "🔥 シグナル勝敗履歴", "signal_date", "夜間同期で自動記録・検証"),
            ("anomaly_analysis_results", "🎯 優待アノマリー", None, "ローカル10年分析"),
            ("earnings_anomaly_results", "📅 決算アノマリー", "updated_at", "ローカル10年分析"),
            ("favorites", "⭐ お気に入り", None, "アプリから随時更新"),
        ]

        rows = []
        counts_map = {}
        for tbl, label, date_col, freq in table_specs:
            cnt = get_table_count(supabase, tbl)
            counts_map[tbl] = cnt
            latest = get_table_latest_value(supabase, tbl, date_col) if date_col else "-"
            if isinstance(latest, str) and "T" in latest:
                latest = latest[:10]
            rows.append(
                {
                    "テーブル": label,
                    "件数": f"{cnt:,} 件" if cnt is not None else "未作成",
                    "最新日付": latest if latest else "-",
                    "更新方法": freq,
                }
            )

        active_cnt = get_table_count(supabase, "companies", "status", "ACTIVE")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("📋 アクティブ企業数", f"{active_cnt:,} 社" if active_cnt is not None else "-")
        m2.metric("📊 日次株価レコード", f"{counts_map['daily_stock_prices']:,} 件" if counts_map["daily_stock_prices"] is not None else "-")
        m3.metric("💼 財務指標登録数", f"{counts_map['company_fundamentals']:,} 社" if counts_map["company_fundamentals"] is not None else "-")
        m4.metric("🔥 シグナル履歴", f"{counts_map['signal_history']:,} 件" if counts_map["signal_history"] is not None else "-")

        st.markdown("---")
        st.markdown("#### 📅 テーブル件数・データ鮮度一覧")
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

    st.markdown("---")
    st.markdown("#### 🔄 自動バッチスケジュール（GitHub Actions）")
    batch_data = [
        {"バッチ名": "Daily Stock & Indices", "スケジュール": "平日 18:00 (JST)", "スクリプト": "fetch_stock_prices.py / fetch_market_indices.py", "対象": "全銘柄株価・9市場指数"},
        {"バッチ名": "Monthly Earnings", "スケジュール": "毎月1日 (JST)", "スクリプト": "fetch_earnings_dates.py", "対象": "次回決算発表日"},
        {"バッチ名": "Monthly Dividend", "スケジュール": "毎月1日 (JST)", "スクリプト": "fetch_dividend_yields.py", "対象": "予想配当利回り"},
        {"バッチ名": "Monthly Benefits", "スケジュール": "毎月15日 (JST)", "スクリプト": "fetch_benefits.py", "対象": "株主優待情報"},
        {"バッチ名": "Weekly Backup & Purge", "スケジュール": "毎週日曜 03:00 (JST)", "スクリプト": "backup_and_purge.py", "対象": "2年以上前データの退避"},
    ]
    st.dataframe(pd.DataFrame(batch_data), hide_index=True, use_container_width=True)

    st.markdown("---")
    st.markdown("#### 💻 ローカルPC運用チートシート（クラウドAI消費ゼロ）")
    st.code(
        """# 夜にPCを起動したときのワンコマンド同期（不足分更新＋シグナル検証＋Googleドライブ累積）
python tools/run_night_sync.py

# 全銘柄の財務指標を取得（中断しても次回続きから再開）
python batches/fetch_fundamentals.py --only-missing

# YouTube動画からローカルAI（Ollama qwen2.5:7b）で要約・判定・隔離保存
python tools/ingest_youtube.py --url "https://www.youtube.com/watch?v=XXXX"
python tools/ingest_youtube.py --inbox""",
        language="powershell",
    )
    if st.button("🔄 画面キャッシュをクリアして再読み込み"):
        st.cache_data.clear()
        st.rerun()
