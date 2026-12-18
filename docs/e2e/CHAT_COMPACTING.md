# Chat Assistant: Compacting and Transfer Knowledge

A chat does not send its whole history to the model. Older messages are folded into a **summary** (a row in `df_engine_bubble_compacts`), and each request sends only the system prompts, the latest summary, the rows written after it, and the new message. This keeps the cost per request from growing with the length of the chat.

Read the diagrams top to bottom. Each one covers a single step.

## Key terms

| Term | Meaning |
|---|---|
| **Budget** | `(context_length - model max_completion_tokens) x SAFETY_MARGIN_PRECENTAGE` of the smallest text-only model, so the input never crowds out the model's own answer. Example: (1000 - 200) x 70% = 560. |
| **Output cap** | `min(context_length - budget, model max_completion_tokens)`, passed as `max_completion_tokens` on every call. Example: min(1000 - 560, 200) = 200. Budget plus cap always fits the context. |
| **Delta** | Successful (status 200) user and assistant rows with `id > latest_row_id`, plus the size of the latest summary. |
| **PRE / POST** | PRE compacts before the answer is written (rows before the new message). POST compacts after the answer is saved. |
| **Token count** | Assistant rows use the real count from the API. User and system rows use their estimate. |
| **Failure streak** | `compact_fail_count`: failed compactions in a row, 3 at most. Any successful chunk resets it to 0. |
| **Wait** | After a failed run `compact_next_attempt_at = compacting_started_at + N hours`, N = the streak (1h, 2h, 3h). Until then no run compacts the chat. |
| **Locked** | The streak is 3 and the wait after the last failure is still running. The chat takes no message; when the wait is over the next message retries once. |
| **Dead** | `is_dead = 1`, for one of two reasons. (1) The last retry (the chat already had 3 failures in a row) failed: for good. (2) The chat is **full**: its last allowed reply was saved (section 2b). Either way the chat takes no message and is never compacted automatically; only transfer knowledge or a new session are left. A successful transfer resets the streak but never `is_dead`. `is_dead` and `is_compacting` are never both true. |
| **Heartbeat** | A running compaction keeps the Redis key `chat:compacting:{session_id}` alive (30 second lifetime, refreshed every 10 seconds). The compact reaper frees `is_compacting` for a chat whose key is gone. |

How the chat keeps working when a compaction fails, a worker dies or the containers restart: see [CHAT_RELIABILITY.md](CHAT_RELIABILITY.md).

Code: [consumer.py](../../services/rmq/consumer.py), [compact_queue.py](../../services/rmq/handlers/compact_queue.py), [compact_bubble.py](../../services/rmq/handlers/compact_bubble.py), [chunk_compact.py](../../services/rmq/handlers/chunk_compact.py), [transfer_knowledge.py](../../services/rmq/handlers/transfer_knowledge.py), [chat_context.py](../../services/rmq/handlers/chat_context.py), [compacting.py](../../services/compacting.py), [compact_reaper.py](../../services/tasks/compact_reaper.py), [chat_continue.py](../../services/chat_continue.py), [chat_transfer.py](../../services/chat_transfer.py).

---

## 1. Overview

Two queues, each with its own consumer (its own container):

| Queue | Consumer (container) | Handles | Prefetch (messages at once) |
|---|---|---|---|
| `chat_compact_queue` | `compact` (`engine-worker-compact`) | PRE and POST compaction, transfer knowledge | 3 |
| `chat_assistant_queue` | `chat` (`engine-worker-chat`) | prompt guardrail, chat answer, resend | 5 |

Each queue also has a `.failed` queue where a message is parked after 3 retries. The numbers are `CHAT_CONSUMER_PREFETCH` and `COMPACT_CONSUMER_PREFETCH` in `static/variables/chat_assistant.py`.

```mermaid
flowchart LR
    User([User sends a message]) --> API[Continue or resend endpoint]
    API -->|PRE message| CQ[(chat_compact_queue)]
    CQ --> Compact[Compact consumer: PRE compaction]
    Compact -->|hands the message over| AQ[(chat_assistant_queue)]
    AQ --> Chat[Chat consumer: guardrail and answer]
    Chat -->|POST message, after the reply is saved| CQ
    CQ --> Compact2[Compact consumer: POST compaction]
    Compact2 --> Done([Done])
```

Every message goes through the compact queue first, even when nothing needs compacting. The compact consumer then passes it on to the chat queue.

Run a consumer with `python -m services.rmq.consumer chat` or `python -m services.rmq.consumer compact`.

---

## 2. Continue chat endpoint (HTTP request)

The endpoint validates, saves the user's message and publishes. It does no compacting itself.

```mermaid
flowchart TD
    A([POST continue chat]) --> B{Owner of the chat?}
    B -- No --> E1[403 not owner]
    B -- Yes --> C{Archived?}
    C -- Yes --> E2[Error: archived]
    C -- No --> D{"Compaction running? (is_compacting)"}
    D -- Yes --> E3[422: compacting in progress]
    D -- No --> D1{"Dead? (is_dead)"}
    D1 -- No --> D2{"Locked? 3 failed compactions and the wait after the last one is still running"}
    D2 -- Yes --> E3b[422: compaction locked]
    D1 -- Yes --> E3c[422: chat dead]
    D2 -- No --> F[Check message limit, project, API key, cost limit, attachments]
    F -- Any check fails --> E4[Error with its own message]
    F -- All pass --> G[Save system rows and the user row]
    G --> H[Commit]
    H --> I[Push chat-insertion to the FE]
    I --> J[Publish a PRE message to chat_compact_queue]
    J -- Queue down --> E6[Mark the row 502, push chat-insertion, answer 503]
    J -- Published --> K([Return the user chat uid])
```

While a chat is being compacted, a new message is refused with **422 `chat_assistant_compacting_in_progress`** and nothing is saved or charged. Only the flag counts: `is_compacting`. There is no lease or timer in the request. A worker that died mid-run leaves the flag set, and the **compact reaper** (section 5) frees it within about a minute. A chat that is only waiting out a failed compaction is **not** compacting, so sending is allowed; the answer then uses the latest summary plus every row after it.

A chat is **dead** (`is_dead`) when the last retry of its compaction failed (section 4), or when it is full (section 2b). A new message is refused with **422 `chat_assistant_dead`** (failed compaction, told apart by `compact_fail_count >= 3`) or **422 `chat_assistant_limit_reached`** (full), whatever the wait says, nothing is saved, and the user can only use transfer knowledge (section 7) or start a new chat. The check order is: compacting, dead, locked.

A chat is **locked** when its compaction failed 3 times in a row and the wait after the last failure is still running (`compact_fail_count >= 3` and `compact_next_attempt_at` in the future). A new message is then refused with **422 `chat_assistant_compaction_locked`**, nothing is saved, and the user can only use transfer knowledge (section 7) or start a new chat. When the wait is over the chat takes messages again and the next message retries the compaction (section 4). The session responses carry `is_dead` (no longer `is_locked`) and the actions that follow it: a dead chat has `can_transfer_knowledge` true and `can_send_attachment` false; a chat that is only locked has neither change (it can neither send nor transfer until its retry).

Continue is rate limited to 10 messages per 60 seconds per user and IP (429 `chat_message_rate_limit_exceeded`). Resend is not limited this way, because repeating it is intended.

If the queue is down after the row was saved, the row is marked 502 at once and `chat-insertion` is pushed, so the FE offers resend instead of leaving a bubble that never gets a reply; the request still answers 503.

### 2b. The turn limit

`max_chat_messages` counts bubbles, two per **turn** (one user message and its reply), so a chat holds `max_turns = ceil(max_chat_messages / 2)` turns: max 10 is 5 turns, max 5 is 3 turns (6 bubbles). Only rows with status 200 count; a failed message and its failed reply leave the count together, so the user can resend. The rules live in [chat_limits.py](../../services/chat_limits.py).

- **New message:** refused with 422 `chat_assistant_limit_reached` once the chat holds `max_turns` successful user messages. The session row is locked (`SELECT ... FOR UPDATE`) while the message is saved, so two messages sent at once cannot both take the last slot. A chat that is full but was never marked dead is marked dead when it refuses.
- **Last reply:** when the reply that makes the chat hold `max_turns` successful replies is saved, the consumer marks the chat dead (`mark_session_dead`: only while no compaction holds it), tells the FE (`max-conversation-reached`) and queues **no POST compaction**. From here only transfer knowledge compacts the chat. If an earlier POST still holds the chat, the run marks it dead right after it lets go.
- **Admin changes the limit:** saving a different `max_chat_messages` syncs every chat right away (`ChatSessionRepository.sync_dead_sessions`). Raised: a chat that was dead only because it was full (its compaction retries are not used up) is alive again once it has room. Lowered: a chat that now holds more turns than allowed becomes dead. A compacting chat is skipped.

The resend endpoint follows the same three guards (compacting, dead, locked) and the same payload. The endpoint itself lives in `ContinueChatService` (`services/chat_continue.py`); the project, API key and cost-limit checks are shared with transfer knowledge (`ProjectChatAccess`, `services/chat_project_access.py`).

---

## 3. Workers: what happens to one message

```mermaid
flowchart TD
    subgraph CompactConsumer[Compact consumer, prefetch 3]
        A([PRE message from chat_compact_queue]) --> B[PRE compact up to the row before the new message]
        B --> C[Publish the message to chat_assistant_queue]
    end
    subgraph ChatConsumer[Chat consumer, prefetch 5]
        C --> C1{Reply for this message already saved?}
        C1 -- Yes --> X0([Ack and skip: no second model call])
        C1 -- No --> D{Guardrails active?}
        D -- Yes --> E[Run prompt guardrail]
        E --> F{Prompt allowed?}
        F -- No --> X1([Stop: refusal saved, no POST compaction])
        F -- Yes --> G
        D -- No --> G[Build the chat input]
        G --> G1[Claim the message: answer_started_at]
        G1 -- already claimed, no reply --> X3([Failed reply saved: the worker died mid-call])
        G1 -- first run --> H[Call the chat model]
        H --> I{Answer succeeded?}
        I -- No --> X2([Failed reply saved, no POST compaction])
        I -- Yes --> J[Save the reply with reply_to_id, update the session cost]
        J --> K[Publish a POST message to chat_compact_queue]
    end
    subgraph CompactConsumer2[Compact consumer again]
        K --> L[POST compact up to the new reply]
        L --> M([End])
    end
```

- A failed compaction never stops the chat from being answered (see section 5): the PRE step logs the failure and still hands the message over. PRE has no time limit of its own: it waits for the summary (each model call stops at the HTTP caller's 120 second timeout, so a long chunked run can delay the answer by minutes).
- Every reply is saved with `reply_to_id` = the user message it answers. The column is UNIQUE, so a message is answered at most once, and a redelivered message is skipped before any model call. Details: [CHAT_RELIABILITY.md](CHAT_RELIABILITY.md).
- The POST message carries only what a compaction needs (session, api key, language, row ids), not the chat messages.
- If the POST message cannot be published, it is logged and skipped. The reply is already saved, and retrying the chat message would answer it twice. The next PRE or POST run catches up.
- A message that fails all 3 retries, on either queue, is parked in that queue's `.failed` queue and the user is told the same way as for a failed answer (`mark_chat_failed`, `handlers/chat_failed.py`): a failed assistant row is saved, the user's row gets status 502, and two pushes go out (`chat-insertion` for the user's row, `chat-response` with `failed`). The FE then shows the resend action, because `can_resend` is true for a user row that is not 200. A POST compaction that gives up only stays in `.failed`, since no user is waiting.

---

## 4. Deciding whether to compact

Both PRE and POST run this check first, inside the compact consumer.

```mermaid
flowchart TD
    A([compact_if_needed]) --> A1["Claim the chat: one conditional UPDATE (not compacting, and its wait is over)"]
    A1 --> A2{Claimed?}
    A2 -- No --> X
    A2 -- Yes --> B[Load the latest summary]
    B --> C[Load successful user and assistant rows after it, up to the given row id]
    C --> D{Any rows?}
    D -- No --> X([Skip])
    D -- Yes --> E[Load the smallest-context model and compute the budget]
    E --> F{"summary tokens + row tokens >= budget?"}
    F -- No --> X
    F -- Yes --> G[Split the rows into chunks]
    G --> H{More than one chunk?}
    H -- No --> I[Single compaction]
    H -- Yes --> J[Chunked compaction]
    I --> R["Release the chat: a failure adds to the streak and sets the wait; the 3rd locks the chat"]
    J --> R
```

**Only one run per chat.** The compact consumer works on 3 messages at once, so two messages for the same chat can arrive together (for example a POST and the next message's PRE). The claim is one conditional `UPDATE` (rowcount 1 means this run got the chat), so of two runs only one gets it. The other skips and does no work. No row lock is held during the model call. The claim only succeeds when `is_compacting` is false and `compact_next_attempt_at` is empty or past, which is also what makes the retry happen once a wait is over. It returns the start time it wrote, and the run keeps that value in memory. The claim comes before the planning, so a run never plans from a summary that another run is about to replace.

A skipped run loses nothing: the chat call sends the latest summary plus every row after it, and the next PRE or POST run folds those rows in. A PRE run that skips still hands the message over to the chat queue. The chat is released in a `finally`, so a failed run never leaves it locked.

**Failures, the wait and the lock.** Any failure of a run (a provider error, a failed chunk, an exception, or a model call that hits the HTTP caller's 120 second timeout) adds 1 to `compact_fail_count` (3 at most) and sets `compact_next_attempt_at` to the **start of the run** plus that many hours: 1h after the first failure, 2h after the second, 3h after the third. Until then every PRE and POST run skips at the claim, so a provider that is down costs one slow turn, not one per message. Any chunk that succeeds sets the count back to 0 and clears the wait, in the same commit as its summary, so a failure after a success counts as 1.

The 3rd failure in a row **locks** the chat for its 3 hour wait and sends one Slack alert (only the failure that takes the count from 2 to 3). When the wait is over the next message retries: a success resets everything, a failure keeps the count at 3 and starts a new 3 hour wait. A run that finds nothing to compact leaves the streak alone. A failure of a chat that already had 3 failures in a row (the retry after its wait) marks it **dead**: `is_dead = 1`, the count stays 3 and nothing sets the flag back to 0. A dead chat is never claimed by PRE or POST again.

The row keeps its columns consistent: when `compact_fail_count > 0`, both `compacting_started_at` (the start of the last failed run) and `compact_next_attempt_at` are filled; with a count of 0 and no run going both are empty. `release_compacting` clears the start time only when the count is 0.

**One chunk or several.** A chunk closes as soon as its carried summary plus its rows reach the budget, and the row that crosses the budget stays in that chunk. Normally the latest row is the one that crosses it, so there is a single chunk and a single call. Several chunks only happen when the chat lagged behind: more than one batch is waiting because an earlier compaction failed.

**How a lagged chat is split.**
1. The first chunk carries the existing summary. Every later chunk carries the summary just written, which is at most the output cap.
2. After a chunk closes, look at the rows still waiting. If they add up to less than the budget on their own, they all go into the last chunk.
3. Otherwise the next chunk starts, carrying the new summary.

Illustrative numbers (a budget of 700 and a carried summary of 300 tokens, not a real model), no summary yet, rows 1-12 of the sample chat all waiting:

| Chunk | Rows | Tokens | Why it closes |
|---|---|---|---|
| 1 | 1-5 | 10 + 122 + 132 + 278 + 200 = 742 | reached 700 |
| 2 | 6-7 | 300 (carried summary) + 280 + 192 = 772 | reached 700 |
| 3 | 8-12 | 300 (carried summary) + 230 + 300 + 30 + 20 + 20 = 900 | the 600 tokens left (rows 8-12) are under 700, so they are the last chunk |

A chat that keeps up with its compaction has a single chunk, for example rows 1-5 (742 tokens) with no summary yet.

---

## 5. Compaction run (single or chunked)

```mermaid
flowchart TD
    A([Start run, chat already claimed]) --> C[Push compacting-session: on-progress, progress 0]
    C --> D[Take the next chunk]
    D --> E[Build the call: compact instruction, previous summary, chunk transcript]
    E --> F[Call the smallest-context model with the output cap]
    F --> G{Call succeeded?}
    G -- No --> R[Rollback the open chunk]
    G -- Yes --> H[Insert a bubble_compacts row]
    H --> I[Add the cost to the session total, set latest_counted_row]
    I --> J[Commit]
    J --> K{More chunks?}
    K -- Yes --> L[Push compacting-session: on-progress, progress done/total]
    L --> M[The new summary becomes the previous summary]
    M --> D
    K -- No --> T[Push compacting-session: success, progress 100]
    R --> U[Push compacting-session: failed, progress 100]
    T --> V([End])
    U --> V
```

- Every chunk is committed on its own. If chunk 3 of 4 fails, chunks 1 and 2 stay saved and the next PRE or POST run continues from the newest `latest_row_id`.
- `is_compacting` and `compacting_started_at` are set by the claim step before the run and released in a `finally` after it, even when the run crashes. While the run goes, a heartbeat keeps the Redis key `chat:compacting:{session_id}` alive. A worker that is killed hard (for example by the OOM killer) skips the `finally`, but its heartbeat stops: the **compact reaper** (Celery beat, every 30 seconds) frees `is_compacting` for a chat that is flagged, older than 30 seconds and has no heartbeat key, using `SELECT ... FOR UPDATE` so it cannot race a claim or a release. A chat freed this way is not counted as a failed compaction. If Redis cannot be reached the reaper frees nothing and tries again at its next run. The heartbeat only wraps a run that has work to do; a message with nothing to compact never touches Redis.
- The progress bar always opens at 0 and closes at 100, whether the run succeeded or failed. `status` carries the result.
- A failed run is not retried at once. It sets the wait (see section 4) and the next PRE or POST run after `compact_next_attempt_at` tries again; one chunk is one call, several chunks loop in order. PRE, POST and transfer have no time limit of their own: each model call stops at the HTTP caller's timeout (120 seconds), and a call that does counts as a failed run like any other failure.

### Pusher event

Channel `chat-sessions-{session_uid}`, event `compacting-session`, data `{ "status": "on-progress" | "success" | "failed", "progress": 0-100 }`.

- `on-progress`: the run started or a chunk finished, progress is 0 to 99. The FE shows the loading bar and keeps the chat input locked.
- `success` or `failed`: the run ended, progress is always 100. The FE closes the bar and unlocks the chat.

| Run | Events sent |
|---|---|
| Single compaction | 0, then 100 |
| Two chunks | 0, 50, 100 |
| Three chunks | 0, 33, 66, 100 |
| Four chunks, the last one fails | 0, 25, 50, 75, then `failed` with 100 |
| Failure on any chunk | 0, (progress so far), then `failed` with 100 |

The FE shows the bar between the first event and the 100 event. The server enforces the same rule with the `is_compacting` guard in section 2. A `failed` event ends the run and opens the chat again; the failure is only a notice.

---

## 6. What the chat model receives

```mermaid
flowchart TD
    A[Live system messages: the instruction, the active chat_assistant templates, and in prompt mode the active enhance_prompt templates] --> Z
    P[Params message from the session] --> Z
    I[What a transferred chat inherited: its system rows that start with the summary prefix] --> Z
    B[Latest summary, if one exists] --> Z
    C[Successful user and assistant rows after the summary, older than the new message] --> Z
    D[The new user message, plus the generate-prompt instruction when asked] --> Z
    Z[Messages sent to the model]
    Z --> L[Output limit: max_completion_tokens plus a do-not-cut-your-answer instruction]
```

The system messages are read from the templates on every message; the system rows saved in the chat are never loaded. Details, previous vs latest flow and every condition: [CHAT_PROMPT_TEMPLATES.md](CHAT_PROMPT_TEMPLATES.md).

Rows already folded into the summary (`id <= latest_row_id`) are never sent again. A chat created by transfer knowledge has one system row that starts with `PREVIOUS_SUMMARY_PREFIX`; that row is sent on every request, right after the params and before the chat's own summary. The other system rows of a chat are only a record and are never sent.

---

## 7. Transfer knowledge

A chat that cannot go on can be carried into a new session: only a **dead** chat (`is_dead`, section 2; a full chat is marked dead when its last reply is saved) that is not being compacted. A chat that is only locked, waiting for its retry, cannot be transferred. The transfer never changes `is_dead`, and it does not set `is_compacting` (a dead chat is never claimed); a Redis key `chat:transfer:{session_id}` (NX, with a TTL) stops a second transfer of the same chat. The endpoint returns no data; everything runs on the compact queue and the result is pushed.

Why it summarises here: compaction runs on the token budget, not on the message count. A chat can reach `max_chat_messages` without ever having a summary (short messages, or the admin lowered the limit), and a summary only covers the rows up to its `latest_row_id`, so the rows written after it would be lost.

```mermaid
flowchart TD
    A([POST transfer knowledge]) --> B{Owner of the chat?}
    B -- No --> E0[403 not owner]
    B -- Yes --> C{chat_assistant_settings configured?}
    C -- No --> E1[422: settings not configured]
    C -- Yes --> D{"Dead? (full or out of compaction retries)"}
    D -- No --> E2[422: transfer not ready]
    D -- Yes --> F{Compaction running?}
    F -- Yes --> E3[422: compacting in progress]
    F -- No --> K{"Project, API key and cost limit like continue?"}
    K -- No --> E4[The same 422 as continue]
    K -- Yes --> Q[Publish one XFER message to chat_compact_queue]
    Q -- Queue down --> E5[503]
    Q -- Published --> R([Return no data])
    Q --> W0{"Worker: take the chat's transfer lock (Redis)"}
    W0 -- Already held --> N1[Push error: compacting in progress]
    W0 -- Free --> W["Latest summary + every row after it, no token-budget check: one call, or chunks when too large"]
    W -- A chunk failed --> N2[Push error: transfer failed, create nothing]
    W -- All succeeded --> S["Create the new session and its one system row, in one transaction"]
    S --> T[Push new-session with the new uid]
```

- The worker, not the endpoint, takes the transfer lock (a Redis key, not `is_compacting`: a dead chat is never marked compacting). A double click queues two jobs; the second finds the lock taken and pushes an error, so the FE should disable the button after the first click.
- The summary covers the whole chat. The chat's latest summary plus every row after it are compacted whatever the token budget (`plan_compact(..., force=True)`): one call when it fits the model, chunks when it does not. If the latest summary already covers every row, it is used as it is, with no model call. The new session is created only when every chunk succeeded.
- The compacted bubbles are written on the chat being transferred (the old one), like any compaction, so its latest summary is current. Chunks that succeeded reset its failure streak (`compact_fail_count`, `compact_next_attempt_at`), but never `is_dead`. A failed transfer does **not** add to the streak and sends no Slack alert: the chat is released as it was.
- The new session has the same project, menu, topic and params and is owned by the user. It gets exactly one `df_engine_chat_assistants` row: `role = system`, content = `PREVIOUS_SUMMARY_PREFIX` + the newest summary. No bubble-compact row is written for it, and the old system rows and templates are not copied: a chat reads the live templates when it answers, and the context builder sends its system summary row (section 6).
- The request checks the project like continue does: project class, ongoing, lead and PIC, API key (the key continue would use) and the cost limit, with the same 422s. The summary calls are paid by that key and charged to the chat being transferred.
- The old chat is left as it is: readable, and still dead if it was dead. Transfer can be repeated, and each success creates another new session. A transfer of a chat that was itself created by a transfer uses only that chat's own summaries and rows.

### Pusher events

| Event | Channel | Data | When |
|---|---|---|---|
| `compacting-session` | `chat-sessions-{old session uid}` | `{ "status": "on-progress" \| "success" \| "failed", "progress": 0-100 }` | the same progress events as any compaction (section 5) |
| `new-session` | `chat-sessions-{old session uid}` | `{ "uid": "<new session uid>" }` | success: the FE opens the new session |
| `new-session` | `chat-assistant-{user_id}` | `{ "error": "<text in the user's language>" }` | any failure: nothing was created |

The FE listens on both channels: the chat's own for progress and success, the user's for errors.

Code: `TransferKnowledgeService` in [chat_transfer.py](../../services/chat_transfer.py) (the request), `compact_transfer` in [transfer_knowledge.py](../../services/rmq/handlers/transfer_knowledge.py) (the worker), `plan_compact(..., force=True)` in [compact_bubble.py](../../services/rmq/handlers/compact_bubble.py).

---

## Database changes

| Table | New columns |
|---|---|
| `df_engine_chat_sessions` | `total_cost`, `latest_counted_row`, `is_compacting`, `compacting_started_at`, `compact_fail_count`, `compact_next_attempt_at` |
| `df_engine_chat_assistants` | `duration_ms`, `reply_to_id` (UNIQUE), `answer_started_at`, index (`role`, `sent_at`) |
| `df_engine_bubble_compacts` | `content`, `type` (PRE, POST or XFER), `triggered_by`, `duration_ms` |

Migrations: `3a1b2c3d4e82`, `3a1b2c3d4e83`, `3a1b2c3d4e84`, then `3a1b2c3d4e89` (sessions: the compaction flag, start time and failure columns) and `3a1b2c3d4e90` (chat assistants: reply link, answer claim, index), one per table.
