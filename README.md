# Corpus PAU Catalunya

Exámenes y soluciones de las PAU de Catalunya descargados de
[examenesdepau.com](https://www.examenesdepau.com/examenes/catalunya/), para las
seis materias que pide el acceso a kinesiología.

## Uso

```sh
python3 scrape_pau.py                      # corrida completa (idempotente)
python3 scrape_pau.py --limit 2            # prueba corta
python3 scrape_pau.py --materias biologia fisica
python3 scrape_pau.py --desde-anio 2015
python3 scrape_pau.py --solo-etapa index   # regenera el índice sin bajar nada
```

Relanzar el script no re-descarga nada: cada etapa salta lo que ya está en disco
y solo rehace los huecos. Para forzar, `--force`.

## Cuota diaria

El sitio limita cuántos PDFs se pueden bajar por día y por IP; al agotarla
devuelve una página *"Cuota diaria superada"* en vez del archivo. El límite ronda
los **300 PDFs** y se renueva a medianoche.

El script lo detecta y corta la descarga de inmediato en lugar de insistir contra
el servidor: indexa lo que haya bajado, deja el resto anotado como `pendiente` en
`index/errores.json` y termina con código de salida `2`. Relanzarlo al día
siguiente retoma exactamente donde quedó.

Dependencias: `requests`, `beautifulsoup4`, `pymupdf`. El script lleva metadatos
PEP 723, así que `uv run scrape_pau.py` las resuelve solo.

## Estructura

```
corpus/<materia>/<año>-<convocatoria>/
    examen.pdf     examen.txt
    solucion.pdf   solucion.txt
    meta.json
index/
    manifest.jsonl   una línea JSON por examen — para indexar/RAG
    manifest.json    lo mismo, agregado, con resumen por materia
    INDICE.md        tabla legible con enlaces a cada archivo
    errores.json     qué falló y por qué
.cache/html/         HTML crawleado, para re-parsear sin volver a pedir
```

## Metadatos

Cada examen, en `meta.json` y en `manifest.jsonl`:

| Campo | Qué es |
| --- | --- |
| `id`, `url` | identificador y ficha de origen |
| `materia_slug`, `materia` | slug de la web y nombre oficial |
| `anio`, `convocatoria` | año y `ordinaria` / `extraordinaria` |
| `fase` | `Acceso` y/o `Admisión` |
| `temas[]` | etiquetas temáticas que la web asocia al examen |
| `archivos.{examen,solucion}` | `pdf`, `txt`, `bytes`, `sha256`, `paginas`, `chars_texto`, `idioma` |
| `idiomas` | idiomas detectados (`ca` / `es`) |

Los exámenes de Catalunya están en catalán salvo los de lengua castellana; el
campo `idioma` lo marca por archivo, detectado por frecuencia de palabras
funcionales exclusivas de cada idioma.

## Ejemplos de consulta

```sh
# Todos los exámenes de biología con sus temas
jq -r 'select(.materia_slug=="biologia") | "\(.anio) \(.convocatoria): \([.temas[].nombre] | join(", "))"' index/manifest.jsonl

# Rutas de todas las soluciones desde 2018
jq -r 'select(.anio>=2018) | .archivos.solucion.txt // empty' index/manifest.jsonl

# Buscar un concepto en todo el corpus
grep -ril "fotosintesi" corpus/*/*/examen.txt
```
