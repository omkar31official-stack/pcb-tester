"""Linha de comandos do pcbsim.

    pcbsim verificar                      verifica as ferramentas instaladas
    pcbsim instalar-qemu                  descarrega o QEMU da Espressif
    pcbsim importar esquema.kicad_sch     lê o esquemático e mostra o ambiente
    pcbsim compilar pasta_firmware        compila com o PlatformIO e gera a flash
    pcbsim criar pasta_projeto            escreve o projeto de simulação (.pcb_sim)
    pcbsim validar projeto.pcb_sim        mostra o ambiente que o .pcb_sim dá
    pcbsim simular projeto.pcb_sim        tudo junto, com a PCB em 3D numa janela própria
                                          (também aceita a pasta do projeto)
    pcbsim mcp [--instalar]               servidor MCP para a IA escrever o .pcb_sim
    pcbsim inicio                         janela Início: lista de projetos, importar do KiCad
    pcbsim projetos [--importar-kicad P]  lista ou acrescenta projetos do espaço de trabalho
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
import time
from pathlib import Path

from . import __version__, board, firmware, kicad, projeto_sim, qemu
from .sexpr import SExprError


def _print_ambiente(nl, amb, ver=None) -> None:
    print(f"Esquemático: {nl.source}")
    print(f"  {len(nl.components)} componentes, {len(nl.nets)} nets")
    if ver is not None:
        erros = sum(1 for e in ver.erros if e.gravidade == "erro")
        print(f"  Cobre da PCB: {ver.ilhas} ilhas de cobre, {erros} erro(s) de ligação; a simulação usa as ligações do cobre")
    else:
        print("  Ligações: as do esquemático; o cobre da PCB não é verificado")
    if amb.alimentacao:
        print(f"  SEM ALIMENTAÇÃO: {amb.alimentacao}")
    if amb.mcu:
        print(f"  MCU: {amb.mcu.ref} ({amb.mcu.modelo}), {len(amb.mcu.gpio_por_pino)} pinos GPIO")
    if amb.pecas or amb.nao_reconhecidas:
        print(f"  Biblioteca: {len(amb.pecas)} peças reconhecidas, {len(amb.nao_reconhecidas)} por descrever")
    if amb.rails:
        print("  Alimentação: " + ", ".join(f"{n.lstrip('/')} {v:g} V" for n, v in sorted(amb.rails.items()) if v))
    from .eletrico import resumo_texto

    fam = amb.mcu.familia if amb.mcu else "esp32"
    ng = lambda g: board.nome_gpio(fam, int(g))  # noqa: E731 — "GPIO5" no ESP32, "PC13" no STM32
    for p in amb.perifericos:
        extra = ""
        num = resumo_texto(p)
        if "resistencia" in p.detalhes:
            r = p.detalhes["resistencia"]
            extra = f" via {r['ref']} ({r['valor']})"
        onde = "na placa" if p.local == "placa" else f"externo, no conector {p.conector}"
        if p.detalhes.get("avaria"):
            print(f"  Periférico: {p.ref} {p.tipo} NÃO FUNCIONA na placa ({onde})")
        elif p.ativo == "circuito":
            nomes = {"led": "LED", "rele": "relé", "botao": "botão", "interruptor": "interruptor"}
            como = "comandado pelo circuito" if p.tipo in ("led", "rele") else "entrada do circuito"
            print(f"  Periférico: {p.ref} {nomes.get(p.tipo, p.tipo)}{extra}, {como} ({onde})")
        elif p.gpio < 0 and p.tipo == "led":
            print(f"  Periférico: {p.ref} LED de alimentação{extra}, sempre aceso ({onde})")
        elif p.tipo == "reset":
            print(f"  Periférico: {p.ref} botão de reset no pino EN ({onde})")
        elif p.tipo in ("fonte", "bateria"):
            print(f"  Periférico: {p.tipo} de {p.detalhes['tensao_v']:g} V ({onde})")
        elif p.tipo in ("ecra", "sensor"):
            d = p.detalhes
            nome = "ecrã OLED SSD1306" if p.tipo == "ecra" else "sensor SHT3x"
            if d.get("avaria"):
                print(f"  Periférico: {p.ref} {nome} em 0x{d['endereco']:02X} NÃO RESPONDE ({onde})")
            else:
                print(f"  Periférico: {p.ref} {nome} em 0x{d['endereco']:02X}, SDA {ng(d['sda_gpio'])} e SCL {ng(d['scl_gpio'])} ({onde})")
        elif p.tipo == "adc_isolado":
            d = p.detalhes
            chs = ", ".join(f"CH{c['canal']} = {c['net'].lstrip('/')} ({'/'.join(c['conectores']) or 'sem conector'}) ÷{1 / c['ganho']:.1f}" for c in d["canais"] if c["ganho"] > 0)
            print(f"  Periférico: {d['nome']}, /DRDY no {ng(d['drdy'])}: {chs} ({onde})")
        elif p.tipo == "can":
            print(f"  Periférico: {p.ref} nó CAN, envia {', '.join(p.detalhes.get('periodicos', [])) or 'nada'} ({onde})")
        elif p.tipo == "pre_carga":
            d = p.detalhes
            refs = "+".join(d.get("r_pre_refs", [])) or "r_pre_ohm"
            print(f"  Periférico: {p.ref} sistema de tração: {float(d['acumulador_v']):g} V, C {float(d['c_uf']):g} µF, pré-carga por {refs} ({float(d['r_pre_ohm']):g} Ω, τ = {float(d['r_pre_ohm']) * float(d['c_uf']) * 1e-6:.2f} s) ({onde})")
        elif p.tipo == "analogico":
            v = f"{float(p.detalhes.get('tensao_v', 0)):.2f} V".replace(".", ",")
            print(f"  Periférico: {p.ref} sinal analógico no {ng(p.gpio)}, {v} ao arrancar ({onde})")
        elif p.ativo in ("nunca", "sempre"):
            print(f"  Periférico: {p.ref} {p.tipo} no {ng(p.gpio)}{extra}, {'NUNCA LIGA' if p.ativo == 'nunca' else 'SEMPRE LIGADO'} ({onde})")
        else:
            print(f"  Periférico: {p.ref} {p.tipo} no {ng(p.gpio)}{extra}, ativo a nível {p.ativo}{' · ' + num if num else ''} ({onde})")
    if getattr(amb, "energia", None) is not None and amb.energia.fontes and not amb.alimentacao:
        resumo = amb.energia.resumo()
        if amb.mcu is None and getattr(amb, "dc", None) is not None:
            try:
                base, maxi = _consumo_do_circuito(amb)
                resumo = amb.energia.resumo(base, maxi, "com os botões e interruptores fechados")
            except Exception:  # noqa: BLE001 — a estimativa é informativa
                pass
        for linha in resumo.splitlines():
            print(f"  Energia: {linha}")
    for a in amb.avisos:
        print(f"  [{a.gravidade}] {a.mensagem}")


def _consumo_do_circuito(amb) -> tuple[dict[str, float], dict[str, float]]:
    """Placa sem MCU: corrente de cada rail com tudo aberto e com os botões e interruptores
    da placa fechados (sem firmware, as tabelas por GPIO da energia estão vazias)."""
    placa = amb.dc
    reles = dict(placa.reles)  # o resolver guarda o estado dos relés: não o deixar mudado
    try:
        base = placa.resolver({}, fechados={}).i_rails
        refs = [p.ref for p in amb.perifericos if p.tipo in ("botao", "interruptor") and p.local == "placa"]
        maxi = placa.resolver({}, fechados={r: True for r in refs}).i_rails
    finally:
        placa.reles.clear()
        placa.reles.update(reles)
    return base, maxi


def find_project(path: Path, exigir_firmware: bool = True) -> tuple[Path, Path | None]:
    """Numa pasta de projeto, encontra o esquemático e a pasta do firmware.

    Sem `exigir_firmware`, uma placa sem firmware dá `None` (serve para verificar
    o cobre e o circuito; só o `simular` precisa do firmware).
    """
    if not path.exists():
        raise SystemExit(f"{path} não existe")
    if not path.is_dir():
        raise SystemExit(f"{path} não é uma pasta de projeto nem um .pcb_sim")
    sch = sorted(path.glob("*.kicad_sch"))
    if not sch:
        raise SystemExit(f"Não encontrei nenhum .kicad_sch em {path}")
    if len(sch) > 1:
        # Com várias folhas, o esquemático principal tem o nome do .kicad_pro.
        pro = sorted(path.glob("*.kicad_pro"))
        main = [s for s in sch if pro and s.stem == pro[0].stem]
        sch = main or sch
    fw = next((d for d in [path / "firmware", path] if (d / "platformio.ini").exists()), None)
    if fw is None:
        fw = next((p.parent for p in path.rglob("platformio.ini")), None)
    if fw is None:  # sketch do Arduino (pasta X com X.ino)
        fw = next((p.parent for p in sorted(path.rglob("*.ino")) if p.stem == p.parent.name and ".pcbsim" not in p.parts), None)
    if fw is None and exigir_firmware:
        raise SystemExit(f"Não encontrei o firmware (platformio.ini ou sketch do Arduino) em {path}")
    return sch[0], fw


def _positivo(texto: str) -> float:
    """Tipo do argparse: um número > 0 (aceita vírgula decimal)."""
    try:
        v = float(texto.replace(",", "."))
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{texto}' não é um número") from None
    if not v > 0:
        raise argparse.ArgumentTypeError(f"tem de ser maior do que 0 (deu {texto})")
    return v


def cmd_verificar(args) -> int:
    ok = True
    cli = kicad.find_kicad_cli()
    print(f"KiCad (kicad-cli): {cli or 'não encontrado (usa-se o leitor próprio, só uma folha)'}")
    try:
        print(f"PlatformIO: {firmware.find_pio()}")
    except firmware.FirmwareError as e:
        ok = False
        print(f"PlatformIO: {e}")
    exe = qemu.find_qemu()
    if not exe:
        ok = False
        print("QEMU: não encontrado; corre `pcbsim instalar-qemu`")
    else:
        try:
            print(f"QEMU: {exe} ({qemu.check_qemu(exe)})")
        except qemu.QemuError as e:
            ok = False
            print(f"QEMU: {e}")
        aviso = qemu.aviso_patch(exe)
        if aviso:
            ok = False
            print(f"QEMU: {aviso}")
    from . import spice

    try:
        sp = spice.Ngspice.carregar()
        cm = f", {len(sp.codemodels)} modelos XSPICE" if sp.codemodels else ""
        print(f"ngspice: {sp.caminho} ({sp.versao or 'versão desconhecida'}{cm})")
        from . import ponte

        if sp.ponte is not None:
            print(f"ponte em C do ngspice: {sp.ponte._name}")
        else:  # a co-simulação corre na mesma, em Python (mais devagar)
            print(f"ponte em C do ngspice: não ({ponte.erro}); o osciloscópio analógico fica mais lento")
    except spice.ErroSpice as e:  # ainda não é preciso para simular: só para o osciloscópio analógico
        print(f"ngspice: {e}")
    from . import renode

    rn = renode.encontrar()
    print(f"Renode (STM32): {' '.join(rn)}" if rn else "Renode (STM32): não encontrado; só é preciso para placas com STM32 "
          "(renode-<versão>.osx-arm64-portable.dmg em https://github.com/renode/renode/releases)")
    return 0 if ok else 1


def cmd_instalar_qemu(args) -> int:
    exe = qemu.compile_qemu() if args.compilar else qemu.install_qemu()
    print(qemu.check_qemu(exe))
    return 0


def build_environment(nl, sch: Path, usar_cobre: bool = True, cfg=None, pcb: Path | None = None):
    """Ambiente a partir do cobre da PCB (quando há .kicad_pcb) e da biblioteca de peças.

    1. ligações: cobre da PCB, ou o esquemático se não houver PCB;
    2. peças: reconhecidas pela biblioteca (fichas do .pcb_sim, projeto, utilizador, pcbsim);
    3. periféricos externos: os encontrados, alterados pelos [[externo]] do .pcb_sim;
    4. elétrico: árvore de alimentação e circuito de cada GPIO resolvido com os
       valores da biblioteca, que decide o estado real de cada periférico.
    """
    amb, ver, pcb, _ = _build(nl, sch, usar_cobre, cfg, pcb)
    return amb, ver, pcb


def _temperaturas_pior(amb) -> dict:
    """Temperaturas com cada GPIO no nível que mais consome (como os avisos da energia)."""
    en = amb.energia
    pior = {}
    for g, por_nivel in en.consumo_gpio.items():
        pior[g] = max(("0", "1", "z"), key=lambda n, d=por_nivel: sum(max(v, 0) for v in d.get(n, {}).values()))
    est = en.passo(pior)
    sol = amb.dc.resolver(pior, est.tensoes, est)
    return amb.termica.calcular(sol)


def _pastas_biblioteca(cfg, sch: Path) -> list[Path]:
    """Onde há `pcbsim-biblioteca/` de peças: ao lado do .pcb_sim (o espaço de trabalho) e do esquemático."""
    pastas = [cfg.pasta] if cfg is not None and getattr(cfg, "caminho", None) else []
    return pastas + [Path(sch).parent]


def _build(nl, sch: Path, usar_cobre: bool = True, cfg=None, pcb: Path | None = None):
    from . import biblioteca, eletrico, projeto_sim

    bib = biblioteca.Biblioteca.carregar(_pastas_biblioteca(cfg, sch), extras=cfg.pecas if cfg else None)
    pcb = (pcb or find_pcb(Path(sch))) if usar_cobre else None
    if pcb is None:
        amb, ver, usada = board.analyse(nl, bib), None, nl
    else:
        from . import cobre

        amb, ver = cobre.environment(nl, pcb, bib)
        usada = ver.netlist
    amb.avisos[:0] = _avisos_cobre(cfg, sch, pcb, usar_cobre)
    amb.pecas, amb.nao_reconhecidas = bib.relatorio(usada)
    from . import precarga

    amb.perifericos += [p for p in precarga.adc_isolados(usada, amb.mcu, bib) if p.ref not in {q.ref for q in amb.perifericos}]
    if amb.nao_reconhecidas:
        lista = ", ".join(f"{r} ({usada.components[r].value})" if usada.components[r].value else r for r in amb.nao_reconhecidas)
        amb.avisos.append(
            board.Aviso("info", f"Peças sem ficha na biblioteca (não entram na simulação elétrica): {lista}.", amb.nao_reconhecidas, "biblioteca")
        )
    ilegiveis = [
        c for c in usada.components.values()
        if bib.tipo(c) == "resistencia" and not biblioteca.nao_montado(c) and biblioteca.valor_si(c.value) is None
    ]
    for c in sorted(ilegiveis, key=lambda c: biblioteca._natural(c.ref)):
        amb.avisos.append(board.Aviso(
            "erro", f"{c.ref}: não consigo ler o valor {c.value!r} como resistência (ex.: 330, 4k7, 10k); "
            "na simulação fica como circuito aberto.", [c.ref], "biblioteca"))
    retirados = projeto_sim.aplicar(amb, usada, cfg)
    if retirados:
        amb.avisos.append(board.Aviso("info", f"Retirados da simulação no .pcb_sim: {', '.join(retirados)}.", [], "config"))
    res = eletrico.analyse(usada, bib, amb)
    eletrico.apply(amb, usada, bib, res)
    amb.rails = {k: round(v, 3) for k, v in res.rails.items()}
    from . import energia

    amb.energia = energia.construir(usada, bib, amb, res)
    from . import dc

    amb.dc = dc.construir(usada, bib, amb, res.rails)
    from . import termica

    pasta = getattr(cfg, "pasta", None) if cfg is not None and getattr(cfg, "caminho", None) else None
    amb.bib, amb.pasta = bib, pasta or Path(sch).parent
    cat_termico = termica.catalogo(pasta or Path(sch).parent)
    amb.termica = termica.Termica.construir(usada, cat_termico, pcb=pcb)
    for e in cat_termico.erros:  # uma ficha própria com erros não entra: dizê-lo
        amb.avisos.append(board.Aviso("aviso", f"Ficha térmica ignorada: {e}", [], "termica"))
    if not amb.alimentacao:
        try:
            res.avisos.extend(termica.avisos(_temperaturas_pior(amb), " (com todas as saídas ligadas)"))
        except Exception:  # noqa: BLE001 — a térmica é informativa: nunca impede a simulação
            pass
    if not amb.alimentacao:
        res.avisos.extend(energia.avisos_estaticos(amb.energia))
    vistos = {a.mensagem for a in amb.avisos}
    novos = [a for a in res.avisos if a.mensagem not in vistos]
    amb.avisos = [a for a in amb.avisos if a.gravidade == "erro"] + [a for a in novos if a.gravidade == "erro"] + [
        a for a in amb.avisos + novos if a.gravidade != "erro" and (a in novos or a in amb.avisos)
    ]
    if amb.mcu is not None and amb.mcu.familia.startswith("stm32"):
        # As mensagens falam em "GPIO<n>"; num STM32 o pino chama-se PA5, PC13...
        import re as _re

        nome = lambda m: board.nome_gpio(amb.mcu.familia, int(m.group(1)))  # noqa: E731
        for a in amb.avisos:
            a.mensagem = _re.sub(r"\bGPIO(\d+)\b", nome, a.mensagem)
    if amb.alimentacao and not any(a.mensagem == amb.alimentacao for a in amb.avisos):
        amb.avisos.insert(0, board.Aviso("erro", amb.alimentacao, [amb.mcu.ref] if amb.mcu else [], "alimentacao"))
    return amb, ver, pcb, usada


def _avisos_cobre(cfg, sch: Path, pcb: Path | None, usar_cobre: bool) -> list:
    """Avisos sobre de onde vêm as ligações: a simulação tem de usar o cobre da PCB.

    Com `ligacoes = "cobre"` e sem PCB, as ligações vêm do esquemático e uma pista em
    falta passava sem erro: é um erro. Com a PCB encontrada ao lado do esquemático porque
    o .pcb_sim não a indica, um aviso para a escrever no ficheiro.
    """
    ficheiro = cfg is not None and getattr(cfg, "caminho", None) is not None  # um .pcb_sim (no disco ou a escrever)
    if usar_cobre and pcb is None:
        onde = f"no {Path(cfg.caminho).name} nem ao lado de {Path(sch).name}" if ficheiro else f"ao lado de {Path(sch).name}"
        return [board.Aviso(
            "erro",
            f"Não encontrei a PCB (.kicad_pcb) {onde}: a simulação usa as ligações do esquemático e não verifica o cobre "
            "(uma pista em falta passa sem erro). Indica-a em [placa] com pcb = \"<placa>.kicad_pcb\", ou escreve "
            "ligacoes = \"esquema\" para simular só o esquemático de propósito.",
            [], "cobre")]
    if ficheiro and pcb is not None and not cfg.pcb:
        rel = projeto_sim._rel(pcb.resolve(), Path(cfg.caminho).resolve().parent)
        return [board.Aviso(
            "aviso",
            f"O {Path(cfg.caminho).name} não indica a PCB; usei {pcb.name}, que está ao lado do esquemático. "
            f"Acrescenta pcb = \"{rel}\" em [placa] para não depender disto.",
            [], "cobre")]
    return []


class Editor:
    """Edição dos periféricos externos na janela, guardada no .pcb_sim."""

    def __init__(self, cfg, nl, sch: Path, pcb: Path | None, usar_cobre: bool, usada, amb):
        self.cfg, self.nl, self.sch, self.pcb, self.usar_cobre = cfg, nl, sch, pcb, usar_cobre
        self.usada, self.amb = usada, amb
        self.lock = threading.Lock()

    def estado(self) -> dict:
        from . import perifericos, projeto_sim

        return {
            "ficheiro": str(self.cfg.caminho) if self.cfg.caminho else "",
            "existe": bool(self.cfg.caminho and self.cfg.caminho.exists()),
            "externos": self._externos(),
            "conectores": projeto_sim.conectores(self.usada, self.amb.mcu),
            "tipos": projeto_sim.TIPOS,
            "cores": projeto_sim.CORES_LED,
            "gpios": sorted(set(self.amb.mcu.gpio_por_pino.values())) if self.amb.mcu else [],
            "catalogo": perifericos.catalogo(self.cfg.pasta if self.cfg.caminho else None).para_json(),
        }

    def _externos(self) -> list[dict]:
        """Os da simulação e, no sítio onde estavam no ficheiro, os retirados (ligado = false):
        sem eles, guardar na janela apagava-os e voltavam a entrar como novos."""
        from . import projeto_sim

        atuais = projeto_sim.externos_atuais(self.amb, completo=True)
        retirados = [dict(e) for e in (self.cfg.externos or []) if e.get("ligado") is False]
        ids = {e["id"] for e in atuais}
        return atuais + [e for e in retirados if e.get("id") not in ids]

    def aplicar(self, externos: list[dict], caminho: str | None = None, guardar: bool = True):
        """Valida, refaz o ambiente e guarda o ficheiro. Devolve o novo ambiente."""
        from . import projeto_sim

        with self.lock:
            novo = projeto_sim.de_dict({**projeto_sim.para_dict(self.cfg), "externo": externos}, self.cfg.caminho)
            amb, _, _, usada = _build(self.nl, self.sch, self.usar_cobre, novo, self.pcb)
            self.cfg.externos = novo.externos
            if guardar:
                projeto_sim.guardar(self.cfg, caminho)
            self.amb, self.usada = amb, usada
            return amb


def cmd_importar(args) -> int:
    nl = kicad.load(args.esquema, use_kicad_cli=False if args.sem_kicad_cli else None)
    amb, ver, _ = build_environment(nl, Path(args.esquema), not args.so_esquema)
    _print_ambiente(nl, amb, ver)
    if args.saida:
        Path(args.saida).write_text(json.dumps(amb.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Ambiente guardado em {args.saida}")
    if args.netlist:
        print(json.dumps(nl.to_dict(), indent=2, ensure_ascii=False))
    return 0


def _build_flash(fw_dir: Path, env: str | None, out_dir: Path, familia: str = "esp32", log=print, saida=None) -> Path:
    """Compila o firmware e devolve a imagem de flash. Tudo o que se gera fica em `out_dir`
    (o PlatformIO trabalha em `out_dir/pio`): a pasta do firmware só é lida.
    `saida` recebe a saída do compilador linha a linha (a janela mostra-a)."""
    if familia.startswith("stm32"):
        # STM32 (Renode): só o PlatformIO, e o Renode carrega o ELF (não há imagem de flash).
        if not (fw_dir / "platformio.ini").exists():
            raise firmware.FirmwareError(f"o firmware de um STM32 tem de ser um projeto do PlatformIO (falta o platformio.ini em {fw_dir})")
        from . import renode

        if familia in renode.DOIS_NUCLEOS:
            # Dois núcleos: um env por núcleo; os ELF ficam em out_dir como cm7.elf e cm4.elf
            # (o RenodeRunner procura o do M4 ao lado do do M7).
            env_m7, env_m4 = firmware.envs_por_nucleo(fw_dir, env)
            out_dir.mkdir(parents=True, exist_ok=True)
            m7 = firmware.build(fw_dir, env_m7, log=log, saida=saida, pasta=out_dir / "pio").elf
            destino = out_dir / "cm7.elf"
            shutil.copyfile(m7, destino)
            (out_dir / renode.ELF_M4).unlink(missing_ok=True)
            if env_m4:
                m4 = firmware.build(fw_dir, env_m4, log=log, saida=saida, pasta=out_dir / "pio").elf
                shutil.copyfile(m4, out_dir / renode.ELF_M4)
                log(f"Firmware: {m7} (Cortex-M7, env {env_m7}) e {m4} (Cortex-M4, env {env_m4})")
            else:
                log(f"Firmware: {m7} (Cortex-M7, env {env_m7}). Sem env do Cortex-M4 (nome a acabar em cm4): o M4 não corre.")
            return destino
        b = firmware.build(fw_dir, env, log=log, saida=saida, pasta=out_dir / "pio")
        log(f"Firmware: {b.elf}")
        return b.elf
    if firmware.e_sketch(fw_dir) and not (fw_dir / "platformio.ini").exists():
        from . import qemu

        fqbn, notas = firmware.fqbn_para_simular(env, familia, usb=familia == "esp32s3" and qemu.tem_usbjtag(qemu.find_qemu()))
        for n in notas:
            log(f"Nota: {n}")
        flash = firmware.build_arduino(fw_dir, fqbn, out_dir / "arduino", log=log, saida=saida)
        log(f"Imagem de flash: {flash}")
        return flash
    b = firmware.build(fw_dir, env, log=log, saida=saida, pasta=out_dir / "pio")
    out_dir.mkdir(parents=True, exist_ok=True)
    flash = firmware.merge_flash(b.images, out_dir / "flash.bin")
    log(f"Firmware: {b.elf}")
    log(f"Imagem de flash: {flash}")
    return flash


def cmd_compilar(args) -> int:
    from . import espaco

    fw = Path(args.firmware).resolve()
    # Como na simulação, nada se escreve na pasta do firmware.
    saida = Path(args.saida) if args.saida else espaco.casa() / "compilar" / fw.name
    _build_flash(fw, args.env, saida.resolve())
    return 0


def _modelos_associados(placa: dict, cfg, nl, sch: Path, mostrar: bool = True) -> list[str]:
    """Põe na placa os modelos 3D associados à mão (modelos3d.toml do projeto e do
    utilizador). Devolve as referências que mudaram."""
    from . import modelos3d

    ass = modelos3d.associacoes(cfg.pasta)
    if mostrar:
        for e in ass.erros:
            print(f"Aviso: modelos 3D: {e}")
    return modelos3d.aplicar(placa, cfg.pasta, modelos3d.mpns(nl, sch.parent), ass)


def carregar_projeto(alvo: str | Path, so_esquema: bool = False):
    """Pasta de projeto ou ficheiro .pcb_sim -> (cfg, esquemático, pcb, firmware, usar_cobre).

    Numa pasta com um único .pcb_sim, usa-se esse ficheiro. Sem .pcb_sim, cria-se a
    configuração em memória (só fica no disco quando se guarda na janela ou com
    `pcbsim criar`).
    """
    from . import projeto_sim

    alvo = Path(alvo).resolve()
    if alvo.suffix == projeto_sim.EXTENSAO or (alvo.is_dir() and projeto_sim.encontrar(alvo)):
        f = alvo if alvo.suffix == projeto_sim.EXTENSAO else projeto_sim.encontrar(alvo)
        if not f.exists():
            raise SystemExit(f"Não encontrei {f}")
        try:
            cfg = projeto_sim.carregar(f)
        except projeto_sim.ErroPcbSim as e:
            raise SystemExit(f"Erro no {f.name}: {e}")
        sch = cfg.esquematico_path
        if not cfg.esquematico:
            raise SystemExit(f"{f.name}: falta o esquemático ([placa] esquematico = \"<ficheiro>.kicad_sch\")")
        if sch is None or not sch.exists():
            raise SystemExit(f"{f.name}: o esquemático {cfg.esquematico!r} não existe")
        pcb = cfg.pcb_path if cfg.pcb else None
        if pcb is not None and not pcb.exists():
            raise SystemExit(f"{f.name}: a PCB {cfg.pcb!r} não existe")
        pcb = pcb_do_ficheiro(cfg, sch, pcb)
        fw = cfg.firmware_path
        return cfg, sch, pcb, fw, cfg.ligacoes == "cobre" and not so_esquema
    sch, fw = find_project(alvo, exigir_firmware=False)
    pcb = find_pcb(sch)
    cfg = projeto_sim.novo(alvo, sch, pcb, fw)
    return cfg, sch, pcb, fw, pcb is not None and not so_esquema


def pcb_do_ficheiro(cfg, sch: Path, pcb: Path | None) -> Path | None:
    """A PCB de um .pcb_sim: a de `pcb =` ou, sem ela e com `ligacoes = "cobre"`, a que está
    ao lado do esquemático (como o `criar` e o `importar`). O `_build` avisa que o ficheiro
    não a indica, ou dá erro se não houver nenhuma: a simulação nunca troca o cobre pelo
    esquemático sem o dizer."""
    if pcb is None and cfg.ligacoes == "cobre":
        return find_pcb(sch)
    return pcb


def cmd_criar(args) -> int:
    """Escreve o .pcb_sim de uma pasta de projeto com o que o pcbsim encontra sozinho."""
    from . import projeto_sim

    pasta = Path(args.projeto).resolve()
    sch, fw = find_project(pasta, exigir_firmware=False)
    if fw is None:
        print(f"Aviso: não encontrei o firmware (platformio.ini) em {pasta}; o .pcb_sim fica sem firmware.")
    pcb = find_pcb(sch)
    out = Path(args.saida).resolve().with_suffix(projeto_sim.EXTENSAO) if args.saida else None
    if out is None:
        # Por omissão no espaço de trabalho (~/Documents/pcbsim-placas/<id>/), como no MCP e
        # no Início: a pasta do KiCad e a do firmware só são lidas.
        from . import espaco

        esp = espaco.Espaco.carregar()
        ja = [Path(pl["pcb_sim"]) for p in esp.importados_de(pasta) for pl in p["placas"] if Path(pl["pcb_sim"]).exists()]
        if not ja:
            try:
                proj = esp.importar_kicad(pasta, nome=args.nome)
            except espaco.ErroEspaco as e:
                raise SystemExit(f"Erro: {e}")
            esp.guardar()
            f = Path(proj["placas"][0]["pcb_sim"])
            n = len(projeto_sim.carregar(f).externos or [])
            print(f"Criado {f} com {n} periférico(s) externo(s) (espaço de trabalho; aparece no Início).")
            return 0
        if not args.substituir:
            raise SystemExit(f"Este projeto já está no espaço de trabalho: {ja[0]} (usa --substituir para o refazer, ou -o para outro sítio)")
        out = ja[0]
    cfg = projeto_sim.novo(out.parent, sch, pcb, fw, args.nome or out.stem)
    cfg.caminho = out
    if cfg.caminho.exists() and not args.substituir:
        raise SystemExit(f"{cfg.caminho} já existe (usa --substituir para o reescrever)")
    nl = kicad.load(sch, use_kicad_cli=False if args.sem_kicad_cli else None)
    amb, _, _ = build_environment(nl, sch, pcb is not None, cfg, pcb)
    cfg.externos = projeto_sim.externos_para_criar(amb, fw)
    print(f"Criado {projeto_sim.guardar(cfg)} com {len(cfg.externos)} periférico(s) externo(s).")
    _indexar(nl, sch, amb)
    return 0


def _indexar(nl, sch: Path, amb) -> None:
    """Põe as peças do projeto no índice de componentes (nunca falha: é um extra)."""
    from . import componentes

    erro = componentes.registar_seguro(nl, sch, amb.pecas)
    if erro:
        print(f"Aviso: {erro}")


def cmd_validar(args) -> int:
    """Lê um .pcb_sim e mostra o ambiente que daí resulta (sem compilar nem simular)."""
    cfg, sch, pcb, fw, usar_cobre = carregar_projeto(args.ficheiro)
    nl = kicad.load(sch, use_kicad_cli=False if args.sem_kicad_cli else None)
    amb, ver, _ = build_environment(nl, sch, usar_cobre, cfg, pcb)
    print(f"Ficheiro: {cfg.caminho}")
    print(f"  Firmware: {fw or '(não indicado)'}{' · env ' + cfg.env if cfg.env else ''}")
    if cfg.pecas:
        print(f"  Fichas de peças no ficheiro: {', '.join(p['id'] for p in cfg.pecas)}")
    _print_ambiente(nl, amb, ver)
    erros = sum(a.gravidade == "erro" for a in amb.avisos)
    print(f"Resultado: {f'{erros} erro(s)' if erros else 'sem erros'}")
    # A verificação falha com erros na placa (cobre, sobretensões, correntes...) e sem MCU
    # numa placa que não se simula só pelo circuito.
    return 1 if erros or (amb.mcu is None and not so_circuito(amb)) else 0


def spice_do_projeto(alvo, niveis: dict[int, str] | None = None, fechados: dict[str, bool] | None = None,
                     sem_kicad_cli: bool = False):
    """Netlist SPICE (netlist_spice.NetlistSpice) de um projeto, pelas ligações da simulação (cobre)."""
    return spice_e_placa(alvo, niveis, fechados, sem_kicad_cli)[0]


def spice_e_placa(alvo, niveis: dict[int, str] | None = None, fechados: dict[str, bool] | None = None,
                  sem_kicad_cli: bool = False):
    """(NetlistSpice, netlist usada (cobre), Biblioteca) de um projeto."""
    from . import biblioteca, netlist_spice

    cfg, sch, pcb, _, usar_cobre = carregar_projeto(alvo)
    nl = kicad.load(sch, use_kicad_cli=False if sem_kicad_cli else None)
    amb, _, _, usada = _build(nl, sch, usar_cobre, cfg, pcb)
    validos = set(amb.mcu.gpio_por_pino.values()) if amb.mcu else set()
    for g in niveis or {}:
        if g not in validos:
            raise SystemExit(f"--gpio: o GPIO{g} não é um pino do MCU nesta placa"
                             + (f" (GPIOs: {', '.join(map(str, sorted(validos)))})" if validos else " (a placa não tem MCU)"))
    for ref in fechados or {}:
        if ref not in usada.components:
            raise SystemExit(f"--fechado: não há nenhum {ref} na placa")
    bib = biblioteca.Biblioteca.carregar(_pastas_biblioteca(cfg, sch), extras=cfg.pecas if cfg else None)
    pasta = cfg.pasta if getattr(cfg, "caminho", None) else Path(sch).parent
    ns = netlist_spice.gerar(usada, bib, amb, amb.dc.rails if amb.dc else amb.rails, niveis, fechados,
                             pasta=pasta, titulo=cfg.nome or Path(sch).stem)
    return ns, usada, bib


def cmd_spice(args) -> int:
    """Escreve a netlist SPICE da placa e, com --correr, resolve-a no ngspice."""
    niveis = {}
    for txt in args.gpio or []:
        g, _, n = txt.partition("=")
        n = n.strip().lower()
        try:
            gpio = int(g.strip().upper().removeprefix("GPIO"))
        except ValueError:
            gpio = None
        if gpio is None or n not in ("0", "1", "z"):
            raise SystemExit(f"--gpio {txt!r}: usa G=0, G=1 ou G=z (ex.: --gpio 2=1)")
        niveis[gpio] = n
    fechados = {ref: True for ref in args.fechado or []}
    ns = spice_do_projeto(args.projeto, niveis, fechados, args.sem_kicad_cli)
    if args.saida:
        Path(args.saida).write_text(ns.texto, encoding="utf-8")
        print(f"Netlist em {args.saida} ({len(ns.texto.splitlines())} linhas)")
    elif not args.correr:
        print(ns.texto, end="")
    for ref, porque in sorted(ns.omitidos.items()):
        print(f"Fora da simulação: {ref} ({porque})", file=sys.stderr)
    for a in ns.avisos:
        print(f"Aviso: {a}", file=sys.stderr)
    if args.correr:
        from . import spice

        r = spice.Ngspice.carregar().correr(ns.texto, args.correr)
        if r.plot.startswith("op"):
            for net, no in sorted(ns.nos.items()):
                if no != "0":
                    try:
                        print(f"{net.lstrip('/'):24s} {r[no][0]:9.4f} V".replace(".", ","))
                    except KeyError:
                        pass
        else:
            print(f"{r.plot}: {len(r.vetores)} vetores, {len(r.vetores.get('time', []))} pontos")
    return 0


def cmd_mcp(args) -> int:
    from . import servidor_mcp

    if args.instalar:
        try:
            f = servidor_mcp.instalar()
        except servidor_mcp.ErroFerramenta as e:
            print(f"Erro: {e}", file=sys.stderr)
            return 1
        print(f"pcbsim acrescentado a {f}. Fecha e volta a abrir o Claude Desktop para ver as ferramentas.")
        print(f"No Claude Code: claude mcp add pcbsim -- {sys.executable} -m pcbsim mcp")
        return 0
    return servidor_mcp.servir()


def passo_automatico_ms(amb) -> float:
    """Passo do relógio do pcbsim: 1 ms quando há modelos com tempos curtos (relés do
    sistema de tração, timeouts do CAN), senão 5 ms (botões, LEDs, energia)."""
    rapidos = {"pre_carga", "adc_isolado", "can"}
    return 1.0 if any(p.tipo in rapidos for p in amb.perifericos) else 5.0


def agendar_entradas(sim, entradas: list[str], duracao: float | None = None) -> None:
    """--entrada SW2=1@3: aos 3 s, premir o SW2 (para testes sem janela)."""
    for txt in entradas or []:
        try:
            ref, resto = txt.split("=", 1)
            valor, quando = resto.rsplit("@", 1)
            atraso = float(quando.replace(",", "."))
        except ValueError:
            raise SystemExit(f"--entrada {txt!r}: usa REF=0|1@segundos (ex.: SW2=1@3)")
        if atraso < 0:
            raise SystemExit(f"--entrada {txt!r}: o tempo (depois do @) não pode ser negativo")
        if duracao is not None and atraso > duracao:
            print(f"Aviso: --entrada {txt}: aos {quando} s, depois do fim da simulação (--duracao {duracao:g}); não vai acontecer.")
        m = next((m for m in sim.models if m.p.ref == ref and (hasattr(m, "nivel") or m.p.tipo in ("sensor", "bateria", "can", "pre_carga"))), None)
        if m is None:
            raise SystemExit(f"--entrada: {ref} não é uma entrada desta placa")
        if m.p.tipo in ("can", "pre_carga"):  # CAN=100#01@3 · TS=f2_aberto=1@2 · TS=acumulador_v=400@1
            val = valor
        elif m.p.tipo == "bateria":  # BAT1=20@3: carga a 20 %
            val = {"carga_pct": float(valor.replace(",", ".").rstrip("%"))}
        elif m.p.tipo == "sensor":  # SHT1=30@3 (°C) ou SHT1=30/70@3 (°C/% de humidade)
            t, _, h = valor.partition("/")
            val = {"temperatura_c": float(t.replace(",", "."))}
            if h:
                val["humidade"] = float(h.replace(",", "."))
        else:
            val = float(valor.replace(",", ".")) if getattr(m, "analogico", False) else valor.strip() not in ("0", "false", "solto")
        sim.agendar(atraso, ref, val)


def avisos_do_arranque(sim, tempo_real: bool = False) -> None:
    """O que o terminal mostra depois de o QEMU arrancar."""
    if sim.runner.proc is not None:
        sem_relogio = not tempo_real and not sim.runner.passos
        print(f"Relógio: {sim.relogio()}" + (" (este QEMU não tem o relógio do pcbsim; corre `pcbsim instalar-qemu --compilar`)" if sem_relogio else ""))
    if not sim.runner.entradas and any(hasattr(m, "nivel") for m in sim.models) and sim.runner.proc is not None:
        print("Aviso: este QEMU não recebe entradas; o firmware não vê os botões. Corre `pcbsim instalar-qemu --compilar`.")


def mostrar_eventos(serie: bool = False):
    """Ouvinte que escreve no terminal as mudanças dos periféricos (e a porta série, com `serie`)."""
    ultimo_texto: dict[str, str] = {}

    def show(ev):
        if ev.tipo == "periferico":
            d = ev.dados
            if d.get("i2c") and ultimo_texto.get(d["ref"]) == d["texto"]:
                return  # o ecrã muda de imagem a toda a hora: só se mostram as mudanças de estado
            ultimo_texto[d["ref"]] = d["texto"]
            print(f"[{ev.t:7.3f}s] {d['ref']} {d['texto']}")
        elif ev.tipo == "sistema" and ev.dados.get("estado") == "brownout":
            print(f"[{ev.t:7.3f}s] BROWNOUT: {ev.dados.get('motivo', '')}")
        elif ev.tipo == "serie" and serie:
            print(f"[{ev.t:7.3f}s] série: {ev.dados['linha']}")

    return show


PASSO_SEM_MCU_MS = 10  # placa sem MCU: o circuito resolve-se a cada 10 ms (DC)


def so_circuito(amb) -> bool:
    """Placa sem MCU que mesmo assim se simula: tem entradas ou saídas do circuito."""
    return amb.mcu is None and any(p.ativo == "circuito" for p in amb.perifericos)


def cmd_simular(args) -> int:
    if not args.sem_interface:
        # Com a janela: Início, Preparar e Simular na mesma janela (janela.py).
        from . import janela

        return janela.main(args.projeto, simular=not args.preparar, opcoes=janela.Opcoes.de_args(args), flash=args.flash,
                           env=args.env, entradas=args.entrada or [], so_esquema=args.so_esquema)
    from .sim import Simulacao

    cfg, sch, pcb, fw, usar_cobre = carregar_projeto(args.projeto, args.so_esquema)
    proj = cfg.pasta
    work = proj / ".pcbsim"
    work.mkdir(exist_ok=True)

    nl = kicad.load(sch, use_kicad_cli=False if args.sem_kicad_cli else None)
    amb, ver, _, usada = _build(nl, sch, usar_cobre, cfg, pcb)
    _print_ambiente(nl, amb, ver)
    _indexar(nl, sch, amb)
    (work / "ambiente.json").write_text(json.dumps(amb.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if amb.mcu is None and not so_circuito(amb):
        return 1

    placa = None
    pcb = pcb or find_pcb(sch)
    if pcb:
        from . import kicad_pcb

        placa = kicad_pcb.parse_pcb(pcb)
        print(f"Placa: {pcb.name} ({len(placa['componentes'])} componentes)")

    if amb.mcu is None:
        # Placa sem MCU: só o circuito, com o relógio do pcbsim (sem firmware nem QEMU).
        print("Sem MCU: simula-se só o circuito.")
        flash, passo_s = None, (args.passo_ms or PASSO_SEM_MCU_MS) / 1000
        sim = Simulacao(amb, flash, placa=placa, nome=cfg.nome or proj.name, passo_s=passo_s, ritmo_real=not args.duracao)
        return _correr(sim, args, amb)
    if not args.flash and cfg.flash and cfg.flash_path and cfg.flash_path.exists():
        args.flash = str(cfg.flash_path)
    args.env = args.env or cfg.env or None
    if not args.flash and (fw is None or not ((fw / "platformio.ini").exists() or firmware.e_sketch(fw))):
        raise SystemExit(f"Não encontrei o firmware (platformio.ini ou sketch do Arduino) em {fw or proj}")
    flash = Path(args.flash) if args.flash else _build_flash(fw, args.env, work, amb.mcu.familia if amb.mcu else "esp32")
    aviso_qemu = qemu.aviso_patch(qemu.find_qemu())
    if aviso_qemu:
        print(f"Aviso: {aviso_qemu}")
        amb.avisos.insert(0, board.Aviso("aviso", aviso_qemu[0].upper() + aviso_qemu[1:], [], "qemu"))
    passo_s = None
    if not args.tempo_real:
        if qemu.tem_relogio(qemu.find_qemu()):
            passo_s = (args.passo_ms or passo_automatico_ms(amb)) / 1000
    if args.deterministico and passo_s is None:
        print("Aviso: --deterministico precisa do relógio do pcbsim no QEMU; a simulação corre em tempo real.")
    sim = Simulacao(amb, flash, placa=placa, nome=cfg.nome or proj.name, passo_s=passo_s,
                    icount=bool(args.deterministico and passo_s), ritmo_real=False)
    sim.cosim_paralelo = getattr(args, "spice_paralelo", False)
    return _correr(sim, args, amb)


def _correr(sim, args, amb) -> int:
    """Corre a simulação no terminal até ao fim (`--duracao`) ou ao Ctrl+C e mostra o resumo."""
    sim.listeners.append(mostrar_eventos(args.serie))
    import signal

    def _terminar(*_):  # kill <pid>: arrumar como no Ctrl+C (o QEMU não pode ficar a correr)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminar)
    if args.acelerar_bateria and getattr(amb, "energia", None) is not None:
        amb.energia.acelerar = args.acelerar_bateria
    agendar_entradas(sim, args.entrada, args.duracao)
    sim.perfil_python = bool(getattr(args, "perfil_python", False))
    sim.start()
    avisos_do_arranque(sim, args.tempo_real)
    t_real0 = time.monotonic()
    pontas = getattr(args, "ponta", None) or []
    if pontas:
        _manter_pontas(sim, pontas)
    try:
        if args.duracao:
            sim.wait(args.duracao)
        else:
            while sim.runner.running():
                time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        t_real = time.monotonic() - t_real0
        t_sim = sim.tempo()
        sim.stop()
    if t_sim > 0 and t_real > 0:  # quanto tempo real custou cada segundo simulado
        print(f"Ritmo: {t_sim:.2f} s simulados em {t_real:.2f} s reais = {t_real / t_sim:.2f} s reais por s simulado".replace(".", ","))
    if getattr(args, "perfil", False) or getattr(args, "perfil_python", False):
        mostrar_perfil(sim, t_real)
    if pontas and getattr(sim, "_cosim_erro", ""):
        print(f"Osciloscópio analógico: {sim._cosim_erro}", file=sys.stderr)
    if sim.erro:
        print(f"Erro: {sim.erro}", file=sys.stderr)
    if not sim.runner.running() and sim.runner.proc and sim.runner.proc.returncode not in (0, -15, None):
        print("O QEMU terminou com erro:\n" + "\n".join(sim.runner.stderr_tail), file=sys.stderr)
    resumo = {m.p.ref: m.transicoes for m in sim.models if hasattr(m, "transicoes")}
    print("Resumo (mudanças de estado): " + (", ".join(f"{ref} {n}" for ref, n in resumo.items()) or "nenhum periférico"))
    if sim.energia is not None:
        for ref, f in sim.energia.fontes.items():
            extra = f", carga {f['carga_pct']:.1f} %" if f.get("carga_pct") is not None else ""
            print(f"Energia no fim: {ref} {f['tensao']:.2f} V, {f['corrente_ma']:.1f} mA{extra}".replace(".", ","))
    from .sim import ecra_texto

    for m in sim.models:
        if m.p.tipo == "ecra" and getattr(m, "imagem", ""):
            print(f"Ecrã {m.p.ref} no fim:")
            print(ecra_texto(m.imagem, m.estado))
    # Periféricos que deviam mudar: os comandados por GPIO e os que o cobre deixou sem ligação.
    mudam = [m for m in sim.models if (m.p.gpio >= 0 or m.p.detalhes.get("avaria") or m.p.ativo == "circuito")
             and m.p.tipo not in ("ecra", "sensor", "botao", "interruptor")]
    if amb.alimentacao:
        print(f"A placa não arranca: {amb.alimentacao}")
    if sim.houve_brownout:
        print("A placa teve brownout: o MCU ficou abaixo da tensão mínima.")
        if args.falhar_com_brownout:
            return 3
    if args.esperar_transicoes:
        poucas = [m for m in mudam if m.transicoes < args.esperar_transicoes]
        if poucas:
            print(f"Falhou: esperava pelo menos {args.esperar_transicoes} mudanças em cada periférico.")
            for m in poucas:
                porque = f" (não funciona: {m.p.detalhes['avaria']})" if m.p.detalhes.get("avaria") else ""
                print(f"  {m.p.ref}: {m.transicoes} mudança(s){porque}")
            return 2
    return 0


def mostrar_perfil(sim, t_real: float) -> None:
    """Onde foi o tempo real de cada passo do relógio, em µs por passo."""
    pf = sim.perfil
    n = pf["passos"]
    if not n:
        print("Perfil: sem passos do relógio (a simulação não correu por passos).")
        return

    def us(s: float) -> str:
        return f"{s / n * 1e6:7.0f} µs"

    passo = getattr(sim.runner, "passo_s", None) or 0.0
    linhas = [f"Perfil ({n} passos de {passo * 1e3:g} ms; {t_real / n * 1e6:.0f} µs reais por passo):".replace(".", ",")]
    q = getattr(sim.runner, "perfil", None)
    if q and q.get("passos"):
        linhas += [
            f"  QEMU, pedido 'cont'        {us(q['cont'])}",
            f"  QEMU, a correr até parar   {us(q['ate_stop'])}  (sem -icount o relógio virtual anda com o do Mac: ≥ o passo)",
            f"  QEMU, ler o rasto até lá   {us(q['rasto'])}",
        ]
    else:
        linhas.append(f"  QEMU (total)               {us(pf['qemu'])}")
    linhas += [
        f"  modelos, entradas, energia {us(pf['modelos'])}",
        f"  ngspice (osciloscópio)     {us(pf['cosim'])}",
        f"  fora do ciclo              {us(max(t_real - pf['qemu'] - pf['modelos'] - pf['cosim'], 0.0))}",
    ]
    print("\n".join(linhas))
    if getattr(sim, "perfil_stats", None) is not None:
        import io
        import pstats

        out = io.StringIO()
        st = pstats.Stats(sim.perfil_stats, stream=out)
        st.sort_stats("tottime").print_stats(25)
        print("Funções do ciclo com mais tempo próprio (cProfile; os tempos ficam maiores com ele):")
        print("\n".join(x for x in out.getvalue().splitlines() if x.strip()))


def _manter_pontas(sim, pontas: list[str]) -> None:
    """Pede as nets `pontas` ao osciloscópio analógico enquanto a simulação corre, como a
    janela faz com as pontas `V:` postas (o ngspice só corre enquanto há pedidos)."""
    import threading

    nets = [p.removeprefix("V:") for p in pontas]
    conhecidas = {n.lstrip("/") for n in sim.nets_analogicas()}
    fora = [n for n in nets if n.lstrip("/") not in conhecidas]
    if fora:
        print(f"Aviso: sem estas nets no circuito SPICE: {', '.join(fora)}")

    def _pedir():
        while sim.runner.running():
            sim.pedir_analogico(nets)
            time.sleep(0.5)

    sim.pedir_analogico(nets)
    threading.Thread(target=_pedir, daemon=True, name="pontas").start()


def _marcar_recente(ficheiro: Path, nl, amb, ver) -> None:
    """Põe o projeto no topo da lista do Início, com o resumo da placa. Nunca impede a simulação."""
    from . import espaco

    try:
        esp = espaco.Espaco.carregar()
        esp.marcar_aberto(ficheiro, espaco.resumo_de(nl, amb, ver))
        esp.guardar()
    except Exception as e:  # noqa: BLE001
        print(f"Aviso: não consegui atualizar a lista de projetos: {e}")


def cmd_componentes(args) -> int:
    """Índice local de componentes e datasheets (~/.pcbsim/componentes)."""
    from . import componentes

    chave = None
    with componentes.Indice() as ind:
        if args.projeto:
            cfg, sch, pcb, fw, usar = carregar_projeto(args.projeto)
            nl = kicad.load(sch, use_kicad_cli=False if args.sem_kicad_cli else None)
            amb, _, _, _ = _build(nl, sch, usar, cfg, pcb)
            chave = sch.resolve()
            mpns = ind.registar(nl, chave, amb.pecas, chave.parent)
            print(f"{len(mpns)} componente(s) de {sch.name} no índice ({ind.pasta}).")
        if args.descarregar:
            ok = falhou = 0
            for c in ind.listar(projeto=chave):
                if c["datasheet"] or not c["url"]:
                    continue
                try:
                    c = ind.obter(c["mpn"])
                    ok += 1
                    print(f"  {c['mpn']}: {c['datasheet']['paginas']} página(s)")
                except componentes.ErroComponentes as e:
                    falhou += 1
                    print(f"  {c['mpn']}: {e}", file=sys.stderr)
            print(f"Datasheets descarregadas: {ok}" + (f"; falharam {falhou} (descarrega-as no browser e usa a ferramenta "
                  "MCP ler_datasheet com o ficheiro)" if falhou else "") + ".")
        try:
            res = ind.procurar(args.procurar, mpn=args.mpn or "") if args.procurar else ind.listar(projeto=chave)
        except componentes.ErroComponentes as e:
            print(f"Erro: {e}", file=sys.stderr)
            return 1
    if not res:
        print("Nada no índice." if not args.procurar else "Nada encontrado.")
        return 0
    for c in res:
        print(componentes.descrever(c, com_projetos=chave is None))
    sem = sum(1 for c in res if not c["datasheet"] and c["url"])
    if sem and not args.descarregar and not args.procurar:
        print(f"\n{sem} datasheet(s) por descarregar: pcbsim componentes {args.projeto or ''} --descarregar".replace("  ", " "))
    return 0


def _tres_numeros(texto: str | None, nome: str, escalar: bool = False):
    if texto is None:
        return None
    try:
        v = [float(x.replace(",", ".")) for x in texto.replace(";", " ").replace("/", " ").split()]
    except ValueError:
        raise SystemExit(f"--{nome}: números separados por espaços ou ';' (ex.: \"0 0 1,5\")")
    if escalar and len(v) == 1:
        return v[0]
    if len(v) != 3:
        raise SystemExit(f"--{nome}: são 3 números (x y z)" + (" ou um número só" if escalar else ""))
    return v


def cmd_modelos3d(args) -> int:
    """Modelos 3D da placa: de onde vem cada um, os que faltam, e importar um à mão."""
    from . import kicad_pcb, modelos3d

    cfg, sch, pcb, _, _ = carregar_projeto(args.projeto, so_esquema=True)
    pcb = pcb or find_pcb(sch)
    if pcb is None:
        raise SystemExit(f"Não há .kicad_pcb ao lado de {sch.name}: sem placa não há modelos 3D.")
    placa = kicad_pcb.parse_pcb(pcb)
    nl = kicad.load(sch, use_kicad_cli=False if args.sem_kicad_cli else None)
    if args.importar:
        footprint, ref = args.footprint or "", args.ref or ""
        if args.para:
            fp = next((c for c in placa["componentes"] if c["ref"] == args.para), None)
            if fp is None:
                raise SystemExit(f"Não há {args.para} na placa.")
            if not fp["lib"]:
                raise SystemExit(f"O {args.para} não tem footprint; usa --ref {args.para} (biblioteca do projeto).")
            footprint = fp["lib"]
        pasta = None
        if args.biblioteca == "projeto" or ref:
            if not (cfg.caminho and cfg.caminho.exists()):
                raise SystemExit("A biblioteca do projeto fica ao lado do .pcb_sim, e este projeto ainda não o tem "
                                 "(cria-o com `pcbsim criar` ou guarda-o na janela).")
            pasta = cfg.pasta
        try:
            a = modelos3d.importar(
                args.importar, footprint=footprint, mpn=args.mpn or "", ref=ref, pasta_projeto=pasta,
                offset=_tres_numeros(args.offset, "offset"), rotacao=_tres_numeros(args.rotacao, "rotacao"),
                escala=_tres_numeros(args.escala, "escala", escalar=True), substituir=args.substituir,
            )
        except modelos3d.ErroModelo as e:
            dica = "; para o trocar, junta --substituir" if isinstance(e, modelos3d.JaAssociado) else ""
            print(f"Erro: {e}{dica}", file=sys.stderr)
            return 1
        print(f"Importado: {a.descrever()}\n  {a.toml}")
    assoc = _modelos_associados(placa, cfg, nl, sch)
    itens = modelos3d.estado(placa, pcb.parent, descarregar=args.descarregar)
    contagem = {k: sum(1 for i in itens if i["estado"] == k) for k in modelos3d.ESTADOS}
    print(f"Placa: {pcb.name} · {len(itens)} componente(s) montado(s)")
    for k, n in contagem.items():
        if n and k not in modelos3d.FALTAM:
            print(f"  {modelos3d.ESTADOS[k]}: {n}")
    faltam = [i for i in itens if i["estado"] in modelos3d.FALTAM]
    if faltam:
        print(f"Sem modelo 3D ({len(faltam)}; na janela ficam com uma forma simples):")
        for i in faltam:
            print(f"  {i['ref']:<6} {i['valor'][:18]:<18} {i['footprint'] or '(sem footprint)'}  · {modelos3d.ESTADOS[i['estado']]}")
        print(f"Para importar um STEP: pcbsim modelos3d {args.projeto} --importar <ficheiro.step> --para <REF>")
    else:
        print("Todos os componentes têm modelo 3D.")
    if assoc:
        print(f"Associados à mão: {', '.join(assoc)}")
    print(f"Bibliotecas: {modelos3d.dir_utilizador()} · {modelos3d.dir_projeto(cfg.pasta)}")
    return 0


def cmd_perifericos(args) -> int:
    """Mostra o catálogo de periféricos (fichas do pcbsim, do utilizador e do projeto)."""
    from . import perifericos, projeto_sim

    pasta = None
    if args.projeto:
        p = Path(args.projeto).resolve()
        pasta = p.parent if p.suffix == projeto_sim.EXTENSAO else p
    cat = perifericos.catalogo(pasta)
    atual = None
    for f in cat.lista():
        if f.categoria != atual:
            atual = f.categoria
            print(f"\n{perifericos.CATEGORIAS[atual]}")
        par = ", ".join(f"{k} = {_valor_toml(k, v)}" for k, v in f.parametros.items())
        origem = "" if f.origem == "pcbsim" else f"  [{f.origem}]"
        print(f"  {f.id:<26} {f.nome}  ({f.motor}{': ' + par if par else ''}){origem}")
    print(f"\nNo .pcb_sim: predefinicao = \"<id>\" num [[externo]]. Fichas novas: {perifericos.dir_utilizador()}"
          + (f" ou {pasta / perifericos.PASTA_PROJETO}" if pasta else "") + " (formato em biblioteca/perifericos/LEIA-ME.md).")
    for erro in cat.erros:
        print(f"Erro: {erro}", file=sys.stderr)
    return 1 if cat.erros else 0


def _valor_toml(k: str, v) -> str:
    from . import projeto_sim

    if k == "endereco" and isinstance(v, int) and not isinstance(v, bool):
        return f"0x{v:02X}"
    return projeto_sim._valor(v)


def cmd_inicio(args) -> int:
    from . import janela

    return janela.main()


def cmd_projetos(args) -> int:
    from . import espaco

    esp = espaco.Espaco.carregar()
    try:
        if args.importar_kicad:
            for ja in esp.importados_de(args.importar_kicad):
                print(f"Aviso: esta pasta já estava importada como {ja['id']} ({ja['nome']}); fica outra cópia.")
            p = esp.importar_kicad(args.importar_kicad, args.firmware, args.nome)
            esp.guardar()
            print(f"Importado: {p['nome']} -> {p['placas'][0]['pcb_sim']}")
        elif args.importar:
            p = esp.registar(args.importar)
            esp.guardar()
            print(f"Na lista: {p['nome']} ({p['placas'][0]['pcb_sim']})")
        elif args.remover:
            esp.remover(args.remover)
            esp.guardar()
            print(f"Tirado da lista: {args.remover} (os ficheiros ficam no disco)")
    except espaco.ErroEspaco as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 1
    projetos = esp.listar()
    if not projetos:
        print(f"Ainda não há projetos (espaço de trabalho: {espaco.raiz()}).")
    for p in projetos:
        falta = "" if p["existe"] else "  [ficheiro em falta]"
        print(f"{p['id']:<24} {p['nome']:<28} {p['placas'][0]['pcb_sim']}{falta}")
    return 0


def find_pcb(sch: Path) -> Path | None:
    same = sch.with_suffix(".kicad_pcb")
    if same.exists():
        return same
    others = sorted(sch.parent.glob("*.kicad_pcb"))
    return others[0] if others else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pcbsim", description="Simulador de PCBs com o firmware real do MCU")
    ap.add_argument("--version", action="version", version=f"pcbsim {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("verificar", help="verifica KiCad, PlatformIO e QEMU")
    s.set_defaults(fn=cmd_verificar)

    s = sub.add_parser("instalar-qemu", help="descarrega o QEMU da Espressif para ~/.pcbsim")
    s.add_argument("--compilar", action="store_true", help="compila o QEMU com o patch das entradas (botões, sensores)")
    s.set_defaults(fn=cmd_instalar_qemu)

    s = sub.add_parser("importar", help="lê um esquemático KiCad e mostra o ambiente")
    s.add_argument("esquema")
    s.add_argument("-o", "--saida", help="guarda o ambiente em JSON")
    s.add_argument("--netlist", action="store_true", help="mostra a netlist completa")
    s.add_argument("--sem-kicad-cli", action="store_true", help="usa sempre o leitor próprio")
    s.add_argument("--so-esquema", action="store_true", help="ignora o cobre da PCB (ligações só do esquemático)")
    s.set_defaults(fn=cmd_importar)

    s = sub.add_parser("compilar", help="compila o firmware com o PlatformIO (a pasta do firmware só é lida)")
    s.add_argument("firmware")
    s.add_argument("-e", "--env")
    s.add_argument("-o", "--saida", help="pasta da compilação (por omissão, ~/.pcbsim/compilar/<pasta do firmware>)")
    s.set_defaults(fn=cmd_compilar)

    s = sub.add_parser("criar", help="escreve o ficheiro .pcb_sim de uma pasta de projeto")
    s.add_argument("projeto", help="pasta com o .kicad_sch e o firmware")
    s.add_argument("-o", "--saida", help="caminho do .pcb_sim (por omissão, no espaço de trabalho: ~/Documents/pcbsim-placas/<id>/)")
    s.add_argument("--nome", help="nome do projeto de simulação")
    s.add_argument("--substituir", action="store_true", help="reescreve o ficheiro se já existir")
    s.add_argument("--sem-kicad-cli", action="store_true")
    s.set_defaults(fn=cmd_criar)

    s = sub.add_parser("validar", help="lê um .pcb_sim e mostra o ambiente (sem simular)")
    s.add_argument("ficheiro", help="ficheiro .pcb_sim ou pasta de projeto")
    s.add_argument("--sem-kicad-cli", action="store_true")
    s.set_defaults(fn=cmd_validar)

    s = sub.add_parser("simular", help="abre a placa na janela, compila e corre (sem janela com --sem-interface)")
    s.add_argument("projeto", help="ficheiro .pcb_sim ou pasta com o .kicad_sch e o firmware")
    s.add_argument("-e", "--env")
    s.add_argument("--flash", help="usa esta imagem de flash em vez de compilar")
    s.add_argument("--duracao", type=_positivo, help="segundos a simular (por omissão, até Ctrl+C)")
    s.add_argument("--sem-interface", action="store_true", help="não abre a janela (só terminal)")
    s.add_argument("--preparar", action="store_true", help="abre a janela no Preparar (sem compilar nem arrancar o QEMU)")
    s.add_argument("--serie", action="store_true", help="mostra a porta série no terminal")
    s.add_argument("--porta", type=int, default=0, help="porta interna da interface (0 = livre)")
    s.add_argument("--sem-kicad-cli", action="store_true")
    s.add_argument("--so-esquema", action="store_true", help="ignora o cobre da PCB (ligações só do esquemático)")
    s.add_argument("--esperar-transicoes", type=int, help="falha (código 2) se algum periférico mudar menos vezes")
    s.add_argument("--falhar-com-brownout", action="store_true", help="sai com o código 3 se o MCU ficar sem tensão")
    s.add_argument("--acelerar-bateria", type=_positivo, metavar="N", help="as baterias descarregam N vezes mais depressa")
    s.add_argument("--entrada", action="append", metavar="REF=valor@s", help="muda uma entrada a meio (SW2=1@3, J3.1=2.5@2 volts, SHT1=30/70@4 °C/%%, BAT1=20@5 %% de carga); pode repetir-se")
    s.add_argument("--passo-ms", type=_positivo, metavar="MS", help="passo do relógio do pcbsim (por omissão 1 ms com sistema de tração, ADC isolado ou CAN, senão 5 ms)")
    s.add_argument("--tempo-real", action="store_true", help="sem o relógio do pcbsim: o QEMU corre sem parar e os modelos seguem o relógio do Mac")
    s.add_argument("--deterministico", action="store_true", help="com -icount: o mesmo resultado em todas as corridas (mais lento)")
    s.add_argument("--ponta", action="append", metavar="NET", help="com --sem-interface: calcula esta net no ngspice durante a simulação, como uma ponta V: do osciloscópio (pode repetir-se); mostra o ritmo no fim")
    s.add_argument("--perfil", action="store_true", help="com --sem-interface: mostra no fim onde foi o tempo real de cada passo do relógio (QEMU, modelos, ngspice)")
    s.add_argument("--perfil-python", action="store_true", help="como --perfil, e corre o ciclo com o cProfile (mostra as funções com mais tempo)")
    s.add_argument("--spice-paralelo", action="store_true", help="o ngspice do osciloscópio calcula enquanto o QEMU corre (mais rápido; as tensões do circuito chegam ao firmware um passo mais tarde)")
    s.set_defaults(fn=cmd_simular)

    s = sub.add_parser("spice", help="netlist SPICE da placa (ligações do cobre) e, com --correr, o ngspice")
    s.add_argument("projeto", help=".pcb_sim, pasta do projeto ou esquemático")
    s.add_argument("-o", "--saida", help="escreve a netlist neste ficheiro")
    s.add_argument("--gpio", action="append", metavar="G=0|1|z", help="nível de um GPIO de saída (repete-se)")
    s.add_argument("--fechado", action="append", metavar="REF", help="botão/interruptor fechado (repete-se)")
    s.add_argument("--correr", metavar="ANALISE", help='análise no ngspice, ex.: "op" ou "tran 10u 5m"')
    s.add_argument("--sem-kicad-cli", action="store_true", help="lê o esquemático sem o kicad-cli")
    s.set_defaults(fn=cmd_spice)

    s = sub.add_parser("mcp", help="servidor MCP (stdio) para a IA ver a placa e escrever o .pcb_sim")
    s.add_argument("--instalar", action="store_true", help="acrescenta o pcbsim à configuração do Claude Desktop")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("componentes", help="índice local de componentes e datasheets (~/.pcbsim/componentes)")
    s.add_argument("projeto", nargs="?", help="pasta ou .pcb_sim: põe as peças do projeto no índice e mostra-as")
    s.add_argument("--descarregar", action="store_true", help="descarrega as datasheets que faltam (do projeto, ou todas)")
    s.add_argument("--procurar", metavar="TEXTO", help="procura no MPN, fabricante, descrição e texto das datasheets")
    s.add_argument("--mpn", help="com --procurar: só na datasheet deste componente")
    s.add_argument("--sem-kicad-cli", action="store_true")
    s.set_defaults(fn=cmd_componentes)

    s = sub.add_parser("modelos3d", help="modelos 3D da placa: os que faltam, e importar um STEP à mão")
    s.add_argument("projeto", help="pasta do projeto ou .pcb_sim")
    s.add_argument("--descarregar", action="store_true", help="experimenta descarregar os da biblioteca oficial do KiCad")
    s.add_argument("--importar", metavar="FICHEIRO", help="modelo STEP ou VRML (ficheiro ou endereço http(s)) a juntar à biblioteca")
    s.add_argument("--para", metavar="REF", help="com --importar: para o footprint deste componente (ex.: K1)")
    s.add_argument("--footprint", help="com --importar: para este footprint (ex.: Relay_THT:Relay_SPDT_Finder_36.11)")
    s.add_argument("--mpn", help="com --importar: para todas as peças com este MPN")
    s.add_argument("--ref", help="com --importar: só para este componente deste projeto")
    s.add_argument("--biblioteca", choices=("utilizador", "projeto"), default="utilizador",
                   help="com --importar: onde guardar (por omissão, na do utilizador, que vale para todas as placas)")
    s.add_argument("--offset", metavar="X Y Z", help="deslocamento em mm, como no KiCad")
    s.add_argument("--rotacao", metavar="X Y Z", help="rotação em graus, como no KiCad")
    s.add_argument("--escala", metavar="S", help="escala (um número ou X Y Z)")
    s.add_argument("--substituir", action="store_true", help="troca o modelo já associado à mesma chave")
    s.add_argument("--sem-kicad-cli", action="store_true")
    s.set_defaults(fn=cmd_modelos3d)

    s = sub.add_parser("perifericos", help="mostra o catálogo de periféricos externos (predefinicao no .pcb_sim)")
    s.add_argument("projeto", nargs="?", help="pasta ou .pcb_sim do projeto (para incluir as fichas do projeto)")
    s.set_defaults(fn=cmd_perifericos)

    s = sub.add_parser("inicio", help="abre a janela Início (lista de projetos)")
    s.set_defaults(fn=cmd_inicio)

    s = sub.add_parser("projetos", help="lista os projetos do espaço de trabalho (ou acrescenta um)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--importar-kicad", metavar="PASTA", help="importa a pasta (ou o .kicad_pro) de um projeto KiCad")
    g.add_argument("--importar", metavar="FICHEIRO", help="acrescenta um .pcb_sim existente à lista")
    g.add_argument("--remover", metavar="ID", help="tira o projeto da lista (sem apagar ficheiros)")
    s.add_argument("--firmware", help="com --importar-kicad: pasta do firmware, se estiver fora da do KiCad")
    s.add_argument("--nome", help="com --importar-kicad: nome do projeto")
    s.set_defaults(fn=cmd_projetos)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (kicad.KicadError, firmware.FirmwareError, qemu.QemuError, projeto_sim.ErroPcbSim, SExprError) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
