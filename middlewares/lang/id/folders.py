class FoldersMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "folder_not_found": "Folder tidak ditemukan.",
            "folder_path_not_found": "Path folder ini bukan milik proyek ini. Pilih folder dari file tree proyek ini.",
            "invalid_upload_path": "File hanya dapat diunggah ke folder upload/images, upload/videos atau upload/others milik proyek ini, atau folder di dalamnya.",
            "folder_delete_not_permitted": "Anda tidak memiliki izin untuk menghapus folder ini.",
            "folder_move_not_permitted": "Anda tidak memiliki izin untuk memindahkan folder ini.",
            "folder_rename_not_permitted": "Anda tidak memiliki izin untuk mengubah nama folder ini.",
            "folder_depth_exceeded": "Folder tidak dapat dibuat lebih dalam lagi di sini.",
            "invalid_folder_scope": "Folder hanya dapat dibuat di dalam storage upload atau generated.",
            "invalid_folder_move_scope": "Folder hanya dapat dipindahkan di dalam storage yang sama (upload atau generated), dan tidak ke dalam dirinya sendiri atau lokasi saat ini.",
            "invalid_folder_name": "Nama folder hanya boleh berisi huruf, angka, spasi, dan simbol berikut: _ - . # ( ) @ &. Sebagai contoh: Ms. Shinta (2026) & Co.",
            "folder_name_empty": "Nama tidak boleh kosong.",
            "folder_create_failed": "Folder gagal dibuat.",
            "folder_delete_failed": "Folder gagal dihapus.",
            "folder_rename_failed": "Folder gagal diubah namanya.",
            "folders_move_failed": "Satu atau lebih folder gagal dipindahkan.",
            "folder_created": "Folder berhasil dibuat.",
            "folder_deleted": "Folder berhasil dihapus.",
            "folder_renamed": "Folder berhasil diubah namanya.",
            "folders_moved": "Folder berhasil dipindahkan.",
        }
