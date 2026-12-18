class AdminSettingsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "default_model_not_configured": "The default {model} model hasn't been set up yet. Please ask your administrator to choose one in the settings.",
            "global_project_setting_not_configured": "The global project settings haven't been set up yet. Please ask your administrator to configure them in the settings.",
            "project_class_not_found": "Project class not found.",
            "project_class_limitation_not_found": "No limits are configured for this project's class.",
            "global_setting_not_configured": "Configure the global settings before viewing a project's settings.",
            "admin_setting_not_found": "The required admin settings are not configured yet.",
            "setting_log_not_found": "Setting log not found.",
            "project_setting_not_found": "Project setting not found.",
            "setting_engine_model_must_be_text": "The assistant model must be a text model.",
            "setting_engine_model_must_be_enabled": "The assistant model must be an enabled model.",
            "setting_engine_model_must_be_available": "The assistant model must still be available from OpenRouter.",
            "setting_image_model_must_be_image": "The image model must be an image model.",
            "setting_image_model_must_be_enabled": "The image model must be an enabled model.",
            "setting_image_model_must_be_available": "The image model must still be available from OpenRouter.",
            "setting_video_model_must_be_video": "The video model must be a video model.",
            "setting_video_model_must_be_enabled": "The video model must be an enabled model.",
            "setting_video_model_must_be_available": "The video model must still be available from OpenRouter.",
        }
