"""Servidor MCP do pcbsim: as ferramentas com que a IA prepara a simulação.

A IA (na app do Claude do utilizador) usa estas ferramentas para ver a placa e
escrever o `.pcb_sim`; a simulação em si nunca chama a IA. O protocolo é o MCP por
stdio (JSON-RPC 2.0, uma mensagem por linha), sem dependências externas.

    pcbsim mcp                 corre o servidor (é a app do Claude que o arranca)
    pcbsim mcp --instalar      acrescenta-o à configuração do Claude Desktop
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tomllib
import traceback
from pathlib import Path

from . import __version__, kicad, projeto_sim

VERSOES = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCOES = """\
pcbsim simula uma PCB desenhada no KiCad com o firmware real do MCU (ESP32/ESP32-S3 no
QEMU, STM32 no Renode). O teu papel é só preparar o projeto de simulação (.pcb_sim);
quem simula é o utilizador, na janela do pcbsim, sem IA.

O pcbsim tira as ligações do cobre e encontra sozinho o MCU, as peças e o que chega
aos conectores, mas NÃO sabe o que o firmware faz com cada pino nem o que vai estar
ligado do lado de fora. Esse é o teu trabalho: um bom .pcb_sim descreve a bancada de
teste (que fonte alimenta a placa, que sinais entram e saem de cada conector, que
nós CAN e sistemas externos existem).

Passos:
1. `inspecionar_placa` na pasta do projeto KiCad: MCU, GPIOs, conectores, periféricos
   encontrados, peças que a biblioteca não reconhece, o que o firmware faz com cada
   GPIO e os "pontos a rever".
2. `formato` (uma vez) para o formato do .pcb_sim e das fichas de peças.
3. `pinos_firmware`: a direção de cada GPIO no código. Um pino de conector ligado
   diretamente a um GPIO aparece como `sinal` (saída) por omissão; se o firmware o lê
   é `entrada` (ou `botao`/`interruptor`), se faz analogRead é `analogico`. Pinos do
   I2C/SPI/UART/TWAI não são sinais do painel.
4. `listar_perifericos`: catálogo de periféricos externos. Num [[externo]] com uma
   ficha do catálogo, escreve `predefinicao = "<id>"` em vez de repetir os valores.
5. Para cada peça que o pcbsim não reconhece, lê a datasheet antes de escrever a
   ficha [[peca]] (`procurar_componente` com o projeto, `ler_datasheet`). Os valores
   elétricos vêm da datasheet, não de memória: põe `datasheet = "<url>"` e, num
   comentário, a página de cada valor. Depois de a ficha dar certo no .pcb_sim, guarda-a
   com `guardar_ficha` (biblioteca do utilizador) para servir nas próximas placas, e
   tira-a do .pcb_sim. O mesmo para as fichas térmicas [[termico]] que faltarem.
6. `criar_pcb_sim` para partir do que foi encontrado (fica no espaço de trabalho,
   ~/Documents/pcbsim-placas/<id>/), depois `escrever_pcb_sim` com o ficheiro completo
   no mesmo caminho. Nunca escrevas na pasta do KiCad nem na do firmware: são do
   utilizador e só se leem.
7. Lê a validação: o `escrever_pcb_sim` não grava um ficheiro com erros; corrige todos os erros e trata cada "ponto a rever" (corrige-o ou
   diz ao utilizador porque fica assim).

Regras:
- Uma só fonte ligada (a entrada principal); as outras com `ligado = false`.
- Cada sinal uma vez: pinos na mesma net são o mesmo sinal.
- Não inventes valores que não estão na placa, no firmware ou numa datasheet (tensão
  do acumulador, capacidade do inversor, IDs CAN...): deixa o valor por omissão e
  pergunta ao utilizador. Diz-lhe o que confirmaste e o que supuseste.
- Em `notas`, resume a bancada que o ficheiro descreve (em português de Portugal).
- As ligações vêm sempre do cobre da PCB: o .pcb_sim nunca muda as pistas.

Modelos 3D (opcional, só para a vista): `modelos3d_em_falta` diz que peças ficam sem
modelo na janela. Se o utilizador tiver o STEP do fabricante (um ficheiro local ou um
endereço direto), `associar_modelo3d` junta-o à biblioteca.
"""


class ErroFerramenta(Exception):
    pass


# ---------------------------------------------------------------------------
# Ferramentas


def _caminho(texto: str) -> Path:
    if not texto:
        raise ErroFerramenta("falta o caminho")
    p = Path(os.path.expanduser(texto)).resolve()
    if not p.exists():
        raise ErroFerramenta(f"{p} não existe")
    return p


def _projeto(alvo: Path):
    from .cli import carregar_projeto

    try:
        return carregar_projeto(alvo)
    except SystemExit as e:  # carregar_projeto fala com o terminal
        raise ErroFerramenta(str(e.code))


def _fora_das_origens(destino: Path, *origens) -> None:
    """Recusa escrever dentro da pasta do KiCad ou da do firmware: são do utilizador e só se leem."""
    from . import espaco

    for o in origens:
        if o is None:
            continue
        o = Path(o)
        o = o.parent if o.is_file() else o
        if espaco._dentro(destino, o):
            raise ErroFerramenta(
                f"não escrevo em {destino}: fica dentro de {o}, a pasta do KiCad ou do firmware, que o pcbsim só lê. "
                f"Escreve no espaço de trabalho ({espaco.raiz()}/<id>/) ou noutra pasta fora dessas.")


def _ambiente(cfg, sch, pcb, usar_cobre):
    from .cli import _build

    nl = kicad.load(sch)
    amb, ver, _, usada = _build(nl, sch, usar_cobre, cfg, pcb)
    return nl, amb, ver, usada


def _texto_ambiente(nl, amb, ver) -> str:
    from .cli import _print_ambiente

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _print_ambiente(nl, amb, ver)
    return buf.getvalue()


def _usos_firmware(fw, amb):
    """O que o firmware faz com cada GPIO (lido no código), ou None sem firmware."""
    if not fw or not Path(fw).is_dir():
        return None
    from . import pinos_firmware

    return pinos_firmware.analisar(fw, amb.mcu.familia if amb.mcu else "esp32")


def _texto_rever(pontos: list[str]) -> str:
    if not pontos:
        return ""
    return "\nPontos a rever (não impedem a simulação, mas o ficheiro provavelmente não descreve bem a placa):\n" + \
        "\n".join(f"- {p}" for p in pontos) + "\n"


def _resumo(cfg, sch, pcb, fw, usar_cobre) -> tuple[str, int]:
    nl, amb, ver, usada = _ambiente(cfg, sch, pcb, usar_cobre)
    from .cli import so_circuito

    circuito = so_circuito(amb)  # placa sem MCU que se simula só pelo circuito
    erros = sum(a.gravidade == "erro" for a in amb.avisos) + (amb.mcu is None and not circuito)
    linhas = [
        f"Ficheiro: {cfg.caminho}" if cfg.caminho else "",
        f"Firmware: {fw or '(não indicado)'}{' · env ' + cfg.env if cfg.env else ''}",
    ]
    if cfg.pecas:
        linhas.append(f"Fichas de peças no ficheiro: {', '.join(p.get('id', '?') for p in cfg.pecas)}")
    texto = "\n".join(x for x in linhas if x) + "\n" + _texto_ambiente(nl, amb, ver)
    from . import revisao

    pontos = revisao.rever(amb, usada, cfg.externos, _usos_firmware(fw, amb))
    texto += _texto_rever(pontos)
    texto += f"\nResultado: {'sem erros' if not erros else f'{erros} erro(s)'}" + (f", {len(pontos)} ponto(s) a rever" if pontos else "") + ("" if amb.mcu else " (sem MCU: simula-se só o circuito)" if circuito else " (não encontrei o MCU)")
    return texto, erros


def t_formato(_: dict) -> str:
    """O formato do .pcb_sim e das fichas de peças."""
    raiz = Path(__file__).resolve().parents[2]
    partes = []
    doc = raiz / "docs" / "formato-pcb_sim.md"
    partes.append(doc.read_text(encoding="utf-8") if doc.exists() else "(docs/formato-pcb_sim.md não está instalado)")
    from importlib import resources

    bib = resources.files("pcbsim").joinpath("biblioteca")
    partes.append(bib.joinpath("LEIA-ME.md").read_text(encoding="utf-8"))
    partes.append(bib.joinpath("perifericos").joinpath("LEIA-ME.md").read_text(encoding="utf-8"))
    ex = bib.joinpath("reles.toml").read_text(encoding="utf-8")
    partes.append("Exemplo de ficha da biblioteca (reles.toml):\n\n```toml\n" + ex.strip() + "\n```")
    return "\n\n---\n\n".join(partes)


def t_listar_perifericos(a: dict) -> str:
    """O catálogo de periféricos (do pcbsim, do utilizador e, com `projeto`, do projeto)."""
    from . import perifericos

    pasta = None
    if a.get("projeto"):
        alvo = _caminho(a["projeto"])
        pasta = alvo if alvo.is_dir() else alvo.parent
    cat = perifericos.catalogo(pasta)
    linhas, atual = [], None
    for f in cat.lista():
        if f.categoria != atual:
            atual = f.categoria
            linhas.append(f"\n## {perifericos.CATEGORIAS[atual]}")
        par = json.dumps(f.parametros, ensure_ascii=False)
        extra = f" Datasheet: {f.datasheet}" if f.datasheet else ""
        origem = "" if f.origem == "pcbsim" else f" [ficha do {f.origem}: {f.ficheiro}]"
        linhas.append(f"- `{f.id}` ({f.motor}): {f.nome}. Parâmetros: {par}.{origem} {f.descricao}{extra}".rstrip())
    texto = "\n".join(linhas).strip()
    texto += (
        "\n\nUso: num [[externo]], `predefinicao = \"<id>\"` (o tipo e os parâmetros vêm da ficha; os `parametros` "
        "do [[externo]] sobrepõem-se). Formato das fichas: ferramenta `formato`."
    )
    if cat.erros:
        texto += "\n\nFichas com erros (não entram no catálogo):\n" + "\n".join(f"- {e}" for e in cat.erros)
    return texto


def t_procurar_componente(a: dict) -> str:
    """Procura no índice local de componentes e datasheets."""
    from . import componentes

    texto, mpn, projeto = (a.get("texto") or "").strip(), (a.get("mpn") or "").strip(), (a.get("projeto") or "").strip()
    if not (texto or mpn or projeto):
        raise ErroFerramenta("diz o que procurar: texto, mpn ou projeto")
    chave = None
    if projeto:
        cfg, sch, pcb, fw, usar = _projeto(_caminho(projeto))
        nl, amb, _, _ = _ambiente(cfg, sch, pcb, usar)
        erro = componentes.registar_seguro(nl, sch, amb.pecas)
        if erro:
            raise ErroFerramenta(erro)
        chave = sch.resolve()
    try:
        with componentes.Indice() as ind:
            if texto:
                res = ind.procurar(texto, mpn=mpn)
                if chave is not None:
                    res = [c for c in res if any(p["projeto"] == str(chave) for p in c["projetos"])]
            elif mpn:
                c = ind.componente(mpn)
                res = [c] if c else []
            else:
                res = ind.listar(projeto=chave)
            onde = ind.pasta
    except componentes.ErroComponentes as e:
        raise ErroFerramenta(str(e))
    if not res:
        dica = (" Os componentes entram no índice quando se abre ou importa um projeto (ou com `procurar_componente` e "
                "`projeto`); uma datasheet que não esteja lá lê-se com `ler_datasheet` e `url`.")
        return "Nada encontrado." + dica
    cab = f"{len(res)} componente(s) no índice local ({onde})."
    corpo = "\n\n".join(componentes.descrever(c) for c in res)
    return f"{cab}\n\n{corpo}\n\nPara ler páginas de uma datasheet: `ler_datasheet` com o mpn e as páginas (ex.: \"1-3\")."


def t_ler_datasheet(a: dict) -> str:
    """O texto de páginas da datasheet de um componente (descarrega-a se for preciso)."""
    from . import componentes

    mpn = (a.get("mpn") or "").strip()
    if not mpn:
        raise ErroFerramenta("falta o mpn")
    ficheiro = (a.get("ficheiro") or "").strip()
    if ficheiro:
        ficheiro = str(_caminho(ficheiro))
    try:
        with componentes.Indice() as ind:
            c = ind.obter(mpn, url=(a.get("url") or "").strip() or None, ficheiro=ficheiro or None)
            c, paginas = ind.ler(mpn, str(a.get("paginas") or ""))
    except componentes.ErroComponentes as e:
        raise ErroFerramenta(str(e))
    ds = c["datasheet"]
    cab = [f"{c['mpn']}{' · ' + c['fabricante'] if c['fabricante'] else ''}: datasheet com {ds['paginas']} página(s).",
           f"PDF local: {ds['ficheiro']}" + (f" (de {ds['url']})" if ds["url"] else "")]
    corpo, total = [], 0
    for n, texto in paginas:
        if total + len(texto) > componentes.MAX_CARACTERES and corpo:
            corpo.append(f"(parei antes da página {n}: o texto já ia longo; pede as seguintes noutra leitura)")
            break
        corpo.append(f"--- página {n} ---\n{texto or '(sem texto: a página pode ser só uma imagem)'}")
        total += len(texto)
    rodape = ("\n\nPara outras páginas: `ler_datasheet` com paginas (ex.: \"10-14\"). Para encontrar uma palavra na "
              "datasheet: `procurar_componente` com texto e mpn. Ao escrever uma ficha [[peca]] com estes valores, "
              "põe `datasheet = \"<url>\"` e, em cada valor, de que página veio.")
    return "\n".join(cab) + "\n\n" + "\n\n".join(corpo) + rodape


def t_inspecionar_placa(a: dict) -> str:
    """Tudo o que a IA precisa de saber sobre a placa para escrever o .pcb_sim."""
    alvo = _caminho(a.get("projeto", ""))
    cfg, sch, pcb, fw, usar = _projeto(alvo)
    nl, amb, ver, usada = _ambiente(cfg, sch, pcb, usar)
    from . import componentes

    componentes.registar_seguro(nl, sch, amb.pecas)
    faltam = []
    for ref in amb.nao_reconhecidas:
        c = usada.components[ref]
        d = componentes.dados_de(nl.components.get(ref, c), sch.parent)
        faltam.append({
            "ref": ref, "valor": c.value, "lib": c.lib_id, "footprint": c.footprint,
            "mpn": d.mpn if d else "", "datasheet": d.url if d else "",
            "pinos": {n: {"nome": p.name, "net": p.net} for n, p in c.pins.items()},
        })
    dados = {
        "esquematico": str(sch),
        "pcb": str(pcb) if pcb else None,
        "firmware": str(fw) if fw else None,
        "pcb_sim": str(cfg.caminho) if cfg.caminho and cfg.caminho.exists() else None,
        "ligacoes": "cobre" if usar else "esquema",
        "mcu": {"ref": amb.mcu.ref, "modelo": amb.mcu.modelo, "gpio_por_pino": amb.mcu.gpio_por_pino} if amb.mcu else None,
        "alimentacao": amb.rails,
        "conectores": projeto_sim.conectores(usada, amb.mcu),
        "externos_encontrados": projeto_sim.externos_atuais(amb),
        "pecas_por_descrever": faltam,
        "tipos_de_externo": projeto_sim.TIPOS,
    }
    from . import revisao

    usos = _usos_firmware(fw, amb)
    if usos is not None:
        dados["gpios_no_firmware"] = {str(g): usos.direcao(g) for g in usos.por_gpio()}
    texto = _texto_ambiente(nl, amb, ver) + _texto_rever(revisao.rever(amb, usada, cfg.externos, usos))
    if usos is not None:
        texto += "\nGPIOs no código do firmware (pinos_firmware tem os pormenores):\n" + usos.texto() + "\n"
    return texto + "\nDados (JSON):\n" + json.dumps(dados, ensure_ascii=False, indent=1, default=str)


def t_pinos_firmware(a: dict) -> str:
    """O que o firmware faz com cada GPIO, comparado com o .pcb_sim."""
    alvo = _caminho(a.get("projeto", ""))
    cfg, sch, pcb, fw, usar = _projeto(alvo)
    if a.get("firmware"):
        fw = _caminho(a["firmware"])
    if not fw:
        raise ErroFerramenta("não encontrei o firmware do projeto; indica a pasta em firmware")
    _, amb, _, usada = _ambiente(cfg, sch, pcb, usar)
    usos = _usos_firmware(fw, amb)
    if usos is None:
        raise ErroFerramenta(f"{fw} não é uma pasta")
    from . import revisao

    texto = usos.texto()
    ligados = {}
    for p in amb.perifericos:
        if p.gpio >= 0:
            ligados.setdefault(p.gpio, []).append(f"{p.ref} ({p.tipo}{', ' + p.conector if p.conector else ''})")
    linhas = []
    for g in usos.por_gpio():
        linhas.append(f"- GPIO{g} [{usos.direcao(g)}]: " + (", ".join(ligados[g]) if g in ligados else "nada no .pcb_sim nem na placa"))
    texto += "\n\nO que está em cada um desses GPIOs na simulação:\n" + "\n".join(linhas)
    texto += _texto_rever(revisao.rever(amb, usada, cfg.externos, usos))
    return texto + ("\nÉ uma leitura por padrões do código (pinMode, digitalRead/Write, analogRead, gpio_config, Wire/SPI/Serial.begin, "
                    "TWAI...); confirma no código o que ficou em \"não resolvidos\".")


def t_criar_pcb_sim(a: dict) -> str:
    """Escreve o .pcb_sim com o que o pcbsim encontra sozinho na placa.

    Por omissão no espaço de trabalho (~/Documents/pcbsim-placas/<id>/): a pasta do
    KiCad e a do firmware só são lidas. Com `destino`, num sítio à escolha."""
    from . import componentes, espaco
    from .cli import build_environment, find_pcb, find_project

    pasta = _caminho(a.get("projeto", ""))
    if pasta.is_file():
        pasta = pasta.parent
    try:
        sch, fw = find_project(pasta, exigir_firmware=False)
    except SystemExit as e:
        raise ErroFerramenta(str(e.code))
    pcb = find_pcb(sch)
    nome = a.get("nome") or None
    if not a.get("destino"):
        esp = espaco.Espaco.carregar()
        for p in esp.projetos:
            if Path((p.get("origem") or {}).get("pasta") or "/nao/existe").resolve() == pasta and any(Path(pl["pcb_sim"]).exists() for pl in p["placas"]):
                f = next(Path(pl["pcb_sim"]) for pl in p["placas"] if Path(pl["pcb_sim"]).exists())
                if not a.get("substituir"):
                    raise ErroFerramenta(f"este projeto já está no espaço de trabalho: {f}. Lê-o com ler_pcb_sim, ou passa "
                                         "substituir=true para o refazer com o que o pcbsim encontra")
                a = {**a, "destino": str(f)}
                break
        else:
            try:
                proj = esp.importar_kicad(pasta, nome=nome)
            except espaco.ErroEspaco as e:
                raise ErroFerramenta(str(e))
            esp.guardar()
            f = Path(proj["placas"][0]["pcb_sim"])
            return f"Criado {f} (espaço de trabalho do pcbsim; aparece no Início).\n\n```toml\n{f.read_text(encoding='utf-8')}```"
    destino = Path(os.path.expanduser(a["destino"])).resolve()
    if destino.suffix != projeto_sim.EXTENSAO:
        destino = destino / f"{nome or pasta.name}{projeto_sim.EXTENSAO}"
    if not destino.parent.is_dir():
        raise ErroFerramenta(f"a pasta {destino.parent} não existe")
    _fora_das_origens(destino, pasta, sch.parent, pcb.parent if pcb else None, fw)
    cfg = projeto_sim.novo(destino.parent, sch, pcb, fw, nome or destino.stem)
    cfg.caminho = destino
    if destino.exists() and not a.get("substituir"):
        raise ErroFerramenta(f"{destino} já existe: lê-o com ler_pcb_sim, ou passa substituir=true")
    nl = kicad.load(sch)
    amb, _, _ = build_environment(nl, sch, pcb is not None, cfg, pcb)
    cfg.externos = projeto_sim.externos_para_criar(amb, fw)
    f = projeto_sim.guardar(cfg)
    componentes.registar_seguro(nl, sch, amb.pecas)
    return f"Criado {f}.\n\n```toml\n{f.read_text(encoding='utf-8')}```"


def t_ler_pcb_sim(a: dict) -> str:
    """Conteúdo de um .pcb_sim e o ambiente que dá."""
    f = _caminho(a.get("caminho", ""))
    if f.is_dir():
        f = projeto_sim.encontrar(f) or f
    if f.suffix != projeto_sim.EXTENSAO:
        raise ErroFerramenta(f"não encontrei um {projeto_sim.EXTENSAO} em {f}")
    cfg, sch, pcb, fw, usar = _projeto(f)
    texto, _ = _resumo(cfg, sch, pcb, fw, usar)
    return f"```toml\n{f.read_text(encoding='utf-8')}```\n\nValidação:\n{texto}"


def t_validar_pcb_sim(a: dict) -> str:
    """Valida um .pcb_sim sem o mudar."""
    f = _caminho(a.get("caminho", ""))
    cfg, sch, pcb, fw, usar = _projeto(f)
    return _resumo(cfg, sch, pcb, fw, usar)[0]


def t_escrever_pcb_sim(a: dict) -> str:
    """Valida e escreve um .pcb_sim completo (texto TOML)."""
    destino = Path(os.path.expanduser(a.get("caminho", ""))).resolve()
    if destino.suffix != projeto_sim.EXTENSAO:
        raise ErroFerramenta(f"o caminho tem de acabar em {projeto_sim.EXTENSAO}")
    if not destino.parent.is_dir():
        raise ErroFerramenta(f"a pasta {destino.parent} não existe")
    conteudo = a.get("conteudo", "")
    try:
        doc = tomllib.loads(conteudo)
    except tomllib.TOMLDecodeError as e:
        raise ErroFerramenta(f"TOML inválido: {e}")
    try:
        cfg = projeto_sim.de_dict(doc, destino)
    except projeto_sim.ErroPcbSim as e:
        raise ErroFerramenta(f"{destino.name}: {e}")
    sch = cfg.esquematico_path
    if sch is None or not sch.exists():
        raise ErroFerramenta(f"o esquemático {cfg.esquematico!r} não existe (os caminhos são relativos ao .pcb_sim)")
    pcb = cfg.pcb_path if cfg.pcb else None
    if pcb is not None and not pcb.exists():
        raise ErroFerramenta(f"a PCB {cfg.pcb!r} não existe")
    from .cli import pcb_do_ficheiro

    # Como o carregar_projeto: sem `pcb =`, a PCB ao lado do esquemático (com aviso), e um erro
    # se não houver nenhuma com ligacoes = "cobre" (nunca o esquemático em silêncio).
    pcb = pcb_do_ficheiro(cfg, sch, pcb)
    texto, erros = _resumo(cfg, sch, pcb, cfg.firmware_path, cfg.ligacoes == "cobre")
    if a.get("apenas_validar"):
        return "Não escrevi nada (apenas_validar).\n\n" + texto
    _fora_das_origens(destino, sch.parent, pcb.parent if pcb else None, cfg.firmware_path)
    if destino.exists() and not a.get("substituir", True):
        raise ErroFerramenta(f"{destino} já existe e substituir=false")
    if erros and not a.get("forcar"):
        raise ErroFerramenta(f"não escrevi {destino}: tem {erros} erro(s). Corrige-os e volta a escrever (ou passa "
                             f"forcar = true para o gravar mesmo assim e dizer ao utilizador o que ficou por corrigir).\n\n{texto}")
    tmp = destino.with_name(destino.name + ".tmp")
    tmp.write_text(conteudo if conteudo.endswith("\n") else conteudo + "\n", encoding="utf-8")
    os.replace(tmp, destino)
    aviso = "" if not erros else "\nAtenção: ficou escrito com erros (forcar = true); corrige-os e volta a escrever."
    return f"Escrito {destino}.{aviso}\n\n{texto}"


def t_guardar_ficha(a: dict) -> str:
    """Guarda uma ficha [[peca]] ou [[termico]] na biblioteca do utilizador ou do projeto."""
    from datetime import date

    from . import biblioteca, espaco, termica

    tipo = a.get("tipo")
    if tipo not in ("peca", "termico"):
        raise ErroFerramenta("tipo é \"peca\" ou \"termico\"")
    conteudo = a.get("conteudo") or ""
    try:
        doc = tomllib.loads(conteudo)
    except tomllib.TOMLDecodeError as e:
        raise ErroFerramenta(f"TOML inválido: {e}")
    fichas, outros = doc.get(tipo), [k for k in doc if k != tipo]
    if outros or not isinstance(fichas, list) or len(fichas) != 1:
        raise ErroFerramenta(f"o conteudo tem de ter uma só [[{tipo}]] e mais nada"
                             + (f" (tem também: {', '.join(outros)})" if outros else ""))
    d = fichas[0]
    try:
        f = biblioteca.validar_ficha(d) if tipo == "peca" else termica.ficha(d, "ficha nova")
    except (biblioteca.ErroFicha, termica.ErroFicha) as e:
        raise ErroFerramenta(str(e))
    if tipo == "termico" and not biblioteca._ID.fullmatch(f.id):
        raise ErroFerramenta(f"id {f.id!r} inválido: letras, algarismos, _, . e - (até 80)")

    onde = a.get("biblioteca") or "utilizador"
    if onde not in ("utilizador", "projeto"):
        raise ErroFerramenta("biblioteca é \"utilizador\" ou \"projeto\"")
    cfg = sch = None
    if a.get("projeto"):
        cfg, sch, _, _, _ = _projeto(_caminho(a["projeto"]))
    if onde == "projeto":
        if cfg is None:
            raise ErroFerramenta("com biblioteca = \"projeto\", indica o projeto (o .pcb_sim)")
        if not (cfg.caminho and cfg.caminho.exists()):
            raise ErroFerramenta("a biblioteca do projeto fica ao lado do .pcb_sim, e este projeto ainda não o tem (criar_pcb_sim)")
        base = cfg.pasta / (biblioteca.PROJECT_DIR if tipo == "peca" else termica.PASTA_PROJETO)
        for o in (sch.parent, cfg.firmware_path):  # a pasta do KiCad e a do firmware só se leem
            if o is not None and espaco._dentro(base, Path(o)):
                raise ErroFerramenta(f"não escrevo em {base}: fica dentro de {o}, a pasta do KiCad ou do firmware, que o "
                                     "pcbsim só lê. Guarda a ficha na biblioteca do utilizador (biblioteca = \"utilizador\").")
    else:
        base = biblioteca.dir_utilizador() if tipo == "peca" else termica.dir_utilizador()
    destino = base / f"{f.id}.toml"
    if destino.exists() and not a.get("substituir"):
        raise ErroFerramenta(f"{destino} já existe: passa substituir = true para a trocar")
    base.mkdir(parents=True, exist_ok=True)
    cabeca = f"# Ficha escrita pela IA (pcbsim mcp, guardar_ficha) em {date.today().isoformat()}.\n"
    tmp = destino.with_name(destino.name + ".tmp")
    tmp.write_text(cabeca + conteudo.strip() + "\n", encoding="utf-8")
    os.replace(tmp, destino)

    linhas = [f"Guardada {destino} ({'peça' if tipo == 'peca' else 'térmica'} {f.id!r})."]
    if tipo == "peca" and not d.get("datasheet"):
        linhas.append("Atenção: a ficha não tem `datasheet`; põe o endereço e, num comentário, a página de cada valor.")
    if tipo == "termico" and not d.get("fonte"):
        linhas.append("Atenção: a ficha não tem `fonte` (de onde vêm o θJA e a T máx.).")
    if cfg is not None:
        nl = kicad.load(sch)
        from .cli import _pastas_biblioteca

        if tipo == "peca":
            bib = biblioteca.Biblioteca.carregar(_pastas_biblioteca(cfg, sch), extras=cfg.pecas)
            usam = [c.ref for c in nl.components.values() if (r := bib.identificar(c)) and r.peca.id == f.id]
            if any(p.get("id") == f.id for p in cfg.pecas):
                linhas.append(f"O .pcb_sim tem uma [[peca]] com o id {f.id!r}, que ganha a esta: tira-a de lá com escrever_pcb_sim.")
        else:
            cat = termica.catalogo(cfg.pasta if cfg.caminho else sch.parent)
            usam = [c.ref for c in nl.components.values() if (x := cat.para(c)) and x.id == f.id]
        linhas.append(f"Neste projeto usam-na: {', '.join(sorted(usam, key=biblioteca._natural)) if usam else 'nenhum componente (o reconhecer não bate, ou outra ficha ganha)'}.")
    return "\n".join(linhas)


def _placa_com_modelos(alvo: Path):
    """(cfg, sch, pcb, placa, nl, associações) com os modelos associados à mão já postos."""
    from . import kicad_pcb, modelos3d
    from .cli import find_pcb

    cfg, sch, pcb, _, _ = _projeto(alvo)
    pcb = pcb or find_pcb(sch)
    if pcb is None:
        raise ErroFerramenta(f"não há .kicad_pcb ao lado de {sch.name}: sem placa não há modelos 3D")
    placa = kicad_pcb.parse_pcb(pcb)
    nl = kicad.load(sch)
    ass = modelos3d.associacoes(cfg.pasta)
    modelos3d.aplicar(placa, cfg.pasta, modelos3d.mpns(nl, sch.parent), ass)
    return cfg, sch, pcb, placa, nl, ass


def t_modelos3d_em_falta(a: dict) -> str:
    """Peças sem modelo 3D na janela, e de onde vem o modelo das outras."""
    from . import modelos3d

    cfg, sch, pcb, placa, nl, ass = _placa_com_modelos(_caminho(a.get("projeto", "")))
    itens = modelos3d.estado(placa, pcb.parent)
    mpns = modelos3d.mpns(nl, sch.parent)
    faltam = [{**i, "mpn": mpns.get(i["ref"], "")} for i in itens if i["estado"] in modelos3d.FALTAM]
    contagem = {k: n for k in modelos3d.ESTADOS if (n := sum(1 for i in itens if i["estado"] == k))}
    linhas = [f"{pcb.name}: {len(itens)} componente(s) montado(s)."]
    linhas += [f"- {modelos3d.ESTADOS[k]}: {n}" for k, n in contagem.items()]
    if not faltam:
        linhas.append("Todos têm modelo 3D.")
    for e in ass.erros:
        linhas.append(f"Erro na biblioteca de modelos: {e}")
    dados = {
        "faltam": faltam,
        "associados": [i for i in itens if i["estado"] == "associado"],
        "biblioteca_utilizador": str(modelos3d.dir_utilizador()),
        "biblioteca_projeto": str(modelos3d.dir_projeto(cfg.pasta)),
        "pcb_sim": str(cfg.caminho) if cfg.caminho and cfg.caminho.exists() else None,
    }
    return "\n".join(linhas) + "\n\nDados (JSON):\n" + json.dumps(dados, ensure_ascii=False, indent=1)


def t_associar_modelo3d(a: dict) -> str:
    """Junta um modelo STEP/VRML à biblioteca e associa-o a um footprint, MPN ou referência."""
    from . import modelos3d

    para, footprint, ref = a.get("para") or "", a.get("footprint") or "", a.get("ref") or ""
    biblioteca = a.get("biblioteca") or "utilizador"
    if biblioteca not in ("utilizador", "projeto"):
        raise ErroFerramenta("biblioteca é \"utilizador\" ou \"projeto\"")
    cfg = sch = placa = nl = None
    if a.get("projeto"):
        cfg, sch, _, placa, nl, _ = _placa_com_modelos(_caminho(a["projeto"]))
    elif para or ref or biblioteca == "projeto":
        raise ErroFerramenta("com para, ref ou biblioteca = \"projeto\", indica o projeto")
    if para:
        fp = next((c for c in placa["componentes"] if c["ref"] == para), None)
        if fp is None:
            raise ErroFerramenta(f"não há {para} na placa")
        if not fp["lib"]:
            raise ErroFerramenta(f"o {para} não tem footprint; usa ref = \"{para}\" (biblioteca do projeto)")
        footprint = fp["lib"]
    pasta = None
    if biblioteca == "projeto" or ref:
        if not (cfg.caminho and cfg.caminho.exists()):
            raise ErroFerramenta("a biblioteca do projeto fica ao lado do .pcb_sim, e este projeto ainda não o tem (criar_pcb_sim)")
        pasta = cfg.pasta
        _fora_das_origens(modelos3d.dir_projeto(pasta), sch.parent, cfg.firmware_path)
    try:
        assoc = modelos3d.importar(
            a.get("ficheiro") or "", footprint=footprint, mpn=a.get("mpn") or "", ref=ref, pasta_projeto=pasta,
            offset=a.get("offset_mm"), rotacao=a.get("rotacao_graus"), escala=a.get("escala"),
            substituir=bool(a.get("substituir")),
        )
    except modelos3d.JaAssociado as e:
        raise ErroFerramenta(f"{e}; para o trocar, passa substituir = true")
    except modelos3d.ErroModelo as e:
        raise ErroFerramenta(str(e))
    texto = f"Associado: {assoc.descrever()}\nFicheiro: {assoc.caminho}\nEntrada em {assoc.toml}."
    if placa is not None:
        modelos3d.aplicar(placa, cfg.pasta, modelos3d.mpns(nl, sch.parent))
        usam = [c["ref"] for c in placa["componentes"] if (c.get("modelos") or [{}])[0].get("ficheiro") == str(assoc.caminho)]
        texto += f"\nNeste projeto usam-no: {', '.join(usam) if usam else 'nenhum componente (outra associação ganha a esta?)'}."
    return texto + ("\nSe ficar fora do sítio na janela, acerta offset_mm e rotacao_graus (como no KiCad) e volta a associar "
                    "com substituir = true, ou edita o modelos3d.toml.")


def _solucao(a: dict):
    """Placa, ambiente e solução DC com os níveis de GPIO pedidos (para medir e temperaturas)."""
    alvo = _caminho(a.get("projeto", ""))
    cfg, sch, pcb, fw, usar = _projeto(alvo)
    _, amb, _, _ = _ambiente(cfg, sch, pcb, usar)
    placa = amb.dc
    if placa is None:
        raise ErroFerramenta("não consegui montar o circuito da placa")
    niveis = {}
    for g, v in (a.get("gpios") or {}).items():
        try:
            niveis[int(str(g).upper().removeprefix("GPIO"))] = str(v).lower() if str(v).lower() in ("0", "1", "z") else "z"
        except ValueError:
            raise ErroFerramenta(f"GPIO inválido: {g}") from None
    en = amb.energia
    est = en.passo({g: niveis.get(g, "z") for g in en.consumo_gpio}) if en is not None else None
    tensoes = est.tensoes if est is not None else None
    if amb.alimentacao:
        tensoes = {n: 0.0 for n in placa.rails}
    return amb, placa, niveis, placa.resolver(niveis, tensoes, est)


def t_temperaturas(a: dict) -> str:
    """Câmara térmica: temperatura de cada peça em regime permanente."""
    from . import termica

    ta = a.get("ambiente_c")
    if ta is not None and (isinstance(ta, bool) or not isinstance(ta, (int, float)) or not -60 <= ta <= 200):
        raise ErroFerramenta(f"ambiente_c tem de ser um número entre -60 e 200 °C (deu {ta!r})")
    amb, _, niveis, sol = _solucao(a)
    temps = amb.termica.calcular(sol, float(ta) if isinstance(ta, (int, float)) else None)
    n = lambda x, c=1: f"{x:.{c}f}".replace(".", ",")  # noqa: E731
    linhas = [f"Ambiente {n(float(ta) if isinstance(ta, (int, float)) else amb.termica.t_ambiente)} °C · "
              f"GPIOs: {', '.join(f'GPIO{g}={v}' for g, v in sorted(niveis.items())) or 'todos em entrada'}"]
    for ref, d in sorted(temps.items(), key=lambda kv: -(kv[1].get("t_c") or 0)):
        if d.get("t_c") is None:
            linhas.append(f"{ref}: {n(d['p_w'] * 1000)} mW, sem ficha térmica")
        else:
            viz = f", +{n(d['vizinhos_c'])} °C das vizinhas" if d.get("vizinhos_c", 0) >= 0.05 else ""
            linhas.append(f"{ref}: {n(d['t_c'])} °C ({n(d['p_w'] * 1000)} mW{viz}, máx. {n(d['t_max_c'], 0)} °C, ficha {d['ficha']}){' · ' + d['estado'].upper() if d['estado'] != 'ok' else ''}")
    ult = amb.termica.ultima
    if ult is not None:
        ta_ = float(ta) if isinstance(ta, (int, float)) else amb.termica.t_ambiente
        m = ult.mapa(ta_)
        linhas.append(f"Placa (grelha de {n(m['h'], 2)} mm): {n(m['min_c'])} a {n(m['max_c'])} °C")
    elif amb.termica._sem_grelha:
        linhas.append(f"Sem grelha térmica ({amb.termica._sem_grelha}): cada peça como se estivesse sozinha.")
    for av in termica.avisos(temps):
        linhas.append(f"[{av.gravidade}] {av.mensagem}")
    for av in amb.avisos:
        if av.mensagem.startswith("Ficha térmica ignorada"):
            linhas.append(f"[{av.gravidade}] {av.mensagem}")
    return "\n".join(linhas)


def t_netlist_spice(a: dict) -> str:
    """Netlist SPICE da placa pelo cobre; com `analise`, o resultado do ngspice."""
    from .cli import spice_do_projeto

    try:
        niveis = {int(str(g).upper().removeprefix("GPIO")): str(v).lower() for g, v in (a.get("gpios") or {}).items()}
    except (ValueError, AttributeError):
        raise ErroFerramenta('gpios é um objeto {"2": "1", "4": "0", "5": "z"}') from None
    if any(v not in ("0", "1", "z") for v in niveis.values()):
        raise ErroFerramenta('o nível de cada GPIO é "0", "1" ou "z"')
    fechados = {ref: True for ref in a.get("fechados") or []}
    ns = spice_do_projeto(a["projeto"], niveis, fechados)
    partes = [ns.texto]
    if ns.omitidos:
        partes.append("Fora da simulação (precisam de modelo SPICE na ficha [peca.spice] ou de campos Sim.* no esquemático): "
                      + ", ".join(f"{k} ({v})" for k, v in sorted(ns.omitidos.items())))
    partes += [f"Aviso: {x}" for x in ns.avisos]
    if a.get("analise"):
        from . import spice

        r = spice.Ngspice.carregar().correr(ns.texto, str(a["analise"]))
        if r.plot.startswith("op"):
            linhas = []
            for net, no in sorted(ns.nos.items()):
                if no != "0" and no.lower() in {k.lower() for k in r.vetores}:
                    linhas.append(f"{net}: {r[no][0]:.4f} V".replace(".", ","))
            partes.append("Ponto de funcionamento (ngspice):\n" + "\n".join(linhas))
        else:
            partes.append(f"{r.plot}: {len(r.vetores)} vetores")
    return "\n\n".join(partes)


def t_medir(a: dict) -> str:
    """Multímetro sobre a solução DC da placa (sem correr o firmware)."""
    from . import multimetro

    amb, placa, niveis, sol = _solucao(a)
    modo = a.get("modo") or "v"
    try:
        m = multimetro.medir(placa, sol, modo, a.get("vermelha") or "", a.get("preta") or None, a.get("ref") or "")
    except multimetro.ErroMedida as e:
        raise ErroFerramenta(str(e))
    if m.modo == "a":
        linha = f"Corrente no {m.ref}: {m.texto}"
    else:
        linha = f"{m.texto} entre {m.vermelha.lstrip('/')} (vermelha) e {m.preta.lstrip('/')} (preta)"
    if m.modo == "continuidade":
        linha += " · apita" if m.bip else " · não apita"
    if m.nota:
        linha += f"\n{m.nota}"
    if m.modo in ("v", "a"):
        linha += f"\nGPIOs: {', '.join(f'GPIO{g}={v}' for g, v in sorted(niveis.items())) or 'todos'}" + (" (os outros em entrada)" if niveis else " em entrada")
        if amb.alimentacao:
            linha += f"\nA placa não tem energia: {amb.alimentacao}"
    return linha + "\n" + json.dumps(m.para_dict(), ensure_ascii=False)


_P = lambda d: {"type": "string", "description": d}  # noqa: E731
_TRES = lambda d: {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": d}  # noqa: E731

FERRAMENTAS = {
    "formato": (t_formato, "Formato do ficheiro .pcb_sim, das fichas de peças [[peca]] e das fichas de periféricos [[periferico]], com um exemplo. Lê uma vez antes de escrever.", {}, []),
    "listar_perifericos": (
        t_listar_perifericos,
        "Catálogo de periféricos externos (fontes de bancada, USB, baterias, botões, potenciómetros, LEDs, ecrãs e sensores I2C...), "
        "por categoria, com o id a usar em `predefinicao` num [[externo]] e os parâmetros de cada ficha.",
        {"projeto": _P("Pasta do projeto ou .pcb_sim, para incluir as fichas do projeto (opcional)")},
        [],
    ),
    "procurar_componente": (
        t_procurar_componente,
        "Procura no índice local de componentes e datasheets (peças dos projetos abertos, com MPN, fabricante, descrição, "
        "ficha do pcbsim e o texto das datasheets já descarregadas). Com `projeto`, junta as peças desse projeto e, sem "
        "texto, lista-as. Com `mpn` e `texto`, procura só na datasheet desse componente (diz em que páginas).",
        {"texto": _P("Palavras a procurar (todas na mesma página), ex.: \"dropout voltage\" ou \"AMS1117\""),
         "mpn": _P("MPN de um componente (opcional)"),
         "projeto": _P("Pasta do projeto ou .pcb_sim (opcional)")},
        [],
    ),
    "ler_datasheet": (
        t_ler_datasheet,
        "Lê páginas da datasheet de um componente (texto extraído do PDF). Descarrega o PDF do campo Datasheet do "
        "esquemático na primeira vez e guarda-o em ~/.pcbsim/componentes. Se o esquemático não tiver o endereço, "
        "dá `url` (de um PDF do fabricante) ou `ficheiro` (PDF já descarregado). Máx. 20 páginas por leitura.",
        {"mpn": _P("MPN (ou valor) do componente, ex.: \"AMS1117-3.3\""),
         "paginas": _P("Páginas, ex.: \"1-3,7\" (por omissão, 1-3)"),
         "url": _P("Endereço http(s) do PDF, se o esquemático não o tiver (opcional)"),
         "ficheiro": _P("Caminho de um PDF local (opcional)")},
        ["mpn"],
    ),
    "guardar_ficha": (
        t_guardar_ficha,
        "Guarda uma ficha de peça [[peca]] (de uma peça que a biblioteca não reconhece) ou uma ficha térmica [[termico]] "
        "na biblioteca, para valer nas próximas placas em vez de ficar só neste .pcb_sim. Valida-a antes (id, tipo, "
        "reconhecer, expressões regulares) e diz que componentes do projeto passam a usá-la. Por omissão fica na "
        "biblioteca do utilizador (~/.pcbsim/biblioteca/); com biblioteca = \"projeto\", ao lado do .pcb_sim.",
        {"tipo": {"type": "string", "enum": ["peca", "termico"], "description": "Que ficha é"},
         "conteudo": _P("Uma só [[peca]] ou [[termico]] em TOML, no formato da ferramenta `formato`, com datasheet/fonte e a página de cada valor"),
         "projeto": _P("Pasta do projeto ou .pcb_sim: diz que peças a usam (obrigatório com biblioteca = \"projeto\")"),
         "biblioteca": {"type": "string", "enum": ["utilizador", "projeto"], "description": "Onde guardar (por omissão, utilizador)"},
         "substituir": {"type": "boolean", "description": "Troca uma ficha com o mesmo id já guardada (por omissão, não)"}},
        ["tipo", "conteudo"],
    ),
    "modelos3d_em_falta": (
        t_modelos3d_em_falta,
        "Peças da placa que ficam sem modelo 3D na janela (o footprint não indica nenhum, ou o que indica não existe), "
        "com o footprint e o MPN de cada uma, e de onde vem o modelo das outras (KiCad, biblioteca oficial, associado à mão).",
        {"projeto": _P("Pasta do projeto ou .pcb_sim")},
        ["projeto"],
    ),
    "associar_modelo3d": (
        t_associar_modelo3d,
        "Junta um modelo 3D STEP ou VRML (ficheiro local ou endereço http(s) direto para o ficheiro) à biblioteca de modelos "
        "e associa-o a um footprint (`para` uma referência usa o footprint dela), a um MPN ou, só na biblioteca do projeto, "
        "a uma referência. Por omissão fica na biblioteca do utilizador e vale para todas as placas. Uma associação ganha "
        "ao modelo que o footprint do KiCad indica. Não substitui uma associação que já exista sem substituir = true.",
        {"ficheiro": _P("Caminho do .step/.stp/.wrl, ou endereço http(s) do ficheiro"),
         "projeto": _P("Pasta do projeto ou .pcb_sim (precisa dele com para, ref ou biblioteca = \"projeto\")"),
         "para": _P("Referência de um componente (ex.: K1): associa ao footprint dele"),
         "footprint": _P("Footprint, ex.: \"Relay_THT:Relay_SPDT_Finder_36.11\" (sem a biblioteca vale para todas)"),
         "mpn": _P("MPN: vale para todas as peças com esse MPN"),
         "ref": _P("Referência: só esse componente deste projeto (fica na biblioteca do projeto)"),
         "biblioteca": {"type": "string", "enum": ["utilizador", "projeto"], "description": "Onde guardar (por omissão, utilizador)"},
         "offset_mm": _TRES("Deslocamento [x, y, z] em mm, como no KiCad"),
         "rotacao_graus": _TRES("Rotação [x, y, z] em graus, como no KiCad"),
         "escala": {"type": ["number", "array"], "items": {"type": "number"}, "description": "Escala: um número ou [x, y, z]"},
         "substituir": {"type": "boolean", "description": "Troca o modelo já associado à mesma chave (por omissão, não)"}},
        ["ficheiro"],
    ),
    "medir": (
        t_medir,
        "Multímetro na placa (solução DC pelo cobre, sem correr o firmware). Modos: v (tensão entre as pontas, com a "
        "placa alimentada e os GPIOs no nível dado), a (corrente numa peça), ohm, continuidade e diodo (com a placa sem "
        "energia, como um multímetro real). As pontas são um pino (\"R1.1\", \"U1.25\") ou uma net (\"+3V3\"); a preta "
        "fica na massa se não for dada.",
        {"projeto": _P("Pasta do projeto ou .pcb_sim"),
         "modo": {"type": "string", "enum": ["v", "a", "ohm", "continuidade", "diodo"], "description": "Escala (por omissão, v)"},
         "vermelha": _P("Ponta vermelha: REF.pino ou net"),
         "preta": _P("Ponta preta: REF.pino ou net (por omissão, GND)"),
         "ref": _P("Modo a: a peça onde se mede a corrente, ex.: K1"),
         "gpios": {"type": "object", "additionalProperties": {"type": "string", "enum": ["0", "1", "z"]},
                   "description": "Nível de cada GPIO para v e a, ex.: {\"2\": \"1\"} (os outros ficam em entrada)"}},
        ["projeto"],
    ),
    "netlist_spice": (
        t_netlist_spice,
        "Netlist SPICE da placa a partir das ligações do cobre (as da simulação), com os campos Sim.* do KiCad, os "
        "modelos dos fabricantes das fichas ([peca.spice]) ou o modelo pelo tipo da ficha. Diz que peças ficam de fora "
        "por falta de modelo. Com `analise` (ex.: \"op\") corre-a no ngspice do pcbsim.",
        {"projeto": _P("Pasta do projeto ou .pcb_sim"),
         "gpios": {"type": "object", "additionalProperties": {"type": "string", "enum": ["0", "1", "z"]},
                   "description": "Nível de cada GPIO de saída, ex.: {\"2\": \"1\"}"},
         "fechados": {"type": "array", "items": {"type": "string"}, "description": "Botões/interruptores fechados (refs)"},
         "analise": {"type": "string", "description": "Análise do ngspice, ex.: \"op\" ou \"tran 10u 5m\""}},
        ["projeto"],
    ),
    "temperaturas": (
        t_temperaturas,
        "Câmara térmica: temperatura de cada peça em regime permanente (T = ambiente + P·θJA, com a potência da solução DC "
        "pelo cobre e as fichas térmicas por encapsulamento), com avisos acima da temperatura ou potência máxima. As peças "
        "que dissipam sem ficha térmica precisam de uma [[termico]] (formato em biblioteca/termicos/LEIA-ME.md).",
        {"projeto": _P("Pasta do projeto ou .pcb_sim"),
         "ambiente_c": {"type": "number", "description": "Temperatura ambiente (°C, por omissão 25)"},
         "gpios": {"type": "object", "additionalProperties": {"type": "string", "enum": ["0", "1", "z"]},
                   "description": "Nível de cada GPIO, ex.: {\"21\": \"0\"} (os outros ficam em entrada)"}},
        ["projeto"],
    ),
    "inspecionar_placa": (
        t_inspecionar_placa,
        "Mostra a placa de uma pasta de projeto KiCad (ou de um .pcb_sim): MCU e GPIOs, alimentação, conectores com o GPIO de cada pino, "
        "periféricos externos que o pcbsim encontrou, peças que a biblioteca não reconhece (com pinos e nets) e avisos.",
        {"projeto": _P("Pasta do projeto (com o .kicad_sch, .kicad_pcb e o firmware) ou ficheiro .pcb_sim")},
        ["projeto"],
    ),
    "pinos_firmware": (
        t_pinos_firmware,
        "O que o firmware faz com cada GPIO, lido no código-fonte (pinMode, digitalRead/Write, analogRead, interrupções, "
        "gpio_config, PWM, I2C/SPI/UART/TWAI), com o ficheiro e a linha, e o que está nesse GPIO na simulação. Usa-o para "
        "escolher o tipo de cada [[externo]] (entrada, sinal, analogico...): o pcbsim só vê o cobre e não sabe a direção.",
        {"projeto": _P("Pasta do projeto ou .pcb_sim"),
         "firmware": _P("Pasta do firmware, se não for a do projeto (opcional)")},
        ["projeto"],
    ),
    "criar_pcb_sim": (
        t_criar_pcb_sim,
        "Cria o .pcb_sim com o que o pcbsim encontra sozinho (ponto de partida para ajustar). Por omissão fica no espaço de "
        "trabalho do pcbsim (~/Documents/pcbsim-placas/<id>/, aparece no Início), nunca na pasta do KiCad nem na do "
        "firmware; com `destino`, onde se pedir.",
        {"projeto": _P("Pasta do projeto KiCad (só é lida)"), "nome": _P("Nome do projeto de simulação (opcional)"),
         "destino": _P("Ficheiro .pcb_sim ou pasta onde o escrever (opcional; por omissão, o espaço de trabalho)"),
         "substituir": {"type": "boolean", "description": "Reescreve se já existir (por omissão, não)"}},
        ["projeto"],
    ),
    "ler_pcb_sim": (
        t_ler_pcb_sim,
        "Lê um .pcb_sim (ou o da pasta) e mostra o texto e o ambiente que dá, com erros e avisos.",
        {"caminho": _P("Ficheiro .pcb_sim ou pasta do projeto")},
        ["caminho"],
    ),
    "validar_pcb_sim": (
        t_validar_pcb_sim,
        "Valida um .pcb_sim já escrito, sem o mudar.",
        {"caminho": _P("Ficheiro .pcb_sim ou pasta do projeto")},
        ["caminho"],
    ),
    "escrever_pcb_sim": (
        t_escrever_pcb_sim,
        "Valida e escreve um .pcb_sim completo. Os caminhos dentro do ficheiro são relativos à pasta dele. "
        "Devolve o ambiente que dá. Com erros não escreve (corrige e volta a escrever). Nunca escreve dentro da pasta "
        "do KiCad nem na do firmware.",
        {"caminho": _P("Onde escrever (tem de acabar em .pcb_sim)"), "conteudo": _P("O ficheiro completo, em TOML"),
         "apenas_validar": {"type": "boolean", "description": "Só valida, não escreve"},
         "substituir": {"type": "boolean", "description": "Reescreve se já existir (por omissão, sim)"},
         "forcar": {"type": "boolean", "description": "Grava mesmo com erros (por omissão, não: com erros não escreve)"}},
        ["caminho", "conteudo"],
    ),
}


# ---------------------------------------------------------------------------
# Protocolo


def _lista() -> list[dict]:
    out = []
    for nome, (_, desc, props, req) in FERRAMENTAS.items():
        out.append({
            "name": nome, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": req, "additionalProperties": False},
        })
    return out


def _erro(mid, codigo: int, mensagem: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": codigo, "message": mensagem}}


def _argumentos(nome: str, args) -> dict:
    """Confere os argumentos com o esquema da ferramenta (o cliente pode não o fazer)."""
    if not isinstance(args, dict):
        raise ErroFerramenta("os argumentos têm de ser um objeto JSON")
    _, _, props, req = FERRAMENTAS[nome]
    desconhecidos = [k for k in args if k not in props]
    if desconhecidos:
        raise ErroFerramenta(f"argumento desconhecido: {', '.join(desconhecidos)} ({nome} aceita: {', '.join(props) or 'nenhum'})")
    faltam = [k for k in req if args.get(k) is None]
    if faltam:
        raise ErroFerramenta(f"falta o argumento {', '.join(faltam)}")
    return args


def tratar(msg) -> dict | None:
    """Uma mensagem JSON-RPC -> resposta (None para notificações)."""
    if not isinstance(msg, dict):
        return _erro(None, -32600, "pedido inválido: tem de ser um objeto JSON")
    metodo, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    ok = lambda r: {"jsonrpc": "2.0", "id": mid, "result": r}  # noqa: E731
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        return _erro(mid, -32602, "params tem de ser um objeto JSON")
    if metodo == "initialize":
        pedida = (params or {}).get("protocolVersion")
        return ok({
            "protocolVersion": pedida if pedida in VERSOES else VERSOES[1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "pcbsim", "version": __version__},
            "instructions": INSTRUCOES,
        })
    if metodo == "ping":
        return ok({})
    if metodo == "tools/list":
        return ok({"tools": _lista()})
    if metodo == "tools/call":
        p = params or {}
        nome = p.get("name")
        f = FERRAMENTAS.get(nome) if isinstance(nome, str) else None
        if f is None:
            return _erro(mid, -32602, f"ferramenta desconhecida: {nome}")
        from .sexpr import SExprError
        from .spice import ErroSpice

        try:
            texto, erro = f[0](_argumentos(nome, p.get("arguments") or {})), False
        except (ErroFerramenta, projeto_sim.ErroPcbSim, kicad.KicadError, ErroSpice, SExprError) as e:
            texto, erro = f"Erro: {e}", True
        except SystemExit as e:  # as funções do cli param com SystemExit("mensagem"): nunca sair do servidor
            texto, erro = f"Erro: {e.code}", True
        except Exception:  # a IA tem de ver o que falhou para o poder contornar
            texto, erro = "Erro inesperado no pcbsim:\n" + traceback.format_exc(limit=6), True
        return ok({"content": [{"type": "text", "text": texto}], "isError": erro})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"método desconhecido: {metodo}"}}


def servir(entrada=None, saida=None) -> int:
    """Lê pedidos do stdin e responde no stdout. O resto (kicad-cli, prints) vai para o stderr."""
    if saida is None:
        fd = os.dup(1)
        os.dup2(2, 1)  # nada de texto solto no canal do protocolo
        sys.stdout = sys.stderr
        saida = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
    entrada = entrada or sys.stdin
    for linha in entrada:
        linha = linha.strip()
        if not linha:
            continue
        try:
            msg = json.loads(linha)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido"}}
        else:
            try:
                if isinstance(msg, list):  # lotes (versões antigas do protocolo)
                    resp = [r for r in (tratar(m) for m in msg) if r is not None] or None
                else:
                    resp = tratar(msg)
            except Exception as e:  # noqa: BLE001 — um pedido estranho nunca derruba o servidor
                mid = msg.get("id") if isinstance(msg, dict) else None
                resp = _erro(mid, -32603, f"erro interno do pcbsim: {type(e).__name__}: {e}")
        if resp is not None:
            saida.write(json.dumps(resp, ensure_ascii=False) + "\n")
            saida.flush()
    return 0


# ---------------------------------------------------------------------------
# Instalação no Claude Desktop


def config_claude_desktop() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", "")) / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def instalar(caminho: Path | None = None) -> Path:
    """Acrescenta (ou atualiza) o pcbsim em mcpServers, sem mexer no resto."""
    caminho = caminho or config_claude_desktop()
    doc = {}
    if caminho.exists():
        texto = caminho.read_text(encoding="utf-8")
        try:
            doc = json.loads(texto) if texto.strip() else {}
        except json.JSONDecodeError as e:
            raise ErroFerramenta(f"{caminho} não é JSON válido ({e}); corrige-o à mão antes de instalar") from e
        if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
            raise ErroFerramenta(f"{caminho} não tem o formato esperado (um objeto com mcpServers)")
        copia = caminho.with_name(caminho.name + ".antes-do-pcbsim")
        if not copia.exists():  # só da primeira vez: a cópia é a configuração antes do pcbsim
            copia.write_text(texto, encoding="utf-8")
    doc.setdefault("mcpServers", {})["pcbsim"] = {"command": sys.executable, "args": ["-m", "pcbsim", "mcp"]}
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return caminho
