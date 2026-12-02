"""文字起こしテキストを Claude で取りまとめる。

要約の方法は 2 通り:
- 自動: Claude API で要約（API キーが必要・従量課金）
- 手動: 要約の指示と文字起こしをまとめたテキスト（manual_prompt）を作り、
        ユーザーが claude.ai（無料プランでも可）に貼り付けて要約してもらう
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import anthropic

# 自動要約で選べるモデル。画面の選択肢と同じ。
MODELS = {
    "claude-opus-5-5": {"label": "Opus 5.5", "note": "いちばん丁寧（1 時間の会議で約 30〜40 円）"},
    "claude-sonnet-5-5": {"label": "Sonnet 5.5", "note": "標準・約半額（1 時間の会議で約 15〜20 円）"},
    "claude-haiku-5-5": {"label": "Haiku 5.5", "note": "とても安い・簡潔（1 時間の会議で約 1 円）"},
}
# 画面で選ばなかったときに使うモデル（config.env の CLAUDE_MODEL で変えられる）
MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
if MODEL not in MODELS:
    MODELS[MODEL] = {"label": MODEL, "note": "config.env で指定したモデル"}

# 料金（米ドル / 100 万トークン）。記録ごとの料金表示に使う目安。
# 2026 年 11 月時点の公式価格。変わったらここを直す。
PRICES = {
    "claude-opus-5-5": {"in": 4.00, "out": 20.00, "cache_read": 0.20},
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00, "cache_read": 0.10},
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "cache_read": 0.01, "long_in": 0.50, "long_out": 2.50},
    "claude-opus-5": {"in": 5.00, "out": 25.00, "cache_read": 0.50},
    "claude-opus-4-8": {"in": 5.00, "out": 25.00, "cache_read": 0.50},
    "claude-sonnet-5": {"in": 2.00, "out": 10.00, "cache_read": 0.20},
}


def estimate_cost(model: str, usage) -> dict:
    """API の使用量（usage）から料金（米ドル）を計算する。"""
    def n(name: str) -> int:
        return int(getattr(usage, name, 0) or 0)

    p = PRICES.get(model) or PRICES["claude-opus-5-5"]
    inp, out = n("input_tokens"), n("output_tokens")
    cache_w, cache_r = n("cache_creation_input_tokens"), n("cache_read_input_tokens")
    prompt = inp + cache_w + cache_r
    price_in, price_out = p["in"], p["out"]
    if "long_in" in p and prompt > 100_000:  # Haiku は 10 万トークンを超えると高い料金
        price_in, price_out = p["long_in"], p["long_out"]
    usd = (inp * price_in + cache_w * price_in * 1.25 + cache_r * p["cache_read"] + out * price_out) / 1_000_000
    return {"usd": round(usd, 6), "model": model, "input_tokens": prompt, "output_tokens": out}


# 断られたときにサーバー側で別モデルに切り替える機能（Haiku では使えない）
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}

_client: anthropic.Anthropic | None = None


def api_available() -> bool:
    """Claude API のキーが設定されているか（自動要約が使えるか）。"""
    return bool(os.getenv("ANTHROPIC_API_KEY", "").strip() or os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip())


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()  # ANTHROPIC_API_KEY などから認証情報を読む
    return _client

SYSTEM_PROMPT = """あなたは会議・講習会の記録係です。
音声認識による文字起こしを読み、参加しなかった人が読んでも内容が分かる日本語の記録を Markdown で作成します。

- 文字起こしには誤認識・言い淀み・重複が含まれます。文脈から正しい語を推測して整えてください。ただし推測で事実を付け足さないでください。
- 聞き取れず判断できない箇所は「（聞き取り不明）」と書いてください。
- 重要な発言には文字起こしのタイムスタンプ [hh:mm:ss] を添えてください。後で録音を確認できるようにするためです。
- 文字起こしにない情報（日付・参加者名など）は書かず、該当項目は「記載なし」としてください。"""

TEMPLATES = {
    "meeting": """これは会議の録音です。次の構成でまとめてください。

# {title}
## 概要
（3〜5行）
## 議題と議論の内容
（議題ごとに見出しを立て、主な意見・論点を箇条書き）
## 決定事項
## アクションアイテム
| 内容 | 担当者 | 期限 |
## 未解決の課題・次回への持ち越し""",
    "lecture": """これは講習会・セミナーの録音です。次の構成でまとめてください。

# {title}
## 概要
（3〜5行）
## 主なトピック
（トピックごとに見出しを立て、説明された内容を整理）
## 重要なポイント・覚えておくべきこと
## 用語・キーワード
（講義に出てきた専門用語と簡単な説明）
## 質疑応答
## 復習・実践のために""",
    "conversation": """これは会話（面談・打ち合わせ・電話・インタビューなど）の録音です。次の構成でまとめてください。
文字起こしには話者の区別がありません。誰の発言かは文脈から判断し、判断できない場合は無理に名前を当てはめないでください。

# {title}
## 概要
（どんな目的・相手との会話だったかを 2〜4 行で）
## 話題ごとの内容
（話題ごとに見出しを立て、話された内容を箇条書き）
## 相手の要望・意見・気持ち
（相手が求めていること、気にしていること）
## 合意したこと・約束したこと
## 次にやること
| 内容 | 誰が | いつまで |
## 気になった点・確認が必要なこと""",
    "other": """この録音を、内容に合った形でまとめてください。決まった形式はありません。
録音の種類（説明・独り言のメモ・動画の音声・ラジオ・授業など）を内容から判断し、読み手が要点をすぐつかめる構成にしてください。

# {title}
## 概要
（何についての録音かを 2〜4 行で）
## 主な内容
（内容に合わせて見出しを立てて整理）
## 重要なポイント
## 出てきた数字・日付・固有名詞
（あれば。なければこの節は省略）
## 次にやること
（あれば。なければこの節は省略）""",
}

# 録音の種類（画面の選択肢と同じ）
KINDS = tuple(TEMPLATES)


def _fmt(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def build_user_message(
    transcript: str,
    kind: str = "meeting",
    title: str = "",
    notes: str = "",
    marks: list[dict] | None = None,
    instructions: str = "",
) -> str:
    """要約の指示と文字起こしをまとめたユーザーメッセージを作る。"""
    instruction = TEMPLATES.get(kind, TEMPLATES["meeting"]).format(
        title=title or "（タイトルを内容から付けてください）"
    )
    if notes:
        instruction += f"\n\n補足情報（ユーザー入力）:\n{notes}"
    if instructions:
        instruction += (
            "\n\nまとめ方についてのユーザーの希望です。上の構成よりこちらを優先してください"
            "（ただし文字起こしにない事実は書かないこと）:\n" + instructions
        )
    if marks:
        listed = "\n".join(f"- [{_fmt(m['t'])}] {m.get('note') or '（メモなし）'}" for m in marks)
        instruction += (
            "\n\n録音中にユーザーが「ここ重要」とマークした時刻です。"
            "各時刻の前後（おおむね 1 分前〜30 秒後）で話されていた内容を特に重視してまとめに反映し、"
            "最後に「## 重要マーク箇所」という節を設けて、マークごとに時刻と、その場面で話されていた要点を 1〜3 行で書いてください。"
            "タイムスタンプは録音全体での経過時間です（多少ずれることがあります）。\n" + listed
        )
    return f"<transcript>\n{transcript}\n</transcript>\n\n{instruction}"


def manual_prompt(transcript: str, **kwargs) -> str:
    """claude.ai に貼り付けるための 1 つのテキスト（役割の説明 + 指示 + 文字起こし）。"""
    return f"{SYSTEM_PROMPT}\n\n{build_user_message(transcript, **kwargs)}"


def summarize(transcript: str, model: str | None = None, **kwargs) -> tuple[str, dict]:
    """Claude API で要約し、(要約, 料金の情報) を返す。

    model は MODELS のどれか（省略時は MODEL）。kwargs は build_user_message と同じ。
    """
    if not transcript.strip():
        return "文字起こし結果が空でした。録音に音声が含まれているか確認してください。", {"usd": 0.0}
    model = model if model in MODELS else MODEL

    request = dict(
        model=model,
        max_tokens=64000,
        system=SYSTEM_PROMPT,
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": build_user_message(transcript, **kwargs)}],
    )
    client = _get_client()
    if model in _FALLBACK_MODELS:
        # 安全分類器が誤って拒否した場合、サーバー側で別モデルに切り替えて続行する
        stream = client.beta.messages.stream(
            **request, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
        )
    else:
        stream = client.messages.stream(**request)
    with stream as s:
        message = s.get_final_message()

    if message.stop_reason == "refusal":
        raise RuntimeError("Claude がこの内容の要約を辞退しました。")

    text = "".join(b.text for b in message.content if b.type == "text").strip()
    if message.stop_reason == "max_tokens":
        text += "\n\n（※ 出力上限に達したため、要約が途中で切れています）"
    # 断られて別のモデルが続きを書いた場合も、実際に書いたモデル（message.model）の料金で計算する
    return text, estimate_cost(getattr(message, "model", None) or model, message.usage)


# ---- Claude Code（claude -p）で要約する（定額プランの範囲内で、API 料金なし） ----

class CliError(RuntimeError):
    """claude -p での要約に失敗したとき（画面に出す日本語の説明つき）。"""


_cli_lock = threading.Lock()  # 定額プランの利用上限を使いすぎないよう、同時に 1 件ずつ


def cli_path() -> str | None:
    """PC に入っている claude コマンドの場所。見つからなければ None。"""
    custom = os.getenv("CLAUDE_CLI", "").strip().strip('"')
    if custom:
        return custom if Path(custom).exists() else None
    found = shutil.which("claude")
    if found:
        return found
    # Windows の公式インストーラーの既定の場所（PATH に入る前に start.bat を起動した場合など）
    for p in (Path.home() / ".local" / "bin" / "claude.exe", Path.home() / ".local" / "bin" / "claude"):
        if p.exists():
            return str(p)
    return None


def cli_available() -> bool:
    return cli_path() is not None


IN_DOCKER = Path("/.dockerenv").exists()


def _cli_error_message(text: str) -> str:
    t = text.lower()
    if "login" in t or "/login" in t or "api key" in t or "authenticat" in t or "oauth" in t:
        if IN_DOCKER:
            return ("Docker の中の Claude Code にログインしていません。つけっぱなし PC で PowerShell を開き、"
                    "「docker exec -it rock-on claude auth login」を実行してログインしてから、「要約し直す」を押してください。")
        return ("PC の Claude Code にログインしていません。つけっぱなし PC でコマンドプロンプトを開き、"
                "「claude」と入力してログインしてから、「要約し直す」を押してください。")
    if "limit" in t and ("usage" in t or "reached" in t or "rate" in t):
        return ("Claude の定額プランの利用上限に達しました。時間をおいてから「要約し直す」を押すか、"
                "API か手動（claude.ai）で要約してください。")
    return f"Claude Code での要約に失敗しました（詳細: {text.strip()[:300]}）"


def _run_cli(exe: str, prompt: str, model: str | None) -> dict:
    args = [exe, "-p", "--output-format", "json", "--no-session-persistence",
            "--strict-mcp-config", "--tools", ""]
    if model:
        args += ["--model", model]
    env = dict(os.environ)
    # API キーがあると、定額プランではなく API 料金で動いてしまうので渡さない
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    # 何も入っていないフォルダで動かす（PC のファイルを読ませない）
    with tempfile.TemporaryDirectory(prefix="rock-on-cli-") as cwd:
        try:
            r = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", cwd=cwd, env=env, timeout=30 * 60)
        except FileNotFoundError:
            raise CliError("PC に Claude Code（claude コマンド）が見つかりません。README の「Claude Code で要約する」を見て入れてください。")
        except subprocess.TimeoutExpired:
            raise CliError("Claude Code での要約が 30 分たっても終わりませんでした。もう一度お試しください。")
    out = (r.stdout or "").strip()
    try:
        data = json.loads(out[out.index("{"):]) if "{" in out else {}
    except ValueError:
        data = {}
    if r.returncode != 0 or not data or data.get("is_error") or not (data.get("result") or "").strip():
        raise CliError(_cli_error_message((data.get("result") if data else "") or r.stderr or out or f"終了コード {r.returncode}"))
    return data


def summarize_cli(transcript: str, model: str | None = None, **kwargs) -> tuple[str, dict]:
    """PC の Claude Code（claude -p）で要約し、(要約, 料金の情報) を返す。

    定額プラン（Pro / Max）の範囲内で動くので、API の料金はかからない。
    """
    if not transcript.strip():
        return "文字起こし結果が空でした。録音に音声が含まれているか確認してください。", {"usd": 0.0}
    exe = cli_path()
    if not exe:
        raise CliError("PC に Claude Code（claude コマンド）が見つかりません。README の「Claude Code で要約する」を見て入れてください。")
    prompt = manual_prompt(transcript, **kwargs) + "\n\n要約の Markdown だけを出力してください（前置きや確認の質問は不要です）。"
    with _cli_lock:
        try:
            data = _run_cli(exe, prompt, model)
        except CliError as e:
            # ログインしていない・上限に達した、はモデルを変えても同じなので、やり直さない
            if not model or "ログイン" in str(e) or "上限" in str(e):
                raise
            # プランによっては選んだモデルが使えないので、Claude Code の標準のモデルでもう一度
            data = _run_cli(exe, prompt, None)
            model = None
    text = data["result"].strip()
    used = next(iter(data.get("modelUsage") or {}), None) or model or "claude-code"
    return text, {"usd": 0.0, "subscription": True, "model": used,
                  "equiv_usd": round(float(data.get("total_cost_usd") or 0), 6)}
