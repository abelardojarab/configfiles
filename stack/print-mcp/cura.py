"""Slices a model with the installed Cura's engine and printer profile.

CuraEngine takes final setting values; Cura's window is what turns the
profiles and their formulas into them. This module does that part, by the
rules of cura/Settings/GlobalStack.py, ExtruderStack.py and
CuraFormulaFunctions.py, so a part sliced here gets the settings the same
printer has in Cura. Both Cura's own files and the user's profiles are read
at every slice, so a Cura update or a changed profile is used at once.

Prints use the first extruder only. A two-colour print needs a choice of
nozzle for each part, which is made in Cura.
"""

import ast
import configparser
import json
import math
import os
import re
import subprocess
import tempfile
import urllib.parse
import xml.etree.ElementTree
from pathlib import Path

_CURA = Path("/cura-app/current/active/files/cura")
_RESOURCES = _CURA / "share/cura/resources"
_DATA = Path("/cura-profiles")
_PRINTER = "i-fast Single"
_ENGINE_TIMEOUT = 600
# The engine starts one thread per CPU otherwise: 256 here, for each slice.
_ENGINE_THREADS = 16
_XML = "{http://www.ultimaker.com/material}"

# The material keys, from XmlMaterialProfile.py, that a slice depends on; the
# rest describe loading and unloading by Ultimaker's own printers.
_MATERIAL_KEYS = {
    "print temperature": "default_material_print_temperature",
    "heated bed temperature": "default_material_bed_temperature",
    "standby temperature": "material_standby_temperature",
    "print cooling": "cool_fan_speed",
    "retraction amount": "retraction_amount",
    "retraction speed": "retraction_speed",
    "adhesion tendency": "material_adhesion_tendency",
    "surface energy": "material_surface_energy",
    "build volume temperature": "build_volume_temperature",
}

_FUNCTIONS = {name: getattr(math, name) for name in dir(math)
              if not name.startswith("_")}
_FUNCTIONS.update({"math": math, "abs": abs, "all": all, "any": any,
                   "bool": bool, "float": float, "int": int, "len": len,
                   "list": list, "map": map, "max": max, "min": min,
                   "round": round, "set": set, "str": str, "sum": sum})

_NUMBERS = ("int", "float", "extruder", "optional_extruder")


class SliceError(Exception):
    """A slice that cannot be made; the message is for the caller."""


def _profiles():
    """Return the folder of the user's profiles for the installed Cura.

    Each series, such as 5.14, has its own. Raises SliceError when the
    installed one has none, as another series' profiles may be out of date,
    and when Cura or its version is not found.
    """
    path = _CURA / "cura/CuraVersion.py"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    version = re.search(r'^CuraVersion = "(\d+\.\d+)', text, re.MULTILINE)
    if not version:
        raise SliceError("cannot tell which Cura is installed")
    folder = _DATA / version[1]
    if not folder.is_dir():
        raise SliceError(f"Cura {version[1]} has no profiles yet; ask the "
                         "user to open Cura once")
    return folder


def _read_config(path):
    """Return a Cura .cfg file; keys keep their case and % is literal."""
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    with open(path, encoding="utf-8") as handle:
        config.read_file(handle)
    return config


def _flatten(settings, into):
    """Merge a definition's nested settings into one dict by key."""
    for key, setting in settings.items():
        into.setdefault(key, {}).update(setting)
        _flatten(setting.get("children", {}), into)


def _definition(profiles, name):
    """Return a definition's settings, its parents' merged in.

    Raises SliceError when Cura has no such definition.
    """
    for folder in (profiles / "definitions", profiles / "extruders",
                   _RESOURCES / "definitions", _RESOURCES / "extruders"):
        path = folder / f"{name}.def.json"
        if path.is_file():
            break
    else:
        raise SliceError(f"Cura has no definition named {name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    settings = (_definition(profiles, data["inherits"])
                if "inherits" in data else {})
    _flatten(data.get("settings", {}), settings)
    for key, override in data.get("overrides", {}).items():
        settings.setdefault(key, {}).update(override)
    return settings


def _container(profiles, folder, name):
    """Return the values of a saved container; Cura omits empty ones."""
    path = (profiles / folder
            / f"{urllib.parse.quote_plus(name)}.inst.cfg")
    if not path.is_file():
        return {}
    return _values(_read_config(path))


def _values(config):
    """Return a profile's [values]; one that changes nothing has none."""
    return dict(config["values"]) if config.has_section("values") else {}


def _qualities(profiles):
    """Return {quality: {material: values}}; "" is the global part."""
    found = {}
    for path in sorted((profiles / "quality" / "i-fast").rglob("*.cfg")):
        # These are for 0.6 and 0.8 mm nozzles; the printer has 0.4 mm ones.
        if re.search(r"_0[68]\.inst\.cfg$", path.name):
            continue
        config = _read_config(path)
        name = config.get("general", "name").lower().replace(" ", "_")
        material = config.get("metadata", "material", fallback="")
        found.setdefault(name, {})[material] = _values(config)
    return found


def _material_file(name):
    """Return the parsed file of one of Cura's 1.75 mm materials.

    Raises SliceError when there is none.
    """
    path = _RESOURCES / "materials" / f"{name}_175.xml.fdm_material"
    if not path.is_file():
        raise SliceError(f"Cura has no 1.75 mm material named {name}")
    return xml.etree.ElementTree.parse(path).getroot()


def _density(material):
    """Return a material's density in g/cm3."""
    root = _material_file(f"generic_{material}")
    return float(root.findtext(f"{_XML}properties/{_XML}density"))


def _material(name):
    """Return the setting values of one of Cura's 1.75 mm materials."""
    root = _material_file(name)
    values = {}
    for entry in root.iterfind(f"{_XML}settings/{_XML}setting"):
        key = _MATERIAL_KEYS.get(entry.get("key"))
        if key:
            values[key] = entry.text
    values["material_diameter"] = "1.75"
    return values


class Settings:
    """The printer's settings for one quality, material and set of changes.

    changes are final values by setting, as text. extruder is None for the
    printer's own value of a setting, or the number of an extruder.
    """

    def __init__(self, quality, material, changes):
        """Read the profiles.

        Raises SliceError for a printer, quality, material or setting that
        Cura does not have, for a change that is not a plain value, and as
        _profiles does.
        """
        profiles = _profiles()
        machine = self._machine(profiles)
        name = machine["general"]["id"]
        found = _qualities(profiles)
        kind = f"generic_{material}"
        if kind not in found.get(quality, {}):
            raise SliceError(
                f"no {quality} profile for {material}; there are: " + ", ".join(
                    f"{name} ("
                    + ", ".join(sorted(kind.removeprefix("generic_")
                                       for kind in kinds if kind)) + ")"
                    for name, kinds in sorted(found.items())))
        self._definition = _definition(profiles,
                                       machine["containers"]["7"])
        for key, value in changes.items():
            if key not in self._definition:
                raise SliceError(f"Cura has no setting named {key}")
            if not self._is_plain(key, value):
                raise SliceError(f"{key} cannot be {value!r}")
        self._global = [{**_container(profiles, "user", f"{name}_user"),
                         **changes},
                        found[quality].get("", {}),
                        _container(profiles, "definition_changes",
                                   f"{name}_settings")]
        self._extruders = []
        material_values = _material(kind)
        for train in self._trains(profiles, name):
            own = train["general"]["id"]
            self._extruders.append((
                [{**_container(profiles, "user", f"{own}_user"), **changes},
                 found[quality][kind], material_values,
                 _container(profiles, "definition_changes",
                            f"{own}_settings")],
                _definition(profiles, train["containers"]["7"])))
        if not self._extruders:
            raise SliceError(f"{_PRINTER} has no extruders in Cura")
        self._resolving = set()
        self._cache = {}

    @staticmethod
    def _machine(profiles):
        """Return the printer's saved profile; SliceError if it is gone."""
        for path in (profiles / "machine_instances").glob("*.cfg"):
            config = _read_config(path)
            if config.get("general", "name") == _PRINTER:
                return config
        raise SliceError(f"Cura has no printer named {_PRINTER}")

    @staticmethod
    def _trains(profiles, machine):
        """Return the printer's extruder profiles, first nozzle first."""
        trains = [_read_config(path)
                  for path in (profiles / "extruders").glob("*.cfg")]
        return sorted((train for train in trains
                       if train["metadata"]["machine"] == machine),
                      key=lambda train: int(train["metadata"]["position"]))

    def _raw(self, key, extruder):
        """Return a setting's top value: a formula string or a constant.

        None for a heading, which has no value.
        """
        layers = [(self._global, self._definition)]
        if extruder is not None:
            layers.insert(0, self._extruders[extruder])
        for containers, definition in layers:
            for values in containers:
                if key in values:
                    return self._typed(values[key], self._kind(key, extruder))
            entry = definition.get(key, {})
            if "value" in entry:
                return f"={entry['value']}"
            if "default_value" in entry:
                return entry["default_value"]
        return None

    def _kind(self, key, extruder):
        """Return a setting's type; some settings are only an extruder's."""
        entry = self._definition.get(key)
        if entry is None and extruder is not None:
            entry = self._extruders[extruder][1].get(key)
        return (entry or {}).get("type")

    def _is_plain(self, key, text):
        """Return whether text is a final value for a setting of the printer.

        A formula is not: it is code, so none is taken from a caller.
        """
        if not isinstance(text, str):
            return False
        kind = self._kind(key, None)
        if kind == "bool":
            return text.lower() in ("true", "false")
        if kind in _NUMBERS:
            try:
                return math.isfinite(float(text))
            except ValueError:
                return False
        return not text.startswith("=")

    @staticmethod
    def _typed(text, kind):
        """Return a profile's text as a value of a setting's type."""
        if text.startswith("="):
            return text
        if kind == "bool":
            return text.lower() == "true"
        if kind in _NUMBERS:
            return float(text) if kind == "float" else int(float(text))
        return text

    def _evaluate(self, formula, extruder):
        """Return a formula's value; like Cura, 0 when it fails."""
        tree = ast.parse(formula.strip(), mode="eval")
        names = {node.id for node in ast.walk(tree)
                 if isinstance(node, ast.Name)}
        scope = {**_FUNCTIONS, "__builtins__": {},
                 "extruderValue": lambda number, key: self._own(
                     key, max(int(number), 0)),
                 "extruderValues": lambda key: [self._own(key, 0)],
                 "anyExtruderWithMaterial": lambda key: "0",
                 "anyExtruderNrWithOrDefault": lambda key: "0",
                 "resolveOrValue": lambda key: self.get(key, None),
                 "defaultExtruderPosition": lambda: "0"}
        for name in names - scope.keys():
            if self._kind(name, extruder):
                scope[name] = self.get(name, extruder)
        try:
            # Formulas come only from Cura's and the user's own profiles.
            code = compile(tree, "setting", "eval")
            return eval(code, scope)  # pylint: disable=eval-used
        except (ArithmeticError, LookupError, NameError, TypeError,
                ValueError):
            return 0

    def _own(self, key, extruder):
        """Return a setting as an extruder's profiles have it.

        Even one that belongs to the printer: this is how the material's bed
        temperature reaches the printer's.
        """
        value = self._raw(key, extruder)
        if isinstance(value, str) and value.startswith("="):
            value = self._evaluate(value[1:], extruder)
        return value

    def _per_extruder(self, key):
        """Return whether an extruder can have its own value; Cura's default.
        """
        return any(definition[key].get("settable_per_extruder", True)
                   for definition in (self._extruders[0][1],
                                      self._definition) if key in definition)

    def _limit(self, key):
        """Return the extruder a setting is always taken from, or None."""
        formula = self._definition.get(key, {}).get("limit_to_extruder")
        if formula is None:
            return None
        number = int(float(self._evaluate(str(formula), None)))
        return number if 0 <= number < len(self._extruders) else None

    def get(self, key, extruder):
        """Return the value Cura sends to the engine; None for a heading."""
        resolve = self._definition.get(key, {}).get("resolve")
        if not self._per_extruder(key):
            extruder = None
        else:
            limited = self._limit(key)
            extruder = extruder if limited is None else limited
        cached = (key, extruder)
        if cached in self._cache:
            return self._cache[cached]
        if (extruder is None and resolve and key not in self._resolving
                and key not in self._global[0]):
            self._resolving.add(key)
            try:
                value = self._evaluate(str(resolve), None)
            finally:
                self._resolving.remove(key)
        else:
            value = self._own(key, extruder)
        if not self._resolving:
            self._cache[cached] = value
        return value

    def resolved(self, model):
        """Return every value, in the shape CuraEngine's -r option reads."""
        everything = {key: self.get(key, None) for key in self._definition}
        # As StartSliceJob.py: the engine heats up first unless the start
        # G-code already does.
        start = re.sub(r";.+?(\n|$)", "\n", everything["machine_start_gcode"])
        for prepend, setting in (("material_bed_temp_prepend", "bed"),
                                 ("material_print_temp_prepend", "print")):
            if re.search(rf"\{{material_{setting}_temperature", start):
                everything[prepend] = False
        limits = {key: self._limit(key) for key in self._definition}
        reply = {"global": everything, model: {"extruder_nr": 0},
                 "limit_to_extruder": {
                     key: f"extruder.{number}"
                     for key, number in limits.items() if number is not None}}
        for number, (_, definition) in enumerate(self._extruders):
            keys = self._definition.keys() | definition.keys()
            reply[f"extruder.{number}"] = {
                key: self.get(key, number) for key in keys
                if self._per_extruder(key)}
        return {group: {key: str(value) for key, value in values.items()}
                for group, values in reply.items()}


def _header(gcode):
    """Return the engine's comments at the top of a G-code file, by name."""
    with open(gcode, encoding="utf-8") as handle:
        return dict(re.findall(r"^;([A-Z ]+): *(.+)$", handle.read(2000),
                               flags=re.MULTILINE | re.IGNORECASE))


def _result(settings, gcode, density):
    """Return slice_stl's reply; SliceError if the print cannot be made."""
    header = _header(gcode)
    try:
        for axis, size in (("X", "machine_width"), ("Y", "machine_depth"),
                           ("Z", "machine_height")):
            low, high = (float(header[f"{end}{axis}"])
                         for end in ("MIN", "MAX"))
            if low > high:
                raise SliceError("nothing in the model can be printed")
            if low < 0 or high > settings.get(size, None):
                raise SliceError(f"the print does not fit the bed along "
                                 f"{axis}")
        # One length for each nozzle: "1.2m, 0m".
        metres = sum(float(length.strip().removesuffix("m"))
                     for length in header["Filament used"].split(","))
        seconds = int(header["TIME"])
    except (KeyError, ValueError) as error:
        raise SliceError(
            f"cannot read CuraEngine's G-code: {error}") from None
    radius = settings.get("material_diameter", 0) / 2
    return {"seconds": seconds, "metres": metres,
            "grams": metres * math.pi * radius ** 2 * density}


def slice_stl(stl, gcode, quality, material, changes):
    """Slice an STL, centred on 0,0 and resting on z 0, into a G-code file.

    Returns {"seconds", "metres", "grams"} for the print. Raises SliceError,
    leaving no G-code, for what Settings refuses, when the engine fails or
    takes too long, and when the print would leave the bed.
    """
    # The engine runs in another folder.
    stl, gcode = stl.resolve(), gcode.resolve()
    settings = Settings(quality, material, changes)
    density = _density(material)
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         encoding="utf-8") as resolved:
            json.dump(settings.resolved(str(stl)), resolved)
            resolved.flush()
            run = subprocess.run(
                [_CURA / "CuraEngine", "slice", f"-m{_ENGINE_THREADS}",
                 "-r", resolved.name, "-o", gcode],
                env={**os.environ, "LD_LIBRARY_PATH": str(_CURA)},
                cwd="/",  # It names its loader as lib64/..., from here.
                check=False, capture_output=True, text=True,
                timeout=_ENGINE_TIMEOUT)
        if run.returncode or not gcode.is_file():
            raise SliceError("CuraEngine failed: "
                             + (run.stderr or run.stdout)[-800:])
        return _result(settings, gcode, density)
    except subprocess.TimeoutExpired:
        gcode.unlink(missing_ok=True)
        raise SliceError(f"slicing took over {_ENGINE_TIMEOUT} s") from None
    except SliceError:
        gcode.unlink(missing_ok=True)
        raise
