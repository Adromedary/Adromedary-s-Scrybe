<p align="center">
  <img src="docs/icon.png" width="128" alt="Scrybe icon">
</p>

<h1 align="center">Adromedary's Scrybe</h1>

<p align="center">
  Find a Magic: The Gathering deck, get a folder of clean card images, and print them as proxies.<br>
  A small Windows and Linux app that picks the most normal-looking English printing of every card on Scryfall.
</p>

<p align="center">
  <a href="../../releases/latest"><b>Download for Windows or Linux</b></a> ·
  <a href="#using-it">How to use</a> ·
  <a href="#finding-decks">Decks</a> ·
  <a href="#printing-proxies">Printing</a> ·
  <a href="#building-from-source">Build from source</a>
</p>

![The Decks tab](docs/screenshot-decks.png)

## Why

Bulk-downloading card images usually gets you whatever printing a site lists first: a
Secret Lair, a borderless showcase, a foreign-language promo with no scan, a full-art
land with no text. Scrybe ranks every printing of every card and takes the one that looks
like an ordinary Magic card, so a deck's images look like they belong together.

## Features

- **Reads any common decklist**: plain text, MTG Arena, Moxfield and Archidekt exports
  (`1 Sol Ring (C21) 263 *F*`), Forge `.dck` and MTGO `.dek` files, with Commander,
  Sideboard and Maybeboard sections.
- **Finds decks**: the Decks tab browses EDHREC, Archidekt, MTGGoldfish and MTGTop8,
  loads links from most deck sites, and ships with Adromedary's Collection (35 Commander
  decks and a 720-card cube) that works offline. See [Finding decks](#finding-decks).
- **Picks clean printings**: the **Normal** filter keeps in-universe cards with the
  standard frame and art: no Universes Beyond crossovers, promos, showcase, borderless,
  extended or full art, textless, retro frames, Secret Lair, Un-sets, The List,
  digital-only cards or missing scans. **Normal Fullart** follows the same rules but
  prefers full-art and borderless art when a readable in-universe one exists. English
  printings always win. When a card has no clean printing, the closest one is used and
  noted.
- **Varies basic lands**: `16 Forest` gets 16 different random arts, one set each where
  possible, saved as `Forest (Bloomburrow).jpg`. `16 Forest (ZNR)` varies inside
  Zendikar Rising.
- **Honours your choices**: a set code plus collector number gets exactly that printing;
  a set code alone gets the best printing from that set.
- **Downloads each art once**: four copies of the same printing are downloaded once and
  copied.
- **Fixes typos** with Scryfall's fuzzy search and lists every correction.
- **Batch mode**: point it at a folder of decklists and each deck gets its own subfolder.
- **Archidekt import** from a public deck link.
- **Extras**: back faces of double-faced cards, the tokens and emblems a deck makes,
  one file per copy for proxy printing, card-type subfolders, and a CSV manifest of
  every printing saved.
- **Prints proxies**: lays cards out on sheets (9 per A4 page by default), fills the empty
  slots on the last sheet, adds cut marks in the empty margins, and saves a PDF or prints
  straight to your printer, asking before each sheet if you like. See
  [Printing proxies](#printing-proxies).
- **Fast and polite**: caches Scryfall's bulk card data (about 80 MB, refreshed when
  Scryfall publishes new data), downloads 4 images at a time, respects Scryfall's rate
  limits, and retries timeouts at the back of the queue up to 3 times.
- **No dependencies**: one Python file using only the standard library; one `.exe` on
  Windows, one executable on Linux.

## Using it

1. Download from [Releases](../../releases/latest):
   - **Windows**: `Scrybe.exe`. Windows may say *"Windows protected your PC"* because the
     app isn't code-signed; click **More info → Run anyway**.
   - **Linux**: `Scrybe-linux`. Make it executable (`chmod +x Scrybe-linux`) and run it.
2. Pick a deck on the **Decks** tab and press **Send to Scrape**, or paste a decklist on
   the **Scrape** tab, or use **Open deck file(s)**, **Batch folder** or
   **Import Archidekt URL**.
3. Choose where to save and press **Download**.

The first run downloads Scryfall's card data and indexes it (about 15 seconds). After
that, startup takes a couple of seconds. Prefer no big download? Choose
**Live API only** on the Options tab.

### Decklist syntax

| You write | Scrybe does |
|---|---|
| `1 Lightning Bolt` | Best normal printing |
| `1 Lightning Bolt (2X2)` | Best printing from Double Masters 2022 |
| `1 Lightning Bolt (2X2) 117` | Exactly that printing, filter skipped |
| `16 Forest` | 16 different random arts, different sets |
| `16 Forest (ZNR)` | 16 Forests varied within Zendikar Rising |
| `1 Gisa the Hellraisr` | Corrected to *Gisa, the Hellraiser* and noted |
| `Maybeboard` header | Following cards skipped (optional) |

Moxfield blocks automated downloads, so for Moxfield decks use
**Export → Copy for MTGA** and paste the list.

![The Scrape tab](docs/screenshot-deck.png)

## Finding decks

The **Decks** tab finds decklists and previews them before you download anything.

| Source | What you get |
|---|---|
| **Adromedary's Collection** | 35 Commander decks, from mono-colour to five-colour, each with flavour and playstyle notes, and the Ultimate MTG Cube. Shipped with the app and available offline. |
| **My Decks** | Every deck you save with **Save to My Decks**, plus any `.txt` decklist you put in the My Decks folder. Offline. |
| **EDHREC** | The average deck for any commander, in Average, Budget or Expensive versions and per theme (Tokens, Aristocrats...). With no commander typed, the top commanders of the week, month or year, by colour. |
| **Archidekt** | Search public decks by name, format, colours (exactly / including / at most), power bracket and sort order, with more results on demand. |
| **MTGGoldfish** | The current metagame for Standard, Modern, Pioneer, Pauper, Legacy, Vintage, Premodern and more, with meta share. |
| **MTGTop8** | Top 8 decks from the latest tournaments of a format. |
| **Link or paste** | A deck link from Archidekt, Moxfield, MTGGoldfish, MTGTop8, TappedOut or Deckstats, or any decklist you copied. |

Decks are listed on the left, the chosen decklist in the middle, and on the right the
deck's name, notes and warnings above a large card preview and an upright mana curve.
The preview shows the card count (and whether a Commander deck has 100 cards), types,
mana curve, colours, an approximate price, and warnings for cards outside the
commander's colour identity, cards only printed as Universes Beyond, Un-cards and names
that weren't found. Click a card name to see it. From there: **Send to Scrape**,
**Download images**, **Copy list**, **Save .txt…** or **Save to My Decks**.

Sites are fetched at a gentle pace and cached for a while. If a site refuses automated
access, open the deck in your browser, use its export or copy option, and paste.

![The Options tab](docs/screenshot-options.png)

### The Issues tab

Anything Scrybe couldn't do perfectly is listed here: problems in red (card not found,
download failed) and notes in grey (a fallback printing was used, a name was corrected,
a basic land art had to repeat). The list can be copied or saved as CSV.

![The Issues tab](docs/screenshot-issues.png)

*Screenshots are from the Linux build; on Windows the app uses the native window style.*

## Printing proxies

![The Printing tab](docs/screenshot-printing.png)

The **Printing** tab takes the deck you just downloaded (with its quantities, so
`4 Lightning Bolt` prints four) or any folder of card images, and arranges them on sheets.

- **Print from**: any deck folder in your Scrybe download location (newest first), or
  any other folder of card images.
- **Cards**: tick or untick cards, change copies, choose tokens and back faces, sort, and
  start on a later slot to finish a part-used sheet.
- **Fill the last sheet** (on by default): empty slots on the final sheet get the deck's
  own basic lands, random basic lands spread evenly, tokens from the deck's Tokens
  folder, or a card you choose, repeated. A set of basic land arts is downloaded with
  your first deck. With filling off, Scrybe warns you before printing a sheet with
  empty slots.
- **Layout**: paper size and orientation, margins, gaps, columns and rows, card size,
  scale, alignment and a nudge for printers that print off-centre. Save any layout as
  your own preset.
- **Marks & extras**: cut marks in the empty margins only (by default thin 0.1 mm lines
  from each card edge to the paper edge; length, gap, thickness and colour adjustable),
  filled card corners so neighbouring cards meet cleanly, sideways cards turned to fit,
  and a sheet label (deck name and sheet number) in the bottom margin.
- **Printer & output**: save a PDF, save each sheet as a PNG or JPG, or print:
  ask before each sheet ("Print / Skip / Print the rest / Stop") or send them all.
  **Printer settings…** opens your printer's own settings window (borderless, photo
  paper, quality) and Scrybe remembers what you chose. Paper and media type can also be
  picked from the driver's own lists. On Linux, printing goes through CUPS (the `lp`
  command); sheet images need `pdftoppm` (poppler-utils) and card previews ImageMagick,
  both usually installed already.

### Presets

| Preset | What it does |
|---|---|
| **Brother DCP-T520W - A4 borderless** (default) | A4, 16 mm margins top and bottom, 15 mm left and right, no gaps, 3 × 3, grid fitted and centred, using the page size the printer driver reports. Made for A4 borderless printing on thick inkjet photo paper. |
| Exact 63 × 88 mm - A4 / Letter / A3 / A4 landscape | True card size, centred. Use the calibration sheet first. |
| Exact 63 × 88 mm - A4, 2 mm gaps | Gaps between cards, so each one can be cut on its own. |

### Calibration

For exact-size printing, use **Printer & output → Print calibration sheet** (or save it
as a PDF). Measure its two ruler lines, type the measurements in, and press **Apply**.
Scrybe works out your printer's scale across and down and sets it for you.

## How a printing is chosen

Each printing gets a "weirdness score" from Scryfall's card data: 0 is a completely
normal card. Points are added for a non-English language, a missing scan, digital-only,
non-game layouts, retired art, textless, a non-standard set type (promo, Secret Lair,
Un-set, memorabilia...), a non-black/white border, full art, promo flags, alternate-art
variations, timeshifted or retro frames, showcase/extended/borderless/etched frame
effects, and Universes Beyond art on basic lands.

Universes Beyond and Dungeons & Dragons printings are kept apart: with a filter on, an
in-universe printing always wins over a crossover one.

Printings are then ranked by: English first → in-universe → lowest score → (Normal
Fullart: full art or borderless first) → art preference (newest
modern frame by default, or original printing, or classic old border). The full rules
are in `score_card()` and `rank_key()` in [`scrybe.py`](scrybe.py).

## Building from source

Requires Python 3.9 or newer with Tkinter (Windows: tick **Add python.exe to PATH** in the
installer; Debian/Ubuntu: `sudo apt install python3-tk`).

```bat
:: Windows: run without building, or build Scrybe.exe into the dist folder
python scrybe.py
build.bat
```

```bash
# Linux: run without building, or build dist/Scrybe
python3 scrybe.py
./build.sh
```

Both scripts install [PyInstaller](https://pyinstaller.org) and build a single-file app
with the shipped decks inside. Every [GitHub release](../../releases) also builds and
attaches the Windows and Linux apps automatically
(see [`.github/workflows/build.yml`](.github/workflows/build.yml)).

### Tests

```bash
python tests/test_parser.py    # decklist formats and name matching
python tests/test_retry.py     # timeout requeue for downloads and lookups (offline)
python tests/test_printing.py  # sheet layout, cut marks, PNG decoding, PDF output
python tests/test_filters.py   # Normal / Normal Fullart / off picks (offline)
python tests/test_decks.py     # the shipped decks and My Decks (offline)
python tests/test_windows.py   # Windows only: drawing, printer driver, a print-to-PDF job
```

The GitHub build runs `test_windows.py` on a real Windows machine before building the
`.exe`. `tests/decks/` holds sample lists used for manual end-to-end checks.

## Where it keeps things

Settings, cached card data, basic lands for filling sheets and your saved decks
(`My Decks`) live in `%LOCALAPPDATA%\AdromedarysScrybe` on Windows and
`~/.local/share/AdromedarysScrybe` on Linux. Delete that folder to reset everything
(copy `My Decks` out first).

## Credits and legal

Created by **Adromedary**.

Card data and images are provided by [Scryfall](https://scryfall.com) through its
[public API](https://scryfall.com/docs/api). Scrybe identifies itself to Scryfall and
stays within its rate limits.

Adromedary's Scrybe is unofficial Fan Content permitted under the
[Wizards of the Coast Fan Content Policy](https://company.wizards.com/en/legal/fancontentpolicy).
Not approved or endorsed by Wizards of the Coast or Scryfall. Portions of the materials
used are property of Wizards of the Coast. ©Wizards of the Coast LLC.

The code is released under the [MIT License](LICENSE).
