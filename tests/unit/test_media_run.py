"""A geração vai até o fim: sem prazo, com retomada após queda e parada só a pedido da pessoa."""
import contextlib
import io
import os
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aihub import media

ROOT = Path(__file__).parents[2]


class Kernel:
    """Kernel do Colab simulado: guarda as variáveis entre chamadas e perde a conexão quando pedido."""

    def __init__(self, drops=(), alive=True):
        self.ns, self.calls, self.drops, self.alive = {}, [], set(drops), alive

    def exec_inline_python(self, name, code, timeout, on_line=None):
        self.calls.append(code.strip().splitlines()[-1][:40])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(compile(code, "<kernel>", "exec"), self.ns)
        if len(self.calls) in self.drops:
            raise subprocess.TimeoutExpired("colab", timeout)  # A VM trabalhou, e o PC não soube.
        for line in out.getvalue().splitlines():
            if on_line:
                on_line(line)
        return True, out.getvalue(), ""

    def list_sessions(self):
        return True, [SimpleNamespace(name="s")] if self.alive else [], ""


@pytest.fixture
def run(tmp_path, monkeypatch):
    (tmp_path / "colab").mkdir()
    (tmp_path / "colab/media_follow.py").write_text((ROOT / "colab/media_follow.py").read_text("utf-8"), "utf-8")
    monkeypatch.setattr(media, "RETRY_PAUSE", 0.01)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # Faz as vezes de /content.

    def go(kernel, worker, segment=0.5, progress=None, on_line=None):
        monkeypatch.setattr(media, "SEGMENT", segment)
        (tmp_path / "colab/media_engine.py").write_text(
            "import json, sys, time\njob = json.load(sys.stdin)\n"
            "def say(k, **v): print('STUDIO_' + k + ':' + json.dumps(v), flush=True)\n" + worker, "utf-8")
        sup = SimpleNamespace(settings=SimpleNamespace(root_dir=tmp_path), colab=kernel,
                              hold_for_generation=lambda name: {"ccu_rate": 1.0, "ccu_balance": 50.0})
        progress = {"cancelled": False} if progress is None else progress
        return media.run_to_end(sup, "s", {"id": "m"}, progress, on_line or (lambda s: None), prompt="mar")
    return go


STEPS = ("for i in range(1, 9):\n    say('PROGRESS', phase='generate', step=i, total=8)\n    time.sleep(0.25)\n"
         "say('MEDIA', sha256='ok', prompt=job['prompt'])\n")


def test_generation_outlives_many_segments_and_reports_every_step_once(run):
    kernel, lines = Kernel(), []
    assert run(kernel, STEPS, on_line=lines.append) == {"sha256": "ok", "prompt": "mar"}
    assert len([c for c in kernel.calls if c.startswith("_studio_follow")]) >= 2
    assert sum(c.startswith("_studio_run") for c in kernel.calls) == 1
    assert [s for s in lines if s.startswith("STUDIO_PROGRESS")] == list(dict.fromkeys(
        s for s in lines if s.startswith("STUDIO_PROGRESS")))


@pytest.mark.parametrize("drops", [{1}, {2, 3}, {1, 2, 3, 4, 5, 6}])
def test_connection_drop_resumes_the_same_work(run, drops):
    kernel = Kernel(drops)
    assert run(kernel, STEPS)["sha256"] == "ok"
    assert sum(c.startswith("_studio_run") for c in kernel.calls) == 1  # Nunca recomeça.


@pytest.mark.parametrize("nested", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name == "nt", reason="Grupo de processos é do Linux, o sistema da VM"))])
def test_only_the_person_stops_it_and_the_worker_really_dies(run, tmp_path, nested):
    proof, progress = tmp_path / "vivo", {"cancelled": False}
    worker = f"while True:\n    open({str(proof)!r}, 'a').write('x')\n    time.sleep(0.05)\n"
    if nested:  # Como no motor real: quem usa a GPU é um filho do processo aberto pelo kernel.
        worker = f"import subprocess\nsubprocess.run([sys.executable, '-c', {'import time' + chr(10) + worker!r}])\n"
    kernel = Kernel()
    original = kernel.exec_inline_python

    def cancel_later(name, code, timeout, on_line=None):
        if len(kernel.calls) == 2:
            progress["cancelled"] = True
        return original(name, code, timeout, on_line)
    kernel.exec_inline_python = cancel_later
    assert run(kernel, worker, segment=0.5, progress=progress) is None
    assert kernel.calls[-1].startswith("_studio_stop")
    if os.name != "nt":  # No Windows o registro fica preso por um instante.
        assert not list(tmp_path.glob(".studio-*"))
    time.sleep(0.3)
    size = proof.stat().st_size
    assert size
    time.sleep(0.4)
    assert proof.stat().st_size == size


def test_dead_worker_and_lost_machine_have_clear_errors(run):
    with pytest.raises(RuntimeError, match=media.ERRORS["worker"][:20]):
        run(Kernel(), "sys.exit(3)\n")
    with pytest.raises(RuntimeError, match="encerrada antes do fim"):
        run(Kernel(drops=range(1, 99), alive=False), "time.sleep(1)\n", segment=0.1)


def test_failing_deadline_or_cost_never_breaks_the_generation(run):
    kernel = Kernel()
    kernel.list_sessions = lambda: 1 / 0
    kernel.drops = {1}
    assert run(kernel, STEPS)["sha256"] == "ok"
