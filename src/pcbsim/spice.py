"""ngspice dentro do pcbsim: a biblioteca partilhada (libngspice) no mesmo processo.

Sem programa externo (decisão do dono): o PCBSim.app traz a libngspice em
`Resources/ferramentas/ngspice/` e carrega-a com `ctypes`. Fora da app procura-se em
`PCBSIM_NGSPICE` (caminho da biblioteca), `~/.pcbsim/ngspice/lib`, no Homebrew
(`brew install libngspice`) e nas pastas do sistema.

Os modelos de código do XSPICE (`*.cm`) carregam-se de `PCBSIM_NGSPICE_CM` (pasta)
ou da pasta `ngspice` ao lado da biblioteca, com o comando `codemodel`, para não
depender dos caminhos absolutos gravados no `spinit` de quem a compilou.

A libngspice é um estado global do processo: uma simulação de cada vez (há um
cadeado). Usa-se assim:

    sp = spice.Ngspice.carregar()            # ErroSpice se não houver biblioteca
    res = sp.correr(texto_da_netlist)        # com .tran/.op/.dc na netlist, ou analise="tran 1u 1m"
    res.vetores["v(saida)"]                  # lista de floats

A co-simulação (`cosim.py`) usa as chamadas de retorno da libngspice que este módulo
regista sempre: `SendData` (cada ponto do transitório), `BGThreadRunning` e, por
`ngSpice_Init_Sync`, `GetVSRCData` (valor das fontes `external`) e `GetSyncData` (onde o
transitório fica à espera do fim de cada passo). Enquanto há uma co-simulação
(`Ngspice.cosim`), `correr` recusa outras netlists.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path


class ErroSpice(RuntimeError):
    pass


class _VectorInfo(ctypes.Structure):
    _fields_ = [
        ("v_name", ctypes.c_char_p),
        ("v_type", ctypes.c_int),
        ("v_flags", ctypes.c_short),
        ("v_realdata", ctypes.POINTER(ctypes.c_double)),
        ("v_compdata", ctypes.c_void_p),
        ("v_length", ctypes.c_int),
    ]


_SendChar = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_SendStat = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_ControlledExit = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p)
_BGThreadRunning = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p)


class _VecValue(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("creal", ctypes.c_double), ("cimag", ctypes.c_double),
                ("is_scale", ctypes.c_bool), ("is_complex", ctypes.c_bool)]


class _VecValuesAll(ctypes.Structure):
    _fields_ = [("veccount", ctypes.c_int), ("vecindex", ctypes.c_int), ("vecsa", ctypes.POINTER(ctypes.POINTER(_VecValue)))]


_SendData = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_VecValuesAll), ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
_SendInitData = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
# Co-simulação (ngSpice_Init_Sync): tensão das fontes `external` e sincronização do passo.
# O nome da fonte vem como endereço (c_void_p): é chamada em cada iteração de cada ponto,
# e converter o texto de cada vez custava mais do que o resto da chamada.
_GetVSRCData = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_double), ctypes.c_double, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
_GetSyncData = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_double, ctypes.POINTER(ctypes.c_double), ctypes.c_double,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)

NOMES = {"darwin": ["libngspice.0.dylib", "libngspice.dylib"], "win32": ["ngspice.dll"]}.get(sys.platform, ["libngspice.so.0", "libngspice.so"])


def candidatos() -> list[Path]:
    """Onde procurar a libngspice, por ordem."""
    out: list[Path] = []
    if os.environ.get("PCBSIM_NGSPICE"):
        out.append(Path(os.environ["PCBSIM_NGSPICE"]).expanduser())
    casa = Path(os.environ.get("PCBSIM_CASA") or Path.home() / ".pcbsim").expanduser()
    pastas = [casa / "ngspice" / "lib", Path("/opt/homebrew/lib"), Path("/usr/local/lib"), Path("/usr/lib/x86_64-linux-gnu"),
              Path("/usr/lib/aarch64-linux-gnu"), Path("/usr/lib"), Path("/usr/lib64")]
    out += [p / n for p in pastas for n in NOMES]
    achada = ctypes.util.find_library("ngspice")
    if achada:
        out.append(Path(achada))
    return out


def encontrar() -> Path | None:
    for c in candidatos():
        if c.is_file():
            return c
    achada = ctypes.util.find_library("ngspice")  # no Linux devolve só o nome (o carregador sabe onde está)
    return Path(achada) if achada else None


def pasta_codemodels(lib: Path) -> Path | None:
    if os.environ.get("PCBSIM_NGSPICE_CM"):
        p = Path(os.environ["PCBSIM_NGSPICE_CM"]).expanduser()
        return p if p.is_dir() else None
    for p in (lib.parent / "ngspice", lib.parent.parent / "lib" / "ngspice"):
        if p.is_dir() and any(p.glob("*.cm")):
            return p
    return None


@dataclass
class Resultado:
    vetores: dict[str, list[float]] = field(default_factory=dict)
    plot: str = ""
    saida: list[str] = field(default_factory=list)  # o que o ngspice escreveu (stdout/stderr)

    def __getitem__(self, nome: str) -> list[float]:
        """Pelo nome do ngspice ("b", "v1#branch", "time") ou à SPICE: "v(b)", "i(v1)"."""
        chave = nome.strip().lower()
        alternativas = [chave]
        if chave.startswith("v(") and chave.endswith(")"):
            alternativas.append(chave[2:-1])
        elif chave.startswith("i(") and chave.endswith(")"):
            alternativas.append(chave[2:-1] + "#branch")
        por_nome = {k.lower(): v for k, v in self.vetores.items()}
        for a in alternativas:
            if a in por_nome:
                return por_nome[a]
        raise KeyError(f"{nome} (há: {', '.join(sorted(self.vetores)[:20])})")


class Ngspice:
    """A libngspice carregada no processo (uma só instância)."""

    _instancia: Ngspice | None = None
    _cadeado = threading.Lock()

    def __init__(self, caminho: Path):
        self.caminho = caminho
        try:
            self.lib = ctypes.CDLL(str(caminho))
        except OSError as e:
            raise ErroSpice(f"não consegui carregar a libngspice em {caminho}: {e}") from e
        L = self.lib
        L.ngSpice_Init.argtypes = [_SendChar, _SendStat, _ControlledExit, ctypes.c_void_p, ctypes.c_void_p, _BGThreadRunning, ctypes.c_void_p]
        L.ngSpice_Init.restype = ctypes.c_int
        L.ngSpice_Command.argtypes = [ctypes.c_char_p]
        L.ngSpice_Command.restype = ctypes.c_int
        L.ngSpice_Circ.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
        L.ngSpice_Circ.restype = ctypes.c_int
        L.ngSpice_CurPlot.restype = ctypes.c_char_p
        L.ngSpice_AllVecs.argtypes = [ctypes.c_char_p]
        L.ngSpice_AllVecs.restype = ctypes.POINTER(ctypes.c_char_p)
        L.ngGet_Vec_Info.argtypes = [ctypes.c_char_p]
        L.ngGet_Vec_Info.restype = ctypes.POINTER(_VectorInfo)
        L.ngSpice_running.restype = ctypes.c_bool
        self._saida: list[str] = []
        self._saiu = False
        # Quem recebe os pontos e as chamadas do passo durante a co-simulação (cosim.CoSim).
        self.cosim = None
        self._coletor: dict[str, list[float]] | None = None  # pontos do SendData durante o `correr`
        self._parado = threading.Event()  # o fio de fundo do ngspice acabou
        self._parado.set()
        # As funções de retorno têm de ficar vivas enquanto a biblioteca existir.
        self._cb = (
            _SendChar(self._char),
            _SendStat(lambda *_: 0),
            _ControlledExit(self._exit),
            _SendData(self._dados),
            _SendInitData(lambda *_: 0),
            _BGThreadRunning(self._fundo),
            _GetVSRCData(self._fonte),
            _GetSyncData(self._sinc),
        )
        # Ponte em C (ponte/): o ngspice chama as funções dela, que tratam a co-simulação sem
        # entrar no Python e passam o resto (o `correr`, a co-simulação em Python) para cá.
        from . import ponte as _ponte

        self.ponte = _ponte.carregar()
        dados, fonte, sinc = self._cb[3], self._cb[6], self._cb[7]
        if self.ponte is not None:
            end = lambda f: ctypes.cast(f, ctypes.c_void_p).value
            self.ponte.ponte_definir_py(end(dados), end(fonte), end(sinc))
            dados = _SendData(end(self.ponte.ponte_send_data))
            fonte = _GetVSRCData(end(self.ponte.ponte_get_vsrc))
            sinc = _GetSyncData(end(self.ponte.ponte_get_sync))
            self._cb_ponte = (dados, fonte, sinc)
        if L.ngSpice_Init(self._cb[0], self._cb[1], self._cb[2], dados, self._cb[4], self._cb[5], None) != 0:
            raise ErroSpice("ngSpice_Init falhou")
        L.ngSpice_Init_Sync.argtypes = [_GetVSRCData, ctypes.c_void_p, _GetSyncData, ctypes.POINTER(ctypes.c_int), ctypes.c_void_p]
        self._ident = ctypes.c_int(0)
        L.ngSpice_Init_Sync(fonte, None, sinc, ctypes.byref(self._ident), None)
        self.versao = self._versao()
        cm = pasta_codemodels(caminho)
        self.codemodels = []
        if cm is not None:
            for f in sorted(cm.glob("*.cm")):
                self._cmd(f"codemodel {f}")
                self.codemodels.append(f.name)

    # --- retorno -----------------------------------------------------------------------
    def _char(self, texto, _id, _user) -> int:
        self._saida.append((texto or b"").decode("utf-8", "replace"))
        return 0

    def _exit(self, estado, _unload, _quit, _id, _user) -> int:
        self._saiu = True
        return 0

    def _dados(self, valores, _n, _id, _user) -> int:
        cs = self.cosim
        if cs is not None:
            cs._ponto(valores.contents)
        elif self._coletor is not None:
            v = valores.contents
            for k in range(v.veccount):
                e = v.vecsa[k].contents
                self._coletor.setdefault((e.name or b"").decode(), []).append(e.creal)
        return 0

    def _fundo(self, parado, _id, _user) -> int:
        """O fio de fundo do ngspice começou (False) ou acabou (True)."""
        if parado:
            self._parado.set()
            cs = self.cosim
            if cs is not None:
                cs._fim_fundo()
        else:
            self._parado.clear()
        return 0

    def _fonte(self, tensao, t, nome, _id, _user) -> int:
        cs = self.cosim
        if cs is None:
            tensao[0] = 0.0
            return 0
        n = cs._nome_fonte.get(nome)
        if n is None:
            n = cs._nome_fonte[nome] = ctypes.string_at(nome).decode().lower() if nome else ""
        tensao[0] = cs._fonte(n, t)
        return 0

    def _sinc(self, t, dt, _dt_antes, _refazer, _id, _onde, _user) -> int:
        cs = self.cosim
        if cs is not None:
            cs._sinc(t, dt)
        return 0

    def _cmd(self, c: str) -> int:
        return self.lib.ngSpice_Command(c.encode())

    def _versao(self) -> str:
        self._saida.clear()
        self._cmd("version -s")
        for linha in self._saida:
            if "ngspice-" in linha.lower():
                return linha.split("stdout", 1)[-1].strip()
        return ""

    # --- uso ---------------------------------------------------------------------------
    @classmethod
    def carregar(cls, caminho: str | Path | None = None) -> Ngspice:
        with cls._cadeado:
            if cls._instancia is None:
                c = Path(caminho) if caminho else encontrar()
                if c is None:
                    raise ErroSpice("não encontrei a libngspice (no Mac: brew install libngspice; ou PCBSIM_NGSPICE=<caminho>)")
                cls._instancia = cls(c)
            return cls._instancia

    def correr(self, netlist: str, analise: str | None = None) -> Resultado:
        """Carrega a netlist (texto SPICE; a 1.ª linha é o título) e corre-a.

        `analise` (ex.: "tran 1u 1m", "op") junta-se como `.analise` se a netlist não
        tiver nenhuma. Devolve os vetores do plot criado."""
        linhas = [x.rstrip() for x in netlist.strip().splitlines()]
        if not linhas:
            raise ErroSpice("netlist vazia")
        if linhas[-1].strip().lower() == ".end":
            linhas.pop()
        if analise and not any((x.split() or [""])[0].lower() in (".tran", ".op", ".dc", ".ac") for x in linhas):  # .option não conta
            linhas.append("." + analise.strip().lstrip("."))
        linhas.append(".end")
        if self.cosim is not None:
            raise ErroSpice("o ngspice está ocupado com o osciloscópio analógico da simulação; tenta depois de o fechar")
        with self._cadeado:
            self._cmd("destroy all")  # os vetores da simulação anterior
            self._cmd("remcirc")  # e o circuito anterior (sem circuito, só avisa)
            self._saida.clear()
            self._saiu = False
            arr = (ctypes.c_char_p * (len(linhas) + 1))(*[x.encode() for x in linhas], None)
            if self.lib.ngSpice_Circ(arr) != 0 or self._erro_carregar():
                raise ErroSpice("o ngspice não aceitou a netlist:\n" + self._texto_erros())
            # Os pontos chegam também pelo SendData: depois de uma co-simulação (que usa
            # `save none`) o ngspice só guarda o último ponto nos vetores (visto no ngspice 42).
            self._coletor = {}
            if self._cmd("run") != 0 or self._saiu:
                raise ErroSpice("a simulação falhou:\n" + self._texto_erros())
            erros = [x for x in self._saida if x.startswith("stderr") and ("error" in x.lower() or "singular" in x.lower())]
            if erros:
                raise ErroSpice("a simulação falhou:\n" + self._texto_erros())
            plot = (self.lib.ngSpice_CurPlot() or b"").decode()
            res = Resultado(plot=plot, saida=list(self._saida))
            nomes = self.lib.ngSpice_AllVecs(plot.encode())
            i = 0
            while nomes and nomes[i]:
                nome = nomes[i].decode()
                info = self.lib.ngGet_Vec_Info(f"{plot}.{nome}".encode())
                if info and info.contents.v_realdata:
                    n = info.contents.v_length
                    res.vetores[nome] = info.contents.v_realdata[:n]
                i += 1
            coletor, self._coletor = self._coletor or {}, None
            por_nome = {k.lower(): k for k in res.vetores}
            for nome, pontos in coletor.items():
                chave = por_nome.get(nome.lower())
                if chave is not None and len(pontos) > len(res.vetores[chave]):
                    res.vetores[chave] = pontos
            return res

    def _erro_carregar(self) -> bool:
        return any(x.startswith("stderr") and ("error" in x.lower() or "unknown" in x.lower()) for x in self._saida)

    def _texto_erros(self) -> str:
        linhas = [x.split(" ", 1)[-1] for x in self._saida if x.startswith("stderr")]
        return "\n".join(linhas[-15:]) or "(sem mensagens)"


def disponivel() -> bool:
    try:
        Ngspice.carregar()
        return True
    except ErroSpice:
        return False
