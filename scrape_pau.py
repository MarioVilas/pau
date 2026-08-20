#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "beautifulsoup4", "pymupdf"]
# ///
"""Crea un corpus indexable de examenes PAU/EBAU desde examenesdepau.com.

Cuatro etapas idempotentes: crawl -> download -> extract -> index.
Relanzar el script solo hace el trabajo que falta.

Uso tipico:
    python3 scrape_pau.py --listar-comunidades
    python3 scrape_pau.py --comunidades catalunya --listar-materias
    python3 scrape_pau.py --comunidades catalunya --materias biologia --dry-run
    python3 scrape_pau.py --comunidades catalunya --materias biologia fisica

Lo habitual es dejar la seleccion fija en config.toml (ver config.example.toml)
y limitarse a ejecutar `python3 scrape_pau.py`.

El sitio limita las descargas por dia: cuando se agota, el script para solo e
indexa lo que llevaba. Relanzalo al dia siguiente y sigue donde quedo.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
import threading
import time
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.examenesdepau.com"

# La web devuelve 403 sin un User-Agent de navegador.
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

ROOT = Path(__file__).resolve().parent
CORPUS = ROOT / "corpus"
INDEX = ROOT / "index"
CACHE = ROOT / ".cache"
CACHE_HTML = CACHE / "html"
CONFIG = ROOT / "config.toml"

DEFAULTS = {
    "comunidades": [],
    "materias": [],
    "desde_anio": 0,
    "hasta_anio": 9999,
    "jobs": 3,
    "pausa": 0.5,
}

TIMEOUT = 60
REINTENTOS = 5
RETRYABLES = {403, 408, 429}
# El sitio limita las descargas por dia y las corta con un 403 que en realidad
# sirve esta pagina. No es un error transitorio: hay que volver mañana.
MARCA_CUOTA = b"Cuota diaria superada"
CUOTA_DIARIA = 300  # PDFs/dia observados, solo para estimar en --dry-run
MIN_CHARS_TEXTO = 100  # por debajo de esto sospechamos un PDF escaneado
MIN_ACIERTOS_IDIOMA = 5  # menos que esto no alcanza para decidir un idioma
MARGEN_IDIOMA = 2.0  # el ganador tiene que doblar al segundo

# --------------------------------------------------------------------------
# Deteccion de idioma
# --------------------------------------------------------------------------
# Palabras funcionales por idioma, escritas sin acentos porque el texto se
# normaliza antes de comparar. No hace falta que sean exclusivas: mas abajo se
# descarta automaticamente todo lo que aparezca en mas de un idioma.
PALABRAS = {
    "ca": {
        "amb", "aquest", "aquesta", "aixo", "aixi", "cal", "dels", "els",
        "fer", "hi", "les", "molt", "poden", "seva", "seu", "tambe", "tots",
        "seguent", "segons", "quina", "quines", "quin", "quins", "seguents",
        "dues", "aquestes", "pot", "han", "son",
    },
    "es": {
        "con", "este", "esta", "esto", "asi", "desde", "los", "las", "hacer",
        "muy", "pueden", "sus", "tambien", "todos", "siguiente", "segun",
        "cual", "cuales", "siguientes", "dos", "del", "puede", "han", "son",
    },
    "gl": {
        "unha", "dunha", "dun", "coa", "cos", "polo", "pola", "tamen",
        "ainda", "moi", "moito", "onde", "cando", "seguinte", "seguintes",
        "cales", "tenen", "pode", "poden", "non", "aos", "ese", "eses",
    },
    "eu": {
        "eta", "dira", "dute", "duten", "diren", "ez", "bat", "batek", "hau",
        "hori", "zein", "zer", "nola", "ere", "baina", "edo", "bere", "haren",
        "gehiago", "hurrengo", "ondoren", "beraz", "guztiak", "arabera",
        "dagoen", "izan", "behar",
    },
    # Los idiomas extranjeros tambien son materias de PAU. Van aca sobre todo
    # para que sus examenes no se cuelen como gallego o castellano: palabras
    # como "non", "con" o "del" son italianas ademas de peninsulares, y al
    # declararlas en ambos idiomas dejan de contar como discriminantes.
    "it": {
        "che", "gli", "della", "delle", "nella", "sono", "questo", "questa",
        "perche", "anche", "piu", "essere", "viene", "dopo", "quando",
        "tutti", "molto", "non", "con", "del", "una", "dei", "alla",
    },
    "en": {
        "the", "and", "of", "to", "in", "that", "is", "with", "which",
        "from", "this", "these", "are", "was", "been", "for", "your", "you",
    },
    "fr": {
        "une", "dans", "pour", "avec", "cette", "sont", "plus", "aussi",
        "mais", "tout", "leur", "nous", "vous", "est", "qui", "ces", "cet",
    },
    "de": {
        "der", "die", "das", "und", "ist", "nicht", "ein", "eine", "mit",
        "sich", "auch", "werden", "wird", "dass", "oder", "aber", "diese",
        "wenn", "den", "dem",
    },
    "pt": {
        "nao", "sao", "muito", "voce", "ela", "uma", "com", "para", "pelo",
        "pela", "esse", "isso", "entao", "tambem", "onde", "quando",
    },
}
# Solo sirven las que no comparte ningun otro idioma.
DISCRIMINANTES = {
    idi: pals - set().union(*(o for j, o in PALABRAS.items() if j != idi))
    for idi, pals in PALABRAS.items()
}
# El valenciano no es otro idioma sino una variante del catalan, asi que no
# entra en la votacion: se detecta aparte comparando formas caracteristicas.
VARIANTE_VALENCIANA = {"hui", "meua", "teua", "seua", "meues", "teues", "seues",
                       "eixe", "eixa", "esta", "este", "vore", "atre"}
VARIANTE_CENTRAL = {"avui", "meva", "teva", "seva", "meves", "teves", "seves",
                    "aquest", "aquesta", "veure", "altre"}

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def sin_acentos(palabra: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", palabra)
        if unicodedata.category(c) != "Mn"
    ).replace("ç", "c")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class CuotaAgotada(RuntimeError):
    """El sitio agoto la cuota diaria de descargas. Reintentar no sirve."""


class Fetcher:
    """Cliente HTTP con reintentos, backoff y pausa entre requests."""

    def __init__(self, pausa: float = DEFAULTS["pausa"]):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        self.pausa = pausa
        self._lock = threading.Lock()
        self._ultimo = 0.0

    def _esperar(self) -> None:
        with self._lock:
            delta = time.monotonic() - self._ultimo
            if delta < self.pausa:
                time.sleep(self.pausa - delta)
            self._ultimo = time.monotonic()

    def get(self, url: str) -> requests.Response:
        ultimo_error: Exception | None = None
        for intento in range(REINTENTOS):
            self._esperar()
            try:
                r = self.session.get(url, timeout=TIMEOUT)
                if r.status_code == 200:
                    return r
                if r.status_code == 403 and MARCA_CUOTA in r.content:
                    raise CuotaAgotada(
                        "cuota diaria de descargas agotada (se renueva a medianoche)"
                    )
                # El sitio tambien usa 403 cuando lo apuramos, asi que ese caso
                # se reintenta con backoff.
                if r.status_code in RETRYABLES or r.status_code >= 500:
                    ultimo_error = RuntimeError(f"HTTP {r.status_code}")
                else:
                    raise RuntimeError(f"HTTP {r.status_code}")
            except requests.RequestException as e:
                ultimo_error = e
            if intento < REINTENTOS - 1:
                time.sleep(2**intento)  # 1, 2, 4, 8 s

        raise RuntimeError(f"fallo tras {REINTENTOS} intentos: {url}: {ultimo_error}")


# --------------------------------------------------------------------------
# Registro de errores
# --------------------------------------------------------------------------


@dataclass
class Errores:
    items: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, etapa: str, ref: str, motivo: str, quiet: bool = False) -> None:
        with self._lock:
            self.items.append({"etapa": etapa, "ref": ref, "motivo": motivo})
        if not quiet:  # los pendientes por cuota son cientos: no inundan el log
            log(f"  ! [{etapa}] {ref}: {motivo}")

    def guardar(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8"
        )


ERRORES = Errores()


# --------------------------------------------------------------------------
# Catalogo: que comunidades y materias existen, y como se llaman
# --------------------------------------------------------------------------

CATALOGO_JSON = CACHE / "catalogo.json"
RE_LOC = re.compile(r"<loc>([^<]+)</loc>")
RE_NOMBRE = re.compile(r'href="/examenes/([a-z0-9-]+)/"[^>]*>([^<]{2,80})</a>')


def construir_catalogo(fetcher: Fetcher) -> dict:
    """Descubre comunidades, materias y sus combinaciones reales.

    Dos peticiones: el sitemap da la verdad completa sobre que pares
    (comunidad, materia) existen, y /catalogo/ da los nombres oficiales.
    """
    locs = RE_LOC.findall(fetcher.get(f"{BASE}/sitemap.xml").text)
    pares: dict[str, set[str]] = {}
    sueltos: set[str] = set()
    prefijo = f"{BASE}/examenes/"
    for loc in locs:
        if not loc.startswith(prefijo):
            continue
        partes = loc[len(prefijo):].strip("/").split("/")
        # Los años tambien son slugs de primer nivel: no son materias.
        if len(partes) == 1 and not partes[0].isdigit():
            sueltos.add(partes[0])
        elif len(partes) == 2 and not partes[1].isdigit():
            pares.setdefault(partes[0], set()).add(partes[1])

    # Lo que aparece como primer segmento de un par es una comunidad; el resto
    # de los slugs sueltos son materias.
    comunidades = sorted(pares)
    materias = sorted(sueltos - set(comunidades))

    # /catalogo/ nombra solo una parte (las del menu); el resto se resuelve
    # luego, bajo demanda, con el <title> del listado. Cada slug aparece dos
    # veces —"Galicia" en el menu y "Examenes de ABAU de Galicia" en la ficha—
    # y nos quedamos con la primera, que es el nombre limpio.
    nombres: dict[str, str] = {}
    siglas: dict[str, str] = {}
    for slug, texto in RE_NOMBRE.findall(fetcher.get(f"{BASE}/catalogo/").text):
        texto = re.sub(r"\s+", " ", unescape(texto)).strip()
        m = re.match(r"Exámenes de (\w+) de ", texto)
        if m:
            siglas.setdefault(slug, m.group(1))  # PAU, EBAU, ABAU, EAU...
        else:
            nombres.setdefault(slug, texto)

    catalogo = {
        "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "comunidades": {c: nombres.get(c, c) for c in comunidades},
        "siglas": {c: siglas.get(c, "PAU") for c in comunidades},
        "materias": {m: nombres.get(m) for m in materias},
        "pares": {c: sorted(ms) for c, ms in sorted(pares.items())},
    }
    CATALOGO_JSON.parent.mkdir(parents=True, exist_ok=True)
    CATALOGO_JSON.write_text(
        json.dumps(catalogo, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return catalogo


def cargar_catalogo(fetcher: Fetcher, force: bool = False) -> dict:
    if CATALOGO_JSON.exists() and not force:
        return json.loads(CATALOGO_JSON.read_text(encoding="utf-8"))
    log("[catalogo] descubriendo comunidades y materias...")
    return construir_catalogo(fetcher)


def nombre_materia(fetcher: Fetcher, catalogo: dict, comunidad: str,
                   materia: str) -> str:
    """Nombre oficial de una materia, cacheado en el catalogo.

    El titulo del listado es "<SIGLAS> de <MATERIA> de <COMUNIDAD> de <año> a
    <año> | ...". Como las materias llevan preposiciones ("Historia de la
    Filosofia"), hay que anclar el corte en el nombre de la comunidad en vez
    de parar en el primer " de ".
    """
    if catalogo["materias"].get(materia):
        return catalogo["materias"][materia]

    nombre = materia
    try:
        html = fetcher.get(f"{BASE}/examenes/{comunidad}/{materia}/").text
        titulo = re.search(r"<title>(.*?)</title>", html, re.S)
        com = re.escape(catalogo["comunidades"].get(comunidad, comunidad))
        if titulo:
            m = re.match(rf"\s*\S+ de (.+) de {com} de \d{{4}}",
                         unescape(titulo.group(1)))
            if m:
                nombre = m.group(1).strip()
    except Exception:
        pass
    catalogo["materias"][materia] = nombre
    CATALOGO_JSON.write_text(
        json.dumps(catalogo, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return nombre


def listar_comunidades(catalogo: dict) -> None:
    print(f"{len(catalogo['comunidades'])} comunidades disponibles:\n")
    for slug, nombre in sorted(catalogo["comunidades"].items(), key=lambda x: x[1]):
        sig = catalogo["siglas"].get(slug, "PAU")
        n = len(catalogo["pares"].get(slug, []))
        print(f"  {slug:24} {nombre:<28} {sig:<5} {n:>3} materias")


def listar_materias(fetcher: Fetcher, catalogo: dict,
                    comunidades: list[str]) -> None:
    comunidades = comunidades or sorted(catalogo["comunidades"])
    for comunidad in comunidades:
        slugs = catalogo["pares"].get(comunidad, [])
        nombre_com = catalogo["comunidades"].get(comunidad, comunidad)
        print(f"\n{nombre_com} ({comunidad}) — {len(slugs)} materias:\n")
        for slug in slugs:
            print(f"  {slug:28} {nombre_materia(fetcher, catalogo, comunidad, slug)}")


# --------------------------------------------------------------------------
# Etapa 1: crawl
# --------------------------------------------------------------------------

RE_EXAMEN_HREF = re.compile(r"^/examen/([a-z0-9-]+)/([A-Za-z0-9]+)/$")
RE_CONVOCATORIA = re.compile(r"(Ordinaria|Extraordinaria)\s+de\s+(\d{4})", re.I)
# Los slugs viejos dicen "selectividad" y los nuevos "pau", asi que ordenarlos
# alfabeticamente no da orden cronologico: sacamos el año del propio slug.
RE_ANIO_SLUG = re.compile(r"-(\d{4})-(ordinaria|extraordinaria)$")


def orden_slug(slug: str) -> tuple[int, str]:
    m = RE_ANIO_SLUG.search(slug)
    return (int(m.group(1)), m.group(2)) if m else (0, slug)


def listar_examenes(fetcher: Fetcher, comunidad: str,
                    materia: str) -> list[tuple[str, str]]:
    """Devuelve [(slug, id)] de una materia, recorriendo toda la paginacion."""
    vistos: dict[str, str] = {}
    pagina = 1
    while True:
        url = f"{BASE}/examenes/{comunidad}/{materia}/"
        if pagina > 1:
            url += f"?page={pagina}"
        soup = BeautifulSoup(fetcher.get(url).text, "html.parser")

        nuevos = 0
        for a in soup.select('a[href^="/examen/"]'):
            m = RE_EXAMEN_HREF.match(a["href"])
            if m and m.group(2) not in vistos:
                vistos[m.group(2)] = m.group(1)
                nuevos += 1
        if nuevos == 0:
            break

        # Solo seguimos si la propia pagina enlaza a la siguiente.
        if not soup.select_one(f'a[href*="page={pagina + 1}"]'):
            break
        pagina += 1

    return [(slug, eid) for eid, slug in vistos.items()]


def parsear_ficha(html: str, comunidad: str, materia: str, nombre: str,
                  examen_id: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    # Tabla de propiedades: <th>Etiqueta</th><td>Valor</td>
    props: dict[str, str] = {}
    fase: list[str] = []
    for tr in soup.select("table tr"):
        th, td = tr.find("th"), tr.find("td")
        if not th or not td:
            continue
        clave = th.get_text(strip=True)
        props[clave] = td.get_text(" ", strip=True)
        if clave == "Fase":
            fase = [b.get_text(strip=True) for b in td.select("span.badge")]

    conv_txt = props.get("Convocatoria", "")
    m = RE_CONVOCATORIA.search(conv_txt)
    if not m:
        raise ValueError(f"no pude parsear la convocatoria: {conv_txt!r}")
    convocatoria, anio = m.group(1).lower(), int(m.group(2))

    # Los enlaces de descarga apuntan a /files/<tipo>/<id>/.
    pdfs: dict[str, str] = {}
    for a in soup.select('a[href^="/files/"]'):
        partes = a["href"].strip("/").split("/")
        if len(partes) == 3 and partes[0] == "files":
            pdfs[partes[1]] = BASE + a["href"]

    temas = [
        {
            "nombre": item.get_text(strip=True),
            "url": BASE + item["href"] if item.get("href") else None,
        }
        for item in soup.select('a[itemprop="name"][href^="/tema/"]')
    ]

    return {
        "id": examen_id,
        "url": url,
        "comunidad_slug": comunidad,
        "comunidad": props.get("Comunidad Autónoma", comunidad),
        "materia_slug": materia,
        "materia": nombre,
        "asignatura_web": props.get("Asignatura"),
        "anio": anio,
        "convocatoria": convocatoria,
        "fase": fase,
        "temas": temas,
        "pdfs": pdfs,
        "archivos": {},
    }


def etapa_crawl(fetcher: Fetcher, catalogo: dict, seleccion: list[tuple[str, str]],
                limit: int | None, desde: int, hasta: int,
                force: bool) -> list[dict]:
    CACHE_HTML.mkdir(parents=True, exist_ok=True)
    registros: list[dict] = []

    for comunidad, materia in seleccion:
        log(f"[crawl] {comunidad}/{materia}")
        try:
            entradas = listar_examenes(fetcher, comunidad, materia)
        except Exception as e:
            ERRORES.add("crawl", f"listado/{comunidad}/{materia}", str(e))
            continue
        log(f"  {len(entradas)} examenes en el listado")
        nombre = nombre_materia(fetcher, catalogo, comunidad, materia)

        recogidos = 0
        # Del mas nuevo al mas viejo, para que --limit deje lo mas util.
        for slug, examen_id in sorted(entradas, key=lambda x: orden_slug(x[0]),
                                      reverse=True):
            if limit is not None and recogidos >= limit:
                break
            url = f"{BASE}/examen/{slug}/{examen_id}/"
            cache_file = CACHE_HTML / f"{examen_id}.html"
            try:
                if cache_file.exists() and not force:
                    html = cache_file.read_text(encoding="utf-8")
                else:
                    html = fetcher.get(url).text
                    cache_file.write_text(html, encoding="utf-8")
                reg = parsear_ficha(html, comunidad, materia, nombre,
                                    examen_id, url)
            except Exception as e:
                ERRORES.add("crawl", url, str(e))
                continue

            if not (desde <= reg["anio"] <= hasta):
                continue
            registros.append(reg)
            recogidos += 1

    registros.sort(key=lambda r: (r["comunidad_slug"], r["materia_slug"],
                                  -r["anio"], r["convocatoria"]))
    return registros


# --------------------------------------------------------------------------
# Rutas de salida
# --------------------------------------------------------------------------


def asignar_rutas(registros: list[dict]) -> None:
    """Calcula el directorio de cada examen, desambiguando colisiones.

    Normalmente hay un unico examen por (anio, convocatoria), pero si la web
    publicara un segundo lo distinguimos con el id en vez de pisarlo.
    """
    usados: dict[str, str] = {}
    for reg in registros:
        raiz = f"{reg['comunidad_slug']}/{reg['materia_slug']}"
        base = f"{reg['anio']}-{reg['convocatoria']}"
        clave = f"{raiz}/{base}"
        if usados.get(clave, reg["id"]) != reg["id"]:
            base = f"{base}-{reg['id']}"
            clave = f"{raiz}/{base}"
        usados[clave] = reg["id"]
        reg["dir"] = clave


# --------------------------------------------------------------------------
# Etapa 2: download
# --------------------------------------------------------------------------


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def descargar_pdf(fetcher: Fetcher, url: str, destino: Path, force: bool) -> None:
    if destino.exists() and destino.stat().st_size > 0 and not force:
        with destino.open("rb") as f:
            if f.read(5) == b"%PDF-":
                return  # ya estaba, intacto

    destino.parent.mkdir(parents=True, exist_ok=True)
    r = fetcher.get(url)
    ctype = r.headers.get("Content-Type", "")
    if "pdf" not in ctype.lower():
        raise RuntimeError(f"Content-Type inesperado: {ctype!r}")
    if not r.content.startswith(b"%PDF-"):
        raise RuntimeError("el cuerpo no empieza con %PDF-")

    tmp = destino.with_suffix(destino.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(destino)  # atomico: nunca queda un .pdf a medias


def etapa_download(fetcher: Fetcher, registros: list[dict], jobs: int,
                   force: bool) -> bool:
    """Baja los PDFs. Devuelve True si quedo trabajo por la cuota diaria."""
    tareas = [(reg, tipo, url)
              for reg in registros for tipo, url in reg["pdfs"].items()]

    log(f"[download] {len(tareas)} PDFs de {len(registros)} examenes")
    cuota = threading.Event()

    def trabajo(t):
        reg, tipo, url = t
        destino = CORPUS / reg["dir"] / f"{tipo}.pdf"
        # Una vez agotada la cuota no tiene sentido seguir pidiendo.
        if cuota.is_set() and not destino.exists():
            return reg, tipo, destino, "pendiente: cuota diaria agotada"
        try:
            descargar_pdf(fetcher, url, destino, force)
            return reg, tipo, destino, None
        except CuotaAgotada as e:
            cuota.set()
            return reg, tipo, destino, str(e)
        except Exception as e:
            return reg, tipo, destino, str(e)

    hechos = pendientes = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for reg, tipo, destino, err in pool.map(trabajo, tareas):
            if err:
                es_cuota = "cuota" in err
                pendientes += es_cuota
                ERRORES.add("download", f"{reg['dir']}/{tipo}", err, quiet=es_cuota)
                continue
            reg["archivos"][tipo] = {
                "pdf": str(destino.relative_to(ROOT)),
                "bytes": destino.stat().st_size,
                "sha256": sha256(destino),
            }
            hechos += 1
            if hechos % 25 == 0:
                log(f"  {hechos}/{len(tareas)}")
    log(f"  {hechos}/{len(tareas)} PDFs en disco")
    if pendientes:
        log(f"  {pendientes} quedaron pendientes por la cuota diaria del sitio")
    return bool(pendientes)


# --------------------------------------------------------------------------
# Etapa 3: extract
# --------------------------------------------------------------------------


def detectar_idioma(texto: str) -> tuple[str, str | None]:
    """Devuelve (idioma, variante). La variante hoy solo distingue valenciano."""
    palabras = [sin_acentos(p) for p in re.findall(r"[^\W\d_]+", texto.lower())]
    if len(palabras) < 30:
        return "desconocido", None

    puntajes = {idi: sum(p in pals for p in palabras)
                for idi, pals in DISCRIMINANTES.items()}
    orden = sorted(puntajes.items(), key=lambda x: -x[1])
    # Sin un margen claro preferimos no afirmar: un examen de latin o de griego
    # no es ninguno de estos idiomas, y etiquetarlo mal es peor que no saber.
    if orden[0][1] < MIN_ACIERTOS_IDIOMA or orden[0][1] < MARGEN_IDIOMA * orden[1][1]:
        return "desconocido", None
    idioma = orden[0][0]

    variante = None
    if idioma == "ca":
        va = sum(p in VARIANTE_VALENCIANA for p in palabras)
        ce = sum(p in VARIANTE_CENTRAL for p in palabras)
        if va > ce:
            variante = "valencia"
    return idioma, variante


def etapa_extract(registros: list[dict], force: bool) -> None:
    import fitz  # PyMuPDF; se importa aca para que las otras etapas no lo exijan

    total = sum(len(r["archivos"]) for r in registros)
    log(f"[extract] texto de {total} PDFs")
    hechos = 0

    for reg in registros:
        for tipo, info in reg["archivos"].items():
            pdf = ROOT / info["pdf"]
            txt = pdf.with_suffix(".txt")
            try:
                if txt.exists() and not force:
                    texto = txt.read_text(encoding="utf-8")
                else:
                    with fitz.open(pdf) as doc:
                        info["paginas"] = len(doc)
                        texto = "\n\n".join(
                            f"--- pagina {i + 1} ---\n{p.get_text()}"
                            for i, p in enumerate(doc)
                        )
                    txt.write_text(texto, encoding="utf-8")
                if "paginas" not in info:
                    with fitz.open(pdf) as doc:
                        info["paginas"] = len(doc)
            except Exception as e:
                ERRORES.add("extract", f"{reg['dir']}/{tipo}", str(e))
                continue

            info["txt"] = str(txt.relative_to(ROOT))
            info["chars_texto"] = len(texto)
            info["idioma"], variante = detectar_idioma(texto)
            if variante:
                info["variante"] = variante
            if len(texto.strip()) < MIN_CHARS_TEXTO:
                info["probable_escaneo"] = True
                ERRORES.add(
                    "extract",
                    f"{reg['dir']}/{tipo}",
                    f"solo {len(texto.strip())} caracteres: probable PDF escaneado",
                )
            hechos += 1
            if hechos % 50 == 0:
                log(f"  {hechos}/{total}")
    log(f"  {hechos}/{total} textos extraidos")


# --------------------------------------------------------------------------
# Etapa 4: index
# --------------------------------------------------------------------------


def idiomas_de(reg: dict) -> list[str]:
    if not reg["archivos"]:
        return ["pendiente"]
    vistos = {i.get("idioma") for i in reg["archivos"].values() if i.get("idioma")}
    return sorted(vistos - {"desconocido"}) or ["desconocido"]


def etapa_index(registros: list[dict], catalogo: dict) -> None:
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for reg in registros:
        reg["idiomas"] = idiomas_de(reg)
        reg["indexado"] = ahora
        meta = CORPUS / reg["dir"] / "meta.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps(reg, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    # Un indice por comunidad, para que bajar otra no pise el anterior.
    por_comunidad: dict[str, list[dict]] = {}
    for reg in registros:
        por_comunidad.setdefault(reg["comunidad_slug"], []).append(reg)

    for comunidad, regs in sorted(por_comunidad.items()):
        destino = INDEX / comunidad
        destino.mkdir(parents=True, exist_ok=True)
        escribir_indice(destino, comunidad, regs, ahora,
                        catalogo["siglas"].get(comunidad, "PAU"))
        log(f"[index] {comunidad}: {len(regs)} examenes -> {destino}")


def escribir_indice(destino: Path, comunidad: str, registros: list[dict],
                    ahora: str, siglas: str) -> None:
    with (destino / "manifest.jsonl").open("w", encoding="utf-8") as f:
        for reg in registros:
            f.write(json.dumps(reg, ensure_ascii=False) + "\n")

    resumen: dict[str, dict] = {}
    for reg in registros:
        r = resumen.setdefault(
            reg["materia_slug"],
            {"materia": reg["materia"], "examenes": 0, "con_solucion": 0,
             "pdfs_publicados": 0, "pdfs_descargados": 0,
             "anio_min": reg["anio"], "anio_max": reg["anio"], "idiomas": {}},
        )
        r["examenes"] += 1
        # "con_solucion" = la web publica solucion, la hayamos bajado o no.
        if "solucion" in reg["pdfs"]:
            r["con_solucion"] += 1
        r["pdfs_publicados"] += len(reg["pdfs"])
        r["pdfs_descargados"] += len(reg["archivos"])
        r["anio_min"] = min(r["anio_min"], reg["anio"])
        r["anio_max"] = max(r["anio_max"], reg["anio"])
        for idi in reg["idiomas"]:
            r["idiomas"][idi] = r["idiomas"].get(idi, 0) + 1

    nombre_com = registros[0]["comunidad"] if registros else comunidad
    (destino / "manifest.json").write_text(
        json.dumps({
            "generado": ahora,
            "comunidad_slug": comunidad,
            "comunidad": nombre_com,
            "siglas": siglas,
            "fuente": f"{BASE}/examenes/{comunidad}/",
            "total_examenes": len(registros),
            "total_pdfs": sum(len(r["archivos"]) for r in registros),
            "por_materia": resumen,
            "examenes": registros,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    rel = "../.."  # index/<comunidad>/INDICE.md -> raiz del repo
    lineas = [
        f"# Corpus {siglas} — {nombre_com}",
        "",
        f"Generado: {ahora}  ",
        f"Fuente: <{BASE}/examenes/{comunidad}/>",
        "",
        "## Resumen",
        "",
        "| Materia | Examenes | Con solucion en la web | PDFs descargados "
        "| Años | Idiomas |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for _, r in sorted(resumen.items()):
        idi = ", ".join(f"{k}:{v}" for k, v in sorted(r["idiomas"].items()))
        pct = 100 * r["pdfs_descargados"] / max(r["pdfs_publicados"], 1)
        lineas.append(
            f"| {r['materia']} | {r['examenes']} | {r['con_solucion']} "
            f"| {r['pdfs_descargados']}/{r['pdfs_publicados']} ({pct:.0f}%) "
            f"| {r['anio_min']}–{r['anio_max']} | {idi} |"
        )

    for slug, r in sorted(resumen.items()):
        lineas += ["", f"## {r['materia']}", "",
                   "| Año | Convocatoria | Fase | Examen | Solucion | Temas |",
                   "| --- | --- | --- | --- | --- | --- |"]
        for reg in registros:
            if reg["materia_slug"] != slug:
                continue

            def celda(tipo: str, reg: dict = reg) -> str:
                info = reg["archivos"].get(tipo)
                if not info:
                    # Distinguimos "la web no lo publica" de "aun no lo bajamos".
                    return "pendiente" if tipo in reg["pdfs"] else "no publicada"
                enlaces = [f"[pdf]({rel}/{info['pdf']})"]
                if info.get("txt"):
                    enlaces.append(f"[txt]({rel}/{info['txt']})")
                return " ".join(enlaces)

            temas = ", ".join(t["nombre"] for t in reg["temas"][:6]) or "—"
            lineas.append(
                f"| {reg['anio']} | {reg['convocatoria']} "
                f"| {'/'.join(reg['fase']) or '—'} "
                f"| {celda('examen')} | {celda('solucion')} | {temas} |"
            )

    (destino / "INDICE.md").write_text("\n".join(lineas) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Seleccion, configuracion y dry-run
# --------------------------------------------------------------------------


def leer_config() -> dict:
    if not CONFIG.exists():
        return {}
    with CONFIG.open("rb") as f:
        return tomllib.load(f)


def resolver(nombre: str, args: argparse.Namespace, config: dict):
    """Precedencia: argumento de linea de comandos > config.toml > default."""
    valor = getattr(args, nombre, None)
    if valor not in (None, [], ()):
        return valor
    if nombre in config:
        return config[nombre]
    return DEFAULTS[nombre]


def resolver_seleccion(catalogo: dict, comunidades: list[str],
                       materias: list[str], todas: bool) -> list[tuple[str, str]]:
    """Expande la seleccion a pares (comunidad, materia) que existen de verdad."""
    desconocidas = [c for c in comunidades if c not in catalogo["comunidades"]]
    if desconocidas:
        sys.exit(f"Comunidad desconocida: {', '.join(desconocidas)}\n"
                 f"Prueba con --listar-comunidades")

    seleccion: list[tuple[str, str]] = []
    for comunidad in comunidades:
        disponibles = catalogo["pares"].get(comunidad, [])
        elegidas = disponibles if todas else materias
        faltan = [m for m in elegidas if m not in disponibles]
        if faltan:
            sys.exit(
                f"En {comunidad} no hay examenes de: {', '.join(faltan)}\n"
                f"Prueba con --comunidades {comunidad} --listar-materias"
            )
        seleccion += [(comunidad, m) for m in elegidas]
    return seleccion


def dry_run(fetcher: Fetcher, catalogo: dict, seleccion: list[tuple[str, str]],
            desde: int, hasta: int) -> int:
    """Estima el trabajo sin bajar ningun PDF ni gastar cuota."""
    log(f"[dry-run] consultando {len(seleccion)} listados "
        f"(no se descarga ningun PDF)\n")
    print(f"{'Comunidad':<14} {'Materia':<26} {'Examenes':>9} {'PDFs aprox':>11}")
    print("-" * 64)

    total_ex = total_pdf = 0
    for comunidad, materia in seleccion:
        try:
            entradas = listar_examenes(fetcher, comunidad, materia)
        except Exception as e:
            ERRORES.add("dry-run", f"{comunidad}/{materia}", str(e))
            continue
        # El filtro de años se aplica sobre el año del slug, sin pedir fichas.
        if desde > 0 or hasta < 9999:
            entradas = [e for e in entradas
                        if desde <= orden_slug(e[0])[0] <= hasta]
        n = len(entradas)
        total_ex += n
        total_pdf += n * 2  # examen + solucion; ~5% no publica solucion
        print(f"{comunidad:<14} {materia:<26} {n:>9} {n * 2:>11}")

    ya = len(list(CORPUS.rglob("*.pdf")))
    dias = max(1, round(total_pdf / CUOTA_DIARIA))
    print("-" * 64)
    print(f"{'TOTAL':<41} {total_ex:>9} {total_pdf:>11}")
    print(f"\nYa hay {ya} PDFs en corpus/, asi que solo se pediria lo que falte.")
    print(f"A ~{CUOTA_DIARIA} PDFs/dia de cuota del sitio: ~{dias} "
          f"{'dia' if dias == 1 else 'dias'} de corridas.")
    return 0


AYUDA_SIN_ARGUMENTOS = """\
No hay nada seleccionado, asi que no descargo nada.

Bajar el sitio entero son decenas de miles de PDFs y el sitio limita las
descargas por dia, asi que la seleccion tiene que ser explicita.

Empieza por aca:

  python3 scrape_pau.py --listar-comunidades
  python3 scrape_pau.py --comunidades catalunya --listar-materias
  python3 scrape_pau.py --comunidades catalunya --materias biologia --dry-run

Cuando sepas que quieres, copia config.example.toml a config.toml y deja ahi
tu seleccion: despues alcanza con ejecutar `python3 scrape_pau.py`.
"""


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def cargar_manifests(comunidades: list[str]) -> list[dict]:
    registros: list[dict] = []
    for comunidad in comunidades or [d.name for d in INDEX.glob("*") if d.is_dir()]:
        path = INDEX / comunidad / "manifest.jsonl"
        if not path.exists():
            continue
        registros += [json.loads(l)
                      for l in path.read_text(encoding="utf-8").splitlines() if l]
    if not registros:
        sys.exit("No hay manifest previo. Corre la etapa 'crawl' primero.")
    return registros


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--comunidades", nargs="+", metavar="SLUG",
                   help="comunidades a bajar (ver --listar-comunidades)")
    p.add_argument("--materias", nargs="+", metavar="SLUG",
                   help="materias a bajar (ver --listar-materias)")
    p.add_argument("--todas", action="store_true",
                   help="todas las materias de las comunidades elegidas")
    p.add_argument("--desde-anio", type=int)
    p.add_argument("--hasta-anio", type=int)
    p.add_argument("--listar-comunidades", action="store_true")
    p.add_argument("--listar-materias", action="store_true")
    p.add_argument("--dry-run", action="store_true",
                   help="estima el trabajo sin descargar nada")
    p.add_argument("--solo-etapa", choices=["crawl", "download", "extract", "index"],
                   help="corre una sola etapa (usa el manifest existente)")
    p.add_argument("--limit", type=int, help="max examenes por materia (para probar)")
    p.add_argument("--jobs", type=int, help="descargas concurrentes")
    p.add_argument("--pausa", type=float, help="segundos entre requests")
    p.add_argument("--force", action="store_true",
                   help="reprocesa aunque los archivos ya existan")
    p.add_argument("--refrescar-catalogo", action="store_true",
                   help="vuelve a descubrir comunidades y materias")
    args = p.parse_args()

    config = leer_config()
    comunidades = resolver("comunidades", args, config)
    materias = resolver("materias", args, config)
    desde = resolver("desde_anio", args, config)
    hasta = resolver("hasta_anio", args, config)
    fetcher = Fetcher(pausa=resolver("pausa", args, config))

    if args.listar_comunidades:
        listar_comunidades(cargar_catalogo(fetcher, args.refrescar_catalogo))
        return 0
    if args.listar_materias:
        listar_materias(fetcher, cargar_catalogo(fetcher, args.refrescar_catalogo),
                        comunidades)
        return 0

    if not comunidades or not (materias or args.todas):
        if args.todas and not comunidades:
            sys.exit("--todas necesita --comunidades: bajar todo el sitio son "
                     "~76.000 PDFs.")
        print(AYUDA_SIN_ARGUMENTOS)
        return 1

    catalogo = cargar_catalogo(fetcher, args.refrescar_catalogo)
    seleccion = resolver_seleccion(catalogo, comunidades, materias, args.todas)

    if args.dry_run:
        return dry_run(fetcher, catalogo, seleccion, desde, hasta)

    if args.todas:
        # --todas puede tomar la comunidad de config.toml y convertirse en
        # semanas de descargas sin que se note. Al menos que se vea venir.
        est = len(seleccion) * 52 * 2
        log(f"--todas: {len(seleccion)} materias, ~{est} PDFs, ~{est // CUOTA_DIARIA}"
            f" dias de cuota. Ctrl-C para cancelar, o usa --dry-run primero.\n")

    # El indice es la capa de persistencia: sin el, lo que calculan las otras
    # etapas se queda en memoria. Por eso corre siempre al final.
    etapas = [args.solo_etapa] if args.solo_etapa else \
        ["crawl", "download", "extract"]
    if "index" not in etapas:
        etapas.append("index")
    registros: list[dict] = []
    if etapas[0] != "crawl":
        registros = cargar_manifests(comunidades)

    t0 = time.monotonic()
    if "crawl" in etapas:
        registros = etapa_crawl(fetcher, catalogo, seleccion, args.limit,
                                desde, hasta, args.force)
        asignar_rutas(registros)
        if not registros:
            ERRORES.guardar(INDEX / "errores.json")
            sys.exit("El crawl no devolvio ningun examen. Ver index/errores.json")
    cuota_agotada = False
    if "download" in etapas:
        cuota_agotada = etapa_download(fetcher, registros,
                                       resolver("jobs", args, config), args.force)
    if "extract" in etapas:
        etapa_extract(registros, args.force)
    if "index" in etapas:
        etapa_index(registros, catalogo)

    ERRORES.guardar(INDEX / "errores.json")
    dur = time.monotonic() - t0
    pdfs = sum(len(r["archivos"]) for r in registros)
    esperados = sum(len(r["pdfs"]) for r in registros)
    log(f"\nListo en {dur:.0f}s: {len(registros)} examenes, "
        f"{pdfs}/{esperados} PDFs, {len(ERRORES.items)} errores")

    if cuota_agotada:
        log("\nEl sitio corto la descarga: cuota diaria agotada, se renueva a "
            "medianoche.\nRelanza el script mañana y seguira donde quedo "
            "(no vuelve a bajar lo que ya esta).")
        return 2
    if ERRORES.items:
        log(f"Revisa {INDEX / 'errores.json'} y relanza el script para reintentar")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
