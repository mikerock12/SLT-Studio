"""Entrada isolada do google-colab-cli para o consentimento do Drive no Windows."""

import base64
import os
import sys


def main():
    # O CLI 0.8.1 grava o URI em history e não oferece --history-dir.
    # Redirecione apenas os caminhos privados do CLI neste processo (-I).
    # Nem o navegador nem outros processos devem herdar um USERPROFILE falso.
    scratch = sys.argv.pop(1)
    expand = os.path.expanduser

    def cli_path(path):
        if isinstance(path, str) and (
            path in {"~/.config/colab-cli", "~/.colab-cli-oauth-config.json"}
            or path.startswith("~/.config/colab-cli/")
        ):
            return os.path.join(scratch, path[2:])
        return expand(path)

    os.path.expanduser = cli_path
    try:
        from colab_cli.cli import main as colab_main
        from colab_cli.commands import automation as auto

        # O Studio controla a abertura do link e deixa a pessoa escolher a conta.
        def show_url(uri):
            print("STUDIO_DRIVE_URL:" + base64.urlsafe_b64encode(str(uri).encode()).decode(), flush=True)
            return True

        original_report = auto._report_propagation_failure

        def report(history, session_name, status, body, data):
            code = status if isinstance(status, int) else 0
            print("STUDIO_DRIVE_FAIL:" + str(code), flush=True)
            return original_report(history, session_name, status, body, data)

        auto.show_drive_auth_url = show_url
        auto._report_propagation_failure = report

        colab_main()
    finally:
        os.path.expanduser = expand


if __name__ == "__main__":
    main()
