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
import uuid
import webbrowser
import winreg
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import BooleanVar, StringVar, filedialog, ttk

from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageTk
import pystray


API_URL = "https://go-re.ru/api.php?mode=media"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
SETTINGS_KEY = r"Software\REimg"
APP_VERSION = "1.0.1"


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


def make_multipart(file_path: Path, boundary: str) -> bytes:
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="files[]"; filename="screenshot.png"\r\n')
    body.extend(b"Content-Type: image/png\r\n\r\n")
    body.extend(file_path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return bytes(body)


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
    boundary = "----REimg" + uuid.uuid4().hex
    request = urllib.request.Request(
        API_URL,
        data=make_multipart(file_path, boundary),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
            "User-Agent": f"REimg/{APP_VERSION}",
            "Connection": "close",
        },
        method="POST",
    )
    raw = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Сервис вернул HTTP {error.code}: {detail[:500]}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt:
                reason = getattr(error, "reason", error)
                raise RuntimeError(f"Не удалось связаться с go-re.ru по HTTPS: {reason}") from error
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
    BG = "#090b10"
    ACCENT = "#5b61e8"

    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("RE:img")
        root.geometry("480x350")
        root.resizable(False, False)
        root.configure(bg="#f4f6fb")
        root.option_add("*Font", ("Segoe UI", 10))
        try:
            root.iconbitmap(str(asset_path("reimg.ico")))
        except Exception:
            pass
        self.folder = StringVar(value=str(Path.home() / "Pictures" / "Скриншоты"))
        self.status = StringVar(value="Работаю в системном трее")
        self.autostart = BooleanVar(value=self.autostart_enabled())
        self.tray_icon = None
        self.hotkey_thread_id = None
        self.hotkeys_registered = []
        self.overlay = None
        self.action_bar = None
        self.progress_window = None
        self.progress_bar = None
        self.pending_image = None
        self.active_monitor_bounds = None
        self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
        self.last_image_digest = None

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("App.TFrame", background="#f4f6fb")
        style.configure("TEntry", padding=(9, 7), fieldbackground="#ffffff", foreground="#18243b", bordercolor="#e2e7f0")
        main = ttk.Frame(root, padding=(24, 20, 24, 18), style="App.TFrame")
        main.pack(fill="both", expand=True)
        ttk.Label(main, text="RE:img", font=("Segoe UI", 9, "bold"), foreground=self.ACCENT, background="#f4f6fb").pack(anchor="w")
        ttk.Label(main, text="Быстрый снимок экрана", font=("Segoe UI", 19, "bold"), foreground="#18243b", background="#f4f6fb").pack(anchor="w", pady=(5, 2))
        ttk.Label(main, text="Своя рамка: Ctrl + Alt + S  ·  запасное: Ctrl + Shift + X  ·  Windows: Win + Shift + S", foreground="#748098", background="#f4f6fb", font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 10))

        folder_row = ttk.Frame(main, style="App.TFrame")
        folder_row.pack(fill="x", pady=(0, 9))
        ttk.Entry(folder_row, textvariable=self.folder).pack(side="left", fill="x", expand=True)
        ttk.Button(folder_row, text="Папка…", command=self.choose_folder).pack(side="right", padx=(8, 0))

        tk.Button(main, text="Своя рамка  ·  Ctrl + Alt + S", command=self.start_custom_capture, bg=self.ACCENT, fg="white", activebackground="#494fd0", activeforeground="white", font=("Segoe UI", 10, "bold"), relief="flat", bd=0, pady=9).pack(fill="x", pady=(1, 7))
        mode_row = tk.Frame(main, bg="#f4f6fb")
        mode_row.pack(fill="x")
        for label, mode in (("Экран", "screen"), ("Приложение", "app"), ("Область Windows", "native")):
            tk.Button(mode_row, text=label, command=lambda m=mode: self.start_capture_mode(m), bg="#e9ebff", fg="#343a9d", activebackground="#dfe2ff", font=("Segoe UI", 9, "bold"), relief="flat", bd=0, pady=7).pack(side="left", fill="x", expand=True, padx=3)
        tk.Checkbutton(main, text="Запускать вместе с Windows", variable=self.autostart, command=self.update_autostart, bg="#f4f6fb", fg="#18243b", activebackground="#f4f6fb", selectcolor="white", font=("Segoe UI", 9)).pack(anchor="w", pady=(7, 2))
        ttk.Label(main, textvariable=self.status, foreground="#748098", background="#f4f6fb", font=("Segoe UI", 8)).pack(anchor="w")

        root.protocol("WM_DELETE_WINDOW", self.hide_window)
        self.ensure_autostart_default()
        self.start_tray()
        self.start_hotkey_listener()
        root.after(350, self.poll_clipboard)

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
        bindings = (
            (1, 0x0001 | 0x0002 | 0x4000, ord("S")),
            (2, 0x0001 | 0x0004 | 0x4000, ord("X")),
        )
        for hotkey_id, modifiers, key in bindings:
            if register(None, hotkey_id, modifiers, key):
                self.hotkeys_registered.append(hotkey_id)
        if len(self.hotkeys_registered) < len(bindings):
            missed = "Ctrl + Alt + S" if 1 not in self.hotkeys_registered else "Ctrl + Shift + X"
            self.root.after(0, lambda combo=missed: self.notify(f"{combo} занято другой программой; используйте второе сочетание", "Не удалось назначить горячую клавишу"))
        if not self.hotkeys_registered:
            self.root.after(0, lambda: self.notify("Откройте меню RE:img в трее и выберите «Своя рамка»", "Горячие клавиши недоступны"))
        message = wintypes.MSG()
        try:
            while get_message(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == 0x0312 and message.wParam in self.hotkeys_registered:
                    self.root.after(0, self.start_custom_capture)
        finally:
            for hotkey_id in self.hotkeys_registered:
                unregister(None, hotkey_id)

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
        self.canvas.create_polygon(*self.rounded_points((bx, by, bx + bar_width, by + bar_height), 18), fill=self.BG, outline=self.BG, smooth=True, splinesteps=12)
        bar = tk.Frame(self.canvas, bg=self.BG, width=bar_width - 20, height=bar_height - 12)
        bar.pack_propagate(False)
        self.toolbar_window = self.canvas.create_window(bx + bar_width // 2, by + bar_height // 2, window=bar, width=bar_width - 20, height=bar_height - 12)

        modes = tk.Frame(bar, bg=self.BG)
        modes.pack(side="left", padx=(3, 7), pady=6)
        for label, mode in (("Экран", "screen"), ("Приложение", "app"), ("Область", "area")):
            button = tk.Button(modes, text=label, command=lambda m=mode: self.set_custom_mode(m), font=("Segoe UI", 9), relief="flat", bd=0, padx=10, pady=7, cursor="hand2")
            button.pack(side="left", padx=2)
            self.mode_buttons[mode] = button
        actions = tk.Frame(bar, bg=self.BG)
        actions.pack(side="right", padx=(7, 2), pady=6)
        self.action_buttons = []
        self.action_button_styles = []
        for label, callback, color, foreground in (
            ("В файл", self.action_save, "#dedfe4", "#1c1d22"),
            ("В буфер обмена", self.action_copy, "#dedfe4", "#1c1d22"),
            ("В буфер + ссылка", self.action_link, self.ACCENT, "#ffffff"),
        ):
            button = tk.Button(actions, text=label, command=callback, font=("Segoe UI", 9), relief="flat", bd=0, padx=12, pady=7, bg=color, fg=foreground, activebackground="#c7c9d0", activeforeground=foreground, cursor="hand2", disabledforeground="#a7aab5")
            button.pack(side="left", padx=3)
            self.action_buttons.append(button)
            self.action_button_styles.append((color, foreground))
        tk.Frame(bar, bg="#353841", width=1, height=30).pack(side="left", padx=7, pady=0)
        self.hint_label = tk.Label(bar, text="", bg=self.BG, fg="#a8adbd", font=("Segoe UI", 9))
        self.hint_label.pack(side="left", fill="both", expand=True)
        self.update_action_buttons(False)

    def update_mode_buttons(self):
        for mode, button in self.mode_buttons.items():
            selected = mode == self.custom_mode
            button.configure(bg="#e3e4eb" if selected else "#252830", fg="#18191e" if selected else "#f4f4f6", activebackground="#d0d2da" if selected else "#343741")

    def update_action_buttons(self, enabled):
        if not hasattr(self, "action_buttons"):
            return
        for button, (color, foreground) in zip(self.action_buttons, self.action_button_styles):
            if enabled:
                button.configure(state="normal", bg=color, fg=foreground, activeforeground=foreground)
            elif color == self.ACCENT:
                button.configure(state="disabled", bg="#34395e", fg="#c2c4d6", activeforeground="#c2c4d6")
            else:
                button.configure(state="disabled", bg="#454851", fg="#b2b4bd", activeforeground="#b2b4bd")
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
            ("В файл", self.native_save, "#dedfe4", "#1c1d22"),
            ("В буфер обмена", self.native_copy, "#dedfe4", "#1c1d22"),
            ("В буфер + ссылка", self.native_link, self.ACCENT, "#ffffff"),
        ):
            tk.Button(bar, text=text, command=command, font=("Segoe UI", 9, "bold"), relief="flat", bd=0, padx=13, pady=8, bg=bg, fg=fg, activebackground="#c7c9d0", cursor="hand2").pack(side="left", fill="both", expand=True, padx=4)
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
            self.notify(f"Сохранено: {path}")
        except Exception as exc:
            self.notify(str(exc), "Не удалось сохранить")

    def copy_image(self, image):
        try:
            set_image_clipboard(image)
            self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
            self.last_image_digest = hashlib.sha1(image.tobytes()).digest()
            self.notify("Снимок скопирован в буфер обмена")
        except Exception as exc:
            self.notify(str(exc), "Не удалось скопировать")

    def link_image(self, image):
        try:
            set_image_clipboard(image)
            self.clipboard_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
            self.last_image_digest = hashlib.sha1(image.tobytes()).digest()
            temp_path = Path(os.environ.get("TEMP", ".")) / ("reimg_" + uuid.uuid4().hex + ".png")
            image.save(temp_path, "PNG")
            self.show_progress()
            threading.Thread(target=self.upload_worker, args=(temp_path,), daemon=True).start()
        except Exception as exc:
            self.notify(str(exc), "Не удалось получить ссылку")

    def upload_worker(self, path):
        try:
            link = upload_image(path)
            self.root.after(0, lambda url=link: self.open_uploaded_link(url))
        except Exception as exc:
            self.root.after(0, lambda error=exc: self.finish_upload(str(error), "Не удалось получить ссылку"))
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def open_uploaded_link(self, link):
        self.hide_progress()
        try:
            open_default_browser(link)
            self.notify(f"Ссылка открыта в браузере: {link}")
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

    def start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Своя рамка  Ctrl + Alt + S / Ctrl + Shift + X", lambda icon, item: self.root.after(0, self.start_custom_capture)),
            pystray.MenuItem("Выделение Windows  Win + Shift + S", lambda icon, item: self.root.after(0, self.start_native_capture)),
            pystray.MenuItem("Снять весь экран", lambda icon, item: self.root.after(0, lambda: self.start_custom_capture("screen"))),
            pystray.MenuItem("Снять активное приложение", lambda icon, item: self.root.after(0, lambda: self.start_custom_capture("app"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Открыть RE:img", lambda icon, item: self.root.after(0, self.show_window)),
            pystray.MenuItem("Выход", lambda icon, item: self.root.after(0, self.quit_app)),
        )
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
