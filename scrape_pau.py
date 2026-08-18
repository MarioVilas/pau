#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests", "beautifulsoup4", "pymupdf"]
# ///
"""Descarga el corpus de examenes PAU de Catalunya desde examenesdepau.com.

Cuatro etapas idempotentes: crawl -> download -> extract -> index.
Relanzar el script solo hace el trabajo que falta.

Uso:
    python3 scrape_pau.py                       # corrida completa
    python3 scrape_pau.py --limit 2             # prueba corta
    python3 scrape_pau.py --materias biologia fisica
    python3 scrape_pau.py --solo-etapa index

Para reintentar lo que fallo, relanza el script sin mas: cada etapa salta lo
que ya esta en disco y solo rehace los huecos.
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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.examenesdepau.com"
COMUNIDAD = "catalunya"

# Slug en la web -> nombre oficial segun el <title> de cada listado.
# Verificado contra los requerimientos de PAU para kinesiologia.
MATERIAS = {
    "lengua-y-literatura": "Lengua Castellana y Literatura",
    "italiano": "Italiano",
    "filosofia": "Historia de la Filosofia",
    "matematicas-aplicadas": "Matematicas Aplicadas a las Ciencias Sociales",
    "biologia": "Biologia",
    "fisica": "Fisica",
}

# La web devuelve 403 sin un User-Agent de navegador.
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

ROOT = Path(__file__).resolve().parent
CORPUS = ROOT / "corpus"
INDEX = ROOT / "index"
CACHE = ROOT / ".cache" / "html"

PAUSA = 0.5  # segundos entre requests, por cortesia
TIMEOUT = 60
REINTENTOS = 5
RETRYABLES = {403, 408, 429}
# El sitio limita las descargas por dia y las corta con un 403 que en realidad
# sirve esta pagina. No es un error transitorio: hay que volver mañana.
MARCA_CUOTA = b"Cuota diaria superada"
MIN_CHARS_TEXTO = 100  # por debajo de esto sospechamos un PDF escaneado

# Stopwords discriminantes para catalan vs castellano. Las palabras que
# aparecen en ambos idiomas (de, la, en, no, ...) no sirven y quedan fuera.
STOP_CA = {
    "amb", "aquest", "aquesta", "aixo", "aixi", "cal", "des", "dels", "els",
    "esta", "fer", "hi", "les", "molt", "pero", "poden", "que", "seva", "seu",
    "son", "tambe", "tots", "una", "seguent", "segons", "quina", "quines",
    "quin", "quins", "han", "seguents", "cada", "sobre", "entre", "dues",
}
STOP_ES = {
    "con", "este", "esta", "esto", "asi", "desde", "los", "las", "esta",
    "hacer", "muy", "pero", "pueden", "que", "sus", "son", "tambien",
    "todos", "una", "siguiente", "segun", "cual", "cuales", "han",
    "siguientes", "cada", "sobre", "entre", "dos", "del",
}
SOLO_CA = STOP_CA - STOP_ES
SOLO_ES = STOP_ES - STOP_CA

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class CuotaAgotada(RuntimeError):
    """El sitio agoto la cuota diaria de descargas. Reintentar no sirve."""


class Fetcher:
    """Cliente HTTP con reintentos, backoff y pausa entre requests."""

    def __init__(self, pausa: float = PAUSA):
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


def listar_examenes(fetcher: Fetcher, materia: str) -> list[tuple[str, str]]:
    """Devuelve [(slug, id)] de una materia, recorriendo toda la paginacion."""
    vistos: dict[str, str] = {}
    pagina = 1
    while True:
        url = f"{BASE}/examenes/{COMUNIDAD}/{materia}/"
        if pagina > 1:
            url += f"?page={pagina}"
        html = fetcher.get(url).text
        soup = BeautifulSoup(html, "html.parser")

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


def parsear_ficha(html: str, materia: str, examen_id: str, url: str) -> dict:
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
        "comunidad": props.get("Comunidad Autonoma") or props.get("Comunidad Autónoma", "Cataluña"),
        "materia_slug": materia,
        "materia": MATERIAS.get(materia, props.get("Asignatura", materia)),
        "asignatura_web": props.get("Asignatura"),
        "anio": anio,
        "convocatoria": convocatoria,
        "fase": fase,
        "temas": temas,
        "pdfs": pdfs,
        "archivos": {},
    }


def etapa_crawl(fetcher: Fetcher, materias: list[str], limit: int | None,
                desde: int, hasta: int, force: bool) -> list[dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    registros: list[dict] = []

    for materia in materias:
        log(f"[crawl] {materia}")
        try:
            entradas = listar_examenes(fetcher, materia)
        except Exception as e:
            ERRORES.add("crawl", f"listado/{materia}", str(e))
            continue
        log(f"  {len(entradas)} examenes en el listado")

        recogidos = 0
        # Del mas nuevo al mas viejo, para que --limit deje lo mas util.
        for slug, examen_id in sorted(entradas, key=lambda x: orden_slug(x[0]),
                                      reverse=True):
            if limit is not None and recogidos >= limit:
                break
            url = f"{BASE}/examen/{slug}/{examen_id}/"
            cache_file = CACHE / f"{examen_id}.html"
            try:
                if cache_file.exists() and not force:
                    html = cache_file.read_text(encoding="utf-8")
                else:
                    html = fetcher.get(url).text
                    cache_file.write_text(html, encoding="utf-8")
                reg = parsear_ficha(html, materia, examen_id, url)
            except Exception as e:
                ERRORES.add("crawl", url, str(e))
                continue

            if not (desde <= reg["anio"] <= hasta):
                continue
            registros.append(reg)
            recogidos += 1

    registros.sort(key=lambda r: (r["materia_slug"], -r["anio"], r["convocatoria"]))
    return registros


# --------------------------------------------------------------------------
# Rutas de salida
# --------------------------------------------------------------------------


def asignar_rutas(registros: list[dict]) -> None:
    """Calcula el directorio de cada examen, desambiguando colisiones.

    Para estas materias hay un unico examen por (anio, convocatoria), pero si
    la web agregara un segundo lo distinguimos con el id en vez de pisarlo.
    """
    usados: dict[str, str] = {}
    for reg in registros:
        base = f"{reg['anio']}-{reg['convocatoria']}"
        nombre = base
        clave = f"{reg['materia_slug']}/{nombre}"
        if usados.get(clave, reg["id"]) != reg["id"]:
            nombre = f"{base}-{reg['id']}"
            clave = f"{reg['materia_slug']}/{nombre}"
        usados[clave] = reg["id"]
        reg["dir"] = f"{reg['materia_slug']}/{nombre}"


# --------------------------------------------------------------------------
# Etapa 2: download
# --------------------------------------------------------------------------


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def descargar_pdf(fetcher: Fetcher, url: str, destino: Path, force: bool) -> bool:
    """Devuelve True si el archivo quedo en disco y es un PDF valido."""
    if destino.exists() and destino.stat().st_size > 0 and not force:
        with destino.open("rb") as f:
            if f.read(5) == b"%PDF-":
                return True  # ya estaba, intacto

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
    return True


def etapa_download(fetcher: Fetcher, registros: list[dict], jobs: int,
                   force: bool) -> bool:
    """Baja los PDFs. Devuelve True si quedo trabajo por la cuota diaria."""
    tareas = []
    for reg in registros:
        for tipo, url in reg["pdfs"].items():
            tareas.append((reg, tipo, url))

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


def detectar_idioma(texto: str) -> str:
    palabras = re.findall(r"[a-zàáèéíòóúüïçñ]+", texto.lower())
    if len(palabras) < 30:
        return "desconocido"
    ca = sum(1 for p in palabras if p in SOLO_CA)
    es = sum(1 for p in palabras if p in SOLO_ES)
    if ca == es:
        return "desconocido"
    return "ca" if ca > es else "es"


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
            info["idioma"] = detectar_idioma(texto)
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


def etapa_index(registros: list[dict]) -> None:
    INDEX.mkdir(parents=True, exist_ok=True)
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for reg in registros:
        reg["idiomas"] = idiomas_de(reg)
        reg["descargado"] = ahora
        meta = CORPUS / reg["dir"] / "meta.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(
            json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    with (INDEX / "manifest.jsonl").open("w", encoding="utf-8") as f:
        for reg in registros:
            f.write(json.dumps(reg, ensure_ascii=False) + "\n")

    resumen = {}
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

    (INDEX / "manifest.json").write_text(
        json.dumps(
            {
                "generado": ahora,
                "fuente": f"{BASE}/examenes/{COMUNIDAD}/",
                "total_examenes": len(registros),
                "total_pdfs": sum(len(r["archivos"]) for r in registros),
                "por_materia": resumen,
                "examenes": registros,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    lineas = [
        "# Corpus PAU Catalunya",
        "",
        f"Generado: {ahora}  ",
        f"Fuente: <{BASE}/examenes/{COMUNIDAD}/>",
        "",
        "## Resumen",
        "",
        "| Materia | Examenes | Con solucion en la web | PDFs descargados | Años | Idiomas |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for slug, r in sorted(resumen.items()):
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
            def celda(tipo: str) -> str:
                info = reg["archivos"].get(tipo)
                if not info:
                    # Distinguimos "la web no lo publica" de "aun no lo bajamos".
                    return "pendiente" if tipo in reg["pdfs"] else "no publicada"
                enlaces = [f"[pdf](../{info['pdf']})"]
                if info.get("txt"):
                    enlaces.append(f"[txt](../{info['txt']})")
                return " ".join(enlaces)

            temas = ", ".join(t["nombre"] for t in reg["temas"][:6]) or "—"
            lineas.append(
                f"| {reg['anio']} | {reg['convocatoria']} "
                f"| {'/'.join(reg['fase']) or '—'} "
                f"| {celda('examen')} | {celda('solucion')} | {temas} |"
            )

    (INDEX / "INDICE.md").write_text("\n".join(lineas) + "\n", encoding="utf-8")
    log(f"[index] {len(registros)} examenes -> {INDEX}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def cargar_manifest() -> list[dict]:
    path = INDEX / "manifest.jsonl"
    if not path.exists():
        sys.exit(f"No existe {path}. Corre la etapa 'crawl' primero.")
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--materias", nargs="+", choices=sorted(MATERIAS),
                   default=sorted(MATERIAS), help="materias a bajar")
    p.add_argument("--desde-anio", type=int, default=0)
    p.add_argument("--hasta-anio", type=int, default=9999)
    p.add_argument("--solo-etapa", choices=["crawl", "download", "extract", "index"],
                   help="corre una sola etapa (usa el manifest existente)")
    p.add_argument("--limit", type=int, help="max examenes por materia (para probar)")
    p.add_argument("--jobs", type=int, default=3, help="descargas concurrentes")
    p.add_argument("--pausa", type=float, default=PAUSA, help="segundos entre requests")
    p.add_argument("--force", action="store_true",
                   help="reprocesa aunque los archivos ya existan")
    args = p.parse_args()

    fetcher = Fetcher(pausa=args.pausa)
    etapas = [args.solo_etapa] if args.solo_etapa else \
        ["crawl", "download", "extract", "index"]

    registros: list[dict] = []
    if etapas[0] != "crawl":
        registros = cargar_manifest()

    t0 = time.monotonic()
    if "crawl" in etapas:
        registros = etapa_crawl(fetcher, args.materias, args.limit,
                                args.desde_anio, args.hasta_anio, args.force)
        asignar_rutas(registros)
        if not registros:
            ERRORES.guardar(INDEX / "errores.json")
            sys.exit("El crawl no devolvio ningun examen. Ver index/errores.json")
    cuota_agotada = False
    if "download" in etapas:
        cuota_agotada = etapa_download(fetcher, registros, args.jobs, args.force)
    if "extract" in etapas:
        etapa_extract(registros, args.force)
    if "index" in etapas:
        etapa_index(registros)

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
