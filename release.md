# GrowTent Backend v0.427

## Continuous Shelly power charts

- Connect all available power measurements with solid lines, regardless of the duration of missing readings.
- Remove the two-minute gap limit and the measurement-gap subtitle from all five Shelly power history charts.
- Keep actual timestamps, genuine zero values, null readings, and original measurement-only tooltips. Do not extrapolate before the first or after the last measured value.
- Preserve climate and VPD chart behavior, polling intervals, database history, exports, and firmware.
- Connections across missing readings are visual only; no additional measurements are stored.
