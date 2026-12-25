#!/bin/sh
# Builds libimgui-moulberry90-java64.so into /out/opt/imgui.
set -eu
git clone -q --depth 1 --branch v1.90.0 \
  https://github.com/Moulberry/imgui-java.git /src
cd /src
git submodule update -q --init --depth 1 include/imgui include/imnodes \
  include/imgui-node-editor include/imguizmo include/implot \
  include/imgui_club include/imgui-knobs
python3 /imgui/relocate.py

# jnigen writes the C++ from the comments in the Java files
mkdir /tools /classes /jni
maven=https://repo1.maven.org/maven2
python3 - "$maven" <<'EOF'
import sys
import urllib.request
for path in ("com/badlogicgames/gdx/gdx-jnigen/2.5.2/gdx-jnigen-2.5.2.jar",
             "com/badlogicgames/gdx/gdx-jnigen-loader/2.5.2/"
             "gdx-jnigen-loader-2.5.2.jar",
             "com/github/javaparser/javaparser-core/3.14.14/"
             "javaparser-core-3.14.14.jar"):
    urllib.request.urlretrieve(f"{sys.argv[1]}/{path}",
                               "/tools/" + path.rsplit("/", 1)[1])
EOF
java=imgui-binding/src/generated/java
find "$java" -name '*.java' -exec javac -nowarn -d /classes {} +
java -cp "/tools/*" /imgui/Generate.java "$java" /classes /jni

for part in imgui imnodes imgui-node-editor imguizmo implot \
    imgui_club/imgui_memory_editor imgui-knobs; do
  find "include/$part" -maxdepth 1 -type f \
    \( -name '*.h' -o -name '*.cpp' -o -name '*.inl' \) -exec cp {} /jni/ \;
done
cp imgui-binding/src/main/native/* /jni/
mkdir -p /jni/misc/freetype /out/opt/imgui
cp include/imgui/misc/freetype/*.h include/imgui/misc/freetype/*.cpp \
  /jni/misc/freetype/
# as in its GenerateLibs.groovy, with FreeType
sed -i 's|^//#define IMGUI_ENABLE_FREETYPE|#define IMGUI_ENABLE_FREETYPE|' \
  /jni/imconfig.h
freetype='ImGuiFreeType::GetBuilderForFreeType()'
truetype='ImFontAtlasGetBuilderForStbTruetype()'
sed -i "s|$freetype|$truetype|" /jni/imgui_draw.cpp
grep -q '^#define IMGUI_ENABLE_FREETYPE' /jni/imconfig.h

cd /jni
find . -name '*.cpp' -print0 | xargs -0 -P "$(nproc)" -I{} g++ -c -O2 -fPIC \
  -fpermissive -w -std=c++14 -I. -I/usr/include/freetype2 \
  -I"$JAVA_HOME/include" -I"$JAVA_HOME/include/linux" {} -o {}.o
library=/out/opt/imgui/libimgui-moulberry90-java64.so
find . -name '*.o' -exec sh -c 'exec g++ -shared -o "$0" "$@" -lfreetype' \
  "$library" {} +
