#!/usr/bin/env python3
"""
RPM AI — App-Native Automated Automotive News Robot (v2.0).

Features:
- Arabic-first ingestion (Priority 1 Arabic feeds, Priority 2 English global/leak/review feeds).
- Editorial taste weighting (editorial_profile.json): German / Hypercars / Luxury / Bespoke /
  Tuners / Auctions / Saudi & Gulf prioritized, recalls/politics/tariffs/trucks/insurance excluded.
- Real image extraction (RSS media:content, media:thumbnail, enclosure, content HTML, og:image)
  plus safe extra gallery images when directly present.
- Smart Arabic-first deduplication: attaches English duplicates under extraSources[] instead of repeating.
- Batched Gemini API calls (up to 6 articles per request) to stay safely inside free-tier RPM limits.
- Living archive: appends new stories permanently to archive/articles.json (never wipes old news!),
  writes archive/latest.json and archive/meta.json with honest sync stats.
- Optional Firestore + FCM hook when FIREBASE_SERVICE_ACCOUNT_JSON secret is configured.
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
from urllib.parse import quote, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "sources.json"
PROFILE_PATH = ROOT / "editorial_profile.json"
DATA_DIR = ROOT / "data"
ARCHIVE_DIR = ROOT / "archive"
ARTICLES_PATH = ARCHIVE_DIR / "articles.json"
LATEST_PATH = ARCHIVE_DIR / "latest.json"
META_PATH = ARCHIVE_DIR / "meta.json"
SEEN_PATH = ARCHIVE_DIR / "seen_urls.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
}

ALLOWED_CATEGORIES = [
    "new_cars", "tuning", "leaks", "reviews", "comparisons",
    "prices", "supercars", "tests", "tech", "racing", "latest",
]

ALLOWED_REPORT_TYPES = ["official", "leak", "spy", "tuning", "auction", "review", "news"]
ALLOWED_STAGES = ["leak", "spy", "reveal", "orders", "pricing", "production", "delivery", "dealer", "none"]
ALLOWED_TIERS = ["A", "B", "C"]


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
    clean = url.split("#")[0].split("?utm_")[0].split("?fbclid=")[0].strip().lower()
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


def normalize_image_url(u: str) -> str:
    """Percent-encode non-ASCII characters (e.g., Arabic WordPress filenames) so Android/Flutter loads them reliably."""
    u = (u or "").strip()
    if not u.startswith("http"):
        return ""
    try:
        parts = urlsplit(u)
        path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="=&+%:@!$'()*,;/-._~")
        return urlunsplit((parts.scheme, parts.netloc, path, query, ""))
    except Exception:
        return u


def is_valid_car_image_url(u: str) -> bool:
    if not u or not u.startswith("http"):
        return False
    low = u.lower()
    bad_parts = [
        "gravatar", "/avatar", "favicon", "/logo", "logo-", "-logo.", "sprite",
        "pixel", "1x1", "placeholder", "blank.", "emoji", "/badge", "button",
        ".svg", "doubleclick", "/ads/", "/advert", "banner", "/themes/",
        "whatsapp", "telegram", "newsletter", "subscribe", "/author/", "/profile/",
    ]
    return not any(b in low for b in bad_parts)


def extract_rss_images(entry: Any) -> list[str]:
    imgs: list[str] = []
    def add(u: str | None) -> None:
        clean = normalize_image_url(u or "")
        if clean and is_valid_car_image_url(clean) and clean not in imgs:
            imgs.append(clean)

    for m in entry.get("media_content", []) or []:
        add(m.get("url"))
    for m in entry.get("media_thumbnail", []) or []:
        add(m.get("url"))
    for enc in entry.get("enclosures", []) or []:
        t = (enc.get("type") or "").lower()
        u = enc.get("href") or enc.get("url")
        if u and ("image" in t or u.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
            add(u)

    html = ""
    if entry.get("content"):
        html = entry["content"][0].get("value", "")
    html += " " + (entry.get("summary") or "")
    if "<img" in html.lower():
        soup = BeautifulSoup(html, "html.parser")
        for img in soup.find_all("img"):
            add(img.get("data-src") or img.get("src"))
            if len(imgs) >= 4:
                break
    return imgs[:4]


def fetch_page_images(article_url: str) -> list[str]:
    imgs: list[str] = []
    def add(u: str | None) -> None:
        clean = normalize_image_url(u or "")
        if clean and is_valid_car_image_url(clean) and clean not in imgs:
            imgs.append(clean)

    try:
        r = requests.get(article_url, headers=HEADERS, timeout=10)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text[:140000], "html.parser")
        for attr in (
            {"property": "og:image"},
            {"property": "og:image:secure_url"},
            {"name": "twitter:image"},
            {"name": "twitter:image:src"},
        ):
            tag = soup.find("meta", attrs=attr)
            if tag:
                add(tag.get("content"))
        if len(imgs) < 3:
            for meta in soup.find_all("meta", attrs={"property": "og:image"}):
                add(meta.get("content"))
        # Grab up to 2 clean article figures when only 1 og:image exists
        if len(imgs) < 3:
            article_el = soup.find("article") or soup
            for img in article_el.find_all("img"):
                src = img.get("data-lazy-src") or img.get("data-src") or img.get("src") or ""
                if any(ext in src.lower() for ext in (".jpg", ".jpeg", ".webp", ".png")):
                    if not any(s in src.lower() for s in ("-150x", "-300x", "thumb", "small", "cropped-")):
                        add(src)
                if len(imgs) >= 4:
                    break
    except Exception:
        return []
    return imgs[:4]


def match_entities(
    text: str,
    catalog: list[dict[str, Any]],
    max_items: int = 3,
    title_text: str = "",
) -> list[str]:
    found: list[str] = []
    # Match headline first so comparison mentions in excerpt (e.g. "vs G63") never hijack primary brand!
    pass_texts = [normalize_text(title_text), normalize_text(text)] if title_text else [normalize_text(text)]
    for norm in pass_texts:
        if not norm:
            continue
        for item in catalog:
            if item["id"] in found:
                continue
            candidates = [item.get("nameEn", ""), item.get("nameAr", ""), *item.get("aliases", [])]
            for c in candidates:
                nc = normalize_text(c)
                if len(nc) >= 3 and re.search(rf"(?<!\w){re.escape(nc)}(?!\w)", norm):
                    found.append(item["id"])
                    break
            if len(found) >= max_items:
                return found
    return found


def clean_stray_scripts(text: str) -> str:
    """Strips stray accidental tokens (e.g., Thai/Hangul/CJK glitches from fast LLM outputs)."""
    return re.sub(r"[\u0E00-\u0E7F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF\u0400-\u04FF]+", "", text or "").strip()


def is_excluded(text: str, profile: dict[str, Any]) -> bool:
    norm = normalize_text(text)
    for kw in profile.get("exclude_keywords", []):
        nkw = normalize_text(kw)
        if not nkw:
            continue
        if re.search(rf"(?<!\w){re.escape(nkw)}(?!\w)", norm):
            return True
    return False


def compute_priority_score(
    text: str,
    brands: list[str],
    tuners: list[str],
    language: str,
    profile: dict[str, Any],
) -> int:
    tw = profile.get("tier_weights", {})
    norm = normalize_text(text)
    score = 10 if language == "ar" else 4

    if any(b in tw.get("tier1_brands", []) for b in brands):
        score += int(tw.get("tier1_boost", 28))
    elif any(b in tw.get("tier2_brands", []) for b in brands):
        score += int(tw.get("tier2_boost", 15))
    elif any(b in tw.get("tier3_brands", []) for b in brands):
        if any(normalize_text(kw) in norm for kw in tw.get("tier3_highlight_keywords", [])):
            score += int(tw.get("tier3_boost", 8)) + 12
        else:
            score += int(tw.get("tier3_boost", 8))

    if tuners:
        score += int(tw.get("tier1_tuners_boost", 26))
    if any(normalize_text(kw) in norm for kw in tw.get("tier1_ksa_gulf_keywords", [])):
        score += int(tw.get("tier1_ksa_gulf_boost", 28))
    if any(normalize_text(kw) in norm for kw in tw.get("tier1_luxury_auction_keywords", [])):
        score += int(tw.get("tier1_luxury_auction_boost", 24))
    if any(normalize_text(kw) in norm for kw in tw.get("tier2_keywords", [])):
        score += int(tw.get("tier2_boost", 15))
    return score


def detect_fallback_report_type(text: str, tuners: list[str], profile: dict[str, Any]) -> str:
    norm = normalize_text(text)
    if any(normalize_text(k) in norm for k in profile.get("auction_keywords", [])):
        return "auction"
    if any(normalize_text(k) in norm for k in profile.get("leak_keywords", [])):
        return "spy" if ("spy" in norm or "تجسس" in norm) else "leak"
    if tuners:
        return "tuning"
    if "review" in norm or "مراجعة" in norm or "تجربة قيادة" in norm:
        return "review"
    return "news"


def topic_tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    tokens = set(re.findall(r"\b[a-z0-9]{2,}\b", norm))
    stop = {
        "the", "and", "for", "with", "new", "car", "cars", "from", "into", "this",
        "that", "here", "how", "why", "will", "gets", "more", "first", "look",
    }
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
        if not (set(en_brands) & set(ar.get("brandIds", []))):
            continue
        ar_toks = topic_tokens(ar.get("titleOriginal", "") + " " + ar.get("titleAr", ""))
        if len(en_toks & ar_toks) >= 2:
            return ar
    return None


def call_gemini_batch(
    api_key: str,
    models: list[str],
    batch: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Processes up to 6 articles in ONE Gemini API request to stay safely under free-tier RPM limits."""
    if not api_key or not batch:
        return {}
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        print("   [Gemini] google-genai package not installed.")
        return {}

    payload = [
        {
            "id": item["id"],
            "source": item["sourceName"],
            "lang": item["originalLanguage"],
            "title": item["titleOriginal"],
            "excerpt": item["excerpt"][:700],
            "brands": item["brandIds"],
            "tuners": item["tunerIds"],
            "cars": item["carIds"],
        }
        for item in batch
    ]

    prompt = f"""أنت رئيس تحرير تطبيق أخبار سيارات عربي (RPM AI) مخصّص لعشاق السيارات.
ذوق التطبيق: يركّز على الألماني (Mercedes/G-Class/AMG/Maybach، BMW M، Porsche GT/RS، Audi RS)، والفاخر والخارق والتعديل والمزادات، والسعودية والخليج (Ceer/Lucid/EVIQ/الوكلاء/SAR)، والتقنية الصينية (BYD/Yangwang/Xiaomi/NIO/MIIT)، والأمريكي الرياضي، وانتقاء الكبار من الياباني والكوري.
يستبعد: السياسة والرسوم الجمركية، الاستدعاءات واختبارات التصادم، الشاحنات والحافلات التجارية، التأمين والتمويل.

حلّل المقالات التالية وأعد **مصفوفة JSON فقط** (Array)، لكل عنصر فيها نفس قيمة "id" مع الحقول الدقيقة التالية (بدون أي اختراع لمواصفات غير مذكورة، مع **نقل جميع الأرقام كما وردت حرفيًا** مثل 9 ثوانٍ أو 626 حصانًا، وكتابة أسماء الشركات بعربية سليمة أو بالإنجليزية الكاملة مثل BYD بدون خلط أحرف مثل "بي واي D"):
- "id": نفس المعرف
- "shouldExclude": true فقط إذا كان المقال سياسة/استدعاء/تأمين/شاحنة تجارية/خبر ترويجي فارغ، وإلا false
- "titleAr": عنوان عربي حاد وطبيعي بأسلوب صحافة السيارات
- "summaryAr": ملخص عربي واضح ومباشر في جملتين
- "aiSummaryAr": 2-3 جمل تشرح جوهر الخبر ولماذا يهم القارئ
- "whatsNewAr": قائمة من 2-3 نقاط مختصرة جدًا ("ماذا حدث؟"، "ما الجديد؟")
- "keyMetrics": قائمة من 0 إلى 3 شارات أرقام قصيرة فقط إذا وردت صراحة (مثل "1,001 hp" أو "2.5s" أو "800V" أو "SAR 420k")
- "categoryId": واحد فقط من {ALLOWED_CATEGORIES}
- "reportType": واحد فقط من {ALLOWED_REPORT_TYPES}
- "stage": واحد فقط من {ALLOWED_STAGES} (مثل leak/spy/reveal/orders/pricing/production/delivery/dealer/none)
- "tier": "A" للأحداث الكبرى فقط (كشف رسمي ضخم/هايبركار/ألماني مهم/سعودي بارز)، "B" للأخبار المهمة والتعديلات والتسريبات والمزادات، "C" للأخبار السريعة الصغيرة
- "importanceScore": عدد صحيح من 1 إلى 10
- "countryCode": رمز دولة بحرفين مثل DE, IT, JP, US, GB, FR, KR, CN, SA, AE أو WW
- "countryAr": اسم الدولة بالعربية

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""

    http_opts = types.HttpOptions(timeout=45000)
    if hasattr(types, "HttpRetryOptions"):
        http_opts = types.HttpOptions(
            timeout=45000,
            retry_options=types.HttpRetryOptions(attempts=2),
        )
    client = genai.Client(api_key=api_key, http_options=http_opts)
    for model_name in models:
        t0 = time.time()
        print(f"   [Gemini:{model_name}] sending batch of {len(batch)} articles...", flush=True)
        try:
            # Prefer classic generate_content with low/fast latency config
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            )
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=cfg,
            )
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                print(
                    f"   [Gemini:{model_name}] OK: {len(parsed)} articles in {time.time() - t0:.1f}s.",
                    flush=True,
                )
                return {str(x["id"]): x for x in parsed if isinstance(x, dict) and x.get("id")}
            print(f"   [Gemini:{model_name}] unexpected JSON type: {type(parsed)}", flush=True)
        except Exception as e:
            print(f"   [Gemini:{model_name}] failed after {time.time() - t0:.1f}s: {e}", flush=True)
            time.sleep(2)
    return {}


def _init_firebase_app(sa_raw: str) -> bool:
    import firebase_admin
    from firebase_admin import credentials

    if not firebase_admin._apps:
        cred = credentials.Certificate(json.loads(sa_raw))
        firebase_admin.initialize_app(cred)
    return True


def send_fcm_notifications(articles_to_push: list[dict[str, Any]], max_pushes: int = 2) -> None:
    """Sends closed-app Android FCM push notifications independently of Firestore."""
    sa_raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not sa_raw:
        print("[FCM] skipped: FIREBASE_SERVICE_ACCOUNT_JSON secret not set.", flush=True)
        return
    if not articles_to_push:
        return
    try:
        from firebase_admin import messaging

        _init_firebase_app(sa_raw)
        sent = 0
        for art in articles_to_push[:max_pushes]:
            title = str(art.get("titleAr") or "خبر جديد في Apex")[:120]
            body = str(art.get("summaryAr") or "")[:160]
            msg = messaging.Message(
                notification=messaging.Notification(
                    title=title,
                    body=body,
                    image=art.get("imageUrl") if str(art.get("imageUrl") or "").startswith("https://") else None,
                ),
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        channel_id="apex_breaking_news",
                        icon="ic_stat_apex",
                        color="#FF202D",
                        click_action="FLUTTER_NOTIFICATION_CLICK",
                    ),
                ),
                data={
                    "articleId": str(art.get("id") or ""),
                    "type": "article",
                },
                topic="rpm_breaking_news",
            )
            msg_id = messaging.send(msg)
            sent += 1
            print(f"[FCM] SENT {sent}: id={msg_id} | {title[:55]}", flush=True)
    except Exception as e:
        print(f"[FCM] error: {e}", flush=True)


def sync_to_firestore(new_articles: list[dict[str, Any]]) -> None:
    """Optional cloud Firestore mirror — skipped cleanly if no Firestore DB is created yet."""
    sa_raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not sa_raw or not new_articles:
        return
    try:
        from firebase_admin import firestore

        _init_firebase_app(sa_raw)
        db = firestore.client()
        batch = db.batch()
        for art in new_articles:
            ref = db.collection("articles").document(art["id"])
            batch.set(ref, art, merge=True)
        batch.commit()
        print(f"[Firestore] Synced {len(new_articles)} articles.", flush=True)
    except Exception as e:
        print(f"[Firestore] optional mirror skipped: {e}", flush=True)


def build_region_ids(source_regions: list[str], country_code: str, text: str) -> list[str]:
    regs = ["world", *source_regions]
    cc_map = {
        "DE": ["europe", "germany"],
        "IT": ["europe", "italy"],
        "GB": ["europe", "uk"],
        "FR": ["europe", "france"],
        "SE": ["europe"],
        "US": ["usa"],
        "JP": ["japan"],
        "KR": ["south_korea"],
        "CN": ["china"],
        "SA": ["gulf", "saudi"],
        "AE": ["gulf", "uae"],
    }
    regs.extend(cc_map.get(country_code.upper(), []))
    low = normalize_text(text)
    if any(k in low for k in ("السعودية", "الرياض", "جدة", "saudi", "riyadh", "ceer", "سير")):
        regs.extend(["gulf", "saudi"])
    if any(k in low for k in ("الامارات", "دبي", "ابوظبي", "uae", "dubai")):
        regs.extend(["gulf", "uae"])
    return list(dict.fromkeys(regs))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Fetch and rank feeds without calling Gemini or writing archive")
    ap.add_argument("--send-test-push", action="store_true", help="Send a single test FCM push notification using the latest archived article")
    args = ap.parse_args()

    if args.send_test_push:
        arch = load_json(ARTICLES_PATH, [])
        if arch:
            send_fcm_notifications([arch[0]], max_pushes=1)
        else:
            send_fcm_notifications([{
                "id": "test",
                "titleAr": "Apex — تم ربط الإشعارات بنجاح",
                "summaryAr": "سيصلك هنا إشعار فوري بأهم أخبار السيارات والتسريبات.",
            }], max_pushes=1)
        return

    cfg = load_json(SOURCES_PATH, {})
    profile = load_json(PROFILE_PATH, {})
    settings = cfg.get("settings", {})
    sources = sorted(
        [s for s in cfg.get("sources", []) if s.get("enabled")],
        key=lambda s: s.get("priority", 9),
    )

    brands_ref = load_json(DATA_DIR / "brands_ref.json", [])
    tuners_ref = load_json(DATA_DIR / "tuners_ref.json", [])
    cars_ref = load_json(DATA_DIR / "cars_ref.json", [])

    archive: list[dict[str, Any]] = load_json(ARTICLES_PATH, [])
    seen_list: list[str] = load_json(SEEN_PATH, [])
    seen_set = set(seen_list)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    max_new = int(settings.get("max_new_articles_per_run", 24))
    max_per_feed = int(settings.get("max_items_per_feed", 8))
    batch_size = int(settings.get("gemini_batch_size", 6))
    ar_window_h = int(settings.get("arabic_first_window_hours", 48))
    delay_sec = float(settings.get("gemini_delay_seconds", 12.5))
    models = settings.get("gemini_models", ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash"])

    recent_arabic = [a for a in archive[:150] if a.get("originalLanguage") == "ar"]
    candidates: list[dict[str, Any]] = []
    skipped_dupes = 0
    excluded_count = 0

    print(f"Archive={len(archive)} | Seen={len(seen_set)} | Gemini={'ON' if api_key else 'OFF'}")

    for src in sources:
        print(f"-> Fetching [{src['language'].upper()}] {src['name']}")
        try:
            resp = requests.get(src["rssUrl"], headers=HEADERS, timeout=14)
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"   WARN: {src['name']} failed: {e}")
            continue

        for entry in feed.entries[:max_per_feed]:
            link = (entry.get("link") or "").strip()
            title = strip_html(entry.get("title") or "")
            if not link or not title:
                continue

            aid = url_id(link)
            if aid in seen_set or any(c["id"] == aid for c in candidates):
                continue

            excerpt = strip_html(entry.get("summary") or entry.get("description") or "")
            combined = f"{title} {excerpt}"
            if is_excluded(combined, profile):
                seen_set.add(aid)
                excluded_count += 1
                print(f"   [EXCLUDED] {title[:60]}")
                continue

            pub_dt = parse_pub_date(entry)
            if (datetime.now(timezone.utc) - pub_dt).days > 14:
                continue
            matched_brands = match_entities(combined, brands_ref, title_text=title)
            matched_tuners = match_entities(combined, tuners_ref, title_text=title)
            matched_cars = match_entities(combined, cars_ref, title_text=title)

            if src["language"] == "en":
                ar_hit = arabic_duplicate_match(
                    matched_brands,
                    title,
                    [*recent_arabic, *[c for c in candidates if c["originalLanguage"] == "ar"]],
                    ar_window_h,
                )
                if ar_hit is not None:
                    extras = ar_hit.setdefault("extraSources", [])
                    if link not in [e.get("url") for e in extras]:
                        extras.append({"name": src["name"], "url": link, "language": "en"})
                    en_imgs = extract_rss_images(entry)
                    if en_imgs:
                        if "rssImages" in ar_hit and len(ar_hit["rssImages"]) == 0:
                            ar_hit["rssImages"].extend(en_imgs[:2])
                        elif not ar_hit.get("imageUrl") and "galleryUrls" in ar_hit:
                            ar_hit["galleryUrls"] = en_imgs[:2]
                            ar_hit["imageUrl"] = en_imgs[0]
                    seen_set.add(aid)
                    skipped_dupes += 1
                    print(f"   [AR-FIRST MERGE] '{title[:45]}' -> '{ar_hit.get('titleOriginal', '')[:40]}'")
                    continue

            rss_imgs = extract_rss_images(entry)
            priority_score = compute_priority_score(
                combined, matched_brands, matched_tuners, src["language"], profile
            )

            candidates.append({
                "id": aid,
                "titleOriginal": title,
                "excerpt": excerpt,
                "combined": combined,
                "brandIds": matched_brands,
                "tunerIds": matched_tuners,
                "carIds": matched_cars,
                "sourceName": src["nameAr"],
                "sourceUrl": link,
                "defaultRegionIds": src.get("defaultRegionIds", ["world"]),
                "originalLanguage": src["language"],
                "publishedAt": pub_dt.isoformat(),
                "rssImages": rss_imgs,
                "priorityScore": priority_score,
                "extraSources": [],
            })

    # Keep highest-priority candidates matching the user's taste first!
    candidates.sort(key=lambda c: (c["priorityScore"], c["publishedAt"]), reverse=True)
    selected = candidates[:max_new]
    print(f"\nSelected {len(selected)}/{len(candidates)} candidates (excluded={excluded_count}, merged_dupes={skipped_dupes})")

    if args.dry_run:
        for c in selected[:12]:
            print(f"  [P={c['priorityScore']}] [{c['originalLanguage'].upper()}] img={len(c['rssImages'])} | {c['titleOriginal'][:65]}")
        return

    # Fetch og:image / gallery URLs only for selected winners
    for c in selected:
        imgs = list(c["rssImages"])
        if len(imgs) < 2:
            for u in fetch_page_images(c["sourceUrl"]):
                if u not in imgs:
                    imgs.append(u)
                if len(imgs) >= 4:
                    break
        c["galleryUrls"] = imgs[:4]
        c["imageUrl"] = imgs[0] if imgs else None

    # Batched Gemini AI enrichment (6 articles per single API request!)
    ai_map: dict[str, dict[str, Any]] = {}
    if api_key and selected:
        for i in range(0, len(selected), batch_size):
            chunk = selected[i : i + batch_size]
            ai_map.update(call_gemini_batch(api_key, models, chunk))
            if i + batch_size < len(selected):
                time.sleep(delay_sec)

    new_articles: list[dict[str, Any]] = []
    for c in selected:
        aid = c["id"]
        ai = ai_map.get(aid) or {}
        if ai.get("shouldExclude") is True:
            seen_set.add(aid)
            excluded_count += 1
            print(f"   [AI EXCLUDED] {c['titleOriginal'][:55]}")
            continue

        is_ar = c["originalLanguage"] == "ar"
        cat_id = ai.get("categoryId") or ("tuning" if c["tunerIds"] else "latest")
        if cat_id not in ALLOWED_CATEGORIES:
            cat_id = "latest"

        report_type = ai.get("reportType") or detect_fallback_report_type(c["combined"], c["tunerIds"], profile)
        if report_type not in ALLOWED_REPORT_TYPES:
            report_type = "news"

        stage = ai.get("stage") or "none"
        if stage not in ALLOWED_STAGES:
            stage = "none"

        tier = ai.get("tier") or ("A" if c["priorityScore"] >= 45 else ("B" if c["priorityScore"] >= 24 else "C"))
        if tier not in ALLOWED_TIERS:
            tier = "B"

        country_code = str(ai.get("countryCode") or ("SA" if is_ar else "WW")).upper()[:2]
        country_ar = ai.get("countryAr") or ("السعودية" if is_ar else "عالمي")
        title_ar = clean_stray_scripts(ai.get("titleAr") or c["titleOriginal"])
        summary_ar = clean_stray_scripts(ai.get("summaryAr") or c["excerpt"][:240])
        ai_summary_ar = clean_stray_scripts(
            ai.get("aiSummaryAr")
            or (c["excerpt"][:300] if is_ar else f"ملخص أولي من {c['sourceName']}: {c['excerpt'][:220]}")
        )
        whats_new = ai.get("whatsNewAr") if isinstance(ai.get("whatsNewAr"), list) else []
        whats_new = [clean_stray_scripts(str(x)) for x in whats_new if str(x).strip()]
        key_metrics = ai.get("keyMetrics") if isinstance(ai.get("keyMetrics"), list) else []

        importance = ai.get("importanceScore")
        if not isinstance(importance, int):
            importance = 8 if c["priorityScore"] >= 50 else (6 if c["priorityScore"] >= 28 else 4)
        importance = max(1, min(10, importance))

        record = {
            "id": aid,
            "titleAr": title_ar,
            "titleOriginal": c["titleOriginal"],
            "summaryAr": summary_ar,
            "aiSummaryAr": ai_summary_ar,
            "whatsNewAr": [str(x) for x in whats_new[:4]],
            "keyMetrics": [str(x) for x in key_metrics[:3]],
            "categoryId": cat_id,
            "reportType": report_type,
            "stage": stage,
            "tier": tier,
            "importanceScore": importance,
            "priorityScore": c["priorityScore"],
            "regionIds": build_region_ids(c["defaultRegionIds"], country_code, f"{title_ar} {c['combined']}"),
            "countryCode": country_code,
            "countryAr": country_ar,
            "brandIds": c["brandIds"],
            "tunerIds": c["tunerIds"],
            "carIds": c["carIds"],
            "imageUrl": c["imageUrl"],
            "galleryUrls": c["galleryUrls"],
            "sourceName": c["sourceName"],
            "sourceUrl": c["sourceUrl"],
            "originalLanguage": c["originalLanguage"],
            "isTranslated": (not is_ar) and bool(ai.get("titleAr")),
            "isAiProcessed": bool(ai),
            "publishedAt": c["publishedAt"],
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
            "extraSources": c["extraSources"],
        }
        new_articles.append(record)
        seen_set.add(aid)
        print(f"   + [Tier {tier} | {report_type} | P={c['priorityScore']}] img={len(c['galleryUrls'])} ai={'Y' if ai else 'N'} | {title_ar[:55]}")

    if new_articles:
        archive.extend(new_articles)
        # Deduplicate defensively by ID preserving newest record
        by_id: dict[str, dict[str, Any]] = {}
        for item in archive:
            by_id[item["id"]] = item
        archive = list(by_id.values())
        archive.sort(key=lambda a: a.get("publishedAt", ""), reverse=True)
        soft_limit = int(settings.get("archive_soft_limit", 5000))
        if len(archive) > soft_limit:
            archive = archive[:soft_limit]

        latest_limit = int(settings.get("latest_feed_limit", 80))
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:latest_limit])
        save_json(SEEN_PATH, sorted(seen_set)[-12000:])
        urgent = [
            a for a in new_articles
            if a.get("importanceScore", 0) >= 8 or a.get("tier") == "A"
        ]
        urgent.sort(key=lambda a: (a.get("importanceScore", 0), a.get("priorityScore", 0)), reverse=True)
        send_fcm_notifications(urgent, max_pushes=2)
        sync_to_firestore(new_articles)

    meta = {
        "lastRunAt": datetime.now(timezone.utc).isoformat(),
        "totalArchived": len(archive),
        "addedLastRun": len(new_articles),
        "mergedDupesLastRun": skipped_dupes,
        "excludedLastRun": excluded_count,
        "withImagesCount": sum(1 for a in archive if a.get("imageUrl")),
        "aiProcessedCount": sum(1 for a in archive if a.get("isAiProcessed")),
        "leaksAndSpyCount": sum(1 for a in archive if a.get("reportType") in ("leak", "spy")),
        "tuningCount": sum(1 for a in archive if a.get("reportType") == "tuning" or a.get("categoryId") == "tuning"),
        "auctionCount": sum(1 for a in archive if a.get("reportType") == "auction"),
        "geminiEnabled": bool(api_key),
    }
    save_json(META_PATH, meta)
    print(f"\nDONE: +{len(new_articles)} new | total={len(archive)} | withImages={meta['withImagesCount']} | ai={meta['aiProcessedCount']}")


if __name__ == "__main__":
    main()
