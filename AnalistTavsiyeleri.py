import os
import re
import json
import time
import urllib.request
from datetime import datetime

from playwright.sync_api import sync_playwright

URL = "https://ekofin.net/sirket/detay/{t}/firma-tahminleri"
# Uygulamanın (index.html) okuduğu dosya: düz kayıt listesi
CIKTI = "analist_tavsiyeleri.json"
# Hisse listesi için FonRadar verisi (yerel dosya yoksa buradan indirilir)
FON_JSON = "fonlar_portfoy_gecmisi.json"
FON_JSON_URL = "https://raw.githubusercontent.com/farisakboga/FonIcerikKaziyici/main/fonlar_portfoy_gecmisi.json"

HISSELER_ENV = os.getenv("ANALIST_HISSELER", "")      # örn. "THYAO,ASELS,TTRAK"
LIMIT = int(os.getenv("ANALIST_LIMIT", "0"))           # test için ilk N hisse (0 = hepsi)
BEKLEME = float(os.getenv("ANALIST_BEKLEME", "1.5"))   # hisseler arası saniye
DEBUG = os.getenv("ANALIST_DEBUG", "0") == "1"

AYLAR = {"ocak": 1, "şubat": 2, "mart": 3, "nisan": 4, "mayıs": 5, "haziran": 6,
         "temmuz": 7, "ağustos": 8, "eylül": 9, "ekim": 10, "kasım": 11, "aralık": 12}
AY_ADLARI = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
             "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
TICKER_RE = re.compile(r"^[A-Z0-9]{3,6}$")


# ═══════════ AYRIŞTIRMA ═══════════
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
        "tavsiye": ham.get("tavsiye") or "",
    }


# ═══════════ UYGULAMA BİÇİMİNE DÖNÜŞTÜRME ═══════════
def oneri_adi(metin):
    """Ekofin tavsiye metnini uygulamanın tanıdığı etiketlere çevirir."""
    t = (metin or "").lower()
    if not t.strip():
        return ""
    if "paralel" in t:
        return "Endekse Paralel"
    if re.search(r"üst|ust", t):
        return "Endeks Üstü"
    if re.search(r"altı|alti", t):
        return "Endeks Altı"
    if re.search(r"tut|nötr|notr|değerlendirme|bekle|piyasa", t):
        return "Tut"
    if re.search(r"sat|azalt", t):
        return "Sat"
    if re.search(r"al|artır|artir", t):
        return "Al"
    return ""


def tr_sayi(v, ondalik=2):
    """1234.5 -> '1.234,50'"""
    if v is None:
        return ""
    s = f"{abs(v):,.{ondalik}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("-" if v < 0 else "") + s


def tr_yuzde(v):
    """67.49 -> '%67,49', -7.02 -> '-%7,02'"""
    if v is None:
        return ""
    return ("-" if v < 0 else "") + "%" + tr_sayi(abs(v))


def tr_tarih(iso):
    if not iso:
        return ""
    y, m, d = iso.split("-")
    return f"{int(d)} {AY_ADLARI[int(m) - 1]} {y}"


def uygulama_kayitlari(ticker, kayitlar, sayfa_fiyati=None):
    """Bir hissenin Ekofin kayıtlarını uygulamanın beklediği alanlara çevirir.
    Son Fiyat: sayfadan okunan güncel fiyat; okunamazsa en yeni kaydın 'Tarihsel Fiyat'ı.
    Potansiyel Getiri: hedef fiyatın bu fiyata göre farkı (Fintables'taki gibi güncel fiyata göre)."""
    son_fiyat = sayfa_fiyati
    if not son_fiyat:
        tarihli = [k for k in kayitlar if k["tarih"] and k["tarihsel_fiyat"]]
        son_fiyat = max(tarihli, key=lambda k: k["tarih"])["tarihsel_fiyat"] if tarihli else None

    sonuc = []
    for k in kayitlar:
        hedef = k["hedef_fiyat"]
        getiri = None
        if hedef is not None and son_fiyat:
            getiri = (hedef - son_fiyat) / son_fiyat * 100
        sonuc.append({
            "#": None,  # sonra numaralandırılır
            "Şirket Kodu": ticker,
            "Kurum": k["kurum"],
            "Öneri": oneri_adi(k["tavsiye"]),
            "Güncellenme Tarihi": tr_tarih(k["tarih"]),
            "Hedef Fiyat": tr_sayi(hedef),
            "Son Fiyat": tr_sayi(son_fiyat),
            "Potansiyel Getiri": tr_yuzde(getiri),
            "Model Portföy": "",
            "Ek": "",
            "_tarih": k["tarih"] or "",
        })
    return sonuc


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


SON_FIYAT_RE = re.compile(r"Son\s+(?:görülen\s+)?[Ff]iyat\D{0,25}?(\d{1,3}(?:\.\d{3})*,\d{1,4})")


def sayfa_son_fiyat(page):
    """Sayfa metninden 'Son görülen fiyat 300,75 TL' benzeri ifadeyi okur; bulunamazsa None."""
    try:
        metin = page.inner_text("body")
    except Exception:
        return None
    m = SON_FIYAT_RE.search(metin)
    return sayi(m.group(1)) if m else None


def tum_satirlari_topla(page):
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


def debug_kaydet(page, ticker):
    os.makedirs("analist_debug", exist_ok=True)
    with open(f"analist_debug/{ticker}.html", "w", encoding="utf-8") as f:
        f.write(page.content())


def hisse_cek(page, ticker, debug_kayit):
    page.goto(URL.format(t=ticker), wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector("table tbody tr", timeout=12000)
    except Exception:
        if debug_kayit:
            debug_kaydet(page, ticker)
        return None, None  # tablo yok: veri yok ya da sayfa yapısı farklı
    sayfa_boyutunu_buyut(page)
    kayitlar = tum_satirlari_topla(page)
    fiyat = sayfa_son_fiyat(page)
    if debug_kayit:
        debug_kaydet(page, ticker)
    return kayitlar, fiyat


# ═══════════ HİSSE LİSTESİ ═══════════
def _fon_json_oku():
    if os.path.exists(FON_JSON):
        with open(FON_JSON, encoding="utf-8") as f:
            return json.load(f)
    print(f"{FON_JSON} yerelde yok, indiriliyor: {FON_JSON_URL}")
    with urllib.request.urlopen(FON_JSON_URL, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def hisse_listesi():
    if HISSELER_ENV.strip():
        liste = [h.strip().upper() for h in HISSELER_ENV.split(",") if h.strip()]
    else:
        liste = []
        try:
            fonlar = _fon_json_oku().get("fonlar", {})
            gorulen = set()
            for kayitlar in fonlar.values():
                for k in kayitlar:
                    t = str(k.get("Şirket", "")).strip().upper()
                    if TICKER_RE.match(t):
                        gorulen.add(t)
            liste = sorted(gorulen)
        except Exception as e:
            print(f"UYARI: Hisse listesi alınamadı ({e}). ANALIST_HISSELER ile liste verin.")
    return liste[:LIMIT] if LIMIT else liste


# ═══════════ ANA AKIŞ ═══════════
def main():
    hisseler = hisse_listesi()
    if not hisseler:
        print("Taranacak hisse yok.")
        raise SystemExit(1)
    print(f"{len(hisseler)} hisse taranacak.")

    tum_kayitlar, bos, hatali = [], [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="tr-TR")
        page = context.new_page()

        for i, t in enumerate(hisseler, 1):
            try:
                kayitlar, fiyat = hisse_cek(page, t, DEBUG and i <= 3)
                if kayitlar:
                    tum_kayitlar.extend(uygulama_kayitlari(t, kayitlar, fiyat))
                    print(f"[{i}/{len(hisseler)}] {t}: {len(kayitlar)} kayıt, "
                          f"son fiyat: {fiyat if fiyat else 'sayfadan okunamadı (tarihsel fiyat kullanıldı)'}")
                else:
                    bos.append(t)
                    print(f"[{i}/{len(hisseler)}] {t}: veri yok")
            except Exception as e:
                hatali.append(t)
                print(f"[{i}/{len(hisseler)}] {t}: HATA {e}")
            time.sleep(BEKLEME)

        context.close()
        browser.close()

    if not tum_kayitlar:
        print("\nHiçbir hissede veri çekilemedi (ANALIST_DEBUG=1 ile sayfa HTML'ini inceleyin).")
        raise SystemExit(1)

    # En yeni tarih üstte; '#' sıra numarası
    tum_kayitlar.sort(key=lambda r: (r["_tarih"], r["Şirket Kodu"]), reverse=True)
    for n, r in enumerate(tum_kayitlar, 1):
        r["#"] = str(n)
        del r["_tarih"]

    with open(CIKTI, "w", encoding="utf-8") as f:
        json.dump(tum_kayitlar, f, ensure_ascii=False, indent=2)
    print(f"\nTAMAMLANDI: {len(tum_kayitlar)} kayıt, {len(hisseler) - len(bos) - len(hatali)} hisse "
          f"'{CIKTI}' dosyasına yazıldı. Veri yok: {len(bos)}, hata: {len(hatali)}")


if __name__ == "__main__":
    main()
