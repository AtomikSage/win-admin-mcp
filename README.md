# win-admin-mcp

[![win-admin-mcp MCP server - quality and maintenance score on Glama](https://glama.ai/mcp/servers/AtomikSage/win-admin-mcp/badges/card.svg?v=1.1.0)](https://glama.ai/mcp/servers/AtomikSage/win-admin-mcp)

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-atomiksage-win-admin-mcp-0fe42aaa/badge.svg)](https://www.tensorblock.co/mcp/servers/github-atomiksage-win-admin-mcp-0fe42aaa)

[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/atomiksage/win-admin-mcp)

[![CI](https://github.com/AtomikSage/win-admin-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/AtomikSage/win-admin-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-Windows-lightgrey.svg)](https://github.com/AtomikSage/win-admin-mcp)

**MCP server that gives AI agents real system-administration powers on Windows.** Services, startup apps, hosts file, temp cleanup, duplicate finder, file hashes, DNS tests, processes and full PowerShell - all through the Model Context Protocol. Single Python file, **zero dependencies**, standard library only.

Works with Claude Desktop, Cursor, and any MCP-compatible client.

## Why

Most MCP servers target macOS/Linux. This one is built **for Windows, on Windows** - native registry access, `sc`, `tasklist`, PowerShell under the hood. Ask your AI agent things like:

- "What's eating my RAM right now?" -> `list_processes`
- "Clean up my startup, it's booting forever" -> `list_startup` / `disable_startup` (and `enable_startup` to undo)
- "Find duplicate files in my Downloads" -> `find_duplicates`
- "How much temp junk can I delete?" -> `clean_temp` (dry-run first!)
- "Restart the print spooler" -> `service_action`
- "Block this domain in hosts" -> `add_hosts` (and `remove_hosts` to unblock)
- "Run that maintenance task right now" -> `task_action` (action=run)

## Tools (47)

| Tool | What it does |
|---|---|
| `get_system_info` | OS, CPU, RAM, uptime |
| `list_processes` / `kill_process` | process list (filterable) / terminate by PID or name |
| `list_services` / `service_action` | services with status / start, stop, restart |
| `list_startup` / `disable_startup` / `enable_startup` | autostart from registry + Startup folder / reversible disable (backup included) / re-enable a disabled entry |
| `read_hosts` / `add_hosts` / `remove_hosts` | read hosts file / add entry + flush DNS / remove entries by hostname (dry-run preview by default) |
| `clean_temp` | temp cleanup with dry-run mode (shows freed space first) |
| `find_duplicates` | duplicate files via SHA-256 |
| `hash_file` | MD5/SHA-1/SHA-256/SHA-512 |
| `test_dns` | latency test of public DNS providers |
| `run_powershell` | arbitrary PowerShell command with output |
| `get_disk_usage` | free/used space across all drives |
| `get_network_info` | adapters, IPs, gateways, DNS (ipconfig) |
| `scan_wifi` | nearby Wi-Fi networks: SSID, signal, channels |
| `list_installed_programs` | installed software from registry |
| `list_recent_errors` | latest errors from Windows event logs |
| `list_open_ports` | listening TCP ports with owning PID |
| `take_screenshot` | screen capture to BMP (pure ctypes, zero deps) |
| `get_clipboard` / `set_clipboard` | read / write clipboard text |
| `lock_workstation` | lock the workstation |
| `shutdown_pc` / `cancel_shutdown` | power off / restart in N seconds / cancel it |
| `ping_host` | ping any host |
| `wake_on_lan` | send magic packet to wake a PC |
| `find_files` | recursive file search by pattern (fast, capped) |
| `task_action` | Task Scheduler: list entries, or run / end / enable / disable a task by name |
| `get_battery_status` | battery charge and status |
| `set_dns` / `flush_dns` | set adapter DNS / flush DNS cache |
| `get_disk_health` | SMART-style health of physical drives (SSD/HDD, status, capacity) |
| `get_gpu_info` | graphics adapter, driver version, VRAM |
| `get_cpu_load` | live CPU/RAM load + top-5 processes by CPU time |
| `list_windows_updates` | installed hotfixes + pending updates list |
| `test_speed` | real download speed via Cloudflare edge |
| `get_public_ip` | external IP, ISP, location |
| `check_port` | is a TCP port open on any host |
| `get_wifi_passwords` | recover saved Wi-Fi passwords |
| `find_large_files` | biggest files in a folder tree |
| `get_folder_size` | per-folder sizes (what ate the disk) |
| `list_env_vars` | get/set environment variables |
| `get_startup_impact` | autostart ranked by file size |

## Install

1. Download `win_admin_mcp.py`
2. Add to your MCP client config. For **Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "windows": {
      "command": "python",
      "args": ["C:\\path\\to\\win_admin_mcp.py"]
    }
  }
}
```

3. Restart the client. Done - the agent now has 47 Windows tools.

> Some tools (hosts file, HKLM services) need the client to run **as Administrator**.

## Safety

- Destructive actions are conservative: `clean_temp` defaults to dry-run, `disable_startup` keeps a JSON backup (restorable via `enable_startup`), `remove_hosts` previews deletions by default, `kill_process` requires explicit PID/name.
- Everything runs **locally** - no network calls, no telemetry.

## Related projects

- [net-admin-mcp](https://github.com/AtomikSage/net-admin-mcp) - sister MCP server for network diagnostics: ping, port scans, DNS benchmarks, speed test, SSL certs, traceroute, subnet discovery, WHOIS (24 tools, cross-platform).

---

# win-admin-mcp - MCP-сервер для администрирования Windows

**MCP-сервер, дающий AI-агентам реальные права системного администратора Windows.** Службы, автозагрузка, hosts, очистка темпа, поиск дублей, хеши, DNS, процессы и полный PowerShell - через Model Context Protocol. Один Python-файл, **ноль зависимостей**, только стандартная библиотека.

Работает с Claude Desktop, Cursor и любым MCP-совместимым клиентом.

## Зачем

Большинство MCP-серверов пишутся под macOS/Linux. Этот сделан **для Windows, на Windows** - нативный доступ к реестру, `sc`, `tasklist`, PowerShell под капотом. Спрашивайте агента:

- «Что жрёт память?» - `list_processes`
- «Почисти автозагрузку, комп вечно грузится» - `list_startup` / `disable_startup` (а `enable_startup` вернёт обратно)
- «Найди дубли в Загрузках» - `find_duplicates`
- «Сколько мусора в темпе?» - `clean_temp` (сначала dry-run!)
- «Перезапусти спулер печати» - `service_action`
- «Убери этот домен из hosts» - `remove_hosts` (сначала покажет, что удалит)
- «Запусти задачу обслуживания прямо сейчас» - `task_action` (action=run)

## Инструменты (47)

См. таблицу выше - все 47 инструментов доступны сразу после подключения.

## Установка

1. Скачайте `win_admin_mcp.py`
2. Добавьте в конфиг MCP-клиента (пример для **Claude Desktop**, `%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "windows": {
      "command": "python",
      "args": ["C:\\путь\\к\\win_admin_mcp.py"]
    }
  }
}
```

3. Перезапустите клиент - у агента появилось 47 инструментов Windows.

> Для части инструментов (hosts, системные службы) клиент нужно запускать **от администратора**.

## Безопасность

- Деструктивные действия консервативны: `clean_temp` по умолчанию только считает, `disable_startup` сохраняет бэкап (восстановление - `enable_startup`), `remove_hosts` по умолчанию показывает, что удалит, `kill_process` требует явного PID/имени.
- Всё работает **локально** - никаких сетевых запросов и телеметрии.
