# Changelog

## 0.7.0 — Codes from an authenticator app
- **The app can make BPU's codes itself.** If your BPU account uses an authenticator app for its codes, give this app a screenshot of BPU's QR code, or the secret. It then signs in by itself with Multi-Factor Authentication on. This is optional.
- Without a secret everything works as before: turn the code off at BPU, or type the code yourself.
- The page shows the current code, so you can finish the set-up at BPU with it. Afterwards it is hidden, and **Show code** brings it back.
- A code is never used twice. If BPU refuses two codes, or one when it seems to send codes by text message, automatic sign-in pauses and tells you why.
- The secret is stored like the saved password: in the app's private storage, and left out of backups. Pictures aren't kept.

## 0.6.0 — Automatic sign-in that keeps going
- **No more codes, if you turn them off at BPU.** The code is a setting of your BPU account: in your profile on account.jamestownnybpu.gov, choose **Disable Multi-Factor Authentication**. The app then signs in with your saved email and password alone. It still never gets around a code that BPU asks for.
- An internet outage no longer ends automatic sign-in. 0.5.0 gave up for good after three failed tries. Now it keeps trying (after 10 minutes, 30 minutes, then every hour) and sends one notification if it lasts for hours.
- A slow or broken BPU page is no longer mistaken for a wrong password. A real refusal is tried once more an hour later, then it pauses, so your account can't get locked.
- A lost session file, or an unexpected error during a sync, no longer stops the schedule.
- **Keep me signed in** is ticked by default, and a **Try automatic sign-in again** button appears when it is paused.

## 0.5.0 — Signs itself back in
- BPU ends every session about 8 hours after sign-in, no matter how often it is used, so the 0.4.0 cookie fix could not keep it alive. New **Keep me signed in** box on the sign-in form: the app saves your email and password in its private storage and signs in again when the session ends.
- It never gets past a verification code. If BPU asks for one, or refuses the password, automatic sign-in pauses and a Home Assistant notification asks you to sign in. It does not retry, so there are no repeated text messages or account lockouts. **Forget saved sign-in** deletes the details.
- When you enter a code with the box ticked, the app also ticks BPU's own "remember this device" box if the page has one.
- After days signed out, the next sync reaches back far enough (up to 31 days) to fill the gap.
- AppArmor: the app can now shut down cleanly when Home Assistant stops it.

## 0.4.1 — Costs closer to the bill, security rating 8
- **Costs for the whole month.** Rate tracking only started on Dec 16, so readings from Dec 9–15 had no cost. The first rate seen in a month now also prices the earlier days of that same month (BPU's rates and FAC are set per month). Older months stay unpriced rather than guessed.
- **Monthly service charges included.** The electricity customer charge and the water and sewer service charges are spread evenly over the hours of the month, so Energy dashboard costs add up the way the bill does. Turn off with the `include_service_charges` option.
- **AppArmor profile** (security rating 7 → 8). The app and its browser may use normal network connections only, can't write their own code or the browser, and only get the few root permissions needed at start-up to hand the data folder to the unprivileged `bpu` user.

## 0.4.0 — Sign-in that lasts, and real hourly Energy data
- **Sign-in no longer runs out after a few hours.** BPU renews its sign-in cookies while the portal is used, but the app kept re-using the cookies from the moment you signed in, so the session died after about 8 hours. After every sync the app now saves the renewed cookies (still only in the app's private storage, never passwords). A sync that ends in "sign-in required" keeps the old file untouched.
- **Energy dashboard gets each reading in its own hour, with no extra integration.** The app now writes BPU's hourly readings straight into Home Assistant's long-term statistics through the Supervisor (`homeassistant_api`), so a day of late readings no longer shows up as one big bar at sync time. New statistics: `bpu_utilities:electricity`, `bpu_utilities:water`, `bpu_utilities:electricity_cost`, `bpu_utilities:water_cost`, `bpu_utilities:water_sewer_cost`. Months are only re-sent when they change; everything is re-sent once after a restart.
- The Supervisor token stays inside the app process and is still removed before the BPU browser starts.
- The `bpu_statistics` companion integration is no longer needed. The old MQTT sensors keep working for other dashboards.

## 0.3.9 — Read hourly data from BPU's interval chart
- BPU's Export is an amCharts menu (PNG, PDF, Excel, Print, CSV), not a download. The app now reads the hourly readings straight from the Interval Profile chart, in New York time, with temperature, and stores them under the meter's device name (e.g. 100000001-KWH) so they merge with earlier imports.
- If the chart can't be read, it opens the Export menu and picks CSV, and reads the chart's CSV format as well as BPU's old report format.
- Waits for the chart to redraw with hourly data and refuses daily totals, so they are never stored as midnight readings.
- Failure messages name the chart's fields or the CSV's columns, for a quick follow-up fix.

## 0.3.8 — Export control that isn't a real button
- BPU's Export in the Interval Profile is a plain clickable element, not a link or button, so 0.3.7 couldn't find it. The app now finds Export by its text (and as an input button), still preferring the Interval Profile's over the monthly chart's.
- After clicking, accepts whatever the page produces: a file download, a new tab with the CSV, or a request to BPU's export address (then asks for the full lookback range). If BPU changes that address, the file the page produced is used instead.
- Waits for the interval menu to finish loading before switching to hourly.
- If Export still produces nothing, the log names every element reading Export and the portal requests the click made.

## 0.3.7 — BPU's new Advanced Metering page
- BPU replaced the "Download my data" link with an Export button in the Interval Profile section on Dec 16, 2026, which made every sync time out. The app now uses that Export button (and still accepts the old link).
- Picks the Interval Profile's Export button, not the monthly chart's, switches the interval to "Show hourly data" first, and still requests the full lookback range when the button points at BPU's export address.
- If a step still fails, the log lists the buttons and links that were on the page (digits hidden), next to the troubleshooting screenshot.

## 0.3.6 — Sync reliability fixes
- No longer waits for the meter dropdown on its own; waits for the "Download my data" link instead.
- Electricity and water sync independently: one failing no longer stops the other.
- Timeouts and browser errors get one more try after 15 seconds. Page, link and export timeouts raised to 60–90 seconds.
- An expired BPU sign-in is recognized even when the portal redirects in the browser or returns its sign-in page instead of a CSV, so it reports "login required" instead of a generic Error.
- Logs and the app page now say which step failed and why (with account numbers, meter IDs and query strings removed), plus the last successful sync per service.
- When an export fails, a screenshot of the page is kept for troubleshooting and linked from the Synchronization card.

## 0.3.4 — Hourly water and freshness diagnostics
- Both utility exports request Hourly; the default sync interval is one hour (existing config must be changed manually).
- Current-time range end and future-hour filtering. Per-service latest export timestamps and today report counts.
- Today-only hourly usage, latest hour age, freshness labels, and recent hourly graphs in the sidebar; daily history retained.
- Water supports same-meter CCF/gallon reports without double-counting overlapping intervals. Existing Energy entity IDs preserved.
- No claim of real-time provider publication or historical native Energy backfill.

## 0.3.3 — Monthly electricity and water pricing
- Discovers current electricity, water, and optional water-plus-wastewater price sensors in supported currency-per-unit format.
- Checks official published residential rate tables and the active NY DPS FAC PDF monthly, retries daily while pending or on failure.
- Includes verified December 2026 starting rates, last-known-value caching, status/source diagnostics, and fixed charge sensors.
- No account credentials sent to tariff sites; avoids changing existing usage entity IDs.
- Live tariff retrieval and native Energy pricing still need target-side validation.

## 0.3.2 — Energy dashboard water sensor
- Adds BPU Water Consumption with water device class, total state class, and US gallons, using cumulative CCF report data.
- Keeps the existing electricity grid entity and its unique ID unchanged.
- Water statistics record changes at import time; no historical timestamp backfill.

## 0.3.1 — Energy grid sensor
- Dedicated MQTT grid consumption sensor with energy device class, total state class and kWh units.
- Existing snapshot sensors unchanged. Energy records increments at import time, not original reading timestamps.
- Adds discovery tests and Energy dashboard setup instructions.

## 0.3.0 — Home Assistant OS app preview
- Native local app package and ingress dashboard, user-directed BPU email/password/MFA login.
- Local authorized session storage, scheduling, manual synchronization and report uploads.
- Supervisor MQTT service discovery or manual broker configuration, stable MQTT default entity IDs.
- Carries forward verified PDF parsing, synthetic CSV/URL tests and historical storage.
- Requires validation against actual HAOS/Supervisor and BPU CSV export.

## 0.3.5
- Added a companion Home Assistant integration to put original BPU hourly readings in the actual hour on the native Energy dashboard using external Recorder statistics.
- Retained monthly MQTT snapshots support automatic historical replay and corrections without incrementing totals a second time.
- Preserved previous MQTT entities, hourly/daily sidebar reports, local database and monthly tariff checks.
- Added separate dated estimated cost statistics for electricity, water and water plus wastewater; do not price unknown historical dates.
- Explicitly exclude daily-only intervals and ambiguous daylight-saving timestamps from hourly statistics.
- 42 local unit tests pass (including supplied PDF import fixtures). Live Home Assistant installation/Recorder test still pending.
