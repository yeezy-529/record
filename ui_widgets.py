"""Reusable gradient buttons and safe message dialogs."""
import tkinter as tk
from tkinter import messagebox
from PIL import Image, ImageDraw, ImageTk

def _safe_messagebox(method, title, message):
    try:
        method(title, message)
    except Exception:
        pass

def safe_messagebox_info(title, message):
    _safe_messagebox(messagebox.showinfo, title, message)

def safe_messagebox_error(title, message):
    _safe_messagebox(messagebox.showerror, title, message)

# =========================
# UI
# =========================


def _hex_to_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))

def _make_gradient_image(width, height, color_left, color_right, radius, bg_color):
    width = max(1, int(width))
    height = max(1, int(height))
    c1 = _hex_to_rgb(color_left)
    c2 = _hex_to_rgb(color_right)
    row = Image.new("RGB", (width, 1))
    for x in range(width):
        t = x / max(1, width - 1)
        row.putpixel((x, 0), (
            int(c1[0] + (c2[0] - c1[0]) * t),
            int(c1[1] + (c2[1] - c1[1]) * t),
            int(c1[2] + (c2[2] - c1[2]) * t),
        ))
    grad = row.resize((width, height))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
    out = Image.new("RGB", (width, height), _hex_to_rgb(bg_color))
    out.paste(grad, (0, 0), mask)
    return out

class GradientButton(tk.Canvas):
    """PIL でグラデーションを描いた角丸ボタン（CustomTkinter はグラデ非対応のため自作）。"""

    def __init__(self, parent, text="", command=None, width=200, height=48,
                 colors=("#3a5bf0", "#7b45f5"), hover_colors=("#4f6dff", "#9160ff"),
                 disabled_colors=("#2a2d40", "#2a2d40"), radius=16,
                 font=("Yu Gothic UI", 15, "bold"), text_color="#ffffff",
                 disabled_text="#6b7086", bg="#0b0c14"):
        super().__init__(parent, width=width, height=height, highlightthickness=0, bd=0, bg=bg)
        self._text = text
        self._command = command
        self._colors = colors
        self._hover = hover_colors
        self._disabled = disabled_colors
        self._radius = radius
        self._font = font
        self._text_color = text_color
        self._disabled_text = disabled_text
        self._state = "normal"
        self._hovering = False
        self._photo = None
        self.bind("<Configure>", lambda _e: self._render())
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _colors_now(self):
        if self._state == "disabled":
            return self._disabled
        return self._hover if self._hovering else self._colors

    def _render(self):
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1 or h <= 1:
            return
        c1, c2 = self._colors_now()
        img = _make_gradient_image(w, h, c1, c2, self._radius, self["bg"])
        self._photo = ImageTk.PhotoImage(img)
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._photo)
        fill = self._text_color if self._state == "normal" else self._disabled_text
        self.create_text(w // 2, h // 2, text=self._text, fill=fill, font=self._font)

    def _on_click(self, _e):
        if self._state == "normal" and self._command:
            self._command()

    def _on_enter(self, _e):
        if self._state == "normal":
            self._hovering = True
            super().configure(cursor="hand2")
            self._render()

    def _on_leave(self, _e):
        self._hovering = False
        self._render()

    def configure(self, **kwargs):
        rerender = False
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            rerender = True
        if "text" in kwargs:
            self._text = kwargs.pop("text")
            rerender = True
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if kwargs:
            super().configure(**kwargs)
        if rerender:
            self._render()

    config = configure
