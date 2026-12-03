class ApiKeysMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "api_key_not_found": "API key not found.",
            "api_key_already_exists": "An API key with this name already exists.",
            "employee_position_not_allowed": "Only a Project Manager or Assistant Project Manager can be assigned as PIC.",
            "cannot_delete_main_api_key": "This key is currently marked as main and can't be deleted. Reassign or update it first.",
            "api_key_expiry_must_be_in_future": "Expiry date must be in the future.",
            "openrouter_key_create_failed": "OpenRouter rejected the API key creation. Please try again later.",
            "api_key_employee_deleted": "This key's assigned PIC no longer exists, so it can't be updated. It can only be deleted.",
            "api_key_copy_missing_employee": "This key's assigned PIC no longer exists, so it can't be copied. It can only be deleted.",
            "api_key_openrouter_sync_failed": "This API key couldn't be updated because it no longer matches what's on OpenRouter. You can still copy or delete it, but it can't be edited.",
            "api_key_expired": "This API key has expired. It can only be deleted — create a new key instead.",
            "openrouter_credits_fetch_failed": "Could not fetch the OpenRouter credit balance. Please try again later.",
            "selected_api_key_expired": "The API key belonging to {nickname} has expired. Please contact your admin to set up a new key.",
            "api_key_token_usage_limit_exceeded": "This API key has reached its usage limit and can no longer be used to generate.",
            "employee_api_key_not_resolved": "We couldn't determine which API key to use for this request. Make sure you or your PIC is assigned to this project.",
        }
