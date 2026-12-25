# BPU Utility Monitor

A Home Assistant app that reads your electricity and water use from the Jamestown (NY) Board of Public Utilities customer portal, and puts it in Home Assistant's Energy dashboard, hour by hour and with costs. Version 0.6.0. It isn't made by or connected to the BPU.

- [Install and update](INSTALL.md)
- [Guide](bpu_utility_monitor/DOCS.md)
- [Changes](bpu_utility_monitor/CHANGELOG.md)

`Dashboard-View.yaml` and `Sync-Alert-Automation.yaml` are examples for a dashboard and a notification.

Your BPU sign-in and your readings stay in the app's private storage in Home Assistant. Nothing of them is in this repository. The meter numbers in the code and tests are made up.

## Install from GitHub

1. In Home Assistant: **Settings → Apps → App store → ⋮ → Repositories**.
2. Add `https://github.com/Eternus-Nox/BPU-Utility-Monitor`.
3. Open **BPU Utility Monitor** in the store and install it. New versions then show up as updates.

Have you copied it to the `addons` folder before? Home Assistant sees the one from GitHub as a separate app, with settings of its own. Don't run both at once.
