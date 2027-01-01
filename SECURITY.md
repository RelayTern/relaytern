# 安全说明

（English below）

## 怎么报告漏洞

请不要在公开的 issue 里写漏洞细节。

1. 打开本仓库的 GitHub 页面，点 **Security**，再点 **Report a vulnerability**，内容只有维护者能看到。
2. 如果没有这个按钮，请开一个 issue，只写「有安全问题，需要私下联系」，不要写细节，等维护者回复。

请尽量写明：

- 用的是哪个提交（`git rev-parse HEAD` 的结果）和 Windows 版本
- 怎么重现，会造成什么后果
- 不要附上登录凭据、令牌或别人的数据

这是测试版，由个人维护，不能保证回复时间。只修复最新版本。

## 已知限制

下面这些是已经知道的，不用当作漏洞报告：

- AI 写的代码和测试以当前 Windows 用户的权限运行。`.nexus/auto.toml` 的 `[tests]` 里没有写 `sandbox = true` 时，RelayTern 接力燕鸥运行的测试没有隔离；写了 `outside` 的那条命令始终在沙箱外运行。
- 看板只监听 `127.0.0.1`，所有页面和接口都要登录。登录能挡住网页、沙箱里的代码、这台电脑的其他用户和误操作；挡不住以你的 Windows 账号直接运行的程序，它们能读到数据目录里的密钥文件 `auth/owner.key`。浏览器的 Cookie 不分端口，打开本机其他端口上的网页服务时也会发给它。自己把端口开放给别人造成的问题也算在这里。
- 评审由 AI 完成，可能漏掉问题，也可能受到代码或文档里文字的误导。最后要由人看改动再提交。
- 命令行工具会把提示词和读到的代码发给各自的模型服务。
- 默认用你自己的会员登录。你也可以添加自己的 API 密钥，它用 Windows 的加密功能按当前用户加密，存在数据目录的 `api/api.db` 里。加密能挡住这台电脑上别的 Windows 账号，以及只拿到这个文件的人；挡不住以你的 Windows 账号直接运行的程序。
- API 费用是估算，以官网账单为准。每日上限只在启动前检查，一次调用或几个同时运行的调用可能超出它。
- API 接入可以填别的接口地址。填了以后，代码和对话会发送给那个地址的服务方，RelayTern 不检查对方怎么处理。只能用 https，本机地址除外；你的 API 密钥也只发给这个地址。

## 欢迎报告的问题

- 其他网页能通过浏览器操作看板，或者绕过登录、Host、Origin 检查
- agent 能绕过受保护文件检查，或者让没评审过的改动混进「提交并完成」
- 专用密钥能做没有授权的操作，或者在条件不满足时完成任务
- 写了 `sandbox = true`，测试却能写到工作目录和临时文件夹以外、读到不该读的文件，或者能联网
- RelayTern 读取、保存或在日志里显示了命令行工具的登录凭据、令牌，或者在日志、页面里显示了看板的密钥、登录码
- 日志、页面、命令参数里出现了 API 密钥原文（页面只显示最后 4 位），或者到了每日费用上限、费用记录损坏时仍然用 API 启动

命令行工具本身的漏洞，请报告给对应的厂商。

---

## English

**Reporting a vulnerability.** Please do not put details in a public issue. On this repository's GitHub page, click **Security**, then **Report a vulnerability**. If that button is missing, open an issue that only says you need private contact about a security problem, and wait for a reply. Include the commit, your Windows version, the steps to reproduce and the impact. Leave out credentials, tokens and other people's data. This is a test release maintained by an individual, so response times are not guaranteed. Only the latest version gets fixes.

**Known limitations, no need to report:**

- Code and tests written by AI run with the current Windows user's permissions. Tests run by RelayTern are not isolated unless `[tests]` in `.nexus/auto.toml` has `sandbox = true`, and an `outside` command always runs outside the sandbox.
- The dashboard listens only on `127.0.0.1`, and every page and API requires a login. The login stops web pages, code in the sandbox, other users of this computer and mistakes. It cannot stop programs that run directly under your Windows account, because they can read the key file `auth/owner.key` in the data directory. Browser cookies are not separated by port, so they are also sent to web services on other ports of this computer. This also includes problems caused by exposing the port to others yourself.
- Reviews are done by AI. They can miss problems or be misled by text in code or documents. A person has to read the changes before committing.
- The command-line tools send prompts and the code they read to their own model services.
- By default RelayTern uses your own account logins. You can also add your own API keys. They are encrypted for the current Windows user and stored in `api/api.db` in the data directory. This stops other Windows accounts on this computer and anyone who only has the file. It does not stop programs that run directly under your Windows account.
- The API cost is an estimate, and your bill on the vendor's website is what counts. The daily limit is only checked before a call starts, so one call, or several running at the same time, may exceed it.
- An API connection can use another API address. Your code and conversations are then sent to the service at that address, and RelayTern does not check what it does with them. Only https is allowed, except for addresses on this computer. The API key of that connection is only sent to this address.

**Please do report:**

- another web page operating the dashboard through the browser, or bypassing the login, Host and Origin checks;
- an agent bypassing the protected-file checks, or getting unreviewed changes into 「提交并完成」 (Commit and finish);
- a key for other programs doing something it was not granted, or finishing a task when the conditions are not met;
- tests with `sandbox = true` that can write outside the working directory and temporary folder, read files they should not, or reach the network;
- RelayTern reading, storing or logging the command-line tools' login credentials or tokens, or showing the dashboard's key or login codes in logs or pages;
- an API key appearing in full in logs, pages or command arguments (pages only show the last 4 characters), or a call being started with the API after the daily limit was reached or while the spending record is damaged.

Report vulnerabilities in the command-line tools themselves to their vendors.
