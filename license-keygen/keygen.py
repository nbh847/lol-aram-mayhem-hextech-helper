"""海克斯助手激活码签发工具 (卖方专用)。

私钥/公钥/签发台账只存放在 license-keygen/ 目录, 已被 .gitignore 排除,
永不入库、不进发布包。设计见 docs/license-design.md。

用法 (项目根目录, 使用项目 .venv 的 Python):
  python license-keygen/keygen.py --genkey                          # 仅第一次
  python license-keygen/keygen.py --until 2026-12-31 --note 客户A    # 签发
  python license-keygen/keygen.py --verify XXXXX-XXXXX-...          # 发码前自验
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from nacl.signing import SigningKey

KEYGEN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(KEYGEN_DIR.parent))

from scripts.license_core import (  # noqa: E402
    ANCHOR_DATE,
    ANCHOR_EPOCH,
    PUBLIC_KEY_HEX,
    date_to_days,
    days_to_date,
    decode_code,
    encode_code,
    expiry_date_text,
    expiry_epoch_from_days,
    normalize_code_input,
    pack_payload,
    unpack_payload,
    verify_signature,
)

PRIVATE_KEY_FILE = KEYGEN_DIR / "private.key"
PUBLIC_KEY_FILE = KEYGEN_DIR / "public.key"
LEDGER_FILE = KEYGEN_DIR / "issued.jsonl"


def cmd_genkey(args):
    if PRIVATE_KEY_FILE.exists() and not args.force:
        print("❌ private.key 已存在。确要重签请先备份并删除旧文件, 或加 --force 覆盖。")
        print("   注意: 换钥后已发出的激活码全部失效, 并须同步更新 license_core.py 公钥。")
        return 1
    signing_key = SigningKey.generate()
    private_hex = signing_key.encode().hex()
    public_hex = signing_key.verify_key.encode().hex()
    PRIVATE_KEY_FILE.write_text(private_hex, encoding="ascii")
    PUBLIC_KEY_FILE.write_text(public_hex, encoding="ascii")
    print("✅ 密钥对已生成:")
    print(f"   私钥 (绝密, 丢失=全部已发码作废): {PRIVATE_KEY_FILE}")
    print(f"   公钥: {PUBLIC_KEY_FILE}")
    _warn_if_pubkey_mismatch(public_hex)
    return 0


def _warn_if_pubkey_mismatch(public_hex):
    if public_hex != PUBLIC_KEY_HEX.strip():
        print("⚠ license_core.py 内的 PUBLIC_KEY_HEX 与当前私钥不匹配!")
        print("  请把下面这一行公钥更新进 scripts/license_core.py:")
        print(f'PUBLIC_KEY_HEX = "{public_hex}"')


def load_signing_key():
    if not PRIVATE_KEY_FILE.exists():
        print("❌ 未找到 private.key, 请先执行 --genkey 生成密钥对。")
        return None
    try:
        return SigningKey(bytes.fromhex(PRIVATE_KEY_FILE.read_text(encoding="ascii").strip()))
    except ValueError:
        print("❌ private.key 内容不是合法 hex, 文件可能已损坏。")
        return None


def _last_ledger_serial():
    if not LEDGER_FILE.exists():
        return -1
    last = -1
    with LEDGER_FILE.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                last = max(last, int(json.loads(line)["serial"]))
            except (ValueError, KeyError, json.JSONDecodeError):
                continue
    return last


def cmd_issue(args):
    signing_key = load_signing_key()
    if signing_key is None:
        return 1
    _warn_if_pubkey_mismatch(signing_key.verify_key.encode().hex())

    try:
        expiry_date = datetime.strptime(args.until, "%Y-%m-%d").date()
    except ValueError:
        print(f"❌ 到期日格式无效: {args.until!r} (需要 YYYY-MM-DD)")
        return 1
    today = datetime.now().date()
    if expiry_date < today:
        print(f"❌ 到期日 {expiry_date} 早于今天, 请检查日期。")
        return 1

    issue_days = date_to_days(today)
    expiry_days = date_to_days(expiry_date)
    # serial 取签发时刻秒数 (自锚点), 天然唯一; 与台账末行比较防同秒重复
    serial = max(int(time.time()) - ANCHOR_EPOCH, _last_ledger_serial() + 1)
    payload = pack_payload(serial, issue_days, expiry_days)
    sig = signing_key.sign(payload).signature
    code = encode_code(sig, payload)

    # 发码前自验: 解码 + 验签 + 载荷解析必须完全还原
    check_sig, check_payload = decode_code(code)
    if not verify_signature(check_sig, check_payload) or unpack_payload(check_payload) != unpack_payload(payload):
        print("❌ 自验失败, 未签发。请检查 license_core.py 公钥与私钥是否配套。")
        return 1

    with LEDGER_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "serial": serial,
            "until": args.until,
            "note": args.note,
            "issued_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "code": code,
        }, ensure_ascii=False) + "\n")

    valid_days = (expiry_epoch_from_days(expiry_days) - int(time.time())) // 86400
    print(f"✅ 签发成功 (serial={serial}, ledger={LEDGER_FILE.name})")
    print(f"   到期日: {expiry_date} (北京时间当日全天可用, 次日 00:00 锁定)")
    print(f"   距到期约 {max(valid_days, 0)} 天")
    print("   激活码 (整段复制发送给买家):")
    print(code)
    return 0


def cmd_verify(args):
    code = normalize_code_input(args.code)
    try:
        sig, payload = decode_code(code)
        info = unpack_payload(payload)
    except ValueError as exc:
        print(f"❌ 码无效: {exc}")
        return 1
    if not verify_signature(sig, payload):
        print("❌ 验签失败: 码被篡改或与本机公钥不配套。")
        return 1
    expiry_epoch = expiry_epoch_from_days(info["expiry_days"])
    expired = "已过期" if expiry_epoch <= time.time() else "有效"
    print(f"✅ 验签通过 ({expired})")
    print(f"   serial={info['serial']}  签发日={days_to_date(info['issue_days'])}  "
          f"到期日={expiry_date_text(expiry_epoch)}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="海克斯助手激活码签发工具")
    parser.add_argument("--genkey", action="store_true", help="首次生成密钥对")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有私钥")
    parser.add_argument("--until", help="到期日, YYYY-MM-DD (北京时间当日全天可用)")
    parser.add_argument("--note", default="", help="备注 (买家标识, 仅写入本机台账)")
    parser.add_argument("--verify", metavar="CODE", help="自验一枚激活码")
    args = parser.parse_args()

    if args.genkey:
        return cmd_genkey(args)
    if args.verify:
        return cmd_verify(args)
    if args.until:
        return cmd_issue(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
