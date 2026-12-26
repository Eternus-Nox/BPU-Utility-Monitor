# BPU Utility Monitor

Monitor Jamestown BPU electricity and water in Home Assistant OS. The app (formerly called add-on) runs on Home Assistant itself; no Unraid server, external web server, or PC-based login script is necessary after installation.

- Private Home Assistant ingress dashboard with login, two-step verification, manual sync, and PDF/CSV import.
- Scheduled portal CSV synchronization, fail-safe session expiration handling, SQLite history and MQTT entities.
- Monthly automatic public City of Jamestown tariff checks, current electricity/water price sensors, and optional combined water/sewer price.
- Today-only reported usage, latest reading age, and original timestamp hourly history.
- Native Energy dashboard compatible cumulative electricity grid and water consumption sensors (and, since 0.4.0, hourly statistics in the hour they belong to).
- Hourly electricity and hourly water, including CCF-to-gallon conversion, date-aware daily history, and duplicate protection.

**Tested:** It runs on a real Home Assistant OS with a real BPU account. There it signs in, exports hourly electricity and water, and puts both in the Energy dashboard with costs. Automatic sign-in works only as long as BPU doesn't ask for a code. If it does, the app pauses and asks you to sign in.

No account details or real readings are in this package.
