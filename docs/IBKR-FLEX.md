# Prepare an IBKR Activity Flex statement for SonicTax
[SonicTax Flex Query Setup - link external](https://sonictax.bluesonichd.co.uk/flex.html)

# *The base currency of you IBKR account must be in GBP*

Create an **Activity Flex Query** in Interactive Brokers Client Portal, download it as **XML**, then import the original file into SonicTax. Use a saved query to export each account and date range you need.

## 1. Create the Activity Flex Query

In IBKR Client Portal, open **Performance & Reports → Flex Queries**. The menu path may also appear as **Reporting → Flex Queries**. Under **Activity Flex Query**, select **+** and give it a name such as **SonicTax**. Leave symbol filters empty to include all activity for the accounts and dates you select. [IBKR Client Portal setup instructions](https://www.ibkrguides.com/clientportal/performanceandstatements/activityflex.htm)

## 2. Select the report sections

1. Account Information
2. Cash Transactions
3. Corporate Actions
4. Open Positions
5. Statement of Funds
6. Trades *
7. Transfers

![Activity Flex Query editor showing Trades, Cash Transactions and Corporate Actions selected along with optional sections](images/ibkr-flex/query-sections.png)

**Fields to select in Account Information**

![Account Information settings with Account ID, Account Alias, Model, Currency, Date Opened, Date Funded and Date Closed selected](images/ibkr-flex/account-information.png)

- Account ID
- Account Alias
- Model
- Currency
- Date Opened
- Date Funded
- Date Closed

**For all other sections**

click **Select All** : SonicTax will only import the fields it requires 

**Trades Section**

In **Trades**, select **Execution** under **Options**, then tick **Select All** for the fields. Execution rows supply the trades SonicTax uses for calculations.

![Trades settings with Execution and Select All checked](images/ibkr-flex/trade-executions.png)



## 3. Delivery and Gereral Configuration

| Setting | Choose |
| --- | --- |
| Format | **XML** |
| Date Format | `dd-MMM-yy` |
| Time Format | `HHmmss` |
| Date/Time Separator | **Single space** |
| Include Currency Rates? | **Yes** |
| Display Account Alias in Place of Account ID? | **No** |

**FX Rate to Base** is expressed relative to the IBKR account’s base currency. Keep the account currency in the export so the app can identify rates quoted to GBP. Review the FX method in SonicTax before using the results.

![General Configuration showing dd-MMM-yy, HHmmss, a single-space separator and Include Currency Rates set to Yes](images/ibkr-flex/general-configuration.png)

Select **Continue**, review the query and save it.

## 4. Run the query and save the original XML

1. Return to **Flex Queries** and select **Run** beside your saved query.
2. Choose the relevant account and date range, confirm **XML**, then download the result. If IBKR downloads a ZIP, extract the XML files before importing. [IBKR Client Portal download instructions](https://www.ibkrguides.com/clientportal/performanceandstatements/runflex.htm)
3. Repeat for the accounts and periods you need. (IBKR linits a custon date range to 365 days)  If older history spans several exports, use consecutive date ranges with no gaps. Keep the original XML files privately.

For share calculations, include the history needed to establish your opening pool and statement coverage through 30 days after the last disposal you want to finalise. For example, coverage through **5 May 2025** supplies the 30 days after a disposal on **5 April 2025**. Keep independent acquisition and transfer records for holdings from outside IBKR.

## 5. Import and review in SonicTax

1. Open **Import**, choose your original `.xml` files under **IBKR Flex XML statements** and select **Upload**. Check the result for each file. If SonicTax reports a missing section or an unsupported record, correct the query in IBKR and download fresh XML.
2. Open **Set up investor information** and check the accounts, ownership, residence, start date and opening holdings. Confirm an empty opening history only when it is correct. Review transfers and add any acquisition costs the app asks for.
3. Choose a tax year and FX method. In **Results & Review**, calculate or refresh the year and follow any review links. In **Export**, check reporting qualifications and eligible figures before downloading your workings.

> [!TIP]
> After updating SonicTax, reopen the same investor store to continue using your previously imported statements. Use **Import** when you have new or corrected XML.

SonicTax imports the files locally. The manual workflow requires no Flex Web Service token, API key or IBKR login inside the app. Keep account statements and import diagnostics out of GitHub issues. To practise, use the [fictional walkthrough](../sonictax/sonictax_static/demo/transfer-demo-walkthrough.md).

*Screenshots show the Interactive Brokers Client Portal settings used in the SonicTax site walkthrough.*
