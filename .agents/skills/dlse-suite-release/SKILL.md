---
name: dlse-suite-release
description: Prepare and, when requested, publish a versioned GitHub release of the DroneBridge DLSE Commercial Support Suite repository; not ESP32 firmware releases.
---

# DLSE Commercial Support Suite release

Use this workflow for releases of `DroneBridge/DLSECommercialSupportSuite`, not DroneBridge ESP32 firmware. Follow the repository's `AGENTS.md` and the user's requested scope. Preparing a release does not by itself authorize publishing it; publish when the user requests it.

## Prepare

1. Inspect `git status`, recent commits, tags, and the previous release commit. Preserve unrelated work and operational data; do not include local logs, licenses, firmware, or incidental changes in the release commit or artifacts.
2. Compare the latest release tag with the intended release commit. Summarize actual changes in a new section at the top of `CHANGELOG.md`, following existing headings. Update `[project].version` in `pyproject.toml` and the versioned wheel installation example in `README.md`. Correct release-related documentation when needed.
3. The Fleet Manager displays `fleetController.suiteVersion`, which uses `get_project_version()` in `dlse_cli_utils.py`: source checkouts read `pyproject.toml`, while installed packages use distribution metadata. Verify the displayed version; do not introduce a separate hard-coded UI version.
4. Use `.venv` if available. Run relevant tests and the repository's normal test command when practical. Report failures and hardware validation that could not be performed; do not claim a clean test run if any test fails. For hardware or network workflows, do not operate devices without explicit intent.
5. Build the wheel with `python -m build --wheel`, using a clean build environment or verifying that build output cannot contain stale files. Build an sdist or other assets when requested or required by current release conventions. Verify artifact version metadata and archive integrity. Avoid including uncommitted changes unrelated to the release.

## Commit and publish

- If the user requests a commit, stage only the intended release changes, inspect the staged diff, and commit using the existing `Prepare release X.Y.Z` convention. Preserve other changes.
- If publication is requested, inspect GitHub's existing release and tag, the remote branch, and authentication first. Push the release commit if necessary, without overwriting remote work. Create the `vX.Y.Z` GitHub release targeting the exact release commit, with notes derived from the new changelog section and the requested or conventionally required assets. A published release is appropriate when the user asks for a release; do not publish when only a draft is requested.
- Verify the release is in the requested state, its assets are attached, and the remote `vX.Y.Z` tag resolves to the intended commit. GitHub may create the tag remotely without adding it to the local repository; fetch that specific tag and verify it locally as well.
- Report the release URL, commit, assets, test results, and material limitations. If authentication or permissions block publication, retain the prepared work and explain the blocker.
