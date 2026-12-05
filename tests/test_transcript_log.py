import io
import json
import wave
from datetime import datetime

from handsfree.transcript_log import TranscriptLog, wav_duration_seconds


def _wav(seconds, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def test_wav_duration_seconds():
    assert wav_duration_seconds(_wav(1.5)) == 1.5


def test_append_writes_one_utf8_json_line_per_call(tmp_path):
    log = TranscriptLog(tmp_path / "sub" / "t.jsonl")
    log.append("Zażółć gęślą jaźń", " Zażółć  gęślą jaźń\n", "pl", "m", "api", 2.345, 812)
    log.append("Drugi", "Drugi", "pl", "m", "api", 1.0, 100)

    lines = (tmp_path / "sub" / "t.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "Zażółć" in lines[0]  # not \u-escaped
    rec = json.loads(lines[0])
    assert rec["text"] == "Zażółć gęślą jaźń"
    assert rec["raw_text"] == " Zażółć  gęślą jaźń\n"
    assert rec["audio_duration_s"] == 2.35
    assert rec["transcribe_ms"] == 812
    assert datetime.fromisoformat(rec["ts"]).tzinfo is not None
