#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宇泰董事长工作台 · 本地观察服务（标准库，无第三方依赖）

默认只监听 127.0.0.1:8765，不连接任何生产控制接口。
- 界面: http://127.0.0.1:8765/
- 快照: GET /api/workbench/snapshot
- 规则评估: GET/POST /api/workbench/evaluate
- 规则元数据: GET /api/workbench/config
- 反馈记录: POST /api/workbench/feedback
"""

from __future__ import annotations

import argparse
import copy
import json
import mimetypes
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SNAPSHOT_PATH = ROOT / "data" / "snapshot.json"
FEEDBACK_PATH = ROOT / "data" / "feedback.jsonl"
RULESET_VERSION = "yutai.rules.v0.1"

STATE_OK = "未发现规则异常"
STATE_REVIEW = "需要核查"
STATE_MISSING = "数据不足"
STATE_ERROR = "数据或服务异常"


def now_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def load_snapshot() -> dict:
    try:
        return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(f"找不到快照文件：{SNAPSHOT_PATH}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"快照文件不是合法 JSON：{exc}") from exc


def rule(rule_id: str, name: str, state: str, conclusion: str, evidence: list[dict], next_check: str) -> dict:
    return {
        "id": rule_id,
        "name": name,
        "state": state,
        "conclusion": conclusion,
        "evidence": evidence,
        "next_check": next_check,
    }


def evaluate(snapshot: dict) -> dict:
    """对快照执行可解释规则；所有结论均返回四态之一。"""
    try:
        meta = snapshot["meta"]
        summary = snapshot["summary"]
        energy = snapshot["energy"]
        dc = snapshot["datacenter"]
        after = snapshot["after_hours"]

        # R05 数据完整性：先把单位、口径和关键缺口说清楚
        office = energy["office"]
        pr = energy["power_room"]
        dc_energy = energy["datacenter"]
        r05_evidence = []
        if office.get("unit_issue"):
            r05_evidence.append({
                "label": "办公分表单位",
                "value": f"接口标 kW；按 W 换算后合计 {office.get('corrected_kw')} kW（原始数值 {office.get('raw_sum_value')}）",
            })
        r05_evidence.append({
            "label": "8F 与 1F 口径",
            "value": f"园区总览 {dc_energy.get('total_power_kw')} kW 只覆盖 8F 微模块；1F 1P01 快照为 {pr.get('p_total_kw')} kW，差 {round((pr.get('p_total_kw') or 0) / (dc_energy.get('total_power_kw') or 1), 1)} 倍",
        })
        if pr.get("previous_snapshot_kw"):
            r05_evidence.append({
                "label": "1F 瞬时波动",
                "value": f"{pr.get('previous_snapshot_time')} 约 {pr.get('previous_snapshot_kw')} kW；{meta.get('captured_at')} 为 {pr.get('p_total_kw')} kW；需要历史曲线，不能拿单点当基线",
            })
        if snapshot.get("datacenter", {}).get("flow_metrics"):
            fm = dc["flow_metrics"]
            r05_evidence.append({
                "label": "PUE/损耗口径",
                "value": f"PUE {dc.get('pue')}；UPS 损耗 {fm.get('ups_loss_kw')} kW、整流效率 {fm.get('rectifier_efficiency')}% 与总功率 {dc_energy.get('total_power_kw')} kW 不能互相解释",
            })
        r05 = rule(
            "R05", "数据完整性与口径", STATE_REVIEW,
            "数据能看，但不能直接拿来做经营结论；先用可审计口径清洗单位、层级和统计范围。",
            r05_evidence,
            "请宇泰信息部书面确认：1F 91 块表的回路/上下级、8F 办公 5 块表单位、PUE/UPS 损耗/整流效率公式。",
        )

        # R01 夜间/日级能耗基线
        meter24 = dc_energy.get("meter_24h", {})
        r01_evidence = [
            {"label": "可用历史", "value": "8F 微模块只有 24 小时 / 5 分钟粒度曲线"},
            {"label": "8F 24h 有功功率", "value": f"{meter24.get('min')}–{meter24.get('max')} kW，均值 {meter24.get('avg')} kW（最低 {meter24.get('min_at')}，最高 {meter24.get('max_at')}）"},
            {"label": "缺失", "value": "没有 7–30 天连续历史；1F 91 块表与办公 5 块表没有可用历史曲线"},
        ]
        r01 = rule(
            "R01", "夜间与日级能耗基线", STATE_MISSING,
            "只能做 24 小时运行轮廓，不能判断“今晚比平时高/低”。",
            r01_evidence,
            "导出至少 7–30 天、5–15 分钟粒度的 8F/1F 数据；确认联络开关与上下级关系后再做基线。",
        )

        # R02 下班后安全：不会凭空判断办公室灯/人员
        a8 = after.get("a8_do", {})
        r02_evidence = [
            {"label": "办公室照明/门禁", "value": "无办公照明回路；PEMS 没有办公区门禁；无法判断“最后谁离开办公室”或“办公室是否关灯”"},
            {"label": "办公室 DO", "value": f"5 路 DO：{', '.join(after.get('office_do', {}).get('names', []))}；全部关闭"},
            {"label": "A 栋 8F DO", "value": f"{a8.get('on')} / {a8.get('total')} 路开启；主要来自鱼缸、董事长办公室园林、植物补光灯等正常运行负载，不能推定为忘关灯"},
            {"label": "室外园林", "value": f"{after.get('outdoor_garden', {}).get('on')} / {after.get('outdoor_garden', {}).get('do_count')} 路 DO 开启"},
        ]
        r02 = rule(
            "R02", "下班后办公室状态", STATE_MISSING,
            "系统能观察机房与园林负载，但不能替代办公区巡查，也不能给出“未关灯/有人遗留”的结论。",
            r02_evidence,
            "若董事长确认要“下班后办公室安全”，再接入办公照明回路、办公区门禁/人体感应，或明确采用人工巡查确认。",
        )

        # R03 数据中心运行健康（只观察，不控制）
        crac = dc.get("crac", {})
        smoke = dc.get("security", {}).get("smoke", {})
        temp_sec = dc.get("security", {}).get("temp", {})
        r03_evidence = [
            {"label": "设备在线", "value": f"{dc.get('devices_online')} 在线；{dc.get('points_count')} 点位"},
            {"label": "温湿度", "value": f"冷通道 {dc.get('cold_temp')}℃ / 热通道 {dc.get('hot_temp')}℃ / 湿度 {dc.get('humidity')}%；14 个传感器平均 {dc.get('temp_avg')}℃，极差 {dc.get('temp_range')}℃"},
            {"label": "列间空调", "value": f"{crac.get('running')} / {crac.get('total')} 在运；回风 {crac.get('return_temp')}℃ / 出风 {crac.get('supply_temp')}℃"},
            {"label": "消防配置", "value": f"烟感 {smoke.get('enabled')} / {smoke.get('total')} 启用；前门温感未启用（温感 {temp_sec.get('enabled')} / {temp_sec.get('total')} 启用）"},
            {"label": "边界", "value": "只读取状态；未执行任何 UPS/空调/天窗/声光控制。"},
        ]
        r03 = rule(
            "R03", "8F 数据中心运行", STATE_REVIEW,
            "温湿度当前稳定，设备在线；但“冷却 0/2 运行”和“烟感未启用”需要宇泰确认策略与消防配置，不能直接说“完全正常”。",
            r03_evidence,
            "确认列间空调为何 0/2 在运、烟感 0/2 与前门温感未启用是否符合正式消防设计；如要纳入告警，应接入正式告警系统而不是工作台替代。",
        )

        # R04 告警质量：把“告警风暴”拆成事件
        alarms = dc.get("alarms", {})
        active_text = "；".join(a.get("text", "") for a in alarms.get("active", []))
        r04_evidence = [
            {"label": "总量", "value": f"{alarms.get('total')} 条历史告警；统计 {alarms.get('stats')}"},
            {"label": "当前待确认", "value": f"{len(alarms.get('active', []))} 条：{active_text or '无'}"},
            {"label": "规则疑点", "value": "PWR-005 文本为“0.95 < 0.95”，重复 162 次；边界条件本身不成立，疑似规则 Bug，不是真实低功率因数故障"},
            {"label": "共同原因", "value": "最近 19 条重要离线告警集中在 12-22 17:59–18:00，随后恢复；应按一次链路/采集事件处理，而不是 19 个独立设备故障"},
            {"label": "门禁噪声", "value": "8F 前门无效认证每小时 :57:58 出现一次，呈定时规律；需确认是心跳/测试，不能直接当入侵"},
        ]
        r04 = rule(
            "R04", "告警质量与事件归并", STATE_REVIEW,
            "告警中心有 500 条历史记录，但目前最响的“告警”包含规则 Bug 和共同原因事件；先归并、再升级，不能把原始条数直接展示给董事长。",
            r04_evidence,
            "修复 PWR-005 阈值/比较符；确认 12-22 17:59 批量离线的根因；确认 8F 前门 :57:58 无效认证来源。",
        )

        rules = [r05, r01, r02, r03, r04]
        counts = {
            STATE_OK: sum(1 for r in rules if r["state"] == STATE_OK),
            STATE_REVIEW: sum(1 for r in rules if r["state"] == STATE_REVIEW),
            STATE_MISSING: sum(1 for r in rules if r["state"] == STATE_MISSING),
            STATE_ERROR: sum(1 for r in rules if r["state"] == STATE_ERROR),
        }
        if counts[STATE_ERROR] or counts[STATE_REVIEW]:
            overall = STATE_REVIEW
        elif counts[STATE_MISSING]:
            overall = STATE_MISSING
        else:
            overall = STATE_OK

        briefing = [
            {
                "eyebrow": "01 / 8F 数据中心",
                "state": r03["state"],
                "title": "温度稳定，但冷却 0/2 在运",
                "summary": f"{dc.get('devices_online')} 在线；冷通道 {dc.get('cold_temp')}℃、湿度 {dc.get('humidity')}%；24h 平均 {dc.get('temp_avg')}℃。需要确认列间空调策略与烟感配置。",
                "metric": f"{dc.get('cold_temp')}",
                "metric_unit": "℃ 冷通道",
                "rule_id": "R03",
            },
            {
                "eyebrow": "02 / 告警中心",
                "state": r04["state"],
                "title": "500 条告警，不等于 500 个问题",
                "summary": "唯一待确认 PWR-005 是“0.95 < 0.95”重复 162 次；最近 19 条重要离线集中在 12-22 17:59–18:00，更像一次共同原因事件。",
                "metric": "162",
                "metric_unit": "次重复 · 规则 Bug",
                "rule_id": "R04",
            },
            {
                "eyebrow": "03 / 能耗边界",
                "state": r05["state"],
                "title": "5.09 kW 不是园区总能耗",
                "summary": f"园区总览只覆盖 8F 微模块；1F 1P01 同一时段为 {pr.get('p_total_kw')} kW；办公 5 分表修正后约 {office.get('corrected_kw')} kW。三套口径不可相加。",
                "metric": f"{pr.get('p_total_kw')}",
                "metric_unit": "kW · 1F 1P01",
                "rule_id": "R05",
            },
        ]

        return {
            "generated_at": now_text(),
            "ruleset_version": RULESET_VERSION,
            "overall_state": overall,
            "state_counts": counts,
            "briefing": briefing,
            "rules": rules,
            "safety_note": "本工作台只做观察、解释与核对建议；不替代正式告警系统，不执行任何设备控制。",
        }
    except Exception as exc:  # 返回四态中的“数据或服务异常”，不把异常包装成结论
        return {
            "generated_at": now_text(),
            "ruleset_version": RULESET_VERSION,
            "overall_state": STATE_ERROR,
            "state_counts": {STATE_OK: 0, STATE_REVIEW: 0, STATE_MISSING: 0, STATE_ERROR: 1},
            "briefing": [],
            "rules": [rule("R00", "评估器自检", STATE_ERROR, "规则评估失败，不能据此下结论。", [{"label": "错误", "value": str(exc)}], "检查 snapshot.json 结构与服务日志。")],
            "safety_note": "本工作台只做观察、解释与核对建议；不替代正式告警系统，不执行任何设备控制。",
        }
    finally:
        pass


def rules_config() -> dict:
    return {
        "ruleset_version": RULESET_VERSION,
        "states": [STATE_OK, STATE_REVIEW, STATE_MISSING, STATE_ERROR],
        "rules": [
            {"id": "R05", "name": "数据完整性与口径", "priority": 0, "note": "先做；不通过时其他结论必须带保留。"},
            {"id": "R01", "name": "夜间与日级能耗基线", "priority": 1, "note": "需要 7–30 天历史。"},
            {"id": "R02", "name": "下班后办公室状态", "priority": 2, "note": "需要办公照明/门禁/occupancy；否则输出数据不足。"},
            {"id": "R03", "name": "8F 数据中心运行", "priority": 1, "note": "只观察；不控制设备。"},
            {"id": "R04", "name": "告警质量与事件归并", "priority": 1, "note": "先归并共同原因，再升级。"},
        ],
        "api": {
            "evaluate": "/api/workbench/evaluate",
            "snapshot": "/api/workbench/snapshot",
            "feedback": "/api/workbench/feedback",
        },
        "boundary": "只观察、只研判、不控制；提醒与正式报警分开。",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "YutaiWorkbench/0.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1:8765")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_file(ROOT / "index.html", "text/html; charset=utf-8")
            return
        if path in ("/000", "/000.html"):
            self._send_file(ROOT / "000.html", "text/html; charset=utf-8")
            return
        if path in ("/00", "/00.html"):
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/#/home")
            self.end_headers()
            return
        if path.startswith("/assets/"):
            rel = path[len("/assets/"):]
            asset_root = (ROOT / "assets").resolve()
            target = (asset_root / rel).resolve()
            try:
                target.relative_to(asset_root)
            except ValueError:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            if target.is_file():
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                if ctype in ("image/jpeg", "image/png", "image/webp", "image/svg+xml"):
                    ctype = ctype
                elif ctype.startswith("text/"):
                    ctype = ctype + "; charset=utf-8"
                self._send_file(target, ctype)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        if path == "/api/workbench/snapshot":
            try:
                self._send_json(load_snapshot())
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if path == "/api/workbench/evaluate":
            try:
                self._send_json(evaluate(load_snapshot()))
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if path == "/api/workbench/config":
            self._send_json(rules_config())
            return
        if path == "/health":
            self._send_json({"ok": True, "ruleset_version": RULESET_VERSION, "time": now_text()})
            return
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 256 * 1024:
            self._send_json({"error": "payload too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json({"error": "invalid json"}, HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/workbench/evaluate":
            snapshot = body.get("snapshot") if isinstance(body, dict) and "snapshot" in body else body
            if not isinstance(snapshot, dict):
                self._send_json({"error": "snapshot must be a json object"}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json(evaluate(snapshot))
            return
        if path == "/api/workbench/feedback":
            try:
                record = {
                    "received_at": now_text(),
                    "payload": body,
                }
                with FEEDBACK_PATH.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                self._send_json({"ok": True, "saved": str(FEEDBACK_PATH)})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def main() -> None:
    parser = argparse.ArgumentParser(description="宇泰董事长工作台本地服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8765, help="端口，默认 8765")
    parser.add_argument("--open", action="store_true", help="启动后打开默认浏览器")
    args = parser.parse_args()

    try:
        load_snapshot()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print("=" * 58)
    print("宇泰董事长工作台 · 本地服务已启动")
    print(f"界面地址: {url}")
    print("接口: /api/workbench/evaluate · /api/workbench/snapshot · /api/workbench/feedback")
    print("模式: 只读演示快照；不连接 PEMS 控制，不执行设备控制")
    print("按 Ctrl+C 停止")
    print("=" * 58)
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()