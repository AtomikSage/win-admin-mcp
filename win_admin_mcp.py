# -*- coding: utf-8 -*-
"""
win-admin-mcp — MCP server giving AI agents real control over Windows.
Services, startup, hosts file, temp cleanup, duplicates, hashes, DNS,
processes, PowerShell — all via JSON-RPC 2.0 over stdio (protocol 2024-11-05).
Single file, standard library only. No dependencies.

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
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time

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
SERVER_VERSION = "1.0.0"


# --------------------------------------------------------------------------- #
#  helpers
# --------------------------------------------------------------------------- #
def run_hidden(args, timeout=60):
    """Run a console command without flashing a window; return stdout."""
    r = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout,
        encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout, r.stderr, r.returncode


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
def tool_system_info(args=None):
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


HOSTS = r"C:\Windows\System32\drivers\etc\hosts"


def tool_read_hosts(args=None):
    require_windows()
    try:
        with open(HOSTS, encoding="utf-8", errors="replace") as fh:
            return text_result(fh.read())
    except OSError as exc:
        return err_result(str(exc))


def tool_add_hosts(args):
    require_windows()
    ip, hostname = args.get("ip", ""), args.get("hostname", "")
    if not ip or not hostname:
        return err_result("Нужны ip и hostname")
    try:
        with open(HOSTS, "a", encoding="utf-8") as fh:
            fh.write(f"\n{ip}\t{hostname}\n")
        run_hidden(["ipconfig", "/flushdns"])
        return text_result(f"Добавлено: {ip} → {hostname} (DNS-кеш сброшен)")
    except PermissionError:
        return err_result("Нужны права администратора для записи в hosts")
    except OSError as exc:
        return err_result(str(exc))


def _dir_size_fast(path, deadline):
    """Быстрый подсчёт размера папки через scandir; по дедлайну выходит с частичным."""
    total = 0
    stack = [path]
    while stack:
        if time.monotonic() > deadline:
            return total, False
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return total, True


def tool_clean_temp(args):
    import threading
    dry_run = bool(args.get("dry_run", True))
    targets = [tempfile.gettempdir(),
               r"C:\Windows\Temp",
               os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Windows\INetCache")]
    deadline = time.monotonic() + 25  # не дольше ~25 секунд на подсчёт
    results = {"total": 0, "removed": 0, "skipped": 0, "partial": False}
    lock = threading.Lock()

    def process(target):
        if not os.path.isdir(target):
            return
        try:
            entries = list(os.scandir(target))
        except OSError:
            return
        for entry in entries:
            p = entry.path
            try:
                if entry.is_file(follow_symlinks=False) or entry.is_symlink():
                    size = entry.stat(follow_symlinks=False).st_size
                    if not dry_run:
                        os.remove(p)
                    with lock:
                        results["total"] += size
                        results["removed"] += 1
                elif entry.is_dir(follow_symlinks=False):
                    if dry_run:
                        size, complete = _dir_size_fast(p, deadline)
                        with lock:
                            results["total"] += size
                            results["removed"] += 1
                            if not complete:
                                results["partial"] = True
                    else:
                        shutil.rmtree(p, ignore_errors=True)
                        with lock:
                            results["removed"] += 1
            except (OSError, PermissionError):
                with lock:
                    results["skipped"] += 1

    threads = [threading.Thread(target=process, args=(t,), daemon=True) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    mb = results["total"] / (1024 * 1024)
    if dry_run:
        note = " (подсчёт неполный — большие папки)" if results["partial"] else ""
        return text_result(
            f"МОЖНО освободить (dry-run): {mb:.1f} МБ{note}\n"
            f"Объектов: {results['removed']}, пропущено (заняты/нет доступа): {results['skipped']}")
    return text_result(
        f"Очистка завершена\nОбработано объектов: {results['removed']}, "
        f"пропущено (заняты/нет доступа): {results['skipped']}")


def tool_find_duplicates(args):
    folder = args.get("path", "")
    min_size = int(args.get("min_size_kb", 100)) * 1024
    limit_groups = int(args.get("limit", 20))
    if not folder or not os.path.isdir(folder):
        return err_result("Укажите существующий path")
    by_size = {}
    for dp, _, fs in os.walk(folder):
        for f in fs:
            p = os.path.join(dp, f)
            try:
                size = os.path.getsize(p)
                if size >= min_size:
                    by_size.setdefault(size, []).append(p)
            except OSError:
                continue
    groups = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_hash = {}
        for p in paths:
            try:
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
                by_hash.setdefault(h.hexdigest(), []).append(p)
            except OSError:
                continue
        for paths2 in by_hash.values():
            if len(paths2) > 1:
                groups.append((size, paths2))
        if len(groups) >= limit_groups:
            break
    if not groups:
        return text_result("Дублей не найдено.")
    lines = []
    for i, (size, paths) in enumerate(groups[:limit_groups], 1):
        lines.append(f"Группа {i} — {size // 1024} КБ × {len(paths)}:")
        lines.extend("  " + p for p in paths)
    return text_result("\n".join(lines))


def tool_hash_file(args):
    path = args.get("path", "")
    algo = args.get("algorithm", "sha256").lower()
    if algo not in ("md5", "sha1", "sha256", "sha512"):
        return err_result("algorithm: md5|sha1|sha256|sha512")
    if not os.path.isfile(path):
        return err_result("Файл не найден: " + path)
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return text_result(f"{algo}({os.path.basename(path)}) = {h.hexdigest()}")


def tool_dns_test(args=None):
    require_windows()
    import threading
    providers = [("Cloudflare", "1.1.1.1"), ("Google", "8.8.8.8"),
                 ("Quad9", "9.9.9.9"), ("AdGuard", "94.140.14.14")]
    domain = "google.com"
    results = {}

    def probe(name, server):
        times = []
        for _ in range(2):
            try:
                start = time.perf_counter()
                run_hidden(["nslookup", "-timeout=1", domain, server], timeout=3)
                times.append((time.perf_counter() - start) * 1000)
            except Exception:
                pass
        results[name] = (server, times)

    threads = [threading.Thread(target=probe, args=p, daemon=True) for p in providers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8)

    lines = [f"Тест разрешения {domain} (2 попытки, параллельно):"]
    for name, server in providers:
        srv, times = results[name]
        if times:
            lines.append(f"  {name:12} ({srv:15}) — {sum(times) / len(times):.0f} мс")
        else:
            lines.append(f"  {name:12} ({srv:15}) — недоступен")
    return text_result("\n".join(lines))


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


def tool_disk_usage(args=None):
    lines = [f"{'Диск':4} {'Всего':>10} {'Свободно':>10} {'Занято':>7}"]
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        pct = (usage.total - usage.free) / usage.total * 100
        bar = "#" * int(pct // 10) + "-" * (10 - int(pct // 10))
        lines.append(f"{root:4} {usage.total // (1024**3):>8} GB {usage.free // (1024**3):>8} GB [{bar}] {pct:.0f}%")
    return text_result("\n".join(lines))


def tool_network_info(args=None):
    lines = ["=== Адаптеры и IP ==="]
    try:
        for iface, addrs in socket.getaddrinfo(socket.gethostname(), None):
            pass
    except Exception:
        pass
    out, _, _ = run_hidden(["ipconfig"])
    lines.append(out.strip())
    return text_result("\n".join(lines)[:6000])


def tool_wifi_scan(args=None):
    require_windows()
    out, err, code = run_hidden(["netsh", "wlan", "show", "networks", "mode=bssid"], timeout=20)
    if code != 0 or not out.strip():
        return err_result("Wi-Fi адаптер не найден или выключен")
    return text_result(out.strip()[:6000])


def tool_installed_programs(args):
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


def tool_recent_errors(args):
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


def tool_open_ports(args):
    require_windows()
    out, _, _ = run_hidden(["netstat", "-ano", "-p", "tcp"], timeout=30)
    rows = []
    for line in out.splitlines():
        if "LISTENING" in line:
            parts = line.split()
            if len(parts) >= 5:
                rows.append((parts[1], parts[4]))
    rows = rows[:60]
    lines = [f"{addr:24} PID {pid}" for addr, pid in rows]
    return text_result(f"Listening TCP-порты ({len(rows)}):\n" + "\n".join(lines))


def tool_screenshot(args):
    require_windows()
    """Скриншот всего экрана в BMP через ctypes (без зависимостей)."""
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
    buf = (ctypes.c_byte * size)()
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
    return text_result(f"Скриншот сохранён: {path} ({width}x{height}, {size // 1024} КБ)")


def tool_clipboard_get(args=None):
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


def tool_clipboard_set(args):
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


def tool_ping_host(args):
    require_windows()
    host = args.get("host", "")
    count = int(args.get("count", 4))
    if not host:
        return err_result("Укажите host")
    out, _, _ = run_hidden(["ping", "-n", str(count), host], timeout=30)
    return text_result(out.strip()[:3000])


def tool_wake_on_lan(args):
    mac = args.get("mac", "").replace("-", ":").replace(".", "").strip()
    parts = mac.split(":") if ":" in mac else [mac[i:i+2] for i in range(0, len(mac), 2)]
    if len(parts) != 6:
        return err_result("Неверный MAC (формат aa:bb:cc:dd:ee:ff)")
    mac_bytes = bytes(int(p, 16) for p in parts)
    packet = b"\xff" * 6 + mac_bytes * 16
    broadcast = args.get("broadcast", "255.255.255.255")
    port = int(args.get("port", 9))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(packet, (broadcast, port))
    return text_result(f"Magic-пакет отправлен на {':'.join(parts)} (через {broadcast}:{port})")


def tool_find_files(args):
    folder = args.get("path", "")
    pattern = (args.get("pattern") or "*").lower()
    limit = int(args.get("limit", 50))
    if not folder or not os.path.isdir(folder):
        return err_result("Укажите существующий path")
    import fnmatch
    found = []
    deadline = time.monotonic() + 30
    for dp, dns, fns in os.walk(folder):
        if time.monotonic() > deadline:
            break
        dns[:] = [d for d in dns if d.lower() not in
                  ("node_modules", ".git", "$recycle.bin", "windows", "appdata")]
        for f in fns:
            if fnmatch.fnmatch(f.lower(), pattern):
                found.append(os.path.join(dp, f))
                if len(found) >= limit:
                    break
        if len(found) >= limit:
            break
    if not found:
        return text_result(f"Файлы по шаблону «{pattern}» не найдены.")
    return text_result(f"Найдено {len(found)}:\n" + "\n".join(found))


def tool_scheduled_tasks(args):
    require_windows()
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


def tool_battery_status(args=None):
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


def tool_set_dns(args):
    require_windows()
    adapter = args.get("adapter", "")
    primary = args.get("primary", "")
    secondary = args.get("secondary", "")
    if not adapter or not primary:
        return err_result("Нужны adapter (имя из network_info) и primary DNS")
    out, err, code = run_hidden(
        ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "static", primary], timeout=20)
    result = out.strip() or err.strip()
    if code == 0 and secondary:
        run_hidden(["netsh", "interface", "ip", "add", "dns", f"name={adapter}", secondary, "index=2"], timeout=20)
        result += f"\nДобавлен вторичный: {secondary}"
    if code != 0:
        return err_result(f"Не удалось (нужны права администратора): {result}")
    run_hidden(["ipconfig", "/flushdns"])
    return text_result(f"DNS для «{adapter}» установлен: {primary}" + (f", {secondary}" if secondary else ""))


def tool_flush_dns(args=None):
    require_windows()
    out, _, _ = run_hidden(["ipconfig", "/flushdns"])
    return text_result("DNS-кеш сброшен\n" + out.strip()[:500])


# --------------------------------------------------------------------------- #
#  tools schema
# --------------------------------------------------------------------------- #
TOOLS = [
    {"name": "system_info", "description": "Информация о системе: ОС, CPU, RAM, аптайм",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_processes", "description": "Список процессов Windows (фильтр по имени)",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "подстрока имени процесса"},
         "limit": {"type": "number", "description": "макс. строк (30)"}}}},
    {"name": "kill_process", "description": "Завершить процесс по PID или имени",
     "inputSchema": {"type": "object", "properties": {
         "pid": {"type": "number"}, "name": {"type": "string"}}}},
    {"name": "list_services", "description": "Службы Windows: имя, статус (фильтр, только запущенные)",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string"}, "only_running": {"type": "boolean"}}}},
    {"name": "service_action", "description": "Запустить/остановить/перезапустить службу Windows",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "имя службы (spooler, wuauserv...)"},
         "action": {"type": "string", "enum": ["start", "stop", "restart"]}},
         "required": ["name", "action"]}},
    {"name": "list_startup", "description": "Автозагрузка: реестр (HKCU/HKLM Run) + папка Startup + отключённые",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "disable_startup", "description": "Отключить элемент автозагрузки (обратимо, с бэкапом)",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "точное имя из list_startup"}},
         "required": ["name"]}},
    {"name": "read_hosts", "description": "Прочитать файл hosts",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "add_hosts", "description": "Добавить запись в hosts (нужны права администратора)",
     "inputSchema": {"type": "object", "properties": {
         "ip": {"type": "string"}, "hostname": {"type": "string"}},
         "required": ["ip", "hostname"]}},
    {"name": "clean_temp", "description": "Очистка временных файлов (Temp, INetCache). dry_run=true — только подсчёт",
     "inputSchema": {"type": "object", "properties": {
         "dry_run": {"type": "boolean", "description": "true = только посчитать, не удалять"}}}},
    {"name": "find_duplicates", "description": "Найти дубли файлов в папке (SHA-256)",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "min_size_kb": {"type": "number"},
         "limit": {"type": "number"}}, "required": ["path"]}},
    {"name": "hash_file", "description": "Хеш файла (md5/sha1/sha256/sha512)",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"},
         "algorithm": {"type": "string", "enum": ["md5", "sha1", "sha256", "sha512"]}},
         "required": ["path"]}},
    {"name": "dns_test", "description": "Тест скорости публичных DNS-провайдеров",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "run_powershell", "description": "Выполнить произвольную команду PowerShell и вернуть вывод",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string"}, "timeout": {"type": "number"}},
         "required": ["command"]}},
    {"name": "disk_usage", "description": "Свободное/занятое место по всем дискам",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "network_info", "description": "Сетевые адаптеры, IP-адреса, шлюзы, DNS (ipconfig)",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wifi_scan", "description": "Wi-Fi сети вокруг: SSID, сигнал, каналы (netsh)",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "installed_programs", "description": "Установленные программы из реестра (фильтр по имени)",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string"}, "limit": {"type": "number"}}}},
    {"name": "recent_errors", "description": "Последние ошибки из журналов Windows (System/Application)",
     "inputSchema": {"type": "object", "properties": {
         "hours": {"type": "number"}, "limit": {"type": "number"}}}},
    {"name": "open_ports", "description": "Открытые (listening) TCP-порты и PID процессов (netstat)",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "screenshot", "description": "Скриншот экрана (сохраняет BMP, без зависимостей)",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
    {"name": "clipboard_get", "description": "Прочитать текст из буфера обмена",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "clipboard_set", "description": "Положить текст в буфер обмена",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "lock_workstation", "description": "Заблокировать рабочую станцию",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "shutdown_pc", "description": "Выключить/перезагрузить ПК через N секунд",
     "inputSchema": {"type": "object", "properties": {
         "seconds": {"type": "number"}, "restart": {"type": "boolean"}}}},
    {"name": "cancel_shutdown", "description": "Отменить запланированное выключение",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ping_host", "description": "Пинг хоста",
     "inputSchema": {"type": "object", "properties": {
         "host": {"type": "string"}, "count": {"type": "number"}}, "required": ["host"]}},
    {"name": "wake_on_lan", "description": "Разбудить ПК по сети (magic packet)",
     "inputSchema": {"type": "object", "properties": {
         "mac": {"type": "string"}, "broadcast": {"type": "string"}, "port": {"type": "number"}},
         "required": ["mac"]}},
    {"name": "find_files", "description": "Поиск файлов по шаблону в папке (рекурсивно, с лимитом)",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "pattern": {"type": "string"}, "limit": {"type": "number"}},
         "required": ["path"]}},
    {"name": "scheduled_tasks", "description": "Задачи планировщика Windows (фильтр по имени)",
     "inputSchema": {"type": "object", "properties": {"filter": {"type": "string"}}}},
    {"name": "battery_status", "description": "Заряд и статус батареи",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "set_dns", "description": "Установить DNS на адаптере (нужны права администратора)",
     "inputSchema": {"type": "object", "properties": {
         "adapter": {"type": "string"}, "primary": {"type": "string"}, "secondary": {"type": "string"}},
         "required": ["adapter", "primary"]}},
    {"name": "flush_dns", "description": "Сбросить DNS-кеш",
     "inputSchema": {"type": "object", "properties": {}}},
]

HANDLERS = {
    "system_info": tool_system_info,
    "list_processes": tool_list_processes,
    "kill_process": tool_kill_process,
    "list_services": tool_list_services,
    "service_action": tool_service_action,
    "list_startup": tool_list_startup,
    "disable_startup": tool_disable_startup,
    "read_hosts": tool_read_hosts,
    "add_hosts": tool_add_hosts,
    "clean_temp": tool_clean_temp,
    "find_duplicates": tool_find_duplicates,
    "hash_file": tool_hash_file,
    "dns_test": tool_dns_test,
    "run_powershell": tool_run_powershell,
    "disk_usage": tool_disk_usage,
    "network_info": tool_network_info,
    "wifi_scan": tool_wifi_scan,
    "installed_programs": tool_installed_programs,
    "recent_errors": tool_recent_errors,
    "open_ports": tool_open_ports,
    "screenshot": tool_screenshot,
    "clipboard_get": tool_clipboard_get,
    "clipboard_set": tool_clipboard_set,
    "lock_workstation": tool_lock_workstation,
    "shutdown_pc": tool_shutdown_pc,
    "cancel_shutdown": tool_cancel_shutdown,
    "ping_host": tool_ping_host,
    "wake_on_lan": tool_wake_on_lan,
    "find_files": tool_find_files,
    "scheduled_tasks": tool_scheduled_tasks,
    "battery_status": tool_battery_status,
    "set_dns": tool_set_dns,
    "flush_dns": tool_flush_dns,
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
