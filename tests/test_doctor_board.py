"""T-145：看板上的环境检查（nexus/hub.py 的 Check）。git 和三家 CLI 用 tests/fake_doctor_cli.py 代替，真实地启动进程。"""

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI

from nexus import doctor, hub
from nexus.doctor import BAD
from tests.conftest import board, together
from tests.test_auth import BASE, app, visitor  # noqa: F401  app 是 fixture
from tests.test_doctor import CLAUDE, EMAIL, ORG, TOKEN, pc  # noqa: F401  pc 是 fixture
from tests.test_hub import alive, fake, until
from tests.test_keys import bearer, make_key

URL = "/api/hub/doctor"


@pytest.fixture
def desk(pc, nexus_data, tmp_path):  # noqa: F811
    """总入口，没有登记别的项目。"""
    app = FastAPI()  # noqa: F811
    hub.mount(app, nexus_data, tmp_path / "install", 8765, command=fake)
    pc.save()
    return app


def finished(c) -> dict:
    return until(lambda: not (s := c.get(URL).json())["running"] and s["result"], 60, "检查结束")


def files(folder: Path) -> set[str]:
    return {str(p.relative_to(folder)) for p in folder.rglob("*")}


def printed(result: dict) -> str:
    """看板的结果按命令行的格式写出来。"""
    return "".join(f"[{i['state']}] {i['name']}：{i['text']}\n" for i in result["items"]) + f"\n{result['text']}\n"


def broken(plan: dict) -> None:
    plan["claude"]["auth status"] = [1, CLAUDE(False), ""]
    plan["codex"]["--version"] = [7, "", f"{EMAIL} {TOKEN}"]
    plan["agy"]["--help"] = [0, f"{EMAIL} {TOKEN} {ORG}", ""]


@pytest.mark.parametrize("change, ok", [(lambda plan: None, True), (broken, False)], ids=["good", "bad"])
def test_board_gives_the_same_result_as_the_command(pc, desk, nexus_data, capsys, monkeypatch, change, ok):  # noqa: F811
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(pc.home.parent))  # 程序都在用户目录里
    change(pc.plan)
    code, rows, out = pc.run(capsys)
    with board(desk) as c:
        before = files(nexus_data)
        assert c.get(URL).json() == {"running": False, "result": None}
        assert c.post(URL).json() == {"running": True, "result": None}
        result = finished(c)
        assert files(nexus_data) == before  # 结果只在内存里
    assert result["ok"] is ok and code == (0 if ok else 1)
    assert out.partition("\n")[2] == printed(result)  # 第一行是「正在检查……」
    assert {i["name"]: (i["state"], i["text"]) for i in result["items"]} == rows and len(result["items"]) == 13
    text = str(result)
    assert "%USERPROFILE%" in text and not [x for x in (EMAIL, TOKEN, ORG, str(pc.home.parent)) if x.lower() in text.lower()]


def test_clicking_again_does_not_start_a_second_run(pc, desk, monkeypatch):  # noqa: F811
    real, gate, runs = doctor.inspect, threading.Event(), []

    def inspect():
        runs.append(1)
        assert gate.wait(30)
        return real()
    monkeypatch.setattr(doctor, "inspect", inspect)
    plain = doctor.starter
    with board(desk) as c:
        assert together(*[lambda: c.post(URL).json()] * 8) == [{"running": True, "result": None}] * 8
        gate.set()
        first = finished(c)
        assert runs == [1] and pc.calls("claude") == ["--version", "auth --help", "auth status"]
        assert doctor.starter is plain  # 换过的启动方式已经还原
        Path(pc.paths["agy"]).unlink()  # 结束以后可以再检查一次，结果是新的
        assert c.post(URL).json() == {"running": True, "result": None}
        second = finished(c)
        assert len(runs) == 2 and second["items"] != first["items"]
        assert next(i for i in second["items"] if i["name"] == "Antigravity CLI")["state"] == BAD


def test_closing_the_board_ends_the_processes_it_started(pc, desk):  # noqa: F811
    """三家各有一个不回应的程序；它们都由 .cmd 启动，真正在等的是后代进程。"""
    names = ("claude", "codex", "agy")
    for name in names:
        pc.plan[name]["--version"] = "slow"
    pc.save()
    with board(desk) as c:
        c.post(URL)
        pids = [int(until(lambda: (p := pc.home / f"{name}.pid").exists() and p.read_text(encoding="utf-8"), 30, name)) for name in names]
        assert all(map(alive, pids)) and c.get(URL).json() == {"running": True, "result": None}
        begin = time.monotonic()
    assert time.monotonic() - begin < 10  # 不等到每条命令自己超时
    until(lambda: not any(map(alive, pids)), 10, "进程结束")
    assert not [t for t in threading.enumerate() if t.name == "hub-doctor"]
    assert all(pc.calls(name) == ["--version"] for name in names)  # 关闭以后没有再启动别的


def test_finished_run_keeps_no_process_records(pc):  # noqa: F811
    """每次检查用的线程不同，结束后不清空登记表的话，看板开得越久积累得越多。"""
    pc.save()
    check = hub.Check()
    check.start()
    until(lambda: check.state()["result"], 60, "检查结束")
    assert pc.calls("claude") and check.calls.trees == {}


def test_nothing_starts_after_closing(pc):  # noqa: F811
    pc.save()
    check = hub.Check()
    check.close()
    assert check.start() == {"running": False, "result": None}
    assert not pc.calls("fakegit") and not pc.calls("claude")


def test_unexpected_error_ends_the_run(monkeypatch):
    def fail():
        raise RuntimeError(f"private {EMAIL}")
    monkeypatch.setattr(doctor, "inspect", fail)
    check, plain = hub.Check(), doctor.starter
    check.start()
    result = until(lambda: check.state()["result"], 10, "检查结束")
    assert check.state()["running"] is False and result["ok"] is False and result["items"] == []
    assert "RuntimeError" in result["text"] and "private" not in result["text"] and doctor.starter is plain


def test_who_can_look_and_start(app, monkeypatch):  # noqa: F811
    """都要登录；专用密钥不用授权就能查看和开始。"""
    monkeypatch.setattr(doctor, "inspect", lambda: {"ok": True, "text": "好", "items": []})
    stranger, helper = visitor(app), bearer(app, make_key(app)[1])
    assert stranger.get(URL).status_code == stranger.post(URL).status_code == 401
    assert helper.get(URL).json() == {"running": False, "result": None}
    assert helper.post(URL).status_code == 200 and finished(helper)["text"] == "好"
    assert board(app).get(URL).json()["result"]["ok"] is True
    assert board(app).post(URL, headers={"Origin": "http://example.com"}).status_code == 403  # 别的网页


def test_only_on_the_main_board(repo, dbp):
    from tests.test_auth import make
    app = make(repo, dbp)  # noqa: F811
    with board(app) as c:
        assert c.get(URL).status_code == 404
