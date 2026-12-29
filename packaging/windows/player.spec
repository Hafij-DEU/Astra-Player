# PyInstaller spec, run from an MSYS2 UCRT64 shell in the project folder:
#   pyinstaller --noconfirm packaging/windows/player.spec
# Produces dist/ReeforaPlayer/ with ReeforaPlayer.exe. See .github/workflows/windows.yml.
import shutil
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent.parent  # noqa: F821

# Plugins the player never uses and that would add very large libraries.
SKIP = ["opencv", "qml6", "gtk", "python", "hip", "webview2", "validate*", "codec2json", "openni2", "ladspa",
        "lv2", "frei0r", "onnx", "tflite", "burn", "whisper", "elevenlabs", "speechmatics", "aws*", "ndi",
        "spotify", "deepgram", "demucs", "rswebrtc", "webrtchttp", "quinn", "reqwest"]

# yt-dlp, Deno and whisper.cpp are copied to _internal/tools after this. PyInstaller would mix
# whisper.cpp's libraries with FFmpeg's, which have the same names.
datas = [(str(ROOT / "astra_player" / name), f"astra_player/{name}") for name in ("icons", "locales")]
datas += [(str(ROOT / "astra_player" / name), "astra_player") for name in ("changelog.json", "style.css")]
datas += [(str(ROOT / "LICENSE"), "."), (str(ROOT / "packaging" / "windows" / "THIRD_PARTY_NOTICES.md"), ".")]

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "windows" / "reefora_player.py")],
    pathex=[str(ROOT), str(ROOT / "packaging" / "windows")],
    # gdbus.exe lets a second start hand its files to the open window.
    binaries=[(shutil.which(name), ".") for name in ("ffmpeg", "gdbus")],
    datas=datas,
    hiddenimports=["selftest", "winreg", *(f"gi.repository.{n}" for n in (
        "Adw", "Gtk", "Gdk", "Graphene", "GdkPixbuf", "Pango", "Gst", "GstBase", "GstPbutils", "GstVideo",
        "GstAudio", "GstTag", "GstGL"))],
    hooksconfig={"gi": {"module-versions": {"Gtk": "4.0", "Gdk": "4.0", "Adw": "1"},
                        "icons": ["Adwaita", "hicolor"], "themes": ["Adwaita"], "languages": ["en_US"]},
                 "gstreamer": {"exclude_plugins": SKIP}},
    excludes=["tkinter", "pydoc", "numpy"],
)
exe = EXE(PYZ(a.pure), a.scripts, [("X utf8", None, "OPTION")], exclude_binaries=True,  # noqa: F821
          name="ReeforaPlayer", icon=str(ROOT / "data" / "reefora-player.ico"), console=False)
COLLECT(exe, a.binaries, a.datas, name="ReeforaPlayer")  # noqa: F821
