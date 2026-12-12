"""hedeffiyat.com.tr/radar tablosunu analist_tavsiyeleri.json biçimine çevirir.
Kullanım: python hedeffiyat_cek.py   (Windows'ta Edge, GitHub Actions'ta Chromium)"""
import json, os, re, shutil, sys
from datetime import date, timedelta
from playwright.sync_api import sync_playwright

URL = "https://hedeffiyat.com.tr/radar"
CIKTI = "analist_tavsiyeleri.json"
AYLAR = "Ocak Şubat Mart Nisan Mayıs Haziran Temmuz Ağustos Eylül Ekim Kasım Aralık".split()

# 9 sütunlu satırlar: kod, tavsiye, hedef, getiri, tarih, kapanış, önceki hedef, önceki tarih, kurum
SATIR_JS = """() => [...document.querySelectorAll('table tbody tr')]
  .map(tr => [...tr.cells].map(td => td.textContent.trim().replace(/\\s+/g, ' ')))
  .filter(h => h.length >= 9 && /^[A-Z0-9]{3,6}$/.test(h[0]))"""

TUMUNU_GOSTER_JS = """() => { const $ = window.jQuery;
  if ($ && $.fn.dataTable) $.fn.dataTable.tables({api: true}).page.len(-1).draw(); }"""


def sayi(s):
    s = re.sub(r"[^\d,.\-]", "", s or "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def tarih(s):
    s = s or ""
    try:
        if m := re.search(r"(\d{4})-(\d{2})-(\d{2})", s):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", s):
            return date(int(m[3]), int(m[2]), int(m[1]))
        if m := re.search(r"(\d{1,2}) (\S+) (\d{4})", s):
            return date(int(m[3]), AYLAR.index(m[2]) + 1, int(m[1]))
    except ValueError:
        pass
    return None


def oneri(s):
    t = (s or "").replace("İ", "i").lower()
    for anahtar, ad in (("paralel", "Endekse Paralel"), ("üst", "Endeks Üstü"),
                        ("altı", "Endeks Altı"), ("nötr", "Tut"), ("tut", "Tut"),
                        ("sat", "Sat"), ("al", "Al")):
        if re.search(r"\b" + anahtar, t):
            return ad
    return ""


def tr(v):
    if v is None:
        return ""
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def donustur(satirlar):
    satirlar = sorted(satirlar, key=lambda h: tarih(h[4]) or date.min, reverse=True)
    sonuc = []
    for n, h in enumerate(satirlar, 1):
        hedef, son, t = sayi(h[2]), sayi(h[5]), tarih(h[4])
        getiri = (hedef - son) / son * 100 if hedef and son else None
        sonuc.append({
            "#": str(n), "Şirket Kodu": h[0], "Kurum": h[8], "Öneri": oneri(h[1]),
            "Güncellenme Tarihi": f"{t.day:02d} {AYLAR[t.month - 1]} {t.year}" if t else "",
            "Hedef Fiyat": tr(hedef), "Son Fiyat": tr(son),
            "Potansiyel Getiri": "" if getiri is None else "% " + tr(getiri),
            "Model Portföy": "", "Ek": "",
            "Önceki Hedef": tr(sayi(h[6])),
            "Önceki Tarih": d.isoformat() if (d := tarih(h[7])) else "",
        })
    return sonuc


def birlestir(eski, yeni, bugun=None):
    """Eskileri korur, yenileri ekler; 1 yıldan eski kayıtları atar."""
    sinir = (bugun or date.today()) - timedelta(days=365)
    tum = {}
    for r in eski + yeni:  # aynı hisse + kurum + tarih: yeni çekilen geçerli
        t = tarih(r.get("Güncellenme Tarihi"))
        if t and t >= sinir:
            tum[(r["Şirket Kodu"], r["Kurum"], t)] = r
    sirali = [tum[k] for k in sorted(tum, key=lambda k: k[2], reverse=True)]
    for n, r in enumerate(sirali, 1):
        r["#"] = str(n)
    return sirali


def cek():
    with sync_playwright() as p:
        kanal = "msedge" if os.name == "nt" else None
        browser = p.chromium.launch(channel=kanal, headless=os.getenv("CI") == "true")
        page = browser.new_page(locale="tr-TR")
        istekler = []
        page.on("request", lambda r: istekler.append(f"{r.method} {r.url} {r.post_data or ''}")
                if r.resource_type in ("xhr", "fetch") else None)
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        if not page.evaluate(SATIR_JS):
            try:
                page.get_by_text("Filtrele", exact=True).first.click(timeout=5000)
                page.wait_for_timeout(5000)
            except Exception:
                pass
        try:
            page.evaluate(TUMUNU_GOSTER_JS)
            page.wait_for_timeout(5000)
        except Exception:
            pass

        tum = {}
        for _ in range(500):  # sayfalama varsa ilerle
            once = len(tum)
            for h in page.evaluate(SATIR_JS):
                tum[tuple(h[:9])] = h
            ileri = page.locator(".paginate_button.next:not(.disabled), .dt-paging-button.next:not(.disabled)")
            if len(tum) == once or not ileri.count():
                break
            ileri.first.click(force=True)
            page.wait_for_timeout(1000)

        os.makedirs("hedef_debug", exist_ok=True)
        with open("hedef_debug/sayfa.html", "w", encoding="utf-8") as f:
            f.write(page.content())
        with open("hedef_debug/istekler.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(istekler))
        page.screenshot(path="hedef_debug/ekran.png")
        browser.close()
    return list(tum.values())


if __name__ == "__main__":
    satirlar = cek()
    kayitlar = donustur(satirlar)
    if not kayitlar:
        sys.exit("Satır bulunamadı. JSON değiştirilmedi. hedef_debug klasörünü gönderin.")
    eski = []
    if os.path.exists(CIKTI):
        with open(CIKTI, encoding="utf-8") as f:
            eski = json.load(f)  # dosya bozuksa burada durur, üzerine yazılmaz
        shutil.copy(CIKTI, "yedek.json")
    cekilen = len(kayitlar)
    kayitlar = birlestir(eski, kayitlar)
    with open(CIKTI, "w", encoding="utf-8") as f:
        json.dump(kayitlar, f, ensure_ascii=False, indent=2)
    print(f"{cekilen} çekildi, önceki {len(eski)}, toplam {len(kayitlar)} kayıt yazıldı. İlk kayıt: {kayitlar[0]}")
    print("Ham satır örneği:", satirlar[0])
