# 源码安装教程

需要从源码开发或调试 SDK 时，使用本教程。普通使用直接按[快速开始](./quick-start.md)安装即可。

以下命令使用公开 GitHub 仓库，要求已安装 Python 3.10 或更新版本及 Git。A30 协议预览和 RS485 自 1.0.1 起支持。A30 仍是未经实机验证的协议预览。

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

## 2. 克隆并安装 Hand SDK

在上述目录用 Bash 或 PowerShell 执行以下命令。pip 会自动从 PyPI 安装兼容的 Transport：

```bash
git clone https://github.com/linker-bot/linkerbot-hand-python-sdk.git
python -m pip install -e ./linkerbot-hand-python-sdk
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

如果还需要修改 Transport，可在同一目录中克隆配套源码，以可编辑模式安装两个包：

```bash
git clone https://github.com/linker-bot/linkerbot-transport.git
python -m pip install -e ./linkerbot-transport -e ./linkerbot-hand-python-sdk
python -m pip check
```

适配器驱动与 MiniCANFD 厂商库仍需另行准备。

新克隆默认使用仓库的默认分支。复现某个版本或测试结果时，应先切换到配套的标签或已验证提交，再执行安装命令。开发源码的版本号可能与 PyPI 相同，不能仅凭版本号区分；可记录所用仓库的提交：

```bash
git -C linkerbot-hand-python-sdk rev-parse HEAD
git -C linkerbot-transport rev-parse HEAD  # 仅在已克隆 Transport 时执行
```

适配器配置见[准备通信接口](./connection/prepare.md)、[手动连接](./connection/manual.md)及 [RS485 连接](./connection/rs485.md)。随后按[读取首组角度值](./quick-start.md#first-read)验证连接。

## 3. 更新已有源码安装

激活原来的环境，先停止使用该环境的程序。在源码目录的上一级更新当前分支：

```bash
git -C linkerbot-hand-python-sdk pull --ff-only
python -m pip install -e ./linkerbot-hand-python-sdk
python -m pip check
```

若 Transport 也是可编辑安装，则改用以下命令更新两个仓库：

```bash
git -C linkerbot-transport pull --ff-only
git -C linkerbot-hand-python-sdk pull --ff-only
python -m pip install -e ./linkerbot-transport -e ./linkerbot-hand-python-sdk
python -m pip check
```

遇到本地修改、分离 HEAD 或分支分歧时，先处理仓库状态。固定标签的安装应选择并切换至下一个配套发布版本，而不是直接拉取。依赖变化后重新安装，最后重启使用 SDK 的程序。

旧仓库可保留原目录名，将上述路径替换为实际目录即可。若 `origin` 仍使用旧仓库地址，先更新：

```bash
git -C linkerbot-transport remote set-url origin https://github.com/linker-bot/linkerbot-transport.git
git -C linkerbot-hand-python-sdk remote set-url origin https://github.com/linker-bot/linkerbot-hand-python-sdk.git
```

## 切回 PyPI 安装

在已激活的环境中从 PyPI 重新安装 SDK 及其依赖，替换可编辑安装。即使版本号相同也会重新安装：

```bash
python -m pip install --upgrade --force-reinstall linkerbot-hand
python -m pip check
```

已发布包可能不包含当前使用的源码功能，切换前应检查发行说明，切换后重启程序。接口迁移说明仍保留在[更新 SDK](./sdk-update.md)中。
