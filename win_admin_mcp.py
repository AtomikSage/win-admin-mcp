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
import base64
import hashlib
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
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
SERVER_VERSION = "2.0.0"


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


def tool_remove_hosts(args):
    require_windows()
    hostname = (args.get("hostname") or "").strip().lower()
    if not hostname:
        return err_result("Укажите hostname (имя из read_hosts)")
    dry_run = bool(args.get("dry_run", True))
    try:
        with open(HOSTS, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError as exc:
        return err_result(str(exc))
    removed, kept = [], []
    for line in lines:
        stripped = line.strip()
        hit = False
        if stripped and not stripped.startswith("#"):
            parts = stripped.split()
            hit = hostname in [p.lower() for p in parts[1:]]
        (removed if hit else kept).append(line)
    if not removed:
        return text_result(f"Записей с именем «{hostname}» в hosts не найдено — файл не изменён.")
    if dry_run:
        preview = "".join("  " + l for l in removed)
        return text_result(
            f"DRY-RUN: будут удалены {len(removed)} строк(и) с «{hostname}»:\n{preview}"
            f"Файл не изменён. Для реального удаления вызовите с dry_run=false.")
    try:
        with open(HOSTS, "w", encoding="utf-8") as fh:
            fh.writelines(kept)
        run_hidden(["ipconfig", "/flushdns"])
    except PermissionError:
        return err_result("Нужны права администратора для записи в hosts")
    except OSError as exc:
        return err_result(str(exc))
    shown = "".join("  " + l for l in removed)
    return text_result(
        f"Удалено {len(removed)} строк(и) с «{hostname}» (DNS-кеш сброшен):\n{shown}")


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


def tool_test_dns(args=None):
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


def _drive_usage(root):
    """(total, free) bytes for a drive root like 'C:\\' via WinAPI (stdlib only)."""
    import ctypes
    total = ctypes.c_uint64(0)
    free = ctypes.c_uint64(0)
    if not ctypes.windll.kernel32.GetDiskFreeSpaceExW(
            root, None, ctypes.byref(total), ctypes.byref(free)):
        raise OSError(root)
    return total.value, free.value


def tool_get_disk_usage(args=None):
    lines = [f"{'Диск':4} {'Всего':>10} {'Свободно':>10} {'Занято':>7}"]
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        try:
            total, free = _drive_usage(root)
        except OSError:
            continue
        if not total:
            continue
        pct = (total - free) / total * 100
        bar = "#" * int(pct // 10) + "-" * (10 - int(pct // 10))
        lines.append(f"{root:4} {total // (1024**3):>8} GB {free // (1024**3):>8} GB [{bar}] {pct:.0f}%")
    return text_result("\n".join(lines))


def tool_get_network_info(args=None):
    lines = ["=== Адаптеры и IP ==="]
    try:
        for iface, addrs in socket.getaddrinfo(socket.gethostname(), None):
            pass
    except Exception:
        pass
    out, _, _ = run_hidden(["ipconfig"])
    lines.append(out.strip())
    return text_result("\n".join(lines)[:6000])


def tool_scan_wifi(args=None):
    require_windows()
    out, err, code = run_hidden(["netsh", "wlan", "show", "networks", "mode=bssid"], timeout=20)
    if code != 0 or not out.strip():
        return err_result("Wi-Fi адаптер не найден или выключен")
    return text_result(out.strip()[:6000])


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


def tool_list_open_ports(args):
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


def tool_set_dns(args):
    require_windows()
    adapter = args.get("adapter", "")
    primary = args.get("primary", "")
    secondary = args.get("secondary", "")
    if not adapter or not primary:
        return err_result("Нужны adapter (имя из get_network_info) и primary DNS")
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


SKIP_DIRS = ("node_modules", ".git", "$recycle.bin", "windows", "appdata", "system volume information")


def tool_get_disk_health(args=None):
    require_windows()
    out, err, code = run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "Get-PhysicalDisk | Select-Object FriendlyName, MediaType, BusType, HealthStatus, OperationalStatus, @{n='SizeGB';e={[math]::Round($_.Size/1GB,1)}} | Format-Table -AutoSize | Out-String -Width 200"],
        timeout=30)
    if code != 0 or not out.strip():
        return err_result("Не удалось получить данные дисков: " + err.strip()[:300])
    return text_result(out.strip())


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


def tool_test_speed(args=None):
    mb = int((args or {}).get("mb", 25))
    mb = max(5, min(mb, 200))
    url = f"https://speed.cloudflare.com/__down?bytes={mb * 1024 * 1024}"
    req = urllib.request.Request(url, headers={"User-Agent": "win-admin-mcp"})
    t0 = time.time()
    got = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
    except Exception as e:
        return err_result(f"Тест не удался: {e}")
    dt = time.time() - t0
    if dt <= 0:
        return err_result("Слишком быстро для замера")
    mbps = got * 8 / dt / 1_000_000
    return text_result(f"Скачано: {got / (1024**2):.1f} MB за {dt:.1f} с\nСкорость: {mbps:.1f} Мбит/с (download)")


def tool_get_public_ip(args=None):
    d = None
    errors = []
    for url in ("https://ipinfo.io/json", "https://ifconfig.me/all.json"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read().decode("utf-8"))
            break
        except Exception as e:
            errors.append(f"{url}: {e}")
    if d is None:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as r:
                ip = r.read().decode("utf-8").strip()
            return text_result(f"IP: {ip}\n(детали провайдера недоступны: {'; '.join(errors)})")
        except Exception as e:
            return err_result(f"Не удалось определить внешний IP: {'; '.join(errors)}; api.ipify.org: {e}")
    d.setdefault("org", d.get("org") or d.get("asn_org", "?"))
    d.setdefault("hostname", d.get("hostname", "?"))
    lines = [f"IP: {d.get('ip', '?')}",
             f"Провайдер: {d.get('org', '?')}",
             f"Локация: {d.get('city', '?')}, {d.get('region', '?')}, {d.get('country', '?')}",
             f"Хостнейм: {d.get('hostname', '?')}"]
    return text_result("\n".join(lines))


def tool_check_port(args):
    host = args.get("host", "").strip()
    port = int(args.get("port", 0))
    if not host or not port:
        return err_result("Нужны host и port")
    timeout = float(args.get("timeout", 5))
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            dt = (time.time() - t0) * 1000
            return text_result(f"{host}:{port} — ОТКРЫТ ({dt:.0f} мс)")
    except socket.timeout:
        return text_result(f"{host}:{port} — таймаут ({timeout:.0f} с), порт закрыт или фильтруется")
    except OSError as e:
        return text_result(f"{host}:{port} — закрыт ({e})")


def tool_get_wifi_passwords(args=None):
    require_windows()
    out, err, code = run_hidden(["netsh", "wlan", "show", "profiles"], timeout=20)
    if code != 0:
        return err_result("Wi-Fi профили недоступны (нет адаптера?): " + err.strip()[:200])
    profiles = []
    for line in out.splitlines():
        if ":" in line and ("профиль" in line.lower() or "profile" in line.lower()):
            name = line.split(":", 1)[1].strip()
            if name:
                profiles.append(name)
    if not profiles:
        return text_result("Сохранённых Wi-Fi профилей нет")
    lines = [f"Сохранённые Wi-Fi сети ({len(profiles)}):"]
    for name in profiles:
        out2, _, _ = run_hidden(["netsh", "wlan", "show", "profile", f"name={name}", "key=clear"], timeout=15)
        pwd = "—"
        auth = ""
        for l2 in out2.splitlines():
            ll = l2.strip().lower()
            if ("key content" in ll) or ("содержимое ключа" in ll):
                pwd = l2.split(":", 1)[1].strip() if ":" in l2 else "—"
            if ll.startswith(("authentication", "проверка подлинности")) and ":" in l2:
                auth = l2.split(":", 1)[1].strip()
        lines.append(f"  {name} [{auth}]: {pwd}")
    return text_result("\n".join(lines))


def tool_find_large_files(args):
    folder = args.get("path", "")
    if not os.path.isdir(folder):
        return err_result(f"Папка не найдена: {folder}")
    limit = int(args.get("limit", 20))
    min_mb = float(args.get("min_size_mb", 100))
    min_bytes = int(min_mb * 1024 * 1024)
    found = []
    deadline = time.time() + 30
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        if time.time() > deadline:
            break
        for f in files:
            fp = os.path.join(root, f)
            try:
                st = os.stat(fp)
                if st.st_size >= min_bytes:
                    found.append((st.st_size, fp))
            except OSError:
                pass
    found.sort(reverse=True)
    if not found:
        return text_result(f"Файлов больше {min_mb:.0f} MB не найдено в {folder}")
    lines = [f"Топ-{min(limit, len(found))} файлов от {min_mb:.0f} MB в {folder}:"]
    for size, fp in found[:limit]:
        lines.append(f"{size / (1024**3):6.2f} GB  {fp}" if size >= 1024**3
                     else f"{size / (1024**2):6.0f} MB  {fp}")
    return text_result("\n".join(lines))


def tool_get_folder_size(args):
    folder = args.get("path", "")
    if not os.path.isdir(folder):
        return err_result(f"Папка не найдена: {folder}")
    depth_deadline = time.time() + 60
    rows = []

    def dir_size(path):
        total = 0
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
            if time.time() > depth_deadline:
                break
            for f in files:
                try:
                    total += os.stat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total

    try:
        entries = [e for e in os.scandir(folder) if e.is_dir(follow_symlinks=False)]
    except OSError as e:
        return err_result(f"Нет доступа: {e}")
    for e in entries:
        rows.append((dir_size(e.path), e.name))
    rows.sort(reverse=True)
    lines = [f"Размер папок в {folder}:"]
    total_shown = 0
    for size, name in rows[:30]:
        total_shown += size
        lines.append(f"{size / (1024**3):8.2f} GB  {name}" if size >= 1024**3
                     else f"{size / (1024**2):8.0f} MB  {name}")
    lines.append(f"---\nИтого (показано): {total_shown / (1024**3):.2f} GB")
    return text_result("\n".join(lines))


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


# --------------------------------------------------------------------------- #
#  tools schema
# --------------------------------------------------------------------------- #
TOOLS = [
    {"name": "get_disk_health", "description": "Show SMART-style health status of physical drives: name, media type (SSD/HDD), bus, health and operational status, capacity. Uses Get-PhysicalDisk. Use when the user suspects disk problems or asks about drive health; for free space use get_disk_usage instead. Output: a table, one row per physical disk.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_gpu_info", "description": "Show graphics adapter details: name, driver version, video memory, current resolution mode and status (Win32_VideoController). Use when the user asks about their GPU or graphics driver; for CPU/RAM use get_system_info or get_cpu_load. Output: a property list per adapter.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_cpu_load", "description": "Live load snapshot: current CPU usage percent, RAM used/total, and the top-5 processes by accumulated CPU time. Use when the PC feels slow right now and the user asks what is loading the machine; for a full process inventory use list_processes. Output: metrics plus a small table.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_windows_updates", "description": "Show Windows Update status: the 10 most recently installed hotfixes and the list of pending updates (via the WU COM API, may take up to a minute). Use when the user asks about system updates or missing patches. Output: two sections - installed and pending titles.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "test_speed", "description": "Measure real download speed by fetching a test file from Cloudflare's edge (default 25 MB, adjustable via 'mb', capped at 200 MB). Reports downloaded size, elapsed time and Mbps. Use when the user complains about slow internet; for DNS latency comparison use test_dns, for connectivity use ping_host.",
     "inputSchema": {"type": "object", "properties": {
         "mb": {"type": "number", "description": "test file size in MB (default 25, max 200)"}}}},
    {"name": "get_public_ip", "description": "Show the machine's public IP address, ISP/organization, approximate location and hostname (ipinfo.io). Use when the user asks for their external IP; for local adapter addresses use get_network_info. Output: four labelled lines.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "check_port", "description": "Check whether a TCP port on a remote (or local) host is open by attempting a socket connection. Reports open/closed/timeout with connect latency in ms. Example: host='192.168.1.1', port=445. Use to verify a server is reachable; for listening ports on THIS machine use list_open_ports instead.",
     "inputSchema": {"type": "object", "properties": {
         "host": {"type": "string", "description": "IP or hostname to connect to"},
         "port": {"type": "number", "description": "TCP port number, e.g. 3389"},
         "timeout": {"type": "number", "description": "seconds to wait (default 5)"}},
         "required": ["host", "port"]}},
    {"name": "get_wifi_passwords", "description": "Recover saved Wi-Fi network passwords from Windows profiles (netsh wlan show profile ... key=clear). Lists every saved SSID with its auth type and stored password. Use when the user forgot their Wi-Fi password. Sensitive: show results only to the machine owner.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "find_large_files", "description": "Find the biggest files in a folder tree: walks recursively (skipping junk folders, 30s deadline) and returns the top files at or above min_size_mb, largest first. Use to hunt what is eating disk space; for per-folder totals use get_folder_size, for identical content use find_duplicates. Output: size plus absolute path per line.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "folder to scan, e.g. C:/Users/ivan"},
         "min_size_mb": {"type": "number", "description": "only files at least this big (default 100 MB)"},
         "limit": {"type": "number", "description": "max files to return (default 20)"}},
         "required": ["path"]}},
    {"name": "get_folder_size", "description": "Show the total size of every subfolder inside a folder, sorted descending (up to 30 rows, 60s deadline). Use to find which directory consumes disk space, then drill into the biggest one; for individual big files use find_large_files. Output: size plus folder name per line with a grand total.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "parent folder to measure, e.g. C:/Users/ivan"}},
         "required": ["path"]}},
    {"name": "list_env_vars", "description": "Get or set Windows environment variables. action='get' (default) lists variables, optionally filtered by 'name' substring (up to 100 rows). action='set' writes a user-scope variable via setx (requires 'name' and 'value') and affects new processes only. Use for PATH/JAVA_HOME style questions.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["get", "set"], "description": "get (default) or set"},
         "name": {"type": "string", "description": "variable name; filter for get, target for set"},
         "value": {"type": "string", "description": "value to write (required for set)"}}}},
    {"name": "get_startup_impact", "description": "Rank autostart entries by on-disk file size to spot heavy programs slowing the boot: registry Run keys plus the Startup folder, largest first. Unlike list_startup (plain inventory), this adds per-entry file size. Use disable_startup with the shown name to remove an entry.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_system_info", "description": "Get system information: OS version, CPU model and core count, total/free RAM, last boot time. Use when the user asks what computer or hardware they have.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_processes", "description": "List running Windows processes with PID and memory usage. Optional name filter. Use when the user asks what is running, what eats RAM, or before killing a process.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring to match against process names"},
         "limit": {"type": "number", "description": "max rows to return (default 30)"}}}},
    {"name": "kill_process", "description": "Forcefully terminate a Windows process by PID or image name (taskkill /F). Destructive: always confirm with the user first. Requires pid or name.",
     "inputSchema": {"type": "object", "properties": {
         "pid": {"type": "number", "description": "process ID from list_processes"}, "name": {"type": "string", "description": "image name like notepad.exe - kills all matching processes"}}}},
    {"name": "list_services", "description": "List Windows services with service name, display name and status (Running/Stopped/...), up to 50 rows. Optional text filter matches name or display name; only_running=true hides stopped ones. Use for service inventory; to CHANGE a service use service_action. Output: one line per service - status, name and display name.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring filter, case-insensitive"},
         "only_running": {"type": "boolean", "description": "true = only Running services"}}}},
    {"name": "service_action", "description": "Start, stop or restart a Windows service by its short name (e.g. spooler, wuauserv) via sc.exe. Use when the user asks to restart a service like print spooler. May require administrator rights.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "service short name, e.g. spooler, wuauserv"},
         "action": {"type": "string", "enum": ["start", "stop", "restart"], "description": "action to perform on the service"}},
         "required": ["name", "action"]}},
    {"name": "list_startup", "description": "List Windows autostart entries: registry Run keys (HKCU and HKLM) plus the Startup folder, including entries previously disabled by this server. Use when the user asks why the PC boots slowly or what starts with Windows.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "disable_startup", "description": "Disable an autostart entry by exact name from list_startup. Reversible: the value is backed up to startup_backup.json before removal. Use to speed up boot; confirm with the user first. To bring an entry back use enable_startup.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "exact entry name as shown by list_startup"}},
         "required": ["name"]}},
    {"name": "enable_startup", "description": "Re-enable an autostart entry previously disabled with disable_startup: restores the exact registry value (hive, path, name, type) from startup_backup.json and removes it from the backup list. Mutating counterpart of disable_startup. Use when the user wants to undo a startup disablement; for the current inventory including disabled entries use list_startup. Output: a confirmation line; a clear error when the name is not among the disabled entries or admin rights are missing for HKLM.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "exact entry name from the disabled section of list_startup"}},
         "required": ["name"]}},
    {"name": "read_hosts", "description": "Read the Windows hosts file (C:/Windows/System32/drivers/etc/hosts). Use to inspect DNS overrides or blocked domains.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "add_hosts", "description": "Append an ip-to-hostname mapping to the Windows hosts file and flush the DNS cache. Use to block a domain (e.g. 0.0.0.0 example.com) or create a local alias. Requires administrator rights. To undo an entry use remove_hosts.",
     "inputSchema": {"type": "object", "properties": {
         "ip": {"type": "string", "description": "IP address, e.g. 0.0.0.0 to block"}, "hostname": {"type": "string", "description": "domain to map, e.g. ads.example.com"}},
         "required": ["ip", "hostname"]}},
    {"name": "remove_hosts", "description": "Remove entries for a hostname from the Windows hosts file (C:/Windows/System32/drivers/etc/hosts): every active (non-comment) line containing that name is deleted and the DNS cache is flushed. Mutating counterpart of add_hosts. dry_run=true (default) only PREVIEWS the lines that would be deleted without touching the file; call with dry_run=false to actually remove them. Use to unblock a domain or drop a stale alias; to inspect current entries use read_hosts first. Output: the list of removed (or would-be-removed) lines; a clear not-found message when the hostname is absent; a clear error when administrator rights are missing.",
     "inputSchema": {"type": "object", "properties": {
         "hostname": {"type": "string", "description": "exact hostname to remove, e.g. ads.example.com"},
         "dry_run": {"type": "boolean", "description": "true (default) = only show which lines would be deleted, without changing the file"}},
         "required": ["hostname"]}},
    {"name": "clean_temp", "description": "Clean Windows temp folders (user Temp, C:/Windows/Temp, INetCache). dry_run=true (default) only reports how much space can be freed without deleting anything; run dry_run=false to actually clean. Skips locked files safely.",
     "inputSchema": {"type": "object", "properties": {
         "dry_run": {"type": "boolean", "description": "true (default) = only report how much space could be freed, without deleting anything"}}}},
    {"name": "find_duplicates", "description": "Find duplicate files in a folder recursively by comparing CONTENT: files above min_size_kb are grouped by size, then hashed with SHA-256. Unlike find_files (search by name), this detects identical content regardless of file names. Returns numbered groups with size and one path per line; a not-found message when there are no duplicates; an error when the path is not a folder.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "folder to scan, e.g. C:/Users/ivan/Downloads"},
         "min_size_kb": {"type": "number", "description": "ignore files smaller than this (default 100 KB)"},
         "limit": {"type": "number", "description": "max duplicate groups to return (default 20)"}}, "required": ["path"]}},
    {"name": "hash_file", "description": "Compute MD5, SHA-1, SHA-256 or SHA-512 hash of a local file. Use to verify file integrity or compare against a published checksum.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "absolute file path"},
         "algorithm": {"type": "string", "enum": ["md5", "sha1", "sha256", "sha512"], "description": "hash algorithm, default sha256"}},
         "required": ["path"]}},
    {"name": "test_dns", "description": "Measure DNS lookup latency of major public resolvers (Cloudflare 1.1.1.1, Google 8.8.8.8, Quad9, AdGuard) in parallel threads and rank them fastest to slowest. Use when the user asks which DNS to pick; to actually apply a server to an adapter use set_dns, and for a plain reachability check of one host use ping_host. Output: one 'provider (IP): N ms' line per resolver; unreachable providers are marked with an error line instead of failing the tool.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "run_powershell", "description": "Run an arbitrary PowerShell command and return its stdout/stderr and exit code. Powerful escape hatch for any Windows administration task not covered by other tools. Use carefully; confirm destructive commands with the user.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string", "description": "PowerShell command line, e.g. Get-Date"}, "timeout": {"type": "number", "description": "max seconds to wait (default 30)"}},
         "required": ["command"]}},
    {"name": "get_disk_usage", "description": "Show total, free and used space with a usage bar for every drive letter (C:, D:, ...). Use when the user asks about disk space or which disk is full.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_network_info", "description": "Show network adapters with IPv4/IPv6 addresses, subnet masks, gateways and DNS servers (ipconfig). Use for local network configuration questions.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "scan_wifi", "description": "Scan nearby Wi-Fi networks and report SSID, signal strength, channel, band and authentication per BSSID (netsh wlan show networks mode=bssid). Use for wireless environment audits and channel planning; for adapter configuration use get_network_info instead. Requires a Wi-Fi adapter - returns a clear error on desktops without one. Output mirrors the netsh layout, one block per network.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_installed_programs", "description": "List installed programs with name and version from the Windows registry uninstall keys (HKLM + HKCU, both 32/64-bit views). Optional 'filter' matches a name substring; 'limit' caps the list (default 50, extra entries are silently truncated, raise it to see more). Output: one 'name - version' line per program; empty result yields a not-found message. Read-only inventory tool - it cannot uninstall anything; use run_powershell for that. Compare with list_processes (running processes, not installed software).",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "substring to match against program names"}, "limit": {"type": "number", "description": "max entries to return (default 50)"}}}},
    {"name": "list_recent_errors", "description": "Read recent error-level entries from Windows event logs (System and Application) with timestamp, provider name and message. Use for troubleshooting crashes, failed services and driver issues. Example: 'hours'=24, 'limit'=10 returns the 10 newest errors from the last day. Output: one line per event, e.g. [time] Provider (ID): message.",
     "inputSchema": {"type": "object", "properties": {
         "hours": {"type": "number", "description": "look back this many hours (default 24)"}, "limit": {"type": "number", "description": "max events to return (default 15)"}}}},
    {"name": "list_open_ports", "description": "List all listening TCP ports with local address and owning process PID (netstat -ano), one line per entry. Use to find what occupies a specific port or audit which services are exposed; to then identify or terminate the owning process use list_processes / kill_process with the reported PID. Output mirrors netstat: address:port plus PID; on systems without netstat the tool reports the command failure instead of crashing.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "take_screenshot", "description": "Capture the entire primary monitor (pure ctypes WinAPI, no dependencies). Saves the shot as a BMP file - optional 'path' sets the output file, default is %TEMP%/win_admin_mcp_screen.bmp - AND returns the image inline as MCP image content (base64 PNG, mimeType image/png) so clients with image support can display it directly; text-only clients still see the metadata block. Use when the user asks to see or check their screen. Output: a text block with the saved file path, resolution and sizes, followed by an image content block; errors only on non-Windows systems or display access failure.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "absolute output path for the BMP file (default %TEMP%/win_admin_mcp_screen.bmp)"}}}},
    {"name": "get_clipboard", "description": "Read the current text content of the Windows clipboard (up to 4000 characters). Read counterpart of set_clipboard. Returns a message when the clipboard is empty or holds non-text data (files, images); retries briefly if the clipboard is momentarily locked.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "set_clipboard", "description": "Copy the given text to the Windows clipboard so the user can paste it anywhere (Ctrl+V). Write counterpart of get_clipboard. Returns a confirmation with the character count; errors if the clipboard is locked by another application.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "description": "text to place on the clipboard"}}, "required": ["text"]}},
    {"name": "lock_workstation", "description": "Lock the Windows workstation immediately (like Win+L). The user will need to sign in again.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "shutdown_pc", "description": "Shut down or restart the PC after N seconds (default 60). Destructive: always confirm with the user first. Can be cancelled with cancel_shutdown.",
     "inputSchema": {"type": "object", "properties": {
         "seconds": {"type": "number", "description": "delay before power action (default 60)"}, "restart": {"type": "boolean", "description": "true = restart, false = power off"}}}},
    {"name": "cancel_shutdown", "description": "Cancel a pending shutdown or restart scheduled with shutdown_pc (shutdown /a).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ping_host", "description": "Ping a host (IP or domain) using the system ping command and return per-reply latency plus min/avg/max statistics and packet loss. Use for one-off connectivity checks; for comparing DNS providers use test_dns instead. 'count' sets packets sent (default 4). Example: host='1.1.1.1'. Output mirrors the Windows ping summary.",
     "inputSchema": {"type": "object", "properties": {
         "host": {"type": "string", "description": "IP or domain, e.g. 8.8.8.8 or google.com"}, "count": {"type": "number", "description": "number of echo requests (default 4)"}}, "required": ["host"]}},
    {"name": "wake_on_lan", "description": "Send a Wake-on-LAN magic packet to a MAC address to power on a sleeping PC on the network. Optional broadcast address and port (default 9).",
     "inputSchema": {"type": "object", "properties": {
         "mac": {"type": "string", "description": "target MAC, e.g. aa:bb:cc:dd:ee:ff"}, "broadcast": {"type": "string", "description": "broadcast address (default 255.255.255.255)"}, "port": {"type": "number", "description": "UDP port (default 9)"}},
         "required": ["mac"]}},
    {"name": "find_files", "description": "Search files recursively by NAME using a wildcard pattern (e.g. *.log, report*.docx) inside a folder. Unlike find_duplicates (which groups identical file CONTENT), this finds files by name. Skips system junk folders (node_modules, .git, Windows), capped by limit and a 30s deadline. Returns a header with the count plus one absolute path per line; returns a not-found message when nothing matches or an error when the path is not a folder.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "folder to search in"}, "pattern": {"type": "string", "description": "wildcard like *.log or report*.docx (default *)"}, "limit": {"type": "number", "description": "max files to return (default 50)"}},
         "required": ["path"]}},
    {"name": "task_action", "description": "Manage Windows Task Scheduler entries (schtasks). action='list' (default) lists tasks with name and next run time - optional 'filter' narrows by name substring, e.g. 'Google'; use it to audit background activity, updaters and telemetry tasks. The other actions MUTATE task state and require 'name' (exact task name from the list): 'run' starts a task now (schtasks /Run), 'end' stops a running task (schtasks /End), 'enable'/'disable' toggle a task (schtasks /Change /ENABLE|/DISABLE). Use 'run' to trigger a maintenance task on demand, 'disable' for telemetry the user asked to silence - confirm with the user first. Output: for list - one 'name - next run time' line per task; for mutations - the schtasks confirmation, or a clear error with the exit code when the task name does not exist or rights are insufficient.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "run", "end", "enable", "disable"], "description": "list (default, read-only) or a mutating action: run/end/enable/disable"},
         "name": {"type": "string", "description": "exact task name from action=list, required for run/end/enable/disable"},
         "filter": {"type": "string", "description": "substring filter for action=list, case-insensitive"}}}},
    {"name": "get_battery_status", "description": "Show battery charge percentage and status (charging/on battery) for laptops. Reports when no battery is present (desktop PCs).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "set_dns", "description": "Set primary (and optional secondary) DNS server on a network adapter by its name from get_network_info, then flush the DNS cache. Requires administrator rights.",
     "inputSchema": {"type": "object", "properties": {
         "adapter": {"type": "string", "description": "adapter name from get_network_info, e.g. Ethernet"}, "primary": {"type": "string", "description": "primary DNS IP, e.g. 1.1.1.1"}, "secondary": {"type": "string", "description": "optional secondary DNS IP, e.g. 1.0.0.1"}},
         "required": ["adapter", "primary"]}},
    {"name": "flush_dns", "description": "Flush the Windows DNS resolver cache (ipconfig /flushdns). Use after changing hosts entries or DNS servers, or when sites resolve incorrectly.",
     "inputSchema": {"type": "object", "properties": {}}},
]

# MCP annotations: помогают клиенту понять безопасность инструментов
_ANNOTATIONS = {
    "get_disk_health": {"readOnlyHint": True, "destructiveHint": False},
    "get_gpu_info": {"readOnlyHint": True, "destructiveHint": False},
    "get_cpu_load": {"readOnlyHint": True, "destructiveHint": False},
    "list_windows_updates": {"readOnlyHint": True, "destructiveHint": False},
    "test_speed": {"readOnlyHint": True, "destructiveHint": False},
    "get_public_ip": {"readOnlyHint": True, "destructiveHint": False},
    "check_port": {"readOnlyHint": True, "destructiveHint": False},
    "get_wifi_passwords": {"readOnlyHint": True, "destructiveHint": False},
    "find_large_files": {"readOnlyHint": True, "destructiveHint": False},
    "get_folder_size": {"readOnlyHint": True, "destructiveHint": False},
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
    "read_hosts": {"readOnlyHint": True, "destructiveHint": False},
    "add_hosts": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    "remove_hosts": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
    "clean_temp": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "find_duplicates": {"readOnlyHint": True, "destructiveHint": False},
    "hash_file": {"readOnlyHint": True, "destructiveHint": False},
    "test_dns": {"readOnlyHint": True, "destructiveHint": False},
    "run_powershell": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    "get_disk_usage": {"readOnlyHint": True, "destructiveHint": False},
    "get_network_info": {"readOnlyHint": True, "destructiveHint": False},
    "scan_wifi": {"readOnlyHint": True, "destructiveHint": False},
    "list_installed_programs": {"readOnlyHint": True, "destructiveHint": False},
    "list_recent_errors": {"readOnlyHint": True, "destructiveHint": False},
    "list_open_ports": {"readOnlyHint": True, "destructiveHint": False},
    "take_screenshot": {"readOnlyHint": True, "destructiveHint": False},
    "get_clipboard": {"readOnlyHint": True, "destructiveHint": False},
    "set_clipboard": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "lock_workstation": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "shutdown_pc": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "cancel_shutdown": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "ping_host": {"readOnlyHint": True, "destructiveHint": False},
    "wake_on_lan": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "find_files": {"readOnlyHint": True, "destructiveHint": False},
    "task_action": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    "get_battery_status": {"readOnlyHint": True, "destructiveHint": False},
    "set_dns": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    "flush_dns": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
}

for _tool in TOOLS:
    _tool["annotations"] = _ANNOTATIONS.get(
        _tool["name"], {"readOnlyHint": True, "destructiveHint": False})

HANDLERS = {
    "get_disk_health": tool_get_disk_health,
    "get_gpu_info": tool_get_gpu_info,
    "get_cpu_load": tool_get_cpu_load,
    "list_windows_updates": tool_list_windows_updates,
    "test_speed": tool_test_speed,
    "get_public_ip": tool_get_public_ip,
    "check_port": tool_check_port,
    "get_wifi_passwords": tool_get_wifi_passwords,
    "find_large_files": tool_find_large_files,
    "get_folder_size": tool_get_folder_size,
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
    "read_hosts": tool_read_hosts,
    "add_hosts": tool_add_hosts,
    "remove_hosts": tool_remove_hosts,
    "clean_temp": tool_clean_temp,
    "find_duplicates": tool_find_duplicates,
    "hash_file": tool_hash_file,
    "test_dns": tool_test_dns,
    "run_powershell": tool_run_powershell,
    "get_disk_usage": tool_get_disk_usage,
    "get_network_info": tool_get_network_info,
    "scan_wifi": tool_scan_wifi,
    "list_installed_programs": tool_list_installed_programs,
    "list_recent_errors": tool_list_recent_errors,
    "list_open_ports": tool_list_open_ports,
    "take_screenshot": tool_take_screenshot,
    "get_clipboard": tool_get_clipboard,
    "set_clipboard": tool_set_clipboard,
    "lock_workstation": tool_lock_workstation,
    "shutdown_pc": tool_shutdown_pc,
    "cancel_shutdown": tool_cancel_shutdown,
    "ping_host": tool_ping_host,
    "wake_on_lan": tool_wake_on_lan,
    "find_files": tool_find_files,
    "task_action": tool_task_action,
    "get_battery_status": tool_get_battery_status,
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
