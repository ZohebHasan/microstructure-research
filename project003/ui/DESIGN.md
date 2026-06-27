# Mostafa Hasan — Design System

Single source of truth for the UI. Read this before touching any CSS.

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                       CSS LOAD ORDER                            │
│                                                                 │
│  1. styles.css       legacy base (variables + body resets)      │
│  2. quant.css        legacy overlay (header glass, ws-pills)    │
│  3. mh-theme.css     legacy overlay (panels, forms, scrollbars) │
│  4. theme.css        ★ CANONICAL — tokens + primitives          │
│  5. <page>.css       page-specific (wins over theme)            │
└─────────────────────────────────────────────────────────────────┘
```

The ★ canonical file is `theme.css`. It declares the design tokens and the
core component primitives. **Always** import a page through this order so
canonical rules beat legacy on ties.

## Design tokens (`theme.css` — `:root`)

| Group | Tokens |
|---|---|
| **Surfaces** | `--color-bg` `--color-surface-1/2/3` `--color-surface-tint` |
| **Borders** | `--color-border-subtle/-border/-border-strong` |
| **Text** | `--color-text` `--color-text-dim` `--color-text-mute` |
| **Semantic** | `--color-pos` `--color-neg` `--color-warn` `--color-info` |
| **Tinted bg** | `--color-pos-bg-low/mid/high` (same for neg) `--color-warn-bg` `--color-info-bg` |
| **Shadows** | `--shadow-inset-top` `--shadow-modal` |
| **Radii** | `--radius-sm` (4) `--radius-md` (6) `--radius-lg` (8) `--radius-xl` (12) `--radius-pill` (999) |
| **Spacing** | `--space-1` (4) `--space-2` (8) `--space-3` (12) `--space-4` (16) `--space-5` (20) `--space-6` (24) `--space-8` (32) |
| **Fonts** | `--font-sans` (-apple-system…) `--font-mono` (ui-monospace…) |
| **Type scale** | `--text-9..24` (calibrated for dense quant-firm UI) |
| **Tracking** | `--tracking-tight` (-0.01em) `--tracking-label` (0.12em) |
| **Z** | `--z-modal` (1000) `--z-toast` (1100) `--z-tooltip` (1200) |

The legacy `--bg/--panel/--border/--text/--dim/--green/--red/--amber/--accent`
names are **aliases** to the canonical `--color-*` set and remain available
so existing component CSS keeps working. New code should prefer the
canonical names.

The `--q-*` tokens used in `quant.css` and `mh-theme.css` are also aliased.

## Component primitives

### Surface card

The single visual container in the system. Three class names, **one rule**:

```css
body.q-page .panel,
body.q-page .q-panel,
body.q-page .dash-card,
body.q-page .status-card,
body.q-page .dash-metric {
  background: var(--color-surface-1) !important;
  border: 1px solid var(--color-border) !important;
  box-shadow: var(--shadow-inset-top) !important;
  border-radius: var(--radius-lg) !important;
}
```

Defined in `theme.css`. The inset top highlight provides Apple-style lift
without a real shadow.

### Pill (status indicator)

```html
<span class="dash-pill active">Working</span>
<span class="dash-pill warn">Pending</span>
<span class="dash-pill error">Failed</span>
<span class="dash-pill done">Filled</span>
<span class="dash-pill idle">—</span>
```

5px dot before the label. Tinted background per state.

### Button + form controls

`.acc-btn` (button) and `.acc-select` (select dropdown) are the canonical
form controls. Theme.css uses high-specificity + `!important` for these
because mh-theme.css aggressively styles all `body.q-page select` /
`body.q-page input` with `!important` borders, which would otherwise eat
the boxed form-control look.

```html
<button class="acc-btn">Apply</button>
<select class="acc-select">…</select>
```

### Universal table

```html
<table class="dash-trades-tbl mono">
  <thead><tr><th>col</th><th class="r">num</th>…</tr></thead>
  <tbody>…</tbody>
</table>
```

- `th` is sticky, uppercase, dim, 9px
- `td` is monospace, tabular-nums
- `.r` class right-aligns
- row hover: `var(--color-surface-tint)`

### Modal

```html
<div class="td-modal">
  <div class="td-modal-body">…</div>
</div>
```

Uses `z-modal` (1000), `--shadow-modal`, `--color-surface-2` body
(slightly elevated above standard cards).

## Type hierarchy

| Use case | Class / spec |
|---|---|
| Page title | `font-size: var(--text-14); font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase` |
| Card header | `font-size: var(--text-13); font-weight: 600; letter-spacing: 1px; text-transform: uppercase` |
| Body | `font-size: var(--text-12)` |
| Table cell | `font-size: var(--text-11); font-family: var(--font-mono); font-variant-numeric: tabular-nums` |
| Sub-text / label | `.label-meta` — `font-size: var(--text-9); font-weight: 700; letter-spacing: var(--tracking-label); text-transform: uppercase; color: var(--color-text-dim)` |
| Numeric metric | `font-size: var(--text-20); font-weight: 600; font-variant-numeric: tabular-nums` |

## Semantic color usage

| Color | When |
|---|---|
| `--color-pos` (#00e676) | profitable trade, gain, win, healthy stream, "go" |
| `--color-neg` (#ff4d6d) | losing trade, loss, error, broken stream |
| `--color-warn` (#ffb300) | stale data, halt, pending caution |
| `--color-info` (#4f9eff) | informational accent, "entry" marker, neutral attention |
| `--color-text-dim` | breakeven, no-data, low-emphasis numbers |

P&L convention is **green = profit / red = loss** everywhere. Bullish
direction is also green; bearish is red — even though both produce a
**long** option position in this strategy. Consistency wins over
mechanical accuracy here.

## Page layout pattern (canonical)

```
<body class="q-page <page>-page">
  {% include "header.html" %}
  <main class="<page>-main">

    <!-- 1) Top metric strip — 4-7 KPIs -->
    <section class="dash-strip">
      <div class="dash-metric">
        <span class="dash-metric-label">…</span>
        <span class="dash-metric-val mono">…</span>
        <span class="dash-metric-sub mono">…</span>
      </div>
      …
    </section>

    <!-- 2) Two-column grid (1 + 1 or 2 + 1) -->
    <section class="<page>-grid">
      <div class="dash-card">
        <header class="dash-card-head">
          <h2>Title</h2>
          <span class="dash-card-sub mono">…</span>
        </header>
        <div class="dash-card-body">…</div>
      </div>
      <div class="dash-card">…</div>
    </section>

    <!-- 3) Full-width table -->
    <section class="dash-card dash-trades-card">
      <header class="dash-card-head">…</header>
      <div class="dash-trades-wrap">
        <table class="dash-trades-tbl mono">…</table>
      </div>
    </section>

  </main>
</body>
```

Every new page should follow this skeleton.

## Body padding

`body.q-page { padding: 16px; gap: 12px; }`

Set in `theme.css` and respected by every page-specific CSS. The legacy
mh-theme padding of 24px / gap 32px was retired in the Day-2 cleanup —
the system is now uniformly tight.

## !important policy

Use `!important` only when:

1. **You're overriding mh-theme.css or quant.css** which have aggressive
   `!important` rules. Document why in a comment.
2. **You're enforcing a canonical primitive in `theme.css`** that mh-theme
   might otherwise eat (form controls are the canonical example).

Never use `!important` for component-specific rules in page CSS — raise
specificity instead.

## Known legacy areas

| Area | Status | Notes |
|---|---|---|
| `quant.css` (1575 lines, 619 !important) | partially dead | Mostly legacy header / ws-pill rules that are still in use; the 16 entirely-shadowed rules were commented out in Day 2 |
| `mh-theme.css` (773 lines, 388 !important) | active | The dominant legacy overlay; theme.css's `body.q-page` rules win on ties because of load order |
| `styles.css` (2032 lines, 2 !important) | active base | The variable-definition file. Most rules have low specificity and rely on legacy overlays to override |
| `model-page.css` | clean | Already uses tokens via legacy aliases |

The `!important` pressure across the codebase remains high (1,083 active)
because removing legacy rules en-masse without visual regression testing
is risky. The infrastructure (canonical tokens, load order, component
primitives) is in place to migrate away from `!important` gradually.

## How to add a new page

1. **Template**: copy the layout from `dashboard.html` or `accounting.html`
2. **Body class**: `<body class="q-page <yourpage>-page">`
3. **Stylesheets**: load order = styles → quant → mh-theme → theme → page
4. **CSS file**: only define page-specific selectors (`.<yourpage>-grid`,
   `.<yourpage>-card`, etc.). Don't redefine `.dash-card`,
   `.dash-metric`, `.dash-pill` — they come from theme.css.
5. **Use tokens**: never hardcode hex values; reference `--color-*`,
   `--space-*`, `--radius-*`, `--text-*`.

## Migration checklist for legacy pages

When migrating `model001.html` / `model002.html` / `status.html`:

- [ ] Replace `class="panel"` with `class="dash-card"` (visually identical
      since theme.css aliases them, but `dash-card` is the canonical name)
- [ ] Replace `class="panel-title-row"` with `class="dash-card-head"`
- [ ] Replace `class="q-bp"` etc. with `class="dash-metric"`
- [ ] Remove any inline `<style>` blocks; move into the page CSS file
- [ ] Delete page-specific rules that duplicate theme.css primitives
- [ ] Hard-refresh and verify no visual regression

## Audit history

| Date | Action |
|---|---|
| Day 1 | Catalog: 607 classes; 60 in 3+ files; 1098 !important; 173 distinct color values |
| Day 1 | Write `theme.css` (canonical tokens + primitives) |
| Day 2 | Alias `--q-*` tokens in mh-theme + quant to point at `--color-*` |
| Day 2 | Migrate 6 component CSS files to use tokens (50+ hardcoded values replaced) |
| Day 2 | Fix load order: theme.css now sits between mh-theme.css and page CSS |
| Day 2 | Fix attribution form-control collision (`select` underline → boxed) |
| Day 2 | Comment out 16 entirely-shadowed dead rules in quant.css |
| Day 3 | Re-audit: 1083 !important remaining; tokens unified; primitives in place |
