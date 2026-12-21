"""Ponte móvel: HTTPS real em loopback, pareamento por prova HMAC e token por aparelho."""
import hashlib
import ssl
import time

import httpx
import pytest

from aihub import mobile as m
from tests.integration.test_conversations import ROOT, studio  # noqa: F401
from tests.integration.test_media import PNG, Z_IMAGE, mock_engine, wait_for_media


@pytest.fixture
def bridge(studio, monkeypatch):  # noqa: F811
    client, sup = studio
    monkeypatch.setattr(m, "detect_lan_ip", lambda: "127.0.0.1")
    with socket_port() as port:
        pass
    client.app.state.mobile._write("config.json", {"enabled": False, "port": port})
    status = client.post("/api/mobile/enable").json()
    assert status["running"] and status["address"] == f"127.0.0.1:{port}"
    base = f"https://127.0.0.1:{port}"
    try:
        yield client, sup, client.app.state.mobile, base
    finally:
        client.post("/api/mobile/disable")


class socket_port:
    def __enter__(self):
        import socket
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        return self.s.getsockname()[1]

    def __exit__(self, *a):
        self.s.close()


def served_fingerprint(base):
    host, port = base[8:].split(":")
    pem = ssl.get_server_certificate((host, int(port)))
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def pair(base, code, fp, name="POCO X7 Pro"):
    return httpx.post(base + "/m/pair", json={"proof": m.pairing_proof(code, fp), "device_name": name},
                      verify=False, timeout=10)


def test_pairing_requires_code_and_same_certificate(bridge):
    client, sup, gw, base = bridge
    fp = served_fingerprint(base)
    assert fp == gw.fingerprint
    assert httpx.get(base + "/m/status", verify=False).status_code == 401
    assert httpx.get(base + "/m/hello", verify=False).json()["pairing_open"] is False
    assert pair(base, "ABCDE-FGHJK", fp).status_code == 403  # nenhum código ativo
    code = client.post("/api/mobile/pair-code").json()
    assert len(code["code"]) == 11 and code["address"].startswith("127.0.0.1:")
    # Certificado diferente do servido (intermediário) não pareia, mesmo com o código certo.
    assert pair(base, code["code"], "0" * 64).status_code == 403
    res = pair(base, code["code"].lower().replace("-", " "), fp)
    assert res.status_code == 200
    body = res.json()
    assert body["fingerprint"] == fp and len(body["token"]) >= 40
    # Uso único.
    assert pair(base, code["code"], fp).status_code == 403
    devices = client.get("/api/mobile/status").json()["devices"]
    assert [d["name"] for d in devices] == ["POCO X7 Pro"]
    stored = (gw.dir / "devices.json").read_text(encoding="utf-8")
    assert body["token"] not in stored
    auth = {"Authorization": "Bearer " + body["token"]}
    st = httpx.get(base + "/m/status", headers=auth, verify=False).json()
    assert st["session"]["model_id"] == "qwen3.5:9b" and "progress" in st
    assert st["session"]["gpu"] and st["session"]["gpu"] != "None"
    assert client.delete(f"/api/mobile/devices/{devices[0]['id']}").json()["ok"]
    assert httpx.get(base + "/m/status", headers=auth, verify=False).status_code == 401


def test_code_locks_after_failed_attempts(bridge):
    client, _, gw, base = bridge
    fp = gw.fingerprint
    code = client.post("/api/mobile/pair-code").json()["code"]
    for _ in range(m.PAIR_ATTEMPTS):
        assert pair(base, "ZZZZZ-ZZZZZ", fp).status_code == 403
    assert pair(base, code, fp).status_code == 403


def test_only_private_clients_and_no_dashboard_routes(bridge):
    client, _, gw, base = bridge
    for host in ("10.1.2.3", "172.16.5.5", "127.0.0.1", "::ffff:10.1.2.3", "fe80::1"):
        assert m.client_allowed(host), host
    for host in ("8.8.8.8", "200.160.2.3", None, "testclient", "::ffff:8.8.8.8"):
        assert not m.client_allowed(host), host
    code = client.post("/api/mobile/pair-code").json()["code"]
    token = pair(base, code, gw.fingerprint).json()["token"]
    auth = {"Authorization": "Bearer " + token}
    # O painel completo (com sessões privadas, arquivos e agentes) não existe na ponte.
    for path in ("/api/overview", "/api/studio/workspace/read-file", "/", "/docs"):
        assert httpx.get(base + path, headers=auth, verify=False).status_code == 404


def test_gpu_start_needs_plan_and_confirmation(bridge, monkeypatch):
    client, sup, gw, base = bridge
    code = client.post("/api/mobile/pair-code").json()["code"]
    auth = {"Authorization": "Bearer " + pair(base, code, gw.fingerprint).json()["token"]}
    started = []
    monkeypatch.setattr(sup, "start_session_async", lambda **kw: started.append(kw) or {"ok": True})
    post = lambda path, body: httpx.post(base + path, json=body, headers=auth, verify=False, timeout=20)  # noqa: E731
    assert post("/m/session/start", {"plan_id": "inventado", "confirmed": True}).status_code == 400
    plan = post("/m/session/plan", {"gpu": "T4", "model_id": Z_IMAGE}).json()
    assert "projected_ccu" in plan and plan["plan_id"]
    orig = gw.take_plan
    monkeypatch.setattr(gw, "take_plan", lambda pid: (lambda p: p and {**p, "viable": True})(orig(pid)))
    assert post("/m/session/start", {"plan_id": plan["plan_id"], "confirmed": False}).status_code == 400
    plan = post("/m/session/plan", {"gpu": "T4", "model_id": Z_IMAGE}).json()
    assert post("/m/session/start", {"plan_id": plan["plan_id"], "confirmed": True}).status_code == 202
    assert started == [{"gpu": "T4", "model_id": Z_IMAGE, "high_mem": False, "drive_cache": False}]
    # O plano vale uma vez.
    assert post("/m/session/start", {"plan_id": plan["plan_id"], "confirmed": True}).status_code == 400


def test_generate_image_with_reference_from_phone(bridge, monkeypatch):
    client, sup, gw, base = bridge
    jobs, data = mock_engine(sup, monkeypatch)
    assert client.post(ROOT + "remote/switch-model", json={"model_id": Z_IMAGE}).status_code == 200
    code = client.post("/api/mobile/pair-code").json()["code"]
    auth = {"Authorization": "Bearer " + pair(base, code, gw.fingerprint).json()["token"]}
    h = httpx.Client(base_url=base, headers=auth, verify=False, timeout=20)
    models = h.get("/m/models").json()["models"]
    assert next(x for x in models if x["id"] == Z_IMAGE)["reference"]
    tid = h.post("/m/threads", json={}).json()["id"]
    r = h.post("/m/chat", json={"thread_id": tid, "message": "um jardim", "reference": PNG,
                                "reference_mode": "reinterpret"})
    assert r.status_code == 202, r.text
    wait_for_media(client, tid)
    msgs = h.get(f"/m/threads/{tid}").json()["messages"]
    assert msgs[-1]["media"] == "png" and jobs[-1]["reference_mode"] == "reinterpret"
    assert h.get(f"/m/threads/{tid}/media/{msgs[-1]['id']}").content == data
    assert any(t["id"] == tid for t in h.get("/m/threads").json()["threads"])
    assert h.get("/m/threads/tmp_x_y").status_code == 404
    h.close()


def test_phone_lists_pc_chats_and_keeps_private_chats_per_device(bridge, monkeypatch):
    client, sup, gw, base = bridge
    jobs, data = mock_engine(sup, monkeypatch)
    assert client.post(ROOT + "remote/switch-model", json={"model_id": Z_IMAGE}).status_code == 200

    def phone(name):
        code = client.post("/api/mobile/pair-code").json()["code"]
        token = pair(base, code, gw.fingerprint, name).json()["token"]
        return httpx.Client(base_url=base, headers={"Authorization": "Bearer " + token}, verify=False, timeout=20)

    a, b = phone("POCO"), phone("Tablet")
    assert a.get("/m/hello").json()["api"] == 2
    pc_list = lambda: [t["id"] for t in client.get("/api/studio/threads").json()["threads"]]  # noqa: E731
    # Chat criado no PC aparece no celular; chat criado no celular aparece no PC.
    pc_tid = client.post("/api/studio/threads", json={"workspace": "", "title": "Do PC"}).json()["id"]
    listed = {t["id"]: t for t in a.get("/m/threads").json()["threads"]}
    assert listed[pc_tid]["title"] == "Do PC" and listed[pc_tid]["private"] is False
    phone_tid = a.post("/m/threads", json={"title": "Do celular"}).json()["id"]
    assert phone_tid in pc_list() and phone_tid in [t["id"] for t in b.get("/m/threads").json()["threads"]]

    # Privado: só existe para o aparelho que criou, nunca no PC nem em outro celular.
    priv = a.post("/m/threads", json={"title": "Segredo", "private": True}).json()
    tid = priv["id"]
    assert priv["private"] and tid.startswith("tmp_m")
    assert next(t for t in a.get("/m/threads").json()["threads"] if t["id"] == tid)["private"]
    assert tid not in pc_list() and tid not in [t["id"] for t in b.get("/m/threads").json()["threads"]]
    assert b.get(f"/m/threads/{tid}").status_code == 404
    assert client.get(f"/api/studio/threads/{tid}").status_code == 404
    assert b.delete(f"/m/threads/{tid}").status_code == 404
    r = a.post("/m/chat", json={"thread_id": tid, "message": "um gato"})
    assert r.status_code == 202, r.text
    assert b.post("/m/chat", json={"thread_id": tid, "message": "x"}).status_code == 404
    for _ in range(200):
        if not a.get(f"/m/chat/progress?thread_id={tid}").json().get("active"):
            break
        time.sleep(0.05)
    msgs = a.get(f"/m/threads/{tid}").json()
    assert msgs["thread"]["private"] and msgs["messages"][-1]["media"] == "png"
    assert a.get(f"/m/threads/{tid}/media/{msgs['messages'][-1]['id']}").content == data
    assert b.get(f"/m/threads/{tid}/media/{msgs['messages'][-1]['id']}").status_code == 404

    # Salvar transforma em chat normal, sincronizado com o PC.
    saved = a.post(f"/m/threads/{tid}/save").json()["id"]
    assert saved.startswith("thr_") and saved in pc_list()
    assert client.get(f"/api/studio/threads/{saved}").json()["messages"][-1]["role"] == "assistant"
    assert a.get(f"/m/threads/{tid}").status_code == 404
    # Pelo celular não se apaga chat salvo; privados podem ser descartados.
    assert a.delete(f"/m/threads/{saved}").status_code == 403 and saved in pc_list()
    other = a.post("/m/threads", json={"private": True}).json()["id"]
    assert a.delete(f"/m/threads/{other}").json()["ok"]
    assert a.get(f"/m/threads/{other}").status_code == 404
    # Fechar o app descarta; desparear e desligar a ponte também.
    p1 = a.post("/m/threads", json={"private": True}).json()["id"]
    assert a.post("/m/private/close").json()["ok"] and a.get(f"/m/threads/{p1}").status_code == 404
    p2 = b.post("/m/threads", json={"private": True}).json()["id"]
    assert b.post("/m/unpair").json()["ok"]
    assert b.get("/m/threads").status_code == 401
    assert gw.studio._memory.execute("SELECT COUNT(*) FROM studio_threads WHERE id=?", (p2,)).fetchone()[0] == 0
    p3 = a.post("/m/threads", json={"private": True}).json()["id"]
    client.post("/api/mobile/disable")
    assert gw.studio._memory.execute("SELECT COUNT(*) FROM studio_threads WHERE id=?", (p3,)).fetchone()[0] == 0
    a.close(); b.close()
