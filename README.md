# mergen

Kamuya açık resmî bildirimleri (KAP), fon kayıtlarını (TEFAS), düzenleyici bültenleri (SPK) ve gün sonu/endeks serilerini (TCMB EVDS; opsiyonel BIST eklentisi) yerel ortamda tarihli ve kanıtlı bir ilişki ağına dönüştüren, LLM bağımsız araştırma motoru.

> **Durum:** Ar-Ge / Faz 0 öncesi (`RBH` referans fonu üzerinden geliştirme).
> **Ana dokümanlar:** `mergen-docs` klasöründe (Türkçe). İngilizce çekirdek dokümantasyon ve lisans seçimi yayın aşamasında tamamlanacaktır.

## Geliştirme Ortamı

```powershell
# Python 3.12 ve sanal ortam (uv ile)
uv python install 3.12
uv sync --extra adapters-tr --extra dev
```
