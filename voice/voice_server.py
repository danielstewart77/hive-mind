"""
Hive Mind -- Voice Server.

Provides STT (faster-whisper) and TTS over HTTP. The TTS engine is selected at
startup via the ``TTS_ENGINE`` env var:

- ``chatterbox`` (default) -- zero-shot voice cloning from a reference WAV clip.
  Voice selection via ``voice_id`` (maps to ``minds/{voice_id}/voice_ref.wav``).
- ``kokoro`` -- fast non-cloning engine for minds that don't need a cloned
  voice. ``voice_id`` maps to a Kokoro voice name via ``KOKORO_VOICE_MAP``,
  falling back to ``KOKORO_DEFAULT_VOICE``.

The STT half (faster-whisper) is shared by both engines. The two engines ship
in separate images (Dockerfile.voice / Dockerfile.voice.kokoro) so their model
stacks never collide; this single module serves both via the toggle.
Auto-detects CUDA; falls back to CPU gracefully.
"""

import asyncio
import contextvars
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time

from core.hive_logging import configure_logging, install_fastapi_logging, log_event
from voice.stt_filters import TRANSCRIBE_OPTS, clean_transcript

log = configure_logging("hive-mind.voice")

# Check GPU compatibility BEFORE importing torch -- once torch initializes
# CUDA, it's too late to hide the device from downstream libraries.
def _check_gpu_early() -> bool:
    """Return True if CUDA GPU is usable (compute capability >= 7.0).
    If the GPU is too old, hide it via env var before torch loads."""
    try:
        import ctypes
        libcuda = ctypes.CDLL("libcuda.so.1")
        if libcuda.cuInit(0) != 0:
            return False
        dev = ctypes.c_int()
        if libcuda.cuDeviceGet(ctypes.byref(dev), 0) != 0:
            return False
        major, minor = ctypes.c_int(), ctypes.c_int()
        libcuda.cuDeviceGetAttribute(ctypes.byref(major), 75, dev)  # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR
        libcuda.cuDeviceGetAttribute(ctypes.byref(minor), 76, dev)  # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR
        if major.value < 7:
            logging.getLogger("hive-mind.voice").warning(
                "GPU compute capability %d.%d < 7.0 -- disabling CUDA",
                major.value, minor.value,
            )
            os.environ["CUDA_VISIBLE_DEVICES"] = ""
            return False
        return True
    except Exception:
        return False

_GPU_OK = _check_gpu_early()

import torch  # noqa: E402
import torchaudio  # noqa: E402
from fastapi import FastAPI, HTTPException, UploadFile  # noqa: E402
from fastapi.responses import Response  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from voice import kokoro_catalogue  # noqa: E402
from voice.kokoro_pipelines import KokoroPipelines  # noqa: E402
from voice.mind_voices import MindVoiceResolver  # noqa: E402

app = FastAPI(
    title="Hive Mind Voice Server",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
install_fastapi_logging(app, log, "voice-server")


@app.middleware("http")
async def _remember_the_callers_key(request, call_next):
    """Keep the key this request came with, for the listing it may ask."""
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    reset = _CALLER_KEY.set(token)
    try:
        return await call_next(request)
    finally:
        _CALLER_KEY.reset(reset)

_DEVICE = "cuda" if _GPU_OK and torch.cuda.is_available() else "cpu"
_WHISPER_MODEL = os.getenv("WHISPER_MODEL", "medium")

# TTS engine selection -- "chatterbox" (default, cloning) or "kokoro" (fast, non-cloning)
_TTS_ENGINE = os.getenv("TTS_ENGINE", "chatterbox").lower()
_KOKORO_LANG = os.getenv("KOKORO_LANG", "a")  # 'a' = American English
_KOKORO_DEFAULT_VOICE = os.getenv("KOKORO_DEFAULT_VOICE", "af_heart")
_KOKORO_SR = 24000  # Kokoro's native output sample rate

# Where a mind's chosen voice is read from. The broker row is a cache of the
# mind's own runtime.yaml, so a voice set on the console is in effect on the
# next spoken sentence without restarting this container.
_COMMS_URL = os.getenv("COMMS_URL", "")
# The server holds no credential of its own. The listing is asked with the key
# of the caller of this request (a bot's mind key, a person's key), which the
# gateway recognises from the one record.
_CALLER_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("caller_key", default="")
_MIND_VOICES = MindVoiceResolver(_COMMS_URL, _CALLER_KEY.get)

_whisper = None
_chatterbox_model = None
#: One pipeline per language, built on first use. The voice decides which.
_KOKORO_PIPELINES = KokoroPipelines(_KOKORO_LANG)
_kokoro_loaded = False


# ---------------------------------------------------------------------------
# Voice reference resolution
# ---------------------------------------------------------------------------
_MINDS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "minds")
_MIND_ID_TO_NAME: dict[str, str] = {}


def _load_mind_id_map() -> dict[str, str]:
    """Build {mind_id (UUID) -> short_name} by scanning minds/*/runtime.yaml.
    Lets the voice server resolve a UUID voice_id back to the on-disk folder
    name when callers (post agent_id→mind_id rename) pass the UUID.
    """
    mapping: dict[str, str] = {}
    if not os.path.isdir(_MINDS_DIR):
        return mapping
    for short_name in os.listdir(_MINDS_DIR):
        rt = os.path.join(_MINDS_DIR, short_name, "runtime.yaml")
        if not os.path.isfile(rt):
            continue
        try:
            with open(rt) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("mind_id:"):
                        mid = line.split(":", 1)[1].strip().strip('"').strip("'")
                        if mid:
                            mapping[mid] = short_name
                        break
        except OSError:
            continue
    return mapping


#: What a mind with no clip named in its record is spoken from. The original
#: single-clip convention, kept as the fallback so a mind that has never
#: picked one sounds exactly as it did before clips became selectable.
DEFAULT_CLIP = "voice_ref.wav"

#: A single path segment: a mind's directory name, or a clip's filename. A
#: leading underscore is allowed because real clips have one; a separator is
#: not. Both values reach this module off an HTTP request — the clip by way of
#: the mind's record, which a console route writes — and both are joined onto
#: a directory, so neither may contain a path.
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


def _mind_dir_name(voice_id: str) -> str | None:
    """The directory holding this mind's clips, by short name or by UUID."""
    if not _SEGMENT_RE.fullmatch(voice_id or ""):
        return None
    if os.path.isdir(os.path.join(_MINDS_DIR, voice_id)):
        return voice_id

    short = _MIND_ID_TO_NAME.get(voice_id)
    if short is None:
        # Lazy refresh: a mind may have been added since startup.
        _MIND_ID_TO_NAME.update(_load_mind_id_map())
        short = _MIND_ID_TO_NAME.get(voice_id)
    if short is None:
        # The on-disk scan only sees minds whose `runtime.yaml` lives under
        # this server's own `minds/`, which excludes every edge install — its
        # file is in its own checkout on its own machine. Such a mind can
        # still keep its recordings here, and its surface sends a UUID, so
        # without the gateway's own listing there is nothing to map that UUID
        # onto the directory holding them. That is why this host's elder mind
        # has been answering 400 on every voice note while the same request
        # by short name succeeds.
        short = _MIND_VOICES.short_name(voice_id) or None
        if short:
            _MIND_ID_TO_NAME[voice_id] = short
    if short and _SEGMENT_RE.fullmatch(short):
        return short
    return None


def _resolve_voice_ref(voice_id: str, clip: str = "") -> str | None:
    """Resolve a mind and a clip filename to the clip's path on disk.

    Accepts either the short name ("ada") or the canonical mind_id (UUID) for
    the mind. `clip` is the filename that mind names in its own record; empty
    means it names none, which resolves to the original `voice_ref.wav`.

    A clip that is named but absent resolves to nothing rather than falling
    back. Falling back would speak a reply in a voice the operator did not
    choose and had no way to notice — the clip they picked is missing, and
    that is a different problem from never having picked one.
    """
    directory = _mind_dir_name(voice_id)
    if directory is None:
        return None
    filename = (clip or "").strip() or DEFAULT_CLIP
    if not _SEGMENT_RE.fullmatch(filename):
        log.warning("TTS clip name is not a filename: %r", clip)
        return None
    path = os.path.join(_MINDS_DIR, directory, filename)
    return path if os.path.isfile(path) else None


def _named_clip(voice_id: str) -> str:
    """The clip filename this mind names in its own record, if any.

    The same path the Kokoro voice name travels: the mind's `runtime.yaml` is
    the truth, the broker row is the cache this server reads.
    """
    return _MIND_VOICES.resolve(voice_id, env_map={}, default="")


# ---------------------------------------------------------------------------
# Kokoro voice resolution
# ---------------------------------------------------------------------------
_KOKORO_VOICE_MAP: dict[str, str] = {}


def _load_kokoro_voice_map() -> dict[str, str]:
    """Build {voice_id -> kokoro_voice_name} from the KOKORO_VOICE_MAP env var.

    The env value is a JSON object mapping each mind's voice_id (short name or
    UUID) to a Kokoro voice name (e.g. ``{"ada": "af_bella"}``). Returns an
    empty map if unset or malformed.
    """
    raw = os.getenv("KOKORO_VOICE_MAP", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        log.warning("KOKORO_VOICE_MAP is not valid JSON; ignoring")
        return {}
    if not isinstance(data, dict):
        log.warning("KOKORO_VOICE_MAP is not a JSON object; ignoring")
        return {}
    return {str(k): str(v) for k, v in data.items()}


def _resolve_kokoro_voice(voice_id: str) -> str:
    """Map a voice_id to a Kokoro voice name.

    The mind's own record first, then the legacy KOKORO_VOICE_MAP for a mind
    whose code predates the field, then KOKORO_DEFAULT_VOICE. Unlike
    Chatterbox, Kokoro takes an explicit voice string on every call, so there is
    no last-used-clip cache and no cross-mind voice bleed to guard against -- a
    sane default is safe.
    """
    return _MIND_VOICES.resolve(
        voice_id, env_map=_KOKORO_VOICE_MAP, default=_KOKORO_DEFAULT_VOICE
    )


# ---------------------------------------------------------------------------
# Startup -- load all models once
# ---------------------------------------------------------------------------
@app.on_event("startup")
async def startup():
    global _whisper, _chatterbox_model, _kokoro_loaded

    # Before any model loads: a container that was not rebuilt stops loudly
    # rather than serving on old code, as the bots do. The release names the
    # version in HIVE_SURFACES_EXPECTED_VERSION.
    from surfaces import version as surfaces_version
    installed = surfaces_version.require_expected_at_start()
    log.info("voice server starting on hive-surfaces %s", installed)
    if not os.environ.get(surfaces_version.EXPECT_ENV):
        log.warning("%s is not set: the surfaces version was reported, not checked",
                    surfaces_version.EXPECT_ENV)
    log.info("Voice server starting on device: %s | TTS engine: %s", _DEVICE, _TTS_ENGINE)

    from faster_whisper import WhisperModel
    compute_type = "float16" if _DEVICE == "cuda" else "int8"
    log.info("Loading faster-whisper %s (%s)...", _WHISPER_MODEL, compute_type)
    _whisper = WhisperModel(_WHISPER_MODEL, device=_DEVICE, compute_type=compute_type)

    if _TTS_ENGINE == "kokoro":
        # The default voice's own language is warmed, not just the configured
        # one: `KOKORO_DEFAULT_VOICE` is what every reply uses until a Mind
        # names its own, and on this hive it is British while the configured
        # language is American. Warming only the latter left the pipeline that
        # actually speaks to load inside the first reply.
        _KOKORO_PIPELINES.warm()
        _KOKORO_PIPELINES.get(_KOKORO_DEFAULT_VOICE)
        _kokoro_loaded = True
        _KOKORO_VOICE_MAP.update(_load_kokoro_voice_map())
        log.info(
            "Voice server ready. TTS: Kokoro | default voice: %s | voice map entries: %d",
            _KOKORO_DEFAULT_VOICE, len(_KOKORO_VOICE_MAP),
        )
    else:
        from chatterbox.tts import ChatterboxTTS
        log.info("Loading Chatterbox TTS...")
        _chatterbox_model = ChatterboxTTS.from_pretrained(device=_DEVICE)
        _MIND_ID_TO_NAME.update(_load_mind_id_map())
        log.info("Voice server ready. TTS: Chatterbox | known mind_ids: %d", len(_MIND_ID_TO_NAME))


def _tts_ready() -> bool:
    """Whether the active TTS engine's model is loaded."""
    if _TTS_ENGINE == "kokoro":
        return _kokoro_loaded
    return _chatterbox_model is not None


# ---------------------------------------------------------------------------
# Markdown stripping for TTS
# ---------------------------------------------------------------------------
def _strip_markdown(text: str) -> str:
    """Remove markdown formatting so TTS reads clean prose, not syntax."""
    # Fenced code blocks — drop entirely (reading code aloud is useless)
    text = re.sub(r"```[\s\S]*?```", "", text)
    # Inline code
    text = re.sub(r"`[^`]+`", "", text)
    # Markdown links — keep display text
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    # Headers
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    # Bold / italic (**, *, __, _)
    text = re.sub(r"\*{1,3}([^*\n]+)\*{1,3}", r"\1", text)
    text = re.sub(r"_{1,3}([^_\n]+)_{1,3}", r"\1", text)
    # Bullet list markers
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    # Numbered list markers
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    # Em-dash / en-dash → comma pause
    text = text.replace("—", ", ").replace("–", ", ")
    # Bare URLs
    text = re.sub(r"https?://\S+", "", text)
    # Collapse whitespace
    text = re.sub(r"\n+", " ", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Sentence splitting for chunked TTS
# ---------------------------------------------------------------------------
_ABBREVIATIONS = frozenset({
    "Mr", "Mrs", "Ms", "Dr", "St", "Jr", "Sr", "vs", "etc",
    "Prof", "Gen", "Sgt", "Col", "Lt", "Capt", "Rev", "Vol",
    "Dept", "Est", "Inc", "Ltd", "Corp", "Co", "approx",
    "e.g", "i.e",
})

# Split after sentence-ending punctuation (including ellipsis) followed by
# whitespace.  The captured group keeps the punctuation attached to the
# preceding chunk during rejoin.
_SENTENCE_SPLIT_RE = re.compile(
    r"((?:\.{3}|[.!?]))"  # group 1: terminal punctuation (ellipsis or single)
    r"\s+",                # followed by whitespace (consumed, not kept)
)


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences at boundary punctuation.

    Splits on sentence-ending punctuation (.!?) followed by whitespace, while
    preserving common abbreviations (Dr., Mr., etc.).  Returns ``[text]`` as a
    single-element list if no splits are found or if input is empty/whitespace.
    """
    if not text or not text.strip():
        return [text]

    # re.split with a capture group returns [before, sep, after, sep, ...]
    parts = _SENTENCE_SPLIT_RE.split(text)

    # Rejoin: attach each captured punctuation to the preceding text fragment
    chunks: list[str] = []
    i = 0
    while i < len(parts):
        segment = parts[i]
        # If next element is a captured punctuation group, attach it
        if i + 1 < len(parts) and re.fullmatch(r"(?:\.{3}|[.!?])", parts[i + 1]):
            segment += parts[i + 1]
            i += 2
        else:
            i += 1
        if segment:
            chunks.append(segment)

    # Rejoin chunks that were split on abbreviation periods
    merged: list[str] = []
    for chunk in chunks:
        # Check if previous chunk ends with an abbreviation period
        if merged and merged[-1].endswith("."):
            last_word = merged[-1].rstrip(".").rsplit(None, 1)[-1] if merged[-1].rstrip(".") else ""
            if last_word in _ABBREVIATIONS:
                merged[-1] = merged[-1] + " " + chunk
                continue
        merged.append(chunk)

    return merged if merged else [text]


# ---------------------------------------------------------------------------
# TTS synthesis helper
# ---------------------------------------------------------------------------
def _synthesize(text: str, ref_path: str | None = None):
    """Synthesize text to a WAV tensor using Chatterbox.

    Args:
        text: The text to synthesize.
        ref_path: Optional path to a reference WAV for voice cloning.

    Returns:
        A torch tensor containing the audio waveform.
    """
    if _chatterbox_model is None:
        raise RuntimeError("TTS model not loaded")
    return _chatterbox_model.generate(text, audio_prompt_path=ref_path)


def _synthesize_kokoro(text: str, voice: str):
    """Synthesize text to a mono waveform using Kokoro.

    Kokoro does its own internal sentence chunking and yields one audio segment
    per chunk; we concatenate them into a single 1-D float array (24 kHz) that
    :func:`soundfile.write` can encode directly.

    The pipeline comes from the voice, not from this server's configured
    language: a British voice is spoken through a British front end.
    """
    if not _kokoro_loaded:
        raise RuntimeError("TTS model not loaded")
    import numpy as np

    pipeline = _KOKORO_PIPELINES.get(voice)
    segments = []
    for _, _, audio in pipeline(text, voice=voice):
        if torch.is_tensor(audio):
            audio = audio.detach().cpu().numpy()
        segments.append(np.asarray(audio).reshape(-1))
    if not segments:
        raise RuntimeError("Kokoro produced no audio")
    return np.concatenate(segments)


# ---------------------------------------------------------------------------
# Chunked TTS synthesis
# ---------------------------------------------------------------------------
def _synthesize_chunked(text: str, ref_path: str | None = None):
    """Synthesize text in sentence-sized chunks and concatenate the results.

    Splits *text* into sentences, synthesizes each independently via
    :func:`_synthesize`, and concatenates the resulting tensors along the time
    axis (``dim=-1``).  If only one sentence is detected, it delegates directly
    to :func:`_synthesize` without concatenation overhead.

    Falls back to a single-call ``_synthesize(text, ref_path)`` if any step in
    the chunked pipeline fails.
    """
    # Let RuntimeError from model-not-loaded propagate immediately
    if _chatterbox_model is None:
        raise RuntimeError("TTS model not loaded")

    chunks = _split_sentences(text)

    if len(chunks) == 1:
        return _synthesize(text, ref_path)

    try:
        tensors = []
        for chunk in chunks:
            tensors.append(_synthesize(chunk, ref_path))
        log.info("TTS chunked: %d sentences", len(chunks))
        return torch.cat(tensors, dim=-1)
    except Exception:
        log.warning(
            "Chunked synthesis failed for %d chunks; falling back to single call",
            len(chunks),
            exc_info=True,
        )
        return _synthesize(text, ref_path)


# ---------------------------------------------------------------------------
# Audio conversion helpers
# ---------------------------------------------------------------------------
def _ogg_to_wav(ogg_bytes: bytes) -> bytes:
    """Convert OGG/Opus -> 16kHz mono WAV (Whisper expects this)."""
    result = subprocess.run(
        ["ffmpeg", "-i", "pipe:0", "-f", "wav", "-ar", "16000", "-ac", "1", "pipe:1"],
        input=ogg_bytes,
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg OGG->WAV: {result.stderr.decode()}")
    return result.stdout


def _wav_to_ogg(wav_bytes: bytes, speed: float = 1.0) -> bytes:
    """Convert WAV -> OGG/Opus (Telegram voice note format). Applies atempo if speed != 1.0."""
    cmd = ["ffmpeg", "-i", "pipe:0"]
    if speed != 1.0:
        cmd += ["-af", f"atempo={speed:.3f}"]
    cmd += ["-c:a", "libopus", "-b:a", "64k", "-f", "ogg", "pipe:1"]
    result = subprocess.run(cmd, input=wav_bytes, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg WAV->OGG: {result.stderr.decode()}")
    return result.stdout


# ---------------------------------------------------------------------------
# STT endpoint
# ---------------------------------------------------------------------------
@app.post("/stt")
async def stt(file: UploadFile):
    """Transcribe uploaded audio (OGG or WAV) to text."""
    global _whisper
    if _whisper is None:
        raise HTTPException(status_code=503, detail="STT model not ready")

    audio_bytes = await file.read()

    fname = file.filename or ""
    ctype = file.content_type or ""
    if "ogg" in ctype or fname.endswith(".ogg") or fname.endswith(".oga"):
        wav_bytes = _ogg_to_wav(audio_bytes)
    else:
        wav_bytes = audio_bytes

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(wav_bytes)
        tmp_path = f.name

    try:
        try:
            segments, _ = _whisper.transcribe(tmp_path, **TRANSCRIBE_OPTS)
            text = clean_transcript(s.text for s in segments)
        except RuntimeError as exc:
            # Whisper's GPU backend (ctranslate2) fails when a CUDA support
            # library is missing or unloadable. The message varies: a bare
            # "CUDA ..." on driver faults, but "Library libcublas.so.12 is not
            # found or cannot be loaded" / cuDNN on slim images that ship torch
            # but not the full ctranslate2 CUDA stack (e.g. the Kokoro image).
            # Match GPU-library failures broadly so all of them degrade to CPU.
            msg = str(exc).lower()
            if not any(tok in msg for tok in ("cuda", "cublas", "cudnn", "libcu")):
                raise
            log.warning("GPU error in STT — reinitialising whisper on CPU: %s", exc)
            from faster_whisper import WhisperModel
            _whisper = WhisperModel(_WHISPER_MODEL, device="cpu", compute_type="int8")
            segments, _ = _whisper.transcribe(tmp_path, **TRANSCRIBE_OPTS)
            text = clean_transcript(s.text for s in segments)
    finally:
        os.unlink(tmp_path)

    log_event(log, "voice.stt.completed", audio_bytes=len(audio_bytes),
              transcript_chars=len(text), device=_DEVICE)
    return {"text": text}


# ---------------------------------------------------------------------------
# TTS endpoint
# ---------------------------------------------------------------------------
#: Every spoken reply is retimed by this before it reaches a surface; no caller
#: passes a speed. A sample played at any other tempo is a sample of a voice
#: nobody will hear, while its own words promise this is how the Mind will sound.
DEFAULT_SPEED = 0.9


class TTSRequest(BaseModel):
    text: str
    voice_id: str = "default"
    speed: float = DEFAULT_SPEED


@app.post("/tts")
async def tts(req: TTSRequest):
    """Synthesise text to OGG/Opus audio."""
    if not _tts_ready():
        raise HTTPException(status_code=503, detail="TTS not ready")

    text = _strip_markdown(req.text)

    if _TTS_ENGINE == "kokoro":
        voice = _resolve_kokoro_voice(req.voice_id)
        wav = await asyncio.to_thread(_synthesize_kokoro, text, voice)
        sample_rate = _KOKORO_SR
        engine_label = "Kokoro"
    else:
        # Off the loop: resolving the clip reads the gateway's listing, and a
        # comms that hangs rather than refuses would otherwise stall every
        # other mind's in-flight synthesis for the whole timeout.
        ref_path = await asyncio.to_thread(
            lambda: _resolve_voice_ref(req.voice_id, _named_clip(req.voice_id))
        )
        if ref_path is None:
            # Chatterbox keeps the last-used reference clip cached; passing None
            # silently reuses the previous callers voice. Fail loud at the
            # boundary so cross-mind voice bleed is impossible.
            log.warning("TTS voice_ref not found for voice_id=%r", req.voice_id)
            raise HTTPException(
                status_code=400,
                detail=f"voice_ref not found for voice_id={req.voice_id!r}",
            )
        wav = _synthesize_chunked(text, ref_path)
        sample_rate = _chatterbox_model.sr
        engine_label = "Chatterbox"

    wav_buf = io.BytesIO()
    if _TTS_ENGINE == "kokoro":
        # Kokoro returns a 1-D float array; soundfile avoids torchaudio's
        # torchcodec dependency for WAV encoding.
        import soundfile as sf
        sf.write(wav_buf, wav, sample_rate, format="WAV")
    else:
        torchaudio.save(wav_buf, wav, sample_rate, format="WAV")
    ogg_bytes = _wav_to_ogg(wav_buf.getvalue(), speed=req.speed)

    log_event(log, "voice.tts.completed", engine=engine_label,
              text_chars=len(req.text), audio_bytes=len(ogg_bytes),
              voice_id=req.voice_id, device=_DEVICE)
    return Response(content=ogg_bytes, media_type="audio/ogg")


# ---------------------------------------------------------------------------
# What this server can speak
# ---------------------------------------------------------------------------
#: What a sample says.
SAMPLE_TEXT = "Hey there, this is what I sound like."

#: One catalogue fetch is two network round trips, and the picker asks for it
#: on every page load and every sample. Short enough that a voice added to the
#: repository shows up the same day.
_CATALOGUE_TTL_SECONDS = 300.0
_catalogue_cache: tuple[float, kokoro_catalogue.Catalogue] | None = None
_catalogue_lock = asyncio.Lock()


async def _catalogue() -> kokoro_catalogue.Catalogue:
    """This server's catalogue, re-read when the cached one is stale."""
    global _catalogue_cache
    if _fresh_catalogue() is not None:
        return _fresh_catalogue()
    async with _catalogue_lock:
        # Re-checked inside the lock: whoever held it may have just fetched.
        fresh = _fresh_catalogue()
        if fresh is not None:
            return fresh
        catalogue = await asyncio.to_thread(
            kokoro_catalogue.fetch_catalogue, _KOKORO_LANG
        )
        # Neither failure is cached: the network is the thing that failed, and a
        # five-minute memory of it outlives the blip. A card that failed while
        # the listing succeeded is one of those — it leaves every description
        # empty, which must not be remembered as the card's own silence.
        if catalogue.readable and catalogue.described:
            _catalogue_cache = (time.monotonic(), catalogue)
        return catalogue


def _fresh_catalogue() -> kokoro_catalogue.Catalogue | None:
    """The cached catalogue if it is still within its life, else nothing."""
    if _catalogue_cache is None:
        return None
    if time.monotonic() - _catalogue_cache[0] >= _CATALOGUE_TTL_SECONDS:
        return None
    return _catalogue_cache[1]


@app.get("/voices")
async def voices():
    """The voices a picker may offer for this server, labelled in full.

    Only Kokoro has a catalogue: Chatterbox clones from a reference
    recording, so what it can speak as is a question about which minds have
    uploaded one, not about this server.
    """
    if _TTS_ENGINE != "kokoro":
        return {
            "engine": _TTS_ENGINE,
            "catalogue": kokoro_catalogue.unreadable_catalogue(
                "", f"{_TTS_ENGINE} has no voice catalogue"
            ).as_dict(),
        }
    catalogue = await _catalogue()
    return {
        "engine": _TTS_ENGINE,
        "default_voice": _KOKORO_DEFAULT_VOICE,
        "catalogue": catalogue.as_dict(),
    }


class VoiceSampleRequest(BaseModel):
    #: A Kokoro voice name under kokoro; a reference-clip filename under
    #: chatterbox.
    voice: str
    #: Which mind's clips `voice` names one of. Unused by kokoro, whose voices
    #: belong to the server rather than to a mind.
    voice_id: str = ""
    text: str = SAMPLE_TEXT
    speed: float = DEFAULT_SPEED


def _sample_bytes(text: str, voice: str, speed: float) -> bytes:
    """Synthesise and encode a sample. All of it blocking, all off the loop."""
    import soundfile as sf

    wav = _synthesize_kokoro(text, voice)
    wav_buf = io.BytesIO()
    sf.write(wav_buf, wav, _KOKORO_SR, format="WAV")
    return _wav_to_ogg(wav_buf.getvalue(), speed=speed)


def _clip_sample_bytes(text: str, ref_path: str, speed: float) -> bytes:
    """The same, cloning the named reference clip rather than a catalogue."""
    wav = _synthesize_chunked(text, ref_path)
    wav_buf = io.BytesIO()
    torchaudio.save(wav_buf, wav, _chatterbox_model.sr, format="WAV")
    return _wav_to_ogg(wav_buf.getvalue(), speed=speed)


@app.post("/voices/sample")
async def voices_sample(req: VoiceSampleRequest):
    """Speak a sample line in one named voice, so it can be picked by ear.

    Grades describe how a voice was trained, not what it sounds like, and
    nobody choosing a voice for a mind they talk to every day should have to
    choose from a letter. This route exists so the console can play one.

    A voice the catalogue does not offer is refused rather than quietly
    answered in the default: the operator asked to hear a particular voice, and
    hearing a different one tells them the wrong thing about their own choice.
    Under chatterbox the same rule applies to a clip the named mind does not
    have — a sample of the wrong recording is worse than no sample.
    """
    if not _tts_ready():
        raise HTTPException(status_code=503, detail="TTS not ready")
    voice = (req.voice or "").strip()
    text = _strip_markdown(req.text) or SAMPLE_TEXT

    if _TTS_ENGINE != "kokoro":
        # Under chatterbox what is being judged is a recording, not a
        # catalogued voice: the operator picked one of this mind's own clips
        # and wants to hear it before saving it as the mind's voice.
        ref_path = await asyncio.to_thread(
            _resolve_voice_ref, req.voice_id, voice
        )
        if ref_path is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{req.voice_id!r} has no reference clip named {voice!r}"
                ),
            )
        ogg_bytes = await asyncio.to_thread(
            _clip_sample_bytes, text, ref_path, req.speed
        )
        log_event(log, "voice.sample.completed", voice=voice,
                  voice_id=req.voice_id, audio_bytes=len(ogg_bytes),
                  device=_DEVICE)
        return Response(content=ogg_bytes, media_type="audio/ogg")

    if not kokoro_catalogue.offers(await _catalogue(), voice):
        raise HTTPException(
            status_code=400, detail=f"this server does not offer the voice {voice!r}"
        )
    ogg_bytes = await asyncio.to_thread(_sample_bytes, text, voice, req.speed)
    log_event(log, "voice.sample.completed", voice=voice,
              audio_bytes=len(ogg_bytes), device=_DEVICE)
    return Response(content=ogg_bytes, media_type="audio/ogg")


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------
@app.get("/health")
async def health():
    return {
        "stt": "ready" if _whisper else "loading",
        "tts": "ready" if _tts_ready() else "loading",
        "tts_engine": _TTS_ENGINE,
        "device": _DEVICE,
        "whisper_model": _WHISPER_MODEL,
        # Empty while the gateway's listing is readable. Never silent: a voice
        # server that cannot read it speaks every mind in the default voice.
        "gateway_problem": _MIND_VOICES.problem,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8422, log_config=None, access_log=False)
