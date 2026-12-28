"""Coletor de lineup do Porto de Imbituba (SCPar).

Fonte principal: Relatório Diário de Operações (RDO) em PDF gerado pelo SisTrafegus®
(https://portodeimbituba.com.br/downloads/rdo.pdf).
Fonte fallback: tabela HTML #programacao-navios da página inicial da SCPar.
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timezone, timedelta
from typing import Any

import pdfplumber
import requests

BRT = timezone(timedelta(hours=-3))

USER_AGENT = "lineup-ais/1.0 (+https://github.com/ccgmariano)"

# Faixas de coordenada X (em pontos PDF, página A4 paisagem 842x595)
# calibradas a partir dos cabeçalhos do RDO SisTrafegus da SCPar.
COLS_ESPERADOS_FUNDEADOS = [
    ("name", 0.0, 117.0),
    ("voyage", 117.0, 137.0),
    ("loa", 137.0, 170.0),
    ("date", 170.0, 224.0),
    ("time", 224.0, 256.0),
    ("berth", 256.0, 296.0),
    ("shipowner", 296.0, 389.0),
    ("agency", 389.0, 472.0),
    ("operator", 472.0, 546.0),
    ("origin", 546.0, 625.0),
    ("cargo", 625.0, 745.0),
    ("tonnage_planned", 745.0, 900.0),
]

COLS_ATRACADOS = [
    ("name", 0.0, 117.0),
    ("voyage", 117.0, 137.0),
    ("loa", 137.0, 168.0),
    ("date", 168.0, 224.0),
    ("time", 224.0, 256.0),
    ("berth", 256.0, 296.0),
    ("shipowner", 296.0, 389.0),
    ("agency", 389.0, 472.0),
    ("operator", 472.0, 548.0),
    ("cargo", 548.0, 623.0),
    ("etd_raw", 623.0, 688.0),
    ("tonnage_done", 688.0, 750.0),
    ("tonnage_planned", 750.0, 900.0),
]


def _parse_br_float(value: str) -> float | None:
    cleaned = re.sub(r"[^\d,.-]", "", value or "").strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _clean_berth(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return str(int(text))
    return text


def _parse_br_datetime(date_str: str, time_str: str) -> str | None:
    d = (date_str or "").strip()
    t = (time_str or "").strip()
    m_date = re.search(r"(\d{2}/\d{2}/\d{4})", d)
    if not m_date:
        return None
    m_time = re.search(r"(\d{2}:\d{2})", t)
    hhmm = m_time.group(1) if m_time else "00:00"
    try:
        dt = datetime.strptime(f"{m_date.group(1)} {hhmm}", "%d/%m/%Y %H:%M")
        return dt.replace(tzinfo=BRT).isoformat()
    except ValueError:
        return None


def _parse_short_etd(etd_raw: str, ref_iso: str | None) -> str | None:
    """Converte '30/12 07:00' para ISO-8601 inferindo o ano a partir da data de referência."""
    m = re.search(r"(\d{2})/(\d{2})\s+(\d{2}:\d{2})", etd_raw or "")
    if not m:
        return None
    day, month, hhmm = int(m.group(1)), int(m.group(2)), m.group(3)
    if ref_iso:
        ref_dt = datetime.fromisoformat(ref_iso)
    else:
        ref_dt = datetime.now(BRT)
    year = ref_dt.year
    # Virada de ano (ex.: atracado em dezembro, saída prevista em janeiro)
    if month < ref_dt.month and (ref_dt.month - month) >= 6:
        year += 1
    try:
        dt = datetime.strptime(f"{day:02d}/{month:02d}/{year} {hhmm}", "%d/%m/%Y %H:%M")
        return dt.replace(tzinfo=BRT).isoformat()
    except ValueError:
        return None


def _group_chars_by_line(chars: list[dict[str, Any]], y_tolerance: float = 4.0) -> list[list[dict[str, Any]]]:
    """Agrupa caracteres em linhas horizontais tolerando microdesalinhamentos verticais."""
    if not chars:
        return []
    sorted_chars = sorted(chars, key=lambda c: (c["top"], c["x0"]))
    lines: list[list[dict[str, Any]]] = []
    current_line: list[dict[str, Any]] = [sorted_chars[0]]
    current_y = sorted_chars[0]["top"]

    for ch in sorted_chars[1:]:
        if abs(ch["top"] - current_y) <= y_tolerance:
            current_line.append(ch)
        else:
            lines.append(sorted(current_line, key=lambda c: c["x0"]))
            current_line = [ch]
            current_y = ch["top"]
    if current_line:
        lines.append(sorted(current_line, key=lambda c: c["x0"]))
    return lines


def _chars_to_text(chars: list[dict[str, Any]]) -> str:
    """Reconstrói texto de uma célula inserindo espaços apenas quando há lacuna real."""
    if not chars:
        return ""
    ordered = sorted(chars, key=lambda c: c["x0"])
    out: list[str] = []
    prev_x1: float | None = None
    for ch in ordered:
        txt = ch.get("text", "")
        if prev_x1 is not None and (ch["x0"] - prev_x1) > 1.8:
            if out and not out[-1].endswith(" ") and not txt.startswith(" "):
                out.append(" ")
        out.append(txt)
        prev_x1 = ch["x1"]
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _extract_columns(line_chars: list[dict[str, Any]], col_spec: list[tuple[str, float, float]]) -> dict[str, str]:
    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name, _, _ in col_spec}
    for ch in line_chars:
        x_mid = (ch["x0"] + ch["x1"]) / 2.0
        for name, x_min, x_max in col_spec:
            if x_min <= x_mid < x_max:
                buckets[name].append(ch)
                break
    return {name: _chars_to_text(chars) for name, chars in buckets.items()}


def parse_rdo_pdf(pdf_bytes: bytes) -> dict[str, Any]:
    """Extrai navios atracados, fundeados e esperados do PDF RDO da SCPar."""
    vessels: list[dict[str, Any]] = []
    emitted_at: str | None = None
    current_section: str | None = None

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            lines = _group_chars_by_line(page.chars, y_tolerance=4.0)
            for line_chars in lines:
                full_text = _chars_to_text(line_chars)
                upper = full_text.upper()

                # Captura timestamp de emissão do RDO
                m_emit = re.search(
                    r"Emitido em:\s*(\d{2}/\d{2}/\d{4})\s+às\s+(\d{2}:\d{2})",
                    full_text,
                    re.IGNORECASE,
                )
                if m_emit:
                    emitted_at = _parse_br_datetime(m_emit.group(1), m_emit.group(2))
                    continue

                # Transições de seção
                if "NAVIOS ESPERADOS" in upper:
                    current_section = "esperado"
                    continue
                if "NAVIOS FUNDEADOS" in upper:
                    current_section = "fundeado"
                    continue
                if "NAVIOS ATRACADOS" in upper:
                    current_section = "atracado"
                    continue
                if "NAVIOS SAÍDOS" in upper or "NAVIOS SAIDOS" in upper:
                    current_section = "saido"
                    continue

                if current_section not in ("esperado", "fundeado", "atracado"):
                    continue

                # Ignora linhas de cabeçalho / rodapé
                if upper.startswith("NAVIO ") or "SCPAR PORTO" in upper or upper.startswith("TOTAL"):
                    continue

                col_spec = COLS_ATRACADOS if current_section == "atracado" else COLS_ESPERADOS_FUNDEADOS
                row = _extract_columns(line_chars, col_spec)

                name = row.get("name", "").strip()
                eta_iso = _parse_br_datetime(row.get("date", ""), row.get("time", ""))
                # Linha válida de navio precisa ter nome e data válida
                if not name or not eta_iso:
                    continue

                vessel: dict[str, Any] = {
                    "name": name,
                    "voyage": row.get("voyage") or None,
                    "imo": None,
                    "mmsi": None,
                    "loa_m": _parse_br_float(row.get("loa", "")),
                    "berth": _clean_berth(row.get("berth", "")),
                    "shipowner": row.get("shipowner") or None,
                    "agency": row.get("agency") or None,
                    "operator": row.get("operator") or None,
                    "origin": row.get("origin") or None if current_section != "atracado" else None,
                    "cargo": row.get("cargo") or None,
                    "tonnage_planned": _parse_br_float(row.get("tonnage_planned", "")),
                    "tonnage_done": _parse_br_float(row.get("tonnage_done", "")) if current_section == "atracado" else None,
                    "eta_lineup": eta_iso,
                    "etd_lineup": _parse_short_etd(row.get("etd_raw", ""), eta_iso) if current_section == "atracado" else None,
                    "lineup_status": current_section,
                    "source": "SCPar RDO (PDF)",
                }
                vessels.append(vessel)

    return {
        "emitted_at": emitted_at,
        "source_used": "SCPar RDO (PDF)",
        "vessels": vessels,
    }


def _fetch_fallback_html(url: str, timeout: int = 20) -> dict[str, Any]:
    """Fallback: lê tabela #programacao-navios da página inicial da SCPar (apenas atracados/fundeados)."""
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    resp.raise_for_status()
    html = resp.text

    idx = html.find('id="programacao-navios"')
    if idx == -1:
        return {"emitted_at": None, "source_used": "SCPar HTML (vazio)", "vessels": []}

    end_idx = html.find("</table>", idx)
    table_html = html[idx : end_idx + 8]
    rows = re.findall(r"<tr>(.*?)</tr>", table_html, re.S | re.I)

    vessels: list[dict[str, Any]] = []
    for raw_row in rows[1:]:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", raw_row, re.S | re.I)
        clean = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        if len(clean) < 8:
            continue
        name, situacao, berth, dt_raw, agency, operator, cargo, tons = clean[:8]
        parts = dt_raw.split()
        eta_iso = _parse_br_datetime(parts[0], parts[1] if len(parts) > 1 else "00:00") if parts else None
        status_norm = situacao.lower()
        if "atrac" in status_norm:
            lineup_status = "atracado"
        elif "fund" in status_norm:
            lineup_status = "fundeado"
        else:
            lineup_status = "esperado"

        vessels.append(
            {
                "name": name,
                "voyage": None,
                "imo": None,
                "mmsi": None,
                "loa_m": None,
                "berth": _clean_berth(berth),
                "shipowner": None,
                "agency": agency or None,
                "operator": operator or None,
                "origin": None,
                "cargo": cargo or None,
                "tonnage_planned": _parse_br_float(tons),
                "tonnage_done": None,
                "eta_lineup": eta_iso,
                "etd_lineup": None,
                "lineup_status": lineup_status,
                "source": "SCPar HTML (fallback)",
            }
        )

    return {
        "emitted_at": datetime.now(BRT).isoformat(),
        "source_used": "SCPar HTML (fallback)",
        "vessels": vessels,
    }


def collect(port_cfg: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    """Ponto de entrada padrão do coletor de Imbituba."""
    pdf_url = port_cfg.get("source_url", "https://portodeimbituba.com.br/downloads/rdo.pdf")
    fallback_url = port_cfg.get("fallback_url", "https://portodeimbituba.com.br/")

    try:
        resp = requests.get(pdf_url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        resp.raise_for_status()
        if resp.content[:4] == b"%PDF":
            result = parse_rdo_pdf(resp.content)
            if result["vessels"]:
                return result
    except Exception as exc:
        print(f"[imbituba_scpar] Aviso: falha ao ler RDO PDF ({exc}); tentando fallback HTML...")

    return _fetch_fallback_html(fallback_url, timeout=timeout)
