"""运行：uv run --with pytest --with pyobjc-framework-ScriptingBridge pytest tests/"""

import importlib.util
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("bookmarks", Path(__file__).parents[1] / "scripts/bookmarks.py")
bm = importlib.util.module_from_spec(spec)
sys.modules["bookmarks"] = bm
spec.loader.exec_module(bm)

FOLDERS = ["Bookmarks Bar", "Other Bookmarks", "Mobile Bookmarks"]


def item(bid, title, url, folder="Other Bookmarks"):
    return bm.Bookmark(bid, folder, title, url)


@pytest.mark.parametrize("title,expected", [
    ("SEAGM · 可买苹果礼品卡 #礼品卡 #苹果", ("SEAGM", "可买苹果礼品卡", ["礼品卡", "苹果"])),
    ("LeetCode #LeetCode #刷题", ("LeetCode", "", ["leetcode", "刷题"])),
    ("九章算法-#面试", ("九章算法-#面试", "", [])),  # 旧写法不算标签，交给 lint
    ("Hour of Code #6 课程", ("Hour of Code #6 课程", "", [])),  # 只认末尾的标签
])
def test_parse(title, expected):
    assert bm.parse(title) == expected


def test_compose_round_trip():
    title = bm.compose("Ryujinx 密钥下载", "模拟器启动必需", ["switch", "模拟器"])
    assert title == "Ryujinx 密钥下载 · 模拟器启动必需 #switch #模拟器"
    assert bm.parse(title) == ("Ryujinx 密钥下载", "模拟器启动必需", ["switch", "模拟器"])


def test_validate_rejects_bad_fields():
    assert bm.validate("名" * 31, "", ["a"])
    assert bm.validate("名称", "带 # 的要点", ["a"])
    assert bm.validate("名称", "", [])
    assert bm.validate("名称", "", ["AI"])  # ASCII 标签必须小写
    assert not bm.validate("名称", "要点", ["ai", "工具"])


def test_norm_url_ignores_tracking():
    assert bm.norm_url("https://A.com/x/?utm_source=z&id=1") == bm.norm_url("https://a.com/x?id=1")
    assert bm.norm_url("https://a.com/#/route") != bm.norm_url("https://a.com/")


def test_plan_rejects_unknown_tag_and_duplicate_url():
    items = [item("1", "已有 #工具", "https://a.com/")]
    with pytest.raises(bm.BookmarkError, match="不在词表"):
        bm.build_plan([{"op": "add", "url": "https://b.com", "name": "B", "note": "n",
                        "tags": ["新标签"]}], items, FOLDERS)
    with pytest.raises(bm.BookmarkError, match="网址已存在"):
        bm.build_plan([{"op": "add", "url": "https://a.com", "name": "A", "note": "n",
                        "tags": ["工具"]}], items, FOLDERS)


def test_plan_requires_note_and_adds_to_home_folder():
    items = [item("1", "已有 #工具", "https://a.com/")]
    with pytest.raises(bm.BookmarkError, match="必须写要点"):
        bm.build_plan([{"op": "add", "url": "https://b.com", "name": "B", "note": "",
                        "tags": ["工具"]}], items, FOLDERS)
    plan = bm.build_plan([{"op": "add", "url": "https://b.com", "name": "B", "note": "n",
                           "tags": ["工具"], "folder": "Bookmarks Bar"}], items, FOLDERS)
    assert plan[0]["folder"] == "Other Bookmarks"  # 不接受调用方指定文件夹


def test_plan_allows_recreate_same_url_in_one_batch():
    items = [item("1", "旧 #工具", "https://a.com/", folder="Bookmarks Bar")]
    plan = bm.build_plan([{"op": "delete", "id": "1"},
                          {"op": "add", "url": "https://a.com/", "name": "A", "note": "n", "tags": ["工具"]}],
                         items, FOLDERS)
    assert [p["op"] for p in plan] == ["delete", "add"]


def test_lint_flags_bookmark_outside_home_folder():
    assert any("不在" in e for e in bm.lint_item(item("1", "A · n #工具", "https://a.com", folder="Bookmarks Bar")))
    assert not bm.lint_item(item("2", "A · n #工具", "https://a.com"))


def test_plan_new_tag_declared_and_update_noop_skipped():
    items = [item("1", "已有 #工具", "https://a.com/")]
    plan = bm.build_plan([
        {"op": "add", "url": "https://b.com", "name": "B", "note": "n", "tags": ["新标签"],
         "folder": "Bookmarks Bar/Software", "new_tags": ["新标签"]},
        {"op": "update", "id": "1"},
    ], items, FOLDERS)
    assert [p["op"] for p in plan] == ["add"]
    assert plan[0]["title"] == "B · n #新标签"


def test_plan_blocks_mobile_bookmarks():
    items = [item("m", "手机 #工具", "https://m.com", folder="Mobile Bookmarks")]
    with pytest.raises(bm.BookmarkError, match="手机书签"):
        bm.build_plan([{"op": "update", "id": "m", "note": "x"}], items, FOLDERS)
    with pytest.raises(bm.BookmarkError, match="手机书签（只读）"):
        bm.build_plan([{"op": "add", "url": "https://m.com", "name": "M", "note": "n", "tags": ["工具"]}],
                      items, FOLDERS)


def test_multiline_title_parses_safely_and_rejected_by_validate():
    name, note, tags = bm.parse("旧书签\n副标题 #工具")
    assert (name, note, tags) == ("旧书签\n副标题", "", ["工具"])
    assert any("换行符" in e for e in bm.validate(name, note, tags))


def test_update_url_validates_scheme_and_duplicates_and_blocks_dup_ids():
    items = [
        item("1", "A · a #工具", "https://a.com/"),
        item("2", "B · b #工具", "https://b.com/"),
    ]
    with pytest.raises(bm.BookmarkError, match="http\\(s\\)://"):
        bm.build_plan([{"op": "update", "id": "1", "url": "javascript:alert(1)"}], items, FOLDERS)
    with pytest.raises(bm.BookmarkError, match="重复"):
        bm.build_plan([{"op": "update", "id": "1", "url": "https://b.com/?utm_source=x"}], items, FOLDERS)
    with pytest.raises(bm.BookmarkError, match="重复操作"):
        bm.build_plan([{"op": "delete", "id": "1"}, {"op": "delete", "id": "1"}], items, FOLDERS)


def test_ensure_writable_profile_blocks_mismatch(tmp_path):
    (tmp_path / "Local State").write_text('{"profile": {"last_used": "Default"}}')
    bm.ensure_writable_profile(tmp_path / "Default", tmp_path)
    with pytest.raises(bm.BookmarkError, match="活跃目录为 Default"):
        bm.ensure_writable_profile(tmp_path / "Profile 1", tmp_path)

