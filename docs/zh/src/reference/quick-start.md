# 快速开始

从 [PyPI](https://pypi.org/project/linkerbot-hand/) 安装已发布的 SDK，准备通信接口后读取首组原始角度。要求 Python 3.10 或更新版本，无需 Git 或仓库访问权限。

## 1. 在虚拟环境中安装

### Linux

先确认 `python3 --version` 为 3.10 或更新版本，再执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --upgrade linkerbot-hand
```

### Windows PowerShell

先确认 `py -3 --version` 为 3.10 或更新版本，再执行：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install --upgrade linkerbot-hand
```

若 PowerShell 阻止激活脚本，可将 `python -m pip` 替换为 `.\.venv\Scripts\python.exe -m pip`，并用同一解释器运行程序。

自 1.1.0 起，`linkerbot-hand` 默认安装兼容的 `linkerbot-transport` 及 CAN、CAN FD 和 RS485 的 Python 依赖。代码中的导入名为 `linkerbot_hand`。安装 2.x 时，匹配平台的 Transport wheel 已包含原生扩展，无需编译器或 C++ 源码。

检查安装结果：

```bash
python -m pip show linkerbot-hand linkerbot-transport
python -m pip check
```

A30 协议预览和 RS485 自 1.0.1 起支持。需要修改 SDK 源码时，参阅单独的[源码安装教程](./source-install.md)。

<a id="local-wheels"></a>

### 使用本地 wheel 安装 2.0.0（可选）

在新建的虚拟环境中用以下命令代替上面的 PyPI 安装命令。将配套的 Hand wheel 和完整的 Transport wheel 放在 `./wheels` 下；Transport wheel 必须匹配 Python 版本、操作系统和 CPU 架构。

```bash
python -m pip install --find-links ./wheels --only-binary=linkerbot-transport "linkerbot-hand==2.0.0" "linkerbot-transport==2.0.0"
python -m pip check
python -c "from linkerbot_hand import HandDevice, discover_hands; from linkerbot_transport._native import hand_classic, hand_fd, hand_modbus, hand_schedule"
```

## 2. 准备通信接口

以下以 Linux SocketCAN 的经典 CAN、1 Mbps 为例：

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

CAN FD 手请使用 CAN FD 配置，波特率需与设备一致。Windows 的 PCAN、SLCAN，以及两平台的 MiniCANFD 无需执行上述 SocketCAN 命令。适配器驱动与 MiniCANFD 厂商库需在 Python 包之外另行准备。

适配器要求见[准备通信接口](./connection/prepare.md)和[手动连接](./connection/manual.md)；发现范围与参数见[自动连接](./connection/automatic.md)。

<a id="first-read"></a>

## 3. 读取首组角度值

只连接一只灵巧手，使用虚拟环境中的 Python 运行：

```python
from linkerbot_hand import discover_hands

# 此示例要求只连接一只手。
hand = discover_hands().require_one().create_hand_device()
try:
    hand.open()
    print(hand.get_angles(timeout=1.0).raw)
finally:
    hand.close()
```

此示例只读取 raw 角度，不发送运动目标。多手连接时，按[自动连接](./connection/automatic.md)选择对应设备。

后续升级见[更新 SDK](./sdk-update.md)。

[返回总览](./README.md#连接设备)
