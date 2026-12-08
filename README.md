# SonicTax

[![Website](https://img.shields.io/badge/Website-SonicTax-orange)](https://sonictax.bluesonichd.co.uk)

**v0.1.4** · [Release notes](CHANGELOG.md) · [GPL-3.0-only](LICENSE)

SonicTax is a local UK investment tax calculator for individual investors using Interactive Brokers (IBKR). Import Activity Flex XML, review any missing or ambiguous evidence, and prepare investment income and capital gains workings for Self Assessment.

## Why SonicTax ?

I quickly discovered my investment and trading history was complicated and unable to find other CGT calculators that covered all my situations.
Moving from  Google Sheets with complex JavaScript's to developing a full Python and SQLite then finally adding a front end GUI we are now here.

Contributors are welcome! if you find a bug, have features / ideas, please open an [issue](https://github.com/TheBlueSonic-Coder/SonicTax/issues) or **pull request**

## Quick Start — Windows

1. [**Download SonicTax v0.1.4 (ZIP)**](https://github.com/TheBlueSonic-Coder/SonicTax/releases/download/v0.1.4/SonicTax-v0.1.4.zip) and select **Extract All**.
2. Install [Python 3.14 (64-bit)](https://www.python.org/downloads/windows/) if needed.
3. Double-click **Install SonicTax.cmd**.
4. Double-click **Start Demo.cmd** to explore SonicTax with fictional data, or **Start SonicTax.cmd** to use your own investor store.

See the [full installation guide](docs/INSTALL.md) for further information.

Mac users can try the [macOS command-line setup (untested)](docs/INSTALL.md#macos-command-line-setup-untested).

## SonicTax v0.1.3 demo

This 44-second walkthrough uses fictional IBKR Flex data to show the import, Results & Review, and how to export and preview the supporting capital gains computation PDF.

https://github.com/user-attachments/assets/0cd4e6b8-6a14-4563-8b5a-157efa446beb

## What it covers

- Ordinary share disposals using same-day matching, qualifying acquisitions in the following 30 days and the Section 104 pool.
- Supported purchased and written options and futures, including evidenced exercises, assignments and expiries where the relevant lifecycle is supported.
- Supported splits, mergers, share distributions, transfers and other corporate actions with review where the source or UK treatment needs confirmation.
- Investment income, including dividends, payments in lieu, interest, reviewed excess reportable income and supported Treasury bill discount income.
- Foreign withholding, reviewed foreign tax credit relief, and annual liability estimates with eligible personal inputs.
- Downloads for supporting capital gains computations, disposal schedules, tax summaries and mapped SA108/SA106 figures where the selected year's policy and evidence support them.

The app displays provisional or unavailable figures where coverage, classification, treatment or reporting information is unresolved. See [calculation scope and limitations](docs/CALCULATIONS.md) before using figures for a return.

## Installation and updates

Tested on Windows 11 x64 with standard 64-bit CPython 3.14. macOS, Linux and Windows on Arm are unverified.

**Already using SonicTax?** Install the new release in a separate program folder, then reopen the same investor store. SonicTax reuses the broker statements you already imported, along with your saved reviews and settings. You can continue without reimporting those statements.

Follow the [fictional transfer walkthrough](sonictax/sonictax_static/demo/transfer-demo-walkthrough.md) to try the demo, or see the [IBKR Activity Flex Query guide](docs/IBKR-FLEX.md) for importing new statements.

Read [data storage and privacy](docs/PRIVACY.md) before sharing any output. See [running the regression tests](docs/TESTING.md) and [third-party notices](THIRD-PARTY-NOTICES.md) for technical details.

Report bugs and ask project questions in [GitHub Issues](https://github.com/TheBlueSonic-Coder/SonicTax/issues). See the [contribution guidance](CONTRIBUTING.md) and use fictional data in public reports. Follow the [security reporting policy](SECURITY.md) for vulnerabilities.

## Future planned updates

Adding support for more brokers, first to be Trading 212.

## Licence

Copyright © 2026 the SonicTax contributors. Original SonicTax source includes Copyright (C) 2026 TheBlueSonic-Coder. SonicTax-owned source code, original artwork and documentation are available under the GNU General Public License version 3 only (GPL-3.0-only). See the full [licence](LICENSE), the [copyright notice](COPYRIGHT.md) and the [GNU licence page](https://www.gnu.org/licenses/gpl-3.0.html). The bundled fonts and government source information retain the separate terms described in the [third-party notices](THIRD-PARTY-NOTICES.md).

## Using the figures

SonicTax is a calculation and evidence-organising tool. It provides information for checking investment tax figures and does not give personal tax, legal or investment advice, file your return, or determine your final liability. Check current HMRC guidance, the underlying records, your reporting basis and the figures you submit. Seek qualified advice where your circumstances or a transaction's UK treatment are uncertain.

SonicTax is independent of Interactive Brokers and HM Revenue & Customs.
