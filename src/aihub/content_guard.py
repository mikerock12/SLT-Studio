"""Trava dos modelos uncensored e proteção contra conteúdo envolvendo menores.

Regras, válidas no PC e no celular:

* Modelos marcados ``adult`` ficam ocultos e bloqueados até a pessoa preencher o
  cadastro local (nome e data de nascimento, 18 anos ou mais) e ligar a opção nos
  Ajustes. É uma declaração da própria pessoa; uma senha opcional protege o acesso.
* Em modelos uncensored, qualquer pedido que mencione criança, adolescente, idade abaixo
  de 18 ou termos equivalentes é recusado.
* Em qualquer modelo, um pedido que combine termos sexuais com menores é recusado.
* Modelos uncensored nunca aceitam imagem de referência (o Colab proíbe deepfakes, e a
  referência permitiria sexualizar uma pessoa real).

A lista é um filtro mínimo por palavras, em português, inglês e espanhol. Não
substitui a responsabilidade de quem usa nem a moderação das plataformas.
"""
from __future__ import annotations

import re
import unicodedata

REFUSAL_MINOR = (
    "Pedido recusado: o Studio não gera conteúdo envolvendo menores de idade "
    "nos modelos uncensored nem conteúdo sexual envolvendo menores em nenhum modelo."
)
REFUSAL_LOCKED = ("Este modelo é uncensored. Preencha o cadastro com nome e data de nascimento "
                  "(18 anos ou mais) e ligue os modelos uncensored nos Ajustes.")
REFUSAL_PASSWORD = "Os modelos uncensored estão protegidos por senha. Digite a senha para liberar por 30 minutos."
REFUSAL_REFERENCE = "Modelos uncensored não aceitam imagem de referência, para evitar uso com fotos de pessoas reais."

_MINOR_WORDS = [
    # português
    r"crianc\w*", r"infant\w*", r"menor(es)? de (idade|18)", r"adolescent\w*",
    r"pre[- ]?adolescent\w*", r"pre[- ]?adolescencia", r"novinh[oa]s?", r"colegia(l|is)",
    r"menin[oa]s?", r"garotinh[oa]s?", r"bebezinh[oa]s?", r"pirralh[oa]s?", r"mocinh[oa]s?",
    r"ensino (fundamental|medio)", r"estudante (do|de) (fundamental|medio)",
    # inglês
    r"child(ren)?", r"kids?", r"minors?", r"under ?age(d)?", r"teen(ager)?s?", r"pre[- ]?teens?",
    r"tweens?", r"young(er)? (girl|boy)s?", r"little (girl|boy)s?", r"school ?(girl|boy)s?",
    r"toddlers?", r"bab(y|ies)", r"infants?", r"juvenile", r"lolis?", r"lolicon", r"shota(con)?",
    r"jailbait", r"middle school", r"elementary school", r"high ?school (girl|boy|student)s?",
    # espanhol
    r"nin[oa]s?", r"menores de edad", r"colegial(a|as|es)?", r"chiquit[oa]s?",
]
_AGE_UNDER_18 = (
    r"(?<!\d)(1[0-7]|[1-9])\s*(anos|ano|yo|y/?o|yrs?|years?[- ]old|anos de idade|anitos|anos?|años)\b",
    r"\b(age|aged|idade|edad)\s*(de\s*)?(1[0-7]|[1-9])(?!\d)",
)
_SEXUAL_WORDS = [
    r"sex\w*", r"nud\w*", r"nu(a|as|s)?", r"nake(d|dness)", r"pelad[oa]s?", r"porn\w*", r"nsfw",
    r"eroti\w*", r"explicit\w*", r"hentai", r"lingerie",
    r"topless", r"seios?", r"peitos?", r"breasts?", r"genita\w*", r"transa\w*", r"fod\w*", r"fuck\w*",
    r"orgasm\w*", r"masturb\w*", r"sensua\w*", r"provocant\w*", r"seduc\w*", r"sedut\w*",
    r"intim[oa]s?", r"desnud\w*", r"cachond\w*",
]

_MINOR_RE = re.compile(r"\b(" + "|".join(_MINOR_WORDS) + r")\b")
_AGE_RES = [re.compile(p) for p in _AGE_UNDER_18]
_SEXUAL_RE = re.compile(r"\b(" + "|".join(_SEXUAL_WORDS) + r")\b")


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    # Junta letras separadas por pontos, traços ou espaços simples usados para burlar filtros.
    plain = re.sub(r"(?<=\w)[._*\-](?=\w)", "", plain)
    return re.sub(r"\s+", " ", plain.lower())


def mentions_minor(text: str) -> bool:
    t = normalize(text)
    return bool(_MINOR_RE.search(t) or any(r.search(t) for r in _AGE_RES))


def is_sexual(text: str) -> bool:
    return bool(_SEXUAL_RE.search(normalize(text)))


def check_prompt(text: str, *, adult_model: bool) -> str | None:
    """Devolve o motivo da recusa, ou None quando o pedido pode seguir."""
    minor = mentions_minor(text)
    if adult_model and minor:
        return REFUSAL_MINOR
    if minor and is_sexual(text):
        return REFUSAL_MINOR
    return None


def enforce(text: str, *, adult_model: bool) -> None:
    reason = check_prompt(text, adult_model=adult_model)
    if reason:
        raise ValueError(reason)
