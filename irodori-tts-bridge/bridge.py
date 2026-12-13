"""
Irodori-TTS HTTP bridge.

Endpoints expected by FlowMinds://AI's IrodoriTtsService:

    POST /api/irodori/v1/tts
        { text, num_steps?, seed?, cfg_scale_speaker?, truncation_factor?, ref_wav? }
        -> audio/wav  (voice clone with reference audio, or no-ref)

    POST /api/voicedesign/v1/tts
        { text, caption?, voice_caption?, style_caption?, num_steps?, seed?, cfg_scale_caption?,
          truncation_factor?, ref_wav? }
        -> audio/wav

V4 / V5 の両対応 (2026-12-11):
  - 入っている irodori_tts を見て切り替える（SamplingRequest に voice_caption があれば V5）。
    手元の Irodori-TTS が V4（タグ v4）でも V5（main）でも、この1本で動く。
  - V5 は声質（voice_caption）と話し方（style_caption）が別。FlowMinds は両方と従来の caption を送る。
    分けて送らない古い画面からは、caption を参照音声の有無で振り分ける。
  - V5 は参照音声があるとき voice_caption を使えない（話者の指定はどちらか1つ）。
  - V5 は本文の [ ] < > を演技のタグとして読むので、外してから渡す。

v4 対応 (2026-08-05):
  - 既定チェックポイントは統合モデル Aratako/Irodori-TTS-v4-Small。
    v4 は text + ref + caption の 3-branch を1チェックポイントで扱うため、
    両エンドポイントとも同一ランタイムを共有する（ロード1回・VRAM半減）。
  - ランタイムのキャッシュキーはチェックポイントソース。環境変数で v3 の
    2モデル構成にも戻せる:
        IRODORI_CHECKPOINT              … 両エンドポイント共通の上書き
        IRODORI_CHECKPOINT_IRODORI      … /api/irodori 側のみ上書き
        IRODORI_CHECKPOINT_VOICEDESIGN  … /api/voicedesign 側のみ上書き
    (v3 に戻す例: IRODORI_CHECKPOINT_IRODORI=Aratako/Irodori-TTS-500M-v3
                 IRODORI_CHECKPOINT_VOICEDESIGN=Aratako/Irodori-TTS-600M-v3-VoiceDesign)
  - チェックポイント取得は download_hf_checkpoint() を使用
    （v4 はリポジトリ同梱の tokenizer/ アセットも必要なため）。
  - max_ref_seconds=None でチェックポイント推奨値に委譲
    （v4-Small=120秒、メタデータの無い旧チェックポイントは30秒）。

`ref_wav` in the irodori endpoint is a path on the *bridge host* filesystem
(i.e. this PC) — since FlowMinds and the bridge run on the same machine this
avoids multipart uploads and the per-request DACVAE latent encode cost stays
amortised across calls with the same reference.

FlowMinds 自動セットアップ対応 (2026-10-20, bridge protocol 2):
  - GET /api/flowminds/health … 身元確認（認証なし）。FlowMinds はこの応答で
    「Irodori-TTS のブリッジである」ことを確かめる（ポート 8080 の取り違え防止）。
  - IRODORI_BRIDGE_TOKEN … 設定されていれば、health 以外の要求でヘッダー
    X-FlowMinds-Token を確かめる（FlowMinds が自動で入れた環境で、起動ごとに渡す）。
    手動起動（未設定）は今までどおり認証なし。
  - CORS … 許す Origin は FlowMinds の画面（file:// / null / localhost）だけ。
    IRODORI_ALLOWED_ORIGIN_REGEX で上書きできる。
  - FLOWMINDS_PARENT_PID … 設定されていれば、その PID のプロセス（FlowMinds）が
    居なくなったら自分も終わる。
  - ref_wav … 許す場所（IRODORI_REF_DIRS、既定は %APPDATA%\\flowminds-ai）の中の
    音声ファイルだけ。
  - 要求の上限（文字数・ステップ数）と、同時に合成する数の上限（1つずつ・待ちは数件まで）。
"""

from __future__ import annotations

import dataclasses
import hmac
import io
import os
import re
import threading
import time
import traceback
from typing import Optional

import numpy as np
import soundfile as sf
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from irodori_tts.inference_runtime import (
    InferenceRuntime,
    RuntimeKey,
    SamplingRequest,
    default_runtime_device,
    download_hf_checkpoint,
)

# 入っている Irodori-TTS の世代（V4 と V5 は呼び方が違う）
ENGINE = 5 if any(f.name == "voice_caption" for f in dataclasses.fields(SamplingRequest)) else 4
if ENGINE == 4:
    from irodori_tts.inference_runtime import resolve_cfg_scales

# duration predictor により出力長は自動推定される（seconds=None）。
# 念のため上限を MAX_SECONDS でキャップする。
MAX_SECONDS = 30.0

_DEFAULT_CHECKPOINT = "Aratako/Irodori-TTS-v5-Small" if ENGINE == 5 else "Aratako/Irodori-TTS-v4-Small"
_shared_override = os.environ.get("IRODORI_CHECKPOINT", _DEFAULT_CHECKPOINT)
_CHECKPOINT_SOURCES = {
    "irodori": os.environ.get("IRODORI_CHECKPOINT_IRODORI", _shared_override),
    "voicedesign": os.environ.get("IRODORI_CHECKPOINT_VOICEDESIGN", _shared_override),
}

_device = os.environ.get("IRODORI_DEVICE", default_runtime_device())
# bf16 は CUDA / XPU でのみ許可。CPU / MPS では fp32 を既定にする。
_default_precision = "bf16" if _device in ("cuda", "xpu") else "fp32"
_precision = os.environ.get("IRODORI_PRECISION", _default_precision)
_codec_repo = os.environ.get("IRODORI_CODEC_REPO", "Aratako/Semantic-DACVAE-Japanese-32dim")

# チェックポイントソース単位でキャッシュ（v4 では両モードが同一ランタイムを共有する）
_runtimes: dict[str, InferenceRuntime] = {}
_runtimes_lock = threading.Lock()

BRIDGE_PROTOCOL = 2
_TOKEN = os.environ.get("IRODORI_BRIDGE_TOKEN", "")

# 要求の上限
MAX_TEXT_CHARS = 1000
MAX_CAPTION_CHARS = 1000
MAX_NUM_STEPS = 100
# 合成は GPU を使うので1つずつ。待っている要求がこれを超えたら 503 を返す
MAX_WAITING = 4
_synth_lock = threading.Lock()
_waiting = 0
_waiting_lock = threading.Lock()

# 参照音声として読んでよい場所と種類
_REF_EXTS = (".wav", ".flac", ".mp3", ".ogg")


def _ref_dirs() -> list[str]:
    raw = os.environ.get("IRODORI_REF_DIRS")
    if raw:
        dirs = [d for d in raw.split(os.pathsep) if d.strip()]
    else:
        appdata = os.environ.get("APPDATA", "")
        dirs = [os.path.join(appdata, "flowminds-ai")] if appdata else []
    return [os.path.normcase(os.path.realpath(d)) for d in dirs]


_ALLOWED_REF_DIRS = _ref_dirs()

app = FastAPI(title="Irodori-TTS Bridge")

# 許す Origin: 配布版の画面（file:// から来る "null" / "file://"）と開発時の localhost
_ORIGIN_REGEX = os.environ.get(
    "IRODORI_ALLOWED_ORIGIN_REGEX",
    r"^(null|file://.*|https?://(localhost|127\.0\.0\.1)(:\d+)?)$",
)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-FlowMinds-Token"],
)

_PUBLIC_PATHS = {"/api/flowminds/health", "/health"}


@app.middleware("http")
async def _guard(request: Request, call_next):
    # Origin がある要求（ブラウザの画面から）は、許した Origin だけ通す。
    # CORS の事前確認が要らない単純な要求でも、合成などの処理を走らせないため
    origin = request.headers.get("origin")
    if origin is not None and not re.match(_ORIGIN_REGEX, origin):
        return JSONResponse(status_code=403, content={"detail": "origin not allowed"})
    # トークン（設定されているときだけ）。事前確認（OPTIONS）と身元確認は通す
    if _TOKEN and request.method != "OPTIONS" and request.url.path not in _PUBLIC_PATHS:
        got = request.headers.get("x-flowminds-token", "")
        if not hmac.compare_digest(got.encode(), _TOKEN.encode()):
            return JSONResponse(status_code=401, content={"detail": "invalid token"})
    return await call_next(request)


def _watch_parent() -> None:
    """FLOWMINDS_PARENT_PID のプロセスが居なくなったら自分も終わる（FlowMinds が異常終了したとき用）"""
    raw = os.environ.get("FLOWMINDS_PARENT_PID", "")
    if not raw.isdigit():
        return
    pid = int(raw)

    def alive() -> bool:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return False
            try:
                # WAIT_TIMEOUT (0x102) なら生きている
                return kernel32.WaitForSingleObject(handle, 0) == 0x102
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def loop() -> None:
        while True:
            time.sleep(3)
            if not alive():
                print(f"[bridge] parent process {pid} is gone. exiting.", flush=True)
                os._exit(0)

    threading.Thread(target=loop, name="parent-watch", daemon=True).start()


_watch_parent()


def _check_ref_wav(ref_wav: Optional[str]) -> Optional[str]:
    """参照音声は許す場所の中の音声ファイルだけ。実体のパス（リンクをたどった先）で確かめる"""
    if ref_wav is None or ref_wav.strip() == "":
        return None
    real = os.path.normcase(os.path.realpath(ref_wav))
    if not real.endswith(_REF_EXTS):
        raise HTTPException(status_code=400, detail="ref_wav must be an audio file")
    if not any(real == d or real.startswith(d + os.sep) for d in _ALLOWED_REF_DIRS):
        raise HTTPException(status_code=403, detail="ref_wav is outside the allowed folders")
    if not os.path.isfile(real):
        raise HTTPException(status_code=400, detail=f"ref_wav file not found: {ref_wav}")
    return ref_wav


def _resolve_checkpoint_path(source: str) -> str:
    """ローカルの .pt/.safetensors パスはそのまま、それ以外は HF repo id として取得する。"""
    if source.lower().endswith((".pt", ".safetensors")) and os.path.isfile(source):
        return source
    return download_hf_checkpoint(source)


def _get_runtime(mode: str) -> InferenceRuntime:
    if mode not in _CHECKPOINT_SOURCES:
        raise HTTPException(status_code=400, detail=f"Unknown mode: {mode}")
    source = _CHECKPOINT_SOURCES[mode]
    with _runtimes_lock:
        rt = _runtimes.get(source)
        if rt is not None:
            return rt
        return _load_runtime(mode, source)


def _load_runtime(mode: str, source: str) -> InferenceRuntime:
    print(f"[bridge] Loading runtime for mode={mode} from {source} ...", flush=True)
    checkpoint_path = _resolve_checkpoint_path(source)
    v4_only = {"compile_model": False, "compile_dynamic": False} if ENGINE == 4 else {}
    rt = InferenceRuntime.from_key(
        RuntimeKey(
            checkpoint=checkpoint_path,
            model_device=_device,
            codec_repo=_codec_repo,
            model_precision=_precision,
            codec_device=_device,
            codec_precision=_precision,
            codec_deterministic_encode=True,
            codec_deterministic_decode=True,
            **v4_only,
        )
    )
    _runtimes[source] = rt
    print(f"[bridge] Runtime ready ({source})", flush=True)
    return rt


def _use_speaker_condition(runtime: InferenceRuntime) -> bool:
    # v4 の ModelConfig は use_speaker_condition が None (=自動解決) の場合がある。
    # 解決済みプロパティを優先し、旧チェックポイントの生フラグへフォールバックする。
    resolved = getattr(runtime.model_cfg, "use_speaker_condition_resolved", None)
    if resolved is not None:
        return bool(resolved)
    return bool(runtime.model_cfg.use_speaker_condition)


# V5 が演技のタグとして解釈する記号。本文に含まれていても言葉は読めるように、記号だけ外す
_V5_TAG_MARKS = re.compile(r"[\[\]<>［］＜＞]")


def _split_caption(
    caption: Optional[str],
    voice_caption: Optional[str],
    style_caption: Optional[str],
    has_ref: bool,
) -> tuple[Optional[str], Optional[str]]:
    """V5 に渡す (声質, 話し方) を決める。参照音声があるときの声質は渡さない"""
    if voice_caption is None and style_caption is None:
        # 分けて送らない画面（古い FlowMinds・参照音声の生成など）。
        # FlowMinds は caption の末尾に「話し方は◯◯。」を足して送る
        text = (caption or "").strip()
        head, sep, tail = text.rpartition("話し方は")
        # 末尾に足された文だけを分ける（声の説明の途中にある同じ言葉は切らない）
        if sep and (not head or head[-1] in "。．.!！?？"):
            voice_caption, style_caption = head, sep + tail
        else:
            voice_caption = text
    voice = None if has_ref else (voice_caption or "").strip() or None
    return voice, (style_caption or "").strip() or None


def _fit_caption(runtime: InferenceRuntime, label: str, caption: Optional[str], limit: int) -> Optional[str]:
    """V5 は上限を超える説明文をエラーにするので、V4 と同じように後ろを切り詰める"""
    if caption is None:
        return None
    while caption and runtime.caption_tokenizer.encode(f"{label}: {caption}").numel() > limit:
        caption = caption[: int(len(caption) * 0.9)]
    return caption or None


def _build_request_v5(
    text: str,
    num_steps: int,
    caption: Optional[str],
    voice_caption: Optional[str],
    style_caption: Optional[str],
    ref_wav: Optional[str],
    seed: Optional[int],
    cfg_scale_text: float,
    cfg_scale_caption: float,
    cfg_scale_speaker: float,
    truncation_factor: Optional[float],
) -> SamplingRequest:
    ref_wav = _check_ref_wav(ref_wav)
    voice, style = _split_caption(caption, voice_caption, style_caption, ref_wav is not None)
    text = _V5_TAG_MARKS.sub("", text)
    if not text.strip():
        raise HTTPException(status_code=400, detail="text is empty")
    return SamplingRequest(
        text=text,
        voice_caption=voice,
        style_caption=style,
        ref_wav=ref_wav,
        max_seconds=MAX_SECONDS,
        num_steps=int(num_steps),
        seed=seed,
        cfg_scale_text=float(cfg_scale_text),
        cfg_scale_speaker=float(cfg_scale_speaker),
        # FlowMinds の「caption の強さ」は1つ。既定の 5.0 が V5 の既定（声質 3.0・話し方 5.0）になる比で分ける
        cfg_scale_voice=float(cfg_scale_caption) * 0.6,
        cfg_scale_style=float(cfg_scale_caption),
        truncation_factor=truncation_factor,
    )


def _build_request(
    runtime: InferenceRuntime,
    text: str,
    num_steps: int,
    caption: Optional[str],
    ref_wav: Optional[str],
    seed: Optional[int],
    cfg_scale_text: float,
    cfg_scale_caption: float,
    cfg_scale_speaker: float,
    truncation_factor: Optional[float],
) -> SamplingRequest:
    use_caption = bool(
        runtime.model_cfg.use_caption_condition
        and caption is not None
        and caption.strip() != ""
    )
    ref_wav = _check_ref_wav(ref_wav)
    use_speaker = _use_speaker_condition(runtime)
    no_ref = not (use_speaker and ref_wav is not None)

    cfg_text, cfg_caption, cfg_speaker, _messages = resolve_cfg_scales(
        cfg_guidance_mode="independent",
        cfg_scale_text=float(cfg_scale_text),
        cfg_scale_caption=float(cfg_scale_caption),
        cfg_scale_speaker=float(cfg_scale_speaker),
        cfg_scale=None,
        use_caption_condition=use_caption,
        use_speaker_condition=use_speaker,
    )

    return SamplingRequest(
        text=text,
        caption=caption if use_caption else None,
        ref_wav=ref_wav if (use_speaker and not no_ref) else None,
        ref_latent=None,
        no_ref=no_ref,
        ref_normalize_db=-16.0,
        ref_ensure_max=True,
        num_candidates=1,
        decode_mode="sequential",
        seconds=None,  # duration predictor による自動長予測
        duration_scale=1.0,
        max_seconds=MAX_SECONDS,
        max_ref_seconds=None,  # チェックポイント推奨値（v4-Small=120s、旧=30s）
        max_text_len=None,
        max_caption_len=None,
        num_steps=int(num_steps),
        cfg_scale_text=cfg_text,
        cfg_scale_caption=cfg_caption,
        cfg_scale_speaker=cfg_speaker,
        cfg_guidance_mode="independent",
        cfg_scale=None,
        cfg_min_t=0.5,
        cfg_max_t=1.0,
        truncation_factor=truncation_factor,
        rescale_k=None,
        rescale_sigma=None,
        context_kv_cache=True,
        speaker_kv_scale=None,
        speaker_kv_min_t=None,
        speaker_kv_max_layers=None,
        seed=seed,
        trim_tail=True,
        tail_window_size=20,
        tail_std_threshold=0.05,
        tail_mean_threshold=0.1,
    )


def _synthesize_wav(
    mode: str,
    text: str,
    num_steps: int,
    caption: Optional[str],
    ref_wav: Optional[str],
    seed: Optional[int],
    cfg_scale_text: float,
    cfg_scale_caption: float,
    cfg_scale_speaker: float,
    truncation_factor: Optional[float],
    voice_caption: Optional[str] = None,
    style_caption: Optional[str] = None,
) -> bytes:
    # リクエスト内容を可視化（参照音声が使われているか、seedが固定されているか、等の確認用）
    ref_info = f"ref_wav={ref_wav!r}" if ref_wav else "no_ref"
    print(
        f"[bridge] mode={mode} steps={num_steps} seed={seed} "
        f"cfg(t/c/s)={cfg_scale_text}/{cfg_scale_caption}/{cfg_scale_speaker} "
        f"trunc={truncation_factor} {ref_info} text={text[:40]!r}",
        flush=True,
    )
    global _waiting
    with _waiting_lock:
        if _waiting >= MAX_WAITING:
            raise HTTPException(status_code=503, detail="too many requests waiting")
        _waiting += 1
    try:
        with _synth_lock:
            return _synthesize_locked(
                mode, text, num_steps, caption, ref_wav, seed,
                cfg_scale_text, cfg_scale_caption, cfg_scale_speaker, truncation_factor,
                voice_caption, style_caption,
            )
    finally:
        with _waiting_lock:
            _waiting -= 1


def _synthesize_locked(
    mode: str,
    text: str,
    num_steps: int,
    caption: Optional[str],
    ref_wav: Optional[str],
    seed: Optional[int],
    cfg_scale_text: float,
    cfg_scale_caption: float,
    cfg_scale_speaker: float,
    truncation_factor: Optional[float],
    voice_caption: Optional[str] = None,
    style_caption: Optional[str] = None,
) -> bytes:
    runtime = _get_runtime(mode)
    common = dict(
        text=text,
        num_steps=num_steps,
        caption=caption,
        ref_wav=ref_wav,
        seed=seed,
        cfg_scale_text=cfg_scale_text,
        cfg_scale_caption=cfg_scale_caption,
        cfg_scale_speaker=cfg_scale_speaker,
        truncation_factor=truncation_factor,
    )
    if ENGINE == 5:
        request = _build_request_v5(voice_caption=voice_caption, style_caption=style_caption, **common)
        request.voice_caption = _fit_caption(runtime, "Voice", request.voice_caption, runtime.defaults.max_voice_len)
        request.style_caption = _fit_caption(runtime, "Style", request.style_caption, runtime.defaults.max_style_len)
        try:
            result = runtime.synthesize(request, log_fn=None)
        except ValueError as exc:  # 本文が空になる・値が範囲外など、要求の側の問題
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        request = _build_request(runtime=runtime, **common)
        result = runtime.synthesize(request, log_fn=None)

    audio = result.audio
    if hasattr(audio, "detach"):
        audio = audio.detach().float().cpu().numpy()
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim == 2:
        audio = audio[0]

    buf = io.BytesIO()
    sf.write(buf, audio, int(result.sample_rate), format="WAV", subtype="PCM_16")
    return buf.getvalue()


class IrodoriRequest(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    num_steps: int = Field(default=40, ge=1, le=MAX_NUM_STEPS)
    ref_wav: Optional[str] = None
    seed: Optional[int] = None
    cfg_scale_text: float = 3.0
    cfg_scale_speaker: float = 5.0
    truncation_factor: Optional[float] = None


class VoiceDesignRequest(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    caption: str = Field(default="", max_length=MAX_CAPTION_CHARS)
    # V5 用（声質と話し方を分けたもの）。V4 では使わず caption を使う
    voice_caption: Optional[str] = Field(default=None, max_length=MAX_CAPTION_CHARS)
    style_caption: Optional[str] = Field(default=None, max_length=MAX_CAPTION_CHARS)
    num_steps: int = Field(default=40, ge=1, le=MAX_NUM_STEPS)
    # 3-branch (text + ref_wav + caption)。
    # ref_wav を指定すると参照音声で声質を固定しつつ caption でスタイル制御できる。
    ref_wav: Optional[str] = None
    seed: Optional[int] = None
    cfg_scale_text: float = 3.0
    cfg_scale_caption: float = 3.0
    cfg_scale_speaker: float = 5.0
    truncation_factor: Optional[float] = None


@app.get("/")
def root():
    return {
        "ok": True,
        "service": "irodori-tts-bridge",
        "engine": ENGINE,
        "device": _device,
        "precision": _precision,
        "checkpoints": _CHECKPOINT_SOURCES,
        "loaded_checkpoints": list(_runtimes.keys()),
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/flowminds/health")
def flowminds_health():
    """身元確認（認証なし）。FlowMinds はこれで Irodori-TTS のブリッジかどうかを確かめる"""
    return {
        "service": "irodori-tts-bridge",
        "protocol": BRIDGE_PROTOCOL,
        "engine": ENGINE,
        "device": _device,
        "precision": _precision,
        "checkpoints": _CHECKPOINT_SOURCES,
        "loaded": list(_runtimes.keys()),
        "auth": bool(_TOKEN),
    }


@app.post("/api/irodori/v1/tts")
def tts_irodori(req: IrodoriRequest):
    try:
        wav = _synthesize_wav(
            mode="irodori",
            text=req.text,
            num_steps=req.num_steps,
            caption=None,
            ref_wav=req.ref_wav,
            seed=req.seed,
            cfg_scale_text=req.cfg_scale_text,
            cfg_scale_caption=3.0,
            cfg_scale_speaker=req.cfg_scale_speaker,
            truncation_factor=req.truncation_factor,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        print("[bridge] synthesis failed:\n" + tb, flush=True)
        raise HTTPException(status_code=500, detail=f"synthesis failed: {exc}") from exc
    return Response(content=wav, media_type="audio/wav")


@app.post("/api/voicedesign/v1/tts")
def tts_voicedesign(req: VoiceDesignRequest):
    try:
        wav = _synthesize_wav(
            mode="voicedesign",
            text=req.text,
            num_steps=req.num_steps,
            caption=req.caption,
            voice_caption=req.voice_caption,
            style_caption=req.style_caption,
            ref_wav=req.ref_wav,
            seed=req.seed,
            cfg_scale_text=req.cfg_scale_text,
            cfg_scale_caption=req.cfg_scale_caption,
            cfg_scale_speaker=req.cfg_scale_speaker,
            truncation_factor=req.truncation_factor,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        print("[bridge] synthesis failed:\n" + tb, flush=True)
        raise HTTPException(status_code=500, detail=f"synthesis failed: {exc}") from exc
    return Response(content=wav, media_type="audio/wav")
