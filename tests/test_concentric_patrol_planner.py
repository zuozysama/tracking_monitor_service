import math
from unittest.mock import patch

import pytest

from algorithms import patrol_planner as planner
from domain.models import GeoPoint, TaskArea


# The polygon and vessel position from patrol_plan_20261026_191925.
POLYGON = [
    (124.254106, 21.263358),
    (124.477458, 21.260510),
    (124.572734, 21.323234),
    (124.418222, 21.439038),
    (124.241634, 21.438574),
]


def generate(ownship):
    return planner.generate_simple_patrol_waypoints(
        task_area=TaskArea(
            area_type="polygon",
            points=[GeoPoint(longitude=lon, latitude=lat) for lon, lat in POLYGON],
        ),
        expected_speed=12.0,
        num_passes=8,
        scan_radius_m=1500.0,
        boundary_clearance_m=1500.0,
        ownship_point=ownship,
        ownship_heading_deg=0.0,
        pattern="concentric",
    )


def test_inside_out_keeps_transition_corner_when_nearest_vertex_changes():
    points = generate(GeoPoint(longitude=124.355, latitude=21.355))
    # At this transition the closest raw vertex changes from index 0 to 1.
    # Follow the anchor's edge to its forward endpoint instead of skipping
    # that endpoint and cutting diagonally across the next ring.
    assert points[20].longitude == pytest.approx(124.31284065457012)
    assert points[21].longitude == pytest.approx(124.41091784734775, abs=1e-9)
    assert points[21].latitude == pytest.approx(21.411970129846377, abs=1e-9)
    assert points[22].longitude == pytest.approx(124.52098219483011, abs=1e-9)


def collinear_overlaps(points):
    """Find positive-length overlaps, allowing isolated endpoint contacts."""
    overlaps = []
    for index, (a, b) in enumerate(zip(points, points[1:])):
        length = math.hypot(b.x - a.x, b.y - a.y)
        if length < 1e-6:
            continue
        ux, uy = (b.x - a.x) / length, (b.y - a.y) / length
        for other in range(index + 2, len(points) - 1):
            c, d = points[other:other + 2]
            if max(abs(ux * (p.y - a.y) - uy * (p.x - a.x)) for p in [c, d]) > 1e-3:
                continue
            positions = [(p.x - a.x) * ux + (p.y - a.y) * uy for p in [c, d]]
            overlap = min(length, max(positions)) - max(0.0, min(positions))
            if overlap > 1.0:
                overlaps.append((index, other, overlap))
    return overlaps


def local_route(points):
    polygon = [GeoPoint(longitude=lon, latitude=lat) for lon, lat in POLYGON]
    local, lon, lat = planner._project_to_local(polygon)
    return local, [planner._project_point_to_local(p, lon, lat) for p in points]


def test_outside_in_starts_at_nearest_outer_vertex_and_covers_skipped_corner():
    # patrol_plan_20261027_114859 previously started 2.94 km along the
    # closing edge, leaving this inset corner 2.86 km from the whole route.
    points = generate(GeoPoint(longitude=124.275, latitude=21.285))
    vertex = GeoPoint(longitude=124.2674080773057, latitude=21.271181023111733)
    assert points[0].longitude == pytest.approx(vertex.longitude, abs=1e-9)
    assert points[0].latitude == pytest.approx(vertex.latitude, abs=1e-9)
    _, route = local_route(points)
    _, lon, lat = planner._project_to_local([
        GeoPoint(longitude=x, latitude=y) for x, y in POLYGON
    ])
    local_vertex = planner._project_point_to_local(vertex, lon, lat)
    assert planner._min_distance_to_path(local_vertex, route) < 1e-6
    assert not collinear_overlaps(route)


@pytest.mark.parametrize("vertex_index", range(len(POLYGON)))
def test_outside_in_selects_nearest_outer_vertex_on_each_side(vertex_index):
    # Vessels just inside the original corners must join the nearest inset
    # corner rather than an edge sample, regardless of the selected seam.
    center_lon = sum(x for x, _ in POLYGON) / len(POLYGON)
    center_lat = sum(y for _, y in POLYGON) / len(POLYGON)
    x, y = POLYGON[vertex_index]
    ownship = GeoPoint(longitude=x * 0.99 + center_lon * 0.01,
                       latitude=y * 0.99 + center_lat * 0.01)
    polygon, lon, lat = planner._project_to_local([
        GeoPoint(longitude=x, latitude=y) for x, y in POLYGON
    ])
    outer = planner._build_concentric_loops(
        planner._normalize_polygon_boundary(polygon), 3000.0, 8,
        start_offset=1500.0, max_vertex_offset=1500.0,
    )[0]
    own_local = planner._project_point_to_local(ownship, lon, lat)
    points = generate(ownship)
    start = planner._project_point_to_local(points[0], lon, lat)
    vertex_distances = [math.hypot(p.x-own_local.x, p.y-own_local.y) for p in outer]
    assert min(math.hypot(start.x-p.x, start.y-p.y) for p in outer) < 1e-6
    assert math.hypot(start.x-own_local.x, start.y-own_local.y) == pytest.approx(
        min(vertex_distances), abs=1e-6,
    )


def test_inside_out_does_not_retrace_nonadjacent_segments():
    points = generate(GeoPoint(longitude=124.355, latitude=21.355))
    _, route = local_route(points)
    assert not collinear_overlaps(route)


def test_inside_out_closes_last_ring_at_actual_entry_anchor():
    points = generate(GeoPoint(longitude=124.355, latitude=21.355))
    # Finish at the entry into the last ring, without retraversing its
    # already-covered entry edge or dropping the unvisited closing edge.
    assert any(
        abs(p.longitude - points[-1].longitude) < 1e-9
        and abs(p.latitude - points[-1].latitude) < 1e-9
        for p in points[:-2]
    )


def test_single_route_does_not_introduce_interior_coverage_gaps():
    points = generate(GeoPoint(longitude=124.355, latitude=21.355))
    polygon, route = local_route(points)
    polygon_xy = [(p.x, p.y) for p in polygon]
    xs, ys = [p.x for p in polygon], [p.y for p in polygon]
    step = 187.5
    uncovered = []
    for i in range(math.ceil((max(xs) - min(xs)) / step) + 1):
        for j in range(math.ceil((max(ys) - min(ys)) / step) + 1):
            point = planner._LocalPoint(min(xs) + i * step, min(ys) + j * step)
            if not planner._point_in_polygon((point.x, point.y), polygon_xy):
                continue
            if planner._min_distance_to_path(point, route) > 1500.0 + 1e-6:
                uncovered.append(point)
    # Four inherited corner samples remain outside sensor range; the six
    # closing-edge gaps in the previous route must not remain or increase.
    assert len(uncovered) <= 4
    assert all(planner._min_distance_to_polygon_edges(p, polygon_xy) < 150.0 for p in uncovered)


def test_tail_cleanup_preserves_intermediate_transition_anchors():
    def path(coords):
        return [planner._LocalPoint(x, y) for x, y in coords]

    first_ring = path([(0, 0), (4, 0), (4, 4), (0, 4), (0, 2), (0, 0)])
    last_ring = path([(1, 1), (3, 1), (3, 3), (1, 3), (1, 2), (1, 1)])
    result = planner._flatten_concentric_paths([first_ring, last_ring])
    coords = [(p.x, p.y) for p in result]
    assert coords == [(0, 0), (4, 0), (4, 4), (0, 4), (0, 2), (1, 1), (3, 1), (3, 3), (1, 3)]


@pytest.mark.parametrize(
    ("entry", "expected_end"),
    [((1.0, 2.0), (1.0, 2.0)), ((1.0, 4.0), (1.0, 3.0))],
)
def test_final_edge_stops_at_entry_without_retracing_outside_extension(entry, expected_end):
    path = [planner._LocalPoint(x, y) for x, y in
            [(1, 1), (3, 1), (3, 3), (1, 3), (1, 2), (1, 1)]]
    result = planner._flatten_concentric_paths([path], planner._LocalPoint(*entry))
    assert (result[-1].x, result[-1].y) == expected_end
    assert not collinear_overlaps(result)


def test_lawnmower_does_not_call_concentric_transition_or_tail_cleanup():
    area = TaskArea(
        area_type="polygon",
        points=[GeoPoint(longitude=lon, latitude=lat) for lon, lat in POLYGON],
    )
    with patch.object(planner, "_compute_anchor_transition", side_effect=AssertionError("concentric transition")), \
         patch.object(planner, "_flatten_concentric_paths", side_effect=AssertionError("concentric cleanup")), \
         patch.object(planner, "_prepare_concentric_paths", side_effect=AssertionError("concentric preparation")):
        points = planner.generate_simple_patrol_waypoints(
            area, 12.0, scan_radius_m=1500.0, boundary_clearance_m=1500.0,
            ownship_point=GeoPoint(longitude=124.355, latitude=21.355), pattern="lawnmower",
        )
    assert len(points) > 3


@pytest.mark.parametrize(
    "ownship",
    [None, GeoPoint(longitude=124.65, latitude=21.2), GeoPoint(longitude=124.26, latitude=21.43)],
)
def test_concentric_no_vessel_outside_and_boundary_start_remain_valid(ownship):
    points = generate(ownship)
    assert len(points) > 3
    polygon = [GeoPoint(longitude=lon, latitude=lat) for lon, lat in POLYGON]
    local, lon, lat = planner._project_to_local(polygon)
    polygon_xy = [(p.x, p.y) for p in planner._normalize_polygon_boundary(local)]
    for point in points:
        position = planner._project_point_to_local(point, lon, lat)
        assert math.isfinite(position.x) and math.isfinite(position.y)
        assert planner._point_in_polygon((position.x, position.y), polygon_xy)
    assert not collinear_overlaps([
        planner._project_point_to_local(point, lon, lat) for point in points
    ])
