#!/bin/sh
# Starts the client on a screen that is not there.
set -eu
# The window itself is never looked at, so VirtualGL need not copy it.
export LD_LIBRARY_PATH=/opt/nvidia DISPLAY=:7 VGL_READBACK=none
# There is no sound card; the export takes the sound from the game itself.
export ALSOFT_DRIVERS=null
# a restart keeps what the last Xvfb left
rm -f /tmp/.X7-lock /tmp/.X11-unix/X7
Xvfb :7 -screen 0 640x360x24 -nolisten tcp &
while [ ! -e /tmp/.X11-unix/X7 ]; do sleep 0.2; done
root=/opt/minecraft
# On ARM Flashback's menu, which it does not have for that, is our build.
imgui=""
if [ -d /opt/imgui ]; then
  imgui=-Dimgui.library.path=/opt/imgui
fi
# A made-up player: the client only opens files and joins no server.
exec vglrun -d egl0 /opt/java/bin/java -Xmx"${MEMORY:-6G}" \
  ${imgui:+"$imgui"} \
  --sun-misc-unsafe-memory-access=allow --enable-native-access=ALL-UNNAMED \
  -XX:+UnlockDiagnosticVMOptions -XX:-UseBASE64Intrinsics \
  -DFabricMcEmu=net.minecraft.client.main.Main \
  -Dfabric.addMods="$root/mods" \
  -cp "$(cat "$root/classpath")" \
  net.fabricmc.loader.impl.launch.knot.KnotClient \
  --username Director --uuid 00000000000000000000000000000000 \
  --accessToken 0 --version 26.2 --versionType release \
  --gameDir /game --assetsDir "$root/assets" \
  --assetIndex "$(cat "$root/asset_index")" --width 640 --height 360
