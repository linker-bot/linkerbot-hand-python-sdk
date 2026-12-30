# linkerbot-hand 使用手册

`linkerbot-hand` 是用于连接和控制 LinkerHand 系列灵巧手的 Python SDK。支持型号有：L6、O6、O6B、L20Lite、L20、L30 和 O30；另提供 A30 协议预览支持。

> [!TIP]
> 首次使用时，请完整阅读使用手册

## 快速开始

[快速开始](./quick-start.md)：从 PyPI 安装 SDK，并快速读取设备角度。

A30 协议预览和 RS485 自 1.0.1 起支持。需要开发 SDK 时，参阅独立的[源码安装教程](./source-install.md)。

## 连接设备

请根据适配器型号[准备通信接口](./connection/prepare.md)，再选择手动或自动连接：

- [手动连接](./connection/manual.md)：根据适配器选择示例，填写连接参数。
- [自动连接](./connection/automatic.md)：由 SDK 识别设备，连接单台或多台设备。

<a id="models"></a>

## 设备功能

| 型号 | 功能 |
| --- | --- |
| [L6](./tutorials/l6.md) | 身份识别、角度控制、速度控制、力矩控制、传感器数据读取 |
| [O6](./tutorials/o6.md) | 身份识别、角度控制、速度控制、加速度设置、传感器数据读取 |
| [O6B](./tutorials/o6.md#o6b) | 仅 HOP，支持经典 CAN 和 CAN FD，复用 O6 的六轴与触觉协议 |
| [L20Lite](./tutorials/l20lite.md) | 身份识别、角度控制、速度控制、加速度设置、传感器数据读取 |
| [L20](./tutorials/l20.md) | 身份识别、角度控制、速度控制、传感器数据读取 |
| [L30](./tutorials/l30.md) | 身份识别、角度控制、速度控制、传感器数据读取、使能与失能、设备标定 |
| [O30](./tutorials/o30.md) | 身份识别、角度控制、速度控制、电流限制、传感器数据读取 |
| [A30（协议预览）](./tutorials/a30.md) | HOP 经典 CAN / CAN FD、21 关节原始读写、限制值与描述符触觉；已在 CAN FD 右手上验证识别与读取 |

## 关节受力停止参数

各型号使用相同的参数名称和 Python 接口。可用参数、通道数和取值范围以具体型号和通信协议为准。

| 参数 | 查询 | 设置 |
| --- | --- | --- |
| 关节受力停止阈值 | `get_stall_thresholds(timeout)` | `set_stall_thresholds(values)` |
| 关节受力停止时间 | `get_stall_detection_times(timeout)` | `set_stall_detection_times(values)` |
| 关节受力停止电流 | `get_stall_hold_currents(timeout)` | `set_stall_hold_currents(values)` |

L20Lite 的查询返回最近一次完整的设置应答。L6 的 CAN 和 RS485 版本均支持读写关节受力停止电流。[L6 RS485](./tutorials/l6-rs485.md) 沿用历史方法名 `get_stall_hold_torques(timeout)` 和 `set_stall_hold_torques(values)`，读写的是同一项参数。

## 补充说明

- [故障排查](./troubleshooting/README.md)：排查安装、连接、读取和控制问题。
- [更新 SDK](./sdk-update.md)：更新已安装的 SDK。

## 传感器信息与触觉数值

已连接的 `hand` 可以独立读取低频传感器信息：

```python
from dataclasses import asdict
import json

information = hand.get_sensor_info(timeout=1.0)
print(
    json.dumps(
        {name: asdict(info) for name, info in information.items()}, ensure_ascii=False
    )
)
for name, info in information.items():
    print(name, info.sensor_type, info.layout, info.fields)
force = hand.get_force(timeout=1.0)  # 沿用原来的调用与原始数值，不重复查询信息
```

字典键是传感器槽位名称，值 `SensorInfo` 包含 `sensor_type`、`layout`、`fields`、`units`，其中 `units` 与 `fields` 一一对应。未知型号或布局是 `None`；`NO_SENSOR` 表示设备明确报告无传感器。布局是静态 0/1 矩阵，1 表示存在触点，不表示当前有力、在线或有效。规则点阵全为 1，元触 TSSP_YC 已验证的 19 点按行扫描 1 的顺序对应 packed 数值；get_force 不补零、不改序。无法确认几何时 layout=None，不按触点数猜形状。

所有型号的 `fns` 都来自设备回传，SDK 不会从 `fn` 点阵计算。设备不提供 `fns` 时不暴露该字段；`get_normal_force_resultant()` 要求设备回传每个指尖的一个 `fns` 值。

HOP 使用 0x31 读取描述符并缓存；经典 L20V10 使用 B0，其他经典型号沿用协议固定布局，无法查询的型号名保持未知。get_sensor_info 不获取触觉数值。先读信息或先 get_force 都复用同一份连接内缓存；重连后重新识别，信息读取失败可重试。L20 未明确的大尺寸触觉分片仍不支持：能读到传感器类型，不冒充已支持其数据或布局。

所有型号的触觉样本均不输出传感器 `online` 或新增 `valid` 标志；`TactileMatrix` 只含名称、行列和原始数值。零值正常保留，缺失字段和协议明确的无效触点沿用已有表示。

## 温度单位与可选格式

`get_temperatures()` 默认只返回 `raw`、`meta` 和已知的 `unit`；`unit` 始终描述 `raw` 的单位。经典 L6、O6、L20Lite、L20、L30 和 HOP [A30](tutorials/a30.md) 的温度单位为 `degree_celsius`（摄氏度），不会重复生成一份摄氏度数组。

```python
sample = hand.get_temperatures(timeout=1.0)
print(sample.raw, sample.unit)  # 原始摄氏温度、degree_celsius

sample = hand.get_temperatures(timeout=1.0, formats=("fahrenheit",))
print(sample.raw, sample.unit)  # 原始值及单位保持不变
print(sample.fahrenheit)  # 同一次设备回复换算的华氏温度
```

`formats` 可包含 `raw`、`fahrenheit`；不请求时不换算，也不把换算值写入内部缓存或后续快照。O30 及 HOP L6/O6/O6B 当前的关节温度物理单位尚未确认，仍保留原来的 `count` 或未知单位；请求华氏度会在发送报文前抛出 `UnsupportedOperationError`，不会猜测单位。本节针对关节温度，触觉传感器的 `get_force("t")` 行为不变。

## 单位字段

数值样本统一提供 `sample.unit`，描述 `raw` 的单位。已有协议元数据中的单位直接复用，未知为 `None`；`to_dict()` 沿用省略 `None` 字段的规则。`count` 表示原始计数，不能当作已换算的电流、角度或力。单位为只读元数据投影，不写入内部原始样本缓存。

触觉 `ForceFieldSample.units[i]` 对应 `raw[i]` 的传感器槽位，序列化时保留；不为每个触点重复附加单位。低频 `SensorInfo.units[j]` 对应 `fields[j]`，两处复用同一份 SDK 单位定义。未知项用 `None` 占位，不能删去未知项而改变索引。

本轮先接通字段与传递链，不新增各型号的单位、标度或物理换算。原始值、关节/传感器顺序以及设备请求帧保持原样。只访问 `.raw` 的调用方式不变；严格检查字典字段集合的调用方需要接纳新增单位字段。

发现结果 `candidate.device_info` 与 `hand.get_device_info()` 使用同一公开 `DeviceInfo` 类型，均可调用 `to_dict()`；版本字段只默认序列化 `text`。发现结果的时间戳记录身份验证完成时间，不代表随后建立的连接；打开设备时仍会重新核验身份。用于核验的原始报文和指纹不加入默认身份输出。

`get_normal_force_resultant()` 和 `NormalForceResultantSample.from_force_sample()` 的默认序列化均包含 `units`，与 `raw` 按传感器顺序对齐。未知单位保留为 `None`，不同传感器的单位不强行合并。

独立轴触觉描述符 `x/y/z` 保留同名字段：通过 `get_force("x", "y", "z")` 或默认 `get_force()` 读取，单位沿用传感器声明；`force_x_hz`、`force_y_hz`、`force_z_hz` 共享完整触觉查询，取最高请求频率，不转换为 `fn/fd` 或拼造 `xyz`。
RS485：参见 [连接与自动发现](connection/rs485.md) 及 [协议功能覆盖](connection/rs485-coverage.md)。`get_sensor_info()` 在第一次完整点阵读取后返回设备实际布局，读取布局本身不会采集触觉。
