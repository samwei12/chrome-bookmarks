#!/usr/bin/env -S uv run --quiet --script --python /opt/homebrew/bin/python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyobjc-framework-ScriptingBridge"]
# ///
"""Chrome 书签的唯一读写入口。

读：解析主 Chrome 当前用户目录的 Bookmarks 文件（完整、离线可用）。
写：通过 ScriptingBridge 按进程号操作主 Chrome，由 Chrome 自己落盘和同步；
    写前备份 Bookmarks 文件，写后等 Chrome 把改动写回文件并逐条核对。

标题格式固定为 `名称 · 要点 #标签 #标签`，由本脚本拼装和校验，调用方只给字段。
书签不分类，全部平铺在「其他书签」里，靠标签和要点检索。
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

CHROME_ROOT = Path.home() / "Library/Application Support/Google/Chrome"


def active_profile_name(root: Path = CHROME_ROOT) -> str | None:
    """读取 Chrome Local State 中记录的当前/最近活跃用户目录名。"""
    try:
        state = json.loads((root / "Local State").read_text())
        name = state.get("profile", {}).get("last_used")
        return str(name) if name else None
    except Exception:
        return None


def profile_dir(root: Path = CHROME_ROOT) -> Path:
    """主 Chrome 当前用户目录。可用 CHROME_PROFILE 指定，默认取 Local State 里最近使用的那个。"""
    name = os.environ.get("CHROME_PROFILE")
    if name:
        return root / name
    name = active_profile_name(root)
    if name and (root / name / "Bookmarks").is_file():
        return root / name
    # Local State 读不到或该用户没有书签时，退回最近修改过 Bookmarks 的用户目录
    try:
        candidates = [p for p in root.iterdir() if (p / "Bookmarks").is_file()]
    except OSError:
        candidates = []
    if candidates:
        return max(candidates, key=lambda p: (p / "Bookmarks").stat().st_mtime)
    return root / (name or "Default")


PROFILE_DIR = profile_dir()
BOOKMARKS_FILE = PROFILE_DIR / "Bookmarks"
BACKUP_DIR = Path.home() / ".local/state/chrome-bookmarks/backups"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

HOME_FOLDER = "Other Bookmarks"
SEP = " · "
MAX_NAME = 30
MAX_NOTE = 40
MAX_TAG = 12
MAX_TAGS = 5
TRACKING_PARAMS = re.compile(r"^(utm_\w+|spm|_tid|_k|from|fromLogin)$")
ROOT_NAMES = {"bookmark_bar": "Bookmarks Bar", "other": "Other Bookmarks", "synced": "Mobile Bookmarks"}


class BookmarkError(Exception):
    pass


# ---------- 标题格式 ----------

def norm_tag(tag: str) -> str:
    """ASCII 标签一律小写，中文保持原样；匹配和落盘都用这个形式。"""
    tag = tag.strip().lstrip("#")
    return tag.lower() if tag.isascii() else tag


def compose(name: str, note: str, tags: list[str]) -> str:
    body = f"{name}{SEP}{note}" if note else name
    return " ".join([body, *(f"#{t}" for t in tags)])


def parse(title: str) -> tuple[str, str, list[str]]:
    """把标题拆成 (名称, 要点, 标签)。只认标题末尾连续的 `#标签`；容忍存量标题中的换行符。"""
    m = re.match(r"^(.*?)((?:\s+#[^\s#]+)*)\s*$", title, re.DOTALL)
    body, tail = m.group(1).strip(), m.group(2)
    tags = [norm_tag(t) for t in re.findall(r"#([^\s#]+)", tail)]
    name, _, note = body.partition(SEP)
    return name.strip(), note.strip(), tags


def validate(name: str, note: str, tags: list[str]) -> list[str]:
    errs = []
    if not name:
        errs.append("名称不能为空")
    if len(name) > MAX_NAME:
        errs.append(f"名称超过 {MAX_NAME} 字：{name}")
    if len(note) > MAX_NOTE:
        errs.append(f"要点超过 {MAX_NOTE} 字：{note}")
    for label, text in (("名称", name), ("要点", note)):
        if re.search(r"[\r\n]", text):
            errs.append(f"{label}里不能包含换行符：{text!r}")
        if "#" in text or SEP.strip() in text:
            errs.append(f"{label}里不能有 # 或 ·：{text}")
    if not 1 <= len(tags) <= MAX_TAGS:
        errs.append(f"标签要 1～{MAX_TAGS} 个，现在 {len(tags)} 个")
    for t in tags:
        if not t or len(t) > MAX_TAG or re.search(r"[\s#]", t):
            errs.append(f"标签不合规：{t!r}")
        if t != norm_tag(t):
            errs.append(f"标签要用规范形式：{t} → {norm_tag(t)}")
    if len(set(tags)) != len(tags):
        errs.append("标签重复")
    return errs


def norm_url(url: str) -> str:
    """查重用：去掉跟踪参数和末尾斜杠，主机名小写，保留 # 后的前端路由。"""
    p = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)])
    path = p.path.rstrip("/")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, query, p.fragment))


# ---------- 读 ----------

@dataclass
class Bookmark:
    id: str
    folder: str
    title: str
    url: str
    name: str = ""
    note: str = ""
    tags: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.name, self.note, self.tags = parse(self.title)

    def as_dict(self) -> dict:
        return {"id": self.id, "folder": self.folder, "name": self.name, "note": self.note,
                "tags": self.tags, "url": self.url}


def load(path: Path = BOOKMARKS_FILE) -> tuple[list[Bookmark], list[str]]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise BookmarkError(f"无法读取 Chrome 书签文件 {path}：{exc}") from exc
    items, folders = [], []

    def walk(node: dict, folder: str):
        if node.get("type") == "url":
            items.append(Bookmark(node["guid"], folder, node["name"], node["url"]))
            return
        folders.append(folder)
        for child in node.get("children", []):
            if child.get("type") == "folder":
                walk(child, f"{folder}/{child['name']}")
            else:
                walk(child, folder)

    for key, root_name in ROOT_NAMES.items():
        walk(data["roots"][key], root_name)
    return items, folders


def vocabulary(items: list[Bookmark]) -> dict[str, int]:
    vocab: dict[str, int] = {}
    for b in items:
        for t in b.tags:
            vocab[t] = vocab.get(t, 0) + 1
    return dict(sorted(vocab.items(), key=lambda kv: (-kv[1], kv[0])))


def similar_tags(tag: str, vocab: set[str]) -> list[str]:
    near = [v for v in vocab if tag in v or v in tag]
    near += difflib.get_close_matches(tag, list(vocab), n=5, cutoff=0.4)
    return list(dict.fromkeys(near))[:5]


def lint_item(b: Bookmark) -> list[str]:
    errs = validate(b.name, b.note, b.tags)
    if b.folder != HOME_FOLDER and not b.folder.startswith("Mobile Bookmarks"):
        errs.append(f"不在「{HOME_FOLDER}」里")
    if compose(b.name, b.note, b.tags) != b.title:
        errs.append("标题不是规范格式")
    return errs


# ---------- 写（ScriptingBridge） ----------

def main_chrome_pid() -> int:
    out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, check=True).stdout
    pids = []
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        if args.startswith(CHROME_BIN) and not re.search(r"--(type|headless|user-data-dir)\b", args):
            pids.append(int(pid))
    if len(pids) != 1:
        raise BookmarkError(f"要找到唯一的主 Chrome 进程才能写入，现在找到 {len(pids)} 个（Chrome 没开就先打开）")
    return pids[0]


class Chrome:
    def __init__(self):
        import ScriptingBridge  # 只在写入时加载

        self.app = ScriptingBridge.SBApplication.applicationWithProcessIdentifier_(main_chrome_pid())
        self.roots = {"Bookmarks Bar": self.app.bookmarksBar(), "Other Bookmarks": self.app.otherBookmarks()}
        self._index: dict[str, tuple[object, str]] | None = None
        self._recent: dict[str, tuple[object, str]] = {}

    def folder(self, path: str):
        root, *parts = path.split("/")
        if root not in self.roots:
            raise BookmarkError(f"Chrome 脚本接口只能写书签栏和其他书签：{path}")
        node = self.roots[root]
        for part in parts:
            matches = [f for f in node.bookmarkFolders() if f.title() == part]
            if len(matches) != 1:
                raise BookmarkError(f"文件夹不存在或重名：{path}")
            node = matches[0]
        return node

    def find(self, bid: str):
        if bid in self._recent:
            return self._recent[bid]
        if self._index is None:
            self._index = {}

            def walk(node, path):
                for item in node.bookmarkItems():
                    self._index[str(item.id())] = (item, path)
                for sub in node.bookmarkFolders():
                    walk(sub, f"{path}/{sub.title()}")

            for name, root in self.roots.items():
                walk(root, name)
        if bid not in self._index:
            raise BookmarkError(f"Chrome 里找不到书签 {bid}（手机书签不能通过脚本修改）")
        return self._index[bid]

    def add(self, folder: str, title: str, url: str) -> str:
        cls = self.app.classForScriptingClass_("bookmark item")
        item = cls.alloc().initWithProperties_({"title": title, "URL": url})
        items = self.folder(folder).bookmarkItems()
        items.addObject_(item)
        # 新插入项在列表末位；alloc 出的代理无 id，取已落位的末位对象读 id 并缓存代理，读回与增量更新均为 O(1)
        last = items.objectAtIndex_(items.count() - 1)
        bid = str(last.id())
        self._recent[bid] = (last, folder)
        if self._index is not None:
            self._index[bid] = (last, folder)
        return bid

    def update(self, bid: str, title: str, url: str):
        item, _ = self.find(bid)
        if item.title() != title:
            item.setTitle_(title)
        if item.URL() != url:
            item.setURL_(url)

    def delete(self, bid: str):
        item, _ = self.find(bid)
        item.delete()
        self._recent.pop(bid, None)
        if self._index is not None:
            self._index.pop(bid, None)

    def read(self, bid: str) -> tuple[str, str, str]:
        item, path = self.find(bid)
        return str(item.title()), str(item.URL()), path


def backup() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"Bookmarks-{datetime.now():%Y%m%d-%H%M%S}.json"
    shutil.copy2(BOOKMARKS_FILE, dest)
    return dest


# ---------- 计划：所有写入都先变成计划，校验通过才执行 ----------

def build_plan(ops: list[dict], items: list[Bookmark], folders: list[str]) -> list[dict]:
    """补全每条操作的最终标题，并做全部校验；任何一条不过就整体拒绝。"""
    by_id = {b.id: b for b in items}
    deleting = {op.get("id") for op in ops if op.get("op") == "delete"}
    by_url: dict[str, Bookmark] = {}
    for b in items:
        if b.id not in deleting:  # 同一批里先删后建的网址不算重复
            by_url.setdefault(norm_url(b.url), b)
    touched = {op.get("id") for op in ops if op.get("op") == "update"}
    # 词表 = 本次没改动的书签现有标签 + 本次显式声明的新标签
    vocab_count = vocabulary([b for b in items if b.id not in touched])
    vocab = set(vocab_count)
    declared = {norm_tag(t) for op in ops for t in op.get("new_tags", [])}
    vocab |= declared

    plan, errors, seen_urls, seen_ids = [], [], set(), set()
    for i, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            errors.append(f"第 {i} 条：操作项必须是 JSON 对象")
            continue
        kind = op.get("op")
        where = f"第 {i} 条（{kind}）"
        if kind == "add":
            cur = None
            name, note = op.get("name", "").strip(), op.get("note", "").strip()
            tags = [norm_tag(t) for t in op.get("tags", [])]
            url, folder = op.get("url", "").strip(), HOME_FOLDER
            if not note:
                errors.append(f"{where}：新增书签必须写要点")
            if not re.match(r"^https?://", url):
                errors.append(f"{where}：网址要以 http(s):// 开头：{url}")
            dup = by_url.get(norm_url(url))
            if dup:
                if dup.folder.startswith("Mobile Bookmarks"):
                    errors.append(f"{where}：该网址已在手机书签（只读）中存在，脚本无法直接修改手机书签：{dup.id} {dup.title}")
                else:
                    errors.append(f"{where}：网址已存在，改用 update：{dup.id} {dup.title}")
        elif kind == "update":
            bid = op.get("id", "")
            if bid in seen_ids:
                errors.append(f"{where}：本次计划里重复操作了同一个书签 {bid}")
                continue
            seen_ids.add(bid)
            cur = by_id.get(bid)
            if cur is None:
                errors.append(f"{where}：找不到书签 {bid}")
                continue
            if cur.folder.startswith("Mobile Bookmarks"):
                errors.append(f"{where}：手机书签不能通过脚本修改：{cur.title}")
            name = op.get("name", cur.name).strip()
            note = op.get("note", cur.note).strip()
            tags = [norm_tag(t) for t in op.get("tags", cur.tags)]
            url, folder = op.get("url", cur.url).strip(), cur.folder
            if "url" in op and url != cur.url:
                if not re.match(r"^https?://", url):
                    errors.append(f"{where}：网址要以 http(s):// 开头：{url}")
                if norm_url(url) != norm_url(cur.url):
                    dup = by_url.get(norm_url(url))
                    if dup and dup.id != cur.id:
                        errors.append(f"{where}：目标网址与已有书签重复：{dup.id} {dup.title}")
        elif kind == "delete":
            bid = op.get("id", "")
            if bid in seen_ids:
                errors.append(f"{where}：本次计划里重复操作了同一个书签 {bid}")
                continue
            seen_ids.add(bid)
            cur = by_id.get(bid)
            if cur is None:
                errors.append(f"{where}：找不到书签 {bid}")
            elif cur.folder.startswith("Mobile Bookmarks"):
                errors.append(f"{where}：手机书签不能通过脚本修改：{cur.title}")
            else:
                plan.append({"op": "delete", "id": cur.id, "folder": cur.folder, "url": cur.url,
                             "title": None, "old_title": cur.title})
            continue
        else:
            errors.append(f"{where}：只支持 add / update / delete")
            continue

        if folder not in folders:
            errors.append(f"{where}：文件夹不存在：{folder}（可选：{', '.join(folders)}）")
        errors += [f"{where}：{e}" for e in validate(name, note, tags)]
        allowed = vocab | set(cur.tags) if cur else vocab  # 沿用自己原有的标签不算新建
        unknown = [t for t in tags if t not in allowed]
        if unknown:
            hint = {t: similar_tags(t, vocab) for t in unknown}
            common = [t for t, _ in sorted(vocab_count.items(), key=lambda kv: -kv[1])[:15]]
            errors.append(f"{where}：标签不在词表里：{unknown}；相近的已有标签：{hint}；"
                          f"常用标签：{common}；确实要新建就放进 new_tags")
        key = norm_url(url)
        if (kind == "add" or (kind == "update" and "url" in op and norm_url(url) != norm_url(cur.url))) and key in seen_urls:
            errors.append(f"{where}：本次计划里网址重复：{url}")
        seen_urls.add(key)

        title = compose(name, note, tags)
        if cur and cur.title == title and cur.url == url:
            continue
        plan.append({"op": kind, "id": cur.id if cur else None, "folder": folder, "url": url,
                     "title": title, "old_title": cur.title if cur else None})

    if errors:
        raise BookmarkError("计划没通过校验，什么都没写：\n- " + "\n- ".join(errors))
    return plan


def ensure_writable_profile(target_dir: Path = PROFILE_DIR, root: Path = CHROME_ROOT):
    """Chrome ScriptingBridge 只能写入主 Chrome 当前活跃 Profile，禁止跨目录错位写入。"""
    active = active_profile_name(root)
    if active and target_dir.name != active:
        raise BookmarkError(
            f"当前主 Chrome 活跃目录为 {active}，但目标目录是 {target_dir.name}。"
            f"ScriptingBridge 只能写入当前活跃用户目录，请先在 Chrome 中切到 {target_dir.name} 后重试（只读命令不受影响）"
        )


def execute(plan: list[dict]) -> dict:
    if not plan:
        return {"ok": True, "changed": 0}
    ensure_writable_profile()
    chrome = Chrome()
    saved = backup()
    results = []
    for step in plan:
        if step["op"] == "delete":
            chrome.delete(step["id"])
            results.append({**step, "chrome_ok": True})
            continue
        if step["op"] == "add":
            step["id"] = chrome.add(step["folder"], step["title"], step["url"])
        else:
            chrome.update(step["id"], step["title"], step["url"])
        title, url, path = chrome.read(step["id"])
        ok = (title, url, path) == (step["title"], step["url"], step["folder"])
        results.append({**step, "chrome_ok": ok})

    # Chrome 会分批、延迟写回文件：反复读文件，直到全部对上或超时，确认真的落盘
    deadline = time.time() + 30
    while True:
        by_id = {b.id: b for b in load()[0]}
        for r in results:
            b = by_id.get(r["id"])
            if r["op"] == "delete":
                r["file_ok"] = b is None
            else:
                r["file_ok"] = bool(b and (b.title, b.url, b.folder) == (r["title"], r["url"], r["folder"]))
        if all(r["file_ok"] for r in results) or time.time() > deadline:
            break
        time.sleep(1)
    bad = [r for r in results if not (r["chrome_ok"] and r["file_ok"])]
    return {"ok": not bad, "changed": len(results), "backup": str(saved),
            "failed": bad, "applied": [{"op": r["op"], "id": r["id"], "title": r["title"] or r["old_title"]}
                                       for r in results]}


# ---------- 命令 ----------

def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=None if isinstance(obj, list) else 2))


def cmd_list(args):
    items, _ = load()
    for b in items:
        print(json.dumps(b.as_dict(), ensure_ascii=False))


def cmd_search(args):
    items, _ = load()
    tags = {norm_tag(q) for q in args.query if q.startswith("#")}
    words = [q.lower() for q in args.query if not q.startswith("#")]
    for b in items:
        hay = " ".join([b.name, b.note, b.url, b.folder, *b.tags]).lower()
        if tags <= set(b.tags) and all(w in hay for w in words):
            print(json.dumps(b.as_dict(), ensure_ascii=False))


def cmd_tags(args):
    out(vocabulary(load()[0]))


def cmd_lint(args):
    items, _ = load()
    first: dict[str, Bookmark] = {}
    dups: dict[str, list[str]] = {}
    for b in items:
        key = norm_url(b.url)
        if key in first:
            dups.setdefault(b.id, []).append(f"网址和 {first[key].id}（{first[key].name}）重复")
        first.setdefault(key, b)
    problems = []
    for b in items:
        if b.folder.startswith("Mobile Bookmarks"):
            continue  # 脚本改不了手机书签，体检不报
        e = lint_item(b) + dups.get(b.id, [])
        if e:
            problems.append({"id": b.id, "folder": b.folder, "title": b.title, "problems": e})
    out({"total": len(items), "bad": len(problems), "items": problems})


def run_ops(ops: list[dict], apply: bool):
    items, folders = load()
    plan = build_plan(ops, items, folders)
    if not apply:
        out({"dry_run": True, "changes": plan, "hint": "确认无误后加 --apply 写入"})
        return
    res = execute(plan)
    out(res)
    if not res["ok"]:
        sys.exit(1)


def cmd_add(args):
    op = {"op": "add", "url": args.url, "name": args.name, "note": args.note,
          "tags": args.tag, "new_tags": args.new_tag}
    run_ops([op], args.apply)


def cmd_update(args):
    op = {"op": "update", "id": args.id, "new_tags": args.new_tag}
    for k in ("name", "note", "url"):
        if getattr(args, k) is not None:
            op[k] = getattr(args, k)
    if args.tag:
        op["tags"] = args.tag
    run_ops([op], args.apply)


def cmd_apply(args):
    try:
        ops = json.loads(Path(args.plan).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise BookmarkError(f"无法读取计划文件 {args.plan}：{exc}") from exc
    if not isinstance(ops, list):
        raise BookmarkError("计划文件顶层必须是 JSON 数组")
    run_ops(ops, args.apply)


def main(argv=None):
    p = argparse.ArgumentParser(description="Chrome 书签读写（标题格式：名称 · 要点 #标签）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="逐行输出全部书签（JSON），供语义检索").set_defaults(func=cmd_list)

    s = sub.add_parser("search", help="关键词检索；#标签 表示必须带这个标签")
    s.add_argument("query", nargs="+")
    s.set_defaults(func=cmd_search)

    sub.add_parser("tags", help="标签词表及使用次数").set_defaults(func=cmd_tags)
    sub.add_parser("lint", help="列出不符合规范的书签").set_defaults(func=cmd_lint)

    s = sub.add_parser("add", help="新增书签（默认只预览）")
    s.add_argument("--url", required=True)
    s.add_argument("--name", required=True)
    s.add_argument("--note", required=True)
    s.add_argument("--tag", action="append", required=True)
    s.add_argument("--new-tag", action="append", default=[])
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("update", help="修改书签（默认只预览）；给 --tag 时整体替换标签")
    s.add_argument("id")
    s.add_argument("--name")
    s.add_argument("--note")
    s.add_argument("--url")
    s.add_argument("--tag", action="append")
    s.add_argument("--new-tag", action="append", default=[])
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("delete", help="删除书签（默认只预览）")
    s.add_argument("id", nargs="+")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=lambda a: run_ops([{"op": "delete", "id": i} for i in a.id], a.apply))

    s = sub.add_parser("apply", help="执行 JSON 计划文件（批量，默认只预览）")
    s.add_argument("plan")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_apply)

    args = p.parse_args(argv)
    try:
        args.func(args)
    except BookmarkError as e:
        print(f"错误：{e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
