class ModelOptionsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "model_option_not_found": "Model yang dipilih tidak ditemukan.",
            "smallest_context_model_not_found": "Tidak ada model dengan context window kecil yang sesuai. Silakan minta administrator untuk menyinkronkan opsi model.",
            "model_option_main_cannot_be_disabled": "Model utama tidak dapat dinonaktifkan. Jadikan model lain sebagai utama terlebih dahulu.",
            "model_option_unavailable_cannot_set_enabled": "Model ini sudah tidak tersedia dari OpenRouter dan status aktifnya tidak dapat diubah.",
            "model_option_deleted_cannot_set_enabled": "Model ini sudah dihapus. Pulihkan terlebih dahulu sebelum mengubah status aktifnya.",
            "model_option_already_deleted": "Model ini sudah dihapus.",
            "model_option_not_deleted": "Model ini tidak dalam keadaan terhapus, sehingga tidak dapat dipulihkan.",
            "model_option_active_cannot_be_deleted": "Model yang aktif tidak dapat dihapus. Nonaktifkan terlebih dahulu.",
            "model_option_main_cannot_be_deleted": "Model utama tidak dapat dihapus. Jadikan model lain sebagai utama terlebih dahulu.",
            "model_option_unavailable_cannot_be_deleted": "Model yang sudah tidak tersedia dari OpenRouter tidak dapat dihapus.",
            "model_sync_rate_limit_exceeded": "Sinkronisasi model dibatasi {times} permintaan setiap {seconds} detik. Silakan tunggu sebentar sebelum sinkronisasi lagi.",
        }
