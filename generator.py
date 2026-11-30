import concurrent.futures
import hashlib
import json
import math
import os
import random
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional, Union
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter
import numpy as np

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

BOORU_SOURCES = {
    "xbooru": {
        "name": "Xbooru (Без API ключей / NSFW)",
        "api_url": "https://xbooru.com/index.php",
        "api_type": "gelbooru",
        "requires_auth": False
    },
    "yande": {
        "name": "Yande.re (Высокое качество / Аниме)",
        "api_url": "https://yande.re/post.json",
        "api_type": "moebooru",
        "requires_auth": False
    },
    "konachan": {
        "name": "Konachan (Обои и арт)",
        "api_url": "https://konachan.com/post.json",
        "api_type": "moebooru",
        "requires_auth": False
    },
    "safebooru": {
        "name": "Safebooru (SFW / Без 18+)",
        "api_url": "https://safebooru.org/index.php",
        "api_type": "gelbooru",
        "requires_auth": False
    },
    "rule34": {
        "name": "Rule34.xxx (Требует User ID и API Key)",
        "api_url": "https://api.rule34.xxx/index.php",
        "api_type": "gelbooru",
        "requires_auth": True
    }
}


def calculate_dhash(img: Image.Image, hash_size: int = 8) -> int:
    """Вычисляет 64-битный perceptual hash (dHash)."""
    resized = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BOX)
    pixels = list(resized.getdata())
    diff = 0
    bit_pos = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            left = pixels[row_start + col]
            right = pixels[row_start + col + 1]
            if left > right:
                diff |= (1 << bit_pos)
            bit_pos += 1
    return diff


def is_visual_duplicate(new_hash: int, existing_hashes: list[int], threshold: int = 4) -> bool:
    """Проверяет расстояние Хэмминга между хэшами (<= 4 бит разницы — визуальный дубликат)."""
    for h in existing_hashes:
        dist = bin(new_hash ^ h).count("1")
        if dist <= threshold:
            return True
    return False


def to_file_uri(file_path: str) -> str:
    """Преобразует локальный путь в корректный file:/// URI для Tabletop Simulator."""
    p = Path(file_path).resolve().as_posix()
    return f"file:///{p}"


def get_tts_cache_filename(url: str) -> str:
    """Вычисляет имя файла в кэше Tabletop Simulator (Mods/Images) по алгоритму TTS:
    все не-буквенно-цифровые символы удаляются, расширение добавляется через точку."""
    base, ext = os.path.splitext(url)
    ext = ext.lstrip(".")
    clean = re.sub(r'[^a-zA-Z0-9]', '', url)
    return f"{clean}.{ext}" if ext else clean


def get_tts_mods_images_dir(saves_dir: Optional[Union[str, Path]] = None) -> Path:
    """Возвращает путь к папке кэша Tabletop Simulator (Mods/Images)."""
    if saves_dir:
        p = Path(saves_dir)
        if p.name.lower() == "saves":
            mods_dir = p.parent / "Mods" / "Images"
        elif p.name.lower() == "saved objects":
            mods_dir = p.parent.parent / "Mods" / "Images"
        elif (p / "Mods" / "Images").exists() or (p.parent / "Mods" / "Images").exists():
            mods_dir = p / "Mods" / "Images" if (p / "Mods" / "Images").exists() else p.parent / "Mods" / "Images"
        else:
            mods_dir = Path.home() / "Documents" / "My Games" / "Tabletop Simulator" / "Mods" / "Images"
    else:
        mods_dir = Path.home() / "Documents" / "My Games" / "Tabletop Simulator" / "Mods" / "Images"
    mods_dir.mkdir(parents=True, exist_ok=True)
    return mods_dir


def get_tts_mods_raw_dir(saves_dir: Optional[Union[str, Path]] = None) -> Path:
    """Возвращает путь к папке сырого кэша Tabletop Simulator (Mods/Images Raw)."""
    mods_img = get_tts_mods_images_dir(saves_dir)
    raw_dir = mods_img.parent / "Images Raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    return raw_dir


def get_tts_meta_dir(saves_dir: Optional[Union[str, Path]] = None) -> Path:
    """Возвращает путь к папке метаданных генератора вне Saves/ (чтобы TTS не сканировал их при запуске)."""
    mods_img = get_tts_mods_images_dir(saves_dir)
    meta_dir = mods_img.parent / "TTS_Card_Generator_Meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    return meta_dir


def natural_sheet_sort_key(filename: str) -> tuple[int, str]:
    """Естественная сортировка листов: deck_sheet_2 перед deck_sheet_10 (работает и для кэша TTS без подчёркиваний)."""
    m = re.search(r"deck_?sheet_?(\d+)", str(filename), re.IGNORECASE)
    return (int(m.group(1)), str(filename)) if m else (999999, str(filename))


def detect_sheet_geometry(sheet_path: Union[str, Path], card_back_path: Optional[Union[str, Path]] = None) -> dict:
    """Точно определяет сетку (cols, rows), размер карты и реальное число карт на листе (исключая пустые чёрные слоты)."""
    cols = 10
    with Image.open(sheet_path) as img:
        w, h = img.size
        card_w = max(1, w // cols)
        card_h = None

        if card_back_path and os.path.exists(card_back_path):
            try:
                with Image.open(card_back_path) as bimg:
                    bw, bh = bimg.size
                    if bw == card_w and bh > 0:
                        card_h = bh
            except Exception:
                pass

        if not card_h:
            std_h = max(1, int(round(card_w * 1.4)))
            if h % std_h == 0:
                card_h = std_h
            else:
                for cand in (420, 560, 700, std_h):
                    if h % cand == 0:
                        card_h = cand
                        break
                if not card_h:
                    card_h = std_h

        rows = max(1, math.ceil(h / card_h))
        card_count = cols * rows

        # Отбрасываем пустые чёрные слоты (0, 0, 0) в конце последнего листа
        try:
            arr = np.asarray(img.convert("RGB"))
            found_last = 0
            for idx in range(cols * rows - 1, -1, -1):
                r = idx // cols
                c = idx % cols
                y0 = r * card_h
                y1 = min(h, (r + 1) * card_h)
                x0 = c * card_w
                x1 = min(w, (c + 1) * card_w)
                if y1 > y0 and x1 > x0:
                    cell = arr[y0:y1, x0:x1]
                    if cell.max() > 0:
                        found_last = idx + 1
                        break
            if found_last > 0:
                card_count = found_last
        except Exception:
            pass

    return {
        "width": cols,
        "height": rows,
        "card_width": card_w,
        "card_height": card_h,
        "card_count": card_count
    }


def get_deck_stable_id(deck_name: str, sample_sheets=None) -> str:
    """Генерирует стабильный ID колоды исключительно на основе контента (дедупликация + совместимость при переименовании ZIP)."""
    hasher = hashlib.sha256()
    used_content = False

    if isinstance(sample_sheets, (list, tuple)):
        sheet_paths = sorted([p for p in sample_sheets if p and os.path.exists(p)], key=lambda p: natural_sheet_sort_key(os.path.basename(str(p))))
        if sheet_paths:
            hasher.update(str(len(sheet_paths)).encode("utf-8"))
            for sp in sheet_paths:
                try:
                    sz = os.path.getsize(sp)
                    hasher.update(f"|{sz}|".encode("utf-8"))
                    with open(sp, "rb") as f:
                        hasher.update(f.read(65536))
                    used_content = True
                except Exception:
                    pass
    elif isinstance(sample_sheets, bytes):
        hasher.update(sample_sheets)
        used_content = True
    elif isinstance(sample_sheets, (str, Path)) and os.path.exists(sample_sheets):
        try:
            with open(sample_sheets, "rb") as f:
                hasher.update(f.read(65536))
            used_content = True
        except Exception:
            pass

    if not used_content:
        hasher.update(deck_name.encode("utf-8"))

    return f"deck_{hasher.hexdigest()[:12]}"


def sync_files_to_mod_cache(file_map: dict[str, Path], stable_id: str, mods_images_dir: Path) -> dict:
    """Копирует словарь {имя_файла: локальный_путь} в кэш TTS (Mods/Images) с виртуальными URL."""
    base_url = f"http://tts-card-generator.local/decks/{stable_id}"
    url_map = {}
    for fname, fpath in file_map.items():
        if not fpath or not Path(fpath).exists():
            continue
        if fname.lower().endswith((".png", ".jpg", ".jpeg")):
            vurl = f"{base_url}/{fname}"
            cname = get_tts_cache_filename(vurl)
            target = mods_images_dir / cname
            try:
                src_p = Path(fpath)
                if not target.exists() or target.stat().st_size != src_p.stat().st_size:
                    shutil.copy2(src_p, target)
            except Exception as e:
                print(f"[WARN] Failed to cache {fname}: {e}")
            url_map[fname] = vurl
    return url_map


def sync_deck_assets_to_mod_cache(assets_dir: Path, stable_id: str, mods_images_dir: Path) -> dict:
    """Копирует ассеты колоды из папки в кэш Tabletop Simulator (Mods/Images) с виртуальными URL для мультиплеера."""
    if not assets_dir.exists():
        return {}
    file_map = {
        f: assets_dir / f
        for f in os.listdir(assets_dir)
        if f.lower().endswith((".png", ".jpg", ".jpeg")) and (assets_dir / f).is_file()
    }
    return sync_files_to_mod_cache(file_map, stable_id, mods_images_dir)


def get_default_tab_states() -> dict:
    """Возвращает стандартную структуру вкладок блокнота (TabStates) Tabletop Simulator."""
    tabs = [
        ("0", "Rules",  "Grey",   {"r": 0.5,   "g": 0.5,   "b": 0.5}),
        ("1", "White",  "White",  {"r": 1.0,   "g": 1.0,   "b": 1.0}),
        ("2", "Brown",  "Brown",  {"r": 0.443, "g": 0.231, "b": 0.09}),
        ("3", "Red",    "Red",    {"r": 0.856, "g": 0.1,   "b": 0.094}),
        ("4", "Orange", "Orange", {"r": 0.956, "g": 0.392, "b": 0.113}),
        ("5", "Yellow", "Yellow", {"r": 0.905, "g": 0.898, "b": 0.172}),
        ("6", "Green",  "Green",  {"r": 0.192, "g": 0.701, "b": 0.168}),
        ("7", "Blue",   "Blue",   {"r": 0.118, "g": 0.53,  "b": 1.0}),
        ("8", "Teal",   "Teal",   {"r": 0.129, "g": 0.694, "b": 0.607}),
        ("9", "Purple", "Purple", {"r": 0.627, "g": 0.125, "b": 0.941}),
        ("10", "Pink",  "Pink",   {"r": 0.96,  "g": 0.439, "b": 0.807}),
        ("11", "Black", "Black",  {"r": 0.25,  "g": 0.25,  "b": 0.25}),
    ]
    return {
        k: {"title": title, "body": "", "color": color, "visibleColor": vc, "id": int(k)}
        for k, title, color, vc in tabs
    }


def create_default_hand_triggers() -> list[dict]:
    """Создает 6 цветовых зон (HandTrigger) по внешним деревянным краям стола, не перекрывая сетку Tier List."""
    seats = [
        ("White",  "b00001", -26.0, -32.0, 0.0),
        ("Red",    "b00002",   0.0, -32.0, 0.0),
        ("Blue",   "b00003",  26.0, -32.0, 0.0),
        ("Green",  "b00004",  26.0,  32.0, 180.0),
        ("Yellow", "b00005",   0.0,  32.0, 180.0),
        ("Purple", "b00006", -26.0,  32.0, 180.0),
    ]
    triggers = []
    for color_name, guid, px, pz, ry in seats:
        triggers.append({
            "GUID": guid,
            "Name": "HandTrigger",
            "Transform": {
                "posX": px,
                "posY": 2.5,
                "posZ": pz,
                "rotX": 0.0,
                "rotY": ry,
                "rotZ": 0.0,
                "scaleX": 10.0,
                "scaleY": 4.0,
                "scaleZ": 5.0
            },
            "Nickname": "",
            "Description": "",
            "GMNotes": "",
            "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
            "ColorDiffuse": {"r": 1.0, "g": 1.0, "b": 1.0, "a": 0.0},
            "LayoutGroupSortIndex": 0,
            "Value": 0,
            "Locked": True,
            "Grid": False,
            "Snap": True,
            "IgnoreFoW": False,
            "MeasureMovement": False,
            "DragSelectable": True,
            "Autoraise": True,
            "Sticky": True,
            "Tooltip": True,
            "GridProjection": False,
            "HideWhenFaceDown": False,
            "Hands": False,
            "FogColor": color_name,
            "LuaScript": "",
            "LuaScriptState": "",
            "XmlUI": ""
        })
    return triggers


def create_default_scripting_triggers() -> list[dict]:
    """Создает 3 скрытые триггерные зоны (ScriptingTrigger) для автоматики колод:
    - a00001: Зона основной колоды (posX: 35.0, posZ: 13.5)
    - a00002: Зона вытягивания/показа карты (posX: 35.0, posZ: 0.0)
    - a00003: Зона AI колоды (posX: 35.0, posZ: -13.5)
    """
    zones = [
        ("DeckZone", "a00001", 35.0,  13.5, 8.0, 4.0, 8.0),
        ("DrawZone", "a00002", 35.0,   0.0, 8.0, 4.0, 8.0),
        ("AiZone",   "a00003", 35.0, -13.5, 8.0, 4.0, 8.0),
    ]
    triggers = []
    for name, guid, px, pz, sx, sy, sz in zones:
        triggers.append({
            "GUID": guid,
            "Name": "ScriptingTrigger",
            "Transform": {
                "posX": px,
                "posY": 1.5,
                "posZ": pz,
                "rotX": 0.0,
                "rotY": 0.0,
                "rotZ": 0.0,
                "scaleX": sx,
                "scaleY": sy,
                "scaleZ": sz
            },
            "Nickname": name,
            "Description": f"Scripting trigger for {name}",
            "GMNotes": "",
            "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
            "ColorDiffuse": {"r": 1.0, "g": 1.0, "b": 1.0, "a": 0.0},
            "LayoutGroupSortIndex": 0,
            "Value": 0,
            "Locked": True,
            "Grid": False,
            "Snap": True,
            "IgnoreFoW": False,
            "MeasureMovement": False,
            "DragSelectable": False,
            "Autoraise": False,
            "Sticky": False,
            "Tooltip": False,
            "GridProjection": False,
            "HideWhenFaceDown": False,
            "Hands": False,
            "LuaScript": "",
            "LuaScriptState": "",
            "XmlUI": ""
        })
    return triggers


def get_tier_table_xml_ui() -> str:
    """Возвращает пустой XML UI (кнопки размещены на 3D-панели стола для 100% совместимости с мультиплеером и Unity 6)."""
    return ""


def get_control_board_lua_script() -> str:
    """Возвращает Lua-скрипт для 3D-панели управления столом (работает одинаково стабильно в сингле и мультиплеере)."""
    return '''function onLoad()
    local btns = {
        { fn = "cbTierS",   label = "S",           x = -26.0, w = 1700, fs = 520, bg = {1.0, 0.24, 0.39},  fg = {1, 1, 1},       tip = "В тир S" },
        { fn = "cbTierAp",  label = "A+",          x = -22.2, w = 1700, fs = 480, bg = {1.0, 0.41, 0.20},  fg = {1, 1, 1},       tip = "В тир A+" },
        { fn = "cbTierA",   label = "A",           x = -18.4, w = 1700, fs = 520, bg = {1.0, 0.63, 0.16},  fg = {1, 1, 1},       tip = "В тир A" },
        { fn = "cbTierBp",  label = "B+",          x = -14.6, w = 1700, fs = 480, bg = {0.96, 0.82, 0.20}, fg = {0.1, 0.1, 0.1}, tip = "В тир B+" },
        { fn = "cbTierB",   label = "B",           x = -10.8, w = 1700, fs = 520, bg = {0.63, 0.82, 0.24}, fg = {0.1, 0.1, 0.1}, tip = "В тир B" },
        { fn = "cbTierCp",  label = "C+",          x = -7.0,  w = 1700, fs = 480, bg = {0.08, 0.78, 0.78}, fg = {1, 1, 1},       tip = "В тир C+" },
        { fn = "cbTierC",   label = "C",           x = -3.2,  w = 1700, fs = 520, bg = {0.35, 0.43, 0.82}, fg = {1, 1, 1},       tip = "В тир C" },
        { fn = "cbSFW",     label = "X SFW",       x = 1.5,   w = 2400, fs = 380, bg = {0.75, 0.22, 0.17}, fg = {1, 1, 1},       tip = "Сбросить карту (SFW)" },
        { fn = "cbAI",      label = "* AI",        x = 6.7,   w = 2200, fs = 380, bg = {0.56, 0.27, 0.68}, fg = {1, 1, 1},       tip = "Отправить в AI" },
        { fn = "cbZoomIn",  label = "+",           x = 11.2,  w = 1000, fs = 520, bg = {0.20, 0.29, 0.37}, fg = {1, 1, 1},       tip = "Увеличить карту" },
        { fn = "cbZoomRst", label = "1:1",         x = 13.6,  w = 1200, fs = 360, bg = {0.17, 0.24, 0.31}, fg = {1, 1, 1},       tip = "Сбросить масштаб" },
        { fn = "cbZoomOut", label = "-",           x = 16.0,  w = 1000, fs = 520, bg = {0.20, 0.29, 0.37}, fg = {1, 1, 1},       tip = "Уменьшить карту" },
        { fn = "cbDraw",    label = "ВЗЯТЬ КАРТУ", x = 22.8,  w = 4400, fs = 380, bg = {0.83, 0.67, 0.05}, fg = {0.1, 0.1, 0.1}, tip = "Взять следующую карту" }
    }
    for _, b in ipairs(btns) do
        self.createButton({
            click_function = b.fn,
            function_owner = self,
            label = b.label,
            position = {b.x, 0.56, 0},
            rotation = {0, 0, 0},
            width = b.w,
            height = 1100,
            font_size = b.fs,
            color = b.bg,
            font_color = b.fg,
            tooltip = b.tip
        })
    end
end

function cbTierS(obj, pcolor)   Global.call("btnTier_S",    {color = pcolor}) end
function cbTierAp(obj, pcolor)  Global.call("btnTier_Ap",   {color = pcolor}) end
function cbTierA(obj, pcolor)   Global.call("btnTier_A",    {color = pcolor}) end
function cbTierBp(obj, pcolor)  Global.call("btnTier_Bp",   {color = pcolor}) end
function cbTierB(obj, pcolor)   Global.call("btnTier_B",    {color = pcolor}) end
function cbTierCp(obj, pcolor)  Global.call("btnTier_Cp",   {color = pcolor}) end
function cbTierC(obj, pcolor)   Global.call("btnTier_C",    {color = pcolor}) end
function cbSFW(obj, pcolor)     Global.call("btnSFW",       {color = pcolor}) end
function cbAI(obj, pcolor)      Global.call("btnAI",        {color = pcolor}) end
function cbZoomIn(obj, pcolor)  Global.call("btnZoomIn",    {color = pcolor}) end
function cbZoomRst(obj, pcolor) Global.call("btnZoomReset", {color = pcolor}) end
function cbZoomOut(obj, pcolor) Global.call("btnZoomOut",   {color = pcolor}) end
function cbDraw(obj, pcolor)    Global.call("btnDraw",      {color = pcolor}) end
'''


def create_default_control_board() -> list[dict]:
    """Создает физическую заблокированную 3D-панель кнопок (BlockSquare) вдоль нижней границы тиров."""
    bar_bg = {
        "GUID": "e00002",
        "Name": "BlockSquare",
        "Transform": {
            "posX": -6.0, "posY": 0.96, "posZ": -26.5,
            "rotX": 0.0, "rotY": 0.0, "rotZ": 0.0,
            "scaleX": 60.0, "scaleY": 0.15, "scaleZ": 3.6
        },
        "Nickname": "",
        "Description": "",
        "GMNotes": "",
        "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
        "ColorDiffuse": {"r": 0.07, "g": 0.085, "b": 0.13},
        "LayoutGroupSortIndex": 0,
        "Value": 0,
        "Locked": True,
        "Grid": False,
        "Snap": False,
        "IgnoreFoW": False,
        "MeasureMovement": False,
        "DragSelectable": False,
        "Autoraise": False,
        "Sticky": False,
        "Tooltip": False,
        "GridProjection": False,
        "HideWhenFaceDown": False,
        "Hands": False,
        "LuaScript": "",
        "LuaScriptState": "",
        "XmlUI": ""
    }
    btn_anchor = {
        "GUID": "e00001",
        "Name": "BlockSquare",
        "Transform": {
            "posX": -6.0, "posY": 0.50, "posZ": -26.5,
            "rotX": 0.0, "rotY": 0.0, "rotZ": 0.0,
            "scaleX": 1.0, "scaleY": 1.0, "scaleZ": 1.0
        },
        "Nickname": "",
        "Description": "",
        "GMNotes": "",
        "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
        "ColorDiffuse": {"r": 0.07, "g": 0.085, "b": 0.13},
        "LayoutGroupSortIndex": 0,
        "Value": 0,
        "Locked": True,
        "Grid": False,
        "Snap": False,
        "IgnoreFoW": False,
        "MeasureMovement": False,
        "DragSelectable": False,
        "Autoraise": False,
        "Sticky": False,
        "Tooltip": False,
        "GridProjection": False,
        "HideWhenFaceDown": False,
        "Hands": False,
        "LuaScript": get_control_board_lua_script(),
        "LuaScriptState": "",
        "XmlUI": ""
    }
    return [bar_bg, btn_anchor]


def get_tier_table_lua_script() -> str:
    """Возвращает полный текст встроенного скрипта автоматизации стола для Tabletop Simulator."""
    return '''-- Tabletop Simulator Tier List Automation Script
-- Generated by TableTopCard34

local DECK_ZONE_GUID = "a00001"
local DRAW_ZONE_GUID = "a00002"
local AI_ZONE_GUID   = "a00003"

local DRAW_POS = {35.0, 1.8, 0.0}
local AI_POS   = {35.0, 2.0, -13.5}
local DECK_POS = {35.0, 2.0, 13.5}
local CARD_SCALE = {0.58, 1.0, 0.58}

local TIERS = {
    ["S"]  = { z =  19.50, color = {1.0,  0.24, 0.39} },
    ["A+"] = { z =  12.82, color = {1.0,  0.41, 0.20} },
    ["A"]  = { z =   6.14, color = {1.0,  0.63, 0.16} },
    ["B+"] = { z =  -0.54, color = {0.96, 0.82, 0.20} },
    ["B"]  = { z =  -7.22, color = {0.63, 0.82, 0.24} },
    ["C+"] = { z = -13.90, color = {0.08, 0.78, 0.78} },
    ["C"]  = { z = -20.58, color = {0.35, 0.43, 0.82} }
}

local tier_cards = {
    ["S"]  = {},
    ["A+"] = {},
    ["A"]  = {},
    ["B+"] = {},
    ["B"]  = {},
    ["C+"] = {},
    ["C"]  = {}
}

local MAX_COLS = 35
local MAX_ROWS = 3
local MAX_CAPACITY = MAX_COLS * MAX_ROWS

local deck_zone = nil
local draw_zone = nil
local ai_zone   = nil

local function applyCardPhysics(obj)
    if not obj or obj.isDestroyed() then return end
    pcall(function()
        obj.mass = 1.4
        obj.drag = 1.2
        obj.angular_drag = 2.5
        obj.bounciness = 0.0
        obj.dynamic_friction = 0.75
        obj.static_friction = 0.85
    end)
end

function onObjectSpawn(spawned_object)
    if spawned_object and not spawned_object.isDestroyed() then
        local tag = spawned_object.tag
        if tag == "Card" or tag == "Deck" then
            applyCardPhysics(spawned_object)
        end
    end
end

function getTierFromCoords(x, z)
    if x < -37.0 or x > 23.0 then return nil end
    if z >= 16.16 and z <= 25.5 then
        return "S"
    elseif z >= 9.48 and z < 16.16 then
        return "A+"
    elseif z >= 2.80 and z < 9.48 then
        return "A"
    elseif z >= -3.88 and z < 2.80 then
        return "B+"
    elseif z >= -10.56 and z < -3.88 then
        return "B"
    elseif z >= -17.24 and z < -10.56 then
        return "C+"
    elseif z >= -24.50 and z < -17.24 then
        return "C"
    end
    return nil
end

function getCardCurrentTier(card)
    if not card or card.isDestroyed() then return nil, nil end
    for t_name, list in pairs(tier_cards) do
        for idx, c in ipairs(list) do
            if c == card then
                return t_name, idx
            end
        end
    end
    return nil, nil
end

function repackTier(tier)
    local t_info = TIERS[tier]
    if not t_info then return end

    local active_cards = {}
    for _, c in ipairs(tier_cards[tier] or {}) do
        if c and not c.isDestroyed() and c.tag == "Card" then
            table.insert(active_cards, c)
        end
    end

    if #active_cards > MAX_CAPACITY then
        broadcastToAll("Тир " .. tier .. " заполнен! Старые карты собраны в стопку.", {0.9, 0.8, 0.3})
        while #active_cards > MAX_CAPACITY do
            local old_c = table.remove(active_cards, 1)
            old_c.setPositionSmooth({25.0, 1.2, t_info.z})
            old_c.setRotationSmooth({0, 180, 0})
        end
    end

    tier_cards[tier] = active_cards

    for i, c in ipairs(active_cards) do
        local count = i - 1
        local col = count % MAX_COLS
        local row = math.floor(count / MAX_COLS)
        if row > 2 then row = 2 end

        local target_x = -34.85 + col * 1.46
        local z_offset = 0.0
        if row == 0 then
            z_offset = 2.55
        elseif row == 1 then
            z_offset = 0.70
        elseif row == 2 then
            z_offset = -1.15
        end
        local target_z = t_info.z + z_offset

        c.setScale(CARD_SCALE)
        applyCardPhysics(c)
        c.setPositionSmooth({target_x, 1.2 + (row * 0.03), target_z})
        c.setRotationSmooth({0, 180, 0})
    end
end

function initTierCardsFromTable()
    for _, tier in ipairs({"S", "A+", "A", "B+", "B", "C+", "C"}) do
        tier_cards[tier] = {}
    end
    local all = getAllObjects()
    for _, o in ipairs(all) do
        if o and not o.isDestroyed() and o.tag == "Card" then
            local pos = o.getPosition()
            local t = getTierFromCoords(pos.x, pos.z)
            if t then
                table.insert(tier_cards[t], o)
            end
        end
    end
    for _, tier in ipairs({"S", "A+", "A", "B+", "B", "C+", "C"}) do
        table.sort(tier_cards[tier], function(a, b)
            local pa = a.getPosition()
            local pb = b.getPosition()
            if math.abs(pa.z - pb.z) > 0.8 then
                return pa.z > pb.z
            end
            return pa.x < pb.x
        end)
    end
end

function onLoad(saved_data)
    Wait.frames(function()
        local ok, err = pcall(function()
            deck_zone = getObjectFromGUID(DECK_ZONE_GUID)
            draw_zone = getObjectFromGUID(DRAW_ZONE_GUID)
            ai_zone   = getObjectFromGUID(AI_ZONE_GUID)
            initTierCardsFromTable()

            local all = getAllObjects()
            for _, o in ipairs(all) do
                if o and not o.isDestroyed() and (o.tag == "Card" or o.tag == "Deck") then
                    applyCardPhysics(o)
                end
            end

            -- Инициализация завершена
        end)
        if not ok then
            print("[TableTopCard34] Ошибка инициализации скрипта: " .. tostring(err))
        end
    end, 15)
end

function onSave()
    local counts = {}
    for t, list in pairs(tier_cards) do
        counts[t] = #list
    end
    return JSON.encode({ tier_counts = counts })
end

function onObjectDrop(player_color, dropped_object)
    if not dropped_object or dropped_object.isDestroyed() then return end
    if dropped_object.tag ~= "Card" then return end

    local pos = dropped_object.getPosition()
    local target_tier = getTierFromCoords(pos.x, pos.z)
    local old_tier, old_idx = getCardCurrentTier(dropped_object)

    if target_tier then
        if old_tier == target_tier then
            repackTier(target_tier)
        else
            if old_tier then
                table.remove(tier_cards[old_tier], old_idx)
                repackTier(old_tier)
            end
            table.insert(tier_cards[target_tier], dropped_object)
            repackTier(target_tier)
        end
    else
        if old_tier then
            table.remove(tier_cards[old_tier], old_idx)
            repackTier(old_tier)
        end
    end
end

local function resolvePlayerColor(arg1, arg2)
    local c = nil
    if type(arg1) == "userdata" or type(arg1) == "table" then
        local ok, col = pcall(function() return arg1.color end)
        if ok and type(col) == "string" and col ~= "" then
            c = col
        end
    elseif type(arg2) == "string" and arg2 ~= "" and not tonumber(arg2) then
        c = arg2
    elseif type(arg1) == "string" and arg1 ~= "" and not tonumber(arg1) then
        c = arg1
    end
    if not c or c == "Grey" or c == "Black" then
        return "White"
    end
    return c
end

local function safeNotify(msg, pcolor, rgb)
    pcall(function()
        if pcolor and pcolor ~= "Grey" and Player[pcolor] and Player[pcolor].seated then
            broadcastToColor(msg, pcolor, rgb or {1, 1, 1})
        else
            broadcastToAll(msg, rgb or {1, 1, 1})
        end
    end)
end

local function isCardOrDeck(obj)
    if not obj or obj.isDestroyed() then return false end
    local tag = obj.tag
    return tag == "Card" or tag == "Deck"
end

function getDeckSource()
    -- 1. Проверяем зону триггера
    if not deck_zone then deck_zone = getObjectFromGUID(DECK_ZONE_GUID) end
    if deck_zone then
        local objs = deck_zone.getObjects()
        for _, o in ipairs(objs) do
            if isCardOrDeck(o) then return o end
        end
    end

    -- 2. Надежный поиск по координатам на столе (верхний слот справа: X >= 25.0, Z > 6.5)
    local all = getAllObjects()
    local best = nil
    for _, o in ipairs(all) do
        if isCardOrDeck(o) then
            local p = o.getPosition()
            if p.x >= 25.0 and p.z > 6.5 and p.y < 8.0 then
                if o.tag == "Deck" then return o end
                best = o
            end
        end
    end
    return best
end

function getCurrentCard()
    -- 1. Проверяем зону триггера
    if not draw_zone then draw_zone = getObjectFromGUID(DRAW_ZONE_GUID) end
    if draw_zone then
        local objs = draw_zone.getObjects()
        for _, o in ipairs(objs) do
            if o and not o.isDestroyed() and o.tag == "Card" then return o end
        end
        for _, o in ipairs(objs) do
            if o and not o.isDestroyed() and o.tag == "Deck" then return o end
        end
    end

    -- 2. Надежный поиск по координатам (центральный слот справа: X >= 25.0, -6.5 <= Z <= 6.5)
    local all = getAllObjects()
    for _, o in ipairs(all) do
        if o and not o.isDestroyed() and o.tag == "Card" then
            local p = o.getPosition()
            if p.x >= 25.0 and p.z >= -6.5 and p.z <= 6.5 and p.y < 8.0 then
                return o
            end
        end
    end
    for _, o in ipairs(all) do
        if o and not o.isDestroyed() and o.tag == "Deck" then
            local p = o.getPosition()
            if p.x >= 25.0 and p.z >= -6.5 and p.z <= 6.5 and p.y < 8.0 then
                return o
            end
        end
    end
    return nil
end

function getAiSource()
    -- 1. Проверяем зону триггера
    if not ai_zone then ai_zone = getObjectFromGUID(AI_ZONE_GUID) end
    if ai_zone then
        local objs = ai_zone.getObjects()
        for _, o in ipairs(objs) do
            if isCardOrDeck(o) then return o end
        end
    end

    -- 2. Надежный поиск по координатам (нижний слот справа: X >= 25.0, Z < -6.5)
    local all = getAllObjects()
    local best = nil
    for _, o in ipairs(all) do
        if isCardOrDeck(o) then
            local p = o.getPosition()
            if p.x >= 25.0 and p.z < -6.5 and p.y < 8.0 then
                if o.tag == "Deck" then return o end
                best = o
            end
        end
    end
    return best
end

function takeCardToDraw(source)
    if not source or source.isDestroyed() then return end

    if source.tag == "Deck" then
        source.takeObject({
            position = DRAW_POS,
            flip = true,
            smooth = true,
            callback_function = function(spawned_card)
                if spawned_card and not spawned_card.isDestroyed() then
                    spawned_card.setScale(CARD_SCALE)
                    applyCardPhysics(spawned_card)
                    if spawned_card.is_face_down then
                        spawned_card.flip()
                    else
                        spawned_card.setRotationSmooth({0, 180, 0})
                    end
                end
            end
        })
    elseif source.tag == "Card" then
        source.setScale(CARD_SCALE)
        applyCardPhysics(source)
        source.setPositionSmooth(DRAW_POS)
        if source.is_face_down then
            source.flip()
        else
            source.setRotationSmooth({0, 180, 0})
        end
    end
end

function btnDraw(arg1, arg2)
    local pcolor = resolvePlayerColor(arg1, arg2)
    local cur = getCurrentCard()
    if cur then
        safeNotify("Сначала распределите или сбросьте текущую карту!", pcolor, {1, 0.6, 0.2})
        return
    end

    local source = getDeckSource()

    if not source then
        local ai_source = getAiSource()
        if ai_source then
            broadcastToAll("Основная колода закончилась! Берём карты из колоды AI.", {0.4, 0.8, 1})
            if ai_source.tag == "Deck" then
                ai_source.setPositionSmooth(DECK_POS)
                ai_source.setRotationSmooth({0, 180, 180})
                ai_source.shuffle()
                Wait.time(function()
                    if ai_source and not ai_source.isDestroyed() then
                        takeCardToDraw(ai_source)
                    end
                end, 0.6)
            else
                takeCardToDraw(ai_source)
            end
            return
        else
            safeNotify("Колода не найдена или карты закончились! Положите колоду в слот MAIN DECK.", pcolor, {1, 0.3, 0.3})
            return
        end
    end

    takeCardToDraw(source)
end

function btnSFW(arg1, arg2)
    local pcolor = resolvePlayerColor(arg1, arg2)
    local card = getCurrentCard()
    if not card then
        safeNotify("Нет карты в зоне показа для сброса!", pcolor, {1, 0.6, 0.2})
        return
    end
    card.destruct()
end

function btnAI(arg1, arg2)
    local pcolor = resolvePlayerColor(arg1, arg2)
    local card = getCurrentCard()
    if not card then
        safeNotify("Нет карты в зоне показа для перемещения в AI!", pcolor, {1, 0.6, 0.2})
        return
    end
    card.setScale(CARD_SCALE)
    card.setPositionSmooth(AI_POS)
    card.setRotationSmooth({0, 180, 180})
end

function btnZoomIn(arg1, arg2)
    local card = getCurrentCard()
    if not card then return end
    local s = card.getScale()
    local nx = math.min(2.0, s.x * 1.25)
    local nz = math.min(2.0, s.z * 1.25)
    card.setScale({nx, s.y, nz})
end

function btnZoomOut(arg1, arg2)
    local card = getCurrentCard()
    if not card then return end
    local s = card.getScale()
    local nx = math.max(0.4, s.x / 1.25)
    local nz = math.max(0.4, s.z / 1.25)
    card.setScale({nx, s.y, nz})
end

function btnZoomReset(arg1, arg2)
    local card = getCurrentCard()
    if not card then return end
    card.setScale(CARD_SCALE)
end

function placeCardInTier(tier, pcolor)
    local card = getCurrentCard()
    if not card then
        safeNotify("Сначала возьмите карту кнопкой [ВЗЯТЬ КАРТУ]!", pcolor, {1, 0.6, 0.2})
        return
    end

    local t_info = TIERS[tier]
    if not t_info then return end

    local old_tier, old_idx = getCardCurrentTier(card)
    if old_tier then
        table.remove(tier_cards[old_tier], old_idx)
        repackTier(old_tier)
    end

    table.insert(tier_cards[tier], card)
    repackTier(tier)
end

function btnTier_S(a1, a2)  placeCardInTier("S", resolvePlayerColor(a1, a2)) end
function btnTier_Sp(a1, a2) placeCardInTier("A+", resolvePlayerColor(a1, a2)) end
function btnTier_Ap(a1, a2) placeCardInTier("A+", resolvePlayerColor(a1, a2)) end
function btnTier_A(a1, a2)  placeCardInTier("A", resolvePlayerColor(a1, a2)) end
function btnTier_Bp(a1, a2) placeCardInTier("B+", resolvePlayerColor(a1, a2)) end
function btnTier_B(a1, a2)  placeCardInTier("B", resolvePlayerColor(a1, a2)) end
function btnTier_Cp(a1, a2) placeCardInTier("C+", resolvePlayerColor(a1, a2)) end
function btnTier_C(a1, a2)  placeCardInTier("C", resolvePlayerColor(a1, a2)) end
'''


def create_save_thumbnail(src_path: Union[str, Path], dest_path: Union[str, Path], crop_first_card: bool = False) -> bool:
    """Создает стандартную квадратную миниатюру 256x256 PNG для меню Save & Load Tabletop Simulator."""
    try:
        if not src_path or not os.path.exists(src_path):
            return False
        with Image.open(src_path) as raw:
            img = raw.convert("RGB")
            if crop_first_card:
                cw = max(1, img.width // 10)
                ch = min(img.height, max(1, int(round(cw * 1.4))))
                img = img.crop((0, 0, cw, ch))

            canvas = Image.new("RGB", (256, 256), (18, 20, 28))
            scale = min(236 / max(1, img.width), 236 / max(1, img.height))
            nw = max(1, int(round(img.width * scale)))
            nh = max(1, int(round(img.height * scale)))
            resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
            offset_x = (256 - nw) // 2
            offset_y = (256 - nh) // 2
            canvas.paste(resized, (offset_x, offset_y))
            canvas.save(str(dest_path), "PNG", optimize=True)
            return True
    except Exception as e:
        print(f"[WARN] Failed to create save thumbnail: {e}")
        return False


def create_tier_table_image(output_path: str):
    """
    Генерирует стол с разметкой Tier List (S, A+, A, B+, B, C+, C)
    и зоной под колоду (Draw Pile) в высоком разрешении 2560x1440.
    """
    W, H = 2560, 1440
    img = Image.new("RGB", (W, H), color=(20, 23, 31))
    draw = ImageDraw.Draw(img)

    # Внешние рамки стола
    draw.rectangle([10, 10, W - 10, H - 10], outline=(48, 56, 75), width=3)
    draw.rectangle([16, 16, W - 16, H - 16], outline=(30, 35, 48), width=1)

    try:
        font_tier = ImageFont.truetype(r"C:\Windows\Fonts\arialbd.ttf", 68)
        font_sub = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 13)
        font_title = ImageFont.truetype(r"C:\Windows\Fonts\arialbd.ttf", 20)
    except Exception:
        font_tier = font_sub = font_title = ImageFont.load_default()

    tiers = [
        ("S", (255, 60, 100), (255, 255, 255)),
        ("A+", (255, 105, 50), (255, 255, 255)),
        ("A", (255, 160, 40), (255, 255, 255)),
        ("B+", (245, 210, 50), (20, 20, 20)),
        ("B", (160, 210, 60), (20, 20, 20)),
        ("C+", (20, 200, 200), (255, 255, 255)),
        ("C", (90, 110, 210), (255, 255, 255))
    ]

    margin_top = 75
    margin_left = 75
    deck_area_w = 400
    lanes_w = W - margin_left - deck_area_w - 90
    row_gap = 10
    n_rows = len(tiers)
    total_avail_h = H - (margin_top * 2) - ((n_rows - 1) * row_gap)
    row_h = total_avail_h // n_rows
    badge_w = 150

    for i, (label, bg_col, text_col) in enumerate(tiers):
        y1 = margin_top + i * (row_h + row_gap)
        y2 = y1 + row_h

        # Значок тира (слева)
        draw.rounded_rectangle([margin_left, y1, margin_left + badge_w, y2], radius=10, fill=bg_col)
        draw.text((margin_left + badge_w // 2, (y1 + y2) // 2), label, fill=text_col, font=font_tier, anchor="mm")

        # Полоса для размещения карт
        lane_x1 = margin_left + badge_w + 14
        lane_x2 = lane_x1 + lanes_w
        draw.rounded_rectangle([lane_x1, y1, lane_x2, y2], radius=10, fill=(28, 33, 44), outline=(48, 56, 75), width=2)

        # Сетки слотов для карт внутри ряда (3 строки аккуратных слотов)
        slot_w = 34
        slot_h = 48
        slot_gap_x = 8
        slot_step_x = slot_w + slot_gap_x
        slot_margin_x = lane_x1 + 8

        row_y_offsets = [y1 + 10, y1 + 64, y1 + 118]

        for ry in row_y_offsets:
            for s_idx in range(40):
                sx1 = slot_margin_x + s_idx * slot_step_x
                sx2 = sx1 + slot_w
                if sx2 > lane_x2 - 12:
                    break
                draw.rounded_rectangle([sx1, ry, sx2, ry + slot_h], radius=3, outline=(52, 62, 82), width=1)

    # Зона для колоды (справа)
    deck_x1 = W - margin_left - deck_area_w
    deck_x2 = W - margin_left
    deck_y1 = margin_top
    deck_y2 = H - margin_top
    draw.rounded_rectangle([deck_x1, deck_y1, deck_x2, deck_y2], radius=12, fill=(24, 28, 38), outline=(180, 140, 50), width=3)

    center_x = (deck_x1 + deck_x2) // 2
    slot_w = 140
    slot_h = 195
    half_w = slot_w // 2
    half_h = slot_h // 2

    # 1. Верхний слот: ОСНОВНАЯ КОЛОДА (posZ: 13.5, Y: 330)
    s1_y = 330
    draw.rounded_rectangle([center_x - half_w, s1_y - half_h, center_x + half_w, s1_y + half_h], radius=8, fill=(34, 40, 56), outline=(220, 180, 70), width=2)
    draw.text((center_x, s1_y - 14), "MAIN DECK", fill=(240, 210, 120), font=font_title, anchor="mm")
    draw.text((center_x, s1_y + 14), "ОСНОВНАЯ КОЛОДА", fill=(170, 160, 130), font=font_sub, anchor="mm")

    # 2. Центральный слот: DRAW HERE / ТЕКУЩАЯ КАРТА (posZ: 0.0, Y: 720)
    s2_y = 720
    draw.rounded_rectangle([center_x - half_w, s2_y - half_h, center_x + half_w, s2_y + half_h], radius=8, fill=(38, 44, 62), outline=(240, 200, 80), width=2)
    draw.text((center_x, s2_y - 14), "DRAW HERE", fill=(240, 210, 100), font=font_title, anchor="mm")
    draw.text((center_x, s2_y + 14), "ТЕКУЩАЯ КАРТА", fill=(180, 170, 140), font=font_sub, anchor="mm")

    # 3. Нижний слот: AI DECK / КОЛОДА AI (posZ: -13.5, Y: 1110)
    s3_y = 1110
    draw.rounded_rectangle([center_x - half_w, s3_y - half_h, center_x + half_w, s3_y + half_h], radius=8, fill=(36, 32, 54), outline=(170, 110, 220), width=2)
    draw.text((center_x, s3_y - 14), "AI DECK", fill=(210, 150, 255), font=font_title, anchor="mm")
    draw.text((center_x, s3_y + 14), "КОЛОДА AI", fill=(160, 130, 190), font=font_sub, anchor="mm")

    img.save(output_path, "PNG")


def create_dark_anime_skybox(output_path: str):
    """
    Генерирует стилизованный тёмный фон (Skybox / Panorama) в разрешении 2560x1280.
    Устраняет засветы и блики на карточках, создаёт атмосферное неоновое окружение
    в стиле тёмного аниме/манги (без 18+ откровенного контента).
    """
    W, H = 2560, 1280
    base = Image.new("RGBA", (W, H), (14, 15, 24, 255))
    draw = ImageDraw.Draw(base)

    # 1. Мягкий тёмный градиент (полночь -> глубокий индиго/фиолетовый горизонт -> тёмный пол)
    horizon_y = int(H * 0.52)
    for y in range(H):
        dist_from_horizon = abs(y - horizon_y) / (H * 0.5)
        dist_from_horizon = min(1.0, dist_from_horizon)
        t = 1.0 - (dist_from_horizon ** 0.8)
        r = int(12 + t * 24)
        g = int(13 + t * 14)
        b = int(22 + t * 38)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)

    # 2. Мягкая неоновая полоса на горизонте
    ov_draw.line([(0, horizon_y), (W, horizon_y)], fill=(120, 40, 160, 45), width=12)
    ov_draw.line([(0, horizon_y), (W, horizon_y)], fill=(180, 80, 220, 75), width=4)

    # 3. Шрифты для кандзи и надписей
    try:
        font_kanji = ImageFont.truetype(r"C:\Windows\Fonts\msmincho.ttc", 110)
    except Exception:
        try:
            font_kanji = ImageFont.truetype(r"C:\Windows\Fonts\arialbd.ttf", 90)
        except Exception:
            font_kanji = ImageFont.load_default()

    # 4. Стилизованные японские иероглифы по панораме (ночь, любовь, мечта, шарм, моэ...)
    kanjis = ["夜", "恋", "夢", "愛", "魅", "萌", "花", "星"]
    for idx, char in enumerate(kanjis):
        kx = int((idx + 0.5) * (W / len(kanjis)))
        ky = horizon_y - (60 if idx % 2 == 0 else 120)
        # Полупрозрачное свечение
        for offset in [(0, 1), (1, 0), (0, -1), (-1, 0), (2, 2), (-2, -2)]:
            ov_draw.text((kx + offset[0], ky + offset[1]), char, fill=(180, 70, 200, 25), font=font_kanji, anchor="mm")
        ov_draw.text((kx, ky), char, fill=(225, 145, 245, 55), font=font_kanji, anchor="mm")

    # 5. Манга-паттерн: мерцающие звёздочки, сердечки и боке
    rng = random.Random(42)
    for _ in range(140):
        sx = rng.randint(0, W)
        sy = rng.randint(int(H * 0.15), int(H * 0.85))
        s_size = rng.randint(3, 14)
        alpha = rng.randint(25, 80)
        color = rng.choice([
            (255, 105, 180, alpha),  # Hot pink
            (186, 85, 211, alpha),   # Orchid
            (147, 112, 219, alpha),  # Purple
            (100, 149, 237, alpha)   # Neon Blue
        ])
        if rng.random() < 0.4:
            # 4-конечная аниме-звезда
            ov_draw.line([(sx - s_size * 2, sy), (sx + s_size * 2, sy)], fill=color, width=1)
            ov_draw.line([(sx, sy - s_size * 2), (sx, sy + s_size * 2)], fill=color, width=1)
            ov_draw.ellipse([sx - 2, sy - 2, sx + 2, sy + 2], fill=color)
        else:
            # Боке-круги
            ov_draw.ellipse([sx - s_size, sy - s_size, sx + s_size, sy + s_size], fill=color)

    # 6. Неоновые силуэты в стиле манга-рамок (без 18+, силуэты девушек с кошачьими ушками)
    def draw_waifu_silhouette(x, y, scale=0.9):
        head_r = int(22 * scale)
        ov_draw.ellipse([x - head_r, y - head_r - int(25 * scale), x + head_r, y + head_r - int(25 * scale)], fill=(160, 60, 200, 35))
        # Кошачьи ушки
        ov_draw.polygon([(x - int(20 * scale), y - int(38 * scale)), (x - int(8 * scale), y - int(65 * scale)), (x, y - int(45 * scale))], fill=(210, 80, 220, 45))
        ov_draw.polygon([(x + int(20 * scale), y - int(38 * scale)), (x + int(8 * scale), y - int(65 * scale)), (x, y - int(45 * scale))], fill=(210, 80, 220, 45))
        # Тело/платье
        ov_draw.polygon([(x - int(18 * scale), y), (x + int(18 * scale), y), (x + int(32 * scale), y + int(80 * scale)), (x - int(32 * scale), y + int(80 * scale))], fill=(140, 50, 180, 30))
        # Рамка манга-панели вокруг силуэта
        fw, fh = int(105 * scale), int(165 * scale)
        ov_draw.rounded_rectangle([x - fw, y - int(75 * scale), x + fw, y + fh], radius=8, outline=(180, 70, 210, 35), width=2)

    for i in range(4):
        wx = int((i + 0.5) * (W / 4) + (rng.randint(-40, 40)))
        wy = horizon_y - 20
        draw_waifu_silhouette(wx, wy, scale=0.9)

    final_img = Image.alpha_composite(base, overlay).convert("RGB")
    final_img.save(output_path, "JPEG", quality=92)


def is_shock_content_tag(tag: str) -> bool:
    """Проверяет тег на шок-контент (гуро, расчленение, насилие, копро, рвота, беременность и т.д.)."""
    t = tag.lower()
    # 1. Беременность и оплодотворение
    if any(sub in t for sub in ("pregnant", "pregnancy", "impregnat")):
        return True
    # 2. Изнасилование, принуждение и недобровольное насилие
    if t in ("rape", "forced", "non-con", "non-consensual", "gang_rape", "molestation", "somnophilia", "mind_break"):
        return True
    if t.startswith("rape_") or t.endswith("_rape") or "_rape_" in t or "gangrape" in t:
        return True
    # 3. Расчленение, гуро, увечья, трупы, каннибализм, снафф
    if any(sub in t for sub in ("guro", "dismember", "decapitat", "amput", "mutilat", "necrophil", "snuff", "cannibal", "viscera", "corpse", "torture")):
        return True
    if t in ("gore", "dead", "blood", "bloody", "bloodshed", "internal_organs", "wound", "wounded"):
        return True
    if t.startswith("blood_") or t.endswith("_blood"):
        return True
    # 4. Копро, рвота, экскременты, золотой дождь, моча
    if t in ("scat", "feces", "poop", "defecation", "coprophagia", "watersports", "urination", "enema", "soiled", "diaper", "piss", "pissing", "pee", "peeing", "golden_shower"):
        return True
    if t.startswith("scat_") or t.endswith("_scat") or "_scat_" in t:
        return True
    if any(sub in t for sub in ("vomit", "fecal", "defecat", "coprophag", "watersport", "piss", "urina")):
        return True
    # 5. Зоофилия и животные (не антро)
    if any(sub in t for sub in ("bestialit", "zoophil", "feral")):
        return True
    if t in ("bestiality", "zoophilia", "feral"):
        return True
    # 6. Отвратительные персонажи и паразиты
    if any(sub in t for sub in ("ugly_bastard", "parasite", "maggots")):
        return True
    return False


def is_weird_fetish_tag(tag: str) -> bool:
    """Проверяет тег на странные фетиши (vore/поедание людей, гиперболизация/гипер-пропорции, инфляция)."""
    t = tag.lower()
    # 1. Поедание человека / воре / поглощение / unbirth
    if t in ("vore", "soft_vore", "hard_vore", "cock_vore", "anal_vore", "tail_vore", "unbirth", "swallowed_whole", "digestion", "absorption"):
        return True
    if t.startswith("vore_") or t.endswith("_vore") or "_vore_" in t:
        return True

    # 2. Гиперболизация и гипер-пропорции
    if t == "hyper" or t.startswith("hyper_") or t.endswith("_hyper") or "_hyper_" in t:
        return True
    if any(sub in t for sub in (
        "implausible_proportions", "extreme_proportions", "gigantic_breasts",
        "gigantic_ass", "body_expansion", "belly_expansion", "stomach_deformation",
        "morbidly_obese", "inflation", "oviposition", "weight_gain", "extreme_muscles",
        "hyper_pregnancy", "flatulen", "fart", "burp"
    )):
        return True
    if t in ("giantess", "macro", "expansion", "hypertrophy"):
        return True

    return False


NEGATIVE_SYNONYM_FAMILIES = {
    "futa": {
        "futa", "futanari", "1futa", "2futas", "dickgirl", "gynomorph", "intersex", "shemale",
        "futa_with_female", "futa_on_female", "futa_penetrating", "futa_only", "implied_futa",
        "futa/female", "futa_dom"
    },
    "penis": {
        "penis", "cock", "dick", "phallus", "erection", "erect_penis", "knot", "knotting",
        "huge_penis", "big_penis", "veiny_penis", "small_penis", "canine_penis", "humanoid_penis",
        "huge_cock", "big_cock", "huge_dick", "glans", "penis_in_ass", "penis_in_pussy"
    },
    "3d": {
        "3d", "3d_(artwork)", "3d_art", "3d_model", "3d_render", "blender", "blender_(software)",
        "koikatsu", "sfm", "source_filmmaker", "render", "cgi", "daz", "daz3d", "mmd", "mikumikudance"
    },
    "comic": {
        "comic", "manga", "doujinshi", "webcomic", "comic_strip", "4koma", "panels", "comic_panel", "monochrome_comic"
    },
    "text": {
        "text", "english_text", "japanese_text", "chinese_text", "korean_text", "speech_bubble",
        "dialogue", "translated", "subtitles", "watermark", "caption", "text_focus"
    },
    "bad_anatomy": {
        "bad_anatomy", "bad_hands", "bad_feet", "bad_proportions", "deformed", "anatomical_nonsense"
    },
    "lowres": {
        "lowres", "low_res", "bad_quality", "worst_quality"
    }
}


def expand_negative_tags(raw_negatives: list[str]) -> set[str]:
    """Расширяет список отрицательных тегов синонимами и семейными тегами booru."""
    expanded = set()
    for neg in raw_negatives:
        n = neg.lstrip("-").strip().lower().replace(" ", "_")
        if not n:
            continue
        expanded.add(n)
        for key, synonyms in NEGATIVE_SYNONYM_FAMILIES.items():
            if n == key or n in synonyms:
                expanded.update(synonyms)
    expanded.update(["video", "animated", "webm", "mp4"])
    return expanded


def is_post_blocked_by_negatives(post_tags: set[str], raw_negatives: list[str], expanded_negatives: set[str]) -> bool:
    """
    Тщательно проверяет пост на наличие запрещенных тегов:
    1) Быстрое пересечение с расширенной базой синонимов.
    2) Проверка составных слов с дефисами/подчеркиваниями (huge_penis, futanari_on_female, english_text).
    """
    if post_tags.intersection(expanded_negatives):
        return True

    cleaned_user_negatives = [neg.lstrip("-").strip().lower().replace(" ", "_") for neg in raw_negatives if neg.strip()]

    for pt in post_tags:
        for n in cleaned_user_negatives:
            if not n:
                continue
            if pt == n:
                return True
            if pt.startswith(n + "_") or pt.endswith("_" + n) or ("_" + n + "_") in pt:
                return True
            if n == "futa" and "futa" in pt:
                return True
            if n == "3d" and pt.startswith("3d"):
                return True
            if n == "text" and ("text" in pt or pt.endswith("_text")):
                return True
            if n == "comic" and "comic" in pt:
                return True
            if n == "penis" and ("penis" in pt or "cock" in pt or "dick" in pt or "phallus" in pt):
                return True

    return False


FULL_NUDITY_AND_SEX_TAGS = {
    "nude", "nudity", "topless", "bottomless", "completely_nude",
    "sex", "penetration", "vaginal", "anal", "oral", "fellatio", "cunnilingus",
    "pussy", "vagina", "penis", "testicles", "cock", "dick",
    "cum", "creampie", "ejaculation", "cum_inside", "cum_on_body",
    "nipples", "areola", "pussy_juice", "masturbation",
    "fingering", "dildo", "sex_toy", "uncensored", "no_clothes",
    "exposed_breasts", "naked"
}


def is_full_nudity_or_sex(post: dict, post_tags: set) -> bool:
    """Проверяет, содержит ли пост полную наготу или половые акты (гениталии, соски, половой акт)."""
    if post_tags.intersection(FULL_NUDITY_AND_SEX_TAGS):
        return True
    if any(
        t.startswith("cum_") or t.endswith("_cum") or "_cum_" in t or
        t.startswith("pussy_") or t.endswith("_pussy") or
        t.startswith("penis_") or t.endswith("_penis") or
        t.startswith("sex_") or t.endswith("_sex")
        for t in post_tags
    ):
        return True
    return False


def is_explicit_post(post: dict, post_tags: set) -> bool:
    """Определяет, является ли пост откровенным (18+ / нагота / половой акт)."""
    return is_full_nudity_or_sex(post, post_tags)


def is_empty_center_composition(img: Image.Image) -> bool:
    """
    Проверяет, является ли изображение пустым с объектом у самого края.
    Отсекает арты, где более 75-80% холста занимает пустой/гладкий фон,
    а объект прижат к крайней полосе шириной менее 22% у кромки.
    """
    try:
        thumb = img.convert("RGB").resize((100, 100))
        gray = ImageOps.grayscale(thumb)
        edges = np.array(gray.filter(ImageFilter.FIND_EDGES))

        # Обнуляем внешнюю кайму (артефакты сжатия по краям)
        edges[:3, :] = 0
        edges[-3:, :] = 0
        edges[:, :3] = 0
        edges[:, -3:] = 0

        # Значимые контуры персонажа (высокий контраст)
        sig = edges > 70
        cols_with_sig = np.where(sig.any(axis=0))[0]

        if len(cols_with_sig) == 0:
            # Вообще нет деталей (сплошной однотонный лист)
            return True

        x_min, x_max = int(cols_with_sig[0]), int(cols_with_sig[-1])
        span_width = x_max - x_min

        # Центральная зона по горизонтали (от 20% до 80%)
        center_has_details_x = bool(sig[:, 20:80].any())

        # 1. По горизонтали: в центре [20:80] пусто, а контент ютится у левого или правого края
        x_empty = (not center_has_details_x) and (span_width <= 22) and (x_max < 30 or x_min > 70)

        # 2. По вертикали: в центре [20:80] пусто, а контент ютится у верхнего или нижнего края
        rows_with_sig = np.where(sig.any(axis=1))[0]
        if len(rows_with_sig) == 0:
            return True
        y_min, y_max = int(rows_with_sig[0]), int(rows_with_sig[-1])
        span_height = y_max - y_min
        center_has_details_y = bool(sig[20:80, :].any())
        y_empty = (not center_has_details_y) and (span_height <= 20) and (y_max < 28 or y_min > 72)

        return bool(x_empty or y_empty)
    except Exception:
        return False


class DeckGenerator:
    def __init__(self, output_dir: str, history_file: Optional[str] = None):
        self.output_dir = output_dir
        self.history_file = history_file or os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")
        os.makedirs(self.output_dir, exist_ok=True)
        self.is_running = False
        self.should_stop = False
        self._load_history()

    def _load_history(self):
        """Загружает базу данных ранее скачанных карточек."""
        self.history = {
            "seen_post_ids": set(),
            "seen_api_hashes": set(),
            "seen_content_md5s": set(),
            "seen_visual_hashes": []
        }
        if os.path.exists(self.history_file):
            try:
                with open(self.history_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.history["seen_post_ids"] = set(data.get("seen_post_ids", []))
                    self.history["seen_api_hashes"] = set(data.get("seen_api_hashes", []))
                    self.history["seen_content_md5s"] = set(data.get("seen_content_md5s", []))
                    self.history["seen_visual_hashes"] = list(data.get("seen_visual_hashes", []))
            except Exception as e:
                print(f"Ошибка чтения истории: {e}")

    def _save_history(self):
        """Сохраняет базу истории на диск."""
        try:
            data = {
                "seen_post_ids": list(self.history["seen_post_ids"]),
                "seen_api_hashes": list(self.history["seen_api_hashes"]),
                "seen_content_md5s": list(self.history["seen_content_md5s"]),
                "seen_visual_hashes": self.history["seen_visual_hashes"],
                "total_cards_tracked": len(self.history["seen_content_md5s"])
            }
            with open(self.history_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"Ошибка сохранения истории: {e}")

    def clear_history(self):
        """Очищает историю загрузок."""
        self.history = {
            "seen_post_ids": set(),
            "seen_api_hashes": set(),
            "seen_content_md5s": set(),
            "seen_visual_hashes": []
        }
        if os.path.exists(self.history_file):
            try:
                os.remove(self.history_file)
            except Exception:
                pass
        self.clean_old_sheets()

    def clean_old_sheets(self):
        """Удаляет все старые листы колод deck_sheet_*.png из папки вывода."""
        if not os.path.exists(self.output_dir):
            return
        for f in os.listdir(self.output_dir):
            if f.startswith("deck_sheet_") and f.endswith(".png"):
                try:
                    os.remove(os.path.join(self.output_dir, f))
                except Exception as e:
                    print(f"Ошибка удаления старого листа {f}: {e}")

    def get_history_stats(self) -> dict:
        tracked_count = max(
            len(self.history.get("seen_content_md5s", set())),
            len(self.history.get("seen_post_ids", set()))
        )
        return {
            "total_cards_tracked": tracked_count
        }

    def _http_get_json(self, url: str, params: dict) -> tuple[list | dict | str, int]:
        query_string = urllib.parse.urlencode(params)
        full_url = f"{url}?{query_string}"
        req = urllib.request.Request(full_url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                raw_text = response.read().decode("utf-8")
                try:
                    return json.loads(raw_text), response.status
                except json.JSONDecodeError:
                    return raw_text, response.status
        except urllib.error.HTTPError as he:
            try:
                body = he.read().decode("utf-8")
            except Exception:
                body = str(he)
            return body, he.code
        except Exception as e:
            return str(e), 500

    def _http_download_bytes(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.read()

    def _normalize_file_url(self, file_url: str, base_domain: str = "xbooru.com") -> str:
        if file_url.startswith("//"):
            return "https:" + file_url
        if file_url.startswith("/"):
            return f"https://{base_domain}" + file_url
        return file_url

    def _parse_post_year(self, post: dict) -> Optional[int]:
        change = post.get("change")
        if change and isinstance(change, (int, float)):
            try:
                return datetime.fromtimestamp(change, tz=timezone.utc).year
            except Exception:
                pass
        created_at = post.get("created_at")
        if created_at and isinstance(created_at, str):
            match = re.search(r"\b(20\d\d)\b", created_at)
            if match:
                return int(match.group(1))
        return None

    def fetch_candidate_posts(
        self,
        character: Optional[str],
        positive_tags: list[str],
        negative_tags: list[str],
        year_from: Optional[int],
        year_to: Optional[int],
        needed_count: int,
        source: str,
        rule34_user_id: Optional[str],
        rule34_api_key: Optional[str],
        seen_post_ids: set,
        seen_api_hashes: set,
        seen_urls: set,
        log_callback: Callable[[str], None],
        filter_shock_content: bool = True,
        filter_weird_fetishes: bool = True,
        content_mode: str = "balanced",
        artist: Optional[str] = None,
        negative_artists: Optional[list[str]] = None
    ) -> list[dict]:
        """Ищет посты со случайной выборкой страниц и проверкой постоянной истории."""
        source_key = source if source in BOORU_SOURCES else "xbooru"
        source_info = BOORU_SOURCES[source_key]
        api_url = source_info["api_url"]

        api_type = source_info.get("api_type", "gelbooru")
        moebooru_ignored = {"highres", "solo", "1girl", "video", "-video"}

        # Определяем максимальный лимит тегов для API поисковика
        # Moebooru (Yande.re, Konachan) поддерживает до 6 тегов в поисковом запросе.
        # Gelbooru / Rule34 / Xbooru / Safebooru свободно поддерживают до 12-15 тегов.
        max_api_tags = 6 if api_type == "moebooru" else 12

        api_query_tags = []
        if character:
            clean_char = character.strip().lower().replace(" ", "_")
            api_query_tags.append(clean_char)

        clean_artist = None
        if artist:
            clean_artist = artist.lstrip("@").strip().lower().replace(" ", "_")
            if clean_artist.startswith("artist:"):
                clean_artist = clean_artist[7:]
            if clean_artist and clean_artist not in api_query_tags and len(api_query_tags) < max_api_tags:
                api_query_tags.append(clean_artist)

        # Резервируем слоты под служебные теги (рейтинг / -video / order:random)
        reserved_slots = 1 if api_type != "moebooru" else (2 if not character and not artist else 1)
        max_user_tags = max(1, max_api_tags - reserved_slots)

        cleaned_positive_tags = []
        unqueried_positive_tags = []

        for tag in positive_tags:
            tag_clean = tag.strip().lower().replace(" ", "_")
            if not tag_clean:
                continue
            if api_type == "moebooru" and tag_clean in moebooru_ignored:
                continue
            cleaned_positive_tags.append(tag_clean)
            if tag_clean not in api_query_tags:
                if len(api_query_tags) < max_user_tags:
                    api_query_tags.append(tag_clean)
                else:
                    unqueried_positive_tags.append(tag_clean)

        # Рейтинги и служебные теги для Moebooru и Gelbooru
        if content_mode == "light":
            has_rating = any("rating:" in t for t in api_query_tags)
            if not has_rating:
                rating_tag = "-rating:e" if api_type == "moebooru" else "-rating:explicit"
                if len(api_query_tags) >= max_api_tags:
                    popped = api_query_tags.pop()
                    unqueried_positive_tags.append(popped)
                api_query_tags.append(rating_tag)
        elif content_mode == "explicit" and api_type == "moebooru":
            if not any("rating:" in t for t in api_query_tags) and len(api_query_tags) < max_api_tags:
                api_query_tags.append("rating:e")

        if api_type == "moebooru":
            if not character and not artist and len(api_query_tags) < max_api_tags and "order:random" not in api_query_tags:
                api_query_tags.append("order:random")
        else:
            if len(api_query_tags) < max_api_tags and "-video" not in api_query_tags:
                api_query_tags.append("-video")

        # Добавляем ключевые отрицательные теги в поисковый запрос API, если есть свободные слоты
        primary_neg_map = {
            "futa": "futanari",
            "penis": "penis",
            "comic": "comic",
            "3d": "3d",
            "text": "text"
        }
        for neg in negative_tags:
            if len(api_query_tags) >= max_api_tags:
                break
            n = neg.lstrip("-").strip().lower().replace(" ", "_")
            tag_to_negate = primary_neg_map.get(n, n)
            neg_query_tag = f"-{tag_to_negate}"
            if neg_query_tag not in api_query_tags and tag_to_negate not in api_query_tags:
                api_query_tags.append(neg_query_tag)

        tags_query_str = " ".join(api_query_tags)
        if character and artist:
            char_label = f"{character} ({artist})"
        elif character:
            char_label = character
        elif artist:
            char_label = f"Художник: {artist}"
        else:
            char_label = "Случайный пул"

        log_callback(f"Поиск для '{char_label}' в {source_info['name']} (запрос: '{tags_query_str}')...")

        expanded_negatives = expand_negative_tags(negative_tags)

        cleaned_negative_artists = set()
        if negative_artists:
            for neg_a in negative_artists:
                na = neg_a.lstrip("-").lstrip("@").strip().lower().replace(" ", "_")
                if na.startswith("artist:"):
                    na = na[7:]
                if na:
                    cleaned_negative_artists.add(na)
                    cleaned_negative_artists.add(f"artist:{na}")

        all_candidates = []
        target_buffer = max(int(needed_count * 1.5), needed_count + 30)

        # Рандомизация страниц: адаптивно определяем размер пула страниц в зависимости от нужного числа карт (до 1024)
        pages_needed_est = math.ceil(target_buffer / 50) + 10
        max_possible_pages = max(120, pages_needed_est + 50) if not character else max(50, pages_needed_est + 20)
        available_pages = list(range(max_possible_pages))
        random.shuffle(available_pages)

        # Первые свежие страницы + случайные глубокие страницы из пула
        initial_sample_count = max(pages_needed_est, 25)
        pages_to_check = [0, 1, 2] + available_pages[:initial_sample_count]
        pages_to_check = list(dict.fromkeys(pages_to_check))
        # Оставшиеся страницы держим в резерве на случай большого количества дубликатов/истории
        remaining_reserve = [p for p in available_pages if p not in pages_to_check]
        page_queue = pages_to_check + remaining_reserve

        switched_to_fallback = False
        skipped_from_history = 0
        consecutive_empty_pages = 0
        api_type = source_info.get("api_type", "gelbooru")
        base_netloc = urllib.parse.urlparse(api_url).netloc

        for pid in page_queue:
            if len(all_candidates) >= target_buffer or self.should_stop:
                break

            if api_type == "moebooru":
                params = {
                    "page": pid + 1,
                    "limit": 100,
                    "tags": tags_query_str
                }
            else:
                params = {
                    "page": "dapi",
                    "s": "post",
                    "q": "index",
                    "json": "1",
                    "tags": tags_query_str,
                    "limit": 100,
                    "pid": pid
                }

            if source_key == "rule34" and rule34_api_key and rule34_user_id:
                params["api_key"] = rule34_api_key.strip()
                params["user_id"] = rule34_user_id.strip()

            resp_data, status_code = self._http_get_json(api_url, params)

            is_auth_error = (
                isinstance(resp_data, str) and (
                    "Missing authentication" in resp_data or
                    "Authentication failed" in resp_data
                )
            ) or (status_code in [401, 403] and source_key == "rule34")

            if is_auth_error and not switched_to_fallback:
                log_callback("Rule34.xxx требует API Key. Автоматически переключаюсь на Xbooru...")
                source_key = "xbooru"
                source_info = BOORU_SOURCES["xbooru"]
                api_url = source_info["api_url"]
                api_type = source_info.get("api_type", "gelbooru")
                base_netloc = urllib.parse.urlparse(api_url).netloc
                switched_to_fallback = True
                params = {
                    "page": "dapi",
                    "s": "post",
                    "q": "index",
                    "json": "1",
                    "tags": tags_query_str,
                    "limit": 100,
                    "pid": pid
                }
                resp_data, status_code = self._http_get_json(api_url, params)

            if not isinstance(resp_data, list):
                break

            if len(resp_data) == 0:
                consecutive_empty_pages += 1
                if consecutive_empty_pages >= 6:
                    break
                continue
            else:
                consecutive_empty_pages = 0

            for post in resp_data:
                file_url = post.get("file_url") or post.get("jpeg_url")
                post_id = post.get("id")
                api_hash = post.get("hash") or post.get("md5")

                if not file_url:
                    continue

                file_url = self._normalize_file_url(file_url, base_domain=base_netloc)

                ext = os.path.splitext(file_url)[1].lower()
                if ext not in [".jpg", ".jpeg", ".png"]:
                    continue

                # 1. Проверка текущей сессии
                if post_id and post_id in seen_post_ids:
                    continue
                if api_hash and api_hash in seen_api_hashes:
                    continue
                if file_url in seen_urls:
                    continue

                # 2. Проверка постоянной базы истории (были ли в прошлых колодах)
                if post_id and post_id in self.history["seen_post_ids"]:
                    skipped_from_history += 1
                    continue
                if api_hash and api_hash in self.history["seen_api_hashes"]:
                    skipped_from_history += 1
                    continue

                # 3. Фильтрация по отрицательным тегам, художникам и активным щитам защиты
                post_tags = set(post.get("tags", "").lower().split())
                if is_post_blocked_by_negatives(post_tags, negative_tags, expanded_negatives):
                    continue
                if cleaned_negative_artists and post_tags.intersection(cleaned_negative_artists):
                    continue

                # 3.1. Проверка авторства (если запрошен конкретный художник)
                if clean_artist:
                    has_artist_tag = (
                        clean_artist in post_tags
                        or f"artist:{clean_artist}" in post_tags
                        or any(t == clean_artist or t == f"artist:{clean_artist}" for t in post_tags)
                    )
                    post_author = str(post.get("author", "") or post.get("artist", "")).lower().replace(" ", "_")
                    if not has_artist_tag and post_author != clean_artist:
                        continue
                if filter_shock_content and any(is_shock_content_tag(t) for t in post_tags):
                    continue
                if filter_weird_fetishes and any(is_weird_fetish_tag(t) for t in post_tags):
                    continue

                # 3.2. Проверка положительных тегов, которые не поместились в лимит запроса API
                if unqueried_positive_tags:
                    missing_pos = False
                    for pt in unqueried_positive_tags:
                        if pt in ("explicit", "rating:explicit", "rating:e"):
                            if not (str(post.get("rating", "")).lower() in ("e", "explicit") or pt in post_tags):
                                missing_pos = True
                                break
                        else:
                            if pt not in post_tags and not any(pt in t for t in post_tags):
                                missing_pos = True
                                break
                    if missing_pos:
                        continue

                # 4. Фильтр откровенности контента (полный откровенный 18+ vs горячий SFW без наготы)
                if content_mode == "light":
                    # Горячий контент, но строго без полной наготы и половых актов
                    if is_full_nudity_or_sex(post, post_tags):
                        continue
                elif content_mode == "explicit":
                    rating = str(post.get("rating", "")).lower()
                    if rating in ("safe", "s", "general") and not is_full_nudity_or_sex(post, post_tags):
                        continue

                # 4. Фильтрация по годам
                if year_from or year_to:
                    post_year = self._parse_post_year(post)
                    if post_year:
                        if year_from and post_year < year_from:
                            continue
                        if year_to and post_year > year_to:
                            continue

                if post_id:
                    seen_post_ids.add(post_id)
                if api_hash:
                    seen_api_hashes.add(api_hash)
                seen_urls.add(file_url)

                all_candidates.append(post)

            time.sleep(0.12)

        random.shuffle(all_candidates)
        if skipped_from_history > 0:
            log_callback(f"Отсеяно {skipped_from_history} постов, уже использованных в прошлых колодах.")

        log_callback(f"Собрано {len(all_candidates)} уникальных кандидатов для '{char_label}' (нужно: {needed_count}).")
        return all_candidates

    def generate_default_card_back(self, width: int, height: int, title: str = "CUSTOM DECK") -> str:
        back_path = os.path.join(self.output_dir, "card_back.png")
        img = Image.new("RGB", (width, height), color=(24, 24, 32))
        draw = ImageDraw.Draw(img)

        border_margin = int(width * 0.06)
        draw.rectangle(
            [border_margin, border_margin, width - border_margin, height - border_margin],
            outline=(180, 140, 50),
            width=max(2, int(width * 0.015))
        )
        inner_margin = int(width * 0.09)
        draw.rectangle(
            [inner_margin, inner_margin, width - inner_margin, height - inner_margin],
            outline=(100, 80, 30),
            width=1
        )

        center_x = width // 2
        center_y = height // 2
        diamond_size = int(width * 0.28)
        draw.polygon(
            [
                (center_x, center_y - diamond_size),
                (center_x + diamond_size, center_y),
                (center_x, center_y + diamond_size),
                (center_x - diamond_size, center_y),
            ],
            outline=(180, 140, 50),
            fill=(36, 36, 50)
        )

        try:
            font = ImageFont.load_default()
        except Exception:
            font = None

        text = title.upper()
        draw.text((center_x, center_y), text, fill=(240, 210, 120), font=font, anchor="mm")
        img.save(back_path, "PNG")
        return back_path

    @staticmethod
    def prepare_card_image(raw_img: Image.Image, target_w: int, target_h: int, fit_mode: str = "cover") -> Image.Image:
        """
        Подгоняет арт под размеры карты:
        - 'cover': заполняет 100% карты, кадрируя лишние края по центру (без черных полос).
        - 'contain': размещает арт целиком на 100% без обрезки, а пустые поля
          заполняет размытым и мягко затемненным фоном из этого же арта.
        """
        if fit_mode == "contain":
            orig_w, orig_h = raw_img.size
            target_ratio = target_w / target_h
            orig_ratio = orig_w / orig_h

            # Если пропорции почти совпадают (погрешность < 2%)
            if abs(orig_ratio - target_ratio) < 0.02:
                return raw_img.resize((target_w, target_h), Image.Resampling.LANCZOS)

            # 1. Размытый фон из оригинального арта (заполняет всю карточку)
            bg = ImageOps.fit(raw_img, (target_w, target_h), Image.Resampling.BILINEAR)
            bg = bg.filter(ImageFilter.GaussianBlur(radius=18))

            # 2. Мягкое затемнение фона (35% черного), чтобы арт четко выделялся
            dark_layer = Image.new("RGB", (target_w, target_h), (0, 0, 0))
            bg = Image.blend(bg, dark_layer, 0.35)

            # 3. Масштабируем оригинальный арт так, чтобы он полностью влез без обрезки
            scale = min(target_w / orig_w, target_h / orig_h)
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            main_art = raw_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            # 4. Центрируем и накладываем поверх размытого фона
            offset_x = (target_w - new_w) // 2
            offset_y = (target_h - new_h) // 2
            bg.paste(main_art, (offset_x, offset_y))
            return bg

        # Режим по умолчанию: "cover" (во весь размер с кадрированием по центру)
        return ImageOps.fit(raw_img, (target_w, target_h), Image.Resampling.LANCZOS)

    def generate_deck(
        self,
        positive_tags: list[str],
        negative_tags: list[str],
        characters: list[str],
        total_cards: int,
        year_from: Optional[int],
        year_to: Optional[int],
        card_width: int = 300,
        card_height: int = 420,
        deck_title: str = "Custom R34 Deck",
        source: str = "xbooru",
        rule34_user_id: Optional[str] = None,
        rule34_api_key: Optional[str] = None,
        threads: int = 8,
        progress_callback: Optional[Callable[[dict], None]] = None,
        filter_shock_content: bool = True,
        filter_weird_fetishes: bool = True,
        content_mode: str = "balanced",
        filter_empty_center: bool = True,
        fit_mode: str = "cover",
        artists: Optional[list[str]] = None,
        negative_artists: Optional[list[str]] = None
    ) -> dict:
        self.is_running = True
        self.should_stop = False

        def report(status: str, pct: int):
            if progress_callback:
                progress_callback({
                    "status": status,
                    "percent": pct,
                    "is_running": self.is_running
                })

        report("Инициализация генерации...", 0)

        # Очищаем старые листы колоды (deck_sheet_*.png), чтобы они не копились между генерациями
        self.clean_old_sheets()

        clean_characters = [c.strip() for c in characters if c.strip()]
        clean_artists = [a.strip() for a in (artists or []) if a.strip()]
        clean_neg_artists = [na.strip() for na in (negative_artists or []) if na.strip()]
        generation_targets = []

        if clean_characters and clean_artists:
            combos = [(c, a) for c in clean_characters for a in clean_artists]
            n_combos = len(combos)
            base_count = total_cards // n_combos
            remainder = total_cards % n_combos
            for i, (c, a) in enumerate(combos):
                count = base_count + (1 if i < remainder else 0)
                if count > 0:
                    generation_targets.append((c, a, count))
        elif clean_characters:
            n_chars = len(clean_characters)
            base_count = total_cards // n_chars
            remainder = total_cards % n_chars
            for i, char in enumerate(clean_characters):
                count = base_count + (1 if i < remainder else 0)
                if count > 0:
                    generation_targets.append((char, None, count))
        elif clean_artists:
            n_art = len(clean_artists)
            base_count = total_cards // n_art
            remainder = total_cards % n_art
            for i, art in enumerate(clean_artists):
                count = base_count + (1 if i < remainder else 0)
                if count > 0:
                    generation_targets.append((None, art, count))
        else:
            generation_targets.append((None, None, total_cards))

        seen_post_ids = set()
        seen_api_hashes = set()
        seen_urls = set()
        seen_content_md5s = set()
        seen_visual_hashes = []

        pools_by_target = []
        for char, art, target_count in generation_targets:
            if self.should_stop:
                break
            posts = self.fetch_candidate_posts(
                character=char,
                positive_tags=positive_tags,
                negative_tags=negative_tags,
                year_from=year_from,
                year_to=year_to,
                needed_count=target_count,
                source=source,
                rule34_user_id=rule34_user_id,
                rule34_api_key=rule34_api_key,
                seen_post_ids=seen_post_ids,
                seen_api_hashes=seen_api_hashes,
                seen_urls=seen_urls,
                log_callback=lambda msg: report(msg, 5),
                filter_shock_content=filter_shock_content,
                filter_weird_fetishes=filter_weird_fetishes,
                content_mode=content_mode,
                artist=art,
                negative_artists=clean_neg_artists
            )
            pools_by_target.append((char, art, target_count, posts))

        total_candidates_collected = sum(len(p[3]) for p in pools_by_target)
        if total_candidates_collected == 0:
            self.is_running = False
            report("Не удалось найти изображения по заданным критериям.", 0)
            return {"success": False, "error": "Изображения не найдены"}

        report(f"Начало скачивания {total_cards} уникальных карт...", 10)

        processed_cards: list[Image.Image] = []
        duplicate_count = 0
        empty_center_skipped = 0

        photos_dir = os.path.join(self.output_dir, "photos")
        os.makedirs(photos_dir, exist_ok=True)
        for old_f in os.listdir(photos_dir):
            try:
                os.remove(os.path.join(photos_dir, old_f))
            except Exception:
                pass

        new_post_ids = []
        new_api_hashes = []
        new_content_md5s = []
        new_visual_hashes = []

        max_workers = max(1, min(int(threads or 8), 16))

        def _fetch_candidate(post_item):
            if self.should_stop:
                return None
            f_url = post_item.get("file_url") or post_item.get("jpeg_url")
            if not f_url:
                return None
            try:
                b_data = self._http_download_bytes(f_url)
                c_md5 = hashlib.md5(b_data).hexdigest()
                r_img = Image.open(BytesIO(b_data)).convert("RGB")
                dh = calculate_dhash(r_img)
                return {
                    "post": post_item,
                    "content_md5": c_md5,
                    "raw_img": r_img,
                    "v_hash": dh
                }
            except Exception:
                return None

        report(f"Параллельное скачивание карт (потоков: {max_workers})...", 10)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for char_name, art_name, target_count, candidate_posts in pools_by_target:
                if self.should_stop or len(processed_cards) >= total_cards:
                    break

                if char_name and art_name:
                    char_label = f"{char_name} ({art_name})"
                elif char_name:
                    char_label = char_name
                elif art_name:
                    char_label = f"Художник: {art_name}"
                else:
                    char_label = "Колода"
                downloaded_for_char = 0
                post_iter = iter(candidate_posts)
                futures = set()

                # Наполняем начальное окно задач для текущего персонажа
                initial_batch = min(len(candidate_posts), max_workers * 2)
                for _ in range(initial_batch):
                    try:
                        p = next(post_iter)
                        futures.add(executor.submit(_fetch_candidate, p))
                    except StopIteration:
                        break

                while futures and downloaded_for_char < target_count and len(processed_cards) < total_cards:
                    if self.should_stop:
                        for f in futures:
                            f.cancel()
                        break

                    done, futures = concurrent.futures.wait(
                        futures,
                        return_when=concurrent.futures.FIRST_COMPLETED
                    )

                    for f in done:
                        if self.should_stop or downloaded_for_char >= target_count or len(processed_cards) >= total_cards:
                            break

                        res = f.result()
                        if not res:
                            continue

                        # 1. Проверка MD5 (текущая колода + история)
                        c_md5 = res["content_md5"]
                        if c_md5 in seen_content_md5s or c_md5 in self.history["seen_content_md5s"]:
                            duplicate_count += 1
                            continue

                        # 2. Проверка визуального хэша dHash (текущая колода + история)
                        dh = res["v_hash"]
                        all_visual_hashes = seen_visual_hashes + self.history["seen_visual_hashes"]
                        if is_visual_duplicate(dh, all_visual_hashes, threshold=4):
                            duplicate_count += 1
                            continue

                        # 3. Проверка композиции (пустой центр и смещение объекта к самому краю)
                        if filter_empty_center and is_empty_center_composition(res["raw_img"]):
                            empty_center_skipped += 1
                            continue

                        # Карта уникальна!
                        seen_content_md5s.add(c_md5)
                        seen_visual_hashes.append(dh)

                        post = res["post"]
                        if post.get("id"):
                            new_post_ids.append(post["id"])
                        if post.get("hash") or post.get("md5"):
                            new_api_hashes.append(post.get("hash") or post.get("md5"))
                        new_content_md5s.append(c_md5)
                        new_visual_hashes.append(dh)

                        card_img = self.prepare_card_image(res["raw_img"], card_width, card_height, fit_mode)
                        processed_cards.append(card_img)
                        downloaded_for_char += 1

                        # Сохраняем индивидуальное фото
                        card_num = len(processed_cards)
                        photo_file = os.path.join(photos_dir, f"photo_{card_num:03d}.jpg")
                        card_img.save(photo_file, "JPEG", quality=95)

                        pct = 10 + int((card_num / total_cards) * 78)
                        if card_num % 5 == 0 or card_num == total_cards or downloaded_for_char == target_count:
                            report(f"Скачано: {card_num}/{total_cards} карт ({char_label}: {downloaded_for_char}/{target_count}) [{max_workers} потоков]...", pct)

                    # Добавляем в окно новые задачи, если карточек для персонажа ещё не хватает
                    while len(futures) < (max_workers * 2) and downloaded_for_char < target_count and len(processed_cards) < total_cards and not self.should_stop:
                        try:
                            p = next(post_iter)
                            futures.add(executor.submit(_fetch_candidate, p))
                        except StopIteration:
                            break

                # Отменяем незавершённые задачи для текущего пула перед переходом к следующему
                for f in futures:
                    f.cancel()

            # Добор недостающих карт из неиспользованных кандидатов всех пулов, если квота ещё не заполнена
            if len(processed_cards) < total_cards and not self.should_stop:
                for char_name, art_name, target_count, candidate_posts in pools_by_target:
                    if len(processed_cards) >= total_cards or self.should_stop:
                        break
                    for p in candidate_posts:
                        if len(processed_cards) >= total_cards or self.should_stop:
                            break
                        res = _fetch_candidate(p)
                        if not res:
                            continue
                        c_md5 = res["content_md5"]
                        if c_md5 in seen_content_md5s or c_md5 in self.history["seen_content_md5s"]:
                            duplicate_count += 1
                            continue
                        dh = res["v_hash"]
                        all_visual_hashes = seen_visual_hashes + self.history["seen_visual_hashes"]
                        if is_visual_duplicate(dh, all_visual_hashes, threshold=4):
                            duplicate_count += 1
                            continue
                        if filter_empty_center and is_empty_center_composition(res["raw_img"]):
                            empty_center_skipped += 1
                            continue
                        seen_content_md5s.add(c_md5)
                        seen_visual_hashes.append(dh)
                        post = res["post"]
                        if post.get("id"):
                            new_post_ids.append(post["id"])
                        if post.get("hash") or post.get("md5"):
                            new_api_hashes.append(post.get("hash") or post.get("md5"))
                        new_content_md5s.append(c_md5)
                        new_visual_hashes.append(dh)
                        card_img = self.prepare_card_image(res["raw_img"], card_width, card_height, fit_mode)
                        processed_cards.append(card_img)
                        card_num = len(processed_cards)
                        photo_file = os.path.join(photos_dir, f"photo_{card_num:03d}.jpg")
                        card_img.save(photo_file, "JPEG", quality=95)

        if duplicate_count > 0 or empty_center_skipped > 0:
            msgs = []
            if duplicate_count > 0:
                msgs.append(f"дубликатов: {duplicate_count}")
            if empty_center_skipped > 0:
                msgs.append(f"пустых/смещённых: {empty_center_skipped}")
            report(f"Отфильтровано {', '.join(msgs)}", 89)

        if not processed_cards:
            self.is_running = False
            return {"success": False, "error": "Не удалось загрузить ни одного уникального изображения"}

        # Запоминаем новые карты в историю
        self.history["seen_post_ids"].update(new_post_ids)
        self.history["seen_api_hashes"].update(new_api_hashes)
        self.history["seen_content_md5s"].update(new_content_md5s)
        self.history["seen_visual_hashes"].extend(new_visual_hashes)
        self._save_history()

        report(f"Сборка листов колоды и тир-лист стола ({len(processed_cards)} карт)...", 90)

        random.shuffle(processed_cards)

        COLUMNS = 10
        MAX_PER_SHEET = 70
        generated_sheets = []

        total_cards_count = len(processed_cards)
        num_sheets = math.ceil(total_cards_count / MAX_PER_SHEET)

        # Гарантируем чистоту папки перед записью новой партии листов
        self.clean_old_sheets()

        for sheet_idx in range(num_sheets):
            start_i = sheet_idx * MAX_PER_SHEET
            end_i = min(start_i + MAX_PER_SHEET, total_cards_count)
            sheet_cards = processed_cards[start_i:end_i]
            sheet_card_count = len(sheet_cards)

            rows = math.ceil(sheet_card_count / COLUMNS)
            sheet_w = COLUMNS * card_width
            sheet_h = rows * card_height

            sheet_img = Image.new("RGB", (sheet_w, sheet_h), color=(0, 0, 0))

            for c_idx, card in enumerate(sheet_cards):
                c_col = c_idx % COLUMNS
                c_row = c_idx // COLUMNS
                sheet_img.paste(card, (c_col * card_width, c_row * card_height))

            sheet_filename = f"deck_sheet_{sheet_idx + 1}.png"
            sheet_filepath = os.path.join(self.output_dir, sheet_filename)
            sheet_img.save(sheet_filepath, "PNG")

            generated_sheets.append({
                "filename": sheet_filename,
                "path": sheet_filepath,
                "file_uri": to_file_uri(sheet_filepath),
                "width": COLUMNS,
                "height": rows,
                "card_count": sheet_card_count
            })

        back_path = self.generate_default_card_back(card_width, card_height, title=deck_title)
        back_uri = to_file_uri(back_path)

        # Генерируем текстуру стола с разметкой Tier List (S, A+, A, B+, B, C+, C)
        table_path = os.path.join(self.output_dir, "tier_table.png")
        create_tier_table_image(table_path)
        table_uri = to_file_uri(table_path)

        # Генерируем стилизованный тёмный фон (без 18+) от засветов на картах
        sky_path = os.path.join(self.output_dir, "custom_sky.jpg")
        create_dark_anime_skybox(sky_path)
        sky_uri = to_file_uri(sky_path)

        tts_json_path = os.path.join(self.output_dir, "tts_saved_deck.json")
        self.create_tts_deck_json(
            json_path=tts_json_path,
            sheets=generated_sheets,
            back_url=back_uri,
            deck_title=deck_title,
            table_url=table_uri,
            sky_url=sky_uri,
            is_saved_game=False
        )

        report(f"Готово! Собрано {total_cards_count} карт на {num_sheets} листах. В истории теперь: {len(self.history['seen_content_md5s'])} карт.", 100)
        self.is_running = False

        return {
            "success": True,
            "deck_title": deck_title,
            "total_cards": total_cards_count,
            "sheets": generated_sheets,
            "card_back": {
                "filename": "card_back.png",
                "path": back_path
            },
            "tier_table": {
                "filename": "tier_table.png",
                "path": table_path
            },
            "custom_sky": {
                "filename": "custom_sky.jpg",
                "path": sky_path
            },
            "saved_object_json": {
                "filename": "tts_saved_deck.json",
                "path": tts_json_path
            },
            "duplicates_filtered": duplicate_count,
            "empty_center_filtered": empty_center_skipped,
            "history_total": len(self.history["seen_content_md5s"])
        }

    def create_tts_deck_json(
        self,
        json_path: str,
        sheets: list[dict],
        back_url: str,
        deck_title: str,
        table_url: Optional[str] = None,
        sky_url: Optional[str] = None,
        is_saved_game: bool = False
    ):
        """Создаёт структуру JSON для TTS с разметкой Tier-стола и единой колодой."""
        deck_ids = []
        custom_deck_map = {}
        contained_objects = []

        card_counter = 0
        for sheet_idx, sheet in enumerate(sheets, start=1):
            face_url = sheet.get("file_uri", sheet["filename"])
            custom_deck_map[str(sheet_idx)] = {
                "FaceURL": face_url,
                "BackURL": back_url,
                "NumWidth": sheet["width"],
                "NumHeight": sheet["height"],
                "BackIsHidden": True,
                "UniqueBack": False,
                "Type": 0
            }

            for c_in_sheet in range(sheet["card_count"]):
                card_counter += 1
                card_id = sheet_idx * 100 + c_in_sheet
                deck_ids.append(card_id)
                contained_objects.append({
                    "GUID": f"{0xc00000 + card_counter:06x}",
                    "Name": "Card",
                    "Transform": {
                        "posX": 35.0, "posY": 1.5, "posZ": 13.5,
                        "rotX": 0.0, "rotY": 180.0, "rotZ": 180.0,
                        "scaleX": 0.58, "scaleY": 1.0, "scaleZ": 0.58
                    },
                    "Nickname": f"Card {card_counter}",
                    "Description": "",
                    "GMNotes": "",
                    "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
                    "ColorDiffuse": {"r": 0.713235259, "g": 0.713235259, "b": 0.713235259},
                    "LayoutGroupSortIndex": 0,
                    "Value": 0,
                    "Locked": False,
                    "Grid": True,
                    "Snap": True,
                    "IgnoreFoW": False,
                    "MeasureMovement": False,
                    "DragSelectable": True,
                    "Autoraise": True,
                    "Sticky": True,
                    "Tooltip": True,
                    "GridProjection": False,
                    "HideWhenFaceDown": True,
                    "Hands": True,
                    "CardID": card_id,
                    "SidewaysCard": False,
                    "CustomDeck": {
                        str(sheet_idx): custom_deck_map[str(sheet_idx)]
                    },
                    "LuaScript": "",
                    "LuaScriptState": "",
                    "XmlUI": ""
                })

        # Колода появляется прямо в верхней зоне "MAIN DECK" на тир-столе (posX: 35.0, posZ: 13.5)
        deck_object = {
            "GUID": "d00001",
            "Name": "DeckCustom",
            "Transform": {
                "posX": 35.0,
                "posY": 1.5,
                "posZ": 13.5,
                "rotX": 0.0,
                "rotY": 180.0,
                "rotZ": 180.0,
                "scaleX": 0.58,
                "scaleY": 1.0,
                "scaleZ": 0.58
            },
            "Nickname": deck_title,
            "Description": f"Колода из {card_counter} карт ({len(sheets)} листов).",
            "GMNotes": "",
            "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
            "ColorDiffuse": {"r": 0.713235259, "g": 0.713235259, "b": 0.713235259},
            "LayoutGroupSortIndex": 0,
            "Value": 0,
            "Locked": False,
            "Grid": True,
            "Snap": True,
            "IgnoreFoW": False,
            "MeasureMovement": False,
            "DragSelectable": True,
            "Autoraise": True,
            "Sticky": True,
            "Tooltip": True,
            "GridProjection": False,
            "HideWhenFaceDown": True,
            "Hands": False,
            "SidewaysCard": False,
            "DeckIDs": deck_ids,
            "CustomDeck": custom_deck_map,
            "ContainedObjects": contained_objects,
            "LuaScript": "",
            "LuaScriptState": "",
            "XmlUI": ""
        }

        if is_saved_game:
            tts_save_data = {
                "SaveName": deck_title,
                "EpochTime": int(time.time()),
                "Date": datetime.now().strftime("%m/%d/%Y %I:%M:%S %p"),
                "VersionNumber": "v13.2.2",
                "GameMode": "Tier List Card Game",
                "GameType": "Card Game",
                "GameComplexity": "Low Complexity",
                "PlayingTime": [0, 60],
                "PlayerCounts": [1, 8],
                "Tags": ["Card Games", "Custom Deck", "Adult", "TTS_Deck_Builder"],
                "Gravity": 1.0,
                "PlayArea": 0.5,
                "Table": "Table_Custom",
                "TableURL": table_url or "",
                "Sky": "Sky_Custom" if sky_url else "Sky_Cathedral",
                "SkyURL": sky_url or "",
                "Note": f"Колода: {deck_title} ({card_counter} карт). Сгенерировано в Tabletop Simulator Deck Builder.",
                "TabStates": get_default_tab_states(),
                "MusicPlayer": {
                    "RepeatSong": False,
                    "PlaylistEntry": -1,
                    "CurrentAudioTitle": "Empty",
                    "CurrentAudioURL": "",
                    "AudioLibrary": []
                },
                "LuaScript": get_tier_table_lua_script(),
                "LuaScriptState": "",
                "XmlUI": get_tier_table_xml_ui(),
                "Grid": {
                    "Type": 0,
                    "Lines": False,
                    "Color": {"r": 0.0, "g": 0.0, "b": 0.0},
                    "Opacity": 0.75,
                    "ThickLines": False,
                    "Snapping": False,
                    "Offset": False,
                    "BothSnapping": False,
                    "xSize": 0.5,
                    "ySize": 0.5,
                    "PosOffset": {"x": 0.0, "y": 1.0, "z": 0.0}
                },
                "Lighting": {
                    "LightIntensity": 0.50,
                    "LightColor": {"r": 0.98, "g": 0.96, "b": 1.0},
                    "AmbientIntensity": 0.95,
                    "AmbientType": 1,
                    "AmbientSkyColor": {"r": 0.32, "g": 0.28, "b": 0.42},
                    "AmbientEquatorColor": {"r": 0.24, "g": 0.22, "b": 0.32},
                    "AmbientGroundColor": {"r": 0.14, "g": 0.12, "b": 0.18},
                    "ReflectionIntensity": 0.18,
                    "LutIndex": 0,
                    "LutContribution": 1.0,
                    "LutURL": ""
                },
                "Hands": {
                    "Enable": True,
                    "DisableUnused": False,
                    "Hiding": 0
                },
                "ComponentTags": {"labels": []},
                "Turns": {
                    "Enable": False,
                    "Type": 0,
                    "TurnOrder": [],
                    "Reverse": False,
                    "SkipEmpty": False,
                    "DisableInteractions": False,
                    "PassTurns": True,
                    "TurnColor": ""
                },
                "DecalPallet": [],
                "VectorLines": [],
                "ObjectStates": [deck_object] + create_default_hand_triggers() + create_default_control_board()
            }
        else:
            tts_save_data = {
                "SaveName": deck_title,
                "Date": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                "VersionNumber": "v13.2.2",
                "GameMode": "",
                "GameType": "",
                "GameComplexity": "",
                "Tags": ["Custom Deck", "Cards", "TTS_Deck_Builder"],
                "Creator": "TTS_Deck_Builder",
                "Gravity": 1.0,
                "PlayArea": 0.5,
                "DateSaved": datetime.now().isoformat(),
                "ObjectStates": [deck_object]
            }

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(tts_save_data, f, indent=2, ensure_ascii=False)
