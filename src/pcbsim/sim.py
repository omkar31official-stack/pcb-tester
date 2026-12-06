"""Orquestrador da simulação: liga o MCU emulado aos modelos de periféricos.

Não chama a IA. Lê o ambiente (MCU + periféricos) e corre.

Há dois relógios:

- por passos (com o relógio do patch do pcbsim no QEMU): o QEMU para sozinho no fim
  de cada passo de tempo virtual (ex.: 1 ms); só então andam os modelos de fora do
  chip (sistema de tração, nó CAN, energia, ecrã) e entram as mudanças das entradas.
  O firmware e os modelos usam o mesmo relógio, por isso o resultado não depende da
  carga do Mac; com `icount` é mesmo igual em todas as corridas;
- tempo real (QEMU sem o relógio, ou `passo_s=None`): o QEMU corre sem parar e os
  modelos andam em threads pelo relógio do Mac.
"""

from __future__ import annotations

import heapq
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import osciloscopio
from .board import Ambiente, Periferico
from .qemu import GpioState, GpioTracker, QemuError, QemuRunner, adc_gpio

# Entradas do MCU pelo circuito: o nível que o pino lê sai da tensão na net, com os limiares
# do CMOS (VIL/VIH em fração da alimentação do pino) e histerese entre eles. Só conta quando o
# circuito impõe a tensão (Thévenin abaixo de R_IMPOE): acima disso ganha o pull interno.
VIL_FRACAO, VIH_FRACAO = 0.25, 0.75
R_IMPOE_OHM = 100e3
CIRCUITO_MIN_S = 0.005  # com as saídas a mudar, o circuito resolve-se no máximo a cada 5 ms (virtuais)
R_FONTE_EXTERNA_OHM = 100.0  # sinal, potenciómetro ou fonte num conector
COSIM_SEM_PEDIDO_S = 3.0  # a co-simulação com o ngspice para se a janela deixar de pedir canais analógicos
R_BOTAO_EXTERNO_OHM = 1.0  # botão externo premido: curto ao nível ativo
I_VISIVEL_A = 5e-4  # corrente a partir da qual um LED se vê aceso (como em eletrico.apply)

TEXTOS = {
    "led": ("aceso", "apagado"),
    "rele": ("ligado", "desligado"),
    "carga": ("COM–NO fechado", "COM–NC fechado"),
    "sinal": ("nível alto", "nível baixo"),
}


@dataclass
class OutputModel:
    """Periférico comandado por um GPIO: LED, relé, carga num relé, sinal digital."""

    p: Periferico
    ativo: bool = False
    transicoes: int = 0

    def update(self, gpio: GpioState) -> bool:
        level = gpio.level(self.p.gpio)
        driven = gpio.is_output(self.p.gpio)
        if self.p.ativo == "circuito":  # decidido pela solução DC em cada passo (`circuito`)
            return False
        if self.p.ativo in ("sempre", "nunca"):  # decidido pelo modelo elétrico
            on = self.p.ativo == "sempre"
        elif self.p.tipo == "sinal":
            on = driven and level == 1
        else:
            on = driven and (level == 1 if self.p.ativo == "alto" else level == 0)
        if on != self.ativo:
            self.ativo = on
            self.transicoes += 1
            return True
        return False

    def circuito(self, sol) -> bool:
        """Placa sem MCU: aceso/fechado pelo que o circuito dá (dc.Solucao); True se mudou."""
        if self.p.ativo != "circuito":
            return False
        c = sol.componentes.get(self.p.ref, {})
        if self.p.tipo == "rele":
            on = bool(sol.reles.get(self.p.ref))
            self.p.detalhes["eletrico"] = {"i_bobina_ma": round(abs(c.get("i_a") or 0.0) * 1000, 2)}
        else:
            i = c.get("i_a") or 0.0
            on = i >= float(self.p.detalhes.get("i_visivel_a", I_VISIVEL_A))
            self.p.detalhes["eletrico"] = {"i_ma": round(i * 1000, 2)}
        if on != self.ativo:
            self.ativo = on
            self.transicoes += 1
            return True
        return False

    def alimentado(self, tensoes: dict[str, float]) -> bool:
        """LED de alimentação (sem GPIO): aceso só com tensão no rail que o alimenta.

        Recebe as tensões dos rails (energia.Estado.tensoes); True se o estado mudou.
        """
        el = self.p.detalhes.get("eletrico") or {}
        if self.p.gpio >= 0 or self.p.tipo != "led" or self.p.ativo == "nunca" or not el.get("rail"):
            return False
        v = tensoes.get(el["rail"])
        if v is None:  # rail que o modelo de energia não segue: fica como está
            return False
        on = el.get("v_min") is not None and v >= el["v_min"]
        if on != self.ativo:
            self.ativo = on
            self.transicoes += 1
            return True
        return False

    def card(self) -> dict:
        on_txt, off_txt = TEXTOS.get(self.p.tipo, ("ligado", "desligado"))
        avaria = self.p.detalhes.get("avaria", "")
        return {
            "tipo": self.p.tipo,
            "ref": self.p.ref,
            "gpio": self.p.gpio,
            "local": self.p.local,
            "conector": self.p.conector,
            "detalhes": self.p.detalhes,
            "cor": self.p.detalhes.get("cor", "vermelho"),
            "aceso": self.ativo,
            "transicoes": self.transicoes,
            "texto": "não funciona" if avaria else (on_txt if self.ativo else off_txt),
            "avaria": avaria,
            "modo": self.p.ativo,
            "eletrico": self.p.detalhes.get("eletrico"),
        }


@dataclass
class SupplyModel:
    """Fonte ou bateria externa ligada a um conector."""

    p: Periferico
    ligada: bool = True
    energia: dict = field(default_factory=dict)  # tensão, corrente, carga (energia.Estado.fontes[ref])
    reguladores: list = field(default_factory=list)

    def update(self, gpio: GpioState) -> bool:
        return False

    def card(self) -> dict:
        v = self.p.detalhes.get("tensao_v")
        e = self.energia
        if e:
            texto = f"{e['tensao']:.2f} V · {e['corrente_ma']:.0f} mA"
            if e.get("carga_pct") is not None:
                texto += f" · {e['carga_pct']:.0f} %"
            texto = texto.replace(".", ",")
        else:
            texto = f"{v:.1f} V".replace(".", ",") if v is not None else "ligada"
        return {
            "energia": e,
            "reguladores": self.reguladores,
            "tipo": self.p.tipo,
            "ref": self.p.ref,
            "gpio": -1,
            "local": self.p.local,
            "conector": self.p.conector,
            "detalhes": self.p.detalhes,
            "aceso": self.ligada,
            "texto": texto,
        }


@dataclass
class InputModel:
    """Botão, interruptor ou sinal de entrada (na placa ou ligado a um conector).

    O estado muda na janela e chega ao firmware pelo registo GPIO_IN quando o QEMU
    tem o patch do pcbsim (`pcbsim instalar-qemu --compilar`). O botão de reset
    (pino EN) reinicia o chip.
    """

    p: Periferico
    transicoes: int = 0

    def __post_init__(self):
        d = self.p.detalhes
        self.ativo = bool(d.get("premido")) if self.p.tipo != "entrada" else bool(d.get("nivel"))
        self.tensao = float(d.get("tensao_v", 0.0))  # só para "analogico"

    @property
    def analogico(self) -> bool:
        return self.p.tipo == "analogico"

    def update(self, gpio: GpioState) -> bool:
        return False

    def set(self, valor) -> bool:
        if self.analogico:
            v = max(0.0, min(float(valor), float(self.p.detalhes.get("tensao_max_v", 3.3))))
            if abs(v - self.tensao) < 1e-4:
                return False
            self.tensao = v
            self.p.detalhes["tensao_v"] = round(v, 4)
            self.transicoes += 1
            return True
        if bool(valor) == self.ativo:
            return False
        self.ativo = bool(valor)
        self.transicoes += 1
        if self.p.tipo == "entrada":
            self.p.detalhes["nivel"] = int(self.ativo)
        else:
            self.p.detalhes["premido"] = self.ativo
        return True

    def nivel(self) -> int:
        """Nível no pino do MCU (um botão ativo a nível baixo puxa o pino a 0)."""
        if self.p.tipo == "entrada":
            return int(self.ativo)
        return int(self.ativo) if self.p.ativo == "alto" else int(not self.ativo)

    firmware: bool = False  # o firmware vê esta entrada?

    def card(self) -> dict:
        if self.analogico:
            texto = f"{self.tensao:.2f} V".replace(".", ",")
        elif self.p.tipo == "reset":
            texto = "premido: chip em reset" if self.ativo else "solto"
        elif self.p.tipo == "entrada":
            texto = "nível alto" if self.ativo else "nível baixo"
        elif self.p.tipo == "interruptor":
            texto = "ligado" if self.ativo else "desligado"
        else:
            texto = "premido" if self.ativo else "solto"
        return {
            "tipo": self.p.tipo,
            "ref": self.p.ref,
            "gpio": self.p.gpio,
            "local": self.p.local,
            "conector": self.p.conector,
            "detalhes": self.p.detalhes,
            "aceso": self.ativo,
            "transicoes": self.transicoes,
            "texto": texto if self.p.gpio < 0 or self.analogico else f"{texto} · pino a {self.nivel()}",
            "tensao": self.tensao if self.analogico else None,
            "tensao_max": float(self.p.detalhes.get("tensao_max_v", 3.3)) if self.analogico else None,
            "modo": self.p.ativo,
            "entrada": True,
            "firmware": self.firmware,
            "cor": "vermelho",
        }


@dataclass
class I2cModel:
    """Ecrã OLED ou sensor ligado ao I2C (respondem no firmware pelo QEMU do pcbsim)."""

    p: Periferico
    firmware: bool = False
    estado: dict = field(default_factory=dict)  # ecrã: ligado, invertido, contraste...
    imagem: str = ""  # ecrã: 1024 bytes em hexadecimal (8 páginas x 128 colunas)
    transicoes: int = 0

    def update(self, gpio: GpioState) -> bool:
        return False

    @property
    def ativo(self) -> bool:
        return not self.p.detalhes.get("avaria")

    def set(self, valor) -> bool:
        """Sensor: novo valor medido ({"temperatura_c": .., "humidade": ..})."""
        if self.p.tipo != "sensor" or not isinstance(valor, dict):
            return False
        d, mudou = self.p.detalhes, False
        for k, lim in (("temperatura_c", (-40.0, 125.0)), ("humidade", (0.0, 100.0))):
            if valor.get(k) is not None:
                v = max(lim[0], min(lim[1], float(valor[k])))
                if abs(v - float(d.get(k, 0))) > 1e-6:
                    d[k] = round(v, 3)
                    mudou = True
        self.transicoes += mudou
        return mudou

    def card(self) -> dict:
        d = self.p.detalhes
        avaria = d.get("avaria", "")
        if self.p.tipo == "sensor":
            texto = f"{float(d.get('temperatura_c', 0)):.1f} °C · {float(d.get('humidade', 0)):.0f} %".replace(".", ",")
        else:
            texto = "desligado" if not self.estado.get("ligado") else "ligado"
        return {
            "tipo": self.p.tipo,
            "ref": self.p.ref,
            "gpio": self.p.gpio,
            "local": self.p.local,
            "conector": self.p.conector,
            "detalhes": d,
            "aceso": bool(self.estado.get("ligado")) if self.p.tipo == "ecra" else True,
            "transicoes": self.transicoes,
            "texto": "não responde" if avaria else texto,
            "avaria": avaria,
            "firmware": self.firmware,
            "estado": self.estado,
            "imagem": self.imagem,
            "i2c": True,
        }


def ecra_pixeis(imagem_hex: str, estado: dict | None = None) -> list[list[int]]:
    """Imagem do SSD1306 (páginas de 8 linhas) -> 64 linhas x 128 colunas de 0/1, como se vê no vidro.

    Os módulos habituais montam o vidro de forma que, com remapeamento de segmentos
    (A1) e varrimento invertido (C8), o píxel (0,0) da RAM fica em cima à esquerda; é
    o que as bibliotecas (Adafruit, U8g2) enviam. Sem eles, a imagem sai espelhada.
    """
    estado = estado or {}
    ram = bytes.fromhex(imagem_hex) if imagem_hex else bytes(1024)
    inv, tudo, ini = estado.get("invertido", 0), estado.get("tudo_aceso", 0), estado.get("linha_ini", 0)
    vx, vy = estado.get("virado_x", 1), estado.get("virado_y", 1)
    linhas = []
    for y in range(64):
        ry = (y + ini) % 64
        pg, bit = divmod(ry, 8)
        lin = [(1 if tudo else (ram[pg * 128 + x] >> bit) & 1) ^ inv for x in range(128)]
        linhas.append(lin if vx else lin[::-1])
    return linhas if vy else linhas[::-1]


def ecra_texto(imagem_hex: str, estado: dict | None = None) -> str:
    """O ecrã em texto (2 linhas de píxeis por carácter), para o terminal."""
    if estado and not estado.get("ligado"):
        return "(ecrã desligado)"
    px = ecra_pixeis(imagem_hex, estado)
    car = {(0, 0): " ", (1, 0): "▀", (0, 1): "▄", (1, 1): "█"}
    return "\n".join("".join(car[(a, b)] for a, b in zip(px[y], px[y + 1])).rstrip() for y in range(0, 64, 2))


@dataclass
class AdcIsoladoModel:
    """ADC isolado na placa (AMC131M03 no GP-SPI2 do ESP32-S3): mede as tensões do sistema de tração."""

    p: Periferico
    firmware: bool = False
    tensoes: dict = field(default_factory=dict)  # canal -> V na entrada do divisor (lado do conector)
    transicoes: int = 0
    _mostradas: dict = field(default_factory=dict)

    def update(self, gpio: GpioState) -> bool:
        return False

    def ain_uv(self) -> list[float]:
        out = [0.0, 0.0, 0.0]
        for c in self.p.detalhes.get("canais", []):
            out[c["canal"]] = self.tensoes.get(c["canal"], 0.0) * c["ganho"] * 1e6
        return out

    def card(self) -> dict:
        partes = [f"CH{c['canal']} {self.tensoes.get(c['canal'], 0.0):.1f} V".replace(".", ",") for c in self.p.detalhes.get("canais", [])]
        return {
            "tipo": self.p.tipo, "ref": self.p.ref, "gpio": self.p.detalhes.get("drdy", -1), "local": self.p.local,
            "conector": "", "detalhes": self.p.detalhes, "aceso": self.firmware, "transicoes": self.transicoes,
            "texto": " · ".join(partes) if self.firmware else "não responde (QEMU sem o ADC isolado)",
            "firmware": self.firmware,
        }


@dataclass
class CanModel:
    """Nó CAN externo: mensagens periódicas para o firmware e as que o firmware envia."""

    p: Periferico
    firmware: bool = False
    ultimas: dict = field(default_factory=dict)  # id -> (t_ms, dados em hex, quantas)
    transicoes: int = 0

    def update(self, gpio: GpioState) -> bool:
        return False

    @property
    def periodicos(self) -> list[str]:
        return list(self.p.detalhes.get("periodicos", []))

    def set(self, valor) -> bool:
        """"100#01": muda os dados da mensagem periódica com esse ID (ou junta-a, a 100 ms);
        "100#01@50": com período; lista: substitui todas."""
        if isinstance(valor, list):
            novos = [str(v) for v in valor]
        else:
            txt = str(valor).strip()
            ident, _, resto = txt.partition("#")
            dados, _, per = resto.partition("@")
            novos, achou = [], False
            for v in self.periodicos:
                i2, _, r2 = v.partition("#")
                d2, _, p2 = r2.partition("@")
                if i2.lower() == ident.lower():
                    novos.append(f"{ident}#{dados}@{per or p2}")
                    achou = True
                else:
                    novos.append(v)
            if not achou:
                novos.append(f"{ident}#{dados}@{per or 100}")
        if novos == self.periodicos:
            return False
        self.p.detalhes["periodicos"] = novos
        self.transicoes += 1
        return True

    def recebidas(self, frames) -> bool:
        mudou = False
        for t, ident, dados in frames:
            antes = self.ultimas.get(ident)
            self.ultimas[ident] = (t, dados, (antes[2] if antes else 0) + 1)
            mudou = mudou or antes is None or antes[1] != dados
        return mudou

    def card(self) -> dict:
        rx = " · ".join(f"{i}#{d}" for i, (t, d, n) in sorted(self.ultimas.items()))
        return {
            "tipo": self.p.tipo, "ref": self.p.ref, "gpio": -1, "local": self.p.local, "conector": self.p.conector,
            "detalhes": self.p.detalhes, "aceso": self.firmware, "transicoes": self.transicoes,
            "texto": f"envia {', '.join(self.periodicos) or 'nada'}; recebe {rx or 'nada'}",
            "recebidas": {i: {"t_ms": t, "dados": d, "n": n} for i, (t, d, n) in self.ultimas.items()},
            "firmware": self.firmware,
        }


@dataclass
class TracaoModel:
    """Sistema de tração fora da placa (precarga.SistemaTracao)."""

    p: Periferico
    sistema: object = None
    transicoes: int = 0
    _ultimo: tuple = ()

    def __post_init__(self):
        from .precarga import sistema_de

        self.sistema = sistema_de(self.p.detalhes)

    def update(self, gpio: GpioState) -> bool:
        return False

    def set(self, valor) -> bool:
        """"acumulador_v=400", "f2_aberto=1", "colados=pre,air_mais", ou um dict."""
        from .precarga import PARAMS_NUM, aplicar_falhas

        if isinstance(valor, str):
            k, _, v = valor.partition("=")
            valor = {k.strip(): v.strip()}
        d = self.p.detalhes
        for k, v in valor.items():
            if k in PARAMS_NUM:
                d[k] = float(str(v).replace(",", "."))
                setattr(self.sistema, k, d[k])
            elif k in ("colados", "nao_fecham", "aux_partidos"):
                d[k] = [x for x in (v.split(",") if isinstance(v, str) else v) if x]
            elif k == "f2_aberto":
                d[k] = str(v).lower() not in ("0", "false", "nao", "não", "")
        aplicar_falhas(self.sistema, d)
        self.transicoes += 1
        return True

    def estado(self) -> tuple:
        s = self.sistema
        pct = round(100 * s.v_veiculo() / s.acumulador_v) if s.acumulador_v > 0 else 0
        return tuple(r.fechado for r in s.reles.values()) + (pct // 5,)

    def card(self) -> dict:
        s = self.sistema
        reles = ", ".join(f"{n.replace('_mais', '+').replace('_menos', '−').replace('air', 'AIR')} {'fechado' if r.fechado else 'aberto'}" for n, r in s.reles.items())
        pct = 100 * s.v_veiculo() / s.acumulador_v if s.acumulador_v > 0 else 0
        texto = f"acumulador {s.acumulador_v:.0f} V · veículo {s.v_veiculo():.0f} V ({pct:.0f} %) · {reles}".replace(".", ",")
        return {
            "tipo": self.p.tipo, "ref": self.p.ref, "gpio": -1, "local": self.p.local, "conector": self.p.conector,
            "detalhes": self.p.detalhes, "aceso": any(r.fechado for r in s.reles.values()), "transicoes": self.transicoes,
            "texto": texto, "v_acumulador": s.acumulador_v, "v_veiculo": round(s.v_veiculo(), 2),
            "reles": {n: r.fechado for n, r in s.reles.items()},
        }


ENTRADAS = ("botao", "interruptor", "entrada", "reset", "analogico")
I2C = ("ecra", "sensor")


def make_model(p: Periferico):
    if p.tipo in I2C:
        return I2cModel(p)
    if p.tipo == "adc_isolado":
        return AdcIsoladoModel(p)
    if p.tipo == "can":
        return CanModel(p)
    if p.tipo == "pre_carga":
        return TracaoModel(p)
    if p.tipo in ENTRADAS:
        return InputModel(p)
    if p.detalhes.get("avaria"):  # existe no esquemático, mas o cobre da PCB não o liga
        return OutputModel(p)
    if p.tipo in ("fonte", "bateria"):
        return SupplyModel(p)
    if p.ativo == "circuito":  # placa sem MCU: o estado vem da solução DC
        return OutputModel(p)
    if p.gpio < 0:  # ex.: LED de alimentação, aceso enquanto a placa tem energia
        return OutputModel(p, ativo=p.ativo != "nunca")
    return OutputModel(p, ativo=p.ativo == "sempre")


@dataclass
class Evento:
    t: float
    tipo: str  # "serie" | "periferico" | "sistema"
    dados: dict


@dataclass
class Simulacao:
    ambiente: Ambiente
    flash_image: Path
    qemu: str | None = None
    listeners: list[Callable[[Evento], None]] = field(default_factory=list)
    placa: dict | None = None  # geometria da PCB (kicad_pcb.parse_pcb) para a vista 3D
    nome: str = ""
    passo_s: float | None = None  # passo do relógio do pcbsim (s); None = tempo real
    icount: bool = False  # com o relógio: -icount, o mesmo resultado em todas as corridas
    ritmo_real: bool = False  # por passos: não andar mais depressa do que o relógio do Mac

    def __post_init__(self):
        if self.passo_s is not None and not self.passo_s > 0:  # um passo ≤ 0 nunca faz andar o tempo
            raise ValueError(f"o passo do relógio tem de ser positivo (deu {self.passo_s * 1000:g} ms)")
        self.models = [make_model(p) for p in self.ambiente.perifericos]
        if self.ambiente.alimentacao:  # placa sem energia: nada na placa acende
            for m in self.models:
                if isinstance(m, OutputModel):
                    m.ativo = False
        self.serial: list[str] = []
        self._lock = threading.Lock()
        self.osc = osciloscopio.Registo()  # flancos de cada GPIO, para o osciloscópio
        self.energia = None  # último energia.Estado
        self._brownout = False
        self.houve_brownout = False
        familia = self.ambiente.mcu.familia if self.ambiente.mcu else "esp32"
        self.runner = self._criar_runner(familia)
        if self.passo_s is not None or self.ambiente.mcu is not None:  # sem MCU: o passo do _SemFirmware
            self.runner.passo_s = self.passo_s
        self.runner.icount = self.icount
        self._t_extra = 0.0  # tempo passado com o chip em reset (o QEMU parado, o resto não)
        self._agenda: list[tuple[float, int, str, object]] = []  # (t, ordem, ref, valor)
        self._n_agenda = 0
        self.erro: str = ""  # porque é que a simulação parou antes do tempo, se parou
        self._pendentes: list[Callable[[], object]] = []  # pedidos da janela, para o fim do passo
        self._ciclo_thread: threading.Thread | None = None
        self._iniciada = False
        self._parar = False
        self._circuito_sujo = True  # uma entrada do circuito mudou: resolver no fim do passo
        self._i_circuito: dict[str, float] = {}  # sem MCU: corrente de cada rail pela solução DC
        self._nivel_circ: dict[int, int] = {}  # GPIO de entrada -> nível que o circuito impõe
        self._v_circ: dict[int, float] = {}  # GPIO com ADC -> tensão que o circuito põe no pino
        self._enviados: dict[int, int] | None = None  # últimos níveis mandados ao QEMU
        self._sem_efeito: set[int] = set()  # GPIO de um botão da placa premido que não chega ao pino (pista em falta)
        # Co-simulação com o ngspice (osciloscópio analógico): só enquanto a janela a pede.
        self.cosim = None  # cosim.CoSim a correr
        self._cosim_t0 = 0.0  # tempo da simulação em que começou
        self._cosim_quer: set[str] = set()  # nets pedidas
        self._cosim_pedido = 0.0  # quando foi o último pedido (relógio do Mac)
        self._cosim_erro = ""
        # Com True, o ngspice calcula o passo k no fio dele enquanto o QEMU corre o passo k+1
        # (dois núcleos): mais rápido, mas as tensões do circuito chegam ao firmware um passo
        # do relógio mais tarde. Desligado por omissão para não perder precisão (`--spice-paralelo`).
        self.cosim_paralelo = False
        self._cosim_lancado = False
        self._ultima_sol = None  # última dc.Solucao (a resistência de Thévenin de cada entrada)
        # Tempo real (s) gasto em cada parte do ciclo por passos (`pcbsim simular --perfil`).
        self.perfil = {"qemu": 0.0, "modelos": 0.0, "cosim": 0.0, "passos": 0}
        self._cache_tracao: dict | None = None
        self.perfil_python = False  # `--perfil-python`: o ciclo corre com o cProfile
        self.perfil_stats = None  # cProfile.Profile do ciclo, no fim

    def _criar_runner(self, familia: str):
        if self.ambiente.mcu is None:  # placa sem MCU: só o circuito, com o relógio do pcbsim
            return _SemFirmware()
        from . import renode

        if renode.e_stm32(familia):  # STM32: o Renode, com o ELF (flash_image é o ELF)
            gpios = sorted(set(self.ambiente.mcu.gpio_por_pino.values()))
            return renode.RenodeRunner(self.flash_image, familia, gpios, on_serial=self._on_serial, on_gpio=self._on_gpio,
                                       relogio_hz=getattr(self, "relogio_hz", None))
        return QemuRunner(self.flash_image, qemu=self.qemu, on_serial=self._on_serial, on_gpio=self._on_gpio, familia=familia)

    # --- eventos ---------------------------------------------------------
    def tempo(self) -> float:
        """Tempo da simulação (s): o virtual do QEMU no modo por passos, senão o do Mac."""
        if getattr(self.runner, "passos", False):
            return self.runner.t_virtual + self._t_extra
        return self.runner.elapsed()

    def _emit(self, tipo: str, dados: dict) -> None:
        ev = Evento(round(self.tempo(), 3), tipo, dados)
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:  # um ouvinte com erro não pode parar a simulação
                pass

    def _on_serial(self, line: str) -> None:
        self.osc.uart((line + "\n").encode("utf-8", "replace"), self.tempo())
        with self._lock:
            self.serial = (self.serial + [line])[-500:]
        self._emit("serie", {"linha": line})

    def _on_gpio(self, state: GpioState, gpio: int, level: int) -> None:
        if self.ambiente.alimentacao:
            return
        self.osc.registar(osciloscopio.gpio(gpio), level if state.is_output(gpio) else None, self.tempo())
        if state.is_output(gpio):
            self._circuito_sujo = True  # uma saída mudou: as entradas que dela dependem também
        for m in self.models:
            if m.p.gpio == gpio and m.update(state):
                self._emit("periferico", m.card())

    # --- controlo --------------------------------------------------------
    def start(self) -> None:
        if self.ambiente.alimentacao:
            # Na placa real o MCU não arrancava: não há firmware a correr.
            self._emit("sistema", {"estado": "sem alimentação", "motivo": self.ambiente.alimentacao})
            return
        self.passo_circuito()  # o que o circuito impõe às entradas já no arranque
        self.runner.niveis_iniciais = self._enviados = self._niveis()
        for g, n in self.runner.niveis_iniciais.items():
            self.osc.registar(osciloscopio.gpio(g), n, 0.0)
        self.runner.adc_inicial = self._tensoes()
        self.runner.i2c_inicial = self._i2c()
        self._passo_tracao(0.0, aplicar=False)
        self.runner.amc_inicial = self._amc()
        self.runner.can_inicial = self._can()
        self.runner.start()
        self._iniciada = True
        self._marcar_entradas()
        self._emit("sistema", {"estado": "a correr", "entradas_firmware": self.runner.entradas, "relogio": self.relogio()})
        en = getattr(self.ambiente, "energia", None)
        if en is not None and en.fontes:
            try:  # sem tensão logo no arranque: o chip fica em reset antes de o firmware andar
                self.passo_energia(0)
            except Exception:  # noqa: BLE001 — a energia é informativa: nunca para a simulação
                pass
        self.passo_circuito()
        if self.runner.passos:
            self._ciclo_thread = threading.Thread(target=self._ciclo, daemon=True)
            self._ciclo_thread.start()
        else:
            with self._lock:
                agenda, self._agenda = self._agenda, []
            for t, _, ref, valor in agenda:
                self._agendar_real(t, ref, valor)
            if any(isinstance(m, (TracaoModel, AdcIsoladoModel)) for m in self.models):
                threading.Thread(target=self._ver_tracao, daemon=True).start()
            if any(isinstance(m, CanModel) for m in self.models) and self.runner.can:
                threading.Thread(target=self._ver_can, daemon=True).start()
            if any(isinstance(m, I2cModel) and m.p.tipo == "ecra" for m in self.models) and self.runner.i2c:
                threading.Thread(target=self._ver_ecra, daemon=True).start()
            if getattr(self.ambiente, "energia", None) is not None and self.ambiente.energia.fontes:
                threading.Thread(target=self._ver_energia, daemon=True).start()

    def relogio(self) -> str:
        """Como anda o tempo nesta simulação, para mostrar."""
        if self.runner.passos:
            ms = f"{(self.runner.passo_s or 0) * 1000:g}".replace(".", ",")
            if self.ambiente.mcu is None:
                return f"só o circuito, passos de {ms} ms"
            return f"passos de {ms} ms" + (", igual em todas as corridas (icount)" if self.runner.icount else "")
        return "tempo real"

    # --- modo por passos -------------------------------------------------
    def _ciclo(self) -> None:
        """O firmware corre um passo e para; só então andam os modelos de fora do chip
        e entram as mudanças das entradas. Tudo no tempo virtual do QEMU."""
        r = self.runner
        passo = r.passo_s or 0.001
        inicio_real = time.monotonic()
        pf = self.perfil
        tem_tracao = any(isinstance(m, (TracaoModel, AdcIsoladoModel)) for m in self.models)
        tem_can = any(isinstance(m, CanModel) for m in self.models)
        prof = None
        if self.perfil_python:
            import cProfile

            prof = self.perfil_stats = cProfile.Profile()
            prof.enable()
        try:
            self._ciclo_passos(r, passo, pf, tem_tracao, tem_can, inicio_real)
        finally:
            if prof is not None:
                prof.disable()

    def _ciclo_passos(self, r, passo, pf, tem_tracao, tem_can, inicio_real) -> None:
        prox_can = prox_ecra = 0.0
        t_energia = 0.0
        t_circuito = -1.0
        versao_ecra = -1
        while not self._parar and r.running():
            t_ini = time.perf_counter()
            antes = self.tempo()
            if r.em_reset:
                time.sleep(passo)  # o chip está parado, mas lá fora o tempo continua
                self._t_extra += passo
            else:
                try:
                    ok = r.avancar()
                except (OSError, QemuError):  # o QEMU fechou (fim da simulação)
                    break
                if not ok:
                    if r.running() and not self._parar:
                        self.erro = "o QEMU não parou no fim de um passo do relógio; a simulação foi interrompida"
                        self._emit("sistema", {"estado": "parado", "motivo": self.erro})
                        r.stop()
                    break
            agora = self.tempo()
            t_qemu = time.perf_counter()
            pf["qemu"] += t_qemu - t_ini
            t_cosim = 0.0
            try:
                self._aplicar_pendentes(agora)
                if tem_tracao:
                    self._passo_tracao(agora - antes)
                if r.can and agora >= prox_can and tem_can:
                    prox_can = agora + 0.1
                    self._ler_can()
                if r.i2c and agora >= prox_ecra:
                    prox_ecra = agora + 1 / 15
                    versao_ecra = self._ler_ecra(versao_ecra)
                if agora - t_energia >= 0.25:
                    if getattr(self.ambiente, "energia", None) is not None and self.ambiente.energia.fontes:
                        antes_v = dict(self.energia.tensoes) if self.energia is not None else None
                        self.passo_energia(agora - t_energia)
                        # Com as tensões dos rails iguais (fonte fixa, as mesmas saídas), a solução
                        # DC dava o mesmo: só se resolve outra vez se mudaram (ou já estava sujo).
                        if self.energia is None or dict(self.energia.tensoes) != antes_v:
                            self._circuito_sujo = True
                    else:
                        self._circuito_sujo = True
                    t_energia = agora
                # Saídas a mudar: o circuito resolve-se no máximo a cada CIRCUITO_MIN_S (cada
                # solução DC custa milissegundos); uma entrada mudada (_entrada) resolve-se já.
                if self._circuito_sujo and agora - t_circuito >= CIRCUITO_MIN_S - 1e-9:
                    t_circuito = agora
                    self.passo_circuito()
                if self._cosim_quer or self.cosim is not None:
                    t_c = time.perf_counter()
                    self._passo_cosim(agora)
                    t_cosim = time.perf_counter() - t_c
            except Exception:  # noqa: BLE001 — o QEMU a fechar; um modelo não pode parar a simulação
                if not r.running():
                    break
            pf["modelos"] += time.perf_counter() - t_qemu - t_cosim
            pf["cosim"] += t_cosim
            pf["passos"] += 1
            if self.ritmo_real:  # com icount o firmware pode andar mais depressa do que o Mac
                adiantado = agora - (time.monotonic() - inicio_real)
                if adiantado > 0.002:
                    time.sleep(adiantado)

    def _aplicar_pendentes(self, agora: float) -> None:
        with self._lock:
            pendentes, self._pendentes = self._pendentes, []
            devidas = []
            while self._agenda and self._agenda[0][0] <= agora + 1e-9:
                devidas.append(heapq.heappop(self._agenda))
        for acao in pendentes:
            acao()
        for _, _, ref, valor in devidas:
            self._entrada(ref, valor)

    def _no_ciclo(self) -> bool:
        """True se é a thread do modo por passos (ou se não há modo por passos)."""
        return not getattr(self.runner, "passos", False) or threading.current_thread() is self._ciclo_thread

    def agendar(self, t: float, ref: str, valor) -> None:
        """Muda uma entrada aos `t` segundos de simulação (`--entrada REF=valor@t`).

        Pode chamar-se antes de start(): no modo por passos entra no fim do passo em que
        o tempo virtual chega a `t`, por isso a mesma corrida dá sempre o mesmo resultado.
        """
        if self._iniciada and not self.runner.passos:
            self._agendar_real(t, ref, valor)
            return
        with self._lock:
            self._n_agenda += 1
            heapq.heappush(self._agenda, (float(t), self._n_agenda, ref, valor))

    def _agendar_real(self, t: float, ref: str, valor) -> None:
        tm = threading.Timer(max(0.0, t - self.tempo()), self.entrada, (ref, valor))
        tm.daemon = True
        tm.start()

    def _niveis(self) -> dict[int, int]:
        """Nível em cada GPIO de entrada: o que o circuito impõe (`passo_circuito`) e, onde
        ele não decide (net solta ou só com peças de alta impedância), o do cartão."""
        out = {m.p.gpio: m.nivel() for m in self.models if isinstance(m, InputModel) and m.p.gpio >= 0 and not m.analogico
               and m.p.gpio not in self._sem_efeito}
        out.update(self._nivel_circ)
        return out

    def _tensoes(self) -> dict[int, float]:
        """Tensão no pino do MCU: a do conector vezes o divisor da placa, se houver
        (com o pino limitado a 3,6 V, como pelos díodos de proteção)."""
        out = {}
        for m in self.models:
            if isinstance(m, InputModel) and m.p.gpio >= 0 and m.analogico:
                out[m.p.gpio] = min(m.tensao * float(m.p.detalhes.get("divisor", 1.0)), 3.6)
        out.update({g: v for g, v in self._v_circ.items() if g in out})  # a tensão que o circuito dá no pino
        return out

    def _amc(self) -> dict:
        m = next((m for m in self.models if isinstance(m, AdcIsoladoModel)), None)
        if m is None:
            return {"ativo": False}
        return {"ativo": True, "drdy": int(m.p.detalhes.get("drdy", -1)), "ain_uv": m.ain_uv()}

    def _can(self) -> dict:
        m = next((m for m in self.models if isinstance(m, CanModel)), None)
        return {"ativo": m is not None, "periodicos": m.periodicos if m else []}

    def _passo_tracao(self, dt: float, aplicar: bool = True) -> None:
        """Um passo do sistema de tração: bobinas pelas saídas low-side e pelo SDC, contactos
        auxiliares para as entradas da placa e tensões para o ADC isolado."""
        c = self._modelos_tracao()
        t, adc = c["tracao"], c["adc"]
        if t is not None:
            s = t.sistema
            saidas = {m.p.conector: m.ativo for m in c["saidas"]}
            sdc = c["sdc"]
            sdc_v = sdc.tensao if sdc is not None and sdc.analogico else (12.0 if sdc is None or sdc.ativo else 0.0)
            s.passo(dt, saidas, sdc_v)
            if aplicar:
                for nome, aux in c["aux"].items():
                    if aux is not None and aux.ativo != s.aux(nome):
                        self.entrada(aux.p.ref, s.aux(nome))
            novo = t.estado()
            if novo != t._ultimo:
                t._ultimo = novo
                if aplicar:
                    self._emit("periferico", t.card())
        if adc is not None:
            antes = dict(adc.tensoes)
            for c in adc.p.detalhes.get("canais", []):
                v = 0.0
                if t is not None:
                    d = t.p.detalhes
                    if d.get("acumulador") in c["conectores"]:
                        v = t.sistema.acumulador_v
                    elif d.get("veiculo") in c["conectores"]:
                        v = t.sistema.v_veiculo()
                adc.tensoes[c["canal"]] = v
            if aplicar and adc.tensoes != antes and self.runner.running():
                self.runner.set_amc(ain_uv=adc.ain_uv())
            if aplicar and any(abs(v - adc._mostradas.get(k, -1e9)) >= 5.0 for k, v in adc.tensoes.items()):
                adc._mostradas = dict(adc.tensoes)  # o painel só muda de 5 em 5 V
                self._emit("periferico", adc.card())

    def _modelos_tracao(self) -> dict:
        """Os modelos que o `_passo_tracao` usa, procurados uma vez (corre em cada passo de 1 ms;
        procurá-los de cada vez na lista custava dezenas de µs por passo)."""
        c = self._cache_tracao
        if c is not None and c["n"] == len(self.models):
            return c
        t = next((m for m in self.models if isinstance(m, TracaoModel)), None)
        entradas = [m for m in self.models if isinstance(m, InputModel)]
        sdc_con = t.p.detalhes.get("sdc") if t is not None else None
        c = self._cache_tracao = {
            "n": len(self.models),
            "tracao": t,
            "adc": next((m for m in self.models if isinstance(m, AdcIsoladoModel)), None),
            "saidas": [m for m in self.models if isinstance(m, OutputModel) and m.p.conector],
            "sdc": next((m for m in entradas if m.p.conector == sdc_con), None),
            "aux": {nome: next((m for m in entradas if m.p.conector == r.aux), None)
                    for nome, r in (t.sistema.reles.items() if t is not None else ())},
        }
        return c

    def _ver_tracao(self) -> None:
        antes = time.monotonic()
        while self.runner.running():
            time.sleep(0.001)
            agora = time.monotonic()
            try:
                self._passo_tracao(agora - antes)
            except Exception:  # noqa: BLE001 — o QEMU a fechar
                pass
            antes = agora

    def _ver_can(self) -> None:
        while self.runner.running():
            time.sleep(0.1)
            self._ler_can()

    def _ler_can(self) -> None:
        """Mensagens que o firmware enviou, para o cartão do nó CAN."""
        m = next((m for m in self.models if isinstance(m, CanModel)), None)
        try:
            frames = self.runner.can_recebidas()
        except Exception:  # noqa: BLE001
            frames = []
        if m is not None and frames and m.recebidas(frames):
            self._emit("periferico", m.card())

    def _i2c(self) -> dict[str, dict]:
        """O QEMU tem um ecrã e um sensor no I2C0: ativa os que a placa tem."""
        out: dict[str, dict] = {t: {"ativo": False} for t in I2C}
        for m in self.models:
            if isinstance(m, I2cModel) and m.ativo and not out[m.p.tipo]["ativo"]:
                d = m.p.detalhes
                out[m.p.tipo] = {"ativo": True, "endereco": d.get("endereco")}
                if m.p.tipo == "sensor":
                    out["sensor"].update(temperatura_c=d.get("temperatura_c"), humidade=d.get("humidade"))
        return out

    def _ver_ecra(self) -> None:
        """Lê a imagem do ecrã ~15 vezes por segundo e manda-a à janela quando muda."""
        versao = -1
        while self.runner.running():
            versao = self._ler_ecra(versao)
            time.sleep(1 / 15)

    def _ler_ecra(self, versao: int) -> int:
        """Imagem do ecrã, se mudou desde `versao`; devolve a versão vista."""
        m = next((m for m in self.models if isinstance(m, I2cModel) and m.p.tipo == "ecra" and m.ativo), None)
        try:
            r = self.runner.ler_ecra(versao) if m else None
        except Exception:  # o QEMU a fechar
            r = None
        if r and m:
            estado, img = r
            if img is not None or estado != m.estado:
                versao = estado["versao"]
                m.transicoes += bool(estado.get("ligado")) != bool(m.estado.get("ligado"))
                m.estado = estado
                if img is not None:
                    m.imagem = img.hex()
                self._emit("periferico", m.card())
        return versao

    def niveis_gpio(self) -> dict[int, str]:
        """Nível de cada GPIO como o modelo de energia o quer: "0", "1" ou "z" (entrada)."""
        st = self.runner.tracker.state
        en = self.ambiente.energia
        return {g: (str(st.level(g)) if st.is_output(g) else "z") for g in (en.consumo_gpio if en else {})}

    def niveis_todos(self) -> dict[int, str]:
        """Nível de todos os GPIOs ligados na placa: "0", "1" ou "z" (entrada ou ainda não configurado)."""
        placa = getattr(self.ambiente, "dc", None)
        st = self.runner.tracker.state
        gpios = set(placa.gpio_net) if placa is not None else set()
        return {g: (str(st.level(g)) if st.is_output(g) else "z") for g in gpios}

    def solucao_dc(self):
        """Tensões e correntes da placa inteira agora (dc.Solucao), ou None sem placa."""
        placa = getattr(self.ambiente, "dc", None)
        if placa is None:
            return None
        est = self.energia
        tensoes = dict(est.tensoes) if est is not None else {}
        if self.ambiente.alimentacao or (est is not None and est.brownout and not tensoes):
            tensoes = {n: 0.0 for n in placa.rails}
        niveis = {} if self._brownout else self.niveis_todos()
        return placa.resolver(niveis, tensoes, est, self.fechados(), self.externas())

    def externas(self) -> dict[str, tuple[float, float]]:
        """O que os conectores impõem ao circuito: net -> (V, resistência da fonte)."""
        placa = getattr(self.ambiente, "dc", None)
        if placa is None:
            return {}
        vdd = placa.drive.get("v", 3.3)
        out: dict[str, tuple[float, float]] = {}
        for m in self.models:
            if not isinstance(m, InputModel) or m.p.local != "externo" or not m.p.conector or "." not in m.p.conector:
                continue
            ref, num = m.p.conector.split(".", 1)
            pino = placa.nl.components.get(ref).pins.get(num) if ref in placa.nl.components else None
            if pino is None or not pino.net:
                continue
            if m.analogico:
                out[pino.net] = (m.tensao, R_FONTE_EXTERNA_OHM)
            elif m.p.tipo == "entrada":
                out[pino.net] = (vdd if m.ativo else 0.0, R_FONTE_EXTERNA_OHM)
            elif m.ativo:  # botão/interruptor externo fechado: puxa ao nível ativo
                out[pino.net] = (vdd if m.p.ativo == "alto" else 0.0, R_BOTAO_EXTERNO_OHM)
        return out

    def _enviar_niveis(self) -> None:
        """Manda ao QEMU os níveis das entradas, só se mudaram desde a última vez."""
        n = self._niveis()
        if n != self._enviados:
            self._enviados = n
            self.runner.set_inputs(n)

    def _entradas_do_circuito(self, sol, tensoes_cosim: dict[str, float] | None = None) -> tuple[bool, bool]:
        """Nível lógico e tensão do ADC de cada GPIO de entrada pela solução DC (ou, com a
        co-simulação a correr, pela tensão do ngspice no pino). Devolve (os níveis
        mudaram, as tensões mudaram)."""
        placa = self.ambiente.dc
        st = self.runner.tracker.state
        vdd = placa.drive.get("v", 3.3)
        analogicos = {m.p.gpio for m in self.models if isinstance(m, InputModel) and m.analogico and m.p.gpio >= 0}
        niveis, tensoes = {}, {}
        for g, net in placa.gpio_net.items():
            if st.is_output(g):
                continue
            v, r = sol.tensao(net), sol.rth.get(net, float("inf"))
            if tensoes_cosim and net in tensoes_cosim:
                v = tensoes_cosim[net]
            if v is None or r > R_IMPOE_OHM:
                continue
            if g in analogicos:
                tensoes[g] = round(min(max(v, 0.0), vdd + 0.3), 4)
                continue
            antes = self._nivel_circ.get(g)
            if v >= VIH_FRACAO * vdd:
                niveis[g] = 1
            elif v <= VIL_FRACAO * vdd:
                niveis[g] = 0
            elif antes is not None:  # entre os limiares: fica como estava (histerese)
                niveis[g] = antes
        # Botão da placa premido sem efeito no pino (o cobre não o liga): o cartão não manda.
        sem_efeito = {m.p.gpio for m in self.models
                      if isinstance(m, InputModel) and m.p.local == "placa" and m.p.gpio >= 0 and m.ativo
                      and m.p.ref in placa.interruptores and m.p.gpio in placa.gpio_net and m.p.gpio not in niveis}
        mudou_n = niveis != self._nivel_circ or sem_efeito != self._sem_efeito
        self._sem_efeito = sem_efeito
        mudou_v = set(tensoes) != set(self._v_circ) or any(abs(tensoes[g] - self._v_circ[g]) > 1e-3 for g in tensoes)
        for g, n in niveis.items():
            if self._nivel_circ.get(g) != n:
                self.osc.registar(osciloscopio.gpio(g), n, self.tempo())
        self._nivel_circ, self._v_circ = niveis, tensoes
        return mudou_n, mudou_v

    def fechados(self) -> dict[str, bool]:
        """Botões e interruptores da placa: premido/ligado (são interruptores do circuito)."""
        return {m.p.ref: m.ativo for m in self.models
                if isinstance(m, InputModel) and m.p.local == "placa" and m.p.tipo in ("botao", "interruptor", "reset")}

    def passo_circuito(self) -> None:
        """Resolve a placa e põe nos LEDs e relés do circuito (`ativo = "circuito"`) o que ela dá."""
        self._circuito_sujo = False
        placa = getattr(self.ambiente, "dc", None)
        com_mcu = self.ambiente.mcu is not None and placa is not None and bool(placa.gpio_net)
        if not com_mcu and not any(isinstance(m, OutputModel) and m.p.ativo == "circuito" for m in self.models):
            return
        try:
            sol = self.solucao_dc()
        except Exception:  # noqa: BLE001 — um circuito que não converge não para a simulação
            return
        if sol is None:
            return
        self._ultima_sol = sol
        for m in self.models:
            if isinstance(m, OutputModel) and m.circuito(sol):
                self._emit("periferico", m.card())
        if com_mcu and not self.ambiente.alimentacao:
            self._aplicar_entradas(sol, self.cosim.ultimo if self.cosim is not None else None)
        if self.ambiente.mcu is None and sol.i_rails != self._i_circuito:
            self._i_circuito = dict(sol.i_rails)
            try:  # a fonte mostra logo a corrente nova (e as baterias gastam por ela)
                self.passo_energia(0)
            except Exception:  # noqa: BLE001 — a energia é informativa
                pass

    def _aplicar_entradas(self, sol, tensoes_cosim=None) -> None:
        mudou_n, mudou_v = self._entradas_do_circuito(sol, tensoes_cosim)
        if self.runner.running():
            if mudou_n:
                self._enviar_niveis()
            if mudou_v:
                self.runner.set_adc(self._tensoes())

    # --- co-simulação com o ngspice (osciloscópio analógico) ---------------------
    def nets_analogicas(self) -> list[str]:
        """Nets que o osciloscópio analógico pode ver (as da netlist SPICE da placa)."""
        placa = getattr(self.ambiente, "dc", None)
        if placa is None or getattr(self.ambiente, "bib", None) is None:
            return []
        nets = {p.net for c in placa.nl.components.values() for p in c.pins.values() if p.net and not p.net.startswith("unconnected-")}
        from .netlist_spice import _no

        return sorted((n for n in nets if _no(n) != "0"), key=lambda n: n.lstrip("/").lower())

    def estado_analogico(self) -> dict:
        from . import cosim

        cs = self.cosim
        if not getattr(self.runner, "passos", False) and self.ambiente.mcu is not None:
            motivo = "precisa do relógio por passos (não funciona com --tempo-real)"
        elif getattr(self.ambiente, "bib", None) is None or getattr(self.ambiente, "dc", None) is None:
            motivo = "sem placa"
        else:
            motivo = ""
        fora = {n.lstrip("/"): r for n in sorted(self._cosim_quer) if (r := self.analogico_fora(n))}
        return {"ativo": cs is not None, "erro": self._cosim_erro or None, "motivo": motivo or None,
                "passo_max_s": cosim.PASSO_MAX_S, "nets": sorted(self._cosim_quer),
                "omitidos": dict(cs.ns.omitidos) if cs is not None else None, "fora": fora}

    def analogico_fora(self, net: str) -> str | None:
        """Porque é que o ngspice não dá esta net (None se está no circuito ou ainda não se sabe).

        Uma net que só liga a peças sem modelo SPICE (ex.: CAN_H/CAN_L com o transcetor e o
        TVS omitidos) não existe na netlist: o canal fica sem amostras."""
        cs = self.cosim
        if cs is None or cs.ns.tem(net):
            return None
        placa = self.ambiente.dc
        pecas = sorted({c.ref for c in placa.nl.components.values() for p in c.pins.values()
                        if p.net and p.net.lstrip("/") == net.lstrip("/")})
        omitidas = [f"{r} {placa.nl.components[r].value} ({cs.ns.omitidos[r]})".replace("  ", " ")
                    for r in pecas if r in cs.ns.omitidos]
        if omitidas:
            return "só liga a peças sem modelo SPICE: " + ", ".join(omitidas)
        return "não liga a nenhuma peça com modelo SPICE"

    def pedir_analogico(self, nets: list[str]) -> dict:
        """A janela quer ver estas nets: a co-simulação arranca (ou continua) no próximo passo."""
        conhecidas = {n.lstrip("/"): n for n in self.nets_analogicas()}
        quer = {conhecidas[n.lstrip("/")] for n in nets if n.lstrip("/") in conhecidas}
        with self._lock:
            self._cosim_quer = quer
            self._cosim_pedido = time.monotonic()
        return self.estado_analogico()

    def _externas_possiveis(self) -> dict[str, float]:
        """Nets dos conectores onde se pode ligar alguma coisa: net -> resistência da fonte (Ω)."""
        placa = self.ambiente.dc
        out: dict[str, float] = {}
        for m in self.models:
            if not isinstance(m, InputModel) or m.p.local != "externo" or not m.p.conector or "." not in m.p.conector:
                continue
            ref, num = m.p.conector.split(".", 1)
            pino = placa.nl.components.get(ref).pins.get(num) if ref in placa.nl.components else None
            if pino is not None and pino.net:
                out[pino.net] = R_FONTE_EXTERNA_OHM if (m.analogico or m.p.tipo == "entrada") else R_BOTAO_EXTERNO_OHM
        return out

    def _cosim_entradas(self, cs) -> None:
        placa = self.ambiente.dc
        v_io = placa.drive.get("v", 3.3) if placa.drive else 3.3
        niveis = {} if self._brownout else self.niveis_todos()
        for g in cs.ns.gpios:
            cs.pino(g, niveis.get(g, "z"), v_io)
        for ref, fechado in self.fechados().items():
            cs.interruptor(ref, fechado)
        ext = self.externas()
        for net in cs.ns.externas:
            cs.externa(net, ext[net][0] if net in ext else None)

    def _passo_cosim(self, agora: float) -> None:
        if self.cosim is not None and (not self._cosim_quer or time.monotonic() - self._cosim_pedido > COSIM_SEM_PEDIDO_S):
            self._parar_cosim()
            self._cosim_quer = set()
            return
        if self.cosim is not None and self.cosim.ns.recorte is not None and not self._cosim_quer <= self.cosim.ns.recorte:
            self._parar_cosim()  # uma ponta nova fora do pedaço que se está a simular: recortar outra vez
        if self.cosim is None:
            if not self._cosim_quer or self._cosim_erro or self.estado_analogico()["motivo"]:
                return
            from . import cosim, netlist_spice

            amb, placa = self.ambiente, self.ambiente.dc
            try:
                ns = netlist_spice.gerar(placa.nl, amb.bib, amb, placa.rails, externo=True,
                                         pasta=getattr(amb, "pasta", None), externas=self._externas_possiveis())
                # Só o pedaço da placa ligado às pontas, com os rails como fontes ideais ao valor
                # da solução DC: menos nós e menos fontes, muito mais depressa.
                sol = self._ultima_sol or self.solucao_dc()
                fixas = {n: (sol.nets.get(n) if sol is not None and sol.nets.get(n) is not None else placa.rails.get(n, 0.0))
                         for n in ns.rigidas}
                ns = netlist_spice.recortar(ns, self._cosim_quer, fixas) or ns
                cs = cosim.CoSim(ns)
                for net in set(placa.gpio_net.values()) | self._cosim_quer:
                    cs.sondar(net)
                self._cosim_entradas(cs)
                cs.iniciar()
            except Exception as e:  # noqa: BLE001 — sem ngspice ou netlist recusada: o resto continua
                self._cosim_erro = str(e)
                self._emit("sistema", {"estado": "osciloscópio analógico", "motivo": self._cosim_erro})
                return
            self.cosim, self._cosim_t0 = cs, agora
        cs = self.cosim
        if not self._cosim_recolher():
            return
        for net in self._cosim_quer:
            cs.sondar(net)
        self._cosim_entradas(cs)
        if not cs.lancar(agora - self._cosim_t0):
            self._cosim_falhou(cs)
            return
        self._cosim_lancado = True
        if not self.cosim_paralelo:
            self._cosim_recolher()

    def _cosim_recolher(self) -> bool:
        """Espera pelo passo do ngspice lançado e passa as amostras e as tensões dos pinos."""
        cs = self.cosim
        if cs is None or not self._cosim_lancado:
            return cs is not None
        self._cosim_lancado = False
        if not cs.esperar():
            self._cosim_falhou(cs)
            return False
        t0 = self._cosim_t0
        for net, pts in cs.ler_amostras().items():
            self.osc.amostras(osciloscopio.canal_v(net), [(t0 + t, v) for t, v in pts])
        if self._ultima_sol is not None and self.ambiente.mcu is not None and not self.ambiente.alimentacao:
            self._aplicar_entradas(self._ultima_sol, cs.ultimo)
        return True

    def _cosim_falhou(self, cs) -> None:
        self._cosim_erro = cs.erro or "o ngspice parou"
        self._parar_cosim()
        self._emit("sistema", {"estado": "osciloscópio analógico", "motivo": self._cosim_erro})

    def _parar_cosim(self) -> None:
        cs, self.cosim = self.cosim, None
        self._cosim_lancado = False
        if cs is not None:
            try:
                cs.parar()
            except Exception:  # noqa: BLE001
                pass

    def temperaturas(self, t_ambiente: float | None = None) -> dict | None:
        """Temperatura de cada peça agora (termica.Termica.calcular), ou None sem placa."""
        ter = getattr(self.ambiente, "termica", None)
        sol = self.solucao_dc() if ter is not None else None
        return ter.calcular(sol, t_ambiente) if sol is not None else None

    def passo_energia(self, dt: float) -> None:
        """Atualiza correntes, tensões e baterias; brownout se o MCU ficar sem tensão."""
        en = getattr(self.ambiente, "energia", None)
        if en is None:
            return
        # Sem MCU as tabelas por GPIO estão vazias: o consumo é o que o circuito tira a cada rail.
        extra = self._i_circuito if self.ambiente.mcu is None else None
        est = en.passo(self.niveis_gpio(), dt, extra)
        self.energia = est
        regs = list(est.reguladores.items())
        for m in self.models:
            if isinstance(m, SupplyModel) and m.p.ref in est.fontes:
                antes = (m.card()["texto"], len(m.reguladores))
                m.energia = est.fontes[m.p.ref]
                m.reguladores = [{"ref": r, **d} for r, d in regs]
                if (m.card()["texto"], len(m.reguladores)) != antes:
                    self._emit("periferico", m.card())
            elif isinstance(m, OutputModel) and m.alimentado(est.tensoes):
                self._emit("periferico", m.card())
        if est.brownout and not self._brownout:
            self._brownout = True
            self.houve_brownout = True
            en.em_reset = True
            if self.runner.running():
                self.runner.hold_reset()
            self._emit("sistema", {"estado": "brownout", "motivo": est.avisos[-1] if est.avisos else ""})
        elif self._brownout and en.passo(self.niveis_gpio()).mcu_v >= en.mcu_v_min:
            # Em reset o chip gasta pouco e a tensão sobe: só volta a arrancar se aguentar a correr.
            en.em_reset = False
            if en.passo(self.niveis_gpio()).brownout:
                en.em_reset = True
                return
            self._brownout = False
            if self.runner.running():
                self.runner.reset()
            self._emit("sistema", {"estado": "a correr"})

    def _ver_energia(self) -> None:
        antes = time.monotonic()
        while self.runner.running():
            time.sleep(0.25)
            agora = time.monotonic()
            try:
                self.passo_energia(agora - antes)
                self.passo_circuito()
            except Exception:  # noqa: BLE001 — a energia é informativa: nunca para a simulação
                pass
            antes = agora

    def _marcar_entradas(self) -> None:
        for m in self.models:
            if isinstance(m, I2cModel):
                m.firmware = bool(getattr(self.runner, "i2c", False)) and m.ativo
            if isinstance(m, AdcIsoladoModel):
                m.firmware = bool(getattr(self.runner, "amc", False))
            if isinstance(m, CanModel):
                m.firmware = bool(getattr(self.runner, "can", False))
            if isinstance(m, InputModel):
                if m.analogico:
                    m.firmware = getattr(self.runner, "adc", False) and m.p.gpio in sum(adc_gpio(getattr(self.runner, "familia", "esp32")), ())
                else:
                    # Entrada do circuito (placa sem MCU): é a simulação que a vê, sem firmware.
                    m.firmware = m.p.ativo == "circuito" or (self.runner.entradas and (m.p.gpio >= 0 or m.p.tipo == "reset"))

    def stop(self) -> None:
        self._parar = True
        self.runner.stop()
        self._parar_cosim()
        self._emit("sistema", {"estado": "parado"})

    def _nomes_gpio(self) -> dict[str, str]:
        """GPIO -> nome do pino para a janela, quando não é "GPIO<n>" (STM32: PA5, PC13)."""
        mcu = self.ambiente.mcu
        if mcu is None or not mcu.familia.startswith("stm32"):
            return {}
        from .board import nome_gpio

        return {str(g): nome_gpio(mcu.familia, g) for g in sorted(set(mcu.gpio_por_pino.values()))}

    def snapshot(self) -> dict:
        with self._lock:
            serial = list(self.serial[-200:])
        return {
            "nome": self.nome,
            "mcu": self.ambiente.mcu.modelo if self.ambiente.mcu else None,
            "mcu_ref": self.ambiente.mcu.ref if self.ambiente.mcu else None,
            "nomes_gpio": self._nomes_gpio(),
            "tempo": round(self.tempo(), 1),
            "relogio": self.relogio(),
            "a_correr": self.runner.running(),
            "perifericos": [m.card() for m in self.models],
            "avisos": [a.__dict__ for a in self.ambiente.avisos],
            "serie": serial,
            "tem_placa": self.placa is not None,
            "alimentacao": self.ambiente.alimentacao,
            "origem": self.ambiente.origem,
            "entradas_firmware": self.runner.entradas,
            "energia": self.energia.para_dict() if self.energia is not None else None,
        }

    def reconfigurar(self, ambiente: Ambiente) -> None:
        """Troca os periféricos (editados na janela) sem parar o firmware."""
        if not self._no_ciclo():  # modo por passos: no fim do passo em curso
            with self._lock:
                self._pendentes.append(lambda: self._reconfigurar(ambiente))
            return
        self._reconfigurar(ambiente)

    def _reconfigurar(self, ambiente: Ambiente) -> None:
        models = [make_model(p) for p in ambiente.perifericos]
        state = self.runner.tracker.state
        for m in models:
            if isinstance(m, OutputModel):
                if ambiente.alimentacao:
                    m.ativo = False
                elif m.p.gpio >= 0 and m.p.ativo not in ("sempre", "nunca"):
                    m.update(state)
                    m.transicoes = 0
        with self._lock:
            self.ambiente = ambiente
            self.models = models
        en = getattr(ambiente, "energia", None)
        if en is not None and en.fontes:
            en.em_reset = self._brownout  # a energia nova começa como o chip está
            try:  # já com a tensão nova: LED de alimentação, brownout
                self.passo_energia(0)
            except Exception:  # noqa: BLE001 — a energia é informativa: nunca para a simulação
                pass
        self._marcar_entradas()
        if self.runner.running():
            self.runner.set_inputs(self._niveis())
            if getattr(self.runner, "adc", False):
                self.runner.set_adc(self._tensoes())
            if getattr(self.runner, "i2c", False):
                for tipo, cfg in self._i2c().items():
                    self.runner.set_i2c(tipo, **cfg)
        self._apos_reconfigurar()
        self._emit("config", {"perifericos": [m.card() for m in self.models]})

    def _apos_reconfigurar(self) -> None:
        """Gancho para a Preparacao: repor o estado de arranque nos modelos novos."""

    def entrada(self, ref: str, valor) -> bool:
        """Carregar num botão / mudar um interruptor na janela.

        No modo por passos, um pedido de outra thread (a janela) entra no fim do passo
        em curso, com o QEMU parado."""
        if not self._no_ciclo():
            if not any(m.p.ref == ref for m in self.models):
                return False
            with self._lock:
                self._pendentes.append(lambda: self._entrada(ref, valor))
            return True
        return self._entrada(ref, valor)

    def _entrada(self, ref: str, valor) -> bool:
        for m in self.models:
            if isinstance(m, SupplyModel) and m.p.ref == ref and isinstance(valor, dict):
                en = getattr(self.ambiente, "energia", None)
                f = next((f for f in (en.fontes if en else []) if f.ref == ref), None)
                if f is None:
                    return False
                if valor.get("carga_pct") is not None and f.tipo == "bateria":
                    f.carga_pct = max(0.0, min(100.0, float(valor["carga_pct"])))
                    m.p.detalhes["carga_pct"] = round(f.carga_pct, 2)
                if valor.get("acelerar") is not None:
                    en.acelerar = max(1.0, float(valor["acelerar"]))
                self.passo_energia(0)
                self._emit("periferico", m.card())
                return True
            if isinstance(m, CanModel) and m.p.ref == ref:
                if str(valor).strip().lower() in ("desligado", "ligado"):  # fio do CAN cortado / reposto
                    m.p.detalhes["desligado"] = str(valor).strip().lower() == "desligado"
                    if self.runner.running():
                        self.runner.set_can(ativo=not m.p.detalhes["desligado"])
                    self._emit("periferico", m.card())
                    return True
                if m.set(valor):
                    if self.runner.running():
                        self.runner.set_can(periodicos=m.periodicos)
                    self._emit("periferico", m.card())
                return True
            if isinstance(m, TracaoModel) and m.p.ref == ref:
                try:
                    m.set(valor)
                except (ValueError, TypeError, AttributeError):
                    return False
                self._emit("periferico", m.card())
                return True
            if isinstance(m, I2cModel) and m.p.ref == ref:
                if m.set(valor):
                    if self.runner.running() and m.ativo:
                        d = m.p.detalhes
                        self.runner.set_i2c("sensor", temperatura_c=d.get("temperatura_c"), humidade=d.get("humidade"))
                    self._emit("periferico", m.card())
                return True
            if isinstance(m, InputModel) and m.p.ref == ref:
                if m.set(valor):
                    if self.runner.running() and not self.ambiente.alimentacao:
                        if m.p.tipo == "reset":
                            if m.ativo:  # EN a 0: o chip para e as saídas soltam-se
                                self.runner.hold_reset()
                            else:  # ao largar o botão, o chip volta a arrancar
                                self.runner.reset()
                        else:
                            self.passo_circuito()  # o circuito já com a entrada nova (botão da placa, pull-up...)
                            if m.analogico:
                                self.runner.set_adc(self._tensoes())
                            else:
                                self._enviar_niveis()
                    if m.p.gpio >= 0 and not m.analogico:
                        self.osc.registar(osciloscopio.gpio(m.p.gpio), m.nivel(), self.tempo())
                    self._emit("periferico", m.card())
                    self._circuito_sujo = True
                    if not self._iniciada or not self.runner.running():
                        self.passo_circuito()  # sem ciclo a correr: já
                return True
        return False

    def wait(self, seconds: float) -> None:
        """Espera até a simulação chegar aos `seconds` segundos (tempo virtual no modo por passos)."""
        if self.ambiente.alimentacao and not self.runner.running():
            time.sleep(seconds)  # a placa não arranca: não há relógio do QEMU
            return
        while self.tempo() < seconds and self.runner.running():
            time.sleep(0.02)


class _SemQemu:
    """O lugar do QemuRunner no Preparar: o QEMU não arranca e nada corre."""

    passos = entradas = adc = i2c = amc = can = em_reset = icount = False
    passo_s = None
    t_virtual = 0.0
    proc = None

    def __init__(self, familia: str):
        self.familia = familia
        self.tracker = GpioTracker()  # todos os GPIO como no reset: entradas soltas
        self.stderr_tail: list[str] = []

    def running(self) -> bool:
        return False

    def elapsed(self) -> float:
        return 0.0

    def stop(self) -> None:
        pass


class _SemFirmware(_SemQemu):
    """O lugar do QemuRunner numa placa sem MCU: o relógio do pcbsim anda sozinho e
    em cada passo só o circuito (e a energia, a tração, as entradas agendadas) anda."""

    passos = True
    passo_s = 0.01

    def __init__(self):
        super().__init__("")
        self._a_correr = False
        self.t_virtual = 0.0

    def start(self) -> None:
        self._a_correr = True

    def running(self) -> bool:
        return self._a_correr

    def avancar(self) -> bool:
        self.t_virtual += self.passo_s or 0.01
        return True

    def elapsed(self) -> float:
        return self.t_virtual

    def stop(self) -> None:
        self._a_correr = False

    def _nada(self, *a, **k) -> bool:
        return False

    set_inputs = set_adc = set_i2c = set_can = hold_reset = reset = _nada


def _tipo_de_entrada(valor) -> tuple:
    """O que uma entrada muda, para juntar as seguidas (arrastar um cursor manda dezenas)."""
    if isinstance(valor, dict):
        return ("dict", tuple(sorted(valor)))
    if isinstance(valor, str):
        return ("str", valor.split("=", 1)[0] if "=" in valor else valor.split("#", 1)[0])
    if isinstance(valor, list):
        return ("lista",)
    return ("valor", type(valor).__name__)


class Preparacao(Simulacao):
    """A placa no separador Preparar: os periféricos e a energia como ficam no arranque,
    sem o QEMU nem o firmware.

    As entradas mudadas aqui (interruptores, carga da bateria, potenciómetros, sensores,
    tensões e falhas do sistema de tração, mensagens do nó CAN) ficam em `iniciais` e a
    janela passa-as à simulação antes de o firmware arrancar (`Simulacao.entrada` antes
    do `start`)."""

    def __post_init__(self):
        super().__post_init__()
        self.iniciais: list[tuple[str, object]] = []
        self._marcar_entradas()
        self._estatico()

    def _criar_runner(self, familia: str):
        return _SemQemu(familia)

    def start(self) -> None:
        raise RuntimeError("o Preparar não arranca o QEMU")

    def _marcar_entradas(self) -> None:
        # Antes de o QEMU arrancar não se sabe o que o firmware vê: sem os avisos
        # "o firmware não vê esta entrada" nos cartões.
        for m in self.models:
            if hasattr(m, "firmware"):
                m.firmware = True

    def _estatico(self) -> None:
        """Sistema de tração e energia no instante 0 (com todos os GPIO soltos)."""
        self._passo_tracao(0.0, aplicar=False)
        try:
            self.passo_energia(0)
        except Exception:  # noqa: BLE001 — a energia é informativa: nunca impede o Preparar
            pass
        self.passo_circuito()

    def entrada(self, ref: str, valor) -> bool:
        if not self._entrada(ref, valor):
            return False
        if self.iniciais and self.iniciais[-1][0] == ref and _tipo_de_entrada(self.iniciais[-1][1]) == _tipo_de_entrada(valor):
            self.iniciais[-1] = (ref, valor)
        else:
            self.iniciais.append((ref, valor))
        adc = next((m for m in self.models if isinstance(m, AdcIsoladoModel)), None)
        antes = dict(adc.tensoes) if adc is not None else None
        self._estatico()
        if adc is not None and adc.tensoes != antes:
            self._emit("periferico", adc.card())
        return True

    def _apos_reconfigurar(self) -> None:
        # Os modelos são novos: volta a pôr o estado de arranque escolhido antes.
        for ref, valor in self.iniciais:
            self._entrada(ref, valor)
        self._estatico()
