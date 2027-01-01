<p align="center">
  <img src="assets/logo.png" alt="mergen logo" width="88" />
</p>

<h1 align="center">mergen</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>Türkçe</strong>
</p>

<p align="center">
  <a href="https://github.com/yasindev9/mergen/actions/workflows/ci.yml"><img src="https://github.com/yasindev9/mergen/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-blue" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License AGPL-3.0" />
  <img src="https://img.shields.io/badge/MCP-16%20RO%20%2F%20%2B5%20Write-teal" alt="MCP" />
</p>

Yatırım fonları ve kamusal sermaye piyasası bildirimleri için yerel öncelikli, modüler, deterministik ve LLM'siz araştırma motoru. Fon, portföy, makro ve düzenleyici kayıtları tek bir SQLite (`workspace.db`) veritabanında toplar; hem terminal (CLI) hem de iki modlu MCP sunucusu üzerinden kanıtlı analiz sunar.

## Demo

### MCP Sunucusu (AI Agent — önerilen)

https://github.com/user-attachments/assets/c517d50a-f0b3-4232-8af7-dfd283d614e4

### CLI (`mergen>` etkileşimli kabuk: `market`, `compare`, `analyze`)

https://github.com/user-attachments/assets/9101a4ba-e7e5-4d14-9fbc-37ed8073b008

> *Gösterilen tüm rakamlar kamuya açık TEFAS/KAP/SPK/TCMB kayıtlarından derlenmiştir; yatırım tavsiyesi değildir. Kurulumdan hemen sonra `mergen demo` ile internetsiz sentetik veri setinde de deneyebilirsiniz.*

## Neden `mergen`?

- **Yerel öncelikli ve tek dosya:** Tüm ham kayıtlar, işlenmiş zaman serileri, portföy geçişleri ve olay grafı kendi makinenizdeki `workspace.db` (SQLite) içinde durur; buluta kişisel veri gönderilmez.
- **Deterministik ve LLM'siz çekirdek:** Hesaplamalar (getiri, Fisher reel getiri, MAD z-skoru, IsolationForest/LOF konsensüsü, HHI, kosinüs sepet benzerliği) tamamen tekrarlanabilir Python/NumPy/SciPy kodudur. İstatistiksel/ML sapmaları kesin olgu grafına (`edges`) asla karıştırılmaz.
- **Zamansal tutarlılık (`as_of`):** Her kayıt `effective_date`, `published_at` ve `fetched_at` olarak üç ayrı tarihle saklanır; geçmiş bir tarihe (`--as-of`) bakarken gelecekteki bildirimler veya ücret değişiklikleri sızdırılmaz.
- **Kanıtlı çıktı:** Her düzenleyici karar, bülten maddesi veya bildirim `source_url`, `published_at`, `fetched_at` ve ham metin alıntısıyla (`raw_excerpt`) izlenebilir.
- **AI agent uyumlu (MCP):** Claude, Cursor, Antigravity veya diğer MCP istemcilerine varsayılan olarak salt okunur (`mode=ro`) bağlanır; günlük kullanım için sınırlı yazma (`--allow-write`) modu önerilir.

## Neden `mergen` MCP Kullanmalısınız? (Önerilen Kullanım)

`mergen`'i kullanmanın **önerilen yolu MCP sunucusudur** — özellikle günlük araştırma akışlarında **`mergen mcp --allow-write`** modu önerilir. Böylece AI agentınız (kısa onayınızla) eksik veya güncel verileri kendisi çekip işleyebilir; yıkıcı `clear` komutları ise her koşulda kapalı kalır.

Standart LLM'ler ve web araması yapan ajanlar, finansal bildirimler, yoğun tablolar, taranmış bildirim PDF'leri, geçmiş tarihli (`as_of`) kesitler ve çok adımlı finans matematiği üzerinde sıkça halüsinasyon görür, yanlış tarih/rakam çeker veya aritmetik hata yapar. Akademik kıyaslamalar da bu sorunu açıkça ortaya koymaktadır:

- **FinanceBench** (*Islam et al.*, [arXiv:2311.11944](https://arxiv.org/abs/2311.11944)): Gerçek kurumsal finansal bildirimler üzerinde standart RAG + LLM kurulumlarında, üst düzey modellerin dahi soruların **%81'ine kadarında** hatalı yanıt verdiğini, yanıtlamayı reddettiğini veya halüsinasyon ürettiğini göstermiştir.
- **DocFinQA** (*Reddy et al.*, [arXiv:2401.06915](https://arxiv.org/abs/2401.06915)): Kısa özetlerden tam uzunluktaki çok sayfalı finansal raporlara geçildiğinde LLM'lerin sayısal çıkarım ve akıl yürütme doğruluğunun belirgin biçimde düştüğünü ortaya koymuştur.

`mergen` MCP bu rolü tersine çevirir: PDF/OCR ayrıştırma, bitemporal (`as_of`) filtreleme, reel getiri/stopaj/anomali matematiği ve kanıt eşleştirme işlemleri Python ve SQLite içinde deterministik olarak yapılır. LLM rakam tahmin etmez; yalnızca doğrulanabilir kayıtları yorumlar.

## Hızlı Kurulum

**Önkoşullar:** Python 3.12+ ve [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/yasindev9/mergen.git
cd mergen
```

Tek komutla kurulum (tüm opsiyonel paketler dâhil: `parse-html`, `parse-pdf`, `parse-xlsx`, `parse-ocr`, `ml`):

- **Windows (PowerShell):**
  ```powershell
  .\install.ps1
  ```
- **macOS / Linux:**
  ```bash
  ./install.sh
  ```

Bu komut `mergen` aracını `uv tool` üzerinden sistem genelinde kullanılabilir hâle getirir.

### EVDS3 API Anahtarı (Önerilen)

> [!IMPORTANT]
> [TCMB EVDS3](https://evds3.tcmb.gov.tr/) üzerinden ücretsiz bir API anahtarı almak ~2 dakika sürer ve tüm piyasa/makro yeteneklerini açar: BIST 100 / BIST Tüm endeksleri, USD/EUR, gram altın, AOFM faiz oranları ve reel getiri hesaplamaları için `TÜFE 2025=100` verisi.

Repo kökündeki `.env.example` dosyasını `.env` olarak kopyalayıp anahtarınızı yazın:

```dotenv
TCMB_EVDS_API_KEY=evds_api_anahtariniz
```

*(Anahtar olmadan da TEFAS, KAP, SPK ve PPK veri kaynakları çalışır; yalnızca EVDS3 serileri atlanır.)*

### Arayüz Dili

Varsayılan arayüz dili İngilizcedir (`en`). Türkçeye tek komutla geçebilirsiniz (veri içeriği çevrilmez):

```bash
mergen language --set tr
```

### 10 Saniyede İnternetsiz Deneme

Gerçek veri indirmeden kurgusal/sentetik bir çalışma alanı oluşturup tüm CLI ve MCP akışını deneyebilirsiniz:

```bash
mergen demo --out ./demo_ws
mergen analyze DEMO1 --workspace ./demo_ws
mergen compare DEMO1 DEMO2 DEMOPP --workspace ./demo_ws
```

## CLI Kullanımı

Terminale tek başına `mergen` yazdığınızda etkileşimli `mergen>` kabuğu açılır; tüm komutları kategorize görmek için `mergen help` çalıştırabilirsiniz.

Örnek uçtan uca akış:

```bash
mergen init                         # workspace.db ve config.toml oluşturur
mergen sync 2026/01 --fund RBH      # Fon + piyasa verilerini çeker
mergen parse                        # Ham kayıtları işlenmiş grafa çevirir
mergen market --sync                # 14 EVDS3 serisi + TCMB PPK takvimi
mergen analyze RBH 6m               # 80 sütun özet, portföy değişimi, SPK/KAP olayları
mergen compare RBH IIH 6m           # 2 fon detaylı sepet benzerliği ve korelasyon
mergen compare RBH IIH MMH 6m       # 3+ fon ortak pencere kıyas matrisi
```

Diğer temel komutlar:

| Komut | Açıklama |
| :--- | :--- |
| `mergen funds` | İşlenmiş fonları ve kapsama aralıklarını listeler |
| `mergen import <adapter_id>` | `<workspace>/imports/<adapter_id>/` altındaki yerel dosyaları içe aktarır |
| `mergen review list\|approve\|reject\|alias\|unmerge` | Belirsiz varlık eşleşmelerini ve manuel ticker takma adlarını yönetir |
| `mergen clear [--parse \| --fund <CODE>]` | Veritabanını kısmen veya tamamen sıfırlar (yalnızca CLI) |
| `mergen language [--list] [--set tr\|en]` | Arayüz dilini değiştirir |
| `mergen shell` | Etkileşimli `mergen>` kabuğunu açar |
| `cls` | Etkileşimli kabukta terminal ekranını temizler (veritabanına dokunmaz) |

## MCP Sunucusu (AI Agent Entegrasyonu)

`mergen`, yerel `stdio` üzerinden iki modlu bir MCP sunucusu sağlar:

| Mod | Komut | Yetki ve Kapsam |
| :--- | :--- | :--- |
| **Salt okunur (varsayılan)** | `mergen mcp` | SQLite `mode=ro`, `PRAGMA query_only = ON`, ağ erişimi kapalı. **16 araştırma aracı** açıktır (senkronizasyonu terminalden elle yönetmek isteyenler için). |
| **Sınırlı yazma (önerilen)** | `mergen mcp --allow-write` | 16 okuma aracına ek olarak **5 kontrollü iş akışı aracı** açılır; günlük AI destekli araştırma için önerilen moddur. |
| **Yıkıcı işlemler** | *Yalnızca CLI* | `mergen clear` `--allow-write` açıkken bile **hiçbir zaman** MCP üzerinden sunulmaz. |

**Salt okunur araçlar (16):** `get_workspace_status`, `list_funds`, `search_entities`, `get_market_snapshot`, `get_holdings`, `get_series`, `diff_snapshots`, `get_metrics`, `compare_funds`, `compare_many`, `simulate_portfolio`, `get_entity_timeline`, `trace_connections`, `find_co_occurrences`, `get_evidence`, `list_review_items`.

**`--allow-write` ile eklenen araçlar (5):**
- `sync_fund` — tek fon, en fazla `366` gün, hız sınırlı (KAP ücret/ölçüt ve resmi BIST unvanları dâhil).
- `sync_market` — `tr_evds`, `tr_spk`, `tr_tcmb_ppk`, en fazla `366` gün (`TÜFE 2025=100` ve PPK takvimi dâhil).
- `parse_workspace` — çevrimdışı ham kayıt işleme.
- `import_file_drop` — yalnızca `<workspace>/imports/<adapter_id>/` diziniyle sınırlı (dizin dışına çıkış engelli).
- `manage_review` — geri alınabilir `scan`, `approve`, `reject`, `unmerge`, `alias` işlemleri.

### İstemci Yapılandırması

Herhangi bir dosya yolu girmeden tek komutla `mergen`'i MCP istemcinize kaydedebilirsiniz:

```bash
mergen mcp --setup antigravity --allow-write       # Antigravity (~/.gemini/config/mcp_config.json)
mergen mcp --setup claude --allow-write            # Claude Desktop
mergen mcp --setup cursor --allow-write            # Cursor (~/.cursor/mcp.json)
mergen mcp --setup windsurf --allow-write          # Windsurf (~/.codeium/windsurf/mcp_config.json)
claude mcp add mergen -- mergen mcp --allow-write  # Claude Code
```

`--setup`, mevcut tüm MCP sunucularını korur (düzenlemeden önce `.bak` yedeği alır). Salt okunur (`mode=ro`) mod için `--allow-write` bayrağını çıkarmanız yeterlidir.

Diğer MCP istemcileri için yapılandırma dosyasına bu bloğu elle ekleyebilirsiniz:

```json
{
  "mcpServers": {
    "mergen": {
      "command": "mergen",
      "args": ["mcp", "--allow-write"]
    }
  }
}
```

AI agentlar için önerilen araştırma ve güvenlik kuralları [AGENTS.md](AGENTS.md) dosyasında yer alır.

## Desteklenen Piyasalar ve Veri Kaynakları

- **Yerleşik piyasa:** **Türkiye (`tr_*`)** — TEFAS, KAP, SPK ve TCMB (EVDS3 ve PPK) veri kaynağı modülleri hazır olarak gelir.
- **Genişletilebilir mimari:** Veri çekme katmanı, ISIN tabanlı SQLite çekirdeğinin üzerinde modüler kaynak yapısıyla (`src/mergen/adapters/<market>/`) ayrılmıştır; yeni veri kaynağı modülleri geliştirilerek farklı piyasalara destek eklenebilir.

| Kaynak Kodu | Kaynak / İçerik |
| :--- | :--- |
| `tr_tefas` | TEFAS günlük birim pay fiyatı, fon büyüklüğü (AUM), yatırımcı sayısı ve varlık dağılımı |
| `tr_kap` | KAP Portföy Dağılım Raporları (dijital PDF + taranmış PDF için yerel RapidOCR) ve fon yönetim ücreti / karşılaştırma ölçütü |
| `tr_kap_oda` | KAP Özel Durum Açıklamaları ve resmi BIST şirket unvanları |
| `tr_spk` | SPK haftalık bültenleri (karar, İPC/tedbir ve matematiksel olarak doğrulanan yapılandırılmış tablolar) |
| `tr_evds` | TCMB EVDS3 — 14 seri (BIST 100/Tüm, USD/EUR, gram altın, AOFM, `TÜFE 2025=100` vb.) |
| `tr_tcmb_ppk` | TCMB Para Politikası Kurulu (PPK) karar ve toplantı özeti takvimi |
| `file_drop` | Kullanıcının yerel `<workspace>/imports/<adapter_id>/` klasörüne bıraktığı CSV/JSON/XLSX dosyaları |

## Tasarım İlkeleri ve Sınırlar

- **3 tarih modeli:** Her gözlem ve olayda `effective_date` (geçerlilik), `published_at` (yayınlanma) ve `fetched_at` (çekilme) ayrı tutulur. Tarihsel sorgular varsayılan olarak `published_at <= as_of` filtresi uygular.
- **Kaynak öncelik sırası:** Çakışan varlık/veri kayıtlarında `manual_review > tr_kap_oda > digital/pdfplumber > rapidocr` hiyerarşisi korunur.
- **Bilerek yapmadıkları:** `mergen` yatırım tavsiyesi, al/sat sinyali, nokta fiyat tahmini, risk puanı veya nedensellik suçlaması üretmez; ayrıca lisans gerektiren hisse bazlı anlık/gün sonu fiyat verisi çekmez.

## Geliştirme

```bash
uv sync --locked --extra dev --extra parse-html --extra parse-pdf --extra parse-xlsx --extra parse-ocr --extra ml
uv run ruff check src tests
uv run mypy src
uv run pytest -q
```

## Lisans, Ticari Kullanım ve Yasal Uyarı

- **Lisans:** `mergen`, [GNU AGPL v3.0](LICENSE) altında lisanslanmıştır. Bireysel kullanım, inceleme, yerel çalıştırma ve açık kaynak geliştirme tamamen serbesttir. Kod değiştirilip ağ üzerinden bir hizmet (SaaS / web uygulaması) olarak sunulursa, yapılan değişikliklerin de AGPL-3.0 altında paylaşılması gerekir.
- **Ticari Lisans ve İş Birliği:** AGPL-3.0 gereksinimlerinin uygun olmadığı kurumsal kullanımlar, kapalı kaynak entegrasyonlar veya özel lisanslama talepleri için görüşmeye açığım. GitHub üzerinden ([yasindev9/mergen](https://github.com/yasindev9/mergen)) veya [ydurak328@gmail.com](mailto:ydurak328@gmail.com) adresinden iletişime geçebilirsiniz.
- **İlgili Dokümanlar:**
  - Tam lisans metni: [LICENSE](LICENSE) (GNU AGPL v3.0)
  - Katkı rehberi ve telif/CLA koşulları: [CONTRIBUTING.md](CONTRIBUTING.md)
  - Güvenlik modeli ve MCP sınırları: [SECURITY.md](SECURITY.md)
  - AI agent kullanım kuralları: [AGENTS.md](AGENTS.md)
- **Yasal Uyarı:** `mergen` yalnızca kamuya açık kaynaklardan derlenen verileri ve deterministik sayısal özetleri sunar; SPK mevzuatı kapsamında yatırım danışmanlığı veya yatırım tavsiyesi niteliği taşımaz. Üçüncü taraf veri kaynaklarının (TEFAS, KAP, SPK, TCMB) kullanım koşullarına uymak kullanıcının sorumluluğundadır.

**Yasin Durak** · [github.com/yasindev9/mergen](https://github.com/yasindev9/mergen) · [ydurak328@gmail.com](mailto:ydurak328@gmail.com)
