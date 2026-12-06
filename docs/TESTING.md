# Run the public regression tests

Use the Windows 11 x64 / CPython 3.14 environment created in the [installation guide](INSTALL.md). From the source root, open PowerShell and run the following.

```powershell
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install --require-hashes --only-binary=:all: -r .\sonictax\requirements-public-tests-win-x64.txt
& $python -m pip check
Push-Location .\sonictax
try { & $python -B -m pytest -p no:cacheprovider } finally { Pop-Location }
```

The tests create temporary data, use invented transactions and test the included fictional Flex walkthrough. They cover source parsing, share matching, FX, interest, selected options and share aggregation, capital reporting, tax credit calculations and PDF/CSV output. They run without IBKR access or an existing SonicTax installation. The test suite suppresses live fetching of the HMRC fund list. The fixture-specific numbers describe the example and do not establish the correctness of a private tax calculation.

The [GitHub Actions workflow](../.github/workflows/public-regression.yml) runs this synthetic suite on a Windows x64 runner. GitHub hosts that runner separately from the Windows 11 desktop environment used for release testing. Only commit synthetic data.

On a managed computer, set `TEMP` and `TMP` to a writable disposable location before running the tests.
