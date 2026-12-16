# Chat Assistant: Reliability (compaction failures, crashes, restarts, endpoint rules)

What keeps the chat usable when a compaction fails, a worker dies, the containers restart in the middle of an answer, or the queue is down, and which rules the chat endpoints enforce. Read together with [CHAT_COMPACTING.md](CHAT_COMPACTING.md) (how compaction works) and [CHAT_PROMPT_TEMPLATES.md](CHAT_PROMPT_TEMPLATES.md) (how the chat follows the latest prompt templates).

## Why this change was needed

| Before | Now |
|---|---|
| `is_compacting` was a bare flag. If the worker died mid-compaction (OOM, deploy, kill) the flag stayed set and every send and transfer answered 422 for ever. | The flag alone blocks sending, and the **compact reaper** (Celery beat, every 30 seconds) frees a flag whose worker is not alive: the running compaction keeps a Redis heartbeat key, and a flagged chat without it is freed (`SELECT ... FOR UPDATE`). A hard kill unlocks the chat in about a minute. |
| A failing compaction (provider down, bad key) was tried again on every message, and PRE made the user wait for it each time. | A wait after each failure: 1 hour, then 2, then 3 (counted from the start of the failed run). The 3rd failure in a row **locks** the chat for that wait (only transfer knowledge or a new session) and sends one Slack alert. The last retry failing marks the chat **dead** for good (`is_dead`). PRE, POST and transfer have no time limit of their own: each model call stops at the HTTP caller's 120 second timeout, which counts as a failure. |
| A message redelivered after a restart was sent to the model again and paid twice. | `reply_to_id` (UNIQUE) and `answer_started_at` stop a second call for a message that was answered or already started. |
| A message lost in the queue left a bubble waiting for ever. | The chat reaper fails it after 10 minutes and tells the FE. |
| `make dev` or a redeploy killed workers after 10 seconds, in the middle of a paid call. | SIGTERM drains the in-flight messages (up to 150 seconds, `stop_grace_period`). |
| The queue being down after the row was saved left a row with status 200 that never got a reply, and the client got a 503. | The saved row is failed (502) at once and the FE shows the resend action. |
| Two quick sends could both pass the message limit and run at the same time. | Continue is rate limited to 10 messages per 60 seconds per user and IP. |
| Message text and `params` had no size limit, and a blank message was accepted. | Text is capped at 20,000 characters, `params` at 4,000 characters as JSON, and a blank message is refused. |

## Why the migrations exist

All are additive, one per table, and are already applied on the development database.

| Migration | Table | Columns | Why |
|---|---|---|---|
| `3a1b2c3d4e89` | `df_engine_chat_sessions` | `compacting_started_at`, `compact_fail_count`, `compact_next_attempt_at` | The start time of the running (or last failed) compaction, the failure streak and the wait before the next attempt. The reaper uses the start time to leave young runs alone, and a failed chat always keeps both the start time and the next attempt. |
| `3a1b2c3d4e90` | `df_engine_chat_assistants` | `reply_to_id` (FK to itself, UNIQUE), `answer_started_at`, index (`role`, `sent_at`) | A reply had no link to the message it answered, so a redelivered message could not be recognised. The UNIQUE link also settles the race between a late real reply and the reaper. The index serves the reaper's look-up of old user rows. |
| `3a1b2c3d4e91` | `df_engine_chat_sessions` | `is_dead` (BOOLEAN NOT NULL, default 0) | The last compaction retry failed: the chat is finished. Never cleared. |

Rollback SQL (printed with `alembic downgrade 3a1b2c3d4e90:3a1b2c3d4e88 --sql`, never run without confirmation because it drops columns):

```sql
DROP INDEX ix_chat_assistants_role_sent_at ON df_engine_chat_assistants;
ALTER TABLE df_engine_chat_assistants DROP FOREIGN KEY fk_chat_assistants_reply_to_id;
ALTER TABLE df_engine_chat_assistants DROP INDEX uq_chat_assistants_reply_to_id;
ALTER TABLE df_engine_chat_assistants DROP COLUMN answer_started_at;
ALTER TABLE df_engine_chat_assistants DROP COLUMN reply_to_id;
ALTER TABLE df_engine_chat_sessions DROP COLUMN compact_next_attempt_at;
ALTER TABLE df_engine_chat_sessions DROP COLUMN compact_fail_count;
ALTER TABLE df_engine_chat_sessions DROP COLUMN compacting_started_at;
```

## Key terms

| Term | Meaning |
|---|---|
| **Compacting flag** | `is_compacting`. The only thing that blocks sending while a run goes. There is no lease or timer: a dead worker's flag is freed by the reaper. |
| **Heartbeat** | The Redis key `chat:compacting:{session_id}` (30 second lifetime, refreshed every 10 seconds) that a running compaction keeps alive. |
| **Compact reaper** | Celery beat task `df_engine.compact_reaper`, every 30 seconds. Frees `is_compacting` for a chat that is flagged, older than 30 seconds and has no heartbeat key. It does not count as a failed compaction. If Redis cannot be reached it frees nothing. |
| **Wait** | `compact_fail_count` and `compact_next_attempt_at`. After a failed run the chat is not compacted before `compacting_started_at` + N hours, N = the streak (1, 2, 3). Any successful chunk resets both. The wait only stops compaction runs; it never blocks sending, except while the chat is locked. |
| **Locked** | The streak is 3 and the wait after the last failure is still running. Continue and resend answer 422 `chat_assistant_compaction_locked`. When the wait is over the chat takes messages again and the next one retries once. |
| **Dead** | `is_dead = 1`, set when that last retry fails. Continue and resend answer 422 `chat_assistant_dead`, PRE and POST never claim the chat, and only transfer knowledge or a new session are left. Nothing sets it back to 0; `can_send_attachment` is false and `can_transfer_knowledge` true. |
| **Claim (compaction)** | One conditional `UPDATE` on the session (not compacting, wait over); rowcount 1 means this run owns the chat. No row lock is held during the model call. A transfer claim ignores the wait. |
| **Reply link** | `reply_to_id` on the assistant row, the id of the user row it answers. UNIQUE, so a message has at most one reply. NULL on user rows, system rows and old replies. |
| **Answer claim** | `answer_started_at` on the user row, set right before the model call by `UPDATE ... WHERE answer_started_at IS NULL`. Rowcount 1 = first run. Rowcount 0 = an earlier run started it. |
| **Reaper** | Celery beat task `df_engine.chat_reaper`, every 5 minutes. Fails user messages (status 200, no linked reply) that are 10 minutes to 24 hours old, 200 per run. Messages older than the first linked reply in the table are skipped: they were answered before the link existed. |

## Previous flow

```mermaid
flowchart TD
    A([User sends message]) --> B{session.is_compacting?}
    B -- yes --> B1[422 compacting in progress]
    B -- no --> C[Save user row, publish PRE compact]
    C --> D[claim_compacting: is_compacting = True, no expiry]
    D -- already claimed --> H
    D --> E[LLM summary call, no time limit]
    D -. worker killed .-> Z1[Flag stuck True for ever, every send gets 422]
    E -- ok --> F[Save summary]
    E -- fail --> G[Swallow the error, no memory of the failure]
    F --> I[is_compacting = False]
    G --> I
    I --> H[Publish to chat queue]
    H --> J[Consumer calls the model, paid]
    J -. containers killed .-> K[Broker requeues the message]
    K --> J2[Consumer calls the model again, paid twice]
    J --> L[Insert the reply, no link to the user row]
    J2 --> L
    J2 -- 3 failures --> M[".failed queue, mark_chat_failed 502"]
    L --> N[Publish POST compact, same path as PRE]
    N --> D
    O[Message lost any other way] --> P[User bubble hangs for ever, no reaper]
    Q[Queue down after the commit] --> R2[Row saved with status 200, answer 503, bubble hangs]

    classDef bad fill:#fdd,stroke:#c00
    class B1,Z1,J2,P,R2 bad
```

## Latest flow

Green nodes are new, amber nodes changed, red nodes are failure paths. The same diagram is in [CHAT_RELIABILITY.mmd](CHAT_RELIABILITY.mmd).

```mermaid
flowchart TD
    A([User sends or resends a message]) --> G0{"Chat compacting? (is_compacting)"}
    G0 -- yes --> E422[422 compacting in progress, nothing saved]
    G0 -- no --> GD{"Dead? (is_dead)"}
    GD -- yes --> E422d[422 chat dead, nothing saved]
    GD -- no --> G1{"Locked? 3 failed compactions and the wait is still running"}
    G1 -- yes --> E422b[422 compaction locked, nothing saved]
    G1 -- no --> SAVE[Save the user row and commit]
    SAVE --> PUB{Queue publish ok?}
    PUB -- no --> FQ[Mark the row 502, push chat-insertion, answer 503: the user can resend]
    PUB -- yes --> D{"Claim the chat: not compacting and the wait is over?"}

    D -- no, busy or waiting --> H
    D -- yes --> E[PRE, heartbeat while it runs, no limit of its own]
    E -- ok --> F[Save summary, fail count = 0, next attempt = none]
    E -- fail or timeout --> FB["fail count + 1 (max 3), next attempt = start + N hours; the 3rd locks the chat and alerts Slack; a failure at 3 marks it dead"]
    E -- nothing to compact --> I
    F --> I[Release the chat]
    FB --> I
    I --> H[Publish to chat queue]

    H --> R{Reply with reply_to_id = this message exists?}
    R -- yes --> ACK([Ack, skip: no second model call])
    R -- no --> GR{Guardrail active?}
    GR -- prompt blocked --> BLK[Save refusal linked by reply_to_id, push, no model answer]
    GR -- allowed or off --> CL["Claim the message: answer_started_at, UPDATE WHERE NULL"]
    CL -- rowcount 0: started before, no reply --> MF[mark_chat_failed 502: user resends]
    CL -- rowcount 1 --> TPL[Read the live templates: instruction, chat_assistant, enhance_prompt in prompt mode]
    TPL --> J[Call the chat model]
    J -- raises, process alive --> RS[Release the claim, retry after 1s 2s 4s]
    RS --> R
    RS -- 3 retries used --> DL[".failed queue, then mark_chat_failed 502"]
    J -. killed mid-call .-> LOST[Paid once and lost, the redelivery hits rowcount 0]
    LOST -.-> CL
    J -- ok --> L[Insert reply with reply_to_id, UNIQUE]
    L -- duplicate, already answered --> ACK
    L --> PUSH[Push chat-insertion and chat-response]
    MF --> PUSH
    DL --> PUSH
    L --> N[Publish POST compact: no time limit, same wait]
    N --> D

    SIG["SIGTERM: stop taking messages, finish in-flight ones, up to 150s"] -.-> J
    REAP["Chat reaper every 5 min: user row 10 min to 24 h old, status 200, no linked reply"] --> MF2[Insert 502 reply with reply_to_id, then push]
    MF2 -- duplicate, a real reply won --> ACK
    CREAP["Compact reaper every 30s: flagged, older than 30s, no heartbeat key"] --> CFREE[Free is_compacting, no failure counted]

    T([Transfer knowledge]) --> U{"Full or dead, and not compacting?"}
    U -- no --> U1[422 not ready or compacting in progress]
    U -- yes --> U2[Check project, key and cost like continue]
    U2 --> U3[Publish XFER, answer with no data]
    U3 --> U4["Worker: claim, summarise all of the chat, then create the new session"]
    U4 -- ok --> U5[Push new-session with the new uid]
    U4 -- fail --> U6[Push new-session with an error, create nothing]

    classDef new fill:#dfd,stroke:#080
    classDef chg fill:#ffe9b3,stroke:#b80
    classDef bad fill:#fdd,stroke:#c00
    class G1,PUB,FB,E,R,CL,MF,RS,LOST,SIG,REAP,MF2,ACK,TPL,CREAP,CFREE,U2,U3,U4,U5,U6 new
    class G0,D,F,L,U,I chg
    class E422,E422b,E422d,FQ,U1,DL,U6 bad
```

## Previous vs latest, step by step

| Step | Before | Now |
|---|---|---|
| Send while compacting | 422, for ever if the worker died | 422 while `is_compacting`; a dead worker's flag is freed by the compact reaper within about a minute |
| Send while the chat waits out a failed compaction | n/a | Allowed: the answer uses the latest summary plus every later row. Refused (422 `chat_assistant_compaction_locked`) only while the chat is locked: 3 failures in a row and the wait after the last still running |
| Send while the last message has no reply (continue) | Accepted | Accepted; spam is capped by the rate limit (429 `chat_message_rate_limit_exceeded` beyond 10 per 60 seconds) |
| Compaction claim | `SELECT ... FOR UPDATE`, then set the flag | One conditional `UPDATE` (not compacting, wait over), with a heartbeat while the run goes |
| Compaction fails | Logged, tried again by the next run | The failure streak and a wait of 1h, 2h, 3h are stored; the 3rd failure locks the chat and alerts Slack; any successful chunk resets the streak |
| PRE | No time limit | No limit of its own (like POST and transfer); each model call stops at the HTTP caller's 120 second timeout, which counts as a failure |
| Queue down after the save | Row stays 200, bubble hangs, client sees 503 | Row marked 502, push sent, client sees 503, the FE offers resend |
| Redelivered chat message | Sent to the model again | Skipped if replied, failed if started but unanswered, sent if never started |
| Duplicate replies | Nothing prevented them | UNIQUE `reply_to_id` |
| Lost message | Bubble waits for ever | Reaper fails it, FE shows the resend action |
| Deploy or restart | Workers killed after 10 seconds | SIGTERM drain, 150 second grace |
| System prompts | Saved copies, stale after an edit | Read live from the templates (see CHAT_PROMPT_TEMPLATES.md) |
| Message size | Unlimited | 20,000 characters of text, 4,000 characters of `params` as JSON, no blank message |
| Topic rename | Stored as sent | Newlines and repeated spaces collapsed; blank refused (422) |
| List of own sessions | Ordered by creation, no tie-break | Newest activity first (`updated_at`, then `id`), stable across pages |

## Every condition, with what happens and why

Illustrative numbers: a chat model that fits 10,000 input tokens.

| # | Situation | What happens | The user sees |
|---|---|---|---|
| S1 | Short chat, nothing to compact | Guardrail, claim, live templates, model call, reply linked | A normal reply |
| S2 | The history reaches the compaction budget | PRE compacts (a few seconds), then the answer | A few seconds slower, then a reply |
| S3 | A POST compaction is running and the user sends | 422 `compacting in progress`; nothing is saved or charged | The loading bar, then the send works after the `success` or `failed` event |
| S4 | The compaction model is down | Message 1: PRE fails (error, or a call that hits its 120 second timeout), failure 1, a 1 hour wait. Messages in that hour: PRE and POST skipped at once, sending is allowed. After it: one more try (failure 2, 2 hours, and so on); a success resets everything | One message slower, up to the call timeout |
| S5 | The compact worker is killed mid-run | The flag stays set and sends get 422 until the compact reaper sees that the heartbeat key is gone (at most about a minute) and frees it. It is not counted as a failed compaction | A short wait, never a permanent lock |
| S6 | Backing off while the history is already above what the model fits | Sending is allowed; the model may refuse the oversized input | A failed bubble and a resend button; the next compaction attempt shrinks the history |
| S7 | `make dev` during an answer | SIGTERM, the in-flight call finishes (up to 150 seconds) | The reply arrives, no double charge |
| S8 | Hard kill (OOM, power loss) during the model call | The response is lost and paid once. The redelivery gets rowcount 0, so there is no second call, and the message is failed | A failed bubble and a resend button |
| S9 | Hard kill before the model call | `answer_started_at` is still empty, the redelivery answers normally | A late, correct reply |
| S10 | The message vanished (queue purged, volume removed) | After 10 minutes the reaper saves a failed reply and pushes | A failed bubble and a resend button |
| S11 | A real reply arrives just after the reaper's failed one | The second insert hits the UNIQUE index and is dropped | One failed bubble, no duplicate |
| S12 | Transfer knowledge during a compaction | 422 `compacting in progress` | Wait for the compaction to end |
| S13 | A prompt-injection or NSFW prompt | The guardrail refuses, the refusal is saved with the link, no model call, no claim | The refusal text |
| S14 | The chat model errors 3 times | Retries after 1s, 2s, 4s, then the `.failed` queue and a failed reply | A failed bubble and a resend button |
| S15 | Resend of a failed message | A new user row: new id, new claim, new link. The old failed pair stays in the history | A new attempt |
| S16 | Two browser tabs send at once | One compaction runs, the other skips; each message has its own claim and link | Both answered |
| S17 | The queue is down when the user sends | The row is saved, then marked 502 and pushed; the endpoint answers 503 | An error, then a failed bubble with a resend button |
| S18 | The user sends more than 10 messages in 60 seconds (continue) | 429 `chat_message_rate_limit_exceeded`; nothing saved | "You're sending messages too fast" |
| S19 | A blank message, text over 20,000 characters, or `params` over 4,000 characters | 422 from the request validation; nothing saved | A validation error |
| S20 | A blank or whitespace-only topic on rename | 422; a topic with newlines is stored on one line | A validation error, or the cleaned topic |
| S21 | A template is edited while chats exist | The next message of every chat uses the new text | See CHAT_PROMPT_TEMPLATES.md |
| S22 | Compaction fails 3 times in a row | The 3rd failure locks the chat for 3 hours and sends one Slack alert. Continue and resend answer 422 `chat_assistant_compaction_locked`; The chat waits for its retry: it cannot send, `can_transfer_knowledge` is false (it is not full and not dead) | A message that the chat is locked; wait or start a new chat |
| S23 | The wait after the 3rd failure is over | The chat takes messages again; the next message retries the compaction once. A success resets everything. A failure marks the chat **dead** (S27) | The chat works again, or is dead |
| S27 | The last retry fails | `is_dead = 1`, count stays 3. Continue and resend answer 422 `chat_assistant_dead`; PRE and POST no longer touch the chat; `can_transfer_knowledge` is true and `can_send_attachment` is false. A transfer resets the streak but the chat stays dead | A message that the chat is finished: transfer knowledge or start a new chat |
| S24 | Transfer knowledge on a full or dead chat | The endpoint answers with no data and queues a job; the worker summarises the whole chat (chunks if large) and creates the new session with one system row | The loading bar, then the new session opens (`new-session` event) |
| S25 | A transfer cannot finish (a chunk fails, the model is down) | Nothing is created and the chat is released as it was; the failure streak is not touched. `new-session` with an `error` goes to the user's channel | An error message; try again or start a new chat |
| S26 | The user double-clicks transfer | Two jobs are queued; the first claims the chat, the second finds it busy and pushes the error `compacting in progress` | The new session opens, plus one error from the second click (the FE should disable the button) |

## Behaviour that is intended (not a gap)

| Rule | Why |
|---|---|
| An attachment is found by uid only, so a user can use a file that belongs to another user or project. | Sharing files between users is a feature. |
| Resend can be repeated; every call sends a new copy of the failed message. | That is what resend is for. The continue rate limit (S18) is not applied to resend. |
| Transfer knowledge can be repeated; each call creates another new session and may run summary calls. | The old chat is left as it is. Blocking repeats would need a link column and a migration. |
| A transfer that fails does not count as a failed compaction. | The user already has an error message; counting it would lock a chat that is merely full. |
| Archive is a toggle: a second call un-archives. | Intended. |
| `root` can read the session detail of any user; the single-message endpoint is creator-only. | Intended. |
| No project-membership check on the chat endpoints; the API key falls back to the boss's and then the lead's key. | A user is attached to a project through its tasks or song lists, while the chat sits at project level, so membership cannot be decided there. |

## What this cannot fix

- **A paid response that is lost stays lost** (S8, S11). A model-call timeout is also retried and may be charged twice, because the provider may have processed the first call.
- **PRE now waits for the summary**: with no limit of its own, one call can delay an answer by up to 120 seconds and a chunked run by 120 seconds per chunk. The same call timeout is what ends a hung request, and it counts as a failure (the last retry then kills the chat).
- **A worker that dies after committing a transfer's new session** but before acknowledging the job gets the job again and creates a second session.
- **Slack is sent only on the 2 to 3 transition**, so later locked periods of the same chat are silent.
- **Spend across chats** is checked before each send but cost is only recorded after the reply, so several chats of one project sending together can pass the limit by a little. The throttle bounds it; a spend reservation would be a separate design.
- **`params` content is not checked by the guardrail**, only its size. It goes to the model as a system message. Checking it needs the list of keys the FE really sends.
- **The reaper writes its failed text in English**: the user's language is not stored with the message.
- **A real backlog older than 10 minutes** (consumers stopped for a long time) is failed by the reaper; the user resends. Raise `CHAT_REAPER_MIN_AGE_MINUTES` if the chat queue can legitimately wait longer.

## Settings

All in `static/variables/chat_assistant.py`: `COMPACT_MAX_FAILS`, `COMPACT_RETRY_HOURS_PER_FAIL`, `COMPACT_HEARTBEAT_KEY`, `COMPACT_HEARTBEAT_TTL_SECONDS`, `COMPACT_HEARTBEAT_INTERVAL_SECONDS`, `COMPACT_REAPER_GRACE_SECONDS`, `CHAT_REAPER_MIN_AGE_MINUTES`, `CHAT_REAPER_MAX_AGE_HOURS`, `CHAT_REAPER_BATCH`, `CHAT_CONTENT_MAX_CHARS`, `CHAT_PARAMS_MAX_CHARS`. The 150 second grace period is `stop_grace_period` on `engine-worker-chat` and `engine-worker-compact` in `erp_infra/compose.yaml`.

## Code

[compacting.py](../../services/compacting.py) (lock, wait), [compact_bubble.py](../../services/rmq/handlers/compact_bubble.py) (claim, release, heartbeat), [compact_queue.py](../../services/rmq/handlers/compact_queue.py) (PRE limit, Slack alert), [compact_reaper.py](../../services/tasks/compact_reaper.py) (frees dead flags), [transfer_knowledge.py](../../services/rmq/handlers/transfer_knowledge.py) (transfer worker), [slack_message.py](../../services/slack_message.py), [chat_assistant.py](../../services/rmq/handlers/chat_assistant.py) (reply pre-check, answer claim), [chat_failed.py](../../services/rmq/handlers/chat_failed.py), [chat_context.py](../../services/rmq/handlers/chat_context.py) (live templates), [consumer.py](../../services/rmq/consumer.py) (SIGTERM drain), [chat_reaper.py](../../services/tasks/chat_reaper.py), [queries.py](../../services/tasks/queries.py) (`find_unanswered_chats`), [chat_assistants.py](../../apps/controller/chat_assistants.py) (endpoint rules), [chat_continue.py](../../services/chat_continue.py), [chat_transfer.py](../../services/chat_transfer.py), [chat_project_access.py](../../services/chat_project_access.py), [chat_assistants.py](../../schemas/payload/chat_assistants.py) (size caps, topic).

## Database changes

| Table | New columns | Migration |
|---|---|---|
| `df_engine_chat_sessions` | `compacting_started_at`, `compact_fail_count`, `compact_next_attempt_at` | `3a1b2c3d4e89` |
| `df_engine_chat_assistants` | `reply_to_id` (FK, UNIQUE), `answer_started_at`, index (`role`, `sent_at`) | `3a1b2c3d4e90` |
