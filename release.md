# GrowTent Backend v0.422

## Configurable ESP heap notifications
- Enable or disable warning and recovery notifications per tent.
- Preserve heap telemetry, charts and CSV exports.
- Default to enabled for existing installations and older backups.
- Persist settings in PostgreSQL and configuration backups.
- German and English Setup labels.

## Optional DNS configuration
- Configure `GT_DNS_SERVER` in `.env` and include `docker-compose.dns.yml` after the base Compose file.
- Preserve standard Docker DNS when the override is not selected.
- No public DNS provider is enforced.

## Compatibility
- Automatic database migration; no controller firmware update required.
- Correct the configuration-restore tent INSERT parameter alignment.
