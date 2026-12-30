# 更新 SDK

## 更新 PyPI 安装

激活原先安装 SDK 的环境后执行：

```bash
python -m pip install --upgrade linkerbot-hand
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

此命令更新到与当前 Python 环境兼容的最新已发布版 SDK，按需更新 Transport，不会获取仅存在于 Git 中的改动。更新后重启使用 SDK 的程序。

Hand 2.1.1 需要 Transport >=2.1.1,<3，升级前请更新旧版本约束。同一环境如还安装了 `linkerbot-arm`，请一起更新到兼容的版本，或使用独立环境。也可按[本地 wheel 安装说明](./quick-start.md#local-wheels)操作。

Hand 与 Transport 的 2.1.0 和 2.1.1 不可混用。用 pip 正常安装 `linkerbot-hand==2.1.1` 会一并升级 Transport 2.1.0；显式锁定旧版 Transport 会导致依赖冲突。旧 Hand 2.1.0 的发布信息无法排除新版原生扩展，请勿单独升级 Transport。原配置中如有 `o30_tactile_batch_reads` 请移除；HOP 现在按设备上报的布局读取触觉页。

如需回退，请同时安装两个旧版本：

```bash
python -m pip install "linkerbot-hand==2.1.0" "linkerbot-transport==2.1.0"
python -m pip check
```

## 更新源码安装

可编辑安装请按[源码安装教程](./source-install.md#3-更新已有源码安装)更新，其中说明如何更新 SDK、按需更新 Transport 以及切回 PyPI。通过包索引升级不会更新源码仓库。

## 精简读数接口迁移

本次调整涉及公共数据结构。仅使用 `set_angles(values)` 控制 raw、通过 `get_angles(timeout=...).raw` 读取数值的代码保持原用法。依赖默认百分比、旧元数据或故障原值的代码需要迁移；旧 ROS/Web 驱动需要配套适配，不能直接更换其 SDK 环境。

### 角度表示与采样时间

```python
sample = hand.get_angles(timeout=1)  # 默认 raw + meta
print(sample.raw)
sample = hand.get_angles(timeout=1, formats=("percent",))
print(sample.raw, sample.percent)  # 同一回包换算，不增加设备查询
print(sample.to_dict())  # 不序列化未请求的表示
```

`formats` 支持 `raw`、`percent`、`rad`，默认 `("raw",)`；空元组也只返回 raw。raw 始终保留；未请求的 `percent/rad` 属性为 `None`。原 `physical_rad` 改名为 `rad`。请求的表示只要有一个关节缺少标定，整次调用就会在设备查询前抛出 `UnsupportedOperationError`，不返回逐关节有效位或占位零值。当前各默认型号配置均未提供物理弧度标定，显式请求 `rad` 会报不支持；URDF 显示插值不是物理标定。

百分比转换覆盖 L6（6 关节）、O6（6）、L20Lite（10）、L20（16）、L30（17）、O30（20），包括 L6/O6 的 legacy 与 HOP 配置。所有手型共用 `raw_angles_to_percent()` / `percent_to_raw_angles()`，按各型号的逐关节 `percent_mapping` 换算；不同关节的范围、方向及 0%/100% 含义由该映射确定。HOP L6/O6 的映射当前标记为近似值（`APPROXIMATE`）。

只有显式请求 `formats=("percent",)` 或 `formats=("rad",)` 时，`get_angles()` 才调用相应转换器；接收和缓存只维护 raw。当前全部默认手型的 `rad` 都不支持，调用会在设备查询前报“未配置标定弧度转换器”；不会用百分比或 URDF 角度推算替代。已有 raw 也可在本地显式换算，不必重新查询：

```python
from linkerbot_hand.conversion import raw_angles_to_percent

sample = hand.get_angles(timeout=1)
percent = raw_angles_to_percent(sample.raw, hand)
```

普通向量样本保留 `raw`，`meta` 仅有两项：

- `sequence`：该通道新样本序号。数值相同的新回包也递增；重复读取缓存不会递增。重连后重新计数。
- `collected_at`：完整样本进入缓存时的主机采集时间，类型为 `SampleTimestamp(sec, nanosec)`；默认 Unix 系统时间，不是硬件锁存时间。

`sec/nanosec` 可直接复制到 ROS `builtin_interfaces/Time`。若使用 ROS 仿真时间，需要通过现有 `clock` 注入在采集处使用节点时钟；可提供 `time_ns()` 保留整数纳秒精度，旧 `time()` 时钟仍兼容但保留其原有精度。调度和超时继续使用单调时钟。

`valid/stale/age_s/origin/connection_generation/within_declared_range` 不再跟随每条业务读数输出；健康、来源、范围异常与连接代次通过 `get_health()` 查询。支持的通道尚未采到、关闭连接或重连未完成时，`get_snapshot()` 对应样本为 `None`，不会用全零占位表示有效数据。缓存序号用于识别新采样，跨重连比较时使用健康信息中的连接代次。

### 快照与触觉

`get_snapshot()/wait_for_snapshot()` 默认只包含各通道样本；身份通过 `get_device_info()` 低频读取，关节顺序通过 `hand.joint_names` 获取。`snapshot.joints` 仍可显式生成便利视图，不参与默认序列化。未变化通道复用已有样本，角度更新不会重复投影整份触觉数组。

`get_force("t", timeout=...)` 仅返回所选 `t` 字段。共享查询仍可能读取整指数据，未声称减少设备协议要求的回传字节。业务入口为 `sample.fields`、`sample.field(name)` 或 `.fn/.xyz/...`：

- 每个字段默认含 `name/raw/meta`；`raw` 按固定传感器顺序保存，某指缺失为 `None`，有效零值仍为 `0`。
- `valid_values=None` 表示已有元素全部有效；存在局部无效元素时才提供掩码。`xyz` 的一个掩码项对应一个三轴触点。
- 静态布局和传感器信息通过 `get_sensor_info()` 查询；单位保留在各 ForceFieldSample 上。ForceSample 只暴露所选业务字段和查询元数据，不重复保存矩阵视图、顶层 raw 向量或传感器样本集合。
- `.meta` 仅概括最后一次查询，独立查询应使用各字段自己的时间。`.raw` 仍可从每个 ForceFieldSample 和 NormalForceResultantSample 读取。
- 原生 `TactileFieldSample` 改为引用 `descriptor` 与 `values`，语义、偏移等属性从同一描述符读取。手动构造时使用这两个参数。

`to_dict()` 仅导出业务字段并省略未提供项，适合 JSON 导出。`dataclasses.asdict()` 仍遵循标准库行为，会包含值为 `None` 的可选字段。

### 设备信息与关节顺序

使用 `get_device_info()` 读取设备身份，使用 `hand.joint_names` 查看关节顺序。角度与触觉按对应 API 读取；触觉布局随实际传感器样本提供。内部型号配置不再作为公共能力目录输出。不支持的操作仍返回明确错误。


### 解码故障

```python
sample = hand.get_faults(timeout=1)
print(sample.fault_statuses)  # 依照 hand.joint_names 排列，每项为当前故障标识 tuple
print(sample.descriptions)  # 显式生成中文解释
print(hand.get_snapshot().fault_statuses)
```

`get_faults()` 名称保留；返回值和快照使用 `fault_statuses`，不再公开故障 raw 与包含原值的 `.statuses`，旧型号专用原始故障类型不再从公共包导出。某关节的空元组表示已解码且无故障；`unknown_fault` 表示保留位被置位；`unknown_status` 表示该型号没有可靠位定义，不能将未知状态当作正常。可使用 `describe_fault(code)` 查询中文含义。

L30 按舵机位定义解码：bit0 电压、bit1 磁编码、bit2 温度、bit3 电流、bit5 负载，bit4/6/7 保留。L20 按每个有效返回通道解码，bit7 至 bit0 分别为电机通信异常、软件判断过流、过温、电机自检异常、电机电压异常、失速、过流、电机受力停止；`motor_rotor_lock` 对应“电机受力停止”，`soft_rotor_lock` 对应“软件判断过流”。L6、O6、L20Lite、O30 保留各自协议定义。
