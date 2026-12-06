"""Servidor MCP: o que a IA usa para ver a placa e escrever o .pcb_sim."""

import io
import json
import shutil
from pathlib import Path

import pytest

from pcbsim import kicad, servidor_mcp

EX = Path(__file__).resolve().parent.parent / "examples"


def _conversa(*pedidos):
    entrada = io.StringIO("".join(json.dumps(p) + "\n" for p in pedidos))
    saida = io.StringIO()
    servidor_mcp.servir(entrada, saida)
    return [json.loads(l) for l in saida.getvalue().splitlines()]


def _chamar(nome, **args):
    r = servidor_mcp.tratar({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": nome, "arguments": args}})
    res = r["result"]
    return res["isError"], res["content"][0]["text"]


@pytest.fixture
def pot(tmp_path) -> Path:
    d = tmp_path / "pot"
    shutil.copytree(EX / "potenciometro", d, ignore=shutil.ignore_patterns(".pcbsim", "*.pcb_sim"))
    return d


def _toml_ao_lado(pot) -> tuple[str, Path]:
    """O .pcb_sim do exemplo numa pasta ao lado da do KiCad (que o MCP só lê)."""
    toml = (EX / "potenciometro" / "potenciometro.pcb_sim").read_text(encoding="utf-8")
    for k in ("potenciometro.kicad_sch", "potenciometro.kicad_pcb"):
        toml = toml.replace(f'"{k}"', f'"../{pot.name}/{k}"')
    toml = toml.replace('pasta = "firmware"', f'pasta = "../{pot.name}/firmware"')
    sim = pot.parent / "sim"
    sim.mkdir(exist_ok=True)
    return toml, sim


def test_protocolo():
    r = _conversa(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nao/existe"},
    )
    assert [x["id"] for x in r] == [1, 2, 3]  # a notificação não tem resposta
    assert r[0]["result"]["protocolVersion"] == "2025-06-18" and r[0]["result"]["serverInfo"]["name"] == "pcbsim"
    nomes = {t["name"] for t in r[1]["result"]["tools"]}
    assert {"inspecionar_placa", "escrever_pcb_sim", "ler_pcb_sim", "formato"} <= nomes
    assert r[2]["error"]["code"] == -32601


def test_inspecionar_e_criar(pot):
    erro, t = _chamar("inspecionar_placa", projeto=str(pot))
    assert not erro and "GPIO34" in t and '"pcb_sim": null' in t
    dados = json.loads(t.split("Dados (JSON):\n", 1)[1])
    assert any(p["pino"] == "J3.1" and p["gpio"] == 34 for c in dados["conectores"] for p in c["pinos"])
    assert "GPIO34 [analogico]" in t and dados["gpios_no_firmware"]["34"] == "analogico"
    # Por omissão no espaço de trabalho: a pasta do KiCad só se lê.
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot))
    from pcbsim import espaco

    f = espaco.raiz() / "potenciometro" / "potenciometro.pcb_sim"
    assert not erro and f.exists() and not list(pot.glob("*.pcb_sim"))
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot))
    assert erro and "já está no espaço de trabalho" in t
    assert not _chamar("criar_pcb_sim", projeto=str(pot), substituir=True)[0]
    # Com destino, onde se pedir (os caminhos ficam relativos ao .pcb_sim).
    outra = pot.parent / "outra"
    outra.mkdir()
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot), destino=str(outra))
    assert not erro and (outra / "pot.pcb_sim").exists() and 'esquematico = "../pot/' in t
    assert _chamar("criar_pcb_sim", projeto=str(pot), destino=str(outra))[0]  # já existe


def test_pinos_firmware_e_pontos_a_rever(pot):
    erro, t = _chamar("pinos_firmware", projeto=str(pot))
    # Sem .pcb_sim, o pino do potenciómetro aparece como sinal; o firmware faz analogRead nele.
    assert not erro and "GPIO34 [analogico]: J3.1 (sinal, J3.1)" in t and "Muda o tipo para `analogico`" in t
    # Um analógico escrito como sinal, um campo com erro de escrita e duas fontes ligadas.
    toml = (EX / "potenciometro" / "potenciometro.pcb_sim").read_text(encoding="utf-8")
    toml = toml.replace('tipo = "analogico"', 'tipo = "sinal"').replace('nome = "LED_EXT"', 'nome = "LED_EXT"\nativ = "alto"')
    toml += '\n[[externo]]\nid = "USB"\ntipo = "fonte"\nconector = "J2.1"\n\n[externo.parametros]\ntensao_v = 5.0\nvolts = 5\n'
    erro, t = _chamar("escrever_pcb_sim", caminho=str(pot / "x.pcb_sim"), conteudo=toml, apenas_validar=True)
    assert not erro and "Pontos a rever" in t
    assert "J3.1 (J3.1, GPIO34): está como `sinal`, mas o firmware usa-o como analogico" in t
    assert "campo(s) que o pcbsim não conhece: ativ" in t and "parâmetro(s) que o tipo fonte não usa: volts" in t
    assert "fontes ligadas ao mesmo tempo" in t and "ponto(s) a rever" in t


def test_escrever_valida_e_le(pot):
    toml, sim = _toml_ao_lado(pot)
    destino = sim / "meu.pcb_sim"
    erro, t = _chamar("escrever_pcb_sim", caminho=str(destino), conteudo=toml, apenas_validar=True)
    assert not erro and not destino.exists() and "sem erros" in t
    erro, t = _chamar("escrever_pcb_sim", caminho=str(destino), conteudo=toml)
    assert not erro and destino.read_text(encoding="utf-8") == toml and "sinal analógico no GPIO34" in t
    erro, t = _chamar("ler_pcb_sim", caminho=str(destino))
    assert not erro and "tensao_max_v = 3.3" in t
    # Um analógico num pino sem ADC: com erros não escreve, a não ser com forcar.
    mau = toml.replace('conector = "J3.1"', 'conector = "J3.1"\ngpio = 5', 1)
    erro, t = _chamar("escrever_pcb_sim", caminho=str(destino), conteudo=mau)
    assert erro and "não escrevi" in t and "não tem ADC" in t and destino.read_text(encoding="utf-8") == toml
    erro, t = _chamar("escrever_pcb_sim", caminho=str(destino), conteudo=mau, forcar=True)
    assert not erro and "ficou escrito com erros" in t and destino.read_text(encoding="utf-8") == mau


def test_nunca_escreve_nas_pastas_de_origem(pot):
    """A pasta do KiCad e a do firmware só se leem, diga a IA o que disser."""
    toml = (EX / "potenciometro" / "potenciometro.pcb_sim").read_text(encoding="utf-8")
    for alvo in (pot / "meu.pcb_sim", pot / "firmware" / "meu.pcb_sim"):
        erro, t = _chamar("escrever_pcb_sim", caminho=str(alvo), conteudo=toml.replace('"potenciometro.', '"../potenciometro.') if alvo.parent.name == "firmware" else toml)
        assert erro and "só lê" in t and not alvo.exists(), t
    # Só validar não escreve nada, por isso pode apontar para lá.
    assert not _chamar("escrever_pcb_sim", caminho=str(pot / "meu.pcb_sim"), conteudo=toml, apenas_validar=True)[0]
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot), destino=str(pot))
    assert erro and "só lê" in t and not list(pot.glob("*.pcb_sim"))
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot), destino=str(pot / "firmware" / "x.pcb_sim"))
    assert erro and "só lê" in t
    # A biblioteca de modelos do projeto fica ao lado do .pcb_sim: não se esse estiver na pasta do KiCad.
    (pot / "potenciometro.pcb_sim").write_text(toml, encoding="utf-8")  # um .pcb_sim antigo, ao lado do esquemático
    step = pot.parent / "m.step"
    step.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")
    erro, t = _chamar("associar_modelo3d", ficheiro=str(step), projeto=str(pot), ref="R1")
    assert erro and "só lê" in t and not (pot / "pcbsim-biblioteca").exists()


def test_escrever_recusa(pot):
    assert "TOML inválido" in _chamar("escrever_pcb_sim", caminho=str(pot / "x.pcb_sim"), conteudo="isto = = não")[1]
    assert "acabar em .pcb_sim" in _chamar("escrever_pcb_sim", caminho=str(pot / "x.txt"), conteudo="")[1]
    erro, t = _chamar("escrever_pcb_sim", caminho=str(pot / "x.pcb_sim"), conteudo='formato = "pcb_sim"\nversao = 1\n[placa]\nesquematico = "nao.kicad_sch"\n')
    assert erro and "não existe" in t and not (pot / "x.pcb_sim").exists()


def test_formato():
    erro, t = _chamar("formato")
    assert not erro and "[[externo]]" in t and "[[peca]]" in t


def test_instalar_no_claude_desktop(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"mcpServers": {"outro": {"command": "x"}}, "tema": "escuro"}))
    servidor_mcp.instalar(cfg)
    doc = json.loads(cfg.read_text())
    assert doc["tema"] == "escuro" and "outro" in doc["mcpServers"]
    assert doc["mcpServers"]["pcbsim"]["args"] == ["-m", "pcbsim", "mcp"]
    assert (tmp_path / "claude_desktop_config.json.antes-do-pcbsim").exists()


def test_pedidos_estranhos_nao_derrubam_o_servidor():
    """Um JSON válido que não é um pedido (número, lista, null, params em lista) responde com
    erro e o servidor continua a responder a seguir."""
    import io

    linhas = ["42", '"x"', "null", "[1, 2]",
              '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[1]}',
              '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"inspecionar_placa","arguments":[1]}}',
              '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"inspecionar_placa","arguments":{"caminho":"x"}}}',
              '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"netlist_spice","arguments":{}}}',
              '{"jsonrpc":"2.0","id":99,"method":"ping"}']
    saida = io.StringIO()
    assert servidor_mcp.servir(io.StringIO("\n".join(linhas) + "\n"), saida) == 0
    resp = [json.loads(x) for x in saida.getvalue().splitlines()]
    assert resp[-1] == {"jsonrpc": "2.0", "id": 99, "result": {}}
    por_id = {r["id"]: r for r in resp if isinstance(r, dict) and r.get("id") is not None}
    assert por_id[1]["error"]["code"] == -32602
    textos = {i: por_id[i]["result"]["content"][0]["text"] for i in (2, 3, 4)}
    assert "objeto JSON" in textos[2]
    assert "argumento desconhecido: caminho" in textos[3] and "projeto" in textos[3]
    assert textos[4] == "Erro: falta o argumento projeto"
    assert all(por_id[i]["result"]["isError"] for i in (2, 3, 4))


def test_instalar_duas_vezes_guarda_a_configuracao_original(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    original = json.dumps({"mcpServers": {"outro": {"command": "x"}}})
    cfg.write_text(original)
    servidor_mcp.instalar(cfg)
    servidor_mcp.instalar(cfg)
    assert (tmp_path / "claude_desktop_config.json.antes-do-pcbsim").read_text() == original


def test_instalar_com_configuracao_estragada(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text('{"mcpServers": {')
    with pytest.raises(servidor_mcp.ErroFerramenta, match="não é JSON válido"):
        servidor_mcp.instalar(cfg)
    assert cfg.read_text() == '{"mcpServers": {' and not (tmp_path / "claude_desktop_config.json.antes-do-pcbsim").exists()


LED_VERMELHO = '''
[[peca]]
id = "led-vermelho-teste"
tipo = "led"
descricao = "LED vermelho 0603 (teste)"
prioridade = 900
datasheet = "https://exemplo.invalido/led.pdf"
reconhecer = { valor = ["^LED_Red$"] }
pinos = { anodo = ["A", "2"], catodo = ["K", "1"] }
eletrico = { vf_v = 2.0, if_max_a = 0.02 }  # p. 2
'''


def test_guardar_ficha_de_peca(pot):
    from pcbsim import biblioteca

    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO, projeto=str(pot))
    f = biblioteca.dir_utilizador() / "led-vermelho-teste.toml"
    assert not erro and f.exists() and "Neste projeto usam-na: D1." in t, t
    assert "Ficha escrita pela IA" in f.read_text(encoding="utf-8")
    # Fica na biblioteca: a próxima placa já a reconhece, sem nada no .pcb_sim.
    d1 = kicad.load(pot / "potenciometro.kicad_sch").components["D1"]
    assert biblioteca.Biblioteca.carregar().identificar(d1).peca.id == "led-vermelho-teste"
    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO)
    assert erro and "substituir = true" in t
    assert not _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO.replace("(teste)", "(v2)"), substituir=True)[0]
    assert "(v2)" in f.read_text(encoding="utf-8")


def test_guardar_ficha_recusa(pot):
    casos = {
        "isto = = não": "TOML inválido",
        LED_VERMELHO + LED_VERMELHO.replace("led-vermelho-teste", "outro"): "uma só [[peca]]",
        LED_VERMELHO + '\n[[externo]]\nid = "x"\n': "tem também: externo",
        LED_VERMELHO.replace('tipo = "led"', 'tipo = "lampada"'): "tipo 'lampada' desconhecido",
        LED_VERMELHO.replace('reconhecer = { valor = ["^LED_Red$"] }', ""): "falta reconhecer",
        LED_VERMELHO.replace('"^LED_Red$"', '"(LED"'): "expressão regular inválida",
        LED_VERMELHO.replace('id = "led-vermelho-teste"', 'id = "../fora"'): "inválido",
    }
    for conteudo, msg in casos.items():
        erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=conteudo)
        assert erro and msg in t, (msg, t)
    # Na biblioteca do projeto: precisa do .pcb_sim e nunca na pasta do KiCad.
    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO, biblioteca="projeto")
    assert erro and "indica o projeto" in t
    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO, biblioteca="projeto", projeto=str(pot))
    assert erro and "ainda não o tem" in t
    shutil.copy(EX / "potenciometro" / "potenciometro.pcb_sim", pot)  # um .pcb_sim antigo, ao lado do esquemático
    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO, biblioteca="projeto", projeto=str(pot))
    assert erro and "só lê" in t and not (pot / "pcbsim-biblioteca").exists()


def test_guardar_ficha_no_projeto_do_espaco_de_trabalho(pot):
    """A biblioteca do projeto fica ao lado do .pcb_sim (espaço de trabalho) e a simulação lê-a."""
    erro, t = _chamar("criar_pcb_sim", projeto=str(pot))
    sim = t.split("Criado ", 1)[1].split(" (", 1)[0]
    erro, t = _chamar("guardar_ficha", tipo="peca", conteudo=LED_VERMELHO, biblioteca="projeto", projeto=sim)
    assert not erro and "pcbsim-biblioteca" in t and "usam-na: D1" in t, t
    termico = '''
[[termico]]
id = "led-0603-teste"
descricao = "LED 0603 (teste)"
theta_ja_c_w = 500
t_max_c = 85
fonte = "datasheet de teste, p. 3"
prioridade = 900
reconhecer = { footprint = ["LED_0603"] }
'''
    erro, t = _chamar("guardar_ficha", tipo="termico", conteudo=termico, biblioteca="projeto", projeto=sim)
    assert not erro and "termicos" in t and "usam-na: D1" in t, t
    erro, t = _chamar("guardar_ficha", tipo="termico", conteudo=termico.replace("theta_ja_c_w = 500", ""))
    assert erro and "theta_ja_c_w e t_max_c são obrigatórios" in t
