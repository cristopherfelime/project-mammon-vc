"""The text of `.env.example`: names only, no secrets.

It lives in code so a test can prove it lists exactly the names `Settings` reads. To
write the file, the owner runs:

    uv run python -m mammon.config.env_example > .env.example

Comments sit on their own lines. A comment after a value is easy to mis-parse.
"""

from __future__ import annotations

import sys
from typing import Final

ENV_EXAMPLE: Final = """\
# Mammon settings: names only. Copy to .env and fill in the values yourself.
# Agents never read .env. The loader rejects unknown MAMMON_, MOOMOO_ and DISCORD_
# names, so a typo fails at start instead of being ignored.

# --- stage (plan 6.2): DEV, SHADOW, LIVE_MANUAL or LIVE_API ---
MAMMON_STAGE=DEV

# --- OpenD ---
MOOMOO_HOST=127.0.0.1
MOOMOO_PORT=11111
# Optional on 127.0.0.1. Required when OpenD runs on another machine.
RSA_KEY_PATH=
MOOMOO_ACC_SUFFIX=5157
# Leave empty below LIVE_API. The bot refuses to start if it is set at an earlier stage.
TRD_PWD_MD5=

# --- Discord (required from SHADOW upward) ---
DISCORD_BOT_TOKEN=
DISCORD_GUILD_ID=
DISCORD_APPROVER_USER_ID=
DISCORD_CH_APPROVALS_ID=
DISCORD_CH_ALERTS_ID=
DISCORD_CH_LOG_ID=

# --- risk: defaults shown, bounds enforced in code ---
# 4.00 to 4.65
MAMMON_SAFETY_BUFFER_USD=4.50
# may be lowered, never raised above 0.025
MAMMON_MAX_FRICTION=0.025
# 5.00 to 1000
MAMMON_MAX_CYCLE_USD=250
# 0.010 to 0.030
MAMMON_DRIFT_RESERVE=0.015
# 15 to 30 minutes before the close
MAMMON_APPROVAL_CUTOFF_MIN=30
# AMOUNT or QTY
MAMMON_CARD_ENTRY_MODE=AMOUNT
# no new brief is raised inside this window, Malaysia time
MAMMON_QUIET_HOURS_MYT=00:30-08:00
# minutes between review attempts inside a session: 5 to 120, or 0 for no re-poll
MAMMON_REPOLL_MIN=15

# --- operations ---
MAMMON_DB_PATH=data/mammon.sqlite3
# optional dead-man ping, https only
MAMMON_HEARTBEAT_URL=
"""


def main() -> None:
    sys.stdout.write(ENV_EXAMPLE)


if __name__ == "__main__":
    main()
