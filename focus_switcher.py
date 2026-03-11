# -*- coding: utf-8 -*-
"""
美股日内交易焦点切换助手
自动将焦点切换到指定看盘软件，防止错过重要时刻。

依赖：pywin32, pystray, Pillow（tkinter/winsound 为内置）
"""

import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

# Windows 平台检测
if sys.platform != "win32":
    print("警告：此程序仅支持 Windows 平台。部分功能将不可用。")

try:
    import ctypes
    import win32api
    import win32con
    import win32gui
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False
    print("警告：未找到 pywin32，窗口切换功能不可用。请运行: pip install pywin32")

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False

try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False
    print("警告：未找到 pystray/Pillow，托盘功能不可用。请运行: pip install pystray Pillow")


# ─────────────────────────────────────────────────────────────────────────────
# 1. WindowSelector
# ─────────────────────────────────────────────────────────────────────────────

class WindowSelector:
    """负责枚举窗口、激活窗口、点击选取窗口。"""

    @staticmethod
    def list_windows():
        """枚举所有可见顶层窗口（有标题），返回 [(hwnd, title), ...]。"""
        if not HAS_WIN32:
            return []
        results = []

        def enum_callback(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd):
                title = win32gui.GetWindowText(hwnd)
                results.append((hwnd, title))

        win32gui.EnumWindows(enum_callback, None)
        return results

    @staticmethod
    def activate_window(hwnd):
        """
        激活指定窗口。使用 AttachThreadInput 绕过 Windows 前台切换限制。
        返回 True 表示成功，False 表示失败（句柄已失效）。
        """
        if not HAS_WIN32:
            return False
        try:
            if not win32gui.IsWindow(hwnd):
                return False

            # 如果窗口最小化，先还原
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

            # 获取当前前台窗口线程 ID 和目标窗口线程 ID
            fg_hwnd = win32gui.GetForegroundWindow()
            fg_thread_id = win32process.GetWindowThreadProcessId(fg_hwnd)[0]
            target_thread_id = win32process.GetWindowThreadProcessId(hwnd)[0]
            cur_thread_id = win32api.GetCurrentThreadId()

            # 附加线程输入以绕过前台切换限制
            attached_fg = False
            attached_target = False
            try:
                if fg_thread_id != cur_thread_id:
                    ctypes.windll.user32.AttachThreadInput(cur_thread_id, fg_thread_id, True)
                    attached_fg = True
                if target_thread_id != cur_thread_id and target_thread_id != fg_thread_id:
                    ctypes.windll.user32.AttachThreadInput(cur_thread_id, target_thread_id, True)
                    attached_target = True

                win32gui.SetForegroundWindow(hwnd)
                win32gui.BringWindowToTop(hwnd)
                ctypes.windll.user32.SetFocus(hwnd)
            finally:
                if attached_fg:
                    ctypes.windll.user32.AttachThreadInput(cur_thread_id, fg_thread_id, False)
                if attached_target:
                    ctypes.windll.user32.AttachThreadInput(cur_thread_id, target_thread_id, False)

            return True
        except Exception as e:
            print(f"激活窗口失败: {e}")
            return False

    @staticmethod
    def pick_by_click(callback):
        """
        在后台线程中等待用户点击，获取点击时光标下的窗口句柄，
        然后调用 callback(hwnd, title)。
        """
        if not HAS_WIN32:
            callback(None, "（不支持）")
            return

        def _worker():
            # 等待鼠标左键按下（VK_LBUTTON 状态变为按下）
            prev_state = win32api.GetKeyState(win32con.VK_LBUTTON)
            while True:
                time.sleep(0.05)
                cur_state = win32api.GetKeyState(win32con.VK_LBUTTON)
                # 按键从未按下 -> 按下（高位为1表示按下）
                if cur_state < 0 and prev_state >= 0:
                    # 获取光标位置下的窗口
                    point = win32api.GetCursorPos()
                    hwnd = win32gui.WindowFromPoint(point)
                    # 获取顶层窗口
                    hwnd = win32gui.GetAncestor(hwnd, win32con.GA_ROOT)
                    title = win32gui.GetWindowText(hwnd) if hwnd else ""
                    callback(hwnd, title)
                    break
                prev_state = cur_state

        t = threading.Thread(target=_worker, daemon=True)
        t.start()


# ─────────────────────────────────────────────────────────────────────────────
# 2. FocusTimer
# ─────────────────────────────────────────────────────────────────────────────

class FocusTimer:
    """
    后台计时器线程。
    每秒发送 ("TICK", remaining)，到时发送 ("SWITCH", hwnd) 并重置。
    """

    def __init__(self, event_queue: queue.Queue):
        self._queue = event_queue
        self._interval = 5 * 60   # 默认5分钟（秒）
        self._hwnd = None
        self._running = False
        self._remaining = 0
        self._lock = threading.Lock()
        self._thread = None

    def set_interval(self, minutes: int):
        with self._lock:
            self._interval = minutes * 60
            self._remaining = self._interval

    def set_hwnd(self, hwnd):
        with self._lock:
            self._hwnd = hwnd

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._remaining = self._interval
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        with self._lock:
            self._running = False

    def is_running(self):
        with self._lock:
            return self._running

    def reset(self):
        """重置倒计时（不停止）。"""
        with self._lock:
            self._remaining = self._interval

    def _run(self):
        while True:
            time.sleep(1)
            with self._lock:
                if not self._running:
                    break
                self._remaining -= 1
                remaining = self._remaining
                hwnd = self._hwnd
                interval = self._interval

            self._queue.put(("TICK", remaining))

            if remaining <= 0:
                self._queue.put(("SWITCH", hwnd))
                with self._lock:
                    if self._running:
                        self._remaining = interval


# ─────────────────────────────────────────────────────────────────────────────
# 3. TrayIcon
# ─────────────────────────────────────────────────────────────────────────────

class TrayIcon:
    """
    系统托盘图标（使用 pystray 在独立守护线程运行）。
    提供：显示主窗口、开始、停止、退出菜单。
    """

    def __init__(self, app):
        self._app = app  # MainApp 引用
        self._icon = None
        self._running_flag = False

    def _make_icon_image(self, running: bool) -> "Image.Image":
        """动态绘制时钟图标：蓝色=运行，灰色=停止。"""
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        color = (30, 120, 200) if running else (120, 120, 120)
        # 圆形背景
        draw.ellipse([2, 2, size - 2, size - 2], fill=color, outline=(255, 255, 255), width=2)
        # 时钟指针（简单示意）
        cx, cy = size // 2, size // 2
        # 分针（12点方向短线）
        draw.line([cx, cy, cx, cy - 18], fill=(255, 255, 255), width=3)
        # 时针（3点方向短线）
        draw.line([cx, cy, cx + 12, cy], fill=(255, 255, 255), width=3)
        # 圆心点
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=(255, 255, 255))
        return img

    def _on_show(self, icon, item):
        self._app.show_window()

    def _on_start(self, icon, item):
        self._app.root.after(0, self._app.start_timer)

    def _on_stop(self, icon, item):
        self._app.root.after(0, self._app.stop_timer)

    def _on_quit(self, icon, item):
        self._app.root.after(0, self._app.quit_app)

    def start(self):
        if not HAS_TRAY:
            return

        img = self._make_icon_image(False)
        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", self._on_show, default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("开始", self._on_start),
            pystray.MenuItem("停止", self._on_stop),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._on_quit),
        )
        self._icon = pystray.Icon(
            name="focus_switcher",
            icon=img,
            title="焦点切换助手",
            menu=menu,
        )
        t = threading.Thread(target=self._icon.run, daemon=True)
        t.start()

    def update(self, running: bool, tooltip: str):
        if not self._icon:
            return
        try:
            self._icon.icon = self._make_icon_image(running)
            self._icon.title = tooltip
        except Exception:
            pass

    def stop(self):
        if self._icon:
            try:
                self._icon.stop()
            except Exception:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# 4. WindowListDialog
# ─────────────────────────────────────────────────────────────────────────────

class WindowListDialog:
    """模态对话框：列出所有可见窗口，支持实时搜索，双击/确认选择。"""

    def __init__(self, parent):
        self._parent = parent
        self._result = None  # (hwnd, title) 或 None

    def show(self):
        """显示对话框，返回 (hwnd, title) 或 None。"""
        dlg = tk.Toplevel(self._parent)
        dlg.title("选择目标窗口")
        dlg.geometry("500x400")
        dlg.resizable(False, False)
        dlg.transient(self._parent)
        dlg.grab_set()

        # 搜索框
        search_frame = ttk.Frame(dlg, padding=8)
        search_frame.pack(fill=tk.X)
        ttk.Label(search_frame, text="搜索：").pack(side=tk.LEFT)
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=search_var, width=40)
        search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        search_entry.focus()

        # 窗口列表
        list_frame = ttk.Frame(dlg, padding=(8, 0, 8, 8))
        list_frame.pack(fill=tk.BOTH, expand=True)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL)
        listbox = tk.Listbox(
            list_frame,
            yscrollcommand=scrollbar.set,
            font=("Microsoft YaHei UI", 10),
            selectmode=tk.SINGLE,
            activestyle="dotbox",
        )
        scrollbar.config(command=listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # 加载窗口列表
        all_windows = WindowSelector.list_windows()
        # 排除自身（通过标题）
        all_windows = [(h, t) for h, t in all_windows if t != "焦点切换助手"]
        filtered = list(all_windows)

        def refresh_list(windows):
            listbox.delete(0, tk.END)
            for _, title in windows:
                listbox.insert(tk.END, title)

        def on_search(*_):
            keyword = search_var.get().lower()
            nonlocal filtered
            filtered = [(h, t) for h, t in all_windows if keyword in t.lower()]
            refresh_list(filtered)

        search_var.trace_add("write", on_search)
        refresh_list(all_windows)

        # 按钮区
        btn_frame = ttk.Frame(dlg, padding=8)
        btn_frame.pack(fill=tk.X)

        def confirm():
            sel = listbox.curselection()
            if not sel:
                messagebox.showwarning("提示", "请先选择一个窗口", parent=dlg)
                return
            idx = sel[0]
            if idx < len(filtered):
                self._result = filtered[idx]
            dlg.destroy()

        def cancel():
            dlg.destroy()

        ttk.Button(btn_frame, text="确认选择", command=confirm, width=12).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="取消", command=cancel, width=8).pack(side=tk.LEFT, padx=4)

        # 双击确认
        listbox.bind("<Double-Button-1>", lambda _: confirm())

        dlg.wait_window()
        return self._result


# ─────────────────────────────────────────────────────────────────────────────
# 5. MainApp
# ─────────────────────────────────────────────────────────────────────────────

class MainApp:
    """主 GUI 应用。"""

    def __init__(self):
        # 设置高 DPI 感知
        if HAS_WIN32:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass

        self.root = tk.Tk()
        self.root.title("焦点切换助手")
        self.root.geometry("480x320")
        self.root.resizable(False, False)

        # 状态
        self._hwnd = None
        self._hwnd_title = ""
        self._picking = False

        # 事件队列（FocusTimer → 主线程）
        self._queue = queue.Queue()

        # 子模块
        self._timer = FocusTimer(self._queue)
        self._tray = TrayIcon(self)
        self._selector = WindowSelector()

        self._build_ui()

        # 拦截关闭按钮
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # 启动托盘
        self._tray.start()

        # 定时消费事件队列
        self.root.after(100, self._process_queue)

    # ── UI 构建 ────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = self.root
        pad = {"padx": 12, "pady": 6}

        # ── 目标窗口行 ──
        frame_target = ttk.LabelFrame(root, text="目标窗口", padding=8)
        frame_target.pack(fill=tk.X, padx=12, pady=(12, 4))

        self._lbl_target = ttk.Label(
            frame_target, text="未选择", width=36,
            relief="sunken", anchor="w", padding=(4, 2)
        )
        self._lbl_target.pack(side=tk.LEFT, fill=tk.X, expand=True)

        ttk.Button(frame_target, text="列表选择", command=self._list_select, width=10).pack(
            side=tk.LEFT, padx=(8, 4)
        )
        ttk.Button(frame_target, text="点击选取", command=self._click_pick, width=10).pack(
            side=tk.LEFT, padx=(0, 0)
        )

        # ── 切换间隔行 ──
        frame_interval = ttk.LabelFrame(root, text="切换间隔", padding=8)
        frame_interval.pack(fill=tk.X, padx=12, pady=4)

        self._interval_var = tk.IntVar(value=5)
        spin = ttk.Spinbox(
            frame_interval, from_=1, to=60,
            textvariable=self._interval_var,
            width=6, font=("Microsoft YaHei UI", 11)
        )
        spin.pack(side=tk.LEFT)
        ttk.Label(frame_interval, text=" 分钟").pack(side=tk.LEFT)

        # ── 状态行 ──
        frame_status = ttk.LabelFrame(root, text="状态", padding=8)
        frame_status.pack(fill=tk.X, padx=12, pady=4)

        ttk.Label(frame_status, text="下次切换：").pack(side=tk.LEFT)
        self._lbl_countdown = ttk.Label(
            frame_status, text="--:--",
            font=("Consolas", 14, "bold"), foreground="#1e78c8", width=7
        )
        self._lbl_countdown.pack(side=tk.LEFT, padx=(0, 20))

        ttk.Label(frame_status, text="状态：").pack(side=tk.LEFT)
        self._lbl_status = ttk.Label(
            frame_status, text="已停止",
            font=("Microsoft YaHei UI", 10), foreground="#888"
        )
        self._lbl_status.pack(side=tk.LEFT)

        # ── 按钮行 ──
        frame_btns = ttk.Frame(root, padding=(12, 8))
        frame_btns.pack(fill=tk.X)

        self._btn_start = ttk.Button(
            frame_btns, text="开始", command=self.start_timer, width=10
        )
        self._btn_start.pack(side=tk.LEFT, padx=4)

        self._btn_stop = ttk.Button(
            frame_btns, text="停止", command=self.stop_timer, width=10, state=tk.DISABLED
        )
        self._btn_stop.pack(side=tk.LEFT, padx=4)

        ttk.Button(
            frame_btns, text="最小化到托盘", command=self._minimize_to_tray, width=14
        ).pack(side=tk.LEFT, padx=4)

        # ── 提示标签 ──
        self._lbl_hint = ttk.Label(
            root, text="", foreground="#c00",
            font=("Microsoft YaHei UI", 9)
        )
        self._lbl_hint.pack(pady=(0, 4))

    # ── 事件处理 ────────────────────────────────────────────────────────────

    def _process_queue(self):
        """每 100ms 消费一次事件队列。"""
        try:
            while True:
                event = self._queue.get_nowait()
                etype = event[0]
                if etype == "TICK":
                    remaining = event[1]
                    self._update_countdown(remaining)
                elif etype == "SWITCH":
                    hwnd = event[1]
                    self._do_switch(hwnd)
        except queue.Empty:
            pass
        self.root.after(100, self._process_queue)

    def _update_countdown(self, remaining: int):
        mins, secs = divmod(max(0, remaining), 60)
        text = f"{mins:02d}:{secs:02d}"
        self._lbl_countdown.config(text=text)
        tooltip = f"焦点切换助手 - 下次切换：{text}"
        self._tray.update(running=True, tooltip=tooltip)

    def _do_switch(self, hwnd):
        """执行焦点切换：播放声音 + 激活窗口。"""
        if hwnd is None:
            self._set_hint("未设置目标窗口，已停止")
            self.stop_timer()
            return

        # 验证句柄是否有效
        if HAS_WIN32 and not win32gui.IsWindow(hwnd):
            self._set_hint("目标窗口已关闭，已停止")
            self.stop_timer()
            return

        # 播放声音提醒
        if HAS_WINSOUND:
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

        # 激活窗口
        ok = WindowSelector.activate_window(hwnd)
        if not ok:
            self._set_hint("激活窗口失败")

    # ── 窗口选择 ────────────────────────────────────────────────────────────

    def _list_select(self):
        dlg = WindowListDialog(self.root)
        result = dlg.show()
        if result:
            hwnd, title = result
            self._set_target(hwnd, title)

    def _click_pick(self):
        if self._picking:
            return
        self._picking = True
        self._set_hint("请在3秒内点击目标窗口…")
        self._btn_start.config(state=tk.DISABLED)

        def on_picked(hwnd, title):
            # 回调在子线程，需回到主线程
            self.root.after(0, lambda: self._on_click_picked(hwnd, title))

        WindowSelector.pick_by_click(on_picked)

        # 超时保护：5 秒后自动恢复
        def timeout():
            if self._picking:
                self._picking = False
                self.root.after(0, lambda: (
                    self._set_hint("点击选取超时，请重试"),
                    self._btn_start.config(state=tk.NORMAL),
                ))

        threading.Timer(5.0, timeout).start()

    def _on_click_picked(self, hwnd, title):
        self._picking = False
        self._btn_start.config(state=tk.NORMAL)
        if hwnd and title:
            self._set_target(hwnd, title)
            self._set_hint("")
        else:
            self._set_hint("未能识别窗口，请重试")

    def _set_target(self, hwnd, title):
        self._hwnd = hwnd
        self._hwnd_title = title
        # 截断过长标题
        display = title if len(title) <= 38 else title[:35] + "..."
        self._lbl_target.config(text=display)
        self._timer.set_hwnd(hwnd)
        self._set_hint("")

    # ── 计时器控制 ──────────────────────────────────────────────────────────

    def start_timer(self):
        if self._hwnd is None:
            self._set_hint("请先选择目标窗口")
            return

        try:
            minutes = int(self._interval_var.get())
            if not (1 <= minutes <= 60):
                raise ValueError
        except (ValueError, tk.TclError):
            self._set_hint("请输入 1~60 之间的整数")
            return

        self._timer.set_interval(minutes)
        self._timer.set_hwnd(self._hwnd)

        if not self._timer.is_running():
            self._timer.start()

        self._lbl_status.config(text="运行中", foreground="#007700")
        self._btn_start.config(state=tk.DISABLED)
        self._btn_stop.config(state=tk.NORMAL)
        self._set_hint("")

    def stop_timer(self):
        self._timer.stop()
        self._lbl_status.config(text="已停止", foreground="#888")
        self._lbl_countdown.config(text="--:--")
        self._btn_start.config(state=tk.NORMAL)
        self._btn_stop.config(state=tk.DISABLED)
        self._tray.update(running=False, tooltip="焦点切换助手 - 已停止")

    # ── 窗口管理 ────────────────────────────────────────────────────────────

    def _minimize_to_tray(self):
        self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_close(self):
        """关闭按钮 → 最小化到托盘而非退出。"""
        self._minimize_to_tray()

    def quit_app(self):
        """真正退出程序。"""
        self._timer.stop()
        self._tray.stop()
        self.root.quit()
        self.root.destroy()

    # ── 辅助 ────────────────────────────────────────────────────────────────

    def _set_hint(self, text: str):
        self._lbl_hint.config(text=text)

    def run(self):
        self.root.mainloop()


# ─────────────────────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = MainApp()
    app.run()
