# Design

Visual system for sorrel 图库. Baseline: Apple design analysis from
awesome-design-md (VoltAgent, MIT), adapted to a personal photo gallery —
borrowed system, not Apple identity. Product truth lives in PRODUCT.md.

## Direction contract

- **THESIS:** A museum wall for your own generations — images carry all
  color and drama; chrome is frosted, quiet, and one blue. Refuses the
  dense admin-panel gallery and the neon AI-tool look.
- **OWN-WORLD:** Parchment canvas `#f5f5f7` / true-black dark, white /
  `#1c1c1e` surfaces, ink `#1d1d1f`, single Action Blue `#0066cc`
  (`#2997ff` on dark), pill actions, 18px cards, hairline borders,
  frosted sticky header, system type with tight display tracking.
- **STORY:** Owner opens the gallery and is already looking at pictures;
  search/filter/curate controls support without competing; detail is a
  black room with one image and a floating pill toolbar.
- **FIRST VIEWPORT:** Frosted header (title + count, actions), pill
  search, one filter row, category chips, then images edge-to-edge in
  the masonry/rows grid. Mobile: title line, equal action row, search,
  scrollable filter row with fade hint.
- **FORM:** Established incumbent world (Apple tokens already in code),
  systematized and extended; seed: none (pinned by brief: modern,
  restrained, content-first; baseline chosen from awesome-design-md).
- **FINISH:** "unreviewed and undocumented is unfinished; this build ends
  with the finish review, the verdict, DESIGN.md, and every shipping
  raster carrying its provenance"

## Tokens (CSS variables in static/index.html)

| Token | Light | Dark | Use |
|---|---|---|---|
| --parchment | #f5f5f7 | #000 | page canvas |
| --canvas | #fff | #1c1c1e | cards, inputs, sheets |
| --pearl | #fafafc | #2c2c2e | secondary buttons, wells |
| --ink | #1d1d1f | #f5f5f7 | text |
| --muted | #6e6e73 | #a1a1a6 | secondary text (≥4.5:1 on canvas) |
| --accent | #0066cc | #2997ff | the one interactive color |
| --focus | #0071e3 | #2997ff | focus rings |
| --hairline | rgba(0,0,0,.08) | rgba(255,255,255,.14) | borders |
| --chip | rgba(210,210,215,.64) | rgba(58,58,60,.72) | controls over photos |
| --r-sm/md/lg/xl | 8/12/18/22px | same | radius scale; pill = 999px actions |
| --shadow-card | soft 2-layer | deeper | cards only |
| --shadow-pop | 0 16px 40px | 0 16px 40px | menus, sheets, batch bar |

Semantic colors (status only, never decoration): danger #d70015 /
#ff6961 dark, favorite/rating amber #ff9f0a, success #248a3d.

## Typography

System stack (`"SF Pro Text", system-ui, -apple-system, "PingFang SC",
"Microsoft YaHei"`), no webfont dependency. Display 600 with -.02em
tracking; body 15px/1.47; captions 12.5–13.5px; tabular numerals for
counts. Weight ladder 400/500/600 (500 only for button labels).

## Components

- **Buttons:** pill; primary = Action Blue fill; secondary = pearl +
  hairline; ghost = blue text; press = scale(.95); min-height 40px
  desktop, 44px mobile actions.
- **Search:** pill, white, 44px, focus ring 4px blue 16% (25% dark).
  Mobile font-size 16px to stop iOS focus zoom.
- **Chips:** pill, transparent → ink fill when on; category row scrolls
  horizontally with edge fade, never wraps text vertically.
- **Segmented (layout):** capsule track, ink thumb, short labels
  （横向/纵向） with full names in title/aria.
- **Cards:** 18px radius (rows layout 12px), image full-bleed, meta
  below in masonry / gradient overlay in rows; star + check are 40px
  frosted circles over the photo; selected = 3px accent outline.
- **Detail:** black room, image centered, count pill top-left, frosted
  pill toolbar bottom (scrollable, primary actions first), info panel
  frosted dark card / mobile sheet.
- **Sheets/menus/toast:** 22px radius, shadow-pop, frosted where over
  photos; toast dark pill with blue undo action.
- **Login:** centered white card, ink brand mark, password pill with
  show/hide eye, full-width primary, shake + message on error, loading
  label while submitting. Autofill semantics: hidden username +
  current-password (do not break).
- **Settings/stats:** parchment page, white grouped cards, iOS-style
  nav rows with colored icon tiles (existing), version stamp visible.

## Motion

One authored moment: cards rise/fade in on first render (staggered by
render batch, disabled after). Sheets rise .25s ease-out; buttons
scale(.95) on press; theme flip is same-frame (transitions disabled
for one frame via `.theme-switching`). `prefers-reduced-motion`
disables animation/transition globally.

## Responsive

- ≤699px: header stacks (title line, 4 equal actions), toolbar column,
  filter/category rows horizontal-scroll with fade masks, grid 2 col,
  detail toolbar bottom pill scrollable, sheets become bottom sheets.
- 700–1099px: grid 3 col. ≥1100px: 4 col. ≥1400px: 5 col.
- Touch targets ≥44px for primary actions; ≥40px for in-photo and
  toolbar controls with generous hit padding.

## Don'ts

No second accent, no decorative gradients (photo overlays excepted),
no shadows on text/buttons, no webfont/CDN dependency, no wrapping
chip labels, no truncated filter controls without scroll affordance.
