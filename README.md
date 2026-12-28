<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/img/banner-dark.png">
    <img src="docs/img/banner-light.png" alt="Proxmox Backup Operator. Backs up what changed, leaves the rest alone. A 30-day grid of seven machines shows always-on ones backed up weekly and powered-off ones only after being used." width="100%">
  </picture>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#how-it-decides">How it decides</a> ·
  <a href="#what-it-will-never-do">Safety</a> ·
  <a href="docs/GUIDE.md">Guide</a> ·
  <a href="docs/GUIA.md">Guía en español</a>
</p>

A scheduled job backs up every machine every night, whether or not anything happened to it. **Proxmox Backup Operator** looks first, the way a careful person would: was this machine used since its last backup? Did its configuration change? Is it always on, and due? It only asks Proxmox for a backup when the answer is yes.

In the month drawn above, a nightly job for all seven machines would make 210 backups. These rules make 18.

It is a small web panel that lives in its own container. Proxmox still does the backups with its own `vzdump`, to the storage you already have, so you restore them from Proxmox as always, even if this app is gone.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/machines-dark.png">
  <img src="docs/img/machines-light.png" alt="The Machines page: every machine with its status, the decision and the reason in one sentence, and a queue of backups on top." width="100%">
</picture>

## How it decides

Every machine gets a decision and a reason you can read in one sentence.

| The machine is… | Decision |
| --- | --- |
| Off, unused and unchanged since its latest backup | `✓ Up to date` Nothing to do |
| Off, but it was running during or after its latest backup | `→ Will back up` |
| Off, with a different configuration from the one in the backup | `→ Will back up` It names the options that changed |
| Always on, and its latest backup is older than you allow | `→ Will back up` |
| Always on, with a recent backup | `Waiting` |
| New, with no backup | `→ Will back up` |
| Impossible to be sure about | `→ Will back up` When in doubt, it backs up |

Reviews run on your schedule. Backups go through a queue, one at a time, and failed ones are retried.

<img src="docs/img/review.gif" alt="Animation: a review is confirmed, five machines enter the queue and each one turns from Will back up to Up to date or Waiting." width="100%">

## Old backups go last

By default only the latest backup of each machine is kept, and you can choose to keep more. An old one is deleted only after its replacement is proven good.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/delete-dark.png">
  <img src="docs/img/delete-light.png" alt="Five steps: back up, succeed, verify, match, and only then delete the old backup." width="100%">
</picture>

## What it will never do

- **Act before you say so.** It installs in simulation mode: it shows what it would do and touches nothing. Next comes a trial on the machines you pick, and then live mode.
- **Delete a protected backup.** Not even if it is the oldest.
- **Delete a backup it did not make**, unless you allow it.
- **Delete a backup it cannot identify.** No name, no automatic deletion.
- **Start, stop or reconfigure your machines.** Its Proxmox user has no permission to.

> [!IMPORTANT]
> Proxmox uses the same permission to back up and to restore. Treat the API token like a password.

## The panel

Black, white and grey, in light and dark. English and Spanish, with a switch in the header that also covers the history, the audit log and Telegram messages.

| Analytics | Backups |
| --- | --- |
| <img src="docs/img/analytics.png" alt="Analytics: data backed up, space used, time and failures per day, and a table by machine."> | <img src="docs/img/backups.png" alt="Backups: every backup in the storage with its status, and surplus ones waiting for permission to be deleted."> |
| **Audit** | **Settings** |
| <img src="docs/img/audit.png" alt="Audit: who did what, on which machine and with what result."> | <img src="docs/img/settings.png" alt="Settings: mode, connection, storage, schedule, retention, notifications and panel."> |

<p align="center">
  <img src="docs/img/mobile-machines.png" alt="The Machines page on a phone." width="38%">
  &nbsp;&nbsp;
  <img src="docs/img/mobile-analytics.png" alt="The Analytics page on a phone." width="38%">
</p>

- **Filters on every table.** In History and Audit they search everything that is kept, not just the rows on screen.
- **30 days of history, audit and analytics**, then the oldest entries are removed.
- **Telegram messages** for finished backups, failures and lost connections. If Telegram is down, backups carry on.
- **No database.** Everything is stored in JSON files.

## Install

You need Proxmox VE and an unprivileged **Debian 13** container: 1 CPU, 512 MB of memory and 4 GB of disk are enough. Inside the container, as root:

```sh
apt-get update && apt-get install -y git
git clone https://github.com/0xenca/ProxmoxBackupOperator.git
bash ProxmoxBackupOperator/install.sh
```

The installer asks for a port, a username, your time zone and a password. It follows the system language, or English if it is neither English nor Spanish.

Then open the panel. A wizard gives you the exact commands to create a Proxmox user with only the permissions it needs, and checks each one.

| Inside the container | |
| --- | --- |
| `pbo status` | Is it running? |
| `pbo log` | Latest messages |
| `pbo restart` | Restart the panel |
| `pbo password` | Set a new password |
| `bash ProxmoxBackupOperator/install.sh` | Update after a `git pull`. Your data is kept |
| `bash ProxmoxBackupOperator/install.sh --uninstall` | Remove the app. Your backups stay |

The [guide](docs/GUIDE.md) covers going from simulation to live, nginx, restoring a backup and troubleshooting.

## Status

The project is young. Its automated tests run against a simulated Proxmox server that covers failures, lost connections and restarts halfway through a backup. They do not replace testing in your own setup: start in simulation, try one machine, and **restore a backup before you rely on it**.

## Inside the code

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/python tests/fake_proxmox.py   # a simulated Proxmox to try the panel with
```

| File | What it does |
| --- | --- |
| `pbo/rules.py` | The rules: when to back up and what is surplus. No network, no disk |
| `pbo/service.py` | Monitoring, queue, retries and deletion |
| `pbo/proxmox.py` | Proxmox API calls. Every write goes through the simulation guard |
| `pbo/store.py` | JSON storage |
| `pbo/stats.py` | Analytics |
| `pbo/web.py`, `pbo/auth.py` | Panel and sign-in |
| `pbo/notify.py` | Telegram |
| `pbo/i18n.py`, `pbo/idiomas/` | Translations. The source text is in Spanish |
| `install.sh`, `instalar.py` | Installer |
| `construir.py` | Builds `dist/install.sh`, the installer and the app in a single file |

## License

Free to use, at home or at work. The source is here for you to read and audit, but it is **not open source**: you may not modify or redistribute it. Changes are made in this official repository, and bug reports and suggestions are welcome in [Issues](https://github.com/0xenca/ProxmoxBackupOperator/issues). To share it, link here. See the [license](LICENSE) for the full terms.

---

<sub>An independent project, not affiliated with or endorsed by Proxmox Server Solutions GmbH. Proxmox is a registered trademark of its owner. The machines in the screenshots are made up.</sub>
