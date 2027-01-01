"""共享 fixture：每个测试在 tmp_path 里有自己的 git 仓库（从模板复制）和一个独立的 nexus 数据库。"""

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import nexus

ROOT = Path(__file__).resolve().parents[1]  # 当前这份代码的根目录
# T-098：可编辑安装指向主目录，在别的目录里运行测试时，可能测的是主目录的旧代码。用普通异常停下，pytest 的退出码是 4：
# 自动测试（checks.py）把 1、2 当成测试失败退回返工，而这是环境问题，应当暂停等人处理
if (_loaded := Path(getattr(nexus, "__file__", None) or list(nexus.__path__)[0]).resolve()) != ROOT / "nexus" / "__init__.py":
    raise RuntimeError(f"导入的 nexus 不是当前这份代码：实际是 {_loaded}，应当是 {ROOT / 'nexus' / '__init__.py'}。"
                       "请在这份代码的根目录里用 python -m pytest 运行。")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from nexus import db as nx  # noqa: E402
from nexus import auth, doctor, exe  # noqa: E402
from nexus.chat import agents  # noqa: E402
from nexus.gitops import Git  # noqa: E402


def without_launcher(path: str, found: str | None) -> str:
    """T-116：Git for Windows 的 cmd\\git.exe 和 bin\\git.exe 只是启动器，会再起一个真正的 mingw64\\bin\\git.exe，每次多花约三成时间。
    found（在 path 里找到的 git）是启动器时，返回真正的 git 排在最前面的 PATH；末尾加上 usr\\bin，运行仓库钩子要用里面的 sh，平时由启动器加。
    其他情况（已经是真正的 git、别的系统、别的装法）原样返回。"""
    if not found or Path(found).name.lower() != "git.exe" or Path(found).parent.name.lower() not in ("cmd", "bin"):
        return path
    real, tools = Path(found).parents[1] / "mingw64" / "bin", Path(found).parents[1] / "usr" / "bin"
    return os.pathsep.join([str(real), path, str(tools)]) if (real / "git.exe").is_file() and (tools / "sh.exe").is_file() else path


# 测试进程和它启动的子进程都直接用真正的 git；git 的版本和参数不变
os.environ["PATH"] = without_launcher(os.environ.get("PATH", ""), shutil.which("git"))
os.environ["NEXUS_LANG"] = "zh"  # 命令行、弹框和 GitHub 提醒的语言（T-152）：测试的结果不随这台电脑的显示语言变，测英文的自己改

FAKE_ENV = frozenset({"FAKE_CLI_PIDFILE", "FAKE_AUTO_RECORD", "FAKE_AUTO_REPO", "FAKE_AUTO_DB", "FAKE_AUTO_QUOTA", "FAKE_AUTO_USAGE_CLAUDE", "FAKE_AUTO_USAGE_CODEX", "FAKE_AUTO_MODEL",
                      *(f"FAKE_{kind}_{name}" for kind in ("CLI", "AUTO") for name in ("CLAUDE", "CODEX", "AGY")),
                      # 真实 CLI 的 MCP 配置显式写了 NEXUS_PROJECT；假 CLI 没有配置文件，用继承的环境代替它（只在测试里放行）
                      "NEXUS_PROJECT"})


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=30)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    return p.stdout.decode("utf-8")


# ---------- 有上限的等待（T-129）：到时间就失败，不会一直等下去 ----------


def together(*jobs: Callable[[], object], timeout: float = 30) -> list:
    """同时在几个线程里执行 jobs，按顺序返回结果；有一个出错就抛出它的异常。
    不用 ThreadPoolExecutor：它退出时会一直等没结束的线程，给 result() 写了超时也没用。"""
    results, errors = {}, []

    def run(i: int, job: Callable[[], object]) -> None:
        try:
            results[i] = job()
        except BaseException as e:  # noqa: BLE001  交给调用它的测试抛出
            errors.append(e)

    threads = [threading.Thread(target=run, args=x, daemon=True) for x in enumerate(jobs)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0, deadline - time.monotonic()))
    if errors:
        raise errors[0]
    assert len(results) == len(jobs), f"{timeout} 秒内没有全部结束，只完成了第 {sorted(results)} 个"
    return [results[i] for i in range(len(jobs))]


def first_line(proc: subprocess.Popen, timeout: float = 30) -> str | bytes:
    """子进程输出的下一行。到时间还没有就结束这个进程并失败：管道的 readline 自己没有超时。"""
    try:
        return together(proc.stdout.readline, timeout=timeout)[0]
    except AssertionError:
        proc.kill()
        raise AssertionError(f"子进程 {timeout} 秒内没有输出一行：{proc.args}") from None


def run_tree(argv: list[str], timeout: float, **kw) -> subprocess.CompletedProcess:
    """和 subprocess.run 一样，但超时时结束整个进程树。subprocess.run 只结束直接启动的那个进程，然后没有上限地等输出管道关闭：
    它启动的进程还拿着管道时会一直等下去。"""
    p = subprocess.Popen(argv, start_new_session=os.name != "nt", **kw)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            p.communicate(timeout=10)
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


# ---------- 模板仓库（T-097）：同样的仓库每个测试进程只用 git 建一次，之后复制文件 ----------

_home: Path | None = None  # 放模板的临时目录
_made: dict[Callable[[Path], object], Path] = {}  # 建仓库的函数 → 建好的模板


@contextmanager
def template_home(base: Path):
    """在 base 下面开一个放模板的临时目录，退出时连同模板一起删掉。"""
    global _home, _made
    saved = _home, _made
    with tempfile.TemporaryDirectory(prefix="repo-templates-", dir=base, ignore_cleanup_errors=True) as folder:
        _home, _made = Path(folder), {}
        try:
            yield _home
        finally:
            _home, _made = saved


@pytest.fixture(scope="session", autouse=True)
def repo_templates(tmp_path_factory):
    """基础模板在所有测试之前建好，不受某个测试改过的环境变量影响。"""
    with template_home(tmp_path_factory.getbasetemp()):
        template(_init_repo)
        yield


def template(build: Callable[[Path], object]) -> Path:
    """build(空目录) 建出来的仓库，每个进程只建一次。只能拿来复制，不能改。"""
    if build not in _made:
        path = Path(tempfile.mkdtemp(dir=_home))
        build(path)
        _made[build] = path  # 建成了才记下
    return _made[build]


def _not_copied(folder: str, names: list[str]) -> list[str]:
    """.git 里不复制示例 hooks 和 git 的锁文件（git commit 之后的后台维护可能还拿着锁）。"""
    return [n for n in names if n.endswith((".sample", ".lock"))] if ".git" in Path(folder).parts else []


def copied(repo: Path, build: Callable[[Path], object]) -> Path:
    """在 repo 里放一份 build 建的仓库：从模板复制，各份互不影响。repo 里已经有文件时不复制，直接在那里 build。
    build 必须是模块级函数，结果只取决于目录（不能带每个测试不同的内容）。"""
    if repo.exists() and any(repo.iterdir()):
        build(repo)
    else:
        shutil.copytree(template(build), repo, ignore=_not_copied, dirs_exist_ok=True)
        if (repo / ".git" / "index").exists():
            # 索引里记着模板文件的创建时间等信息，和复制出来的对不上，以后第一次 git status 就会重写索引，
            # 检查「没有副作用」的测试会误报：先刷新好。每次复制只启动这一次 git
            git(repo, "update-index", "-q", "--refresh")
    return repo


def _copy_missing(src: str, dst: str) -> str:
    return dst if os.path.exists(dst) else shutil.copy2(src, dst)


def with_task(main: Path, dbp: Path, build: Callable[[Path], object]) -> Path:
    """T-116：给 main 加上一个有任务目录的任务 T-001，返回任务目录。每次真的领取、提交、评审要启动五十多次 git，所以也从模板复制。
    build(目录) 用真实的流程在 <目录>/repo（和 main 出自同一个模板，还没有新提交）、<目录>/repo-wt/T-001 和 <目录>/nexus.db 里做好它。
    复制的有：.git 里多出来的文件、任务目录、任务库里的记录；其中的绝对路径（两处 git 登记和 task_git.worktree）换成这一份的。"""
    made, path = template(build), main.with_name(main.name + "-wt") / "T-001"
    tip = Path(".git", "refs", "heads", "main")
    assert (main / tip).read_text() == (made / "repo" / tip).read_text(), "main 已经有新提交，或者不是同一个模板复制的"
    shutil.copytree(made / "repo", main, ignore=_not_copied, copy_function=_copy_missing, dirs_exist_ok=True)
    shutil.copytree(made / "repo-wt" / "T-001", path)
    entry = main / ".git" / "worktrees" / "T-001"
    for file, text in ((entry / "gitdir", f"{path.as_posix()}/.git\n"), (path / ".git", f"gitdir: {entry.as_posix()}\n")):
        with open(file, "r+", encoding="utf-8", newline="\n") as f:  # 原地改写：Windows 上 .git 是隐藏文件，用 "w" 打不开
            f.write(text)
            f.truncate()
    git(path, "update-index", "-q", "--refresh")  # 原因见 copied
    with closing(nx.connect(dbp)) as conn:
        conn.execute("ATTACH ? AS made", (str(made / "nexus.db"),))
        conn.execute("BEGIN IMMEDIATE")
        for (table,) in conn.execute("SELECT name FROM made.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid").fetchall():
            conn.execute(f"INSERT INTO main.{table} SELECT * FROM made.{table}")
        conn.execute("UPDATE main.task_git SET worktree=?", (str(path),))
        conn.execute("COMMIT")
    return path


def empty_repo(repo: Path) -> Path:
    """只执行过 git init 的仓库，没有提交。"""
    return copied(repo, _empty_repo)


def _empty_repo(repo: Path) -> None:
    git(repo, "init", "-q")


def init_repo(repo: Path) -> Path:
    """有 app.py、.gitignore 和一个提交的仓库。"""
    return copied(repo, _init_repo)


def _init_repo(repo: Path) -> None:
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Nexus Test")
    git(repo, "config", "user.email", "nexus-test@example.invalid")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    commit_all(repo, "init")


def cookie(data: Path) -> str:
    """登录使用这个数据目录的看板（T-134），返回请求头 Cookie 的内容。"""
    a = auth.Auth(data, data)
    return f"{a.cookie}={a.redeem(auth.link(data, 1).partition('#')[2])}"


def board(app, port: int = 8765) -> TestClient:
    """看板的测试客户端：Host 和 Origin 都是本看板（看板只接受 127.0.0.1 / localhost 加本端口的请求，SPEC 第 12 节），并且已经登录。
    只挂了一部分路由、没有登录模块的 app 不用登录。"""
    base, login = f"http://127.0.0.1:{port}", getattr(app.state, "auth", None)
    return TestClient(app, base_url=base, headers={"Origin": base, **({"Cookie": cookie(login.data)} if login else {})})


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-verify", "-m", message)


def decoys(folder: Path) -> Path:
    """在 folder 里放和依赖、标准库、nexus 包重名的文件（T-093）：一旦被导入就在返回的文件里留下名字并报错。"""
    marker = folder / "decoy-loaded"
    code = f"open({str(marker)!r}, 'a').write(__name__ + ' ')\nraise ImportError('decoy ' + __name__)\n"
    (folder / "nexus").mkdir()
    for name in ("mcp.py", "sqlite3.py", "fastapi.py", "nexus/__init__.py"):
        (folder / name).write_text(code, encoding="utf-8")
    return marker


@pytest.fixture(autouse=True)
def child_code(monkeypatch) -> None:
    """测试启动的 python 子进程，不管当前目录在哪、带不带 -P，都加载当前这份代码，而不是可编辑安装指向的那份（T-098）。
    MCP 客户端和 agent CLI 只传一部分环境变量，不带 PYTHONPATH：那些地方要另外写明，或者从 ROOT 启动。"""
    monkeypatch.setenv("PYTHONPATH", str(ROOT), prepend=os.pathsep)


@pytest.fixture(autouse=True)
def git_found_once(monkeypatch) -> None:
    """T-116：exe.git() 每次都重新查找、核对 git 的位置，一条用例里要查几百次。同一条用例里 PATH、当前目录、安装目录和不可信目录都没变时，
    直接用上次的结果；报错的不记。查找和核对本身由 test_exe.py 测，那里不用这个（同名 fixture 换成了空的）。"""
    find, found = exe.git, {}

    def once(*untrusted: Path) -> str:
        key = os.environ.get("PATH"), os.getcwd(), exe.INSTALL, untrusted
        if key not in found:
            found[key] = find(*untrusted)
        return found[key]

    monkeypatch.setattr(exe, "git", once)


@pytest.fixture(autouse=True)
def nexus_data(tmp_path_factory, monkeypatch) -> Path:
    """每个测试一个独立的 Nexus 数据目录（NEXUS_DATA_DIR）：在 tmp_path 和测试项目之外，测试从不读写真正的数据目录。"""
    path = tmp_path_factory.mktemp("nexus-data")
    monkeypatch.setenv("NEXUS_DATA_DIR", str(path))
    return path


@pytest.fixture(autouse=True)
def claude_help_known(monkeypatch) -> None:
    """当作本机的 Claude 认 --setting-sources（T-154）：测试里不去启动 claude --help。查的过程由 test_auto_local.py 测，那里换回真的。"""
    monkeypatch.setattr(doctor, "skips_local", lambda project: True)


@pytest.fixture(autouse=True)
def fake_cli_env(monkeypatch) -> None:
    """假 CLI（fake_cli.py、fake_auto_cli.py）靠 FAKE_* 环境变量控制行为，启动 MCP 服务时靠继承的 NEXUS_PROJECT 代替插件配置：
    只在测试里把这些名字加进 agent CLI 的环境白名单（T-030）。运行 pytest 的终端里可能设着指向真实项目的 NEXUS_PROJECT：
    先清掉，需要它的测试自己指定临时仓库（T-105）。"""
    monkeypatch.delenv("NEXUS_PROJECT", raising=False)
    monkeypatch.setattr(agents, "ENV_KEEP", agents.ENV_KEEP | FAKE_ENV)


@pytest.fixture
def repo(tmp_path) -> Path:
    return init_repo(tmp_path / "repo")


@pytest.fixture
def gitops(repo) -> Git:
    return Git(repo)


@pytest.fixture
def dbp(tmp_path) -> Path:
    path = tmp_path / "db" / "nexus.db"
    nx.init_db(path)
    return path
