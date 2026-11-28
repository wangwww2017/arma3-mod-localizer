# Arma 3 Mod Localizer

[简体中文](README.md) ｜ Current version **v0.4.12**

A localization tool for `stringtable.xml` files in Arma 3 mods:
**pick a mod → copy it into a workspace → unpack PBOs → batch-translate with an LLM →
review → package a standalone Chinese mod.**

- Pure Python standard library, **zero third-party runtime dependencies**
  (PyInstaller is only needed to build the exe)
- Works with local **LM Studio** (free, offline) and any OpenAI-compatible API
  such as **Zhipu GLM**
- Built-in PBO reader/writer: unpacking, repacking and Workshop discovery need
  no external tools
- Targets **Windows** (Tkinter UI), Python 3.9+

![UI screenshot](assets/screenshot.png)

> Screenshot shows the `demo_mod` sample (40 entries, 3 existing Chinese entries skipped).

## Features

| Capability | Notes |
|---|---|
| Workshop scanning | Lists subscribed mods (name / Workshop ID / translatable files / size); pick one to put into the workspace |
| Persistent mod list | Every imported mod stays in the list with name + ID and unpack status; switch at any time |
| Incremental translation | Only missing Chinese is sent; existing translations are not re-billed |
| Placeholder protection | `%1`, `{0}`, `<br/>`, color tags; missing ones are restored and flagged for review |
| Missed-translation review | Whole English phrases left in the output are re-translated; place names, call signs and model numbers are not false-flagged |
| Glossary | Place names, ranks and units can be forced; your own glossary overrides built-ins |
| Rate limiting | Conservative free-tier defaults; automatic backoff on 429 / 5xx |
| Packaged mod | The original mod is copied whole and its text replaced in place, producing **one mod you enable in the launcher** |

## Download and installation

**Option 1: exe (for users who do not want Python)**

The exe is **not kept in the repository**. Git only holds the source plus one build
script, `tools\build_exe.bat`; run it to produce `..\A3ModLocalizer-releases\
A3ModLocalizer\` — outside the project folder. Copy that whole folder anywhere on a
Windows machine without Python. Override the output location with `A3CN_DIST_PATH`.
Zip the folder when you need to distribute it; no exe or archive lives in the repo.

**Option 2: run from source**

Double-click `setup_env.bat` to create the virtual environment, then `run.bat`.
See "Quick start" below.

## Why this shape

Existing Arma 3 localization tools either wrap Google/Microsoft machine
translation (e.g. DayZ Mod Translator) or are plain stringtable editors
(e.g. tabler). None of them combine an LLM with the fact that mods live in the
Steam Workshop and their text is locked inside PBOs. This tool covers the whole
chain: **discover → unpack → incremental diff → LLM batch translation → human
review → package a localized mod**.

## Quick start

1. **First run**: double-click `setup_env.bat`. It creates `.venv` in the project
   directory (~24 MB, pip/setuptools only) and verifies Python 3.9+ with tkinter.
   An existing usable venv is only checked, never rebuilt.
2. Double-click `run.bat` (no console window). The launcher picks an interpreter
   in this order: **`A3CN_PYTHON` env var → project `.venv` → registered official
   Python → common install paths → `PATH`**. Every candidate is checked for 3.9+
   and tkinter; if none qualifies it prints repair instructions instead of
   flashing and disappearing.
   - `run.bat --debug` / `tools\debug.bat`: start with a console so you can see full traces.
   - `run.bat "D:\...\@MyMod"`: start and scan that directory directly.
   - To override the interpreter: `set A3CN_PYTHON=D:\Python311\python.exe`.
   - Manual equivalent: `.venv\Scripts\python.exe app.py`
     (or `pythonw.exe app.py` for no console).
3. Pick a mod, either way:
   - **Workshop**: lists subscribed mods (name, translatable content, size,
     Workshop ID); select a row and click "Put into workspace".
   - **Local mod folder**: pick a folder containing `addons/*.pbo`.
   This step **only copies the mod folder into the workspace** — no unpacking,
   no translation.
4. Click "Mod list…" (or "Select mod → Workspace mod list…") to see **all** mods
   already in the workspace: **name and ID**, status (pending unpack / unpacked),
   text file count, size and timestamp. Double-click a row to switch to it.
   Importing a new mod never removes earlier ones; the top "Mod" dropdown is the
   same full list, formatted as `Name [ID]`.
5. Click "Open workspace" to see the copied `mod\` folder in Explorer.
   If the system drive is tight, change the workspace in "Settings → Software settings".
6. Click "Unpack text" to extract `stringtable.xml` from the workspace copy.
7. Click "Settings → Translation settings" to configure the model and rate limits.
8. Pick one `stringtable.xml` in the "File" dropdown (or use "File list…" to sort
   by entry count). The main table shows only that file's entries.
9. Click "▶ Start translation" and wait for the progress bar.
10. Double-click any row to review/fix a translation, then click "Save back".
11. Click "Package localized mod" to produce `@A3CN_xxx`: the original mod is
    copied whole and its PBO text replaced with Chinese. **Enable only this one
    in the game** (details below).

> Translation is **per file**. A mod with a dozen stringtables is translated one
> at a time, so entries never get mixed and you can save one before starting the
> next. A "translate the whole folder at once" mode is intentionally not provided.

Reopening the app restores the last mod (already unpacked → re-scan; not yet
unpacked → wait for "Unpack text"). The dropdown and "Mod list…" always show
every saved mod in the workspace.

To try it first, run `.venv\Scripts\python.exe tools\make_demo.py` to generate a
40-entry demo mod, then `run.bat demo_mod`.

## Model setup

### LM Studio (local, free)

1. Load a model in LM Studio (7B or larger with good Chinese is recommended).
2. In the left panel, "Local Server" → Start. Default URL: `http://127.0.0.1:1234/v1`.
3. In the tool: "Translation settings" → provider "LM Studio" → "Fetch list" →
   pick a model → "Test connection".

With 8 GB VRAM, use a 7B Q4 quant and keep concurrency at 2 or below.

### Zhipu GLM (cloud)

1. Register at open.bigmodel.cn and create an API key.
2. "Translation settings" → provider "Zhipu GLM" → paste the key → set model to
   `glm-4-flash` (free) or `glm-4-plus` (better quality).
3. Save after a successful connection test.

### Other OpenAI-compatible services

Pick "Custom", and set Base URL ending in `/v1` (DeepSeek, SiliconFlow, one-api
proxies, etc.).

## Rate limiting (avoid free-tier 429s)

"Translation settings → Rate" controls request pacing. The default is
**Free tier**: 15 requests/min, concurrency 1, batch 8 — roughly one request
every 4 seconds. Slow, but rarely hits a 429.

| Preset | Requests/min | Concurrency | Batch | For |
|---|---|---|---|---|
| Free tier (default) | 15 | 1 | 8 | Free and trial quotas |
| Balanced | 60 | 2 | 16 | Paid keys with balance |
| Unrestricted | 0 | 3 | 30 | Local models such as LM Studio |
| Custom | manual | manual | manual | When you know your quota |

Individual parameters:

| Parameter | Meaning |
|---|---|
| Requests per minute | 0 = unlimited; otherwise converted to "about one request every N seconds" and shown next to the field |
| Minimum interval | Explicit seconds between requests; the larger of this and the RPM-derived value wins (0 = RPM only) |
| Retries | Automatic retries on 429 / 5xx / timeout (default 3) |
| Backoff base | The n-th retry waits `base × n` seconds; doubled again on 429 |

The limiter is **shared across threads**: even at concurrency 3, only one
request per interval is sent globally. Logs show
`rate: 15/min (about 4.0s apart)` and summarize requests and wait time at the
end. Pressing "Stop" interrupts a rate-limit wait immediately.

## Translation rules (prompt sent to the model)

Every request carries a **system role** (military-sim localization specialist
familiar with NATO/PLA terminology, squad tactics and equipment designations)
and **built-in rules** in four groups:

| Group | Content |
|---|---|
| Role and general rules | Translate as UI text; whole sentences must be Chinese, no verbatim English phrases left in the output |
| Preserve verbatim | SQF statements, class/macro/function names, variables (`_this`, `_x`), placeholders (`<ph0>`, `%1`, `{0}`, `<br/>`), paths, URLs, `STR_` identifiers |
| Proper nouns (keep English) | Places (Altis / Kavala / Frini…), names and call signs (Ryan / Bravo 2-3), operation names, weapon/vehicle models (M4A1 / AK-74M / BTR-80), calibers, faction abbreviations (AAF / CSAT / FIA / CTRG) |
| Must translate | Unit designations (`111th Infantry Division` → 第111步兵师, `NATO` → 北约), ranks, ordinary nouns/verbs, common abbreviations (APC / IFV / CAS / FOB) |
| Style and formatting | Half-width space between Chinese and Latin text, consistent proper nouns, ≤ 1.6× source length, buttons ≤ 12 characters, preserve line breaks, no added punctuation, no explanations |

**The proper-noun policy is two opposite rules — do not remember only half**:
`Frini` stays English, `111th Infantry Division` becomes 第111步兵师. The former
is a name (transliterating it breaks map recognition); the latter is a unit
designation (leaving it English is an untranslated phrase).

### Missed-translation review

The engine checks every translation: after stripping `<ph0>`, `%1` and HTML
tags, a **whole English phrase** still present is flagged as untranslated. The
check uses a list of "words that should have been translated" (the/of/and,
ranks, units, common verbs/nouns) rather than "looks English → reject", so place
names, call signs, operation names, model numbers and faction abbreviations are
not false-flagged.

- Flagged → re-translate once with a "please complete the translation" hint
  (same batch first, then single-entry retry)
- Still failing → keep the draft and mark it "untranslated parts remain"
- Cached hits are checked too, so bad translations from older rules are not reused

"Skip existing translations" now means **skip translations that already pass
the check**: entries with Chinese but flagged as incomplete are picked up again
on the next run — no need to retranslate everything.

### Chinese/Latin spacing

Small models rarely insert spaces themselves, so it is done in code:
`列兵Ryan` → `列兵 Ryan`, `M4A1步枪` → `M4A1 步枪`, `由FIA提供` → `由 FIA 提供`.
Pure digits are untouched (`第111步兵师` does not become `第 111 步兵师`), and
existing runs of spaces are preserved (menu alignment must not break).

### Extra rules

Add your own instructions in "Translation settings → Extra rules". They are
appended as **"Supplementary requirements (highest priority; override the
above on conflict)"** and sent with every request. Typical uses:

- `Always translate Squad as 小队, never 班.`
- `On first occurrence, gloss English abbreviations, e.g. HVT (高价值目标).`
- `Use a casual tone for new players; avoid abbreviations.`
- `Transliterate all personal names and fix them in the glossary.`

"View built-in rules" shows the full current prompt so you do not duplicate it.
Changing extra rules changes the cache key (wording changes), so the same text
is re-translated once; clearing them returns to the default cache.

### Glossary

Entries in "Settings → Glossary" **force** a translation when matched. A
built-in baseline maps place names to themselves (keep English), normalizes
ranks/units into Chinese, and maps `NATO` → 北约; your entries override same-named
built-ins. Built-in items are only sent when they actually appear in the source,
so they cost no extra tokens.

## Workshop and PBO

### Scanning the Workshop

Click "Workshop" and the tool will:

1. Read the Steam install path from `HKCU\Software\Valve\Steam` in the registry.
2. Parse `steamapps\libraryfolders.vdf` to find Steam libraries on every drive.
3. Enumerate mods under `<library>\steamapps\workshop\content\107410\`, reading
   `meta.cpp` (fallback `mod.cpp`) for the name.
4. Probe PBO headers in the background and count translatable
   `stringtable.xml` files (seconds, no unpacking).
5. Select a row and click "Put into workspace" to copy that mod's whole folder
   into the workspace.

The list tells you directly what can be translated:

| Display | Meaning |
|---|---|
| `11 XML` | Translatable, selectable |
| `Only stringtable.bin` | Binary text (e.g. CBA_A3), unsupported |
| `Only CSV (legacy)` | Only `stringtable.csv`; unpacked but not translated |
| `No text` | No stringtable in the mod |
| `Content missing` | Steam left only a `*_legacy.bin` placeholder; hidden by default, shown via "Show invalid entries" |

Clicking a non-selectable row explains why at the bottom instead of producing
empty directories.

### Why copy into a workspace first

After picking a mod, the **entire mod folder** is copied to
`%APPDATA%\A3ModLocalizer\workshop\<id>\`:

```
workshop\<id>\
    mod\                 Original mod copy (addons/*.pbo, meta.cpp, keys…), copy only
    001_<pbo name>\      Appears after "Unpack text"; contains stringtable.xml
    _loose\              Loose text files not packed into a PBO
    _stage.json          Copy marker: source, content fingerprint, size, timestamp
    _meta.json           Unpack manifest: PBO virtual path → on-disk path + prefix
```

| Location | Reason |
|---|---|
| Workshop folder | Steam re-downloads/overwrites on verification, and multiplayer servers rely on its signature |
| Workspace `mod\` copy | Safe to modify; unaffected by Steam verification, works even after unsubscribing |
| Unpacked workspace files | Translation, review and packaging all happen here; disposable |

The **content fingerprint** in `_stage.json` includes each file's relative path,
size and nanosecond mtime. Steam updates often keep a PBO the same size, so
comparing only "file count + bytes" misses them; a changed fingerprint triggers
a new copy. If any file fails to copy, the marker is flagged `incomplete` and a
partial copy is never reused. The unpack manifest behaves the same way:
cancelling or a failed PBO sets `incomplete`, so partial results are not cached
as complete.

Click "Open workspace" to open this folder in Explorer (`mod\` and `001_xxx\`
are visible). The workspace location can be changed in
"Settings → Software settings".

`_meta.json` records "PBO virtual path → on-disk path" plus the PBO `prefix`, so
packaging puts files back at their original virtual paths. Its `source` points
to the workspace `mod\` copy, so packaging no longer depends on the Workshop
folder.

### Packaging a localized mod

One button, "Package localized mod", produces a **standalone** complete mod:

```
@A3CN_<mod name>\
    Addons\            All original PBOs copied (filenames unchanged)
        original.pbo   Every entry carried over, only stringtable replaced, root config included
        original.pbo.bisign  ← deleted (content changed, old signature would fail)
    Keys\              Copied as-is
    mod.cpp            name changed to the new mod name
```

**Enable only this one in the game** and disable the original.

#### Where the Chinese goes (critical)

The translation is written into both `<Original>` and `<English>`:

```xml
<Key ID="STR_XXX">
    <Original>箭头行动</Original>      ← translation
    <English>箭头行动</English>        ← translation
    <Spanish>Arrowhead</Spanish>      ← author's other languages, untouched
    <Chinese>箭头行动</Chinese>        ← also written
</Key>
```

**Writing only `<Chinese>` does not work** — this was the real fix in v0.4.6:

> Which tag the game reads depends on the current language code. `Chinese` is
> Traditional Chinese; `Chinesesimp` is Simplified Chinese, but Arma 3 2.22
> reports `Unsupported language: Chinesesimp` and falls back to `<Original>`.
> So the patch was inside the PBO, the PBO was valid, the game ran — and the UI
> was still English.
>
> Writing into `Original`/`English` means Chinese is read regardless of language
> settings (including fallback). This is the common practice in community
> localization packs.

The workspace `stringtable.xml` still only writes `<Chinese>` (English source
preserved) so you can re-translate later; only the packaged PBO gets the "hard"
localization.

#### Structural rules

| Rule | Why |
|---|---|
| PBO **keeps its filename** | PBOs without `$PBOPREFIX$` (common in campaigns) use the **filename** as virtual root; renaming changes the addon |
| Root `config.bin` included | `CfgPatches` / `requiredAddons` stay byte-identical, so other mods' dependencies still resolve |
| prefix preserved | No new or rewritten properties (`product`/`version` kept too) |
| Changed PBOs lose their signature | Otherwise the engine reports a signature mismatch, which is worse than no signature; untouched PBOs keep theirs |
| Read-back self-check | Entry count, entry names, root config bytes and translation content are compared byte-for-byte; any mismatch fails the build |

**You must disable the original mod**: the new mod has exactly the same prefix
and addon names. Loading both means two addons competing for one virtual root,
and the game only accepts one.

#### Dependencies (both directions stay intact)

Arma mod dependencies come from one place: `requiredAddons[]` in `CfgPatches`
of the PBO root `config.bin`/`config.cpp`. Packaging does **not change a single
byte** of that file, so both directions are preserved:

| Case | Result |
|---|---|
| This mod depends on others (CBA, DLCs, official maps) | Declaration unchanged; load those mods separately, they are not bundled |
| PBOs inside the mod depend on each other | Declarations and filenames/prefixes unchanged, chain intact |
| Other mods depend on **this** mod | `CfgPatches` class names unchanged — as long as you load the translated version and not the original at the same time |

Every repacked PBO is hard-checked: the root `config.bin`/`config.cpp` is read
back and compared by SHA1 with the source; a mismatch fails the build. The log
prints `dependencies unchanged: config.bin sha1 23b428d4 (byte-identical)`.
For plain-text `config.cpp` mods (e.g. Antistasi), `requiredAddons` is listed so
you can see the original dependencies.

> The only way dependencies break is loading the original and the translation
> together: two addons with the same name, the engine keeps the later one and
> the other's files disappear. That is the old same-prefix conflict, not a
> dependency-declaration issue.

Size ≈ the original mod (Antistasi ~111 MB, Arrowhead campaign ~109 MB): taking
over the whole path tree means carrying every file in it.

> ⚠️ Repacked PBOs carry no `.bisign`. Single-player and servers allowing
> unsigned mods are fine; strict-signature servers will refuse them.

### Single PBO / manual folders

"Select mod → Switch to a single PBO…" is for self-extracting mods or mods
downloaded elsewhere: selecting a `.pbo` uses its parent directory and the same
pipeline (all PBOs in that directory are processed, and the workspace folder is
named after the chosen PBO). More commonly, use "Select local mod folder…" to
copy an entire `@xxx` directory into the workspace.

## Built-in protections

| Mechanism | Purpose |
|---|---|
| Placeholder protection | `%1`, `<br/>`, `[F3]`, `{0}`, `$var` become `<phN>` and are restored. Keeping the marker or writing `%1` back both pass; only genuine loss/addition is blocked, with a specific reason |
| Placeholder auto-repair | Entries still missing placeholders after retries are not discarded: missing ones are inserted by source position, extras removed, state marked "done·repaired", stats show "needs review" |
| Failures are visible | Reason written into the table (double-click to view), model draft filled into the translation column, and logged to `logs\app.log` |
| Rate limiting | Shared across threads; backoff on 429/5xx/timeout; "Stop" interrupts waits |
| File-level translation | One stringtable at a time, clear scope, save before starting the next |
| Incremental translation | Entries with an existing `<Chinese>` are skipped by default; mod updates only add new ones |
| Resumable cache | Keyed by (model, source) hash; re-running after interruption does not re-bill |
| Glossary | Matched terms force a fixed translation |
| Failure degradation | Batch retries 3× → single-entry retries 2× → marked failed, without sinking the whole batch |
| Automatic backup | `stringtable.xml.bak` created before the first write-back |
| Lenient XML repair | Mods often escape `&lt;t&gt;` but not `</t>`; repaired before parsing, output is well-formed XML |
| Unpack path guard | `..\` and drive letters inside PBOs are rejected; nothing is written outside the workspace |
| Full key set on package | The packaged stringtable is rendered from the whole file, so untranslated keys never show as raw key names |

## File locations

- Virtual environment: `.venv\` (in the project directory, ~24 MB; delete and
  rebuild with `setup_env.bat`; already in `.gitignore`)
- Config: `%APPDATA%\A3ModLocalizer\config.json` (**contains API keys in plain
  text — do not share it**)
- Cache: `%APPDATA%\A3ModLocalizer\cache.json`
- Glossary: `%APPDATA%\A3ModLocalizer\glossary.json`
- Workspace: `%APPDATA%\A3ModLocalizer\workshop\` (deletable; "Open workspace"
  button goes straight there)
- Logs: `%APPDATA%\A3ModLocalizer\logs\app.log` (`crash.log` for crashes)

## Project layout

```
arma3-mod-localizer/
├── app.py                 Tkinter UI entry point
├── core/                  UI-independent core, importable on its own
│   ├── config.py          Config and paths (%APPDATA%\A3ModLocalizer)
│   ├── engine.py          Translation engine: prompt, placeholders, review, cache
│   ├── providers.py       OpenAI-compatible client (LM Studio / Zhipu / custom)
│   ├── rate.py            Cross-thread rate limiter
│   ├── stringtable.py     stringtable.xml read/write
│   ├── pbo.py             PBO parse / extract / streaming repack
│   ├── workshop.py        Workshop discovery, manifests, workspace
│   └── packager.py        Standalone mod assembly (copy + replace + read-back check)
├── tests/                 Offline self-tests, no real model needed
│   ├── selftest.py        XML read/write, placeholders, prompt
│   ├── e2e_test.py        Full translation chain against a local mock server
│   ├── pbo_test.py        PBO parse / extract / pack / LZSS
│   ├── ui_smoke.py        Headless UI wiring smoke test
│   └── regression_test.py Boundary-defect regression (paths, cache, config)
├── assets/                UI screenshot (linked at the top of the README)
├── tools/                 Dev scripts (all resolve paths from the project root)
│   ├── make_demo.py       Generates the demo mod
│   ├── test.bat           Run all self-tests
│   ├── debug.bat          Start with console, full error output
│   └── build_exe.bat      Build the exe outside the project (needs PyInstaller)
├── docs/                  Design notes (local dev material, not shipped)
├── demo_mod/              Demo mod, open it to try the tool
├── run.bat                Start (auto-detects a usable Python)
└── setup_env.bat          Create .venv
```

> The exe is not in this tree: `tools\build_exe.bat` writes it to
> `A3ModLocalizer-releases\` **outside** the project folder, so the repo has no
> `dist/` and no exe / zip.

## Self-tests

```bat
tools\test.bat        :: runs all five scripts below and summarizes at the end
```

```bat
.venv\Scripts\python.exe tests\selftest.py         :: offline unit checks, XML and placeholders
.venv\Scripts\python.exe tests\e2e_test.py         :: full translation chain on a local mock server (offline, free)
.venv\Scripts\python.exe tests\pbo_test.py         :: PBO parse / extract / pack / LZSS, Workshop enumeration
.venv\Scripts\python.exe tests\ui_smoke.py         :: unattended UI wiring (unpack → scan → write back → package)
.venv\Scripts\python.exe tests\regression_test.py  :: boundary defects (path traversal, cache poisoning, config tolerance)
```

`tests/pbo_test.py` samples real PBOs from a local Arma 3 install when present;
those checks are skipped otherwise. `tests/ui_smoke.py` really opens a hidden
window using an isolated temporary config directory — **it does not touch your
session state**. Its Workshop section uses a fabricated directory, so changes in
your Steam subscriptions (download-in-progress placeholders, subscription count)
cannot make the test flaky. `tests/regression_test.py` locks in the boundary
defects fixed in v0.4.11.

## Building the exe

Only this step needs a third-party package; running the tool does not. **The repo
contains only this script, no exe**:

```bat
tools\build_exe.bat
```

Output: `..\A3ModLocalizer-releases\A3ModLocalizer\`, **outside** the project folder.
Copy that whole folder to a Windows machine without Python; no exe, zip or `dist/`
is left in the project tree. To change the location:/n/n```bat
set A3CN_DIST_PATH=D://somewhere/ntools\build_exe.bat
```

The script deliberately uses **`--onedir`, not `--onefile`**: single-file mode
unpacks itself into `%TEMP%` and spawns a child process on every launch, which is
slow under some antivirus/managed environments and can leave `_MEIxxxx` leftovers.

Manual equivalent (`--distpath` / `--workpath` both point outside the project):

```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\pyinstaller.exe --noconfirm --clean --windowed --onedir ^
    --name A3ModLocalizer ^
    --distpath ..\A3ModLocalizer-releases ^
    --workpath ..\A3ModLocalizer-releases\_build app.py
```

## Known limitations

- Translation is **per file**; there is intentionally no "translate the whole
  mod/folder at once" entry (thousands of mixed entries are hard to review and
  easy to rate-limit).
- Only `stringtable.xml` is translated. `stringtable.csv` (legacy, used by
  missions/campaigns) is unpacked but not translated; `stringtable.bin`
  (binary, e.g. CBA_A3) is marked untranslatable in the list.
- Only stringtable is handled: no inline config text, mission files (`.sqm`) or
  UI images.
- Packaging only changes `<Original>` / `<English>` / `<Chinese>` /
  `<Chinesesimp>`; other languages written by the author (e.g. `<Spanish>`) are
  untouched. Workspace write-back only writes `<Chinese>`.
- Write-back re-indents the XML (ElementTree behavior) and may drop comments;
  the `.bak` file is the safety net.
- PBOs without `$PBOPREFIX$` (common in campaigns) use the PBO filename as
  virtual root, so **the filename must never change** when packaging. Verified
  against a real campaign (774 entries / 109 MB round-trip identical).
- `Cprs` (LZSS) compressed entries are decompressed, but all 559 PBOs sampled in
  practice were uncompressed; the compression path has only been verified with
  self-generated round-trip samples, **not on a real compressed PBO**.
- LLMs are imperfect on military terminology; review equipment names and
  abbreviations before shipping.

## License and disclaimer

Code is released under **MIT**, see [LICENSE](LICENSE).

- This tool only rewrites `stringtable.xml` inside mods; it **does not
  redistribute** any copyrighted mod content. Use the generated localized mod
  only together with a legally obtained original.
- Repacked PBOs **carry no `.bisign` signature**; strict-signature multiplayer
  servers will refuse them.
- Mod copyright belongs to its respective authors; follow the Steam Workshop
  and each mod's license terms.

## Changelog

| Version | Highlights |
|---|---|
| v0.2 | Built-in Steam Workshop scanning and PBO unpack/pack |
| v0.3 | Workshop list shows names and translatable stringtable counts; rewritten launcher |
| v0.4 | Rate limiting (conservative free-tier default) and file-level translation |
| v0.4.1 | Placeholder validation no longer false-rejects `%1`, Chinese brackets, case variants |
| v0.4.2 | Placeholder auto-repair; fixed cramped edit-dialog layout |
| v0.4.3–v0.4.4 | Root cause of packaging errors: same `prefix` belongs to the last-loaded addon → whole-PBO clone |
| v0.4.5 | Package as a standalone `@A3CN_xxx` mod, original PBO filenames kept |
| v0.4.6 | Chinese written into `<Original>`/`<English>`; removed the patch/export modes |
| v0.4.7 | Proper-noun policy, missed-translation review, CJK/Latin spacing |
| v0.4.8 | Root-config SHA1 check makes dependency preservation verifiable |
| v0.4.9 | Split "pick mod" from "unpack": copy first, unpack explicitly; added Software settings |
| v0.4.10 | Full workspace mod list with name + ID; importing no longer drops earlier mods |
| v0.4.11 | Hardening: path safety, content fingerprints, cache poisoning fixes, config tolerance, UI state machine, bilingual README, `tests/regression_test.py` |
| v0.4.12 | All remaining review items fixed (lossless XML write-back, PBO key handling, loose-text origins, engine text detection / cancellation, response cap); scripts and assets reorganized; exe output moved **outside** the repo so only `tools\build_exe.bat` is shipped |
