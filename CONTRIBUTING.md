# Contributing to SonicTax

> **Use fictional data only. Public issues, pull requests, comments and CI logs are public. Never submit personal financial information.**

Leave real IBKR Flex files, account and transaction references, investor databases, tax reports, balances, screenshots, access tokens and personal filesystem paths off GitHub. Build a new fictional example if the bundled [demo](sonictax/sonictax_static/demo/transfer-demo-walkthrough.md) does not cover the scenario. Changing a real account number or removing a name from a statement is insufficient because dates, instruments and amounts can still identify an investor.

## Report a problem

Search existing issues. For a reproducible bug, include the release version, operating system and Python version, the steps using fictional inputs, and the expected and observed results. For a tax calculation issue, include the tax year, a worked example and links to the applicable guidance. Use [private vulnerability reporting](SECURITY.md) for security issues. Public issues cannot provide advice on an individual tax return.

## Send a change

1. Keep the pull request focused. Describe the behavior change and how you checked it.
2. Use the [public test setup](docs/TESTING.md). Run tests on Windows x64 with standard CPython 3.14 if you can. Say which platform you tested.
3. Add a synthetic regression when a change affects calculation, import or evidence handling. Keep original source values exact and use Decimal for amounts.
4. Review diffs, attachments and generated output for private information and third-party material before publishing. Contributions to SonicTax-owned material use the repository's [GPL-3.0-only licence](LICENSE). Include only material you have the rights to contribute.
