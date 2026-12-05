class ModelOptionsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "model_option_not_found": "The selected model could not be found.",
            "smallest_context_model_not_found": "No suitable model with a small context window is available. Please ask an administrator to sync the model options.",
            "model_option_main_cannot_be_disabled": "The main model cannot be disabled. Set another model as main first.",
            "model_option_unavailable_cannot_set_enabled": "This model is no longer available from OpenRouter and its enabled state cannot be changed.",
            "model_option_deleted_cannot_set_enabled": "This model is deleted. Recover it before changing its enabled state.",
            "model_option_already_deleted": "This model is already deleted.",
            "model_option_not_deleted": "This model is not deleted, so it cannot be recovered.",
            "model_option_active_cannot_be_deleted": "An enabled model cannot be deleted. Disable it first.",
            "model_option_main_cannot_be_deleted": "The main model cannot be deleted. Set another model as main first.",
            "model_option_unavailable_cannot_be_deleted": "A model that is no longer available from OpenRouter cannot be deleted.",
            "model_sync_rate_limit_exceeded": "Model sync is limited to {times} request every {seconds} seconds. Please wait a moment before syncing again.",
        }
