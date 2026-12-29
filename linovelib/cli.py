import argparse
import re


def choose_volumes(volumes, selected):
    if selected == "all":
        return list(volumes)
    order = list(selected)
    result = []
    for idx in order:
        if idx < 1 or idx > len(volumes):
            raise ValueError(f"卷号 {idx} 超出范围（共有 {len(volumes)} 卷）")
        result.append(volumes[idx - 1])
    return result


def volume_title_number(volume, book_title):
    """从卷标题中取「实际卷号」：书名后面的开头数字（兼容「29 Unital…」「第29卷」「8.5 短篇集」）。"""
    title = volume.title or ""
    rest = title.split(book_title, 1)[1] if book_title and book_title in title else title
    m = re.match(r"^\s*第?\s*(\d+(?:\.\d+)?)\s*(?:卷|部)?", rest)
    if m:
        return m.group(1)
    m = re.search(r"第\s*(\d+(?:\.\d+)?)\s*卷", rest)
    return m.group(1) if m else None


def _norm_volume_number(num):
    s = str(num).strip()
    return s.rstrip("0").rstrip(".") if "." in s else s


def choose_volumes_by_numbers(volumes, wanted_numbers, book_title):
    """按卷标题里的实际卷号选卷，避免目录中夹有 BD 特典/同人志/短篇时位置号偏移。

    返回以卷标题数字匹配的 Volume 列表（按请求顺序，去重）；找不到时抛 ValueError。
    """
    picked, seen, missing = [], set(), []
    for wanted in wanted_numbers:
        target = _norm_volume_number(wanted)
        matched = [v for v in volumes
                   if _norm_volume_number(volume_title_number(v, book_title) or "") == target]
        if not matched:
            missing.append(str(wanted))
            continue
        for v in matched:
            key = id(v)
            if key not in seen:
                seen.add(key)
                picked.append(v)
    if missing:
        raise ValueError(
            f"按标题卷号未找到：{', '.join(missing)}"
            f"（本作可按 --volumes 用目录位置 1-{len(volumes)} 选择）")
    return picked


def choose_volumes_smart(volumes, wanted_numbers, book_title):
    """手填卷号的智能解析：优先按卷标题里的实际卷号匹配，找不到再按目录位置。

    用于 WPF 手填「卷号」框：输入 29 对《刀剑神域》选中实际第 29 卷（目录位置 32）；
    输入 32 因没有标题卷号 32，则回退为目录位置 32（仍是第 29 卷）；特典/短篇等
    无数字卷号仍可通过目录位置或点卷行下载。"""
    picked, seen, missing = [], set(), []
    for wanted in wanted_numbers:
        target = _norm_volume_number(wanted)
        matched = [v for v in volumes
                   if _norm_volume_number(volume_title_number(v, book_title) or "") == target]
        if not matched and str(wanted).isdigit():
            idx = int(str(wanted))
            if 1 <= idx <= len(volumes):
                matched = [volumes[idx - 1]]
        if not matched:
            missing.append(str(wanted))
            continue
        for v in matched:
            key = id(v)
            if key not in seen:
                seen.add(key)
                picked.append(v)
    if missing:
        raise ValueError(
            f"卷号未找到：{', '.join(missing)}"
            f"（可按实际卷号或目录位置 1-{len(volumes)} 重试）")
    return picked


def parse_volume_number_spec(spec):
    """解析 --volume-numbers：逗号分隔；整数区间 a-b；也支持 8.5 这类小数卷号。"""
    if not spec:
        return []
    out = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            out.extend(str(x) for x in range(lo, hi + 1))
        elif re.fullmatch(r"\d+(?:\.\d+)?", part):
            out.append(part)
        else:
            raise ValueError(f"无法解析卷号：{part!r}")
    return list(dict.fromkeys(out))


def build_parsed_args(argv):
    p = argparse.ArgumentParser(prog="linovelib", description="linovelib 小说下载并生成 EPUB")
    p.add_argument("--novel", help="小说编号，如 3095")
    p.add_argument("--name", help="小说书名（站点搜索优先，失败会提示改用编号）")
    p.add_argument("--volumes", help="选择卷（从 1 开始；支持逗号与 '-' 区间，"
                                     "如 1,3,5 或 1-3,5 或 1-3,6-8）")
    p.add_argument("--volume-numbers",
                   help="按卷标题里的实际卷号选择（如 29 或 8.5；支持逗号与 '-' 区间）。"
                        "目录夹有特典/短篇导致位置号与卷号不一致时用它，例如刀剑神域 29")
    p.add_argument("--volume-smart",
                   help="手填卷号的智能解析：先按卷标题实际卷号匹配，找不到再按目录位置；"
                        "供 WPF 手填卷号使用（如刀剑神域 29 → 实际第29卷，32 → 目录位置32）")
    p.add_argument("--vol", dest="volumes_short", choices=["all"], help="下载全部卷")
    p.add_argument("--out", help="输出 epub 路径。默认每下一卷就合成该卷到 "
                                 "download/小说/<小说标题>/；多卷可选再合并整本")
    p.add_argument("--delay", type=float, default=0.4, help="请求间隔秒（默认 0.4）")
    p.add_argument("--no-interactive", action="store_true",
                   help="未指定 --vol/--volumes 时，不弹交互并默认下载全部卷")
    p.add_argument("--merge", action="store_true",
                   help="多卷时额外生成一份「整本合并」的 EPUB（默认逐卷边下边出；不再询问）")
    p.add_argument("--force", action="store_true",
                   help="目标 EPUB 已存在时仍重新下载并覆盖（默认检测到已存在则跳过，所有下载方式均适用）")
    p.add_argument("--reference",
                   help="正版参考 EPUB 路径（仅作【下载后的外部顺序校正/核对】用，不参与下载过程，"
                        "不自动生效、不跨卷）。下载本身始终为参考无关的 Fisher-Yates 反洗牌。")
    return p.parse_args(argv)
