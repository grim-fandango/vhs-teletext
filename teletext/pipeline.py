from collections import defaultdict
from statistics import mode as pymode

import numpy as np

from scipy.stats.mstats import mode
from tqdm import tqdm

from .subpage import Subpage
from .packet import Packet


def check_buffer(mb, pages, subpages, min_rows=0):
    if (len(mb) > min_rows) and mb[0].type == 'header':
        page = mb[0].header.page | (mb[0].mrag.magazine * 0x100)
        if page in pages or (page & 0x7ff) in pages:
            if mb[0].header.subpage in subpages:
                yield sorted(mb, key=lambda p: p.mrag.row)


def packet_squash(packets):
    return Packet(mode(np.stack([p._array for p in packets]), axis=0)[0][0].astype(np.uint8))


def bsdp_squash_format1(packets):
    date = pymode([p.broadcast.format1.date for p in packets])
    hour = min(pymode([p.broadcast.format1.hour for p in packets]), 99)
    minute = min(pymode([p.broadcast.format1.minute for p in packets]), 99)
    second = min(pymode([p.broadcast.format1.second for p in packets]), 99)
    return f'{date} {hour:02d}:{minute:02d}:{second:02d}'


def bsdp_squash_format2(packets):
    day = min(pymode([p.broadcast.format2.day for p in packets]), 99)
    month = min(pymode([p.broadcast.format2.month for p in packets]), 99)
    hour = min(pymode([p.broadcast.format1.hour for p in packets]), 99)
    minute = min(pymode([p.broadcast.format1.minute for p in packets]), 99)
    return f'{month:02d}-{day:02d} {hour:02d}:{minute:02d}'

def paginate(packets, pages=range(0x900), subpages=range(0x3f80), drop_empty=False):

    """Yields packet lists containing contiguous rows."""

    magbuffers = [[],[],[],[],[],[],[],[]]
    for packet in packets:
        mag = packet.mrag.magazine & 0x7
        if packet.type == 'header':
            yield from check_buffer(magbuffers[mag], pages, subpages, 1 if drop_empty else 0)
            magbuffers[mag] = []
        magbuffers[mag].append(packet)
    for mb in magbuffers:
        yield from check_buffer(mb, pages, subpages, 1 if drop_empty else 0)


def subpage_group(packet_lists, threshold, ignore_empty):

    """Group similar subpages."""
    spdict = defaultdict(list)

    for pl in packet_lists:
        if len(pl) > 1:
            subpage = Subpage.from_packets(pl, ignore_empty=ignore_empty)
            group = spdict[(subpage.mrag.magazine, subpage.header.page, subpage.header.subpage)]
            for op in group:
                if threshold == -1:
                    op.append(subpage)
                    break
                d = subpage.diff(op[0])
                if d < threshold:
                    op.append(subpage)
                    break
            else:
                group.append([subpage])

    groups = []
    for group in spdict.values():
        groups.extend(group)
    return groups


def _squash_splist(splist):
    """Frequency-squash a list of Subpages into one."""
    numbers = mode(np.stack([np.clip(sp.numbers, -100, -1) for sp in splist]), axis=0)[0][0].astype(np.int64)
    s = Subpage(numbers=numbers)
    for row in range(29):
        if row in [26, 27, 28]:
            for dc in range(16):
                if s.has_packet(row, dc):
                    packets = [sp.packet(row, dc) for sp in splist if sp.has_packet(row, dc)]
                    arr = np.stack([p[3:] for p in packets])
                    s.packet(row, dc)[:3] = packets[0][:3]
                    if row == 27:
                        s.packet(row, dc)[3:] = mode(arr, axis=0)[0][0].astype(np.uint8)
                    else:
                        t = arr.astype(np.uint32)
                        t = t[:, 0::3] | (t[:, 1::3] << 8) | (t[:, 2::3] << 16)
                        result = mode(t, axis=0)[0][0].astype(np.uint32)
                        s.packet(row, dc)[3::3] = result & 0xff
                        s.packet(row, dc)[4::3] = (result >> 8) & 0xff
                        s.packet(row, dc)[5::3] = (result >> 16) & 0xff
        else:
            if s.has_packet(row):
                packets = [sp.packet(row) for sp in splist if sp.has_packet(row)]
                arr = np.stack([p[2:] for p in packets])
                s.packet(row)[:2] = packets[0][:2]
                s.packet(row)[2:] = mode(arr, axis=0)[0][0].astype(np.uint8)
    return s


def subpage_squash(packet_lists, threshold=-1, min_duplicates=3, ignore_empty=False):

    """Yields squashed subpages."""

    for splist in tqdm(subpage_group(packet_lists, threshold, ignore_empty), unit=' Groups'):
        if len(splist) >= min_duplicates:
            yield _squash_splist(splist)


def _is_valid_subpage(subpage):
    """True if subpage value looks like a real subpage number (not 00:00 or a clock time)."""
    # Valid subpage numbers start at 00:01 and have no hours component (S3/S4 = 0).
    # Clock times have non-zero upper bits (hours field); 0x0000 is not a subpage number.
    return subpage > 0 and (subpage >> 8) == 0


def _content_cluster(subpages, similarity_threshold):
    """Partition subpages into clusters where each member is >= similarity_threshold similar to cluster[0]."""
    clusters = []
    for sp in subpages:
        for cluster in clusters:
            if sp.similarity(cluster[0]) >= similarity_threshold:
                cluster.append(sp)
                break
        else:
            clusters.append([sp])
    return clusters


def subpage_similarity_squash(packet_lists, similarity=0.4, ignore_empty=False):

    """Yields squashed subpages using content-similarity grouping.

    Phase 1: subpages with a valid timecode (00:01+, no hours bits) are grouped
    by timecode then content-clustered. Multi-member clusters are squashed immediately.
    Singletons that cannot be squashed are passed to Phase 2.

    Phase 2: subpages with an invalid timecode (00:00 or clock-time format) plus
    Phase 1 singletons are pooled per page and content-clustered across all subpage
    values. Every resulting cluster is squashed (min-duplicates is not applied).
    """

    page_dict = defaultdict(list)
    for pl in packet_lists:
        if len(pl) > 1:
            sp = Subpage.from_packets(pl, ignore_empty=ignore_empty)
            page_dict[(sp.mrag.magazine, sp.header.page)].append(sp)

    all_groups = []
    for subpages in page_dict.values():
        valid = defaultdict(list)
        invalid = []
        for sp in subpages:
            if _is_valid_subpage(sp.header.subpage):
                valid[sp.header.subpage].append(sp)
            else:
                invalid.append(sp)

        phase2_pool = list(invalid)
        for sp_list in valid.values():
            clusters = _content_cluster(sp_list, similarity)
            for cluster in clusters:
                if len(cluster) > 1:
                    all_groups.append(cluster)
                else:
                    phase2_pool.append(cluster[0])

        if phase2_pool:
            for cluster in _content_cluster(phase2_pool, similarity):
                all_groups.append(cluster)

    for splist in tqdm(all_groups, unit=' Groups'):
        yield _squash_splist(splist)


def to_file(packets, f, format):

    """Write packets to f as format."""

    if format == 'auto':
        format = 'debug' if f.isatty() else 'bytes'
    if f.isatty():
        for p in packets:
            with tqdm.external_write_mode():
                f.write(getattr(p, format))
            yield p
    else:
        for p in packets:
            f.write(getattr(p, format))
            yield p
