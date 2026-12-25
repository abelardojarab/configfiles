package director;

import java.io.IOException;
import java.util.ArrayDeque;
import java.util.Deque;
import java.util.List;
import java.util.concurrent.TimeUnit;

/** Run by the image's build, without Minecraft: java director.RestTest. */
final class RestTest {
    private static final long START = -7_000_000_000_000L;
    private static long now;
    private static int asked;

    public static void main(String[] args) throws Exception {
        check(rest(80, 80), "", 1, 0);
        check(rest(80, 79), "", 1, 0);
        check(rest(80, 90, 79), "rested 5 s, the GPU is at 79 C, 80 wanted",
            2, 5);
        check(rest(0, 95), "", 0, 0);
        check(rest(-1, 95), "", 0, 0);
        check(rest(80, 90, 81, 80),
            "rested 10 s, the GPU is at 80 C, 80 wanted", 3, 10);
        // it stays hot
        check(rest(80, 90), "rested 300 s, the GPU is at 90 C, 80 wanted",
            61, 300);
        now = START;
        asked = 0;
        check(new Rest(80, () -> {
            asked++;
            throw new IOException("gone");
        }, () -> now, nanos -> now += nanos).take(),
            "the GPU does not answer: java.io.IOException: gone",
            1, 0);
        // the last pause ends at the limit
        now = START;
        asked = 0;
        check(new Rest(80, () -> {
            asked++;
            now += 2_000_000_000L;
            return 90;
        }, () -> now, nanos -> now += nanos).take(),
            "rested 302 s, the GPU is at 90 C, 80 wanted", 44, 302);

        if (Rest.degrees(20, "echo", "71") != 71) {
            throw new AssertionError("not 71");
        }
        fails("sh exited with 3: 71", "sh", "-c", "echo 71 >&2; exit 3");
        fails("echo printed [N/A]", "echo", "[N/A]");
        fails("sleep hangs", "sleep", "60");
        if (ProcessHandle.current().children().anyMatch(
                child -> child.info().command().orElse("")
                    .endsWith("sleep") && !ended(child))) {
            throw new AssertionError("sleep still runs");
        }
    }

    /** Returns what a rest tells while the GPU has these temperatures. */
    private static String rest(int warm, Integer... degrees)
            throws InterruptedException {
        Deque<Integer> left = new ArrayDeque<>(List.of(degrees));
        now = START;
        asked = 0;
        return new Rest(warm, () -> {
            asked++;
            return left.size() > 1 ? left.poll() : left.peek();
        }, () -> now, nanos -> now += nanos).take();
    }

    private static void check(String found, String expected, int asks,
            long seconds) {
        if (!found.equals(expected) || asked != asks
                || now - START != seconds * 1_000_000_000L) {
            throw new AssertionError("%s, asked %d times in %d ns".formatted(
                found, asked, now - START));
        }
    }

    private static boolean ended(ProcessHandle child) {
        try {
            child.onExit().get(5, TimeUnit.SECONDS);
            return true;
        } catch (Exception error) {
            return false;
        }
    }

    private static void fails(String expected, String... command)
            throws InterruptedException {
        try {
            Rest.degrees(1, command);
        } catch (IOException error) {
            if (error.getMessage().equals(expected)) return;
            throw new AssertionError(error);
        }
        throw new AssertionError("no error: " + expected);
    }
}
