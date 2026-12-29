"""Start Reefora Player on Windows (built into ReeforaPlayer.exe by player.spec).

    ReeforaPlayer.exe [FILE or LINK …]
    ReeforaPlayer.exe --prepare            let GStreamer list its plugins once (run by the installer)
    ReeforaPlayer.exe --selftest FOLDER    drive a real window, write results.txt and pictures there
"""

import os
import sys
from pathlib import Path

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(HERE))

from astra_player import system  # noqa: E402


def open_log():
    """A windowed program has no console: keep the messages of the last run in a file."""
    if sys.stderr is not None:
        return
    try:
        folder = Path(os.environ["XDG_DATA_HOME"]) / "astra-player"
        folder.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(folder / "log.txt", "w", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")


def prepare_gstreamer():
    """Use the bundled plugins only, not those of another GStreamer on this computer.

    PyInstaller asks for that with an empty variable, which Windows treats as not set.
    FFmpeg's filter library brings ggml, which aborts the program when it is unloaded and loaded
    again, as GStreamer's plugin scan does. Holding on to one copy prevents that.
    """
    import ctypes
    os.environ["GST_PLUGIN_SYSTEM_PATH_1_0"] = str(HERE / "gst_plugins")
    for library in HERE.glob("avfilter-*.dll"):
        try:
            ctypes.CDLL(str(library))
        except OSError as exc:
            print(f"reefora-player: {library.name}: {exc}", file=sys.stderr)


def main():
    system.prepare()
    # Not on the PATH: its libraries have the same names as FFmpeg's and would be mixed up with them.
    os.environ["ASTRA_WHISPER_DIR"] = str(HERE / "tools" / "whisper")
    for folder in (HERE / "tools", HERE):
        if folder.is_dir():
            os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]
    open_log()
    if getattr(sys, "frozen", False):
        prepare_gstreamer()
    if "--prepare" in sys.argv:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        Gst.init(None)
        return 0
    if "--selftest" in sys.argv:
        import selftest
        return selftest.run(Path(sys.argv[sys.argv.index("--selftest") + 1]))
    from astra_player.app import main as start
    return start()


if __name__ == "__main__":
    sys.exit(main())
