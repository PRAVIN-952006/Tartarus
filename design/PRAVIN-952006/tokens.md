# Tartarus Design Tokens — `design/PRAVIN-952006`

This system uses the **exact** colour tokens and font families already merged in `frontend/src/styles/tokens.css`, `theme.css`, and `fonts.css`. Zero duplicate colour variables are invented.

## 1. Colour Palette & Token Mapping

Night mode toggles via the `.dark` class on `<html>`.

| Semantic Role | `tokens.css` Name | Tailwind v4 Utility | Light (`Washi Paper`) | Dark (`Sumi-e Night`) | Usage Rule |
| --- | --- | --- | --- | --- | --- |
| Primary background | `--paper` | `bg-paper` | `#faf5ea` | `#16110f` | Page canvas, text on solid accent buttons |
| Elevated surface | `--paper-raised` | `bg-paper-raised` | `#fffdf7` | `#221a17` | Cards, panels, inputs, modals |
| Primary text & border | `--ink` | `text-ink` / `border-ink` | `#1c1714` | `#f5ecdd` | Headings, body, hex bytes, text on `--blossom`/`--line` |
| Secondary text | `--ink-muted` | `text-ink-muted` | `#5c5249` | `#b8a999` | Metadata, helper copy, inactive tabs |
| Structural hairline | `--line` | `border-line` | `#dccfb9` | `#43352f` | Dividers, table rows, card inner borders |
| Primary accent / alert | `--crimson` | `text-crimson` / `bg-crimson` | `#b3152f` | `#f27083` | Primary CTA, `FLAG FOUND` / `ERROR` stamp |
| Secondary accent | `--maroon` | `text-maroon` | `#6b1226` | `#d9909b` | Pressed hover states, subtle editorial tags |
| Soft highlight fill | `--blossom` | `bg-blossom` | `#f5c6d1` | `#74394c` | Highlighted flag bytes, active subtle pills (`ink` text on top) |
| Warning / running | `--gold` | `text-gold` | `#855a0c` | `#dfb252` | `RUNNING` / `TIMEOUT` state, TTL warning |
| Success / clean | `--green` | `text-green` | `#2f6842` | `#86c294` | `READY` / `CLEAN` state, verified checksums |

### Mapping to `frontend/src/styles/tokens.css`

Because this prototype imports and uses the repository's native variable names directly (`--paper`, `--paper-raised`, `--ink`, `--ink-muted`, `--line`, `--crimson`, `--maroon`, `--blossom`, `--gold`, `--green`), it maps **1:1** to `frontend/src/styles/tokens.css` with zero translation layer required.

| Prototype CSS | `frontend/src/styles/tokens.css` | Generic Alias (for reference) |
| --- | --- | --- |
| `var(--paper)` | `--paper` | `--bg-canvas` |
| `var(--paper-raised)` | `--paper-raised` | `--bg-surface` |
| `var(--ink)` | `--ink` | `--text-primary` |
| `var(--ink-muted)` | `--ink-muted` | `--text-secondary` |
| `var(--line)` | `--line` | `--border-subtle` |
| `var(--crimson)` | `--crimson` | `--accent-primary` |
| `var(--maroon)` | `--maroon` | `--accent-deep` |
| `var(--blossom)` | `--blossom` | `--accent-soft` |
| `var(--gold)` | `--gold` | `--status-warn` |
| `var(--green)` | `--green` | `--status-ok` |

---

## 2. WCAG 2.1 Contrast Verification (Python Relative Luminance)

Every text-on-surface and button pair passes **WCAG AA (>= 4.5:1)** in both modes.

| Foreground | Background | Light Ratio | Light Grade | Dark Ratio | Dark Grade |
| --- | --- | --- | --- | --- | --- |
| `--ink` | `--paper` | `16.34:1` | AAA | `15.99:1` | AAA |
| `--ink` | `--paper-raised` | `17.47:1` | AAA | `14.59:1` | AAA |
| `--ink-muted` | `--paper` | `7.00:1` | AAA | `8.18:1` | AAA |
| `--ink-muted` | `--paper-raised` | `7.49:1` | AAA | `7.47:1` | AAA |
| `--crimson` | `--paper` | `6.30:1` | AA | `6.62:1` | AA |
| `--crimson` | `--paper-raised` | `6.74:1` | AA | `6.04:1` | AA |
| `--paper` | `--crimson` (CTA button) | `6.30:1` | AA | `6.62:1` | AA |
| `--maroon` | `--paper` | `11.10:1` | AAA | `7.50:1` | AAA |
| `--gold` | `--paper` | `5.57:1` | AA | `9.48:1` | AAA |
| `--green` | `--paper` | `6.07:1` | AA | `9.06:1` | AAA |
| `--ink` | `--blossom` | `11.74:1` | AAA | `7.37:1` | AAA |
| `--ink` | `--line` | `11.56:1` | AAA | `10.02:1` | AAA |
| `--paper` | `--maroon` | `11.10:1` | AAA | `7.50:1` | AAA |
| `--paper` | `--gold` | `5.57:1` | AA | `9.48:1` | AAA |
| `--paper` | `--green` | `6.07:1` | AA | `9.06:1` | AAA |

> **Dark-mode `<button>` rule:** Browsers do not inherit `color` onto `<button>` from parent containers in user-agent stylesheets. Every pill/copy button (including the `SHA-256 ... Copy` pill on Results) explicitly declares `color: var(--ink)` or `color: var(--paper)` so dark-mode text is always legible.

---

## 3. Typography Scale

Families match `frontend/src/styles/theme.css`:

- **Display:** `"Shippori Mincho", Georgia, "Times New Roman", serif` (700)
- **UI / Body:** `"Inter Variable", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif` (400–700)
- **Data / Code / Hex:** `"JetBrains Mono Variable", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` (400–700)

| Token | Size | Line Height | Weight | Family | Usage |
| --- | --- | --- | --- | --- | --- |
| `display-xl` | `clamp(2rem, 4vw, 3.1rem)` | `1.1` | `700` | Display | Landing hero title |
| `display-md` | `1.65rem` | `1.2` | `700` | Display | Page titles (Results, History, Wiki) |
| `heading-sm` | `1.05rem` | `1.3` | `700` | Sans | Card titles, modal headings |
| `body` | `0.95rem` | `1.6` | `400` | Sans | Prose, Wiki articles, descriptions |
| `label` | `0.78rem` | `1.2` | `600` | Mono | Stamp badges, form labels, TTL chips |
| `code` | `0.8125rem` | `1.55` | `400` | Mono | Hex dump, tool stdout, CLI commands |

---

## 4. Spacing, Borders, Radii & Elevation

- **Spacing grid:** 8-pt base (`4px` micro, `8px`, `12px`, `16px`, `24px`, `32px`, `48px`, `64px`).
- **Max content width:** `1200px` centered with `20px` mobile / `32px` desktop horizontal padding.
- **Border radii (kept crisp for forensic data):**
  - `--r-sharp: 4px` — hex dump cells, bit-plane canvases, data tables, stamps
  - `--r-card: 8px` — cards, inputs, modals, buttons
  - `--r-pill: 999px` — status chips, hash copy pills, channel filter toggles
- **Woodblock offset shadow (no blurry SaaS drop shadows):**
  - Light: `3px 3px 0 #1c1714` on primary interactive cards & CTA buttons
  - Dark: `3px 3px 0 #43352f`
  - Hover/active press shifts `translate(1px, 1px)` and compresses shadow to `2px 2px 0`.

---

## 5. Motion Tokens

- **Fast hover/focus:** `140ms cubic-bezier(0.22, 1, 0.36, 1)`
- **Panel / tab switch:** `220ms cubic-bezier(0.22, 1, 0.36, 1)`
- **Analysis ring:** `1.8s linear infinite`
- **Reduced motion:** `@media (prefers-reduced-motion: reduce)` disables all spinning/sliding animations and transitions instantaneously.

---

## 6. Logo Usage (Placeholder Slots)

Because the brand identity competition is still in progress, the UI uses a clean geometric **`LOGO`** slot everywhere so the winning mark drops in without layout changes. **No visible Japanese text** is used in the UI — the Washi & Ink theme is purely visual (paper grain, crisp borders, wave divider, subtle blossom accents).

| Surface | Slot Size | Variant | Clear Space | Minimum Size | Notes |
| --- | --- | --- | --- | --- | --- |
| Desktop navbar | `32 × 32 px` + wordmark | Light on `--paper`, Dark on `.dark` | `8 px` all sides | `24 × 24 px` | Pairs with `TARTARUS` serif wordmark |
| Mobile header (`390px`) | `28 × 28 px` | Light / Dark | `6 px` all sides | `24 × 24 px` | Wordmark stays compact beside menu/theme toggle |
| Browser favicon | `32 × 32 px` / `180 × 180 px` | Solid mark (high contrast) | `2 px` inner padding | `16 × 16 px` | Must remain recognizable without text |
| Landing hero badge | `48 × 48 px` | Light / Dark | `12 px` all sides | `36 × 36 px` | Optional mark above hero headline |
| 404 / 429 error pages | `56 × 56 px` | Light / Dark | `16 px` all sides | `40 × 40 px` | Anchors the error stamp card |
| Footer | `24 × 24 px` | Muted monochrome | `8 px` all sides | `20 × 20 px` | Left-aligned beside MIT license notice |
