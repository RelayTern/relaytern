"""SPEC 第 12 节：成员头像（T-025）。chat.toml 的 avatar 只能是数据目录 avatars/ 下的文件名；接口只读、只按成员取；
任何一步不合格都不报错，state 里标记没有头像，页面显示字母。数据目录是 conftest 的临时目录，测试不碰真正的数据目录。"""

from __future__ import annotations

import os
import shutil

import pytest

from nexus import config as nx_config
from nexus import web
from nexus.chat import config, files as files_mod, routes

from .conftest import board
from .test_chat import fake_clis, fake_data, to_toml  # noqa: F401（fake_clis 是 fixture）
from .test_chat_images import PNG, SAMPLES, link_dir

SVG = (b'<?xml version="1.0"?>\n<!-- logo -->\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8" onload="alert(1)">'
       b"<script>alert(1)</script><rect width='8' height='8'/></svg>")
CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
REJECTED = ["../a.png", "..\\a.png", "../avatars/a.png", "..", "a..png", "/a.png", "\\a.png", "C:\\a.png", "C:a.png", "c:/a.png",
            "\\\\host\\share\\a.png", "sub/a.png", "sub\\a.png", "./a.png", ".png", "a.png:ads.png", "a.png:ads", "a.gif", "a.jpeg", "a.exe",
            "a.png.exe", "a.html", "a", "a.png ", "a.png\n", "a\0.png", "", 5, True, ["a.png"], {"x": "a.png"}]


def avatar_board(repo, dbp, monkeypatch, **avatars) -> nx_config.Config:
    data = fake_data()
    for key, name in avatars.items():
        data["members"][key]["avatar"] = name
    (repo / ".nexus").mkdir(exist_ok=True)
    (repo / ".nexus" / "chat.toml").write_text(to_toml(data), encoding="utf-8")
    monkeypatch.setattr(routes, "HOME", repo)
    return nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)


def marks(client, **params) -> dict:
    return {m["key"]: m["avatar"] for m in client.get("/api/chat/state", params=params).json()["members"]}


@pytest.fixture
def avatars(nexus_data):
    d = nexus_data / "avatars"
    d.mkdir(parents=True)
    return d


def test_avatar_must_be_a_plain_file_name_with_allowed_extension():
    """../、绝对路径、盘符、反斜杠、子目录、备用数据流、不允许的扩展名、非字符串：都当作没配置，不抛错（群聊照常启动）。"""
    def parsed(name):
        data = fake_data()
        data["members"]["claude"]["avatar"] = name
        return [config.parse(data, kind).members["claude"].avatar for kind in ("project", "general")]

    for name in REJECTED:
        assert parsed(name) == ["", ""], name
    for name in ("claude.png", "Claude 2 (1).JPG", "头像-a_b.webp", "logo.v2.svg"):
        assert parsed(name) == [name, name]
    assert config.parse(fake_data()).members["claude"].avatar == ""  # 没写 avatar


@pytest.mark.parametrize("name", [n for n in REJECTED if isinstance(n, str) and n.isprintable()])
def test_rejected_names_never_read_files_outside(repo, dbp, monkeypatch, nexus_data, avatars, name):
    """这些名字指到的位置真的有一张合格的 PNG 也读不到：接口 404，state 标记没有头像。"""
    (avatars / "sub").mkdir()
    for d in (nexus_data, avatars, avatars / "sub"):
        (d / "a.png").write_bytes(PNG)
    with board(web.create_app(avatar_board(repo, dbp, monkeypatch, claude=name))) as c:
        assert marks(c) == {"claude": "", "codex": "", "agy": ""}
        assert c.get("/api/chat/avatars/claude").status_code == 404


def test_avatars_served_by_member_with_safe_headers(repo, dbp, monkeypatch, nexus_data, avatars):
    """项目群和通用群都能取；类型按内容判断；SVG 带 nosniff 和 CSP sandbox，直接在地址栏打开时脚本也不执行。"""
    (avatars / "c.PNG").write_bytes(PNG)
    (avatars / "x.webp").write_bytes(SAMPLES["webp"])
    (avatars / "标志.svg").write_bytes(b"\xef\xbb\xbf" + SVG)
    with board(web.create_app(avatar_board(repo, dbp, monkeypatch, claude="c.PNG", codex="x.webp", agy="标志.svg"))) as c:
        gid = c.post("/api/chat/groups", json={"name": "general"}).json()["id"]
        for params in ({}, {"group": gid}):
            assert marks(c, **params) == {"claude": "png", "codex": "webp", "agy": "svg"}
            for key, mime, body in (("claude", "image/png", PNG), ("codex", "image/webp", SAMPLES["webp"]),
                                    ("agy", "image/svg+xml", b"\xef\xbb\xbf" + SVG)):
                r = c.get(f"/api/chat/avatars/{key}", params=params)
                assert r.status_code == 200 and r.content == body and r.headers["content-type"].split(";")[0] == mime
                assert r.headers["x-content-type-options"] == "nosniff" and r.headers["content-security-policy"] == CSP
        assert "c.PNG" not in c.get("/api/chat/state").text  # 页面拿不到文件名，只知道有没有和类型
        assert c.get("/api/chat/avatars/claude", params={"group": "nope"}).status_code == 400  # 群照常校验


def test_avatar_route_is_read_only_and_takes_no_file_name(repo, dbp, monkeypatch, nexus_data, avatars):
    (avatars / "c.png").write_bytes(PNG)
    (avatars / "other.png").write_bytes(PNG + b"other")
    with board(web.create_app(avatar_board(repo, dbp, monkeypatch, claude="c.png"))) as c:
        for path in ("other.png", "c.png", "..%2Favatars%2Fother.png", "..%5Cother.png", "me", "Claude", "codex"):  # 文件名、路径、未配置的成员
            assert c.get(f"/api/chat/avatars/{path}").status_code == 404, path
        for extra in ({"name": "other.png"}, {"file": "../a.png"}, {"avatar": "other.png"}):
            assert c.get("/api/chat/avatars/claude", params=extra).content == PNG  # 多余的参数不起作用
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert c.request(method, "/api/chat/avatars/claude", content=b"").status_code == 405
        assert sorted(p.name for p in avatars.iterdir()) == ["c.png", "other.png"]


def test_missing_or_bad_files_mean_no_avatar(repo, dbp, monkeypatch, nexus_data):
    """avatars 目录或文件不存在、内容与扩展名不符、超过 5 MB、是个目录：404 且 state 标记没有；补上文件后不用重启就生效。"""
    d = nexus_data / "avatars"
    with board(web.create_app(avatar_board(repo, dbp, monkeypatch, claude="c.png", codex="x.svg"))) as c:
        def none(key="claude"):
            return marks(c)[key] == "" and c.get(f"/api/chat/avatars/{key}").status_code == 404

        assert none() and none("codex") and not d.exists()  # 查询不建目录
        (d / "c.png").mkdir(parents=True)
        assert none()
        (d / "c.png").rmdir()
        for bad in (SVG, SAMPLES["jpg"], b"", b"<html><script>alert(1)</script>", PNG + b"\0" * files_mod.MAX_BYTES):
            (d / "c.png").write_bytes(bad)
            assert none()
        for bad in (PNG, b"<html><script>alert(1)</script></html>", b"plain <svg>", b""):
            (d / "x.svg").write_bytes(bad)
            assert none("codex")
        (d / "c.png").write_bytes(PNG)
        (d / "x.svg").write_bytes(b"<svg/>".replace(b"/", b" /"))
        assert marks(c) == {"claude": "png", "codex": "svg", "agy": ""}
        assert c.post("/api/chat/messages", json={"text": "大家好"}).status_code == 200  # 头像有问题不影响群聊


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_avatar_links_must_stay_inside_avatars(repo, dbp, monkeypatch, tmp_path, nexus_data, avatars):
    """读取前解析真实路径：avatars 里的链接指到外面（包括数据目录的其他位置）就拒绝；avatars 本身是链接时也一样。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "c.png").write_bytes(PNG)
    (nexus_data / "secret.png").write_bytes(PNG)
    (avatars / "real.png").write_bytes(PNG)
    with board(web.create_app(avatar_board(repo, dbp, monkeypatch, claude="c.png", codex="s.png", agy="in.png"))) as c:
        try:
            os.symlink(outside / "c.png", avatars / "c.png")
            os.symlink(nexus_data / "secret.png", avatars / "s.png")
            os.symlink(avatars / "real.png", avatars / "in.png")
        except OSError:
            pass  # Windows 没有创建文件符号链接的权限：只测下面的目录链接
        else:
            assert marks(c) == {"claude": "", "codex": "", "agy": "png"}
            assert [c.get(f"/api/chat/avatars/{k}").status_code for k in ("claude", "codex", "agy")] == [404, 404, 200]
        shutil.rmtree(avatars)
        link_dir(avatars, outside)
        assert (avatars / "c.png").read_bytes() == PNG  # 链接本身是通的
        assert marks(c)["claude"] == "" and c.get("/api/chat/avatars/claude").status_code == 404


def test_default_config_shows_a_commented_avatar_example():
    text = config.DEFAULT.read_text(encoding="utf-8")
    assert '\n# avatar = "claude.png"' in text and '\navatar' not in text
