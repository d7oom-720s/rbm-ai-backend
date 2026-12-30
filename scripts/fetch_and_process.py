#!/usr/bin/env python3
"""
RPM AI — Automated Automotive News Pipeline (Arabic-First + Real Images + Gemini AI + Permanent Archive).

Flow:
1. Fetch verified RSS feeds (Arabic Priority 1 first, then English media/leaks/reviews Priority 2).
2. Deduplicate by URL SHA-256 hash against archive/seen_urls.json (never deletes old news!).
3. Extract real images from RSS media tags or article HTML og:image.
4. Apply Arabic-first rule: if an Arabic article already covered the same brand+model/topic
   within the last 48 hours, attach the English URL to extraSources instead of duplicating.
5. Only for brand-new articles, call Gemini API (if GEMINI_API_KEY is set) to translate/summarize
   into Arabic, classify official vs leak vs tuning vs review, and score importance (1-10).
6. Append to permanent archive/articles.json and regenerate archive/latest.json.
7. Optionally upsert to Cloud Firestore & send FCM push if FIREBASE_SERVICE_ACCOUNT_JSON is set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "sources.json"
DATA_DIR = ROOT / "data"
ARCHIVE_DIR = ROOT / "archive"
ARTICLES_PATH = ARCHIVE_DIR / "articles.json"
LATEST_PATH = ARCHIVE_DIR / "latest.json"
SEEN_PATH = ARCHIVE_DIR / "seen_urls.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; RPMAI-Bot/0.2; +https://github.com/d7oom-720s/rpm-ai-backend)"
}

ALLOWED_CATEGORIES = [
    "new_cars", "tuning", "leaks", "reviews", "comparisons",
    "prices", "supercars", "tests", "tech", "racing", "latest"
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


def url_id(url: str) -> str:
    clean = url.split("#")[0].split("?utm_")[0].strip().lower()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]


def strip_html(text: str) -> str:
    if not text:
        return ""
    soup = BeautifulSoup(text, "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def normalize_text(text: str) -> str:
    s = (text or "").lower()
    s = re.sub(r"[\u0617-\u061A\u064B-\u0652\u0640]", "", s)
    for src, dst in [("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي")]:
        s = s.replace(src, dst)
    return re.sub(r"\s+", " ", s).strip()


def parse_pub_date(entry: Any) -> datetime:
    for key in ("published", "updated", "created"):
        raw = entry.get(key)
        if raw:
            try:
                dt = date_parser.parse(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)


def extract_rss_image(entry: Any) -> str | None:
    # 1. media:content
    for m in entry.get("media_content", []) or []:
        u = m.get("url")
        if u and u.startswith("http"):
            return u
    # 2. media:thumbnail
    for m in entry.get("media_thumbnail", []) or []:
        u = m.get("url")
        if u and u.startswith("http"):
            return u
    # 3. enclosures
    for enc in entry.get("enclosures", []) or []:
        t = (enc.get("type") or "").lower()
        u = enc.get("href") or enc.get("url")
        if u and u.startswith("http") and ("image" in t or u.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
            return u
    # 4. <img> inside content/summary HTML
    html = ""
    if entry.get("content"):
        html = entry["content"][0].get("value", "")
    html += " " + (entry.get("summary") or "")
    if "<img" in html.lower():
        soup = BeautifulSoup(html, "html.parser")
        img = soup.find("img")
        if img and img.get("src", "").startswith("http"):
            return img["src"]
    return None


def fetch_og_image(article_url: str) -> str | None:
    try:
        r = requests.get(article_url, headers=HEADERS, timeout=8)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text[:60000], "html.parser")
        for attr in ({"property": "og:image"}, {"name": "twitter:image"}, {"property": "og:image:url"}):
            tag = soup.find("meta", attrs=attr)
            if tag and tag.get("content", "").startswith("http"):
                return tag["content"].strip()
    except Exception:
        return None
    return None


def match_entities(text: str, catalog: list[dict[str, Any]], max_items: int = 3) -> list[str]:
    norm = normalize_text(text)
    found: list[str] = []
    for item in catalog:
        candidates = [item.get("nameEn", ""), item.get("nameAr", ""), *item.get("aliases", [])]
        for c in candidates:
            nc = normalize_text(c)
            if len(nc) >= 3 and re.search(rf"(?<!\w){re.escape(nc)}(?!\w)", norm):
                found.append(item["id"])
                break
        if len(found) >= max_items:
            break
    return found


def topic_tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    # Keep alphanumeric model codes (g63, m5, 911, gt3, sf90, lx600, r35, etc.)
    tokens = set(re.findall(r"\b[a-z0-9]{2,}\b", norm))
    stop = {"the", "and", "for", "with", "new", "car", "cars", "from", "into", "this", "that", "here", "how", "why", "will", "gets", "more"}
    return tokens - stop


def arabic_duplicate_match(
    en_brands: list[str],
    en_title: str,
    recent_arabic: list[dict[str, Any]],
    window_hours: int,
) -> dict[str, Any] | None:
    if not en_brands:
        return None
    en_toks = topic_tokens(en_title)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    for ar in recent_arabic:
        try:
            ar_dt = date_parser.parse(ar["publishedAt"])
            if ar_dt.tzinfo is None:
                ar_dt = ar_dt.replace(tzinfo=timezone.utc)
            if ar_dt < cutoff:
                continue
        except Exception:
            continue
        shared_brands = set(en_brands) & set(ar.get("brandIds", []))
        if not shared_brands:
            continue
        ar_toks = topic_tokens(ar.get("titleOriginal", "") + " " + ar.get("titleAr", ""))
        if len(en_toks & ar_toks) >= 2:
            return ar
    return None


def call_gemini(
    api_key: str,
    model_primary: str,
    model_fallback: str,
    title: str,
    excerpt: str,
    source_name: str,
    language: str,
    matched_brands: list[str],
    matched_tuners: list[str],
    matched_cars: list[str],
) -> dict[str, Any] | None:
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return None

    client = genai.Client(api_key=api_key)
    prompt = f"""أنت محرر أخبار سيارات محترف لتطبيق RPM AI العربي.
حلّل الخبر التالي وأعد كائن JSON فقط بدون أي نص خارجه أو علامات markdown.

المصدر: {source_name} (اللغة: {language})
العنوان الأصلي: {title}
مقتطف الخبر: {excerpt[:1400]}
معرّفات مقترحة من الدليل: brands={matched_brands}, tuners={matched_tuners}, cars={matched_cars}

المطلوب إرجاع JSON بهذه المفاتيح بالضبط:
{{
  "titleAr": "عنوان عربي جذاب ودقيق بأسلوب صحافة السيارات (بدون مبالغة أو اختلاق)",
  "summaryAr": "ملخص عربي مختصر في جملتين واضحتين",
  "aiSummaryAr": "ملخص ذكي من 2-3 جمل يوضح أهم ما جاء في الخبر",
  "whatsNewAr": ["نقطة جديدة 1", "نقطة جديدة 2"],
  "categoryId": "واحد فقط من: {ALLOWED_CATEGORIES}",
  "reportType": "official أو leak أو review أو tuning أو news",
  "importanceScore": رقم صحيح من 1 إلى 10 (8+ فقط للأخبار العاجلة أو الكشف الرسمي الكبير أو الهايبركار),
  "countryCode": "رمز دولة بحرفين مثل DE, IT, JP, US, GB, FR, KR, CN, SA, AE أو WW",
  "countryAr": "اسم الدولة بالعربية"
}}
"""
    for model_name in (model_primary, model_fallback):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                ),
            )
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("titleAr"):
                return parsed
        except Exception as e:
            print(f"  [Gemini:{model_name}] retry/fallback due to: {e}")
            time.sleep(2)
    return None


def sync_to_firestore(new_articles: list[dict[str, Any]]) -> None:
    sa_raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not sa_raw or not new_articles:
        return
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(json.loads(sa_raw))
            firebase_admin.initialize_app(cred)
        db = firestore.client()
        batch = db.batch()
        for art in new_articles:
            ref = db.collection("articles").document(art["id"])
            batch.set(ref, art, merge=True)
        batch.commit()
        print(f"Synced {len(new_articles)} new articles to Cloud Firestore.")

        # Send push alert only for high-importance news (8+)
        urgent = [a for a in new_articles if a.get("importanceScore", 0) >= 8]
        for art in urgent[:2]:
            msg = messaging.Message(
                notification=messaging.Notification(
                    title=art["titleAr"],
                    body=art["summaryAr"][:140],
                ),
                data={"articleId": art["id"], "type": "article"},
                topic="rpm_breaking_news",
            )
            messaging.send(msg)
            print(f"Sent FCM notification for: {art['titleAr']}")
    except Exception as e:
        print(f"[Firestore/FCM] skipped with error: {e}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Fetch and parse feeds without calling Gemini or writing archive")
    args = ap.parse_args()

    cfg = load_json(SOURCES_PATH, {})
    settings = cfg.get("settings", {})
    sources = [s for s in cfg.get("sources", []) if s.get("enabled")]
    # Always process Arabic Priority 1 before English Priority 2!
    sources.sort(key=lambda s: s.get("priority", 9))

    brands_ref = load_json(DATA_DIR / "brands_ref.json", [])
    tuners_ref = load_json(DATA_DIR / "tuners_ref.json", [])
    cars_ref = load_json(DATA_DIR / "cars_ref.json", [])

    archive: list[dict[str, Any]] = load_json(ARTICLES_PATH, [])
    seen_list: list[str] = load_json(SEEN_PATH, [])
    seen_set = set(seen_list)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    max_new = int(settings.get("max_new_articles_per_run", 18))
    max_per_feed = int(settings.get("max_items_per_feed", 8))
    ar_window_h = int(settings.get("arabic_first_window_hours", 48))
    delay_sec = float(settings.get("gemini_delay_seconds", 4.2))
    model_primary = settings.get("gemini_model_primary", "gemini-2.5-flash")
    model_fallback = settings.get("gemini_model_fallback", "gemini-2.0-flash")

    recent_arabic = [a for a in archive[:120] if a.get("originalLanguage") == "ar"]
    new_articles: list[dict[str, Any]] = []
    skipped_dupes = 0

    print(f"Loaded {len(archive)} archived articles, {len(seen_set)} seen URLs. Gemini key present: {bool(api_key)}")

    for src in sources:
        if len(new_articles) >= max_new:
            break
        print(f"-> Fetching [{src['language'].upper()}] {src['name']} ({src['rssUrl']})")
        try:
            resp = requests.get(src["rssUrl"], headers=HEADERS, timeout=12)
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"   WARN: failed to fetch {src['name']}: {e}")
            continue

        for entry in feed.entries[:max_per_feed]:
            if len(new_articles) >= max_new:
                break
            link = (entry.get("link") or "").strip()
            title = strip_html(entry.get("title") or "")
            if not link or not title:
                continue

            aid = url_id(link)
            if aid in seen_set:
                continue

            excerpt = strip_html(entry.get("summary") or entry.get("description") or "")
            combined_text = f"{title} {excerpt}"
            pub_dt = parse_pub_date(entry)

            matched_brands = match_entities(combined_text, brands_ref)
            matched_tuners = match_entities(combined_text, tuners_ref)
            matched_cars = match_entities(combined_text, cars_ref)

            # Arabic-first deduplication rule!
            if src["language"] == "en":
                ar_hit = arabic_duplicate_match(matched_brands, title, recent_arabic, ar_window_h)
                if ar_hit is not None:
                    extras = ar_hit.setdefault("extraSources", [])
                    if link not in [e.get("url") for e in extras]:
                        extras.append({"name": src["name"], "url": link, "language": "en"})
                    seen_set.add(aid)
                    skipped_dupes += 1
                    print(f"   [ARABIC-FIRST] Linked English '{title[:48]}' to Arabic '{ar_hit['titleAr'][:40]}'")
                    continue

            img_url = extract_rss_image(entry)
            if not img_url and not args.dry_run:
                img_url = fetch_og_image(link)

            ai_data: dict[str, Any] | None = None
            if api_key and not args.dry_run:
                ai_data = call_gemini(
                    api_key=api_key,
                    model_primary=model_primary,
                    model_fallback=model_fallback,
                    title=title,
                    excerpt=excerpt,
                    source_name=src["nameAr"],
                    language=src["language"],
                    matched_brands=matched_brands,
                    matched_tuners=matched_tuners,
                    matched_cars=matched_cars,
                )
                time.sleep(delay_sec)

            is_ar = src["language"] == "ar"
            cat_id = (ai_data or {}).get("categoryId", "latest")
            if cat_id not in ALLOWED_CATEGORIES:
                cat_id = "tuning" if matched_tuners else ("reviews" if "review" in title.lower() else "latest")

            record = {
                "id": aid,
                "titleAr": (ai_data or {}).get("titleAr") or title,
                "titleOriginal": title,
                "summaryAr": (ai_data or {}).get("summaryAr") or excerpt[:240],
                "aiSummaryAr": (ai_data or {}).get("aiSummaryAr") or (
                    excerpt[:280] if is_ar else f"ملخص أولي من {src['name']}: {excerpt[:220]}"
                ),
                "whatsNewAr": (ai_data or {}).get("whatsNewAr") or [],
                "categoryId": cat_id,
                "reportType": (ai_data or {}).get("reportType") or (
                    "leak" if any(k in combined_text.lower() for k in ("spy", "leak", "تسريب", "تجسس")) else "news"
                ),
                "importanceScore": int((ai_data or {}).get("importanceScore") or 5),
                "regionIds": list(dict.fromkeys(["world", *src.get("defaultRegionIds", [])])),
                "countryCode": (ai_data or {}).get("countryCode") or ("SA" if is_ar else "WW"),
                "countryAr": (ai_data or {}).get("countryAr") or ("عالمي" if not is_ar else "الخليج"),
                "brandIds": matched_brands,
                "tunerIds": matched_tuners,
                "carIds": matched_cars,
                "imageUrl": img_url,
                "sourceName": src["nameAr"],
                "sourceUrl": link,
                "originalLanguage": src["language"],
                "isTranslated": (not is_ar) and bool(ai_data),
                "isAiProcessed": bool(ai_data),
                "publishedAt": pub_dt.isoformat(),
                "fetchedAt": datetime.now(timezone.utc).isoformat(),
                "extraSources": [],
            }

            new_articles.append(record)
            seen_set.add(aid)
            if is_ar:
                recent_arabic.insert(0, record)
            print(f"   + [{record['reportType']}] img={'YES' if img_url else 'NO'} ai={'YES' if ai_data else 'RAW'} | {record['titleAr'][:60]}")

    if args.dry_run:
        print(f"\nDRY RUN COMPLETE: would add {len(new_articles)} articles, merged {skipped_dupes} EN dupes into AR.")
        return

    if new_articles:
        archive.extend(new_articles)
        archive.sort(key=lambda a: a.get("publishedAt", ""), reverse=True)
        soft_limit = int(settings.get("archive_soft_limit", 5000))
        if len(archive) > soft_limit:
            archive = archive[:soft_limit]
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:50])
        save_json(SEEN_PATH, sorted(seen_set)[-10000:])
        sync_to_firestore(new_articles)
        print(f"\nARCHIVE UPDATED: +{len(new_articles)} new, total={len(archive)}, merged_dupes={skipped_dupes}")
    else:
        print(f"\nNo brand-new articles found this run (merged_dupes={skipped_dupes}).")


if __name__ == "__main__":
    main()
