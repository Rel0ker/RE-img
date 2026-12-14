"""RE:img: tray screenshot utility for Windows."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
import webbrowser
import winreg
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import BooleanVar, StringVar, filedialog, ttk

from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageOps, ImageTk
import pystray


API_URL = "https://go-re.ru/api.php?mode=media"
API_SHORT_URL = "https://go-re.ru/api.php?mode=short"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
SETTINGS_KEY = r"Software\REimg"
APP_VERSION = "1.3.2"

IMAGE_HOST_LABELS = {
    "gore": "go-re.ru",
    "catbox": "Catbox",
    "litterbox": "Litterbox",
}
IMAGE_HOST_BY_LABEL = {label: key for key, label in IMAGE_HOST_LABELS.items()}


HOTKEY_DEFAULTS = ("Ctrl + Alt + S", "Ctrl + Shift + X")
HOTKEY_MODIFIERS = {"Ctrl": 0x0002, "Alt": 0x0001, "Shift": 0x0004}
HOTKEY_KEYS = {
    "Space": 0x20,
    "Tab": 0x09,
    "Enter": 0x0D,
    "Esc": 0x1B,
    "Insert": 0x2D,
    "Delete": 0x2E,
    "Home": 0x24,
    "End": 0x23,
    "PageUp": 0x21,
    "PageDown": 0x22,
    "Left": 0x25,
    "Up": 0x26,
    "Right": 0x27,
    "Down": 0x28,
    "BackSpace": 0x08,
    "PrintScreen": 0x2C,
    "Pause": 0x13,
    "CapsLock": 0x14,
    "NumLock": 0x90,
    "ScrollLock": 0x91,
    "Minus": 0xBD,
    "Equal": 0xBB,
    "Comma": 0xBC,
    "Period": 0xBE,
    "Slash": 0xBF,
    "Backslash": 0xDC,
    "Semicolon": 0xBA,
    "Apostrophe": 0xDE,
    "BracketLeft": 0xDB,
    "BracketRight": 0xDD,
    **{f"F{number}": 0x70 + number - 1 for number in range(1, 25)},
}


def rounded_rect_points(x1, y1, x2, y2, radius=18):
    radius = max(2, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    return (
        x1 + radius, y1,
        x2 - radius, y1,
        x2, y1,
        x2, y1 + radius,
        x2, y2 - radius,
        x2, y2,
        x2 - radius, y2,
        x1 + radius, y2,
        x1, y2,
        x1, y2 - radius,
        x1, y1 + radius,
        x1, y1,
    )


class RoundedButton(tk.Canvas):
    def __init__(self, parent, text, command, *, width=180, height=44,
                 background="#007aff", foreground="#ffffff", hover=None,
                 radius=14, font=("Segoe UI", 10, "bold"), **kwargs):
        self.command = command
        self.label = text
        self.normal_color = background
        self.hover_color = hover or background
        self.foreground = foreground
        self.radius = radius
        self.font = font
        self.enabled = True
        super().__init__(parent, width=width, height=height, bd=0,
                         highlightthickness=0, bg=parent.cget("bg"),
                         cursor="hand2", takefocus=True, **kwargs)
        self.bind("<Configure>", self._draw)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Return>", self._on_click)
        self.bind("<space>", self._on_click)
        self._draw()

    def _draw(self, _event=None):
        self.delete("all")
        width = max(self.winfo_width(), int(self.cget("width")))
        height = max(self.winfo_height(), int(self.cget("height")))
        self.create_polygon(*rounded_rect_points(1, 1, width - 1, height - 1, self.radius),
                            smooth=True, splinesteps=18,
                            fill=self.normal_color if self.enabled else "#303641",
                            outline="")
        self.create_text(width / 2, height / 2, text=self.label,
                         fill=self.foreground if self.enabled else "#858b98",
                         font=self.font)

    def _on_enter(self, _event=None):
        if self.enabled:
            self.normal_color, self._old_color = self.hover_color, self.normal_color
            self._draw()

    def _on_leave(self, _event=None):
        if self.enabled and hasattr(self, "_old_color"):
            self.normal_color = self._old_color
            self._draw()

    def _on_click(self, _event=None):
        if self.enabled:
            self.command()
            return "break"

    def set_text(self, text):
        self.label = text
        self._draw()

    def set_colors(self, background, foreground, hover=None):
        self.normal_color = background
        self.hover_color = hover or background
        self.foreground = foreground
        self._old_color = background
        self._draw()

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self.configure(cursor="hand2" if self.enabled else "arrow")
        self._draw()


def asset_path(name):
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return root / "assets" / name


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class ACCENT_POLICY(ctypes.Structure):
    _fields_ = [
        ("AccentState", ctypes.c_int),
        ("AccentFlags", ctypes.c_int),
        ("GradientColor", wintypes.DWORD),
        ("AnimationId", ctypes.c_int),
    ]


class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
    _fields_ = [
        ("Attribute", ctypes.c_int),
        ("Data", ctypes.c_void_p),
        ("SizeOfData", ctypes.c_size_t),
    ]


def enable_acrylic(window):
    """Ask Windows for a dark acrylic blur behind this top-level window."""
    try:
        policy = ACCENT_POLICY(4, 2, 0xD9241B17, 0)  # Acrylic, dark tint, ~85% opacity.
        data = WINDOWCOMPOSITIONATTRIBDATA(19, ctypes.cast(ctypes.pointer(policy), ctypes.c_void_p), ctypes.sizeof(policy))
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        apply = user32.SetWindowCompositionAttribute
        apply.argtypes = (wintypes.HWND, ctypes.POINTER(WINDOWCOMPOSITIONATTRIBDATA))
        apply.restype = wintypes.BOOL
        return bool(apply(wintypes.HWND(window.winfo_id()), ctypes.byref(data)))
    except Exception:
        return False


def set_image_clipboard(image: Image.Image):
    """Put a DIB image on the Windows clipboard."""
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="BMP")
    dib = buffer.getvalue()[14:]
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
    user32.SetClipboardData.restype = ctypes.c_void_p
    handle = kernel32.GlobalAlloc(0x0002, len(dib))
    if not handle:
        raise OSError("Не удалось выделить память для изображения")
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        raise OSError("Не удалось подготовить изображение для буфера обмена")
    try:
        ctypes.memmove(pointer, dib, len(dib))
    finally:
        kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(handle)
        raise OSError("Не удалось открыть буфер обмена")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(8, handle):
            kernel32.GlobalFree(handle)
            raise OSError("Не удалось скопировать изображение")
    finally:
        user32.CloseClipboard()


def make_multipart(file_path: Path, boundary: str, *, file_field="files[]", fields=None) -> bytes:
    body = bytearray()
    for name, value in (fields or {}).items():
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(f'Content-Disposition: form-data; name="{file_field}"; filename="screenshot.png"\r\n'.encode("ascii"))
    body.extend(b"Content-Type: image/png\r\n\r\n")
    body.extend(file_path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return bytes(body)


def multipart_request(url, file_path, *, file_field, fields=None, headers=None, timeout=60):
    boundary = "----REimg" + uuid.uuid4().hex
    request_headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": f"REimg/{APP_VERSION}",
        "Connection": "close",
    }
    request_headers.update(headers or {})
    request = urllib.request.Request(
        url, data=make_multipart(file_path, boundary, file_field=file_field, fields=fields),
        headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {error.code}: {detail[:350]}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(f"ошибка соединения: {reason}") from error


def find_url(value):
    """Find the public URL in the API response, including nested file objects."""
    preferred = {"url", "link", "short_url", "share_url", "public_url", "media_url", "page", "direct_url", "original_url", "view_url"}

    def normalize(candidate):
        if not isinstance(candidate, str):
            return None
        candidate = candidate.strip()
        match = re.search(r"https?://[^\s\"'<>]+", candidate)
        if match:
            return match.group(0).rstrip(".,;)")
        if candidate.startswith("//"):
            return "https:" + candidate
        if candidate.startswith("/"):
            return "https://go-re.ru" + candidate
        if re.match(r"^(?:media|uploads?|files?)/", candidate, re.IGNORECASE):
            return "https://go-re.ru/" + candidate
        return None

    if isinstance(value, dict):
        for key, candidate in value.items():
            lowered = str(key).lower()
            if lowered in preferred or "url" in lowered or "link" in lowered:
                result = normalize(candidate)
                if result:
                    return result
        for candidate in value.values():
            result = find_url(candidate)
            if result:
                return result
    elif isinstance(value, list):
        for candidate in value:
            result = find_url(candidate)
            if result:
                return result
    elif isinstance(value, str):
        return normalize(value)
    return None


def upload_image(file_path: Path) -> str:
    raw = None
    for attempt in range(2):
        try:
            raw = multipart_request(API_URL, file_path, file_field="files[]", timeout=60)
            break
        except RuntimeError as error:
            if attempt:
                raise RuntimeError(f"go-re.ru: {error}") from error
            time.sleep(1)
    try:
        payload = json.loads(raw or "")
    except json.JSONDecodeError:
        payload = raw or ""
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(str(payload.get("error") or payload.get("message") or "Загрузка не удалась"))
    link = find_url(payload)
    if not link:
        raise RuntimeError(f"API загрузило файл, но не вернуло ссылку. Ответ: {(raw or '')[:500]}")
    return link


def upload_catbox(file_path: Path, temporary=False) -> str:
    if temporary:
        endpoint = "https://litterbox.catbox.moe/resources/internals/api.php"
        fields = {"reqtype": "fileupload", "time": "72h"}
        label = "Litterbox"
    else:
        endpoint = "https://catbox.moe/user/api.php"
        fields = {"reqtype": "fileupload"}
        label = "Catbox"
    raw = multipart_request(endpoint, file_path, file_field="fileToUpload", fields=fields)
    link = find_url(raw)
    if not link:
        raise RuntimeError(f"{label}: сервис не вернул ссылку. Ответ: {raw[:250]}")
    return link


def upload_to_host(file_path: Path, provider: str) -> str:
    if provider == "gore":
        return upload_image(file_path)
    if provider == "catbox":
        return upload_catbox(file_path)
    if provider == "litterbox":
        return upload_catbox(file_path, temporary=True)
    raise RuntimeError("Неизвестный хостинг изображений")


def response_short_url(raw, *, provider, original_url=None):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw
    if isinstance(payload, dict) and (payload.get("success") is False or payload.get("error")):
        raise RuntimeError(f"{provider}: {payload.get('error') or payload.get('message') or 'запрос отклонён'}")

    preferred = ("short_url", "shorturl", "short_link", "shortlink", "shortUrl", "shortLink",
                 "short", "tiny_url", "tinyUrl", "link", "url")
    def search(value):
        if isinstance(value, dict):
            for key in preferred:
                if key in value:
                    result = find_url(value[key])
                    if result and result.rstrip("/") != (original_url or "").rstrip("/"):
                        return result
            for item in value.values():
                result = search(item)
                if result:
                    return result
        elif isinstance(value, list):
            for item in value:
                result = search(item)
                if result:
                    return result
        elif isinstance(value, str):
            result = find_url(value)
            if result and result.rstrip("/") != (original_url or "").rstrip("/"):
                return result
        return None

    link = search(payload)
    if not link:
        raise RuntimeError(f"{provider}: сервис не вернул короткую ссылку. Ответ: {str(raw)[:250]}")
    return link


def shorten_gore(url: str) -> str:
    data = urllib.parse.urlencode({"url": url, "format": "text"}).encode("utf-8")
    request = urllib.request.Request(
        API_SHORT_URL,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/plain, application/json", "User-Agent": f"REimg/{APP_VERSION}", "Connection": "close"},
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"go-re.ru вернул HTTP {error.code}: {detail[:250]}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(f"не удалось подключиться к go-re.ru: {reason}") from error
    return response_short_url(raw, provider="go-re.ru", original_url=url)


def shorten_clck(url: str) -> str:
    endpoint = "https://clck.ru/--?" + urllib.parse.urlencode({"url": url})
    request = urllib.request.Request(endpoint, headers={"User-Agent": f"REimg/{APP_VERSION}"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"clck.ru вернул HTTP {error.code}: {detail[:250]}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(f"не удалось подключиться к clck.ru: {reason}") from error
    return response_short_url(raw, provider="clck.ru", original_url=url)


def open_default_browser(url: str):
    try:
        if webbrowser.open(url, new=2, autoraise=True):
            return
    except Exception:
        pass
    try:
        os.startfile(url)
    except Exception as exc:
        raise RuntimeError(f"Ссылка создана, но браузер не открылся: {url}\n{exc}") from exc


class REimgApp:
    BG = "#0c1018"
    CARD = "#1a202b"
    INK = "#f7f8fc"
    MUTED = "#b0bacb"
    ACCENT = "#a6b2ff"
    ACCENT_SOFT = "#2c3552"
    BORDER = "#394458"

    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("RE:img")
        root.geometry("700x890")
        root.resizable(False, False)
        root.configure(bg=self.BG)
        root.option_add("*Font", ("Segoe UI", 10))
        try:
            root.iconbitmap(str(asset_path("reimg.ico")))
        except Exception:
            pass
        self.folder = StringVar(value=str(Path.home() / "Pictures" / "Скриншоты"))
        self.status = StringVar(value="Готово к снимку")
        self.autostart = BooleanVar(value=self.autostart_enabled())
        self.hotkey_bindings = self.load_hotkeys()
        self.primary_hotkey_var = StringVar(value=self.hotkey_bindings[0])
        self.tray_icon = None
        self.hotkey_thread_id = None
        self.hotkeys_registered = []
        self.hotkey_conflicts = []
        self.hotkeys_paused = False
        self.overlay = None
        self.action_bar = None
        self.progress_window = None
        self.progress_bar = None
        self.pending_image = None
        self.active_monitor_bounds = None
        self.hotkey_capture_target = None
        self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
        self.last_image_digest = None
        self.history_limit = self.load_history_limit()
        self.history_images = []
        self.image_host = self.load_service_settings()

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Path.TEntry", padding=(12, 9), fieldbackground="#202530",
                        foreground=self.INK, bordercolor=self.BORDER)
        style.configure("Hotkey.TEntry", padding=(12, 10), fieldbackground="#202530",
                        foreground=self.INK, bordercolor=self.BORDER,
                        insertcolor=self.ACCENT)
        style.configure("History.TSpinbox", padding=(6, 4), fieldbackground="#202530",
                        foreground=self.INK, bordercolor=self.BORDER, arrowsize=12)

        main = tk.Frame(root, bg=self.BG, padx=30, pady=24)
        main.pack(fill="both", expand=True)

        header = tk.Frame(main, bg=self.BG)
        header.pack(fill="x", pady=(0, 18))
        try:
            brand_image = Image.open(asset_path("reimg-app.png")).convert("RGBA").resize((38, 38), Image.Resampling.LANCZOS)
            self.brand_photo = ImageTk.PhotoImage(brand_image)
            tk.Label(header, image=self.brand_photo, bg=self.BG).pack(side="left", padx=(0, 10))
        except Exception:
            self.brand_photo = None
        tk.Label(header, text="RE:img", bg=self.BG, fg=self.INK,
                 font=("Segoe UI", 15, "bold")).pack(side="left")
        RoundedButton(header, "Настройки", self.show_settings,
                      width=140, height=40, background=self.CARD, foreground=self.INK,
                      hover="#252b38", radius=14,
                      font=("Segoe UI", 9, "bold")).pack(side="right")

        tk.Label(main, text="Снимок — в один шаг", bg=self.BG, fg=self.INK,
                 font=("Segoe UI", 25, "bold")).pack(anchor="w")
        tk.Label(main, text="Выберите, что хотите захватить.", bg=self.BG,
                 fg=self.MUTED, font=("Segoe UI", 11)).pack(anchor="w", pady=(3, 16))

        quick = self.rounded_card(main, height=132)
        quick_top = tk.Frame(quick, bg=self.CARD)
        quick_top.pack(fill="x", padx=20, pady=(14, 8))
        tk.Label(quick_top, text="Своя рамка RE:img", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 12, "bold")).pack(side="left")
        self.hotkey_badge = tk.Label(quick_top, text=self.hotkey_bindings[0],
                                     bg=self.ACCENT_SOFT, fg=self.ACCENT,
                                     font=("Segoe UI", 9, "bold"), padx=11, pady=5)
        self.hotkey_badge.pack(side="right")
        self.main_capture_button = RoundedButton(
            quick, "Выделить область", self.start_custom_capture,
            width=260, height=46, background=self.ACCENT, foreground="#11182a",
            hover="#8998ea", radius=15, font=("Segoe UI", 10, "bold"))
        self.main_capture_button.pack(fill="x", padx=20, pady=(0, 16))

        modes = self.rounded_card(main, height=112)
        tk.Label(modes, text="Быстрый выбор режима", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=20, pady=(14, 8))
        mode_row = tk.Frame(modes, bg=self.CARD)
        mode_row.pack(fill="x", padx=16, pady=(0, 15))
        for label, mode in (("Экран", "screen"), ("Приложение", "app"), ("Область Windows", "native")):
            RoundedButton(mode_row, label, lambda selected=mode: self.start_capture_mode(selected),
                          height=42, background="#252b38", foreground=self.INK,
                          hover="#343d50", radius=13,
                          font=("Segoe UI", 9, "bold")).pack(side="left", fill="x", expand=True, padx=4)

        history = self.rounded_card(main, height=212)
        history_header = tk.Frame(history, bg=self.CARD)
        history_header.pack(fill="x", padx=20, pady=(13, 5))
        tk.Label(history_header, text="Последние снимки", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        self.history_canvas = tk.Canvas(history, height=144, bg=self.CARD, bd=0,
                                        highlightthickness=0)
        self.history_canvas.pack(fill="x", padx=14, pady=(0, 0))
        self.history_scrollbar = tk.Scrollbar(history, orient="horizontal", command=self.history_canvas.xview,
                                               bg="#252b38", troughcolor=self.CARD, activebackground="#343d50",
                                               bd=0, highlightthickness=0)
        self.history_scrollbar.pack(fill="x", padx=18, pady=(0, 7))
        self.history_canvas.configure(xscrollcommand=self.history_scrollbar.set)
        self.history_row = tk.Frame(self.history_canvas, bg=self.CARD)
        self.history_window = self.history_canvas.create_window(0, 0, anchor="nw", window=self.history_row)
        self.history_row.bind("<Configure>", lambda _event: self.history_canvas.configure(
            scrollregion=self.history_canvas.bbox("all")))
        self.trim_history()
        self.refresh_history()

        storage = self.rounded_card(main, height=150)
        tk.Label(storage, text="Папка скриншотов", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=20, pady=(14, 7))
        folder_row = tk.Frame(storage, bg=self.CARD)
        folder_row.pack(fill="x", padx=18)
        ttk.Entry(folder_row, textvariable=self.folder, style="Path.TEntry").pack(side="left", fill="x", expand=True)
        RoundedButton(folder_row, "Обзор", self.choose_folder, width=88, height=40,
                      background="#252b38", foreground=self.INK, hover="#343d50",
                      radius=12, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(8, 0))
        tk.Checkbutton(storage, text="Запускать вместе с Windows", variable=self.autostart,
                       command=self.update_autostart, bg=self.CARD, fg=self.INK,
                       activebackground=self.CARD, activeforeground=self.INK,
                       selectcolor=self.ACCENT_SOFT, font=("Segoe UI", 9),
                       relief="flat", bd=0).pack(anchor="w", padx=18, pady=(10, 4))

        status_row = tk.Frame(main, bg=self.BG)
        status_row.pack(fill="x", pady=(10, 0))
        tk.Label(status_row, text="●", bg=self.BG, fg="#34c759",
                 font=("Segoe UI", 10, "bold")).pack(side="left", padx=(2, 7))
        tk.Label(status_row, textvariable=self.status, bg=self.BG, fg=self.MUTED,
                 font=("Segoe UI", 9)).pack(side="left")

        root.protocol("WM_DELETE_WINDOW", self.hide_window)
        root.after(100, lambda: enable_acrylic(root))
        self.ensure_autostart_default()
        self.start_tray()
        self.start_hotkey_listener()
        root.after(350, self.poll_clipboard)

    def rounded_card(self, parent, height):
        canvas = tk.Canvas(parent, height=height, bd=0, highlightthickness=0,
                           bg=self.BG)
        canvas.pack(fill="x", pady=5)
        panel = tk.Frame(canvas, bg=self.CARD)
        shape = canvas.create_polygon(0, 0, 1, 1, smooth=True, splinesteps=18,
                                      fill=self.CARD, outline="")
        window = canvas.create_window(16, 12, anchor="nw", window=panel)

        def resize(event):
            canvas.coords(shape, *rounded_rect_points(2, 2, event.width - 2,
                                                       event.height - 2, 18))
            canvas.itemconfigure(window, width=max(100, event.width - 32))

        canvas.bind("<Configure>", resize)
        return panel

    @staticmethod
    def autostart_configured():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, "AutostartConfigured")
                return True
        except OSError:
            return False

    @staticmethod
    def startup_command():
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        return f'"{sys.executable}" "{Path(__file__).resolve()}"'

    @classmethod
    def autostart_enabled(cls):
        if not cls.autostart_configured():
            return True
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                try:
                    command, _ = winreg.QueryValueEx(key, "REimg")
                except FileNotFoundError:
                    command, _ = winreg.QueryValueEx(key, "ShotLink")
                current = cls.startup_command()
                if command != current:
                    winreg.SetValueEx(key, "REimg", 0, winreg.REG_SZ, current)
                try:
                    winreg.DeleteValue(key, "ShotLink")
                except FileNotFoundError:
                    pass
                return True
        except OSError:
            return False

    def ensure_autostart_default(self):
        if self.autostart_configured():
            return
        try:
            self.write_autostart_preference(True)
        except OSError as exc:
            self.autostart.set(False)
            self.status.set(f"Автозапуск не включён: {exc}")

    @classmethod
    def write_autostart_preference(cls, enabled):
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, "REimg", 0, winreg.REG_SZ, cls.startup_command())
            else:
                try:
                    winreg.DeleteValue(key, "REimg")
                except FileNotFoundError:
                    pass
            try:
                winreg.DeleteValue(key, "ShotLink")
            except FileNotFoundError:
                pass
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "AutostartConfigured", 0, winreg.REG_DWORD, 1)

    def update_autostart(self):
        try:
            self.write_autostart_preference(self.autostart.get())
            self.notify("Автозапуск включён" if self.autostart.get() else "Автозапуск выключен")
        except OSError as exc:
            self.autostart.set(not self.autostart.get())
            self.notify(str(exc), "Не удалось изменить автозапуск")

    @staticmethod
    def load_hotkeys():
        values = list(HOTKEY_DEFAULTS)
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_READ) as key:
                for index, name in enumerate(("HotkeyPrimary", "HotkeySecondary")):
                    try:
                        value, _ = winreg.QueryValueEx(key, name)
                        if isinstance(value, str):
                            values[index] = value
                    except FileNotFoundError:
                        pass
        except OSError:
            pass
        if not REimgApp.hotkey_to_win(values[0]):
            values[0] = HOTKEY_DEFAULTS[0]
        if values[1] and not REimgApp.hotkey_to_win(values[1]):
            values[1] = HOTKEY_DEFAULTS[1]
        if values[0] == values[1]:
            values[1] = HOTKEY_DEFAULTS[1]
        return tuple(values)

    @staticmethod
    def history_directory():
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return root / "REimg" / "history"

    @staticmethod
    def load_history_limit():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, "HistoryLimit")
                return max(1, min(20, int(value)))
        except (OSError, ValueError, TypeError):
            return 10

    @staticmethod
    def load_service_settings():
        provider = "gore"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_READ) as key:
                try:
                    saved_provider, _ = winreg.QueryValueEx(key, "ImageHost")
                    if saved_provider in IMAGE_HOST_LABELS:
                        provider = saved_provider
                except FileNotFoundError:
                    pass
        except OSError:
            pass
        return provider

    def service_settings_snapshot(self):
        return {"image_host": self.image_host}

    def history_paths(self):
        folder = self.history_directory()
        try:
            return sorted(folder.glob("*.png"), key=lambda path: path.stat().st_mtime, reverse=True)
        except OSError:
            return []

    def trim_history(self):
        for path in self.history_paths()[self.history_limit:]:
            try:
                path.unlink()
            except OSError:
                pass

    def remember_image(self, image):
        try:
            folder = self.history_directory()
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".png")
            image.save(path, "PNG")
            self.trim_history()
            self.root.after(0, self.refresh_history)
        except OSError:
            pass

    def refresh_history(self):
        if not hasattr(self, "history_row"):
            return
        for child in self.history_row.winfo_children():
            child.destroy()
        self.history_images = []
        paths = self.history_paths()[:self.history_limit]
        if not paths:
            tk.Label(self.history_row, text="Здесь появятся сохранённые снимки", bg=self.CARD,
                     fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w", padx=8, pady=25)
            return
        for path in paths:
            try:
                image = Image.open(path).convert("RGB")
                image = ImageOps.pad(image, (190, 106), method=Image.Resampling.LANCZOS,
                                     color="#101722", centering=(0.5, 0.5))
                photo = ImageTk.PhotoImage(image, master=self.root)
            except (OSError, tk.TclError):
                continue
            self.history_images.append(photo)
            tile = tk.Frame(self.history_row, bg="#252d3b", padx=5, pady=4,
                            width=204, height=134, cursor="hand2",
                            highlightthickness=1, highlightbackground="#394458")
            tile.pack(side="left", padx=4, pady=3)
            tile.pack_propagate(False)
            picture = tk.Label(tile, image=photo, bg="#101722", cursor="hand2")
            picture.pack()
            caption = tk.Label(tile, text=datetime.fromtimestamp(path.stat().st_mtime).strftime("%H:%M:%S"),
                               bg="#252d3b", fg="#d4dbea", font=("Segoe UI", 9), cursor="hand2")
            caption.pack(pady=(2, 0))
            for widget in (tile, picture, caption):
                widget.bind("<Button-1>", lambda _event, item=path: self.open_history_image(item))

    @staticmethod
    def open_history_image(path):
        try:
            os.startfile(str(path))
        except OSError:
            pass

    @staticmethod
    def hotkey_to_win(combo):
        if not combo or combo == "Не задано":
            return None
        parts = [part.strip() for part in combo.split("+")]
        if len(parts) < 2:
            return None
        flags = 0x4000  # MOD_NOREPEAT
        for modifier in parts[:-1]:
            if modifier not in HOTKEY_MODIFIERS:
                return None
            flags |= HOTKEY_MODIFIERS[modifier]
        key = parts[-1]
        vk = HOTKEY_KEYS.get(key)
        if vk is None and len(key) == 1 and key.isalnum():
            vk = ord(key.upper())
        return (flags, vk) if vk else None

    @staticmethod
    def store_settings(values, history_limit, image_host):
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "HotkeyPrimary", 0, winreg.REG_SZ, values[0])
            winreg.SetValueEx(key, "HotkeySecondary", 0, winreg.REG_SZ, values[1])
            winreg.SetValueEx(key, "HistoryLimit", 0, winreg.REG_DWORD, history_limit)
            winreg.SetValueEx(key, "ImageHost", 0, winreg.REG_SZ, image_host)
            try:
                winreg.DeleteValue(key, "ServiceTokens")
            except FileNotFoundError:
                pass

    def show_settings(self):
        self.hotkeys_paused = True
        self.root.after(20, self.refresh_hotkeys)
        window = tk.Toplevel(self.root)
        window.title("Настройки · RE:img")
        window.geometry("640x640")
        window.resizable(False, False)
        window.configure(bg=self.BG)
        window.after(100, lambda: enable_acrylic(window))
        window.transient(self.root)
        window.grab_set()

        body = tk.Frame(window, bg=self.BG, padx=26, pady=24)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="Настройки", bg=self.BG, fg=self.INK,
                 font=("Segoe UI", 22, "bold")).pack(anchor="w")
        tk.Label(body, text="Захват, история и сервисы публикации.",
                 bg=self.BG, fg=self.MUTED, font=("Segoe UI", 10)).pack(anchor="w", pady=(4, 18))

        style = ttk.Style(window)
        style.configure("Settings.TNotebook", background=self.BG, borderwidth=0)
        style.configure("Settings.TNotebook.Tab", background="#252b38", foreground=self.MUTED,
                        padding=(15, 8), borderwidth=0)
        style.map("Settings.TNotebook.Tab", background=[("selected", self.ACCENT)],
                  foreground=[("selected", "#11182a")])
        notebook = ttk.Notebook(body, style="Settings.TNotebook")
        notebook.pack(fill="both", expand=True)
        base_page = tk.Frame(notebook, bg=self.BG, padx=4, pady=10)
        service_page = tk.Frame(notebook, bg=self.BG, padx=4, pady=10)
        notebook.add(base_page, text="Основное")
        notebook.add(service_page, text="Сервисы")

        drafts = [StringVar(value=value) for value in self.hotkey_bindings]
        self.settings_hotkey_vars = drafts
        self.settings_hint = StringVar(value="Нужна клавиша Ctrl, Alt или Shift вместе с другой клавишей.")
        self.settings_entries = []

        for index, title in enumerate(("Основное сочетание", "Запасное сочетание")):
            row = self.rounded_card(base_page, height=104)
            tk.Label(row, text=title, bg=self.CARD, fg=self.INK,
                     font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=18, pady=(11, 5))
            control = tk.Frame(row, bg=self.CARD)
            control.pack(fill="x", padx=16, pady=(0, 12))
            entry = ttk.Entry(control, textvariable=drafts[index], style="Hotkey.TEntry", state="readonly")
            entry.pack(side="left", fill="x", expand=True)
            entry.bind("<Button-1>", lambda event, n=index: self.arm_hotkey_capture(event, n))
            entry.bind("<KeyPress>", self.capture_hotkey)
            self.settings_entries.append(entry)
            if index == 1:
                RoundedButton(control, "Очистить", lambda: drafts[1].set("Не задано"),
                              width=92, height=40, background="#252b38", foreground=self.INK,
                              hover="#343d50", radius=12,
                              font=("Segoe UI", 9, "bold")).pack(side="left", padx=(8, 0))

        history_card = self.rounded_card(base_page, height=82)
        history_control = tk.Frame(history_card, bg=self.CARD)
        history_control.pack(fill="both", expand=True, padx=18, pady=17)
        tk.Label(history_control, text="Сколько снимков хранить", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.settings_history_var = tk.IntVar(value=self.history_limit)
        ttk.Spinbox(history_control, from_=1, to=20, width=5,
                    textvariable=self.settings_history_var,
                    style="History.TSpinbox").pack(side="right")

        tk.Label(base_page, textvariable=self.settings_hint, bg=self.BG, fg=self.MUTED,
                 justify="left", wraplength=480, font=("Segoe UI", 9)).pack(anchor="w", pady=(6, 8))
        tk.Label(base_page, text="Win + Shift + S остаётся системным сочетанием Windows.",
                 bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w")

        self.build_service_settings_page(service_page)

        actions = tk.Frame(body, bg=self.BG)
        actions.pack(side="bottom", fill="x", pady=(16, 0))
        RoundedButton(actions, "Отмена", lambda: self.close_settings(window), width=120, height=44,
                      background="#252b38", foreground=self.INK, hover="#343d50",
                      radius=14).pack(side="right", padx=(8, 0))
        RoundedButton(actions, "Сохранить", lambda: self.save_settings(window),
                      width=140, height=44, background=self.ACCENT, foreground="#11182a", hover="#8796e8",
                      radius=14).pack(side="right")
        window.protocol("WM_DELETE_WINDOW", lambda: self.close_settings(window))

    def build_service_settings_page(self, parent):
        self.settings_service_hint = StringVar(value="")
        self.settings_image_host_var = StringVar(value=IMAGE_HOST_LABELS[self.image_host])

        host_card = self.rounded_card(parent, height=188)
        tk.Label(host_card, text="Хостинг изображений", bg=self.CARD, fg=self.INK,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=18, pady=(12, 4))
        tk.Label(host_card, text="Выберите сервис для снимков. Если загрузка через go-re.ru не удастся, приложение попробует Catbox.",
                 bg=self.CARD, fg=self.MUTED, font=("Segoe UI", 8), wraplength=500,
                 justify="left").pack(anchor="w", padx=18, pady=(0, 12))
        host_row = tk.Frame(host_card, bg=self.CARD)
        host_row.pack(fill="x", padx=16, pady=(0, 12))
        host_combo = ttk.Combobox(host_row, textvariable=self.settings_image_host_var,
                                  values=list(IMAGE_HOST_LABELS.values()), state="readonly")
        host_combo.pack(fill="x")

        tk.Label(parent, text="Резервные короткие ссылки", bg=self.BG, fg=self.INK,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=7, pady=(8, 2))
        tk.Label(parent, text="Сначала запрашиваем короткую ссылку у go-re.ru, затем пробуем clck.ru. Если обе попытки не пройдут, откроется ссылка на изображение.",
                 bg=self.BG, fg=self.MUTED, font=("Segoe UI", 8), wraplength=540,
                 justify="left").pack(anchor="w", padx=7, pady=(0, 4))
        tk.Label(parent, textvariable=self.settings_service_hint, bg=self.BG, fg="#ff9b9b",
                 font=("Segoe UI", 8), wraplength=540, justify="left").pack(anchor="w", padx=7, pady=(4, 0))

    def close_settings(self, window):
        self.hotkey_capture_target = None
        self.hotkeys_paused = False
        try:
            window.grab_release()
            window.destroy()
        except tk.TclError:
            pass
        self.root.after(20, self.refresh_hotkeys)

    def arm_hotkey_capture(self, event, index):
        entry = self.settings_entries[index]
        entry.configure(state="normal")
        entry.focus_set()
        self.hotkey_capture_target = (index, self.settings_hotkey_vars[index].get())
        self.settings_hotkey_vars[index].set("Нажмите сочетание…")
        self.settings_hint.set("Нажмите модификатор вместе с клавишей, например Ctrl + Alt + A.")
        return "break"

    def capture_hotkey(self, event):
        if not self.hotkey_capture_target:
            return
        index, previous = self.hotkey_capture_target
        key_name = event.keysym
        if key_name in ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R"):
            return "break"
        if key_name == "Escape":
            self.settings_hotkey_vars[index].set(previous)
            self.settings_entries[index].configure(state="readonly")
            self.hotkey_capture_target = None
            self.settings_hint.set("Запись сочетания отменена.")
            return "break"

        user32 = ctypes.windll.user32
        def held(vk, state_mask):
            try:
                user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
                user32.GetAsyncKeyState.restype = ctypes.c_short
                return bool(user32.GetAsyncKeyState(vk) & 0x8000)
            except Exception:
                return bool(event.state & state_mask)

        modifiers = []
        if held(0x11, 0x0004):
            modifiers.append("Ctrl")
        if held(0x12, 0x0008):
            modifiers.append("Alt")
        if held(0x10, 0x0001):
            modifiers.append("Shift")
        aliases = {"Return": "Enter", "Prior": "PageUp", "Next": "PageDown", "space": "Space", "Escape": "Esc", "Print": "PrintScreen", "Caps_Lock": "CapsLock", "Num_Lock": "NumLock", "Scroll_Lock": "ScrollLock", "minus": "Minus", "equal": "Equal", "comma": "Comma", "period": "Period", "slash": "Slash", "backslash": "Backslash", "semicolon": "Semicolon", "apostrophe": "Apostrophe", "bracketleft": "BracketLeft", "bracketright": "BracketRight"}
        key_name = aliases.get(key_name, key_name)
        virtual_key = int(getattr(event, "keycode", 0) or 0)
        vk_name = {value: name for name, value in HOTKEY_KEYS.items()}
        if virtual_key in vk_name:
            key_name = vk_name[virtual_key]
        elif 0x30 <= virtual_key <= 0x39 or 0x41 <= virtual_key <= 0x5A:
            key_name = chr(virtual_key)
        elif len(key_name) == 1 and key_name.isalnum():
            key_name = key_name.upper()
        if not modifiers:
            self.settings_hint.set("Добавьте Ctrl, Alt или Shift, чтобы не занять обычную клавишу.")
            return "break"
        if key_name not in HOTKEY_KEYS and not (len(key_name) == 1 and key_name.isalnum()):
            self.settings_hint.set("Эта клавиша не поддерживается. Попробуйте букву, цифру или F1–F24.")
            return "break"
        combo = " + ".join(modifiers + [key_name])
        self.settings_hotkey_vars[index].set(combo)
        self.settings_entries[index].configure(state="readonly")
        self.hotkey_capture_target = None
        self.settings_hint.set(f"Записано: {combo}. Поддерживаются буквы, цифры, F1–F24 и системные клавиши.")
        return "break"

    def save_settings(self, window):
        values = [value.get().strip() for value in self.settings_hotkey_vars]
        if values[0] in ("", "Нажмите сочетание…", "Не задано"):
            self.settings_hint.set("Укажите основное сочетание.")
            return
        if values[1] in ("Нажмите сочетание…",):
            self.settings_hint.set("Завершите запись или отмените её клавишей Esc.")
            return
        if values[1] == "":
            values[1] = "Не задано"
        try:
            history_limit = max(1, min(20, int(self.settings_history_var.get())))
        except (ValueError, tk.TclError):
            self.settings_hint.set("Укажите число снимков от 1 до 20.")
            return
        if values[0] == values[1]:
            self.settings_hint.set("Основное и запасное сочетания должны различаться.")
            return
        if not self.hotkey_to_win(values[0]) or (values[1] != "Не задано" and not self.hotkey_to_win(values[1])):
            self.settings_hint.set("Не удалось распознать сочетание. Запишите его заново.")
            return
        image_host = IMAGE_HOST_BY_LABEL.get(self.settings_image_host_var.get(), "gore")
        try:
            self.store_settings(values, history_limit, image_host)
        except OSError as exc:
            self.settings_hint.set(f"Не удалось сохранить настройки: {exc}")
            return

        self.hotkey_bindings = tuple(values)
        self.history_limit = history_limit
        self.image_host = image_host
        self.trim_history()
        self.refresh_history()
        self.primary_hotkey_var.set(values[0])
        self.hotkey_badge.configure(text=values[0])
        self.refresh_tray_menu()
        self.hotkeys_paused = False
        window.grab_release()
        window.destroy()
        self.status.set("Настройки сохранены")
        self.root.after(150, self.refresh_hotkeys)

    def refresh_hotkeys(self):
        if not self.hotkey_thread_id:
            self.root.after(100, self.refresh_hotkeys)
            return
        ctypes.windll.user32.PostThreadMessageW(self.hotkey_thread_id, 0x8001, 0, 0)

    def choose_folder(self):
        selected = filedialog.askdirectory(initialdir=self.folder.get(), title="Папка для скриншотов")
        if selected:
            self.folder.set(selected)

    def start_hotkey_listener(self):
        threading.Thread(target=self.hotkey_loop, name="REimgHotkey", daemon=True).start()

    def hotkey_loop(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self.hotkey_thread_id = kernel32.GetCurrentThreadId()
        register = user32.RegisterHotKey
        register.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
        register.restype = wintypes.BOOL
        unregister = user32.UnregisterHotKey
        unregister.argtypes = (wintypes.HWND, ctypes.c_int)
        get_message = user32.GetMessageW
        get_message.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
        get_message.restype = ctypes.c_int

        def register_current_hotkeys():
            for hotkey_id in self.hotkeys_registered:
                unregister(None, hotkey_id)
            self.hotkeys_registered = []
            conflicts = []
            bindings = () if self.hotkeys_paused else self.hotkey_bindings
            for hotkey_id, combo in enumerate(bindings, start=1):
                parsed = self.hotkey_to_win(combo)
                if not parsed:
                    continue
                modifiers, key = parsed
                if register(None, hotkey_id, modifiers, key):
                    self.hotkeys_registered.append(hotkey_id)
                else:
                    conflicts.append(combo)
            active = list(self.hotkeys_registered)
            self.root.after(0, lambda a=active, c=conflicts: self.on_hotkeys_registered(a, c))

        message = wintypes.MSG()
        try:
            register_current_hotkeys()
            result = get_message(ctypes.byref(message), None, 0, 0)
            while result > 0:
                if message.message == 0x8001:
                    register_current_hotkeys()
                elif message.message == 0x0312 and message.wParam in self.hotkeys_registered and not self.hotkeys_paused:
                    self.root.after(0, self.start_custom_capture)
                result = get_message(ctypes.byref(message), None, 0, 0)
        finally:
            for hotkey_id in self.hotkeys_registered:
                unregister(None, hotkey_id)

    def on_hotkeys_registered(self, active, conflicts):
        self.hotkey_conflicts = conflicts
        if conflicts:
            names = ", ".join(conflicts)
            self.notify(f"Не удалось назначить {names}: сочетание занято другой программой.",
                        "Горячая клавиша недоступна")
        elif active:
            self.status.set("Сочетания клавиш готовы")
        else:
            self.status.set("Запусти рамку из окна или меню в трее")

    def start_capture_mode(self, mode):
        if mode == "native":
            self.start_native_capture()
            return
        self.start_custom_capture(mode)

    def start_native_capture(self):
        self.hide_window()
        self.root.after(250, self.send_windows_shortcut)

    @staticmethod
    def send_windows_shortcut():
        keybd_event = ctypes.windll.user32.keybd_event
        keyup = 0x0002
        win, shift, s_key = 0x5B, 0x10, 0x53
        keybd_event(win, 0, 0, 0)
        keybd_event(shift, 0, 0, 0)
        keybd_event(s_key, 0, 0, 0)
        keybd_event(s_key, 0, keyup, 0)
        keybd_event(shift, 0, keyup, 0)
        keybd_event(win, 0, keyup, 0)

    def start_custom_capture(self, mode="area"):
        if self.overlay is not None:
            return
        self.hide_window()
        self.requested_mode = mode
        self.root.after(180, self.create_overlay)

    def virtual_screen(self):
        user32 = ctypes.windll.user32
        metrics = user32.GetSystemMetrics
        return (metrics(76), metrics(77), metrics(78), metrics(79))

    @staticmethod
    def monitor_bounds(hwnd=None, use_cursor=False):
        user32 = ctypes.windll.user32
        user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        user32.MonitorFromPoint.argtypes = (POINT, wintypes.DWORD)
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(MONITORINFO))
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        if use_cursor:
            point = POINT()
            user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
            user32.GetCursorPos.restype = wintypes.BOOL
            user32.GetCursorPos(ctypes.byref(point))
            monitor = user32.MonitorFromPoint(point, 2)
        else:
            monitor = user32.MonitorFromWindow(hwnd, 2) if hwnd else user32.MonitorFromWindow(None, 1)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            rect = info.rcMonitor
            work = info.rcWork
            return (rect.left, rect.top, rect.right, rect.bottom, work.left, work.top, work.right, work.bottom)
        width = user32.GetSystemMetrics(0)
        height = user32.GetSystemMetrics(1)
        return (0, 0, width, height, 0, 0, width, height)

    def active_window_rect(self, hwnd, origin, size):
        if not hwnd:
            return None
        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        user32.GetWindowRect.restype = wintypes.BOOL
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        x0 = max(0, rect.left - origin[0])
        y0 = max(0, rect.top - origin[1])
        x1 = min(size[0], rect.right - origin[0])
        y1 = min(size[1], rect.bottom - origin[1])
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        return x0, y0, x1, y1

    def create_overlay(self):
        try:
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = wintypes.HWND
            self.target_hwnd = user32.GetForegroundWindow()
            self.active_monitor_bounds = self.monitor_bounds(hwnd=self.target_hwnd)
            self.virtual_origin = self.virtual_screen()[:2]
            self.screen_image = ImageGrab.grab(all_screens=True).convert("RGB")
            self.screen_size = self.screen_image.size
            dim = ImageEnhance.Brightness(self.screen_image).enhance(0.38)
            self.dim_photo = ImageTk.PhotoImage(dim)
            x, y, _, _ = self.virtual_screen()
            width, height = self.screen_size

            overlay = tk.Toplevel(self.root)
            self.overlay = overlay
            overlay.overrideredirect(True)
            overlay.attributes("-topmost", True)
            overlay.geometry(f"{width}x{height}{x:+d}{y:+d}")
            overlay.configure(bg="#000000")
            overlay.bind("<Escape>", lambda event: self.cancel_overlay())
            canvas = tk.Canvas(overlay, width=width, height=height, highlightthickness=0, bd=0, cursor="crosshair")
            self.canvas = canvas
            canvas.pack(fill="both", expand=True)
            canvas.create_image(0, 0, image=self.dim_photo, anchor="nw")
            canvas.bind("<ButtonPress-1>", self.selection_start)
            canvas.bind("<B1-Motion>", self.selection_move)
            canvas.bind("<ButtonRelease-1>", self.selection_end)
            self.drag_start = None
            self.selection_rect = None
            self.selected_photo = None
            self.selection_image_item = None
            self.selection_border_item = None
            self.custom_mode = "area"
            self.mode_buttons = {}
            self.build_overlay_toolbar()
            self.set_custom_mode(self.requested_mode)
            overlay.focus_force()
        except Exception as exc:
            self.cancel_overlay()
            self.notify(str(exc), "Не удалось открыть свою рамку")

    def rounded_points(self, rect, radius=14, steps=8):
        x1, y1, x2, y2 = rect
        r = max(2, min(radius, (x2 - x1) // 2, (y2 - y1) // 2))
        points = []
        for cx, cy, start in ((x1 + r, y1 + r, 180), (x2 - r, y1 + r, 270), (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90)):
            for step in range(steps + 1):
                angle = math.radians(start + 90 * step / steps)
                points.extend((cx + r * math.cos(angle), cy + r * math.sin(angle)))
        points.extend(points[:2])
        return points

    def draw_selection_border(self, rect):
        if self.selection_border_item:
            self.canvas.delete(self.selection_border_item)
        points = self.rounded_points(rect, 14)
        self.selection_border_item = self.canvas.create_line(*points, fill="#ffffff", width=5, dash=(12, 8), capstyle=tk.ROUND, joinstyle=tk.ROUND, tags="selection-border")

    def set_selection(self, rect):
        x1, y1, x2, y2 = (int(v) for v in rect)
        x1 = max(0, min(self.screen_size[0], x1))
        y1 = max(0, min(self.screen_size[1], y1))
        x2 = max(0, min(self.screen_size[0], x2))
        y2 = max(0, min(self.screen_size[1], y2))
        if x2 - x1 < 4 or y2 - y1 < 4:
            return
        self.selection_rect = (x1, y1, x2, y2)
        crop = self.screen_image.crop(self.selection_rect).convert("RGBA")
        mask = Image.new("L", crop.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, crop.width - 1, crop.height - 1), radius=min(14, crop.width // 2, crop.height // 2), fill=255)
        crop.putalpha(mask)
        self.selected_photo = ImageTk.PhotoImage(crop, master=self.overlay)
        if self.selection_image_item:
            self.canvas.delete(self.selection_image_item)
        self.selection_image_item = self.canvas.create_image(x1, y1, image=self.selected_photo, anchor="nw", tags="selection-image")
        self.draw_selection_border(self.selection_rect)
        self.canvas.tag_raise(self.selection_border_item)
        if hasattr(self, "toolbar_window"):
            self.canvas.tag_raise(self.toolbar_window)
        self.update_action_buttons(True)

    def clear_selection(self):
        self.selection_rect = None
        if self.selection_image_item:
            self.canvas.delete(self.selection_image_item)
            self.selection_image_item = None
        if self.selection_border_item:
            self.canvas.delete(self.selection_border_item)
            self.selection_border_item = None
        self.update_action_buttons(False)

    def selection_start(self, event):
        if self.custom_mode != "area":
            return
        self.drag_start = (event.x, event.y)
        self.clear_selection()
        self.preview_border = self.canvas.create_line(event.x, event.y, event.x, event.y, fill="#ffffff", width=5, dash=(12, 8), capstyle=tk.ROUND, tags="preview-border")

    def selection_move(self, event):
        if not self.drag_start:
            return
        x0, y0 = self.drag_start
        rect = (min(x0, event.x), min(y0, event.y), max(x0, event.x), max(y0, event.y))
        self.canvas.coords(self.preview_border, *self.rounded_points(rect, 14))

    def selection_end(self, event):
        if not self.drag_start:
            return
        x0, y0 = self.drag_start
        self.drag_start = None
        self.canvas.delete("preview-border")
        self.set_selection((min(x0, event.x), min(y0, event.y), max(x0, event.x), max(y0, event.y)))

    def build_overlay_toolbar(self):
        width, height = self.screen_size
        left, top, right, bottom, work_left, work_top, work_right, work_bottom = self.active_monitor_bounds
        monitor_x = left - self.virtual_origin[0]
        monitor_y = top - self.virtual_origin[1]
        monitor_width = min(right - left, width - monitor_x)
        bar_width, bar_height = min(780, monitor_width - 40), 76
        bar_width = max(620, bar_width)
        bx = monitor_x + max(16, (monitor_width - bar_width) // 2)
        by = work_bottom - self.virtual_origin[1] - bar_height - 14
        by = max(monitor_y + 10, by)
        self.canvas.create_polygon(*self.rounded_points((bx, by, bx + bar_width, by + bar_height), 18), fill="#171b24", outline="#303746", smooth=True, splinesteps=12)
        bar = tk.Frame(self.canvas, bg="#171b24", width=bar_width - 20, height=bar_height - 12)
        bar.pack_propagate(False)
        self.toolbar_window = self.canvas.create_window(bx + bar_width // 2, by + bar_height // 2, window=bar, width=bar_width - 20, height=bar_height - 12)

        modes = tk.Frame(bar, bg="#171b24")
        modes.pack(side="left", padx=(3, 7), pady=6)
        for label, mode in (("Экран", "screen"), ("Приложение", "app"), ("Область", "area")):
            button = RoundedButton(modes, label, lambda m=mode: self.set_custom_mode(m),
                                   width=84, height=38, background="#252b38", foreground=self.INK,
                                   hover="#343d50", radius=12, font=("Segoe UI", 9, "bold"))
            button.pack(side="left", padx=2)
            self.mode_buttons[mode] = button
        actions = tk.Frame(bar, bg="#171b24")
        actions.pack(side="right", padx=(7, 2), pady=6)
        self.action_buttons = []
        self.action_button_styles = []
        for label, callback, color, foreground in (
            ("В файл", self.action_save, "#293140", "#f4f6fb"),
            ("В буфер обмена", self.action_copy, "#293140", "#f4f6fb"),
            ("В буфер + ссылка", self.action_link, self.ACCENT, "#121725"),
        ):
            button_width = {"В файл": 102, "В буфер обмена": 148, "В буфер + ссылка": 158}[label]
            button = RoundedButton(actions, label, callback, width=button_width, height=40,
                                   background=color, foreground=foreground, hover="#3a4559",
                                   radius=12, font=("Segoe UI", 9, "bold"))
            button.pack(side="left", padx=3)
            self.action_buttons.append(button)
            self.action_button_styles.append((color, foreground))
        tk.Frame(bar, bg="#353d4c", width=1, height=30).pack(side="left", padx=7, pady=0)
        self.hint_label = tk.Label(bar, text="", bg="#171b24", fg="#a8b1c2", font=("Segoe UI", 9))
        self.hint_label.pack(side="left", fill="both", expand=True)
        self.update_action_buttons(False)

    def update_mode_buttons(self):
        for mode, button in self.mode_buttons.items():
            selected = mode == self.custom_mode
            button.set_colors("#9aa8ff" if selected else "#252b38",
                              "#121725" if selected else "#f4f6fb",
                              "#8292ed" if selected else "#343d50")

    def update_action_buttons(self, enabled):
        if not hasattr(self, "action_buttons"):
            return
        for button, (color, foreground) in zip(self.action_buttons, self.action_button_styles):
            if enabled:
                button.set_colors(color, foreground, "#46536b" if color != self.ACCENT else "#8292ed")
                button.set_enabled(True)
            elif color == self.ACCENT:
                button.set_colors("#343a57", "#9da8d6")
                button.set_enabled(False)
            else:
                button.set_colors("#303641", "#8891a2")
                button.set_enabled(False)
        if hasattr(self, "hint_label"):
            self.hint_label.configure(text="" if enabled or self.custom_mode != "area" else "Выделите область мышью")

    def set_custom_mode(self, mode):
        self.custom_mode = mode
        self.update_mode_buttons()
        if mode == "area":
            self.clear_selection()
        elif mode == "screen":
            left, top, right, bottom = self.active_monitor_bounds[:4]
            x0 = left - self.virtual_origin[0]
            y0 = top - self.virtual_origin[1]
            self.set_selection((x0, y0, x0 + (right - left), y0 + (bottom - top)))
        else:
            rect = self.active_window_rect(self.target_hwnd, self.virtual_origin, self.screen_size)
            if rect:
                self.set_selection(rect)
            else:
                self.clear_selection()
                self.notify("Не удалось определить активное окно")

    def action_save(self):
        self.finish_overlay()
        if self.pending_image is not None:
            self.save_image(self.pending_image)

    def action_copy(self):
        self.finish_overlay()
        if self.pending_image is not None:
            self.copy_image(self.pending_image)

    def action_link(self):
        self.finish_overlay()
        if self.pending_image is not None:
            self.link_image(self.pending_image)

    def finish_overlay(self):
        if self.selection_rect:
            self.pending_image = self.screen_image.crop(self.selection_rect).convert("RGB")
        self.cancel_overlay()

    def cancel_overlay(self):
        if self.overlay:
            try:
                self.overlay.destroy()
            except Exception:
                pass
        self.overlay = None
        self.canvas = None

    def poll_clipboard(self):
        user32 = ctypes.windll.user32
        sequence = user32.GetClipboardSequenceNumber()
        if sequence != self.clipboard_sequence:
            self.clipboard_sequence = sequence
            if any(user32.IsClipboardFormatAvailable(fmt) for fmt in (2, 8, 17)):
                try:
                    image = ImageGrab.grabclipboard()
                    if isinstance(image, Image.Image):
                        image = image.convert("RGB")
                        digest = hashlib.sha1(image.tobytes()).digest()
                        if digest != self.last_image_digest:
                            self.last_image_digest = digest
                            self.show_native_action_bar(image)
                except Exception:
                    pass
        self.root.after(300, self.poll_clipboard)

    def show_native_action_bar(self, image):
        self.pending_image = image
        self.active_monitor_bounds = self.monitor_bounds(use_cursor=True)
        if self.action_bar:
            self.action_bar.destroy()
        bar = tk.Toplevel(self.root)
        self.action_bar = bar
        bar.overrideredirect(True)
        bar.attributes("-topmost", True)
        bar.configure(bg=self.BG, padx=10, pady=10)
        width, height = 610, 68
        left, top, right, bottom, work_left, work_top, work_right, work_bottom = self.active_monitor_bounds
        x = left + max(12, (right - left - width) // 2)
        y = work_bottom - height - 12
        bar.geometry(f"{width}x{height}{x:+d}{y:+d}")
        for text, command, bg, fg in (
            ("В файл", self.native_save, "#293140", "#f4f6fb"),
            ("В буфер обмена", self.native_copy, "#293140", "#f4f6fb"),
            ("В буфер + ссылка", self.native_link, self.ACCENT, "#121725"),
        ):
            RoundedButton(bar, text, command, height=44, background=bg, foreground=fg,
                          hover="#3a4559" if bg != self.ACCENT else "#8292ed",
                          radius=13, font=("Segoe UI", 9, "bold")).pack(side="left", fill="both", expand=True, padx=4)
        bar.after(80, lambda: enable_acrylic(bar))
        bar.bind("<Escape>", lambda event: self.hide_native_bar())
        bar.lift()

    def hide_native_bar(self):
        if self.action_bar:
            self.action_bar.destroy()
            self.action_bar = None

    def native_save(self):
        self.hide_native_bar()
        self.save_image(self.pending_image)

    def native_copy(self):
        self.hide_native_bar()
        self.copy_image(self.pending_image)

    def native_link(self):
        self.hide_native_bar()
        self.link_image(self.pending_image)

    def save_image(self, image):
        try:
            folder = Path(self.folder.get()).expanduser()
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / ("Скриншот_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".png")
            image.save(path, "PNG")
            self.remember_image(image)
            self.notify(f"Сохранено: {path}")
        except Exception as exc:
            self.notify(str(exc), "Не удалось сохранить")

    def copy_image(self, image):
        try:
            set_image_clipboard(image)
            self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
            self.last_image_digest = hashlib.sha1(image.tobytes()).digest()
            self.remember_image(image)
            self.notify("Снимок скопирован в буфер обмена")
        except Exception as exc:
            self.notify(str(exc), "Не удалось скопировать")

    def link_image(self, image):
        try:
            set_image_clipboard(image)
            self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
            self.last_image_digest = hashlib.sha1(image.tobytes()).digest()
            self.remember_image(image)
            temp_path = Path(os.environ.get("TEMP", ".")) / ("reimg_" + uuid.uuid4().hex + ".png")
            image.save(temp_path, "PNG")
            self.show_progress()
            threading.Thread(target=self.upload_worker,
                             args=(temp_path, self.service_settings_snapshot()), daemon=True).start()
        except Exception as exc:
            self.notify(str(exc), "Не удалось получить ссылку")

    @staticmethod
    def create_share_link(image_url):
        failures = []
        try:
            return shorten_gore(image_url), "go-re.ru", failures
        except Exception as exc:
            failures.append(f"go-re.ru: {exc}")

        try:
            return shorten_clck(image_url), "clck.ru", failures
        except Exception as exc:
            failures.append(f"clck.ru: {exc}")
        return image_url, "прямая ссылка", failures

    def upload_worker(self, path, service_settings):
        try:
            image_host = service_settings.get("image_host", "gore")
            upload_note = ""
            try:
                image_url = upload_to_host(path, image_host)
            except Exception as primary_error:
                if image_host != "gore":
                    raise RuntimeError(f"Не удалось загрузить на {IMAGE_HOST_LABELS.get(image_host, image_host)}: {primary_error}") from primary_error
                image_url = upload_catbox(path)
                image_host = "catbox"
                upload_note = f"go-re.ru недоступен для файла; использован Catbox ({primary_error})."

            short_link, link_service, failures = self.create_share_link(image_url)
            note_parts = [upload_note] if upload_note else []
            if link_service == "прямая ссылка":
                note_parts.append("Сократить ссылку не удалось; открыта прямая ссылка на файл.")
            elif link_service != "go-re.ru":
                note_parts.append(f"Короткая ссылка создана через резервный сервис {link_service}.")
            note = " ".join(note_parts)
            self.root.after(0, lambda url=short_link, service=link_service, host=image_host, detail=note:
                            self.open_uploaded_link(url, service, host, detail))
        except Exception as exc:
            self.root.after(0, lambda error=exc: self.finish_upload(str(error), "Не удалось получить ссылку"))
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def open_uploaded_link(self, link, link_service="go-re.ru", image_host="gore", detail=""):
        self.hide_progress()
        try:
            open_default_browser(link)
            host_name = IMAGE_HOST_LABELS.get(image_host, image_host)
            message = f"Открыта ссылка через {link_service}; изображение: {host_name}. {detail} {link}".strip()
            self.notify(message)
        except Exception as exc:
            self.notify(str(exc), "Не удалось открыть браузер")

    def show_progress(self):
        self.hide_progress()
        bounds = self.active_monitor_bounds or self.monitor_bounds(use_cursor=True)
        left, top, right, bottom, work_left, work_top, work_right, work_bottom = bounds
        width, height = 340, 68
        x = left + max(12, (right - left - width) // 2)
        y = max(top + 8, work_bottom - height - 8)
        window = tk.Toplevel(self.root)
        self.progress_window = window
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.configure(bg="#10131b", padx=14, pady=10, highlightthickness=1, highlightbackground="#323747")
        window.after(80, lambda: enable_acrylic(window))
        window.geometry(f"{width}x{height}{x:+d}{y:+d}")
        tk.Label(window, text="Загружаю снимок и создаю ссылку", anchor="w", bg="#10131b", fg="#f4f6fb", font=("Segoe UI", 9, "bold")).pack(fill="x", pady=(0, 7))
        style = ttk.Style(window)
        style.configure("REimg.Horizontal.TProgressbar", troughcolor="#292d39", background=self.ACCENT, bordercolor="#292d39", lightcolor=self.ACCENT, darkcolor=self.ACCENT)
        self.progress_bar = ttk.Progressbar(window, mode="indeterminate", length=300, style="REimg.Horizontal.TProgressbar")
        self.progress_bar.pack(fill="x")
        self.progress_bar.start(12)
        window.lift()

    def hide_progress(self):
        if self.progress_bar:
            try:
                self.progress_bar.stop()
            except Exception:
                pass
            self.progress_bar = None
        if self.progress_window:
            try:
                self.progress_window.destroy()
            except Exception:
                pass
            self.progress_window = None

    def finish_upload(self, message, title="RE:img"):
        self.hide_progress()
        self.notify(message, title)

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.refresh_history()

    def hide_window(self):
        self.root.withdraw()

    def notify(self, text, title="RE:img"):
        self.status.set(text)
        if self.tray_icon:
            try:
                self.tray_icon.notify(text[:240], title)
            except Exception:
                pass

    @staticmethod
    def make_tray_image():
        return Image.open(asset_path("reimg-app.png")).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)

    def make_tray_menu(self):
        shortcuts = " / ".join(value for value in self.hotkey_bindings if value != "Не задано")
        shortcut_label = f"Своя рамка  {shortcuts}" if shortcuts else "Своя рамка"
        return pystray.Menu(
            pystray.MenuItem(shortcut_label, lambda icon, item: self.root.after(0, self.start_custom_capture)),
            pystray.MenuItem("Выделение Windows  Win + Shift + S", lambda icon, item: self.root.after(0, self.start_native_capture)),
            pystray.MenuItem("Снять весь экран", lambda icon, item: self.root.after(0, lambda: self.start_custom_capture("screen"))),
            pystray.MenuItem("Снять активное приложение", lambda icon, item: self.root.after(0, lambda: self.start_custom_capture("app"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Настройки RE:img", lambda icon, item: self.root.after(0, self.show_settings)),
            pystray.MenuItem("Открыть RE:img", lambda icon, item: self.root.after(0, self.show_window)),
            pystray.MenuItem("Выход", lambda icon, item: self.root.after(0, self.quit_app)),
        )

    def refresh_tray_menu(self):
        if self.tray_icon:
            try:
                self.tray_icon.menu = self.make_tray_menu()
                self.tray_icon.update_menu()
            except Exception:
                pass

    def start_tray(self):
        menu = self.make_tray_menu()
        self.tray_icon = pystray.Icon("REimg", self.make_tray_image(), "RE:img · скриншоты", menu)
        self.tray_icon.run_detached()

    def quit_app(self):
        if self.hotkey_thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.hotkey_thread_id, 0x0012, 0, 0)
        if self.tray_icon:
            self.tray_icon.stop()
        self.root.destroy()


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    root = tk.Tk()
    app = REimgApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
