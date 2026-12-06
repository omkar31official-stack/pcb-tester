"""Co-simulação com o ngspice: o circuito da placa anda no tempo junto com o firmware.

O ngspice corre o transitório (`.tran`) num fio de fundo da libngspice (`spice.py`) e
fica preso no início de cada passo de tempo até a `Simulacao` o deixar andar até ao fim
do passo seguinte (`avancar`). É a chamada `GetSyncData` da libngspice que o prende: não
há comandos por passo, por isso a memória não cresce com o tempo (só se guardam os
vetores pedidos, com `save none`).

Tudo o que muda durante a simulação entra por fontes `external` da netlist
(`netlist_spice.gerar(..., externo=True)`), a que a libngspice pede o valor em cada
ponto (`GetVSRCData`):
- os GPIO: tensão do nível de saída, puxada pela resistência do pino (`DESLIGADO_V`
  quando o pino é entrada);
- os botões e interruptores da placa;
- o que se liga nos conectores (fontes, botões externos).

O passo do ngspice é fino (`passo_max_s`) só durante `JANELA_FINA_S` depois de uma
fonte mudar; com tudo parado, o ngspice escolhe o passo pelo erro até `PASSO_GROSSO_S`
(a placa inteira a 10 µs fixos custava ~30 ms de cálculo por ms simulado).

Os níveis dos GPIO só se sabem no fim de cada passo do QEMU (o rasto não traz o tempo
de cada escrita): mudam no ngspice no início do passo seguinte. A resolução do tempo no
circuito é a do ngspice (passo máximo `passo_max_s`), a dos flancos do firmware é a do
relógio do pcbsim.

Uso:

    cs = CoSim(netlist, sondas=["/SAIDA", "/IO_21"])
    cs.pino(2, "1", 3.3); cs.iniciar()
    cs.avancar(0.001)              # até t = 1 ms (tempo da co-simulação, começa em 0)
    cs.amostras["/SAIDA"]          # [(t, V), ...] desde a última leitura (ler_amostras)
    cs.parar()

Com a ponte em C (`ponte/`, por omissão quando há compilador), as chamadas da
libngspice em cada ponto ficam em C e o fio do ngspice não entra no Python; sem ela
(`usar_ponte=False` ou `PCBSIM_PONTE=0`) faz-se o mesmo nos métodos `_fonte`, `_sinc` e
`_ponto` daqui. As regras do passo são as mesmas nos dois (o teste compara-os).

Não chama a IA.
"""

from __future__ import annotations

import ctypes
import threading
from collections import deque

from .netlist_spice import DESLIGADO_V, NetlistSpice
from .spice import ErroSpice, Ngspice

PASSO_MAX_S = 10e-6  # passo máximo do transitório perto de uma mudança: 10 µs (100 pontos por ms)
PASSO_GROSSO_S = 1e-3  # passo máximo quando nada mudou há JANELA_FINA_S (o ngspice escolhe, pelo erro)
JANELA_FINA_S = 1e-4  # depois de uma fonte mudar, o passo fica <= PASSO_MAX_S durante este tempo (10 pontos)
MAX_AMOSTRAS = 400_000  # por sonda, até se lerem


class CoSim:
    def __init__(self, ns: NetlistSpice, sondas=(), passo_max_s: float = PASSO_MAX_S, sp: Ngspice | None = None,
                 usar_ponte: bool = True):
        self.ns = ns
        self.usar_ponte = usar_ponte
        self._p = None  # a ponte em C, depois do iniciar (None = em Python)
        self._k_sonda: dict[str, int] = {}  # net -> índice da sonda na ponte
        self.passo_max_s = passo_max_s
        self.sp = sp
        self.sondas: list[str] = []  # nets da placa
        self._no_de: dict[str, str] = {}  # net -> nó SPICE (minúsculas, como o ngspice os dá)
        for net in sondas:
            self.sondar(net)
        self.valores: dict[str, float] = {}  # fonte external (minúsculas) -> valor
        self._nome_fonte: dict[int, str] = {}  # endereço do nome no ngspice -> nome (spice.Ngspice._fonte)
        self._ultimo: dict[str, float] = {}  # net -> última tensão
        self._t = 0.0  # tempo do último ponto calculado (s)
        self.erro: str | None = None
        self._amostras: dict[str, deque] = {}
        self._indices: dict[int, str] | None = None  # posição no vetor do ngspice -> net
        self._i_tempo = -1
        self._limite = 0.0
        self._fino_ate = JANELA_FINA_S  # até quando o passo fica fino (s); começa fino
        self._cond = threading.Condition()
        self._chegou = threading.Event()
        self._parar = False
        self._a_correr = False

    # --- entradas ---------------------------------------------------------------------
    def sondar(self, net: str) -> None:
        """Passa a guardar as tensões desta net (o osciloscópio pede-a)."""
        if net in self._no_de:
            return
        no = self.ns.no(net).lower()
        self._no_de[net] = no
        self.sondas.append(net)
        self._indices = None  # refazer o mapa na próxima chamada
        if self._p is not None:
            self._k_sonda[net] = self._p.ponte_sonda(no.encode())

    def fonte(self, nome: str, valor: float) -> None:
        nome, valor = nome.lower(), float(valor)
        if self.valores.get(nome) != valor:
            self._fino_ate = max(self._fino_ate, self._limite + JANELA_FINA_S)
        self.valores[nome] = valor
        if self._p is not None:
            self._p.ponte_fonte(nome.encode(), valor)

    def pino(self, gpio: int, nivel: str | int | None, v_io: float = 3.3) -> None:
        """Nível de um GPIO: "0"/"1" (saída) ou "z"/None (entrada: o pino solta-se)."""
        fonte = self.ns.gpios.get(gpio)
        if fonte is None:
            return
        n = str(nivel)
        self.fonte(fonte, v_io if n == "1" else 0.0 if n == "0" else DESLIGADO_V)

    def interruptor(self, ref: str, fechado: bool) -> None:
        fonte = self.ns.controlos.get(ref)
        if fonte is not None:
            self.fonte(fonte, 1.0 if fechado else 0.0)

    def externa(self, net: str, v: float | None) -> None:
        """Fonte de um conector nesta net (None = desligada)."""
        fonte = self.ns.externas.get(net)
        if fonte is not None:
            self.fonte(fonte, DESLIGADO_V if v is None else v)

    # --- correr -----------------------------------------------------------------------
    def iniciar(self, timeout: float = 30.0) -> None:
        """Carrega a netlist e calcula o ponto de funcionamento (t = 0)."""
        sp = self.sp or Ngspice.carregar()
        self.sp = sp
        with Ngspice._cadeado:
            if sp.cosim is not None:
                raise ErroSpice("o ngspice já está numa co-simulação")
            sp.cosim = self
        try:
            linhas = [x.rstrip() for x in self.ns.texto.strip().splitlines()]
            if linhas and linhas[-1].strip().lower() == ".end":
                linhas.pop()
            linhas = [x for x in linhas if (x.split() or [""])[0].lower() not in (".tran", ".op", ".dc", ".ac")]
            p = f"{self.passo_max_s:g}"
            linhas += [f".tran {p} 1e6 0 {max(PASSO_GROSSO_S, self.passo_max_s):g}", ".end"]
            sp._cmd("destroy all")
            sp._cmd("remcirc")
            sp._saida.clear()
            import ctypes

            arr = (ctypes.c_char_p * (len(linhas) + 1))(*[x.encode() for x in linhas], None)
            if sp.lib.ngSpice_Circ(arr) != 0 or sp._erro_carregar():
                raise ErroSpice("o ngspice não aceitou a netlist:\n" + sp._texto_erros())
            # Não guardar os pontos (o ngspice guardava todos os de todos os nós): as amostras
            # vêm pelo SendData (o `correr` também as junta por lá, por causa disto).
            sp._cmd("save none")
            self._limite = 0.0
            self._chegou.clear()
            self._a_correr = True
            if self.usar_ponte and sp.ponte is not None:
                p = sp.ponte
                p.ponte_iniciar(self.passo_max_s, JANELA_FINA_S, DESLIGADO_V, MAX_AMOSTRAS)
                self._p = p
                for nome, v in self.valores.items():
                    p.ponte_fonte(nome.encode(), v)
                for net in self.sondas:
                    self._k_sonda[net] = p.ponte_sonda(self._no_de[net].encode())
            sp._cmd("bg_run")
            if not self._esperar_chegada(timeout):
                raise ErroSpice("o ngspice não calculou o ponto de funcionamento a tempo")
            if self.erro:
                raise ErroSpice(self.erro)
        except Exception:
            self.parar()
            raise

    def avancar(self, t1: float, timeout: float = 30.0) -> bool:
        """Deixa o circuito andar até `t1` (s desde o início). False se o ngspice parou."""
        return self.lancar(t1) and self.esperar(timeout)

    def lancar(self, t1: float) -> bool:
        """Deixa o circuito andar até `t1` sem esperar (o ngspice calcula no fio dele).

        Até `esperar()` voltar não se mexe nas fontes nem nas sondas."""
        if not self._a_correr:
            return False
        if self._p is not None:
            self._limite = max(t1, self._limite)
            self._p.ponte_lancar(t1)
            return True
        self._chegou.clear()
        with self._cond:
            self._limite = max(t1, self._limite)
            self._cond.notify_all()
        return True

    def esperar(self, timeout: float = 30.0) -> bool:
        """Espera que o ngspice chegue ao fim do passo lançado. False se parou."""
        if not self._a_correr:
            return False
        if not self._esperar_chegada(timeout):
            self.erro = "o ngspice não chegou ao fim do passo a tempo"
            return False
        return self._a_correr

    def _esperar_chegada(self, timeout: float) -> bool:
        if self._p is not None:
            return bool(self._p.ponte_esperar(timeout))  # sem o GIL (ctypes solta-o)
        return self._chegou.wait(timeout)

    def parar(self) -> None:
        sp = self.sp
        self._parar = True
        with self._cond:
            self._cond.notify_all()
        if self._p is not None:
            self._p.ponte_parar()
        if sp is None or sp.cosim is not self:
            return
        try:
            if sp.lib.ngSpice_running():
                sp._cmd("bg_halt")
                sp._parado.wait(5)
            sp._cmd("destroy all")
            sp._cmd("remcirc")
        finally:
            if self._p is not None:
                self._p.ponte_desativar()
                self._ler_ponte()  # o que ficou por ler continua disponível
                self._t = self._p.ponte_tempo()
                self._p = None
            self._a_correr = False
            sp.cosim = None

    # --- leitura ----------------------------------------------------------------------
    @property
    def t(self) -> float:
        """Tempo do último ponto calculado (s)."""
        return self._p.ponte_tempo() if self._p is not None else self._t

    @property
    def ultimo(self) -> dict[str, float]:
        """net -> última tensão calculada."""
        if self._p is not None:
            v = ctypes.c_double()
            for net, k in self._k_sonda.items():
                if self._p.ponte_ultimo(k, ctypes.byref(v)):
                    self._ultimo[net] = v.value
        return self._ultimo

    def tensao(self, net: str) -> float | None:
        return self.ultimo.get(net)

    def _ler_ponte(self) -> None:
        """Passa as amostras da ponte para os deque daqui."""
        p = self._p
        for net, k in self._k_sonda.items():
            n = p.ponte_n_amostras(k)
            if n <= 0:
                continue
            ts, vs = (ctypes.c_double * n)(), (ctypes.c_double * n)()
            n = p.ponte_ler(k, ts, vs, n)
            d = self._amostras.get(net)
            if d is None:
                d = self._amostras[net] = deque(maxlen=MAX_AMOSTRAS)
            d.extend(zip(ts[:n], vs[:n]))

    def ler_amostras(self) -> dict[str, list[tuple[float, float]]]:
        """As amostras de cada sonda desde a última leitura (e esquece-as)."""
        if self._p is not None:
            self._ler_ponte()
        with self._cond:
            out = {net: list(d) for net, d in self._amostras.items() if d}
            for d in self._amostras.values():
                d.clear()
        return out

    # --- chamadas da libngspice (no fio de fundo dela) -----------------------------------
    def _fonte(self, nome: str, _t: float) -> float:
        return self.valores.get(nome, DESLIGADO_V)

    def _sinc(self, t: float, dt) -> None:
        with self._cond:
            if t >= self._limite - 1e-12 and self.t < t - 1e-15 and not self._parar:
                # O ngspice chama isto duas vezes por ponto, e o ponto de `t` só chega (SendData)
                # entre as duas: parar na segunda, para o último ponto do passo já cá estar.
                return
            while t >= self._limite - 1e-12 and not self._parar:
                self._chegou.set()
                self._cond.wait()
            if t < self._fino_ate and dt[0] > self.passo_max_s:  # perto de uma mudança: passo fino
                dt[0] = self.passo_max_s
            if t + dt[0] > self._limite:  # o último ponto do passo cai no fim dele
                dt[0] = max(self._limite - t, 1e-15)

    def _ponto(self, v) -> None:
        if self._indices is None:
            nos = {no: net for net, no in self._no_de.items()}
            self._indices, self._i_tempo = {}, -1
            for k in range(v.veccount):
                nome = (v.vecsa[k].contents.name or b"").decode().lower()
                if nome == "time":
                    self._i_tempo = k
                elif nome in nos:
                    self._indices[k] = nos[nome]
        if self._i_tempo < 0:
            return
        t = v.vecsa[self._i_tempo].contents.creal
        self._t = t
        with self._cond:
            for k, net in self._indices.items():
                x = v.vecsa[k].contents.creal
                self._ultimo[net] = x
                d = self._amostras.get(net)
                if d is None:
                    d = self._amostras[net] = deque(maxlen=MAX_AMOSTRAS)
                d.append((t, x))

    def _fim_fundo(self) -> None:
        """O transitório acabou (erro de convergência ou paragem)."""
        if self._a_correr and not self._parar:
            erros = self.sp._texto_erros() if self.sp is not None else ""
            self.erro = "o ngspice parou a simulação:\n" + erros
        self._a_correr = False
        self._chegou.set()
        if self._p is not None:
            self._p.ponte_fim()
