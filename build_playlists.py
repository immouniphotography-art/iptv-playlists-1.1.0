#!/usr/bin/env python3
"""
build_playlists.py  —  IMMOUNI H PRO.

يبني قوائم IPTV نظيفة من مشروع iptv-org:
  * يحمّل القوائم المصدر (الجزائر، العربية ...)
  * يختبر كل قناة فعلياً (هل تعمل؟ هل سرعتها أسرع من زمن البث؟)
  * يحذف الميت والبطيء، ويرتّب الأفضل أولاً
  * يكتب لكل قائمة ملفين في مجلد docs/:
      NAME.m3u       كاملة (للهاتف / التلفاز: VLC, TiviMate ...)
      NAME_lite.m3u  خفيفة بدون ترويسات خاصة (لجهاز الاستقبال / الفلاشة)

التشغيل:  python build_playlists.py
بدون أي مكتبات خارجية (مكتبة بايثون القياسية فقط).
"""
import json
import re
import sys
import time
import html
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ───────────────────────── الإعدادات (عدّلها بحرّية) ─────────────────────────
BASE = "https://iptv-org.github.io/iptv"
SOURCES = {
    # اسم القائمة : روابط المصادر
    "algeria": [f"{BASE}/countries/dz.m3u"],
    "arabic": [f"{BASE}/languages/ara.m3u"],
     "world":  [f"{BASE}/index.m3u"],
    "sports": [f"{BASE}/categories/sports.m3u"],
    "kids":   [f"{BASE}/categories/kids.m3u"],
    # أمثلة لإضافة قوائم أخرى (أزل # للتفعيل):
    # "sports":  [f"{BASE}/categories/sports.m3u"],
    # "news":    [f"{BASE}/categories/news.m3u"],
    # "france":  [f"{BASE}/countries/fr.m3u"],
}
OUT = Path("docs")
WORKERS = 64                # عدد الاختبارات المتوازية
TIMEOUT = 12                # مهلة كل طلب بالثواني
MIN_RATIO = 1.5             # يجب أن يُحمَّل المقطع أسرع بـ 1.5 مرة من زمن عرضه
MIN_DIRECT_BYTES = 256 * 1024   # للبث المباشر غير HLS: أقل كمية بيانات مقبولة
MAX_BW = 4_500_000          # أعلى جودة نختبرها (بت/ثانية) — أعلى منها يتقطع على الواي فاي
PER_CHANNEL_FULL = 2        # عدد الروابط البديلة لكل قناة في القائمة الكاملة
PER_CHANNEL_LITE = 1        # وفي القائمة الخفيفة
KEEP_GEO = True             # القنوات الموسومة Geo-blocked التي فشلت من الخادم تُبقى في آخر القائمة
UA = ("Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
HEADER_OPTS = ("http-referrer", "http-user-agent", "http-origin")
# ─────────────────────────────────────────────────────────────────────────────


# ───────────────────────────── قراءة M3U ─────────────────────────────
def parse_m3u(text):
    items, cur = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            cur = {"extinf": line, "opts": {}}
        elif line.startswith("#EXTVLCOPT:") and cur is not None:
            k, _, v = line[len("#EXTVLCOPT:"):].partition("=")
            cur["opts"][k.strip()] = v.strip()
        elif line.startswith("#"):
            continue
        elif cur is not None:
            cur["url"] = line
            cur["name"] = cur["extinf"].rsplit(",", 1)[-1].strip()
            m = re.search(r'group-title="([^"]*)"', cur["extinf"])
            cur["group"] = m.group(1) if m else "General"
            items.append(cur)
            cur = None
    return items


def base_name(name):
    n = re.sub(r"\[.*?\]|\(.*?\)", "", name)
    return re.sub(r"\s+", " ", n).strip().lower()


def needs_headers(item):
    return any(k in item["opts"] for k in HEADER_OPTS)


def make_headers(item):
    h = {"User-Agent": item["opts"].get("http-user-agent", UA)}
    if item["opts"].get("http-referrer"):
        h["Referer"] = item["opts"]["http-referrer"]
    if item["opts"].get("http-origin"):
        h["Origin"] = item["opts"]["http-origin"]
    return h


# ───────────────────────────── الشبكة ─────────────────────────────
def read_limited(resp, limit, deadline):
    buf = bytearray()
    while len(buf) < limit and time.monotonic() < deadline:
        chunk = resp.read(min(65536, limit - len(buf)))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def fetch(url, hdr, limit=1_000_000):
    req = urllib.request.Request(url, headers=hdr)
    deadline = time.monotonic() + TIMEOUT
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = read_limited(r, limit, deadline)
        return data, r.geturl(), r.headers.get("Content-Type", "")


def fail(reason):
    return {"ok": False, "score": 0.0, "reason": reason}


# ───────────────────────────── الاختبار ─────────────────────────────
def probe_hls(text, base, hdr):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    bw, height = 0, None

    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        variants, pend = [], None
        for l in lines:
            if l.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", l)
                r = re.search(r"RESOLUTION=\d+x(\d+)", l)
                pend = (int(m.group(1)) if m else 0, int(r.group(1)) if r else None)
            elif not l.startswith("#") and pend is not None:
                variants.append((pend[0], pend[1], urllib.parse.urljoin(base, l)))
                pend = None
        if not variants:
            return fail("master بلا جودات")
        ok = [v for v in variants if v[0] <= MAX_BW]
        bw, height, murl = (max(ok, key=lambda v: v[0]) if ok
                            else min(variants, key=lambda v: v[0]))
        data, final, _ = fetch(murl, hdr)
        text = data.decode("utf-8", "ignore")
        base = final
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if not text.lstrip().startswith("#EXTM3U"):
            return fail("قائمة الجودة غير صالحة")

    segs, dur = [], None
    for l in lines:
        if l.startswith("#EXTINF:"):
            try:
                dur = float(l[8:].split(",")[0])
            except ValueError:
                dur = None
        elif not l.startswith("#") and dur:
            segs.append((dur, urllib.parse.urljoin(base, l)))
            dur = None
    if not segs:
        return fail("بلا مقاطع")
    d, surl = segs[-2] if len(segs) > 1 else segs[-1]
    if ".m3u8" in surl.split("?")[0].lower():
        return fail("قوائم متداخلة")

    limit = 4 * 1024 * 1024
    t = time.monotonic()
    req = urllib.request.Request(surl, headers=hdr)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = read_limited(r, limit, t + TIMEOUT)
    el = max(time.monotonic() - t, 0.01)
    if not data:
        return fail("مقطع فارغ")
    if len(data) >= limit:
        ratio = (len(data) * 8 / el) / (bw or 3_000_000)
    else:
        ratio = d / el
    return {"ok": ratio >= MIN_RATIO, "score": round(ratio, 2), "height": height,
            "reason": "" if ratio >= MIN_RATIO else f"بطيء ({ratio:.1f}x)"}


def probe(item):
    hdr = make_headers(item)
    t0 = time.monotonic()
    req = urllib.request.Request(item["url"], headers=hdr)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        final = r.geturl()
        ctype = r.headers.get("Content-Type", "").lower()
        if "text/html" in ctype:
            return fail("صفحة ويب وليس بثاً")
        t1 = time.monotonic()
        head = read_limited(r, 512 * 1024, t0 + TIMEOUT)
    if head.lstrip()[:7] == b"#EXTM3U":
        return probe_hls(head.decode("utf-8", "ignore"), final, hdr)
    if len(head) >= MIN_DIRECT_BYTES:
        rate = len(head) / max(time.monotonic() - t1, 0.01)
        return {"ok": True, "score": round(min(rate / 250_000, 5.0), 2),
                "height": None, "reason": ""}
    return fail("بيانات قليلة")


def check(item):
    last = fail("لم يُختبر")
    for _ in range(2):
        try:
            r = probe(item)
            if r["ok"]:
                return r
            last = r
        except Exception as e:  # noqa: BLE001
            last = fail(f"{type(e).__name__}: {e}"[:80])
        time.sleep(0.5)
    return last


# ───────────────────────────── الكتابة ─────────────────────────────
def set_group(extinf, group):
    if 'group-title="' in extinf:
        return re.sub(r'group-title="[^"]*"', f'group-title="{group}"', extinf)
    return extinf.replace("#EXTINF:-1", f'#EXTINF:-1 group-title="{group}"', 1)


def write_full(path, items):
    out = ["#EXTM3U"]
    for it in items:
        ext = it["extinf"]
        if it["status"] == "unverified":
            ext = set_group(ext, "Unverified")
        out.append(ext)
        for k, v in it["opts"].items():
            out.append(f"#EXTVLCOPT:{k}={v}")
        out.append(it["url"])
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def write_lite(path, items):
    out = ["#EXTM3U"]
    for it in items:
        g = "Unverified" if it["status"] == "unverified" else it["group"]
        g = g.replace('"', "'")
        name = it["name"].replace("\n", " ")
        out.append(f'#EXTINF:-1 group-title="{g}",{name}')
        out.append(it["url"])
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def select(items, per_channel, lite=False):
    pool = [i for i in items if i["status"] in ("ok", "unverified")]
    if lite:
        pool = [i for i in pool if not needs_headers(i)]
    pool.sort(key=lambda i: (i["group"].lower(), i["status"] != "ok",
                             -i["score"], i["name"].lower()))
    seen, out = {}, []
    for i in pool:
        k = base_name(i["name"])
        if seen.get(k, 0) >= per_channel:
            continue
        seen[k] = seen.get(k, 0) + 1
        out.append(i)
    # غير المُتحقَّق منها في الآخر
    return [i for i in out if i["status"] == "ok"] + \
           [i for i in out if i["status"] == "unverified"]


def write_index(stats, stamp):
    rows = []
    for name, s in stats.items():
        rows.append(
            f"<li><b>{html.escape(name)}</b> — {s['full']} قناة "
            f"(خفيفة: {s['lite']})<br>"
            f"<a href='{name}.m3u'>{name}.m3u</a> · "
            f"<a href='{name}_lite.m3u'>{name}_lite.m3u</a></li>")
    page = f"""<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IPTV — IMMOUNI H PRO.</title>
<style>body{{font-family:sans-serif;max-width:640px;margin:auto;padding:16px;
line-height:1.9}}li{{margin-bottom:14px}}code{{direction:ltr;unicode-bidi:plaintext}}</style>
<h2>قوائم IPTV المُختبَرة</h2>
<p>آخر تحديث: {stamp} UTC</p>
<p>الكاملة للهاتف والتلفاز، والخفيفة (<code>_lite</code>) لجهاز الاستقبال والفلاشة.</p>
<ul>{''.join(rows)}</ul></html>"""
    (OUT / "index.html").write_text(page, encoding="utf-8")


# ───────────────────────────── التشغيل ─────────────────────────────
def load_sources():
    lists = {}
    for name, urls in SOURCES.items():
        items = []
        for u in urls:
            try:
                data, _, _ = fetch(u, {"User-Agent": UA}, limit=20_000_000)
                items += parse_m3u(data.decode("utf-8", "ignore"))
                print(f"[+] {name}: {u}", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[!] تعذّر تحميل {u}: {e}", file=sys.stderr)
        lists[name] = items
    return lists


def main():
    OUT.mkdir(exist_ok=True)
    lists = load_sources()

    unique = {}
    for items in lists.values():
        for it in items:
            unique.setdefault(it["url"], it)
    print(f"[i] اختبار {len(unique)} رابطاً ...", flush=True)

    results = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(check, it): url for url, it in unique.items()}
        done = 0
        for f in as_completed(futs):
            results[futs[f]] = f.result()
            done += 1
            if done % 50 == 0:
                print(f"    {done}/{len(unique)}", flush=True)

    stats, report = {}, {}
    for name, items in lists.items():
        seen_urls, final_items = set(), []
        for it in items:
            if it["url"] in seen_urls:
                continue
            seen_urls.add(it["url"])
            r = results[it["url"]]
            geo = "geo-blocked" in it["name"].lower()
            if r["ok"]:
                status = "ok"
            elif geo and KEEP_GEO:
                status = "unverified"
            else:
                status = "dead"
            final_items.append({**it, "status": status, "score": r["score"]})

        full = select(final_items, PER_CHANNEL_FULL)
        lite = select(final_items, PER_CHANNEL_LITE, lite=True)
        write_full(OUT / f"{name}.m3u", full)
        write_lite(OUT / f"{name}_lite.m3u", lite)
        stats[name] = {"full": len(full), "lite": len(lite)}
        report[name] = {
            "total": len(final_items),
            "ok": sum(i["status"] == "ok" for i in final_items),
            "unverified": sum(i["status"] == "unverified" for i in final_items),
            "dead": sum(i["status"] == "dead" for i in final_items),
        }
        print(f"[=] {name}: {report[name]}", flush=True)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    (OUT / "report.json").write_text(
        json.dumps({"updated_utc": stamp, "lists": report}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    write_index(stats, stamp)


if __name__ == "__main__":
    main()
