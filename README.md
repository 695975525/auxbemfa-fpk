# 奥克斯空调 · 设备桥（飞牛 fnOS fpk）

把奥克斯空调接入米家做成一个 **飞牛 fnOS 原生应用（.fpk）**，自带米色居家风的管理 / 控制页面。
单进程运行：**不需要 Docker、不需要 Mosquitto、不需要 Home Assistant**。

> ✅ 安装包在 [Releases](https://github.com/695975525/auxbemfa-fpk/releases) 下载 `auxbemfa.fpk`（未签名，本地安装用）
> 服务端口 **18087**。

## 功能

- 管理页面采用**多标签**：顶部「空调控制 / 巴法云 / 空调设备 / 运行日志 / 关于」。
- 空调控制页：开关机、模式（自动/制冷/制热/送风/除湿/睡眠）、目标温度加减与滑杆、风速 0~5 档、实时室温、在线状态；名称旁的 **ⓘ** 可查看该台空调的网络信息（IP/MAC/端口/主题/在线/最后更新/错误）。
- **巴法云** 与 **空调设备** 拆成两个独立菜单、各自「单独保存」，互不影响；巴法云页带填写步骤和快捷链接。
- 空调设备页：支持多台，可启用/停用、删除、**🔍 扫描局域网** 发现真实 IP/MAC/类型、每台「探测」认证握手诊断；停用后不启动、不接入米家。
- 「关于」页展示项目说明、作者、GitHub 链接。
- 巴法云状态同步：每台空调状态变化自动 `topic/up`；米家/小爱指令自动下发到对应空调。

> 说明：你原 HA 配置里的 `mqtt.host`、`user`、`passwd`、`auto_discovery_topic` 等**本应用都用不到**——这一版不经过 Mosquitto/HA，直接本机连空调 + 直连巴法云。只需要设备 IP/MAC/名称。

## 已生成的包

- 到 [Releases](https://github.com/695975525/auxbemfa-fpk/releases) 下载 `auxbemfa.fpk`，直接用飞牛「应用中心 → 手动安装本地应用」或 `appcenter-cli install-fpk auxbemfa.fpk` 安装。
- 这是 `--nosign` 本地调试包，安装时可能出现“未经验证应用安全提示”，确认继续即可；正式上架需开发者证书签名。

## 目录结构

```
auxbemfa-fpk/
├── manifest              # 应用元数据（appname/version/端口 18087/依赖 python312…）
├── ICON.PNG / ICON_256.PNG
├── auxbemfa.fpk          # 构建产物（在 Releases 下载；不纳入仓库）
├── config/
│   ├── privilege         # 以专用应用用户运行
│   └── resource          # data-share（空共享目录声明）
├── cmd/                  # 生命周期脚本：install/main/config/uninstall…（已设为可执行）
├── wizard/               # 本版本不需要安装向导（配置在应用页面内完成）
└── app/
    ├── ui/
    │   ├── config        # 桌面入口：iframe -> 本机 18087
    │   └── images/
    └── server/
        ├── main.py       # Broadlink 控制 + 巴法云 MQTT + 网页/API + 设置保存
        ├── ac_db.py      # 取自 broadlink_ac_mqtt 上游原版（与 HA 插件同源）
        ├── index.html    # 管理/控制/设置/关于 页面（单文件，米色居家风）
        ├── about.json    # 「关于」页的项目/作者/GitHub 信息
        └── requirements.txt
```

## 一、安装

1. 把 `auxbemfa.fpk` 传到飞牛 NAS。
2. 应用中心 → 手动安装本地应用 → 选择 `auxbemfa.fpk`（未签名提示选继续），
   或 SSH 执行：`appcenter-cli install-fpk auxbemfa.fpk`。
3. 安装过程会自动：创建专用用户、准备 `python312` 运行时、创建 venv 并安装 `paho-mqtt cryptography`。
   > 需要 NAS 能访问 PyPI；若失败，查看应用日志与 `app.log`。

## 二、配置（在应用页面里）

打开桌面「奥克斯空调 · 设备桥」图标，按标签页分别配置：

- **巴法云** 标签：填私钥 UID / 服务器 / 端口 / TLS，点「保存巴法云设置」。页面上方有“3 步”填写教程和「打开巴法云控制台 / 去建主题 / 小爱接入教程」快捷按钮。
- **空调设备** 标签：轮询间隔、空调列表（可启用/停用、扫描、探测、增删），点「保存空调设置」。
- 两者**分开保存、互不影响**：保存其中一个不会覆盖另一个。

首次安装时空调列表为空，请到「空调设备」页点「＋ 添加空调」或「🔍 扫描局域网」添加自己的空调；巴法主题必须以 `005` 结尾（005=空调），并在巴法云控制台建同名主题。

## 三、米家侧

在巴法云控制台为每台空调建主题（以 `005` 结尾，与「空调设备」里填的主题一致），然后米家 App → 我的 → 其他平台设备 → 添加 → “巴法” → 输入巴法云账号。设备同步后，小爱即可开关/调温/调模式/调风速。

## 四、原理

> **两条链路是独立的：**
> - **本地控制（控制页面用这条）**：飞牛 NAS 上的应用 ──局域网 UDP──▶ 空调。页面上的“在线/离线”、开关/温度/风速，**只看这一条，跟巴法/米家无关**。
> - **米家同步（可选下游）**：应用 ──巴法云 MQTT──▶ 巴法云 ──▶ 米家/小爱。只有本地连通、拿到状态后，才会往 `xxx005/up` 上报，米家才在线。
> - 所以：**巴法主题没建/没同步，只影响米家，不影响你在控制页直接控制空调**；反过来控制页离线，是本地没连上，别去查巴法。

```
奥克斯空调(WiFi/Broadlink)
   │ 局域网 UDP（Broadlink 加密协议）
   ▼
app/server/main.py（飞牛应用，单进程）
   ├─ 巴法云 MQTT（TLS 9503） → 米家 / 小爱
   └─ 本机 18087 → 管理页面 / REST API
```

## 五、自己重新打包

```bash
# Linux/macOS
./build.sh
# Windows
./build.ps1
# 等价于：fnpack build --nosign
```

- `fnpack` 下载：<https://developer.fnnas.com/docs/cli/fnpack/>
- **重要**：Windows 上 `fnpack` 打出的包，`cmd/` 脚本可能没有可执行位。生成后请把 `cmd/*` 权限改成 0755（本项目已用脚本处理过，重新打包时注意）。Linux 上 `build.sh` 会先 `chmod +x cmd/*`。
- 正式发布：`fnpack build --key ./developer.key --cert ./developer.crt`。

## 六、注意事项 / 排错

### 为什么原来 HA 能连、现在连不上？

本应用的空调驱动 `ac_db.py` 是**逐字取自上游 `broadlink_ac_mqtt`**（就是 HA 插件用的同一份代码，1.0.6 起已确保一致），所以协议层面和 HA 没有区别。若 HA 不用重置就能连、而现在连不上，最常见是这几条：

1. **旧 HA 还在后台连着这些空调**（模块只允许一个控制端）。确认 HA 里的 AC MQTT 插件已停止，必要时整台 HA 暂停。
2. **手机上的 AC Freedom App 仍在后台保持连接**（退出界面不等于断开），需在系统里“强制停止”，或直接删除设备。
3. **同一台空调在列表里被重复添加**（1.0.6 已自动按 MAC 去重，但请检查列表是否有多余项）。
4. 应用自身有**多个实例/旧版本进程**还在跑，互相抢同一个空调。

### 用「探测」定位（建议先停用该设备再探测）

应用自己的轮询也会占用空调，所以「探测」前先**取消该台“启用”并保存**（让应用先不去连它），再点「探测」，避免自我冲突、结果更准。结果里看：
- `stage:send / ConnectTimeout` → 无响应（网段/防火墙/模块没联网）
- `err_code` 非 0 或 `enc_ok16:false` → 设备返回错误包（被占用/认证失败）
- `key_len` 不是 16 / `auth_ok:false` → 认证密码不匹配（被 AC Freedom 改过/仍锁定）
- `auth_ok:true` 但应用仍失败 → 检查重复实例/MAC/IP/端口

### 报错 `Authentication Failed to AC`（重要）

这是**空调模块只允许一个控制端**导致的：设备当前仍被 **AC Freedom App** 或**旧的 HA/Mosquitto 实例**占着，所以本应用拿不到控制权。
社区确认的处理办法（release 设备）：

1. 打开 **AC Freedom App，把这台空调从 App 里删除**；
2. 给空调做一次 **WiFi 复位**（常见：制冷模式下同时长按遥控器“COOL + 温度＋”几秒，具体看机型说明书），让它重新进入配网状态；
3. 在 AC Freedom App 里重新走配网，只走到“设备已连接到 WiFi / 准备命名”这一步，**直接强制关闭 App，不要完成“添加到 App”**；
4. 这时再让本应用（或 HA）去连它——它就会接受本应用作为唯一控制器。
5. **不要再用 AC Freedom App 控制它**（会重新锁住）；同时确保旧的 HA 里针对这几台的 broadlink_ac_mqtt 已停止/删除。

> 简单说：一个空调模块同一时间只认一个“遥控器”，要么 AC Freedom，要么本应用，不能两个都用。

### 报错 `__init__() should return None, not 'bool'`

这是旧版代码在“认证失败”时错误地 `return False` 引起的附带报错，**1.0.2 已修复**：现在认证失败会给出清晰的“认证失败/被占用”提示，并每隔约 60 秒重试一次，不会刷屏。

### 其它

- **必须和空调同网段**（Broadlink 是局域网 UDP）。给空调做 DHCP 静态绑定。
- 默认端口 **18087**；如仍被占用，同时改 `manifest` 的 `service_port`、`app/ui/config` 的 `port`、以及 `cmd/main` 的默认端口。
- 运行日志：应用数据目录下 `app.log`；页面里也有「运行日志」。
- 首次启动需要 `python312` 与 PyPI；内网离线可预置 wheel / 离线源。
- 页面内“空调列表”可自由添加/删除多台；默认已预置 4 台，可自行增删。
- 本地 Broadlink 会和奥克斯官方 App 抢模块，接入后尽量只用米家/小爱。
- **升级不会丢失配置**（升级前会备份 config.json，升级后自动恢复）。卸载时仅在真正“卸载”动作下清理本机配置；如果想立刻清空配置，用「关于 → 清除本机配置」按钮。

## 七、参考

- 飞牛应用开发文档：<https://developer.fnnas.com/docs/guide/>
- fnpack：<https://developer.fnnas.com/docs/cli/fnpack/>
- 巴法云空调消息：<https://cloud.bemfa.com/docs/src/device-messages/aircondition.html>
- broadlink_ac_mqtt：<https://github.com/Arbuzov/broadlink_ac_mqtt>

## 八、作者 / 项目地址

- 作者：Wowo
- GitHub：<https://github.com/695975525/auxbemfa-fpk>
- 许可证：MIT

