# Product

<!-- impeccable:product-schema 1 -->

> Headless run: facts below are inferred from the repository and the user's
> explicit brief (redesign authorized, function unchanged, modern restrained
> content-first gallery). Inferred items are marked as such.

## Platform

web

## Users

Single owner (inferred: personal self-hosted gallery) browsing and curating
their own AI-generated images on phone and desktop, often over Tailscale.
Jobs: find a past generation fast, judge quality at full size, favorite /
rate / group the keepers, back selected originals up manually, package
images for publishing.

## Product Purpose

Self-hosted ComfyUI image gallery: auto-ingests generations with prompt /
model / LoRA metadata, makes them searchable and filterable, and supports
curation (favorites, groups, ratings), manual Quark backup via OpenList,
share links, and publish packages. Success = the owner trusts it as the
single home for their generations and can retrieve any image in seconds.

## Positioning

Metadata-aware personal gallery: every image carries its generation recipe
(prompt, seed, model, LoRA weights), so browsing doubles as a reusable
prompt library. Manual-only backup: nothing leaves the machine without an
explicit pick.

## Operating Context

Phone-first quick checks (mobile Safari/Chrome, system back gesture),
desktop curation sessions, dark rooms and daylight (light/dark themes),
self-hosted on a Windows cloud box without public IP.

## Capabilities and Constraints

- Single-file frontend (`static/index.html`), Python stdlib backend, no
  build step, no external CDN dependency (confirmed brief constraint).
- All existing features, IDs, JS hooks, API, autofill defenses, filter
  logic, manual-only Quark sync, metadata stripping must not regress.
- Incremental rendering + lazy thumbnails; performance must not regress.
- Touch targets ≥44px, contrast, focus visible, reduced-motion.

## Brand Commitments

Name shown in UI: "sorrel 图库" (owner's). Chinese UI copy. No logo asset.

## Evidence on Hand

Real usage screenshots from the owner (mobile header/filter crowding,
autofill bug). No marketing claims to invent.

## Product Principles

1. Images are the product; chrome recedes.
2. Retrieval speed beats decoration: search, filter, back-to-list.
3. Nothing destructive or external happens automatically.
4. Phone and desktop are equal citizens.
5. State is always visible and recoverable (filters, selection, sync).

## Accessibility & Inclusion

Contrast ≥4.5:1 body text, visible focus, ≥44px touch targets,
prefers-reduced-motion respected, system font stack.
