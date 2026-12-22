# GrowTent Backend v0.428

## Independent Shelly power history

- Move the dashboard's regular direct Shelly reads into bounded background workers with a 30-second cooldown per tent. Monitoring continues when the dashboard is closed or the ESP state endpoint is unavailable.
- Store timestamped direct Watt/Wh observations in PostgreSQL, independently of ESP climate measurements. Reuse the stored readings for dashboard cards and the existing main-meter projection; avoid duplicate regular dashboard reads.
- Preserve the existing power history before the first direct observation of each device. Keep genuine zero readings and null failures; never backfill invented measurements.
- Display all five power history charts in whole Watts, including legends and axis ticks. Keep live Shelly cards, stored measurement precision, energy totals, ESP regulation, climate/VPD and existing raw exports unchanged.
- Keep solid chart connections and no measurement-gap subtitle. Genuine Shelly/network outages can still cause missing observations.
- Create the new history table and indexes automatically, using the existing retention policy. No firmware or manual database migration is required.
- The 30-second cooldown is not a faster dashboard polling interval; background reads now also occur when no dashboard is open.
