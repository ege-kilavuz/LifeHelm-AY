#!/usr/bin/env python3
"""
RTLS Bridge v3 — Sektör Bazlı Maden Takip Sistemi
==================================================
Değişiklikler:
  - Sektör (zone) bazlı konum tespiti
  - anchor_config.json ile manuel koordinat/pozisyon tanımı
  - MDS kalibrasyonu opsiyonel (legacy)
  - Thread-safe veri yapıları (Lock)
  - RSSI eşik kontrolü, geçiş bölgesi tespiti
  - Daha temiz log ve hata yönetimi

Kullanım:
  python3 rtls_bridge.py                         # Gerçek mod
  python3 rtls_bridge.py --simulasyon            # Simülasyon
  python3 rtls_bridge.py --config anchor_ayar.json
"""

import sys, time, json, threading, argparse, math, queue, os, copy
import asyncio, websockets, serial
from collections import defaultdict
from threading import Lock

# ═══════════════════════════════════════════════════════
# YAPILANDIRMA
# ═══════════════════════════════════════════════════════

parser = argparse.ArgumentParser(description='RTLS Bridge v3')
parser.add_argument('--port', default='/dev/ttyACM1', help='Seri port')
parser.add_argument('--baud', type=int, default=115200, help='Baud rate')
parser.add_argument('--ws-port', type=int, default=8765, help='WebSocket port')
parser.add_argument('--simulasyon', action='store_true', help='Simülasyon modu')
parser.add_argument('--config', default='anchor_config.json', help='Anchor konfigürasyon JSON')
parser.add_argument('--mds', action='store_true', help='MDS kalibrasyon (legacy, manuel koordinat yoksa)')
args = parser.parse_args()

# Anchor config dosyasını bul
_config_yolu = args.config
if not os.path.isabs(_config_yolu):
    _config_yolu = os.path.join(os.path.dirname(__file__), _config_yolu)

# ═══════════════════════════════════════════════════════
# VERİ MODELİ
# ═══════════════════════════════════════════════════════

class RTLSModel:
    """Thread-safe RTLS veri modeli"""

    def __init__(self):
        self.lock = threading.RLock()
        self._sabit_macler = []            # Tüm anchor MAC'leri
        self._sektorler = {}               # {sektor_id: sektor_bilgisi}
        self._anchor_sektor = {}           # {anchor_mac: sektor_id}
        self._anchor_koordinat = {}        # {anchor_mac: [x, y, z]}
        self._anchor_ad = {}               # {anchor_mac: gosterim_adi}
        self._kasklar = {}                 # {kask_mac: kask_verisi}
        self._kask_sektor = {}             # {kask_mac: (sektor_id, guven)}
        self._live_rssi = {}               # {anchor_mac: rssi}
        self._durum = "BEKLEMEDE"          # BEKLEMEDE -> TAKIP
        self._rssi_esik = -85              # Altı zayıf sinyal
        self._gecis_farki = 5              # dBm
        self._zaman_asimi = 30             # saniye

    # ── Anchor yönetimi ──

    def anchor_ekle(self, mac, sektor_id="", ad="", koordinat=None):
        with self.lock:
            if mac not in self._sabit_macler:
                self._sabit_macler.append(mac)
            if sektor_id:
                self._anchor_sektor[mac] = sektor_id
            if ad:
                self._anchor_ad[mac] = ad
            if koordinat:
                self._anchor_koordinat[mac] = koordinat

    def sektor_ekle(self, sektor_id, bilgi):
        with self.lock:
            self._sektorler[sektor_id] = bilgi

    def config_yukle(self, config_dict):
        """anchor_config.json'dan sektör ve anchor bilgilerini yükle"""
        with self.lock:
            ayarlar = config_dict.get("ayarlar", {})
            self._rssi_esik = ayarlar.get("rssi_esik", -85)
            self._gecis_farki = ayarlar.get("gecis_farki", 5)
            self._zaman_asimi = ayarlar.get("zaman_asimi_sn", 30)

            # Sektörler
            for s in config_dict.get("sektorler", []):
                sid = s["id"]
                self._sektorler[sid] = {
                    "id": sid,
                    "ad": s.get("ad", sid),
                    "tehlike": s.get("tehlike", "bilinmiyor"),
                    "renk": s.get("renk", "#888888"),
                    "aciklama": s.get("aciklama", ""),
                    "koordinat_merkez": s.get("koordinat_merkez", [0, 0, 0]),
                }
                # Bu sektördeki anchor'lar
                for a_mac in s.get("anchor_mac_list", []):
                    if a_mac not in self._sabit_macler:
                        self._sabit_macler.append(a_mac)
                    self._anchor_sektor[a_mac] = sid

            # Anchor'lar
            for a_mac, a_info in config_dict.get("anchorlar", {}).items():
                self.anchor_ekle(
                    a_mac,
                    sektor_id=a_info.get("sektor", ""),
                    ad=a_info.get("ad", a_mac[-4:]),
                    koordinat=a_info.get("koordinat")
                )

    # ── İsim değiştirme ──

    def anchor_ad_degistir(self, mac, yeni_ad):
        with self.lock:
            if mac in self._sabit_macler:
                self._anchor_ad[mac] = yeni_ad
                return True
            return False

    def kask_ad_degistir(self, mac, yeni_ad):
        with self.lock:
            if mac in self._kasklar:
                self._kasklar[mac]["ad"] = yeni_ad
                return True
            return False

    def sektor_ad_degistir(self, sektor_id, yeni_ad):
        with self.lock:
            if sektor_id in self._sektorler:
                self._sektorler[sektor_id]["ad"] = yeni_ad
                return True
            return False

    # ── Config kaydet ──

    def config_kaydet(self, dosya_yolu="anchor_config.json"):
        """Mevcut anchor/kask isimlerini config dosyasına kaydet"""
        import os
        with self.lock:
            # Mevcut config'i oku (varsa)
            cfg = {"sektorler": [], "anchorlar": {}, "kask_isimleri": {}, "anchor_isimleri": {}}
            if os.path.exists(dosya_yolu):
                try:
                    import json
                    with open(dosya_yolu) as f:
                        mevcut = json.load(f)
                    if isinstance(mevcut, dict):
                        cfg = mevcut
                except:
                    pass

            # Sektör isimlerini güncelle
            for sid, sinfo in self._sektorler.items():
                bulundu = False
                for s in cfg.get("sektorler", []):
                    if s["id"] == sid:
                        s["ad"] = sinfo.get("ad", sid)
                        bulundu = True
                        break
                if not bulundu:
                    cfg.setdefault("sektorler", []).append({
                        "id": sid,
                        "ad": sinfo.get("ad", sid),
                        "tehlike": sinfo.get("tehlike", "bilinmiyor"),
                        "renk": sinfo.get("renk", "#888"),
                        "anchor_mac_list": [],
                        "aciklama": sinfo.get("aciklama", ""),
                    })

            # Anchor isimleri
            if "anchorlar" not in cfg:
                cfg["anchorlar"] = {}
            for mac in self._sabit_macler:
                ad = self._anchor_ad.get(mac, mac[-4:])
                sektor = self._anchor_sektor.get(mac, "")
                if mac not in cfg["anchorlar"]:
                    cfg["anchorlar"][mac] = {"ad": ad}
                else:
                    cfg["anchorlar"][mac]["ad"] = ad
                if sektor:
                    cfg["anchorlar"][mac]["sektor"] = sektor
                    # Sektörün anchor listesini de güncelle
                    for s in cfg.get("sektorler", []):
                        if s["id"] == sektor and mac not in s.get("anchor_mac_list", []):
                            s.setdefault("anchor_mac_list", []).append(mac)

            # Kask isimleri
            kask_isim = {}
            for mac, k in self._kasklar.items():
                ad = k.get("ad", mac[-4:])
                if ad != mac[-4:]:  # sadece değiştirilmiş isimleri kaydet
                    kask_isim[mac] = ad
            if kask_isim:
                cfg["kask_isimleri"] = kask_isim

            # Config'i yaz
            try:
                import json
                with open(dosya_yolu, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                return True
            except Exception as e:
                return str(e)

    # ── Sektör belirleme ──

    def sektor_bul(self, kask_mac):
        """En güçlü RSSI'ya göre kaskın hangi sektörde olduğunu belirle"""
        with self.lock:
            k = self._kasklar.get(kask_mac)
            if not k:
                return ("BILINMIYOR", 0.0)

            rssi_map = k.get("rssi", {})

            if not rssi_map:
                return ("BILINMIYOR", 0.0)

            # En güçlü RSSI ve anchor'u bul
            en_iyi_anchor = max(rssi_map, key=lambda m: rssi_map[m])
            en_iyi_rssi = rssi_map[en_iyi_anchor]

            # RSSI eşik kontrolü
            if en_iyi_rssi < self._rssi_esik:
                return ("SINYAL_ZAYIF", 0.0)

            # Bu anchor hangi sektörde?
            sektor = self._anchor_sektor.get(en_iyi_anchor, "BILINMIYOR")

            # Geçiş bölgesi kontrolü: ikinci en güçlü sinyal çok yakınsa
            sorted_anchor = sorted(rssi_map.items(), key=lambda x: -x[1])
            if len(sorted_anchor) >= 2:
                _, ikinci_rssi = sorted_anchor[1]
                if en_iyi_rssi - ikinci_rssi < self._gecis_farki:
                    ikinci_sektor = self._anchor_sektor.get(sorted_anchor[1][0], "")
                    if ikinci_sektor and ikinci_sektor != sektor:
                        return (f"{sektor}->{ikinci_sektor}", 0.5)

            # Güven skoru: RSSI ne kadar yüksekse o kadar güvenilir
            guven = min(1.0, max(0.0, (en_iyi_rssi + 100) / 30))
            return (sektor, round(guven, 2))

    # ── Kask yönetimi ──

    def kask_guncelle(self, kask_mac, anchor_mac, rssi, sensor_data=None):
        with self.lock:
            now = time.time()
            if kask_mac not in self._kasklar:
                self._kasklar[kask_mac] = {
                    "rssi": {},
                    "sicaklik": None, "nem": None, "gaz": None,
                    "ivme_x": 0, "ivme_y": 0, "ivme_z": 0,
                    "flags": 0, "pil": None,
                    "son_guncelleme": now,
                    "sektor": "BILINMIYOR",
                    "sektor_guven": 0.0,
                    "en_yakin_anchor": "",
                }

            k = self._kasklar[kask_mac]
            k["rssi"][anchor_mac] = rssi
            k["son_guncelleme"] = now

            if sensor_data:
                k["sicaklik"] = sensor_data.get("sicaklik")
                k["nem"] = sensor_data.get("nem")
                k["gaz"] = sensor_data.get("gaz")
                k["ivme_x"] = sensor_data.get("ivme_x", 0)
                k["ivme_y"] = sensor_data.get("ivme_y", 0)
                k["ivme_z"] = sensor_data.get("ivme_z", 0)
                k["flags"] = sensor_data.get("flags", 0)
                k["pil"] = sensor_data.get("pil")

            # En yakın anchor
            en = max(k["rssi"], key=lambda m: k["rssi"][m])
            k["en_yakin_anchor"] = en

            # Sektör belirle
            sektor, guven = self._sektor_bul_inlock(kask_mac)
            k["sektor"] = sektor
            k["sektor_guven"] = guven

    def _sektor_bul_inlock(self, kask_mac):
        """Lock zaten alınmışken çağrılır"""
        k = self._kasklar.get(kask_mac)
        if not k or not k.get("rssi"):
            return ("BILINMIYOR", 0.0)

        rssi_map = k["rssi"]
        en_iyi_anchor = max(rssi_map, key=lambda m: rssi_map[m])
        en_iyi_rssi = rssi_map[en_iyi_anchor]

        if en_iyi_rssi < self._rssi_esik:
            return ("SINYAL_ZAYIF", 0.0)

        sektor = self._anchor_sektor.get(en_iyi_anchor, "BILINMIYOR")

        sorted_anchor = sorted(rssi_map.items(), key=lambda x: -x[1])
        if len(sorted_anchor) >= 2:
            _, ikinci_rssi = sorted_anchor[1]
            if en_iyi_rssi - ikinci_rssi < self._gecis_farki:
                ikinci_sektor = self._anchor_sektor.get(sorted_anchor[1][0], "")
                if ikinci_sektor and ikinci_sektor != sektor:
                    return (f"{sektor}->{ikinci_sektor}", 0.5)

        guven = round(min(1.0, max(0.0, (en_iyi_rssi + 100) / 30)), 2)
        return (sektor, guven)

    # ── Durum JSON ──

    def durum_json(self):
        """Tüm sistem durumunu JSON olarak döndür"""
        with self.lock:
            now = time.time()

            isciler = []
            for mac, k in sorted(self._kasklar.items()):
                sn = now - k["son_guncelleme"]
                isciler.append({
                    "mac": mac,
                    "ad": mac[-4:],
                    "sektor": k.get("sektor", "BILINMIYOR"),
                    "sektor_guven": k.get("sektor_guven", 0.0),
                    "anlik": sn < 10,
                    "son_sn": int(sn),
                    "en_yakin_anchor": k.get("en_yakin_anchor", "")[-4:],
                    "en_yakin_anchor_adi": self._anchor_ad.get(k.get("en_yakin_anchor", ""), k.get("en_yakin_anchor", "")[-4:]),
                    "sicaklik": k.get("sicaklik"),
                    "nem": k.get("nem"),
                    "gaz": k.get("gaz"),
                    "flags": k.get("flags", 0),
                    "pil": k.get("pil"),
                })

            # Sektör bazlı özet
            sektor_ozet = {}
            for sid, sinfo in self._sektorler.items():
                sayi = sum(1 for k in self._kasklar.values() if k.get("sektor") == sid)
                if sayi > 0:
                    sektor_ozet[sid] = {
                        "ad": sinfo.get("ad", sid),
                        "isci_sayisi": sayi,
                        "tehlike": sinfo.get("tehlike", "bilinmiyor"),
                        "renk": sinfo.get("renk", "#888"),
                    }

            anchor_list = []
            for mac in self._sabit_macler:
                ad = self._anchor_ad.get(mac, mac[-4:])
                sektor = self._anchor_sektor.get(mac, "BILINMIYOR")
                koordinat = self._anchor_koordinat.get(mac)
                anchor_list.append({
                    "mac": mac,
                    "ad": ad,
                    "sektor": sektor,
                    "koordinat": koordinat,
                    "aktif": True,
                })

            return {
                "durum": self._durum,
                "isciler": isciler,
                "anchorlar": anchor_list,
                "sektorler": {
                    sid: {
                        "ad": sinfo.get("ad", sid),
                        "tehlike": sinfo.get("tehlike", "bilinmiyor"),
                        "renk": sinfo.get("renk", "#888"),
                        "aciklama": sinfo.get("aciklama", ""),
                    }
                    for sid, sinfo in self._sektorler.items()
                },
                "sektor_ozet": sektor_ozet,
                "ayarlar": {
                    "rssi_esik": self._rssi_esik,
                    "gecis_farki": self._gecis_farki,
                    "zaman_asimi": self._zaman_asimi,
                },
                "zaman": now,
            }


# ═══════════════════════════════════════════════════════
# KÜRESEL DEĞİŞKENLER
# ═══════════════════════════════════════════════════════

model = RTLSModel()
ws_kuyruk = queue.Queue()
ws_bagintilar = set()
log_kuyruk = queue.Queue()
_calisiyor = True

# ═══════════════════════════════════════════════════════
# FONKSİYONLAR
# ═══════════════════════════════════════════════════════

def log(seviye, msg):
    t = time.strftime("%H:%M:%S")
    print(f"[{t}] [{seviye}] {msg}")
    log_kuyruk.put((seviye, msg))


def rssi_to_dist(rssi, A=-42, N=2.2):
    """RSSI -> metre (geçiş bölgesi hesabında kullanılır)"""
    if rssi <= -100 or rssi == 0:
        return 999.0
    return 10 ** ((A - rssi) / (10 * N))


def parse_line(line):
    """Seri port satırını parse et"""
    global _calisiyor

    if not line:
        return

    if line.startswith("NEW_NODE:"):
        mac = line.split(":")[1]
        model.anchor_ekle(mac)
        log("KESIF", f"Yeni anchor keşfedildi: {mac[-4:]}")

    elif line.startswith("D:"):
        # Yeni format: D:anchorMAC:kaskMAC:anchorRSSI:kaskRSSI:T:H:gaz:ix:iy:iz:flags:pil
        # Eski format: D:anchorMAC:kaskMAC:rssi
        parts = line.split(":")
        if len(parts) < 4:
            return

        a_mac, k_mac = parts[1], parts[2]

        # Anchor kaydı (config'de yoksa)
        model.anchor_ekle(a_mac)

        if len(parts) >= 13:
            # Yeni format — sensör verileri var
            try:
                a_rssi = int(parts[3])
                sensor = {
                    "sicaklik": float(parts[5]) if parts[5] else None,
                    "nem": float(parts[6]) if parts[6] else None,
                    "gaz": int(parts[7]) if parts[7] else None,
                    "ivme_x": int(parts[8]),
                    "ivme_y": int(parts[9]),
                    "ivme_z": int(parts[10]),
                    "flags": int(parts[11]),
                    "pil": int(parts[12]) if parts[12] else None,
                }
                model.kask_guncelle(k_mac, a_mac, a_rssi, sensor)

                # Alarm kontrolü
                if sensor["flags"] > 0:
                    flag_isim = {
                        1: "ACIL BUTON", 2: "DUSME",
                        4: "GAZ ALARMI", 8: "SICAKLIK ALARMI"
                    }
                    aktif = [flag_isim[b] for b in [1, 2, 4, 8] if sensor["flags"] & b]
                    log("ALARM", f"{k_mac[-4:]}: {', '.join(aktif)}")
            except (ValueError, IndexError) as e:
                log("HATA", f"Parse hatasi (yeni format): {e} | {line}")

        else:
            # Eski format — sadece RSSI
            try:
                rssi = int(parts[3])
                model.kask_guncelle(k_mac, a_mac, rssi)
            except ValueError:
                pass

    elif line.startswith("ALARM:"):
        log("ALARM", line[6:])

    elif line.startswith("MOD:"):
        log("MOD", line[4:])

    elif line.startswith("C:"):
        # Kalibrasyon paketi (legacy MDS için)
        log("DEBUG", f"Kalibrasyon verisi: {line[:40]}...")


# ═══════════════════════════════════════════════════════
# SERİ PORT OKUYUCU
# ═══════════════════════════════════════════════════════

def serial_reader():
    global _calisiyor

    if args.simulasyon:
        simulasyon_calistir()
        return

    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.5)
        log("SISTEM", f"{args.port} açıldı ({args.baud} bps)")
    except Exception as e:
        log("HATA", f"Seri port açılamadı: {e}")
        return

    while _calisiyor:
        try:
            line = ser.readline().decode('utf-8', errors='ignore').strip()
            if line:
                parse_line(line)
        except serial.SerialException as e:
            log("HATA", f"Seri port okuma: {e}")
            break
        except:
            log("HATA", "Beklenmeyen seri port hatası")
            break

    try:
        ser.close()
    except:
        pass
    log("SISTEM", "Seri port okuyucu durdu")


# ═══════════════════════════════════════════════════════
# SİMÜLASYON
# ═══════════════════════════════════════════════════════

def simulasyon_calistir():
    global _calisiyor
    import random as rnd

    log("SIMULASYON", "Başlatılıyor...")
    model._durum = "TAKIP"

    # Örnek sektörler ve anchorlar oluştur
    fake_config = {
        "sektorler": [
            {"id": "GIRIS", "ad": "Giriş Holü", "tehlike": "dusuk",
             "renk": "#16c79a", "anchor_mac_list": ["SIM_ANK_01", "SIM_ANK_02"]},
            {"id": "A_KATI", "ad": "A Katı", "tehlike": "orta",
             "renk": "#f5a623", "anchor_mac_list": ["SIM_ANK_03", "SIM_ANK_04"]},
            {"id": "B_KATI", "ad": "B Katı (Derin)", "tehlike": "yuksek",
             "renk": "#e94560", "anchor_mac_list": ["SIM_ANK_05"]},
        ],
        "anchorlar": {
            "SIM_ANK_01": {"ad": "Giris-1", "sektor": "GIRIS", "koordinat": [0, 0, 0]},
            "SIM_ANK_02": {"ad": "Giris-2", "sektor": "GIRIS", "koordinat": [3, 0, 0]},
            "SIM_ANK_03": {"ad": "A-Kat-1", "sektor": "A_KATI", "koordinat": [10, 0, 0]},
            "SIM_ANK_04": {"ad": "A-Kat-2", "sektor": "A_KATI", "koordinat": [13, 2, 0]},
            "SIM_ANK_05": {"ad": "B-Kat-1", "sektor": "B_KATI", "koordinat": [20, 5, -10]},
        }
    }
    model.config_yukle(fake_config)

    log("SIMULASYON", "2 kask simüle ediliyor (sektörler arası geziyor)...")

    t = 0
    while _calisiyor:
        # Kask 1: sektörler arası dolaş
        k1_x = 5 + 12 * (0.5 + 0.5 * math.sin(t * 0.3))
        k2_x = 8 + 10 * (0.5 + 0.5 * math.sin(t * 0.2 + 1.5))

        for kask_idx, (kask_mac, kx) in enumerate([("SIM_KASK_01", k1_x), ("SIM_KASK_02", k2_x)]):
            ky = 2 + 2 * math.sin(t * 0.5 + kask_idx)
            kz = -5 + 5 * math.sin(t * 0.1)

            for a_mac, a_pos in {
                "SIM_ANK_01": [0, 0, 0], "SIM_ANK_02": [3, 0, 0],
                "SIM_ANK_03": [10, 0, 0], "SIM_ANK_04": [13, 2, 0],
                "SIM_ANK_05": [20, 5, -10]
            }.items():
                d = math.sqrt((kx - a_pos[0])**2 + (ky - a_pos[1])**2 + (kz - a_pos[2])**2)
                rssi = int(-42 - 10 * 2.2 * math.log10(max(0.1, d)) + rnd.gauss(0, 2))

                # Yeni format simülasyon
                flags = 0
                if kask_idx == 0 and t > 15 and rnd.random() < 0.01:
                    flags = 1  # acil buton

                sim_line = f"D:{a_mac}:{kask_mac}:{rssi}:-50:25.3:45:{rnd.randint(200, 1000)}:{rnd.randint(-500, 500)}:{rnd.randint(-500, 500)}:{rnd.randint(-500, 500)}:{flags}:100"
                parse_line(sim_line)

        t += 0.05
        time.sleep(0.1)


# ═══════════════════════════════════════════════════════
# WebSocket SUNUCU
# ═══════════════════════════════════════════════════════

async def ws_handler(websocket):
    ws_bagintilar.add(websocket)
    log("WS", f"İstemci bağlandı ({len(ws_bagintilar)} toplam)")

    try:
        await websocket.send(json.dumps({
            "tip": "merhaba",
            "mesaj": "RTLS Bridge v3 — Sektör Bazlı Takip",
            "versiyon": 3
        }))

        async for message in websocket:
            try:
                data = json.loads(message)
                komut = data.get("komut", "")
                if komut == "durum":
                    await websocket.send(json.dumps(model.durum_json()))
                elif komut == "isim_degistir":
                    # İsim değiştirme: {"tip": "anchor"|"kask"|"sektor", "mac":"...", "yeni_ad":"..."}
                    tip = data.get("tip", "")
                    mac = data.get("mac", "")
                    yeni_ad = data.get("yeni_ad", "").strip()
                    if not yeni_ad:
                        await websocket.send(json.dumps({"tip": "hata", "mesaj": "İsim boş olamaz"}))
                        continue
                    if tip == "anchor":
                        model.anchor_ad_degistir(mac, yeni_ad)
                    elif tip == "kask":
                        model.kask_ad_degistir(mac, yeni_ad)
                    elif tip == "sektor":
                        model.sektor_ad_degistir(mac, yeni_ad)  # mac=sektor_id
                    else:
                        await websocket.send(json.dumps({"tip": "hata", "mesaj": f"Bilinmeyen tip: {tip}"}))
                        continue
                    # Config'e kaydet
                    sonuc = model.config_kaydet(_config_yolu)
                    if sonuc is True:
                        log("ISIM", f"{tip}: {mac[-4:]} -> {yeni_ad}")
                        # Güncel durumu gönder
                        await websocket.send(json.dumps({
                            "tip": "isim_degisti",
                            "basarili": True,
                            "veri": model.durum_json()
                        }))
                    else:
                        await websocket.send(json.dumps({"tip": "hata", "mesaj": f"Kayıt hatası: {sonuc}"}))
                elif komut == "config_yukle":
                    # İstemciden yeni config
                    if "config" in data:
                        model.config_yukle(data["config"])
                        model.config_kaydet(_config_yolu)
                        await websocket.send(json.dumps({"tip": "basarili", "mesaj": "Config yüklendi"}))
            except json.JSONDecodeError:
                pass
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        ws_bagintilar.discard(websocket)
        log("WS", f"İstemci ayrıldı ({len(ws_bagintilar)} kaldı)")


async def ws_yayinci():
    """Periyodik durum yayını (1 sn)"""
    while _calisiyor:
        if ws_bagintilar:
            try:
                data = json.dumps(model.durum_json())
                await asyncio.gather(
                    *(ws.send(data) for ws in ws_bagintilar.copy()),
                    return_exceptions=True
                )
            except Exception as e:
                log("HATA", f"WS yayın: {e}")
        await asyncio.sleep(1)


async def ws_log_yayinci():
    """Log mesajlarını WebSocket'e yayınla"""
    while _calisiyor:
        try:
            while True:
                seviye, msg = log_kuyruk.get_nowait()
                if ws_bagintilar:
                    data = json.dumps({"tip": "log", "seviye": seviye, "mesaj": msg})
                    await asyncio.gather(
                        *(ws.send(data) for ws in ws_bagintilar.copy()),
                        return_exceptions=True
                    )
        except queue.Empty:
            pass
        await asyncio.sleep(0.1)


# ═══════════════════════════════════════════════════════
# HTTP SUNUCU (telefon/tablet için web arayüzü)
# ═══════════════════════════════════════════════════════

HTTP_PORT = args.ws_port + 1  # WS:8765, HTTP:8766

# ═══════════════════════════════════════════════════════
# HTTP SUNUCU (ayrı thread, blocking I/O)
# ═══════════════════════════════════════════════════════

HTTP_PORT = args.ws_port + 1  # WS:8765, HTTP:8766

_HTML_UI = None  # lazy loaded

class HTTPHandler:
    """HTTP isteklerini handle eder"""
    def __init__(self):
        self.html = self._html_yukle()

    def _html_yukle(self):
        global _HTML_UI
        if _HTML_UI is not None:
            return _HTML_UI
        # ui.html'yi oku (varsa)
        path = os.path.join(os.path.dirname(__file__), '..', 'app', 'ui.html')
        if os.path.exists(path):
            try:
                with open(path, encoding='utf-8') as f:
                    _HTML_UI = f.read()
                    return _HTML_UI
            except:
                pass
        # Yoksa inline minimal sayfa
        _HTML_UI = '''<!DOCTYPE html><html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>RTLS Maden</title><style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:system-ui,sans-serif;background:#0a0e17;color:#e0e0e0;padding:16px}
h2{color:#16c79a;font-size:16px;margin-bottom:8px}
.sg{display:flex;gap:6px;flex-wrap:wrap}
.sg>div{flex:1;min-width:100px;padding:10px;border-radius:6px;text-align:center;font-size:12px}
.wl{list-style:none;padding:0}
.wl li{padding:8px 10px;margin:4px 0;background:#111827;border-radius:4px;border-left:3px solid #16c79a;font-size:12px;display:flex;justify-content:space-between}
.nt{color:#6b7280;font-size:10px}
.hd{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;border-bottom:1px solid #1f2937;padding-bottom:6px}
</style></head><body><div class="hd"><h2>\u26d4 RTLS Maden</h2><span class="nt" id="st">-</span></div><div class="sg" id="sg"></div><h2>\ud83e\uddfa \u0130\u015f\u00e7iler</h2><ul class="wl" id="wl"></ul><h2>\ud83d\udce1 Anchorlar</h2><ul class="wl" id="al"></ul><div style="margin-top:8px;text-align:center" class="nt" id="ts"></div><script>
const P=2000;
async function f(){
try{const r=await fetch('/api/durum');const d=await r.json();g(d)}catch(e){}
}
function g(d){
document.getElementById('st').textContent=d.durum||'?'
let h=''
for(const[,s]of Object.entries(d.sektor_ozet||{})){
h+='<div style="background:'+(s.tehlike==='yuksek'?'#e9456022':'#16c79a22')+';border:1px solid '+(s.renk||'#888')+'"><b>'+s.ad+'</b><br><span style="font-size:24px;font-weight:700">'+s.isci_sayisi+'</span><br><span class="nt">'+s.tehlike+'</span></div>'
}
document.getElementById('sg').innerHTML=h||'<div class="nt">Sektor yok</div>'
h=''
for(const i of(d.isciler||[])){
h+='<li style="border-left-color:'+(i.flags>0?'#e94560':'#16c79a')+'"><span><b>'+i.ad+'</b> <span class="nt">&rarr; '+i.sektor+'</span></span><span class="'+(i.anlik!==false?'st':'nt')+'">'+(i.anlik!==false?'ANLIK':i.son_sn+'sn')+'</span></li>'
}
document.getElementById('wl').innerHTML=h||'<li class="nt">Isci yok</li>'
h=''
for(const a of(d.anchorlar||[])){
h+='<li><span>'+a.ad+'</span><span class="nt">'+a.mac.slice(-4)+'</span></li>'
}
document.getElementById('al').innerHTML=h||'<li class="nt">-</li>'
document.getElementById('ts').textContent=new Date().toLocaleTimeString('tr-TR')
}
setInterval(f,P);f()
</script></body></html>'''
        return _HTML_UI

    def handle(self, request_bytes):
        request_str = request_bytes.decode('utf-8', errors='ignore')
        first_line = request_str.split('\r\n')[0] if request_str else 'GET / HTTP/1.0'
        parts = first_line.split(' ')
        path = parts[1] if len(parts) > 1 else '/'

        if path == '/api/durum':
            body = json.dumps(model.durum_json(), ensure_ascii=False).encode('utf-8')
            resp = (
                b'HTTP/1.1 200 OK\r\n'
                b'Content-Type: application/json; charset=utf-8\r\n'
                b'Access-Control-Allow-Origin: *\r\n'
                b'Connection: close\r\n'
                b'Content-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
            )
        else:
            html = self.html.encode('utf-8')
            resp = (
                b'HTTP/1.1 200 OK\r\n'
                b'Content-Type: text/html; charset=utf-8\r\n'
                b'Connection: close\r\n'
                b'Content-Length: ' + str(len(html)).encode() + b'\r\n\r\n' + html
            )
        return resp


def http_sunucu_arayuz(port):
    """Ayrı thread'de HTTP sunucusu"""
    import socket
    handler = HTTPHandler()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('0.0.0.0', port))
        sock.listen(5)
        sock.settimeout(1.0)
        log("HTTP", f'Web arayüz: http://0.0.0.0:{port}')

        while _calisiyor:
            try:
                conn, addr = sock.accept()
                conn.settimeout(3.0)
                try:
                    data = conn.recv(8192)
                    if data:
                        resp = handler.handle(data)
                        conn.sendall(resp)
                except:
                    pass
                finally:
                    try:
                        conn.close()
                    except:
                        pass
            except socket.timeout:
                continue
            except:
                break
        sock.close()
    except OSError as e:
        log("UYARI", f"HTTP port {port} kullanılamıyor: {e}")


async def ws_main():
    log("WS", f"Sunucu: ws://0.0.0.0:{args.ws_port}")
    # HTTP sunucusunu ayrı thread'de başlat
    http_thread = threading.Thread(target=http_sunucu_arayuz, args=(HTTP_PORT,), daemon=True)
    http_thread.start()
    async with websockets.serve(ws_handler, "0.0.0.0", args.ws_port):
        await asyncio.gather(ws_yayinci(), ws_log_yayinci())


# ═══════════════════════════════════════════════════════
# ANA
# ═══════════════════════════════════════════════════════

if __name__ == "__main__":
    log("SISTEM", "RTLS Bridge v3 — Sektör Bazlı Maden Takip")
    if os.path.exists(_config_yolu):
        try:
            with open(_config_yolu) as f:
                cfg = json.load(f)
            model.config_yukle(cfg)
            log("SISTEM", f"Anchor config yüklendi: {len(cfg.get('sektorler', []))} sektör")
        except Exception as e:
            log("UYARI", f"Config yüklenemedi: {e} (manuel config ile devam)")
    else:
        log("UYARI", f"Config dosyası bulunamadı: {_config_yolu}")

    log("SISTEM", f"  Port: {args.port} @ {args.baud}")
    log("SISTEM", f"  WebSocket: {args.ws_port}")
    log("SISTEM", f"  Mod: {'SİMÜLASYON' if args.simulasyon else 'GERÇEK'}")

    thread = threading.Thread(target=serial_reader, daemon=True)
    thread.start()

    try:
        asyncio.run(ws_main())
    except KeyboardInterrupt:
        log("SISTEM", "Kapatiliyor...")
        _calisiyor = False
