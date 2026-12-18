#!/usr/bin/env python3
"""Экспорт ML-витрины признаков из case-store в parquet/CSV.

Одна строка = кейс (последний run сбора). Признаки — из протокола
методики (``build_quick_context``) и метрик формы (``evaluate_shape``).
Пивоты групп/эффектов строятся по текущим scoring_rules, поэтому состав
колонок стабилен между прогонами при неизменной методике.

Запуск: .venv/bin/python scripts/export_feature_mart.py [--limit N]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from terralogic_engine.quickreport.context import build_quick_context
from terralogic_engine.quickreport.geometry import classify_shape, evaluate_shape
from terralogic_engine.quickreport.rules import (
    ScoringRules,
    load_scoring_rules,
    load_zouit_catalog,
)
from terralogic_engine.store.local import LocalCaseStore

EXTRACTOR_VERSION = 2

EFFECT_CODES = ("E0", "E1", "E2", "E3", "E4", "Q30")


def _num(value: Any) -> float | None:
    """Число из поля ВРИ (int|float|str|None); мусор → None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".").replace("%", "")
    try:
        return float(text)
    except ValueError:
        return None


def _shape_row(store: LocalCaseStore, case_id: str, run_id: str) -> dict[str, Any]:
    """Метрики формы участка через тот же путь aoi, что и configuration."""
    receipts = store.list_collection_receipts(case_id)
    receipt = next((item for item in receipts if item.run_id == run_id), None)
    if receipt is None or receipt.aoi_id is None:
        return {}
    try:
        aoi = store.get_area_of_interest(case_id, receipt.aoi_id)
    except KeyError:
        return {}
    shape = evaluate_shape(
        aoi.parcel_geometry, source_crs=aoi.source_crs, metric_crs=aoi.metric_crs
    )
    if shape is None:
        return {}
    return {
        "shape_label": classify_shape(shape),
        "shape_area_m2": shape.area_m2,
        "shape_perimeter_m": shape.perimeter_m,
        "shape_rectangularity": shape.rectangularity,
        "shape_mrr_length_m": shape.mrr_length_m,
        "shape_mrr_width_m": shape.mrr_width_m,
        "shape_mrr_angle_deg": shape.mrr_angle_deg,
        "shape_parts": shape.parts,
        "shape_largest_part_share": shape.largest_part_share,
        "shape_holes": shape.holes,
        "shape_holes_area_m2": shape.holes_area_m2,
        "shape_integrity": shape.integrity,
    }


def _factor_rows(
    protocol: Any, rules: ScoringRules
) -> dict[str, Any]:
    """Агрегаты по факторам: пивоты групп и кодов эффектов."""
    row: dict[str, Any] = {}
    group_keys = [group.key for group in rules.groups]
    for key in group_keys:
        row[f"group_{key}_ded"] = 0.0
        row[f"group_{key}_raw"] = 0.0
        row[f"group_{key}_q"] = 0.0
        row[f"group_{key}_cov"] = 0.0
    for group in protocol.groups:
        if group.key not in group_keys:
            group_keys.append(group.key)
            row[f"group_{group.key}_ded"] = 0.0
            row[f"group_{group.key}_raw"] = 0.0
            row[f"group_{group.key}_q"] = 0.0
            row[f"group_{group.key}_cov"] = 0.0
        row[f"group_{group.key}_ded"] = group.deduction
        row[f"group_{group.key}_raw"] = group.raw_deduction
        row[f"group_{group.key}_q"] = group.q_part
    for code in EFFECT_CODES:
        row[f"eff_{code}_n"] = 0
    row["eff_special_n"] = 0
    row["eff_none_n"] = 0
    row["n_factors"] = len(protocol.factors)
    row["n_factors_off_score"] = 0
    for factor in protocol.factors:
        if not factor.contributes_to_score:
            row["n_factors_off_score"] += 1
        cov_key = f"group_{factor.group_key}_cov"
        if cov_key in row:
            row[cov_key] = max(row[cov_key], factor.coverage_percent)
        code = factor.effect_code
        if code in EFFECT_CODES:
            row[f"eff_{code}_n"] += 1
        elif code.startswith("special:"):
            row["eff_special_n"] += 1
        else:
            row["eff_none_n"] += 1
    row["n_unmatched_zones"] = len(protocol.unmatched_zones)
    row["n_classes_found"] = sum(
        1 for item in protocol.catalog_coverage if item.state == "found"
    )
    row["n_classes_none"] = sum(
        1 for item in protocol.catalog_coverage if item.state == "none_found"
    )
    row["n_checks"] = len(protocol.checks)
    return row


def _vri_row(context: Any) -> dict[str, Any]:
    """Агрегаты по ВРИ территориальной зоны (документ ПЗЗ / карточка РГИС)."""
    row: dict[str, Any] = {
        "target_use_prefix": context.protocol.target_use_prefix
        if context.protocol
        else None
    }
    regs = context.zone_regulations
    if regs is None:
        row["vri_source"] = None
        return row
    row.update(
        {
            "zone_code": regs.zone_code,
            "vri_source": regs.source,
            "vri_doc_zone_absent": bool(regs.doc_zone_absent),
            "vri_total_uses": regs.total_uses,
            "vri_housing_uses": len(regs.housing_uses),
        }
    )
    kinds = {"main": 0, "aux": 0, "conditional": 0, "unknown": 0}
    floors: list[float] = []
    pcts: list[float] = []
    for use in regs.housing_uses:
        kinds[use.kind if use.kind in kinds else "unknown"] += 1
        value = _num(use.max_floors)
        if value is not None:
            floors.append(value)
        value = _num(use.building_percentage)
        if value is not None:
            pcts.append(value)
    row["vri_n_main"] = kinds["main"]
    row["vri_n_aux"] = kinds["aux"]
    row["vri_n_conditional"] = kinds["conditional"]
    row["vri_n_kind_unknown"] = kinds["unknown"]
    row["vri_max_floors"] = max(floors) if floors else None
    row["vri_max_building_pct"] = max(pcts) if pcts else None
    # параметры целевого ВРИ (префикс протокола, напр. «2.1») — для
    # калибровки 25b/25c (вид разрешения) и 25f/25g (пятно по проценту)
    prefix = row.get("target_use_prefix")
    targets = [
        use
        for use in regs.housing_uses
        if prefix and (use.code or "").startswith(str(prefix))
    ]
    if targets:
        row["vri_target_has_main"] = any(use.kind == "main" for use in targets)
        row["vri_target_has_aux"] = any(use.kind == "aux" for use in targets)
        row["vri_target_has_conditional"] = any(
            use.kind == "conditional" for use in targets
        )
        target_pcts = [v for v in (_num(use.building_percentage) for use in targets) if v is not None]
        target_floors = [v for v in (_num(use.max_floors) for use in targets) if v is not None]
        target_area_min = [v for v in (_num(use.area_min) for use in targets) if v is not None]
        row["vri_target_building_pct"] = max(target_pcts) if target_pcts else None
        row["vri_target_max_floors"] = max(target_floors) if target_floors else None
        row["vri_target_area_min"] = min(target_area_min) if target_area_min else None
    return row


def _case_row(
    store: LocalCaseStore,
    case_id: str,
    cadastral_number: str,
    rules: ScoringRules,
    catalog: Any,
) -> dict[str, Any]:
    context = build_quick_context(store, case_id, rules=rules, catalog=catalog)
    protocol = context.protocol
    row: dict[str, Any] = {
        "case_id": case_id,
        "cadastral_number": cadastral_number,
        "region_code": cadastral_number.split(":", 1)[0],
        "collection_run_id": context.collection_run_id,
        "collected_at": context.collected_at.isoformat(),
        "methodology_version": context.methodology_version,
        "extractor_version": EXTRACTOR_VERSION,
    }
    parcel = context.parcel
    row.update(
        {
            "land_category": parcel.land_category,
            "territorial_zone": parcel.territorial_zone,
            "permitted_use": parcel.permitted_use,
            "passport_area_m2": parcel.area_m2,
            "cadastral_value_rub": parcel.cadastral_value_rub,
        }
    )
    if protocol is not None:
        row.update(
            {
                "score": protocol.score,
                "raw_score": protocol.raw_score,
                "base_score": protocol.base_score,
                "restrictions_total": protocol.restrictions_total,
                "q_total": protocol.q_total,
                "u_total": protocol.u_total,
                "zone_use_state": protocol.zone_use_state,
                "zone_use_deduction": protocol.zone_use_deduction,
                "g": protocol.g,
                "status_key": protocol.status_key,
                "conservative": bool(protocol.conservative),
                "preliminary": bool(protocol.preliminary),
                "n_stop_reasons": len(protocol.stop_reasons),
                "n_suspend_reasons": len(protocol.suspend_reasons),
                "n_preliminary_flags": len(protocol.preliminary_flags),
            }
        )
        if protocol.area is not None:
            row.update(
                {
                    "area_status": protocol.area.status,
                    "area_deduction": protocol.area.deduction,
                    "parcel_area_m2": protocol.area.parcel_area_m2,
                    "s_min_m2": protocol.area.s_min_m2,
                }
            )
        geometry = protocol.geometry
        if geometry is not None:
            row.update(
                {
                    "geom_c": geometry.c,
                    "geom_buildable_area_m2": geometry.buildable_area_m2,
                    "geom_buildable_share": geometry.buildable_share,
                    "geom_buildable_parts": geometry.buildable_parts,
                    "geom_inscribed_radius_m": geometry.inscribed_radius_m,
                }
            )
            if geometry.max_footprint_m is not None:
                row["geom_max_footprint_w_m"] = geometry.max_footprint_m[0]
                row["geom_max_footprint_d_m"] = geometry.max_footprint_m[1]
        comm_states: dict[str, int] = {}
        for comm in protocol.communications:
            comm_states[comm.state] = comm_states.get(comm.state, 0) + 1
        row["comm_states_json"] = json.dumps(comm_states, ensure_ascii=False)
        for source in protocol.sources:
            row[f"src_{source.source}"] = True
        row.update(_factor_rows(protocol, rules))
        row.update(_vri_row(context))
    row.update(_shape_row(store, case_id, context.collection_run_id))
    row["n_missing"] = len(context.missing)
    row["n_warnings"] = len(context.warnings)
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default="case-store", help="путь к case-store")
    parser.add_argument(
        "--out",
        default="case-store/exports/feature-mart",
        help="базовый путь выгрузки без расширения",
    )
    parser.add_argument("--limit", type=int, default=0, help="отладка: первые N кейсов")
    args = parser.parse_args()

    import pandas as pd

    store = LocalCaseStore(args.store)
    rules = load_scoring_rules()
    catalog = load_zouit_catalog()
    cases = store.list_cases()
    if args.limit:
        cases = cases[: args.limit]
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    started = time.monotonic()
    for index, case in enumerate(cases, start=1):
        try:
            rows.append(
                _case_row(store, case.case_id, case.cadastral_number, rules, catalog)
            )
        except Exception as exc:  # noqa: BLE001 — кейс пропускаем, витрина живёт
            errors.append(
                {
                    "case_id": case.case_id,
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(limit=3),
                }
            )
        if index % 50 == 0:
            elapsed = time.monotonic() - started
            print(f"  {index}/{len(cases)} кейсов, {elapsed:.0f} с", flush=True)

    frame = pd.DataFrame(rows)
    # пивоты групп/эффектов: отсутствие группы в прогоне = нулевой вычет
    zero_fill = [c for c in frame.columns if c.startswith(("group_", "eff_"))]
    frame[zero_fill] = frame[zero_fill].fillna(0.0)
    src_fill = [c for c in frame.columns if c.startswith("src_")]
    frame[src_fill] = frame[src_fill].fillna(False).astype(bool)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    parquet_path = out.with_suffix(".parquet")
    csv_path = out.with_suffix(".csv")
    frame.to_parquet(parquet_path, index=False)
    frame.to_csv(csv_path, index=False)
    if errors:
        errors_path = out.with_name(out.name + "-errors.json")
        errors_path.write_text(
            json.dumps(errors, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    print(f"строк: {len(frame)}, колонок: {len(frame.columns)}, ошибок: {len(errors)}")
    if "score" in frame:
        print(frame["score"].describe().round(1).to_string())
    print(f"parquet: {parquet_path}")
    print(f"csv: {csv_path}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
