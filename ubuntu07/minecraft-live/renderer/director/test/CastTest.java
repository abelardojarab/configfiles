package director;

import java.util.List;
import java.util.Map;
import java.util.Set;

/** Run by the image's build, without Minecraft: java director.CastTest. */
final class CastTest {
    public static void main(String[] args) {
        Cast cast = new Cast(Set.of("Qwen", "Gemini"));
        Map<String, Double> busy = Map.of("Abe", 9.0, "Eve", 6.0,
            "Qwen", 50.0, "Gemini", 40.0, "Zoe", 4.9);
        check(cast.order(busy), "Abe", "Eve", "Qwen", "Gemini");
        cast.showed("Abe");
        check(cast.order(busy), "Eve", "Abe", "Qwen", "Gemini");
        cast.showed("Eve");
        check(cast.order(busy), "Qwen", "Gemini", "Abe", "Eve");
        cast.showed("Qwen");
        check(cast.order(busy), "Abe", "Eve", "Gemini", "Qwen");
        cast.showed("Abe");
        cast.showed(null);
        check(cast.order(busy), "Abe", "Eve", "Qwen", "Gemini");
        cast.showed("Abe");
        check(cast.order(busy), "Eve", "Abe", "Qwen", "Gemini");
        check(cast.order(Map.of("Abe", 19.0, "Eve", 6.0)), "Abe", "Eve");
        cast.showed("Abe");
        // no bot could be filmed
        cast.showed("Abe");
        check(cast.order(busy), "Qwen", "Gemini", "Eve", "Abe");
        check(cast.order(Map.of("Abe", 5.0, "Qwen", 0.0)), "Abe");
        check(cast.order(Map.of()));
    }

    private static void check(List<String> found, String... expected) {
        if (!found.equals(List.of(expected))) {
            throw new AssertionError(found + " is not "
                + List.of(expected));
        }
    }
}
