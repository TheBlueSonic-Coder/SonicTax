# Install and start SonicTax

## Requirements

Use Windows 11 x64, standard 64-bit CPython 3.14, PowerShell and a web browser. Download and extract the SonicTax source release into a local folder. The Windows dependency lock covers CPython 3.14 and is validated on this platform. macOS, Linux and Windows on Arm have no validated installation procedure in this release.

From the root of the extracted source, run the following in PowerShell.

```powershell
py -3.14 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install --require-hashes --only-binary=:all: -r .\sonictax\requirements-sonictax-win-x64.txt
& $python -m pip check
```

If Python is installed without the Windows Python manager, use the full path to your CPython 3.14 executable for the first line. Installation downloads the dependencies from your package index. For an offline install, prepare the same locked wheels on a connected Windows x64 CPython 3.14 machine with `pip download --require-hashes --only-binary=:all: -r <requirements-file> --dest <wheelhouse>` and add `--no-index --find-links <wheelhouse>` to the install command on the offline computer.

## Start with the fictional demo

Use a new empty folder for the demo. The commands put it beside your normal per-user data and use a separate local port.

```powershell
$demoStore = Join-Path $env:LOCALAPPDATA 'SonicTaxDemo'
& $python -B .\sonictax\run_sonictax.py --data-directory $demoStore --port 8530 --initialize
```

Open [SonicTax on this computer](http://127.0.0.1:8530/) and use the [fictional transfer walkthrough](../sonictax/sonictax_static/demo/transfer-demo-walkthrough.md). Keep the PowerShell window open while using SonicTax. Press Ctrl+C to stop it. For a later launch of that store, omit `--initialize`. If the demo store exists from an earlier run, reopen it or choose a different empty folder.

## Start your own investor store

After stopping the demo, choose a separate local folder. For example, use `$investorStore = Join-Path $env:LOCALAPPDATA 'SonicTaxInvestor'` and run the same command with `--data-directory $investorStore`. Use `--initialize` only for an empty store, then omit it on later launches. Use a different free port if you need to have both stores open at once. Keep a single SonicTax process per store.

## Back up and update

Shut down SonicTax and back up the entire investor folder before updating. Extract the new app into a separate program folder and install its locked requirements. Test the new version against a private copy of your store before pointing it at the original. Keep the previous program and untouched backup together in case you need to roll back. Retain backups on storage you control.
