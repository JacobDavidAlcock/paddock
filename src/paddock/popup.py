"""A question to the person as a system pop-up, for when `paddock watch` is not open.

The daemon shows it as a child process, with what each system already has: osascript on macOS, MessageBoxW on
Windows, zenity or kdialog on Linux. The safe button (deny, or answer in chat) is always the default one, so an
Enter meant for another window never approves anything. Nothing leaves the machine."""
import html, os, shutil, subprocess, sys

# kind -> (safe button, its answer, other button, its answer)
BUTTONS = {"approve": ("Deny", "deny", "Approve", "approve"), "ask": ("Answer in chat", "chat", "Done", "done")}

# The text arrives as arguments, never as part of the script: a page's button name can be in it.
_APPLESCRIPT = """on run argv
activate
set r to display dialog (item 1 of argv) with title "Paddock" buttons {item 2 of argv, item 3 of argv} default button 1 with icon caution
return button returned of r
end run"""

# MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST; returns 6 for Yes, 7 for No
_MESSAGE_BOX = """import ctypes, sys
sys.exit(ctypes.windll.user32.MessageBoxW(None, sys.argv[1], "Paddock", 0x4 | 0x30 | 0x100 | 0x10000 | 0x40000))"""


def command(kind, text):
    """The command that shows the pop-up, or None where this system cannot, or PD_NOTIFY=0 / PD_POPUP=0 says not to."""
    if "0" in (os.environ.get("PD_NOTIFY"), os.environ.get("PD_POPUP")):
        return None
    no, _, yes, _ = BUTTONS[kind]
    if sys.platform == "darwin":
        return ["osascript", "-e", _APPLESCRIPT, text, no, yes]
    if sys.platform == "win32":  # its buttons are always Yes and No: say what they mean
        return [sys.executable, "-I", "-c", _MESSAGE_BOX, f"{text}\n\nYes: {yes}\nNo: {no}"]
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    if shutil.which("zenity"):
        return ["zenity", "--question", "--default-cancel", "--title=Paddock", f"--text={html.escape(text)}",
                f"--ok-label={yes}", f"--cancel-label={no}"]
    if shutil.which("kdialog"):  # it has no plain-text switch: keep page text from reading as markup
        return ["kdialog", "--title", "Paddock", "--yes-label", yes, "--no-label", no,
                "--warningyesno", text.replace("<", "‹")]
    return None


def show(kind, text):
    """Start the pop-up. Returns its process, or None if it could not start."""
    argv = command(kind, text)
    if not argv:
        return None
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **flags)
    except OSError:
        return None


def answer(proc, kind):
    """The answer of a pop-up that ended, or None if it ended without one (it failed, or was closed for us)."""
    no, no_answer, yes, yes_answer = BUTTONS[kind]
    out = proc.stdout.read().decode(errors="replace").strip()
    if sys.platform == "darwin":
        return {no: no_answer, yes: yes_answer}.get(out)
    codes = {7: no_answer, 6: yes_answer} if sys.platform == "win32" else {1: no_answer, 0: yes_answer}
    return codes.get(proc.returncode)
