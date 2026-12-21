# The Photeau Guy (`thephoteauguy.com`)

Zero-dependency static website for local **Sony E-Mount lens rentals** and **photography services** in the Chippewa Valley (Eau Claire & Chippewa Falls, WI). Builds into `docs/` using relative links for GitHub Pages (and portable to Cloudflare Pages with zero changes).

## Project Layout

- `site.json` — Site title, domain (`thephoteauguy.com`), copy, emails (`rentals@thephoteauguy.com`, `info@thephoteauguy.com`), and optional Cloudflare Web Analytics token.
- `gear/gear.json` — Sony E-Mount lens & gear catalog (generates cards on `/` and individual `/gear/<slug>/` pages for all items with `"published": true`).
- `inbox/gear/<slug>/` — Raw source photos for each lens (gitignored — originals and EXIF/GPS metadata are never committed).
- `assets/` — Shared CSS, JS (category filter, lightbox, copy-link), and SVG camera-aperture favicon.
- `build.py` — Resizes photos via macOS `sips`, fixes EXIF orientation, strips all EXIF/GPS/XMP/IPTC/comment metadata, and builds `docs/`.
- `docs/` — Generated static site deployed by GitHub Pages to `https://thephoteauguy.com/`.

## Common Commands

```bash
# Rebuild site & process any new photos from inbox/
python3 build.py

# Remove processed photos deleted from inbox/
python3 build.py --sync-photos

# Preview locally
python3 -m http.server --directory docs 8000
```
