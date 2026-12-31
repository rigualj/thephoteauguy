#!/usr/bin/env python3
"""
Zero-dependency static site generator for The Photeau Guy (thephoteauguy.com).

- Reads site.json and gear/gear.json
- Processes raw photos from inbox/gear/<slug>/ using macOS `sips`
  * Bakes EXIF orientation into pixels
  * Resizes to 1600px full and 600px thumb JPEGs
  * Strips ALL EXIF, GPS, XMP, IPTC, and comment metadata (preserving ICC color profile)
- Outputs a pure static site to docs/ with relative paths (GitHub Pages / Cloudflare Pages).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent
SITE_JSON = ROOT / "site.json"
GEAR_JSON = ROOT / "gear" / "gear.json"
INBOX_DIR = ROOT / "inbox"
DOCS_DIR = ROOT / "docs"
ASSETS_SRC_DIR = ROOT / "assets"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff"}
FULL_MAX_PX = 1600
FULL_QUALITY = 82
THUMB_MAX_PX = 600
THUMB_QUALITY = 76

STATUS_CLASSES = {
    "available": "status-available",
    "booked": "status-booked",
    "coming soon": "status-soon",
}


def e(val: object) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def safe_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    return url if parsed.scheme in ("http", "https") else ""


def natural_key(text: str) -> list[object]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def slugify_stem(stem: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", stem.strip()).strip("-").lower()
    return cleaned or "photo"


def format_rate(rate: object) -> str:
    if rate is None or rate == "":
        return ""
    try:
        num = float(str(rate).replace("$", "").replace(",", "").strip())
        return f"${int(num):,}" if num.is_integer() else f"${num:,.2f}"
    except ValueError:
        return str(rate)


# ---------------------------------------------------------------------------
# JPEG EXIF orientation reader & metadata stripper
# ---------------------------------------------------------------------------

def read_jpeg_exif_orientation(data: bytes) -> int:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return 1
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            break
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA or pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        seg_start = pos + 2
        seg_end = pos + seg_len
        if seg_end > n:
            break
        if marker == 0xE1 and data[seg_start : seg_start + 6] == b"Exif\x00\x00":
            tiff = data[seg_start + 6 : seg_end]
            if len(tiff) < 8:
                return 1
            endian = "<" if tiff[:2] == b"II" else (">" if tiff[:2] == b"MM" else "")
            if not endian:
                return 1
            ifd_offset = struct.unpack(endian + "I", tiff[4:8])[0]
            if ifd_offset + 2 > len(tiff):
                return 1
            count = struct.unpack(endian + "H", tiff[ifd_offset : ifd_offset + 2])[0]
            entry_pos = ifd_offset + 2
            for _ in range(count):
                if entry_pos + 12 > len(tiff):
                    break
                tag, typ, cnt = struct.unpack(endian + "HHI", tiff[entry_pos : entry_pos + 8])
                if tag == 0x0112 and typ == 3 and cnt == 1:
                    val = struct.unpack(endian + "H", tiff[entry_pos + 8 : entry_pos + 10])[0]
                    return val if 1 <= val <= 8 else 1
                entry_pos += 12
        pos = seg_end
    return 1


def strip_jpeg_metadata(data: bytes) -> bytes:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data
    out = bytearray(b"\xff\xd8")
    pos = 2
    n = len(data)
    while pos < n:
        if data[pos] != 0xFF:
            out.extend(data[pos:])
            break
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            out.extend(b"\xff\xd9")
            break
        if marker == 0xDA:
            out.extend(b"\xff\xda")
            out.extend(data[pos:])
            break
        if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
            out.extend(bytes((0xFF, marker)))
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        seg_end = pos + seg_len
        if seg_len < 2 or seg_end > n:
            break
        if marker == 0xFE or (0xE0 <= marker <= 0xEF and marker not in (0xE0, 0xE2)):
            pos = seg_end
            continue
        out.extend(bytes((0xFF, marker)))
        out.extend(data[pos:seg_end])
        pos = seg_end
    return bytes(out)


def read_jpeg_size(path: Path) -> tuple[int, int]:
    try:
        data = path.read_bytes()
    except OSError:
        return (0, 0)
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return (0, 0)
    pos = 2
    n = len(data)
    sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            break
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA or pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if marker in sof and pos + 7 <= n:
            h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return (w, h)
        pos += seg_len
    return (0, 0)


def run_sips(args: list[str]) -> None:
    res = subprocess.run(["sips", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"sips failed ({' '.join(args)}): {res.stderr.strip()}")


def bake_orientation_and_resize(src: Path, full_out: Path, thumb_out: Path, tmp_dir: Path) -> None:
    stage = tmp_dir / "stage.jpg"
    run_sips(["-s", "format", "jpeg", "-s", "formatOptions", "95", str(src), "--out", str(stage)])
    orientation = read_jpeg_exif_orientation(stage.read_bytes())
    orient_ops = {
        2: ["-f", "horizontal"],
        3: ["-r", "180"],
        4: ["-f", "vertical"],
        5: ["-r", "90", "-f", "horizontal"],
        6: ["-r", "90"],
        7: ["-r", "270", "-f", "horizontal"],
        8: ["-r", "270"],
    }
    if orientation in orient_ops:
        run_sips([*orient_ops[orientation], str(stage)])

    w, h = read_jpeg_size(stage)
    longest = max(w, h)

    full_tmp = tmp_dir / "full.jpg"
    full_args = ["-s", "format", "jpeg", "-s", "formatOptions", str(FULL_QUALITY)]
    if longest > FULL_MAX_PX or longest == 0:
        full_args += ["-Z", str(FULL_MAX_PX)]
    full_args += [str(stage), "--out", str(full_tmp)]
    run_sips(full_args)

    thumb_tmp = tmp_dir / "thumb.jpg"
    thumb_args = ["-s", "format", "jpeg", "-s", "formatOptions", str(THUMB_QUALITY)]
    if longest > THUMB_MAX_PX or longest == 0:
        thumb_args += ["-Z", str(THUMB_MAX_PX)]
    thumb_args += [str(full_tmp), "--out", str(thumb_tmp)]
    run_sips(thumb_args)

    full_out.write_bytes(strip_jpeg_metadata(full_tmp.read_bytes()))
    thumb_out.write_bytes(strip_jpeg_metadata(thumb_tmp.read_bytes()))


def process_photos(slug: str, item: dict, sync_photos: bool = False, force_photos: bool = False) -> list[dict]:
    inbox = INBOX_DIR / "gear" / slug
    photos_dir = DOCS_DIR / "gear" / slug / "photos"
    thumbs_dir = photos_dir / "thumbs"

    raw_files: list[Path] = []
    if inbox.is_dir():
        raw_files = sorted(
            [p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith(".")],
            key=lambda p: natural_key(p.name),
        )

    expected: set[str] = set()
    used_stems: dict[str, int] = {}
    if raw_files:
        photos_dir.mkdir(parents=True, exist_ok=True)
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        if shutil.which("sips") is None:
            raise RuntimeError("macOS `sips` tool not found.")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for src in raw_files:
                base = slugify_stem(src.stem)
                count = used_stems.get(base, 0) + 1
                used_stems[base] = count
                out_name = f"{base}.jpg" if count == 1 else f"{base}-{count}.jpg"
                expected.add(out_name)
                full_out = photos_dir / out_name
                thumb_out = thumbs_dir / out_name
                if force_photos or not full_out.exists() or not thumb_out.exists() or full_out.stat().st_mtime < src.stat().st_mtime:
                    print(f"  [photo] {slug}/{src.name} -> {out_name}")
                    bake_orientation_and_resize(src, full_out, thumb_out, tmp_dir)

    if sync_photos and inbox.is_dir() and photos_dir.is_dir():
        for existing in list(photos_dir.iterdir()):
            if existing.is_file() and existing.name not in expected:
                existing.unlink()
                t = thumbs_dir / existing.name
                if t.exists():
                    t.unlink()

    if not photos_dir.is_dir():
        return []

    captions = {k.lower(): v for k, v in (item.get("photo_captions") or {}).items()}
    existing_files = [
        p for p in photos_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} and not p.name.startswith(".")
    ]
    existing_files.sort(key=lambda p: natural_key(p.name))
    photo_order = [n.lower() for n in (item.get("photo_order") or [])]
    if photo_order:
        order_map = {name: i for i, name in enumerate(photo_order)}
        existing_files.sort(key=lambda p: (0 if p.name.lower() in order_map else 1, order_map.get(p.name.lower(), 0), natural_key(p.name)))
    cover = (item.get("cover_photo") or "").strip().lower()
    if cover:
        existing_files.sort(key=lambda p: (0 if p.name.lower() == cover or p.stem.lower() == cover else 1))

    out: list[dict] = []
    for p in existing_files:
        thumb_path = thumbs_dir / p.name
        w, h = read_jpeg_size(p) if p.suffix.lower() in {".jpg", ".jpeg"} else (0, 0)
        cap = captions.get(p.name.lower()) or captions.get(p.stem.lower()) or ""
        out.append({
            "file": p.name,
            "full": f"photos/{p.name}",
            "thumb": f"photos/thumbs/{p.name}" if thumb_path.exists() else f"photos/{p.name}",
            "caption": cap,
            "width": w,
            "height": h,
        })
    return out


# ---------------------------------------------------------------------------
# HTML Rendering
# ---------------------------------------------------------------------------

BRAND_MARK_SVG = """<svg class="brand-mark" viewBox="0 0 64 64" width="32" height="32" aria-hidden="true">
  <defs>
    <linearGradient id="hdr-bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#222631"/>
      <stop offset="100%" stop-color="#111318"/>
    </linearGradient>
    <linearGradient id="hdr-blue" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#7dd3fc"/>
      <stop offset="50%" stop-color="#0ea5e9"/>
      <stop offset="100%" stop-color="#0369a1"/>
    </linearGradient>
    <linearGradient id="hdr-amber" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#fcd34d"/>
      <stop offset="100%" stop-color="#d97706"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14" fill="url(#hdr-bg)"/>
  <rect x="1.5" y="1.5" width="61" height="61" rx="12.5" fill="none" stroke="#303543" stroke-width="2"/>
  <circle cx="32" cy="32" r="20" fill="none" stroke="#e4e4e7" stroke-width="2.6"/>
  <path d="M 46.1 17.9 A 20 20 0 0 1 51.3 37.2" fill="none" stroke="url(#hdr-amber)" stroke-width="2.8" stroke-linecap="round"/>
  <g stroke="url(#hdr-blue)" stroke-width="2.4" stroke-linecap="round">
    <line x1="32" y1="15" x2="41" y2="27"/>
    <line x1="46.7" y1="23.5" x2="36.5" y2="37"/>
    <line x1="46.7" y1="40.5" x2="27" y2="37"/>
    <line x1="32" y1="49" x2="23" y2="37"/>
    <line x1="17.3" y1="40.5" x2="27.5" y2="27"/>
    <line x1="17.3" y1="23.5" x2="37" y2="27"/>
  </g>
  <circle cx="32" cy="32" r="6.2" fill="url(#hdr-blue)"/>
  <circle cx="34.2" cy="29.8" r="1.9" fill="#ffffff" opacity="0.85"/>
</svg>"""


IG_ICON_SVG = (
    '<svg class="btn-icon" viewBox="0 0 24 24" width="15" height="15" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2" width="20" height="20" rx="5" ry="5"/>'
    '<path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"/>'
    '<line x1="17.5" y1="6.5" x2="17.51" y2="6.5"/>'
    "</svg>"
)


def render_wordmark() -> str:
    return '<span class="brand-wordmark">THE PHOT<span class="brand-accent">EAU</span> GUY</span>'


def status_badge(status: str) -> str:
    s = (status or "Available").strip()
    cls = STATUS_CLASSES.get(s.lower(), "status-available")
    return f'<span class="badge {cls}">{e(s)}</span>'


def safe_json_script(data: object) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False).replace("</", "<\\/")


def render_shell(
    *,
    title: str,
    description: str,
    asset_prefix: str,
    home_href: str,
    site: dict,
    body_html: str,
    active_nav: str = "rentals",
    og_url: str = "",
    og_image: str = "",
    extra_head: str = "",
    extra_body_end: str = "",
) -> str:
    rentals_email = (site.get("rentals_email") or "rentals@thephoteauguy.com").strip()
    info_email = (site.get("info_email") or "info@thephoteauguy.com").strip()
    ig_url = safe_url(site.get("instagram_url") or "")
    ig_handle = (site.get("instagram_handle") or "@the_photeau_guy").strip()
    personal_url = safe_url(site.get("personal_site_url") or "https://rigual.us/")
    footer_note = (site.get("footer_note") or "Local Chippewa Valley photography & Sony E-Mount lens rentals. Bookings & general inquiries:").strip()

    h_cls = ' class="nav-link is-active"' if active_nav == "home" else ' class="nav-link"'
    r_cls = ' class="nav-link is-active"' if active_nav == "rentals" else ' class="nav-link"'
    f_cls = ' class="nav-link is-active"' if active_nav == "framefit" else ' class="nav-link"'
    t_cls = ' class="nav-link is-active"' if active_nav == "tagteam" else ' class="nav-link"'
    ig_nav = (
        f'\n        <a href="{e(ig_url)}" class="nav-link" target="_blank" rel="noopener noreferrer" aria-label="Instagram {e(ig_handle)}">{IG_ICON_SVG}<span>Instagram</span></a>'
        if ig_url
        else ""
    )

    og_tags = [
        f'<meta property="og:title" content="{e(title)}">',
        f'<meta property="og:description" content="{e(description)}">',
        '<meta property="og:type" content="website">',
        '<meta property="og:site_name" content="The Photeau Guy">',
        f'<meta name="twitter:card" content="{"summary_large_image" if og_image else "summary"}">',
        f'<meta name="twitter:title" content="{e(title)}">',
        f'<meta name="twitter:description" content="{e(description)}">',
    ]
    if og_image:
        og_tags.append(f'<meta property="og:image" content="{e(og_image)}">')
        og_tags.append(f'<meta name="twitter:image" content="{e(og_image)}">')
    if og_url:
        og_tags.append(f'<meta property="og:url" content="{e(og_url)}">')

    canonical_tag = f'\n  <link rel="canonical" href="{e(og_url)}">' if og_url else ""
    extra_head_block = f"\n{extra_head}" if extra_head else ""

    cf_token = (site.get("cloudflare_analytics_token") or "").strip()
    csp_script = "'self' https://static.cloudflareinsights.com" if cf_token else "'self'"
    csp_connect = "'self' https://cloudflareinsights.com" if cf_token else "'self'"
    csp_val = (
        f"default-src 'self'; "
        f"script-src {csp_script}; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; "
        f"connect-src {csp_connect}; "
        f"base-uri 'self'; "
        f"form-action 'self'; "
        f"object-src 'none'"
    )
    security_meta = (
        '\n  <meta name="referrer" content="strict-origin-when-cross-origin">'
        f'\n  <meta http-equiv="Content-Security-Policy" content="{e(csp_val)}">'
    )
    cf_html = (
        f'<!-- Cloudflare Web Analytics --><script type="module" '
        f'src="https://static.cloudflareinsights.com/beacon.min.js" '
        f'data-cf-beacon=\'{{"token": "{e(cf_token)}"}}\'></script><!-- End Cloudflare Web Analytics -->'
        if cf_token
        else ""
    )

    r_href = f"mailto:{rentals_email}?subject={quote('Sony E-Mount Lens Rental Inquiry')}"
    i_href = f"mailto:{info_email}?subject={quote('The Photeau Guy Inquiry')}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(title)}</title>
  <meta name="description" content="{e(description)}">{canonical_tag}{security_meta}
  {"".join(og_tags)}
  <meta name="theme-color" content="#101216">
  <link rel="icon" type="image/svg+xml" href="{e(asset_prefix)}assets/favicon.svg">
  <link rel="stylesheet" href="{e(asset_prefix)}assets/style.css">{extra_head_block}
</head>
<body>
  <header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="{e(home_href)}" aria-label="The Photeau Guy">{BRAND_MARK_SVG}{render_wordmark()}</a>
      <nav class="header-nav" aria-label="Primary">
        <a href="{e(home_href)}"{h_cls}>Home</a>
        <a href="{e(asset_prefix)}rentals/"{r_cls}>Rentals</a>
        <a href="{e(asset_prefix)}framefit/"{f_cls}>FrameFit</a>
        <a href="{e(asset_prefix)}tagteam/"{t_cls}>TagTeam</a>{ig_nav}
      </nav>
    </div>
  </header>

  <main>
{body_html}
  </main>

  <footer class="site-footer">
    <div class="container">
      <div class="footer-brand">{render_wordmark()}</div>
      <p class="footer-note">{e(footer_note)} <a class="footer-link" href="{e(i_href)}">{e(info_email)}</a> &middot; Lens rentals: <a class="footer-link" href="{e(r_href)}">{e(rentals_email)}</a></p>
      <p class="footer-sub">Instagram: <a class="footer-link" href="{e(ig_url)}" target="_blank" rel="noopener noreferrer">{e(ig_handle)}</a>{f' &middot; Day job &amp; engineering: <a class="footer-link" href="{e(personal_url)}" target="_blank" rel="noopener noreferrer">rigual.us</a>' if personal_url else ''}</p>
    </div>
  </footer>
  {extra_body_end}
  <script src="{e(asset_prefix)}assets/app.js" defer></script>
  {cf_html}
</body>
</html>
"""


def render_home(site: dict, entries: list[dict]) -> str:
    info_email = (site.get("info_email") or "info@thephoteauguy.com").strip()
    ig_url = safe_url(site.get("instagram_url") or "")
    ig_handle = (site.get("instagram_handle") or "@the_photeau_guy").strip()
    personal_url = safe_url(site.get("personal_site_url") or "https://rigual.us/")
    site_url = (site.get("site_url") or "").rstrip("/")
    info_mailto = f"mailto:{info_email}?subject={quote('The Photeau Guy — Shoot / Inquiry')}"

    ig_primary_btn = (
        f'<a class="btn btn-primary" href="{e(ig_url)}" target="_blank" rel="noopener noreferrer">{IG_ICON_SVG}<span>Follow {e(ig_handle)}</span></a>'
        if ig_url
        else ""
    )

    body_html = f"""    <section class="container page-section">
      <div class="hero">
        <span class="mount-pill">Eau Claire &amp; Chippewa Falls, WI &middot; Local Photography</span>
        <h1>{e(site.get("home_headline") or "Just a dad with a camera, capturing the Chippewa Valley.")}</h1>
        <p class="hero-sub">
          Software engineer by day (<a class="inline-link" href="{e(personal_url)}" target="_blank" rel="noopener noreferrer">rigual.us</a>), photographer whenever I'm away from the terminal. Just a dad who enjoys photography around the Eau Claire and Chippewa Falls area &mdash; shooting local sports, enthusiast cars, and Wisconsin nature, and sharing the work with the Chippewa Valley.
        </p>
        <div class="hero-actions">
          {ig_primary_btn}
          <a class="btn btn-secondary" href="./rentals/">Sony Lens Rentals</a>
          <a class="btn btn-secondary" href="{e(info_mailto)}">Get in Touch</a>
        </div>
      </div>

      <section class="section-block" id="what-i-shoot">
        <h2 class="section-title">Around the Chippewa Valley</h2>
        <div class="three-grid">
          <div class="card service-card">
            <span class="kicker-sm">Sports &amp; Action</span>
            <h3>Local Sports</h3>
            <p>Youth and high school action, volleyball, football, and local air shows around Eau Claire and Chippewa Falls &mdash; freezing fast moments on Sony telephoto glass.</p>
          </div>
          <div class="card service-card">
            <span class="kicker-sm">Automotive</span>
            <h3>Cars &amp; Builds</h3>
            <p>Golden-hour features, rolling shots, and detail sets for Midwest enthusiast cars &mdash; including photography for private-party showcases on <a class="inline-link" href="https://motoreau.com/" target="_blank" rel="noopener noreferrer">Motoreau</a>.</p>
          </div>
          <div class="card service-card">
            <span class="kicker-sm">Outdoors</span>
            <h3>Nature &amp; Travel</h3>
            <p>Wisconsin seasons, early mornings, wildlife, and family travel landscapes &mdash; always looking for good light wherever the camera tags along.</p>
          </div>
        </div>
      </section>

      <section class="section-block" id="bookings">
        <div class="card dark-card">
          <h2>Shoots &amp; Bookings &mdash; Handled 1:1</h2>
          <p>
            Because I'm a software engineer by day (<a class="inline-link" href="{e(personal_url)}" target="_blank" rel="noopener noreferrer">rigual.us</a>) and shoot photography around family life, I don't keep a rigid booking calendar. Everything is handled directly 1:1 &mdash; if you have a local game, car shoot, or Chippewa Valley idea in mind, send a message on Instagram (<a class="inline-link" href="{e(ig_url)}" target="_blank" rel="noopener noreferrer">{e(ig_handle)}</a>) or email <a class="inline-link" href="{e(info_mailto)}">{e(info_email)}</a>.
          </p>
        </div>
      </section>

      <section class="section-block" id="on-the-side">
        <h2 class="section-title">On the Side</h2>
        <div class="three-grid">
          <div class="card side-card">
            <span class="kicker-sm">Local Gear &middot; {len(entries)} Lenses Available</span>
            <h3>Sony E-Mount Lens Rentals</h3>
            <p>
              Shooting in Eau Claire or Chippewa Falls and want to test flagship Sony glass without waiting on shipping? Four of my personal Sony E-Mount lenses &mdash; including the <strong>FE 70-200mm f/2.8 GM OSS II</strong> and <strong>E 70-350mm G OSS</strong> &mdash; are available for local Weekend and 1-Week pickup.
            </p>
            <div class="side-card-actions">
              <a class="btn btn-primary" href="./rentals/">Browse Lens Rentals &rarr;</a>
            </div>
          </div>

          <div class="card side-card">
            <span class="kicker-sm">Free macOS App &middot; Open Source</span>
            <h3>FrameFit for macOS</h3>
            <p>
              A native macOS app &amp; CLI I built for photographers who want crisp Lanczos5 batch resizing, EXIF gallery mats, 2/3-slide seamless carousel splits, composition grids, and one-click AirDrop to iPhone.
            </p>
            <div class="side-card-actions">
              <a class="btn btn-secondary" href="./framefit/">Explore FrameFit</a>
              <a class="btn btn-secondary" href="https://github.com/rigualj/FrameFit" target="_blank" rel="noopener noreferrer">GitHub Source</a>
            </div>
          </div>

          <div class="card side-card">
            <span class="kicker-sm">Free macOS App &middot; Open Source</span>
            <h3>TagTeam for macOS</h3>
            <p>
              A 100% local, zero-generative-AI macOS app &amp; CLI for sports photographers &mdash; scan jersey numbers, filter by team &amp; libero colors, sync across bursts, sort into per-player folders via safe APFS clones, and embed lossless IPTC/EXIF tags.
            </p>
            <div class="side-card-actions">
              <a class="btn btn-secondary" href="./tagteam/">Explore TagTeam</a>
              <a class="btn btn-secondary" href="https://github.com/rigualj/TagTeam" target="_blank" rel="noopener noreferrer">GitHub Source</a>
            </div>
          </div>
        </div>
      </section>

      <section class="section-block" id="framefit-preview">
        <div class="app-preview-frame">
          <img src="assets/framefit-preview.jpg" alt="Chippewa Valley Air Show Blue Angels 3-slide carousel shot on Sony E 70-350mm G OSS in FrameFit" loading="lazy">
          <div class="app-preview-cap">Recent highlight: Chippewa Valley Air Show Blue Angels shot on Sony a6700 + E 70-350mm G OSS, framed in <a class="inline-link" href="./framefit/" style="color:#38bdf8;">FrameFit</a>.</div>
        </div>
      </section>
    </section>"""

    person_ld = {
        "@context": "https://schema.org",
        "@type": "Person",
        "name": "Jon Rigual",
        "alternateName": "The Photeau Guy",
        "url": f"{site_url}/" if site_url else "https://thephoteauguy.com/",
        "description": site.get("subtitle") or "Local Chippewa Valley photographer shooting sports, automotive, and nature around Eau Claire, WI.",
        "email": info_email,
        "homeLocation": {
            "@type": "Place",
            "name": "Eau Claire & Chippewa Falls, WI",
        },
        "sameAs": [u for u in [ig_url, personal_url, "https://github.com/rigualj"] if u],
    }
    extra_head = f'  <script type="application/ld+json">\n{safe_json_script(person_ld)}\n  </script>'

    return render_shell(
        title="The Photeau Guy — Eau Claire & Chippewa Valley Photographer",
        description="Just a dad photographing local sports, enthusiast cars, and Wisconsin nature around Eau Claire & Chippewa Falls — plus Sony E-Mount lens rentals, FrameFit, and TagTeam for macOS.",
        asset_prefix="",
        home_href="./",
        site=site,
        body_html=body_html,
        active_nav="home",
        og_url=f"{site_url}/" if site_url else "",
        og_image=f"{site_url}/assets/framefit-preview.jpg" if site_url else "",
        extra_head=extra_head,
    )


def render_rentals_page(site: dict, entries: list[dict]) -> str:
    rentals_email = (site.get("rentals_email") or "rentals@thephoteauguy.com").strip()
    ig_url = safe_url(site.get("instagram_url") or "")
    rental_mailto = f"mailto:{rentals_email}?subject={quote('Sony E-Mount Lens Rental Inquiry')}"
    site_url = (site.get("site_url") or "").rstrip("/")

    if entries:
        categories: list[str] = []
        cat_counts: dict[str, int] = {}
        cards: list[str] = []
        for entry in entries:
            g = entry["gear"]
            slug = entry["slug"]
            photos = entry["photos"]
            full_name = f"{(g.get('brand') or '').strip()} {(g.get('name') or slug).strip()}".strip()
            cat = (g.get("category") or "Lens").strip()
            if cat not in cat_counts:
                categories.append(cat)
                cat_counts[cat] = 0
            cat_counts[cat] += 1

            weekend = format_rate(g.get("weekend_rate"))
            weekly = format_rate(g.get("weekly_rate"))
            rate_disp = f"{weekend} / wknd" if weekend else (f"{weekly} / wk" if weekly else "Inquire")
            sub_line = (g.get("subtitle") or " • ".join(b for b in [g.get("focal_length"), g.get("max_aperture"), g.get("mount")] if b)).strip()
            meta_bits = [f"1 Week: {weekly}" if weekly else "", g.get("mount") or ""]
            meta_line = " • ".join(b for b in meta_bits if b)

            if photos:
                media_html = (
                    f'<img src="../gear/{e(slug)}/{e(photos[0]["full"])}" alt="{e(full_name)}" loading="eager">'
                    f'<span class="cat-pill-overlay">{e(cat)}</span>'
                )
            else:
                media_html = '<div class="card-placeholder"><span>Lens photo coming soon</span></div>'

            cards.append(
                f"""      <a class="gear-card" href="../gear/{e(slug)}/" data-gear-cat="{e(cat)}">
        <div class="card-media">
          {media_html}
          {status_badge(g.get("status") or "Available")}
        </div>
        <div class="card-body">
          <div class="card-top">
            <h2 class="card-title">{e(full_name)}</h2>
            <span class="card-price">{e(rate_disp)}</span>
          </div>
          <p class="card-sub">{e(sub_line)}</p>
          <p class="card-meta">{e(meta_line)}</p>
        </div>
      </a>"""
            )

        filter_html = ""
        if len(categories) > 1:
            pills = [f'<button type="button" class="filter-pill is-active" data-gear-filter="all">All ({len(entries)})</button>']
            for cat in categories:
                pills.append(f'<button type="button" class="filter-pill" data-gear-filter="{e(cat)}">{e(cat)} ({cat_counts[cat]})</button>')
            filter_html = f'<div class="filter-bar">{"".join(pills)}</div>'

        catalog_html = f"""      <section class="section-block" id="inventory">
        <h2 class="section-title">Available Sony E-Mount Lenses</h2>
        {filter_html}
        <div class="gear-grid">
{chr(10).join(cards)}
        </div>
      </section>"""
    else:
        catalog_html = f"""      <section class="section-block" id="inventory">
        <div class="card launch-box">
          <div>
            <h2>Sony E-Mount Lens Inventory Coming Online</h2>
            <p>Full-frame and APS-C Sony E-Mount lenses are being cataloged with weekend and weekly rates. Send your dates and what focal length you need.</p>
          </div>
          <a class="btn btn-primary" href="{e(rental_mailto)}">Inquire About Lenses</a>
        </div>
      </section>"""

    body_html = f"""    <section class="container page-section">
      <div class="hero">
        <span class="mount-pill">Sony E-Mount &middot; Eau Claire &amp; Chippewa Falls, WI</span>
        <h1>Local Sony E-Mount Lens Rentals</h1>
        <p class="hero-sub">Well-kept personal Sony E-Mount glass available for local Weekend (Fri&ndash;Mon) and 1-Week pickup in Eau Claire and Chippewa Falls &mdash; skip shipping delays and try pro lenses on your own shoots.</p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="{e(rental_mailto)}">Check Lens Availability</a>
          <a class="btn btn-secondary" href="../">Back to Portfolio</a>
        </div>
      </div>

{catalog_html}

      <section class="section-block" id="how-it-works">
        <h2 class="section-title">How Local Rental Works</h2>
        <div class="steps-grid">
          <div class="card step-card">
            <span class="step-num">01</span>
            <h3>Send your dates</h3>
            <p>Email <a class="inline-link" href="{e(rental_mailto)}">{e(rentals_email)}</a> with the lens you need and your pickup/return dates.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">02</span>
            <h3>Confirm rate &amp; pickup</h3>
            <p>We confirm availability, total rental rate, and a local public pickup window in Eau Claire or Chippewa Falls.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">03</span>
            <h3>Quick handoff</h3>
            <p>Inspect the glass together, show a valid photo ID, sign a simple 1-page rental agreement, and complete the third-party payment &amp; security hold.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">04</span>
            <h3>Shoot &amp; return</h3>
            <p>Capture your project with Sony E-Mount glass and return it at the agreed time. Your security hold is released upon return inspection.</p>
          </div>
        </div>
      </section>

      <section class="section-block" id="policies">
        <div class="card dark-card">
          <h2>Straightforward Local Rental Policies</h2>
          <p>
            All rentals are local pickup in Eau Claire / Chippewa Falls, WI (no shipping), offered in <strong>Weekend (Fri&ndash;Mon)</strong> and <strong>1-Week (7-day)</strong> windows. Rental payment and refundable security funds are held securely through a third-party service prior to pickup, alongside a valid government-issued photo ID check and a 1-page rental agreement. Lenses are inspected together at pickup and return so there are never any surprises. Questions? Email <a class="inline-link" href="{e(rental_mailto)}">{e(rentals_email)}</a>.
          </p>
        </div>
      </section>
    </section>"""

    biz_ld = {
        "@context": "https://schema.org",
        "@type": "LocalBusiness",
        "name": "The Photeau Guy — Sony E-Mount Lens Rentals",
        "url": f"{site_url}/rentals/" if site_url else "https://thephoteauguy.com/rentals/",
        "description": "Local Sony E-Mount camera lens rentals in Eau Claire and Chippewa Falls, WI.",
        "email": rentals_email,
        "areaServed": ["Eau Claire, WI", "Chippewa Falls, WI", "Chippewa Valley"],
        "address": {
            "@type": "PostalAddress",
            "addressLocality": "Chippewa Falls",
            "addressRegion": "WI",
            "addressCountry": "US",
        },
        "sameAs": [ig_url] if ig_url else [],
    }
    rental_og_img = f"{site_url}/gear/{entries[0]['slug']}/{entries[0]['photos'][0]['full']}" if (site_url and entries and entries[0]["photos"]) else ""
    extra_head = f'  <script type="application/ld+json">\n{safe_json_script(biz_ld)}\n  </script>'

    return render_shell(
        title="Sony E-Mount Lens Rentals — Eau Claire & Chippewa Falls, WI | The Photeau Guy",
        description="Rent Sony E-Mount lenses locally in Eau Claire & Chippewa Falls, WI (FE 70-200mm GM II, E 70-350mm G, FE 85mm f/1.8, E 11mm f/1.8). Weekend and 1-week pickup.",
        asset_prefix="../",
        home_href="../",
        site=site,
        body_html=body_html,
        active_nav="rentals",
        og_url=f"{site_url}/rentals/" if site_url else "",
        og_image=rental_og_img,
        extra_head=extra_head,
    )


def render_gear_page(site: dict, slug: str, g: dict, photos: list[dict]) -> str:
    rentals_email = (site.get("rentals_email") or "rentals@thephoteauguy.com").strip()
    location = (site.get("location") or "Eau Claire & Chippewa Falls, WI").strip()
    site_url = (site.get("site_url") or "").rstrip("/")
    full_name = f"{(g.get('brand') or '').strip()} {(g.get('name') or slug).strip()}".strip()
    booking_url = safe_url(g.get("booking_url") or "")
    mailto = f"mailto:{rentals_email}?subject={quote(f'Lens Rental Inquiry: {full_name}')}"

    weekend = format_rate(g.get("weekend_rate"))
    weekly = format_rate(g.get("weekly_rate"))
    price_val = f"{weekend} / wknd" if weekend else (f"{weekly} / wk" if weekly else "Inquire")
    price_note = f"1 Week (7 days): {weekly}" if (weekend and weekly) else "Weekend & 1-week local rentals"

    cta_primary = (
        f'<a class="btn btn-primary btn-block" href="{e(booking_url)}" target="_blank" rel="noopener noreferrer">Reserve Online</a>'
        if booking_url
        else f'<a class="btn btn-primary btn-block" href="{e(mailto)}">Request Availability</a>'
    )
    cta_header = (
        f'<a class="btn btn-primary" href="{e(booking_url)}" target="_blank" rel="noopener noreferrer">Reserve Online</a>'
        if booking_url
        else f'<a class="btn btn-primary" href="{e(mailto)}">Request Availability</a>'
    )
    cta_secondary = (
        f'<a class="btn btn-secondary btn-block" href="{e(mailto)}">Email {e(rentals_email)}</a>'
        if booking_url
        else ""
    )

    if photos:
        hero = photos[0]
        hero_html = f"""    <section class="gallery-hero-wrap container">
      <div class="gallery-hero">
        <button type="button" class="hero-main" data-lightbox-index="0" aria-label="View full lens photo">
          <img src="{e(hero["full"])}" alt="{e(hero["caption"] or full_name)}">
          <span class="view-all-pill">View full photo{'s (' + str(len(photos)) + ')' if len(photos) > 1 else ''}</span>
        </button>
      </div>
    </section>"""
    else:
        hero_html = ""

    key_facts = [
        ("Mount / Format", g.get("mount")),
        ("Focal Length", g.get("focal_length")),
        ("Max Aperture", g.get("max_aperture")),
        ("Stabilization", g.get("stabilization")),
        ("Category", g.get("category")),
    ]
    fact_items = "".join(
        f'<div class="fact"><span class="fact-label">{e(k)}</span><span class="fact-val">{e(v)}</span></div>'
        for k, v in key_facts
        if str(v or "").strip()
    )
    facts_html = f'<div class="facts-strip">{fact_items}</div>' if fact_items else ""

    perf_tiles: list[tuple[str, str, str]] = []
    if weekend:
        perf_tiles.append(("Weekend Rate", weekend, "Friday – Monday"))
    if weekly:
        perf_tiles.append(("1-Week Rate", weekly, "7 consecutive days"))
    if g.get("weight"):
        perf_tiles.append(("Weight", str(g["weight"]).split("(")[0].strip(), str(g["weight"])))
    if g.get("filter_thread"):
        perf_tiles.append(("Filter Thread", str(g["filter_thread"]), "Front screw-in"))
    if g.get("min_focus"):
        perf_tiles.append(("Min Focus", str(g["min_focus"]).split("(")[0].strip(), "Minimum distance"))
    if g.get("model_code"):
        perf_tiles.append(("Sony Model", str(g["model_code"]), "Official model code"))

    tiles_html = "".join(
        f'<div class="perf-tile"><span class="perf-label">{e(lbl)}</span><span class="perf-val">{e(val)}</span><span class="perf-note">{e(note)}</span></div>'
        for lbl, val, note in perf_tiles
    )
    perf_card_html = f"""      <section class="card dark-card">
        <h2>Rates &amp; Key Specs</h2>
        <div class="perf-grid">{tiles_html}</div>
        <p style="margin-top:16px;">Local pickup in {e(location)}. Rental payment and refundable security hold are handled through a third-party service prior to pickup.</p>
      </section>"""

    overview = [str(p).strip() for p in (g.get("overview") or []) if str(p).strip()]
    overview_html = (
        '<section class="card section-card"><h2>Overview</h2>'
        + "".join(f"<p>{e(p)}</p>" for p in overview)
        + "</section>"
        if overview
        else ""
    )

    highlights = [str(x).strip() for x in (g.get("highlights") or []) if str(x).strip()]
    included = [str(x).strip() for x in (g.get("included") or []) if str(x).strip()]
    cols: list[str] = []
    if highlights:
        cols.append(
            '<div class="card section-card"><h2>Why Rent This Lens</h2><ul class="bullet-list">'
            + "".join(f"<li>{e(x)}</li>" for x in highlights)
            + "</ul></div>"
        )
    if included:
        cols.append(
            '<div class="card section-card"><h2>Included in the Bag</h2><ul class="bullet-list">'
            + "".join(f"<li>{e(x)}</li>" for x in included)
            + "</ul></div>"
        )
    lists_html = f'<div class="two-col">{"".join(cols)}</div>' if cols else ""

    specs = [
        ("Brand", g.get("brand")),
        ("Model Code", g.get("model_code")),
        ("Sensor Compatibility", g.get("sensor_note") or g.get("mount")),
        ("Category", g.get("category")),
        ("Focal Length", g.get("focal_length")),
        ("Max Aperture", g.get("max_aperture")),
        ("Stabilization", g.get("stabilization")),
        ("Filter Thread", g.get("filter_thread")),
        ("Min Focus Distance", g.get("min_focus")),
        ("Weight", g.get("weight")),
    ]
    spec_rows = [(k, str(v).strip()) for k, v in specs if str(v or "").strip()]
    specs_html = (
        '<section class="card section-card"><h2>Full Optical Specs</h2><dl class="specs-grid">'
        + "".join(f'<div class="spec-row"><dt>{e(k)}</dt><dd>{e(v)}</dd></div>' for k, v in spec_rows)
        + "</dl></section>"
        if spec_rows
        else ""
    )

    best_for = [str(x).strip() for x in (g.get("best_for") or []) if str(x).strip()]
    tags_html = (
        '<section class="card section-card"><h2>Best For</h2><div class="tag-row">'
        + "".join(f'<span class="tag-pill">{e(x)}</span>' for x in best_for)
        + "</div></section>"
        if best_for
        else ""
    )

    gallery_html = ""
    if len(photos) > 1:
        thumbs = "".join(
            f'<button type="button" class="gallery-item" data-lightbox-index="{i}" aria-label="View photo {i + 1}">'
            f'<img src="{e(ph["thumb"])}" alt="{e(ph["caption"] or full_name)}" loading="lazy"></button>'
            for i, ph in enumerate(photos)
        )
        gallery_html = f'<section class="card section-card"><h2>All Photos ({len(photos)})</h2><div class="photo-grid">{thumbs}</div></section>'

    body_html = f"""    <div class="container breadcrumb-row">
      <a class="back-link" href="../../rentals/">&larr; All Sony E-Mount lenses</a>
      <button type="button" class="btn-ghost" data-copy-link>Copy link</button>
    </div>

    <section class="container title-bar">
      <div>
        <div class="title-badges">
          {status_badge(g.get("status") or "Available")}
          <span class="loc-pill">{e(location)}</span>
        </div>
        <h1>{e(full_name)}</h1>
        {f'<p class="title-sub">{e(g.get("subtitle"))}</p>' if g.get("subtitle") else ''}
      </div>
      <div class="title-right">
        <div class="price-box">
          <div class="price-val">{e(price_val)}</div>
          <div class="price-note">{e(price_note)}</div>
        </div>
        {cta_header}
      </div>
    </section>

{hero_html}

    <div class="container">
      {facts_html}
      <div class="detail-layout">
        <div class="detail-main">
          {overview_html}
          {perf_card_html}
          {lists_html}
          {specs_html}
          {tags_html}
          {gallery_html}
        </div>
        <aside>
          <div class="card aside-card">
            <div class="price-val">{e(price_val)}</div>
            <div class="price-note">{e(price_note)}</div>
            <p style="margin:6px 0 0;font-weight:600;font-size:0.95rem;">{e(full_name)}</p>
            <p class="muted" style="margin:0 0 6px;font-size:0.84rem;">{e(location)}</p>
            {cta_primary}
            {cta_secondary}
            <button type="button" class="btn btn-secondary btn-block" data-copy-link>Copy lens link</button>
            <p class="muted" style="margin:4px 0 0;font-size:0.81rem;line-height:1.45;">Email {e(rentals_email)} with your desired Weekend (Fri–Mon) or 1-Week dates. Valid photo ID, 1-page rental agreement, and third-party payment/hold required before pickup.</p>
          </div>
        </aside>
      </div>
    </div>

    <div class="mobile-bar">
      <div class="mobile-bar-price">
        <strong>{e(price_val)}</strong>
        <span>{e(price_note)}</span>
      </div>
      {cta_header}
    </div>"""

    gallery_json = json.dumps(
        [{"src": p["full"], "caption": p["caption"], "alt": p["caption"] or full_name} for p in photos],
        ensure_ascii=False,
    ).replace("<", "\\u003c")
    lightbox_html = f"""  <script type="application/json" id="gallery-data">{gallery_json}</script>
  <div class="lightbox" id="lightbox" hidden aria-modal="true" role="dialog" aria-label="Photo viewer">
    <button type="button" class="lb-close" id="lb-close" aria-label="Close">&times;</button>
    <button type="button" class="lb-nav lb-prev" id="lb-prev" aria-label="Previous photo">&#8249;</button>
    <figure class="lb-stage">
      <img id="lb-img" src="" alt="">
      <figcaption class="lb-caption-bar"><span id="lb-counter"></span><span id="lb-caption"></span></figcaption>
    </figure>
    <button type="button" class="lb-nav lb-next" id="lb-next" aria-label="Next photo">&#8250;</button>
  </div>"""

    og_image = f"{site_url}/gear/{slug}/{photos[0]['full']}" if (site_url and photos) else ""
    page_url = f"{site_url}/gear/{slug}/" if site_url else ""
    prod_ld: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": f"{full_name} (Local Lens Rental)",
        "brand": {"@type": "Brand", "name": (g.get("brand") or "Sony").strip()},
        "description": (g.get("overview") or [f"Rent the {full_name} in Eau Claire & Chippewa Falls, WI."])[0],
        "url": page_url,
    }
    if g.get("model_code"):
        prod_ld["mpn"] = str(g["model_code"]).strip()
    if og_image:
        prod_ld["image"] = [f"{site_url}/gear/{slug}/{p['full']}" for p in photos]
    if g.get("weekend_rate"):
        prod_ld["offers"] = {
            "@type": "Offer",
            "price": g["weekend_rate"],
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
            "url": page_url,
        }
    gear_head = f'  <script type="application/ld+json">\n{safe_json_script(prod_ld)}\n  </script>'

    return render_shell(
        title=f"Rent {full_name} — Eau Claire & Chippewa Falls, WI | The Photeau Guy",
        description=f"Rent the {full_name} ({g.get('category') or 'Sony E-Mount'}) in Eau Claire & Chippewa Falls, WI. Weekend ({weekend}) and 1-week ({weekly}) local pickup.",
        asset_prefix="../../",
        home_href="../../",
        site=site,
        body_html=body_html,
        active_nav="rentals",
        og_url=page_url,
        og_image=og_image,
        extra_head=gear_head,
        extra_body_end=lightbox_html,
    )


def render_photography_page(site: dict) -> str:
    info_email = (site.get("info_email") or "info@thephoteauguy.com").strip()
    ig_url = safe_url(site.get("instagram_url") or "")
    ig_handle = (site.get("instagram_handle") or "@the_photeau_guy").strip()
    site_url = (site.get("site_url") or "").rstrip("/")
    photo_mailto = f"mailto:{info_email}?subject={quote('Photography Booking Inquiry')}"
    ig_hero_btn = (
        f'<a class="btn btn-secondary" href="{e(ig_url)}" target="_blank" rel="noopener noreferrer">{IG_ICON_SVG}<span>View Recent Work ({e(ig_handle)})</span></a>'
        if ig_url
        else ""
    )

    body_html = f"""    <section class="container page-section">
      <div class="hero">
        <span class="mount-pill">Chippewa Valley Photography &middot; Eau Claire &amp; Chippewa Falls</span>
        <h1>Clean, detail-focused photography without the studio stiffness.</h1>
        <p class="hero-sub">
          On-location photography across Eau Claire, Chippewa Falls, and the surrounding Chippewa Valley — shot on full-frame Sony glass and delivered in high-resolution, ready-to-share galleries.
        </p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="{e(photo_mailto)}">Book a Shoot</a>
          {ig_hero_btn}
        </div>
      </div>

      <section class="section-block">
        <h2 class="section-title">What We Shoot</h2>
        <div class="three-grid">
          <div class="card service-card">
            <h3>Portraits &amp; Milestones</h3>
            <p>Couples, seniors, family sessions, and personal branding shoots using natural light and local Chippewa Valley locations.</p>
          </div>
          <div class="card service-card">
            <h3>Automotive &amp; Rolling Shots</h3>
            <p>Exterior, interior, detail, and golden-hour features for enthusiasts, builds, and private-party vehicle showcases.</p>
          </div>
          <div class="card service-card">
            <h3>Events &amp; Local Business</h3>
            <p>Crisp coverage for local shops, events, product shots, and social/web assets tailored for Chippewa Valley businesses.</p>
          </div>
        </div>
      </section>

      <section class="section-block">
        <div class="card dark-card">
          <h2>Simple Booking &amp; Delivery</h2>
          <p>
            Local travel within ~20 miles of Chippewa Falls / Eau Claire is included (further locations quoted per shoot). Every session includes color-graded, high-resolution digital downloads with clear turnaround expectations upfront.
          </p>
        </div>
      </section>

      <section class="cta-box card section-card">
        <div>
          <h2>Have a shoot in mind?</h2>
          <p class="muted">Send your preferred dates, location idea, and what you're looking to capture.</p>
        </div>
        <a class="btn btn-primary" href="{e(photo_mailto)}">Email {e(info_email)}</a>
      </section>
    </section>"""

    return render_shell(
        title="Photography — The Photeau Guy",
        description="On-location portraits, automotive, event, and local business photography in Eau Claire and Chippewa Falls, WI.",
        asset_prefix="../",
        home_href="../",
        site=site,
        body_html=body_html,
        active_nav="photography",
        og_url=f"{site_url}/photography/" if site_url else "",
    )


def render_framefit_page(site: dict) -> str:
    site_url = (site.get("site_url") or "").rstrip("/")
    dmg_url = "https://github.com/rigualj/FrameFit/releases/download/v1.4.0/FrameFit-v1.4.0-macOS.dmg"
    releases_url = "https://github.com/rigualj/FrameFit/releases/latest"
    repo_url = "https://github.com/rigualj/FrameFit"
    issues_url = "https://github.com/rigualj/FrameFit/issues"

    body_html = f"""    <section class="container page-section">
      <div class="hero">
        <span class="mount-pill">Free &amp; Open-Source &middot; macOS 14+ Universal (Apple Silicon &amp; Intel)</span>
        <h1>FrameFit for macOS</h1>
        <p class="hero-sub">
          A native macOS app and CLI built for photographers who want crisp, color-accurate batch resizing, EXIF gallery frames, seamless carousel splits, composition grid overlays, and one-click AirDrop to iPhone &mdash; with zero subscriptions or cloud uploads.
        </p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="{e(dmg_url)}">Download FrameFit v1.4.0 (.dmg)</a>
          <a class="btn btn-secondary" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">View Source &amp; Contribute on GitHub</a>
          <a class="btn btn-secondary" href="{e(releases_url)}" target="_blank" rel="noopener noreferrer">All Releases</a>
        </div>
      </div>

      <section class="section-block" style="margin-top:24px;">
        <div class="app-preview-frame">
          <img src="../assets/framefit-preview.jpg" alt="FrameFit macOS app preview showing a 3-slide seamless carousel split with Blurred EXIF Frame">
          <div class="app-preview-cap">FrameFit showing a 3-slide seamless carousel split with Blurred EXIF Frame &mdash; Chippewa Valley Air Show shot on the Sony E 70-350mm G OSS.</div>
        </div>
      </section>

      <section class="section-block">
        <div class="card dark-card">
          <h2>Built for Photographers</h2>
          <div class="perf-grid">
            <div class="perf-tile">
              <span class="perf-label">Resampling Engine</span>
              <span class="perf-val">Lanczos5</span>
              <span class="perf-note">32-bit linear-light ColorSync, zero halos</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">EXIF &amp; Borders</span>
              <span class="perf-val">Gallery Mats</span>
              <span class="perf-note">Blurred backdrop or solid archival frames</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Wide &amp; Pano</span>
              <span class="perf-val">2 &amp; 3-Slide Split</span>
              <span class="perf-note">Seamless carousels + drag-to-reframe</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Composition</span>
              <span class="perf-val">Grid Overlays</span>
              <span class="perf-note">3&times;3, Golden Ratio, 2&times;2, 4&times;4 &amp; viewfinder</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Workflow</span>
              <span class="perf-val">Photos + AirDrop</span>
              <span class="perf-note">Apple Photos round-trip &amp; iPhone AirDrop</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Presets + CLI</span>
              <span class="perf-val">IG / TikTok / Reddit</span>
              <span class="perf-note">Native macOS app + <code style="color:#e4e4e7;">framefit</code> CLI</span>
            </div>
          </div>
          <p style="margin-top:16px;">
            Runs 100% locally on Apple <code style="color:#e4e4e7;">Accelerate / vImage</code>, <code style="color:#e4e4e7;">CoreGraphics</code>, and <code style="color:#e4e4e7;">ImageIO</code> with zero external dependencies, stripping GPS/camera EXIF by default while preserving Copyright &amp; Artist tags.
          </p>
        </div>
      </section>

      <section class="section-block" id="install">
        <h2 class="section-title">Quick Install (macOS 14+)</h2>
        <div class="three-grid">
          <div class="card step-card">
            <span class="step-num">01</span>
            <h3>Download &amp; mount</h3>
            <p>Download <a class="inline-link" href="{e(dmg_url)}">FrameFit-v1.4.0-macOS.dmg</a> (2.9 MB Universal), double-click to open, and drag <strong>FrameFit.app</strong> into <strong>Applications</strong>.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">02</span>
            <h3>First-launch Gatekeeper</h3>
            <p>Because this open-source build isn't notarized with a paid Apple Developer ID, click <strong>Open Anyway</strong> in <em>System Settings &rarr; Privacy &amp; Security</em>, or run <span class="code-inline">xattr -cr /Applications/FrameFit.app</span> once in Terminal.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">03</span>
            <h3>Optional CLI</h3>
            <p>Copy the included <span class="code-inline">framefit</span> binary from the DMG into <span class="code-inline">/opt/homebrew/bin/framefit</span> (Apple Silicon) or <span class="code-inline">/usr/local/bin/framefit</span> (Intel) for batch Terminal workflows.</p>
          </div>
        </div>
      </section>

      <section class="cta-box card section-card">
        <div>
          <h2>Open Source &amp; Contributions Welcome</h2>
          <p class="muted">Have a feature idea, preset request, or bug fix? Star the repo, open an issue, or submit a pull request on GitHub.</p>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:10px;">
          <a class="btn btn-primary" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">Contribute on GitHub</a>
          <a class="btn btn-secondary" href="{e(issues_url)}" target="_blank" rel="noopener noreferrer">Report Issue / Feature Idea</a>
        </div>
      </section>
    </section>"""

    app_ld = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "FrameFit",
        "operatingSystem": "macOS 14+",
        "applicationCategory": "PhotographyApplication",
        "softwareVersion": "1.4.0",
        "url": f"{site_url}/framefit/" if site_url else "https://thephoteauguy.com/framefit/",
        "downloadUrl": dmg_url,
        "codeRepository": repo_url,
        "offers": {
            "@type": "Offer",
            "price": "0",
            "priceCurrency": "USD",
        },
    }
    app_head = f'  <script type="application/ld+json">\n{safe_json_script(app_ld)}\n  </script>'

    return render_shell(
        title="FrameFit for macOS — Free Photographer Image Resizer & Framing App | The Photeau Guy",
        description="Free open-source native macOS image resizer and border framing app for photographers (Instagram, TikTok, Reddit). Download DMG or contribute on GitHub.",
        asset_prefix="../",
        home_href="../",
        site=site,
        body_html=body_html,
        active_nav="framefit",
        og_url=f"{site_url}/framefit/" if site_url else "",
        og_image=f"{site_url}/assets/framefit-preview.jpg" if site_url else "",
        extra_head=app_head,
    )


def render_tagteam_page(site: dict) -> str:
    site_url = (site.get("site_url") or "").rstrip("/")
    dmg_url = "https://github.com/rigualj/TagTeam/releases/download/v1.0.0/TagTeam-v1.0.0-macOS.dmg"
    releases_url = "https://github.com/rigualj/TagTeam/releases/latest"
    repo_url = "https://github.com/rigualj/TagTeam"
    issues_url = "https://github.com/rigualj/TagTeam/issues"

    body_html = f"""    <section class="container page-section">
      <div class="hero">
        <span class="mount-pill">Free &amp; Open-Source &middot; macOS 14+ Universal (Apple Silicon &amp; Intel)</span>
        <h1>TagTeam for macOS</h1>
        <p class="hero-sub">
          A 100% local, zero-generative-AI macOS app and CLI built for sports photographers &mdash; scan player jersey numbers, filter out opposing teams by jersey &amp; libero colors, sync detections across rapid burst captures, sort into per-player folders with safe APFS clones, and embed lossless IPTC/EXIF keywords.
        </p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="{e(dmg_url)}">Download TagTeam v1.0.0 (.dmg)</a>
          <a class="btn btn-secondary" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">View Source &amp; Contribute on GitHub</a>
          <a class="btn btn-secondary" href="{e(releases_url)}" target="_blank" rel="noopener noreferrer">All Releases</a>
        </div>
      </div>

      <section class="section-block" style="margin-top:24px;">
        <div class="app-preview-frame">
          <img src="../assets/tagteam-preview.jpg" alt="TagTeam macOS app preview detecting jersey number 9 during a volleyball match with team jersey color filtering and burst sync">
          <div class="app-preview-cap">TagTeam analyzing a volleyball set locally &mdash; detecting #9 with multi-color team/libero filtering, live burst sync, and instant APFS clone sorting in 0.15s.</div>
        </div>
      </section>

      <section class="section-block">
        <div class="card dark-card">
          <h2>Built for Sports Photographers</h2>
          <div class="perf-grid">
            <div class="perf-tile">
              <span class="perf-label">Local Vision Engine</span>
              <span class="perf-val">~0.35s / Photo</span>
              <span class="perf-note">Apple Vision body-pose &amp; OCR, zero cloud or GenAI</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Multi-Day Tournaments</span>
              <span class="perf-val">Up to 6 Jerseys</span>
              <span class="perf-note">CIE L*a*b* team &amp; libero color filter, zero re-scan</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Burst Captures</span>
              <span class="perf-val">Live Burst Sync</span>
              <span class="perf-note">Bridges overlapping players across rapid burst frames</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Safe Folder Sort</span>
              <span class="perf-val">APFS Clones</span>
              <span class="perf-note">Originals untouched; zero extra disk space on multi-player shots</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Lossless Metadata</span>
              <span class="perf-val">IPTC / EXIF</span>
              <span class="perf-note">Writes <code style="color:#e4e4e7;">jersey_XX</code> &amp; <code style="color:#e4e4e7;">#XX</code> tags without JPEG re-encode</span>
            </div>
            <div class="perf-tile">
              <span class="perf-label">Review + Automation</span>
              <span class="perf-val">Darkroom + CLI</span>
              <span class="perf-note">Keyboard culling, 1-second edits &amp; <code style="color:#e4e4e7;">tagteam</code> CLI</span>
            </div>
          </div>
          <p style="margin-top:16px;">
            Runs 100% locally on Apple <code style="color:#e4e4e7;">Vision</code>, <code style="color:#e4e4e7;">Accelerate</code>, <code style="color:#e4e4e7;">CoreGraphics</code>, <code style="color:#e4e4e7;">CoreText</code>, and <code style="color:#e4e4e7;">ImageIO</code> with zero external dependencies, zero cloud uploads, and optional <code style="color:#e4e4e7;">.xmp</code> sidecars for Lightroom, Photo Mechanic, and Apple Photos.
          </p>
        </div>
      </section>

      <section class="section-block" id="install">
        <h2 class="section-title">Quick Install (macOS 14+)</h2>
        <div class="three-grid">
          <div class="card step-card">
            <span class="step-num">01</span>
            <h3>Download &amp; mount</h3>
            <p>Download <a class="inline-link" href="{e(dmg_url)}">TagTeam-v1.0.0-macOS.dmg</a> (3.0 MB Universal), double-click to open, and drag <strong>TagTeam.app</strong> into <strong>Applications</strong>.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">02</span>
            <h3>First-launch Gatekeeper</h3>
            <p>Because this open-source build isn't notarized with a paid Apple Developer ID, click <strong>Open Anyway</strong> in <em>System Settings &rarr; Privacy &amp; Security</em>, or run <span class="code-inline">xattr -cr /Applications/TagTeam.app</span> once in Terminal.</p>
          </div>
          <div class="card step-card">
            <span class="step-num">03</span>
            <h3>Optional CLI</h3>
            <p>Copy the included <span class="code-inline">tagteam</span> binary from the DMG into <span class="code-inline">/opt/homebrew/bin/tagteam</span> (Apple Silicon) or <span class="code-inline">/usr/local/bin/tagteam</span> (Intel) for scripted Terminal sorting.</p>
          </div>
        </div>
      </section>

      <section class="cta-box card section-card">
        <div>
          <h2>Open Source &amp; Contributions Welcome</h2>
          <p class="muted">Shooting volleyball, basketball, football, or soccer and have a feature idea or edge case? Star the repo, open an issue, or submit a pull request on GitHub.</p>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:10px;">
          <a class="btn btn-primary" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">Contribute on GitHub</a>
          <a class="btn btn-secondary" href="{e(issues_url)}" target="_blank" rel="noopener noreferrer">Report Issue / Feature Idea</a>
        </div>
      </section>
    </section>"""

    app_ld = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "TagTeam",
        "operatingSystem": "macOS 14+",
        "applicationCategory": "PhotographyApplication",
        "softwareVersion": "1.0.0",
        "url": f"{site_url}/tagteam/" if site_url else "https://thephoteauguy.com/tagteam/",
        "downloadUrl": dmg_url,
        "codeRepository": repo_url,
        "offers": {
            "@type": "Offer",
            "price": "0",
            "priceCurrency": "USD",
        },
    }
    app_head = f'  <script type="application/ld+json">\n{safe_json_script(app_ld)}\n  </script>'

    return render_shell(
        title="TagTeam for macOS — Local Sports Jersey Number Sorter & IPTC Tagger | The Photeau Guy",
        description="Free, 100% local open-source macOS app & CLI for sports photographers: scan jersey numbers, filter by team colors, sync bursts, sort into per-player folders, and write lossless IPTC/EXIF tags.",
        asset_prefix="../",
        home_href="../",
        site=site,
        body_html=body_html,
        active_nav="tagteam",
        og_url=f"{site_url}/tagteam/" if site_url else "",
        og_image=f"{site_url}/assets/tagteam-preview.jpg" if site_url else "",
        extra_head=app_head,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Build The Photeau Guy static site into docs/.")
    parser.add_argument("--sync-photos", action="store_true")
    parser.add_argument("--force-photos", action="store_true")
    args = parser.parse_args()

    if not SITE_JSON.is_file():
        print(f"Error: missing {SITE_JSON}", file=sys.stderr)
        return 1

    site = json.loads(SITE_JSON.read_text(encoding="utf-8"))
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")

    custom_domain = (site.get("custom_domain") or "").strip()
    cname_path = DOCS_DIR / "CNAME"
    if custom_domain:
        cname_path.write_text(custom_domain, encoding="utf-8")
    elif cname_path.exists():
        cname_path.unlink()

    assets_out = DOCS_DIR / "assets"
    if ASSETS_SRC_DIR.is_dir():
        assets_out.mkdir(parents=True, exist_ok=True)
        for f in ASSETS_SRC_DIR.iterdir():
            if f.is_file() and not f.name.startswith("."):
                shutil.copy2(f, assets_out / f.name)

    entries: list[dict] = []
    if GEAR_JSON.is_file():
        for g in json.loads(GEAR_JSON.read_text(encoding="utf-8")):
            if not isinstance(g, dict) or g.get("published") is False:
                continue
            slug = (g.get("slug") or slugify_stem(g.get("name") or "lens")).strip()
            photos = process_photos(slug, g, sync_photos=args.sync_photos, force_photos=args.force_photos)
            entries.append({"slug": slug, "gear": g, "photos": photos})

    entries.sort(key=lambda x: (x["gear"].get("order", 999), (x["gear"].get("name") or x["slug"]).lower()))

    gear_out_root = DOCS_DIR / "gear"
    if entries:
        gear_out_root.mkdir(parents=True, exist_ok=True)
        active = {x["slug"] for x in entries}
        for existing in list(gear_out_root.iterdir()):
            if existing.is_dir() and existing.name not in active:
                shutil.rmtree(existing)
        for item in entries:
            out_dir = gear_out_root / item["slug"]
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "index.html").write_text(render_gear_page(site, item["slug"], item["gear"], item["photos"]), encoding="utf-8")
    elif gear_out_root.exists():
        shutil.rmtree(gear_out_root)

    photo_out = DOCS_DIR / "photography"
    if photo_out.exists():
        shutil.rmtree(photo_out)

    rentals_out = DOCS_DIR / "rentals"
    rentals_out.mkdir(parents=True, exist_ok=True)
    (rentals_out / "index.html").write_text(render_rentals_page(site, entries), encoding="utf-8")

    framefit_out = DOCS_DIR / "framefit"
    framefit_out.mkdir(parents=True, exist_ok=True)
    (framefit_out / "index.html").write_text(render_framefit_page(site), encoding="utf-8")

    tagteam_out = DOCS_DIR / "tagteam"
    tagteam_out.mkdir(parents=True, exist_ok=True)
    (tagteam_out / "index.html").write_text(render_tagteam_page(site), encoding="utf-8")

    (DOCS_DIR / "index.html").write_text(render_home(site, entries), encoding="utf-8")

    # SEO: robots.txt & sitemap.xml
    site_url = (site.get("site_url") or "https://thephoteauguy.com").rstrip("/")
    today = date.today().isoformat()
    (DOCS_DIR / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\n\nSitemap: {site_url}/sitemap.xml\n",
        encoding="utf-8",
    )
    sitemap_urls: list[tuple[str, str, str]] = [
        (f"{site_url}/", "1.0", "weekly"),
        (f"{site_url}/rentals/", "0.9", "weekly"),
        (f"{site_url}/framefit/", "0.8", "monthly"),
        (f"{site_url}/tagteam/", "0.8", "monthly"),
    ]
    for item in entries:
        sitemap_urls.append((f"{site_url}/gear/{item['slug']}/", "0.85", "weekly"))
    url_entries = "\n".join(
        f"  <url>\n    <loc>{e(loc)}</loc>\n    <lastmod>{today}</lastmod>\n    <changefreq>{freq}</changefreq>\n    <priority>{prio}</priority>\n  </url>"
        for loc, prio, freq in sitemap_urls
    )
    (DOCS_DIR / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{url_entries}\n"
        "</urlset>\n",
        encoding="utf-8",
    )
    print(f"[done] Built /, /rentals/ ({len(entries)} lenses), /framefit/, /tagteam/, robots.txt, and sitemap.xml into docs/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
