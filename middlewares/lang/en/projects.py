class ProjectsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "project_lead_api_key_not_found": "The project lead, {nickname}, doesn't have an API key yet. Please create one in API Key Management first.",
            "project_lead_api_key_multiple": "The project lead, {nickname}, has {total_key} main API keys, but only one is allowed. Please keep a single main API key in API Key Management.",
            "project_cost_limit_exceeded": "This project has used {spent} of its {limit} usage limit, so the {action} feature can't be used right now. Please contact your admin to raise the limit.",
            "project_action_requires_ongoing": "{action} can only be performed while the project is ongoing.",
            "task_or_song_required": "A task or song is required to check employee assignment.",
            "project_task_not_found": "We couldn't find that task.",
            "project_task_not_ongoing": "This task must be ongoing to continue this action.",
            "project_task_already_completed": "This task has already been completed and can no longer be modified.",
            "employee_not_assigned_task": "This employee isn't assigned to this task.",
            "project_not_ongoing": "Generation can only be performed while the project is ongoing.",
            "song_task_not_ongoing": "This song must be ongoing to continue this action.",
            "song_task_already_completed": "This song's content has already been completed and can no longer be modified.",
            "project_pic_not_assigned": "This project doesn't have a person in charge yet. Please assign one first.",
            "project_lead_not_assigned": "This project doesn't have a project lead yet. Please assign one first.",
            "project_lead_multiple": "This project has {total_lead} project leads, but it must have exactly one. Please keep only one lead.",
            "project_not_found": "Project not found.",
            "project_class_not_assigned": "This project has no project class assigned yet.",
        }
