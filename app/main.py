"""会議・講習会の録音を文字起こしして要約する Web アプリ。

起動: uvicorn app.main:app --reload
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .media import needs_conversion, to_m4a
from .view import write_view
from .summarize import (
    KINDS, MODEL as DEFAULT_MODEL, MODELS, CliError, api_available, cli_available, manual_prompt, summarize, summarize_cli,
)
from .transcribe import transcribe

from .storage import DATA_DIR, ROOT, SERVER_NAME, STORAGE_DIR, prepare as _prepare_storage

# 保存先（Windows で D ドライブがあれば D:\Server\rock-on\data）を用意し、以前の記録を移す
_prepare_storage()

app = FastAPI(title="録音まとめ")

# GitHub Pages に置いた録音アプリ（別のアドレス）からの接続を許可する。
# 許可するのはここに書いたサイトだけ（他のサイトからは録音や要約を読めない）。
# config.env の ALLOWED_ORIGINS で変更できる（カンマ区切り）。
ALLOWED_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.getenv("ALLOWED_ORIGINS", "https://kimu22734121-byte.github.io").split(",")
    if o.strip()
]


app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
    # 公開サイト（GitHub Pages）から Tailscale 内の PC へ接続するときの、ブラウザの事前確認に応える
    allow_private_network=True,
)


# 文字起こしは CPU/GPU を大きく使うので、同時に 1 件ずつ処理する
_work_lock = threading.Lock()
_create_lock = threading.Lock()


# 保存フォルダ名 = ジョブ ID。録音日時から始まるので、エクスプローラーで探しやすい。
# 例: data/20261120-143005-a1b2c3d4/
_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{8}$")


def _new_job_id() -> str:
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"


def _job_dir(job_id: str) -> Path:
    if not _ID_RE.match(job_id):
        try:
            uuid.UUID(job_id)  # 以前の形式の ID
        except ValueError:
            raise HTTPException(404, "ジョブが見つかりません")
    d = DATA_DIR / job_id
    if not d.is_dir():
        raise HTTPException(404, "ジョブが見つかりません")
    return d


def _fmt(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _read_meta(d: Path) -> dict:
    return json.loads((d / "meta.json").read_text(encoding="utf-8"))


def _write_meta(d: Path, **updates) -> dict:
    meta = _read_meta(d) if (d / "meta.json").exists() else {}
    meta.update(updates)
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(d / "meta.json")
    return meta


def _error_message(e: Exception) -> str:
    if isinstance(e, CliError):
        return str(e)
    if isinstance(e, anthropic.AuthenticationError) or "authentication method" in str(e):
        return "Claude API の認証に失敗しました。API キーを確認するか、「claude.ai に貼り付けて要約」を使ってください。"
    if isinstance(e, anthropic.PermissionDeniedError) or "credit balance" in str(e).lower():
        return "Claude API のクレジットが不足しています。チャージするか、「claude.ai に貼り付けて要約」を使ってください。"
    if isinstance(e, anthropic.RateLimitError):
        return "Claude API の利用上限に達しました。少し待って「要約をやり直す」を押してください。"
    if isinstance(e, anthropic.APIConnectionError):
        return "Claude API に接続できませんでした。ネットワークを確認してください。"
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API エラー ({e.status_code}): {e.message}"

    # ここから先は文字起こし（PC 側）のエラー。原因ごとに、次にすることを案内する。
    detail = f"{type(e).__name__}: {e}"[:300]
    text = detail.lower()
    if isinstance(e, MemoryError) or "out of memory" in text or "bad_alloc" in text:
        hint = ("PC のメモリが足りませんでした。config.env に WHISPER_MODEL=small と書いて start.bat を起動し直し、"
                "「やり直す」を押してください。")
    elif any(k in text for k in ("huggingface", "hf_hub", "localentrynotfound", "connection", "timed out", "proxy", "ssl")):
        hint = ("文字起こしモデルのダウンロードに失敗しました（初回だけ約 1.5GB をダウンロードします）。"
                "PC のインターネット接続を確認して「やり直す」を押してください。")
    elif any(k in text for k in ("invaliddata", "invalid data", "could not find codec", "no audio", "audio stream",
                                  "end of file", "moov atom")):
        hint = "録音ファイルを読み込めませんでした。録音が短すぎるか、ファイルが壊れている可能性があります。"
    elif isinstance(e, (FileNotFoundError, PermissionError)):
        hint = "録音ファイルが見つからないか、開けませんでした。data フォルダを移動・削除していないか確認してください。"
    else:
        hint = "「やり直す」を押してみてください。同じエラーが続く場合は、この文章を Claude に伝えてください。"
    return f"処理に失敗しました。{hint}（詳細: {detail}）"


def _summary_kwargs(meta: dict) -> dict:
    return dict(
        kind=meta.get("kind", "meeting"),
        title=meta.get("title", ""),
        notes=meta.get("notes", ""),
        marks=meta.get("marks", []),
        instructions=meta.get("instructions", ""),
    )


def _refresh_view(d: Path) -> None:
    """記録フォルダの「要約.html」を、今の内容で作り直す（失敗しても処理は止めない）。"""
    try:
        if d.is_dir() and (d / "meta.json").exists():
            write_view(d, _read_meta(d), USD_JPY)
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def _convert_parts(d: Path, parts: list[Path], original_names: list[str]) -> list[Path]:
    """早送りできない録音（webm など）を m4a に変換する。変換できなければ元のファイルのまま使う。"""
    result = []
    for i, part in enumerate(parts):
        name = original_names[i] if i < len(original_names) else ""
        if part.exists() and needs_conversion(name, part):
            try:
                new = to_m4a(part)
                part.unlink()
                part = new
            except Exception as e:  # noqa: BLE001
                print(f"[変換] {part.name} を m4a に変換できませんでした（元の形式のまま使います）: {e}")
        result.append(part)
    _write_meta(d, audio_parts=[p.name for p in result])
    return result


def _summarize_job(d: Path, transcript: str) -> None:
    meta = _read_meta(d)
    if meta.get("summary_mode") == "manual":
        _write_meta(d, status="transcribed", message="文字起こし完了。claude.ai に貼り付けて要約してください", progress=1.0)
        _refresh_view(d)
        return
    model = meta.get("model") if meta.get("model") in MODELS else DEFAULT_MODEL
    label = MODELS.get(model, {}).get("label", "")
    if meta.get("summary_mode") == "cli":
        # PC の Claude Code（claude -p）。定額プランの範囲内なので API 料金はかからない
        _write_meta(d, status="summarizing", message=f"Claude Code（{label}）で要約中…", progress=1.0)
        summary, cost = summarize_cli(transcript, model=model, **_summary_kwargs(meta))
        used = cost.get("model") or model
        summary_model = f"cli:{used}"
    else:
        _write_meta(d, status="summarizing", message=f"Claude API（{label}）で要約中…", progress=1.0)
        summary, cost = summarize(transcript, model=model, **_summary_kwargs(meta))
        summary_model = model
    (d / "summary.md").write_text(summary, encoding="utf-8")
    # この要約の料金と、この記録で使った API 料金の累計（要約し直した分も含む。Claude Code は 0）
    total = round(float(_read_meta(d).get("total_cost_usd") or 0) + cost.get("usd", 0), 6)
    _write_meta(d, status="done", message="完了", summary_model=summary_model, summary_cost=cost, total_cost_usd=total)
    _refresh_view(d)


def _process(d: Path, parts: list[Path] | None) -> None:
    """録音（途中で中断された場合は複数パート）を文字起こしして要約する。

    parts が None のときは保存済みの文字起こしを使って要約だけ行う。
    """
    try:
        if parts is not None:
            _write_meta(d, status="queued", message="順番待ち中…")
            with _work_lock:
                meta = _read_meta(d)
                if meta.get("audio_original_names"):
                    _write_meta(d, status="transcribing", message="録音を変換中…", progress=0.0)
                    parts = _convert_parts(d, parts, meta.get("audio_original_names") or [])
                    _write_meta(d, audio_original_names=[])
                _write_meta(d, status="transcribing", message="文字起こし中…", progress=0.0)
                texts: list[str] = []
                offset = 0.0
                offsets: list[float] = []
                for i, part in enumerate(parts):
                    offsets.append(round(offset, 2))
                    if i:
                        texts.append(f"[{_fmt(offset)}] （録音が一時中断され、ここから再開）")
                    text, duration = transcribe(
                        part,
                        language=meta.get("language", "ja"),
                        hint=meta.get("notes", ""),
                        offset=offset,
                        on_progress=lambda p, i=i: _write_meta(d, progress=round((i + p) / len(parts), 3)),
                    )
                    if text:
                        texts.append(text)
                    offset += duration
                transcript = "\n".join(texts)
                (d / "transcript.txt").write_text(transcript, encoding="utf-8")
                _write_meta(d, duration=round(offset, 1), part_offsets=offsets)
        else:
            transcript = (d / "transcript.txt").read_text(encoding="utf-8")
        _summarize_job(d, transcript)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _write_meta(d, status="error", message=_error_message(e))
        _refresh_view(d)


def _parse_marks(raw: str) -> list[dict]:
    """録音アプリの「重要」マーク: [{"t": 秒, "note": "メモ"}, ...]"""
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        raise HTTPException(400, "marks の形式が正しくありません")
    marks = []
    for m in items if isinstance(items, list) else []:
        try:
            t = max(0.0, float(m.get("t", 0)))
        except (TypeError, ValueError, AttributeError):
            continue
        marks.append({"t": round(t, 1), "note": str(m.get("note", ""))[:200]})
    return sorted(marks, key=lambda m: m["t"])[:500]


def _find_by_client_id(client_id: str) -> str | None:
    if not client_id:
        return None
    for d in DATA_DIR.iterdir():
        if (d / "meta.json").exists() and _read_meta(d).get("client_id") == client_id:
            return d.name
    return None


def _pick_mode(requested: str) -> str:
    """選ばれた要約の方法が、この PC で使えなければ、使えるものに置き換える。"""
    if requested == "cli" and cli_available():
        return "cli"
    if requested == "auto" and api_available():
        return "auto"
    if requested in ("cli", "auto"):  # 選んだ方法が使えない → 使えるほうの自動、なければ手動
        if cli_available():
            return "cli"
        if api_available():
            return "auto"
    return "manual"


@app.post("/api/jobs")
async def create_job(
    audio: list[UploadFile] = File(...),
    kind: str = Form("meeting"),
    title: str = Form(""),
    notes: str = Form(""),
    instructions: str = Form(""),
    language: str = Form("ja"),
    marks: str = Form("[]"),
    client_id: str = Form(""),
    summary_mode: str = Form("auto"),
    model: str = Form(""),
):
    """録音を受け付ける。audio は複数可（録音が中断・再開された場合のパート）。

    client_id は録音アプリが付ける ID。通信が切れて再送されても二重登録しない。
    kind: "meeting"（会議）/ "lecture"（講習会）/ "conversation"（会話）/ "other"（その他）
    instructions: まとめ方の希望（任意。例: 「3 行で」「手順書の形で」）
    summary_mode: "cli"（PC の Claude Code = claude -p で自動要約・定額）/ "auto"（Claude API で自動要約・従量）
                  / "manual"（claude.ai に貼り付けて要約）
    """
    client_id = client_id.strip()[:100]
    with _create_lock:
        if existing := _find_by_client_id(client_id):
            return {"id": existing, "duplicate": True}
        job_id = _new_job_id()
        d = DATA_DIR / job_id
        d.mkdir()
        _write_meta(d, id=job_id, client_id=client_id, status="uploading", created_at=datetime.now().isoformat(timespec="seconds"))

    parts: list[Path] = []
    for i, up in enumerate(audio):
        suffix = Path(up.filename or "").suffix.lower() or ".webm"
        if not suffix[1:].isalnum() or len(suffix) > 6:
            suffix = ".bin"
        path = d / f"audio_{i:03d}{suffix}"
        with path.open("wb") as f:
            while chunk := await up.read(1024 * 1024):
                f.write(chunk)
        parts.append(path)

    _write_meta(
        d,
        kind=kind if kind in KINDS else "other",
        title=title.strip(),
        notes=notes.strip(),
        instructions=instructions.strip()[:2000],
        language=language,
        marks=_parse_marks(marks),
        audio_original_names=[up.filename or "" for up in audio],
        # API キーがなければ自動要約はできないので手動にする
        summary_mode=_pick_mode(summary_mode),
        model=model if model in MODELS else DEFAULT_MODEL,
        audio_parts=[p.name for p in parts],
        status="queued",
        message="受け付けました",
        progress=0.0,
    )
    threading.Thread(target=_process, args=(d, parts), daemon=True).start()
    return {"id": job_id}


def _read_text(d: Path, name: str) -> str:
    p = d / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _snippet(text: str, term: str, width: int = 36) -> str:
    """検索語の前後を少しだけ切り出す（一覧に「どこに出てきたか」を表示するため）。"""
    i = text.lower().find(term.lower())
    if i < 0:
        return ""
    start, end = max(0, i - width), min(len(text), i + len(term) + width)
    piece = " ".join(text[start:end].split())
    return ("…" if start > 0 else "") + piece + ("…" if end < len(text) else "")


@app.get("/api/jobs")
def list_jobs(q: str = ""):
    """記録の一覧。q を渡すと、タイトル・要約・文字起こしから探す（スペース区切りはすべてを含むもの）。"""
    terms = q.split()[:5]
    jobs = []
    for d in DATA_DIR.iterdir():
        if not (d / "meta.json").exists():
            continue
        m = _read_meta(d)
        if m.get("status") == "uploading":
            continue
        item = {k: m.get(k) for k in ("id", "title", "kind", "created_at", "status", "duration", "summary_mode", "summary_model", "total_cost_usd")}
        if terms:
            title, summary, transcript = m.get("title") or "", _read_text(d, "summary.md"), _read_text(d, "transcript.txt")
            haystack = f"{title}\n{m.get('notes') or ''}\n{summary}\n{transcript}".lower()
            if not all(t.lower() in haystack for t in terms):
                continue
            # タイトルに出てくるなら抜粋は不要。そうでなければ要約→文字起こしの順に抜粋する
            if terms[0].lower() not in title.lower():
                item["snippet"] = _snippet(summary, terms[0]) or _snippet(transcript, terms[0])
        jobs.append(item)
    jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
    return jobs


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    d = _job_dir(job_id)
    meta = _read_meta(d)
    for name, key in (("transcript.txt", "transcript"), ("summary.md", "summary")):
        p = d / name
        meta[key] = p.read_text(encoding="utf-8") if p.exists() else None
    return meta


# 料金を円で表示するときのレート（config.env の USD_JPY で変えられる）
try:
    USD_JPY = float(os.getenv("USD_JPY", "150"))
except ValueError:
    USD_JPY = 150.0


@app.get("/api/costs")
def get_costs():
    """API 料金の合計（今月・先月・これまで）。削除した記録の分は含まない。"""
    now = datetime.now()
    this_month = now.strftime("%Y-%m")
    last_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    totals = {"this_month": 0.0, "last_month": 0.0, "all": 0.0}
    count = 0
    for d in DATA_DIR.iterdir():
        if not (d / "meta.json").exists():
            continue
        m = _read_meta(d)
        usd = float(m.get("total_cost_usd") or 0)
        if not usd:
            continue
        count += 1
        month = (m.get("created_at") or "")[:7]
        totals["all"] += usd
        if month == this_month:
            totals["this_month"] += usd
        elif month == last_month:
            totals["last_month"] += usd
    return {
        "usd": {k: round(v, 4) for k, v in totals.items()},
        "jpy": {k: round(v * USD_JPY, 1) for k, v in totals.items()},
        "usd_jpy": USD_JPY,
        "records": count,
    }


@app.get("/api/config")
def get_config():
    """画面側で「自動要約」を選べるか、録音ファイルを何日残すかなどの情報。"""
    cli = cli_available()
    return {
        "api_available": api_available(),
        "cli_available": cli,
        # 要約の方法の標準: Claude Code があればそれ（定額）、なければ API、どちらもなければ手動
        "default_mode": "cli" if cli else ("auto" if api_available() else "manual"),
        "audio_keep_days": AUDIO_KEEP_DAYS,
        "server_name": SERVER_NAME,
        "models": [{"id": k, **v} for k, v in MODELS.items()],
        "usd_jpy": USD_JPY,
        "default_model": DEFAULT_MODEL,
        "storage": str(STORAGE_DIR or DATA_DIR),
    }


BUSY = ("uploading", "queued", "transcribing", "summarizing")


def _delete_audio(d: Path) -> int:
    """録音ファイルだけを消す（要約と文字起こしは残す）。消したファイル数を返す。"""
    meta = _read_meta(d)
    names = meta.get("audio_parts") or ([meta["audio"]] if meta.get("audio") else [])
    n = 0
    for name in names:
        p = d / name
        if p.exists():
            p.unlink()
            n += 1
    _write_meta(d, audio_parts=[], audio=None, audio_deleted=datetime.now().isoformat(timespec="seconds"))
    return n


DELETABLE = ("audio", "transcript", "summary")


@app.post("/api/jobs/{job_id}/delete")
def delete_job(
    job_id: str,
    parts: list[str] | None = Body(None, embed=True),
    audio_only: bool = Body(False, embed=True),
):
    """記録を削除する。

    parts を渡すと、その部分だけを消す（"audio" 録音 / "transcript" 文字起こし / "summary" 要約）。
    parts を渡さないと、記録をすべて消す。audio_only=true は parts=["audio"] と同じ（以前の版との互換）。
    消した結果なにも残らなければ、記録ごと消す。
    """
    d = _job_dir(job_id)
    meta = _read_meta(d)
    if meta.get("status") in BUSY:
        raise HTTPException(409, "いま処理中のため削除できません。終わってからもう一度お試しください")
    if audio_only and parts is None:
        parts = ["audio"]
    if parts is None:
        shutil.rmtree(d)
        return {"ok": True, "deleted": "all"}
    parts = [p for p in parts if p in DELETABLE]
    if not parts:
        raise HTTPException(400, "削除するものを選んでください")

    now = datetime.now().isoformat(timespec="seconds")
    if "audio" in parts:
        _delete_audio(d)
    for part, name in (("transcript", "transcript.txt"), ("summary", "summary.md")):
        if part in parts and (d / name).exists():
            (d / name).unlink()
            _write_meta(d, **{f"{part}_deleted": now})

    has_audio = bool(_read_meta(d).get("audio_parts"))
    has_tx, has_sum = (d / "transcript.txt").exists(), (d / "summary.md").exists()
    if not (has_audio or has_tx or has_sum):
        shutil.rmtree(d)  # 何も残らないなら記録ごと消す
        return {"ok": True, "deleted": "all"}

    # 残ったものに合わせて状態を直す（次にできる操作がボタンとして出るように）
    if not has_sum and has_tx:
        _write_meta(d, status="transcribed", message="要約を削除しました。要約を作り直せます")
    elif not has_sum and not has_tx:
        _write_meta(d, status="error", message="文字起こしと要約を削除しました。「やり直す（文字起こしから）」で作り直せます")
    _refresh_view(d)
    return {"ok": True, "deleted": parts}


# ---- 古い録音ファイルの自動整理 ----
# AUDIO_KEEP_DAYS を設定すると、要約（または文字起こし）ができてからその日数たった記録の
# 録音ファイルだけを消す（要約と文字起こしは残る）。既定の 0 は「期限なし（自動では消さない）」。
try:
    AUDIO_KEEP_DAYS = max(0, int(os.getenv("AUDIO_KEEP_DAYS", "0")))
except ValueError:
    AUDIO_KEEP_DAYS = 0


def cleanup_old_audio(now: datetime | None = None) -> int:
    if AUDIO_KEEP_DAYS <= 0:
        return 0
    limit = (now or datetime.now()) - timedelta(days=AUDIO_KEEP_DAYS)
    removed = 0
    for d in DATA_DIR.iterdir():
        try:
            if not (d / "meta.json").exists():
                continue
            m = _read_meta(d)
            # 失敗した記録（やり直しに録音が必要）や処理中のものは消さない
            if m.get("status") not in ("done", "transcribed") or not (m.get("audio_parts") or m.get("audio")):
                continue
            if datetime.fromisoformat(m.get("created_at") or "9999-01-01") < limit:
                removed += _delete_audio(d)
                _refresh_view(d)
        except Exception:  # noqa: BLE001  一つの記録の不具合で整理全体を止めない
            traceback.print_exc()
    if removed:
        print(f"[自動整理] {AUDIO_KEEP_DAYS} 日より前の録音ファイルを {removed} 個削除しました（要約と文字起こしは残しています）")
    return removed


def _cleanup_loop() -> None:
    while True:
        cleanup_old_audio()
        time.sleep(24 * 60 * 60)  # 1 日に 1 回


def _upgrade_old_records() -> None:
    """以前の版で保存した記録を、今の形にそろえる（webm → m4a、要約.html を作る）。"""
    for d in sorted(DATA_DIR.iterdir()):
        try:
            if not (d / "meta.json").exists():
                continue
            meta = _read_meta(d)
            if meta.get("status") in BUSY:
                continue
            parts = [d / p for p in (meta.get("audio_parts") or [])]
            if any(p.exists() and needs_conversion("", p) for p in parts):
                with _work_lock:
                    print(f"[変換] {d.name} の録音を早送りできる形式（m4a）に変換しています…")
                    _convert_parts(d, parts, [])
            if not (d / "要約.html").exists() or any(p.exists() for p in parts if p.suffix == ".m4a"):
                _refresh_view(d)
        except Exception:  # noqa: BLE001  一つの記録の不具合で全体を止めない
            traceback.print_exc()


@app.on_event("startup")
def _start_cleanup() -> None:
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    threading.Thread(target=_upgrade_old_records, daemon=True).start()


@app.post("/api/jobs/{job_id}/meta")
def update_meta(
    job_id: str,
    kind: str | None = Body(None),
    title: str | None = Body(None),
    instructions: str | None = Body(None),
):
    """録音の種類・タイトル・まとめ方の希望をあとから変える（間違えて「会議」にした場合など）。

    変えたあとの要約は、「要約し直す」か claude.ai に貼り付ける方法で作り直す。
    """
    d = _job_dir(job_id)
    updates: dict = {}
    if kind is not None:
        if kind not in KINDS:
            raise HTTPException(400, "種類が正しくありません")
        updates["kind"] = kind
    if title is not None:
        updates["title"] = title.strip()[:200]
    if instructions is not None:
        updates["instructions"] = instructions.strip()[:2000]
    if not updates:
        raise HTTPException(400, "変更する項目がありません")
    meta = _write_meta(d, **updates)
    _refresh_view(d)
    return {k: meta.get(k) for k in ("kind", "title", "instructions")}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str):
    """文字起こしから最初にやり直す（文字起こしで失敗したときなど）。保存済みの録音を使う。"""
    d = _job_dir(job_id)
    meta = _read_meta(d)
    if meta.get("status") in ("queued", "transcribing", "summarizing"):
        raise HTTPException(409, "いま処理中です。終わるまでお待ちください")
    parts = [d / p for p in meta.get("audio_parts") or ([meta["audio"]] if meta.get("audio") else [])]
    if not parts or not all(p.exists() for p in parts):
        raise HTTPException(400, "録音ファイルが見つかりません")
    _write_meta(d, status="queued", message="やり直しを受け付けました", progress=0.0)
    threading.Thread(target=_process, args=(d, parts), daemon=True).start()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/resummarize")
def resummarize(job_id: str, model: str | None = Body(None, embed=True), mode: str | None = Body(None, embed=True)):
    """文字起こしは再利用して、自動で要約し直す。

    mode: "cli"（Claude Code・定額）/ "auto"（API・従量）。省略時は使えるほう（Claude Code を優先）。
    """
    d = _job_dir(job_id)
    if not (d / "transcript.txt").exists():
        raise HTTPException(400, "文字起こしがまだありません")
    chosen = _pick_mode(mode or "cli")
    if chosen == "manual":
        raise HTTPException(400, "Claude Code も API キーも使えないため、自動では要約できません")
    updates = {"summary_mode": chosen}
    if model in MODELS:
        updates["model"] = model   # 要約し直すときに選んだモデル
    _write_meta(d, **updates)
    threading.Thread(target=_process, args=(d, None), daemon=True).start()
    return {"ok": True}


@app.get("/api/jobs/{job_id}/prompt", response_class=PlainTextResponse)
def get_manual_prompt(job_id: str):
    """claude.ai に貼り付ける用のテキスト（要約の指示 + 文字起こし）。"""
    d = _job_dir(job_id)
    p = d / "transcript.txt"
    if not p.exists():
        raise HTTPException(400, "文字起こしがまだありません")
    return manual_prompt(p.read_text(encoding="utf-8"), **_summary_kwargs(_read_meta(d)))


@app.post("/api/jobs/{job_id}/summary")
def save_manual_summary(job_id: str, summary: str = Body(..., embed=True)):
    """claude.ai で作った要約を貼り付けて保存する。"""
    d = _job_dir(job_id)
    summary = summary.strip()
    if not summary:
        raise HTTPException(400, "要約が空です")
    (d / "summary.md").write_text(summary + "\n", encoding="utf-8")
    _write_meta(d, status="done", message="完了", summary_mode="manual", summary_model="claude.ai",
                summary_cost={"usd": 0.0, "manual": True})
    _refresh_view(d)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/summary.md", response_class=PlainTextResponse)
def download_summary(job_id: str):
    p = _job_dir(job_id) / "summary.md"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="text/markdown; charset=utf-8", filename="summary.md")


@app.get("/api/jobs/{job_id}/transcript.txt", response_class=PlainTextResponse)
def download_transcript(job_id: str):
    p = _job_dir(job_id) / "transcript.txt"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="text/plain; charset=utf-8", filename="transcript.txt")


@app.get("/api/jobs/{job_id}/audio")
@app.get("/api/jobs/{job_id}/audio/{part}")
def download_audio(job_id: str, part: int = 0):
    d = _job_dir(job_id)
    meta = _read_meta(d)
    parts = meta.get("audio_parts") or ([meta["audio"]] if meta.get("audio") else [])
    if not 0 <= part < len(parts):
        raise HTTPException(404)
    return FileResponse(d / parts[part])


# スマホ用の録音アプリ（GitHub Pages と同じファイル）
app.mount("/rec", StaticFiles(directory=ROOT / "docs", html=True), name="rec")
# PC 用の画面
app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
