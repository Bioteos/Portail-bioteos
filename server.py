#!/usr/bin/env python3
"""
Bioteos Dashboard - Serveur local standalone
Utilise Tornado + Pandas pour servir le portail et traiter les CSV.
Usage: python server.py
"""

import tornado.ioloop
import tornado.web
import tornado.httpserver
import tornado.escape
import pandas as pd
import numpy as np
import json
import os
import io
import re
import traceback
from datetime import datetime
import outdoor_air
import health_risk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ─── Global data store ───────────────────────────────────────────────
DATA_STORE = {
    "loaded": False,
    "processing": False,
    "last_load_time": None,
    "overview": {},
    "devices": [],
    "sites": [],
    "thresholds": [],
    "rooms_flat": [],
}


# ─── HQE Exploitation QAI Thresholds (module-level) ─────────────────
HQE = {
    "co2":                 {"unit": "ppm",    "bon": 800,  "acceptable": 1000, "degrade": 1300},
    "voc":                 {"unit": "ug/m3",  "bon": 300,  "acceptable": 500,  "degrade": 1000},
    "concentration_PM2_5": {"unit": "ug/m3",  "bon": 10,   "acceptable": 25,   "degrade": 50},
    "concentration_PM10":  {"unit": "ug/m3",  "bon": 20,   "acceptable": 50,   "degrade": 100},
    "humidity":            {"unit": "%",      "bon_min": 40, "bon_max": 60, "acceptable_min": 30, "acceptable_max": 70},
}
# Note : les seuils COV sont en µg/m³ (valeurs brutes capteur Nexelec Sense).
# Références : décret n°2011-1727 (300 µg/m³ confort), WELL v2 (< 500 µg/m³).

def hqe_level(sensor, value):
    """Return HQE level: 'bon', 'acceptable', 'degrade', 'critique'"""
    if sensor == "humidity":
        cfg = HQE["humidity"]
        if cfg["bon_min"] <= value <= cfg["bon_max"]:
            return "bon"
        elif cfg["acceptable_min"] <= value <= cfg["acceptable_max"]:
            return "acceptable"
        else:
            return "degrade"
    cfg = HQE.get(sensor)
    if not cfg:
        return "n/a"
    if value <= cfg["bon"]:
        return "bon"
    elif value <= cfg["acceptable"]:
        return "acceptable"
    elif value <= cfg["degrade"]:
        return "degrade"
    else:
        return "critique"


# ─── Helpers ─────────────────────────────────────────────────────────
def slug_to_label(slug: str) -> str:
    if not slug:
        return slug
    return " ".join(w.capitalize() for w in slug.replace("_", "-").split("-"))


def compute_score(co2=400, pm25=5, voc=200, humidity=50):
    s = 100.0
    if co2 > 400:
        s -= min(40, (co2 - 400) / 30)
    if pm25 > 5:
        s -= min(30, (pm25 - 5) / 1.5)
    if voc > 200:
        s -= min(20, (voc - 200) / 100)
    if humidity < 40:
        s -= min(10, (40 - humidity) / 4)
    elif humidity > 60:
        s -= min(10, (humidity - 60) / 4)
    return int(max(0, min(100, round(s))))


def score_label(score):
    if score >= 95: return "Excellent"
    if score >= 85: return "Tres bon"
    if score >= 75: return "Bon"
    if score >= 60: return "Correct"
    if score >= 45: return "Mediocre"
    if score >= 30: return "Mauvais"
    return "Critique"


SENSOR_LABELS = {
    "co2": "CO2",
    "voc": "COV (TVOC)",
    "concentration_PM2_5": "PM2.5",
    "concentration_PM10": "PM10",
    "concentration_PM1": "PM1",
    "humidity": "Humidite",
    "temperature": "Temperature",
    "pressure": "Pression",
    "avg_noise": "Bruit moyen",
    "peak_noise": "Bruit pic",
    "luminosity": "Luminosite",
    "occupancy_rate": "Taux occupation",
}


# ─── CSV processing (vectorised with pandas) ────────────────────────
def process_csv(file_path: str):
    global DATA_STORE
    DATA_STORE["processing"] = True
    print(f"[CSV] Lecture de {file_path} ...")

    try:
        # Read CSV without auto-parsing dates (format has timezone offset like +0100)
        df = pd.read_csv(file_path, low_memory=False)
        print(f"[CSV] {len(df):,} lignes chargees.")

        # Clean column names (strip quotes/spaces)
        df.columns = [c.strip().strip('"') for c in df.columns]
        for col in ["device_id", "org", "building", "floor", "room", "sensor", "source"]:
            if col in df.columns:
                df[col] = df[col].astype(str).str.strip().str.strip('"')
        df["value"] = pd.to_numeric(df["value"], errors="coerce")
        df.dropna(subset=["value"], inplace=True)

        # Parse dates: convert everything to Europe/Paris (UTC+1 hiver / UTC+2 été)
        print("[CSV] Conversion des dates en heure francaise (Europe/Paris) ...")
        df["time"] = pd.to_datetime(df["time"], format="mixed", utc=True, errors="coerce")
        df.dropna(subset=["time"], inplace=True)
        df["time"] = df["time"].dt.tz_convert("Europe/Paris")
        print(f"[CSV] {len(df):,} lignes valides apres nettoyage.")

        # ── COV : pas de conversion — les valeurs restent en µg/m³ ──
        # Le capteur Nexelec Sense mesure les TVOC en µg/m³ (capteur MOx).
        # La conversion µg/m³→ppb nécessite la masse molaire d'un composé spécifique,
        # or un capteur TVOC mesure un mélange. On garde l'unité brute.
        # Seuils français : 300 µg/m³ (confort), 1000 µg/m³ (alerte).
        voc_count = (df["sensor"] == "voc").sum()
        if voc_count > 0:
            print(f"[CSV] COV : {voc_count:,} mesures conservees en ug/m3 (pas de conversion)")

        # ── Latest reading per device×sensor ──
        df_sorted = df.sort_values("time")
        latest = df_sorted.groupby(["device_id", "sensor"]).last().reset_index()

        # Pivot: one row per device, columns = sensors
        device_pivot = latest.pivot_table(
            index=["device_id", "building", "floor", "room"],
            columns="sensor",
            values="value",
            aggfunc="last",
        ).reset_index()
        device_pivot.columns.name = None

        # ── Per-room averages (over full dataset) ──
        room_means = (
            df.groupby(["building", "floor", "room", "sensor"])["value"]
            .mean()
            .reset_index()
        )
        room_pivot = room_means.pivot_table(
            index=["building", "floor", "room"],
            columns="sensor",
            values="value",
            aggfunc="first",
        ).reset_index()
        room_pivot.columns.name = None

        # Count devices per room
        dev_per_room = (
            df.groupby(["building", "floor", "room"])["device_id"]
            .nunique()
            .reset_index()
            .rename(columns={"device_id": "device_count"})
        )
        room_pivot = room_pivot.merge(dev_per_room, on=["building", "floor", "room"], how="left")

        # Room scores
        def row_score(r):
            return compute_score(
                r.get("co2", 400),
                r.get("concentration_PM2_5", 5),
                r.get("voc", 200),
                r.get("humidity", 50),
            )
        room_pivot["score"] = room_pivot.apply(row_score, axis=1)
        room_pivot["status"] = room_pivot["score"].apply(
            lambda s: "Stable" if s >= 75 else ("A surveiller" if s >= 50 else "Critique")
        )

        # ── Build devices list ──
        devices_list = []
        for _, row in device_pivot.iterrows():
            did = row["device_id"]
            co2_val = row.get("co2", None)
            temp_val = row.get("temperature", None)
            pm25_val = row.get("concentration_PM2_5", None)
            voc_val = row.get("voc", None)
            hum_val = row.get("humidity", None)

            score = compute_score(
                co2_val if pd.notna(co2_val) else 400,
                pm25_val if pd.notna(pm25_val) else 5,
                voc_val if pd.notna(voc_val) else 200,
                hum_val if pd.notna(hum_val) else 50,
            )

            # Last reading time for this device
            dev_times = df_sorted[df_sorted["device_id"] == did]["time"]
            last_t = dev_times.iloc[-1] if len(dev_times) > 0 else None
            last_t_str = last_t.strftime("%d/%m/%Y %H:%M") if pd.notna(last_t) else "N/A"

            devices_list.append({
                "id": did,
                "name": f"Capteur {did[-4:]}",
                "building": slug_to_label(row.get("building", "")),
                "floor": slug_to_label(row.get("floor", "")),
                "room": slug_to_label(row.get("room", "")),
                "location": f"{slug_to_label(row.get('building',''))} / {slug_to_label(row.get('floor',''))} / {slug_to_label(row.get('room',''))}",
                "status": "En ligne",
                "score": score,
                "co2": round(co2_val, 1) if pd.notna(co2_val) else None,
                "temperature": round(temp_val, 1) if pd.notna(temp_val) else None,
                "humidity": round(hum_val, 1) if pd.notna(hum_val) else None,
                "pm25": round(pm25_val, 1) if pd.notna(pm25_val) else None,
                "voc": round(voc_val, 1) if pd.notna(voc_val) else None,
                "lastUpdated": last_t_str,
            })
        devices_list.sort(key=lambda d: d["score"])

        # ── Build rooms flat list ──
        rooms_flat = []
        for _, row in room_pivot.iterrows():
            rooms_flat.append({
                "id": f"{row['building']}/{row['floor']}/{row['room']}",
                "name": slug_to_label(row["room"]),
                "building": slug_to_label(row["building"]),
                "floor": slug_to_label(row["floor"]),
                "score": int(row["score"]),
                "status": row["status"],
                "deviceCount": int(row.get("device_count", 0)),
                "co2": round(row.get("co2", 0), 1) if pd.notna(row.get("co2")) else None,
                "temperature": round(row.get("temperature", 0), 1) if pd.notna(row.get("temperature")) else None,
                "humidity": round(row.get("humidity", 0), 1) if pd.notna(row.get("humidity")) else None,
                "pm25": round(row.get("concentration_PM2_5", 0), 1) if pd.notna(row.get("concentration_PM2_5")) else None,
            })
        rooms_flat.sort(key=lambda r: r["score"])

        # ── Build sites hierarchy ──
        sites_dict = {}
        for _, row in room_pivot.iterrows():
            b = row["building"]
            f = row["floor"]
            r = row["room"]
            if b not in sites_dict:
                sites_dict[b] = {"id": b, "name": slug_to_label(b), "floors": {}}
            if f not in sites_dict[b]["floors"]:
                sites_dict[b]["floors"][f] = {"id": f, "name": slug_to_label(f), "rooms": []}
            sites_dict[b]["floors"][f]["rooms"].append({
                "id": r,
                "name": slug_to_label(r),
                "deviceCount": int(row.get("device_count", 0)),
                "score": int(row["score"]),
                "status": row["status"],
            })

        sites_list = []
        for b_slug, b_data in sites_dict.items():
            floors_list = []
            for f_slug, f_data in sorted(b_data["floors"].items()):
                floors_list.append({
                    "id": f_data["id"],
                    "name": f_data["name"],
                    "rooms": sorted(f_data["rooms"], key=lambda r: r["name"]),
                })
            sites_list.append({
                "id": b_data["id"],
                "name": b_data["name"],
                "city": "Nord",
                "floors": floors_list,
            })

        # ── Overview KPIs ──
        all_scores = [d["score"] for d in devices_list]
        avg_score = round(sum(all_scores) / len(all_scores), 1) if all_scores else 0

        global_co2 = room_pivot["co2"].mean() if "co2" in room_pivot.columns else 0
        global_temp = room_pivot["temperature"].mean() if "temperature" in room_pivot.columns else 20
        global_hum = room_pivot["humidity"].mean() if "humidity" in room_pivot.columns else 50
        global_pm25 = room_pivot["concentration_PM2_5"].mean() if "concentration_PM2_5" in room_pivot.columns else 0

        alert_count = len(room_pivot[
            ((room_pivot.get("co2", pd.Series([0]))) > 1000) |
            ((room_pivot.get("concentration_PM2_5", pd.Series([0]))) > 25)
        ]) if "co2" in room_pivot.columns else 0

        overview = {
            "airQualityScore": round(avg_score),
            "activeDevices": len(devices_list),
            "monitoredRooms": len(rooms_flat),
            "alerts": int(alert_count),
        }

        # ── Thresholds ──
        thresholds = [
            {
                "metric": "CO2",
                "target": "< 900 ppm",
                "current": f"{round(global_co2)} ppm",
                "status": "Conforme" if global_co2 < 900 else "Non conforme",
            },
            {
                "metric": "Temperature",
                "target": "20 a 24 °C",
                "current": f"{round(global_temp, 1)} °C",
                "status": "Conforme" if 20 <= global_temp <= 24 else "Non conforme",
            },
            {
                "metric": "Humidite",
                "target": "40 a 60 %",
                "current": f"{round(global_hum)} %",
                "status": "Conforme" if 40 <= global_hum <= 60 else "Non conforme",
            },
            {
                "metric": "PM2.5",
                "target": "< 15 ug/m3",
                "current": f"{round(global_pm25, 1)} ug/m3",
                "status": "Conforme" if global_pm25 < 15 else "Non conforme",
            },
        ]

        # ── Hourly time-series for ALL sensors (global average) ──
        print("[CSV] Calcul des series temporelles horaires ...")
        df_sorted["hour"] = df_sorted["time"].dt.floor("h")
        hourly = (
            df_sorted.groupby(["hour", "sensor"])["value"]
            .mean()
            .reset_index()
        )
        hourly_pivot = hourly.pivot_table(
            index="hour", columns="sensor", values="value", aggfunc="first"
        ).reset_index()
        hourly_pivot.columns.name = None
        hourly_pivot.sort_values("hour", inplace=True)

        # Build timeseries dict: { sensor_name: [ {t: iso_string, v: value}, ... ] }
        all_sensors = [c for c in hourly_pivot.columns if c != "hour"]
        timeseries = {}
        date_min = hourly_pivot["hour"].min().isoformat() if len(hourly_pivot) > 0 else None
        date_max = hourly_pivot["hour"].max().isoformat() if len(hourly_pivot) > 0 else None

        for sensor in all_sensors:
            series = hourly_pivot[["hour", sensor]].dropna(subset=[sensor])
            timeseries[sensor] = [
                {"t": row["hour"].isoformat(), "v": round(row[sensor], 2)}
                for _, row in series.iterrows()
            ]

        print(f"[CSV] Series temporelles : {len(all_sensors)} capteurs, {len(hourly_pivot)} heures ({date_min} -> {date_max})")

        # ── Per-room hourly time-series ──
        print("[CSV] Calcul des series par salle ...")
        room_hourly = (
            df_sorted.groupby(["building", "floor", "room", "hour", "sensor"])["value"]
            .mean()
            .reset_index()
        )
        # Store as nested dict: room_id -> sensor -> [{t, v}]
        room_timeseries = {}
        for (building, floor, room), grp in room_hourly.groupby(["building", "floor", "room"]):
            room_id = f"{building}/{floor}/{room}"
            room_ts = {}
            for sensor, sgrp in grp.groupby("sensor"):
                sgrp_sorted = sgrp.sort_values("hour")
                room_ts[sensor] = [
                    {"t": row["hour"].isoformat(), "v": round(row["value"], 2)}
                    for _, row in sgrp_sorted.iterrows()
                ]
            room_timeseries[room_id] = room_ts

        print(f"[CSV] Series par salle : {len(room_timeseries)} salles")

        # ── 15-min granularity time-series (per-room, stored for on-demand) ──
        print("[CSV] Calcul des series 15 min par salle ...")
        df_sorted["q15"] = df_sorted["time"].dt.floor("15min")
        room_q15 = (
            df_sorted.groupby(["building", "floor", "room", "q15", "sensor"])["value"]
            .mean()
            .reset_index()
        )
        room_ts_15min = {}
        for (building, floor, room), grp in room_q15.groupby(["building", "floor", "room"]):
            room_id = f"{building}/{floor}/{room}"
            room_ts = {}
            for sensor, sgrp in grp.groupby("sensor"):
                sgrp_sorted = sgrp.sort_values("q15")
                room_ts[sensor] = [
                    {"t": row["q15"].isoformat(), "v": round(row["value"], 2)}
                    for _, row in sgrp_sorted.iterrows()
                ]
            room_ts_15min[room_id] = room_ts
        print(f"[CSV] Series 15 min : {len(room_ts_15min)} salles")

        # ── Room metadata & zone classification ──────────────────────
        print("[CSV] Classification des salles par zone ...")
        rooms_meta_path = os.path.join(BASE_DIR, "data", "rooms_meta.json")
        rooms_meta = {}
        if os.path.exists(rooms_meta_path):
            with open(rooms_meta_path, "r", encoding="utf-8") as fm:
                meta_data = json.load(fm)
                rooms_meta = meta_data.get("rooms", {})
            print(f"[CSV] Metadonnees : {len(rooms_meta)} salles chargees")

        # Enrich rooms_flat with type/category from metadata
        ROOM_TYPE_LABELS = {
            "cafeteria": "Cafeteria",
            "open_space": "Open-space",
            "open_space_imprimante": "Open-space (imprimante)",
            "salle_reunion": "Salle de reunion",
            "hall_accueil": "Hall d'accueil",
            "bureau": "Bureau",
            "salle_formation": "Salle de formation",
            "reprographie": "Reprographie",
            "salle_sport": "Salle de sport",
            "mediatheque": "Mediatheque",
            "cabinet_medical": "Cabinet medical",
            "salle_evenementielle": "Salle evenementielle",
            "kiosque": "Kiosque",
            "syndicat": "Syndicat",
            "pole_sante": "Pole Sante",
            "autre": "Autre",
        }
        CATEGORY_LABELS = {
            "pause": "Espaces de pause",
            "travail": "Espaces de travail",
            "reunion": "Salles de reunion",
            "commun": "Espaces communs",
            "service": "Services",
            "autre": "Autre",
        }

        for r in rooms_flat:
            rid = r["id"]
            meta = rooms_meta.get(rid, {})
            r["room_type"] = meta.get("room_type", "autre")
            r["room_type_label"] = ROOM_TYPE_LABELS.get(r["room_type"], r["room_type"])
            r["category"] = meta.get("category", "autre")
            r["category_label"] = CATEGORY_LABELS.get(r["category"], r["category"])
            r["proper_name"] = meta.get("name", r["name"])
            r["has_purifier"] = meta.get("has_purifier", False)
            r["machines"] = meta.get("machines", [])

        # ── Zone aggregation (per category & room_type) ──────────────
        print("[CSV] Aggregation par zone ...")
        zone_analysis = {"by_category": {}, "by_room_type": {}}
        hqe_sensors = ["co2", "voc", "concentration_PM2_5", "concentration_PM10", "humidity"]

        for group_key in ["category", "room_type"]:
            groups = {}
            for r in rooms_flat:
                g = r.get(group_key, "autre")
                if g not in groups:
                    groups[g] = []
                groups[g].append(r)

            agg = {}
            for g, g_rooms in groups.items():
                room_ids = set(r["id"] for r in g_rooms)
                room_slugs = set(rid.split("/")[-1] for rid in room_ids)
                g_label = CATEGORY_LABELS.get(g, ROOM_TYPE_LABELS.get(g, g))

                # Fast filter using room slug set
                g_df = df_sorted[df_sorted["room"].isin(room_slugs)]

                metrics = {}
                for sensor in hqe_sensors:
                    s_data = g_df[g_df["sensor"] == sensor]["value"]
                    if not s_data.empty:
                        metrics[sensor] = {
                            "mean": round(float(s_data.mean()), 1),
                            "p90": round(float(np.percentile(s_data, 90)), 1),
                            "max": round(float(s_data.max()), 1),
                        }

                avg_score = round(sum(r["score"] for r in g_rooms) / len(g_rooms)) if g_rooms else 0

                agg[g] = {
                    "label": g_label,
                    "room_count": len(g_rooms),
                    "avg_score": avg_score,
                    "metrics": metrics,
                    "rooms": [{"id": r["id"], "name": r.get("proper_name", r["name"]), "score": r["score"]} for r in sorted(g_rooms, key=lambda x: x["score"])],
                }

            zone_analysis[f"by_{group_key}"] = agg

        print(f"[CSV] Zones : {len(zone_analysis['by_category'])} categories, {len(zone_analysis['by_room_type'])} types")

        # ── Heatmap data: hour-of-day × day-of-week matrix ──────────
        print("[CSV] Calcul des heatmaps temporelles ...")
        df_sorted["hour_of_day"] = df_sorted["time"].dt.hour
        df_sorted["day_of_week"] = df_sorted["time"].dt.dayofweek  # 0=Mon
        df_sorted["date_str"] = df_sorted["time"].dt.strftime("%Y-%m-%d")

        DAY_LABELS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]

        # Global heatmap: avg value per (hour_of_day, day_of_week) for key sensors
        heatmap_global = {}
        for sensor in hqe_sensors:
            s_df = df_sorted[df_sorted["sensor"] == sensor]
            if s_df.empty:
                continue
            pivot = s_df.groupby(["day_of_week", "hour_of_day"])["value"].mean().reset_index()
            matrix = {}
            for _, row in pivot.iterrows():
                dow = int(row["day_of_week"])
                hod = int(row["hour_of_day"])
                if dow not in matrix:
                    matrix[dow] = {}
                matrix[dow][hod] = round(row["value"], 1)
            heatmap_global[sensor] = matrix

        # Per-room heatmaps (on-demand, store index only)
        heatmap_rooms = {}
        for (building, floor, room), grp in df_sorted.groupby(["building", "floor", "room"]):
            room_id = f"{building}/{floor}/{room}"
            room_hm = {}
            for sensor in hqe_sensors:
                s_df = grp[grp["sensor"] == sensor]
                if s_df.empty:
                    continue
                pivot = s_df.groupby(["day_of_week", "hour_of_day"])["value"].mean().reset_index()
                matrix = {}
                for _, row in pivot.iterrows():
                    dow = int(row["day_of_week"])
                    hod = int(row["hour_of_day"])
                    if dow not in matrix:
                        matrix[dow] = {}
                    matrix[dow][hod] = round(row["value"], 1)
                room_hm[sensor] = matrix
            heatmap_rooms[room_id] = room_hm

        print(f"[CSV] Heatmaps : global + {len(heatmap_rooms)} salles")

        # ── Floor-level 15-min snapshots for cartography ─────────────
        print("[CSV] Preparation des snapshots par etage ...")
        floor_sensors = {}
        for (building, floor, room), grp in df_sorted.groupby(["building", "floor", "room"]):
            floor_key = f"{building}/{floor}"
            room_id = f"{building}/{floor}/{room}"
            if floor_key not in floor_sensors:
                floor_sensors[floor_key] = []
            floor_sensors[floor_key].append(room_id)

        # Get distinct 15-min timestamps for the time slider
        all_q15_timestamps = sorted(df_sorted["q15"].unique())
        q15_iso = [t.isoformat() for t in all_q15_timestamps]
        print(f"[CSV] Timeline : {len(q15_iso)} snapshots 15 min")

        # ── HQE Exploitation Audit ──────────────────────────────────
        print("[CSV] Calcul de l'audit HQE Exploitation ...")

        # HQE and hqe_level are now module-level (see top of file)

        # Per-room HQE audit
        audit_rooms = []
        hqe_sensors = ["co2", "voc", "concentration_PM2_5", "concentration_PM10", "humidity"]

        # Per-room hourly data for breach analysis
        for (building, floor, room), grp in room_hourly.groupby(["building", "floor", "room"]):
            room_id = f"{building}/{floor}/{room}"
            room_audit = {
                "id": room_id,
                "name": slug_to_label(room),
                "building": slug_to_label(building),
                "floor": slug_to_label(floor),
                "metrics": {},
                "overall_level": "bon",
                "score_hqe": 100,
                "issues": [],
            }

            worst_level = "bon"
            level_order = {"bon": 0, "acceptable": 1, "degrade": 2, "critique": 3, "n/a": -1}
            total_penalty = 0

            for sensor in hqe_sensors:
                sensor_data = grp[grp["sensor"] == sensor]
                if sensor_data.empty:
                    continue

                values = sensor_data["value"].values
                mean_val = float(np.mean(values))
                max_val = float(np.max(values))
                min_val = float(np.min(values))
                p90_val = float(np.percentile(values, 90))
                total_hours = len(values)

                # Count hours in each HQE level
                hours_bon = 0
                hours_acceptable = 0
                hours_degrade = 0
                hours_critique = 0

                for v in values:
                    lv = hqe_level(sensor, v)
                    if lv == "bon": hours_bon += 1
                    elif lv == "acceptable": hours_acceptable += 1
                    elif lv == "degrade": hours_degrade += 1
                    elif lv == "critique": hours_critique += 1

                pct_bon = round(hours_bon / total_hours * 100, 1) if total_hours > 0 else 0
                pct_acceptable = round(hours_acceptable / total_hours * 100, 1) if total_hours > 0 else 0
                pct_degrade = round(hours_degrade / total_hours * 100, 1) if total_hours > 0 else 0
                pct_critique = round(hours_critique / total_hours * 100, 1) if total_hours > 0 else 0

                mean_level = hqe_level(sensor, mean_val)
                cfg = HQE.get(sensor, {})

                metric = {
                    "sensor": sensor,
                    "unit": cfg.get("unit", ""),
                    "mean": round(mean_val, 1),
                    "max": round(max_val, 1),
                    "min": round(min_val, 1),
                    "p90": round(p90_val, 1),
                    "level": mean_level,
                    "hours_total": total_hours,
                    "pct_bon": pct_bon,
                    "pct_acceptable": pct_acceptable,
                    "pct_degrade": pct_degrade,
                    "pct_critique": pct_critique,
                }
                room_audit["metrics"][sensor] = metric

                # Track worst level
                if level_order.get(mean_level, 0) > level_order.get(worst_level, 0):
                    worst_level = mean_level

                # Penalties for score
                penalty = (pct_degrade * 0.5 + pct_critique * 1.0)
                total_penalty += penalty

                # Generate issues
                if pct_critique > 0:
                    label = SENSOR_LABELS.get(sensor, sensor)
                    room_audit["issues"].append(
                        f"{label} : {pct_critique}% du temps en niveau critique (max {round(max_val,1)} {cfg.get('unit','')})"
                    )
                elif pct_degrade > 5:
                    label = SENSOR_LABELS.get(sensor, sensor)
                    room_audit["issues"].append(
                        f"{label} : {pct_degrade}% du temps en niveau degrade (P90 = {round(p90_val,1)} {cfg.get('unit','')})"
                    )

            room_audit["overall_level"] = worst_level
            room_audit["score_hqe"] = max(0, min(100, round(100 - total_penalty / max(len(hqe_sensors), 1))))
            audit_rooms.append(room_audit)

        # Sort rooms: worst first
        level_sort = {"critique": 0, "degrade": 1, "acceptable": 2, "bon": 3, "n/a": 4}
        audit_rooms.sort(key=lambda r: (level_sort.get(r["overall_level"], 4), r["score_hqe"]))

        # Global HQE summary
        levels_count = {"bon": 0, "acceptable": 0, "degrade": 0, "critique": 0}
        for r in audit_rooms:
            lv = r["overall_level"]
            if lv in levels_count:
                levels_count[lv] += 1

        all_hqe_scores = [r["score_hqe"] for r in audit_rooms]
        avg_hqe = round(sum(all_hqe_scores) / len(all_hqe_scores), 1) if all_hqe_scores else 0

        audit_summary = {
            "total_rooms": len(audit_rooms),
            "score_global": avg_hqe,
            "levels": levels_count,
            "date_range": {"min": date_min, "max": date_max},
            "referentiel": "HQE Exploitation - QAI",
            "rooms": audit_rooms,
        }

        print(f"[CSV] Audit HQE : score global {avg_hqe}/100, {levels_count}")

        # ── Impact Avant/Après purificateurs ────────────────────────
        print("[CSV] Calcul de l'impact purificateurs ...")

        # Load installations data from HAR extract
        installations_path = os.path.join(BASE_DIR, "data", "installations.json")
        impact_data = {"rooms": [], "summary": {}}

        try:
            if os.path.exists(installations_path):
                with open(installations_path, "r", encoding="utf-8") as f_inst:
                    installations = json.load(f_inst)

                # Filter purifiers only
                purifiers = [i for i in installations if i.get("deviceType") == "purifier"]
                print(f"[Impact] {len(purifiers)} purificateurs trouves")

                # Build a set of all unique rooms in the CSV for debug
                csv_rooms = set(df_sorted["room"].unique())
                csv_floors = set(df_sorted["floor"].unique())
                print(f"[Impact] CSV contient {len(csv_rooms)} salles uniques sur {len(csv_floors)} etages")
                print(f"[Impact] Etages dans CSV : {sorted(csv_floors)}")

                # Also build a lookup for sensors from installations.json
                sensor_installs = [i for i in installations if i.get("deviceType") == "sensor"]
                # Map: (building, floor) -> set of room slugs that have sensors
                floor_sensor_rooms = {}
                for si in sensor_installs:
                    fk = (si["path"]["building"], si["path"]["floor"])
                    floor_sensor_rooms.setdefault(fk, set()).add(si["path"]["room"])

                impact_sensors = ["co2", "voc", "concentration_PM2_5", "concentration_PM10", "humidity"]
                impact_rooms = []

                for purifier in purifiers:
                    p_sn = purifier["deviceSN"]
                    p_floor = purifier["path"]["floor"]
                    p_room = purifier["path"]["room"]
                    p_building = purifier["path"]["building"]
                    room_key = f"{p_building}/{p_floor}/{p_room}"

                    # Convert timestamps to tz-aware Paris datetime
                    p_installed = pd.Timestamp(purifier["installedAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")
                    p_uninstalled = None
                    if purifier.get("uninstalledAt"):
                        p_uninstalled = pd.Timestamp(purifier["uninstalledAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")

                    print(f"[Impact] Purificateur {p_sn} dans {room_key}, installe={p_installed}, desinstalle={p_uninstalled}")

                    # --- Flexible room matching ---
                    # Strategy 1: exact room match
                    room_df = df_sorted[
                        (df_sorted["building"] == p_building) &
                        (df_sorted["floor"] == p_floor) &
                        (df_sorted["room"] == p_room)
                    ]
                    match_type = "exact"

                    # Strategy 2: if exact match fails, try matching the base room name
                    # (purifier rooms often have "-oxylon" suffix: "b-cafeteria-oxylon" -> look for "b-cafeteria-*")
                    if room_df.empty:
                        # Remove "-oxylon" and any trailing suffix to get base room
                        base_room = p_room.replace("-oxylon", "").rstrip("-")
                        # Also try removing trailing -m1, -m2, -m1-m2 etc.
                        base_clean = re.sub(r'-m\d+(-m\d+)?$', '', base_room)

                        print(f"[Impact]   Pas de match exact pour '{p_room}', essai avec base='{base_clean}'")

                        # Find rooms on same floor that start with the base name
                        floor_df = df_sorted[
                            (df_sorted["building"] == p_building) &
                            (df_sorted["floor"] == p_floor)
                        ]
                        floor_rooms_in_csv = set(floor_df["room"].unique())
                        print(f"[Impact]   Salles sur {p_floor} dans CSV: {sorted(floor_rooms_in_csv)}")

                        # Try partial match: rooms that contain the base slug
                        matching_rooms = [r for r in floor_rooms_in_csv if base_clean in r or r in base_clean]
                        if not matching_rooms:
                            # Even broader: rooms that share significant prefix
                            prefix = base_clean.split("-")[0] + "-" + base_clean.split("-")[1] if "-" in base_clean else base_clean
                            matching_rooms = [r for r in floor_rooms_in_csv if r.startswith(prefix)]

                        if matching_rooms:
                            print(f"[Impact]   Match partiel trouve: {matching_rooms}")
                            room_df = floor_df[floor_df["room"].isin(matching_rooms)]
                            match_type = "partial"
                        else:
                            # Strategy 3: use ALL rooms on the same floor (zone impact)
                            if not floor_df.empty:
                                print(f"[Impact]   Aucun match partiel, utilise toutes les salles de {p_floor} ({len(floor_rooms_in_csv)} salles)")
                                room_df = floor_df
                                match_type = "floor"

                    if room_df.empty:
                        print(f"[Impact] Aucune donnee pour {room_key} (meme apres fallback)")
                        continue

                    print(f"[Impact]   {len(room_df)} lignes trouvees (match={match_type}), plage: {room_df['time'].min()} -> {room_df['time'].max()}")

                    # Split: before vs after purifier installation
                    df_before = room_df[room_df["time"] < p_installed]
                    df_after = room_df[room_df["time"] >= p_installed]
                    if p_uninstalled:
                        df_after = df_after[df_after["time"] < p_uninstalled]

                    print(f"[Impact]   Avant: {len(df_before)} lignes, Apres: {len(df_after)} lignes")

                    if df_before.empty or df_after.empty:
                        print(f"[Impact] Donnees avant/apres insuffisantes pour {room_key}")
                        continue

                    matched_room_name = p_room
                    if match_type == "partial" and matching_rooms:
                        matched_room_name = matching_rooms[0]
                    elif match_type == "floor":
                        matched_room_name = f"{p_room} (zone {slug_to_label(p_floor)})"

                    room_impact = {
                        "room_id": room_key,
                        "room_name": slug_to_label(matched_room_name),
                        "floor": slug_to_label(p_floor),
                        "building": slug_to_label(p_building),
                        "purifier_sn": p_sn,
                        "installed_at": p_installed.isoformat(),
                        "uninstalled_at": p_uninstalled.isoformat() if p_uninstalled else None,
                        "days_before": (p_installed - df_before["time"].min()).days,
                        "days_after": ((p_uninstalled or df_after["time"].max()) - p_installed).days,
                        "match_type": match_type,
                        "metrics": {},
                        "timeseries": {},
                    }

                    for sensor in impact_sensors:
                        s_before = df_before[df_before["sensor"] == sensor]["value"]
                        s_after = df_after[df_after["sensor"] == sensor]["value"]

                        if s_before.empty or s_after.empty:
                            continue

                        mean_before = float(s_before.mean())
                        mean_after = float(s_after.mean())
                        p90_before = float(np.percentile(s_before, 90))
                        p90_after = float(np.percentile(s_after, 90))
                        max_before = float(s_before.max())
                        max_after = float(s_after.max())

                        delta_mean = mean_after - mean_before
                        delta_pct = round((delta_mean / mean_before) * 100, 1) if mean_before != 0 else 0

                        cfg = HQE.get(sensor, {})
                        level_before = hqe_level(sensor, mean_before)
                        level_after = hqe_level(sensor, mean_after)

                        # ── Logique d'amélioration intelligente ──
                        # CO2 : les purificateurs OXYLON ne filtrent PAS le CO2.
                        #   Le CO2 dépend uniquement de la ventilation et de l'occupation.
                        #   On marque "non impacté" sauf si delta > 10%.
                        # Humidité : l'objectif est la zone 40-60%.
                        #   "improved" = plus proche de 50% qu'avant.
                        #   En tertiaire, on est souvent trop sec (< 40).
                        # PM, COV : une baisse = amélioration (purificateur efficace).
                        if sensor == "co2":
                            # CO2 non impacté par purificateur — marquer neutre sauf forte variation
                            improved = False
                            purifier_relevant = False
                        elif sensor == "humidity":
                            # Humidité : plus proche de 50% = mieux
                            improved = abs(mean_after - 50) < abs(mean_before - 50)
                            purifier_relevant = True
                        else:
                            # PM2.5, PM10, COV : baisse = amélioration
                            improved = delta_mean < 0
                            purifier_relevant = True

                        room_impact["metrics"][sensor] = {
                            "sensor": sensor,
                            "unit": cfg.get("unit", ""),
                            "before": {"mean": round(mean_before, 1), "p90": round(p90_before, 1), "max": round(max_before, 1), "level": level_before},
                            "after": {"mean": round(mean_after, 1), "p90": round(p90_after, 1), "max": round(max_after, 1), "level": level_after},
                            "delta_mean": round(delta_mean, 1),
                            "delta_pct": round(delta_pct, 1),
                            "improved": improved,
                            "purifier_relevant": purifier_relevant,
                        }

                    # Timeseries continue avant+après pour les graphiques
                    # On fusionne TOUT en une seule série avec un marqueur period
                    room_impact["timeseries"] = {}
                    for sensor in impact_sensors:
                        s_df = room_df[room_df["sensor"] == sensor].copy()
                        if s_df.empty:
                            continue
                        # Limit to relevant time window (avoid huge payloads)
                        if p_uninstalled:
                            s_df = s_df[s_df["time"] < p_uninstalled]
                        s_df["hour"] = s_df["time"].dt.floor("h")
                        hourly_s = s_df.groupby("hour")["value"].mean().reset_index()
                        hourly_s.sort_values("hour", inplace=True)
                        # Cap at 1500 points
                        if len(hourly_s) > 1500:
                            # Keep evenly spaced
                            step = len(hourly_s) // 1500
                            hourly_s = hourly_s.iloc[::step]
                        room_impact["timeseries"][sensor] = [
                            {
                                "t": row["hour"].isoformat(),
                                "v": round(row["value"], 2),
                                "p": "before" if row["hour"] < p_installed else "after",
                            }
                            for _, row in hourly_s.iterrows()
                        ]

                    if room_impact["metrics"]:
                        impact_rooms.append(room_impact)
                        print(f"[Impact] {room_key} ({p_sn}) : {len(room_impact['metrics'])} metriques comparees (match={match_type})")
                    else:
                        print(f"[Impact] {room_key} ({p_sn}) : aucune metrique valide trouvee")

                # Global summary: average deltas across all rooms
                summary_metrics = {}
                for sensor in impact_sensors:
                    deltas = []
                    for r in impact_rooms:
                        m = r["metrics"].get(sensor)
                        if m:
                            deltas.append(m["delta_pct"])
                    if deltas:
                        summary_metrics[sensor] = {
                            "avg_delta_pct": round(sum(deltas) / len(deltas), 1),
                            "rooms_improved": sum(1 for d in deltas if d < 0),
                            "rooms_total": len(deltas),
                        }

                impact_data = {
                    "rooms": impact_rooms,
                    "total_purifiers": len(purifiers),
                    "total_rooms_analyzed": len(impact_rooms),
                    "summary": summary_metrics,
                }
                print(f"[Impact] Analyse terminee : {len(impact_rooms)} salles comparees")
            else:
                print("[Impact] Fichier installations.json introuvable — vue impact desactivee")
        except Exception as e_impact:
            print(f"[Impact] ERREUR dans le calcul d'impact (non bloquant) : {e_impact}")
            traceback.print_exc()
            # impact_data stays as default empty — other features continue

        # ── Multi-Certification Compliance Engine ────────────────────
        print("[CSV] Calcul de la conformite multi-referentiel ...")

        # Global means for certification checks
        g_co2 = float(room_pivot["co2"].mean()) if "co2" in room_pivot.columns else 0
        g_pm25 = float(room_pivot["concentration_PM2_5"].mean()) if "concentration_PM2_5" in room_pivot.columns else 0
        g_pm10 = float(room_pivot["concentration_PM10"].mean()) if "concentration_PM10" in room_pivot.columns else 0
        g_voc = float(room_pivot["voc"].mean()) if "voc" in room_pivot.columns else 0
        g_hum = float(room_pivot["humidity"].mean()) if "humidity" in room_pivot.columns else 50
        g_temp = float(room_pivot["temperature"].mean()) if "temperature" in room_pivot.columns else 22

        # P90 values for stricter checks
        p90_co2 = float(np.percentile(df_sorted[df_sorted["sensor"]=="co2"]["value"], 90)) if "co2" in all_sensors else 0
        p90_pm25 = float(np.percentile(df_sorted[df_sorted["sensor"]=="concentration_PM2_5"]["value"], 90)) if "concentration_PM2_5" in all_sensors else 0
        p90_voc = float(np.percentile(df_sorted[df_sorted["sensor"]=="voc"]["value"], 90)) if "voc" in all_sensors else 0

        CERTIFICATIONS = {
            "well_v2": {
                "name": "WELL v2",
                "full_name": "WELL Building Standard v2 — Concept Air",
                "criteria": [
                    {"id": "A01_PM25",  "label": "PM2.5 (A01)", "param": "concentration_PM2_5", "threshold": 15, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Precondition — Qualite fondamentale de l'air"},
                    {"id": "A01_PM10",  "label": "PM10 (A01)", "param": "concentration_PM10", "threshold": 50, "unit": "ug/m3", "op": "<", "actual": round(g_pm10, 1), "description": "Precondition"},
                    {"id": "A01_TVOC",  "label": "COV total (A01)", "param": "voc", "threshold": 500, "unit": "ug/m3", "op": "<", "actual": round(g_voc, 1), "description": "TVOC < 500 ug/m3"},
                    {"id": "A01_HUM",   "label": "Humidite (A01)", "param": "humidity", "threshold_min": 30, "threshold_max": 60, "unit": "%", "op": "range", "actual": round(g_hum, 1), "description": "30-60% zones occupees"},
                    {"id": "A05_PM25",  "label": "PM2.5 optimise (A05)", "param": "concentration_PM2_5", "threshold": 10, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Optimization — points supplementaires"},
                    {"id": "A06_CO2",   "label": "CO2 (A06)", "param": "co2", "threshold": 900, "unit": "ppm", "op": "<", "actual": round(g_co2, 1), "description": "Ventilation amelioree"},
                ],
            },
            "reset_air": {
                "name": "RESET Air",
                "full_name": "RESET Air Standard v2.1 — Interieurs commerciaux",
                "criteria": [
                    {"id": "CO2_ACC",   "label": "CO2 Acceptable", "param": "co2", "threshold": 1000, "unit": "ppm", "op": "<", "actual": round(g_co2, 1), "description": "Seuil acceptable"},
                    {"id": "CO2_HP",    "label": "CO2 Haute Perf.", "param": "co2", "threshold": 600, "unit": "ppm", "op": "<", "actual": round(g_co2, 1), "description": "Haute performance"},
                    {"id": "PM25_ACC",  "label": "PM2.5", "param": "concentration_PM2_5", "threshold": 25, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Seuil v2.1 mis a jour"},
                    {"id": "MONITOR",   "label": "Monitoring continu", "param": "monitoring", "threshold": 1, "unit": "", "op": "bool", "actual": 1, "description": "Capteurs 15min deployes"},
                ],
            },
            "leed_v5": {
                "name": "LEED v5",
                "full_name": "LEED v5 — Credits Qualite de l'Air (10 pts max)",
                "criteria": [
                    {"id": "CO2_MIN",   "label": "CO2 minimum (3 pts)", "param": "co2", "threshold": 1000, "unit": "ppm", "op": "<", "actual": round(p90_co2, 1), "description": "P90 < 1000 ppm, mesure /15min"},
                    {"id": "CO2_ENH",   "label": "CO2 renforce (4 pts)", "param": "co2", "threshold": 800, "unit": "ppm", "op": "<", "actual": round(p90_co2, 1), "description": "P90 < 800 ppm"},
                    {"id": "PM25_L1",   "label": "PM2.5 niveau 1 (1 pt)", "param": "concentration_PM2_5", "threshold": 15, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Moyenne journaliere"},
                    {"id": "PM25_L2",   "label": "PM2.5 niveau 2 (2 pts)", "param": "concentration_PM2_5", "threshold": 12, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Moyenne journaliere < 12"},
                    {"id": "TVOC",      "label": "COV (variable)", "param": "voc", "threshold": 500, "unit": "ug/m3", "op": "<", "actual": round(g_voc, 1), "description": "TVOC < 500 ug/m3"},
                ],
            },
            "hqe_exploitation": {
                "name": "HQE Exploitation",
                "full_name": "HQE Exploitation — QAI v2.1",
                "criteria": [
                    {"id": "CO2",   "label": "CO2 (Bon)", "param": "co2", "threshold": 800, "unit": "ppm", "op": "<", "actual": round(g_co2, 1), "description": "Niveau Bon"},
                    {"id": "VOC",   "label": "COV (Bon)", "param": "voc", "threshold": 300, "unit": "ug/m3", "op": "<", "actual": round(g_voc, 1), "description": "Niveau Bon (< 300 ug/m3)"},
                    {"id": "PM25",  "label": "PM2.5 (Bon)", "param": "concentration_PM2_5", "threshold": 10, "unit": "ug/m3", "op": "<", "actual": round(g_pm25, 1), "description": "Niveau Bon"},
                    {"id": "PM10",  "label": "PM10 (Bon)", "param": "concentration_PM10", "threshold": 20, "unit": "ug/m3", "op": "<", "actual": round(g_pm10, 1), "description": "Niveau Bon"},
                    {"id": "HUM",   "label": "Humidite (Bon)", "param": "humidity", "threshold_min": 40, "threshold_max": 60, "unit": "%", "op": "range", "actual": round(g_hum, 1), "description": "40-60%"},
                ],
            },
        }

        # Evaluate each criterion
        for cert_key, cert in CERTIFICATIONS.items():
            passed = 0
            total = len(cert["criteria"])
            for crit in cert["criteria"]:
                if crit["op"] == "<":
                    crit["passed"] = crit["actual"] < crit["threshold"]
                elif crit["op"] == "range":
                    crit["passed"] = crit.get("threshold_min", 0) <= crit["actual"] <= crit.get("threshold_max", 100)
                elif crit["op"] == "bool":
                    crit["passed"] = bool(crit["actual"])
                else:
                    crit["passed"] = False
                if crit["passed"]:
                    passed += 1
            cert["passed"] = passed
            cert["total"] = total
            cert["score_pct"] = round(passed / total * 100) if total > 0 else 0

        print(f"[Certif] Conformite : " + ", ".join(f'{c["name"]} {c["score_pct"]}%' for c in CERTIFICATIONS.values()))

        # ── ROI & HR Impact Engine (Harvard COGfx + ASHRAE) ──────────
        print("[CSV] Calcul du ROI et impact RH ...")

        # Config (can be customized by user)
        N_EMPLOYEES = 500  # Nombre d'agents dans le batiment
        AVG_SALARY = 35000  # Salaire brut moyen annuel (euros)
        COST_PER_SICK_DAY = 200  # Cout journalier absence
        AVG_SICK_DAYS = 8  # Jours maladie moyens/an France
        WORK_HOURS_YEAR = 1607  # Heures travaillees/an France
        ENERGY_COST_PP = 35  # Cout energetique QAI amelioree (euros/pers/an)

        # Productivity loss from CO2 (Harvard COGfx: 1.5% per 100ppm above 600)
        co2_excess = max(0, g_co2 - 600)
        productivity_loss_pct = round(min(15, 1.5 * co2_excess / 100), 2)

        # Decision-making impact (Harvard: 2.15% per 500ppm above 600)
        decision_loss_pct = round(min(50, 2.15 * co2_excess / 500), 2)

        # Sick day impact (ASHRAE: ~5.8% reduction per 1 L/s extra ventilation)
        # Proxy: poor IAQ increases sick days by 15-20%
        sbs_risk_score = round(min(100,
            (g_pm25 * 2) +
            (max(0, g_co2 - 600) * 0.02) +
            (abs(g_hum - 45) * 1.5) +
            (g_voc * 0.05)  # en ug/m3 — 300 ug/m3 = 15 pts
        ), 1)

        sick_day_increase_pct = round(min(20, sbs_risk_score * 0.3), 1)
        extra_sick_days = round(AVG_SICK_DAYS * sick_day_increase_pct / 100, 1)

        # Financial calculations
        productivity_cost = round(N_EMPLOYEES * AVG_SALARY * productivity_loss_pct / 100)
        sick_day_cost = round(N_EMPLOYEES * extra_sick_days * COST_PER_SICK_DAY)
        health_cost = round(N_EMPLOYEES * 1500 * sbs_risk_score / 100)  # up to 1500€/pers health costs
        total_annual_cost = productivity_cost + sick_day_cost + health_cost

        # Improvement scenario (with purifiers/ventilation)
        improvement_productivity = round(productivity_cost * 0.6)  # 60% recoverable
        improvement_sick = round(sick_day_cost * 0.5)
        improvement_health = round(health_cost * 0.4)
        total_savings = improvement_productivity + improvement_sick + improvement_health
        investment_cost = round(N_EMPLOYEES * ENERGY_COST_PP)
        roi_pct = round((total_savings - investment_cost) / max(1, investment_cost) * 100)

        # Comfort index (simplified PMV proxy)
        comfort_temp = max(0, 100 - abs(g_temp - 22) * 10)  # ideal at 22°C
        comfort_hum = max(0, 100 - abs(g_hum - 50) * 2)  # ideal at 50%
        comfort_co2 = max(0, 100 - max(0, g_co2 - 600) * 0.1)
        comfort_index = round((comfort_temp * 0.3 + comfort_hum * 0.2 + comfort_co2 * 0.5))

        roi_data = {
            "config": {
                "employees": N_EMPLOYEES,
                "avg_salary": AVG_SALARY,
                "cost_per_sick_day": COST_PER_SICK_DAY,
                "avg_sick_days": AVG_SICK_DAYS,
            },
            "current_state": {
                "co2_mean": round(g_co2, 1),
                "pm25_mean": round(g_pm25, 1),
                "voc_mean": round(g_voc, 1),
                "humidity_mean": round(g_hum, 1),
                "temperature_mean": round(g_temp, 1),
                "productivity_loss_pct": productivity_loss_pct,
                "decision_loss_pct": decision_loss_pct,
                "sbs_risk_score": sbs_risk_score,
                "sick_day_increase_pct": sick_day_increase_pct,
                "extra_sick_days_per_employee": extra_sick_days,
                "comfort_index": comfort_index,
            },
            "financial_impact": {
                "productivity_cost": productivity_cost,
                "sick_day_cost": sick_day_cost,
                "health_cost": health_cost,
                "total_annual_cost": total_annual_cost,
            },
            "improvement_scenario": {
                "productivity_savings": improvement_productivity,
                "sick_day_savings": improvement_sick,
                "health_savings": improvement_health,
                "total_savings": total_savings,
                "investment_cost": investment_cost,
                "net_benefit": total_savings - investment_cost,
                "roi_pct": roi_pct,
                "payback_months": round(investment_cost / max(1, total_savings / 12), 1),
            },
            "sources": [
                "Harvard T.H. Chan COGfx Study (Allen et al.)",
                "ASHRAE — Ventilation & Sick Building Syndrome",
                "OMS — Lignes directrices QAI",
                "Etude Fellowes 2024 — Qualite de l'air au travail",
            ],
        }

        # ── EcoVadis Alignment ───────────────────────────────────────
        ecovadis = {
            "social_human_rights": {
                "label": "Social & Droits Humains",
                "score": 0,
                "criteria": [
                    {"label": "Politique SST documentee", "met": True, "evidence": "Monitoring QAI continu deploye", "points": 20},
                    {"label": "Mesures actives SST", "met": True, "evidence": f"{len(purifiers)} purificateurs installes + {len(rooms_meta)} capteurs", "points": 25},
                    {"label": "Resultats sante mesurables", "met": sbs_risk_score < 50, "evidence": f"Score risque SBS: {sbs_risk_score}/100", "points": 25},
                    {"label": "Bien-etre employes", "met": comfort_index >= 60, "evidence": f"Indice confort: {comfort_index}/100", "points": 15},
                    {"label": "Certifications obtenues", "met": any(c["score_pct"] >= 80 for c in CERTIFICATIONS.values()), "evidence": "Conformite multi-referentiel", "points": 15},
                ],
            },
            "environment": {
                "label": "Environnement",
                "score": 0,
                "criteria": [
                    {"label": "Gestion ressources energetiques", "met": True, "evidence": "Purification air integree", "points": 30},
                    {"label": "Monitoring environnemental", "met": True, "evidence": "Capteurs QAI 15min deployes", "points": 35},
                    {"label": "Reduction empreinte sante", "met": g_pm25 < 25, "evidence": f"PM2.5 moyen: {round(g_pm25,1)} ug/m3", "points": 35},
                ],
            },
        }

        for pillar in ecovadis.values():
            total_pts = sum(c["points"] for c in pillar["criteria"])
            earned_pts = sum(c["points"] for c in pillar["criteria"] if c["met"])
            pillar["score"] = round(earned_pts / total_pts * 100) if total_pts > 0 else 0

        print(f"[ROI] Cout annuel QAI: {total_annual_cost:,}€, ROI potentiel: {roi_pct}%, Confort: {comfort_index}/100")

        # ── Commit ──
        DATA_STORE.update({
            "loaded": True,
            "processing": False,
            "_df_sorted": df_sorted,  # Keep raw data for impact recalculation
            "last_load_time": datetime.now().strftime("%d/%m/%Y %H:%M"),
            "overview": overview,
            "devices": devices_list,
            "sites": sites_list,
            "thresholds": thresholds,
            "rooms_flat": rooms_flat,
            "timeseries": timeseries,
            "room_timeseries": room_timeseries,
            "date_range": {"min": date_min, "max": date_max},
            "sensors": all_sensors,
            "audit": audit_summary,
            "impact": impact_data,
            "room_ts_15min": room_ts_15min,
            "zone_analysis": zone_analysis,
            "heatmap_global": heatmap_global,
            "heatmap_rooms": heatmap_rooms,
            "floor_sensors": floor_sensors,
            "q15_timestamps": q15_iso,
            "rooms_meta": rooms_meta,
            "certifications": CERTIFICATIONS,
            "roi": roi_data,
            "ecovadis": ecovadis,
        })

        print(f"[CSV] Traitement termine : {len(devices_list)} capteurs, {len(rooms_flat)} espaces, {len(sites_list)} sites.")

    except Exception as e:
        print(f"[CSV] Erreur : {e}")
        traceback.print_exc()
        DATA_STORE["processing"] = False
        raise


# ─── Handlers ────────────────────────────────────────────────────────

class BaseHandler(tornado.web.RequestHandler):
    def set_default_headers(self):
        self.set_header("Access-Control-Allow-Origin", "*")
        self.set_header("Access-Control-Allow-Headers", "Content-Type")
        self.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def options(self, *args):
        self.set_status(204)
        self.finish()

    def write_json(self, obj):
        self.set_header("Content-Type", "application/json; charset=utf-8")
        self.write(json.dumps(obj, ensure_ascii=False))


class IndexHandler(tornado.web.RequestHandler):
    def get(self, path=""):
        self.set_header("Content-Type", "text/html; charset=utf-8")
        with open(os.path.join(BASE_DIR, "static", "index.html"), "r", encoding="utf-8") as f:
            self.write(f.read())


class StatusHandler(BaseHandler):
    def get(self):
        self.write_json({
            "loaded": DATA_STORE["loaded"],
            "processing": DATA_STORE["processing"],
            "lastLoadTime": DATA_STORE["last_load_time"],
        })


class UploadHandler(BaseHandler):
    def post(self):
        if DATA_STORE["processing"]:
            self.set_status(409)
            self.write_json({"error": "Un traitement est deja en cours."})
            return

        if "file" not in self.request.files:
            self.set_status(400)
            self.write_json({"error": "Aucun fichier recu."})
            return

        f = self.request.files["file"][0]
        tmp = os.path.join(BASE_DIR, "data", "upload.csv")
        with open(tmp, "wb") as out:
            out.write(f["body"])

        print(f"[Upload] {f['filename']} ({len(f['body'])/1048576:.1f} Mo)")
        try:
            process_csv(tmp)
            self.write_json({"status": "ok", "message": "Donnees chargees."})
        except Exception as e:
            self.set_status(500)
            self.write_json({"error": str(e)})
        finally:
            try:
                os.remove(tmp)
            except:
                pass


class DataHandler(BaseHandler):
    def get(self):
        if not DATA_STORE["loaded"]:
            self.write_json({"loaded": False})
            return
        self.write_json({
            "loaded": True,
            "overview": DATA_STORE["overview"],
            "devices": DATA_STORE["devices"],
            "sites": DATA_STORE["sites"],
            "thresholds": DATA_STORE["thresholds"],
            "rooms": DATA_STORE["rooms_flat"],
            "sensors": DATA_STORE.get("sensors", []),
            "dateRange": DATA_STORE.get("date_range", {}),
            "audit": DATA_STORE.get("audit", {}),
            "impact": DATA_STORE.get("impact", {}),
            "zones": DATA_STORE.get("zone_analysis", {}),
            "heatmap": DATA_STORE.get("heatmap_global", {}),
            "floorSensors": DATA_STORE.get("floor_sensors", {}),
            "q15Timestamps": DATA_STORE.get("q15_timestamps", []),
            "certifications": DATA_STORE.get("certifications", {}),
            "roi": DATA_STORE.get("roi", {}),
            "ecovadis": DATA_STORE.get("ecovadis", {}),
            "user": {
                "name": "Romain Dhenin",
                "email": "romain.dhenin@bioteos.com",
                "role": "admin"
            },
            "client": {
                "name": "Departement du Nord",
                "logo": "/public/logo.svg"
            },
            "settings": {
                "timezone": "Europe/Paris",
                "reportCadence": "Hebdomadaire",
                "contactEmail": "romain.dhenin@bioteos.com",
                "lastUpload": DATA_STORE["last_load_time"],
                "source": "Fichier CSV local",
            },
        })


class TimeseriesHandler(BaseHandler):
    """GET /api/timeseries?sensor=co2  (global hourly average)
       GET /api/timeseries?sensor=co2&room=building/floor/room  (per-room)
    """
    def get(self):
        if not DATA_STORE["loaded"]:
            self.write_json({"error": "No data", "data": []})
            return

        sensor = self.get_argument("sensor", default=None)
        room = self.get_argument("room", default=None)

        if room:
            room_ts = DATA_STORE.get("room_timeseries", {}).get(room, {})
            if sensor:
                self.write_json({
                    "sensor": sensor, "room": room,
                    "data": room_ts.get(sensor, []),
                    "dateRange": DATA_STORE.get("date_range", {}),
                })
            else:
                self.write_json({
                    "room": room,
                    "sensors": list(room_ts.keys()),
                    "data": room_ts,
                    "dateRange": DATA_STORE.get("date_range", {}),
                })
        else:
            ts = DATA_STORE.get("timeseries", {})
            if sensor:
                self.write_json({
                    "sensor": sensor,
                    "data": ts.get(sensor, []),
                    "dateRange": DATA_STORE.get("date_range", {}),
                })
            else:
                # Return all sensors
                self.write_json({
                    "sensors": list(ts.keys()),
                    "data": ts,
                    "dateRange": DATA_STORE.get("date_range", {}),
                })


class HeatmapHandler(BaseHandler):
    """GET /api/heatmap?sensor=co2&room=building/floor/room"""
    def get(self):
        if not DATA_STORE["loaded"]:
            self.write_json({"error": "No data"})
            return
        sensor = self.get_argument("sensor", default="co2")
        room = self.get_argument("room", default=None)
        if room:
            hm = DATA_STORE.get("heatmap_rooms", {}).get(room, {}).get(sensor, {})
        else:
            hm = DATA_STORE.get("heatmap_global", {}).get(sensor, {})
        self.write_json({"sensor": sensor, "room": room, "matrix": hm})


class Timeseries15Handler(BaseHandler):
    """GET /api/timeseries15?room=building/floor/room&sensor=co2"""
    def get(self):
        if not DATA_STORE["loaded"]:
            self.write_json({"error": "No data", "data": []})
            return
        room = self.get_argument("room", default=None)
        sensor = self.get_argument("sensor", default=None)
        if not room:
            self.write_json({"error": "room parameter required"})
            return
        room_ts = DATA_STORE.get("room_ts_15min", {}).get(room, {})
        if sensor:
            self.write_json({"room": room, "sensor": sensor, "data": room_ts.get(sensor, [])})
        else:
            self.write_json({"room": room, "sensors": list(room_ts.keys()), "data": room_ts})


class FloorSnapshotHandler(BaseHandler):
    """GET /api/floor-snapshot?floor=building/floor&sensor=co2&time=ISO"""
    def get(self):
        if not DATA_STORE["loaded"]:
            self.write_json({"error": "No data"})
            return
        floor_key = self.get_argument("floor", default=None)
        sensor = self.get_argument("sensor", default="co2")
        ts = self.get_argument("time", default=None)

        if not floor_key:
            self.write_json({"error": "floor parameter required"})
            return

        room_ids = DATA_STORE.get("floor_sensors", {}).get(floor_key, [])
        room_ts_15min = DATA_STORE.get("room_ts_15min", {})

        snapshot = []
        for room_id in room_ids:
            rts = room_ts_15min.get(room_id, {}).get(sensor, [])
            if not rts:
                continue
            if ts:
                # Find closest timestamp
                val = None
                for pt in rts:
                    if pt["t"] == ts:
                        val = pt["v"]
                        break
                    elif pt["t"] <= ts:
                        val = pt["v"]
                if val is None and rts:
                    val = rts[-1]["v"]
            else:
                # Average over all time
                val = round(sum(pt["v"] for pt in rts) / len(rts), 1)

            meta = DATA_STORE.get("rooms_meta", {}).get(room_id, {})
            snapshot.append({
                "room_id": room_id,
                "room_name": meta.get("name", room_id.split("/")[-1]),
                "room_type": meta.get("room_type", "autre"),
                "value": val,
            })

        self.write_json({"floor": floor_key, "sensor": sensor, "time": ts, "rooms": snapshot})


class FloorPlanUploadHandler(BaseHandler):
    """POST /api/floor-plan — upload PNG for a floor"""
    def post(self):
        floor_slug = self.get_argument("floor", default=None)
        if not floor_slug:
            self.set_status(400)
            self.write_json({"error": "floor parameter required"})
            return
        if "file" not in self.request.files:
            self.set_status(400)
            self.write_json({"error": "Aucun fichier recu."})
            return

        f = self.request.files["file"][0]
        plans_dir = os.path.join(BASE_DIR, "public", "plans")
        os.makedirs(plans_dir, exist_ok=True)
        out_path = os.path.join(plans_dir, f"{floor_slug}.png")
        with open(out_path, "wb") as out:
            out.write(f["body"])
        print(f"[FloorPlan] {floor_slug}.png sauvegarde ({len(f['body'])/1024:.0f} Ko)")
        self.write_json({"status": "ok", "floor": floor_slug, "path": f"/public/plans/{floor_slug}.png"})


class SensorPositionsHandler(BaseHandler):
    """GET/POST /api/sensor-positions — load/save sensor (x,y) on floor plans"""
    def get(self):
        pos_path = os.path.join(BASE_DIR, "data", "sensor_positions.json")
        if os.path.exists(pos_path):
            with open(pos_path, "r") as f:
                self.write_json(json.load(f))
        else:
            self.write_json({})

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body)
            pos_path = os.path.join(BASE_DIR, "data", "sensor_positions.json")
            with open(pos_path, "w") as f:
                json.dump(body, f, ensure_ascii=False, indent=2)
            self.write_json({"status": "ok"})
        except Exception as e:
            self.set_status(400)
            self.write_json({"error": str(e)})


class SensorZonesHandler(BaseHandler):
    """GET/POST /api/sensor-zones — load/save zone rectangles per sensor on floor plans"""
    def get(self):
        zones_path = os.path.join(BASE_DIR, "data", "sensor_zones.json")
        if os.path.exists(zones_path):
            with open(zones_path, "r") as f:
                self.write_json(json.load(f))
        else:
            self.write_json({})

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body)
            zones_path = os.path.join(BASE_DIR, "data", "sensor_zones.json")
            with open(zones_path, "w") as f:
                json.dump(body, f, ensure_ascii=False, indent=2)
            self.write_json({"status": "ok"})
        except Exception as e:
            self.set_status(400)
            self.write_json({"error": str(e)})


class ImpactRecalcHandler(BaseHandler):
    """POST /api/impact-recalc — Recalcule l'impact avec paramètres personnalisés.

    Body JSON:
    {
      "mode": "general" | "occupation",       // mode d'affichage
      "occupation_threshold": 10,              // seuil occupation (%) — mode occupation uniquement
      "overrides": {                           // overrides par purifier_sn (optionnel)
        "OXS-046": {
          "analysis_start": "2026-01-10T00:00:00+01:00",   // override date début analyse
          "analysis_end": "2026-03-15T00:00:00+01:00",     // override date fin (retrait réel)
        }
      }
    }
    """

    def post(self):
        if not DATA_STORE.get("loaded"):
            self.write_json({"error": "No data loaded"})
            return

        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            body = {}

        mode = body.get("mode", "general")  # "general" or "occupation"
        occ_threshold = float(body.get("occupation_threshold", 10))
        overrides = body.get("overrides", {})

        try:
            result = self._compute_impact(mode, occ_threshold, overrides)
            self.write_json(result)
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})

    def _compute_impact(self, mode, occ_threshold, overrides):
        """Pipeline de recalcul impact:
        1. Charger installations
        2. Pour chaque purificateur: appliquer overrides de dates
        3. Filtrer données par période valide
        4. Si mode occupation: filtrer par seuil d'occupation
        5. Calculer métriques avant/après
        6. Construire timeseries
        7. Agréger le summary global
        """
        installations_path = os.path.join(BASE_DIR, "data", "installations.json")
        if not os.path.exists(installations_path):
            return {"rooms": [], "summary": {}, "mode": mode, "error": "installations.json introuvable"}

        with open(installations_path, "r", encoding="utf-8") as f:
            installations = json.load(f)

        purifiers = [i for i in installations if i.get("deviceType") == "purifier"]

        # We need the raw sorted dataframe — stored during process_csv
        df_sorted = DATA_STORE.get("_df_sorted")
        if df_sorted is None:
            return {"rooms": [], "summary": {}, "mode": mode, "error": "Donnees brutes non disponibles. Re-uploadez le CSV."}

        impact_sensors = ["co2", "voc", "concentration_PM2_5", "concentration_PM10", "humidity"]
        impact_rooms = []

        for purifier in purifiers:
            p_sn = purifier["deviceSN"]
            p_floor = purifier["path"]["floor"]
            p_room = purifier["path"]["room"]
            p_building = purifier["path"]["building"]
            room_key = f"{p_building}/{p_floor}/{p_room}"

            # Base dates from installations.json
            p_installed = pd.Timestamp(purifier["installedAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")
            p_uninstalled = None
            if purifier.get("uninstalledAt"):
                p_uninstalled = pd.Timestamp(purifier["uninstalledAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")

            # Apply overrides if present
            ovr = overrides.get(p_sn, {})
            if ovr.get("analysis_start"):
                try:
                    p_installed = pd.Timestamp(ovr["analysis_start"]).tz_convert("Europe/Paris")
                except:
                    p_installed = pd.Timestamp(ovr["analysis_start"], tz="Europe/Paris")
            if ovr.get("analysis_end"):
                try:
                    p_uninstalled = pd.Timestamp(ovr["analysis_end"]).tz_convert("Europe/Paris")
                except:
                    p_uninstalled = pd.Timestamp(ovr["analysis_end"], tz="Europe/Paris")

            # Room matching (reuse same flexible logic)
            room_df = df_sorted[
                (df_sorted["building"] == p_building) &
                (df_sorted["floor"] == p_floor) &
                (df_sorted["room"] == p_room)
            ]
            match_type = "exact"

            if room_df.empty:
                base_room = p_room.replace("-oxylon", "").rstrip("-")
                base_clean = re.sub(r'-m\d+(-m\d+)?$', '', base_room)
                floor_df = df_sorted[
                    (df_sorted["building"] == p_building) &
                    (df_sorted["floor"] == p_floor)
                ]
                floor_rooms_in_csv = set(floor_df["room"].unique())
                matching_rooms = [r for r in floor_rooms_in_csv if base_clean in r or r in base_clean]
                if not matching_rooms:
                    prefix = base_clean.split("-")[0] + "-" + base_clean.split("-")[1] if "-" in base_clean else base_clean
                    matching_rooms = [r for r in floor_rooms_in_csv if r.startswith(prefix)]
                if matching_rooms:
                    room_df = floor_df[floor_df["room"].isin(matching_rooms)]
                    match_type = "partial"
                elif not floor_df.empty:
                    room_df = floor_df
                    match_type = "floor"

            if room_df.empty:
                continue

            # ── Step 3: Filter by valid period ──
            df_before = room_df[room_df["time"] < p_installed]
            df_after = room_df[room_df["time"] >= p_installed]
            if p_uninstalled:
                df_after = df_after[df_after["time"] < p_uninstalled]

            # ── Step 4: If occupation mode, filter by occupancy_rate ──
            has_occupation = False
            occ_info = None
            if mode == "occupation":
                occ_before = df_before[df_before["sensor"] == "occupancy_rate"]
                occ_after = df_after[df_after["sensor"] == "occupancy_rate"]

                if occ_before.empty and occ_after.empty:
                    # No occupancy data for this room
                    occ_info = "no_data"
                else:
                    has_occupation = True
                    # Get timestamps where occupation > threshold
                    occ_all = room_df[
                        (room_df["sensor"] == "occupancy_rate") &
                        (room_df["value"] > occ_threshold)
                    ]
                    if occ_all.empty:
                        occ_info = "always_below_threshold"
                    else:
                        # Build occupied hour set for fast lookup
                        occupied_hours = set(occ_all["time"].dt.floor("h"))

                        # Filter before/after to only occupied hours
                        df_before = df_before[df_before["time"].dt.floor("h").isin(occupied_hours)]
                        df_after = df_after[df_after["time"].dt.floor("h").isin(occupied_hours)]

                        if df_before.empty or df_after.empty:
                            occ_info = "insufficient_occupied_data"

            if df_before.empty or df_after.empty:
                # Still build the room entry but with empty metrics
                room_impact = {
                    "room_id": room_key,
                    "room_name": slug_to_label(p_room),
                    "floor": slug_to_label(p_floor),
                    "building": slug_to_label(p_building),
                    "purifier_sn": p_sn,
                    "installed_at": p_installed.isoformat(),
                    "uninstalled_at": p_uninstalled.isoformat() if p_uninstalled else None,
                    "days_before": 0,
                    "days_after": 0,
                    "match_type": match_type,
                    "metrics": {},
                    "timeseries": {},
                    "occupation_status": occ_info or ("ok" if has_occupation else None),
                }
                impact_rooms.append(room_impact)
                continue

            # ── Step 5: Compute metrics ──
            room_impact = {
                "room_id": room_key,
                "room_name": slug_to_label(p_room),
                "floor": slug_to_label(p_floor),
                "building": slug_to_label(p_building),
                "purifier_sn": p_sn,
                "installed_at": p_installed.isoformat(),
                "uninstalled_at": p_uninstalled.isoformat() if p_uninstalled else None,
                "days_before": (p_installed - df_before["time"].min()).days,
                "days_after": ((p_uninstalled or df_after["time"].max()) - p_installed).days,
                "match_type": match_type,
                "metrics": {},
                "timeseries": {},
                "occupation_status": "ok" if has_occupation else None,
            }

            for sensor in impact_sensors:
                s_before = df_before[df_before["sensor"] == sensor]["value"]
                s_after = df_after[df_after["sensor"] == sensor]["value"]

                if s_before.empty or s_after.empty:
                    continue

                mean_before = float(s_before.mean())
                mean_after = float(s_after.mean())
                p90_before = float(np.percentile(s_before, 90))
                p90_after = float(np.percentile(s_after, 90))
                max_before = float(s_before.max())
                max_after = float(s_after.max())

                delta_mean = mean_after - mean_before
                delta_pct = round((delta_mean / mean_before) * 100, 1) if mean_before != 0 else 0

                cfg = HQE.get(sensor, {})
                level_before = hqe_level(sensor, mean_before)
                level_after = hqe_level(sensor, mean_after)

                if sensor == "co2":
                    improved = False
                    purifier_relevant = False
                elif sensor == "humidity":
                    improved = abs(mean_after - 50) < abs(mean_before - 50)
                    purifier_relevant = True
                else:
                    improved = delta_mean < 0
                    purifier_relevant = True

                room_impact["metrics"][sensor] = {
                    "sensor": sensor,
                    "unit": cfg.get("unit", ""),
                    "before": {"mean": round(mean_before, 1), "p90": round(p90_before, 1), "max": round(max_before, 1), "level": level_before},
                    "after": {"mean": round(mean_after, 1), "p90": round(p90_after, 1), "max": round(max_after, 1), "level": level_after},
                    "delta_mean": round(delta_mean, 1),
                    "delta_pct": round(delta_pct, 1),
                    "improved": improved,
                    "purifier_relevant": purifier_relevant,
                }

            # ── Step 6: Timeseries ──
            for sensor in impact_sensors:
                # Use the period-filtered data (before + after combined)
                s_combined = pd.concat([
                    df_before[df_before["sensor"] == sensor],
                    df_after[df_after["sensor"] == sensor],
                ])
                if s_combined.empty:
                    continue
                s_combined = s_combined.sort_values("time")
                s_combined["hour"] = s_combined["time"].dt.floor("h")
                hourly = s_combined.groupby("hour")["value"].mean().reset_index()
                hourly.sort_values("hour", inplace=True)
                if len(hourly) > 1500:
                    step = len(hourly) // 1500
                    hourly = hourly.iloc[::step]
                room_impact["timeseries"][sensor] = [
                    {
                        "t": row["hour"].isoformat(),
                        "v": round(row["value"], 2),
                        "p": "before" if row["hour"] < p_installed else "after",
                    }
                    for _, row in hourly.iterrows()
                ]

            if room_impact["metrics"]:
                impact_rooms.append(room_impact)

        # ── Step 7: Global summary ──
        summary_metrics = {}
        for sensor in impact_sensors:
            deltas = []
            improved_count = 0
            for r in impact_rooms:
                m = r["metrics"].get(sensor)
                if m:
                    deltas.append(m["delta_pct"])
                    if m["improved"]:
                        improved_count += 1
            if deltas:
                summary_metrics[sensor] = {
                    "avg_delta_pct": round(sum(deltas) / len(deltas), 1),
                    "rooms_improved": improved_count,
                    "rooms_total": len(deltas),
                }

        return {
            "rooms": impact_rooms,
            "total_purifiers": len(purifiers),
            "total_rooms_analyzed": len([r for r in impact_rooms if r["metrics"]]),
            "summary": summary_metrics,
            "mode": mode,
            "occupation_threshold": occ_threshold if mode == "occupation" else None,
        }


# ═══════════════════════════════════════════════════════════════════════
# AIR EXTERIEUR — Handlers
# ═══════════════════════════════════════════════════════════════════════

class OutdoorConfigHandler(BaseHandler):
    """GET /api/outdoor/config — Configuration air extérieur du site."""

    def get(self):
        config = outdoor_air.load_outdoor_config()
        # Include date range from indoor data
        date_range = DATA_STORE.get("date_range", {})
        config["indoor_date_range"] = date_range
        # Include env credential status (never expose actual values)
        creds = outdoor_air.get_env_credentials()
        config["credentials_status"] = {
            "airparif_api_key": bool(creds.get("airparif_api_key")),
        }
        self.write_json(config)


class OutdoorConfigSaveHandler(BaseHandler):
    """POST /api/outdoor/config — Sauvegarder config (API keys, adresse)."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            body = {}

        config = outdoor_air.load_outdoor_config()

        # Update API keys if provided
        if "api_keys" in body:
            config["api_keys"] = {**config.get("api_keys", {}), **body["api_keys"]}

        # Update site address if provided
        site_id = body.get("site_id")
        if site_id and "address" in body:
            if "sites" not in config:
                config["sites"] = {}
            if site_id not in config["sites"]:
                config["sites"][site_id] = {}
            config["sites"][site_id]["address"] = body["address"]

        outdoor_air.save_outdoor_config(config)
        self.write_json({"status": "ok"})


class OutdoorGeocodeHandler(BaseHandler):
    """POST /api/outdoor/geocode — Géocoder une adresse."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            self.set_status(400)
            self.write_json({"error": "Corps JSON invalide"})
            return

        address = body.get("address", "")
        if not address:
            self.set_status(400)
            self.write_json({"error": "Adresse requise"})
            return

        postcode = body.get("postcode")
        city = body.get("city")

        try:
            result = outdoor_air.geocode_address(address, postcode=postcode, city=city)
            self.write_json(result)
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})


class OutdoorSetupHandler(BaseHandler):
    """POST /api/outdoor/setup — Setup complet : géocodage + recherche stations + sélection."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            self.set_status(400)
            self.write_json({"error": "Corps JSON invalide"})
            return

        site_id = body.get("site_id", "")
        address = body.get("address", "")
        if not site_id or not address:
            self.set_status(400)
            self.write_json({"error": "site_id et address requis"})
            return

        postcode = body.get("postcode")
        city = body.get("city")
        api_keys = body.get("api_keys", {})

        # Merge with stored API keys
        config = outdoor_air.load_outdoor_config()
        stored_keys = config.get("api_keys", {})
        merged_keys = {**stored_keys, **api_keys}

        try:
            result = outdoor_air.setup_outdoor_for_site(
                site_id=site_id,
                address=address,
                postcode=postcode,
                city=city,
                api_keys=merged_keys,
            )

            # Also store the indoor date range for later fetching
            date_range = DATA_STORE.get("date_range", {})
            if date_range:
                config = outdoor_air.load_outdoor_config()
                site_cfg = config.get("sites", {}).get(site_id, {})
                site_cfg["data_date_range"] = date_range
                config["sites"][site_id] = site_cfg
                outdoor_air.save_outdoor_config(config)

            self.write_json(result)
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})


class OutdoorSearchStationsHandler(BaseHandler):
    """POST /api/outdoor/search-stations — Rechercher des stations proches."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            self.set_status(400)
            self.write_json({"error": "Corps JSON invalide"})
            return

        lat = body.get("lat")
        lon = body.get("lon")
        if lat is None or lon is None:
            self.set_status(400)
            self.write_json({"error": "lat et lon requis"})
            return

        radius_km = body.get("radius_km", 50)
        pollutants = body.get("pollutants", ["pm25", "pm10"])
        provider_name = body.get("provider", "openaq")

        config = outdoor_air.load_outdoor_config()
        api_keys = config.get("api_keys", {})

        try:
            provider = outdoor_air.get_provider(provider_name, api_keys)
            candidates = provider.search_stations(lat, lon, radius_km=radius_km, pollutants=pollutants)

            # Score all candidates
            for c in candidates:
                scored = outdoor_air.select_best_outdoor_source(lat, lon, [c], pollutants=pollutants)
                if scored:
                    c["selection_score"] = scored.get("selection_score", 0)

            self.write_json({
                "status": "ok",
                "candidates": candidates,
                "count": len(candidates),
            })
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})


class OutdoorSelectSourceHandler(BaseHandler):
    """POST /api/outdoor/select-source — Sélectionner manuellement une source."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            self.set_status(400)
            self.write_json({"error": "Corps JSON invalide"})
            return

        site_id = body.get("site_id")
        station = body.get("station")  # Full station object
        if not site_id or not station:
            self.set_status(400)
            self.write_json({"error": "site_id et station requis"})
            return

        config = outdoor_air.load_outdoor_config()
        site_cfg = config.get("sites", {}).get(site_id, {})
        site_cfg["outdoor_source"] = {
            "id": station["id"],
            "provider": station.get("provider"),
            "name": station.get("name"),
            "station_type": station.get("station_type"),
            "lat": station.get("lat"),
            "lon": station.get("lon"),
            "distance_km": station.get("distance_km"),
            "distance_m": station.get("distance_m"),
            "pollutants_available": station.get("pollutants_available", []),
            "selection_score": station.get("selection_score"),
            "selection_reason": "Sélection manuelle",
            "is_active": True,
            "selected_at": outdoor_air._now_iso(),
        }
        config["sites"][site_id] = site_cfg
        outdoor_air.save_outdoor_config(config)

        self.write_json({"status": "ok", "source": site_cfg["outdoor_source"]})


class OutdoorFetchDataHandler(BaseHandler):
    """POST /api/outdoor/fetch-data — Récupérer les mesures extérieures."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            body = {}

        site_id = body.get("site_id", "")
        if not site_id:
            self.set_status(400)
            self.write_json({"error": "site_id requis"})
            return

        try:
            result = outdoor_air.fetch_outdoor_data(site_id)
            self.write_json(result)
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})


class OutdoorCompareHandler(BaseHandler):
    """POST /api/outdoor/compare — Comparer intérieur / extérieur."""

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            body = {}

        site_id = body.get("site_id", "")
        if not site_id:
            self.set_status(400)
            self.write_json({"error": "site_id requis"})
            return

        if not DATA_STORE.get("loaded"):
            self.set_status(400)
            self.write_json({"error": "Aucune donnée intérieure chargée"})
            return

        # Build indoor data for comparison (timeseries by sensor)
        indoor_ts = DATA_STORE.get("timeseries", {})
        options = {
            "pollutants": body.get("pollutants", ["pm25", "pm10"]),
            "granularity": body.get("granularity", "hourly"),
        }

        try:
            result = outdoor_air.compare_indoor_outdoor(site_id, indoor_ts, options)
            self.write_json(result)
        except Exception as e:
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"error": str(e)})


class OutdoorComparisonDataHandler(BaseHandler):
    """GET /api/outdoor/comparison — Récupérer la dernière comparaison."""

    def get(self):
        site_id = self.get_argument("site_id", "")
        comparisons = outdoor_air.load_outdoor_comparisons()

        if site_id:
            site_comparisons = [c for c in comparisons.get("comparisons", []) if c.get("site_id") == site_id]
            if site_comparisons:
                self.write_json(site_comparisons[-1])  # Most recent
            else:
                self.write_json({"status": "no_comparison", "site_id": site_id})
        else:
            self.write_json(comparisons)


class OutdoorDiagnosticHandler(BaseHandler):
    """GET /api/outdoor/diagnostic — Diagnostic complet des providers."""

    def get(self):
        creds = outdoor_air.get_env_credentials()
        diag = {
            "credentials": {
                "airparif_api_key": bool(creds.get("airparif_api_key")),
            },
            "providers": {},
            "env_file": os.path.exists(os.path.join(outdoor_air.BASE_DIR, ".env")),
        }

        # Open-Meteo (primary, always available, no auth)
        diag["providers"]["open_meteo"] = {
            "auth_status": "ok",
            "auth_method": "aucune (API ouverte, sans clé)",
            "has_credentials": True,
            "is_primary": True,
            "description": "Données CAMS européennes, résolution 11 km, historique 92 jours",
        }

        # Atmo HDF WFS (no auth needed)
        diag["providers"]["atmo_hdf_wfs"] = {
            "auth_status": "ok",
            "auth_method": "aucune (WFS public)",
            "has_credentials": True,
        }

        # Test Airparif auth
        try:
            airparif = outdoor_air.AirparifProvider(api_key=creds.get("airparif_api_key", ""))
            auth = airparif.authenticate()
            diag["providers"]["airparif"] = {
                "auth_status": auth.get("status"),
                "auth_method": auth.get("method"),
                "auth_error": auth.get("error"),
                "has_credentials": bool(creds.get("airparif_api_key")),
            }
        except Exception as e:
            diag["providers"]["airparif"] = {"auth_status": "error", "auth_error": str(e)}

        # OpenAQ (always available)
        diag["providers"]["openaq"] = {
            "auth_status": "ok",
            "auth_method": "aucune (API ouverte)",
            "has_credentials": True,
        }

        self.write_json(diag)


# ─── Impact & Value computation (standalone, CO2-based occupancy) ────

IV_IAQ_WEIGHTS = {
    "voc": 0.40,
    "concentration_PM2_5": 0.30,
    "concentration_PM10": 0.15,
    "humidity": 0.15,
}
IV_IAQ_WORST = {
    "voc": 1500.0,           # µg/m³ — valeur où score = 0
    "concentration_PM2_5": 75.0,   # µg/m³
    "concentration_PM10": 150.0,   # µg/m³
    "humidity": 50.0,              # écart à 50% confort
}
IV_SENSOR_LABELS = {
    "voc": "COV", "concentration_PM2_5": "PM2.5",
    "concentration_PM10": "PM10", "humidity": "Humidite",
}
IV_CO2_OCCUPIED_DELTA = 75  # ppm above rolling baseline = occupied


def iv_detect_occupied_hours(room_df):
    """Detect occupied hours using CO2 dynamic baseline.

    baseline = rolling_min(CO2, 24h window)
    occupied = CO2 > baseline + 75 ppm

    Returns: set of hourly timestamps where occupation is detected,
             and (total_hours, occupied_hours) for stats.
    """
    co2_df = room_df[room_df["sensor"] == "co2"].copy()
    if co2_df.empty:
        return None, 0, 0  # no CO2 data — cannot detect

    co2_df = co2_df.sort_values("time")
    co2_df["hour"] = co2_df["time"].dt.floor("h")

    # Hourly mean CO2
    hourly = co2_df.groupby("hour")["value"].mean().reset_index()
    hourly = hourly.sort_values("hour").reset_index(drop=True)

    if len(hourly) < 2:
        return None, 0, 0

    # Rolling minimum over 24h window (baseline = empty-room CO2)
    # Use 24 periods (= 24 hours) rolling min
    hourly["baseline"] = hourly["value"].rolling(window=24, min_periods=1).min()
    hourly["occupied"] = hourly["value"] > (hourly["baseline"] + IV_CO2_OCCUPIED_DELTA)

    occupied_mask = hourly[hourly["occupied"]]
    occupied_hours = set(occupied_mask["hour"])
    total_h = len(hourly)
    occ_h = len(occupied_hours)

    return occupied_hours, total_h, occ_h


def iv_compute_exposure_from_df(df_period, sensors=None):
    """Compute % of data points in degraded conditions from a raw DataFrame slice."""
    if sensors is None:
        sensors = ["concentration_PM2_5", "concentration_PM10", "voc", "humidity"]
    total = 0
    degraded = 0
    for sensor in sensors:
        s_df = df_period[df_period["sensor"] == sensor]
        if s_df.empty:
            continue
        cfg = HQE.get(sensor, {})
        vals = s_df["value"].values
        total += len(vals)
        if sensor == "humidity":
            lo = cfg.get("acceptable_min", 30)
            hi = cfg.get("acceptable_max", 70)
            degraded += int(((vals < lo) | (vals > hi)).sum())
        else:
            thresh = cfg.get("acceptable", 999999)
            degraded += int((vals > thresh).sum())
    if total == 0:
        return 0.0
    return round(100.0 * degraded / total, 1)


def iv_compute_iaq_score(df_period):
    """Compute IAQ score (0-100) from a DataFrame slice.

    Returns: (global_score, breakdown_dict)
    breakdown_dict: {sensor: {subscore, weight, mean, label}}
    """
    score = 0.0
    weight_sum = 0.0
    breakdown = {}
    for sensor, weight in IV_IAQ_WEIGHTS.items():
        s_vals = df_period[df_period["sensor"] == sensor]["value"]
        if s_vals.empty:
            continue
        mean_val = float(s_vals.mean())
        weight_sum += weight
        worst = IV_IAQ_WORST[sensor]
        if sensor == "humidity":
            dev = abs(mean_val - 50.0)
            sub = max(0.0, 100.0 * (1.0 - dev / worst))
        else:
            sub = max(0.0, 100.0 * (1.0 - mean_val / worst))
        score += weight * sub
        breakdown[sensor] = {
            "subscore": round(sub, 1),
            "weight": weight,
            "mean": round(mean_val, 1),
            "label": IV_SENSOR_LABELS.get(sensor, sensor),
        }
    if weight_sum > 0 and weight_sum < 1.0:
        score /= weight_sum
    return round(min(100.0, max(0.0, score)), 1), breakdown


def iv_compute():
    """Full Impact & Value computation with CO2-based occupancy detection."""
    installations_path = os.path.join(BASE_DIR, "data", "installations.json")
    if not os.path.exists(installations_path):
        return {"success": False, "error": "installations.json introuvable", "rooms": []}

    df_sorted = DATA_STORE.get("_df_sorted")
    if df_sorted is None:
        return {"success": False, "error": "Donnees brutes non disponibles. Re-uploadez le CSV.", "rooms": []}

    with open(installations_path, "r", encoding="utf-8") as f:
        installations = json.load(f)

    purifiers = [i for i in installations if i.get("deviceType") == "purifier"]
    if not purifiers:
        return {"success": False, "error": "Aucun purificateur dans installations.json", "rooms": []}

    print(f"[ImpactValue] {len(purifiers)} purifiers, {len(df_sorted)} total rows")

    room_results = []

    for purifier in purifiers:
        p_sn = purifier["deviceSN"]
        p_floor = purifier["path"]["floor"]
        p_room = purifier["path"]["room"]
        p_building = purifier["path"]["building"]
        room_key = f"{p_building}/{p_floor}/{p_room}"

        p_installed = pd.Timestamp(purifier["installedAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")
        p_uninstalled = None
        if purifier.get("uninstalledAt"):
            p_uninstalled = pd.Timestamp(purifier["uninstalledAt"], unit="ms", tz="UTC").tz_convert("Europe/Paris")

        # ── Room matching (same flexible logic as ImpactRecalcHandler) ──
        room_df = df_sorted[
            (df_sorted["building"] == p_building) &
            (df_sorted["floor"] == p_floor) &
            (df_sorted["room"] == p_room)
        ]
        match_type = "exact"

        if room_df.empty:
            base_room = p_room.replace("-oxylon", "").rstrip("-")
            base_clean = re.sub(r'-m\d+(-m\d+)?$', '', base_room)
            floor_df = df_sorted[
                (df_sorted["building"] == p_building) &
                (df_sorted["floor"] == p_floor)
            ]
            floor_rooms = set(floor_df["room"].unique())
            matching = [r for r in floor_rooms if base_clean in r or r in base_clean]
            if not matching and "-" in base_clean:
                prefix = base_clean.split("-")[0] + "-" + base_clean.split("-")[1]
                matching = [r for r in floor_rooms if r.startswith(prefix)]
            if matching:
                room_df = floor_df[floor_df["room"].isin(matching)]
                match_type = "partial"
            elif not floor_df.empty:
                room_df = floor_df
                match_type = "floor"

        if room_df.empty:
            print(f"[ImpactValue] {room_key} — no data found, skip")
            continue

        # ── CO2-based occupancy detection ──
        occupied_hours, total_hours, occ_hours = iv_detect_occupied_hours(room_df)
        has_occupancy = occupied_hours is not None
        occ_pct = round(100.0 * occ_hours / total_hours, 1) if total_hours > 0 and has_occupancy else 0

        print(f"[ImpactValue] {room_key} ({p_sn}): match={match_type}, "
              f"rows={len(room_df)}, occupancy={occ_hours}/{total_hours}h ({occ_pct}%)")

        # ── Split before / after ──
        df_before_all = room_df[room_df["time"] < p_installed]
        df_after_all = room_df[room_df["time"] >= p_installed]
        if p_uninstalled:
            df_after_all = df_after_all[df_after_all["time"] < p_uninstalled]

        if df_before_all.empty or df_after_all.empty:
            print(f"[ImpactValue]   insufficient before/after data, skip")
            continue

        # ── Filter to occupied hours only ──
        if has_occupancy and len(occupied_hours) > 0:
            df_before_all_h = df_before_all.copy()
            df_before_all_h["hour"] = df_before_all_h["time"].dt.floor("h")
            df_before = df_before_all_h[df_before_all_h["hour"].isin(occupied_hours)].drop(columns=["hour"])

            df_after_all_h = df_after_all.copy()
            df_after_all_h["hour"] = df_after_all_h["time"].dt.floor("h")
            df_after = df_after_all_h[df_after_all_h["hour"].isin(occupied_hours)].drop(columns=["hour"])
        else:
            # No CO2 data — use all data as fallback
            df_before = df_before_all
            df_after = df_after_all

        if df_before.empty or df_after.empty:
            print(f"[ImpactValue]   no occupied data in before or after period, skip")
            continue

        # ── Exposure during occupation (PRIMARY KPI) ──
        exp_before = iv_compute_exposure_from_df(df_before)
        exp_after = iv_compute_exposure_from_df(df_after)

        # Per-sensor exposure (for finding worst pollutant)
        per_sensor_exp_before = {}
        per_sensor_exp_after = {}
        for s in ["concentration_PM2_5", "concentration_PM10", "voc", "humidity"]:
            per_sensor_exp_before[s] = iv_compute_exposure_from_df(df_before, sensors=[s])
            per_sensor_exp_after[s] = iv_compute_exposure_from_df(df_after, sensors=[s])

        # ── IAQ score (SECONDARY) with breakdown ──
        iaq_before, breakdown_before = iv_compute_iaq_score(df_before)
        iaq_after, breakdown_after = iv_compute_iaq_score(df_after)

        # ── Per-sensor KPIs during occupation ──
        sensor_kpis = {}
        for sensor in ["concentration_PM2_5", "concentration_PM10", "voc"]:
            s_b = df_before[df_before["sensor"] == sensor]["value"]
            s_a = df_after[df_after["sensor"] == sensor]["value"]
            if s_b.empty or s_a.empty:
                continue
            mean_b = float(s_b.mean())
            mean_a = float(s_a.mean())
            p90_b = float(np.percentile(s_b, 90))
            p90_a = float(np.percentile(s_a, 90))
            peak_b = float(s_b.max())
            peak_a = float(s_a.max())
            delta_pct = round((mean_a - mean_b) / mean_b * 100, 1) if mean_b != 0 else 0
            sensor_kpis[sensor] = {
                "mean_before": round(mean_b, 1),
                "mean_after": round(mean_a, 1),
                "delta_pct": delta_pct,
                "p90_before": round(p90_b, 1),
                "p90_after": round(p90_a, 1),
                "peak_before": round(peak_b, 1),
                "peak_after": round(peak_a, 1),
                "peak_reduction_pct": round((peak_b - peak_a) / peak_b * 100, 1) if peak_b != 0 else 0,
                "improved": mean_a < mean_b,
            }

        is_improved = exp_after < exp_before or iaq_after > iaq_before
        improved_sensors = [s for s, k in sensor_kpis.items() if k["improved"]]

        # Find worst pollutant for this room (highest exposure before)
        worst_pollutant = None
        worst_pollutant_exp = 0
        for s, e in per_sensor_exp_before.items():
            if e > worst_pollutant_exp:
                worst_pollutant_exp = e
                worst_pollutant = s

        room_results.append({
            "room_name": slug_to_label(p_room),
            "floor": slug_to_label(p_floor),
            "building": slug_to_label(p_building),
            "purifier_sn": p_sn,
            "has_occupancy": has_occupancy,
            "occupancy_pct": occ_pct,
            "occupied_hours": occ_hours,
            "total_hours": total_hours,
            "exposure_before": exp_before,
            "exposure_after": exp_after,
            "per_sensor_exp_before": per_sensor_exp_before,
            "per_sensor_exp_after": per_sensor_exp_after,
            "iaq_before": iaq_before,
            "iaq_after": iaq_after,
            "iaq_delta": round(iaq_after - iaq_before, 1),
            "iaq_breakdown_before": breakdown_before,
            "iaq_breakdown_after": breakdown_after,
            "sensor_kpis": sensor_kpis,
            "improved_sensors": improved_sensors,
            "worst_pollutant": worst_pollutant,
            "worst_pollutant_exp_before": worst_pollutant_exp,
            "status": "improved" if is_improved else "stable",
            "data_points_before": len(df_before),
            "data_points_after": len(df_after),
        })

    if not room_results:
        return {"success": False, "error": "Aucune zone avec donnees suffisantes pour l'analyse", "rooms": []}

    # ── Global aggregation ──
    n = len(room_results)
    g_exp_before = round(sum(r["exposure_before"] for r in room_results) / n, 1)
    g_exp_after = round(sum(r["exposure_after"] for r in room_results) / n, 1)
    g_iaq_before = round(sum(r["iaq_before"] for r in room_results) / n, 1)
    g_iaq_after = round(sum(r["iaq_after"] for r in room_results) / n, 1)
    zones_improved = sum(1 for r in room_results if r["status"] == "improved")
    zones_with_occ = sum(1 for r in room_results if r["has_occupancy"])

    # Global per-sensor aggregation
    global_sensor_kpis = {}
    for sensor in ["concentration_PM2_5", "concentration_PM10", "voc"]:
        vals = [r["sensor_kpis"][sensor] for r in room_results if sensor in r["sensor_kpis"]]
        if not vals:
            continue
        global_sensor_kpis[sensor] = {
            "mean_before": round(sum(v["mean_before"] for v in vals) / len(vals), 1),
            "mean_after": round(sum(v["mean_after"] for v in vals) / len(vals), 1),
            "delta_pct": round(sum(v["delta_pct"] for v in vals) / len(vals), 1),
            "peak_before": round(max(v["peak_before"] for v in vals), 1),
            "peak_after": round(max(v["peak_after"] for v in vals), 1),
            "peak_reduction_pct": round(sum(v["peak_reduction_pct"] for v in vals) / len(vals), 1),
            "rooms_improved": sum(1 for v in vals if v["improved"]),
            "rooms_total": len(vals),
        }

    # ── "Before situation" block: worst zone, worst pollutant, worst peak ──
    worst_zone = max(room_results, key=lambda r: r["exposure_before"])
    # Global worst pollutant: highest average per-sensor exposure across all rooms
    pollutant_exp = {}
    for s in ["concentration_PM2_5", "concentration_PM10", "voc", "humidity"]:
        exps = [r["per_sensor_exp_before"].get(s, 0) for r in room_results]
        if exps:
            pollutant_exp[s] = round(sum(exps) / len(exps), 1)
    worst_pollutant_global = max(pollutant_exp, key=pollutant_exp.get) if pollutant_exp else None
    # Worst peak across all rooms (among purifier-relevant pollutants)
    worst_peak_sensor = None
    worst_peak_val = 0
    for sensor in ["concentration_PM2_5", "voc", "concentration_PM10"]:
        for r in room_results:
            sk = r["sensor_kpis"].get(sensor, {})
            if sk.get("peak_before", 0) > worst_peak_val:
                worst_peak_val = sk["peak_before"]
                worst_peak_sensor = sensor
    # Zones at risk = zones with exposure_before > 10%
    zones_at_risk = [r for r in room_results if r["exposure_before"] > 10]

    before_situation = {
        "worst_zone_name": worst_zone["room_name"],
        "worst_zone_floor": worst_zone["floor"],
        "worst_zone_exposure": worst_zone["exposure_before"],
        "worst_pollutant": worst_pollutant_global,
        "worst_pollutant_label": IV_SENSOR_LABELS.get(worst_pollutant_global, ""),
        "worst_pollutant_exposure": pollutant_exp.get(worst_pollutant_global, 0),
        "worst_peak_sensor": worst_peak_sensor,
        "worst_peak_label": IV_SENSOR_LABELS.get(worst_peak_sensor, ""),
        "worst_peak_value": round(worst_peak_val, 1),
        "zones_at_risk_count": len(zones_at_risk),
    }

    # ── "What changed" block: only positive KPIs ──
    exp_reduction_pct = round((g_exp_before - g_exp_after) / g_exp_before * 100, 1) if g_exp_before > 0 else 0
    # Best positive sensor reductions
    hero_kpis = []
    for sensor in ["voc", "concentration_PM2_5"]:  # prioritized order
        sk = global_sensor_kpis.get(sensor)
        if sk and sk["delta_pct"] < 0:  # negative delta = improvement
            hero_kpis.append({
                "sensor": sensor,
                "label": IV_SENSOR_LABELS.get(sensor, sensor),
                "delta_pct": sk["delta_pct"],
                "mean_before": sk["mean_before"],
                "mean_after": sk["mean_after"],
                "peak_before": sk["peak_before"],
                "peak_after": sk["peak_after"],
                "peak_reduction_pct": sk["peak_reduction_pct"],
            })
    # COV peak reduction specifically
    voc_sk = global_sensor_kpis.get("voc", {})
    voc_peak_reduction = voc_sk.get("peak_reduction_pct", 0) if voc_sk else 0
    # Zones brought under target (exposure was >10% before, now <=10%)
    zones_recovered = sum(1 for r in room_results
                          if r["exposure_before"] > 10 and r["exposure_after"] <= 10)

    what_changed = {
        "exposure_reduction_pct": max(0, exp_reduction_pct),
        "exposure_improved": g_exp_before > g_exp_after,
        "voc_peak_reduction_pct": max(0, voc_peak_reduction),
        "hero_kpis": hero_kpis,
        "zones_improved": zones_improved,
        "zones_recovered": zones_recovered,
    }

    # ── Score breakdown (global average of per-room breakdowns) ──
    score_breakdown_before = {}
    score_breakdown_after = {}
    for sensor in IV_IAQ_WEIGHTS:
        bvals = [r["iaq_breakdown_before"][sensor] for r in room_results if sensor in r.get("iaq_breakdown_before", {})]
        avals = [r["iaq_breakdown_after"][sensor] for r in room_results if sensor in r.get("iaq_breakdown_after", {})]
        if bvals:
            score_breakdown_before[sensor] = {
                "subscore": round(sum(v["subscore"] for v in bvals) / len(bvals), 1),
                "weight": IV_IAQ_WEIGHTS[sensor],
                "mean": round(sum(v["mean"] for v in bvals) / len(bvals), 1),
                "label": IV_SENSOR_LABELS.get(sensor, sensor),
            }
        if avals:
            score_breakdown_after[sensor] = {
                "subscore": round(sum(v["subscore"] for v in avals) / len(avals), 1),
                "weight": IV_IAQ_WEIGHTS[sensor],
                "mean": round(sum(v["mean"] for v in avals) / len(avals), 1),
                "label": IV_SENSOR_LABELS.get(sensor, sensor),
            }

    # ── "Why X machines" block ──
    # Each purifier covers one zone. Show which zones needed treatment and why.
    zones_needing_treatment = []
    zones_still_at_risk = []
    for r in room_results:
        # A zone "needed" treatment if exposure_before > 5% or any sensor above "bon"
        needed = r["exposure_before"] > 5
        if not needed:
            for sk_data in r["sensor_kpis"].values():
                cfg = HQE.get(next((s for s in ["concentration_PM2_5", "concentration_PM10", "voc"]
                                    if IV_SENSOR_LABELS.get(s) == sk_data.get("label_unused")), ""), {})
                if sk_data.get("mean_before", 0) > 0:
                    needed = True
                    break
        if needed or r["exposure_before"] > 0:
            reason = []
            if r["exposure_before"] > 10:
                reason.append(f"{r['exposure_before']}% en air degrade")
            for s_key in ["voc", "concentration_PM2_5", "concentration_PM10"]:
                sk_d = r["sensor_kpis"].get(s_key, {})
                pb = sk_d.get("peak_before", 0)
                thresh = HQE.get(s_key, {}).get("acceptable", 9999)
                if pb > thresh:
                    reason.append(f"pics {IV_SENSOR_LABELS.get(s_key, s_key)} a {round(pb)} ug/m3")
            zones_needing_treatment.append({
                "room_name": r["room_name"],
                "floor": r["floor"],
                "exposure_before": r["exposure_before"],
                "exposure_after": r["exposure_after"],
                "reasons": reason if reason else ["niveaux superieurs au seuil Bon"],
                "status": r["status"],
            })
        # Still at risk after treatment?
        if r["exposure_after"] > 10:
            zones_still_at_risk.append({
                "room_name": r["room_name"],
                "exposure_after": r["exposure_after"],
            })

    machine_justification = {
        "total_machines": n,
        "zones_treated": len(zones_needing_treatment),
        "zones_needing_treatment": zones_needing_treatment,
        "zones_still_at_risk": zones_still_at_risk,
        "coverage_complete": len(zones_still_at_risk) == 0,
    }

    print(f"[ImpactValue] Done: {n} rooms, {zones_improved} improved, "
          f"exp {g_exp_before}% -> {g_exp_after}%, iaq {g_iaq_before} -> {g_iaq_after}")

    return {
        "success": True,
        "exposure_before": g_exp_before,
        "exposure_after": g_exp_after,
        "iaq_score_before": g_iaq_before,
        "iaq_score_after": g_iaq_after,
        "iaq_delta": round(g_iaq_after - g_iaq_before, 1),
        "zones_improved": zones_improved,
        "zones_total": n,
        "zones_with_occupancy": zones_with_occ,
        "sensor_kpis": global_sensor_kpis,
        "before_situation": before_situation,
        "what_changed": what_changed,
        "machine_justification": machine_justification,
        "score_breakdown_before": score_breakdown_before,
        "score_breakdown_after": score_breakdown_after,
        "rooms": room_results,
    }


class ImpactValueHandler(BaseHandler):
    """POST /api/impact-value — IAQ score + exposure metrics with CO2-based occupancy."""

    def post(self):
        print("[ImpactValue] === Request received ===")
        try:
            if not DATA_STORE.get("loaded"):
                self.write_json({"success": False, "error": "No data loaded", "rooms": []})
                return

            result = iv_compute()
            self.write_json(result)

        except Exception as e:
            print(f"[ImpactValue] FATAL ERROR: {e}")
            traceback.print_exc()
            try:
                self.set_header("Content-Type", "application/json; charset=utf-8")
                self.write(json.dumps({
                    "success": False,
                    "error": f"Impact computation failed: {str(e)}",
                    "rooms": []
                }, ensure_ascii=False))
            except Exception:
                pass


# ─── Dynamic ROI Engine v3 — Perimeter-based, defendable assumptions ───────

ROI_DEFAULT_PARAMS = {
    # Building & population
    "total_building_surface": 0,    # m2 — full building (0 = not specified)
    "total_employees": 50,          # total headcount in building
    "covered_surface": 0,           # m2 — surface treated by purifiers (0 = auto)
    "exposed_population": 0,        # people in treated zones (0 = auto from total_employees)
    # HR
    "avg_salary": 35000,
    "cost_per_absent_day": 200,
    "avg_sick_days_france": 8,
    # Pricing
    "machine_price": 0,             # EUR per machine (user sets this)
    "number_of_machines": 0,        # 0 = auto from Impact data
    "pricing_model": "opex",        # "capex" | "opex" | "hybrid"
    "amortization_years": 5,
    "hybrid_capex_pct": 50,
    # Scenario
    "scenario": "central",          # "conservative" | "central" | "ambitious"
}

ROI_SCENARIOS = {
    "conservative": {
        "label": "Conservateur",
        "description": "Hypotheses basses — 25% des correlations publiees",
        "multiplier": 0.25,
    },
    "central": {
        "label": "Central",
        "description": "Hypotheses medianes — 50% des correlations publiees",
        "multiplier": 0.50,
    },
    "ambitious": {
        "label": "Ambitieux",
        "description": "Hypotheses hautes — 75% des correlations publiees",
        "multiplier": 0.75,
    },
}

# Base elasticities (before scenario multiplier)
# These are the FULL published correlations; the scenario multiplier scales them down.
ROI_BASE_COEFS = {
    # Absenteeism: ASHRAE — exposure reduction → sick day reduction
    "absenteeism_elasticity": 0.35,
    # Productivity: Harvard COGfx — COV reduction → cognitive gain
    "productivity_cov_weight": 0.05,
    # Productivity: Graff Zivin & Neidell — PM2.5 reduction → productivity
    "productivity_pm25_weight": 0.02,
    # Health: WHO — exposure reduction → health cost reduction
    "health_elasticity": 0.20,
    # Health baseline cost per employee per year (EUR)
    "health_cost_per_employee": 1200,
}

# ── SAFETY CAPS (absolute maximums, never exceeded regardless of scenario) ──
ROI_CAPS = {
    "productivity_gain_pct": 5.0,    # max +5% productivity
    "absenteeism_gain_pct": 3.0,     # max -3% sick day reduction
    "health_gain_pct": 3.0,          # max -3% health cost reduction
    "roi_pct": 500,                  # max 500% ROI
}


def roi_compute(client_params=None):
    """Compute ROI on the TREATED PERIMETER using measured impact data.

    Key principle: all calculations apply to exposed_population only,
    not the full building. The warning makes this explicit.
    """
    if not DATA_STORE.get("loaded"):
        raise ValueError("Aucune donnee CSV chargee.")

    # ── Merge params ──
    params = dict(ROI_DEFAULT_PARAMS)
    if client_params:
        for k in ROI_DEFAULT_PARAMS:
            if k in client_params and client_params[k] is not None:
                try:
                    if k in ("pricing_model", "scenario"):
                        params[k] = str(client_params[k])
                    else:
                        params[k] = float(client_params[k])
                except (TypeError, ValueError):
                    pass

    # ── Scenario ──
    scenario_key = params.get("scenario", "central")
    if scenario_key not in ROI_SCENARIOS:
        scenario_key = "central"
    scenario = ROI_SCENARIOS[scenario_key]
    mult = scenario["multiplier"]

    # Scaled coefficients
    coefs = {k: round(v * mult, 6) if k != "health_cost_per_employee" else v
             for k, v in ROI_BASE_COEFS.items()}

    # ── Get real Impact Value data ──
    try:
        iv_data = iv_compute()
    except Exception as e:
        print(f"[ROI] iv_compute failed: {e}")
        traceback.print_exc()
        raise ValueError(f"Impossible de calculer l'impact: {e}")

    if not iv_data.get("success"):
        raise ValueError("Le calcul d'impact n'a pas abouti.")

    # ── Extract measured improvements ──
    exp_before = iv_data["exposure_before"]
    exp_after = iv_data["exposure_after"]
    delta_exposure = max(0.0, exp_before - exp_after)
    exposure_reduction_rel = round(delta_exposure / max(1, exp_before) * 100, 1)

    sk = iv_data.get("sensor_kpis", {})
    voc_kpi = sk.get("voc", {})
    pm25_kpi = sk.get("concentration_PM2_5", {})
    cov_reduction = abs(voc_kpi.get("delta_pct", 0)) if voc_kpi.get("delta_pct", 0) < 0 else 0
    pm25_reduction = abs(pm25_kpi.get("delta_pct", 0)) if pm25_kpi.get("delta_pct", 0) < 0 else 0

    zones_improved = iv_data.get("zones_improved", 0)
    zones_total = iv_data.get("zones_total", 1)
    mj = iv_data.get("machine_justification", {})
    n_machines_detected = mj.get("total_machines", zones_total)

    # ── Perimeter: population & surface ──
    total_emp = max(1, int(params["total_employees"]))
    n_machines = int(params["number_of_machines"]) if params["number_of_machines"] > 0 else n_machines_detected

    # Exposed population: if user sets it, use it; else prorate from zones
    if params["exposed_population"] > 0:
        exposed_pop = min(total_emp, int(params["exposed_population"]))
    else:
        # Auto: prorate total employees by zones treated / zones total
        exposed_pop = max(1, round(total_emp * zones_total / max(1, zones_total)))

    total_surface = max(0, int(params["total_building_surface"]))
    covered_surface = max(0, int(params["covered_surface"]))
    coverage_pct = round(covered_surface / max(1, total_surface) * 100, 1) if total_surface > 0 else 0

    avg_sal = params["avg_salary"]
    cost_absent = params["cost_per_absent_day"]
    avg_sick = params["avg_sick_days_france"]

    # ── Pricing ──
    machine_price = params["machine_price"]
    pricing_model = params.get("pricing_model", "opex")
    amort_years = max(1, params.get("amortization_years", 5))
    hybrid_pct = max(0, min(100, params.get("hybrid_capex_pct", 50)))
    total_equipment = round(n_machines * machine_price)

    if pricing_model == "capex":
        investment_annual = round(total_equipment / amort_years)
        pricing_label = f"CAPEX: {total_equipment:,.0f} EUR amorti sur {int(amort_years)} ans"
    elif pricing_model == "hybrid":
        capex_part = round(total_equipment * hybrid_pct / 100)
        opex_part = total_equipment - capex_part
        investment_annual = round(capex_part / amort_years + opex_part)
        pricing_label = f"Hybride: {int(hybrid_pct)}% CAPEX + {100 - int(hybrid_pct)}% OPEX"
    else:
        investment_annual = total_equipment
        pricing_label = f"OPEX: {total_equipment:,.0f} EUR/an"

    # ═════════════════════════════════════════════════════════════════════
    # CALCULATIONS — all on exposed_population only
    # ═════════════════════════════════════════════════════════════════════

    # 1. ABSENTEEISM
    #    exposure_reduction_rel% × elasticity × scenario → % sick day reduction
    #    Capped at ROI_CAPS["absenteeism_gain_pct"]
    raw_absent_pct = round(exposure_reduction_rel * coefs["absenteeism_elasticity"] / 100, 4)
    absent_gain_pct = min(ROI_CAPS["absenteeism_gain_pct"], round(raw_absent_pct * 100, 2))
    sick_days_saved_pp = round(avg_sick * absent_gain_pct / 100, 2)
    total_sick_days_saved = round(exposed_pop * sick_days_saved_pp, 1)
    absenteeism_savings = round(total_sick_days_saved * cost_absent)

    # 2. PRODUCTIVITY
    #    COV: cov_reduction% × cov_weight × scenario
    #    PM2.5: pm25_reduction% × pm25_weight × scenario
    #    Capped at ROI_CAPS["productivity_gain_pct"]
    raw_prod_cov = round(cov_reduction * coefs["productivity_cov_weight"], 4)
    raw_prod_pm25 = round(pm25_reduction * coefs["productivity_pm25_weight"], 4)
    raw_prod_total = raw_prod_cov + raw_prod_pm25
    prod_gain_pct = min(ROI_CAPS["productivity_gain_pct"], round(raw_prod_total, 2))
    productivity_savings = round(exposed_pop * avg_sal * prod_gain_pct / 100)

    # 3. HEALTH
    #    exposure_reduction_rel% × health_elasticity × scenario
    #    Capped at ROI_CAPS["health_gain_pct"]
    raw_health_pct = round(exposure_reduction_rel * coefs["health_elasticity"] / 100, 4)
    health_gain_pct = min(ROI_CAPS["health_gain_pct"], round(raw_health_pct * 100, 2))
    health_baseline = round(exposed_pop * coefs["health_cost_per_employee"])
    health_savings = round(health_baseline * health_gain_pct / 100)

    # ── TOTALS ──
    total_savings = absenteeism_savings + productivity_savings + health_savings
    net_benefit = total_savings - investment_annual
    raw_roi = round(net_benefit / max(1, investment_annual) * 100) if investment_annual > 0 else 0
    roi_pct = min(ROI_CAPS["roi_pct"], raw_roi)
    roi_was_capped = raw_roi > ROI_CAPS["roi_pct"]
    payback_months = round(investment_annual / max(1, total_savings / 12), 1) if total_savings > 0 and investment_annual > 0 else 0

    print(f"[ROI] v3 ({scenario_key}): pop={exposed_pop}/{total_emp}, savings={total_savings:,} EUR, "
          f"invest={investment_annual:,} EUR, ROI={roi_pct}% {'(capped)' if roi_was_capped else ''}")

    return {
        "success": True,

        # Echoed parameters
        "params": {
            "total_building_surface": total_surface,
            "total_employees": total_emp,
            "covered_surface": covered_surface,
            "exposed_population": exposed_pop,
            "avg_salary": int(avg_sal),
            "cost_per_absent_day": int(cost_absent),
            "avg_sick_days_france": avg_sick,
            "machine_price": round(machine_price, 2),
            "number_of_machines": n_machines,
            "n_machines_detected": n_machines_detected,
            "pricing_model": pricing_model,
            "amortization_years": int(amort_years),
            "hybrid_capex_pct": int(hybrid_pct),
            "coverage_pct": coverage_pct,
        },

        "scenario": {
            "key": scenario_key,
            "label": scenario["label"],
            "description": scenario["description"],
            "multiplier": mult,
        },

        "measured_inputs": {
            "exposure_before": exp_before,
            "exposure_after": exp_after,
            "delta_exposure": round(delta_exposure, 1),
            "exposure_reduction_rel": exposure_reduction_rel,
            "cov_reduction": round(cov_reduction, 1),
            "cov_mean_before": voc_kpi.get("mean_before", 0),
            "cov_mean_after": voc_kpi.get("mean_after", 0),
            "pm25_reduction": round(pm25_reduction, 1),
            "pm25_mean_before": pm25_kpi.get("mean_before", 0),
            "pm25_mean_after": pm25_kpi.get("mean_after", 0),
            "zones_improved": zones_improved,
            "zones_total": zones_total,
        },

        "absenteeism": {
            "gain_pct": absent_gain_pct,
            "cap": ROI_CAPS["absenteeism_gain_pct"],
            "capped": absent_gain_pct >= ROI_CAPS["absenteeism_gain_pct"],
            "sick_days_saved_pp": sick_days_saved_pp,
            "total_sick_days_saved": total_sick_days_saved,
            "savings": absenteeism_savings,
            "formula": f"{exposure_reduction_rel}% x {coefs['absenteeism_elasticity']} = {absent_gain_pct}% (cap {ROI_CAPS['absenteeism_gain_pct']}%)",
            "source": "ASHRAE — Ventilation & Sick Building Syndrome",
        },

        "productivity": {
            "cov_gain_pct": round(raw_prod_cov, 2),
            "pm25_gain_pct": round(raw_prod_pm25, 2),
            "total_gain_pct": prod_gain_pct,
            "cap": ROI_CAPS["productivity_gain_pct"],
            "capped": prod_gain_pct >= ROI_CAPS["productivity_gain_pct"],
            "savings": productivity_savings,
            "formula": f"COV -{cov_reduction}% x {coefs['productivity_cov_weight']} + PM2.5 -{pm25_reduction}% x {coefs['productivity_pm25_weight']} = +{prod_gain_pct}% (cap {ROI_CAPS['productivity_gain_pct']}%)",
            "source": "Harvard COGfx (Allen et al. 2016), Graff Zivin & Neidell (2012)",
        },

        "health": {
            "gain_pct": health_gain_pct,
            "cap": ROI_CAPS["health_gain_pct"],
            "capped": health_gain_pct >= ROI_CAPS["health_gain_pct"],
            "baseline_cost": health_baseline,
            "savings": health_savings,
            "formula": f"{exposure_reduction_rel}% x {coefs['health_elasticity']} = {health_gain_pct}% (cap {ROI_CAPS['health_gain_pct']}%)",
            "source": "OMS — Lignes directrices qualite de l'air interieur",
        },

        # ── Cost of inaction (what poor air quality costs today) ──
        "cost_of_inaction": {
            "absenteeism_cost": round(exposed_pop * avg_sick * cost_absent),
            "productivity_lost": round(exposed_pop * avg_sal * 0.03),  # 3% baseline loss estimate
            "health_cost": health_baseline,
            "total": round(exposed_pop * avg_sick * cost_absent + exposed_pop * avg_sal * 0.03 + health_baseline),
            "label": f"Cout estime de la mauvaise qualite d'air pour {exposed_pop} personnes exposees",
        },

        # ── Budget section (neutral framing) ──
        "budget": {
            "model": pricing_model,
            "label": pricing_label.replace("CAPEX:", "Budget:").replace("OPEX:", "Budget annuel:").replace("Hybride:", "Budget:"),
            "total_equipment": total_equipment,
            "annual": investment_annual,
        },

        "summary": {
            "total_savings": total_savings,
            "budget_annual": investment_annual,
            "net_opportunity": net_benefit,
            "roi_pct": roi_pct,
            "roi_capped": roi_was_capped,
            "payback_months": payback_months,
            "ratio": round(total_savings / max(1, investment_annual), 1) if investment_annual > 0 else 0,
            # Keep backward compat keys for EcoVadis page
            "investment_annual": investment_annual,
            "net_benefit": net_benefit,
        },

        "caps": ROI_CAPS,

        "disclaimer": "Resultats bases sur les ameliorations mesurees sur les zones traitees uniquement. Les correlations utilisees proviennent de la litterature scientifique publiee (Harvard COGfx, ASHRAE, OMS). L'impact reel peut varier selon le contexte, le type d'activite et les conditions specifiques du batiment.",

        "perimeter_warning": f"Calcul limite au perimetre traite : {exposed_pop} personnes exposees sur {zones_total} zones instrumentees.",

        "sources": [
            "Harvard T.H. Chan COGfx Study (Allen et al. 2016) — COV et performances cognitives",
            "ASHRAE 62.1 — Ventilation, absenteisme et Sick Building Syndrome",
            "OMS — Lignes directrices qualite de l'air interieur et sante",
            "Graff Zivin & Neidell (2012) — PM2.5 et productivite au travail",
        ],
    }


# ─── Energy Drift & Savings Engine ─────────────────────────────────────────

ENERGY_DEFAULT_PARAMS = {
    # Closure schedule
    "weekday_close_hour": 20,       # closed from 20:00
    "weekday_open_hour": 7,         # open from 07:00
    "saturday_closed": True,        # Saturday fully closed
    "sunday_closed": True,          # Sunday fully closed
    # Winter months (1-indexed) for temperature anomaly
    "winter_months": [11, 12, 1, 2, 3],
    # Light anomaly thresholds
    "light_margin_lux": 15,         # above baseline + margin = light on
    "light_min_duration_h": 1.0,    # minimum continuous hours to flag
    "weekend_check_hour": 23,       # Saturday hour to check carryover
    "weekend_check_minute": 30,
    # ── Thermal baseline targets ──
    "temp_target_night": 17.0,              # night target (closed hours)
    "temp_target_day_unoccupied": 19.0,     # daytime without clear occupancy
    "temp_target_occupied": 21.0,           # occupied target
    "temp_target_weekend": 17.0,            # weekend without occupancy
    "temp_overheating_tolerance": 1.0,      # tolerance above target
    "temp_min_duration_h": 0.5,             # 30 min minimum anomaly
    "temp_setback_target": 17.0,            # post-occupancy setback target
    "temp_setback_grace_h": 0.5,            # 30 min grace period post-occupancy
    # Legacy (kept for backward compat but no longer primary)
    "temp_abs_threshold": 21.5,
    "temp_relative_margin": 1.5,
    # Cost estimation
    "electricity_price_kwh": 0.18,  # EUR/kWh
    "heating_price_kwh": 0.09,      # EUR/kWh
    "lighting_w_per_m2": 12,        # W/m2 typical office
    "zone_area_m2": 50,             # default zone area if not specified
    "heating_kw_per_zone": 3.0,     # kW per zone heating
}


def _energy_detect_light(df, rooms, is_off_hours_fn, params, mode_label, closure_label, weekend_rule_label):
    """Light anomaly detection shared by both modes. Returns (results_list, totals_dict)."""
    light_margin = params["light_margin_lux"]
    light_min_dur = params["light_min_duration_h"]
    wk_check_h = int(params["weekend_check_hour"])
    wk_check_m = int(params["weekend_check_minute"])

    light_df = df[df["sensor"] == "luminosity"].copy()
    light_results = []
    total_anomaly_hours = 0
    total_abnormal_nights = 0
    total_weekends_left_on = 0

    for room in rooms:
        rdf = light_df[light_df["room"] == room].sort_values("time")
        if rdf.empty:
            continue

        closed_vals = rdf[rdf["time"].apply(is_off_hours_fn)]["value"].dropna()
        if closed_vals.empty:
            baseline = 5.0
        else:
            baseline = float(closed_vals.quantile(0.10))
        threshold = baseline + light_margin

        rdf_h = rdf.set_index("time").resample("h")["value"].mean().dropna()

        anomaly_hours = 0
        night_count = 0
        periods = []
        streak_start = None
        streak_peak = 0
        streak_vals = []
        current_streak = 0
        current_night_date = None

        def _flush():
            nonlocal anomaly_hours, night_count, periods
            nonlocal streak_start, streak_peak, streak_vals, current_streak, current_night_date
            if current_streak >= light_min_dur and streak_start is not None:
                anomaly_hours += current_streak
                if current_night_date is not None:
                    night_count += 1
                periods.append({
                    "start": str(streak_start),
                    "end": str(streak_start + pd.Timedelta(hours=current_streak)),
                    "duration_h": round(current_streak, 1),
                    "category": "nuit" if streak_start.dayofweek < 5 else "weekend",
                    "peak_value": round(streak_peak, 1),
                    "avg_value": round(sum(streak_vals) / max(1, len(streak_vals)), 1),
                })
            streak_start = None; streak_peak = 0; streak_vals = []; current_streak = 0; current_night_date = None

        for ts, val in rdf_h.items():
            if is_off_hours_fn(ts):
                if val > threshold:
                    if streak_start is None:
                        streak_start = ts
                    current_streak += 1
                    streak_peak = max(streak_peak, val)
                    streak_vals.append(val)
                    nd = ts.date()
                    if nd != current_night_date:
                        current_night_date = nd
                else:
                    _flush()
            else:
                _flush()
        _flush()

        weekend_on_count = 0
        weekend_periods = []
        saturdays = rdf[rdf["time"].apply(lambda t: t.dayofweek == 5)]
        if not saturdays.empty:
            sat_weeks = saturdays.groupby(saturdays["time"].dt.isocalendar().week)
            for wk, grp in sat_weeks:
                late_sat = grp[(grp["time"].dt.hour == wk_check_h) & (grp["time"].dt.minute >= wk_check_m)]
                if late_sat.empty:
                    close_to = grp[(grp["time"].dt.hour >= wk_check_h)]
                    if not close_to.empty:
                        late_sat = close_to.tail(1)
                if not late_sat.empty and float(late_sat["value"].mean()) > threshold:
                    weekend_on_count += 1
                    sat_ts = late_sat.iloc[0]["time"] if "time" in late_sat.columns else late_sat.index[0]
                    weekend_periods.append({
                        "start": str(sat_ts),
                        "end": str(sat_ts + pd.Timedelta(hours=48)),
                        "duration_h": 48.0,
                        "category": "weekend_carryover",
                        "peak_value": round(float(late_sat["value"].mean()), 1),
                        "avg_value": round(float(late_sat["value"].mean()), 1),
                    })

        all_periods = sorted(periods + weekend_periods, key=lambda x: x["start"], reverse=True)
        total_anomaly_hours += anomaly_hours
        total_abnormal_nights += night_count
        total_weekends_left_on += weekend_on_count

        if anomaly_hours > 0 or weekend_on_count > 0:
            longest = max(all_periods, key=lambda x: x["duration_h"]) if all_periods else None
            light_results.append({
                "room": room,
                "baseline_lux": round(baseline, 1),
                "threshold_lux": round(threshold, 1),
                "anomaly_hours": round(anomaly_hours, 1),
                "abnormal_nights": night_count,
                "weekends_left_on": weekend_on_count,
                "periods": all_periods[:50],
                "evidence": {
                    "total_periods": len(all_periods),
                    "longest_h": longest["duration_h"] if longest else 0,
                    "longest_start": longest["start"] if longest else None,
                    "most_recent": all_periods[0]["start"] if all_periods else None,
                    "total_duration_h": round(sum(p["duration_h"] for p in all_periods), 1),
                },
                "detection_logic": {
                    "sensor": "luminosity",
                    "metric": "lux",
                    "baseline": round(baseline, 1),
                    "threshold": round(threshold, 1),
                    "rule": f"lux > {round(threshold, 1)} (baseline {round(baseline, 1)} + marge {light_margin}) pendant inoccupation ({mode_label}), duree min {light_min_dur}h",
                    "closure_rule": closure_label,
                    "weekend_rule": weekend_rule_label,
                    "mode": mode_label,
                },
            })

    light_results.sort(key=lambda x: x["anomaly_hours"] + x["weekends_left_on"] * 24, reverse=True)
    return light_results, {
        "total_anomaly_hours": round(total_anomaly_hours, 1),
        "total_abnormal_nights": total_abnormal_nights,
        "total_weekends_left_on": total_weekends_left_on,
        "weekend_extra_hours": round(total_weekends_left_on * 48.0, 1),
    }


def _energy_thermal_target(ts, params, is_off_fn, occ_set=None):
    """Return the correct temperature target for a given timestamp + context.

    Targets (from user spec):
      night (closed weeknight)        → temp_target_night        (17°C)
      daytime without clear occupancy → temp_target_day_unoccupied (19°C)
      occupied                        → temp_target_occupied      (21°C)
      weekend without occupancy       → temp_target_weekend       (17°C)

    Returns: (target_temp, context_label)
    """
    dow = ts.dayofweek  # 0=Mon..6=Sun
    h = ts.hour
    sat_closed = params["saturday_closed"]
    sun_closed = params["sunday_closed"]
    close_h = int(params["weekday_close_hour"])
    open_h = int(params["weekday_open_hour"])

    # If occupancy set provided and hour is occupied → occupied target
    if occ_set is not None:
        ts_hour = ts.floor("h") if hasattr(ts, "floor") else pd.Timestamp(ts).floor("h")
        if ts_hour in occ_set:
            return params["temp_target_occupied"], "occupe"

    # Weekend
    if (dow == 5 and sat_closed) or (dow == 6 and sun_closed):
        return params["temp_target_weekend"], "weekend"

    # Weeknight closed hours
    if dow < 5 and (h >= close_h or h < open_h):
        return params["temp_target_night"], "nuit"

    # Weekday daytime without clear occupancy
    return params["temp_target_day_unoccupied"], "jour_inoccupe"


def _energy_detect_thermal(df, rooms, is_off_hours_fn, params, mode_label, closure_label,
                           co2_sets=None):
    """Thermal anomaly detection with multi-target baselines + post-occupancy setback.

    Uses context-dependent targets (night 17°C, day-unoccupied 19°C, occupied 21°C,
    weekend 17°C) plus overheating tolerance and post-occupancy grace period.

    co2_sets: optional dict {room: set_of_occupied_hours} for occupancy mode.
    """
    winter_months = params["winter_months"]
    tolerance = params["temp_overheating_tolerance"]
    min_dur = params["temp_min_duration_h"]  # 0.5h = 30min
    setback_target = params["temp_setback_target"]
    grace_h = params["temp_setback_grace_h"]  # 0.5h = 30min

    temp_df = df[df["sensor"] == "temperature"].copy()
    temp_results = []
    total_overheat_hours = 0
    total_abnormal_nights = 0
    total_post_occ_hours = 0
    total_excess_temps = []

    for room in rooms:
        rdf = temp_df[temp_df["room"] == room].sort_values("time")
        if rdf.empty:
            continue
        rdf_winter = rdf[rdf["time"].dt.month.isin(winter_months)]
        if rdf_winter.empty:
            continue

        room_occ_set = co2_sets.get(room) if co2_sets else None

        # Resample to 30-min for finer granularity (matches 30-min min duration)
        rdf_30 = rdf_winter.set_index("time").resample("30min")["value"].mean().dropna()
        step_h = 0.5  # each step = 0.5 hours

        overheat_hours = 0
        post_occ_hours = 0
        night_count = 0
        periods = []
        streak_start = None; streak_peak = 0; streak_vals = []; streak_triggers = set()
        streak_target = None; streak_context = None
        current_streak = 0; current_streak_excess = []; current_night_date = None
        prev_val = None
        prev_was_occupied = False
        grace_countdown = 0  # remaining grace steps after occupancy end

        def _flush():
            nonlocal overheat_hours, post_occ_hours, night_count, periods, total_excess_temps
            nonlocal streak_start, streak_peak, streak_vals, streak_triggers, streak_target, streak_context
            nonlocal current_streak, current_streak_excess, current_night_date
            dur_h = round(current_streak * step_h, 1)
            if dur_h >= min_dur and streak_start is not None:
                is_post_occ = "chauffage_residuel" in streak_triggers
                if is_post_occ:
                    post_occ_hours += dur_h
                overheat_hours += dur_h
                total_excess_temps.extend(current_streak_excess)
                if current_night_date:
                    night_count += 1
                periods.append({
                    "start": str(streak_start),
                    "end": str(streak_start + pd.Timedelta(minutes=current_streak * 30)),
                    "duration_h": dur_h,
                    "category": ", ".join(sorted(streak_triggers)) if streak_triggers else "surchauffe",
                    "peak_value": round(streak_peak, 1),
                    "avg_value": round(sum(streak_vals) / max(1, len(streak_vals)), 1),
                    "avg_excess": round(sum(current_streak_excess) / max(1, len(current_streak_excess)), 1),
                    "target": streak_target,
                    "context": streak_context,
                })
            streak_start = None; streak_peak = 0; streak_vals = []; streak_triggers = set()
            streak_target = None; streak_context = None
            current_streak = 0; current_streak_excess = []; current_night_date = None

        for ts, val in rdf_30.items():
            # Determine context-aware target
            target, context = _energy_thermal_target(ts, params, is_off_hours_fn, room_occ_set)
            threshold = target + tolerance

            is_occupied_now = False
            if room_occ_set is not None:
                ts_hour = ts.floor("h") if hasattr(ts, "floor") else pd.Timestamp(ts).floor("h")
                is_occupied_now = ts_hour in room_occ_set

            # Grace period management
            if prev_was_occupied and not is_occupied_now:
                grace_countdown = max(1, int(grace_h / step_h))  # start grace
            if grace_countdown > 0:
                grace_countdown -= 1
                # During grace, skip anomaly detection (allow cooling)
                prev_val = val
                prev_was_occupied = is_occupied_now
                continue

            # If occupied, not an off-hours anomaly
            if is_occupied_now:
                _flush()
                prev_val = val
                prev_was_occupied = True
                continue
            prev_was_occupied = is_occupied_now

            # Schedule-mode: skip open hours (already handled by target logic, but
            # for schedule mode we only flag off-hours)
            if not is_off_hours_fn(ts) and co2_sets is None:
                _flush(); prev_val = val; continue

            # ── Anomaly detection ──
            is_anomaly = False; triggers = set()

            # A. Above target + tolerance
            if val > threshold:
                is_anomaly = True
                triggers.add("surchauffe_" + context)

            # B. Active heating: temperature rising during off-hours
            if prev_val is not None and val > prev_val + 0.2:
                is_anomaly = True
                triggers.add("montee_active")

            # C. Post-occupancy: no decreasing trend after grace
            if prev_was_occupied is False and prev_val is not None:
                if val > setback_target + tolerance and prev_val is not None and val >= prev_val - 0.1:
                    # Temperature not decreasing toward setback — heating likely still active
                    is_anomaly = True
                    triggers.add("chauffage_residuel")

            if is_anomaly:
                if streak_start is None:
                    streak_start = ts
                    streak_target = target
                    streak_context = context
                current_streak += 1
                streak_peak = max(streak_peak, val)
                streak_vals.append(val)
                streak_triggers.update(triggers)
                excess = max(0, val - threshold)
                current_streak_excess.append(excess)
                nd = ts.date()
                if nd != current_night_date:
                    current_night_date = nd
            else:
                _flush()
            prev_val = val
        _flush()

        all_periods = sorted(periods, key=lambda x: x["start"], reverse=True)
        total_overheat_hours += overheat_hours
        total_post_occ_hours += post_occ_hours
        total_abnormal_nights += night_count

        has_co2 = room_occ_set is not None
        co2_note = "CO2 disponible" if has_co2 else ""

        if overheat_hours > 0:
            room_excess_avg = round(sum(p.get("avg_excess", 0) for p in all_periods) / max(1, len(all_periods)), 1)
            longest = max(all_periods, key=lambda x: x["duration_h"]) if all_periods else None
            temp_results.append({
                "room": room,
                "night_baseline": params["temp_target_night"],
                "overheat_hours": round(overheat_hours, 1),
                "post_occ_hours": round(post_occ_hours, 1),
                "abnormal_nights": night_count,
                "avg_excess": room_excess_avg,
                "periods": all_periods[:50],
                "co2_available": has_co2,
                "evidence": {
                    "total_periods": len(all_periods),
                    "longest_h": longest["duration_h"] if longest else 0,
                    "longest_start": longest["start"] if longest else None,
                    "most_recent": all_periods[0]["start"] if all_periods else None,
                    "total_duration_h": round(sum(p["duration_h"] for p in all_periods), 1),
                },
                "detection_logic": {
                    "sensor": "temperature",
                    "metric": "\u00b0C",
                    "targets": {
                        "nuit": f"{params['temp_target_night']}\u00b0C",
                        "jour_inoccupe": f"{params['temp_target_day_unoccupied']}\u00b0C",
                        "occupe": f"{params['temp_target_occupied']}\u00b0C",
                        "weekend": f"{params['temp_target_weekend']}\u00b0C",
                    },
                    "tolerance": f"+{tolerance}\u00b0C",
                    "rule_night": f"temperature > {params['temp_target_night'] + tolerance}\u00b0C (cible nuit {params['temp_target_night']}\u00b0C + tolerance {tolerance}\u00b0C)",
                    "rule_day": f"temperature > {params['temp_target_day_unoccupied'] + tolerance}\u00b0C (cible jour inoccupe {params['temp_target_day_unoccupied']}\u00b0C + {tolerance}\u00b0C)",
                    "rule_weekend": f"temperature > {params['temp_target_weekend'] + tolerance}\u00b0C (cible weekend {params['temp_target_weekend']}\u00b0C + {tolerance}\u00b0C)",
                    "rule_drift": "montee > +0.2\u00b0C/30min pendant inoccupation (chauffage actif probable)",
                    "rule_setback": f"Apres fin occupation : si temperature ne redescend pas vers {setback_target}\u00b0C apres {int(grace_h * 60)}min de grace → chauffage residuel probable",
                    "closure_rule": closure_label,
                    "winter_months": "Nov-Mars",
                    "min_duration": f"{min_dur}h ({int(min_dur * 60)}min)",
                    "mode": mode_label,
                },
            })

    temp_results.sort(key=lambda x: x["overheat_hours"], reverse=True)
    avg_excess_global = round(sum(total_excess_temps) / max(1, len(total_excess_temps)), 1) if total_excess_temps else 0
    return temp_results, {
        "total_overheat_hours": round(total_overheat_hours, 1),
        "total_abnormal_nights": total_abnormal_nights,
        "total_post_occ_hours": round(total_post_occ_hours, 1),
        "avg_excess_temp": avg_excess_global,
    }


def _energy_cost_estimate(light_results, light_totals, thermal_totals, params):
    """Compute cost savings from detection results."""
    elec_price = params["electricity_price_kwh"]
    heat_price = params["heating_price_kwh"]
    light_w_m2 = params["lighting_w_per_m2"]
    zone_area = params["zone_area_m2"]
    heat_kw = params["heating_kw_per_zone"]
    lighting_kw = light_w_m2 * zone_area / 1000.0

    total_light_h = light_totals["total_anomaly_hours"]
    weekend_extra = light_totals["weekend_extra_hours"]
    total_heat_h = thermal_totals["total_overheat_hours"]

    lighting_savings = round((total_light_h + weekend_extra) * lighting_kw * elec_price)
    heating_savings = round(total_heat_h * heat_kw * heat_price)
    return {
        "lighting_savings": lighting_savings,
        "heating_savings": heating_savings,
        "total_savings": lighting_savings + heating_savings,
        "total_anomaly_hours": round(total_light_h + total_heat_h, 1),
    }


def _energy_weekly_behavior(light_results, temp_results, date_min, date_max):
    """Compute average weekly anomaly behavior from period evidence.

    Returns:
      weekly_curve: list of 168 entries [{dow, hour, label, freq, avg_hours}]
      heatmap: list of 7 rows x 24 cols (freq values)
      insights: list of auto-generated insight strings
      kpis: {avg_hours_per_week, dominant_window, weekly_savings_note}
    """
    import numpy as np
    from collections import defaultdict

    # Parse date range to get total weeks observed
    try:
        d_min = pd.Timestamp(date_min)
        d_max = pd.Timestamp(date_max)
        total_days = max(1, (d_max - d_min).days)
        total_weeks = max(1, total_days / 7.0)
    except Exception:
        total_weeks = 1

    # Collect all anomaly periods (both light and thermal)
    all_periods = []
    for z in light_results:
        for p in z.get("periods", []):
            all_periods.append({"start": p["start"], "end": p["end"], "type": "lighting"})
    for z in temp_results:
        for p in z.get("periods", []):
            all_periods.append({"start": p["start"], "end": p["end"], "type": "thermal"})

    # Build slot counter: (dow, hour) → set of iso_week_ids where anomaly existed
    slot_weeks = defaultdict(set)  # (dow, hour) → set of (year, week)
    total_anomaly_hours = 0

    for per in all_periods:
        try:
            start = pd.Timestamp(per["start"])
            end = pd.Timestamp(per["end"])
        except Exception:
            continue
        # Expand into hourly slots
        current = start.floor("h")
        while current < end:
            dow = current.dayofweek  # 0=Mon..6=Sun
            hour = current.hour
            iso = current.isocalendar()
            slot_weeks[(dow, hour)].add((iso[0], iso[1]))
            total_anomaly_hours += 1
            current += pd.Timedelta(hours=1)

    # Build the 168-slot weekly curve
    day_labels = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
    day_labels_short = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
    weekly_curve = []
    heatmap = []

    for dow in range(7):
        row = []
        for hour in range(24):
            n_weeks_hit = len(slot_weeks.get((dow, hour), set()))
            freq = round(min(100.0, 100.0 * n_weeks_hit / total_weeks), 1)
            weekly_curve.append({
                "dow": dow,
                "hour": hour,
                "day": day_labels[dow],
                "day_short": day_labels_short[dow],
                "label": f"{day_labels_short[dow]} {hour:02d}h",
                "freq": freq,
            })
            row.append(freq)
        heatmap.append(row)

    # Compute KPIs
    avg_hours_per_week = round(total_anomaly_hours / total_weeks, 1)

    # Determine dominant window
    night_freq = sum(slot_weeks.get((d, h), set()).__len__() for d in range(5) for h in list(range(0, 7)) + list(range(20, 24)))
    weekend_freq = sum(slot_weeks.get((d, h), set()).__len__() for d in (5, 6) for h in range(24))
    day_freq = sum(slot_weeks.get((d, h), set()).__len__() for d in range(5) for h in range(7, 20))

    windows = [("nuits semaine", night_freq), ("week-ends", weekend_freq), ("journees semaine", day_freq)]
    windows.sort(key=lambda x: x[1], reverse=True)
    dominant = windows[0][0] if windows[0][1] > 0 else "aucun"
    if windows[0][1] > 0 and windows[1][1] > windows[0][1] * 0.6:
        dominant = windows[0][0] + " + " + windows[1][0]

    # Auto-generate insights
    insights = []
    if weekend_freq > night_freq and weekend_freq > day_freq:
        insights.append("Les derives sont principalement concentrees pendant les week-ends.")
    elif night_freq > weekend_freq and night_freq > day_freq:
        insights.append("Les derives sont principalement concentrees la nuit en semaine.")
    elif day_freq > 0 and day_freq >= night_freq:
        insights.append("Des derives significatives sont detectees en journee, suggerant une inoccupation non prevue.")

    # Find peak hours
    peak_slots = sorted(weekly_curve, key=lambda x: x["freq"], reverse=True)[:5]
    if peak_slots and peak_slots[0]["freq"] > 50:
        peak_range = f"{peak_slots[0]['label']} ({peak_slots[0]['freq']}%)"
        insights.append(f"Creneau le plus recurrent : {peak_range}.")

    # Recurrence assessment
    high_freq_slots = [s for s in weekly_curve if s["freq"] > 60]
    if len(high_freq_slots) > 20:
        insights.append("Le schema est hautement recurrent, suggerant un dysfonctionnement systematique plutot que des incidents isoles.")
    elif len(high_freq_slots) > 5:
        insights.append("Le schema montre une recurrence moderee sur plusieurs creneaux.")

    # Light-specific insight
    light_night_hours = sum(1 for z in light_results for p in z.get("periods", [])
                           if "nuit" in p.get("category", ""))
    if light_night_hours > 10:
        insights.append("L'eclairage nocturne reste frequemment actif, suggerant l'absence de programmation horaire.")

    return {
        "weekly_curve": weekly_curve,
        "heatmap": heatmap,
        "day_labels": day_labels_short,
        "total_weeks_observed": round(total_weeks, 1),
        "kpis": {
            "avg_hours_per_week": avg_hours_per_week,
            "dominant_window": dominant,
        },
        "insights": insights,
    }


def _energy_build_result(mode_key, mode_label, mode_description, confidence,
                         light_results, light_totals,
                         temp_results, thermal_totals,
                         cost, params, date_min, date_max, closure_label, winter_label):
    """Assemble a single-mode result dict."""

    # ── Compute per-zone cost estimates ──
    elec_price = params["electricity_price_kwh"]
    heat_price = params["heating_price_kwh"]
    light_kw = params["lighting_w_per_m2"] * params["zone_area_m2"] / 1000.0
    heat_kw = params["heating_kw_per_zone"]

    for z in light_results:
        h = z["anomaly_hours"] + z.get("weekends_left_on", 0) * 48.0
        z["estimated_cost_eur"] = round(h * light_kw * elec_price, 1)

    for z in temp_results:
        h = z["overheat_hours"]
        z["estimated_cost_eur"] = round(h * heat_kw * heat_price, 1)

    # Compute weekly behavior
    weekly = _energy_weekly_behavior(light_results, temp_results, date_min, date_max)

    # Add weekly savings KPI
    total_savings = cost.get("total_savings", 0)
    tw = weekly.get("total_weeks_observed", 1) or 1
    weekly["kpis"]["weekly_savings_eur"] = round(total_savings / tw, 1)
    weekly["kpis"]["total_savings_eur"] = round(total_savings, 0)

    return {
        "mode": mode_key,
        "mode_label": mode_label,
        "mode_description": mode_description,
        "confidence": confidence,

        "params": {
            "weekday_close_hour": int(params["weekday_close_hour"]),
            "weekday_open_hour": int(params["weekday_open_hour"]),
            "saturday_closed": params["saturday_closed"],
            "sunday_closed": params["sunday_closed"],
            "winter_months": params["winter_months"],
            "light_margin_lux": params["light_margin_lux"],
            "light_min_duration_h": params["light_min_duration_h"],
            "temp_target_night": params["temp_target_night"],
            "temp_target_day_unoccupied": params["temp_target_day_unoccupied"],
            "temp_target_occupied": params["temp_target_occupied"],
            "temp_target_weekend": params["temp_target_weekend"],
            "temp_overheating_tolerance": params["temp_overheating_tolerance"],
            "temp_min_duration_h": params["temp_min_duration_h"],
            "temp_setback_target": params["temp_setback_target"],
            "temp_setback_grace_h": params["temp_setback_grace_h"],
            "electricity_price_kwh": params["electricity_price_kwh"],
            "heating_price_kwh": params["heating_price_kwh"],
            "lighting_w_per_m2": params["lighting_w_per_m2"],
            "zone_area_m2": params["zone_area_m2"],
            "heating_kw_per_zone": params["heating_kw_per_zone"],
        },

        "period": {"from": date_min, "to": date_max},

        "closure_schedule": {
            "label": closure_label,
            "winter_months_label": winter_label,
        },

        "lighting": {
            "total_anomaly_hours": light_totals["total_anomaly_hours"],
            "total_abnormal_nights": light_totals["total_abnormal_nights"],
            "total_weekends_left_on": light_totals["total_weekends_left_on"],
            "weekend_extra_hours": light_totals["weekend_extra_hours"],
            "zones_affected": len(light_results),
            "estimated_savings": cost["lighting_savings"],
            "zones": light_results,
        },

        "thermal": {
            "total_overheat_hours": thermal_totals["total_overheat_hours"],
            "total_post_occ_hours": thermal_totals.get("total_post_occ_hours", 0),
            "total_abnormal_nights": thermal_totals["total_abnormal_nights"],
            "avg_excess_temp": thermal_totals["avg_excess_temp"],
            "zones_affected": len(temp_results),
            "estimated_savings": cost["heating_savings"],
            "zones": temp_results,
        },

        "summary": cost,

        "weekly": weekly,
    }


# ── CO2-based occupancy detection for energy drift ──
ENERGY_CO2_OCCUPIED_DELTA = 75  # ppm above rolling baseline = occupied

def _energy_co2_occupied_set(df, room):
    """Build set of hourly timestamps where room is CO2-occupied."""
    co2 = df[(df["sensor"] == "co2") & (df["room"] == room)].copy()
    if co2.empty:
        return None  # no CO2 data
    co2 = co2.sort_values("time")
    co2["hour"] = co2["time"].dt.floor("h")
    hourly = co2.groupby("hour")["value"].mean().reset_index().sort_values("hour").reset_index(drop=True)
    if len(hourly) < 2:
        return None
    hourly["baseline"] = hourly["value"].rolling(window=24, min_periods=1).min()
    hourly["occupied"] = hourly["value"] > (hourly["baseline"] + ENERGY_CO2_OCCUPIED_DELTA)
    return set(hourly[hourly["occupied"]]["hour"])


def energy_drift_compute(client_params=None):
    """Detect energy waste — supports schedule, occupancy, and compare modes."""

    if not DATA_STORE.get("loaded"):
        raise ValueError("Aucune donnee CSV chargee.")
    df = DATA_STORE.get("_df_sorted")
    if df is None or df.empty:
        raise ValueError("Pas de donnees brutes disponibles.")

    # ── Merge params ──
    params = dict(ENERGY_DEFAULT_PARAMS)
    if client_params:
        for k in ENERGY_DEFAULT_PARAMS:
            if k in client_params and client_params[k] is not None:
                try:
                    if k == "winter_months":
                        params[k] = [int(x) for x in client_params[k]]
                    elif k in ("saturday_closed", "sunday_closed"):
                        params[k] = bool(client_params[k])
                    else:
                        params[k] = float(client_params[k])
                except (TypeError, ValueError):
                    pass

    # ── Mode selection ──
    mode = "schedule"
    if client_params and "mode" in client_params:
        mode = client_params["mode"] if client_params["mode"] in ("schedule", "occupancy", "compare") else "schedule"

    close_h = int(params["weekday_close_hour"])
    open_h = int(params["weekday_open_hour"])
    sat_closed = params["saturday_closed"]
    sun_closed = params["sunday_closed"]
    wk_check_h = int(params["weekend_check_hour"])
    wk_check_m = int(params["weekend_check_minute"])
    rooms = df["room"].dropna().unique().tolist()

    # ── Date range ──
    dr = DATA_STORE.get("date_range", {})
    date_min = str(dr.get("min", ""))[:10] if dr.get("min") else "?"
    date_max = str(dr.get("max", ""))[:10] if dr.get("max") else "?"

    closure_label_sched = f"Lun-Ven: ferme {close_h}h-{open_h}h | Sam: {'ferme' if sat_closed else 'ouvert'} | Dim: {'ferme' if sun_closed else 'ouvert'}"
    weekend_rule_label = f"Samedi {wk_check_h}h{wk_check_m:02d}: si lux > seuil = eclairage presume allume tout le weekend"
    winter_label = "Nov-Mars"

    # ── Schedule-based is_closed ──
    def is_closed_schedule(ts):
        dow = ts.dayofweek
        h = ts.hour
        if dow == 5 and sat_closed:
            return True
        if dow == 6 and sun_closed:
            return True
        if dow < 5 and (h >= close_h or h < open_h):
            return True
        return False

    # ──────────────────────────────────────────────────────────────
    # MODE A: SCHEDULE
    # ──────────────────────────────────────────────────────────────
    def run_schedule():
        lt_res, lt_tot = _energy_detect_light(
            df, rooms, is_closed_schedule, params,
            "Horaires calendaires",
            closure_label_sched, weekend_rule_label)
        th_res, th_tot = _energy_detect_thermal(
            df, rooms, is_closed_schedule, params,
            "Horaires calendaires", closure_label_sched,
            co2_sets=None)
        cost = _energy_cost_estimate(lt_res, lt_tot, th_tot, params)
        return _energy_build_result(
            "schedule", "Horaires calendaires",
            "Utilise uniquement les horaires d'ouverture et de fermeture configures. "
            "Cibles de temperature : nuit " + str(params["temp_target_night"]) + "\u00b0C, "
            "jour inoccupe " + str(params["temp_target_day_unoccupied"]) + "\u00b0C, "
            "weekend " + str(params["temp_target_weekend"]) + "\u00b0C. "
            "Tolerance : +" + str(params["temp_overheating_tolerance"]) + "\u00b0C.",
            "standard",
            lt_res, lt_tot, th_res, th_tot, cost,
            params, date_min, date_max, closure_label_sched, winter_label)

    # ──────────────────────────────────────────────────────────────
    # MODE B: OCCUPANCY (CO2-based)
    # ──────────────────────────────────────────────────────────────
    def run_occupancy():
        # Build per-room CO2 occupancy sets
        co2_sets = {}
        rooms_with_co2 = 0
        for room in rooms:
            occ_set = _energy_co2_occupied_set(df, room)
            if occ_set is not None:
                co2_sets[room] = occ_set
                rooms_with_co2 += 1
            # If no CO2 for a room, fallback to schedule for that room

        def is_unoccupied_co2(ts, room=None):
            """A timestamp is 'unoccupied' if CO2 says so, or schedule fallback."""
            ts_hour = ts.floor("h") if hasattr(ts, "floor") else pd.Timestamp(ts).floor("h")
            if room and room in co2_sets:
                return ts_hour not in co2_sets[room]
            # Fallback to schedule if no CO2 data for this room
            return is_closed_schedule(ts)

        # We need per-room is_off check, so we modify the detection to pass room context.
        # Since _energy_detect_light iterates rooms internally, we use a closure trick:
        # store current_room in a mutable container.
        _ctx = {"room": None}

        def is_off_occ(ts):
            return is_unoccupied_co2(ts, _ctx["room"])

        # Override detection to inject room context — re-implement with room awareness
        light_margin = params["light_margin_lux"]
        light_min_dur = params["light_min_duration_h"]
        light_df = df[df["sensor"] == "luminosity"].copy()
        light_results = []
        lt_tot = {"total_anomaly_hours": 0, "total_abnormal_nights": 0,
                  "total_weekends_left_on": 0, "weekend_extra_hours": 0}

        for room in rooms:
            _ctx["room"] = room
            rdf = light_df[light_df["room"] == room].sort_values("time")
            if rdf.empty:
                continue

            closed_vals = rdf[rdf["time"].apply(is_off_occ)]["value"].dropna()
            baseline = float(closed_vals.quantile(0.10)) if not closed_vals.empty else 5.0
            threshold = baseline + light_margin
            rdf_h = rdf.set_index("time").resample("h")["value"].mean().dropna()

            anomaly_hours = 0; night_count = 0; periods = []
            streak_start = None; streak_peak = 0; streak_vals = []; current_streak = 0; current_night_date = None

            def _flush_l():
                nonlocal anomaly_hours, night_count, periods
                nonlocal streak_start, streak_peak, streak_vals, current_streak, current_night_date
                if current_streak >= light_min_dur and streak_start is not None:
                    anomaly_hours += current_streak
                    if current_night_date is not None: night_count += 1
                    periods.append({
                        "start": str(streak_start),
                        "end": str(streak_start + pd.Timedelta(hours=current_streak)),
                        "duration_h": round(current_streak, 1),
                        "category": "nuit" if streak_start.dayofweek < 5 else "weekend",
                        "peak_value": round(streak_peak, 1),
                        "avg_value": round(sum(streak_vals) / max(1, len(streak_vals)), 1),
                    })
                streak_start = None; streak_peak = 0; streak_vals = []; current_streak = 0; current_night_date = None

            for ts, val in rdf_h.items():
                if is_off_occ(ts):
                    if val > threshold:
                        if streak_start is None: streak_start = ts
                        current_streak += 1; streak_peak = max(streak_peak, val); streak_vals.append(val)
                        nd = ts.date()
                        if nd != current_night_date: current_night_date = nd
                    else:
                        _flush_l()
                else:
                    _flush_l()
            _flush_l()

            # Weekend carryover
            weekend_on_count = 0; weekend_periods = []
            saturdays = rdf[rdf["time"].apply(lambda t: t.dayofweek == 5)]
            if not saturdays.empty:
                sat_weeks = saturdays.groupby(saturdays["time"].dt.isocalendar().week)
                for wk, grp in sat_weeks:
                    late_sat = grp[(grp["time"].dt.hour == wk_check_h) & (grp["time"].dt.minute >= wk_check_m)]
                    if late_sat.empty:
                        close_to = grp[(grp["time"].dt.hour >= wk_check_h)]
                        if not close_to.empty: late_sat = close_to.tail(1)
                    if not late_sat.empty and float(late_sat["value"].mean()) > threshold:
                        weekend_on_count += 1
                        sat_ts = late_sat.iloc[0]["time"] if "time" in late_sat.columns else late_sat.index[0]
                        weekend_periods.append({
                            "start": str(sat_ts), "end": str(sat_ts + pd.Timedelta(hours=48)),
                            "duration_h": 48.0, "category": "weekend_carryover",
                            "peak_value": round(float(late_sat["value"].mean()), 1),
                            "avg_value": round(float(late_sat["value"].mean()), 1),
                        })

            all_periods = sorted(periods + weekend_periods, key=lambda x: x["start"], reverse=True)
            lt_tot["total_anomaly_hours"] += anomaly_hours
            lt_tot["total_abnormal_nights"] += night_count
            lt_tot["total_weekends_left_on"] += weekend_on_count

            has_co2 = room in co2_sets
            co2_note = "CO2 disponible" if has_co2 else "Pas de CO2 — repli horaires"

            if anomaly_hours > 0 or weekend_on_count > 0:
                longest = max(all_periods, key=lambda x: x["duration_h"]) if all_periods else None
                light_results.append({
                    "room": room,
                    "baseline_lux": round(baseline, 1),
                    "threshold_lux": round(threshold, 1),
                    "anomaly_hours": round(anomaly_hours, 1),
                    "abnormal_nights": night_count,
                    "weekends_left_on": weekend_on_count,
                    "periods": all_periods[:50],
                    "co2_available": has_co2,
                    "evidence": {
                        "total_periods": len(all_periods),
                        "longest_h": longest["duration_h"] if longest else 0,
                        "longest_start": longest["start"] if longest else None,
                        "most_recent": all_periods[0]["start"] if all_periods else None,
                        "total_duration_h": round(sum(p["duration_h"] for p in all_periods), 1),
                    },
                    "detection_logic": {
                        "sensor": "luminosity", "metric": "lux",
                        "baseline": round(baseline, 1), "threshold": round(threshold, 1),
                        "rule": f"lux > {round(threshold, 1)} pendant inoccupation (Usage reel CO2). {co2_note}",
                        "closure_rule": f"Occupation inferee du CO2 (delta > {ENERGY_CO2_OCCUPIED_DELTA} ppm au-dessus du baseline 24h). {co2_note}",
                        "weekend_rule": weekend_rule_label,
                        "mode": "Usage reel (CO2)",
                    },
                })

        light_results.sort(key=lambda x: x["anomaly_hours"] + x["weekends_left_on"] * 24, reverse=True)
        lt_tot["total_anomaly_hours"] = round(lt_tot["total_anomaly_hours"], 1)
        lt_tot["weekend_extra_hours"] = round(lt_tot["total_weekends_left_on"] * 48.0, 1)

        # ── Thermal with occupancy (uses shared multi-target function) ──
        co2_closure_label = f"Occupation inferee du CO2 (delta > {ENERGY_CO2_OCCUPIED_DELTA} ppm) | repli horaires si CO2 absent"
        temp_results, th_tot = _energy_detect_thermal(
            df, rooms, is_off_occ, params,
            "Usage reel (CO2)", co2_closure_label,
            co2_sets=co2_sets)

        cost = _energy_cost_estimate(light_results, lt_tot, th_tot, params)

        return _energy_build_result(
            "occupancy", "Usage reel (CO2)",
            "Utilise les fluctuations de CO2 comme proxy d'occupation reelle "
            "pour reduire les faux positifs et mieux refleter l'usage du batiment. "
            f"Zones avec CO2 : {rooms_with_co2}/{len(rooms)}. "
            f"Cibles : nuit {params['temp_target_night']}\u00b0C, "
            f"jour inoccupe {params['temp_target_day_unoccupied']}\u00b0C, "
            f"occupe {params['temp_target_occupied']}\u00b0C.",
            "contextualise",
            light_results, lt_tot, temp_results, th_tot, cost,
            params, date_min, date_max,
            co2_closure_label,
            winter_label)

    # ──────────────────────────────────────────────────────────────
    # DISPATCH
    # ──────────────────────────────────────────────────────────────

    if mode == "schedule":
        result = run_schedule()
        result["success"] = True
        result["disclaimer"] = (
            "Estimation calendaire : basee sur les horaires d'ouverture et de fermeture configures. "
            "Ces resultats ne constituent pas un releve de consommation reelle.")
        print(f"[ENERGY] Schedule mode: light={result['lighting']['total_anomaly_hours']}h, "
              f"temp={result['thermal']['total_overheat_hours']}h, savings={result['summary']['total_savings']} EUR")
        return result

    elif mode == "occupancy":
        result = run_occupancy()
        result["success"] = True
        result["disclaimer"] = (
            "Estimation contextualisee : basee sur l'occupation reelle inferee des capteurs CO2. "
            "Plus precis que le mode calendaire, mais depend de la qualite des donnees CO2.")
        print(f"[ENERGY] Occupancy mode: light={result['lighting']['total_anomaly_hours']}h, "
              f"temp={result['thermal']['total_overheat_hours']}h, savings={result['summary']['total_savings']} EUR")
        return result

    else:  # compare
        sched = run_schedule()
        occ = run_occupancy()

        # ── Build delta comparison ──
        s_sum = sched["summary"]
        o_sum = occ["summary"]

        def delta(a, b):
            d = round(b - a, 1)
            pct = round(100.0 * d / a, 1) if a != 0 else 0
            return {"absolute": d, "percent": pct}

        comparison = {
            "anomaly_hours": {
                "schedule": s_sum["total_anomaly_hours"],
                "occupancy": o_sum["total_anomaly_hours"],
                "delta": delta(s_sum["total_anomaly_hours"], o_sum["total_anomaly_hours"]),
                "label": "Heures d'anomalie totales",
            },
            "total_savings": {
                "schedule": s_sum["total_savings"],
                "occupancy": o_sum["total_savings"],
                "delta": delta(s_sum["total_savings"], o_sum["total_savings"]),
                "label": "Economies estimees totales",
            },
            "lighting_hours": {
                "schedule": sched["lighting"]["total_anomaly_hours"],
                "occupancy": occ["lighting"]["total_anomaly_hours"],
                "delta": delta(sched["lighting"]["total_anomaly_hours"], occ["lighting"]["total_anomaly_hours"]),
                "label": "Heures eclairage anormal",
            },
            "thermal_hours": {
                "schedule": sched["thermal"]["total_overheat_hours"],
                "occupancy": occ["thermal"]["total_overheat_hours"],
                "delta": delta(sched["thermal"]["total_overheat_hours"], occ["thermal"]["total_overheat_hours"]),
                "label": "Heures surchauffe",
            },
            "lighting_zones": {
                "schedule": sched["lighting"]["zones_affected"],
                "occupancy": occ["lighting"]["zones_affected"],
                "delta": delta(sched["lighting"]["zones_affected"], occ["lighting"]["zones_affected"]),
                "label": "Zones eclairage impactees",
            },
            "thermal_zones": {
                "schedule": sched["thermal"]["zones_affected"],
                "occupancy": occ["thermal"]["zones_affected"],
                "delta": delta(sched["thermal"]["zones_affected"], occ["thermal"]["zones_affected"]),
                "label": "Zones thermiques impactees",
            },
            "post_occ_hours": {
                "schedule": sched["thermal"].get("total_post_occ_hours", 0),
                "occupancy": occ["thermal"].get("total_post_occ_hours", 0),
                "delta": delta(max(0.1, sched["thermal"].get("total_post_occ_hours", 0.1)),
                               occ["thermal"].get("total_post_occ_hours", 0)),
                "label": "Heures chauffage residuel post-occupation",
            },
            "explanation": (
                "Le mode calendaire estime les derives a partir des horaires configures. "
                "Le mode usage reel affine cette estimation en utilisant les donnees CO2 comme indicateur d'occupation. "
                "Un ecart negatif signifie que le mode CO2 detecte moins d'anomalies (moins de faux positifs grace a la contextualisation). "
                "Un ecart positif signifie que le mode CO2 detecte des anomalies supplementaires (periodes ou le batiment etait cense etre ouvert mais etait en realite inoccupe)."
            ),
        }

        print(f"[ENERGY] Compare mode: schedule savings={s_sum['total_savings']}EUR, "
              f"occupancy savings={o_sum['total_savings']}EUR, "
              f"delta={comparison['total_savings']['delta']['percent']}%")

        return {
            "success": True,
            "mode": "compare",
            "mode_label": "Comparaison",
            "schedule": sched,
            "occupancy": occ,
            "comparison": comparison,
            "period": sched["period"],
            "params": sched["params"],
            "disclaimer": (
                "Comparaison entre l'estimation calendaire (theorique) et l'estimation contextualisee (CO2). "
                "Les deux approches sont complementaires : le mode calendaire donne une vision de reference, "
                "le mode usage reel affine en tenant compte de l'occupation reelle inferee."),
        }


class EnergyDriftHandler(BaseHandler):
    """GET/POST /api/energy-drift — Energy waste detection from sensor data."""

    def _run(self):
        print("[ENERGY] === Request received ===")
        self.set_header("Content-Type", "application/json; charset=utf-8")
        try:
            if not DATA_STORE.get("loaded"):
                self.set_status(400)
                self.write(json.dumps({"success": False, "error": "Aucune donnee CSV chargee."}, ensure_ascii=False))
                return

            client_params = None
            try:
                body = self.request.body
                if body:
                    client_params = json.loads(body)
            except Exception:
                pass

            result = energy_drift_compute(client_params)
            json_str = json.dumps(result, ensure_ascii=False, default=str)
            self.write(json_str)

        except ValueError as ve:
            print(f"[ENERGY] ValueError: {ve}")
            self.set_status(400)
            self.write(json.dumps({"success": False, "error": str(ve)}, ensure_ascii=False))
        except Exception as e:
            print(f"[ENERGY] Error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write(json.dumps({"success": False, "error": f"Erreur interne: {e}"}, ensure_ascii=False))

    def post(self):
        self._run()

    def get(self):
        self._run()


# ─── Consulting Report Engine — Premium IAQ Advisory Report ────────────────

def report_compute(client_params=None):
    """Build a high-end consulting report from all available IAQ data."""

    if not DATA_STORE.get("loaded"):
        raise ValueError("Aucune donnee CSV chargee.")

    # ── Gather source data ──
    audit = DATA_STORE.get("audit", {})
    zone_analysis = DATA_STORE.get("zone_analysis", {})
    rooms_flat = DATA_STORE.get("rooms_flat", [])
    heatmap_rooms = DATA_STORE.get("heatmap_rooms", {})
    dr = DATA_STORE.get("date_range", {})
    date_min = str(dr.get("min", ""))[:10] if dr.get("min") else "?"
    date_max = str(dr.get("max", ""))[:10] if dr.get("max") else "?"

    # Try Impact Value data
    iv_data = None
    try:
        iv_data = iv_compute()
        if not iv_data.get("success"):
            iv_data = None
    except Exception as e:
        print(f"[REPORT] iv_compute unavailable: {e}")

    # Try ROI data
    roi_data = None
    try:
        roi_data = roi_compute()
    except Exception as e:
        print(f"[REPORT] roi_compute unavailable: {e}")

    # ── Audit rooms analysis ──
    audit_rooms = audit.get("rooms", [])
    total_rooms = len(audit_rooms)
    degraded_rooms = [r for r in audit_rooms if r.get("overall_level") in ("degrade", "critique")]
    n_degraded = len(degraded_rooms)
    levels = audit.get("levels", {})
    score_global = audit.get("score_global", 0)

    # ── Find worst zone & worst pollutant ──
    worst_room = None
    worst_score = 999
    worst_pollutant = None
    worst_pollutant_exposure = 0

    for r in audit_rooms:
        s = r.get("score_hqe", 100)
        if s < worst_score:
            worst_score = s
            worst_room = r

    if worst_room:
        for sensor, m in worst_room.get("metrics", {}).items():
            degrade_pct = m.get("pct_degrade", 0) + m.get("pct_critique", 0)
            if degrade_pct > worst_pollutant_exposure:
                worst_pollutant_exposure = round(degrade_pct, 1)
                worst_pollutant = sensor

    # ── Severity classification ──
    def severity(score):
        if score >= 80:
            return {"level": "bon", "label": "Bonne", "color": "#10b981"}
        if score >= 60:
            return {"level": "moderate", "label": "Moderee", "color": "#f59e0b"}
        if score >= 40:
            return {"level": "degraded", "label": "Degradee", "color": "#ef4444"}
        return {"level": "critical", "label": "Critique", "color": "#dc2626"}

    global_severity = severity(score_global)

    # ── Exposure during occupancy (from IV if available) ──
    exposure_before = 0
    exposure_after = 0
    zones_improved = 0
    zones_total_iv = 0
    if iv_data:
        exposure_before = iv_data.get("exposure_before", 0)
        exposure_after = iv_data.get("exposure_after", 0)
        zones_improved = iv_data.get("zones_improved", 0)
        zones_total_iv = iv_data.get("zones_total", 0)

    # ── Executive summary generation ──
    exec_status = f"Qualite de l'air interieur : {global_severity['label'].lower()}"
    if n_degraded > 0:
        exec_issue = f"{n_degraded} zone{'s' if n_degraded > 1 else ''} en conditions degradees sur {total_rooms} analysee{'s' if total_rooms > 1 else ''}."
    else:
        exec_issue = f"Aucune zone critique detectee sur {total_rooms} analysee{'s' if total_rooms > 1 else ''}."

    pollutant_labels = {
        "co2": "CO2", "voc": "COV (composes organiques volatils)",
        "concentration_PM2_5": "particules fines PM2.5",
        "concentration_PM10": "particules PM10", "humidity": "humidite",
    }
    primary_issue = pollutant_labels.get(worst_pollutant, worst_pollutant or "non identifie")

    if iv_data and exposure_before > 0:
        exec_exposure = f"Jusqu'a {round(exposure_before)}% du temps en conditions degradees pendant les periodes d'occupation."
    else:
        exec_exposure = f"Score QAI global : {score_global}/100."

    # ── Current situation diagnosis per room ──
    diagnosis_rooms = []
    for r in sorted(audit_rooms, key=lambda x: x.get("score_hqe", 100)):
        rm = r.get("metrics", {})
        issues = r.get("issues", [])
        sev = severity(r.get("score_hqe", 100))

        # Find worst pollutant for this room
        room_worst_poll = None
        room_worst_val = 0
        for sensor, m in rm.items():
            dp = m.get("pct_degrade", 0) + m.get("pct_critique", 0)
            if dp > room_worst_val:
                room_worst_val = round(dp, 1)
                room_worst_poll = sensor

        diagnosis_rooms.append({
            "name": r.get("name", "?"),
            "id": r.get("id", ""),
            "score": r.get("score_hqe", 0),
            "severity": sev,
            "worst_pollutant": pollutant_labels.get(room_worst_poll, room_worst_poll or "—"),
            "worst_pollutant_key": room_worst_poll,
            "degraded_pct": room_worst_val,
            "issues": issues[:3],
        })

    # ── Risk & exposure analysis ──
    risk_items = []
    for r in diagnosis_rooms:
        if r["degraded_pct"] > 5:
            chronicity = "chronique" if r["degraded_pct"] > 20 else "recurrent" if r["degraded_pct"] > 10 else "ponctuel"
            risk_items.append({
                "zone": r["name"],
                "pollutant": r["worst_pollutant"],
                "exposure_pct": r["degraded_pct"],
                "chronicity": chronicity,
                "risk_level": "eleve" if r["degraded_pct"] > 20 else "modere" if r["degraded_pct"] > 10 else "faible",
            })
    risk_items.sort(key=lambda x: x["exposure_pct"], reverse=True)

    # ── Root cause identification from heatmaps ──
    root_causes = []
    sensor_cause_map = {
        "voc": [
            {"pattern": "lunch_spike", "hours": [11, 12, 13, 14], "label": "Pics COV aux heures de repas", "cause": "Emissions liees a la restauration ou aux materiaux", "confidence": "elevee"},
            {"pattern": "constant_high", "hours": list(range(8, 20)), "label": "COV constamment eleves", "cause": "Ventilation insuffisante ou materiaux emissifs", "confidence": "elevee"},
        ],
        "concentration_PM2_5": [
            {"pattern": "morning_spike", "hours": [7, 8, 9], "label": "Pics PM2.5 le matin", "cause": "Infiltration d'air exterieur ou mise en route CVC", "confidence": "moyenne"},
            {"pattern": "constant_high", "hours": list(range(8, 20)), "label": "PM2.5 constamment eleves", "cause": "Source interne ou filtration insuffisante", "confidence": "elevee"},
        ],
        "co2": [
            {"pattern": "afternoon_spike", "hours": [14, 15, 16, 17], "label": "CO2 eleve l'apres-midi", "cause": "Suroccupation ou ventilation insuffisante", "confidence": "elevee"},
        ],
    }

    for room_id, room_hm in heatmap_rooms.items():
        room_name = room_id.split("/")[-1] if "/" in room_id else room_id
        for sensor_key, patterns in sensor_cause_map.items():
            sensor_hm = room_hm.get(sensor_key, {})
            if not sensor_hm:
                continue
            hqe = HQE.get(sensor_key, {})
            threshold = hqe.get("acceptable", hqe.get("bon", 999))

            for pat in patterns:
                # Check weekday pattern (days 0-4)
                above_count = 0
                total_checks = 0
                for dow in range(5):
                    day_data = sensor_hm.get(str(dow), sensor_hm.get(dow, {}))
                    for h in pat["hours"]:
                        val = day_data.get(str(h), day_data.get(h, None))
                        if val is not None:
                            total_checks += 1
                            if val > threshold:
                                above_count += 1

                if total_checks > 0 and above_count / total_checks > 0.5:
                    root_causes.append({
                        "zone": room_name,
                        "pattern": pat["label"],
                        "cause": pat["cause"],
                        "confidence": pat["confidence"],
                        "sensor": pollutant_labels.get(sensor_key, sensor_key),
                    })

    # Deduplicate root causes by zone+pattern
    seen_causes = set()
    unique_causes = []
    for rc in root_causes:
        key = rc["zone"] + "|" + rc["pattern"]
        if key not in seen_causes:
            seen_causes.add(key)
            unique_causes.append(rc)
    root_causes = unique_causes[:15]

    # ── Recommended actions ──
    actions = []
    for r in diagnosis_rooms[:10]:
        if r["degraded_pct"] < 3:
            continue
        wp = r["worst_pollutant_key"] or ""
        operational = ""
        equipment = ""
        expected = ""

        if "voc" in wp:
            operational = "Renforcer la ventilation, identifier les sources d'emission (mobilier, produits d'entretien)"
            equipment = "Traitement localise par purification de l'air (adsorption COV)"
            expected = "Reduction significative des pics d'exposition aux COV"
        elif "PM" in wp or "pm" in wp:
            operational = "Verifier l'etancheite, nettoyer les filtres CVC, limiter les sources internes"
            equipment = "Filtration HEPA localisee dans les zones les plus exposees"
            expected = "Reduction des concentrations de particules fines en dessous des seuils reglementaires"
        elif "co2" in wp:
            operational = "Augmenter le debit de ventilation, reduire la densite d'occupation si possible"
            equipment = "Monitoring continu avec alerte seuils pour ajuster la ventilation en temps reel"
            expected = "Maintien du CO2 sous 1000 ppm pendant les periodes d'occupation"
        else:
            operational = "Diagnostic approfondi recommande"
            equipment = "Selon diagnostic"
            expected = "Amelioration de la qualite de l'air mesuree"

        actions.append({
            "zone": r["name"],
            "score": r["score"],
            "issue": f"{r['worst_pollutant']} — {r['degraded_pct']}% du temps en conditions degradees",
            "operational_action": operational,
            "equipment_action": equipment,
            "expected_effect": expected,
            "priority": "haute" if r["degraded_pct"] > 15 else "moyenne" if r["degraded_pct"] > 5 else "standard",
        })

    # ── Expected impact (from IV data) ──
    impact = {"available": False}
    if iv_data:
        sk = iv_data.get("sensor_kpis", {})
        impact = {
            "available": True,
            "exposure_reduction_pct": round(exposure_before - exposure_after, 1) if exposure_before > 0 else 0,
            "exposure_before": round(exposure_before, 1),
            "exposure_after": round(exposure_after, 1),
            "zones_improved": zones_improved,
            "zones_total": zones_total_iv,
            "sensor_improvements": [],
        }
        for sensor_key in ["voc", "concentration_PM2_5", "concentration_PM10"]:
            sk_data = sk.get(sensor_key, {})
            if sk_data and sk_data.get("improved"):
                impact["sensor_improvements"].append({
                    "sensor": pollutant_labels.get(sensor_key, sensor_key),
                    "reduction_pct": round(abs(sk_data.get("delta_pct", 0)), 1),
                    "peak_reduction_pct": round(abs(sk_data.get("peak_reduction_pct", 0)), 1),
                    "mean_before": sk_data.get("mean_before", 0),
                    "mean_after": sk_data.get("mean_after", 0),
                })

    # ── Deployment strategy (from IV machine justification) ──
    deployment = {"available": False}
    if iv_data:
        mj = iv_data.get("machine_justification", {})
        iv_rooms = iv_data.get("rooms", [])
        deployment = {
            "available": True,
            "total_machines": mj.get("total_machines", 0),
            "zones_to_treat": [],
            "coverage_note": "Couverture ciblee des zones prioritaires — les zones a faible exposition ne necessitent pas d'intervention.",
        }
        for i, rm in enumerate(iv_rooms[:10]):
            deployment["zones_to_treat"].append({
                "priority": i + 1,
                "zone": rm.get("room_name", "?"),
                "reason": f"Exposition avant : {round(rm.get('exposure_before', 0))}% — polluant principal : {pollutant_labels.get(rm.get('worst_pollutant', ''), rm.get('worst_pollutant', '?'))}",
            })

    # ── ROI & Business Impact (neutral) ──
    business = {"available": False}
    if roi_data and roi_data.get("success"):
        rs = roi_data.get("summary", {})
        ci = roi_data.get("cost_of_inaction", {})
        business = {
            "available": True,
            "cost_of_inaction": ci.get("total", 0),
            "cost_breakdown": {
                "absenteeism": ci.get("absenteeism_cost", 0),
                "productivity": ci.get("productivity_lost", 0),
                "health": ci.get("health_cost", 0),
            },
            "recoverable_savings": rs.get("total_savings", 0),
            "ratio": rs.get("ratio", 0),
            "disclaimer": roi_data.get("disclaimer", ""),
        }

    print(f"[REPORT] Built: {total_rooms} rooms, {n_degraded} degraded, "
          f"{len(actions)} actions, impact={'yes' if impact.get('available') else 'no'}")

    return {
        "success": True,
        "period": {"from": date_min, "to": date_max},

        "executive_summary": {
            "status": exec_status,
            "severity": global_severity,
            "score": score_global,
            "zones_total": total_rooms,
            "zones_degraded": n_degraded,
            "exposure_statement": exec_exposure,
            "primary_issue": primary_issue,
            "issue_detail": exec_issue,
            "recommendation": f"Intervention recommandee : traitement cible de {len(actions)} zone{'s' if len(actions) > 1 else ''} prioritaire{'s' if len(actions) > 1 else ''}." if actions else "Situation sous controle — maintenir la surveillance.",
        },

        "diagnosis": {
            "total_rooms": total_rooms,
            "levels": levels,
            "score_global": score_global,
            "rooms": diagnosis_rooms[:15],
        },

        "risk": {
            "items": risk_items[:10],
            "high_risk_count": len([r for r in risk_items if r["risk_level"] == "eleve"]),
            "chronic_count": len([r for r in risk_items if r["chronicity"] == "chronique"]),
        },

        "root_causes": root_causes,

        "actions": actions,

        "impact": impact,

        "deployment": deployment,

        "business": business,
    }


class ReportHandler(BaseHandler):
    """GET/POST /api/report — Consulting IAQ report."""

    def _run(self):
        print("[REPORT] === Request received ===")
        self.set_header("Content-Type", "application/json; charset=utf-8")
        try:
            if not DATA_STORE.get("loaded"):
                self.set_status(400)
                self.write(json.dumps({"success": False, "error": "Aucune donnee CSV chargee."}, ensure_ascii=False))
                return

            client_params = None
            try:
                body = self.request.body
                if body:
                    client_params = json.loads(body)
            except Exception:
                pass

            result = report_compute(client_params)
            json_str = json.dumps(result, ensure_ascii=False, default=str)
            self.write(json_str)

        except ValueError as ve:
            print(f"[REPORT] ValueError: {ve}")
            self.set_status(400)
            self.write(json.dumps({"success": False, "error": str(ve)}, ensure_ascii=False))
        except Exception as e:
            print(f"[REPORT] Error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write(json.dumps({"success": False, "error": f"Erreur interne: {e}"}, ensure_ascii=False))

    def post(self):
        self._run()

    def get(self):
        self._run()


class RoiHandler(BaseHandler):
    """POST /api/roi — Dynamic ROI based on real Impact Value data."""

    def _run(self):
        """Shared logic for GET and POST."""
        print("[ROI] === Request received ===")
        self.set_header("Content-Type", "application/json; charset=utf-8")
        try:
            if not DATA_STORE.get("loaded"):
                self.set_status(400)
                self.write(json.dumps({"success": False, "error": "Aucune donnee CSV chargee."}, ensure_ascii=False))
                return

            # Parse client parameters from POST body (if any)
            client_params = None
            try:
                body = self.request.body
                if body:
                    client_params = json.loads(body)
            except Exception:
                pass

            result = roi_compute(client_params)
            # Validate JSON serialization before writing
            json_str = json.dumps(result, ensure_ascii=False, default=str)
            self.write(json_str)

        except ValueError as ve:
            print(f"[ROI] ValueError: {ve}")
            self.set_status(400)
            self.write(json.dumps({"success": False, "error": str(ve)}, ensure_ascii=False))
        except Exception as e:
            print(f"[ROI] Error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write(json.dumps({"success": False, "error": f"Erreur interne: {e}"}, ensure_ascii=False))

    def post(self):
        self._run()

    def get(self):
        self._run()


# ─── Health Risk Handlers ────────────────────────────────────────────

class HealthRiskOverviewHandler(BaseHandler):
    """GET /api/health-risk/overview — Vue d'ensemble risque sanitaire + corrélation CO2."""

    def get(self):
        try:
            if not DATA_STORE.get("loaded"):
                self.write_json({"status": "no_data", "message": "Aucune donnée CSV chargée."})
                return
            overview = health_risk.get_health_risk_overview(DATA_STORE)
            self.write_json(overview)
        except Exception as e:
            print(f"[HealthRisk] Overview error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"status": "error", "message": str(e)})


class HealthRiskConfigHandler(BaseHandler):
    """GET/POST /api/health-risk/config — Config risque sanitaire."""

    def get(self):
        config = health_risk.load_health_config()
        # Auto-detect department if needed
        if not config.get("department") and config.get("auto_detect_department", True):
            dep = health_risk.detect_department_from_outdoor()
            if dep:
                config["department"] = dep
        self.write_json(config)

    def post(self):
        try:
            body = tornado.escape.json_decode(self.request.body) if self.request.body else {}
        except Exception:
            body = {}
        config = health_risk.load_health_config()
        for key in ("department", "co2_alert_threshold", "enabled", "auto_detect_department", "pathologies"):
            if key in body:
                config[key] = body[key]
        health_risk.save_health_config(config)
        self.write_json({"status": "ok", "config": config})


class HealthRiskEpidemicHandler(BaseHandler):
    """GET /api/health-risk/epidemic — Données épidémiologiques brutes."""

    def get(self):
        try:
            config = health_risk.load_health_config()
            department = self.get_argument("department", config.get("department"))
            days = int(self.get_argument("days", "90"))
            data = health_risk.fetch_all_epidemic_data(department=department, days=days)
            self.write_json({"status": "ok", "department": department, "epidemics": data})
        except Exception as e:
            print(f"[HealthRisk] Epidemic error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"status": "error", "message": str(e)})


class HealthRiskAlertsHandler(BaseHandler):
    """GET /api/health-risk/alerts — Alertes corrélation CO2 × épidémie."""

    def get(self):
        try:
            if not DATA_STORE.get("loaded"):
                self.write_json({"status": "no_data", "alerts": [], "summary": {"total_alerts": 0}})
                return
            # Utiliser les données sauvegardées si récentes, sinon recalculer
            saved = health_risk.load_health_data()
            if saved and saved.get("correlation"):
                self.write_json({"status": "ok", **saved["correlation"]})
                return
            # Recalculer
            config = health_risk.load_health_config()
            dep = config.get("department") or health_risk.detect_department_from_outdoor()
            epidemic_data = health_risk.fetch_all_epidemic_data(department=dep)
            correlation = health_risk.compute_correlation_alerts(DATA_STORE, epidemic_data, config)
            self.write_json({"status": "ok", **correlation})
        except Exception as e:
            print(f"[HealthRisk] Alerts error: {e}")
            traceback.print_exc()
            self.set_status(500)
            self.write_json({"status": "error", "message": str(e)})


def make_app():
    return tornado.web.Application(
        [
            (r"/api/status", StatusHandler),
            (r"/api/upload", UploadHandler),
            (r"/api/data", DataHandler),
            (r"/api/timeseries", TimeseriesHandler),
            (r"/api/timeseries15", Timeseries15Handler),
            (r"/api/heatmap", HeatmapHandler),
            (r"/api/floor-snapshot", FloorSnapshotHandler),
            (r"/api/floor-plan", FloorPlanUploadHandler),
            (r"/api/sensor-positions", SensorPositionsHandler),
            (r"/api/sensor-zones", SensorZonesHandler),
            (r"/api/impact-recalc", ImpactRecalcHandler),
            (r"/api/impact-value", ImpactValueHandler),
            (r"/api/roi", RoiHandler),
            (r"/api/energy-drift", EnergyDriftHandler),
            (r"/api/report", ReportHandler),
            # Air extérieur
            (r"/api/outdoor/config", OutdoorConfigHandler),
            (r"/api/outdoor/config/save", OutdoorConfigSaveHandler),
            (r"/api/outdoor/geocode", OutdoorGeocodeHandler),
            (r"/api/outdoor/setup", OutdoorSetupHandler),
            (r"/api/outdoor/search-stations", OutdoorSearchStationsHandler),
            (r"/api/outdoor/select-source", OutdoorSelectSourceHandler),
            (r"/api/outdoor/fetch-data", OutdoorFetchDataHandler),
            (r"/api/outdoor/compare", OutdoorCompareHandler),
            (r"/api/outdoor/comparison", OutdoorComparisonDataHandler),
            (r"/api/outdoor/diagnostic", OutdoorDiagnosticHandler),
            # Risque sanitaire
            (r"/api/health-risk/overview", HealthRiskOverviewHandler),
            (r"/api/health-risk/config", HealthRiskConfigHandler),
            (r"/api/health-risk/epidemic", HealthRiskEpidemicHandler),
            (r"/api/health-risk/alerts", HealthRiskAlertsHandler),
            # Serve public assets
            (r"/public/(.*)", tornado.web.StaticFileHandler, {"path": os.path.join(BASE_DIR, "public")}),
            # SPA catch-all (must be last)
            (r"/(.*)", IndexHandler),
        ],
        debug=True,
    )


def auto_load_csv():
    """Charge automatiquement le CSV s'il existe dans le dossier data/ ou le dossier parent."""
    # Chercher nord.csv dans plusieurs emplacements possibles
    search_paths = [
        os.path.join(BASE_DIR, "data", "nord.csv"),
        os.path.join(BASE_DIR, "nord.csv"),
        os.path.join(os.path.dirname(BASE_DIR), "nord.csv"),
    ]
    for csv_path in search_paths:
        if os.path.exists(csv_path):
            size_mb = os.path.getsize(csv_path) / (1024 * 1024)
            print(f"[Auto-load] Fichier CSV trouve : {csv_path} ({size_mb:.0f} Mo)")
            print(f"[Auto-load] Chargement automatique en cours...")
            process_csv(csv_path)
            return True
    print("[Auto-load] Aucun fichier nord.csv trouve. Utilisez l'interface pour en charger un.")
    return False


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 3001))
    app = make_app()

    # Tornado: allow large uploads
    server = tornado.httpserver.HTTPServer(
        app,
        max_buffer_size=800 * 1024 * 1024,   # 800 Mo buffer
        max_body_size=800 * 1024 * 1024,
    )
    server.listen(port)

    print("=" * 56)
    print("  Bioteos Dashboard - Serveur local")
    print(f"  http://localhost:{port}")
    print("=" * 56)
    print()
    print("  Endpoints:")
    print(f"    GET  /              Page principale")
    print(f"    GET  /api/status    Etat des donnees")
    print(f"    POST /api/upload    Upload CSV")
    print(f"    GET  /api/data      Donnees du dashboard")
    print()

    # ── Chargement automatique du CSV au démarrage ──
    auto_load_csv()

    try:
        tornado.ioloop.IOLoop.current().start()
    except KeyboardInterrupt:
        print("\nArret du serveur.")
