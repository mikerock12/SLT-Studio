"""Persistência e ciclo de vida por conversa do Studio."""
import asyncio
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from aihub.agents.registry import validate_workspace_path
from aihub import benchmarks, content_guard, media as multimedia, preferences, progress as stages
from aihub.settings import sanitize_text
from aihub.storage import SCHEMA_MIGRATIONS, to_utc_iso


class TurnProgress(dict):
    """Persiste as etapas do pedido salvo. O texto parcial fica apenas no PC."""

    def update(self, **changes):
        if self.get("cancelled") and "cancelled" not in changes:
            changes.pop("detail", None)  # Mantém o aviso de parada até o Colab terminar.
        super().update(**changes)
        if self.storage is None:
            return
        with self.storage.connect() as db:
            db.execute("""UPDATE studio_queue SET step=?, total=?, percent=?, detail=?, partial=?, attempts=?
                          WHERE message_id=?""",
                       (self["step"], self["max_steps"], self["percent"], self["detail"],
                        self["partial_note"], self["attempts"], self["request_id"]))


class Conversations:
    def __init__(self, settings, supervisor):
        self.settings = settings
        self.supervisor = supervisor
        self._lock = threading.RLock()
        self._turns = {}
        with self.supervisor.storage.connect() as db:
            for row in db.execute("SELECT * FROM studio_queue ORDER BY message_id"):
                self._restore(row)
        self._memory = sqlite3.connect(":memory:", check_same_thread=False)
        self._memory.row_factory = sqlite3.Row
        self._memory.execute("PRAGMA foreign_keys=ON")
        self._memory.execute("PRAGMA temp_store=MEMORY")
        for version, sql in SCHEMA_MIGRATIONS:
            if version in (2, 3, 4):
                self._memory.executescript(sql)
        self._memory.executescript("""
            CREATE TRIGGER drop_orphan BEFORE INSERT ON studio_pending_actions
            WHEN NOT EXISTS (SELECT 1 FROM studio_threads WHERE id=NEW.thread_id)
            BEGIN SELECT RAISE(ABORT, 'Chat encerrado'); END;
        """)

    def _restore(self, row):
        tid = row["thread_id"]
        self._turns[tid] = dict(active=False, thread_id=tid, resumable=True, request_id=str(row["message_id"]),
                                model=row["model"], attempts=row["attempts"], media=bool(row["media"]),
                                step=row["step"], max_steps=row["total"], percent=row["percent"],
                                detail=row["detail"] or "Pedido interrompido", partial_note=row["partial"],
                                cancelled=False, last_error="")

    @contextmanager
    def _db(self, tid):
        if tid.startswith("tmp_"):
            with self._lock, self._memory as db:
                yield db
        else:
            with self.supervisor.storage.connect() as db:
                yield db

    def get_chat_progress(self, thread_id=""):
        with self._lock:
            if not thread_id:
                thread_id = next((k for k in reversed(self._turns) if k.startswith("thr_")), "")
            return stages.public(self._turns.get(thread_id, {"active": False, "thread_id": thread_id}))

    def cancel_active_chat(self, thread_id):
        with self._lock:
            turn = self._turns.get(thread_id)
            if not turn or not turn["active"]:
                return {"ok": True, "cancelling": False}
            # O worker de mídia não aceita interrupção: a VM termina a geração em curso antes de liberar.
            turn.update(cancelled=True, percent=None, eta_seconds=None,
                        detail="Parando: o Colab ainda termina a geração atual, que será descartada…"
                        if turn.get("media") else "Parando após a etapa atual…")
            return {"ok": True, "cancelling": True}

    def _idle(self, tid):
        if self._turns.get(tid, {}).get("active"):
            raise ValueError("Aguarde ou pare a tarefa deste chat primeiro.")

    def _begin(self, thread_id, user_message, workspace_path, allow_protected=False, generation=None, media_request=None,
               from_drive=False, saved=None, image=None):
        safe_ws = None
        reference = None
        sess, snap = self.supervisor.preflight_inference_guard()
        if saved and (snap.allowed_model != saved["model"] or snap.backend != saved["backend"]):
            raise ValueError(f"Reconecte o motor original e ative {saved['model']} para continuar.")
        if from_drive and snap.backend == "api":
            raise ValueError("Mensagens sincronizadas não podem usar provedores por chave de API.")
        # Trava uncensored e proteção contra conteúdo com menores, no PC e no celular.
        self.supervisor.require_model_allowed(snap.allowed_model)
        content_guard.enforce(user_message, adult_model=self.supervisor.is_adult_model(snap.allowed_model))
        item = self.supervisor.media.get(snap.allowed_model)
        if item or media_request:
            if not item or not media_request or media_request["model_id"] != item["id"]:
                raise ValueError("Baixe e ative o modelo selecionado antes de gerar.")
            if not user_message.strip() or len(user_message) > 4000:
                raise ValueError("Descreva a mídia em até 4.000 caracteres.")
            generation = multimedia.parameters(item, media_request["params"])
            reference = media_request.get("reference")
            if reference is not None:
                mode = media_request.get("reference_mode", "preserve")
                strength = multimedia.validate_reference(item, reference, mode, generation)
                generation["reference_mode"] = mode
                if strength is not None:
                    generation["strength"] = strength
        else:
            if image is not None:
                spec = self.settings.get_model(snap.allowed_model)
                if snap.backend == "api" or not spec or not spec.vision:
                    raise ValueError(f"{snap.allowed_model} lê só texto. Para enviar imagens, ative um modelo com o ícone de olho.")
                multimedia.image_type(image)
                reference = image
            if not workspace_path:
                raise ValueError("Escolha uma pasta para o chat de código.")
            safe_ws = validate_workspace_path(Path(workspace_path), settings=self.settings, allow_protected=allow_protected)
        with self._lock:
            self._idle(thread_id)
            with self._db(thread_id) as db:
                row = db.execute("SELECT workspace_path FROM studio_threads WHERE id=?", (thread_id,)).fetchone()
                if not row or (safe_ws is not None and (not row[0] or Path(row[0]).resolve() != safe_ws)):
                    raise ValueError("Projeto diferente do chat. Selecione a pasta no menu da conversa.")
                now = to_utc_iso()
                if saved:
                    mid = saved["message_id"]
                    if not db.execute("UPDATE studio_queue SET attempts=attempts+1 WHERE message_id=? AND attempts=?",
                                      (mid, saved["attempts"])).rowcount:
                        raise ValueError("O pedido já foi retomado ou concluído.")
                else:
                    # O histórico registra que havia uma imagem. Os pixels ficam só na fila, até o pedido terminar.
                    mid = db.execute("""INSERT INTO studio_messages(thread_id,role,content,metrics_json,created_at_utc)
                                        VALUES (?, 'user', ?, ?, ?)""",
                                     (thread_id, user_message, json.dumps({"attachment": "image"} if reference else {}), now)).lastrowid
                    if not thread_id.startswith("tmp_"):
                        db.execute("""INSERT INTO studio_queue
                            (message_id,thread_id,model,backend,workspace,params,reference,media,attempts)
                            VALUES (?,?,?,?,?,?,?,?,1)""",
                            (mid, thread_id, snap.allowed_model, snap.backend, row[0],
                             json.dumps(generation or {}), reference, int(bool(item))))
                title = re.sub(r"\s+", " ", user_message.split("\n\nArquivo anexado · ")[0]).strip()[:56] or "Conversa"
                db.execute("""UPDATE studio_threads SET updated_at_utc=?, title=CASE WHEN
                    (SELECT count(*) FROM studio_messages WHERE thread_id=?)=1 THEN ? ELSE title END WHERE id=?""",
                           (now, thread_id, title, thread_id))
            progress = TurnProgress(active=True, thread_id=thread_id, started_at=time.monotonic(), step=0, max_steps=18,
                                    request_id=str(mid), media=bool(item), model=snap.allowed_model, percent=None,
                                    attempts=saved["attempts"]+1 if saved else 1, resumable=False,
                                    detail="Preparando o pedido…", stages=[], tools_done=[], partial_note=saved["partial"] if saved else "",
                                    last_error="", cancelled=False)
            progress.storage = None if thread_id.startswith("tmp_") else self.supervisor.storage
            self._turns[thread_id] = progress
        return dict(thread_id=thread_id, safe_ws=safe_ws, sess=sess, snap=snap, progress=progress, generation=generation, reference=reference)

    async def resume_chat(self, thread_id, request_id, *, from_drive=False):
        if not thread_id.startswith("thr_") or not request_id.isdecimal() or len(request_id) > 19:
            raise ValueError("Pedido inválido.")
        with self._lock, self._db(thread_id) as db:
            self._idle(thread_id)
            saved = db.execute("""SELECT q.*, m.content FROM studio_queue q
                JOIN studio_messages m ON m.id=q.message_id
                WHERE q.thread_id=? AND q.message_id=?""", (thread_id, request_id)).fetchone()
            if not saved:
                raise ValueError("O pedido já foi concluído ou excluído.")
        params = json.loads(saved["params"])
        media = None
        if saved["media"]:
            mode = params.pop("reference_mode", "preserve")
            params.pop("strength", None)
            media = dict(model_id=saved["model"], params=params, reference=saved["reference"], reference_mode=mode)
        return await self.start_chat_turn_async(thread_id=thread_id, user_message=saved["content"],
            workspace_path=saved["workspace"], generation=params, media_request=media, saved=saved, from_drive=from_drive,
            image=None if saved["media"] else saved["reference"])

    async def send_message(self, thread_id, message, *, image=None, image_mode="preserve", allow_protected=False,
                           from_drive=False):
        """Pedido vindo do celular: usa o modelo ativo, os ajustes salvos no PC e a pasta do próprio chat."""
        _, snap = self.supervisor.preflight_inference_guard()
        item = self.supervisor.media.get(snap.allowed_model)
        saved = preferences.generation_values(self.settings, snap.allowed_model, media=bool(item))
        media = None
        if item:
            media = {"model_id": item["id"], "params": saved}
            if image:
                media.update(reference=image, reference_mode=image_mode)
        return await self.start_chat_turn_async(
            thread_id=thread_id, user_message=message, generation={} if item else saved, media_request=media,
            workspace_path=self.get_thread_detail(thread_id)["thread"].get("workspace_path") or "",
            allow_protected=allow_protected, from_drive=from_drive, image=None if item else image)

    def rename_thread(self, thread_id, title):
        title = re.sub(r"\s+", " ", title or "").strip()[:100]
        if not title:
            raise ValueError("Escreva um nome para a conversa.")
        with self._lock, self._db(thread_id) as db:
            if not db.execute("UPDATE studio_threads SET title=?,updated_at_utc=? WHERE id=?",
                              (title, to_utc_iso(), thread_id)).rowcount:
                raise ValueError("Conversa indisponível.")
        return {"id": thread_id, "title": title}

    @staticmethod
    def _complete(db, progress):
        if progress.storage is not None:
            db.execute("DELETE FROM studio_queue WHERE message_id=?", (progress["request_id"],))

    async def _run_turn(self, **turn):
        progress = turn["progress"]
        try:
            await self._generate(**turn)
        except Exception as exc:
            progress["last_error"] = sanitize_text(str(exc))
            raise
        finally:
            with self._lock:
                progress["active"] = False
                if progress.storage is not None:
                    with progress.storage.connect() as db:
                        row = db.execute("SELECT * FROM studio_queue WHERE thread_id=? ORDER BY message_id DESC LIMIT 1",
                                         (turn["thread_id"],)).fetchone()
                    if row:
                        self._restore(row)
                        self._turns[turn["thread_id"]]["last_error"] = progress["last_error"]
                    else:
                        progress["percent"] = 100

    async def send_chat_turn(self, **kwargs):
        await self._run_turn(**self._begin(**kwargs))
        return self.get_thread_detail(kwargs["thread_id"])

    async def start_chat_turn_async(self, **kwargs):
        turn = self._begin(**kwargs)

        def worker():
            try:
                asyncio.run(self._run_turn(**turn))
            except Exception:
                # _run_turn já registrou o erro no progresso da conversa.
                pass

        try:
            threading.Thread(target=worker, name="studio-turn", daemon=True).start()
        except Exception:
            turn["progress"]["active"] = False
            raise
        tid = turn["thread_id"]
        return {"ok": True, "started": True, "thread_id": tid, "progress": self.get_chat_progress(tid)}

    def list_threads(self, owner=""):
        with self._lock, self._db("public") as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM studio_threads")]
            if owner:
                rows.extend(dict(r) for r in self._memory.execute(
                    "SELECT * FROM studio_threads WHERE id GLOB ?", (f"tmp_{owner}_*",)))
            for row in rows:
                p = stages.public(self._turns.get(row["id"], {}))
                row["active"] = p.get("active", False)
                if row["active"] or p.get("resumable"):
                    row["job"] = {key: p.get(key) for key in ("request_id", "percent", "step", "max_steps",
                                  "attempts", "detail", "resumable", "model", "media", "phase_label",
                                  "eta_seconds", "eta_scope", "elapsed_seconds")}
            return sorted(rows, key=lambda r: r["updated_at_utc"], reverse=True)

    def create_thread(self, workspace_path, title="Nova Conversa", *, parent_id=None, owner=""):
        tid = (f"tmp_{owner}_" if owner else "thr_") + uuid.uuid4().hex[:16]
        now = to_utc_iso()
        with self._lock, self._db(tid) as db:
            if parent_id:
                parent = db.execute("SELECT * FROM studio_threads WHERE id=?", (parent_id,)).fetchone()
                if not parent:
                    raise ValueError("Conversa de origem indisponível.")
                workspace_path, title = parent["workspace_path"], "↳ " + parent["title"]
            db.execute("INSERT INTO studio_threads(id,title,workspace_path,created_at_utc,updated_at_utc,parent_id) VALUES (?,?,?,?,?,?)",
                       (tid, title[:100], workspace_path, now, now, parent_id))
            if parent_id:
                # Snapshot independente. Nunca duplica aprovações nem comandos.
                db.execute("""INSERT INTO studio_messages(thread_id,role,content,model_id,created_at_utc,metrics_json,artifact)
                    SELECT ?,role,content,model_id,created_at_utc,metrics_json,artifact FROM studio_messages
                    WHERE thread_id=? ORDER BY id""", (tid, parent_id))
        return {"id": tid, "title": title[:100], "workspace_path": workspace_path, "parent_id": parent_id}

    def change_workspace(self, thread_id, workspace, allow_protected):
        ws = validate_workspace_path(Path(workspace), settings=self.settings, allow_protected=allow_protected)
        with self._lock, self._db(thread_id) as db:
            self._idle(thread_id)
            if db.execute("SELECT 1 FROM studio_pending_actions WHERE thread_id=? AND status='pending'",
                          (thread_id,)).fetchone():
                raise ValueError("Resolva as propostas pendentes antes de mudar de projeto.")
            if not db.execute("UPDATE studio_threads SET workspace_path=?,updated_at_utc=? WHERE id=?",
                              (str(ws), to_utc_iso(), thread_id)).rowcount:
                raise ValueError("Conversa indisponível.")
        return {"workspace": str(ws)}

    def save_private(self, thread_id):
        if not thread_id.startswith("tmp_"):
            raise ValueError("Conversa já salva.")
        new_id = "thr_" + uuid.uuid4().hex[:16]
        with self._lock:
            self._idle(thread_id)
            with self._db(new_id) as dst:
                for table, field in (("studio_threads", "id"), ("studio_messages", "thread_id"),
                                     ("studio_pending_actions", "thread_id")):
                    rows = self._memory.execute(f"SELECT * FROM {table} WHERE {field}=? ORDER BY rowid", (thread_id,))
                    for row in rows:
                        data = dict(row)
                        data[field] = new_id
                        if table == "studio_threads":
                            data["parent_id"] = None
                        elif table == "studio_messages":
                            del data["id"]
                        dst.execute(f"INSERT INTO {table} ({','.join(data)}) VALUES ({','.join('?' for _ in data)})",
                                    tuple(data.values()))
                if not dst.total_changes:
                    raise ValueError("Chat privado expirado.")
            self.delete_thread(thread_id)
        return {"id": new_id}

    def delete_thread(self, thread_id, *, closing=False):
        with self._lock, self._db(thread_id) as db:
            if closing:
                self.cancel_active_chat(thread_id)
            else:
                self._idle(thread_id)
            db.execute("DELETE FROM studio_pending_actions WHERE thread_id=?", (thread_id,))
            db.execute("UPDATE studio_threads SET parent_id=NULL WHERE parent_id=?", (thread_id,))
            db.execute("DELETE FROM studio_threads WHERE id=?", (thread_id,))
            self._turns.pop(thread_id, None)

    def discard_private(self, owner):
        with self._lock:
            ids = self._memory.execute("SELECT id FROM studio_threads WHERE id GLOB ?", (f"tmp_{owner}_*",)).fetchall()
            for row in ids:
                self.delete_thread(row[0], closing=True)

    def artifact(self, thread_id, message_id):
        with self._db(thread_id) as db:
            row = db.execute("SELECT artifact, metrics_json FROM studio_messages WHERE thread_id=? AND id=? AND artifact IS NOT NULL",
                             (thread_id, message_id)).fetchone()
            if not row:
                raise KeyError("Arquivo indisponível.")
            return row[0], json.loads(row[1])["media"]

    def rate_media(self, thread_id, message_id, score):
        """Nota de 1 a 10 para a mídia gerada. Só o registro de tempo recebe a nota."""
        with self._db(thread_id) as db:
            row = db.execute("SELECT metrics_json FROM studio_messages WHERE thread_id=? AND id=?",
                             (thread_id, message_id)).fetchone()
        benchmark = json.loads(row[0] or "{}").get("benchmark") if row else None
        if not benchmark:
            raise KeyError("Este resultado não tem registro de tempo.")
        benchmarks.rate(self.supervisor.storage, benchmark, score)
        return benchmarks.lookup(self.supervisor.storage, benchmark)

    def get_thread_detail(self, thread_id):
        with self._lock, self._db(thread_id) as db:
            progress = self.get_chat_progress(thread_id)
            thr = db.execute("SELECT * FROM studio_threads WHERE id=?", (thread_id,)).fetchone()
            if not thr:
                raise KeyError("Conversa não encontrada.")
            msgs = db.execute("SELECT id,thread_id,role,content,reasoning,model_id,tool_events_json,pending_actions_json,metrics_json,created_at_utc FROM studio_messages WHERE thread_id=? ORDER BY id", (thread_id,)).fetchall()
            acts = {r["action_id"]: dict(r) for r in db.execute(
                "SELECT * FROM studio_pending_actions WHERE thread_id=?", (thread_id,))}
        messages = []
        for row in msgs:
            msg = dict(row)
            msg["tool_events"] = json.loads(msg.pop("tool_events_json") or "[]")
            msg["actions"] = [acts[k] for k in json.loads(msg.pop("pending_actions_json") or "[]") if k in acts]
            msg["metrics"] = json.loads(msg.pop("metrics_json") or "{}")
            if msg["metrics"].get("benchmark"):
                # A conversa guarda só o número do registro. Tempo e nota vêm do benchmark local.
                msg["metrics"]["benchmark"] = benchmarks.lookup(self.supervisor.storage, msg["metrics"]["benchmark"])
            messages.append(msg)
        return {"thread": dict(thr), "messages": messages, "progress": progress}
