/*
 * ESP32 MERKEZ v10 — Web Arayüzlü Merkez İstasyonu (Anchor İsimli + Tehlike Bölgesi)
 *
 * WiFi AP: "RTLS-MERKEZ" / "maden2025"
 * Web: http://192.168.4.1
 * Seri: 115200 bps, D: formatında veri
 * ESP-NOW: Heartbeat + Rapor toplama + Tehlike broadcast
 */

#include <esp_now.h>
#include <WiFi.h>
#include <WebServer.h>
#include <esp_wifi.h>
#include <Preferences.h>

#if CONFIG_IDF_TARGET_ESP32
  #include "soc/soc.h"
  #include "soc/rtc_cntl_reg.h"
#endif

#define OLED_OPSIYONEL
#ifdef OLED_OPSIYONEL
  #include <Wire.h>
  #include <Adafruit_GFX.h>
  #include <Adafruit_SSD1306.h>
  #define SCREEN_W 128
  #define SCREEN_H 64
  #define OLED_ADDR 0x3C
  Adafruit_SSD1306 disp(SCREEN_W, SCREEN_H, &Wire, -1);
#endif

#define PKT_RAPOR 3
#define PKT_HEARTBEAT 5
#define PKT_LED_KOMUT 8
#define PKT_TEHLIKE 11

typedef struct {
    uint8_t  tur; uint8_t  a_mac[6]; int8_t   a_rssi;
    uint8_t  k_mac[6]; int8_t   k_rssi;
    float    t; float h; uint16_t g;
    int16_t  ix, iy, iz; uint8_t f; uint8_t p;
} __attribute__((packed)) rapor_t;

typedef struct {
    uint8_t tur; uint8_t k_mac[6];
    uint8_t led_kirmizi:1; uint8_t led_yesil:1;
    uint8_t buzzer_on:1; uint8_t _rez:5;
} __attribute__((packed)) led_komut_t;

typedef struct { uint8_t tur; uint8_t anchor_mac[6]; uint8_t tehlike; } __attribute__((packed)) tehlike_pkt_t;

typedef struct { uint8_t tur; uint8_t o_mac[6]; int8_t rssi; } __attribute__((packed)) eski_t;

uint8_t bc[] = {0xFF,0xFF,0xFF,0xFF,0xFF,0xFF};
WebServer srv(80);

int mod = 0;
unsigned long son_rap = 0;
int kask_t = 0, ank_t = 0, relay_s = 0;
unsigned long son_hb = 0;

#define MAX_K 30
typedef struct { uint8_t m[6]; unsigned long t; bool a; } kayit_t;
kayit_t kasklar[MAX_K]; int kask_n = 0;
kayit_t ankler[MAX_K]; int ank_n = 0;

char son_msg[64] = ""; unsigned long son_msg_t = 0;

#define MAX_RAPOR 30
typedef struct {
    unsigned long id; unsigned long zaman;
    uint8_t a_mac[6]; int8_t a_rssi;
    uint8_t k_mac[6]; int8_t k_rssi;
    float t; float h; uint16_t g;
    int16_t ix, iy, iz;
    uint8_t flags; uint8_t pil;
} rapor_kayit_t;
rapor_kayit_t rapor_buffer[MAX_RAPOR];
int rapor_sayisi = 0; unsigned long rapor_id_counter = 0; int rapor_en_eski = 0;

struct AnchorInfo {
    uint8_t mac[6]; char ad[20]; char sektor[20]; uint8_t tehlike;
};
AnchorInfo anchor_isimleri[30]; int anchor_isim_sayisi = 0;

const char* getAnchorNameByMac(const uint8_t* mac) {
    for (int i = 0; i < anchor_isim_sayisi; i++)
        if (memcmp(anchor_isimleri[i].mac, mac, 6) == 0) return anchor_isimleri[i].ad;
    return "";
}

const char* getAnchorNameForWorker(const uint8_t* wm) {
    int li = -1; unsigned long lt = 0;
    int st = (rapor_sayisi < MAX_RAPOR) ? 0 : rapor_en_eski;
    for (int i = 0; i < rapor_sayisi; i++) {
        int idx = (st + i) % MAX_RAPOR;
        rapor_kayit_t* r = &rapor_buffer[idx];
        if (memcmp(r->k_mac, wm, 6) == 0 && r->zaman > lt) { lt = r->zaman; li = idx; }
    }
    if (li >= 0) return getAnchorNameByMac(rapor_buffer[li].a_mac);
    return "";
}

const char* getAnchorSektorForWorker(const uint8_t* wm) {
    int li = -1; unsigned long lt = 0;
    int st = (rapor_sayisi < MAX_RAPOR) ? 0 : rapor_en_eski;
    for (int i = 0; i < rapor_sayisi; i++) {
        int idx = (st + i) % MAX_RAPOR;
        rapor_kayit_t* r = &rapor_buffer[idx];
        if (memcmp(r->k_mac, wm, 6) == 0 && r->zaman > lt) { lt = r->zaman; li = idx; }
    }
    if (li >= 0)
        for (int i = 0; i < anchor_isim_sayisi; i++)
            if (memcmp(anchor_isimleri[i].mac, rapor_buffer[li].a_mac, 6) == 0)
                return anchor_isimleri[i].sektor;
    return "";
}

uint8_t getAnchorTehlike(const uint8_t* mac) {
    for (int i = 0; i < anchor_isim_sayisi; i++)
        if (memcmp(anchor_isimleri[i].mac, mac, 6) == 0) return anchor_isimleri[i].tehlike;
    return 0;
}

uint8_t getWorkerTehlike(const uint8_t* wm) {
    int li = -1; unsigned long lt = 0;
    int st = (rapor_sayisi < MAX_RAPOR) ? 0 : rapor_en_eski;
    for (int i = 0; i < rapor_sayisi; i++) {
        int idx = (st + i) % MAX_RAPOR;
        rapor_kayit_t* r = &rapor_buffer[idx];
        if (memcmp(r->k_mac, wm, 6) == 0 && r->zaman > lt) { lt = r->zaman; li = idx; }
    }
    if (li >= 0) return getAnchorTehlike(rapor_buffer[li].a_mac);
    return 0;
}

bool setAnchorTehlike(const uint8_t* mac, uint8_t seviye) {
    for (int i = 0; i < anchor_isim_sayisi; i++) {
        if (memcmp(anchor_isimleri[i].mac, mac, 6) == 0) {
            if (seviye > 2) seviye = 2;
            anchor_isimleri[i].tehlike = seviye;
            tehlike_pkt_t p; p.tur = PKT_TEHLIKE;
            memcpy(p.anchor_mac, mac, 6); p.tehlike = seviye;
            esp_now_send(bc, (uint8_t*)&p, sizeof(p));
            char buf[32]; char ms[13]; mac2s(mac, ms);
            sprintf(buf, "TEHLIKE:%s:%d", ms+6, seviye);
            msg(buf);
            saveAnchorConfig();
            return true;
        }
    }
    return false;
}

void mac2s(const uint8_t *m, char *o) { sprintf(o, "%02X%02X%02X%02X%02X%02X", m[0],m[1],m[2],m[3],m[4],m[5]); }
void msg(const char *s) { strncpy(son_msg, s, 63); son_msg_t = millis(); }

void rapor_buffer_ekle(const uint8_t* a_mac, int8_t a_rssi, const uint8_t* k_mac, int8_t k_rssi,
                       float t, float h, uint16_t g, int16_t ix, int16_t iy, int16_t iz,
                       uint8_t flags, uint8_t pil) {
    rapor_id_counter++; rapor_kayit_t* r = &rapor_buffer[rapor_en_eski];
    r->id = rapor_id_counter; r->zaman = millis();
    memcpy(r->a_mac,a_mac,6); r->a_rssi=a_rssi;
    memcpy(r->k_mac,k_mac,6); r->k_rssi=k_rssi;
    r->t=t; r->h=h; r->g=g; r->ix=ix; r->iy=iy; r->iz=iz; r->flags=flags; r->pil=pil;
    rapor_en_eski = (rapor_en_eski+1)%MAX_RAPOR;
    if(rapor_sayisi<MAX_RAPOR) rapor_sayisi++;
}

void kayit_ekle(kayit_t *tablo, int *n, int max, const uint8_t *m) {
    unsigned long nw = millis();
    for(int i=0;i<*n;i++){if(memcmp(tablo[i].m,m,6)==0){tablo[i].t=nw;tablo[i].a=true;return;}}
    if(*n<max){memcpy(tablo[*n].m,m,6);tablo[*n].t=nw;tablo[*n].a=true;(*n)++;}
}

void ledKomutGonder(const uint8_t* hm, bool kr, bool ys, bool bz) {
    led_komut_t k; k.tur=PKT_LED_KOMUT;
    memcpy(k.k_mac,hm,6); k.led_kirmizi=kr?1:0; k.led_yesil=ys?1:0; k.buzzer_on=bz?1:0; k._rez=0;
    esp_now_send(bc,(uint8_t*)&k,sizeof(k));
}

bool addAnchorFromSerial(const String& command) {
    if (!command.startsWith("REGISTER_ANCHOR:")) return false;
    String rest = command.substring(16);
    int c1 = rest.indexOf(':'); if (c1==-1) return false;
    String macStr = rest.substring(0,c1);
    String rest2 = rest.substring(c1+1);
    int c2 = rest2.indexOf(':');
    String name = (c2==-1) ? rest2 : rest2.substring(0,c2);
    String sektor = (c2==-1) ? "" : rest2.substring(c2+1);
    if (macStr.length()!=12) return false;
    uint8_t mac[6];
    for(int i=0;i<6;i++) mac[i]=(uint8_t)strtol(macStr.substring(i*2,i*2+2).c_str(),NULL,16);
    for(int i=0;i<anchor_isim_sayisi;i++){
        if(memcmp(anchor_isimleri[i].mac,mac,6)==0){
            strncpy(anchor_isimleri[i].ad,name.c_str(),19); anchor_isimleri[i].ad[19]='\0';
            if(sektor.length()>0){ strncpy(anchor_isimleri[i].sektor,sektor.c_str(),19); anchor_isimleri[i].sektor[19]='\0'; }
            saveAnchorConfig();
            return true;
        }
    }
    if(anchor_isim_sayisi>=30) return false;
    memcpy(anchor_isimleri[anchor_isim_sayisi].mac,mac,6);
    strncpy(anchor_isimleri[anchor_isim_sayisi].ad,name.c_str(),19); anchor_isimleri[anchor_isim_sayisi].ad[19]='\0';
    strncpy(anchor_isimleri[anchor_isim_sayisi].sektor,sektor.c_str(),19); anchor_isimleri[anchor_isim_sayisi].sektor[19]='\0';
    anchor_isimleri[anchor_isim_sayisi].tehlike=0;
    anchor_isim_sayisi++;
    saveAnchorConfig();
    return true;
}

void recv_cb(const esp_now_recv_info_t *info, const uint8_t *d, int len) {
    if(len<1) return; uint8_t t = d[0];
    if(t==3 && len>=(int)sizeof(rapor_t)) {
        rapor_t *r = (rapor_t*)d; son_rap = millis();
        kayit_ekle(ankler,&ank_n,MAX_K,r->a_mac);
        kayit_ekle(kasklar,&kask_n,MAX_K,r->k_mac);
        rapor_buffer_ekle(r->a_mac,r->a_rssi,r->k_mac,r->k_rssi,r->t,r->h,r->g,r->ix,r->iy,r->iz,r->f,r->p);
        char aM[13],kM[13]; mac2s(r->a_mac,aM); mac2s(r->k_mac,kM);
        if(r->t>-200.0f){
            Serial.printf("D:%s:%s:%d:%d:%.1f:%.1f:%d:%d:%d:%d:%d:%d\n",aM,kM,r->a_rssi,r->k_rssi,r->t,r->h,r->g,r->ix,r->iy,r->iz,r->f,r->p);
            if(r->f>0) Serial.printf("ALARM:%s:%d:%.1f:%d\n",kM,r->g,r->t,r->f);
        } else Serial.printf("D:%s:%s:%d\n",aM,kM,r->a_rssi);
    } else if(len==8 && t==3){
        eski_t *e=(eski_t*)d; son_rap=millis();
        char aM[13],oM[13]; mac2s(info->src_addr,aM); mac2s(e->o_mac,oM);
        Serial.printf("D:%s:%s:%d\n",aM,oM,e->rssi);
    }
}

// ── WEB ──
const char HTML[] PROGMEM = R"raw(
<!DOCTYPE html><html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>RTLS Maden Merkez</title><style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,system-ui,sans-serif;background:#080c18;color:#e0e0e0;padding:12px}
.hd{background:linear-gradient(135deg,#0a1628,#121a3a);border-bottom:2px solid #16c79a;margin:-12px -12px 12px;padding:14px 16px;display:flex;justify-content:space-between;align-items:center}
.hd h1{font-size:17px;color:#16c79a}.hd .st{font-size:10px;padding:3px 10px;border-radius:12px;font-weight:600}
.st.ok{background:#16c79a22;color:#16c79a;border:1px solid #16c79a}
.st.be{background:#f5a62322;color:#f5a623;border:1px solid #f5a623}
.st.er{background:#e9456022;color:#e94560;border:1px solid #e94560}
.gr{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:10px}
.gr>div{background:#0f1628;border-radius:8px;padding:12px 8px;text-align:center;border:1px solid #1a2440}
.gr .sv{font-size:26px;font-weight:700}.gr .lb{font-size:9px;color:#6b7280;margin-top:2px}
.cl{color:#16c79a}.cy{color:#f5a623}.cr{color:#e94560}
h2{font-size:13px;color:#9ca3af;margin:8px 0 4px}
.ls{list-style:none}.ls li{background:#0f1628;border-radius:6px;padding:8px 10px;margin:4px 0;display:flex;justify-content:space-between;align-items:center;font-size:12px;border-left:3px solid}
.ls li.sf{border-left-color:#16c79a}.ls li.warn{border-left-color:#f5a623}.ls li.danger{border-left-color:#e94560}
.ls li.off{border-left-color:#374151}.ls li .nm{font-weight:600}.ls li .an{font-size:10px;color:#9ca3af;margin-left:6px}
.tg{font-size:10px;padding:2px 8px;border-radius:8px}
.tg.ok{background:#16c79a22;color:#16c79a}.tg.ol{background:#374151;color:#9ca3af}.tg.al{background:#e9456022;color:#e94560}
.ft{text-align:center;font-size:10px;color:#4b5563;margin-top:10px;padding-top:8px;border-top:1px solid #1a2440}
.dg{color:#e94560}.sf{color:#16c79a}</style></head><body>
<div class="hd"><h1>RTLS Merkez</h1><span class="st ok" id="st">-</span></div>
<div class="gr"><div><div class="sv cl" id="cK">0</div><div class="lb">Kask</div></div><div><div class="sv cy" id="cA">0</div><div class="lb">Anchor</div></div></div>
<h2>Kasklar</h2><ul class="ls" id="wl"></ul>
<h2>Anchorlar</h2><ul class="ls" id="al"></ul>
<div class="ft" id="ts">...</div>
<script>
let P=2000;
async function f(){try{let r=await fetch('/api/durum');let d=await r.json();g(d)}catch(e){}}
function g(d){
document.getElementById('st').textContent=d.durum;
document.getElementById('st').className='st '+(d.durum==='TAKIP'?'ok':(d.durum==='KALIBRASYON'?'be':'er'));
document.getElementById('cK').textContent=d.kask;
document.getElementById('cA').textContent=d.anchor;
let h='';
for(let i of(d.isci||[])){
let sn=Math.floor((Date.now()-new Date(i.s*1000))/1000)||i.s;
let a=sn<10;let m=i.m.slice(-6);let an=i.anchor_ad||'-';let tl=i.tehlike||0;
let cls=a?(tl==2?'danger':(tl==1?'warn':'sf')):'off';
let tg=a?'ok':(sn<30?'ol':'al');
h+='<li class="'+cls+'"><span><span class="nm">#'+m+'</span><span class="an">'+an+' '+(tl==2?'⚠️':(tl==1?'⚡':''))+'</span></span><span class="tg '+tg+'">'+(a?'CANLI':sn+'sn')+'</span></li>';
}
document.getElementById('wl').innerHTML=h||'<li class="off"><span style="color:#6b7280">Isci yok</span></li>';
h='';
for(let a of(d.ank||[])){let mac=a.mac.slice(-6);let ad=a.ad||'-';let tl=a.tehlike||0;
h+='<li class="'+(tl==2?'danger':(tl==1?'warn':'sf'))+'"><span><span class="nm">'+mac+'</span><span class="an">'+ad+(tl==2?' ⚠️':(tl==1?' ⚡':''))+'</span></span><span class="tg ok">AKTIF</span></li>';}
document.getElementById('al').innerHTML=h||'<li class="off"><span style="color:#6b7280">-</span></li>';
document.getElementById('ts').textContent= new Date().toLocaleTimeString('tr-TR');
}
setInterval(f,P);f();
</script></body></html>
)raw";

void webAPI() {
    unsigned long n = millis();
    String j = "{\"durum\":\""; j += (mod==2)?"TAKIP":(mod==1?"KALIBRASYON":"BEKLEME");
    j += "\",\"kask\":"; j += kask_t; j += ",\"anchor\":"; j += ank_t;
    j += ",\"relay\":"; j += relay_s; j += ",\"uptime\":"; j += (int)(n/1000);
    j += ",\"isci\":[";
    bool ilk = true;
    for(int i=0;i<kask_n;i++){
        unsigned long sn=(n-kasklar[i].t)/1000; if(sn>60) continue;
        if(!ilk) j+=","; ilk=false;
        char b[13]; mac2s(kasklar[i].m,b);
        j += "{\"mac\":\""; j+=b;
        j += "\",\"s\":"; j+=(int)sn;
        j += ",\"anchor_ad\":\""; j+=getAnchorNameForWorker(kasklar[i].m); j+="\"";
        j += ",\"sektor\":\""; j+=getAnchorSektorForWorker(kasklar[i].m); j+="\"";
        j += ",\"tehlike\":"; j+=getWorkerTehlike(kasklar[i].m);
        j += "}";
    }
    j += "],\"ank\":[";
    ilk=true;
    for(int i=0;i<ank_n;i++){
        unsigned long sn=(n-ankler[i].t)/1000; if(sn>120) continue;
        if(!ilk) j+=","; ilk=false;
        char b[13]; mac2s(ankler[i].m,b);
        const char* ad=getAnchorNameByMac(ankler[i].m);
        j += "{\"mac\":\""; j+=b; j+="\"";
        j += ",\"ad\":\""; j+=(ad&&ad[0])?ad:(b+6); j+="\"";
        j += ",\"tehlike\":"; j+=getAnchorTehlike(ankler[i].m);
        j += "}";
    }
    j += "]}"; srv.send(200,"application/json; charset=utf-8",j);
}

void webConfig() {
    String j = "{\"anchor_isimleri\":[";
    bool ilk = true;
    for(int i=0;i<anchor_isim_sayisi;i++){
        if(!ilk) j+=","; ilk=false;
        char b[13]; mac2s(anchor_isimleri[i].mac,b);
        j += "{\"mac\":\""; j+=b; j+="\",\"ad\":\""; j+=anchor_isimleri[i].ad;
        j += "\",\"sektor\":\""; j+=anchor_isimleri[i].sektor;
        j += "\",\"tehlike\":"; j+=anchor_isimleri[i].tehlike; j+="}";
    }
    j += "]}"; srv.send(200,"application/json; charset=utf-8",j);
}

void webRoot(){srv.send_P(200,"text/html; charset=utf-8",HTML);}

void webKomut() {
    String cmd = srv.arg("cmd");
    if(cmd=="kalibrasyon_baslat"){mod=1;Serial.println("MOD:KALIBRASYON");uint8_t k=1;esp_now_send(bc,&k,1);srv.send(200,"application/json","{\"basarili\":true}");}
    else if(cmd=="kalibrasyon_bitir"){uint8_t k=2;esp_now_send(bc,&k,1);delay(50);mod=2;delay(100);Serial.println("MOD:TAKIP");srv.send(200,"application/json","{\"basarili\":true}");}
    else if(cmd=="reset"){uint8_t k=0;esp_now_send(bc,&k,1);delay(50);mod=0;kask_t=0;ank_t=0;relay_s=0;kask_n=0;ank_n=0;memset(kasklar,0,sizeof(kasklar));memset(ankler,0,sizeof(ankler));srv.send(200,"application/json","{\"basarili\":true}");}
    else if(cmd.startsWith("tehlike_ayarla:")){
        String p=cmd.substring(14); int c=p.indexOf(':');
        if(c>0){String ms=p.substring(0,c);int sv=p.substring(c+1).toInt();
            if(ms.length()==12&&sv>=0&&sv<=2){uint8_t m[6];for(int i=0;i<6;i++)m[i]=(uint8_t)strtol(ms.substring(i*2,i*2+2).c_str(),NULL,16);
                if(setAnchorTehlike(m,(uint8_t)sv)) srv.send(200,"application/json","{\"basarili\":true}"); else srv.send(400,"application/json","{\"hata\":true}");}
            else srv.send(400,"application/json","{\"hata\":true}");
        } else srv.send(400,"application/json","{\"hata\":true}");
    }
    else if(cmd.startsWith("anchor_ekle:")){if(addAnchorFromSerial("REGISTER_ANCHOR:"+cmd.substring(12))) srv.send(200,"application/json","{\"basarili\":true}"); else srv.send(400,"application/json","{\"hata\":true}");}
    else srv.send(400,"application/json","{\"hata\":true,\"mesaj\":\"Bilinmeyen komut\"}");
}

void webRaporlar() {
    unsigned long sid=0; if(srv.hasArg("son_id")) sid=srv.arg("son_id").toInt();
    String j="{\"raporlar\":["; bool ilk=true;
    int bs=(rapor_sayisi<MAX_RAPOR)?0:rapor_en_eski;
    for(int i=0;i<rapor_sayisi;i++){int idx=(bs+i)%MAX_RAPOR;rapor_kayit_t*r=&rapor_buffer[idx];if(r->id<=sid)continue;
        if(!ilk)j+=",";ilk=false;char aM[13],kM[13];mac2s(r->a_mac,aM);mac2s(r->k_mac,kM);
        j+="{\"id\":";j+=r->id;j+=",\"a_mac\":\"";j+=aM;j+="\"";
        const char* an=getAnchorNameByMac(r->a_mac);if(an&&an[0]){j+=",\"a_ad\":\"";j+=an;j+="\"";}
        j+=",\"k_mac\":\"";j+=kM;j+="\",\"a_rssi\":";j+=r->a_rssi;j+=",\"k_rssi\":";j+=r->k_rssi;
        if(r->t>-200.0f){j+=",\"t\":";j+=String(r->t,1);j+=",\"h\":";j+=String(r->h,0);j+=",\"g\":";j+=r->g;}
        j+=",\"f\":";j+=r->flags;j+=",\"p\":";j+=r->pil;j+="}";
    }
    j+="]}";srv.send(200,"application/json; charset=utf-8",j);
}

#ifdef OLED_OPSIYONEL
void oledDraw(){
    disp.clearDisplay();disp.setTextSize(1);disp.setTextColor(SSD1306_WHITE);
    const char*m[]={"BEKLEME","KALIBRAS","TAKIP"};
    disp.setCursor(0,0);disp.print("M:");disp.print(m[mod]);
    disp.setCursor(54,0);disp.print("K:");disp.print(kask_t);
    disp.setCursor(84,0);disp.print("A:");disp.print(ank_t);
    disp.setCursor(0,50);unsigned long sn=millis()/1000;
    if(sn>3600){disp.print(sn/3600);disp.print("s ");}
    disp.print((sn%3600)/60);disp.print("m ");if(sn%60<10)disp.print("0");disp.print(sn%60);
    disp.display();
}
#endif

// ── Preferences ile Kalıcı Depolama ──
Preferences prefs;

void saveAnchorConfig() {
    prefs.begin("anchors", false);
    prefs.putInt("cnt", anchor_isim_sayisi);
    for (int i = 0; i < anchor_isim_sayisi; i++) {
        char key[8];
        sprintf(key, "a%dm", i);
        prefs.putBytes(key, anchor_isimleri[i].mac, 6);
        sprintf(key, "a%dd", i);
        prefs.putString(key, anchor_isimleri[i].ad);
        sprintf(key, "a%ds", i);
        prefs.putString(key, anchor_isimleri[i].sektor);
        sprintf(key, "a%dt", i);
        prefs.putUChar(key, anchor_isimleri[i].tehlike);
    }
    prefs.end();
    Serial.printf("SAVED: %d anchor\n", anchor_isim_sayisi);
}

void loadAnchorConfig() {
    prefs.begin("anchors", true);
    int cnt = prefs.getInt("cnt", 0);
    if (cnt > 30) cnt = 30;
    for (int i = 0; i < cnt; i++) {
        char key[8];
        sprintf(key, "a%dm", i);
        prefs.getBytes(key, anchor_isimleri[i].mac, 6);
        sprintf(key, "a%dd", i);
        String ad = prefs.getString(key, "");
        strncpy(anchor_isimleri[i].ad, ad.c_str(), 19);
        anchor_isimleri[i].ad[19] = '\0';
        sprintf(key, "a%ds", i);
        String sektor = prefs.getString(key, "");
        strncpy(anchor_isimleri[i].sektor, sektor.c_str(), 19);
        anchor_isimleri[i].sektor[19] = '\0';
        sprintf(key, "a%dt", i);
        anchor_isimleri[i].tehlike = prefs.getUChar(key, 0);
    }
    anchor_isim_sayisi = cnt;
    prefs.end();
    if (cnt > 0) Serial.printf("LOADED: %d anchor\n", cnt);
    else Serial.println("LOADED: kayitli anchor yok");
}

void setup(){
    #if CONFIG_IDF_TARGET_ESP32
    WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG,0);
    #endif
    loadAnchorConfig();
    #if CONFIG_IDF_TARGET_ESP32
    WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG,0);
    #endif
    Serial.begin(115200);delay(500);
    Serial.println("\n--- MERKEZ v10 (Tehlike) ---");
    WiFi.mode(WIFI_AP_STA);
    WiFi.softAP("RTLS-MERKEZ","maden2025",1,0,1);
    esp_wifi_set_channel(1,WIFI_SECOND_CHAN_NONE);
    Serial.printf("AP: RTLS-MERKEZ | IP: %s\n",WiFi.softAPIP().toString().c_str());
    #ifdef OLED_OPSIYONEL
    Wire.begin(6,7);delay(50);
    bool ok=disp.begin(SSD1306_SWITCHCAPVCC,0x3C)||disp.begin(SSD1306_SWITCHCAPVCC,0x3D);
    if(ok){disp.clearDisplay();disp.setTextSize(2);disp.setTextColor(SSD1306_WHITE);
        disp.setCursor(14,6);disp.print("MERKEZ");disp.setTextSize(1);disp.setCursor(14,26);disp.print("v10");disp.display();delay(1000);}
    #endif
    if(esp_now_init()!=ESP_OK){Serial.println("ESP-NOW HATA!");return;}
    esp_now_peer_info_t p; memcpy(p.peer_addr,bc,6);p.channel=1;p.encrypt=false;p.ifidx=WIFI_IF_STA;
    esp_now_add_peer(&p);esp_now_register_recv_cb(recv_cb);
    srv.on("/",webRoot);srv.on("/api/durum",webAPI);srv.on("/api/raporlar",webRaporlar);
    srv.on("/api/komut",webKomut);srv.on("/api/config",webConfig);
    srv.begin();Serial.printf("WEB: http://%s\n",WiFi.softAPIP().toString().c_str());
    Serial.println("HAZIR");
}

void loop(){
    unsigned long n=millis();srv.handleClient();
    if(mod==2&&(n-son_hb>=2000)){son_hb=n;uint8_t h=PKT_HEARTBEAT;esp_now_send(bc,&h,sizeof(h));}
    if(Serial.available()>0){
        String e=Serial.readStringUntil('\n');e.trim();
        if(e.startsWith("REGISTER_ANCHOR:")){if(addAnchorFromSerial(e))msg("Anchor kaydedildi");else msg("HATA");}
        else if(e.startsWith("SET_TEH:")){String p=e.substring(8);int c=p.indexOf(':');if(c>0){String ms=p.substring(0,c);int sv=p.substring(c+1).toInt();if(ms.length()==12&&sv>=0&&sv<=2){uint8_t m[6];for(int i=0;i<6;i++)m[i]=(uint8_t)strtol(ms.substring(i*2,i*2+2).c_str(),NULL,16);if(setAnchorTehlike(m,sv))Serial.println("TEHLIKE:GUNCELLENDI");else Serial.println("TEHLIKE:HATA");}}}
        else if(e=="LIST_ANCHORS"){for(int i=0;i<anchor_isim_sayisi;i++){char b[13];mac2s(anchor_isimleri[i].mac,b);Serial.printf("  %s -> %s [%s] tehlike=%d\n",b,anchor_isimleri[i].ad,anchor_isimleri[i].sektor,anchor_isimleri[i].tehlike);}}
        else if(e=="START_CALIB"){mod=1;uint8_t k=1;esp_now_send(bc,&k,1);}
        else if(e=="STOP_CALIB"){uint8_t k=2;esp_now_send(bc,&k,1);delay(50);mod=2;delay(100);Serial.println("MOD:TAKIP");}
        else if(e=="STATUS")Serial.printf("DURUM:mod=%d,kask=%d,anchor=%d,relay=%d,anchor_isim=%d\n",mod,kask_t,ank_t,relay_s,anchor_isim_sayisi);
        else if(e=="RESET"){mod=0;kask_t=0;ank_t=0;relay_s=0;kask_n=0;ank_n=0;memset(kasklar,0,sizeof(kasklar));memset(ankler,0,sizeof(ankler));}
    }
    static unsigned long sk=0;if(n-sk>2000){sk=n;
        int a=0;for(int i=0;i<kask_n;i++){if(n-kasklar[i].t>30000)kasklar[i].a=false;if(kasklar[i].a)a++;}kask_t=a;
        a=0;for(int i=0;i<ank_n;i++)if(n-ankler[i].t<=30000)a++;ank_t=a;
    }
}
