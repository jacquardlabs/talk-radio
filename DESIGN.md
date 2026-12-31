# Night Programme Listing — Design System

Visual system shared by the Talk Radio web dashboard and Android client.
Dark mode is the primary visual target; light mode is a matched high-contrast pair.

## Palette

Defined once in `templates/base.html` across three synchronized blocks (`:root` light,
`@media (prefers-color-scheme: dark)` system dark, and `:root[data-mode="dark"]`).
`tools/check_contrast.py` and `tests/test_palette.py` enforce WCAG AA ratios across all three.

| Token | Role | Dark (Primary) | Light |
|---|---|---|---|
| `--paper` | Page ground | `#0e131b` | `#f2f1ed` |
| `--panel` | Header, Now Playing deck, timeline bar, menus, sheets, mobile dock | `#141b26` | `#ffffff` |
| `--panel-raised` | Secondary buttons, count chips, raised controls | `#1c2536` | `#e7e8ec` |
| `--ink` | Primary copy, filled primary buttons | `#eceae4` | `#121824` |
| `--slate` | Secondary copy, durations, timestamps, resting controls | `#98a4b7` | `#505c6e` |
| `--hair` | 1px hairlines, borders, track rails, button outlines | `#232e3f` | `#d4d7de` |
| `--tally` | Live tally dot, active nav rule, News priority, destructive actions | `#f06457` | `#c43025` |
| `--ok` | Quiet positive toast indicator | `#4fd18b` | `#197542` |
| `--arc` | Scrubber fill, live timeline rule, Up Next start times, focus ring | `#6ea8fe` | `#2556b8` |
| `--focus` | Keyboard `:focus-visible` outline (`2px solid`) | `#6ea8fe` | `#2556b8` |
| `--hover` | Interactive hover wash | `rgb(236 234 228 / .07)` | `rgb(18 24 36 / .06)` |
| `--shadow` | Popover and dragged-row elevation | `0 2px 6px rgb(0 0 0 / .35), 0 14px 34px rgb(0 0 0 / .45)` | `0 1px 2px rgb(18 24 36 / .06), 0 10px 28px rgb(18 24 36 / .12)` |
| `--scrim` | Mobile bottom-sheet backdrop | `rgb(5 8 14 / .65)` | `rgb(12 16 24 / .45)` |

### Verified Contrast Ratios

| Pair | Dark | Light | Bar |
|---|---|---|---|
| `--ink` on `--paper` | `15.48:1` | `15.72:1` | 4.5:1 |
| `--ink` on `--panel` | `14.37:1` | `17.77:1` | 4.5:1 |
| `--slate` on `--paper` | `7.39:1` | `6.00:1` | 4.5:1 |
| `--slate` on `--panel` | `6.86:1` | `6.78:1` | 4.5:1 |
| `--tally` on `--paper` | `5.91:1` | `4.89:1` | 4.5:1 |
| `--tally` on `--panel` | `5.49:1` | `5.53:1` | 4.5:1 |
| `--paper` on `--ink` | `15.48:1` | `15.72:1` | 4.5:1 |
| `--paper` on `--tally` | `5.91:1` | `4.89:1` | 4.5:1 |
| `--arc` on `--paper` | `7.71:1` | `5.99:1` | 3.0:1 |

PWA chrome uses dark-first defaults in `static/manifest.webmanifest`
(`background_color: #0e131b`, `theme_color: #141b26`) and media-queried
`<meta name="theme-color">` tags synced on mode toggle.

## Typography

Self-hosted **Public Sans** v2.001 (`static/fonts/publicsans-normal-var.woff2`,
variable upright `wght` 100–900, SIL OFL 1.1, no external CDN requests).

- **Stack**: `"Public Sans", system-ui, sans-serif` for both `--font` and `--figures`.
- **Tabular numerals**: `font-variant-numeric: tabular-nums` on `.fig`, `.times`,
  `.at`, `.dur`, `.bdg`, `.vol .val`, `.tblock-time`, and schedule readouts so
  timestamps, durations, and counts align vertically.
- **Scale**:
  - Now Playing title / page `h1`: `22–26px`, `700`, `-0.02em` tracking, balanced wrapping.
  - Section headers (`.sect h2`, `.grp-name`): `16px`, `700`, `+0.01em` tracking.
  - Episode titles (`.qtitle`, `.ep-title`): `15px`, `600`, `1.35` line-height.
  - Body / descriptions: `14–15px`, `400`, `1.45–1.55` line-height, `66ch` measure.
  - Metadata / timestamps / labels: `12–13px`, `500–600`.
  - Status eyebrow (`.np-status`): `11px`, `700`, uppercase, `+0.06em` tracking.

## Layout & Components

- **Top bar**: Full-bleed `58px` `--panel` bar (`54px` on `<=760px`) with `1px solid var(--hair)`
  bottom rule. Inner container and `<main class="page">` center at `max-width: 1060px`
  (`28px` horizontal padding on desktop, `16px` on mobile).
- **Navigation**: `9px` tally dot + **Talk Radio** wordmark, four links (`On air`,
  `Stations`, `Books`, `Review` with count pill), active link underlined in `2px solid var(--tally)`,
  and right-aligned mode toggle (`auto -> light -> dark`).
- **Surfaces**: Flat `--panel` cards with `1px solid var(--hair)` borders and `12px` radius
  (Now Playing deck, Station sheets, Manage drawer, Basement panels). No drop shadows on
  resting cards; shadows appear only on popovers, dragged rows, and bottom docks.
- **Artwork**: `96px` square (`8px` radius) in the Now Playing deck and Station sheet
  (`56px` on mobile); `40px` (`6px` radius) in Up Next rows; `1:1` bordered tiles (`8px` radius)
  on Stations and Books shelves.
- **Controls (3-tier sharp vocabulary)**:
  - **Geometry**: `8px` radius for buttons, inputs, custom `<select>` controls, and dropdown triggers; `6px` for micro-controls (`-15`/`+30`, row ghost buttons, badges, day chips). Desktop heights are `36px` (primary/secondary/inputs) and `30–32px` (utility/row actions), expanding to `>=44px` on `<=760px` touch viewports.
  - **Tier 1 — Primary**: solid `--ink` fill, `--paper` text, `600` weight (`Play`/`Pause`, primary form submits).
  - **Tier 2 — Secondary**: `--panel-raised` fill with `1px solid var(--hair)` border (`Skip`, `Off air`, `Rooms`, `Refresh all`, `+ Add station`).
  - **Tier 3 — Ghost / row actions**: borderless and transparent at rest (`--ink` for primary row verbs, `--slate` for secondary/destructive verbs), revealing `--hover` wash (`6px` radius) on hover; destructive actions tint `--tally` on hover and fill `--tally` when `armed()`.
  - **Switches & sliders**: `34×18px` switches (`--arc` fill when on, `--hair` when off, `14px` thumb); Scrubber and Volume share one `4px` `--hair` track, `--arc` fill, and `12px` `--arc` thumb.
  - **Filter tabs & badges**: Review uses a hairline underline tab bar (`--arc` active bottom border); Stations artwork badges use translucent corner chips (`rgb(14 19 27 / .84)` dark, `rgb(255 255 255 / .90)` light, `6px` radius, `1px solid var(--hair)`).
- **Mobile (`<=760px`)**: Single-row fixed bottom transport dock (`44px` controls, `z-index: 20`) on On Air
  and mini transport on Stations/Books; all dropdown flaps become bottom sheets (`z-index: 40`)
  above a dimmed scrim (`--scrim`); Station sheets open as full-screen layers (`z-index: 19`).

## Signature Move: Programme Timeline Bar (`#timeline`)

Replaces the analog dial with a single hairline-framed ~48px proportional horizontal bar
(`border: 1px solid var(--hair)`, `8px` radius, `--panel` fill) positioned directly beneath
the **Up next** header.

- **Proportions**: Each segment's `flex-grow` scales with episode minutes (remaining time for
  the live episode, total duration for upcoming slots, clamped to `12–120` minutes) with
  `1px solid var(--hair)` vertical dividers and a readable `112px` minimum width (`124px` on mobile).
  When queued items exceed viewport width, the bar scrolls horizontally inside its frame without
  page-level overflow.
- **Semantic top rule (`3px`)**:
  - Live episode (`.tblock.live`): `--arc` blue rule with subtle `--arc` wash, `--arc` time, `--ink` show name.
  - News (`.tblock.news`): `--tally` vermilion rule, `--tally` time, `--ink` show name.
  - Book (`.tblock.book`): muted `--arc` / `--slate` blend rule, `--ink` show name.
  - Regular show (`.tblock`): transparent top rule, `--slate` time and show name.
- **Empty / off-air state**: Hidden (`[hidden]`) whenever nothing is actively playing on a
  known schedule.

## Cross-Platform Alignment (Web + Android)

- **Shared tokens**: Android Material 3 / Compose themes map directly to the same 9 semantic
  colors (`paper` -> `background`, `panel` -> `surface`, `ink` -> `onBackground`/`onSurface`,
  `slate` -> `onSurfaceVariant`, `hair` -> `outlineVariant`, `tally` -> `error`/live accent,
  `arc` -> `primary`, `ok` -> positive status).
- **Dark-first parity**: Both clients target the ink-navy night palette (`#0e131b` / `#141b26`)
  for bedside and evening listening, with the warm parchment light pair (`#f2f1ed` / `#ffffff`)
  for daylight tablets.
- **Typography**: Both clients use Public Sans (variable TTF/WOFF2) with tabular figures
  (`tnum`) on all clock times, countdowns, and durations.
- **Programme Timeline Bar**: Both clients render the same proportional horizontal strip
  above Up Next using identical duration clamping and semantic top-bar colors (`--arc` live,
  `--tally` news, `--hair` standard).
