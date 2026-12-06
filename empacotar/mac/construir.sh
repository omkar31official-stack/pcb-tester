#!/bin/sh
# Constrói o PCBSim.app e o PCBSim.dmg (macOS, Apple Silicon), para uso interno.
#
#   empacotar/mac/construir.sh [pasta de saída]        (por omissão, dist/)
#
# Dentro do .app: Python 3.14 (python-build-standalone, via uv), o pcbsim com o
# pywebview e o PlatformIO, o QEMU da Espressif com o patch do pcbsim (com as
# bibliotecas do Homebrew lá dentro), o arduino-cli e a libngspice (o ngspice como
# biblioteca, carregado no mesmo processo: sem programa externo).
# Fora do .app (descarregados na primeira compilação, como hoje): a toolchain do
# PlatformIO (~/.platformio), o core esp32 do arduino-cli (~/Library/Arduino15),
# os modelos 3D (~/.pcbsim/modelos3d) e o KiCad (opcional, para o kicad-cli).
#
# Precisa de: uv, o QEMU com o patch já compilado (`pcbsim instalar-qemu --compilar`,
# ou PCBSIM_QEMU=<qemu-system-xtensa>), arduino-cli, libngspice (brew install libngspice,
# ou PCBSIM_NGSPICE_DIR=<prefixo>) e as Xcode Command Line Tools.
# Assinatura só ad hoc (sem conta de programador da Apple).
set -eu

AQUI="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$AQUI/../.." && pwd)"
SAIDA="$(mkdir -p "${1:-$REPO/dist}" && cd "${1:-$REPO/dist}" && pwd)"
PY_VERSAO="${PY_VERSAO:-3.14}"
QEMU="${PCBSIM_QEMU:-$HOME/.pcbsim/qemu-pcbsim/bin/qemu-system-xtensa}"
QEMU_DIR="$(cd "$(dirname "$QEMU")/.." && pwd)"
ARDUINO_CLI="${PCBSIM_ARDUINO_CLI:-$(command -v arduino-cli || true)}"
NGSPICE_DIR="${PCBSIM_NGSPICE_DIR:-$(brew --prefix libngspice 2>/dev/null || true)}"
VERSAO="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml")"
OBRA="$SAIDA/.obra"
APP="$SAIDA/PCBSim.app"

[ -x "$QEMU" ] || { echo "Falta o QEMU com o patch: corre 'pcbsim instalar-qemu --compilar'"; exit 1; }
[ -n "$ARDUINO_CLI" ] || { echo "Falta o arduino-cli: brew install arduino-cli"; exit 1; }
command -v uv >/dev/null || { echo "Falta o uv: brew install uv"; exit 1; }
[ -f "$NGSPICE_DIR/lib/libngspice.0.dylib" ] || { echo "Falta a libngspice: brew install libngspice (ou PCBSIM_NGSPICE_DIR=<prefixo>)"; exit 1; }

echo "== Python $PY_VERSAO"
mkdir -p "$OBRA"
UV_PYTHON_INSTALL_DIR="$OBRA/uv" uv python install --no-bin "$PY_VERSAO" >/dev/null
# --system: sem ele, com um venv ativo (ex.: ~/.venvs/pcb-tester) o uv devolve o Python
# do venv, mesmo com --managed-python, e a app ficava com uma cópia do venv sem libpython.
PY_ORIG="$(UV_PYTHON_INSTALL_DIR="$OBRA/uv" uv python find --system --managed-python "$PY_VERSAO")"
PY_ORIG="$(cd "$(dirname "$PY_ORIG")/.." && pwd -P)"
[ ! -f "$PY_ORIG/pyvenv.cfg" ] || { echo "O Python encontrado ($PY_ORIG) é um venv e não o Python do uv: corre 'deactivate' e tenta outra vez."; exit 1; }
ls "$PY_ORIG"/lib/libpython3*.dylib >/dev/null 2>&1 || { echo "Falta o libpython3*.dylib em $PY_ORIG/lib: não é o Python do uv (python-build-standalone)."; exit 1; }

rm -rf "$APP"
C="$APP/Contents"
R="$C/Resources"
mkdir -p "$C/MacOS" "$R/ferramentas/bin"
ditto "$PY_ORIG" "$R/python"
PY="$R/python/bin/python3"
rm -f "$R"/python/lib/python3*/EXTERNALLY-MANAGED
# o tkinter não se usa
rm -rf "$R"/python/lib/tcl* "$R"/python/lib/tk* "$R"/python/lib/itcl* "$R"/python/lib/thread* "$R"/python/lib/libtcl* \
       "$R"/python/lib/python3*/tkinter "$R"/python/lib/python3*/idlelib "$R"/python/lib/python3*/test \
       "$R"/python/lib/python3*/lib-dynload/_tkinter*

echo "== pcbsim e dependências"
"$PY" -m pip install -q --no-warn-script-location --upgrade pip
"$PY" -m pip install -q --no-warn-script-location "$REPO[firmware]"
"$PY" -m compileall -q -j 0 "$R/python/lib" >/dev/null || true
# Ponte em C da co-simulação com o ngspice (src/pcbsim/ponte/): já compilada dentro da app,
# para não precisar de compilador no Mac de quem a usa.
PONTE_DIR="$(echo "$R"/python/lib/python3*/site-packages/pcbsim/ponte)"
clang -O2 -shared -fPIC -pthread -mmacosx-version-min=12.0 "$PONTE_DIR/ponte_spice.c" -o "$PONTE_DIR/_ponte_spice.dylib"
codesign --force -s - "$PONTE_DIR/_ponte_spice.dylib"

echo "== executável"
LIBPY="$(ls "$R"/python/lib/libpython3*.dylib | head -1)"
install_name_tool -id "@rpath/$(basename "$LIBPY")" "$LIBPY"
codesign --force -s - "$LIBPY"
clang -O2 -o "$C/MacOS/PCBSim" "$AQUI/lancador.c" \
  -I"$(echo "$R"/python/include/python3*)" -L"$R/python/lib" -l"$(basename "$LIBPY" .dylib | sed 's/^lib//')" \
  -Wl,-rpath,@executable_path/../Resources/python/lib -mmacosx-version-min=12.0

echo "== QEMU com o patch"
mkdir -p "$R/ferramentas/qemu/bin" "$R/ferramentas/qemu/share"
cp "$QEMU" "$R/ferramentas/qemu/bin/"
ditto "$QEMU_DIR/share/qemu" "$R/ferramentas/qemu/share/qemu"
# Marca do patch: a app avisa se o QEMU embutido não corresponde ao patch do código.
PATCH_ATUAL="$(shasum -a 256 "$REPO/src/pcbsim/qemu_patches/entradas-gpio.patch" | cut -d' ' -f1)"
if [ "$(cat "$QEMU_DIR/share/pcbsim-patch.sha256" 2>/dev/null)" != "$PATCH_ATUAL" ]; then
  echo "Aviso: o QEMU em $QEMU_DIR não foi compilado com o patch atual; corre 'pcbsim instalar-qemu --compilar' antes de empacotar."
fi
[ -f "$QEMU_DIR/share/pcbsim-patch.sha256" ] && cp "$QEMU_DIR/share/pcbsim-patch.sha256" "$R/ferramentas/qemu/share/"
"$PY" "$AQUI/relocar_dylibs.py" "$R/ferramentas/qemu/bin/qemu-system-xtensa" "$R/ferramentas/qemu/lib"

echo "== ngspice (libngspice)"
NG="$R/ferramentas/ngspice"
mkdir -p "$NG/lib" "$NG/share/ngspice/scripts"
cp -L "$NGSPICE_DIR/lib/libngspice.0.dylib" "$NG/lib/"
chmod 755 "$NG/lib/libngspice.0.dylib"
# Modelos de código do XSPICE (*.cm): o pcbsim carrega-os com `codemodel` (spice.py),
# porque o spinit do Homebrew tem os caminhos absolutos de lá.
if [ -d "$NGSPICE_DIR/lib/ngspice" ]; then
  ditto "$NGSPICE_DIR/lib/ngspice" "$NG/lib/ngspice"
  for CM in "$NG"/lib/ngspice/*.cm; do [ -f "$CM" ] && "$PY" "$AQUI/relocar_dylibs.py" "$CM" "$NG/lib/ngspice" >/dev/null; done
fi
printf '* spinit do PCBSim: os modelos XSPICE carregam-se no arranque (src/pcbsim/spice.py)\nset ngbehavior=kicad\n' > "$NG/share/ngspice/scripts/spinit"
"$PY" "$AQUI/relocar_dylibs.py" "$NG/lib/libngspice.0.dylib" "$NG/lib"
PCBSIM_NGSPICE="$NG/lib/libngspice.0.dylib" PCBSIM_NGSPICE_CM="$NG/lib/ngspice" SPICE_SCRIPTS="$NG/share/ngspice/scripts" \
  "$PY" -c "from pcbsim import spice; s = spice.Ngspice.carregar(); r = s.correr('t\nV1 a 0 1\nR1 a 0 1k', 'op'); print('ngspice', s.versao, 'ok:', r['v(a)'])"

echo "== arduino-cli e pio"
cp "$(cd "$(dirname "$ARDUINO_CLI")" && pwd -P)/$(basename "$ARDUINO_CLI")" "$R/ferramentas/bin/arduino-cli" 2>/dev/null || cp -L "$ARDUINO_CLI" "$R/ferramentas/bin/arduino-cli"
cat > "$R/ferramentas/bin/pio" <<'PIO'
#!/bin/sh
# PlatformIO com o Python do PCBSim.app
exec "$(cd "$(dirname "$0")/../.." && pwd)/python/bin/python3" -m platformio "$@"
PIO
chmod 755 "$R/ferramentas/bin/pio"
ln -s pio "$R/ferramentas/bin/platformio"

echo "== ícone e Info.plist"
"$PY" "$AQUI/icone.py" "$R/PCBSim.icns"
sed "s/@VERSAO@/$VERSAO/g" "$AQUI/Info.plist" > "$C/Info.plist"
printf 'APPL????' > "$C/PkgInfo"

echo "== permissões"
# Ficheiros só de leitura (o arduino-cli e os modelos do ngspice vêm assim do Homebrew)
# não deixam o `xattr -dr com.apple.quarantine` tirar-lhes a quarentena sem sudo.
chmod -R u+w "$APP"

echo "== assinatura ad hoc"
codesign --force --deep -s - "$APP"
codesign --verify --deep "$APP"
# o Finder fica a saber que o .app abre os .pcb_sim
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" || true

echo "== dmg"
DMG="$SAIDA/PCBSim-$VERSAO.dmg"
rm -rf "$OBRA/dmg" "$DMG"
mkdir -p "$OBRA/dmg"
ditto "$APP" "$OBRA/dmg/PCBSim.app"
ln -s /Applications "$OBRA/dmg/Aplicações"
# sem notarização, a app em quarentena não arranca: os passos ficam ao lado dela no .dmg
sed "s/@VERSAO@/$VERSAO/g" "$AQUI/LEIA-ME.txt" > "$OBRA/dmg/LEIA-ME antes de abrir.txt"
# o hdiutil às vezes falha com "Resource busy" (comum nos Macs do GitHub Actions): tenta outra vez
for TENTATIVA in 1 2 3; do
  hdiutil create -quiet -volname "PCBSim $VERSAO" -srcfolder "$OBRA/dmg" -fs APFS -format ULFO "$DMG" && break
  [ "$TENTATIVA" -lt 3 ] || exit 1
  echo "hdiutil falhou; nova tentativa daqui a 10 s"
  rm -f "$DMG"; sleep 10
done
rm -rf "$OBRA/dmg"

du -sh "$APP" "$DMG"
echo "Pronto: $APP e $DMG"
