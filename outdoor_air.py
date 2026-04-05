"""
outdoor_air.py — Module Air Extérieur pour Bioteos CSV

Gère :
  1. Géocodage d'adresse (BAN / api-adresse.data.gouv.fr)
  2. Détection de région (Île-de-France ou autre)
  3. Recherche de données de qualité de l'air extérieur
  4. Sélection de la meilleure source
  5. Comparaison intérieur / extérieur

Providers :
  - Atmo HDF WFS (ArcGIS) — Hauts-de-France et hors IDF, pas d'auth requise
  - Airparif — Île-de-France uniquement, auth API key
  - OpenAQ  — fallback gratuit international

Variables d'environnement (optionnel) :
  AIRPARIF_API_KEY — clé API Airparif (uniquement si site en IDF)

Stockage : fichiers JSON dans data/
"""

import json
import os
import math
import traceback
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from urllib.parse import urlencode, quote
from urllib.error import URLError, HTTPError

# ─── Configuration ───────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
OUTDOOR_CONFIG_FILE = os.path.join(DATA_DIR, "outdoor_config.json")
OUTDOOR_MEASUREMENTS_FILE = os.path.join(DATA_DIR, "outdoor_measurements.json")
OUTDOOR_COMPARISONS_FILE = os.path.join(DATA_DIR, "outdoor_comparisons.json")

# Île-de-France departments
IDF_DEPARTMENTS = {"75", "77", "78", "91", "92", "93", "94", "95"}

# Station type preferences (lower = better for building comparison)
STATION_TYPE_SCORES = {
    "background": 1,
    "urban_background": 1,
    "fond": 1,
    "fond urbain": 1,
    "suburban_background": 2,
    "fond periurbain": 2,
    "rural_background": 3,
    "fond rural": 3,
    "industrial": 5,
    "industriel": 5,
    "traffic": 6,
    "trafic": 6,
    "unknown": 3,
}

# Supported outdoor pollutants
OUTDOOR_POLLUTANTS = {
    "pm25": {"label": "PM2.5", "unit": "µg/m³", "indoor_sensor": "concentration_PM2_5",
             "openaq_param": "pm25", "atmo_code": "PM2.5", "airparif_code": "PM25",
             "open_meteo_var": "pm2_5"},
    "pm10": {"label": "PM10", "unit": "µg/m³", "indoor_sensor": "concentration_PM10",
             "openaq_param": "pm10", "atmo_code": "PM10", "airparif_code": "PM10",
             "open_meteo_var": "pm10"},
    "no2":  {"label": "NO2", "unit": "µg/m³", "indoor_sensor": None,
             "openaq_param": "no2", "atmo_code": "NO2", "airparif_code": "NO2",
             "open_meteo_var": "nitrogen_dioxide"},
    "o3":   {"label": "O3", "unit": "µg/m³", "indoor_sensor": None,
             "openaq_param": "o3", "atmo_code": "O3", "airparif_code": "O3",
             "open_meteo_var": "ozone"},
    "so2":  {"label": "SO2", "unit": "µg/m³", "indoor_sensor": None,
             "openaq_param": "so2", "atmo_code": "SO2", "airparif_code": "SO2",
             "open_meteo_var": "sulphur_dioxide"},
}

# Default HTTP timeout (seconds)
HTTP_TIMEOUT = 15


# ─── Environment Variables ──────────────────────────────────────────

def get_env_credentials():
    """Read outdoor air provider credentials from environment + .env file."""
    creds = {
        "airparif_api_key": os.environ.get("AIRPARIF_API_KEY", ""),
    }

    # Also try reading from .env file next to server.py
    env_file = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        key, val = line.split("=", 1)
                        key = key.strip()
                        val = val.strip().strip('"').strip("'")
                        env_key = key.lower()
                        if env_key in creds and not creds[env_key]:
                            creds[env_key] = val
        except Exception as e:
            print(f"[outdoor_air] Avertissement lecture .env: {e}")

    return creds


# ─── Utility Functions ───────────────────────────────────────────────

def _http_get(url, headers=None, timeout=HTTP_TIMEOUT):
    """Simple HTTP GET returning parsed JSON."""
    req = Request(url, headers=headers or {})
    req.add_header("User-Agent", "Bioteos-CSV/1.0")
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return json.loads(data)
    except HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code}: {body}")
    except URLError as e:
        raise RuntimeError(f"Erreur réseau: {e.reason}")


def _http_post_json(url, payload, headers=None, timeout=HTTP_TIMEOUT):
    """HTTP POST with JSON body, returning parsed JSON."""
    import json as _json
    body = _json.dumps(payload).encode("utf-8")
    h = headers or {}
    h["Content-Type"] = "application/json"
    h["User-Agent"] = "Bioteos-CSV/1.0"
    req = Request(url, data=body, headers=h, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return json.loads(data)
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code}: {err_body}")
    except URLError as e:
        raise RuntimeError(f"Erreur réseau: {e.reason}")


def _http_post_form(url, form_data, headers=None, timeout=HTTP_TIMEOUT):
    """HTTP POST with form-urlencoded body, returning parsed JSON."""
    body = urlencode(form_data).encode("utf-8")
    h = headers or {}
    h["Content-Type"] = "application/x-www-form-urlencoded"
    h["User-Agent"] = "Bioteos-CSV/1.0"
    req = Request(url, data=body, headers=h, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return json.loads(data)
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code}: {err_body}")
    except URLError as e:
        raise RuntimeError(f"Erreur réseau: {e.reason}")


def _haversine_km(lat1, lon1, lat2, lon2):
    """Distance en km entre deux points GPS."""
    R = 6371.0
    rlat1, rlon1 = math.radians(lat1), math.radians(lon1)
    rlat2, rlon2 = math.radians(lat2), math.radians(lon2)
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


# ─── Config Persistence ──────────────────────────────────────────────

def load_outdoor_config():
    if os.path.exists(OUTDOOR_CONFIG_FILE):
        with open(OUTDOOR_CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"sites": {}, "api_keys": {}}


def save_outdoor_config(config):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUTDOOR_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


def load_outdoor_measurements():
    if os.path.exists(OUTDOOR_MEASUREMENTS_FILE):
        with open(OUTDOOR_MEASUREMENTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"measurements": {}}


def save_outdoor_measurements(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUTDOOR_MEASUREMENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, default=str)


def load_outdoor_comparisons():
    if os.path.exists(OUTDOOR_COMPARISONS_FILE):
        with open(OUTDOOR_COMPARISONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"comparisons": []}


def save_outdoor_comparisons(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUTDOOR_COMPARISONS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, default=str)


# ═══════════════════════════════════════════════════════════════════════
# 1. GEOCODAGE
# ═══════════════════════════════════════════════════════════════════════

def geocode_address(address, postcode=None, city=None):
    """
    Géocode une adresse via l'API BAN (api-adresse.data.gouv.fr).
    Returns dict with: lat, lon, score, label, postcode, city, department, context
    """
    params = {"q": address, "limit": 5}
    if postcode:
        params["postcode"] = postcode
    if city:
        params["city"] = city

    url = f"https://api-adresse.data.gouv.fr/search/?{urlencode(params)}"

    try:
        data = _http_get(url)
    except Exception as e:
        return {"error": f"Échec du géocodage: {e}", "status": "error"}

    features = data.get("features", [])
    if not features:
        return {"error": "Aucun résultat de géocodage pour cette adresse", "status": "no_result", "query": address}

    best = features[0]
    props = best.get("properties", {})
    coords = best.get("geometry", {}).get("coordinates", [0, 0])

    result = {
        "status": "ok",
        "lat": coords[1],
        "lon": coords[0],
        "score": props.get("score", 0),
        "label": props.get("label", ""),
        "postcode": props.get("postcode", ""),
        "city": props.get("city", ""),
        "department": props.get("context", "").split(",")[0].strip() if props.get("context") else "",
        "context": props.get("context", ""),
        "type": props.get("type", ""),
        "geocoded_at": _now_iso(),
        "candidates": [
            {
                "lat": f["geometry"]["coordinates"][1],
                "lon": f["geometry"]["coordinates"][0],
                "score": f["properties"].get("score", 0),
                "label": f["properties"].get("label", ""),
            }
            for f in features[:5]
        ],
    }

    score = result["score"]
    result["confidence"] = "high" if score >= 0.8 else ("medium" if score >= 0.5 else "low")
    return result


# ═══════════════════════════════════════════════════════════════════════
# 2. DETECTION REGION
# ═══════════════════════════════════════════════════════════════════════

def detect_region(lat, lon, department_code=None):
    """
    Détermine si le site est en IDF et recommande le provider.
    Open-Meteo est toujours le provider primaire (zéro config).
    Atmo/Airparif sont disponibles en complément si configurés.
    """
    dept = None
    if department_code:
        dept = department_code.strip().split(" ")[0] if department_code else None

    if not dept:
        try:
            url = f"https://api-adresse.data.gouv.fr/reverse/?lon={lon}&lat={lat}&limit=1"
            data = _http_get(url)
            features = data.get("features", [])
            if features:
                context = features[0].get("properties", {}).get("context", "")
                dept = context.split(",")[0].strip() if context else None
        except Exception:
            pass

    is_idf = dept in IDF_DEPARTMENTS if dept else False

    # Open-Meteo is always the primary (zero config, always works)
    recommended = "open_meteo"

    if is_idf:
        region = "Île-de-France"
        enhanced_provider = "airparif"
    else:
        region = "Hors Île-de-France"
        enhanced_provider = "atmo_hdf_wfs"

    return {
        "is_idf": is_idf,
        "region": region,
        "department": dept,
        "recommended_provider": recommended,
        "enhanced_provider": enhanced_provider,
    }


# ═══════════════════════════════════════════════════════════════════════
# 3. PROVIDERS
# ═══════════════════════════════════════════════════════════════════════

class OutdoorAirProvider:
    """Base class for outdoor air data providers."""
    name = "base"

    def authenticate(self):
        """Authenticate with the provider. Returns {"status": "ok"} or {"status": "error", "error": "..."}"""
        return {"status": "ok"}

    def search_stations(self, lat, lon, radius_km=50, pollutants=None):
        """Search for stations near coordinates. Returns list of station dicts."""
        raise NotImplementedError

    def fetch_measurements(self, station_id, pollutants, date_from, date_to):
        """Fetch hourly measurements for a station. Returns list of measurement dicts."""
        raise NotImplementedError


# ─── Atmo HDF WFS Provider (hors IDF, ArcGIS WFS, no auth) ─────────

def _wfs_raw_fetch(url, timeout=20):
    """
    Fetch raw bytes + content-type from a URL.
    Returns (bytes, content_type_str).
    """
    req = Request(url, headers={"User-Agent": "Bioteos-CSV/1.0", "Accept": "*/*"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            ct = resp.headers.get("Content-Type", "")
            body = resp.read()
            return body, ct
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code}: {err_body}")
    except URLError as e:
        raise RuntimeError(f"Erreur réseau: {e.reason}")


def _parse_wfs_geojson(raw_bytes):
    """Parse a GeoJSON response. Returns list of feature dicts."""
    data = json.loads(raw_bytes)
    features = data.get("features", [])
    result = []
    for feat in features:
        props = feat.get("properties", {})
        geom = feat.get("geometry", {})
        geom_type = geom.get("type", "")
        coords = geom.get("coordinates", [])

        # Extract lat/lon from geometry
        feat_lat, feat_lon = None, None
        if geom_type == "Point" and len(coords) >= 2:
            feat_lon, feat_lat = float(coords[0]), float(coords[1])
        elif geom_type == "MultiPoint" and coords:
            feat_lon, feat_lat = float(coords[0][0]), float(coords[0][1])

        # Fallback: x_wgs84 / y_wgs84 in properties
        if feat_lat is None:
            feat_lat = _safe_float(props.get("y_wgs84") or props.get("latitude") or props.get("lat"))
        if feat_lon is None:
            feat_lon = _safe_float(props.get("x_wgs84") or props.get("longitude") or props.get("lon"))

        result.append({"properties": props, "lat": feat_lat, "lon": feat_lon, "geom_type": geom_type})
    return result


def _parse_wfs_xml(raw_bytes):
    """
    Parse a WFS XML/GML GetFeature response.
    Handles the ind_hdf_3j namespace. Returns list of feature dicts.
    """
    import xml.etree.ElementTree as ET

    text = raw_bytes.decode("utf-8", errors="replace")
    root = ET.fromstring(text)

    # Discover the namespace used for feature members
    # ArcGIS WFS typically wraps each feature in <ind_hdf_3j:ind_hdf_3j> or similar
    ns = {}
    for event, elem in ET.iterparse(raw_bytes if isinstance(raw_bytes, bytes) else raw_bytes.encode(), events=["start-ns"]):
        prefix, uri = elem
        if prefix:
            ns[prefix] = uri
        else:
            ns["default"] = uri

    # Re-parse with namespaces known
    root = ET.fromstring(text)

    # Collect all member elements — try several common WFS patterns
    members = []
    # Pattern 1: wfs:member / wfs:FeatureCollection
    for tag in ["{http://www.opengis.net/wfs/2.0}member",
                "{http://www.opengis.net/gml/3.2}featureMember",
                "{http://www.opengis.net/gml}featureMember",
                "member", "featureMember"]:
        members = root.findall(f".//{tag}")
        if members:
            break

    # If still empty, try to find any element that has child elements with our expected fields
    if not members:
        # Fallback: look for any element that contains lib_zone
        for elem in root.iter():
            children = list(elem)
            child_tags = [c.tag.split("}")[-1] if "}" in c.tag else c.tag for c in children]
            if "lib_zone" in child_tags or "code_zone" in child_tags:
                members.append(elem)

    results = []
    for member in members:
        # The actual feature element may be a child of the member
        # Collect all leaf text values as properties
        props = {}
        for elem in member.iter():
            tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if elem.text and elem.text.strip():
                props[tag] = elem.text.strip()

        # Extract coordinates
        feat_lat = _safe_float(props.get("y_wgs84") or props.get("latitude") or props.get("lat"))
        feat_lon = _safe_float(props.get("x_wgs84") or props.get("longitude") or props.get("lon"))

        # Also try GML point geometry
        if feat_lat is None or feat_lon is None:
            for pos_tag in ["{http://www.opengis.net/gml/3.2}pos",
                            "{http://www.opengis.net/gml}pos", "pos"]:
                pos_el = member.find(f".//{pos_tag}")
                if pos_el is not None and pos_el.text:
                    parts = pos_el.text.strip().split()
                    if len(parts) >= 2:
                        # GML pos can be "lat lon" or "lon lat" depending on CRS
                        a, b = float(parts[0]), float(parts[1])
                        # Heuristic: if first > 40, it's likely latitude (France lat ~42-51)
                        if a > 40:
                            feat_lat, feat_lon = a, b
                        else:
                            feat_lon, feat_lat = a, b
                    break

        results.append({"properties": props, "lat": feat_lat, "lon": feat_lon, "geom_type": "Point (XML)"})

    return results


def _safe_float(val):
    """Safely convert a value to float, or return None."""
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


class AtmoHdfWfsProvider(OutdoorAirProvider):
    """
    Atmo Hauts-de-France via ArcGIS WFS (ind_hdf_3j).
    Endpoint public, pas d'authentification requise.

    The layer provides one point per commune with fields:
      lib_zone, code_zone, type_zone, x_wgs84, y_wgs84,
      lib_qual, code_qual, date_ech, date_dif,
      code_pm25, code_pm10, code_no2, code_o3, code_so2
    """

    name = "atmo_hdf_wfs"
    WFS_URL = "https://dservices8.arcgis.com/rxZzohbySMKHTNcy/arcgis/services/ind_hdf_3j/WFSServer"

    # Fields we want to extract from each feature
    EXTRACT_FIELDS = [
        "lib_zone", "code_zone", "type_zone",
        "lib_qual", "code_qual",
        "x_wgs84", "y_wgs84",
        "date_dif", "date_ech",
        "code_pm25", "code_pm10", "code_no2", "code_o3", "code_so2",
        "OBJECTID",
    ]

    def authenticate(self):
        return {"status": "ok", "method": "aucune (WFS public)"}

    def search_stations(self, lat, lon, radius_km=20, pollutants=None, geocoded_city=None, geocoded_postcode=None):
        """
        Fetch commune-level air quality data via WFS GetFeature + BBOX.
        Returns features sorted by relevance: exact commune match first, then nearest.
        """
        # ── Build BBOX ──
        delta_lat = radius_km / 111.0
        delta_lon = radius_km / (111.0 * math.cos(math.radians(lat)))
        bbox_str = f"{lon - delta_lon:.6f},{lat - delta_lat:.6f},{lon + delta_lon:.6f},{lat + delta_lat:.6f}"

        # ── Try GEOJSON output first (ArcGIS often supports it) ──
        raw_features = None
        response_format = None

        for fmt in ["GEOJSON", "application/json"]:
            params = {
                "service": "WFS",
                "version": "2.0.0",
                "request": "GetFeature",
                "typeNames": "ind_hdf_3j",
                "outputFormat": fmt,
                "BBOX": bbox_str,
            }
            url = f"{self.WFS_URL}?{urlencode(params)}"
            print(f"[Atmo HDF WFS] Trying outputFormat={fmt}")
            print(f"[Atmo HDF WFS] BBOX: {bbox_str}")
            print(f"[Atmo HDF WFS] URL: {url[:180]}")

            try:
                raw_bytes, content_type = _wfs_raw_fetch(url, timeout=20)
                print(f"[Atmo HDF WFS] Content-Type: {content_type}")
                print(f"[Atmo HDF WFS] Response first 500 chars: {raw_bytes[:500].decode('utf-8', errors='replace')}")

                if "json" in content_type.lower() or raw_bytes.lstrip()[:1] == b"{":
                    raw_features = _parse_wfs_geojson(raw_bytes)
                    response_format = "GeoJSON"
                    print(f"[Atmo HDF WFS] Parsed as GeoJSON: {len(raw_features)} features")
                    break
                elif b"<" in raw_bytes[:10]:
                    # XML/GML response — may be an error or actual data
                    if b"ExceptionReport" in raw_bytes[:500] or b"Exception" in raw_bytes[:500]:
                        print(f"[Atmo HDF WFS] outputFormat={fmt} → WFS exception, trying next...")
                        continue
                    raw_features = _parse_wfs_xml(raw_bytes)
                    response_format = "XML/GML"
                    print(f"[Atmo HDF WFS] Parsed as XML/GML: {len(raw_features)} features")
                    break
                else:
                    print(f"[Atmo HDF WFS] Unknown response format for outputFormat={fmt}")

            except RuntimeError as e:
                print(f"[Atmo HDF WFS] outputFormat={fmt} failed: {e}")
                continue

        # ── Fallback: no outputFormat (default XML/GML) ──
        if raw_features is None:
            params = {
                "service": "WFS",
                "version": "2.0.0",
                "request": "GetFeature",
                "typeNames": "ind_hdf_3j",
                "BBOX": bbox_str,
            }
            url = f"{self.WFS_URL}?{urlencode(params)}"
            print(f"[Atmo HDF WFS] Fallback: no outputFormat (default XML)")
            print(f"[Atmo HDF WFS] URL: {url[:180]}")

            try:
                raw_bytes, content_type = _wfs_raw_fetch(url, timeout=20)
                print(f"[Atmo HDF WFS] Content-Type: {content_type}")
                print(f"[Atmo HDF WFS] Response first 500 chars: {raw_bytes[:500].decode('utf-8', errors='replace')}")

                if raw_bytes.lstrip()[:1] == b"{":
                    raw_features = _parse_wfs_geojson(raw_bytes)
                    response_format = "GeoJSON"
                else:
                    raw_features = _parse_wfs_xml(raw_bytes)
                    response_format = "XML/GML"
                print(f"[Atmo HDF WFS] Parsed as {response_format}: {len(raw_features)} features")
            except Exception as e:
                print(f"[Atmo HDF WFS] Fallback also failed: {e}")
                raise RuntimeError(f"WFS GetFeature échoué (tous formats tentés): {e}")

        if not raw_features:
            return []

        # ── Normalize features ──
        stations = []
        for feat in raw_features:
            norm = self._normalize_feature(feat, lat, lon)
            if norm:
                stations.append(norm)

        print(f"[Atmo HDF WFS] Normalized: {len(stations)} commune points")

        # ── Commune matching ──
        # Priority 1: exact match on lib_zone (commune name) or code_zone (INSEE code)
        exact_match = None
        match_mode = "nearest"

        if geocoded_city:
            city_lower = geocoded_city.lower().strip()
            for s in stations:
                lib_zone = (s.get("lib_zone") or "").lower().strip()
                if lib_zone == city_lower or city_lower in lib_zone or lib_zone in city_lower:
                    exact_match = s
                    match_mode = "commune_name"
                    print(f"[Atmo HDF WFS] Exact match by commune name: {s.get('lib_zone')} == {geocoded_city}")
                    break

        if not exact_match and geocoded_postcode:
            # Try matching by code_zone (INSEE) — postcode ~= INSEE for most communes
            for s in stations:
                code_zone = str(s.get("code_zone") or "")
                if code_zone and geocoded_postcode[:5] == code_zone[:5]:
                    exact_match = s
                    match_mode = "code_zone"
                    print(f"[Atmo HDF WFS] Exact match by code_zone: {code_zone} ~ {geocoded_postcode}")
                    break

        # Priority 2: sort by distance
        stations.sort(key=lambda s: s.get("distance_km", 999))

        # If we have an exact match, put it first
        if exact_match:
            stations = [s for s in stations if s.get("id") != exact_match.get("id")]
            stations.insert(0, exact_match)
            exact_match["match_mode"] = match_mode

        # Filter to radius
        stations = [s for s in stations if s.get("distance_km", 999) <= radius_km]

        # Tag the first one as the recommended match
        if stations:
            if not stations[0].get("match_mode"):
                stations[0]["match_mode"] = "nearest"

        # Debug logging
        for s in stations[:5]:
            print(f"  - {s.get('lib_zone', '?')} (code={s.get('code_zone', '?')}) "
                  f"dist={s.get('distance_km')} km match={s.get('match_mode', '-')} "
                  f"qual={s.get('index_label', '?')} date={s.get('timestamp', '?')}")

        return stations

    def fetch_measurements(self, station_id, pollutants, date_from, date_to):
        """
        WFS features already contain index values (code_pm25, code_pm10, etc.).
        No separate measurement fetch needed — data comes with search results.
        """
        return []

    def _normalize_feature(self, feat, ref_lat, ref_lon):
        """
        Normalize a parsed WFS feature (from GeoJSON or XML) into our standard format.
        feat = {"properties": {...}, "lat": float|None, "lon": float|None, "geom_type": str}
        """
        try:
            props = feat.get("properties", {})
            feat_lat = feat.get("lat") or _safe_float(props.get("y_wgs84"))
            feat_lon = feat.get("lon") or _safe_float(props.get("x_wgs84"))

            if feat_lat is None or feat_lon is None:
                return None

            distance_km = _haversine_km(ref_lat, ref_lon, feat_lat, feat_lon)

            # Extract all target fields (case-insensitive)
            extracted = {}
            props_lower = {k.lower(): v for k, v in props.items()}
            for field in self.EXTRACT_FIELDS:
                extracted[field] = props_lower.get(field.lower())

            # Pollutant codes
            pollutants_available = []
            code_pm25 = extracted.get("code_pm25")
            code_pm10 = extracted.get("code_pm10")
            code_no2 = extracted.get("code_no2")
            code_o3 = extracted.get("code_o3")
            code_so2 = extracted.get("code_so2")
            if code_pm25 is not None:
                pollutants_available.append("pm25")
            if code_pm10 is not None:
                pollutants_available.append("pm10")
            if code_no2 is not None:
                pollutants_available.append("no2")

            lib_zone = extracted.get("lib_zone") or "?"
            code_zone = extracted.get("code_zone") or "?"
            lib_qual = extracted.get("lib_qual") or "?"
            code_qual = extracted.get("code_qual")
            date_ech = extracted.get("date_ech")
            date_dif = extracted.get("date_dif")

            feature_id = str(extracted.get("OBJECTID") or code_zone or f"{feat_lat:.4f}_{feat_lon:.4f}")

            return {
                "id": feature_id,
                "provider": "atmo_hdf_wfs",
                "name": str(lib_zone),
                "lat": feat_lat,
                "lon": feat_lon,
                "distance_km": round(distance_km, 2),
                "distance_m": round(distance_km * 1000),
                "station_type": "background",
                "station_type_label": "Indice QAI commune",
                "pollutants_available": pollutants_available if pollutants_available else ["pm25", "pm10"],
                "is_active": True,
                "source_name": "Atmo HDF (WFS)",
                # Commune-specific fields
                "lib_zone": str(lib_zone),
                "code_zone": str(code_zone),
                "type_zone": str(extracted.get("type_zone") or "commune"),
                "lib_qual": str(lib_qual),
                "code_qual": code_qual,
                "date_ech": str(date_ech) if date_ech else None,
                "date_dif": str(date_dif) if date_dif else None,
                "code_pm25": code_pm25,
                "code_pm10": code_pm10,
                "code_no2": code_no2,
                "code_o3": code_o3,
                "code_so2": code_so2,
                "index_value": _safe_float(code_qual) if code_qual else None,
                "index_label": str(lib_qual),
                "timestamp": str(date_ech) if date_ech else (str(date_dif) if date_dif else None),
                "response_format": feat.get("geom_type", "?"),
            }
        except Exception as e:
            print(f"[Atmo HDF WFS] Erreur normalisation feature: {e}")
            traceback.print_exc()
            return None


def _classify_station_type(type_raw):
    """Classify a station type string into a standardized category."""
    if not type_raw:
        return "unknown"
    t = str(type_raw).lower().strip()
    if any(k in t for k in ("fond urbain", "urban_background", "background", "fond")):
        return "background"
    if any(k in t for k in ("fond periurbain", "suburban")):
        return "suburban_background"
    if any(k in t for k in ("fond rural", "rural")):
        return "rural_background"
    if any(k in t for k in ("trafic", "traffic")):
        return "traffic"
    if any(k in t for k in ("industriel", "industrial")):
        return "industrial"
    return "unknown"


# ─── Airparif Provider (IDF only) ───────────────────────────────────

class AirparifProvider(OutdoorAirProvider):
    """
    Airparif API — données Île-de-France.
    Auth: API key dans X-Api-Key header.
    """

    name = "airparif"
    # Airparif open data via ArcGIS or direct API
    BASE_URL = "https://data-airparif-asso.opendata.arcgis.com/api/v2"
    # Alternative direct API
    API_URL = "https://api.airparif.asso.fr"

    def __init__(self, api_key=None):
        self.api_key = api_key
        self.auth_status = None
        self.auth_error = None

    def authenticate(self):
        """Validate the Airparif API key."""
        if not self.api_key:
            self.auth_status = "error"
            self.auth_error = "AIRPARIF_API_KEY requis"
            return {"status": "error", "error": self.auth_error}

        # Test the key with a simple request
        try:
            url = f"{self.API_URL}/indices/prevision/commune?insee=75101"
            headers = self._auth_headers()
            _http_get(url, headers=headers)
            self.auth_status = "ok"
            return {"status": "ok", "method": "api_key"}
        except RuntimeError as e:
            if "401" in str(e) or "403" in str(e):
                self.auth_status = "error"
                self.auth_error = f"Clé API Airparif invalide: {e}"
                return {"status": "error", "error": self.auth_error}
            else:
                # May be a different error — API key might still be valid
                self.auth_status = "ok"
                return {"status": "ok", "method": "api_key", "warning": str(e)}

    def _auth_headers(self):
        h = {"Accept": "application/json", "User-Agent": "Bioteos-CSV/1.0"}
        if self.api_key:
            h["X-Api-Key"] = self.api_key
        return h

    def search_stations(self, lat, lon, radius_km=50, pollutants=None):
        """Search Airparif stations near coordinates."""
        stations = []

        try:
            # Try Airparif direct API
            url = f"{self.API_URL}/stations"
            try:
                data = _http_get(url, headers=self._auth_headers())
                raw_stations = data if isinstance(data, list) else data.get("results", data.get("data", data.get("stations", [])))
                if isinstance(raw_stations, list):
                    for s in raw_stations:
                        norm = self._normalize_station(s, lat, lon)
                        if norm and norm["distance_km"] <= radius_km:
                            stations.append(norm)
            except RuntimeError as e:
                print(f"[Airparif] Endpoint /stations: {e}")

            # Fallback: try ArcGIS open data endpoint
            if not stations:
                arcgis_url = "https://data-airparif-asso.opendata.arcgis.com/api/records/1.0/search/?dataset=stations-horaires&rows=100"
                try:
                    data = _http_get(arcgis_url)
                    records = data.get("records", [])
                    for r in records:
                        fields = r.get("fields", {})
                        norm = self._normalize_station_arcgis(fields, lat, lon)
                        if norm and norm["distance_km"] <= radius_km:
                            stations.append(norm)
                except RuntimeError as e:
                    print(f"[Airparif] ArcGIS fallback: {e}")

        except Exception as e:
            print(f"[Airparif] Erreur recherche stations: {e}")
            traceback.print_exc()

        return sorted(stations, key=lambda s: s.get("distance_km", 999))

    def fetch_measurements(self, station_id, pollutants, date_from, date_to):
        """Fetch measurements from Airparif."""
        measurements = []
        for pollutant_key in pollutants:
            poll_config = OUTDOOR_POLLUTANTS.get(pollutant_key)
            if not poll_config:
                continue

            try:
                params = {
                    "station": station_id,
                    "polluant": poll_config["airparif_code"],
                    "date_debut": date_from[:10],
                    "date_fin": date_to[:10],
                }
                url = f"{self.API_URL}/mesures/horaires?{urlencode(params)}"
                data = _http_get(url, headers=self._auth_headers())
                raw = data if isinstance(data, list) else data.get("results", data.get("data", []))
                if isinstance(raw, list):
                    for item in raw:
                        m = self._normalize_measurement(item, pollutant_key)
                        if m:
                            measurements.append(m)
            except RuntimeError as e:
                print(f"[Airparif] Erreur mesures {pollutant_key}: {e}")

        return measurements

    def _normalize_station(self, raw, ref_lat=None, ref_lon=None):
        """Normalize Airparif station data."""
        try:
            lat = float(raw.get("latitude") or raw.get("lat") or 0)
            lon = float(raw.get("longitude") or raw.get("lon") or 0)
            if lat == 0 and lon == 0:
                return None

            distance_km = _haversine_km(ref_lat, ref_lon, lat, lon) if ref_lat else None

            pollutants = []
            params = raw.get("polluants") or raw.get("parametres") or []
            if isinstance(params, list):
                for p in params:
                    pname = str(p.get("code", p) if isinstance(p, dict) else p).upper()
                    if "PM2" in pname or "PM25" in pname:
                        pollutants.append("pm25")
                    elif "PM10" in pname:
                        pollutants.append("pm10")
                    elif "NO2" in pname:
                        pollutants.append("no2")

            type_raw = raw.get("type_implantation") or raw.get("type") or "unknown"
            station_type = _classify_station_type(type_raw)

            return {
                "id": str(raw.get("code_station") or raw.get("id") or ""),
                "provider": "airparif",
                "name": raw.get("nom") or raw.get("name") or raw.get("nom_station") or "Station Airparif",
                "lat": lat, "lon": lon,
                "distance_km": round(distance_km, 2) if distance_km else None,
                "distance_m": round(distance_km * 1000) if distance_km else None,
                "station_type": station_type,
                "station_type_label": station_type.replace("_", " ").title(),
                "pollutants_available": pollutants,
                "is_active": True,
                "source_name": "Airparif",
            }
        except Exception as e:
            print(f"[Airparif] Erreur normalisation: {e}")
            return None

    def _normalize_station_arcgis(self, fields, ref_lat, ref_lon):
        """Normalize ArcGIS record to station format."""
        try:
            lat = float(fields.get("latitude") or fields.get("y") or 0)
            lon = float(fields.get("longitude") or fields.get("x") or 0)
            if lat == 0 and lon == 0:
                return None
            distance_km = _haversine_km(ref_lat, ref_lon, lat, lon) if ref_lat else None
            return {
                "id": str(fields.get("code_station") or fields.get("id_station") or ""),
                "provider": "airparif",
                "name": fields.get("nom_station") or fields.get("nom") or "Station Airparif",
                "lat": lat, "lon": lon,
                "distance_km": round(distance_km, 2) if distance_km else None,
                "distance_m": round(distance_km * 1000) if distance_km else None,
                "station_type": _classify_station_type(fields.get("type_implantation", "")),
                "pollutants_available": [],
                "is_active": True,
                "source_name": "Airparif (Open Data)",
            }
        except Exception:
            return None

    def _normalize_measurement(self, raw, pollutant_key):
        try:
            dt = raw.get("date_heure") or raw.get("date") or raw.get("datetime")
            value = raw.get("valeur") or raw.get("value") or raw.get("concentration")
            if dt is None or value is None:
                return None
            poll_config = OUTDOOR_POLLUTANTS.get(pollutant_key, {})
            return {
                "measured_at": dt,
                "pollutant": pollutant_key,
                "value": round(float(value), 2),
                "unit": poll_config.get("unit", "µg/m³"),
                "granularity": "hourly",
                "quality_flag": "validated",
                "provider": "airparif",
            }
        except Exception:
            return None


# ─── OpenAQ Provider (Free fallback, international) ──────────────────

class OpenAQProvider(OutdoorAirProvider):
    """
    OpenAQ v3 API — données ouvertes de qualité de l'air.
    Fallback gratuit sans authentification.
    """

    name = "openaq"
    BASE_URL = "https://api.openaq.org/v3"

    def __init__(self, api_key=None):
        self.api_key = api_key
        self.headers = {"Accept": "application/json"}
        if api_key:
            self.headers["X-API-Key"] = api_key

    def authenticate(self):
        """OpenAQ ne nécessite pas d'authentification."""
        return {"status": "ok", "method": "aucune (API ouverte)"}

    def search_stations(self, lat, lon, radius_km=50, pollutants=None):
        """Search OpenAQ locations near coordinates."""
        radius_m = int(radius_km * 1000)
        params = {
            "coordinates": f"{lat},{lon}",
            "radius": radius_m,
            "limit": 50,
            "order_by": "distance",
            "countries_id": "78",  # France
        }
        url = f"{self.BASE_URL}/locations?{urlencode(params)}"

        try:
            data = _http_get(url, headers=self.headers)
        except Exception as e:
            print(f"[OpenAQ] Erreur recherche stations: {e}")
            return []

        results = data.get("results", [])
        stations = []
        for loc in results:
            station = self._normalize_station(loc, lat, lon)
            if station:
                if pollutants:
                    available = set(station.get("pollutants_available", []))
                    if not any(p in available for p in pollutants):
                        continue
                stations.append(station)

        return stations

    def fetch_measurements(self, station_id, pollutants, date_from, date_to):
        """Fetch hourly measurements from OpenAQ."""
        measurements = []

        for pollutant_key in pollutants:
            poll_config = OUTDOOR_POLLUTANTS.get(pollutant_key)
            if not poll_config:
                continue

            try:
                sensors_url = f"{self.BASE_URL}/locations/{station_id}/sensors"
                sensors_data = _http_get(sensors_url, headers=self.headers)
                sensor_results = sensors_data.get("results", [])

                target_sensor = None
                for s in sensor_results:
                    param = s.get("parameter", {})
                    if param.get("name", "").lower() == poll_config["openaq_param"]:
                        target_sensor = s
                        break

                if not target_sensor:
                    continue

                sensor_id = target_sensor["id"]
                current = datetime.fromisoformat(date_from.replace("Z", "+00:00"))
                end = datetime.fromisoformat(date_to.replace("Z", "+00:00"))

                while current < end:
                    chunk_end = min(current + timedelta(days=30), end)
                    params = {
                        "date_from": current.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "date_to": chunk_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "limit": 1000,
                    }
                    url = f"{self.BASE_URL}/sensors/{sensor_id}/measurements?{urlencode(params)}"
                    try:
                        data = _http_get(url, headers=self.headers)
                        for m in data.get("results", []):
                            normalized = self._normalize_measurement(m, pollutant_key)
                            if normalized:
                                measurements.append(normalized)
                    except Exception as e:
                        print(f"[OpenAQ] Erreur mesures {pollutant_key}: {e}")
                    current = chunk_end

            except Exception as e:
                print(f"[OpenAQ] Erreur récupération capteur {pollutant_key}: {e}")

        return measurements

    def _normalize_station(self, raw, ref_lat=None, ref_lon=None):
        try:
            coords = raw.get("coordinates", {})
            lat = coords.get("latitude")
            lon = coords.get("longitude")
            if lat is None or lon is None:
                return None

            sensors = raw.get("sensors", [])
            pollutants = []
            for s in sensors:
                param = s.get("parameter", {})
                pname = param.get("name", "").lower()
                if pname in ("pm25", "pm2.5"):
                    pollutants.append("pm25")
                elif pname == "pm10":
                    pollutants.append("pm10")
                elif pname == "no2":
                    pollutants.append("no2")

            distance_km = _haversine_km(ref_lat, ref_lon, lat, lon) if ref_lat else None

            return {
                "id": str(raw.get("id")),
                "provider": "openaq",
                "name": raw.get("name", "Station inconnue"),
                "lat": lat, "lon": lon,
                "distance_km": round(distance_km, 2) if distance_km else None,
                "distance_m": round(distance_km * 1000) if distance_km else None,
                "station_type": "unknown",
                "station_type_label": "Unknown",
                "pollutants_available": pollutants,
                "is_active": raw.get("isActive", True) if isinstance(raw.get("isActive"), bool) else True,
                "source_name": raw.get("provider", {}).get("name", "OpenAQ") if isinstance(raw.get("provider"), dict) else "OpenAQ",
            }
        except Exception as e:
            print(f"[OpenAQ] Erreur normalisation station: {e}")
            return None

    def _normalize_measurement(self, raw, pollutant_key):
        try:
            period = raw.get("period", {})
            dt = period.get("datetimeFrom", {}).get("utc") or raw.get("date", {}).get("utc")
            value = raw.get("value")
            if dt is None or value is None:
                return None
            poll_config = OUTDOOR_POLLUTANTS.get(pollutant_key, {})
            return {
                "measured_at": dt,
                "pollutant": pollutant_key,
                "value": round(float(value), 2),
                "unit": poll_config.get("unit", "µg/m³"),
                "granularity": "hourly",
                "quality_flag": "validated" if raw.get("flagInfo") is None else "provisional",
                "provider": "openaq",
            }
        except Exception:
            return None


# ─── Open-Meteo Provider (Free, no API key, CAMS data) ──────────────

class OpenMeteoProvider(OutdoorAirProvider):
    """
    Open-Meteo Air Quality API — données CAMS européennes gratuites.
    Résolution 11 km, pas de clé API, pas de rate limit strict.
    Fournit PM2.5, PM10, NO2, O3, SO2 en données horaires.
    Historique jusqu'à 92 jours.
    """

    name = "open_meteo"
    BASE_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

    # Mapping: our pollutant key → Open-Meteo variable name
    VARIABLE_MAP = {
        "pm25": "pm2_5",
        "pm10": "pm10",
        "no2": "nitrogen_dioxide",
        "o3": "ozone",
        "so2": "sulphur_dioxide",
    }

    def authenticate(self):
        return {"status": "ok", "method": "aucune (API ouverte, sans clé)"}

    def search_stations(self, lat, lon, radius_km=50, pollutants=None):
        """
        Open-Meteo ne fournit pas de stations physiques — il renvoie des données
        interpolées sur une grille CAMS. On crée une « station virtuelle » au point demandé.
        On fait un appel test pour vérifier la disponibilité.
        """
        test_vars = "pm2_5,pm10"
        url = (f"{self.BASE_URL}?latitude={lat:.4f}&longitude={lon:.4f}"
               f"&hourly={test_vars}&timezone=auto&forecast_days=1")

        try:
            data = _http_get(url, timeout=10)
            hourly = data.get("hourly", {})
            # Check we got actual data
            has_pm25 = any(v is not None for v in (hourly.get("pm2_5") or []))
            has_pm10 = any(v is not None for v in (hourly.get("pm10") or []))
        except Exception as e:
            print(f"[Open-Meteo] Test échoué: {e}")
            return []

        available = []
        if has_pm25:
            available.append("pm25")
        if has_pm10:
            available.append("pm10")
        # CAMS always has NO2, O3, SO2 at this resolution
        available.extend(["no2", "o3", "so2"])

        station = {
            "id": f"open_meteo_{lat:.4f}_{lon:.4f}",
            "provider": "open_meteo",
            "name": f"CAMS grille ({lat:.2f}, {lon:.2f})",
            "lat": lat,
            "lon": lon,
            "distance_km": 0.0,
            "distance_m": 0,
            "station_type": "background",
            "station_type_label": "Modèle CAMS (grille 11 km)",
            "pollutants_available": list(set(available)),
            "is_active": True,
            "source_name": "Open-Meteo (CAMS Europe)",
            "match_mode": "grid_interpolation",
            "resolution": "11 km",
        }

        return [station]

    def fetch_measurements(self, station_id, pollutants, date_from, date_to):
        """
        Récupère les données horaires Open-Meteo pour la période demandée.
        Open-Meteo supporte ~92 jours d'historique.
        """
        # Parse lat/lon from station_id (format: open_meteo_LAT_LON)
        parts = station_id.replace("open_meteo_", "").split("_")
        if len(parts) >= 2:
            lat = float(parts[0])
            lon = float(parts[1])
        else:
            print(f"[Open-Meteo] ID station invalide: {station_id}")
            return []

        # Build variable list
        om_vars = []
        for pkey in pollutants:
            om_var = self.VARIABLE_MAP.get(pkey)
            if om_var:
                om_vars.append(om_var)
        if not om_vars:
            return []

        # Open-Meteo supports max ~92 days of past data
        try:
            d_from = datetime.fromisoformat(date_from.replace("Z", "+00:00"))
            d_to = datetime.fromisoformat(date_to.replace("Z", "+00:00"))
        except Exception:
            d_from = datetime.now(timezone.utc) - timedelta(days=90)
            d_to = datetime.now(timezone.utc)

        # Clamp to 92 days max
        max_history = datetime.now(timezone.utc) - timedelta(days=92)
        if d_from.tzinfo is None:
            d_from = d_from.replace(tzinfo=timezone.utc)
        if d_to.tzinfo is None:
            d_to = d_to.replace(tzinfo=timezone.utc)
        if d_from < max_history:
            d_from = max_history

        start_str = d_from.strftime("%Y-%m-%d")
        end_str = d_to.strftime("%Y-%m-%d")

        url = (f"{self.BASE_URL}?latitude={lat:.4f}&longitude={lon:.4f}"
               f"&hourly={','.join(om_vars)}&timezone=auto"
               f"&start_date={start_str}&end_date={end_str}")

        print(f"[Open-Meteo] Fetch: {url[:200]}")

        try:
            data = _http_get(url, timeout=20)
        except Exception as e:
            print(f"[Open-Meteo] Erreur fetch: {e}")
            return []

        hourly = data.get("hourly", {})
        times = hourly.get("time", [])
        if not times:
            return []

        # Reverse map: om_var → our pollutant key
        rev_map = {v: k for k, v in self.VARIABLE_MAP.items()}

        measurements = []
        for om_var in om_vars:
            pkey = rev_map.get(om_var)
            if not pkey:
                continue
            values = hourly.get(om_var, [])
            poll_config = OUTDOOR_POLLUTANTS.get(pkey, {})

            for i, t in enumerate(times):
                if i >= len(values) or values[i] is None:
                    continue
                measurements.append({
                    "measured_at": t if "T" in str(t) else f"{t}:00",
                    "pollutant": pkey,
                    "value": round(float(values[i]), 2),
                    "unit": poll_config.get("unit", "µg/m³"),
                    "granularity": "hourly",
                    "quality_flag": "model",
                    "provider": "open_meteo",
                })

        print(f"[Open-Meteo] {len(measurements)} mesures récupérées")
        return measurements


# ═══════════════════════════════════════════════════════════════════════
# 4. SELECTION DE LA MEILLEURE SOURCE
# ═══════════════════════════════════════════════════════════════════════

def select_best_outdoor_source(building_lat, building_lon, candidates, pollutants=None, max_distance_km=50):
    """
    Sélectionne la meilleure station parmi les candidates.
    Pondération : Distance 40%, Type 30%, Polluants 20%, Activité 10%
    """
    if not candidates:
        return None
    if pollutants is None:
        pollutants = ["pm25", "pm10"]

    scored = []
    for station in candidates:
        dist_km = station.get("distance_km")
        if dist_km is None:
            dist_km = _haversine_km(building_lat, building_lon, station.get("lat", 0), station.get("lon", 0))
            station["distance_km"] = round(dist_km, 2)
            station["distance_m"] = round(dist_km * 1000)

        if dist_km > max_distance_km:
            continue

        score_distance = max(0, 1 - (dist_km / max_distance_km))
        stype = station.get("station_type", "unknown")
        type_penalty = STATION_TYPE_SCORES.get(stype, STATION_TYPE_SCORES.get("unknown", 3))
        score_type = max(0, 1 - (type_penalty - 1) / 5)

        available = set(station.get("pollutants_available", []))
        if pollutants:
            matches = sum(1 for p in pollutants if p in available)
            score_pollutants = matches / len(pollutants)
        else:
            score_pollutants = 1 if available else 0.5

        score_active = 1.0 if station.get("is_active", True) else 0.3

        total_score = 0.40 * score_distance + 0.30 * score_type + 0.20 * score_pollutants + 0.10 * score_active

        reasons = []
        if score_distance > 0.8:
            reasons.append(f"très proche ({dist_km:.1f} km)")
        elif score_distance > 0.5:
            reasons.append(f"distance acceptable ({dist_km:.1f} km)")
        else:
            reasons.append(f"éloignée ({dist_km:.1f} km)")

        if stype in ("background", "urban_background", "fond", "fond urbain"):
            reasons.append("station de fond urbain")
        elif stype in ("traffic", "trafic"):
            reasons.append("station trafic (moins pertinente)")

        if score_pollutants == 1:
            reasons.append("tous les polluants disponibles")
        elif score_pollutants > 0:
            reasons.append(f"{int(score_pollutants * len(pollutants))}/{len(pollutants)} polluants")

        scored.append({
            **station,
            "selection_score": round(total_score, 3),
            "score_details": {
                "distance": round(score_distance, 3),
                "type": round(score_type, 3),
                "pollutants": round(score_pollutants, 3),
                "active": round(score_active, 3),
            },
            "selection_reason": " · ".join(reasons),
        })

    if not scored:
        return None

    scored.sort(key=lambda s: s["selection_score"], reverse=True)
    best = scored[0]
    best["alternatives"] = scored[1:5]
    best["selected_at"] = _now_iso()
    return best


# ═══════════════════════════════════════════════════════════════════════
# 5. PROVIDER FACTORY
# ═══════════════════════════════════════════════════════════════════════

def get_provider(provider_name, creds=None):
    """Instantiate the appropriate provider with credentials."""
    creds = creds or get_env_credentials()

    if provider_name == "open_meteo":
        return OpenMeteoProvider()
    elif provider_name == "atmo_hdf_wfs":
        return AtmoHdfWfsProvider()
    elif provider_name == "airparif":
        return AirparifProvider(api_key=creds.get("airparif_api_key", ""))
    elif provider_name == "openaq":
        return OpenAQProvider()
    else:
        # Default: Open-Meteo (zero config, always works)
        return OpenMeteoProvider()


# ═══════════════════════════════════════════════════════════════════════
# 6. FETCH OUTDOOR DATA
# ═══════════════════════════════════════════════════════════════════════

def fetch_outdoor_data(site_id, config=None):
    """
    Orchestrateur : récupère les données extérieures pour un site configuré.
    """
    if config is None:
        config = load_outdoor_config()

    site_config = config.get("sites", {}).get(site_id)
    if not site_config:
        return {"error": f"Site {site_id} non configuré", "status": "not_configured"}

    source = site_config.get("outdoor_source")
    if not source or not source.get("is_active"):
        return {"error": "Aucune source extérieure active", "status": "no_source"}

    date_range = site_config.get("data_date_range", {})
    date_from = date_range.get("min", (datetime.now() - timedelta(days=90)).isoformat())
    date_to = date_range.get("max", datetime.now().isoformat())

    provider_name = source.get("provider", "openaq")
    creds = get_env_credentials()
    provider = get_provider(provider_name, creds)

    pollutants = ["pm25", "pm10"]
    if source.get("pollutants_available"):
        pollutants = [p for p in pollutants if p in source["pollutants_available"]]

    try:
        measurements = provider.fetch_measurements(
            station_id=source["id"],
            pollutants=pollutants,
            date_from=date_from,
            date_to=date_to,
        )
    except Exception as e:
        return {"error": f"Erreur récupération mesures: {e}", "status": "fetch_error"}

    cache = load_outdoor_measurements()
    cache_key = f"{site_id}_{source['id']}"
    cache["measurements"][cache_key] = {
        "site_id": site_id,
        "source_id": source["id"],
        "source_name": source.get("name"),
        "provider": provider_name,
        "pollutants": pollutants,
        "date_range": {"from": date_from, "to": date_to},
        "count": len(measurements),
        "data": measurements,
        "fetched_at": _now_iso(),
    }
    save_outdoor_measurements(cache)

    return {
        "status": "ok",
        "site_id": site_id,
        "source": source,
        "measurements_count": len(measurements),
        "pollutants": pollutants,
        "date_range": {"from": date_from, "to": date_to},
    }


# ═══════════════════════════════════════════════════════════════════════
# 7. COMPARISON
# ═══════════════════════════════════════════════════════════════════════

def compare_indoor_outdoor(site_id, indoor_data, options=None):
    """Compare les données intérieures et extérieures."""
    options = options or {}
    granularity = options.get("granularity", "hourly")

    config = load_outdoor_config()
    site_config = config.get("sites", {}).get(site_id)
    if not site_config:
        return {"error": "Site non configuré", "status": "not_configured"}

    source = site_config.get("outdoor_source")
    if not source:
        return {"error": "Aucune source extérieure", "status": "no_source"}

    cache = load_outdoor_measurements()
    cache_key = f"{site_id}_{source['id']}"
    cached = cache.get("measurements", {}).get(cache_key)
    if not cached or not cached.get("data"):
        return {"error": "Aucune donnée extérieure en cache. Lancez d'abord la récupération.", "status": "no_data"}

    outdoor_data = cached["data"]
    pollutants_to_compare = options.get("pollutants", ["pm25", "pm10"])

    comparisons = {}
    timeseries = {}

    for pollutant_key in pollutants_to_compare:
        poll_config = OUTDOOR_POLLUTANTS.get(pollutant_key)
        if not poll_config:
            continue

        indoor_sensor = poll_config.get("indoor_sensor")
        if not indoor_sensor:
            continue

        indoor_ts = indoor_data.get(indoor_sensor, [])
        if not indoor_ts:
            comparisons[pollutant_key] = {"status": "no_indoor_data", "pollutant": pollutant_key, "label": poll_config["label"]}
            continue

        outdoor_ts = [m for m in outdoor_data if m.get("pollutant") == pollutant_key]
        if not outdoor_ts:
            comparisons[pollutant_key] = {"status": "no_outdoor_data", "pollutant": pollutant_key, "label": poll_config["label"]}
            continue

        indoor_hourly = _bucket_timeseries(indoor_ts, key_t="t", key_v="v", granularity=granularity)
        outdoor_hourly = _bucket_timeseries(outdoor_ts, key_t="measured_at", key_v="value", granularity=granularity)

        common_keys = set(indoor_hourly.keys()) & set(outdoor_hourly.keys())
        if not common_keys:
            comparisons[pollutant_key] = {
                "status": "no_overlap", "pollutant": pollutant_key, "label": poll_config["label"],
                "indoor_range": _ts_range(indoor_hourly), "outdoor_range": _ts_range(outdoor_hourly),
            }
            continue

        sorted_keys = sorted(common_keys)
        indoor_values = [indoor_hourly[k] for k in sorted_keys]
        outdoor_values = [outdoor_hourly[k] for k in sorted_keys]

        indoor_avg = sum(indoor_values) / len(indoor_values)
        outdoor_avg = sum(outdoor_values) / len(outdoor_values)
        indoor_max = max(indoor_values)
        outdoor_max = max(outdoor_values)
        indoor_min = min(indoor_values)
        outdoor_min = min(outdoor_values)

        indoor_sorted = sorted(indoor_values)
        outdoor_sorted = sorted(outdoor_values)
        indoor_p90 = indoor_sorted[int(len(indoor_sorted) * 0.9)]
        outdoor_p90 = outdoor_sorted[int(len(outdoor_sorted) * 0.9)]

        delta = round(indoor_avg - outdoor_avg, 2)
        ratio = round(indoor_avg / outdoor_avg, 2) if outdoor_avg > 0 else None

        if indoor_avg < outdoor_avg:
            assessment = "protege"
            assessment_label = "Le bâtiment protège des polluants extérieurs"
        elif abs(delta) < outdoor_avg * 0.1:
            assessment = "neutre"
            assessment_label = "Niveaux similaires intérieur/extérieur"
        else:
            assessment = "source_interne"
            assessment_label = "Sources internes détectées (niveaux intérieurs supérieurs)"

        comparisons[pollutant_key] = {
            "status": "ok", "pollutant": pollutant_key, "label": poll_config["label"],
            "unit": poll_config["unit"], "data_points": len(sorted_keys),
            "period": {"start": sorted_keys[0], "end": sorted_keys[-1]},
            "indoor": {"avg": round(indoor_avg, 2), "min": round(indoor_min, 2), "max": round(indoor_max, 2), "p90": round(indoor_p90, 2)},
            "outdoor": {"avg": round(outdoor_avg, 2), "min": round(outdoor_min, 2), "max": round(outdoor_max, 2), "p90": round(outdoor_p90, 2)},
            "delta": delta, "ratio": ratio, "assessment": assessment, "assessment_label": assessment_label,
        }

        step = max(1, len(sorted_keys) // 500)
        timeseries[pollutant_key] = [
            {"t": sorted_keys[i], "indoor": round(indoor_values[i], 2), "outdoor": round(outdoor_values[i], 2)}
            for i in range(0, len(sorted_keys), step)
        ]

    result = {
        "site_id": site_id,
        "source": {"id": source["id"], "name": source.get("name"), "provider": source.get("provider"), "distance_m": source.get("distance_m"), "station_type": source.get("station_type")},
        "comparisons": comparisons, "timeseries": timeseries, "computed_at": _now_iso(),
        "data_quality": {"outdoor_provider": source.get("provider"), "outdoor_count": len(outdoor_data), "common_hours": sum(c.get("data_points", 0) for c in comparisons.values() if c.get("status") == "ok")},
    }

    comp_store = load_outdoor_comparisons()
    comp_store["comparisons"] = [c for c in comp_store.get("comparisons", []) if c.get("site_id") != site_id]
    comp_store["comparisons"].append(result)
    save_outdoor_comparisons(comp_store)

    return result


# ─── Temporal alignment helpers ──────────────────────────────────────

def _bucket_timeseries(data, key_t="t", key_v="v", granularity="hourly"):
    """Bucket a timeseries into hourly or daily averages."""
    buckets = {}
    for point in data:
        try:
            ts = point.get(key_t)
            val = point.get(key_v)
            if ts is None or val is None:
                continue
            val = float(val)

            if isinstance(ts, str):
                ts_clean = ts.replace("Z", "+00:00")
                if "+" not in ts_clean and "-" not in ts_clean[10:]:
                    ts_clean += "+00:00"
                try:
                    dt = datetime.fromisoformat(ts_clean)
                except ValueError:
                    dt = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")
                    dt = dt.replace(tzinfo=timezone.utc)
            else:
                continue

            if granularity == "hourly":
                bucket_key = dt.strftime("%Y-%m-%dT%H:00")
            else:
                bucket_key = dt.strftime("%Y-%m-%d")

            if bucket_key not in buckets:
                buckets[bucket_key] = []
            buckets[bucket_key].append(val)

        except (ValueError, TypeError, KeyError):
            continue

    return {k: round(sum(v) / len(v), 2) for k, v in buckets.items() if v}


def _ts_range(bucketed):
    if not bucketed:
        return {"start": None, "end": None}
    keys = sorted(bucketed.keys())
    return {"start": keys[0], "end": keys[-1]}


# ═══════════════════════════════════════════════════════════════════════
# 8. ORCHESTRATION — SETUP WITH FULL DIAGNOSTIC
# ═══════════════════════════════════════════════════════════════════════

def setup_outdoor_for_site(site_id, address, postcode=None, city=None, api_keys=None):
    """
    Workflow complet avec diagnostic détaillé à chaque étape.
    Returns dict with full diagnostic including auth status, provider selection, etc.
    NEVER falls back silently — all errors are explicit.
    """
    creds = get_env_credentials()
    # Merge any passed api_keys into creds
    if api_keys:
        if api_keys.get("airparif"):
            creds["airparif_api_key"] = api_keys["airparif"]

    result = {
        "site_id": site_id,
        "status": "pending",
        "diagnostic": {
            "geocoding": {"status": "pending"},
            "region": {"status": "pending"},
            "provider_selected": {"status": "pending"},
            "auth": {"status": "pending"},
            "station_search": {"status": "pending"},
            "source_selection": {"status": "pending"},
            "credentials_detected": {
                "airparif_api_key": bool(creds.get("airparif_api_key")),
            },
        },
        "steps": {},
    }

    # ── Step 1: Geocode ──
    try:
        geo = geocode_address(address, postcode=postcode, city=city)
    except Exception as e:
        geo = {"status": "error", "error": str(e)}

    result["steps"]["geocoding"] = geo
    result["diagnostic"]["geocoding"] = {
        "status": geo.get("status", "error"),
        "label": geo.get("label"),
        "lat": geo.get("lat"),
        "lon": geo.get("lon"),
        "confidence": geo.get("confidence"),
        "error": geo.get("error"),
    }

    if geo.get("status") != "ok":
        result["status"] = "geocoding_failed"
        result["error"] = geo.get("error", "Échec du géocodage")
        return result

    lat, lon = geo["lat"], geo["lon"]

    # ── Step 2: Detect region ──
    dept = geo.get("department", "").split(" ")[0] if geo.get("department") else None
    region = detect_region(lat, lon, department_code=dept)
    result["steps"]["region"] = region
    result["diagnostic"]["region"] = {
        "status": "ok",
        "is_idf": region["is_idf"],
        "region_name": region["region"],
        "department": region["department"],
        "recommended_provider": region["recommended_provider"],
    }

    # ── Step 3: Select provider based on region ──
    provider_name = region["recommended_provider"]  # "open_meteo" (always)
    enhanced_name = region.get("enhanced_provider", "")
    result["diagnostic"]["provider_selected"] = {
        "status": "ok",
        "name": provider_name,
        "enhanced": enhanced_name,
        "reason": f"Open-Meteo (CAMS, zéro config)" + (f" + {enhanced_name} disponible" if enhanced_name else ""),
    }

    # ── Step 4: Authenticate ──
    provider = get_provider(provider_name, creds)
    auth_result = provider.authenticate()
    result["diagnostic"]["auth"] = {
        "status": auth_result.get("status"),
        "provider": provider_name,
        "method": auth_result.get("method", ""),
        "error": auth_result.get("error"),
    }

    auth_ok = auth_result.get("status") == "ok"

    # ── Step 5: Search stations ──
    candidates = []
    search_errors = []

    geocoded_city = geo.get("city", "")
    geocoded_postcode = geo.get("postcode", "")

    # Primary: Open-Meteo (always works, zero config)
    if auth_ok:
        try:
            candidates = provider.search_stations(lat, lon, radius_km=20, pollutants=["pm25", "pm10"])
            print(f"[outdoor] {provider_name}: {len(candidates)} sources trouvées")
        except Exception as e:
            search_errors.append(f"{provider_name}: {e}")
            print(f"[outdoor] Erreur {provider_name}: {e}")

    # Supplementary: enhanced provider (Atmo/Airparif) if available
    enhanced_candidates = []
    if enhanced_name:
        try:
            enhanced_prov = get_provider(enhanced_name, creds)
            enhanced_auth = enhanced_prov.authenticate()
            if enhanced_auth.get("status") == "ok":
                extra_kwargs = {}
                if enhanced_name == "atmo_hdf_wfs":
                    extra_kwargs = {"geocoded_city": geocoded_city, "geocoded_postcode": geocoded_postcode}
                enhanced_candidates = enhanced_prov.search_stations(lat, lon, radius_km=20, pollutants=["pm25", "pm10"], **extra_kwargs)
                print(f"[outdoor] {enhanced_name}: {len(enhanced_candidates)} stations trouvées")
        except Exception as e:
            search_errors.append(f"{enhanced_name}: {e}")
            print(f"[outdoor] Erreur {enhanced_name}: {e}")

    # Also try OpenAQ as supplementary source (free, no auth)
    openaq_candidates = []
    try:
        openaq = OpenAQProvider()
        openaq_candidates = openaq.search_stations(lat, lon, radius_km=50, pollutants=["pm25", "pm10"])
        print(f"[outdoor] OpenAQ: {len(openaq_candidates)} stations trouvées")
    except Exception as e:
        search_errors.append(f"openaq: {e}")
        print(f"[outdoor] Erreur OpenAQ: {e}")

    # Combine: Open-Meteo first (always available), then enhanced, then OpenAQ
    all_candidates = candidates + enhanced_candidates + openaq_candidates

    result["steps"]["station_search"] = {
        "candidates_found": len(all_candidates),
        "from_main_provider": len(candidates),
        "from_enhanced": len(enhanced_candidates),
        "from_openaq": len(openaq_candidates),
        "search_errors": search_errors,
        "radius_km": 50,
    }
    result["diagnostic"]["station_search"] = {
        "status": "ok" if all_candidates else "no_stations",
        "main_provider": provider_name,
        "main_provider_count": len(candidates),
        "enhanced_provider": enhanced_name,
        "enhanced_count": len(enhanced_candidates),
        "openaq_count": len(openaq_candidates),
        "total": len(all_candidates),
        "radius_km": 50,
        "errors": search_errors,
        "error": f"Aucune station trouvée dans un rayon de 50 km" if not all_candidates else None,
    }

    if not all_candidates:
        result["status"] = "no_stations_found"
        result["error"] = f"Aucune station trouvée (rayon 50 km). Erreurs: {'; '.join(search_errors) if search_errors else 'aucune erreur technique'}"
        _save_site_config(site_id, geo, region, None, creds)
        return result

    # ── Step 6: Select best source ──
    best = select_best_outdoor_source(lat, lon, all_candidates, pollutants=["pm25", "pm10"])

    result["diagnostic"]["source_selection"] = {
        "status": "ok" if best else "no_suitable",
        "selected_name": best.get("name") if best else None,
        "selected_provider": best.get("provider") if best else None,
        "score": best.get("selection_score") if best else None,
        "distance_km": best.get("distance_km") if best else None,
        "distance_m": best.get("distance_m") if best else None,
        "pollutants": best.get("pollutants_available") if best else [],
        "reason": best.get("selection_reason") if best else None,
        "alternatives_count": len(best.get("alternatives", [])) if best else 0,
        "error": "Aucune source adaptée" if not best else None,
        # WFS-specific: commune match info
        "match_mode": best.get("match_mode") if best else None,
        "lib_zone": best.get("lib_zone") if best else None,
        "code_zone": best.get("code_zone") if best else None,
        "lib_qual": best.get("lib_qual") if best else None,
        "code_qual": best.get("code_qual") if best else None,
        "date_ech": best.get("date_ech") if best else None,
        "code_pm25": best.get("code_pm25") if best else None,
        "code_pm10": best.get("code_pm10") if best else None,
        "code_no2": best.get("code_no2") if best else None,
        "code_o3": best.get("code_o3") if best else None,
        "code_so2": best.get("code_so2") if best else None,
        "timestamp": best.get("timestamp") if best else None,
    }

    if not best:
        result["status"] = "no_suitable_source"
        result["error"] = "Aucune source adaptée trouvée parmi les candidats"
        _save_site_config(site_id, geo, region, None, creds)
        return result

    # ── Save config ──
    _save_site_config(site_id, geo, region, best, creds)

    result["status"] = "ok"
    result["source"] = {
        "name": best.get("name"),
        "provider": best.get("provider"),
        "distance_km": best.get("distance_km"),
        "distance_m": best.get("distance_m"),
        "station_type": best.get("station_type"),
        "pollutants": best.get("pollutants_available"),
        "selection_reason": best.get("selection_reason"),
        "score": best.get("selection_score"),
        # WFS-specific
        "match_mode": best.get("match_mode"),
        "lib_zone": best.get("lib_zone"),
        "code_zone": best.get("code_zone"),
        "lib_qual": best.get("lib_qual"),
        "code_qual": best.get("code_qual"),
        "date_ech": best.get("date_ech"),
        "code_pm25": best.get("code_pm25"),
        "code_pm10": best.get("code_pm10"),
        "code_no2": best.get("code_no2"),
        "code_o3": best.get("code_o3"),
        "code_so2": best.get("code_so2"),
        "timestamp": best.get("timestamp"),
    }
    result["geocoding"] = {
        "lat": lat, "lon": lon,
        "label": geo.get("label"),
        "confidence": geo.get("confidence"),
    }

    return result


def _save_site_config(site_id, geo, region, source, creds):
    """Save site outdoor configuration."""
    config = load_outdoor_config()
    if "sites" not in config:
        config["sites"] = {}

    site = config["sites"].get(site_id, {})
    site["address"] = geo.get("label", "")
    site["geocoding"] = {
        "lat": geo["lat"], "lon": geo["lon"],
        "score": geo.get("score"), "confidence": geo.get("confidence"),
        "label": geo.get("label"), "postcode": geo.get("postcode"),
        "city": geo.get("city"), "department": geo.get("department"),
        "geocoded_at": geo.get("geocoded_at"),
    }
    site["region"] = region
    if source:
        site["outdoor_source"] = {
            "id": source["id"], "provider": source.get("provider"),
            "name": source.get("name"), "station_type": source.get("station_type"),
            "lat": source.get("lat"), "lon": source.get("lon"),
            "distance_km": source.get("distance_km"), "distance_m": source.get("distance_m"),
            "pollutants_available": source.get("pollutants_available", []),
            "selection_score": source.get("selection_score"),
            "selection_reason": source.get("selection_reason"),
            "alternatives": source.get("alternatives", [])[:3],
            "is_active": True,
            "selected_at": source.get("selected_at"),
            # WFS-specific fields
            "match_mode": source.get("match_mode"),
            "lib_zone": source.get("lib_zone"),
            "code_zone": source.get("code_zone"),
            "lib_qual": source.get("lib_qual"),
            "code_qual": source.get("code_qual"),
            "date_ech": source.get("date_ech"),
            "code_pm25": source.get("code_pm25"),
            "code_pm10": source.get("code_pm10"),
            "code_no2": source.get("code_no2"),
            "code_o3": source.get("code_o3"),
            "code_so2": source.get("code_so2"),
            "timestamp": source.get("timestamp"),
        }

    config["sites"][site_id] = site
    # Never store secrets in config file
    save_outdoor_config(config)
