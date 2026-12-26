# BPU Utility Monitor — Home Assistant app

## Installation

1. This local app targets Home Assistant OS on AMD64 (including your Proxmox HAOS VM) or ARM64. Home Assistant must have Supervisor/app support.
2. Extract the downloaded ZIP. Copy the **`bpu_utility_monitor` folder only**, including its `config.yaml`, `Dockerfile`, `addon.py`, `monitor.py` and `portal_sync.py`, into the local apps folder on Home Assistant. Current Home Assistant OS exposes `local_apps` via the Samba share app or `/local_apps` via Terminal & SSH. Older installations may show `addons` or `/addons` instead. Do not copy to `/config/custom_components` or upload the ZIP to the Add-on Store.
3. In Home Assistant: **Settings → Apps (or Add-ons) → Install app / Add-on Store → top-right menu → Check for updates**. Open the Local apps / Local add-ons section and select **BPU Utility Monitor**. Install. The Supervisor builds its image; the Chromium dependency makes the first build larger and slower than a simple add-on.
4. In the app's Configuration tab, keep `automatic_sync: true`, `sync_hours: 1`, `lookback_days: 7`. If you already use the Mosquitto broker app, leave MQTT host, username and password blank so the app can discover it via Supervisor. If using an external MQTT broker, set its host, port, username, password and TLS option. Ensure the Home Assistant MQTT integration uses the same broker. The portal may be used without MQTT, but then usage is visible only in the app dashboard.
5. Start the app. Enable “Start on boot” and “Show in sidebar” if desired. Choose **Open Web UI**. Use the trusted local or HTTPS Home Assistant connection; do not expose the app's port directly.
6. Under **BPU account connection**, enter your BPU email/password locally and select Connect BPU account. Refresh after the request. When verification is requested, enter the new six-digit phone code in the same panel and select Verify. Codes are never written to disk, and neither passwords nor codes go to the logs. Your password is saved unless you untick **Keep me signed in**: BPU ends each session after about 8 hours, and the app then uses the saved email and password to sign in again. They are kept unencrypted in the app's private storage on this Home Assistant system, and left out of its backups, until you select **Forget saved sign-in**. The browser session is saved on this HAOS system only. If the portal rejects the sign-in, presents another security challenge, or requires a different login mechanism, stop and use manual report import; the app does not bypass a security check.
7. After verification, an automatic sync is scheduled immediately when enabled. Or press **Sync now**. Check the synchronization result. The importer scans every 30 seconds, so newly retrieved readings may take up to a minute to display. If an error appears, review the Logs tab for the sanitized exception type. Never share passwords, verification codes, account IDs, session files, or raw export URLs.
8. In **Settings → Devices & services → MQTT**, look for BPU Electricity, BPU Water, and BPU Portal devices after a successful import and status update. The optional `Dashboard-View.yaml` in the ZIP shows how to create a native Lovelace view using the default entity IDs. If entities were renamed or assigned an alternate ID, adjust the example. The optional `Sync-Alert-Automation.yaml` creates a Home Assistant persistent notification for login-required/error state.

## Native Home Assistant Energy dashboard (0.4.0 and later)

The app writes every hourly reading into Home Assistant's statistics at the hour BPU measured it, even when BPU publishes it a day late. In **Settings → Dashboards → Energy** use:

- Electricity grid, energy used: **BPU Electricity (hourly)** (`bpu_utilities:electricity`); cost: **Use a statistic tracking the total costs** → **BPU Electricity cost (hourly)** (`bpu_utilities:electricity_cost`).
- Water: **BPU Water (hourly)** (`bpu_utilities:water`); cost: **BPU Water cost (hourly)** (`bpu_utilities:water_cost`) or **BPU Water + wastewater cost (hourly)** (`bpu_utilities:water_sewer_cost`), not both.

Costs use the published per-unit rates for each day plus the monthly service charges spread over the month's hours (option `include_service_charges`). Taxes, late fees, credits and billing-period boundaries are not included, so a month on the dashboard is close to, but not exactly, a bill. The sections below describe the older MQTT sensors, which still exist for other dashboards.

## Older MQTT sensors

After at least one valid electricity report has been imported, the app discovers a dedicated **BPU Electricity Grid Consumption** sensor. Its default entity ID is `sensor.bpu_utility_monitor_electricity_grid_consumption`. It has device_class energy, state_class total, and units kWh. It is the deduplicated cumulative sum of stored reports, not the utility's lifetime meter register. The total state class allows downward corrections without treating every correction as a reset.

In Settings → Dashboards → Energy, choose Electricity grid → Add grid connection and select this sensor for energy consumed from the grid. Do not also add the Imported History Usage entity or a template copy of the same value. Leave returned energy and live power unconfigured unless you have separate real measurements. If the new sensor is missing, confirm it has a numeric value in Developer Tools → States, is included in Recorder, and has no errors in Developer Tools → Statistics. Allow time for the first statistics cycle.

For water, once a valid BPU CCF water report has been imported, use **BPU Water Consumption** (`sensor.bpu_utility_monitor_water_consumption`) under Settings → Dashboards → Energy → Water → Add water source. It uses device_class water, state_class total, and US gallons (gal), calculated from the cumulative deduplicated CCF data multiplied by BPU's rounded conversion factor of 748. Daily water summaries and any alternate gallon-format reports remain separate; do not also add a second sensor for the same meter. The canonical water sensor also supports gallon-format reports for the same physical meter, preserving CCF history and deduplicating overlapping timestamps.

**Timing limitation:** Home Assistant calculates changes when the MQTT sensor updates, not when BPU originally measured that consumption. The first recorded total establishes a baseline; subsequent imports, including older reports and corrections, are attributed to the time they were imported. Import any wanted older reports before starting native Energy tracking. Do not reset the database, change the selected meter, or reuse the same entity ID for another account; that would create false deltas. The app's date-aware graphs still show the original report dates. This is not timestamped historical statistics backfill or live power.

## Automatic utility pricing (City of Jamestown residential)

The app now publishes current per-unit price sensors independently of the authenticated portal usage sync. No additional BPU login is required for public tariffs.

- Electricity: `sensor.bpu_utility_monitor_electricity_price` (USD/kWh). The 2026-12-09 effective FAC statement No. 185 sets the residential adjustment at $0.03604/kWh; the published base is $0.05224/kWh, totaling $0.08828/kWh before fixed fees/taxes.
- Water: `sensor.bpu_utility_monitor_water_price` (USD/gal). City of Jamestown $2.42/CCF, divided by 748 gallons.
- Water plus wastewater: `sensor.bpu_utility_monitor_water_sewer_price` (USD/gal). $2.42 + $3.44 per CCF, divided by 748. Select this instead of the water-only price if you also pay the City of Jamestown wastewater consumption rate. Do not add both as separately metered water sources.
- The separate base, FAC, water and wastewater CCF rates and monthly service charges are available as diagnostic sensors. Monthly service charges are $8.66 for electricity, $4.96 for residential water and $3.97 for residential wastewater at the published rates. Fixed charges and any applicable taxes are not included in the per-unit price sensors.

In **Settings → Dashboards → Energy**, edit the existing BPU Electricity Grid Consumption connection. Under Costs, choose **Use an entity with current price** and select BPU Electricity Current Price (entity ID above). Do the same for Water using BPU Water Current Price or BPU Water Water and Wastewater Price. Save. Do not replace the consumption entities or add duplicates. If your Home Assistant version supports separately configured fixed costs, the monthly service charges can optionally be configured there; do not combine them with a duplicate manually entered price.

`automatic_rates: true` is enabled by default. The public rate worker checks on startup if a source has not been checked today/month, then checks each calendar month (America/New_York). If a new FAC statement has not become effective yet, or an update fails, the worker waits until the next day before another attempt. The monthly FAC source is the New York DPS effective electric tariff index, City of Jamestown PSC 7, Statements, and the active FAC PDF. The app validates the statement number, effective date, utility and residential classification. The electric base, water and wastewater are checked using their official BPU public rate tables. The release includes verified published starting values as of December 16, 2026; failed refreshes retain the last known value with a visible warning instead of inventing a new value. Automatic parsing uses synthetic local fixtures based on observed official tables; live HTTP access from your HAOS host has not yet been tested. Public sources:

- https://www.jamestownnybpu.gov/156/Electric
- https://ets.dps.ny.gov/ets_web/search/searchShortcutEffective.cfm?serviceType=ELECTRIC
- https://www.jamestownnybpu.gov/157/Water
- https://www.jamestownnybpu.gov/183/Wastewater

The BPU Utilities sidebar and `sensor.bpu_utility_monitor_rate_status` show the current verification status. Its attributes contain source information, last checked date and last attempted date per tariff. If a site changes its layout or is unavailable, the price may become stale; review the status and compare with your bill. Setting automatic_rates false stops public lookups, but keeps the last published prices available.

**Accuracy:** These are current published rates for the City of Jamestown only, not other BPU water districts. The FAC applies based on monthly billing periods, and delayed consumption is currently recorded in HA at synchronization time. The Energy dashboard therefore estimates cost using the current rate when usage arrives; it does not retroactively reprice historical intervals or reproduce the BPU bill. The first recorded consumption total establishes a baseline. Check the published service area and actual bill for fixed charges, taxes, adjustments or credits.

## Hourly data freshness (v0.3.4)

BPU advertises hourly electricity and water records on its My Account portal (August 2026 newsletter, https://www.jamestownnybpu.gov/ArchiveCenter/ViewFile/Item/1258). Hourly measurement resolution does not guarantee same-hour publication. No independent live test has established when the utility publishes the latest readings.

The app requests Hourly for both services, checks every hour by default, and requests the rolling lookback window through the current local time, not 23:59 in the future. Any future-dated hourly placeholders in the response are ignored. The sync status now records the latest reading timestamp, count of readings returned for today, and the requested end time separately for each service. This shows whether the BPU export itself is delayed. Check the BPU Utilities sidebar's Synchronization card after pressing Sync now.

The sidebar shows today's reported hourly usage, the latest real hour, its timestamp and age, and the latest 24 reported hours. A day with no reported hourly intervals is unknown, not zero and not yesterday's total. A genuine reported zero is preserved. The freshness label uses a two-hour threshold as a diagnostic convention, not a BPU promise. Hourly timestamps are local Eastern time. Historical daily data remains accessible in a collapsible panel, and existing cumulative Energy sensors retain their entity IDs. Water reports in gallons and CCF for the same identifiable meter are normalized to CCF internally for aggregation and displayed in gallons; identical timestamps are not added twice. Older daily summaries are retained, and the largest current-day overlapping total is used rather than adding daily and hourly data together.

New MQTT sensors (default prefix `sensor.bpu_utility_monitor_`):
- electricity_today_usage, electricity_today_hour_count, electricity_latest_interval_age_hours, electricity_reading_freshness
- water_today_gallons, water_today_hour_count, water_latest_interval_gallons, water_latest_interval_time, water_latest_interval_age_hours, water_reading_freshness

After updating, set `sync_hours: 1` in the app Configuration tab and restart; upgrades preserve your saved options. Check today's date in the official portal's hourly interval screen and compare its latest timestamp to the add-on. If BPU's own CSV/chart only contains yesterday, the app cannot provide later readings, and a local metering device would be necessary for truly real-time measurement. If the portal shows current readings but the add-on does not, export today's hourly CSV (or PDF) for the affected utility and compare its newest timestamp; do not share account identifiers or credentials. The water hourly selector and live current-time server response still require validation on the target HAOS system.

The native Energy dashboard continues to calculate changes at synchronization time, not original hour. The sidebar's hourly history and reading timestamps retain the original reported time. No historical backfill is claimed.

## Configuration fields

- `automatic_rates`: automatically refresh public utility tariffs monthly; default true.
- `automatic_sync`: enable periodic export attempts (manual Sync now is still available when disabled).
- `sync_hours`: 1–168 hours; 1 is the default for hourly checking. Existing installed options are retained: manually set sync_hours to 1 after updating from an earlier release.
- `lookback_days`: rolling 1–31 days; 7 is the default to capture revised or late readings.
- `mqtt_host`, `mqtt_port`, `mqtt_username`, `mqtt_password`, `mqtt_tls`: manual broker connection. If host is empty the app reads the Supervisor MQTT service connection information. Restart after changing options. TLS uses normal certificate verification; do not disable it to bypass a warning.
- `mqtt_discovery_prefix` and `node_id`: keep defaults unless your broker uses a customized prefix or you need multiple instances. Keep node_id stable across upgrades.
- `electricity_meter` and `water_meter`: optional exact visible meter selector labels if the account lists multiple meters. Leave empty for a single meter. A changed account/meter should not be mixed with previously stored readings; use a dedicated node and review its data.

## Verification codes

BPU can ask for a six-digit code when you sign in. There are three ways to handle it:

| At BPU | In this app | Signs in by itself |
|---|---|---|
| Authenticator app | Give it the secret | Yes |
| Multi-Factor Authentication off | Nothing | Yes |
| Codes by text message | Type each code yourself | No |

**With an authenticator app:**

1. On account.jamestownnybpu.gov, open your profile. If you get codes by text message now, turn Multi-Factor Authentication off first. Then set it up again and choose **Authenticator App**.
2. BPU shows a QR code. Scan it with your own authenticator too (Enpass, 1Password, Google Authenticator), so that you can always sign in without this app.
3. Take a screenshot of the QR code. In **BPU Utilities**, open **Let the app make the codes**, choose the screenshot and press **Save**. You can also paste the secret.
4. The page shows a code. Type it at BPU to finish the set-up, and keep the recovery code that BPU gives you.
5. Press **Try automatic sign-in again**, or sign in with **Keep me signed in** ticked.

**Good to know:** the password and the secret are then both in this app. The code still protects your account against someone who only knows your password, but not against someone who gets into your Home Assistant. The secret isn't in backups, so add it again after you restore one. Did a screenshot of the QR code stay on your phone? Delete it, because anyone who has it can make your codes.

## Data and privacy

SQLite and reports are stored in the app's private persistent `/data/store` folder. The authorized BPU browser session is stored in `/data/secret/bpu-session.json` (0600 permissions); this file is effectively a credential and is excluded from the app's configured backup glob. So are the saved sign-in and the authenticator secret, if you add them. Check backup settings and protect all backups: meter history and MQTT settings may still be sensitive. The Clear local session control deletes only the local session, not the BPU server session. To revoke remote access use BPU's normal account/session management if available. You will need to sign in again when the session expires, including after restoring a backup without the session. The app exposes no published network port, only Home Assistant ingress. It requests no host networking, privileged access, HA Core administrator API, or Docker access. It uses the Supervisor MQTT service endpoint only and runs the worker/browser as a dedicated non-root user.

## Important limits and troubleshooting

- **What was tested:** the app runs on a real Home Assistant OS with a real BPU account, and signs in, exports and fills the Energy dashboard there. BPU can change its website at any time. The app stops on unexpected data, unknown addresses or a refusal, and never gets around what the portal doesn't allow. Use only your own account.
- If the sign-in phase remains “working”, wait for the login operation to finish and refresh. If phone verification fails, use Resend code once and enter the latest code. The page is kept for up to ten minutes. A code is entered automatically only if you gave the app your own authenticator secret. If a different authentication challenge occurs, stop and use the official portal or manual reports.
- If the saved session expires, synchronization pauses until you sign in again, unless **Keep me signed in** is on. In that case the app signs in by itself and keeps trying through outages. It pauses, with a Home Assistant notification, only when BPU asks for a code or refuses the password twice. See **Verification codes** for ways to avoid that. Portal rate limits/errors pause until the configured interval or an explicit manual retry.
- If portal sync fails, open the official BPU portal and export/print an hourly electricity or hourly water interval report (daily reports are still supported), then use the app's manual import feature. Check Logs for invalid/missing column messages. The UI accepts CSV or text-based PDF files, maximum 20 MiB.
- The new Grid Consumption tracker is compatible with the native Energy dashboard, but its changes are recorded at sync time. It does not import historical statistics at their original timestamps. For date-accurate history, use the app dashboard. Bill/charge retrieval and forecasts are planned separately.
- Both automated exports request Hourly. Older daily water reports remain supported. Zero readings are preserved; a single zero or spike may reflect delayed/aggregated data, not a confirmed leak. Timezone is America/New_York. DST duplicate local timestamps are rejected rather than guessed, and incomplete hourly days are flagged by reading count.
- CCF conversion uses BPU's rounded factor of 748 US gallons; original CCF remains in storage. The latest reported day is not necessarily today. BPU data may lag a few days.
- If no MQTT devices appear, check the MQTT integration, broker credentials, node ID and discovery prefix. User-customized entity IDs may differ from examples. Restart if the broker was installed after the app.

## Updating

Back up the app first. Replace its local source folder with an updated release (same slug), refresh the local apps store, and update/rebuild the app. Persistent `/data` is retained by Supervisor for updates. Do not uninstall the app when you intend to preserve the database. The old Unraid Docker installation is not required and should not run simultaneously with the same MQTT node ID. Moving history from the previous Docker version needs a careful migration; the separate local database is not imported automatically.

### 0.3.5: native Energy hourly history

The replacement Energy sources are external statistics exposed by the included `custom_components/bpu_statistics` integration. See the outer INSTALL.md for the upgrade and one-time source migration. The old entity-based cumulative counters remain available but still reflect synchronization time. The new data path publishes retained monthly snapshots of completed hourly records on `<node_id>/history/v1/<kind>/<YYYY-MM>` (UTC month) and imports validated points through Recorder's `async_add_external_statistics` API. A cumulative sum is recomputed from deduplicated source readings so prior corrections update affected later months too. Snapshots replay on reconnect and unchanged payloads are skipped. Missing daily-only records are not converted into fictitious hours. Timestamps without an unambiguous local time are excluded.

Usage-based estimated cost series use rate observations stored locally by date from the existing monthly tariff checks. They exclude service charges, taxes, and unobserved historical rates, and do not represent exact bill amounts. The last observed rate remains in use until a new one is observed; the sidebar's existing verification status identifies stale rates. The previous price sensors remain discoverable for other dashboards and automations. Select the new historical cost statistics with the new historical energy/water sources instead of the old automatic price-entity calculation.

The new integration requires compatible Home Assistant Recorder and MQTT versions; no direct database manipulation, public MQTT server or API token is required. Do not change meter selection or delete the local reporting database without intentionally resetting the related retained history and external statistics after backing up.
