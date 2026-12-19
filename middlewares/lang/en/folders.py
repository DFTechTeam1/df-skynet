class FoldersMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "folder_not_found": "We couldn't find that folder.",
            "folder_path_not_found": "This folder path doesn't belong to this project. Choose a folder from this project's file tree.",
            "invalid_upload_path": "Files can only be uploaded into the upload/images, upload/videos or upload/others folder of this project, or a folder inside them.",
            "folder_delete_not_permitted": "You don't have permission to delete this folder.",
            "folder_move_not_permitted": "You don't have permission to move this folder.",
            "folder_rename_not_permitted": "You don't have permission to rename this folder.",
            "folder_depth_exceeded": "Folders can't be nested any deeper here.",
            "invalid_folder_scope": "Folders can only be created inside upload or generated storage.",
            "invalid_folder_move_scope": "Folders can only be moved within the same storage (upload or generated), and not into themselves or their current location.",
            "invalid_folder_name": "Folder name can only contain letters, numbers, spaces and these symbols: _ - . # ( ) @ &. For example: Ms. Shinta (2026) & Co.",
            "folder_name_empty": "Please enter a name.",
            "folder_create_failed": "Folder could not be created.",
            "folder_delete_failed": "Folder could not be deleted.",
            "folder_rename_failed": "Folder could not be renamed.",
            "folders_move_failed": "One or more folders could not be moved.",
            "folder_created": "Folder successfully created.",
            "folder_deleted": "Folder successfully deleted.",
            "folder_renamed": "Folder successfully renamed.",
            "folders_moved": "Folders successfully moved.",
        }
