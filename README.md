# FMPYTHONSCOUT

A fast, lightweight, self-contained **Football Manager 27** scouting & player database analyzer with a native Qt6 desktop interface — packaged in a single **~4.9 MB** download.

![FMPYTHONSCOUT Main Player Table](docs/screenshots/main_table.png)

## Requirements

To run FMPYTHONSCOUT, you need **Python 3.11 or newer** installed on your computer.

Download Python from the official website: https://www.python.org/downloads/

> **IMPORTANT — READ BEFORE INSTALLING PYTHON!**
>
> Make sure while installing Python that you check:
>
> **`[✓] Add python.exe to PATH`**
>
> At the bottom of the Python installer's very first screen (on Windows), tick **"Add python.exe to PATH"** before clicking **Install Now** — and keep `pip` enabled (enabled by default). Without **"Add python.exe to PATH"** checked, Windows will not recognize `python` when you run `app.py`.

## Quick Start

1. Download and extract the latest release archive from **Releases** (or clone this repository).
2. Double-click **`app.py`** (or run `python app.py` in a terminal).
3. On first launch, `app.py` automatically creates an isolated `logic/.venv` environment, installs `fmsave` and `PySide6-Essentials`, and opens the built-in **Setup Wizard** to auto-detect your Football Manager 27 saves, exports, optional BepInEx 1-column UID view, and facepack folder.
4. Pick any `.fm` save from the top dropdown to begin scouting.

## Key Features

- **Direct `.fm` Save Analysis:** Reads players, attributes, hidden personality traits, contracts, minimum release clauses, wages, values, and season stats directly from FM27 saves in under 5 seconds with zero in-game slowdown.
- **FM27 Positional & 79-Role Rating Engine (DWRS):** Customizable 1–20 attribute curves, 10 generalized positional groups, all 79 In-Possession & Out-of-Possession roles, custom position weights, per-role tilts, and development probability (`Dev%` / `GADev%` / `Proj CA`).
- **Ultra-Lightweight & Instant:** Uses **0% CPU and 0% disk while idle** and stays tiny in RAM even on massive databases, with true virtual scrolling across 150k+ players, inline column filters, Quick & Advanced Filters, and a zero-leak native Player Profile panel.
- **In-Game Export Filtering:** Fully compatible with **BepInEx** in-game player database exports to filter saves by realistic transfer/loan interest, including a built-in 6-step visual guide and bundled 1-column Unique ID view (`logic/views/FOREXPORTPLAYERDATABASEUIDONLY.fmf`).
- **Built-in Updater:** One-click GitHub app updates and PyPI library upgrades (`fmsave`, `PySide6-Essentials`) while preserving all local configs, profiles, saves, and exports.

## Screenshots

### Player Profile Side Panel
Click any player row to inspect positional ratings, FM-sorted attributes, hidden traits, release clause, wages, and all 79 role ratings instantly.

![Player Profile Drawer](docs/screenshots/player_drawer.png)

### Quick & Advanced Filters
Filter by age, CA/PA/Dev%, value, wage, release clause (`Min–Max` or `Has / No Release Clause`), contract expiry, loans, preferred foot, homegrown, EU/EEA status, special skills, and every visible or hidden attribute — with a live active-filter summary bar.

![Quick and Advanced Filters](docs/screenshots/quick_filters.png)

### Customizable Position Weights & 79 Role Tilts
Fine-tune attribute weights across all 10 positional groups or individual tilts across all 79 roles, with gold indicators highlighting modified roles and exact deltas.

![Position Weights and Role Tilts](docs/screenshots/settings_weights.png)

### Interactive 1–20 Attribute Curves
Drag points directly or pick curve presets to customize how each attribute scales from 1 to 20 for outfielders and goalkeepers.

![Interactive 1-20 Attribute Curves](docs/screenshots/settings_curves.png)

### Built-In 6-Step BepInEx Visual Export Guide
Includes an interactive 6-slide annotated walkthrough (with fullscreen zoom) and one-click installation of the bundled 1-column Unique ID view.

![Built-In 6-Step BepInEx Visual Guide](docs/screenshots/setup_guide.png)

