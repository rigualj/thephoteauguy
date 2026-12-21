# Repository Guide for AI Agents

## Quick Architecture
- Static site generator: `python3 build.py` (Python 3 stdlib + macOS `sips`; zero npm/pip dependencies).
- Output directory: `docs/` (served by GitHub Pages at `https://thephoteauguy.com/`). Always use **relative paths** inside `docs/`.
- Never commit raw photos (`inbox/` is gitignored) or unstripped JPEGs.

## Non-Negotiable Rules
1. **Always rebuild after edits:** Run `python3 build.py` and verify all generated HTML parses cleanly before committing.
2. **Photo privacy:** All processed JPEGs in `docs/` must have EXIF/GPS/XMP/IPTC/COM stripped.
3. **No fake inventory:** Never publish placeholder lenses or unverified pricing on live pages; keep template entries `"published": false`.
4. **Email routing:**
   - `rentals@thephoteauguy.com` — Sony E-Mount lens rental inquiries & availability checks.
   - `info@thephoteauguy.com` — Photography bookings and all other inquiries.
5. **Public repo hygiene:** Never commit personal home addresses, renter IDs, private client records, or credentials.
