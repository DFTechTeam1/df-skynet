class ElementsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "element_created": "Elemen berhasil dibuat.",
            "elements_fetched": "Elemen berhasil diambil.",
            "element_types_fetched": "Tipe elemen berhasil diambil.",
            "element_fetched": "Elemen berhasil diambil.",
            "element_not_found": "Elemen tidak ditemukan.",
            "element_updated": "Elemen berhasil diperbarui.",
            "element_deleted": "Elemen berhasil dihapus.",
            "element_action_not_permitted": "Anda tidak memiliki izin untuk mengubah elemen ini.",
            "element_not_owner": "Anda hanya dapat men-generate elemen yang Anda buat.",
            "element_project_not_ongoing": "Elemen utama hanya dapat di-generate selama proyeknya masih berjalan.",
            "element_uploaded": "Gambar berhasil diunggah.",
            "element_upload_no_files": "Mohon lampirkan setidaknya satu gambar.",
            "element_upload_image_only": "Hanya gambar JPG, JPEG atau PNG yang dapat diunggah.",
            "element_upload_timeout": "Pengunggahan terlalu lama. Silakan coba lagi.",
        }
