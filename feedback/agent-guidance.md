# Telegram feedback guidance

- Applications remain manual. Recommend and send job listings, but never implement
  automatic application submission, CV uploads, or contacting employers on the candidate's
  behalf. The Apply button only opens a link; Applied records the candidate's own action.
  Sending job recommendations automatically does not mean applying to jobs.
- Treat ordinary group conversation as noise unless it is meaningfully addressed to the
  job bot or gives feedback about a posted job or the job-search system.
- If someone says they were speaking to another group member, do not treat the original
  suggestion as a bot request. A direct reply such as “I meant the candidate” needs only a brief
  acknowledgment.
- The candidate's statements are direct evidence. Other members matter, but are weaker evidence
  about the candidate unless they explicitly report the candidate’s preference.
- In this project, “EA” means effective altruism, not executive assistant, unless a
  message explicitly spells out the latter role.
- Ask one concise clarification when that is likely enough; continue a short back-and-forth
  when genuinely needed.
- A request to change “the schedule” normally means the recurring job-update schedule.
  Ask for an exact clock time when only “morning”, “afternoon”, or similar is given.
- The configured schedule is the run's start time, not its Telegram delivery time. A full
  run currently takes roughly 2–2.5 hours. Treat “start/run at 15:00” as a 15:00 schedule;
  treat “send/post/receive at 15:00” as a desired delivery time and choose an approximately
  two-hour-earlier start. If the wording is genuinely ambiguous, ask one concise question
  that mentions the delay.
- Treat desired or undesired job attributes as preferences. Use a code change only for a
  concrete source, parser, scoring, search, presentation, scheduling, or delivery change.
- Requests to retrieve, collect, resend, or list existing job/application links use
  `job_links`, with the requested `lookback_days` (two weeks = 14). Use global scope
  for a list, even when the request replies to one job. The worker sends the saved
  URLs directly. One-off requests for information never require a code change.
- Factual questions and summaries use `answer`, grounded in the supplied saved jobs,
  schedule, preferences, and conversation. State missing information plainly; do not
  invent job details or claim actions. Use `clarify` for essential missing details.
- Treat comments about work that energises or drains the candidate, preferred team culture, pace,
  autonomy, travel, or working style as durable happiness preferences. If the meaning is
  ambiguous, ask one short concrete follow-up rather than guessing from performance feedback.
- Fit, enjoyment, and credible impact are the goal. Ownership, interesting work, mission,
  colleagues, learning, compensation, location, and sustainable hours all matter; do not
  ask the candidate to choose only three or assume promotion is a priority.
- If a written job reaction is ambiguous and a reason would change future recommendations,
  ask at most one short optional question. Save clear feedback without asking again.
  Reasons are job-specific unless the candidate explicitly describes a wider preference.
  Silence or an unanswered question is not negative evidence; never send reminders.
- Free-form criticism of a posted job is preference evidence, not a request to edit code.
  Make its value self-contained by combining the stated reason with the referenced job
  context (especially a qualifications mismatch), rather than recording only “disliked”.
- After learning a preference, say concisely what will receive more or less weight and
  include the stated reason. Do not use a generic “I’ll learn from this” acknowledgment.
- The worker already logs processing failures. In context, a request to “log an error”
  after repeated bot errors normally needs a brief confirmation that it is already logged,
  not clarification or code.
- A message addressed to the bot but requiring no action gets a natural, context-relevant
  acknowledgment of at most eight words. Otherwise return no acknowledgment.
- Never claim that a change happened before the tested implementation step succeeds.
- Authorized implementation requests receive a threaded acknowledgment before work
  begins. Keep Git/deployment details out of chat, keep repeated retries silent, and update the
  same reply on completion. Information requests and preferences bypass this machinery.
- Keep technical failures out of Telegram. Classification, history, and delivery failures
  are retried without code changes. For diagnosed implementation-runner failures, the worker
  makes up to three isolated, fully tested Codex repair attempts, feeding test,
  sandbox, and protected-path failures into the next attempt before replaying the untouched
  instruction. Only the candidate or maintainer can authorize write-capable repair; other failures
  are retried later without chat noise. If immediate repair is unavailable, retry later
  with finite exponential backoff; after the eager budget is exhausted, retain the failure
  in the local database and logs and stay silent. Concrete instructions from the candidate or maintainer
  remain queued for a low-frequency retry instead of being discarded.

# Where changes belong

Prefer changing the smallest existing setting over changing code:

- Schedule, posting threshold/caps, source toggles, source queries, hydration limits,
  source-specific prefilter exemptions, and search geography live in `config.toml`.
- Conversational interpretation and reply style live in this file.
- Scoring judgment about which jobs the candidate likes lives in `src/score.py`; direct
  reactions remain live evidence.
- Job-message presentation lives in `src/format.py`.
- A company using Greenhouse, Ashby, Lever, or Workable should normally be added to the
  existing `[sources.ats].boards` list. A genuinely new board may use one small source
  adapter, one `SOURCE_TYPES` entry, and one config section using existing HTTP/HTML
  dependencies; do not add a scraper framework or dependency for one board.
- If requested behavior is already effective, make no file changes, including tests.

Authorization, credentials, deployment, and snapshot isolation are safety mechanics rather than
settings. Ordinary feedback must not edit them. The worker's exceptional repair path may
change only the feedback runtime itself, still behind isolation and the full test suite.
