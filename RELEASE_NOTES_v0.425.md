# GrowTent Backend v0.425

## Shelly power history continuity

- Connect short, bounded gaps of up to two minutes with a solid line between real measurements for all five power charts.
- Keep longer gaps and missing start/end readings visible; never infer zero or invent Watt readings.
- Use actual timestamps on the power-chart time axis, including outages with no stored rows.
- Preserve real zero, remove duplicate mirror-axis tooltips, and show unavailable latest measurements as unavailable.
- No changes to Shelly polling, database contents, exports, controller commands, or permissions.
