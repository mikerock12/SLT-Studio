import json
from datetime import date

import pytest

from aihub import benchmarks
from aihub.media import final_size
from aihub.storage import HubStorage

VIDEO = {"width": 832, "height": 480, "frames": 81, "fps": 16, "steps": 4, "cfg": 1, "seed": 42}


@pytest.fixture
def storage(tmp_path):
    return HubStorage(tmp_path / "db" / "hub.db", tmp_path / "logs")


def test_log_has_only_the_agreed_fields(storage):
    one = benchmarks.record(storage, "a/video", "L4", 54229, VIDEO, {"queue": 90, "load": 60, "generate": 146})
    benchmarks.rate(storage, one, 8)
    rows = json.loads((storage.logs_dir / benchmarks.FILE_NAME).read_text(encoding="utf-8"))
    assert [set(r) for r in rows] == [{"data", "gpu", "ram_gib", "modelo", "resolucao", "duracao_video_s", "tempo_geracao_s", "nota"}]
    row = rows[0]
    assert row.pop("data") == date.today().isoformat()
    # A espera na fila não é tempo do modelo.
    assert row == {"gpu": "L4", "ram_gib": 53.0, "modelo": "a/video", "resolucao": "832x480",
                   "duracao_video_s": 5.1, "tempo_geracao_s": 206.0, "nota": 8}
    with storage.connect() as db:
        columns = {r["name"] for r in db.execute("PRAGMA table_info(media_benchmarks)")}
    assert columns == {"id", "day", "gpu", "ram_gib", "model_id", "width", "height", "clip_seconds", "seconds", "score"}


def test_average_separates_size_and_length(storage):
    for seconds, score in ((200, 8), (220, 9), (240, None)):
        n = benchmarks.record(storage, "a/video", "L4", None, VIDEO, {"generate": seconds})
        if score:
            benchmarks.rate(storage, n, score)
    benchmarks.record(storage, "a/video", "L4", None, {**VIDEO, "frames": 33}, {"generate": 90})
    benchmarks.record(storage, "b/image", "Tesla T4", None, {"width": 1024, "height": 1024}, {"generate": 12})
    data = benchmarks.summary(storage)
    long, short = data["a/video"]
    assert (long["runs"], long["seconds"], long["score"], long["ratings"], long["clip_seconds"]) == (3, 220, 8.5, 2, 5.1)
    assert (short["runs"], short["score"], short["ratings"]) == (1, None, 0)
    assert data["b/image"][0]["clip_seconds"] is None and data["b/image"][0]["gpu"] == "T4"


@pytest.mark.parametrize("score", [0, 11, 7.5, True, "8", None])
def test_invalid_scores_are_refused(storage, score):
    n = benchmarks.record(storage, "a/video", "L4", None, VIDEO, {"generate": 1})
    with pytest.raises(ValueError):
        benchmarks.rate(storage, n, score)
    assert benchmarks.lookup(storage, n)["score"] is None


def test_unknown_record_and_purge(storage):
    with pytest.raises(KeyError):
        benchmarks.rate(storage, 99, 5)
    benchmarks.record(storage, "a/video", "L4", None, VIDEO, {"generate": 1})
    storage.purge_local_history()
    assert benchmarks.summary(storage) == {} and not (storage.logs_dir / benchmarks.FILE_NAME).exists()


def test_reduced_size_comes_from_the_machine():
    assert final_size([640, 384, 17]) == {"width": 640, "height": 384, "frames": 17}
    assert final_size([1024, 1024, None]) == {"width": 1024, "height": 1024}
    assert final_size(None) == final_size(["1", 2, 3]) == final_size([0, 5, 1]) == {}
