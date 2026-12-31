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
import sys
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import media_extractor as mx  # noqa: E402

ROOT = _SCRIPTS_DIR.parent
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


NOISE_PATTERNS = (
    "cookie", "privacy policy", "terms of service", "subscribe", "newsletter",
    "sign up", "all rights reserved", "follow us on", "read more:", "also read",
    "related articles", "getty images", "photo credit", "source:", "want more",
    "click here", "join our", "advertisement", "sponsored", "we may earn",
    "affiliate", "copyright", "motor1.com", "carscoops", "carbuzz",
    "اشترك في", "جميع الحقوق محفوظة", "اقرأ أيضًا", "اقرأ ايضا", "تابعنا على",
    "انضم إلى", "انضم الى", "مقالات ذات صلة", "سياسة الخصوصية", "ملفات تعريف الارتباط",
    "قناة واتساب", "قناة تيليجرام", "تيليجرام", "واتساب", "النشرة البريدية",
)


def _extract_clean_paragraphs(container: Any, max_chars: int = 4800) -> str:
    if container is None:
        return ""
    for tag in container.find_all(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "iframe", "button"]):
        tag.decompose()
    paras: list[str] = []
    seen_p: set[str] = set()
    total = 0
    for p in container.find_all("p"):
        txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if len(txt) < 42:
            continue
        low = txt.lower()
        if any(np in low for np in NOISE_PATTERNS):
            continue
        sig = low[:80]
        if sig in seen_p:
            continue
        seen_p.add(sig)
        paras.append(txt)
        total += len(txt) + 2
        if total >= max_chars or len(paras) >= 18:
            break
    return "\n\n".join(paras)[:max_chars]


def extract_rss_body_text(entry: Any, max_chars: int = 4800) -> str:
    raw_html = ""
    if entry.get("content"):
        raw_html = entry["content"][0].get("value", "") or ""
    if not raw_html:
        raw_html = entry.get("summary") or entry.get("description") or ""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = _extract_clean_paragraphs(soup, max_chars=max_chars)
    if len(text) >= 120:
        return text
    return strip_html(raw_html)[:max_chars]


def fetch_page_images_and_text(article_url: str, max_chars: int = 4800) -> tuple[list[str], str]:
    imgs: list[str] = []
    def add(u: str | None) -> None:
        clean = normalize_image_url(u or "")
        if clean and is_valid_car_image_url(clean) and clean not in imgs:
            imgs.append(clean)

    try:
        r = requests.get(article_url, headers=HEADERS, timeout=14)
        if r.status_code != 200:
            return [], ""
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
            r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text[:260000], "html.parser")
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

        # Extract full readable article body text from the same fetched HTML
        body_text = ""
        selectors = [
            "article .m-rich-text",
            ".post-body",
            ".entry-content",
            ".td-post-content",
            ".post-content",
            ".article-body",
            ".article-content",
            "article",
            "main",
        ]
        for sel in selectors:
            node = soup.select_one(sel)
            if node is not None:
                cand = _extract_clean_paragraphs(node, max_chars=max_chars)
                if len(cand) > len(body_text):
                    body_text = cand
                if len(body_text) >= 650:
                    break
        if len(body_text) < 200:
            body_text = _extract_clean_paragraphs(soup.find("body"), max_chars=max_chars)
        return imgs[:4], body_text
    except Exception:
        return [], ""


def fetch_page_images(article_url: str) -> list[str]:
    imgs, _ = fetch_page_images_and_text(article_url)
    return imgs


def match_entities(
    text: str,
    catalog: list[dict[str, Any]],
    max_items: int = 2,
    title_text: str = "",
) -> list[str]:
    found: list[str] = []
    # Match headline first ONLY; fall back to excerpt ONLY when headline contains 0 entities
    # (prevents competitors mentioned in passing like "rivals Mercedes/BMW" from polluting brand pages).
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
        if found:
            return found
    return found


def clean_stray_scripts(text: str) -> str:
    """Strips stray accidental tokens (Cyrillic, Indic/Telugu, Thai, Hangul, CJK glitches from fast LLMs)."""
    return re.sub(
        r"[\u0400-\u052F\u0900-\u0DFF\u0E00-\u0EFF\u1000-\u1FFF\u3000-\u9FFF\uAC00-\uD7AF]+",
        "",
        text or "",
    ).strip()


def clean_ar_text(text: str) -> str:
    """Scrubs stray scripts and common LLM stutters (e.g. 'ما ماذا حدث؟')."""
    s = clean_stray_scripts(text)
    s = re.sub(r"\bما\s+ماذا\b", "ماذا", s)
    s = re.sub(r"\bعن\s+حد\s+(\d)", r"عند حد \1", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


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


def _invoke_gemini_json_list(
    api_key: str,
    models: list[str],
    prompt: str,
    batch_len: int,
    label: str = "batch",
) -> dict[str, dict[str, Any]]:
    from google import genai
    from google.genai import types

    http_opts = types.HttpOptions(timeout=75000)
    if hasattr(types, "HttpRetryOptions"):
        http_opts = types.HttpOptions(
            timeout=75000,
            retry_options=types.HttpRetryOptions(attempts=2),
        )
    client = genai.Client(api_key=api_key, http_options=http_opts)
    for model_name in models:
        t0 = time.time()
        print(f"   [Gemini:{model_name}] sending {label} of {batch_len} articles...", flush=True)
        try:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
                max_output_tokens=8192,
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


def call_gemini_batch(
    api_key: str,
    models: list[str],
    batch: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Translates and structures up to 3 full articles in one Gemini API request."""
    if not api_key or not batch:
        return {}
    try:
        from google import genai  # noqa: F401
    except ImportError:
        print("   [Gemini] google-genai package not installed.")
        return {}

    payload = [
        {
            "id": item["id"],
            "source": item["sourceName"],
            "lang": item["originalLanguage"],
            "title": item["titleOriginal"],
            "articleText": (item.get("fullText") or item["excerpt"])[:4200],
            "brands": item["brandIds"],
            "tuners": item["tunerIds"],
            "cars": item["carIds"],
        }
        for item in batch
    ]

    prompt = f"""أنت رئيس تحرير تطبيق أخبار سيارات عربي (Apex) مخصّص لعشاق السيارات.
هدفنا أن يقرأ المستخدم **التقرير كاملًا ومترجمًا بعربية احترافية داخل التطبيق** دون الحاجة لمغادرة التطبيق نحو الموقع الخارجي.
ذوق التطبيق: يركّز على الألماني (Mercedes/G-Class/AMG/Maybach، BMW M، Porsche GT/RS، Audi RS)، والفاخر والخارق والتعديل والمزادات، والسعودية والخليج (Ceer/Lucid/EVIQ/الوكلاء/SAR)، والتقنية الصينية (BYD/Yangwang/Xiaomi/NIO/MIIT)، والأمريكي الرياضي، وانتقاء الكبار من الياباني والكوري.
يستبعد: السياسة والرسوم الجمركية، الاستدعاءات واختبارات التصادم، الشاحنات والحافلات التجارية، التأمين والتمويل.

حلّل وترجم المقالات التالية وأعد **مصفوفة JSON فقط** (Array)، لكل عنصر نفس قيمة "id" مع الحقول الدقيقة التالية:
قواعد صارمة:
- انقل جميع الأرقام والمواصفات والتصريحات كما وردت حرفيًا (لا تخترع أي مواصفة أو سعر غير مذكور في articleText).
- اكتب أسماء الشركات بعربية سليمة أو بالإنجليزية الكاملة مثل BYD أو BMW بدون خلط أحرف مثل "بي واي D"، ولا تكتب أي أحرف تايلاندية أو صينية أو كورية.
- لا تكتب عبارات مكررة مثل "ما ماذا حدث؟" ولا تقل للقارئ "اقرأ المزيد في الموقع".
- لا تكرر نص aiSummaryAr داخل bodyParagraphsAr.

الحقول المطلوبة:
- "id": نفس المعرف
- "shouldExclude": true فقط إذا كان المقال سياسة/استدعاء/تأمين/شاحنة تجارية/خبر ترويجي فارغ، وإلا false
- "titleAr": عنوان عربي حاد وطبيعي بأسلوب صحافة السيارات
- "summaryAr": ملخص موجز للبطاقة (جملة أو جملتان، حتى 28 كلمة)
- "aiSummaryAr": خلاصة تنفيذية مختلفة الصياغة عن summaryAr توضح الزبدة ولماذا يهم الخبر (جملة أو جملتان فقط)
- "bodyParagraphsAr": قائمة من **4 إلى 6 فقرات عربية غنية ومفصلة** تترجم وتغطي **كامل تفاصيل articleText** (الحقائق، التصريحات، الأرقام، المقارنات، السياق، التواريخ، الأسعار). إذا كان articleText قصيرًا جدًا (أقل من 350 حرفًا) فاكتب 2–3 فقرات صادقة تغطي المتوفر دون حشو أو اختراع.
- "whatsNewAr": 2 إلى 3 نقاط مباشرة وقصيرة جدًا بدون بادئات "ماذا حدث؟" أو "ما الجديد؟"
- "keyMetrics": 0 إلى 3 شارات أرقام قصيرة فقط إذا وردت صراحة (مثل "1,001 hp" أو "50 MPH" أو "2.5s" أو "800V" أو "SAR 420k")
- "readTimeMinutes": عدد صحيح من 2 إلى 6
- "categoryId": واحد فقط من {ALLOWED_CATEGORIES}
- "reportType": واحد فقط من {ALLOWED_REPORT_TYPES}
- "stage": واحد فقط من {ALLOWED_STAGES}
- "tier": "A" للأحداث الكبرى فقط، "B" للمهمة والتعديلات والتسريبات والمزادات، "C" للصغيرة
- "importanceScore": عدد صحيح من 1 إلى 10
- "countryCode": رمز دولة بحرفين مثل DE, IT, JP, US, GB, FR, KR, CN, SA, AE أو WW
- "countryAr": اسم الدولة بالعربية
- "primaryBrandIds": مصفوفة تحتوي **الشركة الأساسية الفعلية للخبر فقط** (شركة واحدة عادةً، أو اثنتين كحد أقصى للمقارنات المباشرة/الاندماج فقط، أو [] للمقالات والقوائم العامة — ممنوع إضافة شركات ذُكرت كمنافس فقط!)

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""
    return _invoke_gemini_json_list(api_key, models, prompt, len(batch), label="full-batch")


def call_gemini_enrich_batch(
    api_key: str,
    models: list[str],
    batch: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Backfills rich multi-paragraph Arabic bodyParagraphsAr for existing archived articles."""
    if not api_key or not batch:
        return {}
    payload = [
        {
            "id": item["id"],
            "source": item.get("sourceName", ""),
            "lang": item.get("originalLanguage", "en"),
            "titleAr": item.get("titleAr", ""),
            "titleOriginal": item.get("titleOriginal", ""),
            "articleText": item["_fullText"][:4200],
        }
        for item in batch
    ]
    prompt = f"""أنت محرر أخبار سيارات عربي محترف في تطبيق Apex.
مهمتك ترجمة وصياغة **النص الكامل للمقال** باللغة العربية الغنية ليقرأه المستخدم داخل التطبيق دون مغادرته.
أعد **مصفوفة JSON فقط** (Array)، لكل عنصر نفس قيمة "id":
- "id": نفس المعرف
- "summaryAr": ملخص موجز للبطاقة (جملة أو جملتان)
- "aiSummaryAr": زبدة الخبر في جملة أو جملتين مختلفتين عن summaryAr وغير مكررتين داخل الفقرات
- "bodyParagraphsAr": **4 إلى 6 فقرات عربية شاملة ومفصلة** تترجم وتغطي جميع الحقائق والتفاصيل والتصريحات والأرقام والسياق الموجود في articleText. لا تخترع أي معلومة غير مذكورة. لا تكتب أحرفًا غير عربية/إنجليزية ولا عبارة "ما ماذا حدث؟" ولا تحل القارئ إلى موقع خارجي.
- "whatsNewAr": 2 إلى 3 نقاط مباشرة ومختصرة بدون بادئة "ماذا حدث؟" أو "ما ماذا".
- "keyMetrics": 0 إلى 3 شارات أرقام قصيرة فقط إذا وردت صراحة في النص.
- "readTimeMinutes": عدد صحيح من 2 إلى 6.

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""
    return _invoke_gemini_json_list(api_key, models, prompt, len(batch), label="enrich-batch")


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


def write_archive_meta(
    archive: list[dict[str, Any]],
    *,
    added_last_run: int = 0,
    skipped_dupes: int = 0,
    excluded_count: int = 0,
    gemini_enabled: bool = False,
    total_brands: int = 78,
) -> dict[str, Any]:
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
        "addedLastRun": added_last_run,
        "mergedDupesLastRun": skipped_dupes,
        "excludedLastRun": excluded_count,
        "withImagesCount": sum(1 for a in archive if a.get("imageUrl")),
        "multiImageCount": multi_img,
        "avgImagesPerArticle": avg_imgs,
        "specsTableCount": sum(1 for a in archive if a.get("specsTable")),
        "activeBrandsCount": len(active_brands),
        "totalBrandsCount": total_brands,
        "aiProcessedCount": sum(1 for a in archive if a.get("isAiProcessed")),
        "fullReportsCount": sum(1 for a in archive if len(a.get("bodyParagraphsAr") or []) >= 3),
        "leaksAndSpyCount": sum(1 for a in archive if a.get("reportType") in ("leak", "spy")),
        "tuningCount": sum(1 for a in archive if a.get("reportType") == "tuning" or a.get("categoryId") == "tuning"),
        "auctionCount": sum(1 for a in archive if a.get("reportType") == "auction"),
        "geminiEnabled": gemini_enabled,
    }
    save_json(META_PATH, meta)
    return meta


def enrich_existing_archive(
    *,
    api_key: str,
    models: list[str],
    batch_size: int,
    delay_sec: float,
    latest_limit: int,
    limit: int = 50,
) -> None:
    archive: list[dict[str, Any]] = load_json(ARTICLES_PATH, [])
    if not archive:
        print("Archive empty, nothing to enrich.", flush=True)
        return

    # Always scrub stray scripts and duplicate stutters across existing entries
    cleaned_count = 0
    for a in archive:
        for fld in ("titleAr", "summaryAr", "aiSummaryAr"):
            old = str(a.get(fld) or "")
            new = clean_ar_text(old)
            if old != new:
                a[fld] = new
                cleaned_count += 1
        wn = a.get("whatsNewAr")
        if isinstance(wn, list):
            new_wn = [clean_ar_text(str(x)) for x in wn if str(x).strip()]
            if new_wn != wn:
                a["whatsNewAr"] = new_wn
                cleaned_count += 1
    if cleaned_count:
        print(f"Scrubbed {cleaned_count} existing fields for typos/stray scripts.", flush=True)

    targets = [a for a in archive if len(a.get("bodyParagraphsAr") or []) < 3][:limit]
    print(f"Enrich targets: {len(targets)} / {len(archive)} | Gemini={'ON' if api_key else 'OFF'}", flush=True)
    if not api_key or not targets:
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:latest_limit])
        write_archive_meta(archive, gemini_enabled=bool(api_key))
        return

    ready: list[dict[str, Any]] = []
    full_text_map: dict[str, str] = {}
    for idx, art in enumerate(targets, 1):
        url = str(art.get("sourceUrl") or "").strip()
        imgs, text = ([], "")
        if url.startswith("http"):
            imgs, text = fetch_page_images_and_text(url, max_chars=4800)
        if imgs and not art.get("imageUrl"):
            art["imageUrl"] = imgs[0]
            art["galleryUrls"] = imgs[:4]
        elif len(imgs) > len(art.get("galleryUrls") or []):
            merged_imgs = list(dict.fromkeys([*(art.get("galleryUrls") or []), *imgs]))[:4]
            art["galleryUrls"] = merged_imgs

        if len(text) >= 180:
            full_text_map[art["id"]] = text
            ready.append(art)
            print(f"  [{idx}/{len(targets)}] SCRAPED {len(text):4d} chars | {str(art.get('titleAr', ''))[:45]}", flush=True)
        else:
            print(f"  [{idx}/{len(targets)}] SKIP_SHORT ({len(text)} chars, 403/short) | {str(art.get('sourceName', ''))} | {str(art.get('titleAr', ''))[:38]}", flush=True)

    enriched = 0
    for i in range(0, len(ready), batch_size):
        chunk = ready[i : i + batch_size]
        payload_chunk = [
            {**art, "_fullText": full_text_map[art["id"]]}
            for art in chunk
        ]
        ai_map = call_gemini_enrich_batch(api_key, models, payload_chunk)
        for art in chunk:
            ai = ai_map.get(art["id"])
            if not ai:
                continue
            body_raw = ai.get("bodyParagraphsAr")
            if isinstance(body_raw, list):
                body = [clean_ar_text(str(p)) for p in body_raw if str(p).strip() and len(str(p).strip()) >= 25]
                if body:
                    art["bodyParagraphsAr"] = body[:7]
                    art["fullReportGenerated"] = True
                    enriched += 1
            if ai.get("summaryAr"):
                art["summaryAr"] = clean_ar_text(str(ai["summaryAr"]))
            if ai.get("aiSummaryAr"):
                art["aiSummaryAr"] = clean_ar_text(str(ai["aiSummaryAr"]))
            if isinstance(ai.get("whatsNewAr"), list):
                wn = [clean_ar_text(str(x)) for x in ai["whatsNewAr"] if str(x).strip()]
                if wn:
                    art["whatsNewAr"] = wn[:4]
            if isinstance(ai.get("keyMetrics"), list) and ai["keyMetrics"]:
                art["keyMetrics"] = [str(x) for x in ai["keyMetrics"][:3]]
            if isinstance(ai.get("readTimeMinutes"), int):
                art["readTimeMinutes"] = max(1, min(10, ai["readTimeMinutes"]))
            art["isAiProcessed"] = True
            print(f"   ✓ enriched {len(art.get('bodyParagraphsAr') or [])} paras | {art.get('titleAr', '')[:50]}", flush=True)

        # Persist cleanly after every batch
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:latest_limit])
        if i + batch_size < len(ready):
            time.sleep(delay_sec)

    save_json(ARTICLES_PATH, archive)
    save_json(LATEST_PATH, archive[:latest_limit])
    meta = write_archive_meta(archive, gemini_enabled=bool(api_key))
    print(
        f"\nENRICH DONE: +{enriched} full reports | totalFull={meta['fullReportsCount']}/{len(archive)}",
        flush=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Fetch and rank feeds without calling Gemini or writing archive")
    ap.add_argument("--send-test-push", action="store_true", help="Send a single test FCM push notification using the latest archived article")
    ap.add_argument("--enrich-existing", action="store_true", help="Backfill full translated Arabic reports for existing archive articles")
    ap.add_argument("--enrich-limit", type=int, default=50, help="Max archived articles to inspect during --enrich-existing")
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
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    batch_size = int(settings.get("gemini_batch_size", 3))
    delay_sec = float(settings.get("gemini_delay_seconds", 4.5))
    models = settings.get("gemini_models", ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
    latest_limit = int(settings.get("latest_feed_limit", 80))

    if args.enrich_existing:
        enrich_existing_archive(
            api_key=api_key,
            models=models,
            batch_size=batch_size,
            delay_sec=delay_sec,
            latest_limit=latest_limit,
            limit=args.enrich_limit,
        )
        return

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

    max_new = int(settings.get("max_new_articles_per_run", 24))
    max_per_feed = int(settings.get("max_items_per_feed", 8))
    ar_window_h = int(settings.get("arabic_first_window_hours", 48))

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
            rss_body = extract_rss_body_text(entry, max_chars=4800)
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
                "rssBody": rss_body,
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

    # Fetch verified high-res cover + unique galleryImages (2-6) + full article text + specsTable!
    for c in selected:
        rss_cover = c["rssImages"][0] if c["rssImages"] else None
        rich = mx.fetch_article_rich_data(
            c["sourceUrl"],
            cover_hint=rss_cover,
            max_chars=4800,
            max_gallery=6,
        )
        if rich["cover"] or rich["galleryImages"]:
            c["imageUrl"] = rich["cover"]
            c["galleryImages"] = rich["galleryImages"]
            c["galleryUrls"] = ([rich["cover"]] if rich["cover"] else []) + list(rich["galleryImages"])
        else:
            # Fallback to verified RSS candidates if article HTML returned 403
            cov, gal, _ = mx.verify_unique_images(c["rssImages"], cover_url=rss_cover, min_width=600, max_gallery=6)
            c["imageUrl"] = cov
            c["galleryImages"] = gal
            c["galleryUrls"] = ([cov] if cov else []) + list(gal)
        c["specsTable"] = rich["specsTable"]
        page_text = rich["fullText"]
        best_text = page_text if len(page_text) >= len(c["rssBody"]) else c["rssBody"]
        if len(best_text) < len(c["excerpt"]):
            best_text = c["excerpt"]
        c["fullText"] = best_text

    # Batched Gemini AI translation & full-report generation (3 full articles per request)
    ai_map: dict[str, dict[str, Any]] = {}
    if api_key and selected:
        for i in range(0, len(selected), batch_size):
            chunk = selected[i : i + batch_size]
            ai_map.update(call_gemini_batch(api_key, models, chunk))
            if i + batch_size < len(selected):
                time.sleep(delay_sec)

    new_articles: list[dict[str, Any]] = []
    valid_brand_ids = {b["id"] for b in brands_ref}
    for c in selected:
        aid = c["id"]
        ai = ai_map.get(aid) or {}
        is_ar = c["originalLanguage"] == "ar"
        if api_key and not is_ar and not ai:
            print(f"   [DEFER] Gemini returned empty for EN article; will retry next run: {c['titleOriginal'][:50]}", flush=True)
            continue
        if ai.get("shouldExclude") is True:
            seen_set.add(aid)
            excluded_count += 1
            print(f"   [AI EXCLUDED] {c['titleOriginal'][:55]}")
            continue

        if isinstance(ai.get("primaryBrandIds"), list):
            ai_brands = [str(b) for b in ai["primaryBrandIds"] if str(b) in valid_brand_ids][:2]
            c["brandIds"] = ai_brands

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
        title_ar = clean_ar_text(ai.get("titleAr") or c["titleOriginal"])
        summary_ar = clean_ar_text(ai.get("summaryAr") or c["excerpt"][:240])
        ai_summary_ar = clean_ar_text(
            ai.get("aiSummaryAr")
            or (c["excerpt"][:300] if is_ar else f"ملخص أولي من {c['sourceName']}: {c['excerpt'][:220]}")
        )
        body_raw = ai.get("bodyParagraphsAr") if isinstance(ai.get("bodyParagraphsAr"), list) else []
        body_paras = [clean_ar_text(str(p)) for p in body_raw if str(p).strip() and len(str(p).strip()) >= 20]
        if not body_paras and len(c["fullText"]) >= 120 and is_ar:
            body_paras = [clean_ar_text(p) for p in c["fullText"].split("\n\n") if len(p.strip()) >= 35][:6]

        whats_new = ai.get("whatsNewAr") if isinstance(ai.get("whatsNewAr"), list) else []
        whats_new = [clean_ar_text(str(x)) for x in whats_new if str(x).strip()]
        key_metrics = ai.get("keyMetrics") if isinstance(ai.get("keyMetrics"), list) else []
        read_mins = ai.get("readTimeMinutes")
        if not isinstance(read_mins, int):
            read_mins = max(2, min(6, len(" ".join(body_paras)) // 500 + 1))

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
            "bodyParagraphsAr": body_paras[:7],
            "fullReportGenerated": len(body_paras) >= 3,
            "readTimeMinutes": read_mins,
            "whatsNewAr": [str(x) for x in whats_new[:4]],
            "keyMetrics": [str(x) for x in key_metrics[:3]],
            "specsTable": c.get("specsTable", []),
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
            "galleryImages": c.get("galleryImages", []),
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
        print(f"   + [Tier {tier} | {report_type} | P={c['priorityScore']}] img={len(c['galleryUrls'])} specs={len(record['specsTable'])} paras={len(body_paras)} ai={'Y' if ai else 'N'} | {title_ar[:45]}")

    if new_articles:
        archive.extend(new_articles)
        by_id: dict[str, dict[str, Any]] = {}
        for item in archive:
            by_id[item["id"]] = item
        archive = list(by_id.values())
        archive.sort(key=lambda a: a.get("publishedAt", ""), reverse=True)
        soft_limit = int(settings.get("archive_soft_limit", 5000))
        if len(archive) > soft_limit:
            archive = archive[:soft_limit]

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

    meta = write_archive_meta(
        archive,
        added_last_run=len(new_articles),
        skipped_dupes=skipped_dupes,
        excluded_count=excluded_count,
        gemini_enabled=bool(api_key),
        total_brands=len(brands_ref),
    )
    print(f"\nDONE: +{len(new_articles)} new | total={len(archive)} | full={meta['fullReportsCount']} | withImages={meta['withImagesCount']} | ai={meta['aiProcessedCount']}")


if __name__ == "__main__":
    main()
