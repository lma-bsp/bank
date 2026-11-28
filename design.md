# Design: Pixel-Window Theme

Source of truth: `app/static/theme.css` (tokens, theme toggle) and `app/static/app.css` (components). Switching logic: `app/static/theme.js`. The look is shared by the console, the landing page (`landing.dc.html`) and the account mockup.

**Concept:** a retro game-desktop. Pixel type, hard 2px ink borders, offset (non-blurred) shadows, mint "window" title bars, all on a faint grid background. Everything is square: `border-radius: 0` (the only round things are the belt gears).

## Theming

- **Dark is the default.** `theme.js` sets `data-theme="light"` on `<html>` when the visitor switches, and stores `theme` in `localStorage`. It loads as a blocking script in `<head>` so there is no light flash.
- Dark is `:root`; light overrides only under `:root[data-theme=light]`. Always use tokens, never hard-coded hex.
- In dark mode, borders and hard shadows use light ink (`--ink`). In light mode they flip to near-black.
- Add the switch with `window.bankTheme.button()` or an element with `data-theme-toggle`. It is a 44px square with a sun (shown in dark) and a moon (shown in light).

## Colour tokens

| Token | Dark | Light | Use |
|---|---|---|---|
| `--bg` | `#101215` | `#F4F5F6` | Page background, inset rows |
| `--fg` | `#ECEEF0` | `#191C1F` | Body text |
| `--ink` / `--line` | `#CDD3D8` | `#191C1F` | Borders, hard shadows |
| `--mut` | `#9BA2A9` | `#6B7075` | Secondary text |
| `--acc` | `#3DDC84` | (same) | Primary action, selection, active tab |
| `--on-acc` | `#101215` | `#191C1F` | Text on `--acc` and `--red` |
| `--mint` | `#173A2B` | `#DFF7E9` | Window title bars, `code` |
| `--mint2` | `#1F4A37` | `#C9F2DA` | Primary window title bars, pills, admin messages |
| `--card` | `#1A1D21` | `#FFFFFF` | Window and input surface |
| `--bad` | `#FF6B6E` | `#E5484D` | Negative amounts, errors (text) |
| `--red` | `#E5484D` | (same) | Danger buttons, jam/kick states (fill) |
| `--ok` | `#4ADE9A` | `#0B7A55` | Positive amounts, success, link hover |
| `--term` | `#060708` | `#191C1F` | Terminal/command background |
| `--rule` | `#4A5057` | `#191C1F` | Table row dividers, dashed filter borders |
| `--gridline` | `rgba(236,238,240,.045)` | `rgba(25,28,31,.05)` | Background grid |
| `--jam` | `#3A1A1C` | `#FDECEC` | Jam-state stripes |

Rules:
- Red/green **text** uses `--bad` / `--ok` (lifted to pass 4.5:1 on cards). Use `--red` only for fills.
- Colour is never the only signal. Amounts also carry a sign, and states carry a label.

## Typography

| Role | Font | Notes |
|---|---|---|
| Headings, buttons, table headers, tabs | **Press Start 2P** (`--pixel`) | Always uppercase |
| Digits, amounts, `code`, `pre`, timers, hints | **VT323** (`--digits`) | Sizes 18-24px; 44px for the 2FA code |
| Body, inputs, pills, labels | **Nunito** 700 (600-800 loaded) | 15px / 1.45 |

Sizes (pixel font): h1 16px (24px on login gate), h2 9px, buttons and tabs 8px, sub-tabs, table buttons and table headers 7px, belt HUD 6-7px.

Fonts load from Google Fonts via `@import` in `app.css`. Fallbacks: `monospace` for pixel/digits, `system-ui, sans-serif` for body.

## Layout

- Page wrapper `.wrap`: max 1000px, 16px padding.
- Signed-in console: full-width `.top` header (card background, 2px bottom border) with the title, `.who`, badge and theme toggle, then `nav` tabs. `.desk` holds the windows, max 1240px, 24px side padding (16px under 600px). The packing-line `.belt` sits at the bottom.
- `.grid`: `repeat(auto-fit, minmax(min(100%, 420px), 1fr))`, 24px gap. A `.box` that contains a table spans the full row and scrolls horizontally.
- Signed-out `.gate`: centred, max 492px (`.wide` 760px), 6px hard shadow on the box.
- Background: 32px grid drawn with two 1px linear-gradients in `--gridline`.
- One breakpoint: `max-width: 600px`.

## Components

**Window (`.box`)**: 2px `--ink` border, `--card` fill, `4px 4px 0 --ink` shadow, 14px padding. A leading `h2` becomes the title bar: 30px high, `--mint` fill, bottom border, drag handle (`cursor: grab`). `.box.pri` uses `--mint2`. Optional `.lights` (two 12px squares: green, red) and `.aux` (VT323 note) sit at the right of the bar.

**Button**: pixel 8px uppercase, `--card` fill, 2px border, `3px 3px 0` shadow. Hover: `brightness(.97)`. Press: translate `3px,3px` and drop the shadow, so it sinks into the page. Disabled: muted text, shadow removed, stays pressed. Variants: `.pri` (`--acc`), `.danger` (`--red`). Link-buttons (`a.csv`) match.

**Tab nav**: buttons as above. The active tab (`.on`) is `--acc`, pressed in, no shadow.

**Inputs**: Nunito 15px, 2px ink border, square. Focus: no outline, `3px 3px 0 --acc` shadow.

**Account row (`.acct`)**: `--bg` fill, 2px border, 8px left border. Hover: `--card`. Selected (`.sel`): `--card`, `--acc` left border, `3px 3px 0 --acc` shadow.

**Table**: collapsed, rows separated by 1px dashed `--rule`, header with a 2px solid `--ink` underline and 7px pixel caps. Numeric cells (`.n`) right-aligned in VT323 20px.

**Pill**: Nunito 11px uppercase, 2px **dashed** border, `--mint2` fill.

**Code / pre**: VT323 18px on `--mint`. `pre` adds a 2px border and wraps.

**Command (`.cmd`)**: terminal block, `--term` fill, `--acc` text, `3px 3px 0 --acc` shadow, with a copy button.

**Filters (`.filters`)**: 2px dashed `--rule` border, `--bg` fill, compact inputs.

**Messages (`.tmsg`)**: bordered cards. Admin replies use `--mint2`. System notes use a dashed border.

**Modal**: fixed overlay `rgba(0,0,0,.55)` with a centred `.box`, max 420px.

**Status text**: `.neg` `--bad`, `.pos`/`.good` `--ok`, `.mut` `--mut`, `.err` `--bad`.

## Elevation and interaction

- Depth comes only from hard offset shadows: 2px (small bits), 3px (buttons, inputs), 4px (windows), 6px (login box). Shadows are never blurred.
- Press feedback is always "translate by the shadow offset, remove the shadow".
- Accent glow (`--acc` offset shadow) marks focus and selection.
- Dragging a window sets `body.dragging` and forces `cursor: grabbing`.

## Motion

- The packing-line belt animates on a 2.4s loop in `steps()` or `linear` timing, which keeps it mechanical. Pop-ups use a springy 160ms scale-in.
- A jam state swaps the belt to red/`--jam` diagonal stripes and pauses the line.
- `prefers-reduced-motion: reduce` pauses the belt and disables sparkle animation. Keep that for any new animation.

## Do / Don't

- Do use tokens, 2px borders and hard shadows, pixel caps for chrome, and VT323 for numbers.
- Do keep new surfaces as `.box` windows with a mint title bar.
- Don't add border-radius, blurred shadows, gradients (except the grid and belt effects) or new font families.
- Don't hard-code colours in components. The exceptions are the belt siren frames and the `#fff` text on red bars.
- Don't put `--acc` text on light cards. It is a fill colour only.
