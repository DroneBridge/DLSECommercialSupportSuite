# Changelog

## 1.2.2

### Added

- A MAVFTP example for transferring flight-controller files over UDP or TCP.

### Changed

- Starting a Fleet Manager OTA firmware upgrade stops active discovery and
  recurring scans.

### Fixed

- OTA updates stop if the web filesystem update fails, avoiding an application
  firmware update after an unsuccessful filesystem upload.
- License-server checks no longer report an incorrect status when the log
  directory is not writable.
- Improved the MAVSDK flight-controller log download example.

## 1.2.1

### Added

- Shift-click range selection in the Fleet Manager table. The range follows
  the current sort and filter and adds to the checked rows.
- A Fleet Manager OTA progress strip and per-device details for upload
  progress and results. Cancel Queued stops updates that have yet to start.

### Changed

- Stop Scanning now cancels the current discovery pass and future passes while
  retaining devices already in the fleet.

## 1.2.0

### Added

- Guided Serial Batch Flasher for installing firmware, settings, and optional
  licenses over USB.
- Virtual ESP32 fleet simulator for testing Fleet Manager without hardware.

### Changed

- Improved Fleet Manager responsiveness when scanning or rebooting larger fleets.
- Skybrush Monitor is visible but disabled on the start page for this release.

## 1.1.1

### Added

- Bulk editing for compatible DLSE settings across checked Fleet Manager
  devices.

### Changed

- The Settings panel now shows shared values across the checked set and marks
  differences as mixed until explicitly edited.
- Bulk edits include only settings available with compatible types on every
  target, clear pending edits when the checked set changes, and require an
  explicit confirmation before target devices reboot.

## 1.1.0

### Added

- PySide6 Fleet Manager for discovering, inspecting, configuring, licensing,
  rebooting, and updating DLSE ESP32 fleets.
- Optional UniFi observations for access-point-side wireless metrics.
- Installed `dlse-ui` launcher alongside the existing `dlse-*` commands.

### Changed

- UI dependencies are installed by default so the GitHub Release wheel is
  immediately runnable without package extras.
- Runtime package data is limited to the assets required by the installed UI.

### Compatibility

- Windows x64 is the validated desktop platform for this release. Linux and
  macOS are expected to work but are not release-qualified.
- Python 3.10 and newer are supported. UniFi integration is guaranteed on
  Python 3.10 through 3.13 and is best-effort on newer Python versions.
- Existing command-line entry points and workflows remain available.
