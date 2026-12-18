class AdminSettingsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "default_model_not_configured": "Model {model} bawaan belum diatur. Silakan minta administrator untuk memilihnya di pengaturan.",
            "global_project_setting_not_configured": "Pengaturan global proyek belum diatur. Silakan minta administrator untuk mengaturnya di pengaturan.",
            "project_class_not_found": "Kelas proyek tidak ditemukan.",
            "project_class_limitation_not_found": "Belum ada batasan yang dikonfigurasi untuk kelas proyek ini.",
            "global_setting_not_configured": "Konfigurasikan pengaturan global terlebih dahulu sebelum melihat pengaturan proyek.",
            "admin_setting_not_found": "Pengaturan admin yang diperlukan belum dikonfigurasi.",
            "setting_log_not_found": "Riwayat pengaturan tidak ditemukan.",
            "project_setting_not_found": "Pengaturan proyek tidak ditemukan.",
            "setting_engine_model_must_be_text": "Model assistant harus berupa model teks.",
            "setting_engine_model_must_be_enabled": "Model assistant harus berupa model yang aktif (enabled).",
            "setting_engine_model_must_be_available": "Model assistant harus masih tersedia dari OpenRouter.",
            "setting_image_model_must_be_image": "Model gambar harus berupa model gambar.",
            "setting_image_model_must_be_enabled": "Model gambar harus berupa model yang aktif (enabled).",
            "setting_image_model_must_be_available": "Model gambar harus masih tersedia dari OpenRouter.",
            "setting_video_model_must_be_video": "Model video harus berupa model video.",
            "setting_video_model_must_be_enabled": "Model video harus berupa model yang aktif (enabled).",
            "setting_video_model_must_be_available": "Model video harus masih tersedia dari OpenRouter.",
        }
