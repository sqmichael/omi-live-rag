"""
Whisper + Pyannote Diarization Server (WebSocket)

Real-time transcription server with speaker diarization for Omi.
Accepts audio chunks over WebSocket, returns transcriptions with speaker labels.

Usage:
    uvicorn server:app --host 0.0.0.0 --port 8043
"""

import io
import os
import asyncio
import tempfile
import logging
import wave
import struct
from typing import Optional
from collections import deque

import httpx
import torch
import numpy as np
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, File, UploadFile, Form
from fastapi.responses import JSONResponse

SIDECAR_URL = os.environ.get("SIDECAR_URL", "http://127.0.0.1:8042")
SIDECAR_FORWARD_TIMEOUT = 3.0

log = logging.getLogger("whisper-server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Whisper Diarization Server")

_whisper_model = None
_diarize_pipeline = None

WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3")
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
COMPUTE_TYPE = "float16" if DEVICE == "cuda" else "int8"
HF_TOKEN = os.environ.get("HF_TOKEN", "")
SAMPLE_RATE = 16000
CHUNK_DURATION_S = 3.0


def get_whisper_model():
    global _whisper_model
    if _whisper_model is not None:
        return _whisper_model

    from faster_whisper import WhisperModel

    log.info(f"Loading Whisper model '{WHISPER_MODEL}' on {DEVICE} ({COMPUTE_TYPE})...")
    _whisper_model = WhisperModel(WHISPER_MODEL, device=DEVICE, compute_type=COMPUTE_TYPE)
    log.info("Whisper model loaded")
    return _whisper_model


def get_diarize_pipeline():
    global _diarize_pipeline
    if _diarize_pipeline is not None:
        return _diarize_pipeline

    if not HF_TOKEN:
        log.warning("HF_TOKEN not set - diarization disabled")
        return None

    from pyannote.audio import Pipeline

    log.info("Loading pyannote diarization pipeline...")
    _diarize_pipeline = Pipeline.from_pretrained(
        "pyannote/speaker-diarization-3.1",
        use_auth_token=HF_TOKEN,
    )

    if DEVICE == "cuda":
        import torch

        _diarize_pipeline.to(torch.device("cuda"))

    log.info("Diarization pipeline loaded")
    return _diarize_pipeline


def transcribe_audio(audio_data: np.ndarray, language: Optional[str] = None) -> dict:
    """Transcribe audio array and return segments with speaker labels."""
    model = get_whisper_model()

    log.info(
        f"Audio stats: min={audio_data.min():.4f}, max={audio_data.max():.4f}, "
        f"mean={audio_data.mean():.4f}, std={audio_data.std():.4f}"
    )

    segments_raw, info = model.transcribe(
        audio_data,
        language=language,
        beam_size=5,
        vad_filter=False,
        condition_on_previous_text=False,
        no_speech_threshold=-1.0,
        log_prob_threshold=2.4,
    )

    segments_list = list(segments_raw)

    if not segments_list:
        return {"text": "", "segments": [], "language": info.language}

    diarize = get_diarize_pipeline()
    speaker_map = {}

    if diarize:
        try:
            import soundfile as sf

            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                sf.write(tmp.name, audio_data, SAMPLE_RATE)
                diarization = diarize(tmp.name)
                os.unlink(tmp.name)

            annotation = getattr(diarization, "speaker_diarization", diarization)

            for turn, _, speaker in annotation.itertracks(yield_label=True):
                for t in range(int(turn.start * 10), int(turn.end * 10)):
                    speaker_map[t / 10.0] = speaker
        except Exception as e:
            log.warning(f"Diarization failed: {e}")

    result_segments = []
    for seg in segments_list:
        mid_time = (seg.start + seg.end) / 2
        speaker = speaker_map.get(round(mid_time, 1), "SPEAKER_00")
        result_segments.append({
            "start": seg.start,
            "end": seg.end,
            "text": seg.text.strip(),
            "speaker": speaker,
            "is_user": speaker == "SPEAKER_00",
        })

    HALLUCINATION_PATTERNS = [
        "thank you", "thanks for watching", "subscribe", "like and subscribe",
        "see you", "goodbye", "bye bye", "take care", "have a nice day",
        "\u3054\u8996\u8074", "\u3042\u308a\u304c\u3068\u3046", "takk for",
    ]

    filtered_segments = []
    for s in result_segments:
        text_lower = s["text"].lower().strip()
        if any(pattern in text_lower for pattern in HALLUCINATION_PATTERNS):
            log.debug(f"Filtered hallucination: {s['text']}")
            continue
        if len(text_lower) < 3:
            continue
        filtered_segments.append(s)

    full_text = " ".join(s["text"] for s in filtered_segments)

    return {"text": full_text, "segments": filtered_segments, "language": info.language}


@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ready",
        "device": DEVICE,
        "whisper_model": WHISPER_MODEL,
        "diarization": "enabled" if HF_TOKEN else "disabled",
    })


async def websocket_transcribe(websocket: WebSocket, language: str = "en"):
    """
    WebSocket handler for real-time transcription.

    Protocol:
    - Client sends binary audio chunks (16-bit PCM, 16kHz, mono)
    - Server transcribes every CHUNK_DURATION_S seconds of audio
    - Returns JSON: {"text": "...", "segments": [...], "is_final": false}
    - Also forwards each segment to the sidecar at SIDECAR_URL/segment
    """
    await websocket.accept()
    log.info(f"WebSocket client connected, language={language}")

    audio_buffer = bytearray()
    chunk_samples = int(SAMPLE_RATE * CHUNK_DURATION_S)
    chunk_bytes = chunk_samples * 2
    first_chunk = True

    try:
        while True:
            data = await websocket.receive_bytes()

            if first_chunk:
                log.info(
                    f"First chunk: {len(data)} bytes, first 20 bytes: {data[:20].hex()}"
                )
                try:
                    with open("/tmp/omi-audio-sample.raw", "wb") as f:
                        f.write(data)
                except Exception:
                    pass
                first_chunk = False
            elif len(audio_buffer) < 160000:
                try:
                    with open("/tmp/omi-audio-sample.raw", "ab") as f:
                        f.write(data)
                except Exception:
                    pass

            audio_buffer.extend(data)

            while len(audio_buffer) >= chunk_bytes:
                audio_chunk = np.frombuffer(
                    bytes(audio_buffer[:chunk_bytes]), dtype=np.int16
                )
                audio_float = audio_chunk.astype(np.float32) / 32768.0

                # Apply 30dB gain
                audio_float = audio_float * 32.0
                audio_float = np.clip(audio_float, -1.0, 1.0)

                peak = np.abs(audio_float).max()
                log.info(f"Boosted audio: peak {peak:.4f} after 30dB gain")

                result = transcribe_audio(audio_float, language=language)

                if result["text"].strip():
                    response = {
                        "text": result["text"],
                        "segments": result["segments"],
                        "is_final": False,
                    }
                    await websocket.send_json(response)
                    log.info(
                        f"Transcribed: {result['text'][:50]}..."
                    )

                    log.info(f"Forwarding {len(result['segments'])} segments to sidecar")
                    for seg in result["segments"]:
                        if not seg.get("text", "").strip():
                            continue

                        try:
                            async with httpx.AsyncClient(
                                timeout=SIDECAR_FORWARD_TIMEOUT
                            ) as client:
                                resp = await client.post(
                                    f"{SIDECAR_URL}/segment",
                                    json={
                                        "text": seg["text"],
                                        "is_user": seg.get("speaker") == "SPEAKER_00",
                                        "speaker": seg.get("speaker"),
                                        "timestamp": seg.get("start"),
                                    },
                                )
                                log.info(
                                    f"Sidecar forward: {resp.status_code} for '"
                                    f"{seg['text'][:30]}'"
                                )
                        except Exception as e:
                            log.warning(f"Sidecar forward failed: {e}")

                overlap_bytes = int(SAMPLE_RATE * 0.5 * 2)
                if len(audio_buffer) > overlap_bytes:
                    audio_buffer = audio_buffer[-overlap_bytes:]
                else:
                    audio_buffer = bytearray()

    except WebSocketDisconnect:
        log.info("WebSocket client disconnected")
    except Exception as e:
        log.error(f"WebSocket error: {e}")
        await websocket.close(code=1011)


@app.websocket("/listen")
async def websocket_listen(websocket: WebSocket, language: str = "en"):
    log.info(f"Listen endpoint called with language={language}")
    await websocket_transcribe(websocket, language=language)


@app.websocket("/ws")
async def websocket_transcribe_wrapper(websocket: WebSocket, language: str = "en"):
    await websocket_transcribe(websocket, language=language)


@app.post("/v1/audio/transcriptions")
async def transcribe_rest(
    file: UploadFile = File(...),
    language: Optional[str] = Form(default="en"),
):
    content = await file.read()

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        import soundfile as sf

        audio_data, sr = sf.read(tmp_path)

        if sr != SAMPLE_RATE:
            import librosa

            audio_data = librosa.resample(
                audio_data, orig_sr=sr, target_sr=SAMPLE_RATE
            )

        result = transcribe_audio(audio_data.astype(np.float32), language=language)

        os.unlink(tmp_path)
        return result
    except Exception:
        os.unlink(tmp_path)
        raise


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8043)
