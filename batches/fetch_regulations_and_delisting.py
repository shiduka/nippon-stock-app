import argparse
import datetime
import io
import os
import re
import sys
from urllib.parse import urljoin
import pandas as pd
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from supabase import Client, create_client

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
}

JPX_SUPERVISION_URL = "https://www.jpx.co.jp/listing/market-alerts/supervision/index.html"
JPX_IMPROVEMENT_URL = "https://www.jpx.co.jp/listing/market-alerts/improvement-period/index.html"
JPX_MARGIN_REG_URL = "https://www.jpx.co.jp/markets/equities/margin-reg/index.html"
JSF_RESTRICTIVE_URL = "https://www.taisyaku.jp/restrictive.php"

TICKER_RE = re.compile(r"^(\d{4}|\d{3}[A-Z])$")
DATE_SLASH_RE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
RATE_PCT_RE = re.compile(r"(\d{2,3})\s*[%％]")


def get_supabase_client() -> Client:
    """Supabaseクライアントを初期化する"""
    load_dotenv()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError(".envにSUPABASE_URLまたはSUPABASE_KEYが設定されていません")
    return create_client(url, key)


def fetch_known_tickers(supabase: Client) -> set:
    """companiesテーブルに登録済みの全証券コードを取得する"""
    known = set()
    start = 0
    step = 1000
    while True:
        res = supabase.table("companies").select("ticker_symbol").range(start, start + step - 1).execute()
        if not res.data:
            break
        known.update(r["ticker_symbol"] for r in res.data)
        if len(res.data) < step:
            break
        start += step
    return known


def normalize_date(raw: str):
    """日付文字列をISO形式(YYYY-MM-DD)へ正規化する"""
    if not raw:
        return None
    m = DATE_SLASH_RE.search(str(raw))
    if not m:
        return None
    y, mo, d = m.groups()
    try:
        return datetime.date(int(y), int(mo), int(d)).isoformat()
    except ValueError:
        return None


def fetch_jpx_supervision() -> list:
    """JPX 監理銘柄（確認中・審査中）・整理銘柄を取得する"""
    print("\n[1/4] JPX 監理・整理銘柄一覧を取得中...")
    res = requests.get(JPX_SUPERVISION_URL, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.content, "html.parser")
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    records = []

    for table in soup.find_all("table"):
        heading = table.find_previous(["h2", "h3", "h4"])
        watch_type = heading.get_text(strip=True) if heading else "監理・整理銘柄"
        if not any(k in watch_type for k in ("監理", "整理")):
            continue

        for tr in table.find_all("tr")[1:]:
            cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cols) < 4:
                continue
            code = cols[2].strip().upper()
            if not TICKER_RE.match(code):
                continue
            d_iso = normalize_date(cols[0])
            market = cols[3].strip() if len(cols) > 3 else None
            note = cols[5].strip() if len(cols) > 5 and cols[5].strip() else None
            records.append(
                {
                    "ticker_symbol": code,
                    "watch_type": watch_type,
                    "designated_date": d_iso,
                    "market": market,
                    "status": "ACTIVE",
                    "note": note,
                    "updated_at": now_iso,
                }
            )

    print(f"  > 取得件数: {len(records)} 件")
    return records


def fetch_jpx_improvement_period() -> list:
    """JPX 上場維持基準の改善期間該当銘柄（Excel）を取得する"""
    print("\n[2/4] JPX 改善期間該当銘柄 (Excel) を取得中...")
    res = requests.get(JPX_IMPROVEMENT_URL, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.content, "html.parser")

    xlsx_url = None
    for a in soup.find_all("a", href=True):
        if a["href"].lower().endswith((".xlsx", ".xls")):
            xlsx_url = urljoin(JPX_IMPROVEMENT_URL, a["href"])
            break

    if not xlsx_url:
        print("  ! Excelリンクが見つかりませんでした。")
        return []

    print(f"  > Excel URL: {xlsx_url}")
    x_res = requests.get(xlsx_url, headers=HEADERS, timeout=30)
    x_res.raise_for_status()

    # ヘッダー行が数行下にある場合に対応して柔軟に検出
    raw_df = pd.read_excel(io.BytesIO(x_res.content), header=None)
    code_col = None
    market_col = None
    date_col = None
    note_col = None
    header_row = None

    for r_idx in range(min(15, len(raw_df))):
        row_vals = [str(v).strip() for v in raw_df.iloc[r_idx].tolist()]
        for c_idx, txt in enumerate(row_vals):
            if "コード" in txt:
                header_row = r_idx
                code_col = c_idx
            elif "市場" in txt:
                market_col = c_idx
            elif "開始" in txt or "日付" in txt or "公表" in txt:
                if date_col is None:
                    date_col = c_idx
            elif "基準" in txt or "未達" in txt or "備考" in txt:
                if note_col is None:
                    note_col = c_idx
        if header_row is not None:
            break

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    records = []
    if header_row is None or code_col is None:
        print("  ! Excelのヘッダー行を特定できませんでした。")
        return []

    for r_idx in range(header_row + 1, len(raw_df)):
        raw_code = str(raw_df.iat[r_idx, code_col]).strip().replace(".0", "").upper()
        if not TICKER_RE.match(raw_code):
            continue
        market = str(raw_df.iat[r_idx, market_col]).strip() if market_col is not None and pd.notna(raw_df.iat[r_idx, market_col]) else None
        d_raw = str(raw_df.iat[r_idx, date_col]).strip() if date_col is not None and pd.notna(raw_df.iat[r_idx, date_col]) else ""
        note = str(raw_df.iat[r_idx, note_col]).strip() if note_col is not None and pd.notna(raw_df.iat[r_idx, note_col]) else None
        records.append(
            {
                "ticker_symbol": raw_code,
                "watch_type": "改善期間該当",
                "designated_date": normalize_date(d_raw),
                "market": market,
                "status": "ACTIVE",
                "note": note,
                "updated_at": now_iso,
            }
        )

    print(f"  > 取得件数: {len(records)} 件")
    return records


def fetch_jpx_margin_regulations() -> list:
    """JPX 信用取引に関する規制等（増担保規制）を取得する"""
    print("\n[3/4] JPX 増担保規制一覧を取得中...")
    res = requests.get(JPX_MARGIN_REG_URL, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.content, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        print("  ! テーブルが見つかりませんでした。")
        return []

    records = []
    # Table 0 = 規制実施中
    for tr in tables[0].find_all("tr")[1:]:
        cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cols) < 4:
            continue
        code = cols[1].strip().upper()
        if not TICKER_RE.match(code):
            continue
        reg_date = normalize_date(cols[2]) or datetime.date.today().isoformat()
        detail = cols[3].strip()
        criteria = cols[4].strip() if len(cols) > 4 else ""
        m_rate = RATE_PCT_RE.search(detail)
        margin_rate = float(m_rate.group(1)) if m_rate else None
        reg_type = "増担保" if "委託保証金率" in detail or margin_rate is not None else "JPX規制"
        note = f"{detail} / {criteria}".strip(" /")
        records.append(
            {
                "ticker_symbol": code,
                "regulation_date": reg_date,
                "regulation_type": reg_type,
                "margin_rate": margin_rate,
                "source": "JPX",
                "status": "ACTIVE",
                "note": note,
            }
        )

    print(f"  > 取得件数: {len(records)} 件")
    return records


def fetch_jsf_restrictions() -> list:
    """日証金（JSF）貸借取引銘柄別制限措置等一覧を取得する"""
    print("\n[4/4] 日証金 貸借取引制限措置（売禁・注意喚起）を取得中...")
    res = requests.get(JSF_RESTRICTIVE_URL, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.content, "html.parser")
    table = soup.find("table")
    if not table:
        print("  ! テーブルが見つかりませんでした。")
        return []

    records = []
    for tr in table.find_all("tr")[1:]:
        cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cols) < 6:
            continue
        code = cols[1].strip().upper()
        if not TICKER_RE.match(code):
            continue
        measure = cols[3].strip()
        content = cols[4].strip()
        reg_date = normalize_date(cols[5]) or datetime.date.today().isoformat()

        # 種別を正規化
        if "解除" in measure or "解除" in content:
            status = "RELEASED"
            reg_type = "申込停止" if "申込停止" in measure else ("貸株注意喚起" if "注意喚起" in measure else measure)
        elif "申込停止" in measure:
            status = "ACTIVE"
            reg_type = "売禁" if "売" in content else "申込停止"
        elif "注意喚起" in measure:
            status = "ACTIVE"
            reg_type = "貸株注意喚起"
        else:
            status = "ACTIVE"
            reg_type = measure[:50] or "JSF制限"

        records.append(
            {
                "ticker_symbol": code,
                "regulation_date": reg_date,
                "regulation_type": reg_type,
                "margin_rate": None,
                "source": "JSF",
                "status": status,
                "note": f"{measure} ({content})".strip(),
            }
        )

    print(f"  > 取得件数: {len(records)} 件")
    return records


def dedupe_records(records: list, key_cols: tuple) -> list:
    """主キー重複を排除して後勝ちで返す"""
    deduped = {}
    for r in records:
        key = tuple(r.get(k) for k in key_cols)
        deduped[key] = r
    return list(deduped.values())


def upsert_in_chunks(supabase: Client, table: str, records: list, chunk_size: int = 500):
    """レコードを分割してSupabaseへupsertする"""
    saved = 0
    for i in range(0, len(records), chunk_size):
        chunk = records[i : i + chunk_size]
        supabase.table(table).upsert(chunk).execute()
        saved += len(chunk)
    return saved


def main():
    parser = argparse.ArgumentParser(description="JPX/日証金から売禁・増担保規制と上場廃止ウォッチを取得して保存する")
    parser.add_argument("--dry-run", action="store_true", help="DB保存せず取得結果サマリーのみ表示する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    print("=== 売禁・増担保規制 / 上場廃止ウォッチ 取得バッチ開始 ===")

    delist_raw = []
    reg_raw = []

    try:
        delist_raw.extend(fetch_jpx_supervision())
    except Exception as e:
        print(f"  ! JPX 監理・整理銘柄の取得エラー: {e}")

    try:
        delist_raw.extend(fetch_jpx_improvement_period())
    except Exception as e:
        print(f"  ! JPX 改善期間該当銘柄の取得エラー: {e}")

    try:
        reg_raw.extend(fetch_jpx_margin_regulations())
    except Exception as e:
        print(f"  ! JPX 増担保規制の取得エラー: {e}")

    try:
        reg_raw.extend(fetch_jsf_restrictions())
    except Exception as e:
        print(f"  ! 日証金 制限措置の取得エラー: {e}")

    delist_records = dedupe_records(delist_raw, ("ticker_symbol", "watch_type"))
    reg_records = dedupe_records(reg_raw, ("ticker_symbol", "regulation_date", "regulation_type"))

    print(f"\n集計(重複排除後): 上場廃止ウォッチ={len(delist_records)} 件 / 売禁・増担保規制={len(reg_records)} 件")

    if args.dry_run:
        print("\n=== DRY-RUN サンプル ===")
        for r in delist_records[:5]:
            print("  [delist]", r)
        for r in reg_records[:5]:
            print("  [reg]   ", r)
        return

    supabase = get_supabase_client()
    known_tickers = fetch_known_tickers(supabase)

    valid_delist = [r for r in delist_records if r["ticker_symbol"] in known_tickers]
    valid_reg = [r for r in reg_records if r["ticker_symbol"] in known_tickers]
    print(f"companies照合後: 上場廃止ウォッチ={len(valid_delist)} 件 / 売禁・増担保規制={len(valid_reg)} 件")

    if valid_delist:
        saved_d = upsert_in_chunks(supabase, "delisting_watches", valid_delist)
        print(f"  * delisting_watches 保存完了: {saved_d} 件")
    if valid_reg:
        saved_r = upsert_in_chunks(supabase, "margin_regulations", valid_reg)
        print(f"  * margin_regulations 保存完了: {saved_r} 件")

    print("\n* すべての取得・保存処理が完了しました！")


if __name__ == "__main__":
    main()
