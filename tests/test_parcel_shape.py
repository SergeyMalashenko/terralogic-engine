"""Метрики формы участка (evaluate_shape): синтетические контуры в метрах."""

from __future__ import annotations

import pytest
from shapely import affinity
from shapely.geometry import MultiPolygon, Polygon, mapping

from terralogic_engine.quickreport import ParcelShape, evaluate_shape

CRS = "EPSG:32637"  # UTM 37N: identity-трансформ, координаты в метрах


def _eval(geometry: dict) -> ParcelShape:
    outcome = evaluate_shape(geometry, source_crs=CRS, metric_crs=CRS)
    assert outcome is not None
    return outcome


def _rectangle(width: float, depth: float) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [[(0, 0), (width, 0), (width, depth), (0, depth), (0, 0)]],
    }


def test_square_is_ideal_rectangle():
    """Квадрат 20×20: полное заполнение MRR, единый контур без дырок."""
    shape = _eval(_rectangle(20, 20))
    assert shape.area_m2 == pytest.approx(400.0)
    assert shape.perimeter_m == pytest.approx(80.0)
    assert shape.rectangularity == pytest.approx(1.0, abs=1e-6)
    assert shape.mrr_length_m == pytest.approx(20.0)
    assert shape.mrr_width_m == pytest.approx(20.0)
    assert shape.parts == 1
    assert shape.largest_part_share == pytest.approx(1.0)
    assert shape.holes == 0
    assert shape.holes_area_m2 == pytest.approx(0.0)
    assert shape.integrity == pytest.approx(1.0)


def test_elongated_rectangle_keeps_rectangularity():
    """Полоса 10×50: вытянутость не снижает прямоугольность — MRR совпадает."""
    shape = _eval(_rectangle(10, 50))
    assert shape.rectangularity == pytest.approx(1.0, abs=1e-6)
    assert shape.mrr_length_m == pytest.approx(50.0)
    assert shape.mrr_width_m == pytest.approx(10.0)


def test_rotated_square_fills_its_mrr():
    """Квадрат под 45°: MRR поворачивается вместе с ним, R = 1."""
    rotated = affinity.rotate(Polygon([(0, 0), (20, 0), (20, 20), (0, 20)]), 45.0)
    shape = _eval(dict(mapping(rotated)))
    assert shape.rectangularity == pytest.approx(1.0, abs=1e-6)
    assert shape.area_m2 == pytest.approx(400.0, rel=1e-6)
    assert shape.mrr_angle_deg == pytest.approx(45.0, abs=1e-6)


def test_l_shape_reduces_rectangularity():
    """Г-образный контур: 20×20 + пристройка 10×10 → R = 500/600."""
    ell = Polygon([(0, 0), (20, 0), (20, 10), (30, 10), (30, 20), (0, 20), (0, 0)])
    shape = _eval(dict(mapping(ell)))
    assert shape.area_m2 == pytest.approx(500.0)
    assert shape.rectangularity == pytest.approx(500.0 / 600.0, abs=1e-6)
    assert shape.parts == 1
    assert shape.integrity == pytest.approx(1.0)  # дырок нет, контур один


def test_hole_reduces_integrity_not_rectangularity():
    """Квадрат 20×20 с дыркой 5×5: R от внешнего контура = 1.0,
    целостность = 375/400, периметр — только внешняя граница."""
    outer = [(0, 0), (20, 0), (20, 20), (0, 20), (0, 0)]
    hole = [(8, 8), (13, 8), (13, 13), (8, 13), (8, 8)]
    shape = _eval({"type": "Polygon", "coordinates": [outer, hole]})
    assert shape.area_m2 == pytest.approx(375.0)
    assert shape.perimeter_m == pytest.approx(80.0)
    assert shape.holes == 1
    assert shape.holes_area_m2 == pytest.approx(25.0)
    assert shape.rectangularity == pytest.approx(1.0, abs=1e-6)
    assert shape.integrity == pytest.approx(375.0 / 400.0, abs=1e-6)


def test_multipart_reduces_integrity_via_largest_share():
    """Две части 20×20 и 10×10: частей 2, доля наибольшей 0.8."""
    multi = MultiPolygon(
        [
            Polygon([(0, 0), (20, 0), (20, 20), (0, 20), (0, 0)]),
            Polygon([(50, 0), (60, 0), (60, 10), (50, 10), (50, 0)]),
        ]
    )
    shape = _eval(dict(mapping(multi)))
    assert shape.area_m2 == pytest.approx(500.0)
    assert shape.parts == 2
    assert shape.largest_part_share == pytest.approx(0.8)
    assert shape.integrity == pytest.approx(0.8)


def test_degenerate_and_broken_geometry_returns_none():
    """Недостоверный контур: пустой, нулевой площади, битый GeoJSON."""
    assert evaluate_shape({}, source_crs=CRS, metric_crs=CRS) is None
    line = {"type": "Polygon", "coordinates": [[(0, 0), (10, 0), (0, 0)]]}
    assert evaluate_shape(line, source_crs=CRS, metric_crs=CRS) is None
    broken = {"type": "Polygon", "coordinates": "oops"}
    assert evaluate_shape(broken, source_crs=CRS, metric_crs=CRS) is None


def test_self_intersecting_geometry_is_repaired():
    """«Бабочка» чинится buffer(0) до проверки площади: shoelace-площадь
    самопересечения нулевая, метрики считаются по починенному контуру."""
    bowtie = {
        "type": "Polygon",
        "coordinates": [[(0, 0), (20, 20), (20, 0), (0, 20), (0, 0)]],
    }
    shape = _eval(bowtie)
    assert shape.area_m2 == pytest.approx(100.0)  # один треугольник 10×20/2
    assert shape.parts == 1


def test_wgs84_square_projects_to_metric_area():
    """WGS84-квадрат ~0.001° под Москвой: площадь в LAEA близка к сферической."""
    lon, lat, d = 37.0, 55.7, 0.001
    geometry = {
        "type": "Polygon",
        "coordinates": [
            [(lon, lat), (lon + d, lat), (lon + d, lat + d), (lon, lat + d), (lon, lat)]
        ],
    }
    metric_crs = (
        f"+proj=laea +lat_0={lat + d / 2} +lon_0={lon + d / 2} "
        "+datum=WGS84 +units=m +no_defs"
    )
    shape = evaluate_shape(geometry, source_crs="EPSG:4326", metric_crs=metric_crs)
    assert shape is not None
    # 0.001° широты ≈ 111.32 м; 0.001° долготы на 55.7°N ≈ 62.6 м
    expected = 111.32 * 62.6
    assert shape.area_m2 == pytest.approx(expected, rel=0.02)
    assert shape.rectangularity == pytest.approx(1.0, abs=1e-3)
