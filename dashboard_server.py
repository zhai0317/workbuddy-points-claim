# -*- coding: utf-8 -*-
"""本地签到管理面板后端。

提供三组能力：
1) GET  /api/status          —— 查询两个 Windows 计划任务的状态与运行时间
2) GET  /api/logs            —— 读取并解析签到日志
3) POST /api/task/<名>/<操作> —— 启用 / 暂停 / 立即运行某个任务

安全约束：
- 只监听 127.0.0.1，不对局域网开放
- 任务名、操作均做白名单校验，杜绝任意命令注入
- 所有 PowerShell 命令由代码固定拼装，不接受用户传入的原始命令
"""
import json
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG_FILE = BASE / "signin.log"
HTML_FILE = BASE / "dashboard.html"

WINDIR = os.environ.get("WINDIR", r"C:\Windows")
PS_EXE = os.path.join(WINDIR, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
PORT = 18765

# 白名单：只允许操作这两个任务，且只允许这三种动作
TASKS = ("WorkBuddyAutoSignin", "WorkBuddyGrowthPoll")
ACTIONS = ("enable", "disable", "run")
VERB = {
    "enable": "Enable-ScheduledTask",
    "disable": "Disable-ScheduledTask",
    "run": "Start-ScheduledTask",
}

# 状态查询脚本：一次性返回两个任务的状态、下次/上次运行时间、上次退出码
PS_STATUS = r"""
$names = @('WorkBuddyAutoSignin','WorkBuddyGrowthPoll')
$out = foreach ($n in $names) {
  $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  if ($null -eq $t) {
    [pscustomobject]@{ name=$n; state='Missing'; next=''; last=''; result=$null }
  } else {
    $i = Get-ScheduledTaskInfo -TaskName $n -ErrorAction SilentlyContinue
    if ($i) {
      $next = $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss')
      $last = $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss')
      $res  = $i.LastTaskResult
    } else {
      $next = ''; $last = ''; $res = $null
    }
    [pscustomobject]@{ name=$n; state=[string]$t.State; next=$next; last=$last; result=$res }
  }
}
$out | ConvertTo-Json -Compress
"""

# 触发器查询：返回每个任务的每日触发时间点（HH:mm 列表）
PS_SCHEDULE = r"""
$names = @('WorkBuddyAutoSignin','WorkBuddyGrowthPoll')
$out = foreach ($n in $names) {
  $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  $times = @()
  if ($null -ne $t) {
    foreach ($tr in $t.Triggers) {
      if ($tr.StartBoundary) {
        $times += ([datetime]$tr.StartBoundary).ToString('HH:mm')
      }
    }
  }
  [pscustomobject]@{ name=$n; times=@($times | Sort-Object -Unique) }
}
$out | ConvertTo-Json -Compress
"""


def _run_ps(command, timeout=25):
    """调用 PowerShell 并返回 (stdout, returncode)，静默、带超时。"""
    try:
        proc = subprocess.run(
            [PS_EXE, "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.stdout.strip(), proc.returncode
    except subprocess.TimeoutExpired:
        return "", 124
    except OSError:
        return "", -1


def query_status():
    out, _ = _run_ps(PS_STATUS)
    if not out:
        return []
    try:
        data = json.loads(out)
    except Exception:
        return []
    return data if isinstance(data, list) else [data]


def query_schedule():
    """读取两个任务的每日触发时间，返回 {name: [HH:MM, ...]}。"""
    out, _ = _run_ps(PS_SCHEDULE)
    if not out:
        return {}
    try:
        data = json.loads(out)
    except Exception:
        return {}
    if isinstance(data, dict):
        data = [data]
    return {d.get("name"): d.get("times", []) for d in data if d.get("name") in TASKS}


def set_schedule(name, times):
    """设置某个任务的每日触发时间。times 为 HH:MM 字符串列表。

    安全约束：任务名白名单；时间格式严格 HH:MM 且范围合法；
    签到任务限 1 个时间点，轮询任务限 1-12 个；重复时间去重。
    """
    if name not in TASKS:
        return False, "非法任务名"
    # 兼容两种输入：["01:00","05:00"] 或 "01:00,05:00"
    if isinstance(times, str):
        times = times.split(",")
    if not isinstance(times, list) or not times:
        return False, "时间列表不能为空"
    max_slots = 1 if name == "WorkBuddyAutoSignin" else 12
    clean = []
    for t in times:
        if not isinstance(t, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t.strip()):
            return False, "时间格式必须是 HH:MM（如 08:30）"
        t = t.strip()
        if t not in clean:
            clean.append(t)
    if len(clean) > max_slots:
        return False, "该任务最多设置 %d 个时间点" % max_slots
    # 构造 PowerShell：先删旧触发器，再按给定时间逐个新建每日触发器
    # 时间已严格校验为数字冒号格式，无注入风险
    arr = ",".join("'%s'" % t for t in clean)
    cmd = (
        "$t = Get-ScheduledTask -TaskName '%s' -ErrorAction Stop; "
        "$t.Triggers = @(); "
        "foreach ($tm in @(%s)) { "
        "  $t.Triggers += (New-ScheduledTaskTrigger -Daily -At $tm); "
        "}; "
        "Set-ScheduledTask -TaskName '%s' -Trigger $t.Triggers -ErrorAction Stop | Out-Null; "
        "'OK'"
    ) % (name, arr, name)
    out, code = _run_ps(cmd, timeout=30)
    ok = code == 0 and "OK" in out
    return ok, ("已更新触发时间" if ok else (out or "修改失败，退出码 %s" % code))


def change_task(name, action):
    if name not in TASKS or action not in ACTIONS:
        return False, "非法参数"

    # 启停仍交给任务计划程序处理
    if action in ("enable", "disable"):
        cmd = "%s -TaskName '%s' -ErrorAction Stop | Out-Null; 'OK'" % (VERB[action], name)
        out, code = _run_ps(cmd, timeout=20)
        ok = code == 0 and "OK" in out
        return ok, ("操作成功" if ok else (out or "执行失败，退出码 %s" % code))

    # 立即运行：主动跑一次脚本，并强制写日志。
    # 原因：silent-poll 模式默认「空跑不落盘」（今日已签 / Buddy 在路上等都不写），
    # 用户从面板点「立即运行」时看不到任何反馈。这里带 WORKBUDDY_GROWTH_LOG_EMPTY=1
    # 让本次结果一定写入 signin.log，面板才能展示。仅手动触发生效，定时任务行为不变。
    script = BASE / "signin.py"
    # 面板服务本身由 pythonw 启动，sys.executable 即无窗口解释器，直接复用即可
    pythonw = sys.executable
    mode = "silent" if name == "WorkBuddyAutoSignin" else "silent-poll"
    env = os.environ.copy()
    env["WORKBUDDY_GROWTH_LOG_EMPTY"] = "1"
    try:
        subprocess.Popen(
            [pythonw, str(script), mode],
            cwd=str(BASE), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True, "已触发，结果将写入日志"
    except OSError as exc:
        return False, "启动失败：%s" % exc


def clear_logs(keep=20):
    """清理日志，只保留最近 keep 条。清理前自动完整备份，防止误删。

    keep 为 0 时清空全部；备份文件带时间戳，永不覆盖历史备份。
    返回 (ok, message)。
    """
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0 or keep > 10000:
        return False, "保留条数需在 0 - 10000 之间"
    if not LOG_FILE.exists():
        return True, "日志文件不存在，无需清理"
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except Exception as exc:
        return False, "读取日志失败：%s" % exc
    removed = len(lines) - keep
    if removed <= 0:
        return True, "日志仅 %d 条，无需清理" % len(lines)
    try:
        # 备份完整原文，文件名带时间戳，避免覆盖历史备份
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = BASE / ("signin.log.%s.bak" % stamp)
        backup.write_text("".join(lines), encoding="utf-8")
        # 原子写入：先写临时文件再替换，避免清理中途崩溃损坏日志
        tmp = LOG_FILE.with_suffix(".log.tmp")
        tmp.write_text("".join(lines[-keep:]) if keep > 0 else "", encoding="utf-8")
        os.replace(tmp, LOG_FILE)
    except Exception as exc:
        return False, "清理失败：%s" % exc
    return True, "已清理 %d 条，保留最近 %d 条；完整备份：%s" % (removed, keep, backup.name)


def read_logs(limit=60):
    if not LOG_FILE.exists():
        return []
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    entries = []
    for line in lines[-limit:]:
        m = re.match(r"\[(.*?)\]\s*(.*)", line.strip())
        if not m:
            continue
        ts, body = m.groups()
        item = {
            "ts": ts, "result": "", "report": "", "attention": False,
            "raw": body[:240], "source": "checkin",
            "gained": 0, "stats": {}, "growth": "", "pending": [],
        }
        try:
            d = json.loads(body)
            item["result"] = str(d.get("result", ""))
            item["report"] = str(d.get("report", ""))[:180]
            item["attention"] = bool(d.get("needs_attention", False))
            # 本次真实新增积分（ALREADY 里的 today_credit 是历史值，不能混淆）
            try:
                item["gained"] = int(d.get("credits_gained") or 0)
            except (TypeError, ValueError):
                pass
            # 账号状态快照
            for key in ("today_credit", "streak_days", "total_credits", "remaining_credits"):
                if key in d:
                    item["stats"][key] = d[key]
            # 成长中心明细与待办任务
            item["growth"] = str(d.get("growth") or "")[:300]
            for act in (d.get("pending_activities") or [])[:8]:
                if isinstance(act, dict):
                    item["pending"].append({
                        "title": str(act.get("title") or "")[:60],
                        "credit": act.get("reward_credit"),
                    })
            # 脚本在 silent-poll 模式下会写入 trigger=poll，据此区分两种任务
            if d.get("trigger") == "poll":
                item["source"] = "poll"
        except Exception:
            pass
        entries.append(item)
    return list(reversed(entries))


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            if HTML_FILE.exists():
                self._send(200, HTML_FILE.read_text(encoding="utf-8"), "text/html; charset=utf-8")
            else:
                self._send(500, "dashboard.html not found", "text/plain; charset=utf-8")
        elif path == "/api/status":
            self._send(200, {"ok": True, "tasks": query_status()})
        elif path == "/api/logs":
            self._send(200, {"ok": True, "logs": read_logs()})
        elif path == "/api/schedule":
            self._send(200, {"ok": True, "schedule": query_schedule()})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/schedule":
            try:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                name = payload.get("name", "")
                times = payload.get("times", [])
            except Exception:
                self._send(400, {"ok": False, "message": "请求格式错误"})
                return
            ok, msg = set_schedule(name, times)
            self._send(200 if ok else 400, {"ok": ok, "message": msg})
            return
        if path == "/api/logs/clear":
            try:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                keep = payload.get("keep", 20)
                confirm = payload.get("confirm", False)
            except Exception:
                self._send(400, {"ok": False, "message": "请求格式错误"})
                return
            if confirm is not True:
                self._send(400, {"ok": False, "message": "需要确认才能清理日志"})
                return
            ok, msg = clear_logs(keep)
            self._send(200 if ok else 400, {"ok": ok, "message": msg})
            return
        m = re.match(r"^/api/task/([^/]+)/([^/]+)$", path)
        if not m:
            self._send(404, {"ok": False, "error": "not found"})
            return
        ok, msg = change_task(m.group(1), m.group(2))
        self._send(200 if ok else 400, {"ok": ok, "message": msg})

    def log_message(self, fmt, *args):
        pass  # 静默运行，不写控制台


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()



