"""Aplicativo Desktop Nativo (Windows WebView2 / App-Mode) do Smells Like Tech AI Hub Studio."""

from __future__ import annotations

import asyncio
import ctypes
import os
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn

from aihub.api import create_dashboard_app, create_gateway_app
from aihub.settings import AppSettings, load_settings
from aihub.supervisor import HubSupervisor
from aihub.telemetry import is_port_in_use

MB_YESNOCANCEL = 0x00000003
MB_ICONWARNING = 0x00000030
IDYES = 6
IDNO = 7
IDCANCEL = 2


def _ask_stop_gpu_on_close(session_name: str, generating: bool = False) -> int:
    """Exibe caixa de diálogo nativa do Windows ao fechar a janela com GPU Colab ativa."""
    if os.name != "nt":
        return IDYES
    msg = (
        "Há uma geração em andamento. Fechar o Studio agora interrompe e perde essa geração.\n\n" if generating else ""
    ) + (
        f"A máquina remota '{session_name}' está ativa no Google Colab consumindo CCUs.\n\n"
        "• Clique em SIM para desconectar e liberar a GPU agora antes de sair (Recomendado).\n"
        "• Clique em NÃO para fechar apenas a interface e manter a VM ligada.\n"
        "• Clique em CANCELAR para voltar ao programa."
    )
    title = "Smells Like Tech AI Hub Studio — GPU Ativa no Colab"
    return int(ctypes.windll.user32.MessageBoxW(0, msg, title, MB_YESNOCANCEL | MB_ICONWARNING))


def is_studio_dashboard(port: int) -> bool:
    """True só se quem responde em 127.0.0.1:port é o painel do Studio (sem proxy do sistema)."""
    import urllib.request

    from aihub.api import STUDIO_APP_ID

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/hello", timeout=1.5) as res:
            return json.loads(res.read(4096)).get("app") == STUDIO_APP_ID
    except Exception:
        return False


def free_dashboard_port(start: int, skip: int = 0) -> int:
    import socket

    for port in range(start + 1, start + 21):
        if port == skip:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))  # sem SO_REUSEADDR: só passa se o uvicorn também puder
            except OSError:
                continue
        return port
    raise RuntimeError(f"Portas {start}-{start + 20} ocupadas. Feche outros apps locais e abra o Studio de novo.")


class LocalServersThread:
    """Executa Painel (127.0.0.1:8765) + Gateway (127.0.0.1:11435) em thread daemon do app desktop."""

    def __init__(self, settings: AppSettings, supervisor: HubSupervisor) -> None:
        self.settings = settings
        self.supervisor = supervisor
        self._servers: list[uvicorn.Server] = []
        self._thread: threading.Thread | None = None

    def start_if_needed(self) -> str:
        dash_port = self.settings.hub.dashboard_port
        gw_port = self.settings.hub.gateway_port
        url = f"http://127.0.0.1:{dash_port}"

        if is_port_in_use("127.0.0.1", dash_port):
            if is_studio_dashboard(dash_port):
                return url  # outra janela do Studio já serve o painel
            # Outro programa (ex.: outro app local) ocupa a porta: nunca abrir a página dele.
            busy, dash_port = dash_port, free_dashboard_port(dash_port, skip=gw_port)
            url = f"http://127.0.0.1:{dash_port}"
            self.supervisor.storage.log_event(
                "WARNING", "desktop", f"A porta {busy} está ocupada por outro programa; o painel usa {dash_port}.")

        dash_app = create_dashboard_app(
            settings=self.settings,
            supervisor=self.supervisor,
            enable_background_monitor=True,
        )
        dash_cfg = uvicorn.Config(
            dash_app, host="127.0.0.1", port=dash_port, log_level="error", log_config=None
        )
        self._servers.append(uvicorn.Server(dash_cfg))

        if not is_port_in_use("127.0.0.1", gw_port):
            gw_app = create_gateway_app(settings=self.settings, supervisor=self.supervisor)
            gw_cfg = uvicorn.Config(
                gw_app, host="127.0.0.1", port=gw_port, log_level="error", log_config=None
            )
            self._servers.append(uvicorn.Server(gw_cfg))

        def _runner() -> None:
            async def _main() -> None:
                await asyncio.gather(*(s.serve() for s in self._servers))

            asyncio.run(_main())

        self._thread = threading.Thread(target=_runner, name="aihub-loopback-servers", daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if is_studio_dashboard(dash_port):
                return url
            time.sleep(0.15)
        return url

    def shutdown(self) -> None:
        for srv in self._servers:
            srv.should_exit = True


def _launch_browser_app_fallback(url: str, settings: AppSettings) -> bool:
    """Fallback nativo frameless (--app=...) via Edge ou Chrome caso WebView2 não inicialize."""
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
    ]
    browser_exe = next((p for p in candidates if p.exists()), None)
    if not browser_exe:
        return False

    user_data_dir = settings.storage.cache_dir / "desktop-webview-profile"
    user_data_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(browser_exe),
            f"--app={url}",
            f"--user-data-dir={user_data_dir}",
            "--window-size=1440,900",
            "--no-first-run",
            "--no-default-browser-check",
        ]
    )
    proc.wait()
    return True


def _placement(path: Path, screens, primary):
    """Restaura o retângulo normal em pixels da tela, inclusive ao iniciar maximizado."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        x, y, width, height = (int(data[k]) for k in ("x", "y", "width", "height"))
        area = next(r for r in screens if r.Left <= x < r.Right and r.Top <= y < r.Bottom)
        maximized = data.get("maximized") is True
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        area = primary
        width, height = min(1440, area.Width), min(900, area.Height)
        x, y = area.Left + (area.Width-width)//2, area.Top + (area.Height-height)//2
        maximized = False
    width = min(area.Width, max(840, width))
    height = min(area.Height, max(580, height))
    return min(x, area.Right-width), min(y, area.Bottom-height), width, height, maximized


class WindowControls:
    """Ponte limitada à janela. O WebView não recebe acesso a arquivos nem a shell."""
    _edges = {"w":1, "e":2, "n":3, "nw":4, "ne":5, "s":6, "sw":7, "se":8}

    def __init__(self, path):
        self._path = path
        self._maximized = False

    def _prepare(self, window):
        from System.Windows.Forms import Screen, FormStartPosition, FormWindowState
        from System.Drawing import Rectangle
        self._window = window
        form = window.native
        x, y, w, h, maximized = _placement(self._path, [s.WorkingArea for s in Screen.AllScreens],
                                           Screen.PrimaryScreen.WorkingArea)
        form.StartPosition = FormStartPosition.Manual
        form.Bounds = Rectangle(x, y, w, h)
        self._maximized = maximized

        def track(sender, event):
            if form.WindowState != FormWindowState.Minimized:
                self._maximized = form.WindowState == FormWindowState.Maximized

        form.Resize += track
        if maximized:
            form.MaximizedBounds = Screen.FromControl(form).WorkingArea
            form.WindowState = FormWindowState.Maximized

    def _save(self):
        from System.Windows.Forms import FormWindowState
        form = self._window.native
        rect = form.Bounds if form.WindowState == FormWindowState.Normal else form.RestoreBounds
        state = dict(x=rect.X, y=rect.Y, width=rect.Width, height=rect.Height, maximized=self._maximized)
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            pass

    def control(self, action):
        win = self._window
        if action == "close":
            win.destroy()
        elif action == "min":
            win.minimize()
        elif action == "toggle":
            if self._maximized:
                win.restore()
            else:
                from System import Action
                from System.Windows.Forms import Screen

                def bounds():
                    win.native.MaximizedBounds = Screen.FromControl(win.native).WorkingArea

                win.native.Invoke(Action(bounds))
                win.maximize()

    def adjust(self, side, x, y, width, height):
        from webview.window import FixPoint
        if self._maximized:
            return
        if side == "move":
            self._window.move(int(x), int(y))
        elif side in self._edges:
            anchor = (FixPoint.EAST if "w" in side else FixPoint.WEST)
            anchor |= (FixPoint.SOUTH if "n" in side else FixPoint.NORTH)
            self._window.resize(max(840, min(16384, int(width))), max(580, min(16384, int(height))), anchor)


def run_desktop_app() -> int:
    settings = load_settings(init_local_configs=True)
    settings.ensure_directories()

    # Em pythonw.exe (sem console), sys.stdout/stderr são None; redireciona para log em D:
    log_path = settings.storage.logs_dir / "desktop.log"
    if sys.stdout is None or sys.stderr is None:
        log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_handle
        if sys.stderr is None:
            sys.stderr = log_handle

    if settings.hub.bind_host != "127.0.0.1":
        raise RuntimeError("Segurança: bind_host deve ser estritamente 127.0.0.1.")

    sup = HubSupervisor(settings)
    sup.storage.prune_old_records(settings.hub.log_retention_days)
    # Limpa eventuais leases fantasmas de tentativas anteriores ao abrir o programa
    try:
        if sup.colab.list_unresolved_leases():
            sup.reconcile_orphan_sessions(auto_stop_expired=True)
    except Exception:
        pass

    pid_file = settings.storage.state_dir / "desktop.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    servers = LocalServersThread(settings, sup)
    url = servers.start_if_needed()

    try:
        try:
            import webview  # type: ignore[import-untyped]

            controls = WindowControls(settings.storage.state_dir / "window.json")
            window = webview.create_window(
                frameless=True, easy_drag=False, js_api=controls,
                title="Smells Like Tech AI Hub Studio",
                url=url,
                width=1440,
                height=900,
                min_size=(840, 580),
                background_color="#0b0e14",
                text_select=True,
            )

            def on_closing() -> bool:
                controls._save()
                prog = sup.get_connection_progress()
                if prog.get("state") in ("connecting", "switching_model"):
                    choice_c = _ask_stop_gpu_on_close(prog.get("session_name") or "em conexão")
                    if choice_c == IDCANCEL:
                        return False
                    if choice_c == IDYES:
                        sup.cancel_connection_and_stop()
                    return True

                # Só alerta se houver uma sessão realmente ATIVA ('active'), nunca uma tentativa falha!
                active = [s for s in sup.storage.get_active_managed_sessions() if s.get("status") == "active"]
                if not active:
                    return True
                choice = _ask_stop_gpu_on_close(active[0]["session_name"], bool(sup.generating))
                if choice == IDCANCEL:
                    return False
                if choice == IDYES:
                    sup.stop_active_sessions(reason="desktop_window_close")
                return True

            wv_storage = settings.storage.cache_dir / "pywebview-storage"
            wv_storage.mkdir(parents=True, exist_ok=True)
            window.events.before_show += controls._prepare
            window.events.closing += on_closing
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.start(gui="edgechromium", private_mode=False, storage_path=str(wv_storage),
                          icon=str(settings.root_dir / "scripts" / "studio.ico"))
            return 0
        except Exception:
            # Fallback para modo aplicativo nativo Edge/Chrome (--app)
            if _launch_browser_app_fallback(url, settings):
                active = sup.storage.get_active_managed_sessions()
                if active and _ask_stop_gpu_on_close(active[0]["session_name"]) == IDYES:
                    sup.stop_active_sessions(reason="desktop_app_close")
                return 0
            raise
    finally:
        servers.shutdown()
        try:
            if pid_file.exists():
                pid_file.unlink()
        except Exception:
            pass


def main() -> int:
    # O instalador e o checkout podem coexistir. Cada entrada usa a própria raiz.
    root = Path(sys.prefix).parent
    if not (root / "config" / "models.yaml").is_file():
        root = Path(__file__).resolve().parents[2]
    os.environ["AIHUB_ROOT"] = str(root)
    settings = load_settings(root)
    settings.ensure_directories()
    os.environ.update(settings.build_d_drive_env())
    if os.name == "nt":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SmellsLikeTech.AIHub.Studio")
    return run_desktop_app()


if __name__ == "__main__":
    raise SystemExit(main())
