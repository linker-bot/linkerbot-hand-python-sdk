# 源码安装教程

需要从源码开发或调试 SDK 时，使用本教程。普通使用直接按[快速开始](./quick-start.md)安装即可。

请准备 Python 3.10 或更新版本、Git 和配套开发源码。

## 1. 创建虚拟环境

选择一个空工作目录存放源码和虚拟环境，在该目录执行对应平台的命令。

Linux：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

若激活脚本被阻止，后续命令中的 `python` 可替换为 `.\.venv\Scripts\python.exe`。

## 2. 安装 Hand 开发环境

仅修改 Python 代码时，使用 `linkerbot-hand-python-sdk` 2.1.1 的源码，并将与 Python 版本、操作系统和 CPU 架构匹配的完整 `linkerbot-transport` wheel 放入 `./wheels`。不能沿用低于 2.1.1 的 Transport。在源码目录的上一级用 Bash 或 PowerShell 执行：

```bash
python -m pip install --find-links ./wheels --only-binary=linkerbot-transport "linkerbot-transport==2.1.1" -e ./linkerbot-hand-python-sdk
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

**仅在修改原生代码时**，按配套 Transport 仓库的源码构建说明准备环境。Python 和 C++ 各仓库应使用相互匹配的已验证提交。需准备 C++17 编译器、Python 开发头文件、Eigen3 和配套的 Transport、Hand、Arm C++ 源码。准备好后，用以下命令**替代**上面的 wheel 安装：

```bash
python -m pip install -e "./linkerbot-transport[all]" -e ./linkerbot-hand-python-sdk
python -m pip check
```

本地候选包请使用同一批配套构建，即使版本号相同，原生接口也可能不同。
内置运行时会在申请通道前检查兼容性。如果 `open()` 提示 Transport wheel 不匹配，
请在新环境中安装配套的 Hand 与 Transport。

无需连接设备即可检查 Python 导入与手部原生模块：

```bash
python -c "from linkerbot_hand import HandDevice, discover_hands; from linkerbot_transport._native import HandRuntime, hand_can_generation, hand_classic, hand_fd, hand_modbus, hand_schedule; assert hand_can_generation and callable(HandRuntime.close_until)"
```

适配器驱动与 MiniCANFD 厂商库仍需另行准备。配置见[准备通信接口](./connection/prepare.md)、[手动连接](./connection/manual.md)及 [RS485 连接](./connection/rs485.md)，随后按[读取首组角度值](./quick-start.md#first-read)验证连接。

## 3. 更新已有源码安装

停止使用该环境的程序，激活原来的环境。在源码目录的上一级执行：

```bash
git -C linkerbot-hand-python-sdk pull --ff-only
```

固定版本的安装应切换到配套提交。若有本地修改或分支分歧，先处理仓库状态。依赖变动后，重新执行第 2 步对应的安装命令。若修改了原生源码，需同步更新配套仓库并重新构建 Transport 扩展；可编辑安装不会在导入时自动编译 C++。更新后重启程序。

## 切回 PyPI 安装

在新虚拟环境中按[快速开始](./quick-start.md)安装正式版，避免在同一环境混用开发版 Transport 和正式版 SDK。接口迁移说明见[更新 SDK](./sdk-update.md)。
