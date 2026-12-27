# -*- coding: utf-8 -*-
"""
win-admin-mcp — MCP server giving AI agents real control over Windows.
Services, startup apps, processes, scheduled tasks, event logs, clipboard,
screenshots, power actions and full PowerShell — all via JSON-RPC 2.0
over stdio (protocol 2024-11-05).
Single file, standard library only. No dependencies.

v3.0.0: file/disk, hosts-file and network tools moved to the
win-toolkit-mcp server (github.com/AtomikSage/win-toolkit-mcp).

Claude Desktop config (%APPDATA%\\Claude\\claude_desktop_config.json):
{
  "mcpServers": {
    "windows": {
      "command": "python",
      "args": ["C:\\path\\to\\win_admin_mcp.py"]
    }
  }
}
"""
import base64
import html
import io
import json
import os
import platform
import re
import struct
import subprocess
import sys
import tempfile
import time
import zlib

try:
    import winreg
except ImportError:
    winreg = None  # не Windows: сервер стартует, winreg-инструменты вернут ошибку

IS_WINDOWS = os.name == "nt"


def require_windows():
    if not IS_WINDOWS:
        raise RuntimeError("Этот инструмент доступен только на Windows")

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "win-admin-mcp"
SERVER_VERSION = "3.3.0"


# --------------------------------------------------------------------------- #
#  helpers
# --------------------------------------------------------------------------- #
def _decode(data):
    """Decode console output: UTF-8 if valid, else OEM (cp866 on Russian Windows)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp866", errors="replace")


def run_hidden(args, timeout=60):
    """Run a console command without flashing a window; return stdout."""
    r = subprocess.run(
        args, capture_output=True, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return _decode(r.stdout), _decode(r.stderr), r.returncode


def ps_json(command, timeout=60):
    """PowerShell command that must output JSON."""
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command], timeout)
    if code != 0 or not out.strip():
        raise RuntimeError(err.strip() or "PowerShell вернул пустой ответ")
    return json.loads(out)


def text_result(text):
    return {"content": [{"type": "text", "text": text}]}


def err_result(text):
    return {"content": [{"type": "text", "text": "Ошибка: " + text}], "isError": True}


# --------------------------------------------------------------------------- #
#  tools implementation
# --------------------------------------------------------------------------- #
def tool_get_system_info(args=None):
    ram = ""
    try:
        import ctypes
        class MEMSTAT(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64)]
        st = MEMSTAT()
        st.dwLength = ctypes.sizeof(MEMSTAT)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        ram = f"{st.ullTotalPhys // (1024**3)} GB RAM (свободно {st.ullAvailPhys // (1024**3)} GB)"
    except Exception:
        pass
    boot, _, _ = run_hidden(["powershell", "-NoProfile", "-Command",
                             "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString()"])
    return text_result(
        f"Компьютер: {platform.node()}\n"
        f"Пользователь: {os.getlogin()}\n"
        f"ОС: {platform.system()} {platform.release()} ({platform.version()})\n"
        f"CPU: {platform.processor()} ({os.cpu_count()} ядер)\n"
        f"RAM: {ram}\n"
        f"Python: {platform.python_version()}\n"
        f"Последняя загрузка: {boot.strip()}")


def tool_list_processes(args):
    require_windows()
    name_filter = (args.get("filter") or "").lower()
    limit = int(args.get("limit", 30))
    out, _, _ = run_hidden(["tasklist", "/fo", "csv", "/nh"])
    rows = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 5 and (not name_filter or name_filter in parts[0].lower()):
            rows.append(parts)
    rows = rows[:limit]
    if not rows:
        return text_result("Процессы не найдены.")
    lines = [f"{'PID':>7}  {'Память':>10}  Имя"]
    for p in rows:
        lines.append(f"{p[1]:>7}  {p[4]:>10}  {p[0]}")
    return text_result("\n".join(lines))


def tool_kill_process(args):
    require_windows()
    pid = args.get("pid")
    name = args.get("name")
    if pid:
        out, err, code = run_hidden(["taskkill", "/PID", str(pid), "/F"])
    elif name:
        out, err, code = run_hidden(["taskkill", "/IM", name, "/F"])
    else:
        return err_result("Укажите pid или name")
    return text_result(out.strip() or err.strip())


def tool_list_services(args):
    require_windows()
    name_filter = (args.get("filter") or "").lower()
    only_running = bool(args.get("only_running", False))
    data = ps_json("Get-Service | Select-Object Name, DisplayName, Status | ConvertTo-Json -Compress")
    if isinstance(data, dict):
        data = [data]
    rows = []
    for s in data:
        if name_filter and name_filter not in (s["Name"] or "").lower() \
                and name_filter not in (s["DisplayName"] or "").lower():
            continue
        if only_running and s["Status"] != 4:  # 4 = Running
            continue
        rows.append(s)
    rows = rows[:50]
    if not rows:
        return text_result("Службы не найдены.")
    status_map = {1: "Stopped", 2: "Starting", 3: "Stopping", 4: "Running",
                  5: "ContinuePending", 6: "PausePending", 7: "Paused"}
    lines = [f"{status_map.get(s['Status'], s['Status']):>8}  {s['Name']}  —  {s['DisplayName']}" for s in rows]
    return text_result(f"Найдено: {len(rows)}\n" + "\n".join(lines))


def tool_service_action(args):
    require_windows()
    name = args.get("name", "")
    action = args.get("action", "")
    if not name or action not in ("start", "stop", "restart"):
        return err_result("Нужны name и action (start|stop|restart)")
    if action == "restart":
        run_hidden(["sc", "stop", name], timeout=30)
        time.sleep(2)
        out, err, code = run_hidden(["sc", "start", name], timeout=30)
    else:
        out, err, code = run_hidden(["sc", action, name], timeout=30)
    return text_result((out or err).strip())


REG_SPOTS = []
if winreg is not None:
    REG_SPOTS = [
        ("HKCU Run", winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"),
        ("HKLM Run", winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ]
STARTUP_BACKUP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "startup_backup.json")


def tool_list_startup(args=None):
    require_windows()
    lines = []
    for spot_name, hive, path in REG_SPOTS:
        try:
            key = winreg.OpenKey(hive, path, 0, winreg.KEY_READ)
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                    lines.append(f"[{spot_name}] {name} = {value}")
                    i += 1
                except OSError:
                    break
            winreg.CloseKey(key)
        except OSError:
            continue
    # папка автозагрузки
    startup_dir = os.path.join(os.environ.get("APPDATA", ""),
                               r"Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(startup_dir):
        for f in os.listdir(startup_dir):
            lines.append(f"[Папка Startup] {f}")
    if os.path.exists(STARTUP_BACKUP):
        backup = json.load(open(STARTUP_BACKUP, encoding="utf-8"))
        for item in backup:
            lines.append(f"[ОТКЛЮЧЕНО, бэкап] {item['spot']} | {item['name']} = {item['value']}")
    return text_result("\n".join(lines) if lines else "Автозагрузка пуста.")


def tool_disable_startup(args):
    require_windows()
    name = args.get("name", "")
    if not name:
        return err_result("Укажите name (точное имя из list_startup)")
    for spot_name, hive, path in REG_SPOTS:
        try:
            key = winreg.OpenKey(hive, path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE)
            try:
                value, vtype = winreg.QueryValueEx(key, name)
            except OSError:
                winreg.CloseKey(key)
                continue
            backup = []
            if os.path.exists(STARTUP_BACKUP):
                backup = json.load(open(STARTUP_BACKUP, encoding="utf-8"))
            backup.append({"spot": spot_name, "hive": "HKCU" if hive == winreg.HKEY_CURRENT_USER else "HKLM",
                           "path": path, "name": name, "value": value, "vtype": vtype})
            json.dump(backup, open(STARTUP_BACKUP, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            winreg.DeleteValue(key, name)
            winreg.CloseKey(key)
            return text_result(f"«{name}» отключено и сохранено в бэкап (восстановимо).")
        except OSError:
            continue
    return err_result(f"«{name}» не найдено в автозагрузке")


def tool_enable_startup(args):
    require_windows()
    name = args.get("name", "")
    if not name:
        return err_result("Укажите name (точное имя из list_startup, секция «ОТКЛЮЧЕНО»)")
    if not os.path.exists(STARTUP_BACKUP):
        return err_result("Бэкап автозагрузки не найден: ни один элемент не отключался через disable_startup")
    backup = json.load(open(STARTUP_BACKUP, encoding="utf-8"))
    entry = None
    for item in backup:
        if item["name"] == name:
            entry = item
            break
    if entry is None:
        return err_result(f"«{name}» не найдено среди отключённых (смотрите list_startup, секция «ОТКЛЮЧЕНО»)")
    hive = winreg.HKEY_CURRENT_USER if entry["hive"] == "HKCU" else winreg.HKEY_LOCAL_MACHINE
    try:
        key = winreg.OpenKey(hive, entry["path"], 0, winreg.KEY_SET_VALUE)
        try:
            winreg.SetValueEx(key, entry["name"], 0, entry["vtype"], entry["value"])
        finally:
            winreg.CloseKey(key)
    except PermissionError:
        return err_result(f"Нужны права администратора для записи в {entry['hive']} (элемент «{name}»)")
    except OSError as exc:
        return err_result(str(exc))
    backup.remove(entry)
    if backup:
        json.dump(backup, open(STARTUP_BACKUP, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    else:
        os.remove(STARTUP_BACKUP)
    return text_result(f"«{name}» снова включено в автозагрузку ({entry['spot']}), запись убрана из бэкапа.")


def tool_run_powershell(args):
    require_windows()
    command = args.get("command", "")
    if not command:
        return err_result("Пустая команда")
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        timeout=int(args.get("timeout", 30)))
    result = (out + ("\nSTDERR:\n" + err if err.strip() else "")).strip()
    return text_result(f"[exit {code}]\n{result[:8000]}")


def tool_list_installed_programs(args):
    require_windows()
    name_filter = (args.get("filter") or "").lower()
    limit = int(args.get("limit", 50))
    found = []
    for hive, path in [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]:
        try:
            key = winreg.OpenKey(hive, path, 0, winreg.KEY_READ)
            i = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(key, i)
                    i += 1
                    try:
                        sub = winreg.OpenKey(key, sub_name, 0, winreg.KEY_READ)
                        try:
                            name, _ = winreg.QueryValueEx(sub, "DisplayName")
                        except OSError:
                            winreg.CloseKey(sub)
                            continue
                        try:
                            ver, _ = winreg.QueryValueEx(sub, "DisplayVersion")
                        except OSError:
                            ver = ""
                        winreg.CloseKey(sub)
                        if name and (not name_filter or name_filter in name.lower()):
                            found.append((name, ver))
                    except OSError:
                        continue
                except OSError:
                    break
            winreg.CloseKey(key)
        except OSError:
            continue
    found = sorted(set(found))[:limit]
    if not found:
        return text_result("Программы не найдены.")
    lines = [f"{n}  {v}" for n, v in found]
    return text_result(f"Найдено: {len(found)}\n" + "\n".join(lines))


def tool_list_recent_errors(args):
    require_windows()
    hours = int(args.get("hours", 24))
    limit = int(args.get("limit", 15))
    data = ps_json(
        f"Get-WinEvent -FilterHashtable @{{LogName='System','Application'; Level=2}} "
        f"-MaxEvents {limit} -ErrorAction SilentlyContinue | "
        f"Select-Object TimeCreated, Id, ProviderName, Message | ConvertTo-Json -Compress",
        timeout=45)
    if isinstance(data, dict):
        data = [data]
    lines = []
    for e in data or []:
        msg = (e.get("Message") or "").replace("\r\n", " ").replace("\n", " ")[:180]
        lines.append(f"[{e.get('TimeCreated','')}] {e.get('ProviderName','')} (ID {e.get('Id','')}): {msg}")
    return text_result("\n".join(lines) if lines else "Ошибок за период не найдено.")


def _bgr_dib_to_png(buf, width, height, row_size):
    """Кодирует top-down 24-битный BGR DIB-буфер в PNG (stdlib: zlib+struct)."""
    stride = width * 3
    raw = bytearray((stride + 1) * height)
    pos = 0
    for y in range(height):
        row = bytes(buf[y * row_size: y * row_size + stride])
        rgb = bytearray(stride)
        rgb[0::3] = row[2::3]  # R <- B
        rgb[1::3] = row[1::3]  # G
        rgb[2::3] = row[0::3]  # B <- R
        raw[pos] = 0  # filter type None
        raw[pos + 1: pos + 1 + stride] = rgb
        pos += stride + 1

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def tool_take_screenshot(args):
    require_windows()
    """Скриншот всего экрана в BMP-файл + PNG как MCP image content."""
    import ctypes
    from ctypes import wintypes
    path = args.get("path") or os.path.join(tempfile.gettempdir(), "win_admin_mcp_screen.bmp")
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.SetProcessDPIAware()
    width = user32.GetSystemMetrics(0)
    height = user32.GetSystemMetrics(1)
    hdesk = user32.GetDC(0)
    hdc = gdi32.CreateCompatibleDC(hdesk)
    hbmp = gdi32.CreateCompatibleBitmap(hdesk, width, height)
    gdi32.SelectObject(hdc, hbmp)
    SRCCOPY = 0x00CC0020
    gdi32.BitBlt(hdc, 0, 0, width, height, hdesk, 0, 0, SRCCOPY)
    # собираем DIB вручную
    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]
    bih = BITMAPINFOHEADER()
    bih.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bih.biWidth = width
    bih.biHeight = -height  # top-down
    bih.biPlanes = 1
    bih.biBitCount = 24
    bih.biCompression = 0
    row_size = (width * 3 + 3) & ~3
    size = row_size * height
    buf = (ctypes.c_ubyte * size)()
    gdi32.GetDIBits(hdc, hbmp, 0, height, buf, ctypes.byref(bih), 0)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc)
    user32.ReleaseDC(0, hdesk)
    with open(path, "wb") as fh:
        fh.write(b"BM")
        fh.write((54 + size).to_bytes(4, "little"))
        fh.write((0).to_bytes(4, "little"))
        fh.write((54).to_bytes(4, "little"))
        fh.write(bytes(bih))
        fh.write(bytes(buf))
    png = _bgr_dib_to_png(buf, width, height, row_size)
    meta = (f"Скриншот сохранён: {path} ({width}x{height}, BMP {size // 1024} КБ). "
            f"Также возвращён как image content (PNG, {len(png) // 1024} КБ) — "
            f"клиенты с поддержкой картинок покажут его изображением.")
    return {"content": [
        {"type": "text", "text": meta},
        {"type": "image", "data": base64.b64encode(png).decode("ascii"),
         "mimeType": "image/png"}]}


def tool_get_clipboard(args=None):
    require_windows()
    import ctypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(0):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return err_result("Не удалось открыть буфер обмена")
    try:
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.GetClipboardData.restype = ctypes.c_void_p
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return text_result("Буфер обмена пуст (или там не текст)")
        ptr = kernel32.GlobalLock(handle)
        text = ctypes.wstring_at(ptr)
        kernel32.GlobalUnlock(handle)
        return text_result(text[:4000])
    finally:
        user32.CloseClipboard()


def tool_set_clipboard(args):
    require_windows()
    import ctypes
    from ctypes import wintypes
    text = args.get("text", "")
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    data = (text + "\0").encode("utf-16-le")
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    ptr = kernel32.GlobalLock(handle)
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(handle)
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    if not user32.OpenClipboard(0):
        return err_result("Не удалось открыть буфер обмена")
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        user32.CloseClipboard()
    return text_result(f"В буфере обмена: {len(text)} символов")


def tool_lock_workstation(args=None):
    require_windows()
    import ctypes
    ctypes.windll.user32.LockWorkStation()
    return text_result("Рабочая станция заблокирована")


def tool_shutdown_pc(args):
    require_windows()
    seconds = int(args.get("seconds", 60))
    restart = bool(args.get("restart", False))
    flag = "/r" if restart else "/s"
    out, err, _ = run_hidden(["shutdown", flag, "/t", str(seconds)])
    hint = f"Отмена: shutdown /a (или tool cancel_shutdown)"
    return text_result(f"ПК {'перезагрузится' if restart else 'выключится'} через {seconds} сек. {hint}")


def tool_cancel_shutdown(args=None):
    require_windows()
    out, err, _ = run_hidden(["shutdown", "/a"])
    return text_result("Запланированное выключение отменено")


def tool_task_action(args):
    require_windows()
    action = (args.get("action") or "list").lower()
    if action == "list":
        name_filter = (args.get("filter") or "").lower()
        out, _, _ = run_hidden(["schtasks", "/query", "/fo", "csv", "/nh"], timeout=60)
        rows = []
        for line in out.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and (not name_filter or name_filter in parts[0].lower()):
                rows.append(parts)
            if len(rows) >= 50:
                break
        if not rows:
            return text_result("Задачи не найдены.")
        lines = [f"{r[0]}  —  {r[1]}" for r in rows]
        return text_result(f"Задачи планировщика ({len(rows)}):\n" + "\n".join(lines))
    name = (args.get("name") or "").strip()
    if action not in ("run", "end", "enable", "disable"):
        return err_result("action: list|run|end|enable|disable")
    if not name:
        return err_result(f"Укажите name (точное имя задачи из action=list) для action={action}")
    if action == "run":
        cmd = ["schtasks", "/Run", "/TN", name]
    elif action == "end":
        cmd = ["schtasks", "/End", "/TN", name]
    else:
        cmd = ["schtasks", "/Change", "/TN", name, "/ENABLE" if action == "enable" else "/DISABLE"]
    out, err, code = run_hidden(cmd, timeout=30)
    result = (out or err).strip()
    if code != 0:
        return err_result(f"schtasks завершился с кодом {code}: {result}")
    return text_result(f"action={action} для «{name}» выполнен\n{result}")


def tool_get_battery_status(args=None):
    require_windows()
    try:
        data = ps_json("Get-CimInstance Win32_Battery | Select-Object Name, EstimatedChargeRemaining, BatteryStatus | ConvertTo-Json -Compress")
    except RuntimeError:
        return text_result("Батарея не обнаружена (стационарный ПК?)")
    if isinstance(data, dict):
        data = [data]
    status = {1: "От батареи", 2: "От сети", 3: "Полный заряд", 4: "Низкий", 5: "Критический"}
    lines = [f"{b['Name']}: {b['EstimatedChargeRemaining']}%, {status.get(b['BatteryStatus'], b['BatteryStatus'])}"
             for b in data or []]
    return text_result("\n".join(lines) if lines else "Батарея не обнаружена")


def tool_get_gpu_info(args=None):
    require_windows()
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, @{n='MemoryGB';e={[math]::Round($_.AdapterRAM/1GB,1)}}, VideoModeDescription, Status | Format-List | Out-String -Width 200"],
        timeout=30)
    if code != 0 or not out.strip():
        return err_result("Не удалось получить данные GPU: " + err.strip()[:300])
    return text_result(out.strip())


def tool_get_cpu_load(args=None):
    require_windows()
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "$cpu=(Get-CimInstance Win32_Processor).LoadPercentage; "
         "$os=Get-CimInstance Win32_OperatingSystem; "
         "$total=[math]::Round($os.TotalVisibleMemorySize/1MB,1); "
         "$free=[math]::Round($os.FreePhysicalMemory/1MB,1); "
         "$used=$total-$free; $pct=[math]::Round($used/$total*100,0); "
         "$top=Get-Process | Sort-Object CPU -Descending | Select-Object -First 5 Name, Id, @{n='CPU_s';e={[math]::Round($_.CPU,1)}} | Format-Table -AutoSize | Out-String -Width 120; "
         "Write-Output ('CPU load: ' + $cpu + '%'); "
         "Write-Output ('RAM: ' + $used + ' / ' + $total + ' GB (' + $pct + '%)'); "
         "Write-Output ''; Write-Output 'Top by CPU time:'; Write-Output $top"],
        timeout=30)
    if code != 0 or not out.strip():
        return err_result("Не удалось получить загрузку: " + err.strip()[:300])
    return text_result(out.strip())


def tool_list_windows_updates(args=None):
    require_windows()
    out1, _, _ = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
         "Get-HotFix | Sort-Object InstalledOn -Descending | Select-Object -First 10 HotFixID, Description, InstalledOn | Format-Table -AutoSize | Out-String -Width 150"],
        timeout=30)
    out2, err2, code2 = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
         "try { $s=(New-Object -ComObject Microsoft.Update.Session).CreateUpdateSearcher(); "
         "$r=$s.Search('IsInstalled=0 and IsHidden=0'); "
         "Write-Output ('Pending updates: ' + $r.Updates.Count); "
         "$r.Updates | Select-Object -First 15 | ForEach-Object { Write-Output (' - ' + $_.Title) } } "
         "catch { Write-Output ('WU query failed: ' + $_.Exception.Message) }"],
        timeout=90)
    return text_result("=== Последние установленные (10) ===\n" + out1.strip() +
                       "\n\n=== Ожидающие установки ===\n" + out2.strip())


def tool_windows_update_scan(args=None):
    require_windows()
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
         "$comOk = $false; "
         "try { (New-Object -ComObject Microsoft.Update.AutoUpdate).DetectNow(); $comOk = $true } "
         "catch { Write-Output ('COM_ERR: ' + $_.Exception.Message) }; "
         "Write-Output ('COM_OK: ' + $comOk); "
         "$usoOk = $false; "
         "try { Start-Process usoclient -ArgumentList 'StartScan' -WindowStyle Hidden -ErrorAction Stop; $usoOk = $true } "
         "catch { Write-Output ('USO_ERR: ' + $_.Exception.Message) }; "
         "Write-Output ('USO_OK: ' + $usoOk)"],
        timeout=15)
    com_ok = "COM_OK: True" in out
    uso_ok = "USO_OK: True" in out
    com_err = next((l[len("COM_ERR: "):].strip() for l in out.splitlines()
                    if l.startswith("COM_ERR:")), "")
    uso_err = next((l[len("USO_ERR: "):].strip() for l in out.splitlines()
                    if l.startswith("USO_ERR:")), "")
    hint = "Результаты появятся в list_windows_updates в течение нескольких минут."
    if com_ok and uso_ok:
        return text_result(
            "Сканирование Windows Update запущено в фоне "
            "(COM DetectNow + usoclient StartScan). " + hint)
    if uso_ok:
        return text_result(
            f"COM-вызов DetectNow не удался ({com_err or 'без деталей'}), "
            f"но usoclient StartScan запущен — сканирование должно стартовать. " + hint)
    if com_ok:
        return text_result(
            f"Сканирование запущено через COM DetectNow; "
            f"usoclient не стартовал ({uso_err or 'без деталей'}). " + hint)
    return err_result(
        "Не удалось запустить сканирование: "
        f"COM DetectNow: {com_err or 'ошибка'}; usoclient: {uso_err or 'ошибка'}")


_REPORT_QUERIES = {
    "services":
        "Get-Service | Select-Object Name, DisplayName, Status, StartType | "
        "ConvertTo-Json -Compress",
    "processes":
        "Get-Process | Sort-Object CPU -Descending | "
        "Select-Object -First 100 Name, Id, CPU, WorkingSet64 | ConvertTo-Json -Compress",
    "startup":
        "Get-CimInstance Win32_StartupCommand | "
        "Select-Object Name, Command, Location, User | ConvertTo-Json -Compress",
    "programs":
        "Get-ItemProperty "
        "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*, "
        "HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* | "
        "Where-Object { $_.DisplayName } | "
        "Select-Object DisplayName, DisplayVersion, Publisher, InstallDate | "
        "ConvertTo-Json -Compress",
    "updates":
        "Get-HotFix | Sort-Object InstalledOn -Descending | "
        "Select-Object HotFixID, Description, InstalledOn | ConvertTo-Json -Compress",
    "system":
        "$cs = Get-CimInstance Win32_ComputerSystem; "
        "$os = Get-CimInstance Win32_OperatingSystem; "
        "[PSCustomObject]@{ Manufacturer = $cs.Manufacturer; Model = $cs.Model; "
        "OS = $os.Caption; Version = $os.Version; LastBoot = $os.LastBootUpTime; "
        "TotalRAMGB = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1) } | "
        "ConvertTo-Json -Compress",
    "errors":
        "try { Get-WinEvent -FilterHashtable @{LogName='Application','System'; Level=2} "
        "-MaxEvents 50 -ErrorAction Stop | "
        "Select-Object TimeCreated, LogName, ProviderName, Id, "
        "@{n='Message';e={ $m = ($_.Message -replace '\\r?\\n', ' '); "
        "if ($m.Length -gt 300) { $m.Substring(0, 300) } else { $m } }} | "
        "ConvertTo-Json -Compress } catch { '[]' }",
}


def _render_html_report(report, rows):
    """Минимальная самодостаточная тёмная HTML-страница с таблицей."""
    esc = html.escape
    title = f"win-admin-mcp report: {report}"
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{esc(title)}</title>",
        "<style>"
        "body{background:#14161a;color:#e6e6e6;font-family:'Segoe UI',Arial,sans-serif;margin:24px}"
        "h1{font-size:20px;color:#7ab8ff}p{color:#9aa0a6;font-size:13px}"
        "table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #333;padding:6px 10px;text-align:left;font-size:13px;vertical-align:top}"
        "th{background:#1f2329}"
        "tr:nth-child(even){background:#1a1d22}"
        "td{white-space:pre-wrap;word-break:break-word}"
        "</style>",
        "</head><body>",
        f"<h1>{esc(title)}</h1>",
        f"<p>Generated {esc(time.strftime('%Y-%m-%d %H:%M:%S'))} by win-admin-mcp, "
        f"rows: {len(rows)}</p>",
    ]
    if not rows:
        parts.append("<p>No data.</p>")
    else:
        cols = list(rows[0].keys())
        parts.append("<table><thead><tr>"
                     + "".join(f"<th>{esc(str(c))}</th>" for c in cols)
                     + "</tr></thead><tbody>")
        for row in rows:
            cells = []
            for c in cols:
                v = row.get(c)
                cells.append("<td>" + esc("" if v is None else str(v)) + "</td>")
            parts.append("<tr>" + "".join(cells) + "</tr>")
        parts.append("</tbody></table>")
    parts.append("</body></html>")
    return "\n".join(parts)


def tool_export_report(args):
    require_windows()
    report = (args.get("report") or "").strip().lower()
    fmt = (args.get("format") or "html").strip().lower()
    if report not in _REPORT_QUERIES:
        return err_result(
            f"Неизвестный тип отчёта: «{report or '(пусто)'}». "
            f"Доступны: {', '.join(sorted(_REPORT_QUERIES))}")
    if fmt not in ("html", "json"):
        return err_result("Параметр format должен быть html или json")
    path = (args.get("path") or "").strip()
    if not path:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        ext = "html" if fmt == "html" else "json"
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            f"report_{report}_{stamp}.{ext}")
    try:
        data = ps_json(_REPORT_QUERIES[report], timeout=120)
    except Exception as exc:
        return err_result(f"Не удалось собрать данные отчёта «{report}»: {exc}")
    if isinstance(data, dict):
        data = [data]
    elif data is None:
        data = []
    if fmt == "json":
        content = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        content = _render_html_report(report, data)
    try:
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError as exc:
        return err_result(f"Не удалось записать файл {path}: {exc}")
    size = os.path.getsize(path)
    return text_result(
        f"Отчёт «{report}» сохранён: {path}\n"
        f"Строк: {len(data)}, формат: {fmt}, размер: {size} байт.")


def tool_list_env_vars(args):
    require_windows()
    action = args.get("action", "get")
    name = args.get("name", "").strip()
    if action == "get":
        name_filter = name.lower()
        lines = []
        for k in sorted(os.environ):
            if not name_filter or name_filter in k.lower():
                lines.append(f"{k}={os.environ[k]}")
        if not lines:
            return text_result(f"Переменная '{name}' не найдена" if name_filter else "Переменных нет")
        return text_result(f"Переменные окружения ({len(lines)}):\n" + "\n".join(lines[:100]))
    # set
    value = args.get("value", "")
    if not name:
        return err_result("Нужен параметр name для установки")
    out, err, code = run_hidden(["setx", name, value], timeout=15)
    if code != 0:
        return err_result("setx не удался: " + (err.strip() or out.strip())[:300])
    return text_result(f"Переменная {name} установлена (user scope, действует в новых процессах)")


def tool_get_startup_impact(args=None):
    require_windows()
    entries = []
    for spot_name, hive, path in REG_SPOTS:
        try:
            key = winreg.OpenKey(hive, path, 0, winreg.KEY_READ)
            i = 0
            while True:
                try:
                    nm, value, _ = winreg.EnumValue(key, i)
                    i += 1
                    exe = value.strip().strip('"').split('"')[0]
                    size_mb = 0.0
                    try:
                        if os.path.isfile(exe):
                            size_mb = os.stat(exe).st_size / (1024 * 1024)
                    except OSError:
                        pass
                    entries.append((spot_name, nm, exe, size_mb))
                except OSError:
                    break
            winreg.CloseKey(key)
        except OSError:
            pass
    startup_dir = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(startup_dir):
        for f in os.listdir(startup_dir):
            fp = os.path.join(startup_dir, f)
            try:
                entries.append(("Startup folder", f, fp, os.stat(fp).st_size / (1024 * 1024)))
            except OSError:
                entries.append(("Startup folder", f, fp, 0.0))
    if not entries:
        return text_result("Автозагрузка пуста")
    entries.sort(key=lambda x: -x[3])
    lines = [f"Автозагрузка по размеру файлов ({len(entries)} элементов):"]
    for spot, nm, exe, mb in entries[:40]:
        size_s = f"{mb:8.1f} MB" if mb else "     —   "
        lines.append(f"{size_s}  {nm}  ({spot})")
    lines.append("\nОтключить: disable_startup с точным именем из второй колонки")
    return text_result("\n".join(lines))


def tool_defender_status(args):
    require_windows()
    ps = (
        "$s = Get-MpComputerStatus; @{"
        "service=$s.AMServiceEnabled;"
        "rtp=$s.RealTimeProtectionEnabled;"
        "av=$s.AntivirusEnabled;"
        "mode=$s.AMRunningMode;"
        "sigver=$s.AntivirusSignatureVersion;"
        "sigage=[math]::Round(((Get-Date)-$s.AntivirusSignatureLastUpdated).TotalDays,1);"
        "sigdate=$s.AntivirusSignatureLastUpdated.ToString('yyyy-MM-dd HH:mm');"
        "quick=if($s.QuickScanEndTime -and $s.QuickScanEndTime.Year -gt 2000)"
        "{$s.QuickScanEndTime.ToString('yyyy-MM-dd HH:mm')}else{'никогда'};"
        "full=if($s.FullScanEndTime -and $s.FullScanEndTime.Year -gt 2000)"
        "{$s.FullScanEndTime.ToString('yyyy-MM-dd HH:mm')}else{'никогда'}"
        "} | ConvertTo-Json -Compress")
    try:
        st = ps_json(ps, timeout=30)
    except Exception as e:
        return err_result(
            "Get-MpComputerStatus не удался (Defender отсутствует/отключён "
            f"или нужны права): {str(e)[:300]}")

    def onoff(v):
        return "вкл" if v else "ВЫКЛ"

    lines = [
        f"Служба Defender: {onoff(st.get('service'))}",
        f"Защита в реальном времени: {onoff(st.get('rtp'))}",
        f"Антивирусный модуль: {onoff(st.get('av'))}",
        f"Режим: {st.get('mode') or 'неизвестен'}",
        f"Сигнатуры: {st.get('sigver')} от {st.get('sigdate')} "
        f"({st.get('sigage')} дн. назад)",
        f"Последнее быстрое сканирование: {st.get('quick')}",
        f"Последнее полное сканирование: {st.get('full')}",
    ]
    if args.get("quick_scan"):
        out, err, code = run_hidden(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Start-MpScan -ScanType QuickScan"], timeout=30)
        if code == 0:
            lines.append("\nБыстрое сканирование запущено в фоне "
                         "(длится минуты, статус - повторным вызовом)")
        else:
            lines.append(f"\nНе удалось запустить сканирование: "
                         f"{(err.strip() or out.strip())[:300]}")
    return text_result("\n".join(lines))


def tool_power_plan(args):
    require_windows()
    out, err, code = run_hidden(["powercfg", "/list"], timeout=20)
    if code != 0:
        return err_result("powercfg не удался: " + (err.strip() or out.strip())[:300])
    plans = []
    for line in out.splitlines():
        m = re.search(
            r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
            r"\s+\((.+?)\)\s*(\*)?\s*$", line.strip())
        if m:
            plans.append((m.group(1), m.group(2), bool(m.group(3))))
    if not plans:
        return text_result("Схемы питания не распознаны:\n" + out.strip()[:500])
    set_plan = (args.get("set") or "").strip()
    if set_plan:
        target = None
        for guid, name, active in plans:
            if set_plan.lower() == guid.lower() or set_plan.lower() in name.lower():
                target = (guid, name)
                break
        if not target:
            names = ", ".join(n for _, n, _ in plans)
            return err_result(f"Схема «{set_plan}» не найдена. Доступные: {names}")
        out2, err2, code2 = run_hidden(
            ["powercfg", "/setactive", target[0]], timeout=20)
        if code2 != 0:
            return err_result("Не удалось переключить: "
                              + (err2.strip() or out2.strip())[:300])
        return text_result(f"Активная схема питания: {target[1]}")
    lines = ["Схемы питания:"]
    for guid, name, active in plans:
        mark = "  <- активна" if active else ""
        lines.append(f"  {name} ({guid}){mark}")
    lines.append("\nПереключить: power_plan с параметром set (имя или GUID)")
    return text_result("\n".join(lines))


# --------------------------------------------------------------------------- #
#  tools schema
# --------------------------------------------------------------------------- #
TOOLS = [
    {"name": "get_gpu_info", "description": "Show graphics adapter details: name, driver version, video memory, current resolution mode and status (Win32_VideoController). Use when the user asks about their GPU or graphics driver. Do NOT use for CPU or RAM questions (use get_system_info or get_cpu_load) nor for capturing the screen (use take_screenshot). Returns: a property list per adapter; a clear error when the WMI query fails.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_cpu_load", "description": "Live load snapshot: current CPU usage percent, RAM used/total, and the top-5 processes by accumulated CPU time. Use when the PC feels slow right now and the user asks what is loading the machine. Do NOT use for a full process inventory (use list_processes) or hardware specs (use get_system_info). Returns: two metric lines plus a small top-5 table; a clear error when the WMI query fails.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_windows_updates", "description": "Show Windows Update status: the 10 most recently installed hotfixes and the list of pending updates (via the WU COM API, may take up to a minute). Use when the user asks about system updates or missing patches. Do NOT use to install or hide updates - this tool is strictly read-only. Returns: two sections - the installed hotfixes table and up to 15 pending titles; when the WU API is unreachable the pending section reports the failure inline instead of failing.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_env_vars", "description": "Get or set Windows environment variables. action='get' (default) lists variables, optionally filtered by 'name' substring (up to 100 rows). action='set' writes a user-scope variable via setx (requires 'name' and 'value') and affects NEW processes only - already-running programs keep their old environment. Use for PATH/JAVA_HOME style questions. Do NOT use to read machine-scope variables or those of another user - get shows the current process environment only. Returns: for get - 'name=value' lines with a count, or a not-found message when the filter matches nothing; for set - a confirmation, or the setx error text when it fails (e.g. value over 1024 chars).",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["get", "set"], "description": "get (default) or set"},
         "name": {"type": "string", "description": "variable name; filter for get, target for set"},
         "value": {"type": "string", "description": "value to write (required for set)"}}}},
    {"name": "get_startup_impact", "description": "Rank autostart entries by on-disk file size to spot heavy programs slowing the boot: registry Run keys plus the Startup folder, largest first. Unlike list_startup (plain inventory), this adds per-entry file size. Use when the user complains about slow boot and wants to know what to trim. Do NOT use to actually remove entries - call disable_startup with the exact name from the second column. Returns: size plus name per line (up to 40) with a footer reminder how to disable; an 'autostart is empty' message when no entries exist.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_system_info", "description": "Get system information: computer and user name, OS version, CPU model and core count, total/free RAM, last boot time. Use when the user asks what computer or hardware they have. Do NOT use for GPU details (use get_gpu_info), live load (use get_cpu_load) or disk space (that lives in win-toolkit-mcp). Returns: one key-value line per spec; a missing value shows as an empty field rather than failing.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_processes", "description": "List running Windows processes with PID and memory usage. Optional 'filter' narrows by name substring; 'limit' caps rows (default 30). Use when the user asks what is running, what eats RAM, or before killing a process. Do NOT use for installed-but-not-running software (use list_installed_programs) or for live CPU percentages (use get_cpu_load). Returns: a table with PID, memory and name columns; a not-found message when the filter matches nothing.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring to match against process names"},
         "limit": {"type": "number", "description": "max rows to return (default 30)"}}}},
    {"name": "kill_process", "description": "Forcefully terminate a Windows process by PID or image name (taskkill /F). Destructive: always confirm with the user first. Get candidates from list_processes. Do NOT use for Windows services (use service_action) or scheduled tasks (use task_action) - killing a service process can destabilize the system. Requires 'pid' or 'name'; when both are given, pid wins. Returns: the taskkill output - a success line per terminated process, or its not-found / access-denied message.",
     "inputSchema": {"type": "object", "properties": {
         "pid": {"type": "number", "description": "process ID from list_processes"}, "name": {"type": "string", "description": "image name like notepad.exe - kills all matching processes"}}}},
    {"name": "list_services", "description": "List Windows services with service name, display name and status (Running/Stopped/...), up to 50 rows. Optional text filter matches name or display name; only_running=true hides stopped ones. Use for service inventory. Do NOT use to CHANGE a service (use service_action) or for autostart programs (use list_startup). Returns: a count plus one line per service - status, name and display name; a not-found message when nothing matches.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring filter, case-insensitive"},
         "only_running": {"type": "boolean", "description": "true = only Running services"}}}},
    {"name": "service_action", "description": "Start, stop or restart a Windows service by its short name (e.g. spooler, wuauserv) via sc.exe. Use when the user asks to restart a service like the print spooler; get exact short names from list_services. Do NOT use for scheduled tasks (use task_action) or regular processes (use kill_process). Returns: the sc.exe status output confirming the new state; the raw sc error text when the name is wrong or administrator rights are missing.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "service short name, e.g. spooler, wuauserv"},
         "action": {"type": "string", "enum": ["start", "stop", "restart"], "description": "action to perform on the service"}},
         "required": ["name", "action"]}},
    {"name": "list_startup", "description": "List Windows autostart entries: registry Run keys (HKCU and HKLM) plus the Startup folder, including entries previously disabled by this server (shown in a backup section). Use when the user asks why the PC boots slowly or what starts with Windows. Do NOT use for services (use list_services) or scheduled tasks (use task_action list); for per-entry file sizes use get_startup_impact. Returns: one '[source] name = command' line per entry, or an 'autostart is empty' message.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "disable_startup", "description": "Disable an autostart entry by exact name from list_startup. Reversible: the registry value is backed up to startup_backup.json before removal, so nothing is lost. Use to speed up boot; confirm with the user first. Do NOT use for scheduled tasks (use task_action disable) or services (use service_action). To bring an entry back use enable_startup. Returns: a confirmation naming the disabled entry; a clear not-found error when the name matches no autostart entry.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "exact entry name as shown by list_startup"}},
         "required": ["name"]}},
    {"name": "enable_startup", "description": "Re-enable an autostart entry previously disabled with disable_startup: restores the exact registry value (hive, path, name, type) from startup_backup.json and removes it from the backup list. Mutating counterpart of disable_startup. Use when the user wants to undo a startup disablement; for the current inventory including disabled entries use list_startup. Output: a confirmation line; a clear error when the name is not among the disabled entries or admin rights are missing for HKLM.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "exact entry name from the disabled section of list_startup"}},
         "required": ["name"]}},
    {"name": "run_powershell", "description": "Run an arbitrary PowerShell command and return its stdout/stderr and exit code. Powerful escape hatch for any Windows administration task not covered by other tools. Prefer the dedicated tools when they fit - they are safer and return cleaner output. Confirm destructive commands with the user. Returns: '[exit N]' plus the output truncated to 8000 chars, with a STDERR section when present; on timeout the process is killed and an error returned.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string", "description": "PowerShell command line, e.g. Get-Date"}, "timeout": {"type": "number", "description": "max seconds to wait (default 30)"}},
         "required": ["command"]}},
    {"name": "list_installed_programs", "description": "List installed programs with name and version from the Windows registry uninstall keys (HKLM + HKCU, both 32/64-bit views). Optional 'filter' matches a name substring; 'limit' caps the list (default 50, extra entries are silently truncated, raise it to see more). Read-only inventory tool - it cannot uninstall anything; use run_powershell for that. Compare with list_processes (running processes, not installed software). Returns: a count plus one 'name version' line per program; a not-found message when nothing matches.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring to match against program names"}, "limit": {"type": "number", "description": "max entries to return (default 50)"}}}},
    {"name": "list_recent_errors", "description": "Read recent error-level entries from the Windows event logs (System and Application) with timestamp, provider name and message. Use for troubleshooting crashes, failed services and driver issues. Do NOT use for a specific third-party app's own log files or for real-time monitoring - this is a snapshot of the recent past. Example: 'hours'=24, 'limit'=10 returns the 10 newest errors from the last day. Returns: one line per event, e.g. [time] Provider (ID): message, with messages truncated to 180 chars; a 'no errors in period' message when the logs are clean.",
     "inputSchema": {"type": "object", "properties": {
         "hours": {"type": "number", "description": "look back this many hours (default 24)"}, "limit": {"type": "number", "description": "max events to return (default 15)"}}}},
    {"name": "take_screenshot", "description": "Capture the entire primary monitor (pure ctypes WinAPI, no dependencies). Saves the shot as a BMP file - optional 'path' sets the output file, default is %TEMP%/win_admin_mcp_screen.bmp - AND returns the image inline as MCP image content (base64 PNG, mimeType image/png) so clients with image support can display it directly; text-only clients still see the metadata block. Use when the user asks to see or check their screen. Output: a text block with the saved file path, resolution and sizes, followed by an image content block; errors only on non-Windows systems or display access failure.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "absolute output path for the BMP file (default %TEMP%/win_admin_mcp_screen.bmp)"}}}},
    {"name": "get_clipboard", "description": "Read the current text content of the Windows clipboard (up to 4000 characters). Read counterpart of set_clipboard. Do NOT use for clipboard history, images or files copied in Explorer - only the current text payload is accessible. Returns: the text; a clear message when the clipboard is empty or holds non-text data; retries briefly if the clipboard is momentarily locked, then a clear error.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "set_clipboard", "description": "Copy the given text to the Windows clipboard so the user can paste it anywhere (Ctrl+V). Write counterpart of get_clipboard. Do NOT use for files, images or rich formats - plain Unicode text only. Returns: a confirmation with the character count; a clear error if the clipboard is locked by another application.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "description": "text to place on the clipboard"}}, "required": ["text"]}},
    {"name": "lock_workstation", "description": "Lock the Windows workstation immediately (like Win+L). Use when the user asks to lock or secure the PC. Do NOT use to shut down (use shutdown_pc) - the session stays alive and all programs keep running behind the lock screen. Returns: a confirmation line; the user will need to sign in again.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "shutdown_pc", "description": "Shut down or restart the PC after N seconds (default 60; restart=true reboots instead of powering off). Destructive: always confirm with the user first. Use when the user asks to power off or reboot, optionally delayed so they can finish their work. Can be cancelled with cancel_shutdown. Returns: a confirmation with the action, the delay and a hint how to cancel; the actual power action is performed by Windows when the timer expires.",
     "inputSchema": {"type": "object", "properties": {
         "seconds": {"type": "number", "description": "delay before power action (default 60)"}, "restart": {"type": "boolean", "description": "true = restart, false = power off"}}}},
    {"name": "cancel_shutdown", "description": "Cancel a pending shutdown or restart scheduled with shutdown_pc (shutdown /a). Use when the user changes their mind after a shutdown was scheduled. Returns: a confirmation line; harmless when nothing was scheduled - the tool does not distinguish that case.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "task_action", "description": "Manage Windows Task Scheduler entries (schtasks). action='list' (default) lists tasks with name and next run time - optional 'filter' narrows by name substring, e.g. 'Google'; use it to audit background activity, updaters and telemetry tasks. The other actions MUTATE task state and require 'name' (exact task name from the list): 'run' starts a task now (schtasks /Run), 'end' stops a running task (schtasks /End), 'enable'/'disable' toggle a task (schtasks /Change /ENABLE|/DISABLE). Use 'run' to trigger a maintenance task on demand, 'disable' for telemetry the user asked to silence - confirm with the user first. Output: for list - one 'name - next run time' line per task; for mutations - the schtasks confirmation, or a clear error with the exit code when the task name does not exist or rights are insufficient.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "run", "end", "enable", "disable"], "description": "list (default, read-only) or a mutating action: run/end/enable/disable"},
         "name": {"type": "string", "description": "exact task name from action=list, required for run/end/enable/disable"},
         "filter": {"type": "string", "description": "substring filter for action=list, case-insensitive"}}}},
    {"name": "get_battery_status", "description": "Show battery charge percentage and status (charging/on battery) for laptops. Use when the user asks about battery life or charge level. Do NOT use for per-app power consumption - Windows does not expose that per process. Returns: one 'name: NN%, status' line per battery; a clear message when no battery is present (desktop PCs).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "windows_update_scan", "description": "Trigger a Windows Update scan in the background (COM Microsoft.Update.AutoUpdate.DetectNow plus usoclient StartScan) and return immediately - it does NOT wait for the scan to finish. Use when the user asks to check for updates and the pending list in list_windows_updates looks stale. Do NOT use to list updates - use list_windows_updates; this tool only triggers the scan and returns immediately. Returns: a confirmation naming which trigger mechanisms fired; if the COM call fails (e.g. blocked by policy) the usoclient attempt is still reported honestly; an error only when both mechanisms fail.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "export_report", "description": "Export a system report and WRITE it to a file on disk (mutating: creates or overwrites a file). Seven report types: services, processes, startup, programs, updates, system, errors. Use when the user wants a snapshot saved as a shareable file instead of read in chat. Do NOT use for disk or duplicate-file reports - use win-toolkit-mcp instead. format 'html' (default) produces a minimal self-contained dark HTML page with a table; 'json' produces pretty-printed JSON. Default path is report_<report>_<YYYYMMDD_HHMMSS>.<ext> next to the server script; pass 'path' to override. Returns: a confirmation with the file path, row count and byte size; a clear error when data gathering fails or the file is not writable.",
     "inputSchema": {"type": "object", "properties": {
         "report": {"type": "string", "enum": ["services", "processes", "startup", "programs", "updates", "system", "errors"], "description": "which report to export"},
         "format": {"type": "string", "enum": ["html", "json"], "description": "output format (default html)"},
         "path": {"type": "string", "description": "output file path; default report_<report>_<timestamp> next to the server script"}},
         "required": ["report"]}},
    {"name": "defender_status", "description": "Report Windows Defender antivirus state via Get-MpComputerStatus: service/running mode, real-time protection, antivirus module, signature version with age in days, and last quick/full scan timestamps. Use when the user asks whether the PC is protected or why something was blocked. Do NOT use for third-party antivirus products - this only sees Microsoft Defender; for a broader security overview use export_report. With quick_scan=true it additionally starts a background quick scan (Start-MpScan) and reports whether the launch succeeded - the scan itself takes minutes and its result is NOT awaited. Returns: status lines; a clear error when Defender is absent, replaced by another AV or the query is denied.",
     "inputSchema": {"type": "object", "properties": {
         "quick_scan": {"type": "boolean", "description": "also start a background quick scan (default false = status only)"}}}},
    {"name": "power_plan", "description": "List Windows power schemes (powercfg /list) with the active one marked, and optionally switch the active scheme by passing 'set' with a name substring or GUID (e.g. 'High performance' / 'Высокая производительность'). Use to inspect or change power behavior, e.g. before a long render or on battery. Do NOT use for battery charge info (use get_battery_status) or shutdown/reboot actions (use shutdown_pc). Switching takes effect immediately for the current session; it persists across reboots. Returns: the scheme list with GUIDs and '<- активна' marker, or a confirmation of the new active scheme; an error naming the available schemes when 'set' matches nothing.",
     "inputSchema": {"type": "object", "properties": {
         "set": {"type": "string", "description": "scheme name substring or GUID to activate, e.g. High performance"}}}},
]

# MCP annotations: помогают клиенту понять безопасность инструментов
_ANNOTATIONS = {
    "get_gpu_info": {"readOnlyHint": True, "destructiveHint": False},
    "get_cpu_load": {"readOnlyHint": True, "destructiveHint": False},
    "list_windows_updates": {"readOnlyHint": True, "destructiveHint": False},
    "list_env_vars": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "get_startup_impact": {"readOnlyHint": True, "destructiveHint": False},
    "get_system_info": {"readOnlyHint": True, "destructiveHint": False},
    "list_processes": {"readOnlyHint": True, "destructiveHint": False},
    "kill_process": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "list_services": {"readOnlyHint": True, "destructiveHint": False},
    "service_action": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "list_startup": {"readOnlyHint": True, "destructiveHint": False},
    "disable_startup": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "enable_startup": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    "run_powershell": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    "list_installed_programs": {"readOnlyHint": True, "destructiveHint": False},
    "list_recent_errors": {"readOnlyHint": True, "destructiveHint": False},
    "take_screenshot": {"readOnlyHint": False, "destructiveHint": False},
    "get_clipboard": {"readOnlyHint": True, "destructiveHint": False},
    "set_clipboard": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "lock_workstation": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "shutdown_pc": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "cancel_shutdown": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "task_action": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    "get_battery_status": {"readOnlyHint": True, "destructiveHint": False},
    "windows_update_scan": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "export_report": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "defender_status": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "power_plan": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
}

for _tool in TOOLS:
    _tool["annotations"] = _ANNOTATIONS.get(
        _tool["name"], {"readOnlyHint": True, "destructiveHint": False})

HANDLERS = {
    "get_gpu_info": tool_get_gpu_info,
    "get_cpu_load": tool_get_cpu_load,
    "list_windows_updates": tool_list_windows_updates,
    "list_env_vars": tool_list_env_vars,
    "get_startup_impact": tool_get_startup_impact,
    "get_system_info": tool_get_system_info,
    "list_processes": tool_list_processes,
    "kill_process": tool_kill_process,
    "list_services": tool_list_services,
    "service_action": tool_service_action,
    "list_startup": tool_list_startup,
    "disable_startup": tool_disable_startup,
    "enable_startup": tool_enable_startup,
    "run_powershell": tool_run_powershell,
    "list_installed_programs": tool_list_installed_programs,
    "list_recent_errors": tool_list_recent_errors,
    "take_screenshot": tool_take_screenshot,
    "get_clipboard": tool_get_clipboard,
    "set_clipboard": tool_set_clipboard,
    "lock_workstation": tool_lock_workstation,
    "shutdown_pc": tool_shutdown_pc,
    "cancel_shutdown": tool_cancel_shutdown,
    "task_action": tool_task_action,
    "get_battery_status": tool_get_battery_status,
    "windows_update_scan": tool_windows_update_scan,
    "export_report": tool_export_report,
    "defender_status": tool_defender_status,
    "power_plan": tool_power_plan,
}


# --------------------------------------------------------------------------- #
#  JSON-RPC over stdio
# --------------------------------------------------------------------------- #
def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    method = msg.get("method", "")
    mid = msg.get("id")

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}})
    elif method == "notifications/initialized":
        pass
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        params = msg.get("params", {})
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        handler = HANDLERS.get(name)
        if not handler:
            send({"jsonrpc": "2.0", "id": mid,
                  "result": err_result("Неизвестный инструмент: " + name)})
            return
        try:
            send({"jsonrpc": "2.0", "id": mid, "result": handler(args)})
        except Exception as exc:
            send({"jsonrpc": "2.0", "id": mid, "result": err_result(str(exc)[:500])})
    else:
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": "Method not found: " + method}})


def main():
    # Запущен вручную, а не MCP-клиентом — объясняем и выходим
    if sys.stdin.isatty():
        print(f"{SERVER_NAME} {SERVER_VERSION}")
        print("Это MCP-сервер: он работает через AI-клиент (Claude Desktop, Cursor и др.),")
        print("а не сам по себе. Добавьте его в конфиг клиента — пример в README.md:")
        print()
        print('  "mcpServers": {')
        print('    "win-admin": {')
        print('      "command": "python",')
        print(f'      "args": ["{os.path.abspath(__file__)}"]')
        print("    }")
        print("  }")
        print()
        input("Нажмите Enter для выхода...")
        return
    # stdin/stdout в бинарно-безопасном UTF-8 режиме
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.write(f"{SERVER_NAME} {SERVER_VERSION} running (stdio)\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            handle(msg)
        except Exception as exc:
            sys.stderr.write(f"handle error: {exc}\n")
            sys.stderr.flush()


if __name__ == "__main__":
    main()
