class GuardrailsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "prompt_guardrail_timeout": "The prompt safety check took too long to respond. Please try again in a moment.",
            "prompt_guardrail_provider_error": "The prompt safety check couldn't be completed because the AI provider returned an error. Please try again or contact your admin.",
            "prompt_guardrail_unreachable": "The prompt safety check couldn't reach the AI provider. Please try again in a moment.",
            "guardrail_prompt_injection": "Your message was blocked because it appears to try to override the system's instructions.",
            "guardrail_nsfw": "Your message was blocked because it contains content that isn't allowed.",
            "guardrail_chat_assistant": "Your message doesn't look like a question or a chat for the assistant. Please ask a question or tell us what you need help with.",
            "prompt_not_image_related": "This prompt doesn't seem to be about an image. Please describe what you want to see or change in the image.",
            "guardrail_assistant_model_not_configured": "We can't check your prompt because the assistant model isn't set up yet. Please ask your administrator to choose one in the settings.",
            "prompt_not_video_related": "This prompt doesn't seem to be about a video. Please describe what you want to see happen in the video.",
            "prompt_injection_detected": "This prompt looks like an attempt to manipulate the system. Please rephrase it as a plain description of the image or video you want.",
            "prompt_nsfw_detected": "This prompt can't be used: it contains sexual or explicit content, a real brand or logo, or violence/weapons (especially aimed at a real person). Please rephrase it.",
            "prompt_not_generation_related": "This prompt doesn't look related to {type_label}. Please describe what you'd like the {type_label} to look like.",
        }
