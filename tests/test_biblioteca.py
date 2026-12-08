"""Biblioteca de peças e modelo elétrico."""

from pathlib import Path

import pytest

from pcbsim import biblioteca as B
from pcbsim import board, eletrico, kicad
from pcbsim.netlist import Component, Pin

EX = Path(__file__).resolve().parent.parent / "examples"
RELES = EX / "reles-4-canais" / "reles-4-canais.kicad_sch"


@pytest.mark.parametrize(
    "texto, valor",
    [("10k/R0603", 1e4), ("2K2", 2200), ("4.7k", 4700), ("330R", 330), ("0R(board_mounted)", 0), ("49.9R/1%", 49.9), ("1K", 1000), ("22", 22), ("100nF/50V", 1e-7)],
)
def test_valor_si(texto, valor):
    assert B.valor_si(texto) == pytest.approx(valor)


def test_reconhece_todas_as_pecas_dos_exemplos():
    bib = B.default()
    for sch in (RELES, EX / "blink" / "blink.kicad_sch"):
        ok, falta = bib.relatorio(kicad.load(sch, use_kicad_cli=False))
        assert falta == []
    nl = kicad.load(RELES, use_kicad_cli=False)
    ok, _ = bib.relatorio(nl)
    assert ok["K1"] == "SRD-05VDC-SL-C" and ok["U5"] == "PC817" and ok["Q2"] == "BC547" and ok["Q1"] == "MBT3904DW1"
    assert ok["U1"] == "AMS1117-3.3" and ok["D3"] == "1N4007" and ok["D2"] == "led" and ok["J1"] == "conector"
    r = bib.identificar(nl.components["U5"])
    assert r.pino("coletor").number == "4" and r.pino("anodo").number == "1"
    q1 = bib.identificar(nl.components["Q1"]).unidades()
    assert [u["b"].name for u in q1] == ["B1", "B2"]


def test_reconhece_l7805_com_ficha_propria():
    bib = B.default()
    comp = Component(
        "U9",
        "L7805",
        "Regulator_Linear:L7805",
        "Package_TO_SOT_THT:TO-220-3_Vertical",
        pins={"1": Pin("1", "IN"), "2": Pin("2", "GND"), "3": Pin("3", "OUT")},
    )
    r = bib.identificar(comp)
    assert r is not None and r.peca.id == "L7805"
    assert r.tipo == "regulador"
    assert r.pino("entrada").number == "1"
    assert r.peca.eletrico["i_max_a"] == 1.5
    assert r.limite("v_max_entrada_v") == 35.0


def test_biblioteca_do_projeto_ganha(tmp_path):
    d = tmp_path / B.PROJECT_DIR
    d.mkdir()
    (d / "meu.toml").write_text(
        '[[peca]]\nid = "meu-rele"\ntipo = "rele"\nprioridade = 100\nreconhecer.valor = ["SRD-05VDC"]\n'
        'pinos = { bobina_a = ["A1"], bobina_b = ["A2"], com = ["COM"], no = ["NO"], nc = ["NC"] }\n'
        "eletrico = { v_bobina_v = 5.0, r_bobina_ohm = 1000, operar = 0.75, libertar = 0.1 }\n",
        encoding="utf-8",
    )
    bib = B.Biblioteca.carregar(tmp_path)
    nl = kicad.load(RELES, use_kicad_cli=False)
    assert bib.identificar(nl.components["K1"]).peca.id == "meu-rele"


def _eletrico(mods: dict[str, str] | None = None):
    bib = B.default()
    nl = kicad.load(RELES, use_kicad_cli=False)
    for ref, v in (mods or {}).items():
        nl.components[ref].value = v
    amb = board.analyse(nl, bib)
    res = eletrico.analyse(nl, bib, amb)
    eletrico.apply(amb, nl, bib, res)
    return amb, res, {p.ref: p for p in amb.perifericos}


def test_reles_valores_tipicos():
    amb, res, p = _eletrico()
    assert res.rails["+5V"] == pytest.approx(5.0) and res.rails["+3.3V"] == pytest.approx(3.3)
    assert p["K1"].ativo == "baixo" and p["D2"].ativo == "baixo" and p["D1"].ativo == "sempre"
    e = p["K1"].detalhes["eletrico"]["0"]
    assert 4.7 < e["v_bobina"] < 5.0 and 65 < e["i_bobina_ma"] < 72
    assert 1.5 < p["D2"].detalhes["eletrico"]["0"]["i_ma"] < 2.5
    assert p["K1"].detalhes["eletrico"]["1"]["v_bobina"] < 0.1
    assert not [a for a in res.avisos if a.gravidade in ("erro", "aviso")]


def test_resistencia_de_base_alta_demais_o_rele_nunca_fecha():
    amb, res, p = _eletrico({"R10": "47K"})
    assert p["K1"].ativo == "nunca" and p["J1"].ativo == "nunca"
    assert any("K1 nunca fecha" in a.mensagem for a in res.avisos)
    assert p["K2"].ativo == "baixo"


def test_margem_pequena_avisa_no_pior_caso():
    amb, res, p = _eletrico({"R10": "10K"})
    assert p["K1"].ativo == "baixo"
    assert any("K1 funciona com valores típicos" in a.mensagem and "hFE mínimo do Q2" in a.mensagem for a in res.avisos)


def test_rele_de_12v_numa_placa_de_5v():
    amb, res, p = _eletrico({"K1": "SRD-12VDC-SL-C"})
    assert p["K1"].ativo == "nunca"
    assert any("precisa de 9,00 V" in a.mensagem for a in res.avisos)


def test_corrente_a_mais_no_led_e_no_gpio():
    amb, res, p = _eletrico({"R9": "47"})
    assert any(a.gravidade == "erro" and "D2: passam" in a.mensagem for a in res.avisos)
    assert any("GPIO21 a 0: o pino absorve" in a.mensagem for a in res.avisos)


def test_regulador_sem_entrada_deixa_o_mcu_sem_alimentacao():
    bib = B.default()
    nl = kicad.load(RELES, use_kicad_cli=False)
    nl.components["U1"].pins["3"].net = "Ilha-(U1-3)"  # entrada do regulador solta
    amb = board.analyse(nl, bib)
    res = eletrico.analyse(nl, bib, amb)
    assert "+3.3V" not in res.rails
    assert "U4 recebe 0,00 V" in amb.alimentacao


def test_blink():
    bib = B.default()
    nl = kicad.load(EX / "blink" / "blink.kicad_sch", use_kicad_cli=False)
    amb = board.analyse(nl, bib)
    res = eletrico.analyse(nl, bib, amb)
    eletrico.apply(amb, nl, bib, res)
    d1 = next(p for p in amb.perifericos if p.ref == "D1")
    assert d1.ativo == "alto" and 3 < d1.detalhes["eletrico"]["1"]["i_ma"] < 6


@pytest.mark.parametrize("texto, valor", [("330k 1%", 330e3), ("3.32k 0.1%", 3320), ("2k 100W TO-247", 2000), ("100nF 50V X7R", 1e-7), ("60.4 1%", 60.4)])
def test_valor_com_tolerancia_e_tensao(texto, valor):
    assert B.valor_si(texto) == pytest.approx(valor)
