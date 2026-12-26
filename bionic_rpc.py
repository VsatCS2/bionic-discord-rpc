#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bionic -> Discord Rich Presence bridge.

Reads the active LM Studio Bionic session directly from its local session
databases (read-only) and publishes it as Discord Rich Presence over the
Discord IPC pipe. Uses only the Python standard library.

Examples:
    python bionic_rpc.py --preview     # show what would be published, no Discord needed
    python bionic_rpc.py               # run the bridge (Ctrl+C to stop)
    python bionic_rpc.py --once        # connect, publish once, exit (testing)
    python bionic_rpc.py --clear       # connect and clear the presence
    python bionic_rpc.py --list        # list recent Bionic sessions per project

Setup: put your Discord application ID in config.json (see README.md).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

APP_VERSION = "1.0.0"

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
LOG_PATH = SCRIPT_DIR / "bionic-rpc.log"

LOG = logging.getLogger("bionic-rpc")

# Discord allows 5 SET_ACTIVITY updates per 20 seconds; stay well below that.
MIN_UPDATE_INTERVAL = 5.0
# How often to retry the Discord connection while it is unavailable.
RECONNECT_INTERVAL = 10.0

DEFAULT_CONFIG: Dict[str, Any] = {
    # Shared "Bionic" Discord application (owner: VsatCS2) so users do not have
    # to create an app or upload art. Override in config.json if you prefer.
    "clientId": "1586167065859981385",
    "bionicHome": "",
    "pollSeconds": 4,
    "refreshSeconds": 300,
    "followActiveProject": True,
    "trackFocusedChat": True,
    "activeWindowSeconds": 240,
    "hideAfterIdleSeconds": 1800,
    "showProject": True,
    "showModel": True,
    "showContext": True,
    "showElapsed": True,
    "modelBadge": True,
    "detailsTemplate": "{title}",
    "stateTemplate": "{model} \u00b7 {context}",
    "idleStateTemplate": "{model} \u00b7 {status}",
    "activeText": "working",
    "idleText": "idle",
    "largeImageKey": "bionic",
    "largeImageText": "LM Studio Bionic \u00b7 {status} \u00b7 {project}",
    "smallImageKey": "",
    "smallImageText": "",
    "cloudBadgeKey": "cloud",
    "localBadgeKey": "local",
    "buttons": [{"label": "LM Studio", "url": "https://lmstudio.ai"}],
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


def load_config(path: Path) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"Could not read {path}: {exc}")
        if not isinstance(loaded, dict):
            raise SystemExit(f"{path} must contain a JSON object.")
        cfg.update({k: v for k, v in loaded.items() if v is not None})
    else:
        try:
            path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            LOG.info("Created default config at %s", path)
        except OSError:
            pass
    return cfg


def resolve_bionic_home(cfg: Dict[str, Any], override: Optional[str]) -> Path:
    candidates: List[Path] = []
    for raw in (override, cfg.get("bionicHome"), os.environ.get("BIONIC_HOME")):
        if raw:
            candidates.append(Path(os.path.expandvars(str(raw))).expanduser())
            break
    if not candidates:
        candidates = [
            Path.home() / ".lmstudio" / "apps" / "bionic",
            Path(os.environ.get("APPDATA", "")) / "LM Studio" / "apps" / "bionic",
        ]
    for home in candidates:
        if (home / "projects").is_dir() or (home / ".internal").is_dir():
            return home
    tried = "\n  ".join(str(c) for c in candidates)
    raise SystemExit(
        "Could not find the Bionic data folder. Tried:\n  "
        + tried
        + "\nSet \"bionicHome\" in config.json or pass --bionic-home."
    )


def resolve_client_id(cfg: Dict[str, Any], override: Optional[str]) -> str:
    for raw in (override, os.environ.get("BIONIC_RPC_CLIENT_ID"), cfg.get("clientId")):
        if raw and str(raw).strip():
            return str(raw).strip()
    return ""


# --------------------------------------------------------------------------
# Bionic activity discovery (read-only)
# --------------------------------------------------------------------------


_UNSET = object()


def project_hint_from_title(title: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Map a Bionic window title to (window found, project name or None).

    Bionic titles look like "Bionic" (default project) or
    "Bionic - Website Validators". None means the default/un-named project.
    """
    if not title:
        return False, None
    text = title.strip()
    lowered = text.casefold()
    if not lowered.startswith("bionic"):
        return False, None
    for separator in (" - ", " \u2013 ", " \u2014 ", " | ", " \u00b7 ", " \u2022 "):
        marker = "bionic" + separator
        if lowered.startswith(marker):
            name = text[len(marker):].strip()
            if name and name.casefold() != "no project":
                return True, name
            return True, None
    return True, None


_user32 = None


def _windows_window_title(pid: int) -> Optional[str]:
    """Return the title of the visible top-level window owned by ``pid``."""
    global _user32
    import ctypes
    from ctypes import wintypes

    if _user32 is None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        _user32 = user32

    titles: List[str] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def _visit(hwnd, _lparam):  # noqa: ANN001
        window_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if window_pid.value != pid or not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if title:
            titles.append(title)
        return True

    _user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.EnumWindows(_visit, 0)
    for title in titles:
        if title.casefold().startswith("bionic"):
            return title
    return titles[0] if titles else None


def _bionic_pid(home: Path) -> int:
    path = home / ".internal" / "http-server.json"
    try:
        return int(json.loads(path.read_text(encoding="utf-8")).get("pid") or 0)
    except (OSError, ValueError, TypeError):
        return 0


class ActiveWindow:
    """Best-effort active Bionic project, read from the main window title.

    Switching projects in Bionic updates the window title (e.g.
    "Bionic - Website Validators"). Windows-only; elsewhere this is a no-op.
    """

    def __init__(self, home: Path):
        self.home = home

    def title(self) -> Optional[str]:
        if os.name != "nt":
            return None
        pid = _bionic_pid(self.home)
        if not pid:
            return None
        return _windows_window_title(pid)

    def project_hint(self) -> Tuple[bool, Optional[str]]:
        return project_hint_from_title(self.title())


_uia_structs = None


def _uia_types():
    global _uia_structs
    if _uia_structs is None:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class VARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", ctypes.c_ushort),
                ("r1", ctypes.c_ushort),
                ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort),
                ("val", ctypes.c_void_p),
                ("pad", ctypes.c_void_p),
            ]

        _uia_structs = (ctypes, wintypes, GUID, VARIANT)
    return _uia_structs


class ChatTabs:
    """Reads Bionic's selected chat tab through Windows UI Automation.

    Bionic does not persist the focused chat anywhere we can read, but its web
    UI exposes chat tabs through UI Automation when accessibility is on. This
    class finds the selected TabItem (e.g. "Website Validators Folder
    Organization") and returns its name. If accessibility is off it briefly
    sets the Windows screen-reader flag to wake Chromium's accessibility tree,
    then restores it.
    """

    CLSID = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
    IID = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
    PROP_CONTROL_TYPE = 30003
    PROP_NAME = 30005
    TABITEM_CONTROL_TYPE = 50019
    SELECTION_ITEM_PATTERN = 10010

    def __init__(self, home: Path):
        self.home = home
        self.available = False
        self._auto = None
        self._cond = None
        self._hwnd = None
        self._last_enable = 0.0

    # -- setup -------------------------------------------------------------

    def _ensure(self) -> bool:
        if os.name != "nt" or self._auto is not None:
            return self._auto is not None
        ctypes, wintypes, GUID, VARIANT = _uia_types()
        ole32 = ctypes.WinDLL("ole32")
        try:
            ole32.CoInitializeEx(None, 0)
            clsid = GUID()
            iid = GUID()
            if ole32.CLSIDFromString(ctypes.c_wchar_p(self.CLSID), ctypes.byref(clsid)) != 0:
                return False
            if ole32.CLSIDFromString(ctypes.c_wchar_p(self.IID), ctypes.byref(iid)) != 0:
                return False
            auto = ctypes.c_void_p()
            if ole32.CoCreateInstance(
                ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(auto)
            ) != 0 or not auto:
                return False
            self._auto = auto
            auto_vt = ctypes.cast(auto, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            create_condition = ctypes.WINFUNCTYPE(
                ctypes.HRESULT,
                ctypes.c_void_p,
                ctypes.c_int,
                VARIANT,
                ctypes.POINTER(ctypes.c_void_p),
            )(auto_vt[23])
            value = VARIANT()
            value.vt = 3  # VT_I4
            value.val = ctypes.c_void_p(self.TABITEM_CONTROL_TYPE)
            cond = ctypes.c_void_p()
            if create_condition(self._auto, self.PROP_CONTROL_TYPE, value, ctypes.byref(cond)) != 0:
                self._auto = None
                return False
            self._cond = cond
        except OSError:
            self._auto = None
            return False
        return True

    def _main_hwnd(self) -> Optional[int]:
        ctypes, wintypes, _, _ = _uia_types()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if self._hwnd and user32.IsWindow(self._hwnd):
            return self._hwnd
        pid = _bionic_pid(self.home)
        if not pid:
            self._hwnd = None
            return None
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        found: List[Tuple[int, int, str]] = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @callback_type
        def _visit(hwnd, _lparam):  # noqa: ANN001
            window_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
            if window_pid.value != pid or not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if not buffer.value.strip():
                return True
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            found.append((area, int(hwnd), buffer.value))
            return True

        try:
            user32.EnumWindows(callback_type(_visit), 0)
        except OSError:
            return None
        if not found:
            self._hwnd = None
            return None
        found.sort(reverse=True)
        self._hwnd = found[0][1]
        return self._hwnd

    def window_present(self) -> bool:
        return self._main_hwnd() is not None

    def _enable_accessibility(self) -> None:
        ctypes, _, _, _ = _uia_types()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        value = ctypes.c_int(0)
        if not user32.SystemParametersInfoW(0x0046, 0, ctypes.byref(value), 0):  # GETSCREENREADER
            return
        if value.value:
            return
        try:
            user32.SystemParametersInfoW(0x0047, 1, None, 0)  # SETSCREENREADER on
            time.sleep(1.0)
        finally:
            user32.SystemParametersInfoW(0x0047, 0, None, 0)  # restore off

    # -- query -------------------------------------------------------------

    def _query(self) -> List[Tuple[str, bool]]:
        if not self._ensure() or self._cond is None:
            return []
        ctypes, wintypes, _, VARIANT = _uia_types()
        oleaut32 = ctypes.WinDLL("oleaut32")
        hwnd = self._main_hwnd()
        if hwnd is None:
            return []
        auto = self._auto
        auto_vt = ctypes.cast(auto, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        element_from_hwnd = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)
        )(auto_vt[6])
        root = ctypes.c_void_p()
        if element_from_hwnd(auto, hwnd, ctypes.byref(root)) != 0 or not root:
            return []
        tabs: List[Tuple[str, bool]] = []
        array = ctypes.c_void_p()
        try:
            root_vt = ctypes.cast(root, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            find_all = ctypes.WINFUNCTYPE(
                ctypes.HRESULT,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )(root_vt[6])
            if find_all(root, 4, self._cond, ctypes.byref(array)) != 0 or not array:
                return []
            arr_vt = ctypes.cast(array, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            length_fn = ctypes.WINFUNCTYPE(
                ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
            )(arr_vt[3])
            get_element = ctypes.WINFUNCTYPE(
                ctypes.HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )(arr_vt[4])
            count = ctypes.c_int(0)
            length_fn(array, ctypes.byref(count))
            for index in range(count.value):
                element = ctypes.c_void_p()
                if get_element(array, index, ctypes.byref(element)) != 0 or not element:
                    continue
                try:
                    element_vt = ctypes.cast(
                        element, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
                    ).contents
                    get_prop = ctypes.WINFUNCTYPE(
                        ctypes.HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(VARIANT)
                    )(element_vt[10])
                    name_var = VARIANT()
                    name = None
                    if get_prop(element, self.PROP_NAME, ctypes.byref(name_var)) == 0:
                        if name_var.vt == 8 and name_var.val:
                            name = ctypes.wstring_at(name_var.val)
                        oleaut32.VariantClear(ctypes.byref(name_var))
                    get_pattern = ctypes.WINFUNCTYPE(
                        ctypes.HRESULT,
                        ctypes.c_void_p,
                        ctypes.c_int,
                        ctypes.POINTER(ctypes.c_void_p),
                    )(element_vt[16])
                    pattern = ctypes.c_void_p()
                    selected = False
                    if get_pattern(element, self.SELECTION_ITEM_PATTERN, ctypes.byref(pattern)) == 0 and pattern:
                        try:
                            pattern_vt = ctypes.cast(
                                pattern, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
                            ).contents
                            get_selected = ctypes.WINFUNCTYPE(
                                ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)
                            )(pattern_vt[6])
                            flag = wintypes.BOOL()
                            if get_selected(pattern, ctypes.byref(flag)) == 0:
                                selected = bool(flag.value)
                        finally:
                            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(pattern_vt[2])(pattern)
                    if name:
                        tabs.append((name, selected))
                finally:
                    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(element_vt[2])(element)
        finally:
            for pointer in (array, root):
                if pointer:
                    pointer_vt = ctypes.cast(
                        pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
                    ).contents
                    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(pointer_vt[2])(pointer)
        return tabs

    def selected_chat_titles(self) -> List[str]:
        if os.name != "nt":
            return []
        tabs = self._query()
        if not tabs and time.time() - self._last_enable > 20:
            self._last_enable = time.time()
            self._enable_accessibility()
            tabs = self._query()
        self.available = bool(tabs)
        return [name for name, selected in tabs if selected and name]


@dataclass
class Activity:
    session_id: str
    title: Optional[str]
    model: Optional[str]
    project: Optional[str]
    updated_ms: int
    started_ms: Optional[int] = None
    model_kind: Optional[str] = None
    context_tokens: Optional[int] = None


def _normalize_title(value: Any) -> str:
    text = _clean_text(value) or ""
    return re.sub(r"\s+", " ", text.casefold()).strip()


def _clean_text(value: Any) -> Optional[str]:
    if not value:
        return None
    text = str(value)
    text = "".join(ch if ch >= " " or ch in "\t" else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip().strip("\"'`")
    return text or None


def prettify_model(raw: Optional[str]) -> str:
    if not raw:
        return ""
    name = str(raw).replace("\\", "/").rstrip("/")
    name = name.rsplit("/", 1)[-1]
    if name.lower().endswith(".gguf"):
        name = name[:-5]
    name = re.sub(r"-\d{5}-of-\d{5}$", "", name)
    return name.strip()


class BionicProvider:
    """Finds the most recently active user-facing Bionic session."""

    SESSION_DB = Path(".internal") / "ng-sessions.sqlite"
    IGNORED_PROGRAMS = {"lmstudio/shell-approval-reviewer", "lmstudio/vision-subagent"}

    def __init__(self, home: Path):
        self.home = home
        self._conns: Dict[Path, sqlite3.Connection] = {}
        self._project_names: Dict[Path, Optional[str]] = {}
        self._session_starts: Dict[str, Optional[int]] = {}

    # -- discovery ---------------------------------------------------------

    def session_dbs(self) -> List[Path]:
        dbs = sorted(self.home.glob("projects/*/.internal/ng-sessions.sqlite"))
        root = self.home / self.SESSION_DB
        if root.is_file():
            dbs.append(root)
        return dbs

    def scan(self, preferred: Any = _UNSET) -> Optional[Activity]:
        candidates: List[Activity] = []
        for db in self.session_dbs():
            act = self._latest_root_session(db)
            if act is not None:
                candidates.append(act)
        if not candidates:
            return None
        if preferred is not _UNSET:
            wanted = (preferred or "").casefold()
            matched = [a for a in candidates if (a.project or "").casefold() == wanted]
            if matched:
                return max(matched, key=lambda a: a.updated_ms)
        return max(candidates, key=lambda a: a.updated_ms)

    # -- sqlite ------------------------------------------------------------

    def _connection(self, db: Path) -> Optional[sqlite3.Connection]:
        con = self._conns.get(db)
        if con is not None:
            return con
        try:
            con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
            con.execute("PRAGMA busy_timeout=2000")
        except sqlite3.Error as exc:
            LOG.debug("Cannot open %s: %s", db, exc)
            return None
        self._conns[db] = con
        return con

    def _drop(self, db: Path) -> None:
        con = self._conns.pop(db, None)
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass

    def _latest_root_session(self, db: Path) -> Optional[Activity]:
        con = self._connection(db)
        if con is None:
            return None
        rows: Iterable[Any] = ()
        try:
            rows = con.execute(
                """
                SELECT session_id, session_name, suggested_session_name,
                       updated_timestamp, session_json
                FROM sessions
                WHERE parent_session_id IS NULL
                  AND is_temporary = 0
                  AND is_transient = 0
                ORDER BY updated_timestamp DESC
                LIMIT 20
                """
            ).fetchall()
        except sqlite3.OperationalError:
            try:
                rows = con.execute(
                    """
                    SELECT session_id, session_name, suggested_session_name,
                           updated_timestamp, session_json
                    FROM sessions
                    WHERE parent_session_id IS NULL
                    ORDER BY updated_timestamp DESC
                    LIMIT 20
                    """
                ).fetchall()
            except sqlite3.Error as exc:
                LOG.debug("Session query failed for %s: %s", db, exc)
                self._drop(db)
                return None
        except sqlite3.Error as exc:
            LOG.debug("Session query failed for %s: %s", db, exc)
            self._drop(db)
            return None

        for row in rows:
            activity = self._activity_from_row(db, con, *row)
            if activity is not None:
                return activity
        return None

    def _activity_from_row(self, db: Path, con: sqlite3.Connection, *row: Any) -> Optional[Activity]:
        sid, name, suggested, ts, raw_json = row
        try:
            data = json.loads(raw_json)
        except (TypeError, ValueError):
            data = {}
        if data.get("programId") in self.IGNORED_PROGRAMS or data.get("subSessionType"):
            return None
        sid = str(sid)
        return Activity(
            session_id=sid,
            title=_clean_text(name) or _clean_text(suggested),
            model=self._model_of(data),
            project=self._project_of(db),
            updated_ms=int(ts or 0),
            started_ms=self._session_start(con, sid),
            model_kind=self._model_kind(data),
            context_tokens=self._context_tokens(data),
        )

    def find_by_tab_title(self, tab_title: str, preferred_project: Any = _UNSET) -> Optional[Activity]:
        """Find the root session whose title matches a UI chat tab name.

        Tab names may carry a status suffix ("... Working"), so match exact
        titles first, then title prefixes. Prefer the active project and the
        most recently updated session when several titles match.
        """
        wanted = _normalize_title(tab_title)
        if not wanted:
            return None
        hint = None if preferred_project is _UNSET else (preferred_project or "")
        best_key: Optional[Tuple[int, int, int]] = None
        best: Optional[Tuple[Path, str]] = None
        for db in self.session_dbs():
            con = self._connection(db)
            if con is None:
                continue
            try:
                rows = con.execute(
                    """
                    SELECT session_id, session_name, suggested_session_name, updated_timestamp
                    FROM sessions
                    WHERE parent_session_id IS NULL
                    """
                ).fetchall()
            except sqlite3.Error:
                self._drop(db)
                continue
            project = self._project_of(db)
            project_ok = 1
            if preferred_project is not _UNSET:
                project_ok = 1 if (project or "").casefold() == hint.casefold() else 0
            for sid, name, suggested, ts in rows:
                titles = [name, suggested]
                if not any(_clean_text(title) for title in titles):
                    titles.append("Unnamed Session")
                for title in titles:
                    normalized = _normalize_title(title)
                    if not normalized:
                        continue
                    if wanted == normalized:
                        rank = 3
                    elif wanted.startswith(normalized + " "):
                        rank = 2
                    elif normalized.startswith(wanted + " "):
                        rank = 1
                    else:
                        continue
                    key = (rank, project_ok, int(ts or 0))
                    if best_key is None or key > best_key:
                        best_key = key
                        best = (db, str(sid))
        if best is None:
            return None
        db, sid = best
        con = self._connection(db)
        if con is None:
            return None
        try:
            row = con.execute(
                """
                SELECT session_id, session_name, suggested_session_name,
                       updated_timestamp, session_json
                FROM sessions WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        return self._activity_from_row(db, con, *row)

    @staticmethod
    def _model_of(data: Dict[str, Any]) -> Optional[str]:
        spec = data.get("modelSpecifier") or {}
        if isinstance(spec, str):
            return spec or None
        if isinstance(spec, dict):
            for key in ("model", "identifier", "indexedModelIdentifier", "path", "repo"):
                value = spec.get(key)
                if value:
                    return str(value)
        return None

    @staticmethod
    def _model_kind(data: Dict[str, Any]) -> Optional[str]:
        spec = data.get("modelSpecifier") or {}
        if not isinstance(spec, dict) or not spec:
            return None
        if "cloud" in str(spec.get("type") or "").lower():
            return "cloud"
        return "local"

    @staticmethod
    def _context_tokens(data: Dict[str, Any]) -> Optional[int]:
        estimate = data.get("contextEstimation")
        if isinstance(estimate, dict):
            total = estimate.get("total")
            if isinstance(total, (int, float)) and total > 0:
                return int(total)
        return None

    def _session_start(self, con: sqlite3.Connection, session_id: str) -> Optional[int]:
        if session_id in self._session_starts:
            return self._session_starts[session_id]
        started: Optional[int] = None
        try:
            row = con.execute(
                """
                SELECT MIN(CAST(json_extract(e.entry_json, '$.createdTimestamp') AS INTEGER))
                FROM session_path_segments s
                JOIN chat_entry_positions p
                  ON p.segment_id = s.segment_id
                 AND p.depth BETWEEN s.start_depth AND s.exit_depth
                JOIN chat_entries e ON e.rowid = p.entry_rowid
                WHERE s.session_id = ?
                  AND json_extract(e.entry_json, '$.createdTimestamp') IS NOT NULL
                """,
                (session_id,),
            ).fetchone()
            if row and row[0]:
                started = int(row[0])
        except sqlite3.Error:
            started = None
        self._session_starts[session_id] = started
        return started

    def _project_of(self, db: Path) -> Optional[str]:
        try:
            project_dir = db.parents[1]
        except IndexError:
            return None
        if project_dir in self._project_names:
            return self._project_names[project_dir]
        name: Optional[str] = None
        meta = project_dir / "project.json"
        if meta.is_file():
            try:
                doc = json.loads(meta.read_text(encoding="utf-8"))
                candidate = _clean_text(doc.get("name"))
                if candidate and candidate.lower() != "no project":
                    name = candidate
            except (OSError, ValueError):
                pass
        self._project_names[project_dir] = name
        return name


# --------------------------------------------------------------------------
# Presence rendering
# --------------------------------------------------------------------------


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:  # type: ignore[override]
        return ""


def _render_template(template: str, values: Dict[str, str]) -> str:
    try:
        text = template.format_map(_SafeDict(values))
    except (KeyError, IndexError, ValueError):
        text = template
    # Drop empty "a · b · c" segments left by missing values.
    parts = [part.strip() for part in text.split("\u00b7")]
    text = " \u00b7 ".join(part for part in parts if part)
    text = re.sub(r"\s+", " ", text).strip(" \u00b7-|,")
    return text


def _limit(text: str, length: int) -> str:
    text = text.strip()
    if len(text) <= length:
        return text
    return text[: length - 1].rstrip() + "\u2026"


def format_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 10_000:
        return f"{round(tokens / 1000)}k"
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}k"
    return str(tokens)


def build_presence(
    activity: Optional[Activity],
    cfg: Dict[str, Any],
    starts: Dict[str, int],
    now_ms: int,
    hide_when_stale: bool = True,
) -> Optional[Dict[str, Any]]:
    """Return a Discord activity dict, or None to clear the presence."""
    if activity is None:
        return None

    idle_ms = max(0, now_ms - activity.updated_ms)
    hide_after = float(cfg.get("hideAfterIdleSeconds") or 0)
    if hide_when_stale and hide_after > 0 and idle_ms > hide_after * 1000:
        return None

    active_window = float(cfg.get("activeWindowSeconds") or 240) * 1000
    working = idle_ms <= active_window

    title = activity.title or "Bionic session"
    model = prettify_model(activity.model) if cfg.get("showModel", True) else ""
    project = activity.project if cfg.get("showProject", True) else ""
    status = str(cfg.get("activeText") or "working") if working else str(cfg.get("idleText") or "idle")
    context = ""
    if cfg.get("showContext", True) and activity.context_tokens:
        context = f"{format_tokens(activity.context_tokens)} ctx"

    values = {
        "title": title,
        "model": model or "",
        "project": project or "",
        "status": status,
        "context": context,
    }
    details = _render_template(str(cfg.get("detailsTemplate") or "{title}"), values) or "Bionic"
    state_template = cfg.get("stateTemplate") or "{model} \u00b7 {status}"
    if not working:
        state_template = cfg.get("idleStateTemplate") or state_template
    state = _render_template(str(state_template), values) or status

    presence: Dict[str, Any] = {"details": _limit(details, 128)}
    if state:
        presence["state"] = _limit(state, 128)
    for key in ("details", "state"):
        if len(presence.get(key, "")) < 2:
            presence[key] = "Bionic"

    if cfg.get("showElapsed", True) and activity.session_id:
        start = activity.started_ms
        if start is None or start > now_ms or now_ms - start > 30 * 24 * 3600 * 1000:
            start = starts.get(activity.session_id)
        if start is None:
            start = now_ms
        starts[activity.session_id] = int(start)
        presence["timestamps"] = {"start": int(start)}
        if len(starts) > 100:  # keep the bookkeeping small
            for key in list(starts)[: len(starts) - 100]:
                del starts[key]

    assets: Dict[str, str] = {}
    if cfg.get("largeImageKey"):
        assets["large_image"] = str(cfg["largeImageKey"])
        large_text = _render_template(str(cfg.get("largeImageText") or ""), values) or "LM Studio Bionic"
        assets["large_text"] = _limit(large_text, 128)

    small_key = str(cfg.get("smallImageKey") or "").strip()
    small_text = str(cfg.get("smallImageText") or "").strip()
    if not small_key and cfg.get("modelBadge", True) and activity.model_kind:
        if activity.model_kind == "cloud":
            small_key = str(cfg.get("cloudBadgeKey") or "cloud")
            small_text = small_text or "Cloud model"
        else:
            small_key = str(cfg.get("localBadgeKey") or "local")
            small_text = small_text or "Local model"
    if small_key:
        assets["small_image"] = small_key
        if small_text:
            assets["small_text"] = _limit(small_text, 128)
    if assets:
        presence["assets"] = assets

    buttons: List[Dict[str, str]] = []
    for entry in cfg.get("buttons") or []:
        if not isinstance(entry, dict):
            continue
        label = _clean_text(entry.get("label"))
        url = str(entry.get("url") or "").strip()
        if label and url.startswith(("http://", "https://")):
            buttons.append({"label": _limit(label, 32), "url": url[:512]})
    if buttons:
        presence["buttons"] = buttons[:2]

    return presence


def describe_presence(presence: Optional[Dict[str, Any]]) -> str:
    if not presence:
        return "clear"
    details = presence.get("details", "")
    state = presence.get("state", "")
    return f"{details!r}" + (f" | {state!r}" if state else "")


# --------------------------------------------------------------------------
# Discord IPC client
# --------------------------------------------------------------------------


class DiscordError(RuntimeError):
    pass


def _ipc_paths() -> List[str]:
    override = os.environ.get("BIONIC_RPC_IPC_PATH")
    if override:
        return [override]

    if os.name == "nt":
        return [rf"\\.\pipe\discord-ipc-{i}" for i in range(10)]

    dirs: List[str] = []
    for var in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP"):
        value = os.environ.get(var)
        if value:
            dirs.append(value)
    dirs.append("/tmp")
    if hasattr(os, "getuid"):
        dirs.append(f"/run/user/{os.getuid()}")
        dirs.append(f"/run/user/{os.getuid()}/snap.discord")
        dirs.append(f"/run/user/{os.getuid()}/app/com.discordapp.Discord")

    paths: List[str] = []
    seen = set()
    for directory in dirs:
        for index in range(10):
            path = os.path.join(directory, f"discord-ipc-{index}")
            if path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _ERROR_IO_PENDING = 997
    _INFINITE = 0xFFFFFFFF
    _WAIT_OBJECT_0 = 0
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPDWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        wintypes.LPDWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        wintypes.LPDWORD,
        wintypes.BOOL,
    ]
    _kernel32.GetOverlappedResult.restype = wintypes.BOOL
    _kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    _kernel32.CancelIoEx.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    class _WindowsPipe:
        """Named-pipe stream using overlapped I/O.

        A blocking ``ReadFile`` on a synchronous pipe handle serializes all I/O
        on that handle, so a pending read makes the next write block forever.
        Overlapped operations let the reader thread and the writer run together.
        """

        def __init__(self, path: str):
            handle = _kernel32.CreateFileW(
                path,
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OVERLAPPED,
                None,
            )
            if handle in (None, 0, _INVALID_HANDLE_VALUE):
                raise ctypes.WinError(ctypes.get_last_error())
            self.path = path
            self._handle = handle
            self._closed = False

        def _transfer(self, operation, buffer, size: int) -> int:  # noqa: ANN001
            event = _kernel32.CreateEventW(None, True, False, None)
            if not event:
                raise ctypes.WinError(ctypes.get_last_error())
            overlapped = _OVERLAPPED()
            overlapped.hEvent = event
            transferred = wintypes.DWORD(0)
            try:
                started = operation(
                    self._handle, buffer, size, ctypes.byref(transferred), ctypes.byref(overlapped)
                )
                if not started:
                    error = ctypes.get_last_error()
                    if error != _ERROR_IO_PENDING:
                        raise ctypes.WinError(error)
                    wait = _kernel32.WaitForSingleObject(event, _INFINITE)
                    if wait != _WAIT_OBJECT_0:
                        _kernel32.CancelIoEx(self._handle, ctypes.byref(overlapped))
                        _kernel32.GetOverlappedResult(
                            self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), True
                        )
                        raise OSError("Discord IPC operation was cancelled.")
                if not _kernel32.GetOverlappedResult(
                    self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), False
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                return transferred.value
            finally:
                _kernel32.CloseHandle(event)

        def read(self, size: int) -> bytes:
            buffer = ctypes.create_string_buffer(size)
            received = self._transfer(_kernel32.ReadFile, buffer, size)
            return buffer.raw[:received]

        def write(self, data: bytes) -> None:
            buffer = ctypes.create_string_buffer(data, len(data))
            written = self._transfer(_kernel32.WriteFile, buffer, len(data))
            if written != len(data):
                raise OSError(f"Short write to the Discord pipe ({written}/{len(data)} bytes).")

        def close(self) -> None:
            if self._closed:
                return
            self._closed = True
            _kernel32.CancelIoEx(self._handle, None)
            _kernel32.CloseHandle(self._handle)


class _Transport:
    """Byte stream over the Discord IPC pipe (Windows) or Unix socket."""

    def __init__(self, path: str):
        self.path = path
        self._sock: Optional[socket.socket] = None
        if os.name == "nt":
            self._pipe = _WindowsPipe(path)
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(path)
            sock.settimeout(None)
            self._sock = sock
            self._file = sock.makefile("rwb", buffering=0)

    def read(self, size: int) -> bytes:
        if os.name == "nt":
            return self._pipe.read(size)
        return self._file.read(size)

    def write(self, data: bytes) -> None:
        if os.name == "nt":
            self._pipe.write(data)
        else:
            self._file.write(data)

    def close(self) -> None:
        if os.name == "nt":
            self._pipe.close()
            return
        try:
            self._file.close()
        except OSError:
            pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass


class DiscordIPC:
    """Minimal Discord RPC client (handshake + SET_ACTIVITY)."""

    def __init__(self, client_id: str, paths: Optional[List[str]] = None):
        self.client_id = str(client_id)
        self.paths = paths or _ipc_paths()
        self.path: Optional[str] = None
        self.connected = False
        self._transport: Optional[_Transport] = None
        self._write_lock = threading.Lock()
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._error: Optional[str] = None

    # -- lifecycle ---------------------------------------------------------

    def connect(self, timeout: float = 5.0) -> str:
        last_error: Optional[BaseException] = None
        for path in self.paths:
            try:
                transport = _Transport(path)
            except OSError as exc:
                last_error = exc
                continue

            self._transport = transport
            self.path = path
            self._ready.clear()
            self._closed.clear()
            self._error = None

            try:
                self._send_frame(0, {"v": 1, "client_id": self.client_id})
            except OSError as exc:
                transport.close()
                self._transport = None
                last_error = exc
                continue

            threading.Thread(target=self._read_loop, name="discord-ipc-reader", daemon=True).start()

            if not self._ready.wait(timeout):
                self.close()
                raise DiscordError("Timed out waiting for Discord to complete the handshake.")
            if self._error:
                message = self._error
                self.close()
                raise DiscordError(message)

            self.connected = True
            LOG.debug("Connected to Discord IPC at %s", path)
            return path

        raise DiscordError(f"Could not connect to Discord (is the desktop app running?). Last error: {last_error}")

    def close(self) -> None:
        self.connected = False
        self._closed.set()
        transport = self._transport
        self._transport = None
        if transport is not None:
            transport.close()
        self._ready.set()

    # -- frames ------------------------------------------------------------

    def _send_frame(self, opcode: int, payload: Dict[str, Any]) -> None:
        if self._transport is None:
            raise DiscordError("Not connected to Discord.")
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        frame = struct.pack("<II", opcode, len(data)) + data
        with self._write_lock:
            assert self._transport is not None
            self._transport.write(frame)

    def _recv_exact(self, size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining > 0:
            transport = self._transport
            if transport is None:
                raise DiscordError("Connection closed.")
            chunk = transport.read(remaining)
            if not chunk:
                raise DiscordError("Connection closed.")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_loop(self) -> None:
        try:
            while not self._closed.is_set():
                header = self._recv_exact(8)
                opcode, length = struct.unpack("<II", header)
                body = self._recv_exact(length) if length else b""

                if opcode == 3:  # PING -> PONG
                    try:
                        payload = json.loads(body) if body else {}
                    except ValueError:
                        payload = {}
                    self._send_frame(4, payload)
                elif opcode == 2:  # CLOSE
                    code = None
                    message = ""
                    try:
                        info = json.loads(body)
                        code = info.get("code")
                        message = str(info.get("message") or "")
                    except ValueError:
                        pass
                    if code == 4000 or "client id" in message.lower():
                        raise DiscordError(
                            "Discord rejected the connection: Invalid Client ID. "
                            "Set your Discord application ID in config.json."
                        )
                    raise DiscordError(f"Discord closed the connection ({code}): {message}".strip())
                elif opcode == 1:  # FRAME
                    try:
                        info = json.loads(body)
                    except ValueError:
                        continue
                    event = info.get("evt")
                    if event == "READY":
                        self._ready.set()
                    elif event == "ERROR":
                        LOG.error("Discord reported an error: %s", info.get("data"))
                    else:
                        data = info.get("data")
                        if isinstance(data, dict) and data.get("message"):
                            LOG.warning("Discord: %s", data.get("message"))
                        elif data is not None:
                            LOG.debug("Discord response to %s: %s", info.get("cmd"), data)
        except Exception as exc:  # noqa: BLE001 - reader must never crash the app
            self._error = str(exc)
            if not self._ready.is_set():
                self._ready.set()
        finally:
            self.connected = False
            self._closed.set()
            self._ready.set()

    # -- commands ----------------------------------------------------------

    def set_activity(self, activity: Optional[Dict[str, Any]], pid: Optional[int] = None) -> None:
        if not self.connected:
            raise DiscordError("Not connected to Discord.")
        self._send_frame(
            1,
            {
                "cmd": "SET_ACTIVITY",
                "args": {"pid": pid or os.getpid(), "activity": activity},
                "nonce": str(uuid.uuid4()),
            },
        )

    def clear(self) -> None:
        if self.connected:
            self.set_activity(None)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


class SingleInstance:
    """Best-effort cross-platform lock so only one bridge runs at a time."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        try:
            fh = open(self.path, "a+b")
        except OSError:
            return True  # cannot create a lock file; do not block the bridge
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()).encode("ascii"))
            fh.flush()
        except OSError:
            pass  # the PID text is informational only
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


def current_activity(
    cfg: Dict[str, Any], provider: BionicProvider
) -> Tuple[Optional[Activity], bool]:
    """Activity for the focused chat when possible, plus whether Bionic is open."""
    window = ActiveWindow(provider.home) if cfg.get("followActiveProject", True) else None
    known, hint = window.project_hint() if window is not None else (False, None)
    if cfg.get("trackFocusedChat", True):
        tabs = ChatTabs(provider.home)
        for title in tabs.selected_chat_titles():
            activity = provider.find_by_tab_title(title, hint if known else _UNSET)
            if activity is not None:
                if activity.title is None:
                    activity = replace(activity, title=_clean_text(title))
                return activity, True
        if tabs.window_present():
            return (provider.scan(hint) if known else provider.scan()), True
    if known:
        return provider.scan(hint), True
    return provider.scan(), False


def cmd_preview(cfg: Dict[str, Any], provider: BionicProvider) -> int:
    activity, window_found = current_activity(cfg, provider)
    payload = build_presence(
        activity, cfg, {}, int(time.time() * 1000), hide_when_stale=not window_found
    )
    if activity is None:
        print("No user-facing Bionic sessions were found.")
    else:
        age = max(0.0, (time.time() * 1000 - activity.updated_ms) / 1000)
        print("Bionic activity:")
        print(f"  Session : {activity.title or '(untitled)'}")
        print(f"  Model   : {prettify_model(activity.model) or '(unknown)'}")
        print(f"  Project : {activity.project or '(none)'}")
        print(f"  Updated : {age:.1f}s ago")
        print()
    print("Rich Presence payload:")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    if payload is None and activity is not None:
        print("(presence would be cleared: session is older than hideAfterIdleSeconds)")
    return 0


def cmd_list(provider: BionicProvider) -> int:
    now_ms = int(time.time() * 1000)
    for db in provider.session_dbs():
        activity = provider._latest_root_session(db)
        if activity is None:
            print(f"{db.parent.parent.name}: (no sessions)")
            continue
        age = (now_ms - activity.updated_ms) / 1000
        print(
            f"{activity.project or '(no project)'}: "
            f"{activity.title or '(untitled)'} | "
            f"{prettify_model(activity.model) or 'unknown model'} | {age:.0f}s ago"
        )
    return 0


def cmd_clear(client_id: str) -> int:
    ipc = DiscordIPC(client_id)
    try:
        ipc.connect()
        ipc.clear()
        LOG.info("Cleared the Bionic presence.")
    except DiscordError as exc:
        LOG.error("%s", exc)
        return 1
    finally:
        ipc.close()
    return 0


def cmd_once(cfg: Dict[str, Any], provider: BionicProvider, client_id: str) -> int:
    activity, window_found = current_activity(cfg, provider)
    payload = build_presence(
        activity, cfg, {}, int(time.time() * 1000), hide_when_stale=not window_found
    )
    ipc = DiscordIPC(client_id)
    try:
        ipc.connect()
        ipc.set_activity(payload)
        LOG.info("Published once: %s", describe_presence(payload))
        time.sleep(1.0)  # give Discord a moment to receive the frame
    except DiscordError as exc:
        LOG.error("%s", exc)
        return 1
    finally:
        ipc.close()
    print("Sent. Note: Discord clears the presence when this process exits; run without --once to keep it live.")
    return 0


def run_bridge(cfg: Dict[str, Any], provider: BionicProvider, client_id: str) -> int:
    lock = SingleInstance(SCRIPT_DIR / ".bionic-rpc.lock")
    if not lock.acquire():
        print("The Bionic RPC bridge is already running in another process; not starting a second copy.")
        return 3

    poll = max(2.0, float(cfg.get("pollSeconds") or 4))
    refresh = max(60.0, float(cfg.get("refreshSeconds") or 300))
    window = ActiveWindow(provider.home) if cfg.get("followActiveProject", True) else None
    tabs = ChatTabs(provider.home) if cfg.get("trackFocusedChat", True) else None
    last_hint: Optional[Tuple[bool, Optional[str]]] = None
    last_session: Optional[str] = None
    starts: Dict[str, int] = {}
    ipc: Optional[DiscordIPC] = None
    last_key: Optional[str] = json.dumps(None)
    force_send = False
    last_sent_at = 0.0
    last_connect_attempt = 0.0
    warned_offline = False
    stop = threading.Event()

    def _handle_signal(signum, frame):  # noqa: ANN001, ARG001
        stop.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_signal)
        except (OSError, ValueError):
            pass

    LOG.info("Bionic home: %s", provider.home)
    LOG.info("Watching for activity every %.0fs (Ctrl+C to stop)", poll)

    try:
        while not stop.is_set():
            now = time.time()
            now_ms = int(now * 1000)
            hint = window.project_hint() if window is not None else (False, None)
            if hint != last_hint:
                LOG.info(
                    "Following active project: %s (window title: %r)",
                    hint[1] or "default",
                    window.title() if window is not None else None,
                )
                last_hint = hint

            activity: Optional[Activity] = None
            if tabs is not None:
                for title in tabs.selected_chat_titles():
                    candidate = provider.find_by_tab_title(
                        title, hint[1] if hint[0] else _UNSET
                    )
                    if candidate is not None:
                        if candidate.title is None:
                            candidate = replace(candidate, title=_clean_text(title))
                        activity = candidate
                        break
            if activity is None:
                activity = provider.scan(hint[1]) if hint[0] else provider.scan()
            if activity is not None and activity.session_id != last_session:
                last_session = activity.session_id
                LOG.info("Following chat: %s", activity.title or "(untitled)")

            window_found = hint[0] or (tabs is not None and tabs.window_present())
            payload = build_presence(activity, cfg, starts, now_ms, hide_when_stale=not window_found)
            key = json.dumps(payload, sort_keys=True)

            if ipc is not None and not ipc.connected:
                ipc.close()
                ipc = None

            if ipc is None and now - last_connect_attempt >= RECONNECT_INTERVAL:
                last_connect_attempt = now
                candidate = DiscordIPC(client_id)
                try:
                    candidate.connect()
                except DiscordError as exc:
                    candidate.close()
                    if not warned_offline:
                        LOG.warning("%s", exc)
                        warned_offline = True
                else:
                    ipc = candidate
                    warned_offline = False
                    force_send = payload is not None
                    LOG.info("Connected to Discord via %s", ipc.path)

            stale = last_sent_at > 0 and now - last_sent_at >= refresh
            if ipc is not None and (force_send or key != last_key or stale):
                if now - last_sent_at < MIN_UPDATE_INTERVAL:
                    pass  # retry on the next tick
                else:
                    try:
                        ipc.set_activity(payload)
                        last_key = key
                        force_send = False
                        last_sent_at = now
                        LOG.info("Presence -> %s", describe_presence(payload))
                    except (DiscordError, OSError) as exc:
                        LOG.warning("Discord update failed: %s", exc)
                        ipc.close()
                        ipc = None

            stop.wait(poll)
    finally:
        if ipc is not None:
            try:
                ipc.clear()
            except (DiscordError, OSError):
                pass
            ipc.close()
        lock.release()
        LOG.info("Stopped.")
    return 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def setup_logging(debug: bool, to_file: bool) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    if sys.stderr is not None:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)
    if to_file:
        try:
            from logging.handlers import RotatingFileHandler

            handler = RotatingFileHandler(LOG_PATH, maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
            handler.setFormatter(formatter)
            root.addHandler(handler)
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bionic_rpc.py",
        description="Show current LM Studio Bionic activity on Discord as Rich Presence.",
    )
    parser.add_argument("--config", metavar="PATH", help="Path to config.json")
    parser.add_argument("--client-id", help="Discord application ID (overrides config)")
    parser.add_argument("--bionic-home", help="Bionic data folder (overrides config)")
    parser.add_argument("--poll", type=float, metavar="SECONDS", help="Poll interval (min 3)")
    parser.add_argument("--preview", action="store_true", help="Print the presence payload and exit")
    parser.add_argument("--list", action="store_true", help="List recent sessions per project and exit")
    parser.add_argument("--once", action="store_true", help="Publish once, then exit (testing)")
    parser.add_argument("--clear", action="store_true", help="Clear the presence and exit")
    parser.add_argument("--debug", action="store_true", help="Verbose logging")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.debug, to_file=not (args.preview or args.list))

    config_path = Path(args.config).expanduser() if args.config else CONFIG_PATH
    cfg = load_config(config_path)
    if args.poll:
        cfg["pollSeconds"] = args.poll

    provider = BionicProvider(resolve_bionic_home(cfg, args.bionic_home))
    client_id = resolve_client_id(cfg, args.client_id)

    if args.preview:
        return cmd_preview(cfg, provider)
    if args.list:
        return cmd_list(provider)

    if not client_id or not client_id.isdigit():
        print(
            "No Discord application ID configured.\n\n"
            "1. Open https://discord.com/developers/applications\n"
            "2. Create an application named \"Bionic\" (that name appears as \"Playing ...\").\n"
            "3. Copy its Application ID into config.json as \"clientId\".\n\n"
            "Run `python bionic_rpc.py --preview` to see what would be shown.",
            file=sys.stderr,
        )
        return 2

    if args.clear:
        return cmd_clear(client_id)
    if args.once:
        return cmd_once(cfg, provider, client_id)
    return run_bridge(cfg, provider, client_id)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
