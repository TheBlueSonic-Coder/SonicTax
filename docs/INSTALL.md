# Install and start SonicTax

## Windows 11 x64

Use Windows 11 x64, standard 64-bit CPython 3.14 and a web browser. macOS, Linux and Windows on Arm are unverified.

1. Download the source ZIP for this release and use **Extract All** to put the entire release in a folder you can write to, such as a folder in Documents.
2. If needed, install [Python 3.14 for Windows](https://www.python.org/downloads/windows/). Choose the standard **Windows installer (64-bit)** for Python 3.14 and tick **Add Python to PATH** if the installer offers it. If you use Python Install Manager, install the standard 64-bit 3.14 runtime.
3. Double-click **Install SonicTax.cmd** in the extracted folder. Keep the window open while it creates `.venv` and downloads the locked dependencies. It verifies the wheel hashes and checks that installed dependency versions are compatible. If the script reports a problem, the window shows the error. Internet access is needed during installation.
4. Double-click **Start Demo.cmd**. SonicTax opens your browser once the demo server is ready. In **Import**, download the sample Flex statement and use the [fictional transfer walkthrough](../sonictax/sonictax_static/demo/transfer-demo-walkthrough.md).
5. Double-click **Start SonicTax.cmd** when you want to use your own investor store. Follow the [IBKR configuration and import guide](IBKR-FLEX.md).

Keep each SonicTax command window open while using its browser tab. To stop that copy, select its command window and press **Ctrl+C**. Press **Y** if Windows asks whether to stop the batch job. Closing a browser tab leaves the server running.

| Launcher | Data folder under `%LOCALAPPDATA%` | Local address |
| --- | --- | --- |
| Start SonicTax.cmd | `SonicTaxInvestor` | `http://127.0.0.1:8531/` |
| Start Demo.cmd | `SonicTaxDemo` | `http://127.0.0.1:8530/` |

Each launcher creates a database in a new or empty store and reopens compatible stores in place. If the data folder contains files but lacks a database, SonicTax stops with a message. If a port is occupied, use the existing browser tab if it belongs to the intended SonicTax session. Otherwise, stop the program using that port or choose another port with the manual command below. Both servers listen only on your computer.

## Manual installation and startup

Open PowerShell in the extracted folder. If the Python launcher is unavailable, substitute the full path to your standard 64-bit CPython 3.14 executable for `py -3.14`.

```powershell
py -3.14 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -I -m pip --isolated install --require-hashes --only-binary=:all: --force-reinstall -r .\sonictax\requirements-sonictax-win-x64.txt
& $python -I -m pip --isolated check
& $python -E -s -B .\sonictax\start_windows.py demo
```

For an offline setup, prepare the same locked wheels on a connected Windows x64 CPython 3.14 computer using `pip download --require-hashes --only-binary=:all: -r <requirements-file> --dest <wheelhouse>`. Add `--no-index --find-links <wheelhouse>` to the manual install command on the offline computer.

Use `investor` in place of `demo` for your own store. Add `--port 8532` to use another free local port. If you chose a different investor folder in an earlier release, use its full path with `--data-directory 'C:\Path To\Your Investor Store'`. Use this option only for the investor launcher. The demo always uses its dedicated folder.

## macOS command-line setup (untested)

> [!NOTE]
> SonicTax targets Windows 11 x64. The macOS steps are experimental. The Python dependencies resolve to macOS wheels for both Apple Silicon and Intel, but the application has not been run on a Mac. Start with the fictional demo.

1. Install standard [Python 3.14 for macOS](https://www.python.org/downloads/macos/). Choose the macOS installer for a **3.14** release. If Terminal cannot find `python3.14` after installation, close and reopen Terminal.
2. Download the [v0.1.5 source ZIP](https://github.com/TheBlueSonic-Coder/SonicTax/releases/download/v0.1.5/SonicTax-v0.1.5.zip) and extract it. In Terminal, run the commands below. Adjust the `cd` path if you extracted it somewhere other than Downloads.

```bash
cd "$HOME/Downloads/SonicTax-v0.1.5"
python3.14 --version
python3.14 -m venv .venv
./.venv/bin/python -m pip install --only-binary=:all: 'nicegui==4.0.0' 'reportlab==4.4.9'
./.venv/bin/python -m pip check
```

This uses the NiceGUI and ReportLab versions from this release and lets pip choose the matching macOS dependencies. The Windows dependency lock is specific to Windows x64.

### Try the fictional demo

From the extracted program folder in Terminal, run this once to create a fresh demo store.

```bash
./.venv/bin/python -B ./sonictax/run_sonictax.py \
  --data-directory "$HOME/Library/Application Support/SonicTaxDemo" \
  --port 8530 --initialize
```

Once SonicTax starts, open [the demo in your browser](http://127.0.0.1:8530/). In **Import**, download the sample statement and follow the [fictional transfer walkthrough](../sonictax/sonictax_static/demo/transfer-demo-walkthrough.md). Keep Terminal open while using the app. Press **Control+C** in Terminal to stop it. On later launches, omit `--initialize` to reopen the same demo store.

### Use your own investor store

When you are ready to use your own statements, run this command once to create a separate investor store.

```bash
./.venv/bin/python -B ./sonictax/run_sonictax.py \
  --data-directory "$HOME/Library/Application Support/SonicTax" \
  --port 8531 --initialize
```

Open [your investor store in the browser](http://127.0.0.1:8531/). On later launches, omit `--initialize`. Reopening the same store preserves the broker statements already imported. Before using a newer release with an existing store, stop SonicTax and make a verified backup of the entire store folder.

## Back up and update on Windows

1. Stop SonicTax and copy the entire investor folder to a separate local backup location. Keep the previous program folder so you can return to it if needed.
2. Extract the new release into a separate program folder and run **Install SonicTax.cmd** there. Installation touches the program's Python environment only.
3. Carry your annual policies forward as described below, then start the new release. For a supported older database schema, the launcher first saves a verified copy to a sibling folder named after the store with `-upgrade-backups` appended. The command window shows the exact backup path. SonicTax stops if verification fails. Keep backups on storage you control.
4. To restore, close SonicTax, move the current investor folder aside and copy the whole verified backup into a new folder at the original store location. Use the previous compatible program version with the restored store. Keep both copies until you have checked your imports, reviews and settings.

See [data storage and privacy](PRIVACY.md) before sharing output or filing a public report.

### Treasury review rollback

If you save a Treasury Fiscal Data bill review in v0.1.5 or later, restore the full pre-upgrade investor backup before opening the store in v0.1.4. Keep the newer investor folder separately so you can return to it with a compatible version. Follow the restore steps above.

### Keep annual policy updates when upgrading

Keep the old program folder and extract the new release into a separate folder. After installing the new environment and before starting the new copy, run `.\sonictax\SonicPolicy.cmd upgrade 'C:\path\to\previous SonicTax'` from the new release folder on Windows. On macOS run `./.venv/bin/python -B ./sonictax/sonic_policy.py upgrade '/path/to/previous SonicTax'`. Use your actual previous program folder. The command carries forward published policy revisions and local selections. [SonicPolicy upgrade procedure](../sonictax/SONICPOLICY.md#carry-policies-forward-when-upgrading-sonictax).

## Annual tax policies

Reviewed annual policies are available on first launch. Use the year selector under **Settings → Tax-year policies** to check the active revision and any qualification. Use [SonicPolicy](../sonictax/SONICPOLICY.md) for reviewed policy updates and legacy recovery.
