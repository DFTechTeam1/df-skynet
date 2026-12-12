# Chat Assistant: Reliability (compaction failures, crashes, restarts, endpoint rules)

What keeps the chat usable when a compaction fails, a worker dies, the containers restart in the middle of an answer, or the queue is down, and which rules the chat endpoints enforce. Read together with [CHAT_COMPACTING.md](CHAT_COMPACTING.md) (how compaction works) and [CHAT_PROMPT_TEMPLATES.md](CHAT_PROMPT_TEMPLATES.md) (how the chat follows the latest prompt templates).

## Why this change was needed

| Before | Now |
|---|---|
| `is_compacting` was a bare flag. If the worker died mid-compaction (OOM, deploy, kill) the flag stayed set and every send and transfer answered 422 for ever. | The flag is a **lease** (`compacting_started_at`). It holds the chat for at most 10 minutes; after that the next run takes over and sends work again. |
| A failing compaction (provider down, bad key) was tried again on every message, and PRE made the user wait for it each time. | Backoff after a failure (60s, 120s, 240s ... 15 min) and a 20 second limit on PRE. |
| A message redelivered after a restart was sent to the model again and paid twice. | `reply_to_id` (UNIQUE) and `answer_started_at` stop a second call for a message that was answered or already started. |
| A message lost in the queue left a bubble waiting for ever. | The chat reaper fails it after 10 minutes and tells the FE. |
| `make dev` or a redeploy killed workers after 10 seconds, in the middle of a paid call. | SIGTERM drains the in-flight messages (up to 150 seconds, `stop_grace_period`). |
| The queue being down after the row was saved left a row with status 200 that never got a reply, and the client got a 503. | The saved row is failed (502) at once and the FE shows the resend action. |
| Two quick sends could both pass the message limit and run at the same time. | Continue refuses a send while the last message of the chat still has no reply. |
| Message text and `params` had no size limit, and a blank message was accepted. | Text is capped at 20,000 characters, `params` at 4,000 characters as JSON, and a blank message is refused. |

## Why the two migrations exist

Both are additive, one per table, and are already applied on the development database.

| Migration | Table | Columns | Why |
|---|---|---|---|
| `3a1b2c3d4e89` | `df_engine_chat_sessions` | `compacting_started_at`, `compact_fail_count`, `compact_next_attempt_at` | The **dangling compaction flag**: without a start time nobody can tell a running compaction from one whose worker died. These columns make the flag a lease and store the failure streak for the backoff. |
| `3a1b2c3d4e90` | `df_engine_chat_assistants` | `reply_to_id` (FK to itself, UNIQUE), `answer_started_at`, index (`role`, `sent_at`) | A reply had no link to the message it answered, so a redelivered message could not be recognised. The UNIQUE link also settles the race between a late real reply and the reaper. The index serves the reaper's look-up of old user rows. |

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
| **Lease** | `is_compacting` plus `compacting_started_at`. It holds the chat only while fresh (`COMPACT_LEASE_SECONDS` = 600). A flag with no start time counts as stale. |
| **Backoff** | `compact_fail_count` and `compact_next_attempt_at`. After the n-th failure in a row the chat is not compacted for `min(30s x 2^n, 900s)`. A success resets both. Backoff only stops compaction runs; it never blocks sending. |
| **Claim (compaction)** | One conditional `UPDATE` on the session; rowcount 1 means this run owns the chat. No row lock is held during the model call. |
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
    A([User sends or resends a message]) --> G0{"Chat compacting? fresh lease only"}
    G0 -- yes --> E422[422 compacting in progress, nothing saved]
    G0 -- no --> G1{"Continue only: last message of the chat still waiting for its reply?"}
    G1 -- yes --> E422b[422 message in progress, nothing saved]
    G1 -- no --> SAVE[Save the user row and commit]
    SAVE --> PUB{Queue publish ok?}
    PUB -- no --> FQ[Mark the row 502, push chat-insertion, answer 503: the user can resend]
    PUB -- yes --> D{"Claim the chat: free or lease expired, and not backing off?"}

    D -- no, busy or backing off --> H
    D -- yes --> E[PRE under a 20s limit]
    E -- ok --> F[Save summary, fail count = 0, next attempt = none]
    E -- fail or timeout --> FB["fail count + 1, next attempt = now + min(30s x 2^n, 15 min)"]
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
    L --> N[Publish POST compact: no time limit, same backoff]
    N --> D

    SIG["SIGTERM: stop taking messages, finish in-flight ones, up to 150s"] -.-> J
    REAP["Chat reaper every 5 min: user row 10 min to 24 h old, status 200, no linked reply"] --> MF2[Insert 502 reply with reply_to_id, then push]
    MF2 -- duplicate, a real reply won --> ACK

    T([Transfer knowledge]) --> U{Compaction holding the chat? fresh lease only}
    U -- yes --> U1[422 compacting in progress]
    U -- no --> U2[Continue with the other guards]

    classDef new fill:#dfd,stroke:#080
    classDef chg fill:#ffe9b3,stroke:#b80
    classDef bad fill:#fdd,stroke:#c00
    class G1,PUB,FB,E,R,CL,MF,RS,LOST,SIG,REAP,MF2,ACK,TPL new
    class G0,D,F,L,U,I chg
    class E422,E422b,FQ,U1,DL bad
```

## Previous vs latest, step by step

| Step | Before | Now |
|---|---|---|
| Send while compacting | 422, for ever if the worker died | 422 while the lease is fresh; allowed once the compaction ended or its lease ran out |
| Send while the chat waits out a failed compaction | n/a | Allowed: the answer uses the latest summary plus every later row |
| Send while the last message has no reply (continue) | Accepted | 422 `chat_assistant_message_in_progress` |
| Compaction claim | `SELECT ... FOR UPDATE`, then set the flag | One conditional `UPDATE`, lease and backoff in the same statement |
| Compaction fails | Logged, tried again by the next run | Backoff, and the failure streak is stored |
| PRE | No time limit | 20 seconds, then the answer goes ahead |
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
| S4 | The compaction model is down | Message 1: PRE hits its 20 seconds, 60 second backoff. Messages in that minute: PRE skipped at once, sending is allowed. After it: one more try; a success resets everything | One message about 20 seconds slower |
| S5 | The compact worker is killed mid-run | The flag stays set; sends get 422 until the lease runs out (10 minutes), then the next run takes the chat over | A short wait, never a permanent lock |
| S6 | Backing off while the history is already above what the model fits | Sending is allowed; the model may refuse the oversized input | A failed bubble and a resend button; the next compaction attempt shrinks the history |
| S7 | `make dev` during an answer | SIGTERM, the in-flight call finishes (up to 150 seconds) | The reply arrives, no double charge |
| S8 | Hard kill (OOM, power loss) during the model call | The response is lost and paid once. The redelivery gets rowcount 0, so there is no second call, and the message is failed | A failed bubble and a resend button |
| S9 | Hard kill before the model call | `answer_started_at` is still empty, the redelivery answers normally | A late, correct reply |
| S10 | The message vanished (queue purged, volume removed) | After 10 minutes the reaper saves a failed reply and pushes | A failed bubble and a resend button |
| S11 | A real reply arrives just after the reaper's failed one | The second insert hits the UNIQUE index and is dropped | One failed bubble, no duplicate |
| S12 | Transfer knowledge during a compaction | 422 while the lease is fresh | Wait, or it works once the lease ran out |
| S13 | A prompt-injection or NSFW prompt | The guardrail refuses, the refusal is saved with the link, no model call, no claim | The refusal text |
| S14 | The chat model errors 3 times | Retries after 1s, 2s, 4s, then the `.failed` queue and a failed reply | A failed bubble and a resend button |
| S15 | Resend of a failed message | A new user row: new id, new claim, new link. The old failed pair stays in the history | A new attempt |
| S16 | Two browser tabs send at once | One compaction runs, the other skips; each message has its own claim and link | Both answered, or the second gets S18 |
| S17 | The queue is down when the user sends | The row is saved, then marked 502 and pushed; the endpoint answers 503 | An error, then a failed bubble with a resend button |
| S18 | The user sends while the previous message has no reply (continue) | 422 `chat_assistant_message_in_progress`; nothing saved. The reaper fails a really lost message after 10 minutes | "Please wait for the reply" |
| S19 | A blank message, text over 20,000 characters, or `params` over 4,000 characters | 422 from the request validation; nothing saved | A validation error |
| S20 | A blank or whitespace-only topic on rename | 422; a topic with newlines is stored on one line | A validation error, or the cleaned topic |
| S21 | A template is edited while chats exist | The next message of every chat uses the new text | See CHAT_PROMPT_TEMPLATES.md |

## Behaviour that is intended (not a gap)

| Rule | Why |
|---|---|
| An attachment is found by uid only, so a user can use a file that belongs to another user or project. | Sharing files between users is a feature. |
| Resend can be repeated; every call sends a new copy of the failed message. | That is what resend is for. The one-message-at-a-time rule (S18) is not applied to resend. |
| Transfer knowledge can be repeated; each call creates another new session with the same summary. | It makes no model call, so it costs nothing. Blocking it would need a link column and a migration. |
| Archive is a toggle: a second call un-archives. | Intended. |
| `root` can read the session detail of any user; the single-message endpoint is creator-only. | Intended. |
| No project-membership check on the chat endpoints; the API key falls back to the boss's and then the lead's key. | A user is attached to a project through its tasks or song lists, while the chat sits at project level, so membership cannot be decided there. |

## What this cannot fix

- **A paid response that is lost stays lost** (S8, S11). A model-call timeout is also retried and may be charged twice, because the provider may have processed the first call.
- **Two sends at the same instant** can still both pass the one-message-at-a-time check, because both read the chat before either saves. It closes the usual case (a second send after the first was saved), not a true race.
- **Spend across chats** is checked before each send but cost is only recorded after the reply, so several chats of one project sending together can pass the limit by a little. The throttle bounds it; a spend reservation would be a separate design.
- **`params` content is not checked by the guardrail**, only its size. It goes to the model as a system message. Checking it needs the list of keys the FE really sends.
- **The reaper writes its failed text in English**: the user's language is not stored with the message.
- **A real backlog older than 10 minutes** (consumers stopped for a long time) is failed by the reaper; the user resends. Raise `CHAT_REAPER_MIN_AGE_MINUTES` if the chat queue can legitimately wait longer.

## Settings

All in `static/variables/chat_assistant.py`: `COMPACT_LEASE_SECONDS`, `COMPACT_BACKOFF_BASE_SECONDS`, `COMPACT_BACKOFF_MAX_SECONDS`, `COMPACT_PRE_TIMEOUT_SECONDS`, `CHAT_REAPER_MIN_AGE_MINUTES`, `CHAT_REAPER_MAX_AGE_HOURS`, `CHAT_REAPER_BATCH`, `CHAT_CONTENT_MAX_CHARS`, `CHAT_PARAMS_MAX_CHARS`. The 150 second grace period is `stop_grace_period` on `engine-worker-chat` and `engine-worker-compact` in `erp_infra/compose.yaml`.

## Code

[compacting.py](../../services/compacting.py) (lease, backoff), [compact_bubble.py](../../services/rmq/handlers/compact_bubble.py) (claim, release), [compact_queue.py](../../services/rmq/handlers/compact_queue.py) (PRE limit), [chat_assistant.py](../../services/rmq/handlers/chat_assistant.py) (reply pre-check, answer claim), [chat_failed.py](../../services/rmq/handlers/chat_failed.py), [chat_context.py](../../services/rmq/handlers/chat_context.py) (live templates), [consumer.py](../../services/rmq/consumer.py) (SIGTERM drain), [chat_reaper.py](../../services/tasks/chat_reaper.py), [queries.py](../../services/tasks/queries.py) (`find_unanswered_chats`), [chat_assistants.py](../../apps/controller/chat_assistants.py) (endpoint rules), [chat_assistants.py](../../schemas/payload/chat_assistants.py) (size caps, topic).

## Database changes

| Table | New columns | Migration |
|---|---|---|
| `df_engine_chat_sessions` | `compacting_started_at`, `compact_fail_count`, `compact_next_attempt_at` | `3a1b2c3d4e89` |
| `df_engine_chat_assistants` | `reply_to_id` (FK, UNIQUE), `answer_started_at`, index (`role`, `sent_at`) | `3a1b2c3d4e90` |
