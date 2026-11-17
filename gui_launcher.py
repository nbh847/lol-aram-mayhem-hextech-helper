"""
ARAM 海克斯助手 - GUI 启动器
独立 EXE 入口点，提供图形化界面与系统托盘支持
"""
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import threading
import queue
import os
import sys
import io
import time
import datetime
import math
import traceback
import ctypes

# ============ 路径初始化 (兼容 PyInstaller 打包) ============

from scripts.config import get_base_dir, BASE_DIR, get_full_update_status
os.chdir(BASE_DIR)
sys.path.insert(0, BASE_DIR)

from scripts import license_core  # 授权门禁 (离线激活, docs/license-design.md)

# ============ 延迟导入 (需要 path 已设置) ============

import keyboard
import psutil
from PIL import Image, ImageDraw
import pystray


_INSTANCE_MUTEX = None


def _acquire_single_instance():
    """同一 Windows 会话只允许运行一个助手进程。"""
    global _INSTANCE_MUTEX
    if _INSTANCE_MUTEX is not None:
        return False

    create_mutex = ctypes.windll.kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    create_mutex.restype = ctypes.c_void_p
    handle = create_mutex(None, False, "Local\\ARAMHextechHelperSingleInstance")
    if not handle:
        raise ctypes.WinError()
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        close_handle = ctypes.windll.kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_bool
        close_handle(handle)
        return False
    _INSTANCE_MUTEX = handle
    return True


# ============ 统一配色方案 ============

class Theme:
    """GitHub Dark Theme 配色常量 (单一来源)"""
    BG          = "#0d1117"
    BG_CARD     = "#161b22"
    BG_INPUT    = "#0d1117"
    ACCENT      = "#58a6ff"
    ACCENT_HVR  = "#79c0ff"
    SUCCESS     = "#3fb950"
    WARNING     = "#d29922"
    ERROR       = "#f85149"
    TEXT        = "#e6edf3"
    TEXT_DIM    = "#8b949e"
    BORDER      = "#30363d"


# ================= 日志重定向 =================

class LogRedirector(io.TextIOBase):
    """将 stdout/stderr 重定向到 Queue, 供 GUI 日志面板使用"""

    def __init__(self, log_queue, original_stream=None):
        super().__init__()
        self.log_queue = log_queue
        self.original = original_stream

    def write(self, text):
        if text and text.strip():
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            self.log_queue.put(f"[{ts}] {text.rstrip()}")
        if self.original:
            try:
                self.original.write(text)
                self.original.flush()
            except Exception:
                pass
        return len(text) if text else 0

    def flush(self):
        if self.original:
            try:
                self.original.flush()
            except Exception:
                pass


# ================= 后台控制器 (替代 InputController) =================

class GUIController(threading.Thread):
    """后台引擎: LCU 自动检测 + F6/F7 热键监听"""

    def __init__(self, overlay_queue, gui_queue, data_manager, analyzer, lcu_connector):
        super().__init__(daemon=True)
        self.overlay_queue = overlay_queue
        self.gui_queue = gui_queue
        self.dm = data_manager
        self.analyzer = analyzer
        self.lcu = lcu_connector
        self.current_hero = None
        self.running = True
        self._last_f6 = 0
        self._last_f7 = 0
        self._last_f8 = 0
        self._overlay_active = False
        self._last_overlay_check = 0.0
        self._overlay_check_interval = 0.3
        self._selection_baseline_ready = False
        self._left_mouse_down = False
        self._pressed_card = None
        self._last_click_poll = None
        self._last_hero_poll = 0.0
        self._hero_poll_interval_default = 2.0   # 选人/大厅/未知阶段
        self._hero_poll_interval_ingame = 15.0   # 对局阶段: 英雄不会变化, 退避减少 LCU 请求窗口
        self._hero_poll_interval = self._hero_poll_interval_default
        self._last_frame_retry = 0.0
        self._frame_retry_interval = 2.0
        self._last_lcu_reconnect = 0.0
        self._lcu_reconnect_interval = 30.0

    def run(self):
        """主循环: 自动检测 → 监听"""
        while self.running:
            self._auto_detect_phase()
            self._listening_phase()

    def stop(self):
        self.running = False

    def _gui(self, **kwargs):
        """发送消息到 GUI"""
        self.gui_queue.put(kwargs)

    def _clear_overlay_and_cache(self, reason=None):
        """清除覆盖层和当前轮次识别缓存。"""
        from main import log_engine_event

        queued_at = time.monotonic()
        log_engine_event(f"请求清除覆盖层: 原因={reason or '手动或状态切换'}")
        self.analyzer.clear_analysis_cache()
        self.overlay_queue.put({"cmd": "CLEAR", "reason": reason, "requested_at": queued_at})
        self._overlay_active = False
        self._selection_baseline_ready = False
        self._last_overlay_check = 0.0
        self._pressed_card = None
        if reason:
            print(reason)

    @staticmethod
    def _get_foreground_process_name():
        """返回当前前台窗口所属进程名；获取失败时返回空字符串。"""
        try:
            user32 = ctypes.windll.user32
            get_foreground_window = user32.GetForegroundWindow
            get_foreground_window.argtypes = []
            get_foreground_window.restype = ctypes.c_void_p
            hwnd = get_foreground_window()
            if not hwnd:
                return ""
            pid = ctypes.c_ulong()
            get_window_thread_process_id = user32.GetWindowThreadProcessId
            get_window_thread_process_id.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)
            ]
            get_window_thread_process_id.restype = ctypes.c_ulong
            get_window_thread_process_id(hwnd, ctypes.byref(pid))
            return psutil.Process(pid.value).name().lower()
        except (OSError, psutil.Error):
            return ""

    @staticmethod
    def _get_cursor_position():
        """返回鼠标的屏幕坐标；获取失败时返回 None。"""
        class Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        point = Point()
        try:
            get_cursor_pos = ctypes.windll.user32.GetCursorPos
            get_cursor_pos.argtypes = [ctypes.POINTER(Point)]
            get_cursor_pos.restype = ctypes.c_bool
            if not get_cursor_pos(ctypes.byref(point)):
                return None
        except OSError:
            return None
        return point.x, point.y

    @staticmethod
    def _card_at_point(x, y):
        """返回屏幕坐标所在的海克斯卡片 key。"""
        from main import FRAME_REGIONS

        for key, frame in FRAME_REGIONS.items():
            region = frame["capture"]
            if (region["left"] <= x < region["left"] + region["width"] and
                    region["top"] <= y < region["top"] + region["height"]):
                return key
        return None

    @staticmethod
    def _is_left_mouse_down():
        get_async_key_state = ctypes.windll.user32.GetAsyncKeyState
        get_async_key_state.argtypes = [ctypes.c_int]
        get_async_key_state.restype = ctypes.c_short
        return bool(get_async_key_state(0x01) & 0x8000)

    def _check_card_click(self):
        """完整点击游戏中的海克斯卡片后立即清除推荐覆盖层。

        同一卡片内按下并松开才算点击：按住在卡区外、或按住后拖出卡区
        松开都不清除，避免误触。点击被采样间隙完整漏掉的场景由亮度
        通道兜底（界面关闭后约 0.6 秒清除）。"""
        from main import log_engine_event

        now = time.monotonic()
        if self._overlay_active and self._last_click_poll is not None:
            gap = now - self._last_click_poll
            if gap >= 0.15:
                log_engine_event(f"点击检测采样间隔过长: {gap * 1000:.0f}ms")
        self._last_click_poll = now
        try:
            left_mouse_down = self._is_left_mouse_down()
        except OSError:
            return

        if not self._overlay_active:
            self._left_mouse_down = left_mouse_down
            self._pressed_card = None
            return

        if left_mouse_down and not self._left_mouse_down:
            position = self._get_cursor_position()
            foreground = self._get_foreground_process_name()
            if position and foreground == "league of legends.exe":
                self._pressed_card = self._card_at_point(*position)
                log_engine_event(f"游戏点击按下: 坐标={position}, 卡片={self._pressed_card}")
            else:
                self._pressed_card = None
        elif not left_mouse_down and self._left_mouse_down:
            pressed_card = self._pressed_card
            self._pressed_card = None
            position = self._get_cursor_position()
            foreground = self._get_foreground_process_name()
            released_card = self._card_at_point(*position) if position else None
            if pressed_card or foreground == "league of legends.exe":
                log_engine_event(
                    f"游戏点击松开: 坐标={position}, 按下卡片={pressed_card}, "
                    f"松开卡片={released_card}, 游戏前台={foreground == 'league of legends.exe'}"
                )
            if (pressed_card and position and
                    foreground == "league of legends.exe" and released_card == pressed_card):
                self._clear_overlay_and_cache(
                    f"检测到点击海克斯卡片 {pressed_card}，已立即清除推荐覆盖层"
                )

        self._left_mouse_down = left_mouse_down

    def _check_overlay_closed(self, now):
        """低频检查海克斯界面是否已因用户选择而消失。"""
        if not self._overlay_active:
            return
        if now - self._last_overlay_check < self._overlay_check_interval:
            return
        self._last_overlay_check = now
        try:
            if not self._selection_baseline_ready:
                # 外框基准未建立时低频补采：0.3 秒重试每次截图上百毫秒，
                # 会挤占点击采样；亮度通道不依赖外框基准，检测照常进行
                if now - self._last_frame_retry >= self._frame_retry_interval:
                    self._last_frame_retry = now
                    self._selection_baseline_ready = self.analyzer.prime_selection_baseline()
            if self.analyzer.check_selection_completed():
                self._clear_overlay_and_cache(
                    "检测到海克斯选择界面已关闭，已清除推荐覆盖层"
                )
        except Exception as exc:
            print(f"覆盖层关闭检测失败: {exc}")

    def _validate_hero(self, name):
        """验证英雄名是否在数据库中，尝试模糊映射"""
        return self.dm.validate_hero(name)

    def _try_auto_detect(self, verbose=False):
        if not self.lcu:
            if verbose:
                print("⚠ LCU 连接器未初始化")
            return None, ""
        
        # 先尝试连接
        if not self.lcu.is_connected():
            if verbose:
                print("尝试连接 LCU...")
            connected = self.lcu.connect()
            if verbose:
                if connected:
                    print(f"✅ LCU 已连接 (端口: {self.lcu.port})")
                else:
                    print("⚠ LCU 未连接 (客户端可能未启动或需要管理员权限)")
        
        hero, source = self.lcu.get_champion_auto()
        if verbose and not hero:
            phase = self.lcu.get_gameflow_phase() if self.lcu.is_connected() else None
            if phase:
                print(f"   当前阶段: {phase} (未检测到英雄)")
            else:
                print("   未获取到游戏阶段信息")
        
        if hero:
            validated = self._validate_hero(hero)
            if validated:
                return validated, source
            elif verbose:
                print(f"⚠ 英雄 [{hero}] 不在数据库中")
        return None, source

    def set_hero(self, hero_name):
        """手动设置英雄 (供 GUI 调用)"""
        validated = self._validate_hero(hero_name)
        if validated:
            self._clear_overlay_and_cache()
            self.current_hero = validated
            print(f"✅ 已手动锁定英雄: {validated}")
            self._gui(event="hero_found", hero=validated, source="手动输入")
            self.overlay_queue.put({"cmd": "STATUS", "data": f"当前: {validated}\n按 F6 分析"})
            return validated
        return None

    def _refresh_hero_from_lcu(self, now):
        """立即尝试跟随 LCU 当前英雄，选人阶段重随/交换/替补席换英雄后自动切换。"""
        if not self.lcu:
            return
        if not self.lcu.is_connected():
            # 客户端可能稍后才启动，低频重试连接，避免频繁扫描进程
            if now - self._last_lcu_reconnect < self._lcu_reconnect_interval:
                return
            self._last_lcu_reconnect = now
            if not self.lcu.connect():
                return
        hero, source = self._try_auto_detect()
        # 对局相关阶段英雄不会变化: 退避轮询, 降低 F6/点击采样撞进 LCU
        # 请求窗口的概率; 回到选人/大厅后 source 变化, 自动恢复默认间隔。
        if source in ("GameFlow", "Live API", "InProgress", "GameStart",
                      "WaitingForStats", "EndOfGame"):
            self._hero_poll_interval = self._hero_poll_interval_ingame
        else:
            self._hero_poll_interval = self._hero_poll_interval_default
        if not hero or hero == self.current_hero:
            return
        old = self.current_hero
        if old is not None:
            self._clear_overlay_and_cache(
                f"检测到英雄切换 ({source}): {old} → {hero}，已清除推荐覆盖层"
            )
        self.current_hero = hero
        print(f"英雄已自动切换 ({source}): {old or '未指定'} → {hero}")
        self._gui(event="hero_found", hero=hero, source=source)
        self.overlay_queue.put({"cmd": "STATUS", "data": f"已切换: {hero}\n按 F6 分析"})

    def _check_hero_refresh(self, now):
        """监听循环内低频轮询，让英雄状态跟随客户端。"""
        if self._overlay_active:
            # 覆盖层显示期间不做 LCU 请求：请求超时可阻塞循环数秒，
            # 会漏采选卡点击；持续顺延轮询时点，清除后也不会立即请求
            self._last_hero_poll = now
            return
        if now - self._last_hero_poll < self._hero_poll_interval:
            return
        self._last_hero_poll = now
        self._refresh_hero_from_lcu(now)

    # ---------- 阶段1: 自动检测英雄 ----------

    def _auto_detect_phase(self):
        if not self.running:
            return
        self._gui(event="status", status="connecting")
        print("正在连接英雄联盟客户端...")

        for attempt in range(15):  # 30秒轮询
            if not self.running:
                return

            # 第一次和每5次详细输出
            verbose = (attempt == 0 or attempt % 5 == 0)
            hero, source = self._try_auto_detect(verbose=verbose)
            if hero:
                if hero != self.current_hero:
                    self._clear_overlay_and_cache()
                self.current_hero = hero
                print(f"✅ 自动识别到英雄: [{hero}] (来源: {source})")
                self._gui(event="hero_found", hero=hero, source=source)
                self.overlay_queue.put({"cmd": "STATUS", "data": f"当前: {hero}\n按 F6 分析"})
                return

            # F8 中断自动检测
            if keyboard.is_pressed('f8'):
                break

            self._gui(event="status", status="waiting", attempt=attempt)
            time.sleep(2)

        # 超时未检测到
        print("暂未检测到英雄，可在上方手动输入英雄名")
        print("提示: 如果客户端已打开，请尝试以管理员身份运行本程序")
        self._gui(event="status", status="idle")
        self.overlay_queue.put({"cmd": "STATUS", "data": "暂无英雄\n按 F7 或手动输入"})

    # ---------- 阶段2: 热键监听 ----------

    def _listening_phase(self):
        if not self.running:
            return
        self._gui(event="status", status="listening", hero=self.current_hero)
        print(f"热键监听中... 当前英雄: {self.current_hero or '未指定'}")

        while self.running:
            now = time.time()
            self._check_card_click()
            self._check_overlay_closed(now)
            self._check_hero_refresh(now)

            # F6 - 分析海克斯
            if keyboard.is_pressed('f6') and now - self._last_f6 > 1.0:
                self._last_f6 = now
                # 分析前刷新英雄，避免换英雄后仍按旧英雄推荐
                self._refresh_hero_from_lcu(now)
                if not self.current_hero:
                    self.overlay_queue.put({"cmd": "STATUS", "data": "⚠ 尚未锁定英雄\n请按 F7 获取"})
                    self._gui(event="status", status="no_hero_warning")
                else:
                    self._gui(event="status", status="analyzing", hero=self.current_hero)
                    self.overlay_queue.put({"cmd": "ANALYZING", "data": "匹配海克斯中..."})
                    analysis_baseline_ready = self.analyzer.prime_selection_baseline()
                    print(f"正在分析: {self.current_hero}...")
                    try:
                        results = self.analyzer.analyze(self.current_hero)
                    except Exception as exc:
                        self._clear_overlay_and_cache()
                        self._gui(
                            event="status",
                            status="analysis_error",
                            hero=self.current_hero,
                        )
                        print(f"海克斯分析失败: {exc}")
                        continue
                    if not any(item.get("valid") for item in results.values()):
                        self._clear_overlay_and_cache()
                        self.overlay_queue.put({
                            "cmd": "STATUS",
                            "data": "❌ 未检测到海克斯选项\n请对准选择界面后重按 F6",
                        })
                        self._gui(
                            event="status",
                            status="no_augment_found",
                            hero=self.current_hero,
                        )
                        print("分析未检测到有效海克斯选项")
                        continue
                    if (analysis_baseline_ready and
                            self.analyzer.selection_closed_since_baseline()):
                        self._clear_overlay_and_cache()
                        self._gui(
                            event="status",
                            status="selection_completed",
                            hero=self.current_hero,
                        )
                        print("分析期间已完成海克斯选择，丢弃迟到的推荐结果")
                        continue
                    self.overlay_queue.put({"cmd": "UPDATE", "data": results})
                    self._overlay_active = bool(results)
                    # 无条件重采基准：分析过程可能使 F6 开始时采集的基准失效，
                    # 旧标志短路会跳过重采导致界面消失兜底整轮失效
                    self._selection_baseline_ready = (
                        self.analyzer.prime_selection_baseline()
                    )
                    self._last_overlay_check = time.time()
                    self._gui(event="status", status="analyzed", hero=self.current_hero)
                    print(f"分析完成: {self.current_hero}")

            # F7 - 刷新英雄
            if keyboard.is_pressed('f7') and now - self._last_f7 > 1.0:
                self._last_f7 = now
                self._clear_overlay_and_cache()
                self._gui(event="status", status="refreshing")
                self.overlay_queue.put({"cmd": "STATUS", "data": "刷新英雄..."})
                hero, source = self._try_auto_detect()
                if hero and hero != self.current_hero:
                    old = self.current_hero
                    self.current_hero = hero
                    print(f"英雄已切换 ({source}): {old} → {hero}")
                    self._gui(event="hero_found", hero=hero, source=source)
                    self.overlay_queue.put({"cmd": "STATUS", "data": f"已切换: {hero}\n按 F6 分析"})
                elif hero:
                    self._gui(event="hero_confirmed", hero=hero)
                    self.overlay_queue.put({"cmd": "STATUS", "data": f"当前: {hero}\n按 F6 分析"})
                else:
                    self.overlay_queue.put({"cmd": "STATUS", "data": f"当前: {self.current_hero or '未知'}\n按 F6 分析"})

            # F8 - 重新进入自动检测
            if keyboard.is_pressed('f8') and now - self._last_f8 > 1.0:
                self._last_f8 = now
                print("F8: 重新进入自动检测阶段")
                self._gui(event="status", status="resetting")
                self._clear_overlay_and_cache()
                self.current_hero = None
                time.sleep(0.5)
                return  # 退出 listening_phase, 回到 auto_detect

            time.sleep(0.05)


# ================= 系统托盘管理 =================

class TrayManager:
    """系统托盘图标管理"""

    def __init__(self, app):
        self.app = app
        self.icon = None
        self._thread = None

    def _create_tray_image(self):
        """程序化创建托盘图标 (蓝色六边形)"""
        size = 64
        img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        cx, cy = size // 2, size // 2
        r = size // 2 - 4
        points = []
        for i in range(6):
            angle = math.radians(60 * i - 30)
            points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
        draw.polygon(points, fill=(13, 17, 23, 255), outline=(88, 166, 255, 255))
        # 内部小六边形
        r2 = r * 0.55
        inner = []
        for i in range(6):
            angle = math.radians(60 * i - 30)
            inner.append((cx + r2 * math.cos(angle), cy + r2 * math.sin(angle)))
        draw.polygon(inner, fill=(88, 166, 255, 200))
        return img

    def start(self):
        """启动托盘图标 (后台线程)"""
        image = self._create_tray_image()
        menu = pystray.Menu(
            pystray.MenuItem("显示窗口", self._on_show),
            pystray.MenuItem("退出程序", self._on_quit),
        )
        self.icon = pystray.Icon("ARAM助手", image, "ARAM 海克斯助手", menu)
        self._thread = threading.Thread(target=self.icon.run, daemon=True)
        self._thread.start()

    def stop(self):
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass

    def notify(self, title, message):
        """托盘气泡通知"""
        if self.icon:
            try:
                self.icon.notify(message, title)
            except Exception:
                pass

    def _on_show(self, icon=None, item=None):
        self.app.gui_queue.put({"event": "tray_show"})

    def _on_quit(self, icon=None, item=None):
        self.app.gui_queue.put({"event": "tray_quit"})


# ================= 更新选项对话框 =================

class UpdateDialog:
    """数据更新选项对话框"""

    BG       = Theme.BG
    BG_CARD  = Theme.BG_CARD
    ACCENT   = Theme.ACCENT
    SUCCESS  = Theme.SUCCESS
    TEXT     = Theme.TEXT
    TEXT_DIM = Theme.TEXT_DIM
    BORDER   = Theme.BORDER
    WARNING  = Theme.WARNING

    def __init__(self, app):
        self.app = app
        self.dlg = tk.Toplevel(app.root)
        self.dlg.title("数据更新")
        self.dlg.configure(bg=self.BG)
        self.dlg.transient(app.root)
        self.dlg.grab_set()

        # 设置图标
        icon_path = os.path.join(BASE_DIR, 'assets', 'icon.ico')
        if os.path.exists(icon_path):
            self.dlg.iconbitmap(icon_path)

        self._build_ui()

        # 强制完成所有子组件渲染，精确获取自身需要的高度
        self.dlg.update()
        w = max(440, self.dlg.winfo_reqwidth())
        min_h = self.dlg.winfo_reqheight()
        
        x = app.root.winfo_x() + (app.root.winfo_width() - w) // 2
        y = app.root.winfo_y() + (app.root.winfo_height() - min_h) // 2
        
        self.dlg.geometry(f"{w}x{min_h}+{x}+{y}")
        # 允许垂直缩放，便于展开高级选项
        self.dlg.resizable(False, True)

    def _build_ui(self):
        main = tk.Frame(self.dlg, bg=self.BG, padx=24, pady=20)
        main.pack(fill=tk.BOTH, expand=True)

        # 标题
        tk.Label(main, text="选择更新方式", font=("Microsoft YaHei", 16, "bold"),
                 fg=self.TEXT, bg=self.BG).pack(anchor="w", pady=(0, 4))

        # ---- 一键更新 (普通用户) ----
        self._option_row(main,
            icon="🚀", title="一键更新", tag="推荐",
            desc="从在线获取最新数据，优先下载，失败自动爬虫",
            command=lambda: self._select('one_click'))

        # ---- 高级选项 (数据维护者) ----
        advanced_frame = tk.Frame(main, bg=self.BG)
        advanced_frame.pack(fill=tk.X, pady=(6, 0))

        self.advanced_visible = False
        self.advanced_content = tk.Frame(advanced_frame, bg=self.BG)

        # 展开按钮
        expand_btn = tk.Label(advanced_frame, text="▶ 高级选项", font=("Microsoft YaHei", 9),
                              fg=self.TEXT_DIM, bg=self.BG, cursor="hand2")
        expand_btn.pack(anchor="w")
        expand_btn.bind("<Button-1>", self._toggle_advanced)

        # 高级选项内容（初始隐藏）
        tk.Label(self.advanced_content, text="🛠 数据维护者选项 (需要 Chrome 浏览器)",
                 font=("Microsoft YaHei", 9), fg=self.WARNING,
                 bg=self.BG).pack(anchor="w", pady=(8, 6))

        self._option_row(self.advanced_content,
            icon="🧠", title="智能增量更新", tag="维护用",
            desc="只爬取新英雄、改名英雄和缺失数据，避免重复爬取",
            command=lambda: self._select('smart'))

        # 全量更新：带倒计时提醒
        full_update_status = get_full_update_status()
        full_update_desc = "重新爬取所有英雄数据，耗时较长但数据最新"
        if full_update_status['overdue']:
            full_update_desc += f"\n⚠️ {full_update_status['message']}"
        else:
            full_update_desc += f"\n📅 {full_update_status['message']}，{full_update_status['days_remaining']}天后需更新"
        
        self._option_row(self.advanced_content,
            icon="🔄", title="全量更新", tag="定期维护",
            desc=full_update_desc,
            command=lambda: self._select('full'))

        # ---- 底部: 帮助按钮 ----
        bottom = tk.Frame(main, bg=self.BG)
        bottom.pack(fill=tk.X, pady=(8, 0))

        help_btn = tk.Label(bottom, text=" ?", font=("Microsoft YaHei", 12, "bold"),
                            fg=self.TEXT_DIM, bg=self.BG, cursor="hand2",
                            width=3, relief=tk.FLAT,
                            highlightbackground=self.BORDER, highlightthickness=1)
        help_btn.pack(side=tk.RIGHT)
        help_btn.bind("<Enter>", lambda e: help_btn.config(fg=self.ACCENT))
        help_btn.bind("<Leave>", lambda e: help_btn.config(fg=self.TEXT_DIM))
        help_btn.bind("<Button-1>", lambda e: self._show_help())
    
    def _toggle_advanced(self, event=None):
        """切换高级选项的显示/隐藏"""
        if self.advanced_visible:
            # 收起
            self.advanced_content.pack_forget()
            event.widget.config(text="▶ 高级选项")
            self.advanced_visible = False
        else:
            # 展开
            self.advanced_content.pack(fill=tk.X, pady=(0, 0))
            event.widget.config(text="▼ 收起选项")
            self.advanced_visible = True

        # 重新调整窗口大小以适应内容
        self.dlg.update_idletasks()
        current_w = self.dlg.winfo_width()
        new_h = self.dlg.winfo_reqheight()
        self.dlg.geometry(f"{current_w}x{new_h}")

    def _option_row(self, parent, icon, title, tag, desc, command):
        """创建一个可点击的选项行"""
        row = tk.Frame(parent, bg=self.BG_CARD, cursor="hand2",
                       highlightbackground=self.BORDER, highlightthickness=1)
        row.pack(fill=tk.X, pady=(0, 6))

        inner = tk.Frame(row, bg=self.BG_CARD, padx=14, pady=10)
        inner.pack(fill=tk.X)

        # 标题行
        title_row = tk.Frame(inner, bg=self.BG_CARD)
        title_row.pack(fill=tk.X)

        tk.Label(title_row, text=f"{icon}  {title}",
                 font=("Microsoft YaHei", 11, "bold"),
                 fg=self.TEXT, bg=self.BG_CARD).pack(side=tk.LEFT)

        if tag:
            tag_frame = tk.Frame(title_row, bg=self.ACCENT, padx=6, pady=1)
            tag_frame.pack(side=tk.RIGHT)
            tk.Label(tag_frame, text=tag, font=("Microsoft YaHei", 8),
                     fg="white", bg=self.ACCENT).pack()

        # 描述（支持多行显示）
        tk.Label(inner, text=desc, font=("Microsoft YaHei", 9),
                 fg=self.TEXT_DIM, bg=self.BG_CARD, anchor="w", justify=tk.LEFT).pack(fill=tk.X, pady=(2, 0))

        # 绑定点击事件到所有子组件
        def _on_enter(e):
            row.config(highlightbackground=self.ACCENT)
        def _on_leave(e):
            row.config(highlightbackground=self.BORDER)
        def _on_click(e):
            command()

        for widget in [row, inner, title_row] + list(inner.winfo_children()) + list(title_row.winfo_children()):
            widget.bind("<Enter>", _on_enter)
            widget.bind("<Leave>", _on_leave)
            widget.bind("<Button-1>", _on_click)

    def _select(self, mode):
        """选择更新模式并关闭对话框"""
        # 爬虫类模式前置检测: 必须 Chrome 浏览器
        # one_click 优先 GitHub 在线下载, 不强制检测; 其余爬虫模式必须先检测
        crawler_modes = {'full', 'smart', 'spot_check', 'patch', 'precise'}
        if mode in crawler_modes:
            from scripts.hero_scraper import is_chrome_installed
            if not is_chrome_installed():
                messagebox.showerror(
                    "未检测到 Chrome 浏览器",
                    "本地爬取需要 Google Chrome 浏览器, 但未在系统中检测到。\n\n"
                    "请先安装 Chrome: https://www.google.com/chrome/\n\n"
                    "或改用「🚀 一键更新」(优先在线下载, 无需 Chrome)。",
                    parent=self.dlg,
                )
                return  # 不关闭对话框, 不触发更新
        # 全量更新确认: 全量爬取耗时 10-20 分钟, 任何情况下都先让用户确认
        if mode == 'full':
            from datetime import datetime
            full_status = get_full_update_status()
            last_full = full_status.get('last_update')
            if last_full:
                hours_since = (datetime.now() - last_full).total_seconds() / 3600
                if hours_since < 24:
                    msg = (f"📅 {hours_since:.1f} 小时前刚执行过全量更新 (< 24h)。\n\n"
                           f"数据很可能已经是最新。\n\n"
                           f"全量更新会重新爬取所有 173 个英雄, 耗时约 10-20 分钟。\n\n"
                           f"是否仍要全量更新?")
                else:
                    msg = (f"📅 {full_status.get('message')}。\n\n"
                           f"全量更新会重新爬取所有 173 个英雄, 耗时约 10-20 分钟。\n\n"
                           f"是否开始全量更新?")
            else:
                msg = ("全量更新会重新爬取所有 173 个英雄, 耗时约 10-20 分钟。\n\n"
                       "更新过程中可随时点「停止更新」终止。\n\n"
                       "是否开始全量更新?")
            confirm = messagebox.askyesno("全量更新确认", msg, parent=self.dlg)
            if not confirm:
                return  # 用户取消, 不关闭对话框, 不触发更新
        self.dlg.destroy()
        self.app._run_update(mode)

    def _precise_input(self):
        """精确更新: 弹出输入框"""
        input_dlg = tk.Toplevel(self.dlg)
        input_dlg.title("精确更新 - 输入英雄名")
        input_dlg.geometry("360x150")
        input_dlg.resizable(False, False)
        input_dlg.configure(bg=self.BG)
        input_dlg.transient(self.dlg)
        input_dlg.grab_set()

        frame = tk.Frame(input_dlg, bg=self.BG, padx=20, pady=16)
        frame.pack(fill=tk.BOTH, expand=True)

        tk.Label(frame, text="输入英雄名称 (多个用逗号分隔)",
                 font=("Microsoft YaHei", 10), fg=self.TEXT,
                 bg=self.BG).pack(anchor="w", pady=(0, 8))

        entry = tk.Entry(frame, font=("Microsoft YaHei", 11),
                         bg=self.BG_CARD, fg=self.TEXT,
                         insertbackground=self.TEXT,
                         highlightbackground=self.BORDER,
                         highlightthickness=1, relief=tk.FLAT, borderwidth=6)
        entry.pack(fill=tk.X, pady=(0, 12))
        entry.focus_set()

        def _submit():
            names = [n.strip() for n in entry.get().split(",") if n.strip()]
            if names:
                input_dlg.destroy()
                self.dlg.destroy()
                self.app._run_update('precise', hero_names=names)

        entry.bind("<Return>", lambda e: _submit())

        ttk.Button(frame, text="开始更新", style='Accent.TButton',
                   command=_submit).pack(fill=tk.X)

    def _show_help(self):
        """显示帮助信息"""
        help_text = (
            "📖 更新方式说明\n\n"
            "━━ 普通用户 ━━\n\n"
            "🚀 一键更新 [强烈推荐]\n"
            "  自动获取最新数据，无需任何选择。\n"
            "  • 优先从在线下载（快速稳定，1分钟内完成）\n"
            "  • 若在线失败自动切换本地爬虫（需要Chrome浏览器）\n"
            "  • 更新过程中可随时点「停止更新」终止\n\n"
            "━━ 数据维护者 ━━\n\n"
            "🧠 智能增量更新\n"
            "  只爬取新英雄、改名英雄和缺失数据，避免重复爬取。\n"
            "  适合更新GitHub数据源时使用，节省时间。\n"
            "  • 自动跳过已有且最新的数据\n"
            "  • 只爬取新增、改名或缺失的英雄\n"
            "  • 需要Chrome浏览器和网络环境\n\n"
            "🔄 全量更新\n"
            "  重新爬取所有英雄的数据，确保数据最新。\n"
            "  耗时较长（约10-15分钟），适合定期维护。\n"
            "  • 覆盖所有英雄的最新数据\n"
            "  • 修复过时或错误的数据\n"
            "  • 建议每1-2周执行一次\n"
            "  • 需要Chrome浏览器和网络环境"
        )
        messagebox.showinfo("更新方式说明", help_text, parent=self.dlg)


# ================= 授权门禁 (docs/license-design.md) =================

def _check_license_fail_closed():
    """授权检查兜底: check_license 自身异常也按锁定处理。"""
    try:
        return license_core.check_license()
    except Exception:
        traceback.print_exc()
        return license_core.LicenseStatus(False, "bad_code", "授权状态检查失败", None, None)


class _LicensePanel(tk.Frame):
    """激活码输入面板。锁定启动的全屏窗口与运行中的续期对话框共用。"""

    def __init__(self, master, status, on_success, on_quit=None):
        super().__init__(master, bg=Theme.BG, padx=28, pady=22)
        self.on_success = on_success
        self.on_quit = on_quit
        self.current_expiry = status.expiry_epoch
        self._busy = False

        tk.Label(self, text="ARAM 海克斯助手", font=("Microsoft YaHei", 16, "bold"),
                 fg=Theme.TEXT, bg=Theme.BG).pack()
        tk.Label(self, text="软 件 激 活", font=("Microsoft YaHei", 10),
                 fg=Theme.TEXT_DIM, bg=Theme.BG).pack(pady=(2, 12))

        self.status_label = tk.Label(self, text="", wraplength=380, justify="center",
                                     font=("Microsoft YaHei", 10),
                                     fg=Theme.ERROR, bg=Theme.BG)
        self._set_status(status.message, Theme.ERROR)
        self.status_label.pack(fill=tk.X, pady=(0, 10))

        self.code_text = tk.Text(self, height=4, width=44, wrap=tk.CHAR,
                                 font=("Consolas", 10), relief=tk.FLAT,
                                 bg=Theme.BG_INPUT, fg=Theme.TEXT,
                                 insertbackground=Theme.TEXT,
                                 highlightbackground=Theme.BORDER, highlightthickness=1)
        self.code_text.pack()

        btns = tk.Frame(self, bg=Theme.BG)
        btns.pack(pady=(14, 0))
        self.activate_btn = tk.Button(btns, text="激  活", font=("Microsoft YaHei", 10, "bold"),
                                      command=self._on_activate, cursor="hand2",
                                      bg=Theme.ACCENT, fg="white", relief=tk.FLAT,
                                      padx=26, pady=6,
                                      activebackground=Theme.ACCENT_HVR, activeforeground="white")
        self.activate_btn.pack(side=tk.LEFT, padx=(0, 12))
        if on_quit is not None:
            quit_btn = tk.Button(btns, text="退出程序", font=("Microsoft YaHei", 10),
                                 command=on_quit, cursor="hand2",
                                 bg=Theme.BG_CARD, fg=Theme.TEXT_DIM, relief=tk.FLAT,
                                 padx=18, pady=6,
                                 activebackground=Theme.BORDER, activeforeground=Theme.TEXT)
            quit_btn.pack(side=tk.LEFT)

        tk.Label(self, text="激活码由开发者提供, 整段复制粘贴后点击「激活」",
                 font=("Microsoft YaHei", 8), fg=Theme.TEXT_DIM, bg=Theme.BG).pack(pady=(14, 0))

    def _set_status(self, text, color=Theme.ERROR):
        self.status_label.config(text=text, fg=color)

    def _on_activate(self):
        if self._busy:
            return
        raw = self.code_text.get("1.0", "end")
        if not raw.strip():
            self._set_status("请先粘贴激活码", Theme.WARNING)
            return
        self._busy = True
        try:
            result = license_core.activate(raw)
            if result.shorten_confirm:
                new_date = license_core.expiry_date_text(result.expiry_epoch)
                current_date = (license_core.expiry_date_text(self.current_expiry)
                                if self.current_expiry else "未知")
                if messagebox.askyesno(
                        "确认覆盖",
                        f"新码到期日({new_date})早于当前授权({current_date})。\n"
                        f"确认用新码覆盖现有授权吗?",
                        parent=self):
                    result = license_core.activate(raw, allow_shorten=True)
                else:
                    self._set_status("已取消, 未消耗该激活码", Theme.TEXT_DIM)
                    return
            if result.ok:
                self._set_status(f"✅ {result.message}", Theme.SUCCESS)
                self.activate_btn.config(state=tk.DISABLED)
                self.after(700, lambda: self.on_success(result))
            else:
                self._set_status(result.message, Theme.ERROR)
        finally:
            self._busy = False


def run_license_gate(status):
    """锁定启动: 阻塞显示激活窗口。返回 True=激活成功, False=用户退出。"""
    root = tk.Tk()
    root.title("ARAM 海克斯助手 - 激活")
    root.configure(bg=Theme.BG)
    root.resizable(False, False)
    icon_path = os.path.join(BASE_DIR, 'assets', 'icon.ico')
    if os.path.exists(icon_path):
        try:
            root.iconbitmap(icon_path)
        except tk.TclError:
            pass
    activated = {"done": False}
    panel = _LicensePanel(root, status,
                          on_success=lambda _r: (activated.__setitem__("done", True), root.destroy()),
                          on_quit=root.destroy)
    panel.pack(fill=tk.BOTH, expand=True)
    root.update_idletasks()
    width, height = root.winfo_reqwidth(), root.winfo_reqheight()
    x = max((root.winfo_screenwidth() - width) // 2, 0)
    y = max((root.winfo_screenheight() - height) // 2, 0)
    root.geometry(f"{width}x{height}+{x}+{y}")
    root.mainloop()
    return activated["done"]


class LicenseDialog(tk.Toplevel):
    """运行中授权失效 / 续期: 覆盖在主窗口上的激活对话框。"""

    def __init__(self, app, status, on_activated=None):
        super().__init__(app.root)
        self.app = app
        self.on_activated = on_activated
        self.title("授权状态 - 输入激活码")
        self.configure(bg=Theme.BG)
        self.resizable(False, False)
        self.transient(app.root)
        panel = _LicensePanel(self, status, on_success=self._finish)
        panel.pack(fill=tk.BOTH, expand=True)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.update_idletasks()
        px, py = app.root.winfo_rootx(), app.root.winfo_rooty()
        pw, ph = app.root.winfo_width(), app.root.winfo_height()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        self.geometry(f"{width}x{height}+{px + (pw - width) // 2}+{py + (ph - height) // 3}")
        self.grab_set()
        self.lift()

    def _finish(self, _result):
        self._close()
        if self.on_activated:
            self.on_activated()

    def _close(self):
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


# ================= 主 GUI 应用 =================

class LauncherApp:
    """ARAM 海克斯助手 - 主界面"""

    # 配色方案 (引用统一主题)
    BG          = Theme.BG
    BG_CARD     = Theme.BG_CARD
    BG_INPUT    = Theme.BG_INPUT
    ACCENT      = Theme.ACCENT
    ACCENT_HVR  = Theme.ACCENT_HVR
    SUCCESS     = Theme.SUCCESS
    WARNING     = Theme.WARNING
    ERROR       = Theme.ERROR
    TEXT        = Theme.TEXT
    TEXT_DIM    = Theme.TEXT_DIM
    BORDER      = Theme.BORDER

    FONT_TITLE  = ("Microsoft YaHei", 18, "bold")
    FONT_SUB    = ("Microsoft YaHei", 10)
    FONT_HERO   = ("Microsoft YaHei", 22, "bold")
    FONT_STATUS = ("Microsoft YaHei", 11)
    FONT_BTN    = ("Microsoft YaHei", 11, "bold")
    FONT_LOG    = ("Consolas", 9)

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("ARAM 海克斯助手")
        self.root.geometry("540x660")
        self.root.minsize(500, 600)
        self.root.configure(bg=self.BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # 设置窗口图标
        icon_path = os.path.join(BASE_DIR, 'assets', 'icon.ico')
        if os.path.exists(icon_path):
            self.root.iconbitmap(icon_path)

        # ttk 主题
        self.style = ttk.Style()
        self.style.theme_use('clam')
        self._configure_styles()

        # 状态变量
        self.engine_running = False
        self.engine_starting = False
        self._engine_generation = 0
        self.controller = None
        self.overlay = None
        self.overlay_window = None
        self.dm = None
        self.analyzer = None
        self.lcu = None
        self.tray = TrayManager(self)
        
        # 更新控制变量
        self.update_stop_event = None  # threading.Event，更新线程用
        self.update_thread = None      # 保存更新线程引用
        self.data_loading = False      # 数据加载线程是否正在运行

        # 通信队列
        self.overlay_queue = queue.Queue()
        self.gui_queue = queue.Queue()
        self.log_queue = queue.Queue()

        # UI 变量
        self.hero_var = tk.StringVar(value="—")
        self.status_var = tk.StringVar(value="等待启动")
        self.status_color = self.TEXT_DIM
        self._pulse_state = 0

        # 重定向日志
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        sys.stdout = LogRedirector(self.log_queue, self._orig_stdout)
        sys.stderr = LogRedirector(self.log_queue, self._orig_stderr)

        # 构建 UI
        self._build_ui()

        # ---- 授权门禁状态 (docs/license-design.md) ----
        self._license_locked = False
        self._license_dialog = None
        self._update_license_label()
        self.root.after(60000, self._license_tick)

        # 启动队列轮询
        self.root.after(100, self._poll_queues)

        # 启动时加载数据
        self.root.after(300, self._load_data)

    # ==========================================
    # ttk 样式配置
    # ==========================================

    def _configure_styles(self):
        s = self.style

        # 主按钮 (蓝色)
        s.configure('Accent.TButton',
                     background=self.ACCENT,
                     foreground='white',
                     font=self.FONT_BTN,
                     padding=(16, 10),
                     borderwidth=0)
        s.map('Accent.TButton',
              background=[('active', self.ACCENT_HVR), ('disabled', self.BORDER)])

        # 次要按钮 (深灰)
        s.configure('Secondary.TButton',
                     background=self.BG_CARD,
                     foreground=self.TEXT,
                     font=self.FONT_BTN,
                     padding=(12, 8),
                     borderwidth=1)
        s.map('Secondary.TButton',
              background=[('active', self.BORDER), ('disabled', '#0d1117')])

        # 停止按钮 (红色)
        s.configure('Danger.TButton',
                     background=self.ERROR,
                     foreground='white',
                     font=self.FONT_BTN,
                     padding=(16, 10),
                     borderwidth=0)
        s.map('Danger.TButton',
              background=[('active', '#da3633')])

        # 链接按钮 (无背景)
        s.configure('Link.TButton',
                     background=self.BG,
                     foreground=self.TEXT_DIM,
                     font=self.FONT_SUB,
                     padding=(8, 4),
                     borderwidth=0)
        s.map('Link.TButton',
              foreground=[('active', self.ACCENT)],
              background=[('active', self.BG)])

    # ==========================================
    # 构建 UI
    # ==========================================

    def _build_ui(self):
        main = tk.Frame(self.root, bg=self.BG, padx=24, pady=16)
        main.pack(fill=tk.BOTH, expand=True)

        # ---- Header ----
        hdr = tk.Frame(main, bg=self.BG)
        hdr.pack(fill=tk.X, pady=(0, 16))

        # 标志六边形 (文字模拟)
        tk.Label(hdr, text="⬡", font=("Segoe UI", 28), fg=self.ACCENT,
                 bg=self.BG).pack(side=tk.LEFT, padx=(0, 12))

        title_frame = tk.Frame(hdr, bg=self.BG)
        title_frame.pack(side=tk.LEFT)
        tk.Label(title_frame, text="ARAM 海克斯助手",
                 font=self.FONT_TITLE, fg=self.TEXT, bg=self.BG).pack(anchor="w")
        tk.Label(title_frame, text="大乱斗海克斯推荐 · OCR 识别 · 自动选取",
                 font=self.FONT_SUB, fg=self.TEXT_DIM, bg=self.BG).pack(anchor="w")

        # ---- 分隔线 ----
        tk.Frame(main, bg=self.BORDER, height=1).pack(fill=tk.X, pady=(0, 16))

        # ---- 状态卡片 ----
        card = tk.Frame(main, bg=self.BG_CARD, padx=20, pady=16,
                        highlightbackground=self.BORDER, highlightthickness=1)
        card.pack(fill=tk.X, pady=(0, 8))

        # 英雄行
        hero_row = tk.Frame(card, bg=self.BG_CARD)
        hero_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(hero_row, text="当前英雄", font=self.FONT_SUB,
                 fg=self.TEXT_DIM, bg=self.BG_CARD).pack(side=tk.LEFT)
        self.hero_label = tk.Label(hero_row, textvariable=self.hero_var,
                                   font=self.FONT_HERO, fg=self.ACCENT, bg=self.BG_CARD)
        self.hero_label.pack(side=tk.RIGHT)

        # 状态行
        status_row = tk.Frame(card, bg=self.BG_CARD)
        status_row.pack(fill=tk.X)
        tk.Label(status_row, text="运行状态", font=self.FONT_SUB,
                 fg=self.TEXT_DIM, bg=self.BG_CARD).pack(side=tk.LEFT)
        self.status_dot = tk.Label(status_row, text="●", font=("Segoe UI", 10),
                                   fg=self.TEXT_DIM, bg=self.BG_CARD)
        self.status_dot.pack(side=tk.RIGHT, padx=(0, 6))
        self.status_label = tk.Label(status_row, textvariable=self.status_var,
                                     font=self.FONT_STATUS, fg=self.TEXT_DIM,
                                     bg=self.BG_CARD)
        self.status_label.pack(side=tk.RIGHT)

        # ---- 手动输入英雄 ----
        manual_frame = tk.Frame(main, bg=self.BG, pady=4)
        manual_frame.pack(fill=tk.X, pady=(0, 8))

        self.hero_entry = tk.Entry(manual_frame, font=("Microsoft YaHei", 11),
                                   bg=self.BG_CARD, fg=self.TEXT,
                                   insertbackground=self.TEXT,
                                   highlightbackground=self.BORDER,
                                   highlightthickness=1, relief=tk.FLAT,
                                   borderwidth=6)
        self.hero_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.hero_entry.insert(0, "输入英雄名/拼音...")
        self.hero_entry.config(fg=self.TEXT_DIM)
        self.hero_entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.hero_entry.bind("<FocusOut>", self._on_entry_focus_out)
        self.hero_entry.bind("<Return>", lambda e: self._manual_set_hero())

        self.manual_btn = ttk.Button(manual_frame, text="锁定",
                                     style='Secondary.TButton',
                                     command=self._manual_set_hero)
        self.manual_btn.pack(side=tk.RIGHT)

        # ---- 热键提示 ----
        hotkey_frame = tk.Frame(main, bg=self.BG)
        hotkey_frame.pack(fill=tk.X, pady=(0, 12))
        hotkeys = [("F6", "分析海克斯"), ("F7", "识别英雄"), ("F8", "重置")]
        for key, desc in hotkeys:
            pill = tk.Frame(hotkey_frame, bg=self.BORDER, padx=1, pady=1)
            pill.pack(side=tk.LEFT, padx=(0, 10))
            inner = tk.Frame(pill, bg=self.BG_CARD, padx=8, pady=3)
            inner.pack()
            tk.Label(inner, text=key, font=("Consolas", 9, "bold"),
                     fg=self.ACCENT, bg=self.BG_CARD).pack(side=tk.LEFT, padx=(0, 4))
            tk.Label(inner, text=desc, font=("Microsoft YaHei", 9),
                     fg=self.TEXT_DIM, bg=self.BG_CARD).pack(side=tk.LEFT)

        # ---- 按钮区域 ----
        btn_frame = tk.Frame(main, bg=self.BG)
        btn_frame.pack(fill=tk.X, pady=(0, 12))

        # 开始/停止按钮
        self.start_btn = ttk.Button(btn_frame, text="▶  开始识别",
                                     style='Accent.TButton', command=self._start_engine)
        self.start_btn.pack(fill=tk.X, pady=(0, 8))

        self.stop_btn = ttk.Button(btn_frame, text="■  停止运行",
                                    style='Danger.TButton', command=self._stop_engine)
        # 停止按钮初始隐藏

        self.update_stop_btn = ttk.Button(
            btn_frame, text="⏸  停止更新",
            style='Danger.TButton', command=self._stop_update
        )
        # 更新停止按钮初始隐藏

        # 数据更新按钮
        self.update_btn = ttk.Button(btn_frame, text="📦  数据更新",
                                     style='Secondary.TButton',
                                     command=self._show_update_dialog)
        self.update_btn.pack(fill=tk.X, pady=(0, 8))

        # ---- 授权状态 (docs/license-design.md) ----
        license_frame = tk.Frame(btn_frame, bg=self.BG)
        license_frame.pack(fill=tk.X, pady=(0, 8))
        self.license_label = tk.Label(license_frame, text="", anchor="w",
                                      font=("Microsoft YaHei", 9),
                                      fg=self.TEXT_DIM, bg=self.BG)
        self.license_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.renew_btn = ttk.Button(license_frame, text="续期",
                                    style='Link.TButton',
                                    command=self._open_license_dialog)
        self.renew_btn.pack(side=tk.RIGHT)

        # 托盘按钮
        self.tray_btn = ttk.Button(btn_frame, text="最小化到系统托盘",
                                    style='Link.TButton', command=self._minimize_to_tray)
        self.tray_btn.pack()

        # ---- 日志面板 ----
        log_header = tk.Frame(main, bg=self.BG)
        log_header.pack(fill=tk.X, pady=(4, 4))
        tk.Label(log_header, text="运行日志", font=self.FONT_SUB,
                 fg=self.TEXT_DIM, bg=self.BG).pack(side=tk.LEFT)

        self.log_text = scrolledtext.ScrolledText(
            main, font=self.FONT_LOG, bg=self.BG_INPUT, fg=self.TEXT_DIM,
            insertbackground=self.TEXT_DIM, selectbackground=self.ACCENT,
            relief=tk.FLAT, borderwidth=0, height=12, wrap=tk.WORD, state=tk.DISABLED,
            highlightbackground=self.BORDER, highlightthickness=1
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # 日志颜色标签
        self.log_text.tag_configure("success", foreground=self.SUCCESS)
        self.log_text.tag_configure("error", foreground=self.ERROR)
        self.log_text.tag_configure("warning", foreground=self.WARNING)
        self.log_text.tag_configure("info", foreground=self.TEXT_DIM)

    # ==========================================
    # 数据加载
    # ==========================================

    def _load_data(self):
        """后台加载数据"""
        self.data_loading = True
        self._set_start_button_state()

        def _load():
            try:
                from main import DataManager
                self.dm = DataManager()
                if self.dm.hero_data:
                    self._log(f"✅ 数据加载完毕: {len(self.dm.hero_data)} 个英雄")
                    self.gui_queue.put({"event": "data_loaded"})
                else:
                    self._log("❌ 未加载到英雄数据，请检查 data/ 目录")
                    self.gui_queue.put({"event": "data_error"})
            except Exception as e:
                self._log(f"❌ 数据加载失败: {e}")
                self.gui_queue.put({"event": "data_error"})

        self._log("正在加载数据资源...")
        threading.Thread(target=_load, daemon=True).start()

    # ==========================================
    # 授权复查 (docs/license-design.md)
    # ==========================================

    def _update_license_label(self, status=None):
        """主窗口授权状态行: 有效期 + 剩余天数, 临近到期橙色提醒。"""
        if status is None:
            status = _check_license_fail_closed()
        if status.ok:
            remaining_days = max((status.expiry_epoch - int(time.time()) + 86399) // 86400, 0)
            color = self.WARNING if remaining_days <= 7 else self.TEXT_DIM
            self.license_label.config(text=f"🔑 {status.message}", fg=color)
        else:
            self.license_label.config(text=f"🔑 {status.message}", fg=self.ERROR)

    def _license_tick(self):
        """分钟级授权复查: 有效则刷新展示, 失效则锁定功能并弹激活对话框。"""
        try:
            status = _check_license_fail_closed()
            if status.ok:
                if self._license_locked:
                    self._license_locked = False
                    self._unlock_license_ui()
                self._update_license_label(status)
            elif not self._license_locked:
                self._enter_license_lock(status)
        except Exception:
            traceback.print_exc()
        finally:
            self.root.after(60000, self._license_tick)

    def _enter_license_lock(self, status):
        """会话中途失效: 停引擎、禁功能、弹激活对话框。"""
        self._license_locked = True
        self._log(f"⚠ 授权状态异常: {status.message}")
        if self.engine_running or self.engine_starting:
            try:
                self._stop_engine()
            except Exception:
                traceback.print_exc()
        self._set_license_controls(False)
        self.license_label.config(text=f"🔑 {status.message}", fg=self.ERROR)
        self._license_dialog = LicenseDialog(self, status, on_activated=self._unlock_license_ui)

    def _unlock_license_ui(self):
        self._license_locked = False
        self._set_license_controls(True)
        self._update_license_label()
        self._log("✅ 授权已恢复")

    def _set_license_controls(self, enabled):
        state = tk.NORMAL if enabled else tk.DISABLED
        self.update_btn.config(state=state)
        self.manual_btn.config(state=state)
        self.hero_entry.config(state=state)
        if enabled:
            self._set_start_button_state()
        else:
            self.start_btn.config(state=state)

    def _open_license_dialog(self):
        """续期 / 失效后手动重新打开激活对话框。"""
        if self._license_dialog is not None and self._license_dialog.winfo_exists():
            self._license_dialog.lift()
            return
        status = _check_license_fail_closed()
        if status.ok and not self._license_locked:
            self._update_license_label(status)
            return
        self._license_dialog = LicenseDialog(self, status, on_activated=self._unlock_license_ui)

    # ==========================================
    # 引擎控制
    # ==========================================

    def _start_engine(self):
        """启动识别引擎"""
        if self.engine_running or self.engine_starting:
            return
        lic_status = _check_license_fail_closed()
        if not lic_status.ok:
            messagebox.showwarning("授权已失效", lic_status.message, parent=self.root)
            return
        if self.update_stop_event is not None:
            messagebox.showinfo(
                "数据更新中",
                "数据更新正在进行，请等待更新完成后再开始识别。",
                parent=self.root,
            )
            return
        if self.data_loading:
            messagebox.showwarning("提示", "数据正在加载，请稍候")
            return
        if not self.dm or not self.dm.hero_data:
            messagebox.showwarning("提示", "数据尚未加载完成，请稍候")
            return

        self.engine_starting = True
        self._engine_generation += 1
        generation = self._engine_generation
        self.start_btn.pack_forget()
        self._pack_engine_button(self.stop_btn)
        self.start_btn.config(state=tk.DISABLED)
        self.update_btn.config(state=tk.NORMAL)
        self._set_status("启动中...", self.WARNING)
        self._log("正在初始化 OCR 引擎...")

        def _init():
            analyzer = None
            try:
                from main import GameAnalyzer
                from scripts.lcu_connector import LCUConnector

                # 初始化分析器 (加载 OCR 模型)
                analyzer = GameAnalyzer(self.dm)
                self._log("✅ OCR 引擎就绪")

                # 初始化 LCU 连接器
                champions_json = os.path.join(self.dm.data_dir, 'champions.json')
                lcu = LCUConnector(champions_json)
                self._log("✅ LCU 连接器就绪")

                # 在主线程确认本次启动仍有效，再接管资源并创建 overlay。
                self.gui_queue.put({
                    "event": "create_overlay",
                    "generation": generation,
                    "analyzer": analyzer,
                    "lcu": lcu,
                })

            except Exception as e:
                if analyzer is not None:
                    analyzer.executor.shutdown(wait=False, cancel_futures=True)
                self._log(f"❌ 引擎启动失败: {e}")
                traceback.print_exc()
                self.gui_queue.put({
                    "event": "engine_error",
                    "generation": generation,
                })

        threading.Thread(target=_init, daemon=True).start()

    def _create_overlay_and_start(self):
        """在主线程中创建 overlay 窗口并启动控制器"""
        try:
            from main import OverlayApp

            # 创建 overlay 作为 Toplevel
            self.overlay_window = tk.Toplevel(self.root)
            self.overlay = OverlayApp(self.overlay_window, self.overlay_queue)

            # 启动后台控制器
            self.controller = GUIController(
                self.overlay_queue, self.gui_queue,
                self.dm, self.analyzer, self.lcu
            )
            self.controller.start()

            self.engine_starting = False
            self.engine_running = True
            self._set_status("运行中", self.SUCCESS)
            self._log("✅ 引擎已启动! F6=分析 | F7=识别 | F8=重置")
            self._start_pulse()

            # 启动托盘
            self.tray.start()

        except Exception as e:
            self._log(f"❌ Overlay 创建失败: {e}")
            traceback.print_exc()
            self._engine_cleanup()
            self.stop_btn.pack_forget()
            self._pack_engine_button(self.start_btn)
            self._set_start_button_state()
            self.update_btn.config(state=tk.NORMAL)

    def _stop_engine(self):
        """停止识别引擎"""
        self._log("正在停止引擎...")
        self._engine_cleanup()
        self.stop_btn.pack_forget()
        self._pack_engine_button(self.start_btn)
        self._set_start_button_state()
        self.update_btn.config(state=tk.NORMAL)
        self._set_status("已停止", self.TEXT_DIM)
        self.hero_var.set("—")
        self._log("引擎已停止")

    def _engine_cleanup(self):
        """清理引擎资源"""
        self._engine_generation += 1
        self.engine_starting = False
        self.engine_running = False
        if self.controller:
            self.controller.stop()
            self.controller = None
        if self.analyzer:
            self.analyzer.executor.shutdown(wait=False, cancel_futures=True)
            self.analyzer = None
        self.lcu = None
        if self.overlay_window:
            try:
                self.overlay_window.destroy()
            except Exception:
                pass
            self.overlay_window = None
            self.overlay = None
        self.tray.stop()

    # ==========================================
    # 数据更新
    # ==========================================

    def _show_update_dialog(self):
        """显示更新选项对话框"""
        lic_status = _check_license_fail_closed()
        if not lic_status.ok:
            messagebox.showwarning("授权已失效", lic_status.message, parent=self.root)
            return
        if self.engine_running or self.engine_starting:
            phase = "正在启动" if self.engine_starting else "正在运行"
            messagebox.showinfo(
                "暂不可更新",
                f"识别引擎{phase}中，请先停止识别后再更新数据。",
                parent=self.root,
            )
            return
        if self.update_stop_event is not None:
            messagebox.showinfo(
                "数据更新中",
                "数据更新正在进行，请等待当前更新完成。",
                parent=self.root,
            )
            return
        UpdateDialog(self)

    def _run_update(self, mode, hero_names=None):
        """执行更新操作 (后台线程)"""
        if self.engine_running or self.engine_starting:
            self._log("⚠️ 识别引擎运行中，不能同时更新数据")
            return
        self.update_btn.config(state=tk.DISABLED)
        
        # 创建停止事件并保存线程引用
        self.update_stop_event = threading.Event()
        self.update_thread = threading.current_thread()
        self._set_start_button_state()
        
        # 显示更新停止按钮，隐藏更新按钮；不要复用识别引擎的停止按钮
        self.update_btn.pack_forget()
        self.update_stop_btn.config(state=tk.NORMAL)
        self.update_stop_btn.pack(fill=tk.X, pady=(0, 8), before=self.tray_btn)

        mode_labels = {
            'one_click':   '🚀 一键更新',
            'spot_check':  '🔍 抽样校验',
            'smart':       '🧠 智能增量',
            'full':        '🔄 全量更新',
            'precise':     '🎯 精确更新',
            'github':      '📥 在线下载',
        }
        self._log(f"{mode_labels.get(mode, mode)} 开始...")

        def _run():
            try:
                if mode == 'one_click':
                    from scripts.updater import one_click_update
                    success = one_click_update(
                        log_func=self._log_safe, 
                        stop_event=self.update_stop_event
                    )
                elif mode == 'github':
                    from scripts.updater import download_from_github
                    success = download_from_github(
                        log_func=self._log_safe, 
                        stop_event=self.update_stop_event
                    )
                elif mode == 'precise' and hero_names:
                    from scripts.updater import update_specific_heroes
                    success = update_specific_heroes(
                        hero_names, 
                        log_func=self._log_safe,
                        stop_event=self.update_stop_event
                    )
                else:
                    from scripts.updater import run_update
                    success = run_update(
                        mode=mode, 
                        log_func=self._log_safe,
                        stop_event=self.update_stop_event
                    )

                if success:
                    self._log("✅ 更新完成!")
                    self.gui_queue.put({"event": "reload_data"})
                elif self.update_stop_event and self.update_stop_event.is_set():
                    self._log("⏹ 更新已停止")
                else:
                    self._log("⚠ 更新完成 (部分失败)")
            except Exception as e:
                self._log(f"❌ 更新失败: {e}")
                traceback.print_exc()
            finally:
                self.gui_queue.put({"event": "update_done"})

        threading.Thread(target=_run, daemon=True).start()
    
    def _stop_update(self):
        """停止数据更新"""
        if self.update_stop_event:
            self.update_stop_event.set()  # 设置停止标志
            self._log("⚠️ 正在停止更新...")
            # 禁用停止按钮防止重复点击
            self.update_stop_btn.config(state=tk.DISABLED)

    def _pack_engine_button(self, button):
        """在数据更新按钮隐藏时，也按固定位置显示识别按钮。"""
        for anchor in (self.update_btn, self.update_stop_btn, self.tray_btn):
            if anchor.winfo_manager() == "pack":
                button.pack(fill=tk.X, pady=(0, 8), before=anchor)
                return
        button.pack(fill=tk.X, pady=(0, 8))

    def _set_start_button_state(self):
        """根据数据、更新和引擎状态控制开始按钮。"""
        ready = (
            not self.engine_running
            and not self.engine_starting
        )
        self.start_btn.config(state=tk.NORMAL if ready else tk.DISABLED)

    # ==========================================
    # 系统托盘
    # ==========================================

    def _minimize_to_tray(self):
        """最小化到系统托盘"""
        if not self.engine_running:
            messagebox.showinfo("提示", "请先点击「开始识别」再最小化到托盘")
            return
        self.root.withdraw()
        self.tray.notify("ARAM 海克斯助手", "程序已最小化到系统托盘，热键仍然有效")
        # 确保 overlay 仍然可见
        if self.overlay_window:
            self.root.after(100, self._ensure_overlay_visible)

    def _ensure_overlay_visible(self):
        """确保 overlay 在 root 隐藏后仍然可见"""
        if self.overlay_window:
            try:
                self.overlay_window.deiconify()
                self.overlay_window.attributes("-topmost", True)
            except Exception:
                pass

    def _restore_from_tray(self):
        """从托盘恢复窗口"""
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    # ==========================================
    # 队列消息处理
    # ==========================================

    def _poll_queues(self):
        """轮询所有消息队列"""
        # GUI 队列
        try:
            while True:
                msg = self.gui_queue.get_nowait()
                self._handle_gui_message(msg)
        except queue.Empty:
            pass

        # 日志队列
        try:
            while True:
                text = self.log_queue.get_nowait()
                self._append_log(text)
        except queue.Empty:
            pass

        self.root.after(80, self._poll_queues)

    def _handle_gui_message(self, msg):
        event = msg.get("event", "")

        if event == "data_loaded":
            self.data_loading = False
            self._set_start_button_state()

        elif event == "data_error":
            self.data_loading = False
            self._set_start_button_state()

        elif event == "create_overlay":
            analyzer = msg.get("analyzer")
            if (msg.get("generation") != self._engine_generation or
                    not self.engine_starting):
                if analyzer is not None:
                    analyzer.executor.shutdown(wait=False, cancel_futures=True)
                return
            self.analyzer = analyzer
            self.lcu = msg.get("lcu")
            self._create_overlay_and_start()

        elif event == "engine_error":
            if (msg.get("generation") == self._engine_generation and
                    self.engine_starting):
                self._stop_engine()

        elif event == "hero_found":
            hero = msg.get("hero", "")
            self.hero_var.set(hero)
            self._set_status("监听中", self.SUCCESS)
            self.tray.notify("英雄已识别", f"当前英雄: {hero}")

        elif event == "hero_confirmed":
            self.hero_var.set(msg.get("hero", ""))

        elif event == "status":
            status = msg.get("status", "")
            hero = msg.get("hero")
            if hero:
                self.hero_var.set(hero)
            status_map = {
                "connecting":       ("连接客户端...", self.WARNING),
                "waiting":          ("等待选取英雄...", self.WARNING),
                "listening":        ("监听中", self.SUCCESS),
                "analyzing":        ("分析中...", self.ACCENT),
                "analyzed":         ("分析完成", self.SUCCESS),
                "analysis_error":    ("分析失败", self.ERROR),
                "selection_completed": ("已完成选择", self.SUCCESS),
                "no_augment_found": ("未检测到海克斯", self.WARNING),
                "refreshing":       ("刷新英雄...", self.WARNING),
                "no_hero_warning":  ("未锁定英雄", self.ERROR),
                "idle":             ("运行中 (无英雄)", self.TEXT_DIM),
                "resetting":        ("重置中...", self.WARNING),
            }
            if status in status_map:
                text, color = status_map[status]
                self._set_status(text, color)

        elif event == "tray_show":
            self._restore_from_tray()

        elif event == "tray_quit":
            self._quit_app()

        elif event == "update_done":
            # 恢复UI状态
            if hasattr(self, 'update_stop_btn') and hasattr(self, 'update_btn'):
                self.update_stop_btn.pack_forget()
                self.update_btn.pack(fill=tk.X, pady=(0, 8), before=self.tray_btn)
                self.update_btn.config(state=tk.NORMAL)
                self.update_stop_btn.config(state=tk.NORMAL)
            
            # 清除停止控制变量
            self.update_stop_event = None
            self.update_thread = None
            self._set_start_button_state()

        elif event == "reload_data":
            self._log("重新加载数据...")
            self._load_data()

    # ==========================================
    # 手动英雄输入
    # ==========================================

    def _on_entry_focus_in(self, event):
        if self.hero_entry.get() == "输入英雄名/拼音...":
            self.hero_entry.delete(0, tk.END)
            self.hero_entry.config(fg=self.TEXT)

    def _on_entry_focus_out(self, event):
        if not self.hero_entry.get().strip():
            self.hero_entry.insert(0, "输入英雄名/拼音...")
            self.hero_entry.config(fg=self.TEXT_DIM)

    def _manual_set_hero(self):
        """手动输入英雄名并锁定"""
        query = self.hero_entry.get().strip()
        if not query or query == "输入英雄名/拼音...":
            return

        if not self.dm or not self.dm.hero_data:
            self._log("❌ 数据未加载")
            return

        # 搜索英雄
        matches, is_exact = self.dm.search_hero(query)

        if not matches:
            self._log(f"❌ 未找到英雄: {query}")
            return

        # 取第一个匹配
        hero_name = matches[0]

        # 如果控制器正在运行，通过控制器设置
        if self.controller and self.engine_running:
            result = self.controller.set_hero(hero_name)
            if result:
                self._log(f"✅ 已锁定: {result}")
                self.hero_entry.delete(0, tk.END)
                self.hero_entry.insert(0, "输入英雄名/拼音...")
                self.hero_entry.config(fg=self.TEXT_DIM)
                self.root.focus()
            else:
                self._log(f"❌ 英雄 [{hero_name}] 不在数据库中")
        else:
            self._log(f"⚠ 请先点击「开始识别」")

    # ==========================================
    # UI 辅助方法
    # ==========================================

    def _set_status(self, text, color):
        self.status_var.set(text)
        self.status_label.config(fg=color)
        self.status_dot.config(fg=color)
        self.status_color = color

    def _start_pulse(self):
        """启动状态指示灯脉冲动画"""
        def _pulse():
            if not self.engine_running:
                return
            self._pulse_state = (self._pulse_state + 1) % 20
            # 呼吸灯效果
            brightness = abs(self._pulse_state - 10) / 10.0
            if self.status_color == self.SUCCESS:
                r = int(63 + brightness * 30)
                g = int(185 + brightness * 50)
                b = int(80 + brightness * 30)
                self.status_dot.config(fg=f"#{r:02x}{g:02x}{b:02x}")
            self.root.after(100, _pulse)
        _pulse()

    def _log(self, msg):
        """线程安全的日志方法 (主线程调用)"""
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._append_log(f"[{ts}] {msg}")

    def _log_safe(self, msg):
        """线程安全的日志方法 (后台线程调用)"""
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{ts}] {msg}")

    def _append_log(self, text):
        """向日志面板追加文本"""
        self.log_text.config(state=tk.NORMAL)

        # 根据内容选择颜色
        tag = "info"
        if "✅" in text or "成功" in text:
            tag = "success"
        elif "❌" in text or "失败" in text or "错误" in text:
            tag = "error"
        elif "⚠" in text or "警告" in text:
            tag = "warning"

        self.log_text.insert(tk.END, text + "\n", tag)
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

    # ==========================================
    # 窗口事件
    # ==========================================

    def _on_close(self):
        """点击关闭按钮"""
        if self.engine_running:
            if messagebox.askyesno("关闭确认",
                    "引擎正在运行中。\n\n"
                    "• 点击「是」关闭程序\n"
                    "• 点击「否」最小化到托盘"):
                self._quit_app()
            else:
                self._minimize_to_tray()
        else:
            self._quit_app()

    def _quit_app(self):
        """完全退出程序"""
        self._engine_cleanup()
        sys.stdout = self._orig_stdout
        sys.stderr = self._orig_stderr
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def run(self):
        self.root.mainloop()


# ================= 入口点 =================

def _check_admin():
    """检查是否以管理员身份运行"""
    try:
        import ctypes
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def main():
    try:
        # 高 DPI 适配
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        # 管理员权限检查
        if not _check_admin():
            # 非管理员: 弹出提示但仍允许运行
            import ctypes
            result = messagebox.askyesno(
                "权限提示",
                "⚠ 当前未以管理员身份运行。\n\n"
                "以下功能可能无法正常工作:\n"
                "• 自动识别英雄联盟客户端\n"
                "• 全局热键 (F6/F7/F8)\n\n"
                "点击「是」以管理员身份重新启动\n"
                "点击「否」继续以普通用户运行"
            )
            if result:
                # 以管理员重启
                try:
                    exe = sys.executable
                    ctypes.windll.shell32.ShellExecuteW(
                        None, "runas", exe,
                        " ".join(sys.argv) if getattr(sys, 'frozen', False) else f'"{sys.argv[0]}"',
                        None, 1
                    )
                    sys.exit(0)
                except Exception:
                    pass  # 用户取消 UAC, 继续普通运行

        if not _acquire_single_instance():
            messagebox.showwarning(
                "ARAM 海克斯助手",
                "助手已经在运行，请检查主窗口或系统托盘。",
            )
            return

        # 授权门禁: 未激活/过期/时间异常/组件缺失 → 只显示激活窗口 (docs/license-design.md)
        gate_status = _check_license_fail_closed()
        while not gate_status.ok:
            if not run_license_gate(gate_status):
                return
            gate_status = _check_license_fail_closed()

        app = LauncherApp()
        app.run()

    except Exception as e:
        try:
            messagebox.showerror("ARAM 海克斯助手 - 启动错误",
                                 f"程序启动时发生错误:\n\n{traceback.format_exc()}")
        except Exception:
            print(f"FATAL: {e}")
            traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    main()
