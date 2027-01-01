import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk
from datetime import datetime
import glob
import os
import re
import sys
import time
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat, ImageTk
import json
import threading
import webbrowser
import account_balances
import account_login
import overlay
import runtime_status
import arena_process
import arena_elevation
from bot_behavior import match_timeout_minutes as normalize_match_timeout
from bot_behavior import DEFAULT_MAX_PLAY_HOURS, parse_max_play_hours
import shutdown_scheduler
import update_checker
import daily_progress
from version import __version__ as APP_VERSION
from Controller.Utilities.input_controller import InputControllerError, create_input_controller
from runtime_paths import runtime_file
from vision.window_locator import (
    ArenaDetectionResult,
    arena_integrity_problem,
    run_arena_setup_check,
    supported_16x9_message,
)

# Import bot components
from Controller.MTGAController.Controller import Controller
from AI.DummyAI import DummyAI
from Game import Game
import ForgeEngine

# === Windows Per-Monitor DPI Awareness v2 ===
try:
    from vision.window_locator import enable_per_monitor_dpi_v2
    enable_per_monitor_dpi_v2()
except Exception:
    pass


def _apply_forge_engine(controller, config_manager) -> bool:
    """Forge hooks on/off for one controller per the saved setting.

    Never lets the engine break a bot start: any problem leaves the bot's own
    decisions in place.
    """
    getter = getattr(config_manager, "get_forge_engine_enabled", None)
    enabled = bool(getter()) if callable(getter) else False
    free_getter = getattr(config_manager, "get_free_forge_enabled", None)
    if callable(free_getter):
        os.environ["MTGA_FORGE_FREE"] = "on" if free_getter() else "off"
    else:
        try:
            from notifications import NotificationManager
            cfg = NotificationManager.get_instance().get_config()
            if "free_forge" in cfg:
                os.environ["MTGA_FORGE_FREE"] = "on" if cfg["free_forge"] else "off"
        except Exception:
            pass
    try:
        return ForgeEngine.apply(
            controller,
            enabled,
            log_path=getattr(config_manager, "get_log_path", lambda: "")() or None,
            data_dir_hint=getattr(config_manager, "get_mtga_data_dir", lambda: "")() or None,
        )
    except Exception as exc:
        import bot_logger

        bot_logger.log_error(f"Forge engine could not be applied: {exc}")
        return False


def _default_player_log_path() -> str:
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(
            home,
            "AppData",
            "LocalLow",
            "Wizards Of The Coast",
            "MTGA",
            "Player.log",
        )
    if sys.platform == "darwin":
        return os.path.join(
            home,
            "Library",
            "Logs",
            "Wizards Of The Coast",
            "MTGA",
            "Player.log",
        )
    return os.path.join(
        home,
        ".local",
        "share",
        "Steam",
        "steamapps",
        "compatdata",
        "2141910",
        "pfx",
        "drive_c",
        "users",
        "steamuser",
        "AppData",
        "LocalLow",
        "Wizards Of The Coast",
        "MTGA",
        "Player.log",
    )


def _app_root_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.abspath(os.path.dirname(sys.executable))
    return os.path.abspath(os.path.dirname(__file__))


# Same file patterns tools/mtga_cards_export.py looks for, duplicated here (not
# imported) so picking an MTGA folder in the UI doesn't have to import the
# exporter script as a module just to validate a path.
_MTGA_CARD_FILE_PATTERNS = ("data_cards*.mtga", "Raw_CardDatabase*.mtga")


def _looks_like_mtga_data_dir(path: str) -> bool:
    """True if `path` looks like an MTGA_Data/Downloads/Raw folder (i.e. it
    actually contains a card database file the exporter can read)."""
    if not path or not os.path.isdir(path):
        return False
    try:
        for pattern in _MTGA_CARD_FILE_PATTERNS:
            if glob.glob(os.path.join(path, pattern)):
                return True
    except Exception:
        pass
    return False


def _app_path(*parts: str) -> str:
    return os.path.join(_app_root_dir(), *parts)


def _resource_root_dir() -> str:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if isinstance(meipass, str) and meipass and os.path.isdir(meipass):
            return os.path.abspath(meipass)
    return os.path.abspath(os.path.dirname(__file__))


def _resource_path(*parts: str) -> str:
    return os.path.join(_resource_root_dir(), *parts)


def _image_path(filename: str) -> str:
    candidates = [
        _resource_path("images", filename),
        _app_path("images", filename),
        _resource_path(filename),
        _app_path(filename),
    ]
    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if os.path.exists(candidate):
            return candidate
    return candidates[0]


def _get_ui_topmost_setting_from_widget(widget) -> bool:
    cur = widget
    while cur is not None:
        cfg = getattr(cur, "config_manager", None)
        if cfg is not None and hasattr(cfg, "get_ui_windows_topmost"):
            try:
                return bool(cfg.get_ui_windows_topmost())
            except Exception:
                return False
        cur = getattr(cur, "master", None)
    return False


def _apply_window_topmost(window, enabled: bool) -> None:
    try:
        window.attributes("-topmost", bool(enabled))
    except Exception:
        pass


def _fit_window_to_canvas_content(
    window,
    canvas: tk.Canvas,
    *,
    exclude_items: set[int] | None = None,
    pad_x: int = 20,
    pad_y: int = 20,
    floor_w: int = 240,
    floor_h: int = 180,
) -> None:
    try:
        window.update_idletasks()
        ids = canvas.find_all()
        if not ids:
            return
        excluded = exclude_items or set()
        x1 = y1 = x2 = y2 = None
        for item_id in ids:
            if item_id in excluded:
                continue
            bbox = canvas.bbox(item_id)
            if not bbox:
                continue
            bx1, by1, bx2, by2 = bbox
            x1 = bx1 if x1 is None else min(x1, bx1)
            y1 = by1 if y1 is None else min(y1, by1)
            x2 = bx2 if x2 is None else max(x2, bx2)
            y2 = by2 if y2 is None else max(y2, by2)
        if x1 is None or y1 is None or x2 is None or y2 is None:
            return
        req_w = max(int(floor_w), int(x2 + pad_x))
        req_h = max(int(floor_h), int(y2 + pad_y))
        window.minsize(req_w, req_h)
        cur_w = int(window.winfo_width())
        cur_h = int(window.winfo_height())
        if cur_w < req_w or cur_h < req_h:
            x = int(window.winfo_x())
            y = int(window.winfo_y())
            new_w = max(cur_w, req_w)
            new_h = max(cur_h, req_h)
            max_x = max(0, int(window.winfo_screenwidth()) - new_w)
            max_y = max(0, int(window.winfo_screenheight()) - new_h)
            x = min(max(0, x), max_x)
            y = min(max(0, y), max_y)
            window.geometry(f"{new_w}x{new_h}+{x}+{y}")
    except Exception:
        pass


def _get_ui_scale_from_widget(widget) -> float:
    cur = widget
    while cur is not None:
        scale = getattr(cur, "_ui_scale", None)
        if isinstance(scale, (int, float)) and scale > 0:
            # Keep subwindows aligned with global UI scaling.
            return max(0.50, float(scale))
        cur = getattr(cur, "master", None)
    return 1.0


def _submenu_palette():
    return {
        "bg": "#0F1115",
        "surface": "#151A21",
        "surface_alt": "#1B2230",
        "surface_hover": "#253041",
        "border": "#242B36",
        "text": "#E7EAF0",
        "text_muted": "#9AA3B2",
        "success": "#8FE0B0",
        "danger_bg": "#3A2025",
        "danger_hover": "#4A262C",
    }


def _apply_dark_combobox_style(window):
    c = _submenu_palette()
    style = ttk.Style(window)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(
        "Dark.TCombobox",
        fieldbackground=c["surface_alt"],
        background=c["surface_alt"],
        foreground=c["text"],
        bordercolor=c["border"],
        lightcolor=c["border"],
        darkcolor=c["border"],
        arrowcolor=c["text"],
    )
    style.map(
        "Dark.TCombobox",
        fieldbackground=[("readonly", c["surface_alt"])],
        background=[("readonly", c["surface_alt"])],
        foreground=[("readonly", c["text"])],
    )


def _apply_submenu_theme(window):
    c = _submenu_palette()
    _apply_dark_combobox_style(window)
    style = ttk.Style(window)
    style.configure(
        "Submenu.TButton",
        font=("Segoe UI", 10),
        padding=(12, 4),
        foreground=c["text"],
        background=c["surface_alt"],
        borderwidth=0,
        relief="flat",
    )
    style.map(
        "Submenu.TButton",
        background=[("pressed", "#323232"), ("active", "#444444"), ("disabled", "#26364F")],
        foreground=[("disabled", c["text_muted"])],
    )
    style.configure(
        "SubmenuDanger.TButton",
        font=("Segoe UI", 10),
        padding=(12, 4),
        foreground=c["text"],
        background=c["danger_bg"],
        borderwidth=0,
        relief="flat",
    )
    style.map(
        "SubmenuDanger.TButton",
        background=[("pressed", "#311B20"), ("active", c["danger_hover"]), ("disabled", "#2A1E20")],
        foreground=[("disabled", c["text_muted"])],
    )
    try:
        window.configure(bg=c["bg"])
    except Exception:
        pass

    bg_map = {
        "#2b2b2b": c["surface"],
        "#3b3b3b": c["surface_alt"],
        "#3a3a3a": c["surface_alt"],
        "#444444": c["surface_hover"],
        "#4a4a4a": c["border"],
        "#1e1e1e": c["bg"],
        "#111111": c["bg"],
    }
    fg_map = {
        "white": c["text"],
        "#ffffff": c["text"],
        "#aaaaaa": c["text_muted"],
        "#dddddd": c["text"],
        "#00ff00": c["success"],
        "#1e1e1e": c["bg"],
    }

    stack = [window]
    while stack:
        widget = stack.pop()
        try:
            stack.extend(widget.winfo_children())
        except Exception:
            pass

        if isinstance(widget, ttk.Combobox):
            try:
                widget.configure(style="Dark.TCombobox")
            except Exception:
                pass
            continue

        if isinstance(widget, ttk.Button):
            try:
                label = str(widget.cget("text") or "").lower()
                current_style = str(widget.cget("style") or "").strip()
                if "delete" in label or "stop" in label:
                    if not current_style or current_style == "TButton":
                        widget.configure(style="SubmenuDanger.TButton")
                else:
                    if not current_style or current_style == "TButton":
                        widget.configure(style="Submenu.TButton")
            except Exception:
                pass
            continue

        if isinstance(widget, tk.Button):
            try:
                label = str(widget.cget("text") or "").lower()
                if "delete" in label or "stop" in label:
                    widget.configure(
                        bg=c["danger_bg"],
                        fg=c["text"],
                        activebackground=c["danger_hover"],
                        activeforeground=c["text"],
                        relief=tk.FLAT,
                    )
                else:
                    widget.configure(
                        bg=c["surface_alt"],
                        fg=c["text"],
                        activebackground=c["surface_hover"],
                        activeforeground=c["text"],
                        relief=tk.FLAT,
                    )
            except Exception:
                pass

        if isinstance(widget, tk.Entry):
            try:
                widget.configure(
                    bg=c["surface_alt"],
                    fg=c["text"],
                    insertbackground=c["text"],
                    relief=tk.FLAT,
                )
            except Exception:
                pass

        if isinstance(widget, tk.Text):
            try:
                widget.configure(
                    bg=c["bg"],
                    fg=c["text"],
                    insertbackground=c["text"],
                )
            except Exception:
                pass

        if isinstance(widget, tk.Checkbutton):
            try:
                widget.configure(
                    bg=c["surface"],
                    fg=c["text"],
                    activebackground=c["surface"],
                    activeforeground=c["text"],
                    selectcolor=c["surface"],
                )
            except Exception:
                pass

        for opt in ("bg", "background", "activebackground", "highlightbackground"):
            try:
                cur = str(widget.cget(opt)).lower()
            except Exception:
                continue
            new_val = bg_map.get(cur)
            if new_val:
                try:
                    widget.configure(**{opt: new_val})
                except Exception:
                    pass

        for opt in ("fg", "foreground", "activeforeground", "insertbackground", "highlightcolor"):
            try:
                cur = str(widget.cget(opt)).lower()
            except Exception:
                continue
            new_val = fg_map.get(cur)
            if new_val:
                try:
                    widget.configure(**{opt: new_val})
                except Exception:
                    pass

class CalibrationWindow(tk.Toplevel):
    """Calibration submenu window"""

    def __init__(self, parent, config_manager, spawn_xy: tuple[int, int] | None = None, on_close=None):
        super().__init__(parent)
        self.parent = parent
        self._on_close_callback = on_close
        self.config_manager = config_manager
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self.title("Calibrate")
        # Increased width from 640 to 760 for more breathing room
        width, height = self._s(760), self._s(680)
        parent.update_idletasks()
        if spawn_xy is not None:
            x, y = int(spawn_xy[0]), int(spawn_xy[1])
        else:
            gap_px = int(parent.winfo_fpixels("4m"))  # ~0.4 cm
            x = parent.winfo_x() + parent.winfo_width() + gap_px
            y = parent.winfo_y()
        max_x = max(0, self.winfo_screenwidth() - width)
        max_y = max(0, self.winfo_screenheight() - height)
        x = min(max(0, x), max_x)
        y = min(max(0, y), max_y)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.minsize(width, height)
        self.maxsize(width, height)
        self.configure(bg="#0F1115")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self.is_calibrating = False
        self.mouse_listener = None
        self.keyboard_listener = None
        self._pynput = None
        self._calibration_mode = "none"  # "pynput" | "poll"
        self._calibration_poll_job = None
        self.current_x = 0
        self.current_y = 0
        self._theme = {
            "bg": "#0F1115",
            "panel_alt": "#341616",
            "border": "#5D2E34",
            "text": "#E7EAF0",
            "text_muted": "#B8A9AE",
            "value": "#F7E5B1",
            "ok": "#8FE0B0",
            "warn": "#F5D07A",
            "error": "#E38790",
        }
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_canvas_item = None

        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", self._on_canvas_resize_background)
        self._title_item = self._canvas.create_text(
            0,
            0,
            text="Calibrate",
            fill=self._theme["text"],
            font=("Segoe UI", 24, "bold"),
            anchor="n",
        )
        self._divider_item = None
        self._divider_glow_item = None
        self._capture_title_item = None
        self._capture_underline_item = None
        self._verify_title_item = None
        self._verify_underline_item = None
        self._select_label_item = None
        self._dropdown_window = None
        self._capture_panel_item = None
        self._capture_panel_title_item = None
        self._x_label_item = None
        self._instruction_item = None
        self._x_value_item = None
        self._y_label_item = None
        self._y_value_item = None
        self._test_label_item = None
        self._test_dropdown_window = None
        self._status_panel_item = None
        self._status_panel_title_item = None
        self._footer_item = None
        self._calibrate_button_name = "calibrate"
        self._test_button_name = "test_click"
        self._canvas_buttons = {}
        self._canvas_button_order = []
        self._button_skin_cache = {}

        self._setup_ui()
        self._load_background_image()
        self.bind("<Configure>", self._on_resize_background)
        self.after(30, self._refresh_scene)
        self.after(120, self._refresh_scene)
        self._update_calibration_capabilities()

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _load_background_image(self):
        self._bg_source_image = None
        for path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(path):
                continue
            try:
                with Image.open(path) as image:
                    self._bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _on_resize_background(self, event=None):
        if event is not None and event.widget is not self:
            return
        self._refresh_scene()

    def _on_canvas_resize_background(self, event=None):
        if event is not None and event.widget is not self._canvas:
            return
        self._refresh_scene()

    def _refresh_scene(self):
        self._refresh_background()
        self._layout_scene()

    def _apply_content_minsize(self):
        # Calibration window uses fixed geometry to avoid feedback loops
        # between dynamic content fitting and configure-driven relayout.
        return

    def _refresh_background(self):
        if self._bg_source_image is None:
            return
        width = max(2, self._canvas.winfo_width())
        height = max(2, self._canvas.winfo_height())
        try:
            fitted = ImageOps.fit(
                self._bg_source_image,
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            self._bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_canvas_item is None:
                self._bg_canvas_item = self._canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            else:
                self._canvas.coords(self._bg_canvas_item, 0, 0)
                self._canvas.itemconfigure(self._bg_canvas_item, image=self._bg_photo)
            self._canvas.tag_lower(self._bg_canvas_item)
        except Exception:
            pass

    def _setup_calibrate_combobox_style(self):
        c = self._theme
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        try:
            style.configure(
                "CalibrateFire.TCombobox",
                fieldbackground=c["panel_alt"],
                background=c["panel_alt"],
                foreground=c["text"],
                bordercolor=c["border"],
                lightcolor=c["border"],
                darkcolor=c["border"],
                arrowcolor=c["text"],
                borderwidth=1,
                padding=4,
            )
            style.map(
                "CalibrateFire.TCombobox",
                fieldbackground=[("readonly", "#341616")],
                background=[("readonly", "#341616")],
                foreground=[("readonly", c["text"])],
            )
        except Exception:
            # Fallback for Tk builds that do not accept extended combobox style keys.
            try:
                style.configure(
                    "CalibrateFire.TCombobox",
                    fieldbackground=c["panel_alt"],
                    background=c["panel_alt"],
                    foreground=c["text"],
                )
                style.map(
                    "CalibrateFire.TCombobox",
                    fieldbackground=[("readonly", "#341616")],
                    background=[("readonly", "#341616")],
                    foreground=[("readonly", c["text"])],
                )
            except Exception:
                pass

    def _resolve_button_skins(self, style_name: str, body_width: int | None = None, body_height: int | None = None):
        parent_ui = getattr(self, "master", None)
        if parent_ui is not None and body_width and body_height:
            key = (style_name, int(body_width), int(body_height))
            cached = self._button_skin_cache.get(key)
            if cached:
                return cached
            render_skin = getattr(parent_ui, "_render_button_skin", None)
            if callable(render_skin):
                specs = {
                    "Primary.TButton": {
                        "normal": ("#2FC07B", "#1F7F4F", "#6AE5A8", "#4DDC98"),
                        "hover": ("#3AD58A", "#23975A", "#86EDBC", "#64E3AA"),
                        "pressed": ("#1A6E43", "#145938", "#4FC087", "#2EA86D"),
                        "disabled": ("#3C4B47", "#2C3835", "#55655F", "#3F504A"),
                    },
                    "Secondary.TButton": {
                        "normal": ("#3B4D74", "#24324D", "#6078A6", "#5E77A8"),
                        "hover": ("#47608D", "#2B3C5C", "#7E98C6", "#728EBE"),
                        "pressed": ("#253753", "#1C2940", "#4B628A", "#425A84"),
                        "disabled": ("#39414F", "#2C3442", "#546078", "#46526A"),
                    },
                    "Destructive.TButton": {
                        "normal": ("#7D3F4A", "#5A2B33", "#A96673", "#985A66"),
                        "hover": ("#92505C", "#6A343E", "#C07E89", "#AF707B"),
                        "pressed": ("#5F2E37", "#4A232A", "#8F5560", "#7E474F"),
                        "disabled": ("#4A3E42", "#3A2F34", "#66575D", "#564A50"),
                    },
                }
                spec = specs.get(style_name) or specs["Secondary.TButton"]
                radius = max(8, int(int(body_height) * 0.28))
                skins = {}
                for state_name in ("normal", "hover", "pressed", "disabled"):
                    top, bottom, border, glow = spec[state_name]
                    skins[state_name] = render_skin(int(body_width), int(body_height), radius, top, bottom, border, glow)
                self._button_skin_cache[key] = skins
                return skins
        if parent_ui is not None:
            skins_all = getattr(parent_ui, "_button_skins", {})
            skins = skins_all.get(style_name)
            if skins is None and skins_all:
                skins = next(iter(skins_all.values()))
            return skins
        return None

    def _create_canvas_button(
        self,
        name: str,
        text: str,
        command,
        style_name: str = "Secondary.TButton",
        button_width: int | None = None,
        button_height: int | None = None,
    ):
        skins = self._resolve_button_skins(style_name, button_width, button_height)
        if not skins:
            return
        tag = f"calibrate_btn_{name}"
        bg_item = self._canvas.create_image(0, 0, anchor="nw", image=skins["normal"], tags=(tag,))
        text_item = self._canvas.create_text(
            0,
            0,
            text=text,
            fill="#F2F6FF",
            font=("Segoe UI", 11, "bold"),
            anchor="center",
            tags=(tag,),
        )
        self._canvas_buttons[name] = {
            "command": command,
            "enabled": True,
            "hover": False,
            "pressed": False,
            "style": style_name,
            "body_w": int(button_width) if button_width else None,
            "body_h": int(button_height) if button_height else None,
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "width": int(skins["normal"].width()),
            "height": int(skins["normal"].height()),
        }
        self._canvas_button_order.append(name)
        self._canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_canvas_button_enter(n))
        self._canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_canvas_button_leave(n))
        self._canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_canvas_button_press(n))
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_canvas_button_release(n))
        self._refresh_canvas_button_state(name)

    def _set_canvas_button_text(self, name: str, text: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        self._canvas.itemconfigure(btn["text_item"], text=text)

    def _set_canvas_button_style(self, name: str, style_name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        skins = self._resolve_button_skins(style_name, btn.get("body_w"), btn.get("body_h"))
        if not skins:
            return
        btn["style"] = style_name
        btn["skins"] = skins
        btn["width"] = int(skins["normal"].width())
        btn["height"] = int(skins["normal"].height())
        self._refresh_canvas_button_state(name)
        self._layout_scene()

    def _set_canvas_button_enabled(self, name: str, enabled: bool):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        btn["enabled"] = bool(enabled)
        if not btn["enabled"]:
            btn["hover"] = False
            btn["pressed"] = False
        self._refresh_canvas_button_state(name)

    def _refresh_canvas_button_state(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        if not btn["enabled"]:
            state_key = "disabled"
            text_color = "#A5AFBF"
        elif btn["pressed"]:
            state_key = "pressed"
            text_color = "#FFFFFF"
        elif btn["hover"]:
            state_key = "hover"
            text_color = "#FFFFFF"
        else:
            state_key = "normal"
            text_color = "#F2F6FF"
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state_key])
        self._canvas.itemconfigure(btn["text_item"], fill=text_color)

    def _on_canvas_button_enter(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        self._canvas.configure(cursor="hand2")
        btn["hover"] = True
        self._refresh_canvas_button_state(name)

    def _on_canvas_button_leave(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        self._canvas.configure(cursor="")
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_canvas_button_state(name)

    def _on_canvas_button_press(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        btn["pressed"] = True
        self._refresh_canvas_button_state(name)

    def _on_canvas_button_release(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        should_fire = bool(btn["enabled"] and btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_canvas_button_state(name)
        if should_fire:
            try:
                btn["command"]()
            except Exception:
                pass

    def _set_instruction(self, text: str, color: str):
        if self._instruction_item is None:
            return
        # Keep calibration status text visually aligned with coordinate labels.
        self._canvas.itemconfigure(self._instruction_item, text=text, fill=self._theme["text"])

    def _set_test_status(self, text: str, color: str):
        if self._test_label_item is None:
            return
        self._canvas.itemconfigure(self._test_label_item, text=text, fill="#ffffff", state="normal")

    def _layout_scene(self):
        if not self._canvas or not self._canvas.winfo_exists():
            return
        
        s = self._s
        # Get actual dimensions or fallback to expected scaled values
        cw = max(int(self._s(640)), int(self._canvas.winfo_width()))
        ch = max(int(self._s(680)), int(self._canvas.winfo_height()))
        
        scene_top = s(72)
        footer_h = s(80)
        footer_y = ch - footer_h
        scene_bottom = footer_y - s(20)
        panel_gap = s(32)

        divider_x = cw // 2
        left_x = s(40)
        right_x = divider_x + s(24)
        left_w = max(s(220), divider_x - left_x - s(24))
        right_w = max(s(220), cw - right_x - s(40))

        # Position divider
        if getattr(self, "_divider_item", None):
            self._canvas.coords(self._divider_item, divider_x, scene_top, divider_x, scene_bottom)
        if getattr(self, "_divider_glow_item", None):
            self._canvas.coords(self._divider_glow_item, divider_x - 1, scene_top, divider_x - 1, scene_bottom)

        # 1. CAPTURE Header
        capture_title_y = scene_top + s(8)
        if getattr(self, "_capture_title_item", None):
            self._canvas.coords(self._capture_title_item, left_x, capture_title_y)
        if getattr(self, "_capture_underline_item", None):
            u_y = capture_title_y + s(34)
            self._canvas.coords(self._capture_underline_item, left_x, u_y, left_x + s(110), u_y)

        # 2. VERIFY Header
        if getattr(self, "_verify_title_item", None):
            self._canvas.coords(self._verify_title_item, right_x, capture_title_y)
        if getattr(self, "_verify_underline_item", None):
            u_y = capture_title_y + s(34)
            self._canvas.coords(self._verify_underline_item, right_x, u_y, right_x + s(100), u_y)

        # Dropdowns (labels removed)
        dropdown_y = capture_title_y + s(52)
        if getattr(self, "_dropdown_window", None):
            self._canvas.coords(self._dropdown_window, left_x, dropdown_y)

        # Calibrate Button
        cal_btn = self._canvas_buttons.get(self._calibrate_button_name)
        test_btn = self._canvas_buttons.get(self._test_button_name)
        cal_y = dropdown_y + s(60)
        cal_btn_h = s(32)
        cal_x = left_x
        test_x = right_x
        if cal_btn:
            cal_btn_h = int(cal_btn["height"])
            self._canvas.coords(cal_btn["bg_item"], cal_x, cal_y)
            self._canvas.coords(cal_btn["text_item"], cal_x + cal_btn["width"] // 2, cal_y + cal_btn["height"] // 2 - 2)

        save_btn = self._canvas_buttons.get("saved")
        back_btn = self._canvas_buttons.get("back")
        if save_btn:
            btn_y = footer_y + (footer_h - save_btn["height"]) // 2
        elif back_btn:
            btn_y = footer_y + (footer_h - back_btn["height"]) // 2
        else:
            btn_y = footer_y + s(24)

        # Panels: equal spacing above and below
        box_y = cal_y + cal_btn_h + panel_gap
        box_bottom = btn_y - panel_gap
        box_h = max(s(80), box_bottom - box_y)
        if getattr(self, "_capture_panel_item", None):
            self._canvas.coords(self._capture_panel_item, left_x, box_y, left_x + left_w, box_y + box_h)
        if getattr(self, "_capture_panel_title_item", None):
            self._canvas.coords(self._capture_panel_title_item, left_x + s(12), box_y + s(12))
        
        # X/Y Labels
        val_y = box_y + int(box_h * 0.42)
        status_y = box_y + int(box_h * 0.72)
        if getattr(self, "_x_label_item", None):
            self._canvas.coords(self._x_label_item, left_x + s(16), val_y)
        if getattr(self, "_x_value_item", None):
            self._canvas.coords(self._x_value_item, left_x + s(42), val_y)
        if getattr(self, "_y_label_item", None):
            self._canvas.coords(self._y_label_item, left_x + left_w // 2 + s(12), val_y)
        if getattr(self, "_y_value_item", None):
            self._canvas.coords(self._y_value_item, left_x + left_w // 2 + s(38), val_y)

        # Verify side dropdown
        if getattr(self, "_test_dropdown_window", None):
            self._canvas.coords(self._test_dropdown_window, right_x, dropdown_y)
        
        if test_btn:
            self._canvas.coords(test_btn["bg_item"], test_x, cal_y)
            self._canvas.coords(test_btn["text_item"], test_x + test_btn["width"] // 2, cal_y + test_btn["height"] // 2 - 2)

        if getattr(self, "_status_panel_item", None):
            self._canvas.coords(self._status_panel_item, right_x, box_y, right_x + right_w, box_y + box_h)
        if getattr(self, "_status_panel_title_item", None):
            self._canvas.itemconfigure(self._status_panel_title_item, state="hidden")
        if getattr(self, "_instruction_item", None):
            self._canvas.coords(self._instruction_item, left_x + s(12), status_y)
            self._canvas.itemconfigure(self._instruction_item, width=max(s(140), left_w - s(24)))
        if getattr(self, "_test_label_item", None):
            self._canvas.coords(self._test_label_item, right_x + s(12), box_y + s(12))
            self._canvas.itemconfigure(self._test_label_item, width=max(s(140), right_w - s(24)))
            self._canvas.tag_raise(self._test_label_item)

        # Footer Buttons
        if save_btn and back_btn:
            self._canvas.coords(save_btn["bg_item"], left_x, btn_y)
            self._canvas.coords(
                save_btn["text_item"],
                left_x + save_btn["width"] // 2,
                btn_y + save_btn["height"] // 2 - 2,
            )
            self._canvas.coords(back_btn["bg_item"], right_x, btn_y)
            self._canvas.coords(
                back_btn["text_item"],
                right_x + back_btn["width"] // 2,
                btn_y + back_btn["height"] // 2 - 2,
            )
            
            # Raise items
            self._canvas.tag_raise(save_btn["bg_item"])
            self._canvas.tag_raise(save_btn["text_item"])
            self._canvas.tag_raise(back_btn["bg_item"])
            self._canvas.tag_raise(back_btn["text_item"])

        if getattr(self, "_footer_item", None):
            self._canvas.coords(self._footer_item, 0, footer_y, cw, ch)
            self._canvas.tag_lower(self._footer_item)

    def _setup_ui(self):
        c = self._theme
        self._setup_calibrate_combobox_style()
        self._canvas.itemconfigure(self._title_item, text="", state="hidden")

        self.button_options = [
            "keep_hand",
            "queue_button",
            "next",
            "concede",
            "attack_all",
            "opponent_avatar",
            "hand_scan_p1",
            "hand_scan_p2",
            "assign_damage_done",
            "log_out_btn",
            "log_out_ok_btn",
            "mulligan_centre",
            "library",
            "mulligan_done"
        ]
        self._divider_item = self._canvas.create_line(0, 0, 0, 0, fill=c["border"], width=max(1, self._s(2)))
        self._divider_glow_item = self._canvas.create_line(0, 0, 0, 0, fill="#A96673", width=1)
        self._capture_title_item = self._canvas.create_text(
            0,
            0,
            text="1. CAPTURE",
            fill=c["warn"],
            font=("Segoe UI", max(10, self._s(12)), "bold"),
            anchor="nw",
        )
        self._capture_underline_item = self._canvas.create_line(0, 0, 0, 0, fill=c["warn"], width=max(1, self._s(1)))
        self._verify_title_item = self._canvas.create_text(
            0,
            0,
            text="2. VERIFY",
            fill=c["ok"],
            font=("Segoe UI", max(10, self._s(12)), "bold"),
            anchor="nw",
        )
        self._verify_underline_item = self._canvas.create_line(0, 0, 0, 0, fill=c["ok"], width=max(1, self._s(1)))
        self._select_label_item = self._canvas.create_text(
            0,
            0,
            text="",
            fill=c["text"],
            font=("Segoe UI", max(10, self._s(12))),
            anchor="nw",
            state="hidden",
        )

        self.selected_button = tk.StringVar(value=self.button_options[0])
        self.dropdown = ttk.Combobox(
            self._canvas,
            textvariable=self.selected_button,
            values=self.button_options,
            state="readonly",
            width=20,
            style="CalibrateFire.TCombobox",
        )
        self._dropdown_window = self._canvas.create_window(0, 0, anchor="nw", window=self.dropdown)
        self.update_idletasks()
        btn_body_w = max(160, int(self.dropdown.winfo_reqwidth()))
        btn_body_h = max(26, int(self.dropdown.winfo_reqheight()))
        self._button_body_w = btn_body_w
        self._button_body_h = btn_body_h
        self._create_canvas_button(
            self._calibrate_button_name,
            "Calibrate",
            self._start_calibration,
            "Secondary.TButton",
            button_width=btn_body_w,
            button_height=btn_body_h,
        )
        self._capture_panel_item = self._canvas.create_rectangle(
            0,
            0,
            0,
            0,
            fill=c["panel_alt"],
            outline=c["border"],
            stipple="gray50",
        )
        self._capture_panel_title_item = self._canvas.create_text(
            0,
            0,
            text="COORDINATES:",
            fill=c["text"],
            font=("Segoe UI", max(8, self._s(9)), "bold"),
            anchor="nw",
        )
        self._x_label_item = self._canvas.create_text(0, 0, text="X:", fill=c["text"], font=("Segoe UI", max(11, self._s(13)), "bold"), anchor="w")
        self._x_value_item = self._canvas.create_text(0, 0, text="0", fill=c["value"], font=("Consolas", max(12, self._s(14))), anchor="w")
        self._y_label_item = self._canvas.create_text(0, 0, text="Y:", fill=c["text"], font=("Segoe UI", max(11, self._s(13)), "bold"), anchor="w")
        self._y_value_item = self._canvas.create_text(0, 0, text="0", fill=c["value"], font=("Consolas", max(12, self._s(14))), anchor="w")

        self._instruction_item = self._canvas.create_text(
            0,
            0,
            text="Select a button and click 'Calibrate'",
            fill=c["text_muted"],
            font=("Segoe UI", max(9, self._s(11))),
            anchor="nw",
        )

        self._create_canvas_button(
            "saved",
            "Saved Buttons",
            self._show_saved_buttons,
            "Secondary.TButton",
            button_width=btn_body_w,
            button_height=btn_body_h,
        )
        self._create_canvas_button(
            "back",
            "Back",
            self.destroy,
            "Secondary.TButton",
            button_width=btn_body_w,
            button_height=btn_body_h,
        )

        self._test_label_item = self._canvas.create_text(
            0,
            0,
            text="",
            fill="#ffffff",
            font=("Segoe UI", max(10, self._s(12)), "bold"),
            anchor="nw",
            state="hidden",
        )

        self.test_button_var = tk.StringVar(value=self.button_options[0])
        self.test_dropdown = ttk.Combobox(
            self._canvas,
            textvariable=self.test_button_var,
            values=self.button_options,
            state="readonly",
            width=20,
            style="CalibrateFire.TCombobox",
        )
        self._test_dropdown_window = self._canvas.create_window(0, 0, anchor="nw", window=self.test_dropdown)
        self._create_canvas_button(
            self._test_button_name,
            "Test Click",
            self._test_saved_click,
            "Secondary.TButton",
            button_width=btn_body_w,
            button_height=btn_body_h,
        )
        self._status_panel_item = self._canvas.create_rectangle(
            0,
            0,
            0,
            0,
            fill=c["panel_alt"],
            outline=c["border"],
            stipple="gray50",
        )
        self._status_panel_title_item = self._canvas.create_text(
            0,
            0,
            text="",
            fill=c["text"],
            font=("Segoe UI", max(8, self._s(9)), "bold"),
            anchor="nw",
            state="hidden",
        )
        # self._footer_item = self._canvas.create_rectangle(0, 0, 0, 0, fill="#0B0E13", outline="")
        self._footer_item = None
        self._layout_scene()

    def _update_calibration_capabilities(self):
        c = self._theme
        # On macOS, use polling fallback by default for stability with Tk windows.
        if sys.platform == "darwin":
            self._set_canvas_button_enabled(self._calibrate_button_name, True)
            self._set_instruction("Calibration ready (macOS polling mode).", c["ok"])
            return

        # On non-macOS platforms, prefer global pynput listeners.
        can_use_pynput = True
        try:
            import pynput  # noqa: F401
        except Exception:
            can_use_pynput = False

        if not can_use_pynput:
            self._set_canvas_button_enabled(self._calibrate_button_name, True)
            self._set_instruction("pynput unavailable: using local polling mode.", c["warn"])
        else:
            self._set_canvas_button_enabled(self._calibrate_button_name, True)

        # Enable test click only when the configured backend can be initialized.
        try:
            backend = self.config_manager.get_input_backend()
            screen_bounds = self.config_manager.get_screen_bounds()
            input_controller = create_input_controller(backend)
            input_controller.configure_screen_bounds(screen_bounds)
            self._set_canvas_button_enabled(self._test_button_name, True)
        except Exception:
            self._set_canvas_button_enabled(self._test_button_name, False)

    def _start_calibration(self):
        c = self._theme
        if self.is_calibrating:
            self._stop_calibration()
            return

        self.is_calibrating = True
        self._set_canvas_button_text(self._calibrate_button_name, "Stop")
        self._set_canvas_button_style(self._calibrate_button_name, "Destructive.TButton")
        self._set_instruction("Move mouse to target. Press ENTER to save (ESC to cancel).", c["warn"])

        # macOS: avoid pynput global hooks due known instability with Tk integration.
        if sys.platform == "darwin":
            self._start_poll_calibration()
            return

        try:
            if self._pynput is None:
                from pynput import mouse, keyboard
                self._pynput = (mouse, keyboard)

            mouse, keyboard = self._pynput
            self._calibration_mode = "pynput"
            self.mouse_listener = mouse.Listener(on_move=self._on_mouse_move)
            self.mouse_listener.start()
            self.keyboard_listener = keyboard.Listener(on_press=self._on_key_press)
            self.keyboard_listener.start()
        except Exception as e:
            self._stop_calibration()
            self._set_instruction(f"Live tracking unavailable: {e}. Using polling mode.", c["warn"])
            self.is_calibrating = True
            self._set_canvas_button_text(self._calibrate_button_name, "Stop")
            self._set_canvas_button_style(self._calibrate_button_name, "Destructive.TButton")
            self._start_poll_calibration()

    def _start_poll_calibration(self):
        self._calibration_mode = "poll"
        self.bind("<Return>", self._on_local_calibration_enter)
        self.bind("<Escape>", self._on_local_calibration_escape)
        self._poll_calibration_pointer()

    def _poll_calibration_pointer(self):
        if not self.is_calibrating or self._calibration_mode != "poll":
            return
        try:
            self.current_x = int(self.winfo_pointerx())
            self.current_y = int(self.winfo_pointery())
            self._update_coordinates()
        except Exception:
            pass
        self._calibration_poll_job = self.after(40, self._poll_calibration_pointer)

    def _on_local_calibration_enter(self, _event=None):
        if self.is_calibrating:
            self._save_coordinates()

    def _on_local_calibration_escape(self, _event=None):
        if self.is_calibrating:
            self._stop_calibration()

    def _stop_calibration(self):
        c = self._theme
        self.is_calibrating = False
        self._set_canvas_button_text(self._calibrate_button_name, "Calibrate")
        self._set_canvas_button_style(self._calibrate_button_name, "Secondary.TButton")
        self._set_instruction("Select a button and click 'Calibrate'", c["text_muted"])
        self._calibration_mode = "none"

        if self._calibration_poll_job is not None:
            try:
                self.after_cancel(self._calibration_poll_job)
            except Exception:
                pass
            self._calibration_poll_job = None
        try:
            self.unbind("<Return>")
            self.unbind("<Escape>")
        except Exception:
            pass

        if self.mouse_listener:
            try:
                self.mouse_listener.stop()
            except Exception:
                pass
            self.mouse_listener = None
        if self.keyboard_listener:
            try:
                self.keyboard_listener.stop()
            except Exception:
                pass
            self.keyboard_listener = None

    def _on_mouse_move(self, x, y):
        self.current_x = x
        self.current_y = y
        # Update UI in main thread
        try:
            self.after(0, self._update_coordinates)
        except Exception:
            pass

    def _update_coordinates(self):
        try:
            self._canvas.itemconfigure(self._x_value_item, text=str(self.current_x))
            self._canvas.itemconfigure(self._y_value_item, text=str(self.current_y))
        except Exception:
            pass

    def _on_key_press(self, key):
        if self._pynput is None:
            return
        _, keyboard = self._pynput
        if key == keyboard.Key.enter and self.is_calibrating:
            self._save_coordinates()
        elif key == keyboard.Key.esc and self.is_calibrating:
            self._stop_calibration()

    def _save_coordinates(self):
        c = self._theme
        button_name = self.selected_button.get()
        self.config_manager.save_coordinate(button_name, self.current_x, self.current_y)
        self._stop_calibration()
        self._set_instruction(f"Saved {button_name}: ({self.current_x}, {self.current_y})", c["ok"])

    def _test_saved_click(self):
        c = self._theme
        button_name = self.test_button_var.get()
        coords = self.config_manager.get_all_coordinates()
        coord = coords.get(button_name)
        if not isinstance(coord, dict) or "x" not in coord or "y" not in coord:
            self._set_test_status(f"No saved point for '{button_name}'.", c["warn"])
            return

        x, y = int(coord["x"]), int(coord["y"])

        try:
            backend = self.config_manager.get_input_backend()
            screen_bounds = self.config_manager.get_screen_bounds()
            input_controller = create_input_controller(backend)
            input_controller.configure_screen_bounds(screen_bounds)
            input_controller.move_abs(x, y)
            input_controller.left_click(1)
            self._set_test_status(f"Test click: {button_name} ({x}, {y})", c["ok"])
        except InputControllerError as e:
            self._set_test_status(f"Test failed: {e}", c["error"])
        except Exception as e:
            self._set_test_status(f"Test failed: {e}", c["error"])

    def _show_saved_buttons(self):
        SavedButtonsWindow(self, self.config_manager)

    def destroy(self):
        callback = getattr(self, "_on_close_callback", None)
        try:
            self._stop_calibration()
            super().destroy()
        finally:
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass


class SavedButtonsWindow(tk.Toplevel):
    """Window showing all saved button coordinates"""

    def __init__(self, parent, config_manager):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self.config_manager = config_manager
        self.title("Saved Buttons")
        self.geometry(f"{self._s(380)}x{self._s(500)}")
        self.resizable(False, False)
        self.configure(bg="#2b2b2b")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self._setup_ui()
        _apply_submenu_theme(self)

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _setup_ui(self):
        # Main frame
        main_frame = tk.Frame(self, bg="#2b2b2b", padx=20, pady=20)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # Title
        title = tk.Label(main_frame, text="Calibrated Buttons", bg="#2b2b2b", fg="white",
                        font=("Segoe UI", 12, "bold"))
        title.pack(pady=(0, 15))

        # Scrollable list frame
        list_frame = tk.Frame(main_frame, bg="#3b3b3b")
        list_frame.pack(fill=tk.BOTH, expand=True)

        # Canvas with scrollbar
        canvas = tk.Canvas(list_frame, bg="#3b3b3b", highlightthickness=0)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg="#3b3b3b")

        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        # Get saved coordinates
        coords = self.config_manager.get_all_coordinates()

        if not coords:
            no_data = tk.Label(scrollable_frame, text="No buttons calibrated yet",
                              bg="#3b3b3b", fg="#aaaaaa", font=("Segoe UI", 10))
            no_data.pack(pady=20)
        else:
            for button_name in sorted(coords.keys()):
                coord = coords[button_name]
                item_frame = tk.Frame(scrollable_frame, bg="#3b3b3b", padx=10, pady=8)
                item_frame.pack(fill=tk.X)

                # Button name
                name_label = tk.Label(item_frame, text=button_name, bg="#3b3b3b", fg="white",
                                     font=("Segoe UI", 10, "bold"), anchor="w", width=15)
                name_label.pack(side=tk.LEFT)

                # Coordinates
                if isinstance(coord, dict):
                    coord_text = f"({coord.get('x', 0)}, {coord.get('y', 0)})"
                else:
                    coord_text = str(coord)
                coord_label = tk.Label(item_frame, text=coord_text, bg="#3b3b3b", fg="#00ff00",
                                       font=("Consolas", 10), anchor="e")
                coord_label.pack(side=tk.RIGHT)

                # Separator
                sep = tk.Frame(scrollable_frame, bg="#4a4a4a", height=1)
                sep.pack(fill=tk.X, padx=5)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        back_btn = ttk.Button(
            main_frame,
            text="Back",
            command=self.destroy,
        )
        back_btn.pack(pady=(10, 0))

        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        canvas.bind_all("<MouseWheel>", _on_mousewheel)

        back_btn = ttk.Button(
            main_frame,
            text="Back",
            command=self.destroy,
        )
        back_btn.pack(pady=(10, 0))


class ConfigManager:
    """Manages loading and saving of calibration configuration"""

    def __init__(self, config_path: str | None = None):
        if config_path:
            self.config_path = config_path if os.path.isabs(config_path) else _app_path(config_path)
        else:
            self.config_path = str(runtime_file("config", "calibration_config.json"))
        self.config = self._load_config()

    def _detect_player_log_path(self) -> str:
        candidates: list[str] = []
        home = os.path.expanduser("~")

        if os.name == "nt":
            windows_roots: list[str] = []
            user_profile = os.environ.get("USERPROFILE", "")
            if user_profile:
                windows_roots.append(user_profile)
            if home and home not in windows_roots:
                windows_roots.append(home)
            local_app_data = os.environ.get("LOCALAPPDATA", "")
            if local_app_data:
                app_data_root = os.path.abspath(os.path.join(local_app_data, os.pardir))
                user_root = os.path.abspath(os.path.join(app_data_root, os.pardir))
                if user_root and user_root not in windows_roots:
                    windows_roots.append(user_root)

            for base in windows_roots:
                full = os.path.join(
                    base,
                    "AppData",
                    "LocalLow",
                    "Wizards Of The Coast",
                    "MTGA",
                    "Player.log",
                )
                if os.path.isfile(full):
                    candidates.append(full)

        if sys.platform == "darwin":
            mac_candidates = [
                os.path.join(home, "Library", "Logs", "Wizards Of The Coast", "MTGA", "Player.log"),
                os.path.join(home, "Library", "Logs", "Wizards Of The Coast", "MTGA", "Player-prev.log"),
            ]
            for full in mac_candidates:
                if os.path.isfile(full):
                    candidates.append(full)

        steam_bases = [
            os.path.join(home, ".local", "share", "Steam"),
            os.path.join(home, ".steam", "steam"),
            os.path.join(home, ".steam", "root"),
            os.path.join(home, ".var", "app", "com.valvesoftware.Steam", ".local", "share", "Steam"),
        ]

        for base in steam_bases:
            compat = os.path.join(base, "steamapps", "compatdata")
            if not os.path.isdir(compat):
                continue
            for root, _dirs, files in os.walk(compat):
                if "Player.log" not in files:
                    continue
                full = os.path.join(root, "Player.log")
                if "Wizards Of The Coast/MTGA" in full:
                    candidates.append(full)

        # Linux fallback: accept any path ending in Wizards Of The Coast/MTGA/Player.log.
        if os.name != "nt":
            skip_dir_names = {
                ".cache",
                ".cargo",
                ".npm",
                ".gradle",
                "node_modules",
                ".git",
                "venv",
                ".venv",
                "Trash",
            }
            try:
                for root, dirs, files in os.walk(home, topdown=True):
                    dirs[:] = [d for d in dirs if d not in skip_dir_names]
                    if "Player.log" not in files:
                        continue
                    norm_root = root.replace("\\", "/")
                    if norm_root.endswith("/Wizards Of The Coast/MTGA"):
                        candidates.append(os.path.join(root, "Player.log"))
            except Exception:
                pass

        if not candidates:
            return ""

        candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return candidates[0]

    def _load_config(self):
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    loaded = json.load(f)
                had_managed_accounts = bool(loaded.get("managed_accounts"))
                config = self._ensure_defaults(loaded)
                if had_managed_accounts and not config.get("managed_accounts"):
                    try:
                        with open(self.config_path, "w") as f:
                            json.dump(config, f, indent=4)
                    except Exception:
                        pass
                return config
            except (json.JSONDecodeError, IOError):
                pass
        # First run (or unreadable file): persist defaults so Controller-side
        # loaders also see a complete 1920-relative calibration out of the box.
        config = self._default_config()
        try:
            os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
            with open(self.config_path, "w") as f:
                json.dump(config, f, indent=4)
        except (IOError, OSError):
            pass
        return config

    def _default_config(self):
        detected_log = self._detect_player_log_path()
        return {
            "log_path": detected_log or _default_player_log_path(),
            "screen_bounds": [[0, 0], [1920, 1080]],
            "input_backend": "auto",
            "ui_windows_topmost": True,
            "ui_scale_percent": 50,
            "first_run_prereq_ack": False,
            "first_run_prereq_ack_version": 1,
            "game_mode": "historic",
            # User-picked MTGA_Data/Downloads/Raw folder, used when the bot can't
            # auto-detect a standard Steam/Wizards install location. Empty means
            # "not set yet / rely on auto-detect".
            "mtga_data_dir": "",
            # Master on/off for account switching, toggled from the main UI.
            # Independent of the account data and of the time/quest thresholds, so
            # switching can be paused without deleting accounts or zeroing the
            # thresholds. Default True preserves prior behavior (switching driven
            # by the thresholds below).
            "account_switch_enabled": True,
            "account_switch_minutes": 0,
            # Account-switch trigger: "time" (every N minutes) or "quests"
            # (when main-quest completions and daily wins reach the thresholds).
            # The two modes are mutually exclusive.
            "account_switch_mode": "time",
            "account_switch_main_quests": 0,   # 0-3 main quests to complete
            # How that number is read: "leave" keeps at most `3 - main_quests`
            # quests open (the original rule); "complete" completes
            # `account_switch_quests_to_complete` quests per account per day.
            "account_switch_quest_target": "leave",
            "account_switch_daily_wins": 0,    # 0-15 daily wins to reach
            # Arena resets at a fixed 09:00 UTC, not at local midnight: 10pm in
            # Auckland during NZDT, 4am in New York. The day's quest and win
            # counters roll over then, for every player at the same instant.
            "daily_reset_utc_hour": 9,
            "account_switch_750_only": False,
            # Opt-in: power the PC off once every configured account has hit
            # those two thresholds and the round ends by itself. Off by default
            # -- an unattended shutdown is the one action the user cannot undo
            # from the UI, so it only ever happens because they asked for it.
            # Quests mode only; time mode never completes a round.
            "shutdown_pc_when_round_complete": False,
            "max_play_hours": DEFAULT_MAX_PLAY_HOURS,
            # Recovery policy. Enabled by default: it concedes only when Arena
            # has left a locally-owned decision context unchanged for 30 seconds.
            "auto_concede_stalled_matches": True,
            "match_timeout_minutes": 10,
            # Forge's rules engine and AI choose the plays (ForgeEngine/).
            # Default enabled when Forge is installed on disk.
            "forge_engine_enabled": True,
            "free_forge": False,
            "preferred_starter_deck": "",
            "preferred_historic_deck": "",
            "only_grind_preferred_deck": False,
            # How much of the game shows through the game overlay's background, in %.
            "game_overlay_bg_transparency": 25,
            # Estimated gold credited per match won in the "Current Session"
            # per-account gold list (the real reward is not in the log). 0 = only
            # count completed-quest gold, no per-win estimate.
            "gold_per_win": 25,
            "managed_accounts": [],
            "account_cycle_index": 0,
            "account_play_order": [],
            # Defaults below mirror Controller.py internal fallbacks
            # (1920-relative to the MTGA window). Keep them in sync there.
            "click_targets": {
                "keep_hand": {"x": 1101, "y": 870},
                "queue_button": {"x": 1699, "y": 996},
                "next": {"x": 1755, "y": 944},
                "concede": {"x": 962, "y": 631},
                "attack_all": {"x": 1755, "y": 944},
                "opponent_avatar": {"x": 1286, "y": 216},
                "assign_damage_done": {"x": 1280, "y": 720},
                "mulligan_centre": {"x": 835, "y": 562},
                "library": {"x": 556, "y": 578},
                "mulligan_done": {"x": 956, "y": 868},
                # Hand row only, not the full window width -- see the note at
                # Controller.hand_scan_p1 for why the edges are dangerous.
                "hand_scan_points": {
                    "p1": {"x": 220, "y": 1050},
                    "p2": {"x": 1700, "y": 1050}
                }
            }
        }

    def _sanitize_managed_accounts_storage(self, config: dict) -> bool:
        if not isinstance(config, dict):
            return False
        current = config.get("managed_accounts", [])
        if current == []:
            return False
        config["managed_accounts"] = []
        return True

    def _ensure_defaults(self, config):
        defaults = self._default_config()

        def _merge(target, source):
            for key, value in source.items():
                if key not in target:
                    target[key] = value
                elif isinstance(value, dict) and isinstance(target.get(key), dict):
                    _merge(target[key], value)

        _merge(config, defaults)
        # Auto-heal stale log paths (e.g., copied config from another OS/user profile).
        detected_log = self._detect_player_log_path()
        current_log = str(config.get("log_path", "") or "").strip()
        if detected_log and (not current_log or not os.path.isfile(current_log)):
            config["log_path"] = detected_log
        # Remove deprecated click targets if present
        try:
            click_targets = config.get("click_targets", {})
            if isinstance(click_targets, dict) and "options_btn" in click_targets:
                click_targets.pop("options_btn", None)
            if isinstance(click_targets, dict) and "log_in_btn" in click_targets:
                click_targets.pop("log_in_btn", None)
        except Exception:
            pass
        self._sanitize_managed_accounts_storage(config)
        return config

    def _save_config(self):
        with open(self.config_path, "w") as f:
            json.dump(self.config, f, indent=4)

    def save_coordinate(self, button_name, x, y):
        if button_name in ["hand_scan_p1", "hand_scan_p2"]:
            # Handle hand scan points specially
            if "hand_scan_points" not in self.config["click_targets"]:
                self.config["click_targets"]["hand_scan_points"] = {}
            key = "p1" if button_name == "hand_scan_p1" else "p2"
            self.config["click_targets"]["hand_scan_points"][key] = {"x": x, "y": y}
        else:
            self.config["click_targets"][button_name] = {"x": x, "y": y}
        self._save_config()

    def get_all_coordinates(self):
        coords = {}
        for key, value in self.config.get("click_targets", {}).items():
            if key == "hand_scan_points":
                if "p1" in value:
                    coords["hand_scan_p1"] = value["p1"]
                if "p2" in value:
                    coords["hand_scan_p2"] = value["p2"]
            else:
                coords[key] = value
        return coords

    def get_click_targets(self):
        return self.config.get("click_targets", {})

    def get_log_path(self):
        return self.config.get("log_path", "")

    def set_log_path(self, path: str):
        value = str(path or "").strip()
        if not value:
            return
        self.config["log_path"] = os.path.abspath(value)
        self._save_config()

    def detect_player_log_path(self) -> str:
        return self._detect_player_log_path()

    def get_mtga_data_dir(self) -> str:
        return str(self.config.get("mtga_data_dir", "") or "")

    def set_mtga_data_dir(self, path: str) -> None:
        value = str(path or "").strip()
        if not value:
            return
        self.config["mtga_data_dir"] = os.path.abspath(value)
        self._save_config()

    def get_screen_bounds(self):
        bounds = self.config.get("screen_bounds", [[0, 0], [1920, 1080]])
        return tuple(tuple(b) for b in bounds)

    def get_input_backend(self):
        return self.config.get("input_backend", "auto")

    def set_input_backend(self, backend: str):
        self.config["input_backend"] = backend
        self._save_config()

    def get_game_mode(self) -> str:
        mode = str(self.config.get("game_mode", "historic") or "historic").strip().lower()
        return mode if mode in ("historic", "starter") else "historic"

    def set_game_mode(self, mode: str) -> None:
        value = str(mode or "").strip().lower()
        if value not in ("historic", "starter"):
            return
        self.config["game_mode"] = value
        self._save_config()

    def get_account_switch_enabled(self) -> bool:
        return bool(self.config.get("account_switch_enabled", True))

    def set_account_switch_enabled(self, enabled: bool) -> None:
        self.config["account_switch_enabled"] = bool(enabled)
        self._save_config()

    def get_account_switch_minutes(self) -> int:
        try:
            return int(self.config.get("account_switch_minutes", 0))
        except (TypeError, ValueError):
            return 0

    def get_ui_windows_topmost(self) -> bool:
        return bool(self.config.get("ui_windows_topmost", True))

    def set_ui_windows_topmost(self, enabled: bool) -> None:
        self.config["ui_windows_topmost"] = bool(enabled)
        self._save_config()

    def get_ui_scale_percent(self) -> int:
        try:
            value = int(self.config.get("ui_scale_percent", 50))
        except (TypeError, ValueError):
            value = 50
        return max(50, min(120, value))

    def set_ui_scale_percent(self, percent: int) -> None:
        try:
            value = int(percent)
        except (TypeError, ValueError):
            return
        self.config["ui_scale_percent"] = max(50, min(120, value))
        self._save_config()

    def get_first_run_prereq_ack(self) -> bool:
        return bool(self.config.get("first_run_prereq_ack", False))

    def set_first_run_prereq_ack(self, acknowledged: bool, version: int = 1) -> None:
        self.config["first_run_prereq_ack"] = bool(acknowledged)
        self.config["first_run_prereq_ack_version"] = int(version)
        self._save_config()

    def set_account_switch_minutes(self, minutes: int) -> None:
        try:
            minutes_i = int(minutes)
        except (TypeError, ValueError):
            return
        if minutes_i < 0:
            minutes_i = 0
        self.config["account_switch_minutes"] = minutes_i
        self._save_config()

    def get_account_switch_mode(self) -> str:
        mode = str(self.config.get("account_switch_mode", "time")).strip().lower()
        return mode if mode in ("time", "quests") else "time"

    def set_account_switch_mode(self, mode: str) -> None:
        mode_s = str(mode).strip().lower()
        if mode_s not in ("time", "quests"):
            mode_s = "time"
        self.config["account_switch_mode"] = mode_s
        self._save_config()

    def get_account_switch_main_quests(self) -> int:
        try:
            value = int(self.config.get("account_switch_main_quests", 0))
        except (TypeError, ValueError):
            value = 0
        return max(0, min(3, value))

    def set_account_switch_main_quests(self, count: int) -> None:
        try:
            value = int(count)
        except (TypeError, ValueError):
            return
        self.config["account_switch_main_quests"] = max(0, min(3, value))
        self._save_config()

    def get_account_switch_quest_target(self) -> str:
        """How the quest target is measured: "leave" (open slots) or "complete"."""
        target = str(self.config.get("account_switch_quest_target", "leave")).strip().lower()
        return target if target in ("leave", "complete") else "leave"

    def set_account_switch_quest_target(self, target: str) -> None:
        target_s = str(target).strip().lower()
        if target_s not in ("leave", "complete"):
            target_s = "leave"
        self.config["account_switch_quest_target"] = target_s
        self._save_config()

    def get_account_switch_quests_to_complete(self) -> int:
        """Quests to complete per account per day in "complete" mode.

        Defaults to the legacy main-quests number, so switching an existing
        install over to the new mode starts from the value it already had.
        """
        default = self.get_account_switch_main_quests()
        try:
            value = int(self.config.get("account_switch_quests_to_complete", default))
        except (TypeError, ValueError):
            value = default
        return max(0, min(3, value))

    def set_account_switch_quests_to_complete(self, count: int) -> None:
        try:
            value = int(count)
        except (TypeError, ValueError):
            return
        self.config["account_switch_quests_to_complete"] = max(0, min(3, value))
        self._save_config()

    def get_account_switch_quests_to_leave(self) -> int:
        """Quests that may stay open per account in "leave" mode (0-3).

        Derived from the legacy main-quests field so the two names can never
        disagree: "leave 2" is the old "complete 1" (3 - 1).
        """
        return max(0, min(3, 3 - self.get_account_switch_main_quests()))

    def set_account_switch_quests_to_leave(self, count: int) -> None:
        try:
            value = int(count)
        except (TypeError, ValueError):
            return
        self.set_account_switch_main_quests(3 - max(0, min(3, value)))

    def get_account_switch_daily_wins(self) -> int:
        try:
            value = int(self.config.get("account_switch_daily_wins", 0))
        except (TypeError, ValueError):
            value = 0
        return max(0, min(15, value))

    def get_account_switch_750_only(self) -> bool:
        return self.config.get("account_switch_750_only") is True

    def set_account_switch_750_only(self, enabled: bool) -> None:
        self.config["account_switch_750_only"] = bool(enabled)
        self._save_config()

    def get_daily_reset_utc_hour(self) -> int:
        """UTC hour of Arena's daily reset (default 9): the day-counter boundary."""
        try:
            value = int(self.config.get("daily_reset_utc_hour", 9))
        except (TypeError, ValueError):
            value = 9
        return max(0, min(23, value))

    def set_daily_reset_utc_hour(self, hour: int) -> None:
        try:
            value = int(hour)
        except (TypeError, ValueError):
            return
        value = max(0, min(23, value))
        if self.config.get("daily_reset_utc_hour") == value:
            return
        self.config["daily_reset_utc_hour"] = value
        self._save_config()

    def set_account_switch_daily_wins(self, count: int) -> None:
        try:
            value = int(count)
        except (TypeError, ValueError):
            return
        self.config["account_switch_daily_wins"] = max(0, min(15, value))
        self._save_config()

    def get_shutdown_pc_when_round_complete(self) -> bool:
        # Anything other than a stored True reads as off. A corrupt or
        # hand-edited value must never be the reason a machine powers down.
        return self.config.get("shutdown_pc_when_round_complete") is True

    def get_max_play_hours(self) -> float:
        try:
            return parse_max_play_hours(self.config.get("max_play_hours", DEFAULT_MAX_PLAY_HOURS))
        except ValueError:
            return 0.0

    def set_max_play_hours(self, hours) -> None:
        value = parse_max_play_hours(hours)
        previous = self.config.get("max_play_hours", DEFAULT_MAX_PLAY_HOURS)
        self.config["max_play_hours"] = value
        try:
            self._save_config()
        except Exception:
            self.config["max_play_hours"] = previous
            raise

    def set_shutdown_pc_when_round_complete(self, enabled: bool) -> None:
        self.config["shutdown_pc_when_round_complete"] = bool(enabled)
        self._save_config()

    def get_match_timeout_minutes(self) -> int:
        return normalize_match_timeout(self.config.get("match_timeout_minutes"))

    def set_match_timeout_minutes(self, minutes: int) -> None:
        previous = self.config.get("match_timeout_minutes", 10)
        self.config["match_timeout_minutes"] = normalize_match_timeout(minutes)
        try:
            self._save_config()
        except Exception:
            self.config["match_timeout_minutes"] = previous
            raise

    def get_auto_concede_stalled_matches(self) -> bool:
        return self.config.get("auto_concede_stalled_matches") is True

    def set_auto_concede_stalled_matches(self, enabled: bool) -> None:
        self.config["auto_concede_stalled_matches"] = bool(enabled)
        self._save_config()

    def get_preferred_starter_deck(self) -> str:
        return str(self.config.get("preferred_starter_deck", "") or "").strip()

    def set_preferred_starter_deck(self, deck: str) -> None:
        self.config["preferred_starter_deck"] = str(deck or "").strip()
        self._save_config()

    def get_preferred_historic_deck(self) -> str:
        return str(self.config.get("preferred_historic_deck", "") or "").strip()

    def set_preferred_historic_deck(self, deck: str) -> None:
        self.config["preferred_historic_deck"] = str(deck or "").strip()
        self._save_config()

    def get_only_grind_preferred_deck(self) -> bool:
        return bool(self.config.get("only_grind_preferred_deck", False))

    def set_only_grind_preferred_deck(self, enabled: bool) -> None:
        self.config["only_grind_preferred_deck"] = bool(enabled)
        self._save_config()

    def get_game_overlay_bg_transparency(self) -> int:
        """Percent (0-100) of the game that shows through the overlay's background."""
        try:
            return max(0, min(100, int(self.config.get("game_overlay_bg_transparency", 25))))
        except (TypeError, ValueError):
            return 25

    def set_game_overlay_bg_transparency(self, percent: int) -> None:
        try:
            value = int(percent)
        except (TypeError, ValueError):
            return
        value = max(0, min(100, value))
        if self.config.get("game_overlay_bg_transparency") == value:
            return
        self.config["game_overlay_bg_transparency"] = value
        self._save_config()

    def get_forge_engine_enabled(self) -> bool:
        if "forge_engine_enabled" not in self.config:
            try:
                from ForgeEngine import paths
                return paths.installed()
            except Exception:
                return False
        return self.config.get("forge_engine_enabled") is True

    # Settings -> Data Logging. Two independent datasets, off by default. The
    # original single flag is still honoured as a fallback so an install that had
    # logging on keeps logging both after the update.
    def _data_logging_flag(self, key: str) -> bool:
        if key in self.config:
            return self.config.get(key) is True
        return self.config.get("data_logging_enabled") is True

    def get_data_logging_matches_enabled(self) -> bool:
        return self._data_logging_flag("data_logging_matches_enabled")

    def set_data_logging_matches_enabled(self, enabled: bool) -> None:
        self.config["data_logging_matches_enabled"] = bool(enabled)
        self._save_config()

    def get_data_logging_safety_enabled(self) -> bool:
        return self._data_logging_flag("data_logging_safety_enabled")

    def set_data_logging_safety_enabled(self, enabled: bool) -> None:
        self.config["data_logging_safety_enabled"] = bool(enabled)
        self._save_config()

    def get_data_logging_enabled(self) -> bool:
        return (self.get_data_logging_matches_enabled()
                or self.get_data_logging_safety_enabled())

    # Opt-in sharing of starter deck results with the website. Its own flag,
    # off by default, with no fallback to the data logging flags above: local
    # logging never sends anything, and sharing does not need local logging.
    def get_stats_sharing_enabled(self) -> bool:
        return self.config.get("stats_sharing_enabled") is True

    def set_stats_sharing_enabled(self, enabled: bool) -> None:
        previous = self.get_stats_sharing_enabled()
        self.config["stats_sharing_enabled"] = bool(enabled)
        try:
            self._save_config()
        except Exception:
            # The uploaders read the file: keep memory on what is still saved.
            self.config["stats_sharing_enabled"] = previous
            raise

    def set_forge_engine_enabled(self, enabled: bool) -> None:
        self.config["forge_engine_enabled"] = bool(enabled)
        self._save_config()

    def get_free_forge_enabled(self) -> bool:
        if "free_forge" in self.config:
            return bool(self.config["free_forge"])
        try:
            from notifications import NotificationManager
            return bool(NotificationManager.get_instance().get_config().get("free_forge", False))
        except Exception:
            return False

    def set_free_forge_enabled(self, enabled: bool) -> None:
        self.config["free_forge"] = bool(enabled)
        self._save_config()
        try:
            from notifications import NotificationManager
            NotificationManager.get_instance().save_config({"free_forge": bool(enabled)})
        except Exception:
            pass
        os.environ["MTGA_FORGE_FREE"] = "on" if enabled else "off"

    def get_gold_per_win(self) -> int:
        try:
            return max(0, int(self.config.get("gold_per_win", 25)))
        except (TypeError, ValueError):
            return 25

    def set_gold_per_win(self, gold: int) -> None:
        try:
            value = int(gold)
        except (TypeError, ValueError):
            return
        self.config["gold_per_win"] = max(0, value)
        self._save_config()

    def _repo_root(self) -> str:
        return _app_root_dir()

    def _accounts_root(self) -> str:
        root = os.path.join(self._repo_root(), "Accounts")
        os.makedirs(root, exist_ok=True)
        return root

    def _account_scan_dirs(self) -> list[str]:
        dirs = [self._accounts_root(), self._repo_root()]
        cleaned = []
        seen = set()
        for path in dirs:
            full = os.path.abspath(path)
            key = full.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(full)
        return cleaned

    def _sanitize_folder_name(self, name: str) -> str:
        cleaned = []
        for ch in (name or "").strip():
            if ch.isalnum() or ch in ("_", "-"):
                cleaned.append(ch)
            elif ch == " ":
                cleaned.append(" ")
            else:
                cleaned.append("_")
        candidate = "".join(cleaned).strip("._-")
        return candidate or "account"

    def _next_unique_folder_name(self, desired: str, used: set[str]) -> str:
        if desired not in used:
            return desired
        i = 2
        while True:
            trial = f"{desired}_{i}"
            if trial not in used:
                return trial
            i += 1

    def _load_managed_accounts_from_dirs(self) -> list[dict]:
        accounts = []
        seen_folders = set()
        try:
            for base_dir in self._account_scan_dirs():
                if not os.path.isdir(base_dir):
                    continue
                for entry in os.listdir(base_dir):
                    full = os.path.join(base_dir, entry)
                    if not os.path.isdir(full):
                        continue
                    entry_key = entry.casefold()
                    if entry_key in seen_folders:
                        continue
                    creds_path = os.path.join(full, "credentials.json")
                    if not os.path.isfile(creds_path):
                        continue
                    try:
                        with open(creds_path, "r", encoding="utf-8") as f:
                            payload = json.load(f)
                    except Exception:
                        continue
                    if not isinstance(payload, dict) or not payload:
                        continue
                    account_name = str(next(iter(payload.keys()))).strip()
                    details = payload.get(account_name, {})
                    if not isinstance(details, dict):
                        continue
                    email = str(details.get("email", "")).strip()
                    pw = str(details.get("pw", "")).strip()
                    screen_name = str(details.get("screen_name", "")).strip()
                    if not account_name or not email or not pw:
                        continue
                    accounts.append(
                        {
                            "name": account_name,
                            "screen_name": screen_name,
                            "email": email,
                            "pw": pw,
                            "folder": entry,
                        }
                    )
                    seen_folders.add(entry_key)
        except Exception:
            return []
        accounts.sort(key=lambda item: str(item.get("name", "")).casefold())
        return accounts[:10]

    def apply_account_renames(self, renames: dict[str, str]) -> None:
        """Follow a rename ({old name: new name}) through the settings that
        reference accounts by name. Matching is case-insensitive, as everywhere
        else accounts are compared by name.

        Must run BEFORE save_managed_accounts writes the new names: that method
        filters the play order against the names it just saved, so an order still
        spelled the old way would be silently emptied instead of carried over."""
        if not renames:
            return
        try:
            lookup = {str(k).strip().casefold(): str(v) for k, v in renames.items()}
            order = self.get_account_play_order()
            new_order = [lookup.get(str(x).strip().casefold(), str(x)) for x in order]
            pinned = self.get_manual_current_account()
            new_pin = lookup.get(pinned.casefold(), pinned) if pinned else pinned
            if new_order != order or new_pin != pinned:
                self.config["account_play_order"] = new_order
                self.config["manual_current_account"] = new_pin
                self._save_config()
        except Exception:
            pass

    def _remove_account_credentials(self, folder: str) -> None:
        folder_name = str(folder or "").strip()
        if not folder_name:
            return
        for base_dir in self._account_scan_dirs():
            creds_path = os.path.join(base_dir, folder_name, "credentials.json")
            try:
                if os.path.isfile(creds_path):
                    os.remove(creds_path)
            except Exception:
                continue

    def get_managed_accounts(self) -> list[dict]:
        return self._load_managed_accounts_from_dirs()

    @staticmethod
    def _account_name_aliases(accounts: list[dict]) -> dict[str, str]:
        """{casefolded name or Arena name -> the account's credentials name}.

        The play order is stored -- and resolved by the controller -- under the
        credentials name, but Manage Accounts shows the Arena name, which for a
        row saved before the two were merged is a different string. Accepting
        both spellings is what keeps an order the user picked from the dialog's
        dropdowns from being filtered out into an empty list."""
        aliases = {}
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            name = str(acc.get("name", "")).strip()
            if not name:
                continue
            screen = str(acc.get("screen_name", "")).strip()
            if screen:
                aliases.setdefault(screen.casefold(), name)
        # Second pass so a credentials name always wins over another row's Arena
        # name if the two happen to collide.
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            name = str(acc.get("name", "")).strip()
            if name:
                aliases[name.casefold()] = name
        return aliases

    def save_managed_accounts(self, accounts: list[dict]) -> list[dict]:
        if not isinstance(accounts, list):
            return self.get_managed_accounts()
        normalized = []
        seen_names = set()
        # In-game aliases must be unique too: the alias is the ONLY identity the
        # Player.log exposes, so two accounts sharing one alias would resolve to
        # the same row and silently misattribute rotation + farmed gold.
        seen_aliases = set()
        identities = []
        for item in accounts[:10]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            alias = str(item.get("screen_name", "")).strip()
            if name:
                identities.append((name.casefold(), alias.casefold() if alias else ""))
        for index, (name_key, alias_key) in enumerate(identities):
            for other_index, (other_name, other_alias) in enumerate(identities):
                if index != other_index and (
                    (alias_key and alias_key == other_name)
                    or (other_alias and name_key == other_alias)
                ):
                    raise ValueError("Account names and Arena screen names must be unique across accounts.")
        base_groups: dict[str, list[str]] = {}
        for item in accounts[:10]:
            if not isinstance(item, dict):
                continue
            arena_name = str(item.get("screen_name") or item.get("name") or "").strip()
            if not arena_name:
                continue
            base_groups.setdefault(
                arena_name.split("#", 1)[0].strip().casefold(), []
            ).append(arena_name)
        for same_base_names in base_groups.values():
            if len(same_base_names) > 1 and any(
                re.fullmatch(r".+#[0-9]+", arena_name) is None
                for arena_name in same_base_names
            ):
                raise ValueError(
                    "Accounts sharing an Arena name must each include their full "
                    "#digits discriminator."
                )
        existing_accounts = self.get_managed_accounts()
        existing_by_name = {
            str(acc.get("name", "")).casefold(): str(acc.get("folder", "")).strip()
            for acc in existing_accounts
            if isinstance(acc, dict) and str(acc.get("name", "")).strip()
        }
        used_folders = {str(acc.get("folder", "")).strip() for acc in existing_accounts}
        used_folders = {name for name in used_folders if name}

        for item in accounts[:10]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            screen_name = str(item.get("screen_name", "")).strip()
            email = str(item.get("email", "")).strip()
            pw = str(item.get("pw", "")).strip()
            if not name:
                continue
            if not email or not pw:
                continue
            key = name.casefold()
            if key in seen_names:
                continue
            alias_key = screen_name.casefold()
            if alias_key and alias_key in seen_aliases:
                continue
            seen_names.add(key)
            if alias_key:
                seen_aliases.add(alias_key)

            folder = str(item.get("folder", "")).strip()
            if not folder:
                folder = existing_by_name.get(key, "")
            if not folder:
                desired = self._sanitize_folder_name(name)
                folder = self._next_unique_folder_name(desired, used_folders)
            used_folders.add(folder)

            folder_path = os.path.join(self._accounts_root(), folder)
            os.makedirs(folder_path, exist_ok=True)
            creds_path = os.path.join(folder_path, "credentials.json")
            details = {"email": email, "pw": pw}
            if screen_name:
                details["screen_name"] = screen_name
            with open(creds_path, "w", encoding="utf-8") as f:
                json.dump({name: details}, f, indent=2)

            normalized.append({
                "name": name,
                "screen_name": screen_name,
                "email": email,
                "pw": pw,
                "folder": folder,
            })

        active_folders = {str(acc.get("folder", "")).strip() for acc in normalized if str(acc.get("folder", "")).strip()}
        for existing in existing_accounts:
            folder = str(existing.get("folder", "")).strip()
            if not folder or folder in active_folders:
                continue
            self._remove_account_credentials(folder)

        self.config["managed_accounts"] = []
        valid = {acc["name"].casefold() for acc in normalized}
        aliases = self._account_name_aliases(normalized)
        order = []
        for x in self.get_account_play_order():
            canonical = aliases.get(str(x).strip().casefold())
            if canonical and canonical.casefold() not in {o.casefold() for o in order}:
                order.append(canonical)
        self.config["account_play_order"] = order
        # Drop a manual current-account pin whose account was renamed or deleted.
        # A stale pin is worse than none: _run_bot seeds it into the controller,
        # which then pins a non-existent identity and permanently suppresses the
        # log-based auto-detection, so rotation starts from the wrong account.
        pinned = self.get_manual_current_account()
        if pinned and pinned.casefold() not in valid:
            self.config["manual_current_account"] = ""
        if len(normalized) <= 1:
            self.config["account_cycle_index"] = 0
        elif self.get_account_cycle_index() >= len(normalized):
            self.config["account_cycle_index"] = 0
        self._save_config()
        return normalized

    def get_account_cycle_index(self) -> int:
        try:
            return int(self.config.get("account_cycle_index", 0))
        except (TypeError, ValueError):
            return 0

    def set_account_cycle_index(self, index: int) -> None:
        try:
            index_i = int(index)
        except (TypeError, ValueError):
            return
        if index_i < 0:
            index_i = 0
        self.config["account_cycle_index"] = index_i
        self._save_config()

    def get_manual_current_account(self) -> str:
        """Config label of the account the user says is logged in RIGHT NOW, or ""
        for auto-detect. Used to pin identity when the log latch can't follow a
        manual MTGA account change."""
        return str(self.config.get("manual_current_account", "") or "").strip()

    def set_manual_current_account(self, label: str) -> None:
        self.config["manual_current_account"] = str(label or "").strip()
        self._save_config()

    def get_account_play_order(self) -> list[str]:
        order = self.config.get("account_play_order", [])
        if isinstance(order, list):
            return [str(item) for item in order if item]
        return []

    def set_account_play_order(self, order: list[str]) -> None:
        if not isinstance(order, list):
            return
        aliases = self._account_name_aliases(self.get_managed_accounts())
        cleaned = []
        seen = set()
        for item in order:
            # Store the credentials name even when the dialog handed us the Arena
            # one: that is the identity the controller resolves the order against.
            canonical = aliases.get(str(item).strip().casefold())
            if not canonical:
                continue
            key = canonical.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(canonical)
        self.config["account_play_order"] = cleaned
        self._save_config()


class MTGBotUI(tk.Tk):
    """Main application window"""

    # Logical (unscaled) size of the main window. The height has to cover the
    # button stack, the status/queue/account info panel, the three daily-quest
    # rows and the footer without clipping.
    _MAIN_BASE_W = 460
    # 1201, not 1140: the Account Manager added a seventh button to the stack,
    # which needs its skin height (48) plus the button gap (13).
    _MAIN_BASE_H = 1201
    # Extra room reserved at the bottom for the global topmost toggle.
    _MAIN_EXTRA_H = 134
    # Screen height the window cannot use: its own y origin plus a taskbar and
    # title-bar allowance. Keeps the footer above the screen edge.
    _MAIN_SCREEN_RESERVE = 80

    def __init__(self):
        super().__init__()

        self._controller_lock = threading.RLock()
        # Arena restarts the bot carried out on its own (monotonic times), for
        # the budget in _accept_arena_restart.
        self._arena_restart_times = []
        self._arena_restart_lock = threading.Lock()
        # Set while a restart owns the UI; Stop cancels it (see
        # _restart_arena_and_resume).
        self._arena_restart_cancel = None
        self._arena_restart_login = None
        self._arena_restart_play_deadline = None
        self._resuming_after_arena_restart = False
        self.config_manager = ConfigManager()
        # Arena's daily reset decides which day the quest/win counters belong to,
        # so set it before anything reads daily_progress.
        daily_progress.configure(self.config_manager.get_daily_reset_utc_hour())
        if not self._ensure_player_log_path_configured():
            self.after(0, self.destroy)
            return
        if not self._ensure_runtime_prerequisites_confirmed():
            self.after(0, self.destroy)
            return
        self.title("Burning Lotus")
        self._suppress_tk_default_icon()
        self._ui_scale = self._compute_ui_scale()
        x, y = 18, 24
        width, height = self._main_window_size()
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)

        self.bot_running = False
        # True while the Account Manager is signing an account in by hand. Start
        # must wait: two owners of the mouse would click over each other.
        self._manual_login_running = False
        self.game = None
        self.bot_thread = None
        self._watchdog_proc = None
        self.session_games = 0
        self.session_wins = 0
        self.settings_window = None
        self._last_settings_xy: tuple[int, int] | None = None
        self.ui_settings_window = None
        self.current_session_window = None
        # Kept on the instance so the window survives and a second click reuses
        # it instead of stacking another copy.
        self.account_manager_window = None
        self._controller = None
        self._game_overlay = None
        # Settings -> Game Overlay is open: show the panel even while stopped.
        self._overlay_preview_open = False
        # (read_at, current, next) for the overlay's account lines.
        self._overlay_accounts: tuple[float, str, str] | None = None
        self._switch_eta_text = self._get_configured_switch_eta_text()

        self.ui_theme = self._build_ui_theme()
        self.configure(bg=self.ui_theme["colors"]["bg"])
        self._style = ttk.Style(self)
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_canvas_item = None
        self._bg_cache_size = None
        self._load_main_background_image()
        self._setup_theme_styles()
        self._setup_ui()
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())
        self._setup_stop_hotkey()
        self._setup_game_overlay()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.after(1500, self._start_update_check)

    def _on_window_close(self) -> None:
        """Handle window X button to cleanly stop bot, unregister hooks, and avoid taskbar/DWM freeze."""
        try:
            self._stop_bot()
        except Exception:
            pass
        if hasattr(self, "_stop_mouse_listener") and self._stop_mouse_listener:
            try:
                self._stop_mouse_listener.stop()
            except Exception:
                pass
            self._stop_mouse_listener = None
        if hasattr(self, "_game_overlay") and self._game_overlay:
            try:
                self._game_overlay.destroy()
            except Exception:
                pass
            self._game_overlay = None
        try:
            self.destroy()
        except Exception:
            pass

    def _start_update_check(self) -> None:
        threading.Thread(target=self._check_for_update_worker, daemon=True).start()

    def _check_for_update_worker(self) -> None:
        import bot_logger

        try:
            result = update_checker.check_for_updates()
        except Exception as exc:
            bot_logger.log_error(f"Update check crashed: {exc}")
            return
        # A silent no-update is indistinguishable from a broken check, so leave
        # a trace either way - this is the only way to diagnose "the bot never
        # offered me an update" reports after the fact.
        if result.error:
            bot_logger.log_info(f"Update check ({result.kind}) skipped: {result.error}")
        elif result.update_available:
            bot_logger.log_info(
                f"Update available ({result.kind}): "
                f"{result.current_version or result.local_sha[:8]} -> "
                f"{result.latest_version or result.remote_sha[:8]}"
            )
        else:
            bot_logger.log_info(f"Update check ({result.kind}): already up to date.")
        if result.update_available:
            self.after(0, lambda: self._on_update_available(result))

    def _on_update_available(self, result: "update_checker.UpdateCheckResult") -> None:
        if result.kind == "release" and result.latest_version:
            detail = (
                f"A new version of Burning Lotus is available "
                f"(v{result.current_version or '?'} → v{result.latest_version})."
            )
        else:
            detail = "A new version of Burning Lotus is available."
        want_update = messagebox.askyesno(
            "Update Available",
            f"{detail}\n\nDo you want to update now?",
            parent=self,
        )
        if not want_update:
            return
        threading.Thread(target=self._apply_update_worker, args=(result,), daemon=True).start()

    def _apply_update_worker(self, result: "update_checker.UpdateCheckResult") -> None:
        try:
            update_result = update_checker.apply_update_result(result)
        except Exception as exc:
            update_result = update_checker.UpdateResult(success=False, message=str(exc))
        self.after(0, lambda: self._on_update_applied(update_result))

    def _on_update_applied(self, update_result: "update_checker.UpdateResult") -> None:
        import bot_logger

        log = bot_logger.log_info if update_result.success else bot_logger.log_error
        log(f"Update apply: success={update_result.success} - {update_result.message}")
        if not update_result.success:
            messagebox.showerror("Update Failed", update_result.message, parent=self)
            return
        if self.bot_running:
            self._stop_bot()
        messagebox.showinfo("Update Installed", "Update installed successfully. Burning Lotus will now restart.", parent=self)
        update_checker.restart_application()

    def _ensure_player_log_path_configured(self) -> bool:
        current_log = str(self.config_manager.get_log_path() or "").strip()
        if current_log and os.path.isfile(current_log):
            return True

        detected = str(self.config_manager.detect_player_log_path() or "").strip()
        if detected and os.path.isfile(detected):
            self.config_manager.set_log_path(detected)
            return True

        messagebox.showwarning(
            "Player.log erforderlich",
            "Player.log wurde nicht automatisch gefunden.\nBitte waehle die Datei manuell aus.",
            parent=self,
        )
        while True:
            selected = filedialog.askopenfilename(
                title="MTGA Player.log auswaehlen",
                filetypes=[("Player.log", "Player.log"), ("Log files", "*.log"), ("All files", "*.*")],
                parent=self,
            )
            selected = str(selected or "").strip()
            if selected and os.path.isfile(selected):
                if os.path.basename(selected).lower() != "player.log":
                    use_anyway = messagebox.askyesno(
                        "Dateiname pruefen",
                        "Die Datei heisst nicht Player.log. Trotzdem verwenden?",
                        parent=self,
                    )
                    if not use_anyway:
                        continue
                self.config_manager.set_log_path(selected)
                return True

            retry = messagebox.askretrycancel(
                "Player.log erforderlich",
                "Ohne gueltige Player.log kann der Bot nicht starten.\nErneut auswaehlen?",
                parent=self,
            )
            if not retry:
                return False

    def _ensure_runtime_prerequisites_confirmed(self) -> bool:
        if self.config_manager.get_first_run_prereq_ack():
            return True
        text = (
            "Before first start, please apply these required settings:\n"
            "\n"
            "MTGA (Options > View Account):\n"
            "  • Detailed Logs (Plugin Support): ON\n"
            "\n"
            "MTGA (Options > Video):\n"
            "  • Language: English\n"
            "  • Display mode: Windowed\n"
            "  • Resolution: any exact 16:9 window size\n"
            "\n"
            "Operating system:\n"
            "  • Display scaling: any (100%, 125%, 150%, ...)\n"
            "\n"
            f"{supported_16x9_message()}\n"
            "\n"
            "Click OK only after all of the above are applied."
        )
        acknowledged = messagebox.askokcancel(
            "First Start Requirements",
            text,
            parent=self,
        )
        if acknowledged:
            self.config_manager.set_first_run_prereq_ack(True, version=1)
            return True
        return False

    def _compute_ui_scale(self) -> float:
        ref_w, ref_h = 2560.0, 1440.0
        sw = float(max(1, self.winfo_screenwidth()))
        sh = float(max(1, self.winfo_screenheight()))
        auto_scale = min(sw / ref_w, sh / ref_h)
        auto_scale = max(0.82, min(1.0, auto_scale))
        user_percent = float(self.config_manager.get_ui_scale_percent()) / 100.0
        scale = max(0.50, min(1.20, auto_scale * user_percent))
        # The main window is not resizable, so a height that does not fit on the
        # screen puts the footer (and the topmost toggle in it) permanently out of
        # reach. The vertical fit therefore caps the scale, overriding the 0.82
        # readability floor above -- on a 1080p screen the full-height layout needs
        # ~0.78. Never shrink below 0.50, where nothing would be legible anyway.
        needed = float(self._MAIN_BASE_H + self._MAIN_EXTRA_H)
        usable = sh - float(self._MAIN_SCREEN_RESERVE)
        if usable > 200.0:
            scale = min(scale, max(0.50, usable / needed))
        return scale

    def _main_window_size(self) -> tuple[int, int]:
        """Scaled (width, height) for the main window. _compute_ui_scale already
        picks a scale that fits vertically; the clamp here is a backstop for odd
        screen metrics (and for a user scale percent applied on top)."""
        width = self._scale_value(self._MAIN_BASE_W)
        height = self._scale_value(self._MAIN_BASE_H) + self._scale_value(self._MAIN_EXTRA_H)
        try:
            usable = int(self.winfo_screenheight()) - self._MAIN_SCREEN_RESERVE
            if usable > 200:
                height = min(height, usable)
        except Exception:
            pass
        return width, height

    @staticmethod
    def _read_window_xy(window) -> tuple[int, int]:
        try:
            geo = str(window.geometry() or "")
            if "+" in geo:
                parts = geo.split("+")
                if len(parts) >= 3:
                    return int(parts[1]), int(parts[2])
        except Exception:
            pass
        try:
            return int(window.winfo_x()), int(window.winfo_y())
        except Exception:
            return (0, 0)

    def _scale_value(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def apply_window_topmost_mode(self, enabled: bool) -> None:
        enabled_flag = bool(enabled)
        _apply_window_topmost(self, enabled_flag)
        for window in (self.settings_window, self.ui_settings_window, self.current_session_window, self.account_manager_window):
            if window is None:
                continue
            try:
                if window.winfo_exists():
                    _apply_window_topmost(window, enabled_flag)
            except Exception:
                pass

    def apply_ui_scale_live(self, reopen_ui_settings: bool = False) -> None:
        was_settings_open = bool(self.settings_window and self.settings_window.winfo_exists())
        was_current_open = bool(self.current_session_window and self.current_session_window.winfo_exists())
        should_reopen_ui_settings = bool(reopen_ui_settings and was_settings_open)

        # Close subwindows so they are recreated with the new scale.
        for attr in ("ui_settings_window", "settings_window", "current_session_window", "account_manager_window"):
            window = getattr(self, attr, None)
            if window is None:
                continue
            try:
                if window.winfo_exists():
                    window.destroy()
            except Exception:
                pass
            setattr(self, attr, None)

        x = int(self.winfo_x())
        y = int(self.winfo_y())
        self._ui_scale = self._compute_ui_scale()
        width, height = self._main_window_size()
        self.geometry(f"{width}x{height}+{x}+{y}")

        was_loading = bool(getattr(self, "_loading_visible", False))
        self.ui_theme = self._build_ui_theme()
        self.configure(bg=self.ui_theme["colors"]["bg"])
        self._bg_photo = None
        self._bg_canvas_item = None
        self._bg_cache_size = None

        old_canvas = getattr(self, "_card_canvas", None)
        if old_canvas is not None:
            try:
                if old_canvas.winfo_exists():
                    old_canvas.destroy()
            except Exception:
                pass

        self._setup_theme_styles()
        self._setup_ui()
        self._set_running_state(bool(self.bot_running))
        self._set_startup_loading(was_loading)
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())

        if was_current_open:
            self._open_current_session()
            self._update_current_session_window()
        if was_settings_open:
            self._open_settings()
            if should_reopen_ui_settings:
                self._open_ui_settings()
    def _suppress_tk_default_icon(self):
        try:
            icon_path = _image_path("ui_symbol.png")
            icon_image = Image.open(icon_path).convert("RGBA")
            icon_sizes = [16, 24, 32, 48]
            self._window_icons = []
            for px in icon_sizes:
                resized = icon_image.resize((px, px), Image.Resampling.LANCZOS)
                self._window_icons.append(ImageTk.PhotoImage(resized))
            if self._window_icons:
                self.iconphoto(True, *self._window_icons)
                return
        except Exception:
            pass
        try:
            self._blank_icon = tk.PhotoImage(width=1, height=1)
            self.iconphoto(True, self._blank_icon)
        except Exception:
            pass

    def _setup_stop_hotkey(self):
        # Keep the hook alive across Stop/Start. Hook callbacks must return
        # promptly: calling Tk from a Windows hook can block and lose the hook.
        self._stop_hotkey_requested = threading.Event()
        try:
            from pynput import mouse

            def _on_scroll(_x, _y, _dx, dy):
                if self.bot_running and dy:
                    self._stop_hotkey_requested.set()

            self._stop_mouse_listener = mouse.Listener(on_scroll=_on_scroll)
            self._stop_mouse_listener.daemon = True
            self._stop_mouse_listener.start()
        except Exception as exc:
            import bot_logger

            bot_logger.log_error(f"Mouse-wheel stop hotkey unavailable: {exc}")
            return
        self.after(50, self._poll_stop_hotkey)

    def _poll_stop_hotkey(self):
        if self._stop_hotkey_requested.is_set():
            self._stop_hotkey_requested.clear()
            if self.bot_running or getattr(self, "_arena_restart_cancel", None) is not None:
                self._stop_bot()
        self.after(50, self._poll_stop_hotkey)

    def _pick_font_family(self):
        preferred = ["Segoe UI Variable", "Segoe UI", "Inter", "Arial"]
        available = {name.lower(): name for name in tkfont.families(self)}
        for candidate in preferred:
            resolved = available.get(candidate.lower())
            if resolved:
                return resolved
        return "TkDefaultFont"

    def _build_ui_theme(self):
        base_font = self._pick_font_family()
        s = self._scale_value
        title_size = max(18, s(26))
        subtitle_size = max(8, s(10))
        body_size = max(9, s(11))
        button_size = max(9, s(11))
        return {
            "colors": {
                "bg": "#0F1115",
                "surface": "#151A21",
                "surface_2": "#1B2230",
                "text": "#E7EAF0",
                "text_muted": "#9AA3B2",
                "accent": "#C8141E",
                "accent_primary": "#1F3A2D",
                "accent_hover": "#274837",
                "accent_pressed": "#1A3026",
                "accent_primary_border": "#2E5A45",
                "subtitle_green": "#8FB9A3",
                "border": "#242B36",
                "disabled_bg": "#1A202B",
                "disabled_text": "#6E7686",
                "shadow": "#0B0E13",
                "pill_bg": "#1B2230",
                "pill_border": "#30394A",
                "pill_running_bg": "#12301F",
                "pill_running_text": "#8FE0B0",
                "status_stopped_text": "#ffb02a",
            },
            "spacing": {"xs": s(8), "sm": s(12), "md": s(14), "lg": s(18), "xl": s(28), "card_pad": s(28), "outer_margin": s(20)},
            "size": {"logo": s(210), "button_width": s(30), "card_width": s(392)},
            "font": {
                "family": base_font,
                "title": (base_font, title_size, "bold"),
                "subtitle": (base_font, subtitle_size),
                "body": (base_font, body_size),
                "button": (base_font, button_size, "bold"),
            },
            "radius": {"card": s(18), "button": s(13)},
        }

    @staticmethod
    def _hex_to_rgb(color: str) -> tuple[int, int, int]:
        color = color.lstrip("#")
        if len(color) != 6:
            return (0, 0, 0)
        return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))

    @staticmethod
    def _mix_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
        t = max(0.0, min(1.0, t))
        return (
            int(c1[0] + (c2[0] - c1[0]) * t),
            int(c1[1] + (c2[1] - c1[1]) * t),
            int(c1[2] + (c2[2] - c1[2]) * t),
        )

    @staticmethod
    def _title_text_lines(text: str, font, max_width: int | None) -> list[str]:
        """Split `text` into lines that fit `max_width` pixels.

        Returns the text unchanged (one line) when it already fits or when no
        width is given. Words are never broken; a single word wider than the
        limit becomes its own line (nothing better can be done without
        hyphenating a status message).
        """
        text = str(text or "")
        if not max_width or max_width <= 0:
            return [text]
        try:
            if font.getlength(text) <= max_width:
                return [text]
        except Exception:
            return [text]
        words = text.split()
        if not words:
            return [text]
        lines: list[str] = []
        current = words[0]
        for word in words[1:]:
            trial = f"{current} {word}"
            try:
                fits = font.getlength(trial) <= max_width
            except Exception:
                fits = True
            if fits:
                current = trial
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    def _render_title_image(self, text: str, font_px: int | None = None, max_width: int | None = None):
        """Render the main title as a single image with a warm 'molten gold'
        vertical gradient, a warm emboss shadow and a soft ember glow
        (design proposal #4). Returns an ImageTk.PhotoImage, or None on failure
        (callers fall back to plain canvas text). font_px renders the same look
        at another size (the "Daily Quests" heading, the startup-phase line).
        max_width wraps the text onto as many lines as it needs to fit: at a
        small UI scale the fixed-minimum font can be wider than the window, and
        a single-line image simply ran off both sides."""
        try:
            if font_px is None:
                font_px = max(28, self._scale_value(41))
            font = None
            # Prefer a native bold sans-serif on each supported platform. Bare
            # font names are included as a final option for systems where
            # FreeType/Pillow can resolve fonts through the OS font registry.
            font_candidates = (
                # Windows
                r"C:\Windows\Fonts\segoeuib.ttf",
                r"C:\Windows\Fonts\seguibl.ttf",
                # macOS
                "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
                "/System/Library/Fonts/SFNS.ttf",
                # Linux
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
                "/usr/share/fonts/opentype/noto/NotoSans-Bold.ttf",
                # Font-name fallbacks
                "DejaVuSans-Bold.ttf",
                "LiberationSans-Bold.ttf",
                "Arial Bold.ttf",
            )
            for path in font_candidates:
                try:
                    font = ImageFont.truetype(path, font_px)
                    break
                except Exception:
                    continue
            if font is None:
                return None

            pad = max(6, int(font_px * 0.42))
            probe = ImageDraw.Draw(Image.new("L", (1, 1)))
            lines = self._title_text_lines(text, font, max_width)
            spacing = max(2, int(font_px * 0.18))
            if len(lines) > 1:
                block = "\n".join(lines)
                x0, y0, x1, y1 = probe.multiline_textbbox(
                    (0, 0), block, font=font, spacing=spacing, align="center",
                )
            else:
                block = lines[0]
                x0, y0, x1, y1 = probe.textbbox((0, 0), block, font=font)
            # Pillow's multiline_textbbox returns floats (textbbox returns ints);
            # Image.new rejects a float size, which silently disabled wrapping.
            x0, y0, x1, y1 = (int(round(v)) for v in (x0, y0, x1, y1))
            tw, th = (x1 - x0), (y1 - y0)
            size = (tw + pad * 2, th + pad * 2)
            ox, oy = pad - x0, pad - y0

            # Glyph mask.
            mask = Image.new("L", size, 0)
            draw = ImageDraw.Draw(mask)
            if len(lines) > 1:
                draw.multiline_text(
                    (ox, oy), block, font=font, fill=255, spacing=spacing, align="center",
                )
            else:
                draw.text((ox, oy), block, font=font, fill=255)
            return self._gold_photo_from_mask(mask, pad, th, font_px)
        except Exception:
            return None

    def _render_gold_symbol(self, shape: str, size_px: int):
        """A play triangle ("play") or a square ("stop") in the title's
        molten-gold look. None on failure (callers then show no symbol)."""
        try:
            pad = max(6, int(size_px * 0.42))
            side = int(size_px)
            mask = Image.new("L", (side + pad * 2, side + pad * 2), 0)
            draw = ImageDraw.Draw(mask)
            if shape == "play":
                draw.polygon([(pad, pad), (pad + side, pad + side // 2), (pad, pad + side)], fill=255)
            else:
                inset = max(1, side // 8)
                draw.rectangle((pad + inset, pad + inset, pad + side - inset, pad + side - inset), fill=255)
            return self._gold_photo_from_mask(mask, pad, side, size_px)
        except Exception:
            return None

    def _gold_photo_from_mask(self, mask, pad: int, th: int, font_px: int):
        """Molten-gold gradient, warm emboss shadow and ember glow over a mask
        (white = ink). th is the ink height the gradient spans."""
        try:
            size = mask.size

            # Vertical molten-gold gradient (light champagne -> copper), matching
            # proposal #4: #fff4d3 -> #ffd889 -> #f4a83c -> #c9761d.
            stops = [
                (0.00, (255, 244, 211)),
                (0.34, (255, 216, 137)),
                (0.63, (244, 168, 60)),
                (1.00, (201, 118, 31)),
            ]

            def grad_color(t: float) -> tuple[int, int, int]:
                t = min(1.0, max(0.0, t))
                for i in range(len(stops) - 1):
                    t0, c0 = stops[i]
                    t1, c1 = stops[i + 1]
                    if t <= t1:
                        f = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
                        return tuple(int(c0[k] + (c1[k] - c0[k]) * f) for k in range(3))
                return stops[-1][1]

            col = Image.new("RGB", (1, size[1]))
            for yy in range(size[1]):
                col.putpixel((0, yy), grad_color((yy - pad) / max(1, th)))
            grad = col.resize(size).convert("RGBA")
            grad.putalpha(mask)

            # Warm emboss shadow, offset slightly downward.
            off = max(1, int(font_px * 0.05))
            sh_mask = ImageChops.offset(mask, 0, off)
            shadow = Image.new("RGBA", size, (0, 0, 0, 0))
            shadow.paste((70, 30, 6, 255), (0, 0), sh_mask)
            shadow = shadow.filter(ImageFilter.GaussianBlur(1))

            # Soft ember glow behind the letters.
            glow = Image.new("RGBA", size, (0, 0, 0, 0))
            glow.paste((255, 150, 60, 255), (0, 0), mask)
            glow = glow.filter(ImageFilter.GaussianBlur(max(2, int(font_px * 0.26))))
            glow.putalpha(glow.getchannel("A").point(lambda v: int(v * 0.5)))

            out = Image.new("RGBA", size, (0, 0, 0, 0))
            out = Image.alpha_composite(out, glow)
            out = Image.alpha_composite(out, shadow)
            out = Image.alpha_composite(out, grad)
            bbox = out.getbbox() or (0, 0, size[0], size[1])
            out = out.crop(bbox)
            photo = ImageTk.PhotoImage(out)
            ink = mask.getbbox() or bbox
            # Ink extent in the cropped image's coordinates.
            photo.ink_box = (ink[0] - bbox[0], ink[1] - bbox[1], ink[2] - bbox[0], ink[3] - bbox[1])
            return photo
        except Exception:
            return None

    def _gold_text_photo(self, text: str, font_px: int, max_width: int | None = None):
        """Title-look image for a line (or wrapped lines), cached: the
        startup-phase line is relabelled up to four times a second with the same
        handful of texts."""
        cache = self.__dict__.setdefault("_gold_text_cache", {})
        key = (text, int(font_px), int(max_width or 0))
        if key not in cache:
            if len(cache) > 48:
                cache.clear()
            cache[key] = self._render_title_image(
                text, font_px=font_px, max_width=max_width,
            )
        return cache[key]

    def _create_gold_text(self, text: str, font_px: int, fallback_font, max_width: int | None = None) -> int:
        """Canvas item showing text in the title's molten-gold look, or plain
        accent-colored text where that cannot be rendered.

        max_width wraps the text instead of letting it run past the card; the
        layout re-wraps it as the window resizes (see _fit_gold_text_width).
        """
        spec = self.__dict__.setdefault("_gold_text_specs", {})
        photo = self._gold_text_photo(text, font_px, max_width)
        if photo is not None:
            item = self._card_canvas.create_image(0, 0, image=photo, anchor="n")
            self.__dict__.setdefault("_gold_text_heights", {})[item] = photo.height()
            # The item's own reference: the cache may evict the photo, and Tk
            # blanks an image whose last Python reference is gone.
            self.__dict__.setdefault("_gold_text_photos", {})[item] = photo
            spec[item] = (str(text or ""), int(font_px), int(max_width or 0))
            return item
        item = self._card_canvas.create_text(
            0, 0, text=text, fill="#ffb841", font=fallback_font, anchor="n",
            justify="center",
        )
        if max_width:
            self._card_canvas.itemconfigure(item, width=int(max_width))
        spec[item] = (str(text or ""), int(font_px), int(max_width or 0))
        return item

    def _apply_gold_text(self, item: int, text: str, font_px: int, max_width: int | None = None) -> bool:
        """Render `text` into `item`; True when the item's height changed.

        Deliberately does not run the card layout: the layout pass itself uses
        this to re-wrap text at the current width, and re-entering the layout
        from inside it would recurse.
        """
        spec = self.__dict__.setdefault("_gold_text_specs", {})
        if self._card_canvas.type(item) == "text":
            # Plain-text fallback (the gold image renderer needs a Pillow whose
            # textbbox returns ints). Wrapping is native here, and a wrapped item
            # is taller, so its real height must reach the layout.
            self._card_canvas.itemconfigure(item, text=text, justify="center")
            if max_width:
                self._card_canvas.itemconfigure(item, width=int(max_width))
            self._card_canvas.update_idletasks()
            heights = self.__dict__.setdefault("_gold_text_heights", {})
            box = self._card_canvas.bbox(item)
            changed = False
            if box:
                height = int(box[3] - box[1])
                changed = heights.get(item) != height
                heights[item] = height
            spec[item] = (str(text or ""), int(font_px), int(max_width or 0))
            return changed
        photo = self._gold_text_photo(text, font_px, max_width)
        if photo is None:
            return False
        self._card_canvas.itemconfigure(item, image=photo)
        self.__dict__.setdefault("_gold_text_photos", {})[item] = photo
        heights = self.__dict__.setdefault("_gold_text_heights", {})
        changed = heights.get(item) != photo.height()
        heights[item] = photo.height()
        spec[item] = (str(text or ""), int(font_px), int(max_width or 0))
        return changed

    def _set_gold_text(self, item: int, text: str, font_px: int, max_width: int | None = None) -> None:
        if max_width is None:
            # Keep the width the layout fitted this item to. A relabelled line
            # is almost always the same single-line height, so without this the
            # unchanged height skipped the layout and the new text stayed on one
            # unwrapped line that ran off both sides of the card.
            spec = getattr(self, "_gold_text_specs", {}).get(item)
            if spec and int(spec[2] or 0) > 0:
                max_width = int(spec[2])
        changed = self._apply_gold_text(item, text, font_px, max_width)
        if changed and not getattr(self, "_in_card_layout", False):
            # Glyphs with descenders, or an extra wrapped line, make a taller
            # image; re-space the block below it rather than let them overlap.
            self._refresh_card_layout()

    def _fit_gold_text_width(self, item: int | None, max_width: int) -> None:
        """Re-wrap a gold-text item to `max_width` if it was rendered at another
        width (the window resized, or the UI scale changed under it)."""
        if item is None:
            return
        spec = getattr(self, "_gold_text_specs", {}).get(item)
        if not spec:
            return
        text, font_px, width = spec
        if int(width or 0) == int(max_width or 0):
            return
        changed = self._apply_gold_text(item, text, font_px, max_width)
        if changed and not getattr(self, "_in_card_layout", False):
            self._refresh_card_layout()

    def _gold_text_height(self, item: int, fallback_h: int) -> int:
        return int(getattr(self, "_gold_text_heights", {}).get(item, fallback_h))

    def _render_button_skin(
        self,
        width: int,
        height: int,
        radius: int,
        top_hex: str,
        bottom_hex: str,
        border_hex: str,
        glow_hex: str,
    ) -> ImageTk.PhotoImage:
        glow_pad = 6
        img_w = width + glow_pad * 2
        img_h = height + glow_pad * 2
        base = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))

        # Soft drop shadow to separate the button from busy backgrounds.
        shadow = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow)
        shadow_draw.rounded_rectangle(
            (glow_pad, glow_pad + 1, glow_pad + width - 1, glow_pad + height),
            radius=radius,
            fill=(0, 0, 0, 115),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(4))
        base = Image.alpha_composite(base, shadow)

        glow = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow)
        gr, gg, gb = self._hex_to_rgb(glow_hex)
        glow_draw.rounded_rectangle(
            (glow_pad, glow_pad, glow_pad + width - 1, glow_pad + height - 1),
            radius=radius,
            outline=(gr, gg, gb, 205),
            width=2,
        )
        glow = glow.filter(ImageFilter.GaussianBlur(4))
        base = Image.alpha_composite(base, glow)

        shape_mask = Image.new("L", (width, height), 0)
        shape_mask_draw = ImageDraw.Draw(shape_mask)
        shape_mask_draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)

        # Fixed button body color requested by user: #3D130E slightly more transparent.
        body_fill = Image.new("RGBA", (width, height), (61, 19, 14, 210))
        base.paste(body_fill, (glow_pad, glow_pad), shape_mask)

        rim = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        rim_draw = ImageDraw.Draw(rim)
        br, bg, bb = self._hex_to_rgb(border_hex)
        rim_draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, outline=(br, bg, bb, 245), width=2)
        rim_draw.rounded_rectangle(
            (2, 2, width - 3, height - 3),
            radius=max(2, radius - 2),
            outline=(255, 255, 255, 92),
            width=1,
        )
        rim_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        rim_layer.paste(rim, (glow_pad, glow_pad), rim)
        base = Image.alpha_composite(base, rim_layer)

        sheen = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        sheen_draw = ImageDraw.Draw(sheen)
        half = max(1, height // 2)
        for y in range(half):
            alpha = int(96 * (1.0 - (y / half)))
            sheen_draw.line((2, y + 2, width - 3, y + 2), fill=(255, 255, 255, alpha))
        for y in range(half, height):
            t = (y - half) / max(1, (height - half))
            alpha = int(78 * t)
            sheen_draw.line((2, y, width - 3, y), fill=(0, 0, 0, alpha))
        sheen_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        sheen_layer.paste(sheen, (glow_pad, glow_pad), sheen)
        base = Image.alpha_composite(base, sheen_layer)

        inner = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        inner_draw = ImageDraw.Draw(inner)
        inner_draw.rounded_rectangle(
            (1, 1, width - 2, height - 2),
            radius=max(2, radius - 1),
            outline=(0, 0, 0, 45),
            width=1,
        )
        inner_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        inner_layer.paste(inner, (glow_pad, glow_pad), inner)
        base = Image.alpha_composite(base, inner_layer)

        return ImageTk.PhotoImage(base)

    def _render_panel_skin(self, width: int, height: int, radius: int) -> ImageTk.PhotoImage:
        """Same material as the menu buttons (dark #3D130E body + sheen + soft
        drop shadow) but WITHOUT the colored rim/glow. Used as the container
        field behind the status line and its symbol. Cached by size."""
        width = max(1, int(width))
        height = max(1, int(height))
        radius = max(2, int(radius))
        key = (width, height, radius)
        cache = getattr(self, "_status_field_skin_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]

        glow_pad = 6
        img_w = width + glow_pad * 2
        img_h = height + glow_pad * 2
        base = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))

        # Soft drop shadow, matching the buttons.
        shadow = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            (glow_pad, glow_pad + 1, glow_pad + width - 1, glow_pad + height),
            radius=radius, fill=(0, 0, 0, 115),
        )
        base = Image.alpha_composite(base, shadow.filter(ImageFilter.GaussianBlur(4)))

        # Rounded shape + the exact button body fill (#3D130E, alpha 210).
        shape_mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(shape_mask).rounded_rectangle(
            (0, 0, width - 1, height - 1), radius=radius, fill=255,
        )
        body_fill = Image.new("RGBA", (width, height), (61, 19, 14, 210))
        base.paste(body_fill, (glow_pad, glow_pad), shape_mask)

        # Same top->bottom sheen the buttons use, clipped to the rounded shape
        # (there is no rim here to hide the square corners of the gradient).
        sheen = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        sheen_draw = ImageDraw.Draw(sheen)
        half = max(1, height // 2)
        for yy in range(half):
            alpha = int(96 * (1.0 - (yy / half)))
            sheen_draw.line((2, yy + 2, width - 3, yy + 2), fill=(255, 255, 255, alpha))
        for yy in range(half, height):
            t = (yy - half) / max(1, (height - half))
            sheen_draw.line((2, yy, width - 3, yy), fill=(0, 0, 0, int(78 * t)))
        sheen.putalpha(ImageChops.multiply(sheen.getchannel("A"), shape_mask))
        sheen_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        sheen_layer.paste(sheen, (glow_pad, glow_pad), sheen)
        base = Image.alpha_composite(base, sheen_layer)

        # Subtle inner dark hairline for depth (no color), like the buttons.
        inner = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(inner).rounded_rectangle(
            (1, 1, width - 2, height - 2), radius=max(2, radius - 1),
            outline=(0, 0, 0, 45), width=1,
        )
        inner_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        inner_layer.paste(inner, (glow_pad, glow_pad), inner)
        base = Image.alpha_composite(base, inner_layer)

        photo = ImageTk.PhotoImage(base)
        self._status_field_skin_cache = (key, photo)
        return photo

    def _install_button_skin_style(self, style_name: str, element_name: str, skins: dict[str, ImageTk.PhotoImage]):
        try:
            self._style.element_create(
                element_name,
                "image",
                skins["normal"],
                ("disabled", skins["disabled"]),
                ("pressed", skins["pressed"]),
                ("active", skins["hover"]),
                border=(22, 16),
                sticky="nsew",
            )
        except tk.TclError:
            pass

        self._style.layout(
            style_name,
            [
                (
                    element_name,
                    {
                        "sticky": "nsew",
                        "children": [
                            (
                                "Button.padding",
                                {
                                    "sticky": "nsew",
                                    "children": [("Button.label", {"sticky": "nsew"})],
                                },
                            )
                        ],
                    },
                )
            ],
        )
        self._style.configure(
            style_name,
            padding=(0, 0),
            borderwidth=0,
            relief="flat",
            anchor="center",
            foreground="#F2F6FF",
            font=self.ui_theme["font"]["button"],
        )
        self._style.map(
            style_name,
            foreground=[
                ("disabled", "#A5AFBF"),
                ("pressed", "#FFFFFF"),
                ("active", "#FFFFFF"),
            ],
        )

    def _setup_main_menu_button_skins(self):
        width = self._scale_value(336)
        height = self._scale_value(48)
        radius = self._scale_value(14)
        specs = {
            "Primary.TButton": {
                "element": "MainPrimaryGlow.button",
                "normal": ("#2FC07B", "#1F7F4F", "#6AE5A8", "#4DDC98"),
                "hover": ("#3AD58A", "#23975A", "#86EDBC", "#64E3AA"),
                "pressed": ("#1A6E43", "#145938", "#4FC087", "#2EA86D"),
                "disabled": ("#3C4B47", "#2C3835", "#55655F", "#3F504A"),
            },
            "Secondary.TButton": {
                "element": "MainSecondaryGlow.button",
                "normal": ("#3B4D74", "#24324D", "#6078A6", "#5E77A8"),
                "hover": ("#47608D", "#2B3C5C", "#7E98C6", "#728EBE"),
                "pressed": ("#253753", "#1C2940", "#4B628A", "#425A84"),
                "disabled": ("#39414F", "#2C3442", "#546078", "#46526A"),
            },
            "Destructive.TButton": {
                "element": "MainDangerGlow.button",
                "normal": ("#7D3F4A", "#5A2B33", "#A96673", "#985A66"),
                "hover": ("#92505C", "#6A343E", "#C07E89", "#AF707B"),
                "pressed": ("#5F2E37", "#4A232A", "#8F5560", "#7E474F"),
                "disabled": ("#4A3E42", "#3A2F34", "#66575D", "#564A50"),
            },
        }

        self._button_skins = {}
        for style_name, spec in specs.items():
            states = {}
            for state_name in ("normal", "hover", "pressed", "disabled"):
                top, bottom, border, glow = spec[state_name]
                states[state_name] = self._render_button_skin(width, height, radius, top, bottom, border, glow)
            self._button_skins[style_name] = states
            self._install_button_skin_style(style_name, spec["element"], states)

    def _create_canvas_menu_button(
        self,
        name: str,
        text: str,
        style_name: str,
        command,
        enabled: bool = True,
    ) -> None:
        skins = self._button_skins[style_name]
        tag = f"main_btn_{name}"
        bg_item = self._card_canvas.create_image(0, 0, anchor="n", image=skins["normal"], tags=(tag,))
        text_item = self._card_canvas.create_text(
            0,
            0,
            text=text,
            fill="#F2F6FF",
            font=self.ui_theme["font"]["button"],
            anchor="center",
            tags=(tag,),
        )
        self._menu_buttons[name] = {
            "style": style_name,
            "command": command,
            "enabled": bool(enabled),
            "hover": False,
            "pressed": False,
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "width": int(skins["normal"].width()),
            "height": int(skins["normal"].height()),
        }
        self._menu_button_order.append(name)
        self._card_canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_canvas_menu_button_enter(n))
        self._card_canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_canvas_menu_button_leave(n))
        self._card_canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_canvas_menu_button_press(n))
        self._card_canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_canvas_menu_button_release(n))
        self._refresh_canvas_menu_button_state(name)

    def _refresh_canvas_menu_button_state(self, name: str) -> None:
        btn = self._menu_buttons.get(name)
        if not btn:
            return
        if not btn["enabled"]:
            state_key = "disabled"
            text_color = "#A5AFBF"
        elif btn["pressed"]:
            state_key = "pressed"
            text_color = "#FFFFFF"
        elif btn["hover"]:
            state_key = "hover"
            text_color = "#FFFFFF"
        else:
            state_key = "normal"
            text_color = "#F2F6FF"

        self._card_canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state_key])
        self._card_canvas.itemconfigure(btn["text_item"], fill=text_color)

    def _set_canvas_menu_button_text(self, name: str, text: str) -> None:
        btn = self._menu_buttons.get(name)
        if btn:
            self._card_canvas.itemconfigure(btn["text_item"], text=text)

    def _set_canvas_menu_button_enabled(self, name: str, enabled: bool) -> None:
        btn = self._menu_buttons.get(name)
        if not btn:
            return
        btn["enabled"] = bool(enabled)
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_canvas_menu_button_state(name)

    def _on_canvas_menu_button_enter(self, name: str) -> None:
        btn = self._menu_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        self._card_canvas.configure(cursor="hand2")
        btn["hover"] = True
        self._refresh_canvas_menu_button_state(name)

    def _on_canvas_menu_button_leave(self, name: str) -> None:
        btn = self._menu_buttons.get(name)
        if not btn:
            return
        self._card_canvas.configure(cursor="")
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_canvas_menu_button_state(name)

    def _on_canvas_menu_button_press(self, name: str) -> None:
        btn = self._menu_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        btn["pressed"] = True
        self._refresh_canvas_menu_button_state(name)

    def _on_canvas_menu_button_release(self, name: str) -> None:
        btn = self._menu_buttons.get(name)
        if not btn:
            return
        should_fire = bool(btn["enabled"] and btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_canvas_menu_button_state(name)
        if should_fire:
            try:
                btn["command"]()
            except Exception:
                pass

    def _setup_theme_styles(self):
        c = self.ui_theme["colors"]
        f = self.ui_theme["font"]
        style = self._style
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("App.TFrame", background=c["bg"])
        style.configure("Card.TFrame", background=c["surface"])
        style.configure("Body.TLabel", background=c["surface"], foreground=c["text"], font=f["body"])
        style.configure("Muted.TLabel", background=c["surface"], foreground=c["text_muted"], font=f["body"])
        style.configure("Title.TLabel", background=c["surface"], foreground=c["text"], font=f["title"])
        style.configure("Subtitle.TLabel", background=c["surface"], foreground=c["subtitle_green"], font=f["subtitle"])
        style.configure("Status.TLabel", background=c["surface"], foreground=c["text_muted"], font=f["body"])
        style.configure("ETA.TLabel", background=c["surface"], foreground=c["text_muted"], font=f["body"])
        style.configure(
            "Card.Horizontal.TProgressbar",
            troughcolor=c["surface_2"],
            background=c["accent_primary"],
            bordercolor=c["border"],
            lightcolor=c["accent_hover"],
            darkcolor=c["accent_pressed"],
        )

        common_btn = {
            "font": f["button"],
            "padding": (18, 11),
            "borderwidth": 1,
            "relief": "flat",
            "focuscolor": c["surface_2"],
        }

        style.configure(
            "Primary.TButton",
            **common_btn,
            foreground=c["text"],
            background=c["accent_primary"],
            bordercolor=c["accent_primary_border"],
        )
        style.map(
            "Primary.TButton",
            background=[("pressed", c["accent_pressed"]), ("active", c["accent_hover"]), ("disabled", c["disabled_bg"])],
            foreground=[("disabled", c["disabled_text"])],
            bordercolor=[("pressed", c["accent_primary_border"]), ("active", c["accent_primary_border"]), ("disabled", c["border"])],
        )

        style.configure(
            "Secondary.TButton",
            **common_btn,
            foreground=c["text"],
            background=c["surface_2"],
            bordercolor=c["pill_border"],
        )
        style.map(
            "Secondary.TButton",
            background=[("pressed", "#202838"), ("active", "#253041"), ("disabled", c["disabled_bg"])],
            foreground=[("disabled", c["disabled_text"])],
            bordercolor=[("active", c["pill_border"]), ("pressed", c["pill_border"]), ("disabled", c["border"])],
        )

        style.configure(
            "Destructive.TButton",
            **common_btn,
            foreground=c["text"],
            background="#3A2025",
            bordercolor="#5A2A31",
        )
        style.map(
            "Destructive.TButton",
            background=[("pressed", "#311B20"), ("active", "#4A262C"), ("disabled", c["disabled_bg"])],
            foreground=[("disabled", c["disabled_text"])],
            bordercolor=[("pressed", "#5A2A31"), ("active", "#5A2A31"), ("disabled", c["border"])],
        )
        style.configure("Primary.TButton", font=f["button"])
        style.configure("Secondary.TButton", font=f["button"])
        style.configure("Destructive.TButton", font=f["button"])
        self._setup_main_menu_button_skins()

    def _load_main_background_image(self):
        self._bg_source_image = None
        bg_candidates = [
            _image_path("background"),
            _image_path("background.png"),
        ]
        for bg_path in bg_candidates:
            if not os.path.exists(bg_path):
                continue
            try:
                with Image.open(bg_path) as bg_image:
                    self._bg_source_image = bg_image.convert("RGB")
                return
            except Exception:
                continue

    def _refresh_canvas_background(self, canvas_w: int, canvas_h: int):
        if self._bg_source_image is None:
            return
        if canvas_w <= 1 or canvas_h <= 1:
            return

        target_size = (canvas_w, canvas_h)
        if self._bg_cache_size != target_size or self._bg_photo is None:
            fitted_bg = ImageOps.fit(
                self._bg_source_image,
                target_size,
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            self._bg_photo = ImageTk.PhotoImage(fitted_bg)
            self._bg_cache_size = target_size

        if self._bg_canvas_item is None:
            self._bg_canvas_item = self._card_canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
        else:
            self._card_canvas.coords(self._bg_canvas_item, 0, 0)
            self._card_canvas.itemconfigure(self._bg_canvas_item, image=self._bg_photo)
        self._card_canvas.tag_lower(self._bg_canvas_item)

    def _setup_ui(self):
        c = self.ui_theme["colors"]
        sp = self.ui_theme["spacing"]
        size = self.ui_theme["size"]

        # Start page content sits directly on the background canvas (no inner card panel).
        self._card_canvas = tk.Canvas(self, bg=c["surface"], highlightthickness=0, bd=0)
        self._card_canvas.pack(fill=tk.BOTH, expand=True)

        try:
            logo_path = _image_path("ui_symbol.png")
            logo_image = Image.open(logo_path).convert("RGBA")
            target_size = (size["logo"], size["logo"])
            fitted_logo = ImageOps.contain(logo_image, target_size, Image.Resampling.LANCZOS)
            composed_logo = Image.new("RGBA", target_size, (0, 0, 0, 0))
            x = (target_size[0] - fitted_logo.width) // 2
            y = (target_size[1] - fitted_logo.height) // 2
            composed_logo.alpha_composite(fitted_logo, dest=(x, y))
            self.logo_photo = ImageTk.PhotoImage(composed_logo)
            self._logo_item = self._card_canvas.create_image(0, 0, image=self.logo_photo, anchor="n")
            self._logo_fallback_item = None
        except Exception:
            self._logo_item = None
            self._logo_fallback_item = self._card_canvas.create_text(
                0,
                0,
                text="MTG",
                fill=c["text"],
                font=self.ui_theme["font"]["title"],
                anchor="n",
            )

        # Title as a molten-gold image (design proposal #4). Falls back to plain
        # canvas text if the font/image can't be rendered.
        self._title_photo = self._render_title_image("Burning Lotus")
        if self._title_photo is not None:
            self._title_is_image = True
            self._title_item = self._card_canvas.create_image(
                0, 0, image=self._title_photo, anchor="n",
            )
        else:
            self._title_is_image = False
            self._title_item = self._card_canvas.create_text(
                0,
                0,
                text="Burning Lotus",
                fill=c["text"],
                font=self.ui_theme["font"]["title"],
                anchor="n",
            )

        self._menu_buttons: dict[str, dict] = {}
        self._menu_button_order: list[str] = []
        self._create_canvas_menu_button("start", "Start Bot", "Primary.TButton", self._start_bot, enabled=True)
        self._create_canvas_menu_button("stop", "Stop Bot [Mouse Wheel]", "Destructive.TButton", self._stop_bot, enabled=False)
        self._create_canvas_menu_button("current_session", "Current Session", "Secondary.TButton", self._open_current_session, enabled=True)
        self._create_canvas_menu_button("change_queue", "Change Queue", "Secondary.TButton", self._toggle_queue_mode, enabled=True)
        self._create_canvas_menu_button("account_switch", "Account Switch", "Secondary.TButton", self._toggle_account_switch, enabled=True)
        self._create_canvas_menu_button("skip_account", "Skip To Next Account", "Secondary.TButton", self._skip_to_next_account, enabled=False)
        self._create_canvas_menu_button("account_manager", "Account Manager", "Secondary.TButton", self._open_account_manager, enabled=True)
        self._create_canvas_menu_button("settings", "Settings", "Secondary.TButton", self._open_settings, enabled=True)

        # Says what the bot is doing right now, in the title's molten-gold look
        # (like the "Daily Quests" heading). Placeholder text only:
        # _set_startup_loading relabels it per phase.
        self._loading_text_px = max(14, self._scale_value(18))
        self._loading_text_item = self._create_gold_text(
            "Loading card data", self._loading_text_px, self.ui_theme["font"]["body"],
        )
        self.loading_bar = ttk.Progressbar(
            self._card_canvas,
            mode="indeterminate",
            style="Card.Horizontal.TProgressbar",
        )
        self._loading_bar_window = self._card_canvas.create_window(0, 0, anchor="n", window=self.loading_bar)
        self._loading_visible = False

        self._info_font = ("Segoe UI", max(9, self._scale_value(11)))
        self._info_font_sm = ("Segoe UI", max(8, self._scale_value(10)))

        # Container field behind the status line and its symbol: the same body
        # material as the menu buttons without a colored rim, so the gold reads
        # clearly on the fiery background. Sized/placed in _refresh_card_layout.
        self._status_field_item = self._card_canvas.create_image(
            0, 0, anchor="nw", state="hidden",
        )
        self._status_field_skin_cache = None

        # Bot status below the buttons. Daily quests, queue, account switch and
        # Current/Next account live on the overlay over the Arena window
        # (overlay.py); the two toggles show their state in their button labels.
        # In the title's molten-gold look, with a play triangle (running) or a
        # square (stopped) below it.
        self._status_text_px = max(24, self._scale_value(33))
        self._status_text_current = "Status: not running"
        self._status_text_item = self._create_gold_text(
            self._status_text_current, self._status_text_px, self._info_font,
        )
        self._status_symbol_px = max(24, self._scale_value(39))
        self._status_symbol_current = "stop"
        self._status_symbol_photos = {
            shape: self._render_gold_symbol(shape, self._status_symbol_px) for shape in ("play", "stop")
        }
        self._status_symbol_item = self._card_canvas.create_image(0, 0, anchor="n")

        # The toggles live in the "Change Queue" / "Account Switch" buttons above,
        # which carry the current value in their label.
        self._queue_mode_var = tk.StringVar(value=self.config_manager.get_game_mode())
        self._refresh_queue_mode_label()
        self._account_switch_var = tk.BooleanVar(value=bool(self.config_manager.get_account_switch_enabled()))
        self._refresh_account_switch_state()
        # Right-click "Account Switch" to declare which account is logged in now
        # (the log-based auto-detect can't follow manual MTGA account changes).
        # Aqua Tk reports the right button as Button-2 (Button-3 is the middle one).
        right_click = "<Button-2>" if sys.platform == "darwin" else "<Button-3>"
        self._card_canvas.tag_bind("main_btn_account_switch", right_click, self._choose_current_account)

        self._main_topmost_var = tk.BooleanVar(value=bool(self.config_manager.get_ui_windows_topmost()))
        self._main_topmost_panel_item = self._card_canvas.create_rectangle(
            0,
            0,
            0,
            0,
            fill="#320a02",
            outline="",
            width=0,
        )
        self._main_topmost_box_item = self._card_canvas.create_rectangle(
            0,
            0,
            0,
            0,
            fill="#320a02",
            outline="#ffb841",
            width=max(1, self._scale_value(1)),
        )
        self._main_topmost_tick_item = self._card_canvas.create_text(
            0,
            0,
            text="X",
            fill="#ffb841",
            font=("Segoe UI", max(10, self._scale_value(11)), "bold"),
            anchor="center",
        )
        self._main_topmost_label_item = self._card_canvas.create_text(
            0,
            0,
            text="Keep Window on Top",
            fill="#ffb841",
            font=("Segoe UI", max(9, self._scale_value(10))),
            anchor="w",
        )
        for item in (self._main_topmost_box_item, self._main_topmost_tick_item, self._main_topmost_label_item):
            self._card_canvas.tag_bind(item, "<Button-1>", self._toggle_main_topmost)
            self._card_canvas.tag_bind(item, "<Enter>", lambda _e: self._card_canvas.configure(cursor="hand2"))
            self._card_canvas.tag_bind(item, "<Leave>", lambda _e: self._card_canvas.configure(cursor=""))
        self._refresh_main_topmost_state()

        self._card_canvas.bind("<Configure>", lambda _e: self._refresh_card_layout())
        self.after(0, self._refresh_card_layout)
        self._set_startup_loading(False)
        self._set_running_state(False)

    def _refresh_card_layout(self):
        """Lay the card out, guarding against re-entry from a wrapped text.

        Fitting the gold text to the current width re-renders its image, which
        changes the height the layout is about to measure; without the guard
        that re-render would call this method again mid-pass.
        """
        if getattr(self, "_in_card_layout", False):
            return
        if not hasattr(self, "_card_canvas"):
            return
        self._in_card_layout = True
        try:
            self._refresh_card_layout_inner()
        finally:
            self._in_card_layout = False

    def _refresh_card_layout_inner(self):
        if not hasattr(self, "_card_canvas"):
            return
        sp = self.ui_theme["spacing"]
        size = self.ui_theme["size"]

        canvas_w = self._card_canvas.winfo_width()
        canvas_h = self._card_canvas.winfo_height()
        if canvas_w <= 1 or canvas_h <= 1:
            return
        self._refresh_canvas_background(canvas_w, canvas_h)

        self.update_idletasks()

        center_x = canvas_w // 2
        # Keep the two gold status lines inside the window. Their font has a
        # fixed minimum size, so at a small UI scale a long phase label
        # ("Looking for Starter Deck Duel in All Events") can be wider than the
        # whole card; wrap it instead of running off both edges.
        text_max_w = max(80, canvas_w - 2 * self._scale_value(20))
        self._fit_gold_text_width(getattr(self, "_loading_text_item", None), text_max_w)
        self._fit_gold_text_width(getattr(self, "_status_text_item", None), text_max_w)
        button_gap = self._scale_value(13)

        menu_buttons = [self._menu_buttons[name] for name in self._menu_button_order if name in self._menu_buttons]
        btn_h = max((btn["height"] for btn in menu_buttons), default=52)
        btn_w = max((btn["width"] for btn in menu_buttons), default=336)
        self._card_canvas.itemconfigure(self._loading_bar_window, width=max(240, btn_w - 14))

        title_font = tkfont.Font(font=self.ui_theme["font"]["title"])
        body_font = tkfont.Font(font=self.ui_theme["font"]["body"])
        if getattr(self, "_title_is_image", False) and getattr(self, "_title_photo", None) is not None:
            title_h = self._title_photo.height()
        else:
            title_h = title_font.metrics("linespace")
        body_h = body_font.metrics("linespace")
        logo_h = size["logo"] if self._logo_item is not None else title_h
        loading_bar_h = self.loading_bar.winfo_reqheight()
        footer_gap = self._scale_value(16)
        footer_h = self._scale_value(56)

        total_h = logo_h + 6 + title_h + sp["lg"]
        total_h += (btn_h * len(menu_buttons)) + (button_gap * max(0, len(menu_buttons) - 1))
        loading_text_h = self._gold_text_height(self._loading_text_item, body_h)
        if self._loading_visible:
            total_h += loading_text_h + sp["xs"] + loading_bar_h + sp["md"]
        status_h = self._gold_text_height(self._status_text_item, body_h)
        symbol_offset, symbol_h = self._status_symbol_placement()
        # The field hugs the visible letters and symbol, not their glow, so the
        # space above the text and below the symbol is the same.
        field_pad = max(8, self._scale_value(16))
        ink_top, ink_bottom = self._status_ink_extent(status_h, symbol_offset, symbol_h)
        field_h = (ink_bottom - ink_top) + field_pad * 2
        total_h += field_h
        max_content_y = (canvas_h - footer_h) - footer_gap - total_h
        # Pull the whole main stack slightly upward (~1 cm) to reduce top logo whitespace.
        top_offset = int(self.winfo_fpixels("10m"))
        y = max(0, min((canvas_h - total_h) // 2, max_content_y) - top_offset)

        if self._logo_item is not None:
            self._card_canvas.coords(self._logo_item, center_x, y)
            y += logo_h + 6
            if self._logo_fallback_item is not None:
                self._card_canvas.itemconfigure(self._logo_fallback_item, state="hidden")
        else:
            if self._logo_fallback_item is not None:
                self._card_canvas.itemconfigure(self._logo_fallback_item, state="normal")
                self._card_canvas.coords(self._logo_fallback_item, center_x, y)
            y += logo_h + 6

        self._card_canvas.coords(self._title_item, center_x, y)
        y += title_h + sp["lg"]

        for idx, name in enumerate(self._menu_button_order):
            btn = self._menu_buttons.get(name)
            if not btn:
                continue
            self._card_canvas.coords(btn["bg_item"], center_x, y)
            self._card_canvas.coords(btn["text_item"], center_x, y + (btn["height"] // 2))
            is_last = idx == (len(self._menu_button_order) - 1)
            y += btn_h + (sp["lg"] if is_last else button_gap)

        # Bottom edge of the button stack (used to vertically center the block
        # below it between the Settings button and the footer).
        menu_end_y = y

        if self._loading_visible:
            self._card_canvas.itemconfigure(self._loading_text_item, state="normal")
            self._card_canvas.itemconfigure(self._loading_bar_window, state="normal")
            self._card_canvas.coords(self._loading_text_item, center_x, y)
            y += loading_text_h + sp["xs"]
            self._card_canvas.coords(self._loading_bar_window, center_x, y)
            y += loading_bar_h + sp["md"]
        else:
            self._card_canvas.itemconfigure(self._loading_text_item, state="hidden")
            self._card_canvas.itemconfigure(self._loading_bar_window, state="hidden")

        # Bot status, centered below the buttons, with its state symbol under it,
        # both inside the dark field.
        field_top = y
        status_y = field_top + field_pad - ink_top
        self._card_canvas.coords(self._status_text_item, center_x, status_y)
        self._card_canvas.tag_raise(self._status_text_item)
        if symbol_h:
            self._card_canvas.coords(self._status_symbol_item, center_x, status_y + symbol_offset)
            self._card_canvas.tag_raise(self._status_symbol_item)
        block_bottom = field_top + field_h
        glow_pad = 6
        body_w = self._scale_value(336)
        photo = self._render_panel_skin(body_w, field_h, self._scale_value(14))
        self._card_canvas.coords(self._status_field_item, center_x - (body_w // 2) - glow_pad, field_top - glow_pad)
        self._card_canvas.itemconfigure(self._status_field_item, image=photo, state="normal")
        # Above the background, below the text and symbol it wraps.
        self._card_canvas.tag_lower(self._status_field_item, self._status_text_item)

        # Vertically center the field in the gap between the Settings button
        # and the footer.
        block_top = field_top
        settings_bottom = menu_end_y - sp["lg"]
        footer_top = canvas_h - footer_h
        center_offset = ((footer_top + settings_bottom) - (block_bottom + block_top)) // 2
        if center_offset > 0:
            movers = [
                self._loading_text_item, self._loading_bar_window,
                self._status_field_item, self._status_text_item, self._status_symbol_item,
            ]
            for it in movers:
                self._card_canvas.move(it, 0, center_offset)

        footer_y1 = canvas_h - footer_h
        self._card_canvas.coords(self._main_topmost_panel_item, 0, footer_y1, canvas_w, canvas_h)
        box_size = self._scale_value(18)
        footer_center_y = footer_y1 + (footer_h // 2)
        label_font = tkfont.Font(font=("Segoe UI", max(9, self._scale_value(10))))
        label_text = "Keep Window on Top"
        label_w = max(1, label_font.measure(label_text))
        gap = self._scale_value(10)
        group_w = box_size + gap + label_w
        group_x = center_x - (group_w // 2)
        box_x1 = group_x
        box_y1 = footer_center_y - (box_size // 2)
        box_x2 = box_x1 + box_size
        box_y2 = box_y1 + box_size
        self._card_canvas.coords(self._main_topmost_box_item, box_x1, box_y1, box_x2, box_y2)
        self._card_canvas.coords(self._main_topmost_tick_item, box_x1 + (box_size // 2), box_y1 + (box_size // 2))
        self._card_canvas.coords(self._main_topmost_label_item, box_x2 + gap, footer_center_y)
        self._card_canvas.tag_raise(self._main_topmost_panel_item)
        self._card_canvas.tag_raise(self._main_topmost_box_item)
        self._card_canvas.tag_raise(self._main_topmost_tick_item)
        self._card_canvas.tag_raise(self._main_topmost_label_item)

    def _status_ink_extent(self, status_h: int, symbol_offset: int, symbol_h: int) -> tuple[int, int]:
        """Top of the status text's letters and bottom of the symbol, relative
        to the top of the status text item. Falls back to the image bounds."""
        top, bottom = 0, max(status_h, symbol_offset + symbol_h)
        text = self._gold_text_photo(self._status_text_current, self._status_text_px)
        if text is not None and getattr(text, "ink_box", None):
            top = text.ink_box[1]
            bottom = text.ink_box[3]
        symbol = self._status_symbol_photos.get(self._status_symbol_current)
        if symbol is not None and getattr(symbol, "ink_box", None) and symbol_h:
            bottom = max(bottom, symbol_offset + symbol.ink_box[3])
        return top, bottom

    def _status_symbol_placement(self) -> tuple[int, int]:
        """(top of the symbol relative to the top of the status text, symbol
        height). Spaced by the visible letters, not by the glow around them:
        the symbol's top sits 0.35 x the text size below the text's lowest ink
        (the descenders of "Stopped"/"Running"), which puts it ~25 % closer to
        the text than the first version did."""
        symbol = self._status_symbol_photos.get(self._status_symbol_current)
        if symbol is None:
            return 0, 0
        text = self._gold_text_photo(self._status_text_current, self._status_text_px)
        text_ink_bottom = text.ink_box[3] if text is not None else 0
        ink_gap = int(round(self._status_text_px * 0.35))
        return text_ink_bottom + ink_gap - symbol.ink_box[1], symbol.height()

    def _set_status(self, text: str, *, running: bool) -> None:
        """Status line text plus its symbol: play while running, square otherwise."""
        try:
            self._status_text_current = text
            self._status_symbol_current = "play" if running else "stop"
            self._set_gold_text(self._status_text_item, text, self._status_text_px)
            photo = self._status_symbol_photos.get(self._status_symbol_current)
            self._card_canvas.itemconfigure(
                self._status_symbol_item, image=photo if photo is not None else "",
            )
            # The symbol is placed from the text's and symbol's ink.
            self._refresh_card_layout()
        except Exception:
            pass

    def _set_running_state(self, running: bool):
        if running:
            self._set_canvas_menu_button_enabled("start", False)
            self._set_canvas_menu_button_enabled("stop", True)
            # Queue can't change mid-run (would desync navigation).
            self._set_canvas_menu_button_enabled("change_queue", False)
            # Manual "go to the next account" only makes sense while it runs.
            self._set_canvas_menu_button_enabled("skip_account", True)
            self._set_status("Status: Running", running=True)
            return

        self._set_canvas_menu_button_enabled("start", True)
        self._set_canvas_menu_button_enabled("stop", False)
        self._set_canvas_menu_button_enabled("change_queue", True)
        self._set_canvas_menu_button_enabled("skip_account", False)
        self._set_status("Status: Stopped", running=False)
        self._switch_eta_text = self._get_configured_switch_eta_text()

    def _skip_to_next_account(self) -> None:
        """Ask the bot to move to the next account once this match is over."""
        controller = getattr(self, "_controller", None)
        if controller is None or not self.bot_running:
            return
        try:
            accepted = bool(controller.request_skip_to_next_account())
        except Exception as exc:
            accepted = False
            try:
                import bot_logger
                bot_logger.log_error(f"Skip to next account failed: {exc}")
            except Exception:
                pass
        if accepted:
            self._set_status("Status: Next account after this match", running=True)
        else:
            self._set_status("Status: Not now (a switch is already running)", running=True)

    def _configured_quest_target(self):
        """(mode, number, active) for the quest target saved in the config."""
        try:
            target = self.config_manager.get_account_switch_quest_target()
            if target == "complete":
                number = self.config_manager.get_account_switch_quests_to_complete()
                return target, number, number > 0
            number = self.config_manager.get_account_switch_quests_to_leave()
            return target, number, number < 3
        except Exception:
            return "leave", 3, False

    def _live_quest_target(self, controller):
        """(mode, number, active) from the LIVE controller, not the saved config."""
        try:
            target = controller.get_account_switch_quest_target()
            if target == "complete":
                number = controller.get_account_switch_quests_to_complete()
                return target, number, number > 0
            number = controller.get_account_switch_quests_to_leave()
            return target, number, number < 3
        except Exception:
            return "leave", 3, False

    @staticmethod
    def _quest_target_phrase(mode: str, number: int) -> str:
        """How the quest goal reads in the status line, e.g. "complete 1 per day"."""
        if mode == "complete":
            return f"complete {number} per day"
        return f"leave {number} open"

    def _configured_switch_disabled(self) -> bool:
        """Whether account switching is effectively OFF for the configured mode.

        Time mode is off when minutes <= 0. Quests mode is off only when BOTH the
        quest and daily-win targets are 0/off (mirrors
        Controller._account_switch_due). Checking only the minutes -- which are 0
        in quests mode -- is what made the label read "off" for a correctly
        configured quest-based switch."""
        try:
            if not self.config_manager.get_account_switch_enabled():
                return True  # master toggle off
        except Exception:
            pass
        try:
            mode = self.config_manager.get_account_switch_mode()
        except Exception:
            mode = "time"
        try:
            if mode == "quests":
                _target, _number, active = self._configured_quest_target()
                return not active and self.config_manager.get_account_switch_daily_wins() <= 0
            return self.config_manager.get_account_switch_minutes() <= 0
        except Exception:
            return True

    def _quests_switch_label(self) -> str:
        try:
            mode, number, active = self._configured_quest_target()
            w = self.config_manager.get_account_switch_daily_wins()
        except Exception:
            mode, number, active, w = "leave", 3, False, 0
        policy = " / 750 only" if active and self.config_manager.get_account_switch_750_only() else ""
        return (
            f"Account switch: on (quests: {self._quest_target_phrase(mode, number)}"
            f" / {w} wins{policy})"
        )

    def _live_switch_disabled(self, controller) -> bool:
        """Mirror of _configured_switch_disabled but read from the LIVE, running
        controller instead of the on-disk config, which may have been edited
        mid-session without restarting the bot. Keeps the label truthful about
        what the running bot will actually do."""
        try:
            if not controller.get_account_switch_enabled():
                return True
        except Exception:
            pass
        try:
            mode = controller.get_account_switch_mode()
        except Exception:
            mode = "time"
        try:
            if mode == "quests":
                _target, _number, active = self._live_quest_target(controller)
                return not active and controller.get_account_switch_daily_wins() <= 0
            return controller.get_account_switch_interval_minutes() <= 0
        except Exception:
            return True

    def _live_quests_switch_label(self, controller) -> str:
        try:
            mode, number, active = self._live_quest_target(controller)
            w = controller.get_account_switch_daily_wins()
        except Exception:
            mode, number, active, w = "leave", 3, False, 0
        policy = " / 750 only" if active and controller.get_account_switch_750_only() else ""
        return (
            f"Account switch: on (quests: {self._quest_target_phrase(mode, number)}"
            f" / {w} wins{policy})"
        )

    def _get_configured_switch_eta_text(self) -> str:
        if self._configured_switch_disabled():
            return "Account switch: off"
        try:
            mode = self.config_manager.get_account_switch_mode()
        except Exception:
            mode = "time"
        if mode == "quests":
            return self._quests_switch_label()
        try:
            minutes = int(self.config_manager.get_account_switch_minutes())
        except Exception:
            minutes = 0
        return f"{minutes} Min till Account Switch"

    def _set_startup_loading(self, loading: bool, text: str | None = None):
        """Show/hide the startup progress bar, optionally relabelling it.

        The bar runs for the whole start sequence -- setup check -> card data ->
        Arena navigation -- and goes away when the bot presses Play (see
        _poll_startup_phase). Its label names the step in progress, fed from
        status.json by the controller. Previously it was hidden as soon as
        game.start() returned, which is ~0.2s in, so the ~15-20s of navigation
        that followed looked like a freeze.
        """
        if not hasattr(self, "loading_bar"):
            return
        if text is not None:
            try:
                self._set_gold_text(self._loading_text_item, text, self._loading_text_px)
            except Exception:
                pass
        if loading:
            # start() on an already-running bar restarts its animation, so only
            # kick it off on the transition into the loading state.
            if not self._loading_visible:
                self.loading_bar.start(12)
            self._loading_visible = True
            self._refresh_card_layout()
            return
        self._loading_visible = False
        self.loading_bar.stop()
        self._refresh_card_layout()
        self._stop_poll_startup_phase()

    # Phases the bar reports while the bot is coming up. The controller
    # publishes the finer-grained Arena steps into status.json itself (see
    # runtime_status.set_startup_phase); these are the UI-side ones.
    _STARTUP_TEXT_SETUP = "Checking Arena setup"
    _STARTUP_TEXT_CARDS = "Loading card data"

    # Modes that mean the bot is past startup and actually working, i.e. the bar
    # has nothing left to report. "queueing" is deliberately NOT in here: the
    # controller sets it the moment the queue thread spawns, before any of the
    # slow navigation has happened. Neither is "ready": that is what the
    # Controller constructor sets as it finishes -- the very start of startup,
    # and exactly when the poll begins -- so it hid the bar instantly.
    _STARTUP_DONE_MODES = frozenset(
        {"in_game", "post_match", "match_end", "account_switch", "stopped"}
    )

    # Click tags that mean "the bot just pressed Play", i.e. the queue has been
    # entered and everything the bar reports on is done:
    #   STARTER_PLAY_CONFIRM - Play/Resume on the event detail page
    #   STARTER_EVENT_PLAY   - Play on the event landing page (re-queue path)
    #   QUEUE_BUTTON         - the generic queue click used by the other modes
    # Deliberately NOT the navigation clicks (STARTER_PLAY opens the Play blade,
    # STARTER_BANNER selects the event) -- those are steps on the way there.
    _STARTUP_DONE_INPUT_TAGS = frozenset(
        {"STARTER_PLAY_CONFIRM", "STARTER_EVENT_PLAY", "QUEUE_BUTTON"}
    )

    # ...and mode alone would also be late: the controller only switches to
    # "in_game" once the bot has its first real decision to make (declare
    # attackers/blockers, select, assign damage), which can be several turns in.
    # bot_state is refreshed from every single Player.log event
    # (Controller.__log_callback -> touch_playerlog_event), so it reads IN_GAME
    # as soon as the match is live.
    _STARTUP_DONE_BOT_STATE = "IN_GAME"

    # Hard stop for the bar. Navigation can legitimately take a while (retries on
    # unrecognised screens), but if we are still not in a match after this long
    # something is wrong and a spinner would only misinform -- the status field
    # and bot.log are the honest sources then.
    # Counted from just after the Controller is built, so it also covers the
    # card refresh and the quest read (up to 30 s) that run before navigation.
    _STARTUP_PHASE_TIMEOUT_SEC = 240.0

    def _start_poll_startup_phase(self) -> None:
        """Drive the bar's label from status.json until the bot is really up."""
        self._stop_poll_startup_phase()
        self._startup_phase_deadline = time.time() + self._STARTUP_PHASE_TIMEOUT_SEC
        # Baseline for the "bot has started moving" check below. Controller's
        # ctor resets this to 0.0 on every start, so it is normally 0 here.
        try:
            status = runtime_status.read_status() or {}
        except Exception:
            status = {}
        self._startup_input_baseline = float(status.get("last_input_at_epoch") or 0.0)
        self._poll_startup_phase()

    def _stop_poll_startup_phase(self) -> None:
        job = getattr(self, "_startup_phase_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._startup_phase_job = None

    def _poll_startup_phase(self) -> None:
        self._startup_phase_job = None
        if not self.bot_running or not getattr(self, "_loading_visible", False):
            return
        try:
            status = runtime_status.read_status() or {}
        except Exception:
            status = {}
        # Relabel first, so the step that ends the sequence ("Pressing Play") is
        # still rendered on the frame where the bar goes away.
        phase = str(status.get("startup_phase") or "").strip()
        if phase:
            try:
                self._set_gold_text(self._loading_text_item, phase, self._loading_text_px)
            except Exception:
                pass
        # Primary signal: the bot has pressed Play, i.e. the whole startup
        # sequence it was reporting on is over. The controller publishes the tag
        # of every click it makes (Controller._click_abs -> touch_input), so the
        # queue-entry clicks are directly observable. The timestamp guard keeps a
        # tag left over from a previous session from ending the bar instantly.
        try:
            last_input = float(status.get("last_input_at_epoch") or 0.0)
        except (TypeError, ValueError):
            last_input = 0.0
        tag = str(status.get("last_input_tag") or "")
        if tag in self._STARTUP_DONE_INPUT_TAGS and last_input > getattr(
            self, "_startup_input_baseline", 0.0
        ):
            self._set_startup_loading(False)
            return
        # Backstops. Play is best-effort in the navigation: clicking the event's
        # "Resume" banner can launch the match on its own, in which case no Play
        # click is ever recorded. Also covers attaching to a running match.
        # bot_state is stored as the enum repr ("BotState.IN_GAME"), hence the
        # substring test.
        mode = str(status.get("mode") or "")
        bot_state = str(status.get("bot_state") or "")
        if mode in self._STARTUP_DONE_MODES or self._STARTUP_DONE_BOT_STATE in bot_state:
            self._set_startup_loading(False)
            return
        if time.time() >= getattr(self, "_startup_phase_deadline", 0.0):
            self._set_startup_loading(False)
            return
        self._startup_phase_job = self.after(250, self._poll_startup_phase)

    def _queue_mode_label(self) -> str:
        mode = str(self._queue_mode_var.get() or "historic").lower()
        return "Starter Deck" if mode == "starter" else "Historic"

    def _refresh_queue_mode_label(self) -> None:
        try:
            self._set_canvas_menu_button_text("change_queue", f"Queue: {self._queue_mode_label()}")
        except Exception:
            pass

    def _account_lines_visible(self) -> bool:
        """Whether the Current/Next account lines should occupy space + render.
        Only while the account-switch master toggle is on."""
        try:
            var = getattr(self, "_account_switch_var", None)
            return bool(var is not None and var.get())
        except Exception:
            return False

    def _fallback_next_account(self, current_name: str = "") -> str:
        """Next switch target derived from config (accounts on disk + play order +
        cycle index) so the line shows even while the bot is stopped. Mirrors
        Controller._peek_next_account_name / _perform_account_switch selection."""
        try:
            accounts = self.config_manager.get_managed_accounts() or []
            names = [str(a.get("name", "")).strip() for a in accounts]
            names = [n for n in names if n]
            if not names:
                return ""
            name_to_pos = {}
            for i, nm in enumerate(names):
                name_to_pos.setdefault(nm.casefold(), i)
            custom = []
            for raw in self.config_manager.get_account_play_order():
                pos = name_to_pos.get(str(raw).strip().casefold())
                if pos is not None and pos not in custom:
                    custom.append(pos)
            cycle = self.config_manager.get_account_cycle_index()
            # Skip the account that is already current so we preview the next
            # DIFFERENT account (mirrors Controller._select_next_switch_target).
            current = str(current_name or "").strip().casefold()

            def is_current(i: int) -> bool:
                return bool(current and names[i].casefold() == current)

            if custom:
                order_len = len(custom)
                # Anchor to the current account's slot in the order (mirrors
                # Controller._select_next_switch_target), falling back to the cycle
                # index only when current isn't in the order.
                cur_pos = next((p for p, idx in enumerate(custom) if is_current(idx)), None)
                start = ((cur_pos + 1) % order_len) if cur_pos is not None else (cycle if 0 <= cycle < order_len else 0)
                for step in range(order_len):
                    idx = custom[(start + step) % order_len]
                    if not is_current(idx):
                        return names[idx]
                return names[custom[start]]
            n = len(names)
            cur_idx = next((i for i in range(n) if is_current(i)), None)
            start = ((cur_idx + 1) % n) if cur_idx is not None else (cycle if 0 <= cycle < n else 0)
            for step in range(n):
                idx = (start + step) % n
                if not is_current(idx):
                    return names[idx]
            return names[start]
        except Exception:
            return ""

    # Bounded log scan for the login screenName. Chunked from the END of the file
    # so the LATEST login wins (a re-login appends a newer block), overlapping by
    # more than one authenticateResponse block so a match straddling a chunk
    # boundary is still found. _SCAN_BUDGET caps the worst case: without it a
    # multi-hundred-MB Player.log with no match would be read in full.
    _LOG_SCAN_CHUNK = 1 << 20            # 1 MiB per read
    _LOG_SCAN_OVERLAP = 8192             # bytes re-read across each boundary
    _LOG_SCAN_BUDGET = 32 << 20          # stop after 32 MiB scanned
    _LOGIN_SCREENNAME_RE = re.compile(
        r'"authenticateResponse"\s*:\s*\{[^{}]{0,4000}?"screenName"\s*:\s*"([^"]+)"'
    )

    @classmethod
    def _scan_log_for_login_screenname(cls, path: str) -> str:
        """Latest authenticateResponse screenName in `path`, or "". Reads only as
        much of the file tail as needed (see the constants above) instead of
        slurping it whole -- Player.log routinely reaches tens of MB."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return ""
        if size <= 0:
            return ""
        scanned = 0
        end = size
        with open(path, "rb") as f:
            while end > 0 and scanned < cls._LOG_SCAN_BUDGET:
                start = max(0, end - cls._LOG_SCAN_CHUNK)
                f.seek(start)
                raw = f.read(end - start + (cls._LOG_SCAN_OVERLAP if end < size else 0))
                scanned += len(raw)
                chunk = raw.decode("utf-8", errors="ignore")
                found = cls._LOGIN_SCREENNAME_RE.findall(chunk)
                if found:
                    # Latest within this chunk; chunks are walked newest-first, so
                    # this is the newest in the file.
                    return str(found[-1]).strip()
                if start == 0:
                    break
                end = start
        return ""

    def _fallback_current_account(self) -> str:
        """Best-effort current (logged-in) account from the latest
        authenticateResponse screenName in the Player.log, matched to a configured
        account name. Lets the line show even while the bot is stopped.

        The scan runs on a worker thread and only its RESULT is read here: this is
        called from the Tk poll (i.e. the UI thread), where a multi-MB log read
        would freeze the window for the duration of every refresh. Returns the last
        known value (possibly stale) until a refresh lands -- "" on the first call."""
        now = time.time()
        cached = getattr(self, "_current_acc_log_cache", None)
        if cached is not None and (now - cached[0]) < 10.0:
            return cached[1]
        if getattr(self, "_current_acc_scan_busy", False):
            return cached[1] if cached is not None else ""

        path = ""
        try:
            path = str(self.config_manager.get_log_path() or "").strip()
        except Exception:
            path = ""
        if not path or not os.path.isfile(path):
            self._current_acc_log_cache = (now, "")
            return ""

        self._current_acc_scan_busy = True

        def _worker() -> None:
            screen = ""
            try:
                screen = self._scan_log_for_login_screenname(path)
            except Exception:
                screen = ""
            # Marshal back onto the UI thread: _resolve_screenname_to_alias reads
            # config/status files and the result feeds canvas state.
            def _apply() -> None:
                try:
                    value = self._resolve_screenname_to_alias(screen) if screen else ""
                except Exception:
                    value = ""
                self._current_acc_log_cache = (time.time(), value)
                self._current_acc_scan_busy = False
                # A newly resolved name must reach the overlay without waiting
                # for its account cache to expire.
                self._overlay_accounts = None
            try:
                self.after(0, _apply)
            except Exception:
                self._current_acc_scan_busy = False

        threading.Thread(target=_worker, daemon=True).start()
        return cached[1] if cached is not None else ""

    def _resolve_screenname_to_alias(self, screen: str) -> str:
        """Map an MTGA in-game screenName to the label the user configured for that
        account, so the display is consistent with the switch config. Complete
        names are matched first. A pre-# fallback is used only when that visible
        name belongs to exactly one configured account."""
        screen = str(screen or "").strip()
        if not screen:
            return ""
        screen_key = screen.casefold()
        base_key = screen.split("#", 1)[0].strip().casefold()
        accounts = []
        try:
            accounts = list(self.config_manager.get_managed_accounts() or [])
        except Exception:
            accounts = []
        base_accounts = []
        for account in accounts:
            configured = str(account.get("screen_name") or account.get("name") or "").strip()
            if configured and configured.split("#", 1)[0].strip().casefold() == base_key:
                base_accounts.append(account)
        ambiguous = len(base_accounts) > 1

        live = {}
        persisted = {}
        try:
            value = runtime_status.read_status().get("account_aliases") or {}
            if isinstance(value, dict):
                live = value
        except Exception:
            pass
        try:
            path = str(runtime_file("config", "account_aliases.json"))
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    value = json.load(f)
                if isinstance(value, dict):
                    persisted = value
        except Exception:
            pass

        # Exact matches always precede legacy base-name matches. An ambiguous bare
        # key is ignored even when an old persisted map contains it.
        if "#" in screen or not ambiguous:
            # The configured screen name is user-supplied fact and outranks maps
            # learned by older switch runs.
            for account in accounts:
                configured = str(account.get("screen_name") or "").strip()
                name = str(account.get("name") or "").strip()
                if name and screen_key in (configured.casefold(), name.casefold()):
                    return name
            if "#" not in screen and len(base_accounts) == 1:
                configured_name = str(base_accounts[0].get("name", "")).strip()
                if configured_name:
                    return configured_name
            for mapping in (live, persisted):
                for key, alias in mapping.items():
                    if str(key).strip().casefold() == screen_key and str(alias).strip():
                        return str(alias).strip()

        # Only a genuinely hashtag-less value may use the legacy base-name
        # fallback. A different full discriminator identifies a different account.
        if "#" not in screen and len(base_accounts) == 1:
            for mapping in (live, persisted):
                for key, alias in mapping.items():
                    if str(key).split("#", 1)[0].strip().casefold() == base_key and str(alias).strip():
                        return str(alias).strip()

        # Unknown or ambiguous -> display the log's value without guessing.
        return screen

    def _current_and_next_account(self, status: dict) -> tuple[str, str]:
        """Current (playing now) and next (switch target) account labels."""
        current_acc = str(status.get("current_account") or "")
        next_acc = str(status.get("next_account") or "")
        # Current: prefer the live status.json value. The controller keeps it
        # updated as it ROTATES (so it stays correct after switches and after the
        # bot stops on a later account), and a manual pick writes it too (see
        # _set_current_account). Fall back to the config pin / log only when it's
        # empty (e.g. the very first run before anything is known).
        if current_acc:
            current_acc = self._resolve_screenname_to_alias(current_acc)
        else:
            current_acc = (
                self.config_manager.get_manual_current_account()
                or self._fallback_current_account()
            )
        # Next: use the controller's published value while running; otherwise
        # recompute it from the (resolved) current account.
        if not (self.bot_running and next_acc):
            next_acc = self._fallback_next_account(current_acc)
        return current_acc, next_acc

    # The overlay re-reads status.json every tick; the account labels read
    # config and the accounts folder, so they are refreshed less often.
    _OVERLAY_POLL_MS = 1000
    _OVERLAY_ACCOUNT_REFRESH_SEC = 3.0

    def _setup_game_overlay(self) -> None:
        """Create the info panel over the Arena window (see overlay.py). On
        platforms where it cannot be made invisible to the bot it stays off."""
        c = self.ui_theme["colors"]
        try:
            self._game_overlay = overlay.GameOverlay(
                self,
                colors={
                    "bg": "#1c0703",
                    "accent": "#ffb841",
                    "active": c.get("pill_running_text", "#7CFF7C"),
                    "muted": c.get("text_muted", "#9aa0a6"),
                },
                font_family="Segoe UI",
                scale=self._scale_value,
                title_photo=self._gold_text_photo("Session Info", max(16, self._scale_value(24))),
                quest_title_photo=self._gold_text_photo("Daily Quests", max(14, self._scale_value(20))),
                bg_transparency=self.config_manager.get_game_overlay_bg_transparency(),
            )
        except Exception as exc:
            self._game_overlay = None
            try:
                import bot_logger

                bot_logger.log_info(f"Overlay not shown: {exc}")
            except Exception:
                pass
            return
        if not self._game_overlay.available:
            return
        self.after(self._OVERLAY_POLL_MS, self._poll_game_overlay)

    def _poll_game_overlay(self) -> None:
        panel = getattr(self, "_game_overlay", None)
        if panel is None or not panel.available:
            return
        try:
            status = runtime_status.read_status() or {}
        except Exception:
            status = {}
        try:
            show_acc = self._account_lines_visible()
            current_acc, next_acc = "", ""
            if show_acc:
                now = time.time()
                cached = self._overlay_accounts
                if cached is None or (now - cached[0]) >= self._OVERLAY_ACCOUNT_REFRESH_SEC:
                    cached = (now, *self._current_and_next_account(status))
                    self._overlay_accounts = cached
                current_acc, next_acc = cached[1], cached[2]
            lines = overlay.build_lines(
                status,
                queue_label=self._queue_mode_label(),
                switch_text=self._switch_eta_text,
                show_accounts=show_acc,
                current_account=current_acc,
                next_account=next_acc,
                games=self.session_games,
                wins=self.session_wins,
            )
            # Up while the bot runs (also with this window minimized), and
            # while Settings -> Game Overlay is open, to preview the look.
            panel.update(lines, wanted=bool(self.bot_running or self._overlay_preview_open))
        except Exception:
            pass
        try:
            self.after(self._OVERLAY_POLL_MS, self._poll_game_overlay)
        except Exception:
            pass

    def _toggle_queue_mode(self, _event=None) -> None:
        if self.bot_running:
            # Changing the queue mid-run would desync navigation; ignore while running.
            return
        new_mode = "historic" if str(self._queue_mode_var.get()).lower() == "starter" else "starter"
        self._queue_mode_var.set(new_mode)
        self.config_manager.set_game_mode(new_mode)
        self._refresh_queue_mode_label()
        self._card_canvas.configure(cursor="")

    def _choose_current_account(self, _event=None) -> None:
        """Popup to manually declare which account is logged into MTGA right now.
        Pins it so the (fragile) log-based auto-detect can't override it, fixing
        rotation when the account was changed by hand in MTGA."""
        try:
            accounts = [str(a.get("name", "")).strip() for a in (self.config_manager.get_managed_accounts() or [])]
            accounts = [a for a in accounts if a]
        except Exception:
            accounts = []
        if not accounts:
            return
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Which account is open in MTGA right now?", state="disabled")
        menu.add_command(label="(must match — the bot rotates starting from here)", state="disabled")
        menu.add_separator()
        current = self.config_manager.get_manual_current_account()
        for name in accounts:
            mark = "  ✓" if name.casefold() == current.casefold() else ""
            menu.add_command(label=f"{name}{mark}", command=lambda n=name: self._set_current_account(n))
        try:
            menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            menu.grab_release()

    def _set_current_account(self, label: str) -> None:
        self.config_manager.set_manual_current_account(label)
        controller = getattr(self, "_controller", None)
        if controller is not None:
            # Running: the controller pins it and publishes to status.json.
            try:
                controller.set_current_account_manual(label)
            except Exception:
                pass
        else:
            # Stopped: no controller, so reflect the pick in status.json directly
            # (clearing next so it recomputes) -- the display reads from there.
            try:
                runtime_status.update_status(current_account=label, next_account="")
            except Exception:
                pass
        # Reflect on the overlay at its next tick (drop its account cache).
        self._overlay_accounts = None

    def _toggle_main_topmost(self, _event=None) -> None:
        enabled = not bool(self._main_topmost_var.get())
        self._main_topmost_var.set(enabled)
        self.config_manager.set_ui_windows_topmost(enabled)
        self.apply_window_topmost_mode(enabled)
        self._refresh_main_topmost_state()
        self._card_canvas.configure(cursor="")

    def _refresh_main_topmost_state(self) -> None:
        is_enabled = bool(self._main_topmost_var.get())
        tick_state = "normal" if is_enabled else "hidden"
        self._card_canvas.itemconfigure(self._main_topmost_tick_item, state=tick_state)

    def _toggle_account_switch(self, _event=None) -> None:
        enabled = not bool(self._account_switch_var.get())
        self._account_switch_var.set(enabled)
        self.config_manager.set_account_switch_enabled(enabled)
        # Apply live to a running bot so it takes effect without a restart.
        controller = getattr(self, "_controller", None)
        if controller is not None:
            try:
                controller.set_account_switch_enabled(enabled)
            except Exception:
                pass
        self._refresh_account_switch_state()
        # Recompute the overlay's Current/Next account lines at its next tick.
        self._overlay_accounts = None
        # Reflect immediately in the Current Session switch line.
        self._switch_eta_text = self._get_configured_switch_eta_text()
        self._update_current_session_window()
        self._card_canvas.configure(cursor="")

    def _refresh_account_switch_state(self) -> None:
        is_enabled = bool(self._account_switch_var.get())
        try:
            self._set_canvas_menu_button_text(
                "account_switch", f"Account Switch: {'On' if is_enabled else 'Off'}",
            )
        except Exception:
            pass

    def _manual_login_in_progress(self) -> bool:
        """True while the Account Manager's Log In worker is driving Arena."""
        if getattr(self, "_manual_login_running", False):
            return True
        window = getattr(self, "account_manager_window", None)
        try:
            if window is not None and window.winfo_exists():
                return bool(getattr(window, "_login_running", False))
        except Exception:
            pass
        return False

    def _offer_arena_lowering(self) -> bool:
        """Start found Arena elevated: offer to reopen it at the bot's level.

        True when the offer was taken (the reopen then runs on a worker and
        presses Start itself); False to show the plain integrity error.
        """
        text = (
            "MTG Arena is running as administrator. The launcher does this after it "
            "installs an update, and Windows then discards the bot's clicks.\n\n"
            "Close Arena and reopen it at the normal level now, then start the bot?"
        )
        if not messagebox.askyesno("Arena Integrity", text, parent=self):
            return False
        self._begin_arena_lowering(install_helper=False)
        return True

    def _begin_arena_lowering(self, install_helper: bool) -> None:
        cancel = threading.Event()
        self._arena_restart_cancel = cancel
        self._set_running_state(True)
        self._set_status("Status: Reopening Arena", running=True)
        self._set_startup_loading(True, "Reopening Arena")
        log_path = self.config_manager.get_log_path() or ""
        threading.Thread(
            target=self._arena_lowering_worker,
            args=(log_path, cancel, install_helper),
            name="arena-lowering",
            daemon=True,
        ).start()

    def _arena_lowering_worker(self, log_path: str, cancel, install_helper: bool) -> None:
        import bot_logger
        ok, needs_helper, message = False, False, "Reopening Arena did not finish."
        try:
            if install_helper:
                installed, install_message = arena_elevation.install_helper()
                bot_logger.log_info(f"ARENA_ELEVATION: {install_message}")
                if not installed:
                    message = f"The helper task was not installed: {install_message}."
                    self.after(0, lambda: self._finish_arena_lowering(cancel, False, message))
                    return
            helper = arena_elevation.run_helper if arena_elevation.helper_installed() else None
            state, detail = arena_elevation.lower_arena(log_path, should_stop=cancel.is_set, helper=helper)
            ok = state is not None
            needs_helper = detail == arena_elevation.NEEDS_HELPER
            message = detail if ok else f"Reopening Arena failed: {detail}."
        except Exception as exc:
            message = f"Reopening Arena failed: {exc}"
        self.after(0, lambda: self._finish_arena_lowering(cancel, ok, message, needs_helper))

    def _finish_arena_lowering(self, cancel, ok: bool, message: str, needs_helper: bool = False) -> None:
        import bot_logger
        if cancel.is_set() or self._arena_restart_cancel is not cancel:
            return
        self._arena_restart_cancel = None
        self._set_startup_loading(False)
        self._set_running_state(False)
        if ok:
            bot_logger.log_info(f"ARENA_ELEVATION: {message} Starting the bot.")
            self._start_bot()
            return
        bot_logger.log_error(f"ARENA_ELEVATION: {message}")
        if needs_helper and not arena_elevation.account_can_elevate():
            # A helper task would run as this standard account and could not
            # close Arena either: do not offer something that cannot work.
            messagebox.showerror(
                "Arena Integrity",
                "Windows did not let the bot close the elevated Arena, and this Windows "
                "account is not an administrator, so a helper task cannot do it either.\n\n"
                "Close Arena and open it again yourself, then press Start.",
                parent=self,
            )
            return
        if needs_helper and messagebox.askyesno(
            "Arena Integrity",
            "Windows did not let the bot close the elevated Arena. This happens when "
            "Arena was started by a scheduled task.\n\n"
            "The bot can close it with a small helper task that Windows asks you to "
            "approve once (an admin prompt). The task only closes Arena, and the bot "
            "uses it again later without asking.\n\nInstall the helper and reopen Arena now?",
            parent=self,
        ):
            self._begin_arena_lowering(install_helper=True)
            return
        messagebox.showerror("Arena Integrity", message, parent=self)

    def _start_bot(self):
        if self.bot_running:
            return
        if self._arena_restart_cancel is not None:
            # The restart presses Start itself once Arena is back; Stop cancels it.
            return
        if self._manual_login_in_progress():
            messagebox.showinfo(
                "Account Manager",
                "A manual account login is still running.\n\n"
                "Wait for it to finish (Arena will be signed in), then press Start.",
                parent=self,
            )
            return
        # Windows silently discards input sent from a lower-integrity process to
        # a higher-integrity window, which would make the bot look stuck with no
        # error anywhere. Measured 2026-11-05: a copy of the bot in a folder with
        # a "Low" mandatory label ran at Low against a Medium Arena.
        integrity_problem = arena_integrity_problem()
        if integrity_problem:
            if arena_elevation.arena_is_elevated_above_us() and self._offer_arena_lowering():
                return
            messagebox.showerror("Arena Integrity", integrity_problem, parent=self)
            return

        # Retry the arena setup check for a few seconds: MTGA's game-start /
        # turn-start animations transiently affect settings gear matching (observed
        # settings gear score ~0.71 vs 0.78 threshold during the opening swirl),
        # which would otherwise abort Start if the user presses it while a match
        # animation is playing. The common case (anchors match immediately) still
        # returns on the first attempt with zero added delay. Runs via self.after
        # (not a blocking sleep loop) so the UI stays responsive during retries.
        # The bar goes up first: with retries this check can run for several
        # seconds, and it used to do so with no feedback at all.
        self._set_startup_loading(True, self._STARTUP_TEXT_SETUP)
        self._run_arena_setup_check_async(
            show_success=False,
            attempts=8,
            retry_delay=1.0,
            on_done=self._on_start_bot_setup_check_done,
        )

    def _on_start_bot_setup_check_done(self, setup_ok: bool) -> None:
        resuming = self._resuming_after_arena_restart
        self._resuming_after_arena_restart = False
        kept_deadline = self._arena_restart_play_deadline
        self._arena_restart_play_deadline = None
        if not setup_ok:
            self._set_startup_loading(False)
            return
        self.bot_running = True
        self._play_run_token = object()
        if resuming:
            # An automatic restart keeps the session's deadline; only a Start
            # the user presses opens a new max-play-hours window.
            self._play_deadline = kept_deadline
        else:
            hours = self.config_manager.get_max_play_hours()
            self._play_deadline = time.monotonic() + hours * 3600 if hours else None
        self._poll_play_time_limit(self._play_run_token)
        self._set_running_state(True)
        self._set_startup_loading(True, self._STARTUP_TEXT_CARDS)

        # Start bot in separate thread
        self.bot_thread = threading.Thread(target=self._run_bot, daemon=True)
        self.bot_thread.start()
        self._start_session_watchdog()
        self._update_switch_eta()

    def _check_arena_setup(self):
        self._run_arena_setup_check(show_success=True)

    def _poll_play_time_limit(self, token):
        if not self.bot_running or token is not self._play_run_token:
            return
        with self._controller_lock:
            controller = self._controller
        if controller is not None:
            controller.check_play_time_limit()
        self._play_limit_job = self.after(1000, lambda: self._poll_play_time_limit(token))

    def _finish_controller_run(self, controller, token, reason):
        """Ignore duplicate or retired-run callbacks before stopping or powering off."""
        if not self.bot_running or token is not self._play_run_token:
            return
        with self._controller_lock:
            if self._controller is not controller:
                return
        self._stop_bot()
        if str(reason).startswith("Auto-concede failed:"):
            messagebox.showerror("Bot stopped", str(reason), parent=self)
        if reason == "play time limit reached":
            self._announce_round_complete(time_limit=True)
        elif "account" in str(reason or "").lower() and "complet" in str(reason or "").lower():
            self._announce_round_complete()

    # At most this many unattended Arena restarts per window. A refusal that
    # survives two restarts is not one a third will fix, and a restart loop
    # would hide the problem instead of leaving the bot stopped for a person
    # (or the scheduler) to see.
    _ARENA_RESTART_BUDGET = 2
    _ARENA_RESTART_WINDOW_SEC = 6 * 3600
    _ARENA_RESTART_SETTLE_SEC = 20.0

    def _accept_arena_restart(self, controller, token, reason) -> bool:
        """Controller thread: claim a restart from the budget and schedule it."""
        import bot_logger
        if not self.bot_running or token is not self._play_run_token:
            return False
        now = time.monotonic()
        with self._arena_restart_lock:
            recent = [t for t in self._arena_restart_times
                      if now - t < self._ARENA_RESTART_WINDOW_SEC]
            if len(recent) >= self._ARENA_RESTART_BUDGET:
                self._arena_restart_times = recent
                bot_logger.log_error(
                    f"ARENA_RESTART: not restarting ({reason}); already restarted "
                    f"{len(recent)} time(s) in the last "
                    f"{self._ARENA_RESTART_WINDOW_SEC // 3600} hours. Continuing to back off."
                )
                return False
            recent.append(now)
            self._arena_restart_times = recent
        self.after(0, lambda: self._restart_arena_and_resume(controller, token, reason))
        return True

    def _restart_arena_and_resume(self, controller, token, reason) -> None:
        """Tk thread: stop the session, then restart Arena on a worker thread.

        The whole session is restarted, not just Arena: the bot's log reader
        holds the old Player.log open and Arena starts a new one, so a fresh
        Start is the only way every part of the bot sees the new client. It is
        what a person would do: Stop, restart Arena, Start.

        The restart owns the UI until it settles: Start and the Account
        Manager's Log In stay blocked, and Stop (button, mouse-wheel hotkey or
        closing the window) cancels it before its next step.
        """
        import bot_logger
        if not self.bot_running or token is not self._play_run_token:
            return
        with self._controller_lock:
            if self._controller is not controller:
                return
        log_path = getattr(controller, "_log_path", "") or ""
        account = None
        try:
            name = controller._current_account_config_name()
            if name:
                for entry in controller._load_accounts_from_dirs():
                    if str(entry.get("name", "")).strip() == name:
                        account = entry
                        break
        except Exception as exc:
            bot_logger.log_error(f"ARENA_RESTART: could not look up the current account: {exc}")
        # The session resumes with the play-time deadline it already had; a
        # restart must not hand it a fresh max-play-hours window.
        play_deadline = self._play_deadline
        bot_logger.log_error(f"ARENA_RESTART: {reason}; stopping the session to restart Arena.")
        self._stop_bot()
        cancel = threading.Event()
        self._arena_restart_cancel = cancel
        self._arena_restart_play_deadline = play_deadline
        try:
            # Not "stopped": the scheduler restarts a bot that reports stopped.
            runtime_status.set_mode("arena_restart", bot_state="arena_restart")
            runtime_status.set_intentional_wait(
                arena_process.WINDOW_TIMEOUT_SEC + arena_process.READY_TIMEOUT_SEC + 300,
                "arena_restart",
            )
            runtime_status.set_recovery_reason("arena_restart")
        except Exception:
            pass
        # Start disabled, Stop enabled: Stop now means "cancel the restart".
        self._set_running_state(True)
        self._set_status("Status: Restarting Arena", running=True)
        self._set_startup_loading(True, "Restarting Arena")
        threading.Thread(
            target=self._arena_restart_worker,
            args=(log_path, account, cancel),
            name="arena-restart",
            daemon=True,
        ).start()

    def _cancel_arena_restart(self) -> bool:
        """Tk thread: cancel a running restart. True if there was one."""
        cancel = self._arena_restart_cancel
        if cancel is None:
            return False
        import bot_logger
        cancel.set()
        self._arena_restart_cancel = None
        self._arena_restart_play_deadline = None
        login = self._arena_restart_login
        if login is not None:
            login._stop_requested = True
        bot_logger.log_info("ARENA_RESTART: cancelled by Stop.")
        try:
            runtime_status.clear_intentional_wait()
            runtime_status.set_mode("stopped", bot_state="arena_restart_cancelled")
        except Exception:
            pass
        self._set_startup_loading(False)
        return True

    def _arena_restart_worker(self, log_path: str, account, cancel) -> None:
        ok, message = False, "The Arena restart did not finish."
        try:
            ok, message = self._restart_arena_steps(log_path, account, cancel)
        except Exception as exc:
            message = f"The Arena restart failed: {exc}"
        self.after(0, lambda: self._finish_arena_restart(cancel, ok, message))

    def _finish_arena_restart(self, cancel, ok: bool, message: str) -> None:
        """Tk thread: only the restart that still owns the UI may report back."""
        import bot_logger
        self._arena_restart_login = None
        if cancel.is_set() or self._arena_restart_cancel is not cancel:
            return
        self._arena_restart_cancel = None
        self._set_startup_loading(False)
        self._set_running_state(False)
        if ok:
            bot_logger.log_info(f"ARENA_RESTART: {message} Starting the bot again.")
            self._resume_after_arena_restart()
            return
        self._arena_restart_play_deadline = None
        bot_logger.log_error(f"ARENA_RESTART: {message} The bot stays stopped.")
        try:
            runtime_status.clear_intentional_wait()
            runtime_status.set_mode("stopped", bot_state="arena_restart_failed")
        except Exception:
            pass

    def _restart_arena_steps(self, log_path: str, account, cancel) -> tuple[bool, str]:
        import bot_logger
        from vision.window_locator import mtga_window_process_id
        cancelled = (False, "The restart was cancelled.")
        running = arena_process.mtga_processes()
        exe_path = next((path for _pid, path in running if path), "")
        plan = arena_process.launch_plan(exe_path)
        if plan is None:
            return False, "Could not find how to start Arena (no launcher or game found)."
        bot_logger.log_info(f"ARENA_RESTART: will start Arena with {plan[0]} {plan[1]}.")
        log_before = arena_process.log_identity(log_path) if log_path else None
        if cancel.is_set():
            return cancelled
        if not arena_process.close_arena(should_stop=cancel.is_set):
            return cancelled if cancel.is_set() else (False, "Arena could not be closed.")
        if cancel.is_set():
            return cancelled
        arena_process.start_arena(plan)
        bot_logger.log_info("ARENA_RESTART: Arena started; waiting for it to load.")
        state, message = arena_process.wait_for_client(
            log_path, log_before,
            window_up=lambda: mtga_window_process_id() is not None,
            should_stop=cancel.is_set,
        )
        if state is None:
            return False, message
        bot_logger.log_info(f"ARENA_RESTART: {message}")
        if arena_elevation.arena_is_elevated_above_us():
            # After installing an update the launcher opens Arena as
            # administrator, where the bot's input is silently discarded.
            helper = arena_elevation.run_helper if arena_elevation.helper_installed() else None
            state, message = arena_elevation.lower_arena(
                log_path, should_stop=cancel.is_set, helper=helper)
            if cancel.is_set():
                return cancelled
            if state is None and message == arena_elevation.NEEDS_HELPER \
                    and not arena_elevation.account_can_elevate():
                return False, (
                    "Arena was updated and came back as administrator, and this Windows "
                    "account is not an administrator, so the bot cannot close it. Close "
                    "and reopen Arena, then press Start."
                )
            if state is None and message == arena_elevation.NEEDS_HELPER:
                return False, (
                    "Arena was updated and came back as administrator, and Windows did not "
                    "let the bot close it. Close and reopen Arena, then press Start; press "
                    "Start with Arena still elevated to install the helper task that fixes "
                    "this unattended."
                )
            if state is None:
                return False, f"Arena came back as administrator and reopening it failed: {message}"
            bot_logger.log_info(f"ARENA_RESTART: reopened at the normal level; {message}")
        # Home's own notifications and animations settle first; the bot's
        # popup recovery handles anything still left once it is running.
        if cancel.wait(self._ARENA_RESTART_SETTLE_SEC):
            return cancelled
        if account is None:
            if state == "login":
                return False, (
                    "Arena came back on the login screen, and the account that was "
                    "signed in is not one of the bot's accounts."
                )
            return True, "Arena is back at Home."
        login = Controller(
            log_path=log_path,
            screen_bounds=self.config_manager.get_screen_bounds(),
            click_targets=self.config_manager.get_click_targets(),
            input_backend=self.config_manager.get_input_backend(),
            account_switch_enabled=False,
        )
        self._arena_restart_login = login
        if cancel.is_set():
            return cancelled
        # The Controller constructor resets status.json; say again that this
        # is a restart in progress, not a stopped bot.
        try:
            runtime_status.set_mode("arena_restart", bot_state="arena_restart")
            runtime_status.set_intentional_wait(600, "arena_restart_sign_in")
        except Exception:
            pass
        ok, login_message = login.sign_in_for_manual_play(
            account, on_status=lambda text: bot_logger.log_info(f"ARENA_RESTART: {text}")
        )
        if cancel.is_set():
            return cancelled
        if not ok:
            return False, f"Signing back in failed: {login_message}"
        return True, f"Arena is back and signed in ({login_message})"

    def _resume_after_arena_restart(self) -> None:
        if self.bot_running:
            return
        deadline = self._arena_restart_play_deadline
        if deadline is not None and time.monotonic() >= deadline:
            # The play-time limit ran out during the restart: finish the way
            # an expired limit always does, instead of starting a new window.
            self._arena_restart_play_deadline = None
            try:
                runtime_status.clear_intentional_wait()
                runtime_status.set_mode("stopped", bot_state="play_time_limit")
            except Exception:
                pass
            self._announce_round_complete(time_limit=True)
            return
        # If Start's own setup check refuses, the bot is honestly stopped (and
        # the scheduler's stopped guard can act); a successful Start resets
        # status.json itself.
        try:
            runtime_status.clear_intentional_wait()
            runtime_status.set_mode("stopped", bot_state="arena_restarted")
        except Exception:
            pass
        self._resuming_after_arena_restart = True
        self._start_bot()

    def _run_arena_setup_check_async(
        self, *, show_success: bool, attempts: int = 1, retry_delay: float = 1.0, on_done=None
    ) -> None:
        """Non-blocking equivalent of _run_arena_setup_check: retries are
        scheduled via self.after() instead of time.sleep(), so the Tk main
        thread (which this runs on) never freezes during the retry window."""
        attempts = max(1, int(attempts))
        state = {"attempt": 0}

        def try_once():
            attempt = state["attempt"]
            is_last = attempt == attempts - 1
            try:
                result = run_arena_setup_check(
                    assets_dir=_app_path("assets", "assert"),
                    expected_size=(1920, 1080),
                    # Only persist a debug bundle on the final failed attempt so a
                    # transient animation retry does not spam runtime/debug.
                    write_debug_on_fail=is_last,
                )
            except Exception as exc:
                if is_last:
                    messagebox.showerror(
                        "Arena Setup",
                        f"Arena setup check failed unexpectedly.\n\n{exc}",
                        parent=self,
                    )
                    if on_done is not None:
                        on_done(False)
                    return
                state["attempt"] += 1
                self.after(int(retry_delay * 1000), try_once)
                return

            if result.ok:
                self._handle_arena_setup_success(result, show_success=show_success)
                if on_done is not None:
                    on_done(True)
                return

            if not is_last:
                state["attempt"] += 1
                self.after(int(retry_delay * 1000), try_once)
                return

            self._handle_arena_setup_failure(result)
            if on_done is not None:
                on_done(False)

        try_once()

    def _run_arena_setup_check(self, *, show_success: bool, attempts: int = 1, retry_delay: float = 1.0) -> bool:
        attempts = max(1, int(attempts))
        result = None
        for attempt in range(attempts):
            is_last = attempt == attempts - 1
            try:
                result = run_arena_setup_check(
                    assets_dir=_app_path("assets", "assert"),
                    expected_size=(1920, 1080),
                    # Only persist a debug bundle on the final failed attempt so a
                    # transient animation retry does not spam runtime/debug.
                    write_debug_on_fail=is_last,
                )
            except Exception as exc:
                if is_last:
                    messagebox.showerror(
                        "Arena Setup",
                        f"Arena setup check failed unexpectedly.\n\n{exc}",
                        parent=self,
                    )
                    return False
                time.sleep(retry_delay)
                continue

            if result.ok:
                self._handle_arena_setup_success(result, show_success=show_success)
                return True

            if not is_last:
                # Keep the Tk UI responsive during the retry window instead of a
                # hard blocking sleep, then re-check (animation likely settled).
                try:
                    self.update()
                except Exception:
                    pass
                time.sleep(retry_delay)

        if result is not None:
            self._handle_arena_setup_failure(result)
        return False

    def _handle_arena_setup_success(self, result: ArenaDetectionResult, *, show_success: bool) -> None:
        self._set_status("Status: Arena Ready", running=bool(self.bot_running))
        if not show_success:
            return

        region_text = "unknown"
        if result.region is not None:
            region_text = f"{result.region[0]},{result.region[1]} {result.region[2]}x{result.region[3]}"
        anchor_text = result.matched_anchor or "none"
        messagebox.showinfo(
            "Arena Setup",
            f"{result.message}\n\nRegion: {region_text}\nAnchor: {anchor_text}",
            parent=self,
        )

    def _handle_arena_setup_failure(self, result: ArenaDetectionResult) -> None:
        self._set_status("Status: Arena Setup Failed", running=bool(self.bot_running))

        lines = [result.message]
        lines.append(
            "Required setup: MTGA visible in a fully visible windowed 16:9 size. "
            "Any OS display scaling is supported."
        )
        if result.debug_dir:
            lines.append(f"Debug bundle: {result.debug_dir}")
        messagebox.showerror(
            "Arena Setup",
            "\n\n".join(lines),
            parent=self,
        )

    def _resolve_mtga_data_dir(self) -> str:
        """Called from the bot thread (via Game's data_dir_prompt callback) when
        the bot couldn't auto-detect the MTGA install. Returns a folder path the
        card exporter can use, or "" if the user has none / cancels.

        Without this, a non-standard install location (the original report: a
        user with MTGA installed outside every hard-coded Steam/Wizards path)
        made card-data export silently no-op, so the bot never had card info
        and only ever played mana -- with no visible error pointing at the cause.

        tkinter dialogs must run on the Tk main thread, so the actual prompt is
        marshaled there via `after()` and this method blocks (on the bot thread,
        which is fine) until it completes.
        """
        cached = self.config_manager.get_mtga_data_dir()
        if _looks_like_mtga_data_dir(cached):
            return cached

        result: dict[str, str] = {}
        done = threading.Event()

        def _ask_on_main_thread() -> None:
            try:
                messagebox.showinfo(
                    "MTGA folder not found",
                    "The bot couldn't find your MTG Arena install automatically, "
                    "so it has no card data to make decisions with (it will only "
                    "be able to play lands).\n\n"
                    "Please locate the folder:\n"
                    "  <your MTGA install>\\MTGA_Data\\Downloads\\Raw",
                    parent=self,
                )
                chosen = filedialog.askdirectory(
                    title="Select your MTGA_Data\\Downloads\\Raw folder",
                    parent=self,
                )
                if chosen and not _looks_like_mtga_data_dir(chosen):
                    messagebox.showwarning(
                        "MTGA folder not found",
                        f"That folder doesn't look right (no card database file found in "
                        f"it):\n{chosen}\n\nCard data export will be skipped for now; you "
                        "can try again the next time you start the bot.",
                        parent=self,
                    )
                    chosen = ""
                result["path"] = chosen or ""
            except Exception:
                result["path"] = ""
            finally:
                done.set()

        self.after(0, _ask_on_main_thread)
        # Generous timeout: this is a one-time, user-attended prompt, not a
        # polling loop, so waiting rather than giving up quickly is correct.
        done.wait(timeout=300)
        chosen = result.get("path", "")
        if chosen:
            self.config_manager.set_mtga_data_dir(chosen)
        return chosen

    def _run_bot(self):
        token = self._play_run_token
        deadline = self._play_deadline
        try:
            import bot_logger
            log_path = self.config_manager.get_log_path()
            click_targets = self.config_manager.get_click_targets()
            screen_bounds = self.config_manager.get_screen_bounds()
            input_backend = self.config_manager.get_input_backend()
            account_switch_minutes = self.config_manager.get_account_switch_minutes()
            account_switch_mode = self.config_manager.get_account_switch_mode()
            account_switch_main_quests = self.config_manager.get_account_switch_main_quests()
            account_switch_quest_target = self.config_manager.get_account_switch_quest_target()
            account_switch_quests_to_complete = (
                self.config_manager.get_account_switch_quests_to_complete()
            )
            account_switch_daily_wins = self.config_manager.get_account_switch_daily_wins()
            account_switch_750_only = self.config_manager.get_account_switch_750_only()
            account_cycle_index = self.config_manager.get_account_cycle_index()
            account_play_order = self.config_manager.get_account_play_order()
            game_mode = self.config_manager.get_game_mode()
            gold_per_win = self.config_manager.get_gold_per_win()
            account_switch_enabled = self.config_manager.get_account_switch_enabled()
            auto_concede_stalled_matches = self.config_manager.get_auto_concede_stalled_matches()
            preferred_starter_deck = self.config_manager.get_preferred_starter_deck()
            preferred_historic_deck = self.config_manager.get_preferred_historic_deck()
            only_grind_preferred_deck = self.config_manager.get_only_grind_preferred_deck()
            bot_logger.log_info(
                "UI start: init controller log_path={} screen_bounds={} input_backend={} account_switch_minutes={} game_mode={}".format(
                    log_path,
                    screen_bounds,
                    input_backend,
                    account_switch_minutes,
                    game_mode,
                )
            )
            controller = Controller(log_path=log_path, screen_bounds=screen_bounds,
                                   click_targets=click_targets, input_backend=input_backend,
                                   account_switch_minutes=account_switch_minutes,
                                   account_switch_mode=account_switch_mode,
                                   account_switch_main_quests=account_switch_main_quests,
                                   account_switch_quest_target=account_switch_quest_target,
                                   account_switch_quests_to_complete=account_switch_quests_to_complete,
                                   account_switch_daily_wins=account_switch_daily_wins,
                                   account_switch_750_only=account_switch_750_only,
                                   account_cycle_index=account_cycle_index,
                                   account_play_order=account_play_order,
                                   game_mode=game_mode,
                                   gold_per_win=gold_per_win,
                                   account_switch_enabled=account_switch_enabled,
                                   auto_concede_stalled_matches=auto_concede_stalled_matches,
                                   preferred_starter_deck=preferred_starter_deck,
                                   preferred_historic_deck=preferred_historic_deck,
                                   only_grind_preferred_deck=only_grind_preferred_deck,
                                   daily_reset_utc_hour=self.config_manager.get_daily_reset_utc_hour())
            if not self.bot_running or token is not self._play_run_token:
                return
            controller.set_play_deadline(deadline)
            self._publish_controller(controller)
            controller.set_stop_bot_callback(
                lambda reason=None: self.after(
                    0, lambda: self._finish_controller_run(controller, token, reason)))
            if hasattr(controller, "set_arena_restart_callback") and arena_process.supported():
                controller.set_arena_restart_callback(
                    lambda reason=None: self._accept_arena_restart(controller, token, reason))
            # Follow the controller's startup phases from here on. game.start()
            # below already reads the quests (clicking Home) and checks the
            # reroll, which takes ~40 s; polling only after it returned left the
            # bar on "Loading card data" for all of that. Not earlier: the
            # Controller constructor is what resets status.json, and before that
            # the poll would read the previous session's phase and IN_GAME state.
            self.after(0, self._start_poll_startup_phase)
            # Seed the manually-pinned current account (if the user set one), so
            # rotation starts from the right place even when the log-based detect
            # would get it wrong.
            manual_cur = self.config_manager.get_manual_current_account()
            if manual_cur:
                try:
                    # Seeded (not a fresh user action): the pinned account may no
                    # longer be the one loaded now, so let the live login correct it.
                    controller.set_current_account_manual(manual_cur, seeded=True)
                except Exception:
                    pass
            # Forge is asked first while "Enable Forge Engine" is ticked; with
            # it unticked this is the bot's own DummyAI, unchanged.
            ai = ForgeEngine.make_ai(DummyAI(), self.config_manager.get_forge_engine_enabled)
            with self._controller_lock:
                if not self.bot_running or token is not self._play_run_token:
                    return
                game = Game(
                    controller, ai, data_dir_prompt=self._resolve_mtga_data_dir,
                    match_timeout_minutes=self.config_manager.get_match_timeout_minutes())
                self.game = game
            bot_logger.log_info("UI start: game.start() begin")
            game.start()
            if not self.bot_running or token is not self._play_run_token:
                return
            bot_logger.log_info("UI start: game.start() completed")
            # The queue thread now navigates Arena for ~15-20 s before the first
            # match. The bar stays up for that, relabelled from status.json by the
            # poll started above, which also hides it once the bot is playing.

            # Wrap match end callback so we can update session stats and still
            # restart games. Game.on_match_end owns the duplicate suppression and
            # reports whether this signal actually claimed the match end, so the
            # session counters must run AFTER it and only when it returns True --
            # counting first would let duplicate signals inflate games/wins.
            def _on_match_end(won=None):
                claimed = False
                try:
                    if self.game:
                        claimed = self.game.on_match_end(won)
                except TypeError:
                    if self.game:
                        claimed = self.game.on_match_end()
                # Older Game versions returned None; treat that as "claimed" so the
                # counters keep working instead of silently freezing at zero.
                if self.game and claimed is not False:
                    self.session_games += 1
                    if won is True:
                        self.session_wins += 1
                    self.after(0, self._update_current_session_window)

            controller.set_match_end_callback(_on_match_end)

            # Keep running while bot is active
            while self.bot_running and token is self._play_run_token:
                import time
                time.sleep(1)

        except Exception as e:
            err_msg = str(e)
            try:
                import bot_logger
                bot_logger.log_error(f"UI start failed: {err_msg}")
            except Exception:
                pass
            self.after(0, lambda msg=err_msg: self._handle_bot_error(msg)
                       if token is self._play_run_token and self.bot_running else None)

    def _announce_round_complete(self, *, time_limit=False):
        """Announce a finished round or run deadline with a cancellable shutdown."""
        import bot_logger

        title = "Play time limit reached" if time_limit else "Round complete"
        text = (
            "All configured accounts have finished their daily quests.\n\n"
            "The bot stopped because there are no more accounts to play."
        )
        if time_limit:
            text = "The maximum play time was reached.\n\nThe bot has stopped. Any match in progress was allowed to finish."
        try:
            wants_shutdown = time_limit or bool(
                self.config_manager.get_shutdown_pc_when_round_complete()
            )
        except Exception:
            wants_shutdown = False
        if not wants_shutdown:
            messagebox.showinfo(title, text, parent=self)
            return
        delay = shutdown_scheduler.DEFAULT_DELAY_SEC
        if not shutdown_scheduler.schedule_shutdown(
            delay, comment=("Burning Lotus: maximum play time reached." if time_limit
                            else "Burning Lotus: all accounts finished their dailies.")
        ):
            # Never silently swallow this: the user went to bed expecting the
            # machine to be off, and it will not be.
            bot_logger.log_error(
                ("PLAY_TIME_LIMIT_SHUTDOWN_FAILED" if time_limit else "ROUND_COMPLETE_SHUTDOWN_FAILED")
                + ": could not schedule the shutdown."
            )
            messagebox.showwarning(
                title,
                text + "\n\nThe automatic shutdown could NOT be started -- "
                "please power the PC off yourself.",
                parent=self,
            )
            return
        bot_logger.log_info(
            f"{title}: PC shutdown scheduled in {delay}s."
        )
        cancel = messagebox.askyesno(
            title + " - shutting down",
            text
            + f"\n\nThis PC will shut down in {delay // 60} minutes.\n\n"
            "Cancel the shutdown?",
            parent=self,
        )
        if cancel:
            if shutdown_scheduler.cancel_shutdown():
                bot_logger.log_info("Scheduled shutdown cancelled by the user.")
                messagebox.showinfo("Cancelled", "The PC will stay on.", parent=self)
            else:
                try:
                    hint = shutdown_scheduler.cancel_command_hint()
                except Exception:
                    hint = "shutdown /a"
                messagebox.showwarning(
                    "Could not cancel",
                    "The shutdown could not be cancelled. Run "
                    f"'{hint}' in a terminal to stop it.",
                    parent=self,
                )

    def _handle_bot_error(self, error_msg):
        self._stop_bot()
        messagebox.showerror("Bot Error", f"An error occurred:\n{error_msg}")

    def _start_session_watchdog(self):
        """Launch the read-only session watchdog as a detached child.

        It observes bot.log / status.json and writes evidence under runtime/
        (history.log, alerts.log, per-match records, stall black boxes). It never
        touches input, so it is safe alongside the in-process bot. Failure to
        start must never block the bot, hence the broad guard."""
        try:
            import subprocess

            if getattr(sys, "frozen", False):
                # In a packaged .exe `python -m tools.session_watchdog` is not
                # available and sys.executable is the app itself -- launching it
                # would spawn a second UI instance, not the watchdog. No-op here.
                return
            if self._watchdog_proc is not None and self._watchdog_proc.poll() is None:
                return  # already running
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._watchdog_proc = subprocess.Popen(
                [sys.executable, "-m", "tools.session_watchdog",
                 "--parent-pid", str(os.getpid())],
                cwd=os.path.dirname(os.path.abspath(__file__)),
                creationflags=creationflags,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            self._watchdog_proc = None
            try:
                import bot_logger

                bot_logger.log_error(f"Session watchdog failed to start: {exc}")
            except Exception:
                pass

    def _stop_session_watchdog(self):
        proc = self._watchdog_proc
        self._watchdog_proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                # Ask for a graceful final flush first (so the last match's log
                # lines are consumed and recorded); only hard-kill if it does not
                # exit promptly. The UI stays alive on Stop, so the watchdog's
                # parent-pid exit path does not apply here -- hence the sentinel.
                try:
                    runtime_file("analysis", "watchdog.stop").write_text("stop", encoding="utf-8")
                except Exception:
                    pass
                try:
                    proc.wait(timeout=4)
                except Exception:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
        except Exception:
            pass

    def _stop_bot(self):
        if getattr(self, "_arena_restart_cancel", None) is not None and self._cancel_arena_restart():
            self._set_running_state(False)
            return
        self.bot_running = False
        self._play_run_token = None
        job = self.__dict__.get("_play_limit_job")
        if job is not None:
            self.after_cancel(job)
            self._play_limit_job = None

        if self.game:
            try:
                self.game.stop()
            except:
                pass
            self.game = None

        self._stop_session_watchdog()
        self._set_running_state(False)
        self._set_startup_loading(False)
        with self._controller_lock:
            self._controller = None

    def _publish_controller(self, controller) -> None:
        """Publish a controller and reconcile settings atomically with toggles."""
        with self._controller_lock:
            self._controller = controller
            enabled = self.config_manager.get_auto_concede_stalled_matches()
            controller.set_auto_concede_stalled_matches(enabled)
            if hasattr(controller, "set_deck_preferences"):
                controller.set_deck_preferences(
                    preferred_starter_deck=self.config_manager.get_preferred_starter_deck(),
                    preferred_historic_deck=self.config_manager.get_preferred_historic_deck(),
                    only_grind_preferred_deck=self.config_manager.get_only_grind_preferred_deck(),
                )
            _apply_forge_engine(controller, self.config_manager)

    def _set_deck_preferences(
        self,
        preferred_starter: str,
        preferred_historic: str,
        only_grind: bool,
    ) -> None:
        """Persist and update live deck preferences on running controller."""
        with self._controller_lock:
            self.config_manager.set_preferred_starter_deck(preferred_starter)
            self.config_manager.set_preferred_historic_deck(preferred_historic)
            self.config_manager.set_only_grind_preferred_deck(only_grind)
            controller = self._controller
            if controller is not None and hasattr(controller, "set_deck_preferences"):
                controller.set_deck_preferences(
                    preferred_starter_deck=preferred_starter,
                    preferred_historic_deck=preferred_historic,
                    only_grind_preferred_deck=only_grind,
                )

    def _set_forge_engine_enabled(self, enabled: bool) -> bool:
        """Persist and apply "Enable Forge Engine" as one operation."""
        with self._controller_lock:
            self.config_manager.set_forge_engine_enabled(enabled)
            persisted = bool(self.config_manager.get_forge_engine_enabled())
            controller = self._controller
            if controller is not None or not persisted:
                _apply_forge_engine(controller, self.config_manager)
            return persisted

    def _set_match_timeout_minutes(self, minutes: int) -> int:
        with self._controller_lock:
            self.config_manager.set_match_timeout_minutes(minutes)
            persisted = self.config_manager.get_match_timeout_minutes()
            if self.game is not None:
                self.game.set_match_timeout_minutes(persisted)
            return persisted

    def _set_auto_concede_stalled_matches(self, enabled: bool) -> bool:
        """Persist and apply the live recovery setting as one operation."""
        with self._controller_lock:
            self.config_manager.set_auto_concede_stalled_matches(enabled)
            persisted = bool(self.config_manager.get_auto_concede_stalled_matches())
            controller = self._controller
            if controller is not None and hasattr(controller, "set_auto_concede_stalled_matches"):
                controller.set_auto_concede_stalled_matches(persisted)
            return persisted

    def _open_calibration(self):
        CalibrationWindow(self, self.config_manager)

    def _open_calibration_window(self, spawn_xy: tuple[int, int] | None = None, on_close=None):
        CalibrationWindow(
            self,
            self.config_manager,
            spawn_xy=spawn_xy,
            on_close=on_close,
        )

    def _open_current_session(self):
        gap_px = int(self.winfo_fpixels("5m"))
        self.update_idletasks()
        target_x = int(self.winfo_x())
        target_y = int(self.winfo_rooty() + self.winfo_height() + gap_px)
        if self.current_session_window and self.current_session_window.winfo_exists():
            try:
                w = int(self.current_session_window.winfo_width() or self.current_session_window.winfo_reqwidth())
                h = int(self.current_session_window.winfo_height() or self.current_session_window.winfo_reqheight())
                max_x = max(0, self.winfo_screenwidth() - w)
                max_y = max(0, self.winfo_screenheight() - h)
                x = min(max(0, target_x), max_x)
                y = min(max(0, target_y), max_y)
                self.current_session_window.geometry(f"{w}x{h}+{x}+{y}")
            except Exception:
                pass
            self.current_session_window.lift()
            self.current_session_window.focus_force()
            return
        self.current_session_window = CurrentSessionWindow(
            self,
            self.session_games,
            self.session_wins,
            spawn_xy=(target_x, target_y),
        )
        self.current_session_window.update_stats(self.session_games, self.session_wins, self._switch_eta_text)
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())

    def _update_current_session_window(self):
        if self.current_session_window and self.current_session_window.winfo_exists():
            self.current_session_window.update_stats(self.session_games, self.session_wins, self._switch_eta_text)

    def _open_account_manager(self):
        """Open the balance table, or bring the existing one back to the front.

        The window reads Player.log itself, so it opens with the bot stopped and
        needs no Controller.
        """
        if self.account_manager_window and self.account_manager_window.winfo_exists():
            try:
                self.account_manager_window.lift()
                self.account_manager_window.focus_force()
            except Exception:
                pass
            return
        gap_px = int(self.winfo_fpixels("5m"))
        self.update_idletasks()
        target_x = int(self.winfo_x())
        target_y = int(self.winfo_rooty() + self.winfo_height() + gap_px)
        self.account_manager_window = AccountManagerWindow(
            self,
            self.config_manager,
            spawn_xy=(target_x, target_y),
        )
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())

    def _open_settings(self):
        if self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.lift()
            self.settings_window.focus_force()
            return
        self.settings_window = SettingsWindow(self, self.config_manager)
        try:
            self._last_settings_xy = self._read_window_xy(self.settings_window)
            self.settings_window.bind(
                "<Configure>",
                lambda _e: setattr(
                    self,
                    "_last_settings_xy",
                    self._read_window_xy(self.settings_window),
                ),
                add="+",
            )
        except Exception:
            pass
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())

    def _open_ui_settings(self, spawn_xy: tuple[int, int] | None = None, on_close=None):
        if self.ui_settings_window and self.ui_settings_window.winfo_exists():
            if spawn_xy is not None:
                try:
                    x, y = int(spawn_xy[0]), int(spawn_xy[1])
                    w = int(self.ui_settings_window.winfo_width() or self.ui_settings_window.winfo_reqwidth())
                    h = int(self.ui_settings_window.winfo_height() or self.ui_settings_window.winfo_reqheight())
                    max_x = max(0, self.winfo_screenwidth() - w)
                    max_y = max(0, self.winfo_screenheight() - h)
                    x = min(max(0, x), max_x)
                    y = min(max(0, y), max_y)
                    self.ui_settings_window.geometry(f"{w}x{h}+{x}+{y}")
                except Exception:
                    pass
            if on_close is not None:
                try:
                    self.ui_settings_window._on_close_callback = on_close
                except Exception:
                    pass
            self.ui_settings_window.lift()
            self.ui_settings_window.focus_force()
            return
        self.ui_settings_window = UISettingsWindow(
            self,
            self.config_manager,
            spawn_xy=spawn_xy,
            on_close=on_close,
        )
        self.apply_window_topmost_mode(self.config_manager.get_ui_windows_topmost())

    def _update_switch_eta(self):
        if not self.bot_running:
            return
        controller = getattr(self, "_controller", None)
        if controller is None:
            # Shouldn't normally happen while bot_running, but fall back to the
            # configured (on-disk) values defensively.
            self._switch_eta_text = self._get_configured_switch_eta_text()
            self._update_current_session_window()
            self.after(10000, self._update_switch_eta)
            return
        try:
            mode = controller.get_account_switch_mode()
        except Exception:
            mode = "time"
        if self._live_switch_disabled(controller):
            self._switch_eta_text = "Account switch: off"
        elif mode == "quests":
            # Quests mode has no time countdown; show that it is on + thresholds.
            self._switch_eta_text = self._live_quests_switch_label(controller)
        else:
            minutes = 0
            try:
                remaining_sec = controller.get_account_switch_remaining_sec()
                minutes = int((remaining_sec + 59) / 60) if remaining_sec > 0 else 0
            except Exception:
                minutes = 0
            self._switch_eta_text = f"{minutes} Min till Account Switch"
        self._update_current_session_window()
        self.after(10000, self._update_switch_eta)


class CurrentSessionWindow(tk.Toplevel):
    def __init__(self, parent, games: int, wins: int, spawn_xy: tuple[int, int] | None = None):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self.title("Current Session")
        width, height = self._s(460), self._s(320)
        parent.update_idletasks()
        if spawn_xy is not None:
            x, y = int(spawn_xy[0]), int(spawn_xy[1])
        else:
            gap_px = int(parent.winfo_fpixels("5m"))  # ~5 mm
            x = parent.winfo_x()
            y = parent.winfo_rooty() + parent.winfo_height() + gap_px
        max_x = max(0, self.winfo_screenwidth() - width)
        max_y = max(0, self.winfo_screenheight() - height)
        x = min(max(0, x), max_x)
        y = min(y, max_y)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.configure(bg="#0F1115")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))
        self._theme = {
            "bg": "#0F1115",
            "text": "#E7EAF0",
            "text_muted": "#B8A9AE",
            "value": "#F7E5B1",
            "card_bg": "#320a02",
            "card_border": "#ff9318",
            "card_body": "#ffb841",
        }
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_canvas_item = None
        self._stats_panel_photo = None
        self._stats_panel_size = (0, 0)
        # Window geometry we preserve while growing the height to fit the
        # per-account gold list.
        self._win_x, self._win_y, self._win_w = x, y, width
        # Per-account farmed gold, list of (screenName, gold), polled from
        # status.json, plus the screenName -> configured alias map.
        self._gold_rows: list[tuple[str, int]] = []
        self._gold_aliases: dict[str, str] = {}
        # Quests completed and wins banked today per account (daily_progress),
        # shown beside the gold: the switch decision counts them for the day, so
        # the panel shows the same numbers the bot is acting on.
        self._quests_today: dict[str, int] = {}
        self._wins_today: dict[str, int] = {}
        # The account playing right now (status.json, alias form), so its row can
        # be drawn bold.
        self._current_account = ""
        # One text item per account row: a single item cannot mix font weights,
        # and the current account's row is bold.
        self._gold_row_items: list[int] = []
        self._gold_panel_photo = None
        self._gold_panel_size = (0, 0)
        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", self._on_canvas_resize_background)

        self._stats_panel_item = self._canvas.create_image(0, 0, anchor="nw")
        self._stats_text_item = self._canvas.create_text(
            0,
            0,
            text="",
            font=("Segoe UI", 11),
            anchor="nw",
            justify="left",
            fill=self._theme["card_body"],
        )
        # Per-account gold list: a title, a framed panel, and its text rows.
        self._gold_panel_item = self._canvas.create_image(0, 0, anchor="nw")
        self._gold_title_item = self._canvas.create_text(
            0, 0, text="Per account: gold farmed, wins and quests today", font=("Segoe UI", 11, "bold"),
            anchor="nw", fill=self._theme["card_border"],
        )
        # The column header line; the account rows below it are their own items
        # (see _gold_row_items) so the signed-in account can be bold.
        self._gold_text_item = self._canvas.create_text(
            0, 0, text="No gold farmed yet.", font=("Consolas", 10), anchor="nw",
            justify="left", fill=self._theme["card_body"],
        )
        self._back_btn = None

        self._load_background_image()
        self.bind("<Configure>", self._on_resize_background)
        self._create_back_button()

        self.update_stats(games, wins, "Account switch: off")
        self.after(40, self._refresh_scene)
        self.after(160, self._refresh_scene)
        self._poll_gold()

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _font(self, base: int, *, bold: bool = False, mono: bool = False) -> tuple:
        # Fonts must scale with the UI like the boxes do; fixed sizes overflow the
        # scaled panels at ui_scale < 1 (text spills over / overlaps).
        family = "Consolas" if mono else "Segoe UI"
        size = max(8, int(round(base * float(self._ui_scale))))
        return (family, size, "bold") if bold else (family, size)

    def _load_background_image(self):
        self._bg_source_image = None
        for path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(path):
                continue
            try:
                with Image.open(path) as image:
                    self._bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _on_resize_background(self, event=None):
        if event is not None and event.widget is not self:
            return
        self._refresh_scene()

    def _on_canvas_resize_background(self, event=None):
        if event is not None and event.widget is not self._canvas:
            return
        self._refresh_scene()

    def _refresh_scene(self):
        self._refresh_background()
        self._layout_scene()

    def _refresh_background(self):
        if self._bg_source_image is None:
            return
        width = max(2, self._canvas.winfo_width())
        height = max(2, self._canvas.winfo_height())
        try:
            fitted = ImageOps.fit(
                self._bg_source_image,
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            self._bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_canvas_item is None:
                self._bg_canvas_item = self._canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            else:
                self._canvas.coords(self._bg_canvas_item, 0, 0)
                self._canvas.itemconfigure(self._bg_canvas_item, image=self._bg_photo)
            self._canvas.tag_lower(self._bg_canvas_item)
        except Exception:
            pass

    def _create_back_button(self):
        parent_ui = getattr(self, "master", None)
        skins = None
        if parent_ui is not None:
            skins_all = getattr(parent_ui, "_button_skins", {})
            skins = skins_all.get("Secondary.TButton")
            if skins is None and skins_all:
                skins = next(iter(skins_all.values()))
        if not skins:
            return

        tag = "current_session_back_btn"
        bg_item = self._canvas.create_image(0, 0, anchor="n", image=skins["normal"], tags=(tag,))
        text_item = self._canvas.create_text(
            0,
            0,
            text="Close",
            fill="#F2F6FF",
            font=("Segoe UI", 11, "bold"),
            anchor="center",
            tags=(tag,),
        )
        self._back_btn = {
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "hover": False,
            "pressed": False,
            "enabled": True,
            "width": int(skins["normal"].width()),
            "height": int(skins["normal"].height()),
        }
        self._canvas.tag_bind(tag, "<Enter>", self._on_back_enter)
        self._canvas.tag_bind(tag, "<Leave>", self._on_back_leave)
        self._canvas.tag_bind(tag, "<ButtonPress-1>", self._on_back_press)
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", self._on_back_release)
        self._refresh_back_button_state()

    def _render_stats_panel(self, width: int, height: int):
        if width <= 2 or height <= 2:
            return
        if self._stats_panel_photo is not None and self._stats_panel_size == (width, height):
            return

        panel = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(panel)
        # Match button skin transparency behavior (alpha 210 on dark red base).
        draw.rectangle((0, 0, width - 1, height - 1), fill=(50, 10, 2, 210), outline=(255, 147, 24, 255), width=3)
        self._stats_panel_photo = ImageTk.PhotoImage(panel)
        self._stats_panel_size = (width, height)
        self._canvas.itemconfigure(self._stats_panel_item, image=self._stats_panel_photo)

    def _render_gold_panel(self, width: int, height: int):
        if width <= 2 or height <= 2:
            return
        if self._gold_panel_photo is not None and self._gold_panel_size == (width, height):
            return
        panel = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(panel)
        draw.rectangle((0, 0, width - 1, height - 1), fill=(50, 10, 2, 210), outline=(255, 147, 24, 255), width=3)
        self._gold_panel_photo = ImageTk.PhotoImage(panel)
        self._gold_panel_size = (width, height)
        self._canvas.itemconfigure(self._gold_panel_item, image=self._gold_panel_photo)

    @staticmethod
    def _count_for(counts: dict[str, int], *keys: str | None) -> int:
        """One stored tally for the first of `keys` that names an entry.

        The tally is keyed by the Arena name the log carries; a row may be keyed
        by the same screenName or only reachable through its configured alias, so
        both spellings are tried, case-insensitively.
        """
        for key in keys:
            if not key:
                continue
            if key in counts:
                return int(counts[key] or 0)
            lowered = str(key).casefold()
            for stored, value in counts.items():
                if str(stored).casefold() == lowered:
                    return int(value or 0)
        return 0

    def _quests_for(self, screen_name: str) -> int:
        """Quests completed today for one row, by screenName or its alias."""
        return self._count_for(
            self._quests_today, screen_name, self._gold_aliases.get(screen_name)
        )

    def _wins_for(self, screen_name: str) -> int:
        """Wins banked today for one row, by screenName or its alias."""
        return self._count_for(
            self._wins_today, screen_name, self._gold_aliases.get(screen_name)
        )

    def _is_current_row(self, screen_name: str) -> bool:
        """Whether this row is the account the bot is playing right now.

        status.json publishes the current account in alias form, so match it the
        same way the counters are matched: the row's screenName or its alias.
        """
        current = str(self._current_account or "").strip().casefold()
        if not current:
            return False
        for key in (screen_name, self._gold_aliases.get(screen_name)):
            if key and str(key).strip().casefold() == current:
                return True
        return False

    def _gold_lines(self) -> list[tuple[str, bool]]:
        """The header line and one line per account, with its bold flag.

        Rows rather than one string because the account playing right now is
        drawn bold, and a single canvas text item cannot mix weights.
        """
        if not self._gold_rows:
            return [("No gold farmed yet.", False)]
        # Fixed-width columns: account name, gold farmed, wins and quests today.
        # Prefer the configured alias; fall back to the raw screenName.
        label_w = 22
        lines = [
            (f"{'Account':<{label_w}} {'Gold':>7} {'Wins':>5} {'Quests':>7}", False)
        ]
        for screen_name, gold in self._gold_rows:
            name = str(self._gold_aliases.get(screen_name) or screen_name)
            if len(name) > label_w:
                name = name[: label_w - 1] + "…"
            lines.append(
                (
                    f"{name:<{label_w}} {int(gold):>7} {self._wins_for(screen_name):>5} "
                    f"{self._quests_for(screen_name):>7}",
                    self._is_current_row(screen_name),
                )
            )
        return lines

    def _gold_text_block(self) -> str:
        """The whole block as one string, for tests and callers that want it whole."""
        return "\n".join(text for text, _current in self._gold_lines())

    def _sync_gold_rows(self, font, current_font) -> list[tuple[str, bool]]:
        """Keep one canvas item per account row in step with the data.

        The header keeps its own item; each account gets another so the one being
        played right now can be bold. Returns the lines that were drawn.
        """
        lines = self._gold_lines()
        wanted = len(lines) - 1
        while len(self._gold_row_items) > wanted:
            self._canvas.delete(self._gold_row_items.pop())
        while len(self._gold_row_items) < wanted:
            self._gold_row_items.append(
                self._canvas.create_text(
                    0, 0, text="", font=font, anchor="nw", justify="left",
                    fill=self._theme["card_body"],
                )
            )
        self._canvas.itemconfigure(self._gold_text_item, text=lines[0][0], font=font)
        for (text, is_current), item in zip(lines[1:], self._gold_row_items):
            self._canvas.itemconfigure(
                item, text=text, font=current_font if is_current else font
            )
        return lines

    def _poll_gold(self):
        if not self.winfo_exists():
            return
        try:
            status = runtime_status.read_status() or {}
            gold = status.get("gold_farmed") or {}
            aliases = status.get("account_aliases") or {}
            current = str(status.get("current_account") or "")
            if isinstance(gold, dict):
                rows = [(str(k), int(v or 0)) for k, v in gold.items()]
                # Highest gold first, then alphabetical for stability.
                rows.sort(key=lambda kv: (-kv[1], kv[0].casefold()))
                aliases = {str(k): str(v) for k, v in aliases.items()} if isinstance(aliases, dict) else {}
                try:
                    daily = daily_progress.snapshot() or {}
                    quests = {
                        str(name): int((entry or {}).get("quests") or 0)
                        for name, entry in daily.items()
                    }
                    wins = {
                        str(name): int((entry or {}).get("wins") or 0)
                        for name, entry in daily.items()
                    }
                except Exception:
                    quests, wins = {}, {}
                if (
                    rows != self._gold_rows
                    or aliases != self._gold_aliases
                    or quests != self._quests_today
                    or wins != self._wins_today
                    or current != self._current_account
                ):
                    self._gold_rows = rows
                    self._gold_aliases = aliases
                    self._quests_today = quests
                    self._wins_today = wins
                    self._current_account = current
                    self._layout_scene()
        except Exception:
            pass
        try:
            self.after(2500, self._poll_gold)
        except Exception:
            pass

    def _refresh_back_button_state(self):
        btn = self._back_btn
        if not btn:
            return
        if not btn["enabled"]:
            state_key = "disabled"
            text_color = "#A5AFBF"
        elif btn["pressed"]:
            state_key = "pressed"
            text_color = "#FFFFFF"
        elif btn["hover"]:
            state_key = "hover"
            text_color = "#FFFFFF"
        else:
            state_key = "normal"
            text_color = "#F2F6FF"
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state_key])
        self._canvas.itemconfigure(btn["text_item"], fill=text_color)

    def _on_back_enter(self, _event=None):
        btn = self._back_btn
        if not btn or not btn["enabled"]:
            return
        self._canvas.configure(cursor="hand2")
        btn["hover"] = True
        self._refresh_back_button_state()

    def _on_back_leave(self, _event=None):
        btn = self._back_btn
        if not btn:
            return
        self._canvas.configure(cursor="")
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_back_button_state()

    def _on_back_press(self, _event=None):
        btn = self._back_btn
        if not btn or not btn["enabled"]:
            return
        btn["pressed"] = True
        self._refresh_back_button_state()

    def _on_back_release(self, _event=None):
        btn = self._back_btn
        if not btn:
            return
        should_close = bool(btn["enabled"] and btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_back_button_state()
        if should_close:
            self.destroy()

    def _layout_scene(self):
        if not self._canvas or not self._canvas.winfo_exists():
            return
        s = self._s
        pad = s(14)
        inner = s(10)

        # Scale every font with the UI, then size boxes from the REAL line height
        # (fixed fonts + scaled boxes = overlap at ui_scale < 1).
        stats_font = self._font(11)
        title_font = self._font(11, bold=True)
        gold_font = self._font(10, mono=True)
        gold_current_font = self._font(10, bold=True, mono=True)
        self._canvas.itemconfigure(self._stats_text_item, font=stats_font)
        self._canvas.itemconfigure(self._gold_title_item, font=title_font)
        gold_lines = self._sync_gold_rows(gold_font, gold_current_font)
        sf = tkfont.Font(font=stats_font)
        gf = tkfont.Font(font=gold_font)
        gcf = tkfont.Font(font=gold_current_font)
        tf = tkfont.Font(font=title_font)
        stats_lh = sf.metrics("linespace")
        # A bold row must not make the panel jump, so every row uses the taller
        # of the two line heights.
        gold_lh = max(gf.metrics("linespace"), gcf.metrics("linespace"))
        title_lh = tf.metrics("linespace")

        # Size the window WIDTH to the widest actual line so nothing is clipped
        # (the switch line "Account switch: on (quests: leave 2 open / 4 wins)" is
        # the long one). Measure the real rendered text of each element.
        stats_text = self._canvas.itemcget(self._stats_text_item, "text")
        title_text = self._canvas.itemcget(self._gold_title_item, "text")
        content_w = 0
        for line in str(stats_text).split("\n"):
            content_w = max(content_w, sf.measure(line))
        for line, is_current in gold_lines:
            content_w = max(content_w, (gcf if is_current else gf).measure(line))
        content_w = max(content_w, tf.measure(str(title_text)))
        box_w = content_w + 2 * inner
        back_w = int(self._back_btn["width"]) if self._back_btn else 0
        win_w = max(s(340), box_w + 2 * pad, back_w + 2 * pad)
        win_w = min(win_w, self.winfo_screenwidth() - s(20))
        box_w = min(box_w, win_w - 2 * pad)
        cw = win_w
        box_x = (cw - box_w) // 2

        y = s(14)

        # Stats panel (3 lines: switch / games / wins).
        stats_h = inner * 2 + stats_lh * 3
        self._render_stats_panel(box_w, stats_h)
        self._canvas.coords(self._stats_panel_item, box_x, y)
        self._canvas.coords(self._stats_text_item, box_x + inner, y + inner)
        self._canvas.tag_raise(self._stats_text_item)
        y += stats_h + s(12)

        # Gold list title.
        self._canvas.coords(self._gold_title_item, box_x + s(2), y)
        self._canvas.tag_raise(self._gold_title_item)
        y += title_lh + s(4)

        # Gold list panel (one row per account).
        # +1 for the column header line.
        rows = len(self._gold_rows) + 1 if self._gold_rows else 1
        gold_h = inner * 2 + gold_lh * rows
        self._render_gold_panel(box_w, gold_h)
        self._canvas.coords(self._gold_panel_item, box_x, y)
        # The header line, then one item per account positioned by line height.
        self._canvas.coords(self._gold_text_item, box_x + inner, y + inner)
        self._canvas.tag_raise(self._gold_text_item)
        for index, item in enumerate(self._gold_row_items):
            self._canvas.coords(item, box_x + inner, y + inner + gold_lh * (index + 1))
            self._canvas.tag_raise(item)
        y += gold_h + s(12)

        # Close button.
        if self._back_btn:
            self._canvas.coords(self._back_btn["bg_item"], cw // 2, y)
            self._canvas.coords(self._back_btn["text_item"], cw // 2, y + self._back_btn["height"] // 2 - 2)
            y += self._back_btn["height"]
        self._apply_desired_size(cw, y + s(14))

    def _apply_desired_size(self, width: int, height: int):
        """Grow/shrink the window to fit its content (width to the widest line,
        height to the stacked rows), preserving x/y. Guarded so the canvas
        <Configure> it triggers converges instead of looping."""
        try:
            width = int(width)
            height = int(height)
            if abs(int(self.winfo_width()) - width) <= 2 and abs(int(self.winfo_height()) - height) <= 2:
                return
            self._win_w = width
            max_x = max(0, self.winfo_screenwidth() - width)
            max_y = max(0, self.winfo_screenheight() - height)
            x = min(max(0, int(self._win_x)), max_x)
            yy = min(max(0, int(self._win_y)), max_y)
            self.geometry(f"{width}x{height}+{x}+{yy}")
        except Exception:
            pass

    def update_stats(self, games: int, wins: int, switch_eta_text: str | None = None):
        switch_line = switch_eta_text if switch_eta_text is not None else "Account switch: off"
        self._canvas.itemconfigure(self._stats_text_item, text=f"{switch_line}\nGames played: {games}\nWin: {wins}")
        self._layout_scene()


class AccountManagerWindow(tk.Toplevel):
    """What every configured account owns, read from Player.log alone.

    Deliberately independent of the bot: account_balances walks the log file, so
    this answers "what does each account hold" with the bot stopped and MTGA
    closed. The account list comes from ConfigManager.get_managed_accounts(),
    the sanctioned path to the account folders -- this window never opens
    credentials.json itself.

    The balances are as fresh as the log: an account that has not signed in
    since Player.log last rotated shows a dash, not a guess.
    """

    # Shortened from the full field names ("Mythic Wild Cards") so that six
    # columns fit without truncating the numbers. The second member is a floor
    # for the measured width, the fourth the account_balances field the column
    # shows -- so column order and parser order cannot drift apart.
    COLUMNS = (
        ("Account", 200, "w", None),
        ("Gems", 96, "e", "gems"),
        ("Gold", 112, "e", "gold"),
        ("Draft Tokens", 134, "e", "draft_tokens"),
        ("Mythic WC", 118, "e", "mythic_wildcards"),
        ("Rare WC", 110, "e", "rare_wildcards"),
    )
    # Not a balance, and not sortable: the per-row Log In button. Kept out of
    # COLUMNS because that tuple drives the sortable data columns, whose sort key
    # is the account_balances field name.
    _LOGIN_FIELD = "__log_in__"
    _LOGIN_COLUMN = ("Log In", 104, "e", _LOGIN_FIELD)
    # Data columns plus the action column: layout, widths and the header row are
    # measured over this, while sorting and the balance cells stay on COLUMNS.
    ALL_COLUMNS = COLUMNS + (_LOGIN_COLUMN,)
    # The row buttons are smaller than the main menu's 336x48 skins, so they are
    # painted at this size by the same renderer (the glow padding is part of the
    # image but transparent, which keeps the 28 px body inside the 40 px row).
    _LOGIN_BTN_W = 84
    _LOGIN_BTN_H = 28
    # The skin's glow extends past the body, so the body is inset from the card's
    # right rim by this much instead of ending flush against the orange border.
    _LOGIN_RIGHT_PAD = 8
    # Room reserved for a right-aligned header's sort arrow. It has to stay under
    # _COLUMN_GAP (22 at 100% scale): the title slides left by this much and the
    # arrow sits in the gap, so an active header cannot reach the next column.
    _HEADER_ARROW_ROOM = 18
    _MARGIN = 30
    _ROWS_TOP = 140
    _ROW_STEP = 40
    _MAX_ROWS = 10
    _NO_VALUE = "--"
    # How much of Player.log the "which account is signed in" check reads. The
    # logout record is written when the user logs out, so it sits near the end;
    # the account itself comes from the balance records, which are read anyway.
    _LOGIN_STATE_TAIL_BYTES = 2_000_000
    # The table keeps its own size when the bot's UI scale is turned down; short
    # bold labels survive that, six columns of numbers do not. 0.9, not 1.0: at a
    # 50% UI scale (a common setting on a 2560x1440 screen) a full-size table
    # reads as twice the rest of the interface. Below 0.9 the numbers stop being
    # comfortable, so the window stops there.
    _MIN_UI_SCALE = 0.9
    # Header key for the name column; the others are account_balances fields.
    _ACCOUNT_SORT = "account"
    # Space between a column's right edge and the next header's start. Without
    # it, right-aligned headers touch: "Draft TokensMythic WC".
    _COLUMN_GAP = 22

    def __init__(
        self,
        parent,
        config_manager: ConfigManager,
        spawn_xy: tuple[int, int] | None = None,
    ):
        super().__init__(parent)
        # This window keeps a readability floor instead of following the bot's
        # UI scale all the way down. On a 768 px-high screen the main window is
        # squeezed to ~0.5, which puts this table at 6 px type: the chrome can
        # shrink because its labels are short and bold, six columns of numbers
        # cannot. The geometry below then clamps it back inside the screen.
        self._ui_scale = max(self._MIN_UI_SCALE, _get_ui_scale_from_widget(parent))
        self._config_manager = config_manager
        # The bot's own dressing, not a neutral table palette: the same
        # translucent red cards, orange rims and gold lettering as the
        # Current Session window and the overlay.
        self._theme = {
            "bg": "#0F1115",
            "title": "#FF9318",
            "name": "#FFB841",
            "value": "#F7E5B1",
            "text_muted": "#B8A9AE",
            "panel_fill": (50, 10, 2, 210),
            "panel_outline": (255, 147, 24),
            "band": (72, 17, 5),
        }
        self.title("Account Manager")
        self._col_widths = self._measure_columns()
        width = self._s(self._MARGIN * 2) + sum(self._col_widths)
        # Still no room on a narrow screen? Take the window down as far as the
        # screen needs, never further than it must.
        usable_width = max(320, int(self.winfo_screenwidth()) - self._s(24))
        if width > usable_width:
            self._ui_scale = max(0.5, self._ui_scale * (usable_width / float(width)))
            self._col_widths = self._measure_columns()
            width = self._s(self._MARGIN * 2) + sum(self._col_widths)
        # The table is sized to the accounts that exist, not to the maximum of
        # ten: a three-account setup otherwise opens with half the window empty.
        rows = max(1, min(self._MAX_ROWS, len(self._load_accounts())))
        # Card, footer line and a full-width skin button below it. With 8-10
        # accounts this can be taller than the screen (the Refresh button and the
        # taskbar then end up off-screen), so scale down until it fits.
        usable_height = max(320, int(self.winfo_screenheight()) - 80)
        needed = self._s(self._ROWS_TOP + rows * self._ROW_STEP + 156)
        if needed > usable_height:
            self._ui_scale = max(0.5, self._ui_scale * (usable_height / float(needed)))
            self._col_widths = self._measure_columns()
            width = self._s(self._MARGIN * 2) + sum(self._col_widths)
        self._rows_bottom = self._s(self._ROWS_TOP + rows * self._ROW_STEP)
        height = self._rows_bottom + self._s(156)
        self._win_width = width
        parent.update_idletasks()
        if spawn_xy is not None:
            x, y = int(spawn_xy[0]), int(spawn_xy[1])
        else:
            gap_px = int(parent.winfo_fpixels("5m"))
            x = parent.winfo_x()
            y = parent.winfo_rooty() + parent.winfo_height() + gap_px
        x = min(max(0, x), max(0, self.winfo_screenwidth() - width))
        y = min(max(0, y), max(0, self.winfo_screenheight() - height))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.configure(bg=self._theme["bg"])
        _apply_submenu_theme(self)
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self._row_items: list[int] = []
        self._table_rows: list[dict] = []
        # No column chosen yet: the list stays alphabetical. Clicking a header
        # sorts by it, largest first, and clicking the same one again reverses.
        self._sort_column: str | None = None
        self._sort_descending = True
        self._header_items: dict[str, int] = {}
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_item = None
        self._panel_photo = None
        self._panel_size = (0, 0)
        self._refresh_btn = None
        # One Log In button per row, rebuilt by every _render. Held so a login
        # can disable them all without re-reading the 140 MB log.
        self._row_buttons: list[dict] = []
        self._login_skins = None
        self._login_running = False
        self._login_thread = None
        self._login_controller = None
        # The account a manual login just signed in, shown as current until the
        # log catches up: the client writes its balance record only once it
        # reaches Home, so straight after the switch the newest BALANCE record is
        # still the account that was signed OUT. The login record is written at
        # sign-in, so that is what _resolve_current consults to decide whether
        # the log has caught up.
        self._current_override: dict | None = None
        # The account the log had last signed in when that mark was set. It is
        # deliberately the LOGIN record: the balance record for the new account
        # is only written on Home, so it still names the account signed out.
        self._override_login_account: dict | None = None
        # Backstop for a log with no usable login marker at all.
        self._override_until = 0.0
        self._OVERRIDE_SECONDS = 120.0
        # The last table data, kept so that mark can be redrawn without reading
        # the whole log again on the Tk thread.
        self._accounts: list[dict] = []
        self._balances: dict[str, dict] = {}
        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._load_background_image()
        self._build_chrome()
        self._create_refresh_button()
        self._canvas.bind("<Configure>", lambda _e: self._refresh_background())
        for delay in (40, 160, 420):
            self.after(delay, self._refresh_background)
        # Reading a 130 MB log in the Tk thread would delay the first paint, so
        # the window opens empty and fills a moment later.
        self.after(10, self._refresh)

    # --- the bot's own look -----------------------------------------------

    def _load_background_image(self):
        """The main window's background art, as the other sub-windows use it."""
        for path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(path):
                continue
            try:
                with Image.open(path) as image:
                    self._bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _refresh_background(self):
        if self._bg_source_image is None:
            return
        width = max(2, self._canvas.winfo_width())
        height = max(2, self._canvas.winfo_height())
        try:
            fitted = ImageOps.fit(
                self._bg_source_image,
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            self._bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_item is None:
                self._bg_item = self._canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            else:
                self._canvas.coords(self._bg_item, 0, 0)
                self._canvas.itemconfigure(self._bg_item, image=self._bg_photo)
            self._canvas.tag_lower(self._bg_item)
        except Exception:
            pass

    def _render_panel(self):
        """The translucent red card with an orange rim, as the bot's panels are."""
        width = max(2, self._panel_right - self._panel_left)
        height = max(2, self._panel_bottom - self._panel_top)
        if self._panel_photo is not None and self._panel_size == (width, height):
            return
        panel = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(panel)
        draw.rectangle(
            (0, 0, width - 1, height - 1),
            fill=self._theme["panel_fill"],
            outline=self._theme["panel_outline"] + (255,),
            width=max(2, self._s(3)),
        )
        self._panel_photo = ImageTk.PhotoImage(panel)
        self._panel_size = (width, height)
        self._canvas.coords(self._panel_item, self._panel_left, self._panel_top)
        self._canvas.itemconfigure(self._panel_item, image=self._panel_photo, state="normal")
        self._canvas.tag_lower(self._panel_item, self._footer_item)

    def _create_refresh_button(self):
        """A skin button like the bot's own, so the window matches its siblings."""
        parent_ui = getattr(self, "master", None)
        skins_all = getattr(parent_ui, "_button_skins", {}) or {}
        skins = skins_all.get("Secondary.TButton")
        if skins is None and skins_all:
            skins = next(iter(skins_all.values()))
        if not skins:
            # No main window to borrow skins from (unit tests, previews): a plain
            # themed button keeps the window usable instead of shipping a gap.
            _apply_submenu_theme(self)
            self._refresh_fallback = ttk.Button(
                self, text="Refresh", style="Submenu.TButton", command=self._refresh,
            )
            self._refresh_fallback.place(
                relx=0.5, y=self._rows_bottom + self._s(84), anchor="n",
            )
            return

        width = int(skins["normal"].width())
        height = int(skins["normal"].height())
        centre_x = self._win_width // 2
        top = self._rows_bottom + self._s(84)
        tag = "account_manager_refresh_btn"
        bg_item = self._canvas.create_image(centre_x, top, anchor="n", image=skins["normal"], tags=(tag,))
        text_item = self._canvas.create_text(
            centre_x, top + height // 2, text="Refresh", fill="#F2F6FF",
            font=self._font(13, "bold"), anchor="center", tags=(tag,),
        )
        self._refresh_btn = {
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "hover": False,
            "pressed": False,
            "enabled": True,
        }
        self._canvas.tag_bind(tag, "<Enter>", self._on_refresh_enter)
        self._canvas.tag_bind(tag, "<Leave>", self._on_refresh_leave)
        self._canvas.tag_bind(tag, "<ButtonPress-1>", self._on_refresh_press)
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", self._on_refresh_release)
        self._refresh_refresh_button_state()

    def _refresh_refresh_button_state(self):
        btn = self._refresh_btn
        if not btn:
            return
        if btn["pressed"]:
            state_key, text_color = "pressed", "#FFFFFF"
        elif btn["hover"]:
            state_key, text_color = "hover", "#FFFFFF"
        else:
            state_key, text_color = "normal", "#F2F6FF"
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state_key])
        self._canvas.itemconfigure(btn["text_item"], fill=text_color)

    def _on_refresh_enter(self, _event=None):
        if not self._refresh_btn:
            return
        self._canvas.configure(cursor="hand2")
        self._refresh_btn["hover"] = True
        self._refresh_refresh_button_state()

    def _on_refresh_leave(self, _event=None):
        if not self._refresh_btn:
            return
        self._canvas.configure(cursor="")
        self._refresh_btn["hover"] = False
        self._refresh_btn["pressed"] = False
        self._refresh_refresh_button_state()

    def _on_refresh_press(self, _event=None):
        if not self._refresh_btn:
            return
        self._refresh_btn["pressed"] = True
        self._refresh_refresh_button_state()

    def _on_refresh_release(self, _event=None):
        btn = self._refresh_btn
        if not btn:
            return
        fire = bool(btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_refresh_button_state()
        if fire:
            self._refresh()

    # --- scaling helpers --------------------------------------------------

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _font(self, points: int, *styles):
        # Canvas coordinates are pixels. Positive Tk font sizes are points and
        # would grow independently of the layout with system DPI.
        return ("Segoe UI", -self._s(points * 4 / 3 * 1.3), *styles)

    # --- static chrome ----------------------------------------------------

    def _measure_columns(self) -> list[int]:
        """Column widths in pixels: the bold header plus a gap, never below its floor.

        Measured rather than hardcoded because the header widths follow the font
        and the DPI, and a column too narrow for its own header makes two
        right-aligned headers touch.
        """
        header_font = tkfont.Font(font=self._font(12, "bold"))
        gap = self._s(self._COLUMN_GAP)
        widths = []
        for title, floor, _anchor, _field in self.ALL_COLUMNS:
            widths.append(max(self._s(floor), header_font.measure(title) + gap))
        return widths

    def _column_edges(self) -> list[tuple[int, int, str]]:
        edges = []
        x = self._s(self._MARGIN)
        for width, (_title, _floor, anchor, _field) in zip(self._col_widths, self.ALL_COLUMNS):
            edges.append((x, x + width, anchor))
            x += width
        return edges

    def _build_chrome(self) -> None:
        c = self._theme
        self._canvas.create_text(
            self._s(self._MARGIN), self._s(20), text="Account Manager",
            fill=c["title"], font=self._font(22, "bold"), anchor="nw",
        )
        self._canvas.create_text(
            self._s(self._MARGIN), self._s(68),
            text="Balances read from Player.log. Log In signs an account in with the bot stopped.",
            fill=c["text_muted"], font=self._font(12), anchor="nw",
        )
        edges = self._column_edges()
        # The card the table sits on, drawn before its text so the text lands on
        # top of it. Sized to the rows, so a two-account setup gets a small card.
        self._panel_left = self._s(self._MARGIN) - self._s(10)
        self._panel_right = edges[-1][1] + self._s(10)
        self._panel_top = self._s(100)
        self._panel_bottom = self._rows_bottom + self._s(64)
        self._panel_item = self._canvas.create_image(0, 0, anchor="nw")
        self._footer_item = self._canvas.create_text(
            self._s(self._MARGIN), self._rows_bottom + self._s(30),
            text="Reading Player.log...",
            fill=c["text_muted"], font=self._font(12), anchor="nw",
            width=self._panel_right - self._s(self._MARGIN) - self._s(20),
        )
        header_font = tkfont.Font(font=self._font(12, "bold"))
        for (title, _w, anchor, field), (left, right, _a) in zip(self.ALL_COLUMNS, edges):
            if field == self._LOGIN_FIELD:
                # A label, not a sort key: there is nothing to order by, so this
                # header is deliberately not clickable.
                self._canvas.create_text(
                    right - self._s(self._LOGIN_RIGHT_PAD), self._s(116), text=title,
                    fill=c["title"], font=self._font(12, "bold"), anchor="e",
                )
                continue
            key = self._ACCOUNT_SORT if field is None else field
            tag = f"acct_hdr_{key}"
            header_y = self._s(116)
            base_x = left if anchor == "w" else right
            text_item = self._canvas.create_text(
                base_x, header_y,
                text=title, fill=c["title"], font=self._font(12, "bold"),
                anchor="w" if anchor == "w" else "e", tags=(tag,),
            )
            # The sort arrow is its OWN item, in the gap between columns. Appending
            # "  ▼" to the header text instead made it grow into the next header
            # whenever that column was clicked: right-aligned text grows leftwards,
            # and the arrow (28 px) is wider than the 22 px column gap. Kept
            # separate, the title never moves further than the gap allows and the
            # arrow cannot collide with a neighbour. Its own (smaller) font keeps
            # it inside the gap.
            arrow_x = base_x if anchor != "w" else base_x + header_font.measure(title) + self._s(6)
            arrow_item = self._canvas.create_text(
                arrow_x, header_y, text="", fill=c["title"], font=self._font(9, "bold"),
                anchor="w" if anchor == "w" else "e", state="hidden",
            )
            self._header_items[key] = {
                "text_item": text_item,
                "arrow_item": arrow_item,
                "title": title,
                "anchor": anchor,
                "x": base_x,
                "y": header_y,
            }
            self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, k=key: self._on_header_click(k))
            self._canvas.tag_bind(tag, "<Enter>", lambda _e: self._canvas.configure(cursor="hand2"))
            self._canvas.tag_bind(tag, "<Leave>", lambda _e: self._canvas.configure(cursor=""))
        self._canvas.create_line(
            self._s(self._MARGIN), self._s(132), edges[-1][1], self._s(132),
            fill="#8A3B12",
        )
        self._render_panel()
        self._refresh_headers()

    def _refresh_headers(self) -> None:
        """Show which column is sorting and which way, on the header itself."""
        for title, _w, _anchor, field in self.COLUMNS:
            key = self._ACCOUNT_SORT if field is None else field
            entry = self._header_items.get(key)
            if entry is None:
                continue
            text_item = entry["text_item"]
            arrow_item = entry["arrow_item"]
            if key != self._sort_column:
                self._canvas.itemconfigure(text_item, text=title)
                self._canvas.itemconfigure(arrow_item, text="", state="hidden")
                # Right-aligned titles are shifted left when the arrow shows;
                # put them back on their column edge when it does not.
                self._canvas.coords(text_item, entry["x"], entry["y"])
                continue
            self._canvas.itemconfigure(
                text_item, text=title,
            )
            self._canvas.itemconfigure(
                arrow_item,
                text="▼" if self._sort_descending else "▲",
                state="normal",
            )
            if entry["anchor"] == "w":
                # Left-aligned: the arrow already sits after the title.
                self._canvas.coords(text_item, entry["x"], entry["y"])
            else:
                # Right-aligned: make room for the arrow INSIDE this column's own
                # gap, so the header never grows into the neighbour.
                self._canvas.coords(
                    text_item, entry["x"] - self._s(self._HEADER_ARROW_ROOM), entry["y"]
                )

    def _on_header_click(self, key: str) -> None:
        """First click on a column sorts it largest-first, the next reverses it."""
        if key == self._sort_column:
            self._sort_descending = not self._sort_descending
        else:
            self._sort_column = key
            self._sort_descending = True
        self._refresh()

    # --- data -------------------------------------------------------------

    def _load_accounts(self) -> list[dict]:
        try:
            accounts = self._config_manager.get_managed_accounts() or []
        except Exception:
            return []
        accounts = [acc for acc in accounts if isinstance(acc, dict)]
        # Alphabetical by what the table actually shows: the stored label can
        # differ from the Arena name on display (a rename, or a row saved before
        # the two were merged), and sorting on that label would then look unsorted.
        accounts.sort(key=lambda acc: self._account_label(acc).casefold())
        return accounts

    @staticmethod
    def _account_label(account: dict) -> str:
        """The row's name as shown: the Arena name, without its `#digits`.

        The discriminator is for telling two accounts apart, not for a list the
        user reads, so it never reaches the table.
        """
        return account_balances.display_name(
            str(account.get("screen_name", "")) or str(account.get("name", ""))
        )

    def _log_path(self) -> str:
        """The configured Player.log, falling back to auto-detection."""
        try:
            configured = str(self._config_manager.get_log_path() or "").strip()
        except Exception:
            configured = ""
        if configured:
            return configured
        try:
            return str(self._config_manager.detect_player_log_path() or "").strip()
        except Exception:
            return ""

    def _read_log_tail(self, max_bytes: int) -> str:
        path = self._log_path()
        if not path:
            return ""
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - int(max_bytes)))
                return handle.read().decode("utf-8", errors="ignore")
        except Exception:
            return ""

    def _same_account(self, first: dict | None, second: dict | None) -> bool:
        """Whether two account dicts are the same configured account."""
        if not first or not second:
            return False
        for field in ("name", "screen_name"):
            left = str(first.get(field, "") or "").strip()
            right = str(second.get(field, "") or "").strip()
            try:
                if account_login.same_account(left, right):
                    return True
            except Exception:
                continue
        return False

    def _account_for_label(self, label: str) -> dict | None:
        """The table's account dict for a config label, if it is known."""
        wanted = str(label or "").strip().casefold()
        if not wanted:
            return None
        for account in self._accounts or self._load_accounts():
            spellings = (
                self._account_label(account),
                str(account.get("screen_name", "") or ""),
                str(account.get("name", "") or ""),
            )
            if any(str(name).strip().casefold() == wanted for name in spellings if str(name).strip()):
                return account
        return None

    def _match_account_name(self, accounts: list[dict], name: str | None) -> dict | None:
        """The configured account a log name refers to, if it is one of them."""
        wanted = str(name or "").strip()
        if not wanted:
            return None
        for account in accounts:
            expected = (
                str(account.get("screen_name", "")).strip()
                or str(account.get("name", "")).strip()
            )
            if expected and account_login.same_account(wanted, expected):
                return account
        return None

    def _login_record(self, accounts: list[dict]) -> tuple[bool | None, dict | None]:
        """(client is on the login screen, last account the log signed in).

        One tail read answers both: the login record is written the moment Arena
        confirms the sign-in, while the balance record only appears on Home, so
        this is the part of the log that is current straight after a login.
        """
        try:
            text = self._read_log_tail(self._LOGIN_STATE_TAIL_BYTES)
            if not text:
                return None, None
            return (
                account_login.client_is_at_login_screen(text),
                self._match_account_name(accounts, account_login.newest_login_name(text)),
            )
        except Exception:
            return None, None

    def _resolve_current(self, accounts: list[dict], balances: dict[str, dict]) -> dict | None:
        """The row to show as signed in, honouring a just-finished manual login.

        The balance record lags a sign-in -- it is only written when the client
        reaches Home -- so the override is cleared by the LOGIN record, which is
        written the moment Arena confirms the sign-in. The newest balance at that
        moment still names the account that was signed out, and deciding from it
        is what used to put the highlight back on the wrong row. A different
        account in the login record is a real later sign-in and wins at once; the
        client sitting on the login screen means nobody is signed in. The expiry
        is only a backstop for a log with no usable login marker.
        """
        current = self._signed_in_account(accounts, balances)
        override = self._current_override
        if override is None:
            return current
        if current is not None and self._same_account(current, override):
            self._current_override = None
            return current
        at_login, signed_in = self._login_record(accounts)
        if at_login is True:
            self._current_override = None
            return None
        if signed_in is not None:
            if self._same_account(signed_in, override):
                # The sign-in is confirmed; only its balance record is pending.
                return override
            if not self._same_account(signed_in, self._override_login_account):
                # A different account has signed in since the override was set:
                # a real later switch, so the log wins immediately. A login
                # record that is unchanged from the one seen when the override
                # was set is the account that was signed OUT, and must not undo
                # the mark just because its balance is the newest one.
                self._current_override = None
                return signed_in
        if time.monotonic() < self._override_until:
            return override
        self._current_override = None
        return current

    def _signed_in_account(self, accounts: list[dict], balances: dict[str, dict]) -> dict | None:
        """The configured account that is signed in right now, or None.

        Read from Player.log rather than remembered from the last button press:
        the user can log out inside Arena or change account by hand, and the
        highlight should follow what is really logged in.

        The account comes from the NEWEST BALANCE record rather than the newest
        login line: this log reaches 140 MB, so a login made hours ago is far
        outside any tail that is cheap to read, while every arrival at the Home
        screen writes an InventoryInfo that is attributed to the account that
        just signed in. A client sitting on the login screen is signed in to
        nobody -- that record is written at the moment of logging out, so the
        small tail does catch it.
        """
        try:
            text = self._read_log_tail(self._LOGIN_STATE_TAIL_BYTES)
            if text and account_login.client_is_at_login_screen(text) is True:
                return None
            name = ""
            if balances:
                newest = max(
                    balances.values(),
                    key=lambda row: int(row.get(account_balances.SEQUENCE_FIELD, -1)),
                )
                name = str(newest.get(account_balances.LOGGED_NAME_FIELD, "") or "").strip()
            if not name:
                name = str(account_login.newest_login_name(text) or "").strip()
            if not name:
                return None
            for account in accounts:
                expected = (
                    str(account.get("screen_name", "")).strip()
                    or str(account.get("name", "")).strip()
                )
                if expected and account_login.same_account(name, expected):
                    return account
        except Exception:
            return None
        return None

    @staticmethod
    def _balance_for(balances: dict[str, dict], account: dict) -> dict | None:
        # The Arena name is the only identity the log carries; the credentials
        # name is the fallback for a row saved before the two were merged.
        return account_balances.find_balance(
            balances,
            str(account.get("screen_name", "")),
            str(account.get("name", "")),
        )

    def _fitted(self, text: str, max_px: int, font) -> str:
        """Truncate to the column, so a long name cannot push into the numbers."""
        if tkfont.Font(font=font).measure(text) <= max_px:
            return text
        while text and tkfont.Font(font=font).measure(text + "...") > max_px:
            text = text[:-1]
        return (text + "...") if text else "..."

    def _refresh(self, keep_footer: str | None = None) -> None:
        accounts = self._load_accounts()
        log_path = self._log_path()
        balances: dict[str, dict] = {}
        note = ""
        if not accounts:
            note = "No accounts configured yet. Add them under Settings, Manage Accounts."
        elif not log_path:
            note = "Player.log not found. Pick it under Settings."
        else:
            try:
                balances = account_balances.read_balances(
                    account_balances.player_log_paths(log_path)
                )
            except Exception as exc:
                # An unreadable log must not take the window down with it.
                note = f"Could not read Player.log: {exc}"
        self._accounts = accounts
        self._balances = balances
        self._render(accounts, balances, self._resolve_current(accounts, balances))
        if keep_footer:
            # After a sign-in there is no dialog any more, so the footer has to
            # keep saying which account went in; the table still updates.
            note = keep_footer
        elif not note:
            found = sum(1 for acc in accounts if self._balance_for(balances, acc) is not None)
            note = "{} of {} accounts found in {} (read at {})".format(
                found,
                len(accounts),
                os.path.basename(log_path),
                datetime.now().strftime("%H:%M:%S"),
            )
        self._canvas.itemconfigure(self._footer_item, text=note)
        self._refresh_headers()

    @staticmethod
    def _sort_accounts(accounts, balances, column, descending, label_of, balance_of):
        """Rows in display order for one column; accounts with no figure sort last.

        `label_of` and `balance_of` are passed in so this stays a pure function
        (the window's own helpers need an instance, the tests do not).
        """
        if not column:
            return sorted(accounts, key=lambda account: label_of(account).casefold())
        if column == AccountManagerWindow._ACCOUNT_SORT:
            return sorted(
                accounts, key=lambda account: label_of(account).casefold(), reverse=descending
            )

        def value(account):
            balance = balance_of(account)
            return None if balance is None else int(balance.get(column, 0))

        known = [account for account in accounts if value(account) is not None]
        unknown = [account for account in accounts if value(account) is None]
        known.sort(key=value, reverse=descending)
        # A row with no reading stays at the bottom in both directions: it is
        # missing data, not a zero, and must not head a "smallest first" list.
        return known + unknown

    def _render(
        self,
        accounts: list[dict],
        balances: dict[str, dict],
        current: dict | None = None,
    ) -> None:
        accounts = self._sort_accounts(
            accounts,
            balances,
            self._sort_column,
            self._sort_descending,
            self._account_label,
            lambda account: self._balance_for(balances, account),
        )
        for item in self._row_items:
            self._canvas.delete(item)
        self._row_items = []
        self._row_buttons: list[dict] = []
        # Kept for the layout test: one dict per row, with the item ids of the
        # row band and each cell.
        self._table_rows: list[dict] = []
        edges = self._column_edges()
        row_right = edges[-1][1]
        row_left = self._s(self._MARGIN)

        if not accounts:
            return

        name_font = self._font(15)
        signed_in_font = self._font(15, "bold")
        value_font = self._font(15)
        current_name = str((current or {}).get("name", "")).strip().casefold()
        name_width = edges[0][1] - edges[0][0] - self._s(8)
        for idx, account in enumerate(accounts[: self._MAX_ROWS]):
            top = self._s(self._ROWS_TOP + idx * self._ROW_STEP)
            bottom = top + self._s(self._ROW_STEP)
            mid = (top + bottom) // 2
            # The account the log says is signed in right now: bold name, and a
            # greyed-out button so the one row you cannot log in to is also the
            # one you can see at a glance.
            is_current = bool(current_name) and (
                str(account.get("name", "")).strip().casefold() == current_name
            )
            band = None
            if idx % 2:
                band = self._canvas.create_rectangle(
                    row_left, top, row_right, bottom,
                    fill="#3A0D03", outline="",
                )
                self._row_items.append(band)
            label = self._account_label(account)
            balance = self._balance_for(balances, account)
            row = {
                "band": band,
                "top": top,
                "bottom": bottom,
                "account": account,
                "signed_in": is_current,
                "name": self._canvas.create_text(
                    edges[0][0], mid,
                    text=self._fitted(label, name_width, name_font),
                    fill=self._theme["name"],
                    font=signed_in_font if is_current else name_font,
                    anchor="w",
                ),
                "cells": {},
            }
            self._row_items.append(row["name"])
            for (_title, _w, _anchor, field), (_left, right, _a) in zip(self.COLUMNS[1:], edges[1:]):
                value = self._NO_VALUE
                if balance is not None and field:
                    value = f"{int(balance.get(field, 0)):,}"
                item = self._canvas.create_text(
                    right, mid, text=value, fill=self._theme["value"],
                    font=value_font, anchor="e",
                )
                row["cells"][field] = item
                self._row_items.append(item)
            button = self._create_row_login_button(
                account, idx, mid, edges[-1], is_current=is_current
            )
            row["log_in"] = button["bg_item"]
            self._row_items.extend(button["items"])
            self._table_rows.append(row)

    # --- the per-row Log In button ----------------------------------------

    def _login_buttons_enabled(self) -> bool:
        """Log In is a stopped-bot action: a running bot rotates accounts itself."""
        if self._login_running:
            return False
        return not bool(getattr(self.master, "bot_running", False))

    def _login_button_skins(self):
        """Small Secondary-coloured skins, painted by the main window's renderer.

        The main menu's skins are 336x48 and cannot fit a 40 px row, so they are
        re-rendered at the row size with the same palette and the same painter --
        the window belongs to the bot and should look like it.
        """
        if self._login_skins is not None:
            return self._login_skins
        parent_ui = getattr(self, "master", None)
        render = getattr(parent_ui, "_render_button_skin", None) if parent_ui is not None else None
        if not callable(render):
            # A parent that cannot paint (a bare test root): fall back to a flat
            # canvas rectangle rather than shipping a gap.
            return None
        width = self._s(self._LOGIN_BTN_W)
        height = self._s(self._LOGIN_BTN_H)
        radius = max(6, int(height * 0.28))
        palette = {
            "normal": ("#3B4D74", "#24324D", "#6078A6", "#5E77A8"),
            "hover": ("#47608D", "#2B3C5C", "#7E98C6", "#728EBE"),
            "pressed": ("#253753", "#1C2940", "#4B628A", "#425A84"),
            # Grey, not just darker: the painter ignores the body colours, so a
            # dimmer blue rim would read as "still clickable".
            "disabled": ("#4A5058", "#3A3F46", "#66707C", "#4C545E"),
        }
        try:
            self._login_skins = {
                state: render(width, height, radius, *colors)
                for state, colors in palette.items()
            }
        except Exception:
            self._login_skins = None
        return self._login_skins

    def _create_row_login_button(
        self, account: dict, index: int, mid: int, edge, *, is_current: bool = False
    ) -> dict:
        """One button in the Log In column, right-aligned with the numbers above it."""
        _left, right, _anchor = edge
        skins = self._login_button_skins()
        # The signed-in account has nothing to log in to: its button is shown
        # greyed out and cannot be clicked.
        enabled = self._login_buttons_enabled() and not is_current
        state = "normal" if enabled else "disabled"
        tag = f"acct_login_{index}"
        centre_x = right - self._s(self._LOGIN_RIGHT_PAD) - self._s(self._LOGIN_BTN_W) // 2
        fill = "#F2F6FF" if enabled else "#A5AFBF"
        if skins is not None:
            background = self._canvas.create_image(
                centre_x, mid, anchor="center", image=skins[state], tags=(tag,),
            )
        else:
            half_w = self._s(self._LOGIN_BTN_W) // 2
            half_h = self._s(self._LOGIN_BTN_H) // 2
            background = self._canvas.create_rectangle(
                centre_x - half_w, mid - half_h, centre_x + half_w, mid + half_h,
                fill="#3D130E", outline="#6078A6",
                width=max(1, self._s(2)), tags=(tag,),
            )
        text = self._canvas.create_text(
            centre_x, mid, text="Log In", fill=fill, font=self._font(11, "bold"),
            anchor="center", tags=(tag,),
        )
        button = {
            "skins": skins,
            "bg_item": background,
            "text_item": text,
            "items": (background, text),
            "account": account,
            "is_current": bool(is_current),
            "enabled": enabled,
            "hover": False,
            "pressed": False,
        }
        self._row_buttons.append(button)
        self._canvas.tag_bind(tag, "<Enter>", lambda _e, b=button: self._on_login_enter(b))
        self._canvas.tag_bind(tag, "<Leave>", lambda _e, b=button: self._on_login_leave(b))
        self._canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, b=button: self._on_login_press(b))
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, b=button: self._on_login_release(b))
        return button

    def _refresh_login_button(self, button: dict) -> None:
        if button["enabled"]:
            if button["pressed"]:
                state, colour = "pressed", "#FFFFFF"
            elif button["hover"]:
                state, colour = "hover", "#FFFFFF"
            else:
                state, colour = "normal", "#F2F6FF"
        else:
            state, colour = "disabled", "#A5AFBF"
        skins = button.get("skins")
        if skins is not None:
            self._canvas.itemconfigure(button["bg_item"], image=skins[state])
        self._canvas.itemconfigure(button["text_item"], fill=colour)

    def _set_row_buttons_enabled(self, enabled: bool) -> None:
        """Enable/disable every row button without touching the table's data.

        The signed-in row stays disabled whatever the caller asks for: there is
        nothing to log in to on that row.
        """
        for button in self._row_buttons:
            button["enabled"] = bool(enabled) and not button.get("is_current", False)
            button["hover"] = False
            button["pressed"] = False
            self._refresh_login_button(button)

    def _on_login_enter(self, button: dict) -> None:
        if not button["enabled"]:
            return
        self._canvas.configure(cursor="hand2")
        button["hover"] = True
        self._refresh_login_button(button)

    def _on_login_leave(self, button: dict) -> None:
        self._canvas.configure(cursor="")
        button["hover"] = False
        button["pressed"] = False
        self._refresh_login_button(button)

    def _on_login_press(self, button: dict) -> None:
        if not button["enabled"]:
            return
        button["pressed"] = True
        self._refresh_login_button(button)

    def _on_login_release(self, button: dict) -> None:
        fire = bool(button["enabled"] and button["pressed"] and button["hover"])
        button["pressed"] = False
        self._refresh_login_button(button)
        if fire:
            self._start_login(button["account"])

    # --- running one manual login -----------------------------------------

    def _set_footer_text(self, text: str) -> None:
        try:
            self._canvas.itemconfigure(self._footer_item, text=text)
        except Exception:
            pass

    def _post(self, callback) -> None:
        """Hand a worker-thread update to Tk, if the window is still there."""
        try:
            if self.winfo_exists():
                self.after(0, callback)
        except Exception:
            pass

    def _set_parent_login_running(self, running: bool) -> None:
        """Keep the main window's Start button out of a running login.

        Held on the main window, not here: closing this window must not make the
        app believe the login finished while its worker still drives Arena.
        """
        parent_ui = getattr(self, "master", None)
        if parent_ui is not None:
            try:
                parent_ui._manual_login_running = bool(running)
            except Exception:
                pass

    def _start_login(self, account: dict) -> None:
        if self._login_running:
            return
        if getattr(self.master, "bot_running", False):
            self._set_footer_text("Stop the bot before logging in by hand.")
            return
        if getattr(self.master, "_arena_restart_cancel", None) is not None:
            self._set_footer_text("The bot is restarting Arena; press Stop first to log in by hand.")
            return
        label = self._account_label(account)
        self._login_running = True
        self._set_row_buttons_enabled(False)
        self._set_footer_text(f"Logging in as {label}...")
        self._set_parent_login_running(True)
        self._login_thread = threading.Thread(
            target=self._run_login,
            args=(account, label),
            name="account-manager-login",
            daemon=True,
        )
        self._login_thread.start()

    def _build_login_controller(self):
        """A Controller configured the way a bot run configures one.

        Account switching is off on purpose: this controller exists to sign one
        account in, and nothing may start rotating accounts behind the person
        who is about to play.
        """
        log_path = self._log_path()
        if not log_path or not os.path.isfile(log_path):
            raise RuntimeError("Player.log was not found. Set it under Settings first.")
        return Controller(
            log_path=log_path,
            screen_bounds=self._config_manager.get_screen_bounds(),
            click_targets=self._config_manager.get_click_targets(),
            input_backend=self._config_manager.get_input_backend(),
            account_switch_enabled=False,
        )

    def _run_login(self, account: dict, label: str) -> None:
        """Worker thread: drive Arena, then hand the outcome back to Tk.

        This must never run on the Tk thread -- the flow sleeps for tens of
        seconds and the window has to stay alive while it does.
        """
        def on_status(text: str) -> None:
            self._post(lambda: self._set_footer_text(text))

        ok, message = False, "The login did not finish."
        bundle_dir = None
        try:
            controller = self._build_login_controller()
            self._login_controller = controller
            ok, message = controller.sign_in_for_manual_play(account, on_status=on_status)
            # Only failures that leave a debug bundle behind get a dialog: there
            # is something to look at. Everything else is reported in the footer.
            bundle_dir = getattr(controller, "_manual_login_bundle_dir", None)
        except Exception as exc:
            message = f"The login failed: {exc}"
            try:
                import bot_logger
                bot_logger.log_error(f"Manual login (Account Manager): {exc}")
            except Exception:
                pass
        finally:
            # Release the main window's Start guard from HERE, not only from
            # _finish_login: if this window was closed mid-login, the Tk-side
            # callback is never scheduled and Start would stay blocked.
            self._set_parent_login_running(False)
        self._post(lambda: self._finish_login(label, ok, message, bundle_dir))

    def _finish_login(self, label: str, ok: bool, message: str, bundle_dir: str | None = None) -> None:
        self._login_running = False
        self._set_parent_login_running(False)
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        self._set_row_buttons_enabled(self._login_buttons_enabled())
        # The footer is one line under the table; the full text, with what the
        # user can do about a failure, belongs in the dialog. Keep the first
        # sentence here so the window still says what happened after a dismiss.
        summary = message.split(". ", 1)[0].strip()
        if summary and not summary.endswith("."):
            summary += "."
        self._set_footer_text(summary or message)
        if ok:
            # The same pin the main window's "which account is open in MTGA
            # right now" menu sets, so rotation starts from the account the
            # person just signed in to.
            setter = getattr(self.master, "_set_current_account", None)
            if callable(setter):
                try:
                    setter(label)
                except Exception:
                    pass
            # Mark that account as current right away. The log only names it once
            # this login reaches Home, and until then its newest balance record is
            # the account just signed out, so the refresh below would hand the
            # highlight straight back. Redraw from the data already on screen
            # rather than re-reading the log while the person waits.
            self._current_override = self._account_for_label(label) or {"name": label}
            self._override_login_account = self._login_record(self._accounts)[1]
            self._override_until = time.monotonic() + self._OVERRIDE_SECONDS
            if self._accounts:
                self._render(
                    self._accounts,
                    self._balances,
                    self._resolve_current(self._accounts, self._balances),
                )
            # No confirmation dialog: a successful sign-in is already shown in
            # the footer, and the balance refresh keeps that line rather than
            # replacing it with the read timestamp.
            self.after(50, lambda: self._refresh_if_alive(summary))
            return
        if bundle_dir:
            try:
                messagebox.showerror(
                    "Account Manager",
                    f"{message}\n\nDetails and screenshots: {bundle_dir}",
                    parent=self,
                )
            except Exception:
                pass

    def _refresh_if_alive(self, keep_footer: str | None = None) -> None:
        """Re-read the log unless the window was closed while the modal was up."""
        try:
            if self.winfo_exists():
                self._refresh(keep_footer=keep_footer)
        except Exception:
            pass


class SettingsWindow(tk.Toplevel):
    def __init__(self, parent, config_manager: ConfigManager):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self.title("Settings")
        width, height = self._s(460), self._s(430)
        gap_px = int(parent.winfo_fpixels("5m"))  # ~5 mm
        parent.update_idletasks()
        x = parent.winfo_x()
        y = parent.winfo_rooty() + parent.winfo_height() + gap_px
        max_y = max(0, self.winfo_screenheight() - height)
        y = min(y, max_y)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.configure(bg="#0F1115")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))
        self._config_manager = config_manager
        self._switch_save_job = None
        self._theme = {
            "bg": "#0F1115",
            "text": "#E7EAF0",
            "text_muted": "#9AA3B2",
            "button_bg": "#3D130E",
            "button_hover": "#4A1A14",
            "button_active": "#32100C",
            "button_border": "#4B628A",
            "button_border_active": "#728EBE",
        }
        self._settings_bg_source_image = None
        self._settings_bg_photo = None
        self._settings_bg_canvas_item = None
        self._settings_bg_cache_size = None
        self._settings_canvas = None
        self._title_item = None
        self._load_settings_background_image()
        self._build_settings_shell()
        self.bind("<Configure>", self._on_settings_configure)
        self.after(40, self._refresh_settings_scene)
        self.after(160, self._refresh_settings_scene)
        self.after(220, self._apply_content_minsize)

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _load_settings_background_image(self):
        self._settings_bg_source_image = None
        for path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(path):
                continue
            try:
                with Image.open(path) as image:
                    self._settings_bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _on_settings_configure(self, event=None):
        if event is not None and event.widget is not self:
            return
        self._refresh_settings_scene()

    def _refresh_settings_scene(self):
        self._refresh_settings_background()
        self._layout_settings_canvas()
        self._apply_content_minsize()

    def _apply_content_minsize(self):
        exclude_items = {item for item in (self._settings_bg_canvas_item, self._title_item) if item}
        _fit_window_to_canvas_content(
            self,
            self._settings_canvas,
            exclude_items=exclude_items or None,
            pad_x=self._s(22),
            pad_y=self._s(22),
            floor_w=self._s(340),
            floor_h=self._s(300),
        )

    def _refresh_settings_background(self):
        if not self._settings_canvas or not self._settings_canvas.winfo_exists():
            return
        width = max(2, self._settings_canvas.winfo_width())
        height = max(2, self._settings_canvas.winfo_height())
        if self._settings_bg_source_image is None:
            self._settings_canvas.configure(bg=self._theme["bg"])
            return
        try:
            target_size = (width, height)
            if self._settings_bg_photo is None or self._settings_bg_cache_size != target_size:
                fitted = ImageOps.fit(
                    self._settings_bg_source_image,
                    target_size,
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
                self._settings_bg_photo = ImageTk.PhotoImage(fitted)
                self._settings_bg_cache_size = target_size
            if self._settings_bg_canvas_item is None:
                self._settings_bg_canvas_item = self._settings_canvas.create_image(
                    0, 0, anchor="nw", image=self._settings_bg_photo
                )
            else:
                self._settings_canvas.coords(self._settings_bg_canvas_item, 0, 0)
                self._settings_canvas.itemconfigure(self._settings_bg_canvas_item, image=self._settings_bg_photo)
            self._settings_canvas.tag_lower(self._settings_bg_canvas_item)
        except Exception:
            pass

    def _build_settings_shell(self):
        c = self._theme
        self._settings_canvas = tk.Canvas(
            self,
            bg=c["bg"],
            highlightthickness=0,
            bd=0,
        )
        self._settings_canvas.pack(fill=tk.BOTH, expand=True)

        parent_ui = getattr(self, "master", None)
        title_font = getattr(parent_ui, "ui_theme", {}).get("font", {}).get("title") if parent_ui else None
        # Version label in the same molten-gold style as the main-UI title.
        # Falls back to plain muted text if the image can't be built.
        self._version_photo = None
        self._version_is_image = False
        if parent_ui is not None and hasattr(parent_ui, "_render_title_image"):
            self._version_photo = parent_ui._render_title_image(f"v{APP_VERSION}")
        if self._version_photo is not None:
            self._version_is_image = True
            self._title_item = self._settings_canvas.create_image(
                0, 0, image=self._version_photo, anchor="n",
            )
        else:
            self._title_item = self._settings_canvas.create_text(
                0,
                0,
                text=f"v{APP_VERSION}",
                fill=c["text_muted"],
                font=title_font or ("Segoe UI", 14, "bold"),
                anchor="n",
            )

        self._settings_buttons = {}
        self._settings_button_order = []
        self._create_settings_canvas_button(
            "manage",
            "Manage Accounts",
            self._open_switch_account_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "behavior",
            "Bot Behavior",
            self._open_bot_behavior_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "decks",
            "Deck Selection",
            self._open_deck_selection_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "enhancements",
            "Enhancements",
            self._open_enhancements_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "overlay",
            "Game Overlay",
            self._open_game_overlay_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "datalog",
            "Data Logging",
            self._open_data_logging_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "calibrate",
            "Calibrate",
            self._open_advanced_fallback_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "ui",
            "User Interface",
            self._open_ui_settings_window,
            style_name="Secondary.TButton",
        )
        self._create_settings_canvas_button(
            "back",
            "Close",
            self.destroy,
            style_name="Secondary.TButton",
        )
        self._layout_settings_canvas()

    def _create_settings_canvas_button(self, name: str, text: str, command, style_name: str = "Secondary.TButton") -> None:
        parent_ui = getattr(self, "master", None)
        skins = None
        if parent_ui is not None:
            skins_all = getattr(parent_ui, "_button_skins", {})
            skins = skins_all.get(style_name)
            if skins is None and skins_all:
                skins = next(iter(skins_all.values()))
        if not skins:
            width = 336
            height = 48
            tag = f"settings_btn_{name}"
            bg_item = self._settings_canvas.create_rectangle(
                0,
                0,
                width,
                height,
                fill=self._theme["button_bg"],
                outline=self._theme["button_border"],
                width=1,
                tags=(tag,),
            )
            text_item = self._settings_canvas.create_text(
                0,
                0,
                text=text,
                fill="#F2F6FF",
                font=("Segoe UI", 11, "bold"),
                anchor="center",
                tags=(tag,),
            )
            self._settings_buttons[name] = {
                "command": command,
                "enabled": True,
                "hover": False,
                "pressed": False,
                "skins": None,
                "bg_item": bg_item,
                "text_item": text_item,
                "width": width,
                "height": height,
            }
            self._settings_button_order.append(name)
            self._settings_canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_settings_button_enter(n))
            self._settings_canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_settings_button_leave(n))
            self._settings_canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_settings_button_press(n))
            self._settings_canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_settings_button_release(n))
            self._refresh_settings_canvas_button_state(name)
            return

        tag = f"settings_btn_{name}"
        bg_item = self._settings_canvas.create_image(0, 0, anchor="n", image=skins["normal"], tags=(tag,))
        text_item = self._settings_canvas.create_text(
            0,
            0,
            text=text,
            fill="#F2F6FF",
            font=("Segoe UI", 11, "bold"),
            anchor="center",
            tags=(tag,),
        )
        self._settings_buttons[name] = {
            "command": command,
            "enabled": True,
            "hover": False,
            "pressed": False,
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "width": int(skins["normal"].width()),
            "height": int(skins["normal"].height()),
        }
        self._settings_button_order.append(name)

        self._settings_canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_settings_button_enter(n))
        self._settings_canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_settings_button_leave(n))
        self._settings_canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_settings_button_press(n))
        self._settings_canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_settings_button_release(n))
        self._refresh_settings_canvas_button_state(name)

    def _refresh_settings_canvas_button_state(self, name: str) -> None:
        btn = self._settings_buttons.get(name)
        if not btn:
            return
        if not btn["enabled"]:
            state_key = "disabled"
            text_color = "#A5AFBF"
        elif btn["pressed"]:
            state_key = "pressed"
            text_color = "#FFFFFF"
        elif btn["hover"]:
            state_key = "hover"
            text_color = "#FFFFFF"
        else:
            state_key = "normal"
            text_color = "#F2F6FF"
        if btn["skins"]:
            self._settings_canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state_key])
        else:
            fill_color = self._theme["button_bg"]
            outline_color = self._theme["button_border"]
            if not btn["enabled"]:
                fill_color = "#2A1210"
                outline_color = "#5A3F3A"
            elif btn["pressed"]:
                fill_color = self._theme["button_active"]
                outline_color = self._theme["button_border_active"]
            elif btn["hover"]:
                fill_color = self._theme["button_hover"]
                outline_color = self._theme["button_border_active"]
            self._settings_canvas.itemconfigure(btn["bg_item"], fill=fill_color, outline=outline_color)
        self._settings_canvas.itemconfigure(btn["text_item"], fill=text_color)

    def _on_settings_button_enter(self, name: str) -> None:
        btn = self._settings_buttons.get(name)
        if not btn:
            return
        self._settings_canvas.configure(cursor="hand2")
        btn["hover"] = True
        self._refresh_settings_canvas_button_state(name)

    def _on_settings_button_leave(self, name: str) -> None:
        btn = self._settings_buttons.get(name)
        if not btn:
            return
        self._settings_canvas.configure(cursor="")
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_settings_canvas_button_state(name)

    def _on_settings_button_press(self, name: str) -> None:
        btn = self._settings_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        btn["pressed"] = True
        self._refresh_settings_canvas_button_state(name)

    def _on_settings_button_release(self, name: str) -> None:
        btn = self._settings_buttons.get(name)
        if not btn:
            return
        should_fire = bool(btn["enabled"] and btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_settings_canvas_button_state(name)
        if should_fire:
            try:
                btn["command"]()
            except Exception:
                pass

    def _layout_settings_canvas(self):
        if not hasattr(self, "_settings_canvas"):
            return
        s = self._s
        cw = max(10, int(self._settings_canvas.winfo_width()))

        if not getattr(self, "_settings_button_order", None):
            return
        x = cw // 2
        # Version label sits in a top band, vertically centered between the top
        # edge and the first (Manage Accounts) button. When it is the molten-gold
        # image, size the band to it so the button stack drops down accordingly.
        if getattr(self, "_version_is_image", False) and getattr(self, "_version_photo", None) is not None:
            vh = self._version_photo.height()
            top_margin = s(16)
            y_start = vh + top_margin * 2   # first button top
            title_y = top_margin            # centered: equal margin above/below
        else:
            y_start = s(62)
            title_y = s(14)
        y_step = s(76)
        if getattr(self, "_title_item", None):
            self._settings_canvas.coords(self._title_item, x, title_y)
        for idx, name in enumerate(self._settings_button_order):
            btn = self._settings_buttons.get(name)
            if not btn:
                continue
            y = y_start + idx * y_step
            if btn["skins"]:
                self._settings_canvas.coords(btn["bg_item"], x, y)
            else:
                w = btn["width"]
                h = btn["height"]
                self._settings_canvas.coords(btn["bg_item"], x - (w // 2), y, x + (w // 2), y + h)
            self._settings_canvas.coords(btn["text_item"], x, y + btn["height"] // 2 - 2)
    def _open_ui_settings_window(self):
        parent_ui = getattr(self, "master", None)
        if parent_ui is None or not hasattr(parent_ui, "_open_ui_settings"):
            return
        self._open_replacement_subwindow(
            lambda xy: parent_ui._open_ui_settings(
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_bot_behavior_window(self):
        self._open_replacement_subwindow(
            lambda xy: BotBehaviorWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_data_logging_window(self):
        self._open_replacement_subwindow(
            lambda xy: DataLoggingWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_deck_selection_window(self):
        self._open_replacement_subwindow(
            lambda xy: DeckSelectionWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_enhancements_window(self):
        self._open_replacement_subwindow(
            lambda xy: EnhancementsWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_advanced_fallback_window(self):
        parent_ui = getattr(self, "master", None)
        if parent_ui is None or not hasattr(parent_ui, "_open_calibration_window"):
            return
        self._open_replacement_subwindow(
            lambda xy: parent_ui._open_calibration_window(
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_switch_account_window(self):
        self._open_replacement_subwindow(
            lambda xy: SwitchAccountWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_game_overlay_window(self):
        self._open_replacement_subwindow(
            lambda xy: GameOverlayWindow(
                self,
                self._config_manager,
                spawn_xy=xy,
                on_close=self._restore_after_subwindow_close,
            )
        )

    def _open_replacement_subwindow(self, opener):
        if not self.winfo_exists():
            return
        self.update_idletasks()
        geo = self.geometry()
        x = int(self.winfo_x())
        y = int(self.winfo_y())
        try:
            # Use WM geometry directly to avoid platform-dependent root offset quirks.
            if "+" in geo:
                parts = geo.split("+")
                if len(parts) >= 3:
                    x = int(parts[1])
                    y = int(parts[2])
        except Exception:
            pass
        try:
            parent_ui = getattr(self, "master", None)
            if parent_ui is not None and hasattr(parent_ui, "_last_settings_xy"):
                parent_ui._last_settings_xy = (int(x), int(y))
        except Exception:
            pass
        self.withdraw()
        try:
            opener((x, y))
        except Exception:
            self._restore_after_subwindow_close()

    def _restore_after_subwindow_close(self):
        try:
            if self.winfo_exists():
                self.deiconify()
                self.lift()
                self.focus_force()
        except Exception:
            pass

    def destroy(self):
        try:
            parent_ui = getattr(self, "master", None)
            if parent_ui is not None and hasattr(parent_ui, "_last_settings_xy"):
                parent_ui._last_settings_xy = (int(self.winfo_x()), int(self.winfo_y()))
        except Exception:
            pass
        super().destroy()


class _FireSubWindow(tk.Toplevel):
    """Settings subwindow with the Manage Accounts look: the fire background,
    translucent boxes with an orange rim, drawn checkboxes and the red button
    skin. Fixed layout in canvas pixels, as there. Subclasses set _TITLE and
    the size, prepare their state in _init_state and draw in _build_ui."""

    _TITLE = ""
    _WIDTH = 460
    _HEIGHT = 420
    _THEME = {
        "bg": "#0F1115",
        "text": "#E7EAF0",
        "text_muted": "#C9B8A8",
        "status": "#FFC266",
        "accent": "#FFC266",
        "entry_bg": "#3D130E",
        "widget_border": "#3A4A63",
    }

    def __init__(self, parent: SettingsWindow, config_manager: ConfigManager,
                 spawn_xy: tuple[int, int] | None = None, on_close=None):
        super().__init__(parent)
        self._parent = parent
        self._config_manager = config_manager
        self._on_close_callback = on_close
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self._theme = dict(self._THEME)
        self.title(self._TITLE)
        width, height = self._WIDTH, self._HEIGHT
        parent.update_idletasks()
        if spawn_xy is not None:
            x, y = int(spawn_xy[0]), int(spawn_xy[1])
        else:
            x, y = parent.winfo_x(), parent.winfo_rooty() + parent.winfo_height()
        x = min(max(0, x), max(0, self.winfo_screenwidth() - width))
        y = min(max(0, y), max(0, self.winfo_screenheight() - height))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.configure(bg=self._theme["bg"])
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self._init_state()
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_canvas_item = None
        self._panel_photos = {}
        self._button_skins = {}
        self._toggles = {}

        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", lambda _e: self._refresh_background())
        self._build_ui()
        self._load_background_image()
        for delay in (40, 160, 420):
            self.after(delay, self._refresh_background)

    def _init_state(self) -> None:
        pass

    def _build_ui(self) -> None:
        raise NotImplementedError

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def destroy(self):
        callback = self._on_close_callback
        try:
            super().destroy()
        finally:
            if callable(callback):
                callback()

    # -- look ---------------------------------------------------------------

    def _load_background_image(self) -> None:
        for bg_path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(bg_path):
                continue
            try:
                with Image.open(bg_path) as image:
                    self._bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _refresh_background(self) -> None:
        if self._bg_source_image is None:
            return
        try:
            width = max(2, self._canvas.winfo_width())
            height = max(2, self._canvas.winfo_height())
            fitted = ImageOps.fit(
                self._bg_source_image, (width, height),
                method=Image.Resampling.LANCZOS, centering=(0.5, 0.5),
            )
            self._bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_canvas_item is None:
                self._bg_canvas_item = self._canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            else:
                self._canvas.itemconfigure(self._bg_canvas_item, image=self._bg_photo)
            self._canvas.tag_lower(self._bg_canvas_item)
        except Exception:
            pass

    def _create_panel(self, x: int, y: int, width: int, height: int) -> None:
        key = (int(width), int(height))
        photo = self._panel_photos.get(key)
        if photo is None:
            panel = Image.new("RGBA", key, (0, 0, 0, 0))
            draw = ImageDraw.Draw(panel)
            draw.rectangle((0, 0, key[0] - 1, key[1] - 1), fill=(50, 10, 2, 210),
                           outline=(255, 147, 24, 255), width=3)
            photo = ImageTk.PhotoImage(panel)
            self._panel_photos[key] = photo
        self._canvas.create_image(x, y, anchor="nw", image=photo)

    def _create_toggle(self, name: str, y: int, label: str, variable, command) -> None:
        """A drawn checkbox like the shutdown opt-in in Manage Accounts."""
        c = self._theme
        cv = self._canvas
        box = 14
        box_item = cv.create_rectangle(30, y, 30 + box, y + box, fill=c["entry_bg"],
                                       outline=c["widget_border"], width=1)
        tick_item = cv.create_text(30 + box // 2, y + box // 2 - 1, text="X", fill=c["text"],
                                   font=("Segoe UI", 10, "bold"), anchor="center")
        label_item = cv.create_text(54, y - 2, text=label, fill=c["text"],
                                    font=("Segoe UI", 10, "bold"), anchor="nw")
        self._toggles[name] = {"var": variable, "tick": tick_item}
        for item in (box_item, tick_item, label_item):
            cv.tag_bind(item, "<Button-1>", lambda _e: command())
            cv.tag_bind(item, "<Enter>", lambda _e: cv.configure(cursor="hand2"))
            cv.tag_bind(item, "<Leave>", lambda _e: cv.configure(cursor=""))
        self._refresh_toggle(name)

    def _refresh_toggle(self, name: str) -> None:
        toggle = getattr(self, "_toggles", {}).get(name)
        if not toggle:
            return
        try:
            self._canvas.itemconfigure(toggle["tick"], state="normal" if toggle["var"].get() else "hidden")
        except tk.TclError:
            pass

    def _create_button(self, name: str, text: str, x: int, y: int, w: int, h: int, command) -> None:
        cv = self._canvas
        app = getattr(self._parent, "master", None)
        render_skin = getattr(app, "_render_button_skin", None)
        if not callable(render_skin):
            # No skin renderer: a plain button still works.
            cv.create_window(x, y, anchor="nw", window=tk.Button(
                self, text=text, command=command, bg="#6E2A2A", fg="#F2F6FF",
                activebackground="#873333", relief=tk.FLAT, font=("Segoe UI", 10, "bold"),
            ))
            return
        spec = {
            "normal": ("#6E2A2A", "#4B1D1D", "#6F3333", "#5E2626"),
            "hover": ("#873333", "#5A2323", "#884040", "#733030"),
            "pressed": ("#572121", "#3E1717", "#5A2A2A", "#4A1E1E"),
        }
        radius = max(10, int(h * 0.28))
        skins = {state: render_skin(w, h, radius, *colors) for state, colors in spec.items()}
        self._button_skins[name] = skins
        tag = f"bb_btn_{name}"
        bg_item = cv.create_image(x, y, anchor="nw", image=skins["normal"], tags=(tag,))
        cv.create_text(x + skins["normal"].width() // 2, y + skins["normal"].height() // 2 - 2,
                       text=text, fill="#F2F6FF", font=("Segoe UI", 11, "bold"), anchor="center", tags=(tag,))
        state = {"hover": False, "pressed": False}

        def show():
            key = "pressed" if state["pressed"] else "hover" if state["hover"] else "normal"
            cv.itemconfigure(bg_item, image=skins[key])

        def enter(_e):
            state["hover"] = True
            cv.configure(cursor="hand2")
            show()

        def leave(_e):
            state["hover"] = state["pressed"] = False
            cv.configure(cursor="")
            show()

        def press(_e):
            state["pressed"] = True
            show()

        def release(_e):
            fire = state["pressed"] and state["hover"]
            state["pressed"] = False
            show()
            if fire:
                command()

        cv.tag_bind(tag, "<Enter>", enter)
        cv.tag_bind(tag, "<Leave>", leave)
        cv.tag_bind(tag, "<ButtonPress-1>", press)
        cv.tag_bind(tag, "<ButtonRelease-1>", release)


class BotBehaviorWindow(_FireSubWindow):
    """Small home for live gameplay/recovery policies.

    This is deliberately separate from account rotation: the setting applies to
    the current match, whether or not account switching is configured.
    """

    _TITLE = "Bot Behavior"
    _HEIGHT = 580

    def _init_state(self) -> None:
        self._enabled = tk.BooleanVar(
            value=bool(self._config_manager.get_auto_concede_stalled_matches())
        )
        self._forge_enabled = tk.BooleanVar(
            value=bool(self._config_manager.get_forge_engine_enabled())
        )
        self._timeout_minutes = tk.StringVar(
            value=str(self._config_manager.get_match_timeout_minutes()))
        self._timeout_status = tk.StringVar(value="")
        self.protocol("WM_DELETE_WINDOW", self._close_behavior_window)
        self._forge_busy = False

    def _build_ui(self) -> None:
        c = self._theme
        cv = self._canvas
        text_width = 380
        toggle_height = max(14, tkfont.Font(self, font=("Segoe UI", 10, "bold")).metrics("linespace"))

        def text(y, value, *, x=28, font=("Segoe UI", 9), width=text_width):
            item = cv.create_text(x, y, text=value, width=width, fill=c["text"],
                                  font=font, anchor="nw")
            return cv.bbox(item)[3]

        def panel(top, bottom):
            # Draw behind content after measuring its actual font-scaled bounds.
            self._create_panel(16, top, 428, bottom - top)
            cv.tag_lower(cv.find_all()[-1])

        top = 20
        bottom = text(top + 12, "Match recovery", font=("Segoe UI", 13, "bold"))
        toggle_y = bottom + 10
        self._create_toggle("concede", toggle_y, "Auto-concede stalled matches", self._enabled,
                            self._toggle_auto_concede)
        bottom = text(toggle_y + toggle_height + 8,
                      "Concede when Arena waits 30 seconds for bot input without game progress.", x=54)
        panel(top, bottom + 16)

        top = bottom + 30
        bottom = text(top + 12, "Game duration", font=("Segoe UI", 13, "bold"))
        row_y = bottom + 12
        bottom = text(row_y, "Concede after (minutes)", font=("Segoe UI", 10), width=296)
        entry = tk.Entry(self, textvariable=self._timeout_minutes,
                         bg=c["entry_bg"], fg=c["text"], insertbackground=c["text"],
                         font=("Segoe UI", 10))
        row_height = max(bottom - row_y, entry.winfo_reqheight(), 30)
        cv.create_window(336, row_y, width=92, height=row_height, window=entry, anchor="nw")
        for event in ("<Return>", "<FocusOut>"):
            entry.bind(event, lambda _event: self._apply_timeout_setting())
        status_item = cv.create_text(28, row_y + row_height + 4, width=396,
                                    fill=c["status"], font=("Segoe UI", 9), anchor="nw")
        self._timeout_status.trace_add(
            "write", lambda *_args: cv.itemconfigure(status_item, text=self._timeout_status.get()))
        bottom = row_y + row_height + toggle_height + 12
        panel(top, bottom)

        top = bottom + 14
        bottom = text(top + 12, "Decision engine", font=("Segoe UI", 13, "bold"))
        toggle_y = bottom + 10
        self._create_toggle("forge", toggle_y, "Enable Forge Engine (experimental)", self._forge_enabled,
                            self._toggle_forge)
        bottom = text(toggle_y + toggle_height + 8,
                      "Forge's rules engine and AI choose lands, spells, abilities, attacks, "
                      "blocks, targets and scry. Where Forge has no answer the bot decides as "
                      "before. Needs a one-time download (Windows) and about 2 GB of RAM.", x=54)
        # Reserve enough space for the longest status, including after download.
        status_height = 2 * toggle_height
        self._forge_status_item = cv.create_text(
            54, bottom + 12, width=text_width, fill=c["status"], font=("Segoe UI", 9, "bold"),
            anchor="nw", text=self._forge_status_text())
        bottom += 12 + status_height + 16
        panel(top, bottom)

        self._create_button("back", "Back", 324, bottom + 18, 120, 40, self._close_behavior_window)
        height = bottom + 78
        self.update_idletasks()
        y = min(self.winfo_y(), max(0, self.winfo_screenheight() - height - 50))
        self.geometry(f"{self._WIDTH}x{height}+{self.winfo_x()}+{y}")

    def _close_behavior_window(self) -> None:
        self._apply_timeout_setting()
        self.destroy()

    def _apply_timeout_setting(self) -> None:
        text = self._timeout_minutes.get().strip()
        if not text or not text.isascii() or not text.isdecimal():
            self._timeout_status.set("Use a whole number, 0 or greater.")
            return
        try:
            minutes = int(text)
            app = getattr(self._parent, "master", None)
            setter = getattr(app, "_set_match_timeout_minutes", None)
            if callable(setter):
                minutes = setter(minutes)
            else:
                self._config_manager.set_match_timeout_minutes(minutes)
                minutes = self._config_manager.get_match_timeout_minutes()
        except Exception:
            self._timeout_status.set("Could not save. Please try again.")
            return
        self._timeout_minutes.set(str(minutes))
        self._timeout_status.set("")

    def _toggle_auto_concede(self) -> None:
        self._enabled.set(not self._enabled.get())
        self._apply_auto_concede_setting()
        self._refresh_toggle("concede")

    def _toggle_forge(self) -> None:
        if self._forge_busy:
            return
        self._forge_enabled.set(not self._forge_enabled.get())
        self._apply_forge_setting()
        self._refresh_toggle("forge")

    def _apply_auto_concede_setting(self) -> None:
        enabled = bool(self._enabled.get())
        app = getattr(self._parent, "master", None)
        setter = getattr(app, "_set_auto_concede_stalled_matches", None)
        if callable(setter):
            enabled = bool(setter(enabled))
        else:
            self._config_manager.set_auto_concede_stalled_matches(enabled)
            enabled = bool(self._config_manager.get_auto_concede_stalled_matches())
        # Read back before presenting the state as applied in case saving failed.
        self._enabled.set(enabled)

    @staticmethod
    def _forge_status_text() -> str:
        from ForgeEngine import paths

        if paths.installed():
            ready, starting = ForgeEngine.bridge_progress()
            if ready:
                return "Engine installed and running."
            if starting:
                return "Engine installed, starting (about 10 seconds)..."
            return "Engine installed."
        return "Engine not installed yet; ticking the box downloads it."

    def _set_forge_status(self, text: str) -> None:
        try:
            self._canvas.itemconfigure(self._forge_status_item, text=text)
        except tk.TclError:
            pass

    def _store_forge_setting(self, enabled: bool) -> bool:
        app = getattr(self._parent, "master", None)
        setter = getattr(app, "_set_forge_engine_enabled", None)
        if callable(setter):
            return bool(setter(enabled))
        self._config_manager.set_forge_engine_enabled(enabled)
        return bool(self._config_manager.get_forge_engine_enabled())

    def _apply_forge_setting(self) -> None:
        from ForgeEngine import installer, paths

        if self._forge_busy:
            return
        wanted = bool(self._forge_enabled.get())
        if not wanted or paths.installed():
            self._forge_enabled.set(self._store_forge_setting(wanted))
            self._set_forge_status(self._forge_status_text())
            return
        # Ticked, but nothing to run yet: offer the download first.
        self._forge_enabled.set(False)
        if not installer.supported_platform():
            messagebox.showinfo(
                "Forge Engine",
                "The Forge engine package is only built for Windows so far.",
                parent=self,
            )
            return
        size = f"about {installer.PACKAGE_SIZE_MB} MB" if installer.PACKAGE_SIZE_MB else "a large file"
        if not messagebox.askyesno(
            "Forge Engine",
            "The Forge engine is not installed yet.\n\n"
            f"Download it now ({size}: a Java runtime, the Forge rules engine and its card "
            "scripts)? It is stored in the bot's runtime folder and kept across updates.\n\n"
            "Forge is open source (GPL-3.0): github.com/Card-Forge/forge",
            parent=self,
        ):
            return
        self._forge_busy = True

        def progress(text: str, _fraction: float) -> None:
            self.after(0, lambda: self._set_forge_status(text))

        def work() -> None:
            error = None
            try:
                installer.install(progress)
            except Exception as exc:
                error = str(exc)
            self.after(0, lambda: self._forge_install_done(error))

        threading.Thread(target=work, name="forge-install", daemon=True).start()

    def _forge_install_done(self, error: str | None) -> None:
        self._forge_busy = False
        if not self.winfo_exists():
            return
        if error:
            self._forge_enabled.set(False)
            self._refresh_toggle("forge")
            self._set_forge_status(f"Download failed: {error}")
            messagebox.showerror("Forge Engine", f"The Forge engine could not be installed:\n{error}", parent=self)
            return
        self._forge_enabled.set(self._store_forge_setting(True))
        self._refresh_toggle("forge")
        self._set_forge_status(self._forge_status_text())


class DataLoggingWindow(_FireSubWindow):
    """Settings -> Data Logging: two independent datasets, two exports.

    Everything substantial lives in ``analytics/``: this window only flips the
    config flags and runs the offline report. No network, no model, and nothing is
    recorded until a dataset is switched on here.
    """

    _TITLE = "Data Logging"
    _HEIGHT = 690

    def _init_state(self) -> None:
        self._matches = tk.BooleanVar(
            value=bool(self._config_manager.get_data_logging_matches_enabled()))
        self._safety = tk.BooleanVar(
            value=bool(self._config_manager.get_data_logging_safety_enabled()))
        self._sharing = tk.BooleanVar(
            value=bool(self._config_manager.get_stats_sharing_enabled()))
        self._from = tk.StringVar(value="")
        self._to = tk.StringVar(value="")
        self._status = tk.StringVar(value="")
        self.protocol("WM_DELETE_WINDOW", self._close_data_logging_window)

    def _build_ui(self) -> None:
        c = self._theme
        cv = self._canvas

        def text(y, value, *, x=28, font=("Segoe UI", 9), width=380, fill=None):
            item = cv.create_text(x, y, text=value, width=width, fill=fill or c["text"],
                                  font=font, anchor="nw")
            return cv.bbox(item)[3]

        def panel(top, bottom):
            self._create_panel(16, top, 428, bottom - top)
            cv.tag_lower(cv.find_all()[-1])

        # ---- recording: one toggle per dataset ---------------------------
        top = 20
        bottom = text(top + 12, "Recording", font=("Segoe UI", 13, "bold"))
        matches_y = bottom + 10
        self._create_toggle("dl_matches", matches_y, "Match reports", self._matches,
                            self._toggle_matches)
        bottom = text(matches_y + 28,
                      "One line per match: mode, your deck and the opponent's, "
                      "duration, result, whether a safety concede fired.", x=54)

        safety_y = bottom + 12
        self._create_toggle("dl_safety", safety_y, "Safety concede details", self._safety,
                            self._toggle_safety)
        bottom = text(safety_y + 28,
                      "One line per claimed concession, with hand, outside-hand cards, "
                      "both battlefields and both stacks at that moment.", x=54)
        bottom = text(bottom + 8,
                      "Written to runtime/analytics/ as JSON lines, flushed immediately. "
                      "Nothing leaves this machine unless Sharing below is on.",
                      x=28, fill=c["text_muted"])
        panel(top, bottom + 14)

        # ---- opt-in: share starter deck results with the website ---------
        top = bottom + 28
        bottom = text(top + 12, "Sharing", font=("Segoe UI", 13, "bold"))
        sharing_y = bottom + 10
        self._create_toggle("dl_sharing", sharing_y, "Share my statistics",
                            self._sharing, self._toggle_sharing)
        bottom = text(sharing_y + 28,
                      "Sends wins and losses per starter deck to burninglotusbot.com "
                      "for its public winrate page (with an ID that changes daily), and "
                      "one report per bot session to the developers: the same match and "
                      "concede records as the \"Both\" report, including deck names, "
                      "opponent cards and the board at each safety concede.", x=54)
        bottom = text(bottom + 8,
                      "Sessions carry a fixed random install ID. No account names, no "
                      "Arena match IDs, no file paths. Records both datasets locally "
                      "while on. Switch it off at any time; unsent data is then deleted.",
                      x=28, fill=c["text_muted"])
        panel(top, bottom + 14)

        # ---- report: one export per dataset ------------------------------
        top = bottom + 28
        bottom = text(top + 12, "Export", font=("Segoe UI", 13, "bold"))
        bottom = text(bottom + 10, "From / to (YYYY-MM-DD, blank = everything)",
                      font=("Segoe UI", 9))
        row_y = bottom + 6
        for variable, x in ((self._from, 30), (self._to, 152)):
            entry = tk.Entry(self, textvariable=variable, width=14, bg=c["entry_bg"],
                             fg=c["text"], insertbackground=c["text"], font=("Segoe UI", 10))
            cv.create_window(x, row_y, anchor="nw", window=entry)

        buttons_y = row_y + 40
        for label, x, dataset in (("Matches", 30, "matches"),
                                  ("Concedes", 140, "concedes"),
                                  ("Both", 250, "both")):
            cv.create_window(x, buttons_y, anchor="nw", window=tk.Button(
                self, text=label, command=lambda d=dataset: self._export(d),
                bg="#6E2A2A", fg="#F2F6FF", activebackground="#873333", relief=tk.FLAT,
                font=("Segoe UI", 10, "bold"), padx=10, pady=4,
            ))

        status_y = buttons_y + 44
        status_item = cv.create_text(28, status_y, text=self._status.get(), width=380,
                                     fill=c["text_muted"], font=("Segoe UI", 9), anchor="nw")
        self._status.trace_add(
            "write", lambda *_args: cv.itemconfigure(status_item, text=self._status.get()))
        panel(top, status_y + 32)

    # ---- behaviour -------------------------------------------------------
    def _toggle_matches(self) -> None:
        self._matches.set(not self._matches.get())
        self._config_manager.set_data_logging_matches_enabled(self._matches.get())
        self._refresh_toggle("dl_matches")

    def _toggle_safety(self) -> None:
        self._safety.set(not self._safety.get())
        self._config_manager.set_data_logging_safety_enabled(self._safety.get())
        self._refresh_toggle("dl_safety")

    def _toggle_sharing(self) -> None:
        turned_on = not self._sharing.get()
        # Still off here: removes anything an earlier switch-off could not
        # delete. While that fails sharing stays off, or it would be sent.
        if turned_on and not self._discard_unsent_statistics():
            self._status.set("Sharing stays off: old unsent data could not be deleted. Try again.")
            return

        def save(enabled: bool) -> bool:
            # The uploaders read the saved file, so the switch only moves once
            # the file has been written.
            try:
                self._config_manager.set_stats_sharing_enabled(enabled)
            except Exception as exc:
                from analytics import stats_share

                stats_share._note(f"could not save the sharing switch: {type(exc).__name__}: {exc}",
                                  error=True)
                return False
            self._sharing.set(enabled)
            self._refresh_toggle("dl_sharing")
            return True

        if not save(turned_on):
            self._status.set("Sharing stays off: the setting could not be saved. Try again." if turned_on
                             else "Sharing is STILL ON: the setting could not be saved. Try again.")
            return
        if turned_on:
            try:
                from analytics import session_upload

                opened = session_upload.open_session()  # from this moment on
            except Exception:
                opened = False
            if opened:
                self._status.set("")
            elif save(False):
                # Matches played before a later retry would lie outside every session.
                self._discard_unsent_statistics()
                self._status.set("Sharing stays off: no session could be opened. Try again.")
            else:
                self._status.set("Sharing is on, but no session could be opened yet. Retrying.")
        elif self._discard_unsent_statistics():
            self._status.set("")
        else:
            self._status.set("Sharing is off, but unsent data could not be deleted yet.")

    @staticmethod
    def _discard_unsent_statistics() -> bool:
        """Delete both outboxes while the sharing flag is off. True when both are gone."""
        from analytics import session_upload, stats_share

        done = True
        for uploader in (stats_share, session_upload):
            # Separately: one locked file must not keep the other one alive.
            try:
                done = uploader.discard_if_off() and done
            except Exception as exc:
                done = False
                stats_share._note(f"could not delete unsent data: {type(exc).__name__}: {exc}",
                                  error=True)
        return done

    def _export(self, dataset: str) -> None:
        from datetime import date as _date

        try:
            since = (_date.fromisoformat(self._from.get().strip())
                     if self._from.get().strip() else None)
            until = (_date.fromisoformat(self._to.get().strip())
                     if self._to.get().strip() else None)
        except ValueError:
            self._status.set("Dates must be YYYY-MM-DD.")
            return
        try:
            from analytics import report as analytics_report

            path = analytics_report.write_report(since, until, dataset=dataset)
        except Exception as exc:
            self._status.set(f"Export failed: {exc}")
            return
        self._status.set(f"Written: {path}")
        try:
            webbrowser.open(path.resolve().as_uri())
        except Exception:
            pass

    def _close_data_logging_window(self) -> None:
        self.destroy()


class DeckSelectionWindow(_FireSubWindow):
    """Deck preferences subwindow.

    Allows picking preferred decks for Starter Deck Duel and Historic modes
    when no quests are active, or forcing exclusive play of the preferred deck
    via the 'Only grind preferred deck' toggle.
    """

    _TITLE = "Deck Selection"
    _WIDTH = 460
    _HEIGHT = 440

    _STARTER_DECKS = [
        ("", "None (Auto / WB Fallback)"),
        ("WU", "WU - Arcane Aerialists"),
        ("WG", "WG - Cat Attack"),
        ("UB", "UB - Graveyard Gifts"),
        ("UG", "UG - Learn from the Land"),
        ("WR", "WR - Might of the Legion"),
        ("BG", "BG - Morbid Machinations"),
        ("RG", "RG - Path of Power"),
        ("BR", "BR - Reckless Raid"),
        ("WB", "WB - Vampiric Hunger"),
        ("UR", "UR - Wondrous Wizardry"),
    ]

    def _init_state(self) -> None:
        self._setup_styles()
        pref_starter = self._config_manager.get_preferred_starter_deck()
        starter_display = "None (Auto / WB Fallback)"
        if pref_starter:
            pref_upper = pref_starter.upper()
            for code, label in self._STARTER_DECKS:
                if code and (code == pref_upper or code in pref_upper or pref_starter.lower() in label.lower()):
                    starter_display = label
                    break
            else:
                starter_display = pref_starter
        self._starter_var = tk.StringVar(value=starter_display)

        pref_historic = self._config_manager.get_preferred_historic_deck()
        self._historic_var = tk.StringVar(value=pref_historic or "None (Auto / Fallback)")

        self._only_grind_var = tk.BooleanVar(
            value=bool(self._config_manager.get_only_grind_preferred_deck())
        )

    def _setup_styles(self) -> None:
        c = self._theme
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "DeckSelect.TCombobox",
            fieldbackground="#3D130E",
            background="#3D130E",
            foreground=c["text"],
            bordercolor="#4B628A",
            lightcolor="#3D130E",
            darkcolor="#3D130E",
            arrowcolor=c["text"],
            borderwidth=1,
            padding=3,
        )
        style.map(
            "DeckSelect.TCombobox",
            fieldbackground=[("readonly", "#3D130E"), ("active", "#4A1A14")],
            background=[("readonly", "#3D130E"), ("active", "#4A1A14")],
            foreground=[("readonly", c["text"]), ("active", "#FFFFFF")],
        )

    @staticmethod
    def _scan_historic_decks() -> list[str]:
        decks = set()
        accounts_dir = _app_path("Accounts")
        if os.path.isdir(accounts_dir):
            for root, _dirs, files in os.walk(accounts_dir):
                for f in files:
                    lower = f.lower()
                    if lower.endswith((".png", ".jpg", ".jpeg")) and not lower.endswith(".sel.png"):
                        decks.add(f)
        return sorted(decks, key=lambda x: x.lower())

    def _build_ui(self) -> None:
        c = self._theme
        cv = self._canvas
        text_width = 380

        # Panel 1: Starter Deck Duel
        self._create_panel(16, 14, 428, 96)
        cv.create_text(28, 22, text="Starter Deck Preference", fill=c["text"],
                       font=("Segoe UI", 12, "bold"), anchor="nw")
        cv.create_text(28, 44, text="Played when no quests are active (or in Only Grind mode):",
                       fill=c["text_muted"], font=("Segoe UI", 8), anchor="nw")

        starter_labels = [label for _code, label in self._STARTER_DECKS]
        self._starter_combo = ttk.Combobox(
            self,
            textvariable=self._starter_var,
            values=starter_labels,
            state="readonly",
            style="DeckSelect.TCombobox",
            height=8,
        )
        cv.create_window(28, 68, width=400, height=28, window=self._starter_combo, anchor="nw")

        # Panel 2: Historic Queue
        self._create_panel(16, 118, 428, 96)
        cv.create_text(28, 126, text="Historic Deck Preference", fill=c["text"],
                       font=("Segoe UI", 12, "bold"), anchor="nw")
        cv.create_text(28, 148, text="Played when no quests are active (deck thumbnail or colors):",
                       fill=c["text_muted"], font=("Segoe UI", 8), anchor="nw")

        scanned = self._scan_historic_decks()
        historic_choices = ["None (Auto / Fallback)"] + scanned
        self._historic_combo = ttk.Combobox(
            self,
            textvariable=self._historic_var,
            values=historic_choices,
            style="DeckSelect.TCombobox",
            height=8,
        )
        cv.create_window(28, 172, width=400, height=28, window=self._historic_combo, anchor="nw")

        # Panel 3: Grind Policy
        self._create_panel(16, 222, 428, 138)
        cv.create_text(28, 230, text="Grind Policy", fill=c["text"],
                       font=("Segoe UI", 12, "bold"), anchor="nw")
        self._create_toggle(
            "only_grind",
            254,
            "Only grind preferred deck (ignore quests)",
            self._only_grind_var,
            self._toggle_only_grind,
        )
        cv.create_text(
            54,
            276,
            width=text_width,
            fill=c["text_muted"],
            font=("Segoe UI", 9),
            anchor="nw",
            text="When ticked, the bot skips quest decks and exclusively plays the selected "
                 "preferred deck. When unticked (default), it finishes daily quests first, "
                 "then automatically switches to your preferred deck.",
        )

        # Bottom buttons
        self._create_button("save", "Save & Close", 296, 376, 148, 42, self._save_and_close)

    def _toggle_only_grind(self) -> None:
        self._only_grind_var.set(not self._only_grind_var.get())
        self._refresh_toggle("only_grind")

    def _save_and_close(self) -> None:
        raw_starter = self._starter_var.get().strip()
        pref_starter = ""
        if raw_starter and not raw_starter.startswith("None"):
            for code, label in self._STARTER_DECKS:
                if code and raw_starter == label:
                    pref_starter = code
                    break
            else:
                pref_starter = raw_starter

        raw_historic = self._historic_var.get().strip()
        pref_historic = ""
        if raw_historic and not raw_historic.startswith("None"):
            pref_historic = raw_historic

        only_grind = bool(self._only_grind_var.get())

        app = getattr(self._parent, "master", None)
        setter = getattr(app, "_set_deck_preferences", None)
        if callable(setter):
            setter(pref_starter, pref_historic, only_grind)
        else:
            self._config_manager.set_preferred_starter_deck(pref_starter)
            self._config_manager.set_preferred_historic_deck(pref_historic)
            self._config_manager.set_only_grind_preferred_deck(only_grind)

        self.destroy()



class EnhancementsWindow(_FireSubWindow):
    """BurningBot Enhancements: Discord/Telegram webhooks, Low-Power mode, Anti-Detection, and Free Forge."""

    _TITLE = "Enhancements & Alerts"
    _WIDTH = 620
    _HEIGHT = 780

    def _init_state(self) -> None:
        from notifications import NotificationManager
        from low_power import LowPowerManager
        nm = NotificationManager.get_instance()
        self._cfg = nm.get_config() if hasattr(nm, "get_config") else getattr(nm, "_config", {})
        self._discord_url = tk.StringVar(value=self._cfg.get("discord_webhook_url", ""))
        self._telegram_token = tk.StringVar(value=self._cfg.get("telegram_bot_token", ""))
        self._telegram_chat_id = tk.StringVar(value=self._cfg.get("telegram_chat_id", ""))
        self._webhooks_enabled = tk.BooleanVar(value=bool(self._cfg.get("enabled", True)))
        self._human_mouse_enabled = tk.BooleanVar(value=bool(self._cfg.get("human_mouse", True)))
        self._low_power_enabled = tk.BooleanVar(value=bool(LowPowerManager.get_instance().enabled))
        from feature_flags import combat_selective_attack_enabled
        self._selective_attack_enabled = tk.BooleanVar(value=combat_selective_attack_enabled())

        initial_free_forge = False
        if hasattr(self._config_manager, "get_free_forge_enabled"):
            initial_free_forge = bool(self._config_manager.get_free_forge_enabled())
        else:
            forge_free_env = os.environ.get("MTGA_FORGE_FREE", "").strip().lower()
            if forge_free_env in ("1", "true", "yes", "on"):
                initial_free_forge = True
            elif forge_free_env in ("0", "false", "no", "off"):
                initial_free_forge = False
            else:
                initial_free_forge = bool(self._cfg.get("free_forge", False))
        self._free_forge_enabled = tk.BooleanVar(value=initial_free_forge)

    def _build_ui(self) -> None:
        c = self._theme
        cv = self._canvas
        right = self._WIDTH - 30
        content_width = right - 30
        toggle_font = tkfont.Font(self, font=("Segoe UI", 10, "bold"))
        button_font = tkfont.Font(self, font=("Segoe UI", 11, "bold"))
        toggle_height = max(14, toggle_font.metrics("linespace"))
        button_height = max(40, button_font.metrics("linespace") + 16)

        def text(y, value, *, x=30, width=content_width, heading=False):
            item = cv.create_text(
                x, y, text=value, width=width,
                fill=c["text"] if heading else c["text_muted"],
                font=("Segoe UI", 13, "bold") if heading else ("Segoe UI", 9), anchor="nw")
            return cv.bbox(item)[3]

        def panel(top, bottom):
            self._create_panel(16, top, self._WIDTH - 32, bottom - top)
            cv.tag_lower(cv.find_all()[-1])

        def entry(variable, x, y, width, **kwargs):
            widget = tk.Entry(self, textvariable=variable, bg=c["entry_bg"], fg=c["text"],
                              insertbackground=c["text"], relief=tk.FLAT,
                              font=("Segoe UI", 9), **kwargs)
            height = max(30, widget.winfo_reqheight() + 6)
            cv.create_window(x, y, width=width, height=height, window=widget, anchor="nw")
            return widget, y + height

        top = 20
        bottom = text(top + 14, "Discord & Telegram Alerts", heading=True)
        toggle_y = bottom + 12
        self._create_toggle("webhooks", toggle_y, "Enable Webhook Notifications", self._webhooks_enabled,
                            self._toggle_webhooks)
        bottom = text(toggle_y + toggle_height + 14, "Discord Webhook URL:")
        self._discord_entry, bottom = entry(self._discord_url, 30, bottom + 8, content_width)

        row_y = bottom + 16
        chat_x = right - 168
        token_width = chat_x - 46
        token_bottom = text(row_y, "Telegram Bot Token:", width=token_width)
        chat_bottom = text(row_y, "Chat ID:", x=chat_x, width=168)
        entry_y = max(token_bottom, chat_bottom) + 8
        self._tg_token_entry, token_bottom = entry(
            self._telegram_token, 30, entry_y, token_width, show="*")
        self._tg_chat_entry, chat_bottom = entry(self._telegram_chat_id, chat_x, entry_y, 168)
        button_y = max(token_bottom, chat_bottom) + 18
        save_width = button_font.measure("Save & Test Alert") + 36
        self._create_button("save_test", "Save & Test Alert", 30, button_y, save_width,
                            button_height, self._save_and_test)
        status_y = button_y + button_height + 10
        self._status_text_item = cv.create_text(
            30, status_y, text="", width=content_width, fill=c["accent"],
            font=("Segoe UI", 9, "bold"), anchor="nw")
        bottom = status_y + toggle_height + 14
        panel(top, bottom)

        top = bottom + 16
        bottom = text(top + 14, "Anti-Detection & Optimization", heading=True)
        options = (
            ("human_mouse", "Humanized Bezier Mouse Trajectories", self._human_mouse_enabled,
             self._toggle_human_mouse,
             "Natural curved mouse paths with slight jitter."),
            ("low_power", "Low-Power / Overnight Mode", self._low_power_enabled,
             self._toggle_low_power,
             "Reduces idle CPU/GPU use, heat, and fan noise."),
            ("free_forge", "Free Forge: Autonomous Casting (experimental)", self._free_forge_enabled,
             self._toggle_free_forge,
             "Allows Forge to cast supported spells without base AI approval."),
            ("selective_attack", "Smart Selective Attacking (CombatLogic)", self._selective_attack_enabled,
             self._toggle_selective_attack,
             "Avoids unsafe attacks and checks for lethal."),
        )
        for name, label, variable, command, description in options:
            toggle_y = bottom + 16
            self._create_toggle(name, toggle_y, label, variable, command)
            bottom = text(toggle_y + toggle_height + 8, description, x=54, width=right - 54)
        bottom += 18
        panel(top, bottom)

        # Measure the button captions too: point-sized fonts grow with Windows scaling.
        buttons = (("snap", "Snap MTGA 16:9", self._snap_window),
                   ("session_stats", "Session Stats", self._open_session_stats),
                   ("back", "Back", self.destroy))
        widths = [button_font.measure(label) + 30 for _, label, _ in buttons]
        x = (self._WIDTH - sum(widths) - 24) // 2
        for (name, label, command), width in zip(buttons, widths):
            self._create_button(name, label, x, bottom + 20, width, button_height, command)
            x += width + 12
        height = bottom + button_height + 40
        self.update_idletasks()
        y = min(self.winfo_y(), max(0, self.winfo_screenheight() - height - 50))
        self.geometry(f"{self._WIDTH}x{height}+{self.winfo_x()}+{y}")

    def _toggle_webhooks(self):
        self._webhooks_enabled.set(not self._webhooks_enabled.get())
        self._refresh_toggle("webhooks")
        self._save_config_now()

    def _toggle_human_mouse(self):
        self._human_mouse_enabled.set(not self._human_mouse_enabled.get())
        self._refresh_toggle("human_mouse")
        self._save_config_now()

    def _toggle_free_forge(self):
        val = not self._free_forge_enabled.get()
        self._free_forge_enabled.set(val)
        self._refresh_toggle("free_forge")
        os.environ["MTGA_FORGE_FREE"] = "on" if val else "off"
        if hasattr(self._config_manager, "set_free_forge_enabled"):
            self._config_manager.set_free_forge_enabled(val)
        self._save_config_now()

    def _toggle_low_power(self):
        self._low_power_enabled.set(not self._low_power_enabled.get())
        self._refresh_toggle("low_power")
        from low_power import LowPowerManager
        LowPowerManager.get_instance().set_enabled(self._low_power_enabled.get())

    def _toggle_selective_attack(self):
        self._selective_attack_enabled.set(not self._selective_attack_enabled.get())
        self._refresh_toggle("selective_attack")
        os.environ["MTGA_SELECTIVE_ATTACK"] = "1" if self._selective_attack_enabled.get() else "0"
        self._save_config_now()

    def _open_session_stats(self):
        app = getattr(self._parent, "master", None)
        opener = getattr(app, "_open_current_session", None)
        if callable(opener):
            opener()
        else:
            self._canvas.itemconfigure(self._status_text_item, text="Session stats unavailable")

    def _save_config_now(self):
        from notifications import NotificationManager
        nm = NotificationManager.get_instance()
        val = bool(self._free_forge_enabled.get())
        nm.save_config({
            "discord_webhook_url": self._discord_url.get().strip(),
            "telegram_bot_token": self._telegram_token.get().strip(),
            "telegram_chat_id": self._telegram_chat_id.get().strip(),
            "enabled": bool(self._webhooks_enabled.get()),
            "human_mouse": bool(self._human_mouse_enabled.get()),
            "low_power_mode": bool(self._low_power_enabled.get()),
            "selective_attack": bool(self._selective_attack_enabled.get()),
            "free_forge": val,
        })
        os.environ["MTGA_FORGE_FREE"] = "on" if val else "off"
        if hasattr(self._config_manager, "set_free_forge_enabled"):
            self._config_manager.set_free_forge_enabled(val)

    def _save_and_test(self):
        self._save_config_now()
        from notifications import NotificationManager
        nm = NotificationManager.get_instance()
        nm.send("Burning Lotus Bot", "Webhook alerts configured and working successfully!", 0x2ECC71)
        self._canvas.itemconfigure(self._status_text_item, text="Alert queued!")
        self.after(3000, lambda: self._canvas.itemconfigure(self._status_text_item, text=""))

    def _snap_window(self):
        try:
            import sys
            if sys.platform != "win32":
                self._canvas.itemconfigure(self._status_text_item, text="Windows only")
                return
            import ctypes
            hwnd = ctypes.windll.user32.FindWindowW(None, "MTGA")
            if not hwnd:
                user32 = ctypes.windll.user32
                def cb(h, _):
                    length = user32.GetWindowTextLengthW(h)
                    if length > 0:
                        buf = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(h, buf, length + 1)
                        if "magic" in buf.value.lower() or "mtga" in buf.value.lower():
                            nonlocal hwnd
                            hwnd = h
                            return False
                    return True
                user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(cb), 0)
            if hwnd:
                from vision.window_locator import snap_arena_window_16x9
                if snap_arena_window_16x9(hwnd):
                    self._canvas.itemconfigure(self._status_text_item, text="Snapped 16:9!")
                    return
            self._canvas.itemconfigure(self._status_text_item, text="Window not found")
        except Exception as e:
            self._canvas.itemconfigure(self._status_text_item, text=f"Error: {e}")


class GameOverlayWindow(_FireSubWindow):
    """Settings for the info panel over the Arena window (overlay.py)."""

    _TITLE = "Game Overlay"
    _HEIGHT = 260

    def _init_state(self) -> None:
        self._transparency = tk.IntVar(
            value=int(self._config_manager.get_game_overlay_bg_transparency())
        )

    def _set_preview(self, on: bool) -> None:
        app = getattr(self._parent, "master", None)
        if app is not None and hasattr(app, "_overlay_preview_open"):
            app._overlay_preview_open = bool(on)

    def destroy(self):
        self._set_preview(False)
        super().destroy()

    def _build_ui(self) -> None:
        c = self._theme
        cv = self._canvas

        self._create_panel(16, 20, 428, 172)
        cv.create_text(28, 30, text="Game Overlay", fill=c["text"],
                       font=("Segoe UI", 13, "bold"), anchor="nw")
        cv.create_text(30, 62, text="Background transparency", fill=c["text"],
                       font=("Segoe UI", 10, "bold"), anchor="nw")
        self._value_item = cv.create_text(430, 62, text=f"{self._transparency.get()} %", fill=c["status"],
                                          font=("Segoe UI", 10, "bold"), anchor="ne")
        scale = tk.Scale(
            self, from_=0, to=100, orient=tk.HORIZONTAL, variable=self._transparency,
            showvalue=False, resolution=5, length=400, sliderlength=22, width=14,
            bg="#3D130E", fg=c["text"], troughcolor="#1c0703", activebackground="#ff9318",
            highlightthickness=0, bd=0, relief=tk.FLAT, command=self._on_change,
        )
        cv.create_window(30, 90, anchor="nw", window=scale)
        cv.create_text(30, 120, width=400, fill=c["text_muted"], font=("Segoe UI", 9), anchor="nw",
                       text="How much of the game shows through the panel's background. The text "
                            "stays fully readable. Applies immediately; with Arena open the panel "
                            "is shown while this window is open, so you can see the change.")

        self._create_button("back", "Back", 324, 204, 120, 40, self.destroy)
        # Last: a window that failed to build must not leave the preview on.
        self._set_preview(True)

    def _on_change(self, _value=None) -> None:
        percent = int(self._transparency.get())
        try:
            self._canvas.itemconfigure(self._value_item, text=f"{percent} %")
        except tk.TclError:
            pass
        self._config_manager.set_game_overlay_bg_transparency(percent)
        app = getattr(self._parent, "master", None)
        panel = getattr(app, "_game_overlay", None)
        if panel is not None:
            try:
                panel.set_background_transparency(percent)
            except Exception:
                pass


class UISettingsWindow(tk.Toplevel):
    def __init__(self, parent, config_manager: ConfigManager, spawn_xy: tuple[int, int] | None = None, on_close=None):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self._config_manager = config_manager
        self._on_close_callback = on_close
        self.title("User Interface")
        width, height = self._s(460), self._s(430)
        parent.update_idletasks()
        if spawn_xy is not None:
            x, y = int(spawn_xy[0]), int(spawn_xy[1])
        else:
            gap_px = int(parent.winfo_fpixels("5m"))
            x = parent.winfo_x()
            y = parent.winfo_rooty() + parent.winfo_height() + gap_px
        max_x = max(0, self.winfo_screenwidth() - width)
        max_y = max(0, self.winfo_screenheight() - height)
        x = min(max(0, x), max_x)
        y = min(y, max_y)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.configure(bg="#0F1115")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self._theme = {
            "bg": "#0F1115",
            "text": "#E7EAF0",
            "text_muted": "#9AA3B2",
            "card_border": "#ff9318",
            "card_body": "#ffb841",
            "card_bg": "#320a02",
        }
        self._bg_source_image = None
        self._bg_photo = None
        self._bg_canvas_item = None
        self._bg_cache_size = None
        self._refresh_job = None
        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", self._on_canvas_resize)

        self._scale_var = tk.IntVar(value=self._config_manager.get_ui_scale_percent())
        self._scale_text_var = tk.StringVar(value=f"{self._scale_var.get()}%")

        self._settings_panel_item = self._canvas.create_rectangle(
            0, 0, 0, 0, fill=self._theme["card_bg"], outline=self._theme["card_border"], width=3
        )
        self._scale_label_item = self._canvas.create_text(
            0,
            0,
            text="UI Scale",
            fill=self._theme["card_body"],
            font=("Segoe UI", max(10, self._s(12)), "bold"),
            anchor="w",
        )
        self._scale_value_item = self._canvas.create_text(
            0,
            0,
            text=self._scale_text_var.get(),
            fill=self._theme["card_body"],
            font=("Segoe UI", max(10, self._s(11))),
            anchor="e",
        )
        self._slider = tk.Scale(
            self._canvas,
            from_=50,
            to=120,
            orient=tk.HORIZONTAL,
            showvalue=False,
            resolution=1,
            variable=self._scale_var,
            command=self._on_slider_change,
            bg=self._theme["card_bg"],
            fg=self._theme["card_body"],
            troughcolor="#8A4B13",
            activebackground="#3D130E",
            highlightthickness=0,
            bd=0,
            length=self._s(320),
        )
        self._slider_window = self._canvas.create_window(0, 0, anchor="w", window=self._slider)

        self._buttons = {}
        self._button_order = []
        self._create_button("save", "Save", self._save_ui_settings, "Secondary.TButton")
        self._create_button("back", "Back", self.destroy, "Secondary.TButton")

        self._load_background_image()
        self.bind("<Configure>", self._on_resize)
        self.after_idle(self._schedule_refresh)

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _on_slider_change(self, _value=None):
        text = f"{int(self._scale_var.get())}%"
        self._scale_text_var.set(text)
        if hasattr(self, "_canvas") and self._canvas and hasattr(self, "_scale_value_item"):
            try:
                self._canvas.itemconfigure(self._scale_value_item, text=text)
            except Exception:
                pass

    def _load_background_image(self):
        self._bg_source_image = None
        for path in (_image_path("background"), _image_path("background.png")):
            if not os.path.exists(path):
                continue
            try:
                with Image.open(path) as image:
                    self._bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _on_resize(self, event=None):
        if event is not None and event.widget is not self:
            return
        self._schedule_refresh()

    def _on_canvas_resize(self, event=None):
        if event is not None and event.widget is not self._canvas:
            return
        self._schedule_refresh()

    def _schedule_refresh(self):
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except Exception:
                pass
        self._refresh_job = self.after(12, self._refresh_scene)

    def _refresh_scene(self):
        self._refresh_job = None
        self._refresh_background()
        self._layout_scene()
        self._apply_content_minsize()

    def _apply_content_minsize(self):
        _fit_window_to_canvas_content(
            self,
            self._canvas,
            exclude_items={self._bg_canvas_item} if self._bg_canvas_item else None,
            pad_x=self._s(22),
            pad_y=self._s(20),
            floor_w=self._s(330),
            floor_h=self._s(270),
        )

    def _refresh_background(self):
        if self._bg_source_image is None:
            return
        width = max(2, self._canvas.winfo_width())
        height = max(2, self._canvas.winfo_height())
        try:
            target_size = (width, height)
            if self._bg_photo is None or self._bg_cache_size != target_size:
                fitted = ImageOps.fit(
                    self._bg_source_image,
                    target_size,
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
                self._bg_photo = ImageTk.PhotoImage(fitted)
                self._bg_cache_size = target_size
            if self._bg_canvas_item is None:
                self._bg_canvas_item = self._canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            else:
                self._canvas.coords(self._bg_canvas_item, 0, 0)
                self._canvas.itemconfigure(self._bg_canvas_item, image=self._bg_photo)
            self._canvas.tag_lower(self._bg_canvas_item)
        except Exception:
            pass

    def _create_button(self, name: str, text: str, command, style_name: str):
        parent_ui = getattr(self, "master", None)
        skins = None
        if parent_ui is not None:
            skins_all = getattr(parent_ui, "_button_skins", {})
            skins = skins_all.get(style_name)
            if skins is None and skins_all:
                skins = next(iter(skins_all.values()))
        if not skins:
            return
        tag = f"ui_settings_btn_{name}"
        bg_item = self._canvas.create_image(0, 0, anchor="n", image=skins["normal"], tags=(tag,))
        text_item = self._canvas.create_text(
            0, 0, text=text, fill="#F2F6FF", font=("Segoe UI", max(9, self._s(11)), "bold"), anchor="center", tags=(tag,)
        )
        self._buttons[name] = {
            "command": command,
            "enabled": True,
            "hover": False,
            "pressed": False,
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "width": int(skins["normal"].width()),
            "height": int(skins["normal"].height()),
        }
        self._button_order.append(name)
        self._canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_button_enter(n))
        self._canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_button_leave(n))
        self._canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_button_press(n))
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_button_release(n))

    def _on_button_enter(self, name: str):
        btn = self._buttons.get(name)
        if not btn:
            return
        btn["hover"] = True
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"]["hover"])

    def _on_button_leave(self, name: str):
        btn = self._buttons.get(name)
        if not btn:
            return
        btn["hover"] = False
        btn["pressed"] = False
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"]["normal"])

    def _on_button_press(self, name: str):
        btn = self._buttons.get(name)
        if not btn:
            return
        btn["pressed"] = True
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"]["pressed"])

    def _on_button_release(self, name: str):
        btn = self._buttons.get(name)
        if not btn:
            return
        fire = bool(btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"]["hover"] if btn["hover"] else btn["skins"]["normal"])
        if fire:
            try:
                btn["command"]()
            except Exception:
                pass

    def _layout_scene(self):
        if not self._canvas or not self._canvas.winfo_exists():
            return
        s = self._s
        cw = max(2, self._canvas.winfo_width())
        x = cw // 2
        panel_w = min(s(408), max(s(320), cw - s(48)))
        panel_x1 = (cw - panel_w) // 2
        panel_x2 = panel_x1 + panel_w

        panel_y1 = s(72)
        panel_h = s(152)
        panel_y2 = panel_y1 + panel_h
        self._canvas.coords(self._settings_panel_item, panel_x1, panel_y1, panel_x2, panel_y2)
        self._canvas.coords(self._scale_label_item, panel_x1 + s(20), panel_y1 + s(42))
        self._canvas.coords(self._scale_value_item, panel_x2 - s(20), panel_y1 + s(42))
        self._canvas.coords(self._slider_window, panel_x1 + s(18), panel_y1 + s(78))
        self._canvas.itemconfigure(self._slider_window, width=panel_w - s(36), height=s(36))

        y = panel_y2 + s(26)
        gap = s(70)
        for name in self._button_order:
            btn = self._buttons.get(name)
            if not btn:
                continue
            self._canvas.coords(btn["bg_item"], x, y)
            self._canvas.coords(btn["text_item"], x, y + btn["height"] // 2 - 2)
            y += gap

    def _save_ui_settings(self):
        self._config_manager.set_ui_scale_percent(int(self._scale_var.get()))
        parent_ui = getattr(self, "master", None)
        if parent_ui is not None and hasattr(parent_ui, "apply_ui_scale_live"):
            try:
                parent_ui.apply_ui_scale_live(reopen_ui_settings=True)
                return
            except Exception as exc:
                messagebox.showerror("User Interface", f"Apply failed: {exc}")
                return
        messagebox.showinfo("User Interface", "Gespeichert.")

    def destroy(self):
        callback = getattr(self, "_on_close_callback", None)
        try:
            super().destroy()
        finally:
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass


class SwitchAccountWindow(tk.Toplevel):
    # The quest target's two modes as the dropdown shows them. "complete" names
    # the active rule (N quests a day); "leave open" is the original absolute
    # rule (at most N unfinished), kept as its own display so the number beside
    # it reads naturally in both modes.
    _QUEST_TARGET_COMPLETE = "complete"
    _QUEST_TARGET_LEAVE = "leave open"
    # Total scrollable content height. Grows with the rows and the spacing below;
    # _apply_content_minsize and _reveal_manage_field both read it.
    _CONTENT_HEIGHT = 1030

    def __init__(
        self,
        parent: SettingsWindow,
        config_manager: ConfigManager,
        spawn_xy: tuple[int, int] | None = None,
        on_close=None,
    ):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent) * 1.5
        self._parent = parent
        self._config_manager = config_manager
        self._on_close_callback = on_close
        self._theme = {
            "bg": "#0F1115",
            "panel": "#121923",
            "panel_alt": "#182231",
            "panel_hover": "#223145",
            "border": "#2E3B50",
            "widget_border": "#3A4A63",
            "table_border": "#2A3548",
            "text": "#E7EAF0",
            "text_muted": "#9AA3B2",
            "accent": "#2FC07B",
            "accent_hover": "#3AD58A",
            "accent_pressed": "#1A6E43",
            "entry_bg": "#3D130E",
            "badge_bg": "#12301F",
            "badge_text": "#8FE0B0",
            "button_bg": "#1B2230",
            "button_hover": "#253041",
            "button_active": "#202838",
            "button_border": "#4B628A",
            "button_border_active": "#728EBE",
            "row_bg": "#0F1115",
            "row_selected_bg": "#151E2B",
            "row_selected_text": "#F2F6FF",
        }
        self.title("Manage Accounts")
        width = self._s(460)
        height = min(self._s(720), max(560, self.winfo_screenheight() - 80))
        parent.update_idletasks()
        base_main = getattr(parent, "master", None)
        main_y = None
        try:
            if base_main is not None and hasattr(base_main, "winfo_y"):
                main_y = int(base_main.winfo_y())
        except Exception:
            main_y = None
        if spawn_xy is not None:
            x = int(spawn_xy[0])
            y = int(main_y if main_y is not None else spawn_xy[1])
        else:
            gap_px = int(parent.winfo_fpixels("5m"))
            x = parent.winfo_x()
            y = int(main_y if main_y is not None else (parent.winfo_rooty() + parent.winfo_height() + gap_px))
        max_x = max(0, self.winfo_screenwidth() - width)
        max_y = max(0, self.winfo_screenheight() - height)
        x = min(max(0, x), max_x)
        y = min(y, max_y)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.resizable(False, False)
        self.minsize(460, 560)
        self.configure(bg=self._theme["bg"])
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))

        self._max_accounts = 10
        self._order_slots = 10

        self._order_combos = []
        self._order_vars = []
        self._accounts_data = []
        self._table_rows = []
        self._selected_account_idx = 0
        self.account_name_var = tk.StringVar()
        self.account_email_var = tk.StringVar()
        self.account_pw_var = tk.StringVar()

        self._manage_bg_source_image = None
        self._manage_bg_photo = None
        self._bg_canvas_item = None
        self._group_panel_photos = {}
        self._group_panel_items = {}
        self._heading_bg_images = {}
        self._translucent_widgets = []
        self._content = None
        self._title_label = None
        self._accounts_title_label = None
        self._canvas = tk.Canvas(self, bg=self._theme["bg"], highlightthickness=0, bd=0)
        self._scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._canvas.yview)
        self._scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.configure(yscrollcommand=self._scrollbar.set)
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", self._on_resize_manage_background)
        self._load_accounts_from_config()
        self._setup_styles()
        self._build_ui()
        self._scale_manage_layout()
        self.bind("<MouseWheel>", self._scroll_manage_content)
        self._canvas.bind("<Delete>", lambda _e: self._clear_selected_account_row())
        self._canvas.bind("<BackSpace>", lambda _e: self._clear_selected_account_row())
        self._load_manage_background_image()
        self.after(40, self._refresh_manage_background)
        self.after(160, self._refresh_manage_background)
        self.after(420, self._refresh_manage_background)
        self._populate_details_fields()
        self._refresh_accounts_table()
        self._refresh_order_choices()
        self.after(220, self._apply_content_minsize)
        self.after(300, self._warn_missing_aliases)

    def _warn_missing_aliases(self) -> None:
        """Rows saved before the Arena name existed carry only a free-text name,
        which may or may not BE the Arena name -- we cannot tell. Those rows show
        that old name in the single field now, so say plainly that it has to be
        checked instead of letting the bot rotate on a name Arena never uses."""
        try:
            unverified = [
                str(row.get("name", "")).strip()
                for row in self._accounts_data
                if str(row.get("name", "")).strip()
                and str(row.get("email", "")).strip()
                and not row.get("arena_verified")
            ]
            if not unverified:
                return
            messagebox.showinfo(
                "Check the Arena Name",
                "These accounts were saved before the Arena Name was a separate "
                "field, so what is shown may just be a label you chose:\n\n"
                + "\n".join(f"  • {n}" for n in unverified)
                + "\n\nThe Arena Name must be the account's in-game Magic Arena "
                "name -- the one shown top-left in Arena (e.g. Name#12345). The "
                "#digits are optional only when no other configured account shares "
                "that visible name. It is the only account identity the Arena "
                "log exposes, so account rotation, farmed-gold tracking and the "
                "Current/Next account display all key off it.\n\n"
                "Correct it per row where needed and press Save Accounts.",
                parent=self,
            )
        except Exception:
            pass

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _font(self, points: int, *styles):
        # Canvas coordinates are pixels. Positive Tk font sizes are points and
        # otherwise grow independently with Windows DPI, overlapping the layout.
        # Keep the dialog geometry fixed while making its labels easier to read.
        return ("Segoe UI", -self._s(points * 4 / 3 * 1.3), *styles)

    def _scale_manage_layout(self):
        cv = self._canvas
        widths = {item: float(cv.itemcget(item, "width"))
                  for item in cv.find_all() if cv.type(item) == "window"}
        cv.scale("all", 0, 0, self._ui_scale, self._ui_scale)
        # Native entries and comboboxes must use pixel bounds too; their default
        # width is in characters and changes with the system font and DPI.
        for item in cv.find_all():
            if cv.type(item) != "window":
                continue
            widget = self.nametowidget(cv.itemcget(item, "window"))
            widget.configure(font=self._font(9))
            cv.itemconfigure(
                item,
                width=self._s(widths[item]),
                height=self._s(24),
            )
            widget.bind("<FocusIn>", self._reveal_manage_field, add="+")
        self._apply_content_minsize()

    def _scroll_manage_content(self, event):
        # Leave dropdown wheel handling to Tk while the popup is in use.
        if isinstance(event.widget, ttk.Combobox):
            return
        self._canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _reveal_manage_field(self, event):
        cv = self._canvas
        for item in cv.find_all():
            if cv.type(item) == "window" and cv.itemcget(item, "window") == str(event.widget):
                bounds = cv.bbox(item)
                top = cv.canvasy(0)
                height = cv.winfo_height()
                total = self._s(self._CONTENT_HEIGHT)
                if bounds[1] < top:
                    cv.yview_moveto(max(0, bounds[1] - self._s(12)) / total)
                elif bounds[3] > top + height:
                    cv.yview_moveto((bounds[3] + self._s(12) - height) / total)
                break

    def _load_accounts_from_config(self):
        existing = self._config_manager.get_managed_accounts()[: self._max_accounts]
        self._accounts_data = []
        for idx in range(self._max_accounts):
            account = existing[idx] if idx < len(existing) else {}
            stored_name = str(account.get("name", ""))
            arena = str(account.get("screen_name", "")).strip()
            self._accounts_data.append(
                {
                    # One name per row now, and the Arena name is the one that has
                    # to be right, so a legacy row whose free-text name drifted from
                    # it is shown (and saved) under the Arena name.
                    "name": arena or stored_name,
                    "screen_name": arena or stored_name,
                    # What this row is called ON DISK. Saving renames the account,
                    # and _save_accounts uses this to carry the play order and the
                    # manual pin across that rename. Nothing outside the dialog
                    # sees it -- _collect_accounts_for_save does not pass it on.
                    "stored_name": stored_name,
                    # False for a row that never had an Arena name on disk: what it
                    # shows is a label the user picked, which may not be the Arena
                    # one. _warn_missing_aliases asks about exactly these.
                    "arena_verified": bool(arena),
                    "email": str(account.get("email", "")),
                    "pw": str(account.get("pw", "")),
                    "folder": str(account.get("folder", "")),
                }
            )
        for idx, account in enumerate(self._accounts_data):
            if account["name"] or account["email"] or account["pw"]:
                self._selected_account_idx = idx
                break

    def _setup_styles(self):
        c = self._theme
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "ManageFire.TCombobox",
            fieldbackground="#3D130E",
            background="#3D130E",
            foreground=c["text"],
            bordercolor="#3D130E",
            lightcolor="#3D130E",
            darkcolor="#3D130E",
            arrowcolor=c["text"],
            borderwidth=0,
            padding=0,
        )
        style.map(
            "ManageFire.TCombobox",
            fieldbackground=[("readonly", "#3D130E")],
            background=[("readonly", "#3D130E")],
            foreground=[("readonly", c["text"])],
        )

    def _load_manage_background_image(self):
        self._manage_bg_source_image = None
        candidates = [
            _image_path("background"),
            _image_path("background.png"),
        ]
        for bg_path in candidates:
            if not os.path.exists(bg_path):
                continue
            try:
                with Image.open(bg_path) as image:
                    self._manage_bg_source_image = image.convert("RGB")
                    return
            except Exception:
                continue

    def _on_resize_manage_background(self, _event=None):
        self._refresh_manage_background()
        self._apply_content_minsize()

    def _apply_content_minsize(self):
        self._canvas.configure(scrollregion=(0, 0, self._s(460), self._s(self._CONTENT_HEIGHT)))
        width = self._s(460) + self._scrollbar.winfo_reqwidth()
        height = min(self._s(self._CONTENT_HEIGHT), max(240, self.winfo_screenheight() - 80))
        self.minsize(width, min(height, self._s(560)))
        if (self.winfo_width(), self.winfo_height()) != (width, height):
            self.geometry(f"{width}x{height}")
        if self.winfo_ismapped():
            x = min(max(0, self.winfo_x()), max(0, self.winfo_screenwidth() - width))
            y = min(max(0, self.winfo_y()), max(0, self.winfo_screenheight() - height - 40))
            if (x, y) != (self.winfo_x(), self.winfo_y()):
                self.geometry(f"+{x}+{y}")

    def _fit_window_to_content_width(self):
        try:
            self.update_idletasks()
            max_right = 0
            max_bottom = 0
            for widget in self.winfo_children():
                if widget is self._background_label:
                    continue
                if not widget.winfo_ismapped():
                    continue
                right = int(widget.winfo_x()) + int(widget.winfo_width())
                bottom = int(widget.winfo_y()) + int(widget.winfo_height())
                if right > max_right:
                    max_right = right
                if bottom > max_bottom:
                    max_bottom = bottom
            if max_right <= 0:
                return
            target_width = max_right + 24
            target_height = max(900, max_bottom + 40)
            self.geometry(f"{target_width}x{target_height}")
        except Exception:
            pass

    def _refresh_manage_background(self):
        if self._manage_bg_source_image is None:
            return
        width = max(2, self._canvas.winfo_width())
        height = max(2, self._s(self._CONTENT_HEIGHT), self._canvas.winfo_height())
        try:
            fitted = ImageOps.fit(
                self._manage_bg_source_image,
                (width, height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            self._manage_bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_canvas_item is None:
                self._bg_canvas_item = self._canvas.create_image(0, 0, anchor="nw", image=self._manage_bg_photo)
            else:
                self._canvas.coords(self._bg_canvas_item, 0, 0)
                self._canvas.itemconfigure(self._bg_canvas_item, image=self._manage_bg_photo)
            self._canvas.tag_lower(self._bg_canvas_item)
            for item in self._group_panel_items.values():
                self._canvas.tag_raise(item, self._bg_canvas_item)
        except Exception:
            pass

    @staticmethod
    def _hex_to_rgb(hex_color: str):
        c = (hex_color or "").lstrip("#")
        if len(c) != 6:
            return (0, 0, 0)
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))

    @staticmethod
    def _rgb_to_hex(rgb):
        r, g, b = [max(0, min(255, int(v))) for v in rgb]
        return f"#{r:02x}{g:02x}{b:02x}"

    @staticmethod
    def _mix_rgb(base_rgb, sample_rgb, base_weight: float):
        t = max(0.0, min(1.0, float(base_weight)))
        return (
            int(base_rgb[0] * t + sample_rgb[0] * (1.0 - t)),
            int(base_rgb[1] * t + sample_rgb[1] * (1.0 - t)),
            int(base_rgb[2] * t + sample_rgb[2] * (1.0 - t)),
        )

    def _sample_bg_rgb_for_widget(self, image, widget):
        x0 = max(0, int(widget.winfo_rootx() - self.winfo_rootx()))
        y0 = max(0, int(widget.winfo_rooty() - self.winfo_rooty()))
        x1 = min(image.width, x0 + max(1, int(widget.winfo_width())))
        y1 = min(image.height, y0 + max(1, int(widget.winfo_height())))
        if x1 <= x0 or y1 <= y0:
            return self._hex_to_rgb(self._theme["bg"])
        region = image.crop((x0, y0, x1, y1)).convert("RGB")
        stat = ImageStat.Stat(region)
        return tuple(int(v) for v in stat.mean[:3])

    def _register_translucent(self, widget, base_key: str = "panel", base_weight: float = 0.78):
        if widget is None:
            return
        self._translucent_widgets.append((widget, base_key, base_weight))

    def _apply_translucent_backgrounds(self, fitted_image):
        if fitted_image is None:
            return
        for widget, _base_key, _weight in list(self._translucent_widgets):
            if widget is None or not widget.winfo_exists():
                continue
            try:
                sample_rgb = self._sample_bg_rgb_for_widget(fitted_image, widget)
                color = self._rgb_to_hex(sample_rgb)
                if isinstance(widget, tk.Entry):
                    widget.configure(bg=color, insertbackground=self._theme["text"])
                elif isinstance(widget, tk.Checkbutton):
                    widget.configure(bg=color, activebackground=color)
                else:
                    widget.configure(bg=color)
            except Exception:
                continue

    def _blend_heading_labels_with_background(self, fitted_image):
        return

    def _render_manage_group_panel(self, width: int, height: int):
        key = (int(width), int(height))
        cached = self._group_panel_photos.get(key)
        if cached is not None:
            return cached
        panel = Image.new("RGBA", key, (0, 0, 0, 0))
        draw = ImageDraw.Draw(panel)
        draw.rectangle((0, 0, key[0] - 1, key[1] - 1), fill=(50, 10, 2, 210), outline=(255, 147, 24, 255), width=3)
        photo = ImageTk.PhotoImage(panel)
        self._group_panel_photos[key] = photo
        return photo

    def _create_manage_group_panel(self, name: str, x: int, y: int, width: int, height: int):
        panel_photo = self._render_manage_group_panel(self._s(width), self._s(height))
        item = self._canvas.create_image(x, y, anchor="nw", image=panel_photo)
        self._group_panel_items[name] = item

    def _resolve_manage_button_skins(self, primary: bool, body_w: int, body_h: int):
        key = ("primary" if primary else "secondary", int(body_w), int(body_h))
        cache = getattr(self, "_manage_button_skin_cache", None)
        if cache is None:
            self._manage_button_skin_cache = {}
            cache = self._manage_button_skin_cache
        if key in cache:
            return cache[key]

        parent_ui = getattr(self._parent, "master", None)
        render_skin = getattr(parent_ui, "_render_button_skin", None) if parent_ui is not None else None
        if not callable(render_skin):
            return None

        if primary:
            spec = {
                "normal": ("#8A2D2D", "#5E1E1E", "#8F3A3A", "#742C2C"),
                "hover": ("#A23838", "#6F2525", "#A64646", "#8A3333"),
                "pressed": ("#6A2323", "#4F1818", "#6D2A2A", "#5A2121"),
                "disabled": ("#4A3030", "#3A2525", "#5A3A3A", "#4A2E2E"),
            }
        else:
            spec = {
                "normal": ("#6E2A2A", "#4B1D1D", "#6F3333", "#5E2626"),
                "hover": ("#873333", "#5A2323", "#884040", "#733030"),
                "pressed": ("#572121", "#3E1717", "#5A2A2A", "#4A1E1E"),
                "disabled": ("#453030", "#352424", "#564040", "#463434"),
            }

        radius = max(10, int(body_h * 0.28))
        skins = {}
        for state_name in ("normal", "hover", "pressed", "disabled"):
            top, bottom, border, glow = spec[state_name]
            skins[state_name] = render_skin(int(body_w), int(body_h), radius, top, bottom, border, glow)
        cache[key] = skins
        return skins

    def _create_manage_canvas_button(
        self,
        name: str,
        text: str,
        x: int,
        y: int,
        body_w: int,
        body_h: int,
        command,
        primary: bool,
    ):
        skins = self._resolve_manage_button_skins(primary=primary, body_w=self._s(body_w), body_h=self._s(body_h))
        if not skins:
            return
        tag = f"manage_btn_{name}"
        bg_item = self._canvas.create_image(x, y, anchor="nw", image=skins["normal"], tags=(tag,))
        text_item = self._canvas.create_text(
            x + (skins["normal"].width() / self._ui_scale / 2),
            y + (skins["normal"].height() / self._ui_scale / 2) - 2,
            text=text,
            fill="#F2F6FF",
            font=self._font(11, "bold"),
            anchor="center",
            tags=(tag,),
        )
        self._canvas_buttons[name] = {
            "skins": skins,
            "bg_item": bg_item,
            "text_item": text_item,
            "command": command,
            "enabled": True,
            "hover": False,
            "pressed": False,
        }

        self._canvas.tag_bind(tag, "<Enter>", lambda _e, n=name: self._on_manage_button_enter(n))
        self._canvas.tag_bind(tag, "<Leave>", lambda _e, n=name: self._on_manage_button_leave(n))
        self._canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e, n=name: self._on_manage_button_press(n))
        self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, n=name: self._on_manage_button_release(n))
        self._refresh_manage_button_state(name)

    def _refresh_manage_button_state(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        if not btn["enabled"]:
            state = "disabled"
            color = "#A5AFBF"
        elif btn["pressed"]:
            state = "pressed"
            color = "#FFFFFF"
        elif btn["hover"]:
            state = "hover"
            color = "#FFFFFF"
        else:
            state = "normal"
            color = "#F2F6FF"
        self._canvas.itemconfigure(btn["bg_item"], image=btn["skins"][state])
        self._canvas.itemconfigure(btn["text_item"], fill=color)

    def _on_manage_button_enter(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        self._canvas.configure(cursor="hand2")
        btn["hover"] = True
        self._refresh_manage_button_state(name)

    def _on_manage_button_leave(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        self._canvas.configure(cursor="")
        btn["hover"] = False
        btn["pressed"] = False
        self._refresh_manage_button_state(name)

    def _on_manage_button_press(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn or not btn["enabled"]:
            return
        btn["pressed"] = True
        self._refresh_manage_button_state(name)

    def _on_manage_button_release(self, name: str):
        btn = self._canvas_buttons.get(name)
        if not btn:
            return
        should_fire = bool(btn["enabled"] and btn["pressed"] and btn["hover"])
        btn["pressed"] = False
        self._refresh_manage_button_state(name)
        if should_fire:
            try:
                btn["command"]()
            except Exception:
                pass

    def _make_entry(self, parent, textvariable=None, width=16, show=None):
        c = self._theme
        entry = tk.Entry(
            parent,
            textvariable=textvariable,
            width=width,
            show=show,
            bg=c["entry_bg"],
            fg=c["text"],
            insertbackground=c["text"],
            bd=0,
            relief=tk.FLAT,
            highlightthickness=0,
            font=self._font(9),
        )
        return entry

    def _make_button(self, parent, text, command, primary=False, width=12):
        c = self._theme
        bg = c["accent_pressed"] if primary else c["button_bg"]
        hover = c["accent"] if primary else c["button_hover"]
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            width=width,
            bg=bg,
            fg=c["text"],
            activebackground=hover,
            activeforeground=c["text"],
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            padx=8,
            pady=5,
            font=self._font(10, "bold"),
            cursor="hand2",
        )
        return btn

    def _build_750_quest_toggle(self, y: int) -> None:
        c = self._theme
        cv = self._canvas
        self.switch_750_only_var = tk.BooleanVar(
            value=self._config_manager.get_account_switch_750_only()
        )
        box = cv.create_rectangle(
            26, y, 40, y + 14, fill=c["entry_bg"], outline=c["widget_border"], width=1,
        )
        tick = cv.create_text(
            33, y + 6, text="X", fill=c["text"], font=self._font(10, "bold"),
            state="normal" if self.switch_750_only_var.get() else "hidden",
        )
        label = cv.create_text(
            50, y - 1, text="750-gold quests only (one 500 if all three are 500)",
            fill=c["text"], font=self._font(9), anchor="nw",
        )

        def toggle(_event=None):
            self._config_manager.set_account_switch_750_only(not self.switch_750_only_var.get())
            self.switch_750_only_var.set(self._config_manager.get_account_switch_750_only())
            cv.itemconfigure(tick, state="normal" if self.switch_750_only_var.get() else "hidden")

        for item in (box, tick, label):
            cv.tag_bind(item, "<Button-1>", toggle)
            cv.tag_bind(item, "<Enter>", lambda _e: cv.configure(cursor="hand2"))
            cv.tag_bind(item, "<Leave>", lambda _e: cv.configure(cursor=""))

    def _build_shutdown_toggle(self, y: int) -> None:
        """Canvas checkbox: power the PC off when the whole rotation is done.

        Saved on the click, not on the block's Save button. The two settings
        next to it are typed values that need a Save to be read back, but a
        checkbox that looks ticked and is not stored would, for this particular
        setting, mean a machine still running at 6am -- or one that powers off
        when the user did not ask. The visible state is always the stored one.
        """
        c = self._theme
        cv = self._canvas
        enabled = bool(self._config_manager.get_shutdown_pc_when_round_complete())
        self.shutdown_when_done_var = tk.BooleanVar(value=enabled)
        box = 14
        self._shutdown_box_item = cv.create_rectangle(
            26, y, 26 + box, y + box,
            fill=c["entry_bg"], outline=c["widget_border"], width=1,
        )
        self._shutdown_tick_item = cv.create_text(
            26 + box // 2, y + box // 2 - 1,
            text="X", fill=c["text"], font=self._font(10, "bold"), anchor="center",
        )
        self._shutdown_label_item = cv.create_text(
            50, y - 1,
            text="Shut down PC when all accounts are done",
            fill=c["text"], font=self._font(9), anchor="nw",
        )
        # Say plainly that this rides on quests mode -- in time mode the round
        # never ends, so the checkbox would look armed and never do anything.
        cv.create_text(
            26, y + 18,
            text="(quests mode only; a 2 min warning lets you cancel)",
            fill=c["text_muted"], font=self._font(8), anchor="nw",
        )
        for item in (self._shutdown_box_item, self._shutdown_tick_item, self._shutdown_label_item):
            cv.tag_bind(item, "<Button-1>", self._toggle_shutdown_when_round_complete)
            cv.tag_bind(item, "<Enter>", lambda _e: cv.configure(cursor="hand2"))
            cv.tag_bind(item, "<Leave>", lambda _e: cv.configure(cursor=""))
        self._refresh_shutdown_toggle_state()

    def _toggle_shutdown_when_round_complete(self, _event=None) -> None:
        enabled = not bool(self.shutdown_when_done_var.get())
        self._config_manager.set_shutdown_pc_when_round_complete(enabled)
        # Read the stored value back rather than trusting the flip: if the save
        # failed, the box must not claim the PC will power off.
        self.shutdown_when_done_var.set(
            bool(self._config_manager.get_shutdown_pc_when_round_complete())
        )
        self._refresh_shutdown_toggle_state()
        if self.shutdown_when_done_var.get() and not shutdown_scheduler.is_supported():
            messagebox.showwarning(
                "Not available here",
                "Automatic shutdown is implemented for Windows and Linux only. "
                "The setting is saved, but nothing will power off on this system.",
                parent=self,
            )

    def _refresh_shutdown_toggle_state(self) -> None:
        try:
            on = bool(self.shutdown_when_done_var.get())
            self._canvas.itemconfigure(
                self._shutdown_tick_item, state="normal" if on else "hidden"
            )
        except Exception:
            pass

    def _build_ui(self):
        c = self._theme
        cv = self._canvas
        self._content = cv
        self._canvas_buttons = {}
        self._manage_button_skin_cache = {}
        # Leave space for the run-wide shutdown timer below the completion toggle.
        self._create_manage_group_panel("switch_block", x=16, y=30, width=428, height=250)
        self._create_manage_group_panel("accounts_block", x=16, y=292, width=428, height=470)
        self._create_manage_group_panel("order_block", x=16, y=774, width=428, height=246)

        # Row 1: switch trigger mode (time vs quests, mutually exclusive) + time.
        cv.create_text(26, 46, text="Switch by:", fill=c["text"], font=self._font(10), anchor="nw")
        self.switch_mode_var = tk.StringVar(value=self._config_manager.get_account_switch_mode())
        mode_combo = ttk.Combobox(
            self, textvariable=self.switch_mode_var, values=["time", "quests"],
            state="readonly", width=8,
        )
        mode_combo.configure(style="ManageFire.TCombobox")
        cv.create_window(116, 44, anchor="nw", window=mode_combo, width=90)
        cv.create_text(216, 46, text="Time min:", fill=c["text_muted"], font=self._font(9), anchor="nw")
        self.switch_minutes_var = tk.StringVar(value=str(self._config_manager.get_account_switch_minutes()))
        time_entry = self._make_entry(self, textvariable=self.switch_minutes_var, width=5)
        cv.create_window(292, 44, anchor="nw", window=time_entry, width=56)
        cv.create_text(372, 46, text="(0=off)", fill=c["text_muted"], font=self._font(8), anchor="nw")
        # Row 2: quest-mode target + wins + save.
        # "Quests:" is a mode and a number: complete N per account per day, or
        # leave at most N open. The number field shows the active mode's value;
        # switching the mode swaps it to that mode's stored number.
        cv.create_text(26, 78, text="Quests:", fill=c["text_muted"], font=self._font(9), anchor="nw")
        self.switch_quest_target_var = tk.StringVar(
            value=self._quest_target_display(self._config_manager.get_account_switch_quest_target())
        )
        quest_target_combo = ttk.Combobox(
            self,
            textvariable=self.switch_quest_target_var,
            values=[self._QUEST_TARGET_COMPLETE, self._QUEST_TARGET_LEAVE],
            state="readonly",
            width=10,
        )
        quest_target_combo.configure(style="ManageFire.TCombobox")
        cv.create_window(88, 78, anchor="nw", window=quest_target_combo, width=100)
        self.switch_main_var = tk.StringVar(
            value=str(self._quest_target_value(self._config_manager.get_account_switch_quest_target()))
        )
        main_entry = self._make_entry(self, textvariable=self.switch_main_var, width=3)
        cv.create_window(196, 78, anchor="nw", window=main_entry, width=30)
        cv.create_text(232, 80, text="Wins 0-15:", fill=c["text_muted"], font=self._font(9), anchor="nw")
        self.switch_daily_var = tk.StringVar(value=str(self._config_manager.get_account_switch_daily_wins()))
        daily_entry = self._make_entry(self, textvariable=self.switch_daily_var, width=3)
        cv.create_window(312, 78, anchor="nw", window=daily_entry, width=30)
        quest_target_combo.bind("<<ComboboxSelected>>", lambda _e: self._sync_quest_target_entry())
        for _e in (time_entry, main_entry, daily_entry):
            _e.bind("<Return>", lambda _ev: self._save_switch_settings())
        self._create_manage_canvas_button(
            name="save_switch",
            text="Save",
            x=350,
            y=76,
            body_w=80,
            body_h=26,
            command=self._save_switch_settings,
            primary=True,
        )
        # Row 3: what happens after the LAST account finishes. It belongs here
        # rather than in the general settings because it only ever fires on the
        # end of an account rotation, which is configured in this very block.
        self._build_750_quest_toggle(y=114)
        self._build_shutdown_toggle(y=146)

        max_play_label = "Max play time:"
        cv.create_text(26, 192, text=max_play_label, fill=c["text"], font=self._font(9), anchor="nw")
        self.max_play_hours_var = tk.StringVar(value=format(self._config_manager.get_max_play_hours(), "g"))
        limit_entry = self._make_entry(self, textvariable=self.max_play_hours_var, width=7)
        cv.create_window(178, 190, anchor="nw", window=limit_entry, width=56)
        limit_entry.bind("<Return>", lambda _e: self._save_switch_settings())
        cv.create_text(250, 192, text="(hours; 0 = off, next run)", fill=c["text_muted"], font=self._font(8), anchor="nw")
        # Arena's daily reset decides which "day" the quest/win counters belong
        # to; it is a fixed UTC instant (09:00 by default), not local midnight.
        reset_label = "Reset (UTC hour):"
        cv.create_text(26, 224, text=reset_label, fill=c["text"], font=self._font(9), anchor="nw")
        self.daily_reset_var = tk.StringVar(value=str(self._config_manager.get_daily_reset_utc_hour()))
        reset_entry = self._make_entry(self, textvariable=self.daily_reset_var, width=3)
        cv.create_window(178, 222, anchor="nw", window=reset_entry, width=40)
        reset_entry.bind("<Return>", lambda _e: self._save_switch_settings())
        cv.create_text(226, 224, text="(0-23 UTC)", fill=c["text_muted"], font=self._font(8), anchor="nw")
        cv.create_text(26, 250, text="Finishes current match, then shuts down. 2 min to cancel.", fill=c["text_muted"], font=self._font(8), anchor="nw")

        cv.create_text(26, 306, text="Accounts (max 10)", fill=c["text"], font=self._font(13, "bold"), anchor="nw")
        cv.create_text(26, 336, text="#", fill=c["text_muted"], font=self._font(9), anchor="nw")
        cv.create_text(62, 336, text="Arena Name", fill=c["text_muted"], font=self._font(9), anchor="nw")
        cv.create_text(208, 336, text="Email", fill=c["text_muted"], font=self._font(9), anchor="nw")

        self._table_rows = []
        # Segoe UI at _font(9) needs a little air; 24 px rows keep names and
        # emails off each other's baselines at the reduced UI scales too.
        row_y_start = 356
        row_step = 24
        for idx in range(self._max_accounts):
            y = row_y_start + idx * row_step
            mid = y + row_step // 2
            tag = f"acct_row_{idx}"
            bg_item = cv.create_rectangle(22, y, 438, y + row_step, fill=c["row_bg"], outline=c["table_border"], tags=(tag,))
            idx_item = cv.create_text(30, mid, text=str(idx + 1), fill=c["text_muted"], font=self._font(9), anchor="w", tags=(tag,))
            name_item = cv.create_text(62, mid, text="", fill=c["text"], font=self._font(9, "bold"), anchor="w", tags=(tag,))
            email_item = cv.create_text(208, mid, text="", fill=c["text"], font=self._font(9), anchor="w", tags=(tag,))
            self._table_rows.append({"idx": idx_item, "name": name_item, "email": email_item, "bg": bg_item})
            self._canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e, row_idx=idx: self._select_account_row(row_idx))
            self._canvas.tag_bind(tag, "<Enter>", lambda _e: self._canvas.configure(cursor="hand2"))
            self._canvas.tag_bind(tag, "<Leave>", lambda _e: self._canvas.configure(cursor=""))

        # One name per account: the in-game MTGA screenName. It used to be two
        # fields -- a free-text "Name" plus an "Alias" that was actually the Arena
        # name -- which read backwards (the field called Alias was the hard
        # identity) and let the two drift apart, so the gold panel showed a label
        # that appeared nowhere in Arena. The Arena name is the only identity the
        # Player.log exposes, so it is the one that has to be right; the label is
        # now just the same string.
        cv.create_text(26, 612, text="Arena Name", fill=c["text_muted"], font=self._font(9), anchor="nw")
        name_entry = self._make_entry(self, textvariable=self.account_name_var, width=24)
        name_entry.bind("<Return>", lambda _e: self._save_selected_account())
        cv.create_window(118, 610, anchor="nw", window=name_entry, width=140)
        cv.create_text(280, 612, text="(as shown in Arena)", fill=c["text_muted"], font=self._font(8), anchor="nw")

        cv.create_text(26, 642, text="Email", fill=c["text_muted"], font=self._font(9), anchor="nw")
        email_entry = self._make_entry(self, textvariable=self.account_email_var, width=34)
        email_entry.bind("<Return>", lambda _e: self._save_selected_account())
        cv.create_window(118, 640, anchor="nw", window=email_entry, width=302)

        cv.create_text(26, 672, text="Password", fill=c["text_muted"], font=self._font(9), anchor="nw")
        password_entry = self._make_entry(self, textvariable=self.account_pw_var, width=34, show="*")
        password_entry.bind("<Return>", lambda _e: self._save_selected_account())
        cv.create_window(118, 670, anchor="nw", window=password_entry, width=302)

        self._create_manage_canvas_button(
            name="save_row",
            text="Save Row",
            x=26,
            y=706,
            body_w=104,
            body_h=30,
            command=self._save_selected_account,
            primary=True,
        )

        self._create_manage_canvas_button(
            name="delete_row",
            text="Delete Row",
            x=134,
            y=706,
            body_w=104,
            body_h=30,
            command=self._clear_selected_account_row,
            primary=False,
        )

        self._create_manage_canvas_button(
            name="save_accounts",
            text="Save Accounts",
            x=244,
            y=706,
            body_w=158,
            body_h=30,
            command=self._save_accounts,
            primary=False,
        )

        cv.create_text(26, 788, text="Account Play Order", fill=c["text"], font=self._font(10), anchor="nw")
        cv.create_line(22, 807, 438, 807, fill=c["table_border"], width=1)
        current_order = self._config_manager.get_account_play_order()
        self._order_vars = []
        self._order_combos = []
        # Two columns: slots 1–5 (left) and 6–10 (right)
        col_x = [(30, 48), (238, 256)]
        for idx in range(self._order_slots):
            col = idx // 5
            row = idx % 5
            lx, cx = col_x[col]
            y = 814 + row * 27
            cv.create_text(lx, y, text=str(idx + 1), fill=c["text_muted"], font=self._font(9), anchor="nw")
            var = tk.StringVar(value=current_order[idx] if idx < len(current_order) else "")
            combo = ttk.Combobox(
                self,
                textvariable=var,
                values=[],
                state="readonly",
                width=11,
            )
            combo.configure(style="ManageFire.TCombobox")
            cv.create_window(cx, y - 2, anchor="nw", window=combo, width=174)
            self._order_vars.append(var)
            self._order_combos.append(combo)
        # vertical divider between columns
        cv.create_line(230, 810, 230, 948, fill=c["table_border"], width=1)

        self._create_manage_canvas_button(
            name="save_order",
            text="Save Order",
            x=26,
            y=958,
            body_w=140,
            body_h=34,
            command=self._save_account_play_order,
            primary=False,
        )
        self._create_manage_canvas_button(
            name="close_bottom",
            text="Back",
            x=246,
            y=958,
            body_w=120,
            body_h=34,
            command=self.destroy,
            primary=False,
        )

    def _set_table_text(self, item: int, text: str, max_width: int):
        # Measure the rendered canvas item so even platform font substitutions
        # and rounding at fractional UI scales stay inside the column.
        value = text or ""
        self._canvas.itemconfigure(item, text=value)
        bounds = self._canvas.bbox(item)
        width = self._s(max_width)
        if bounds and bounds[2] - bounds[0] > width:
            while value:
                value = value[:-1]
                self._canvas.itemconfigure(item, text=value + "...")
                bounds = self._canvas.bbox(item)
                if bounds[2] - bounds[0] <= width:
                    break

    def _refresh_accounts_table(self):
        c = self._theme
        for idx, row_widgets in enumerate(self._table_rows):
            account = self._accounts_data[idx]
            selected = idx == self._selected_account_idx
            bg_fill = c["row_selected_bg"] if selected else c["row_bg"]
            bg_outline = c["accent"] if selected else c["table_border"]
            self._canvas.itemconfigure(row_widgets["bg"], fill=bg_fill, outline=bg_outline)
            self._canvas.itemconfigure(row_widgets["idx"], fill=c["accent"] if selected else c["text_muted"])
            name_fg = c["accent"] if selected else (c["text"] if account["name"] else c["text_muted"])
            email_fg = c["accent"] if selected else (c["text"] if account["email"] else c["text_muted"])
            self._canvas.itemconfigure(row_widgets["name"], fill=name_fg)
            self._set_table_text(row_widgets["name"], account["name"] or "click to edit", 136)
            self._canvas.itemconfigure(row_widgets["email"], fill=email_fg)
            self._set_table_text(row_widgets["email"], account["email"], 220)

    def _populate_details_fields(self):
        account = self._accounts_data[self._selected_account_idx]
        self.account_name_var.set(str(account.get("name", "")))
        self.account_email_var.set(str(account.get("email", "")))
        self.account_pw_var.set(str(account.get("pw", "")))

    def _apply_details_to_selected(self, validate: bool, show_error: bool = False) -> bool:
        name = (self.account_name_var.get() or "").strip()
        email = (self.account_email_var.get() or "").strip()
        pw = (self.account_pw_var.get() or "").strip()
        row_has_data = bool(name or email or pw)
        if validate and row_has_data and (not name or not email or not pw):
            if show_error:
                messagebox.showerror(
                    "Manage Accounts",
                    "Arena Name, Email and Password are all required for a "
                    "non-empty row.",
                    parent=self,
                )
            return False
        row = self._accounts_data[self._selected_account_idx]
        # Both keys are written from the one field: `screen_name` is what the bot
        # matches against the Arena log, `name` is what it labels the row with, and
        # keeping them equal is the point of having a single field.
        row["name"] = name
        row["screen_name"] = name
        row["email"] = email
        row["pw"] = pw
        if not name:
            row["folder"] = ""
        return True

    def _select_account_row(self, idx: int):
        if idx < 0 or idx >= len(self._accounts_data):
            return
        if not self._apply_details_to_selected(validate=False, show_error=False):
            return
        self._selected_account_idx = idx
        self._populate_details_fields()
        self._refresh_accounts_table()
        self._refresh_order_choices()
        self._canvas.focus_set()

    def _clear_selected_account_row(self):
        row = self._accounts_data[self._selected_account_idx]
        row["name"] = ""
        row["screen_name"] = ""
        row["email"] = ""
        row["pw"] = ""
        row["folder"] = ""
        # This slot no longer stands for the account that was here. Leaving its
        # on-disk name behind would make the NEXT account typed into the slot look
        # like a rename of the deleted one -- inheriting its play-order position
        # and, worse, its manual pin, so the bot would claim to be signed into an
        # account it has never logged into.
        row["stored_name"] = ""
        row["arena_verified"] = False
        self.account_name_var.set("")
        self.account_email_var.set("")
        self.account_pw_var.set("")
        self._refresh_accounts_table()
        self._refresh_order_choices()
        self.lift()
        self.focus_force()

    def _save_selected_account(self):
        if not self._apply_details_to_selected(validate=True, show_error=True):
            return
        self._refresh_accounts_table()
        self._refresh_order_choices()
        self.lift()
        self.focus_force()

    def _collect_accounts_for_save(self):
        accounts = []
        seen = set()
        for idx, row in enumerate(self._accounts_data, start=1):
            name = (row.get("name", "") or "").strip()
            email = (row.get("email", "") or "").strip()
            pw = (row.get("pw", "") or "").strip()
            if not name and not email and not pw:
                continue
            if not name or not email or not pw:
                raise ValueError(
                    f"Row {idx}: Arena Name, Email and Password are required."
                )
            # The Arena name is the account's only identity in the Player.log, so a
            # duplicate would make two rows indistinguishable -- rotation would
            # skip an account and its farmed gold would land on the other row.
            key = name.casefold()
            if key in seen:
                raise ValueError(
                    f"Duplicate Arena Name: {name}. Each account needs its own "
                    "in-game name."
                )
            seen.add(key)
            accounts.append(
                {
                    "name": name,
                    "screen_name": name,
                    "email": email,
                    "pw": pw,
                    "folder": row.get("folder", ""),
                }
            )
        base_groups: dict[str, list[str]] = {}
        for account in accounts:
            arena_name = account["screen_name"]
            base_groups.setdefault(
                arena_name.split("#", 1)[0].strip().casefold(), []
            ).append(arena_name)
        for same_base_names in base_groups.values():
            if len(same_base_names) > 1 and any(
                re.fullmatch(r".+#[0-9]+", arena_name) is None
                for arena_name in same_base_names
            ):
                raise ValueError(
                    "Accounts sharing an Arena name must each use the full "
                    "Name#digits shown in Arena."
                )
        return accounts

    def _collect_pending_renames(self) -> dict[str, str]:
        """{old name -> new name} for rows this save renames, in their original
        spelling so the mapping can be inverted if the save then fails.

        Only rows that still have their credentials: a row the user cleared is a
        deletion, and treating it as a rename would drag a dead name through the
        play order."""
        renames = {}
        for row in self._accounts_data:
            old = str(row.get("stored_name", "")).strip()
            new = str(row.get("name", "")).strip()
            if not old or not new or old.casefold() == new.casefold():
                continue
            if not str(row.get("email", "")).strip() or not str(row.get("pw", "")).strip():
                continue
            renames[old] = new
        return renames

    @classmethod
    def _quest_target_display(cls, target: str) -> str:
        """The dropdown spelling of a stored quest-target mode."""
        return cls._QUEST_TARGET_LEAVE if target == "leave" else cls._QUEST_TARGET_COMPLETE

    @staticmethod
    def _quest_target_mode(display: str) -> str:
        """The stored mode for a dropdown spelling ("leave open" -> "leave")."""
        return "leave" if str(display or "").strip().lower().startswith("leave") else "complete"

    def _quest_target_value(self, target: str) -> int:
        """The number the field shows for one mode: open slots, or completions."""
        if target == "leave":
            return self._config_manager.get_account_switch_quests_to_leave()
        return self._config_manager.get_account_switch_quests_to_complete()

    def _sync_quest_target_entry(self) -> None:
        """Show the stored number for the mode just picked in the dropdown."""
        target = self._quest_target_mode(self.switch_quest_target_var.get())
        self.switch_main_var.set(str(self._quest_target_value(target)))

    def _save_switch_settings(self):
        try:
            self._config_manager.set_max_play_hours(self.max_play_hours_var.get())
        except (ValueError, OSError) as exc:
            messagebox.showerror("Max play time", str(exc), parent=self)
            return
        self.max_play_hours_var.set(format(self._config_manager.get_max_play_hours(), "g"))
        # Mode (time vs quests -- mutually exclusive).
        mode = (self.switch_mode_var.get() or "time").strip().lower()
        self._config_manager.set_account_switch_mode(mode)
        # Time interval (minutes, 0 = off).
        raw = (self.switch_minutes_var.get() or "").strip()
        if raw != "":
            try:
                minutes = max(0, int(raw))
                self.switch_minutes_var.set(str(minutes))
                self._config_manager.set_account_switch_minutes(minutes)
            except ValueError:
                pass
        # Quest target: complete N per account per day, or leave N open. The
        # same field carries the number, and which setting it belongs to is
        # decided by the mode.
        target = self._quest_target_mode(self.switch_quest_target_var.get())
        self._config_manager.set_account_switch_quest_target(target)
        raw_m = (self.switch_main_var.get() or "").strip()
        if raw_m != "":
            try:
                mq = max(0, min(3, int(raw_m)))
                self.switch_main_var.set(str(mq))
                if target == "leave":
                    self._config_manager.set_account_switch_quests_to_leave(mq)
                else:
                    self._config_manager.set_account_switch_quests_to_complete(mq)
            except ValueError:
                pass
        # Daily wins to reach (0-15).
        raw_d = (self.switch_daily_var.get() or "").strip()
        if raw_d != "":
            try:
                dw = max(0, min(15, int(raw_d)))
                self.switch_daily_var.set(str(dw))
                self._config_manager.set_account_switch_daily_wins(dw)
            except ValueError:
                pass
        # Arena's daily reset hour (0-23 UTC); applies to the day counters now.
        raw_r = (getattr(self, "daily_reset_var", None).get() if getattr(self, "daily_reset_var", None) else "").strip()
        if raw_r != "":
            try:
                hour = max(0, min(23, int(raw_r)))
                self.daily_reset_var.set(str(hour))
                self._config_manager.set_daily_reset_utc_hour(hour)
                daily_progress.configure(hour)
            except ValueError:
                pass
        if mode == "quests":
            if target == "leave":
                detail = (
                    f"quests (leave {self.switch_main_var.get()} open + "
                    f"{self.switch_daily_var.get()} wins)"
                )
            else:
                detail = (
                    f"quests (complete {self.switch_main_var.get()} per account + "
                    f"{self.switch_daily_var.get()} wins)"
                )
            if self._config_manager.get_account_switch_750_only():
                detail += "; 750-gold quests only (free a slot if full; next run)"
        else:
            detail = f"time ({self.switch_minutes_var.get()} min)"
        detail += f"; daily reset {self._config_manager.get_daily_reset_utc_hour()}:00 UTC"
        messagebox.showinfo("Saved", f"Account-switch settings saved: {detail}.\nMax play time: {self.max_play_hours_var.get()} hours (0 = off; applies next run).")

    def _refresh_order_choices(self):
        names = []
        # Both spellings a saved order can carry map to the label the row shows:
        # its own display (Arena) name and the name it still has on disk. Without
        # the second one, an order saved before the rows were renamed matches
        # nothing here and every slot silently blanks itself -- and the next Save
        # Order then writes that emptiness back to the config.
        display_by_key = {}
        for row in self._accounts_data:
            name = (row.get("name", "") or "").strip()
            if not name:
                continue
            if name not in names:
                names.append(name)
            stored = (row.get("stored_name", "") or "").strip()
            if stored:
                display_by_key.setdefault(stored.casefold(), name)
        for name in names:
            display_by_key[name.casefold()] = name
        choices = [""] + names
        for combo in self._order_combos:
            combo.configure(values=choices)
        used = set()
        for var in self._order_vars:
            current = (var.get() or "").strip()
            if not current:
                continue
            display = display_by_key.get(current.casefold())
            if not display or display.casefold() in used:
                var.set("")
                continue
            used.add(display.casefold())
            if display != current:
                var.set(display)

    def _save_accounts(self):
        if not self._apply_details_to_selected(validate=False, show_error=False):
            return
        self._refresh_accounts_table()
        self._refresh_order_choices()
        try:
            accounts = self._collect_accounts_for_save()
        except ValueError as e:
            # parent=self: this window is topmost, so a parentless dialog can
            # open behind it and the save looks like it silently did nothing.
            messagebox.showerror("Save Accounts", str(e), parent=self)
            return

        # Saving rewrites each account under the name in its row, which for a
        # legacy two-field row is a rename. Carry the play order and the manual pin
        # across it first -- save_managed_accounts drops order entries whose name it
        # doesn't recognise, so doing it afterwards would lose the order instead.
        renames = self._collect_pending_renames()
        self._config_manager.apply_account_renames(renames)

        try:
            saved_accounts = self._config_manager.save_managed_accounts(accounts)
        except Exception as e:
            # The rename above already reached the config, so an I/O failure here
            # leaves the settings ahead of the disk. Put them back rather than
            # leave the play order pointing at names no account file carries.
            self._config_manager.apply_account_renames(
                {new: old for old, new in renames.items()}
            )
            messagebox.showerror("Save Accounts", f"Failed to save accounts: {e}", parent=self)
            return

        saved_iter = iter(saved_accounts)
        for row in self._accounts_data:
            if row["name"] and row["email"] and row["pw"]:
                saved = next(saved_iter, {})
                row["folder"] = str(saved.get("folder", ""))
            else:
                row["folder"] = ""
            # This row now IS its on-disk name, so a second save is not a rename,
            # and the name it carries is on disk as the Arena name.
            row["stored_name"] = row["name"]
            row["arena_verified"] = bool(row["name"])

        self._refresh_order_choices()
        self._refresh_accounts_table()
        self.lift()
        self.focus_force()

    def _save_account_play_order(self):
        self._refresh_order_choices()
        order = [var.get().strip() for var in getattr(self, "_order_vars", [])]
        order = [item for item in order if item]
        self._config_manager.set_account_play_order(order)
        canonical_order = self._config_manager.get_account_play_order()
        self._config_manager.set_account_cycle_index(0)
        parent = getattr(self._parent, "master", None)
        if parent and getattr(parent, "bot_running", False) and getattr(parent, "_controller", None):
            try:
                parent._controller.set_account_play_order(canonical_order)
                parent._controller.set_account_cycle_index(0)
            except Exception:
                pass
        self.lift()
        self.focus_force()

    def destroy(self):
        callback = getattr(self, "_on_close_callback", None)
        try:
            super().destroy()
        finally:
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass
class LogWindow(tk.Toplevel):
    def __init__(self, parent, log_path: str):
        super().__init__(parent)
        self._ui_scale = _get_ui_scale_from_widget(parent)
        self.title(log_path)
        self.geometry(f"{self._s(800)}x{self._s(500)}")
        self.resizable(True, True)
        self.configure(bg="#1e1e1e")
        _apply_window_topmost(self, _get_ui_topmost_setting_from_widget(parent))
        self._log_path = log_path
        self._stopped = False

        frame = tk.Frame(self, bg="#1e1e1e", padx=12, pady=12)
        frame.pack(fill=tk.BOTH, expand=True)

        self.text = tk.Text(frame, wrap=tk.NONE, bg="#111111", fg="#dddddd", insertbackground="#dddddd")
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=self.text.yview)
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        self.text.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        frame.grid_rowconfigure(0, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        self.text.config(state=tk.DISABLED)
        self._refresh()

        back_btn = ttk.Button(
            frame,
            text="Back",
            command=self.destroy,
        )
        back_btn.grid(row=2, column=0, sticky="w", pady=(8, 0))
        _apply_submenu_theme(self)

    def _s(self, value: int | float) -> int:
        return max(1, int(round(float(value) * float(self._ui_scale))))

    def _refresh(self):
        if self._stopped:
            return
        try:
            with open(self._log_path, "r") as f:
                content = f.read()
        except Exception as e:
            content = f"(unable to read {self._log_path}: {e})"

        at_bottom = self.text.yview()[1] >= 0.999
        self.text.config(state=tk.NORMAL)
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", content)
        self.text.config(state=tk.DISABLED)
        if at_bottom:
            self.text.see(tk.END)

        self.after(1000, self._refresh)

    def destroy(self):
        self._stopped = True
        super().destroy()


def main():
    app = MTGBotUI()
    try:
        app.mainloop()
    finally:
        # The advisor would also exit on its own once its stdin closes.
        ForgeEngine.shutdown()


if __name__ == "__main__":
    main()
