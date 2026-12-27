# GrowTent Backend v0.430

## Offline Shelly device cards with a grace period

- Retain the last successful direct Shelly status and Watt reading for up to two minutes from its original observation. A single failed poll or temporary dashboard-cache request does not immediately turn the card grey.
- After the grace period expires, show the configured device in grey with an OFFLINE badge and 0 W displayed. Recover automatically on the next successful direct reading.
- Never fall back to stale ESP ON/OFF or Watt measurements. Reachable OFF relays remain red, reachable ON devices remain green, and independently powered devices are assessed individually.
- Keep the main switch visible and switchable using its persisted configuration. Preserve metering-only devices as read-only and existing administrator permissions.
- Apply the grace period and offline zero only to the dashboard cards; strict measurement caching, stored readings, historical charts, cumulative energy and cost are not reset or fabricated.
- No new Shelly requests, polling changes, database migration or firmware update.
