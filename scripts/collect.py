#!/usr/bin/env python3
"""RSS から見出しを集めて inbox/YYYY-MM-DD.json に保存する。

集めるのは見出し・リード（冒頭の短い要約）・リンク・日時だけ。記事の本文は保存しない。
使い方: python scripts/collect.py
"""
from __future__ import annotations

import calendar
import datetime as dt
import html
import json
import re
import sys
from pathlib import Path

import feedparser
import yaml

ROOT = Path(__file__).resolve().parent.parent
JST = dt.timezone(dt.timedelta(hours=9))
WINDOW_HOURS = 28      # これより古い記事は捨てる
PER_SOURCE_MAX = 20    # 1つのRSSから取る件数の上限
SUMMARY_MAX = 120      # リードの長さの上限（字）
USER_AGENT = "Mozilla/5.0 (compatible; chokan-feed-reader/1.0)"


def clean(text: str | None, limit: int | None = None) -> str:
    """HTMLのタグと余分な空白を取る。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def published_at(entry) -> dt.datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return dt.datetime.fromtimestamp(calendar.timegm(t), JST)  # feedparser の時刻は UTC
    return None


def related_outlets(summary_html: str) -> list[str]:
    """Googleニュースの要約から、同じ話題を報じている媒体名を取り出す。"""
    names = re.findall(r"<font[^>]*>([^<]+)</font>", summary_html or "")
    seen: list[str] = []
    for n in names:
        n = html.unescape(n).strip()
        if n and n not in seen:
            seen.append(n)
    return seen


def collect() -> dict:
    now = dt.datetime.now(JST)
    cutoff = now - dt.timedelta(hours=WINDOW_HOURS)
    sources = yaml.safe_load((ROOT / "sources.yml").read_text(encoding="utf-8"))
    items: list[dict] = []
    report: list[dict] = []

    for src in sources:
        name, url, kind = src["name"], src["url"], src.get("kind", "")
        try:
            feed = feedparser.parse(url, agent=USER_AGENT)
            entries = feed.entries
            if not entries and getattr(feed, "bozo", 0):
                raise RuntimeError(str(getattr(feed, "bozo_exception", "parse error")))
        except Exception as e:  # 1つ落ちても全体は止めない
            report.append({"name": name, "ok": False, "error": str(e)[:120]})
            continue

        kept = 0
        for entry in entries:
            when = published_at(entry)
            if when and when < cutoff:
                continue
            title = clean(entry.get("title"))
            if not title:
                continue
            link = re.sub(r"^http://", "https://", entry.get("link", ""))
            item = {"source": name, "title": title, "link": link}
            if kind == "google":
                outlet = clean((entry.get("source") or {}).get("title"))
                if outlet:
                    item["outlet"] = outlet
                    item["title"] = re.sub(r"\s+-\s+" + re.escape(outlet) + r"$", "", title)
                also = [o for o in related_outlets(entry.get("summary", "")) if o != outlet]
                if also:
                    item["also"] = also
            else:
                summary = clean(entry.get("summary"), SUMMARY_MAX)
                if summary and summary != title:
                    item["summary"] = summary
            if when:
                item["published"] = when.strftime("%m-%d %H:%M")
            items.append(item)
            kept += 1
            if kept >= PER_SOURCE_MAX:
                break
        report.append({"name": name, "ok": True, "count": kept})

    return {
        "date": now.strftime("%Y-%m-%d"),
        "collected_at": now.strftime("%Y-%m-%d %H:%M JST"),
        "note": "見出しとリードだけを集めた材料。published は日本時間（月-日 時:分）。",
        "sources": report,
        "items": items,
    }


def main() -> int:
    data = collect()
    out = ROOT / "inbox" / f"{data['date']}.json"
    out.parent.mkdir(exist_ok=True)
    # 1件1行で書く（差分が読みやすく、容量も小さい）
    lines = ["{"]
    for key in ("date", "collected_at", "note"):
        lines.append(f' "{key}": {json.dumps(data[key], ensure_ascii=False)},')
    lines.append(' "sources": [')
    lines.append(",\n".join("  " + json.dumps(s, ensure_ascii=False) for s in data["sources"]))
    lines.append(" ],")
    lines.append(' "items": [')
    lines.append(",\n".join("  " + json.dumps(i, ensure_ascii=False) for i in data["items"]))
    lines.append(" ]")
    lines.append("}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ok = sum(1 for s in data["sources"] if s["ok"])
    print(f"{out.relative_to(ROOT)}: {len(data['items'])} 件（{ok}/{len(data['sources'])} のRSSから）")
    for s in data["sources"]:
        if not s["ok"]:
            print(f"  取得できず: {s['name']} — {s['error']}")
    # 半分以上のRSSが落ちたら失敗として知らせる
    return 0 if ok >= len(data["sources"]) / 2 and data["items"] else 1


if __name__ == "__main__":
    sys.exit(main())
