# BPU Utility Monitor — install and update

## Updating to 0.7.0

1. Delete the old `bpu_utility_monitor` folder and copy the new one. Wait until the copy is done. Then **Check for updates** and **Update**. The build takes a few minutes.
2. To let the app make BPU's codes itself, follow **Verification codes** in `DOCS.md`. This is optional.

## Updating to 0.6.0

1. Turn off **Multi-Factor Authentication** in your profile on account.jamestownnybpu.gov, if you haven't yet.
2. Replace the `bpu_utility_monitor` folder, **Check for updates**, then **Update**.
3. Open **BPU Utilities**, leave **Keep me signed in** ticked and sign in once.

## Updating to 0.5.0

1. Replace the `bpu_utility_monitor` folder, **Check for updates**, then **Update**.
2. Open **BPU Utilities**, tick **Keep me signed in** and sign in once.

## Updating to 0.4.1

Replace the `bpu_utility_monitor` folder (including the new `apparmor.txt`), **Check for updates**, then **Update**. No new sign-in is needed. Costs are recalculated automatically within a minute.

## Updating to 0.4.0

1. Replace the `bpu_utility_monitor` folder in your `addons` share with the one from this zip.
2. **Settings → Apps → App store → ⋮ → Check for updates**, open **BPU Utility Monitor**, click **Update**.
3. Open **BPU Utilities** in the sidebar and sign in once more (the old saved session has already run out).
4. Within a minute the log shows `Energy dashboard statistics updated`. The Energy dashboard sources are then switched to the new `bpu_utilities:` statistics (see DOCS.md).

The `custom_components/bpu_statistics` integration is no longer needed; don't install it.

---

# Install BPU Utility Monitor on Home Assistant OS

Copy the **bpu_utility_monitor/** directory into Home Assistant's **local_apps/** share (older versions: addons/). Do not copy the outer ZIP or put it in custom_components. Then open Settings → Apps/Add-ons → Install app/Add-on Store, check for updates, select BPU Utility Monitor under Local apps, install and start. Open the Web UI and sign into your own BPU account directly from Home Assistant. No separate Unraid Docker container is required.

Read `bpu_utility_monitor/DOCS.md` for the full installation, security, configuration, and troubleshooting guide. The optional Dashboard-View.yaml and Sync-Alert-Automation.yaml are examples for Home Assistant, using the default MQTT entity names; import only the desired portions into your existing dashboard/automation.

It has been installed and used on a real Home Assistant OS with a real BPU account.

For updates, replace the local app folder (same slug), refresh the local app store, and choose Update. Do not uninstall if retaining your database. After a successful electricity import, select BPU Electricity Grid Consumption under Settings → Dashboards → Energy → Electricity grid. Read the timing limitation in DOCS.md.

Version 0.3.2 also discovers BPU Water Consumption after a CCF water report import. Add it under Settings → Dashboards → Energy → Water. Existing electricity grid sensor is unchanged.

Version 0.3.3: monthly public utility rate checks enabled by default. In the Energy dashboard, edit existing grid and water sources and choose Use an entity with current price. Select the electricity price and either the water-only or water-plus-wastewater price sensor. See DOCS.md for exact IDs, pricing accuracy and status diagnostics.

Version 0.3.4: after updating, change your existing app configuration to sync_hours: 1. Both electricity and water request Hourly through the current local time. The BPU Utilities sidebar distinguishes missing today data from zero usage and displays original hourly timestamps. Use Sync now to see the latest timestamp BPU actually supplied.

## Version 0.3.5 — correct hourly bars in the native Energy dashboard

The old MQTT cumulative sensors record deltas at synchronization time. If BPU delivers an entire day's readings together, Home Assistant shows one large bar at the import hour. This release adds a companion **BPU Hourly Statistics** integration. It imports each completed hourly record into Home Assistant Recorder at its original reported local hour (converted to UTC), even when BPU sends it late. The original app database and existing MQTT entities are unchanged.

### Update the app and install the companion (one-time setup)

1. Back up Home Assistant and the BPU app. Extract this ZIP into the existing `/share/BPU-Home-Assistant-App` directory, replacing matching files. Do not uninstall the app or delete its data.
2. In Home Assistant Terminal/SSH, run (using your existing local app path):

   ```sh
   cp -r /share/BPU-Home-Assistant-App/bpu_utility_monitor /addons/
   mkdir -p /config/custom_components
   cp -r /share/BPU-Home-Assistant-App/custom_components/bpu_statistics /config/custom_components/
   ```

   If your Terminal exposes the Home Assistant config root as `/homeassistant` rather than `/config`, substitute that directory for `/config`. It is the directory containing `configuration.yaml`. If your app folder is `/local_apps` instead of `/addons`, use that existing folder for the first command.
3. Refresh the local app store, update BPU Utility Monitor to 0.3.5 and start it. Keep `sync_hours: 1`, MQTT enabled and your existing BPU session.
4. Restart **Home Assistant itself** (not only the app).
5. Settings → Devices & services → Add integration → **BPU Hourly Statistics**. Keep the default node ID `bpu_utility_monitor` unless you changed it in the BPU app. No login, token, HACS, or extra server is required.
6. Open BPU Utilities in the sidebar and use **Sync now** if authenticated. Previously imported hourly reports are also replayed automatically through MQTT. Wait a few minutes for Recorder to process them. Check Settings → Developer tools → Statistics for the new identifiers (no regular sensor entity is created).

### Change Energy dashboard sources once

Under Settings → Dashboards → Energy, replace the existing BPU grid consumption selection (do not add a second BPU grid connection using the same meter). Select **BPU Electricity Hourly** (`bpu_statistics:electricity_grid`). Replace the old water source with **BPU Water Hourly** (`bpu_statistics:water_consumption`) once an actual hourly water report is available.

If costs are desired, use the option to select an existing total-cost statistic (rather than current price entity):

- Electricity: **BPU Electricity Estimated Hourly Cost** (`bpu_statistics:electricity_cost`).
- Water: **BPU Water Estimated Hourly Cost** (`bpu_statistics:water_cost`) OR **BPU Water + Wastewater Estimated Hourly Cost** (`bpu_statistics:water_sewer_cost`), not both.

These cost statistics appear after at least one completed hourly reading dated on or after the first recorded tariff observation. Until then, leave cost unset. The price entities and monthly checks remain available in the sidebar. Cost is a usage-based estimate using the latest observed published rate for each local day, not a bill or actual historical billing tariff. Earlier dates with no recorded rates are not priced; fixed service charges, adjustments and taxes are excluded. Today's estimated cost can be revised when a newer tariff is observed today.

Existing MQTT grid/water entities and their old sync-time graph statistics are not deleted. They should not also be selected for the same meter. The new statistics are separate and backfill only stored hourly reports; daily-only reports remain available in BPU Utilities but cannot be split into genuine hourly readings. The hourly import cannot make BPU publish data earlier. Its latest-reading timestamp and freshness indicator show the actual age. Stats are based on BPU's reported reading time treated as the interval start; ambiguous local DST hours are skipped rather than guessed. A zero-increment accounting anchor before each contiguous run of readings establishes the previous cumulative value; it does not represent a measured missing hour.

This integration uses the Home Assistant Recorder external statistics interface and MQTT dependency, designed for current Home Assistant releases. Local tests cover timestamp conversion, packet validation, cost snapshots, deduplication, corrections, and history replay. It has not yet been installed or tested against your live Home Assistant Recorder. Retained topics contain usage amounts and timestamps; keep the MQTT broker local/trusted. A selected meter must not be changed or its stored reports purged without also intentionally resetting the corresponding external statistics and retained snapshots; otherwise old records may remain. Back up before doing so. Never edit the Recorder database directly.
