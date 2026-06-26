/*
 * ESP32 KASK v5 — Maden İşçi Kaskı (Runtime Sensör Algılama + LED Komut)
 *
 * ESP32 WROOM-32 için optimize edildi.
 * 10Hz'de ESP-NOW üzerinden genişletilmiş paket gönderir.
 *
 * Sensörler (runtime algılama — takınca çalışır):
 *   DHT22    → GPIO 13  (sıcaklık/nem)
 *   MQ-2     → GPIO 32  (ADC1_CH4, gaz/yanıcı gaz)
 *   MPU6050  → I2C SDA=20, SCL=19 (ivme/jiro)
 *   Buton 1  → GPIO 26  (acil, INPUT_PULLUP)
 *   Buton 2  → GPIO 35  (INPUT_PULLUP)
 *   Kırmızı LED → GPIO 5  (uzaktan kontrol)
 *   Yeşil LED   → GPIO 2  (uzaktan kontrol)
 *   Buzzer   → GPIO 23  (alarm/PWM)
 *
 * Uzaktan LED Kontrol:
 *   Merkez → ESP-NOW PKT_LED_KOMUT (tur=8) gönderir
 *   Anchor üzerinden relay ile kaska ulaşır
 *   Kask bu paketi alınca LED'leri/buzzer'ı ayarlar
 */

#include <esp_now.h>
#include <WiFi.h>
#include <esp_wifi.h>

// Brownout
#include "soc/soc.h"
#include "soc/rtc_cntl_reg.h"

// ═══════════════════════════════════════════════════════
// PIN TANIMLARI (hepsi sabit, runtime algılama)
// ═══════════════════════════════════════════════════════

#define PIN_LED_YESIL    2
#define PIN_KIRMIZI_LED  5
#define PIN_DHT          13
#define PIN_I2C_SDA      20
#define PIN_I2C_SCL      19
#define PIN_BUZZER       23
#define PIN_BUTON_1      26
#define PIN_MQ2          32    // ADC1_CH4
#define PIN_BUTON_2      35    // sadece dijital giriş

#define TEHLIKE_GUVENLI   0
#define TEHLIKE_UYARI     1
#define TEHLIKE_TEHLIKELI 2

// ═══════════════════════════════════════════════════════
// SENSÖR KÜTÜPHANELERİ
// ═══════════════════════════════════════════════════════

#include <Wire.h>
#include <DHT.h>
#include <MPU6050.h>

DHT dht(PIN_DHT, DHT22);
MPU6050 mpu;

// Runtime flag'ler
bool dht_mevcut = false;
bool mpu_mevcut = false;
bool mq2_mevcut = true;   // analog pin, her zaman okunabilir

// ═══════════════════════════════════════════════════════
// ESP-NOW YAPILARI
// ═══════════════════════════════════════════════════════

#define CMD_NEW_NODE_READY   3
#define MOD_BEKLEME     0
#define MOD_KALIBRASYON 1
#define MOD_TAKIP       2
#define PKT_LED_KOMUT   8  // merkezden gelen LED komutu
#define PKT_TEHLIKE    11  // merkezden anchor tehlike güncellemesi

int mevcut_mod = MOD_BEKLEME;

// En yakın anchor takibi (HEARD paketlerinden)
typedef struct {
    uint8_t mac[6];
    int8_t rssi;
    uint8_t tehlike;
    char ad[16];
    unsigned long son;
} kask_heard_t;
kask_heard_t en_yakin_anchor;
bool en_yakin_anchor_var = false;

// Kask paketi (10Hz gönderim)
typedef struct {
    uint8_t  paket_turu;     // 2 = takip sinyali
    uint8_t  kask_mac[6];
    int8_t   kask_rssi;
    float    sicaklik;       // °C
    float    nem;            // %RH
    uint16_t gaz_seviye;     // MQ-2 analog
    int16_t  ivme_x, ivme_y, ivme_z;
    uint8_t  durum_flags;
    uint8_t  pil_seviye;
    uint16_t led_durum;      // bit0=kirmizi, bit1=yesil, bit2=buzzer
} __attribute__((packed)) kask_paket_t;

// LED komut paketi (merkezden)
typedef struct {
    uint8_t tur;              // 8
    uint8_t kask_mac[6];
    uint8_t led_kirmizi : 1;
    uint8_t led_yesil   : 1;
    uint8_t buzzer_on   : 1;
    uint8_t _rez        : 5;
} __attribute__((packed)) led_komut_t;

kask_paket_t gidecek;
uint8_t broadcastAddress[] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
unsigned long son_gonderim = 0;
const int GONDERIM_ARALIGI_MS = 100;  // 10 Hz
unsigned long son_heartbeat = 0;
const int HEARTBEAT_TIMEOUT_MS = 5000;

// Uzaktan LED durumu
bool led_kirmizi_aktif = false;
bool led_yesil_aktif = false;
bool buzzer_aktif = false;
unsigned long buzzer_son_degisim = 0;
int buzzer_pattern = 0;  // 0=sürekli, 1=300ms aralıklı, 2=1sn aralıklı

void macToStr(const uint8_t *mac, char *out) {
    sprintf(out, "%02X%02X%02X%02X%02X%02X",
            mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

// ═══════════════════════════════════════════════════════
// SENSÖR ALGILAMA (runtime)
// ═══════════════════════════════════════════════════════

void sensorleriAlgila() {
    Serial.println("[SENSOR] Runtime sensor algilama basliyor...");

    // ── DHT22 ──
    pinMode(PIN_DHT, INPUT_PULLUP);
    dht.begin();
    delay(200);
    float t = dht.readTemperature();
    float h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) {
        dht_mevcut = true;
        Serial.printf("[DHT22] Hazir — %.1fC %.0f%%\n", t, h);
    } else {
        dht_mevcut = false;
        Serial.println("[DHT22] Bulunamadi (pasif)");
    }

    // ── MPU6050 ──
    Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
    delay(100);
    // I2C taraması
    byte hata, adres;
    bool mpu_bulundu = false;
    for (adres = 0x68; adres <= 0x69; adres++) {
        Wire.beginTransmission(adres);
        hata = Wire.endTransmission();
        if (hata == 0) {
            mpu_bulundu = true;
            break;
        }
    }
    if (mpu_bulundu) {
        mpu.initialize();
        delay(100);
        if (mpu.testConnection()) {
            mpu_mevcut = true;
            Serial.printf("[MPU6050] Hazir @0x%02X\n", adres);
        } else {
            Serial.println("[MPU6050] Bulundu ama baglanti testi basarisiz");
        }
    } else {
        mpu_mevcut = false;
        Serial.println("[MPU6050] Bulunamadi (pasif)");
    }

    // ── MQ-2 ──
    pinMode(PIN_MQ2, INPUT);
    int val = analogRead(PIN_MQ2);
    if (val > 0) {
        mq2_mevcut = true;
        Serial.printf("[MQ-2] Hazir — deger: %d\n", val);
    } else {
        // Çok düşük değer: bağlı değil veya temiz hava
        mq2_mevcut = true;  // yine de dene, 0 gelebilir
        Serial.println("[MQ-2] Varsayilan aktif");
    }

    // ── Butonlar ──
    pinMode(PIN_BUTON_1, INPUT_PULLUP);
    pinMode(PIN_BUTON_2, INPUT_PULLUP);
    Serial.printf("[BUTON] Buton1=%s, Buton2=%s\n",
        digitalRead(PIN_BUTON_1) ? "YUKSEK" : "BASILI",
        digitalRead(PIN_BUTON_2) ? "YUKSEK" : "BASILI");

    // ── LED'ler ──
    pinMode(PIN_KIRMIZI_LED, OUTPUT);
    pinMode(PIN_LED_YESIL, OUTPUT);
    digitalWrite(PIN_KIRMIZI_LED, LOW);
    digitalWrite(PIN_LED_YESIL, LOW);

    // ── Buzzer ──
    pinMode(PIN_BUZZER, OUTPUT);
    digitalWrite(PIN_BUZZER, LOW);

    // Boot test — tüm çıkışları test et
    digitalWrite(PIN_KIRMIZI_LED, HIGH);
    delay(100);
    digitalWrite(PIN_KIRMIZI_LED, LOW);
    digitalWrite(PIN_LED_YESIL, HIGH);
    delay(100);
    digitalWrite(PIN_LED_YESIL, LOW);
    digitalWrite(PIN_BUZZER, HIGH);
    delay(50);
    digitalWrite(PIN_BUZZER, LOW);

    Serial.printf("[SENSOR] DHT=%d, MPU=%d, MQ2=%d\n", dht_mevcut, mpu_mevcut, mq2_mevcut);
}

// ═══════════════════════════════════════════════════════
// SENSÖR OKUMA
// ═══════════════════════════════════════════════════════

void sensorleriOku() {
    gidecek.sicaklik = -273.0f;
    gidecek.nem = -1.0f;
    gidecek.gaz_seviye = 0;
    gidecek.ivme_x = 0;
    gidecek.ivme_y = 0;
    gidecek.ivme_z = 0;

    // DHT22
    if (dht_mevcut) {
        float t = dht.readTemperature();
        float h = dht.readHumidity();
        if (!isnan(t)) gidecek.sicaklik = t;
        if (!isnan(h)) gidecek.nem = h;
    }

    // MQ-2
    if (mq2_mevcut) {
        gidecek.gaz_seviye = analogRead(PIN_MQ2);
    }

    // MPU6050
    if (mpu_mevcut) {
        int16_t ax, ay, az;
        mpu.getAcceleration(&ax, &ay, &az);
        gidecek.ivme_x = ax;
        gidecek.ivme_y = ay;
        gidecek.ivme_z = az;
    }
}

// ═══════════════════════════════════════════════════════
// ALARM KONTROL
// ═══════════════════════════════════════════════════════

void alarmlariKontrolEt() {
    uint8_t flags = 0;

    // Buton 1 (acil)
    if (digitalRead(PIN_BUTON_1) == LOW) {
        flags |= (1 << 0);  // acil buton
    }

    // Buton 2
    if (digitalRead(PIN_BUTON_2) == LOW) {
        flags |= (1 << 4);  // ikinci buton
    }

    // MQ-2 gaz alarmı
    if (mq2_mevcut && gidecek.gaz_seviye > 2000) {
        flags |= (1 << 2);  // gaz alarmı
    }

    // DHT22 sıcaklık alarmı
    if (dht_mevcut && gidecek.sicaklik > 45.0f) {
        flags |= (1 << 3);  // sıcaklık alarmı
    }

    // Düşme tespiti (MPU)
    if (mpu_mevcut) {
        int mag = abs(gidecek.ivme_x) + abs(gidecek.ivme_y) + abs(gidecek.ivme_z);
        if (mag > 30000) {  // çok yüksek ivme = darbe/düşme
            flags |= (1 << 1);
        }
    }

    gidecek.durum_flags = flags;
}

// ═══════════════════════════════════════════════════════
// LED/BUZZER KONTROL
// ═══════════════════════════════════════════════════════

void ledBuzzerKontrol() {
    unsigned long now = millis();

    // Öncelik: Uzaktan komut (led_kirmizi_aktif/yesil_aktif/buzzer_aktif)
    // Eğer uzaktan komut yoksa (hepsi false), tehlike seviyesine göre otomatik
    
    if (!led_kirmizi_aktif && !led_yesil_aktif && !buzzer_aktif) {
        // Tehlike seviyesine göre otomatik LED/Buzzer
        if (en_yakin_anchor_var) {
            if (en_yakin_anchor.tehlike == TEHLIKE_TEHLIKELI) {
                // Kırmızı sürekli + buzzer sürekli
                digitalWrite(PIN_KIRMIZI_LED, HIGH);
                digitalWrite(PIN_LED_YESIL, LOW);
                digitalWrite(PIN_BUZZER, HIGH);
                gidecek.led_durum = 1; // sadece kırmızı
                return;
            } else if (en_yakin_anchor.tehlike == TEHLIKE_UYARI) {
                // Kırmızı yanıp sönsün (500ms) + buzzer 300ms aralıklı
                digitalWrite(PIN_LED_YESIL, LOW);
                bool on = (now / 500) % 2 == 0;
                digitalWrite(PIN_KIRMIZI_LED, on ? HIGH : LOW);
                digitalWrite(PIN_BUZZER, ((now / 300) % 2 == 0) ? HIGH : LOW);
                gidecek.led_durum = 1;
                return;
            } else {
                // Güvenli — yeşil LED
                digitalWrite(PIN_KIRMIZI_LED, LOW);
                digitalWrite(PIN_LED_YESIL, HIGH);
                digitalWrite(PIN_BUZZER, LOW);
                gidecek.led_durum = 2; // sadece yeşil
                return;
            }
        } else {
            // Hiç anchor duyulmuyor — LED'ler sönük
            digitalWrite(PIN_KIRMIZI_LED, LOW);
            digitalWrite(PIN_LED_YESIL, LOW);
            digitalWrite(PIN_BUZZER, LOW);
            gidecek.led_durum = 0;
        }
    }

    // Uzaktan komut varsa veya acil durum
    digitalWrite(PIN_KIRMIZI_LED, led_kirmizi_aktif ? HIGH : LOW);
    digitalWrite(PIN_LED_YESIL, led_yesil_aktif ? HIGH : LOW);

    // Buzzer — alarm durumuna göre
    bool buzzer_should = buzzer_aktif;
    if (!buzzer_aktif) {
        if (digitalRead(PIN_BUTON_1) == LOW) { buzzer_should = true; buzzer_pattern = 0; }
        else if (gidecek.durum_flags & (1 << 2)) { buzzer_should = true; buzzer_pattern = 1; }
        else if (gidecek.durum_flags & (1 << 1)) { buzzer_should = true; buzzer_pattern = 2; }
    }

    if (buzzer_should) {
        bool buzz_on = false;
        switch (buzzer_pattern) {
            case 0: // Sürekli
                buzz_on = true;
                break;
            case 1: // 300ms aralıklı
                buzz_on = (now / 300) % 2 == 0;
                break;
            case 2: // 1sn aralıklı
                buzz_on = (now / 1000) % 2 == 0;
                break;
        }
        digitalWrite(PIN_BUZZER, buzz_on ? HIGH : LOW);
    } else {
        digitalWrite(PIN_BUZZER, LOW);
    }

    // Pakette LED durumunu bildir
    gidecek.led_durum = (led_kirmizi_aktif ? 1 : 0) |
                        (led_yesil_aktif ? 2 : 0) |
                        (buzzer_aktif ? 4 : 0);
}

// ═══════════════════════════════════════════════════════
// ESP-NOW CALLBACK'LER
// ═══════════════════════════════════════════════════════

void gonderimSonucu(const esp_now_send_info_t *send_info, esp_now_send_status_t status) {
    (void)send_info; (void)status;
}

void veriAlindi(const esp_now_recv_info_t *recv_info, const uint8_t *data, int len) {
    if (len < 1) return;
    uint8_t tur = data[0];

    if (tur == 5) {  // Heartbeat
        son_heartbeat = millis();
        if (mevcut_mod != MOD_TAKIP) {
            mevcut_mod = MOD_TAKIP;
            Serial.println("MOD:TAKIP (heartbeat)");
        }
        return;
    }

    if (tur == 1) {
        mevcut_mod = MOD_KALIBRASYON;
        Serial.println("MOD:KALIBRASYON");
        return;
    }

    if (tur == 2) {
        mevcut_mod = MOD_TAKIP;
        Serial.println("MOD:TAKIP");
        return;
    }

    if (tur == 0) {
        mevcut_mod = MOD_BEKLEME;
        Serial.println("MOD:BEKLEME (reset)");
        return;
    }

    // ── HEARD (tur=6) — anchor varlığı ve tehlike bilgisi ──
    if (tur == 6 && len >= (int)(1 + 6 + 1 + 1 + 1)) {
        // data[0]=tur, [1..6]=sender_mac, [7]=center_rssi, [8]=tehlike, [9..24]=ad
        int8_t a_rssi = (int8_t)data[7];  // merkezden duyulan RSSI değil, kendi duyduğumuz RSSI
        int8_t kendi_rssi = recv_info->rx_ctrl->rssi;
        uint8_t tl = data[8];
        
        // Eğer bu anchor daha iyi RSSI'ya sahipse güncelle
        if (!en_yakin_anchor_var || kendi_rssi > en_yakin_anchor.rssi) {
            memcpy(en_yakin_anchor.mac, &data[1], 6);
            en_yakin_anchor.rssi = kendi_rssi;
            en_yakin_anchor.tehlike = tl;
            if (len >= (int)(1 + 6 + 1 + 1 + 2)) {
                int ad_len = len - 9;
                if (ad_len > 15) ad_len = 15;
                memcpy(en_yakin_anchor.ad, &data[9], ad_len);
                en_yakin_anchor.ad[ad_len] = ' ';
            }
            en_yakin_anchor.son = millis();
            en_yakin_anchor_var = true;
        }
        return;
    }

    // ── Tehlike ayar (tur=11) — direkt merkezden ──
    if (tur == PKT_TEHLIKE && len >= 8) {
        if (en_yakin_anchor_var && memcmp(&data[1], en_yakin_anchor.mac, 6) == 0) {
            en_yakin_anchor.tehlike = data[7];
            Serial.printf("TEHLIKE_GUNCELLEME:%d
", data[7]);
        }
        return;
    }

    // ── LED Komutu (tur=8) ──
    if (tur == PKT_LED_KOMUT && len >= (int)sizeof(led_komut_t)) {
        led_komut_t *k = (led_komut_t*)data;
        // Kendi MAC'ime mi geldi kontrolü
        uint8_t kendi_mac[6];
        WiFi.macAddress(kendi_mac);
        if (memcmp(k->kask_mac, kendi_mac, 6) != 0 &&
            memcmp(k->kask_mac, broadcastAddress, 6) != 0) {
            return;  // bana değil
        }

        led_kirmizi_aktif = k->led_kirmizi;
        led_yesil_aktif = k->led_yesil;
        buzzer_aktif = k->buzzer_on;

        // Hemen uygula
        digitalWrite(PIN_KIRMIZI_LED, led_kirmizi_aktif ? HIGH : LOW);
        digitalWrite(PIN_LED_YESIL, led_yesil_aktif ? HIGH : LOW);

        Serial.printf("LED_KOMUT: K=%d Y=%d B=%d\n",
            led_kirmizi_aktif, led_yesil_aktif, buzzer_aktif);
    }
}

void mesajGonder() {
    uint8_t mac[6];
    WiFi.macAddress(mac);
    memcpy(gidecek.kask_mac, mac, 6);
    gidecek.kask_rssi = (int8_t)WiFi.RSSI();
    gidecek.paket_turu = 2;
    gidecek.pil_seviye = 100;

    sensorleriOku();
    alarmlariKontrolEt();
    ledBuzzerKontrol();

    esp_err_t sonuc = esp_now_send(broadcastAddress, (uint8_t *)&gidecek, sizeof(gidecek));
    if (sonuc != ESP_OK) {
        Serial.println("GONDERIM_HATA");
    }
}

// ═══════════════════════════════════════════════════════
// SETUP
// ═══════════════════════════════════════════════════════

void setup() {
    WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);

    Serial.begin(115200);
    delay(100);
    Serial.println("\n--- ESP32 KASK v5 (Runtime Sensor) ---");

    // ── Runtime sensör algılama ──
    sensorleriAlgila();

    Serial.print("Paket boyutu: ");
    Serial.println(sizeof(kask_paket_t));

    // ── WiFi + ESP-NOW ──
    WiFi.mode(WIFI_STA);

    // Merkez AP'sine bağlan (kanal eşitleme)
    WiFi.begin("RTLS-MERKEZ", "maden2025");
    int w = 0;
    while (WiFi.status() != WL_CONNECTED && w < 20) {
        delay(100);
        w++;
    }
    if (WiFi.status() == WL_CONNECTED) {
        Serial.println("AP: baglandi (kanal esitlendi)");
    } else {
        WiFi.disconnect();
        esp_wifi_set_channel(1, WIFI_SECOND_CHAN_NONE);
        Serial.println("AP: baglanamadi, kanal 1");
    }
    delay(10);

    if (esp_now_init() != ESP_OK) {
        Serial.println("ESP-NOW basarisiz!");
        return;
    }

    esp_now_peer_info_t peerInfo;
    memcpy(peerInfo.peer_addr, broadcastAddress, 6);
    peerInfo.channel = 1;
    peerInfo.encrypt = false;
    peerInfo.ifidx = WIFI_IF_STA;
    esp_now_add_peer(&peerInfo);
    esp_now_register_recv_cb(veriAlindi);
    esp_now_register_send_cb(gonderimSonucu);

    uint8_t komut = CMD_NEW_NODE_READY;
    esp_now_send(broadcastAddress, &komut, sizeof(komut));

    uint8_t mac[6];
    WiFi.macAddress(mac);
    char macBuf[13];
    macToStr(mac, macBuf);
    Serial.print("MAC:");
    Serial.println(macBuf);
    Serial.println("HAZIR");
}

// ═══════════════════════════════════════════════════════
// LOOP
// ═══════════════════════════════════════════════════════

void loop() {
    // Seri port komutları
    if (Serial.available() > 0) {
        String emir = Serial.readStringUntil('\n');
        emir.trim();
        if (emir == "START_CALIB") mevcut_mod = MOD_KALIBRASYON;
        else if (emir == "STOP_CALIB") mevcut_mod = MOD_TAKIP;
        else if (emir == "RESET") {
            mevcut_mod = MOD_BEKLEME;
            led_kirmizi_aktif = false;
            led_yesil_aktif = false;
            buzzer_aktif = false;
            digitalWrite(PIN_KIRMIZI_LED, LOW);
            digitalWrite(PIN_LED_YESIL, LOW);
            digitalWrite(PIN_BUZZER, LOW);
        }
        else if (emir == "SENSOR") {
            sensorleriOku();
            Serial.printf("SENSOR_OKU:%.1f,%.1f,%d,%d,%d,%d,%d\n",
                gidecek.sicaklik, gidecek.nem, gidecek.gaz_seviye,
                gidecek.ivme_x, gidecek.ivme_y, gidecek.ivme_z);
        }
        else if (emir.startsWith("LED:")) {
            // LED:K=1,Y=0,B=0
            int k = 0, y = 0, b = 0;
            if (emir.indexOf("K=1") >= 0) k = 1;
            if (emir.indexOf("Y=1") >= 0) y = 1;
            if (emir.indexOf("B=1") >= 0) b = 1;
            led_kirmizi_aktif = k;
            led_yesil_aktif = y;
            buzzer_aktif = b;
            digitalWrite(PIN_KIRMIZI_LED, k ? HIGH : LOW);
            digitalWrite(PIN_LED_YESIL, y ? HIGH : LOW);
            Serial.printf("LED_AYAR: K=%d Y=%d B=%d\n", k, y, b);
        }
        else if (emir == "SENSOR_DURUM") {
            Serial.printf("SENSOR_FLAGS:DHT=%d,MPU=%d,MQ2=%d\n",
                dht_mevcut, mpu_mevcut, mq2_mevcut);
        }
        else if (emir == "TEST_LED") {
            digitalWrite(PIN_KIRMIZI_LED, HIGH);
            digitalWrite(PIN_LED_YESIL, HIGH);
            delay(500);
            digitalWrite(PIN_KIRMIZI_LED, LOW);
            digitalWrite(PIN_LED_YESIL, LOW);
            Serial.println("LED_OK");
        }
    }

    // Heartbeat timeout
    if (mevcut_mod == MOD_TAKIP && son_heartbeat > 0) {
        if (millis() - son_heartbeat > HEARTBEAT_TIMEOUT_MS) {
            mevcut_mod = MOD_BEKLEME;
            Serial.println("MOD:BEKLEME (heartbeat kesildi)");
        }
    }

    // 10Hz gönderim
    if (mevcut_mod == MOD_TAKIP) {
        if (millis() - son_gonderim >= GONDERIM_ARALIGI_MS) {
            mesajGonder();
            son_gonderim = millis();
        }
    }
}
