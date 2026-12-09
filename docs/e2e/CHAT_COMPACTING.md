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

Code: [consumer.py](../../services/rmq/consumer.py), [compact_bubble.py](../../services/rmq/handlers/compact_bubble.py), [chunk_compact.py](../../services/rmq/handlers/chunk_compact.py), [chat_context.py](../../services/rmq/handlers/chat_context.py), [compacting.py](../../services/compacting.py).

---

## 1. Overview

Two queues, each with its own consumer (its own container):

| Queue | Consumer (container) | Handles | Prefetch (messages at once) |
|---|---|---|---|
| `chat_compact_queue` | `compact` (`engine-worker-compact`) | PRE and POST compaction | 3 |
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
    C -- No --> D{is_compacting?}
    D -- Yes --> E3[Error: compacting in progress]
    D -- No --> F[Check message limit, project, API key, cost limit, attachments]
    F -- Any check fails --> E4[Error with its own message]
    F -- All pass --> G[Save system rows and the user row]
    G --> H[Commit]
    H --> I[Push chat-insertion to the FE]
    I --> J[Publish a PRE message to chat_compact_queue]
    J --> K([Return the user chat uid])
```

The resend endpoint follows the same guard and the same payload.

---

## 3. Workers: what happens to one message

```mermaid
flowchart TD
    subgraph CompactConsumer[Compact consumer, prefetch 3]
        A([PRE message from chat_compact_queue]) --> B[PRE compact up to the row before the new message]
        B --> C[Publish the message to chat_assistant_queue]
    end
    subgraph ChatConsumer[Chat consumer, prefetch 5]
        C --> D{Guardrails active?}
        D -- Yes --> E[Run prompt guardrail]
        E --> F{Prompt allowed?}
        F -- No --> X1([Stop: refusal saved, no POST compaction])
        F -- Yes --> G
        D -- No --> G[Build the chat input]
        G --> H[Call the chat model]
        H --> I{Answer succeeded?}
        I -- No --> X2([Failed reply saved, no POST compaction])
        I -- Yes --> J[Save the reply, update the session cost]
        J --> K[Publish a POST message to chat_compact_queue]
    end
    subgraph CompactConsumer2[Compact consumer again]
        K --> L[POST compact up to the new reply]
        L --> M([End])
    end
```

- A failed compaction never stops the chat from being answered (see section 5): the PRE step logs the failure and still hands the message over.
- The POST message carries only what a compaction needs (session, api key, language, row ids), not the chat messages.
- If the POST message cannot be published, it is logged and skipped. The reply is already saved, and retrying the chat message would answer it twice. The next PRE or POST run catches up.
- A message that fails all 3 retries, on either queue, is parked in that queue's `.failed` queue and the user is told the same way as for a failed answer (`mark_chat_failed`, `handlers/chat_failed.py`): a failed assistant row is saved, the user's row gets status 502, and two pushes go out (`chat-insertion` for the user's row, `chat-response` with `failed`). The FE then shows the resend action, because `can_resend` is true for a user row that is not 200. A POST compaction that gives up only stays in `.failed`, since no user is waiting.

---

## 4. Deciding whether to compact

Both PRE and POST run this check first, inside the compact consumer.

```mermaid
flowchart TD
    A([compact_if_needed]) --> A1[Claim the chat: SELECT is_compacting FOR UPDATE]
    A1 --> A2{Already being compacted?}
    A2 -- Yes --> X
    A2 -- No --> A3[Set is_compacting = true and commit]
    A3 --> B[Load the latest summary]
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
    I --> R[Release the chat: is_compacting = false]
    J --> R
```

**Only one run per chat.** The compact consumer works on 3 messages at once, so two messages for the same chat can arrive together (for example a POST and the next message's PRE). The claim step reads `is_compacting` with `SELECT ... FOR UPDATE` and sets it in the same transaction, so of two runs only one gets the chat. The other skips and does no work. The row lock is held only for that short step; the `is_compacting` flag is what keeps the chat taken during the model call. The claim comes before the planning, so a run never plans from a summary that another run is about to replace.

A skipped run loses nothing: the chat call sends the latest summary plus every row after it, and the next PRE or POST run folds those rows in. A PRE run that skips still hands the message over to the chat queue. The chat is released in a `finally`, so a failed run never leaves it locked.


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
- `is_compacting` is set by the claim step before the run and reset in a `finally` after it, even when the run crashes. A worker that is killed hard (for example by the OOM killer) skips the `finally`, and the chat stays locked until the flag is cleared by hand. A timeout for that case is not built yet.
- The progress bar always opens at 0 and closes at 100, whether the run succeeded or failed. `status` carries the result.
- Failure handling is minimal for now: there is no retry. The next PRE or POST run tries again.

### Pusher event

Channel `chat-sessions-{session_uid}`, event `compacting-session`, data `{ "status": "on-progress" | "success" | "failed", "progress": 0-100 }`.

- `on-progress`: the run started or a chunk finished, progress is 0 to 99. The FE shows the loading bar and keeps the chat input locked.
- `success` or `failed`: the run ended, progress is always 100. The FE closes the bar and unlocks the chat.

| Run | Events sent |
|---|---|
| Single compaction | 0, then 100 |
| Two chunks | 0, 50, 100 |
| Three chunks | 0, 33, 66, 100 |
| Failure on any chunk | 0, (progress so far), then `failed` with 100 |

The FE locks the chat input between the first event and the 100 event. The server enforces the same rule with the `is_compacting` guard in section 2.

---

## 6. What the chat model receives

```mermaid
flowchart TD
    A[All system rows of the chat, older than the new message] --> Z
    B[Latest summary, if one exists] --> Z
    C[Successful user and assistant rows after the summary, older than the new message] --> Z
    D[The new user message, plus the generate-prompt instruction when asked] --> Z
    Z[Messages sent to the model]
    Z --> L[Output limit: max_completion_tokens plus a do-not-cut-your-answer instruction]
```

Rows already folded into the summary (`id <= latest_row_id`) are never sent again.

---

## 7. Transfer knowledge: guards

The endpoint checks these in order, right after the owner check and before the project, API key and cost checks.

```mermaid
flowchart TD
    A([POST transfer knowledge]) --> B{Owner of the chat?}
    B -- No --> E0[403 not owner]
    B -- Yes --> C{chat_assistant_settings configured?}
    C -- No --> E1[Error: settings not configured]
    C -- Yes --> D{"Successful user + assistant rows >= max_chat_messages?"}
    D -- No --> E2[Error: transfer not ready, with current and max]
    D -- Yes --> F{is_compacting?}
    F -- Yes --> E3[Error: compacting in progress]
    F -- No --> G{A summary exists?}
    G -- No --> E4[Error: no summary yet]
    G -- Yes --> H[Continue with the existing project, API key and cost checks]
```

**Not built yet:** the worker that consumes the `transfer_knowledge` message (see `services/rmq/handlers/transfer_knowledge.py`, currently empty). The planned input is the latest summary plus the rows after it, plus the same enhance-prompt and chat templates as today.

---

## Database changes

| Table | New columns |
|---|---|
| `df_engine_chat_sessions` | `total_cost`, `latest_counted_row`, `is_compacting` |
| `df_engine_chat_assistants` | `duration_ms` |
| `df_engine_bubble_compacts` | `content`, `type` (PRE or POST), `triggered_by`, `duration_ms` |

Migrations: `3a1b2c3d4e82`, `3a1b2c3d4e83`, `3a1b2c3d4e84`, one per table.
