#!/usr/bin/env python3
"""松下新风 35ZDP2C -> 小爱音箱 桥接程序。

链路：小爱 -> 米家 -> 巴法云(风扇设备) -> 本程序 -> 松下智能家电云 -> 新风

用法：
    python3 bridge.py --setup     # 交互式生成 config.json
    python3 bridge.py --check     # 只检查登录/设备/协议/状态，不启动服务
    python3 bridge.py             # 常驻运行
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from bemfa_client import BemfaClient
from panasonic_client import PanasonicCloud, PanasonicError

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"
LOG = logging.getLogger("bridge")
LOG_BUFFER: deque[str] = deque(maxlen=120)


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_BUFFER.append(f"{time.strftime('%H:%M:%S')} {record.levelname} {record.getMessage()}")
        except Exception:  # noqa: BLE001
            pass


def setup_logging(level: str = "INFO", log_file: str = "") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(BufferHandler())
    if log_file:
        path = Path(log_file)
        if not path.is_absolute():
            path = HERE / path
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)


def load_config(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"找不到配置 {path}，请先运行: python3 {Path(__file__).name} --setup")
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_config(path: Path, config: dict) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ask(prompt: str, default: str = "", secret: bool = False) -> str:
    import getpass
    suffix = f" [{default}]" if default else ""
    value = (getpass.getpass(prompt + suffix + ": ") if secret
             else input(prompt + suffix + ": ")).strip()
    return value or default


def do_setup(path: Path) -> None:
    print("=== 松下新风 -> 小爱 桥接配置 ===\n")
    username = ask("松下智能家电账号（手机号）")
    password = ask("松下智能家电密码", secret=True)
    uid = ask("巴法云私钥 UID")
    topic = ask("巴法云主题名（必须以 003 结尾，会被米家识别为风扇）", "xinfeng003")
    if not topic.endswith("003"):
        print("主题名必须以 003 结尾，已自动补上。")
        topic += "003"

    cloud = PanasonicCloud(username, password)
    print("\n正在登录松下云…")
    cloud.login()
    candidates = cloud.candidates()
    if not candidates:
        raise SystemExit("账号下没有发现可用的新风设备，请确认松下 App 里能看到这台机器。")

    print("\n发现设备：")
    for index, item in enumerate(candidates, 1):
        print(f"  {index}. {item['label']}  deviceId={item['device_id']}  "
              f"subtype={item['subtype'] or '未知'}  匹配分={item['score']}")
    default_index = "1" if candidates[0]["score"] >= 100 else ""
    chosen = ask("选择设备序号", default_index)
    try:
        device = candidates[int(chosen) - 1]
    except (ValueError, IndexError):
        raise SystemExit("设备序号无效")

    device_id = device["device_id"]
    token = cloud.resolve_token(device_id)
    print("\n正在探测控制协议（可能需要几秒）…")
    protocol = cloud.probe_protocol(device_id, token, device["subtype"])
    try:
        status = cloud.get_status(device_id, token, protocol)
        run_sta = cloud.int_value(status, "runSta")
        air_vo = cloud.int_value(status, "airVo")
        print(f"当前状态：开关={run_sta}，风量={air_vo}（{cloud.air_volume_label(protocol, air_vo) if air_vo is not None else '未知'}）")
    except PanasonicError as exc:
        print(f"状态读取失败（不影响保存配置）: {exc}")

    config = {
        "panasonic": {
            "username": username,
            "password": password,
            "model_hint": "35ZDP2C",
            "device_id": device_id,
            "device_name": device["label"],
            "resolved_token": token,
            "protocol": protocol,
        },
        "bemfa": {"uid": uid, "topic": topic},
        "options": {
            "poll_interval": 30,
            "command_delay": 2,
            "speed_on_voice": {},
            "relogin_hours": 0,
            "web_port": 8765,
            "log_file": "bridge.log",
        },
    }
    save_config(path, config)
    print(f"\n已写入 {path}（权限 600）。现在可以运行: python3 {Path(__file__).name}")


class Bridge:
    def __init__(self, config: dict):
        self.config = config
        p = config["panasonic"]
        self.cloud = PanasonicCloud(
            p["username"], p.get("password", ""), p.get("model_hint", "35ZDP2C"))
        self.device_id = str(p.get("device_id") or "")
        self.protocol = str(p.get("protocol") or "AUTO")
        self.token = ""
        self.status: dict[str, Any] = {}
        self.last_state = ""
        self.last_publish_at = 0.0
        self._stop = threading.Event()
        self.bemfa: BemfaClient | None = None
        self.web: ThreadingHTTPServer | None = None

        options = config.get("options") or {}
        self.poll_interval = max(5, int(options.get("poll_interval", 30)))
        self.command_delay = max(0, float(options.get("command_delay", 2)))
        self.relogin_hours = float(options.get("relogin_hours", 0) or 0)
        self.web_port = int(options.get("web_port", 8765))
        self.voice_map_raw = {str(k): int(v) for k, v in
                              (options.get("speed_on_voice") or {}).items()}

    # ---------- 初始化 ----------
    def prepare(self) -> None:
        self.cloud.login()

        if not self.device_id:
            candidates = self.cloud.candidates()
            if not candidates:
                raise PanasonicError("账号下没有发现新风设备")
            self.device_id = candidates[0]["device_id"]
            LOG.info("自动选择设备 %s", self.device_id)

        p = self.config["panasonic"]
        self.token = str(p.get("resolved_token") or "") or self.cloud.resolve_token(
            self.device_id, p.get("device_token_override"))

        if self.protocol.upper() == "AUTO":
            subtype = p.get("device_subtype") or ""
            self.protocol = self.cloud.probe_protocol(self.device_id, self.token, subtype)
            p["protocol"] = self.protocol
            LOG.info("自动探测协议: %s", self.protocol)
        import panasonic_const
        if self.protocol not in panasonic_const.SUPPORTED_ERV_SUBTYPES:
            raise PanasonicError(f"未知协议 {self.protocol}")

        self.status = self.cloud.get_status(self.device_id, self.token, self.protocol)
        LOG.info("设备就绪: device=%s protocol=%s", self.device_id, self.protocol)
        LOG.info("当前状态: %s", self.describe_status())

    # ---------- 档位与状态 ----------
    def voice_to_air(self, voice: int) -> int | None:
        if str(voice) in self.voice_map_raw:
            return self.voice_map_raw[str(voice)]
        steps = self.cloud.air_volume_steps(self.protocol)
        if not steps:
            return None
        if voice <= 0:
            return steps[0]
        return steps[min(voice, len(steps)) - 1]

    def air_to_voice(self, air: int) -> int:
        for voice in range(1, 5):
            if self.voice_to_air(voice) == air:
                return voice
        return 1

    def state_message(self) -> str:
        if self.cloud.int_value(self.status, "runSta", 0) != 1:
            return "off"
        air = self.cloud.int_value(self.status, "airVo")
        # airVo=0 是「静音」，不能用 `or 1` 兜底，否则会被误报成二档。
        if air is None:
            air = 0
        return f"on#{self.air_to_voice(air)}"

    def describe_status(self) -> str:
        on = self.cloud.int_value(self.status, "runSta", 0) == 1
        air = self.cloud.int_value(self.status, "airVo")
        return (f"{'开启' if on else '关闭'}"
                f"{'，风量 ' + self.cloud.air_volume_label(self.protocol, air) if air is not None else ''}")

    def publish_state(self) -> None:
        if not self.bemfa:
            return
        message = self.state_message()
        # 状态没变且 5 分钟内上报过，就不重复推送，避免米家刷屏。
        if message == self.last_state and time.time() - self.last_publish_at < 300:
            return
        if self.bemfa.publish_state(message):
            self.last_state = message
            self.last_publish_at = time.time()
            LOG.info("状态已上报: %s (%s)", message, self.describe_status())

    def refresh(self) -> None:
        try:
            self.status = self.cloud.get_status(
                self.device_id, self.token, self.protocol)
            self.publish_state()
        except PanasonicError as exc:
            LOG.warning("刷新状态失败: %s", exc)

    # ---------- 控制 ----------
    def _decode_command(self, message: str) -> tuple[bool | None, int | None]:
        """把小爱/巴法云下发的指令解成 (开关, 档位)。

        实际部署使用：
        - 003 风扇文本格式：on / off / on#1~4（小爱档位指令走这个）
        另外兼容 023 新风机的 JSON 格式 {"on":true,"mode":"manual","v":3}，
        但 023 模型不被米家/小爱语音能力集支持，不要用它做主题。
        """
        text = (message or "").strip()
        lowered = text.lower()
        if lowered.startswith("{") or lowered.startswith("["):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                LOG.warning("JSON 指令解析失败: %s", message)
                return None, None
            if not isinstance(data, dict):
                return None, None
            power = data.get("on")
            if not isinstance(power, bool):
                power = None
            speed = data.get("v")
            try:
                speed = int(speed) if speed is not None else None
            except (TypeError, ValueError):
                speed = None
            return power, speed

        if lowered == "off" or lowered.startswith("off#"):
            return False, None
        if lowered == "on" or lowered.startswith("on#"):
            parts = lowered.split("#")
            speed = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            return True, speed
        return None, None

    def apply_command(self, message: str) -> None:
        power, speed = self._decode_command(message)
        if power is None and speed is None:
            if (message or "").strip().lower().startswith("pause"):
                LOG.info("忽略 pause 指令")
            else:
                LOG.warning("未识别的指令: %s", message)
            return

        changes: dict[str, int] = {}
        if power is not None:
            changes["runSta"] = 1 if power else 0
        elif speed is not None:
            # 只给档位没给开关时，视为开机并调速。
            changes["runSta"] = 1
        if speed is not None and changes.get("runSta", 0) == 1:
            air = self.voice_to_air(speed)
            if air is None:
                LOG.warning("协议 %s 不支持调速", self.protocol)
            else:
                changes["airVo"] = air

        LOG.info("执行控制: %s -> %s", message, changes)
        try:
            self.cloud.set_fields(self.device_id, self.token, self.protocol,
                                  changes, self.status)
            if self.command_delay:
                time.sleep(self.command_delay)
            # 松下云有数秒延迟：轮询回读直到云状态真的变成目标值，
            # 再强制上报米家，避免回读太早把旧的 on 又报回去。
            self._wait_for_state(changes, timeout=12.0)
            self.refresh()
            if self.bemfa:
                self.bemfa.publish_state(self.state_message())
                self.last_state = self.state_message()
                self.last_publish_at = time.time()
        except PanasonicError as exc:
            LOG.error("控制失败: %s", exc)

    def _wait_for_state(self, changes: dict, timeout: float = 12.0) -> None:
        """下发后轮询回读，直到云端状态匹配目标字段（runSta/airVo）。"""
        deadline = time.time() + timeout
        last_seen = None
        while time.time() < deadline:
            try:
                st = self.cloud.get_status(self.device_id, self.token, self.protocol)
                last_seen = {k: self.cloud.int_value(st, k) for k in changes}
                if all(self.cloud.int_value(st, k) == v for k, v in changes.items()):
                    LOG.info("云端已确认目标状态: %s", changes)
                    return
            except PanasonicError as exc:
                LOG.debug("回读状态失败: %s", exc)
            time.sleep(1.0)
        LOG.warning("等待 %gs 后云端仍未确认: 目标=%s 实际=%s",
                    timeout, changes, last_seen)

    # ---------- 后台线程 ----------
    def _poll_loop(self) -> None:
        while not self._stop.wait(self.poll_interval):
            self.refresh()

    def _make_handler(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                LOG.debug("web: " + fmt, *args)

            def _reply(self, body: str, content_type: str = "text/html; charset=utf-8",
                       status: int = 200) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/api/status":
                    payload = {
                        "device_id": bridge.device_id,
                        "protocol": bridge.protocol,
                        "status": bridge.status,
                        "description": bridge.describe_status(),
                        "state_message": bridge.state_message(),
                        "bemfa_connected": bool(bridge.bemfa and bridge.bemfa.connected),
                        "last_command": bridge.bemfa.last_command if bridge.bemfa else "",
                        "logs": list(LOG_BUFFER),
                    }
                    self._reply(json.dumps(payload, ensure_ascii=False, indent=2),
                                "application/json; charset=utf-8")
                    return
                if path.startswith("/cmd/"):
                    command = path[len("/cmd/"):]
                    bridge.apply_command(command)
                    self._reply(json.dumps({"ok": True, "cmd": command}),
                                "application/json; charset=utf-8")
                    return
                if path == "/refresh":
                    bridge.refresh()
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                self._reply(self._page())

            def _page(self) -> str:
                state = bridge.describe_status()
                connected = "已连接" if bridge.bemfa and bridge.bemfa.connected else "未连接"
                logs = "<br>".join(line.replace("<", "&lt;") for line in reversed(LOG_BUFFER))
                return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>新风桥接状态</title><style>
body{{background:#16171a;color:#e8e8ea;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;margin:0;padding:32px}}
h1{{font-size:20px;margin:0 0 20px}} .card{{background:#22242a;border:1px solid #34363d;border-radius:12px;padding:20px;margin-bottom:16px;max-width:760px}}
.big{{font-size:28px;font-weight:600;margin:8px 0}} .muted{{color:#9a9ca4;font-size:13px}}
a{{display:inline-block;background:#2f6fed;color:#fff;text-decoration:none;padding:8px 14px;border-radius:8px;margin:6px 8px 0 0;font-size:14px}}
pre{{white-space:pre-wrap;word-break:break-all;color:#b9bcc5;font-size:12px;line-height:1.6}}
</style></head><body><h1>松下新风 · 小爱桥接</h1>
<div class="card"><div class="muted">当前状态</div><div class="big">{state}</div>
<div class="muted">设备 {bridge.device_id} · 协议 {bridge.protocol} · 巴法云 {connected}</div>
<div><a href="/refresh">刷新状态</a><a href="/cmd/on">开机</a><a href="/cmd/off">关机</a>
<a href="/cmd/on%231">一档</a><a href="/cmd/on%232">二档</a><a href="/cmd/on%233">三档</a></div></div>
<div class="card"><div class="muted">运行日志</div><pre>{logs}</pre></div></body></html>"""

        return Handler

    # ---------- 生命周期 ----------
    def start(self) -> None:
        self.prepare()
        self.bemfa = BemfaClient(
            self.config["bemfa"]["uid"], self.config["bemfa"]["topic"],
            self.apply_command)
        self.bemfa.start()
        self.bemfa.publish_state(self.state_message())
        self.last_state = self.state_message()
        self.last_publish_at = time.time()

        threading.Thread(target=self._poll_loop, name="poller", daemon=True).start()
        if self.web_port:
            try:
                self.web = ThreadingHTTPServer(("127.0.0.1", self.web_port),
                                               self._make_handler())
                threading.Thread(target=self.web.serve_forever, name="web",
                                 daemon=True).start()
                LOG.info("状态页: http://127.0.0.1:%d", self.web_port)
            except OSError as exc:
                LOG.warning("状态页启动失败（不影响语音控制）: %s", exc)

        next_login = (time.time() + self.relogin_hours * 3600
                      if self.relogin_hours > 0 else float("inf"))
        LOG.info("桥接已启动，对小爱说：打开风扇 / 风扇调到二档 / 关闭风扇")
        try:
            while not self._stop.wait(1):
                if time.time() >= next_login:
                    try:
                        self.cloud.login()
                        LOG.info("已刷新松下会话")
                    except PanasonicError as exc:
                        LOG.warning("刷新会话失败: %s", exc)
                    next_login = time.time() + self.relogin_hours * 3600
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        if self.bemfa:
            self.bemfa.stop()
        if self.web:
            self.web.shutdown()
            self.web.server_close()
        LOG.info("已停止")


def main() -> None:
    parser = argparse.ArgumentParser(description="松下新风 -> 小爱音箱桥接")
    parser.add_argument("--setup", action="store_true", help="交互式生成配置")
    parser.add_argument("--check", action="store_true", help="检查配置并读取一次状态")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="配置文件路径")
    args = parser.parse_args()

    if args.setup:
        setup_logging()
        do_setup(args.config)
        return

    config = load_config(args.config)
    options = config.get("options") or {}
    setup_logging(options.get("log_level", "INFO"), options.get("log_file", "bridge.log"))
    bridge = Bridge(config)
    if args.check:
        bridge.prepare()
        print(f"检查通过：{bridge.device_id} / {bridge.protocol} / {bridge.describe_status()}")
        return

    signal.signal(signal.SIGINT, lambda *_: bridge.shutdown())
    signal.signal(signal.SIGTERM, lambda *_: bridge.shutdown())
    bridge.start()


if __name__ == "__main__":
    main()
