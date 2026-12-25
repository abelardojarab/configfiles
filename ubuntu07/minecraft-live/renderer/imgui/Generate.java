import com.badlogic.gdx.jnigen.NativeCodeGenerator;

/** Writes the C++ that is in the comments of the Java files. */
final class Generate {
    public static void main(String[] folders) throws Exception {
        new NativeCodeGenerator().generate(folders[0], folders[1], folders[2]);
    }
}
