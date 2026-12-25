# BPU Utility Monitor

Monitor Jamestown BPU electricity and water in Home Assistant OS. The app (formerly called add-on) runs on Home Assistant itself; no Unraid server, external web server, or PC-based login script is necessary after installation.

- Private Home Assistant ingress dashboard with login, two-step verification, manual sync, and PDF/CSV import.
- Scheduled portal CSV synchronization (preview), fail-safe session expiration handling, SQLite history and MQTT entities.
- Monthly automatic public City of Jamestown tariff checks, current electricity/water price sensors, and optional combined water/sewer price.
- Today-only reported usage, latest reading age, and original timestamp hourly history.
- Native Energy dashboard compatible cumulative electricity grid and water consumption sensors (sync-time accounting; not historical statistics backfill).
- Hourly electricity and hourly water, including CCF-to-gallon conversion, date-aware daily history, and duplicate protection.

**Preview:** The real BPU electricity export link and hourly option were observed on the portal, but the live CSV response and water export remain unverified. Actual portal synchronization and MFA from within a running Home Assistant Supervisor still require testing on the target HAOS system. Manual report parsing has been tested with actual BPU electricity and water PDFs. No account identifiers or real readings are distributed with this package.

**0.3.5:** To display the actual reading hours in the native Energy dashboard rather than a synchronization-time spike, install the companion `bpu_statistics` custom integration from the ZIP and select the new BPU Hourly statistics. Follow the outer INSTALL.md. Existing counters, reports and price sensors are retained.
