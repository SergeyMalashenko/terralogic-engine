"""Геометрическая проверка размещения тестового контура дома (методика 6.2, п. 4.4).

Из полигона участка вычитаются применимые отступы (буфер внутрь) и — при
передаче ``blocking`` — зоны с запретом строительства (методика 6.4); в
свободной области ищется размещение контрольного квадрата 12 × 12 м и
тестового 10 × 10 м (перенос + поворот). Поиск детерминирован: сетка с
фиксированным шагом по bbox области, углы — 0°, 90° и ориентация минимального
повёрнутого прямоугольника участка (±90°); при отрицательном результате —
подтверждающий проход с мелкой сеткой и дополнительными углами 45°/135°.
Мультиконтурная область проверяется по «карманам» в порядке убывания площади.
Полное геометрическое включение проверяется ``covers``; библиотека — shapely.

Здесь же — метрики формы участка (``evaluate_shape``): отклонение от
прямоугольной формы, целостность (дырки, разделение), площадь и периметр.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import shapely
from pyproj import Transformer
from shapely import affinity
from shapely.geometry import MultiPolygon, Polygon, box, shape
from shapely.ops import transform as shapely_transform
from shapely.ops import unary_union

LOGGER = logging.getLogger(__name__)

_MAX_CANDIDATES = 120_000  # предохранитель сетки: шаг растёт на больших участках
_MAX_PARTS = 10  # «карманов» свободной области проверяются по убыванию площади


@dataclass(frozen=True)
class ConfigurationOutcome:
    """Результат геометрической проверки: C и клиентская формулировка."""

    c: int  # 0 — с резервом, 5 — впритык, 10 — не размещается
    detail: str  # протокол: отступ, сетка, углы, результат
    # Метрики свободной области (заполнены, когда переданы блокирующие зоны):
    buildable_area_m2: float | None = None  # площадь после отступов и вычета зон
    buildable_share: float | None = None  # доля от площади участка
    buildable_parts: int | None = None  # число связных «карманов»


@dataclass(frozen=True)
class ParcelShape:
    """Метрики формы участка (метрическая CRS кейса).

    Отклонение от прямоугольной формы (rectangularity), целостность
    (дырки и разделение на части), площадь и периметр. В балл не входят —
    метрики протокола и признаки ML-витрины.
    """

    area_m2: float  # чистая площадь контура (за вычетом дырок)
    perimeter_m: float
    rectangularity: float  # S_гросс / S_MRR: 1.0 — идеальный прямоугольник
    mrr_length_m: float  # длинная сторона минимального повёрнутого прямоугольника
    mrr_width_m: float
    mrr_angle_deg: float  # ориентация длинной стороны MRR
    parts: int  # число контуров (мультиполигон)
    largest_part_share: float  # доля площади наибольшей части, (0;1]
    holes: int  # число внутренних колец (исключённые области внутри контура)
    holes_area_m2: float
    integrity: float  # (1 − S_дырок/S_гросс) × largest_part_share
    detail: str  # протокол: габариты, части, дырки


def _mrr_metrics(polygon: Any) -> tuple[float, float, float, float]:
    """MRR: (площадь, длина, ширина, угол длинной стороны в градусах)."""
    rect = polygon.minimum_rotated_rectangle
    coords = list(rect.exterior.coords)
    edges = [
        (math.dist(coords[i], coords[i + 1]), coords[i], coords[i + 1])
        for i in range(len(coords) - 1)
    ]
    edges = [edge for edge in edges if edge[0] > 0]
    if len(edges) < 2:
        return 0.0, 0.0, 0.0, 0.0
    longest = max(edges, key=lambda edge: edge[0])
    shortest = min(edges, key=lambda edge: edge[0])
    (_x1, y1), (_x2, y2) = (longest[1], longest[2])
    angle = math.degrees(math.atan2(y2 - y1, _x2 - _x1)) % 180.0
    return float(rect.area), float(longest[0]), float(shortest[0]), angle


def evaluate_shape(
    parcel_geometry: dict[str, Any],
    *,
    source_crs: str = "EPSG:4326",
    metric_crs: str,
) -> ParcelShape | None:
    """Метрики формы участка; None — контур недостоверен, метрики не считаются.

    Та же нормализация, что и в evaluate_configuration: починка невалидной
    геометрии buffer(0), проекция в metric_crs кейса.
    """
    try:
        polygon = shape(parcel_geometry)
    except Exception:  # noqa: BLE001 — битый GeoJSON
        return None
    if polygon.is_empty:
        return None
    if not polygon.is_valid:
        # починка до проверки площади: у самопересечений («бабочка»)
        # shoelace-площадь нулевая, метрики считаются по починенному контуру
        polygon = polygon.buffer(0)
    if polygon.is_empty or polygon.area <= 0:
        return None
    try:
        transformer = Transformer.from_crs(source_crs, metric_crs, always_xy=True)
        polygon = shapely_transform(transformer.transform, polygon)
    except Exception:  # noqa: BLE001 — без проекции метрические метрики невозможны
        return None

    if isinstance(polygon, MultiPolygon):
        parts = [part for part in polygon.geoms if not part.is_empty and part.area > 0]
    else:
        parts = [polygon]
    if not parts:
        return None
    area = float(polygon.area)
    # периметр — только внешние границы; границы дырок учтены в holes_area
    perimeter = float(sum(part.exterior.length for part in parts))
    largest_share = max(part.area for part in parts) / area
    holes = sum(len(part.interiors) for part in parts)
    holes_area = sum(
        float(Polygon(ring).area) for part in parts for ring in part.interiors
    )
    gross_area = area + holes_area  # габаритная площадь с дырками
    mrr_area, mrr_length, mrr_width, mrr_angle = _mrr_metrics(polygon)
    rectangularity = gross_area / mrr_area if mrr_area > 0 else 0.0
    rectangularity = min(rectangularity, 1.0)  # допуски float
    integrity = (1.0 - holes_area / gross_area) * largest_share
    detail = (
        f"площадь {area:.0f} м²; периметр {perimeter:.0f} м; "
        f"MRR {mrr_length:.1f}×{mrr_width:.1f} м под {mrr_angle:.1f}°; "
        f"R={rectangularity:.3f}; частей {len(parts)}; "
        f"дырок {holes} ({holes_area:.0f} м²); целостность {integrity:.3f}"
    )
    return ParcelShape(
        area_m2=area,
        perimeter_m=perimeter,
        rectangularity=rectangularity,
        mrr_length_m=mrr_length,
        mrr_width_m=mrr_width,
        mrr_angle_deg=mrr_angle,
        parts=len(parts),
        largest_part_share=largest_share,
        holes=holes,
        holes_area_m2=holes_area,
        integrity=integrity,
        detail=detail,
    )


def _orientation_angles(polygon: Any) -> tuple[float, float]:
    """Углы ориентации минимального повёрнутого прямоугольника (0 и +90°)."""
    try:
        rect = polygon.minimum_rotated_rectangle
        coords = list(rect.exterior.coords)
        if len(coords) < 2:
            return 0.0, 90.0
        dx = coords[1][0] - coords[0][0]
        dy = coords[1][1] - coords[0][1]
        angle = math.degrees(math.atan2(dy, dx)) % 180.0
        return angle, (angle + 90.0) % 180.0
    except Exception:  # noqa: BLE001 — degenerate геометрия: только осевые углы
        return 0.0, 90.0


def _fits(region: Any, side: float, angles: tuple[float, ...], step: float) -> bool:
    """Квадрат side×side размещается в region: сетка переносов × углы поворота."""
    if region.is_empty:
        return False
    # мультиконтурная область (после вычета зон): каждый «карман» проверяется
    # отдельно, наибольшие первыми — bbox объединения раздут и разрежен
    parts = getattr(region, "geoms", None)
    if parts is not None:
        ordered = sorted(
            (part for part in parts if not part.is_empty),
            key=lambda part: part.area,
            reverse=True,
        )
        return any(
            _fits_single(part, side, angles, step) for part in ordered[:_MAX_PARTS]
        )
    return _fits_single(region, side, angles, step)


def _fits_single(
    region: Any, side: float, angles: tuple[float, ...], step: float
) -> bool:
    """Сетка переносов × углы поворота по одному связному полигону."""
    if region.is_empty:
        return False
    min_x, min_y, max_x, max_y = region.bounds
    span_x = max_x - min_x
    span_y = max_y - min_y
    if span_x <= 0 or span_y <= 0:
        return False
    # шаг растёт, чтобы число кандидатов не превышало предохранитель
    while (span_x / step + 1) * (span_y / step + 1) * len(angles) > _MAX_CANDIDATES:
        step *= 2.0
    half = side / 2.0
    # кроме сетки — позиции с выравниванием по границам/центру области
    # (точное вписывание «контур в контур» сетка может не накрыть)
    anchors_x = {min_x + half, max_x - half, (min_x + max_x) / 2.0}
    anchors_y = {min_y + half, max_y - half, (min_y + max_y) / 2.0}
    xs = sorted(anchors_x | {min_x + step / 2.0 + k * step for k in range(int(span_x / step) + 2)})
    ys = sorted(anchors_y | {min_y + step / 2.0 + k * step for k in range(int(span_y / step) + 2)})
    for y in ys:
        for x in xs:
            if x - half < min_x or x + half > max_x or y - half < min_y or y + half > max_y:
                continue
            cell = box(x - half, y - half, x + half, y + half)
            if region.covers(cell):
                return True
            for angle in angles:
                if (
                    angle % 180.0
                    and region.covers(affinity.rotate(cell, angle, origin=(x, y)))
                ):
                    return True
    return False


def evaluate_configuration(
    parcel_geometry: dict[str, Any],
    margin_m: float,
    *,
    source_crs: str = "EPSG:4326",
    metric_crs: str,
    test_m: float,
    control_m: float,
    grid_step_m: float,
    fine_grid_step_m: float,
    tight_c: int,
    no_fit_c: int,
    blocking: Sequence[dict[str, Any]] | None = None,
) -> ConfigurationOutcome | None:
    """C по методике 4.4; None — контур недостоверен, тест не выполнен.

    Геометрия хранится в source_crs (EPSG:4326); отступы и тестовые контуры
    метрические — перед проверкой контур переводится в metric_crs кейса.

    blocking — геометрии зон с запретом строительства (тот же source_crs):
    область размещения = участок − отступы − блокирующие зоны (методика 6.4).
    Пятно ищется в свободной области; в протокол добавляются её площадь,
    доля от участка и число связных «карманов».
    """
    try:
        polygon = shape(parcel_geometry)
    except Exception:  # noqa: BLE001 — битый GeoJSON
        return None
    if polygon.is_empty or polygon.area <= 0:
        return None
    if not polygon.is_valid:
        polygon = polygon.buffer(0)  # геометрическое исправление фиксируется в detail
    if polygon.is_empty or polygon.area <= 0:
        return None
    try:
        transformer = Transformer.from_crs(source_crs, metric_crs, always_xy=True)
        polygon = shapely_transform(transformer.transform, polygon)
    except Exception:  # noqa: BLE001 — без проекции метрический тест невозможен
        return None
    base_angles = _orientation_angles(polygon)
    region = polygon.buffer(-margin_m)
    detail = (
        f"отступ {margin_m:g} м; сетка {grid_step_m:g} м; углы "
        f"0/90/{base_angles[0]:.1f}°; shapely {shapely.__version__}"
    )
    buildable_area: float | None = None
    buildable_share: float | None = None
    buildable_parts: int | None = None
    if blocking:
        blocking_shapes = []
        for item in blocking:
            try:
                zone = shape(item)
            except Exception:  # noqa: BLE001 — битая геометрия зоны пропускается
                LOGGER.warning("configuration: пропущена битая геометрия зоны")
                continue
            if zone.is_empty:
                continue
            if not zone.is_valid:
                zone = zone.buffer(0)
            if zone.is_empty:
                continue
            blocking_shapes.append(zone)
        if blocking_shapes:
            try:
                union = shapely_transform(
                    transformer.transform, unary_union(blocking_shapes)
                )
                region = region.difference(union)
                buildable_area = float(region.area)
                buildable_share = (
                    buildable_area / float(polygon.area) if polygon.area > 0 else 0.0
                )
                parts = getattr(region, "geoms", None)
                buildable_parts = (
                    len([part for part in parts if not part.is_empty])
                    if parts is not None
                    else (0 if region.is_empty else 1)
                )
                detail += (
                    f"; свободная область {buildable_area:.0f} м² "
                    f"({100.0 * buildable_share:.1f}% участка), "
                    f"карманов {buildable_parts}"
                )
            except Exception:  # noqa: BLE001 — сбой вычитания не роняет проверку
                LOGGER.warning("configuration: вычитание блокирующих зон не удалось")
    if region.is_empty:
        return ConfigurationOutcome(
            c=no_fit_c,
            detail=f"{detail}; область пуста",
            buildable_area_m2=buildable_area,
            buildable_share=buildable_share,
            buildable_parts=buildable_parts,
        )
    outcome_kwargs = {
        "buildable_area_m2": buildable_area,
        "buildable_share": buildable_share,
        "buildable_parts": buildable_parts,
    }
    # контрольный контур с резервом
    if _fits(region, control_m, (0.0, 90.0, *base_angles), grid_step_m):
        return ConfigurationOutcome(
            c=0, detail=f"{detail}; 12×12 размещается", **outcome_kwargs
        )
    # тестовый контур
    if _fits(region, test_m, (0.0, 90.0, *base_angles), grid_step_m):
        return ConfigurationOutcome(
            c=tight_c, detail=f"{detail}; 10×10 размещается", **outcome_kwargs
        )
    # подтверждающий поиск мелкой сеткой с диагональными углами
    fine_angles = (0.0, 45.0, 90.0, 135.0, *base_angles)
    if _fits(region, test_m, fine_angles, fine_grid_step_m):
        return ConfigurationOutcome(
            c=tight_c,
            detail=f"{detail}; 10×10 размещается (мелкая сетка {fine_grid_step_m:g} м)",
            **outcome_kwargs,
        )
    return ConfigurationOutcome(
        c=no_fit_c,
        detail=f"{detail}; 10×10 не размещается (подтверждено мелкой сеткой)",
        **outcome_kwargs,
    )
