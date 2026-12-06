"""Modelos 3D: os do KiCad, os associados à mão (modelos3d.toml) e como a janela os pede."""

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from pcbsim import kicad_pcb, modelos3d

EX = Path(__file__).resolve().parent.parent / "examples"
RELES = EX / "reles-4-canais"


@pytest.fixture(autouse=True)
def sem_sistema(tmp_path, monkeypatch):
    """Sem instalação do KiCad nem rede: só o projeto e uma cache temporária."""
    monkeypatch.setattr(modelos3d, "SISTEMA", [])
    monkeypatch.setattr(modelos3d, "CACHE", tmp_path / "cache")
    for v in ("KICAD9_3DMODEL_DIR", "KICAD8_3DMODEL_DIR", "KICAD7_3DMODEL_DIR", "KICAD6_3DMODEL_DIR", "KISYS3DMOD"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(modelos3d, "_descarregar", lambda rel: None)


def test_modelo_do_projeto():
    local, oficial = modelos3d.resolve("${KIPRJMOD}/lib/3dmodel/SRD-05VDC-SL-C.step", RELES)
    assert local == RELES / "lib/3dmodel/SRD-05VDC-SL-C.step" and oficial is None
    data, fmt = modelos3d.obter("${KIPRJMOD}/lib/3dmodel/SW_SPST_TL3342.wrl", RELES)
    assert fmt == "wrl" and data


def test_extensao_alternativa_e_cache(tmp_path):
    rel = "Resistor_SMD.3dshapes/R_0805_2012Metric"
    destino = modelos3d.CACHE / (rel + ".step")
    destino.parent.mkdir(parents=True)
    destino.write_bytes(b"ISO-10303-21;\n")
    local, oficial = modelos3d.resolve("${KICAD6_3DMODEL_DIR}/" + rel + ".wrl", tmp_path)
    assert local == destino and oficial == rel + ".wrl"
    assert modelos3d.obter("${KICAD6_3DMODEL_DIR}/" + rel + ".wrl", tmp_path)[1] == "step"


def test_variavel_de_ambiente_ganha(tmp_path, monkeypatch):
    d = tmp_path / "kicad3d" / "LED_SMD.3dshapes"
    d.mkdir(parents=True)
    (d / "LED_0805_2012Metric.wrl").write_text("#VRML V2.0 utf8\n")
    monkeypatch.setenv("KICAD8_3DMODEL_DIR", str(tmp_path / "kicad3d"))
    local, _ = modelos3d.resolve("${KICAD8_3DMODEL_DIR}/LED_SMD.3dshapes/LED_0805_2012Metric.wrl", tmp_path)
    assert local == d / "LED_0805_2012Metric.wrl"


def test_so_ficheiros_de_modelo(tmp_path):
    (tmp_path / "segredo.txt").write_text("x")
    assert modelos3d.resolve("${KIPRJMOD}/segredo.txt", tmp_path) == (None, None)
    assert modelos3d.obter("/etc/passwd", tmp_path) is None


def test_sem_modelo_nem_rede(tmp_path):
    assert modelos3d.obter("${KICAD6_3DMODEL_DIR}/Nada.3dshapes/X.wrl", tmp_path) is None


def test_placa_lista_os_modelos():
    placa = kicad_pcb.parse_pcb(RELES / "reles-4-canais.kicad_pcb")
    unicos = placa["modelos3d"]
    assert len(unicos) == len(set(unicos)) == 16
    k1 = next(c for c in placa["componentes"] if c["ref"] == "K1")
    assert unicos[k1["modelos"][0]["id"]].endswith("SRD-05VDC-SL-C.step")


def test_servidor_so_serve_modelos_da_placa():
    from pcbsim.board import Ambiente
    from pcbsim.server import serve
    from pcbsim.sim import Simulacao

    placa = kicad_pcb.parse_pcb(RELES / "reles-4-canais.kicad_pcb")
    sim = Simulacao(Ambiente(None, [], []), Path("/nao/existe.bin"), qemu="/bin/true", placa=placa, nome="t")
    httpd = serve(sim, port=0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        i = next(n for n, f in enumerate(placa["modelos3d"]) if f.endswith("SRD-05VDC-SL-C.step"))
        with urllib.request.urlopen(f"{base}/modelo/{i}") as r:
            assert r.headers["X-Formato"] == "step" and r.read().startswith(b"ISO-10303")
        for mau in ("999", "abc", "..%2F..%2Fetc%2Fpasswd"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(f"{base}/modelo/{mau}")
            assert e.value.code == 404
    finally:
        httpd.shutdown()


# ---------------------------------------------------------------------------
# Associações à mão (modelos3d.toml) e importação de modelos

STEP = b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('teste'),'2;1');\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _biblioteca(pasta: Path, texto: str, *ficheiros: str) -> Path:
    pasta.mkdir(parents=True, exist_ok=True)
    for f in ficheiros:
        (pasta / f).parent.mkdir(parents=True, exist_ok=True)
        (pasta / f).write_bytes(STEP)
    (pasta / modelos3d.TOML).write_text(texto, encoding="utf-8")
    return pasta


def test_associacoes_e_prioridades(tmp_path):
    _biblioteca(modelos3d.dir_utilizador(), """
[[modelo]]
footprint = "Lib:FP"
ficheiro = "a.step"

[[modelo]]
mpn = "AMS1117-3.3"
ficheiro = "sub/b.step"
rotacao_graus = [0, 0, 90]
escala = 0.5
""", "a.step", "sub/b.step")
    ass = modelos3d.associacoes(None)
    assert not ass.erros
    assert ass.para("U3", "Lib:FP").caminho.name == "a.step"
    assert ass.para("U3", "Outra:FP") is None  # com a biblioteca no nome, só essa
    b = ass.para("U2", "Lib:FP", "ams1117-3.3#PBF")  # o MPN ganha ao footprint; sufixo de embalagem ignorado
    assert b.caminho.name == "b.step" and b.rotacao == [0, 0, 90] and b.escala == [0.5, 0.5, 0.5]

    projeto = tmp_path / "proj"
    _biblioteca(modelos3d.dir_projeto(projeto), """
[[modelo]]
footprint = "FP"
ficheiro = "c.step"

[[modelo]]
ref = "U1"
ficheiro = "d.step"
offset_mm = [1, 2, 3]
""", "c.step", "d.step")
    ass = modelos3d.associacoes(projeto)
    assert ass.para("U1", "Lib:FP", "AMS1117-3.3").caminho.name == "d.step"  # a referência ganha a tudo
    c = ass.para("U2", "Lib:FP", "AMS1117-3.3")  # a do projeto ganha à do utilizador
    assert c.caminho.name == "c.step" and c.origem == "projeto"
    assert ass.para("U9", "Outra:FP").caminho.name == "c.step"  # sem biblioteca no nome vale para todas


def test_associacoes_com_erros():
    _biblioteca(modelos3d.dir_utilizador(), """
[[modelo]]
footprint = "A"
mpn = "B"
ficheiro = "a.step"

[[modelo]]
footprint = "C"

[[modelo]]
footprint = "D"
ficheiro = "../fora.step"

[[modelo]]
footprint = "E"
ficheiro = "a.txt"

[[modelo]]
footprint = "E2"
ficheiro = "./"

[[modelo]]
ref = "U1"
ficheiro = "a.step"

[[modelo]]
footprint = "F"
ficheiro = "a.step"
offset_mm = [1, 2]

[[modelo]]
footprint = "G"
ficheiro = "nao-existe.step"

[[modelo]]
footprint = "H"
ficheiro = "a.step"
cor = "azul"

[[modelo]]
footprint = "OK"
ficheiro = "a.step"

[[modelo]]
footprint = "OK"
ficheiro = "b.step"
""", "a.step", "b.step")
    ass = modelos3d.associacoes(None)
    texto = "\n".join(ass.erros)
    for parte in ("um (e só um)", "falta o ficheiro", "na pasta do modelos3d.toml", "só modelos STEP", "só valem na biblioteca do projeto",
                  "offset_mm tem de ser", "nao-existe.step não existe", "não conheço cor", "duas entradas"):
        assert parte in texto, parte
    assert len(ass.erros) == 10
    assert ass.para("X", "Lib:OK").caminho.name == "b.step"  # fica a última


def test_aplicar_na_placa():
    placa = kicad_pcb.parse_pcb(RELES / "reles-4-canais.kicad_pcb")
    k1 = next(c for c in placa["componentes"] if c["ref"] == "K1")
    mesmos = sorted(c["ref"] for c in placa["componentes"] if c["lib"] == k1["lib"])
    _biblioteca(modelos3d.dir_utilizador(), f'[[modelo]]\nfootprint = "{k1["lib"]}"\nficheiro = "rele.step"\nrotacao_graus = [0, 0, 90]\n', "rele.step")
    antes = len(placa["modelos3d"])
    assert sorted(modelos3d.aplicar(placa, RELES)) == mesmos == ["K1", "K2", "K3", "K4"]
    assert len(placa["modelos3d"]) == antes + 1
    f = str(modelos3d.dir_utilizador() / "rele.step")
    assert k1["modelos"] == [{"ficheiro": f, "offset": [0.0, 0.0, 0.0], "escala": [1.0, 1.0, 1.0], "rotacao": [0.0, 0.0, 90.0],
                              "associacao": "utilizador", "id": antes}]
    assert modelos3d.aplicar(placa, RELES) == []  # já estava
    assert modelos3d.obter(f, RELES)[1] == "step"


def test_importar_para_a_biblioteca(tmp_path):
    origem = tmp_path / "Relé Finder 36.11.step"
    origem.write_bytes(b"\xef\xbb\xbf  " + STEP)
    a = modelos3d.importar(origem, footprint="Relay_THT:Relay_SPDT_Finder_36.11", rotacao=[0, 0, 90])
    bib = modelos3d.dir_utilizador()
    assert a.origem == "utilizador" and a.caminho.parent == bib and a.caminho.read_bytes() == origem.read_bytes()
    assert a.caminho.name.startswith("Rel_Finder_36.11-") and a.caminho.suffix == ".step"
    texto = (bib / modelos3d.TOML).read_text(encoding="utf-8")
    assert texto.startswith("# Modelos 3D") and "\nrotacao_graus = [0.0, 0.0, 90.0]" in texto and "\noffset_mm" not in texto
    assert 'origem = "Relé Finder 36.11.step"' in texto

    # Já associado: só com substituir; o resto do ficheiro (comentários incluídos) fica.
    with pytest.raises(modelos3d.JaAssociado):
        modelos3d.importar(origem, footprint="Relay_THT:Relay_SPDT_Finder_36.11")
    (bib / modelos3d.TOML).write_text(texto + '\n# o regulador da placa de testes\n[[modelo]]\nmpn = "AMS1117-3.3"\nficheiro = "' + a.caminho.name + '"\n', encoding="utf-8")
    outro = tmp_path / "outro.wrl"
    outro.write_bytes(b"#VRML V2.0 utf8\n")
    b = modelos3d.importar(outro, footprint="Relay_THT:Relay_SPDT_Finder_36.11", substituir=True)
    assert b.caminho.suffix == ".wrl"
    novo = (bib / modelos3d.TOML).read_text(encoding="utf-8")
    assert novo.count("[[modelo]]") == 2 and "# o regulador da placa de testes" in novo and novo.startswith("# Modelos 3D")
    ass = modelos3d.associacoes(None)
    assert not ass.erros
    assert ass.para("K1", "Relay_THT:Relay_SPDT_Finder_36.11").caminho == b.caminho
    assert ass.para("U1", "x:y", "AMS1117-3.3").caminho == a.caminho

    # O MPN fica escrito como veio e compara-se normalizado.
    c = modelos3d.importar(origem, mpn="lm358dr2g ", escala=[1, 1, 2])
    assert c.valor == "LM358DR2G" and 'mpn = "lm358dr2g"' in (bib / modelos3d.TOML).read_text(encoding="utf-8")
    with pytest.raises(modelos3d.JaAssociado):
        modelos3d.importar(origem, mpn="LM358DR2G")


def test_importar_recusa(tmp_path):
    def f(nome, dados):
        p = tmp_path / nome
        p.write_bytes(dados)
        return p

    casos = [
        (f("a.zip", b"PK\x03\x04resto"), "é um .zip"),
        (f("a.step", b"<!DOCTYPE html><html><body>Entrar</body></html>"), "página HTML"),
        (f("b.step", b"solid cubo\nendsolid\n"), "não é um modelo STEP"),
        (tmp_path / "nao-existe.step", "nem um ficheiro que exista"),
    ]
    for origem, msg in casos:
        with pytest.raises(modelos3d.ErroModelo, match=msg):
            modelos3d.importar(origem, footprint="X")
    bom = f("bom.step", STEP)
    for kw, msg in (({}, "um \\(e só um\\)"), ({"footprint": "X", "mpn": "Y"}, "um \\(e só um\\)"), ({"ref": "U1"}, "só vale num projeto"),
                    ({"footprint": "X", "offset": [1, 2]}, "offset_mm")):
        with pytest.raises(modelos3d.ErroModelo, match=msg):
            modelos3d.importar(bom, **kw)
    assert not modelos3d.dir_utilizador().exists() or not any(modelos3d.dir_utilizador().glob("*.step"))


def test_importar_de_um_endereco():
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            corpo = STEP if self.path.endswith(".step") else b"<html>sessao</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        a = modelos3d.importar(f"{base}/modelos/USB%20C.step", ref="J1", pasta_projeto=modelos3d.dir_utilizador().parent / "proj")
        assert a.origem == "projeto" and a.fonte.endswith("/modelos/USB%20C.step") and a.caminho.name.startswith("USB_C-")
        with pytest.raises(modelos3d.ErroModelo, match="página HTML"):
            modelos3d.importar(f"{base}/descarregar?id=1", footprint="X")
    finally:
        srv.shutdown()


def test_estado_dos_modelos():
    placa = kicad_pcb.parse_pcb(RELES / "reles-4-canais.kicad_pcb")
    comp = {c["ref"]: c for c in placa["componentes"]}
    comp["R1"]["modelos"] = []
    comp["R2"]["modelos"][0]["ficheiro"] = "/nao/existe/R.step"
    comp["C1"]["dnp"] = True
    _biblioteca(modelos3d.dir_utilizador(), f'[[modelo]]\nfootprint = "{comp["U1"]["lib"]}"\nficheiro = "u1.step"\n', "u1.step")
    modelos3d.aplicar(placa, RELES)
    est = {i["ref"]: i for i in modelos3d.estado(placa, RELES)}
    assert est["K1"]["estado"] == "kicad" and est["K1"]["ficheiro"].endswith("SRD-05VDC-SL-C.step")
    assert est["R1"]["estado"] == "sem_modelo" and est["R2"]["estado"] == "em_falta"
    assert est["R3"]["estado"] == "por_descarregar"  # sem cache nem rede (fixture)
    assert est["U1"]["estado"] == "associado" and est["U1"]["origem"] == "utilizador"
    assert "C1" not in est and not any(c["tipo"] == "nenhum" and c["ref"] in est for c in placa["componentes"])
    est = {i["ref"]: i for i in modelos3d.estado(placa, RELES, descarregar=True)}
    assert est["R3"]["estado"] == "em_falta"  # a descarga falhou (fixture)


def test_servidor_serve_os_modelos_associados_depois():
    from pcbsim.board import Ambiente
    from pcbsim.server import serve
    from pcbsim.sim import Simulacao
    import json

    placa = kicad_pcb.parse_pcb(RELES / "reles-4-canais.kicad_pcb")
    sim = Simulacao(Ambiente(None, [], []), Path("/nao/existe.bin"), qemu="/bin/true", placa=placa, nome="t")
    httpd = serve(sim, port=0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        n = len(placa["modelos3d"])
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base}/modelo/{n}")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base}/modelo/-1")
        _biblioteca(modelos3d.dir_utilizador(), '[[modelo]]\nref = "x"\nficheiro = "x.step"\n')  # erro: ignorado
        lib = next(c["lib"] for c in placa["componentes"] if c["ref"] == "U1")
        _biblioteca(modelos3d.dir_utilizador(), f'[[modelo]]\nfootprint = "{lib}"\nficheiro = "u1.step"\n', "u1.step")
        assert "U1" in modelos3d.aplicar(placa, RELES)  # como a janela faz depois de importar
        with urllib.request.urlopen(f"{base}/modelo/{n}") as r:
            assert r.read() == STEP
        u1 = next(c for c in json.loads(urllib.request.urlopen(f"{base}/placa").read())["componentes"] if c["ref"] == "U1")
        assert u1["modelos"][0]["id"] == n and u1["modelos"][0]["associacao"] == "utilizador"
    finally:
        httpd.shutdown()


def test_cli_modelos3d(tmp_path, capsys):
    import shutil

    from pcbsim.cli import main

    d = tmp_path / "reles"
    shutil.copytree(RELES, d, ignore=shutil.ignore_patterns(".pcbsim"))
    assert main(["modelos3d", str(d), "--sem-kicad-cli"]) == 0
    out = capsys.readouterr().out
    assert "na biblioteca oficial do KiCad" in out and "do KiCad: " in out
    step = d / "lib" / "3dmodel" / "SRD-05VDC-SL-C.step"
    assert main(["modelos3d", str(d), "--sem-kicad-cli", "--importar", str(step), "--para", "J1", "--rotacao", "0 0 90"]) == 0
    out = capsys.readouterr().out
    assert "Importado: footprint = 'TerminalBlock_Phoenix:" in out and "Associados à mão: J1, J4, J2, J3" in out
    assert "rotacao_graus = [0.0, 0.0, 90.0]" in (modelos3d.dir_utilizador() / modelos3d.TOML).read_text(encoding="utf-8")
    assert main(["modelos3d", str(d), "--sem-kicad-cli", "--importar", str(step), "--para", "J1"]) == 1
    assert "--substituir" in capsys.readouterr().err
    assert main(["modelos3d", str(d), "--sem-kicad-cli", "--importar", str(step), "--ref", "U2", "--offset", "0 0 1,5"]) == 0
    toml = modelos3d.dir_projeto(d) / modelos3d.TOML
    assert 'ref = "U2"' in toml.read_text(encoding="utf-8") and "offset_mm = [0.0, 0.0, 1.5]" in toml.read_text(encoding="utf-8")
    (d / "reles-4-canais.pcb_sim").unlink()  # sem .pcb_sim não se escreve na pasta do projeto
    with pytest.raises(SystemExit, match="biblioteca do projeto"):
        main(["modelos3d", str(d), "--sem-kicad-cli", "--importar", str(step), "--ref", "U3"])


def test_mcp_modelos3d(tmp_path):
    import shutil

    from pcbsim import servidor_mcp

    d = tmp_path / "reles"
    shutil.copytree(RELES, d, ignore=shutil.ignore_patterns(".pcbsim"))

    def chamar(nome, **args):
        r = servidor_mcp.tratar({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": nome, "arguments": args}})
        return r["result"]["isError"], r["result"]["content"][0]["text"]

    erro, t = chamar("modelos3d_em_falta", projeto=str(d))
    assert not erro and "componente(s) montado(s)" in t
    step = d / "lib" / "3dmodel" / "SRD-05VDC-SL-C.step"
    erro, t = chamar("associar_modelo3d", ficheiro=str(step), projeto=str(d), para="J1", rotacao_graus=[0, 0, 90])
    assert not erro and sorted(t.split("Neste projeto usam-no: ", 1)[1].split(".", 1)[0].split(", ")) == ["J1", "J2", "J3", "J4"]
    erro, t = chamar("associar_modelo3d", ficheiro=str(step), projeto=str(d), para="J1")
    assert erro and "substituir = true" in t
    erro, t = chamar("associar_modelo3d", ficheiro=str(step), ref="U2")
    assert erro and "indica o projeto" in t
    # O .pcb_sim do exemplo está na pasta do KiCad: a biblioteca do projeto não se escreve lá.
    erro, t = chamar("associar_modelo3d", ficheiro=str(step), projeto=str(d), ref="U2", biblioteca="projeto")
    assert erro and "só lê" in t and not modelos3d.dir_projeto(d).exists()
    (d / "reles-4-canais.pcb_sim").unlink()
    erro, t = chamar("criar_pcb_sim", projeto=str(d))  # no espaço de trabalho
    assert not erro, t
    sim = t.split("Criado ", 1)[1].split(" (", 1)[0]
    erro, t = chamar("associar_modelo3d", ficheiro=str(step), projeto=sim, ref="U2", biblioteca="projeto")
    assert not erro and "Neste projeto usam-no: U2" in t
    erro, t = chamar("modelos3d_em_falta", projeto=sim)
    dados = json.loads(t.split("Dados (JSON):\n", 1)[1])
    assert {"J1", "J2", "J3", "J4", "U2"} <= {i["ref"] for i in dados["associados"]}
