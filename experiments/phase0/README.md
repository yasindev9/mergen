# Faz 0 — Canlı Veri Fizibilite Testleri (`RBH`)

Bu klasördeki betikler, `mergen` çekirdek mimarisini yazmaya başlamadan önce **4 kamuya açık kaynağa standart HTTP ile temiz şekilde erişip erişemediğimizi** test etmek için hazırlanmıştır.

> **Önemli kurallar:**
> - Hiçbir betik bot koruması, WAF veya CAPTCHA aşmaya çalışmaz.
> - İndirilen tüm ham örnekler `experiments/raw/` klasörüne kaydedilir; bu klasör `.gitignore` içindedir ve GitHub'a gönderilmez.
> - API anahtarları sohbete veya koda yapıştırılmaz; yalnızca lokal `.env` dosyasından okunur.

## Dosyalar

- `01_tefas.py` — `RBH` için TEFAS ana sayfası ve bilinen veri uç noktalarının erişilebilirliğini test eder.
- `02_kap.py` — `RBH` KAP özet sayfası ve genel `/tr/api/disclosures` uç noktasını kontrol eder.
- `03_spk.py` — SPK haftalık bültenler sayfasından en güncel PDF'i indirip `pdfplumber` ile metin çıkarım kalitesini ölçer.
- `04_evds.py` — `.env` içinde `TCMB_EVDS_API_KEY` varsa `TP.MK.F.BILESIK.TUM` (BIST 100) frekansını test eder; yoksa güvenle `skipped` döner.

## Çalıştırma

```powershell
.venv\Scripts\python.exe experiments\phase0\01_tefas.py
.venv\Scripts\python.exe experiments\phase0\02_kap.py
.venv\Scripts\python.exe experiments\phase0\03_spk.py
.venv\Scripts\python.exe experiments\phase0\04_evds.py
```

Tüm ham çıktıları incelemek için: `experiments/raw/`
