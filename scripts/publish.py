#!/usr/bin/env python3
"""原稿（editions/*.md）を、音声・Podcast フィード・Web ページにする。

  python scripts/publish.py check editions/2026-12-25.md   原稿の形式と長さを確かめる
  python scripts/publish.py synth [--force 2026-12-25]     まだ音声のない原稿を音声にする（VOICEVOX が要る）
  python scripts/publish.py site                           _site/ にページとフィードを作る
  python scripts/publish.py voices                         声の聞き比べ用の見本を作る（VOICEVOX が要る）
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from email.utils import format_datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EDITIONS = ROOT / "editions"
OUT_AUDIO = ROOT / "out" / "audio"
SITE = ROOT / "_site"
EPISODES = ROOT / "episodes.json"
JST = dt.timezone(dt.timedelta(hours=9))
WEEKDAYS = "月火水木金土日"

CONFIG = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8"))
REPO = os.environ.get("GITHUB_REPOSITORY", "taisei6/chokan")
OWNER, NAME = REPO.split("/")
SITE_URL = os.environ.get("SITE_URL", f"https://{OWNER}.github.io/{NAME}")
ARCHIVE_URL = f"https://github.com/{REPO}/releases/download/audio"
ENGINE = os.environ.get("VOICEVOX_URL", "http://127.0.0.1:50021")

# 原稿の長さの目安（字）。CHARS_PER_MIN は実際の音声から測った値に合わせる
CHARS_PER_MIN = CONFIG.get("chars_per_min", 340)
TARGET_MIN = CONFIG.get("target_minutes", 10)


# ---------- 原稿を読む ----------

@dataclass
class Block:
    kind: str                 # lead / h2 / h3 / p / li / src
    text: str = ""
    label: str = ""           # li の分野ラベル
    sources: list = field(default_factory=list)   # [(媒体名, URL)]


@dataclass
class Edition:
    date: dt.date
    title: str
    yomi: dict
    blocks: list

    @property
    def slug(self) -> str:
        return self.date.isoformat()

    @property
    def date_long(self) -> str:
        d = self.date
        return f"{d.year}年{d.month}月{d.day}日（{WEEKDAYS[d.weekday()]}）"

    @property
    def date_short(self) -> str:
        d = self.date
        return f"{d.month}月{d.day}日（{WEEKDAYS[d.weekday()]}）"


LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
SRC = re.compile(r"^\s*出典\s*[:：]\s*(.*)$")


def load_edition(path: Path) -> Edition:
    raw = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if not m:
        raise ValueError(f"{path.name}: 先頭に --- で囲んだ情報（date, title）がありません")
    meta = yaml.safe_load(m.group(1)) or {}
    date = meta.get("date")
    if isinstance(date, str):
        date = dt.date.fromisoformat(date)
    if not isinstance(date, dt.date):
        raise ValueError(f"{path.name}: date がありません")
    title = str(meta.get("title") or "").strip()
    if not title:
        raise ValueError(f"{path.name}: title がありません")

    blocks: list[Block] = []
    para: list[str] = []
    seen_h2 = False

    def flush():
        if para:
            blocks.append(Block("p" if seen_h2 else "lead", " ".join(para)))
            para.clear()

    for line in m.group(2).splitlines():
        s = line.strip()
        src = SRC.match(line)
        if not s:
            flush()
        elif s.startswith("# "):
            flush()                       # ページの題名は front matter の title を使う
        elif s.startswith("## "):
            flush(); seen_h2 = True
            blocks.append(Block("h2", s[3:].strip()))
        elif s.startswith("### "):
            flush()
            blocks.append(Block("h3", s[4:].strip()))
        elif src:
            flush()
            sources = LINK.findall(src.group(1))
            if blocks and blocks[-1].kind == "li" and line.startswith((" ", "\t")):
                blocks[-1].sources = sources
            else:
                blocks.append(Block("src", src.group(1), sources=sources))
        elif s.startswith(("- ", "* ")):
            flush()
            body = s[2:].strip()
            lm = re.match(r"^\*\*(.+?)\*\*[\s　:：|｜]*(.*)$", body)
            blocks.append(Block("li", lm.group(2), label=lm.group(1)) if lm else Block("li", body))
        elif blocks and blocks[-1].kind == "li" and line.startswith((" ", "\t")) and not para:
            blocks[-1].text += s          # 箇条書きの続きの行
        else:
            para.append(s)
    flush()
    return Edition(date, title, meta.get("yomi") or {}, blocks)


def plain(text: str) -> str:
    """Markdown の記号を外して、読める文にする。"""
    text = LINK.sub(r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = text.replace("`", "")
    return re.sub(r"\s+", " ", text).strip()


def spoken_chars(ed: Edition) -> int:
    return sum(len(plain(b.text)) + len(b.label) for b in ed.blocks if b.kind != "src")


# ---------- 原稿を確かめる ----------

def check(path: Path) -> int:
    try:
        ed = load_edition(path)
    except Exception as e:
        print(f"NG: {e}")
        return 1
    problems: list[str] = []
    notes: list[str] = []
    if path.stem != ed.slug:
        problems.append(f"ファイル名（{path.stem}）と date（{ed.slug}）が違います")

    h2 = [b.text for b in ed.blocks if b.kind == "h2"]
    for need in ("きょうの一面", "短信", "きょうの基礎知識"):
        if not any(t.startswith(need) for t in h2):
            problems.append(f"「## {need}」の区画がありません")
    if not any(b.kind == "lead" for b in ed.blocks):
        problems.append("冒頭の一言（最初の区画の前の段落）がありません")

    # 一面の各記事に出典があるか
    section, current, has_src, fronts = "", None, True, 0
    for b in ed.blocks + [Block("h2", "")]:
        if b.kind in ("h2", "h3"):
            if section.startswith("きょうの一面") and current and not has_src:
                problems.append(f"一面「{current}」に出典の行がありません")
            if b.kind == "h2":
                section, current = b.text, None
            else:
                current, has_src = b.text, False
                fronts += section.startswith("きょうの一面")
        elif b.kind == "src" and b.sources:
            has_src = True
    if fronts != 3:
        notes.append(f"一面が {fronts} 本です（基本は3本）")
    briefs = [b for b in ed.blocks if b.kind == "li"]
    if len(briefs) != 5:
        notes.append(f"短信が {len(briefs)} 本です（基本は5本）")
    for b in briefs:
        if not b.sources:
            problems.append(f"短信「{b.text[:16]}…」に出典がありません")
        if not b.label:
            problems.append(f"短信「{b.text[:16]}…」に分野のラベル（**政治** など）がありません")
    for b in ed.blocks:
        for name, url in b.sources:
            if not url.startswith("https://"):
                problems.append(f"出典のURLが https:// で始まっていません: {name}")
        if b.kind != "src" and re.search(r"[（(][^）)]*[）)]", plain(b.text)):
            notes.append(f"かっこが入っています（読み上げで崩れやすい）: {plain(b.text)[:24]}…")

    n = spoken_chars(ed)
    minutes = n / CHARS_PER_MIN
    low, high = TARGET_MIN * CHARS_PER_MIN * 0.9, TARGET_MIN * CHARS_PER_MIN * 1.1
    print(f"{ed.slug}「{ed.title}」: 読み上げ {n} 字 ≒ {minutes:.1f} 分（目安 {low:.0f}〜{high:.0f} 字）")
    if n < low:
        problems.append(f"短すぎます。あと {low - n:.0f} 字ほど足してください")
    if n > high:
        problems.append(f"長すぎます。{n - high:.0f} 字ほど削ってください")
    for p in problems:
        print(f"NG: {p}")
    for p in notes:
        print(f"注意: {p}")
    if not problems:
        print("OK")
    return 1 if problems else 0


# ---------- 読み上げの文を作る ----------

ORDINALS = ["ひとつめ", "ふたつめ", "みっつめ", "よっつめ", "いつつめ"]
CLOSING = "以上、きょうの朝刊でした。この朝刊はAIが編集しています。気になったニュースは、出典の記事で確かめてください。"


def speech_segments(ed: Edition) -> list[tuple[float, str]]:
    """(前に置く無音の秒数, 読む文) の並びを返す。"""
    d = ed.date
    segs: list[tuple[float, str]] = [
        (0.3, f"おはようございます。{d.month}月{d.day}日、{WEEKDAYS[d.weekday()]}曜日の朝刊です。")
    ]
    section, n = "", 0
    for b in ed.blocks:
        text = plain(b.text)
        if b.kind == "h2":
            section, n = text, 0
            if text.startswith("きょうの一面"):
                segs.append((1.2, "きょうの一面です。"))
            elif text.startswith("短信"):
                segs.append((1.2, "続いて、短信です。"))
            elif text.startswith("きょうの基礎知識"):
                rest = text[len("きょうの基礎知識"):].strip(" 　:：|｜")
                segs.append((1.2, "きょうの基礎知識。" + (rest + "。" if rest else "")))
            else:
                segs.append((1.2, text + "。"))
        elif b.kind == "h3":
            n += 1
            head = ORDINALS[n - 1] + "。" if section.startswith("きょうの一面") and n <= len(ORDINALS) else ""
            segs.append((1.0, head + text + "。"))
        elif b.kind == "li":
            segs.append((0.8, (b.label + "。" if b.label else "") + text))
        elif b.kind in ("lead", "p"):
            segs.append((0.5, text))
    segs.append((1.2, CLOSING))
    return segs


def apply_yomi(text: str, yomi: dict) -> str:
    for word in sorted(yomi, key=len, reverse=True):   # 長い語から置き換える
        text = text.replace(str(word), str(yomi[word]))
    return text


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.findall(r"[^。！？!?]+[。！？!?]*", text) if s.strip()]


# ---------- VOICEVOX で音声にする ----------

def engine(method: str, path: str, params: dict | None = None, body: dict | None = None) -> bytes:
    url = ENGINE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def speaker_id(name: str, style: str) -> int:
    speakers = json.loads(engine("GET", "/speakers"))
    for sp in speakers:
        if sp["name"] == name:
            for st in sp["styles"]:
                if st["name"] == style:
                    return st["id"]
            return sp["styles"][0]["id"]
    raise SystemExit(f"VOICEVOX に「{name}」という声がありません")


def synth_wav(segs: list[tuple[float, str]], sid: int, speed: float, dest: Path,
              kana_log: list[str] | None = None) -> float:
    """文の並びを1つの WAV にして、長さ（秒）を返す。kana_log には、VOICEVOX の読み（かな）を足す。"""
    rate = 24000
    with wave.open(str(dest), "wb") as out:
        out.setnchannels(1); out.setsampwidth(2); out.setframerate(rate)
        for pause, text in segs:
            out.writeframes(b"\x00\x00" * int(rate * pause))
            for sent in sentences(text):
                query = json.loads(engine("POST", "/audio_query", {"text": sent, "speaker": sid}))
                if kana_log is not None:
                    kana_log.append(f"{sent}\n  → {query.get('kana', '')}")
                query.update(speedScale=speed, prePhonemeLength=0.05, postPhonemeLength=0.25,
                             outputSamplingRate=rate, outputStereo=False)
                wav = engine("POST", "/synthesis", {"speaker": sid}, query)
                tmp = dest.with_suffix(".part.wav")
                tmp.write_bytes(wav)
                with wave.open(str(tmp), "rb") as w:
                    out.writeframes(w.readframes(w.getnframes()))
                tmp.unlink()
        out.writeframes(b"\x00\x00" * int(rate * 0.8))
    with wave.open(str(dest), "rb") as w:
        return w.getnframes() / rate


def to_mp3(wav: Path, mp3: Path) -> None:
    """WAV を、音量をそろえた MP3（モノラル、64kbps）にする。ffmpeg は使わない。"""
    import lameenc
    import numpy as np

    with wave.open(str(wav), "rb") as w:
        rate = w.getframerate()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    # 声のある部分の平均の大きさを -20dBFS にそろえる。最大値は -1.5dBFS を超えさせない
    voiced = pcm[np.abs(pcm) > 300]
    if voiced.size:
        rms = float(np.sqrt(np.mean(voiced ** 2)))
        gain = (32768 * 10 ** (-20 / 20)) / rms
        gain = min(gain, (32768 * 10 ** (-1.5 / 20)) / float(np.max(np.abs(pcm))))
        pcm = pcm * gain
    enc = lameenc.Encoder()
    enc.set_bit_rate(64)
    enc.set_in_sample_rate(rate)
    enc.set_channels(1)
    enc.set_quality(2)
    mp3.write_bytes(bytes(enc.encode(pcm.astype(np.int16).tobytes())) + bytes(enc.flush()))


def load_episodes() -> list[dict]:
    return json.loads(EPISODES.read_text(encoding="utf-8")) if EPISODES.exists() else []


def synth(force: str | None) -> int:
    episodes = load_episodes()
    done = {e["date"] for e in episodes}
    todo = [p for p in sorted(EDITIONS.glob("*.md")) if p.stem not in done or p.stem == force]
    if not todo:
        print("音声にする原稿はありません")
        return 0
    voice = CONFIG["voice"]
    sid = speaker_id(voice["name"], voice["style"])
    yomi_all = yaml.safe_load((ROOT / "yomi.yml").read_text(encoding="utf-8")) or {}
    OUT_AUDIO.mkdir(parents=True, exist_ok=True)

    for path in todo:
        ed = load_edition(path)
        yomi = {**yomi_all, **ed.yomi}
        segs = [(p, apply_yomi(t, yomi)) for p, t in speech_segments(ed)]
        wav, mp3 = OUT_AUDIO / f"{ed.slug}.wav", OUT_AUDIO / f"{ed.slug}.mp3"
        kana: list[str] = []
        seconds = synth_wav(segs, sid, float(voice.get("speed", 1.0)), wav, kana)
        (OUT_AUDIO / f"{ed.slug}.yomi.txt").write_text("\n".join(kana) + "\n", encoding="utf-8")
        to_mp3(wav, mp3)
        wav.unlink()
        chars = spoken_chars(ed)
        entry = {
            "date": ed.slug,
            "title": ed.title,
            "seconds": round(seconds),
            "bytes": mp3.stat().st_size,
            "chars": chars,
            "voice": f"VOICEVOX:{voice['name']}",
            "published": dt.datetime.now(JST).isoformat(timespec="seconds"),
        }
        episodes = [e for e in episodes if e["date"] != ed.slug] + [entry]
        print(f"{ed.slug}: {seconds / 60:.1f} 分, {entry['bytes'] / 1e6:.1f} MB, {chars} 字"
              f"（1分あたり {chars / (seconds / 60):.0f} 字）")

    episodes.sort(key=lambda e: e["date"])
    EPISODES.write_text(json.dumps(episodes, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 0


# ---------- ページとフィードを作る ----------

def esc(s: str) -> str:
    return html.escape(s, quote=True)


def inline(text: str) -> str:
    """文中の Markdown（太字・リンク）を HTML にする。"""
    out, pos = [], 0
    for m in LINK.finditer(text):
        out.append(esc(text[pos:m.start()]))
        out.append(f'<a href="{esc(m.group(2))}" rel="noopener">{esc(m.group(1))}</a>')
        pos = m.end()
    out.append(esc(text[pos:]))
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", "".join(out))


def sources_html(sources: list) -> str:
    links = "、".join(f'<a href="{esc(u)}" rel="noopener">{esc(n)}</a>' for n, u in sources)
    return f'<p class="sources">出典：{links}</p>' if links else ""


def body_html(ed: Edition) -> str:
    out: list[str] = []
    in_list = False
    for b in ed.blocks:
        if b.kind != "li" and in_list:
            out.append("</ul>"); in_list = False
        if b.kind == "lead":
            continue                      # 冒頭の一言は題名の下に出す
        if b.kind == "h2":
            out.append(f"<h2>{inline(b.text)}</h2>")
        elif b.kind == "h3":
            out.append(f"<h3>{inline(b.text)}</h3>")
        elif b.kind == "p":
            out.append(f"<p>{inline(b.text)}</p>")
        elif b.kind == "src":
            out.append(sources_html(b.sources))
        elif b.kind == "li":
            if not in_list:
                out.append('<ul class="briefs">'); in_list = True
            label = f"<strong>{esc(b.label)}</strong>" if b.label else ""
            out.append(f"<li>{label}<span>{inline(b.text)}</span>{sources_html(b.sources)}</li>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def fmt_duration(seconds: int) -> str:
    return f"{seconds // 60}分{seconds % 60:02d}秒"


PAGE = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{page_title}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400..700&family=IBM+Plex+Sans+JP:wght@400;700&display=swap">
<link rel="stylesheet" href="https://taisei6.github.io/design/tokens.css">
<link rel="stylesheet" href="style.css">
<link rel="alternate" type="application/rss+xml" title="{site_title}" href="feed.xml">
<link rel="icon" href="cover.png">
</head>
<body>
<header class="masthead"><a href="./">{site_title}</a></header>
<main>
{main}
</main>
<footer class="colophon">
<p>この朝刊は AI が編集しています。事実は出典の記事にあることに限っていますが、誤りがありえます。大事なことは出典の記事で確かめてください。</p>
<p>音声：{voice_credit}</p>
</footer>
</body>
</html>
"""


def edition_main(ed: Edition, ep: dict | None, audio_src: str | None, archive: str) -> str:
    lead = " ".join(plain(b.text) for b in ed.blocks if b.kind == "lead")
    if ep and audio_src:
        player = (f'<figure class="player"><audio controls preload="none" src="{esc(audio_src)}"></audio>'
                  f'<figcaption>{fmt_duration(ep["seconds"])}</figcaption></figure>')
    else:
        player = '<p class="pending">音声はまだありません。原稿が届いてから数分で聞けるようになります。</p>'
    return f"""<article>
<p class="dateline"><time datetime="{ed.slug}">{ed.date_long}</time></p>
<h1>{esc(ed.title)}</h1>
<p class="lead">{esc(lead)}</p>
{player}
<div class="prose">
{body_html(ed)}
</div>
</article>
{archive}"""


def site() -> int:
    editions = sorted((load_edition(p) for p in EDITIONS.glob("*.md")), key=lambda e: e.date, reverse=True)
    episodes = {e["date"]: e for e in load_episodes()}
    keep = int(CONFIG.get("feed_episodes", 14))
    title = CONFIG.get("title", "朝刊")
    voice_credit = f"VOICEVOX:{CONFIG['voice']['name']}"

    if SITE.exists():
        shutil.rmtree(SITE)
    (SITE / "audio").mkdir(parents=True)
    for f in (ROOT / "site").iterdir():
        if f.is_file():
            shutil.copy(f, SITE / f.name)
    (SITE / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")

    # 新しい順に keep 本だけ、音声をサイトに置く。それより古い音声は保管庫（Releases）へのリンクにする
    recent = [e for e in editions if e.slug in episodes][:keep]
    served: dict[str, str] = {}
    for ed in recent:
        dest = SITE / "audio" / f"{ed.slug}.mp3"
        local = OUT_AUDIO / f"{ed.slug}.mp3"
        try:
            if local.exists():
                shutil.copy(local, dest)
            else:
                urllib.request.urlretrieve(f"{ARCHIVE_URL}/{ed.slug}.mp3", dest)
            served[ed.slug] = f"audio/{ed.slug}.mp3"
        except Exception as e:
            print(f"注意: {ed.slug} の音声を取得できませんでした（{e}）")

    def render(main: str, page_title: str) -> str:
        return PAGE.format(main=main, page_title=esc(page_title), site_title=esc(title),
                           voice_credit=esc(voice_credit))

    feed_url = f"{SITE_URL}/feed.xml"
    subscribe = f"""<section class="subscribe">
<h2>Podcast アプリで聞く</h2>
<p>iPhone でこのページを開き、下のボタンを押すと、Podcast アプリに「{esc(title)}」が加わります。毎朝、新しい号が自動で届きます。</p>
<p><a class="button" href="podcast://{esc(feed_url.split('://', 1)[1])}">Podcast アプリで開く</a></p>
<p class="note">ボタンが効かないときは、Podcast アプリの「ライブラリ」→ 右上の「…」→「番組を URL でフォロー」に、次の URL を貼る。<br><code>{esc(feed_url)}</code></p>
</section>"""

    items = []
    for ed in editions:
        ep = episodes.get(ed.slug)
        dur = f'<span class="meta">{fmt_duration(ep["seconds"])}</span>' if ep else ""
        items.append(f'<li><a href="{ed.slug}.html"><time datetime="{ed.slug}">{ed.date_short}</time>'
                     f'<span class="t">{esc(ed.title)}</span></a>{dur}</li>')
    archive = (f'<section class="archive"><h2>これまでの朝刊</h2><ul>{"".join(items)}</ul></section>'
               if items else "")

    for ed in editions:
        ep = episodes.get(ed.slug)
        src = served.get(ed.slug) or (f"{ARCHIVE_URL}/{ed.slug}.mp3" if ep else None)
        (SITE / f"{ed.slug}.html").write_text(
            render(edition_main(ed, ep, src, ""), f"{ed.date_short} {ed.title} | {title}"), encoding="utf-8")

    if editions:
        ed = editions[0]
        ep = episodes.get(ed.slug)
        src = served.get(ed.slug) or (f"{ARCHIVE_URL}/{ed.slug}.mp3" if ep else None)
        main = edition_main(ed, ep, src, subscribe + archive)
    else:
        main = f"<article><h1>{esc(title)}</h1><p class=\"lead\">最初の号は、まだ届いていません。</p></article>" + subscribe
    (SITE / "index.html").write_text(render(main, title), encoding="utf-8")

    # 声の聞き比べ
    samples = sorted((ROOT / "out" / "voices").glob("*.mp3")) if (ROOT / "out" / "voices").exists() else []
    if samples:
        (SITE / "voices").mkdir()
        rows = []
        for s in samples:
            shutil.copy(s, SITE / "voices" / s.name)
            rows.append(f'<li><strong>{esc(s.stem)}</strong>'
                        f'<audio controls preload="none" src="voices/{esc(s.name)}"></audio></li>')
        (SITE / "voices.html").write_text(render(
            '<article><h1>声の聞き比べ</h1><p class="lead">気に入った声の名前を伝えてください。'
            'config.yml の voice を書き換えると、次の号からその声になります。</p>'
            f'<ul class="voices">{"".join(rows)}</ul></article>', f"声の聞き比べ | {title}"), encoding="utf-8")

    # Podcast のフィード
    feed_items = []
    for ed in recent:
        if ed.slug not in served:
            continue
        ep = episodes[ed.slug]
        pub = dt.datetime.fromisoformat(ep["published"])
        lead = " ".join(plain(b.text) for b in ed.blocks if b.kind == "lead")
        notes = (f"<p>{esc(lead)}</p>{body_html(ed)}"
                 f"<p>この朝刊は AI が編集しています。大事なことは出典の記事で確かめてください。音声：{esc(ep.get('voice', voice_credit))}</p>")
        feed_items.append(f"""<item>
<title>{esc(ed.date_short)} {esc(ed.title)}</title>
<guid isPermaLink="false">chokan-{ed.slug}</guid>
<pubDate>{format_datetime(pub)}</pubDate>
<link>{SITE_URL}/{ed.slug}.html</link>
<description>{esc(lead)}</description>
<content:encoded><![CDATA[{notes}]]></content:encoded>
<enclosure url="{SITE_URL}/{served[ed.slug]}" length="{ep['bytes']}" type="audio/mpeg"/>
<itunes:duration>{ep['seconds']}</itunes:duration>
<itunes:explicit>false</itunes:explicit>
</item>""")
    desc = CONFIG.get("description", "毎朝10分のニュース。")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:atom="http://www.w3.org/2005/Atom">
<channel>
<title>{esc(title)}</title>
<link>{SITE_URL}/</link>
<atom:link href="{feed_url}" rel="self" type="application/rss+xml"/>
<language>ja</language>
<description>{esc(desc)}</description>
<itunes:author>{esc(title)}</itunes:author>
<itunes:image href="{SITE_URL}/cover.png"/>
<itunes:category text="News"><itunes:category text="Daily News"/></itunes:category>
<itunes:explicit>false</itunes:explicit>
<itunes:block>Yes</itunes:block>
<lastBuildDate>{format_datetime(dt.datetime.now(JST))}</lastBuildDate>
{chr(10).join(feed_items)}
</channel>
</rss>
"""
    (SITE / "feed.xml").write_text(feed, encoding="utf-8")
    print(f"_site: {len(editions)} 号のページ、フィードに {len(feed_items)} 本")
    return 0


# ---------- 声の見本 ----------

def voices() -> int:
    text = ("おはようございます。12月25日、金曜日の朝刊です。"
            "政府は、来年度の予算案を閣議決定しました。一般会計の総額は過去最大となります。"
            "そもそも予算案とは、国が1年間に使うお金の計画のことです。")
    dest = ROOT / "out" / "voices"
    dest.mkdir(parents=True, exist_ok=True)
    for v in CONFIG.get("voice_samples", []):
        try:
            sid = speaker_id(v["name"], v["style"])
        except SystemExit as e:
            print(e); continue
        label = f"{v['name']}（{v['style']}）"
        wav = dest / f"{label}.wav"
        synth_wav([(0.2, text)], sid, float(CONFIG["voice"].get("speed", 1.0)), wav)
        to_mp3(wav, wav.with_suffix(".mp3"))
        wav.unlink()
        print(f"見本: {label}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "check":
        return max(check(Path(p)) for p in argv[1:])
    if argv and argv[0] == "synth":
        force = argv[argv.index("--force") + 1] if "--force" in argv and len(argv) > argv.index("--force") + 1 else None
        return synth(force or None)
    if argv and argv[0] == "site":
        return site()
    if argv and argv[0] == "voices":
        return voices()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
