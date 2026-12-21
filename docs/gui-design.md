# GTMO desktop interface

## Product direction

GTMO is a compact desktop utility, not a full-size dashboard. The normal home window should resemble a restrained native utility dialog: small footprint, compact spacing, clear typography, subtle borders, and no persistent navigation chrome.

The interface should make the existing processing engine easier to use without reducing its safety, visibility, or capabilities.

## Window and visual behaviour

- Use Qt Widgets with PySide6.
- Initial home window target: approximately 420 × 380 logical pixels. Treat this as a design target, not a rigid fixed size.
- Keep the window content-sized by workflow, with sensible minimum dimensions and resizing only when needed.
- Use one main window and replace its central view as the user moves through a workflow. Avoid stacks of separate windows.
- No tabs, sidebar, navigation rail, permanent dashboard panels, or always-visible logs.
- Use restrained native-looking controls, compact vertical rhythm, modest padding, and clear focus/keyboard behaviour.
- Support system light/dark appearance where practical.
- Avoid decorative animation and unnecessary status cards.

## Main menu

Show three primary actions:

1. **Organize Google Takeout** — extract, reconcile, organize, and process Takeout media.
2. **Repair Media Dates** — inspect and repair dates for an existing media collection.
3. **Transfer to Android** — preview and transfer selected media through ADB.

A small Settings action sits below the primary choices. A quiet status line reports whether GTMO is ready or whether a required component needs attention.

## Workflow stages

Each workflow follows the same compact interaction pattern, omitting irrelevant questions:

1. **Setup** — choose required source/destination locations and a small number of common options. Remember previously used paths.
2. **Advanced options** — collapsed by default. Expose specialist controls only when relevant.
3. **Preview** — show scope, counts, output location, expected changes, exclusions, unresolved items, conflicts, and warnings. Require explicit approval before destructive or live actions.
4. **Run** — show one focused progress view: current stage, overall progress, processed/total, elapsed time, ETA, and current filename only when meaningful. Keep activity details expandable.
5. **Complete** — summarize outcomes, attention items, failures, and report locations. Offer return to Home.

The user should be able to go Back before starting. Cancellation during a run must be cooperative and stop at safe checkpoints; never interrupt a file operation in a way that risks corrupting data.

## Workflow-specific setup

### Organize Google Takeout

Required:
- Takeout source folder or archive location.
- Destination/workspace location.

Common options should be limited to supported, relevant choices such as metadata reconciliation, date correction, and JSON sidecar handling. Preserve all discovered media in inventory and processing, including unmatched/surplus files. Never label surplus media as orphaned or silently exclude it.

### Repair Media Dates

Required:
- Existing media folder.
- Metadata source only if the selected repair path requires it.

Show dry preview first. Explain what date fields and filesystem timestamps will be changed. Do not run unrelated archive extraction or JSON archival work.

### Transfer to Android

Required:
- Source media folder/album.
- Connected Android device.
- Destination and any applicable transfer cutoff.

Show device model/serial and authorization state only after device discovery. Preview file count, skipped/existing files, destination conflicts, and expected transfer scope. Preserve the fast batched ADB path, remote verification, and local-source retention until successful verification.

## Settings

Settings are secondary, not a tab strip. Use a compact settings view with a Back action and these groups:

- General: appearance, confirmations, remembered folders.
- Components: detected tools, managed versions, update/repair actions.
- Storage: application data and SQLite recovery database location.
- Reports: report output location and diagnostics.
- Advanced: logging and troubleshooting.

Do not require users to manage dependencies manually. GTMO should retrieve only required components from their official publishers, for the detected OS and architecture, verify them, and retain a known-good version for offline use.

## Error and recovery presentation

- Prefer a short human-readable explanation and a clear next action.
- Put command output, stack traces, and technical diagnostics behind an expandable Details control.
- If a run can be resumed, offer recovery explicitly and explain what will be reused.
- Never claim a transfer or deletion succeeded until the relevant verification has completed.
- Keep warnings visible in the completion summary and reports.

## Accessibility and usability

- Keyboard navigation and visible focus indicators.
- Labels associated with every input; do not rely on placeholder text alone.
- Buttons with explicit verbs.
- Useful progress text for assistive technologies; progress must not be conveyed by colour alone.
- Respect OS text scaling and high-contrast settings where feasible.

## Non-goals

- A browser-like multi-page application.
- A tab-heavy settings dashboard.
- Permanently visible logs, file tables, or dependency inventories.
- Separate GUI implementations of workflow logic.
