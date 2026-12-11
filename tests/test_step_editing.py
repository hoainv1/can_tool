"""Add / remove / duplicate / move a step and a delay between steps (Edit dialog of a stage).

    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_step_editing -v

The dialog is driven through its real buttons and menus; the page tests use the public
``edit_stage`` / ``save_sequence`` / ``import_sequence`` methods and run the edited sequence on the
fake ECU, so a delay that is added in the dialog is proven to be waited for.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from typing import List, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.sequence import STEP_TYPES, Stage, Step, load_sequence, sequence_from_dict  # noqa: E402
from core.sequence_edit import (  # noqa: E402
    DEFAULT_DELAY_MS,
    describe_stage_edit,
    new_step,
    parse_steps,
    retarget_detail,
)
from tests.test_flash_engine import H, qapp  # noqa: E402
from tests.test_sequence_ui import ExecuteTests, SequenceUiCase, sequence_json  # noqa: E402
from ui.step_editor import _ADD_ORDER, StageEditDialog  # noqa: E402


def make_stage(*raw_steps: dict, detail: str = "") -> Stage:
    data = {"stages": [{"code": "Q1", "title": "Open session", "detail": detail, "steps": list(raw_steps)}]}
    return sequence_from_dict(data).stages[0]


REQ_1003 = {"type": "request", "pdu": "10 03", "expect": "50 03"}
REQ_22 = {"type": "request", "pdu": "22 F1 00", "expect": "62 F1 00"}


class NewStepTests(unittest.TestCase):
    def test_every_step_type_has_a_valid_default(self) -> None:
        for kind in STEP_TYPES:
            with self.subTest(kind=kind):
                step = new_step(kind)
                self.assertEqual(step.type, kind)
                steps, issues = parse_steps([step.to_dict()])
                self.assertEqual(issues, [])
                self.assertEqual(steps, (step,))

    def test_a_new_delay_waits_a_tenth_of_a_second(self) -> None:
        self.assertEqual(new_step("delay").ms, DEFAULT_DELAY_MS)
        self.assertEqual(DEFAULT_DELAY_MS, 100)

    def test_unknown_type_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            new_step("reboot")


class DescribeEditTests(unittest.TestCase):
    def test_added_and_removed_steps_are_named(self) -> None:
        old = make_stage(REQ_1003, REQ_22)
        added = make_stage(REQ_1003, {"type": "delay", "ms": 500}, REQ_22)
        self.assertEqual(describe_stage_edit(old, added), ["step 2 added: delay 500 ms"])
        self.assertEqual(describe_stage_edit(added, old), ["step 2 removed: delay 500 ms"])
        self.assertEqual(describe_stage_edit(old, make_stage(REQ_1003)), ["step 2 removed: request 22 F1 00"])

    def test_a_changed_value_is_still_described_per_field(self) -> None:
        old = make_stage(REQ_1003)
        new = make_stage({"type": "request", "pdu": "10 02", "expect": "50 02"})
        self.assertEqual(describe_stage_edit(old, new),
                         ["step 1 (request): pdu '10 03' -> '10 02'; expect '50 03' -> '50 02'"])

    def test_a_ready_made_detail_is_only_retargeted_while_the_steps_line_up(self) -> None:
        stage = make_stage(REQ_1003, detail="Diagnostic Session Control: 10 03")
        edited = parse_steps([{"type": "request", "pdu": "10 02", "expect": "50 02"}])[0]
        self.assertEqual(retarget_detail(stage, edited), "Diagnostic Session Control: 10 02")
        longer = edited + (new_step("delay"),)                      # a step was added: leave the text alone
        self.assertEqual(retarget_detail(stage, longer), "Diagnostic Session Control: 10 03")


class DialogTests(unittest.TestCase):
    def setUp(self) -> None:
        qapp()
        self.stage = make_stage(REQ_1003, REQ_22)
        self.dlg = StageEditDialog(self.stage, self.stage)
        self.addCleanup(self.dlg.deleteLater)

    def types(self) -> List[str]:
        return [e.step.type for e in self.dlg.editors]

    def values(self) -> List[Tuple[str, str]]:
        return [(s.type, s.pdu or str(s.ms)) for s in self.dlg.result_steps()]

    def menu_pick(self, button, kind: str) -> None:
        """Choose the entry of step type ``kind`` in an "Add" button's menu, as a user would."""
        actions = button.menu().actions()
        self.assertEqual(len(actions), len(_ADD_ORDER))
        actions[_ADD_ORDER.index(kind)].trigger()

    def test_the_dialog_starts_as_before(self) -> None:
        self.assertEqual(self.values(), [("request", "10 03"), ("request", "22 F1 00")])
        self.assertTrue(self.dlg.ok_button.isEnabled())
        self.assertEqual([e.title() for e in self.dlg.editors], ["1.  Request", "2.  Request"])
        self.assertFalse(self.dlg.editors[0].up_btn.isEnabled())
        self.assertTrue(self.dlg.editors[0].down_btn.isEnabled())
        self.assertTrue(self.dlg.editors[1].up_btn.isEnabled())
        self.assertFalse(self.dlg.editors[1].down_btn.isEnabled())

    def test_a_long_step_label_does_not_make_the_step_box_wider(self) -> None:
        """The box must fit the dialog: its heading wraps, so the (long) label of a step never sets the width
        (a QGroupBox title does - that pushed "+ Add after / Duplicate / Remove" out of the dialog)."""
        label = "Pre-Programming 1/4 - Diagnostic Session Control - Extended Diagnostic Session " * 2
        self.assertLessEqual(len(label), 200)
        long_stage = make_stage(dict(REQ_1003, label=label))
        long_dlg = StageEditDialog(long_stage, long_stage)
        self.addCleanup(long_dlg.deleteLater)
        short_width = self.dlg.editors[0].minimumSizeHint().width()
        long_width = long_dlg.editors[0].minimumSizeHint().width()
        self.assertEqual(long_width, short_width)
        self.assertTrue(long_dlg.editors[0].title().endswith(label))          # ... and the label is still shown
        self.assertLessEqual(long_dlg._scroll.widget().minimumSizeHint().width(),
                             self.dlg._scroll.widget().minimumSizeHint().width())

    def test_a_delay_between_two_steps(self) -> None:
        self.menu_pick(self.dlg.editors[0].add_btn, "delay")            # "+ Add after" of step 1
        self.assertEqual(self.types(), ["request", "delay", "request"])
        delay = self.dlg.editors[1]
        self.assertEqual(delay.fields["ms"].value(), DEFAULT_DELAY_MS)
        delay.fields["ms"].setValue(750)
        self.assertEqual(self.values(), [("request", "10 03"), ("delay", "750"), ("request", "22 F1 00")])
        self.assertEqual([e.title() for e in self.dlg.editors], ["1.  Request", "2.  Delay", "3.  Request"])
        self.assertTrue(self.dlg.ok_button.isEnabled())

    def test_zero_milliseconds_is_a_valid_delay_and_the_limit_is_ten_minutes(self) -> None:
        self.menu_pick(self.dlg.editors[0].add_btn, "delay")
        spin = self.dlg.editors[1].fields["ms"]
        spin.setValue(0)
        self.assertEqual(self.dlg.result_steps()[1].ms, 0)
        spin.setValue(10 ** 9)
        self.assertEqual(self.dlg.result_steps()[1].ms, 600000)

    def test_add_any_step_type_after_a_step(self) -> None:
        for kind in STEP_TYPES:
            with self.subTest(kind=kind):
                before = len(self.dlg.editors)
                self.menu_pick(self.dlg.editors[0].add_btn, kind)
                self.assertEqual(len(self.dlg.editors), before + 1)
                self.assertEqual(self.dlg.editors[1].step.type, kind)
                self.assertTrue(self.dlg.ok_button.isEnabled(), self.dlg.issues())
                self.dlg.editors[1].remove_btn.click()

    def test_add_step_appends_at_the_end(self) -> None:
        self.menu_pick(self.dlg.add_button, "delay")
        self.assertEqual(self.types(), ["request", "request", "delay"])
        self.assertEqual(self.dlg.editors[2].title(), "3.  Delay")
        self.assertTrue(self.dlg.editors[1].down_btn.isEnabled())       # no longer the last one

    def test_duplicate_copies_the_values_typed_so_far(self) -> None:
        first = self.dlg.editors[0]
        first.fields["pdu"].setText("10 02")                            # not applied anywhere yet
        first.dup_btn.click()
        self.assertEqual(self.values(), [("request", "10 02"), ("request", "10 02"), ("request", "22 F1 00")])
        self.assertEqual(self.dlg.result_steps()[1].expect, "50 02")     # the response followed the request
        self.dlg.editors[1].fields["pdu"].setText("10 01")               # the copy is independent
        self.assertEqual(self.values()[0], ("request", "10 02"))
        self.assertEqual(self.values()[1], ("request", "10 01"))

    def test_remove_a_step_and_renumber(self) -> None:
        self.dlg.editors[0].remove_btn.click()
        self.assertEqual(self.values(), [("request", "22 F1 00")])
        self.assertEqual([e.title() for e in self.dlg.editors], ["1.  Request"])
        only = self.dlg.editors[0]
        self.assertFalse(only.up_btn.isEnabled() or only.down_btn.isEnabled())

    def test_a_stage_may_lose_all_its_steps_and_get_new_ones(self) -> None:
        for _ in range(2):
            self.dlg.editors[0].remove_btn.click()
        self.assertEqual(self.dlg.editors, [])
        self.assertEqual(self.dlg.result_steps(), ())
        self.assertTrue(self.dlg.ok_button.isEnabled())                  # an empty stage is valid
        self.assertFalse(self.dlg._empty.isHidden())
        self.menu_pick(self.dlg.add_button, "request")
        self.assertEqual(self.values(), [("request", "3E 00")])
        self.assertTrue(self.dlg._empty.isHidden())

    def test_move_up_and_down(self) -> None:
        self.dlg.editors[0].down_btn.click()
        self.assertEqual(self.values(), [("request", "22 F1 00"), ("request", "10 03")])
        self.assertEqual([e.index for e in self.dlg.editors], [0, 1])
        self.assertFalse(self.dlg.editors[0].up_btn.isEnabled())
        self.dlg.editors[1].up_btn.click()                               # ... and back
        self.assertEqual(self.values(), [("request", "10 03"), ("request", "22 F1 00")])

    def test_a_moved_step_keeps_what_was_typed_into_it(self) -> None:
        self.dlg.editors[1].fields["pdu"].setText("22 F1 90")
        self.dlg.editors[1].up_btn.click()
        self.assertEqual(self.values()[0], ("request", "22 F1 90"))

    def test_an_invalid_step_blocks_ok_and_is_reported_on_the_right_box_after_a_move(self) -> None:
        self.dlg.editors[1].fields["pdu"].setText("ZZ")
        self.assertFalse(self.dlg.ok_button.isEnabled())
        self.assertEqual([i.step for i in self.dlg.issues()], [1])
        self.dlg.editors[1].up_btn.click()                               # the bad step is step 1 now
        self.assertFalse(self.dlg.ok_button.isEnabled())
        self.assertEqual([i.step for i in self.dlg.issues()], [0])
        self.dlg.editors[0].remove_btn.click()                           # removing it fixes the stage
        self.assertTrue(self.dlg.ok_button.isEnabled())

    def test_a_duplicate_of_an_invalid_step_falls_back_to_the_original_step(self) -> None:
        self.dlg.editors[0].fields["pdu"].setText("ZZ")
        self.dlg.editors[0].dup_btn.click()
        self.assertEqual(len(self.dlg.editors), 3)
        self.assertEqual(self.dlg.editors[1].fields["pdu"].text(), "10 03")

    def test_restore_original_brings_back_removed_and_added_steps(self) -> None:
        self.menu_pick(self.dlg.editors[0].add_btn, "delay")            # request, delay, request
        self.dlg.editors[0].remove_btn.click()                          # delay, request
        self.dlg.editors[1].fields["pdu"].setText("1")                  # ... and an invalid value
        self.assertEqual(self.types(), ["delay", "request"])
        self.assertFalse(self.dlg.ok_button.isEnabled())
        self.dlg.restore_button.click()
        self.assertTrue(self.dlg.ok_button.isEnabled())
        self.assertEqual(self.values(), [("request", "10 03"), ("request", "22 F1 00")])
        self.assertEqual(self.dlg.result_steps(), self.stage.steps)
        self.assertEqual([e.title() for e in self.dlg.editors], ["1.  Request", "2.  Request"])

    def test_cancel_changes_nothing(self) -> None:
        self.menu_pick(self.dlg.editors[0].add_btn, "delay")
        self.dlg.reject()
        self.assertEqual(self.stage.steps, make_stage(REQ_1003, REQ_22).steps)    # the stage itself is untouched

    def test_a_stage_without_steps_opens_and_can_be_filled(self) -> None:
        empty = make_stage()
        dlg = StageEditDialog(empty, empty)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.editors, [])
        self.assertTrue(dlg.ok_button.isEnabled())
        dlg._append("delay")
        self.assertEqual([s.type for s in dlg.result_steps()], ["delay"])


class BuiltInFlowTests(unittest.TestCase):
    """Every stage of the real H-OTA flow (downloads, security access, conditions ...) can be restructured."""

    def test_every_built_in_stage_survives_every_structural_edit(self) -> None:
        from core.flash_engine import DEFAULT_SEQUENCE
        qapp()
        for stage in DEFAULT_SEQUENCE.stages:
            with self.subTest(stage=stage.code):
                dlg = StageEditDialog(stage, stage, images={"app": ("0x10020000", "1024")})
                self.addCleanup(dlg.deleteLater)
                self.assertEqual(dlg.result_steps(), stage.steps)           # untouched: exactly as it was
                n = len(stage.steps)
                dlg._append("delay")                                         # a delay at the end
                self.assertEqual(len(dlg.editors), n + 1)
                if n:
                    dlg.editors[0].dup_btn.click()                           # duplicate the first step
                    dlg.editors[0].down_btn.click()
                    dlg.editors[1].up_btn.click()
                    self.assertEqual(len(dlg.editors), n + 2)
                self.assertTrue(dlg.ok_button.isEnabled(), dlg.issues())
                self.assertEqual([e.index for e in dlg.editors], list(range(len(dlg.editors))))
                for editor in list(dlg.editors):
                    editor.remove_btn.click()                                # ... and remove everything again
                self.assertEqual(dlg.result_steps(), ())
                dlg.restore_button.click()
                self.assertEqual(dlg.result_steps(), stage.steps)


class PageEditTests(SequenceUiCase):
    """The page applies a changed list of steps like any other edit."""

    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))

    def stage_steps(self, index: int = 0):
        return self.page.sequence.stages[index].steps

    def test_a_longer_stage_replaces_the_old_one_and_marks_the_box_edited(self) -> None:
        steps = self.stage_steps() + (new_step("delay"),) + self.stage_steps()
        self.assertTrue(self.page.edit_stage(0, steps))
        self.assertEqual([s.type for s in self.stage_steps()], ["request", "delay", "request"])
        self.assertEqual(self.page._edited_codes(), ["Q1"])
        self.assertTrue(self.page._flow.cards[0].edited)
        self.assertEqual(len(self.page.sequence.stages), 3)              # the other stages are untouched
        self.assertTrue(any("step 2 added: delay 100 ms" in line for line in self.logs), self.logs)

    def test_removing_every_step_of_a_stage_is_allowed(self) -> None:
        self.assertTrue(self.page.edit_stage(1, ()))
        self.assertEqual(self.stage_steps(1), ())
        self.assertTrue(any("removed" in line for line in self.logs), self.logs)

    def test_undoing_the_structure_change_gives_the_original_sequence_back(self) -> None:
        original = self.stage_steps()
        self.page.edit_stage(0, original + (new_step("delay"),))
        self.assertEqual(self.page._edited_codes(), ["Q1"])
        self.page.edit_stage(0, original)
        self.assertEqual(self.page._edited_codes(), [])
        self.assertIs(self.page.sequence, self.page._base_sequence)

    def test_saved_and_imported_again_the_edited_sequence_is_identical(self) -> None:
        extra = new_step("delay")
        self.page.edit_stage(0, self.stage_steps() + (extra,) + self.stage_steps())
        edited = self.page.sequence
        path = os.path.join(self.tmp.name, "edited.json")
        self.assertTrue(self.page.save_sequence(path))
        self.assertEqual(load_sequence(path).stages, edited.stages)
        self.assertTrue(self.page.import_sequence(path))
        self.assertEqual([s.type for s in self.stage_steps()], ["request", "delay", "request"])


class RunEditedStageTests(ExecuteTests):
    """What the dialog produces really runs: the duplicated request is sent twice, the delay is waited for."""

    def test_delay_between_two_requests_is_waited_for(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        first = self.page.sequence.stages[0].steps
        self.assertTrue(self.page.edit_stage(0, first + (new_step_delay(400),) + first))   # 10 03, wait, 10 03
        started = time.monotonic()
        ok, msg = self.run_page()
        elapsed = time.monotonic() - started
        self.assertTrue(ok, msg)
        self.assertEqual(self.panel.phys, [H("10 03"), H("10 03"), H("22 F1 00")])
        self.assertGreaterEqual(elapsed, 0.4, f"the 400 ms delay was not waited for ({elapsed:.3f} s)")
        self.assertEqual([self.page.stage_state(i) for i in range(3)], ["done"] * 3)

    def test_a_removed_step_is_not_sent(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertTrue(self.page.edit_stage(1, ()))                     # "Read id" has no steps any more
        ok, msg = self.run_page()
        self.assertTrue(ok, msg)
        self.assertEqual(self.panel.phys, [H("10 03")])


def new_step_delay(ms: int) -> Step:
    step = new_step("delay")
    return Step(**{**step.__dict__, "ms": ms})


def load_tests(loader, tests, pattern):                  # noqa: ARG001 (unittest protocol)
    """Do not collect the ExecuteTests that RunEditedStageTests inherits (they run in test_sequence_ui)."""
    suite = unittest.TestSuite()
    for case in (NewStepTests, DescribeEditTests, DialogTests, BuiltInFlowTests, PageEditTests):
        suite.addTests(loader.loadTestsFromTestCase(case))
    for name in ("test_delay_between_two_requests_is_waited_for", "test_a_removed_step_is_not_sent"):
        suite.addTest(RunEditedStageTests(name))
    return suite


if __name__ == "__main__":
    unittest.main()
