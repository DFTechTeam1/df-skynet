class ProjectsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "project_lead_api_key_not_found": "Project lead, {nickname}, belum memiliki API key. Silakan buat terlebih dahulu di API Key Management.",
            "project_lead_api_key_multiple": "Project lead, {nickname}, memiliki {total_key} API key utama, padahal hanya boleh satu. Silakan sisakan satu API key utama di API Key Management.",
            "project_cost_limit_exceeded": "Proyek ini sudah menggunakan {spent} dari batas penggunaan {limit}, sehingga fitur {action} belum dapat digunakan. Silakan hubungi admin untuk menaikkan batasnya.",
            "project_action_requires_ongoing": "{action} hanya dapat dilakukan selama proyek masih berjalan.",
            "task_or_song_required": "Task atau lagu wajib diisi untuk memeriksa penugasan employee.",
            "project_task_not_found": "Tugas tidak ditemukan.",
            "project_task_not_ongoing": "Tugas ini harus berstatus ongoing untuk melanjutkan aksi ini.",
            "project_task_already_completed": "Tugas ini sudah selesai dan tidak dapat diubah lagi.",
            "employee_not_assigned_task": "Employee ini tidak ditugaskan pada task ini.",
            "project_not_ongoing": "Generasi hanya dapat dilakukan selama proyek masih berjalan.",
            "song_task_not_ongoing": "Lagu ini harus berstatus ongoing untuk melanjutkan aksi ini.",
            "song_task_already_completed": "Konten lagu ini sudah selesai dan tidak dapat diubah lagi.",
            "project_pic_not_assigned": "Proyek ini belum memiliki penanggung jawab (PIC). Silakan tentukan PIC terlebih dahulu.",
            "project_lead_not_assigned": "Proyek ini belum memiliki project lead. Silakan tentukan satu project lead terlebih dahulu.",
            "project_lead_multiple": "Proyek ini memiliki {total_lead} project lead, padahal harus tepat satu. Silakan sisakan satu project lead saja.",
            "project_not_found": "Project tidak ditemukan.",
            "project_class_not_assigned": "Proyek ini belum memiliki kelas proyek.",
        }
