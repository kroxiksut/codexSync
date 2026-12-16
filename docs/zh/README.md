# codexSync 文档

[English](../en/README.md) · [Русский](../ru/README.md) · **中文**

[← 项目主页](../../README.zh.md)

| 页面 | 内容 |
|---|---|
| [窗口](GUI.md) | 全部十三个界面及截图 |
| [命令行](CLI.md) | 每条命令、全局选项、退出码 |
| [配置](CONFIGURATION.md) | 逐节讲解 `config.toml`，以及自动化 |
| [同步](SYNC.md) | `plan` 与 `sync`：比较、冲突、方向、删除 |
| [快照守护](GUARDIAN.md) | 全局状态的快照、隔离区、还原、新的基准 |
| [会话](SESSIONS.md) | 跨机器的会话分支、工作集、镜像、索引 |
| [项目与对话](PROJECTS.md) | 对话归属、换机之后的修复、搬移项目 |
| [备份与恢复](RECOVERY.md) | 备份、还原、被中断的写操作、Codex 无法启动时 |

[![CodexSync 窗口](../screenshots/zh/02-overview.png)](GUI.md)

*覆盖在与命令行相同内核之上的窗口 —— [每个界面及截图](GUI.md)。*

## 为什么需要它

开发者想换一台机器继续用 Codex 工作，又不想丢掉它的本地状态：项目、每个对话属于
哪个项目，以及每个会话的历史。Codex 把这些都放在本地目录（`.codex`）里，而单靠一个
云文件夹无法安全地搬运它们 —— 在 Codex 正在写入时被复制的文件，或者在两台机器上都
增长过的历史，都会毫无报错地丢失。

## 它是怎么工作的

1. **Codex 在运行吗？** *无法判定* 的答案一律算作正在运行：任何改变状态的动作都不靠
   乐观假设。
2. **读取永远被允许。** `doctor`、`plan`、各种 `scan`、`chats` 和守护，无论 Codex
   是否开着都能运行。在 Codex 开着时得到的结果会被标记为 `volatile`，任何写入都不会
   重用它。
3. **写入只在 Codex 关闭时进行，而且永远是同一套流程：** 谁也抢不走的锁、可靠的事务
   日志、对将被替换的一切所做的、经过校验的备份、提交前紧接着的最后一次进程检查、
   同一磁盘卷上的暂存、一次原子替换，然后写下 `COMMITTED`。
4. **任何含糊之处都会停下来**，而不是去猜，并给出说明这是哪一类停止的
   [退出码](CLI.md#退出码)。

## 安装

内核和命令行没有任何依赖。窗口是可选的附加部分。使用 `--pre` 安装 0.2 alpha，用 `--upgrade` 更新已安装的版本。

```powershell
python -m pip install --upgrade --pre "codexsync[gui]"    # 命令行加窗口（PySide6）
python -m pip install --upgrade --pre codexsync           # 只装命令行
```

如需稳定版 0.1 的命令行工具，请运行 `python -m pip install --upgrade "codexsync<0.2"`。

在 Windows 上也可以直接从
[Releases](https://github.com/kroxiksut/codexSync/releases) 下载构建好的版本，
它们都不需要安装 Python：

| 构建 | Windows |
|---|---|
| `codexsync-gui-<tag>-windows-amd64.zip`、`…-arm64.zip` —— 窗口，同时也能运行所有命令 | x64、ARM64 |
| `codexsync-<tag>-windows-amd64.zip`、`…-arm64.zip` —— 只有命令行，不含 Qt | x64、ARM64 |

没有 32 位版本：Codex 本身只为 x64 和 ARM64 发布。

**使用 Node.js**，在 Windows 或 Linux（x64 和 ARM64）上，可以通过 npm
获得同样的构建，安装方式与 Codex CLI 相同：

```sh
npm install -g @kroxut/codexsync      # 两个程序 codexsync 和 codexsync-gui；同一命令用于更新
npm uninstall -g @kroxut/codexsync    # 卸载
```

请全局安装，而不要通过 `npx` 运行：计划任务记录的是程序的安装位置，而 `npx`
把它放在会被清理的缓存里。在 Windows 上无法替换正在运行的程序，所以更新前请关闭窗口，
并停止正在运行的交接监视器。npm 上没有 macOS 版本。

从源码安装，用于开发或尚未发布的改动：

```powershell
git clone https://github.com/kroxiksut/codexSync
cd codexSync
pip install -e ".[gui]"
```

### 从源码构建 Windows 程序

在仓库根目录运行以下命令。生成的 `dist\codexsync-gui.exe` 可替换 `Program Files\CodexSync` 中现有的程序。替换前关闭 CodexSync，配置路径保持不变。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[gui,zstd]' pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller --clean --noconfirm codexsync-gui.spec
```

### 在 Linux 上

下面每种方式都可行，没有「首选」——按机器情况选择。有 root 和 `apt` 或 `dnf`，用软件包；
没有 root，用 AppImage 或 `tar.gz`；有 Python 3.11 或更新版本，用 `pipx` 或虚拟环境。
软件包、AppImage 和 `tar.gz` 发布在[版本页面](https://github.com/kroxiksut/codexSync/releases)，
支持 x64（glibc 2.35 或更新：Ubuntu 22.04、Debian 12、Fedora 36 及更新版本）和
ARM64（glibc 2.39 或更新：Ubuntu 24.04、Debian 13 及更新版本）。每种都包含
`codexsync` 和 `codexsync-gui` 两个程序。
文件名由发布标签和处理器组成，例如 `codexsync-v0.2.0-alpha.2-linux-amd64.deb`（ARM64 为
`arm64`）；下面的 `<标签>` 表示发布标签。

**.deb 软件包**（Ubuntu、Debian 及其衍生版）安装到 `/opt/codexsync`，两个命令都在
`PATH` 上，并添加菜单项：

```sh
sudo apt install ./codexsync-<标签>-linux-amd64.deb   # 安装；用更新的文件执行同一命令即为更新
sudo apt remove codexsync                             # 删除
```

**.rpm 软件包**（Fedora 及其衍生版），方式相同：

```sh
sudo dnf install ./codexsync-<标签>-linux-amd64.rpm   # 安装；用更新的文件执行同一命令即为更新
sudo dnf remove codexsync                             # 删除
```

**AppImage** 是一个可以放在任何地方的文件；不带命令时是窗口，带命令时是命令行：

```sh
chmod +x codexsync-<标签>-linux-amd64.AppImage
./codexsync-<标签>-linux-amd64.AppImage                          # 窗口
./codexsync-<标签>-linux-amd64.AppImage -c config.toml doctor    # 命令行
```

更新时，把新文件以相同的名称放到相同的路径（计划任务指向的就是这个文件）；删除时，删掉它即可。
它不需要 `libfuse2`；完全没有 FUSE 时，加上 `--appimage-extract-and-run`。

**tar.gz** 是同一个文件夹，可放在任何你能写入的位置。请解压到一个单独的文件夹，这样更新后
计划任务所指向的路径保持不变：

```sh
mkdir -p ~/.local/opt/codexsync
tar -xzf codexsync-<标签>-linux-amd64.tar.gz -C ~/.local/opt/codexsync --strip-components=1   # 安装
rm -rf ~/.local/opt/codexsync/* && tar -xzf <更新的文件> -C ~/.local/opt/codexsync --strip-components=1   # 更新
rm -rf ~/.local/opt/codexsync                                                                  # 删除
```

程序是 `~/.local/opt/codexsync/codexsync` 和 `codexsync-gui`。要按名称调用，请在
`~/.local/bin` 中建立链接
（`ln -s ~/.local/opt/codexsync/codexsync ~/.local/opt/codexsync/codexsync-gui ~/.local/bin/`）。

**pipx** 会自己创建并管理虚拟环境（`sudo apt install pipx` 或 `sudo dnf install pipx`，然后
`pipx ensurepath`）：

```sh
pipx install --pip-args="--pre" "codexsync[gui]"   # 窗口和命令行；不带 [gui] 则只有命令行
pipx upgrade --pip-args="--pre" codexsync           # 更新
pipx uninstall codexsync        # 卸载
```

**手动创建虚拟环境**——系统自带的 Python 不允许直接 `pip install`（PEP 668）；在 Ubuntu 和
Debian 上请先 `sudo apt install python3-venv`：

```sh
python3 -m venv ~/.venvs/codexsync
~/.venvs/codexsync/bin/pip install --pre "codexsync[gui]"            # 安装
~/.venvs/codexsync/bin/pip install --upgrade --pre "codexsync[gui]"  # 更新
rm -rf ~/.venvs/codexsync                                      # 卸载
```

把 `~/.venvs/codexsync/bin` 加入 `PATH`，或按这个路径调用命令。

**应用程序菜单。** `.deb` 或 `.rpm` 软件包会把 CodexSync 加入菜单；pipx、虚拟环境、AppImage
和 `tar.gz` 不会。对于这些方式，`codexsync shortcut install`（或窗口中的「关于 → 应用程序菜单」）
会在 `~/.local/share` 中写入一个菜单项和图标，启动的正是你运行该命令的那个程序——AppImage 文件、
解压后的文件夹或虚拟环境。移动该程序后请再运行一次；`codexsync shortcut status` 显示菜单项启动
的是什么，`codexsync shortcut remove` 只删除它写入的两个文件。已安装软件包时，它不写入任何内容。

**卸载 codexSync 之前**，先移除它的计划任务——`codexsync -c config.toml automation remove`
（或窗口中的「自动化」），如果创建过菜单项，也一并移除（`codexsync shortcut remove`）：卸载程序不会动你的任务、配置、工作文件夹或 `.codex`，留下的任务会
一直尝试启动已经不存在的程序。配置和工作文件夹会留在原处，供以后再次安装使用。

## 首次运行

**窗口：**

```powershell
codexsync-gui
```

「首次运行」页面会创建 `config.toml`：机器名称、本地 `.codex`，以及同步的工作
目录。全部界面见[窗口](GUI.md)。

**命令行：**

```powershell
codexsync init-config --output config.toml --machine-id desktop --local-state-dir C:/Users/me/.codex --workspace-root D:/Cloud/codexSync
codexsync -c config.toml doctor           # 只读诊断
codexsync -c config.toml sync --dry-run   # 一次同步会做什么，不写入任何内容
codexsync -c config.toml sync --apply     # Codex 必须已关闭
```

每条命令及其选项见[命令行](CLI.md)；`init-config` 写出的文件在[配置](CONFIGURATION.md)
里逐节解释。

## 设计原则

- **先备份，出错就关闭。** 不确定性永远不会被乐观地解释掉。
- **一个权威，一套流程。** 有且只有一个地方决定状态是否可以改变，有且只有一条路径
  执行这个改变。
- **说明原因，不要猜。** 无法归类的分支、同时匹配两个候选项的项目、谁都没有观察过的
  运行时行为 —— 每一种都以代码报告出来，而不是近似处理。
- **先出计划，再按标识确认。** 每条会写入的命令都先给出计划或试运行，并且只执行你
  原样报回的那个计划标识。其间只要有任何变动，标识就不再匹配，也就什么都不会写入。
- **写入边界。** 同步使用本地文件。SQLite 导入需要确认和经过验证的备份。[导入项目](PROJECTS.md#从-sqlite-注册表导入项目)
- 内核与命令行**零运行时依赖**。

## 交接流程

codexSync 假定机器之间有严格的先后顺序：

1. 在机器 A 上关闭 Codex。
2. 等待云客户端把机器 A 的改动完整上传完毕。
3. 在机器 B 上运行 codexSync。
4. 同步结束之后，才在机器 B 上启动 Codex。
5. 在机器 B 上重新登录 Codex。

认证令牌永远不会被搬运。codexSync 有意不检查云服务商的同步状态、云客户端进程，
以及云文件夹的剩余空间：这些由用户负责。

## 它不做什么

- 不使用 Codex API，不拦截网络流量，也不修改 Codex 本身。
- 不提取令牌：交接之后请重新登录 Codex。
- 从不强制结束 Codex。设置 `[sync] close_codex = true` 时，同步会以正常方式请求桌面应用退出，
  并且只在进程检查确认它已停止之后才写入；它没有退出时，什么都不写。
- Codex 关闭后，常规操作可以更新重建状态、缺失的聊天名称和归档位置。确认 SQLite 导入后可以添加项目并分配尚未归属的聊天。新的聊天记录由 Codex 自行创建。[导入项目](PROJECTS.md#从-sqlite-注册表导入项目)
- 没有实时同步：同一时间只有一台机器在工作。
- 不检查云客户端，也不检查云文件夹的剩余空间。

## 平台

- **Windows** 是经过实测的平台。
- **macOS**（Apple Silicon）在代码和 CI 中受支持。macOS 的进程检测器已经
  写好，并针对记录下来的 `ps` 输出做过测试，但在还没有在 Mac 上对着真实运行的 Codex 跑过之前，
  该平台会把自己报告为不受支持：进程状态读作「无法判定」，因而每条会写入的命令都会
  拒绝执行。`codexsync codex processes` 会显示检查在那里看到了什么——按进程号和规则列出的
  匹配项，不含路径——以及如果信任它会读到什么；正是这样的报告能验证它
  （[如果你有 Mac](../../README.zh.md#如果你有-mac)）。
- **Linux** 处于实验阶段，正如 Codex 自己的 Linux 桌面应用（自 2026 年 8 月起）仍是预览版。
  codexSync 可以从 PyPI 安装，代码和 CI 都能在 Linux 上运行。进程检测器已经在 Ubuntu 26.04
  上对着真实运行的 Codex 观察过（桌面应用 26.1002，2026-10-09），所以会写入的命令已开放；
  Linux 与另一台机器之间的完整交接还没有试过。Codex 在对话中启动的命令可能比应用本身活得更久，
  在它结束之前，Codex 都被视为正在运行。
- **最低版本：** Windows 10（1809）或更新版本；通过 pip 安装需要 Python 3.11 或更新版本；
  在 macOS 上使用窗口需要 macOS 13 或更新版本（当前 PySide6 支持的范围）。Python 3.14 及更新版本
  能读取 Codex 压缩保存的聊天（`.jsonl.zst`）；更旧的版本会让它们保持阻止状态
  （[会话](SESSIONS.md#当-codex-压缩自己的聊天)）。发布的程序用 3.14 构建。
- CI 在 `windows-latest` 和 `macos-latest` 上用 Python 3.11、3.12、3.13 和 3.14 跑测试，
  并在 `ubuntu-latest` 上作为实验性任务运行：它失败不会让整个运行失败。

## 还没有被验证的部分

Codex 运行时的某些行为无法从它的文件中推知，只能观察。在一次针对可丢弃状态的受控
实验把它记录下来之前，codexSync 会报告这种情况，而不是去猜：

| 什么 | 如何表现 | 实验 |
|---|---|---|
| Codex 期望本机从未有过的会话放在哪里的通用规则。在弄清之前，本机已有的对话会覆盖写入它自己的文件，新对话则按它在另一台机器上的路径写入（`[semantic] new_chats = "same_path"`，默认值） | 新对话按这一条规则写入，`doctor` 会统计 Codex 尚未列出的对话（`session_visibility`）；设为 `new_chats = "keep_in_cloud"` 时它们留在云端副本中（`BLOCKED_UNPROVEN_LAYOUT`） | [session-layout-adapter](../dev/experiments/session-layout-adapter.md) |
| 改写 `session_index.jsonl` | `UNPROVEN_CONSUMER_CONTRACT` | [session-index-contract](../dev/experiments/session-index-contract.md) |
| 在 macOS 上检测 Codex（Linux 已观察） | 平台不受支持，写入被拒绝 | [process-detector-macos](../dev/experiments/process-detector-macos.md) |
| 存放在 `state_*.sqlite` 里的项目 | 搬移项目只改写 JSON；删除或合并项目根本不提供 | [project-registry-contract](../dev/experiments/project-registry-contract.md) |

最后一条，`doctor` 每次运行都会报告。

（开发者文档 `docs/dev/` 只有英文版。）
