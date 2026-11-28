# TP1 eval: reproducción

Herramientas de experimentación de TP202620068. Siguen el brief `EXPERIMENTACION_Adenda_y_Brief.md`, que prevalece sobre los anexos.

Reglas:
- Toda cifra reportada sale de un archivo de `results/<run_id>/` generado por un script de `scripts/`.
- Nada de `app/src/main/` se modifica desde aquí.
- `config.json` registra el HEAD y `sut_tree_app_src_main` (`git rev-parse HEAD:app/src/main`). Ese hash no cambia con commits que solo tocan `eval/` o `androidTest/`, así que demuestra que el sistema bajo prueba es el mismo.

Commit base del sistema bajo prueba: `a8aa42a1c2f5cdf5fe8a1646c38a9ae25c95213a` (árbol `app/src/main` = `a65d2557edc145adb9c937f4528639b8c9edb728`).

## Estructura
| Ruta | Contenido |
|---|---|
| `configs/artifacts.json` | Artefactos fijados: repositorio, revisión, archivo, bytes, SHA-256, licencia |
| `configs/smk_slm.json` | Parámetros de la prueba de humo de SLM (prompt de la app; evidencia **SINTÉTICA**) |
| `configs/devices/D8-01.json` | Ficha del dispositivo |
| `configs/sessions/` | Ficha manual de cada sesión (ajustes no legibles por adb, temperatura ambiente); ver su `README.md` |
| `corpus/manifest.csv` | `unit_id,ruta,formato,sha256` (sin copiar documentos) |
| `corpus/p100_manifest.csv` | Manifiesto del corpus P100 (D0001–D0100) sin `nombre_original`; lo escribe `scripts/p100_manifest.py` desde `../Corpus/manifest.csv` (local) |
| `corpus/p100_manifest.sha256` | SHA-256 de la copia versionada y del manifiesto local |
| `queries/` | Solo exportado desde el libro de Corpus (ver `queries/README.md`) |
| `scripts/` | Scripts versionados (biblioteca estándar de Python; `pypdf` solo para `check_no_corpus_text.py --p100`) |
| `results/<run_id>/` | `config.json`, `environment.json`, `raw/`, `summary.json`, `events.log`, `checksums.txt` |
| `incidencias.csv` | Formato de la hoja `Incidencias` |
| `../app/src/androidTest/java/com/example/tp1/eval/` | Pruebas instrumentadas (`@ManualInference`, excluidas por defecto) |

Los GGUF se descargan en `eval/.cache/` (ignorado por git). Otra ruta: `TP1_EVAL_CACHE`.

## Excepciones de check_no_corpus_text
`check_no_corpus_text.py --p100` busca en los archivos versionados que se le pasan ventanas de 24 caracteres del texto del corpus P100. Solo se omite una ventana si, sin espacios en los extremos, está dentro de una frase de `P100_ALLOWED`:

| Frase | Motivo |
|---|---|
| `de la sede electrónica del` | Forma parte del texto de licencia del BOE (columna `licencia` de `corpus/p100_manifest.csv`, copiada de las fichas de `fuentes`) y aparece impresa en documentos del BOE. Falso positivo aceptado por el equipo. |

Cualquier otra coincidencia se reporta y hace fallar la comprobación. Añadir una frase exige una decisión del equipo y una fila en esta tabla.

Regla de ventanas pobres en caracteres alfanuméricos (INC-0020): en `--p100`, una ventana de 24 caracteres con **menos de 3 caracteres alfanuméricos** (`MIN_ALNUM`) no se comprueba, porque solo contiene puntuación, saltos de línea e indentación (por ejemplo `),` seguido de espacios, que coincidía con el código incluido en D0056) y no texto del corpus. Las ventanas con 3 o más se comprueban igual que antes, y la regla también se aplica a los textos y pasajes de las consultas (`--with-queries`). El informe muestra por separado cuántas ventanas se omitieron por `P100_ALLOWED` y cuántas por esta regla. No es una excepción de contenido: `P100_ALLOWED` sigue con una sola frase.

## Relevancia por solapamiento de offsets (acuerdo del equipo)
- Los juicios se registran sobre la **unidad** (`unit_id`) y un **pasaje fuente**, expresado como rango de bytes UTF-8 semiabierto `[start, end)` sobre el **Markdown canónico** que produce la extracción de la app. No son bytes del archivo original.
- Un fragmento exportado (`document_id`, `ordinal`, `start_byte`, `end_byte`) es relevante para la consulta si su rango **se solapa** con algún pasaje juzgado de esa unidad: `chunk.start < passage.end && passage.start < chunk.end`.
- El grado del fragmento es el máximo grado (0/1/2) de los pasajes que solapa. Para Recall@5, Precision@5 y MRR@10 es relevante si el grado es ≥ 1; nDCG@10 usa los grados con ganancia lineal (hoja `Reglas`).
- No se usa el `generation` (UUID) de la app como identificador: cambia en cada reindexación. Los offsets se mantienen mientras la extracción y la fragmentación (`markdown-token-v2`, D2) no cambien.

## Recuperación
- **R0:** BM25 en la PC con SQLite FTS5 de Python (`unicode61 remove_diacritics 2`) sobre los fragmentos exportados.
- **R1:** el ranking exportado del dispositivo, sin recalcular.
- **R2:** RRF (k = 60) con 20 candidatos por recuperador y lista final de 10.

Si R2 gana, se decide cómo implementarlo en la app. El SQLite del sistema Android no trae FTS5 (`results/SMK-FTS-D8-01-T01/`).

## T3 paso a paso (P100)
Corpus: `../Corpus/P100` y `../Corpus/manifest.csv`; consultas: `../Corpus/consultas_p100.csv` (SHA-256 fijado en `exp_p100.py`). Ninguno se versiona. Los textos de las consultas solo viajan al teléfono: en el repo quedan `query_id`, tipo, conjunto y el hash del CSV.

Run ID: `EXP-P100-D8-01-T02` (indexación y exportación, soporte; `T01` quedó como intento fallido, INC-0015) y `REC-R1-D8-01-R01..R03` (tres corridas de R1, una por proceso). R0 y R2 se calculan en la PC: `REC-R0-D8-01-R01` y `REC-R2-D8-01-R01`; R02/R03 quedan "no ejecutadas por D8" (deterministas) con su justificación en `config.json` y `metrics.json`.

Decisiones del equipo: relevancia binaria (grado 2 o 0); cuentan todas las apariciones de un pasaje repetido; las consultas OCR se juzgan a nivel de documento (el informe dice si el pasaje está en la salida OCR de la app y su exactitud frente a `ocr_referencia`); un pasaje no localizado se informa y no se corrige, y una consulta de evaluación sin relevantes sale del agregado con aviso.

```powershell
# PC: compilación limpia (INC-0007/0008/0013) y registro de los APK
$env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"; $env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
.\gradlew --stop; .\gradlew clean assembleDebug assembleDebugAndroidTest
python -I eval/scripts/exp_p100.py apks --trial T02                 # configs/apk_p100_T02.json; exige el APK de la app de EXP-ENS-T02 (1449b71d...)

# Sesión 1 (un comando por aprobación): instalar, Jina, corpus, reposo, T0, lotes, exportación
python -I eval/scripts/exp_p100.py install --trial T02
python -I eval/scripts/exp_p100.py provision-jina
python -I eval/scripts/exp_p100.py stage
python -I eval/scripts/exp_p100.py preflight --trial T02     # sin efectos: listado y SHA-256 del proveedor, Jina, app limpia, IndexStore
python -I eval/scripts/exp_p100.py temp-baseline --trial T02        # tras 15 min de reposo
python -I eval/scripts/exp_p100.py index --trial T02 --batch L01    # ... L02, L03, L04, L05; si un lote cae: status y repetir el mismo lote
python -I eval/scripts/exp_p100.py status --trial T02 --label after_l01
python -I eval/scripts/exp_p100.py export --trial T02               # fragments/vectors + summary.json

# Sesión 2 (sin reinstalar; hoja de sesión nueva en TP1_SESSION): verificar base.apk y el índice, reposo y T0 propia
python -I eval/scripts/exp_p100.py verify-apks --trial T02
python -I eval/scripts/exp_p100.py status --trial T02 --label session2
python -I eval/scripts/exp_p100.py temp-baseline --trial T02        # T0 de la sesión 2 tras 15 min de reposo; la de la sesión 1 no se usa para ±2 °C
python -I eval/scripts/exp_p100.py wait-temp --trial T02 --rec R01  # >= 5 min desde la REC anterior y T0 ± 2 °C, máx. 30 min
python -I eval/scripts/exp_p100.py query --trial T02 --rec R01      # ... R02, R03

# PC: relevancia, R0/R2 y métricas (solo tras revisar relevance_report.md)
python -I eval/scripts/p100_eval.py relevance --trial T02
python -I eval/scripts/p100_eval.py rank --trial T02
python -I eval/scripts/p100_eval.py metrics --trial T02
python -I eval/scripts/check_no_corpus_text.py --p100 --with-queries eval/results/EXP-P100-D8-01-T02 eval/results/REC-R1-D8-01-R01
```

## T5 paso a paso (GEN)
Run ID: `GEN-<CÓDIGO>-D8-01-R0x` (CÓDIGO: LFM25, QWEN35, GEMMA3 × REF, OPT; R01-R03); la preparación (GGUF y temperatura) va en `GEN-SETUP-D8-01-T01`. Recuperación fijada: R1 con la regla de la app (A2, τ = 0,55), sin cambios en `app/src/main`. `GenerationTest` sigue `ChatViewModel` por consulta: recuperación con Jina, `selectRagMatches` (vacío: abstención por umbral), apertura del SLM, `prepareChatRequest` (sin pasajes: abstención por presupuesto de contexto), generación y cierre. Única desviación: semilla fija 42 (INC-0023); los candidatos se cargan con la costura `ModelManager` (INC-0024). La calidad se mide en R01; R02 y R03 comprueban el texto (SHA-256) y miden latencia y RAM. Una sesión por repetición, con el orden de perfiles rotado (`gen.py order --rec R0x`).

```powershell
python -I eval/scripts/gen.py apks; python -I eval/scripts/gen.py install-test; python -I eval/scripts/gen.py verify-apks
python -I eval/scripts/gen.py provision --profile LFM25-REF      # ... los 6 perfiles (S0)
python -I eval/scripts/gen.py temp-baseline                      # por sesión, tras 15 min de reposo
python -I eval/scripts/gen.py thermal-check --label pre_lfm25_ref_r01
python -I eval/scripts/gen.py wait-temp --profile LFM25-REF --rec R01
python -I eval/scripts/gen.py run --profile LFM25-REF --rec R01
python -I eval/scripts/gen.py template                           # ../Corpus/respuestas_p100.csv: la rellena el equipo
python -I eval/scripts/gen.py review-sheet                       # ../Corpus/revision_gen_p100.csv (local)
```

`answers.json` y `prompts.json` (texto generado y prompts con fragmentos del corpus) quedan solo en local; en el repo van sus SHA-256 por consulta. El F1 por tokens (NFC, minúsculas, tokens `\w+`; provisional hasta confirmar la Propuesta 3.7.1) se calcula cuando las respuestas de referencia estén aprobadas.

Cada `pull` se copia a `../Respaldos/respaldo_raw_<run_id>_<fecha>/` con hashes verificados; un archivo que cambia conserva las copias anteriores. Cada REC guarda en `summary.json` (`index_size`) el número de fragmentos del índice, para relacionar latencia y tamaño.

## T1 paso a paso
Requisitos en Windows: Python 3.14, adb, Git y el toolchain de la app (NDK 30.0.16248370, CMake 3.31.6, Rust con `aarch64-linux-android`, cargo-ndk 4.1.2, `local.properties`). Desde `TP1/`:

```powershell
# 1. Artefactos (PRE-ART-01): descarga ~2,5 GB, verifica bytes y SHA-256, guarda licencias
python -I eval/scripts/fetch_artifacts.py
python -I eval/scripts/gguf_inspect.py

# 2. Compilar e instalar app y pruebas (debug)
.\gradlew.bat :app:assembleDebug :app:assembleDebugAndroidTest
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb install -r app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk

# 3. Sesión: llenar configs/sessions/SES-D8-01-<fecha>.json (desde la plantilla) y tomar la captura
#    inicial (solo lectura; registra stay_on_while_plugged_in previo y vuelca settings list a raw/)
python -I eval/scripts/device_info.py SMK-SETUP-D8-01-T01 start --settings-dump
#    Pantalla encendida durante las corridas
adb shell svc power stayon usb

# 4. FTS en el SQLite del sistema
python -I eval/scripts/fts_probe.py

# 5. Prueba de humo de SLM: un proceso por perfil, espera de temperatura entre perfiles
python -I eval/scripts/smk_slm.py
python -I eval/scripts/report_smk.py

# 6. Restaurar (al valor previo registrado en SMK-SETUP) y captura final
adb shell svc power stayon false
python -I eval/scripts/device_info.py SMK-SETUP-D8-01-T01 end
```

Si un perfil de Qwen genera `<think>`, `smk_slm.py` se detiene. El cambio en `llama_jni.cpp` se decide aparte.
