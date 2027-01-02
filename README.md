# win-admin-mcp

[![win-admin-mcp MCP server - quality and maintenance score on Glama](https://glama.ai/mcp/servers/AtomikSage/win-admin-mcp/badges/card.svg?v=3.3.0)](https://glama.ai/mcp/servers/AtomikSage/win-admin-mcp)

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-atomiksage-win-admin-mcp-0fe42aaa/badge.svg)](https://www.tensorblock.co/mcp/servers/github-atomiksage-win-admin-mcp-0fe42aaa)

[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/atomiksage/win-admin-mcp)

[![CI](https://github.com/AtomikSage/win-admin-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/AtomikSage/win-admin-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-Windows-lightgrey.svg)](https://github.com/AtomikSage/win-admin-mcp)

> **v3.0.0 split:** file/disk, hosts-file and network tools moved to [win-toolkit-mcp](https://github.com/AtomikSage/win-toolkit-mcp). This server now focuses on system administration: services, startup, processes, tasks, event logs, clipboard, screenshots and power actions.

**MCP server that gives AI agents real system-administration powers on Windows.** Services, startup apps, processes, scheduled tasks, event logs, installed programs, clipboard, screenshots and full PowerShell - all through the Model Context Protocol. Single Python file, **zero dependencies**, standard library only.

Works with Claude Desktop, Cursor, and any MCP-compatible client.

## Why

Most MCP servers target macOS/Linux. This one is built **for Windows, on Windows** - native registry access, `sc`, `tasklist`, PowerShell under the hood. Ask your AI agent things like:

- "What's eating my RAM right now?" -> `list_processes`
- "Clean up my startup, it's booting forever" -> `list_startup` / `disable_startup` (and `enable_startup` to undo)
- "Restart the print spooler" -> `service_action`
- "Any errors in the event log today?" -> `list_recent_errors`
- "Run that maintenance task right now" -> `task_action` (action=run)
- "Show me my screen" -> `take_screenshot`

## Demo

https://github.com/user-attachments/assets/f38ebf1b-3e8f-4c85-a30f-ae66fd8b82e9

*One-minute walkthrough (made with GitDiagram): the AI assistant lists autostart entries, disables one reversibly via a JSON backup, and brings it back on demand.*

## Tools (28)

| Tool | What it does |
|---|---|
| `get_system_info` | OS, CPU, RAM, uptime |
| `list_processes` / `kill_process` | process list (filterable) / terminate by PID or name |
| `list_services` / `service_action` | services with status / start, stop, restart |
| `list_startup` / `disable_startup` / `enable_startup` | autostart from registry + Startup folder / reversible disable (backup included) / re-enable a disabled entry |
| `get_startup_impact` | autostart ranked by file size |
| `run_powershell` | arbitrary PowerShell command with output |
| `list_installed_programs` | installed software from registry |
| `list_recent_errors` | latest errors from Windows event logs |
| `list_windows_updates` | installed hotfixes + pending updates list |
| `windows_update_scan` | trigger a background Windows Update scan (returns immediately) |
| `export_report` | export a report (services/processes/startup/programs/updates/system/errors) to an HTML or JSON file |
| `take_screenshot` | screen capture to BMP + inline PNG image content (pure ctypes, zero deps) |
| `get_clipboard` / `set_clipboard` | read / write clipboard text |
| `lock_workstation` | lock the workstation |
| `shutdown_pc` / `cancel_shutdown` | power off / restart in N seconds / cancel it |
| `task_action` | Task Scheduler: list entries, or run / end / enable / disable a task by name |
| `get_battery_status` | battery charge and status |
| `get_gpu_info` | graphics adapter, driver version, VRAM |
| `get_cpu_load` | live CPU/RAM load + top-5 processes by CPU time |
| `list_env_vars` | get/set environment variables |
| `defender_status` | Windows Defender state: real-time protection, signature version/age, last scans; optional background quick scan |
| `power_plan` | list power schemes with the active one marked; switch by name or GUID |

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

3. Restart the client. Done - the agent now has 28 Windows tools.

> Some tools (HKLM services, HKLM startup entries) need the client to run **as Administrator**.

## Safety

- Destructive actions are conservative: `disable_startup` keeps a JSON backup (restorable via `enable_startup`), `kill_process` requires explicit PID/name, `shutdown_pc` has a delay and can be aborted with `cancel_shutdown`.
- `export_report` only writes a report file to disk; `windows_update_scan` only triggers the standard Windows Update background scan; `defender_status` with `quick_scan=true` starts the standard Defender quick scan in the background - none of them can harm the system.
- `power_plan` with `set` switches the active power scheme immediately; it persists until changed back and affects only power behavior.
- Everything runs **locally** - no network calls, no telemetry.

## Related projects

- [win-toolkit-mcp](https://github.com/AtomikSage/win-toolkit-mcp) - sister MCP server with the tools split out in v3.0.0: file/disk utilities, hosts-file management and Windows network tools.
- [net-admin-mcp](https://github.com/AtomikSage/net-admin-mcp) - sister MCP server for network diagnostics: ping, port scans, DNS benchmarks, speed test, SSL certs, traceroute, subnet discovery, WHOIS (34 tools, cross-platform).

---

# win-admin-mcp - MCP-сервер для администрирования Windows

> **Разделение v3.0.0:** инструменты для файлов/дисков, hosts-файла и сети переехали в [win-toolkit-mcp](https://github.com/AtomikSage/win-toolkit-mcp). Этот сервер теперь сфокусирован на системном администрировании: службы, автозагрузка, процессы, задачи, журналы событий, буфер обмена, скриншоты и питание.

**MCP-сервер, дающий AI-агентам реальные права системного администратора Windows.** Службы, автозагрузка, процессы, задачи планировщика, журналы событий, установленные программы, буфер обмена, скриншоты и полный PowerShell - через Model Context Protocol. Один Python-файл, **ноль зависимостей**, только стандартная библиотека.

Работает с Claude Desktop, Cursor и любым MCP-совместимым клиентом.

## Зачем

Большинство MCP-серверов пишутся под macOS/Linux. Этот сделан **для Windows, на Windows** - нативный доступ к реестру, `sc`, `tasklist`, PowerShell под капотом. Спрашивайте агента:

- «Что жрёт память?» - `list_processes`
- «Почисти автозагрузку, комп вечно грузится» - `list_startup` / `disable_startup` (а `enable_startup` вернёт обратно)
- «Перезапусти спулер печати» - `service_action`
- «Есть ли ошибки в журнале событий за сегодня?» - `list_recent_errors`
- «Запусти задачу обслуживания прямо сейчас» - `task_action` (action=run)
- «Покажи мой экран» - `take_screenshot`

## Демо

https://github.com/user-attachments/assets/f38ebf1b-3e8f-4c85-a30f-ae66fd8b82e9

*Минутный ролик (сделан в GitDiagram): ассистент показывает автозагрузку, отключает запись с JSON-бэкапом и возвращает её обратно по запросу.*

## Инструменты (28)

См. таблицу выше - все 28 инструментов доступны сразу после подключения.

| Инструмент | Что делает |
|---|---|
| `windows_update_scan` | запускает фоновое сканирование Windows Update (возвращается сразу, результаты - через `list_windows_updates`) |
| `export_report` | выгружает отчёт (службы/процессы/автозагрузка/программы/обновления/система/ошибки) в HTML- или JSON-файл |
| `defender_status` | статус Windows Defender: защита в реальном времени, версия и возраст сигнатур, последние сканирования; опционально запускает фоновое быстрое сканирование |
| `power_plan` | список схем питания с отметкой активной; переключение по имени или GUID |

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

3. Перезапустите клиент - у агента появилось 28 инструментов Windows.

> Для части инструментов (службы HKLM, автозагрузка HKLM) клиент нужно запускать **от администратора**.

## Безопасность

- Деструктивные действия консервативны: `disable_startup` сохраняет бэкап (восстановление - `enable_startup`), `kill_process` требует явного PID/имени, `shutdown_pc` имеет задержку и отменяется через `cancel_shutdown`.
- `export_report` лишь пишет файл отчёта на диск; `windows_update_scan` лишь запускает штатное фоновое сканирование Windows Update; `defender_status` с `quick_scan=true` запускает штатное быстрое сканирование Defender в фоне - вреда от них нет.
- `power_plan` с параметром `set` мгновенно переключает активную схему питания; действует, пока не вернёте обратно, и влияет только на энергосбережение.
- Всё работает **локально** - никаких сетевых запросов и телеметрии.
