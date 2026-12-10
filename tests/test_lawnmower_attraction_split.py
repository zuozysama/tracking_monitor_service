import math

import pytest

from algorithms import patrol_planner as planner
from domain.models import GeoPoint, TaskArea


PATH = [(0, 0), (1000, 0), (1000, 1000), (0, 1000), (0, 2000), (1000, 2000)]


@pytest.mark.parametrize("angle", [0.0, 37.0, 90.0])
@pytest.mark.parametrize(
    ("path", "ownship", "expected"),
    [
        # A valid offset into the finite scanline must remain. Removing it
        # would skip the part of the initial scanline that is still unscanned.
        (PATH, (0, 1000), [(0, 1000), (0, 2000), (1000, 2000), (200, 1000), (1000, 1000), (1000, 0), (0, 0)]),
        # There is no remaining prefix when snapping to the first corner.
        (PATH, (0, 0), PATH),
        # The reverse offset from this endpoint would extend beyond the row.
        (PATH, (0, 2000), [(0, 2000), (1000, 2000), (0, 1000), (1000, 1000), (1000, 0), (0, 0)]),
        # Projection may also create an out-of-segment reverse offset.
        (PATH[:4], (50, 250), [(50, 0), (1000, 0), (1000, 1000), (0, 1000), (0, 0)]),
        # A projection offset that stays inside its row must be preserved.
        (PATH[:4], (500, 250), [(500, 0), (1000, 0), (1000, 1000), (0, 1000), (300, 0), (0, 0)]),
    ],
)
def test_lower_start_stays_within_original_scanline(path, ownship, expected, angle):
    def point(coords):
        return planner._LocalPoint(*planner._rotate_xy(*coords, angle))

    result = planner._split_lawnmower_path_at_ownship(
        [point(p) for p in path], point(ownship), 200.0, angle
    )
    assert len(result) == len(expected)
    for actual, coords in zip(result, expected):
        target = point(coords)
        assert actual.x == pytest.approx(target.x, abs=1e-6)
        assert actual.y == pytest.approx(target.y, abs=1e-6)


POLYGON = [
    (124.254106, 21.263358), (124.477458, 21.260510),
    (124.572734, 21.323234), (124.418222, 21.439038),
    (124.241634, 21.438574),
]


def generate(ownship):
    return planner.generate_simple_patrol_waypoints(
        TaskArea(area_type="polygon", points=[GeoPoint(longitude=x, latitude=y) for x, y in POLYGON]),
        12.0, num_passes=8, scan_radius_m=1500.0, boundary_clearance_m=1500.0,
        ownship_point=ownship, ownship_heading_deg=0.0, pattern="lawnmower",
    )


def test_reported_region_omits_outward_point_and_keeps_original_lower_corners():
    result = generate(GeoPoint(longitude=124.275, latitude=21.315))
    assert len(result) == 14
    # The former point 11 becomes point 10; no extension to the task boundary.
    assert result[10].longitude == pytest.approx(124.26607424952245, abs=1e-9)
    assert result[10].latitude == pytest.approx(21.29872843098839, abs=1e-9)
    assert not any(
        abs(p.longitude - 124.24979162096479) < 1e-9
        and abs(p.latitude - 21.323969629011753) < 1e-9
        for p in result
    )


def test_opposite_endpoint_start_preserves_initial_scanline_coverage():
    # Snapping to the forward end of the row must still retain its valid
    # reverse offset, rather than jumping to the nearest unvisited corner.
    result = generate(GeoPoint(longitude=124.55614444196286, latitude=21.324774597123646))
    _, lon, lat = planner._project_to_local([GeoPoint(longitude=x, latitude=y) for x, y in POLYGON])
    a = planner._project_point_to_local(GeoPoint(longitude=124.26427485417453, latitude=21.324007684939726), lon, lat)
    b = planner._project_point_to_local(GeoPoint(longitude=124.55614444196286, latitude=21.324774597123646), lon, lat)
    midpoint = planner._LocalPoint((a.x + b.x) / 2, (a.y + b.y) / 2)
    path = [planner._project_point_to_local(p, lon, lat) for p in result]
    assert math.isfinite(planner._min_distance_to_path(midpoint, path))
    assert planner._min_distance_to_path(midpoint, path) <= 1500.0
