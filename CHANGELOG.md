# Changelog

## 2.0.0 - 2026-11-29

Windows and Linux.

- New **Decks** tab: browse EDHREC (average, budget, expensive and theme decks; top
  commanders), Archidekt search, the MTGGoldfish metagame, MTGTop8 tournaments, or load
  a deck link / pasted list. Preview with counts, types, curve, colours, price and
  warnings (colour identity, Universes Beyond only, Un-cards, unknown names); click a
  card to see it.
- Ships with **Adromedary's Collection**: 35 Commander decks (mono- to five-colour) with
  notes, and the Ultimate MTG Cube, available offline. **My Decks** holds the decks you save.
- Three-column Decks tab: browser, decklist, then notes and warnings above a large card
  preview with an upright mana curve.
- In-universe printed names of Universes Beyond cards are recognised: "Margot, On the
  Case" finds the Through the Omenpaths printing of Wraith, Vicious Vigilante.
- The old Deck tab is now **Scrape**.
- Filters rebuilt. **Normal** means in-universe, standard frame and art only (no more
  Marvel Shock). New **Normal Fullart** prefers readable full-art and borderless
  in-universe art. Universes Beyond printings always rank below in-universe ones.
- Fixed `IncompleteRead` errors stopping a download; dropped connections are retried.
- The same printing needed several times is downloaded once and copied.
- Printing: **Print from** lists every deck folder in your download location.
- Printing: empty slots on the last sheet are filled (on by default) with the deck's
  basic lands, random basics, tokens or a chosen card; a basic land pack is downloaded
  with your first deck. A warning appears before printing a sheet with empty slots.
- Linux: printing through CUPS, sheet images through poppler, previews through
  ImageMagick; data in `~/.local/share/AdromedarysScrybe`. Linux build in releases.

## 1.1.1 - 2026-11-25

- Brother DCP-T520W preset: margins now 16 mm top and bottom, 15 mm left and right.
- Cut marks default to 0.1 mm lines from each card edge to the paper edge.
- Sheet label is on by default.
- Settings saved by 1.1.0 pick up these new defaults once.

## 1.1.0 - 2026-11-25

New **Printing** tab for proxies.

- Prints the last download (with deck quantities, remembered after a restart) or any
  folder of card images; tick/untick cards, change copies, tokens on, back faces off by
  default, sort order, start on a later slot.
- Layout: paper (A4, Letter, Legal, A3, A5, B5, photo sizes, custom), orientation,
  margins, gaps, columns and rows, fit-to-margins or exact card size, scale across and
  down, alignment, nudge. Built-in presets plus your own saved presets.
- Default preset for a Brother DCP-T520W: A4 borderless, no gaps, 3 x 3, centred.
- Cut marks only in the empty margins, lined up with every card edge; length, gap,
  thickness and colour adjustable (length 0 runs them to the paper edge).
- Fills Scryfall's rounded card corners (white in JPGs, see-through in PNGs) so cards
  meet cleanly; sideways images turned to fit; optional sheet label.
- Output: PDF (any OS, written without extra libraries), sheet images at 150-600 dpi,
  or direct printing on Windows - ask before each sheet or print all - with the
  printer's own settings window, paper and media type, remembered per printer.
- Calibration sheet with rulers; measured values set the printer's scale.
- The download manifest now records copies and card kind.
- Window is larger to fit the new tab.

## 1.0.0 - 2026-11-06

First public release, renamed from "MTG Bulk Card Image Downloader" to Adromedary's Scrybe.

- Decklist parser for plain text, Arena, Moxfield, Archidekt, Forge `.dck` and MTGO
  `.dek`, with sections, set codes, collector numbers and foil markers.
- Exact printings honoured when a set and collector number are given.
- Automatic Scryfall bulk-data download, compact on-disk index and daily freshness check;
  Live API and own-file modes.
- Normal-card filter extended: retro frames, The List reprints, Universes Beyond basics,
  non-cosmetic promo types. Final Fantasy sub-series tags no longer count.
- Art preference: newest normal frame, original printing, or classic old border.
- Random distinct basic-land art, one set each where possible; set-pinned variety.
- Back faces, tokens and emblems, per-copy files, card-type subfolders, CSV manifest.
- Fuzzy typo correction, Archidekt URL import, batch folders.
- Parallel image downloads, Scryfall rate limiting with Retry-After, timeout requeue
  (3 attempts).
- Issues tab split into problems and notes, with copy and CSV export.
- Saved settings, app icon, Windows version details, one-click `build.bat`.
