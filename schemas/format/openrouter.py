import mimetypes
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class Attachment(BaseModel):
    """
    source.upload: data comes from df_engine_upload_files with type of image, video or audio
    source.generated: data comes from df_engine_generation_results with generaion type in image, image_edit or video
    source.element: for future use, this will mapped from elements table
    """

    model_config = ConfigDict(extra="forbid")
    uid: str = Field(
        ...,
        description="Exact uid as given in the conversation's [uid=... url=... source=...] marker. Never invent or modify.",
    )
    source: Literal["upload", "generated", "element"] = Field(
        ...,
        description=(
            "Copy from the source= value in the attachment marker. "
            "upload = user-uploaded image, video or audio, generated = image or video generation output, element = project element."
        ),
    )
    url: str = Field(
        ...,
        description=(
            "Copy character-for-character from the url= value in the attachment marker, including percent-encoding. "
            "Never shorten or re-encode."
        ),
    )

    def marker(self) -> str:
        return f"[uid={self.uid} url={self.url} source={self.source}]"


def is_video(url: str) -> bool:
    return (mimetypes.guess_type(url)[0] or "").startswith("video/")


def is_audio(url: str) -> bool:
    return (mimetypes.guess_type(url)[0] or "").startswith("audio/")


def is_image(url: str) -> bool:
    return (mimetypes.guess_type(url)[0] or "").startswith("image/")


def unsupported_media(urls: list[str], modalities: Optional[list[str]]) -> Optional[str]:
    """The first media kind (video, audio or image) among `urls` that the model's input `modalities` lack, else None.
    A model that doesn't list its modalities is let through."""
    if modalities:
        for kind, check in (("video", is_video), ("audio", is_audio), ("image", is_image)):
            if kind not in modalities and any(check(url) for url in urls):
                return kind
    return None


class Content(BaseModel):
    type: Literal["text", "image_url", "video_url", "audio_url"] = "text"
    text: Optional[str] = None
    url: Optional[str] = None

    def to_payload(self) -> dict[str, Any]:
        if self.type != "text":
            return {"type": self.type, self.type: {"url": self.url}}
        return {"type": "text", "text": self.text}


class Message(BaseModel):
    role: Literal["system", "assistant", "user"] = "user"
    contents: list[Content] = Field(default_factory=list)

    @classmethod
    def build(
        cls,
        role: Literal["system", "assistant", "user"],
        text: str,
        attachments: Optional[list[Attachment]] = None,
        media: bool = True,
    ) -> "Message":
        """`media=False` sends only each file's text marker, so the provider downloads nothing."""
        contents = [Content(text=text)]
        for a in attachments or []:
            contents.append(Content(text=a.marker()))
            if media:
                kind = "video_url" if is_video(a.url) else "audio_url" if is_audio(a.url) else "image_url"
                contents.append(Content(type=kind, url=a.url))
        return cls(role=role, contents=contents)

    def to_payload(self) -> dict[str, Any]:
        return {"role": self.role, "content": [c.to_payload() for c in self.contents]}


class StructuredResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @classmethod
    def response_format(cls) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {"name": "llm_reply", "strict": True, "schema": cls.model_json_schema()},
        }


class PromptGuardrailResponse(StructuredResponse):
    prompt_injection: bool = Field(default=False)
    nfsw: bool = Field(default=False)
    prompt_enhancement: bool = Field(default=True)
    image_generation: bool = Field(default=True)
    video_generation: bool = Field(default=True)
    storyboard_generation: bool = Field(default=True)
    chat_assistant: bool = Field(default=True)
    element_generation: bool = Field(default=True)

    def rejection_key(self) -> Optional[str]:
        if self.prompt_injection:
            return "guardrail_prompt_injection"
        if self.nfsw:
            return "guardrail_nsfw"
        if not self.chat_assistant:
            return "guardrail_chat_assistant"
        return None


class ChatAssistantResponse(StructuredResponse):
    """
    The assistant's reply to the user. Plain text and Markdown only: never use emojis, emoticons, icons or
    decorative symbols in any field, whatever the user writes or asks for.
    """

    content: str = Field(
        ...,
        description=(
            "The full reply shown to the user, written in Markdown with these fixed rules. "
            "LANGUAGE, first rule that applies: (1) the output language the user asked for, which stays until they ask for another; "
            "(2) else the language of the user's latest own message; (3) else, when that cannot be told, English. "
            "This covers the text outside the fenced block and overrides any other language rule. "
            "PARAGRAPHS: separate paragraphs with a blank line (\\n\\n). Never merge sentences from different paragraphs or list items onto one line. "
            "LISTS: each list item on its own line. Use '1. ' for steps or questions the user must answer, '- ' for unordered points. Put \\n between items and \\n\\n before and after the list. "
            "EMPHASIS: use **bold** only for key terms or labels (e.g. **Surface:**). No italics, no headings (#), no tables, no HTML tags. "
            "NO ICONS: never use emojis, emoticons, icons or decorative symbols anywhere in content, including greetings, lists and closing lines; plain text only. "
            "CODE / PROMPT BLOCKS: any structured data, prompt, JSON, or code goes inside plain ``` fences with NO language tag (write ``` not ```json), "
            "with \\n\\n before the opening fence, \\n after the opening fence and \\n before the closing fence. Never output structured data outside a fence. "
            "GENERATION PROMPT: when has_generation_prompt is true, content MUST contain exactly ONE fenced block holding ONLY the final generation prompt "
            "(no other text inside the fence), written in English, using the block labels, order and rules of the prompt guideline system messages, "
            "built from the whole conversation context. "
            "Before the fence, list any assumptions you made. "
            "REFERENCES INSIDE THE PROMPT: when the user gave references, mention each one used right inside the fence, in the block it influences, "
            "with the exact tag <refer to {uid}> and its intent, e.g. 'COMPOSITION: low angle and diagonal pose taken from <refer to {uid}>' or 'COLOR: palette follows <refer to {uid}>'. "
            "Do this in every block a reference shapes, so the user never has to search for which image a line comes from. "
            "Never mention a reference that is not used, never write URLs or a bare uid, and keep the text around the tag in English. "
            "When has_generation_prompt is false, do not write a generation prompt. "
            "Unless the last system or user turn confirms the prompt is to be written now, do NOT write a generation prompt, even when the user asks for it outright. "
            "When the concept is ready, reply as the chat instructions describe and set will_generate_prompt true (see will_generate_prompt); while it is not ready, keep it false and ask for what is missing. "
            "When the user confirmed, write the prompt in THIS reply with has_generation_prompt true and will_generate_prompt false, and do not ask questions first. "
            "Fill anything missing (surface, aspect ratio, reference intent, mood, resolution) with the project defaults or a sensible neutral choice, and list each one as an assumption before the fence so the user can correct it later. "
            "If a reference does not fit the request (e.g. a screenshot), say so in the assumptions and leave it out of the prompt. "
            "ATTACHMENTS: refer to an image / video / file only with the exact tag <refer to {uid}>, using the uid exactly as given. "
            "The tag MUST end with the closing '>' character, e.g. <refer to 3f2a9c1e-8b4d-4e7a-9f1c-2d5e6a7b8c90> (never <refer to 3f2a9c1e-... without '>'). "
            "Never write @uid or a bare uid, never paste raw URLs into content. "
            "QUESTIONS: ask only when no prompt was requested, or when nothing usable was given (no subject, no reference, no idea). Never ask instead of writing a requested prompt. When you do ask, use a numbered list, one question per item, each starting with a **bold label:**. "
            "STRUCTURE ORDER: (1) short intro sentence, (2) body paragraphs or list, (3) optional fenced block, (4) optional one-line closing. "
            "Do not add text after the closing fence except one short closing line."
        ),
    )
    attachments: list[Attachment] = Field(
        ...,
        description=(
            "One entry per attachment referenced with <refer to {uid}> in content, in order of FIRST appearance in content. "
            "No duplicates. Must match the <refer> tags exactly: no extra entries, none missing. "
            "Empty array [] if content has no <refer> tag."
        ),
    )
    will_generate_prompt: bool = Field(
        ...,
        description=(
            "Default false. Must agree with content. true = the concept is ready for the system to write the generation prompt; the app then "
            "shows the button that starts it. Set true in EVERY reply that says the concept or prompt is ready, gives the final concept summary, "
            "or tells the user to start generating, including when the user asks for the prompt again while the concept is still ready. "
            "This field is the only readiness signal: never write a readiness word, tag or marker in content, even if other instructions ask for one. "
            "Keep false while anything is missing or a question is still open, and in that case never say it is ready or tell the user to start generating. "
            "Always false when has_generation_prompt is true."
        ),
    )
    has_generation_prompt: bool = Field(
        ...,
        description=(
            "Default false. Set true ONLY when the last user message confirms they want the generation prompt written now "
            "AND this reply contains the final generation prompt in a fenced block. "
            "The prompt must use the WHOLE conversation context: every earlier request, the attachments the user still wants used, stated preference, "
            "previous prompt draft and the user's corrections. When the user adjusts a previous prompt (e.g. 'make it warmer'), "
            "set will_generate_prompt true again once the change is clear; once confirmed, write the full updated prompt and set true. Set false for everything else: greetings, questions, image analysis, "
            "opinions, and replies that only ask the user for missing information."
        ),
    )


class TransferKnowledgeResponse(StructuredResponse):
    """
    The hand-over summary of an earlier chat. Plain text only: never use emojis, emoticons, icons or
    decorative symbols.
    """

    summary: str = Field(
        ...,
        description=(
            "The hand-over summary of the earlier chat, in the language the user wrote in, as plain text with short "
            "paragraphs or '- ' bullets. Keep what a new chat needs to carry on: the user's goal, decisions and "
            "preferences, the settings that were chosen (surface, ratio, mood, resolution), the latest version of any "
            "generation prompt, and what is still open. Mention an image only by its <refer to {uid}> tag, using the uid "
            "exactly as given. Never invent facts and do not copy long passages. When a summary so far is given, return "
            "it updated with the new part of the chat, not just the new part. Plain text only: no emojis, icons or decorative symbols."
        ),
    )

    estimated_full_history_cost: float = Field(
        default=0,
        ge=0,
        description=(
            "Rough estimate, in USD, of the input cost of the next chat request if it carried the whole chat as it is "
            "(every message from the start, no summary), at the input price given in the instructions. A plain number, "
            "not text. 0 only when there is nothing to send."
        ),
    )
