package director;

import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Decides whom the next shot shows: people before bots. */
final class Cast {
    /** After so many shots of people, bots come first for one shot. */
    static final int PEOPLE_IN_A_ROW = 2;
    /** Blocks walked, and 3 a swing, below which a player does nothing. */
    private static final double IDLE = 5;

    private final Set<String> bots;
    /** The player of the last shot, or null: it showed none. */
    private String last;
    private int people;

    Cast(Set<String> bots) {
        this.bots = bots;
    }

    /**
     * Returns the players who do something, whom to show first at the
     * front; empty if nobody does.
     *
     * busy is how much each does, in blocks. Among people, and among bots,
     * the busiest is first, but the last one shown counts for a third.
     */
    List<String> order(Map<String, Double> busy) {
        boolean botsFirst = people >= PEOPLE_IN_A_ROW;
        return busy.keySet().stream()
            .filter(name -> busy.get(name) >= IDLE)
            .sorted(Comparator
                .comparing((String name) -> bots.contains(name) != botsFirst)
                .thenComparing(name -> name.equals(last)
                    ? -busy.get(name) / 3 : -busy.get(name)))
            .toList();
    }

    /** Notes whom a shot showed; null for a shot of the city. */
    void showed(String star) {
        last = star;
        people = star == null || bots.contains(star) ? 0 : people + 1;
    }
}
