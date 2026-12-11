"""Right-click in the flow of the Software Download page: add, duplicate and remove a step (box) of the flow.

    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_flow_boxes -v

``core.sequence_edit`` (the model), ``StageEditDialog`` in its "add a step" mode and the page's menu /
``add_stage`` / ``duplicate_stage`` / ``remove_stage`` methods.  A right click is sent as a real
``QContextMenuEvent`` to the widgets under the pointer; the popup menu itself is never executed (it would
block the test), the menu is inspected through ``page._flow_menu``.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from typing import List
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt5.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PyQt5.QtGui import QContextMenuEvent, QMouseEvent  # noqa: E402
from PyQt5.QtWidgets import QApplication, QInputDialog, QLabel, QMenu, QMessageBox, QToolButton  # noqa: E402

from core.sequence import MAX_STAGES, FlashSequence, Stage, load_sequence, sequence_from_dict  # noqa: E402
from core.sequence_edit import (  # noqa: E402
    added_stage_codes,
    check_identity,
    duplicate_stage,
    edited_stage_codes,
    insert_stage,
    new_delay_stage,
    new_step,
    remove_stage,
    removed_stage_codes,
    suggest_stage_code,
)
from tests.test_flash_engine import H, qapp  # noqa: E402
from tests.test_sequence_ui import ExecuteTests, SequenceUiCase, sequence_json  # noqa: E402
from ui.step_editor import StageEditDialog  # noqa: E402


def box(code: str = "S1", title: str = "Read version", pdu: str = "22 F1 89") -> Stage:
    data = {"stages": [{"code": code, "title": title,
                        "steps": [{"type": "request", "pdu": pdu, "expect": "62 F1 89"}]}]}
    return sequence_from_dict(data).stages[0]


def raw_box(code: str, title: str) -> Stage:
    """A stage that is NOT checked (the validator would refuse its code / title), to try the refusals."""
    return Stage(code, title, box().steps)


def three_boxes() -> FlashSequence:
    return sequence_from_dict(sequence_json())


def header_text(dialog: StageEditDialog) -> str:
    return next(label.text() for label in dialog.findChildren(QLabel) if "Add a step to the flow" in label.text())


class ModelTests(unittest.TestCase):
    def test_a_box_can_be_inserted_first_in_the_middle_and_last(self) -> None:
        seq = three_boxes()
        for index, expected in ((0, ["S1", "Q1", "Q2", "Q3"]), (2, ["Q1", "Q2", "S1", "Q3"]),
                                (3, ["Q1", "Q2", "Q3", "S1"])):
            with self.subTest(index=index):
                self.assertEqual(list(insert_stage(seq, index, box()).codes), expected)
        self.assertEqual(seq.codes, ("Q1", "Q2", "Q3"))                  # the original is untouched

    def test_the_result_is_named_edited_and_removing_the_box_again_gives_the_base_back(self) -> None:
        base = three_boxes()
        added = insert_stage(base, 1, box(), base)
        self.assertEqual(added.name, "UI test sequence (edited)")
        self.assertIs(remove_stage(added, 1, base), base)

    def test_an_inserted_box_survives_save_and_import(self) -> None:
        added = insert_stage(three_boxes(), 1, box(title="Read software version"))
        again = sequence_from_dict(added.to_dict())
        self.assertEqual(again.stages, added.stages)
        self.assertEqual(again.codes, ("Q1", "S1", "Q2", "Q3"))

    def test_what_import_would_refuse_is_refused(self) -> None:
        seq = three_boxes()
        for stage in (box(code="Q2"),                      # a code another box has
                      raw_box("", "t"), raw_box("TOO_LONG_9", "t"),
                      raw_box("S1", ""), raw_box("S1", "x" * 61)):
            with self.subTest(code=stage.code, title=stage.title[:10]):
                with self.assertRaises(ValueError):
                    insert_stage(seq, 0, stage)
        with self.assertRaises(ValueError):
            insert_stage(seq, 0, Stage("S1", "ok", (), detail="d" * 301))
        with self.assertRaises(IndexError):
            insert_stage(seq, 4, box())
        with self.assertRaises(IndexError):
            insert_stage(seq, -1, box())

    def test_the_number_of_boxes_is_limited_like_import(self) -> None:
        full = FlashSequence("full", tuple(Stage(f"B{i}", "b", ()) for i in range(MAX_STAGES)))
        with self.assertRaises(ValueError):
            insert_stage(full, 0, box())

    def test_check_identity_uses_the_import_rules(self) -> None:
        self.assertEqual(check_identity("S1", "Name", "text", taken=("Q1",)), [])
        fields = [i.field for i in check_identity("", "", "d" * 301)]
        self.assertEqual(fields, ["code", "title", "detail"])
        self.assertEqual([i.field for i in check_identity("Q1", "x", taken=("Q1",))], ["code"])

    def test_suggested_codes_are_unused(self) -> None:
        seq = three_boxes()
        self.assertEqual(suggest_stage_code(seq), "S1")
        with_s1 = insert_stage(seq, 0, box("S1"))
        self.assertEqual(suggest_stage_code(with_s1), "S2")
        self.assertEqual(suggest_stage_code(insert_stage(with_s1, 0, box("S2", "b"))), "S3")

    def test_a_delay_box_only_waits(self) -> None:
        seq = three_boxes()
        stage = new_delay_stage(seq, 750)
        self.assertEqual((stage.code, stage.title), ("S1", "Delay"))
        self.assertEqual([(s.type, s.ms) for s in stage.steps], [("delay", 750)])
        self.assertEqual(new_delay_stage(seq, 0).steps[0].ms, 0)
        self.assertEqual(new_delay_stage(seq, 600000).steps[0].ms, 600000)
        added = insert_stage(seq, 1, stage)
        self.assertEqual(sequence_from_dict(added.to_dict()).stages, added.stages)
        self.assertEqual(new_delay_stage(added, 5).code, "S2")                # the code is never one in use

    def test_an_impossible_delay_is_refused(self) -> None:
        for ms in (-1, 600001, "soon", None, 1.5):
            with self.subTest(ms=ms):
                with self.assertRaises(ValueError):
                    new_delay_stage(three_boxes(), ms)

    def test_duplicate_goes_right_after_the_original_with_its_own_code(self) -> None:
        seq = three_boxes()
        twice = duplicate_stage(duplicate_stage(seq, 0), 0)
        self.assertEqual(list(twice.codes), ["Q1", "Q1.3", "Q1.2", "Q2", "Q3"])
        copy = twice.stages[1]
        self.assertEqual(copy.title, "Open session (copy)")
        self.assertEqual(copy.steps, seq.stages[0].steps)
        self.assertEqual(sequence_from_dict(twice.to_dict()).stages, twice.stages)

    def test_a_long_code_is_cut_to_fit_when_duplicated(self) -> None:
        seq = insert_stage(three_boxes(), 0, box("12345678", "a" * 60))
        copy = duplicate_stage(seq, 0).stages[1]
        self.assertEqual(copy.code, "123456.2")
        self.assertEqual(len(copy.title), 60)
        self.assertTrue(copy.title.endswith(" (copy)"))

    def test_the_last_box_cannot_be_removed(self) -> None:
        seq = three_boxes()
        self.assertEqual(list(remove_stage(seq, 1).codes), ["Q1", "Q3"])
        one = remove_stage(remove_stage(seq, 0), 0)
        with self.assertRaises(ValueError):
            remove_stage(one, 0)
        with self.assertRaises(IndexError):
            remove_stage(seq, 3)

    def test_added_removed_and_edited_boxes_are_told_apart(self) -> None:
        base = three_boxes()
        cur = remove_stage(insert_stage(base, 1, box()), 3)                 # + S1, - Q3
        self.assertEqual(added_stage_codes(base, cur), ["S1"])
        self.assertEqual(removed_stage_codes(base, cur), ["Q3"])
        self.assertEqual(edited_stage_codes(base, cur), ["S1"])
        self.assertEqual(edited_stage_codes(base, base), [])


class AddDialogTests(unittest.TestCase):
    def setUp(self) -> None:
        qapp()
        self.blank = Stage("S1", "", ())
        self.dlg = StageEditDialog(self.blank, None, taken_codes=("Q1", "Q2"), where="at the end of the flow")
        self.addCleanup(self.dlg.deleteLater)

    def test_ok_needs_a_name_and_at_least_one_thing_to_send(self) -> None:
        self.assertFalse(self.dlg.ok_button.isEnabled())
        text = self.dlg._identity_msg.text()
        self.assertIn("name", text.lower())
        self.assertIn("Add at least one", text)
        self.dlg.title_edit.setText("Read software version")
        self.assertFalse(self.dlg.ok_button.isEnabled())                   # still nothing to send
        self.dlg._append("request")
        self.assertTrue(self.dlg.ok_button.isEnabled(), self.dlg._identity_msg.text())
        self.assertEqual(self.dlg._identity_msg.text(), "")

    def test_a_code_another_box_has_is_refused(self) -> None:
        self.dlg.title_edit.setText("x")
        self.dlg._append("delay")
        self.assertTrue(self.dlg.ok_button.isEnabled())
        self.dlg.code_edit.setText("Q2")
        self.assertFalse(self.dlg.ok_button.isEnabled())
        self.assertIn("already used", self.dlg._identity_msg.text())
        self.dlg.code_edit.setText("")
        self.assertFalse(self.dlg.ok_button.isEnabled())

    def test_an_invalid_message_still_blocks_ok(self) -> None:
        self.dlg.title_edit.setText("x")
        self.dlg._append("request")
        self.dlg.editors[0].fields["pdu"].setText("zz")
        self.assertFalse(self.dlg.ok_button.isEnabled())
        self.assertTrue(self.dlg.issues())

    def test_the_result_is_the_new_box(self) -> None:
        self.dlg.code_edit.setText(" S7 ")
        self.dlg.title_edit.setText("  Read software version ")
        self.dlg.detail_edit.setText("shown under the name")
        self.dlg._append("request")
        self.dlg.editors[0].fields["pdu"].setText("22 F1 89")
        self.dlg._append("delay")
        self.dlg.editors[1].fields["ms"].setValue(250)
        self.assertTrue(self.dlg.ok_button.isEnabled())
        result = self.dlg.result_stage()
        self.assertEqual((result.code, result.title, result.detail), ("S7", "Read software version",
                                                                      "shown under the name"))
        self.assertEqual([(s.type, s.pdu or s.ms) for s in result.steps], [("request", "22 F1 89"), ("delay", 250)])

    def test_nothing_to_restore_for_a_new_box(self) -> None:
        self.assertTrue(self.dlg.restore_button.isHidden())

    def test_a_box_that_only_waits_is_fine(self) -> None:
        self.dlg.title_edit.setText("Wait")
        self.dlg._append("delay")
        self.assertTrue(self.dlg.ok_button.isEnabled())

    def test_the_header_says_where_the_box_goes(self) -> None:
        self.assertEqual(self.dlg.windowTitle(), "Add step to the flow")
        self.assertIn("at the end of the flow", header_text(self.dlg))

    def test_editing_a_box_that_was_added_can_rename_it_but_not_recode_it(self) -> None:
        stage = box()
        dlg = StageEditDialog(stage, None, edit_title=True)
        self.addCleanup(dlg.deleteLater)
        self.assertTrue(dlg.code_edit.isReadOnly())
        self.assertTrue(dlg.ok_button.isEnabled())
        dlg.title_edit.setText("Renamed")
        result = dlg.result_stage()
        self.assertEqual((result.code, result.title, result.steps), ("S1", "Renamed", stage.steps))
        dlg.title_edit.setText("")
        self.assertFalse(dlg.ok_button.isEnabled())

    def test_the_normal_edit_dialog_is_unchanged(self) -> None:
        stage = three_boxes().stages[0]
        dlg = StageEditDialog(stage, stage)
        self.addCleanup(dlg.deleteLater)
        self.assertFalse(hasattr(dlg, "title_edit"))
        self.assertEqual(dlg.result_stage(), stage)
        self.assertFalse(dlg.restore_button.isHidden())
        self.assertTrue(dlg.ok_button.isEnabled())


class FlowMenuTests(SequenceUiCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.page.resize(1100, 800)
        self.page.show()
        self.addCleanup(self.page.hide)
        QApplication.processEvents()
        self.menus: List[List[str]] = []
        patcher = mock.patch.object(QMenu, "exec_", lambda menu, *a: self.menus.append(
            [action.text() for action in menu.actions() if not action.isSeparator()]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def right_click(self, widget, pos=QPoint(4, 4)) -> None:
        QApplication.sendEvent(widget, QContextMenuEvent(QContextMenuEvent.Mouse, pos, widget.mapToGlobal(pos)))

    def pick(self, menu: QMenu, text: str) -> None:
        [a for a in menu.actions() if a.text().startswith(text)][0].trigger()

    def fill_dialog(self, title: str, pdu: str = "22 F1 89", code: str = ""):
        """Make the next 'add step' dialog answer like a user who names the box and adds one request."""
        seen = {}

        def fake_exec(dialog) -> int:
            seen["where"] = header_text(dialog)
            seen["initial_ok"] = dialog.ok_button.isEnabled()
            if code:
                dialog.code_edit.setText(code)
            dialog.title_edit.setText(title)
            dialog._append("request")
            dialog.editors[0].fields["pdu"].setText(pdu)
            return StageEditDialog.Accepted if dialog.ok_button.isEnabled() else StageEditDialog.Rejected

        patcher = mock.patch.object(StageEditDialog, "exec_", fake_exec)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    # ---- the right click itself ----------------------------------------------------------------
    def test_a_right_click_anywhere_on_a_box_asks_for_a_menu(self) -> None:
        flow = self.page._flow
        card = flow.cards[1]
        for widget in (card, card._detail, card._title, card._badge, card._status):
            self.menus.clear()
            self.right_click(widget)
            self.assertEqual(len(self.menus), 1, widget)
            self.assertIn("Add step before [Q2]...", self.menus[0])

    def test_a_right_click_between_boxes_adds_there(self) -> None:
        self.right_click(self.page._flow.arrows[0])
        self.assertEqual(self.menus, [["Add step here...", "Add delay here..."]])

    def test_the_menu_of_a_box(self) -> None:
        menu = self.page._flow_menu(1, 1)
        self.assertEqual([a.text() for a in menu.actions() if not a.isSeparator()],
                         ["Add step before [Q2]...", "Add step after [Q2]...",
                          "Add delay before [Q2]...", "Add delay after [Q2]...",
                          "Edit [Q2]...", "Duplicate [Q2]", "Remove [Q2]"])
        self.assertTrue(all(a.isEnabled() for a in menu.actions()))

    def test_below_the_last_box_the_step_goes_to_the_end(self) -> None:
        menu = self.page._flow_menu(-1, 3)
        self.assertEqual([a.text() for a in menu.actions()], ["Add step at the end...", "Add delay at the end..."])

    # ---- the box has no Edit button: double-click and the menu edit it ------------------------------
    def test_a_box_has_no_edit_button(self) -> None:
        for card in self.page._flow.cards:
            self.assertEqual(card.findChildren(QToolButton), [])
            self.assertFalse(hasattr(card, "_edit_btn"))

    def test_double_click_still_edits_the_box(self) -> None:
        asked: List[int] = []
        self.page._flow.stage_edit_requested.connect(asked.append)
        card = self.page._flow.cards[2]
        opened: List[str] = []
        with mock.patch.object(StageEditDialog, "exec_",          # the page opens the edit dialog: do not block
                               lambda dialog: opened.append(dialog.stage.code) or StageEditDialog.Rejected):
            for widget in (card, card._title, card._detail, card._badge):
                pos = QPoint(4, 4)
                QApplication.sendEvent(widget, QMouseEvent(QEvent.MouseButtonDblClick, pos,
                                                           widget.mapToGlobal(pos), Qt.LeftButton, Qt.LeftButton,
                                                           Qt.NoModifier))
        self.assertEqual(asked, [2, 2, 2, 2])
        self.assertEqual(opened, ["Q3"] * 4)

    def test_edit_in_the_menu_opens_the_edit_dialog_of_that_box(self) -> None:
        opened: List[str] = []
        with mock.patch.object(StageEditDialog, "exec_",
                               lambda dialog: opened.append(dialog.stage.code) or StageEditDialog.Rejected):
            self.pick(self.page._flow_menu(1, 1), "Edit [Q2]")
        self.assertEqual(opened, ["Q2"])

    def test_the_tooltip_of_a_box_tells_how_to_edit_and_where_the_menu_is(self) -> None:
        tip = self.page._flow.cards[0].toolTip()
        self.assertIn("Double-click", tip)
        self.assertIn("Right-click", tip)

    # ---- delay -----------------------------------------------------------------------------------
    def ask_for(self, ms: int, ok: bool = True):
        patcher = mock.patch.object(QInputDialog, "getInt", return_value=(ms, ok))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_add_delay_after_a_box(self) -> None:
        ask = self.ask_for(750)
        self.pick(self.page._flow_menu(0, 0), "Add delay after [Q1]")
        self.assertIn("between [Q1] and [Q2]", ask.call_args[0][2])              # the prompt says where it goes
        self.assertEqual(ask.call_args[0][3:], (100, 0, 600000, 100))              # 100 ms to start with, 0 - 600000
        self.assertEqual(self.codes(), ["Q1", "S1", "Q2", "Q3"])
        card = self.page._flow.cards[1]
        self.assertEqual((card.title(), card.detail()), ("Delay", "wait 750 ms"))
        self.assertTrue(card.edited)
        self.assertEqual(self.page.stage_state(1), "pending")
        self.assertEqual([(s.type, s.ms) for s in self.page.sequence.stages[1].steps], [("delay", 750)])
        self.assertTrue(any("STEP ADDED [S1] Delay (750 ms) at position 2" in line for line in self.logs), self.logs)

    def test_add_delay_before_the_first_and_at_the_end(self) -> None:
        self.ask_for(20)
        self.pick(self.page._flow_menu(0, 0), "Add delay before [Q1]")
        self.pick(self.page._flow_menu(-1, 4), "Add delay at the end")
        self.assertEqual(self.codes(), ["S1", "Q1", "Q2", "Q3", "S2"])
        self.assertEqual(self.titles()[0], "Delay")

    def test_cancelling_the_delay_adds_nothing(self) -> None:
        self.ask_for(500, ok=False)
        self.pick(self.page._flow_menu(0, 0), "Add delay after [Q1]")
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])
        self.assertIs(self.page.sequence, self.page._base_sequence)

    def test_the_wait_of_a_delay_box_is_changed_in_its_edit_dialog(self) -> None:
        self.assertTrue(self.page.add_delay(1, 300))
        steps = self.page.sequence.stages[1].steps
        dialog = StageEditDialog(self.page.sequence.stages[1], None, edit_title=True)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.editors[0].fields["ms"].value(), 300)
        dialog.editors[0].fields["ms"].setValue(1200)
        self.assertTrue(self.page.edit_stage(1, dialog.result_steps(), title=dialog.result_stage().title))
        self.assertEqual(self.page.sequence.stages[1].steps[0].ms, 1200)
        self.assertNotEqual(steps, self.page.sequence.stages[1].steps)
        self.assertEqual(self.page._flow.cards[1].detail(), "wait 1200 ms")

    def test_add_delay_refuses_what_import_would_refuse_and_a_running_download(self) -> None:
        self.assertFalse(self.page.add_delay(0, 600001))
        self.assertEqual(self.warnings[-1][0], "Add Delay")
        self.assertFalse(self.page.add_delay(9, 10))                              # no such position
        with mock.patch.object(type(self.page), "is_running", lambda page: True):
            self.assertFalse(self.page.add_delay(0, 10))
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])

    def test_nothing_can_be_changed_while_a_download_runs(self) -> None:
        with mock.patch.object(type(self.page), "is_running", lambda page: True):
            menu = self.page._flow_menu(1, 1)
            entries = [a for a in menu.actions() if not a.isSeparator()]
            self.assertFalse(any(a.isEnabled() for a in entries))
            self.assertIn("Stop the running download", entries[-1].text())
            self.assertFalse(self.page.add_stage(0, box()))
            self.assertFalse(self.page.duplicate_stage(0))
            self.assertFalse(self.page.remove_stage(0))
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])

    # ---- adding ------------------------------------------------------------------------------------
    def test_add_after_a_box_shows_the_new_box_in_the_flow(self) -> None:
        seen = self.fill_dialog("Read software version")
        self.pick(self.page._flow_menu(0, 0), "Add step after [Q1]")
        self.assertFalse(seen["initial_ok"])                                  # a blank box is not accepted
        self.assertIn("between [Q1] and [Q2]", seen["where"])
        self.assertEqual(self.codes(), ["Q1", "S1", "Q2", "Q3"])
        self.assertEqual(self.titles(), ["Open session", "Read software version", "Read id", "Pause"])
        self.assertEqual(len(self.page._flow.arrows), 3)
        new_card = self.page._flow.cards[1]
        self.assertEqual(new_card.detail(), "22 F1 89")
        self.assertEqual(self.page.stage_state(1), "pending")
        self.assertTrue(new_card.edited)
        self.assertIn("Added", new_card._badge.toolTip())
        self.assertFalse(self.page._flow.cards[0].edited)                      # the others are not marked
        self.assertIn("edited: S1", self.page._seq_lbl.text())
        self.assertTrue(any("STEP ADDED [S1] Read software version" in line for line in self.logs), self.logs)

    def test_add_before_the_first_and_at_the_end(self) -> None:
        self.fill_dialog("First", code="F1")
        self.pick(self.page._flow_menu(0, 0), "Add step before [Q1]")
        self.fill_dialog("Last", code="L1")
        self.pick(self.page._flow_menu(-1, 4), "Add step at the end")
        self.assertEqual(self.codes(), ["F1", "Q1", "Q2", "Q3", "L1"])
        self.assertEqual([self.page.stage_state(i) for i in range(5)], ["pending"] * 5)

    def test_cancelling_the_dialog_adds_nothing(self) -> None:
        with mock.patch.object(StageEditDialog, "exec_", lambda dialog: StageEditDialog.Rejected):
            self.pick(self.page._flow_menu(0, 0), "Add step after [Q1]")
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])
        self.assertIs(self.page.sequence, self.page._base_sequence)

    def test_the_suggested_code_is_unused_each_time(self) -> None:
        self.fill_dialog("one")
        self.pick(self.page._flow_menu(0, 0), "Add step after [Q1]")
        self.fill_dialog("two")
        self.pick(self.page._flow_menu(0, 0), "Add step after [Q1]")
        self.assertEqual(self.codes(), ["Q1", "S2", "S1", "Q2", "Q3"])

    def test_add_stage_refuses_what_import_would_refuse(self) -> None:
        self.assertFalse(self.page.add_stage(0, box(code="Q2")))
        self.assertEqual(self.warnings[-1][0], "Add Step")
        self.assertIn("already used", self.warnings[-1][1])
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])

    def test_an_added_box_can_be_renamed_and_its_messages_changed(self) -> None:
        self.assertTrue(self.page.add_stage(1, box(title="Old name")))
        new_steps = self.page.sequence.stages[1].steps + (new_step("delay"),)
        self.assertTrue(self.page.edit_stage(1, new_steps, title="New name", detail=""))
        self.assertEqual(self.page.sequence.stages[1].title, "New name")
        self.assertEqual(self.titles()[1], "New name")                          # ... and the box shows it
        self.assertEqual([s.type for s in self.page.sequence.stages[1].steps], ["request", "delay"])
        self.assertTrue(any("name 'Old name' -> 'New name'" in line for line in self.logs), self.logs)

    def test_save_and_import_keep_the_added_box(self) -> None:
        self.assertTrue(self.page.add_stage(2, box(title="Read software version")))
        path = os.path.join(self.tmp.name, "with_box.json")
        self.assertTrue(self.page.save_sequence(path))
        self.assertEqual(load_sequence(path).codes, ("Q1", "Q2", "S1", "Q3"))
        self.assertTrue(self.page.import_sequence(path))
        self.assertEqual(self.codes(), ["Q1", "Q2", "S1", "Q3"])
        self.assertEqual(self.titles()[2], "Read software version")

    # ---- duplicate / remove --------------------------------------------------------------------
    def test_duplicate_puts_a_copy_right_after_the_box(self) -> None:
        self.pick(self.page._flow_menu(0, 0), "Duplicate [Q1]")
        self.assertEqual(self.codes(), ["Q1", "Q1.2", "Q2", "Q3"])
        self.assertEqual(self.titles()[:2], ["Open session", "Open session (copy)"])
        self.assertEqual(self.page._flow.cards[1].detail(), "10 03")
        self.assertTrue(self.page._flow.cards[1].edited)
        self.assertTrue(any("STEP DUPLICATED [Q1]" in line for line in self.logs), self.logs)

    def test_remove_asks_first_and_takes_the_box_out(self) -> None:
        with mock.patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]) as ask:
            self.pick(self.page._flow_menu(1, 1), "Remove [Q2]")
            self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])                 # answered No
            self.pick(self.page._flow_menu(1, 1), "Remove [Q2]")
            self.assertEqual(ask.call_count, 2)
        self.assertEqual(self.codes(), ["Q1", "Q3"])
        self.assertEqual(len(self.page._flow.arrows), 1)
        self.assertIn("removed: Q2", self.page._seq_lbl.text())
        self.assertTrue(any("STEP REMOVED [Q2]" in line for line in self.logs), self.logs)

    def test_removing_what_was_added_gives_the_original_sequence_back(self) -> None:
        self.assertTrue(self.page.add_stage(1, box()))
        self.assertIsNot(self.page.sequence, self.page._base_sequence)
        self.assertTrue(self.page.remove_stage(1))
        self.assertIs(self.page.sequence, self.page._base_sequence)
        self.assertEqual(self.page._edited_codes(), [])
        self.assertNotIn("edited", self.page._seq_lbl.text())

    def test_the_last_box_stays(self) -> None:
        self.assertTrue(self.page.remove_stage(0))
        self.assertTrue(self.page.remove_stage(0))
        self.assertFalse(self.page.remove_stage(0))
        self.assertEqual(self.codes(), ["Q3"])
        self.assertFalse(self.page._flow_menu(0, 0).actions()[-1].isEnabled())    # "Remove" is greyed out

    def test_default_brings_the_built_in_flow_back_after_adding(self) -> None:
        self.page.use_default_sequence()
        self.assertTrue(self.page.add_stage(4, box()))
        self.assertEqual(len(self.page._flow.cards), 17)
        self.page.use_default_sequence()
        self.assertEqual(len(self.page._flow.cards), 16)
        self.assertIs(self.page.sequence, self.page._base_sequence)


class RunAddedBoxTests(ExecuteTests):
    """What was added really runs, in the place it was added."""

    def test_the_added_box_is_sent_between_its_neighbours(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.panel.rules.append(lambda p: [H("62 F1 89 01")] if p[:3] == H("22 F1 89") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertTrue(self.page.add_stage(1, box()))                       # 10 03, 22 F1 89, 22 F1 00
        ok, msg = self.run_page()
        self.assertTrue(ok, msg)
        self.assertEqual(self.panel.phys, [H("10 03"), H("22 F1 89"), H("22 F1 00")])
        self.assertEqual([self.page.stage_state(i) for i in range(4)], ["done"] * 4)

    def test_a_removed_box_is_not_sent(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertTrue(self.page.remove_stage(1))
        ok, msg = self.run_page()
        self.assertTrue(ok, msg)
        self.assertEqual(self.panel.phys, [H("10 03")])

    def test_a_delay_box_is_waited_for_between_its_neighbours(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertTrue(self.page.add_delay(1, 500))                           # 10 03, wait 500 ms, 22 F1 00
        started = time.monotonic()
        ok, msg = self.run_page()
        elapsed = time.monotonic() - started
        self.assertTrue(ok, msg)
        self.assertEqual(self.panel.phys, [H("10 03"), H("22 F1 00")])
        self.assertGreaterEqual(elapsed, 0.5, f"the 500 ms delay box was not waited for ({elapsed:.3f} s)")
        self.assertEqual([self.page.stage_state(i) for i in range(4)], ["done"] * 4)


def load_tests(loader, tests, pattern):                  # noqa: ARG001 (unittest protocol)
    """Do not collect the ExecuteTests that RunAddedBoxTests inherits (they run in test_sequence_ui)."""
    suite = unittest.TestSuite()
    for case in (ModelTests, AddDialogTests, FlowMenuTests):
        suite.addTests(loader.loadTestsFromTestCase(case))
    for name in ("test_the_added_box_is_sent_between_its_neighbours", "test_a_removed_box_is_not_sent",
                 "test_a_delay_box_is_waited_for_between_its_neighbours"):
        suite.addTest(RunAddedBoxTests(name))
    return suite


if __name__ == "__main__":
    unittest.main()
