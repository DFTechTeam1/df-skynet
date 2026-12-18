# Chat Assistant: Prompt templates follow their latest version

The chat assistant is built from two template features, `chat_assistant` (how the assistant behaves) and `enhance_prompt` (the guidelines for writing a generation prompt), plus the fixed `CHAT_ASSISTANT_INSTRUCTION`. This document explains how an edit of a template reaches the chats, and why the chat now reads the templates on every message.

Related: [CHAT_COMPACTING.md](CHAT_COMPACTING.md), [CHAT_RELIABILITY.md](CHAT_RELIABILITY.md), [PROMPT_MAPPING.md](../PROMPT_MAPPING.md).

## Why this change was needed

Create session, continue (with `generate_prompt`) and transfer knowledge copy the template text into `df_engine_chat_assistants` as `role = system` rows, and the worker used to send every saved system row. That broke as soon as an admin edited a template:

1. An existing chat kept sending the **old** text for ever.
2. For `enhance_prompt` the guidelines were saved again on every "yes, write the prompt" message, so after an edit the chat held the old and the new text, both were sent, and they could contradict each other.
3. A transferred session copied the old rows, so it carried the old text too. (Transfer knowledge no longer copies them; see below.)
4. Nothing linked a saved row to its template, so a stale row could not be found.

## Why not `updated_at`, a set or a hash

- `df_engine_prompt_templates.updated_at` is empty until the first edit and is set on every save even when nothing changed. Seeders and SQL edits do not set it. It would give both false "changed" and false "unchanged" answers.
- A set or hash comparison needs a stored link between each saved copy and its template (a migration) and rules for superseding old rows.
- Reading the templates **live on every message** removes the need to compare anything: the text sent is always the text in the database.

## Why no new compaction

The summary is written from user and assistant rows only (`plan_compact` filters `role in (user, assistant)`). Templates and system rows never enter it, so a template change does not make a summary wrong. Compacting every chat again after every edit would cost model money for nothing. The new text applies to the answers written after the edit; earlier replies are not rewritten.

## Previous flow

```mermaid
flowchart TD
    A1([Create or continue with generate_prompt]) --> A2[Save system rows: instruction and template text]
    A2 --> A3([Message arrives at the worker])
    A3 --> A4[Load ALL saved system rows + rows after the summary]
    A4 --> A5[Send the saved text]
    ED([Admin edits a template]) -. not seen by existing chats .-> A4
    A5 --> BAD1[chat_assistant template: the chat keeps the OLD text]
    A5 --> BAD2[enhance_prompt template: OLD copy and NEW copy both sent]
    T1([Transfer knowledge, before]) --> T2[Copy the saved system rows]
    T2 --> BAD3[The new session carries the old text for ever]

    classDef bad fill:#fdd,stroke:#c00
    class BAD1,BAD2,BAD3 bad
```

## Latest flow

Green nodes are new, amber nodes changed. The same diagram is in [CHAT_PROMPT_TEMPLATES.mmd](CHAT_PROMPT_TEMPLATES.mmd).

```mermaid
flowchart TD
    B1([Create or continue with generate_prompt]) --> B2[Save system rows as before: a record of what the chat started with]
    B2 --> B3([Message arrives at the worker])
    B3 --> B4[Load only rows after the summary: saved system rows are not loaded]
    B4 --> B5[Read the instruction and the active chat_assistant templates]
    B5 --> B6{"Prompt mode? flag set, or an earlier reply has will_generate_prompt or has_generation_prompt"}
    B6 -- yes --> B7[Add the active enhance_prompt templates]
    B6 -- no --> B8
    B7 --> B8[Drop repeated texts, then send: system messages, params, summary, turns, new message]
    ED([Admin edits a template]) --> B5
    ED --> B7
    T1([Transfer knowledge]) --> T2[New session: params and ONE system row with the summary, no template copies]
    T2 --> B3
    RS([Resend]) --> B3
    B8 --> OK[Every chat, old or new, uses the latest text on its next message]

    classDef new fill:#dfd,stroke:#080
    classDef chg fill:#ffe9b3,stroke:#b80
    class B5,B6,B7,OK new
    class B4,B8 chg
```

Only the worker changed for the templates. Create, continue and resend keep their database writes and their errors; the saved system rows are still written, but they are a record of what the chat started with and are never read. The row filter in `build_chat_messages` is `role != system AND id > latest_row_id`, so the saved copies of old chats are ignored too. The one exception is the summary row of a transferred chat: a system row that starts with `PREVIOUS_SUMMARY_PREFIX` is sent (after the templates and params, before the chat's own summary), because that is how the chat gets what it inherited.

## What the worker sends, in order

1. `CHAT_ASSISTANT_INSTRUCTION` (fixed text).
2. The active templates of the `chat_assistant` feature, in the order they are wired to it.
3. In prompt mode only: the active templates of the `enhance_prompt` feature.
4. The params message (from the session), the summary, the turns, the new message.

Repeated texts are sent once (`unique_messages`), so a template wired to both features reaches the model once. The templates come from `FeatureRepository.get_active_prompts(feature_type)`: one query that selects only the `prompt` column, for templates where both the feature and the template are active, in wiring order.

**Prompt mode** is on when the request carries `generate_prompt`, or when an earlier successful assistant reply of the chat has `has_generation_prompt` or `will_generate_prompt` set. The second check is one `EXISTS` query, run only when the flag is off; the loaded rows cannot answer it because rows already folded into the summary are not loaded. A resend carries no `generate_prompt`, but the "yes" it resends answers a question whose reply still has `will_generate_prompt`, so the guidelines are restored.

## Every condition

| Situation | What happens | Why |
|---|---|---|
| An admin edits a `chat_assistant` template | Every chat sends the new text on its next message | The templates are read live |
| An admin edits an `enhance_prompt` template | Same, in prompt mode; no old copy is sent | Saved copies are not loaded |
| A template is switched off (`is_active` false) | It disappears from every chat on the next message | The query keeps active templates only |
| A feature is switched off | Its templates disappear; the chat is still answered with the instruction and the other feature | The query keeps active features only |
| The `chat_assistant` feature has no active template | A warning is logged; the chat is answered with the instruction only | A missing configuration must not break chats already running |
| The `enhance_prompt` feature is missing and the user sends `generate_prompt` | Continue answers 404 `enhance_prompt_feature_not_configured`, as before | The endpoint keeps its own check |
| Create session while the `chat_assistant` feature is missing | 404 `chat_assistant_feature_not_configured`, as before | Unchanged endpoint rule |
| A template is wired to both features | Sent once | `unique_messages` |
| A new chat | Gets the saved rows as before, but they are not read | Records only; they can be dropped later (`ponytail:` comments mark the three places) |
| An old chat that already holds saved copies | Follows the live templates; its saved copies are ignored | The filter excludes system rows |
| An old chat with saved params rows | Only the session params are sent | System rows are not loaded, so `is_params_row` was removed |
| Prompt mode, first "yes" | Guidelines are added | `generate_prompt` is true |
| Prompt mode, later turns of that chat | Guidelines stay | An earlier reply has `has_generation_prompt` |
| The chat was asked "write the prompt?" and the user chats on without answering yes | Guidelines are sent from then on | `will_generate_prompt` is set; a few extra tokens, harmless |
| Resend of a failed "yes" | Guidelines are restored; the generate instruction is not added (it never was) | Same `will_generate_prompt` check |
| Transfer knowledge | The new session gets the params and exactly one system row with the summary of the old chat (prefix + text); it does not copy the old system rows, and its first message reads the live templates | Only the summary row is sent; template copies are never needed |
| Edit while a message is being answered | The running call keeps what it already read; the next message uses the new text | Read once per message |
| Summary and compaction | Unaffected | Templates never enter the summary |

## Accepted limits

- Replies written before an edit were written under the older text and stay as they are.
- The start of the model input changes on an edit, so the provider's prompt cache for a chat restarts once.
- Cost: 1 extra query per message for the `chat_assistant` templates, 2 in prompt mode, plus the `EXISTS` check when the flag is off, all on small indexed tables and reading only the `prompt` column. If it ever matters, add a short cache in the worker.

## Code

[features.py](../../services/repository/features.py) (`FeatureRepository`), [chat_context.py](../../services/rmq/handlers/chat_context.py) (`build_chat_messages`, `live_system_messages`, `in_prompt_mode`), [chat_assistants.py](../../apps/controller/chat_assistants.py) (where the record rows are still written).
