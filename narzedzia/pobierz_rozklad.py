#!/usr/bin/env python3
"""Pobiera rozkład jazdy ZKM Białogard (PDF-y z zkmb.pl) i zapisuje go do data/rozklad.js.

Użycie:
    pip install pymupdf
    python3 narzedzia/pobierz_rozklad.py            # pobierz i zapisz, jeśli coś się zmieniło
                                                    # (zawsze zapisuje też datę sprawdzenia: data/sprawdzono.js)
    python3 narzedzia/pobierz_rozklad.py --sprawdz  # tylko sprawdź (kod 1 = dane nieaktualne)

Każdy PDF na zkmb.pl to jedna tabliczka: linia + przystanek + kierunek.
Skrypt czyta z niego godziny odjazdów (dzień powszedni oraz sobota/niedziela),
listę przystanków z czasem jazdy i objaśnienia oznaczeń.
"""
import argparse
import concurrent.futures
import datetime
import http.client
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
import zoneinfo

import pymupdf

STRONA = "https://www.zkmb.pl/rozklad-jazdy/"
KATALOG = os.path.dirname(os.path.abspath(__file__))
WYJSCIE = os.path.join(KATALOG, "..", "data", "rozklad.js")
SPRAWDZONO = os.path.join(KATALOG, "..", "data", "sprawdzono.js")

# Kursy zaznaczone na żółto w PDF dostają ten znak (w objaśnieniach: żółty prostokąt).
ZNAK_ZOLTY = "#"


# Te same przystanki bywają w PDF-ach zapisane różnie (literówki, skróty).
ALIASY = {
    "rondo": "stamma rondo",
    "zwyciestwa": "zwyciestwa rondo",
    "polczynska 22": "polczynska 22 i",
    "gruwaldzka mdk": "grunwaldzka mdk",
    "wojska poslkiego poczta": "wojska polskiego poczta",
    "kisielice duze zaklad doswiadcz": "kisielice duze zaklad dosw",
}


def klucz(nazwa):
    """Wspólny identyfikator przystanku niezależny od pisowni."""
    n = nazwa.replace("(NŻ)", "").replace("ł", "l").replace("Ł", "L").lower()
    n = unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode()
    n = re.sub(r"\bosiedle\b", "os", n)
    n = " ".join(re.sub(r"[-.,]", " ", n).split())
    return ALIASY.get(n, n)


def pobierz(url, proby=4):
    """Pobiera plik; serwer ZKMB czasem się zawiesza, więc ponawiamy z rosnącą przerwą."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (rozklad-bialogard)"})
    for proba in range(proby):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except (OSError, http.client.HTTPException) as e:
            if proba == proby - 1:
                raise RuntimeError(f"Nie udało się pobrać {url}: {e}") from e
            time.sleep(2 ** proba)


def wiersze(slowa, tol=4):
    """Grupuje słowa w wiersze po współrzędnej y."""
    out = []
    for w in sorted(slowa, key=lambda w: (w[1], w[0])):
        yc = (w[1] + w[3]) / 2
        if out and abs(out[-1][0] - yc) <= tol:
            out[-1][1].append(w)
        else:
            out.append([yc, [w]])
    return [(y, sorted(ws, key=lambda w: w[0])) for y, ws in out]


def tekst(ws):
    return " ".join(w[4] for w in ws)


def czytaj_pdf(pdf, nazwa_pliku=""):
    strona = pymupdf.open(stream=pdf, filetype="pdf")[0]
    m = strona.rotation_matrix  # PDF-y są obrócone o 90°, pracujemy na współrzędnych "jak widać"
    W = [tuple(pymupdf.Rect(w[:4]) * m) + (w[4],) for w in strona.get_text("words")]
    rysunki = strona.get_drawings()

    def znajdz(t):
        return next(w for w in W if w[4] == t)

    przyst, kier, godz, czas, sob = (znajdz(t) for t in ("Przystanek:", "Kierunek", "Godz.", "Czas", "SOBOTA"))
    lista = znajdz("Przystanki:")

    granica_godzin = godz[0] + 24
    ostatnia = max((w for w in W if (w[0] + w[2]) / 2 < granica_godzin and w[4] in ("22", "23") and w[1] > godz[3]),
                   key=lambda w: w[3])
    koniec_tabeli = ostatnia[3] + 2
    objasnienia_start = min((w for w in W if w[4].startswith(("Objaś", "Tolerancja")) and w[1] > koniec_tabeli - 5),
                            key=lambda w: w[1], default=None)

    def wypelnienie(r, g, b, tol):
        return [d["rect"] * m for d in rysunki if d.get("fill")
                and abs(d["fill"][0] - r) < tol and abs(d["fill"][1] - g) < tol and abs(d["fill"][2] - b) < tol]

    zolte = wypelnienie(1.0, 0.95, 0.8, 0.06)
    kolumna_sob = wypelnienie(0.85, 0.88, 0.95, 0.03)
    lewa_sob = min(r.x0 for r in kolumna_sob) if kolumna_sob else sob[0] - 11

    def na_zolto(w):
        cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        return any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in zolte)

    # nagłówek
    nazwa = tekst([w for w in W if przyst[3] < w[1] < kier[1] - 1 and przyst[0] - 2 <= w[0] < 450])
    kierunek = tekst([w for w in W if kier[3] < w[1] < kier[3] + 16 and kier[0] - 2 <= w[0] < 450])
    wazny = next((w[4] for w in W if re.match(r"\d\d\.\d\d\.\d{4}$", w[4])), None)

    # tabela godzin
    siatka = [w for w in W if godz[3] < (w[1] + w[3]) / 2 < koniec_tabeli and w[0] < lista[0] - 5]
    godziny = [(w, int(w[4])) for w in siatka if (w[0] + w[2]) / 2 < granica_godzin and re.fullmatch(r"\d{1,2}", w[4])]
    odjazdy = {"R": [], "SN": []}
    for w in siatka:
        if (w[0] + w[2]) / 2 < granica_godzin or w[4] == "Minuty":
            continue
        czesci = re.findall(r"(\d{2})([^\d\s]*)", w[4])
        if not czesci or "".join(a + b for a, b in czesci) != w[4]:
            print("Nie rozumiem:", nazwa_pliku, w[4], file=sys.stderr)
            continue
        yc = (w[1] + w[3]) / 2
        g, h = min(godziny, key=lambda gh: abs((gh[0][1] + gh[0][3]) / 2 - yc))
        if abs((g[1] + g[3]) / 2 - yc) > 6:
            print("Niepewny wiersz:", nazwa_pliku, w[4], file=sys.stderr)
        dzien = "SN" if w[0] >= lewa_sob - 4 else "R"
        for minuty, znak in czesci:
            if na_zolto(w):
                znak = ZNAK_ZOLTY + znak
            odjazdy[dzien].append([f"{h:02d}:{minuty}", znak])
    for d in odjazdy:
        odjazdy[d].sort()

    # lista przystanków z czasem jazdy (czasem w dwóch kolumnach – dwa warianty trasy)
    trasa = []
    nazwy = [w for w in W if w[1] > lista[3] and lista[0] - 3 <= w[0] < czas[0] - 3 and w[1] < koniec_tabeli]
    czasy = [w for w in W if (w[1] + w[3]) / 2 > czas[3] + 2 and w[0] >= czas[0] - 6 and w[1] < koniec_tabeli
             and w[4] != "jazdy"]
    # kolumny czasu jazdy: nowa kolumna dopiero przy wyraźnej przerwie (literki bywają lekko przesunięte)
    granice = []
    for x in sorted(w[0] for w in czasy):
        if not granice or x - granice[-1][1] > 12:
            granice.append([x, x])
        else:
            granice[-1][1] = x

    def kolumna(x):
        return next(i for i, (a, b) in enumerate(granice) if a - 0.5 <= x <= b + 0.5)
    for y, ws in wiersze(nazwy):
        nazwa_p = tekst(ws)
        nz = "(NŻ)" in nazwa_p
        wiersz = {"n": nazwa_p.replace("(NŻ)", "").strip(), "m": [None] * len(granice)}
        for o in czasy:
            if abs((o[1] + o[3]) / 2 - y) < 5:
                k = kolumna(o[0])
                wiersz["m"][k] = int(o[4]) if o[4].isdigit() else o[4]
        if nz:
            wiersz["nz"] = 1
        trasa.append(wiersz)

    # objaśnienia
    obj, uwagi = {}, []
    if objasnienia_start:
        for y, ws in wiersze([w for w in W if w[1] > objasnienia_start[1] - 2 and w[0] < 560
                              and not w[4].startswith("Objaś")]):
            if any(r.y0 - 2 <= y <= r.y1 + 2 and r.x1 <= ws[0][0] + 3 for r in zolte):
                obj[ZNAK_ZOLTY] = tekst(ws)
            elif len(ws[0][4]) <= 3 and len(ws) > 1 and ws[1][0] - ws[0][2] > 6:
                obj[ws[0][4]] = tekst(ws[1:])
            else:
                uwagi.append(tekst(ws))

    nazwa = nazwa.replace("(NŻ)", "").strip()
    for i, w in enumerate(trasa):
        w["k"] = klucz(nazwa) if i == 0 else klucz(w["n"])  # 1. pozycja to zawsze ten przystanek
    return {"przystanek": nazwa, "k": klucz(nazwa), "kierunek": kierunek, "waznyOd": wazny, "odjazdy": odjazdy,
            "trasa": trasa, "obj": obj, "uwagi": uwagi}


def rozdziel_linie(t):
    """Wspólną tabliczkę kilku linii dzieli na osobne tabliczki, po jednej na linię.

    ZKMB czasem publikuje jedną tabliczkę dla linii 1 i 2 (np. „1_2-kier-...pdf”), a przy każdym
    kursie literka mówi, która linia go wykonuje, z objaśnieniem „Kurs realizuje linia nr 2”.
    Bez rozdzielenia wszystkie kursy wyglądałyby na stronie jak linia z nazwy katalogu.
    """
    linie = {}  # znak -> numer linii
    for znak, opis in t["obj"].items():
        m = re.fullmatch(r"\s*kurs realizuje linia nr\s*(\w+)\s*", opis, re.IGNORECASE)
        if m:
            linie[znak] = m.group(1)
    if not linie:
        return [t]
    wynik = []
    for numer in sorted(set(linie.values()), key=lambda x: (len(x), x)):
        znaki = [z for z, n in linie.items() if n == numer]

        def bez_linii(oznaczenie):
            return "".join(c for c in oznaczenie if c not in linie)

        odjazdy = {dzien: [[g, bez_linii(o)] for g, o in lista
                           if any(z in o for z in znaki) or not any(z in o for z in linie)]
                   for dzien, lista in t["odjazdy"].items()}
        obj = {z: opis for z, opis in t["obj"].items() if z not in linie}
        wynik.append({**t, "linia": numer, "odjazdy": odjazdy, "obj": obj})
    return wynik


def data_iso(ddmmrrrr):
    d, m, r = ddmmrrrr.split(".")
    return f"{r}-{m}-{d}"


def zbuduj_dane():
    html = pobierz(STRONA).decode("utf-8", "replace")
    linki = sorted(set(re.findall(r'href="([^"]+/rozklad/[^"]+\.pdf)"', html)))
    if not linki:
        sys.exit("Nie znalazłem żadnych PDF-ów z rozkładem na " + STRONA)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pula:
        pliki = list(pula.map(pobierz, linki))

    tabliczki = []
    for url, pdf in zip(linki, pliki):
        rodzaj, linia, plik = re.search(r"/rozklad/([^/]+)/([^/]+)/([^/]+)$", url).groups()
        t = {"linia": linia, "rodzaj": rodzaj, "pdf": url, **czytaj_pdf(pdf, plik)}
        for czesc in rozdziel_linie(t):
            tabliczki.append(czesc)
            print(f"linia {czesc['linia']:>2}  {czesc['przystanek']:<35} → {czesc['kierunek']}")

    # nazwa do wyświetlania: z nagłówka tabliczki, a dla pętli bez tabliczki – z listy przystanków
    przystanki = {}
    for t in tabliczki:
        przystanki.setdefault(t["k"], t["przystanek"])
    for t in tabliczki:
        for w in t["trasa"]:
            przystanki.setdefault(w["k"], w["n"])

    return {
        "zrodlo": STRONA,
        "przystanki": przystanki,
        "pobrano": datetime.date.today().isoformat(),
        "waznyOd": sorted({t["waznyOd"] for t in tabliczki if t["waznyOd"]}, key=data_iso),
        "tabliczki": tabliczki,
    }


def wczytaj_obecne():
    try:
        with open(WYJSCIE, encoding="utf-8") as f:
            tekst = f.read()
        return json.loads(tekst[tekst.index("=") + 1:].strip().rstrip(";"))
    except (OSError, ValueError):
        return None


def bez_daty(dane):
    """Dane do porównania: bez daty pobrania i niezależnie od kolejności dat ważności."""
    if not dane:
        return None
    wynik = {k: v for k, v in dane.items() if k != "pobrano"}
    wynik["waznyOd"] = sorted(wynik.get("waznyOd", []), key=data_iso)
    return wynik


def opisz_roznice(stare, nowe):
    """Krótki raport, co się zmieniło w rozkładzie."""
    if not stare:
        return ["brak poprzednich danych"]
    a = {t["pdf"]: t for t in stare["tabliczki"]}
    b = {t["pdf"]: t for t in nowe["tabliczki"]}
    wynik = []
    for u in sorted(set(b) - set(a)):
        wynik.append("nowa tabliczka: " + u.rsplit("/", 1)[-1])
    for u in sorted(set(a) - set(b)):
        wynik.append("usunięta tabliczka: " + u.rsplit("/", 1)[-1])
    for u in sorted(set(a) & set(b)):
        pola = [k for k in b[u] if a[u].get(k) != b[u][k]]
        if pola:
            wynik.append(f"zmieniona tabliczka: {u.rsplit('/', 1)[-1]} ({', '.join(pola)})")
    if stare.get("waznyOd") != nowe.get("waznyOd"):
        wynik.append(f"daty ważności: {stare.get('waznyOd')} → {nowe.get('waznyOd')}")
    return wynik or ["inne zmiany w danych"]


def zapisz_sprawdzono():
    """Zapisuje, kiedy ostatnio porównano dane z zkmb.pl (strona pokazuje to w stopce)."""
    teraz = datetime.datetime.now(zoneinfo.ZoneInfo("Europe/Warsaw"))
    with open(SPRAWDZONO, "w", encoding="utf-8") as f:
        f.write("// Wygenerowane przez narzedzia/pobierz_rozklad.py – data ostatniego sprawdzenia rozkładu na zkmb.pl.\n")
        f.write("window.SPRAWDZONO = ")
        json.dump({"data": teraz.strftime("%Y-%m-%d"), "godzina": teraz.strftime("%H:%M")}, f)
        f.write(";\n")
    print(f"Sprawdzono: {teraz:%Y-%m-%d %H:%M} ({os.path.relpath(SPRAWDZONO)})")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sprawdz", action="store_true",
                        help="tylko sprawdź, czy data/rozklad.js jest aktualny (kod wyjścia 1 = nieaktualny)")
    args = parser.parse_args()

    nowe = zbuduj_dane()
    stare = wczytaj_obecne()
    if bez_daty(stare) == bez_daty(nowe):
        print(f"\nRozkład jest aktualny ({len(nowe['tabliczki'])} tabliczek, bez zmian od {stare['pobrano']}).")
        if not args.sprawdz:
            zapisz_sprawdzono()
        return
    print("\nRozkład na zkmb.pl różni się od data/rozklad.js:")
    for linia in opisz_roznice(stare, nowe):
        print(" -", linia)
    if args.sprawdz:
        sys.exit(1)
    with open(WYJSCIE, "w", encoding="utf-8") as f:
        f.write("// Wygenerowane przez narzedzia/pobierz_rozklad.py – nie edytuj ręcznie.\n")
        f.write("window.ROZKLAD = ")
        json.dump(nowe, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")
    print(f"Zapisano {len(nowe['tabliczki'])} tabliczek do {os.path.relpath(WYJSCIE)}")
    zapisz_sprawdzono()


if __name__ == "__main__":
    main()
