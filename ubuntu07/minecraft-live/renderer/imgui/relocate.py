"""Moves the package imgui to imgui.moulberry90, as Flashback has it.

Run in the source of imgui-java 1.90.0.
"""
import pathlib
import re

SOURCE = pathlib.Path("imgui-binding/src")
JAVA = SOURCE / "generated/java"

(JAVA / "imgui").rename(JAVA / "moulberry90")
(JAVA / "imgui").mkdir()
(JAVA / "moulberry90").rename(JAVA / "imgui/moulberry90")
for path in [*JAVA.rglob("*.java"), *(SOURCE / "main/native").iterdir()]:
    text = path.read_text()
    text = re.sub(r"\b(package|import|import static) imgui\b",
                  r"\1 imgui.moulberry90", text)
    # full names of classes in Java
    if path.suffix == ".java":
        text = re.sub(r'(?<![\w./"<-])imgui\.(?=(?:[a-z]+\.)*[A-Z])',
                      "imgui.moulberry90.", text)
    # names and signatures for JNI
    text = re.sub(r'(["(L;)])imgui/(?=[\w$]+(/[\w$]+)*[;"])',
                  r"\1imgui/moulberry90/", text)
    path.write_text(text.replace("Java_imgui_", "Java_imgui_moulberry90_"))
