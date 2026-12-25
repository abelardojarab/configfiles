package director;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;
import java.util.function.LongSupplier;

/** Lets a hot GPU cool down before a shot. Not for use by two threads. */
final class Rest {
    static final long LIMIT = TimeUnit.MINUTES.toNanos(5);
    static final long PAUSE = TimeUnit.SECONDS.toNanos(5);

    private final int warm;
    private final Probe probe;
    private final LongSupplier clock;
    private final Pause pause;

    /**
     * Returns the GPU's temperature in C. Throws IOException when it does
     * not answer, InterruptedException when the thread is interrupted.
     */
    interface Probe {
        int degrees() throws IOException, InterruptedException;
    }

    /** Waits so long, or throws when the thread is interrupted. */
    interface Pause {
        void of(long nanos) throws InterruptedException;
    }

    /** Clock tells nanoseconds. With warm at 0 or less it never waits. */
    Rest(int warm, Probe probe, LongSupplier clock, Pause pause) {
        this.warm = warm;
        this.probe = probe;
        this.clock = clock;
        this.pause = pause;
    }

    /** Returns one that asks nvidia-smi about GPU 0. */
    static Rest ofGpu(int warm) {
        return new Rest(warm, () -> degrees(20, "nvidia-smi", "--id=0",
            "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"),
            System::nanoTime, TimeUnit.NANOSECONDS::sleep);
    }

    /**
     * Waits until the GPU is no warmer than warm, with pauses that end at
     * LIMIT: in a hot room it may never be. Asks every PAUSE, as nothing
     * tells when it is. Stops when the GPU does not answer. Returns a line
     * for the log, "" when warm is 0 or less or the GPU cool at once. Throws
     * InterruptedException when the thread is interrupted.
     */
    String take() throws InterruptedException {
        if (warm <= 0) return "";
        long started = clock.getAsLong();
        boolean waited = false;
        while (true) {
            int degrees;
            try {
                degrees = probe.degrees();
            } catch (IOException error) {
                return "the GPU does not answer: " + error;
            }
            long rested = clock.getAsLong() - started;
            if (degrees <= warm && !waited) return "";
            if (degrees <= warm || rested >= LIMIT) {
                return "rested %d s, the GPU is at %d C, %d wanted".formatted(
                    TimeUnit.NANOSECONDS.toSeconds(rested), degrees, warm);
            }
            pause.of(Math.min(PAUSE, LIMIT - rested));
            waited = true;
        }
    }

    /**
     * Returns the number that command prints. Throws IOException when it
     * fails, prints something else or takes longer than seconds, and
     * InterruptedException when the thread is interrupted.
     */
    static int degrees(long seconds, String... command)
            throws IOException, InterruptedException {
        Process process = new ProcessBuilder(command)
            .redirectErrorStream(true).start();
        String text = "";
        try (var answer = process.getInputStream()) {
            if (!process.waitFor(seconds, TimeUnit.SECONDS)) {
                throw new IOException(command[0] + " hangs");
            }
            text = new String(answer.readAllBytes(),
                StandardCharsets.UTF_8).trim();
            if (process.exitValue() != 0) {
                throw new IOException("%s exited with %d: %s".formatted(
                    command[0], process.exitValue(), text));
            }
            return Integer.parseInt(text);
        } catch (NumberFormatException error) {
            throw new IOException(command[0] + " printed " + text, error);
        } finally {
            process.destroyForcibly();
        }
    }
}
