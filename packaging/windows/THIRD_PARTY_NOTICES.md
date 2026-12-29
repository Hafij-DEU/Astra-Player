# Third-party software in Reefora Player for Windows

Reefora Player is free software under the GNU General Public License 3.0 (see LICENSE).
The Windows package also contains these programs and libraries, unchanged:

| Software | Licence | Source |
|---|---|---|
| GStreamer and its plugins | LGPL-2.1-or-later, some plugins GPL-2.0-or-later | https://gstreamer.freedesktop.org |
| FFmpeg | GPL-3.0-or-later | https://ffmpeg.org |
| GTK 4, libadwaita, GLib, Pango, librsvg | LGPL-2.1-or-later | https://gtk.org |
| Python and PyGObject | PSF-2.0, LGPL-2.1-or-later | https://www.python.org, https://pygobject.gnome.org |
| yt-dlp | Unlicense (its Windows program contains GPL-3.0-or-later parts) | https://github.com/yt-dlp/yt-dlp |
| Deno | MIT | https://github.com/denoland/deno |
| whisper.cpp | MIT | https://github.com/ggml-org/whisper.cpp |
| x264, x265 and other codec libraries | GPL-2.0-or-later and others | https://packages.msys2.org |

The GStreamer, FFmpeg, GTK and Python files are the builds of the MSYS2 project. The source code and
build recipe of each one is at https://packages.msys2.org and https://github.com/msys2/MINGW-packages.
