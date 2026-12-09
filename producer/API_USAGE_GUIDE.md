# Manual y Guía Avanzada de Uso de la API Producer

Esta guía es el **manual completo y detallado** para utilizar la API Producer del sistema `WebScrapingDistributed`. 

Explora desde los conceptos fundamentales del patrón **Fire and Forget** hasta las opciones avanzadas de extracción de datos, evasión anti-bot, hidratación JS de SPAs, interacciones DOM y gestión de sesiones persistentes.

---

## 📌 1. Arquitectura de Ingesta Asíncrona ("Fire and Forget")

La API Producer opera bajo el patrón de diseño **Fire and Forget** (`HTTP 202 Accepted`).

```mermaid
graph TD
    Client[Cliente / Aplicación] -->|POST /v1/scraping/tasks| API[FastAPI Producer]
    API -->|1. Valida Contrato Pydantic V2| API
    API -->|2. Retorna 202 Accepted + job_id| Client
    API -->|3. Encola Asíncronamente| SQS[(Amazon SQS)]
    SQS --> Worker[Cluster de Workers]
    Worker --> S3[(S3 Data Lake)]
```

### ¿Por qué este diseño?
1. **Respuesta Instantánea (<15ms):** Liberación inmediata del cliente HTTP sin obligarle a mantener un socket abierto esperando a que el scraping (que puede durar de 1s a 30s) finalice.
2. **Deduplicación & Batch Enqueueing:** Valida el esquema JSON en tiempo real y agrupa las tareas en lotes de hasta 10 mensajes (`SendMessageBatch`) para Amazon SQS.
3. **Trazabilidad:** Cada solicitud requiere un `job_id` global que permite rastrear todo el ciclo de vida del raspado y consultar los datos consolidados en S3 o Parquet.

---

## 🚀 2. Endpoint Principal: Ingesta Masiva de Tareas

* **URL:** `POST http://localhost:8000/v1/scraping/tasks` *(o `http://localhost:30800/v1/scraping/tasks` en Kubernetes)*
* **Headers:** `Content-Type: application/json`

### 📋 Esquema Raíz de la Petición (`BulkTaskRequest`)

```json
{
  "job_id": "string (Opcional - ID del dataset/misión reutilizable entre días. Se autogenera si se omite)",
  "run_id": "string (Opcional - ID único de esta ejecución concreta; se autogenera si se omite)",
  "execution_mode": "batch | fast_batch (Opcional - Por defecto 'batch')",
  "deadline_seconds": "integer (Opcional, 30..3600 - Límite SLA en fast_batch; por defecto 300s)",
  "tasks": [
    "Array de objetos TaskModel (Mínimo 1 tarea, máximo 1000)"
  ],
  "context": {
    "string": "any (Opcional - Metadatos globales asignados a todas las tareas del lote)"
  }
}
```

### 📩 Esquema de Respuesta Exitosa (`HTTP 202 Accepted`)

```json
{
  "job_id": "amazon-laptops-2026",
  "run_id": "run-a1b2c3d4e5f6",
  "execution_mode": "batch",
  "deadline_at": null,
  "status": "accepted",
  "message": "El procesamiento ha comenzado en segundo plano."
}
```

> **Nota sobre `job_id` vs `run_id`:** Un mismo `job_id` puede reutilizarse entre múltiples llamadas y días (por ejemplo `bancos-noticias` o `sec-edgar-filings`). Cada llamada `POST /v1/scraping/tasks` genera o valida su propio `run_id` único (si se repite un `run_id` existente, devuelve `409 Conflict`).

---

## ⚡ 2b. Seguimiento de Ejecuciones y Modo Híbrido `fast_batch`

Cuando un orquestador (ej. Airflow) necesita resultados en minutos sin esperar al CronJob batch de 15 minutos, envía `execution_mode: "fast_batch"`:
- **Enrutamiento prioritario:** Las tareas viajan a `scraping-tasks-static-fast` / `scraping-tasks-dynamic-fast`, consumidas con prioridad estricta por `PrioritySQSConsumer`.
- **Reintentos rápidos y SLA:** `max_retries` se acota a `2` con backoffs cortos (`3s/6s` timeout, `5s/10s` 5xx, `10s/20s` blocked) y descarte si supera `deadline_at`.
- **Auto-compactación inmediata:** Al completarse el `100%` (o vencer `deadline_at`), Redis dispara el Fast Compactor (`--fast-daemon` gestionado por KEDA desde `0` réplicas), dejando los Parquet ZSTD en S3/R2 bajo `compacted-data/job_id={job_id}/...` en segundos.

### Endpoints de Consulta de Estado

1. **`GET /v1/scraping/runs/{run_id}`**: Devuelve progreso (`total_tasks`, `succeeded`, `failed`, `pending`, `completion_rate`, `success_rate`), tiempos (`elapsed_seconds`, `scraping_duration_seconds`, `compaction_duration_seconds`), rutas S3 (`parquet_files`, `total_rows_compacted`), errores (`by_category`, `failed_tasks`) y `is_terminal` (`READY`, `PARTIAL_READY`, `COMPLETED`, `FAILED`).
2. **`GET /v1/scraping/jobs/{job_id}/runs?limit=20`**: Lista el histórico de ejecuciones recientes asociadas a un `job_id`.

---

## ⚙️ 3. Parámetros de Control y Resiliencia por Tarea (`TaskModel`)

Cada objeto dentro del array `tasks` acepta las siguientes propiedades de control:

| Propiedad | Tipo | Requerido | Por Defecto | Descripción / Uso Avanzado |
| :--- | :--- | :--- | :--- | :--- |
| `url` | `string` | **Sí** | - | URL válida (`HttpUrl`). Se valida sintácticamente en la ingesta. |
| `parser_type` | `string` | **Sí** | - | Motor de scraping: `"static_css"` o `"dynamic_playwright"`. |
| `parser_config` | `object` | **Sí** | `{}` | Objeto JSON con los selectores y parámetros específicos del motor. |
| `priority` | `integer` | No | `1` | Prioridad de ejecución de 1 (baja) a 10 (alta). |
| `max_depth` | `integer` | No | `1` | Límite de profundidad para evitar bucles de navegación. (esto es para futuros usos, no actualmente implementado) |
| `max_retries` | `integer` | No | `3` | Intentos máximos ante errores de red/5xx antes de derivar a la DLQ (máx 10). |
| `headers` | `object` | No | `null` | Cabeceras HTTP personalizadas por tarea (ej: `User-Agent` oficial SEC EDGAR). |
| `respect_robots_txt` | `boolean` | No | `null` | Sobreescritura explícita de la política de `robots.txt` del dominio. |
| `context` | `object` | No | `{}` | Diccionario de metadatos específicos de la tarea (sobrescribe valores del contexto global). |

---

## 🧠 4. Jerarquía y Fusión de Contexto (Global vs Específico por Tarea)

El sistema soporta **dos niveles de contexto de metadatos** (`context`), diseñados para alimentar pipelines analíticos y ETLs descendentes (como el procesamiento histórico de filings de la SEC):

1. **Contexto Global (`BulkTaskRequest.context`):** Metadatos compartidos que aplican a todo el lote (ej: `source`, `dataset`, `ingestion_batch`).
2. **Contexto de Tarea (`TaskModel.context`):** Metadatos específicos de cada URL individual (ej: `cik`, `accession_number`, `form_type`, `period`).

### Reglas de Fusión y Precedencia:
* **Fusión Automática:** El Producer combina ambos diccionarios antes de despachar a Amazon SQS:
  ```python
  context = {**(request.context or {}), **(task.context or {})}
  ```
* **Precedencia Específica:** Si una clave existe en ambos diccionarios, **el valor de la tarea individual sobreescribe al valor global**.
* **Tolerancia a Nulos (`null` / `None`):** Ambos campos aceptan valores `null` o diccionarios vacíos sin provocar errores de validación HTTP 422.
* **Propagación hasta S3 / Parquet:** El contexto resultante viaja íntegro dentro del mensaje SQS, es procesado por el Worker y se persiste en los registros JSON Lines y ficheros Parquet finales en S3 / MinIO, permitiendo recuperarlos directamente en tareas analíticas.

---

## 🛠️ 5. Selección del Motor de Scraping (`parser_type`)

El sistema cuenta con dos motores especializados físicamente segregados en colas de SQS distintas:

```mermaid
graph LR
    Task[ScrapingTask] --> CheckType{parser_type}
    CheckType -->|static_css| SQSStatic[scraping-tasks-static]
    CheckType -->|dynamic_playwright| SQSDynamic[scraping-tasks-dynamic]
```

### A. Motor Estático: `static_css`
* **Tecnología:** `httpx` + `curl_cffi` (Impersonación de firmas TLS JA3/JA4) + `BeautifulSoup`.
* **Cuándo Usarlo:** Webs tradicionales renderizadas en servidor (SSR), blogs, prensa, sitios con HTML plano o APIs públicas.
* **Ventajas:** **Ultrarrápido (~200ms-500ms por página)**, consumo mínimo de RAM y CPU, libre de bloqueos Cloudflare TLS.
* **Concurrencia:** Alta (hasta 60 tareas por worker).

### B. Motor Dinámico: `dynamic_playwright`
* **Tecnología:** Chromium Headless + `playwright-stealth` + Client Hints coherentes.
* **Cuándo Usarlo:** SPAs (Single Page Applications creadas en React, Vue, Angular), webs con scroll infinito, hidratación tardía de JS, o páginas que requieren clicks en banners de cookies/popups.
* **Ventajas:** Ejecuta JavaScript real, renderiza locators en DOM dinámico y filtra honeypots mediante evaluación batch en C++/V8 (~15ms).
* **Concurrencia:** Controlada (3 tareas por worker) con reciclaje automático de RAM cada 25 tareas.

---

## 🎯 6. Esquema de Extracción Estructurada (`parser_config`)

El objeto `parser_config` utiliza el motor **UniversalDOMExtractor** para extraer exactamente los datos que necesites.

### Configuración del Campo `FieldDefinition`:
Cada clave dentro del diccionario `selectors` puede definirse de dos formas:
1. **Selector Simple (`string`):** Extrae directamente el texto interior limpio del elemento HTML.
2. **Especificación Detallada (`FieldSpec` object):** Permite extraer atributos HTML (`href`, `src`, `data-*`), definir valores por defecto y solicitar listas de elementos.

```json
{
  "selector": "string (Selector CSS o XPath)",
  "attribute": "string (Opcional - Atributo HTML a extraer, ej: 'href', 'src', 'data-sku')",
  "default": "any (Opcional - Valor fallback si el elemento no existe en el DOM)",
  "multiple": "boolean (Opcional - Si es true, retorna lista de todos los coincidentes)"
}
```

---

### Escenarios de Uso del `parser_config`

#### Escenario 1: Extracción de Entidad Única (Ficha de Producto / Noticia)
No se proporciona el campo `container`. Todos los selectores se buscan a nivel raíz de todo el documento HTML.

```json
{
  "parser_type": "static_css",
  "parser_config": {
    "selectors": {
      "titulo": "h1.product-title",
      "precio_actual": "span.current-price",
      "sku": {
        "selector": "div#product-detail",
        "attribute": "data-product-sku",
        "default": "DESCONOCIDO"
      },
      "url_imagen": {
        "selector": "img.main-image",
        "attribute": "src"
      }
    }
  }
}
```
**Resultado en S3 Data Lake:** Un objeto JSON individual con los campos mapeados.

---

#### Escenario 2: Extracción de Colección / Listado Repetitivo (`container`)
Se define el campo `container` con el selector CSS del bloque repetitivo (tarjeta, fila de tabla, item). El extractor iterará sobre cada contenedor y buscará los selectores **relativos a cada item**.

```json
{
  "parser_type": "static_css",
  "parser_config": {
    "container": "article.ad-card",
    "selectors": {
      "titulo": "h2.ad-title",
      "precio": "span.price",
      "enlace": {
        "selector": "a.card-link",
        "attribute": "href"
      },
      "etiquetas": {
        "selector": "span.tag-badge",
        "multiple": true
      }
    }
  }
}
```
**Resultado en S3 Data Lake:** Una lista de objetos JSON extraídos de cada tarjeta presente en la página.

> [!TIP]
> Si el propio elemento contenedor es el que contiene el atributo que deseas extraer (por ejemplo, el enlace `<a class="ad-card" href="...">`), puedes usar `"selector": "self"` o `"selector": ""` dentro de `FieldSpec` para hacer referencia al contenedor mismo.

#### Escenario 3: Subconsultas Declarativas en la Misma Tarea (`follow_links` en `static_css`)
Permite que una única tarea descargue su `url` principal y, además, descubra y extraiga sub-enlaces (desde el propio HTML o desde un `source_url` auxiliar con `fallback_source_urls` opcional ante `404`), limpiando nodos ruidosos con `exclude_selectors` (ej. `ix:header`, `script`, `style`) y capturando metadatos de fila con `metadata_selectors`, consolidando todo en un único registro en S3/Parquet. Todas las sub-peticiones respetan `DomainRateLimiter`, `robots.txt` y las cabeceras `headers` de la tarea.

```json
{
  "parser_type": "static_css",
  "parser_config": {
    "selectors": {
      "body_text": "body"
    },
    "exclude_selectors": ["ix:header", "script", "style"],
    "follow_links": [
      {
        "name": "exhibits",
        "source_url": "https://www.sec.gov/Archives/edgar/data/19617/000001961724000555/0000019617-24-000555-index.htm",
        "fallback_source_urls": [
          "https://www.sec.gov/Archives/edgar/data/19617/000001961724000555/0000019617-24-000555-index.html"
        ],
        "row_selector": "table.tableFile tr",
        "link_selector": "td:nth-of-type(3) a",
        "filter_selector": "td:nth-of-type(4)",
        "filter_regex": "(?i)^EX-(?!101\\b)",
        "url_strip_regex": "^/ix\\?doc=",
        "max_links": 50,
        "metadata_selectors": {
          "description": "td:nth-of-type(2)",
          "size": "td:nth-of-type(5)"
        },
        "exclude_selectors": ["ix:header", "script", "style"],
        "selectors": {
          "body_text": "body"
        }
      }
    ]
  }
}
```
**Resultado en S3 Data Lake:** El mismo objeto JSON incluye `"body_text"` del documento principal y `"exhibits": [{"url": "...", "label": "EX-99.1", "metadata": {"description": "...", "size": "..."}, "data": {"body_text": [...]}}]`. Si `source_url` devuelve `404`, intenta en orden `fallback_source_urls`. Si un sub-enlace devuelve `404` o contenido no-HTML (ej. PDF/imagen), se registra `"error"` solo en ese elemento sin perder la extracción principal; errores transitorios (`429`, `403`, `5xx`, red) reintentan la tarea en SQS.

---

## 🎭 7. Opciones Avanzadas del Motor Dinámico (`dynamic_playwright`)

Cuando usas `"parser_type": "dynamic_playwright"`, puedes incluir parámetros adicionales en `parser_config` para controlar el navegador Chromium:

```json
{
  "parser_type": "dynamic_playwright",
  "parser_config": {
    "container": "article.item-card",
    "selectors": {
      "titulo": "h3",
      "precio": "span.price"
    },
    "timeout_ms": 20000,
    "wait_until": "networkidle",
    "wait_for_selector": "article.item-card",
    "fixed_sleep_s": 2.5,
    "scroll_to_bottom": true,
    "click_selectors": [
      "#onetrust-accept-btn-handler",
      "button.close-popup"
    ]
  }
}
```

### Guía de Parámetros Dinámicos:

* **`timeout_ms`** *(int, default: 30000)*: Tiempo límite en milisegundos para la navegación y carga.
* **`wait_until`** *(string, default: "domcontentloaded")*: Estado del ciclo de vida a esperar. Opciones: `"domcontentloaded"`, `"networkidle"`, `"load"`, `"commit"`.
* **`wait_for_selector`** *(string, opcional)*: CSS Selector específico que debe aparecer en el DOM antes de extraer datos (ideal para componentes React/Vue con hidratación tardía).
* **`fixed_sleep_s`** *(float, default: 0.0)*: Tiempo de espera adicional en segundos tras la carga (útil para esperar animaciones CSS o peticiones XHR secundarias).
* **`scroll_to_bottom`** *(boolean, default: false)*: Si es `true`, ejecuta scroll suave hasta el fondo de la página para activar **Lazy Loading** de imágenes e ítems.
* **`click_selectors`** *(list[str], opcional)*: Lista ordenada de selectores CSS sobre los que hacer click antes de la extracción (ej: aceptar banners de cookies, cerrar modales de suscripción). Envuelta en tiempos de espera seguros no bloqueantes.

---

## 🌐 8. Gestión de Proxies y Sticky Sessions (`context.sticky_session_id`)

Si necesitas realizar scraping navegando en varias páginas reteniendo la **misma dirección IP y la misma sesión de cookies** (por ejemplo, paginaciones o procesos con login):

Incluye la clave `sticky_session_id` dentro del objeto `context` de la tarea:

```json
{
  "url": "https://example.com/categoria?page=2",
  "parser_type": "static_css",
  "parser_config": {
    "selectors": { "titulo": "h1" }
  },
  "context": {
    "sticky_session_id": "usuario-sesion-89412"
  }
}
```

El gestor de proxies calculará un hash consistente y garantizará que todas las peticiones con el mismo `sticky_session_id` salgan por el **mismo nodo proxy estático o gateway residencial**.

---

## 🧪 9. Ejemplos Prácticos Completos Listos para Usar

### Ejemplo 1: Ingesta Masiva SSR Estática (Milanuncios / Clasificados)

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/v1/scraping/tasks" -Method Post -ContentType "application/json" -Body '{
  "job_id": "milanuncios-pc-ryzen-2026",
  "tasks": [
    {
      "url": "https://www.milanuncios.com/ordenadores-de-segunda-mano/ryzen-5.htm",
      "parser_type": "static_css",
      "parser_config": {
        "container": "article.ma-AdCardV2",
        "selectors": {
          "titulo": "h2.ma-AdCardV2-title",
          "precio": ".ma-AdPrice-value",
          "ubicacion": ".ma-AdLocation-text",
          "enlace": {
            "selector": "a.ma-AdCardListingV2-TitleLink",
            "attribute": "href"
          }
        }
      },
      "priority": 5
    }
  ]
}'
```

---

### Ejemplo 2: Ingesta SPA Dinámica con Scroll y Clicks en Banner (Wallapop)

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/v1/scraping/tasks" -Method Post -ContentType "application/json" -Body '{
  "job_id": "wallapop-hardware-2026",
  "tasks": [
    {
      "url": "https://es.wallapop.com/app/search?keywords=placa%20base%20am4",
      "parser_type": "dynamic_playwright",
      "parser_config": {
        "container": "[class*=\"RetrievalItemCard__group\"]",
        "selectors": {
          "titulo": "[class*=\"title\"]",
          "precio": "[class*=\"currentPrice\"]",
          "enlace": {
            "selector": "a[href*=\"/item/\"]",
            "attribute": "href"
          }
        },
        "wait_for_selector": "[class*=\"RetrievalItemCard__group\"]",
        "scroll_to_bottom": true,
        "click_selectors": [
          "#onetrust-accept-btn-handler"
        ],
        "timeout_ms": 25000
      },
      "priority": 8
    }
  ]
}'
```

---

### Ejemplo 3: Ingesta de ETL Histórico (SEC EDGAR) con Contexto Global y Específico

Caso de uso real: Ingesta masiva de más de 3.000 documentos con cabecera `User-Agent` oficial requerida por la SEC, metadatos comunes a nivel de lote y metadatos individuales (CIK, Accession Number, Año) para procesado analítico posterior en S3/Parquet:

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/v1/scraping/tasks" -Method Post -ContentType "application/json" -Body '{
  "job_id": "sec-edgar-historical-2026",
  "context": {
    "source": "sec_edgar",
    "dataset": "historical_filings_8k",
    "ingestion_pipeline": "tfm_data_pipeline"
  },
  "tasks": [
    {
      "url": "https://www.sec.gov/Archives/edgar/data/320193/000032019324000106/aapl-20241031.htm",
      "parser_type": "static_css",
      "parser_config": {
        "selectors": {
          "document_title": "title",
          "body_text": "body"
        }
      },
      "headers": {
        "User-Agent": "InvestigacionFinanciera contacto@miuniversidad.edu",
        "Accept-Encoding": "gzip, deflate"
      },
      "context": {
        "ticker": "AAPL",
        "cik": "0000320193",
        "accession_number": "0000320193-24-000106",
        "filing_type": "8-K",
        "fiscal_year": 2024
      },
      "priority": 3
    },
    {
      "url": "https://www.sec.gov/Archives/edgar/data/789019/000078901924000050/msft-20241029.htm",
      "parser_type": "static_css",
      "parser_config": {
        "selectors": {
          "document_title": "title",
          "body_text": "body"
        }
      },
      "headers": {
        "User-Agent": "InvestigacionFinanciera contacto@miuniversidad.edu",
        "Accept-Encoding": "gzip, deflate"
      },
      "context": {
        "ticker": "MSFT",
        "cik": "0000789019",
        "accession_number": "0000789019-24-000050",
        "filing_type": "8-K",
        "fiscal_year": 2024
      },
      "priority": 3
    }
  ]
}'
```

---

## 🔗 Enlaces Relacionados
* [README Principal del Sistema](../README.md)
* [README del Módulo Producer](README.md)
* [README del Módulo Worker](../worker/README.md)
* [README del Módulo Jobs](../jobs/README.md)
