# GTMO desktop interface

## Product direction

GTMO is a compact desktop utility, not a full-size dashboard. The normal home window should resemble a restrained native utility dialog: small footprint, compact spacing, clear typography, subtle borders, and no persistent navigation chrome.

The interface should make media organization and date repair easy without reducing the safety or capabilities of the shared processing engine.

## Window and visual behaviour

- Use Qt Widgets with PySide6.
- Initial home window target: approximately 420 × 390 logical pixels.
- Keep the window content-sized by workflow, with sensible minimum dimensions.
- Use one main window and replace its central view as the user moves through a workflow.
- No tabs, sidebar, navigation rail, permanent dashboard panels or always-visible logs.
- Use restrained native-looking controls, compact vertical rhythm, modest padding and clear keyboard focus.
- Support system light/dark appearance where practical.

## Home and source selection

The home screen starts with one source question and two radio buttons:

1. **Google Takeout export** — process ZIP archives, rebuild album folders and reconcile Google Photos reference metadata.
2. **Existing photo/video folder** — scan and work on an existing media collection without requiring a Takeout export or `metadata.csv`.

Below the choices, show one folder picker. The same folder field supplies the selected source to the appropriate workflow. Remember the last folder and selected source mode.

Keep **Transfer to Android** as a separate action because it is a distinct operation, not a source type. Settings remains a small secondary action.

## Workflow stages

Each workflow follows the same compact interaction pattern, omitting irrelevant questions:

1. **Setup** — confirm the selected source and show only relevant options.
2. **Advanced options** — collapsed by default.
3. **Preview** — show scope, counts, date sources, output location, planned changes, unresolved items, conflicts and warnings. No media is changed during preview.
4. **Run** — show current stage, progress, processed/total, elapsed time, ETA and current filename when meaningful. Keep technical activity details expandable.
5. **Complete** — summarize outcomes, attention items, failures and report locations.

The user should be able to go Back before starting. Cancellation must stop at safe checkpoints.

## Workflow-specific setup

### Google Takeout export

Required:
- Takeout source folder containing archive parts or extracted export.
- Options relevant to album organization, duplicate handling, date processing and JSON sidecars.

Preserve every discovered media file, including unmatched and surplus files. Never label surplus media as orphaned or silently exclude it.

### Existing photo/video folder

Required:
- Any existing folder containing supported photo or video files.

Optional:
- Reference `metadata.csv`, when one is available.
- JSON sidecars, read alongside their media files.

The workflow scans media recursively and uses available date sources: reference CSV data, filenames, JSON sidecars and embedded metadata. It does not extract archives, flatten albums or reorganize the folder. Preview date changes before live processing.

### Transfer to Android

Required:
- Source media folder or selected album.
- Connected Android device.
- Destination and any applicable transfer cutoff.

Preview file count, skipped/existing files, destination conflicts and expected transfer scope. Preserve the fast batched ADB path, remote verification and local-source retention until successful verification.

## Settings

Settings are secondary, not a tab strip. Use a compact settings view with a Back action for general preferences, application-data location and diagnostics. Do not require users to manage dependencies manually.

The standalone Windows executable bundles its required runtime and tools. For development/source runs, GTMO may retrieve tools from official publishers, verify them and retain known-good versions for offline use.

## Error and recovery presentation

- Prefer a short human-readable explanation and a clear next action.
- Put command output, stack traces and technical diagnostics behind expandable Details.
- If a run can be resumed, offer recovery explicitly and explain what will be reused.
- Never claim a transfer or deletion succeeded until verification completes.
- Keep warnings visible in the completion summary and reports.

## Accessibility and usability

- Keyboard navigation and visible focus indicators.
- Labels associated with every input.
- Explicit button verbs.
- Progress text must be meaningful without colour.
- Respect OS text scaling and high contrast where feasible.

## Non-goals

- A browser-like multi-page application.
- A tab-heavy settings dashboard.
- Permanently visible logs, file tables or dependency inventories.
- Separate GUI implementations of workflow logic.
