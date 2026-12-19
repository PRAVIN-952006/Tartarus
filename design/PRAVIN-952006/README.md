# Tartarus UI/UX Design Submission — `@PRAVIN-952006`

Complete responsive interface design and clickable forensic workbench prototype for **Tartarus** (`Issue: #6`), built directly on the merged `frontend/src/styles/tokens.css`, `buttons.css`, `Navbar.jsx`, and `Footer.jsx`.

## My Approach

I started of with understanding what I need to design..Then I inspected tartarus repos for gathering infos for design such that it must match according to the expectations…Also got a idea of why not to use the challenge of steganography (hiding inside image) which was interesting as a sample to provide in this design and also planned the transitions must me seamless and must give the feel of what we do on this...Finally chose the themes and tested everything in light and dark mode and every idea was gathered(4 top levels on nav, button variants, 1 click presets, wiki article, cheatsheets, interactive flag hunter and live hex search and 32 Real Bit Planes + 4-up LSB Compare + Invert Magnifier these 3 things where the unique features came to mind) and made according to what suits us...

## Concept: Forensic Casebook & CTF Command Desk

Rather than a generic SaaS dashboard, Tartarus is styled as a **Washi & Ink Forensic Dossier** built specifically for CTF players:
- **Exact repo alignment:** Uses the exact 10 CSS variables from `frontend/src/styles/tokens.css` (`--paper`, `--paper-raised`, `--ink`, `--ink-muted`, `--line`, `--crimson`, `--maroon`, `--blossom`, `--gold`, `--green`), exact button rules from `buttons.css` (including solid-colour disabled buttons), exact 4 top-level `NAV_LINKS` (`Upload`, `History`, `Wiki`, `Cheatsheet`), and the real footer tagline (*"Nothing stays hidden in the abyss."*).
- **Visual-only Japanese aesthetic:** Warm dotted washi paper, sumi ink borders, woodblock offset shadows, hanko crimson seal stamps, and a subtle Seigaiha wave divider — **zero visible Japanese characters** in UI copy.
- **Placeholder `LOGO` slots:** Clean dashed `LOGO` boxes across navbar, mobile header, landing, 404/429, and footer (sizes and clear-space rules documented in [`tokens.md`](./tokens.md#6-logo-usage-placeholder-slots)).
- **Consistent product specs:** `PNG · JPEG · BMP · GIF · WEBP` · `20 MB max` · `24h auto-delete TTL` · `"8 analyzers ready"` before upload (consistent across desktop and mobile).

## What Makes This Prototype Interactive & Useful for CTF Players

1. **Real Client-Side Image Analysis on Drop:** Drag and drop any real PNG/JPEG/BMP/GIF/WEBP onto the Evidence Tray in `app.html` — it computes a real `SHA-256` hash (`crypto.subtle`), scans for `TARTARUS{...}` ASCII strings, renders all **32 real `<canvas>` bit planes**, and opens the raw Hex dump of your actual file.
2. **3 Built-in CTF Challenge Presets:** Includes my merged repo sample (`samples/lsb/PRAVIN-952006.png` → `TARTARUS{lsb_pixels_hide_the_truth_26}`), a trailing-ZIP challenge, and an EXIF challenge.
3. **32 Real Bit-Plane Canvases + LSB Compare Mode:** Renders `Red, Green, Blue, Alpha × Bits 0–7` (non-flippable actual plane images), plus a 4-up **LSB Compare** mode (`R0/G0/B0/A0` side-by-side) and a **Forensic Magnifier Modal** with an **Invert** button (`Esc` to close).
4. **Live Hex & ASCII Search:** Search ASCII text or hex byte sequences (e.g., `TARTARUS`, `IHDR`, `50 4B`) to highlight matches live, jump straight to detected flags, and click any byte for Offset / Hex / Dec / Binary / ASCII readout.
5. **Live Cheatsheet Filename Substitution:** Type your challenge filename once at the top of the Cheatsheet and every CLI command updates automatically with 1-click Copy.

## Files & Exports

- **View-only Figma link (opens without login):** `https://www.figma.com/design/XjPCFjVhDIjYKlGuVaczMq/Untitled?node-id=0-1&t=yip27nb6vm1ViRc5-1`
- [`app.html`](./app.html) — Full clickable prototype (zero dependencies, works offline at `1440px` desktop and `390px` mobile, Light & Dark modes).
- [`components.html`](./components.html) — Complete component sheet (tokens, `buttons.css` variants, logo slot scale, all 5 tool-card states, hanko stamps, masked passphrase + error input, tabs, toast, spinner, skeleton, modal, and empty state).
- [`tokens.md`](./tokens.md) — Exact 1:1 `tokens.css` mapping, Python-verified WCAG 2.1 contrast table (15/15 pairs AA/AAA in both modes), typography, spacing, motion, and Logo Usage guide.
- [`exports/`](./exports/) — Clean desktop (`1440×900`), mobile (`390×844`), dark mode, and component PNGs captured with `?controls=0`.

## Re-generating PNG Exports Locally

No `package.json` or `node_modules` are committed here. Use local headless Chrome:

```sh
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --headless=new --disable-gpu --window-size=1440,900 \
  --screenshot=exports/01-landing-desktop.png \
  "file://$(pwd)/app.html?controls=0#landing"
```

Add `&dark=1` for Dark Mode or `&tab=planes` / `&tab=hex` for Results sub-views.
