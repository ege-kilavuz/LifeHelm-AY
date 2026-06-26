#!/usr/bin/env python3
"""
RTLS API v4 — Sektör Bazlı Maden Takip Sistemi
=================================================
FastAPI + WebSocket REST API.

Kullanım:
  python3 api.py                          # Gerçek mod
  python3 api.py --simulasyon             # Simülasyon
  python3 api.py --port /dev/ttyACM0     # Özel port
"""

import sys, time, json, threading, argparse, math, queue, os, copy
import asyncio, serial
from collections import defaultdict
from threading import Lock
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

# ═══════════════════════════════════════════════════════
# YAPILANDIRMA
# ═══════════════════════════════════════════════════════

parser = argparse.ArgumentParser(description='RTLS API v4')
parser.add_argument('--port', default='/dev/ttyACM1', help='Seri port')
parser.add_argument('--baud', type=int, default=115200, help='Baud rate')
parser.add_argument('--api-port', type=int, default=8765, help='API portu')
parser.add_argument('--simulasyon', action='store_true', help='Simülasyon modu')
parser.add_argument('--config', default='anchor_config.json', help='Anchor konfigürasyon JSON')
parser.add_argument('--host', default='0.0.0.0', help='API dinleme adresi')
parser.add_argument('--wifi', action='store_true', help='WiFi modu (seri port yerine merkeze HTTP ile bağlan)')
parser.add_argument('--merkez-ip', default='192.168.4.1', help='Merkez ESP32 IP adresi (WiFi modunda)')
parser.add_argument('--merkez-port', type=int, default=80, help='Merkez ESP32 HTTP portu')
args = parser.parse_args()

_config_yolu = args.config
if not os.path.isabs(_config_yolu):
    _config_yolu = os.path.join(os.path.dirname(__file__), _config_yolu)


# ═══════════════════════════════════════════════════════
# VERİ MODELİ (RTLSModel — aynen korundu)
# ═══════════════════════════════════════════════════════

class RTLSModel:
    """Thread-safe RTLS veri modeli"""

    def __init__(self):
        self.lock = threading.RLock()
        self._sabit_macler = []
        self._sektorler = {}
        self._anchor_sektor = {}
        self._anchor_koordinat = {}
        self._anchor_ad = {}
        self._kasklar = {}
        self._kask_isimleri = {}
        self._durum = "BEKLEMEDE"
        self._rssi_esik = -85
        self._gecis_farki = 5
        self._zaman_asimi = 30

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

    def anchor_sil(self, mac):
        with self.lock:
            if mac in self._sabit_macler:
                self._sabit_macler.remove(mac)
            self._anchor_sektor.pop(mac, None)
            self._anchor_ad.pop(mac, None)
            self._anchor_koordinat.pop(mac, None)
            return True
        return False

    def anchor_guncelle(self, mac, ad=None, sektor_id=None):
        with self.lock:
            if mac not in self._sabit_macler:
                return False
            if ad is not None:
                self._anchor_ad[mac] = ad
            if sektor_id is not None:
                if sektor_id == "":
                    self._anchor_sektor.pop(mac, None)
                else:
                    self._anchor_sektor[mac] = sektor_id
            return True

    def sektor_ekle(self, sektor_id, bilgi):
        with self.lock:
            self._sektorler[sektor_id] = bilgi

    def sektor_guncelle(self, sektor_id, ad=None, tehlike=None, renk=None, aciklama=None):
        with self.lock:
            if sektor_id not in self._sektorler:
                return False
            s = self._sektorler[sektor_id]
            if ad is not None: s["ad"] = ad
            if tehlike is not None: s["tehlike"] = tehlike
            if renk is not None: s["renk"] = renk
            if aciklama is not None: s["aciklama"] = aciklama
            return True

    def sektor_sil(self, sektor_id):
        with self.lock:
            if sektor_id not in self._sektorler:
                return False
            del self._sektorler[sektor_id]
            # Bu sektöre bağlı anchor'ların sektörünü temizle
            for mac in list(self._anchor_sektor.keys()):
                if self._anchor_sektor[mac] == sektor_id:
                    del self._anchor_sektor[mac]
            return True

    def config_yukle(self, config_dict):
        with self.lock:
            ayarlar = config_dict.get("ayarlar", {})
            self._rssi_esik = ayarlar.get("rssi_esik", -85)
            self._gecis_farki = ayarlar.get("gecis_farki", 5)
            self._zaman_asimi = ayarlar.get("zaman_asimi_sn", 30)

            for s in config_dict.get("sektorler", []):
                sid = s["id"]
                self._sektorler[sid] = {
                    "id": sid, "ad": s.get("ad", sid),
                    "tehlike": s.get("tehlike", "bilinmiyor"),
                    "renk": s.get("renk", "#888888"),
                    "aciklama": s.get("aciklama", ""),
                }
                for a_mac in s.get("anchor_mac_list", []):
                    if a_mac not in self._sabit_macler:
                        self._sabit_macler.append(a_mac)
                    self._anchor_sektor[a_mac] = sid

            for a_mac, a_info in config_dict.get("anchorlar", {}).items():
                self.anchor_ekle(a_mac, sektor_id=a_info.get("sektor", ""),
                                 ad=a_info.get("ad", a_mac[-4:]),
                                 koordinat=a_info.get("koordinat"))

            # Kask isimleri
            for mac, ad in config_dict.get("kask_isimleri", {}).items():
                self._kask_isimleri[mac] = ad

    def config_kaydet(self, dosya_yolu=None):
        path = dosya_yolu or _config_yolu
        with self.lock:
            cfg = {"ayarlar": {}, "sektorler": [], "anchorlar": {}, "kask_isimleri": {}}
            if os.path.exists(path):
                try:
                    with open(path) as f:
                        mevcut = json.load(f)
                    if isinstance(mevcut, dict):
                        cfg = mevcut
                except:
                    pass

            cfg["ayarlar"] = {
                "rssi_esik": self._rssi_esik,
                "gecis_farki": self._gecis_farki,
                "zaman_asimi_sn": self._zaman_asimi,
            }

            # Sektörleri güncelle
            yeni_sektorler = []
            for sid, sinfo in self._sektorler.items():
                yeni_sektorler.append({
                    "id": sid, "ad": sinfo.get("ad", sid),
                    "tehlike": sinfo.get("tehlike", "bilinmiyor"),
                    "renk": sinfo.get("renk", "#888"),
                    "aciklama": sinfo.get("aciklama", ""),
                    "anchor_mac_list": [m for m in self._sabit_macler
                                        if self._anchor_sektor.get(m) == sid]
                })
            cfg["sektorler"] = yeni_sektorler

            # Anchorları güncelle
            cfg["anchorlar"] = {}
            for mac in self._sabit_macler:
                cfg["anchorlar"][mac] = {
                    "ad": self._anchor_ad.get(mac, mac[-4:]),
                    "sektor": self._anchor_sektor.get(mac, ""),
                }
                if mac in self._anchor_koordinat:
                    cfg["anchorlar"][mac]["koordinat"] = self._anchor_koordinat[mac]

            # Kask isimleri
            cfg["kask_isimleri"] = dict(self._kask_isimleri)

            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                return True
            except Exception as e:
                return str(e)

    # ── Sektör belirleme ──

    def _sektor_bul_inlock(self, kask_mac):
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

    # ── Kask yönetimi ──

    def kask_guncelle(self, kask_mac, anchor_mac, rssi, sensor_data=None):
        with self.lock:
            now = time.time()
            if kask_mac not in self._kasklar:
                self._kasklar[kask_mac] = {
                    "rssi": {}, "sicaklik": None, "nem": None, "gaz": None,
                    "ivme_x": 0, "ivme_y": 0, "ivme_z": 0,
                    "flags": 0, "pil": None, "son_guncelleme": now,
                    "sektor": "BILINMIYOR", "sektor_guven": 0.0, "en_yakin_anchor": "",
                }
            k = self._kasklar[kask_mac]
            k["rssi"][anchor_mac] = rssi
            k["son_guncelleme"] = now
            if sensor_data:
                for key in ["sicaklik", "nem", "gaz", "ivme_x", "ivme_y", "ivme_z", "flags", "pil"]:
                    if key in sensor_data and sensor_data[key] is not None:
                        k[key] = sensor_data[key]
            en = max(k["rssi"], key=lambda m: k["rssi"][m])
            k["en_yakin_anchor"] = en
            sektor, guven = self._sektor_bul_inlock(kask_mac)
            k["sektor"] = sektor
            k["sektor_guven"] = guven

    def kask_isim_ver(self, mac, ad):
        with self.lock:
            self._kask_isimleri[mac] = ad
            return True

    # ── Durum JSON ──

    def durum_json(self):
        with self.lock:
            now = time.time()
            isciler = []
            for mac, k in sorted(self._kasklar.items()):
                sn = now - k["son_guncelleme"]
                isciler.append({
                    "mac": mac,
                    "ad": self._kask_isimleri.get(mac, mac[-4:]),
                    "sektor": k.get("sektor", "BILINMIYOR"),
                    "sektor_guven": k.get("sektor_guven", 0.0),
                    "anlik": sn < 10,
                    "son_sn": int(sn),
                    "en_yakin_anchor": self._anchor_ad.get(k.get("en_yakin_anchor", ""), k.get("en_yakin_anchor", "")[-4:]),
                    "sicaklik": k.get("sicaklik"),
                    "nem": k.get("nem"),
                    "gaz": k.get("gaz"),
                    "flags": k.get("flags", 0),
                    "pil": k.get("pil"),
                    "ivme_x": k.get("ivme_x", 0),
                    "ivme_y": k.get("ivme_y", 0),
                    "ivme_z": k.get("ivme_z", 0),
                })

            sektor_ozet = {}
            for sid, sinfo in self._sektorler.items():
                sayi = sum(1 for k in self._kasklar.values() if k.get("sektor") == sid)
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
                    "mac": mac, "ad": ad, "sektor": sektor,
                    "koordinat": koordinat,
                    "aktif": True,
                })

            return {
                "durum": self._durum,
                "isciler": isciler,
                "anchorlar": anchor_list,
                "sektorler": {
                    sid: {"ad": sinfo.get("ad", sid), "tehlike": sinfo.get("tehlike", "bilinmiyor"),
                          "renk": sinfo.get("renk", "#888"), "aciklama": sinfo.get("aciklama", "")}
                    for sid, sinfo in self._sektorler.items()
                },
                "sektor_ozet": sektor_ozet,
                "ayarlar": {"rssi_esik": self._rssi_esik, "gecis_farki": self._gecis_farki,
                            "zaman_asimi": self._zaman_asimi},
                "zaman": now,
            }


# ═══════════════════════════════════════════════════════
# KÜRESEL DEĞİŞKENLER
# ═══════════════════════════════════════════════════════

model = RTLSModel()
_calisiyor = True
ws_bagintilar = set()
log_kuyrugu = queue.Queue()


# ═══════════════════════════════════════════════════════
# LOG
# ═══════════════════════════════════════════════════════

def log(seviye, msg):
    t = time.strftime("%H:%M:%S")
    print(f"[{t}] [{seviye}] {msg}")
    log_kuyrugu.put({"zaman": t, "seviye": seviye, "mesaj": msg})


# ═══════════════════════════════════════════════════════
# SERİ PORT PARSE
# ═══════════════════════════════════════════════════════

def parse_line(line):
    global _calisiyor
    if not line:
        return
    if line.startswith("NEW_NODE:"):
        mac = line.split(":")[1]
        model.anchor_ekle(mac)
        log("KESIF", f"Yeni anchor: {mac[-4:]}")
    elif line.startswith("D:"):
        parts = line.split(":")
        if len(parts) < 4:
            return
        a_mac, k_mac = parts[1], parts[2]
        model.anchor_ekle(a_mac)
        if len(parts) >= 13:
            try:
                a_rssi = int(parts[3])
                sensor = {
                    "sicaklik": float(parts[5]) if parts[5] else None,
                    "nem": float(parts[6]) if parts[6] else None,
                    "gaz": int(parts[7]) if parts[7] else None,
                    "ivme_x": int(parts[8]), "ivme_y": int(parts[9]), "ivme_z": int(parts[10]),
                    "flags": int(parts[11]), "pil": int(parts[12]) if parts[12] else None,
                }
                model.kask_guncelle(k_mac, a_mac, a_rssi, sensor)
                if sensor["flags"] > 0:
                    flag_isim = {1: "ACIL BUTON", 2: "DUSME", 4: "GAZ ALARMI", 8: "SICAKLIK ALARMI"}
                    aktif = [flag_isim[b] for b in [1, 2, 4, 8] if sensor["flags"] & b]
                    log("ALARM", f"{k_mac[-4:]}: {', '.join(aktif)}")
            except (ValueError, IndexError) as e:
                log("HATA", f"Parse hatasi: {e}")
        else:
            try:
                model.kask_guncelle(k_mac, a_mac, int(parts[3]))
            except ValueError:
                pass
    elif line.startswith("ALARM:"):
        log("ALARM", line[6:])


# ═══════════════════════════════════════════════════════
# SERİ PORT OKUYUCU (thread)
# ═══════════════════════════════════════════════════════

# Seri port komut gönderme (seri port referansını thread-safe yapamayız,
# ama ser port açıkken yazma işlemi genelde sorunsuz)
_ser_port = None
_ser_lock = threading.Lock()

def seri_port_komut(komut: str):
    """Seri porta komut gönder"""
    with _ser_lock:
        global _ser_port
        if _ser_port and _ser_port.is_open:
            _ser_port.write((komut + "\n").encode())
            log("KOMUT", f"Seri porta gönderildi: {komut}")
            return True
        log("HATA", "Seri port açık değil, komut gönderilemedi")
        return False


def veri_okuyucu():
    """Seri port veya WiFi üzerinden veri oku"""
    global _calisiyor
    if args.simulasyon:
        simulasyon_calistir()
        return
    if args.wifi:
        wifi_reader()
    else:
        serial_reader()


def serial_reader():
    global _calisiyor, _ser_port
    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.5)
        with _ser_lock:
            _ser_port = ser
        log("SISTEM", f"Seri port: {args.port} ({args.baud} bps)")
    except Exception as e:
        log("HATA", f"Seri port açılamadı: {e}")
        return
    while _calisiyor:
        try:
            line = ser.readline().decode('utf-8', errors='ignore').strip()
            if line:
                parse_line(line)
        except serial.SerialException:
            break
        except:
            break
    try:
        ser.close()
    except:
        pass
    with _ser_lock:
        _ser_port = None
    log("SISTEM", "Seri port okuyucu durdu")


def wifi_reader():
    """Merkez ESP32'ye HTTP ile bağlan, /api/raporlar endpoint'ini poll et"""
    global _calisiyor
    import urllib.request
    import urllib.error

    base_url = f"http://{args.merkez_ip}:{args.merkez_port}"
    log("WIFI", f"Merkeze bağlanıyor: {base_url}")

    deneme = 0
    while _calisiyor and deneme < 30:
        try:
            req = urllib.request.Request(f"{base_url}/api/durum")
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.loads(r.read().decode())
                log("WIFI", f"Merkeze bağlandı ({len(data.get('raporlar', []))} rapor)")
                break
        except Exception as e:
            deneme += 1
            if deneme % 5 == 0:
                log("WIFI", f"Bağlanamadı ({deneme}): {e}")
            time.sleep(1)
    else:
        log("HATA", "Merkeze bağlanamadı, WiFi modu iptal")
        return

    # Poll döngüsü
    son_id = 0
    while _calisiyor:
        try:
            req = urllib.request.Request(f"{base_url}/api/raporlar?son_id={son_id}")
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.loads(r.read().decode())
                for rapor in data.get("raporlar", []):
                    # Merkez JSON formatını D: satırına çevir
                    line = rapor_parcala(rapor)
                    if line:
                        parse_line(line)
                    son_id = rapor.get("id", son_id)
        except Exception as e:
            log("WIFI", f"Poll hatası: {e}")
            time.sleep(3)
            continue
        time.sleep(0.2)

    log("SISTEM", "WiFi okuyucu durdu")


def rapor_parcala(rapor: dict) -> str | None:
    """Merkez JSON raporunu D: formatına çevir"""
    try:
        a_mac = rapor.get("anchor_mac", "")
        k_mac = rapor.get("kask_mac", "")
        a_rssi = rapor.get("anchor_rssi", 0)
        k_rssi = rapor.get("kask_rssi", 0)
        t = rapor.get("sicaklik", "")
        h = rapor.get("nem", "")
        g = rapor.get("gaz", 0)
        ix = rapor.get("ivme_x", 0)
        iy = rapor.get("ivme_y", 0)
        iz = rapor.get("ivme_z", 0)
        f = rapor.get("flags", 0)
        p = rapor.get("pil", "")
        return f"D:{a_mac}:{k_mac}:{a_rssi}:{k_rssi}:{t}:{h}:{g}:{ix}:{iy}:{iz}:{f}:{p}"
    except:
        return None


# ═══════════════════════════════════════════════════════
# SİMÜLASYON
# ═══════════════════════════════════════════════════════

def simulasyon_calistir():
    global _calisiyor
    import random as rnd
    log("SIMULASYON", "Başlatılıyor...")
    model._durum = "TAKIP"
    fake_config = {
        "sektorler": [
            {"id": "GIRIS", "ad": "Giriş Holü", "tehlike": "dusuk",
             "renk": "#16c79a", "anchor_mac_list": ["SIM_ANK_01", "SIM_ANK_02"]},
            {"id": "A_KATI", "ad": "A Katı (Üretim)", "tehlike": "orta",
             "renk": "#f5a623", "anchor_mac_list": ["SIM_ANK_03", "SIM_ANK_04"]},
            {"id": "B_KATI", "ad": "B Katı (Derin)", "tehlike": "yuksek",
             "renk": "#e94560", "anchor_mac_list": ["SIM_ANK_05"]},
            {"id": "C_KATI", "ad": "C Katı (Keşif)", "tehlike": "kritik",
             "renk": "#ff4757", "anchor_mac_list": ["SIM_ANK_06"]},
        ],
        "anchorlar": {
            "SIM_ANK_01": {"ad": "Giris-1", "sektor": "GIRIS"},
            "SIM_ANK_02": {"ad": "Giris-2", "sektor": "GIRIS"},
            "SIM_ANK_03": {"ad": "A-Kat-1", "sektor": "A_KATI"},
            "SIM_ANK_04": {"ad": "A-Kat-2", "sektor": "A_KATI"},
            "SIM_ANK_05": {"ad": "B-Kat-1", "sektor": "B_KATI"},
            "SIM_ANK_06": {"ad": "C-Kat-1", "sektor": "C_KATI"},
        }
    }
    model.config_yukle(fake_config)
    log("SIMULASYON", "3 kask simüle ediliyor...")
    t = 0
    anchor_positions = {
        "SIM_ANK_01": [0, 0, 0], "SIM_ANK_02": [3, 0, 0],
        "SIM_ANK_03": [10, 0, 0], "SIM_ANK_04": [13, 2, 0],
        "SIM_ANK_05": [20, 5, -10], "SIM_ANK_06": [30, 3, -20],
    }
    while _calisiyor:
        for ki, (kask_mac, kx_ofs, ky_ofs, kz_ofs, phase) in enumerate([
            ("SIM_KASK_01", 5, 0, 0, 0.3),
            ("SIM_KASK_02", 8, 2, -2, 0.2),
            ("SIM_KASK_03", 12, -1, -5, 0.15),
        ]):
            kx = kx_ofs + 15 * (0.5 + 0.5 * math.sin(t * phase))
            ky = ky_ofs + 3 * math.sin(t * (phase * 1.5))
            kz = kz_ofs + 5 * math.sin(t * 0.1)
            for a_mac, a_pos in anchor_positions.items():
                d = math.sqrt((kx - a_pos[0])**2 + (ky - a_pos[1])**2 + (kz - a_pos[2])**2)
                rssi = int(-42 - 10 * 2.2 * math.log10(max(0.1, d)) + rnd.gauss(0, 2))
                flags = 0
                if ki == 0 and t > 20 and rnd.random() < 0.005:
                    flags = 1
                sim_line = (f"D:{a_mac}:{kask_mac}:{rssi}:-50:"
                            f"{25 + rnd.random() * 5:.1f}:{40 + rnd.random() * 20:.0f}:"
                            f"{rnd.randint(200, 1000)}:{rnd.randint(-500, 500)}:"
                            f"{rnd.randint(-500, 500)}:{rnd.randint(-500, 500)}:{flags}:100")
                parse_line(sim_line)
        t += 0.05
        time.sleep(0.1)


# ═══════════════════════════════════════════════════════
# FASTAPI UYGULAMASI
# ═══════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Başlangıç
    log("SISTEM", "RTLS API v4 başlatılıyor...")
    if os.path.exists(_config_yolu):
        try:
            with open(_config_yolu) as f:
                cfg = json.load(f)
            model.config_yukle(cfg)
            log("SISTEM", f"Config yüklendi: {len(cfg.get('sektorler', []))} sektör")
        except Exception as e:
            log("UYARI", f"Config yüklenemedi: {e}")
    else:
        log("UYARI", f"Config bulunamadı: {_config_yolu}")

    kaynak = "WiFi" if args.wifi else ("SİMÜLASYON" if args.simulasyon else f"Seri port: {args.port}")
    thread = threading.Thread(target=veri_okuyucu, daemon=True)
    thread.start()

    log("SISTEM", f"  Kaynak: {kaynak}")
    log("SISTEM", f"  API: http://{args.host}:{args.api_port}")

    # Arka plan yayıncıları başlat
    async def durum_yayini():
        while _calisiyor:
            if ws_bagintilar:
                try:
                    data = json.dumps(model.durum_json(), default=str)
                    await asyncio.gather(
                        *(ws.send_text(data) for ws in ws_bagintilar.copy()),
                        return_exceptions=True
                    )
                except Exception:
                    pass
            await asyncio.sleep(1)

    async def log_yayini():
        while _calisiyor:
            try:
                while True:
                    entry = log_kuyrugu.get_nowait()
                    if ws_bagintilar:
                        data = json.dumps({"tip": "log", **entry}, default=str)
                        await asyncio.gather(
                            *(ws.send_text(data) for ws in ws_bagintilar.copy()),
                            return_exceptions=True
                        )
            except queue.Empty:
                pass
            await asyncio.sleep(0.2)

    asyncio.create_task(durum_yayini())
    asyncio.create_task(log_yayini())

    yield

    # Kapanış
    global _calisiyor
    _calisiyor = False
    log("SISTEM", "Kapatılıyor...")


app = FastAPI(
    title="RTLS Maden Takip API",
    version="4.0",
    lifespan=lifespan,
)


# ── Pydantic Modeller ──

class AnchorCreate(BaseModel):
    mac: str
    ad: str = ""
    sektor: str = ""

class AnchorUpdate(BaseModel):
    ad: str | None = None
    sektor: str | None = None

class SektorCreate(BaseModel):
    id: str
    ad: str = ""
    tehlike: str = "bilinmiyor"
    renk: str = "#888"
    aciklama: str = ""

class SektorUpdate(BaseModel):
    ad: str | None = None
    tehlike: str | None = None
    renk: str | None = None
    aciklama: str | None = None

class KaskIsim(BaseModel):
    ad: str


# ═══════════════════════════════════════════════════════
# REST ENDPOINT'LER
# ═══════════════════════════════════════════════════════

# ── Durum ──

@app.get("/api/durum")
async def durum():
    return model.durum_json()


@app.get("/api/sistem")
async def sistem():
    """Sistem bilgisi ve istatistik"""
    d = model.durum_json()
    return {
        "durum": d["durum"],
        "isci_sayisi": len(d["isciler"]),
        "anlik_isci": sum(1 for i in d["isciler"] if i["anlik"]),
        "anchor_sayisi": len(d["anchorlar"]),
        "sektor_sayisi": len(d["sektorler"]),
        "aktif_alarm": sum(1 for i in d["isciler"] if i["flags"] > 0),
        "simulasyon": args.simulasyon,
    }


# ── Anchor CRUD ──

@app.get("/api/anchorlar")
async def anchor_listesi(sektor: str | None = None):
    d = model.durum_json()
    if sektor:
        return [a for a in d["anchorlar"] if a["sektor"] == sektor]
    return d["anchorlar"]


@app.post("/api/anchorlar")
async def anchor_ekle(data: AnchorCreate):
    model.anchor_ekle(data.mac, sektor_id=data.sektor, ad=data.ad or data.mac[-4:])
    model.config_kaydet()
    log("ANCHOR", f"{data.mac[-4:]} eklendi ({data.sektor or 'sektörsüz'})")
    return {"basarili": True, "mac": data.mac}


@app.patch("/api/anchorlar/{mac}")
async def anchor_guncelle(mac: str, data: AnchorUpdate):
    ok = model.anchor_guncelle(mac, ad=data.ad, sektor_id=data.sektor)
    if not ok:
        raise HTTPException(404, "Anchor bulunamadı")
    model.config_kaydet()
    log("ANCHOR", f"{mac[-4:]} güncellendi")
    return {"basarili": True}


@app.delete("/api/anchorlar/{mac}")
async def anchor_sil(mac: str):
    ok = model.anchor_sil(mac)
    if not ok:
        raise HTTPException(404, "Anchor bulunamadı")
    model.config_kaydet()
    log("ANCHOR", f"{mac[-4:]} silindi")
    return {"basarili": True}


# ── Kask ──

@app.get("/api/kasklar")
async def kask_listesi(sektor: str | None = None):
    d = model.durum_json()
    if sektor:
        return [i for i in d["isciler"] if i["sektor"] == sektor]
    return d["isciler"]


@app.put("/api/kasklar/{mac}/isim")
async def kask_isim_ver(mac: str, data: KaskIsim):
    model.kask_isim_ver(mac, data.ad)
    model.config_kaydet()
    log("KASK", f"{mac[-4:]} adı: {data.ad}")
    return {"basarili": True}


# ── Sektör CRUD ──

@app.get("/api/sektorler")
async def sektor_listesi():
    d = model.durum_json()
    result = []
    for sid, sinfo in d["sektorler"].items():
        sinfo["id"] = sid
        sinfo["isci_sayisi"] = d["sektor_ozet"].get(sid, {}).get("isci_sayisi", 0)
        result.append(sinfo)
    return result


@app.post("/api/sektorler")
async def sektor_ekle(data: SektorCreate):
    model.sektor_ekle(data.id, {
        "id": data.id, "ad": data.ad or data.id,
        "tehlike": data.tehlike, "renk": data.renk, "aciklama": data.aciklama,
    })
    model.config_kaydet()
    log("SEKTOR", f"{data.id} eklendi")
    return {"basarili": True, "id": data.id}


@app.patch("/api/sektorler/{sektor_id}")
async def sektor_guncelle(sektor_id: str, data: SektorUpdate):
    ok = model.sektor_guncelle(sektor_id, ad=data.ad, tehlike=data.tehlike,
                                renk=data.renk, aciklama=data.aciklama)
    if not ok:
        raise HTTPException(404, "Sektör bulunamadı")
    model.config_kaydet()
    log("SEKTOR", f"{sektor_id} güncellendi")
    return {"basarili": True}


@app.delete("/api/sektorler/{sektor_id}")
async def sektor_sil(sektor_id: str):
    ok = model.sektor_sil(sektor_id)
    if not ok:
        raise HTTPException(404, "Sektör bulunamadı")
    model.config_kaydet()
    log("SEKTOR", f"{sektor_id} silindi")
    return {"basarili": True}


# ── Config ──

@app.get("/api/konfig")
async def konfig_getir():
    try:
        with open(_config_yolu, encoding="utf-8") as f:
            return json.load(f)
    except:
        return {"sektorler": [], "anchorlar": {}}


@app.post("/api/konfig/kaydet")
async def konfig_kaydet():
    ok = model.config_kaydet()
    if ok is True:
        return {"basarili": True}
    raise HTTPException(500, f"Kayıt hatası: {ok}")


# ── Log ──

@app.get("/api/loglar")
async def loglar():
    logs = []
    try:
        while True:
            logs.append(log_kuyrugu.get_nowait())
    except queue.Empty:
        pass
    return logs[-50:]  # son 50 log


# ── Ayarlar ──

class Ayarlar(BaseModel):
    rssi_esik: int | None = None
    gecis_farki: int | None = None
    zaman_asimi: int | None = None

@app.patch("/api/ayarlar")
async def ayarlar_guncelle(data: Ayarlar):
    with model.lock:
        if data.rssi_esik is not None:
            model._rssi_esik = data.rssi_esik
        if data.gecis_farki is not None:
            model._gecis_farki = data.gecis_farki
        if data.zaman_asimi is not None:
            model._zaman_asimi = data.zaman_asimi
    model.config_kaydet()
    return {"basarili": True}


# ── Kalibrasyon ve Komutlar ──

import urllib.request
import urllib.error

@app.post("/api/kalibrasyon/baslat")
async def kalibrasyon_baslat():
    """Kalibrasyon moduna geç"""
    try:
        if args.wifi:
            url = f"http://{args.merkez_ip}:{args.merkez_port}/api/komut?cmd=kalibrasyon_baslat"
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode())
        else:
            seri_port_komut("START_CALIB")
            return {"basarili": True, "mesaj": "Kalibrasyon baslatildi"}
    except Exception as e:
        raise HTTPException(500, f"Kalibrasyon hatası: {e}")


@app.post("/api/kalibrasyon/bitir")
async def kalibrasyon_bitir():
    """Kalibrasyonu bitir, takip moduna geç"""
    try:
        if args.wifi:
            url = f"http://{args.merkez_ip}:{args.merkez_port}/api/komut?cmd=kalibrasyon_bitir"
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode())
        else:
            seri_port_komut("STOP_CALIB")
            return {"basarili": True, "mesaj": "Kalibrasyon bitti, takip modu"}
    except Exception as e:
        raise HTTPException(500, f"Kalibrasyon hatası: {e}")


@app.post("/api/sifirla")
async def sistem_sifirla():
    """Sistemi sıfırla (reset)"""
    try:
        if args.wifi:
            url = f"http://{args.merkez_ip}:{args.merkez_port}/api/komut?cmd=reset"
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode())
        else:
            seri_port_komut("RESET")
            return {"basarili": True, "mesaj": "Sistem sifirlandi"}
    except Exception as e:
        raise HTTPException(500, f"Sıfırlama hatası: {e}")


# ═══════════════════════════════════════════════════════
# WEBSOCKET (canlı durum + log yayını)
# ═══════════════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    ws_bagintilar.add(ws)
    log("WS", f"İstemci bağlandı ({len(ws_bagintilar)} toplam)")

    try:
        await ws.send_json({
            "tip": "merhaba", "mesaj": "RTLS API v4",
            "versiyon": 4, "simulasyon": args.simulasyon
        })

        while True:
            data = await ws.receive_json()
            komut = data.get("komut", "")

            if komut == "durum":
                await ws.send_json(model.durum_json())

            elif komut == "isim_degistir":
                tip = data.get("tip", "")
                mac = data.get("mac", "")
                yeni_ad = data.get("yeni_ad", "").strip()
                if not yeni_ad:
                    await ws.send_json({"tip": "hata", "mesaj": "İsim boş olamaz"})
                    continue
                ok = False
                if tip == "anchor":
                    ok = model.anchor_guncelle(mac, ad=yeni_ad)
                elif tip == "kask":
                    model.kask_isim_ver(mac, yeni_ad)
                    ok = True
                elif tip == "sektor":
                    ok = model.sektor_guncelle(mac, ad=yeni_ad)
                if ok:
                    model.config_kaydet()
                    await ws.send_json({"tip": "isim_degisti", "basarili": True,
                                        "veri": model.durum_json()})
                else:
                    await ws.send_json({"tip": "hata", "mesaj": "İsim değiştirilemedi"})

            elif komut == "config_yukle":
                if "config" in data:
                    model.config_yukle(data["config"])
                    model.config_kaydet()
                    await ws.send_json({"tip": "basarili", "mesaj": "Config yüklendi"})

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ws_bagintilar.discard(ws)
        log("WS", f"İstemci ayrıldı ({len(ws_bagintilar)} kaldı)")


# ── Durum ve log broadcast'ı (arka plan task) ──

# Periyodik durum ve log yayını — lifespan içinde başlatılıyor
    """Periyodik durum ve log yayını"""
    async def yayin():
        while _calisiyor:
            # Durum yayını
            if ws_bagintilar:
                try:
                    data = json.dumps(model.durum_json(), default=str)
                    await asyncio.gather(
                        *(ws.send_text(data) for ws in ws_bagintilar.copy()),
                        return_exceptions=True
                    )
                except Exception:
                    pass
            await asyncio.sleep(1)

    async def log_yayin():
        while _calisiyor:
            try:
                while True:
                    entry = log_kuyrugu.get_nowait()
                    if ws_bagintilar:
                        data = json.dumps({"tip": "log", **entry}, default=str)
                        await asyncio.gather(
                            *(ws.send_text(data) for ws in ws_bagintilar.copy()),
                            return_exceptions=True
                        )
            except queue.Empty:
                pass
            await asyncio.sleep(0.2)

    asyncio.create_task(yayin())
    asyncio.create_task(log_yayin())


# ── Web arayüz (inline) ──

# Web arayüzü static dosyalardan (ui/index.html)
ui_path = os.path.join(os.path.dirname(__file__), "ui")
if os.path.isdir(ui_path):
    app.mount("/", StaticFiles(directory=ui_path, html=True), name="ui")
else:
    @app.get("/")
    async def web_arayuz_fallback():
        return HTMLResponse("<h2>UI klasörü bulunamadı</h2><p>bridge/ui/index.html yüklenmemiş.</p>")


# ═══════════════════════════════════════════════════════
# ANA
# ═══════════════════════════════════════════════════════

if __name__ == "__main__":
    uvicorn.run(app, host=args.host, port=args.api_port, log_level="warning")
