# BPU Utility Monitor

Monitor Jamestown BPU electricity and water in Home Assistant OS. The app (formerly called add-on) runs on Home Assistant itself; no Unraid server, external web server, or PC-based login script is necessary after installation.

- Private Home Assistant ingress dashboard with login, two-step verification, manual sync, and PDF/CSV import.
- Scheduled portal CSV synchronization, fail-safe session expiration handling, SQLite history and MQTT entities.
- Monthly automatic public City of Jamestown tariff checks, current electricity/water price sensors, and optional combined water/sewer price.
- Today-only reported usage, latest reading age, and original timestamp hourly history.
- Native Energy dashboard compatible cumulative electricity grid and water consumption sensors (and, since 0.4.0, hourly statistics in the hour they belong to).
- Hourly electricity and hourly water, including CCF-to-gallon conversion, date-aware daily history, and duplicate protection.

**Tested:** It runs on a real Home Assistant OS with a real BPU account. There it signs in, exports hourly electricity and water, and puts both in the Energy dashboard with costs. The real BPU also accepted a code that the app made from an authenticator secret (0.7.0). Signing in again by itself after BPU ends a session was tested on a copy of BPU's sign-in page, and hasn't been seen on the real one yet.

No account details or real readings are in this package.
