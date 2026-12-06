"""Co-simulação com o ngspice (cosim.py) e o osciloscópio analógico."""

import math
from pathlib import Path

import pytest
from test_entradas import EX, _amb_pot, _RunnerFalso

from pcbsim import netlist_spice, osciloscopio, spice
from pcbsim.netlist_spice import NetlistSpice
from pcbsim.sim import Simulacao

sem_ngspice = pytest.mark.skipif(not spice.disponivel(), reason="sem a libngspice")

RC = """* RC comandado por um GPIO (como a netlist_spice com externo=True)
VGPIO2 gpio2 0 DC 0 EXTERNAL
BGPIO2 a 0 I=(V(gpio2) > -5000) ? (V(a)-V(gpio2))/25 : V(a)/1e+09
R1 a c 975
C1 c 0 1u
"""


def _rc():
    return NetlistSpice(texto=RC, nos={"/A": "a", "/C": "c"}, gpios={2: "VGPIO2"})


def test_netlist_externa_dos_gpio_e_botoes():
    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    ns = netlist_spice.gerar(amb.dc.nl, amb.bib, amb, amb.dc.rails, externo=True, externas={"/LED_EXT": 100.0})
    linhas = ns.texto.splitlines()
    assert "VGPIO2 gpio2 0 DC 0 EXTERNAL" in linhas and not any("_EN " in x for x in linhas)
    # uma só fonte por pino: a resistência do pino está na fonte B que puxa a net
    assert any(x.startswith("BGPIO2 ") and "(V(gpio2) > -5000)" in x and "/25 : V(" in x for x in linhas)
    assert not any(x.startswith("RGPIO") for x in linhas)
    assert not any(x.startswith(".param fechado_") for x in linhas)
    if "/LED_EXT" in ns.nos:
        assert ns.externas["/LED_EXT"] == "VEXT_LED_EXT"


@sem_ngspice
def test_rc_anda_com_o_firmware():
    from pcbsim.cosim import CoSim

    cs = CoSim(_rc(), ["/C"])
    try:
        cs.pino(2, "0")
        cs.iniciar()
        assert cs.avancar(0.001) and abs(cs.tensao("/C")) < 1e-6
        cs.pino(2, "1", 3.3)  # o firmware põe o pino a 1 no fim do primeiro passo
        for k in range(2, 7):
            assert cs.avancar(k * 1e-3)
        # τ = (975 + 25) Ω × 1 µF = 1 ms; o degrau entra no início do 2.º passo (t ≈ 1 ms)
        pts = cs.ler_amostras()["/C"]
        t, v = min(pts, key=lambda p: abs(p[0] - 0.002))
        assert v == pytest.approx(3.3 * (1 - math.exp(-(t - 0.001) / 1e-3)), abs=0.03)
        assert pts[-1][0] == pytest.approx(0.006, abs=2e-5)
        assert cs.tensao("/C") == pytest.approx(3.3 * (1 - math.exp(-5)), abs=0.03)
        cs.pino(2, "z")  # pino em entrada: o condensador fica carregado (só a fuga de 1 GΩ)
        assert cs.avancar(0.020) and cs.tensao("/C") == pytest.approx(3.3 * (1 - math.exp(-5)), abs=0.03)
        assert cs.ler_amostras()  # as amostras só vêm uma vez
        assert not cs.ler_amostras()
    finally:
        cs.parar()
    # Depois da co-simulação, o ngspice volta a correr netlists normais (e a guardar os pontos).
    ng = spice.Ngspice.carregar()
    assert ng.correr("t\nv1 a 0 2\nr1 a b 1k\nr2 b 0 1k\n", "op")["v(b)"][0] == pytest.approx(1.0)
    r = ng.correr("rc\nV1 a 0 PULSE(0 1 0 1n 1n 1 2)\nR1 a b 1k\nC1 b 0 1u", "tran 10u 5m")
    k = min(range(len(r["time"])), key=lambda i: abs(r["time"][i] - 1e-3))
    assert len(r["time"]) == len(r["v(b)"]) and r["v(b)"][k] == pytest.approx(1 - math.exp(-1), abs=0.02)


@sem_ngspice
def test_ocupado_durante_a_cosimulacao():
    from pcbsim.cosim import CoSim

    cs = CoSim(_rc(), ["/C"])
    cs.iniciar()
    try:
        with pytest.raises(spice.ErroSpice, match="ocupado"):
            spice.Ngspice.carregar().correr("t\nv1 a 0 1\nr1 a 0 1k\n", "op")
    finally:
        cs.parar()


def test_medicoes_analogicas():
    f, ts, vs = 1000.0, [], []
    for k in range(5001):  # 5 ms de uma onda quadrada com flancos de 10 µs, 0 a 2 V
        t = k * 1e-6
        fase = (t * f) % 1
        v = 2.0 if 0.01 <= fase < 0.5 else 0.0
        if fase < 0.01:
            v = 2.0 * fase / 0.01
        ts.append(t)
        vs.append(v)
    m = osciloscopio.medir_analogico(ts, vs, 0.0, 0.005)
    assert m["v_pp"] == pytest.approx(2.0) and m["frequencia_hz"] == pytest.approx(1000, rel=0.01)
    assert m["v_media"] == pytest.approx(0.99, abs=0.02) and m["v_rms"] == pytest.approx(math.sqrt(2) * 0.99, rel=0.02)
    assert m["subida_s"] == pytest.approx(8e-6, abs=1.5e-6)  # 10–90 % de uma rampa de 10 µs
    reg = osciloscopio.Registo()
    reg.amostras("V:SAIDA", zip(ts, vs))
    assert reg.trigger_analogico("V:SAIDA", 1.0, "subida", antes_de=0.0045) == pytest.approx(0.004005, abs=1e-6)
    forma = reg.forma_analogica("V:SAIDA", 0.0, 0.005)
    assert len(forma["pontos"]) <= osciloscopio.MAX_PONTOS and max(v for _, v in forma["pontos"]) == 2.0


@sem_ngspice
def test_simulacao_mostra_a_net_no_osciloscopio():
    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")
    sim.runner = _RunnerFalso()
    sim.runner.passos = True
    agora = [0.0]
    sim.tempo = lambda: agora[0]
    st = sim.runner.tracker.state
    st.enable |= 1 << 2
    try:
        d = osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS"], "janela_s": 0.01})
        assert d["analogico"]["motivo"] is None and {"id": "V:LED_STATUS", "net": "LED_STATUS", "analogico": True} in d["disponiveis"]
        for k in range(1, 11):  # passos de 1 ms; o GPIO2 muda a cada 2 ms
            if k % 2 == 0:
                st.out ^= 1 << 2
            agora[0] = k * 1e-3
            sim._passo_cosim(agora[0])
        assert sim.cosim is not None and not sim._cosim_erro
        d = osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS"], "janela_s": 0.01})
        m = d["canais"]["V:LED_STATUS"]["medidas"]
        # A 1: 3,3 V menos a queda no pino (25 Ω) com a corrente do LED; a 0: 0 V.
        assert m["v_min"] == pytest.approx(0.0, abs=0.01) and 3.0 < m["v_max"] < 3.3
        assert m["frequencia_hz"] == pytest.approx(250, rel=0.05)
    finally:
        sim._parar_cosim()
    assert sim.cosim is None


def test_net_fora_do_circuito_spice():
    """Uma net que só liga a peças sem modelo SPICE não existe para o ngspice: o osciloscópio
    diz porquê em vez de ficar vazio (caso do CAN_H/CAN_L com o transcetor omitido)."""
    ns = _rc()
    assert ns.tem("/A") and ns.tem("/C") and ns.tem("GND") and not ns.tem("/CAN_H")

    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")
    comp = next(c for c in amb.dc.nl.components.values() if c.ref != amb.mcu.ref
                and any(p.net and netlist_spice._no(p.net) != "0" for p in c.pins.values()))
    net = next(p.net for p in comp.pins.values() if p.net and netlist_spice._no(p.net) != "0")
    assert sim.analogico_fora(net) is None  # sem co-simulação ainda não se sabe

    class _CoSimFalsa:
        def __init__(self, ns):
            self.ns = ns

    sim.cosim = _CoSimFalsa(NetlistSpice(texto=RC, nos={}, omitidos={comp.ref: "tipo ci sem modelo SPICE"}))
    sim._cosim_quer = {net}
    porque = sim.analogico_fora(net)
    assert porque and comp.ref in porque and "sem modelo SPICE" in porque
    assert sim.estado_analogico()["fora"] == {net.lstrip("/"): porque}
    sim.cosim = _CoSimFalsa(_rc())
    assert sim.analogico_fora("/A") is None
    sim.cosim = None


@sem_ngspice
def test_passo_fino_so_depois_de_uma_mudanca():
    """Com a placa parada o ngspice anda com passos grandes; depois de um GPIO mudar, o passo
    fica em PASSO_MAX_S durante JANELA_FINA_S. O último ponto de cada passo chega antes de
    avancar() voltar."""
    from pcbsim import cosim

    cs = cosim.CoSim(_rc(), ["/C"])
    try:
        cs.pino(2, "0")
        cs.iniciar()
        for k in range(1, 21):
            assert cs.avancar(k * 1e-3)
            assert cs.t == pytest.approx(k * 1e-3, abs=1e-12)
        parado = [t for t, _ in cs.ler_amostras()["/C"] if t > 0.005]
        assert len(parado) <= 20  # ~1 ponto por ms (eram 100 com o passo fixo de 10 µs)
        cs.pino(2, "1", 3.3)
        assert cs.avancar(0.021)
        pts = [t for t, _ in cs.ler_amostras()["/C"]]
        perto = [t for t in pts if 0.020 < t <= 0.020 + cosim.JANELA_FINA_S + 1e-9]
        assert len(perto) >= round(cosim.JANELA_FINA_S / cosim.PASSO_MAX_S) - 1
        assert max(b - a for a, b in zip(perto, perto[1:])) <= cosim.PASSO_MAX_S * 1.0001
    finally:
        cs.parar()


def test_recortar_so_o_pedaco_das_pontas():
    """Só os elementos ligados às nets pedidas, com os rails como fontes fixas ao valor dado."""
    texto = """* duas partes ligadas só pelo rail
V_n3V3 n3V3 0 DC 3.3
VGPIO2 gpio2 0 DC 0 EXTERNAL
BGPIO2 a 0 I=(V(gpio2) > -5000) ? (V(a)-V(gpio2))/25 : V(a)/1e+09
R1 a n3V3 10k
C1 a 0 1n
VGPIO4 gpio4 0 DC 0 EXTERNAL
BGPIO4 b 0 I=(V(gpio4) > -5000) ? (V(b)-V(gpio4))/25 : V(b)/1e+09
R2 b n3V3 10k
XU1 b c n3V3 0 MODELO
R3 c 0 1k
.option rshunt=1e+12
"""
    ns = NetlistSpice(texto=texto, nos={"/A": "a", "/B": "b", "/C": "c", "/+3V3": "n3V3"}, gpios={2: "VGPIO2", 4: "VGPIO4"},
                      rigidas={"/+3V3"})
    r = netlist_spice.recortar(ns, {"/A"}, {"/+3V3": 3.25})
    linhas = r.texto.splitlines()
    nomes = {x.split()[0] for x in linhas if x and x[0] not in "*."}
    assert nomes == {"VGPIO2", "BGPIO2", "R1", "C1", "VFIXA_n3v3"}, nomes
    assert "VFIXA_n3v3 n3v3 0 DC 3.25" in linhas and linhas[-1] == ".option rshunt=1e+12"
    assert r.gpios == {2: "VGPIO2"} and r.recorte == {"/A"} and r.tem("/A") and not r.tem("/C")
    # A net de um subcircuito puxa o resto do lado dela (pelas portas), mas não atravessa o rail.
    r = netlist_spice.recortar(ns, {"/C"}, {"/+3V3": 3.3})
    nomes = {x.split()[0] for x in r.texto.splitlines() if x and x[0] not in "*."}
    assert nomes == {"VGPIO4", "BGPIO4", "R2", "XU1", "R3", "VFIXA_n3v3"}, nomes
    assert netlist_spice.recortar(ns, {"/A", "/C"} | {"/B"}, {}) is not None
    # Uma letra que não sei ler: sem recorte (a placa inteira, como antes).
    assert netlist_spice.recortar(NetlistSpice(texto=texto + "Z1 a b xyz\n", nos={}, rigidas={"/+3V3"}), {"/A"}, {}) is None


@sem_ngspice
def test_ponta_nova_fora_do_recorte_volta_a_recortar():
    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")
    sim.runner = _RunnerFalso()
    sim.runner.passos = True
    agora = [0.0]
    sim.tempo = lambda: agora[0]
    try:
        nets = sim.nets_analogicas()
        osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS"], "janela_s": 0.01})
        agora[0] = 1e-3
        sim._passo_cosim(agora[0])
        assert sim.cosim is not None and not sim._cosim_erro
        rec = sim.cosim.ns.recorte
        if rec is None:
            pytest.skip("a placa do blink não tem nada a cortar")
        fora = next((n for n in nets if sim.cosim.ns.no(n).lower() not in sim.cosim.ns.texto.lower()
                     and n.lstrip("/") != "LED_STATUS"), None)
        if fora is None:
            pytest.skip("todas as nets ficam no recorte")
        antes = sim.cosim
        osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS", osciloscopio.canal_v(fora)], "janela_s": 0.01})
        agora[0] = 2e-3
        sim._passo_cosim(agora[0])
        assert sim.cosim is not antes and fora in sim.cosim.ns.recorte
    finally:
        sim._parar_cosim()


@sem_ngspice
def test_ngspice_em_paralelo_da_o_mesmo():
    """Com o ngspice a calcular no fio dele enquanto o QEMU anda, as amostras são as mesmas
    (só chegam um passo mais tarde)."""
    resultados = []
    for paralelo in (False, True):
        _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
        sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")
        sim.cosim_paralelo = paralelo
        sim.runner = _RunnerFalso()
        sim.runner.passos = True
        agora = [0.0]
        sim.tempo = lambda: agora[0]
        st = sim.runner.tracker.state
        st.enable |= 1 << 2
        try:
            osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS"], "janela_s": 0.01})
            for k in range(1, 11):
                if k % 2 == 0:
                    st.out ^= 1 << 2
                agora[0] = k * 1e-3
                sim._passo_cosim(agora[0])
                assert sim._cosim_lancado == paralelo
            assert sim._cosim_recolher() and not sim._cosim_lancado
            resultados.append(osciloscopio.pedido(sim, {"canais": ["V:LED_STATUS"], "janela_s": 0.01})["canais"]["V:LED_STATUS"])
        finally:
            sim._parar_cosim()
    assert resultados[0]["pontos"] == resultados[1]["pontos"] and resultados[0]["medidas"]["v_max"] > 3.0


def test_paralelo_desligado_por_omissao():
    """Por omissão o ngspice não corre em paralelo: as tensões do circuito chegam ao firmware
    no mesmo passo (sem perder precisão)."""
    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")
    assert sim.cosim_paralelo is False


def _cenario_rc(usar_ponte):
    from pcbsim.cosim import CoSim

    cs = CoSim(_rc(), ["/A", "/C"], usar_ponte=usar_ponte)
    try:
        cs.pino(2, "0")
        cs.iniciar()
        assert (cs._p is not None) == usar_ponte
        pts, ultimos = {"/A": [], "/C": []}, []
        for k in range(1, 15):
            if k in (2, 6, 7, 11):
                cs.pino(2, "1" if k in (2, 7) else "0", 3.3)
            if k == 9:
                cs.pino(2, "z")
            assert cs.avancar(k * 1e-3)
            for net, lista in cs.ler_amostras().items():
                pts[net] += lista
            ultimos.append((cs.t, dict(cs.ultimo)))
        return pts, ultimos
    finally:
        cs.parar()


@sem_ngspice
def test_ponte_em_c_da_o_mesmo():
    """A ponte em C (ponte/ponte_spice.c) faz o mesmo que o Python: os mesmos pontos, nos
    mesmos tempos, com os mesmos valores."""
    if spice.Ngspice.carregar().ponte is None:
        pytest.skip("sem a ponte em C (sem compilador?)")
    python = _cenario_rc(False)
    c = _cenario_rc(True)
    assert len(c[0]["/C"]) > 100
    assert c == python
