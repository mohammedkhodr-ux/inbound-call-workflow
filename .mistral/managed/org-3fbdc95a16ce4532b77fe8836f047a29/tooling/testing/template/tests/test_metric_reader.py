"""`metric_reader` returns each recorded point once, whatever the instrument, and totals them."""

from opentelemetry import metrics
from opentelemetry.metrics import Observation


def test_total_sums_a_counter_on_the_points_matching_dotted_keys(metric_reader) -> None:
    counter = metrics.get_meter(__name__).create_counter("test.lookups")
    counter.add(2, {"cache.name": "a", "outcome": "hit"})
    counter.add(3, {"cache.name": "a", "outcome": "miss"})
    counter.add(5, {"cache.name": "b", "outcome": "hit"})

    assert metric_reader.total("test.lookups", {"cache.name": "a"}) == 5
    assert metric_reader.total("test.lookups", {"cache.name": "a", "outcome": "hit"}) == 2
    assert metric_reader.total("test.lookups") == 10
    assert metric_reader.total("test.absent") == 0


def test_total_counts_a_histogram_s_recordings(metric_reader) -> None:
    histogram = metrics.get_meter(__name__).create_histogram("test.duration")
    histogram.record(0.5, {"http.route": "/a"})
    histogram.record(2.0, {"http.route": "/a"})
    histogram.record(1.0, {"http.route": "/b"})

    assert metric_reader.total("test.duration", {"http.route": "/a"}) == 2
    assert len(metric_reader.points("test.duration", {"http.route": "/a"})) == 1


def test_an_observable_instrument_reads_as_its_current_level(metric_reader) -> None:
    level = {"used": 2}
    metrics.get_meter(__name__).create_observable_up_down_counter(
        "test.connections", callbacks=[lambda _options: [Observation(level["used"], {"state": "used"})]]
    )

    assert [point.value for point in metric_reader.points("test.connections")] == [2]
    level["used"] = 1
    assert [point.value for point in metric_reader.points("test.connections")] == [1]
    assert metric_reader.total("test.connections", {"state": "used"}) == 1


def test_an_observable_series_its_callback_stopped_reporting_is_gone(metric_reader) -> None:
    observations = [Observation(2, {"state": "used"})]
    metrics.get_meter(__name__).create_observable_up_down_counter(
        "test.pool", callbacks=[lambda _options: observations]
    )

    assert metric_reader.total("test.pool") == 2
    observations.clear()
    assert metric_reader.points("test.pool") == []


def test_the_same_observable_from_two_scopes_is_read_from_both(metric_reader) -> None:
    for scope in ("test.a", "test.b"):
        metrics.get_meter(scope).create_observable_up_down_counter(
            "test.shared", callbacks=[lambda _options: [Observation(1, {"state": "used"})]]
        )

    assert metric_reader.total("test.shared", {"state": "used"}) == 2
    assert metric_reader.total("test.shared", {"state": "used"}) == 2, "a second read must not add the levels again"
