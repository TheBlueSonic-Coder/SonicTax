# SonicTax

**v0.1.1** · [Release notes](CHANGELOG.md) · [GPL-3.0-only](LICENSE)

SonicTax is a local UK investment tax calculator for individual investors using Interactive Brokers (IBKR). Import Activity Flex XML, review any missing or ambiguous evidence, and prepare investment income and capital gains workings for Self Assessment.

## What it covers

- Ordinary share disposals using same-day matching, qualifying acquisitions in the following 30 days and the Section 104 pool.
- Supported purchased and written options and futures, including evidenced exercises, assignments and expiries where the relevant lifecycle is supported.
- Supported splits, mergers, share distributions, transfers and other corporate actions with review where the source or UK treatment needs confirmation.
- Investment income, including dividends, payments in lieu, interest, reviewed excess reportable income and supported Treasury bill discount income.
- Foreign withholding, reviewed foreign tax credit relief, and annual liability estimates with eligible personal inputs.
- Downloads for supporting capital gains computations, disposal schedules, tax summaries and mapped SA108/SA106 figures where the selected year's policy and evidence support them.

The app displays provisional or unavailable figures where coverage, classification, treatment or reporting information is unresolved. See [calculation scope and limitations](docs/CALCULATIONS.md) before using figures for a return.

## Install and try it

Tested on Windows 11 x64 with standard 64-bit CPython 3.14. macOS, Linux and Windows on Arm are unverified.

1. Download the source ZIP and extract the whole folder. Install 64-bit Python 3.14 if needed.
2. Double-click **Install SonicTax.cmd**. It creates the local Python environment and installs the locked dependencies.
3. Double-click **Start Demo.cmd** to open a separate fictional demo store in your browser. Follow the [fictional transfer walkthrough](sonictax/sonictax_static/demo/transfer-demo-walkthrough.md).
4. Double-click **Start SonicTax.cmd** to use your investor store. Follow the [IBKR Activity Flex Query guide](docs/IBKR-FLEX.md) to import your statements.

The [installation guide](docs/INSTALL.md) covers Python setup, manual commands, troubleshooting and updates.

Read [data storage and privacy](docs/PRIVACY.md) before sharing any output. See [running the regression tests](docs/TESTING.md) and [third-party notices](THIRD-PARTY-NOTICES.md) for technical details.

See [contribution guidance](CONTRIBUTING.md) for public reports and [security reporting](SECURITY.md) for vulnerabilities. Use fictional data in reports and contributions.

## Licence

Copyright © 2026 the SonicTax contributors. SonicTax-owned source code, original artwork and documentation are available under the [GNU General Public License, version 3 only](LICENSE). The bundled fonts and government source information retain the separate terms described in the [third-party notices](THIRD-PARTY-NOTICES.md).

## Using the figures

SonicTax is a calculation and evidence-organising tool. It provides information for checking investment tax figures and does not give personal tax, legal or investment advice, file your return, or determine your final liability. Check current HMRC guidance, the underlying records, your reporting basis and the figures you submit. Seek qualified advice where your circumstances or a transaction's UK treatment are uncertain.

SonicTax is independent of Interactive Brokers and HM Revenue & Customs.
