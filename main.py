import asyncio
import logging
import os
import re
import ssl
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
import truststore
from mcp.server.fastmcp import FastMCP
from pydantic import Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp-data")

EXPORT_MAX_ROWS = 20000


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


# Read directly from the .env file next to this
# module. The process environment is intentionally not consulted so an MCP
# client cannot override the catalog via its config's env block.
_env_path = Path(__file__).parent / ".env"
if not _env_path.is_file():
    raise RuntimeError(f"Missing .env file at {_env_path}")

_config = _read_env_file(_env_path)
DOMAIN = _config.get("DATA_PORTAL_DOMAIN", "").strip()

if not DOMAIN:
    raise RuntimeError(f"DATA_PORTAL_DOMAIN is not set in {_env_path}")

DOMAIN = DOMAIN.removeprefix("https://").removeprefix("http://").strip("/")
BASE_URL = f"https://{DOMAIN}/api/explore/v2.1"

# Deliberate exception to the ".env only" rule: the Portal API key is the client
# owner's credential and must never be committed (see docs/adr/0001-*.md).
# Empty means unset. Never log or return this value.
API_KEY = os.environ.get("DATA_PORTAL_API_KEY", "").strip()

mcp = FastMCP(DOMAIN, host="0.0.0.0", port=8000)

# Reuse one client so connections are pooled across tool calls.
_client = httpx.AsyncClient(
    base_url=BASE_URL,
    timeout=httpx.Timeout(30.0, connect=10.0),
    limits=httpx.Limits(max_connections=10),
    # Verify TLS against the OS certificate store, not httpx's bundled certifi:
    # antivirus or a company proxy that inspects TLS re-signs certificates with
    # a root that only the OS store knows (e.g. Norton Web/Mail Shield).
    verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    # Header only, never the apikey query param: fetch() logs query params.
    headers={"Authorization": f"Apikey {API_KEY}"} if API_KEY else {},
)


async def fetch(endpoint: str, params: dict[str, str | int] | None = None) -> dict | list:
    for attempt in range(3):
        try:
            response = await _client.get(endpoint, params=params)
            break
        except httpx.TransportError as exc:
            if attempt == 2:
                raise RuntimeError(f"Netzwerkfehler nach 3 Versuchen: {exc!r}") from exc
            await asyncio.sleep(2 ** attempt)
    logger.info("ODS GET %s params=%s -> %s", endpoint, params, response.status_code)
    if response.status_code == 429:
        try:
            body = response.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            body = {}
        reset = body.get("reset_time") or response.headers.get("Retry-After") or "unbekannt"
        call_limit, unit = body.get("call_limit"), body.get("limit_time_unit")
        limit = f"{call_limit}/{unit}" if call_limit is not None and unit else "unbekannt"
        raise RuntimeError(
            "ODS 429: Domain-Quota erschoepft, spaeter erneut versuchen "
            f"(Reset: {reset}, Limit: {limit})"
        )
    if response.status_code == 401:
        # Built from the status code only, never the response body or the key.
        message = (
            "Portal API key ungültig oder abgelaufen"
            if API_KEY
            else "Portal erfordert Anmeldung: Portal API key setzen"
        )
        logger.warning("ODS 401 %s: %s", endpoint, message)
        raise RuntimeError(message)
    if response.status_code >= 400:
        try:
            err = response.json()
        except Exception:
            err = {"message": response.text}
        logger.warning("ODS %s %s: %s", response.status_code, endpoint, err.get("message", response.text))
        raise RuntimeError(
            f"ODS {response.status_code} {err.get('error_code', 'Error')}: "
            f"{err.get('message', response.text)}"
        )
    return response.json()


def _to_str(value) -> str:
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return "" if value is None else str(value)


def _as_list(value) -> list:
    return value if isinstance(value, list) else ([value] if value else [])


def _strip_html(text: str, max_len: int = 800) -> str:
    text = " ".join(re.sub(r"<[^>]+>", " ", text or "").split())
    return text[:max_len] + ("..." if len(text) > max_len else "")


def _access_fields(data: dict) -> dict:
    # NOTE: `visibility` is undocumented: it is not in the spec's `dataset` schema,
    # but the live API returns it on both the list and the detail endpoint.
    visibility = data.get("visibility")
    restricted = {"restricted": True, "domain": False}.get(visibility)
    return {"restricted": restricted, "data_visible": data.get("data_visible")}


def _simplify_dataset(data: dict) -> dict:
    metas = data.get("metas", {})
    default = metas.get("default", {})
    explore = metas.get("explore", {})
    plain = " ".join(re.sub(r"<[^>]+>", " ", _to_str(default.get("description"))).split())
    return {
        "dataset_id": data.get("dataset_id"),
        "title": _to_str(default.get("title")),
        "description": plain[:800] + ("..." if len(plain) > 800 else ""),
        "description_length": len(plain),
        "theme": _to_str(default.get("theme")),
        "keyword": default.get("keyword", []) or [],
        "publisher": _to_str(default.get("publisher")),
        "modified": default.get("modified"),
        "language": _as_list(default.get("language")),
        "metadata_languages": _as_list(default.get("metadata_languages")),
        "license_url": default.get("license_url"),
        "update_frequency": default.get("update_frequency"),
        "records_count": default.get("records_count") or explore.get("records_count"),
        **_access_fields(data),
    }


def _escape_odsql(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


ODS_RESERVED = {
    # Official ODSQL keyword list (Explore API v2.1 reference).
    "and", "as", "asc", "avg", "by", "count", "date_format", "day", "dayofweek",
    "desc", "distinct", "equi", "false", "group", "hour", "ifnull", "or", "limit",
    "lower", "max", "millisecond", "min", "minute", "month", "not", "null",
    "quarter", "range", "search", "second", "select", "sum", "top", "true",
    "upper", "where", "year",
}


def _odsql_safe(name: str) -> str:
    if name and (name[0].isdigit() or name.lower() in ODS_RESERVED):
        return f"`{name}`"
    return name


@mcp.tool(
    title="Search Datasets",
    description=(
        f"Search and list available open datasets from {DOMAIN}. Two modes: 'semantic' "
        "(default) filters and ranks the catalog by meaning using natural-language "
        "queries (handles synonyms and other languages, with an automatic relevance "
        "threshold); 'lexical' does a classic full-text match on the exact terms. Use "
        "semantic for conceptual discovery, lexical for precise term/name lookups."
    ),
)
async def get_datasets(
    limit: int = 10,
    offset: int = 0,
    search: str | None = None,
    search_mode: Literal["semantic", "lexical"] = "semantic",
    refine: str | None = None,
    exclude: str | None = None,
    order_by: str | None = None,
    lang: str = "de",
) -> dict:
    """
    List available datasets from the configured catalog with optional filtering.

    Args:
        limit: Number of items to return (default: 10, max: 100)
        offset: Index of first item to return (default: 0)
        search: Search string. Interpreted according to search_mode.
        search_mode: "semantic" (default) or "lexical", see the tool description.
            Ignored when search is empty.
        refine: Facet filter to limit results (e.g., "publisher:Statistisches Amt");
            valid facet names and values come from get_facets
        exclude: Facet filter to exclude values (e.g., "modified:2019/12")
        order_by: Field to sort results (e.g., "modified desc", "title asc").
            Ignored in semantic mode, where results are ordered by relevance.
        lang: Metadata language of the results (default: "de")

    Returns:
        Dictionary with total_count and results array containing dataset metadata,
        including license_url, update_frequency, metadata_languages and
        description_length for metadata-quality screening across the catalog.
        In semantic mode an automatic relevance threshold filters the catalog, so
        total_count reflects the number of relevant matches, ranked most relevant
        first.
    """
    params: dict[str, str | int] = {"limit": min(limit, 100), "offset": offset, "lang": lang}
    if refine:
        params["refine"] = refine
    if exclude:
        params["exclude"] = exclude
    normalized_search = " ".join(search.split()) if search else ""
    if normalized_search:
        query = _escape_odsql(normalized_search)
        if search_mode == "lexical":
            params["where"] = f'search("{query}")'
            if order_by:
                params["order_by"] = order_by
        else:
            # vector_similarity_threshold filters AND ranks by relevance; adding a
            # vector_similarity order_by is rejected by ODS ("multiple score functions").
            params["where"] = f'vector_similarity_threshold("{query}")'
    elif order_by:
        params["order_by"] = order_by
    data = await fetch("/catalog/datasets", params)
    return {
        "total_count": data.get("total_count"),
        "results": [_simplify_dataset(d) for d in data.get("results", [])],
    }


@mcp.tool(
    title="Get Dataset Metadata",
    description="Get detailed metadata for a specific dataset including field definitions, schema, publisher info, and record count. Use this to understand a dataset's structure before querying records.",
)
async def get_dataset(dataset_id: str, lang: str = "de") -> dict:
    """
    Get detailed metadata for a specific dataset.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")
        lang: The language of the dataset metadata (default: "de")

    Returns:
        Dataset metadata (title, description, theme, keywords, publisher,
        records_count) and a fields array (name, type, description) with
        odsql_name — the escaped form of each field name to use verbatim in
        get_records select/where/group_by expressions.
    """
    data = await fetch(f"/catalog/datasets/{dataset_id}", params={"lang": lang})
    metas = data.get("metas", {})
    return {
        "dataset_id": data.get("dataset_id"),
        "title": metas.get("default", {}).get("title"),
        "description": _strip_html(_to_str(metas.get("default", {}).get("description")), max_len=2000),
        "theme": metas.get("default", {}).get("theme"),
        "keyword": metas.get("default", {}).get("keyword", []),
        "publisher": metas.get("default", {}).get("publisher"),
        "modified": metas.get("default", {}).get("modified"),
        "language": _as_list(metas.get("default", {}).get("language")),
        "records_count": metas.get("default", {}).get("records_count"),
        **_access_fields(data),
        "fields": [
            {
                "name": f.get("name"),
                "odsql_name": _odsql_safe(f.get("name", "")),
                "type": f.get("type"),
                "description": f.get("description"),
            }
            for f in data.get("fields", [])
        ],
    }


@mcp.tool(
    title="Get Dataset Raw Metadata",
    description=(
        "Get the complete raw metadata (metas) of a dataset: all templates "
        "(default, dcat, dcat_ap_ch, custom) with every language variant "
        "(*_de/_it/_en) and the untruncated description. Use for metadata "
        "quality work — auditing completeness (contact email, license, "
        "frequency, temporal/spatial coverage) or loading context for "
        "metadata editing. For a compact summary before querying records, "
        "use get_dataset instead."
    ),
)
async def get_dataset_metadata(dataset_id: str) -> dict:
    """
    Get the full, untruncated metadata of a dataset.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")

    Returns:
        Dictionary with dataset_id and the raw metas object exactly as the
        portal returns it (templates default, dcat, dcat_ap_ch, custom).
        Deliberately fetched without a lang parameter: lang makes ODS localize
        the response and drop the *_de/_it/_en language variants.
    """
    data = await fetch(f"/catalog/datasets/{dataset_id}")
    return {"dataset_id": data.get("dataset_id"), "metas": data.get("metas", {})}


@mcp.tool(
    title="Get Dataset Attachments",
    description=(
        "List a dataset's attached files (methodology PDFs, code lists, notes). "
        "Use when a question about definitions or methodology cannot be answered "
        "from the records alone."
    ),
)
async def get_dataset_attachments(dataset_id: str) -> dict:
    """
    List the attachments published alongside a dataset.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")

    Returns:
        Dictionary with an attachments array (each with href and metas).
    """
    data = await fetch(f"/catalog/datasets/{dataset_id}/attachments")
    return {"attachments": data.get("attachments", [])}


@mcp.tool(
    title="Query Dataset Records",
    description=(
        "Query and filter records from a dataset using ODSQL (Opendatasoft Query "
        "Language, SQL-like) syntax. "
        "Limited to 100 rows without group_by (use get_export for larger result sets). "
        "Before filtering on categorical fields, call get_dataset_facets to verify the "
        "exact value spellings, and get_dataset for field names and types. "
        "ODSQL tips: use backtick-quoted field names for fields starting with a digit "
        "or matching reserved words (e.g. `25_29_jahre`, `year`). "
        "Date literals use date'YYYY-MM-DD' (not quoted strings). "
        "For date fields, prefer year(field)=2024 or refine:field:2024. "
        "Geo functions (within_distance, intersects, in_bbox) and text functions "
        "(search, startswith) are supported in WHERE clauses."
    ),
)
async def get_records(
    dataset_id: str,
    select: str | None = None,
    where: str | None = None,
    group_by: str | None = None,
    order_by: str | None = None,
    limit: Annotated[int, Field(ge=1, le=20000)] = 10,
    offset: Annotated[int, Field(ge=0)] = 0,
    refine: str | None = None,
    exclude: str | None = None,
    lang: str | None = None,
    timezone: str | None = None,
) -> dict:
    """
    Query records from a dataset with ODSQL filtering.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")
        select: Select expression (e.g., "sum(`25_29_jahre`)", "avg(wert) as mean")
        where: ODSQL WHERE clause (e.g., "pm25 > 10", "zeit >= date'2020-01-01'",
            "year(jahr) = 2024", "search(gemeinde, 'Brail')")
        group_by: Grouping expression for aggregations (e.g., "city_field as city")
        order_by: Sort expression. With aggregations, put the aggregate first
            (e.g., "avg(x) desc, gender" not "gender, avg(x) desc")
        limit: Number of items to return (default: 10, max: 100 without group_by,
            max: 20000 with group_by). Use get_export for larger result sets.
        offset: Index of first item to return (default: 0)
        refine: Facet filter to limit results (e.g., "city:Paris", "jahr:2024")
        exclude: Facet filter to exclude values (e.g., "modified:2019/12")
        lang: Language for formatting (e.g., "en", "de", "fr")
        timezone: Timezone for datetime fields (e.g., "Europe/Zurich")

    Returns:
        Dictionary with total_count and results array containing record data.
        If total_count > len(results), consider using get_export instead.
    """
    max_limit = 20000 if group_by else 100
    capped = min(limit, max_limit)
    params: dict[str, str | int] = {"limit": capped, "offset": offset}
    if select:
        params["select"] = select
    if where:
        params["where"] = where
    if group_by:
        params["group_by"] = group_by
    if order_by:
        params["order_by"] = order_by
    if refine:
        params["refine"] = refine
    if exclude:
        params["exclude"] = exclude
    if lang:
        params["lang"] = lang
    if timezone:
        params["timezone"] = timezone
    result = await fetch(f"/catalog/datasets/{dataset_id}/records", params)
    if capped < limit:
        result["note"] = f"limit auf {capped} gekappt; get_export fuer mehr Zeilen verwenden"
    return result


@mcp.tool(
    title="Get Single Record",
    description=(
        "Fetch one record by its record_id (the `_id` returned by get_records). "
        "Use to retrieve a single row in full without re-running the query."
    ),
)
async def get_record(
    dataset_id: str,
    record_id: str,
    select: str | None = None,
    lang: str = "de",
) -> dict:
    """
    Get a single record of a dataset by its identifier.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")
        record_id: The record identifier (the "_id" field from get_records)
        select: Select expression to limit returned fields
        lang: Language for formatting (default: "de")

    Returns:
        The record object with its fields.
    """
    params = {k: v for k, v in {"select": select, "lang": lang}.items() if v is not None}
    return await fetch(f"/catalog/datasets/{dataset_id}/records/{record_id}", params)


@mcp.tool(
    title="Get Catalog Facets",
    description=(
        "Get available filter values for categorizing datasets in the catalog "
        "(publisher, theme, keyword, etc.). For field-level facets within a "
        "specific dataset (e.g. all municipalities or categories), use "
        "get_dataset_facets instead."
    ),
)
async def get_facets(
    facet: Literal["publisher", "keyword", "theme", "features", "modified", "language"] | None = None,
) -> dict:
    """
    Get available facet values for filtering datasets.

    Args:
        facet: Specific facet to retrieve. If None, returns all facets.

    Returns:
        Dictionary with facet name and array of values with counts
    """
    params: dict[str, str | int] = {}
    if facet:
        params["facet"] = facet
    data = await fetch("/catalog/facets", params)
    if facet and "facets" in data:
        for f in data["facets"]:
            if f["name"] == facet:
                return {"facet": facet, "values": f.get("facets", [])}
        return {"facet": facet, "values": [],
                "note": f"Facette '{facet}' nicht gefunden. Verfuegbar: {[f['name'] for f in data['facets']]}"}
    return data


@mcp.tool(
    title="Get Dataset Field Facets",
    description=(
        "List the facet values of a dataset's fields (dimension members, e.g. all "
        "municipalities or categories). Use before building WHERE/refine clauses to "
        "verify exact spellings and available values."
    ),
)
async def get_dataset_facets(
    dataset_id: str,
    facet: str | None = None,
    where: str | None = None,
    refine: str | None = None,
    exclude: str | None = None,
    lang: str = "de",
) -> dict:
    """
    Get facet values for fields within a specific dataset.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")
        facet: Specific field name to get facets for. If None, returns all field facets.
        where: ODSQL WHERE clause to restrict the records the facets are computed on
        refine: Facet filter to restrict the counted records (e.g., "jahr:2024")
        exclude: Facet filter to exclude values from the counted records
        lang: Language for metadata (default: "de")

    Returns:
        Dictionary with facets array containing field names and their values.
        Fields that are not facet-enabled are absent from the response.
    """
    params: dict[str, str | int] = {"lang": lang}
    if facet:
        params["facet"] = facet
    if where:
        params["where"] = where
    if refine:
        params["refine"] = refine
    if exclude:
        params["exclude"] = exclude
    data = await fetch(f"/catalog/datasets/{dataset_id}/facets", params)
    return {"facets": data.get("facets", [])}


@mcp.tool(
    title="List Export Formats",
    description=(
        "List the export formats a specific dataset actually supports (e.g. shp/geojson "
        "only exist for geo datasets). Check before building an export_dataset_url."
    ),
)
async def list_export_formats(dataset_id: str) -> dict:
    """
    List the export formats available for a dataset.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")

    Returns:
        Dictionary with a formats array (e.g., ["csv", "json", "xlsx", ...]).
    """
    data = await fetch(f"/catalog/datasets/{dataset_id}/exports")
    formats = [l["href"].rsplit("/", 1)[-1] for l in data.get("links", []) if "/exports/" in l.get("href", "")]
    return {"formats": formats}


@mcp.tool(
    title="Get Export URL",
    description=(
        "Generate a download URL for exporting a dataset in various formats. "
        "Supports filtering, aggregation, and sorting via ODSQL — no row limit. "
        "Use when the user wants a download link or file; if you need to read the "
        "data yourself, use get_export instead. The URL is only useful if the "
        "client can fetch it directly."
    ),
)
async def export_dataset_url(
    dataset_id: str,
    format: Literal["csv", "json", "geojson", "xlsx", "shp", "parquet"] = "json",
    select: str | None = None,
    where: str | None = None,
    group_by: str | None = None,
    order_by: str | None = None,
    limit: int | None = None,
    lang: str = "de",
    use_labels: bool | None = None,
    epsg: int | None = None,
    compressed: bool | None = None,
) -> str:
    """
    Get the export URL for downloading a dataset in various formats.

    Args:
        dataset_id: The dataset identifier (e.g., "100113")
        format: Export format (csv, json, geojson, xlsx, shp, parquet)
        select: Select expression for fields/aggregations
        where: ODSQL WHERE clause to filter exported records
        group_by: Grouping expression for aggregations
        order_by: Sort expression
        limit: Max number of rows to export
        lang: Language for metadata (default: "de"). CSV exports use BOM;
            read with utf-8-sig encoding.
        use_labels: Use human-readable field labels instead of technical names
        epsg: Coordinate system for geo exports (e.g., 2056 for Swiss LV95;
            default on the API is 4326 / WGS84)
        compressed: Return the export as a zip archive

    Returns:
        Full URL to download the exported dataset
    """
    visibility = None
    if API_KEY:
        # Top-level `visibility` is undocumented in the spec but returned by the live API.
        detail = await fetch(f"/catalog/datasets/{dataset_id}")
        visibility = detail.get("visibility") if isinstance(detail, dict) else None
        if visibility == "restricted":
            raise RuntimeError(
                f"Dataset {dataset_id} ist ein Restricted dataset: Die Export-URL ist ohne "
                "Portal API key nicht abrufbar. Daten stattdessen mit get_export holen."
            )
    base = f"{BASE_URL}/catalog/datasets/{dataset_id}/exports/{format}"
    query = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in {
        "select": select, "where": where, "group_by": group_by,
        "order_by": order_by, "limit": limit, "lang": lang,
        "use_labels": use_labels, "epsg": epsg, "compressed": compressed,
    }.items() if v is not None}
    url = f"{base}?{urlencode(query)}" if query else base
    if API_KEY and visibility not in ("domain", "restricted"):
        url += (
            "\n\nHinweis: Sichtbarkeit des Datensatzes unbekannt; die URL erfordert "
            "evtl. Authentifizierung. Bei Problemen get_export verwenden."
        )
    return url


@mcp.tool(
    title="Get Catalog Export URL",
    description=(
        "Generate a download URL for the whole dataset catalog (an inventory of all "
        "datasets) as csv, json or xlsx. Supports ODSQL filtering/sorting over catalog "
        "metadata. Use for 'list all datasets' style requests instead of paging get_datasets."
    ),
)
async def export_catalog_url(
    format: Literal["csv", "json", "xlsx"] = "csv",
    select: str | None = None,
    where: str | None = None,
    order_by: str | None = None,
    limit: int | None = None,
) -> str:
    """
    Get the export URL for downloading the dataset catalog as a file.

    Args:
        format: Export format (csv, json, xlsx)
        select: Select expression over catalog metadata fields
        where: ODSQL WHERE clause over catalog metadata
        order_by: Sort expression
        limit: Max number of catalog entries to export

    Returns:
        Full URL to download the catalog export.
    """
    base = f"{BASE_URL}/catalog/exports/{format}"
    query = {k: v for k, v in {
        "select": select, "where": where, "order_by": order_by, "limit": limit,
    }.items() if v is not None}
    url = f"{base}?{urlencode(query)}" if query else base
    if API_KEY:
        url += "\n\nHinweis: Die URL listet nur Public datasets (ohne Portal API key abgerufen)."
    return url


@mcp.tool(
    title="Fetch Export Data",
    description=(
        "Fetch filtered/aggregated records server-side and return them inline (JSON). "
        f"Defaults to at most {EXPORT_MAX_ROWS} rows (raise limit explicitly for more). "
        "Use this instead of get_records when you need more than 100 rows or when the "
        "client cannot fetch export URLs directly. Always narrow with where/group_by "
        "on large datasets."
    ),
)
async def get_export(
    dataset_id: str,
    select: str | None = None,
    where: str | None = None,
    group_by: str | None = None,
    order_by: str | None = None,
    limit: int | None = None,
    lang: str = "de",
) -> dict:
    """
    Fetch export data server-side and return inline.

    Args:
        dataset_id: The dataset identifier
        select: Select expression for fields/aggregations
        where: ODSQL WHERE clause
        group_by: Grouping expression
        order_by: Sort expression
        limit: Max rows to return (default 20000 when omitted; the response
            sets truncated=true if more rows exist)
        lang: Language for metadata (default: "de")

    Returns:
        Dictionary with count, truncated flag, and results array, returned inline
        as JSON — prefer aggregating with group_by over dumping raw rows. If
        truncated is True, narrow with where/group_by or pass a higher limit.
    """
    params = {k: v for k, v in {
        "select": select, "where": where, "group_by": group_by,
        "order_by": order_by, "lang": lang,
    }.items() if v is not None}
    params["limit"] = limit if limit is not None else EXPORT_MAX_ROWS
    data = await fetch(f"/catalog/datasets/{dataset_id}/exports/json", params)
    count = len(data) if isinstance(data, list) else None
    return {"count": count, "truncated": limit is None and count == EXPORT_MAX_ROWS, "results": data}


def main():
    transport = os.getenv("MCP_TRANSPORT") or "stdio"
    if API_KEY and transport != "stdio":
        # A key grants its owner's rights to everyone who can reach the server.
        raise RuntimeError(
            "DATA_PORTAL_API_KEY is set but MCP_TRANSPORT is "
            f"'{transport}': a Portal API key is only allowed on a local stdio "
            "instance. Unset DATA_PORTAL_API_KEY or use MCP_TRANSPORT=stdio."
        )
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
