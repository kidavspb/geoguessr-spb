import json
import math
from pathlib import Path

from shapely import coverage_is_valid, get_parts, total_bounds
from shapely.affinity import affine_transform
from shapely.geometry import MultiPolygon, Point, Polygon, shape

from districts import district_svg_paths, load_districts


DATA_PATH = Path(__file__).resolve().parents[1] / 'data' / 'spb_districts.geojson'

EXPECTED_DISTRICTS = {
    'admiralteysky': ('Адмиралтейский район', 1114193),
    'vasileostrovsky': ('Василеостровский район', 1114252),
    'vyborgsky': ('Выборгский район', 1114354),
    'kalininsky': ('Калининский район', 1114806),
    'kirovsky': ('Кировский район', 1114809),
    'kolpinsky': ('Колпинский район', 337424),
    'krasnogvardeysky': ('Красногвардейский район', 1114895),
    'krasnoselsky': ('Красносельский район', 363103),
    'kronshtadtsky': ('Кронштадтский район', 1115082),
    'kurortny': ('Курортный район', 1115366),
    'moskovsky': ('Московский район', 338636),
    'nevsky': ('Невский район', 368287),
    'petrogradsky': ('Петроградский район', 1114905),
    'petrodvortsovy': ('Петродворцовый район', 367375),
    'primorsky': ('Приморский район', 1115367),
    'pushkinsky': ('Пушкинский район', 338635),
    'frunzensky': ('Фрунзенский район', 369514),
    'tsentralny': ('Центральный район', 1114902),
}

CONTROL_POINTS = {
    # landmark: (latitude, longitude, district id)
    'Исаакиевский собор': (59.9343, 30.3061, 'admiralteysky'),
    'Стрелка Васильевского острова': (59.9443, 30.3065, 'vasileostrovsky'),
    'центр Колпино': (59.7480, 30.5880, 'kolpinsky'),
    'центр Кронштадта': (59.9911, 29.7770, 'kronshtadtsky'),
    'центр Сестрорецка': (60.0980, 29.9638, 'kurortny'),
    'Петропавловская крепость': (59.9500, 30.3167, 'petrogradsky'),
    'Большой Петергофский дворец': (59.8845, 29.9084, 'petrodvortsovy'),
    'Екатерининский дворец': (59.7154, 30.3957, 'pushkinsky'),
    'Эрмитаж': (59.9398, 30.3146, 'tsentralny'),
}


def load_features():
    document = json.loads(DATA_PATH.read_text(encoding='utf-8'))
    assert document['type'] == 'FeatureCollection'
    assert set(document) == {'type', 'features'}
    return document['features']


def test_district_dataset_has_exact_stable_catalog():
    features = load_features()

    assert len(features) == 18
    actual = {}
    relation_ids = []
    for feature in features:
        assert feature['type'] == 'Feature'
        assert set(feature) == {'type', 'properties', 'geometry'}
        assert set(feature['properties']) == {'id', 'name', 'osm_relation_id'}
        district_id = feature['properties']['id']
        assert district_id not in actual
        actual[district_id] = (
            feature['properties']['name'],
            feature['properties']['osm_relation_id'],
        )
        relation_ids.append(feature['properties']['osm_relation_id'])

    assert actual == EXPECTED_DISTRICTS
    assert len(relation_ids) == len(set(relation_ids))


def test_district_geometries_are_valid_non_overlapping_coverage():
    geometries = [shape(feature['geometry']) for feature in load_features()]

    assert all(not geometry.is_empty for geometry in geometries)
    assert all(geometry.is_valid for geometry in geometries)
    assert all(geometry.geom_type in {'Polygon', 'MultiPolygon'} for geometry in geometries)
    assert bool(coverage_is_valid(geometries))

    for index, first in enumerate(geometries):
        for second in geometries[index + 1:]:
            assert first.intersection(second).area <= 1e-14


def test_district_multipolygons_keep_islands_and_hole():
    geometries = {
        feature['properties']['id']: shape(feature['geometry'])
        for feature in load_features()
    }

    assert geometries['krasnoselsky'].geom_type == 'MultiPolygon'
    assert len(geometries['krasnoselsky'].geoms) == 2
    assert sum(len(polygon.interiors) for polygon in geometries['krasnoselsky'].geoms) == 1
    assert geometries['kronshtadtsky'].geom_type == 'MultiPolygon'
    assert len(geometries['kronshtadtsky'].geoms) == 15
    assert geometries['petrodvortsovy'].geom_type == 'MultiPolygon'
    assert len(geometries['petrodvortsovy'].geoms) == 2


def test_known_landmarks_resolve_to_expected_districts():
    geometries = {
        feature['properties']['id']: shape(feature['geometry'])
        for feature in load_features()
    }

    for label, (latitude, longitude, expected_id) in CONTROL_POINTS.items():
        point = Point(longitude, latitude)
        matches = [
            district_id
            for district_id, geometry in geometries.items()
            if geometry.covers(point)
        ]
        assert matches == [expected_id], label


def test_picker_paths_preserve_islands_holes_shared_edges_and_landmarks():
    """Проверяем именно округлённые SVG-контуры, которые получит браузер."""
    paths = district_svg_paths()
    assert set(paths) == set(EXPECTED_DISTRICTS)
    districts = load_districts()
    west, south, _, north = total_bounds([d.geometry for d in districts])
    scale_y = 20_000
    scale_x = scale_y * math.cos(math.radians((north + south) / 2))
    transform = [scale_x, 0, 0, -scale_y, -west * scale_x, north * scale_y]
    projected = {}
    for district in districts:
        rings = []
        for path in paths[district.id].removesuffix('Z').split('Z'):
            start, steps = path.removeprefix('M').split('l')
            x, y = map(int, start.split())
            ring = [(x, y)]
            numbers = list(map(int, steps.split()))
            for dx, dy in zip(numbers[::2], numbers[1::2], strict=True):
                x, y = x + dx, y + dy
                ring.append((x, y))
            rings.append(ring)
        parts = []
        for polygon in get_parts(district.geometry):
            exterior = rings.pop(0)
            holes = [rings.pop(0) for _ in polygon.interiors]
            parts.append(Polygon(exterior, holes))
        assert not rings
        result = MultiPolygon(parts)
        assert result.is_valid
        # Даже при максимальном увеличении на холсте высотой 420 px
        # упрощение должно оставаться в пределах пикселя.
        original = affine_transform(district.geometry, transform)
        pixel_scale = 420 * 4.5 / ((north - south) * scale_y)
        assert result.hausdorff_distance(original) * pixel_scale < 1
        projected[district.id] = result
    assert coverage_is_valid(list(projected.values()))

    for label, (lat, lon, expected_id) in CONTROL_POINTS.items():
        point = Point((lon - west) * scale_x, (north - lat) * scale_y)
        assert projected[expected_id].contains(point), label


def test_canonical_geojson_payload_stays_bounded():
    # Guards against accidentally checking in raw Overpass/Nominatim metadata
    # or an excessively detailed, multi-megabyte geometry response.
    assert 100_000 < DATA_PATH.stat().st_size < 400_000
