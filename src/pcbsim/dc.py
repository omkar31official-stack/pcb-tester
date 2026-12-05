"""Solução DC da placa inteira: tensão de cada net, corrente e potência de cada peça.

O `eletrico.analyse` resolve o circuito de cada GPIO à parte, com o pino a 0 e a 1,
para saber o estado dos periféricos. Aqui junta-se a placa toda num só circuito,
com o estado atual de cada GPIO (0, 1 ou solto) e as tensões dos rails que a energia
dá nesse instante. É o que o multímetro lê e de onde sai a potência para a térmica.

- Os rails (fontes, saídas dos reguladores, massa) são nós de tensão fixa.
- O resto parte-se em ilhas independentes (nets ligadas por peças, sem passar por um
  rail); cada ilha resolve-se sozinha, o que mantém as matrizes pequenas.
- Uma net que não chega a nenhum rail nem a um GPIO a 0/1 fica «flutuante» (None).
- Condensadores abertos, bobines e fusíveis curtos (como em `eletrico`).
- Botões, interruptores e contactos de relé são interruptores: fechados, uma
  resistência de contacto (`R_CONTACTO`); abertos, nada. O relé fecha pela tensão na
  bobina (`operar`/`libertar` da ficha, com histerese), por isso uma pista em falta na
  bobina deixa a carga desligada como na placa real.

Não chama a IA nem o QEMU: recebe os níveis dos GPIOs e as tensões dos rails.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .biblioteca import Biblioteca, nao_montado
from .board import Ambiente
from .eletrico import (
    _SIMULA,
    BJT,
    Diode,
    Mosfet,
    Resistor,
    Source,
    _Ctx,
    _elements,
    GMIN,
    _gauss,
    _gpio_drive,
    correntes_rails,
    solve,
)
from .netlist import Netlist

_TERMINAIS = ("a", "b", "k", "c", "e", "d", "g", "s")
R_CONTACTO = 0.05  # Ω: botão, interruptor ou contacto de relé fechado
MAX_ITER_RELES = 6  # um relé que fecha pode mudar a bobina de outro (cadeias de relés)


def _nets_de(el) -> list[str]:
    nets = [n for at in _TERMINAIS if isinstance(n := getattr(el, at, None), str) and n]
    inj = getattr(el, "inj", None)
    if inj is not None:  # opto: a luz do LED liga as duas metades no mesmo sistema
        nets += [inj[0].a, inj[0].k]
    return nets


@dataclass
class Solucao:
    """Uma fotografia DC da placa."""

    nets: dict[str, float | None]  # net -> V (None = flutuante)
    componentes: dict[str, dict]  # ref -> {"pinos": {num: V|None}, "i_a", "p_w", ...}
    rails: dict[str, float]  # rail -> V usado
    convergiu: bool = True
    reles: dict[str, bool] = field(default_factory=dict)  # relé -> fechado (COM–NO)
    i_rails: dict[str, float] = field(default_factory=dict)  # corrente que cada rail dá às peças simuladas (A)
    rth: dict[str, float] = field(default_factory=dict)  # net de GPIO -> resistência de Thévenin vista do pino (Ω)

    def tensao(self, net: str) -> float | None:
        return self.nets.get(net)

    def pino(self, ref: str, pino: str) -> float | None:
        return self.componentes.get(ref, {}).get("pinos", {}).get(pino)

    def potencia_total(self) -> float:
        return sum(c.get("p_w", 0.0) for c in self.componentes.values())

    def para_dict(self) -> dict:
        r = lambda x, n=4: None if x is None else round(x, n)
        return {
            "nets": {k: r(v) for k, v in sorted(self.nets.items())},
            "componentes": {
                ref: {k: ({p: r(v) for p, v in val.items()} if k == "pinos" else (r(val, 6) if isinstance(val, float) else val)) for k, val in c.items()}
                for ref, c in sorted(self.componentes.items())
            },
            "convergiu": self.convergiu,
            "reles": dict(sorted(self.reles.items())),
        }


def _rth(elementos, nos: list[str], fixos: dict[str, float], ctx: _Ctx, alvos: list[str]) -> dict[str, float]:
    """Resistência de Thévenin (Ω) vista de cada net de `alvos`, no ponto de funcionamento
    resolvido: a inversa da condutância incremental (jacobiano do Newton-Raphson). Uma net
    só ligada a um LED apagado vê megaohms; uma com pull-up de 10 kΩ, 10 kΩ."""
    idx = {n: i for i, n in enumerate(nos)}
    c = _Ctx(idx, fixos, [ctx.v(n) for n in nos])
    n = len(nos)
    F = [0.0] * n
    J = [[0.0] * n for _ in range(n)]
    for i in range(n):
        J[i][i] += GMIN
    for el in elementos:
        el.stamp(c, F, J)
    out = {}
    for a in alvos:
        e = [0.0] * n
        e[idx[a]] = 1.0
        x = _gauss([linha[:] for linha in J], e)
        out[a] = abs(x[idx[a]]) if x is not None else float("inf")
    return out


@dataclass
class _Ilha:
    nos: list[str]
    elementos: list
    gpios: list[int] = field(default_factory=list)  # GPIOs cuja net está nesta ilha


@dataclass
class PlacaDC:
    """O circuito da placa inteira, montado uma vez e resolvido a cada pedido."""

    nl: Netlist
    rails: dict[str, float]  # tensões nominais (árvore de alimentação)
    elementos: dict[str, list] = field(default_factory=dict)  # ref -> elementos
    gpio_net: dict[int, str] = field(default_factory=dict)
    drive: dict = field(default_factory=dict)
    mcu_ref: str = ""
    mcu_rail: str | None = None
    i_mcu: float = 0.0
    passa: dict[str, tuple[str, str, float]] = field(default_factory=dict)  # fusível/bobine entre dois rails: (a, b, R)
    reguladores: set[str] = field(default_factory=set)
    interruptores: dict[str, tuple[str, str]] = field(default_factory=dict)  # botão/interruptor: (net, net)
    contactos: dict[str, dict] = field(default_factory=dict)  # relé -> {"com", "no", "nc", "operar_v", "libertar_v"}
    reles: dict[str, bool] = field(default_factory=dict)  # estado atual de cada relé (fechado = COM–NO)
    _palpite: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)  # o ciclo e a janela resolvem ao mesmo tempo

    def __getstate__(self) -> dict:  # a janela copia o ambiente (deepcopy): o lock não se copia
        d = dict(self.__dict__)
        d.pop("_lock", None)
        return d

    def __setstate__(self, d: dict) -> None:
        self.__dict__.update(d)
        self._lock = threading.Lock()

    @classmethod
    def construir(cls, nl: Netlist, bib: Biblioteca, amb: Ambiente, rails: dict[str, float]) -> PlacaDC:
        placa = cls(nl, dict(rails))
        for comp in nl.components.values():
            if nao_montado(comp):
                continue
            r = bib.identificar(comp)
            if r is None:
                continue
            if r.tipo == "regulador":
                placa.reguladores.add(comp.ref)
            if r.tipo in ("botao", "interruptor"):
                nets = sorted({p.net for p in comp.pins.values() if p.net and not p.net.startswith("unconnected-")})
                if len(nets) == 2:
                    placa.interruptores[comp.ref] = (nets[0], nets[1])
                continue
            if r.tipo == "rele":
                e = r.peca.eletrico
                vnom = e.get("v_bobina_v", 5.0)
                cont = {k: p.net for k in ("com", "no", "nc") if (p := r.pino(k)) is not None and p.net}
                if "com" in cont and ("no" in cont or "nc" in cont):
                    placa.contactos[comp.ref] = {**cont, "operar_v": e.get("operar", 0.75) * vnom,
                                                 "libertar_v": e.get("libertar", 0.10) * vnom}
                    placa.reles[comp.ref] = False
            if r.tipo not in _SIMULA:
                continue
            els = _elements(comp, r, pior=False)
            if r.tipo in ("fusivel", "bobine", "resistencia") and len(els) == 1:
                el = els[0]
                if el.a in rails and el.b in rails:  # passa a alimentação: a corrente vem da energia
                    placa.passa[comp.ref] = (el.a, el.b, el.r)
                    continue
            if els:
                placa.elementos[comp.ref] = els
        if amb.mcu is not None:
            placa.mcu_ref = amb.mcu.ref
            mcu = nl.components.get(amb.mcu.ref)
            if mcu is not None:
                placa.gpio_net = {g: mcu.pins[num].net for num, g in amb.mcu.gpio_por_pino.items() if num in mcu.pins and mcu.pins[num].net}
                placa.drive = _gpio_drive(nl, bib, amb.mcu.ref)
        en = getattr(amb, "energia", None)
        if en is not None:
            placa.mcu_rail, placa.i_mcu = en.mcu_rail, en.i_mcu
        return placa

    # --- ilhas -------------------------------------------------------------------
    def _ilhas(self, fixos: dict[str, float], fontes: list[Source], extra: list | None = None) -> list[_Ilha]:
        pai: dict[str, str] = {}

        def raiz(x: str) -> str:
            while pai.setdefault(x, x) != x:
                pai[x] = pai[pai[x]]
                x = pai[x]
            return x

        todos = [el for els in self.elementos.values() for el in els] + fontes + list(extra or [])
        for el in todos:
            ns = [n for n in _nets_de(el) + ([el.net] if isinstance(el, Source) else []) if n not in fixos]
            for n in ns:
                raiz(n)
            for n in ns[1:]:
                pai[raiz(n)] = raiz(ns[0])
        grupos: dict[str, _Ilha] = {}
        for el in todos:
            ns = [n for n in _nets_de(el) + ([el.net] if isinstance(el, Source) else []) if n not in fixos]
            if not ns:
                continue  # só entre rails (ex.: LED entre +3V3 e GND, sem nós livres)
            ilha = grupos.setdefault(raiz(ns[0]), _Ilha([], []))
            ilha.elementos.append(el)
        for n in list(pai):
            if raiz(n) in grupos:
                grupos[raiz(n)].nos.append(n)
        return list(grupos.values())

    # --- resolver ----------------------------------------------------------------
    def _fechados(self, fechados: dict[str, bool]) -> list[Resistor]:
        """Os interruptores fechados (botões, interruptores, contactos dos relés) como resistências."""
        out = [Resistor(ref, a, b, R_CONTACTO) for ref, (a, b) in self.interruptores.items() if fechados.get(ref)]
        for ref, c in self.contactos.items():
            lado = "no" if self.reles.get(ref) else "nc"
            if lado in c:
                out.append(Resistor(f"{ref}:{lado}", c["com"], c[lado], R_CONTACTO))
        return out

    def _bobinas(self, comps: dict[str, dict]) -> bool:
        """Atualiza o estado dos relés pela tensão na bobina; True se algum mudou."""
        mudou = False
        for ref, c in self.contactos.items():
            v = abs(comps.get(ref, {}).get("i_a") or 0.0) * self._r_bobina(ref)
            antes = self.reles.get(ref, False)
            novo = v >= c["operar_v"] if not antes else v > c["libertar_v"]
            if novo != antes:
                self.reles[ref] = novo
                mudou = True
        return mudou

    def _r_bobina(self, ref: str) -> float:
        el = next((e for e in self.elementos.get(ref, []) if isinstance(e, Resistor)), None)
        return el.r if el is not None else 0.0

    def resolver(self, niveis: dict[int, str | int] | None = None, tensoes: dict[str, float] | None = None,
                 energia=None, fechados: dict[str, bool] | None = None,
                 externas: dict[str, tuple[float, float]] | None = None) -> Solucao:
        """`niveis`: GPIO -> "0", "1" ou "z" (o que faltar fica solto).
        `tensoes`: tensões dos rails neste instante (energia.Estado.tensoes); as que
        faltarem ficam as nominais. `energia`: o energia.Estado, para as correntes dos
        reguladores, fusíveis e do MCU. `fechados`: botão/interruptor -> premido/ligado.
        `externas`: o que está ligado aos conectores e impõe tensão (sinal, potenciómetro,
        botão externo premido): net -> (V, resistência da fonte em Ω).

        Os relés guardam o estado entre chamadas (histerese); quando um muda, a placa
        volta a resolver-se com os contactos novos."""
        with self._lock:
            sol = self._resolver(niveis, tensoes, energia, fechados or {}, externas or {})
            for _ in range(MAX_ITER_RELES):
                if not self._bobinas(sol.componentes):
                    break
                sol = self._resolver(niveis, tensoes, energia, fechados or {}, externas or {})
            sol.reles = dict(self.reles)
            return sol

    def _resolver(self, niveis, tensoes, energia, fechados: dict[str, bool], externas: dict) -> Solucao:
        niveis = {g: str(v) for g, v in (niveis or {}).items()}
        fixos = dict(self.rails)
        if tensoes:
            fixos.update({k: v for k, v in tensoes.items() if v is not None})
        v_io = self.drive.get("v", 3.3)
        if self.mcu_rail and self.mcu_rail in fixos:  # o pino a 1 dá a tensão da alimentação do MCU
            v_io = min(v_io, fixos[self.mcu_rail])
        fontes = [Source(f"GPIO{g}", net, v_io * (1 if niveis[g] == "1" else 0), self.drive.get("r", 25.0))
                  for g, net in sorted(self.gpio_net.items()) if niveis.get(g) in ("0", "1") and net not in fixos]
        nets: dict[str, float | None] = {}
        ok_total = True
        ctxs: list[_Ctx] = []
        contactos = self._fechados(fechados)
        de_fora = [Source(f"EXT:{net}", net, v, max(r, 1e-3)) for net, (v, r) in sorted(externas.items()) if net not in fixos]
        gpio_nets = set(self.gpio_net.values())
        rth: dict[str, float] = {}
        for ilha in self._ilhas(fixos, fontes, contactos + de_fora):
            tem_ancora = any(isinstance(el, Source) for el in ilha.elementos) or any(
                n in fixos for el in ilha.elementos for n in _nets_de(el))
            nos = sorted(ilha.nos)
            ctx, ok = solve(ilha.elementos, nos, fixos, {n: self._palpite.get(n, 0.0) for n in ilha.nos})
            ctxs.append(ctx)
            ok_total &= ok
            for n in ilha.nos:
                nets[n] = ctx.v(n) if tem_ancora else None
            alvos = [n for n in nos if n in gpio_nets]
            if alvos and tem_ancora:
                rth.update(_rth(ilha.elementos, nos, fixos, ctx, alvos))
        # Nets que só ligam a peças que não se simulam (condensadores, CIs, pinos de entrada).
        for comp in self.nl.components.values():
            for p in comp.pins.values():
                if p.net and p.net not in nets:
                    nets[p.net] = fixos.get(p.net)
        for n, v in fixos.items():
            nets[n] = v
        rth.update({n: 0.0 for n in gpio_nets if n in fixos})
        self._palpite.update({n: v for n, v in nets.items() if v is not None})
        ctx_global = _Ctx({}, {**{n: (v or 0.0) for n, v in nets.items()}}, [])
        comps = self._componentes(nets, ctx_global, fontes, energia)
        for el in contactos:  # corrente no botão/interruptor/contacto fechado
            ref = el.ref.split(":")[0]
            d = comps.setdefault(ref, {"pinos": {}})
            i = el.corrente(ctx_global)
            if ref in self.contactos:
                d["i_contacto_a"] = i
                d["p_w"] = d.get("p_w", 0.0) + i * i * el.r
            else:
                d.update(i_a=i, p_w=i * i * el.r)
        todos = [el for els in self.elementos.values() for el in els] + contactos
        i_rails = {n: i for n, i in correntes_rails(todos, ctx_global).items() if n in fixos}
        return Solucao(nets, comps, fixos, ok_total, i_rails=i_rails, rth=rth)

    def _componentes(self, nets, c: _Ctx, fontes: list[Source], energia) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for comp in self.nl.components.values():
            out[comp.ref] = {"pinos": {num: nets.get(p.net) if p.net else None for num, p in comp.pins.items()}}
        for ref, els in self.elementos.items():
            d = out.setdefault(ref, {"pinos": {}})
            p_w, i_a = 0.0, None
            for el in els:
                if isinstance(el, Resistor):
                    i = el.corrente(c)
                    p_w += i * i * el.r
                    i_a = i
                elif isinstance(el, Diode):
                    i = el.corrente(c)
                    p_w += max(i * (c.v(el.a) - c.v(el.k)), 0.0)
                    i_a = i if i_a is None else i_a
                elif isinstance(el, BJT):
                    ic, ib = el.correntes(c)
                    if el.inj is not None:  # a corrente que a luz põe no coletor (Ic = CTR·If)
                        ic += el.inj[1] / el.beta * max(el.inj[0].corrente(c), 0.0)
                    vce, vbe = c.v(el.c) - c.v(el.e), c.v(el.b) - c.v(el.e)
                    p_w += abs(ic * vce) + (abs(ib * vbe) if el.inj is None else 0.0)
                    nome = el.ref.split(":")[-1] if ":" in el.ref else None
                    if nome == "q":
                        d["ic_a"] = abs(ic)
                    else:
                        d.setdefault("unidades", {})[el.ref] = {"ic_a": abs(ic), "ib_a": abs(ib), "vce_v": abs(vce)}
                        if len(els) == 1:
                            d.update(ic_a=abs(ic), ib_a=abs(ib), vce_v=abs(vce))
                elif isinstance(el, Mosfet):
                    i = el.corrente(c)
                    p_w += abs(i * (c.v(el.d) - c.v(el.s)))
                    d["id_a"] = abs(i)
            if i_a is not None:
                d["i_a"] = i_a
            d["p_w"] = p_w
        # Fusíveis e bobines que passam a alimentação: a corrente é a do rail a jusante.
        totais = getattr(energia, "totais", None) or {}
        for ref, (a, b, r) in self.passa.items():
            i = max(totais.get(a, 0.0), totais.get(b, 0.0)) if totais else 0.0
            out.setdefault(ref, {"pinos": {}}).update(i_a=i, p_w=i * i * r)
        regs = getattr(energia, "reguladores", None) or {}
        for ref in self.reguladores:
            if ref in regs:
                g = regs[ref]
                out.setdefault(ref, {"pinos": {}}).update(i_a=g["corrente_ma"] / 1000, p_w=g["potencia_w"])
        if self.mcu_ref:
            d = out.setdefault(self.mcu_ref, {"pinos": {}})
            v = c.v(self.mcu_rail) if self.mcu_rail else 0.0
            i_pinos = sum(max(f.corrente(c), 0.0) for f in fontes)
            i_mcu = self.i_mcu if not getattr(energia, "brownout", False) else 0.0
            # O chip dissipa o seu consumo; a corrente que os pinos dão às cargas só a queda no driver.
            d.update(i_a=i_mcu, p_w=v * i_mcu + sum(f.corrente(c) ** 2 * f.r for f in fontes), i_pinos_a=i_pinos)
            d["gpios"] = {f.ref: {"i_a": f.corrente(c), "v": c.v(f.net)} for f in fontes}
        return out


def construir(nl: Netlist, bib: Biblioteca, amb: Ambiente, rails: dict[str, float]) -> PlacaDC:
    return PlacaDC.construir(nl, bib, amb, rails)
