"""Brazilian Portuguese (pt-BR) instant commands: exact phrases matched before
any model call, with browser-only shortcut gating and safety-gate parity. No
TCP, no model, no key, no real input."""

import asyncio

import pytest

from brain_host import as_brain_host

from freefall import instant
from freefall.commands import parse_line
from freefall.safety.gate import SafetyGate


@pytest.mark.parametrize(
    "text, kind, extra",
    [
        ("rolar para baixo", "scroll", dict(dy=360)),
        ("Rola para cima", "scroll", dict(dy=-360)),
        ("rolar pra baixo 5", "scroll", dict(dy=600)),
        ("rolar para baixo um pouco", "scroll", dict(dy=120)),
        ("rolar para cima muito", "scroll", dict(dy=-960)),
        ("por favor, rolar para baixo.", "scroll", dict(dy=360)),
        ("rolar para baixo, por favor", "scroll", dict(dy=360)),
        ("rolar uma página inteira para baixo", "scroll", dict(pages=1.0, dy=0)),
        ("rolar 2 páginas para baixo", "scroll", dict(pages=2.0)),
        ("rolar meia página para cima", "scroll", dict(pages=-0.5)),
        ("página para baixo", "scroll", dict(pages=1.0)),
        ("rolar para baixo meia página", "scroll", dict(pages=0.5)),
        ("outra página", "scroll", dict(pages=1.0)),
        ("próxima aba", "press", dict(keys=("control", "tab"))),
        ("proxima aba", "press", dict(keys=("control", "tab"))),
        ("ir para a aba anterior", "press", dict(keys=("control", "shift", "tab"))),
        ("aumentar o zoom", "press", dict(keys=("cmd", "="))),
        ("diminuir o zoom", "press", dict(keys=("cmd", "-"))),
        ("tirar o zoom", "press", dict(keys=("cmd", "-"))),
        ("clicar", "click", dict(count=1, button="left")),
        ("clique", "click", dict(count=1, button="left")),
        ("clique duplo", "click", dict(count=2)),
        ("duplo clique", "click", dict(count=2)),
        ("clique direito", "click", dict(button="right")),
        ("clicar com o botão direito", "click", dict(button="right")),
        ("digitar olá", "type", dict(text="olá")),
        ('digitar "olá, tudo bem?"', "type", dict(text="olá, tudo bem?")),
        ("digite mundo", "type", dict(text="mundo")),
        ("abrir Chrome", "open", dict(text="Chrome")),
        ("pode abrir o Safari", "open", dict(text="Safari")),
        ("abrir example.com", "open", dict(text="https://example.com")),
    ],
)
def test_pt_br_grammar_matches(text, kind, extra):
    m = instant.match(text, platform="macos")
    assert m is not None and m.kind == kind, text
    for k, v in extra.items():
        assert getattr(m, k) == v, (text, k)


MAC_SHORTCUTS = {
    "find": ("cmd", "f"),
    "back": ("cmd", "["),
    "forward": ("cmd", "]"),
    "reload": ("cmd", "r"),
    "new_tab": ("cmd", "t"),
    "undo": ("cmd", "z"),
}
OTHER_SHORTCUTS = {
    "find": ("control", "f"),
    "back": ("alt", "left"),
    "forward": ("alt", "right"),
    "reload": ("control", "r"),
    "new_tab": ("control", "t"),
    "undo": ("control", "z"),
}


@pytest.mark.parametrize(
    "text, name",
    [
        ("buscar na página", "find"),
        ("procurar nesta pagina", "find"),
        ("abrir a barra de pesquisa", "find"),
        ("abrir barra de busca", "find"),
        ("voltar", "back"),
        ("voltar uma página", "back"),
        ("voltar atrás", "back"),
        ("ir para trás", "back"),
        ("avançar", "forward"),
        ("ir para frente", "forward"),
        ("recarregar a página", "reload"),
        ("atualizar a página", "reload"),
        ("atualizar", "reload"),
        ("nova aba", "new_tab"),
        ("abrir uma nova aba", "new_tab"),
        ("desfazer", "undo"),
        ("desfazer isso", "undo"),
    ],
)
def test_pt_br_shortcuts_map_per_platform(text, name):
    mac = instant.match(text, platform="macos", app="Safari")
    win = instant.match(text, platform="windows", app="chrome.exe")
    linux = instant.match(text, platform="linux", app="Firefox")
    assert mac is not None and mac.kind == "press" and mac.keys == MAC_SHORTCUTS[name]
    assert win is not None and win.kind == "press" and win.keys == OTHER_SHORTCUTS[name]
    assert linux is not None and linux.kind == "press" and linux.keys == OTHER_SHORTCUTS[name]


@pytest.mark.parametrize("app", ["Xcode", "Mail", "Visual Studio Code", None])
def test_pt_br_browser_shortcuts_stay_browser_only_while_undo_is_global(app):
    for phrase in (
        "buscar na página",
        "voltar",
        "avançar",
        "atualizar a página",
        "nova aba",
        "abrir a barra de pesquisa",
    ):
        assert instant.match(phrase, platform="windows", app=app) is None, (app, phrase)
    assert instant.match("desfazer", platform="windows", app=app).keys == ("control", "z")


def test_pt_br_repeat_within_window():
    last = (100.0, 0, 360)
    again = instant.match("de novo", last_scroll=last, now=110.0)
    more = instant.match("mais um pouco", last_scroll=last, now=105.0)
    another = instant.match("outra página", last_scroll=(100.0, 0, -680), now=105.0)
    assert again is not None and again.kind == "repeat" and again.scale == 1.0
    assert more is not None and more.kind == "repeat" and more.scale == 0.5
    assert (
        another is not None
        and another.kind == "repeat"
        and instant.plan(another, 1280, 800) == ["scroll 640 400 0 -680"]
    )
    assert instant.match("de novo", last_scroll=last, now=120.0) is None
    assert instant.match("de novo") is None
    assert instant.match("mais um pouco") is None


@pytest.mark.parametrize(
    "text",
    [
        "buscar Jev na página",
        "voltar para a caixa de entrada",
        "avançar este email para Ana",
        "atualizar o aplicativo",
        "nova aba com gmail",
        "abrir configurações e ativar modo escuro",
        "abrir o arquivo no Preview",
        "digitar uma resposta para Ana",
        "rolar para baixo e clicar comprar",
        "rolar para baixo 500",
        "rolar 40 páginas para baixo",
        '"desfazer"',
        "abrir",
        "digitar",
    ],
)
def test_pt_br_ambiguous_or_longer_requests_go_to_the_model(text):
    assert instant.match(text, platform="macos", app="Safari") is None


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_pt_br_planned_lines_pass_the_safety_gate(monkeypatch, platform):
    as_brain_host(monkeypatch, platform)
    gate = SafetyGate(platform=platform)
    for text in ("rolar para baixo", "próxima aba", "aumentar o zoom", "buscar na página", "voltar", "desfazer"):
        lines = instant.plan(instant.match(text, platform=platform, app="Google Chrome"), 640, 400)
        assert len(lines) == 1
        cmd = parse_line(lines[0], width=640, height=400)
        assert asyncio.run(gate.check(cmd)).action == "allow", lines
