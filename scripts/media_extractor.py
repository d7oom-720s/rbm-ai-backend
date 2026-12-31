#!/usr/bin/env python3
"""
Shared media, full-article paragraph, specs-table, and deduplication utilities for Apex.

IMPORTANT: Zero Firebase / FCM imports here so backfill_21d.py can reuse this module
while remaining physically incapable of sending push notifications.
"""

from __future__ import annotations

import hashlib
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
}

IMG_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "image/avif,image/webp,image/jpeg,image/png,*/*;q=0.8",
}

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

BAD_IMG_SUBSTRINGS = (
    "gravatar", "/avatar", "avatar-", "favicon", "/logo", "logo-", "-logo.",
    "_logo", "sprite", "pixel", "1x1", "placeholder", "blank.", "spacer",
    "emoji", "/badge", "button", ".svg", ".gif", ".ico", ".bmp", "data:image",
    "doubleclick", "googlesyndication", "/ads/", "/ad/", "/advert", "banner",
    "/themes/", "/plugins/", "whatsapp", "telegram", "newsletter", "subscribe",
    "/author/", "/authors/", "/writer/", "/profile/", "/share", "social-icon",
    "facebook.com", "twitter.com", "instagram.com", "youtube.com/s/",
    "loading.", "spinner", "transparent", "widget", "promo-", "sidebar",
)

STRIP_IMG_QUERY_KEYS = {
    "resize", "crop", "w", "h", "fit", "quality", "q", "ssl", "width", "height",
    "dpr", "s", "format", "auto", "strip", "blur", "sig", "v", "ver", "cb",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
}

STRIP_ARTICLE_QUERY_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source", "amp",
}


def normalize_text(text: str) -> str:
    s = (text or "").lower()
    s = re.sub(r"[\u0617-\u061A\u064B-\u0652\u0640]", "", s)
    for src, dst in [("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي")]:
        s = s.replace(src, dst)
    return re.sub(r"\s+", " ", s).strip()


def canonical_article_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        p = urlsplit(raw)
        host = p.netloc.lower().removeprefix("www.")
        path = re.sub(r"/+", "/", p.path).rstrip("/")
        q = [(k, v) for k, v in parse_qsl(p.query) if k.lower() not in STRIP_ARTICLE_QUERY_KEYS]
        return urlunsplit(("https", host, path, urlencode(sorted(q)), "")).lower()
    except Exception:
        return raw.split("#")[0].rstrip("/").lower()


def url_id(url: str) -> str:
    clean = canonical_article_url(url)
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]


def normalize_image_url(u: str, base_url: str = "") -> str:
    u = (u or "").strip()
    if not u or u.startswith("data:") or u.startswith("javascript:"):
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif base_url and not u.startswith("http"):
        u = urljoin(base_url, u)
    if not u.startswith("http"):
        return ""
    try:
        parts = urlsplit(u)
        path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="=&+%:@!$'()*,;/-._~")
        scheme = "https" if parts.scheme.lower() in ("http", "https") else parts.scheme.lower()
        return urlunsplit((scheme, parts.netloc, path, query, ""))
    except Exception:
        return u


def canonical_image_key(url: str) -> str:
    """Maps resize/crop/WP-suffix variants of the exact same image to one canonical dedup key."""
    if not url:
        return ""
    try:
        p = urlsplit(url.strip())
        host = p.netloc.lower().removeprefix("www.")
        path = p.path.lower()
        # Strip WordPress resolution suffix: photo-1024x683.jpg -> photo.jpg
        path = re.sub(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)$)", "", path)
        path = re.sub(r"-scaled(?=\.(?:jpe?g|png|webp)$)", "", path)
        path = re.sub(r"-e\d{9,13}(?=\.(?:jpe?g|png|webp)$)", "", path)
        # Strip Motor1 / CDN size buckets (/s1/, /s3/, /s4/, /s5/)
        path = re.sub(r"/s[1-9]/", "/", path)
        # Strip Valnet / CarBuzz CDN dimension paths
        path = re.sub(r"/q:\d+/", "/", path)
        path = re.sub(r"/w:\d+/", "/", path)
        path = re.sub(r"/h:\d+/", "/", path)
        # Keep only non-sizing query params
        kept = [(k.lower(), v) for k, v in parse_qsl(p.query) if k.lower() not in STRIP_IMG_QUERY_KEYS]
        qs = urlencode(sorted(kept))
        return f"{host}{path}" + (f"?{qs}" if qs else "")
    except Exception:
        return url.lower().split("?")[0]


HOTLINK_BLOCKED_IMG_HOSTS = ("autocar.co.uk", "saudishift.com")


def is_strict_car_image_url(u: str) -> bool:
    if not u or not u.startswith("http"):
        return False
    low = u.lower()
    try:
        host = urlsplit(low).netloc
        if any(h in host for h in HOTLINK_BLOCKED_IMG_HOSTS):
            return False
    except Exception:
        pass
    if any(b in low for b in BAD_IMG_SUBSTRINGS):
        return False
    # Reject obvious tiny WP dimension suffix (e.g., -150x150.jpg, -300x200.jpg, -480x320.webp)
    m = re.search(r"-(\d{2,4})x(\d{2,4})\.(?:jpe?g|png|webp)(?:\?|$)", low)
    if m and int(m.group(1)) < 600:
        return False
    # Reject resize/width query params explicitly requesting < 600
    for qm in re.finditer(r"[?&](?:w|width|resize)=(\d{2,4})", low):
        if int(qm.group(1)) < 600:
            return False
    return True


def parse_best_srcset(srcset_str: str, base_url: str = "") -> tuple[str, int]:
    """Selects the highest-resolution candidate URL from an HTML srcset attribute."""
    if not srcset_str:
        return "", 0
    best_url = ""
    best_w = 0
    for part in srcset_str.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        raw_u = tokens[0]
        w = 0
        if len(tokens) >= 2:
            mw = re.match(r"(\d+)w", tokens[1].lower())
            if mw:
                w = int(mw.group(1))
        # Prefer high-res <= 1800px so mobile cache stays crisp & light
        if w > 1800 and best_w >= 800:
            continue
        if w > best_w or (w == 0 and not best_url):
            clean = normalize_image_url(raw_u, base_url=base_url)
            if clean and is_strict_car_image_url(clean):
                best_url = clean
                best_w = w
    return best_url, best_w


def _probe_single_image(url: str, min_width: int = 600, timeout: float = 7.0) -> tuple[str, bool, int, int, str]:
    """
    Fast HTTP 200 + Content-Type: image/* + real pixel width >= min_width probe.
    Streams up to 512 KB so JPEG/PNG/WebP headers decode accurately without wasting bandwidth.
    """
    if not is_strict_car_image_url(url):
        return url, False, 0, 0, "filtered_url"
    try:
        # Send NO Referer (mimics native Android Glide/CachedNetworkImage request to detect hotlink blocks)
        with requests.get(url, headers=IMG_HEADERS, stream=True, timeout=timeout, allow_redirects=True) as r:
            if r.status_code != 200:
                return url, False, 0, 0, f"http_{r.status_code}"
            ctype = (r.headers.get("content-type") or "").lower()
            if not ctype.startswith("image/"):
                return url, False, 0, 0, f"ctype_{ctype[:20]}"
            if any(bad in ctype for bad in ("svg", "gif", "icon", "bmp")):
                return url, False, 0, 0, f"bad_fmt_{ctype[:16]}"
            buf = bytearray()
            for chunk in r.iter_content(chunk_size=32768):
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) >= 24576:
                    try:
                        with Image.open(BytesIO(buf)) as im:
                            w, h = im.size
                            if w < min_width:
                                return url, False, w, h, f"narrow_{w}"
                            if h < 260 or (h > w * 1.35):
                                return url, False, w, h, f"aspect_{w}x{h}"
                            return url, True, w, h, "ok"
                    except Exception:
                        pass
                if len(buf) >= 524288:
                    break
            if len(buf) < 4096:
                return url, False, 0, 0, "tiny_bytes"
            with Image.open(BytesIO(buf)) as im:
                w, h = im.size
                if w < min_width:
                    return url, False, w, h, f"narrow_{w}"
                if h < 260 or (h > w * 1.35):
                    return url, False, w, h, f"aspect_{w}x{h}"
                return url, True, w, h, "ok"
    except Exception as e:
        return url, False, 0, 0, f"err_{type(e).__name__}"


def verify_unique_images(
    candidates: list[str],
    *,
    cover_url: str | None = None,
    min_width: int = 600,
    max_gallery: int = 6,
    max_workers: int = 4,
) -> tuple[str | None, list[str], list[dict[str, Any]]]:
    """
    Validates image candidates in parallel, deduplicates canonically against cover & each other,
    and returns:
      (verified_cover_url, verified_extra_gallery_images, stats_list)
    Backwards-compatible: gallery_images contains ONLY unique extra high-res photos (not repeating cover).
    """
    seen_keys: set[str] = set()
    ordered_unique: list[str] = []

    if cover_url:
        cn = normalize_image_url(cover_url)
        if cn and is_strict_car_image_url(cn):
            seen_keys.add(canonical_image_key(cn))
            ordered_unique.append(cn)

    for u in candidates:
        un = normalize_image_url(u)
        if not un or not is_strict_car_image_url(un):
            continue
        k = canonical_image_key(un)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        ordered_unique.append(un)
        # Probe a small buffer beyond max_gallery in case 1–2 fail HTTP/size checks
        if len(ordered_unique) >= max_gallery + 5:
            break

    if not ordered_unique:
        return None, [], []

    results_map: dict[str, tuple[bool, int, int, str]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_probe_single_image, u, min_width): u for u in ordered_unique}
        for fut in as_completed(futs):
            u, ok, w, h, reason = fut.result()
            results_map[u] = (ok, w, h, reason)

    verified: list[str] = []
    stats: list[dict[str, Any]] = []
    for u in ordered_unique:
        ok, w, h, reason = results_map.get(u, (False, 0, 0, "missing"))
        stats.append({"url": u, "ok": ok, "w": w, "h": h, "reason": reason})
        if ok:
            verified.append(u)

    if not verified:
        return None, [], stats

    # Prefer the passed cover_url if it passed; otherwise promote the first verified high-res article image
    final_cover = verified[0]
    gallery_images = verified[1 : 1 + max_gallery]
    return final_cover, gallery_images, stats


def _extract_specs_table(container: Any) -> list[dict[str, str]]:
    """Extracts structured engineering specs from clean HTML <table> tags inside the article."""
    if container is None:
        return []
    rows: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for table in container.find_all("table"):
        for tr in table.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = re.sub(r"\s+", " ", cells[0].get_text(" ", strip=True)).strip()
            value = re.sub(r"\s+", " ", cells[1].get_text(" ", strip=True)).strip()
            if not label or not value or len(label) > 60 or len(value) > 140:
                continue
            low = f"{label} {value}".lower()
            if any(bad in low for bad in ("cookie", "subscribe", "السعر شامل الإعلان", "المواصفة", "specification")):
                if label.lower() in ("المواصفة", "specification", "spec", "specs", "البند"):
                    continue
            norm_lbl = normalize_text(label)
            if norm_lbl in seen_labels:
                continue
            seen_labels.add(norm_lbl)
            rows.append({"label": label, "value": value})
            if len(rows) >= 16:
                return rows
    return rows


def extract_clean_paragraphs(container: Any, max_chars: int = 4800) -> str:
    if container is None:
        return ""
    clone = BeautifulSoup(str(container), "html.parser")
    for tag in clone.find_all(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "iframe", "button"]):
        tag.decompose()
    paras: list[str] = []
    seen_p: set[str] = set()
    total = 0
    for p in clone.find_all("p"):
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
        if total >= max_chars or len(paras) >= 20:
            break
    return "\n\n".join(paras)[:max_chars]


def _extract_images_from_container(container: Any, base_url: str, max_candidates: int = 16) -> list[str]:
    if container is None:
        return []
    clone = BeautifulSoup(str(container), "html.parser")
    for bad in clone.select(
        "script, style, nav, header, footer, aside, form, noscript, iframe, "
        ".related, .related-posts, .recommended, .comments, #comments, .author-box, "
        ".author, .share, .social, .newsletter, .sidebar, .ad, .ads, .advertisement"
    ):
        bad.decompose()

    candidates: list[str] = []
    seen_keys: set[str] = set()

    def add_url(raw: str, html_w: int = 0) -> None:
        if html_w and html_w < 600:
            return
        clean = normalize_image_url(raw, base_url=base_url)
        if not clean or not is_strict_car_image_url(clean):
            return
        k = canonical_image_key(clean)
        if k in seen_keys:
            return
        seen_keys.add(k)
        candidates.append(clean)

    for img in clone.find_all("img"):
        # Check explicit HTML width attribute first
        raw_w = str(img.get("width") or "").strip().lower().replace("px", "")
        html_w = int(raw_w) if raw_w.isdigit() else 0

        # Check alt/class for obvious icons/avatars/logos
        cls_alt = f"{' '.join(img.get('class') or [])} {img.get('alt') or ''}".lower()
        if any(b in cls_alt for b in ("avatar", "emoji", "logo", "author", "share-icon", "wp-smiley")):
            continue

        # Prefer highest-res srcset first
        picked = ""
        picked_w = 0
        for attr in ("data-lazy-srcset", "data-srcset", "srcset"):
            ss = img.get(attr)
            if ss:
                u, w = parse_best_srcset(ss, base_url=base_url)
                if u:
                    picked, picked_w = u, w
                    break

        if not picked:
            for attr in ("data-original", "data-full-url", "data-large_image", "data-lazy-src", "data-src", "src"):
                val = img.get(attr)
                if val and not str(val).startswith("data:"):
                    picked = str(val)
                    picked_w = html_w
                    break

        if picked:
            add_url(picked, html_w=picked_w if picked_w else html_w)
            if len(candidates) >= max_candidates:
                break

    return candidates


def extract_from_html_fragment(
    html_fragment: str,
    base_url: str,
    *,
    cover_hint: str | None = None,
    max_chars: int = 4800,
    max_gallery: int = 6,
) -> dict[str, Any]:
    """Extracts paragraphs, specsTable, cover image, and verified unique galleryImages from an HTML body fragment (e.g. WP-API content.rendered or RSS content:encoded)."""
    if not html_fragment:
        return {"cover": None, "galleryImages": [], "fullText": "", "specsTable": [], "probeStats": []}
    soup = BeautifulSoup(html_fragment, "html.parser")
    text = extract_clean_paragraphs(soup, max_chars=max_chars)
    specs = _extract_specs_table(soup)
    cands = _extract_images_from_container(soup, base_url=base_url, max_candidates=14)
    cover, gallery, stats = verify_unique_images(
        cands,
        cover_url=cover_hint,
        min_width=600,
        max_gallery=max_gallery,
    )
    return {
        "cover": cover,
        "galleryImages": gallery,
        "fullText": text,
        "specsTable": specs,
        "probeStats": stats,
    }


def fetch_article_rich_data(
    article_url: str,
    *,
    cover_hint: str | None = None,
    max_chars: int = 4800,
    max_gallery: int = 6,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """
    Fetches an article URL ONCE, skips 403/404/network errors fast, and returns:
      { status, cover, galleryImages, fullText, specsTable, probeStats }
    """
    empty = {"status": 0, "cover": None, "galleryImages": [], "fullText": "", "specsTable": [], "probeStats": []}
    try:
        r = requests.get(article_url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200:
            empty["status"] = r.status_code
            return empty
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
            r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text[:360000], "html.parser")

        og_cover = cover_hint
        if not og_cover:
            for attr in (
                {"property": "og:image"},
                {"property": "og:image:secure_url"},
                {"name": "twitter:image"},
                {"name": "twitter:image:src"},
            ):
                tag = soup.find("meta", attrs=attr)
                if tag and tag.get("content"):
                    og_cover = normalize_image_url(tag["content"], base_url=article_url)
                    if is_strict_car_image_url(og_cover):
                        break
                    og_cover = None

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
        best_node = None
        body_text = ""
        for sel in selectors:
            node = soup.select_one(sel)
            if node is not None:
                cand_txt = extract_clean_paragraphs(node, max_chars=max_chars)
                if len(cand_txt) > len(body_text):
                    body_text = cand_txt
                    best_node = node
                if len(body_text) >= 650:
                    break
        if best_node is None:
            best_node = soup.find("article") or soup.find("main") or soup.find("body")
            body_text = extract_clean_paragraphs(best_node, max_chars=max_chars)

        specs = _extract_specs_table(best_node)
        img_cands = _extract_images_from_container(best_node, base_url=article_url, max_candidates=16)

        # Fallback: also inspect <figure> tags anywhere in <article> if content node had fewer than 2 images
        if len(img_cands) < 2 and soup.find("article"):
            for u in _extract_images_from_container(soup.find("article"), base_url=article_url, max_candidates=10):
                if canonical_image_key(u) not in {canonical_image_key(x) for x in img_cands}:
                    img_cands.append(u)

        cover, gallery, stats = verify_unique_images(
            img_cands,
            cover_url=og_cover,
            min_width=600,
            max_gallery=max_gallery,
        )
        return {
            "status": 200,
            "cover": cover,
            "galleryImages": gallery,
            "fullText": body_text,
            "specsTable": specs,
            "probeStats": stats,
        }
    except Exception:
        return empty


def title_tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    words = re.findall(r"[\w]{3,}", norm)
    stop = {
        "the", "and", "for", "with", "new", "car", "cars", "from", "into", "this",
        "that", "here", "how", "why", "will", "gets", "more", "first", "look",
        "على", "من", "الي", "إلى", "في", "عن", "مع", "هذا", "هذه", "بعد", "قبل",
        "الجديد", "الجديدة", "كشف", "سياره", "سيارة", "سيارات", "صور", "مواصفات",
    }
    return {w for w in words if w not in stop}


def is_similar_title(title_a: str, title_b: str) -> bool:
    ta = title_tokens(title_a)
    tb = title_tokens(title_b)
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    if inter >= 4:
        return True
    union = len(ta | tb)
    return union > 0 and (inter / union) >= 0.52
