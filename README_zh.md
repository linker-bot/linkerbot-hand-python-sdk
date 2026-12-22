# 快速开始

[English](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/1.2.0/README.md) | 简体中文

## 1. 从 PyPI 安装

使用 Python 3.10 或更新版本，在 Python 虚拟环境中执行：

```bash
python -m pip install --upgrade linkerbot-hand
```

自 1.1.0 起，这一条命令会自动安装 `linkerbot-transport` 及 CAN、CAN FD 和 RS485 的 Python 依赖。代码中使用 `import linkerbot_hand` 导入。

Linux、Windows 的虚拟环境步骤见[快速开始](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/quick-start.md)。需要开发 SDK 时，参阅独立的[源码安装教程](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/source-install.md)。

A30 协议预览和 RS485 自 1.0.1 起支持。

自 1.1.0 起，A30 支持按需读取目标角度。已确认使用 HOP `0.0.4` 的 O30 还支持全关节清错，以及收到清错应答后下发一次目标角度。

1.2.0 支持不同版本 L30。

## 2. 配置通信接口

以下以 Linux SocketCAN 的经典 CAN、1 Mbps 为例。CAN FD 手请使用[准备通信接口](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/connection/prepare.md)中的 CAN FD 配置。

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

Windows 的 PCAN、SLCAN，以及两平台的 MiniCANFD 使用独立后端，无需执行上述 SocketCAN 命令。适配器驱动与 MiniCANFD 厂商库需另行准备，见[手动连接](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/connection/manual.md)。

<a id="first-read"></a>

## 3. 读取首组角度值

确认当前仅连接一只灵巧手后，运行：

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

[完整使用手册](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/README.md)：连接配置和逐型号功能示例。[更新 SDK](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/sdk-update.md)：升级已安装的版本。

## 贡献与许可证

欢迎用中文或英文参与贡献，请遵循[Linkerbot 贡献指南](https://github.com/linker-bot/.github/blob/main/CONTRIBUTING.md)。
安全问题请按[组织安全策略](https://github.com/linker-bot/.github/blob/main/SECURITY.md)私下报告。

本项目采用 [MIT 许可证](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/LICENSE)。
