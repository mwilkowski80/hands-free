# handsfree/transcript_log.py
"""
Append-only JSON Lines log of every transcription, kept so that a larger
corpus of dictated prompts can later be analysed / post-processed with an LLM.

One JSON object per line, UTF-8, e.g.:
{"ts": "2026-12-05T23:10:00.123+01:00", "text": "...", "raw_text": "...",
 "language": "pl", "model": "openai/whisper-large-v3", "mode": "api",
 "audio_duration_s": 4.2, "transcribe_ms": 812}
"""
import io
import json
import logging
import os
import threading
import wave
from datetime import datetime

logger = logging.getLogger(__name__)


def wav_duration_seconds(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


class TranscriptLog:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._lock = threading.Lock()

    def append(self, text, raw_text, language, model, mode, audio_duration_s, transcribe_ms):
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "text": text,
            "raw_text": raw_text,
            "language": language,
            "model": model,
            "mode": mode,
            "audio_duration_s": round(audio_duration_s, 2),
            "transcribe_ms": transcribe_ms,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
        logger.debug("Appended transcription to %s.", self.path)
