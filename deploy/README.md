# Mammon on the shared VM

The owner runs every command here, over SSH. Agents never run them. The VM is a GCP e2-micro (Debian 12, 970 MB RAM, 2 GB swap) shared with **Victoria**, a bot that serves real people around the clock. Mammon and OpenD together have about 378 MB.

## Rules, before anything else

- **Never touch anything of Victoria's:** the units `victoria`, `victoria-update.*`, `victoria-backup.*`; `/usr/local/sbin/victoria-*`; `/home/vicky`; `/var/backups/victoria`; `/etc/victoria`; her `.env`, her Discord token, her updater, timers, backups, and the `stable` / `stable-bin` branches of her repository.
- **No system-wide change without the owner's own decision:** no apt upgrade of glibc or libstdc++, no change to swap, sysctl, the kernel, the time zone, or a firewall rule that blocks outbound HTTPS or the Discord gateway.
- **Never run Mammon on the PC and on the VM at the same time.** Stop the PC's bot and OpenD first: one Discord token, one OpenD login, and a second bot would post duplicate briefs.
- **Deploy only between sessions.** While the US is on winter time (early November to mid-March): after 05:15 and before 22:30 Malaysia time. On US summer time everything is an hour earlier: after 04:15 and before 21:30.
- **No inbound port.** OpenD's API listens on 127.0.0.1 only, and no GCP firewall rule is added for it.

## Paths

| What | Where | Mode |
|---|---|---|
| Mammon's user | `mammon` (system user, home `/home/mammon`) | home 700 |
| The code | `/home/mammon/mammon` (a clone of the private remote) | |
| The bot's settings | `/home/mammon/mammon/.env` | 600 |
| The ledger, its backups, the lock | `/home/mammon/mammon/data/` (`backups/` 700, files 600) | |
| OpenD | `/home/mammon/opend/` (the headless Linux build) | |
| OpenD's settings (API address and port; no account or password since OpenD 10.10) | `/home/mammon/opend/OpenD.xml` | 600 |
| OpenD's login account | `/home/mammon/opend/opend.env` (from `deploy/opend.env.example`) | 600 |
| The units | `/etc/systemd/system/mammon.service`, `mammon-opend.service` | 644 |

## 1. Install (once)

1. **The user.**

   ```bash
   sudo adduser --system --group --home /home/mammon --shell /bin/bash mammon
   sudo chmod 700 /home/mammon
   ```

2. **uv and Python 3.12**, for this user only. Debian 12 ships Python 3.11; uv's own Python changes no system library.

   ```bash
   sudo -u mammon -H bash -lc 'curl -LsSf https://astral.sh/uv/install.sh | sh'
   sudo -u mammon -H bash -lc '~/.local/bin/uv python install 3.12'
   ```

3. **Read-only access to the private remote.** Make a deploy key and add its public half to the remote as a **read-only** deploy key:

   ```bash
   sudo -u mammon -H bash -lc 'ssh-keygen -t ed25519 -N "" -f ~/.ssh/mammon_deploy && cat ~/.ssh/mammon_deploy.pub'
   ```

   Then in `/home/mammon/.ssh/config` (mode 600), with your remote's host:

   ```text
   Host mammon-remote
       HostName github.com
       User git
       IdentityFile ~/.ssh/mammon_deploy
       IdentitiesOnly yes
   ```

4. **The code.**

   ```bash
   sudo -u mammon -H bash -lc 'git clone mammon-remote:<owner>/<repo>.git ~/mammon && cd ~/mammon && ~/.local/bin/uv sync --locked --no-dev'
   ```

5. **The bot's settings.** Copy `.env.example` to `.env` in `/home/mammon/mammon`, `chmod 600`, and fill it in: `MAMMON_STAGE=SHADOW`, Mammon's **own** Discord values. The ledger starts fresh: copy nothing from the PC.

6. **OpenD.** Unpack the headless Linux OpenD (10.10 or newer) from Moomoo into `/home/mammon/opend` (owned by `mammon`). In `OpenD.xml` set only the API address `127.0.0.1` and the port `11111`. Since OpenD 10.10 neither the account nor the password goes into `OpenD.xml` (plan `X7`): you log in once by hand (section 2), and OpenD remembers it. Optionally add a telnet address `127.0.0.1` and port (for example `22222`): that is how a phone code reaches OpenD if it asks again while running as a service. Then:

   ```bash
   sudo -u mammon -H bash -lc 'cp ~/mammon/deploy/opend.env.example ~/opend/opend.env && chmod 600 ~/opend/opend.env ~/opend/OpenD.xml'
   ```

   and put the login account into `opend.env`. The unit starts OpenD with `-cfg_file`, `-login_account=$OPEND_LOGIN_ACCOUNT`, `-login_by_remember=1` and `-lang=en`. The account is visible to `ps` on this VM; that is accepted (the owner is its only human user).

## 2. The first login (weekend 21 to 22 November, interactively)

1. On the PC: stop the bot (Ctrl-C in its tmux window), then OpenD.
2. On the VM, in the foreground, the first start, with no remembered login yet:

   ```bash
   sudo -u mammon -H bash -lc 'cd ~/opend && ./OpenD -cfg_file=$HOME/opend/OpenD.xml -lang=en'
   ```

   OpenD asks for the account and the password in the terminal: choose to remember the login. Answer a phone code if Moomoo asks for one (in the console: `input_phone_verify_code -code=123456`), and accept the API questionnaire and agreement if prompted. Wait for "Login successful" and the market permissions: US stocks must show LV3 or better, as on the PC. Then stop it with Ctrl-C.
3. Check the remembered login once, the way the unit will start it:

   ```bash
   sudo -u mammon -H bash -lc 'cd ~/opend && set -a && . ./opend.env && ./OpenD -cfg_file=$HOME/opend/OpenD.xml -login_account=$OPEND_LOGIN_ACCOUNT -login_by_remember=1 -lang=en'
   ```

   It should log in without asking for the password. Stop it with Ctrl-C.
4. Not verified yet: whether Moomoo accepts a Malaysian account from a US data-centre address without further checks. If it refuses, stop here and keep the PC.

## 3. The units

1. **Before installing**, make sure none of Victoria's units has a pending change that a reload would apply:

   ```bash
   for u in victoria.service victoria-update.service victoria-update.timer victoria-backup.service victoria-backup.timer; do
     printf '%s ' "$u"; systemctl show "$u" -p NeedDaemonReload --value
   done
   ```

   Every line must end in `no`. If one says `yes`, stop and ask the owner: a reload would apply someone else's change to her.

2. **Install Mammon's two files only**, then reload:

   ```bash
   sudo install -m 644 /home/mammon/mammon/deploy/mammon-opend.service /etc/systemd/system/
   sudo install -m 644 /home/mammon/mammon/deploy/mammon.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

3. **OpenD, then a check, then the bot:**

   ```bash
   sudo systemctl enable --now mammon-opend
   journalctl -u mammon-opend -n 40 --no-pager      # "Login successful"
   ss -ltn | grep 11111                              # 127.0.0.1:11111 only
   sudo -u mammon -H bash -lc 'cd ~/mammon && .venv/bin/python -m mammon doctor'
   sudo systemctl enable --now mammon
   journalctl -u mammon -f                           # recovery, tick, catch-up
   ```

   A cold start on this CPU can take tens of seconds (pandas and the moomoo library). That is not a failure.

4. `journalctl` keeps the logs. If `/var/log/journal` does not exist, the journal is lost at reboot; creating that folder is a system change, so ask the owner first.

## 4. Daily checks during the soak (at least 7 days of SHADOW)

Once or twice a day, write down:

| What | How |
|---|---|
| Mammon's memory, OpenD's, free memory, swap | `/mammon status` in Discord (its last lines) |
| The same from the shell | `ps -o pid,rss,comm -u mammon` and `free -m` (never `cmd`: OpenD's command line holds the login account) |
| Victoria's view | her `!health` |
| Any OOM kill | `journalctl -k --since today \| grep -i -E 'oom\|killed process'` |

Pass: available memory stays above about 50 MB, swap use does not keep climbing, no OOM kills, both bots answer. On a failure, tell the owner. Victoria's fallback is decided by the owner and her agents.

## 5. Updating

Only between sessions (see the rules above). Stop the bot first, so it never runs on half-replaced code, and start it again only if every step succeeded:

```bash
sudo systemctl stop mammon
sudo -u mammon -H bash -lc 'cd ~/mammon && .venv/bin/python -m mammon backup && git pull --ff-only && ~/.local/bin/uv sync --locked --no-dev' \
  && sudo systemctl start mammon
journalctl -u mammon -n 40 --no-pager
```

If a step failed, the bot stays stopped: fix the cause, or go back one version (below), then start it.

Write the new commit and the time into `AGENTS/STATE.md`. During SHADOW, the last five sessions before the Phase 6 exit must all run on one commit.

**Going back one version:** stop the bot, `git log --oneline -5`, then as `mammon`: `git checkout <previous commit> && ~/.local/bin/uv sync --locked --no-dev`, then start it. Afterwards `git checkout main` brings the clone back for the next `git pull --ff-only`.

If the newer version had changed the ledger's format, the older build refuses that ledger (exit code 4). The copy taken just before the change is in `data/backups/` (named `mammon-v<N>-<time>.sqlite3`). Stop and ask before putting it back: anything recorded since would be lost.

## 6. When something is wrong

| You see | Do |
|---|---|
| `mammon-opend` keeps restarting, or OpenD asks for a code or a password | The remembered login has lapsed. `sudo systemctl stop mammon-opend`, log in by hand again (section 2, steps 2 and 3), then `sudo systemctl start mammon-opend`. The bot waits with `OPEND_UNAVAILABLE` meanwhile. |
| The bot stopped with exit code 4 | The ledger failed its integrity check, or it was written by a newer version. The journal names the newest backup in `data/backups/` (`mammon-latest.sqlite3` is at most an hour old). Stop and ask before restoring anything. |
| Exit code 3 | Another Mammon holds the lock. Is the PC bot still running? |
| `start-limit-hit` | Five failures in 15 minutes. Read the journal, fix the cause, then `sudo systemctl reset-failed mammon` (or `mammon-opend`) and start it. |
| The machine is short of memory | `/mammon status`, `free -m`. Stop Mammon before anything of Victoria's is affected, and tell the owner. |
