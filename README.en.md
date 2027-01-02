# RelayTern

[中文](README.md)

RelayTern lets Claude Code, Codex CLI and Antigravity CLI share one task queue on your own computer: one company's tool builds, another company's tool reviews, and you check the result and commit it. It consists of a local MCP server and a local web board.

This is a 0.1 test release. Features and settings files may change.

No one else has installed RelayTern from scratch on their own computer yet. We also haven't completed a task through an API connection with a real API key. If you run into problems, please open an issue as described in [CONTRIBUTING.md](CONTRIBUTING.md).

The internal code name is nexus, so commands and folders still use that name.

Button and page names in curly quotes are the ones you see on the English board. [SPEC.md](SPEC.md) and the comments in the code are only available in Chinese for now.

## What it looks like

Follow a task from creation to approval. Claude writes the code, Codex reviews it, and you send it back. Claude revises the code, Codex reviews it again, and you give final approval.

<img src="docs/images/relaytern-task.png" width="640" alt="The temperature converter task timeline shows two rounds of review complete and the task awaiting your approval">

Review the changes one file at a time before you commit.

![The file list on the left has convert.py selected, and the diff on the right shows the new temperature conversion code](docs/images/relaytern-review.png)

Ask both tools at once in the group chat.

![Claude and Codex each suggest edge cases to test in the temperature converter](docs/images/relaytern-chat.png)

## Who it is for

A good fit if you:

- write code with command-line AI tools on Windows and already have accounts with at least two of the companies;
- want one tool to build and another to check, while you still decide what gets committed and pushed;
- know Git and can read a code diff.

Not a good fit if you:

- want several people to share one board, or want to host it on a server;
- want to merge code without looking at the changes.

## Requirements

Only Windows is supported for now.

- Windows 10 or 11
- Python 3.12 or newer
- Git for Windows
- At least two of these command-line tools, installed and signed in by you:

| Tool | Sign-in command | What it can do in RelayTern |
| --- | --- | --- |
| Claude Code | `claude auth login` | Build, review, chat |
| Codex CLI | `codex login` | Build, review, chat |
| Antigravity CLI | `agy` (follow the prompts on first run) | Chat. For now it cannot be chosen as builder or reviewer on the board |

To finish the first task as described below, you need both Claude Code and Codex CLI.

## Install

You must download RelayTern with `git clone`. A folder unpacked from a ZIP download has no `.git`, and the board will not start.

Use only English letters and digits in the install path, with no spaces. This example uses `D:\nexus`. Install and sign in to the command-line tools above first, then download RelayTern in PowerShell:

```powershell
git clone https://github.com/relaytern/relaytern.git D:\nexus
```

Then double-click `install.bat` in `D:\nexus`. It checks Git and Python, creates `.venv`, installs the dependencies, runs the environment check once, and finally asks whether to start the board.

- If a step fails, it stops there and the window shows the reason and what to do. Fix the problem and double-click it again.
- It does not download or install Git, Python or the command-line tools for you, and it needs no administrator rights.
- You can run it again when RelayTern is already installed. The existing `.venv` is kept.

If double-clicking does not work, install by hand. These commands do the same, except that they do not run the environment check:

```powershell
cd D:\nexus
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -e .
```

Runtime data (logs, chat attachments and so on) goes into `NexusData` next to the install folder, which is `D:\NexusData` in this example. To move it, set the environment variable `NEXUS_DATA_DIR` to another absolute path. It cannot be inside the RelayTern folder or any project folder, and it cannot contain them.

## Environment check

`install.bat` has already run it once. To check again later, go to “Settings → General” on the main board and click “Start check” under “Environment check”, or run this in the install folder:

```powershell
.\.venv\Scripts\python -P -m nexus.doctor
```

Both give the same result. On the board each item shows “Passed”, “Failed” or “Unknown”. In the window the words are “OK”, “Problem” and “Not sure”. Each item also says what to do about it. If the last paragraph says “Result: RelayTern is ready to use.”, continue. It only checks. It does not install anything, change any settings or call a model.

If a sign-in status is “Unknown”, open that tool yourself and make sure you are signed in.

## Connect your own project

Double-click `start-nexus.bat` in the RelayTern install folder. The browser opens the main board and signs you in. You do not need to type anything. If no project is connected yet, you first see the “First-time guide”. Follow its four steps:

1. “Environment check”: click “Start check”. You can go on only when at least two command-line tools work. If there are fewer, the page says which one to install and how to sign in.

2. “Add project”: click “Add project” and choose one of these.

   - “Existing project”: the project must be the root of a Git repository. Enter the full path, such as `D:\my-app`, and click “Preview”. The preview lists every file that will be created, merged or skipped. Expand a merged file to see what is added. Nothing has been written at this point. If everything looks right, click “Connect…”, then “Connect”.
   - “New project”: enter an empty folder, or one that does not exist yet, and click “Create”. It sets up Git, writes the RelayTern files and commits once, so the project is ready to use. If it fails partway, nothing is left behind.

   If the folder name has no English letters or digits, or another project already uses the name, enter an English name as well. When the project shows “Running”, click “Next”. You do not need to restart the board.

3. “Trust the project”: copy the two commands on the page and run each one once in PowerShell. They open Claude Code and Codex CLI. When the tools ask whether to trust the folder, agree, then exit. If they also ask whether to enable the nexus server, agree to that too. They cannot connect to RelayTern from a folder that is not trusted. RelayTern cannot check this step by itself, so click “I have done this” when you finish.

   The page then checks whether autopilot can start work. If it cannot, the page shows the reason and what to do. Follow it and click “Check again”. If autopilot has stopped, also click “Turn autopilot on again”. The step is complete only when the page shows “Ready”.

4. “First task”: see the next section.

If you click “Skip”, the guide no longer opens by itself. To open it again, go to “Settings → General” on the main board and click “Open the guide”. To add more projects later, click “Projects” at the top, then “Add project”. The form is the same as in the guide, and you need to do step 3 for each new project too.

A few things to know when you connect an existing project:

- “Also commit these files” is selected by default. It commits only the files written by this step, only on your computer, and does not push. Your other uncommitted changes are not affected. If the project is in the middle of a merge or rebase, or something is already staged, nothing is committed. The result shows the reason and the commands to commit by hand. The same happens if the commit fails, and the files stay in place.
- The autopilot rules (`.nexus/auto.toml`) and prompt templates (the `.nexus/auto/` folder) are only read from the committed version, so they have no effect until committed. The chat settings `.nexus/chat.toml` are different: the board reads the current file when it starts, so they take effect even if not committed.
- These files contain absolute paths from your computer. Decide whether you want to publish them before pushing to a public repository.
- To use Antigravity in chats, also run the `agy plugin install "…"` command shown in the result.

You can also connect an existing project from the command line, without the board. In the RelayTern install folder, run:

```powershell
.\.venv\Scripts\python -P -m nexus.tools.attach D:\my-app
```

It writes the same files as the board but does not commit them. If the folder name has no English letters or digits, add `--name an-english-name` at the end. Read through the files, then commit them in your project:

```powershell
cd D:\my-app
git add .mcp.json .codex/config.toml .agents .claude/settings.json AGENTS.md CLAUDE.md .nexus .gitignore start-nexus.bat
git commit -m "Connect RelayTern"
```

Then double-click `start-nexus.bat` in your project. When the window shows “RelayTern board: http://127.0.0.1:8766”, the project is on the list and you can close the window. Finally, go to “Settings → General” and click “Restart board”. The project then appears in the list.

## Finish your first task

Step 4 of the guide opens a small task that is already filled in: “Add one line to the README”. Claude builds it and Codex reviews it, and “Start automatically” is not selected. Before you start, make sure the project has no uncommitted changes.

1. Click “Open the filled-in task”, read the title and the spec, change them if you like, and click “Create task”. Creating a task does not call a model.
2. Click “Auto-start with Claude” on the task. If autopilot is on, Claude then starts working. To start it yourself instead, click “Copy instructions”, open Claude Code in the project folder, and paste the instructions. From here on it uses your plan's quota. A tool switched to the API is billed by usage, see "Plan sign-in and API keys" below.
3. Look at “Autopilot” at the top. Once its settings are committed, it is on by default when the board starts, and it calls Codex to review after the build is submitted. If it is off, click “Copy instructions” again and paste the instructions into Codex CLI. The maximum number of runs per day and rounds per task are set in the project's `.nexus/auto.toml` (`daily_runs` and `max_rounds`, initially 12 runs and 3 rounds).
4. Wait while the task goes through “Building”, “To review” and “Reviewing” to “Needs approval”. If the review fails, the task goes back to the builder. If it goes over the maximum number of rounds, it pauses and waits for you.
5. Click “Review changes” and read every file. Then run the tests in your project yourself.
6. If everything is fine, click “Commit and finish”. In the dialog, check the files and the commit message, select “I have run the full test”, and click “Commit and finish” again. If something is wrong, click “Send back”.
7. This only commits on your computer. It does not push. To push, click “Push”, check the details in the dialog, and confirm.

Keep later tasks small too, such as adding one test for a function. Click “Tasks”, then “+ New task”. Write what you need and when it is done in the spec, choose the builder, and leave the reviewer on “Auto”. If autopilot is on, select “Start automatically” to start building automatically as well, without copying instructions.

You can click “Stop now” at any time to interrupt the running call and turn autopilot off.

If autopilot stops by itself, the page shows which file caused it, what the file is, and whether you can delete it. After you deal with it, turn “Autopilot” on again with the switch at the top of the page. `.claude/settings.local.json` holds Claude Code's settings for your computer. Claude does not read it when RelayTern starts it automatically, so having this file does not affect autopilot. If the file changes while an automatic call is running, autopilot still stops. If your Claude Code is too old to support `--setting-sources`, autopilot stops whenever this file exists, so upgrade Claude Code.

If the AI hands a task back unfinished twice in a row, the task pauses and the page shows the latest reason. After you deal with it, click “Continue” on the tasks page. The count starts over and work starts by itself as usual. Clicking “Release” yourself does not count towards the two.

The project's `.nexus/auto.toml` has two optional settings under `[auto]`. Commit your changes, then turn “Autopilot” off and on again.

- `first_max_used_percent` defaults to `100`, so there is no extra limit on the first automatic build. Set it to an integer from 0 to 100. For example, with a limit of `50`, a builder that has used 60% of its five-hour subscription quota will retry after the reset. At exactly 50%, it can start right away. The task page and workbench show the reset time. Rework, reviews and API connections are unaffected.
- `claude_auto_compact_window` sets the window size Claude Code uses for automatic context compaction. It defaults to `200000` tokens and applies to autopilot, group chats and API connection tests.

## Choosing a model

Newly connected projects do not name a model, so each command-line tool uses its own default. The page shows “Default model”. Claude Code reports the actual model name in its output, so the page shows that name once the run has finished.

To choose a model, add `"--model", "model-name"` to the command:

- Automatic building and review: in the project's `.nexus/auto.toml`, add it to both `implement` and `review` under `[agents.claude]` or `[agents.codex]`. Commit the change, then turn “Autopilot” off and on again.
- Chats: in the project's `.nexus/chat.toml`, add it to the member's `command` (project chat) and `general_command` (general chats). Commit this change too, then restart the board.

Where to put it: before `"--effort"` for Claude, before the first `"-c"` for Codex, and before `"-p={prompt}"` for Antigravity. For example, Claude's build command:

```toml
implement = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits", "--strict-mcp-config",
             "--model", "model-name", "--effort", "high"]
```

Write the model name the way that tool expects it, and make sure your account can use it. Projects connected earlier whose settings already name a model keep using that model. If an API connection has a model name, that name takes priority.

## Start, restart and close the board

- Start: double-click `start-nexus.bat` in the install folder. The board runs in the background without a window, and the browser is signed in automatically. If it is already running, this only opens the browser.
- Sign-in: if you see the sign-in page, or a page shows “You are signed out. Double-click start-nexus.bat to open the board again”, double-click it again. A sign-in expires only after 30 days without use, and it survives restarts. To sign out every browser, go to “Settings → Sign in” and click “Sign out everywhere”.
- For other programs: go to “Settings → Access keys” and create a key. It is shown only once. The program sends `Authorization: Bearer <key>` with its requests, or you enter the key on the sign-in page. Pushing, creating projects, deleting chats and similar actions are off by default. You turn them on one by one, and you can turn them off or revoke the key at any time. With “Create project” on, the program can still only create and add projects inside the “Allowed root folder” under “Settings → Projects”, and only you can change that folder. The program can merge a task once its review and full test have passed. If the spec of the task has a `Manual check`, you also have to turn on “Do the hands-on check for the owner”, and the program has to write what it checked. Anything it could not do appears under “For you” on the home page: click “Open” to do it yourself, or “Dismiss”. The history shows the key's name for everything it did.
- Restart and close: on the main board, go to “Settings → General” and click “Restart board” or “Close board”. Running tasks are interrupted. After a restart, click “Release and continue” on them.
- Language: Chinese and English. The pages follow your browser's language. You can switch in the top bar or under “Settings → Appearance”, and desktop notifications follow the pages. The install window, the environment check command, the startup failure message box and GitHub reminders follow the Windows display language: Chinese on a Chinese system, English otherwise. Set the environment variable `NEXUS_LANG` to `zh` or `en` to choose one. Logs are in Chinese only. The language the AI writes in is a separate setting for each project: choose it with “AI reply language” under “Settings → General”. It starts as the language of the board when you add the project. Projects from before this setting stay in Chinese.
- The address is `http://127.0.0.1:8765`. If the port is taken, choose another one with the environment variable `NEXUS_WEB_PORT`.
- If startup fails, a message box appears. The log is `board.log` in the data folder, and the previous one is `board.log.1`.
- Troubleshooting: run `start-nexus.bat --console` to see the output in the window. Closing the window stops the board. The browser does not open by itself in this mode, so open the sign-in link shown in the window. The link is valid for 60 seconds and works once. The same applies to a project's own `start-nexus.bat`.

## Known limitations

- **Code and tests written by AI run with the permissions of your current Windows user.** They may read and write any file you can. RelayTern has reviews, protected-file checks and other measures, but these do not replace isolation. Try it on an unimportant project first and back up important files.
- You can configure `[tests]` in the project's `.nexus/auto.toml` so that RelayTern runs the full test automatically after a review passes. With `sandbox = true`, the test command in `command` runs in the Codex sandbox. If you also set `outside`, that command runs after the sandboxed tests pass, outside the sandbox and with your current user permissions, so it is not isolated. `[tests]` is not configured by default. The sandbox also does not isolate code you run yourself.
- **The board is for use on this computer only.** It listens only on `127.0.0.1`, and every page requires a sign-in. The sign-in stops web pages, code in the sandbox, other users of this computer and mistakes. It cannot stop programs that run directly under your Windows account, because they can read the key file in the data folder. Do not expose the board to others through port forwarding, a reverse proxy or similar means. Do not run untrusted web services on this computer either: when the browser opens them, it also sends them the board's sign-in cookie.
- Only Windows is supported.
- Each project works on one task at a time.
- AI reviews miss problems. Read the changes and run the tests yourself before committing.

## Plan sign-in and API keys

- By default RelayTern uses the plan you signed in with. It only starts the official command-line tools that you installed and signed in to yourself. It does not read or store sign-in credentials.
- Claude Code and Codex can also use your own API key, billed by usage. Go to “Settings → Models”, click “Add API connection”, enter the key and a daily spending limit, then select it under “Call with” for that tool. Autopilot and the chats use it from the next call on, in all projects. The key is encrypted for your Windows account and stored on this computer. To use other models, see "Using an API connection" below.
- The API cost shown on the page is an estimate. Your bill on the company's website is what counts. Once the daily limit is reached, nothing more is started, and work continues automatically the next day. The limit is only checked before a call starts: Codex cannot be stopped midway, so one call may go over it, and when several calls run at the same time, either tool may go over it. Set a usage limit on the company's website as well.
- Usage counts against your own accounts. Whether this use is allowed, and what limits apply, is governed by each company's terms. Terms may change, so please read them before use:
  - [Legal and compliance - Claude Code Docs](https://code.claude.com/docs/en/legal-and-compliance)
  - [Codex App Server | ChatGPT Learn](https://learn.chatgpt.com/docs/app-server)
  - [Terms of Service](https://antigravity.google/terms) (Google Antigravity)
- These tools send prompts and the code they read to their own model services. Do not connect code that must not leave your computer.
- This project is not affiliated with, endorsed by or sponsored by Anthropic, OpenAI or Google.

## Using an API connection

**Experimental feature.** Start with a low daily spending limit and set a usage limit on the API provider's website as well.

Go to “Settings → Models” and click “Add API connection”. Leave “API address (leave empty for the official one)” empty to use the official service with your own key. If you enter an address, Claude Code or Codex sends its requests to the model there instead.

1. Choose the tool it is for and enter the API address. It must start with https. Addresses on this computer (`127.0.0.1`, `localhost`) may use http. The address cannot be changed after saving. To use another one, add another connection.
2. Enter the model name, the daily spending limit and the three prices. The cost is always calculated from the prices you enter.
3. Read the notes, select “I understand, send to this address”, and click “Save”.
4. Click “Try it”. Once it works, select it under “Call with” for that tool.

The two tools need different interfaces, so check with the service first:

- For Claude Code, the service must provide an interface compatible with Anthropic's. Claude Code adds `/v1/messages` to the address, so do not include `/v1`.
- For Codex, the service must provide the Responses interface. Codex adds `/responses` to the address, so the address usually ends with `/v1`. A service that only provides Chat Completions does not work.

To use a model on this computer:

- Start the local model service first and enter its port in the address, for example `http://127.0.0.1:11434` for Claude Code or `http://127.0.0.1:11434/v1` for Codex. Use the model name the service uses.
- If the service needs no key, you can leave the key empty.
- Prices must be greater than 0; there is no other minimum. If the model costs nothing, enter 0.0001 for all three prices and set the daily spending limit as usual.

Before you use it:

- Your code and conversations are sent to the service at this address. Only enter an address you trust.
- There is no guarantee of how well other models work or whether they can call tools. RelayTern does not recommend any particular provider.
- The daily limit is only checked before a call starts. Neither tool can be stopped midway, so one call may go over it. If the service does not report usage, the call is counted as using up everything left for the day, so usually nothing more is started that day. The same happens with a wrong key, a low balance or a wrong model name: once fixed, change the key, or click “Change” and save again, and you can retry the same day.
- Tasks, chats and call records show the actual model name. When both tools use the same model, the page says “The builder and the reviewer use the same model”, but does not stop you.

## Feedback and security issues

- Feedback: see [CONTRIBUTING.md](CONTRIBUTING.md). The first release only accepts issue reports. External code is not being merged for now.
- Security vulnerabilities: please do not open a public issue. Report them privately as described in [SECURITY.md](SECURITY.md).

## License

[AGPL-3.0](https://www.gnu.org/licenses/agpl-3.0.html) (SPDX: `AGPL-3.0-only`).
