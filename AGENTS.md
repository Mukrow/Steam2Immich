# Steam2Immich

This Python 3.12+ CLI imports Steam screenshots into Immich v4. Start with
`README.md` for user setup and `steam2immich/sync_service.py::run_sync` for control flow.

## Protect the user's library

- **Pass `--dry-run` explicitly for previews.** Both `config.py` and `.env.example`
  default to live mode. Reserve live uploads and audits for user-requested runs.
- Keep original screenshots read-only. Upload the chosen file directly without
  copying, converting, renaming, or modifying it.
- Keep `.env` and API keys private. Preserve key redaction in `main.py`. Use
  `.env.example` for configuration examples.
- Preserve `workdir/upload_state.sqlite` across runs. Deleting it can trigger
  repeat upload requests. Keep generated logs, reports, caches, and SQLite files
  out of Git. The root `app_names_overrides.json` is tracked, user-maintained data.

## Develop and verify on Windows

Run PowerShell from the repository root. Reuse an existing `.venv` if available.
For a fresh checkout, install the project in editable mode along with pytest.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Run the suite with a fresh temporary directory. This avoids Windows access errors
when pytest tries to clear the default `.pytest-tmp` from `pyproject.toml`.

```powershell
$testDir = Join-Path $env:TEMP ("steam2immich-tests-" + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m pytest -q --basetemp $testDir
```

Preview both selection paths using the bundled fixtures and isolated output.

```powershell
$preview = Join-Path $env:TEMP ("steam2immich-" + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m steam2immich.main --dry-run --log-level INFO `
  --steam-root .\tests\fixtures\steam_root --steam-user-id test-user `
  --uncompressed-dir .\tests\fixtures\uncompressed --output-dir $preview `
  --app-id 1086940 --limit 2
Import-Csv -Path "$preview\reports\*.csv" | Select-Object chosen_path, using_uncompressed
```

Expect two rows. The first selects `1086940_20250101010101_1.png`. The VR shot
falls back to `20250101010101_1_vr.jpg`. Dry runs skip Immich and SQLite but
write logs and a CSV. Unknown games can trigger Steam Store lookups and cache
writes even with `--app-id` or `--limit`, since both filters run after discovery.

## Trace a screenshot

1. `main.py` parses arguments, sets up logging, and calls `run_sync`.
   `config.py` gives CLI options precedence over `STEAM2IMMICH_*` environment
   values (including `.env`), then defaults. Every run needs a Steam user ID.
2. `scanner.py` discovers files under `userdata/<user>/760/remote/<app>/screenshots/`.
   Disk contents determine which screenshots exist. `vdf_parser.py` adds optional
   metadata from `screenshots.vdf`. Missing metadata must not drop a file.
3. `steam_apps.py` resolves names in order from manual overrides, VDF shortcuts,
   library manifests, cache, Steam Store, then `Steam App <appid>`.
4. `matcher.py` builds one `ScreenshotCandidate` per distinct normal path. It
   matches filename stems, including suffixes after underscores, so an app ID
   prefix can be present. The largest match by byte size wins. An uncompressed
   file alone never creates a candidate.
5. `report_writer.py` records `chosen_path` for previews. Live runs require Immich
   4.x before SQLite access, audit, or discovery. Use `immich_client.py` to upload
   the selected file, assign an album, and apply Steam, game, and app ID tags.
   Use `PUT /tags` for full tag paths and match on `value` to avoid leaf name collisions.

## Preserve safe reruns

- `build_device_asset_id` uses the app ID and resolved `chosen_path`. Changing
  path selection or normalization can give an existing image a new identity.
- `upload_state.py` stores the Immich asset ID even for duplicate responses.
  Keep album and tag completion separate. If either target changes or a step
  fails, retry the pending work with the stored asset ID on the next run.
- In `sync_service.py`, parallel workers own their Immich clients. Keep SQLite
  updates on the coordinating thread. Album and tag requests run in batches
  after uploads. Check each result by asset ID even on HTTP 200. Success and
  duplicate confirm membership. Retry only unconfirmed IDs individually and
  apply each outcome to all matching local records for that target.
- Live `--audit-state` runs `audit_state.py` before discovery. It checks all local
  records, removes entries for missing remote assets, updates completion flags,
  **then continues into the upload flow**. Candidate filters do not limit the audit.
  For album membership, use `filter.albumIds.any` and follow `assets.nextCursor`
  until null. Never cache a partial result or infer absence from a failed search.

## When changing behavior

Add regression tests in the matching `tests/test_*.py` module. Use `tmp_path`,
`tests/fixtures/`, and the fake HTTP helpers in `tests/conftest.py` for isolation.
Cover cross-module behavior in `tests/test_sync_service.py`, especially reruns
after partial failures. Keep `README.md` and `.env.example` aligned with changes
to CLI options, environment variables, and defaults.
