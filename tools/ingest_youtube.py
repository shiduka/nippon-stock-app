import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path
import requests
import yt_dlp
from youtube_transcript_api import YouTubeTranscriptApi

# デフォルトのGoogleドライブ専用フォルダ
DEFAULT_GDRIVE_ROOT = r"G:\マイドライブ\_投資"
OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
MAX_TRANSCRIPT_CHARS = 12000

# 1次レッドフラグ検知用キーワード（決定論的チェック）
RED_FLAG_KEYWORDS = [
    ("公式LINE", "line_redirect"),
    ("LINE登録", "line_redirect"),
    ("LINE追加", "line_redirect"),
    ("ライン登録", "line_redirect"),
    ("lin.ee/", "line_redirect"),
    ("オープンチャット", "external_group"),
    ("オプチャ", "external_group"),
    ("DMください", "dm_redirect"),
    ("DMで", "dm_redirect"),
    ("100%勝てる", "exaggerated_claim"),
    ("100％勝てる", "exaggerated_claim"),
    ("絶対上がる", "exaggerated_claim"),
    ("絶対に上がる", "exaggerated_claim"),
    ("確実に儲かる", "exaggerated_claim"),
    ("元本保証", "exaggerated_claim"),
    ("月利", "exaggerated_claim"),
    ("必ず儲かる", "exaggerated_claim"),
    ("海外FX", "unregulated_risk"),
    ("バイナリーオプション", "unregulated_risk"),
]

# 既処理としてみなすinbox行の先頭ラベル
PROCESSED_MARKERS = ("[完了", "[隔離", "[対象外", "[登録済", "[スキップ")


def get_paths():
    """Googleドライブ配下の入出力パスをまとめて返す"""
    root = Path(os.environ.get("INVEST_GDRIVE_ROOT", DEFAULT_GDRIVE_ROOT))
    return {
        "root": root,
        "holdings": root / r"04_ポートフォリオ・投資記録\holdings.json",
        "inbox": root / r"02_外部ナレッジ\inbox\後で要約するもの.txt",
        "summaries": root / r"02_外部ナレッジ\summaries",
        "quarantine": root / r"02_外部ナレッジ\quarantine",
        "structured_log": root / r"02_外部ナレッジ\structured\youtube_knowledge_log.jsonl",
    }


def extract_video_id(url: str):
    """通常動画・Shorts・youtu.beのURLから11文字のvideo_idを抽出する"""
    patterns = [
        r"(?:youtube\.com/watch\?.*?v=)([A-Za-z0-9_-]{11})",
        r"(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
        r"(?:youtu\.be/)([A-Za-z0-9_-]{11})",
        r"(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def sanitize_filename(text: str, max_len: int = 40) -> str:
    """Windowsファイル名として使えない文字を除去・整形する"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(text)).strip(" ._")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


def load_processed_video_ids(log_path: Path) -> set:
    """構造化ログから既処理のvideo_id集合を読み込む"""
    processed = set()
    if not log_path.exists():
        return processed
    with open(log_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                vid = obj.get("video_id")
                if vid:
                    processed.add(vid)
            except json.JSONDecodeError:
                continue
    return processed


def load_holdings(holdings_path: Path) -> list:
    """holdings.jsonから現在保有銘柄リストを読み込む"""
    if not holdings_path.exists():
        return []
    try:
        data = json.loads(holdings_path.read_text(encoding="utf-8"))
        return data.get("holdings", [])
    except Exception:
        return []


def fetch_video_metadata(url: str) -> dict:
    """yt_dlpを使って動画メタデータを取得する（動画本体はダウンロードしない）"""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    upload_raw = str(info.get("upload_date") or "")
    if len(upload_raw) == 8 and upload_raw.isdigit():
        upload_date = f"{upload_raw[:4]}-{upload_raw[4:6]}-{upload_raw[6:8]}"
    else:
        upload_date = datetime.date.today().isoformat()

    is_shorts = "/shorts/" in url or (info.get("duration") is not None and info.get("duration") <= 61)
    return {
        "title": info.get("title") or "",
        "channel": info.get("channel") or info.get("uploader") or "unknown",
        "channel_url": info.get("channel_url") or info.get("uploader_url") or "",
        "upload_date": upload_date,
        "duration_sec": info.get("duration"),
        "description": info.get("description") or "",
        "is_shorts": bool(is_shorts),
        "webpage_url": info.get("webpage_url") or url,
    }


def fetch_transcript(video_id: str) -> tuple:
    """youtube_transcript_api（v1系・旧API両対応）で字幕テキストを取得する"""
    raw_items = None
    lang_used = None

    # v1系インスタンスAPIを優先して試行
    try:
        api = YouTubeTranscriptApi()
        fetched = api.fetch(video_id, languages=["ja", "en"])
        raw_items = list(fetched)
        lang_used = getattr(fetched, "language_code", "ja/en")
    except TypeError:
        pass
    except Exception:
        raw_items = None

    # 旧バージョン（クラスメソッドAPI）へのフォールバック
    if raw_items is None and hasattr(YouTubeTranscriptApi, "get_transcript"):
        try:
            raw_items = YouTubeTranscriptApi.get_transcript(video_id, languages=["ja", "en"])
            lang_used = "ja/en"
        except Exception:
            raw_items = None

    if not raw_items:
        return "", None

    texts = []
    for item in raw_items:
        if isinstance(item, dict):
            t = item.get("text", "")
        else:
            t = getattr(item, "text", "")
        t = t.replace("\n", " ").strip()
        if t:
            texts.append(t)

    full_text = " ".join(texts)
    if len(full_text) > MAX_TRANSCRIPT_CHARS:
        full_text = full_text[:MAX_TRANSCRIPT_CHARS] + "...(以下略)"
    return full_text, lang_used


def detect_red_flags(title: str, description: str, transcript: str) -> list:
    """タイトル・概要欄・字幕から危険キーワードを1次検知する"""
    combined = f"{title}\n{description}\n{transcript}"
    combined_lower = combined.lower()
    detected = []
    seen = set()

    for keyword, category in RED_FLAG_KEYWORDS:
        if keyword.lower() in combined_lower and keyword not in seen:
            seen.add(keyword)
            detected.append({"keyword": keyword, "category": category})
    return detected


def build_llm_prompt(meta: dict, transcript: str, red_flags: list, holdings: list) -> str:
    """ローカルAIへ渡す構造化解析プロンプトを作成する"""
    holdings_text = (
        "\n".join(
            f"- {h.get('ticker_symbol')} {h.get('company_name')} ({h.get('strategy', '')})"
            for h in holdings
        )
        if holdings
        else "（登録なし）"
    )
    red_flags_text = (
        "\n".join(f"- {rf['keyword']} ({rf['category']})" for rf in red_flags)
        if red_flags
        else "（1次検出なし）"
    )
    desc_trimmed = meta["description"][:1500]
    transcript_block = transcript if transcript else "（字幕が取得できませんでした。タイトルと概要欄のみで判定してください）"

    return f"""あなたは日本株投資の情報アナリスト兼ファクトチェッカーです。
以下のYouTube動画情報と字幕を分析し、必ず指定したJSON形式のみで回答してください（説明文やMarkdown装飾は禁止）。

【重要な分析ルール（厳守）】
1. **字幕本文を最優先する**: タイトルと【字幕テキスト】の内容を根拠に要約すること。【概要欄】にある別動画のリンク・SNS宣伝・関連トピックは要約対象に含めないこと。
2. **安全判定（safety_level）の厳格な基準**:
   - `level3_clean`（健全）: 一般的な投資解説・決算分析・トレード手法・**視聴者に対する注意喚起／詐欺広告への警鐘／リスク警告**はすべて健全（`level3_clean`）とする。
   - `level2_caution`（要警戒）: 動画**自身**が外部グループ・LINE・DM等へ誘導している、または非現実的な儲け煽り（「必ず儲かる」等）や明らかな事実誤認を含む場合のみ指定する。
   - `level1_scam`（隔離）: 詐欺・悪質な外部誘導・無登録商材への勧誘が主目的の場合のみ指定する。
3. **該当なしの場合は空配列**: 言及がない項目でダミー行を作らないこと。
   - 具体的な企業名が出ていない場合、`mentioned_stocks` は `[]` にする。
   - 具体的な投資条件・ルールが出ていない場合、`screening_rules` は `[]` にする。
4. **要点とリスクの重複禁止**: `core_takeaways`（学び・結論）と `risk_warnings`（注意点・弱点）に同じ文を繰り返さないこと。

【動画メタデータ】
- タイトル: {meta['title']}
- チャンネル: {meta['channel']}
- 公開日: {meta['upload_date']}
- 形式: {'Shorts' if meta['is_shorts'] else '通常動画'}
- URL: {meta['webpage_url']}

【Pythonによる1次レッドフラグ検出結果】
{red_flags_text}

【ユーザーの現在保有銘柄】
{holdings_text}

【概要欄（参考・宣伝リンクは無視）】
{desc_trimmed}

【字幕テキスト（最優先）】
{transcript_block}

【出力JSONスキーマ（全キー必須・値は日本語で記述）】
{{
  "is_investment_related": true または false（純粋なエンタメ・育児・料理等で投資・経済・ビジネス・社会トレンドに全く関係ない場合のみfalse）,
  "safety_level": "level1_scam" または "level2_caution" または "level3_clean",
  "safety_reason": "安全判定の根拠を1〜2文で（注意喚起・リスク説明のみなら健全と記載）",
  "theme_short": "ファイル名に使える短いテーマ名（20文字以内、記号なし）",
  "investment_rating": "例: 買い検討 / 様子見 / 短期向き / スクリーニング推奨 / 要警戒・詐欺疑い / 情報収集のみ",
  "market_overview": "動画で語られている相場環境やマクロ概況（なければ「言及なし」）",
  "mentioned_stocks": [
    {{"ticker": "証券コード（不明なら空文字）", "name": "具体的な社名（空文字禁止）", "stance": "強気/弱気/中立/注意", "reason": "言及理由"}}
  ],
  "screening_rules": [
    {{"strategy_category": "長期優待高配当/ファンダ成長/短期需給/地雷回避/その他", "condition": "具体的な数値条件やルール（「言及なし」禁止）", "rationale": "根拠"}}
  ],
  "risk_warnings": ["注意点・リスク・初心者の落とし穴のリスト（core_takeawaysと重複させない）"],
  "core_takeaways": ["核心メッセージ・要点のリスト（3〜5点）"],
  "holdings_impact": "ユーザー保有銘柄への影響や示唆（なければ「特段の言及なし」）",
  "glossary": [
    {{"term": "専門用語・独自用語", "explanation": "わかりやすい解説"}}
  ]
}}"""


def analyze_with_ollama(prompt: str, model: str, timeout: int = 180) -> dict:
    """ローカルOllama（/api/chat, JSONモード）で解析結果を取得する"""
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "あなたは厳格な投資アナリストです。出力は必ず有効なJSONオブジェクトのみにしてください。",
            },
            {"role": "user", "content": prompt},
        ],
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.1},
    }
    res = requests.post(OLLAMA_CHAT_URL, json=payload, timeout=timeout)
    res.raise_for_status()
    content = res.json()["message"]["content"]
    return json.loads(content)


def apply_safety_guard(analysis: dict, red_flags: list) -> dict:
    """1次レッドフラグが明確な外部誘導・誇大表現を含む場合に安全レベルを下回らせない"""
    if not red_flags:
        return analysis

    strong_cats = {"line_redirect", "external_group", "dm_redirect", "exaggerated_claim", "unregulated_risk"}
    hit_strong = [rf for rf in red_flags if rf["category"] in strong_cats]
    if hit_strong and analysis.get("safety_level") == "level3_clean":
        kws = ", ".join(rf["keyword"] for rf in hit_strong)
        analysis["safety_level"] = "level2_caution"
        prev_reason = analysis.get("safety_reason", "")
        analysis["safety_reason"] = f"【Python安全ガード】危険キーワード検出({kws})のため要警戒に引き上げ。{prev_reason}"
    return analysis


def sanitize_analysis(analysis: dict) -> dict:
    """LLM出力から空欄のダミー銘柄行・「言及なし」ルール行・重複項目を除去する"""
    empty_words = {"", "言及なし", "なし", "該当なし", "不明", "特になし", "特段の言及なし", "none", "null"}

    # 社名が空・無効な銘柄行を除外
    raw_stocks = analysis.get("mentioned_stocks") or []
    clean_stocks = []
    for s in raw_stocks:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if name.lower() in empty_words:
            continue
        clean_stocks.append(s)
    analysis["mentioned_stocks"] = clean_stocks

    # 条件が空・「言及なし」のルール行を除外
    raw_rules = analysis.get("screening_rules") or []
    clean_rules = []
    for r in raw_rules:
        if not isinstance(r, dict):
            continue
        cond = str(r.get("condition") or "").strip()
        if cond.lower() in empty_words:
            continue
        clean_rules.append(r)
    analysis["screening_rules"] = clean_rules

    # core_takeaways と risk_warnings の完全一致重複を除去
    takeaways = [str(x).strip() for x in (analysis.get("core_takeaways") or []) if str(x).strip()]
    takeaway_set = set(takeaways)
    risks = [
        str(x).strip()
        for x in (analysis.get("risk_warnings") or [])
        if str(x).strip() and str(x).strip() not in takeaway_set
    ]
    analysis["core_takeaways"] = takeaways
    analysis["risk_warnings"] = risks

    # 用語が空のglossary行を除外
    raw_glossary = analysis.get("glossary") or []
    analysis["glossary"] = [
        g for g in raw_glossary
        if isinstance(g, dict) and str(g.get("term") or "").strip().lower() not in empty_words
    ]

    # 健全(level3_clean)なのにinvestment_ratingが「詐欺/要警戒」になっている矛盾を補正
    rating = str(analysis.get("investment_rating") or "")
    if analysis.get("safety_level") == "level3_clean" and ("詐欺" in rating or "要警戒" in rating):
        analysis["investment_rating"] = "情報収集のみ"
    return analysis


def render_markdown(meta: dict, video_id: str, analysis: dict, red_flags: list) -> str:
    """解析結果から仕様書準拠のMarkdownレポートを生成する"""
    safety = analysis.get("safety_level", "level3_clean")
    lines = []

    if safety == "level1_scam":
        lines.append("> [!CAUTION]")
        lines.append("> **詐欺・不当勧誘への警戒アラート（隔離保存）**")
        lines.append(f"> 判定理由: {analysis.get('safety_reason', '')}")
        lines.append("> ※スクリーニング条件マスターおよびアプリ自動判定ルールには**絶対に反映しないこと**。")
        lines.append("")
    elif safety == "level2_caution":
        lines.append("> [!CAUTION]")
        lines.append("> **要警戒・ファクトチェック注記**")
        lines.append(f"> 判定理由: {analysis.get('safety_reason', '')}")
        if red_flags:
            kws = ", ".join(rf["keyword"] for rf in red_flags)
            lines.append(f"> 1次検出キーワード: `{kws}`")
        lines.append("")

    lines.append(f"# {meta['title']}")
    lines.append("")
    lines.append("## 1. 動画基本情報")
    lines.append(f"- **チャンネル**: {meta['channel']} ({meta['channel_url']})")
    lines.append(f"- **動画URL**: {meta['webpage_url']} (`{video_id}`)")
    lines.append(f"- **区分**: {'YouTube Shorts' if meta['is_shorts'] else '通常動画'}")
    lines.append(f"- **公開日**: {meta['upload_date']}")
    lines.append(f"- **安全判定**: `{safety}`（{analysis.get('safety_reason', '')}）")
    lines.append(f"- **投資評価**: {analysis.get('investment_rating', '情報収集のみ')}")
    lines.append("")

    lines.append("## 2. 全体相場環境・マクロ概況")
    lines.append(str(analysis.get("market_overview", "言及なし")))
    lines.append("")

    lines.append("## 3. 登場銘柄")
    stocks = analysis.get("mentioned_stocks") or []
    if stocks:
        lines.append("| コード | 銘柄名 | スタンス | 理由 |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for s in stocks:
            lines.append(
                f"| {s.get('ticker', '')} | {s.get('name', '')} | {s.get('stance', '')} | {s.get('reason', '')} |"
            )
    else:
        lines.append("- 個別銘柄の明確な言及なし")
    lines.append("")

    lines.append("## 4. スクリーニング条件・戦略ルール候補")
    rules = analysis.get("screening_rules") or []
    if rules and safety != "level1_scam":
        for r in rules:
            lines.append(f"- **[{r.get('strategy_category', 'その他')}]** {r.get('condition', '')}")
            if r.get("rationale"):
                lines.append(f"  - 根拠: {r.get('rationale')}")
    elif safety == "level1_scam":
        lines.append("- 隔離対象のため抽出ルールは採用禁止")
    else:
        lines.append("- 該当なし")
    lines.append("")

    lines.append("## 5. 核心メッセージ・要点")
    for item in analysis.get("core_takeaways") or []:
        lines.append(f"- {item}")
    lines.append("")

    lines.append("## 6. 注意事項・リスク")
    for item in analysis.get("risk_warnings") or []:
        lines.append(f"- {item}")
    lines.append("")

    lines.append("## 7. 保有銘柄（SBG・SB・パナHD等）への示唆")
    lines.append(str(analysis.get("holdings_impact", "特段の言及なし")))
    lines.append("")

    glossary = analysis.get("glossary") or []
    if glossary:
        lines.append("## 8. 用語解説")
        for g in glossary:
            lines.append(f"- **{g.get('term', '')}**: {g.get('explanation', '')}")
        lines.append("")

    lines.append("---")
    lines.append(f"*自動生成日時: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (ローカルAI処理)*")
    return "\n".join(lines) + "\n"


def process_url(url: str, model: str, paths: dict, holdings: list, processed_ids: set, dry_run: bool = False, force: bool = False) -> dict:
    """単一URLを解析し、必要に応じてファイル保存とJSONL追記を行う"""
    video_id = extract_video_id(url)
    if not video_id:
        print(f"! スキップ: YouTube video_id を抽出できませんでした -> {url}")
        return {"status": "invalid_url", "url": url}

    if not force and video_id in processed_ids:
        print(f"- スキップ (既処理): {video_id} ({url})")
        return {"status": "duplicate", "video_id": video_id, "url": url}

    print(f"\n> 処理開始: {url} (video_id={video_id})")
    meta = fetch_video_metadata(url)
    print(f"  - タイトル: {meta['title']}")
    print(f"  - チャンネル: {meta['channel']} / 公開日: {meta['upload_date']}")

    transcript, lang = fetch_transcript(video_id)
    print(f"  - 字幕取得: {len(transcript)} 文字 (lang={lang})")

    red_flags = detect_red_flags(meta["title"], meta["description"], transcript)
    if red_flags:
        print(f"  ! 1次レッドフラグ検出: {[rf['keyword'] for rf in red_flags]}")

    prompt = build_llm_prompt(meta, transcript, red_flags, holdings)
    print(f"  - ローカルAI ({model}) で構造化解析中...")
    analysis = analyze_with_ollama(prompt, model=model)
    analysis = sanitize_analysis(analysis)
    analysis = apply_safety_guard(analysis, red_flags)

    is_related = bool(analysis.get("is_investment_related", True))
    safety = analysis.get("safety_level", "level3_clean")
    theme = sanitize_filename(analysis.get("theme_short") or meta["title"], max_len=25)
    channel_safe = sanitize_filename(meta["channel"], max_len=20)

    record = {
        "processed_at": datetime.datetime.now().isoformat(),
        "video_id": video_id,
        "url": meta["webpage_url"],
        "channel": meta["channel"],
        "channel_url": meta["channel_url"],
        "title": meta["title"],
        "upload_date": meta["upload_date"],
        "is_shorts": meta["is_shorts"],
        "transcript_chars": len(transcript),
        "red_flags": red_flags,
        "model": model,
        "analysis": analysis,
        "output_file": None,
    }

    if dry_run:
        print("\n=== DRY-RUN 解析結果 JSON ===")
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return {"status": "dry_run", "video_id": video_id, "record": record}

    # 保存先決定とMarkdown書き出し
    out_file = None
    label = "[完了]"
    if not is_related:
        label = "[対象外]"
        print("  - 投資・経済と無関係と判定されたため、Markdown保存を見送ります。")
    elif safety == "level1_scam":
        label = "[隔離]"
        paths["quarantine"].mkdir(parents=True, exist_ok=True)
        out_file = paths["quarantine"] / f"{meta['upload_date']}_【警戒・詐欺疑い】{channel_safe}_{theme}.md"
        out_file.write_text(render_markdown(meta, video_id, analysis, red_flags), encoding="utf-8")
        print(f"  ! 隔離保存完了: {out_file}")
    elif safety == "level2_caution":
        label = "[完了(要警戒)]"
        paths["summaries"].mkdir(parents=True, exist_ok=True)
        out_file = paths["summaries"] / f"{meta['upload_date']}_{channel_safe}_【要警戒】{theme}.md"
        out_file.write_text(render_markdown(meta, video_id, analysis, red_flags), encoding="utf-8")
        print(f"  ! 要警戒注記付き保存完了: {out_file}")
    else:
        label = "[完了]"
        paths["summaries"].mkdir(parents=True, exist_ok=True)
        out_file = paths["summaries"] / f"{meta['upload_date']}_{channel_safe}_{theme}.md"
        out_file.write_text(render_markdown(meta, video_id, analysis, red_flags), encoding="utf-8")
        print(f"  * 保存完了: {out_file}")

    record["output_file"] = str(out_file) if out_file else None
    paths["structured_log"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["structured_log"], "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    processed_ids.add(video_id)

    return {"status": "ok", "label": label, "video_id": video_id, "output_file": record["output_file"]}


def process_inbox(model: str, paths: dict, holdings: list, processed_ids: set, dry_run: bool = False, force: bool = False, limit: int = None):
    """inboxテキスト内の未処理URLを順次処理し、行頭にステータスラベルを追記する"""
    inbox_path = paths["inbox"]
    if not inbox_path.exists():
        print(f"! inboxファイルが見つかりません: {inbox_path}")
        return

    lines = inbox_path.read_text(encoding="utf-8").splitlines()
    new_lines = []
    processed_count = 0

    for line in lines:
        stripped = line.strip()
        if not stripped or "http" not in stripped:
            new_lines.append(line)
            continue
        if any(stripped.startswith(marker) for marker in PROCESSED_MARKERS):
            new_lines.append(line)
            continue
        if limit is not None and processed_count >= limit:
            new_lines.append(line)
            continue

        m = re.search(r"(https?://\S+)", stripped)
        if not m:
            new_lines.append(line)
            continue
        url = m.group(1)

        try:
            res = process_url(url, model, paths, holdings, processed_ids, dry_run=dry_run, force=force)
            processed_count += 1
            if not dry_run:
                if res["status"] == "duplicate":
                    new_lines.append(f"[完了(重複)] {stripped}")
                elif res["status"] == "ok":
                    new_lines.append(f"{res['label']} {stripped}")
                else:
                    new_lines.append(line)
            else:
                new_lines.append(line)
        except Exception as e:
            print(f"  ! エラー ({url}): {e}")
            new_lines.append(line)

    if not dry_run and processed_count > 0:
        inbox_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        print(f"\n* inbox更新完了: {processed_count} 件処理しました。")
    elif processed_count == 0:
        print("\n- inboxに未処理URLはありませんでした。")


def main():
    parser = argparse.ArgumentParser(description="ローカルAI(Ollama)を使ってYouTube動画を自動要約・判定・隔離保存する")
    parser.add_argument("--url", action="append", help="処理するYouTube URL（複数指定可）")
    parser.add_argument("--inbox", action="store_true", help="inboxテキスト内の未処理URLを一括処理する")
    parser.add_argument("--limit", type=int, default=None, help="inbox処理時の1回あたりの最大件数")
    parser.add_argument("--model", type=str, default="qwen2.5:7b", help="Ollamaモデル名 (デフォルト: qwen2.5:7b)")
    parser.add_argument("--dry-run", action="store_true", help="保存せず解析結果JSONのみ標準出力に表示する")
    parser.add_argument("--force", action="store_true", help="既処理video_idでも強制的に再処理する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    if not args.url and not args.inbox:
        parser.error("--url または --inbox のいずれかを指定してください。")

    paths = get_paths()
    holdings = load_holdings(paths["holdings"])
    processed_ids = load_processed_video_ids(paths["structured_log"])

    if args.url:
        for u in args.url:
            process_url(u, args.model, paths, holdings, processed_ids, dry_run=args.dry_run, force=args.force)

    if args.inbox:
        process_inbox(args.model, paths, holdings, processed_ids, dry_run=args.dry_run, force=args.force, limit=args.limit)


if __name__ == "__main__":
    main()
