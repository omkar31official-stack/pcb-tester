"""Ponte em C entre a libngspice e a co-simulação (`ponte_spice.c`).

Durante o transitório da co-simulação a libngspice chama o pcbsim várias vezes por
ponto (valor das fontes, sincronização do passo, pontos calculados). Com a ponte essas
chamadas ficam em C e o fio do ngspice nunca entra no Python; sem ela (sem compilador),
o `cosim.py` faz o mesmo em Python, mais devagar. O resultado é o mesmo nos dois casos.

Onde se procura a biblioteca, por ordem:
- `_ponte_spice.so`/`.dylib` ao lado deste ficheiro (o `construir.sh` da app põe-na lá);
- `<PCBSIM_CASA ou ~/.pcbsim>/ponte/ponte_spice-<sha>.<ext>`, compilada aqui com `cc`
  na primeira vez (o `<sha>` é do código C: uma mudança ao .c compila outra vez).

`PCBSIM_PONTE=0` desliga a ponte (testes e comparação). Não chama a IA.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

FONTE_C = Path(__file__).with_name("ponte_spice.c")
EXT = ".dylib" if sys.platform == "darwin" else ".so"

_carregada: ctypes.CDLL | None = None
_tentou = False
erro = ""  # porque não há ponte (para o `pcbsim verificar`)


def _casa() -> Path:
    return Path(os.environ.get("PCBSIM_CASA") or Path.home() / ".pcbsim").expanduser()


def caminho_compilada() -> Path:
    sha = hashlib.sha256(FONTE_C.read_bytes()).hexdigest()[:12]
    return _casa() / "ponte" / f"ponte_spice-{sha}{EXT}"


def compilar(destino: Path) -> Path:
    """Compila o `ponte_spice.c` para `destino`. RuntimeError se não houver compilador."""
    cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if not cc:
        raise RuntimeError("sem compilador de C (no Mac: xcode-select --install)")
    destino.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destino.parent) as tmp:
        saida = Path(tmp) / destino.name
        cmd = [cc, "-O2", "-shared", "-fPIC", "-pthread", str(FONTE_C), "-o", str(saida), "-lm"]
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise RuntimeError("a ponte em C não compilou:\n" + (r.stderr or r.stdout)[-2000:])
        os.replace(saida, destino)  # atómico: outro processo nunca vê meia biblioteca
    return destino


def _definir(lib: ctypes.CDLL) -> ctypes.CDLL:
    d, i, cp = ctypes.c_double, ctypes.c_int, ctypes.c_char_p
    pd = ctypes.POINTER(ctypes.c_double)
    for nome, args, res in (
        ("ponte_iniciar", [d, d, d, i], None),
        ("ponte_desativar", [], None),
        ("ponte_parar", [], None),
        ("ponte_fonte", [cp, d], i),
        ("ponte_sonda", [cp], i),
        ("ponte_lancar", [d], None),
        ("ponte_esperar", [d], i),
        ("ponte_fim", [], None),
        ("ponte_tempo", [], d),
        ("ponte_ultimo", [i, pd], i),
        ("ponte_n_amostras", [i], i),
        ("ponte_ler", [i, pd, pd, i], i),
        ("ponte_definir_py", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], None),
    ):
        f = getattr(lib, nome)
        f.argtypes, f.restype = args, res
    return lib


def carregar() -> ctypes.CDLL | None:
    """A ponte carregada, ou None (sem ela, o `cosim.py` faz tudo em Python)."""
    global _carregada, _tentou, erro
    if os.environ.get("PCBSIM_PONTE", "1") == "0":
        erro = "desligada (PCBSIM_PONTE=0)"
        return None
    if _tentou:
        return _carregada
    _tentou = True
    try:
        junto = FONTE_C.with_name("_ponte_spice" + EXT)
        caminho = junto if junto.is_file() else caminho_compilada()
        if not caminho.is_file():
            compilar(caminho)
        _carregada = _definir(ctypes.CDLL(str(caminho)))
    except (OSError, RuntimeError, AttributeError) as e:
        erro = str(e)
        _carregada = None
    return _carregada
