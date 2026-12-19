import datetime


def format_market_cap(market_cap) -> str:
    """時価総額（円）を日本語の兆・億円表記へ整形する"""
    if market_cap is None:
        return "-"
    try:
        val = float(market_cap)
    except (TypeError, ValueError):
        return "-"
    if val <= 0:
        return "-"
    oku = val / 100_000_000.0
    if oku >= 10000:
        cho = int(oku // 10000)
        rem_oku = int(oku % 10000)
        return f"{cho}兆{rem_oku:,}億円"
    return f"{oku:,.0f}億円"


def evaluate_red_flags(company: dict = None, fundamental: dict = None, latest_price: dict = None, margin: dict = None) -> list:
    """銘柄に潜む地雷・警戒要因（レッドフラッグ）を判定してリストで返す"""
    flags = []
    today = datetime.date.today()

    # 決算跨ぎリスクチェック（7日以内）
    if company and company.get("next_earnings_date"):
        try:
            e_date = datetime.date.fromisoformat(str(company["next_earnings_date"])[:10])
            days_left = (e_date - today).days
            if 0 <= days_left <= 7:
                flags.append(f"次回決算が{days_left}日後（{e_date}）：決算跨ぎによる急変動リスクに注意")
        except ValueError:
            pass

    # 本業の収益性チェック（営業利益率マイナス）
    if fundamental:
        op_margin = fundamental.get("operating_margin")
        if op_margin is not None and op_margin < 0:
            flags.append(f"営業利益率がマイナス（{op_margin:.1f}%）：本業が赤字基調の可能性")
        rev_growth = fundamental.get("revenue_growth")
        if rev_growth is not None and rev_growth < -10:
            flags.append(f"売上成長率が大幅マイナス（{rev_growth:+.1f}%）：減収トレンドに注意")

    # 流動性リスクチェック
    if latest_price:
        vol = latest_price.get("volume")
        if vol is not None and vol < 10000:
            flags.append(f"直近出来高が極小（{int(vol):,}株）：売買が成立しにくい流動性リスク")

    # 需給リスクチェック（信用倍率過大）
    if margin:
        ratio = margin.get("margin_ratio")
        if ratio is not None and ratio >= 20.0:
            flags.append(f"信用倍率が過大（{ratio:.1f}倍）：将来の返済売り圧力に注意")

    return flags


def _clip_score(val: float, low: float, high: float) -> float:
    """値を[low, high]の範囲で0〜100点に線形変換する"""
    if high == low:
        return 50.0
    score = (val - low) / (high - low) * 100.0
    return max(0.0, min(100.0, score))


def compute_multifactor_score(fundamental: dict = None, latest_price: dict = None, margin: dict = None) -> dict:
    """財務・割安・配当・需給から0〜100点の総合スコアと内訳を算出する"""
    sub_scores = {}

    # 1. 割安性スコア（PERとPBR）
    value_parts = []
    if fundamental:
        pe = fundamental.get("trailing_pe")
        if pe is not None and 0 < pe < 100:
            # PERが低いほど高評価（5倍→100点, 35倍→0点）
            value_parts.append(_clip_score(35.0 - pe, 0.0, 30.0))
        pbr = fundamental.get("pbr")
        if pbr is not None and pbr > 0:
            # PBRが低いほど高評価（0.5倍→100点, 4.0倍→0点）
            value_parts.append(_clip_score(4.0 - pbr, 0.0, 3.5))
    if value_parts:
        sub_scores["割安性"] = round(sum(value_parts) / len(value_parts), 1)

    # 2. 成長・収益性スコア（ROE・営業利益率・売上成長率）
    growth_parts = []
    if fundamental:
        roe = fundamental.get("roe")
        if roe is not None:
            growth_parts.append(_clip_score(roe, -5.0, 20.0))
        opm = fundamental.get("operating_margin")
        if opm is not None:
            growth_parts.append(_clip_score(opm, -5.0, 25.0))
        rg = fundamental.get("revenue_growth")
        if rg is not None:
            growth_parts.append(_clip_score(rg, -10.0, 25.0))
    if growth_parts:
        sub_scores["成長・収益"] = round(sum(growth_parts) / len(growth_parts), 1)

    # 3. 配当スコア
    if fundamental and fundamental.get("dividend_yield") is not None:
        dy = fundamental["dividend_yield"]
        if dy >= 0:
            sub_scores["配当"] = round(_clip_score(dy, 0.0, 5.5), 1)

    # 4. 需給スコア（信用倍率と買い残減少）
    demand_parts = []
    if margin:
        ratio = margin.get("margin_ratio")
        if ratio is not None and ratio > 0:
            # 倍率が低いほど踏み上げ・軽さの観点で高評価（0.5倍→100点, 15倍→0点）
            demand_parts.append(_clip_score(15.0 - ratio, 0.0, 14.5))
        chg = margin.get("margin_buy_volume_change")
        if chg is not None:
            # 買い残減少はプラス評価（-10万株→100点, +10万株→0点）
            demand_parts.append(_clip_score(-float(chg), -100000.0, 100000.0))
    if latest_price and latest_price.get("volume") is not None:
        vol = latest_price["volume"]
        demand_parts.append(_clip_score(float(vol), 5000.0, 500000.0))
    if demand_parts:
        sub_scores["需給"] = round(sum(demand_parts) / len(demand_parts), 1)

    if not sub_scores:
        return {"total": None, "breakdown": {}, "rank": "-"}

    total = round(sum(sub_scores.values()) / len(sub_scores), 1)
    if total >= 75:
        rank = "S"
    elif total >= 60:
        rank = "A"
    elif total >= 45:
        rank = "B"
    else:
        rank = "C"

    return {"total": total, "breakdown": sub_scores, "rank": rank}
