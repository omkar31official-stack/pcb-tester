"""Modo por passos: o firmware e os modelos de fora do chip no mesmo relógio virtual."""

import threading
from pathlib import Path

import pytest

from pcbsim import kicad, qemu
from pcbsim.cli import build_environment, passo_automatico_ms
from pcbsim.sim import Simulacao
from test_entradas import _qemu_com_entradas

EX = Path(__file__).resolve().parent.parent / "examples"
RELES = EX / "reles-4-canais" / "reles-4-canais.kicad_sch"


def _amb():
    amb, _, _ = build_environment(kicad.load(RELES, use_kicad_cli=False), RELES)
    return amb


class _RunnerPassos:
    """Faz de QEMU com o relógio do pcbsim: cada avancar() anda um passo de tempo virtual."""

    def __init__(self, passo=0.001, fim=0.05):
        self.passos, self.passo_s, self.icount = True, passo, False
        self.t_virtual, self.paragens, self.fim = 0.0, 0, fim
        self.entradas, self.adc, self.can, self.i2c = True, False, False, False
        self.em_reset, self.resets = False, 0
        self.niveis: list[tuple[float, dict]] = []
        self.tracker = qemu.GpioTracker()
        self.familia = "esp32"

    def running(self):
        return self.t_virtual < self.fim - 1e-9

    def elapsed(self):
        raise AssertionError("no modo por passos o tempo é o virtual, nunca o do Mac")

    def avancar(self):
        self.paragens += 1
        self.t_virtual = round(self.paragens * self.passo_s, 9)
        return True

    def set_inputs(self, n):
        self.niveis.append((round(self.t_virtual, 6), dict(n)))
        return True

    def hold_reset(self):
        self.em_reset = True

    def reset(self):
        self.em_reset = False
        self.resets += 1


def _sim(runner):
    sim = Simulacao(_amb(), Path("/nao/existe.bin"), qemu="/bin/true", passo_s=runner.passo_s)
    sim.runner = runner
    sim._marcar_entradas()
    return sim


def test_entradas_agendadas_entram_no_fim_do_passo_certo():
    r = _RunnerPassos()
    sim = _sim(r)
    sim.agendar(0.0105, "SW2", True)  # entre dois passos: entra na paragem seguinte (11 ms)
    sim.agendar(0.020, "SW2", False)
    eventos = []
    sim.listeners.append(lambda e: eventos.append((e.t, e.dados.get("ref"))))
    sim._ciclo_thread = threading.current_thread()
    sim._ciclo()
    assert r.niveis == [(0.011, {0: 0}), (0.02, {0: 1})]
    assert eventos == [(0.011, "SW2"), (0.02, "SW2")]  # os eventos levam o tempo virtual
    assert sim.tempo() == pytest.approx(0.05)


def test_pedido_da_janela_espera_pelo_fim_do_passo():
    r = _RunnerPassos()
    sim = _sim(r)
    sim._ciclo_thread = object()  # a janela não é a thread do ciclo
    assert sim.entrada("SW2", True) and r.niveis == []  # ainda não: fica para o fim do passo
    assert not sim.entrada("NAO_EXISTE", True)
    sim._ciclo_thread = threading.current_thread()
    r.fim = 0.003
    sim._ciclo()
    assert r.niveis == [(0.001, {0: 0})]


def test_reset_para_o_chip_mas_o_tempo_continua():
    r = _RunnerPassos(fim=1.0)
    sim = _sim(r)
    sim.agendar(0.005, "SW1", True)  # EN premido: o chip fica parado
    sim.agendar(0.008, "SW1", False)
    sim._ciclo_thread = threading.current_thread()
    feitos = []

    def fim_ao_fim_de(n):
        orig = r.avancar

        def avancar():
            feitos.append(sim.tempo())
            if len(feitos) >= n:
                r.fim = 0.0  # para o ciclo
            return orig()
        return avancar

    r.avancar = fim_ao_fim_de(10)
    sim._ciclo()
    # 5 passos a correr, 3 ms parado em reset (sem avancar), e o resto a correr outra vez
    assert r.resets == 1 and sim._t_extra == pytest.approx(0.003)
    assert r.paragens == 10 and sim.tempo() == pytest.approx(0.013)


def test_passo_automatico():
    amb = _amb()
    assert passo_automatico_ms(amb) == 5.0
    amb.perifericos[0].tipo = "can"
    assert passo_automatico_ms(amb) == 1.0


def test_tem_relogio(tmp_path):
    f = tmp_path / "qemu"
    f.write_bytes(b"\x7fELF...pcbsim-relogio\x00...")
    assert qemu.tem_relogio(str(f))
    g = tmp_path / "oficial"
    g.write_bytes(b"\x7fELF...esp32.gpio\x00")
    assert not qemu.tem_relogio(str(g)) and not qemu.tem_relogio(None)


# --- com o QEMU do pcbsim ------------------------------------------------------------------

_QEMU = _qemu_com_entradas()
com_relogio = pytest.mark.skipif(not (_QEMU and qemu.tem_relogio(_QEMU)), reason="sem o QEMU com o relógio do pcbsim")


def _correr(tmp_path, familia, icount, n, passo=0.001):
    """Corre a ROM (flash vazia) `n` passos; devolve (tempo virtual, escritas MMIO) de cada paragem."""
    flash = tmp_path / f"vazia-{familia}-{icount}.bin"
    flash.write_bytes(b"\xff" * (8 if familia == "esp32s3" else 4) * 1024 * 1024)
    r = qemu.QemuRunner(flash, qemu=_QEMU, familia=familia)
    r.passo_s, r.icount = passo, icount
    r.start()
    marcas = []
    try:
        assert r.passos
        for _ in range(n):
            assert r.avancar()
            marcas.append((r.t_virtual, r.escritas_mmio))
    finally:
        r.stop()
    return marcas


@com_relogio
@pytest.mark.parametrize("familia", ["esp32", "esp32s3"])
def test_qemu_para_no_fim_de_cada_passo(tmp_path, familia):
    marcas = _correr(tmp_path, familia, icount=True, n=30)
    # Com -icount nenhuma instrução passa do prazo: as paragens caem certas nos múltiplos do passo.
    assert [t for t, _ in marcas] == [pytest.approx(k / 1000, abs=1e-9) for k in range(1, 31)]


@com_relogio
def test_qemu_sem_icount_tambem_para_em_cada_passo(tmp_path):
    marcas = _correr(tmp_path, "esp32", icount=False, n=30)
    ts = [t for t, _ in marcas]
    assert len(ts) == 30 and all(b > a for a, b in zip(ts, ts[1:])) and ts[-1] >= 0.030


@com_relogio
def test_com_icount_duas_corridas_dao_o_mesmo(tmp_path):
    # No S3 os dois núcleos correm (o segundo fica num ciclo da ROM): a divisão das instruções
    # entre eles também tem de ser igual. E o firmware tem de avançar entre passos.
    a = _correr(tmp_path, "esp32s3", icount=True, n=100)
    b = _correr(tmp_path, "esp32s3", icount=True, n=100)
    assert a == b  # as mesmas escritas do firmware, nos mesmos passos
    assert a[-1][1] > a[60][1] > a[30][1] > 0


@com_relogio
def test_simulacao_por_passos_com_o_qemu(tmp_path):
    flash = tmp_path / "vazia.bin"
    flash.write_bytes(b"\xff" * 4 * 1024 * 1024)
    sim = Simulacao(_amb(), flash, qemu=_QEMU, passo_s=0.001, icount=True)
    eventos = []
    sim.listeners.append(lambda e: eventos.append((e.t, e.dados.get("ref"), e.dados.get("texto"))))
    sim.agendar(0.0105, "SW2", True)
    sim.agendar(0.020, "SW1", True)  # reset: o QEMU fica parado, o tempo continua
    sim.agendar(0.025, "SW1", False)
    sim.start()
    try:
        assert sim.runner.passos and sim.relogio().startswith("passos de 1 ms")
        sim.wait(0.04)
        ler = lambda: sim.runner._qmp.cmd("human-monitor-command", **{"command-line": "xp /1wx 0x3ff4403c"})
        assert int(ler().split()[1], 16) & 1 == 0  # o IO0 (SW2) está a 0 para o firmware
    finally:
        sim.stop()
    assert any(round(t, 3) == 0.011 and r == "SW2" and x.startswith("premido") for t, r, x in eventos if r)
    assert any(round(t, 3) == 0.02 and r == "SW1" for t, r, _ in eventos)
    assert sim._t_extra == pytest.approx(0.005, abs=0.0015) and not sim.erro


def test_perfil_do_passo(capsys):
    """`pcbsim simular --perfil` mostra o tempo de cada parte do passo, em µs por passo."""
    from types import SimpleNamespace

    from pcbsim import cli

    runner = SimpleNamespace(passo_s=0.001, perfil={"cont": 0.01, "ate_stop": 1.05, "rasto": 0.02, "passos": 1000})
    sim = SimpleNamespace(runner=runner, perfil={"qemu": 1.08, "modelos": 0.1, "cosim": 0.05, "passos": 1000})
    cli.mostrar_perfil(sim, 1.25)
    out = capsys.readouterr().out
    assert "1000 passos de 1 ms; 1250 µs reais por passo" in out
    assert "1050 µs" in out and "100 µs" in out and "50 µs" in out and "20 µs" in out


def test_circuito_so_se_resolve_quando_os_rails_mudam():
    """No ciclo por passos, a energia corre a cada 0,25 s; com a fonte fixa e as mesmas
    saídas as tensões dos rails não mudam e a solução DC não se refaz (dava o mesmo)."""
    from pathlib import Path

    from test_entradas import EX, _amb_pot, _RunnerFalso

    from pcbsim.sim import Simulacao

    _, amb = _amb_pot(EX / "blink" / "blink.pcb_sim")
    sim = Simulacao(amb, Path("/nao/existe.bin"), qemu="/bin/true")

    class R(_RunnerFalso):
        passos, passo_s, t_virtual, em_reset, can, i2c, n = True, 0.001, 0.0, False, False, False, 0

        def avancar(self):
            self.n += 1
            self.t_virtual = self.n * 1e-3
            sim._parar = self.n >= 2000
            return True

    sim.runner = R()
    sim._marcar_entradas()
    chamadas = []
    original = sim.passo_circuito
    sim.passo_circuito = lambda: (chamadas.append(sim.tempo()), original())[1]
    sim._ciclo()
    assert sim.perfil["passos"] == 2000
    assert 1 <= len(chamadas) <= 2  # o arranque (e a primeira energia), não um por cada 0,25 s
