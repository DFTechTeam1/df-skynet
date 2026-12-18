class GuardrailsMessage:
    def __init__(self) -> None:
        self.message: dict[str, str] = {
            "prompt_guardrail_timeout": "Pengecekan keamanan prompt memakan waktu terlalu lama. Silakan coba beberapa saat lagi.",
            "prompt_guardrail_provider_error": "Pengecekan keamanan prompt tidak dapat diselesaikan karena penyedia AI mengembalikan error. Silakan coba lagi atau hubungi admin.",
            "prompt_guardrail_unreachable": "Pengecekan keamanan prompt tidak dapat menghubungi penyedia AI. Silakan coba beberapa saat lagi.",
            "guardrail_prompt_injection": "Pesan Anda diblokir karena terindikasi mencoba mengubah instruksi sistem.",
            "guardrail_nsfw": "Pesan Anda diblokir karena mengandung konten yang tidak diizinkan.",
            "guardrail_chat_assistant": "Pesan Anda tidak terlihat seperti pertanyaan atau obrolan untuk asisten. Silakan ajukan pertanyaan atau ceritakan apa yang Anda butuhkan.",
            "prompt_not_image_related": "Prompt ini sepertinya tidak berkaitan dengan gambar. Silakan jelaskan apa yang ingin kamu lihat atau ubah pada gambar.",
            "guardrail_assistant_model_not_configured": "Prompt kamu tidak dapat diperiksa karena model assistant belum diatur. Silakan minta administrator memilihnya di pengaturan.",
            "prompt_not_video_related": "Prompt ini sepertinya tidak berkaitan dengan video. Silakan jelaskan apa yang ingin kamu lihat terjadi di video.",
            "prompt_injection_detected": "Prompt ini terlihat seperti upaya memanipulasi sistem. Tolong tulis ulang sebagai deskripsi biasa dari gambar atau video yang kamu inginkan.",
            "prompt_nsfw_detected": "Prompt ini tidak dapat digunakan karena mengandung konten seksual/eksplisit, merek atau logo asli, atau kekerasan/senjata (terutama yang ditujukan kepada orang nyata). Tolong tulis ulang.",
            "prompt_not_generation_related": "Prompt ini sepertinya tidak berkaitan dengan {type_label}. Tolong jelaskan {type_label} seperti apa yang kamu inginkan.",
        }
