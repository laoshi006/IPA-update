#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPA 解析模块（仅依赖 Python 标准库）。

从 .ipa（本质是 zip）中提取 AltStore / SideStore 软件源需要的元数据：

* ``Payload/<App>.app/Info.plist`` → bundleIdentifier、版本号、build 号、最低系统版本
* Info.plist 中所有 ``*UsageDescription`` → ``appPermissions.privacy``
* Mach-O 代码签名中的 entitlements（含 App Extension）→ ``appPermissions.entitlements``
* App 图标 PNG（尽力而为，Asset Catalog 打包的图标可能取不到）

用法（调试）::

    python scripts/ipa.py path/to/app.ipa
"""

from __future__ import annotations

import argparse
import io
import json
import plistlib
import re
import struct
import sys
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Mach-O / 代码签名常量
# --------------------------------------------------------------------------- #
MH_MAGIC = 0xFEEDFACE
MH_CIGAM = 0xCEFAEDFE
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE
FAT_MAGIC = 0xCAFEBABE

LC_CODE_SIGNATURE = 0x1D

CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_EMBEDDED_ENTITLEMENTS = 0xFADE7171
CSSLOT_ENTITLEMENTS = 5

CPU_TYPE_ARM64 = 0x0100000C

# AltStore 官方文档明确说明：这两个 entitlements 所有 App 都有，无需在源里声明。
# 声明了反而可能被判定为“与 IPA 不一致”而拒绝安装。
IGNORED_ENTITLEMENTS = frozenset(
    {
        "application-identifier",
        "com.apple.developer.team-identifier",
        "com.app.developer.team-identifier",
    }
)

# 超过该大小的可执行文件不解析 entitlements，避免占用过多内存。
MAX_EXECUTABLE_BYTES = 512 * 1024 * 1024

# 捕获 .app 目录的完整前缀（可能带 Payload/），例如 "Payload/C001APK.app"
_APP_INFO_RE = re.compile(r"^((?:[^/]+/)?[^/]+\.app)/Info\.plist$")
_EXT_INFO_RE = re.compile(
    r"^(.+\.app)/(?:PlugIns/[^/]+\.appex|Watch/[^/]+\.app)/Info\.plist$"
)
_ICON_RE = re.compile(r"(?i)^(app_?icon|icon)[^/]*\.png$")


class IPAError(Exception):
    """IPA 无法解析（不是合法 zip、找不到 Info.plist 等）。"""


@dataclass
class IPAInfo:
    """一个 IPA 的解析结果。"""

    bundle_identifier: str
    name: str
    version: str  # CFBundleShortVersionString
    build_version: str  # CFBundleVersion
    min_os_version: Optional[str] = None
    executable_name: str = ""
    privacy: Dict[str, str] = field(default_factory=dict)
    entitlements: List[str] = field(default_factory=list)
    #: "codesign" 解析成功 / "none" 未找到签名（此时不要输出 appPermissions）
    entitlements_source: str = "none"
    icon_name: Optional[str] = None
    icon_data: Optional[bytes] = None
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "bundleIdentifier": self.bundle_identifier,
            "name": self.name,
            "version": self.version,
            "buildVersion": self.build_version,
            "minOSVersion": self.min_os_version,
            "privacy": self.privacy,
            "entitlements": self.entitlements,
            "entitlementsSource": self.entitlements_source,
            "iconName": self.icon_name,
            "warnings": self.warnings,
        }
        return data


# --------------------------------------------------------------------------- #
# plist 读取
# --------------------------------------------------------------------------- #
def _load_plist(data: bytes) -> Dict[str, Any]:
    """解析 plist（自动兼容二进制与 XML 格式），容错处理尾部填充字节。"""
    try:
        obj = plistlib.loads(data)
    except Exception:
        # 某些 entitlements blob 尾部带 NUL 或多余字节，截到 </plist> 再试一次
        start = data.find(b"<?xml")
        end = data.rfind(b"</plist>")
        if start == -1 or end == -1:
            raise
        obj = plistlib.loads(data[start : end + len(b"</plist>")])
    if not isinstance(obj, dict):
        raise IPAError("plist 内容不是字典")
    return obj


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> Optional[bytes]:
    try:
        return zf.read(name)
    except KeyError:
        return None


# --------------------------------------------------------------------------- #
# Mach-O entitlements
# --------------------------------------------------------------------------- #
def _entitlements_from_superblob(f: io.BytesIO, offset: int) -> Optional[Dict[str, Any]]:
    """解析代码签名 SuperBlob，取出 XML 格式的 entitlements（slot 5）。"""
    f.seek(offset)
    head = f.read(12)
    if len(head) < 12:
        return None
    magic, _length, count = struct.unpack(">III", head)
    if magic != CSMAGIC_EMBEDDED_SIGNATURE:
        return None
    index = f.read(8 * count)
    if len(index) < 8 * count:
        return None
    for i in range(count):
        slot_type, slot_offset = struct.unpack_from(">II", index, i * 8)
        if slot_type != CSSLOT_ENTITLEMENTS:
            continue
        f.seek(offset + slot_offset)
        blob_head = f.read(8)
        if len(blob_head) < 8:
            continue
        blob_magic, blob_length = struct.unpack(">II", blob_head)
        if blob_magic != CSMAGIC_EMBEDDED_ENTITLEMENTS or blob_length < 8:
            continue
        payload = f.read(blob_length - 8)
        try:
            return _load_plist(payload)
        except Exception:
            return None
    return None


def _entitlements_from_thin(f: io.BytesIO, base: int) -> Optional[Dict[str, Any]]:
    f.seek(base)
    raw = f.read(4)
    if len(raw) < 4:
        return None
    magic_le = struct.unpack("<I", raw)[0]
    if magic_le in (MH_MAGIC, MH_MAGIC_64):
        endian = "<"
    elif magic_le in (MH_CIGAM, MH_CIGAM_64):
        endian = ">"
    else:
        return None
    is_64 = magic_le in (MH_MAGIC_64, MH_CIGAM_64)
    header_size = 32 if is_64 else 28

    f.seek(base)
    header = f.read(header_size)
    if len(header) < header_size:
        return None
    ncmds = struct.unpack_from(endian + "I", header, 16)[0]
    sizeofcmds = struct.unpack_from(endian + "I", header, 20)[0]
    if sizeofcmds == 0 or sizeofcmds > 16 * 1024 * 1024:
        return None

    commands = f.read(sizeofcmds)
    if len(commands) < sizeofcmds:
        return None

    offset = 0
    for _ in range(ncmds):
        if offset + 8 > sizeofcmds:
            break
        cmd, cmdsize = struct.unpack_from(endian + "II", commands, offset)
        if cmdsize < 8:
            break
        if cmd == LC_CODE_SIGNATURE:
            dataoff, datasize = struct.unpack_from(endian + "II", commands, offset + 8)
            if datasize == 0:
                return None
            return _entitlements_from_superblob(f, base + dataoff)
        offset += cmdsize
    return None


def extract_entitlements(binary: bytes) -> Optional[Dict[str, Any]]:
    """从 Mach-O 可执行文件中提取 entitlements 字典。

    返回 ``None`` 表示没有代码签名（或只有 DER 格式的 entitlements，无法安全解析）。
    """
    f = io.BytesIO(binary)
    raw = f.read(4)
    if len(raw) < 4:
        return None

    big = struct.unpack(">I", raw)[0]
    little = struct.unpack("<I", raw)[0]
    if big == FAT_MAGIC or little == FAT_MAGIC:
        endian = ">" if big == FAT_MAGIC else "<"
        f.seek(4)
        count = struct.unpack(endian + "I", f.read(4))[0]
        if count > 64:
            return None
        arches: List[Tuple[int, int, int]] = []
        for _ in range(count):
            entry = f.read(20)
            if len(entry) < 20:
                break
            cputype, _cpusubtype, offset, size = struct.unpack(endian + "IIII", entry)
            arches.append((cputype, offset, size))
        # 优先 arm64
        arches.sort(key=lambda item: 0 if item[0] == CPU_TYPE_ARM64 else 1)
        for _cputype, offset, _size in arches:
            result = _entitlements_from_thin(f, offset)
            if result is not None:
                return result
        return None

    return _entitlements_from_thin(f, 0)


# --------------------------------------------------------------------------- #
# 图标
# --------------------------------------------------------------------------- #
def _pick_icon(zf: zipfile.ZipFile, app_dir: str, info: Dict[str, Any]) -> Tuple[Optional[str], Optional[bytes]]:
    """在 .app 根目录里挑一张最合适的 PNG 图标。"""
    names = [n for n in zf.namelist() if n.startswith(app_dir + "/")]
    prefix_len = len(app_dir) + 1
    root_pngs = [
        n
        for n in names
        if "/" not in n[prefix_len:] and n.lower().endswith(".png")
    ]

    preferred: List[str] = []
    icons = info.get("CFBundleIcons")
    if isinstance(icons, dict):
        primary = icons.get("CFBundlePrimaryIcon")
        if isinstance(primary, dict):
            preferred.extend(primary.get("CFBundleIconFiles") or [])
    icon_files = info.get("CFBundleIconFiles")
    if isinstance(icon_files, list):
        preferred.extend(icon_files)
    if isinstance(info.get("CFBundleIconFile"), str):
        preferred.append(info["CFBundleIconFile"])

    candidates: List[Tuple[int, int, str]] = []
    for name in root_pngs:
        base = name.rsplit("/", 1)[-1]
        stem = base[:-4]
        score = 0
        if any(stem == p or stem.startswith(p) for p in preferred):
            score += 100
        if _ICON_RE.match(base):
            score += 10
        if "@3x" in base:
            score += 6
        elif "@2x" in base:
            score += 4
        if "~ipad" in base:
            score -= 3
        try:
            size = zf.getinfo(name).file_size
        except KeyError:
            continue
        candidates.append((score, size, name))

    if not candidates:
        return None, None
    candidates.sort(reverse=True)
    best = candidates[0][2]
    data = _read_zip_member(zf, best)
    if not data:
        return None, None
    return best, data


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def parse_ipa(path: str, want_icon: bool = True) -> IPAInfo:
    """解析一个 .ipa 文件并返回 :class:`IPAInfo`。"""
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise IPAError(f"无法打开为 zip：{exc}") from exc

    with zf:
        names = zf.namelist()
        app_info_names = [n for n in names if _APP_INFO_RE.match(n)]
        if not app_info_names:
            raise IPAError("未找到 Payload/*.app/Info.plist")
        app_info_names.sort(key=len)
        info_name = app_info_names[0]
        app_dir = _APP_INFO_RE.match(info_name).group(1)  # type: ignore[union-attr]

        raw_info = _read_zip_member(zf, info_name)
        if raw_info is None:
            raise IPAError(f"读取 {info_name} 失败")
        info = _load_plist(raw_info)

        bundle_id = info.get("CFBundleIdentifier")
        if not bundle_id:
            raise IPAError("Info.plist 缺少 CFBundleIdentifier")

        warnings: List[str] = []
        version = str(info.get("CFBundleShortVersionString") or "").strip()
        build_version = str(info.get("CFBundleVersion") or "").strip()
        if not version:
            version = build_version or "0.0"
            warnings.append("Info.plist 缺少 CFBundleShortVersionString，已回退使用 CFBundleVersion")
        if not build_version:
            build_version = version

        executable = str(info.get("CFBundleExecutable") or "").strip()
        privacy = {
            key: value
            for key, value in info.items()
            if isinstance(key, str)
            and key.endswith("UsageDescription")
            and isinstance(value, str)
        }

        entitlements: set = set()
        entitlements_source = "none"
        targets: List[Tuple[str, str]] = []
        if executable:
            targets.append((f"{app_dir}/{executable}", executable))
        else:
            warnings.append("Info.plist 缺少 CFBundleExecutable，跳过主程序 entitlements 解析")

        for ext_info_name in names:
            match = _EXT_INFO_RE.match(ext_info_name)
            if not match:
                continue
            ext_dir = ext_info_name[: -len("/Info.plist")]
            ext_raw = _read_zip_member(zf, ext_info_name)
            if not ext_raw:
                continue
            try:
                ext_info = _load_plist(ext_raw)
            except Exception:
                continue
            ext_exec = str(ext_info.get("CFBundleExecutable") or "").strip()
            if ext_exec:
                targets.append((f"{ext_dir}/{ext_exec}", ext_exec))

        parsed_any_signature = False
        for member, label in targets:
            try:
                info_entry = zf.getinfo(member)
            except KeyError:
                warnings.append(f"找不到可执行文件 {member}")
                continue
            if info_entry.file_size > MAX_EXECUTABLE_BYTES:
                warnings.append(f"{label} 体积过大，跳过 entitlements 解析")
                continue
            binary = _read_zip_member(zf, member)
            if not binary:
                continue
            try:
                result = extract_entitlements(binary)
            except Exception as exc:  # 解析失败不应导致整体失败
                warnings.append(f"{label} entitlements 解析异常：{exc}")
                continue
            if result is None:
                continue
            parsed_any_signature = True
            entitlements.update(key for key in result.keys() if key not in IGNORED_ENTITLEMENTS)

        if parsed_any_signature:
            entitlements_source = "codesign"
        elif targets:
            warnings.append("未在二进制中找到可解析的代码签名 entitlements")

        icon_name, icon_data = (None, None)
        if want_icon:
            icon_name, icon_data = _pick_icon(zf, app_dir, info)
            if icon_data is None:
                warnings.append("未找到可直接提取的 PNG 图标（可能打包在 Assets.car 中）")

        return IPAInfo(
            bundle_identifier=bundle_id,
            name=str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle_id),
            version=version,
            build_version=build_version,
            min_os_version=(str(info["MinimumOSVersion"]) if info.get("MinimumOSVersion") else None),
            executable_name=executable,
            privacy=privacy,
            entitlements=sorted(entitlements),
            entitlements_source=entitlements_source,
            icon_name=icon_name,
            icon_data=icon_data,
            warnings=warnings,
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="解析 IPA 并输出 JSON 元数据")
    parser.add_argument("ipa", help="IPA 文件路径")
    parser.add_argument("--no-icon", action="store_true", help="不提取图标")
    args = parser.parse_args(argv)

    try:
        info = parse_ipa(args.ipa, want_icon=not args.no_icon)
    except IPAError as exc:
        print(f"解析失败：{exc}", file=sys.stderr)
        return 1

    data = info.to_dict()
    data["iconBytes"] = len(info.icon_data) if info.icon_data else 0
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
