import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path
from ingest_youtube import (
    DEFAULT_GDRIVE_ROOT,
    MAX_TRANSCRIPT_CHARS,
    analyze_with_ollama,
    apply_safety_guard,
    detect_red_flags,
    load_holdings,
    sanitize_analysis,
    sanitize_filename,
)

# 対象とする音声・テキスト拡張子
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".mp4", ".wma"}
TEXT_EXTS = {".txt", ".md"}

# ファイル名から日付を推測するパターン（YYYYMMDD または YYYY-MM-DD）
DATE_PATTERN = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def get_paths() -> dict:
    """音声・文字起こし取込で使う各パスを返す"""
    root = Path(os.environ.get("INVEST_GDRIVE_ROOT", DEFAULT_GDRIVE_ROOT))
    radiko_dir = root / r"02_外部ナレッジ\inbox\radiko"
    return {
        "root": root,
        "radiko_inbox": radiko_dir,
        "radiko_done": radiko_dir / "done",
        "holdings": root / r"04_ポートフォリオ・投資記録\holdings.json",
        "summaries": root / r"02_外部ナレッジ\summaries",
        "quarantine": root / r"02_外部ナレッジ\quarantine",
        "transcripts": root / r"02_外部ナレッジ\structured\transcripts",
        "structured_log": root / r"02_外部ナレッジ\structured\audio_knowledge_log.jsonl",
    }


def guess_date_from_file(path: Path) -> str:
    """ファイル名から日付を抽出し、なければ更新日(YYYY-MM-DD)を返す"""
    m = DATE_PATTERN.search(path.stem)
    if m:
        y, mo, d = m.groups()
        try:
            return datetime.date(int(y), int(mo), int(d)).isoformat()
        except ValueError:
            pass
    return datetime.date.fromtimestamp(path.stat().st_mtime).isoformat()


def load_whisper_model(model_name: str):
    """faster-whisperモデルを読み込む（CUDA失敗時はCPUへ自動フォールバック）"""
    from faster_whisper import WhisperModel

    try:
        print(f"  - Whisperモデル '{model_name}' をGPU (CUDA/float16) で読み込み中...")
        return WhisperModel(model_name, device="cuda", compute_type="float16"), "cuda"
    except Exception as e:
        print(f"  ! GPU読み込み不可のためCPU (int8) に切り替えます: {e}")
        return WhisperModel(model_name, device="cpu", compute_type="int8"), "cpu"


def transcribe_audio(model, audio_path: Path) -> str:
    """音声ファイルを日本語前提で文字起こしして結合テキストを返す"""
    segments, info = model.transcribe(
        str(audio_path),
        language="ja",
        vad_filter=True,
        beam_size=5,
    )
    print(f"  - 音声長さ: {info.duration:.1f}秒 / 検出言語: {info.language}")
    texts = []
    for seg in segments:
        t = (seg.text or "").strip()
        if t:
            texts.append(t)
    return " ".join(texts)


def build_audio_prompt(source_name: str, rec_date: str, transcript: str, red_flags: list, holdings: list) -> str:
    """ラジオ・音声文字起こし向けのローカルAI構造化プロンプトを作成する"""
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
    trimmed = transcript[:MAX_TRANSCRIPT_CHARS]
    if len(transcript) > MAX_TRANSCRIPT_CHARS:
        trimmed += "...(以下略)"

    return f"""あなたは日本株投資の情報アナリスト兼ファクトチェッカーです。
以下のラジオ・音声の文字起こしテキストを分析し、必ず指定したJSON形式のみで回答してください（説明文やMarkdown装飾は禁止）。

【重要な分析ルール（厳守）】
1. **文字起こし本文を忠実に要約する**: ラジオ特有のCM・番組挨拶・雑談は除外し、相場・経済・銘柄・投資手法に関する内容だけを抽出すること。
2. **安全判定（safety_level）の厳格な基準**:
   - `level3_clean`（健全）: 一般的な相場解説・経済ニュース・投資教育・視聴者への注意喚起はすべて健全とする。
   - `level2_caution`（要警戒）: 外部LINE誘導や非現実的な儲け煽りがある場合のみ指定する。
   - `level1_scam`（隔離）: 詐欺・悪質勧誘が主目的の場合のみ指定する。
3. **該当なしの場合は空配列**: 具体的な企業名が出ていなければ `mentioned_stocks` は `[]`、具体的な投資条件がなければ `screening_rules` は `[]` にする。
4. **要点とリスクの重複禁止**: `core_takeaways` と `risk_warnings` に同じ文を繰り返さないこと。

【音声ソース情報】
- ファイル名: {source_name}
- 録音/作成日: {rec_date}

【Pythonによる1次レッドフラグ検出結果】
{red_flags_text}

【ユーザーの現在保有銘柄】
{holdings_text}

【文字起こしテキスト】
{trimmed}

【出力JSONスキーマ（全キー必須・値は日本語で記述）】
{{
  "is_investment_related": true または false,
  "safety_level": "level1_scam" または "level2_caution" または "level3_clean",
  "safety_reason": "安全判定の根拠を1〜2文で",
  "theme_short": "ファイル名に使える短いテーマ名（20文字以内、記号なし）",
  "investment_rating": "例: 買い検討 / 様子見 / 情報収集のみ / スクリーニング推奨 / 要警戒・詐欺疑い",
  "market_overview": "語られている相場環境やマクロ概況（なければ「言及なし」）",
  "mentioned_stocks": [
    {{"ticker": "証券コード（不明なら空文字）", "name": "具体的な社名（空文字禁止）", "stance": "強気/弱気/中立/注意", "reason": "言及理由"}}
  ],
  "screening_rules": [
    {{"strategy_category": "長期優待高配当/ファンダ成長/短期需給/地雷回避/その他", "condition": "具体的な数値条件やルール（「言及なし」禁止）", "rationale": "根拠"}}
  ],
  "risk_warnings": ["注意点・リスク・今後の懸念事項（core_takeawaysと重複させない）"],
  "core_takeaways": ["核心メッセージ・要点のリスト（3〜6点）"],
  "holdings_impact": "ユーザー保有銘柄への影響や示唆（なければ「特段の言及なし」）",
  "glossary": [
    {{"term": "専門用語", "explanation": "わかりやすい解説"}}
  ]
}}"""


def render_audio_markdown(source_name: str, rec_date: str, transcript_path: str, analysis: dict, red_flags: list) -> str:
    """解析結果からMarkdownレポートを生成する"""
    safety = analysis.get("safety_level", "level3_clean")
    lines = []

    if safety in ("level1_scam", "level2_caution"):
        lines.append("> [!CAUTION]")
        lines.append("> **要警戒・ファクトチェック注記**")
        lines.append(f"> 判定理由: {analysis.get('safety_reason', '')}")
        if red_flags:
            kws = ", ".join(rf["keyword"] for rf in red_flags)
            lines.append(f"> 1次検出キーワード: `{kws}`")
        lines.append("")

    lines.append(f"# [radiko/音声] {source_name}")
    lines.append("")
    lines.append("## 1. ソース基本情報")
    lines.append(f"- **元ファイル**: `{source_name}`")
    lines.append(f"- **日付**: {rec_date}")
    lines.append(f"- **安全判定**: `{safety}`（{analysis.get('safety_reason', '')}）")
    lines.append(f"- **評価**: {analysis.get('investment_rating', '情報収集のみ')}")
    if transcript_path:
        lines.append(f"- **文字起こし控え**: `{transcript_path}`")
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
    lines.append(f"*自動生成日時: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (ローカル文字起こし・AI処理)*")
    return "\n".join(lines) + "\n"


def move_to_done(src: Path, done_dir: Path) -> Path:
    """処理済みファイルをdone/へ安全に移動する（同名回避あり）"""
    done_dir.mkdir(parents=True, exist_ok=True)
    dst = done_dir / src.name
    if dst.exists():
        dst = done_dir / f"{src.stem}_{datetime.datetime.now().strftime('%H%M%S')}{src.suffix}"
    shutil.move(str(src), str(dst))
    return dst


def main():
    parser = argparse.ArgumentParser(description="radiko音声または文字起こしテキストを自動文字起こし・ローカルAI要約する")
    parser.add_argument("--whisper-model", type=str, default="large-v3-turbo", help="faster-whisperモデル名 (デフォルト: large-v3-turbo / 既存キャッシュ共有)")
    parser.add_argument("--model", type=str, default="qwen2.5:7b", help="Ollamaモデル名 (デフォルト: qwen2.5:7b)")
    parser.add_argument("--limit", type=int, default=None, help="1回の処理上限ファイル数")
    parser.add_argument("--dry-run", action="store_true", help="保存・移動せず解析結果JSONのみ表示する")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    paths = get_paths()
    inbox_dir = paths["radiko_inbox"]
    inbox_dir.mkdir(parents=True, exist_ok=True)
    paths["radiko_done"].mkdir(parents=True, exist_ok=True)

    # 対象ファイルを収集（doneサブフォルダは除外）
    targets = sorted(
        [
            p for p in inbox_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (AUDIO_EXTS | TEXT_EXTS)
        ]
    )
    if args.limit is not None:
        targets = targets[: args.limit]

    if not targets:
        print(f"- {inbox_dir} に未処理の音声・テキストファイルはありませんでした。")
        return

    print(f"=== radiko/音声 自動要約を開始します (対象: {len(targets)} 件) ===")
    holdings = load_holdings(paths["holdings"])
    whisper_model = None
    whisper_device = None

    for idx, src in enumerate(targets, start=1):
        print(f"\n> [{idx}/{len(targets)}] 処理開始: {src.name}")
        rec_date = guess_date_from_file(src)
        ext = src.suffix.lower()

        try:
            # 1. テキスト化（音声ならWhisperで文字起こし、テキストなら直接読込）
            if ext in AUDIO_EXTS:
                if whisper_model is None:
                    whisper_model, whisper_device = load_whisper_model(args.whisper_model)
                transcript = transcribe_audio(whisper_model, src)
            else:
                transcript = src.read_text(encoding="utf-8", errors="replace").strip()

            print(f"  - テキスト長: {len(transcript)} 文字")
            if not transcript:
                print("  ! テキストが空のためスキップします。")
                continue

            # 文字起こし控えを保存（音声ソースのみ）
            transcript_path_str = ""
            if ext in AUDIO_EXTS and not args.dry_run:
                paths["transcripts"].mkdir(parents=True, exist_ok=True)
                t_file = paths["transcripts"] / f"{rec_date}_{sanitize_filename(src.stem, max_len=35)}.txt"
                t_file.write_text(transcript, encoding="utf-8")
                transcript_path_str = str(t_file)

            # 2. 1次レッドフラグ検知＋ローカルAI構造化解析
            red_flags = detect_red_flags(src.name, "", transcript)
            if red_flags:
                print(f"  ! 1次レッドフラグ検出: {[rf['keyword'] for rf in red_flags]}")

            prompt = build_audio_prompt(src.name, rec_date, transcript, red_flags, holdings)
            print(f"  - ローカルAI ({args.model}) で要約・構造化中...")
            analysis = analyze_with_ollama(prompt, model=args.model)
            analysis = sanitize_analysis(analysis)
            analysis = apply_safety_guard(analysis, red_flags)

            if args.dry_run:
                print("\n=== DRY-RUN 解析結果 JSON ===")
                print(json.dumps(analysis, ensure_ascii=False, indent=2))
                continue

            # 3. 保存先決定とMarkdown書き出し
            is_related = bool(analysis.get("is_investment_related", True))
            safety = analysis.get("safety_level", "level3_clean")
            theme = sanitize_filename(analysis.get("theme_short") or src.stem, max_len=25)
            out_file = None

            if not is_related:
                print("  - 投資・経済と無関係と判定されたためMarkdown保存を見送ります。")
            elif safety == "level1_scam":
                paths["quarantine"].mkdir(parents=True, exist_ok=True)
                out_file = paths["quarantine"] / f"{rec_date}_【警戒・詐欺疑い】radiko_{theme}.md"
                out_file.write_text(render_audio_markdown(src.name, rec_date, transcript_path_str, analysis, red_flags), encoding="utf-8")
                print(f"  ! 隔離保存完了: {out_file}")
            elif safety == "level2_caution":
                paths["summaries"].mkdir(parents=True, exist_ok=True)
                out_file = paths["summaries"] / f"{rec_date}_radiko_【要警戒】{theme}.md"
                out_file.write_text(render_audio_markdown(src.name, rec_date, transcript_path_str, analysis, red_flags), encoding="utf-8")
                print(f"  ! 要警戒注記付き保存完了: {out_file}")
            else:
                paths["summaries"].mkdir(parents=True, exist_ok=True)
                out_file = paths["summaries"] / f"{rec_date}_radiko_{theme}.md"
                out_file.write_text(render_audio_markdown(src.name, rec_date, transcript_path_str, analysis, red_flags), encoding="utf-8")
                print(f"  * 保存完了: {out_file}")

            # 4. 構造化ログ追記
            record = {
                "processed_at": datetime.datetime.now().isoformat(),
                "source_file": src.name,
                "source_type": "audio" if ext in AUDIO_EXTS else "text",
                "record_date": rec_date,
                "transcript_chars": len(transcript),
                "transcript_file": transcript_path_str or None,
                "whisper_model": args.whisper_model if ext in AUDIO_EXTS else None,
                "whisper_device": whisper_device,
                "model": args.model,
                "red_flags": red_flags,
                "analysis": analysis,
                "output_file": str(out_file) if out_file else None,
            }
            paths["structured_log"].parent.mkdir(parents=True, exist_ok=True)
            with open(paths["structured_log"], "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

            # 5. 元ファイルを done/ へ移動
            moved = move_to_done(src, paths["radiko_done"])
            print(f"  * doneへ移動完了: {moved.name}")

        except Exception as e:
            print(f"  ! エラー ({src.name}): {e}")


if __name__ == "__main__":
    main()
