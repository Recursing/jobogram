# Jobogram

I built Jobogram for my sister, so curated job leads could come straight to her via Telegram and she can easily manage applications. It collects listings from job boards, ranks them against a candidate profile (based on her CV, stated preferences, and feedback on previous job leads), and sends her a digest with links to apply. Telegram reactions, application status, and reminders are saved in a local SQLite db.

Jobogram can post to a private Telegram chat or a group chat where the candidate and others can follow the same digest.

<img width="1230" height="2214" alt="image" src="https://github.com/user-attachments/assets/7ca3bbbd-60c8-4856-bb18-c33e569625bc" />


## Get started

You’ll need Python 3.14, [uv](https://docs.astral.sh/uv/), the [Codex CLI](https://developers.openai.com/codex/cli/) signed in on the machine that runs Jobogram, and a Telegram account. The launchers use Bash and the run lock uses Unix file locking, so use Linux, macOS, or WSL.

```bash
git clone https://github.com/Recursing/jobogram.git
cd jobogram
uv sync --locked
cp .env.example .env
chmod 600 .env
```

### Connect Telegram

1. Open [@BotFather](https://t.me/BotFather) in Telegram, send `/newbot`, and put the bot token in `TELEGRAM_BOT_TOKEN` in `.env`.
2. Choose where Jobogram should post.
   - **Private chat:** Open a chat with the bot and send `/start`.
   - **Group chat:** Add the bot to the group, make sure it can send messages, and send `/start@your_bot_username` in the group. Use the group chat ID for `TELEGRAM_CHAT_ID`.
3. Before starting the feedback worker, run the snippet below from the checkout. It prints the destination chat ID and the sender’s user ID for recent messages to the bot. Have the person receiving job recommendations send the command so you can identify their user ID.

```bash
(
  set -a
  . ./.env
  set +a
  uv run --locked python - <<'PY'
import os
import requests

token = os.environ["TELEGRAM_BOT_TOKEN"]
try:
    result = requests.get(
        f"https://api.telegram.org/bot{token}/getUpdates", timeout=15
    ).json()
except requests.RequestException:
    raise SystemExit("Could not read updates from Telegram.") from None
if not result.get("ok"):
    raise SystemExit(result.get("description", "Telegram rejected the request"))
for update in result["result"]:
    message = update.get("message", {})
    if "chat" in message and "from" in message:
        print("chat ID:", message["chat"]["id"], "| sender ID:", message["from"]["id"])
PY
)
```

4. Set `TELEGRAM_CHAT_ID` to the destination chat ID, including any leading minus sign, and `TELEGRAM_CANDIDATE_ID` to the candidate’s user ID. In a direct chat with the candidate, the two IDs are the same. Leave `TELEGRAM_MAINTAINER_ID` blank unless you also want to authorize a trusted maintainer.
5. Check your connection with `bin/check-readiness --live-telegram`. Add `--live-codex` to test both configured scoring models.

### Personalize scoring

Create `private/profile.md` and set `JOB_DIGEST_PROFILE=private/profile.md` in `.env`. A short profile is enough. Summarize the candidate’s experience, target roles, seniority, locations, languages, and any hard requirements. Jobogram sends the profile to the scoring service, so include only details the candidate wants to share for scoring.

## Configure the search

Edit the existing sections in [`config.toml`](config.toml). This example searches for London and remote roles.

```toml
[search_scope]
countries = ["United Kingdom"]
cities = ["London"]
aliases = ["Remote"]
```

| Section | What to set |
| --- | --- |
| `[sources.<name>]` | Toggle `enabled` and set any queries, boards, or filters in that source’s section. 80,000 Hours, EA Opportunities, GlobalJobs, and Arbeitnow are enabled by default. Some sources use their own query settings alongside the shared search scope. |
| `[prefilter]` | Set the listing age limit and enable title, language, or employer exclusions that match your search. |
| `[scoring]` | Choose the first-pass and final Codex models and set `screen_threshold` for promotion to the final pass. Use an absolute `command` path if a scheduler cannot find `codex`. |
| `[run]` | Set the recommendation `threshold`, the normal weekly `job_cap`, and the score floor and cap for exploratory listings. |
| `[schedule]` | Set one weekly run with an IANA time zone, a weekday, and a local start time in `HH:MM` format. |

Optional sources can require extra credentials in `.env`.

| Source | Environment variable |
| --- | --- |
| Exa | `EXA_API_KEY` |
| TheirStack | `THEIRSTACK_API_KEY` |
| Welcome to the Jungle | `WTTJ_ALGOLIA_KEY` |
| Probably Good | `PROBABLY_GOOD_ALGOLIA_KEY` |
| 80,000 Hours salary labels only | `EIGHTY_THOUSAND_HOURS_ALGOLIA_KEY` |

## Run it

```bash
bin/run --dry-run --limit-scored 10  # Fetch and score a sample without posting
bin/run                             # Post matching jobs to Telegram
bin/collect-feedback --watch        # Process reactions and deliver reminders
```

The dry run still contacts the selected boards and uses Codex. Keep one feedback worker running per bot.

To automate delivery, preview the cron entry with `uv run --locked python -m src.schedule`, then install it with `uv run --locked python -m src.schedule --install`. For a persistent feedback worker on Linux, adapt the paths and `PATH` in [the example systemd user unit](deploy/job-digest-feedback-user.service) before installing it.

## Control Jobogram from Telegram

With `bin/collect-feedback --watch` running, reply to a Jobogram message in the configured private chat or group. Replies to the bot work in groups with [Telegram privacy mode](https://core.telegram.org/bots/features#privacy-mode) enabled. The candidate and optional maintainer can also message the bot directly.

| Example message | What Jobogram does |
| --- | --- |
| “Send me all the application links you posted in the last two weeks, in one list.” | Rebuilds a numbered list from jobs already delivered to the configured chat. Long lists span multiple Telegram messages. When a run posts job cards, Jobogram also sends a recap. |
| “Show me more remote roles.” | Saves a preference for future scoring. |
| “Start the weekly search on Tuesday at 09:00 Europe/London.” | Treats this as a recurring schedule change. With `crontab` available, the worker can update `config.toml` and install the new schedule. |
| “From now on, include the location first in the recap.” | Treats this as a request to change future digests. The worker can use Codex to edit and test the change. |

Only the Telegram user IDs configured as `TELEGRAM_CANDIDATE_ID` or `TELEGRAM_MAINTAINER_ID` can authorize repository changes. The worker tests proposed edits in an isolated copy and applies passing patches as uncommitted changes in the running checkout. Run the worker under a supervisor such as the example systemd unit so it can restart after applying a patch.

Keep `.env`, the candidate profile, `state.db`, logs, and feedback records local. The offline test suite runs with `uv run --locked pytest -q`.
