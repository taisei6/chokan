"""Gemini の2人会話で見本を作る。1組につき API を1回だけ呼ぶ（無料枠は1日の回数が少ない）。"""
import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request
import wave
from pathlib import Path

import lameenc

KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DRY = "--dry" in sys.argv
if not KEY and not DRY:
    print("::error::GEMINI_API_KEY が登録されていません")
    sys.exit(1)

MODEL = "gemini-3.8-flash-tts"
STYLE = {
    "進行": "朝のラジオの進行役。明るく親しみやすく、自然な会話の調子で。素朴に疑問を持って尋ねる",
    "解説": "朝のラジオの解説役。落ち着いて温かく、隣の人に話して聞かせるように。大事な数字は少しゆっくり",
}
PAIRS = [
    {"file": "G1_sulafat_charon", "進行": "Sulafat", "解説": "Charon"},
    {"file": "G2_achird_sadaltager", "進行": "Achird", "解説": "Sadaltager"},
]
lines = [l.split(": ", 1) for l in Path("sample/script_full.txt").read_text().splitlines() if l.strip()]


def body(pair):
    return {
        "model": MODEL,
        "input": [{"type": "user_input", "content": [
            {"type": "text", "text": text,
             "annotations": [{"type": "speech_metadata", "speaker": who, "style": STYLE[who]}]}
            for who, text in lines]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": {"speakers": [
            {"speaker": "進行", "voice": pair["進行"]}, {"speaker": "解説", "voice": pair["解説"]}]}},
    }


def find_audio(node):
    """応答の中から音声のデータを探す。"""
    if isinstance(node, dict):
        if isinstance(node.get("data"), str) and len(node["data"]) > 10000:
            return node["data"]
        node = list(node.values())
    if isinstance(node, list):
        for x in node:
            found = find_audio(x)
            if found:
                return found
    return None


if DRY:
    print(json.dumps(body(PAIRS[0]), ensure_ascii=False, indent=1)[:900])
    print(len(lines), "発言", sum(len(t) for _, t in lines), "字")
    sys.exit(0)

out = Path("out")
out.mkdir(exist_ok=True)
failed = 0
for pair in PAIRS:
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/interactions",
                                 data=json.dumps(body(pair)).encode(),
                                 headers={"x-goog-api-key": KEY, "Content-Type": "application/json"})
    try:
        res = json.loads(urllib.request.urlopen(req, timeout=600).read())
    except urllib.error.HTTPError as e:
        print("NG", pair["file"], e.code, e.read().decode(errors="replace")[:800])
        failed += 1
        continue
    print("USAGE", pair["file"], json.dumps(res.get("usage", {}), ensure_ascii=False))
    data = find_audio(res)
    if not data:
        print("NG", pair["file"], "音声がありません", list(res))
        failed += 1
        continue
    with wave.open(io.BytesIO(base64.b64decode(data))) as w:
        rate, ch, n, pcm = w.getframerate(), w.getnchannels(), w.getnframes(), w.readframes(w.getnframes())
    enc = lameenc.Encoder()
    enc.set_bit_rate(96)
    enc.set_in_sample_rate(rate)
    enc.set_channels(ch)
    enc.set_quality(2)
    (out / f"{pair['file']}.mp3").write_bytes(bytes(enc.encode(pcm)) + bytes(enc.flush()))
    print("DONE", pair["file"], f"{n / rate:.0f} 秒")
sys.exit(1 if failed == len(PAIRS) else 0)
