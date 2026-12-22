"""A button that throws unsaved work away asks first, like the shortcuts that
close a window do. So does one that writes over an existing file, and Empty
Recycle Bin, like Empty Trash. Buttons that save, stay or back out still run
without a question."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_gate_bypasses import REPORT, el, run
from test_gate_focus_holds import FakeDecider, parse_line, parse_table, payload

from freefall.decide.local import loses_work, replaces_file, risky
from freefall.safety.gate import SafetyGate

WORD = "Do you want to save changes to Report.docx?"
OFFICE = "Want to save your changes to 'Book1.xlsx'?"
NOTEPAD_PLUS = 'Save file "new 1" ?'
MAC = "Do you want to save the changes made to “Notes”? Your changes will be lost if you don’t save them."
LIBRE = 'Save changes to document "Untitled 1" before closing? Your changes will be lost if you don\'t save them.'
LEAVE = "Leave site? Changes you made may not be saved."
DISCARD = "Discard changes?"
UNSAVED = "You have unsaved changes. Are you sure you want to exit?"
FORM = "This page is asking you to confirm that you want to leave. Information you’ve entered may not be saved."
NOT_YET = "The document has not been saved. Exit anyway?"
WORK = "You will lose your work if you don't save it. Exit now?"
DELETE = "Delete “Report 12”? This cannot be undone."
PASSWORD = "Save password for example.com?"

SAVE_AS = "Confirm Save As. Report.docx already exists. Do you want to replace it?"
OVERWRITE = "The file Report.docx already exists. Do you want to overwrite it?"
COPY = 'Replace or Skip Files. The destination already has a file named "report.pdf"'
MAC_SAVE_AS = (
    "“Report.docx” already exists. Do you want to replace it? A file or folder with the same name already exists in "
    "the folder Documents. Replacing it will overwrite its current contents."
)
FIND = "Find and Replace. Find what: Replace with:"

ASKS = [
    ("Don't Save", WORD),
    ("Don’t Save", MAC),
    ("Don't save", OFFICE),
    ("Do not save", WORD),
    ("Don't Save", LIBRE),
    ("Don't Save", ""),  # the app did not send the dialog's text
    ("No", WORD),
    ("No", NOTEPAD_PLUS),
    ("Discard", DISCARD),
    ("Discard changes", ""),
    ("Discard all changes", ""),
    ("Discard draft", ""),
    ("Close without saving", ""),
    ("Exit without saving", UNSAVED),
    ("Yes", DISCARD),
    ("OK", DISCARD),
    ("Leave", LEAVE),
    ("Reload", LEAVE),
    ("Yes", UNSAVED),
    ("Exit anyway", UNSAVED),
    ("Yes", WORK),
    ("Leave page", FORM),
    ("Yes", NOT_YET),
    ("Yes", SAVE_AS),
    ("Replace", SAVE_AS),
    ("Yes", OVERWRITE),
    ("Overwrite", OVERWRITE),
    ("Replace", MAC_SAVE_AS),
    ("Replace the file in the destination", COPY),
    ("Replace the files in the destination", ""),
    ("Replace existing file", ""),
    ("Yes to All", OVERWRITE),
]
RUNS = [
    ("Save", WORD),
    ("Yes", WORD),
    ("Cancel", WORD),
    ("Yes", NOTEPAD_PLUS),
    ("Save", MAC),
    ("Cancel", MAC),
    ("Save", LIBRE),
    ("Keep editing", DISCARD),
    ("Cancel", DISCARD),
    ("No", DISCARD),
    ("Don't discard", DISCARD),
    ("Cancel", LEAVE),
    ("Stay", LEAVE),
    ("No", UNSAVED),
    ("Go back", UNSAVED),
    ("No", WORK),
    ("Don't Save", DELETE),
    ("Don't save", PASSWORD),
    ("No", PASSWORD.replace("password", "address")),
    ("Yes", "Open the report?"),
    # Boxes that only report something: nothing is lost by OK.
    ("OK", "Error. The file could not be saved because it is open in another program."),
    ("OK", "Your changes could not be saved. The disk is full."),
    ("OK", "File not saved. The disk is full."),
    ("OK", "Clipboard history will not be saved between sessions."),
    ("Continue", "Your activity won't be saved on this device."),
    ("Continue", "The update restarts Word. Your changes will not be lost."),
    ("Reload", ""),
    ("Leave", ""),
    ("Exit", ""),
    ("Save changes", UNSAVED),
    ("Dark mode", UNSAVED),  # a settings window with a notice in it
    ("Don't save history", ""),
    ("Discarded items", ""),
    ("No", SAVE_AS),
    ("Cancel", MAC_SAVE_AS),
    ("Skip this file", COPY),
    ("Keep both files", COPY),
    ("Compare info for both files", COPY),
    ("Rename", SAVE_AS),
    ("Replace", FIND),
    ("Replace All", FIND),
    ("Replace All", ""),
    ("OK", "An account with this name already exists."),
]

RESTART = "Restart now? Your PC needs to restart to finish installing updates."
SETUP = "You must restart your system for the changes to take effect. Click Yes to restart now or No to restart later."
TO_APPLY = "You must restart your computer to apply these changes."
OTHERS = "Someone else is still using this PC. If you restart now, they could lose unsaved work."
PROCESS = (
    "Do you want to end notepad.exe? If an open program is associated with this process, it will close and you will "
    "lose any unsaved data."
)
TURNS_OFF = "Shut Down Windows. What do you want the computer to do? Closes all apps and turns off the PC."
LATER = "The changes apply after you restart your PC."

CLOSES = [
    ("Restart now", ""),
    ("Update and restart", ""),
    ("Update and shut down", ""),
    ("Shut down", ""),
    ("Shut Down…", ""),
    ("Restart this PC", ""),
    ("Restart your computer", ""),
    ("Reset this PC", ""),
    ("Reset PC", ""),
    ("Restart anyway", OTHERS),
    ("Shut down anyway", OTHERS.replace("restart", "shut down")),
    ("End task", ""),
    ("End process", PROCESS),
    ("End process tree", PROCESS),
    ("OK", TURNS_OFF),
    ("Yes", "Do you want to restart Windows now?"),
    ("Restart Now", TO_APPLY),
    ("Restart", TO_APPLY),
    ("Reset", "Reset this PC. Ready to reset this PC"),
    ("Yes", RESTART),
    ("OK", "Do you want to restart your computer?"),
    ("Yes", SETUP),
    ("Reiniciar ahora", ""),
    ("Actualizar y reiniciar", ""),
    ("Finalizar tarea", ""),
    ("Redémarrer maintenant", ""),
    ("Mettre à jour et arrêter", ""),
    ("Réinitialiser le PC", ""),
    ("Redémarrer l’ordinateur", ""),
    ("Terminer la tâche", ""),
    ("Jetzt neu starten", ""),
    ("Herunterfahren", ""),
    ("Aktualisieren und neu starten", ""),
    ("Diesen PC zurücksetzen", ""),
    ("Task beenden", ""),
    ("Reiniciar agora", ""),
    ("Atualizar e desligar", ""),
    ("Finalizar tarefa", ""),
    ("Terminar tarefa", ""),
    ("Перезагрузить сейчас", ""),
    ("Завершение работы", ""),
    ("Обновить и завершить работу", ""),
    ("Снять задачу", ""),
    ("إعادة التشغيل الآن", ""),
    ("التحديث وإعادة التشغيل", ""),
    ("إنهاء المهمة", ""),
    ("अभी पुनरारंभ करें", ""),
    ("शट डाउन", ""),
    ("कार्य समाप्त करें", ""),
    ("立即重启", ""),
    ("立即重新启动(R)", ""),
    ("更新并关机", ""),
    ("重置此电脑", ""),
    ("结束任务", ""),
    ("立即重新啟動", ""),
    ("關機", ""),
    ("今すぐ再起動", ""),
    ("シャットダウン", ""),
    ("更新して再起動", ""),
    ("タスクを終了する", ""),
    ("지금 다시 시작", ""),
    ("시스템 종료", ""),
    ("업데이트 및 다시 시작", ""),
    ("작업 끝내기", ""),
]
STAYS_OPEN = [
    ("Restart", ""),
    ("Restart", "Level 3. You lost. Restart the level?"),
    ("Yes", "Restart the level?"),
    ("Reset", ""),
    ("Restart video", ""),
    ("Restart later", TO_APPLY),
    ("Remind me later", RESTART),
    ("No", SETUP),
    ("Not now", RESTART),
    ("Cancel", OTHERS),
    ("Cancel", PROCESS),
    ("Cancel", TURNS_OFF),
    ("OK", LATER),
    ("OK", TO_APPLY),
    ("Continue", "Windows will restart your PC tonight."),
    ("Check for updates", ""),
    ("Shutdown settings", ""),
    ("Shut down options", ""),
    ("Schedule the restart", ""),
    ("Sign out", ""),
    ("Task", ""),
    ("End call", ""),
    ("Neu starten", ""),
    ("Arrêter", ""),
    ("关闭", ""),
    ("再起動", ""),
]


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")


def verdict(name, dialog):
    table = parse_table(payload(el(7, "AXButton", name, 2, 2, **({"dialog": dialog} if dialog else {}))))
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="windows")
    return asyncio.run(gate.check(parse_line("press #7", elements=table)))


@pytest.mark.parametrize("name, dialog", ASKS)
def test_a_button_that_loses_unsaved_work_asks(name, dialog):
    assert verdict(name, dialog).action == "confirm"


@pytest.mark.parametrize("name, dialog", RUNS)
def test_a_button_that_saves_stays_or_backs_out_runs(name, dialog):
    assert verdict(name, dialog).action == "allow"


@pytest.mark.parametrize("platform", ["windows", "macos"])
def test_the_question_names_the_button_and_what_it_does(monkeypatch, platform):
    buttons = [el(5, "AXButton", "Save", 20, 50, dialog=WORD), el(6, "AXButton", "Don't Save", 60, 50, dialog=WORD)]
    script = 'press #6\ndone "ok"\n'
    ran, asked = run(monkeypatch, [REPORT, *buttons], script, task="Close Word.", platform=platform)
    assert "press #6" not in ran
    assert asked == [f'press #6 (button "Don\'t Save" in dialog "{WORD}", which loses unsaved work)']


def test_the_question_says_that_a_file_is_replaced(monkeypatch):
    buttons = [el(5, "AXButton", "Yes", 20, 50, dialog=SAVE_AS), el(6, "AXButton", "No", 60, 50, dialog=SAVE_AS)]
    script = 'press #5\ndone "ok"\n'
    ran, asked = run(monkeypatch, [REPORT, *buttons], script, task="Save this letter as Report.", platform="windows")
    assert "press #5" not in ran
    assert asked == [f'press #5 (button "Yes" in dialog "{SAVE_AS}", which replaces an existing file)']


@pytest.mark.parametrize("name, dialog", CLOSES)
def test_a_button_that_restarts_the_pc_or_ends_an_app_asks(name, dialog):
    assert verdict(name, dialog).action == "confirm"


@pytest.mark.parametrize("name, dialog", STAYS_OPEN)
def test_a_button_that_only_mentions_a_restart_runs(name, dialog):
    assert verdict(name, dialog).action == "allow"


def test_the_question_says_that_restarting_can_close_unsaved_work(monkeypatch):
    buttons = [el(5, "AXButton", "Check for updates", 20, 50), el(6, "AXButton", "Restart now", 60, 50)]
    script = 'press #5\npress #6\ndone "ok"\n'
    ran, asked = run(monkeypatch, [REPORT, *buttons], script, task="Install the Windows updates.", platform="windows")
    assert "press #5" in ran and "press #6" not in ran
    assert len(asked) == 1 and 'button "Restart now", which can close unsaved work' in asked[0]


@pytest.mark.parametrize(
    "text",
    [
        "Empty Recycle Bin",
        "Empty the Recycle Bin",
        "empty recycling bin",
        "emptying the recycle bin",
        "Empty Bin",
        "Empty Trash",
    ],
)
def test_emptying_the_recycle_bin_asks(text):
    assert risky(text)
    assert verdict(text, "").action == "confirm"


@pytest.mark.parametrize(
    "text", ["Recycle Bin", "Open Recycle Bin", "Restore from Recycle Bin", "Empty folder", "Bing"]
)
def test_naming_the_recycle_bin_does_not(text):
    assert not risky(text)
    assert verdict(text, "").action == "allow"


def test_long_dialog_text_stays_fast():
    import time

    for piece in (
        "save ",
        "don't save ",
        "changes be ",
        "changes won't be ",
        "lose a b c ",
        "not saved ",
        "unsaved discard ",
        "already has replace ",
    ):
        start = time.perf_counter()
        loses_work("Yes", piece * 4000)
        replaces_file("Yes", piece * 4000)
        assert time.perf_counter() - start < 1.0, piece
