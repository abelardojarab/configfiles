package director;

import com.moulberry.flashback.Flashback;
import com.moulberry.flashback.combo_options.AudioCodec;
import com.moulberry.flashback.combo_options.ExportProjection;
import com.moulberry.flashback.combo_options.VideoCodec;
import com.moulberry.flashback.combo_options.VideoContainer;
import com.moulberry.flashback.exporting.ExportJob;
import com.moulberry.flashback.exporting.ExportSettings;
import com.moulberry.flashback.keyframe.handler.KeyframeHandler;
import com.moulberry.flashback.keyframe.handler.MinecraftKeyframeHandler;
import com.moulberry.flashback.keyframe.impl.CameraKeyframe;
import com.moulberry.flashback.keyframe.interpolation.InterpolationType;
import com.moulberry.flashback.keyframe.types.CameraKeyframeType;
import com.moulberry.flashback.playback.ReplayServer;
import com.moulberry.flashback.state.EditorState;
import com.moulberry.flashback.state.KeyframeTrack;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.nio.file.attribute.FileTime;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.BooleanSupplier;
import java.util.function.Supplier;
import net.fabricmc.api.ClientModInitializer;
import net.minecraft.client.Minecraft;
import net.minecraft.world.phys.Vec3;
import org.joml.Vector3d;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * Films the replays that arrive in REPLAYS: opens each in Flashback, lets
 * Planner choose the shots, and exports every shot as a video to SHOTS.
 * It runs on its own thread and hands work to the game's thread.
 */
public final class Director implements ClientModInitializer {
    static final Logger LOG = LoggerFactory.getLogger("director");
    private static final Path REPLAYS = Path.of("/replays");
    private static final Path SHOTS = Path.of("/shots");
    private static final int WIDTH = number("WIDTH", 1920);
    private static final int HEIGHT = number("HEIGHT", 1080);
    private static final int FRAME_RATE = number("FRAME_RATE", 30);
    private static final int BITRATE = number("BITRATE", 9_000_000);
    private static final float FIELD_OF_VIEW = number("FIELD_OF_VIEW", 50);
    // Replays waiting beyond this many are dropped, the oldest first, so
    // that a slow render makes the stream skip and not fall ever further back.
    private static final int BACKLOG = number("BACKLOG", 3);
    // Lets the GPU cool down to WARM degrees C; unset or 0 or less: never.
    private static final Rest REST = Rest.ofGpu(number("WARM", 0));
    private static final Duration ABANDONED = Duration.ofHours(2);
    private static final double EYE_HEIGHT = 1.62;
    // Names that neither a renderer nor the streamer looks for.
    private static final String TAKEN = ".taken-";
    private static final String PART = ".part-";

    private final Minecraft game = Minecraft.getInstance();

    private static int number(String name, int fallback) {
        String value = System.getenv(name);
        return value == null || value.isBlank() ? fallback
            : Integer.parseInt(value.trim());
    }

    @Override
    public void onInitializeClient() {
        Thread thread = new Thread(this::run, "director");
        thread.setDaemon(true);
        thread.start();
    }

    private void run() {
        try {
            await("the title screen", 300, () -> Minecraft.getInstance() != null
                && Minecraft.getInstance().gui != null
                && Minecraft.getInstance().gui.overlay() == null
                && Minecraft.getInstance().gui.screen() != null);
            LOG.info("ready, waiting for replays");
            while (true) {
                Path replay = next();
                if (replay == null) {
                    Thread.sleep(2000);
                    continue;
                }
                String piece = replay.getFileName().toString()
                    .substring(TAKEN.length()).replace(".zip", "");
                try {
                    film(replay, piece);
                } finally {
                    Files.deleteIfExists(replay);
                }
            }
        } catch (Throwable error) {
            // the container restarts, and goes on with the next replay
            LOG.error("stopping", error);
            Runtime.getRuntime().halt(1);
        }
    }

    /** Takes the oldest replay that is still worth filming, or null. */
    private Path next() throws Exception {
        List<Path> waiting = new ArrayList<>();
        try (var files = Files.list(REPLAYS)) {
            files.filter(file -> !file.getFileName().toString().startsWith("."))
                .filter(file -> file.toString().endsWith(".zip"))
                .sorted(Comparator.comparing(Path::getFileName))
                .forEach(waiting::add);
        }
        sweep(REPLAYS, TAKEN);
        sweep(SHOTS, PART);
        while (waiting.size() > BACKLOG) {
            Path late = waiting.removeFirst();
            LOG.warn("skipping {}, the renderer is behind", late);
            Files.deleteIfExists(late);
        }
        for (Path replay : waiting) {
            // Moved before it is opened: another renderer cannot take it too,
            // and one that crashes the game is not tried again.
            Path taken = REPLAYS.resolve(TAKEN + replay.getFileName());
            try {
                // sweep() counts from now, not from when it was recorded
                Files.setLastModifiedTime(replay,
                    FileTime.from(Instant.now()));
                Files.move(replay, taken, StandardCopyOption.ATOMIC_MOVE);
                return taken;
            } catch (NoSuchFileException error) {
                LOG.info("another renderer has {}", replay.getFileName());
            }
        }
        return null;
    }

    /** Deletes what a renderer that crashed has left in folder. */
    private static void sweep(Path folder, String prefix) throws Exception {
        FileTime past = FileTime.from(Instant.now().minus(ABANDONED));
        try (var files = Files.newDirectoryStream(folder, prefix + "*")) {
            for (Path file : files) {
                try {
                    if (Files.getLastModifiedTime(file).compareTo(past) < 0) {
                        Files.deleteIfExists(file);
                    }
                } catch (NoSuchFileException error) {
                    // the other renderer has just finished with it
                }
            }
        }
    }

    /** Films replay; its shots appear in SHOTS together, at the end. */
    private void film(Path replay, String piece) throws Exception {
        LOG.info("filming {}", piece);
        long started = System.nanoTime();
        onGame(() -> {
            Flashback.openReplayWorld(replay.toAbsolutePath());
            return null;
        });
        await("the replay", 120, () -> {
            ReplayServer server = Flashback.getReplayServer();
            return server != null && server.isReady() && game.player != null
                && game.level != null && game.gui.overlay() == null;
        });
        ReplayServer server = Flashback.getReplayServer();
        List<Planner.Shot> shots = new Planner(server, this::seek).plan();
        List<Path> parts = new ArrayList<>();
        for (int index = 0; index < shots.size(); index++) {
            Planner.Shot shot = shots.get(index);
            LOG.info("shot {}/{}: {}", index + 1, shots.size(), shot.title());
            Path part = SHOTS.resolve(
                "%s%s-%02d.mp4".formatted(PART, piece, index));
            parts.add(part);
            String rested = REST.take();
            if (!rested.isEmpty()) LOG.info("{}", rested);
            export(shot, part);
        }
        for (Path part : parts) {
            String name = part.getFileName().toString();
            Files.move(part, SHOTS.resolve(name.substring(PART.length())),
                StandardCopyOption.ATOMIC_MOVE);
        }
        LOG.info("filmed {} ticks in {} s", server.getTotalReplayTicks(),
            TimeUnit.NANOSECONDS.toSeconds(System.nanoTime() - started));
    }

    /** Moves the replay to tick and waits until it is there. */
    private void seek(int tick) throws Exception {
        ReplayServer server = Flashback.getReplayServer();
        server.replayPaused = true;
        server.goToReplayTick(tick);
        await("tick " + tick, 60, () -> server.jumpToTick < 0
            && server.getReplayTick() == tick);
        // the tick that is being worked on ends before this task runs
        server.submit(() -> { }).get(60, TimeUnit.SECONDS);
    }

    private void export(Planner.Shot shot, Path part) throws Exception {
        ExportSettings settings = onGame(() -> settings(shot, part));
        onGame(() -> Flashback.EXPORT_JOB = new ExportJob(settings));
        await("the export", 900, () -> Flashback.EXPORT_JOB == null);
        if (!Files.exists(part) || Files.size(part) == 0) {
            throw new IllegalStateException("no video for " + shot.title());
        }
    }

    /** A shot's camera, which also keeps the shader's focus on the player. */
    private final class Focused extends EditorState {
        private final Planner.Shot shot;

        Focused(Planner.Shot shot) {
            this.shot = shot;
        }

        // the export calls this for every frame
        @Override
        public void applyKeyframes(KeyframeHandler handler, float tick) {
            super.applyKeyframes(handler, tick);
            if (!(handler instanceof MinecraftKeyframeHandler)) return;
            List<Planner.Pose> poses = shot.poses();
            int next = 1;
            while (next < poses.size() - 1 && poses.get(next).tick() < tick) {
                next++;
            }
            Planner.Pose from = poses.get(next - 1);
            Planner.Pose to = poses.get(next);
            double part = (tick - from.tick()) / (to.tick() - from.tick());
            double focus = from.focus() + (to.focus() - from.focus())
                * Math.clamp(part, 0, 1);
            // WB_DOF_FOCUS=-1 in shader.txt: Complementary is sharp where
            // distance * 0.005 is the square of the brightness setting. Its
            // automatic focus does not work here.
            game.options.gamma().set(
                Math.min(1, Math.sqrt(focus * 0.005)));
        }
    }

    private ExportSettings settings(Planner.Shot shot, Path output) {
        EditorState state = new Focused(shot);
        var visuals = state.replayVisuals;
        visuals.showHotbar = false;
        visuals.renderNametags = false;
        visuals.setFov(FIELD_OF_VIEW);
        KeyframeTrack track = new KeyframeTrack(CameraKeyframeType.INSTANCE);
        for (Planner.Pose pose : shot.poses()) {
            Vec3 at = pose.eye();
            track.keyframesByTick.put(pose.tick(), new CameraKeyframe(
                new Vector3d(at.x, at.y - EYE_HEIGHT, at.z),
                pose.yaw(), pose.pitch(), 0, InterpolationType.SMOOTH));
        }
        long stamp = state.acquireWrite();
        try {
            state.getCurrentScene(stamp).keyframeTracks.add(track);
        } finally {
            state.release(stamp);
        }
        Planner.Pose first = shot.poses().getFirst();
        return new ExportSettings(shot.title(), state,
            first.eye().subtract(0, EYE_HEIGHT, 0), first.yaw(), first.pitch(),
            WIDTH, HEIGHT, shot.start(), shot.end(),
            ExportProjection.PERSPECTIVE, 1, FRAME_RATE, false, false,
            VideoContainer.MP4, VideoCodec.H264, "h264_nvenc", BITRATE,
            false, false, false, true, AudioCodec.AAC, output, null);
    }

    private <T> T onGame(Supplier<T> work) throws Exception {
        return game.submit(work).get(300, TimeUnit.SECONDS);
    }

    private static void await(String what, int seconds, BooleanSupplier done)
            throws Exception {
        long until = System.nanoTime() + TimeUnit.SECONDS.toNanos(seconds);
        while (!done.getAsBoolean()) {
            if (System.nanoTime() > until) {
                throw new TimeoutException("waited too long for " + what);
            }
            Thread.sleep(10);
        }
    }
}
