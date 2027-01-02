"""掛け合いの見本を、声の組み合わせごとに作る。使い方: make.py ENGINE（voicevox / aivis）"""
import io
import json
import re
import sys
import urllib.parse
import urllib.request
import wave
from pathlib import Path

import lameenc
import numpy as np

ENGINE = sys.argv[1]
BASE = {"voicevox": "http://127.0.0.1:50021", "aivis": "http://127.0.0.1:10101"}[ENGINE]
PAIRS = json.loads(Path("sample/pairs.json").read_text())[ENGINE]
YOMI = {"減った分": "減ったぶん", "1通": "いっつう", "BBC": "ビービーシー", "日本郵便": "にっぽんゆうびん",
        "北日本": "きたにほん", "東日本": "ひがしにほん", "据え置く": "すえおく"}
RATE = 44100 if ENGINE == "aivis" else 24000


def call(path, params=None, body=None, method="POST"):
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(url, method=method, data=data, headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=600).read()


speakers = json.loads(call("/speakers", method="GET"))
print("SPEAKERS", " / ".join(f"{s['name']}({','.join(x['name'] for x in s['styles'])})" for s in speakers))


def sid(v):
    return next(x["id"] for s in speakers if s["name"] == v["name"]
                for x in s["styles"] if x["name"] == v["style"])


lines = [l.split(": ", 1) for l in Path("sample/script.txt").read_text().splitlines() if l.strip()]
out = Path("out")
out.mkdir(exist_ok=True)
for pair in PAIRS:
    parts = []
    for who, text in lines:
        v, spoken = pair[who], text
        for a, b in YOMI.items():
            spoken = spoken.replace(a, b)
        chunk = []
        for s in re.findall(r"[^。]+。", spoken):
            q = json.loads(call("/audio_query", {"text": s, "speaker": sid(v)}))
            if pair is PAIRS[0]:
                kana = "".join(m["text"] for p in q["accent_phrases"] for m in p["moras"])
                print("YOMI", s, "→", kana)
            q.update(speedScale=v.get("speed", 1.05), prePhonemeLength=0.04, postPhonemeLength=0.16,
                     outputSamplingRate=RATE, outputStereo=False)
            if "intonation" in v:
                q["intonationScale"] = v["intonation"]
            with wave.open(io.BytesIO(call("/synthesis", {"speaker": sid(v)}, q))) as w:
                chunk.append(np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32))
        pcm = np.concatenate(chunk)
        voiced = pcm[np.abs(pcm) > 300]  # 2人の音量をそろえる
        gain = min(32768 * 0.1 / np.sqrt(np.mean(voiced ** 2)), 32768 * 0.84 / np.abs(pcm).max())
        gap = 0.7 if text.startswith(("きょうは", "では、続いて", "ここまで")) else 0.12
        parts += [np.zeros(int(RATE * gap), np.float32), pcm * gain]
    pcm = np.concatenate(parts + [np.zeros(RATE // 2, np.float32)]).astype(np.int16)
    enc = lameenc.Encoder()
    enc.set_bit_rate(96)
    enc.set_in_sample_rate(RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    (out / f"{pair['file']}.mp3").write_bytes(bytes(enc.encode(pcm.tobytes())) + bytes(enc.flush()))
    print("DONE", pair["file"], f"{len(pcm) / RATE:.0f} 秒")
