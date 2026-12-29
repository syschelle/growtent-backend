## v0.432 — Confirmed phase transitions with verified Shelly light schedules

- Extend the native Grow Profile dialog for vegetative growth (18 h / 6 h by default), flowering (12 h / 12 h by default) and drying.
- Customize daily ON/OFF times, including schedules crossing midnight, with a live timeline and day/night duration preview. Require explicit confirmation before writing the schedule and phase/date.
- Write the two daily schedules directly to the configured switchable Shelly Gen2+ and verify their enabled state and exact times using fresh schedule readback before and after the HMAC grow-profile write. Existing unambiguous disabled schedules can be reused for a new grow.
- For drying, disable the light schedules and switch the relay OFF; verify both conditions directly on the Shelly, then save and verify the drying profile.
- Reject stale previews and conflicting schedules; preserve unrelated jobs. Attempt safe compensation on failed transitions and clearly report unverified or partial results.
- The vegetative/flowering schedules become effective immediately; the relay changes at the next scheduled event. Phase dates are recorded immediately, not future execution dates. Other controllers or manual device actions can still change the relay.
- No increase in routine Shelly polling, database migration or firmware update required. Real-device verification is still required during deployment.

## v0.431 — Consistent Shelly IP address labels

- Display Shelly IP addresses without the HTTP or HTTPS prefix on every dashboard card, including the main switch.
- Preserve explicit ports, stored device URLs and the original Shelly open-button targets.
- No changes to device controls, offline detection, polling, measurements or database schema.

## v0.430 — Offline Shelly device cards with a grace period

- Retain the last successful direct Shelly status and Watt reading for up to two minutes from its original observation. A single failed poll or temporary dashboard-cache request does not immediately turn the card grey.
- After the grace period expires, show the configured device in grey with an OFFLINE badge and 0 W displayed. Recover automatically on the next successful direct reading.
- Never fall back to stale ESP ON/OFF or Watt measurements. Reachable OFF relays remain red, reachable ON devices remain green, and independently powered devices are assessed individually.
- Keep the main switch visible and switchable using its persisted configuration. Preserve metering-only devices as read-only and existing administrator permissions.
- Apply the grace period and offline zero only to the dashboard cards; strict measurement caching, stored readings, historical charts, cumulative energy and cost are not reset or fabricated.
- No new Shelly requests, polling changes, database migration or firmware update.

## v0.429 — Main switch available while the tent is offline

- Keep the configured main Shelly visible and switchable when the ESP or the tent is powered off, including after a backend restart or expiry of the ESP history.
- Persist the main Shelly address and generation independently of measurement retention. Automatically migrate the latest known configuration or remaining direct main-meter observation.
- Render the main switch before ESP-dependent dashboard requests complete. Use actual direct readings for the ON/OFF state; show an unavailable status rather than inventing OFF or zero when the Shelly itself cannot be reached.
- Preserve metering-only devices as read-only, administrator-only switching, explicit removal and controller-source changes.
- Maintain the existing Shelly polling interval, raw measurement precision and whole-Watt power charts; no firmware update required.
- If no prior controller configuration or direct observation remains, the main Shelly must be rediscovered while the ESP is reachable.

## v0.428 — Independent Shelly power history

- Move the dashboard's regular direct Shelly reads into bounded background workers with a 30-second cooldown per tent. Monitoring continues when the dashboard is closed or the ESP state endpoint is unavailable.
- Store timestamped direct Watt/Wh observations in PostgreSQL, independently of ESP climate measurements. Reuse the stored readings for dashboard cards and the existing main-meter projection; avoid duplicate regular dashboard reads.
- Preserve the existing power history before the first direct observation of each device. Keep genuine zero readings and null failures; never backfill invented measurements.
- Display all five power history charts in whole Watts, including legends and axis ticks. Keep live Shelly cards, stored measurement precision, energy totals, ESP regulation, climate/VPD and existing raw exports unchanged.
- Keep solid chart connections and no measurement-gap subtitle. Genuine Shelly/network outages can still cause missing observations.
- Create the new history table and indexes automatically, using the existing retention policy. No firmware or manual database migration is required.
- The 30-second cooldown is not a faster dashboard polling interval; background reads now also occur when no dashboard is open.

## v0.427 — Continuous Shelly power charts

- Connect all available power measurements with solid lines, regardless of the duration of missing readings.
- Remove the two-minute gap limit and the measurement-gap subtitle from all five Shelly power history charts.
- Keep actual timestamps, genuine zero values, null readings, and original measurement-only tooltips. Do not extrapolate before the first or after the last measured value.
- Preserve climate and VPD chart behavior, polling intervals, database history, exports, and firmware.
- Connections across missing readings are visual only; no additional measurements are stored.

## v0.426 — Independent tent polling

- Run up to four independent tent polling jobs; a timed-out controller no longer holds up every other tent.
- Keep one in-flight job per tent and the configured post-completion polling interval. No additional device requests are introduced; existing successful sampling may recover to the configured interval.
- Move the durable irrigation notification outbox into a separate worker; process grouped alerts outside the polling coordinator, retaining per-tent deduplication.
- Add stage-specific timeout diagnostics and slow-cycle durations without logging credentials or payloads.
- Keep existing per-tent controller operations sequential, retain irrigation and VPD behavior, and preserve real missing historical data.
- No database migration or firmware change. Controller or network outages can still cause real gaps.

## v0.425 — Shelly power history continuity

- Connect short, bounded gaps of up to two minutes with a solid line between real measurements for all five power charts.
- Keep longer gaps and missing start/end readings visible; never infer zero or invent Watt readings.
- Use actual timestamps on the power-chart time axis, including outages with no stored rows.
- Preserve real zero, remove duplicate mirror-axis tooltips, and show unavailable latest measurements as unavailable.
- No changes to Shelly polling, database contents, exports, controller commands, or permissions.

## v0.424 — Grow Guide pH, EC and temperature units

- Add a bilingual pH and EC reference across growth stages and growing media (soil, coco and hydroponics), with compact references in the individual phase chapters.
- Distinguish total mineral feed EC from source-water, substrate and runoff measurements; provide source links and describe the limitations of practical reference ranges.
- Add a Celsius/Fahrenheit selector using the existing `gt_temp_unit` preference. Convert all guide temperature values and ranges, including temperature differences, without changing VPD, pH or EC.
- Preserve all 20 chapters, search, responsive layout and light/dark themes.
- Keep the guide read-only; no controller commands, database migration or firmware changes.

## v0.423 — Irrigation notification expiry and retry protection

- Limit delivery to 60 minutes and one initial send plus ten retries.
- Persist discard status and migrate legacy outbox rows without deleting history.
- Preserve original event timestamps and restart deduplication.

## v0.422 — Configurable heap alerts and optional DNS

- Per-tent heap warning and recovery notification settings, with telemetry preserved.
- Optional GT_DNS_SERVER Compose override.
- Correct configuration-restore tent INSERT parameter alignment.

## v0.421 — Match green auto indicator to good VPD status

- Use the same theme-dependent green for `auto` and the good VPD range assessment; keep error orange and all behavior unchanged.

## v0.420 — Frameless VPD auto indicator

- Render the dashboard `auto` status as color-only text rather than a bordered badge; preserve the existing status endpoint and its semantics.

## v0.419 — VPD dashboard auto indicator

- Show `auto` in green when automation is enabled, orange when `last_status` indicates a failed attempt, and nothing when disabled/unavailable.
- Add an authenticated read-only, tent-scoped status GET that returns no plan values or credentials. The Dashboard refresh and tent-switch guards prevent stale or cross-tent status display.
- No ESP write or scheduler behavior changes.

## v0.418 — One-time drying target for optional VPD automation

- A phase-wide, user-adjustable drying target defaults to 0.90 kPa, applied via existing HMAC targetVPD write when currentPhase is 3 and automation is enabled.
- Ignore missing or changing drying-week values, preserving one-time phase claim tracking, cross-tent isolation, compatibility with old plans and no repeated override of manual edits.
- Show the drying target and last sync in DE/EN Setup, explicitly stating phases never switch automatically. Extended vegetative/flowering weeks keep the last target in their own phase and cannot trigger repeated HMAC writes or crossover into flowering. Maintain static CSP manifest and regression tests.

## v0.417 — Opt-in backend VPD control

- Add per-tent VPD weekly plan storage, read/write routes with admin protection, and poller reconciliation using signed ESP grow-profile writes.
- Isolate durable weekly claims per tent, prevent duplicate writes, ignore drying, and keep the automation disabled until explicitly configured and enabled.
- Include plans in encrypted backup import/export and add regression/CI tests.

## v0.416 — Minimize API host filesystem exposure

- Remove full repository mount from default Docker Compose; keep existing `/data` runtime binding and image-bundled changelog.
- Fail closed for enabled project download without a reviewed source; skip symlinks and case-variant secret names.
- Add opt-in numeric non-root runtime user setting without changing existing data ownership automatically.

## v0.415 — Enforced CSP, security headers, minimal container rights

- Use a fixed SHA-256 allowlist of first-party inline JavaScript plus same-origin external script URLs. Block other inline scripts and handler attributes; preserve legacy inline CSS for now.
- Move the Polling Errors tent selector to a safe data attribute, so its trusted JavaScript is identical across parameter values.
- Apply headers to all API outcomes (including unauthenticated responses), optional HSTS, and a read-only, capability-free API rootfs with writable /tmp and persistent /data.
- No ESP/Shelly/VPD/irrigation protocol, secret-encryption key, login rules or database migration changes.

## v0.414 — Trusted proxy login isolation and persistent TOTP replay guard

- Rate limit credential failures per account + verified client address instead of globally by username and proxy IP; use an explicit trusted-proxy allowlist for X-Forwarded-For and disable automatic Uvicorn proxy header trust.
- Add dummy Argon2 verification for unknown accounts and consume TOTP time steps atomically in PostgreSQL on login, administrator step-up and initial 2FA enrollment.
- No new API routes and no change to camera, devices, dashboards or existing encrypted backups.

## v0.413 — At-rest secret vault and encrypted backup format

- Seal and migrate sensitive PostgreSQL fields with Fernet using a deployment-only key; decrypt only at existing internal consumers.
- Return encrypted, restorable configuration backups and accept encrypted or legacy backups on import under the existing step-up requirement.
- Fail startup without a key; preserve camera previews, ESP/Shelly/HMAC operations, roles and 2FA.

## v0.412 — Camera preview HTTP 500 and Shelly light schedule HTTP 404 hotfix

- Restore `quote_plus` from `urllib.parse` after v0.411 accidentally removed a required preview dependency.
- Forward the existing light schedule GET endpoint from the production modular API to the legacy implementation.
- Add end-to-end modular ASGI tests; no device commands, database migrations, credential leaks or security fallback.

## v0.411 — Fresh security confirmation and safe QR enrollment

- Require server-side password (+ TOTP when applicable) confirmation for sensitive admin/auth/backup endpoints and protect modular routes with direct dependencies; expire proofs after five minutes or credential changes, lock out repeated failures.
- Remove TOTP seed from QR query strings, bind an opaque pending QR token and enrollment verification to the initiating session, and hide active seeds from routine auth settings.
- Add a bilingual modal that retries the exact request after confirmation, including the protected backup download. Guard sliding TTL refresh against reintroducing revoked sessions.

## v0.410 — PostgreSQL test isolation repair

- Keep installed psycopg2 intact when collecting security tests so the PostgreSQL integration suite uses its real driver in GitHub Actions. Add a guard test. Application logic unchanged.

## v0.409 — Device URL allowlists and guest confidentiality

- Hide camera RTSP credentials on guest `/tents` and `/latest` views, avoid Host-header-driven go2rtc links, enforce RTSP(S) and private device HTTP(S) URL validation, and block unsafe existing/backup entries at the use site.
- Disable redirect following and opaque response-body echo on controller actions; require admins directly on modular tent mutation routes.
- Stream CSV uploads under limit and bound login/guest passwords; use only X-Install-Token header during bootstrap.

## v0.408 — Fail-closed authentication and safe dynamic markup

- Deny protected requests with 503 instead of falling back to authentication disabled when auth configuration is unavailable, missing or invalid; harden direct administrator checks.
- HTML-escape dynamic tent, guest, Shelly, navigation and 2FA values before templating into the browser DOM.
- Remove anonymous read-only mode: require sessions for all app routes even if legacy auth-enabled=false, deny `/health` without a login, and reject attempts to disable login via settings API. Preserve signed-in guest read-only behavior and installer/login bootstrap.
- Add DB outage and XSS regression tests; preserve existing device protocols and ZIP/JSON export schema.

## v0.407 — Numbered camera labels and separate edit toolbar

- Move positioning/save/cancel controls out of the camera overlay into a bilingual admin bar above the picture. The image overlay retains only the Töpfe/Pots toggle.
- Hide strain text in fullscreen, draw only 1/2/3 in `camera-marked.jpg`, and keep pot-to-strain mapping in JSON. Existing schema, API, image sources and permissions are unchanged.

## v0.405 — Per-tent camera pot mapping
- Add `pot_positions_json`, authenticated camera-position API, responsive fullscreen drag interface and read-only guest rendering.
- Add optional `camera-marked.jpg` and `camera_snapshot.marked` ZIP metadata with image-safe label rendering, preserving camera originals and historical JSON.
- Import/export pot locations in backup and expose current configuration as `pot_positions` in analysis JSON.

## v0.404 — Export assigned pot strains for each tent

- Include the selected tent name and its three currently configured pot strain names in both analysis JSON and the JSON inside the analysis ZIP. Empty assignment slots remain empty, not guessed.
- Tag assignments with `pot_strains_source: current_tent_configuration` so consumers do not confuse present configuration with historical strains.
- Reuse the existing per-tent PostgreSQL `pot_strains_json` field. Preserve camera original/HDR, historic measurements, read-only routes, export size guard and existing permissions; no schema or ESP changes.

## v0.403 — Visible adaptive HDR-style camera images

- Increase adaptive tonality, local clarity and restrained colour in camera HDR exports and fullscreen only. Original JPEG untouched.

## v0.402 — Dual original + HDR-style camera export

- The analysis ZIP now includes `camera.jpg` unchanged plus `camera-hdr.jpg` from the *same* frame via conservative single-exposure tone mapping (not true multi-exposure HDR). No extra RTSP fetches.
- Keep up to 4K resolution for both, use high-quality JPEG for the HDR variant, and resize HDR only for extremely large inputs; keep image caps. Add structured `camera_snapshot.hdr` metadata and a bilingual note if rendering fails.
- Preserve the JSON-only API, old ZIP metadata fields, climate exports, authorization, database, firmware and existing controllers. Update DE/EN export-dialog hints.
- The fullscreen camera view additionally offers an opt-in `Original` / `HDR` toggle (German/English). It uses the same single-frame tone-mapping method as the ZIP and preserves the normal inline preview. HDR is fetched on demand through the existing preview endpoint's `hdr` flag; switch and 2K smart zoom stay supported.

## v0.401 — Camera snapshot in historical analysis ZIP

- Download a ZIP with the unchanged historical JSON and one current `camera.jpg` from the selected tent (when available), with UTC retrieval metadata and an explicit camera-unavailable note when the stream fails.
- Retain the original `/api/export/analysis` JSON endpoint for integrations; new `/api/export/analysis.zip` is used by the Dashboard. Bound camera size, timeout and format; never persist camera pixels or RTSP credentials.
- Preserve full camera-stream resolution and the original JPEG bytes where possible (max 20 MB ZIP image); only oversized sources are recompressed once or proportionally resized with LANCZOS.
- Bilingual export dialog, same read-only history/aggregation and permissions. No firmware/database/control changes.

## v0.400 — Clarify autoflower cuttings in GrowGuide

- Shorten and clarify the DE/EN autoflower propagation note: cuttings retain the mother plant's biological age, making cloning impractical for a full cycle.
- Reference text only; no changes to configuration, crop phase, VPD references, or control logic.

## v0.399 — Complete bilingual Grow-Guide

- Replace the old summary guide with the user-supplied full 20-chapter German reference and complete English translation, preserving its values and linked references.
- Add compact responsive navigation, chapter search and live DE/EN theme-aware viewing. Keep guide information independent of VPD control settings.
- All other routes, controls, API fields and database structures remain unchanged.

## v0.398 — Cancel tent editor

- Add localized Cancel/Abbrechen control in Setup tent editor; discard unsaved form values, clear secrets and reset edit context with no API calls.
- Reuse the same reset routine on successful save while keeping existing POST/PUT and response handling.

## v0.397 — Denser multi-column Setup overview

- Reflow existing Setup sections into space-efficient independent desktop columns and responsive tablet/mobile layouts without changing data or behavior.
- Preserve all existing field IDs, functions, routes and save/confirm actions. Browser geometry checks added.

## v0.396 — Compact, structured Setup

- Reorganize Setup into independent responsive sections with quick links (Appearance, Access & Users, Status Notifications, Backup, and Tents), reducing large whitespace caused by the old four-column grid.
- Use compact tent cards with existing Edit, Irrigation Plan and Delete actions; expand extended tent information only when requested. Keep the full Add/Edit form collapsed initially and open it automatically when editing; group existing fields without renaming selectors or changing payloads.
- Preserve i18n DE/EN, dark/light themes, authentication and HMAC permissions, backup, alerts, controller settings and irrigation plan modal. No database or ESP changes.

## v0.395 — Historical grow phase in analysis export

- Add historical `grow_phase` metadata to the export and each homogeneous time bucket: language-independent phase, week and early/late stage, German/English labels, and the VPD table reference range in kPa.
- Use the ESP's stored phase/week, with early weeks 1–2 and late from week 3 as in the VPD table. Drying has no stage or reference band; missing/invalid weeks remain unknown. The top-level phase is from the final exported sample, with its observation timestamp.
- For mixed buckets, output `grow_phase: null` and `grow_phase_counts` with sample counts per phase (including unknown); the aggregate metrics are not split or incorrectly assigned. Existing context, measurements, irrigation data and size guard remain intact. No database, ESP or dashboard behavior changes.

## v0.394 — Exhaust power in analysis export

- Export exhaust-fan power in watts as `points[].metrics.exhaust_watt` (average, minimum, maximum and valid sample count), using the same historical windows as climate and humidifier power. Keep `points[].shelly.exhaust.power_w` identical when the role exists.
- Accept the historical `cur.shelly.exhaust.watt` and `shelly.exhaust.watt` aliases; prefer the canonical `cur.shelly.exhaust.Watt`. Explicit stale/invalid freshness excludes readings. Real zero remains zero; missing or invalid power stays null. No power is inferred from switch state or live data.
- Retain the v1 format, existing sensor/irrigation exports, selected period and 1 MB size guard. No schema, controller or UI changes.

## v0.393 — Named external temperature and irrigation analysis export

- Add historical external DS18B20 temperature statistics by stored sensor name (°C, average/minimum/maximum/valid sample count). Names can differ by tent and across history; absent names fall back to DS18B20 and invalid readings remain null.
- Include ESP irrigation journal events for the selected tent and period, with original UTC and Europe/Berlin timestamps, receipt time, event type and export-local run reference. Include recorded irrigation settings and reported last-run date in the context timeline. Configured volume (ml), calibration, pump flags and timing come from nearby historical samples, not today's configuration. Actual dispensed volume is unavailable in the current firmware and remains null; no invented quantity or timestamp.
- Preserve v1 JSON compatibility, read-only scope and 1 MB cap. Adaptive windows retain journal events; if the export cannot fit, return HTTP 413 with a German/English prompt to choose a shorter period. No database schema or controller changes.

## v0.392 — Compact dashboard plant information

- Replace the dashboard plant-information text tooltip with a compact, responsive popover: pot and strain heading, two-column THC/CBD/genetics/flowering details, and separate effects and aroma sections.
- Keep German and English labels, themes, guest read access and existing strain values. Limit width to 350 CSS pixels and height to the visible viewport; wrap long text and allow vertical scrolling without truncation. Support touch close, outside click and Escape.
- Presentation-only change; database, strain management, CSV/backup formats and ESP control remain unchanged.

## v0.391 — Strain flowering time categories

- Add an optional flowering time selector: Short (up to 8 weeks), Medium (9–10 weeks), Long (from 11 weeks). German and English labels include the week ranges.
- Show the flowering category in the strain library and dashboard strain details.
- Persist language-independent category codes in PostgreSQL with an additive migration. Include them in CSV and configuration backup export/import. Legacy CSV imports and API updates without the field preserve existing values; older restored backups without the field default to unspecified.
- The category is informational only and does not change controller settings, schedules or grow-phase logic.

## v0.390 — Critical VPD dashboard status

- Add a red “kritisch” / “critical” status to the VPD dashboard tile for the existing pink outer reference bands, using the actual ESP VPD and the table’s two-decimal rounding (<0.40 or >1.60 kPa).
- Preserve existing phase/week assessments, nighttime priority, unavailable/drying states, night humidity tooltip, numeric VPD color, and the reference table itself. Theme-specific red text; no controller or data changes.

## v0.389 — VPD dashboard tile status

- Show short, colored VPD dashboard tile assessments: good (green), too low (light blue), too high (orange), and Night mode (deeper blue), in German and English.
- Keep existing phase/week limits, light-state detection, ESP values and the VPD reference table unchanged. Preserve the sustained nighttime humidity notice in the tile tooltip and the table.
- Use theme-specific text colors; refresh the script cache for the new release.

## v0.388 — Humidity history average

- Add a red/white dashed average line to the humidity history chart, matching temperature and VPD.
- Show the average, minimum and maximum of the displayed smoothed humidity series to one decimal place for the displayed time range; ignore missing/invalid readings and retain real zero values.
- Leave raw readings, sensor processing, history storage and controller behavior unchanged.

## v0.387 — Desktop Shelly layout

- Keep all configured Shelly cards in one desktop row with equal dynamic widths.
- Wrap card content as needed; scroll only the Shelly grid on narrow desktops.
- Preserve tablet/mobile layouts and device behavior.

# v0.354 — ESP-owned irrigation

- Make ESP plan/history authoritative; disable independent backend scheduling.
- Sign configuration and expiring manual commands with HMAC; fence stale revisions and verify durable results.
- Persist/deduplicate ESP events and notification intents before ACK; retry Pushover from a durable outbox with delayed-event labeling.
- Preserve the previous plan for explicit review/transfer and show stale offline state.
- Add signed-protocol, PostgreSQL transaction and UI-script tests.

# Changelog

Entries are maintained in project language (English/German as needed).

## v0.353

### Single save action for Grow Profile

- Replaced five separate Send buttons with a single **Save changes** button in the Grow Profile modal and standalone editor.
- The save action is enabled only when valid changes are present; unchanged fields are excluded from the authenticated partial PATCH.
- Multiple edits, including phase and date updates, are submitted together to avoid unnecessary intermediate controller states.
- Date Delete now marks the value for removal and can be undone before saving; only the final save transmits JSON `null`.
- Retained 0.5 °C / 0.1 kPa UI increments, bilingual labels, admin-only access, HMAC signing and stored/runtime verification.
- No database or firmware changes.
- Full test suite: 142 passed. Browser interaction checks passed at desktop and mobile widths.

## v0.352

### Narrower Grow Profile modal

- Reduced Grow Profile dialog maximum width to 560 px on desktop.
- Adjusted embedded form breakpoint so the two-column compact desktop layout is retained at the new width.
- Mobile uses available width and preserves touch targets, date actions, and responsive height.
- No controller protocol, database, or firmware changes.

## v0.351

### Compact Grow Profile dialog

- Reduced modal card spacing and used aligned, compact setting rows.
- Improved narrow-screen controls while keeping all five fields and explicit date deletion.
- Dialog height now follows content via a same-origin iframe size message, capped by the viewport.
- Preserved standalone layout, admin-only access and the HMAC write contract.

## v0.350

### Grow Profile editor as dashboard modal
- Replaced dashboard `Adjust / Anpassen` navigation with a responsive overlay dialog using the existing irrigation-plan modal interaction pattern.
- Embedded the existing single-value Grow Profile editor within the modal, while hiding standalone page chrome in modal mode.
- Kept the selected dashboard and camera stream active; refreshes telemetry when closing the dialog.
- Preserved all existing HMAC validation, admin-only rendering/endpoint permissions, 0.5 °C / 0.1 kPa steps, and explicit `null` date deletions.
- Kept legacy Grow Profile deep links working for bookmarks.
- Added modal layout, runtime rendering, and guest route regression tests; full suite 135 passed.
- Bumped application version to `v0.350`.

## v0.349

### 24-hour ESP heap CSV export
- Added an administrator-only **Download 24h CSV / 24h CSV herunterladen** action directly to the ESP Heap history card for each tent.
- The download contains all available, successful ESP polls within the last 24 hours, including UTC timestamps, uptime, free heap, minimum free heap, largest contiguous free block, total heap size, and the largest/free ratio.
- Reads existing `tent_state` JSONB history with no additional ESP polling, new database tables, or extra controller requests. Missing history yields a header-only CSV; sensor-invalid samples with valid heap metrics are retained.
- Protected the download endpoint in both the legacy and production (`main:app`) routes with explicit administrator authorization. No credentials or unrelated telemetry are exported.
- Regression coverage includes authenticated/guest export behavior, UTC CSV fields, missing metrics, router mapping, and admin-only UI rendering. Full suite: **128 passed**.
- Bumped the application version to `v0.349`.

## v0.348

### Heap warning deduplication
- Prevented repeated Pushover heap warnings for the same ongoing low-memory episode, even after the 60-minute cooldown.
- The monitor continues checking every poll; a new warning is possible only after stable recovery rearms the detector, still subject to the existing cooldown.
- Preserved the configured heap thresholds and the existing recovery notification.
- Added tests reproducing the two reported ESP heap values and the warning/recovery state transitions.
- Bumped the application version to `v0.348`.

## v0.347

### HMAC hint explains the Adjust interface
- Extended the bilingual HMAC dashboard hint to explain the purpose of the authenticated controller write interface.
- The hint now states that **Adjust / Anpassen** can change selected grow values directly on the GrowTent controller.
- Kept the existing explanation of HMAC request signing, integrity/origin verification, and the fact that HTTP transport is not encrypted.
- No HMAC, Grow Profile, authorization, or controller write behavior changed.
- Full automated test suite remains covered by the dashboard hint regression tests.
- Bumped the application version to `v0.347`.

## v0.346

### Optional Growlight power-drop warning
- Added an optional per-tent Growlight power warning in Setup.
- The configurable drop threshold defaults to `20 W` and accepts `1–1000 W`.
- The detector compares consecutive successful backend polls only while the Growlight reports ON in both samples; normal switch-off never triggers the warning.
- A drop must be strictly greater than the configured threshold (`20.0 W` does not alert at a `20 W` threshold; `20.1 W` does).
- Alerts are sent through the existing Pushover configuration and include tent name, previous Watt value, current Watt value, detected drop and configured threshold.
- One notification is sent per drop episode; the detector rearms after the light turns off or power recovers close to the pre-drop reference level.
- Failed/offline polls break the comparison chain to prevent false alerts after reconnects.
- Uses the existing `cur.shelly.light.isOn` and `cur.shelly.light.Watt` values from `/api/state`; no additional Shelly/controller polling was added.
- Added automatic database columns and backup schema v13 support for the per-tent warning configuration.
- Full automated test suite: `111 passed`; Setup JavaScript syntax check passed.
- Bumped the application version to `v0.346`.

## v0.345

### Mobile hint viewport positioning
- Keeps dashboard information popovers inside the visible mobile viewport.
- HMAC, temperature, VPD and other shared info hints now clamp horizontally and flip above the trigger when there is insufficient space below.
- Added viewport-aware sizing and wrapping for narrow screens without changing desktop behavior.
- Bumped the application version to `v0.345`.

## v0.344

- Fixed the mobile dashboard status tile so the `Anpassen` / `Adjust` button remains content-sized instead of expanding to the full row width.
- Desktop layout and Grow Profile behavior are unchanged.
- Added a regression test for the compact mobile button layout.
- Full automated test suite: `101 passed`.
- Bumped the application version to `v0.344`.

## v0.343

### HMAC status hint in Grow Phase card
- Added a compact green `HMAC` indicator in the top-right area of the Grow Phase card.
- The indicator is shown only when the tent Backend Write API is enabled, a controller URL is configured, and a stored HMAC secret is present.
- Added a bilingual info popover using the same dashboard hint mechanism as Temperature and VPD.
- The hint explains that HMAC signs write requests with a shared secret, verifies integrity and origin, and does not encrypt the HTTP connection.
- Added regression coverage for indicator placement, visibility conditions, green styling, and both German and English hint text.
- Full automated test suite: `100 passed`; dashboard JavaScript syntax check passed.
- Bumped the application version to `v0.343`.

## v0.342

### Grow Profile admin hardening and adjustment step sizes
- The dashboard `Anpassen` action is now rendered server-side only for real administrator sessions; guest dashboards receive no Grow Profile button element.
- `/grow-profile` and `/app?page=grow-profile...` are treated as administrator-only pages, and the Grow Profile page itself performs an additional real-admin session check.
- Existing `GET/PATCH /tents/{tent_id}/grow-profile` server-side admin checks remain in place, keeping write access protected independently of the UI.
- The `Anpassen` action now sits inside the dashboard status tile, immediately after `Status: OK`, instead of outside the tile.
- Target temperature adjustment now uses `0.5 °C` steps.
- Target VPD adjustment now uses `0.1 kPa` steps.
- Added client-side step validation so off-step values cannot be sent accidentally from the Grow Profile page.
- Added regression coverage for guest HTML rendering, direct Grow Profile access, shell-route access and the new adjustment increments.
- Full automated test suite: `98 passed`; dashboard and Grow Profile JavaScript syntax checks passed.
- Bumped the application version to `v0.342`.

## v0.341

### Dashboard Grow Profile action placement
- Moved the Grow Profile action out of the Grow Phase card and placed it directly to the left of the dashboard `Status: OK` display.
- Renamed the German action to `Anpassen` (`Adjust` in English).
- The action is now hidden unless the current user is an administrator, the tent Write API is fully configured, the ESP has a fresh successful connection, and the dashboard status is currently `OK`.
- The detached Grow Profile page and authenticated HMAC write/verification flow remain unchanged.
- Added regression coverage for the new position and ESP/status visibility gate.
- Full automated test suite: `93 passed`; dashboard JavaScript syntax check passed.
- Bumped the application version to `v0.341`.

## v0.340

### Grow Profile page routing hotfix
- Registered `/grow-profile` in the modular production `main:app` system router.
- Fixes the `{"detail":"Not Found"}` response when opening Grow Profile from a tent dashboard.
- Added regression coverage to ensure the production router exposes the detached Grow Profile page.
- Bumped the application version to `v0.340`.

## v0.339

### Simplified detached Grow Profile page
- Moved Grow Profile editing out of the dashboard content area into a dedicated CanopyOps page opened from the selected tent dashboard.
- Kept only a compact `Grow-Profil` action in the Grow Phase card; the technical controller/HMAC configuration remains in Setup.
- Simplified the editor to one setting per card: current value, new value and a single `Send` button.
- Removed the outgoing JSON preview, manual reload control, inline dashboard panel and the user-facing `Send and verify` wording. Controller verification continues automatically in the backend.
- Added explicit `Delete` actions only for flowering and drying dates so date removal still uses JSON `null` as required by the firmware contract.
- Added a responsive single-column mobile layout with full-width action buttons on small screens.
- Kept administrator gating, per-tent Write API readiness checks, HMAC signing, retry behavior and post-write `stored`/`runtime` verification unchanged.
- Updated UI regression coverage for the detached page and simplified send flow.
- Full automated test suite: `90 passed`.
- Bumped the application version to `v0.339`.

## v0.338

### Grow Profile editor moved into each tent dashboard
- Moved Grow Profile value editing out of Setup and into the selected tent dashboard.
- Added an administrator-only `Grow-Profil bearbeiten` action to the Grow Phase card when the tent write API is fully configured.
- Added a responsive inline editor directly below the dashboard top cards for target temperature, target VPD, current phase, flowering start and drying start.
- The editor reloads the authoritative controller state on open and continues to use the authenticated `/tents/{tent_id}/grow-profile` backend integration with post-write `stored`/`runtime` verification.
- Keeps the exact outgoing partial JSON visible before sending.
- Keeps date deletion explicit through dedicated delete controls that send JSON `null`; clearing an existing date field without selecting Delete is rejected in the UI.
- Keeps controller URL, enable/disable state and HMAC secret configuration in Setup, while operational Grow Profile changes are no longer offered there.
- Added single-column mobile/forced-mobile layouts with touch-friendly full-width action buttons.
- Added regression tests for dashboard placement, mobile layout, admin-only write access, explicit date deletion and the Celsius API contract.
- Full automated test suite: `88 passed`.
- Bumped the application version to `v0.338`.

## v0.337

### Authenticated GrowTent firmware write API (firmware v0.5.0+)
- Added per-tent configuration for the controller write API, including enable/disable state, controller address and a write-only 256-bit HMAC secret.
- Added authenticated partial writes for `targetTemperature`, `targetVPD`, `floweringStart`, `dryingStart` and `currentPhase` via the firmware `PATCH /api/backend/grow-profile` endpoint.
- Implemented the firmware HMAC-SHA256 contract exactly: compact body serialization once, SHA-256 body hash, raw 32-byte key decoded from 64-character lowercase hex, timestamp, cryptographically secure nonce and canonical request signing.
- Added strict validation for temperature/VPD ranges, phases, real ISO dates, explicit `null` date deletion and phase/date consistency.
- Added bounded retries for temporary controller conflicts; every retry receives a fresh timestamp, nonce and HMAC signature.
- Added post-`202 Accepted` verification against both `stored` and `runtime` values from `/api/settings/grow-targets` and `/api/settings/run-profile`; success is reported only after the controller confirms the requested fields.
- Added an admin-only Grow Profile editor in Setup with an exact outgoing JSON preview and explicit date-delete controls.
- Added controller error mapping and safe technical logging without HMAC secrets or signatures.
- Added `grow_write_audit` records with tent, backend user, changed field names, firmware request ID, HTTP result and verification status.
- Extended database initialization/backup schema for the new per-tent settings while keeping the HMAC secret redacted from exports.
- Added automated coverage for the mandatory HMAC test vector, validation/error cases, verification, timeout, fresh retry signing and secret/signature log redaction.
- Bumped the application version to `v0.337`.

## v0.336

### Hide disabled air sensor during dashboard connection failures
- Fixed the header air-sensor widget appearing with empty values when the `/air-sensor/current` request failed.
- Removed the fallback that incorrectly treated a failed request as an enabled/configured air sensor.
- The air-sensor widget now stays hidden when the sensor is disabled, when its configuration cannot be confirmed, or when the backend request itself fails.
- A configured and enabled air sensor still shows its normal offline state when the backend successfully reports a real sensor communication error.
- Added regression tests for the header fallback behavior.
- Bumped the application version to `v0.336`.

## v0.335

### Shelly heat-mat consumption history
- Added a dedicated heat-mat power history chart to the tent history view.
- Places the heat-mat history directly above the exhaust history.
- Uses `cur.shelly.heatmat.Watt` from stored `/stats` snapshots.
- Shows the chart only when a heat mat is configured or historical heat-mat values are available.
- Keeps the heat mat monitoring-only; no switching controls were added.
- Added regression tests for history payload, placement, visibility and localization.
- Bumped the application version to `v0.335`.

## v0.334

- Added first-class support for the Shelly heat-mat device exposed through `settings.shelly.heatmat.*` and `cur.shelly.heatmat.*`.
- Shows the heat mat in Shelly Control with state, power, energy, cost, IP address and Shelly generation.
- Added localized device names (`Heat mat` / `Heizmatte`) and a dedicated heat-mat icon.
- Added heat-mat activity/last-change tracking to the Shelly history scan.
- Added the heat mat to the direct Shelly state refresh so live power/state values are handled consistently with the other configured Shellys.
- Keeps the heat mat monitoring-only: no toggle button or backend toggle action is enabled for this device.
- The existing controller-side `/api/shelly/reset-energy` action remains the source of truth for resetting all configured Shelly energy counters, including the heat mat when supported by the controller firmware.
- Added regression tests for the heat-mat integration.
- Bumped the application version to `v0.334`.

## v0.333

### Shelly Flood low-battery warning
- Adds automatic Shelly Flood Gen4 battery monitoring whenever the existing Flood Pushover warning is enabled.
- Sends a grouped Pushover warning when a configured Flood sensor reports 7% battery or less.
- Limits low-battery warnings to at most once per tent/Flood sensor every seven days and persists the last notification time in PostgreSQL.
- Keeps the seven-day cooldown across backend/container restarts.
- Highlights the Flood status tile in yellow at 7% battery or less, while an active water alarm continues to take red priority.
- Adds no additional Setup option; the existing Flood warning switch controls both water and low-battery notifications.
- Bumped the application version to `v0.333`.

## v0.332

### About page release ordering and layout fix
- Makes the About page prefer the changelog bundled with the running container image instead of a potentially older host-mounted project changelog.
- Sorts version cards numerically in descending order so the newest releases are always shown first.
- Changes both recent and older release histories to a single full-width column for easier scanning.
- Keeps the six newest releases directly visible and the complete older history collapsible.
- Bumped the application version to `v0.332`.

## v0.331

### About page redesign
- Replaces the oversized hardcoded `Changes since v0.265` list with a structured About landing page.
- Adds an installed-version header and compact capability overview grouped by security, alerts, sensors/irrigation and data portability.
- Shows only the six newest releases directly on the page.
- Keeps the complete older release history available in a collapsible section.
- Improves desktop and mobile spacing, typography and release-card readability.
- Bumped the application version to `v0.331`.

## v0.330

### Security hardening
- Fixes an authentication bypass where `/auth/login` could create an administrator session without validating administrator credentials while global authentication was disabled.
- Makes Setup, `/config/*`, project ZIP downloads, poll-error diagnostics, Swagger/OpenAPI and 2FA QR rendering administrator-only even when normal dashboard authentication is disabled.
- Adds login rate limiting and caps invalid 2FA attempts per pre-authentication session.
- Revokes active administrator sessions after account disable/delete, password/username/2FA security changes, and configuration restores.
- Secures the session cookie with `HttpOnly`, `SameSite=Lax` and `Secure` by default.
- Disables project ZIP downloads by default and always excludes `.env`, `.env.*` and private key material when explicitly enabled.
- Re-enforces the `history_api_enabled` switch on `/api/history`.
- Binds the API host port to `127.0.0.1` by default through `GT_API_BIND_ADDRESS`, reducing direct reverse-proxy bypass exposure.
- Adds common security response headers.
- Adds security regression tests for anonymous writes, sensitive GETs, project download secrets, rate limiting, session revocation, history API enforcement and loopback binding.
- Bumped the application version to `v0.330`.

## v0.329

### Shelly Flood Gen4 Pushover alarm
- Adds a global Setup toggle for Shelly Flood Gen4 water alarms via Pushover.
- Triggers when `sensors.flood.alarm=true` or `sensors.flood.status="alarm"` for a configured Flood sensor.
- Sends one notification per tent for each continuous water-alarm episode and rearms only after the Flood returns to a non-alarm/dry state.
- Persists the active alarm state in PostgreSQL so container restarts do not cause repeated alerts.
- Groups simultaneous Flood alarms from multiple tents into a single Pushover message.
- Includes the tent name and Flood battery percentage when available.
- Does not send recovery notifications.
- Adds the Flood alert setting to backup/restore schema version 11 while keeping older backups compatible.
- Bumped the application version to `v0.329`.

## v0.328

### Shelly Flood Gen4 dashboard status
- Reads the new `sensors.flood.*` values already delivered by each tent `/stats` payload.
- Shows a compact Flood status in the tent dashboard header only when `sensors.flood.configured` is true.
- Displays `Flood: trocken/dry`, `Flood: WASSER/WATER`, or an unknown state based on `sensors.flood.alarm` and `sensors.flood.status`.
- Shows Flood battery percentage and the localized `lastSeen` timestamp underneath the status.
- Does not infer offline state from an old `lastSeen` timestamp because the battery-powered Shelly Flood Gen4 may sleep between events.
- Adds no separate polling of the Flood sensor.
- Bumped the application version to `v0.328`.

## v0.327

### Celsius/Fahrenheit temperature alert units
- Makes the global high-temperature threshold input follow the selected Setup temperature unit.
- Displays the threshold in °C or °F and converts it safely to Celsius for internal sensor comparisons.
- Stores the preferred alert display unit so server-side Pushover messages use the same unit.
- Converts both the threshold and measured temperatures in grouped Pushover alerts.
- Existing v0.326 configurations migrate automatically with Celsius as the default display unit.
- Bumped the configuration backup schema to version 10 while keeping older backups compatible.
- Bumped the application version to `v0.327`.

## v0.326

### Global high-temperature Pushover alarm
- Adds a global Setup toggle for high-temperature Pushover monitoring across all configured tents.
- Adds one global Celsius threshold shared by both supported temperature sensors.
- Monitors the main BME280 temperature and the DS18B20 external/root-zone temperature for every tent.
- Groups all newly over-threshold sensors from the same polling cycle into one Pushover message.
- Sends one warning per sensor for each continuous over-threshold episode and rearms automatically after that sensor returns to or below the configured threshold.
- Does not send temperature recovery notifications.
- Keeps the alert disabled by default on upgrade and preconfigures the threshold to `30.0 °C`.
- Includes the temperature alert configuration in backup/restore schema version 9.
- Bumped the application version to `v0.326`.

## v0.325

### Strain library CSV import
- Adds an admin-only CSV import action to the strain library.
- Accepts the same `Name, Genetics, THC, CBD, Effects, Aroma` format produced by the existing CSV export, including quoted multiline fields.
- Imports by strain name: missing strains are created, existing strains are updated and unchanged strains are left untouched.
- Existing strains that are not present in the imported CSV are not deleted.
- Rejects invalid UTF-8 CSV files, missing `Name` headers and duplicate strain names within the same import.
- Registers the CSV import endpoint in the production modular API router.
- Bumped the application version to `v0.325`.

## v0.324

### Administrator overview and modular route fix
- Fixes `404 Not Found` when loading the administrator list in the production modular API server.
- Registers all `/config/admins` CRUD and per-admin 2FA routes in `routes/system.py`.
- Adds a compact overview of active administrators and their individual 2FA state in Setup.
- Keeps the detailed per-admin edit cards below the overview.
- Bumped the application version to `v0.324`.

## v0.323

### Clear per-administrator access and 2FA management
- Removes the visible legacy single-admin username/password editor from Setup.
- Removes the separate global 2FA and global recovery-code cards from Setup.
- Keeps only the global authentication enable/disable switch in the Access card.
- Moves username, password, active state, 2FA setup/disable and recovery-code actions directly into each administrator card.
- Displays each administrator's 2FA state directly on that administrator card.
- Displays QR enrollment and newly generated recovery codes inside the matching administrator card so settings cannot be confused between users.
- Marks the currently signed-in administrator in the administrator list when available.
- Self-heals the legacy single-admin migration whenever the administrator list is loaded, covering partial v0.322 upgrades where `app_admin_users` remained empty.
- Keeps the legacy `app_auth_config` admin fields only as an invisible rollback compatibility mirror.
- Bumped the application version to `v0.323`.

## v0.322

### Multiple administrators with per-user 2FA
- Adds persistent multiple administrator accounts via the new `app_admin_users` table.
- Each administrator has an independent username, password, active state, TOTP secret and recovery-code set.
- Adds administrator management to Setup, including create, edit, password change, enable/disable, delete, 2FA enrollment/disable and recovery-code regeneration.
- Prevents disabling or deleting the last active administrator and prevents deleting the currently logged-in administrator account.
- Automatically and idempotently migrates the pre-v0.322 single administrator from `app_auth_config` on startup.
- Preserves the existing password hash, 2FA state, TOTP secret and recovery-code hashes during migration, so existing credentials continue to work without re-enrollment.
- Keeps the legacy single-admin fields synchronized with the oldest active administrator as a rollback compatibility mirror.
- Updates login and recovery-code consumption to use the specific administrator account and its own 2FA configuration.
- Extends configuration backup/restore to schema version 8 with all administrator accounts.
- Restores old backups without an `admins` section by migrating their legacy single-admin record automatically.
- Bumped the application version to `v0.322`.

## v0.321

### Configurable low soil moisture alerts
- Adds a Setup checkbox to enable or disable the daily low-soil-moisture Pushover warning.
- Keeps the option enabled by default for existing installations and persists it in PostgreSQL and configuration backups.
- Each alert entry now explicitly includes the tent name, pot number and measured moisture value.
- Keeps grouping newly-triggered sensors into as few Pushover messages as possible, with one alert per pot and calendar day and no recovery notification.
- Keeps low-soil-moisture alerts suppressed during the drying phase and for stale/disconnected sensors.
- Bumped the application version to `v0.321`.

## v0.320

### Low soil moisture Pushover alerts
- Sends a Pushover warning for valid soil moisture readings below 25% when the grow phase is not drying.
- Suppresses disconnected (`nak`) and stale (`bad`) soil sensor values from low-moisture notifications.
- Groups all newly-triggered low soil moisture sensors from the same polling cycle into one Pushover message.
- Limits each sensor to one low-moisture notification per calendar day and persists the daily cooldown in PostgreSQL so restarts do not reset it.
- Does not send recovery notifications when soil moisture returns above the threshold.
- Bumped the application version to `v0.320`.

## v0.319

### Stale soil sensor indication
- Shows `bad` when a soil moisture sensor's `last_measurement_at` value is more than five minutes old.
- Gives the stale `bad` state precedence over the disconnected `nak` state so an outdated sensor is clearly identified as stale.
- Keeps the raw ADC value, sensor name and update age visible for diagnostics.
- Normalizes the ESP8266 `YYYY-MM-DD HH:mm:ss` timestamp format before calculating its age in the browser.
- Bumped the application version to `v0.319`.

## v0.318

### Disconnected soil sensor display
- Shows `nak` for ESP8266 soil moisture sensors that report `sensor_status: not_connected` or `sensor_plausible: false`.
- Preserves the raw ADC value and sensor name so disconnected sensors remain diagnosable from the dashboard.
- Fixes JavaScript `null` moisture values being converted to `0.0 %`.
- Keeps missing/disconnected moisture samples out of the soil moisture history instead of recording them as zero.
- Bumped the application version to `v0.318`.

## v0.317

### Mobile soil moisture header overflow
- Prevents the soil moisture card update text from overflowing past the card on narrow mobile screens.
- Stacks the soil moisture card header rows vertically on mobile so the pot label and update text stay inside the card.
- Keeps the desktop layout improvements from v0.316 unchanged.
- Bumped the application version to `v0.317`.

## v0.316

### Soil moisture desktop button spacing
- Removes the extra dedicated desktop button row in live soil moisture cards.
- Pins the admin-only `Open` button directly into the bottom-right corner on desktop to reduce the empty highlighted area next to it.
- Keeps the compact mobile soil moisture card layout introduced in v0.315.
- Bumped the application version to `v0.316`.

## v0.315

### Soil moisture card spacing and mobile headers
- Reduces unused vertical space in desktop soil moisture cards by letting each card size to its content instead of stretching.
- Keeps the admin-only `Open` action close to the sensor details while remaining bottom-right aligned within the content.
- Prevents the pot name and update text in soil moisture card headers from breaking across lines on mobile layouts.
- Bumped the application version to `v0.315`.

## v0.314

### Dedicated soil moisture sensor row
- Moves the live soil moisture sensor cards into their own dashboard row below the primary measurement cards.
- Keeps up to three soil moisture cards side by side on desktop without shrinking the temperature, humidity, VPD, tank temperature and tank level cards.
- Uses two columns on tablet-sized screens and one column on mobile/forced-mobile layouts.
- Bumped the application version to `v0.314`.

## v0.313

### Soil moisture cards per sensor
- Shows each live soil moisture sensor in its own dashboard card instead of stacking multiple sensors inside one shared card.
- Keeps the per-card pot label, moisture value, raw value, sensor name and admin-only `Open` button.
- Opens each configured soil sensor in a new browser tab and keeps the button disabled for guests.
- Bumped the application version to `v0.313`.

## v0.312

### Admin-only soil sensor links
- Adds a short `Open` / `Öffnen` button at the bottom-right of each live soil moisture sensor area.
- Opens the configured sensor address as `http://<sensor-ip>` in a new browser tab.
- Keeps the button disabled for guest sessions; only administrators can open the sensor UI from the dashboard.
- Bumped the application version to `v0.312`.

## v0.311

### Soil moisture sensor detail restore
- Restores the ESP soil sensor name below the raw value in the live soil moisture tile.
- Keeps the pot label as the title for single-sensor soil moisture tiles.
- Bumped the application version to `v0.311`.

## v0.310

### Soil moisture live tile title cleanup
- Uses the pot label as the live soil moisture tile title when exactly one soil sensor is shown.
- Removes the duplicate inline pot label for single-sensor soil moisture tiles.
- Removes the lower ESP sensor-name detail string from the live soil moisture tile while keeping the raw value line.
- Bumped the application version to `v0.310`.

## v0.309

### Soil moisture tile alignment
- Aligns the live soil moisture tile layout with the other dashboard tiles by placing the moisture value on the left.
- Keeps the raw value and sensor name stacked below the value in left-aligned lines.
- Bumped the application version to `v0.309`.

## v0.308

### Soil moisture history labels
- Shows `Pot 1`, `Pot 2` and `Pot 3` in the soil moisture history chart legend/tooltips instead of the raw ESP sensor names.
- Keeps the stable configured pot-slot assignment introduced in v0.307 for both live cards and history rendering.
- Bumped the application version to `v0.308`.

## v0.307

### Stable soil sensor pot assignment
- Preserves all three configured soil sensor slots, including empty slots, so a sensor assigned to Pot 2 or Pot 3 no longer collapses to Pot 1.
- Adds the configured `pot_index` to polled soil sensor values and carries it into history data.
- Uses the configured pot slot for the live tile label and sensor color.
- Keeps backward compatibility with existing compact sensor lists; re-saving the setup once establishes the intended fixed slot mapping.
- Bumped the application version to `v0.307`.

## v0.306

### Soil sensor detail line layout
- Places the raw ADC value and ESP soil sensor name on separate lines in the live soil moisture tile.
- Keeps the sensor name directly below the raw value for improved readability.
- Bumped the application version to `v0.306`.

## v0.305

### Soil moisture tile labels
- Uses the configured soil sensor slot order to label the live moisture tile as `Topf 1/2/3` or `Pot 1/2/3` instead of the raw ESP sensor identifier.
- Keeps only the raw ADC value in the bottom detail line and removes the appended pin/firmware metadata.
- Shows the ESP soil sensor name in the bottom-right detail position of the live moisture tile.
- Bumped the application version to `v0.305`.

## v0.304

### Soil sensor IP setup ergonomics
- Allows saving soil sensor IPs without retyping tent name and source URL when editing an existing tent.
- If exactly one tent exists, entering only soil sensor IPs updates that tent automatically.
- Shows a clearer message when multiple tents exist and no tent has been selected for editing.
- Bumped the application version to `v0.304`.

## v0.303

### Soil sensor setup persistence
- Fixes saving soil moisture sensor IPs through the active modular `/tents` API path.
- Returns configured soil sensor IPs from `/tents` so the setup list and edit form stay populated after saving.
- Bumped the application version to `v0.303`.

## v0.302

### Per-sensor ESP8266 soil sensor IPs
- Adds per-tent setup fields for up to three dedicated soil moisture sensor IPs.
- Polls each configured ESP8266 sensor at `http://<sensor-ip>/api/current-values` every 40 seconds instead of deriving the endpoint from the tent controller URL.
- Includes configured soil sensor hosts in backup/export/import and keeps the v0.301 live tile/history chart behavior.
- Bumped the application version to `v0.302`.

## v0.301

### Soil moisture sensors
- Polls each tent controller's `/api/current-values` endpoint every 40 seconds for up to three soil moisture sensors.
- Stores soil moisture readings in the normal tent history payload so dashboard history includes all detected sensors.
- Adds a live soil moisture dashboard card and a multi-line soil moisture history chart with distinct colors per sensor.
- Bumped the application version to `v0.301`.

## v0.300

### Date-only grow phase dates
- Shows the calculated grow and phase dates as plain localized dates without weekday prefixes.
- Removes the extra `Date`/`Datum` label from the day/week/date display.
- Bumped the application version to `v0.300`.

## v0.299

### Grow date display
- Shows calculated start dates next to the grow and current phase day/week values in the grow phase tile.
- Keeps the existing day/week values and adds the localized date derived from the reported grow or phase day.
- Bumped the application version to `v0.299`.

## v0.297

### Compact mobile air sensor header
- Optimizes the air sensor header widget for mobile view.
- Uses smaller spacing and a compact 2x2 value grid on narrow screens.
- Hides the PM unit suffix on mobile so the outside values no longer dominate the header.
- Bumped the application version to `v0.297`.

## v0.296

### Light cycle in grow phase tile
- Shows the configured Shelly light schedule as a light/dark cycle in the grow phase tile, for example `18/6` or `12/12`.
- Derives the value from the existing controller light schedule line when possible and falls back to the cached Shelly `Schedule.List` endpoint.
- Extends the Shelly schedule parser with OFF time and light/dark duration metadata.
- Bumped the application version to `v0.296`.

## v0.295

### Air sensor header placement
- Moves the compact air sensor widget behind the CanopyOps application name in the header.
- Bumped the application version to `v0.295`.

## v0.294

### Optional Luftdaten air sensor integration
- Added optional Sensor.Community/Luftdaten DNMS-compatible live air sensor settings and current-value API endpoints.
- Maps PM10, PM2.5, temperature, humidity, age and software version from `/data.json` with parser fallbacks and last-valid-value retention.
- Caches successful sensor reads for 180 seconds, throttles failed retries for 30 seconds, blocks unsafe server-side hosts and redirects, and uses short HTTP timeouts.
- Added setup controls and a compact header widget for current air sensor values.
- Bumped the application version to `v0.294`.

## v0.293

### Persistent guest pot strain clicks
- Keeps dashboard pot strain buttons enabled when the 30-second guest refresh reapplies read-only button restrictions.
- Prevents clickable pot strain names from becoming disabled after the first refresh cycle.
- Bumped the application version to `v0.293`.

## v0.292

### UI preferences route restore
- Adds the missing modular `GET /ui/preferences` and `POST /ui/preferences` route forwarding.
- Removes the 404 browser-console errors from guest display mode preference loading/saving.
- Bumped the application version to `v0.292`.

## v0.291

### Repeatable pot strain clicks
- Prevents the dashboard strain detail popover from intercepting pointer events after it opens.
- Keeps guest users able to click pot strain links repeatedly without needing to dismiss the popover first.
- Bumped the application version to `v0.291`.

## v0.290

### Guest pot strain details
- Keeps dashboard pot strain links active for guest users so they can open the strain detail popover.
- Adds Cereal Milk, Green Poison and Oreoz to the bundled default strain library.
- Bumped the application version to `v0.290`.

## v0.289

### Favicon cache refresh
- Versioned the browser favicon links with the application version.
- Added no-cache headers to the SVG favicon response and ico redirect so browser tabs refresh the icon reliably.
- Bumped the application version to `v0.289`.

## v0.288

### Browser tab favicon
- Added explicit favicon links to the web UI pages.
- Added `/favicon.ico` as a compatibility redirect to the existing SVG favicon.
- Bumped the application version to `v0.288`.

## v0.287

### Board-aware irrigation pump mapping
- Supports both irrigation relay layouts: pump 1/2/3 on relays 6/7/8 for legacy 8-relay controllers and on relays 1/2/3 for ESP32-S3-Relay-6Ch controllers.
- Evaluates `irrigation.pump1.enabled`, `irrigation.pump2.enabled` and `irrigation.pump3.enabled` independently of the physical relay numbering.
- Renders disabled pumps gray and non-clickable on both supported board layouts.
- Prevents bypassing pump restrictions through the generic relay toggle endpoint on 6-channel controllers.
- Shows relays 4/5/6 as normal relay controls on ESP32-S3-Relay-6Ch controllers.
- Enables irrigation plan/start controls for both supported irrigation layouts while keeping tank ping specific to the legacy 8-relay layout.

## v0.286

### Disabled irrigation pump handling
- Evaluates `irrigation.pump1.enabled`, `irrigation.pump2.enabled` and `irrigation.pump3.enabled` from the latest controller state.
- Maps pump 1/2/3 to relay 6/7/8 and renders disabled pumps gray and non-clickable in the dashboard.
- Displays `Disabled` / `Deaktiviert` instead of an ON/OFF state for disabled pumps.
- Rejects direct backend 10-second trigger requests for disabled pumps while remaining backward compatible when the enable flags are absent.

## v0.285

### Sanitized Shelly schedule error responses
- Sanitized the on-demand Shelly schedule endpoint so internal exception details are not returned to clients.
- Kept server-side diagnostics while returning a generic `Shelly schedule unavailable` or `Shelly schedule read failed` message to the web UI/API.
- Addresses the CodeQL `Information exposure through an exception` alert in `api/app.py`.

## v0.284

### 50/50 genetics option for strains
- Added `50/50` as an allowed genetics value for cannabis strains.
- Added the new value to the strain library editor dropdown.
- Normalized imported values such as `50-50`, `50:50`, `5050` and `balanced` to `50/50`.
- Kept existing `Sativa`, `Indica`, `Sativa-hybrid` and `Indica-hybrid` values unchanged.

## v0.281

### Release version bump and deployment metadata
- Bumped the application version to `v0.281`.
- Carries forward the direct Shelly toggle timeout hotfix from v0.280.
- Updated pinned image examples in the deployment documentation to `v0.281` while keeping Compose defaults on `latest`.

## v0.280

### Direct Shelly toggle hotfix
- Uses direct Shelly switching for configured light, humidifier, heater, fan and exhaust devices.
- Avoids controller action proxy timeouts when toggling Shelly devices from the web interface.
- Keeps the legacy controller proxy as fallback when a device has no Shelly IP configured in the latest controller state.

## v0.279

### Shelly toggle response normalization
- Normalized Shelly toggle responses for `main`, `light`, `humidifier`, `heater`, `fan` and `exhaust`.
- Proxied Shelly devices now expose controller response fields under `state`, including `state.isOn`.
- Backend `ok` now becomes `false` when the controller response reports `response.ok == false`.

## v0.278

### English About page summary
- Translated the About page summary section from German to English.
- Added the v0.278 summary item to keep the overview aligned with the current version.
- Keeps the full changelog below the summary section.

## v0.277

### About page release summary
- Added a compact About page summary of the main changes from v0.265 to the current version.
- Highlights strain library changes, pot assignments, dashboard stream updates, fullscreen metrics and exhaust history improvements.
- Keeps the full changelog below the new summary section.

## v0.276

### Conditional dashboard exhaust history
- Shows the exhaust history chart only when the exhaust Shelly is configured or exhaust history values exist.
- Keeps the dashboard cleaner for setups without an exhaust device.
- Preserves German and English labels for the exhaust history card.

## v0.275

### Dashboard exhaust history
- Added an exhaust power history chart to the dashboard.
- Uses the existing history range selector and displays values from `/tents/{tent_id}/history`.
- Added German and English UI labels for the new chart.

## v0.274

### Live climate metrics in fullscreen camera preview
- Added live temperature and VPD values to the fullscreen camera preview header.
- Keeps the climate values outside of the camera image so they do not cover the top-right area of the picture.
- Refreshes the fullscreen climate values continuously from `/tents/{tent_id}/latest`.

## v0.273

### Refine dashboard pot strain links
- Changed the dashboard pot strain display so only the strain name is clickable.
- Removed the underline styling from the strain link.
- Pot labels remain plain text, for example `Topf 1: Blue Dream`.

## v0.272

### Fix dashboard strain detail JavaScript escaping
- Fixed JavaScript string escaping in the dashboard strain detail popover.
- Resolves `Uncaught SyntaxError: Invalid or unexpected token` on the embedded dashboard page.

## v0.271

### Clickable dashboard pot strains
- Made pot strain names below the dashboard camera stream clickable.
- Opens a popover, matching the existing info hint style, with the selected strain's genetics, THC, CBD, effects and aroma values.
- Loads strain details from the database-backed strain library without translating the stored strain values.

## v0.270

### Fix stream pot strain placeholder
- Added the missing dashboard placeholder element below the camera stream preview.
- Ensures the compact pot strain list can render under the live image.

## v0.269

### Stream pot strain display cleanup
- Removed the leading `Pot strains` / `Topf-Sorten` prefix below the camera stream.
- The dashboard now displays only the compact pot list, for example `Topf 1: Blue Dream · Topf 2: Critical Kush · Topf 3: Lemon Haze`.

## v0.268

### Show pot strains below camera stream
- Added pot strain display below the live camera preview in the dashboard stream card.
- Included `pot_strains` in the `/tents/{tent_id}/latest` response.
- Localized the pot strain labels in the dashboard for German and English UI languages.

## v0.267

### Database-backed strain library
- Moved the strain library source of truth from `data/strains.csv` to PostgreSQL.
- Seeded the database from `data/strains.csv` only when the strain table is empty.
- Kept `/strains.csv` as a live export of the database-backed strain library.
- Included database-backed strains in configuration backup/restore.
- Kept three-pot strain assignments stored in PostgreSQL and fixed the modular tent update service path.

## v0.266

### Pot strain assignment and localized strain page
- Added three pot strain assignments per tent in setup, backed by `pot_strains_json`.
- Included pot strain assignments in tent API responses and configuration backup/restore.
- Restored German/English UI labels for the strain library page while keeping CSV values unchanged.
- Kept guest users read-only on the strain library page and write-protected through existing guest restrictions.

## v0.265

### English-only strain CSV
- Replaced the bilingual strain CSV columns with single English columns: `Name`, `Genetics`, `THC`, `CBD`, `Effects` and `Aroma`.
- Converted the bundled strain library to English content from the previous `Effects_EN` and `Aroma_EN` fields.
- Updated the API payload, web editor and backup import normalization for the simplified strain schema.
- Kept backward-compatible reading/import for existing bilingual CSV and backup data.

## v0.263

### Dominant hybrid classification
- Replaced the generic `Hybrid` value with `Sativa-hybrid` and `Indica-hybrid`.
- Reclassified the existing hybrid strains by their dominant genetics.
- Kept backward-compatible normalization for legacy hybrid values.

## v0.262

### Hybrid genetics option
- Added `Hybrid` as a third allowed genetics value.
- Added the option to the strain editor select field.
- Reclassified explicitly mixed strains while retaining dominant Sativa/Indica classifications.

## v0.261

### Simplified genetics classification
- Replaced the German and English genetics fields with one `Genetik` field.
- Restricted genetics values to `Sativa` or `Indica`.
- Added backward-compatible reading and backup import for the previous genetics fields.

## v0.260

### Simplified strain library
- Removed the source field from the strain CSV schema, API, web editor and strain cards.
- Existing CSV files with a legacy `Quelle` column remain readable.

## v0.259

### Expanded default strain library
- Expanded the default CSV library from 8 to 24 strains.
- Split genetics into German and English fields and added a source URL.
- Renamed the German effects column to `Wirkung_DE`.
- Added backward-compatible reading of the previous eight-column CSV schema.
- Extended the bilingual web editor and configuration backup format for the new fields.

## v0.258

### Default strain CSV
- Added `data/strains.csv` to the repository so new installations include the default strain library.
- Included the eight existing strain records as initial CSV data.

## v0.257

### CSV-backed strain library
- Moved strain records from PostgreSQL to the persistent `data/strains.csv` file.
- Expanded the library to Sorte, Genetik, THC, CBD, Effexts_DE, Effects_EN, Aroma_DE and Aroma_EN.
- Added bilingual web editing and direct CSV download.
- Added automatic migration of existing strain names and effects on first start.
- Updated configuration backup and restore for the expanded strain format.

## v0.256

### Strain library
- Added a dedicated bilingual Strains / Sorten navigation tab.
- Added persistent strain records with name and effect.
- Added create, edit, delete and read-only guest workflows.
- Included the strain library in configuration backup and restore.

## v0.255

### Fullscreen ASMR volume control
- Added a 0-100% volume slider next to the fullscreen ASMR play/pause button.
- Set a moderate default volume of 50%.

## v0.254

### Fullscreen ASMR playback
- Added an ASMR play/pause button to the camera fullscreen preview.
- Added the bundled `thunderstorm.mp3` track with continuous loop playback after an explicit user click.
- Audio playback is stopped and released when the fullscreen preview window closes.

## v0.253

### Security hardening
- Removed hardcoded weak PostgreSQL credentials from both Compose files. Deployments now require a `.env` file with deployment-specific `POSTGRES_*`, `DATABASE_URL`, and `INSTALL_API_TOKEN` values.
- Removed weak fallback `DATABASE_URL` values from the API and Docker auth helper; placeholder or known weak default database URLs are rejected at runtime.
- Added first-run install token protection. `POST /api/install` now requires `INSTALL_API_TOKEN` by default via the install form, `X-Install-Token`, query parameter, or request body.
- Added `.env.example` with placeholder-only values and production replacement guidance.
- Replaced raw dictionary request bodies in tent create/update and irrigation-plan routes with strict Pydantic models that reject unexpected fields.
- Updated deployment docs to clearly mark secrets and connection strings as placeholders that must be replaced.

## v0.252

### Security hardening
- Redacted `shelly_main_password` from tent list/create/update API responses.
- Added `has_shelly_main_password` so clients can display whether Shelly credentials are configured without exposing the secret.
- Tent updates now keep the stored Shelly password when the password field is omitted or left empty; send `shelly_main_password_clear=true` to remove it explicitly.
- Redacted Shelly passwords from configuration backup exports.
- Replaced `alexxit/go2rtc:latest` with a pinned immutable go2rtc image reference in both Compose variants.

### Dashboard version sync
- Bumped the application version to `v0.252`.
- Ensured the dashboard/setup version display uses the current `APP_VERSION` value.
- Updated deployment documentation examples to reference the `v0.252` image tag.

## v0.251

### Authentication password hashing hardening
- Replaced admin and guest password storage with Argon2id hashes.
- Replaced 2FA recovery-code storage with Argon2id hashes.
- Removed legacy password-hash verification from login and recovery flows.
- Updated the Docker auth helper to write Argon2id hashes only.
- Added `argon2-cffi` to the API runtime dependencies.
- Legacy password hash formats are intentionally not migrated; reset admin access with `manage_auth.py` when upgrading an older database.

## v0.250

### Initial install API
- Added a first-start `/install` page for creating the initial admin username and password.
- Added `/api/install` bootstrap endpoints that are available only until the first admin password is stored.
- The install API enables authentication, stores the trimmed admin username, validates password confirmation, and creates an admin session after setup.
- Added `INSTALL_API_ENABLED=false` as an optional environment switch to disable the bootstrap endpoint entirely.
- Updated documentation for the first-start installation flow.

## v0.249

### English README refresh
- Restored the README to English.
- Kept the expanded deployment, networking, authentication, backup and troubleshooting documentation.
- Clarified that irrigation uses normal water pumps.
- Kept publication-specific GitHub push/tag/release instructions out of the README.

## v0.248

### Documentation update for water-pump based irrigation
- Updated the README to document normal water pumps as the supported irrigation hardware.
- Expanded deployment, networking, authentication, backup and troubleshooting documentation.
- Kept publication-specific GitHub push/tag/release instructions out of the README.

## v0.247

### Docker network exposure hardening
- Removed host-published `go2rtc` ports from both Docker Compose files.
- `go2rtc` now stays reachable only inside the Docker Compose network via `go2rtc:1984` / `go2rtc:8554`.
- The API remains the only host-published service port (`8088:8080`).
- Added deployment verification steps to confirm that DB and go2rtc do not expose host ports.

## v0.246

### Multi-arch image release workflow
- Added GitHub Actions workflow to build and push the API image for `linux/amd64` and `linux/arm64`.
- Release tags like `v0.246` now publish both the version tag and `latest` to GHCR.
- Added `docker-compose.images.yml` for production deployments that pull a prebuilt image instead of rebuilding on the target host.
- `docker-compose.images.yml` defaults to `ghcr.io/syschelle/growtent-backend-api:latest` and can be pinned with `GT_API_IMAGE=ghcr.io/syschelle/growtent-backend-api:v0.246`.

## v0.245

### Admin username handling for setup and Docker reset helper
- Setup UI now trims the admin username in-place before validation and saving, so accidental leading/trailing spaces are not persisted or shown after save.
- `api/manage_auth.py set-admin` now preserves the currently configured admin username when `--username` is omitted.
- Docker reset examples now distinguish between keeping the existing username and explicitly setting/changing it.

## v0.244

### Admin password setup hardening and Docker reset helper
- Setup now uses dedicated new-password fields instead of current-password autofill hints for the admin password.
- Added password confirmation before the admin password is changed from Setup.
- Added `api/manage_auth.py` for Docker-based auth status checks and admin password resets, including optional 2FA reset.

## v0.243

### Irrigation plan update no longer triggers immediate auto-run
- Updating irrigation plan values no longer causes an immediate schedule-triggered watering.
- If no manual `last_run_date` is provided while saving plan changes, backend now baselines `last_run_date` to today for enabled/changed plans.
- This prevents the scheduler from treating the plan as overdue right after edits.
- Manual `last_run_date` input remains fully respected.

## v0.242

### Shelly “Last update” now prefers direct activity timestamps
- Dashboard Shelly cards now prefer a direct Shelly-derived activity timestamp for the `Update` line.
- Activity is tracked when direct poll reports `isOn=true` or `Watt > 0.5`.
- Fallback remains safe: if no direct activity timestamp is available, UI falls back to DB-derived `last_activity` / `last_switches`.
- This reduces stale-looking timestamps during short on/off cycles that are missed in `/api/state` snapshots.

## v0.241

### VPD parity: Live tile aligned with VPD history channel
- Dashboard live VPD tile now prefers `sensors.smoothed.vpdKpa` (with fallback to `sensors.cur.vpdKpa`) to match history semantics.
- History pipeline now avoids backend re-calculating VPD from temperature/humidity when VPD channel is missing.
- History fallback order is now explicit and channel-based: `vpd_smoothed -> vpd_cur -> vpd_raw`.
- Goal: prevent systematic offsets between `VPD` tile and last point in `VPD History`.

## v0.240

### Shelly cards: direct-read first with safe one-time fallback
- Dashboard Shelly cards now await direct Shelly device reads (`/tents/{tent_id}/shelly/direct-all`) before rendering values.
- This prevents Shelly card state/power display from being sourced primarily from stale controller `/api/state` payload values.
- Added a one-time fallback guard so UI can still show existing values once if direct Shelly read is temporarily unreachable.

## v0.239

### Guest UX follow-up adjustments
- Setup page in guest mode now shows only the `Appearance` tile; all other setup cards/sections are hidden for guests.
- Restored `Open fullscreen` availability for guest users in dashboard stream actions.
- Improved guest badge (`Gastmodus aktiv`) contrast for light theme.
- Unified action button typography so link-style action buttons (e.g. `Open fullscreen`) match regular button weight/style.

## v0.238

### Guest setup link visibility in app shell
- Restored `Setup` navigation link visibility for guest users in `/app` shell.
- Removed guest-only forced redirect from `setup` page to `dashboard` in shell routing.
- Guest write restrictions remain enforced server-side.

## v0.237

### Guest-only display mode + per-user persistence
- Display mode toggle (`mobile/desktop`) is now restricted to guest users only.
- Added backend endpoints for UI preferences:
  - `GET /ui/preferences`
  - `POST /ui/preferences`
- Display mode is now persisted per logged-in user (role+username key) in DB table `app_user_ui_prefs`.
- Shell and dashboard now load/store guest display mode via backend preferences instead of only browser-local state.

## v0.236

### Irrigation plan: editable last run date + robust run tracking
- Added editable `last_run_date` support to irrigation-plan updates (`PUT /tents/{tent_id}/irrigation-plan`).
- Added date input in both irrigation plan modals (Setup + Dashboard), prefilled with current last run date.
- Scheduler/plan start date can now be adjusted directly by selecting a date.
- Added automatic `irrigation_last_run_date` update when watering actually starts (`irrigation.runsLeft` transition `0 -> >0`).
- Kept existing manual start date updates and schedule-trigger updates in place.

## v0.235

### Shelly schedule visibility for all devices
- Dashboard now shows parsed `ON/OFF` schedule info for all Shelly cards (when a `settings.shelly.<device>.line` schedule exists), not only for `light`.

## v0.234

### Pushover online recovery notifications
- Added `tent online` Pushover notification when a tent recovers from a previously notified offline episode.
- Recovery message can include approximate offline duration.

## v0.233

### Keep offline status stable
- Prevented dashboard status flicker between `OK` and offline message while a tent is offline.
- History refresh no longer clears status to `OK` when tent is still considered offline.

## v0.232

### Offline status messaging alignment
- Aligned dashboard status messaging with the red offline dot threshold (`> 2 min` without fresh data).
- Updated delayed-source message to explicitly mention `/api/stats` data staleness.
- Shortened offline fallback status text to:
  - `Tent offline or /api/stats currently unreachable.`

## v0.231

### Legend stats on average lines
- Moved min/max range info to the `Average` legend entries (Temperature + VPD).
- Legend now shows: average current value first, then `(min ... / max ...)` for the selected timeframe.

## v0.230

### VPD legend ordering
- Reordered VPD legend text to show current value first, then min/max for selected timeframe.
- Example: `VPD kPa: 1.02 (min 0.82 / max 1.14)`.

## v0.229

### VPD legend stats
- Added min/max values for the selected timeframe directly into the VPD chart legend label.
- Keeps existing current-value display in legend while adding range context (`min ... / max ...`).

## v0.228

### History range selector
- Added `12h` option to dashboard history range selector.
- Allowed `720` minutes as a valid range value in frontend range switching logic.

## v0.227

### History average line in charts
- Added average lines to Temperature History and VPD History charts.
- Added i18n label for `Average` / `Durchschnitt`.
- Updated average line style to red/white dashed for better visibility.

## v0.223

### Pushover noise reduction
- Removed `/notify/status` push sender endpoint.
- Removed automatic "tent online" push notifications.
- Kept only offline-notification throttling behavior from `v0.222`.

## v0.222

### Offline notification throttling for tents
- Added delayed offline push notifications with configurable threshold (`OFFLINE_NOTIFY_DELAY_SECONDS`, default 300s).
- Sends at most one offline notification per offline episode (no repeated spam while still offline).
- Resets notification cycle after tent comes back online, so next outage can notify again.

## v0.221

### Setup: dedicated Pushover save action
- Added a dedicated `Save Pushover` button inside the Pushover status card in Setup.
- Kept existing access-save flow intact; button now gives direct save action for that card.
- Added DE/EN i18n labels for the new button text.

## v0.220

### History chart axis synchronization
- Synchronized right Y-axis min/max to match the left Y-axis for temperature, humidity, and VPD history charts.
- Keeps both sides in the same value range and avoids mismatched legend/axis interpretation.

## v0.219

### Guest access enforcement and legacy-delete fix
- Enforced guest read-only restrictions independently of global auth flag.
- Blocked anonymous write requests when global auth is disabled.
- Added legacy guest deletion handling (pseudo guest id) so old guest entries can be removed from setup.
- Synced app version to `v0.219`.

## v0.218

### Multi-guest setup and access hardening
- Added setup support for multiple guest users with list view (username, expiry, status) and create/delete actions.
- Added `/config/guests` CRUD endpoints and router wiring for modular runtime.
- Added browser-language default for setup language select when `gt_lang` is not set.
- Removed legacy single-guest setup card from UI and kept compatibility display via guest list API.
- Fixed guest creation default to `enabled=true` when no checkbox is present.
- Hardened guest access controls: guest sessions are always read-only and blocked from setup/config writes.
- Added anonymous write blocking when global auth is disabled to prevent control bypass.

## v0.217

### Grow-Guide + dashboard hint improvements
- Added a dedicated **Grow-Guide** page and linked it in sidebar navigation (above Setup).
- Added VPD explanation hints on current VPD and VPD history labels.
- Added humidity explanation/risk hints on current humidity and humidity history labels.
- Added temperature explanation hint with VPD interaction on current temperature and temperature history labels.
- Improved alpha hint readability with larger in-app popover display.
- Kept routing compatible with modular startup (`main.py` + `routes/system.py`) by exposing `/grow-guide` through system router.

## v0.216

### Stability fixes after backend min-VPD removal
- Fixed tents list/poller regressions caused by removed exhaust VPD columns.
- Kept API-stats min-VPD info button/modal active in dashboard.
- Synced displayed app version with release line.

## v0.214

### Removed backend min-VPD monitoring feature set
- Removed backend min-VPD control execution.
- Removed dashboard buttons/modals related to backend min-VPD monitoring.
- Removed backend API endpoints for exhaust VPD plan.
- Removed backend persistence usage for exhaust VPD plan fields.

## v0.208

### Exhaust VPD disable behavior
- Disabling minimum VPD monitoring no longer resets `exhaust_vpd_triggered`.
- This prevents automatic forced-off side effects when the VPD monitor is disabled.

## v0.207

### JSON export opens in browser tab
- Dashboard JSON export now opens in a new browser tab instead of replacing the current page.
- `/api/export` response is inline JSON (no attachment download header).

## v0.206

### Auth-scoped history API and JSON export
- `/api/history` is no longer public bypass; it follows normal auth/session rules.
- Removed API access setup card (no manual enable/disable toggle anymore).
- `/api/history` keeps metadata fields and now enforces a fixed `limit` of 50.
- Dashboard export action switched from CSV export to JSON export (button text and file format).

## v0.205

### `/api/history` query and metadata upgrade
- Added optional query parameters: `hours`, `limit`, `from`, `to`.
- Added root metadata fields: `from`, `to`, `count`, `limit` (with existing `deviceId`, `points`).
- Ensured `points` are chronologically ascending by `timestamp`.
- Added JSON error responses in stable format: `{ "error": "..." }`.

## v0.204

### API history metadata improvements
- `/api/history` now includes root metadata: `deviceId`, `from`, `to`, `count`, `limit`, `points`.
- `points` are returned in chronological ascending order.
- Empty results now return `from: null`, `to: null`, `count: 0`.

## v0.203

### API history response constraints
- `/api/history` now returns at most 50 rows (`limit: 50`).
- Removed `hours` usage from `/api/history`; endpoint now uses `deviceId` only.
- Updated setup examples to `/api/history?deviceId=<id>`.

## v0.202

### API history endpoint enable/disable in Setup
- Added toggle in API card to enable/disable `/api/history` endpoint.
- Added dedicated save button in API card.
- `/api/history` now returns `403` when API access is disabled.
- Stored flag in auth config (`history_api_enabled`) and included in backup export/import.

## v0.201

### API history password removed
- Removed API history password input from Setup.
- Renamed API card labels to requested wording (`API-Zugriff`, `Passwort` no longer shown).
- Updated all API history examples to omit password parameter.
- `/api/history` now uses only `deviceId` and optional `hours`.

## v0.200

### Setup API card labeling and save action
- Renamed `API-History-Zugriff` to `API-Zugriff`.
- Renamed password label to `Passwort`.
- Added dedicated `Save API access` button in the API card.

## v0.199

### Setup tents: per-tent API history example
- Added API history example URL into each tent row in Setup.
- Uses that tent's id directly (`deviceId=<tent_id>`) for easier handoff.
- Includes DE/EN translated helper label.

## v0.198

### API history example update
- Setup example call now uses tent id (`deviceId=1`) instead of a name string.

## v0.197

### Setup UX: API History Password card
- Renamed label to `API-History-Password`.
- Moved API history password out of Pushover card into a dedicated card.
- Added translated example call directly in that card.

## v0.196

### New secure JSON history endpoint
- Added `GET /api/history` with query params:
  - `deviceId` (required)
  - `hours` (optional, default `12`)
  - `password` (required)
- Added password validation via env var `GROMATE_API_PASSWORD`.
- Added device resolution by tent id / tent name / source_url fragment.
- Added structured UTC ISO8601 (`Z`) output mapping with raw/smoothed/alpha fields.
- Added API logging for access and errors.

## v0.194

### Default dashboard history range
- On page reload, history charts now default to `1h` instead of `24h`.
- Updated related range defaults used by dashboard load and export flow.

## v0.193

### About/Changelog fallback for API-only deployments
- Added resilient changelog loading from multiple locations.
- Added bundled `api/CHANGELOG.md` so About/Changelog is never empty in API-only builds.
- Keeps GitHub and ZIP links available in About.

## v0.192

### Hotfix
- Fixed broken About link markup in app shell sidebar (missing closing `>`), which could break navigation/page rendering.

## v0.191

### HoverHint convention + About page update
- Adopted `HoverHint` convention for UI explanation tooltips (`ℹ️`) with DE/EN translation behavior.
- Navigation label changed from `Changelog` to `About`.
- About page includes GitHub repository link opening in a new tab.

## v0.190

### Alpha history tooltip
- Added hover hint (`ℹ️`) to Alpha History label.
- Tooltip text follows selected UI language (DE/EN).
- Includes explanation of alpha behavior for temperature/humidity smoothing.

## v0.189

### Range control cleanup
- Removed history-range selector from Setup page.
- Dashboard range control is now the single source for history range changes.
- Dashboard initializes history range to 24h on page load.

## v0.188

### Dashboard range UX polish
- Range error feedback moved to the inline range control row (not top status).
- Error text shown only when needed, in red.
- Label text aligned and translated for DE/EN.

## v0.187

### Live range selector validation
- On dashboard range change, app validates selected window has history points.
- If no points exist, selector reverts to previous value and shows translated inline hint.

## v0.186

### Dashboard range control placement
- Moved live history range selector to a one-line control directly above first history chart.

## v0.185

### Live range selector on status page
- Added direct history-range selector on dashboard (no Setup save required).
- Presets: `1h`, `24h`, `48h`.
- Selection is stored in localStorage (`gt_range_minutes`).

## v0.184

### Setup range preset update
- Setup presets changed to `1h`, `24h`, `48h`.
- Removed `6h` and `7d` from Setup selector.
- CSV export forwards custom minute ranges correctly.

## v0.183

### UI color alignment
- Current value cards now match history line colors:
  - Temp `#22d3ee`
  - Humidity `#a78bfa`
  - VPD `#f59e0b`
  - External sensor `#10b981`

## v0.182

### Chart.js reliability fix
- Removed external CDN dependency for charts.
- Added local static asset: `api/static/chart.umd.js`.
- Mounted `/static` in FastAPI and load Chart.js from local path.

## v0.181

### Chart order tweak
- Moved DS18B20 history chart above Alpha history chart.

## v0.180

### Chart rendering
- Removed visual line smoothing for Alpha and Total Consumption charts (`tension: 0`).

## v0.179

### Deployment docs
- Added update guidance for GitHub/Compose flows.

## v0.178

### Warmup counter wording
- Added translated unit wording after warmup counter value.

## v0.177

### History warmup counter
- Warmup overlay includes remaining point count until charts are considered built.

## v0.176

### Warmup message placement
- Moved warmup message from top status area into each history chart center (red overlay).

## v0.175

### Startup responsiveness
- Dashboard first render no longer blocks on slow Shelly `direct-all` calls.

## v0.174

### Poll continuity / online-state resilience
- If controller temporarily returns null sensor channels, backend backfills from last known payload.
- Keeps `captured_at` fresh and avoids false offline impression.

## v0.173

### Raw/smoothed key alignment
- Aligned to controller semantics:
  - `sensors.cur.temperatureC` / `sensors.cur.humidityPct` => smoothed/current
  - `sensors.cur.temperatureRawC` / `sensors.cur.humidityRawPct` => raw
- Kept legacy `sensors.raw.*` fallback for compatibility.

## v0.172

### Climate channel semantics fix
- Removed raw<-cur implicit substitution in persistence/history/export.

## v0.171

### Climate pipeline simplification
- Removed backend re-smoothing in persistence/history/export paths.
- Trust controller-provided channels as source of truth.

## v0.170

### Rollback baseline
- Restored known stable behavior after UX/performance regressions.
