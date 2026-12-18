from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from urllib.parse import urlparse
from typing import Optional

from proxy_manager import FreeProxyManager, MODE_LOCAL, MODE_INTERNATIONAL, MODE_LABELS, MAX_COMPUTERS
from site_audit import run_site_audit, normalize_target, is_allowed_site

if getattr(sys, "frozen", False):
    EXE_DIR = Path(sys.executable).resolve().parent
    APP_DIR = Path(getattr(sys, "_MEIPASS", EXE_DIR))
    USER_DIR = EXE_DIR
else:
    APP_DIR = Path(__file__).resolve().parent
    USER_DIR = APP_DIR

REPORTS = USER_DIR / "reports"
# Per-computer settings, kept next to the EXE (e.g. which computer number this is)
SETTINGS_FILE = USER_DIR / "automation_settings.json"


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(updates: dict):
    data = load_settings()
    data.update(updates)
    try:
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def resource_path(relative_path: str | Path) -> Path:
    """Resolve file path for normal and PyInstaller frozen runtime."""
    rel = Path(relative_path)
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / rel
        if p.exists():
            return p
    p_app = APP_DIR / rel
    if p_app.exists():
        return p_app
    p_user = USER_DIR / rel
    if p_user.exists():
        return p_user
    return p_app

# ----------------------------------------------------------------- theme

FONT = "Segoe UI"
FONT_SEMI = "Segoe UI Semibold"
FONT_MONO = "Cascadia Mono"

C = {
    "bg": "#eef2f7",
    "card": "#ffffff",
    "border": "#dbe2ea",
    "text": "#0f172a",
    "muted": "#64748b",
    "subtle": "#94a3b8",
    "header": "#0f172a",
    "header_sub": "#94a3b8",
    "primary": "#4f46e5",
    "primary_hover": "#4338ca",
    "danger": "#dc2626",
    "danger_hover": "#b91c1c",
    "success": "#059669",
    "warning": "#d97706",
    "purple": "#7c3aed",
    "field": "#f8fafc",
    "stripe": "#f8fafc",
    "select": "#e0e7ff",
    "console_bg": "#0b1220",
    "console_fg": "#cbd5e1",
}

# Per-mode accent: (strong, soft background)
MODE_ACCENT = {
    MODE_LOCAL: ("#ea580c", "#fff1e6"),
    MODE_INTERNATIONAL: ("#2563eb", "#e8f0ff"),
}

MODE_SHORT = {
    MODE_LOCAL: "Local  ·  India",
    MODE_INTERNATIONAL: "International",
}

MODE_HELP = {
    MODE_LOCAL: "Fetches Indian (IN) exit IPs only. Searches run on google.co.in with an Indian locale, timezone and location.",
    MODE_INTERNATIONAL: "Fetches foreign (non-IN) exit IPs only. Searches run on google.com, localised to each proxy's own country.",
}


def _enable_dpi_awareness():
    """Crisp text on Windows high-DPI displays."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        _enable_dpi_awareness()
        # Set Windows AppUserModelID BEFORE creating the Tk window so the taskbar
        # uses our custom icon instead of grouping under python.exe
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "googlesearch.automation"
            )
        except Exception:
            pass

        super().__init__()
        self.title("GoogleSearch Automation")

        # Set both small (title bar) and large (taskbar) icons
        self._taskbar_icons = []
        ico = resource_path("logo.ico")
        if ico.exists():
            try:
                self.wm_iconbitmap(default=str(ico))
            except Exception:
                pass
        logo_png = resource_path("assets/logo.png")
        icon_src = logo_png if logo_png.exists() else ico
        if icon_src.exists():
            try:
                from PIL import Image, ImageTk
                base_img = Image.open(icon_src)
                for sz in (64, 32, 16):
                    self._taskbar_icons.append(
                        ImageTk.PhotoImage(base_img.resize((sz, sz), Image.Resampling.LANCZOS))
                    )
                self.iconphoto(True, *self._taskbar_icons)
            except Exception:
                pass

        # Scale the window to the screen DPI (Tk default is 96 dpi == 1.333 px/pt)
        try:
            self._ui_scale = max(1.0, float(self.tk.call("tk", "scaling")) / 1.3333)
        except Exception:
            self._ui_scale = 1.0
        s = self._ui_scale
        sw = max(640, self.winfo_screenwidth())
        sh = max(480, self.winfo_screenheight())
        init_w = min(int(1320 * s), max(760, sw - 40))
        init_h = min(int(880 * s), max(520, sh - 70))
        min_w = min(int(820 * s), max(580, sw - 60))
        min_h = min(int(500 * s), max(400, sh - 90))
        self.geometry(f"{init_w}x{init_h}")
        self.minsize(min_w, min_h)
        self._init_w = init_w
        self.configure(bg=C["bg"])

        self.ip_mode_var = tk.StringVar(value=MODE_LOCAL)
        self.proxy_manager = FreeProxyManager(mode=MODE_LOCAL)
        self._proxy_refreshing = False

        # Multi-computer: which share of the proxy IPs this computer uses
        saved = load_settings()
        try:
            total = max(1, min(int(saved.get("total_computers", 1)), MAX_COMPUTERS))
            number = max(1, min(int(saved.get("computer_number", 1)), total))
        except Exception:
            number, total = 1, 1
        self.proxy_manager.set_slot(number, total)
        self.computer_number_var = tk.StringVar(value=str(number))
        self.total_computers_var = tk.StringVar(value=str(total))
        self.DEFAULT_TARGET_URLS = ["https://gmp360.in/", "https://corporateactions.in/"]
        self.target_url_var = tk.StringVar(value="https://corporateactions.in/")
        self.keywords_var = tk.StringVar(value="corporate actions, ai, financial data")
        self.search_mode_var = tk.BooleanVar(value=True)
        self.search_depth_var = tk.StringVar(value="10")
        self.require_confirm_var = tk.BooleanVar(value=False)
        self.pages_var = tk.StringVar(value="10")
        self.seconds_var = tk.StringVar(value="30")
        self.concurrent_workers_var = tk.StringVar(value="5")

        # Scheduler variables
        self.interval_val_var = tk.StringVar(value="1")
        self.interval_unit_var = tk.StringVar(value="Hours")
        self.auto_refresh_proxy_var = tk.BooleanVar(value=True)
        self.unattended_var = tk.BooleanVar(value=True)

        # Table / log helpers
        self.filter_var = tk.StringVar()
        self.autoscroll_var = tk.BooleanVar(value=True)
        self._visit_rows: list[dict] = []

        self._audit_running = False
        self._audit_stop_event = threading.Event()
        self._scheduler_running = False
        self._stop_scheduler_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._runs_count = 0

        # Live Analytics Metrics
        self.metric_searches = 0
        self.metric_clicks = 0
        self.metric_wander_seconds = 0
        self.last_ip = "None"

        self._setup_styles()
        self._build()
        self._bind_shortcuts()

    # ================================================================ STYLES

    def _setup_styles(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        self.style = st

        st.configure(".", font=(FONT, 10), background=C["bg"], foreground=C["text"])
        st.configure("TFrame", background=C["bg"])
        st.configure("Card.TFrame", background=C["card"])
        st.configure("TLabel", background=C["bg"], foreground=C["text"])

        # Buttons
        flat = dict(borderwidth=0, focusthickness=0, relief="flat", padding=(14, 8))
        st.configure("TButton", background="#e2e8f0", foreground=C["text"], font=(FONT_SEMI, 10),
                     bordercolor="#e2e8f0", lightcolor="#e2e8f0", darkcolor="#e2e8f0", **flat)
        st.map("TButton",
               background=[("disabled", "#eef2f7"), ("pressed", "#cbd5e1"), ("active", "#d5dde7")],
               foreground=[("disabled", C["subtle"])])

        for name, base, hover in (
            ("Primary", C["primary"], C["primary_hover"]),
            ("Danger", C["danger"], C["danger_hover"]),
        ):
            st.configure(f"{name}.TButton", background=base, foreground="white",
                         bordercolor=base, lightcolor=base, darkcolor=base, **flat)
            st.map(f"{name}.TButton",
                   background=[("disabled", "#cbd5e1"), ("pressed", hover), ("active", hover)],
                   bordercolor=[("disabled", "#cbd5e1"), ("active", hover)],
                   lightcolor=[("disabled", "#cbd5e1"), ("active", hover)],
                   darkcolor=[("disabled", "#cbd5e1"), ("active", hover)],
                   foreground=[("disabled", "#f8fafc")])
        st.configure("Big.Primary.TButton", font=(FONT_SEMI, 11), padding=(14, 11))

        st.configure("Ghost.TButton", background=C["card"], foreground=C["muted"], padding=(10, 6),
                     bordercolor=C["card"], lightcolor=C["card"], darkcolor=C["card"], borderwidth=0)
        st.map("Ghost.TButton", background=[("active", "#f1f5f9")], foreground=[("active", C["text"])])

        # Segmented mode toggle (radiobuttons drawn as tool buttons)
        st.layout("Seg.TRadiobutton", st.layout("Toolbutton"))
        st.configure("Seg.TRadiobutton", font=(FONT_SEMI, 10), padding=(10, 9), anchor="center",
                     background="#e9eef5", foreground="#475569", borderwidth=0, relief="flat",
                     bordercolor="#e9eef5", lightcolor="#e9eef5", darkcolor="#e9eef5")
        self._apply_segment_accent()

        # Inputs
        field = dict(fieldbackground=C["field"], bordercolor=C["border"], lightcolor=C["field"],
                     darkcolor=C["field"], padding=(8, 5))
        st.configure("TEntry", **field)
        st.configure("TSpinbox", arrowsize=13, background="#e2e8f0", **field)
        st.configure("TCombobox", arrowsize=13, background="#e2e8f0", **field)
        for w in ("TEntry", "TSpinbox", "TCombobox"):
            st.map(w, bordercolor=[("focus", C["primary"])], lightcolor=[("focus", C["field"])])
        st.map("TCombobox", fieldbackground=[("readonly", C["field"])])

        st.configure("Card.TCheckbutton", background=C["card"], foreground=C["text"], font=(FONT, 9),
                     indicatorbackground=C["field"], indicatorforeground=C["primary"],
                     bordercolor=C["border"], focusthickness=0)
        st.map("Card.TCheckbutton", background=[("active", C["card"])],
               indicatorbackground=[("selected", C["primary"]), ("active", "#eef2ff")],
               indicatorforeground=[("selected", "white")])

        # Progress bar
        st.configure("Mode.Horizontal.TProgressbar", troughcolor="#e9eef5", borderwidth=0, bordercolor="#e9eef5",
                     thickness=6, background=MODE_ACCENT[MODE_LOCAL][0],
                     lightcolor=MODE_ACCENT[MODE_LOCAL][0], darkcolor=MODE_ACCENT[MODE_LOCAL][0])

        # Notebook
        st.configure("TNotebook", background=C["bg"], borderwidth=1, tabmargins=(0, 0, 0, 0),
                     bordercolor=C["border"], lightcolor=C["card"], darkcolor=C["card"])
        st.configure("TNotebook.Tab", font=(FONT_SEMI, 10), padding=(18, 9), background="#e2e8f0",
                     foreground=C["muted"], borderwidth=0, lightcolor="#e2e8f0", bordercolor=C["bg"])
        st.map("TNotebook.Tab",
               background=[("selected", C["card"]), ("active", "#edf1f6")],
               foreground=[("selected", C["text"])],
               lightcolor=[("selected", C["card"])],
               expand=[("selected", (0, 0, 0, 0))])

        # Table
        st.configure("Treeview", background=C["card"], fieldbackground=C["card"], foreground=C["text"],
                     rowheight=int(30 * self._ui_scale), borderwidth=0, font=(FONT, 9))
        st.map("Treeview", background=[("selected", C["select"])], foreground=[("selected", C["text"])])
        st.configure("Treeview.Heading", background="#f1f5f9", foreground=C["muted"], relief="flat",
                     font=(FONT_SEMI, 9), padding=(8, 7), borderwidth=0, lightcolor="#f1f5f9",
                     darkcolor="#f1f5f9", bordercolor=C["border"])
        st.map("Treeview.Heading", background=[("active", "#e2e8f0")])

        # Scrollbars
        for orient in ("Vertical", "Horizontal"):
            st.configure(f"{orient}.TScrollbar", background="#cfd8e3", troughcolor=C["card"], borderwidth=0,
                         arrowsize=0, gripcount=0, lightcolor="#cfd8e3", darkcolor="#cfd8e3",
                         bordercolor=C["card"])
            st.map(f"{orient}.TScrollbar", background=[("active", "#94a3b8")])

    def _apply_segment_accent(self):
        strong, soft = MODE_ACCENT[self.ip_mode_var.get() if hasattr(self, "ip_mode_var") else MODE_LOCAL]
        self.style.map(
            "Seg.TRadiobutton",
            background=[("disabled", "selected", soft), ("selected", strong), ("disabled", "#eef2f7"),
                        ("active", "#dde4ee")],
            foreground=[("disabled", "selected", strong), ("selected", "white"), ("disabled", C["subtle"])],
            bordercolor=[("selected", strong)],
            lightcolor=[("selected", strong)],
            darkcolor=[("selected", strong)],
        )
        self.style.configure("Mode.Horizontal.TProgressbar", background=strong, lightcolor=strong, darkcolor=strong)

    # ================================================================ LAYOUT

    def _build(self):
        self._build_header()
        # Status bar is packed before the body so it stays visible when the window shrinks
        self._build_statusbar()

        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True)

        # Sidebar (scrollable & responsive to window width)
        base_side_w = min(int(372 * self._ui_scale), max(290, int(self._init_w * 0.34)))
        side_outer = tk.Frame(body, bg=C["bg"], width=base_side_w)
        side_outer.pack(side="left", fill="y", padx=(14, 0), pady=14)
        side_outer.pack_propagate(False)
        self.sidebar = self._scrollable(side_outer)

        def _resize_sidebar(e):
            if e.width > 100:
                new_sw = min(int(390 * self._ui_scale), max(270, int(e.width * 0.33)))
                if abs(side_outer.winfo_reqwidth() - new_sw) > 8:
                    side_outer.configure(width=new_sw)

        body.bind("<Configure>", _resize_sidebar)

        self._build_ip_card(self.sidebar)
        self._build_search_card(self.sidebar)

        # Main area
        main = tk.Frame(body, bg=C["bg"])
        main.pack(side="left", fill="both", expand=True, padx=14, pady=14)
        self._build_metrics(main)
        self._build_schedule_strip(main)
        self._build_tabs(main)

        self._apply_mode_labels()
        self._update_pool_display()
        self._refresh_mode_radios()
        self._render_tree()

    def _scrollable(self, outer) -> tk.Frame:
        canvas = tk.Canvas(outer, bg=C["bg"], highlightthickness=0, borderwidth=0)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=C["bg"])
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync(_e=None):
            canvas.update_idletasks()
            bbox = canvas.bbox("all")
            if bbox:
                canvas.configure(scrollregion=bbox)
            needs = inner.winfo_reqheight() > max(1, canvas.winfo_height())
            if needs and not vsb.winfo_ismapped():
                vsb.pack(side="right", fill="y", padx=(4, 0), before=canvas)
            elif not needs and vsb.winfo_ismapped():
                vsb.pack_forget()
                canvas.yview_moveto(0)

        inner.bind("<Configure>", _sync)
        canvas.bind("<Configure>", lambda e: (canvas.itemconfigure(win, width=max(1, e.width)), _sync()))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)

        def _is_descendant(widget, ancestor) -> bool:
            w = widget
            while w is not None:
                if w == ancestor:
                    return True
                w = getattr(w, "master", None)
            return False

        def _wheel(e):
            if inner.winfo_reqheight() <= max(1, canvas.winfo_height()):
                return
            try:
                hovered = self.winfo_containing(e.x_root, e.y_root)
            except Exception:
                hovered = None
            if hovered is not None and _is_descendant(hovered, outer):
                # Handle both standard mouse wheel (delta=120) and precision touchpads (delta<120)
                if getattr(e, "delta", 0):
                    units = -max(1, abs(int(e.delta)) // 120) if e.delta > 0 else max(1, abs(int(e.delta)) // 120)
                    canvas.yview_scroll(units, "units")
                elif getattr(e, "num", None) == 4:
                    canvas.yview_scroll(-1, "units")
                elif getattr(e, "num", None) == 5:
                    canvas.yview_scroll(1, "units")

        self.bind_all("<MouseWheel>", _wheel, add="+")
        self.bind_all("<Button-4>", _wheel, add="+")
        self.bind_all("<Button-5>", _wheel, add="+")
        return inner

    def _card(self, parent, title: str, subtitle: str | None = None, pady=(0, 14)) -> tk.Frame:
        card = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        card.pack(fill="x", pady=pady)
        head = tk.Frame(card, bg=C["card"])
        head.pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(head, text=title, bg=C["card"], fg=C["text"], font=(FONT_SEMI, 11)).pack(anchor="w")
        if subtitle:
            tk.Label(head, text=subtitle, bg=C["card"], fg=C["muted"], font=(FONT, 9),
                     justify="left", anchor="w").pack(anchor="w", pady=(1, 0))
        body = tk.Frame(card, bg=C["card"])
        body.pack(fill="both", expand=True, padx=16, pady=(10, 16))
        card.head = head
        return body

    def _field_label(self, parent, text: str):
        return tk.Label(parent, text=text.upper(), bg=C["card"], fg=C["muted"], font=(FONT_SEMI, 8))

    # ---------------------------------------------------------------- header

    def _build_header(self):
        bar = tk.Frame(self, bg=C["header"])
        bar.pack(fill="x")
        inner = tk.Frame(bar, bg=C["header"])
        inner.pack(fill="x", padx=20, pady=12)

        self._logo_photo = None
        logo_png = resource_path("assets/logo.png")
        if logo_png.exists():
            try:
                from PIL import Image, ImageTk
                img = Image.open(logo_png)
                # Ensure transparent or clean background and smooth downscale
                img = img.resize((36, 36), Image.Resampling.LANCZOS)
                self._logo_photo = ImageTk.PhotoImage(img)
                self.logo = tk.Label(inner, image=self._logo_photo, bg=C["header"])
                self.logo.pack(side="left")
            except Exception:
                self._logo_photo = None

        if self._logo_photo is None:
            self.logo = tk.Label(inner, text="CA", bg=MODE_ACCENT[MODE_LOCAL][0], fg="white",
                                 font=(FONT_SEMI, 13), width=3, pady=4)
            self.logo.pack(side="left")

        titles = tk.Frame(inner, bg=C["header"])
        titles.pack(side="left", padx=(12, 0))
        tk.Label(titles, text="GoogleSearch Automation", bg=C["header"],
                 fg="white", font=(FONT_SEMI, 14)).pack(anchor="w")
        self.sub_label = tk.Label(titles, text="", bg=C["header"], fg=C["header_sub"], font=(FONT, 9))
        self.sub_label.pack(anchor="w")

        chips = tk.Frame(inner, bg=C["header"])
        chips.pack(side="right")
        self.chip_activity = self._chip(chips)
        self.chip_pool = self._chip(chips)
        self.chip_mode = self._chip(chips)

    def _chip(self, parent) -> tk.Label:
        lbl = tk.Label(parent, text="", font=(FONT_SEMI, 9), padx=12, pady=5, bg="#1e293b", fg="white")
        lbl.pack(side="right", padx=(8, 0))
        return lbl

    # ------------------------------------------------------------- sidebar

    def _build_ip_card(self, parent):
        body = self._card(parent, "IP Mode & Proxy Pool", "Where IPs are fetched from and searches run.")

        seg = tk.Frame(body, bg="#e9eef5", padx=3, pady=3)
        seg.pack(fill="x")
        seg.columnconfigure((0, 1), weight=1, uniform="seg")
        self.mode_radios = []
        for col, mode in enumerate((MODE_LOCAL, MODE_INTERNATIONAL)):
            rb = ttk.Radiobutton(seg, text=MODE_SHORT[mode], value=mode, variable=self.ip_mode_var,
                                 command=self.on_mode_change, style="Seg.TRadiobutton", takefocus=False)
            rb.grid(row=0, column=col, sticky="ew", padx=(0, 2) if col == 0 else (2, 0))
            self.mode_radios.append(rb)

        self.mode_help = tk.Label(body, text="", bg=C["card"], fg=C["muted"], font=(FONT, 9),
                                  justify="left", anchor="w", wraplength=int(310 * self._ui_scale))
        self.mode_help.pack(fill="x", pady=(8, 12))

        # Multi-computer split
        pcs = tk.Frame(body, bg=C["card"])
        pcs.pack(fill="x", pady=(0, 4))
        pcs.columnconfigure((0, 1), weight=1, uniform="pc")
        self.computer_spins = []
        for col, (label, var) in enumerate((("This computer #", self.computer_number_var),
                                             ("Total computers", self.total_computers_var))):
            cell = tk.Frame(pcs, bg=C["card"])
            cell.grid(row=0, column=col, sticky="ew", padx=(0, 6) if col == 0 else (6, 0))
            self._field_label(cell, label).pack(anchor="w")
            sp = ttk.Spinbox(cell, from_=1, to=MAX_COMPUTERS, textvariable=var, width=6,
                             command=self.on_computer_slot_change)
            sp.pack(fill="x", pady=(4, 0))
            sp.bind("<Return>", lambda _e: self.on_computer_slot_change())
            sp.bind("<FocusOut>", lambda _e: self.on_computer_slot_change())
            self.computer_spins.append(sp)
        self.computer_help = tk.Label(body, text="", bg=C["card"], fg=C["muted"], font=(FONT, 9),
                                      justify="left", anchor="w", wraplength=int(310 * self._ui_scale))
        self.computer_help.pack(fill="x", pady=(4, 12))
        self._update_computer_help()

        # Pool stat
        stat = tk.Frame(body, bg=C["card"])
        stat.pack(fill="x")
        self.pool_count_lbl = tk.Label(stat, text="0", bg=C["card"], fg=C["text"], font=(FONT_SEMI, 24))
        self.pool_count_lbl.pack(side="left")
        stat_txt = tk.Frame(stat, bg=C["card"])
        stat_txt.pack(side="left", padx=(10, 0), fill="x", expand=True)
        self.pool_caption = tk.Label(stat_txt, text="verified proxies", bg=C["card"], fg=C["text"],
                                     font=(FONT_SEMI, 10), anchor="w")
        self.pool_caption.pack(anchor="w")
        self.pool_countries = tk.Label(stat_txt, text="", bg=C["card"], fg=C["muted"], font=(FONT, 9),
                                       anchor="w")
        self.pool_countries.pack(anchor="w")

        self.proxy_progress = ttk.Progressbar(body, style="Mode.Horizontal.TProgressbar", mode="determinate",
                                              maximum=100)
        self.proxy_progress.pack(fill="x", pady=(10, 6))

        self.proxy_status = tk.Label(body, text="No proxies loaded", bg=C["card"], fg=C["muted"],
                                     font=(FONT, 9), anchor="w", justify="left",
                                     wraplength=int(310 * self._ui_scale))
        self.proxy_status.pack(fill="x", pady=(0, 10))

        self.proxy_button = ttk.Button(body, text="", style="Primary.TButton", command=self.start_proxy_check)
        self.proxy_button.pack(fill="x")

        # Kept for compatibility with code that sets a title on the proxy box
        self.proxy_box = body.master

    def _build_search_card(self, parent):
        body = self._card(parent, "Search & Discovery", "Enter any target website and search keywords.")

        target_head = tk.Frame(body, bg=C["card"])
        target_head.pack(fill="x")
        self._field_label(target_head, "Target Website URL").pack(side="left")
        self.target_domain_lbl = tk.Label(target_head, text="", bg=C["card"], fg=C["primary"], font=(FONT_SEMI, 8))
        self.target_domain_lbl.pack(side="right")
        self.target_url_combo = ttk.Combobox(
            body,
            textvariable=self.target_url_var,
            values=self.DEFAULT_TARGET_URLS,
            state="normal",
        )
        self.target_url_combo.pack(fill="x", pady=(4, 10))
        self.target_url_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_target_display())
        self.target_url_var.trace_add("write", lambda *_: self._update_target_display())

        kw_head = tk.Frame(body, bg=C["card"])
        kw_head.pack(fill="x")
        self._field_label(kw_head, "Keywords (comma-separated)").pack(side="left")
        self.kw_count_lbl = tk.Label(kw_head, text="", bg=C["card"], fg=C["primary"], font=(FONT_SEMI, 8))
        self.kw_count_lbl.pack(side="right")
        ttk.Entry(body, textvariable=self.keywords_var).pack(fill="x", pady=(4, 12))
        self.keywords_var.trace_add("write", lambda *_: self._update_kw_count())
        self._update_kw_count()
        self._update_target_display()

        grid = tk.Frame(body, bg=C["card"])
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="g")
        fields = [
            ("Max pages", self.pages_var, 1, 100),
            ("Google depth", self.search_depth_var, 1, 20),
            ("Wander (sec)", self.seconds_var, 5, 300),
            ("Windows", self.concurrent_workers_var, 1, 20),
        ]
        for i, (label, var, lo, hi) in enumerate(fields):
            cell = tk.Frame(grid, bg=C["card"])
            cell.grid(row=i // 2, column=i % 2, sticky="ew", padx=(0, 6) if i % 2 == 0 else (6, 0), pady=(0, 10))
            self._field_label(cell, label).pack(anchor="w")
            ttk.Spinbox(cell, from_=lo, to=hi, textvariable=var, width=6).pack(fill="x", pady=(4, 0))

        ttk.Checkbutton(body, text="Organic discovery (search → click result → wander)",
                        variable=self.search_mode_var, style="Card.TCheckbutton").pack(anchor="w", pady=(2, 2))
        ttk.Checkbutton(body, text="Confirm each page in a popup before wandering",
                        variable=self.require_confirm_var, style="Card.TCheckbutton").pack(anchor="w", pady=(0, 12))

        self.audit_button = ttk.Button(body, text="▶  Run search audit", style="Big.Primary.TButton",
                                       command=self.start_single_audit)
        self.audit_button.pack(fill="x")
        self.audit_stop_button = ttk.Button(body, text="⏹  Stop audit", style="Danger.TButton",
                                            command=self.stop_audit, state="disabled")
        self.audit_stop_button.pack(fill="x", pady=(6, 0))
        tk.Label(body, text="Ctrl+Enter to run  ·  Esc to stop  ·  F5 to fetch proxies", bg=C["card"], fg=C["subtle"],
                 font=(FONT, 8)).pack(pady=(6, 0))

    def _build_schedule_strip(self, parent):
        strip = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        strip.pack(fill="x", pady=(0, 14))
        row = tk.Frame(strip, bg=C["card"])
        row.pack(fill="x", padx=14, pady=(10, 4))

        # Pack Start/Stop buttons on the right FIRST so they never clip on narrow screens
        self.sched_stop_btn = ttk.Button(row, text="⏹  Stop", style="Danger.TButton", command=self.stop_scheduler,
                                         state="disabled")
        self.sched_stop_btn.pack(side="right")
        self.sched_start_btn = ttk.Button(row, text="⏱  Start", style="Primary.TButton", command=self.start_scheduler)
        self.sched_start_btn.pack(side="right", padx=(0, 6))

        tk.Label(row, text="Recurring schedule", bg=C["card"], fg=C["text"], font=(FONT_SEMI, 10)).pack(side="left")
        self._field_label(row, "Every").pack(side="left", padx=(12, 6))
        ttk.Spinbox(row, from_=1, to=1440, width=5, textvariable=self.interval_val_var).pack(side="left")
        ttk.Combobox(row, textvariable=self.interval_unit_var, values=["Minutes", "Hours"], width=8,
                     state="readonly").pack(side="left", padx=(6, 0))

        self.auto_refresh_chk = ttk.Checkbutton(row, text="Auto-refresh proxies",
                                                variable=self.auto_refresh_proxy_var, style="Card.TCheckbutton")
        self.auto_refresh_chk.pack(side="left", padx=(12, 0))
        ttk.Checkbutton(row, text="Unattended", variable=self.unattended_var,
                        style="Card.TCheckbutton").pack(side="left", padx=(8, 0))

        status = tk.Frame(strip, bg=C["card"])
        status.pack(fill="x", padx=14, pady=(0, 10))
        self.sched_status_lbl = tk.Label(status, text="● Scheduler Inactive", bg=C["card"], fg="#666",
                                         font=(FONT_SEMI, 9), anchor="w")
        self.sched_status_lbl.pack(side="left")
        self.sched_count_lbl = tk.Label(status, text="Runs completed today: 0", bg=C["card"], fg=C["muted"],
                                        font=(FONT, 9))
        self.sched_count_lbl.pack(side="right")

    # ------------------------------------------------------------ main area

    def _build_metrics(self, parent):
        row = tk.Frame(parent, bg=C["bg"])
        row.pack(fill="x", pady=(0, 14))
        specs = [
            ("Keywords searched", "0", "#4f46e5"),
            ("Clicks & visits", "0", "#059669"),
            ("Click-through", "0%", "#7c3aed"),
            ("Time on site", "0s", "#d97706"),
            ("Latest IP", "None", "#0f172a"),
        ]
        cards = []
        for i, (title, val, color) in enumerate(specs):
            row.columnconfigure(i, weight=1, uniform="m")
            cards.append(self._create_metric_card(row, title, val, color, col=i))
        self.card_searches, self.card_clicks, self.card_ctr, self.card_dwell, self.card_ip = cards
        self.card_ip.config(font=(FONT_SEMI, 14))

    def _create_metric_card(self, parent, title: str, initial_value: str, color: str, col: int = 0):
        card = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 0))
        tk.Frame(card, bg=color, height=3).pack(fill="x")
        inner = tk.Frame(card, bg=C["card"])
        inner.pack(fill="both", expand=True, padx=14, pady=(10, 12))
        title_lbl = tk.Label(inner, text=title.upper(), bg=C["card"], fg=C["muted"], font=(FONT_SEMI, 8), anchor="w")
        title_lbl.pack(anchor="w")
        val_lbl = tk.Label(inner, text=initial_value, bg=C["card"], fg=color, font=(FONT_SEMI, 20), anchor="w")
        val_lbl.pack(anchor="w", pady=(2, 0))
        val_lbl.title_lbl = title_lbl
        return val_lbl

    def _build_tabs(self, parent):
        notebook = ttk.Notebook(parent)
        notebook.pack(fill="both", expand=True)
        self.notebook = notebook

        # --- Tab 1: live visits
        tab = tk.Frame(notebook, bg=C["card"])
        notebook.add(tab, text="Live visits")

        toolbar = tk.Frame(tab, bg=C["card"])
        toolbar.pack(fill="x", padx=14, pady=(12, 10))
        search_box = tk.Frame(toolbar, bg=C["card"])
        search_box.pack(side="left")
        tk.Label(search_box, text="⌕", bg=C["card"], fg=C["muted"], font=(FONT, 12)).pack(side="left")
        ttk.Entry(search_box, textvariable=self.filter_var, width=30).pack(side="left", padx=(4, 0))
        self.filter_var.trace_add("write", lambda *_: self._render_tree())
        self.rows_lbl = tk.Label(toolbar, text="", bg=C["card"], fg=C["muted"], font=(FONT, 9))
        self.rows_lbl.pack(side="left", padx=12)

        ttk.Button(toolbar, text="Clear", style="Ghost.TButton", command=self.clear_analytics).pack(side="right")
        ttk.Button(toolbar, text="Reports folder", style="Ghost.TButton",
                   command=self.open_reports_folder).pack(side="right", padx=(0, 4))

        tk.Frame(tab, bg=C["border"], height=1).pack(fill="x")

        table_frame = tk.Frame(tab, bg=C["card"])
        table_frame.pack(fill="both", expand=True)

        cols = ("time", "keyword", "status", "visited_url", "proxy_ip", "time_spent", "found_on")
        self.visits_tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=8)
        headings = {
            "time": ("Time", 72, "center", False),
            "keyword": ("Keyword", 130, "w", True),
            "status": ("Result", 160, "w", True),
            "visited_url": ("Landing URL", 190, "w", True),
            "proxy_ip": ("Proxy IP", 115, "w", False),
            "time_spent": ("Duration", 70, "center", False),
            "found_on": ("Found on", 150, "w", True),
        }
        for key, (text, width, anchor, stretch) in headings.items():
            self.visits_tree.heading(key, text=text, anchor=anchor)
            self.visits_tree.column(key, width=int(width * self._ui_scale), minwidth=int(50 * self._ui_scale),
                                    anchor=anchor, stretch=stretch)

        self.visits_tree.tag_configure("odd", background=C["stripe"])
        self.visits_tree.tag_configure("even", background=C["card"])
        self.visits_tree.tag_configure("ok", foreground=C["text"])
        self.visits_tree.tag_configure("fail", foreground="#b91c1c")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.visits_tree.yview)
        self.visits_tree.configure(yscrollcommand=scrollbar.set)
        self.visits_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.empty_lbl = tk.Label(
            self.visits_tree,
            text="No visits yet\nFetch proxies, then run a search audit — results stream in here live.",
            bg=C["card"], fg=C["subtle"], font=(FONT, 10), justify="center",
        )

        # --- Tab 2: console
        log_tab = tk.Frame(notebook, bg=C["console_bg"])
        notebook.add(log_tab, text="Console log")

        log_bar = tk.Frame(log_tab, bg="#111a2e")
        log_bar.pack(fill="x")
        tk.Label(log_bar, text="Activity", bg="#111a2e", fg="#e2e8f0", font=(FONT_SEMI, 9)).pack(
            side="left", padx=12, pady=8)
        for text, cmd in (("Clear", self._clear_log), ("Copy all", self._copy_log)):
            tk.Button(log_bar, text=text, command=cmd, bg="#1e293b", fg="#e2e8f0", activebackground="#334155",
                      activeforeground="white", relief="flat", bd=0, padx=10, pady=3, font=(FONT, 9),
                      cursor="hand2").pack(side="right", padx=(0, 8))
        tk.Checkbutton(log_bar, text="Auto-scroll", variable=self.autoscroll_var, bg="#111a2e", fg="#94a3b8",
                       selectcolor="#1e293b", activebackground="#111a2e", activeforeground="#e2e8f0",
                       font=(FONT, 9), bd=0, highlightthickness=0).pack(side="right", padx=8)

        log_wrap = tk.Frame(log_tab, bg=C["console_bg"])
        log_wrap.pack(fill="both", expand=True)
        mono = FONT_MONO if FONT_MONO in self.tk.call("font", "families") else "Consolas"
        self.log = tk.Text(log_wrap, height=12, wrap="word", state="disabled", font=(mono, 9),
                           bg=C["console_bg"], fg=C["console_fg"], insertbackground="white",
                           relief="flat", bd=0, padx=14, pady=10, selectbackground="#334155",
                           spacing1=2, spacing3=2)
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=log_sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        log_sb.pack(side="right", fill="y")
        self.log.tag_configure("ts", foreground="#475569")
        self.log.tag_configure("err", foreground="#f87171")
        self.log.tag_configure("warn", foreground="#fbbf24")
        self.log.tag_configure("ok", foreground="#4ade80")
        self.log.tag_configure("sched", foreground="#c4b5fd")
        self.log.tag_configure("mode", foreground="#7dd3fc")

    def _build_statusbar(self):
        bar = tk.Frame(self, bg="#e2e8f0")
        bar.pack(side="bottom", fill="x")
        self.status_left = tk.Label(bar, text=f"Reports → {REPORTS}", bg="#e2e8f0", fg=C["muted"],
                                    font=(FONT, 8), anchor="w")
        self.status_left.pack(side="left", padx=16, pady=4)
        self.status_right = tk.Label(bar, text="Proxy pool not refreshed yet", bg="#e2e8f0", fg=C["muted"],
                                     font=(FONT, 8))
        self.status_right.pack(side="right", padx=16, pady=4)

    def _bind_shortcuts(self):
        self.bind("<F5>", lambda _e: self.start_proxy_check())
        self.bind("<Control-Return>", lambda _e: self.start_single_audit())
        self.bind("<Escape>", lambda _e: self.stop_audit())

    # ============================================================== IP MODE

    def _mode_words(self) -> tuple[str, str]:
        """(adjective, short tag) for the current mode, e.g. ('Indian', 'IN')."""
        if self.proxy_manager.mode == MODE_LOCAL:
            return "Indian", "IN"
        return "International", "non-IN"

    def _apply_mode_labels(self):
        adj, tag = self._mode_words()
        mode = self.proxy_manager.mode
        strong, soft = MODE_ACCENT[mode]
        self._apply_segment_accent()
        self.mode_help.config(text=MODE_HELP[mode])
        self.proxy_button.config(text=f"Fetch & validate {adj} proxies")
        target_raw = (self.target_url_var.get() or "").strip() if hasattr(self, "target_url_var") else "corporateactions.in"
        target_h = urlparse(target_raw if "://" in target_raw else "https://" + target_raw).hostname or "corporateactions.in"
        slot = self.proxy_manager.slot_label
        self.sub_label.config(
            text=f"{target_h}  ·  Multi-window Pixel emulation  ·  Unique {adj} ({tag}) IPs"
                 + (f"  ·  {slot}" if slot else "")
        )
        self.auto_refresh_chk.config(text=f"Auto-refresh {adj} proxies")
        self.card_ip.title_lbl.config(text=f"LATEST {adj.upper()} IP")
        self.visits_tree.heading("proxy_ip", text=f"{adj} IP")
        if self._logo_photo is None:
            self.logo.config(bg=strong)
        self.chip_mode.config(text=MODE_LABELS[mode], bg=strong, fg="white")

    def _update_pool_display(self):
        st = self.proxy_manager.status()
        adj, _ = self._mode_words()
        n = st["pool_size"]
        self.pool_count_lbl.config(text=str(n), fg=C["text"] if n else C["subtle"])
        self.pool_caption.config(text=f"verified {adj} {'proxy' if n == 1 else 'proxies'}")
        if st["countries"]:
            self.pool_countries.config(text="Countries: " + ", ".join(st["countries"]))
        else:
            self.pool_countries.config(text="Pool empty — fetch to begin" if not n else "")
        chip_bg = "#064e3b" if n else "#3f1d1d"
        self.chip_pool.config(text=f"{n} {'proxy' if n == 1 else 'proxies'} ready" if n else "No proxies", bg=chip_bg,
                              fg="#a7f3d0" if n else "#fecaca")
        if st["last_refresh"]:
            when = datetime.fromtimestamp(st["last_refresh"]).strftime("%H:%M:%S")
            self.status_right.config(text=f"{self.proxy_manager.mode_label} pool refreshed at {when}")
        else:
            self.status_right.config(text=f"{self.proxy_manager.mode_label} pool not refreshed yet")
        if not self._proxy_refreshing:
            self.proxy_progress.config(mode="determinate")
            self.proxy_progress["value"] = 100 if n else 0

    def _busy(self) -> bool:
        return self._audit_running or self._scheduler_running or self._proxy_refreshing

    def on_mode_change(self):
        new_mode = self.ip_mode_var.get()
        if new_mode == self.proxy_manager.mode:
            return
        if self._busy():
            self.ip_mode_var.set(self.proxy_manager.mode)
            messagebox.showwarning(
                "Busy",
                "Wait for the current proxy refresh / audit / schedule to finish (or stop it) before switching IP mode.",
            )
            return
        self.proxy_manager.set_mode(new_mode)
        self._apply_mode_labels()
        self.proxy_status.config(text="No proxies loaded")
        self._update_pool_display()
        self.write_log(
            f"IP mode switched to {self.proxy_manager.mode_label}. Previous pool cleared — "
            f"fetch & validate {self._mode_words()[0]} proxies before searching."
        )

    def _update_computer_help(self):
        slot = self.proxy_manager.slot_label
        if slot:
            self.computer_help.config(
                text=f"{slot}: this PC only uses its own share of the proxy IPs, so it never "
                     f"shares an IP with the other {self.proxy_manager.slot_count - 1} computer(s). "
                     f"Give every computer a different number.")
        else:
            self.computer_help.config(
                text="Running on several computers at once? Set the total, and give each computer "
                     "its own number so they never use the same IP.")

    def on_computer_slot_change(self):
        try:
            total = max(1, min(int(self.total_computers_var.get()), MAX_COMPUTERS))
            number = max(1, min(int(self.computer_number_var.get()), total))
        except (ValueError, tk.TclError):
            total, number = self.proxy_manager.slot_count, self.proxy_manager.slot_index + 1
        current = (self.proxy_manager.slot_index + 1, self.proxy_manager.slot_count)
        if (number, total) != current and self._busy():
            number, total = current
            messagebox.showwarning(
                "Busy",
                "Wait for the current proxy refresh / audit / schedule to finish (or stop it) "
                "before changing the computer number.",
            )
        self.computer_number_var.set(str(number))
        self.total_computers_var.set(str(total))
        if not self.proxy_manager.set_slot(number, total):
            return
        save_settings({"computer_number": number, "total_computers": total})
        self._update_computer_help()
        self._apply_mode_labels()
        self.proxy_status.config(text="No proxies loaded")
        self._update_pool_display()
        slot = self.proxy_manager.slot_label or "Single computer"
        self.write_log(f"{slot} selected. Proxy pool cleared — fetch & validate proxies again "
                       f"to get this computer's share of IPs.")

    def _refresh_mode_radios(self):
        """Lock the mode switch while busy and update the activity chip."""
        state = "disabled" if self._busy() else "!disabled"
        for rb in self.mode_radios:
            rb.state([state])
        for sp in getattr(self, "computer_spins", []):
            sp.state([state])

        if self._proxy_refreshing:
            text, bg, fg = "● Fetching proxies", "#422006", "#fde68a"
        elif self._audit_running:
            text, bg, fg = "● Audit running", "#064e3b", "#a7f3d0"
        elif self._scheduler_running:
            text, bg, fg = "● Schedule active", "#2e1065", "#ddd6fe"
        else:
            text, bg, fg = "● Idle", "#1e293b", "#94a3b8"
        self.chip_activity.config(text=text, bg=bg, fg=fg)
        self.audit_button.config(text="⏳  Audit running…" if self._audit_running else "▶  Run search audit")
        self.audit_stop_button.config(
            state="normal" if self._audit_running and not self._audit_stop_event.is_set() else "disabled"
        )

    # ============================================================ ANALYTICS

    def _update_target_display(self):
        raw = (self.target_url_var.get() or "").strip()
        if not raw:
            raw = "https://corporateactions.in/"
        if not raw.startswith("http://") and not raw.startswith("https://"):
            raw = "https://" + raw
        try:
            h = urlparse(raw).hostname or "corporateactions.in"
        except Exception:
            h = "corporateactions.in"
        if hasattr(self, "target_domain_lbl"):
            self.target_domain_lbl.config(text=f"Target: {h}")
        if hasattr(self, "sub_label"):
            adj, tag = self._mode_words()
            self.sub_label.config(
                text=f"{h}  ·  Multi-window Pixel emulation  ·  Unique {adj} ({tag}) IPs"
            )

    def _update_kw_count(self):
        n = len([k for k in self.keywords_var.get().split(",") if k.strip()])
        self.kw_count_lbl.config(text=f"{n} keyword{'s' if n != 1 else ''}")

    def update_metrics_display(self):
        self.card_searches.config(text=str(self.metric_searches))
        self.card_clicks.config(text=str(self.metric_clicks))
        ctr = (self.metric_clicks / self.metric_searches * 100) if self.metric_searches > 0 else 0
        self.card_ctr.config(text=f"{ctr:.1f}%")
        secs = self.metric_wander_seconds
        self.card_dwell.config(text=f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s")
        self.card_ip.config(text=self.last_ip)

    def record_visit_analytic(self, row: dict):
        """Called automatically whenever a search/visit record is generated."""
        kw = row.get("search_keyword") or "Direct"
        res = row.get("result") or ""
        url = row.get("final_url") or "Not reached"
        ip = row.get("proxy_ip_seen_by_site") or row.get("proxy") or ""
        elapsed = row.get("elapsed_seconds") or 0
        found_on = row.get("found_on") or "—"

        # Update counters
        self.metric_searches += 1
        target_raw = (self.target_url_var.get() or "").strip()
        try:
            is_target = is_allowed_site(url, normalize_target(target_raw)["allowed_hosts"])
        except ValueError:
            is_target = False
        ok = is_target and ("loaded" in res.lower() or "confirmed" in res.lower())
        if ok:
            self.metric_clicks += 1
            status_text = "✓ Visited & wandered"
        else:
            status_text = "✕ " + (res or "Not found")

        self.metric_wander_seconds += int(elapsed)
        row_ip = ip.replace("http://", "").replace("https://", "").split(":")[0] if ip else "—"
        if ip:
            self.last_ip = row_ip

        now_time = datetime.now().strftime("%H:%M:%S")
        self._visit_rows.insert(0, {
            "values": (now_time, kw, status_text, url, row_ip, f"{elapsed}s", found_on),
            "ok": ok,
        })
        self._render_tree()
        self.update_metrics_display()

    def _render_tree(self):
        tree = self.visits_tree
        tree.delete(*tree.get_children())
        q = self.filter_var.get().strip().lower()
        shown = 0
        for r in self._visit_rows:
            if q and not any(q in str(v).lower() for v in r["values"]):
                continue
            tree.insert("", "end", values=r["values"],
                        tags=("odd" if shown % 2 else "even", "ok" if r["ok"] else "fail"))
            shown += 1

        total = len(self._visit_rows)
        self.rows_lbl.config(text=f"{shown} of {total} rows" if q else f"{total} row{'s' if total != 1 else ''}")
        if shown == 0:
            self.empty_lbl.config(
                text="No matching rows" if total else
                "No visits yet\nFetch proxies, then run a search audit — results stream in here live."
            )
            self.empty_lbl.place(relx=0.5, rely=0.5, anchor="center")
        else:
            self.empty_lbl.place_forget()

    def open_reports_folder(self):
        REPORTS.mkdir(parents=True, exist_ok=True)
        os.startfile(str(REPORTS))

    def clear_analytics(self):
        self._visit_rows.clear()
        self.metric_searches = 0
        self.metric_clicks = 0
        self.metric_wander_seconds = 0
        self._render_tree()
        self.update_metrics_display()

    # ================================================================= LOG

    def write_log(self, message: str):
        self.after(0, self._append_log, message)

    @staticmethod
    def _log_tag(message: str) -> Optional[str]:
        low = message.lower()
        if "failed" in low or "error" in low or "🛑" in message:
            return "err"
        if "⚠" in message or "warning" in low or "captcha" in low or "busy" in low:
            return "warn"
        if "✅" in message or "complete" in low or "finished" in low or "verified" in low or "ready" in low:
            return "ok"
        if "[scheduler]" in low or "⏰" in message:
            return "sched"
        if "ip mode" in low:
            return "mode"
        return None

    def _append_log(self, message: str):
        self.log.configure(state="normal")
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.insert("end", f"{stamp}  ", ("ts",))
        tag = self._log_tag(message)
        self.log.insert("end", f"{message}\n", (tag,) if tag else ())
        if self.autoscroll_var.get():
            self.log.see("end")
        self.log.configure(state="disabled")

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _copy_log(self):
        self.clipboard_clear()
        self.clipboard_append(self.log.get("1.0", "end-1c"))

    # =============================================================== PROXIES

    def start_proxy_check(self):
        if self._proxy_refreshing:
            return
        if self._audit_running or self._scheduler_running:
            messagebox.showwarning("Busy", "Stop the running audit / schedule before refreshing proxies.")
            return
        adj, _ = self._mode_words()
        self._proxy_refreshing = True
        self._refresh_mode_radios()
        self.proxy_button.config(state="disabled", text="Fetching…")
        self.proxy_status.config(text=f"Scraping public lists and validating {adj} exit IPs…")
        self.proxy_progress.config(mode="indeterminate")
        self.proxy_progress.start(12)
        self.write_log(f"[{self.proxy_manager.mode_label}] Starting {adj} proxy discovery and validation...")
        threading.Thread(target=self._proxy_worker, daemon=True).start()

    def _on_proxy_progress(self, found_count: int, target_count: int):
        if str(self.proxy_progress.cget("mode")) == "indeterminate":
            self.proxy_progress.stop()
            self.proxy_progress.config(mode="determinate")
        self.proxy_progress["value"] = min(100, found_count / max(1, target_count) * 100)
        self.proxy_status.config(text=f"Validating… {found_count} of {target_count} working proxies found")

    def _proxy_worker(self):
        try:
            def on_progress(found_count, target_count):
                self.after(0, self._on_proxy_progress, found_count, target_count)

            adj, _ = self._mode_words()
            result = self.proxy_manager.refresh(progress_callback=on_progress, target_valid=20)
            count = result["valid"]
            text = f"{count} working {adj} proxies from {result['candidates']} candidates checked"
            if result.get("countries") and self.proxy_manager.mode == MODE_INTERNATIONAL:
                text += f"  [{', '.join(result['countries'])}]"
            self.after(0, lambda: self.proxy_status.config(text=text))
            self.write_log(f"{adj} proxy check completed: " + text)
        except Exception as exc:
            self.write_log(f"Proxy refresh failed: {exc}")
            self.after(0, lambda e=str(exc): messagebox.showerror("Proxy refresh failed", e))
        finally:
            self._proxy_refreshing = False

            def _done():
                self.proxy_progress.stop()
                self.proxy_button.config(state="normal")
                self._apply_mode_labels()
                self._update_pool_display()
                self._refresh_mode_radios()

            self.after(0, _done)

    # ================================================================= AUDIT

    def _execute_audit(self, pages: int, seconds: int, is_scheduled: bool = False) -> Optional[Path]:
        raw_kws = self.keywords_var.get()
        keywords = [k.strip() for k in raw_kws.split(",") if k.strip()]
        search_first = self.search_mode_var.get()
        try:
            search_depth = max(1, min(20, int(self.search_depth_var.get())))
        except Exception:
            search_depth = 10

        try:
            concurrent_workers = max(1, int(self.concurrent_workers_var.get()))
        except Exception:
            concurrent_workers = 1

        headless = is_scheduled and self.unattended_var.get()
        if headless:
            confirm_fn = None
        else:
            confirm_fn = self._confirm_page_from_worker if self.require_confirm_var.get() else None

        def on_rec(row_data):
            self.after(0, self.record_visit_analytic, row_data)

        target_url = (self.target_url_var.get() or "").strip() or "https://corporateactions.in/"
        path = run_site_audit(
            target_url=target_url,
            max_pages=pages,
            seconds_per_page=seconds,
            output_dir=str(REPORTS),
            progress=self.write_log,
            proxy_manager=self.proxy_manager,
            confirm_page=confirm_fn,
            keywords=keywords,
            search_first=search_first,
            search_depth=search_depth,
            on_record=on_rec,
            concurrent_workers=concurrent_workers,
            computer_label=self.proxy_manager.slot_label,
            stop_event=self._audit_stop_event,
            headless=headless,
        )
        return path

    def stop_audit(self):
        """Stop button: signal every audit window to close as soon as possible."""
        if not self._audit_running or self._audit_stop_event.is_set():
            return
        self._audit_stop_event.set()
        self.audit_stop_button.config(state="disabled")
        self.audit_button.config(text="⏹  Stopping…")
        self.write_log("🛑 Stop requested — closing all audit windows and saving a partial report...")

    def _target_is_valid(self) -> bool:
        raw = (self.target_url_var.get() or "").strip()
        try:
            info = normalize_target(raw)
        except ValueError:
            messagebox.showerror(
                "Invalid target website",
                "Enter a valid website URL or domain, e.g. https://corporateactions.in/ or corporateactions.in",
            )
            return False
        self.write_log(
            f"🔒 Strict target: only {' / '.join(info['allowed_hosts'])} will be clicked or opened. "
            "Results from any other website are ignored, even if they match the keyword."
        )
        return True

    def start_single_audit(self):
        if self._audit_running:
            return
        try:
            pages = int(self.pages_var.get())
            seconds = int(self.seconds_var.get())
            if not 1 <= pages <= 100 or not 5 <= seconds <= 300:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Invalid settings", "Pages must be 1–100 and visible wandering time must be 5–300 seconds."
            )
            return

        if not self._target_is_valid():
            return

        if self._proxy_refreshing:
            messagebox.showwarning("Proxy refresh running", "Wait for the proxy refresh to finish first.")
            return

        if self.proxy_manager.status()["pool_size"] < 1:
            adj, _ = self._mode_words()
            messagebox.showwarning(
                "No working proxies", f"Click 'Fetch & validate {adj} proxies' before starting the audit."
            )
            return

        self._audit_running = True
        self._audit_stop_event = threading.Event()
        self.audit_button.config(state="disabled")
        self._refresh_mode_radios()
        self.notebook.select(0)
        self.write_log(f"Starting audit in {self.proxy_manager.mode_label} mode.")
        threading.Thread(target=self._single_audit_worker, args=(pages, seconds), daemon=True).start()

    def _single_audit_worker(self, pages: int, seconds: int):
        try:
            path = self._execute_audit(pages, seconds, is_scheduled=False)
            self.write_log(f"Single audit finished. Report saved: {path}")
        except Exception as exc:
            self.write_log(f"Audit failed: {exc}")
            self.after(0, lambda e=str(exc): messagebox.showerror("Audit failed", e))
        finally:
            self._audit_running = False
            self.after(0, lambda: self.audit_button.config(state="normal"))
            self.after(0, self._refresh_mode_radios)

    # ============================================================= SCHEDULER

    def start_scheduler(self):
        if self._scheduler_running:
            return

        try:
            val = float(self.interval_val_var.get())
            if val <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid interval", "Please enter a positive number for interval.")
            return

        unit = self.interval_unit_var.get()
        interval_seconds = val * 3600 if unit == "Hours" else val * 60

        if interval_seconds < 10:
            messagebox.showerror("Interval too short", "Interval must be at least 10 seconds.")
            return

        try:
            pages = int(self.pages_var.get())
            seconds = int(self.seconds_var.get())
        except ValueError:
            messagebox.showerror("Invalid settings", "Please check Pages and Wandering Time values.")
            return

        if not self._target_is_valid():
            return

        if self._proxy_refreshing:
            messagebox.showwarning("Proxy refresh running", "Wait for the proxy refresh to finish first.")
            return

        self._scheduler_running = True
        self._refresh_mode_radios()
        self._stop_scheduler_event.clear()
        self.sched_start_btn.config(state="disabled")
        self.sched_stop_btn.config(state="normal")
        self.sched_status_lbl.config(
            text="● Active: Scheduled recurring automation initialized...", foreground="#0b8043"
        )

        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop, args=(interval_seconds, pages, seconds), daemon=True
        )
        self._scheduler_thread.start()

    def stop_scheduler(self):
        if not self._scheduler_running:
            return
        self.write_log("🛑 Stopping scheduler and the run in progress...")
        self._stop_scheduler_event.set()
        self._audit_stop_event.set()
        self.sched_status_lbl.config(text="● Stopping scheduler...", foreground="#b06000")
        self.sched_stop_btn.config(state="disabled")

    def _on_scheduler_stopped(self):
        self._scheduler_running = False
        self.sched_start_btn.config(state="normal")
        self.sched_stop_btn.config(state="disabled")
        self.sched_status_lbl.config(text="● Scheduler Inactive", foreground="#666")
        self._refresh_mode_radios()
        self.write_log("Scheduler has stopped.")

    # Multi-computer scheduling: stagger each PC's runs so they don't all hit the
    # proxy-list websites at the same second, and never let an empty refresh fail a run.
    STAGGER_STEP_SECONDS = 40       # computer N starts (N-1) x this later (capped by interval)
    RUN_JITTER_SECONDS = 15         # random extra wait per run so PCs never drift into lockstep
    REFRESH_RETRY_WAITS = (20, 45, 90)

    def _sched_wait(self, seconds: float, status_prefix: str) -> bool:
        """Interruptible wait with a countdown. Returns False if the scheduler was stopped."""
        end = time.time() + seconds
        while time.time() < end:
            if self._stop_scheduler_event.wait(timeout=1.0):
                return False
            rem = max(0, int(end - time.time()))
            txt = f"{status_prefix} {rem // 60:02d}m {rem % 60:02d}s"
            self.after(0, lambda st=txt: self.sched_status_lbl.config(text=st, foreground="#0b8043"))
        return not self._stop_scheduler_event.is_set()

    def _stagger_offset(self, interval_seconds: float) -> float:
        pm = self.proxy_manager
        if pm.slot_count <= 1:
            return 0.0
        step = min(self.STAGGER_STEP_SECONDS, interval_seconds / pm.slot_count)
        return pm.slot_index * step

    def _scheduled_proxy_refresh(self, pages: int) -> bool:
        """Refresh this PC's proxies for a scheduled run. Retries with back-off
        and keeps the previous pool if the lists are busy. True if proxies are ready."""
        adj, _ = self._mode_words()
        try:
            windows = max(1, int(self.concurrent_workers_var.get()))
        except Exception:
            windows = 1
        target = min(30, max(10, pages, windows * 2))
        for attempt, retry_wait in enumerate((0,) + self.REFRESH_RETRY_WAITS):
            if retry_wait and not self._sched_wait(
                    retry_wait, f"● Proxy lists busy — retrying refresh (attempt {attempt + 1}) in"):
                return False
            self.write_log(f"⏰ [Scheduler] Refreshing {adj} proxies for this run"
                           f"{f' (attempt {attempt + 1})' if attempt else ''}...")
            try:
                res = self.proxy_manager.refresh(target_valid=target, keep_on_empty=True)
                if res.get("kept_previous"):
                    self.write_log(f"⏰ [Scheduler] No new {adj} proxies right now — reusing the previous "
                                   f"pool of {res['valid']}.")
                else:
                    self.write_log(f"⏰ [Scheduler] {adj} proxy pool ready: {res['valid']} verified proxies available.")
                self.after(0, lambda c=res["valid"], a=adj: self.proxy_status.config(text=f"{c} working {a} proxies"))
                self.after(0, self._update_pool_display)
            except Exception as p_err:
                self.write_log(f"⏰ [Scheduler] Proxy refresh warning: {p_err}")
            if self.proxy_manager.status()["pool_size"] > 0:
                return True
        return False

    def _scheduler_loop(self, interval_seconds: float, pages: int, seconds: int):
        offset = self._stagger_offset(interval_seconds)
        if offset > 0:
            self.write_log(f"⏰ [Scheduler] {self.proxy_manager.slot_label}: starting {offset:.0f}s after "
                           f"computer 1 so the PCs don't fetch proxies at the same moment.")
            if not self._sched_wait(offset, "● Staggered start in"):
                self._scheduler_running = False
                self.after(0, self._on_scheduler_stopped)
                return

        while not self._stop_scheduler_event.is_set():
            self._runs_count += 1
            current_run = self._runs_count
            start_time_str = datetime.now().strftime("%H:%M:%S")

            self.after(
                0,
                lambda: self.sched_status_lbl.config(
                    text=f"● Active: Run #{current_run} in progress ({start_time_str})...", foreground="#0b8043"
                ),
            )
            self.after(
                0, lambda: self.sched_count_lbl.config(text=f"Runs completed today: {current_run - 1}")
            )
            self.write_log(f"⏰ [Scheduler] Starting automated run #{current_run} at {start_time_str}...")

            ready = True
            if self.auto_refresh_proxy_var.get() or self.proxy_manager.status()["pool_size"] < 1:
                ready = self._scheduled_proxy_refresh(pages)
                if self._stop_scheduler_event.is_set():
                    break

            if not ready:
                # Don't start an audit that would fail; try again next interval.
                self.write_log(f"⚠️ [Scheduler] Run #{current_run} skipped: no working proxies for "
                               f"{self.proxy_manager.slot_label or 'this computer'} yet. Will try again next interval.")
            else:
                self._audit_stop_event = threading.Event()
                self._audit_running = True
                self.after(0, self._refresh_mode_radios)
                try:
                    report_path = self._execute_audit(pages, seconds, is_scheduled=True)
                    self.write_log(f"✅ [Scheduler] Run #{current_run} complete. Saved: {report_path}")
                except Exception as e:
                    self.write_log(f"⚠️ [Scheduler] Run #{current_run} encountered an issue: {e}")
                finally:
                    self._audit_running = False
                    self.after(0, self._refresh_mode_radios)

            self.after(
                0, lambda: self.sched_count_lbl.config(text=f"Runs completed today: {current_run}")
            )

            if self._stop_scheduler_event.is_set():
                break

            next_run_ts = time.time() + interval_seconds + random.uniform(
                0, min(self.RUN_JITTER_SECONDS, interval_seconds * 0.1))
            next_clock_str = datetime.fromtimestamp(next_run_ts).strftime("%H:%M:%S")
            val = self.interval_val_var.get()
            unit = self.interval_unit_var.get()
            self.write_log(
                f"⏰ [Scheduler] Waiting {val} {unit}. Next run #{current_run + 1} scheduled at {next_clock_str}."
            )

            while time.time() < next_run_ts:
                if self._stop_scheduler_event.wait(timeout=1.0):
                    break
                rem = max(0, int(next_run_ts - time.time()))
                hours = rem // 3600
                mins = (rem % 3600) // 60
                secs = rem % 60
                countdown_str = f"{hours}h {mins:02d}m {secs:02d}s" if hours > 0 else f"{mins:02d}m {secs:02d}s"
                status_txt = f"● Active: Run #{current_run} done. Next in {countdown_str} (at {next_clock_str})"
                self.after(0, lambda st=status_txt: self.sched_status_lbl.config(text=st, foreground="#0b8043"))

        self._scheduler_running = False
        self.after(0, self._on_scheduler_stopped)

    def _confirm_page_from_worker(self, info: dict) -> bool:
        event = threading.Event()
        answer = {"confirmed": False}

        def ask_on_ui_thread():
            host = urlparse(info["final_url"]).hostname or "(unknown)"
            kw_label = f"Search keyword: '{info['search_keyword']}'\n" if info.get("search_keyword") else ""
            target_str = (self.target_url_var.get() or "").strip() or "https://corporateactions.in/"
            details = (
                f"{kw_label}"
                f"Expected website: {target_str}\n"
                f"Actual browser URL: {info['final_url']}\n"
                f"Actual host: {host}\n"
                f"Page title: {info['title']}\n"
                f"HTTP status: {info['http_status']}\n"
                f"Proxy server: {info['proxy']}\n"
                f"IP mode: {self.proxy_manager.mode_label}\n"
                f"Verified proxy IP: {info['proxy_ip']} ({info.get('proxy_location', '')})\n"
                f"Keywords matched: {info.get('keywords_matched', 'None')}\n\n"
                f"Is this the correct {target_str} page?"
            )
            answer["confirmed"] = messagebox.askyesno("Confirm website identity", details)
            event.set()

        self.after(0, ask_on_ui_thread)
        event.wait()
        return answer["confirmed"]


def main():
    REPORTS.mkdir(exist_ok=True)
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
