## [WIP]

## This project is mostly vibecoded, I suggest not taking it seriously. Clone this repository at your own risk.

# Mammon

A buy-only dollar-cost-averaging bot for one Moomoo Malaysia account. It keeps three US ETFs near fixed weights (`US.IVV` 60%, `US.CIBR` 20%, `US.ARTY` 20%) by proposing buys from deposited cash. It never sells, never borrows, and buys nothing without the owner's approval in Discord.

What follows is the operator runbook: how to start it, what each stage allows, and what its messages mean.

## Before the first run

1. Install [uv](https://docs.astral.sh/uv/), then run `uv sync` in the repository.
2. Copy `.env.example` to `.env` and fill it in. `.env` is never committed.
3. Start Moomoo OpenD on this machine and log in. Mammon never starts or stops OpenD.
4. Set the stage in `.env` (`MAMMON_STAGE`, next section).
5. Run `uv run python -m mammon doctor`. Go on only when it reports the broker as reachable.

## Stages

One setting, `MAMMON_STAGE`, decides what the bot may do. Move up one stage at a time.

| Stage | Account | What it does | Can it buy? |
|---|---|---|---|
| `DEV` (default) | Simulated | Runs the whole cycle on a fake broker, with its own ledger (`data/mammon-dev.sqlite3`). Cards are tagged `[DEV]`. | No |
| `SHADOW` | Real, read-only | Posts the brief it would raise, marked `SHADOW, nothing will be bought`, with no buttons. | No |
| `LIVE_MANUAL` | Real, read-only | Posts a brief with Approve and Abort. After Approve it posts an order card; you place the orders in the Moomoo app, and it checks the fills, the fees and the settlement. | Only you, by hand |
| `LIVE_API` | Real | After Approve and then Confirm, the bot places the orders itself. Needs the trade password in `.env` and `mammon arm`. | Yes, after two presses |

A cycle belongs to the stage it started at. If you change the stage while a cycle is open, the bot leaves that cycle alone and tells you to restart at its stage to finish it.

## Commands

Run each as `uv run python -m mammon <command>`.

| Command | What it does |
|---|---|
| `doctor` | Read-only check. Prints the stage, the ledger path, whether the Discord settings are complete, and OpenD's health. Exit code 0 when the broker is usable, 1 when not. |
| `run [--rehearse]` | Runs the bot until you stop it with Ctrl-C. Only one instance can run (lock file `data/mammon.lock`). On start it logs in to Discord, recovers any open cycle, catches up on a missed poll, then follows its schedule. `--rehearse` is DEV-only (WP-09): auto-fills approved legs 1 minute after the order card and runs the simulated sweep 1 minute after fills. |
| `status` | The open cycle and its next deadline, any pause or halt, the last review attempt and the last broker read, from the ledger. Works while the bot is stopped. |
| `cycle <id>` | One cycle in detail. |
| `approve <id>` | Approve a brief from the terminal when Discord is down. It shows the legs and asks you to type the cycle id again. It refuses while `run` is active (exit code 3): approve in Discord instead, or stop the bot first. |
| `arm` | `LIVE_API` only. Creates the armed file after you type `ARM`. Without it the bot cannot place an order. |
| `discord-smoke [--minutes N]` | Posts a test card to `#log` and reports who may press its buttons. Touches no account. |
| `report [--days N] [--redact]` | One block per recent session (default 14): the attempts, the final code, the rates, the oldest quote's age, the clock skew, own cash beside the broker's `power`, the plan, the alerts. Read-only. `--redact` shows percentages and differences instead of dollar amounts, for pasting to an agent. |
| `backup` | A checked copy of the ledger in `data/backups/`, now. Safe while the bot runs. |

Only `run` updates the ledger's format after an upgrade (it copies the ledger first). The other commands refuse an older format with "stop the bot and start it once with this build".

## What `run` does, and when

| When | What |
|---|---|
| 09:40 New York time, Monday to Friday | The daily poll: read the account, plan, run the checks, post a brief or say why not. |
| 09:05 Malaysia time, Monday to Friday | The settlement check for the last buy: has the ringgit been converted, is a top-up needed, was interest charged. |
| Every 60 seconds | Timers: approval expiry, the 45-minute reminder, posting and expiry of the order card, the fill watch, fee retries. Then whatever is due (below). |
| Once a day | A checked copy of the ledger in `data/backups/` (the newest 14 are kept). |

**When due, not only on the clock.** Every minute the bot also checks what is due, so a job missed while the computer was off runs at the next minute:

- **Settlement:** while a buy waits for its ringgit conversion, the balances are read at once and then at most once an hour. An unreadable account is tried again after 15 minutes.
- **Interest:** the cash flows of every day not read yet, up to yesterday.
- **Review:** after a review that ended without a brief, another every `MAMMON_REPOLL_MIN` minutes (default 15; 0 turns this off), from 09:40 New York time until the approval deadline or quiet hours, at most 24 a session. A repeat that ends with the same skip as the one before posts nothing, so a late deposit still gets a brief without filling `#log`.
- **A status line:** once a session, one line in `#log` when no review can run at all (paused, halted, or a cycle from an earlier day still open).

At start the bot recovers the open cycle, runs the timers once (a brief left open from last night expires), then does whatever is due.

**The log.** `run` writes its log to `data/logs/mammon.log` as well as the terminal (rotated at midnight UTC, 30 days kept, readable by you only). Under systemd the journal keeps it instead: `journalctl -u mammon`. The VM setup is in `deploy/README.md`.

No new brief is raised during quiet hours (00:30 to 08:00 Malaysia time by default, `MAMMON_QUIET_HOURS_MYT`).

## In Discord

Three channels:

- **`#approvals`**: briefs and order cards. This is where you press buttons.
- **`#alerts`**: anything that needs your attention. Halts and top-up requests ping you; waits do not.
- **`#log`**: skips, summaries and routine notes.

Buttons, which only the configured approver can press:

| Where | Buttons |
|---|---|
| A brief | **Approve**, **Abort** (and **Confirm** as a second step at `LIVE_API`) |
| An order card | **Done** when you have placed the orders, **Cancel** if you placed none |
| A follow-up notice about missing fills | **Recheck**, **Finish** (settle with what filled), **Cancel** |

Slash commands:

| Command | What it does |
|---|---|
| `/mammon status` | What the bot is doing now: the stage, the open cycle and its next deadline, the last review and broker read, OpenD's state now, and the memory of the bot, OpenD and the machine. |
| `/mammon review` | Run a review now. |
| `/mammon pause` | No new cycle until you resume. An open cycle continues. |
| `/mammon resume` | Clears a pause and a halt. The next review checks the cause again. |
| `/mammon cycle <id>` | One cycle in detail. |
| `/mammon positions` | Holdings and weights. |
| `/mammon help` | What each command does. |

## What the messages mean

Every outcome has one of four classes. The class tells you whether you need to act.

| Class | Where | Meaning | What to do |
|---|---|---|---|
| **SKIP** | `#log` | Nothing to do this time. | Nothing. |
| **WAIT** | `#alerts`, no ping | Something is not ready. The bot tries again at the next poll, and reminds you if it lasts two trading days. | Usually nothing; fix the cause if it persists. |
| **HALT** | `#alerts`, pings you | The bot has stopped opening cycles. | Check the Moomoo app, then `/mammon resume`. |
| **TOPUP** | `#alerts`, pings you | The account needs ringgit. The message gives the amount. | Deposit by FPX. |

The codes you are most likely to see:

| Code | Class | Meaning |
|---|---|---|
| `MARKET_CLOSED`, `OUTSIDE_SESSION_WINDOW` | SKIP | Weekend, holiday, or outside the review window. |
| `BELOW_MINIMUM` | SKIP | There is no usable cash, or less than the smallest IVV order. Normal before a deposit. |
| `FRICTION_HOLD` | SKIP | The cash is too small: fees would be more than 2.5% of the buy. It waits for the next deposit. |
| `ALREADY_APPROVED_THIS_SESSION`, `BRIEF_LIMIT_REACHED`, `ABORTED_THIS_SESSION` | SKIP | One approval, three briefs, and no brief after an Abort, per trading day. |
| `APPROVAL_EXPIRED`, `NO_FILL` | SKIP | A brief was not approved in time, or an order card ended with nothing bought. |
| `FLOAT_PENDING` | WAIT | The last buy has not been converted from ringgit yet. Normal for a day after a buy. |
| `OPEND_UNAVAILABLE`, `QUOTES_UNAVAILABLE` | WAIT | OpenD is not running or not logged in, or quotes are missing. Start or log in to OpenD. |
| `MARKET_NOT_LIVE`, `CLOCK_SKEW`, `QUOTE_...` | WAIT | The market is not in regular hours, this PC's clock is off by more than a minute, or a quote looks wrong. |
| `FX_MISMATCH_BNM`, `FX_OUT_OF_BAND` | WAIT | The account's exchange rate is more than 2% from Bank Negara's, or outside sane bounds. |
| `RINGGIT_DEBIT_ABOVE_LIMIT` | WAIT | The ringgit balance is more than RM 5 negative. A top-up clears it. |
| `STAGE_MISMATCH` | WAIT | An open cycle belongs to another stage. Restart at that stage to finish it. |
| `CARD_UNCONFIRMED` | WAIT | The bot could not confirm that the order card reached Discord. The notice repeats the legs and the deadline, or tells you to place nothing. |
| `ORDER_STATE_UNKNOWN`, `ORDERS_STILL_WORKING`, `API_ORDERS_UNFILLED` | HALT | An order may exist, or is still open. Check the order list in the Moomoo app before resuming. Nothing is ever sent twice. |
| `T1_OVERDUE` | HALT | The ringgit conversion has not happened three working days after a buy. |
| `MARGIN_INTEREST_CHARGED` | HALT | An interest entry appeared in the cash flow. The account should never borrow. |
| `FEE_MODEL_DRIFT` | HALT | Real fees were above the estimate on two cycles. The fee model needs a look. |
| `ACCOUNT_MISMATCH`, `SCHEMA_DRIFT` | HALT | The account is not the expected one, or the broker's data changed shape. |
| `RESTART_BEFORE_EXECUTION`, `RESTART_DURING_EXECUTION` | HALT | The bot restarted in the middle of an API cycle. It does not continue on its own. |
| `UNEXPECTED_ERROR` | HALT | A bug. The log has the details. |

A refused Approve is not an alert. The reply says why (for example the plan moved, or the approved amounts no longer fit the cash), and a new brief follows when the day still allows one.

When Approve cannot check right now (OpenD or the quotes unreadable for a moment, a quote a minute old, the market state or the clock not right yet), the reply says "I could not re-check just now". The brief stays as it is: press Approve again a minute later. Nothing is approved without a check that passed, and the deadline does not move.

## Rules the bot never breaks

- Buys only, and only `US.IVV`, `US.CIBR` and `US.ARTY`.
- Never more than the account's own cash: no margin, with a reserve kept for fees and price moves.
- Never more than the cycle cap (`MAMMON_MAX_CYCLE_USD`).
- Never without your approval, and never twice for the same approval.
- Below `LIVE_API` it cannot place an order at all.

## For developers

```
uv run ruff format --check .
uv run ruff check .
uv run mypy src scripts tests
uv run pytest -q
```

Tests never touch the network or a real account. The `opend` tests are deselected by default and are run by the owner only.
