# 快速开始

[English](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/2.1.1/README.md) | 简体中文

## 1. 从 PyPI 安装

使用 Python 3.10 或更新版本，在 Python 虚拟环境中执行：

```bash
python -m pip install --upgrade linkerbot-hand
```

此命令安装已发布的 SDK、`linkerbot-transport` 及 CAN、CAN FD 和 RS485 的 Python 依赖。继续使用 `import linkerbot_hand`。2.x 中，匹配平台的 Transport wheel 已包含 C++ 扩展，无需编译器或单独安装 C++ SDK。

Hand 2.1.1 需要完整的 Transport wheel（>=2.1.1,<3）。通过 pip 升级 Hand 时，已安装的 Transport 2.1.0 会一并升级。请勿混用 2.1.0 和 2.1.1。从本地文件安装时，请使用[配套的 wheel](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/quick-start.md#local-wheels)。

Linux、Windows 的虚拟环境步骤见[快速开始](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/quick-start.md)。需要开发 SDK 时，参阅独立的[源码安装教程](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/source-install.md)。

A30 协议预览和 RS485 自 1.0.1 起支持。

自 1.1.0 起，A30 支持按需读取目标角度。已确认使用 HOP `0.0.4` 的 O30 还支持全关节清错，以及收到清错应答后下发一次目标角度。

1.2.0 支持不同版本 L30。

O6B 使用 `model="O6B"`、`protocol="hop"`，按实际接口选择经典 CAN 或 CAN FD。CAN FD 默认不开启 BRS。`A9 ` 是应答头，不属于产品编号。重开已验证的设备时会重新核对身份；更换手时请新建对象。

## 2. 配置通信接口

以下以 Linux SocketCAN 的经典 CAN、1 Mbps 为例。CAN FD 手请使用[准备通信接口](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/connection/prepare.md)中的 CAN FD 配置。

```bash
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 1000000
sudo ip link set can0 up
```

Windows 的 PCAN、SLCAN，以及两平台的 MiniCANFD 使用独立后端，无需执行上述 SocketCAN 命令。适配器驱动与 MiniCANFD 厂商库需另行准备，见[手动连接](https://github.com/linker-bot/linkerbot-hand-python-sdk/blob/main/docs/zh/src/reference/connection/manual.md)。

2.x 的内置 CAN、CAN FD 和 RS485 自动使用 C++ Transport，无需设置后端开关。先完成设备探测，再打开臂和手。同进程同配置的经典 CAN 共用一个句柄、读线程和写线程。
内置 CAN 和 CAN FD 由 C++ 调度反馈轮询和已入队的控制指令。经典 CAN 上 O30 的五段读写等固定事务可在收到回复后直接发送下一段，无需等待 Python。
触觉轮询由 C++ 逐指收齐经典 CAN 矩阵行，或校验 HOP 传感器选择回显和数据范围。协议允许时，两段之间可先执行待发控制或到期的角度查询。
内置连接的传感器探测、轮询和可选自动重连由 Hand C++ 负责。同一 RS485 线路上配置兼容的设备共用一个事务队列。Python 负责下发新目标和返回结果。
ROS 2 可将原生采集时间映射到 ROS 时钟，轮询和超时仍由 C++ 按单调时钟执行，暂停仿真时间不会暂停 SDK 超时。
用户注入的协议后端、自定义调度时钟、自定义传输和已打开的串口保留原有调度和所有权。自动重连默认关闭；开启后，重连会先核对身份再恢复轮询，不会重发旧目标。

探测设备或调用 `set_can_id()` 前，请确认 HOP 请求 ID 与总线上其他设备的 ID 不冲突，例如避开右侧 P7 使用的标准帧 ID `0x33` 至 `0x39`。
手的 `open()` 只检查本进程内同一通道已打开的原生会话，发现发送 ID 冲突时会在握手发帧前抛出 `ValidationError`。

调度要求使用系统单调时钟。机械臂连接期间，手不能重置共享通道。此时手调用 `recover()` 会抛出 `ValidationError` 并保留当前会话。如需重置通道，请先关闭所有机械臂。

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
