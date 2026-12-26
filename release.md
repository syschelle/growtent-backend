# GrowTent Backend v0.429

## Main switch available while the tent is offline

- Keep the configured main Shelly visible and switchable when the ESP or the tent is powered off, including after a backend restart or expiry of the ESP history.
- Persist the main Shelly address and generation independently of measurement retention. Automatically migrate the latest known configuration or remaining direct main-meter observation.
- Render the main switch before ESP-dependent dashboard requests complete. Use actual direct readings for the ON/OFF state; show an unavailable status rather than inventing OFF or zero when the Shelly itself cannot be reached.
- Preserve metering-only devices as read-only, administrator-only switching, explicit removal and controller-source changes.
- Maintain the existing Shelly polling interval, raw measurement precision and whole-Watt power charts; no firmware update required.
- If no prior controller configuration or direct observation remains, the main Shelly must be rediscovered while the ESP is reachable.
