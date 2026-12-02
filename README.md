# FMPYTHONSCOUT

A fast, lightweight, self-contained **Football Manager 27** scouting & player database analyzer with a native Qt6 desktop interface.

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

1. Download and extract the latest release archive (or clone this repository).
2. Double-click **`app.py`** (or run `python app.py` in a terminal).
3. On first launch, `app.py` automatically creates an isolated `logic/.venv` environment, installs `fmsave` and `PySide6-Essentials`, and opens the built-in **Setup Wizard** to auto-detect your Football Manager 27 saves, exports, optional BepInEx 1-column UID view, and facepack folder.
4. Pick any `.fm` save from the top dropdown to begin scouting.

## Key Features

- **Direct `.fm` Save Analysis:** Reads players, attributes, hidden personality traits, contracts, minimum release clauses, wages, values, and season stats directly from FM27 saves with zero in-game slowdown.
- **FM27 Positional & 79-Role Rating Engine (DWRS):** Empirical attribute curves, 10 positional groups, 79 IP/OOP roles, customizable position weights, per-role tilts, and development probability (`Dev%` / `GADev%` / `Proj CA`).
- **True Virtual Scrolling & Low Memory:** Smoothly browses 150k+ players with instant multi-column sorting, inline column filters, Quick & Advanced Filters, and a zero-leak native Player Profile drawer.
- **In-Game Export Filtering:** Built-in 6-step visual BepInEx guide + bundled 1-column Unique ID view (`logic/views/FOREXPORTPLAYERDATABASEUIDONLY.fmf`) to filter saves by in-game realistic transfer/loan interest.
- **Built-in Updater:** One-click GitHub app updates and PyPI library upgrades (`fmsave`, `PySide6-Essentials`) that preserve all your local configs, profiles, saves, and exports.
