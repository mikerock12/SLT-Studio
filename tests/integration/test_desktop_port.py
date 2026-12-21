"""O app desktop nunca abre a página de outro programa que ocupe a porta do painel."""
import http.server
import threading

from aihub import desktop
from tests.integration.test_api_gateway_and_lifecycle import _make_isolated_supervisor


class Other(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"<title>SLT MediaOps</title>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_occupied_port_by_another_app_moves_dashboard(tmp_path):
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    busy = other.server_address[1]
    settings.hub.dashboard_port = busy
    settings.hub.gateway_port = busy + 1  # o painel precisa pular a porta do gateway
    servers = desktop.LocalServersThread(settings, sup)
    try:
        assert not desktop.is_studio_dashboard(busy)
        url = servers.start_if_needed()
        port = int(url.rsplit(":", 1)[1])
        assert port not in (busy, busy + 1) and desktop.is_studio_dashboard(port)
        # Uma segunda janela reaproveita o painel do Studio já aberto.
        settings.hub.dashboard_port = port
        assert desktop.LocalServersThread(settings, sup).start_if_needed() == url
    finally:
        servers.shutdown()
        other.shutdown()
