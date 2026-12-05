# Sony BRAVIA Connect v3.11.0 逆向分析报告

**样本**：`BRAVIA Connect_V3.11.0.apk`（58.4 MB，base 拆分）+ 真机 `split_config.arm64_v8a.apk`（22.7 MB，含 `libapp.so` 26.9 MB）
**包名**：`jp.co.sony.hes.home`　**版本**：3.11.0 (versionCode 31100073)　**minSdk** 26 / **targetSdk** 36
**分析时间**：2026-12-05　**方式**：jadx 1.5.1 全量反编译（8,788 个 Java 类）+ Dart AOT 字符串池提取 + 真机 ADB 取拆分 APK + 本机 BLE 扫描

---

## 一、先说结论

这个 App 的控制链路不是"常见的蓝牙明文/JSON 指令"，而是一条**四层加密隧道**：

```
Flutter(Dart)  ── gRPC(protobuf) ──> SSH(自研, Java 实现) ──> BLE GATT(自定义分片) ──> 回音壁
```

- **Java 层只做搬运**：`com.sony.songpal.ble.*` 是 GATT 封装，`com.sony.songpal.tandemfamily.ssh.ble.*` 把 GATT 伪装成一个 socket，`P6/R6/S6/U6` 是一整套**自研 SSH 协议栈**（不是 JSch/sshj）。
- **真正的内容在 Dart AOT（`libapp.so`）里**：gRPC 服务 `jp.co.sony.hes.ssh.controldevice.v1.ControlDeviceService`、protobuf 报文、nonce/session-random/HMAC/AES-GCM 密钥协商，全部在 Dart 侧。
- **账号不是"云控制开关"，而是设备注册的凭据来源**：登录走 Sony **Seeds** OIDC（`v1.api-auth.seeds.sony.com.cn`），设备注册/激活走 Seeds IoT，BLE 侧还有一组专门的特征做 SSH 密钥登记与"配对校验"。

**因此**：想要一个"纯本地、不依赖 App、HACS 装的 HA 插件"完整复刻全部功能，等价于在 Python 里重写 SSH 客户端 + gRPC + 全套 protobuf 定义 + 密钥协商，并且要先完成一次与云端绑定的设备注册。**这不是一个回合能可靠交付的东西**，任何现在写出来的"能连上就能按"的代码，大概率是按不动的假实现。所以本轮交付的是**可直接支撑开发的完整协议底稿 + 素材**，并在末尾给出三条可执行路线。

---

## 二、App 架构解剖

| 层 | 实现 | 说明 |
|---|---|---|
| UI | Flutter（Dart AOT） | 全部界面；`assets/flutter_assets/*` |
| 业务/协议 | Dart | gRPC 客户端、protobuf 报文、密钥协商、Tandem 会话编排 |
| BLE 传输 | Java `com.sony.songpal.ble` | 扫描、连接、MTU、读写、notify 封装 |
| socket 适配 | Java `com.sony.songpal.tandemfamily.ssh.ble` | 把 BLE 特征包装成 SSH 用的 socket |
| SSH | Java `P6 / R6 / S6 / U6 / T6` | 自研 SSH（KEX、密钥、userauth、channel） |
| 声场算法 | native `libSGPSCore.so` | Rust + rustfft + onnxruntime，做 SFO/RAEE 房间声场优化（与遥控无关） |
| 账号/云 | Dart → Seeds | OIDC + IoT + GraphQL 数据网关 |

App 启动即注册 BLE 扫描过滤器 `c62857aa-6ca1-4ac4-8842-3ca71aef6765`（真机 `dumpsys bluetooth_manager` 可复现），用于发现回音壁。

---

## 三、蓝牙链路（完整且已确认）

### 3.1 服务族

服务基址：`5b833eXX-6bc7-4802-8e9a-723ceca4bd8f`，特征基址：`5b833cXX-6bc7-4802-8e9a-723ceca4bd8f`。

| 服务 UUID 后缀 | 名称 | 用途 |
|---|---|---|
| `5b833e07` | MODEL_INFORMATION_SERVICE | 机型/能力 |
| `5b833e05` / `5b833e26` | BLUETOOTH_PAIRING(_COMPLETE_NAME) | 配对 |
| `5b833e20` | TANDEM_V2_HPC_SERVICE | Tandem v2（HPC） |
| `5b833e21` / `5b833e23` | TANDEM_V2_MC / TANDEM_V1_MC | Tandem（Music Center 线） |
| **`5b833e25`** | **TANDEM_SSH_SERVICE** | **App 实际使用的控制通道** |
| `5b833e0b` | SSH_DEVICE_REGISTRATION | SSH 设备注册 |
| `5b833e30` | BLANC_FOTA_SERVICE | 固件升级 |

### 3.2 控制通道用到的特征

| 方向 | 特征 | 行为 |
|---|---|---|
| App → 设备 | `5b833c66` TANDEM_SSH_TO_ACC | Write Without Response，按 `WRITABLE_VALUE_LENGTH` 切包 |
| 设备 → App | `5b833c67` TANDEM_SSH_FROM_ACC | Notify，原始字节流 |
| 读 | `5b833c91` WRITABLE_VALUE_LENGTH | 单包最大负载 w（校验 `w+3 ∈ [20,512]`） |
| 读 | `5b833c94` OPTIMAL_MTU | 设备建议 MTU |
| 读/通知 | `5b833c93` DETERMINE_MTU | 触发 MTU 协商，返回 `MTU_IS_DETERMINED` |
| 读 | `5b833c50` MODEL_FEATURES | 机型能力位 |
| 读 | `5b833c90` READY_TO_START_INITIAL_COMMUNICATION | 初始通信就绪 |
| 注册/密钥组 | `5b833ca1…5b833cdc` | SSH 版本、OOB 模式、RSA 公钥生成触发器、配对校验、setup 完成标志、TV 联动等（共 82 条见附录 A） |

### 3.3 连接时序（来自 `Q6.a$e.PreparationCallable`）

1. 若支持 SSH-SSH 模式：读 `OPTIMAL_MTU` → 请求该 MTU → 等 `onMtuChanged`
2. 打开 `DETERMINE_MTU` 通知 → 等 `MTU_IS_DETERMINED` → 关闭通知
3. 读 `WRITABLE_VALUE_LENGTH` → 记录单包上限 w
4. 打开 `TANDEM_SSH_FROM_ACC` 通知
5. 以上全部成功后，SSH 层开始握手

写入侧：单线程队列串行发送，**每片等 500 ms** 的 write-without-response 完成回调，超时即判定断链（`Q6.a$b.run`）。这一步是很多第三方实现会踩的坑。

---

## 四、SSH over BLE

- Java 侧 socket 抽象：`Q6.a` 实现 `P6.e`（`write/close/start/t0/getMaxTransmissionUnit`），BLE 的 notify 直接喂给 SSH 的读缓冲。
- SSH 会话在 `U6.c / U6.C2672c` 建立，KEX/算法表在 `S6.EnumC2606n`（65 KB，含全部 SSH 报文类型）。
- 设备侧 SSH 身份/授权证据：`SSH_RSA_PUBLIC_KEY_INFORMATION_GENERATION_TRIGGER (5b833cc0)`、`SSH_RSA_PUBLIC_KEY_INFORMATION (5b833cc1)`、`SSH_PAIRING_CHECK (5b833cb7)`、`SSH_SETUP_COMPLETION_FLAG (5b833ca8)`、`SEEDS_SIGNING_AND_DEVICE_REGISTRATION (5b833cb3)`。
  → 即：**App 先在 BLE 上做一次密钥登记/配对确认，之后 SSH 才能连上**。这一步与账号/设备注册强相关，是"换一台手机不重新配对就连不上"的原因。

---

## 五、应用层：hes gRPC 服务

协议路径全部可见（Dart 字符串池）：

**`jp.co.sony.hes.ssh.controldevice.v1.ControlDeviceService`**

| 方法 | 作用 |
|---|---|
| `GetNonce` | 取设备 nonce（4 字节级） |
| `GetSessionRandom` | 取会话随机数 |
| `ConfirmKeys` | 确认会话密钥（hmacKey） |
| `ConfirmSignin` | 账号/设备身份确认 |
| `GetCapabilities` | 拉取该机型能力表 |
| `GetStatesWithAuth` | 读状态（响应分 `WithEnc` / `WithHmac` 两种） |
| `StartNotifyStates` / `StopNotifyStates` | 状态订阅（长连接推送） |
| `ExecCommandWithAuth` | 执行命令（遥控按键、电源等） |
| `GenericCommandWithAuth` | 通用命令（`GenericCommandRequestWithHmac`） |
| `GetResourcesWithAuth` | 拉资源包（见第七节） |

**`jp.co.sony.hes.ssh.setup.tv.v1.SetupService`**：`RegisterDevice`、`TransferWifiInfo`、`CancelRegisterDevice`（电视向）
**`jp.co.sony.hes.ssh.btmodelinitialsequence.v1` / `btmodeloperation.v1`**：BT 机型初始序列（`ModelInfo` → `ProtocolVersionInfo` → `VersionAndIdInfo` → `FwUpdateCheckInfo`）
**`jp.co.sony.hes.home.*ChannelProxy`**：Flutter ↔ Java 的 pigeon/事件通道（`LocalBtStateChannelProxy/BtState`、`SshDeviceRegistrationChannelProxy/*`、`TobChannelProxy/*`）

### 安全模型（已确认的字符串证据）

`nonce` → `sessionRandom` → `hmacKey` → `ConfirmKeys`；之后状态/命令报文用 `*WithHmac`，状态响应另有 `*WithEnc`（`enc_and_nonce`），解密函数 `BackgroundAesGcm.decrypt`。校验失败文案：`Hmac for Nonce is not matched` / `Hmac for SessionRandom is not matched`。
**缺的就是 hmacKey 的派生方式**——它在 Dart AOT 里的指令流中，字符串池看不到。

---

## 六、功能全景（可直接映射成 HA 实体）

从 `setting_category_item_map_0x25xx/0x26xx/0x29xx.json` + 字符串池，功能 id 是完整可见的（`capabilityId`）：

- **电源/待机**：`power`、`powerOn`、`PowerOff`、`StandbyPowerStatus`、`system_setting.auto_standby`、`system_setting.nw_bt_standby`、`system_setting.bt_standby`、`system_setting.cec_power_off_sync`
- **音量**：`sound_setting.volume`、`.bass`、`.rear`、`.subwoofer`、`VolumeTarget`、`Muted`
- **输入**：`system_setting.input`、`system_setting.available_inputs`、`system_setting.tvapp.input`、`inputSwitch`
- **声场/音效**：`sound_setting.sound_field`、`.sound_effect`（360SSM / Dolby Speaker Virtualizer / Neural:X）、`.imax_enhanced`、`.night_mode`、`.voice_zoom(.on_off/.range/.tv_speaker)`、`.drc`、`.dts_dialog_control`、`.dsee_ultimate`、`.mix_stage`、`.auto_volume`、`.dual_mono`、`.bt_3d_surround`、`.raee`
- **扬声器布局**：`speaker_sound_setting.360ssm_height`、`.center_speaker_mode`、`.center_speaker_distance`、`.distance.*`、`.height.*`、`.level.*`、`.sw_phase`、`.easylocation.*`、`.testtone_*`
- **HDMI/系统**：`system_setting.earc`、`.hdmi_signal_format`、`.hdmi_standby_through`、`.ir_repeater`、`.friendly_name`、`.serial_number`、`.auto_update`、`.external_control`
- **蓝牙配对（给手机连音源）**：`bluetooth_setting.pairing_mode`、`.pairing_a2dp_0/1.status`、`.connection_quality3`
- **遥控**：`REMOTE_CONTROL` / `remote_key` / `remote_key.shortcut` → 走 `ExecCommandWithAuth`

机型编号（`0x2500`/`0x2501`/`0x2600`…`0x2900`/`0x5100`/`sa-rs5`…）对应不同产品线，`setting_category_item_map_*.json` 就是每台机器可用设置项的权威清单——**做插件时按机型读这张表即可决定暴露哪些实体**。

---

## 七、账号登录与云端接口（已确认）

| 项 | 值 |
|---|---|
| OIDC 发现 | `https://v1.api-auth.seeds.sony.com.cn/.well-known/openid-configuration`（已实测 200） |
| 授权 | `/user/authorize`（授权码 + PKCE S256） |
| Token | `/token`（`authorization_code` / `refresh_token` / `device_code` / `urn:sony:oauth:grant-type:token_ticket`） |
| 用户信息 | `/account_info` |
| 客户端 ID（CN） | `04495bed-3670-47bb-b4ae-7e54fcaccb52` |
| 客户端 ID（WW） | `4f97b8e2-0bb3-45ef-be91-b68e85ca7ee1` |
| IoT API（CN） | `https://v1.api-iot.seeds.sony.com.cn`（`/devices`、`/device/activation`） |
| 数据网关（CN） | `https://v1.data-gateway.seeds.sony.com.cn/graphql`（示例：`updateDeviceData(input: {device_id: $deviceId, is_oobe_completed: ...})`） |
| API Key | 字符串池中被脱敏为 `***`，需从 Dart 指令流或运行时抓包取 |

登录之所以"只能用 App 内嵌浏览器、直接开浏览器提示不支持"：它走的是 `/user/authorize` + PKCE，且回调是 App 私有 scheme，普通浏览器没有对应回调，加上设备指纹/UA 校验。

---

## 八、"首次点开回音壁要下载的数据包"是什么

结论：**是 UI/资源包，不是密钥包**。对应 `GetResourcesWithAuth` / `GetResourcesRequest` / `GetResourcesResponseWithEnc`，内容是机型图片、说明文案、资源映射（`image_resource_map.json`、`ui_contents_map_*.json` 这一套）。
APK 里已内置的还有两坨大文件：`sfo/sgps/soundbar/model_data_mode_2.json`（10.4 MB，房间声场模型）、`RaeeParam_*.json`——那是给 Rust 声场算法用的，跟遥控指令无关。

---

## 九、本轮实测记录

- `jadx` 全量反编译成功（8,788 个类，17 个方法级报错，不影响协议）
- 真机 ADB 授权成功，`pm path` 确认 4 个拆分（base / arm64_v8a / xhdpi / zh），已拉取 arm64 拆分
- 本机扫描 `192.168.31.0/24` 的 **10000 端口（Songpal/Scalar WebAPI）无任何主机开放** → 回音壁当前不在该网段以联网方式在线
- 本机 BLE 扫描 12 s：**未发现广播 `5b833e25` 服务的 Sony 设备**（也未发现 HT-/BRAVIA 名称），说明回音壁此刻不在 BLE 可及范围（关机或距离过远）
- `dumpsys bluetooth_manager` 里可见 App 注册的扫描过滤器 `c62857aa-…`，与静态分析一致

---

## 十、要真正做成插件，还差三块拼图

| 缺口 | 位置 | 补法 |
|---|---|---|
| ① protobuf 定义（字段号/枚举） | Dart AOT 指令流 | blutter 反汇编 + 抓包比对 |
| ② nonce→hmacKey 派生、AES-GCM 参数 | Dart AOT | 抓包 + 逆向交叉验证 |
| ③ 设备侧 SSH 密钥登记/授权流程 | BLE 特征 0xc0/0xc1/0xb7/0xa8 + Seeds 注册 | 抓一次完整首次配对流程 |

三块都能通过**一次真实抓包**大幅收敛：开发者选项里打开"启用蓝牙 HCI 侦听日志"，用 App 完成一次"连接回音壁 → 开关机/调音量/切输入/改声场"，然后 `adb bugreport` 取出 `btsnoop_hci.log`。有了它，我能把每个动作对应的 gRPC 报文逐字节对齐，字段号直接读出来。

---

## 十一、三条路线（按可行性排序）

**A. 云端控制路线（最快出可用品）**
账号登录 → Seeds IoT/GraphQL 读写设备能力状态。优点：绕开 SSH/protobuf 隧道，账号登录正好是你要的；缺点：依赖外网，电源类操作延迟大，且需先补齐 GraphQL 查询与 API Key（1～2 次抓包即够）。

**B. BLE 本地路线（最贴合你的原始需求，工作量大）**
`bleak` GATT → socketpair 桥接 `asyncssh` → gRPC 帧 → 动态拼 protobuf。传输层（第三节）现在已经可以 100% 照抄实现；卡点在第五节的密钥与报文定义。需要 2～3 轮迭代 + 至少一次 HCI 抓包。

**C. 局域网 Songpal 路线（如果有 WiFi）**
回音壁联网时走 10000 端口 JSON-RPC，全功能且成熟（power/volume/input/sound field/night mode…）。本次扫描未发现，需回音壁接入该网段后再验证。

---

## 十二、本轮产物

| 文件 | 内容 |
|---|---|
| `附录A_蓝牙特征UUID表.md` | 82 条特征 UUID 全表（名称/说明/所属服务） |
| `assets/icon_circle.png`、`assets/icon_square.png` | App 原始图标（可直接做 `brand/` 与 `icon.png`） |
| `assets/feature_inventory/*.json` | 各机型设置项权威清单（实体设计依据） |
| 反编译源码 | `C:\Users\sleik\Downloads\revtools\out_bravia`（sources + resources） |
| 拆分 APK / 原生库 | `C:\Users\sleik\Downloads\revtools\apk`、`\libs`（含 `libapp.so` 26.9 MB） |