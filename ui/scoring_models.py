import datetime
import pandas as pd

# 各時間軸の目視確認チェックリスト（自動判定外の人間ゲート）
SHORT_CHECKLIST = [
    "寄り付き位置（「1型」確認）：前日終値付近からの寄り付きか（過大GUでないか）",
    "VWAP位置：前日比プラス かつ 現在株価がVWAPより上にあるか",
    "節目（Pライン）：キリの良い価格の固め・ブレイクを確認したか",
    "板状況・歩み値：見せ板や個人の買い煽り過熱がないか",
    "初動3分ルール：デイトレ時は9:00〜9:03を観察し、裏目GD時は即損切りラインを設定済みか",
]

MID_CHECKLIST = [
    "四季報プロ500・中計確認：2〜3年先の中期経営計画やAI構造改革があるか",
    "増収増益の質：M&A一過性要因ではなく本業成長か、期初予想が控えめ（上方修正型）か",
    "四半期進捗率：季節性を踏まえQ1:25% / Q2:50% / Q3:75%を健全推移しているか",
    "大衆イメージとのギャップ：海外売上比率や値上げ浸透度に市場の誤認がないか",
    "自己資本比率：40%以上（厳格版50%以上）を最新決算短信で確認したか",
    "決算直後の飛びつき回避：好決算直後の上ヒゲ急騰を避け、押し目・窓埋めを待っているか",
]

LONG_CHECKLIST = [
    "過去10年実績：増収・増益・増配、または累進配当・長期優待優遇の実績があるか",
    "配当余力（CF）：配当可能年数（利益剰余金÷配当）と営業CF赤字なしを確認したか",
    "経済的な堀（Moat）・国策ストーリー：世界寡占・AI/光通信/水処理/国内インフラ等があるか",
    "コングロマリット歪み：非支配株主持分による見かけPER高騰や本業赤字が隠れていないか",
    "実質優待利回り：(配当額＋年間優待価値)÷(株価×100) >= 4.0%（キャッシュバック型5%以上）か",
    "ポートフォリオ規律：1銘柄上限5%ルールを守っているか、現物取引のみか",
]


def _get_rank(score, disqualified: bool) -> str:
    """スコアと足切り状態からランクを返す"""
    if disqualified:
        return "除外"
    if score is None:
        return "-"
    if score >= 80:
        return "S"
    if score >= 65:
        return "A"
    if score >= 50:
        return "B"
    return "C"


def get_action_label(result: dict) -> str:
    """スコア結果辞書から定量アクション目安ラベルを返す（投資助言の断定ではない）"""
    if not result:
        return "- データ不足"
    if result.get("disqualified"):
        return "🔴 警戒・撤退検討"
    score = result.get("score")
    if score is None:
        return "- データ不足"
    if score >= 65:
        return "🟢 買い検討"
    if score >= 50:
        return "🟡 様子見・押し目待ち"
    return "⚪ 見送り"


def _to_float(val):
    """NaN・Noneを安全にNoneへ正規化してfloatを返す"""
    if val is None or isinstance(val, bool):
        return None
    try:
        if pd.isna(val):
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def _finalize(earned: float, max_possible: float, breakdown: dict, ng_reasons: list, checklist: list) -> dict:
    """有効配点満点で100点換算して結果辞書を返す"""
    if ng_reasons:
        return {
            "score": 0,
            "rank": "除外",
            "disqualified": True,
            "ng_reasons": ng_reasons,
            "breakdown": {},
            "checklist": checklist,
            "effective_max": round(max_possible, 1),
        }
    if max_possible < 50.0:
        return {
            "score": None,
            "rank": "-",
            "disqualified": False,
            "ng_reasons": [],
            "breakdown": breakdown,
            "checklist": checklist,
            "effective_max": round(max_possible, 1),
        }
    normalized = round(min(100.0, max(0.0, (earned / max_possible) * 100.0)), 1)
    return {
        "score": normalized,
        "rank": _get_rank(normalized, False),
        "disqualified": False,
        "ng_reasons": [],
        "breakdown": breakdown,
        "checklist": checklist,
        "effective_max": round(max_possible, 1),
    }


def _days_to_earnings(company: dict, today: datetime.date):
    """次回決算日までの日数を返す（過去日・未設定はNone）"""
    if not company or not company.get("next_earnings_date"):
        return None
    try:
        e_date = datetime.date.fromisoformat(str(company["next_earnings_date"])[:10])
        diff = (e_date - today).days
        return diff if diff >= 0 else None
    except ValueError:
        return None


def _calc_price_stats(df_prices: pd.DataFrame) -> dict:
    """直近株価DataFrameから移動平均・出来高・5日騰落率等の統計を算出する"""
    if df_prices is None or df_prices.empty:
        return {}
    df = df_prices.sort_values("trade_date").reset_index(drop=True)
    closes = df["close_price"].astype(float)
    vols = df["volume"].astype(float)
    opens = df["open_price"].astype(float) if "open_price" in df.columns else closes

    latest_close = float(closes.iloc[-1])
    latest_open = float(opens.iloc[-1])
    latest_vol = float(vols.iloc[-1])
    prev_vol = float(vols.iloc[-2]) if len(vols) >= 2 else None
    avg_vol_5 = float(vols.tail(5).mean()) if len(vols) >= 1 else None
    avg_vol_20 = float(vols.tail(20).mean()) if len(vols) >= 1 else None
    latest_turnover = latest_close * latest_vol

    ma5 = float(closes.tail(5).mean()) if len(closes) >= 5 else None
    ma25 = float(closes.tail(25).mean()) if len(closes) >= 25 else None
    ma25_prev5 = float(closes.iloc[-30:-5].mean()) if len(closes) >= 30 else None
    ma75 = float(closes.tail(75).mean()) if len(closes) >= 75 else None
    ma25_slope = (ma25 - ma25_prev5) if (ma25 is not None and ma25_prev5 is not None) else None

    ret_5d = ((latest_close / float(closes.iloc[-6])) - 1.0) * 100.0 if len(closes) >= 6 and float(closes.iloc[-6]) > 0 else None
    bias_25 = ((latest_close / ma25) - 1.0) * 100.0 if ma25 is not None and ma25 > 0 else None
    vol_ratio = (latest_vol / prev_vol) if prev_vol is not None and prev_vol > 0 else None
    is_bullish = latest_close >= latest_open

    return {
        "close": latest_close,
        "volume": latest_vol,
        "turnover": latest_turnover,
        "avg_vol_5": avg_vol_5,
        "avg_vol_20": avg_vol_20,
        "ma5": ma5,
        "ma25": ma25,
        "ma75": ma75,
        "ma25_slope": ma25_slope,
        "ret_5d": ret_5d,
        "bias_25": bias_25,
        "vol_ratio": vol_ratio,
        "is_bullish": is_bullish,
    }


def _calc_range_pos(close_price, fundamental: dict):
    """52週レンジ位置(0〜1)を返す"""
    c = _to_float(close_price)
    if c is None or not fundamental:
        return None
    wh = _to_float(fundamental.get("week52_high"))
    wl = _to_float(fundamental.get("week52_low"))
    if wh is None or wl is None or wh <= wl:
        return None
    return max(0.0, min(1.0, (c - wl) / (wh - wl)))


def score_short(
    company: dict,
    df_prices: pd.DataFrame,
    margin: dict = None,
    index_info: dict = None,
    earnings_anom: dict = None,
    benefit_anom: dict = None,
    benefits: list = None,
    today: datetime.date = None,
    delisting_watches: list = None,
    margin_regs: list = None,
) -> dict:
    """短期モデル（数日〜数週間・100点満点）を算出する"""
    today = today or datetime.date.today()
    ps = _calc_price_stats(df_prices)
    ng = []

    # 足切り（NG条件）
    if company and company.get("status") not in (None, "ACTIVE"):
        ng.append("S-NG1: 上場廃止・非アクティブ")
    if delisting_watches:
        w_types = " / ".join(sorted({d.get("watch_type", "監視対象") for d in delisting_watches}))
        ng.append(f"S-NG0: 上場廃止ウォッチ該当（{w_types}）")
    if ps:
        if (ps["avg_vol_5"] is not None and ps["avg_vol_5"] < 50000) or (ps["turnover"] < 30_000_000):
            ng.append("S-NG2: 流動性不足（5日平均出来高5万株未満または売買代金3,000万円未満）")
    days_e = _days_to_earnings(company, today)
    if days_e is not None and days_e <= 7:
        ng.append(f"S-NG3: 決算跨ぎ直前（{days_e}日後）")
    if ps and ps["ma5"] is not None and ps["ma25"] is not None and ps["ma25_slope"] is not None:
        if ps["close"] < ps["ma25"] and ps["ma5"] < ps["ma25"] and ps["ma25_slope"] < 0:
            ng.append("S-NG4: 明確な下降トレンド（DC・25日線下向き）")

    n225_ret5 = _to_float((index_info or {}).get("n225_ret_5d"))
    if ps and ps["ret_5d"] is not None and n225_ret5 is not None:
        if n225_ret5 >= 1.5 and ps["ret_5d"] <= -3.0:
            ng.append("S-NG5: 地合い逆行安（日経堅調時に大幅下落）")

    m_ratio = _to_float((margin or {}).get("margin_ratio"))
    m_buy_chg = _to_float((margin or {}).get("margin_buy_volume_change"))
    m_sell_vol = _to_float((margin or {}).get("margin_sell_volume"))
    if m_ratio is not None and m_ratio >= 20.0 and m_buy_chg is not None and m_buy_chg > 0:
        ng.append(f"S-NG6: 極端なしこり株（信用倍率{m_ratio:.1f}倍かつ買残増加）")

    if ng:
        return _finalize(0.0, 0.0, {}, ng, SHORT_CHECKLIST)

    earned = 0.0
    max_p = 0.0
    breakdown = {}

    # ① 需給・信用 (30点)
    d_earned, d_max = 0.0, 0.0
    if m_ratio is not None:
        d_max += 20.0
        if m_ratio < 1.0 and (m_sell_vol or 0) >= 50000:
            d_earned += 20.0
        elif m_ratio < 2.5:
            d_earned += 14.0
        elif m_ratio < 5.0:
            d_earned += 8.0
        elif m_ratio < 10.0:
            d_earned += 3.0
    if m_buy_chg is not None:
        d_max += 10.0
        if m_buy_chg <= -50000:
            d_earned += 10.0
        elif m_buy_chg <= -10000:
            d_earned += 6.0
        elif m_buy_chg <= 0:
            d_earned += 3.0
    if d_max > 0:
        earned += d_earned
        max_p += d_max
        breakdown["需給・信用"] = f"{d_earned:.0f}/{d_max:.0f}"

    # ② 出来高・モメンタム (25点)
    v_earned, v_max = 0.0, 0.0
    if ps.get("vol_ratio") is not None:
        v_max += 15.0
        vr = ps["vol_ratio"]
        pts = 15.0 if vr >= 3.0 else (10.0 if vr >= 2.0 else (5.0 if vr >= 1.5 else 0.0))
        if not ps["is_bullish"]:
            pts *= 0.5
        v_earned += pts
    if ps.get("ret_5d") is not None and n225_ret5 is not None:
        v_max += 10.0
        rs = ps["ret_5d"] - n225_ret5
        if rs >= 5.0:
            v_earned += 10.0
        elif rs >= 2.0:
            v_earned += 7.0
        elif rs >= 0.0:
            v_earned += 4.0
    if v_max > 0:
        earned += v_earned
        max_p += v_max
        breakdown["出来高・勢い"] = f"{v_earned:.0f}/{v_max:.0f}"

    # ③ チャート・位置 (25点)
    c_earned, c_max = 0.0, 0.0
    if ps.get("ma5") is not None and ps.get("ma25") is not None:
        c_max += 15.0
        if ps.get("ma75") is not None and ps["close"] > ps["ma5"] > ps["ma25"] > ps["ma75"]:
            c_earned += 15.0
        elif ps["close"] > ps["ma25"] and (ps.get("ma25_slope") or 0) >= 0:
            c_earned += 10.0
        elif -3.0 <= (ps.get("bias_25") or -99) <= 2.0 and ps["is_bullish"]:
            c_earned += 12.0
    if ps.get("bias_25") is not None:
        c_max += 10.0
        b = ps["bias_25"]
        if 0.0 <= b <= 8.0:
            c_earned += 10.0
        elif -5.0 <= b < 0.0:
            c_earned += 7.0
        elif 8.0 < b <= 15.0:
            c_earned += 5.0
    if c_max > 0:
        earned += c_earned
        max_p += c_max
        breakdown["チャート・位置"] = f"{c_earned:.0f}/{c_max:.0f}"

    # ④ イベント・地合い (20点)
    e_earned, e_max = 0.0, 0.0
    vix = _to_float((index_info or {}).get("vix"))
    if vix is not None:
        e_max += 10.0
        if vix < 20.0:
            e_earned += 10.0
        elif vix < 25.0:
            e_earned += 5.0
        else:
            e_earned += 2.0

    # 決算アノマリーと優待アノマリーは重複防止のため高い方のみ採用
    cat_pts = None
    if earnings_anom and days_e is not None and 20 <= days_e <= 75:
        w = _to_float(earnings_anom.get("win_rate_2m")) or _to_float(earnings_anom.get("win_rate_1m"))
        if w is not None:
            cat_pts = 10.0 if w >= 0.7 else (6.0 if w >= 0.6 else 0.0)
    if benefit_anom and benefits:
        near_months = {today.month, (today.month % 12) + 1, ((today.month + 1) % 12) + 1}
        if any(b.get("record_month") in near_months for b in benefits):
            bw = _to_float(benefit_anom.get("win_rate_2m")) or _to_float(benefit_anom.get("win_rate_1m"))
            if bw is not None:
                b_pts = 8.0 if bw >= 0.7 else (4.0 if bw >= 0.6 else 0.0)
                cat_pts = max(cat_pts, b_pts) if cat_pts is not None else b_pts
    if cat_pts is not None:
        e_max += 10.0
        e_earned += cat_pts
    if e_max > 0:
        earned += e_earned
        max_p += e_max
        breakdown["地合い・イベント"] = f"{e_earned:.0f}/{e_max:.0f}"

    result = _finalize(earned, max_p, breakdown, ng, SHORT_CHECKLIST)
    # 増担保規制中は買い勢いが鈍りやすいため、短期スコアに警戒減点(-10点)を適用
    if result["score"] is not None and margin_regs:
        if any(r.get("regulation_type") == "増担保" for r in margin_regs):
            penalized = round(max(0.0, result["score"] - 10.0), 1)
            result["score"] = penalized
            result["rank"] = _get_rank(penalized, False)
            result["breakdown"]["増担保警戒"] = "-10"
    return result


def score_mid(
    company: dict,
    df_prices: pd.DataFrame,
    fundamental: dict = None,
    margin: dict = None,
    delisting_watches: list = None,
) -> dict:
    """中期モデル（数ヶ月〜1年・100点満点）を算出する"""
    ps = _calc_price_stats(df_prices)
    f = fundamental or {}
    ng = []

    opm = _to_float(f.get("operating_margin"))
    rg = _to_float(f.get("revenue_growth"))
    eg = _to_float(f.get("earnings_growth"))
    roe = _to_float(f.get("roe"))
    pe = _to_float(f.get("forward_pe")) or _to_float(f.get("trailing_pe"))
    t_pe = _to_float(f.get("trailing_pe"))
    pbr = _to_float(f.get("pbr"))
    mcap = _to_float(f.get("market_cap"))
    cr = _to_float(f.get("current_ratio"))
    dte = _to_float(f.get("debt_to_equity"))
    m_ratio = _to_float((margin or {}).get("margin_ratio"))

    # 足切り（NG条件）
    if company and company.get("status") not in (None, "ACTIVE"):
        ng.append("M-NG1: 上場廃止・非アクティブ")
    if delisting_watches:
        w_types = " / ".join(sorted({d.get("watch_type", "監視対象") for d in delisting_watches}))
        ng.append(f"M-NG0: 上場廃止ウォッチ該当（{w_types}）")
    if opm is not None and opm < 0:
        ng.append(f"M-NG2: 本業赤字（営業利益率{opm:.1f}%）")
    if rg is not None and rg < -10.0:
        ng.append(f"M-NG3: 大幅減収トレンド（売上成長率{rg:+.1f}%）")
    if ps.get("avg_vol_20") is not None and ps["avg_vol_20"] < 10000:
        ng.append("M-NG4: 流動性不足（20日平均出来高1万株未満）")
    if (t_pe is not None and t_pe > 50.0) or (pe is not None and pe < 0):
        ng.append("M-NG5: 極端な割高または赤字予想")

    if ng:
        return _finalize(0.0, 0.0, {}, ng, MID_CHECKLIST)

    earned, max_p = 0.0, 0.0
    breakdown = {}

    # ① 成長性 (25点)
    g_e, g_m = 0.0, 0.0
    if rg is not None:
        g_m += 15.0
        g_e += 15.0 if rg >= 20 else (12.0 if rg >= 10 else (7.0 if rg >= 5 else (3.0 if rg >= 0 else 0.0)))
    if eg is not None:
        g_m += 10.0
        g_e += 10.0 if eg >= 20 else (8.0 if eg >= 10 else (4.0 if eg >= 0 else 0.0))
    if g_m > 0:
        earned += g_e
        max_p += g_m
        breakdown["成長性"] = f"{g_e:.0f}/{g_m:.0f}"

    # ② 収益性・資本効率 (25点)
    p_e, p_m = 0.0, 0.0
    if opm is not None:
        p_m += 15.0
        p_e += 15.0 if opm >= 15 else (12.0 if opm >= 10 else (6.0 if opm >= 6 else (2.0 if opm >= 0 else 0.0)))
    if roe is not None:
        p_m += 10.0
        p_e += 10.0 if roe >= 15 else (8.0 if roe >= 10 else (5.0 if roe >= 8 else (2.0 if roe >= 5 else 0.0)))
    if p_m > 0:
        earned += p_e
        max_p += p_m
        breakdown["収益・資本効率"] = f"{p_e:.0f}/{p_m:.0f}"

    # ③ 割安度・伸び代 (25点)
    v_e, v_m = 0.0, 0.0
    if pe is not None and pe > 0:
        v_m += 10.0
        v_e += 10.0 if pe <= 10 else (8.0 if pe <= 12 else (6.0 if pe <= 15 else (4.0 if pe <= 20 else (1.0 if pe <= 30 else 0.0))))
    if pbr is not None and pbr > 0:
        v_m += 8.0
        v_e += 8.0 if pbr <= 1.0 else (6.0 if pbr <= 1.5 else (3.0 if pbr <= 2.5 else 0.0))
    if mcap is not None and mcap > 0:
        v_m += 7.0
        oku = mcap / 100_000_000.0
        v_e += 7.0 if oku <= 500 else (6.0 if oku <= 1500 else (5.0 if oku <= 3000 else (2.0 if oku <= 10000 else 1.0)))
    if v_m > 0:
        earned += v_e
        max_p += v_m
        breakdown["割安・伸び代"] = f"{v_e:.0f}/{v_m:.0f}"

    # ④ 安全性・需給 (15点)
    s_e, s_m = 0.0, 0.0
    if cr is not None:
        s_m += 5.0
        s_e += 5.0 if cr >= 2.0 else (3.0 if cr >= 1.2 else 0.0)
    if dte is not None:
        s_m += 3.0
        s_e += 3.0 if dte <= 50 else (1.5 if dte <= 100 else 0.0)
    if m_ratio is not None and m_ratio > 0:
        s_m += 7.0
        s_e += 7.0 if m_ratio <= 2.0 else (5.0 if m_ratio <= 5.0 else (2.0 if m_ratio <= 10.0 else 0.0))
    if s_m > 0:
        earned += s_e
        max_p += s_m
        breakdown["安全性・需給"] = f"{s_e:.1f}/{s_m:.0f}"

    # ⑤ トレンド・位置 (10点)
    t_e, t_m = 0.0, 0.0
    if ps.get("ma75") is not None and ps.get("ma25_slope") is not None:
        t_m += 6.0
        if ps["close"] > ps["ma75"] and ps["ma25_slope"] >= 0:
            t_e += 6.0
        elif ps["close"] > ps["ma25"] and ps["ma25_slope"] >= 0:
            t_e += 5.0
    pos = _calc_range_pos(ps.get("close"), f)
    if pos is not None:
        t_m += 4.0
        t_e += 4.0 if 0.2 <= pos <= 0.7 else (2.0 if 0.7 < pos <= 0.85 else 1.0)
    if t_m > 0:
        earned += t_e
        max_p += t_m
        breakdown["トレンド・位置"] = f"{t_e:.0f}/{t_m:.0f}"

    return _finalize(earned, max_p, breakdown, ng, MID_CHECKLIST)


def score_long(
    company: dict,
    df_prices: pd.DataFrame,
    fundamental: dict = None,
    benefits: list = None,
    delisting_watches: list = None,
) -> dict:
    """長期モデル（1年以上・100点満点）を算出する"""
    ps = _calc_price_stats(df_prices)
    f = fundamental or {}
    ng = []

    opm = _to_float(f.get("operating_margin"))
    rg = _to_float(f.get("revenue_growth"))
    roe = _to_float(f.get("roe"))
    pe = _to_float(f.get("trailing_pe"))
    pbr = _to_float(f.get("pbr"))
    mcap = _to_float(f.get("market_cap"))
    cr = _to_float(f.get("current_ratio"))
    dte = _to_float(f.get("debt_to_equity"))
    payout = _to_float(f.get("payout_ratio"))
    div_y = _to_float(f.get("dividend_yield"))
    if div_y is None:
        div_y = _to_float((company or {}).get("dividend_yield"))
    has_benefit = bool(benefits)

    # 足切り（NG条件）
    if company and company.get("status") not in (None, "ACTIVE"):
        ng.append("L-NG1: 上場廃止・非アクティブ")
    if delisting_watches:
        w_types = " / ".join(sorted({d.get("watch_type", "監視対象") for d in delisting_watches}))
        ng.append(f"L-NG0: 上場廃止ウォッチ該当（{w_types}）")
    if has_benefit and opm is not None and opm < 0 and (div_y is None or div_y <= 0):
        ng.append("L-NG2: 赤字・無配の優待罠")
    if payout is not None and payout > 100.0:
        ng.append(f"L-NG3: 配当性向100%超（{payout:.0f}%・減配リスク）")
    if (opm is not None and opm < -5.0) or (rg is not None and rg < -15.0):
        ng.append("L-NG4: 深刻な赤字・減収基調")

    if ng:
        return _finalize(0.0, 0.0, {}, ng, LONG_CHECKLIST)

    earned, max_p = 0.0, 0.0
    breakdown = {}

    # ① 配当・株主還元 (30点)
    r_e, r_m = 0.0, 0.0
    if div_y is not None:
        r_m += 20.0
        r_e += (
            20.0 if div_y >= 4.5 else
            17.0 if div_y >= 4.0 else
            14.0 if div_y >= 3.5 else
            10.0 if div_y >= 3.0 else
            5.0 if div_y >= 2.0 else
            (2.0 if div_y > 0 else 0.0)
        )
    # 優待有無＋最小単元資金効率（10点）
    r_m += 10.0
    if has_benefit:
        r_e += 5.0
        if any((b.get("min_shares") or 0) == 100 for b in benefits):
            r_e += 2.0
    close_v = ps.get("close")
    if close_v is not None:
        unit_cost = close_v * 100.0
        if unit_cost <= 150_000:
            r_e += 3.0
        elif unit_cost <= 250_000:
            r_e += 2.0
    earned += r_e
    max_p += r_m
    breakdown["配当・優待還元"] = f"{r_e:.0f}/{r_m:.0f}"

    # ② 配当余力・財務健全性 (25点)
    s_e, s_m = 0.0, 0.0
    if payout is not None and payout >= 0:
        s_m += 10.0
        if 20.0 <= payout <= 50.0:
            s_e += 10.0
        elif 0.0 <= payout < 20.0:
            s_e += 8.0
        elif 50.0 < payout <= 60.0:
            s_e += 7.0
        elif 60.0 < payout <= 80.0:
            s_e += 3.0
    if cr is not None:
        s_m += 5.0
        s_e += 5.0 if cr >= 2.0 else (3.0 if cr >= 1.5 else (1.0 if cr >= 1.0 else 0.0))
    if dte is not None:
        s_m += 5.0
        s_e += 5.0 if dte <= 50 else (3.0 if dte <= 100 else (1.0 if dte <= 150 else 0.0))
    if mcap is not None and mcap > 0:
        s_m += 5.0
        oku = mcap / 100_000_000.0
        s_e += 5.0 if oku >= 1000 else (3.0 if oku >= 300 else (1.0 if oku >= 100 else 0.0))
    if s_m > 0:
        earned += s_e
        max_p += s_m
        breakdown["余力・財務健全性"] = f"{s_e:.0f}/{s_m:.0f}"

    # ③ 割安度・安全域 (20点)
    v_e, v_m = 0.0, 0.0
    if pbr is not None and pbr > 0:
        v_m += 10.0
        v_e += 10.0 if pbr <= 0.8 else (8.0 if pbr <= 1.0 else (5.0 if pbr <= 1.5 else (2.0 if pbr <= 2.0 else 0.0)))
    if pe is not None and pe > 0 and pbr is not None and pbr > 0:
        v_m += 10.0
        mix = pe * pbr
        v_e += 10.0 if mix <= 10 else (8.0 if mix <= 15 else (4.0 if mix <= 22.5 else 0.0))
    if v_m > 0:
        earned += v_e
        max_p += v_m
        breakdown["割安・安全域"] = f"{v_e:.0f}/{v_m:.0f}"

    # ④ 持続的収益力 (15点)
    p_e, p_m = 0.0, 0.0
    if opm is not None:
        p_m += 8.0
        p_e += 8.0 if opm >= 10 else (5.0 if opm >= 6 else (2.0 if opm >= 3 else 0.0))
    if roe is not None:
        p_m += 7.0
        p_e += 7.0 if roe >= 10 else (5.0 if roe >= 8 else (2.0 if roe >= 5 else 0.0))
    if p_m > 0:
        earned += p_e
        max_p += p_m
        breakdown["持続的収益力"] = f"{p_e:.0f}/{p_m:.0f}"

    # ⑤ 買付タイミング・安値圏 (10点)
    pos = _calc_range_pos(close_v, f)
    if pos is not None:
        max_p += 10.0
        t_e = 10.0 if pos <= 0.3 else (7.0 if pos <= 0.5 else (4.0 if pos <= 0.75 else 1.0))
        earned += t_e
        breakdown["安値圏タイミング"] = f"{t_e:.0f}/10"

    return _finalize(earned, max_p, breakdown, ng, LONG_CHECKLIST)
