# SonicPolicy

SonicPolicy is the offline maintenance utility for SonicTax annual policies. It uses the same application validators for liability and Self Assessment reporting. Open a PowerShell window in the folder containing `SonicPolicy.cmd` and run the commands below. Double-click the launcher to see the command list. On macOS, use the application's installed Python environment to run `python -B sonic_policy.py` with the same arguments.

The installation's `cgt_matching/annual_policies/` folder contains the authoritative definitions. The component's `.active.json` file selects an approved revision and records the review reference, file digest and any qualification. SonicPolicy writes this record when publishing, installing or rolling back an update. Each published JSON definition stays in the catalogue, including superseded revisions. The record captures the publication decision for the application owner.

## Add a new year or revise a published year

1. Check the target year's enacted rates or the applicable HMRC form and notes. Check that the tax calculation and reporting structure fit the supported model. The current liability model supports the established rules through 2026/27. A compatible reporting definition can be supplied independently.
2. To start a new year, copy a comparable existing policy into a separate working file. The example uses a 2025/26 reporting template. `2026` means 6 April 2026 to 5 April 2027. For a same-year correction, copy the current definition to a working file with File Explorer.

   ```powershell
   .\SonicPolicy.cmd copy .\cgt_matching\annual_policies\reporting-2025.json 2026 .\reporting-draft.json
   ```

3. Edit the draft in a plain text editor. Use quoted decimals for rates and allowances. Check every copied value, filing destination, date, rounding instruction and reference. For reporting, check SA100, SA106 and SA108 with their notes, including the applicable SA110 worksheet where it affects the calculation. Resolve any missing or incompatible model assumption before publication.
4. Validate the draft and compare it with the published file. Validation establishes structure and compatibility. Have the publisher's policy or reporting reviewer confirm the figures, destinations and sample workings against the official material. Record that exact review reference for publication.

   ```powershell
   .\SonicPolicy.cmd validate .\reporting-draft.json
   .\SonicPolicy.cmd compare .\cgt_matching\annual_policies\reporting-2025.json .\reporting-draft.json
   ```

5. With SonicTax closed, publish the reviewed draft in the canonical catalogue and export a policy-only update folder if another installation needs it. Use the prior revision as a template for corrections. SonicPolicy chooses the next revision and keeps the previous definition. If a worksheet still needs confirmation and the existing calculation is qualified for use, include the reviewed explanation with `--qualification`.

   ```powershell
   .\SonicPolicy.cmd publish .\reporting-draft.json --review 'Reference for the completed independent review'
   .\SonicPolicy.cmd export reporting 2026 .\reporting-update
   ```

## Install, check and restore a policy

Close SonicTax and run the install command from the recipient installation, using the supplied update folder. The folder contains approved JSON and its publication record. Installing it a second time keeps the existing revision. Restart SonicTax and open **Settings → Tax-year policies**. Select the policy year there even if you have yet to import that year's statements. Check the revision, reference and qualification. Reopen Export for revised figures and keep previously submitted or downloaded reports with their original evidence. Confirm an FTCR claim again if Export reports that its inputs have changed.

```powershell
.\SonicPolicy.cmd install 'C:\path\to\reporting-update'
.\SonicPolicy.cmd history reporting 2026
```

To restore an approved revision, close SonicTax, choose its number from `history`, run `rollback` and restart. Find the exact definition used for a previous report by supplying its policy hash to `history` with `--effective-hash`. The policy hash is one part of historical replay, alongside the recorded computation version and evidence.

```powershell
.\SonicPolicy.cmd rollback reporting 2026 1
```

Most updates affect one component. If both policies need the same change to the CGT exemption or rate-change date, review both definitions together. Keep SonicTax closed, run the first `publish`, `install` or `rollback` with `--stage-pair`, then run the second normally. The second action validates the final pair. A mismatched intermediate pair cannot produce a combined filing output or be released.

## Carry policies forward when upgrading SonicTax

Keep the old program folder and extract the new SonicTax release into a **separate** folder. Finish any SonicPolicy operations and close both copies of SonicTax. After installing the new folder's Python environment, run `upgrade` from the **new** copy of SonicPolicy and provide the old program folder. Use a program backup if you have already moved the old folder. The command accepts a flat program folder or the complete public release folder containing `sonictax`.

```powershell
.\sonictax\SonicPolicy.cmd upgrade 'C:\path\to\previous SonicTax'
```

Use `.\SonicPolicy.cmd` from a flat Windows installation, or `./.venv/bin/python -B ./sonictax/sonic_policy.py upgrade '/path/to/previous SonicTax'` from the public macOS installation folder. The same command works when upgrading from a release that has no approved policy history to carry forward.

SonicPolicy carries approved definitions, reviews and qualifications in full. An old activation record that differs from its shipped manifest keeps its selected revision, including a deliberate rollback. This also keeps prior selections when the record contains locally carried history. An unchanged shipped activation follows the new release's default. If the old program has publication records and lacks a shipped manifest, SonicPolicy preserves its previous selection. If both copies assign different data to the same revision, or the merged pair is incompatible, SonicPolicy stops before changing the new catalogue. Keep the previous program folder and resolve the reported conflict before switching. The command can be retried and does not write to the previous program or the investor folder.

Start the new copy and confirm the selected revision in **Settings → Tax-year policies**. Keep the previous program and investor backup until you have checked the new installation.

### Recover a legacy selection

On an upgraded installation, an old local selection may still block the reviewed default. Close SonicTax and use `recover` with the exact year, component and investor folder. This preserves the displaced policy selection and uses the active reviewed default, or withdraws the old selection when no reviewed policy is available. SonicPolicy refuses recovery while SonicTax holds the investor store lock. The folder in this example is a placeholder. Use the same investor folder as your SonicTax installation.

```powershell
.\SonicPolicy.cmd recover reporting 2026 'C:\path\to\investor-folder' --confirm reporting-2026
```

Take a private copy of the investor folder before any legacy recovery. Recovery moves the displaced selection into the one-step previous slot. The backup keeps any older selection that previously occupied that slot. These steps use the existing policy selection files and require no direct SQLite editing. The ordinary publish, install, history and rollback commands work on application policy files.
