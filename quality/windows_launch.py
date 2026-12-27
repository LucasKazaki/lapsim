"""Exercise real Windows desktop entry points on an interactive test desktop.

Every invocation gets an unnamed Job. The fixed command is only supplied after
the shell joins that Job. Never select, close or clean up by window title alone.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
import ctypes as ct
from ctypes import wintypes as wt
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile


TITLE = "LapSim — Formula SAE Lap Simulator"
KERNEL = ct.WinDLL("kernel32", use_last_error=True)
USER = ct.WinDLL("user32", use_last_error=True)
ENUM = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _api(lib, name, result, *args):
    function = getattr(lib, name)
    function.argtypes = args
    function.restype = result
    return function


def _require(value):
    if not value:
        raise ct.WinError(ct.get_last_error())
    return value


H, D, B, W, PTR = wt.HANDLE, wt.DWORD, wt.BOOL, wt.HWND, ct.c_void_p
_system = _api(KERNEL, "GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)
_new = _api(KERNEL, "CreateJobObjectW", H, PTR, wt.LPCWSTR)
_assign = _api(KERNEL, "AssignProcessToJobObject", B, H, H)
_query = _api(KERNEL, "QueryInformationJobObject", B, H, D, PTR, D, PTR)
_abort = _api(KERNEL, "TerminateJobObject", B, H, wt.UINT)
_close = _api(KERNEL, "CloseHandle", B, H)
_open = _api(KERNEL, "OpenProcess", H, D, B, D)
_member = _api(KERNEL, "IsProcessInJob", B, H, H, PTR)
_image = _api(KERNEL, "QueryFullProcessImageNameW", B, H, D, wt.LPWSTR, PTR)
_wait = _api(KERNEL, "WaitForSingleObject", D, H, D)
_exit = _api(KERNEL, "GetExitCodeProcess", B, H, PTR)
_enum = _api(USER, "EnumWindows", B, ENUM, wt.LPARAM)
_owner = _api(USER, "GetWindowThreadProcessId", D, W, PTR)
_visible = _api(USER, "IsWindowVisible", B, W)
_text = _api(USER, "GetWindowTextW", ct.c_int, W, wt.LPWSTR, ct.c_int)
_rect = _api(USER, "GetClientRect", B, W, PTR)
_ping = _api(
    USER,
    "SendMessageTimeoutW",
    wt.LPARAM,
    W,
    wt.UINT,
    wt.WPARAM,
    wt.LPARAM,
    wt.UINT,
    wt.UINT,
    PTR,
)
_post = _api(USER, "PostMessageW", B, W, wt.UINT, wt.WPARAM, wt.LPARAM)


class _Members(ct.Structure):
    _fields_ = [("assigned", D), ("listed", D), ("ids", ct.c_size_t * 64)]


def system_shell() -> Path:
    folder = ct.create_unicode_buffer(32768)
    length = _system(folder, len(folder))
    if not 0 < length < len(folder) or not Path(folder.value).is_absolute():
        raise RuntimeError("Cannot locate the Windows system directory")
    return Path(folder.value) / "cmd.exe"


def _members(job):
    info = _Members()
    _require(_query(job, 3, ct.byref(info), ct.sizeof(info), None))
    if info.assigned != info.listed or info.listed > len(info.ids):
        raise RuntimeError("Incomplete Windows Job membership")
    return set(info.ids[: info.listed])


def _drain(job):
    until = time.monotonic() + 30
    while _members(job):
        if time.monotonic() >= until:
            raise RuntimeError("Desktop descendants did not exit")
        time.sleep(0.1)


def _windows(job):
    members = _members(job)
    matches = []

    @ENUM
    def visit(hwnd, _data):
        pid = D()
        if _owner(hwnd, ct.byref(pid)) and pid.value in members and _visible(hwnd):
            title = ct.create_unicode_buffer(256)
            if _text(hwnd, title, len(title)) and title.value == TITLE:
                matches.append((hwnd, pid.value))
        return True

    _require(_enum(visit, 0))
    return matches


def _close_desktop(job, startup: Path, *, frozen: Path | None):
    until = time.monotonic() + 90
    while not (matches := _windows(job)):
        if startup.is_file():
            raise RuntimeError("LapSim startup failed before opening the desktop")
        if not _members(job) or time.monotonic() >= until:
            raise RuntimeError("No visible LapSim root after the launcher returned")
        time.sleep(0.15)
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one visible LapSim root")
    hwnd, pid = matches[0]
    process = _require(_open(0x00101000, False, pid))  # synchronize + limited query
    try:
        owned, size = B(), D(32768)
        buf = ct.create_unicode_buffer(size.value)
        _require(_member(process, job, ct.byref(owned)))
        if not owned.value:
            raise RuntimeError("Window owner no longer belongs to the launch")
        _require(_image(process, 0, buf, ct.byref(size)))
        image = Path(buf.value)
        if frozen is None:
            if image.name.lower() != "pythonw.exe":
                raise RuntimeError("Detached desktop did not use pythonw")
        elif not image.samefile(frozen):
            raise RuntimeError("Window owner differs from the extracted executable")

        # Wait for a responsive event loop and actual layout before closing.
        box = wt.RECT()
        _require(_ping(hwnd, 0, 0, 0, 2, 20000, None))  # WM_NULL, SMTO_ABORTIFHUNG
        _require(_rect(hwnd, ct.byref(box)))
        if (
            box.right <= 1
            or box.bottom <= 1
            or _windows(job) != matches
            or _wait(process, 0) != 258
        ):
            raise RuntimeError("Desktop ownership or layout changed before close")
        _require(_post(hwnd, 0x0010, 0, 0))  # WM_CLOSE via normal Tk protocol
        if _wait(process, 30000) != 0:
            raise RuntimeError("Desktop did not exit on WM_CLOSE")
        status = D()
        _require(_exit(process, ct.byref(status)))
        previous = D()
        if status.value or (_owner(hwnd, ct.byref(previous)) and previous.value == pid):
            raise RuntimeError(
                f"Desktop window did not retire cleanly (exit {status.value})"
            )
        _drain(job)
        return {
            "visible": True,
            "responsive": True,
            "client_px": [box.right, box.bottom],
            "close": "WM_CLOSE",
            "owner_exit": status.value,
            "job_empty": True,
        }
    finally:
        _close(process)


def _attempt(root: Path, env: dict, stage: str, *, frozen: Path | None = None):
    # No user-supplied data enters the command stream. Use a file rather than
    # a pipe for output so a detached child's inherited handles cannot stall us.
    startup = root / "launch-user-data/LapSim/logs/desktop_startup.log"
    log_path = root / f"{stage}.txt"
    if stage == "first-setup":
        command = b"call .\\setup_lapsim.cmd <nul"
    elif frozen:
        command = b'start "" ".\\LapSim.exe"'
    else:
        command = b"call .\\launch_lapsim.cmd <nul"
    job = _require(_new(None, None))
    try:
        with (
            log_path.open("xb") as log,
            subprocess.Popen(
                [str(system_shell()), "/d", "/q"],
                cwd=root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
            ) as shell,
        ):
            try:
                # The shell has no input yet. Descendants, including the venv
                # redirector's child, inherit the Job before they can launch.
                _require(_assign(job, int(shell._handle)))
                shell.communicate(
                    command + b"\r\nexit %errorlevel%\r\n",
                    timeout=480 if stage == "first-setup" else 90,
                )
            except BaseException:
                shell.kill()
                raise
        if stage == "stale":
            trace = log_path.read_bytes()
            if (
                shell.returncode != 1
                or b"Stale setup marker" not in trace
                or b"LapSim could not launch" not in trace
            ):
                raise RuntimeError(
                    f"Missing stale setup refusal (exit {shell.returncode})"
                )
            _drain(job)
            return shell.returncode
        if shell.returncode:
            raise RuntimeError(f"Launch shell exited {shell.returncode}")
        if stage == "first-setup":
            _drain(job)
            return shell.returncode
        return _close_desktop(job, startup, frozen=frozen)
    except BaseException as failure:
        # Bound cleanup to this one attempt, including bootstrap descendants.
        try:
            _require(_abort(job, 1))
            _drain(job)
        except OSError as cleanup:
            failure.add_note(f"Job cleanup failed (WinError {cleanup.winerror})")
        except RuntimeError as cleanup:
            failure.add_note(str(cleanup))
        # Logs may contain local paths or pip output. Only classify in public CI.
        failure.add_note(f"Windows stage {stage}")
        try:
            if startup.is_file():
                # Only fixed error categories and Python source locations.
                # Never echo the exception message, paths or the console log.
                details = startup.read_text(encoding="utf-8", errors="replace")
                frames = []
                for line in details.splitlines():
                    match = re.search(
                        r'[/\\]([\w.-]{1,60}\.py)", line (\d{1,8}),', line
                    )
                    if match:
                        frames.append(f"{match[1]}:{match[2]}")
                    elif match := re.match(
                        r"^([A-Za-z.]{1,64}(?:Error|Exception)):", line
                    ):
                        frames.append(match[1])
                failure.add_note(f"Desktop traceback {frames[-16:]}")
            for path in (log_path, startup):
                if path.exists():
                    raw = path.read_bytes()
                    tags = (
                        "ModuleNotFoundError",
                        "ImportError",
                        "TclError",
                        "WinError",
                        "Traceback",
                        "ERROR:",
                        "LapSim could not",
                        "Stale setup marker",
                    )
                    found = [tag for tag in tags if tag.encode() in raw]
                    failure.add_note(f"{path.name} {len(raw)} bytes, signals {found}")
        except OSError:
            failure.add_note("Startup diagnostics unavailable")
        raise
    finally:
        _close(job)


def exercise(
    root: Path, *, frozen: Path | None = None,
    first_setup_scope: AbstractContextManager[None] | None = None,
) -> dict:
    env = os.environ.copy()
    local = root / "launch-user-data"
    local.mkdir()
    env.update(LOCALAPPDATA=str(local), LAPSIM_DATA_BUNDLE=str(local / "no-bundle"))
    for name in ("PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY", "ERRORLEVEL"):
        env.pop(name, None)
    evidence = {}
    if frozen:
        env["PATH"] = str(system_shell().parent)
    else:
        venv = root / ".venv"
        if venv.exists():
            raise RuntimeError("Clean CMD setup requires an absent environment")
        # Only this plain installation is non-GUI. Exit the scope before
        # probing the marker or allowing any launch of the desktop.
        with first_setup_scope if first_setup_scope is not None else nullcontext():
            evidence["first_setup_exit"] = _attempt(root, env, "first-setup")
        python = venv / "Scripts/python.exe"
        version = json.loads(
            subprocess.check_output(
                [
                    str(python),
                    "-I",
                    "-c",
                    "import json,sys;print(json.dumps(sys.version_info[:3]))",
                ],
                cwd=root,
                env=env,
                timeout=20,
            )
        )
        print("Plain CMD installation selected Python", version, flush=True)
        marker = venv / ".lapsim-ready.json"
        original = marker.read_bytes()
        receipt = json.loads(original)
        expected = {
            "schema": 1,
            "source_root": str(root.resolve()),
            "dependency_sha256": sha256(
                (root / "pyproject.toml").read_bytes()
            ).hexdigest(),
            "python": version,
            "dev": False,
        }
        if (
            receipt != expected
            or not (venv / "Scripts/pythonw.exe").is_file()
            or b"LapSim is ready." not in (root / "first-setup.txt").read_bytes()
        ):
            raise RuntimeError("First CMD setup did not certify this extraction")
        evidence.update(python=version, marker_matched=True)
        try:
            marker.write_text(
                json.dumps(dict(receipt, dependency_sha256="0" * 64)), encoding="utf-8"
            )
            evidence["stale_marker_exit"] = _attempt(root, env, "stale")
        finally:
            marker.write_bytes(original)
        if marker.read_bytes() != original:
            raise RuntimeError("Original setup receipt not restored")

    evidence["launches"] = [
        _attempt(root, env, stage, frozen=frozen) for stage in ("launch", "reopen")
    ]
    if (local / "LapSim/logs/desktop_startup.log").exists():
        raise RuntimeError("A desktop startup error was recorded")
    return evidence


def verify_frozen(dist: Path) -> None:
    """Check the actual packaged EXE without publishing any executable bytes."""
    package = dist / "LapSim-Windows-x64.zip"
    snapshot = package.read_bytes()
    archive_id = sha256(snapshot).hexdigest()
    checksums = (dist / "checksums.json").read_bytes()
    self_test = (dist / "portable-self-test.json").read_bytes()
    checksum = json.loads(checksums)["LapSim.exe"]
    with (
        TemporaryDirectory(prefix="LapSim package λ ") as folder,
        ZipFile(BytesIO(snapshot)) as archive,
    ):
        root = Path(folder)
        names = archive.namelist()
        if len(names) != len(set(names)) or archive.testzip() is not None:
            raise RuntimeError("Duplicate or corrupt Windows package member")
        path = root / "LapSim.exe"
        path.write_bytes(archive.read("LapSim.exe"))
        if (
            sha256(path.read_bytes()).hexdigest() != checksum
            or archive.read("checksums.json") != checksums
            or archive.read("portable-self-test.json") != self_test
        ):
            raise RuntimeError("Windows package differs from the tested build")
        report = exercise(root, frozen=path)
        if sha256(path.read_bytes()).hexdigest() != checksum:
            raise RuntimeError("Executable changed during launch checks")
    if (
        sha256(package.read_bytes()).hexdigest() != archive_id
        or (dist / "checksums.json").read_bytes() != checksums
        or (dist / "portable-self-test.json").read_bytes() != self_test
    ):
        raise RuntimeError("Package evidence changed during launch checks")
    report.update(executable_sha256=checksum, zip_sha256=archive_id)
    with (dist / "desktop-lifecycle.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)


if __name__ == "__main__":
    verify_frozen(Path("dist").resolve())
