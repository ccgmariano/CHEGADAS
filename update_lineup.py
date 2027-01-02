#!/usr/bin/env python3
"""Motor principal Lineup -> AIS (Open Waters).

Executa os coletores ativos definidos em config/ports.json, resolve MMSIs novos
com cache permanente em data/mmsi_cache.json, consulta posições AIS na janela de
ETA de 5 dias (além de navios atracados/fundeados/em acompanhamento), aplica as
regras de classificação e limpeza de saída, e gera data/<porto>.json.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import math
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config" / "ports.json"
DATA_DIR = ROOT_DIR / "data"
MMSI_CACHE_PATH = DATA_DIR / "mmsi_cache.json"

OPENWATERS_BASE = "https://ais.openwaters.io/v1"
AISSTREAM_WS_URL = "wss://stream.aisstream.io/v0/stream"
USER_AGENT = "lineup-ais/1.0 (+https://github.com/ccgmariano)"

BRT = timezone(timedelta(hours=-3))

# Constantes de conversão e classificação
NM_TO_KM = 1.852
KNOT_TO_KMH = 1.852

ETA_WINDOW_DAYS = 5
AIS_MAX_AGE_HOURS = 24
AIS_DYNAMIC_MAX_AGE_HOURS = 3   # Sinal > 3h não gera ETA dinâmico (cai para ETA SCPar)
AISSTREAM_LISTEN_SECONDS = 18   # Janela curta de escuta no WebSocket AISStream.io

BERTHED_MAX_DIST_KM = 2.8       # ~1,5 NM
BERTHED_MAX_SPEED_KMH = 1.9     # ~1 nó
SAILING_MIN_SPEED_KMH = 3.7     # ~2 nós
DEPARTURE_MIN_DIST_KM = 3.7     # ~2 NM

MMSI_BATCH_SIZE = 10            # Limite anônimo por consulta /v1/vessels?mmsi=...


def normalize_name(name: str) -> str:
    """Normaliza nome de navio para chave de cache e comparação."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^A-Za-z0-9\s]", " ", text.upper())
    return re.sub(r"\s+", " ", text).strip()


def normalize_dest(dest: str | None) -> str:
    """Normaliza campo DESTINATION do AIS (remove espaços, hífens e pontuação)."""
    if not dest:
        return ""
    raw = dest.upper().strip()
    # Quando o destino vem no formato ORIGEM>DESTINO (ex.: ARZAE>BRIBB), usa o trecho final
    if ">" in raw:
        raw = raw.split(">")[-1].strip()
    elif "->" in raw:
        raw = raw.split("->")[-1].strip()
    return re.sub(r"[^A-Z0-9]", "", raw)


def destination_matches_port(dest: str | None, aliases: list[str]) -> bool:
    norm = normalize_dest(dest)
    if not norm:
        return False
    norm_aliases = [re.sub(r"[^A-Z0-9]", "", a.upper()) for a in aliases if a]
    for alias in norm_aliases:
        if norm == alias or alias in norm:
            return True
    return False


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def format_br_number(value: float, decimals: int = 1) -> str:
    return f"{value:.{decimals}f}".replace(".", ",")


def format_remaining_br(hours: float) -> str:
    if hours < 1.0:
        mins = max(1, int(round(hours * 60)))
        return f"~{mins} min restantes"
    return f"~{format_br_number(hours, 1)}h restantes"


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")


def _openwaters_headers() -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    token = os.environ.get("OPENWATERS_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def openwaters_get(session: requests.Session, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
    url = f"{OPENWATERS_BASE}{path}"
    try:
        resp = session.get(url, params=params, headers=_openwaters_headers(), timeout=20)
        if resp.status_code == 429:
            retry_after = min(int(resp.headers.get("Retry-After", "2")), 10)
            time.sleep(retry_after)
            resp = session.get(url, params=params, headers=_openwaters_headers(), timeout=20)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[openwaters] Aviso na consulta {path} ({params}): {exc}")
        return None


def parse_ais_feature(feature: dict[str, Any]) -> dict[str, Any] | None:
    props = feature.get("properties") or {}
    geom = feature.get("geometry") or {}
    coords = geom.get("coordinates") or []
    mmsi = props.get("mmsi") or feature.get("id")
    if not mmsi:
        return None
    lon = coords[0] if len(coords) >= 2 else None
    lat = coords[1] if len(coords) >= 2 else None
    return {
        "mmsi": int(mmsi),
        "imo": int(props["imo"]) if props.get("imo") else None,
        "name": (props.get("name") or "").strip() or None,
        "flag": props.get("flag"),
        "callsign": props.get("callsign"),
        "length": props.get("length"),
        "beam": props.get("beam"),
        "draught": props.get("draught"),
        "ship_type": props.get("type"),
        "destination": (props.get("destination") or "").strip() or None,
        "sog_kn": props.get("sog"),
        "cog": props.get("cog"),
        "heading": props.get("heading"),
        "nav_status": props.get("nav_status"),
        "lat": lat,
        "lon": lon,
        "near": props.get("near"),
        "position_at": props.get("position_at") or props.get("seen"),
        "seen": props.get("seen") or props.get("position_at"),
        "source": props.get("source"),
    }


def _score_candidate(
    cand: dict[str, Any],
    target_norm: str,
    target_loa: float | None,
    port_lat: float,
    port_lon: float,
) -> float:
    cand_norm = normalize_name(cand.get("name") or "")
    if not cand_norm:
        return -999.0

    score = 0.0
    if cand_norm == target_norm:
        score += 100.0
    elif cand_norm.startswith(target_norm) or target_norm.startswith(cand_norm):
        score += 55.0
    else:
        # Comparação por tokens principais (ex.: "COSCO SHIPP SINCERE" vs "COSCO SHIPPING SINCERE")
        t_tokens = set(target_norm.split())
        c_tokens = set(cand_norm.split())
        overlap = len(t_tokens & c_tokens)
        if overlap >= max(1, len(t_tokens) - 1):
            score += 45.0
        else:
            return -999.0

    # Tipo AIS: cargueiros (70-79) e tanques (80-89) ganham prioridade; lazer (36-37) penalizado
    ship_type = cand.get("ship_type")
    if isinstance(ship_type, int):
        if 70 <= ship_type <= 89:
            score += 30.0
        elif ship_type in (36, 37, 30, 50, 52):
            score -= 50.0
    else:
        score += 5.0

    # Comparação de comprimento (LOA)
    cand_len = cand.get("length")
    if target_loa and isinstance(cand_len, (int, float)) and cand_len > 0:
        diff = abs(target_loa - float(cand_len))
        if diff <= 8.0:
            score += 40.0
        elif diff <= 20.0:
            score += 15.0
        elif diff > 45.0:
            score -= 60.0

    # Proximidade geográfica ao porto
    if cand.get("lat") is not None and cand.get("lon") is not None:
        dist = haversine_km(cand["lat"], cand["lon"], port_lat, port_lon)
        if dist <= 100.0:
            score += 25.0
        elif dist <= 1500.0:
            score += 12.0
        elif dist <= 5000.0:
            score += 4.0

    return score


def resolve_mmsi(
    session: requests.Session,
    vessel: dict[str, Any],
    port_cfg: dict[str, Any],
    mmsi_cache: dict[str, Any],
    local_vessels: list[dict[str, Any]],
) -> tuple[int | None, dict[str, Any] | None]:
    """Resolve MMSI usando cache permanente -> snapshot local -> busca Open Waters."""
    name_norm = normalize_name(vessel["name"])
    imo = vessel.get("imo")

    # 1. Cache por IMO ou Nome normalizado
    if imo and f"IMO:{imo}" in mmsi_cache:
        entry = mmsi_cache[f"IMO:{imo}"]
        return int(entry["mmsi"]), entry
    if name_norm in mmsi_cache:
        entry = mmsi_cache[name_norm]
        return int(entry["mmsi"]), entry

    port_lat = port_cfg["coords"]["lat"]
    port_lon = port_cfg["coords"]["lon"]
    loa = vessel.get("loa_m")

    # 2. Tenta encontrar no snapshot local do porto (zero requisições extras)
    best_cand = None
    best_score = -999.0
    for cand in local_vessels:
        sc = _score_candidate(cand, name_norm, loa, port_lat, port_lon)
        if sc > best_score:
            best_score = sc
            best_cand = cand

    match_method = "openwaters_local_bbox"

    # 3. Se não achou localmente, consulta /v1/vessels?q=...&around=lat,lon
    if best_score < 85.0:
        queries = [vessel["name"].strip()]
        # Se nome tem ponto ou abreviação (ex.: KASSIOPI.GR), tenta versão limpa
        cleaned_q = re.sub(r"[^A-Za-z0-9\s]", " ", vessel["name"]).strip()
        if cleaned_q and cleaned_q != queries[0]:
            queries.append(cleaned_q)

        for q in queries:
            if len(q) < 2:
                continue
            time.sleep(0.25)
            data = openwaters_get(
                session,
                "/vessels",
                {"q": q, "around": f"{port_lat:.4f},{port_lon:.4f}"},
            )
            if not data:
                continue
            for feat in data.get("features") or []:
                cand = parse_ais_feature(feat)
                if not cand:
                    continue
                sc = _score_candidate(cand, name_norm, loa, port_lat, port_lon)
                if sc > best_score:
                    best_score = sc
                    best_cand = cand
                    match_method = "openwaters_search"
            if best_score >= 120.0:
                break

    if best_cand and best_score >= 85.0:
        entry = {
            "mmsi": best_cand["mmsi"],
            "imo": best_cand.get("imo"),
            "ais_name": best_cand.get("name"),
            "flag": best_cand.get("flag"),
            "length": best_cand.get("length"),
            "ship_type": best_cand.get("ship_type"),
            "match_score": round(best_score, 1),
            "match_method": match_method,
            "resolved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        mmsi_cache[name_norm] = entry
        if entry.get("imo"):
            mmsi_cache[f"IMO:{entry['imo']}"] = entry
        return int(entry["mmsi"]), entry

    return None, None


def is_ais_recent(ais: dict[str, Any] | None, now_utc: datetime) -> bool:
    if not ais or ais.get("lat") is None or ais.get("lon") is None:
        return False
    ts_str = ais.get("position_at") or ais.get("seen")
    if not ts_str:
        return False
    try:
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return (now_utc - ts) <= timedelta(hours=AIS_MAX_AGE_HOURS)
    except ValueError:
        return False


def is_within_eta_window(vessel: dict[str, Any], now_brt: datetime, state_entry: dict[str, Any] | None) -> bool:
    """Retorna True se o navio deve ser consultado no AIS (atracado, fundeado, ativo ou ETA <= 5 dias)."""
    if vessel.get("lineup_status") in ("atracado", "fundeado"):
        return True
    if state_entry and state_entry.get("was_berthed"):
        return True
    eta_iso = vessel.get("eta_lineup")
    if not eta_iso:
        return False
    try:
        eta_dt = datetime.fromisoformat(eta_iso)
    except ValueError:
        return False
    return eta_dt <= (now_brt + timedelta(days=ETA_WINDOW_DAYS))


def fetch_local_bbox_snapshot(session: requests.Session, port_cfg: dict[str, Any]) -> dict[int, dict[str, Any]]:
    lat = port_cfg["coords"]["lat"]
    lon = port_cfg["coords"]["lon"]
    bbox = f"{lat - 0.6:.4f},{lon - 0.6:.4f},{lat + 0.6:.4f},{lon + 0.6:.4f}"
    data = openwaters_get(session, "/vessels", {"bbox": bbox, "max_age": "24h"})
    found: dict[int, dict[str, Any]] = {}
    if not data:
        return found
    for feat in data.get("features") or []:
        parsed = parse_ais_feature(feat)
        if parsed:
            found[parsed["mmsi"]] = parsed
    return found


def fetch_vessels_by_mmsi(session: requests.Session, mmsis: list[int]) -> dict[int, dict[str, Any]]:
    results: dict[int, dict[str, Any]] = {}
    unique_mmsis = sorted(set(mmsis))
    for i in range(0, len(unique_mmsis), MMSI_BATCH_SIZE):
        batch = unique_mmsis[i : i + MMSI_BATCH_SIZE]
        if i > 0:
            time.sleep(0.25)
        data = openwaters_get(
            session,
            "/vessels",
            {"mmsi": ",".join(str(m) for m in batch), "max_age": "24h"},
        )
        if not data:
            continue
        for feat in data.get("features") or []:
            parsed = parse_ais_feature(feat)
            if parsed:
                results[parsed["mmsi"]] = parsed
    return results


def _parse_iso_utc(ts_str: str | None) -> datetime | None:
    if not ts_str:
        return None
    raw = ts_str.strip()
    # AISStream usa "2026-12-29 19:50:12.123456 +0000 UTC"
    if raw.endswith(" UTC"):
        raw = raw[:-4].strip()
        if raw.endswith(" +0000"):
            raw = raw[:-6].strip() + "+00:00"
        raw = raw.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_ais_fresh_for_dynamic(ais: dict[str, Any] | None, now_utc: datetime) -> bool:
    """Retorna True apenas se o sinal AIS tiver idade <= AIS_DYNAMIC_MAX_AGE_HOURS (3h)."""
    if not ais or ais.get("lat") is None or ais.get("lon") is None:
        return False
    ts = _parse_iso_utc(ais.get("position_at") or ais.get("seen"))
    if ts is None:
        return False
    return (now_utc - ts) <= timedelta(hours=AIS_DYNAMIC_MAX_AGE_HOURS)


async def _listen_aisstream(
    api_key: str,
    mmsis: list[int],
    listen_seconds: int = AISSTREAM_LISTEN_SECONDS,
) -> dict[int, dict[str, Any]]:
    import websockets

    found: dict[int, dict[str, Any]] = {}
    target_set = set(mmsis)
    sub_msg = {
        "APIKey": api_key,
        "BoundingBoxes": [[[-90, -180], [90, 180]]],
        "FiltersShipMMSI": [str(m) for m in sorted(target_set)[:50]],
        "FilterMessageTypes": [
            "PositionReport",
            "StandardClassBPositionReport",
            "ShipStaticData",
        ],
    }

    async with websockets.connect(AISSTREAM_WS_URL, open_timeout=10, close_timeout=5) as ws:
        await ws.send(json.dumps(sub_msg))
        deadline = time.monotonic() + listen_seconds
        got_position: set[int] = set()

        while time.monotonic() < deadline and len(got_position) < len(target_set):
            rem = max(0.5, deadline - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            except asyncio.TimeoutError:
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            if "error" in msg:
                print(f"[aisstream] Erro retornado pelo servidor: {msg['error']}")
                break

            mtype = msg.get("MessageType")
            meta = msg.get("MetaData") or {}
            payload = (msg.get("Message") or {}).get(mtype) or {}
            mmsi_raw = meta.get("MMSI") or payload.get("UserID")
            if not mmsi_raw:
                continue
            mmsi = int(mmsi_raw)
            if mmsi not in target_set:
                continue

            seen_dt = _parse_iso_utc(meta.get("time_utc")) or datetime.now(timezone.utc)
            seen_iso = seen_dt.isoformat().replace("+00:00", "Z")
            rec = found.setdefault(
                mmsi,
                {
                    "mmsi": mmsi,
                    "imo": None,
                    "name": (meta.get("ShipName") or "").strip() or None,
                    "flag": None,
                    "callsign": None,
                    "length": None,
                    "beam": None,
                    "draught": None,
                    "ship_type": None,
                    "destination": None,
                    "sog_kn": None,
                    "cog": None,
                    "heading": None,
                    "nav_status": None,
                    "lat": None,
                    "lon": None,
                    "near": None,
                    "position_at": None,
                    "seen": seen_iso,
                    "source": "aisstream",
                },
            )
            rec["seen"] = seen_iso
            if meta.get("ShipName"):
                rec["name"] = str(meta["ShipName"]).strip()

            if mtype in ("PositionReport", "StandardClassBPositionReport"):
                lat = payload.get("Latitude", meta.get("latitude"))
                lon = payload.get("Longitude", meta.get("longitude"))
                if lat is not None and lon is not None and not (lat == 0 and lon == 0):
                    rec["lat"] = float(lat)
                    rec["lon"] = float(lon)
                    rec["position_at"] = seen_iso
                    got_position.add(mmsi)
                sog = payload.get("Sog")
                if sog is not None and float(sog) < 102.0:
                    rec["sog_kn"] = float(sog)
                cog = payload.get("Cog")
                if cog is not None and float(cog) < 360.0:
                    rec["cog"] = float(cog)
                hdg = payload.get("TrueHeading")
                if hdg is not None and int(hdg) < 360:
                    rec["heading"] = int(hdg)
                if payload.get("NavigationalStatus") is not None:
                    rec["nav_status"] = payload.get("NavigationalStatus")
            elif mtype == "ShipStaticData":
                dest = (payload.get("Destination") or "").strip()
                if dest:
                    rec["destination"] = dest
                imo = payload.get("ImoNumber")
                if imo:
                    rec["imo"] = int(imo)
                if payload.get("Name"):
                    rec["name"] = str(payload["Name"]).strip()
                if payload.get("Type") is not None:
                    rec["ship_type"] = payload.get("Type")

    return {m: r for m, r in found.items() if r.get("lat") is not None and r.get("lon") is not None}


def fetch_aisstream_positions(
    mmsis: list[int],
    existing_by_mmsi: dict[int, dict[str, Any]],
    now_utc: datetime,
) -> dict[int, dict[str, Any]]:
    """Consulta opcional no AISStream.io (via secret AISSTREAM_API_KEY) para MMSIs sem sinal fresco (<3h)."""
    api_key = os.environ.get("AISSTREAM_API_KEY", "").strip()
    if not api_key:
        return {}

    target_mmsis = sorted(
        {m for m in mmsis if not is_ais_fresh_for_dynamic(existing_by_mmsi.get(m), now_utc)}
    )
    if not target_mmsis:
        return {}

    try:
        stream_hits = asyncio.run(_listen_aisstream(api_key, target_mmsis))
    except Exception as exc:
        print(f"[aisstream] Aviso na consulta complementar: {exc}")
        return {}

    merged: dict[int, dict[str, Any]] = {}
    for mmsi, fresh in stream_hits.items():
        old = existing_by_mmsi.get(mmsi)
        if old:
            old_ts = _parse_iso_utc(old.get("position_at") or old.get("seen"))
            new_ts = _parse_iso_utc(fresh.get("position_at") or fresh.get("seen"))
            if old_ts and new_ts and new_ts <= old_ts:
                continue
            # Preserva metadados estáticos (destino, IMO, bandeira) se o AISStream enviou só PositionReport
            for field in ("destination", "imo", "flag", "name", "length", "beam", "ship_type"):
                if not fresh.get(field) and old.get(field):
                    fresh[field] = old[field]
        merged[mmsi] = fresh

    if merged:
        print(f"[aisstream] Complemento recebido para {len(merged)} navio(s): {sorted(merged.keys())}")
    return merged


def process_port(
    session: requests.Session,
    port_cfg: dict[str, Any],
    mmsi_cache: dict[str, Any],
) -> dict[str, Any]:
    port_code = port_cfg["code"]
    print(f"\n=== Atualizando porto: {port_cfg['name']} ({port_code}) ===")

    # 1. Executa coletor modular
    collector_mod = importlib.import_module(port_cfg["collector"])
    collected = collector_mod.collect(port_cfg)
    raw_vessels: list[dict[str, Any]] = collected.get("vessels") or []
    print(f"[{port_code}] Lineup coletado ({collected.get('source_used')}): {len(raw_vessels)} navios")

    # 2. Carrega estado persistente do porto
    state_path = DATA_DIR / f"state_{port_code}.json"
    port_state: dict[str, Any] = load_json(state_path, {"vessels": {}})
    vessel_states: dict[str, dict[str, Any]] = port_state.get("vessels") or {}

    now_utc = datetime.now(timezone.utc)
    now_brt = now_utc.astimezone(BRT)

    # 3. Snapshot local do porto (1 chamada) para acelerar resolução e posições próximas
    local_by_mmsi = fetch_local_bbox_snapshot(session, port_cfg)
    local_list = list(local_by_mmsi.values())

    # 4. Filtra navios dentro da janela de 5 dias (ou atracados/fundeados/em acompanhamento)
    #    e resolve MMSIs faltantes
    eligible_keys: set[str] = set()
    mmsi_by_key: dict[str, int] = {}
    cache_meta_by_key: dict[str, dict[str, Any]] = {}
    unresolved_names: list[str] = []

    for v in raw_vessels:
        norm = normalize_name(v["name"])
        voy = (v.get("voyage") or "").strip()
        vkey = f"{norm}#{voy}" if voy else norm
        v["_key"] = vkey
        v["_norm_name"] = norm

        st = vessel_states.get(vkey)
        in_window = is_within_eta_window(v, now_brt, st)
        v["_in_window"] = in_window

        if in_window:
            eligible_keys.add(vkey)
            mmsi = v.get("mmsi")
            meta = None
            if mmsi:
                mmsi = int(mmsi)
            else:
                mmsi, meta = resolve_mmsi(session, v, port_cfg, mmsi_cache, local_list)
            if mmsi:
                mmsi_by_key[vkey] = mmsi
                if meta:
                    cache_meta_by_key[vkey] = meta
            else:
                unresolved_names.append(v["name"])
        else:
            # Se já existir no cache, apenas anexa o MMSI/IMO conhecido sem consultar AIS
            cached = mmsi_cache.get(norm)
            if cached:
                cache_meta_by_key[vkey] = cached

    # 5. Consulta AIS em lote apenas para MMSIs elegíveis que não estão frescos no snapshot local
    mmsis_to_fetch = [m for m in mmsi_by_key.values() if m not in local_by_mmsi]
    remote_by_mmsi = fetch_vessels_by_mmsi(session, mmsis_to_fetch) if mmsis_to_fetch else {}
    ais_by_mmsi = {**remote_by_mmsi, **local_by_mmsi}

    # 5b. Fonte complementar opcional: AISStream.io para MMSIs sem sinal fresco (< 3h)
    aisstream_by_mmsi = fetch_aisstream_positions(list(mmsi_by_key.values()), ais_by_mmsi, now_utc)
    if aisstream_by_mmsi:
        ais_by_mmsi.update(aisstream_by_mmsi)

    # 6. Classificação, cálculo de distância/velocidade/ETA e regra de saída
    port_lat = port_cfg["coords"]["lat"]
    port_lon = port_cfg["coords"]["lon"]
    coastal_factor = float(port_cfg.get("coastal_factor", 1.12))
    aliases = port_cfg.get("destination_aliases") or []

    active_vessels: list[dict[str, Any]] = []
    new_vessel_states: dict[str, dict[str, Any]] = {}
    removed_departed: list[str] = []

    for v in raw_vessels:
        vkey = v["_key"]
        in_window = v["_in_window"]
        prev_state = vessel_states.get(vkey, {})
        was_berthed = bool(prev_state.get("was_berthed", False))

        mmsi = mmsi_by_key.get(vkey)
        cache_meta = cache_meta_by_key.get(vkey) or {}
        if not mmsi and cache_meta.get("mmsi"):
            mmsi = int(cache_meta["mmsi"])

        ais = ais_by_mmsi.get(mmsi) if (in_window and mmsi) else None
        ais_recent = is_ais_recent(ais, now_utc)
        ais_fresh = is_ais_fresh_for_dynamic(ais, now_utc)

        dist_km: float | None = None
        dist_nm: float | None = None
        speed_kmh: float | None = None
        sog_kn: float | None = None
        dest_raw: str | None = None
        dest_matches = False

        if ais_recent and ais:
            raw_km = haversine_km(ais["lat"], ais["lon"], port_lat, port_lon)
            dist_km = round(raw_km * coastal_factor, 2)
            dist_nm = round(dist_km / NM_TO_KM, 2)
            sog = ais.get("sog_kn")
            sog_kn = round(float(sog), 1) if sog is not None else 0.0
            speed_kmh = round(float(sog) * KNOT_TO_KMH, 1) if sog is not None else 0.0
            dest_raw = ais.get("destination")
            dest_matches = destination_matches_port(dest_raw, aliases)

        # Regra de saída/limpeza: se já esteve atracado e saiu do porto, remove da lista ativa e limpa estado
        if was_berthed and ais_recent and dist_km is not None and speed_kmh is not None:
            dest_divergent = bool(normalize_dest(dest_raw)) and not dest_matches
            left_port = dist_km >= DEPARTURE_MIN_DIST_KM and speed_kmh > SAILING_MIN_SPEED_KMH
            if dest_divergent or left_port:
                removed_departed.append(v["name"])
                continue

        # Classificação principal
        status = "previsto"
        eta_source = "lineup"
        eta_dynamic: str | None = None
        remaining_hours: float | None = None
        remaining_br: str | None = None
        ais_note: str | None = None

        if ais_recent and dist_km is not None and speed_kmh is not None:
            if dist_km <= BERTHED_MAX_DIST_KM and speed_kmh <= BERTHED_MAX_SPEED_KMH:
                status = "atracado"
                was_berthed = True
                eta_source = "ais_berth"
            elif speed_kmh > SAILING_MIN_SPEED_KMH and dest_matches and ais_fresh:
                status = "navegando"
                eta_source = "ais_dynamic"
                seen_utc = _parse_iso_utc(ais.get("position_at") or ais.get("seen")) or now_utc
                travel_hours = dist_km / speed_kmh
                eta_dt = (seen_utc + timedelta(hours=travel_hours)).astimezone(BRT)
                remaining_hours = round(max(0.0, (eta_dt - now_brt).total_seconds() / 3600.0), 2)
                remaining_br = "Chegando" if remaining_hours <= 0.03 else format_remaining_br(remaining_hours)
                eta_dynamic = eta_dt.isoformat()
            elif speed_kmh > SAILING_MIN_SPEED_KMH and dest_matches and not ais_fresh:
                status = "previsto"
                ais_note = f"Sinal AIS antigo (>{AIS_DYNAMIC_MAX_AGE_HOURS}h, provável alto-mar — mantido ETA do lineup)"
            else:
                # Fallback: destino ausente/divergente ou navio parado fora do cais
                if v.get("lineup_status") == "fundeado":
                    status = "fundeado"
                    ais_note = "Fundeado aguardando atracação"
                elif v.get("lineup_status") == "atracado":
                    status = "atracado"
                    was_berthed = True
                else:
                    status = "previsto"
                    if not normalize_dest(dest_raw):
                        ais_note = "Destino AIS ausente (mantido ETA do lineup)"
                    elif not dest_matches:
                        ais_note = f"Destino AIS divergente: {dest_raw} (mantido ETA do lineup)"
                    else:
                        ais_note = "Baixa velocidade / aguardando (mantido ETA do lineup)"
        else:
            # Sem sinal AIS recente ou fora da janela de 5 dias
            if v.get("lineup_status") == "atracado":
                status = "atracado"
                was_berthed = True
                ais_note = "Sem sinal AIS recente (status do lineup)"
            elif v.get("lineup_status") == "fundeado":
                status = "fundeado"
                ais_note = "Sem sinal AIS recente (status do lineup)"
            else:
                status = "previsto"
                if not in_window:
                    ais_note = f"Fora da janela AIS de {ETA_WINDOW_DAYS} dias"
                elif not mmsi:
                    ais_note = "MMSI ainda não identificado no AIS"
                else:
                    ais_note = "Sem sinal AIS recente (alto-mar / fora de cobertura)"

        # Atualiza estado persistente para navios em acompanhamento ativo
        if in_window or was_berthed:
            new_vessel_states[vkey] = {
                "name": v["name"],
                "mmsi": mmsi,
                "was_berthed": was_berthed,
                "last_status": status,
                "last_ais_seen": ais.get("seen") if ais_recent and ais else prev_state.get("last_ais_seen"),
                "last_position": (
                    {"lat": ais["lat"], "lon": ais["lon"]}
                    if ais_recent and ais
                    else prev_state.get("last_position")
                ),
                "first_seen": prev_state.get("first_seen") or now_utc.isoformat().replace("+00:00", "Z"),
                "last_updated": now_utc.isoformat().replace("+00:00", "Z"),
            }

        item = {
            "id": vkey,
            "name": v["name"],
            "voyage": v.get("voyage"),
            "imo": (ais.get("imo") if ais else None) or cache_meta.get("imo") or v.get("imo"),
            "mmsi": mmsi,
            "flag": (ais.get("flag") if ais else None) or cache_meta.get("flag"),
            "loa_m": v.get("loa_m"),
            "berth": v.get("berth"),
            "cargo": v.get("cargo"),
            "operator": v.get("operator"),
            "agency": v.get("agency"),
            "shipowner": v.get("shipowner"),
            "origin": v.get("origin"),
            "tonnage_planned": v.get("tonnage_planned"),
            "tonnage_done": v.get("tonnage_done"),
            "lineup_status": v.get("lineup_status"),
            "status": status,
            "eta_lineup": v.get("eta_lineup"),
            "etd_lineup": v.get("etd_lineup"),
            "eta_dynamic": eta_dynamic,
            "eta_source": eta_source,
            "remaining_hours": remaining_hours,
            "remaining_br": remaining_br,
            "ais_in_window": in_window,
            "ais_recent": ais_recent,
            "ais_note": ais_note,
            "ais": (
                {
                    "lat": ais["lat"],
                    "lon": ais["lon"],
                    "distance_km": dist_km,
                    "distance_nm": dist_nm,
                    "distance_br": f"{format_br_number(dist_km, 1)} km" if dist_km is not None else None,
                    "speed_kmh": speed_kmh,
                    "sog_kn": sog_kn,
                    "speed_br": f"{format_br_number(speed_kmh, 1)} km/h" if speed_kmh is not None else None,
                    "destination": dest_raw,
                    "destination_matches_port": dest_matches,
                    "nav_status": ais.get("nav_status"),
                    "near": ais.get("near"),
                    "seen": ais.get("seen"),
                    "source": ais.get("source"),
                }
                if ais_recent and ais
                else None
            ),
        }
        active_vessels.append(item)

    # Ordenação amigável: Atracado -> Navegando -> Fundeado -> Previsto, depois por ETA
    status_order = {"atracado": 0, "navegando": 1, "fundeado": 2, "previsto": 3}
    active_vessels.sort(
        key=lambda x: (
            status_order.get(x["status"], 9),
            x.get("eta_dynamic") or x.get("eta_lineup") or "9999",
        )
    )

    counts = {
        "total": len(active_vessels),
        "atracado": sum(1 for x in active_vessels if x["status"] == "atracado"),
        "navegando": sum(1 for x in active_vessels if x["status"] == "navegando"),
        "fundeado": sum(1 for x in active_vessels if x["status"] == "fundeado"),
        "previsto": sum(1 for x in active_vessels if x["status"] == "previsto"),
        "ais_window_count": len(eligible_keys),
        "ais_live_count": sum(1 for x in active_vessels if x["ais_recent"]),
        "mmsi_unresolved_count": len(unresolved_names),
        "removed_departed_count": len(removed_departed),
    }

    # Salva estado persistente do porto
    save_json(
        state_path,
        {
            "port": port_code,
            "updated_at": now_utc.isoformat().replace("+00:00", "Z"),
            "vessels": new_vessel_states,
        },
    )

    # Salva payload final consumido pelo frontend
    payload = {
        "port": {
            "code": port_code,
            "name": port_cfg["name"],
            "short_name": port_cfg.get("short_name", port_cfg["name"]),
            "state": port_cfg.get("state"),
            "unlocode": port_cfg.get("unlocode"),
            "coords": port_cfg["coords"],
            "coastal_factor": coastal_factor,
            "destination_aliases": aliases,
            "source_name": port_cfg.get("source_name"),
            "source_url": port_cfg.get("source_url"),
        },
        "updated_at": now_brt.isoformat(),
        "rdo_emitted_at": collected.get("emitted_at"),
        "source_used": collected.get("source_used"),
        "eta_window_days": ETA_WINDOW_DAYS,
        "summary": counts,
        "diagnostics": {
            "mmsi_unresolved": unresolved_names,
            "removed_departed": removed_departed,
        },
        "vessels": active_vessels,
        "attribution": "AIS data provided by Open Waters AIS (https://openwaters.io/ais/)",
    }
    out_path = DATA_DIR / f"{port_code}.json"
    save_json(out_path, payload)

    print(
        f"[{port_code}] Concluído: {counts['total']} navios "
        f"(atracados={counts['atracado']}, navegando={counts['navegando']}, "
        f"fundeados={counts['fundeado']}, previstos={counts['previsto']} | "
        f"janela AIS={counts['ais_window_count']}, com sinal={counts['ais_live_count']}, "
        f"sem MMSI={counts['mmsi_unresolved_count']}, removidos={counts['removed_departed_count']})"
    )
    if unresolved_names:
        print(f"[{port_code}] MMSIs não resolvidos nesta rodada: {', '.join(unresolved_names)}")

    return payload


def main() -> None:
    config = load_json(CONFIG_PATH, {"ports": []})
    ports = [p for p in config.get("ports", []) if p.get("active", True)]
    if not ports:
        print("Nenhum porto ativo encontrado em config/ports.json.")
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    mmsi_cache: dict[str, Any] = load_json(MMSI_CACHE_PATH, {})

    session = requests.Session()
    for port_cfg in ports:
        try:
            process_port(session, port_cfg, mmsi_cache)
        except Exception as exc:
            print(f"[ERRO] Falha ao processar porto {port_cfg.get('code')}: {exc}")
            raise

    save_json(MMSI_CACHE_PATH, mmsi_cache)
    print(f"\nCache MMSI salvo em {MMSI_CACHE_PATH.relative_to(ROOT_DIR)} ({len(mmsi_cache)} chaves).")


if __name__ == "__main__":
    main()
