# 命令行

[English](../en/CLI.md) · [Русский](../ru/CLI.md) · **中文**

[← 文档](README.md)

```powershell
codexsync -c config.toml <命令>                # 已安装
python -m codexsync -c config.toml <命令>      # 直接用源码检出，不安装
codexsync-gui.exe -c config.toml <命令>        # Windows 窗口版构建，不弹控制台
```

全局选项：`-c/--config` —— `config.toml` 的路径；`-v/--verbose` —— 详细日志，包括
看到了哪些 Codex 进程；`-V/--version` —— 打印版本并退出，用它可以询问下载到的
exe 究竟是什么版本。在任何命令或子命令后加 `-h` 会打印它的选项。

## 全部命令

「冷」表示这条命令在 Codex 关闭之前拒绝运行。其余命令只读取（或只写到 `.codex`
之外），任何时候都可以运行。

| 命令 | 冷？ | 作用 | 详情 |
|---|---|---|---|
| `init-config` | — | 用内置模板写出一个 `config.toml` | [见下](#上手) |
| `validate` | 否 | 加载并检查配置，包括会写入的命令是否接受它 | [见下](#上手) |
| `config check` | 否 | 报告本版本会对 `config.toml` 做哪些改动 | [配置](CONFIGURATION.md#升级来自旧版本的配置) |
| `config upgrade` | 否 | 以一次确认过的写入应用这些改动 | [配置](CONFIGURATION.md#升级来自旧版本的配置) |
| `config set` / `unset` | 否 | 像“设置”页那样修改或删除一个值（`--dry-run` 显示改动） | [见下](#窗口与控制台) |
| `config mapping` | 否 | 列出、建议、添加或删除 `[[path_mappings]]` 规则 | [见下](#窗口与控制台) |
| `config roots` | 否 | 列出 `.codex` 与云端副本的一层内容，用于选择 `targets.include_roots` | [见下](#窗口与控制台) |
| `config history` | 否 | `config.toml` 的已保存版本 | [见下](#窗口与控制台) |
| `doctor` / `preflight` | 否 | 环境诊断；两者相同且无副作用 | [见下](#上手) |
| `plan` | 否 | 显示一次同步会做什么——在 `scope = "full"` 下包括文件、聊天和项目，与窗口中的「试运行」相同（Codex 开着时标记为 `volatile`） | [同步](SYNC.md) |
| `sync` | **是** | 设置、对话和项目，与“同步”按钮相同（`[sync] scope`；`--scope settings` 只复制文件；`--direction` 单次指定方向），先备份 | [同步](SYNC.md) |
| `restore` | **是** | 从经过校验的备份还原文件 | [恢复](RECOVERY.md#还原一份备份) |
| `guardian watch` | 否 | 在 Codex 运行期间持续拍摄全局状态的快照 | [守护](GUARDIAN.md) |
| `guardian snapshot --once` | 否 | 立即拍一张快照 | [守护](GUARDIAN.md) |
| `guardian list` | 否 | 列出本机的快照和隔离区 | [守护](GUARDIAN.md) |
| `guardian restore` | **是** | 把一张经过校验的快照写回（不加 `--confirm` 即为预览） | [守护](GUARDIAN.md#还原一张快照) |
| `guardian accept` | 否 | 在确实发生减少之后，把当前状态作为新基准 | [守护](GUARDIAN.md#接受新的基准) |
| `guardian scheduler` | 否 | 已废弃：请用 `automation apply` | [配置](CONFIGURATION.md#自动化) |
| `automation status` / `run` | 否 | 显示计划任务，或立即执行它的安全作业 | [配置](CONFIGURATION.md#自动化) |
| `automation apply` / `remove` | 否 | 让系统任务与 `[scheduler]`、`[state_backup]` 和 `[handoff]` 一致，或删除它们；`--replace-other-config` 接管另一个配置安装的任务 | [配置](CONFIGURATION.md#自动化) |
| `state-backup create` | **是** | 制作一个经过校验的 `.codex` 副本；`--wait` 会等待 Codex 关闭 | [配置](CONFIGURATION.md#codex-副本) |
| `state-backup list` | 否 | 列出 `[state_backup] root_dir` 中的副本 | [配置](CONFIGURATION.md#codex-副本) |
| `backups list` | 否 | 同步或恢复前做的备份快照；名称即 `restore --from` 的参数 | [恢复](RECOVERY.md#还原一份备份) |
| `summary` | 否 | “主页”显示的内容；`--recount` 立即重新统计对话 | [见下](#窗口与控制台) |
| `handoff status` | 否 | 哪台电脑在工作、各自交接了什么、什么已到达本机 | [同步](SYNC.md#在电脑之间交接工作) |
| `handoff sync` | **是** | 载入其他电脑交接的内容，再交接本机；冲突由 `conflict.policy` 裁决（单次运行可用 `--conflict-policy`） | [同步](SYNC.md#在电脑之间交接工作) |
| `handoff watch` | **是** | 登录任务运行的监视器：启动时载入，Codex 关闭时交接 | [同步](SYNC.md#在电脑之间交接工作) |
| `sessions scan` | 否 | 对两侧的每个会话分支分类 | [会话](SESSIONS.md) |
| `sessions resolve` | 否 | 为一处分叉记录一个决定 | [会话](SESSIONS.md#分叉) |
| `sessions apply` | **是** | 按一份已确认的计划整体传输分支 | [会话](SESSIONS.md#执行计划) |
| `sessions index` | 否 | 报告两边的 `session_index.jsonl` 各有什么 | [会话](SESSIONS.md#会话索引) |
| `sessions scope` | 否 | 显示为一对机器保存的工作集 | [会话](SESSIONS.md) |
| `sessions archive` | **是** | 归档搬移后文件已换位置的对话；加 `--confirm-plan` 时让 Codex 的列表指向新文件 | [会话](SESSIONS.md#写入-codex) |
| `sessions names` | **是** | 其他机器显示的聊天名称；加 `--confirm-plan` 时给本机没有名称的聊天设置名称 | [会话](SESSIONS.md#写入-codex) |
| `sessions catalogue` | **是** | 列出 Codex 不显示的聊天文件；加 `--confirm-plan` 时请 Codex 重建聊天列表 | [会话](SESSIONS.md#写入-codex) |
| `codex check` | 否 | Codex 为什么可能无法启动或不显示聊天；只读取 | [恢复](RECOVERY.md#codex-无法启动时) |
| `codex repair` | **是** | 预览，或加 `--confirm-plan` 执行 `codex check` 给出的修复 | [恢复](RECOVERY.md#codex-无法启动时) |
| `codex processes` | 否 | 进程检查看到了哪些 Codex 进程，按进程号和规则列出；不需要配置，不打印路径，不写入任何内容 | [平台](README.md#平台) |
| `shortcut install` / `remove` / `status` | 否 | Linux：把窗口加入当前用户的应用程序菜单（适用于 pipx、虚拟环境、AppImage 或 `tar.gz`）；不需要配置，只写入 `~/.local/share` | [安装](README.md#在-linux-上) |
| `chats list` / `chats tree` | 否 | 查找对话，看每个对话属于哪个项目 | [项目](PROJECTS.md#对话) |
| `chats move` | **是** | 把选定的对话放到一个项目下 | [项目](PROJECTS.md#把对话移到某个项目) |
| `projects sync` | **是** | 把其他电脑的项目列表合并到本机，再发布本机的列表（不带 `--confirm-plan` 时只是预览） | [项目](PROJECTS.md#机器之间的项目) |
| `projects import` | **是** | 确认导入 SQLite 项目和聊天分配。使用 `--dry-run` 预览。 | [导入项目](PROJECTS.md#从-sqlite-注册表导入项目) |
| `projects files` | 否 | 本机的项目文件夹是否包含其他机器上次的内容 | [项目](PROJECTS.md#项目文件夹) |
| `projects places` | 否 | 其他机器的每个项目在本机的位置，以及本机已得到的回答 | [项目](PROJECTS.md#在另一种操作系统上) |
| `projects removed` | 仅共享文件夹 | 在本机 Codex 中移除的项目（等待答复）以及在其他机器上有意移除的项目；`--everywhere` 或 `--bring-back` 答复本机移除的项目 | [项目](PROJECTS.md#在-codex-中移除的项目) |
| `projects place` | 仅共享文件夹 | 说明其他机器的项目在本机的位置（`--path`）、不带到本机（`--skip`）或忘记回答（`--forget`）；对所有方向都有效 | [项目](PROJECTS.md#在另一种操作系统上) |
| `repair-projects scan` | 否 | 构建一份不可变的、带哈希的修复计划 | [项目](PROJECTS.md#换机之后的修复) |
| `repair-projects apply` | **是** | 按标识执行某一份确切的计划 | [项目](PROJECTS.md#换机之后的修复) |
| `project-move scan` | 否 | 为项目计算哈希，并规划复制到新文件夹 | [项目](PROJECTS.md#搬移项目的文件) |
| `project-move apply` | **是** | 复制、校验，然后让 Codex 指向新文件夹 | [项目](PROJECTS.md#搬移项目的文件) |
| `history` | 否 | 根据日志列出过去的各类写操作（或某一类） | [同步](SYNC.md#历史) |
| `recover list` | 否 | 列出未关闭的写操作日志以及各自怎样收尾（`--all`、`--json`） | [恢复](RECOVERY.md#被中断的写操作) |
| `recover inspect` | 否 | 无副作用地读取一条写操作日志 | [恢复](RECOVERY.md#被中断的写操作) |
| `recover resume` / `rollback` | **是** | 收尾一个被中断的写操作 | [恢复](RECOVERY.md#被中断的写操作) |

对每条会写入的命令都成立、且不可配置的两条规则：Codex 开着*或状态无法判定*时它拒绝
执行；替换任何东西之前它都会做一份经过校验的备份。

## 上手

把模板写到当前文件夹的 `config.toml`、写到别的路径，或覆盖已有文件：

```powershell
codexsync init-config
codexsync init-config --output D:\codexSync\config.toml
codexsync init-config --output D:\codexSync\config.toml --force
```

也可以直接写出一份已经为本机填好的配置。它会被校验，模板中的每条注释都会保留，
`--machine-id`、`--local-state-dir` 和 `--workspace-root` 必须一起给出
（`--cloud-root` 可选），而且这种模式下永远不会覆盖已有文件：

```powershell
codexsync init-config --output config.toml --machine-id laptop-1 --local-state-dir C:/Users/me/.codex --workspace-root D:/Cloud/codexSync
```

### 打开的是哪个配置

`-c` 指明文件，而指向一个还不存在的路径就是要求在那里创建它。配置可以放在任何
文件夹里，但 Codex 自己的文件夹除外（`.codex`、`CODEX_HOME` 或 `paths.local_state_dir`）：
Codex 在那里保存它自己的 `config.toml`，所以该文件夹里的文件在读取之前就会以退出码 4
被拒绝，搜索也从不选中它。不带 `-c` 时，搜索顺序与窗口一致：窗口上次打开的配置，然后是当前目录下
的 `config.toml`，再然后是可执行文件旁边，最后是标准位置 —— 下文所述指针文件旁边的
`config.toml`（Windows 上为 `%LOCALAPPDATA%\CodexSync\config.toml`，macOS 上为
`~/Library/Application Support/CodexSync/config.toml`，Linux 上为
`$XDG_CONFIG_HOME/codexsync/config.toml`）。不会有任何东西自行在那里创建配置：窗口用一个
按钮提供这个位置，`init-config` 在把文件写到别处之后会说明它。如果都没有，命令以退出码 4 结束并说明
如何指定 —— 绝不会替你编造一个位置。在当前目录以外找到的文件会被明确说明，这样
命令就不会悄悄地对着一个你没在看的文件工作。

窗口会把打开或创建的配置路径写进一个小的指针文件 —— 只有路径，没有内容：
Windows 上是 `%LOCALAPPDATA%\CodexSync\config-path.txt`，macOS 上是
`~/Library/Application Support/CodexSync/config-path.txt`，Linux 上是
`$XDG_CONFIG_HOME/codexsync/config-path.txt`。这样不带 `-c` 的命令就能找到与窗口
相同的文件。在脚本或计划任务里仍建议显式传 `-c`。

先检查配置，再检查环境：

```powershell
codexsync -c config.toml validate
codexsync -c config.toml doctor
```

`doctor`（以及与它相同的 `preflight`）只读取、不创建任何东西 —— 尤其不会在 `.codex`
里面创建。它首先给出 Codex 的版本，并用一个结论说明 codexSync 是否认识它写入的每一种格式
（`codex_compat`：某一部分格式不认识 —— Codex 用本版本读不了的容器保存的聊天、形式不认识的
聊天列表或项目 —— 会作为警告列出哪些写入被关闭）。然后它会检查配置和各个目录、Codex 是否在运行、全局状态的结构与最近一张可还原的
快照、会话文件与会话索引、SQLite 线程目录、一次同步被允许做什么、同步清单、遗留的
临时文件、Codex 能否启动（`codex_startup`：卡住的聊天列表重建在 `codex repair` 把它设回之前
算作失败）、Codex 能否在每个项目中运行命令（`codex_sandbox`，Windows：沙盒无法保护的 `.codex`、
`.agents` 或 `.git`，并附上收回它的命令——见[恢复](RECOVERY.md#codex-拒绝所有命令时)），以及是否有未完成的写操作仍在阻止一切写入（在 `recover` 关闭它之前算作失败）。

`doctor --report` 以 JSON 打印同一次读取的结果，供提交 issue 使用：codexSync、Python、操作系统、
Codex 和 SQLite 的版本，此构建能否读取 Codex 压缩的 `.jsonl.zst` 聊天，本机有哪些格式和闸门，每项检查的状态（不含详情，详情里有路径）以及各项计数 ——
不含任何名称、路径、标题或聊天 id，可以原样粘贴。退出码与 `doctor` 相同：有检查失败时为 `5`。

## 窗口与控制台

窗口能做的，控制台都能做：窗口只是方便，而脚本和计划任务只有控制台可用。没有独立命令的页面对应如下：

| 窗口 | 控制台 |
|---|---|
| 主页 | `summary`（`--recount` 立即统计对话和项目） |
| 设置 — 任意字段 | `config set 节.键 值`、`config unset 节.键` |
| 设置 — 路径映射 | `config mapping list`、`suggest`、`add`、`remove` |
| 设置 — 同步内容 | `config roots [路径]` |
| 设置 — 历史 | `config history` |
| 备份 | `backups list`，然后 `restore --from 名称` |
| 会话 — 工作集 | `sessions scan --project/--chat --save-scope`；用 `sessions scope` 查看 |
| *始终这样处理* | `config set conflict.policy prefer_newer_mtime`（或其他规则） |
| 恢复 — Codex 状态 | `codex check`，然后 `codex repair --confirm-plan 标识`；重建聊天列表是 `sessions catalogue --confirm-plan 标识` |

`config set` 接受 TOML 值（`true`、`600`、`["sessions", "skills"]`）；文本无需引号。它像“设置”页一样修改文件：注释和其他值保持不变，结果必须通过与加载时相同的检查，期间被改动的文件不会被覆盖，被替换的版本保存到 `config-history/`。窗口不允许修改的，控制台同样拒绝——`safety.*`、`assumptions`、0.1 的终止进程开关以及 `handoff.root_dir`。

```powershell
codexsync -c config.toml config set conflict.policy prefer_local --dry-run
codexsync -c config.toml config mapping add --id laptop --source-machine laptop `
  --target-machine desktop --from C:/Users/me/Projects --to D:/Projects
codexsync -c config.toml backups list
```

## 退出码

| 码 | 含义 |
|---|---|
| `0` | 成功 |
| `1` | 运行时错误 |
| `2` | 发现冲突，需要做决定 |
| `3` | Codex 正在运行（冷前提不满足） |
| `4` | 配置或参数无效 |
| `5` | 安全中止（fail-safe） |

`doctor`/`preflight` 在全部检查通过、或只有警告时返回 `0`，至少有一项失败时返回 `5`。

格式错误的命令行 —— 未知的选项、缺少的参数 —— 返回 `4`，而不是参数解析器通常返回的
`2`：在这里 `2` 表示冲突。带命令运行的 `codexsync-gui.exe` 也一样；
`codexsync-gui.exe --version` 和 `--help` 同样由命令行来回答。

`guardian restore` 和 `chats move` 不带 `--confirm` 时只是预览；它们的 `--dry-run`
只有与 `--confirm` 一起使用时，才会检查真正写入时会检查的一切，包括进程检查。

## 进程安全

- codexSync 从不启动 Codex，也从不强制结束它。设置 `[sync] close_codex = true` 时，同步会请求
  桌面应用退出，只有在进程检查再也看不到它之后才继续；它没有退出时，同步以退出码 `3` 停止，
  什么都不写。旧的「结束进程」开关会以退出码 `4` 被拒绝，对会写入
  的命令而言 `allow_terminate_if_running = true` 同样如此。
- Codex CLI 0.163 及更新版本在 CLI 关闭后仍让其后台服务器继续运行（来自
  `~/.codex/packages/app-server-daemon/` 的 `codex app-server`）。它属于 Codex，所以写入会等待它；
  只剩它在运行时，拒绝信息和 `doctor` 会说明这一点并给出 `codex app-server daemon stop`。
  在 Linux 上，开启 `close_codex` 且没有打开的 CLI 时，同步会用这条命令请求它停止。
- 一次写入要求 Codex 已经连续停止两秒，另加提交前和提交过程中的直接检查。
- 同一个 Codex 文件夹同一时间只能有一条会写入的命令在工作，不论它是哪一种；第二条会以
  退出码 `5` 停下。
- `RUNNING` 和 `UNKNOWN` 都会阻止写入。在 macOS 上，写入一直被阻止，直到
  进程检测器在真实的 Mac 上得到验证（见
  [还没有被验证的部分](README.md#还没有被验证的部分)）。
- 如果目标文件一瞬间被别的进程占用（云客户端、搜索索引器、杀毒软件），原子替换会以
  有上限的退避重试。每次重试之前都会重新做进程检查，而其他任何错误都不会重试
  （[D-011](../dev/DECISIONS.md)，英文）。
- 哪些后台进程算作「Codex 仍在运行」，按操作系统列在
  [`process_detection.background_process_names`](CONFIGURATION.md#process_detection) 中。
- 加上 `-v` 之后，`plan`、`sync` 和 `restore` 会记录被追踪的进程：Codex 及其沙箱是否在
  运行，以及 Codex 之下的子进程（PID、名称、父 PID）。完整命令行永远不会被收集。
