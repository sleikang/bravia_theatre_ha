"""Constants for the Sony BRAVIA Theatre integration.

Every capability code below was verified on a real BRAVIA Theatre System 6
(model id 10330, firmware 001.106/001.093) by tapping the official app while
capturing the BLE link: command frame -> device state echo (0x0104).
"""

DOMAIN = "bravia_theatre"
MANUFACTURER = "Sony"

# 配置条目里额外记住的两件事：上一次成功的扫描源，和轮换后的地址
CONF_SOURCE = "source"
# 用户可指定用哪台适配器/代理连接；auto = 交给 HA 自己挑
CONF_ADAPTER = "adapter"
ADAPTER_AUTO = "auto"
# 一次"连接窗口"：这段时间内反复重试（每轮重新解析地址/设备），窗口结束才退避
CONNECT_WINDOW = 40.0
# 链路层不应答的地址（多半是代理缓存重放出来的旧 RPA）冷却多久不再优先尝试
DEAD_TTL = 900.0

# 广播在场判定：只有最近这段时间内真收到过广播才算"醒着"。
# HA 会把过期广播留在发现表里几十分钟，只判断"表里有没有"会把关机设备当成醒的。
PRESENCE_FRESH = 180
# 兼容旧名（诊断/文档里还引用过）
PRESENCE_MAX_AGE = PRESENCE_FRESH
# 断线重连退避（秒），到顶后固定
BACKOFF = (30, 60, 120, 300, 600)
# 轮询间隔（秒）
UPDATE_INTERVAL = 30

SVC_TANDEM = "5b833e25-6bc7-4802-8e9a-723ceca4bd8f"
CH_WRITE = "5b833c66-6bc7-4802-8e9a-723ceca4bd8f"
CH_NOTIFY = "5b833c67-6bc7-4802-8e9a-723ceca4bd8f"
CH_MAX_WRITE = "5b833c91-6bc7-4802-8e9a-723ceca4bd8f"
CH_LINK_READY = "5b833c93-6bc7-4802-8e9a-723ceca4bd8f"

# 消息 ID（大端 2 字节，最低位 1 = 应答）
MSG_HELLO = 0x1000
MSG_DEVICE_NAME = 0x1010
MSG_DEVICE_VERSION = 0x1020
MSG_CAPABILITIES = 0x1030
MSG_DEVICE_INFO = 0x1040
MSG_GET_STATES = 0x0100
MSG_START_NOTIFY = 0x0110
MSG_STATE = 0x0104
MSG_EXEC = 0x0202
MSG_EXEC_RESULT = 0x0203

# --------------------------------------------------------------- 数值型（field 2）
CAP_VOLUME = "Va"   # 主音量 0-100
CAP_BASS = "Vd"     # 低音电平（设备只写不推；范围按 App 的 ±10）
CAP_REAR = "Sk"     # 后置环绕电平（量程由 Skb 的 {"max":6,"min":-6} 给出）
CAP_AV_SYNC = "Si"  # A/V 同步 msec（实测 0 / 40）

# --------------------------------------------------------------- 开关型（field 3）
CAP_REAR_ENABLE = "Vf"  # 后置环绕开关：真机推送恒为 1a 00 / 08 01，是布尔不是电平
CAP_POWER = "Aa"        # 电源 0=待机 1=开机（实测：关→App 提示电源未打开，开→设备唤醒）
CAP_MUTE = "Vb"         # 静音
CAP_NIGHT = "Sd"        # 夜间模式
CAP_SOUND_FIELD = "Sa"  # 声场
CAP_VOICE = "Se"        # 语音模式
CAP_DSEE = "Sc"         # DSEE Ultimate
CAP_AUTO_VOLUME = "Sf"  # 高级自动音量
CAP_CEC = "Yf"          # HDMI 控制（CEC）
CAP_ARC = "Yc"          # eARC

# --------------------------------------------------------------- 枚举型（field 8）
CAP_INPUT = "Pa"          # 输入源
CAP_SOUND_SWITCH = "Sj"   # 声音切换
CAP_SOUND_TYPE = "Sb"     # 声场类型
CAP_STEREO_TYPE = "Sl"    # 立体声内容的播放类型
CAP_DRC = "Sg"            # 音频 DRC
CAP_TV_AUDIO = "Yg"       # TV 音频输入模式
CAP_BT_QUALITY = "Ye"     # Bluetooth 连接质量

INPUTS = {0: "电视", 1: "Bluetooth", 2: "AUDIO IN"}
SOUND_SWITCH = {0: "主音", 1: "伴音", 2: "主音/伴音"}
SOUND_TYPES = {
    0: "Sony Vertical Surround Engine",
    1: "杜比扬声器虚拟器",
    2: "DTS Virtual:X",
}
STEREO_TYPES = {0: "多声道立体声", 1: "上混"}
DRC_MODES = {0: "自动", 1: "开", 2: "关"}
TV_AUDIO_MODES = {0: "自动", 1: "光学"}
BT_QUALITY = {0: "音质优先级", 1: "稳定连接优先级"}

# 平台用映射表：code -> (实体名, 取值表)
SELECTS: dict[str, tuple[str, dict[int, str]]] = {
    CAP_SOUND_SWITCH: ("声音切换", SOUND_SWITCH),
    CAP_INPUT: ("输入源", INPUTS),
    CAP_SOUND_TYPE: ("声场类型", SOUND_TYPES),
    CAP_STEREO_TYPE: ("立体声播放类型", STEREO_TYPES),
    CAP_DRC: ("音频DRC", DRC_MODES),
    CAP_TV_AUDIO: ("TV音频输入模式", TV_AUDIO_MODES),
    CAP_BT_QUALITY: ("Bluetooth连接质量", BT_QUALITY),
}

SWITCHES: dict[str, str] = {
    CAP_NIGHT: "夜间模式",
    CAP_SOUND_FIELD: "声场",
    CAP_VOICE: "语音模式",
    CAP_DSEE: "DSEE Ultimate",
    CAP_AUTO_VOLUME: "高级自动音量",
    CAP_CEC: "HDMI控制",
    CAP_ARC: "eARC",
}

# code -> (实体名, 最小, 最大, 步进)
NUMBERS: dict[str, tuple[str, float, float, float]] = {
    CAP_REAR: ("后置环绕音量", -10, 10, 1),
    CAP_BASS: ("低音电平", -10, 10, 1),
    CAP_AV_SYNC: ("A/V同步", 0, 300, 1),
}

# 设备名/服务的识别线索（私有随机地址会轮换，靠这个找回设备）
NAME_HINTS = ("家庭影", "BRAVIA", "Theatre", "theatre")
NAME_PREFIX = "LE_"
# Sony 的 Bluetooth SIG Company ID，广播里有它基本就是自家设备（名字缺失时靠它兜底）
SONY_COMPANY_ID = 0x012D

POLL_CODES = list(SELECTS) + list(SWITCHES) + list(NUMBERS) + [CAP_VOLUME, CAP_MUTE, CAP_POWER]

# 会话建立后 App 固定补发一次 Ae=1（订阅/使能标志），照抄可让设备开始推送
CAP_SESSION_ENABLE = "Ae"

CONNECT_TIMEOUT = 12.0
