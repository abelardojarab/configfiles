# The Minecraft client that films the recordings, without a screen: Xvfb
# stands in for the monitor and VirtualGL draws on the GPU.
FROM eclipse-temurin:25-jdk-noble AS java

# Flashback's menu, Dear ImGui with Java bindings, exists for x86 only. Its
# source is imgui-java 1.90.0 in another package: build that for ARM.
FROM eclipse-temurin:25-jdk-noble AS native-arm64
RUN apt-get update && apt-get install -y --no-install-recommends \
      g++ git libfreetype-dev python3
COPY imgui /imgui
RUN sh /imgui/build.sh

# On x86 the driver on ubuntu07 was installed without its OpenGL and encoder
# libraries. This must be the version of the host's driver (nvidia-smi shows
# it).
FROM ubuntu:24.04 AS native-amd64
ARG NVIDIA_DRIVER=575.57.08
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl kmod xz-utils zstd \
    && site=https://us.download.nvidia.com/XFree86/Linux-x86_64 \
    && file="NVIDIA-Linux-x86_64-$NVIDIA_DRIVER.run" \
    && curl -fsSL -o /tmp/driver.run "$site/$NVIDIA_DRIVER/$file" \
    && sh /tmp/driver.run --extract-only --target /tmp/driver \
    && mkdir -p /out/opt/nvidia /out/usr/share/glvnd/egl_vendor.d \
    && cp /tmp/driver/lib*.so."$NVIDIA_DRIVER" /out/opt/nvidia/ \
    && cp /tmp/driver/10_nvidia.json /out/usr/share/glvnd/egl_vendor.d/ \
    && ldconfig -n /out/opt/nvidia

FROM native-$TARGETARCH AS native

FROM ubuntu:24.04
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl ffmpeg libegl1 libfreetype6 libgl1 libglu1-mesa \
      libglvnd0 libglx0 libopengl0 libxcursor1 libxi6 libxinerama1 \
      libxkbcommon0 libxrandr2 libxtst6 libxv1 libxxf86vm1 python3 \
      unzip xauth xvfb \
    && rm -rf /var/lib/apt/lists/*
COPY --from=java /opt/java/openjdk /opt/java

COPY --from=native /out /

ARG VIRTUALGL=3.1.3
RUN site=https://github.com/VirtualGL/virtualgl/releases/download \
    && file="virtualgl_${VIRTUALGL}_$TARGETARCH.deb" \
    && curl -fsSL -o /tmp/virtualgl.deb "$site/$VIRTUALGL/$file" \
    && apt-get update && apt-get install -y /tmp/virtualgl.deb \
    && rm -rf /tmp/virtualgl.deb /var/lib/apt/lists/*

COPY install.py /opt/minecraft/
RUN python3 /opt/minecraft/install.py /opt/minecraft

# 26.x is not obfuscated, so javac needs nothing but the jars.
COPY director /tmp/director
RUN mkdir /tmp/classes /tmp/tests \
    && cd /tmp/director \
    && /opt/java/bin/javac -d /tmp/tests src/Cast.java src/Rest.java \
       test/*.java \
    && /opt/java/bin/java -cp /tmp/tests director.CastTest \
    && /opt/java/bin/java -cp /tmp/tests director.RestTest \
    && flashback="$(ls /opt/minecraft/mods/Flashback*.jar)" \
    && /opt/java/bin/javac -proc:none -d /tmp/classes \
       -cp "$(cat /opt/minecraft/classpath):$flashback" \
       /tmp/director/src/*.java \
    && cp /tmp/director/fabric.mod.json /tmp/classes/ \
    && /opt/java/bin/jar cf /opt/minecraft/mods/director.jar -C /tmp/classes . \
    && rm -rf /tmp/director /tmp/classes /tmp/tests

# 501 is the user on ubuntu07 who owns replays/ and shots/.
RUN groupadd --gid 501 game \
    && useradd --uid 501 --gid 501 --create-home --home-dir /game \
       --skel /dev/null game \
    && install -d -o game /game/config /game/shaderpacks \
       /game/resourcepacks /shots /replays \
    && cp /opt/minecraft/shaderpacks/*.zip /game/shaderpacks/ \
    && cp /opt/minecraft/resourcepacks/*.zip /game/resourcepacks/
COPY --chown=game options.txt /game/
COPY --chown=game iris.properties /game/config/
COPY --chown=game shader.txt /tmp/
RUN for pack in /game/shaderpacks/*.zip; do \
      cp /tmp/shader.txt "$pack.txt"; \
    done \
    && chown -R game /game && rm /tmp/shader.txt
COPY run.sh stream.py /opt/minecraft/
USER game
WORKDIR /game
CMD ["/bin/sh", "/opt/minecraft/run.sh"]
