"""Steam game auto-detection, UE4SS GameJackBridge mod install/uninstall, and launcher helper
for PUKEY GODDESS SHOT TRICK (UE 5.8).

Safe for both source execution and PyInstaller frozen bundles.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

GAME_DIR_NAME = "PUKEY_GODDESS_SHOT_TRICK"
GAME_EXE_NAME = "PUKEY_GODDESS_SHOT_TRICK.exe"
GAME_PROCESS_NAMES = (
    "PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe",
    "PUKEY_GODDESS_SHOT_TRICK.exe",
)
MOD_NAME = "GameJackBridge"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS")) if is_frozen() else Path(__file__).resolve().parent
    return base / rel


def _steam_library_paths() -> list[Path]:
    libs: list[Path] = []
    steam_root: Path | None = None

    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                val, _ = winreg.QueryValueEx(key, "SteamPath")
                if val:
                    steam_root = Path(str(val))
        except Exception:
            pass
    else:
        for cand in (
            Path.home() / ".local" / "share" / "Steam",
            Path.home() / ".steam" / "steam",
        ):
            if cand.is_dir():
                steam_root = cand
                break

    if steam_root is not None:
        libs.append(steam_root)
        vdf = steam_root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                    raw_path = m.group(1).replace("\\\\", "\\")
                    p = Path(raw_path)
                    if p not in libs:
                        libs.append(p)
            except Exception:
                pass

    if os.name == "nt":
        fallbacks: tuple[Path, ...] = (
            Path(r"C:\Program Files (x86)\Steam"),
            Path(r"C:\Program Files\Steam"),
            Path(r"D:\SteamLibrary"),
            Path(r"E:\SteamLibrary"),
            Path(r"F:\SteamLibrary"),
        )
    else:
        fallbacks = ()

    for fallback in fallbacks:
        if fallback not in libs:
            libs.append(fallback)
    return libs


def find_game_dir() -> Path | None:
    for lib in _steam_library_paths():
        cand = lib / "steamapps" / "common" / GAME_DIR_NAME
        if cand.is_dir() and (cand / GAME_EXE_NAME).is_file():
            return cand
    return None


def _resolve_game_dir(game_dir: str | None = None) -> Path | None:
    if game_dir and str(game_dir).strip():
        return Path(str(game_dir).strip())
    return find_game_dir()


def ue4ss_mods_dir(gdir: Path) -> Path:
    return gdir / GAME_DIR_NAME / "Binaries" / "Win64" / "ue4ss" / "Mods"


def find_ipc_dir(game_dir: str | None = None) -> Path:
    gdir = _resolve_game_dir(game_dir)
    if gdir is not None:
        return ue4ss_mods_dir(gdir) / MOD_NAME / "ipc"
    return (
        Path(r"C:\Program Files\Steam\steamapps\common")
        / GAME_DIR_NAME
        / GAME_DIR_NAME
        / "Binaries"
        / "Win64"
        / "ue4ss"
        / "Mods"
        / MOD_NAME
        / "ipc"
    )


def _is_mod_enabled_in_mods_txt(mods_txt: Path) -> bool:
    if not mods_txt.is_file():
        return False
    try:
        for line in mods_txt.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(rf"^\s*{re.escape(MOD_NAME)}\s*:\s*(\d+)", line)
            if m:
                return m.group(1) == "1"
    except Exception:
        pass
    return False


def _set_mods_txt_entry(mods_txt: Path, enabled: bool) -> None:
    lines: list[str] = []
    if mods_txt.is_file():
        lines = mods_txt.read_text(encoding="utf-8", errors="ignore").splitlines()
    found = False
    updated: list[str] = []
    target_val = "1" if enabled else "0"
    for line in lines:
        if re.match(rf"^\s*{re.escape(MOD_NAME)}\s*:", line):
            found = True
            updated.append(f"{MOD_NAME} : {target_val}")
        else:
            updated.append(line)
    if not found and enabled:
        updated.append(f"{MOD_NAME} : 1")
    mods_txt.parent.mkdir(parents=True, exist_ok=True)
    mods_txt.write_text("\n".join(updated) + "\n", encoding="ascii", errors="ignore")


def _is_game_running() -> bool:
    if os.name != "nt":
        return False
    try:
        # Use /FO CSV so Windows does not truncate long UE5 Shipping exe names at 25 chars.
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=5,
        )
        out = (res.stdout or "").lower()
        return any(f'"{name.lower()}"' in out for name in GAME_PROCESS_NAMES)
    except Exception:
        return False


def mod_status(game_dir: str | None = None) -> dict[str, Any]:
    gdir = _resolve_game_dir(game_dir)
    if gdir is None:
        return {
            "game_dir": "",
            "exe_exists": False,
            "ue4ss_installed": False,
            "ue4ss_mods_dir": "",
            "installed": False,
            "enabled": False,
            "ipc_dir": "",
            "game_running": _is_game_running(),
            "is_frozen": is_frozen(),
        }
    exe_exists = (gdir / GAME_EXE_NAME).is_file()
    mods_dir = ue4ss_mods_dir(gdir)
    ue4ss_ok = mods_dir.is_dir()
    dst_main = mods_dir / MOD_NAME / "scripts" / "main.lua"
    mods_txt = mods_dir / "mods.txt"
    enabled = _is_mod_enabled_in_mods_txt(mods_txt)
    installed = ue4ss_ok and dst_main.is_file() and enabled
    return {
        "game_dir": str(gdir),
        "exe_exists": exe_exists,
        "ue4ss_installed": ue4ss_ok,
        "ue4ss_mods_dir": str(mods_dir),
        "installed": installed,
        "enabled": enabled,
        "ipc_dir": str(mods_dir / MOD_NAME / "ipc"),
        "game_running": _is_game_running(),
        "is_frozen": is_frozen(),
    }


def install_mod(game_dir: str | None = None) -> dict[str, Any]:
    gdir = _resolve_game_dir(game_dir)
    if gdir is None or not (gdir / GAME_EXE_NAME).is_file():
        raise FileNotFoundError(
            "未自动检测到 Steam《酒鬼女神的酒诡》(PUKEY_GODDESS_SHOT_TRICK) 目录，请确认已安装游戏或手动传入路径。"
        )
    mods_dir = ue4ss_mods_dir(gdir)
    if not mods_dir.is_dir():
        raise FileNotFoundError(
            f"未检测到 UE4SS Mods 目录：{mods_dir}\n"
            "请先将 RE-UE4SS 解压到游戏 Binaries\\Win64 目录后再安装 GameJackBridge。"
        )

    src_scripts = resource_path(f"ue4ss_mod/{MOD_NAME}/scripts")
    if not src_scripts.is_dir() or not (src_scripts / "main.lua").is_file():
        raise FileNotFoundError(f"缺少桥接脚本目录: {src_scripts}")

    dst_mod = mods_dir / MOD_NAME
    dst_scripts = dst_mod / "scripts"
    dst_ipc = dst_mod / "ipc"
    dst_scripts.mkdir(parents=True, exist_ok=True)
    dst_ipc.mkdir(parents=True, exist_ok=True)

    for src_file in src_scripts.iterdir():
        if src_file.is_file():
            shutil.copy2(src_file, dst_scripts / src_file.name)

    _set_mods_txt_entry(mods_dir / "mods.txt", enabled=True)
    return mod_status(str(gdir))


def uninstall_mod(game_dir: str | None = None) -> dict[str, Any]:
    gdir = _resolve_game_dir(game_dir)
    if gdir is None:
        return mod_status(None)
    mods_dir = ue4ss_mods_dir(gdir)
    if mods_dir.is_dir():
        _set_mods_txt_entry(mods_dir / "mods.txt", enabled=False)
        dst_mod = mods_dir / MOD_NAME
        if dst_mod.is_dir():
            shutil.rmtree(dst_mod, ignore_errors=True)
    return mod_status(str(gdir))


def launch_game(game_dir: str | None = None, auto_install: bool = True) -> dict[str, Any]:
    gdir = _resolve_game_dir(game_dir)
    if gdir is None or not (gdir / GAME_EXE_NAME).is_file():
        raise FileNotFoundError("未找到 PUKEY_GODDESS_SHOT_TRICK.exe。")
    if auto_install:
        install_mod(str(gdir))
    already = _is_game_running()
    if not already:
        subprocess.Popen([str(gdir / GAME_EXE_NAME)], cwd=str(gdir))
    st = mod_status(str(gdir))
    st["launched"] = not already
    st["already_running"] = already
    return st


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJackBridge Mod Manager for PUKEY GODDESS SHOT TRICK")
    parser.add_argument("command", choices=["status", "install", "uninstall", "launch"], help="Action to run")
    parser.add_argument("--game-dir", default="", help="Optional explicit game root directory")
    args = parser.parse_args()

    gdir = args.game_dir or None
    try:
        if args.command == "status":
            res = mod_status(gdir)
        elif args.command == "install":
            res = install_mod(gdir)
        elif args.command == "uninstall":
            res = uninstall_mod(gdir)
        else:
            res = launch_game(gdir, auto_install=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
