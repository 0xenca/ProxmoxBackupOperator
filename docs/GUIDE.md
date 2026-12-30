# Proxmox Backup Operator guide

[Versión en español](GUIA.md)

The app decides when to back up each machine and asks Proxmox to run its own backup to the storage you choose. **It does not copy or move files, and it does not connect to that storage:** it only talks to Proxmox. It installs in **simulation mode**: it shows what it would do, but backs up and deletes nothing.

> The automated tests use a simulated Proxmox. Start in simulation and carry on with a single machine.

## 1. Create the container and install

1. In Proxmox, create an unprivileged container (CT) from the **Debian 13** template: 1 CPU, 512 MB of memory and 4 GB of disk. Leave “Nesting” ticked and give it a fixed IP.
2. Open the container's console as root and run:

```sh
apt-get update && apt-get install -y git
git clone https://github.com/0xenca/ProxmoxBackupOperator.git
bash ProxmoxBackupOperator/install.sh
```

It asks for the port, the username, your time zone, the IP of your nginx if you have one, and the panel password. When it finishes, it shows the address to open.

The installer uses the system language, or English if it is neither English nor Spanish. To choose it yourself, add `--language en` or `--language es`. You can change the app's language in the header at any time.

## 2. Connect to Proxmox

Sign in and open the **wizard** (Settings, Proxmox connection). It takes you through everything:

1. **Create the user.** Write the name of the storage where you want the backups, as shown under **Datacenter, Storage**. Copy the commands and paste them into your node's **Shell**, as root:

```sh
pveum role add BackupGuests --privs "VM.Audit VM.Backup"
pveum role add BackupStorage --privs "Datastore.Audit Datastore.AllocateSpace"
pveum role add BackupNodes --privs "Sys.Audit"
pveum user add backups@pve --comment "Backup Operator"
pveum acl modify /vms --users backups@pve --roles BackupGuests
pveum acl modify /storage/STORAGE --users backups@pve --roles BackupStorage
pveum acl modify /nodes --users backups@pve --roles BackupNodes
pveum user token add backups@pve app --privsep 0
```

   The last command shows the token secret **only once**. Paste it into the wizard and nowhere else.

2. **Confirm the fingerprint.** Compare it with the one in Proxmox, under your node, “Certificates”.
3. **Check the permissions.** The wizard tells you if one is missing and how to add it.
4. **Choose the storage.**

This user cannot start, stop or configure machines. Proxmox uses the same permission to back up and to restore, so keep the secret safe.

### Schedule and Telegram

Under **Settings**, the app reviews every day at 03:00 and backs up always-on machines every 7 days unless you change it.

Telegram is optional:

1. Talk to `@BotFather`, create a bot with `/newbot` and copy its token.
2. Write anything to your bot.
3. Get your chat number, for example with `@userinfobot`.
4. Save both and send the test message.

### Behind your nginx

```nginx
location / {
    proxy_pass http://CONTAINER-IP:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Write the nginx IP under **Settings, Panel**. Without it, everyone seems to come from the same address, and someone else's failed sign-ins would lock you out.

In your firewall, allow the panel port only from nginx and from your own network.

## 3. From simulation to live

1. **Simulation:** leave it for a few days. In **History**, each review explains what it would do with each machine and why. Keep your current Proxmox backup job for now.
2. **Trial:** in Settings, pick a single machine. The app only acts on that one. Back it up, check it and **restore** the backup following step 5. Try a container too, not just a virtual machine.
3. **Live:** when you are happy, switch to live mode and remove the daily Proxmox job.

### Backups you already had

The app does not delete backups it did not make without your permission. **Backups** lists the surplus ones so you can tick those to delete. If you later want it to do that by itself, there is a box in Settings.

## 4. Daily use

| Page | What for |
| --- | --- |
| Machines | See what it will do with each one and why, back up now, exclude it or change its frequency |
| Backups | Protect, unprotect or delete by hand |
| History | The result of each review and each backup |
| Audit | Who did what, when and with what result |
| Analytics | Sizes, times, failures and space used over the last 30 days, by day and by machine |

Good to know:

- **Only the latest backup** of each name and ID is kept by default. Under Settings, “Which backups are kept”, you can keep older ones too. Surplus ones are deleted once the new one has succeeded and is in the storage.
- **Protected backups are separate.** They are never deleted automatically, and making a protected backup does not delete the normal one. Proxmox allows this user 5 per machine unless you raise the limit on the storage.
- **If Proxmox finishes with warnings** (`WARNINGS`), the app keeps both backups and tells you. The next good backup clears the older ones.
- **Notes in Proxmox.** Each backup is saved with the machine's name, its ID and the time Proxmox recorded for that backup, in the time zone set under Settings: `web-server, 105, 2026-12-23 15:12:00`. Backups made before version 0.9.0 keep the note they had.
- **If you rename a machine**, it counts as a different one. Backups with the old name can only be deleted by hand.
- **When it reads Proxmox.** Only before each review, before each backup and when you press “Refresh”. There is no background polling: the header shows when the data was read. What happened in between comes from the Proxmox task log, however long ago the last reading was. If Proxmox has already deleted part of that log, or a cluster node is off, the app is in doubt and backs up.
- **When a backup starts.** Only in the scheduled review, in a retry, or when you press “Review and back up now” or “Back up now”. Backups are queued one at a time, so the last one can start much later. Excluding a machine removes its waiting automatic backup from the queue.
- **History, audit and analytics keep 30 days.** Older entries are removed automatically. Backups do not depend on them.
- **When in doubt, it backs up.** If there are no logs to tell whether a machine was used, it makes the backup.
- **Why does it want to back this up?** In Machines, open “Options”: you will see when it was last in use and which configuration options differ from the backup.

Commands inside the container:

```sh
pbo status      # is it running?
pbo log         # latest messages
pbo restart
pbo password    # set a new password if you forgot it
```

**Update:** run `git pull` in the project folder and then the installer again. It keeps your data and, if the new version does not start, puts the previous one back.

**Uninstall:** `bash ProxmoxBackupOperator/install.sh --uninstall`. It does not touch the backups already in Proxmox.

## 5. Restore a backup

You do this in Proxmox, so it works even if the app is gone.

### To test, without touching the original

1. In Proxmox, open the storage with the backups and go to **Backups**.
2. Pick the backup and press **Restore**.
3. Enter an **ID that does not exist**, choose the local disk and tick **Unique** if it appears. Do not tick “Start after restore”.
4. Before starting it, disconnect its network: under **Hardware**, network device, tick **Disconnect**. In a container it is under **Network**.
5. Start it and check that your data is there.
6. When you finish, shut it down and remove it. **Check twice that it is the test ID.**

### To recover a machine for real

- **If the original is gone**, restore with the same ID.
- **If it still exists**, it is safer to restore with another ID, check it, and then shut the original down. Restoring on top **erases the current contents**.

## 6. Troubleshooting

| What you see | What to do |
| --- | --- |
| “Proxmox rejects the token” | It is mistyped, deleted or expired. Create another and enter it in Settings |
| “The Proxmox certificate is not the one you confirmed” | Proxmox renews it from time to time. Compare the fingerprint and confirm it again |
| “The Proxmox user lacks a permission” | Open the wizard, which tells you which one is missing |
| “Storage … is not connected” | Check that storage in Proxmox. The app carries on when it returns |
| A container fails with “Permission denied” | This happens to Proxmox with some network storages (SMB or NFS), not to the app. Add `tmpdir: /var/tmp` to `/etc/vzdump.conf` on the host |

## 7. Where the data is

In `/var/lib/pbo`, inside the container, as JSON files: `ajustes.json` (settings), `claves.json` (secrets), `estado.json` (state), `espacio.json` (space used each day), `lectura.json` (the last reading of Proxmox), and one `historial` (history) and one `auditoria` (audit) file per month, with one JSON record per line.

Only the app can read the secrets file, but it is not encrypted. Anyone who signs in to the container as an administrator, or opens a backup of it, could read them.
