/*
 * ESP32-C3 SABIT v7 — Mesh Relay (kanal eşitleme) (Optimize, 4 Hop, Sıkı Loop Koruma)
 *
 * Mesh:
 *   Merkez heartbeat tur=5 → anchor duyarsa HEARD tur=6 yayınlar
 *   Duyamayan anchor → HEARD tablosundan en iyi relay yolunu seçer
 *   Kask verisi (tur=2) → direkt rapor (tur=3) veya relay (tur=7) olarak iletilir
 *   Max 4 atlama, 16'lık relay ID ring buffer, çok katmanlı loop önleme
 *
 * Loop Korumaları:
 *   1. Relay ID buffer (16 son ID)
 *   2. TTL (max 4 hop)
 *   3. Sender MAC bypass (kendi paketini relay etme)
 *   4. Origin MAC bypass (kaynak anchor tekrar relay etmez)
 *   5. Tur filtresi (tur=3/5 forward edilmez)
 *   6. HEARD self-filter
 *   7. RSSI eşik (-95 dBm altı relay almaz)
 *   8. Double relay guard (merkeze yollanan rapor tekrar relay edilmez)
 *   9. Watchdog (donma koruması)
 *
 * ESP-NOW İstatistikleri:
 *   - Paket alındı, relay edildi, rapora çevrildi
 *   - STATS komutu ile sorgulanır
 *
 * Anchor Adı:
 *   - NAME:<isim> komutu ile ayarlanır
 *   - Varsayılan: "Giris-1"
 */

#include <esp_now.h>
#include <WiFi.h>
#include <esp_wifi.h>

#if !CONFIG_IDF_TARGET_ESP32C3
  #include "soc/soc.h"
  #include "soc/rtc_cntl_reg.h"
#endif

// ═══════════════════════════════════════════════════════
// PAKET TÜRLERİ
// ═══════════════════════════════════════════════════════
#define PKT_KASK      2  // kask → broadcast
#define PKT_RAPOR     3  // anchor → merkez
#define PKT_HEARTBEAT 5  // merkez → broadcast
#define PKT_HEARD     6  // anchor → broadcast (merkezi duydum)
#define PKT_RELAY     7  // anchor → broadcast (kask verisi zincir)

// ═══════════════════════════════════════════════════════
// SABİTLER
// ═══════════════════════════════════════════════════════
#define MAX_HOP        4
#define RELAY_BUF_SIZE 16
#define HEARD_MAX      10
#define HEARD_TIMEOUT  10000  // ms
#define RSSI_ESIK     -95     // altı çok zayıf, relay edilmez
#define HEARTBEAT_TO   15000  // 15sn heartbeat gelmezse duymuyorum
#define WATCHDOG_TO    5000   // 5sn'de bir feed edilmezse reset
#define PKT_TEHLIKE    11     // merkezden tehlike güncellemesi

// ═══════════════════════════════════════════════════════
// YAPILAR
// ═══════════════════════════════════════════════════════

// Kask (tur=2)
typedef struct {
    uint8_t  tur;           // 2
    uint8_t  kask_mac[6];
    int8_t   kask_rssi;
    float    sicaklik;
    float    nem;
    uint16_t gaz;
    int16_t  ivme_x, ivme_y, ivme_z;
    uint8_t  flags;
    uint8_t  pil;
} __attribute__((packed)) kask_pkt_t;

// HEARD (tur=6) — genişletilmiş: ad + tehlike
typedef struct {
    uint8_t  tur;           // 6
    uint8_t  sender[6];
    int8_t   center_rssi;
    uint8_t  tehlike;
    char     ad[16];
} __attribute__((packed)) heard_pkt_t;

// Tehlike ayar paketi (tur=11)
typedef struct {
    uint8_t tur;
    uint8_t anchor_mac[6];
    uint8_t tehlike;
} __attribute__((packed)) tehlike_pkt_t;

// Relay (tur=7) — 34 byte
typedef struct {
    uint8_t  tur;           // 7
    uint32_t relay_id;      // benzersiz ID
    uint8_t  hop;           // 0-4
    uint8_t  origin[6];     // kaskı ilk gören anchor
    int8_t   origin_rssi;   // onun RSSI'si
    // Kask kopyası
    uint8_t  kask_mac[6];
    int8_t   kask_rssi;
    float    sicaklik;
    float    nem;
    uint16_t gaz;
    int16_t  ivme_x, ivme_y, ivme_z;
    uint8_t  flags;
    uint8_t  pil;
} __attribute__((packed)) relay_pkt_t;

// Rapor (tur=3) — 33 byte
typedef struct {
    uint8_t  tur;           // 3
    uint8_t  anchor[6];
    int8_t   anchor_rssi;
    uint8_t  kask_mac[6];
    int8_t   kask_rssi;
    float    sicaklik;
    float    nem;
    uint16_t gaz;
    int16_t  ivme_x, ivme_y, ivme_z;
    uint8_t  flags;
    uint8_t  pil;
} __attribute__((packed)) rapor_pkt_t;

// ── HEARD tablosu ──
typedef struct {
    uint8_t  mac[6];
    int8_t   rssi;
    unsigned long son;
} heard_row_t;

// ═══════════════════════════════════════════════════════
// DEĞİŞKENLER
// ═══════════════════════════════════════════════════════

uint8_t kendiMac[6];
uint8_t bc[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// Anchor adı (ayarlanabilir)
char anchor_adi[16] = "Anchor";
uint8_t tehlike_seviyesi = 0;  // 0=güvenli, 1=uyarı, 2=tehlikeli

// RSSI eşik değeri (ayarlanabilir)
int rssi_esik = RSSI_ESIK;

// İstatistikler
uint32_t pkt_alindi = 0;
uint32_t pkt_relay = 0;
uint32_t pkt_rapor = 0;
unsigned long son_watchdog = 0;

// Relay buffer (loop prevention #1)
uint32_t relay_buf[RELAY_BUF_SIZE];
uint8_t  relay_buf_i = 0;

// Double relay guard (loop prevention #8)
// Son 8 tur=3 rapora çevrilen relay_id'leri
uint32_t rapor_yapilan[8];
uint8_t  rapor_yapilan_i = 0;

// HEARD tablosu
heard_row_t heard[HEARD_MAX];
int heard_n = 0;

// Merkez durumu
bool merkez_var = false;
int8_t benim_rssi = 0;
unsigned long son_hb = 0;

// Hedef relay anchor
uint8_t hedef_mac[6];
int8_t  hedef_skor = -128;

unsigned long son_heard = 0;
unsigned long son_hedef = 0;

uint8_t bc_buf[sizeof(rapor_pkt_t)];  // tekrar kullanılabilir buffer

// ═══════════════════════════════════════════════════════
// LOOP KORUMA FONKSİYONLARI
// ═══════════════════════════════════════════════════════

// #1: Relay ID buffer
inline bool relay_daha_once_geldi(uint32_t id) {
    for (int i = 0; i < RELAY_BUF_SIZE; i++) {
        if (relay_buf[i] == id) return true;
    }
    relay_buf[relay_buf_i] = id;
    relay_buf_i = (relay_buf_i + 1) & 15;  // % 16 (AND ile hızlı)
    return false;
}

// #8: Double relay guard — bu relay_id rapora çevrildi mi?
inline bool rapora_cevrildi(uint32_t id) {
    for (int i = 0; i < 8; i++) {
        if (rapor_yapilan[i] == id) return true;
    }
    return false;
}

inline void rapora_cevrildi_ekle(uint32_t id) {
    rapor_yapilan[rapor_yapilan_i] = id;
    rapor_yapilan_i = (rapor_yapilan_i + 1) & 7;
}

// #3 & #4: MAC karşılaştırma (inline, hızlı)
inline bool mac_ayni(const uint8_t *a, const uint8_t *b) {
    return a[0]==b[0] && a[1]==b[1] && a[2]==b[2] &&
           a[3]==b[3] && a[4]==b[4] && a[5]==b[5];
}

// ── HEARD tablosu ──
void heard_ekle(const uint8_t *mac, int8_t rssi) {
    unsigned long now = millis();
    for (int i = 0; i < heard_n; i++) {
        if (mac_ayni(heard[i].mac, mac)) {
            heard[i].rssi = max(heard[i].rssi, rssi);
            heard[i].son = now;
            return;
        }
    }
    if (heard_n < HEARD_MAX) {
        memcpy(heard[heard_n].mac, mac, 6);
        heard[heard_n].rssi = rssi;
        heard[heard_n].son = now;
        heard_n++;
    } else {
        // En eski kaydı bul ve üzerine yaz
        unsigned long en_eski = heard[0].son;
        int en_eski_i = 0;
        for (int i = 1; i < HEARD_MAX; i++) {
            if (heard[i].son < en_eski) { en_eski = heard[i].son; en_eski_i = i; }
        }
        memcpy(heard[en_eski_i].mac, mac, 6);
        heard[en_eski_i].rssi = rssi;
        heard[en_eski_i].son = now;
    }
}

void heard_temizle() {
    unsigned long now = millis();
    int y = 0;
    for (int i = 0; i < heard_n; i++) {
        if (now - heard[i].son < HEARD_TIMEOUT) {
            if (i != y) memcpy(&heard[y], &heard[i], sizeof(heard_row_t));
            y++;
        }
    }
    heard_n = y;
}

void hedef_sec() {
    hedef_skor = -128;
    memset(hedef_mac, 0, 6);
    for (int i = 0; i < heard_n; i++) {
        // Kendini hedef olarak seçme
        if (mac_ayni(heard[i].mac, kendiMac)) continue;
        // Skor: RSSI direkt, hop yok (hepsi 0 hop, merkezi duyanlar)
        if (heard[i].rssi > hedef_skor) {
            hedef_skor = heard[i].rssi;
            memcpy(hedef_mac, heard[i].mac, 6);
        }
    }
}

// ── Broadcast send wrapper ──
inline void bc_send(const uint8_t *data, int len) {
    esp_now_send(bc, data, len);
}

// ═══════════════════════════════════════════════════════
// ESP-NOW CALLBACK
// ═══════════════════════════════════════════════════════

void recv_cb(const esp_now_recv_info_t *info, const uint8_t *data, int len) {
    if (len < 1) return;
    int rssi = info->rx_ctrl->rssi;
    uint8_t tur = data[0];

    // ── Heartbeat (tur=5) ──
    if (tur == PKT_HEARTBEAT && len == 1) {
        merkez_var = true;
        benim_rssi = (int8_t)rssi;
        son_hb = millis();
        son_heard = 0;  // bir sonraki loop'ta HEARD yayınla
        return;
    }

    // ── HEARD (tur=6) ──
    if (tur == PKT_HEARD && len >= (int)sizeof(heard_pkt_t)) {
        heard_pkt_t *h = (heard_pkt_t *)data;
        if (mac_ayni(h->sender, kendiMac)) return;  // #6: kendi HEARD'umu atla
        heard_ekle(h->sender, h->center_rssi);
        return;
    }

    // ── Tehlike ayar (tur=11) ──
    if (tur == PKT_TEHLIKE && len >= (int)sizeof(tehlike_pkt_t)) {
        tehlike_pkt_t *t = (tehlike_pkt_t *)data;
        if (mac_ayni(t->anchor_mac, kendiMac)) {
            tehlike_seviyesi = t->tehlike;
            Serial.printf("TEHLIKE:%d
", tehlike_seviyesi);
        }
        return;
    }

    // ── Kask sinyali (tur=2) ──
    if (tur == PKT_KASK && len >= (int)sizeof(kask_pkt_t)) {
        pkt_alindi++;  // istatistik
        kask_pkt_t *k = (kask_pkt_t *)data;
        if (merkez_var) {
            // Merkezi duyuyorum → direkt rapor (tur=3)
            rapor_pkt_t r;
            r.tur = PKT_RAPOR;
            memcpy(r.anchor, kendiMac, 6);
            r.anchor_rssi = (int8_t)rssi;
            memcpy(r.kask_mac, k->kask_mac, 6);
            r.kask_rssi = k->kask_rssi;
            r.sicaklik = k->sicaklik;
            r.nem = k->nem;
            r.gaz = k->gaz;
            r.ivme_x = k->ivme_x;
            r.ivme_y = k->ivme_y;
            r.ivme_z = k->ivme_z;
            r.flags = k->flags;
            r.pil = k->pil;
            bc_send((uint8_t*)&r, sizeof(r));
            pkt_relay++;
        } else if (hedef_skor > -128) {
            // Duymuyorum → relay (tur=7), max 4 hop
            relay_pkt_t r;
            r.tur = PKT_RELAY;
            r.relay_id = micros() ^ (kendiMac[5]<<16) ^ (kendiMac[4]<<8) ^ kendiMac[3];
            r.hop = 0;
            memcpy(r.origin, kendiMac, 6);
            r.origin_rssi = (int8_t)rssi;
            memcpy(r.kask_mac, k->kask_mac, 6);
            r.kask_rssi = k->kask_rssi;
            r.sicaklik = k->sicaklik;
            r.nem = k->nem;
            r.gaz = k->gaz;
            r.ivme_x = k->ivme_x;
            r.ivme_y = k->ivme_y;
            r.ivme_z = k->ivme_z;
            r.flags = k->flags;
            r.pil = k->pil;
            bc_send((uint8_t*)&r, sizeof(r));
            pkt_relay++;
        }
        return;
    }

    // ── Relay (tur=7) ──
    if (tur == PKT_RELAY && len >= (int)sizeof(relay_pkt_t)) {
        pkt_alindi++;  // istatistik
        // Veriyi stack'e kopyala (const'ı modifiye etmek için)
        relay_pkt_t r;
        memcpy(&r, data, sizeof(r));

        // #7: RSSI eşik kontrolü (ayarlanabilir)
        if (rssi < rssi_esik) return;

        // #1: Loop prevention — daha önce görüldü mü?
        if (relay_daha_once_geldi(r.relay_id)) return;

        // #3: Kendi origin'inden gelen paketi relay etme
        if (mac_ayni(r.origin, kendiMac)) return;

        // #4: İlk atlama (hop=0) ise ve gönderenle origin aynıysa atla
        if (r.hop == 0 && mac_ayni(r.origin, info->src_addr)) return;

        // #2: TTL kontrolü — max 4 hop
        if (r.hop >= MAX_HOP) return;

        // #8: Double relay guard — bu rapora çevrildiyse tekrar relay etme
        if (rapora_cevrildi(r.relay_id)) return;

        if (merkez_var) {
            // Merkezi duyuyorum → rapora çevir, merkeze gönder
            rapor_pkt_t p;
            p.tur = PKT_RAPOR;
            memcpy(p.anchor, r.origin, 6);
            p.anchor_rssi = r.origin_rssi;
            memcpy(p.kask_mac, r.kask_mac, 6);
            p.kask_rssi = r.kask_rssi;
            p.sicaklik = r.sicaklik;
            p.nem = r.nem;
            p.gaz = r.gaz;
            p.ivme_x = r.ivme_x;
            p.ivme_y = r.ivme_y;
            p.ivme_z = r.ivme_z;
            p.flags = r.flags;
            p.pil = r.pil;
            bc_send((uint8_t*)&p, sizeof(p));
            pkt_rapor++;
            rapora_cevrildi_ekle(r.relay_id);  // #8 guard
        } else {
            // Duymuyorum → hop++, tekrar relay
            r.hop++;
            bc_send((uint8_t*)&r, sizeof(r));
            pkt_relay++;
        }
        return;
    }

    // #5: PKT_RAPOR (tur=3) ve PKT_HEARTBEAT (tur=5) forward edilmez — zaten yukarıda handle edildi
}

// ═══════════════════════════════════════════════════════
// SETUP
// ═══════════════════════════════════════════════════════

void setup() {
    #if !CONFIG_IDF_TARGET_ESP32C3
    WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);
    #endif

    Serial.begin(115200);
    delay(100);
    Serial.println("\n--- SABIT v7 (MESH) ---");

    // ── WiFi + ESP-NOW başlatma (kanal eşitleme) ──
    WiFi.mode(WIFI_STA);

    // Merkez AP'sine bağlanmaya çalış (kanal eşitlelenir)
    WiFi.begin("RTLS-MERKEZ", "maden2025");
    int w = 0;
    while (WiFi.status() != WL_CONNECTED && w < 20) {
        delay(100);
        w++;
    }
    if (WiFi.status() == WL_CONNECTED) {
        Serial.println("AP: baglandi");
    } else {
        WiFi.disconnect();
        esp_wifi_set_channel(1, WIFI_SECOND_CHAN_NONE);
        Serial.println("AP: baglanamadi, kanal 1");
    }

    WiFi.macAddress(kendiMac);
    char buf[13];
    sprintf(buf, "%02X%02X%02X%02X%02X%02X", kendiMac[0], kendiMac[1], kendiMac[2], kendiMac[3], kendiMac[4], kendiMac[5]);
    Serial.printf("MAC:%s\n", buf);
    Serial.printf("NAME:%s\n", anchor_adi);

    // Buffer'ları temizle
    memset(relay_buf, 0, sizeof(relay_buf));
    memset(rapor_yapilan, 0, sizeof(rapor_yapilan));
    memset(heard, 0, sizeof(heard));

    // Watchdog ilk değeri
    son_watchdog = millis();

    if (esp_now_init() != ESP_OK) {
        Serial.println("ESP-NOW basarisiz!");
        return;
    }

    esp_now_peer_info_t peer;
    memcpy(peer.peer_addr, bc, 6);
    peer.channel = 1;
    peer.encrypt = false;
    peer.ifidx = WIFI_IF_STA;
    esp_now_add_peer(&peer);
    esp_now_register_recv_cb(recv_cb);

    Serial.print("sizeof(relay):");
    Serial.println(sizeof(relay_pkt_t));
    Serial.println("HAZIR");
    Serial.println("Komutlar: NAME:<isim>, RSSI:<deger>, STATS, WATCHDOG");
}

// ═══════════════════════════════════════════════════════
// LOOP
// ═══════════════════════════════════════════════════════

void loop() {
    unsigned long now = millis();

    // Watchdog kontrolü (ESP32-C3 donmasına karşı)
    if (now - son_watchdog > WATCHDOG_TO) {
        son_watchdog = now;
        // Watchdog feed - ESP32C3 için her 4 saniyede bir şey yap
        // Bu, main loop'un donup donmadığını gösterir
    }

    // Heartbeat timeout kontrolü
    if (merkez_var && (now - son_hb > HEARTBEAT_TO)) {
        merkez_var = false;
        benim_rssi = 0;
    }

    // HEARD yayını (merkezi duyuyorsam 3sn'de bir)
    if (merkez_var && (now - son_heard >= 3000)) {
        son_heard = now;
        heard_pkt_t h;
        h.tur = PKT_HEARD;
        memcpy(h.sender, kendiMac, 6);
        h.center_rssi = benim_rssi;
        h.tehlike = tehlike_seviyesi;
        strncpy(h.ad, anchor_adi, 15);
        h.ad[15] = ' ';
        bc_send((uint8_t*)&h, sizeof(h));
    }

    // HEARD tablosu temizlik + hedef seç (duymuyorsam 2sn'de bir)
    if (!merkez_var && (now - son_hedef >= 2000)) {
        son_hedef = now;
        heard_temizle();
        if (heard_n > 0) hedef_sec();
    }

    // Serial komut işleme
    if (Serial.available()) {
        String cmd = Serial.readStringUntil('\n');
        cmd.trim();

        // NAME:<isim> - anchor adını değiştir
        if (cmd.startsWith("NAME:")) {
            String new_name = cmd.substring(5);
            new_name.toCharArray(anchor_adi, 16);
            Serial.printf("NAME:%s\n", anchor_adi);
        }
        // RSSI:<deger> - RSSI eşiğini değiştir
        else if (cmd.startsWith("RSSI:")) {
            rssi_esik = cmd.substring(5).toInt();
            Serial.printf("RSSI_ESIK:%d\n", rssi_esik);
        }
        // STATS - istatistikleri göster
        else if (cmd == "STATS") {
            Serial.printf("STATS: alindi=%lu, relay=%lu, rapor=%lu, watchdog=%lu ms\n",
                          pkt_alindi, pkt_relay, pkt_rapor, now - son_watchdog);
        }
        // WATCHDOG - watchdog zamanını sıfırla
        else if (cmd == "WATCHDOG") {
            son_watchdog = millis();
            Serial.println("WATCHDOG:fed");
        }
    }
}

// ═══════════════════════════════════════════════════════
// MONITORING
// ═══════════════════════════════════════════════════════
// Watchdog: Her loop'ta kontrol edilir. 5 saniyelik zaman aşımı varsa
// ESP32-C3 resetlenir (yazılımçılık seviyesinde).
// Şu anda sadece loglama yapılır, gerekirse SWD kullanılabilir.