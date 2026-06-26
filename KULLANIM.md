# RTLS Maden Takip Sistemi — Mesh Relay Kılavuzu

## Yeni: Mesh Relay (Zincirleme İletim)

Artık merkeze uzak anchor'lar da veri gönderebiliyor.

### Nasıl Çalışır?

```
Merkez ──heartbeat──► Ank1 ──HEARD──► Ank2 ──HEARD──► Ank3
                         │               │               │
Kask ──sinyal──► Ank1 ──┘ direkt rapor
Kask ──sinyal──► Ank2 ──(relay)──► Ank1 ──► Merkez
Kask ──sinyal──► Ank3 ──(relay)──► Ank2 ──(relay)──► Ank1 ──► Merkez
```

1. **Merkez** → her 2 saniyede bir `tur=5` heartbeat yayınlar
2. **Merkezi duyan anchor** → `tur=6` HEARD mesajı yayınlar: "Ben merkezi duydum, RSSI: -72"
3. **Duymayan anchor** → HEARD mesajlarını toplar, en iyi duyanı seçer
4. **Kask verisi alan anchor:**
   - Merkezi duyuyorsa → direkt rapor olarak merkeze
   - Duymuyorsa → `tur=7` relay paketi olarak en yakın anchor'a
5. **Relay alan anchor:**
   - Merkezi duyuyorsa → rapora çevirip merkeze
   - Duymuyorsa → atlama sayısını artırıp tekrar relay

### Loop Önleme

- Her anchor son **32 relay ID**'sini ring buffer'da tutar
- Aynı ID tekrar gelirse sessizce atlanır
- Maksimum **5 atlama** — daha fazlası otomatik drop
- Rapor paketleri (tur=3) asla forward edilmez

### Teknik Detaylar

| Parametre | Değer |
|-----------|-------|
| Heartbeat aralığı | 2 saniye |
| HEARD yayını | 3 saniye |
| Heartbeat timeout | 12 saniye |
| Max atlama | 5 |
| Relay buffer | 32 ID |
| HEARD tablosu | 10 kayıt, 10sn timeout |

### Anchor Yerleşim Stratejisi

```
         [MERKEZ] (yüzey)
         /    |     \
    Ank1    Ank2    Ank3  (yakın, direkt duyar)
     |       |       |
    Ank4    Ank5    Ank6  (orta, 1 atlama)
     |       |       |
    Ank7    Ank8    Ank9  (derin, 2 atlama)
```

Her anchor'ın merkeze olan RSSI'sine göre otomatik mesh oluşur.
Anchor'ları sıralı yerleştirmek zorunda değilsin — ESP-NOW mesafesi yettiği sürece çalışır.

### Bridge / GUI

Bridge ve GUI'de hiçbir değişiklik gerekmez. Merkez hala aynı `D:...` formatında seri porta veri döker.
Sadece `D:` satırındaki `anchor_mac` alanı, kaskı asıl gören anchor'ın MAC'ini gösterir (relay üzerinden gelse bile).

### Sınırlamalar

- 5 atlama üzeri paketler kaybolur
- Kötü RSSI ile çalışan link'ler paket düşürebilir
- Her anchor ~3sn'de bir HEARD yayını yaparak küçük bir trafik oluşturur (30 anchor için ~10 HEARD/sn, önemsiz)
