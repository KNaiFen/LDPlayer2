"""Annex B access units, fragmented MP4, and the live WebSocket envelope."""

from __future__ import annotations

from dataclasses import dataclass
import re
import struct
from typing import Callable, NamedTuple


LDMP_MAGIC = b"LDMP"
LDMP_INIT, LDMP_KEYFRAME, LDMP_DELTA = 1, 2, 3
_LDMP_HEADER = struct.Struct(">4sBHBI")
_BOX_HEADER = struct.Struct(">I4s")
_START_CODE = re.compile(rb"\x00\x00\x00?\x01")
_BUFFER_LIMIT = 4 * 1024 * 1024
_VCL = (1, 5)


class LdmpPacket(NamedTuple):
    kind: int
    init_gen: int
    seq: int
    payload: memoryview


def pack_ldmp_packet(kind: int, init_gen: int, seq: int, payload: bytes) -> bytes:
    return _LDMP_HEADER.pack(LDMP_MAGIC, kind, init_gen, 0, seq) + payload


def parse_ldmp_packet(data: bytes, *, max_bytes: int = 8 * 1024 * 1024) -> LdmpPacket:
    if not _LDMP_HEADER.size + _BOX_HEADER.size <= len(data) <= max_bytes:
        raise ValueError("invalid LDMP packet length")
    magic, kind, init_gen, flags, seq = _LDMP_HEADER.unpack_from(data)
    if magic != LDMP_MAGIC or kind not in (LDMP_INIT, LDMP_KEYFRAME, LDMP_DELTA) or not init_gen or flags:
        raise ValueError("invalid LDMP header")
    if (seq == 0) != (kind == LDMP_INIT):
        raise ValueError("invalid LDMP sequence number")
    first, required = (b"ftyp", b"moov") if kind == LDMP_INIT else (b"moof", b"mdat")
    offset = _LDMP_HEADER.size
    found_required = False
    while offset < len(data):
        if len(data) - offset < _BOX_HEADER.size:
            raise ValueError("truncated LDMP MP4 box header")
        size, box_type = _BOX_HEADER.unpack_from(data, offset)
        if not _BOX_HEADER.size <= size <= len(data) - offset:
            raise ValueError("invalid LDMP MP4 box size")
        if offset == _LDMP_HEADER.size and box_type != first:
            raise ValueError("unexpected first LDMP MP4 box")
        found_required |= box_type == required
        offset += size
    if not found_required:
        raise ValueError("missing required LDMP MP4 box")
    return LdmpPacket(kind, init_gen, seq, memoryview(data)[_LDMP_HEADER.size:])


class _Bits:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def read(self, count: int) -> int:
        if self.offset + count > len(self.data) * 8:
            raise ValueError("truncated H.264 SPS")
        value = 0
        for index in range(self.offset, self.offset + count):
            value = (value << 1) | ((self.data[index // 8] >> (7 - index % 8)) & 1)
        self.offset += count
        return value

    def ue(self) -> int:
        zeros = 0
        while self.read(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("invalid H.264 SPS Exp-Golomb value")
        return (1 << zeros) - 1 + self.read(zeros)

    def se(self) -> int:
        code = self.ue()
        return (code + 1) // 2 if code % 2 else -(code // 2)


@dataclass(frozen=True)
class SpsInfo:
    profile_idc: int
    constraint_flags: int
    level_idc: int
    width: int
    height: int
    chroma_format_idc: int
    bit_depth_luma_minus8: int
    bit_depth_chroma_minus8: int

    @property
    def codec(self) -> str:
        return f"avc1.{self.profile_idc:02x}{self.constraint_flags:02x}{self.level_idc:02x}"

    @property
    def codec_mime(self) -> str:
        return f'video/mp4; codecs="{self.codec}"'


def parse_sps(sps_nal: bytes) -> SpsInfo:
    if not sps_nal or sps_nal[0] & 0x9F != 7:
        raise ValueError("invalid H.264 SPS NAL")
    bits = _Bits(sps_nal[1:].replace(b"\x00\x00\x03", b"\x00\x00"))
    profile, constraints, level = bits.read(8), bits.read(8), bits.read(8)
    bits.ue()  # seq_parameter_set_id
    chroma_format = 1
    separate_colour_plane = luma_depth = chroma_depth = 0
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135, 144):
        chroma_format = bits.ue()
        if chroma_format > 3:
            raise ValueError("invalid H.264 SPS chroma format")
        if chroma_format == 3:
            separate_colour_plane = bits.read(1)
        luma_depth, chroma_depth = bits.ue(), bits.ue()
        if max(luma_depth, chroma_depth) > 6:
            raise ValueError("invalid H.264 SPS bit depth")
        bits.read(1)  # qpprime_y_zero_transform_bypass_flag
        if bits.read(1):
            for i in range(12 if chroma_format == 3 else 8):
                if bits.read(1):
                    last = scale = 8
                    for _ in range(16 if i < 6 else 64):
                        if scale:
                            scale = (last + bits.se()) % 256
                        last = scale or last
    bits.ue()  # log2_max_frame_num_minus4
    poc_type = bits.ue()
    if poc_type == 0:
        bits.ue()  # log2_max_pic_order_cnt_lsb_minus4
    elif poc_type == 1:
        bits.read(1)
        bits.se()
        bits.se()
        ref_cycle = bits.ue()
        if ref_cycle > 255:
            raise ValueError("invalid H.264 SPS reference picture cycle")
        for _ in range(ref_cycle):
            bits.se()
    elif poc_type != 2:
        raise ValueError("invalid H.264 SPS picture order count type")
    bits.ue()  # max_num_ref_frames
    bits.read(1)  # gaps_in_frame_num_value_allowed_flag
    width, height = (bits.ue() + 1) * 16, (bits.ue() + 1) * 16
    frame_only = bits.read(1)
    if not frame_only:
        bits.read(1)  # mb_adaptive_frame_field_flag
        height *= 2
    bits.read(1)  # direct_8x8_inference_flag
    if bits.read(1):
        left, right, top, bottom = (bits.ue() for _ in range(4))
        chroma_array_type = 0 if separate_colour_plane else chroma_format
        crop_x = 2 if chroma_array_type in (1, 2) else 1
        crop_y = (2 if chroma_array_type == 1 else 1) * (2 - frame_only)
        width -= (left + right) * crop_x
        height -= (top + bottom) * crop_y
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError("H.264 SPS dimensions are outside 1..4096")
    return SpsInfo(profile, constraints, level, width, height, chroma_format, luma_depth, chroma_depth)


@dataclass(frozen=True)
class AccessUnit:
    nals: tuple[bytes, ...]
    is_keyframe: bool
    sps: bytes | None
    pps: bytes | None


def _starts_access_unit(nal_type: int, first_slice: bool) -> bool:
    return nal_type in (7, 8, 9) or (nal_type in _VCL and first_slice)


class AnnexBStreamParser:
    def __init__(self) -> None:
        self._buffer = bytearray()
        self._scan_at = 0
        self._started = False
        self._nals: list[bytes] = []
        self._au_bytes = 0
        self._has_vcl = self._keyframe = False
        self._sps: bytes | None = None
        self._pps: bytes | None = None

    def _finish(self, output: list[AccessUnit]) -> None:
        if self._has_vcl:
            output.append(AccessUnit(tuple(self._nals), self._keyframe, self._sps, self._pps))
            self._nals.clear()
            self._au_bytes = 0
            self._has_vcl = self._keyframe = False

    def _accept(self, nal: bytes, output: list[AccessUnit]) -> None:
        if not nal:
            return
        if len(nal) > _BUFFER_LIMIT:
            raise ValueError("unfinished H.264 NAL exceeds the byte limit")
        nal_type = nal[0] & 31
        if _starts_access_unit(nal_type, len(nal) >= 2 and bool(nal[1] & 0x80)):
            self._finish(output)
        if nal_type == 7:
            self._sps = nal
        elif nal_type == 8:
            self._pps = nal
        elif nal_type == 9:
            self._nals.clear()
            self._au_bytes = 0
        elif nal_type in (1, 5, 6):
            self._au_bytes += len(nal)
            if self._au_bytes > _BUFFER_LIMIT:
                raise ValueError("unfinished H.264 access unit exceeds the byte limit")
            self._nals.append(nal)
            self._has_vcl |= nal_type in _VCL
            self._keyframe |= nal_type == 5

    def feed(self, chunk: bytes) -> list[AccessUnit]:
        self._buffer.extend(chunk)
        output: list[AccessUnit] = []
        start = 0
        for boundary in _START_CODE.finditer(self._buffer, self._scan_at):
            if self._started:
                self._accept(bytes(self._buffer[start:boundary.start()]).rstrip(b"\0"), output)
            self._started = True
            start = boundary.end()
        del self._buffer[:start]
        # Only the final three bytes can begin a delimiter split across reads.
        self._scan_at = max(0, len(self._buffer) - 3)
        if len(self._buffer) > _BUFFER_LIMIT:
            raise ValueError("unfinished H.264 NAL exceeds the byte limit")
        if self._started and self._buffer and _starts_access_unit(
            self._buffer[0] & 31, len(self._buffer) >= 2 and bool(self._buffer[1] & 0x80),
        ):
            self._finish(output)
        return output

    def has_pending_vcl(self) -> bool:
        return self._has_vcl or bool(
            self._started and len(self._buffer) >= 2 and self._buffer[0] & 31 in _VCL
        )

    def flush_pending(self) -> list[AccessUnit]:
        output: list[AccessUnit] = []
        if self._started:
            self._accept(bytes(self._buffer).rstrip(b"\0"), output)
        self._buffer.clear()
        self._scan_at = 0
        self._started = False
        self._finish(output)
        return output


def _box(kind: bytes, *parts: bytes) -> bytes:
    return _BOX_HEADER.pack(_BOX_HEADER.size + sum(map(len, parts)), kind) + b"".join(parts)


def _full_box(kind: bytes, version_flags: int, *parts: bytes) -> bytes:
    return _box(kind, struct.pack(">I", version_flags), *parts)


_IDENTITY_MATRIX = struct.pack(">9I", 65536, 0, 0, 0, 65536, 0, 0, 0, 0x40000000)


class Fmp4Muxer:
    timescale = 90_000
    default_sample_duration = 3_750
    min_sample_duration = 1_500
    max_sample_duration = 15_000

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self.parameter_sets: tuple[bytes, bytes] | None = None
        self.init_gen = 0
        self.sequence_number = 0
        self.base_media_decode_time = 0
        self._clock = clock
        self._last_clock: float | None = None
        self._last_pts_ticks: int | None = None

    def update_init(self, sps: bytes, pps: bytes) -> tuple[int, str, int, int, bytes] | None:
        if (sps, pps) == self.parameter_sets:
            return None
        if not (1 <= len(sps) <= 65535 and 1 <= len(pps) <= 65535 and pps[0] & 0x9F == 8):
            raise ValueError("invalid H.264 parameter set")
        info = parse_sps(sps)
        width, height = info.width, info.height
        avcc = (
            bytes((1, info.profile_idc, info.constraint_flags, info.level_idc, 0xFF, 0xE1))
            + struct.pack(">H", len(sps)) + sps + b"\x01" + struct.pack(">H", len(pps)) + pps
        )
        if info.profile_idc in (100, 110, 122, 144):
            avcc += bytes((0xFC | info.chroma_format_idc, 0xF8 | info.bit_depth_luma_minus8,
                           0xF8 | info.bit_depth_chroma_minus8, 0))
        avc1 = _box(
            b"avc1", b"\0" * 6, struct.pack(">H", 1), b"\0" * 16,
            struct.pack(">HHIIIH", width, height, 65536 * 72, 65536 * 72, 0, 1),
            b"\0" * 32, struct.pack(">Hh", 24, -1), _box(b"avcC", avcc),
        )
        stbl = _box(
            b"stbl", _full_box(b"stsd", 0, struct.pack(">I", 1), avc1),
            _full_box(b"stts", 0, b"\0" * 4), _full_box(b"stsc", 0, b"\0" * 4),
            _full_box(b"stsz", 0, b"\0" * 8), _full_box(b"stco", 0, b"\0" * 4),
        )
        dinf = _box(b"dinf", _full_box(b"dref", 0, struct.pack(">I", 1), _full_box(b"url ", 1)))
        minf = _box(b"minf", _full_box(b"vmhd", 1, b"\0" * 8), dinf, stbl)
        mdia = _box(
            b"mdia", _full_box(b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, self.timescale, 0, 0x55C4, 0)),
            _full_box(b"hdlr", 0, b"\0" * 4, b"vide", b"\0" * 12, b"VideoHandler\0"), minf,
        )
        tkhd = _full_box(
            b"tkhd", 7, struct.pack(">5I", 0, 0, 1, 0, 0), b"\0" * 16, _IDENTITY_MATRIX,
            struct.pack(">2I", width << 16, height << 16),
        )
        mvhd = _full_box(
            b"mvhd", 0, struct.pack(">5IH", 0, 0, self.timescale, 0, 65536, 256),
            b"\0" * 10, _IDENTITY_MATRIX, b"\0" * 24, struct.pack(">I", 2),
        )
        mvex = _box(b"mvex", _full_box(b"trex", 0, struct.pack(">5I", 1, 1, self.default_sample_duration, 0, 0)))
        init = _box(b"ftyp", b"isom", struct.pack(">I", 0), b"isomiso5avc1") + _box(
            b"moov", mvhd, _box(b"trak", tkhd, mdia), mvex,
        )
        self.parameter_sets = (sps, pps)
        self.init_gen = self.init_gen % 65535 + 1
        self._last_clock = None
        return self.init_gen, info.codec_mime, width, height, init

    def mux_access_unit(self, au: AccessUnit, *, pts_ticks: int | None = None) -> bytes:
        if self.parameter_sets is None or (au.sps, au.pps) != self.parameter_sets:
            raise ValueError("H.264 access unit has no matching MP4 init")
        sample = b"".join(struct.pack(">I", len(nal)) + nal for nal in au.nals if nal[0] & 31 in (1, 5, 6))
        duration = self.default_sample_duration
        if pts_ticks is not None:
            requested = max(0, int(pts_ticks))
            if self._last_pts_ticks is None:
                decode_time = requested
                self._last_pts_ticks = requested
            else:
                delta = max(0, requested - self._last_pts_ticks)
                duration = min(max(delta, self.min_sample_duration), self.max_sample_duration)
                decode_time = self.base_media_decode_time
                self._last_pts_ticks = max(self._last_pts_ticks, requested)
            self.base_media_decode_time = decode_time + duration
        else:
            if self._clock is not None:
                now = self._clock()
                if self._last_clock is not None:
                    elapsed_ticks = int(round(max(0.0, now - self._last_clock) * self.timescale))
                    duration = min(max(elapsed_ticks, self.min_sample_duration), self.max_sample_duration)
                self._last_clock = now
            decode_time = self.base_media_decode_time
            self._last_pts_ticks = decode_time
            self.base_media_decode_time += duration
        self.sequence_number += 1
        mfhd = _full_box(b"mfhd", 0, struct.pack(">I", self.sequence_number))
        tfhd = _full_box(b"tfhd", 0x020000, struct.pack(">I", 1))
        tfdt = _full_box(b"tfdt", 0x01000000, struct.pack(">Q", decode_time))
        # moof/traf headers, trun header/full-box/sample fields, then the mdat header.
        data_offset = len(mfhd) + len(tfhd) + len(tfdt) + 8 + 8 + 32 + 8
        flags = 0x02000000 if au.is_keyframe else 0x01010000
        trun = _full_box(
            b"trun", 0x000701, struct.pack(">IiIII", 1, data_offset, duration, len(sample), flags),
        )
        return _box(b"moof", mfhd, _box(b"traf", tfhd, tfdt, trun)) + _box(b"mdat", sample)
