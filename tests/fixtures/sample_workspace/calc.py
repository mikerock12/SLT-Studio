"""Módulo simples da fixture descartável para validação de edição e testes por agentes."""


def calculate_ccu_burn(rate_per_hour: float, minutes: float) -> float:
    if rate_per_hour < 0 or minutes < 0:
        raise ValueError("Valores negativos não são permitidos.")
    return round(rate_per_hour * (minutes / 60.0), 4)


def clamp_context(requested: int, safe_limit: int = 8192) -> int:
    if requested <= 0:
        return 1024
    return min(requested, safe_limit)
