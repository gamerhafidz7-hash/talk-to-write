# VoiceTyping AI (Lokal GPU Vulkan + Zero-Idle VRAM)

Dikte suara 100% lokal di PC menggunakan **Whisper Large V3 Turbo (Q5_0)** dengan akselerasi **GPU AMD Radeon RX 6600 (Vulkan)**.

## Cara Pakai
- **Tahan `Right Alt` (Alt Kanan):** Langsung mulai merekam suara (0 ms).
- **Tahan `Left Alt` (Alt Kiri > 170 ms):** Mulai merekam suara (kombinasi cepat seperti `Alt+Tab` / `Alt+F4` tetap berjalan normal).
- **Live Streaming saat berbicara:** Saat tombol `Alt` masih ditahan, potongan kalimat otomatis ditranskrip dan di-paste (`Ctrl + V`) di jeda napas tanpa menunggu tombol dilepas.
- **Lepas `Alt`:** Sisa suara langsung diproses di GPU, otomatis di-paste ke posisi kursor aktif, dan memori GPU kembali ke **0 MB**.
- **Tekan `Ctrl + Alt`:** Beralih antara mode **Bahasa Indonesia (`ID`)** dan **Auto-Translate Bahasa Inggris (`ID → EN`)**.

## Indikator Warna System Tray
- **Hijau:** Standby — Mode Bahasa Indonesia (`ID`)
- **Biru:** Standby — Mode Auto-Translate Inggris (`ID → EN`)
- **Merah:** Sedang merekam (`Alt` ditahan)
- **Oranye:** Sedang memproses transkrip di GPU
