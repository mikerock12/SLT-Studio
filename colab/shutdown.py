#!/usr/bin/env python3
"""Encerramento limpo do processo de inferência dentro da VM Colab.

IMPORTANTE: parar o motor NÃO encerra a cobrança de CCUs da VM!
O host deve obrigatoriamente executar `colab stop -s <nome>` em seguida.
"""

from __future__ import annotations

import json
import subprocess


def main() -> int:
    subprocess.run(["pkill", "-f", "[o]llama serve"], check=False, timeout=10)
    print(
        json.dumps(
            {
                "engine_stopped": True,
                "billing_warning": "Execute obrigatoriamente `colab stop -s <sessao>` no PC para liberar a VM.",
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
