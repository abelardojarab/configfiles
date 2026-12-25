package director;

import com.google.gson.JsonParser;
import com.moulberry.flashback.playback.ReplayServer;
import director.Planner.Move;
import director.Planner.Pose;
import director.Planner.Shot;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.Deque;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.TreeMap;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.levelgen.Heightmap;
import net.minecraft.world.phys.Vec3;

/**
 * Shots of the city itself, for when no player makes a shot: flights over
 * it, a turn around a building, and a walk through a mine.
 */
final class Scenery {
    /** Name -> [x, y, z]; bin/minecraft-live-push puts it there. */
    private static final Path PLACES = Path.of("/replays/places.json");
    // Distances and heights in parts of the building's size.
    private static final List<Move> TOURS = List.of(
        new Move("tour", 1.7, 0.5, 50, 1.5, 0.4),
        new Move("tour from the roof down", 1.3, 1.1, -35, 1.6, 0.1),
        new Move("tour from the street up", 1.6, -0.1, 30, 1.4, 0.8));
    // In blocks.
    private static final List<Move> FLIGHTS = List.of(
        new Move("flight", 85, 55, 40, 55, 40),
        new Move("flight away", 45, 30, -35, 95, 60));
    /** Every so many shots of scenery it tries a flight first. */
    private static final int FLIGHT_EVERY = 3;
    /** How far from a place its building is looked for, in blocks. */
    private static final int REACH = 12;
    /** Blocks; a smaller building is filmed as if it were this large. */
    private static final double SMALLEST = 14;
    private static final int SIDES = 12;
    /** Directions in which a tunnel is looked for. */
    private static final int WAYS = 48;
    /** How far from a place a tunnel may start, in blocks. */
    private static final int NEAR = 3;
    private static final int LONGEST_WALK = 40;
    private static final int SHORTEST_WALK = 8;
    /** Places not to show again soon; for all replays of this renderer. */
    private static final Deque<String> SHOWN = new ArrayDeque<>();
    private static int count = 0;

    private final ServerLevel level;
    private final Random random;
    private final Map<String, Vec3> places = places();

    Scenery(ReplayServer server, Random random) {
        this.level = server.overworld();
        this.random = random;
    }

    /** Returns a shot from start to end, or null when no place will do. */
    Shot shoot(int start, int end) {
        List<String> names = new ArrayList<>(places.keySet());
        Collections.shuffle(names, random);
        // those not shown lately first, then the one shown longest ago
        List<String> shown = new ArrayList<>(SHOWN);
        names.sort(Comparator.comparingInt(shown::indexOf));
        Shot shot = count % FLIGHT_EVERY == 0
            ? first(names, true, start, end) : null;
        if (shot == null) shot = first(names, false, start, end);
        if (shot == null) return null;
        count++;
        SHOWN.remove(shot.star());
        SHOWN.addLast(shot.star());
        while (SHOWN.size() > places.size() / 2) SHOWN.removeFirst();
        return shot;
    }

    /**
     * Returns a shot of the first of names that makes one, or null: a
     * flight, or else a tour, or a walk for a place under the ground.
     */
    private Shot first(List<String> names, boolean fly, int start, int end) {
        for (String name : names) {
            Vec3 place = places.get(name);
            if (!level.hasChunkAt(BlockPos.containing(place))) continue;
            int ground = level.getHeight(Heightmap.Types.MOTION_BLOCKING,
                (int) Math.floor(place.x), (int) Math.floor(place.z));
            if (ground <= level.getMinY()) continue;
            boolean below = place.y < ground - 20 && place.y < 50;
            if (fly && below) continue;
            Shot shot = fly ? around(name, place, 1, FLIGHTS, start, end)
                : below ? walk(name, place, start, end)
                : tour(name, place, start, end);
            if (shot != null) return shot;
        }
        return null;
    }

    /** Returns the places in PLACES that can be read, by their names. */
    private static Map<String, Vec3> places() {
        Map<String, Vec3> places = new TreeMap<>();
        try {
            JsonParser.parseString(Files.readString(PLACES)).getAsJsonObject()
                .asMap().forEach((name, value) -> {
                    try {
                        var at = value.getAsJsonArray();
                        places.put(name, new Vec3(
                            at.get(0).getAsDouble() + 0.5,
                            at.get(1).getAsDouble(),
                            at.get(2).getAsDouble() + 0.5));
                    } catch (RuntimeException error) {
                        Director.LOG.warn("place {}: {}", name,
                            error.toString());
                    }
                });
        } catch (Exception error) {
            Director.LOG.warn("no places to show: {}", error.toString());
        }
        return places;
    }

    /**
     * Returns a turn around the building at place, sized to what stands
     * there, or null when that is low or hidden.
     */
    private Shot tour(String name, Vec3 place, int start, int end) {
        double top = place.y;
        double x = 0;
        double z = 0;
        double weight = 0;
        for (int dx = -REACH; dx <= REACH; dx += 3) {
            for (int dz = -REACH; dz <= REACH; dz += 3) {
                int height = level.getHeight(Heightmap.Types.MOTION_BLOCKING,
                    (int) Math.floor(place.x) + dx,
                    (int) Math.floor(place.z) + dz);
                double above = Math.max(0, height - place.y - 2);
                top = Math.max(top, height);
                x += above * dx;
                z += above * dz;
                weight += above;
            }
        }
        double tall = top - place.y;
        // a square or a pond: nothing to walk around
        if (tall < 4) return null;
        Vec3 middle = place.add(x / weight, tall / 2, z / weight);
        return around(name, middle, Math.max(SMALLEST, tall), TOURS,
            start, end);
    }

    /**
     * Returns a shot with one of choices, in parts of size, that keeps
     * target in view, or null when none does.
     */
    private Shot around(String name, Vec3 target, double size,
            List<Move> choices, int start, int end) {
        List<Move> moves = new ArrayList<>(choices);
        Collections.shuffle(moves, random);
        double first = random.nextInt(360);
        for (Move each : moves) {
            Move move = new Move(each.name(), each.distance() * size,
                each.height() * size, each.turn(), each.endDistance() * size,
                each.endHeight() * size);
            for (int side = 0; side < SIDES; side++) {
                List<Pose> poses = Planner.poses(tick -> target, move,
                    first + side * 360.0 / SIDES, start, end);
                if (poses.stream().allMatch(pose -> sees(pose, target, size))) {
                    return new Shot(name, move.name(), start, end, poses);
                }
            }
        }
        return null;
    }

    /**
     * Returns whether pose is in the open and sees as far as the building
     * around target: 0.7 of size, or SMALLEST, from its middle.
     */
    private boolean sees(Pose pose, Vec3 target, double size) {
        BlockPos at = BlockPos.containing(pose.eye());
        if (!level.hasChunkAt(at) || !level.getBlockState(at).isAir()) {
            return false;
        }
        Vec3 hit = Planner.look(level, pose.eye(), target).getLocation();
        return hit.distanceTo(target) < Math.max(SMALLEST, size * 0.7);
    }

    /**
     * Returns a walk along the longest tunnel that starts near place,
     * looking ahead, or null when there is none.
     */
    private Shot walk(String name, Vec3 place, int start, int end) {
        Vec3 from = place;
        Vec3 way = Vec3.ZERO;
        for (int dx = -NEAR; dx <= NEAR; dx++) {
            for (int dz = -NEAR; dz <= NEAR; dz++) {
                Vec3 eye = place.add(dx, 1.6, dz);
                Vec3 open = tunnel(eye);
                if (open.length() > way.length()) {
                    way = open;
                    from = eye;
                }
            }
        }
        if (way.length() < SHORTEST_WALK) return null;
        Vec3 path = way.scale(0.7);
        float yaw = (float) Math.toDegrees(Math.atan2(-way.x, way.z));
        List<Pose> poses = new ArrayList<>();
        for (int tick = start; tick <= end; tick += Planner.STEP) {
            double done = (double) (tick - start) / (end - start);
            poses.add(new Pose(tick, from.add(path.scale(done)), yaw, 4, 12));
        }
        return new Shot(name, "walk", start, end, poses);
    }

    /** Returns the longest level way from eye with nothing in it. */
    private Vec3 tunnel(Vec3 eye) {
        BlockPos at = BlockPos.containing(eye);
        Vec3 way = Vec3.ZERO;
        if (!level.hasChunkAt(at) || !level.getBlockState(at).isAir()) {
            return way;
        }
        for (int side = 0; side < WAYS; side++) {
            double angle = side * Math.TAU / WAYS;
            Vec3 step = new Vec3(Math.cos(angle), 0, Math.sin(angle));
            double open = Planner.look(level, eye,
                eye.add(step.scale(LONGEST_WALK))).getLocation()
                .distanceTo(eye);
            // what was not recorded looks like air
            double loaded = 0;
            while (loaded < open && level.hasChunkAt(BlockPos.containing(
                    eye.add(step.scale(loaded + 1))))) {
                loaded++;
            }
            double length = Math.min(open, loaded);
            if (length > way.length()) way = step.scale(length);
        }
        return way;
    }
}
