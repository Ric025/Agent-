"""测试用：按 [MS-CFB] 写一个 OLE 复合文件（.doc/.xls/.msg 的外壳）。

    ole_bytes({"流的名字": b"内容", "存储的名字": {"里面的流": b"…", "再一层存储": {…}}})

和 Office、Outlook 写出来的一样：512 字节的扇区；小于 4096 字节的流放进"迷你流"（64 字节一格），大的走普通扇区；
每个存储的孩子用"右兄弟"串成一串（读的一方只按左、右、孩子三个指针走，不依赖排序）。"""
import struct

SECTOR, MINI, CUTOFF = 512, 64, 4096
END, FREE, FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD


def _pad(data, size):
    return data + b"\0" * (-len(data) % size)


def ole_bytes(tree, cutoff=CUTOFF):
    entries = [{"name": "Root Entry", "kind": 5, "child": FREE, "right": FREE, "data": b""}]

    def add(children, parent):
        prev = None
        for name, value in children.items():
            entry = {"name": name, "kind": 1 if isinstance(value, dict) else 2, "child": FREE, "right": FREE,
                     "data": b"" if isinstance(value, dict) else bytes(value)}
            entries.append(entry)
            index = len(entries) - 1
            if prev is None:
                entries[parent]["child"] = index
            else:
                entries[prev]["right"] = index
            prev = index
            if isinstance(value, dict):
                add(value, index)
    add(tree, 0)

    sectors, fat = [], []                               # 普通扇区的内容和它们的链

    def chain(data):
        """把一段数据放进普通扇区，返回起始扇区号。"""
        if not data:
            return END
        data = _pad(data, SECTOR)
        first = len(sectors)
        count = len(data) // SECTOR
        for i in range(count):
            sectors.append(data[i * SECTOR: (i + 1) * SECTOR])
            fat.append(first + i + 1 if i + 1 < count else END)
        return first

    mini, minifat = b"", []
    for entry in entries[1:]:
        if entry["kind"] != 2:
            entry["start"], entry["size"] = 0, 0
            continue
        data = entry["data"]
        entry["size"] = len(data)
        if not data:
            entry["start"] = END
        elif len(data) < cutoff:
            first = len(minifat)
            count = -(-len(data) // MINI)
            minifat += [first + i + 1 if i + 1 < count else END for i in range(count)]
            mini += _pad(data, MINI)
            entry["start"] = first
        else:
            entry["start"] = chain(data)
    entries[0]["start"], entries[0]["size"] = chain(mini), len(mini)
    minifat_start = chain(struct.pack("<%dI" % len(minifat), *minifat)) if minifat else END
    minifat_count = -(-len(minifat) * 4 // SECTOR)

    directory = b""
    for entry in entries:
        name = (entry["name"] + "\0").encode("utf-16-le")
        directory += (_pad(name, 64)[:64] + struct.pack("<HBBIII", len(name), entry["kind"], 1, FREE, entry["right"], entry["child"])
                      + b"\0" * 36 + struct.pack("<IQ", entry["start"] if entry["start"] != END or entry["kind"] != 1 else 0,
                                                 entry["size"]))
    dir_start = chain(_pad(directory, SECTOR))

    per = SECTOR // 4
    fat_count = 1
    while (len(fat) + fat_count + per - 1) // per > fat_count:
        fat_count += 1
    fat_first = len(sectors)
    fat += [FATSECT] * fat_count
    fat += [FREE] * (fat_count * per - len(fat))
    for i in range(fat_count):
        sectors.append(struct.pack("<%dI" % per, *fat[i * per: (i + 1) * per]))
    assert fat_count <= 109
    header = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0" * 6
              + struct.pack("<IIIIIIII", 0, fat_count, dir_start, 0, cutoff, minifat_start, minifat_count, END) + struct.pack("<I", 0)
              + struct.pack("<109I", *([fat_first + i for i in range(fat_count)] + [FREE] * (109 - fat_count))))
    assert len(header) == SECTOR
    return header + b"".join(sectors)


def msg_props(header, *entries):
    """.msg 的 __properties_version1.0：header 是这一层的头长；entries 是 (属性号, 类型, 8 字节以内的值)。"""
    out = b"\0" * header
    for pid, typ, value in entries:
        out += struct.pack("<HHI", typ, pid, 6) + _pad(value, 8)[:8]
    return out


def u16(text):
    return text.encode("utf-16-le")
