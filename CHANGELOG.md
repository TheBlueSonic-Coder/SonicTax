# Changelog

## v0.1.5

### Offline Treasury bill evidence

- The bundled Treasury Fiscal Data catalogue supplies original auction terms for supported bills without making network requests. Reviewed TreasuryDirect documents and manual issuer evidence remain available.
- The deeply discounted securities (DDS) screen now uses complete calendar months plus any remaining part of a month. Versions v0.1.0–v0.1.4 used elapsed days. Near the threshold, this could include a redemption incorrectly as DDS savings income or leave a qualifying bill unresolved. [ITTOIA 2005 section 430](https://www.legislation.gov.uk/ukpga/2005/5/section/430).
- Recalculation retests previously saved Treasury bill reviews. Cases that fail the corrected original-issue discount test stay in review for the applicable treatment. If you relied on an affected calculation or tax export, recalculate the relevant year and review the earlier figures. The tax effect depends on the applicable treatment and your other tax inputs.

- **Treasury review rollback.** If you save a Treasury Fiscal Data bill review in v0.1.5 or later, restore the full pre-upgrade investor backup before opening the store in v0.1.4. Keep the newer investor folder separately so you can return to it with a compatible version. [Upgrade and restore guide](docs/INSTALL.md#treasury-review-rollback).

## v0.1.4

## Annual policies and SonicPolicy

- SonicTax now loads approved annual policies from one versioned catalogue. Superseded revisions remain available for audit and rollback. **Settings → Tax-year policies** shows the current revision and any qualification.
- Use **SonicPolicy** to validate and install a reviewed policy update, inspect its revision history, or roll back. Policy-only updates can be installed independently of an application release.
- **When upgrading, keep your previous program folder.** Back up your investor folder, extract the new release into a separate program folder, and install its dependencies. Before first launch, run `.\sonictax\SonicPolicy.cmd upgrade 'C:\path\to\previous SonicTax'` from the new folder. This carries forward separately installed policies, review history and deliberate local selections. [Installation and upgrade guide](https://github.com/TheBlueSonic-Coder/SonicTax/blob/v0.1.4/docs/INSTALL.md)

## Calculation and reporting scope

This release includes liability and Self Assessment reporting policies for 2023/24–2025/26. It includes a qualified 2026/27 liability estimate. Standard 2026/27 Self Assessment reporting in SonicTax awaits verification of the applicable HMRC forms. The 2027/28 liability model is outside this release. [Calculation scope](https://github.com/TheBlueSonic-Coder/SonicTax/blob/v0.1.4/docs/CALCULATIONS.md)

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
