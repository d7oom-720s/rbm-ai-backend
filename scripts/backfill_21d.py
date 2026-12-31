#!/usr/bin/env python3
"""
Apex — Isolated 21-Day Silent Archive Backfill Robot (backfill_21d.py).

CRITICAL GUARANTEE:
- This script NEVER imports firebase_admin or any FCM/Push code.
- Zero push notifications can EVER be sent from this script.
- Designed for daily 100-article resumable runs (manual or cron) until all 21 days
  from the open high-quality sources are filled, then auto-exits cleanly.
- Uses strict canonical URL + title/date deduplication and safe merge/upsert
  preserving all existing articles and sorting strictly newest-first by publishedAt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import media_extractor as mx  # noqa: E402

ROOT = SCRIPTS_DIR.parent
SOURCES_PATH = ROOT / "sources.json"
PROFILE_PATH = ROOT / "editorial_profile.json"
DATA_DIR = ROOT / "data"
ARCHIVE_DIR = ROOT / "archive"
ARTICLES_PATH = ARCHIVE_DIR / "articles.json"
LATEST_PATH = ARCHIVE_DIR / "latest.json"
META_PATH = ARCHIVE_DIR / "meta.json"
SEEN_PATH = ARCHIVE_DIR / "seen_urls.json"
REPORT_PATH = ARCHIVE_DIR / "last_backfill_report.json"

PUSH_NOTIFICATIONS_ENABLED = False  # Hard-disabled constant — never change!

ALLOWED_CATEGORIES = [
    "new_cars", "tuning", "leaks", "reviews", "comparisons",
    "prices", "supercars", "tests", "tech", "racing", "latest",
]
ALLOWED_REPORT_TYPES = ["official", "leak", "spy", "tuning", "auction", "review", "news"]
ALLOWED_STAGES = ["leak", "spy", "reveal", "orders", "pricing", "production", "delivery", "dealer", "none"]
ALLOWED_TIERS = ["A", "B", "C"]

WP_API_SOURCES = [
    {
        "id": "almuraba",
        "name": "Almuraba",
        "nameAr": "المربع نت",
        "language": "ar",
        "apiBase": "https://www.almuraba.net/wp-json/wp/v2/posts",
        "defaultRegionIds": ["world", "gulf", "saudi"],
        "maxPages": 6,
    },
    {
        "id": "arabgt",
        "name": "ArabGT",
        "nameAr": "عرب جي تي",
        "language": "ar",
        "apiBase": "https://arabgt.com/wp-json/wp/v2/posts",
        "defaultRegionIds": ["world", "gulf", "saudi", "uae"],
        "maxPages": 6,
    },
]

RSS_PAGED_SOURCES = [
    {
        "id": "saudishift",
        "name": "SaudiShift",
        "nameAr": "سعودي شفت",
        "language": "ar",
        "rssBase": "https://saudishift.com/feed/",
        "paged": True,
        "maxPages": 5,
        "fetchPage": False,  # Known 403 on datacenter IPs; rely on rich RSS content
        "defaultRegionIds": ["world", "gulf", "saudi"],
    },
    {
        "id": "carbuzz",
        "name": "CarBuzz",
        "nameAr": "CarBuzz",
        "language": "en",
        "rssBase": "https://carbuzz.com/feed/",
        "paged": True,
        "maxPages": 5,
        "fetchPage": True,
        "defaultRegionIds": ["world", "usa", "europe"],
    },
    {
        "id": "carscoops",
        "name": "Carscoops",
        "nameAr": "Carscoops",
        "language": "en",
        "rssBase": "https://www.carscoops.com/feed/",
        "paged": False,
        "maxPages": 1,
        "fetchPage": True,
        "defaultRegionIds": ["world", "europe", "usa"],
    },
    {
        "id": "caranddriver",
        "name": "Car and Driver",
        "nameAr": "Car and Driver",
        "language": "en",
        "rssBase": "https://www.caranddriver.com/rss/all.xml/",
        "paged": False,
        "maxPages": 1,
        "fetchPage": True,
        "defaultRegionIds": ["world", "usa"],
    },
    {
        "id": "autocar",
        "name": "Autocar",
        "nameAr": "Autocar",
        "language": "en",
        "rssBase": "https://www.autocar.co.uk/rss",
        "paged": False,
        "maxPages": 1,
        "fetchPage": False,  # Known 403 on article HTML from cloud IPs; RSS itself is 301KB
        "defaultRegionIds": ["world", "europe", "uk"],
    },
]


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def clean_ar_text(text: str) -> str:
    s = re.sub(
        r"[\u0400-\u052F\u0900-\u0DFF\u0E00-\u0EFF\u1000-\u1FFF\u3000-\u9FFF\uAC00-\uD7AF]+",
        "",
        text or "",
    ).strip()
    s = re.sub(r"\bما\s+ماذا\b", "ماذا", s)
    s = re.sub(r"\bعن\s+حد\s+(\d)", r"عند حد \1", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def strip_html(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", BeautifulSoup(text, "html.parser").get_text(" ", strip=True)).strip()


def parse_dt(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    try:
        dt = date_parser.parse(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def is_excluded(text: str, profile: dict[str, Any]) -> bool:
    norm = mx.normalize_text(text)
    for kw in profile.get("exclude_keywords", []):
        nkw = mx.normalize_text(kw)
        if nkw and re.search(rf"(?<!\w){re.escape(nkw)}(?!\w)", norm):
            return True
    return False


def match_entities(text: str, catalog: list[dict[str, Any]], max_items: int = 2, title_text: str = "") -> list[str]:
    found: list[str] = []
    pass_texts = [mx.normalize_text(title_text), mx.normalize_text(text)] if title_text else [mx.normalize_text(text)]
    for norm in pass_texts:
        if not norm:
            continue
        for item in catalog:
            if item["id"] in found:
                continue
            candidates = [item.get("nameEn", ""), item.get("nameAr", ""), *item.get("aliases", [])]
            for c in candidates:
                nc = mx.normalize_text(c)
                if len(nc) >= 3 and re.search(rf"(?<!\w){re.escape(nc)}(?!\w)", norm):
                    found.append(item["id"])
                    break
            if len(found) >= max_items:
                return found
        if found:
            return found
    return found


def compute_score(
    text: str,
    brands: list[str],
    tuners: list[str],
    language: str,
    profile: dict[str, Any],
    empty_brands: set[str],
) -> int:
    tw = profile.get("tier_weights", {})
    norm = mx.normalize_text(text)
    score = 12 if language == "ar" else 6
    # Boost underrepresented brands out of the 78 catalog brands so empty sections fill quickly!
    if any(b in empty_brands for b in brands):
        score += 34
    if any(b in tw.get("tier1_brands", []) for b in brands):
        score += int(tw.get("tier1_boost", 28))
    elif any(b in tw.get("tier2_brands", []) for b in brands):
        score += int(tw.get("tier2_boost", 15))
    elif any(b in tw.get("tier3_brands", []) for b in brands):
        score += int(tw.get("tier3_boost", 8))
    if tuners:
        score += int(tw.get("tier1_tuners_boost", 26))
    if any(mx.normalize_text(kw) in norm for kw in tw.get("tier1_ksa_gulf_keywords", [])):
        score += int(tw.get("tier1_ksa_gulf_boost", 28))
    if any(mx.normalize_text(kw) in norm for kw in tw.get("tier1_luxury_auction_keywords", [])):
        score += int(tw.get("tier1_luxury_auction_boost", 24))
    return score


def build_region_ids(source_regions: list[str], country_code: str, text: str) -> list[str]:
    regs = ["world", *source_regions]
    cc_map = {
        "DE": ["europe", "germany"], "IT": ["europe", "italy"], "GB": ["europe", "uk"],
        "FR": ["europe", "france"], "SE": ["europe"], "US": ["usa"],
        "JP": ["japan"], "KR": ["south_korea"], "CN": ["china"],
        "SA": ["gulf", "saudi"], "AE": ["gulf", "uae"],
    }
    regs.extend(cc_map.get(country_code.upper(), []))
    low = mx.normalize_text(text)
    if any(k in low for k in ("السعوديه", "الرياض", "جده", "saudi", "riyadh", "ceer", "سير")):
        regs.extend(["gulf", "saudi"])
    if any(k in low for k in ("الامارات", "دبي", "ابوظبي", "uae", "dubai")):
        regs.extend(["gulf", "uae"])
    return list(dict.fromkeys(regs))


def detect_fallback_report_type(text: str, tuners: list[str], profile: dict[str, Any]) -> str:
    norm = mx.normalize_text(text)
    if any(mx.normalize_text(k) in norm for k in profile.get("auction_keywords", [])):
        return "auction"
    if any(mx.normalize_text(k) in norm for k in profile.get("leak_keywords", [])):
        return "spy" if ("spy" in norm or "تجسس" in norm) else "leak"
    if tuners:
        return "tuning"
    if "review" in norm or "مراجعه" in norm or "تجربه قياده" in norm:
        return "review"
    return "news"


def is_duplicate_entry(
    link: str,
    title: str,
    pub_dt: datetime,
    existing_canon_urls: set[str],
    existing_titles_by_day: dict[str, list[str]],
    seen_set: set[str],
) -> bool:
    aid = mx.url_id(link)
    canon = mx.canonical_article_url(link)
    if aid in seen_set or canon in existing_canon_urls:
        return True
    # Check title similarity across ±2 days to avoid reposts / same-story duplicates
    for delta in (-2, -1, 0, 1, 2):
        day_key = (pub_dt + timedelta(days=delta)).strftime("%Y-%m-%d")
        for ex_t in existing_titles_by_day.get(day_key, []):
            if mx.is_similar_title(title, ex_t):
                return True
    return False


def call_gemini_batch(api_key: str, models: list[str], batch: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if not api_key or not batch:
        return {}
    from google import genai
    from google.genai import types

    payload = [
        {
            "id": item["id"],
            "source": item["sourceName"],
            "lang": item["originalLanguage"],
            "title": item["titleOriginal"],
            "articleText": (item.get("fullText") or item["excerpt"])[:4000],
            "brands": item["brandIds"],
            "tuners": item["tunerIds"],
            "cars": item["carIds"],
        }
        for item in batch
    ]

    prompt = f"""أنت رئيس تحرير تطبيق أخبار سيارات عربي (Apex).
ترجم وصغ التقرير كاملًا باللغة العربية الاحترافية ليقرأه المستخدم داخل التطبيق دون مغادرته.
قواعد صارمة:
- انقل الأرقام والمواصفات والتصريحات حرفيًا ولا تخترع أي معلومة غير موجودة في articleText.
- لا تكتب أحرفًا تايلاندية أو صينية أو كورية، ولا تكتب "ما ماذا حدث؟" ولا تقل "اقرأ المزيد في الموقع".
- لا تكرر aiSummaryAr داخل bodyParagraphsAr.

أعد **مصفوفة JSON فقط** (Array)، لكل عنصر نفس "id":
- "id": نفس المعرف
- "shouldExclude": true فقط إذا كان سياسة/رسوم/استدعاء/تأمين/شاحنة تجارية، وإلا false
- "titleAr": عنوان عربي حاد وطبيعي
- "summaryAr": ملخص موجز للبطاقة (جملة أو جملتان)
- "aiSummaryAr": زبدة الخبر في جملة أو جملتين مختلفتين عن summaryAr
- "bodyParagraphsAr": 4 إلى 6 فقرات عربية شاملة ومفصلة تغطي كامل articleText (أو 2–3 فقرات صادقة إذا كان النص قصيرًا).
- "whatsNewAr": 2 إلى 3 نقاط مباشرة ومختصرة بدون بادئات "ماذا حدث؟"
- "keyMetrics": 0 إلى 3 شارات أرقام قصيرة فقط إذا وردت صراحة (مثال "626 hp" أو "800 فولت")
- "readTimeMinutes": عدد صحيح من 2 إلى 6
- "categoryId": واحد فقط من {ALLOWED_CATEGORIES}
- "reportType": واحد فقط من {ALLOWED_REPORT_TYPES}
- "stage": واحد فقط من {ALLOWED_STAGES}
- "tier": "A" أو "B" أو "C"
- "importanceScore": عدد صحيح من 1 إلى 10
- "countryCode": رمز دولة بحرفين مثل DE, IT, JP, US, GB, FR, KR, CN, SA, AE أو WW
- "countryAr": اسم الدولة بالعربية
- "primaryBrandIds": الشركة الأساسية الفعلية للخبر فقط (واحدة عادةً، أو اثنتين كحد أقصى للمقارنات المباشرة، أو [] للقوائم العامة — ممنوع إضافة المنافسين!)

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""

    http_opts = types.HttpOptions(timeout=75000)
    if hasattr(types, "HttpRetryOptions"):
        http_opts = types.HttpOptions(timeout=75000, retry_options=types.HttpRetryOptions(attempts=2))
    client = genai.Client(api_key=api_key, http_options=http_opts)

    for model_name in models:
        t0 = time.time()
        print(f"   [Gemini:{model_name}] backfill batch of {len(batch)}...", flush=True)
        try:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
                max_output_tokens=8192,
            )
            resp = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                print(f"   [Gemini:{model_name}] OK: {len(parsed)} in {time.time()-t0:.1f}s", flush=True)
                return {str(x["id"]): x for x in parsed if isinstance(x, dict) and x.get("id")}
        except Exception as e:
            print(f"   [Gemini:{model_name}] ERR after {time.time()-t0:.1f}s: {e}", flush=True)
            time.sleep(2.5)
    return {}


def write_meta(archive: list[dict[str, Any]], brands_total: int, gemini_enabled: bool, added: int, dupes: int, excluded: int) -> dict[str, Any]:
    active_brands = {b for a in archive for b in (a.get("brandIds") or [])}
    multi_img = 0
    total_unique_imgs = 0
    for a in archive:
        keys: set[str] = set()
        for u in [a.get("imageUrl"), *(a.get("galleryImages") or []), *(a.get("galleryUrls") or [])]:
            if isinstance(u, str) and u.strip():
                keys.add(mx.canonical_image_key(u))
        n = len(keys)
        total_unique_imgs += n
        if n > 1:
            multi_img += 1
    avg_imgs = round(total_unique_imgs / max(len(archive), 1), 2)
    meta = {
        "lastRunAt": datetime.now(timezone.utc).isoformat(),
        "totalArchived": len(archive),
        "addedLastRun": added,
        "mergedDupesLastRun": dupes,
        "excludedLastRun": excluded,
        "withImagesCount": sum(1 for a in archive if a.get("imageUrl")),
        "multiImageCount": multi_img,
        "avgImagesPerArticle": avg_imgs,
        "specsTableCount": sum(1 for a in archive if a.get("specsTable")),
        "activeBrandsCount": len(active_brands),
        "totalBrandsCount": brands_total,
        "aiProcessedCount": sum(1 for a in archive if a.get("isAiProcessed")),
        "fullReportsCount": sum(1 for a in archive if len(a.get("bodyParagraphsAr") or []) >= 3),
        "leaksAndSpyCount": sum(1 for a in archive if a.get("reportType") in ("leak", "spy")),
        "tuningCount": sum(1 for a in archive if a.get("reportType") == "tuning" or a.get("categoryId") == "tuning"),
        "auctionCount": sum(1 for a in archive if a.get("reportType") == "auction"),
        "geminiEnabled": gemini_enabled,
    }
    save_json(META_PATH, meta)
    return meta


def main() -> None:
    assert PUSH_NOTIFICATIONS_ENABLED is False, "Backfill must never enable push notifications!"
    print("[BACKFILL] Push notifications HARD-DISABLED (0 notifications will ever be sent).", flush=True)

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21, help="Archive window in days (default: 21)")
    ap.add_argument("--batch-size", type=int, default=100, help="Max new articles to ingest this run (default: 100)")
    ap.add_argument("--dry-run", action="store_true", help="Discover and count candidates without calling Gemini or writing archive")
    args = ap.parse_args()

    cfg = load_json(SOURCES_PATH, {})
    profile = load_json(PROFILE_PATH, {})
    settings = cfg.get("settings", {})
    models = settings.get("gemini_models", ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
    gemini_batch = int(settings.get("gemini_batch_size", 3))
    delay_sec = float(settings.get("gemini_delay_seconds", 4.5))
    latest_limit = int(settings.get("latest_feed_limit", 80))
    soft_limit = int(settings.get("archive_soft_limit", 5000))
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()

    brands_ref = load_json(DATA_DIR / "brands_ref.json", [])
    tuners_ref = load_json(DATA_DIR / "tuners_ref.json", [])
    cars_ref = load_json(DATA_DIR / "cars_ref.json", [])

    archive: list[dict[str, Any]] = load_json(ARTICLES_PATH, [])
    seen_set = set(load_json(SEEN_PATH, []))
    existing_canon_urls = {mx.canonical_article_url(a.get("sourceUrl", "")) for a in archive if a.get("sourceUrl")}
    existing_titles_by_day: dict[str, list[str]] = {}
    for a in archive:
        dkey = parse_dt(a.get("publishedAt")).strftime("%Y-%m-%d")
        existing_titles_by_day.setdefault(dkey, []).extend([a.get("titleOriginal", ""), a.get("titleAr", "")])

    active_brands_before = {b for a in archive for b in (a.get("brandIds") or [])}
    empty_brands = {b["id"] for b in brands_ref if b["id"] not in active_brands_before}
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)

    print(
        f"[BACKFILL] Window={args.days}d (after {cutoff.strftime('%Y-%m-%d')}) | "
        f"Limit={args.batch_size} | Existing={len(archive)} | ActiveBrands={len(active_brands_before)}/{len(brands_ref)} | "
        f"Gemini={'ON' if api_key else 'OFF'}",
        flush=True,
    )

    candidates: list[dict[str, Any]] = []
    cand_urls: set[str] = set()
    dupes_skipped = 0
    excluded_count = 0
    blocked_sources: list[str] = []

    # 1. WordPress REST API sources (Almuraba & ArabGT — rich Arabic HTML + multi-images!)
    for src in WP_API_SOURCES:
        print(f"-> WP-API [{src['nameAr']}]", flush=True)
        fetched_src = 0
        for page in range(1, src["maxPages"] + 1):
            r = None
            for attempt in range(2):
                try:
                    r = requests.get(
                        src["apiBase"],
                        params={
                            "per_page": 25,
                            "page": page,
                            "after": cutoff.strftime("%Y-%m-%dT00:00:00"),
                            "_embed": 1,
                            "_fields": "id,date,date_gmt,link,title,excerpt,content,_links,_embedded",
                        },
                        headers=mx.HEADERS,
                        timeout=28,
                    )
                    break
                except Exception as e:
                    if attempt == 0:
                        time.sleep(1.5)
                        continue
                    print(f"   WARN {src['nameAr']} p{page}: {e}", flush=True)
                    if page == 1:
                        blocked_sources.append(f"{src['nameAr']} (ERR)")
            if r is None:
                break
            try:
                if r.status_code in (403, 404, 429):
                    print(f"   [{r.status_code}] stopping {src['nameAr']} p{page}", flush=True)
                    if page == 1:
                        blocked_sources.append(f"{src['nameAr']} (HTTP {r.status_code})")
                    break
                if r.status_code != 200:
                    break
                items = r.json()
                if not isinstance(items, list) or not items:
                    break
            except Exception as e:
                print(f"   WARN {src['nameAr']} p{page}: {e}", flush=True)
                if page == 1:
                    blocked_sources.append(f"{src['nameAr']} (JSON_ERR)")
                break

            for p in items:
                link = (p.get("link") or "").strip()
                title = strip_html((p.get("title") or {}).get("rendered") or "")
                if not link or not title:
                    continue
                raw_dt = (p.get("date_gmt") or "").strip()
                if raw_dt and not raw_dt.endswith("Z"):
                    raw_dt = raw_dt + "Z"
                pub_dt = parse_dt(raw_dt or p.get("date"))
                if pub_dt < cutoff:
                    continue
                canon = mx.canonical_article_url(link)
                if canon in cand_urls:
                    continue
                if is_duplicate_entry(link, title, pub_dt, existing_canon_urls, existing_titles_by_day, seen_set):
                    dupes_skipped += 1
                    continue

                excerpt = strip_html((p.get("excerpt") or {}).get("rendered") or "")
                content_html = (p.get("content") or {}).get("rendered") or ""
                combined = f"{title} {excerpt}"
                if is_excluded(combined, profile):
                    seen_set.add(mx.url_id(link))
                    excluded_count += 1
                    continue

                emb_img = None
                try:
                    fm = ((p.get("_embedded") or {}).get("wp:featuredmedia") or [])
                    if fm and isinstance(fm[0], dict):
                        emb_img = fm[0].get("source_url")
                except Exception:
                    pass

                mb = match_entities(combined, brands_ref, title_text=title)
                mt = match_entities(combined, tuners_ref, title_text=title)
                mc = match_entities(combined, cars_ref, title_text=title)
                score = compute_score(combined, mb, mt, "ar", profile, empty_brands)

                candidates.append({
                    "id": mx.url_id(link),
                    "titleOriginal": title,
                    "excerpt": excerpt,
                    "contentHtml": content_html,
                    "coverHint": emb_img,
                    "fetchPage": False,  # Already have full HTML from WP-API!
                    "combined": combined,
                    "brandIds": mb,
                    "tunerIds": mt,
                    "carIds": mc,
                    "sourceName": src["nameAr"],
                    "sourceUrl": link,
                    "defaultRegionIds": src["defaultRegionIds"],
                    "originalLanguage": "ar",
                    "publishedAt": pub_dt.isoformat(),
                    "priorityScore": score,
                })
                cand_urls.add(canon)
                fetched_src += 1

            total_pages = int(r.headers.get("X-WP-TotalPages") or 1)
            if page >= total_pages:
                break
            time.sleep(0.9)
        print(f"   +{fetched_src} unique candidates from {src['nameAr']}", flush=True)

    # 2. RSS / Paged RSS sources (SaudiShift, CarBuzz, Carscoops, Car and Driver, Autocar)
    for src in RSS_PAGED_SOURCES:
        print(f"-> RSS [{src['nameAr']}]", flush=True)
        fetched_src = 0
        for page in range(1, src["maxPages"] + 1):
            url = src["rssBase"] if page == 1 else f"{src['rssBase']}?paged={page}"
            try:
                r = requests.get(url, headers=mx.HEADERS, timeout=14)
                if r.status_code in (403, 404, 429):
                    if page == 1:
                        blocked_sources.append(f"{src['nameAr']} (HTTP {r.status_code})")
                    break
                feed = feedparser.parse(r.content)
                if not feed.entries:
                    break
            except Exception as e:
                print(f"   WARN {src['nameAr']} p{page}: {e}", flush=True)
                if page == 1:
                    blocked_sources.append(f"{src['nameAr']} (ERR)")
                break

            any_in_window = False
            for entry in feed.entries:
                link = (entry.get("link") or "").strip()
                title = strip_html(entry.get("title") or "")
                if not link or not title:
                    continue
                pub_dt = parse_dt(entry.get("published") or entry.get("updated") or entry.get("created"))
                if pub_dt < cutoff:
                    continue
                any_in_window = True
                canon = mx.canonical_article_url(link)
                if canon in cand_urls:
                    continue
                if is_duplicate_entry(link, title, pub_dt, existing_canon_urls, existing_titles_by_day, seen_set):
                    dupes_skipped += 1
                    continue

                raw_html = ""
                if entry.get("content"):
                    raw_html = entry["content"][0].get("value", "") or ""
                if not raw_html:
                    raw_html = entry.get("summary") or entry.get("description") or ""
                excerpt = strip_html(entry.get("summary") or entry.get("description") or "")
                combined = f"{title} {excerpt}"
                if is_excluded(combined, profile):
                    seen_set.add(mx.url_id(link))
                    excluded_count += 1
                    continue

                cover_hint = None
                for m in (entry.get("media_content") or []) + (entry.get("media_thumbnail") or []):
                    if m.get("url"):
                        cover_hint = m["url"]
                        break
                if not cover_hint:
                    for enc in entry.get("enclosures") or []:
                        if enc.get("href") or enc.get("url"):
                            cover_hint = enc.get("href") or enc.get("url")
                            break

                mb = match_entities(combined, brands_ref, title_text=title)
                mt = match_entities(combined, tuners_ref, title_text=title)
                mc = match_entities(combined, cars_ref, title_text=title)
                score = compute_score(combined, mb, mt, src["language"], profile, empty_brands)

                candidates.append({
                    "id": mx.url_id(link),
                    "titleOriginal": title,
                    "excerpt": excerpt,
                    "contentHtml": raw_html,
                    "coverHint": cover_hint,
                    "fetchPage": bool(src["fetchPage"]),
                    "combined": combined,
                    "brandIds": mb,
                    "tunerIds": mt,
                    "carIds": mc,
                    "sourceName": src["nameAr"],
                    "sourceUrl": link,
                    "defaultRegionIds": src["defaultRegionIds"],
                    "originalLanguage": src["language"],
                    "publishedAt": pub_dt.isoformat(),
                    "priorityScore": score,
                })
                cand_urls.add(canon)
                fetched_src += 1

            if not src["paged"] or not any_in_window:
                break
            time.sleep(0.8)
        print(f"   +{fetched_src} unique candidates from {src['nameAr']}", flush=True)

    if not candidates:
        print("\n[BACKFILL COMPLETE] 0 remaining unique articles inside the 21-day window!", flush=True)
        save_json(REPORT_PATH, {
            "runAt": datetime.now(timezone.utc).isoformat(),
            "added": 0,
            "remainingCandidates": 0,
            "dupesSkipped": dupes_skipped,
            "excluded": excluded_count,
            "blockedSources": blocked_sources,
            "pushSent": 0,
        })
        return

    # Prioritize underrepresented brands & editorial taste, then recency
    candidates.sort(key=lambda c: (c["priorityScore"], c["publishedAt"]), reverse=True)
    selected = candidates[: args.batch_size]
    remaining = max(0, len(candidates) - len(selected))
    print(
        f"\n[BACKFILL] Selected {len(selected)}/{len(candidates)} (remaining for future daily runs={remaining} | "
        f"dupesSkipped={dupes_skipped} | excluded={excluded_count})",
        flush=True,
    )

    if args.dry_run:
        for c in selected[:10]:
            print(f"  [P={c['priorityScore']}] [{c['sourceName']}] {c['publishedAt'][:10]} | {c['titleOriginal'][:58]}", flush=True)
        return

    # Phase A: Extract verified high-res multi-images + full paragraphs + specsTable
    ready: list[dict[str, Any]] = []
    for idx, c in enumerate(selected, 1):
        if c["fetchPage"]:
            rich = mx.fetch_article_rich_data(c["sourceUrl"], cover_hint=c["coverHint"], max_chars=4500, max_gallery=6)
            if rich["status"] == 403:
                src_tag = f"{c['sourceName']} (article 403)"
                if src_tag not in blocked_sources:
                    blocked_sources.append(src_tag)
            # Fall back to RSS HTML fragment if article fetch returned empty/403
            if not rich["cover"] and not rich["fullText"] and c["contentHtml"]:
                rich = mx.extract_from_html_fragment(c["contentHtml"], c["sourceUrl"], cover_hint=c["coverHint"], max_chars=4500, max_gallery=6)
        else:
            rich = mx.extract_from_html_fragment(c["contentHtml"], c["sourceUrl"], cover_hint=c["coverHint"], max_chars=4500, max_gallery=6)

        c["imageUrl"] = rich["cover"]
        c["galleryImages"] = rich["galleryImages"]
        c["galleryUrls"] = ([rich["cover"]] if rich["cover"] else []) + list(rich["galleryImages"])
        c["specsTable"] = rich["specsTable"]
        c["fullText"] = rich["fullText"] if len(rich["fullText"]) >= len(c["excerpt"]) else c["excerpt"]
        ready.append(c)
        if idx % 10 == 0 or idx == len(selected):
            print(f"   extracted media {idx}/{len(selected)} (last: {c['sourceName']} imgs={len(c['galleryUrls'])} specs={len(c['specsTable'])})", flush=True)
        time.sleep(0.25)

    # Phase B: Translate & structure via Gemini in batches of 3, saving after every batch!
    added_records: list[dict[str, Any]] = []
    multi_img_added = 0
    for i in range(0, len(ready), gemini_batch):
        chunk = ready[i : i + gemini_batch]
        ai_map = call_gemini_batch(api_key, models, chunk) if api_key else {}

        for c in chunk:
            aid = c["id"]
            ai = ai_map.get(aid) or {}
            is_ar = c["originalLanguage"] == "ar"
            if api_key and not is_ar and not ai:
                print(f"   [DEFER] Gemini returned empty for EN article; will retry next run: {c['titleOriginal'][:50]}", flush=True)
                continue
            if ai.get("shouldExclude") is True:
                seen_set.add(aid)
                excluded_count += 1
                continue
            if isinstance(ai.get("primaryBrandIds"), list):
                valid_bids = {b["id"] for b in brands_ref}
                c["brandIds"] = [str(b) for b in ai["primaryBrandIds"] if str(b) in valid_bids][:2]
            cat_id = ai.get("categoryId") or ("tuning" if c["tunerIds"] else "latest")
            if cat_id not in ALLOWED_CATEGORIES:
                cat_id = "latest"
            report_type = ai.get("reportType") or detect_fallback_report_type(c["combined"], c["tunerIds"], profile)
            if report_type not in ALLOWED_REPORT_TYPES:
                report_type = "news"
            stage = ai.get("stage") or "none"
            if stage not in ALLOWED_STAGES:
                stage = "none"
            tier = ai.get("tier") or ("A" if c["priorityScore"] >= 50 else ("B" if c["priorityScore"] >= 26 else "C"))
            if tier not in ALLOWED_TIERS:
                tier = "B"

            cc = str(ai.get("countryCode") or ("SA" if is_ar else "WW")).upper()[:2]
            c_ar = ai.get("countryAr") or ("السعودية" if is_ar else "عالمي")
            title_ar = clean_ar_text(ai.get("titleAr") or c["titleOriginal"])
            summary_ar = clean_ar_text(ai.get("summaryAr") or c["excerpt"][:240])
            ai_summary_ar = clean_ar_text(ai.get("aiSummaryAr") or c["excerpt"][:280])

            body_raw = ai.get("bodyParagraphsAr") if isinstance(ai.get("bodyParagraphsAr"), list) else []
            body_paras = [clean_ar_text(str(p)) for p in body_raw if str(p).strip() and len(str(p).strip()) >= 20]
            if not body_paras and is_ar and len(c["fullText"]) >= 120:
                body_paras = [clean_ar_text(p) for p in c["fullText"].split("\n\n") if len(p.strip()) >= 35][:6]

            wn_raw = ai.get("whatsNewAr") if isinstance(ai.get("whatsNewAr"), list) else []
            whats_new = [clean_ar_text(str(x)) for x in wn_raw if str(x).strip()]
            km_raw = ai.get("keyMetrics") if isinstance(ai.get("keyMetrics"), list) else []
            read_mins = ai.get("readTimeMinutes")
            if not isinstance(read_mins, int):
                read_mins = max(2, min(6, len(" ".join(body_paras)) // 500 + 1))

            importance = ai.get("importanceScore")
            if not isinstance(importance, int):
                importance = 8 if c["priorityScore"] >= 55 else (6 if c["priorityScore"] >= 28 else 4)
            importance = max(1, min(10, importance))

            record = {
                "id": aid,
                "titleAr": title_ar,
                "titleOriginal": c["titleOriginal"],
                "summaryAr": summary_ar,
                "aiSummaryAr": ai_summary_ar,
                "bodyParagraphsAr": body_paras[:7],
                "fullReportGenerated": len(body_paras) >= 3,
                "readTimeMinutes": read_mins,
                "whatsNewAr": whats_new[:4],
                "keyMetrics": [str(x) for x in km_raw[:3]],
                "specsTable": c["specsTable"],
                "categoryId": cat_id,
                "reportType": report_type,
                "stage": stage,
                "tier": tier,
                "importanceScore": importance,
                "priorityScore": c["priorityScore"],
                "regionIds": build_region_ids(c["defaultRegionIds"], cc, f"{title_ar} {c['combined']}"),
                "countryCode": cc,
                "countryAr": c_ar,
                "brandIds": c["brandIds"],
                "tunerIds": c["tunerIds"],
                "carIds": c["carIds"],
                "imageUrl": c["imageUrl"],
                "galleryImages": c["galleryImages"],
                "galleryUrls": c["galleryUrls"],
                "sourceName": c["sourceName"],
                "sourceUrl": c["sourceUrl"],
                "originalLanguage": c["originalLanguage"],
                "isTranslated": (not is_ar) and bool(ai.get("titleAr")),
                "isAiProcessed": bool(ai),
                "isBackfill": True,
                "publishedAt": c["publishedAt"],
                "fetchedAt": datetime.now(timezone.utc).isoformat(),
                "extraSources": [],
            }
            if len(record["galleryUrls"]) > 1:
                multi_img_added += 1
            added_records.append(record)
            seen_set.add(aid)
            existing_canon_urls.add(mx.canonical_article_url(c["sourceUrl"]))

        # Safe incremental merge/upsert + strict newest-first chronological sort after every batch!
        by_id: dict[str, dict[str, Any]] = {a["id"]: a for a in archive}
        for rec in added_records:
            by_id[rec["id"]] = rec
        archive = list(by_id.values())
        archive.sort(key=lambda a: a.get("publishedAt", ""), reverse=True)
        if len(archive) > soft_limit:
            archive = archive[:soft_limit]
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:latest_limit])
        save_json(SEEN_PATH, sorted(seen_set)[-15000:])
        if i + gemini_batch < len(ready):
            time.sleep(delay_sec)

    meta = write_meta(archive, len(brands_ref), bool(api_key), len(added_records), dupes_skipped, excluded_count)
    avg_imgs_batch = round(
        sum(len(r.get("galleryUrls") or []) for r in added_records) / max(len(added_records), 1),
        2,
    )
    report = {
        "runAt": datetime.now(timezone.utc).isoformat(),
        "added": len(added_records),
        "remainingCandidates": remaining,
        "dupesSkipped": dupes_skipped,
        "excluded": excluded_count,
        "multiImageAdded": multi_img_added,
        "avgImagesBatch": avg_imgs_batch,
        "totalArchived": len(archive),
        "activeBrands": meta["activeBrandsCount"],
        "totalBrands": meta["totalBrandsCount"],
        "blockedSources": blocked_sources,
        "pushSent": 0,
    }
    save_json(REPORT_PATH, report)
    print(f"\n[BACKFILL REPORT] {json.dumps(report, ensure_ascii=False, indent=2)}", flush=True)


if __name__ == "__main__":
    main()
