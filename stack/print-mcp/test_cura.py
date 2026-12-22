"""Tests for cura.py on a small Cura made here; the engine is a stand-in.

Run from this directory: python3 -m unittest test_cura
"""

# The tests build Cura's folders where the module looks for them.
# pylint: disable=protected-access

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cura

_MATERIAL = """<fdmmaterial xmlns="http://www.ultimaker.com/material">
<properties><density>1.25</density></properties>
<settings><setting key="heated bed temperature">80</setting>
<setting key="print temperature">{temperature}</setting>
<setting key="break speed">25</setting></settings></fdmmaterial>"""

_BED = "material_bed_temperature"
_SETTINGS = {
    "group": {"type": "category", "children": {
        "machine_width": {"type": "float", "default_value": 300,
                          "settable_per_extruder": False},
        "machine_depth": {"type": "float", "default_value": 200,
                          "settable_per_extruder": False},
        "machine_height": {"type": "float", "default_value": 100,
                           "settable_per_extruder": False},
        "machine_start_gcode": {
            "type": "str", "settable_per_extruder": False,
            "default_value": "M140 S{material_bed_temperature} ; go\n"
                             "; {material_print_temperature}\n"},
        "material_bed_temp_prepend": {"type": "bool", "default_value": True,
                                      "settable_per_extruder": False},
        "material_print_temp_prepend": {
            "type": "bool", "default_value": True,
            "settable_per_extruder": False},
        "layer_height": {"type": "float", "default_value": 0.1,
                         "settable_per_extruder": False},
        "material_diameter": {"type": "float", "default_value": 2.85},
        "default_material_print_temperature": {"type": "float",
                                               "default_value": 1},
        "default_material_bed_temperature": {
            "type": "float", "default_value": 60,
            "settable_per_extruder": False,
            "resolve": "max(extruderValues("
                       "'default_material_bed_temperature'))"},
        _BED: {"type": "float", "default_value": 60,
               "value": "default_material_bed_temperature",
               "settable_per_extruder": False,
               "resolve": f"max(extruderValues('{_BED}'))"},
        "wall": {"type": "float", "default_value": 1,
                 "value": "layer_height * 3"},
        "loop": {"type": "float", "default_value": 3,
                 "settable_per_extruder": False, "resolve": "loop + 1"},
        "broken": {"type": "float", "default_value": 5,
                   "value": "1 / (layer_height - layer_height)"},
        "support_enable": {"type": "bool", "default_value": False},
        "count": {"type": "int", "default_value": 1, "value": 2},
        "pattern": {"type": "enum", "default_value": "grid"},
        "others": {"type": "float", "default_value": 0,
                   "value": "extruderValue(-1, 'count') * 1000"
                            " + extruderValue(1, 'count') * 100"
                            " + resolveOrValue('loop') * 10"
                            " + int(defaultExtruderPosition())"
                            " + int(anyExtruderWithMaterial('x'))"
                            " + int(anyExtruderNrWithOrDefault('x'))"},
        "none": {"type": "float", "default_value": 7,
                 "limit_to_extruder": "-1"},
        "first": {"type": "float", "default_value": 1,
                  "resolve": "second + 1"},
        "second": {"type": "float", "default_value": 0,
                   "value": "first * 10"},
        "machine_sum": {"type": "float", "settable_per_extruder": False,
                        "value": "sum(item for item in [count])"},
        "unknown": {"type": "float", "default_value": 1,
                    "value": "nothing or 5"},
        "far": {"type": "float", "default_value": 7,
                "limit_to_extruder": "2"},
        "support_nr": {"type": "extruder", "default_value": "0",
                       "settable_per_extruder": False},
        "support_speed": {"type": "float", "default_value": 50,
                          "limit_to_extruder": "support_nr"},
    }}}


def _profile(path, general, metadata=None, **sections):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for name, values in {"general": general, "metadata": metadata or {},
                         **sections}.items():
        lines += [f"[{name}]", *(f"{key} = {value}"
                                 for key, value in values.items())]
    path.write_text("\n".join(lines), encoding="utf-8")


class CuraTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        shared, mine = self.root / "shared", self.root / "mine/5.14"
        patcher = mock.patch.multiple(cura, _CURA=self.root,
                                      _RESOURCES=shared, _DATA=mine.parent)
        patcher.start()
        self.addCleanup(patcher.stop)
        for path, data in (
                (shared / "definitions/base.def.json",
                 {"settings": _SETTINGS}),
                (mine / "definitions/i-fast.def.json",
                 {"inherits": "base",
                  "overrides": {"machine_width": {"default_value": 330}}}),
                (shared / "extruders/nozzle.def.json",
                 {"settings": {"extruder_nr": {"type": "extruder",
                                               "default_value": 0},
                               "after": {"type": "float",
                                         "value": "extruder_nr * 2"}}})):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data), encoding="utf-8")
        self.version = self.root / "cura/CuraVersion.py"
        self.version.parent.mkdir()
        self.version.write_text('CuraVersionFull = "9.9"\n'
                                'CuraVersion = "5.14.1"\n', encoding="utf-8")
        (shared / "materials").mkdir()
        for name, temperature in (("pla", 200), ("petg", 240)):
            (shared / f"materials/generic_{name}_175.xml.fdm_material"
             ).write_text(_MATERIAL.format(temperature=temperature))
        _profile(mine / "machine_instances/a.global.cfg",
                 {"name": "i-fast Single", "id": "i-fast #2"},
                 containers={"7": "i-fast"})
        for name in ("0", "b"):
            _profile(mine / f"machine_instances/{name}.global.cfg",
                     {"name": "Other", "id": "other"}, containers={"7": "no"})
        for number, machine in ((0, "i-fast #2"), (1, "i-fast #2"),
                                (2, "other")):
            _profile(mine / f"extruders/{number}.extruder.cfg",
                     {"id": f"n #{number}"},
                     {"machine": machine, "position": number},
                     containers={"7": "nozzle"})
        quality = mine / "quality/i-fast"
        _profile(quality / "f.inst.cfg", {
            "name": "Fine", "definition": "i-fast"},
                 values={"layer_height": 0.2})
        for name in ("pla", "petg"):
            _profile(quality / f"{name}.inst.cfg",
                     {"name": "Fine", "definition": "i-fast"},
                     {"material": f"generic_{name}"}, values={})
        _profile(quality / "x_08.inst.cfg",
                 {"name": "Fine", "definition": "i-fast"},
                 {"material": "generic_pla"}, values={"wall": 9})
        self.user = mine / "user"

    def test_formula_uses_the_quality_and_the_users_change_wins(self):
        self.assertAlmostEqual(
            cura.Settings("fine", "pla", {}).get("wall", 0), 0.6)
        _profile(self.user / "n+%230_user.inst.cfg", {
            }, values={"wall": "=1+1"})
        self.assertEqual(cura.Settings("fine", "pla", {}).get("wall", 0), 2)

    def test_a_change_for_this_slice_wins_over_the_users(self):
        _profile(self.user / "n+%230_user.inst.cfg", {}, values={
            "support_enable": "True"})
        settings = cura.Settings("fine", "pla", {})
        self.assertIs(settings.get("support_enable", 0), True)
        settings = cura.Settings("fine", "pla", {"support_enable": "False"})
        self.assertIs(settings.get("support_enable", 0), False)

    def test_the_materials_temperatures_reach_the_nozzle_and_the_bed(self):
        settings = cura.Settings("fine", "petg", {})
        self.assertEqual(
            settings.get("default_material_print_temperature", 0), 240)
        self.assertEqual(settings.get(_BED, None), 80)

    def test_the_users_own_bed_temperature_wins_over_the_materials(self):
        _profile(self.user / "i-fast+%232_user.inst.cfg", {}, values={_BED: 70})
        self.assertEqual(cura.Settings("fine", "pla", {}).get(_BED, None), 70)
        settings = cura.Settings("fine", "pla", {_BED: "75"})
        self.assertEqual(settings.get(_BED, None), 75)

    def test_a_printers_setting_is_not_taken_from_an_extruder(self):
        _profile(self.user / "n+%230_user.inst.cfg", {}, values={
            "machine_width": 5})
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(settings.get("machine_width", 0), 330)

    def test_a_resolve_may_name_its_setting_and_yields_to_the_user(self):
        self.assertEqual(cura.Settings("fine", "pla", {}).get("loop", None), 4)
        _profile(self.user / "i-fast+%232_user.inst.cfg", {
            }, values={"loop": 9})
        self.assertEqual(cura.Settings("fine", "pla", {}).get("loop", None), 9)

    def test_a_limited_setting_comes_from_its_extruder(self):
        _profile(self.user / "n+%230_user.inst.cfg", {},
                 values={"support_speed": 20})
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(settings.get("support_speed", 1), 20)
        self.assertEqual(settings.resolved("m")["limit_to_extruder"],
                         {"support_speed": "extruder.0"})

    def test_a_formula_that_fails_is_zero_as_in_cura(self):
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(settings.get("broken", 0), 0)
        self.assertEqual(settings.get("unknown", 0), 0)

    def test_resolved_splits_settings_and_stops_a_second_heating(self):
        resolved = cura.Settings("fine", "pla", {}).resolved("part.stl")
        self.assertEqual(resolved["part.stl"], {"extruder_nr": "0"})
        self.assertEqual(resolved["global"]["machine_width"], "330")
        self.assertNotIn("machine_width", resolved["extruder.0"])
        self.assertIn("wall", resolved["extruder.1"])
        self.assertNotIn("extruder.2", resolved)
        # The start G-code heats the bed; the nozzle only in a comment.
        self.assertEqual(resolved["global"]["material_bed_temp_prepend"],
                         "False")
        self.assertEqual(resolved["global"]["material_print_temp_prepend"],
                         "True")

    def test_unknown_names_are_errors_that_list_what_there_is(self):
        for quality, material, changes, message in (
                ("fine", "wood", {}, r"fine \(petg, pla\)"),
                ("best", "pla", {}, "no best profile"),
                ("fine", "pla", {"nope": "1"}, "no setting named nope"),
                ("fine", "pla", {"wall": "=1"}, "wall cannot be '=1'"),
                ("fine", "pla", {"wall": "x"}, "wall cannot be 'x'"),
                ("fine", "pla", {"wall": 0.2}, "wall cannot be 0.2"),
                ("fine", "pla", {"wall": "nan"}, "wall cannot be 'nan'"),
                ("fine", "pla", {"count": "inf"}, "count cannot be 'inf'"),
                ("fine", "pla", {"pattern": "=1"}, "pattern cannot be '=1'"),
                ("fine", "pla", {"support_enable": "yes"},
                 "support_enable cannot be 'yes'")):
            with self.subTest(message), self.assertRaisesRegex(
                    cura.SliceError, message):
                cura.Settings(quality, material, changes)

    def test_values_keep_their_settings_types(self):
        _profile(self.user / "n+%230_user.inst.cfg", {}, values={
            "count": "3.0", "pattern": "lines"})
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(str(settings.get("count", 0)), "3")
        self.assertEqual(settings.get("pattern", 0), "lines")

    def test_curas_functions_work_in_formulas(self):
        _profile(self.user / "n+%230_user.inst.cfg", {}, values={"count": 3})
        settings = cura.Settings("fine", "pla", {})
        # Its own names are not settings: 2, the printer's count.
        self.assertEqual(settings.get("machine_sum", None), 2)
        # 3 for the first nozzle, the definition's 2 for the second, loop 4.
        self.assertEqual(settings.get("others", 0), 3240)

    def test_a_limit_to_an_extruder_there_is_not_is_ignored(self):
        _profile(self.user / "n+%231_user.inst.cfg", {}, values={"none": 5})
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(settings.get("far", 1), 7)
        self.assertEqual([settings.get("none", 0), settings.get("none", 1)],
                         [7, 5])

    def test_a_setting_only_extruders_have_can_be_changed_and_used(self):
        _profile(self.user / "n+%231_user.inst.cfg", {}, values={
            "extruder_nr": "1"})
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual([settings.get("after", 0), settings.get("after", 1)],
                         [0, 2])

    def test_only_the_printers_own_value_is_resolved(self):
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual(settings.get("first", 0), 1)
        self.assertEqual(settings.get("first", None), 11)
        # Not the 10 it was while first was being worked out.
        self.assertEqual(settings.get("second", None), 110)

    def test_another_series_profiles_are_not_used(self):
        for text, message in (('CuraVersion = "5.15.0"', "5.15 has no prof"),
                              ("", "which Cura")):
            self.version.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(cura.SliceError, message):
                cura.Settings("fine", "pla", {})

    def test_a_value_is_worked_out_once(self):
        settings = cura.Settings("fine", "pla", {})
        settings.get("second", None)
        with mock.patch.object(settings, "_own") as own:
            self.assertEqual(settings.get("second", None), 110)
        own.assert_not_called()

    def test_a_formula_gets_none_of_pythons_own_names(self):
        self.assertEqual([name for name in cura._FUNCTIONS
                          if name.startswith("_")], [])

    def test_a_printers_setting_is_resolved_once_for_every_extruder(self):
        settings = cura.Settings("fine", "pla", {})
        self.assertEqual([settings.get("loop", None), settings.get("loop", 0)],
                         [4, 4])

    def test_a_plain_text_change_is_taken(self):
        settings = cura.Settings("fine", "pla", {"pattern": "lines"})
        self.assertEqual(settings.get("pattern", 0), "lines")

    def test_only_a_materials_settings_for_cura_are_taken(self):
        self.assertNotIn(None, cura._material("generic_pla"))

    def test_a_profile_may_change_nothing(self):
        path = self.user / "n+%230_user.inst.cfg"
        path.parent.mkdir()
        path.write_text("[general]\nversion = 4\n", encoding="utf-8")
        self.assertEqual(cura.Settings("fine", "pla", {}).get("count", 0), 2)

    def test_what_cura_lacks_is_an_error(self):
        mine = self.root / "mine/5.14"
        for path, message in (
                (self.root / "shared/materials/generic_pla_175.xml"
                 ".fdm_material", "no 1.75 mm material named generic_pla"),
                (self.version, "cannot tell which Cura"),
                (mine / "extruders", "has no extruders"),
                (mine / "definitions/i-fast.def.json",
                 "no definition named i-fast"),
                (mine / "machine_instances", "no printer named")):
            hidden = path.rename(self.root / "hidden")
            with self.subTest(message), self.assertRaisesRegex(
                    cura.SliceError, message):
                cura.Settings("fine", "pla", {})
            hidden.rename(path)

    def _slice(self, script):
        """Return a G-code path and a slice to it by an engine that is script.

        The engine checks how it is started, as the real one needs.
        """
        engine = self.root / "CuraEngine"
        engine.write_text(
            "#!/bin/sh\n[ $PWD = / ] && [ $2 = -m16 ] || exit 9\n"
            "for last; do :; done\n"
            f"grep -q '\"{self.root}/m.stl\"' $4 || exit 8\n" + script)
        engine.chmod(0o755)
        gcode = self.root / "part.gcode"
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        return gcode, lambda: cura.slice_stl(
            Path("m.stl"), Path("part.gcode"), "fine", "pla", {})

    @staticmethod
    def _header(low=10, high=330, used="2.5m, 0m"):
        return (f"printf ';TIME:90\\n;Filament used: {used}\\n;MINX:{low}\\n"
                f";MINY:10\\n;MINZ:0.3\\n;MAXX:{high}\\n;MAXY:20\\n"
                ";MAXZ:30\\n' > $last")

    def test_slice_reports_time_and_filament(self):
        # The part may touch either edge of the bed.
        for low, used, metres in ((0, "2.5m, 0m", 2.5), (330, "2.5m", 2.5),
                                  (10, "2m, 0.5m", 2.5)):
            gcode, run = self._slice(self._header(low=low, used=used))
            result = run()
            self.assertEqual((result["seconds"], result["metres"]),
                             (90, metres))
            self.assertAlmostEqual(result["grams"], 7.52, 2)
            self.assertTrue(gcode.is_file())

    def test_a_failed_slice_says_why_and_leaves_no_gcode(self):
        for script, message in (
                (self._header(high=330.5), "fit the bed along X"),
                (self._header(low=-0.5), "fit the bed along X"),
                (self._header(low=200, high=100), "nothing in the model"),
                ("echo ';TIME:1' > $last", "cannot read .*MINX"),
                (self._header(used="much"), "cannot read .*much"),
                ("echo bad mesh >&2; : > $last; exit 3", "failed: bad mesh"),
                ("echo no output", "failed: no output")):
            gcode, run = self._slice(script)
            with self.subTest(message), self.assertRaisesRegex(
                    cura.SliceError, message):
                run()
            self.assertFalse(gcode.exists())

    def test_a_slice_that_takes_too_long_is_ended(self):
        gcode, run = self._slice(": > $last; exec sleep 5")
        with mock.patch.object(cura, "_ENGINE_TIMEOUT", 0.3):
            with self.assertRaisesRegex(cura.SliceError, "over 0.3 s"):
                run()
        self.assertFalse(gcode.exists())


if __name__ == "__main__":
    unittest.main()
