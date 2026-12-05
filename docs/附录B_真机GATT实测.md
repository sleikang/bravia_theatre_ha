# 附录 B：真机实测 GATT 表（2026-12-05 18:02）

**被测设备**：`LE_家庭影`（回音壁系统，含后置环绕 + 低音炮）
**Android 侧身份**：`xx:xx:xx:xx:dc:e2`（已与本机绑定：`bond_type=BOND_TYPE_PERSISTENT`、`le_encrypted:T`、`ble_enc_key_size:16`）
**PC 侧可见地址**：`4E:8A:94:1F:04:58`（可解析私有地址 RPA，与同一台设备）
**PC 连接结果**：连接成功，MTU 247，同时手机端仍在控制（说明设备支持多链路）

## 实际暴露的服务

| 服务 | 特征 | 属性 | 说明 |
|---|---|---|---|
| `5b833e0b` SSH_DEVICE_REGISTRATION | `5b833ca0` | read | SSH 网络设置能力 |
| | `5b833ca2` | read | — |
| | `5b833ca4` / `5b833ca7` | write | 注册命令下行 |
| | `5b833ca5` / `5b833ca6` | read | 注册结果 |
| | `5b833ca8` | read | SSH_SETUP_COMPLETION_FLAG |
| | `5b833cb7` | read | SSH_PAIRING_CHECK |
| | `5b833ccc` / `5b833cd0` / `5b833cd2` / `5b833cd4` | notify | 会话/状态推送 |
| | `5b833ccd` / `5b833ccf` / `5b833cd1` / `5b833cd3` | write | 命令下行 |
| `5b833e0e` SSH_WIFI_SHARING | `5b833cb9` | read+notify | WiFi 信息 |
| | `5b833c01` / `03` / `04` | write | 连接控制 / SSID / 密码 |
| | `5b833cb0` | notify | 状态 |
| | `5b833cb8` / `cc0` | write | 触发 / **RSA 公钥生成触发器** |
| | `5b833cc1` | notify | **RSA 公钥信息** |
| **`5b833e25` TANDEM_SSH** | **`5b833c66`** | **write-without-response** | 控制通道下行（SSH 字节流） |
| | **`5b833c67`** | **notify** | 控制通道上行 |
| | `5b833c91` | read | WRITABLE_VALUE_LENGTH |
| | `5b833c93` | notify | DETERMINE_MTU |

## 关键实测结论

1. **`c66` 写 + `c67` 通知** 与 Java 层 `Q6.a` 完全一致 → 传输层方案已 100% 确认。
2. 读 `5b833c91` 返回 `GATT Protocol Error: Insufficient Encryption` → **该通道要求已加密/已绑定的链路**。这解释了为什么"没配对就连不上"，也说明第三方客户端必须先做 BLE 绑定，再做 SSH 注册。
3. 该机型**没有** `5b833c50`（MODEL_FEATURES）、`5b833c94`（OPTIMAL_MTU）、`5b833e07`（MODEL_INFORMATION_SERVICE）→ 读取失败不是实现问题，是这台设备就没暴露；能力表只能通过 gRPC `GetCapabilities` 获取。
4. PC 侧能同时连上（设备支持多链路），对 HA 部署是好消息：**HA 主机可以和手机 App 并存**。

## App 在该设备上实际暴露的功能（界面对齐）

顶栏：遥控器、电源；输入卡片（当前「电视」，可切换）；Tab「声音 / 设置」

| 卡片 / 控件 | 实测值 |
|---|---|
| 夜间模式 | 关 |
| 声场 | 开 |
| 语音模式 | 关 |
| 后置环绕音量 | 5（−/+） |
| 低音电平 | −5（−/+） |
| 声音切换 | 主音 |
| 主音量 | 31（−/+，静音按钮） |

对应能力 id：`sound_setting.night_mode`、`sound_setting.sound_field`、`sound_setting.voice_mode`、`sound_setting.volume.rear`、`sound_setting.volume.subwoofer`、`sound_setting.sound_effect`、`sound_setting.volume`、`system_setting.input`、`power`。