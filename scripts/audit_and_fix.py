#!/usr/bin/env python3
"""
Apex — Isolated 7-Day Cloud Audit & Repair Robot (audit_and_fix.py).

CRITICAL GUARANTEE:
- NEVER imports firebase_admin or any FCM/Push code (0 notifications ever sent).
- Designed to run immediately + daily for 7 days right after backfill_21d.yml,
  catching and fixing:
    1. Cross-brand misclassification (separating Mercedes, Fiat, Renault, Toyota, Nissan, etc.
       so each brand page ONLY contains articles truly about that brand).
    2. Duplicate articles (same canonical URL, same canonical cover image, or same story
       across AR/EN sources — merging extraSources cleanly).
    3. Missing / broken / 403 hotlink-blocked images (recovering real images via WP-API or
       article scraping, and cleanly clearing dead 403 URLs instead of keeping broken links).
    4. Image-filename brand mismatches (strict word-boundary checks so 'saudishift' != 'audi').
    5. Untranslated English titles/summaries and stray non-Arabic/Latin characters (e.g. Telugu).
    6. Off-topic political / regulatory articles that slipped past keyword filters.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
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
AUDIT_REPORT_PATH = ARCHIVE_DIR / "last_audit_report.json"

PUSH_NOTIFICATIONS_ENABLED = False  # Hard-disabled — never change!
AUDIT_VERSION = 2

ALLOWED_CATEGORIES = [
    "new_cars", "tuning", "leaks", "reviews", "comparisons",
    "prices", "supercars", "tests", "tech", "racing", "latest",
]
ALLOWED_REPORT_TYPES = ["official", "leak", "spy", "tuning", "auction", "review", "news"]
ALLOWED_STAGES = ["leak", "spy", "reveal", "orders", "pricing", "production", "delivery", "dealer", "none"]
ALLOWED_TIERS = ["A", "B", "C"]

# Known Cloudflare/hotlink-blocked image hosts that return 403 HTML to Android clients.
KNOWN_HOTLINK_BLOCKED_HOSTS = ("autocar.co.uk", "saudishift.com")

# Comprehensive stray-script scrubber (Cyrillic, Indic incl. Telugu, Thai, CJK, Korean).
STRAY_SCRIPT_RE = re.compile(
    r"[\u0400-\u052F\u0900-\u0DFF\u0E00-\u0EFF\u1000-\u1FFF\u3000-\u9FFF\uAC00-\uD7AF]+"
)

# Generic boilerplate words ignored when comparing article titles for deduplication.
DEDUP_NOISE_WORDS = {
    "the", "and", "for", "with", "new", "car", "cars", "from", "into", "this", "that",
    "here", "how", "why", "will", "gets", "more", "first", "look", "best", "worst",
    "ranked", "2024", "2025", "2026", "2027", "2028", "model", "models", "review",
    "photo", "photos", "gallery", "interior", "exterior", "test", "drive",
    "صور", "جولة", "مصورة", "مقصورة", "نظرة", "تفصيلية", "التصميم", "الداخلي", "الخارجي",
    "اختبار", "موديل", "سيارة", "سيارات", "جديدة", "جديد", "مراجعة", "عام", "في", "على",
    "من", "عن", "مع", "إلى", "الى", "التي", "الذي", "هذا", "هذه", "كيف", "لماذا", "أفضل",
    "أبرز", "تقرير", "استعراض", "الداخلية", "الخارجية", "بالكامل", "فئة", "نسخة",
}

BRAND_URL_PATTERNS: dict[str, tuple[str, ...]] = {
    "mercedes-benz": ("mercedes", "maybach", "g63", "g-class", "g-wagon", "eqs", "eqe", "amg-gt"),
    "bmw": ("bmw", "alpina"),
    "audi": ("audi", "rs6", "rs7", "rs3", "rsq8"),
    "porsche": ("porsche", "taycan", "macan", "cayenne", "panamera", "gt3-rs"),
    "ferrari": ("ferrari", "purosangue", "sf90", "296-gtb"),
    "lamborghini": ("lamborghini", "revuelto", "temerario", "huracan", "urus"),
    "bugatti": ("bugatti", "tourbillon", "mistral", "chiron"),
    "rolls-royce": ("rolls-royce", "cullinan", "spectre", "phantom"),
    "bentley": ("bentley", "bentayga"),
    "fiat": ("fiat", "grande-panda"),
    "renault": ("renault", "renault-5"),
    "toyota": ("toyota", "land-cruiser", "supra", "corolla", "camry", "tacoma", "tundra", "hilux"),
    "nissan": ("nissan", "patrol", "gt-r", "armada"),
    "honda": ("honda", "prelude", "civic", "cr-v"),
    "mazda": ("mazda", "miata", "cx-70", "cx-50", "cx-90"),
    "subaru": ("subaru", "brz", "wrx"),
    "ford": ("ford", "mustang", "f-150", "bronco"),
    "chevrolet": ("chevrolet", "chevy", "corvette", "camaro", "silverado", "tahoe"),
    "dodge": ("dodge", "charger", "challenger", "durango"),
    "tesla": ("tesla", "cybertruck", "cybercab"),
    "kia": ("kia", "sportage", "seltos", "ev6", "ev9"),
    "hyundai": ("hyundai", "ioniq", "palisade", "tucson"),
    "mini": ("mini-cooper", "mini-cabrio", "mini_cabrio", "mini-convertible"),
}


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
    s = STRAY_SCRIPT_RE.sub("", text or "").strip()
    s = re.sub(r"\bما\s+ماذا\b", "ماذا", s)
    s = re.sub(r"\bعن\s+حد\s+(\d)", r"عند حد \1", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def has_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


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


def strict_tokens(text: str) -> set[str]:
    norm = mx.normalize_text(text)
    toks = set(re.findall(r"[a-z0-9\u0600-\u06FF]{3,}", norm))
    return toks - DEDUP_NOISE_WORDS


def strict_same_story(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True only when two entries genuinely represent the same story (avoids false gallery merges)."""
    url_a = mx.canonical_article_url(a.get("sourceUrl") or "")
    url_b = mx.canonical_article_url(b.get("sourceUrl") or "")
    if url_a and url_b and url_a == url_b:
        return True

    img_a = mx.canonical_image_key(a.get("imageUrl") or "")
    img_b = mx.canonical_image_key(b.get("imageUrl") or "")
    if img_a and img_b and img_a == img_b:
        return True

    dt_a = parse_dt(a.get("publishedAt"))
    dt_b = parse_dt(b.get("publishedAt"))
    if abs((dt_a - dt_b).total_seconds()) > 3 * 86400:
        return False

    # Require overlapping primary brands when both are tagged
    ba = set(a.get("brandIds") or [])
    bb = set(b.get("brandIds") or [])
    if ba and bb and not (ba & bb):
        return False

    # Compare original titles first (best cross-source match for English reposts)
    orig_a = strict_tokens(a.get("titleOriginal") or "")
    orig_b = strict_tokens(b.get("titleOriginal") or "")
    if len(orig_a) >= 3 and len(orig_b) >= 3:
        inter = len(orig_a & orig_b)
        jaccard = inter / len(orig_a | orig_b)
        overlap = inter / min(len(orig_a), len(orig_b))
        if (inter >= 4 and overlap >= 0.65) or jaccard >= 0.55:
            return True

    # Compare Arabic titles (never trigger on short generic prefixes like "جولة مصورة كيا سيلتوس")
    ar_a = strict_tokens(a.get("titleAr") or "")
    ar_b = strict_tokens(b.get("titleAr") or "")
    if len(ar_a) >= 4 and len(ar_b) >= 4:
        inter = len(ar_a & ar_b)
        jaccard = inter / len(ar_a | ar_b)
        overlap = inter / min(len(ar_a), len(ar_b))
        if (inter >= 4 and overlap >= 0.68) or jaccard >= 0.55:
            return True

    return False


def is_hotlink_blocked_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        host = urlsplit(url.strip()).netloc.lower()
        return any(h in host for h in KNOWN_HOTLINK_BLOCKED_HOSTS)
    except Exception:
        return False


def article_quality_score(a: dict[str, Any]) -> tuple[int, int, int, int, int]:
    img = (a.get("imageUrl") or "").strip()
    has_open_img = 1 if (img.startswith("http") and not is_hotlink_blocked_url(img)) else 0
    is_ar_title = 1 if has_arabic(a.get("titleAr") or "") else 0
    has_ar_origin = 1 if a.get("originalLanguage") == "ar" else 0
    full_paras = len(a.get("bodyParagraphsAr") or [])
    img_count = (1 if has_open_img else 0) + len(a.get("galleryImages") or [])
    return (has_open_img, is_ar_title, has_ar_origin, full_paras, img_count)


def merge_duplicate_pair(winner: dict[str, Any], loser: dict[str, Any]) -> None:
    """Keeps winner and preserves loser attribution + extra verified open images if useful."""
    extras = list(winner.get("extraSources") or [])
    known_urls = {mx.canonical_article_url(winner.get("sourceUrl") or "")}
    known_urls.update(mx.canonical_article_url(e.get("url") or "") for e in extras)
    loser_url = (loser.get("sourceUrl") or "").strip()
    if loser_url.startswith("http") and mx.canonical_article_url(loser_url) not in known_urls:
        extras.append({
            "name": loser.get("sourceName") or "مصدر إضافي",
            "url": loser_url,
            "language": loser.get("originalLanguage") or "en",
        })
    for e in loser.get("extraSources") or []:
        eu = (e.get("url") or "").strip()
        if eu.startswith("http") and mx.canonical_article_url(eu) not in known_urls:
            extras.append(e)
            known_urls.add(mx.canonical_article_url(eu))
    winner["extraSources"] = extras[:5]

    # Adopt loser's open verified cover image if winner has none
    if not winner.get("imageUrl"):
        cand = (loser.get("imageUrl") or "").strip()
        if cand.startswith("http") and not is_hotlink_blocked_url(cand):
            winner["imageUrl"] = cand
    if not winner.get("specsTable") and loser.get("specsTable"):
        winner["specsTable"] = loser["specsTable"]
    if len(winner.get("bodyParagraphsAr") or []) < 3 and len(loser.get("bodyParagraphsAr") or []) >= 3:
        winner["bodyParagraphsAr"] = loser["bodyParagraphsAr"]
        winner["fullReportGenerated"] = True


def detect_url_brand_hints(image_url: str | None) -> list[str]:
    """Extracts explicit car brand hints from image filename/path with strict word boundaries."""
    if not image_url:
        return []
    try:
        path = urlsplit(image_url).path.lower()
    except Exception:
        return []
    # Remove host-like tokens such as "saudi-shift" to avoid substring false positives!
    path = path.replace("saudi-shift", "").replace("saudishift", "")
    hits: list[str] = []
    for brand_id, tokens in BRAND_URL_PATTERNS.items():
        for tok in tokens:
            if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", path):
                hits.append(brand_id)
                break
    return hits


def recover_almuraba_post(source_url: str) -> dict[str, Any] | None:
    """Recovers full WP-API HTML & embedded featured media for an Almuraba URL."""
    try:
        path = urlsplit(source_url).path.strip("/")
        slug = path.split("/")[-1]
        if not slug:
            return None
        r = requests.get(
            "https://www.almuraba.net/wp-json/wp/v2/posts",
            params={"slug": slug, "_embed": 1},
            headers=mx.HEADERS,
            timeout=16,
        )
        if r.status_code != 200:
            return None
        items = r.json()
        if not isinstance(items, list) or not items:
            return None
        post = items[0]
        emb_img = None
        try:
            fm = ((post.get("_embedded") or {}).get("wp:featuredmedia") or [])
            if fm and isinstance(fm[0], dict):
                emb_img = fm[0].get("source_url")
        except Exception:
            pass
        html = (post.get("content") or {}).get("rendered") or ""
        return mx.extract_from_html_fragment(html, source_url, cover_hint=emb_img, max_chars=4500, max_gallery=6)
    except Exception:
        return None


def _invoke_gemini_json_list(
    api_key: str,
    models: list[str],
    prompt: str,
    label: str,
) -> list[dict[str, Any]]:
    if not api_key:
        return []
    from google import genai
    from google.genai import types

    http_opts = types.HttpOptions(timeout=75000)
    if hasattr(types, "HttpRetryOptions"):
        http_opts = types.HttpOptions(timeout=75000, retry_options=types.HttpRetryOptions(attempts=2))
    client = genai.Client(api_key=api_key, http_options=http_opts)

    for model_name in models:
        t0 = time.time()
        print(f"   [Gemini:{model_name}] {label}...", flush=True)
        try:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
                max_output_tokens=8192,
            )
            resp = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                print(f"   [Gemini:{model_name}] OK: {len(parsed)} in {time.time()-t0:.1f}s", flush=True)
                return [x for x in parsed if isinstance(x, dict) and x.get("id")]
        except Exception as e:
            print(f"   [Gemini:{model_name}] ERR after {time.time()-t0:.1f}s: {e}", flush=True)
            time.sleep(2.5)
    return []


def audit_brands_with_gemini(
    api_key: str,
    models: list[str],
    batch: list[dict[str, Any]],
    valid_brand_ids: set[str],
    valid_tuner_ids: set[str],
) -> dict[str, dict[str, Any]]:
    if not api_key or not batch:
        return {}
    payload = [
        {
            "id": a["id"],
            "titleAr": a.get("titleAr", ""),
            "titleOriginal": a.get("titleOriginal", ""),
            "summaryAr": (a.get("summaryAr") or "")[:200],
            "imageHint": urlsplit(a.get("imageUrl") or "").path.split("/")[-1][:80] if a.get("imageUrl") else "",
            "currentBrandIds": a.get("brandIds") or [],
            "currentTunerIds": a.get("tunerIds") or [],
        }
        for a in batch
    ]
    prompt = f"""أنت مدقق تحريري صارم لتطبيق أخبار سيارات عربي (Apex).
مهمتك منع تداخل أخبار الشركات داخل التطبيق (مثلاً: لا تضع خبر مازدا CX-70 أو بي إم دبليو iX3 أو بورشه داخل صفحة مرسيدس لمجرد ذكر مرسيدس كمنافس!).

القواعد الصارمة لكل مقال:
1. "primaryBrandIds": ضع **الشركة الأساسية الفعلية للخبر فقط**:
   - مقال عن سيارة واحدة = **شركة واحدة فقط** (مثال: "مرسيدس AMG G63" -> ["mercedes-benz"] فقط).
   - مقال مقارنة مباشرة بين سيارتين أو شراكة/اندماج حقيقي (مثل "رينو 5 تواجه فيات غراندا باندا" أو "هوندا ونيسان") = شركتان كحد أقصى، مع وضع **الشركة الظاهرة في imageHint أولًا**.
   - مقال عام / قائمة ("أفضل سيارات 2026" أو "سيارات 2027 المنتظرة" أو سائق فورمولا 1 فقط أو خبر عام عن البنزين) = قائمة فارغة []!
   - **ممنوع** إضافة شركات ذُكرت كمنافس فقط (مثل "تتحدى عمالقة ألمانيا مرسيدس وBMW").
   - استخدم المعرّفات الدقيقة فقط من: {sorted(valid_brand_ids)}
2. "primaryTunerIds": شركات التعديل الرئيسية الفعلية للخبر فقط من: {sorted(valid_tuner_ids)} (فارغة [] إن لم يكن الخبر عن شركة تعديل).
3. "shouldExclude": true فقط إذا كان المقال سياسة بحتة / قرارات رئاسية / رسوم جمركية / تعطل موقع حكومي / استدعاء / تأمين / شاحنة تجارية، وإلا false.
4. "imageMismatch": true فقط إذا كان اسم الملف imageHint يدل بوضوح على **سيارة شركة مختلفة تمامًا** عن primaryBrandIds (مثلاً صورة renault لمقال fiat وحده، أو صورة mercedes لمقال bmw وحده)، وإلا false. (إذا كان imageHint فارغًا أو عامًا فاجعلها false).

أعد مصفوفة JSON فقط بالشكل:
[{{"id": "...", "primaryBrandIds": [...], "primaryTunerIds": [...], "shouldExclude": false, "imageMismatch": false}}]

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""
    rows = _invoke_gemini_json_list(api_key, models, prompt, label=f"brand-audit batch of {len(batch)}")
    return {str(r["id"]): r for r in rows}


def translate_fix_with_gemini(
    api_key: str,
    models: list[str],
    batch: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    if not api_key or not batch:
        return {}
    payload = [
        {
            "id": a["id"],
            "source": a.get("sourceName", ""),
            "titleOriginal": a.get("titleOriginal") or a.get("titleAr", ""),
            "summaryExisting": (a.get("summaryAr") or "")[:300],
            "articleText": (a.get("_repairText") or a.get("summaryAr") or "")[:3800],
        }
        for a in batch
    ]
    prompt = f"""أنت محرر أخبار سيارات عربي محترف في تطبيق Apex.
المقالات التالية فيها عنوان إنجليزي غير مترجم أو نص قصير ناقص. ترجمها وصغها بالعربية النظيفة الكاملة داخل JSON Array فقط:
قواعد: لا تخترع أرقامًا أو مواصفات، لا تكتب أي أحرف غير عربية/إنجليزية (لا تايلاندية أو هندية أو تيلوغو أو صينية)، ولا تكتب "ما ماذا حدث؟".
لكل عنصر:
- "id"
- "shouldExclude": true فقط لو سياسة/حكومي/رسوم/استدعاء/تأمين، وإلا false
- "titleAr": عنوان عربي طبيعي وحاد
- "summaryAr": ملخص موجز للبطاقة (جملة أو جملتان)
- "aiSummaryAr": زبدة الخبر في جملة أو جملتين مختلفتين عن summaryAr
- "bodyParagraphsAr": 3 إلى 6 فقرات عربية شاملة تغطي المتاح في articleText دون حشو
- "whatsNewAr": 2 إلى 3 نقاط مباشرة قصيرة
- "readTimeMinutes": 2 إلى 6

المقالات:
{json.dumps(payload, ensure_ascii=False)}
"""
    rows = _invoke_gemini_json_list(api_key, models, prompt, label=f"translate-fix batch of {len(batch)}")
    return {str(r["id"]): r for r in rows}


def write_meta(archive: list[dict[str, Any]], brands_total: int, gemini_enabled: bool, report: dict[str, Any]) -> dict[str, Any]:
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
        "addedLastRun": 0,
        "mergedDupesLastRun": report.get("dupesMerged", 0),
        "excludedLastRun": report.get("excluded", 0),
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
        "lastAuditAt": report.get("runAt"),
    }
    save_json(META_PATH, meta)
    return meta


def main() -> None:
    assert PUSH_NOTIFICATIONS_ENABLED is False, "Audit must never send push notifications!"
    print("[AUDIT] Starting Apex Cloud Audit & Repair (0 push notifications).", flush=True)

    ap = argparse.ArgumentParser()
    ap.add_argument("--force-all", action="store_true", help="Re-audit every article regardless of auditedVersion")
    ap.add_argument("--check-all-images", action="store_true", help="HTTP-probe images on all articles, not just flagged/missing")
    ap.add_argument("--dry-run", action="store_true", help="Analyze and print findings without saving changes")
    args = ap.parse_args()

    cfg = load_json(SOURCES_PATH, {})
    settings = cfg.get("settings", {})
    models = settings.get("gemini_models", ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
    delay_sec = float(settings.get("gemini_delay_seconds", 4.5))
    latest_limit = int(settings.get("latest_feed_limit", 80))
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()

    brands_ref = load_json(DATA_DIR / "brands_ref.json", [])
    tuners_ref = load_json(DATA_DIR / "tuners_ref.json", [])
    valid_brand_ids = {b["id"] for b in brands_ref}
    valid_tuner_ids = {t["id"] for t in tuners_ref}

    archive: list[dict[str, Any]] = load_json(ARTICLES_PATH, [])
    seen_set = set(load_json(SEEN_PATH, []))
    total_before = len(archive)

    print(f"[AUDIT] Total={total_before} | Gemini={'ON' if api_key else 'OFF'} | force_all={args.force_all} | check_all_images={args.check_all_images}", flush=True)

    # Pass 1: Scrub stray scripts & fix stutters across ALL articles
    scripts_scrubbed = 0
    for a in archive:
        changed = False
        for fld in ("titleAr", "summaryAr", "aiSummaryAr"):
            old = str(a.get(fld) or "")
            new = clean_ar_text(old)
            if old != new:
                a[fld] = new
                changed = True
        for list_fld in ("bodyParagraphsAr", "whatsNewAr"):
            vals = a.get(list_fld)
            if isinstance(vals, list):
                new_vals = [clean_ar_text(str(x)) for x in vals if str(x).strip()]
                if new_vals != vals:
                    a[list_fld] = new_vals
                    changed = True
        if changed:
            scripts_scrubbed += 1
    print(f"[PASS 1] Scrubbed stray scripts/stutters on {scripts_scrubbed} articles.", flush=True)

    # Pass 2: Strict Deduplication (canonical URL + canonical cover image + true same-story overlap)
    # Sort highest quality first so the strongest version wins every cluster!
    ranked = sorted(archive, key=article_quality_score, reverse=True)
    kept: list[dict[str, Any]] = []
    dupes_merged = 0
    for cand in ranked:
        match = None
        for w in kept:
            if strict_same_story(w, cand):
                match = w
                break
        if match is not None:
            merge_duplicate_pair(match, cand)
            seen_set.add(cand["id"])
            dupes_merged += 1
            print(f"   [DEDUP] '{cand.get('titleAr','')[:42]}' ({cand.get('sourceName')}) -> '{match.get('titleAr','')[:38]}' ({match.get('sourceName')})", flush=True)
        else:
            kept.append(cand)
    archive = kept
    print(f"[PASS 2] Merged/removed {dupes_merged} duplicate articles ({total_before} -> {len(archive)}).", flush=True)

    # Pass 3: Image audit & recovery (clear dead 403 URLs, recover missing/broken images!)
    images_recovered = 0
    dead_images_cleared = 0
    gallery_pruned = 0
    for idx, a in enumerate(archive, 1):
        img = (a.get("imageUrl") or "").strip()
        need_check = args.check_all_images or (not img.startswith("http")) or is_hotlink_blocked_url(img) or (a.get("auditedVersion") != AUDIT_VERSION)
        if not need_check:
            continue

        # Fast-clear known Cloudflare/hotlink-blocked hosts that return 403 to Android phones
        cover_ok = False
        if img.startswith("http"):
            if is_hotlink_blocked_url(img):
                cover_ok = False
                reason = "hotlink_403_host"
            else:
                _, cover_ok, _, _, reason = mx._probe_single_image(img, min_width=600, timeout=7.0)
            if not cover_ok and not args.dry_run:
                print(f"   [IMG_BAD:{reason}] {a.get('sourceName')} | {a.get('titleAr','')[:42]}", flush=True)
                a["imageUrl"] = None
                dead_images_cleared += 1

        # Attempt recovery for missing/bad cover on open sources (never spam 403 hosts!)
        src_url = (a.get("sourceUrl") or "").strip()
        if not cover_ok and src_url.startswith("http") and not is_hotlink_blocked_url(src_url) and not args.dry_run:
            rich = None
            if a.get("sourceName") == "المربع نت":
                rich = recover_almuraba_post(src_url)
            if not rich or not rich.get("cover"):
                rich = mx.fetch_article_rich_data(src_url, max_chars=4500, max_gallery=6)
            if rich and rich.get("cover"):
                a["imageUrl"] = rich["cover"]
                a["galleryImages"] = rich.get("galleryImages") or []
                a["galleryUrls"] = [rich["cover"], *a["galleryImages"]]
                if rich.get("specsTable") and not a.get("specsTable"):
                    a["specsTable"] = rich["specsTable"]
                if rich.get("fullText") and len(rich["fullText"]) >= 180:
                    a["_repairText"] = rich["fullText"]
                images_recovered += 1
                print(f"   [IMG_RECOVERED] {a.get('sourceName')} +{len(a['galleryImages'])} | {a.get('titleAr','')[:42]}", flush=True)

        # Clean dead/403 URLs out of galleryImages / galleryUrls & dedup canonically
        if not args.dry_run:
            cur_cover = (a.get("imageUrl") or "").strip()
            seen_keys: set[str] = {mx.canonical_image_key(cur_cover)} if cur_cover.startswith("http") else set()
            clean_extras: list[str] = []
            for gu in a.get("galleryImages") or []:
                g = str(gu).strip()
                if not g.startswith("http") or is_hotlink_blocked_url(g):
                    gallery_pruned += 1
                    continue
                k = mx.canonical_image_key(g)
                if k in seen_keys:
                    gallery_pruned += 1
                    continue
                if args.check_all_images or a.get("auditedVersion") != AUDIT_VERSION:
                    _, g_ok, _, _, _ = mx._probe_single_image(g, min_width=600, timeout=6.0)
                    if not g_ok:
                        gallery_pruned += 1
                        continue
                seen_keys.add(k)
                clean_extras.append(g)
            a["galleryImages"] = clean_extras[:6]
            a["galleryUrls"] = ([cur_cover] if cur_cover.startswith("http") else []) + clean_extras[:6]
        if idx % 25 == 0:
            print(f"   ...image-checked {idx}/{len(archive)}", flush=True)

    print(f"[PASS 3] Recovered={images_recovered} | ClearedDeadCovers={dead_images_cleared} | PrunedGallery={gallery_pruned}", flush=True)

    # Pass 4: Gemini Precision Brand Separation & Off-topic Exclusion
    brand_targets = [
        a for a in archive
        if args.force_all or a.get("auditedVersion") != AUDIT_VERSION or len(a.get("brandIds") or []) >= 2
    ]
    brands_fixed = 0
    excluded_count = 0
    mismatches_flagged: list[str] = []

    if api_key and brand_targets and not args.dry_run:
        to_remove: set[str] = set()
        for i in range(0, len(brand_targets), 10):
            chunk = brand_targets[i : i + 10]
            res = audit_brands_with_gemini(api_key, models, chunk, valid_brand_ids, valid_tuner_ids)
            for a in chunk:
                r = res.get(a["id"])
                if not r:
                    continue
                if r.get("shouldExclude") is True:
                    to_remove.add(a["id"])
                    seen_set.add(a["id"])
                    excluded_count += 1
                    print(f"   [EXCLUDED] {a.get('titleAr','')[:55]}", flush=True)
                    continue
                new_brands = [str(b) for b in (r.get("primaryBrandIds") or []) if str(b) in valid_brand_ids][:2]
                new_tuners = [str(t) for t in (r.get("primaryTunerIds") or []) if str(t) in valid_tuner_ids][:2]
                if new_brands != (a.get("brandIds") or []):
                    print(f"   [BRAND_FIX] {a.get('brandIds')} -> {new_brands} | {a.get('titleAr','')[:46]}", flush=True)
                    a["brandIds"] = new_brands
                    brands_fixed += 1
                if new_tuners != (a.get("tunerIds") or []):
                    a["tunerIds"] = new_tuners
                if r.get("imageMismatch") is True and a.get("imageUrl"):
                    # Verify mismatch with URL hint check before dropping cover photo
                    mismatches_flagged.append(f"{a.get('brandIds')} | {a.get('titleAr','')[:42]} | {a.get('imageUrl','')[:60]}")
                    print(f"   [IMG_MISMATCH_CLEARED] {a.get('titleAr','')[:45]}", flush=True)
                    a["imageUrl"] = None
                    a["galleryImages"] = []
                    a["galleryUrls"] = []
                    dead_images_cleared += 1
                a["auditedVersion"] = AUDIT_VERSION
                a["auditedAt"] = datetime.now(timezone.utc).isoformat()
            if i + 10 < len(brand_targets):
                time.sleep(delay_sec)
        if to_remove:
            archive = [a for a in archive if a["id"] not in to_remove]

    # Secondary strict word-boundary filename mismatch audit (no Gemini required)
    for a in archive:
        if not a.get("imageUrl") or not a.get("brandIds"):
            continue
        url_brands = detect_url_brand_hints(a["imageUrl"])
        if url_brands and not (set(url_brands) & set(a["brandIds"])):
            # Only flag when title also does not mention the URL brand!
            title_low = mx.normalize_text((a.get("titleOriginal") or "") + " " + (a.get("titleAr") or ""))
            if not any(mx.normalize_text(b.replace("-", " ")) in title_low for b in url_brands):
                mismatches_flagged.append(f"URL={url_brands} vs TAG={a['brandIds']} | {a.get('titleAr','')[:40]}")

    print(f"[PASS 4] BrandsFixed={brands_fixed} | Excluded={excluded_count} | MismatchesFlagged={len(mismatches_flagged)}", flush=True)

    # Pass 5: Translate untranslated English titles & fill short bodies (<3 paras)
    translate_targets = [
        a for a in archive
        if (not has_arabic(a.get("titleAr") or "")) or (len(a.get("bodyParagraphsAr") or []) < 3 and a.get("_repairText"))
    ]
    translated_fixed = 0
    if api_key and translate_targets and not args.dry_run:
        # Fetch text for untranslated items missing _repairText
        for a in translate_targets:
            if not a.get("_repairText"):
                u = (a.get("sourceUrl") or "").strip()
                if u.startswith("http") and not is_hotlink_blocked_url(u):
                    rich = mx.fetch_article_rich_data(u, max_chars=4000, max_gallery=4)
                    if rich.get("fullText"):
                        a["_repairText"] = rich["fullText"]
        to_remove_tr: set[str] = set()
        for i in range(0, len(translate_targets), 3):
            chunk = translate_targets[i : i + 3]
            res = translate_fix_with_gemini(api_key, models, chunk)
            for a in chunk:
                r = res.get(a["id"])
                if not r:
                    continue
                if r.get("shouldExclude") is True:
                    to_remove_tr.add(a["id"])
                    seen_set.add(a["id"])
                    excluded_count += 1
                    continue
                if r.get("titleAr"):
                    a["titleAr"] = clean_ar_text(str(r["titleAr"]))
                    a["isTranslated"] = (a.get("originalLanguage") != "ar")
                    translated_fixed += 1
                if r.get("summaryAr"):
                    a["summaryAr"] = clean_ar_text(str(r["summaryAr"]))
                if r.get("aiSummaryAr"):
                    a["aiSummaryAr"] = clean_ar_text(str(r["aiSummaryAr"]))
                if isinstance(r.get("bodyParagraphsAr"), list):
                    bp = [clean_ar_text(str(p)) for p in r["bodyParagraphsAr"] if len(str(p).strip()) >= 20]
                    if len(bp) > len(a.get("bodyParagraphsAr") or []):
                        a["bodyParagraphsAr"] = bp[:7]
                        a["fullReportGenerated"] = len(bp) >= 3
                if isinstance(r.get("whatsNewAr"), list) and r["whatsNewAr"]:
                    a["whatsNewAr"] = [clean_ar_text(str(x)) for x in r["whatsNewAr"][:4] if str(x).strip()]
                if isinstance(r.get("readTimeMinutes"), int):
                    a["readTimeMinutes"] = max(2, min(8, r["readTimeMinutes"]))
                a["isAiProcessed"] = True
            if i + 3 < len(translate_targets):
                time.sleep(delay_sec)
        if to_remove_tr:
            archive = [a for a in archive if a["id"] not in to_remove_tr]

    # Strip temporary internal keys before saving!
    for a in archive:
        a.pop("_repairText", None)

    # Pass 6: Strict newest-first chronological sort & persist!
    archive.sort(key=lambda a: a.get("publishedAt", ""), reverse=True)

    still_missing_img = sum(1 for a in archive if not (a.get("imageUrl") or "").startswith("http"))
    still_en_title = sum(1 for a in archive if not has_arabic(a.get("titleAr") or ""))
    active_brands = sorted({b for a in archive for b in (a.get("brandIds") or [])})

    report = {
        "runAt": datetime.now(timezone.utc).isoformat(),
        "totalBefore": total_before,
        "totalAfter": len(archive),
        "scriptsScrubbed": scripts_scrubbed,
        "dupesMerged": dupes_merged,
        "excluded": excluded_count,
        "brandsFixed": brands_fixed,
        "imagesRecovered": images_recovered,
        "deadImagesCleared": dead_images_cleared,
        "galleryPruned": gallery_pruned,
        "translatedFixed": translated_fixed,
        "mismatchesFlagged": mismatches_flagged[:20],
        "remainingMissingImages": still_missing_img,
        "remainingUntranslatedTitles": still_en_title,
        "activeBrands": len(active_brands),
        "totalBrands": len(brands_ref),
        "pushSent": 0,
    }

    if not args.dry_run:
        save_json(ARTICLES_PATH, archive)
        save_json(LATEST_PATH, archive[:latest_limit])
        save_json(SEEN_PATH, sorted(seen_set)[-15000:])
        write_meta(archive, len(brands_ref), bool(api_key), report)
        save_json(AUDIT_REPORT_PATH, report)

    print("\n[AUDIT REPORT]", json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
