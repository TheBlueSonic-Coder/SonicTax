# Changelog

## v0.1.3

- Added built-in annual liability policies for 2023/24 through 2026/27 and Self Assessment mappings through 2025/26.
- Added confirmation-based recovery for local policy overrides.
- Separated taxed and untaxed UK interest and improved Gift Aid and relief-at-source pension calculations.

## v0.1.2

- SonicTax opens on Import IBKR statements.
- The UK tax year picker starts empty in a new investor store and lists years present in imported statement dates, including partial years.
- Added GPL-3.0-only copyright notices, licence information in the app and the full published licence in the source ZIP.

## v0.1.1

- Added double-click installation and startup on Windows 11 x64 with CPython 3.14.
- The investor and fictional demo launchers use separate folders and ports. Each opens the browser after its own server responds.
- Updated installation, troubleshooting and backup instructions.

## v0.1.0

Initial SonicTax source release for UK individual investors using Interactive Brokers. Includes the local Activity Flex XML import, investment history and review tools, supported UK investment tax calculations, and supporting CSV and PDF outputs.

- Tested on Windows 11 x64 with standard CPython 3.14. Other platforms are unverified.
- Includes a fictional transfer-cost walkthrough and synthetic regression tests.
- See [calculation scope and known limitations](docs/CALCULATIONS.md) and [data storage and privacy](docs/PRIVACY.md).
