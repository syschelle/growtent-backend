# GrowTent Backend v0.426

## Independent tent polling

- Run up to four independent tent polling jobs; a timed-out controller no longer holds up every other tent.
- Keep one in-flight job per tent and the configured post-completion polling interval. No additional device requests are introduced; existing successful sampling may recover to the configured interval.
- Move the durable irrigation notification outbox into a separate worker; process grouped alerts outside the polling coordinator, retaining per-tent deduplication.
- Add stage-specific timeout diagnostics and slow-cycle durations without logging credentials or payloads.
- Keep existing per-tent controller operations sequential, retain irrigation and VPD behavior, and preserve real missing historical data.
- No database migration or firmware change. Controller or network outages can still cause real gaps.
