"""Gyro Fix: make Steam Input read the Ally's gyro axes the right way.

Steam identifies InputPlumber's `deck-uhid` target by product id. For the Ally id
(0x12fd) it treats the controller as a "handheld" and tilts the IMU frame, and its two
gyro code paths — the modern gyro-to-joystick/mouse modes and the legacy `absolute_mouse`
Camera action that Valve's Source layouts use (Portal 2, Half-Life 2, …) — apply that tilt
differently, so no single mount matrix satisfies both. Three modes, chosen in Settings
(measurements behind this are in DEV.md):

- simple: stock override with the mount-matrix y row negated. Modern modes right;
  Source layouts keep Yaw and Roll swapped.
- complex: `gyro_force_handheld_orientation 2` in Steam's steam_dev.cfg (both code
  paths then read the report the same way) plus the y/z rows swapped. Everything right;
  Steam has to be restarted when the line is added or removed.
- deck: composite device renamed so InputPlumber emulates the generic id (0x12f0) with
  the stock matrix. Everything right, but Steam sees a different controller: layouts
  saved for the ROG Ally no longer apply. Only on the measured report layout: the point
  of the mode is that the rename alone is enough, which later layouts no longer give.

The corrections were measured on InputPlumber 0.78; up to 0.81 deck-uhid copies the
mount-matrix output into the report as is. Later versions reorder and negate the axes in
the target (see _LAYOUTS); there the matrix rows are derived so that Steam gets the same
report as with the measured correction, which is not verified on the device and is
reported as such in the status.

The override is *generated* from the installed stock file and stamped with the stock
file's hash, so an InputPlumber update is detected as "stale" and the override is
regenerated instead of silently shadowing a newer stock config with an old copy.
InputPlumber loads /etc/inputplumber/devices.d before /usr/share/inputplumber/devices,
so a same-named file there wins. Only with the `deck-uhid` target; a `ds5` target gets
inverted yaw (simple) or swapped axes (complex) while the fix is on.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from typing import Any

import decky

from .. import inputplumber
from .. import settings as cfg
from ..base import Fix
from ..device import SUPPORTED_BOARDS
from ..shell import run as _run
from ..sysfs import dmi_board

STOCK = "/usr/share/inputplumber/devices/50-rog_xbox_ally.yaml"
OVERRIDE_DIR = "/etc/inputplumber/devices.d"
OVERRIDE = os.path.join(OVERRIDE_DIR, "50-rog_xbox_ally.yaml")
MARKER = "managed-by: ally-fix"
TARGETS_CACHE_S = 10.0

MODES = ("simple", "complex", "deck")
DEFAULT_MODE = "complex"
DECK_NAME = "ASUS ROG Xbox Ally (Deck Emulation)"  # matches no arm in InputPlumber's PID table -> Generic

STEAM_CFG = os.path.join(decky.DECKY_USER_HOME, ".local", "share", "Steam", "steam_dev.cfg")
CONVAR = "gyro_force_handheld_orientation"
CONVAR_LINE = f"{CONVAR} 2"

_ROW = re.compile(r"^([ \t]*)([xyz]):[ \t]*\[\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\][ \t]*$", re.M)
_NAME = re.compile(r"^name:[ \t]*ASUS ROG Xbox Ally[ \t]*$", re.M)
_HASH_LINE = re.compile(r"^# stock-sha256:\s*([0-9a-f]{64})\s*$", re.M)
_LAYOUT_LINE = re.compile(r"^# imu-layout:\s*(\S+)\s*$", re.M)

# How InputPlumber's deck-uhid target writes the IMU vector v = M·raw (M = the config's
# mount-matrix rows) into the report fields (X, Y, Z), by version. The same for gyro and
# accelerometer. (first version, name, measured on the device)
_LAYOUTS = (
    ((0, 0), "xyz", True),     # X = x, Y = y, Z = z
    ((0, 82), "x-zy", False),  # X = x, Y = -z, Z = y   (InputPlumber 8a47f61)
    ((0, 86), "x-yz", False),  # X = x, Y = -y, Z = z   (InputPlumber b3599bd)
)
_MEASURED = "xyz"
# Mount-matrix rows (y, z) per layout and mode; x is always [1, 0, 0]. A mode missing
# from a layout is not offered there. The rows are
# absolute (the config matrix replaces the sensor's own, it does not compose with it), so
# they do not depend on what the stock config ships (0.82-0.84 ship a different matrix).
# For "xyz" these are the measured corrections R; for a layout T they are T⁻¹·R, so the
# report Steam reads is the same.
_ROW_X = (1, 0, 0)
_STOCK_Y, _STOCK_Z = (0, -1, 0), (0, 0, -1)
_ROWS: dict[str, dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]]] = {
    "xyz": {"simple": ((0, 1, 0), _STOCK_Z), "complex": ((0, 0, -1), (0, -1, 0)), "deck": (_STOCK_Y, _STOCK_Z)},
    "x-zy": {"simple": ((0, 0, -1), (0, -1, 0)), "complex": ((0, -1, 0), (0, 0, 1))},
    "x-yz": {"simple": (_STOCK_Y, _STOCK_Z), "complex": ((0, 0, 1), (0, -1, 0))},
}


def _modes_for(layout: str) -> tuple[str, ...]:
    return tuple(m for m in MODES if m in _ROWS[layout])


def _layout_for(version: str | None) -> tuple[str, bool]:
    """(layout name, measured). An unknown version is taken as the measured layout."""
    if not version:
        return _MEASURED, True
    try:
        ver = tuple(int(p) for p in version.split(".")[:2])
    except ValueError:
        return _MEASURED, True
    name, measured = _MEASURED, True
    for first, n, m in _LAYOUTS:
        if ver >= first:
            name, measured = n, m
    return name, measured


def _current_layout() -> str:
    return _layout_for(inputplumber.version())[0]

DBUS_DEST = "org.shadowblip.InputPlumber"
COMPOSITE_IFACE = "org.shadowblip.Input.CompositeDevice"
_COMPOSITE_RE = re.compile(r"^/org/shadowblip/InputPlumber/CompositeDevice\d+$", re.M)


def _row(r: tuple[int, int, int]) -> str:
    return f"[{r[0]}, {r[1]}, {r[2]}]"


def _patch(stock_text: str, mode: str, layout: str = _MEASURED) -> str:
    """Stock config with the changes a mode needs under the given report layout: the
    mount-matrix rows set to the mode's values (a row already equal is left byte for
    byte), plus the rename in Deck Emulation. Raises if the stock file does not have
    exactly one x, y and z matrix row or the name line (upstream changed; the fix may be
    obsolete)."""
    if mode not in MODES:
        raise ValueError(f"unknown gyro mode {mode!r}")
    if mode not in _ROWS[layout]:
        raise RuntimeError(f"{_MODE_LABEL[mode]} is not available with this InputPlumber version; pick another mode")
    y, z = _ROWS[layout][mode]
    want = {"x": _ROW_X, "y": y, "z": z}
    rows = list(_ROW.finditer(stock_text))
    ok = sorted(m.group(2) for m in rows) == ["x", "y", "z"]
    text = stock_text
    if ok:
        for m in sorted(rows, key=lambda m: m.start(), reverse=True):
            axis = m.group(2)
            if tuple(int(m.group(i)) for i in (3, 4, 5)) != want[axis]:
                text = text[:m.start()] + f"{m.group(1)}{axis}: {_row(want[axis])}" + text[m.end():]
    if ok and mode == "deck":
        text, n = _NAME.subn(f"name: {DECK_NAME}", text, count=1)
        ok = n == 1
    if not ok:
        raise RuntimeError("stock config has no line to patch for this mode; upstream changed, fix may be obsolete")
    return text


_MODE_LABEL = {"simple": "Simple", "complex": "Complex", "deck": "Deck Emulation"}

_MODE_NOTE = {
    "simple": "the IMU mount-matrix y row is negated (Simple mode)",
    "complex": "the IMU mount-matrix y and z rows are swapped (Complex mode, with\n"
               "# gyro_force_handheld_orientation 2 in Steam's steam_dev.cfg)",
    "deck": "the composite device is renamed so InputPlumber emulates the generic\n"
            "# Steam Controller product id (Deck Emulation mode)",
}


def _derived_note(mode: str, layout: str) -> str:
    y, z = _ROWS[layout][mode]
    what = f"mount matrix x: {_row(_ROW_X)}, y: {_row(y)}, z: {_row(z)}"
    note = f"{what} ({mode} mode"
    if mode == "complex":
        note += ", with gyro_force_handheld_orientation 2 in Steam's steam_dev.cfg"
    return note + f";\n# derived for InputPlumber's {layout} IMU report layout, not measured on the device)"


def _render(stock_text: str, stock_hash: str, mode: str, layout: str = _MEASURED) -> str:
    patched = _patch(stock_text, mode, layout)
    if layout == _MEASURED:  # byte-identical to what earlier plugin versions wrote
        layout_line, note = "", _MODE_NOTE[mode]
    else:
        layout_line, note = f"# imu-layout: {layout}\n", _derived_note(mode, layout)
    change = "Only change" if layout == _MEASURED else "Set"
    header = (
        f"# {MARKER}\n"
        f"# stock-sha256: {stock_hash}\n"
        f"# mode: {mode}\n"
        f"{layout_line}"
        "# Generated by the Ally Fix Decky plugin from the stock InputPlumber config.\n"
        f"# {change}: {note}. Delete this file to return to stock.\n\n"
    )
    return header + patched


def _body(text: str) -> str:
    """Config text without comments and blank lines (to recognise a hand-made copy of
    one of our modes)."""
    return "\n".join(l.rstrip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#"))


class GyroFix(Fix):
    id = "gyro"
    title = "Gyro Fix"

    # --- options -------------------------------------------------------
    @property
    def mode(self) -> str:
        """Selected mode. Until one is chosen explicitly, a hand-made override that matches
        one of our modes defines it — so the UI and apply() agree on what enabling does."""
        if not cfg.get(self.id, "mode_chosen", False):
            # A stored "mode" without mode_chosen is only a copy of an old default.
            return self._adoptable_mode() or DEFAULT_MODE
        m = cfg.get(self.id, "mode", DEFAULT_MODE)
        return m if m in MODES else DEFAULT_MODE

    async def migrate(self) -> None:
        # The default was Simple before. A fix that is on with a mode nobody picked keeps
        # running in it: moving into Complex needs a Steam restart nobody agreed to.
        if self.enabled and not cfg.get(self.id, "mode_chosen", False):
            keep = self._adoptable_mode() or cfg.stored(self.id).get("mode", "simple")
            keep = keep if keep in MODES else "simple"
            cfg.update(self.id, {"mode": keep, "mode_chosen": True})
            decky.logger.info("[gyro] mode %s kept (was the default when the fix was enabled)", keep)

    def set_options(self, opts: dict[str, Any]) -> None:
        mode = opts.get("mode")
        if mode in _modes_for(_current_layout()):
            cfg.update(self.id, {"mode": mode, "mode_chosen": True})

    _lock: asyncio.Lock | None = None

    def _serialized(self) -> asyncio.Lock:
        # apply/revert both touch the override, steam_dev.cfg and restart InputPlumber;
        # a toggle during a mode change must wait, not interleave.
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # --- override inspection --------------------------------------------
    @staticmethod
    def _override_text() -> str | None:
        try:
            with open(OVERRIDE, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None
        except ValueError:  # not UTF-8: treat as a foreign file, never crash status()
            return "\ufffd"

    def _override_state(self) -> str:
        """'absent' | 'foreign' | 'adoptable' | 'stale' | 'mismatch' | 'current'

        adoptable: not ours, but a plain copy of the stock file with exactly one of our
        mode edits (e.g. put there by hand while testing) — safe to overwrite.
        mismatch: ours and up to date with stock, but not the selected mode.
        """
        text = self._override_text()
        if text is None:
            return "absent"
        if not os.path.exists(STOCK):
            return "stale" if MARKER in text else "foreign"
        if MARKER not in text:
            try:
                with open(STOCK, "r", encoding="utf-8") as f:
                    stock_text = f.read()
                layout = _current_layout()
                if any(_body(text) == _body(_patch(stock_text, m, layout)) for m in _modes_for(layout)):
                    return "adoptable"
            except (OSError, RuntimeError):
                pass
            return "foreign"
        m = _HASH_LINE.search(text)
        if not m or m.group(1) != inputplumber.sha256(STOCK):
            return "stale"
        # Written for another report layout (InputPlumber updated, stock config unchanged).
        lm = _LAYOUT_LINE.search(text)
        layout = _current_layout()
        if (lm.group(1) if lm else _MEASURED) != layout:
            return "stale"
        try:
            with open(STOCK, "r", encoding="utf-8") as f:
                expected = _render(f.read(), m.group(1), self.mode, layout)
        except (OSError, RuntimeError):
            # Stock is current but cannot be patched for the selected mode: apply() will
            # report that; the override that is there keeps working meanwhile.
            return "mismatch"
        return "current" if text == expected else "mismatch"

    def _adoptable_mode(self) -> str | None:
        """Which mode a hand-made override corresponds to (None if not adoptable)."""
        text = self._override_text()
        if text is None:
            return None
        try:
            with open(STOCK, "r", encoding="utf-8") as f:
                stock_text = f.read()
            layout = _current_layout()
            for m in _modes_for(layout):
                if _body(text) == _body(_patch(stock_text, m, layout)):
                    return m
        except (OSError, RuntimeError):
            pass
        return None

    # --- steam_dev.cfg ----------------------------------------------------
    @staticmethod
    def _cfg_text() -> str | None:
        try:
            with open(STEAM_CFG, "r", encoding="utf-8", newline="") as f:
                return f.read()
        except OSError:
            return None
        except ValueError:
            raise RuntimeError(f"{STEAM_CFG} is not UTF-8; not touching it") from None

    @staticmethod
    def _is_ours(line: str) -> bool:
        return line.split() == [CONVAR, "2"]

    @classmethod
    def _cfg_has_convar(cls) -> bool:
        try:
            text = cls._cfg_text() or ""
        except RuntimeError:
            return False
        return any(cls._is_ours(l) for l in text.splitlines())

    def _cfg_set(self, present: bool) -> bool:
        """Add or remove our ConVar line. steam_dev.cfg is shared with other tools (download
        tweaks, other plugins): every other line is kept byte for byte, line endings
        included, the file's owner and mode are preserved, and it is deleted only when
        nothing but our line was in it. A different value someone else set is replaced in
        place and put back when our line goes. Returns True if the file changed. Steam reads
        the file only at start-up; the UI asks for a restart before calling us."""
        text = self._cfg_text()
        if text is None and not present:
            return False
        cur = (text or "").splitlines(keepends=True)
        ours = [i for i, l in enumerate(cur) if self._is_ours(l)]
        theirs = [i for i, l in enumerate(cur) if l.split()[:1] == [CONVAR] and not self._is_ours(l)]

        def eol(line: str) -> str:
            return "\r\n" if line.endswith("\r\n") else "\n"

        if present:
            if ours:
                return False  # already there, wherever it is
            new = list(cur)
            if theirs:
                cfg.set(self.id, "steam_cfg_prev", cur[theirs[0]].rstrip("\r\n"))
                new[theirs[0]] = CONVAR_LINE + eol(cur[theirs[0]])
                new = [l for i, l in enumerate(new) if i not in theirs[1:]]
            else:
                cfg.set(self.id, "steam_cfg_prev", "")  # nothing of theirs to put back later
                nl = next((eol(l) for l in new if l.endswith("\n")), "\n")
                if new and not new[-1].endswith(("\n", "\r")):
                    new[-1] += nl
                new.append(CONVAR_LINE + nl)
        else:
            if not ours:
                cfg.set(self.id, "steam_cfg_prev", "")  # line already gone (by hand); nothing to restore
                return False
            prev = str(cfg.get(self.id, "steam_cfg_prev", "") or "")
            new = list(cur)
            drop = ours
            if prev and not theirs:
                new[ours[0]] = prev + eol(cur[ours[0]])
                drop = ours[1:]
            new = [l for i, l in enumerate(new) if i not in drop]
            cfg.set(self.id, "steam_cfg_prev", "")
        body = "".join(new)
        steam_dir = os.path.dirname(STEAM_CFG)
        if not os.path.isdir(steam_dir):
            raise RuntimeError(f"Steam directory not found: {steam_dir}")
        if not body.strip():
            os.remove(STEAM_CFG)
        else:
            st = os.stat(STEAM_CFG) if text is not None else os.stat(steam_dir)
            mode = st.st_mode & 0o777 if text is not None else 0o644
            tmp = STEAM_CFG + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write(body)
            os.chmod(tmp, mode)
            os.chown(tmp, st.st_uid, st.st_gid)
            os.replace(tmp, STEAM_CFG)
        decky.logger.info("[gyro] %s %s in %s", "wrote" if present else "removed", CONVAR, STEAM_CFG)
        return True

    # --- InputPlumber ----------------------------------------------------
    async def _composite_path(self) -> str | None:
        """Find the composite device that is the Ally itself (by its Name)."""
        code, out = await _run("busctl", "--system", "tree", "--list", DBUS_DEST, timeout=5)
        if code != 0:
            return None
        paths = _COMPOSITE_RE.findall(out)
        for path in paths:
            c, o = await _run("busctl", "--system", "get-property", DBUS_DEST, path, COMPOSITE_IFACE, "Name", timeout=5)
            if c == 0 and "ally" in o.lower():
                return path
        return paths[0] if paths else None

    async def _target_types(self) -> list[str]:
        composite = await self._composite_path()
        if composite is None:
            return []
        code, out = await _run("busctl", "--system", "get-property", DBUS_DEST, composite,
                               COMPOSITE_IFACE, "TargetDevices", timeout=5)
        if code != 0:
            # Transient while InputPlumber restarts (object not yet exported) — not worth a warning.
            decky.logger.debug("[gyro] busctl TargetDevices failed (%d): %s", code, out[:300])
            return []
        types: list[str] = []
        decky.logger.debug("[gyro] TargetDevices raw: %r", out[:300])
        for path in re.findall(r'"([^"]+)"', out):
            c, o = await _run("busctl", "--system", "get-property", DBUS_DEST, path,
                              "org.shadowblip.Input.Target", "DeviceType", timeout=5)
            decky.logger.debug("[gyro] DeviceType %s -> %d %r", path, c, o[:200])
            if c == 0:
                t = re.findall(r'"([^"]+)"', o)
                if t:
                    types.append(t[0])
        return types

    async def _restart_inputplumber(self) -> None:
        await inputplumber.restart("gyro")

    # --- Fix interface ---------------------------------------------------
    def supported(self) -> tuple[bool, str]:
        board = dmi_board()
        if board not in SUPPORTED_BOARDS:
            return False, f"verified only on ROG Xbox Ally X (board {board or 'unknown'})"
        if not os.path.exists(STOCK):
            return False, "InputPlumber config for ROG Xbox Ally not found"
        if shutil.which("systemctl") is None:
            return False, "systemctl not available"
        return True, ""

    def is_applied(self) -> bool:
        return self._override_state() == "current" and self._cfg_has_convar() == (self.mode == "complex")

    def status(self):  # type: ignore[override]
        st = super().status()
        if st.state in ("applied", "not_applied"):
            ov = self._override_state()
            if ov == "stale":
                st.state = "stale"
                st.message = "InputPlumber was updated; the override needs to be regenerated"
            elif ov == "foreign":
                st.state = "error"
                st.message = f"{OVERRIDE} exists but was not created by Ally Fix"
        ver = inputplumber.version()
        layout, measured = _layout_for(ver)
        if st.state in ("applied", "not_applied", "stale") and not st.message:
            if ver is None:
                st.message = "InputPlumber version unknown: the axis correction for 0.78 is used"
            elif not measured:
                st.message = (f"Not verified on InputPlumber {ver}: it changed how it reports the gyro axes, "
                              "the correction is derived from its source, not measured")
        return st

    async def apply(self) -> None:
        async with self._serialized():
            await self._apply()

    async def revert(self) -> None:
        async with self._serialized():
            await self._revert()

    async def _apply(self) -> None:
        state = self._override_state()
        if state == "foreign":
            raise RuntimeError(f"{OVERRIDE} exists and is not managed by Ally Fix; remove it manually first")
        if state == "adoptable" and not cfg.get(self.id, "mode_chosen", False):
            # A hand-made copy of one of our modes and no mode picked yet: `mode` already
            # reports it; persist it as chosen so it survives the override being rewritten.
            decky.logger.info("[gyro] adopting mode %s from the existing override", self.mode)
            cfg.update(self.id, {"mode": self.mode, "mode_chosen": True})
        stock_hash = inputplumber.sha256(STOCK)
        with open(STOCK, "r", encoding="utf-8") as f:
            stock_text = f.read()
        layout = _current_layout()
        try:
            text = _render(stock_text, stock_hash, self.mode, layout)
        except RuntimeError:
            if state == "stale":
                # Never leave an outdated full copy shadowing a newer stock config.
                os.remove(OVERRIDE)
                decky.logger.warning("[gyro] stock config changed and cannot be patched; stale override removed")
                await self._restart_inputplumber()
            raise
        if self._override_text() != text:
            os.makedirs(OVERRIDE_DIR, mode=0o755, exist_ok=True)
            tmp = OVERRIDE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(tmp, 0o644)
            os.replace(tmp, OVERRIDE)
            decky.logger.info("[gyro] override written to %s (mode %s, imu layout %s)", OVERRIDE, self.mode, layout)
            await self._restart_inputplumber()
        else:
            decky.logger.info("[gyro] override already current (mode %s)", self.mode)
        self._cfg_set(self.mode == "complex")

    async def _revert(self) -> None:
        state = self._override_state()
        err: Exception | None = None
        if state == "foreign":
            err = RuntimeError(f"{OVERRIDE} is not managed by Ally Fix; not removing it")
        try:
            if state not in ("foreign", "absent"):
                os.remove(OVERRIDE)
                decky.logger.info("[gyro] override removed")
                await self._restart_inputplumber()
        finally:
            self._cfg_set(False)
        if err:
            raise err

    def details(self) -> dict[str, Any]:
        return {
            "board": dmi_board(),
            "override": self._override_state(),
            "override_path": OVERRIDE,
            "mode": self.mode,
            "inputplumber": inputplumber.version(),
            "imu_layout": _current_layout(),
            "modes": list(_modes_for(_current_layout())),
            "steam_cfg": STEAM_CFG,
            "steam_cfg_present": self._cfg_has_convar(),
        }

    _targets_cache: tuple[float, list[str]] = (0.0, [])

    async def details_async(self) -> dict[str, Any]:
        d = self.details()
        now = time.monotonic()
        ts, cached = self._targets_cache
        if now - ts < TARGETS_CACHE_S:
            targets = cached
        else:
            targets = await self._target_types()
            self._targets_cache = (now, targets)
        d["targets"] = targets
        d["deck_uhid"] = "deck-uhid" in targets
        return d
    # Plugin start already runs reapply_if_enabled() for every fix (main.py), which
    # regenerates a stale or wrong-mode override; no extra start_background hook needed.
