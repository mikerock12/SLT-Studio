import json
import re
from pathlib import Path
from types import SimpleNamespace

from aihub.desktop import _placement
from aihub.settings import load_settings


def test_window_bounds_and_monitor_change(tmp_path):
    screen = SimpleNamespace(Left=0, Top=0, Right=1366, Bottom=728, Width=1366, Height=728)
    path = tmp_path / "window.json"
    for data in ("{", '{"x":-1500,"y":0,"width":900,"height":680}'):
        path.write_text(data)
        assert _placement(path, [screen], screen) == (0, 0, 1366, 728, False)
    path.write_text('{"x":440,"y":200,"width":1010,"height":630,"maximized":true}')
    assert _placement(path, [screen], screen) == (356, 98, 1010, 630, True)


def test_media_entries_never_sent_to_ollama():
    cfg = load_settings()
    media = json.loads((cfg.root_dir / "config/media.json").read_text(encoding="utf-8"))
    assert len(set(m["id"] for m in media)) == 18
    for m in media:
        assert cfg.get_model(m["id"]) is None
        assert re.fullmatch("[a-f0-9]{40}", m["revision_digest"])
        assert m["license"] and m["download_size_gb"] > 0
        assert (m["category"] == "Vídeo") == ("frames" in m["defaults"])
