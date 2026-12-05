"""Entradas do MCU pelo circuito: o nível e o ADC saem da tensão que a placa põe no pino."""

import threading
from pathlib import Path

import pytest
from test_relogio import _amb, _RunnerPassos, _sim

from pcbsim.cli import _build
from pcbsim.netlist import Component, Netlist, Pin
from pcbsim.sim import Simulacao


def test_rth_distingue_pull_up_de_net_solta():
    amb = _amb()
    pl = amb.dc
    net0 = pl.gpio_net[0]
    s = pl.resolver({}, None, None, {"SW2": True})
    assert s.tensao(net0) == pytest.approx(0, abs=1e-3) and s.rth[net0] < 1  # o botão curto-circuita à massa
    s = pl.resolver({}, None, None, {"SW2": False})
    assert s.rth.get(net0, float("inf")) > 1e6  # só o pull interno: o circuito não decide


def test_botao_da_placa_chega_ao_firmware_pelo_circuito():
    r = _RunnerPassos(fim=0.03)
    sim = _sim(r)
    sim.agendar(0.0105, "SW2", True)
    sim.agendar(0.020, "SW2", False)
    sim._ciclo_thread = threading.current_thread()
    sim._ciclo()
    assert r.niveis == [(0.011, {0: 0}), (0.02, {0: 1})]
    assert sim._nivel_circ == {} and sim.osc.canais["GPIO0"].t  # o osciloscópio viu o flanco


def _placa_pull_up(com_pista=True) -> Netlist:
    """ESP32 com GPIO4 puxado a 3,3 V por 10 kΩ e um botão para a massa; GPIO34 num divisor."""
    u = Component("U1", "ESP32-WROOM-32", "RF_Module:ESP32-WROOM-32")
    for num, nome, net in (("2", "3V3", "+3V3"), ("1", "GND", "GND"), ("26", "IO4", "/BTN"), ("6", "IO34", "/MEIO")):
        u.pins[num] = Pin(num, nome, net)
    cs = [u]

    def c(ref, val, lib, pinos):
        k = Component(ref, val, lib)
        for n, (nm, net) in pinos.items():
            k.pins[n] = Pin(n, nm, net)
        cs.append(k)

    c("R1", "10k", "Device:R", {"1": ("", "+3V3"), "2": ("", "/BTN")})
    c("SW1", "SW_Push", "Switch:SW_Push", {"1": ("1", "/BTN" if com_pista else "/BTN_CORTADA"), "2": ("2", "GND")})
    c("R2", "10k", "Device:R", {"1": ("", "+3V3"), "2": ("", "/MEIO")})
    c("R3", "20k", "Device:R", {"1": ("", "/MEIO"), "2": ("", "GND")})
    c("J1", "Conn", "Connector_Generic:Conn_01x02", {"1": ("", "+3V3"), "2": ("", "GND")})
    return Netlist(components={k.ref: k for k in cs})


class _Runner(_RunnerPassos):
    def __init__(self):
        super().__init__()
        self.adc, self.tensoes = True, []

    def set_adc(self, t):
        self.tensoes.append(dict(t))
        return True


def _sim_pull(tmp_path, com_pista=True):
    amb, _, _, _ = _build(_placa_pull_up(), tmp_path / "p.kicad_sch", False)
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true", passo_s=0.001)
    sim.runner = _Runner()
    sim._marcar_entradas()
    sim._ciclo_thread = threading.current_thread()  # as entradas aplicam-se já (como no fim de um passo)
    if not com_pista:  # o esquemático liga o botão, o cobre não: o circuito simulado é o do cobre
        from pcbsim import biblioteca, dc

        cortada = _placa_pull_up(False)
        sim.ambiente.dc = dc.construir(cortada, biblioteca.default(), amb, amb.dc.rails)
    return sim


def test_pull_up_e_divisor_da_placa(tmp_path):
    sim = _sim_pull(tmp_path)
    sim.passo_circuito()
    assert sim._nivel_circ[4] == 1  # o pull-up de 10 kΩ põe o pino a 1, sem cartão nenhum
    assert 34 not in sim._nivel_circ
    assert sim.entrada("SW1", True)
    assert sim._nivel_circ[4] == 0 and sim.runner.niveis[-1][1][4] == 0
    assert sim.entrada("SW1", False)
    assert sim.runner.niveis[-1][1][4] == 1


def test_pista_em_falta_o_firmware_nao_ve_o_botao(tmp_path):
    sim = _sim_pull(tmp_path, com_pista=False)
    sim.passo_circuito()
    assert sim.entrada("SW1", True)
    # O cartão diz «premido», mas no cobre o botão não chega ao GPIO4: o pull-up manda.
    assert sim._niveis()[4] == 1 and sim.runner.niveis[-1][1][4] == 1
    m = next(m for m in sim.models if m.p.ref == "SW1")
    assert m.ativo and m.nivel() == 0
    # Sem o pull-up da placa (só o pull interno), o cartão premido também não chega ao pino.
    del sim.ambiente.dc.elementos["R1"]
    sim.passo_circuito()
    assert 4 not in sim._niveis() and 4 in sim._sem_efeito
