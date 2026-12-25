package director;

import com.moulberry.flashback.playback.FlashbackFakePlayer;
import com.moulberry.flashback.playback.ReplayServer;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.TimeUnit;
import java.util.function.IntFunction;
import java.util.stream.Collectors;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.ClipContext;
import net.minecraft.world.level.block.BaseRailBlock;
import net.minecraft.world.level.block.BaseTorchBlock;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;
import net.minecraft.world.phys.Vec3;
import net.minecraft.world.phys.shapes.CollisionContext;

/**
 * Cuts a replay into shots: for each stretch of time it takes the player
 * who does most, people before bots, and a camera move that keeps that
 * player in view. When nobody does anything, or all who do are hidden, it
 * shows the city (Scenery).
 */
final class Planner {
    /**
     * Where the camera's eye is at a tick, where it looks, and how many
     * blocks away the picture is sharp.
     */
    record Pose(int tick, Vec3 eye, float yaw, float pitch, double focus) { }

    record Shot(String star, String move, int start, int end,
            List<Pose> poses) {
        String title() {
            return star + ": " + move;
        }
    }

    interface Seek {
        void to(int tick) throws Exception;
    }

    record Move(String name, double distance, double height,
        double turn, double endDistance, double endHeight) { }

    // Distances and heights in blocks, turns in degrees over the shot.
    private static final List<Move> MOVES = List.of(
        new Move("orbit", 6, 2, 70, 5, 1.5),
        new Move("slow orbit", 5, 1.2, -40, 5, 2),
        new Move("push in", 10, 4, 15, 4, 1),
        new Move("crane down", 13, 10, 30, 5, 1.5),
        new Move("pull back", 4, 0.8, -20, 9, 4),
        new Move("close up", 3, 0.4, 30, 2.6, 0.3),
        // these turn little: a tunnel leaves room before and behind only
        new Move("over the shoulder", 2.6, 0.7, 12, 2.4, 0.5),
        new Move("walk along", 3.6, 0.3, 0, 3.6, 0.3));
    private static final Move OVERVIEW =
        new Move("overview", 34, 26, 50, 30, 22);
    /** ServerReplay's own player in a recording, whom nobody sees. */
    private static final String RECORDER = "-ChunkRecorder-";
    /** Players who are bots. The variable BOTS replaces the whole list. */
    private static final Set<String> BOTS = Arrays.stream(System.getenv()
        .getOrDefault("BOTS", "Qwen,Mistral,Glimmer,Gemini,BotBuilder")
        .split(",")).map(String::trim).filter(name -> !name.isEmpty())
        .collect(Collectors.toSet());
    static final int STEP = 10;
    private static final int LONGEST = 18 * 20;
    // the first ticks of a recording have no movement to show yet
    private static final int LEAD_IN = 40;
    /** The camera starts from the best of this many directions. */
    private static final int SIDES = 12;
    /** The share of a shot in which nothing may hide the star. */
    private static final double CLEAR = 0.95;

    private final ReplayServer server;
    private final Seek seek;
    private final Random random = new Random();
    /** Player -> tick -> where the eyes are. */
    private final Map<String, TreeMap<Integer, Vec3>> tracks = new HashMap<>();
    private final Map<String, TreeMap<Integer, Boolean>> swings =
        new HashMap<>();

    Planner(ReplayServer server, Seek seek) {
        this.server = server;
        this.seek = seek;
    }

    List<Shot> plan() throws Exception {
        int end = server.getTotalReplayTicks() - 1;
        for (int tick = LEAD_IN; tick <= end; tick += STEP) {
            seek.to(tick);
            int now = tick;
            onServer(() -> note(now));
        }
        List<Shot> shots = new ArrayList<>();
        int count = Math.max(1, Math.ceilDiv(end - LEAD_IN, LONGEST));
        int length = (end - LEAD_IN) / count / STEP * STEP;
        Scenery scenery = new Scenery(server, random);
        Cast cast = new Cast(BOTS);
        for (int index = 0; index < count && length > 0; index++) {
            int start = LEAD_IN + index * length;
            List<String> stars = cast.order(busy(start, start + length));
            seek.to(start);
            Shot[] shot = new Shot[1];
            boolean[] ofPlace = new boolean[1];
            onServer(() -> {
                shot[0] = shoot(stars, start, start + length);
                if (shot[0] == null) {
                    shot[0] = scenery.shoot(start, start + length);
                    ofPlace[0] = shot[0] != null;
                }
                if (shot[0] == null && !stars.isEmpty()) {
                    shot[0] = overview(stars.getFirst(), start,
                        start + length);
                }
            });
            if (ofPlace[0] && !stars.isEmpty()) {
                Director.LOG.info("{} not in view", stars);
            }
            if (shot[0] == null) continue;
            cast.showed(ofPlace[0] ? null : shot[0].star());
            shots.add(shot[0]);
        }
        return shots;
    }

    private void onServer(Runnable work) throws Exception {
        server.submit(work).get(60, TimeUnit.SECONDS);
    }

    private void note(int tick) {
        for (ServerLevel level : server.getAllLevels()) {
            for (var player : level.players()) {
                if (!(player instanceof FlashbackFakePlayer)) continue;
                String name = player.getGameProfile().name();
                if (name.equals(RECORDER)) continue;
                tracks.computeIfAbsent(name, key -> new TreeMap<>())
                    .put(tick, player.getEyePosition());
                swings.computeIfAbsent(name, key -> new TreeMap<>())
                    .put(tick, player.swinging);
            }
        }
    }

    /**
     * Returns how many blocks each player who is there from start to end
     * walks, and 3 more for each swing of an arm. Up to a quarter more is
     * chance.
     */
    private Map<String, Double> busy(int start, int end) {
        Map<String, Double> busy = new HashMap<>();
        tracks.forEach((name, track) -> {
            var part = track.subMap(start, true, end, true);
            // one sample at each end too
            if (part.size() < (end - start) / STEP + 1) return;
            double walked = 0;
            Vec3 before = null;
            for (Vec3 eye : part.values()) {
                if (before != null) {
                    walked += Math.min(3, eye.distanceTo(before));
                }
                before = eye;
            }
            long swung = swings.get(name).subMap(start, true, end, true)
                .values().stream().filter(each -> each).count();
            double done = walked + 3 * swung;
            busy.put(name, done * (1 + random.nextDouble() / 4));
        });
        return busy;
    }

    /** Returns the best shot of one of stars, null if none can be seen. */
    private Shot shoot(List<String> stars, int start, int end) {
        List<Move> moves = new ArrayList<>(MOVES);
        for (String star : stars) {
            // any move will do that keeps the star in view
            Collections.shuffle(moves, random);
            double ahead = heading(star, start, end);
            for (Move move : moves) {
                List<Pose> best = null;
                double most = CLEAR;
                for (int side = -2; side < SIDES; side++) {
                    // a tunnel has room right before or behind the star only
                    double angle = side < 0 ? ahead + 180 * side
                        - move.turn() / 2
                        : (side + random.nextDouble()) * 360 / SIDES;
                    List<Pose> poses = poses(tick -> smooth(star, tick), move,
                        angle, start, end);
                    double clear = clear(star, poses);
                    if (clear < most) continue;
                    most = clear;
                    best = poses;
                }
                if (best == null) continue;
                return new Shot(star, move.name(), start, end, best);
            }
        }
        return null;
    }

    /** Returns a shot of the town around star, who is hidden indoors. */
    private Shot overview(String star, int start, int end) {
        return new Shot(star, OVERVIEW.name(), start, end,
            poses(tick -> smooth(star, tick), OVERVIEW, random.nextInt(360),
                start, end));
    }

    /** Returns the camera's way around target(tick), from angle on. */
    static List<Pose> poses(IntFunction<Vec3> target, Move move,
            double angle, int start, int end) {
        List<Pose> poses = new ArrayList<>();
        for (int tick = start; tick <= end; tick += STEP) {
            double done = (double) (tick - start) / (end - start);
            double eased = done * done * (3 - 2 * done);
            double turn = Math.toRadians(angle + move.turn() * done);
            double away = move.distance()
                + (move.endDistance() - move.distance()) * eased;
            double up = move.height()
                + (move.endHeight() - move.height()) * eased;
            Vec3 middle = target.apply(tick);
            Vec3 eye = middle.add(Math.cos(turn) * away, up,
                Math.sin(turn) * away);
            Vec3 look = middle.subtract(eye);
            // Flashback turns the short way round past 180 degrees
            float yaw = (float) Math.toDegrees(Math.atan2(-look.x, look.z));
            float pitch = (float) -Math.toDegrees(
                Math.atan2(look.y, Math.hypot(look.x, look.z)));
            poses.add(new Pose(tick, eye, yaw, pitch, look.length()));
        }
        return poses;
    }

    /** Where star's eyes are around tick, without the steps and jumps. */
    private Vec3 smooth(String star, int tick) {
        var around = tracks.get(star).subMap(tick - 2 * STEP, true,
            tick + 2 * STEP, true).values();
        Vec3 sum = Vec3.ZERO;
        for (Vec3 eye : around) sum = sum.add(eye);
        return sum.scale(1.0 / around.size());
    }

    /**
     * Returns the share of poses from which star is in view, there and
     * halfway to the next pose.
     */
    private double clear(String star, List<Pose> poses) {
        ServerLevel level = server.overworld();
        TreeMap<Integer, Vec3> track = tracks.get(star);
        int seen = 0;
        for (int index = 0; index < poses.size(); index++) {
            Pose pose = poses.get(index);
            Vec3 head = track.get(pose.tick());
            boolean clear = sees(level, pose.eye(), head);
            if (clear && index + 1 < poses.size()) {
                Pose next = poses.get(index + 1);
                clear = sees(level, pose.eye().lerp(next.eye(), 0.5),
                    head.lerp(track.get(next.tick()), 0.5));
            }
            if (clear) seen++;
        }
        return (double) seen / poses.size();
    }

    /** Returns the angle, for poses(), of star's way from start to end. */
    private double heading(String star, int start, int end) {
        Vec3 way = smooth(star, end).subtract(smooth(star, start));
        return Math.toDegrees(Math.atan2(way.z, way.x));
    }

    /** Returns whether eye is in the open and sees head and neck. */
    private static boolean sees(ServerLevel level, Vec3 eye, Vec3 head) {
        BlockState at = level.getBlockState(BlockPos.containing(eye));
        // a mine's tunnel is full of torches and rails
        return (at.isAir() || at.getBlock() instanceof BaseTorchBlock
                || at.getBlock() instanceof BaseRailBlock)
            && look(level, eye, head).getType() == HitResult.Type.MISS
            && look(level, eye, head.subtract(0, 0.35, 0)).getType()
                == HitResult.Type.MISS;
    }

    /** Returns the first block or fluid on a line, or type MISS. */
    static BlockHitResult look(ServerLevel level, Vec3 from, Vec3 to) {
        return level.clip(new ClipContext(from, to, ClipContext.Block.VISUAL,
            ClipContext.Fluid.ANY, CollisionContext.empty()));
    }
}
