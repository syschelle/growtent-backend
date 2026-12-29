# GrowTent Backend v0.432

## Confirmed phase transitions with verified Shelly light schedules

- Extend the native Grow Profile dialog for vegetative growth (18 h / 6 h by default), flowering (12 h / 12 h by default) and drying.
- Customize daily ON/OFF times, including schedules crossing midnight, with a live timeline and day/night duration preview. Require explicit confirmation before writing the schedule and phase/date.
- Write the two daily schedules directly to the configured switchable Shelly Gen2+ and verify their enabled state and exact times using fresh schedule readback before and after the HMAC grow-profile write. Existing unambiguous disabled schedules can be reused for a new grow.
- For drying, disable the light schedules and switch the relay OFF; verify both conditions directly on the Shelly, then save and verify the drying profile.
- Reject stale previews and conflicting schedules; preserve unrelated jobs. Attempt safe compensation on failed transitions and clearly report unverified or partial results.
- The vegetative/flowering schedules become effective immediately; the relay changes at the next scheduled event. Phase dates are recorded immediately, not future execution dates. Other controllers or manual device actions can still change the relay.
- No increase in routine Shelly polling, database migration or firmware update required. Real-device verification is still required during deployment.
