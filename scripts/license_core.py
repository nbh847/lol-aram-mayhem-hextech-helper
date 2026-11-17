"""离线激活与时长授权核心 (设计见 docs/license-design.md)。

职责: 激活码载荷编解码、Ed25519 验签、授权状态读写、时钟回拨绊线。
安全模型: 本模块只含公钥 (下方常量, 随 EXE 公开); 签发私钥只存在于
卖方机器的 license-keygen/ 目录, 永不入库不进包。所有判定 fail-closed:
任何异常、缺失或篡改一律归入锁定。
"""
import base64
import json
import struct
import time
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone

try:
    from scripts.config import CONFIG_FILE
except ImportError:  # 以脚本方式直接导入 scripts/ 目录时的回退
    from config import CONFIG_FILE

# ---- Ed25519 公钥 (keygen --genkey 后回填; 换钥须同步更新此处) ----
PUBLIC_KEY_HEX = "157513f198755cad033ca1956e99a48eada858aa5a436cc7a55da2bed699dcb1"

try:
    import nacl.signing
    _CRYPTO_AVAILABLE = True
except ImportError:
    _CRYPTO_AVAILABLE = False

LICENSE_VERSION = 1
PAYLOAD_FMT = ">BIHH"          # version, serial u32, issue u16, expiry u16
PAYLOAD_SIZE = 11              # 9 字节字段 + 2 字节保留位 (须为 0)
SIG_SIZE = 64
BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
BASE32_CHARS = (SIG_SIZE + PAYLOAD_SIZE) * 8 // 5  # 75 字节 → 120 字符, 5 字节整除无填充

# 时间语义: 全按北京时间; 到期日 = 该日全天可用, 次日 00:00 起锁定
CN_TZ = timezone(timedelta(hours=8))
ANCHOR_DATE = date(2026, 1, 1)
ANCHOR_EPOCH = int(datetime(2026, 1, 1, tzinfo=CN_TZ).timestamp())
ROLLBACK_TOLERANCE_SEC = 24 * 3600
# max_seen 双写节流: 距已存值超过该间隔才落盘, 避免每分钟写文件
MAX_SEEN_WRITE_INTERVAL_SEC = 3600

REGISTRY_SUBKEY = r"Software\ARAMHextechHelper"
REG_VALUE_MAX_SEEN = "LicenseMaxSeenUtc"
REG_VALUE_USED = "LicenseUsedSerials"

LicenseStatus = namedtuple(
    "LicenseStatus",
    "ok reason message expiry_epoch serial",
)
ActivateResult = namedtuple(
    "ActivateResult",
    "ok message expiry_epoch shorten_confirm",
)


# ================= 载荷编解码 =================

def pack_payload(serial, issue_days, expiry_days):
    """打包 9 字节字段 + 2 字节零保留位, 共 11 字节。"""
    for value, limit in ((serial, 1 << 32), (issue_days, 1 << 16), (expiry_days, 1 << 16)):
        if not 0 <= value < limit:
            raise ValueError(f"载荷字段越界: {value}")
    return (
        struct.pack(PAYLOAD_FMT, LICENSE_VERSION, serial, issue_days, expiry_days)
        + b"\x00\x00"
    )


def unpack_payload(payload):
    """解析并校验载荷, 返回 dict; 不合法抛 ValueError。"""
    if len(payload) != PAYLOAD_SIZE:
        raise ValueError("载荷长度错误")
    version, serial, issue_days, expiry_days = struct.unpack(PAYLOAD_FMT, payload[:9])
    if version != LICENSE_VERSION:
        raise ValueError(f"激活码版本不支持: {version}")
    if payload[9:] != b"\x00\x00":
        raise ValueError("保留位非零")
    return {
        "version": version,
        "serial": serial,
        "issue_days": issue_days,
        "expiry_days": expiry_days,
    }


def encode_code(sig, payload):
    """签名+载荷 → Base32 → 每 4 字符一组以 - 分隔 (120 字符无填充)。"""
    b32 = base64.b32encode(bytes(sig) + bytes(payload)).decode("ascii")
    return "-".join(b32[i:i + 4] for i in range(0, len(b32), 4))


def normalize_code_input(raw):
    """录入归一化: 大写化、剔除字母表外字符与一切分隔符。"""
    return "".join(ch for ch in raw.upper() if ch in BASE32_ALPHABET)


def decode_code(text):
    """归一化录入文本 → (sig, payload); 不合法抛 ValueError。"""
    compact = normalize_code_input(text)
    if len(compact) != BASE32_CHARS:
        raise ValueError(f"激活码长度错误: 期望 {BASE32_CHARS} 字符, 实得 {len(compact)}")
    raw = base64.b32decode(compact)
    if len(raw) != SIG_SIZE + PAYLOAD_SIZE:
        raise ValueError("激活码解码后长度错误")
    return raw[:SIG_SIZE], raw[SIG_SIZE:]


# ================= 日期换算 =================

def today_cn():
    return datetime.now(CN_TZ).date()


def date_to_days(d):
    return (d - ANCHOR_DATE).days


def days_to_date(days):
    return ANCHOR_DATE + timedelta(days=days)


def expiry_epoch_from_days(days):
    """到期日次日起的北京时间 00:00 (UTC epoch)。"""
    return ANCHOR_EPOCH + (days + 1) * 86400


def expiry_date_text(expiry_epoch):
    days = (int(expiry_epoch) - ANCHOR_EPOCH) // 86400 - 1
    return days_to_date(days).strftime("%Y-%m-%d")


# ================= 验签 =================

def verify_signature(sig, payload):
    if not _CRYPTO_AVAILABLE:
        return False
    try:
        verify_key = nacl.signing.VerifyKey(bytes.fromhex(PUBLIC_KEY_HEX))
        verify_key.verify(bytes(payload), bytes(sig))
        return True
    except Exception:  # BadSignatureError / ValueError / TypeError
        return False


def verify_code_text(text):
    """录入文本 → (info, expiry_epoch) 或抛 ValueError; 验签失败抛 PermissionError。"""
    sig, payload = decode_code(text)
    if not verify_signature(sig, payload):
        raise PermissionError("签名校验失败")
    info = unpack_payload(payload)
    return info, expiry_epoch_from_days(info["expiry_days"])


# ================= 状态存储 (config + 注册表, 取并集) =================

def _load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle, ensure_ascii=False, indent=4)
    except OSError:
        pass  # 写失败下次触发重写; 状态判定不依赖缓存字段


def _registry_read():
    """返回 (max_seen_utc, used_serials); 注册表缺失/不可读按空处理。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_SUBKEY) as key:
            try:
                max_seen, _ = winreg.QueryValueEx(key, REG_VALUE_MAX_SEEN)
            except OSError:
                max_seen = 0
            try:
                raw, _ = winreg.QueryValueEx(key, REG_VALUE_USED)
            except OSError:
                raw = ""
        serials = set()
        for item in str(raw).split(","):
            item = item.strip()
            if item.isdigit():
                serials.add(int(item))
        return int(max_seen or 0), serials
    except OSError:
        return 0, set()


def _registry_write(max_seen, serials):
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REGISTRY_SUBKEY, 0, 2) as key:  # KEY_SET_VALUE
            winreg.SetValueEx(key, REG_VALUE_MAX_SEEN, 0, winreg.REG_QWORD, int(max_seen))
            winreg.SetValueEx(
                key, REG_VALUE_USED, 0, winreg.REG_SZ,
                ",".join(str(s) for s in sorted(serials)),
            )
    except OSError:
        pass


def _merged_state():
    """config ∪ 注册表: 返回 (license 段或 None, 合并 max_seen, 合并消耗集)。"""
    cfg = _load_config()
    lic = cfg.get("license")
    lic = lic if isinstance(lic, dict) else None
    reg_max, reg_used = _registry_read()
    cfg_max, cfg_used = 0, set()
    if lic:
        try:
            cfg_max = int(lic.get("max_seen_utc") or 0)
        except (TypeError, ValueError):
            cfg_max = 0
        raw_used = lic.get("used_serials")
        if isinstance(raw_used, list):
            cfg_used = {int(s) for s in raw_used if isinstance(s, int)}
    return cfg, lic, max(reg_max, cfg_max), reg_used | cfg_used


# ================= 授权检查 =================

def check_license(now=None):
    """综合检查: 验签 → 到期 → 回拨绊线。任何异常 fail-closed。

    返回 LicenseStatus(ok, reason, message, expiry_epoch, serial);
    reason: ok / not_activated / bad_code / expired / time_anomaly / crypto_missing
    """
    now = int(time.time()) if now is None else int(now)
    if not _CRYPTO_AVAILABLE:
        return LicenseStatus(False, "crypto_missing", "授权组件缺失，程序已锁定", None, None)

    cfg, lic, max_seen, used = _merged_state()
    if not lic or not lic.get("code"):
        return LicenseStatus(False, "not_activated", "软件未激活", None, None)

    try:
        info, expiry_epoch = verify_code_text(lic["code"])
    except ValueError as exc:
        return LicenseStatus(False, "bad_code", f"激活码无效: {exc}", None, None)
    except PermissionError:
        return LicenseStatus(False, "bad_code", "激活码校验失败或已被篡改", None, None)

    if now < max_seen - ROLLBACK_TOLERANCE_SEC:
        return LicenseStatus(
            False, "time_anomaly",
            "检测到系统时间异常，请校正系统时间后重新输入激活码",
            expiry_epoch, info["serial"],
        )

    if now >= expiry_epoch:
        result = LicenseStatus(
            False, "expired",
            f"授权已到期（{expiry_date_text(expiry_epoch)}）",
            expiry_epoch, info["serial"],
        )
    else:
        remaining = (expiry_epoch - now + 86399) // 86400
        result = LicenseStatus(
            True, "ok",
            f"授权至 {expiry_date_text(expiry_epoch)}（剩 {remaining} 天）",
            expiry_epoch, info["serial"],
        )

    _bump_max_seen(cfg, lic, max_seen, used, now)
    return result


def _bump_max_seen(cfg, lic, max_seen, used, now):
    """max_seen = max(历史, now); 变化超过节流间隔才双写。"""
    if now <= max_seen:
        return
    if max_seen and now - max_seen < MAX_SEEN_WRITE_INTERVAL_SEC:
        return
    new_max = now
    if lic is not None:
        lic["max_seen_utc"] = new_max
        cfg["license"] = lic
        _save_config(cfg)
    _registry_write(new_max, used)


# ================= 激活 =================

def activate(raw_code, now=None, allow_shorten=False):
    """激活/续期。返回 ActivateResult(ok, message, expiry_epoch, shorten_confirm)。

    shorten_confirm=True 表示新码会缩短当前有效授权且未做任何修改;
    GUI 弹确认后以 allow_shorten=True 重调。拒绝路径一律不消耗 serial。
    当前授权到期时刻由 config 内已存码推导, 不信任调用方传入。
    """
    now = int(time.time()) if now is None else int(now)
    if not _CRYPTO_AVAILABLE:
        return ActivateResult(False, "授权组件缺失，无法激活", None, False)

    try:
        sig, payload = decode_code(raw_code)
    except ValueError as exc:
        return ActivateResult(False, f"激活码无效: {exc}", None, False)
    if not verify_signature(sig, payload):
        return ActivateResult(False, "激活码校验失败或已被篡改", None, False)
    try:
        info = unpack_payload(payload)
    except ValueError as exc:
        return ActivateResult(False, f"激活码无效: {exc}", None, False)
    expiry_epoch = expiry_epoch_from_days(info["expiry_days"])

    if expiry_epoch <= now:
        return ActivateResult(
            False, f"该激活码的有效期已结束（{expiry_date_text(expiry_epoch)}）", None, False)

    cfg, lic_cur, _, used = _merged_state()
    serial = info["serial"]
    if serial in used:
        return ActivateResult(False, "该激活码已被使用过", None, False)

    # 当前授权到期时刻: 从 config 已存码推导 (无效/过期视为无有效授权)
    current_expiry = None
    if lic_cur and lic_cur.get("code"):
        try:
            _, current_expiry = verify_code_text(lic_cur["code"])
            if current_expiry <= now:
                current_expiry = None
        except (ValueError, PermissionError):
            current_expiry = None

    if (current_expiry and expiry_epoch < current_expiry and not allow_shorten):
        return ActivateResult(False, "SHORTEN_CONFIRM", expiry_epoch, True)

    # 通过全部检查: 序号入消耗集, 授权切换为新码, max_seen 重置为当前时间
    used = used | {serial}
    cfg["license"] = {
        "code": encode_code(sig, payload),
        "used_serials": sorted(used),
        "max_seen_utc": now,
    }
    _save_config(cfg)
    _registry_write(now, used)
    return ActivateResult(
        True, f"激活成功，授权至 {expiry_date_text(expiry_epoch)}", expiry_epoch, False)
