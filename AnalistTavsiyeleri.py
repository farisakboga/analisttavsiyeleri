import os
import re
import json
import time
import statistics
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright

URL = "https://ekofin.net/sirket/detay/{t}/firma-tahminleri"
CIKTI = "analist_hedefler.json"
FON_JSON = "fonlar_portfoy_gecmisi.json"

# Ortam değişkenleri
HISSELER_ENV = os.getenv("ANALIST_HISSELER", "")      # örn. "THYAO,ASELS,TTRAK" (boşsa fon JSON'undan alınır)
LIMIT = int(os.getenv("ANALIST_LIMIT", "0"))           # test için ilk N hisse (0 = hepsi)
BEKLEME = float(os.getenv("ANALIST_BEKLEME", "1.5"))   # hisseler arası saniye
DEBUG = os.getenv("ANALIST_DEBUG", "0") == "1"
ONEMLI_GUN = 90                                        # özet için son N gün

AYLAR = {"ocak": 1, "şubat": 2, "mart": 3, "nisan": 4, "mayıs": 5, "haziran": 6,
         "temmuz": 7, "ağustos": 8, "eylül": 9, "ekim": 10, "kasım": 11, "aralık": 12}
TICKER_RE = re.compile(r"^[A-Z0-9]{3,6}$")


# ═══════════ AYRIŞTIRMA YARDIMCILARI ═══════════
def sayi(metin):
    """'1.234,50 TL' / '%67,49' / '-%7,02' -> float"""
    if metin is None:
        return None
    s = str(metin).strip()
    if not s or s in ("-", "—"):
        return None
    neg = s.startswith("-") or "-%" in s
    s = re.sub(r"[^\d,\.]", "", s)
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def tarih_iso(metin):
    """'11 Aralık 2026' -> '2026-12-11'"""
    m = re.search(r"(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(\d{4})", metin or "")
    if m:
        ay = AYLAR.get(m.group(2).lower().replace("İ", "i").replace("I", "ı"))
        if ay:
            return f"{m.group(3)}-{ay:02d}-{int(m.group(1)):02d}"
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", metin or "")
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    return None


def tavsiye_sinifi(metin):
    t = (metin or "").lower()
    if re.search(r"tut|nötr|notr|paralel|değerlendirme|bekle|piyasa", t):
        return "TUT"
    if re.search(r"sat|altı|alti|azalt", t):
        return "SAT"
    if re.search(r"al|üst|ust|artır|artir", t):
        return "AL"
    return "DIGER"


def basliktan_anahtar(baslik):
    b = baslik.lower()
    if "kurum" in b:
        return "kurum"
    if "tarihsel" in b:
        return "tarihsel_fiyat"
    if "hedef" in b:
        return "hedef_fiyat"
    if "getiri" in b or "pot" in b:
        return "getiri_pot"
    if "tavsiye" in b or "öneri" in b:
        return "tavsiye"
    if "tarih" in b:
        return "tarih"
    return None


def satiri_coz(basliklar, hucreler):
    ham = {}
    for b, h in zip(basliklar, hucreler):
        k = basliktan_anahtar(b)
        if k and k not in ham:
            ham[k] = h
    if not ham.get("kurum"):
        return None
    return {
        "kurum": ham["kurum"],
        "tarih": tarih_iso(ham.get("tarih", "")),
        "hedef_fiyat": sayi(ham.get("hedef_fiyat")),
        "tarihsel_fiyat": sayi(ham.get("tarihsel_fiyat")),
        "getiri_pot": sayi(ham.get("getiri_pot")),
        "tavsiye": ham.get("tavsiye"),
        "sinif": tavsiye_sinifi(ham.get("tavsiye")),
    }


def ozet_hesapla(kayitlar):
    """Son ONEMLI_GUN içindeki, kurum başına en güncel tahminden özet üretir."""
    sinir = (datetime.now() - timedelta(days=ONEMLI_GUN)).strftime("%Y-%m-%d")
    son = {}
    for k in kayitlar:
        if not k["tarih"] or k["tarih"] < sinir or k["hedef_fiyat"] is None:
            continue
        if k["kurum"] not in son or k["tarih"] > son[k["kurum"]]["tarih"]:
            son[k["kurum"]] = k
    secili = list(son.values())
    if not secili:
        return {"kurum_sayisi": 0}
    hedefler = [k["hedef_fiyat"] for k in secili]
    sayac = {"AL": 0, "TUT": 0, "SAT": 0, "DIGER": 0}
    for k in secili:
        sayac[k["sinif"]] += 1
    return {
        "kurum_sayisi": len(secili),
        "ort_hedef": round(statistics.mean(hedefler), 2),
        "medyan_hedef": round(statistics.median(hedefler), 2),
        "min_hedef": min(hedefler),
        "max_hedef": max(hedefler),
        "al": sayac["AL"], "tut": sayac["TUT"], "sat": sayac["SAT"], "diger": sayac["DIGER"],
        "son_tarih": max(k["tarih"] for k in secili),
    }


# ═══════════ SAYFA OKUMA ═══════════
TABLO_JS = """
() => {
  const sonuc = [];
  document.querySelectorAll('table').forEach(t => {
    const basliklar = Array.from(t.querySelectorAll('thead th, tr th')).map(h => h.innerText.trim().replace(/\\s+/g,' '));
    const satirlar = Array.from(t.querySelectorAll('tbody tr')).map(tr =>
      Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim().replace(/\\s+/g,' ')));
    sonuc.push({basliklar, satirlar});
  });
  return sonuc;
}
"""


def sayfa_boyutunu_buyut(page):
    try:
        page.evaluate("""
        () => {
          for (const s of document.querySelectorAll('select')) {
            const opt = Array.from(s.options).find(o => o.value === '20' || o.text.trim() === '20');
            if (opt) { s.value = opt.value; s.dispatchEvent(new Event('change', {bubbles:true})); return; }
          }
        }""")
        page.wait_for_timeout(800)
    except Exception:
        pass


def tum_satirlari_topla(page):
    """Tahmin tablosundaki satırları sayfalar arasında dolaşarak toplar."""
    kayitlar, goruldu = [], set()
    for _ in range(15):  # en fazla 15 sayfa
        tablolar = page.evaluate(TABLO_JS)
        yeni = 0
        for t in tablolar:
            basliklar = t["basliklar"]
            if not any("kurum" in b.lower() for b in basliklar):
                continue
            for hucreler in t["satirlar"]:
                kayit = satiri_coz(basliklar, hucreler)
                if not kayit:
                    continue
                anahtar = (kayit["kurum"], kayit["tarih"], kayit["hedef_fiyat"], kayit["tavsiye"])
                if anahtar not in goruldu:
                    goruldu.add(anahtar)
                    kayitlar.append(kayit)
                    yeni += 1
        # Sonraki sayfa butonu
        ileri = None
        for etiket in ("Sonraki", "İleri", "Next", "›", ">"):
            adaylar = page.get_by_role("button", name=etiket)
            if adaylar.count():
                ileri = adaylar.first
                break
        if not ileri or yeni == 0:
            break
        try:
            if ileri.is_disabled():
                break
            ileri.click(timeout=2000)
            page.wait_for_timeout(700)
        except Exception:
            break
    return kayitlar


def hisse_cek(page, ticker, debug_kayit):
    page.goto(URL.format(t=ticker), wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector("table tbody tr", timeout=12000)
    except Exception:
        if debug_kayit:
            os.makedirs("analist_debug", exist_ok=True)
            with open(f"analist_debug/{ticker}.html", "w", encoding="utf-8") as f:
                f.write(page.content())
        return None  # tablo yok: veri yok ya da sayfa yapısı farklı
    sayfa_boyutunu_buyut(page)
    kayitlar = tum_satirlari_topla(page)
    if debug_kayit:
        os.makedirs("analist_debug", exist_ok=True)
        with open(f"analist_debug/{ticker}.html", "w", encoding="utf-8") as f:
            f.write(page.content())
    return kayitlar


# ═══════════ HİSSE LİSTESİ ═══════════
def hisse_listesi():
    if HISSELER_ENV.strip():
        liste = [h.strip().upper() for h in HISSELER_ENV.split(",") if h.strip()]
    else:
        liste = []
        try:
            with open(FON_JSON, encoding="utf-8") as f:
                fonlar = json.load(f).get("fonlar", {})
            gorulen = set()
            for kayitlar in fonlar.values():
                for k in kayitlar:
                    t = str(k.get("Şirket", "")).strip().upper()
                    if TICKER_RE.match(t):
                        gorulen.add(t)
            liste = sorted(gorulen)
        except Exception as e:
            print(f"UYARI: {FON_JSON} okunamadı ({e}). ANALIST_HISSELER ile liste verin.")
    return liste[:LIMIT] if LIMIT else liste


# ═══════════ ANA AKIŞ ═══════════
def main():
    hisseler = hisse_listesi()
    if not hisseler:
        print("Taranacak hisse yok.")
        raise SystemExit(1)
    print(f"{len(hisseler)} hisse taranacak.")

    sonuc, bos, hatali = {}, [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="tr-TR")
        page = context.new_page()

        for i, t in enumerate(hisseler, 1):
            try:
                kayitlar = hisse_cek(page, t, DEBUG and i <= 3)
                if kayitlar:
                    sonuc[t] = {"ozet": ozet_hesapla(kayitlar), "kayitlar": kayitlar}
                    print(f"[{i}/{len(hisseler)}] {t}: {len(kayitlar)} kayıt")
                else:
                    bos.append(t)
                    print(f"[{i}/{len(hisseler)}] {t}: veri yok")
            except Exception as e:
                hatali.append(t)
                print(f"[{i}/{len(hisseler)}] {t}: HATA {e}")
            time.sleep(BEKLEME)

        context.close()
        browser.close()

    if not sonuc:
        print("\nHiçbir hissede veri çekilemedi (ANALIST_DEBUG=1 ile sayfa HTML'ini inceleyin).")
        raise SystemExit(1)

    cikti = {
        "guncelleme_zamani": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "kaynak": "ekofin.net",
        "hisseler": sonuc,
    }
    with open(CIKTI, "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, indent=2)
    print(f"\nTAMAMLANDI: {len(sonuc)} hisse '{CIKTI}' dosyasına yazıldı. Veri yok: {len(bos)}, hata: {len(hatali)}")


if __name__ == "__main__":
    main()
