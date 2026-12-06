# Import Interactive Brokers Activity Flex XML

## Create a query in Client Portal

1. Sign in to IBKR Client Portal. Open **Performance & Reports → Flex Queries** and add an **Activity Flex Query**. Give it a name you will recognise.
2. Select **Trades**, **Cash Transactions** and **Corporate Actions**. These three sections are required by the importer, including when a selected period has no events in one of them. Choose trade executions rather than order or summary rows. Retain the complete available fields in the selected sections.
3. Add **Account Information**, **Transfers**, **Open Positions** and **Conversion Rates** when available. These can supply account context, custody movements, holding evidence and reference FX. **Statement of Funds** can supply supporting context. SonicTax does not import it as a second cash ledger. Select only the sections named in steps 2 and 3, because the importer rejects unrecognised sections.
4. Set the output to **XML**. Retain account identifiers, statement period, event identifiers and detail levels, unmodified dates and times, original currencies and amounts, instrument identifiers and descriptions, commission and commission currency, and original or correction references. Save the query.
5. Run it for every relevant account and period. Retain the original files. For shares, include the history needed to establish the pool and coverage through the 30-day window after the last disposal you want to finalise. For example, coverage through 5 May 2025 provides a full 30 days after 5 April 2025. For history outside IBKR, retain independent acquisition and transfer records.

[IBKR Client Portal reporting guide](https://www.interactivebrokers.com/campus/trading-lessons/client-portal-reporting/) · [Flex Query output formats](https://www.interactivebrokers.com/campus/glossary-terms/flex-query-output-format/)

## Load the file in SonicTax

1. In **Import**, select the original XML and wait for the import result. Keep the original XML privately if the application reports missing sections or a malformed record. Update the query in IBKR and regenerate the statement where necessary.
2. Open **Set up investor information**. Review the taxable accounts, ownership and capacity, your residence, and the starting date and opening holdings. Mark an empty opening history only if it is correct. Use the review tools for transfers and changes of account, and provide known acquisition costs where required.
3. Choose a tax year and FX method. In **Results & Review**, calculate or refresh the year. Use the review links for source conflicts, missing fees, corporate actions and other requirements. Later imports can change provisional figures.
4. Use **Export** to check reporting qualifications, eligible annual figures and any foreign tax credit choices before downloading your workings.

The app uses the XML you provide. This workflow uses no IBKR Flex Web Service token, API key or broker login inside SonicTax. Start with the [fictional walkthrough](../sonictax/sonictax_static/demo/transfer-demo-walkthrough.md) if you want to try the import without using an account statement.
