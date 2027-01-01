# 参与说明

（English below）

第一版只收问题反馈，暂不合并外部代码。请不要花时间准备 pull request，目前不会合并。以后有变化会改这个文件。

你可以按许可证 AGPL-3.0 的条件自己修改和分发。

## 怎么反馈问题

安全漏洞不要公开发，按 [SECURITY.md](SECURITY.md) 私下报告。其他问题请开 issue，写明：

1. 你做了什么，希望看到什么，实际看到什么。
2. 用的是哪个提交（`git rev-parse HEAD` 的结果）。
3. 环境检查的输出：

   ```powershell
   .\.venv\Scripts\python -P -m nexus.doctor
   ```

4. 看板启动不了的话，附上数据目录里 `board.log` 的最后几行。

发出去之前请自己看一遍。环境检查会遮住账号名和邮箱，日志会遮住常见格式的令牌，但里面仍可能有项目名、文件路径等你不想公开的内容。

## 自己改代码时运行测试

在安装目录里运行。没有安装 Node.js 时，页面脚本的测试会跳过。

```powershell
# 先装上测试要用的依赖，install.bat 不装它们
.\.venv\Scripts\python -m pip install -e .[dev]

# 日常检查，跳过慢测试
.\.venv\Scripts\python -m pytest -q -n 8 --dist worksteal -m "not slow"

# 完整检查，包括慢测试
.\.venv\Scripts\python -m pytest -q -n 8 --dist worksteal
```

标了 `host` 的测试依赖 Git 钩子、目录联接、浏览器或 `tasklist`，在沙箱里得不到有效结果。上面两条命令不经过沙箱，会连它们一起运行。要在沙箱里运行测试时，用 `-m "not slow and not host"` 排除它们，再在沙箱外用 `-m "host and not slow"` 单独运行。

---

## English

The first release only accepts issue reports. External code is not being merged for now, so please do not spend time preparing a pull request. This file will be updated if that changes. You may modify and distribute the code yourself under the terms of AGPL-3.0.

**Reporting a problem.** Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md). For anything else, open an issue in Chinese or English with:

1. what you did, what you expected and what happened;
2. the commit you are on (output of `git rev-parse HEAD`);
3. the output of the environment check, using the `nexus.doctor` command above;
4. the last lines of `board.log` in the data directory, if the dashboard does not start.

Read it through before posting. The environment check hides account names and email addresses, and the log hides tokens in common formats, but they may still contain project names, file paths or other things you do not want to publish.

**Running tests on your own changes.** Run the `pip install` command above once in the install directory: `install.bat` does not install the test dependencies. Then use the two `pytest` commands. The first skips slow tests and the second includes them. Page script tests are skipped if Node.js is not installed. Tests marked `host` depend on Git hooks, directory junctions, a browser or `tasklist` and give no valid result inside a sandbox. The two commands above do not use a sandbox, so they include them. If you run the tests in a sandbox, exclude them with `-m "not slow and not host"`, then run them outside it with `-m "host and not slow"`.
