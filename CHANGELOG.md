# Changelog

All notable changes to the Vidaa TV Home Assistant integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

(Library/protocol changes are tracked separately in the [`pyvidaa`](https://github.com/warrenrees/pyvidaa) repository.)

## [Unreleased]

### Fixed

- Audio only: turning it off straight after turning it on (for example when presence drops out
  and comes back within a second) no longer leaves the panel blank. The wake key was sent while
  the TV was still blanking the panel and was ignored, and because the switch then reported off,
  later turn-offs sent nothing. Turn-off now waits until 1.5 s after the last `KEY_AUDIO` before
  sending the wake key. No extra key presses are sent.

## [2.0.3]

### Fixed

- The device now shows the TV's model, firmware version, IP, and MAC. The coordinator caches
  `getdeviceinfo` and the entities build their `DeviceInfo` from it; previously the info was
  fetched during the first refresh (before the device existed in the registry) and never
  applied, so model/firmware stayed blank.
- Pairing no longer re-prompts for a PIN when the TV is briefly slow to return device info
  after a successful authentication. `getdeviceinfo` is retried, and a miss is treated as
  non-fatal — the entry is created and device info is fetched after setup.
- The integration now sets up even when the TV is unreachable (e.g. in deep sleep). Previously
  setup failed with `ConfigEntryNotReady`, so the entities — including the power button that
  sends Wake-on-LAN — were never created and the TV couldn't be woken from Home Assistant.
  The coordinator reconnects on a later poll once the TV is on.
- Wake-on-LAN now also uses the TV's hardware MAC cached from `getdeviceinfo` (not just the
  config entry's `device_id`), so the power button can wake a TV that has been seen online this
  session even when the entry never stored a MAC. (If the entry has no MAC and the TV hasn't
  been reached since the last restart, set a `wol_mac` in the integration options.)

### Changed

- Pairing now distinguishes a rejected PIN ("Invalid PIN") from no response at all
  ("The TV did not respond to the PIN - it may have expired…"), so a timed-out PIN screen
  no longer just looks like a wrong PIN.
- Device info is re-fetched on reconnect, so a firmware update (which reboots the TV) is
  reflected in the device's firmware version without an integration reload.
- Diagnostics now include the coordinator's cached `device_data` (model, firmware, IP) so the
  device info the integration resolved is visible.

## [2.0.0]

Initial release of the Vidaa TV integration as a standalone repository, split out of the
`pyvidaa` project. The integration uses the `pyvidaa` library (from PyPI) for all TV
communication.

### Added

- Home Assistant integration for Hisense/Vidaa Smart TVs — domain `vidaa_tv`, display name
  "Vidaa TV": media player, remote, config flow (SSDP discovery + PIN pairing), diagnostics,
  and repair flows.
- VIDAA brand images (icon/logo) via the local `brand/` folder (HA 2026.3+).
- Remote: shows "Home" as the current activity when the TV is at the launcher.
