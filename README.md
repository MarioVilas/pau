# Corpus PAU

Crea un corpus indexable de exámenes de selectividad y sus soluciones,
descargados de [examenesdepau.com](https://www.examenesdepau.com/).

Sirve para cualquier comunidad autónoma y cualquier materia: el script descubre
solo qué hay disponible. Deja los PDFs organizados, el texto extraído en `.txt`
y un índice en JSON y en Markdown.

## Empezar

```sh
# 1. Ver qué hay
python3 scrape_pau.py --listar-comunidades
python3 scrape_pau.py --comunidades catalunya --listar-materias

# 2. Estimar el trabajo sin descargar nada
python3 scrape_pau.py --comunidades catalunya --materias biologia fisica --dry-run

# 3. Descargar
python3 scrape_pau.py --comunidades catalunya --materias biologia fisica
```

Los slugs no siempre se parecen al nombre oficial —en Catalunya `filosofia` es
*Historia de la Filosofía* y `lengua-y-literatura` es *Lengua Castellana y
Literatura*—, por eso conviene empezar por `--listar-materias`.

Cuando tengas clara tu selección, copiala a un archivo de configuración y
olvidate de los argumentos:

```sh
cp config.example.toml config.toml   # editalo a tu gusto
python3 scrape_pau.py
```

`config.toml` está en `.gitignore`: tu selección es tuya. Precedencia:
argumentos de línea de comandos > `config.toml` > valores por defecto.

Sin selección —ni argumentos ni config— el script no descarga nada y te explica
por dónde empezar. Es deliberado: el sitio entero son ~76.000 PDFs.

Dependencias: `requests`, `beautifulsoup4`, `pymupdf`, y Python 3.11+. El script
lleva metadatos PEP 723, así que `uv run scrape_pau.py` las resuelve solo.

## Cuota diaria

El sitio limita cuántos PDFs se pueden bajar por día y por IP; al agotarla
devuelve una página *"Cuota diaria superada"* en vez del archivo. El límite ronda
los **300 PDFs** y se renueva a medianoche.

El script lo detecta y corta la descarga de inmediato en lugar de insistir contra
el servidor: indexa lo que haya bajado, deja el resto anotado como `pendiente` en
`index/errores.json` y termina con código de salida `2`. Relanzarlo al día
siguiente retoma exactamente donde quedó.

Es un límite puesto para que el servicio pueda seguir siendo gratuito. Respetalo:
usá `--dry-run` para saber cuántos días te va a llevar, y bajá solo lo que vayas
a estudiar. Si necesitás más volumen, el sitio ofrece contacto para centros
educativos e instituciones.

Relanzar el script nunca re-descarga lo que ya está en disco: cada etapa salta lo
hecho y solo rehace los huecos. Para forzar, `--force`.

## Estructura

```
corpus/<comunidad>/<materia>/<año>-<convocatoria>/
    examen.pdf     examen.txt
    solucion.pdf   solucion.txt
    meta.json
index/<comunidad>/
    manifest.jsonl   una línea JSON por examen — para indexar/RAG
    manifest.json    lo mismo, agregado, con resumen por materia
    INDICE.md        tabla legible con enlaces a cada archivo
index/errores.json   qué falló y por qué, de la última corrida
.cache/
    catalogo.json    comunidades y materias descubiertas
    html/            fichas crawleadas, para re-parsear sin volver a pedir
```

Cada comunidad tiene su propio índice, así que bajar una nueva no pisa lo
anterior.

## Etapas

`crawl → download → extract → index`, idempotentes. Con `--solo-etapa` se corre
una sola; el índice siempre se escribe al final, porque es donde se persiste
todo lo que calculan las demás.

```sh
python3 scrape_pau.py --solo-etapa index    # regenera el índice sin pedir nada
python3 scrape_pau.py --limit 2             # prueba corta: 2 exámenes por materia
```

## Metadatos

Cada examen, en `meta.json` y en `manifest.jsonl`:

| Campo | Qué es |
| --- | --- |
| `id`, `url` | identificador y ficha de origen |
| `comunidad_slug`, `comunidad` | slug y nombre oficial |
| `materia_slug`, `materia` | slug y nombre oficial |
| `anio`, `convocatoria` | año y `ordinaria` / `extraordinaria` |
| `fase` | `Acceso` y/o `Admisión` |
| `temas[]` | etiquetas temáticas que la web asocia al examen |
| `archivos.{examen,solucion}` | `pdf`, `txt`, `bytes`, `sha256`, `paginas`, `chars_texto`, `idioma` |
| `idiomas` | idiomas detectados en el examen |

No todos los exámenes tienen solución publicada. El índice distingue
`no publicada` (la web no la tiene) de `pendiente` (todavía no se descargó).

### Idioma

Se detecta por frecuencia de palabras funcionales, y distingue `ca`, `es`, `gl`,
`eu`, `it`, `en`, `fr`, `de` y `pt`. Cuando el ganador no dobla al segundo, el
resultado es `desconocido` en vez de una etiqueta equivocada — pasa con exámenes
de latín o griego, y con soluciones de física que son casi solo fórmulas.

El valenciano no es un idioma aparte sino una variante del catalán, así que se
detecta como `ca` con un campo `variante: "valencia"` cuando predominan las
formas valencianas (*hui*, *meua*, *eixe*).

### Límites conocidos

Algunas soluciones antiguas son escaneos de correcciones manuscritas. El texto
extraído es entonces ruido de OCR: el script marca `probable_escaneo` cuando hay
menos de 100 caracteres, pero un escaneo que produce OCR ilegible y abundante no
se detecta. Los PDFs siguen siendo válidos; solo su `.txt` no sirve para buscar.

## Ejemplos de consulta

```sh
# Exámenes de biología con sus temas
jq -r 'select(.materia_slug=="biologia") | "\(.anio) \(.convocatoria): \([.temas[].nombre] | join(", "))"' index/catalunya/manifest.jsonl

# Rutas de todas las soluciones desde 2018
jq -r 'select(.anio>=2018) | .archivos.solucion.txt // empty' index/catalunya/manifest.jsonl

# Buscar un concepto en todo el corpus
grep -ril "fotosintesi" corpus/*/*/*/examen.txt
```

## Aviso

Los exámenes son material publicado por las administraciones educativas y
recopilado por examenesdepau.com. Este script solo automatiza la descarga: no
redistribuye nada. El corpus descargado está en `.gitignore` a propósito.
