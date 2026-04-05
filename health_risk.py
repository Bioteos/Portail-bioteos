"""
health_risk.py — Module Risque Sanitaire pour Bioteos CSV

Intègre les données épidémiologiques de Santé Publique France (Odissé)
et corrèle avec les niveaux de CO2 intérieur pour générer des alertes
de risque de contamination.

Sources :
  - Odissé (Santé Publique France) — données de surveillance épidémiologique
    API : https://odisse.santepubliquefrance.fr/api/explore/v2.1/
  - Données intérieures CO2 du DATA_STORE local

Pathologies surveillées :
  - Grippe (influenza)
  - COVID-19
  - Bronchiolite
  - Gastro-entérite
  - Infections respiratoires aiguës (IRA)
"""

import json
import os
import traceback
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from urllib.parse import urlencode, quote
from urllib.error import URLError, HTTPError

# ─── Configuration ───────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
HEALTH_RISK_FILE = os.path.join(DATA_DIR, "health_risk_data.json")
HEALTH_RISK_CONFIG_FILE = os.path.join(DATA_DIR, "health_risk_config.json")

# Odissé API (OpenDataSoft Explore v2.1)
ODISSE_BASE_URL = "https://odisse.santepubliquefrance.fr/api/explore/v2.1"

# ─── Datasets Odissé ────────────────────────────────────────────────

ODISSE_DATASETS = {
    "grippe_urgences_dep": {
        "id": "grippe-passages-aux-urgences-et-actes-sos-medecins-departement",
        "label": "Grippe — Urgences & SOS Médecins (départemental)",
        "pathology": "grippe",
        "description": "Passages aux urgences et actes SOS Médecins pour syndrome grippal, par département",
        "date_field": "date",
        "dep_field": "dep",
        "indicator_fields": ["nbre_pass_tot", "nbre_pass_grippe", "nbre_acte_tot", "nbre_acte_grippe"],
        "rate_field": "nbre_pass_grippe",
        "total_field": "nbre_pass_tot",
    },
    "grippe_urgences_nat": {
        "id": "grippe-passages-aux-urgences-et-actes-sos-medecins-france",
        "label": "Grippe — Urgences & SOS Médecins (national)",
        "pathology": "grippe",
        "description": "Données nationales syndrome grippal",
        "date_field": "date",
        "dep_field": None,
        "indicator_fields": ["nbre_pass_tot", "nbre_pass_grippe"],
        "rate_field": "nbre_pass_grippe",
        "total_field": "nbre_pass_tot",
    },
    "covid_urgences": {
        "id": "covid-19-passages-aux-urgences-et-actes-sos-medecins-france",
        "label": "COVID-19 — Urgences & SOS Médecins",
        "pathology": "covid",
        "description": "Passages aux urgences pour suspicion COVID-19",
        "date_field": "date",
        "dep_field": None,
        "indicator_fields": ["nbre_pass_tot", "nbre_pass_covid"],
        "rate_field": "nbre_pass_covid",
        "total_field": "nbre_pass_tot",
    },
    "covid_indicateurs_dep": {
        "id": "covid-19-synthese-des-indicateurs-de-suivi-de-la-pandemie-dep",
        "label": "COVID-19 — Indicateurs départementaux",
        "pathology": "covid",
        "description": "Synthèse des indicateurs de suivi COVID par département",
        "date_field": "date",
        "dep_field": "dep",
        "indicator_fields": ["taux_incidence", "taux_positivite", "taux_occupation_sae"],
        "rate_field": "taux_incidence",
        "total_field": None,
    },
    "surveillance_eaux": {
        "id": "sum-eau-indicateurs",
        "label": "Surveillance eaux usées (SUM'EAU)",
        "pathology": "multi",
        "description": "Indicateurs de surveillance des eaux usées (SARS-CoV-2, grippe, etc.)",
        "date_field": "semaine",
        "dep_field": None,
        "indicator_fields": ["indicateur", "valeur"],
        "rate_field": "valeur",
        "total_field": None,
    },
}

# Mapping département -> région (codes INSEE)
# On stocke uniquement les métropolitains pour le risque sanitaire local
DEP_TO_REGION = {
    "01": "ARA", "03": "ARA", "07": "ARA", "15": "ARA", "26": "ARA",
    "38": "ARA", "42": "ARA", "43": "ARA", "63": "ARA", "69": "ARA", "73": "ARA", "74": "ARA",
    "21": "BFC", "25": "BFC", "39": "BFC", "58": "BFC", "70": "BFC", "71": "BFC", "89": "BFC", "90": "BFC",
    "22": "BRE", "29": "BRE", "35": "BRE", "56": "BRE",
    "18": "CVL", "28": "CVL", "36": "CVL", "37": "CVL", "41": "CVL", "45": "CVL",
    "08": "GES", "10": "GES", "51": "GES", "52": "GES", "54": "GES", "55": "GES", "57": "GES", "67": "GES", "68": "GES", "88": "GES",
    "02": "HDF", "59": "HDF", "60": "HDF", "62": "HDF", "80": "HDF",
    "75": "IDF", "77": "IDF", "78": "IDF", "91": "IDF", "92": "IDF", "93": "IDF", "94": "IDF", "95": "IDF",
    "14": "NOR", "27": "NOR", "50": "NOR", "61": "NOR", "76": "NOR",
    "16": "NAQ", "17": "NAQ", "19": "NAQ", "23": "NAQ", "24": "NAQ", "33": "NAQ", "40": "NAQ", "47": "NAQ", "64": "NAQ", "79": "NAQ", "86": "NAQ", "87": "NAQ",
    "09": "OCC", "11": "OCC", "12": "OCC", "30": "OCC", "31": "OCC", "32": "OCC", "34": "OCC", "46": "OCC", "48": "OCC", "65": "OCC", "66": "OCC", "81": "OCC", "82": "OCC",
    "44": "PDL", "49": "PDL", "53": "PDL", "72": "PDL", "85": "PDL",
    "04": "PAC", "05": "PAC", "06": "PAC", "13": "PAC", "83": "PAC", "84": "PAC",
    "2A": "COR", "2B": "COR",
}

REGION_LABELS = {
    "ARA": "Auvergne-Rhône-Alpes", "BFC": "Bourgogne-Franche-Comté",
    "BRE": "Bretagne", "CVL": "Centre-Val de Loire",
    "GES": "Grand Est", "HDF": "Hauts-de-France",
    "IDF": "Île-de-France", "NOR": "Normandie",
    "NAQ": "Nouvelle-Aquitaine", "OCC": "Occitanie",
    "PDL": "Pays de la Loire", "PAC": "Provence-Alpes-Côte d'Azur",
    "COR": "Corse",
}

# ─── Seuils de risque ────────────────────────────────────────────────

# Niveaux de risque épidémiologique basés sur les passages aux urgences
RISK_THRESHOLDS = {
    "grippe": {
        # % de passages aux urgences pour syndrome grippal
        "low": 2.0,        # < 2% = risque faible
        "moderate": 5.0,   # 2-5% = risque modéré
        "high": 10.0,      # 5-10% = risque élevé
        "critical": 15.0,  # > 15% = risque critique
    },
    "covid": {
        # Taux d'incidence pour 100 000 habitants
        "low": 50,
        "moderate": 150,
        "high": 500,
        "critical": 1000,
    },
    "bronchiolite": {
        "low": 2.0,
        "moderate": 5.0,
        "high": 10.0,
        "critical": 15.0,
    },
    "gastro": {
        "low": 3.0,
        "moderate": 7.0,
        "high": 12.0,
        "critical": 20.0,
    },
}

# CO2 thresholds pour la corrélation
CO2_THRESHOLDS = {
    "good": 800,       # < 800 ppm = bonne ventilation
    "moderate": 1000,  # 800-1000 ppm = ventilation acceptable
    "poor": 1300,      # 1000-1300 ppm = ventilation dégradée
    "critical": 1500,  # > 1500 ppm = ventilation critique
}

# ─── Helpers ─────────────────────────────────────────────────────────

def _api_get(url, timeout=8):
    """Effectue une requête GET vers l'API Odissé. Timeout court pour ne pas bloquer."""
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "Bioteos-Dashboard/1.0"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (URLError, HTTPError) as e:
        print(f"[HealthRisk] API error: {e}")
        return None
    except Exception as e:
        print(f"[HealthRisk] Unexpected error: {e}")
        return None


def _odisse_query(dataset_id, where=None, select=None, order_by=None, limit=100, offset=0):
    """Construit et exécute une requête vers l'API Odissé Explore v2.1."""
    params = {"limit": limit, "offset": offset}
    if where:
        params["where"] = where
    if select:
        params["select"] = select
    if order_by:
        params["order_by"] = order_by

    url = f"{ODISSE_BASE_URL}/catalog/datasets/{dataset_id}/records?{urlencode(params)}"
    print(f"[HealthRisk] Querying: {url}")
    return _api_get(url)


def classify_epidemic_risk(value, pathology="grippe"):
    """Classifie le niveau de risque épidémiologique."""
    thresholds = RISK_THRESHOLDS.get(pathology, RISK_THRESHOLDS["grippe"])
    if value is None or value < 0:
        return "unknown"
    if value < thresholds["low"]:
        return "low"
    elif value < thresholds["moderate"]:
        return "moderate"
    elif value < thresholds["high"]:
        return "high"
    else:
        return "critical"


def classify_co2_risk(co2_ppm):
    """Classifie le risque de ventilation basé sur le CO2."""
    if co2_ppm is None:
        return "unknown"
    if co2_ppm < CO2_THRESHOLDS["good"]:
        return "good"
    elif co2_ppm < CO2_THRESHOLDS["moderate"]:
        return "moderate"
    elif co2_ppm < CO2_THRESHOLDS["poor"]:
        return "poor"
    else:
        return "critical"


def _risk_level_score(level):
    """Convertit un niveau de risque en score numérique."""
    return {"unknown": 0, "low": 1, "good": 1, "moderate": 2, "poor": 3, "high": 3, "critical": 4}.get(level, 0)


def _risk_label_fr(level):
    """Label français pour un niveau de risque."""
    return {
        "unknown": "Inconnu", "low": "Faible", "good": "Bon",
        "moderate": "Modéré", "poor": "Dégradé",
        "high": "Élevé", "critical": "Critique",
    }.get(level, "Inconnu")


def _risk_color(level):
    """Couleur CSS pour un niveau de risque."""
    return {
        "unknown": "#9ca3af", "low": "#22c55e", "good": "#22c55e",
        "moderate": "#f59e0b", "poor": "#f97316",
        "high": "#ef4444", "critical": "#dc2626",
    }.get(level, "#9ca3af")


# ─── Config ──────────────────────────────────────────────────────────

def load_health_config():
    """Charge la configuration risque sanitaire."""
    if os.path.exists(HEALTH_RISK_CONFIG_FILE):
        try:
            with open(HEALTH_RISK_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "enabled": True,
        "department": None,   # code département (ex: "59" pour Nord)
        "pathologies": ["grippe", "covid"],
        "co2_alert_threshold": 1000,  # ppm - seuil CO2 pour déclencher corrélation
        "auto_detect_department": True,
    }


def save_health_config(config):
    """Sauvegarde la configuration risque sanitaire."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(HEALTH_RISK_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    return config


def detect_department_from_outdoor():
    """Essaie de détecter le département depuis la config air extérieur."""
    outdoor_config_file = os.path.join(DATA_DIR, "outdoor_config.json")
    if os.path.exists(outdoor_config_file):
        try:
            with open(outdoor_config_file, "r", encoding="utf-8") as f:
                outdoor = json.load(f)
            # Le géocodage via BAN retourne un postcode
            postcode = outdoor.get("postcode", "")
            if postcode and len(postcode) >= 2:
                dep = postcode[:2]
                if dep == "20":
                    # Corse : distinguer 2A / 2B via le code postal
                    cp_num = int(postcode) if postcode.isdigit() else 0
                    dep = "2A" if cp_num < 20200 else "2B"
                return dep
            # Fallback: department field
            dep = outdoor.get("department", "")
            if dep:
                return dep
        except Exception:
            pass
    return None


# ─── Fetch Epidemic Data ─────────────────────────────────────────────

def fetch_grippe_data(department=None, days=90):
    """
    Récupère les données grippe depuis Odissé.
    Retourne les passages aux urgences pour syndrome grippal.
    """
    dataset_key = "grippe_urgences_dep" if department else "grippe_urgences_nat"
    ds = ODISSE_DATASETS[dataset_key]

    date_from = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    where_parts = [f'{ds["date_field"]} >= "{date_from}"']
    if department and ds["dep_field"]:
        where_parts.append(f'{ds["dep_field"]}="{department}"')
    where = " AND ".join(where_parts)

    result = _odisse_query(
        ds["id"],
        where=where,
        order_by=f'{ds["date_field"]} DESC',
        limit=100
    )

    if not result or "results" not in result:
        return {"status": "error", "message": "Données grippe indisponibles", "records": []}

    records = []
    for r in result.get("results", []):
        fields = r.get("fields", r)  # v2.1 peut retourner directement les champs
        rate_val = fields.get(ds["rate_field"])
        total_val = fields.get(ds["total_field"])
        pct = None
        if rate_val is not None and total_val and total_val > 0:
            pct = round((rate_val / total_val) * 100, 2)
        records.append({
            "date": fields.get(ds["date_field"], ""),
            "department": fields.get(ds.get("dep_field", ""), department),
            "passages_grippe": rate_val,
            "passages_total": total_val,
            "percentage": pct,
            "risk_level": classify_epidemic_risk(pct, "grippe") if pct is not None else "unknown",
        })

    # Tri par date desc
    records.sort(key=lambda x: x.get("date", ""), reverse=True)

    # Calcul du risque actuel (dernière valeur disponible)
    current_risk = "unknown"
    current_pct = None
    if records:
        current_risk = records[0].get("risk_level", "unknown")
        current_pct = records[0].get("percentage")

    return {
        "status": "ok",
        "pathology": "grippe",
        "label": ds["label"],
        "department": department,
        "current_risk": current_risk,
        "current_percentage": current_pct,
        "records": records[:30],  # Limiter à 30 points
        "last_update": records[0]["date"] if records else None,
    }


def fetch_covid_data(department=None, days=90):
    """
    Récupère les données COVID-19 depuis Odissé.
    Utilise les indicateurs départementaux si disponibles.
    """
    if department:
        ds = ODISSE_DATASETS["covid_indicateurs_dep"]
        date_from = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        where = f'{ds["date_field"]} >= "{date_from}" AND {ds["dep_field"]}="{department}"'

        result = _odisse_query(ds["id"], where=where, order_by=f'{ds["date_field"]} DESC', limit=100)

        if result and "results" in result and len(result["results"]) > 0:
            records = []
            for r in result.get("results", []):
                fields = r.get("fields", r)
                incidence = fields.get("taux_incidence")
                records.append({
                    "date": fields.get(ds["date_field"], ""),
                    "department": fields.get(ds.get("dep_field", ""), department),
                    "taux_incidence": incidence,
                    "taux_positivite": fields.get("taux_positivite"),
                    "risk_level": classify_epidemic_risk(incidence, "covid") if incidence is not None else "unknown",
                })

            records.sort(key=lambda x: x.get("date", ""), reverse=True)
            current_risk = records[0].get("risk_level", "unknown") if records else "unknown"

            return {
                "status": "ok",
                "pathology": "covid",
                "label": ds["label"],
                "department": department,
                "current_risk": current_risk,
                "current_incidence": records[0].get("taux_incidence") if records else None,
                "records": records[:30],
                "last_update": records[0]["date"] if records else None,
            }

    # Fallback national
    ds = ODISSE_DATASETS["covid_urgences"]
    date_from = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    where = f'{ds["date_field"]} >= "{date_from}"'

    result = _odisse_query(ds["id"], where=where, order_by=f'{ds["date_field"]} DESC', limit=100)

    if not result or "results" not in result:
        return {"status": "error", "message": "Données COVID indisponibles", "records": []}

    records = []
    for r in result.get("results", []):
        fields = r.get("fields", r)
        rate_val = fields.get(ds["rate_field"])
        total_val = fields.get(ds["total_field"])
        pct = None
        if rate_val is not None and total_val and total_val > 0:
            pct = round((rate_val / total_val) * 100, 2)
        records.append({
            "date": fields.get(ds["date_field"], ""),
            "passages_covid": rate_val,
            "passages_total": total_val,
            "percentage": pct,
            "risk_level": classify_epidemic_risk(pct, "covid") if pct is not None else "unknown",
        })

    records.sort(key=lambda x: x.get("date", ""), reverse=True)
    current_risk = records[0].get("risk_level", "unknown") if records else "unknown"

    return {
        "status": "ok",
        "pathology": "covid",
        "label": ds["label"],
        "department": department,
        "current_risk": current_risk,
        "records": records[:30],
        "last_update": records[0]["date"] if records else None,
    }


def fetch_all_epidemic_data(department=None, days=90):
    """
    Récupère toutes les données épidémiologiques disponibles.
    Retourne un dict par pathologie.
    """
    results = {}

    # Grippe
    try:
        results["grippe"] = fetch_grippe_data(department, days)
    except Exception as e:
        print(f"[HealthRisk] Erreur grippe: {e}")
        traceback.print_exc()
        results["grippe"] = {"status": "error", "message": str(e), "records": []}

    # COVID
    try:
        results["covid"] = fetch_covid_data(department, days)
    except Exception as e:
        print(f"[HealthRisk] Erreur covid: {e}")
        traceback.print_exc()
        results["covid"] = {"status": "error", "message": str(e), "records": []}

    return results


# ─── CO2 × Epidemic Correlation ──────────────────────────────────────

def compute_correlation_alerts(data_store, epidemic_data, config=None):
    """
    Corrèle les niveaux de CO2 intérieur avec les risques épidémiologiques.

    Logique :
      - CO2 élevé (mauvaise ventilation / forte occupation) + risque épidémiologique élevé
        → Alerte de risque de contamination accru

    Niveaux d'alerte combinés :
      - info     : CO2 modéré OU risque épidémique modéré
      - warning  : CO2 dégradé ET risque épidémique modéré (ou inverse)
      - danger   : CO2 dégradé ET risque épidémique élevé
      - critical : CO2 critique ET risque épidémique élevé/critique
    """
    if config is None:
        config = load_health_config()

    co2_threshold = config.get("co2_alert_threshold", 1000)
    alerts = []
    room_risks = []

    # Récupérer les niveaux CO2 par pièce
    rooms = data_store.get("rooms_flat", [])
    if not rooms:
        return {"alerts": [], "room_risks": [], "summary": {"total_alerts": 0, "max_level": "none"}}

    # Déterminer le risque épidémique global (max de toutes les pathologies)
    max_epidemic_risk = "low"
    max_epidemic_score = 0
    active_pathologies = []

    for patho, pdata in epidemic_data.items():
        if pdata.get("status") != "ok":
            continue
        risk = pdata.get("current_risk", "unknown")
        score = _risk_level_score(risk)
        if score > max_epidemic_score:
            max_epidemic_score = score
            max_epidemic_risk = risk
        if score >= 2:  # moderate ou plus
            active_pathologies.append({
                "pathology": patho,
                "risk": risk,
                "label": _risk_label_fr(risk),
                "color": _risk_color(risk),
            })

    # Pour chaque pièce, évaluer le risque combiné
    for room in rooms:
        co2 = room.get("co2")
        if co2 is None:
            continue

        co2_risk = classify_co2_risk(co2)
        co2_score = _risk_level_score(co2_risk)

        # Score combiné = max(co2_score, epidemic_score) pondéré
        # La combinaison est multiplicative : les deux facteurs doivent être présents
        combined_score = min(co2_score, max_epidemic_score)

        room_risk = {
            "room_id": room["id"],
            "room_name": room["name"],
            "building": room.get("building", ""),
            "co2": co2,
            "co2_risk": co2_risk,
            "co2_risk_label": _risk_label_fr(co2_risk),
            "epidemic_risk": max_epidemic_risk,
            "epidemic_risk_label": _risk_label_fr(max_epidemic_risk),
            "combined_score": combined_score,
        }
        room_risks.append(room_risk)

        # Générer des alertes pour les situations préoccupantes
        if co2 >= co2_threshold and max_epidemic_score >= 2:
            alert_level = "info"
            if co2_score >= 3 and max_epidemic_score >= 3:
                alert_level = "critical"
            elif co2_score >= 3 or max_epidemic_score >= 3:
                alert_level = "danger"
            elif co2_score >= 2 and max_epidemic_score >= 2:
                alert_level = "warning"

            patho_names = ", ".join([p["pathology"].capitalize() for p in active_pathologies]) or "Pathologie"

            alerts.append({
                "level": alert_level,
                "room_id": room["id"],
                "room_name": room["name"],
                "building": room.get("building", ""),
                "co2": co2,
                "co2_risk": co2_risk,
                "epidemic_risk": max_epidemic_risk,
                "pathologies": active_pathologies,
                "message": _build_alert_message(room["name"], co2, co2_risk, max_epidemic_risk, patho_names),
                "recommendation": _build_recommendation(co2_risk, max_epidemic_risk),
            })

    # Tri : alertes les plus critiques en premier
    level_order = {"critical": 0, "danger": 1, "warning": 2, "info": 3}
    alerts.sort(key=lambda a: (level_order.get(a["level"], 9), -a["co2"]))
    room_risks.sort(key=lambda r: -r["combined_score"])

    max_alert_level = alerts[0]["level"] if alerts else "none"

    return {
        "alerts": alerts,
        "room_risks": room_risks,
        "active_pathologies": active_pathologies,
        "summary": {
            "total_alerts": len(alerts),
            "max_level": max_alert_level,
            "rooms_at_risk": len([a for a in alerts if a["level"] in ("danger", "critical")]),
            "epidemic_risk": max_epidemic_risk,
            "epidemic_risk_label": _risk_label_fr(max_epidemic_risk),
        },
    }


def _build_alert_message(room_name, co2, co2_risk, epidemic_risk, patho_names):
    """Construit un message d'alerte lisible."""
    co2_label = _risk_label_fr(co2_risk).lower()
    epi_label = _risk_label_fr(epidemic_risk).lower()
    return (
        f"{room_name} — CO2 {co2_label} ({co2} ppm) combiné à un risque "
        f"épidémiologique {epi_label} ({patho_names}). "
        f"Risque de contamination accru."
    )


def _build_recommendation(co2_risk, epidemic_risk):
    """Construit une recommandation d'action."""
    co2_score = _risk_level_score(co2_risk)
    epi_score = _risk_level_score(epidemic_risk)

    if co2_score >= 3 and epi_score >= 3:
        return "Action urgente : augmenter immédiatement la ventilation, limiter l'occupation, envisager le port du masque."
    elif co2_score >= 3:
        return "Ventilation insuffisante : ouvrir les fenêtres, augmenter le débit de la CTA, réduire l'occupation."
    elif epi_score >= 3:
        return "Risque épidémique élevé : renforcer les gestes barrières, surveiller la ventilation de près."
    elif co2_score >= 2 and epi_score >= 2:
        return "Surveillance recommandée : vérifier la ventilation et maintenir les mesures d'hygiène."
    else:
        return "Maintenir une bonne ventilation et les mesures d'hygiène habituelles."


# ─── Saved data management ───────────────────────────────────────────

def save_health_data(data):
    """Sauvegarde les données de risque sanitaire."""
    os.makedirs(DATA_DIR, exist_ok=True)
    data["saved_at"] = datetime.now().isoformat()
    with open(HEALTH_RISK_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return data


def load_health_data():
    """Charge les dernières données de risque sanitaire sauvegardées."""
    if os.path.exists(HEALTH_RISK_FILE):
        try:
            with open(HEALTH_RISK_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


# ─── Main orchestrator ───────────────────────────────────────────────

def get_health_risk_overview(data_store):
    """
    Point d'entrée principal : récupère les données épidémiologiques,
    calcule la corrélation avec le CO2 intérieur, et retourne une vue
    d'ensemble complète pour le frontend.

    Fonctionne en mode dégradé si l'API Odissé est injoignable :
    affiche les données CO2 intérieures avec risque épidémiologique "inconnu".
    """
    try:
        config = load_health_config()
    except Exception:
        config = {"enabled": True, "department": None, "co2_alert_threshold": 1000, "auto_detect_department": True}

    # Détection automatique du département
    department = config.get("department")
    if not department and config.get("auto_detect_department", True):
        try:
            department = detect_department_from_outdoor()
            if department:
                config["department"] = department
                save_health_config(config)
                print(f"[HealthRisk] Département auto-détecté : {department}")
        except Exception as e:
            print(f"[HealthRisk] Erreur détection département: {e}")

    region_code = DEP_TO_REGION.get(department, "") if department else ""
    region_label = REGION_LABELS.get(region_code, "France") if region_code else "France"

    # Récupérer les données épidémiologiques (tolère l'échec total)
    api_available = True
    try:
        epidemic_data = fetch_all_epidemic_data(department=department, days=90)
    except Exception as e:
        print(f"[HealthRisk] Erreur globale API épidémies: {e}")
        traceback.print_exc()
        epidemic_data = {
            "grippe": {"status": "error", "message": "API Odissé injoignable", "records": [], "current_risk": "unknown"},
            "covid": {"status": "error", "message": "API Odissé injoignable", "records": [], "current_risk": "unknown"},
        }
        api_available = False

    # Calculer la corrélation CO2 × épidémie
    try:
        correlation = compute_correlation_alerts(data_store, epidemic_data, config)
    except Exception as e:
        print(f"[HealthRisk] Erreur corrélation: {e}")
        traceback.print_exc()
        correlation = {"alerts": [], "room_risks": [], "active_pathologies": [], "summary": {"total_alerts": 0, "max_level": "none", "rooms_at_risk": 0, "epidemic_risk": "unknown", "epidemic_risk_label": "Inconnu"}}

    # Construire la réponse
    overview = {
        "status": "ok",
        "api_available": api_available,
        "department": department,
        "department_label": f"Département {department}" if department else "National",
        "region": region_code,
        "region_label": region_label,
        "config": {
            "enabled": config.get("enabled", True),
            "co2_alert_threshold": config.get("co2_alert_threshold", 1000),
        },
        "epidemics": epidemic_data,
        "correlation": correlation,
        "last_update": datetime.now().isoformat(),
    }

    # Sauvegarder
    try:
        save_health_data(overview)
    except Exception as e:
        print(f"[HealthRisk] Erreur sauvegarde: {e}")

    return overview
