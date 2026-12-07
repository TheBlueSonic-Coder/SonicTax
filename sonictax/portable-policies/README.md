# SonicTax portable annual policies

SonicTax includes each policy listed below on a fresh installation. Open
**Settings → Tax-year policies** to see availability for the selected year.

| Tax year | Liability definition | Self Assessment reporting definition |
| --- | --- | --- |
| 2023/24 | [Liability](2023-24/liability-2023-r1.json) | [Reporting](2023-24/reporting-2023-r1.json) |
| 2024/25 | [Liability](2024-25/liability-2024-r1.json) | [Reporting](2024-25/reporting-2024-r1.json) |
| 2025/26 | [Liability](2025-26/liability-2025-r1.json) | [Reporting](2025-26/reporting-2025-r1.json) |
| 2026/27 | [Liability](2026-27/liability-2026-r1.json) | Awaiting verified HMRC forms |

The 2026/27 liability estimate uses the enacted rates and the existing rounding
convention pending HMRC’s final standard calculation worksheet. Each file
uses the existing SonicTax portable JSON format and can be imported under
**Manage policies** in the guarded development installation.

The package files in [`cgt_matching/annual_policies`](../cgt_matching/annual_policies/)
are the canonical definitions. Each file here is a byte-for-byte copy for
distribution and import. Copy from the package directory when updating a
reviewed policy. The catalogue regression and standalone release exporter
check the complete inventory and reject differences.
