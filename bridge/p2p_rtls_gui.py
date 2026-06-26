#!/usr/bin/env python3
"""
RTLS Maden Takip GUI v2 — Sektör Bazlı
========================================
Çoklu kask takibi, sektör haritası, anchor konfigürasyonu
"""

import sys, time, threading, serial, queue, json, os
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, simpledialog

# ==================== AYARLAR ====================
SERI_PORT = "/dev/ttyACM1"
BAUD_RATE = 115200
CONFIG_DOSYASI = os.path.join(os.path.dirname(__file__), "anchor_config.json")
# =================================================

mesaj_kuyrugu = queue.Queue()
calisiyor = False
ser = None

# Veri modeli
anchorlar = {}   # {mac: {"ad": str, "sektor": str, "durum": str}}
kasklar = {}     # {mac: {"ad": str, "rssi": {}, "sektor": str, "sektor_guven": 0.0, ...}}
sektorler = {}   # {sektor_id: {"ad": str, "tehlike": str, "renk": str}}

log_ekle = lambda msg: mesaj_kuyrugu.put(("LOG", msg))

# ── Config oku ──
def config_yukle():
    global sektorler, anchorlar
    if os.path.exists(CONFIG_DOSYASI):
        try:
            with open(CONFIG_DOSYASI) as f:
                cfg = json.load(f)
            for s in cfg.get("sektorler", []):
                sid = s["id"]
                sektorler[sid] = {
                    "ad": s.get("ad", sid),
                    "tehlike": s.get("tehlike", "bilinmiyor"),
                    "renk": s.get("renk", "#888"),
                }
                for a_mac in s.get("anchor_mac_list", []):
                    if a_mac not in anchorlar:
                        anchorlar[a_mac] = {"ad": a_mac[-4:], "sektor": sid, "durum": "TANIMLI"}
            for a_mac, a_info in cfg.get("anchorlar", {}).items():
                if a_mac not in anchorlar:
                    anchorlar[a_mac] = {"ad": a_info.get("ad", a_mac[-4:]), "sektor": a_info.get("sektor", "?"), "durum": "TANIMLI"}
                else:
                    anchorlar[a_mac]["ad"] = a_info.get("ad", anchorlar[a_mac]["ad"])
                    anchorlar[a_mac]["sektor"] = a_info.get("sektor", anchorlar[a_mac].get("sektor", "?"))
            log_ekle(f"[CONFIG] {len(sektorler)} sektor, {len(anchorlar)} anchor yuklendi")
        except Exception as e:
            log_ekle(f"[CONFIG] Hata: {e}")


def serial_reader():
    """Arka planda seri port dinler"""
    global ser, calisiyor
    try:
        ser = serial.Serial(SERI_PORT, BAUD_RATE, timeout=0.5)
        log_ekle(f"[SISTEM] {SERI_PORT} acildi")
        calisiyor = True
    except Exception as e:
        mesaj_kuyrugu.put(("HATA", str(e)))
        return

    while calisiyor:
        try:
            line = ser.readline().decode('utf-8', errors='ignore').strip()
            if not line:
                continue
        except:
            break

        try:
            if line.startswith("NEW_NODE:"):
                mac = line.split(":")[1]
                if mac not in anchorlar:
                    sektor_adi = "?"
                    # Config'de var mı kontrol et
                    for sid, sinfo in sektorler.items():
                        for a_m in anchorlar:
                            if a_m == mac and anchorlar[a_m].get("sektor") == sid:
                                sektor_adi = sinfo["ad"]
                                break
                    anchorlar[mac] = {"ad": mac[-4:], "sektor": sektor_adi, "durum": "KESFEDILDI"}
                    log_ekle(f"[KESIF] Anchor: {mac[-4:]}")
                else:
                    anchorlar[mac]["durum"] = "AKTIF"
                mesaj_kuyrugu.put(("GUNCELLE",))
                continue

            if line.startswith("D:"):
                parts = line.split(":")
                if len(parts) >= 4:
                    a_mac, k_mac, rssi_str = parts[1], parts[2], parts[3]

                    # Anchor
                    if a_mac not in anchorlar:
                        anchorlar[a_mac] = {"ad": a_mac[-4:], "sektor": "?", "durum": "KESFEDILDI"}
                    anchorlar[a_mac]["durum"] = "AKTIF"

                    # Kask
                    if k_mac not in kasklar:
                        kasklar[k_mac] = {
                            "ad": k_mac[-4:], "rssi": {},
                            "sektor": "BILINMIYOR", "sektor_guven": 0.0,
                            "son_guncelleme": time.time(),
                            "sicaklik": None, "nem": None, "gaz": None,
                            "flags": 0, "pil": None,
                        }
                        log_ekle(f"[KASK] Yeni: {k_mac[-4:]}")

                    k = kasklar[k_mac]
                    k["rssi"][a_mac] = int(rssi_str)
                    k["son_guncelleme"] = time.time()

                    # Sensör verileri (yeni format)
                    if len(parts) >= 13:
                        try:
                            k["sicaklik"] = float(parts[5]) if parts[5] else None
                            k["nem"] = float(parts[6]) if parts[6] else None
                            k["gaz"] = int(parts[7]) if parts[7] else None
                            k["flags"] = int(parts[11])
                            k["pil"] = int(parts[12]) if parts[12] else None
                        except ValueError:
                            pass

                    # Sektör belirle
                    en_iyi = max(k["rssi"], key=lambda m: k["rssi"][m])
                    en_rssi = k["rssi"][en_iyi]
                    esik = -85

                    if en_rssi < esik:
                        k["sektor"] = "SINYAL_ZAYIF"
                        k["sektor_guven"] = 0.0
                    else:
                        a_sektor = anchorlar.get(en_iyi, {}).get("sektor", "?")
                        for sid, sinfo in sektorler.items():
                            if sid == a_sektor or sinfo["ad"] == a_sektor:
                                k["sektor"] = sinfo["ad"]
                                k["sektor_guven"] = round(min(1.0, max(0.0, (en_rssi + 100) / 30)), 2)
                                break
                        else:
                            k["sektor"] = a_sektor if a_sektor != "?" else "BILINMIYOR"
                            k["sektor_guven"] = 0.5

                    mesaj_kuyrugu.put(("GUNCELLE",))

            if "MOD:TAKIP" in line:
                log_ekle("[SISTEM] Takip modu aktif")
            elif "MOD:KALIBRASYON" in line:
                log_ekle("[SISTEM] Kalibrasyon basladi")

        except Exception as e:
            log_ekle(f"[HATA] Parse: {e}")

    if ser:
        try: ser.close()
        except: pass
    mesaj_kuyrugu.put(("DURUM", "BAGLI_DEGIL"))
    calisiyor = False


# ── Renk paleti ──
TEHLIKE_RENK = {
    "dusuk": "#16c79a",
    "orta": "#f5a623",
    "yuksek": "#e94560",
    "bilinmiyor": "#888888",
}

class RTLSApp:
    def __init__(self, root):
        self.root = root
        root.title("RTLS Maden Takip v2 — Sektör Bazlı")
        root.geometry("1000x700")
        root.minsize(800, 600)

        self.bg = "#1a1a2e"
        self.fg = "#e0e0e0"
        self.accent = "#0f3460"
        self.green = "#16c79a"
        self.red = "#e94560"
        self.yellow = "#f5a623"

        root.configure(bg=self.bg)
        self.style = ttk.Style()
        self.style.theme_use("clam")
        self._setup_styles()
        self._build_ui()
        self._bind_events()

        # Config yükle
        config_yukle()

        # Periyodik güncelleme
        self.guncelle()

    def _setup_styles(self):
        s = self.style
        s.configure("TFrame", background=self.bg)
        s.configure("TLabel", background=self.bg, foreground=self.fg, font=("Segoe UI", 10))
        s.configure("TButton", font=("Segoe UI", 10, "bold"))
        s.configure("Treeview", background="#16213e", foreground=self.fg,
                     fieldbackground="#16213e", rowheight=28)
        s.configure("Treeview.Heading", background=self.accent, foreground=self.fg,
                     font=("Segoe UI", 10, "bold"))
        s.map("Treeview", background=[("selected", self.accent)])

    def _build_ui(self):
        # ── ÜST PANEL ──
        ust = tk.Frame(self.root, bg=self.bg)
        ust.pack(fill=tk.X, padx=10, pady=6)

        tk.Label(ust, text="RTLS Maden Takip", font=("Segoe UI", 16, "bold"),
                 bg=self.bg, fg=self.green).pack(side=tk.LEFT)
        tk.Label(ust, text="v2 — Sektör Bazlı", font=("Segoe UI", 10),
                 bg=self.bg, fg=self.yellow).pack(side=tk.LEFT, padx=6)

        self.durum_label = tk.Label(ust, text="BAĞLI DEĞİL", font=("Segoe UI", 10, "bold"),
                                     bg=self.bg, fg=self.red)
        self.durum_label.pack(side=tk.RIGHT)

        # ── KONTROL ──
        kontrol = tk.Frame(self.root, bg=self.bg)
        kontrol.pack(fill=tk.X, padx=10, pady=2)

        tk.Label(kontrol, text="Port:", bg=self.bg, fg=self.fg).pack(side=tk.LEFT)
        self.port_var = tk.StringVar(value=SERI_PORT)
        tk.Entry(kontrol, textvariable=self.port_var, width=16,
                  bg="#16213e", fg=self.fg, insertbackground=self.fg,
                  relief=tk.FLAT, font=("Segoe UI", 10)).pack(side=tk.LEFT, padx=4)

        self.baglan_btn = tk.Button(kontrol, text="BAĞLAN", command=self.baglan,
                                     bg=self.accent, fg=self.fg,
                                     font=("Segoe UI", 9, "bold"), relief=tk.FLAT,
                                     padx=12, pady=2, cursor="hand2")
        self.baglan_btn.pack(side=tk.LEFT, padx=4)

        self.config_btn = tk.Button(kontrol, text="⚙ CONFIG", command=self.config_duzenle,
                                     bg="#533483", fg=self.fg,
                                     font=("Segoe UI", 9, "bold"), relief=tk.FLAT,
                                     padx=10, pady=2, cursor="hand2")
        self.config_btn.pack(side=tk.LEFT, padx=4)

        self.durum_text = tk.Label(kontrol, text="Beklemede", bg=self.bg, fg=self.fg,
                                    font=("Segoe UI", 10))
        self.durum_text.pack(side=tk.LEFT, padx=10)

        # ── İÇERİK ──
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=2)

        # ── Sektör Haritası ──
        sektor_frame = tk.Frame(self.notebook, bg=self.bg)
        self.notebook.add(sektor_frame, text="  🗺 Sektörler  ")

        self.sektor_canvas = tk.Canvas(sektor_frame, bg="#0d1117", highlightthickness=0)
        self.sektor_canvas.pack(fill=tk.BOTH, expand=True)

        # ── İşçiler ──
        isciler_frame = tk.Frame(self.notebook, bg=self.bg)
        self.notebook.add(isciler_frame, text="  🪖 İşçiler  ")

        cols = ("İsim", "Sektör", "Güven", "RSSI", "Sıcaklık", "Nem", "Gaz", "Durum", "MAC")
        self.isciler_tree = ttk.Treeview(isciler_frame, columns=cols, show="headings", height=10)
        for c, w in zip(cols, [80, 100, 60, 60, 60, 50, 60, 80, 160]):
            self.isciler_tree.heading(c, text=c)
            self.isciler_tree.column(c, width=w)

        scroll_i = ttk.Scrollbar(isciler_frame, orient=tk.VERTICAL, command=self.isciler_tree.yview)
        self.isciler_tree.configure(yscrollcommand=scroll_i.set)
        self.isciler_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll_i.pack(side=tk.RIGHT, fill=tk.Y)
        self.isciler_tree.bind("<Double-1>", self.isim_duzenle_kask)

        # ── Anchor'lar ──
        anchor_frame = tk.Frame(self.notebook, bg=self.bg)
        self.notebook.add(anchor_frame, text="  📡 Anchor'lar  ")

        cols_a = ("MAC", "İsim", "Sektör", "Durum")
        self.anchor_tree = ttk.Treeview(anchor_frame, columns=cols_a, show="headings", height=10)
        for c, w in zip(cols_a, [180, 120, 120, 100]):
            self.anchor_tree.heading(c, text=c)
            self.anchor_tree.column(c, width=w)

        scroll_a = ttk.Scrollbar(anchor_frame, orient=tk.VERTICAL, command=self.anchor_tree.yview)
        self.anchor_tree.configure(yscrollcommand=scroll_a.set)
        self.anchor_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll_a.pack(side=tk.RIGHT, fill=tk.Y)
        self.anchor_tree.bind("<Double-1>", self.isim_duzenle_anchor)

        # ── Log ──
        log_frame = tk.Frame(self.notebook, bg=self.bg)
        self.notebook.add(log_frame, text="  📋 Log  ")
        self.log_text = scrolledtext.ScrolledText(log_frame, bg="#0d1117", fg="#c9d1d9",
                                                   insertbackground=self.fg,
                                                   font=("Consolas", 9), relief=tk.FLAT,
                                                   state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log("RTLS Maden Takip v2 baslatildi.")

    def _bind_events(self):
        self.root.protocol("WM_DELETE_WINDOW", self.kapat)
        self.root.bind("<Configure>", lambda e: self._sektor_harita_ciz())

    def log(self, msg):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def baglan(self):
        global SERI_PORT, calisiyor, ser
        if calisiyor:
            calisiyor = False
            self.baglan_btn.configure(text="BAĞLAN", bg=self.accent)
            self.durum_label.configure(text="BAĞLI DEĞİL", fg=self.red)
            self.log("[SISTEM] Baglanti kesildi")
            return

        SERI_PORT = self.port_var.get()
        self.baglan_btn.configure(text="BAĞLANIYOR...", bg="#533483")
        self.log(f"[SISTEM] {SERI_PORT} baglaniyor...")

        t = threading.Thread(target=serial_reader, daemon=True)
        t.start()
        time.sleep(2)

        if calisiyor:
            self.baglan_btn.configure(text="BAĞLANTIYI KES", bg=self.red)
            self.durum_label.configure(text="BAĞLI", fg=self.green)
        else:
            self.baglan_btn.configure(text="BAĞLAN", bg=self.accent)
            self.log("[HATA] Baglanti basarisiz!")

    def config_duzenle(self):
        """Config dosyasını düzenleme penceresi"""
        win = tk.Toplevel(self.root)
        win.title("Anchor / Sektör Konfigürasyonu")
        win.geometry("600x500")
        win.configure(bg=self.bg)
        win.transient(self.root)

        text = scrolledtext.ScrolledText(win, bg="#0d1117", fg="#c9d1d9",
                                          font=("Consolas", 10), relief=tk.FLAT)
        text.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        try:
            with open(CONFIG_DOSYASI) as f:
                text.insert(tk.END, f.read())
        except:
            text.insert(tk.END, "{}")

        def kaydet():
            try:
                content = text.get(1.0, tk.END)
                json.loads(content)  # validate
                with open(CONFIG_DOSYASI, "w") as f:
                    f.write(content)
                config_yukle()
                self.log(f"[CONFIG] Kaydedildi ve yeniden yuklendi")
                self._sektor_harita_ciz()
                win.destroy()
            except json.JSONDecodeError as e:
                messagebox.showerror("JSON Hatası", str(e))

        btn_frame = tk.Frame(win, bg=self.bg)
        btn_frame.pack(fill=tk.X, padx=10, pady=5)

        tk.Button(btn_frame, text="💾 KAYDET & YENİDEN YÜKLE", command=kaydet,
                  bg=self.green, fg="#000", font=("Segoe UI", 10, "bold"),
                  relief=tk.FLAT, padx=15, pady=4, cursor="hand2").pack(side=tk.LEFT)
        tk.Button(btn_frame, text="İPTAL", command=win.destroy,
                  bg=self.red, fg="#fff", font=("Segoe UI", 10, "bold"),
                  relief=tk.FLAT, padx=15, pady=4, cursor="hand2").pack(side=tk.RIGHT)

    def isim_duzenle_anchor(self, event):
        item = self.anchor_tree.selection()
        if not item: return
        degerler = self.anchor_tree.item(item[0], "values")
        if not degerler: return
        mac = degerler[0]
        self._dialog_isim(mac, anchorlar, "Anchor ismi:")

    def isim_duzenle_kask(self, event):
        item = self.isciler_tree.selection()
        if not item: return
        degerler = self.isciler_tree.item(item[0], "values")
        if not degerler: return
        mac = degerler[-1]
        self._dialog_isim(mac, kasklar, "Isci ismi:")

    def _dialog_isim(self, mac, data_dict, baslik):
        if mac not in data_dict: return
        dialog = tk.Toplevel(self.root)
        dialog.title("Isim Duzenle")
        dialog.geometry("300x130")
        dialog.configure(bg=self.bg)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text=baslik, bg=self.bg, fg=self.fg,
                 font=("Segoe UI", 10)).pack(pady=8)
        var = tk.StringVar(value=data_dict[mac].get("ad", mac[-4:]))
        entry = tk.Entry(dialog, textvariable=var, bg="#16213e", fg=self.fg,
                          insertbackground=self.fg, font=("Segoe UI", 11),
                          relief=tk.FLAT, width=25)
        entry.pack(pady=4)
        entry.select_range(0, tk.END)
        entry.focus()

        def kaydet():
            data_dict[mac]["ad"] = var.get().strip() or mac[-4:]
            self.log(f"[ISIM] {mac[-4:]} -> {data_dict[mac]['ad']}")
            dialog.destroy()

        tk.Button(dialog, text="KAYDET", command=kaydet,
                  bg=self.green, fg="#000", font=("Segoe UI", 10, "bold"),
                  relief=tk.FLAT, padx=20, pady=4, cursor="hand2").pack(pady=8)

    # ── SEKTÖR HARİTASI ──

    def _sektor_harita_ciz(self):
        """Sektör haritasını Canvas'a çiz"""
        c = self.sektor_canvas
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 50 or h < 50:
            return

        # Sektör kutuları
        sektor_list = list(sektorler.values())
        if not sektor_list:
            c.create_text(w//2, h//2, text="Config yüklenmedi / Sektör tanımlı değil",
                          fill="#888", font=("Segoe UI", 12))
            return

        cols = max(1, min(3, len(sektor_list)))
        rows = (len(sektor_list) + cols - 1) // cols
        bx, by = w // cols, (h - 40) // rows

        for i, (sid, sinfo) in enumerate(sektorler.items()):
            col = i % cols
            row = i // cols
            x0, y0 = col * bx + 5, row * by + 5
            x1, y1 = (col + 1) * bx - 5, (row + 1) * by - 5

            renk = TEHLIKE_RENK.get(sinfo.get("tehlike", "bilinmiyor"), "#888")
            c.create_rectangle(x0, y0, x1, y1, fill=renk, outline="#333", width=1)

            # Sektör adı
            c.create_text((x0 + x1) // 2, y0 + 16, text=sinfo.get("ad", sid),
                          fill="#fff", font=("Segoe UI", 11, "bold"))

            # Tehlike seviyesi
            c.create_text((x0 + x1) // 2, y0 + 34,
                          text=f"[{sinfo.get('tehlike', '?').upper()}]",
                          fill="#000", font=("Segoe UI", 8, "bold"))

            # Bu sektördeki işçiler
            isci_sayisi = sum(1 for k in kasklar.values() if k.get("sektor") == sinfo.get("ad", sid))
            c.create_text((x0 + x1) // 2, y0 + 50,
                          text=f"👷 {isci_sayisi} işçi",
                          fill="#fff" if isci_sayisi > 0 else "#888",
                          font=("Segoe UI", 10))

            # Anchor listesi
            a_list = [a["ad"] for a in anchorlar.values() if a.get("sektor") == sid or a.get("sektor") == sinfo.get("ad")]
            if a_list:
                c.create_text((x0 + x1) // 2, y1 - 14,
                              text=f"📡 {', '.join(a_list)}",
                              fill="#ccc", font=("Segoe UI", 8))

        # Alt bilgi
        toplam = sum(1 for k in kasklar.values() if time.time() - k.get("son_guncelleme", 0) < 10)
        c.create_text(w // 2, h - 5, text=f"Toplam: {len(kasklar)} kask ({toplam} anlık)",
                      fill="#888", font=("Segoe UI", 9))

    def guncelle(self):
        """Periyodik güncelleme"""
        try:
            while True:
                msg = mesaj_kuyrugu.get_nowait()
                if msg[0] == "LOG":
                    self.log(msg[1])
                elif msg[0] == "HATA":
                    self.log(f"[HATA] {msg[1]}")
                    self.durum_label.configure(text="HATA", fg=self.red)
                elif msg[0] == "DURUM":
                    self.durum_label.configure(text=msg[1], fg=self.red)
                elif msg[0] == "GUNCELLE":
                    self._tablolari_guncelle()
                    self._sektor_harita_ciz()
        except queue.Empty:
            pass
        self.root.after(500, self.guncelle)

    def _tablolari_guncelle(self):
        """Treeview'ları güncelle"""
        now = time.time()

        # ── İşçiler ──
        self.isciler_tree.delete(*self.isciler_tree.get_children())
        for mac, k in sorted(kasklar.items(), key=lambda x: x[1].get("ad", "")):
            ad = k.get("ad", mac[-4:])
            sektor = k.get("sektor", "?")
            guven = k.get("sektor_guven", 0.0)
            en_rssi = max(k.get("rssi", {}).values()) if k.get("rssi") else 0
            sicaklik = f"{k.get('sicaklik', '')}°C" if k.get("sicaklik") is not None else "-"
            nem = f"%{k.get('nem', '')}" if k.get("nem") is not None else "-"
            gaz = f"{k.get('gaz', '')}" if k.get("gaz") else "-"
            flags = k.get("flags", 0)
            durum = "ANLIK" if now - k.get("son_guncelleme", now) < 5 else "GECIKME"
            if flags & 1: durum += " 🆘"
            if flags & 4: durum += " ☠"
            if flags & 8: durum += " 🌡"

            guven_str = f"%{int(guven * 100)}" if guven > 0 else "-"
            self.isciler_tree.insert("", tk.END,
                values=(ad, sektor, guven_str, f"{en_rssi} dBm", sicaklik, nem, gaz, durum, mac))

        # ── Anchor'lar ──
        self.anchor_tree.delete(*self.anchor_tree.get_children())
        for mac, a in sorted(anchorlar.items(), key=lambda x: x[1].get("ad", "")):
            ad = a.get("ad", mac[-4:])
            sektor_adi = a.get("sektor", "?")
            if sektor_adi in sektorler:
                sektor_adi = sektorler[sektor_adi].get("ad", sektor_adi)
            durum = a.get("durum", "?")
            self.anchor_tree.insert("", tk.END, values=(mac, ad, sektor_adi, durum))

    def kapat(self):
        global calisiyor
        calisiyor = False
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = RTLSApp(root)
    root.mainloop()
