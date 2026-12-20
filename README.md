# LifeHelm-AY — RTLS Maden Takip Sistemi

Yer altı maden sahalarında kask/kişi konumunu gerçek zamanlı izlemek için **ESP32 / ESP-NOW** tabanlı RTLS (Real-Time Location System) firmware'i, çok atlamalı mesh relay ve Python köprüsü.

## Bileşenler

| Klasör | İçerik |
| --- | --- |
| `firmware/merkez` | Yüzeydeki merkez düğüm: anchor'lardan gelen raporları seri porttan köprüye aktarır, heartbeat yayınlar |
| `firmware/sabit` | Sabit anchor'lar: kasklardan gelen sinyalleri dinler, gerektiğinde relay eder |
| `firmware/kask` | Kask etiketi: periyodik sinyal yayar |
| `bridge/` | `rtls_bridge.py` (seri port → API/GUI), `p2p_rtls_gui.py` (masaüstü izleme arayüzü), `anchor_config.json` |
| `manifest.json`, `sw.js`, `icon.svg` | Bridge arayüzünün PWA dosyaları |

## Mesh relay nasıl çalışır?

Merkezden uzak anchor'lar da veri gönderebilir:

1. **Merkez**, her 2 saniyede `tur=5` heartbeat yayınlar.
2. **Merkezi duyan anchor**, `tur=6` HEARD mesajı yayınlar ("Merkezi duydum, RSSI: -72").
3. **Duymayan anchor**, HEARD mesajlarını toplar ve en iyi duyanı seçer.
4. **Kask verisi alan anchor:** merkezi duyuyorsa direkt rapor, duymuyorsa en yakın anchor'a `tur=7` relay paketi gönderir.
5. **Relay alan anchor:** merkezi duyuyorsa rapora çevirip iletir, değilse atlama sayısını artırıp tekrar relay eder.

**Döngü önleme:** her anchor son 32 relay ID'sini ring buffer'da tutar; aynı ID tekrar gelirse atlanır. Maksimum 5 atlama; rapor paketleri (`tur=3`) asla forward edilmez.

| Parametre | Değer |
| --- | --- |
| Heartbeat aralığı | 2 saniye |
| HEARD yayını | 3 saniye |
| Heartbeat timeout | 12 saniye |
| Maksimum atlama | 5 |
| Relay buffer | 32 ID |
| HEARD tablosu | 10 kayıt, 10 sn timeout |

Ayrıntılı yerleşim stratejisi ve sınırlamalar için [`KULLANIM.md`](KULLANIM.md) dosyasına bakın.

## Bridge / GUI

Bridge ve GUI tarafında değişiklik gerekmez: merkez yine `D:...` formatında seri porta veri döker. `D:` satırındaki `anchor_mac` alanı, kaskı asıl gören anchor'ın MAC'ini gösterir (relay üzerinden gelse bile).

## Sınırlamalar

- 5 atlama üzeri paketler kaybolur.
- Kötü RSSI ile çalışan link'ler paket düşürebilir.
- Her anchor ~3 saniyede bir HEARD yayını yapar (30 anchor için ~10 HEARD/sn, önemsiz).

## Lisans

MIT — bkz. [`LICENSE`](LICENSE).
