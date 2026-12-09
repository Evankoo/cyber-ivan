#!/usr/bin/env python3
"""赛博伊万 skill 的本地数据脚本：设置、流派、会话日志、档案读写、交接卡、量表计分、提交打包。

只用标准库。数据目录默认是 ~/赛博伊万/，可用环境变量 CYBER_IVAN_HOME 覆盖；
本机测试时还可以用 ~/.config/cyber-ivan/homes.json 按 skill 所在目录分开（见 README）。
通用数据（设置、会话、个人信息）放在数据目录根下；每个流派的档案放在 流派/<流派>/。
流派相关的规则、模板和量表都来自 skill 里的 schools/<流派>/，脚本本身不写死任何流派。
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

PROTOCOL_VERSION = "v0.8.11"
DEFAULT_SCHOOL = "ACT"
DEFAULT_AI_NAME = "伊万"
DATA_DIR_NAME = "赛博伊万"

SESSION_TYPES = ("首次访谈", "后续会谈", "倾诉会谈")
RISK_LEVELS = ("无", "关注", "高")
GENERAL_FILE = "个人信息.md"
# 根目录给用户看的说明，只由脚本写
GUIDE_FILE = "先看这里.md"
# 提交时，最后一轮回复里提交包路径的占位符
PACKAGE_PLACEHOLDER = "{{提交包}}"
# 交接卡的通用栏；流派可以在 school.json 的 handoff_extra_fields 里再加栏
HANDOFF_FIELDS = ("上次的生活实验", "上次停在哪", "待跟进的风险", "待聊", "最近用过的", "他最后说的话")
# 旧版本交接卡的栏名，读写时自动换成新名字
HANDOFF_RENAMED = {"上次的小行动": "上次的生活实验"}

SKILL_DIR = Path(__file__).resolve().parent.parent
SCHOOLS_DIR = SKILL_DIR / "schools"


HOMES_FILE = Path.home() / ".config" / "cyber-ivan" / "homes.json"

# 检查更新：先连 GitHub，连不上换 jsDelivr 镜像。只读版本文件，不发送任何内容。
# 测试时用环境变量 CYBER_IVAN_UPDATE_SOURCE 换成别的地址模板
UPDATE_SOURCES = (
    "https://raw.githubusercontent.com/Evankoo/cyber-ivan/{ref}/{path}",
    "https://cdn.jsdelivr.net/gh/Evankoo/cyber-ivan@{ref}/{path}",
    "https://fastly.jsdelivr.net/gh/Evankoo/cyber-ivan@{ref}/{path}",
)
RELEASE_FILE = "release.json"
UPDATE_STATE_FILE = ".update-check.json"


def home() -> Path:
    override = os.environ.get("CYBER_IVAN_HOME")
    if override:
        return Path(override).expanduser()
    if HOMES_FILE.exists():
        # 按调用时写的 skill 路径（不跟随链接）找它所在的 skills 目录，比如 ~/.claude/skills
        skills_root = Path(os.path.abspath(sys.argv[0])).parent.parent.parent
        try:
            mapping = json.loads(HOMES_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mapping = {}
        for root, target in (mapping.items() if isinstance(mapping, dict) else []):
            if Path(root).expanduser() == skills_root:
                return Path(target).expanduser()
    return Path.home() / DATA_DIR_NAME


def now() -> str:
    return dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def today() -> str:
    return dt.date.today().strftime("%Y-%m-%d")


def out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def fail(message: str) -> None:
    out({"ok": False, "error": message})
    sys.exit(1)


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def settings_path() -> Path:
    return home() / "设置.json"


def load_settings() -> dict:
    p = settings_path()
    if not p.exists():
        fail("还没有做首次设置，请先运行 setup")
    return read_json(p)


def read_stdin_or_file(file_arg) -> str:
    if file_arg:
        return Path(file_arg).expanduser().read_text(encoding="utf-8")
    data = sys.stdin.read()
    if not data.strip():
        fail("没有收到内容：请从标准输入提供，或用 --file 指定文件")
    return data


# ---------- 流派 ----------

def installed_schools() -> list:
    if not SCHOOLS_DIR.exists():
        return []
    return sorted(p.name for p in SCHOOLS_DIR.iterdir() if (p / "school.json").exists())


def load_school(school_id: str) -> dict:
    p = SCHOOLS_DIR / school_id / "school.json"
    if not p.exists():
        fail(f"没有安装流派 {school_id}，已安装：" + "、".join(installed_schools()))
    return read_json(p)


def school_dir(school_id: str) -> Path:
    return home() / "流派" / school_id


def school_state_path(school_id: str) -> Path:
    return school_dir(school_id) / "流派状态.json"


def load_school_state(school_id: str) -> dict:
    return read_json(school_state_path(school_id))


def fill(text: str, **values) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def school_template(school_id: str, rel: str, **values) -> str:
    text = (SCHOOLS_DIR / school_id / rel).read_text(encoding="utf-8")
    return fill(text, school=school_id, date=today(), protocol=PROTOCOL_VERSION, **values)


def init_school(school_id: str) -> Path:
    """建立一个流派文件夹：按流派包里的模板生成档案骨架。"""
    sc = load_school(school_id)
    d = school_dir(school_id)
    for sub in sc["archive_dirs"]:
        (d / sub).mkdir(parents=True, exist_ok=True)
    for rel, tpl in sc["archive_files"].items():
        atomic_write(d / rel, school_template(school_id, tpl))
    write_json(school_state_path(school_id), {
        "school": school_id, "started_at": now(), "intake_done": False, "last_review": "",
    })
    return d


def note_school_history(text: str) -> None:
    p = home() / GENERAL_FILE
    if p.exists():
        atomic_write(p, p.read_text(encoding="utf-8").rstrip("\n") + f"\n- {today()} {text}\n")


def safe_target(rel: str, s: dict) -> Path:
    """个人信息.md 写在根目录；其余路径都相对当前流派文件夹，且只能写流派包登记过的位置。"""
    rel = rel.replace("\\", "/").lstrip("/")
    if ".." in Path(rel).parts:
        fail("路径不能包含 ..")
    if not rel.endswith(".md"):
        fail("只能写 .md 文件")
    if rel == GENERAL_FILE:
        return home() / rel
    sc = load_school(s["school"])
    prefixes = tuple(d + "/" for d in sc["archive_dirs"])
    files = tuple(k for k in sc["archive_files"] if "/" not in k)
    if not (rel in files or rel.startswith(prefixes)):
        fail("只能写这些位置：" + "、".join((GENERAL_FILE,) + files + prefixes) + "（相对当前流派文件夹）")
    return school_dir(s["school"]) / rel


# ---------- 通用档案模板 ----------

def general_template(user_name: str, school_id: str) -> str:
    return f"""# 个人信息

不分流派，只记事实。

## 基本信息
- 称呼：{user_name}
- 年龄段：
- 在做什么：
- 同意时间：
- 改名记录：

## 安全与就医
- 首次筛查：
- 就医、服药、其他咨询：
- 风险记录：

## 来访原话中的问题

## 约定

## 环境

## 待聊清单

## 流派记录
- {today()} 开始使用 {school_id}
"""


# ---------- 会话 ----------

def session_file(sid: str) -> Path:
    p = home() / "会话" / f"{sid}.jsonl"
    if not p.exists():
        fail(f"找不到会话 {sid}，请先运行 start")
    return p


def session_school(sid: str) -> str:
    first = session_file(sid).read_text(encoding="utf-8").splitlines()[0]
    return json.loads(first).get("school", DEFAULT_SCHOOL)


def sessions_of(school_id: str) -> list:
    sessions = sorted(p.stem for p in (home() / "会话").glob("*.jsonl"))
    return [sid for sid in sessions if session_school(sid) == school_id]


def session_events(sid: str) -> list:
    return [json.loads(line) for line in session_file(sid).read_text(encoding="utf-8").splitlines() if line.strip()]


TRANSCRIPT_DIR = "会话记录"
CITE = re.compile(r"〔([^〔〕]*)〕")
CITE_ONE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2}-\d{2,})\s*#\s*(\d+)\s*$")


def transcript_path(sid: str) -> Path:
    return home() / TRANSCRIPT_DIR / f"{sid}.md"


def case_state(school_id: str, sc: dict, case: str) -> str:
    """个案夹里“控制议程状态”一节第一行写的是哪一档；没有就当最初那一档。"""
    cc = sc["control_check"]
    p = school_dir(school_id) / sc["case_dir"] / f"{case}.md"
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    for i, line in enumerate(lines):
        if line.strip().lstrip("#").strip() == cc["state_heading"]:
            for nxt in lines[i + 1:]:
                if nxt.strip():
                    return next((st for st in cc["states"] if st in nxt), cc["states"][0])
    return cc["states"][0]


def turn_issue(turns: list, ic: dict):
    """到这一轮为止，这次会谈聊的是哪个个案夹、哪个议题。"""
    case = issue = None
    for t in turns:
        if t.get(ic["case_field"]):
            case, issue = t[ic["case_field"]], t.get(ic["issue_field"], "")
        elif t.get(ic["issue_field"]):
            issue = t[ic["issue_field"]]
    return (case, issue or "") if case else None


def issue_history(school_id: str, sc: dict, key) -> dict:
    """这个议题（上次告一段落之后）做过哪些过程、定过几次生活实验，以及他上次说不要整合之后又聊了几次。"""
    ic, field = sc["integration_check"], sc["process_check"]["field"]
    processes, experiments, declined_at, seen = {}, 0, None, []
    for sid in sessions_of(school_id):
        turns = [e for e in session_events(sid) if e.get("event") == "turn"]
        for i, t in enumerate(turns):
            if turn_issue(turns[:i + 1], ic) != key:
                continue
            if sid not in seen:
                seen.append(sid)
            if t.get(ic["closed_field"]):
                processes, experiments, declined_at, seen = {}, 0, None, []
                continue
            if t.get(field):
                processes[t[field]] = processes.get(t[field], 0) + 1
            if str(t.get(ic["experiment_field"], "")).strip():
                experiments += 1
            if t.get(ic["decision_field"]) == ic["declined"]:
                declined_at = sid
    since = len(seen) - seen.index(declined_at) - 1 if declined_at in seen else None
    return {"processes": processes, "experiments": experiments, "sessions_since_declined": since}


def school_card(school_id: str, rel: str) -> str:
    p = SCHOOLS_DIR / school_id / rel
    return p.read_text(encoding="utf-8") if p.exists() else f"（找不到 {rel}）"


def drift_runs(turns: list, tc: dict) -> int:
    """连续 2 轮以上标“岔开”的段数。"""
    runs, cur = 0, 0
    for t in turns:
        cur = cur + 1 if t.get(tc["field"]) == tc["drift"] else 0
        if cur == 2:
            runs += 1
    return runs


def render_transcript(sid: str) -> Path:
    """从会话日志生成可读的会话记录：每轮一节，带跳转点 t<轮次>。更正按最新值显示并注明。"""
    events = session_events(sid)
    fixes = {}
    for e in events:
        if e.get("event") == "correction":
            fixes.setdefault(e["turn"], []).append(e)
    lines = [f"# 会话记录 {sid}", "", "由脚本从会话日志生成，只读；改了也会被覆盖。档案里的依据链接跳到这里。", ""]
    for e in events:
        if e.get("event") != "turn":
            continue
        n = e["turn"]
        shown = dict(e)
        notes = []
        for c in fixes.get(n, []):
            shown[c["field"]] = c["new"]
            notes.append(f"{c['field']} 已更正：{c['reason']}")
        meta = " · ".join(x for x in [f"`{shown.get('step', '')}`", str(e.get("ts", ""))[11:16],
                                      "旁聊" if e.get("off_record") else ""] if x)
        lines += [f'<a id="t{n}"></a>', "", f"### 第 {n} 轮", "", meta, "",
                  f"**他：**{shown.get('user', '')}", "", f"**AI：**{shown.get('ai', '')}", ""]
        lines += [f"> {x}" for x in notes] + ([""] if notes else [])
    turns = [e for e in events if e.get("event") == "turn"]
    tc = load_school(session_school(sid)).get("track_check") if turns else None
    if tc and any(t.get(tc["field"]) for t in turns):
        counts = " · ".join(f"{v} {sum(1 for t in turns if t.get(tc['field']) == v)} 轮" for v in tc["values"])
        lines += ["---", "", f"本次 `{tc['field']}`：{counts}；连续岔开（2 轮以上）{drift_runs(turns, tc)} 次", ""]
    p = transcript_path(sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, "\n".join(lines).rstrip("\n") + "\n")
    return p


def link_citations(text: str, target: Path) -> str:
    """把 〔会话编号#轮次〕 换成跳到会话记录那一轮的链接；会话或轮次不存在就拒绝写入。"""
    def sub(m):
        one = CITE_ONE.match(m.group(1))
        if not one:
            fail(f"依据写法不对：{m.group(0)}；要写成〔会话编号#轮次〕，比如〔2026-11-20-01#38〕，几个依据就写几个")
        sid, n = one.group(1), int(one.group(2))
        if not (home() / "会话" / f"{sid}.jsonl").exists():
            fail(f"依据里的会话不存在：{m.group(0)}")
        turns = sum(1 for e in session_events(sid) if e.get("event") == "turn")
        if not 1 <= n <= turns:
            fail(f"依据里的轮次不存在：{m.group(0)}（会话 {sid} 只有 {turns} 轮）")
        if not transcript_path(sid).exists():
            render_transcript(sid)
        rel = os.path.relpath(transcript_path(sid), target.parent).replace(os.sep, "/")
        return f"[{sid} 第{n}轮]({rel}#t{n})"
    return CITE.sub(sub, text)


def uncited_lines(text: str, stop: str) -> list:
    """个案概念化里有内容、却没带依据链接的条目（表格行、要点、段落），到 stop 那一节为止。"""
    found = []
    lines = text.split("\n")
    started = False
    for i, line in enumerate(lines):
        s = line.strip()
        h = heading(s)
        if h and h[1].startswith(stop):
            break
        if h and h[0] == 2:
            started = True  # 第一个二级标题之前是文件说明，不算
        if not started or not s or h or s.startswith(">") or "把握" in s or re.match(r"^\|[\s|:-]+\|$", s):
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s|:-]+\|$", lines[i + 1].strip()):
            continue  # 表头
        body = re.sub(r"^[-*]\s*", "", s)
        if s.startswith("|"):
            if not "".join(c.strip() for c in s.strip("|").split("|")):
                continue
        elif re.match(r"^[^：:]{0,16}[：:]\s*(待补|说不出)?[。]?$", body) or re.fullmatch(r"(待补|未观察到|没给|无)[。]?", body) \
                or re.fullmatch(r"未触及（.*建立）", body) or body.startswith("已移到个案夹"):
            continue
        if f"{TRANSCRIPT_DIR}/" not in s:  # 推断也要引它依据的那几轮
            found.append(s[:40])
    return found


def ensure_school_files(school_id: str) -> list:
    """旧版本建的流派文件夹缺了新模板登记的文件时补上，已有的文件不动。"""
    sc = load_school(school_id)
    d = school_dir(school_id)
    created = []
    for sub in sc["archive_dirs"]:
        (d / sub).mkdir(parents=True, exist_ok=True)
    for old, new in sc.get("file_renames", {}).items():
        if (d / old).exists() and not (d / new).exists():
            (d / old).rename(d / new)
            created.append(f"{old} → {new}（旧文件名已换成新文件名）")
    for rel, tpl in sc["archive_files"].items():
        if not (d / rel).exists():
            atomic_write(d / rel, school_template(school_id, tpl))
            created.append(rel)
    for rel, renames in sc.get("heading_renames", {}).items():
        p = d / rel
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        new = "\n".join(re.sub(r"^(#{1,6}\s+)(.*?)\s*$", lambda m: m.group(1) + renames.get(m.group(2), m.group(2)), line)
                        for line in text.split("\n"))
        if new != text:
            atomic_write(p, new)
            created.append(rel + "（旧标题已换成新标题）")
    return created


STUCK_HINT = '卡住提醒：第 {step} 步已连续停了 {same} 轮。不做段落总结，也不说出来；从这三种里挑一种往下走：①收窄，挑他说过最重的一句，只聊这一句；②问他："聊到这儿，你觉得最想弄清楚的是哪一块？"；③先放下，写进待聊清单，往下一步走'


def turn_counters(turns: list, sc: dict) -> dict:
    """段落总结、同一步停留、要办法次数、具体时刻各项的检查，都按本次会谈已记的轮次算。"""
    every = sc.get("summary_every", 20)
    stuck = sc.get("stuck_turns", 8)
    since = 0
    for t in reversed(turns):
        if t.get("block_summary"):
            break
        since += 1
    step = str(turns[-1].get("step", "")) if turns else ""
    same = 0
    for t in reversed(turns):
        if str(t.get("step", "")) != step:
            break
        same += 1
    stuck = sc.get("stuck_turns_by_step", {}).get(step, stuck)
    reason = f"距上次段落总结已 {since} 轮" if since >= every else ""
    result = {"turns_since_summary": since, "summary_due": bool(reason), "summary_reason": reason,
              "same_step_turns": same}
    # 同一步停久了不再触发段落总结，只给 AI 一条不说出口的提醒；到点那一轮给一次，之后每再停这么多轮再给一次
    if step and same >= stuck and same % stuck == 0:
        result["stuck_hint"] = STUCK_HINT.format(step=step, same=same)
    value = sc.get("agenda_count_value")
    if value:
        result["agenda_count"] = sum(1 for t in turns if t.get("agenda") == value)
    check = sc.get("slot_check")
    if check and turns and (step in check["steps"] or turns[-1].get(check["field"])):
        merged = {}
        backfilled = []
        mode_field = check.get("mode_field")
        active_mode = ""
        for t in turns:
            # 快看的场景（scene 不是 1）不算进锚点场景的各项
            if str(t.get("scene", "1") or "1") != "1":
                continue
            if mode_field and t.get(mode_field):
                active_mode = str(t[mode_field])
            for k, v in (t.get(check["field"]) or {}).items():
                k = check.get("renamed", {}).get(k, k)
                if str(v).strip():
                    if merged.get(k) == check["unknown"] and v != check["unknown"] and k not in backfilled:
                        backfilled.append(k)
                    merged[k] = v
        if step in check.get("intake_only_default_steps", []):
            active_mode = ""
        mode_spec = check.get("modes", {}).get(active_mode)
        req = mode_spec["required"] if mode_spec else check["required"]
        ask = mode_spec["asked"] if mode_spec else check["asked"]
        missing = [k for k in req if k not in merged or merged[k] == check["unknown"]]
        missing += [k for k in ask if k not in merged]
        result["slots"] = merged
        result["slots_missing"] = missing
        if active_mode:
            result["anchor_mode"] = active_mode
        if backfilled:
            result["slots_backfilled"] = backfilled
    return result


# ---------- 命令 ----------

def pending_scales(school_id: str) -> list:
    """scales.json 里标了 baseline 的量表，测评记录里还没有一条的，按名字列出。"""
    path = SCHOOLS_DIR / school_id / "scales.json"
    sc = load_school(school_id)
    if not path.exists() or "scale_record_file" not in sc:
        return []
    record = school_dir(school_id) / sc["scale_record_file"]
    text = record.read_text(encoding="utf-8") if record.exists() else ""
    specs = json.loads(path.read_text(encoding="utf-8"))
    return [v["name"] for v in specs.values()
            if v.get("baseline") and not re.search(r"^## \d{4}-\d{2}-\d{2} " + re.escape(v["name"]) + r"\s*$", text, re.M)]


def pending_case_confirm(school_id: str) -> dict:
    """个案夹里标了“待确认”、还没请他确认的条目，按个案夹列出。"""
    d = school_dir(school_id) / load_school(school_id)["case_dir"]
    found = {}
    for p in sorted(d.glob("*.md")):
        items = [l.strip()[:60] for l in p.read_text(encoding="utf-8").split("\n")
                 if "待确认" in l and not l.lstrip().startswith(("#", ">"))]
        if items:
            found[p.stem] = items
    return found


def write_guide(school_id: str) -> None:
    """根目录的“先看这里.md”：每个文件夹放什么、最近一次的总结在哪。每次启动和结束时重写。"""
    h = home()
    sc = load_school(school_id)
    d = school_dir(school_id)
    rel = lambda p: os.path.relpath(p, h).replace(os.sep, "/")
    sessions = sorted(p.stem for p in (d / sc["summary_dir"]).glob("*.md"))
    lines = ["# 先看这里", "",
             "这个文件夹是你和赛博伊万聊天的全部记录，只存在你自己的电脑上。这份说明由程序自动生成，每次聊完会更新，不用改它。", ""]
    if sessions:
        lines += [f"**最近一次聊的总结：**[{sessions[-1]}](<{rel(d / sc['summary_dir'] / (sessions[-1] + '.md'))}>)", ""]
    lines += ["| 位置 | 放什么 |", "|---|---|"]
    for path, desc in sc.get("guide_entries", []):
        target = d / path
        lines.append(f"| [{rel(target)}](<{rel(target)}>) | {desc} |")
    cases = sorted(p.stem for p in (d / sc["case_dir"]).glob("*.md"))
    if cases:
        lines.append("| 个案夹里现在有 | " + "、".join(f"[{c}](<{rel(d / sc['case_dir'] / (c + '.md'))}>)" for c in cases) + " |")
    lines += [f"| [{GENERAL_FILE}](<{GENERAL_FILE}>) | 关于你的基本情况，不管用哪种方法都共用 |",
              f"| [{TRANSCRIPT_DIR}/](<{TRANSCRIPT_DIR}/>) | 每次聊天的逐轮记录，能直接读；档案里的依据链接跳到这里 |",
              "| 会话/ | 程序用的原始记录，不用打开 |",
              "| 设置.json | 程序用的设置，不用打开 |",
              "| 待发送/ | 你说\"提交\"后生成的压缩包，发给伊万本人 |"]
    atomic_write(h / GUIDE_FILE, "\n".join(lines) + "\n")


def cmd_status(args) -> None:
    h = home()
    if not settings_path().exists():
        out({"ok": True, "first_run": True, "home": str(h), "default_ai_name": DEFAULT_AI_NAME,
             "school": DEFAULT_SCHOOL, "school_name": load_school(DEFAULT_SCHOOL)["name"],
             "installed_schools": installed_schools(), "protocol_version": PROTOCOL_VERSION})
        return
    s = load_settings()
    school_id = s["school"]
    sc = load_school(school_id)
    created = ensure_school_files(school_id)
    write_guide(school_id)
    state = load_school_state(school_id)
    d = school_dir(school_id)
    sessions = sessions_of(school_id)
    since_review = len([x for x in sessions if x > state.get("last_review", "")])
    last_summary = None
    if sessions:
        sp = d / sc["summary_dir"] / f"{sessions[-1]}.md"
        if sp.exists():
            last_summary = sp.read_text(encoding="utf-8")
    days_since_last = None
    unfinished = None
    if sessions:
        events = session_events(sessions[-1])
        try:
            started = dt.datetime.strptime(events[0]["ts"][:10], "%Y-%m-%d").date()
            days_since_last = (dt.date.today() - started).days
        except (KeyError, ValueError):
            pass
        if not any(e.get("event") == "session_end" for e in events):
            unfinished = {"session_id": sessions[-1], "path": str(session_file(sessions[-1])),
                          "transcript": str(render_transcript(sessions[-1])),
                          "turns": sum(1 for e in events if e.get("event") == "turn")}
    for p in (h / "会话").glob("*.jsonl"):
        if not transcript_path(p.stem).exists():
            render_transcript(p.stem)
    out({
        "ok": True,
        "first_run": False,
        "home": str(h),
        "ai_name": s["ai_name"],
        "user_name": s["user_name"],
        "user_code": s["user_code"],
        "school": school_id,
        "school_name": sc["name"],
        "school_dir": str(d),
        "school_rules": str(SCHOOLS_DIR / school_id / "SCHOOL.md"),
        "installed_schools": installed_schools(),
        "used_schools": sorted(p.name for p in (h / "流派").iterdir() if p.is_dir()),
        "protocol_version": PROTOCOL_VERSION,
        "general_intake_done": s.get("general_intake_done", False),
        "school_intake_done": state.get("intake_done", False),
        "session_count": len(sessions),
        "recent_sessions": sessions[-5:],
        "last_summary": last_summary,
        "handoff": renamed_handoff(state.get("handoff")),
        "pending_scales": pending_scales(school_id),
        "pending_case_confirm": pending_case_confirm(school_id),
        "days_since_last": days_since_last,
        "last_session_ended": unfinished is None,
        "unfinished_session": unfinished,
        "case_folders": sorted(p.stem for p in (d / sc["case_dir"]).glob("*.md")),
        "review_due": since_review >= sc.get("review_every", 4),
        "pending_submissions": sorted(p.name for p in (h / "待发送").glob("*.zip")),
        "summary_every": sc.get("summary_every", 20),
        "created_files": created,
        "update_available": check_update(s),
    })


def cmd_setup(args) -> None:
    h = home()
    if settings_path().exists():
        fail("已经做过首次设置；改名字请用 rename，换流派请用 switch-school")
    school_id = args.school or DEFAULT_SCHOOL
    load_school(school_id)
    for d in ("会话", "流派", "待发送"):
        (h / d).mkdir(parents=True, exist_ok=True)
    data = {
        "ai_name": (args.ai_name or "").strip() or DEFAULT_AI_NAME,
        "user_name": args.user_name.strip(),
        "user_code": secrets.token_hex(4),
        "school": school_id,
        "created_at": now(),
        "protocol_version": PROTOCOL_VERSION,
        "general_intake_done": False,
        "submit_url": "",
    }
    write_json(settings_path(), data)
    atomic_write(h / GENERAL_FILE, general_template(data["user_name"], school_id))
    d = init_school(school_id)
    write_guide(school_id)
    out({"ok": True, "home": str(h), "school_dir": str(d),
         **{k: data[k] for k in ("ai_name", "user_name", "user_code", "school")}})


def cmd_switch_school(args) -> None:
    s = load_settings()
    target = args.to
    load_school(target)
    if target == s["school"]:
        fail(f"当前流派已经是 {target}")
    resumed = school_dir(target).exists()
    if not resumed:
        init_school(target)
    old = s["school"]
    s["school"] = target
    write_json(settings_path(), s)
    note_school_history(f"{old} → {target}" + ("（回到原来的流派文件夹）" if resumed else "（新开流派文件夹）"))
    state = load_school_state(target)
    out({"ok": True, "from": old, "to": target, "resumed": resumed, "school_dir": str(school_dir(target)),
         "school_rules": str(SCHOOLS_DIR / target / "SCHOOL.md"), "school_intake_done": state["intake_done"]})


def cmd_rename(args) -> None:
    s = load_settings()
    changes = []
    if args.ai_name:
        changes.append(f"AI 名字 {s['ai_name']} → {args.ai_name}")
        s["ai_name"] = args.ai_name
    if args.user_name:
        changes.append(f"称呼 {s['user_name']} → {args.user_name}")
        s["user_name"] = args.user_name
    if not changes:
        fail("请给 --ai-name 或 --user-name")
    write_json(settings_path(), s)
    p = home() / GENERAL_FILE
    if p.exists():
        text = p.read_text(encoding="utf-8")
        text = text.replace("- 改名记录：", f"- 改名记录：{today()} " + "；".join(changes) + "；", 1)
        atomic_write(p, text)
    out({"ok": True, "changes": changes})


def cmd_start(args) -> None:
    s = load_settings()
    if args.type not in SESSION_TYPES:
        fail("会谈类型只能是：" + "、".join(SESSION_TYPES))
    school_id = s["school"]
    sc = load_school(school_id)
    h = home()
    n = 1
    while (h / "会话" / f"{today()}-{n:02d}.jsonl").exists():
        n += 1
    sid = f"{today()}-{n:02d}"
    header = {"event": "session_start", "session_id": sid, "type": args.type, "client": args.client,
              "school": school_id, "protocol_version": PROTOCOL_VERSION, "ts": now()}
    (h / "会话" / f"{sid}.jsonl").write_text(json.dumps(header, ensure_ascii=False) + "\n", encoding="utf-8")
    atomic_write(school_dir(school_id) / sc["summary_dir"] / f"{sid}.md",
                 school_template(school_id, sc["summary_template"], session_id=sid, session_type=args.type))
    out({"ok": True, "session_id": sid, "type": args.type, "school": school_id, "home": str(h),
         "summary_file": str(school_dir(school_id) / sc["summary_dir"] / f"{sid}.md")})


def read_entry(file_arg) -> dict:
    try:
        entry = json.loads(read_stdin_or_file(file_arg))
    except json.JSONDecodeError as e:
        fail(f"日志不是合法的 JSON：{e}")
    if not isinstance(entry, dict):
        fail("日志必须是一个 JSON 对象")
    return entry


def cmd_log(args) -> None:
    out(record_turn(args.session, read_entry(args.file)))


def record_turn(sid: str, entry: dict) -> dict:
    p = session_file(sid)
    if any(e.get("event") == "session_end" for e in session_events(sid)):
        fail(f"会话 {sid} 已经结束，不能再记日志；记错了用 correct 追加更正")
    for key in ("user", "ai"):
        if not isinstance(entry.get(key), str):
            fail(f"缺少字段 {key}（必须是原文字符串）")
        if not entry[key].strip():
            fail(f"{key} 不能为空；没有用户输入的一轮，user 写 \"（无）\"")
    risk = entry.get("risk", "无")
    if risk not in RISK_LEVELS:
        fail("risk 只能是：" + "、".join(RISK_LEVELS))
    school_id = session_school(sid)
    sc = load_school(school_id)
    for key in ("step", "scene"):
        if key in entry and not isinstance(entry[key], str):
            entry[key] = str(entry[key])
    if entry.get("case_folder"):
        cases = sorted(p.stem for p in (school_dir(school_id) / sc["case_dir"]).glob("*.md"))
        if entry["case_folder"] not in cases:
            fail(f"case_folder 只能写已有的个案夹：" + "、".join(cases) + "；还没建的先记进“我自己”，建了再用新名字")
    for key in ("off_record", "risk_asked", "rupture", "issue_closed"):
        if key in entry and not isinstance(entry[key], bool):
            fail(f"{key} 只能是 true 或 false")
    for field, allowed in sc.get("log_enums", {}).items():
        if field in entry and entry[field] not in allowed:
            fail(f"{field} 只能是：" + "、".join(a or "（空）" for a in allowed))
    check = sc.get("slot_check")
    if check and check.get("mode_field") and entry.get(check["mode_field"]) in check.get("modes", {}) \
            and str(entry.get("step", "")) in check.get("intake_only_default_steps", []):
        fail(f"首访 {entry.get('step')} 要完整细看一个具体场景，不用精简锚点模式（{entry[check['mode_field']]}）")
    if check and check["field"] in entry:
        slots = entry[check["field"]]
        if not isinstance(slots, dict) or not all(isinstance(v, str) for v in slots.values()):
            fail(f"{check['field']} 必须是 {{项: 原话}}，问过但说不出的写 \"{check['unknown']}\"")
        for old, new in check.get("renamed", {}).items():
            if old in slots and new not in slots:
                value = slots.pop(old)
                heads = check.get("prefixed", {}).get(new, [])
                if heads and value != check["unknown"] and not value.startswith(tuple(heads)) \
                        and not value.startswith(tuple(check.get("prefix_renamed", {}))):
                    value = check.get("renamed_prefix", "") + value
                slots[new] = value
        for key in check.get("prefixed", {}):
            for old, new in check.get("prefix_renamed", {}).items():
                if str(slots.get(key, "")).startswith(old):
                    slots[key] = new + slots[key][len(old):]
        unknown = [k for k in slots if k not in check["required"] + check["asked"] + check.get("optional", [])]
        if unknown:
            fail(f"{check['field']} 里不认识的项：" + "、".join(unknown))
        for key, heads in check.get("prefixed", {}).items():
            value = slots.get(key)
            if value and value != check["unknown"] and not value.startswith(tuple(heads)):
                fail(f"{check['field']} 的“{key}”要以" + "或".join(f"“{h}”" for h in heads)
                     + f"开头，比如“{heads[0]}被人看出来我不行”；问过说不出写“{check['unknown']}”")
    intake = str(entry.get("step", "")).startswith("i")
    pc, cc = sc.get("process_check"), sc.get("control_check")
    if pc and not intake and entry.get(pc["require_with"]) and not entry.get(pc["field"]):
        fail(f"写判断卡的这一轮要写 {pc['field']}：判断卡选的过程，六个之一；创造性无望不由判断卡选")
    if pc and entry.get(pc["switch_field"]) and not entry.get(pc["field"]):
        fail(f"写了 {pc['switch_field']}，也要写换到的过程 {pc['field']}")
    if cc and entry.get(cc["field"], cc["none"]) != cc["none"] and not str(entry.get(cc["quote_field"], "")).strip():
        fail(f"{cc['field']} 不是“{cc['none']}”时，要在 {cc['quote_field']} 写他的原话")
    rc = sc.get("rating_check")
    for key in (rc["before"], rc["after"]) if rc else ():
        if key in entry and (isinstance(entry[key], bool) or not isinstance(entry[key], int) or not 0 <= entry[key] <= 10):
            fail(f"{key} 只能是 0–10 的整数；他不想打就不写这个字段")
    events = session_events(sid)
    turns = [e for e in events if e.get("event") == "turn"]
    tc = sc.get("track_check")
    if tc and not str(entry.get("step", "")).startswith("i") and not entry.get(tc["field"]) and any(
            str(t.get("checkpoint", "")).startswith(tc["after_checkpoint"] + "通过") for t in turns):
        fail(f"具体时刻已经落定，每一轮都要写 {tc['field']}：" + " / ".join(tc["values"])
             + "，按这个顺序判断，先中先选")
    turn = len(turns) + 1
    record = {"event": "turn", "turn": turn, "ts": now(), "school": school_id,
              "protocol_version": PROTOCOL_VERSION, **entry}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    render_transcript(sid)
    result = {"ok": True, "session_id": sid, "turn": turn, "risk": risk, **turn_counters(turns + [record], sc)}
    if entry.get("block_summary") and "到目前为止" not in entry["ai"]:
        result["summary_warning"] = "这一轮写了段落总结，但没说给他听；下一轮先把\"到目前为止\"的小结说给他听，再接着聊"
    if entry.get("block_summary") and str(home()) not in entry["ai"]:
        result["location_warning"] = f"小结里没说档案在哪；下一轮补一句：\"这些都记在你电脑上的 {home()}/ 里，想翻随时可以。\""
    all_turns = turns + [record]
    if tc and entry.get(tc["field"]) == tc["drift"]:
        run = 0
        for t in reversed(all_turns):
            if t.get(tc["field"]) != tc["drift"]:
                break
            run += 1
        if run >= 2 and all(t.get("risk", "无") == "无" for t in all_turns[-run:]):
            n = drift_runs(all_turns, tc)
            anchor = next((t["anchor_moment"] for t in reversed(all_turns) if t.get("anchor_moment")), "今天那件事")
            say = tc["tiers"][min(n, len(tc["tiers"])) - 1].replace("{anchor}", anchor)
            result["drift_warning"] = f"本次第 {n} 次岔开（已连续 {run} 轮）。下一轮照着说：{say}"
    if entry.get("risk_asked") and any(t.get("risk_asked") for t in turns):
        first = next(t["turn"] for t in turns if t.get("risk_asked"))
        result["risk_ask_warning"] = (f"本次第 {first} 轮已经问过安全问题。没有新的明确信号（想死、不想活了、想伤害自己）就不再问，"
                                      "留在他身上；他回避或不答，接住放下，risk 记“关注”")
    if entry.get("rupture"):
        result["rupture_guide"] = sc.get("rupture_guide", "下一轮由他决定聊什么，不回到刚才的问题")
    session_type = events[0].get("type")
    if cc and not intake and entry.get(cc["field"], cc["none"]) != cc["none"] \
            and not any(t.get(cc["field"], cc["none"]) != cc["none"] for t in turns):
        case = (turn_issue(all_turns, sc["integration_check"]) or (cc["default_case"],))[0] \
            if sc.get("integration_check") else cc["default_case"]
        state = case_state(school_id, sc, case)
        step = str(entry.get("step", ""))
        say = cc["by_step"].get("4" if step.startswith("4") else step, cc["by_step"]["1"])
        card = (f"本次第一次出现控制信号（第 {turn} 轮：“{entry[cc['quote_field']]}”），唤起创造性无望。"
                f"个案夹“{case}”的控制议程状态：{state}。这一轮：{say}。")
        if not (pc and any(t.get(pc["require_with"]) for t in turns)):
            card += f"写判断卡时照常选一个过程；4a 之前的第 3 步：{cc['weight'][state]}"
        result["ch_card"] = card
    if pc and entry.get(pc["field"]):
        focus = entry[pc["field"]]
        result["process_card"] = school_card(school_id, f"{pc['card_dir']}/{focus}.md")
        key = turn_issue(all_turns, sc["integration_check"]) if sc.get("integration_check") else None
        if key:
            result["process_history"] = issue_history(school_id, sc, key)["processes"]
        if entry.get(pc["switch_field"]) and sum(1 for t in turns if t.get(pc["switch_field"])) >= pc["max_switches"]:
            result["focus_switch_warning"] = "这次会谈已经换过一次过程了。不再整段换，回到本次的过程；碰到别的过程跟一下就回来"
        signals = [t for t in all_turns if cc and t.get(cc["field"], cc["none"]) != cc["none"]]
        if cc and entry.get(pc["require_with"]) and signals \
                and not any(str(t.get("step", "")) == cc["ch_step"] for t in turns):
            case = key[0] if key else cc["default_case"]
            state = case_state(school_id, sc, case)
            if state != cc["states"][-1]:
                first = signals[0]
                result["ch_due"] = (f"这次第 {first['turn']} 轮唤起过创造性无望（“{first.get(cc['quote_field'], '')}”），"
                                    f"个案夹“{case}”状态：{state}。4a 之前先做第 3 步：{cc['weight'][state]}；做完有时间再进 4a")
    if rc and rc["after"] in entry:
        focus = next((t[pc["field"]] for t in reversed(all_turns) if pc and t.get(pc["field"])), None)
        last_focus = max((i for i, t in enumerate(all_turns) if pc and t.get(pc["field"])), default=-1)
        before = next((t[rc["before"]] for t in reversed(all_turns[last_focus + 1:]) if rc["before"] in t), None)
        after, way = entry[rc["after"]], rc["direction"].get(focus)
        if way is None:
            result["rating_change"] = f"{focus or '这次'}只问练习后：{after} 分，记下"
        elif before is None:
            result["rating_change"] = f"只有练习后的分数 {after}，练习前没问；会谈总结如实写"
        else:
            moved = "没变" if after == before else ("往上" if after > before else "往下")
            verdict = ("往做到的方向变了" if moved == way else
                       ("没变，照实记" if moved == "没变" else
                        "往反方向走了，照实记，不评价；停一下问一句刚才做的时候是什么让它更紧或更烦了，换个不硬碰它的路子，记进概念化"))
            result["rating_change"] = f"{focus}：练习前 {before} → 练习后 {after}，{verdict}"
    ic = sc.get("integration_check")
    if ic and str(entry.get("checkpoint", "")).startswith(ic["checkpoint"] + "通过") \
            and risk == "无" and session_type != "倾诉会谈":
        key = turn_issue(all_turns, ic)
        if key:
            h = issue_history(school_id, sc, key)
            quiet = h["sessions_since_declined"] is not None and h["sessions_since_declined"] < ic["quiet_sessions"]
            if len(h["processes"]) >= ic["min_processes"] and h["experiments"] >= ic["min_experiments"] and not quiet:
                name = key[0] + (f" · {key[1]}" if key[1] else "")
                result["integration_hint"] = (
                    f"“{name}”这个议题做过 {len(h['processes'])} 个过程（" + "、".join(h["processes"])
                    + f"），定过 {h['experiments']} 次生活实验，可以整合了。今天他带来的不是一件很难受的新事，"
                    "就先问他要不要一起回头看看这一路，日志写 integration：要 / 不要；要就按整合卡做（step 写“整合”）")
    if ic and str(entry.get("step", "")) == ic["step"] and not any(str(t.get("step", "")) == ic["step"] for t in turns):
        result["integration_card"] = school_card(school_id, ic["card"])
    uc = sc.get("update_check")
    if uc and session_type == "后续会谈" and str(entry.get("step", "")) == uc["step"] \
            and not any(str(t.get("step", "")) == uc["step"] for t in turns) \
            and all(t.get("risk", "无") == "无" for t in all_turns):
        new = newer_release(load_update_state().get("latest"))
        if new and load_settings().get("check_updates", True) is not False:
            result["update_note"] = ("在收尾里照着说一句：“赛博伊万有新版本了（" + new["version"] + "）：" + new["notes"]
                                     + "想更新就说一声‘更新’，你之前的记录都不会动。”他说“更新”再运行 ivan.py update")
    al = sc.get("analysis_label")
    if al:
        bad = [f for f in al["fields"] if str(entry.get(f, "")).strip() and not str(entry[f]).strip().startswith(al["prefix"])]
        if bad:
            result["analysis_label_warning"] = ("、".join(bad) + " 没以“" + al["prefix"] + "”开头。有的 AI 软件会把这些显示给他看："
                                                "下一轮起写成“" + al["prefix"] + "……”，一两句大白话，不评判；分析也不要写进回复正文")
    fc = sc.get("feeling_check")
    if fc and str(entry.get("step", "")) in fc["steps"]:
        here = [t for t in turns + [record] if str(t.get("step", "")) == str(entry.get("step", ""))]
        if len(here) >= fc["turns"] and not any(t.get(fc["field"]) for t in here):
            result["ch_feeling_warning"] = (f"这一步已经 {len(here)} 轮，还没问到他心里的体验。下一轮先别问办法，"
                                            "问他那个目标没做到时心里是什么滋味；拿到了在那一轮日志写 " + fc["field"])
    qc = sc.get("question_check")
    if qc and not entry.get("block_summary") and risk != "高" and str(entry.get("step", "")) not in qc["exempt_steps"]:
        q = entry["ai"].count("？") + entry["ai"].count("?")
        if q > qc["max"]:
            result["question_warning"] = f"这一轮问了 {q} 个问题；下一轮只问一个，让他好答"
    oc = sc.get("opening_check")
    if oc and str(entry.get("step", "")) == oc["step"] and risk == "无" and events[0].get("type") != "倾诉会谈":
        opening = [t for t in turns + [record] if str(t.get("step", "")) == oc["step"]]
        if len(opening) >= oc["turns"] and not any(
                str(t.get("checkpoint", "")).startswith(oc["checkpoint"] + "通过") for t in opening):
            result["opening_warning"] = (f"开场已经 {len(opening)} 轮，还没落到一件具体的事；下一轮请他挑最近的一次："
                                         "是什么时候、在哪儿、发生了什么。落到了就在那一轮记检查点" + oc["checkpoint"] + "通过")
    pc = sc.get("phrase_check")
    hits = [b for b in sc.get("phrase_check_all", []) if re.search(b["pattern"], entry["ai"])]
    if pc and entry.get("step") in pc["steps"]:
        hits += [b for b in pc["banned"] if re.search(b["pattern"], entry["ai"])]
    if hits:
        result["phrase_warning"] = "这一轮用了不说的话：" + "；".join(
            f"「{re.search(b['pattern'], entry['ai']).group(0)}」→ 换成{b['say_instead']}" for b in hits)
    checkpoint = str(entry.get("checkpoint", ""))
    if check and check.get("checkpoint") and checkpoint.startswith(check["checkpoint"] + "通过") and result.get("slots_missing"):
        result["warning"] = f"检查点{check['checkpoint']}标了通过，但还缺：" + "、".join(result["slots_missing"])
    return result


def cmd_correct(args) -> None:
    p = session_file(args.session)
    turns = [e for e in session_events(args.session) if e.get("event") == "turn"]
    if not 1 <= args.turn <= len(turns):
        fail(f"会话 {args.session} 只有 {len(turns)} 轮")
    if not args.reason.strip():
        fail("请用 --reason 写明为什么更正")
    raw = read_stdin_or_file(args.file)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = raw.rstrip("\n")
    record = {"event": "correction", "ts": now(), "turn": args.turn, "field": args.field,
              "old": turns[args.turn - 1].get(args.field), "new": value, "reason": args.reason}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    render_transcript(args.session)
    out({"ok": True, "session_id": args.session, "correction": record})


GENERAL_INTAKE_STEPS = ["i1", "i2", "i3", "i4"]


def logged_steps(school_id=None) -> set:
    """所有会话里记过的步骤号；给了流派就只算这个流派的会话。"""
    steps = set()
    for p in (home() / "会话").glob("*.jsonl"):
        for line in p.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            if e.get("event") == "turn" and (school_id is None or e.get("school") == school_id):
                steps.add(str(e.get("step", "")))
    return steps


def renamed_handoff(card):
    if not isinstance(card, dict):
        return card
    return {HANDOFF_RENAMED.get(k, k) if HANDOFF_RENAMED.get(k) not in card else k: v for k, v in card.items()}


def cmd_handoff(args) -> None:
    p = session_file(args.session)
    try:
        card = json.loads(read_stdin_or_file(args.file))
    except json.JSONDecodeError as e:
        fail(f"交接卡不是合法的 JSON：{e}")
    school_id = session_school(args.session)
    fields = list(HANDOFF_FIELDS) + load_school(school_id).get("handoff_extra_fields", [])
    if not isinstance(card, dict):
        fail("交接卡必须是一个 JSON 对象")
    card = renamed_handoff(card)
    missing = [k for k in fields if k not in card]
    if missing:
        fail("交接卡缺这些栏（没有内容就写\"无\"）：" + "、".join(missing))
    extra = [k for k in card if k not in fields]
    if extra:
        fail("交接卡里不认识的栏：" + "、".join(extra) + "；可用的栏：" + "、".join(fields))
    for key, words in load_school(school_id).get("handoff_status_words", {}).items():
        items = [x.strip() for x in re.split(r"[；;\n]", str(card.get(key, ""))) if x.strip()]
        bad = [x for x in items if not any(w in x for w in words)]
        if not items or bad:
            fail(f"交接卡“{key}”每一条都要带状态（" + " / ".join(words) + "）"
                 + (f"，这几条没带：" + "；".join(bad) if bad else "") + "；没有目标就写“没给”")
    record = {"session_id": args.session, "written_at": now(), **{k: card[k] for k in fields}}
    state = load_school_state(school_id)
    state["handoff"] = record
    write_json(school_state_path(school_id), state)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"event": "handoff", "ts": now(), "card": record}, ensure_ascii=False) + "\n")
    result = {"ok": True, "session_id": args.session, "school": school_id, "handoff": record}
    turns = [e for e in session_events(args.session) if e.get("event") == "turn"]
    if turns:
        result["last_step"] = str(turns[-1].get("step", ""))
    intake = load_school(school_id).get("intake_steps", [])
    if intake and any(str(t.get("step", "")).startswith("i") for t in turns) and intake[-1] not in {str(t.get("step", "")) for t in turns}:
        result["warning"] = (f"首访还没记到 {intake[-1]}（小结与收尾）。如果是停在这里，“上次停在哪”写实际停的那一步"
                             f"（最后记的是 {result.get('last_step', '无')}），不要写“都做完了”；下次从这一步接着")
    out(result)


def cmd_end(args) -> None:
    p = session_file(args.session)
    if any(e.get("event") == "session_end" for e in session_events(args.session)):
        fail(f"会话 {args.session} 已经结束过了")
    school_id = session_school(args.session)
    if args.general_done:
        lack = [s for s in GENERAL_INTAKE_STEPS if s not in logged_steps()]
        if lack:
            fail("通用首访还有这些步骤没记过日志，不能加 --general-done：" + "、".join(lack) + "；没做完就不加，下次从这里接着")
    if args.intake_complete:
        school = load_school(school_id)
        optional = set(school.get("intake_optional_steps", []))
        lack = [s for s in school.get("intake_steps", []) if s not in optional and s not in logged_steps(school_id)]
        if lack:
            fail("流派首访还有这些步骤没记过日志，不能加 --intake-complete：" + "、".join(lack) + "；没做完就不加，下次从这里接着")
    end_event = {"event": "session_end", "ts": now()}
    if args.repaired:
        end_event["repaired"] = True
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(end_event, ensure_ascii=False) + "\n")
    s = load_settings()
    if args.general_done:
        s["general_intake_done"] = True
        write_json(settings_path(), s)
    state = load_school_state(school_id)
    if args.intake_complete:
        state["intake_done"] = True
    if args.reviewed:
        state["last_review"] = args.session
    write_json(school_state_path(school_id), state)
    result = {"ok": True, "session_id": args.session, "school": school_id, "repaired": args.repaired,
              "general_intake_done": s.get("general_intake_done", False), "school_intake_done": state["intake_done"]}
    warnings = []
    if (state.get("handoff") or {}).get("session_id") != args.session:
        warnings.append("这次会谈还没有写交接卡，请用 handoff 补上")
    if not args.repaired and not any(str(home()) in e.get("ai", "") for e in session_events(args.session)
                                     if e.get("event") == "turn"):
        warnings.append(f"这次会谈从没告诉他档案在哪；下次开场先说一句：聊过的都记在 {home()}/ 里")
    if not args.repaired:
        started = dt.datetime.strptime(session_events(args.session)[0]["ts"], "%Y-%m-%d %H:%M:%S%z").timestamp()
        d = school_dir(school_id)
        stale = [rel for rel in load_school(school_id).get("update_each_session", [])
                 if not (d / rel).exists() or (d / rel).stat().st_mtime < started]
        if stale:
            warnings.append("这次会谈还没有更新：" + "、".join(stale))
        cite = load_school(school_id).get("cite_check")
        if cite and (d / cite["file"]).exists():
            lack = uncited_lines((d / cite["file"]).read_text(encoding="utf-8"), cite["stop"])
            if lack:
                warnings.append(f"{cite['file']} 里有 {len(lack)} 条没带依据〔会话编号#轮次〕，比如：" + "；".join(lack[:3]))
            cc = load_school(school_id).get("concept_check")
            if cc and (d / cc["file"]).exists():
                probs = concept_problems((d / cc["file"]).read_text(encoding="utf-8"), cc)
                if probs:
                    warnings.append(f"{cc['file']} 没过写法检查，用 ivan.py write 改好再结束：" + "；".join(probs[:4]))
        sc = load_school(school_id)
        touched = sorted({e["case_folder"] for e in session_events(args.session)
                          if e.get("event") == "turn" and e.get("case_folder")})
        for name in touched:
            cp = d / sc["case_dir"] / f"{name}.md"
            if not cp.exists():
                continue
            if cp.stat().st_mtime < started:
                warnings.append(f"这次聊到了个案夹“{name}”，但它这次没有更新")
            if cite:
                lack = uncited_lines(cp.read_text(encoding="utf-8"), "\0")
                if lack:
                    warnings.append(f"个案夹“{name}”里有 {len(lack)} 条没带依据〔会话编号#轮次〕，比如：" + "；".join(lack[:3]))
    if warnings:
        result["warning"] = "；".join(warnings)
    write_guide(school_id)
    out(result)


def cmd_open(args) -> None:
    """在用户的文件管理器里打开数据目录，或其中的一个文件或文件夹。"""
    rel = (args.path or "").replace("\\", "/").strip("/")
    if ".." in Path(rel).parts:
        fail("路径不能包含 ..")
    target = home() / rel if rel else home()
    if not target.exists():
        fail(f"没有这个文件或文件夹：{target}")
    if sys.platform == "darwin":
        cmd = ["open", str(target)]
    elif sys.platform.startswith("win"):
        cmd = ["explorer", str(target)]
    else:
        cmd = ["xdg-open", str(target)]
    if args.dry_run:
        out({"ok": True, "path": str(target), "command": cmd, "opened": False})
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(target))  # explorer 的返回码不可靠，用 startfile
        else:
            subprocess.run(cmd, check=True, capture_output=True, timeout=15)
    except Exception as e:
        out({"ok": False, "path": str(target), "error": f"打不开：{e}；把路径告诉他，教他手动打开"})
        sys.exit(1)
    out({"ok": True, "path": str(target), "opened": True})


def section_body(lines: list, title: str):
    """返回 (起始行号, 结束行号)：标题正好是 title 的那一节，到下一个同级或更高级标题为止；没有返回 None。"""
    start = level = None
    for i, line in enumerate(lines):
        h = heading(line.strip())
        if not h:
            continue
        if start is None and h[1] == title:
            start, level = i, h[0]
        elif start is not None and h[0] <= level:
            return start + 1, i
    return (start + 1, len(lines)) if start is not None else None


def normalize_concept(text: str, cc: dict) -> str:
    """AI 自我觉察那一行紧贴在表格下面时，Markdown 会把它当成表格的一行；前面补一个空行。"""
    lines = text.split("\n")
    out_lines = []
    for line in lines:
        if line.strip().startswith(cc.get("self_note", "AI 自我觉察：")) and out_lines and out_lines[-1].strip().startswith("|"):
            out_lines.append("")
        out_lines.append(line)
    return "\n".join(out_lines)


def concept_problems(text: str, cc: dict) -> list:
    """个案概念化的写法检查：不合格的地方逐条列出，怎么改也写清楚。"""
    lines = text.split("\n")
    probs = []
    rf = cc.get("reformulation")
    if rf:
        rng = section_body(lines, rf["section"])
        if rng is None:
            probs.append(f"找不到小节“{rf['section']}”")
        else:
            body = [re.sub(r"^[-*]\s*", "", l.strip()) for l in lines[rng[0]:rng[1]]]
            for label in rf["labels"]:
                hit = [b for b in body if b.startswith(label)]
                if not hit:
                    probs.append(f"1b 缺“{label}”这一行：1b 要分四行写（" + "、".join(rf["labels"]) + "），说不清的写“待补”，不拼凑")
                    continue
                value = hit[0][len(label):].strip()
                if not value or not any(k in value for k in rf["ok"]):
                    probs.append(f"1b“{label}”要带依据〔会话编号#轮次〕，没问到就写“待补”：{hit[0][:40]}")
    rt = cc.get("results_table")
    if rt:
        rng = section_body(lines, rt["section"])
        if rng:
            rows = [l.strip() for l in lines[rng[0]:rng[1]] if l.strip().startswith("|")]
            for row in rows[2:]:
                cells = [c.strip() for c in row.strip("|").split("|")]
                for ci in rt["columns"]:
                    cell = cells[ci] if ci < len(cells) else ""
                    if not any(k in cell for k in rt["ok"]):
                        probs.append(f"挖掘清单这一行的结果不是他的原话：{row[:50]}；他说过的加引号写原话，没说过的写“推断”或“说不出”")
                        break
    for b in cc.get("banned", []):
        m = re.search(b["pattern"], text)
        if m:
            probs.append(f"不写“{m.group(0)}”：" + b["say"])
    nf = cc.get("no_ai_friction")
    if nf:
        for title in nf["sections"]:
            rng = section_body(lines, title)
            if not rng:
                continue
            for l in lines[rng[0]:rng[1]]:
                m = re.search(nf["pattern"], l)
                if m and "向 AI 要办法" not in l:
                    probs.append(f"“{title}”里有“{m.group(0)}”：" + nf["say"])
                    break
    rv = cc.get("review")
    if rv:
        rng = section_body(lines, rv["section"])
        if rng:
            for l in lines[rng[0]:rng[1]]:
                s = l.strip()
                if not s or s in rv["empty"] or s.startswith(">"):
                    continue
                if not any(s.startswith(p) for p in rv["prefixes"]):
                    probs.append(f"第 10 部分有不是回顾或整合的条目：{s[:40]}；" + rv["say"])
                    break
    return probs


def check_concept(target: Path, text: str) -> str:
    """写个案概念化前先整理、再检查；不合格就拒绝写入。"""
    s = load_settings()
    cc = load_school(s["school"]).get("concept_check")
    if not cc or target.name != cc["file"]:
        return text
    text = normalize_concept(text, cc)
    probs = concept_problems(text, cc)
    if probs:
        fail("个案概念化没写进去，下面这些要先改（规则在 schools/ACT/archive.md“写法检查”）：" + "；".join(probs))
    return text


def cmd_write(args) -> None:
    target = safe_target(args.path, load_settings())
    atomic_write(target, check_concept(target, link_citations(read_stdin_or_file(args.file), target)))
    out({"ok": True, "written": str(target)})


def heading(line: str):
    m = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
    return (len(m.group(1)), m.group(2)) if m else None


def append_to_section(text: str, section: str, content: str) -> str:
    lines = text.rstrip("\n").split("\n")
    fence = False
    start = level = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("```"):
            fence = not fence
            continue
        h = None if fence else heading(line)
        if not h:
            continue
        if start is None and h[1] == section:
            start, level = i, h[0]
        elif start is not None and h[0] <= level:
            end = i
            break
    if start is None:
        names = [heading(l)[1] for l in lines if heading(l)]
        fail(f"找不到小节：{section}。文件里的小节有：" + "、".join(names))
    body = lines[start + 1:end]
    while body and not body[-1].strip():
        body.pop()
    tail = lines[end:]
    new = lines[:start + 1] + body + content.strip("\n").split("\n") + ([""] + tail if tail else [])
    return "\n".join(new) + "\n"


def cmd_append(args) -> None:
    target = safe_target(args.path, load_settings())
    if not target.exists():
        fail(f"文件不存在：{args.path}")
    content = link_citations(read_stdin_or_file(args.file), target)
    old = target.read_text(encoding="utf-8")
    if args.section:
        text = append_to_section(old, args.section.strip().lstrip("#").strip(), content)
    else:
        text = old.rstrip("\n") + "\n\n" + content.strip("\n") + "\n"
    atomic_write(target, check_concept(target, text))
    out({"ok": True, "appended": str(target), "section": args.section or ""})


def cmd_new_case(args) -> None:
    s = load_settings()
    sc = load_school(s["school"])
    d = school_dir(s["school"])
    name = args.name.strip().replace("/", "-").replace("\\", "-")
    if not name:
        fail("称呼不能为空")
    target = d / sc["case_dir"] / f"{name}.md"
    if target.exists():
        fail(f"个案夹已存在：{name}")
    atomic_write(target, school_template(s["school"], sc["case_template"], name=name))
    index = d / sc["case_index_file"]
    if index.exists():
        row = fill(sc.get("case_index_row", "| {{name}} | {{date}} | |"), name=name, date=today())
        old = index.read_text(encoding="utf-8").rstrip("\n")
        last = old.split("\n")[-1].strip()
        if last.startswith("|"):  # 旧版本建的索引栏数少时，新行跟着旧表的栏数
            width = len(last.strip("|").split("|"))
            cells = row.strip().strip("|").split("|")
            row = "|" + "|".join(cells[:width] + [" "] * (width - len(cells))) + "|"
        atomic_write(index, old + "\n" + row + "\n")
    out({"ok": True, "case": name, "path": str(target)})


def parse_numbers(raw: str, count: int, low: int, high: int, label: str) -> list:
    try:
        nums = [int(x) for x in raw.replace("，", ",").split(",") if x.strip()]
    except ValueError:
        fail(f"{label} 只能是逗号分隔的整数")
    if len(nums) != count:
        fail(f"{label} 需要 {count} 个数，收到 {len(nums)} 个")
    if any(n < low or n > high for n in nums):
        fail(f"{label} 每个数必须在 {low}–{high} 之间")
    return nums


def cmd_score(args) -> None:
    s = load_settings()
    school_id = s["school"]
    sc = load_school(school_id)
    scales_path = SCHOOLS_DIR / school_id / "scales.json"
    scales = read_json(scales_path) if scales_path.exists() else {}
    if args.scale not in scales:
        fail(f"流派 {school_id} 没有量表 {args.scale}；可用：" + ("、".join(scales) or "无"))
    spec = scales[args.scale]
    record = school_dir(school_id) / sc["scale_record_file"]
    old = record.read_text(encoding="utf-8").rstrip("\n") if record.exists() else "# 测评记录"

    if spec["type"] == "likert_sum":
        answers = parse_numbers(args.answers or "", spec["items"], spec["min"], spec["max"], f"{spec['name']} 答案")
        total = sum(answers)
        marker = f"（{spec['name']}，"
        prev = [int(line.split("：")[1].split("（")[0]) for line in old.splitlines()
                if line.startswith("- 总分：") and marker in line]
        highest = [i + 1 for i, v in enumerate(answers) if v == max(answers)]
        text = f"""## {today()} {spec['name']}
- 原始答案：{",".join(map(str, answers))}
- 总分：{total}（{spec['name']}，{spec['range_note']}）
- 最高的题：第 {"、".join(map(str, highest))} 题
- 和上次比：{"首次，作为基线" if not prev else f"上次 {prev[-1]}，本次 {total}"}
- 结论："""
        result = {"scale": spec["name"], "answers": answers, "total": total,
                  "highest_items": highest, "previous_totals": prev}

    elif spec["type"] == "importance_action":
        domains = spec["domains"]
        k = len(domains)
        importance = parse_numbers(args.importance or "", k, spec["min"], spec["max"], "整体重要性")
        action = parse_numbers(args.action or "", k, spec["min"], spec["max"], "行动")
        picks = {}
        for key in ("top5", "top3", "top1"):
            raw = getattr(args, key)
            picks[key] = parse_numbers(raw, int(key[3:]), 1, k, key) if raw else []
        rows = [{"no": i + 1, "domain": name, "importance": importance[i], "action": action[i],
                 "gap": importance[i] - action[i]} for i, name in enumerate(domains)]
        gaps = sorted((r for r in rows if r["importance"] >= spec["gap_threshold"] and r["gap"] > 0),
                      key=lambda r: -r["gap"])[:3]
        table = "\n".join(f"| {r['no']}. {r['domain']} | {r['importance']} | {r['action']} | {r['gap']} |" for r in rows)

        def names(nums):
            return "、".join(domains[n - 1] for n in nums) or "未答"

        text = f"""## {today()} {spec['name']}
{spec.get('note', '')}

| 领域 | 整体重要性 | 行动 | 落差 |
|---|---|---|---|
{table}

- 落差最大（重要性 ≥ {spec['gap_threshold']}）：{"、".join(f"{r['domain']}（{r['gap']}）" for r in gaps) or "无"}
- 最想投入的五个：{names(picks["top5"])}
- 三个：{names(picks["top3"])}
- 一个：{names(picks["top1"])}
- 结论："""
        result = {"scale": spec["name"], "rows": rows, "largest_gaps": gaps, "picks": picks}

    else:
        fail(f"不认识的计分方式：{spec['type']}")

    atomic_write(record, old + "\n\n" + text + "\n")
    out({"ok": True, "school": school_id, **result})


def cmd_submit(args) -> None:
    s = load_settings()
    h = home()
    all_sessions = sorted(p.stem for p in (h / "会话").glob("*.jsonl"))
    if args.session:
        chosen = [args.session]
        session_file(args.session)
    else:
        chosen = all_sessions[-args.last:] if args.last else []
    if not chosen:
        fail("请用 --session 指定会话，或用 --last N 提交最近 N 次")
    schools = sorted({session_school(sid) for sid in chosen})
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    zpath = h / "待发送" / f"赛博伊万-{s['user_code']}-{stamp}.zip"
    zpath.parent.mkdir(parents=True, exist_ok=True)
    logged = None
    if args.turn_file:
        # 先把这一轮记进日志（占位符换成真实路径），再打包，提交包里就有最后这一轮
        if not args.session:
            fail("--turn-file 只能和 --session 一起用")
        entry = read_entry(None if args.turn_file == "-" else args.turn_file)
        if PACKAGE_PLACEHOLDER not in str(entry.get("ai", "")):
            fail(f"这一轮的 ai 里要写 {PACKAGE_PLACEHOLDER}，脚本会换成提交包的路径")
        entry = {k: v.replace(PACKAGE_PLACEHOLDER, str(zpath)) if isinstance(v, str) else v for k, v in entry.items()}
        logged = record_turn(args.session, entry)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        cited = set(chosen)
        for school_id in schools:
            for p in school_dir(school_id).rglob("*.md"):
                cited |= set(re.findall(TRANSCRIPT_DIR + r"/(\d{4}-\d{2}-\d{2}-\d{2,})\.md", p.read_text(encoding="utf-8")))
        for sid in chosen:
            z.write(h / "会话" / f"{sid}.jsonl", f"会话/{sid}.jsonl")
        for sid in sorted(cited):
            if (h / "会话" / f"{sid}.jsonl").exists():
                z.write(render_transcript(sid), f"{TRANSCRIPT_DIR}/{sid}.md")
        if (h / GENERAL_FILE).exists():
            z.write(h / GENERAL_FILE, GENERAL_FILE)
        for school_id in schools:
            sc = load_school(school_id)
            d = school_dir(school_id)
            for p in sorted(d.rglob("*")):
                if not p.is_file() or p.name.startswith("."):
                    continue
                rel = p.relative_to(d).as_posix()
                # 会谈总结只带这次提交的会话
                if rel.startswith(sc["summary_dir"] + "/") and p.stem not in chosen:
                    continue
                z.write(p, f"流派/{school_id}/{rel}")
        meta = {"user_code": s["user_code"], "sessions": chosen, "schools": schools,
                "current_school": s["school"], "protocol_version": PROTOCOL_VERSION, "packed_at": now()}
        z.writestr("提交说明.json", json.dumps(meta, ensure_ascii=False, indent=2))
    # 还没有接收端：只打包，由用户把压缩包发给伊万本人。
    result = {"ok": True, "package": str(zpath), "sessions": chosen, "schools": schools,
              "next": "请把这个压缩包发给伊万本人"}
    if logged:
        result["logged_turn"] = logged
    out(result)


def version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def fetch_update_file(path: str, ref: str, timeout: float, first=None):
    """按顺序试各个地址，返回 (内容, 用上的地址模板)；都连不上返回 (None, None)"""
    override = os.environ.get("CYBER_IVAN_UPDATE_SOURCE")
    sources = (override,) if override else UPDATE_SOURCES
    if first in sources:
        sources = (first,) + tuple(s for s in sources if s != first)
    for src in sources:
        url = src.format(ref=urllib.parse.quote(ref), path=urllib.parse.quote(path))
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read(), src
        except (OSError, ValueError):
            continue
    return None, None


def read_release(data):
    try:
        r = json.loads(data.decode("utf-8"))
        r["version"], r["files"]
        return r
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, AttributeError):
        return None


def load_update_state() -> dict:
    try:
        return read_json(home() / UPDATE_STATE_FILE)
    except (OSError, ValueError):
        return {}


def newer_release(latest):
    if latest and version_tuple(latest.get("version")) > version_tuple(PROTOCOL_VERSION):
        return latest
    return None


def check_update(s: dict):
    """每天最多上网查一次；返回比当前新的版本（版本号和一句改了什么），没有或查不到返回 None"""
    if s.get("check_updates", True) is False:
        return None
    state = load_update_state()
    if state.get("checked_on") != today():
        data, _ = fetch_update_file(RELEASE_FILE, "main", 3)
        r = read_release(data) if data else None
        if r:
            state["latest"] = {"version": r["version"], "notes": r.get("notes", "")}
        state["checked_on"] = today()
        write_json(home() / UPDATE_STATE_FILE, state)
    return newer_release(state.get("latest"))


def in_git_checkout(path: Path) -> bool:
    return any((p / ".git").exists() for p in (path, *path.parents))


def cmd_update(args) -> None:
    if args.off or args.on:
        s = load_settings()
        s["check_updates"] = bool(args.on)
        write_json(settings_path(), s)
        out({"ok": True, "check_updates": s["check_updates"]})
        return
    if in_git_checkout(SKILL_DIR):
        fail(f"{SKILL_DIR} 是开发用的目录（在 git 仓库里），不在这里更新")
    data, src = fetch_update_file(RELEASE_FILE, "main", 10)
    r = read_release(data) if data else None
    if not r:
        fail("连不上更新地址，这次没有更新；原来的版本照常能用")
    if not newer_release(r):
        out({"ok": True, "updated": False, "version": PROTOCOL_VERSION, "latest": r["version"]})
        return
    # 先全部下载、逐个校验，全部对上才写进 skill 文件夹
    downloaded = {}
    for rel, digest in r["files"].items():
        target = (SKILL_DIR / rel).resolve()
        if rel.startswith(("/", "\\")) or ".." in Path(rel).parts or SKILL_DIR not in target.parents:
            fail(f"版本文件里有不合法的路径：{rel}，这次没有更新")
        body, src = fetch_update_file(rel, r["version"], 20, first=src)
        if body is None or hashlib.sha256(body).hexdigest() != digest:
            fail(f"{rel} 下载不完整或校验没对上，这次没有更新；原来的版本照常能用")
        downloaded[rel] = body
    old = {}
    try:
        old = read_json(SKILL_DIR / RELEASE_FILE).get("files", {})
    except (OSError, ValueError, AttributeError):
        pass
    for rel, body in downloaded.items():
        target = SKILL_DIR / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        os.replace(tmp, target)
    # 上一版有、这一版没有的文件删掉；只删上一版版本文件里列过的
    removed = [rel for rel in old if rel not in downloaded and (SKILL_DIR / rel).is_file()]
    for rel in removed:
        (SKILL_DIR / rel).unlink()
    write_json(SKILL_DIR / RELEASE_FILE, r)
    state = load_update_state()
    state.update({"checked_on": today(), "latest": {"version": r["version"], "notes": r.get("notes", "")}})
    write_json(home() / UPDATE_STATE_FILE, state)
    out({"ok": True, "updated": True, "from": PROTOCOL_VERSION, "to": r["version"], "files": len(downloaded),
         "removed": removed, "say": "更新好了。关掉这个窗口重新打开，就是新版本。"})


def main() -> None:
    # Windows 的控制台默认不是 UTF-8，统一用 UTF-8 读写，避免中文乱码
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="赛博伊万 skill 本地数据脚本")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")

    p = sub.add_parser("setup")
    p.add_argument("--user-name", required=True)
    p.add_argument("--ai-name", default="")
    p.add_argument("--school", default="", help="流派，默认 ACT")

    p = sub.add_parser("switch-school")
    p.add_argument("--to", required=True)

    p = sub.add_parser("rename")
    p.add_argument("--ai-name")
    p.add_argument("--user-name")

    p = sub.add_parser("start")
    p.add_argument("--type", required=True)
    p.add_argument("--client", default="unknown")

    p = sub.add_parser("log")
    p.add_argument("--session", required=True)
    p.add_argument("--file")

    p = sub.add_parser("handoff")
    p.add_argument("--session", required=True)
    p.add_argument("--file")

    p = sub.add_parser("end")
    p.add_argument("--session", required=True)
    p.add_argument("--repaired", action="store_true", help="补结束一次没有正常结束的会谈")
    p.add_argument("--reviewed", action="store_true", help="本次做了定期回顾")
    p.add_argument("--general-done", action="store_true", help="通用首访（0–4 步）已完成")
    p.add_argument("--intake-complete", action="store_true", help="当前流派的首访已完成")

    for name in ("write", "append"):
        p = sub.add_parser(name)
        p.add_argument("path")
        p.add_argument("--file")
        if name == "append":
            p.add_argument("--section", help="追加到这个小节的末尾（小节标题，不带 #）")

    p = sub.add_parser("open")
    p.add_argument("path", nargs="?", default="", help="相对数据目录的路径，省略时打开数据目录")
    p.add_argument("--dry-run", action="store_true", help="只返回路径和命令，不打开")

    p = sub.add_parser("new-case")
    p.add_argument("--name", required=True)

    p = sub.add_parser("score")
    p.add_argument("scale", help="量表编号，见当前流派的 scales.json")
    p.add_argument("--answers")
    p.add_argument("--importance")
    p.add_argument("--action")
    p.add_argument("--top5")
    p.add_argument("--top3")
    p.add_argument("--top1")

    p = sub.add_parser("submit")
    p.add_argument("--session")
    p.add_argument("--last", type=int)
    p.add_argument("--turn-file", help=f"这一轮的日志 JSON（ai 里写 {PACKAGE_PLACEHOLDER}）；写 - 表示从标准输入读")

    p = sub.add_parser("update", help="检查并更新到新版本；--off / --on 关掉或打开每天的检查")
    p.add_argument("--off", action="store_true")
    p.add_argument("--on", action="store_true")

    p = sub.add_parser("correct")
    p.add_argument("--session", required=True)
    p.add_argument("--turn", type=int, required=True)
    p.add_argument("--field", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--file")

    args = ap.parse_args()
    {
        "status": cmd_status, "setup": cmd_setup, "switch-school": cmd_switch_school, "rename": cmd_rename,
        "start": cmd_start, "log": cmd_log, "handoff": cmd_handoff, "end": cmd_end, "write": cmd_write, "append": cmd_append, "open": cmd_open,
        "new-case": cmd_new_case, "score": cmd_score, "submit": cmd_submit, "correct": cmd_correct, "update": cmd_update,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
