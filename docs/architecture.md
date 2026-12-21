# GTMO architecture and delivery plan

## Goal

Evolve GTMO from its current Python CLI into a cross-platform, compact Qt desktop utility while preserving the existing processing behaviour, SQLite recovery model, and optimized Android transfer path.

The CLI remains usable during the transition. The GUI and CLI must call the same application workflows; business logic must not be copied into UI handlers.

## Current baseline

- Current source of truth: `gtmo.py`.
- Current application version: 5.6.13.
- Existing foundation includes typed records, configuration and run statistics, workflow recipes and operation blocks, tool protocols, a SQLite StateStore, and resumable processing records. The canonical media/configuration/run model definitions have now been extracted into `src/gtmo/domain/models.py` and imported by the legacy CLI.
- The current module still contains terminal presentation, prompting, global dashboard state, most process invocation, and platform-specific tool handling. These are migration seams, not reasons to rewrite the processing engine wholesale.
- Existing regression tests cover metadata-cache identity and batched Android transfer verification. Cross-platform CI is configured, but the current 12-job run was still queued at the time this plan was written.

## Target boundaries

Move responsibilities incrementally into a package. Keep `gtmo.py` as a compatibility launcher during migration.

- `domain/`: stable data models, media identity, date resolution rules, and domain-level validation.
- `application/`: workflow orchestration, operation blocks, run state, progress events, cancellation checkpoints, and user interaction requests.
- `infrastructure/`: SQLite persistence, filesystem operations, process runner, ExifTool, archive support, ADB, downloads, integrity verification, and platform adapters.
- `cli/`: terminal prompts and rendering only.
- `desktop/`: PySide6 window, compact views, Qt workers, and presentation only.
- `packaging/`: platform build configuration, licences/notices, and release automation.
- `tests/`: regression, platform abstraction, component-management, workflow and GUI tests.

Do not split functions merely to create many files. Extract cohesive responsibilities behind explicit interfaces.

## Current extraction status

The following foundations are now present in the package:

- `application/events.py`: immutable progress, message, interaction and completion events shared by presentation adapters.
- `application/cancellation.py`: cooperative cancellation token for safe workflow checkpoints.
- `domain/models.py`: canonical media, metadata, configuration, manifest and run-statistics models, imported by the existing CLI to prevent parallel definitions.
- `infrastructure/platform.py`: OS/architecture normalization and conventional per-user application-data paths.
- `infrastructure/process.py`: shared argument-vector subprocess runner with normalized launch, timeout and nonzero-exit errors.
- `infrastructure/components.py`: selective versioned installation from an explicitly approved HTTPS host, with archive SHA-256 validation, safe-path checks, extraction limits and licence-acceptance gating.

These are foundations, not yet end-to-end integrations. The process runner has not replaced the CLI's existing ExifTool/ADB process calls. The component installer does not yet contain live publisher resolvers or release manifests and is not wired into workflows. The GUI is not yet implemented. The CLI remains the only complete user-facing application.

## Shared application services

Replace workflow-owned terminal input and presentation with application-level requests/events:

- Progress and stage updates.
- Current item and throughput/ETA updates.
- Informational messages, warnings and errors.
- User decisions that must be answered before proceeding.
- Cancellation requests and safe checkpoints.
- Completion summaries and report references.

The CLI renders these events in the terminal and answers interaction requests with prompts. The Qt layer renders the same events in compact views and asks the same questions with native controls.

Long-running work must execute away from the Qt main thread. UI updates must be marshalled safely to the main thread. Cancellation is cooperative and must preserve checkpoints and local source files whenever transfer verification is incomplete.

## Dependency and component management

GTMO itself should be distributed as a self-contained application with its runtime, Qt runtime, and Python dependencies. External command-line tools should be obtained from their official publishers rather than checked into the repository as stale binary copies.

A shared component manager should:

1. Detect OS and architecture.
2. Determine which components are required by the selected feature.
3. Prefer a compatible existing installation when configured, but never require manual installation or PATH setup.
4. Resolve a supported release from an official publisher endpoint.
5. Retrieve only the platform package and files required to run the component.
6. Verify publisher-provided signatures/checksums where available; otherwise use a pinned, reviewed digest or trusted release metadata. Never execute an unverified download.
7. Install into a GTMO-managed application-data location without overwriting user-owned installations.
8. Record component identity, version, source, integrity data, and install state.
9. Preserve a known-good version for rollback and offline use.
10. Repair interrupted or damaged installs safely.

Component requirements are feature-specific. For example, ADB is needed only for Android workflows. ExifTool is needed only for workflows that read/write embedded metadata. Use Python's standard ZIP support for ordinary Takeout ZIP archives; retain another archive utility only if a supported format demonstrably requires it.

The manager must respect third-party licences, redistribution terms, notices, and required user acceptance steps. It must not blindly install the newest upstream release if that release has not passed compatibility checks.

The application updater is a separate concern from external component updates, though both may reuse secure download and verification services.

## Cross-platform requirements

- Support Windows, macOS, and Linux with explicit OS/architecture selection.
- Centralize executable discovery, process creation, environment handling, timeouts, and error normalization.
- Isolate platform-specific ADB recovery. Do not allow Windows-only recovery commands to leak into generic workflow code.
- Make filesystem timestamp capabilities explicit. Do not silently claim equivalent creation-time behaviour on platforms that do not expose it.
- Use platform-appropriate application-data directories.
- Package and test native dependencies separately per operating system.

## Safety and performance invariants

- SQLite remains the authoritative processing and recovery store.
- Preserve existing worklist, manifest, operation, and recovery semantics during extraction.
- Preserve dry-run/preview safeguards and explicit approval for live changes.
- Every discovered media file remains accounted for, including unmatched/surplus Takeout files.
- JSON archival remains independent of date correction.
- Android transfer does not invoke unrelated date-repair work.
- Preserve batched ADB preflight, push, verification and media scanning. Do not regress to per-file remote inspection or per-file media scanner calls.
- Delete a local source only after successful remote verification. On disconnect, mismatch, or incomplete verification, retain the source.
- Add regression tests before changing sensitive workflow or transfer code.

## Delivery sequence

### Phase 0 — Baseline and design
- Record current CI status and establish regression tests.
- Document UI, application boundaries, platform requirements, component policy and release acceptance criteria.

### Phase 1 — Shared engine seams
- Introduce typed run events, interaction requests, and cancellation.
- Centralize process execution and platform detection.
- Remove direct UI dependencies from workflow orchestration incrementally.
- Keep CLI output and prompts working through adapters.

### Phase 2 — Package extraction
- Move cohesive modules into the package structure without behaviour changes.
- Retain a thin `gtmo.py` compatibility entry point.
- Run regression tests after each extraction.

### Phase 3 — Compact Qt interface
- Implement the small home view and workflow-specific setup, preview, progress, and completion views.
- Use a Qt worker for long-running operations.
- Reuse the shared workflows and StateStore.

### Phase 4 — Component manager
- Implement official-source manifests, OS/architecture resolution, integrity verification, safe installation, version tracking, rollback, and offline behaviour.
- Add feature-specific component checks.

### Phase 5 — Packaging and release
- Produce Windows, macOS, and Linux application packages.
- Include required licence notices.
- Add clean-machine install tests and CI packaging jobs.
- Publish signed/verified releases and update metadata only after compatibility checks.

## Acceptance criteria

- Existing CLI workflows continue to work during migration.
- GUI and CLI use the same workflow implementation and SQLite store.
- Home screen fits a compact utility window and has no tabs or permanent sidebar.
- Users can complete each workflow without installing Python or finding prerequisites manually.
- Only required external components are retrieved, from official sources, and verified before execution.
- Installed components remain available offline.
- Clean-machine packaging is tested on all supported operating systems.
- Existing media-accounting, date-repair, ADB speed, verification, and recovery tests pass.


## Desktop beta integration

The root `gtmo.py` is a compatibility launcher for `src/gtmo/engine.py`. Canonical domain models, capture-date parsing, metadata matching, sidecar naming and SQLite storage live in their own package modules. The Qt desktop adapter calls existing engine preview/live functions; it does not reimplement inventory, date correction or ADB transfer.

The engine still contains the legacy workflow implementation as one compatibility-focused module. Further extraction of tightly coupled workflow and device code must remain behaviour-preserving and should not create a second processing engine.
