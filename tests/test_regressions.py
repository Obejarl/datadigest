"""CSV files that used to be read wrongly, or crashed the profiler."""

import json

import pytest

from datadigest.core import stats
from datadigest.core.loader import LoadError, load_csv
from datadigest.core.profile import build_profile


def profile_of(text: str, encoding: str = "utf-8") -> dict:
    profile = build_profile(load_csv(text.encode(encoding)))
    json.dumps(profile, allow_nan=False)
    return profile


def column(profile: dict, name: str) -> dict:
    return next(c for c in profile["columns"] if c["name"] == name)


def warning_types(profile: dict) -> set[str]:
    return {w["type"] for w in profile["warnings"]}


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        (["1.500", "2.250", "12.000"], [1500, 2250, 12000]),
        (["1.500,50", "1.250", "7"], [1500.5, 1250, 7]),
    ],
)
def test_turkish_thousands_separator(cells, expected):
    table = load_csv(("urun;tutar\n" + "".join(f"a;{c}\n" for c in cells)).encode())
    assert table.df["tutar"].tolist() == expected


def test_ambiguous_thousands_are_reported():
    assert "parsing" in warning_types(profile_of("a;b\nx;1.500\ny;2.500\n"))


def test_dot_decimals_stay_decimals():
    table = load_csv(b"a;b\n2.5;1.125\n3.25;2.375\n")
    assert table.df["b"].tolist() == [1.125, 2.375]


def test_trailing_delimiters_do_not_shift_columns():
    table = load_csv(b"id,price,qty\n1,10,100,\n2,20,200,\n")
    assert table.df.to_dict("list") == {"id": [1, 2], "price": [10, 20], "qty": [100, 200]}


def test_extra_fields_with_data_are_an_error():
    with pytest.raises(LoadError, match="Line 2"):
        load_csv(b"a,b\n1,2,3\n4,5\n")


def test_us_dates_are_not_read_day_first():
    rows = "".join(f"{m:02d}/15/2025\n" for m in range(1, 13))
    day = column(profile_of("d\n" + rows), "d")
    assert (day["min"][:10], day["max"][:10], day["missing"]) == ("2025-01-15", "2025-12-15", 0)


def test_ambiguous_dates_are_reported():
    profile = profile_of("d\n" + "".join(f"{m:02d}/01/2025\n" for m in range(1, 13)))
    assert "ambiguous_date" in warning_types(profile)


def test_headers_that_collide_after_stripping():
    assert [c["name"] for c in profile_of("a, a,a.1\n1,2,3\n")["columns"]] == ["a", "a.1", "a.1.1"]


def test_infinite_values_are_counted_not_fatal():
    profile = profile_of("v\n" + "".join(f"{i}\n" for i in range(20)) + "inf\n-inf\n")
    v = column(profile, "v")
    assert (v["infinite"], v["max"], v["missing"]) == (2, 19, 0)
    assert "infinite" in warning_types(profile)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le"])
def test_utf16(encoding):
    table = load_csv("şehir\tsayı\nİzmir\t1\n".encode(encoding))
    assert table.encoding == "utf-16"
    assert list(table.df.columns) == ["şehir", "sayı"]


def test_tiny_numbers_keep_their_value():
    v = column(profile_of("v\n1e-9\n2e-9\n3e-9\n"), "v")
    assert v["mean"] == pytest.approx(2e-9)


def test_leading_zeros_are_kept():
    profile = profile_of("plaka,adet\n01,5\n06,7\n34,9\n")
    assert column(profile, "plaka")["kind"] != "numeric"
    assert profile["preview"]["rows"][0] == ["01", "5"]


def test_timeline_includes_empty_months():
    timeline = column(profile_of("d\n2025-01-05\n2025-04-05\n"), "d")["timeline"]
    assert timeline["labels"] == ["2025-01", "2025-02", "2025-03", "2025-04"]
    assert timeline["counts"] == [1, 0, 0, 1]


def test_clean_names_are_consistent():
    names = ["Ali Veli", "Ayşe Yılmaz", "Mehmet Can", "Zeynep Su"] * 5
    cities = ["İzmir", "Ankara", "Muş", "Eskişehir"] * 5
    rows = "".join(f"{n},{c}\n" for n, c in zip(names, cities, strict=True))
    profile = profile_of("name,city\n" + rows)
    assert profile["advanced"]["consistency"]["score"] > 95


def test_turkish_label_variants():
    import pandas as pd

    values = pd.Series(["İstanbul", "istanbul", "Isparta", "ısparta", "ISPARTA", "kil", "kıl"])
    assert stats._label_variants(values)["groups"] == 2


def test_a_column_centred_on_zero_is_not_sensitive():
    import numpy as np
    import pandas as pd

    x = np.random.default_rng(1).normal(0, 1, 500)
    out = stats._sensitivity(pd.DataFrame({"x": x}), ["x"], [])["columns"][0]
    assert abs(out["mean_shift_pct"]) < 10


# --- optimizers -------------------------------------------------------------


def test_production_with_zero_capacity_does_not_crash():
    import pandas as pd

    from datadigest.optimize import production

    df = pd.DataFrame({"name": ["a", "b"], "profit": [5, 4], "hours": [1, 2], "wood": [1, 1]})
    params = production.ProductionParams(
        name_column="name",
        objective_column="profit",
        resources=[{"column": "hours", "capacity": 0}, {"column": "wood", "capacity": 10}],
    )
    assert production.solve(df, params)["objective"] == 0


@pytest.mark.parametrize(("sense", "scale"), [("min", 5e9), ("max", -5e9)])
def test_assignment_with_huge_values(sense, scale):
    import pandas as pd

    from datadigest.optimize import assignment

    df = pd.DataFrame({"who": ["a", "b"], "t1": [scale, scale], "t2": [None, scale]})
    params = assignment.AssignmentParams(agent_column="who", sense=sense)
    result = assignment.solve(df, params)
    assert len(result["tables"][0]["rows"]) == 2 and result["objective"] == 2 * scale


def test_integer_infeasibility_is_explained():
    import pandas as pd

    from datadigest.optimize import production

    df = pd.DataFrame({"name": ["a"], "profit": [5], "hours": [1], "lo": [0.5], "hi": [0.7]})
    params = production.ProductionParams(
        name_column="name",
        objective_column="profit",
        resources=[{"column": "hours", "capacity": 10}],
        min_column="lo",
        max_column="hi",
        integer=True,
    )
    assert "No whole number" in production.solve(df, params)["insights"][0]


def test_large_transport_problems_stay_small():
    import numpy as np
    import pandas as pd

    from datadigest.optimize import transport

    n = 5_000
    df = pd.DataFrame(
        {
            "site": [f"s{i}" for i in range(n)] + ["demand"],
            "supply": [2] * n + [np.nan],
            "a": [1.0] * n + [n],
            "b": [2.0] * n + [n],
        }
    )
    result = transport.solve(df, transport.TransportParams(source_column="site"))
    assert result["status"] == "optimal"
    assert len(json.dumps(result["charts"], default=float)) < 1_500_000


# --- upload limit -----------------------------------------------------------


@pytest.mark.parametrize("declared", [True, False])
def test_oversized_uploads_are_refused_while_arriving(client, monkeypatch, declared):
    from datadigest.config import get_settings

    monkeypatch.setattr(get_settings(), "max_upload_mb", 1)
    body = (
        b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
        + b"1," * 1_000_000
        + b"\r\n--x--\r\n"
    )
    content = body if declared else (body[i : i + 65536] for i in range(0, len(body), 65536))
    response = client.post(
        "/api/datasets", content=content, headers={"content-type": "multipart/form-data; boundary=x"}
    )
    assert response.status_code == 413 and "1 MB" in response.json()["detail"]


# --- queue and resilience -----------------------------------------------------

QUEUE = "datadigest:jobs"


def test_redis_outage_on_upload_is_reported_not_left_queued(queued_client, redis, factory, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    from datadigest.models import Dataset, Status
    from tests.conftest import upload

    def down(*args, **kwargs):
        raise RedisConnectionError("down")

    monkeypatch.setattr(redis, "lpush", down)
    assert upload(queued_client).status_code == 503
    with factory() as db:
        assert db.query(Dataset).one().status == Status.FAILED


def test_a_broken_queue_entry_does_not_stop_the_worker(redis):
    from datadigest import jobqueue

    redis.lpush(QUEUE, "dataset:not-a-uuid")
    assert jobqueue.dequeue(redis, QUEUE, timeout=1) is None
    assert jobqueue.stats(redis, QUEUE) == {"pending": 0, "in_flight": 0, "dead": 1}


def test_a_job_without_a_timestamp_is_recovered(redis):
    import uuid

    from datadigest import jobqueue

    redis.lpush(f"{QUEUE}:processing", f"dataset:{uuid.uuid4()}")  # died right after taking it
    assert jobqueue.requeue_stale(redis, QUEUE, 10, 3, now=100.0) == ([], [])
    requeued, _ = jobqueue.requeue_stale(redis, QUEUE, 10, 3, now=200.0)
    assert len(requeued) == 1


def test_heartbeat_keeps_a_long_job_and_an_old_take_cannot_ack(redis):
    import uuid

    from datadigest import jobqueue

    jobqueue.enqueue(redis, QUEUE, uuid.uuid4())
    first = jobqueue.dequeue(redis, QUEUE, timeout=1, now=0.0)
    jobqueue.heartbeat(redis, QUEUE, first, now=95.0)
    assert jobqueue.requeue_stale(redis, QUEUE, 10, 3, now=100.0) == ([], [])
    jobqueue.requeue_stale(redis, QUEUE, 10, 3, now=200.0)
    second = jobqueue.dequeue(redis, QUEUE, timeout=1)
    jobqueue.ack(redis, QUEUE, first)
    assert jobqueue.stats(redis, QUEUE)["in_flight"] == 1
    jobqueue.ack(redis, QUEUE, second)
    assert jobqueue.stats(redis, QUEUE)["in_flight"] == 0


def test_waiting_jobs_get_longer_than_running_ones(factory):
    from datetime import timedelta

    from datadigest.cleanup import fail_stuck
    from datadigest.models import Dataset, Status, utcnow

    with factory() as db:
        for status in (Status.QUEUED, Status.PROCESSING):
            db.add(
                Dataset(
                    name="x",
                    filename="x.csv",
                    size_bytes=1,
                    status=status,
                    queued_at=utcnow() - timedelta(minutes=60),
                )
            )
        db.commit()
    assert fail_stuck(factory, minutes=15, queued_minutes=120) == 1


def test_interrupted_inline_jobs_can_be_run_again(client, factory):
    from datadigest.cleanup import fail_interrupted
    from datadigest.models import Status
    from tests.conftest import upload

    dataset_id = upload(client).json()["id"]
    with factory() as db:
        from datadigest.models import Dataset

        db.query(Dataset).one().status = Status.PROCESSING
        db.commit()
    assert fail_interrupted(factory) == 1
    assert client.post(f"/api/datasets/{dataset_id}/reprocess").status_code == 202
