"""
Unit tests for MacHuna header builder and format constants.

Run with:  /opt/homebrew/bin/python3.12 -m pytest test_machuna.py -v
       or: /opt/homebrew/bin/python3.12 -m unittest test_machuna -v
"""

import json
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, '.')
import machuna as m


# ── helpers ───────────────────────────────────────────────────────────────────

def _unpack(fmt, hdr, offset):
    size = struct.calcsize(fmt)
    return struct.unpack(fmt, hdr[offset:offset + size])[0]

def _make_header(**kwargs):
    defaults = dict(
        source_filename='test_source.mov',
        clip_name='testclip',
        width=1920,
        height=1080,
        frame_count=25,
        plane_size=4147200,       # 1920 * 1080 * (10/8 padded) typical v210 size
        video_standard='1080p50',
        fps=50.0,
    )
    defaults.update(kwargs)
    return m.build_sws_header(**defaults)


# ── Format table consistency ───────────────────────────────────────────────────

class TestFormatTables(unittest.TestCase):
    """Checks that VIDEO_STANDARDS, FORMAT_VARIANTS, FORMAT_VARIANT_FPS,
    and FORMAT_VARIANT_DISPLAY are all internally consistent."""

    def test_every_standard_has_format_variant(self):
        for std in m.VIDEO_STANDARDS:
            self.assertIn(std, m.FORMAT_VARIANTS,
                f"'{std}' is in VIDEO_STANDARDS but missing from FORMAT_VARIANTS")

    def test_every_format_variant_value_has_fps(self):
        for std, variant in m.FORMAT_VARIANTS.items():
            self.assertIn(variant, m.FORMAT_VARIANT_FPS,
                f"FORMAT_VARIANTS['{std}'] = 0x{variant:02x} has no entry in FORMAT_VARIANT_FPS")

    def test_every_format_variant_value_has_display_name(self):
        for std, variant in m.FORMAT_VARIANTS.items():
            self.assertIn(variant, m.FORMAT_VARIANT_DISPLAY,
                f"FORMAT_VARIANTS['{std}'] = 0x{variant:02x} has no entry in FORMAT_VARIANT_DISPLAY")

    def test_format_variant_values_are_unique(self):
        variants = list(m.FORMAT_VARIANTS.values())
        self.assertEqual(len(variants), len(set(variants)),
            "Two different standards share the same FORMAT_VARIANTS value — reverse lookups will be ambiguous")

    def test_interlaced_standards_have_interlaced_flag(self):
        interlaced = [s for s in m.VIDEO_STANDARDS if 'i' in s]
        for std in interlaced:
            code = m.VIDEO_STANDARDS[std]
            self.assertTrue(code & 0x8000,
                f"'{std}' looks interlaced but 0x8000 flag is not set in VIDEO_STANDARDS (code=0x{code:04x})")

    def test_progressive_standards_lack_interlaced_flag(self):
        progressive = [s for s in m.VIDEO_STANDARDS if 'p' in s]
        for std in progressive:
            code = m.VIDEO_STANDARDS[std]
            self.assertFalse(code & 0x8000,
                f"'{std}' looks progressive but 0x8000 flag IS set in VIDEO_STANDARDS (code=0x{code:04x})")

    def test_fps_values_are_plausible(self):
        valid = {23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0}
        for variant, fps in m.FORMAT_VARIANT_FPS.items():
            self.assertIn(fps, valid,
                f"FORMAT_VARIANT_FPS[0x{variant:02x}] = {fps} is not a recognised frame rate")


# ── Header fixed fields ────────────────────────────────────────────────────────

class TestHeaderFixedFields(unittest.TestCase):

    def setUp(self):
        self.hdr = _make_header()

    def test_header_is_512_bytes(self):
        self.assertEqual(len(self.hdr), 512)

    def test_magic_bytes(self):
        self.assertEqual(self.hdr[0x00:0x10], m.SWS_MAGIC)

    def test_version_string(self):
        ver = m.SWS_VERSION
        self.assertEqual(self.hdr[0xEC:0xEC + len(ver)], ver)

    def test_copyright_string(self):
        c = m.SWS_COPYRIGHT
        self.assertEqual(self.hdr[0x108:0x108 + len(c)], c)

    def test_header_size_field(self):
        self.assertEqual(_unpack('>I', self.hdr, 0x19C), 512)

    def test_play_rate_is_one(self):
        rate = _unpack('>f', self.hdr, 0x1B0)
        self.assertAlmostEqual(rate, 1.0, places=5)


# ── Header variable fields ─────────────────────────────────────────────────────

class TestHeaderVariableFields(unittest.TestCase):

    def test_width_written_correctly(self):
        hdr = _make_header(width=1280, height=720, video_standard='720p50', fps=50.0)
        self.assertEqual(_unpack('>I', hdr, 0x190), 1280)

    def test_height_fill_and_key_written_correctly(self):
        hdr = _make_header(width=1280, height=720, video_standard='720p50', fps=50.0)
        self.assertEqual(_unpack('>I', hdr, 0x194), 720)
        self.assertEqual(_unpack('>I', hdr, 0x198), 720)

    def test_plane_size_written_correctly(self):
        hdr = _make_header(plane_size=9999)
        self.assertEqual(_unpack('>I', hdr, 0x1A0), 9999)

    def test_frame_count_written_correctly(self):
        hdr = _make_header(frame_count=100)
        self.assertEqual(_unpack('>I', hdr, 0x1A4), 100)

    def test_source_filename_in_header(self):
        hdr = _make_header(source_filename='myclip.mov')
        stored = hdr[0x20:0x20 + len(b'myclip.mov')]
        self.assertEqual(stored, b'myclip.mov')

    def test_source_filename_truncated_at_63_chars(self):
        long_name = 'A' * 100
        hdr = _make_header(source_filename=long_name)
        stored = hdr[0x20:0x20 + 63]
        self.assertEqual(stored, b'A' * 63)

    # The clip name a Kahuna lists starts at 0x0FC. Read there the way the desk
    # reads it: up to the first null. K-Watch (952/953/951.SWS, 9.7 Release 5)
    # and Kahuna Manager both write it at 0x0FC with 0x0FB left zero; MacHuna
    # wrote it at 0x0FB until 2026-10-28, and a PC tester's Kahuna listed every
    # name without its first letter ("Lower_Third" as "ower_Third").
    @staticmethod
    def _desk_name(hdr):
        return bytes(hdr[0xFC:0x108]).split(b'\0')[0]

    def test_clip_name_in_header(self):
        hdr = _make_header(clip_name='myclip')
        self.assertEqual(self._desk_name(hdr), b'myclip')

    def test_clip_name_first_letter_kept(self):
        hdr = _make_header(clip_name='Lower_Third')
        self.assertEqual(self._desk_name(hdr), b'Lower_Third')
        self.assertEqual(hdr[0xFB], 0, "0x0FB is zero in K-Watch's and Kahuna Manager's files")

    def test_clip_name_truncated_at_11_chars(self):
        hdr = _make_header(clip_name='ABCDEFGHIJKLMNO')
        self.assertEqual(self._desk_name(hdr), b'ABCDEFGHIJK')
        self.assertEqual(hdr[0x107], 0, "an 11-character name keeps its null before 0x108")

    def test_clip_name_leaves_its_neighbours(self):
        hdr = _make_header(clip_name='ABCDEFGHIJKLMNO')
        self.assertEqual(bytes(hdr[0x108:0x108 + len(m.SWS_COPYRIGHT)]), m.SWS_COPYRIGHT)
        ver = bytes(hdr[0xEC:0xFB]).split(b'\0')[0]
        self.assertEqual(ver, m.SWS_VERSION.split(b'\0')[0])


class TestSwsDescription(unittest.TestCase):
    """Release 2, item 10: the name a Kahuna lists (0x0FC, 11 characters) can
    be typed per row, mixed case and spaces kept, as K-Watch and Kahuna
    Manager write it; on every SWS route. Left empty it is the row's own name
    cut to 11, on every route (David, 2026-10-29): a sequence wrote its first
    frame's name ("PROMO3_60_000") and a still "4_1_000"."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='swsdesc_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        quiet = lambda *a: None

        def run(*args):
            subprocess.run([ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        cls.p = {}
        cls.p['clip'] = os.path.join(cls.tmp, 'KNOCKOUT_WIPE.mov')
        run('-f', 'lavfi', '-i', 'testsrc2=s=64x36:r=50,trim=end_frame=2', '-c:v', 'prores_ks',
            '-profile:v', '3', '-pix_fmt', 'yuv422p10le', cls.p['clip'])
        cls.p['still'] = os.path.join(cls.tmp, 'LOGO_BUG.png')
        Image.fromarray(np.full((36, 64, 3), 90, np.uint8), 'RGB').save(cls.p['still'])
        sd = os.path.join(cls.tmp, 'seq'); os.makedirs(sd)
        nd = os.path.join(cls.tmp, 'MYFOLDER'); os.makedirs(nd)
        for n in range(2):
            Image.fromarray(np.full((36, 64, 3), 90 + n, np.uint8), 'RGB').save(
                os.path.join(sd, f'PROMO3_60_{n + 1:04d}.tga'))
            Image.fromarray(np.full((36, 64, 3), 90 + n, np.uint8), 'RGB').save(
                os.path.join(nd, f'{n + 1:04d}.tga'))
        cls.p['seq'] = sorted(os.path.join(sd, f) for f in os.listdir(sd))
        cls.p['numbers'] = sorted(os.path.join(nd, f) for f in os.listdir(nd))
        d = os.path.join(cls.tmp, 'sws'); os.makedirs(d)
        m.convert_clip(cls.p['clip'], 12, d, video_standard='1080p50', log=quiet)
        cls.p['sws'] = os.path.join(d, '12.SWS')
        d = os.path.join(cls.tmp, 'eif'); os.makedirs(d)
        cls.p['eif'] = m.convert_clip_to_eif(cls.p['clip'], d, log=quiet, out_name='0001',
                                             description='Weather Intro')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _name(self, route, description=None):
        d = tempfile.mkdtemp(dir=self.tmp)
        quiet = lambda *a: None
        kw = {'description': description} if description is not None else {}
        if route == 'clip':
            m.convert_clip(self.p['clip'], 1, d, video_standard='1080p50', log=quiet, **kw)
        elif route == 'still':
            m.convert_still(self.p['still'], 4, d, video_standard='1080p50', log=quiet, **kw)
        elif route in ('seq', 'numbers'):
            m.convert_tga_sequence(self.p[route], 1, d, '1080p50', log=quiet, write_log=False, **kw)
        elif route == 'sws':
            m.convert_sws_to_sws(self.p['sws'], 1, d, '1080p50', log=quiet, **kw)
        else:
            m.convert_eif_to_sws(self.p['eif'], 1, d, video_standard='1080p50', log=quiet, **kw)
        out = [os.path.join(d, f) for f in os.listdir(d) if f.endswith('.SWS')][0]
        with open(out, 'rb') as f:
            hdr = f.read(512)
        self.assertEqual(hdr[0xFB], 0)
        return bytes(hdr[0xFC:0x108]).split(b'\0')[0].decode('ascii')

    def test_a_typed_description_on_every_route(self):
        for route in ('clip', 'still', 'seq', 'sws', 'eif'):
            with self.subTest(route=route):
                self.assertEqual(self._name(route, 'Lower Third'), 'Lower Third')
                self.assertEqual(self._name(route, 'A much longer name'), 'A much long')

    def test_empty_is_the_rows_own_name_cut_to_11(self):
        # 2.9.1 (Swift decision 71): an SWS source keeps its own listed name,
        # and a name taken from a longer one ends at a whole word.
        for route, want in (('clip', 'KNOCKOUT_WI'), ('still', 'LOGO_BUG'), ('seq', 'PROMO3_60'),
                            ('numbers', 'MYFOLDER'), ('sws', 'KNOCKOUT_WI'), ('eif', 'WEATHER')):
            with self.subTest(route=route):
                self.assertEqual(self._name(route), want)
                self.assertEqual(self._name(route, '   '), want, 'spaces alone are empty')


class TestSwsDeskNameAndDescription(TestSwsDescription):
    """2.9.1 (Swift decision 71, found at a Kahuna 2026-10-31): a Kahuna shows
    two fields for an SWS, Name (0x0FC, 11) and Description (0x020, of which
    it shows 32). 2.9.0 wrote the typed text as the Name only, and 0x020 was
    always the source's file name with its ending. Now 0x020 is the row's
    description (typed, or the row's own name without an ending), and the
    Name, unless typed, comes from it: its first 11 characters, ending at a
    whole word. An SWS source keeps its own two."""

    def _both(self, route, description=None, desk_description=None):
        d = tempfile.mkdtemp(dir=self.tmp)
        quiet = lambda *a: None
        kw = {}
        if description is not None:
            kw['description'] = description
        if desk_description is not None:
            kw['desk_description'] = desk_description
        if route == 'clip':
            m.convert_clip(self.p['clip'], 1, d, video_standard='1080p50', log=quiet, **kw)
        elif route == 'still':
            m.convert_still(self.p['still'], 4, d, video_standard='1080p50', log=quiet, **kw)
        elif route in ('seq', 'numbers'):
            m.convert_tga_sequence(self.p[route], 1, d, '1080p50', log=quiet, write_log=False, **kw)
        elif route == 'sws':
            m.convert_sws_to_sws(self.p['sws'], 1, d, '1080p50', log=quiet, **kw)
        else:
            m.convert_eif_to_sws(self.p['eif'], 1, d, video_standard='1080p50', log=quiet, **kw)
        out = [os.path.join(d, f) for f in os.listdir(d) if f.endswith('.SWS')][0]
        with open(out, 'rb') as f:
            hdr = f.read(512)
        name = bytes(hdr[0xFC:0x108]).split(b'\0')[0].decode('ascii')
        desc = bytes(hdr[0x20:0xEB]).split(b'\0')[0].decode('ascii')
        return name, desc

    def test_the_name_ends_at_a_whole_word(self):
        for text, want in (('Home team line-up, first half', 'Home team'),
                           ('Full time score', 'Full time'), ('Lower Third Home', 'Lower Third'),
                           ('LOWER_THIRD_HOME', 'LOWER_THIRD'), ('KNOCKOUT_WIPE', 'KNOCKOUT_WI'),
                           ('Short', 'Short'), ('A verylongword', 'A verylongw'),
                           ('Exactly 11c', 'Exactly 11c'), ('  padded  ', 'padded')):
            with self.subTest(text=text):
                self.assertEqual(m._sws_desk_name_from(text), want)

    def test_left_alone_both_come_from_the_rows_own_name_without_an_ending(self):
        for route, want in (('clip', ('KNOCKOUT_WI', 'KNOCKOUT_WIPE')),
                            ('still', ('LOGO_BUG', 'LOGO_BUG')),
                            ('seq', ('PROMO3_60', 'PROMO3_60')),
                            ('numbers', ('MYFOLDER', 'MYFOLDER')),
                            ('sws', ('KNOCKOUT_WI', 'KNOCKOUT_WIPE')),
                            ('eif', ('WEATHER', 'WEATHER INTRO'))):
            with self.subTest(route=route):
                self.assertEqual(self._both(route), want)

    def test_a_typed_description_leaves_the_name_as_it_was(self):
        """David's test (2026-11-01): Source name, then Desk name, then
        Description. A typed description does not change the Name."""
        for route, name in (('clip', 'KNOCKOUT_WI'), ('still', 'LOGO_BUG'), ('seq', 'PROMO3_60'),
                            ('sws', 'KNOCKOUT_WI'), ('eif', 'WEATHER')):
            with self.subTest(route=route):
                self.assertEqual(self._both(route, desk_description='Home team line-up, first half'),
                                 (name, 'Home team line-up, first half'))

    def test_a_typed_name_and_description_are_kept_apart(self):
        for route in ('clip', 'still', 'seq', 'sws', 'eif'):
            with self.subTest(route=route):
                self.assertEqual(self._both(route, description='FT SCORE',
                                            desk_description='Full time score, both teams'),
                                 ('FT SCORE', 'Full time score, both teams'))

    def test_the_description_holds_32(self):
        self.assertEqual(self._both('clip', desk_description='x' * 40)[1], 'x' * 32)
        self.assertEqual(self._both('clip', desk_description='   ')[1], 'KNOCKOUT_WIPE',
                         'spaces alone are empty')

    def test_an_sws_source_keeps_its_own_two(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        m.convert_clip(self.p['clip'], 7, d, video_standard='1080p50', log=lambda *a: None,
                       description='Own name', desk_description='Its own description')
        src = os.path.join(d, '7.SWS')
        out = tempfile.mkdtemp(dir=self.tmp)
        m.convert_sws_to_sws(src, 1, out, '1080p50', log=lambda *a: None)
        with open(os.path.join(out, '1.SWS'), 'rb') as f:
            hdr = f.read(512)
        self.assertEqual(bytes(hdr[0xFC:0x108]).split(b'\0')[0], b'Own name')
        self.assertEqual(bytes(hdr[0x20:0xEB]).split(b'\0')[0], b'Its own description')
        self.assertEqual(m.sws_desk_fields(src), ('Own name', 'Its own description'))

    def test_an_old_machuna_sws_keeps_its_whole_name(self):
        """MacHuna wrote the name at 0x0FB until v1.19.0, so 0x0FC holds it
        without its first letter ("LIP50P"). Its own name is read from 0x0FB."""
        src = os.path.join(tempfile.mkdtemp(dir=self.tmp), '50.SWS')
        shutil.copy(self.p['sws'], src)
        with open(src, 'r+b') as f:
            f.seek(0xFB); f.write(b'CLIP50P'.ljust(12, b'\0'))
        self.assertEqual(m.sws_desk_fields(src)[0], 'CLIP50P')


# ── Video standard codes in header ────────────────────────────────────────────

class TestVideoStandardCodes(unittest.TestCase):

    def _fps_for(self, std):
        return m.FORMAT_VARIANT_FPS[m.FORMAT_VARIANTS[std]]

    def test_standard_code_at_0x188(self):
        for std, expected_code in m.VIDEO_STANDARDS.items():
            fps = self._fps_for(std)
            hdr = _make_header(video_standard=std, fps=fps)
            actual = _unpack('>I', hdr, 0x188)
            self.assertEqual(actual, expected_code,
                f"0x188 wrong for '{std}': got 0x{actual:04x}, expected 0x{expected_code:04x}")

    def test_format_variant_at_0x18c(self):
        for std, expected_variant in m.FORMAT_VARIANTS.items():
            fps = self._fps_for(std)
            hdr = _make_header(video_standard=std, fps=fps)
            actual = _unpack('>I', hdr, 0x18C)
            self.assertEqual(actual, expected_variant,
                f"0x18C wrong for '{std}': got 0x{actual:02x}, expected 0x{expected_variant:02x}")


# ── has_key flag ───────────────────────────────────────────────────────────────

class TestHasKeyFlag(unittest.TestCase):

    def test_has_key_true_sets_play_count(self):
        hdr = _make_header(frame_count=50, has_key=True)
        self.assertEqual(_unpack('>I', hdr, 0x1A8), 50)

    def test_has_key_false_zeros_play_count(self):
        hdr = _make_header(frame_count=50, has_key=False)
        self.assertEqual(_unpack('>I', hdr, 0x1A8), 0)

    def test_has_key_true_sets_0x1b4(self):
        plane_size = 4147200
        frame_count = 25
        hdr = _make_header(plane_size=plane_size, frame_count=frame_count, has_key=True)
        expected = (plane_size * frame_count + 512) // 32
        self.assertEqual(_unpack('>I', hdr, 0x1B4), expected)

    def test_has_key_false_zeros_0x1b4(self):
        hdr = _make_header(has_key=False)
        self.assertEqual(_unpack('>I', hdr, 0x1B4), 0)


# ── auto_play / loop_play flags ────────────────────────────────────────────────

class TestPlaybackFlags(unittest.TestCase):

    def test_auto_play_sets_bit(self):
        hdr = _make_header(auto_play=True)
        code = _unpack('>I', hdr, 0x188)
        self.assertTrue(code & 0x04, "auto_play bit (0x04) not set in 0x188")

    def test_loop_play_sets_bit(self):
        hdr = _make_header(loop_play=True)
        code = _unpack('>I', hdr, 0x188)
        self.assertTrue(code & 0x08, "loop_play bit (0x08) not set in 0x188")

    def test_no_flags_by_default(self):
        hdr = _make_header()
        code = _unpack('>I', hdr, 0x188)
        self.assertFalse(code & 0x04, "auto_play bit set when it shouldn't be")
        self.assertFalse(code & 0x08, "loop_play bit set when it shouldn't be")

    def test_both_flags_together(self):
        hdr = _make_header(auto_play=True, loop_play=True)
        code = _unpack('>I', hdr, 0x188)
        self.assertTrue(code & 0x04)
        self.assertTrue(code & 0x08)


# ── Audio fields ───────────────────────────────────────────────────────────────

class TestAudioFields(unittest.TestCase):

    def test_file_size_over_4gb_wraps_as_kwatch_writes_it(self):
        """K-Watch's 962 (one 5.5 GB file) says 1,249,993,216 at 0x1CC: the
        size wrapped at 4 GB. MacHuna capped it at 0xFFFFFFFF until v1.13.1."""
        hdr = _make_header(plane_size=5529600, frame_count=500, has_key=True,
                           has_audio=True, fps=50.0, video_standard='1080p50',
                           audio_samples=480000)
        self.assertEqual(_unpack('>I', hdr, 0x1CC), 1249993216)

    def test_no_audio_zeros_all_audio_fields(self):
        hdr = _make_header(has_audio=False)
        self.assertEqual(_unpack('>I', hdr, 0x1C0), 0,  "audio sample count should be 0")
        self.assertEqual(_unpack('>I', hdr, 0x1E8), 0,  "audio offset should be 0")
        self.assertEqual(_unpack('>I', hdr, 0x1EC), 0,  "audio format flag should be 0")

    def test_has_audio_sets_the_sample_count(self):
        """0x1C0 (uint32) is the total number of audio samples - K-Watch wrote
        81,600 for KNOCKOUT and 192,000 for a 4 s probe, and a Kahuna plays only
        that many (2026-10-09). MacHuna wrote a constant 0x1680 at 0x1C2, so the
        desk played the first 5,760 samples of every clip."""
        hdr = _make_header(has_audio=True, frame_count=85, fps=50.0)
        self.assertEqual(_unpack('>I', hdr, 0x1C0), 85 * 960)
        hdr = _make_header(has_audio=True, frame_count=10, fps=25.0, video_standard='1080p25')
        self.assertEqual(_unpack('>I', hdr, 0x1C0), 10 * 1920)

    def test_has_audio_sets_format_flag(self):
        hdr = _make_header(has_audio=True)
        self.assertEqual(_unpack('>I', hdr, 0x1EC), 0x03000000)

    def test_has_audio_sets_nonzero_offset(self):
        hdr = _make_header(has_audio=True)
        self.assertGreater(_unpack('>I', hdr, 0x1E8), 0)

    def test_audio_offset_is_after_video_planes(self):
        plane_size  = 4147200
        frame_count = 25
        hdr = _make_header(plane_size=plane_size, frame_count=frame_count,
                           has_key=True, has_audio=True)
        planes_size  = plane_size * frame_count * 2   # fill + key
        expected_offset = (512 + planes_size) // 32
        self.assertEqual(_unpack('>I', hdr, 0x1E8), expected_offset)

    def test_file_size_field_includes_audio(self):
        plane_size  = 100_000
        frame_count = 10
        fps         = 25.0
        samples_per_frame    = round(48000 / fps)
        audio_bytes_per_frame = samples_per_frame * 2 * 16
        audio_data_size      = audio_bytes_per_frame * frame_count
        planes_size          = plane_size * frame_count * 2
        expected_total = 512 + planes_size + audio_data_size
        hdr = _make_header(plane_size=plane_size, frame_count=frame_count,
                           has_key=True, has_audio=True, fps=fps)
        stored = _unpack('>I', hdr, 0x1CC)
        self.assertEqual(stored, expected_total & 0xFFFFFFFF)


# ── Progressive→interlaced rate decision (Fix 9(a)) ────────────────────────────

class TestPToIFieldMap(unittest.TestCase):
    """_p_to_i_field_map decides how a progressive source maps onto an interlaced
    standard: weave at the field (double) rate; keep each frame whole (PsF) at the
    frame rate; block any other rate, so a p→i conversion never silently changes
    the playback speed."""

    WEAVE = 'tinterlace=mode=interleave_top'

    def test_double_rate_weaves(self):
        # Source at the field rate (2× the interlaced frame rate) — genuine 50Hz
        # interlaced motion. This is the confirmed, unchanged behaviour.
        for fps, std in [(50.0, '1080i50'), (59.94, '1080i5994'), (60.0, '1080i60')]:
            self.assertEqual(m._p_to_i_field_map(fps, std), self.WEAVE,
                             f'{fps} → {std} should weave')

    def test_same_rate_is_psf(self):
        # Source at the interlaced FRAME rate: weaving pairs would halve it and
        # double the speed, so each frame is kept whole instead, both fields
        # from one picture (PsF). Blocked until engine v1.19.0 (decision 67).
        for fps, std in [(25.0, '1080i50'), (29.97, '1080i5994'), (30.0, '1080i60')]:
            for fo in ('TFF', 'BFF'):
                self.assertEqual(m._p_to_i_field_map(fps, std, field_order=fo), '',
                                 f'{fps} → {std} ({fo}) should be kept frame for frame')

    def test_cross_rate_blocks(self):
        # Rates that are neither the frame nor the field rate need standards
        # conversion MacHuna does not do.
        for fps, std in [(24.0, '1080i50'), (23.976, '1080i5994'),
                         (50.0, '1080i60'), (30.0, '1080i50')]:
            with self.assertRaises(ValueError, msg=f'{fps} → {std} must block'):
                m._p_to_i_field_map(fps, std)

    def test_near_rate_within_tolerance_weaves(self):
        # 59.94 and 60 are broadcast-equivalent field rates — the 0.5fps tolerance
        # treats them as a match either way.
        self.assertEqual(m._p_to_i_field_map(59.94, '1080i60'), self.WEAVE)
        self.assertEqual(m._p_to_i_field_map(60.0, '1080i5994'), self.WEAVE)

    def test_field_order_defaults_to_tff(self):
        # Fix 10 added the field_order parameter. Every pre-existing caller omits it
        # and must keep the hardware-confirmed TFF weave byte-for-byte.
        self.assertEqual(m._p_to_i_field_map(50.0, '1080i50'), self.WEAVE)
        self.assertEqual(m._p_to_i_field_map(50.0, '1080i50', field_order='TFF'),
                         self.WEAVE)

    def test_bff_weaves_bottom_field_first(self):
        # Fix 10: the Sony TGA path passes the UI toggle through to here.
        self.assertEqual(m._p_to_i_field_map(50.0, '1080i50', field_order='BFF'),
                         'tinterlace=mode=interleave_bottom')

    def test_field_order_does_not_defeat_the_rate_guard(self):
        # Choosing BFF must not turn a blocked cross-rate source into an allowed
        # one — the speed guard is independent of which field leads.
        for fo in ('TFF', 'BFF'):
            with self.assertRaises(ValueError, msg=f'24→1080i50 must block ({fo})'):
                m._p_to_i_field_map(24.0, '1080i50', field_order=fo)

    def test_cross_rate_message_says_what_to_do(self):
        # The one refusal left (another rate; the same-rate one became PsF in
        # v1.19.0) must be actionable, not a bare exception.
        try:
            m._p_to_i_field_map(24.0, '1080i50')
            self.fail('expected ValueError')
        except ValueError as e:
            self.assertIn('1080i50', str(e))
            self.assertIn('convert the source to 50p', str(e))


class TestIToPFilter(unittest.TestCase):
    """Fix 9(b): _i_to_p_filter decides how an interlaced source maps onto a
    progressive standard. Bob-deinterlacing doubles the frame count, which is only
    correct when the target is exactly double the source frame rate; every other
    pairing needs an fps resample or the clip plays at the wrong speed."""

    def test_double_rate_target_bobs_without_resample(self):
        # Target is exactly 2x the source frame rate — bobbing lands on it exactly,
        # so no resample should be appended.
        for src_fps, std in [(25.0, '1080p50'), (29.97, '1080p5994'), (30.0, '1080p60')]:
            self.assertEqual(m._i_to_p_filter(src_fps, std), 'yadif=mode=send_field',
                             f'{src_fps} → {std} should bob with no resample')

    def test_same_rate_target_drops_fields_without_resample(self):
        # Target equals the source frame rate — one frame out per frame in.
        self.assertEqual(m._i_to_p_filter(25.0, '1080p25'), 'yadif=mode=send_frame')

    def test_cross_rate_up_appends_resample(self):
        # The Fix 9(b) bug: bobbing 25fps gives 50, but the target is 60/59.94.
        self.assertEqual(m._i_to_p_filter(25.0, '1080p60'),
                         'yadif=mode=send_field,fps=60:round=up')
        self.assertEqual(m._i_to_p_filter(25.0, '1080p5994'),
                         'yadif=mode=send_field,fps=60000/1001:round=up')
        # Bobbing 29.97 gives 59.94, but the target is 50 — resample down.
        self.assertEqual(m._i_to_p_filter(29.97, '1080p50'),
                         'yadif=mode=send_field,fps=50:round=up')

    def test_cross_rate_down_appends_resample(self):
        # Target below the source frame rate: send_frame keeps the source count,
        # which would run slow at the target rate, so it must resample too.
        self.assertEqual(m._i_to_p_filter(29.97, '1080p25'),
                         'yadif=mode=send_frame,fps=25:round=up')
        self.assertEqual(m._i_to_p_filter(30.0, '1080p25'),
                         'yadif=mode=send_frame,fps=25:round=up')

    def test_5994_and_60_treated_as_equivalent(self):
        # Broadcast-equivalent rates must not trigger a pointless resample —
        # same 0.5fps tolerance as _p_to_i_field_map.
        self.assertEqual(m._i_to_p_filter(30.0, '1080p5994'), 'yadif=mode=send_field')
        self.assertEqual(m._i_to_p_filter(29.97, '1080p60'), 'yadif=mode=send_field')

    def test_parity_injected_only_when_asked(self):
        # Concat-of-stills callers must pass parity (no field metadata in the
        # stream); real-video callers must not, so yadif reads the stream's flags.
        self.assertEqual(m._i_to_p_filter(25.0, '1080p50', parity='tff'),
                         'yadif=mode=send_field:parity=tff')
        self.assertEqual(m._i_to_p_filter(25.0, '1080p60', parity='bff'),
                         'yadif=mode=send_field:parity=bff,fps=60:round=up')
        self.assertNotIn('parity', m._i_to_p_filter(25.0, '1080p50'))

    def test_every_interlaced_to_progressive_pairing_lands_on_target(self):
        # Sweep every real i→p pairing and assert the filter chain accounts for the
        # target rate: either bobbing/dropping already lands on it, or an fps
        # resample to it is present. This is the property the bug violated.
        interlaced = {'1080i50': 25.0, '1080i5994': 29.97, '1080i60': 30.0}
        for src_std, src_fps in interlaced.items():
            for out_std in ('1080p25', '1080p50', '1080p5994', '1080p60'):
                vf = m._i_to_p_filter(src_fps, out_std)
                target = m.FORMAT_VARIANT_FPS[m.FORMAT_VARIANTS[out_std]]
                produced = src_fps * 2 if 'send_field' in vf else src_fps
                if abs(produced - target) > 0.5:
                    self.assertIn(f'fps={m._fps_expr(target)}', vf,
                                  f'{src_std} → {out_std} needs a resample to {target}')
                else:
                    self.assertNotIn('fps=', vf,
                                     f'{src_std} → {out_std} should need no resample')


class TestEifFpsResample(unittest.TestCase):
    """Fix 14: a clip converted to EIF must have as many frames as its header
    rate (25/50) needs for the clip's real length, or the K-Frame plays it at
    the wrong speed. Measured on real conversions - the old version of this
    test captured the ffmpeg argument, which decision H replaced."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_every_source_rate_keeps_its_length(self):
        import subprocess
        from fractions import Fraction as F
        for rate, want_fps in (('24000/1001', 25), ('25', 25), ('30000/1001', 25), ('30', 25),
                               ('50', 50), ('60000/1001', 50), ('60', 50)):
            with self.subTest(rate=rate):
                src = os.path.join(self.tmp, rate.replace('/', '_') + '.mov')
                n = 9
                subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                                f'testsrc=size=192x108:rate={rate}', '-frames:v', str(n),
                                '-c:v', 'prores_ks', src], check=True)
                eif = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None,
                                            out_name=rate.replace('/', '_'))
                h = m.EIFHeader(eif)
                self.assertEqual(h.fps, want_fps)
                self.assertLessEqual(abs(h.frame_count / h.fps - float(n / F(rate))), 1 / h.fps)


# ── Bespoke per-item output IDs ────────────────────────────────────────────────

class TestBespokeNormalise(unittest.TestCase):
    """normalise_bespoke_value: what counts as a usable ID."""

    def test_number_in_range(self):
        self.assertEqual(m.normalise_bespoke_value('7', m.BESPOKE_MODE_SWS), 7)
        self.assertEqual(m.normalise_bespoke_value(' 42 ', m.BESPOKE_MODE_EIF), 42)
        self.assertEqual(m.normalise_bespoke_value('9999', m.BESPOKE_MODE_SWS), 9999)

    def test_number_blank_or_out_of_range(self):
        for bad in ('', '   ', '0', '10000', 'abc', '1.5', '-3', None):
            self.assertIsNone(m.normalise_bespoke_value(bad, m.BESPOKE_MODE_SWS), bad)

    def test_sony_name_four_alnum_uppercased(self):
        self.assertEqual(m.normalise_bespoke_value('wipe', m.BESPOKE_MODE_SONY), 'WIPE')
        self.assertEqual(m.normalise_bespoke_value(' bg01 ', m.BESPOKE_MODE_SONY), 'BG01')

    def test_sony_name_rejected(self):
        for bad in ('', 'ABC', 'ABCDE', 'AB-1', 'AB 1', None):
            self.assertIsNone(m.normalise_bespoke_value(bad, m.BESPOKE_MODE_SONY), bad)

    def test_output_names(self):
        self.assertEqual(m.bespoke_output_name(7, m.BESPOKE_MODE_SWS), '7.SWS')
        self.assertEqual(m.bespoke_output_name(7, m.BESPOKE_MODE_EIF), '0007.eif')
        self.assertEqual(m.bespoke_output_name('WIPE', m.BESPOKE_MODE_SONY), 'WIPE')


class TestBespokeValidation(unittest.TestCase):
    """validate_bespoke_ids: blank/range, in-batch duplicates, destination clashes.

    Every failure blocks — there is no overwrite path — so each test asserts
    both that a problem is reported and that the offending item is named.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    # -- valid batches --

    def test_valid_numbers_pass(self):
        entries = [('clip_a.mov', '1'), ('clip_b.mov', '2'), ('clip_c.mov', '9999')]
        self.assertEqual(m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest), [])

    def test_valid_sony_names_pass(self):
        entries = [('clip_a.mov', 'WIPE'), ('clip_b.mov', 'bg01')]
        self.assertEqual(m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SONY, self.dest), [])

    # -- blank / out of range --

    def test_blank_field_blocks_and_names_item(self):
        entries = [('clip_a.mov', '3'), ('clip_b.mov', '')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('clip_b.mov', problems[0])
        self.assertNotIn('clip_a.mov', problems[0])

    def test_out_of_range_number_blocks(self):
        entries = [('clip_a.mov', '0'), ('clip_b.mov', '10000'), ('clip_c.mov', '5')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('clip_a.mov', problems[0])
        self.assertIn('clip_b.mov', problems[0])

    def test_short_sony_name_blocks(self):
        entries = [('clip_a.mov', 'AB'), ('clip_b.mov', 'GOOD')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SONY, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('clip_a.mov', problems[0])

    # -- duplicates within the batch --

    def test_duplicate_numbers_block(self):
        entries = [('clip_a.mov', '4'), ('clip_b.mov', '4'), ('clip_c.mov', '5')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('clip_a.mov', problems[0])
        self.assertIn('clip_b.mov', problems[0])
        self.assertNotIn('clip_c.mov', problems[0])

    def test_duplicate_numbers_ignore_leading_zeros(self):
        entries = [('clip_a.mov', '7'), ('clip_b.mov', '007')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_EIF, self.dest)
        self.assertEqual(len(problems), 1)

    def test_duplicate_sony_names_block_case_insensitively(self):
        entries = [('clip_a.mov', 'WIPE'), ('clip_b.mov', 'wipe')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SONY, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('clip_a.mov', problems[0])
        self.assertIn('clip_b.mov', problems[0])

    # -- collisions with the destination folder --

    def test_existing_sws_file_blocks(self):
        Path(self.dest, '3.SWS').write_bytes(b'x')
        entries = [('clip_a.mov', '3'), ('clip_b.mov', '4')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('3.SWS', problems[0])
        self.assertIn('clip_a.mov', problems[0])

    def test_existing_split_sws_folder_blocks(self):
        # A >4GB SWS is written as a folder called <N>.SWS, not a file.
        Path(self.dest, '12.SWS').mkdir()
        entries = [('clip_a.mov', '12')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('split-file folder', problems[0])
        self.assertIn('12.SWS', problems[0])

    def test_existing_eif_slot_blocks(self):
        Path(self.dest, '0004.eif').write_bytes(b'x')
        entries = [('clip_a.mov', '4'), ('clip_b.mov', '5')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_EIF, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('0004.eif', problems[0])

    def test_existing_sony_folder_blocks(self):
        Path(self.dest, 'WIPE').mkdir()
        entries = [('clip_a.mov', 'wipe'), ('clip_b.mov', 'BG01')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SONY, self.dest)
        self.assertEqual(len(problems), 1)
        self.assertIn('WIPE', problems[0])
        self.assertIn('clip_a.mov', problems[0])

    def test_unrelated_files_do_not_block(self):
        Path(self.dest, '3.SWS').write_bytes(b'x')
        entries = [('clip_a.mov', '4'), ('clip_b.mov', '5')]
        self.assertEqual(m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest), [])

    def test_missing_destination_folder_skips_collision_check(self):
        entries = [('clip_a.mov', '1')]
        self.assertEqual(
            m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS,
                                   os.path.join(self.dest, 'not_created_yet')), [])

    # -- all three at once --

    def test_all_three_problems_reported_together(self):
        Path(self.dest, '9.SWS').write_bytes(b'x')
        entries = [('clip_a.mov', ''), ('clip_b.mov', '2'),
                   ('clip_c.mov', '2'), ('clip_d.mov', '9')]
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest)
        self.assertEqual(len(problems), 3)


class TestMergeInputTypes(unittest.TestCase):
    """merge_input_types: which selections can be combined by "Add to List"."""

    def test_first_selection_takes_the_incoming_type(self):
        self.assertEqual(m.merge_input_types(None, 'from_sws'), 'from_sws')

    def test_same_type_is_unchanged(self):
        for t in ('to_sws_only', 'mov_only', 'from_sws', 'from_eif', 'mixed_eif_sws'):
            self.assertEqual(m.merge_input_types(t, t), t)

    def test_mov_widens_to_to_sws_only_when_mixed_with_other_media(self):
        self.assertEqual(m.merge_input_types('mov_only', 'to_sws_only'), 'to_sws_only')
        self.assertEqual(m.merge_input_types('to_sws_only', 'mov_only'), 'to_sws_only')

    def test_sws_plus_eif_becomes_mixed(self):
        self.assertEqual(m.merge_input_types('from_sws', 'from_eif'), 'mixed_eif_sws')
        self.assertEqual(m.merge_input_types('from_eif', 'from_sws'), 'mixed_eif_sws')
        self.assertEqual(m.merge_input_types('mixed_eif_sws', 'from_sws'), 'mixed_eif_sws')

    def test_encoding_and_extracting_cannot_be_combined(self):
        for a, b in (('to_sws_only', 'from_sws'), ('from_sws', 'mov_only'),
                     ('mov_only', 'from_eif'), ('mixed_eif_sws', 'to_sws_only')):
            self.assertIsNone(m.merge_input_types(a, b), f'{a}+{b}')

    def test_unknown_type_is_rejected(self):
        self.assertIsNone(m.merge_input_types('to_sws_only', 'mixed_error'))
        self.assertIsNone(m.merge_input_types('mixed_error', 'to_sws_only'))


class TestBespokeRowIssues(unittest.TestCase):
    """bespoke_row_issues: the per-row codes that mark fields in the panel.

    Index-aligned with the rows, so the GUI can flag exactly the fields that
    need attention rather than only naming them in the dialog.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_all_good_rows_are_none(self):
        entries = [('a.mov', '1'), ('b.mov', '2')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest),
                         [None, None])

    def test_only_the_offending_rows_are_flagged(self):
        entries = [('a.mov', '1'), ('b.mov', ''), ('c.mov', '3')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest),
                         [None, m.BESPOKE_ISSUE_INVALID, None])

    def test_both_halves_of_a_duplicate_are_flagged(self):
        entries = [('a.mov', '4'), ('b.mov', '5'), ('c.mov', '4')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest),
                         [m.BESPOKE_ISSUE_DUPLICATE, None, m.BESPOKE_ISSUE_DUPLICATE])

    def test_collision_row_is_flagged(self):
        Path(self.dest, '7.SWS').write_bytes(b'x')
        entries = [('a.mov', '6'), ('b.mov', '7')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest),
                         [None, m.BESPOKE_ISSUE_EXISTS])

    def test_split_folder_collision_is_flagged(self):
        Path(self.dest, '8.SWS').mkdir()
        self.assertEqual(m.bespoke_row_issues([('a.mov', '8')], m.BESPOKE_MODE_SWS, self.dest),
                         [m.BESPOKE_ISSUE_EXISTS])

    def test_a_replaceable_name_is_not_a_collision(self):
        # Decision 68: a row converted again after a setting changed replaces
        # the file IT made, this session, untouched - the app names exactly
        # those. Anything else of a name in the destination still collides.
        Path(self.dest, '7.SWS').write_bytes(b'x')
        Path(self.dest, '9.SWS').write_bytes(b'x')
        entries = [('a.mov', '7'), ('b.mov', '9')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest,
                                              replaceable=['7.SWS']),
                         [None, m.BESPOKE_ISSUE_EXISTS])
        problems = m.validate_bespoke_ids(entries, m.BESPOKE_MODE_SWS, self.dest, replaceable=['7.SWS'])
        self.assertEqual(len(problems), 1)
        self.assertIn('9.SWS', problems[0])
        self.assertNotIn('7.SWS', problems[0])

    def test_replaceable_does_not_excuse_a_duplicate(self):
        Path(self.dest, '7.SWS').write_bytes(b'x')
        entries = [('a.mov', '7'), ('b.mov', '7')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest,
                                              replaceable=['7.SWS']),
                         [m.BESPOKE_ISSUE_DUPLICATE, m.BESPOKE_ISSUE_DUPLICATE])

    def test_duplicate_wins_over_collision_on_the_same_row(self):
        # Both are the same edit to fix, and "duplicate" is the more specific
        # thing to tell the user about.
        Path(self.dest, '3.SWS').write_bytes(b'x')
        entries = [('a.mov', '3'), ('b.mov', '3')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SWS, self.dest),
                         [m.BESPOKE_ISSUE_DUPLICATE, m.BESPOKE_ISSUE_DUPLICATE])

    def test_sony_names_flagged_the_same_way(self):
        Path(self.dest, 'WIPE').mkdir()
        entries = [('a.mov', 'ABC'), ('b.mov', 'wipe'), ('c.mov', 'GOOD')]
        self.assertEqual(m.bespoke_row_issues(entries, m.BESPOKE_MODE_SONY, self.dest),
                         [m.BESPOKE_ISSUE_INVALID, m.BESPOKE_ISSUE_EXISTS, None])

    def test_codes_stay_aligned_with_every_row(self):
        entries = [('a.mov', str(i)) for i in range(1, 8)]
        self.assertEqual(len(m.bespoke_row_issues(entries, m.BESPOKE_MODE_EIF, self.dest)), 7)

    def test_hint_column_is_wide_enough_for_every_issue_text(self):
        # The panel is measured once at rebuild; a mark wider than the reserved
        # column would be clipped (the v1.6.17 truncation bug).
        longest = max(len(t) for pair in (("needs a name", "needs a number"),
                                          ("duplicate name", "duplicate number"),
                                          ("already in use", "already in use"))
                      for t in pair)
        self.assertGreaterEqual(m._BESPOKE_HINT_WIDTH, longest)


if __name__ == '__main__':
    unittest.main(verbosity=2)


# ── update check ──────────────────────────────────────────────────────────────
#
# These decide whether somebody is told to go and download software, so they are
# worth covering properly. The network fetch itself is not unit tested; the
# parsing and comparison around it are.

class TestParseVersion(unittest.TestCase):

    def test_plain_three_part(self):
        self.assertEqual(m.parse_version('1.6.21'), (1, 6, 21, 0))

    def test_short_forms_pad_out(self):
        self.assertEqual(m.parse_version('1.7'), m.parse_version('1.7.0'))
        self.assertEqual(m.parse_version('2'), (2, 0, 0, 0))

    def test_whitespace_tolerated(self):
        self.assertEqual(m.parse_version('  1.6.21  '), (1, 6, 21, 0))

    def test_rejects_anything_it_cannot_read_exactly(self):
        for bad in ('1.7.0-beta1', 'v1.7.0', '1.7.0a', '1..7', '1.7.', '', '   ',
                    'one.seven', '1.7.0.0.0', None, 1.7, ['1', '7']):
            with self.subTest(bad=bad):
                self.assertIsNone(m.parse_version(bad))


class TestIsUpdateAvailable(unittest.TestCase):

    def test_newer_patch_is_an_update(self):
        self.assertTrue(m.is_update_available('1.6.22', '1.6.21'))

    def test_newer_minor_beats_a_bigger_patch_number(self):
        # plain string comparison gets this wrong: '1.7.0' sorts below '1.6.21'
        self.assertTrue(m.is_update_available('1.7.0', '1.6.21'))

    def test_same_version_is_not_an_update(self):
        self.assertFalse(m.is_update_available('1.6.21', '1.6.21'))

    def test_older_is_never_an_update(self):
        # a rolled-back or mistyped manifest must never prompt a downgrade
        self.assertFalse(m.is_update_available('1.6.20', '1.6.21'))

    def test_equivalent_short_form_is_not_an_update(self):
        self.assertFalse(m.is_update_available('1.7', '1.7.0'))

    def test_unreadable_version_is_never_an_update(self):
        self.assertFalse(m.is_update_available('banana', '1.6.21'))
        self.assertFalse(m.is_update_available('1.7.0', 'banana'))

    def test_defaults_to_the_running_version(self):
        self.assertFalse(m.is_update_available(m.VERSION))


class TestParseUpdateManifest(unittest.TestCase):

    GOOD = json.dumps({
        'version': '1.7.0',
        'released': '2026-09-08',
        'summary': 'Something changed.',
        'download': 'https://downloads.dnsvision.tv/MacHuna-1.7.0.zip',
    })

    def test_reads_a_good_manifest(self):
        out = m.parse_update_manifest(self.GOOD)
        self.assertEqual(out['version'], '1.7.0')
        self.assertEqual(out['summary'], 'Something changed.')
        self.assertTrue(out['download'].startswith('https://'))

    def test_summary_is_optional(self):
        raw = json.dumps({'version': '1.7.0', 'download': 'https://example.com/a.zip'})
        self.assertEqual(m.parse_update_manifest(raw)['summary'], '')

    def test_rejects_malformed_manifests(self):
        for raw in ('', 'not json at all', '[]', 'null', '"a string"',
                    json.dumps({'download': 'https://example.com/a.zip'}),
                    json.dumps({'version': '1.7.0'}),
                    json.dumps({'version': 'beta', 'download': 'https://e.com/a'})):
            with self.subTest(raw=raw[:40]):
                self.assertIsNone(m.parse_update_manifest(raw))

    def test_download_url_must_be_https(self):
        # the URL is handed straight to `open`, so anything else is refused
        for url in ('http://downloads.dnsvision.tv/a.zip', 'file:///etc/passwd',
                    'javascript:alert(1)', 'ftp://example.com/a.zip', '', 42):
            with self.subTest(url=url):
                raw = json.dumps({'version': '1.7.0', 'download': url})
                self.assertIsNone(m.parse_update_manifest(raw))

    def test_live_manifest_url_is_https(self):
        self.assertTrue(m.UPDATE_MANIFEST_URL.startswith('https://'))


class TestContactEmail(unittest.TestCase):

    def test_body_carries_the_details_a_report_needs(self):
        body = m.build_contact_body('problem',
                                    {'standard': '1080i50', 'output': 'Kahuna SWS'})
        self.assertIn(m.VERSION, body)
        self.assertIn('1080i50', body)
        self.assertIn('Kahuna SWS', body)
        self.assertIn('What happened:', body)

    def test_feature_request_asks_a_different_question(self):
        body = m.build_contact_body('feature')
        self.assertIn('What I would like MacHuna to do:', body)
        self.assertNotIn('What happened:', body)

    def test_absent_context_lines_are_left_out(self):
        body = m.build_contact_body('problem', {'standard': '1080i50'})
        self.assertNotIn('Source', body)
        self.assertNotIn('Log', body)

    def test_mailto_is_addressed_and_encoded(self):
        url = m.build_mailto('problem', {'standard': '1080i50'})
        self.assertTrue(url.startswith('mailto:%s?' % m.CONTACT_EMAIL))
        self.assertNotIn(' ', url)          # spaces must be percent-encoded
        self.assertIn('subject=', url)
        self.assertIn('body=', url)

    def test_mailto_survives_a_round_trip(self):
        url = m.build_mailto('feature')
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertIn(m.VERSION, query['subject'][0])
        self.assertIn('What I would like MacHuna to do:', query['body'][0])


# ── unverified-output notices (v1.7.1) ────────────────────────────────────────

class TestUnverifiedOutputNotes(unittest.TestCase):
    """The mechanism for warning that an output has never been loaded on its
    desk. Emptied on 2026-10-08: K-Frame EIF and K-Frame TGA were confirmed on
    a live K-Frame on 2026-10-07, and David lifted the Sony TGA warning on his
    own judgement the same day. The mechanism stays for the next new output."""

    def test_kahuna_sws_is_never_warned_about(self):
        self.assertIsNone(m.unverified_output_note('Kahuna SWS'))

    def test_no_desk_output_carries_a_hardware_warning(self):
        for out in ('Kahuna SWS', 'K-Frame EIF', 'K-Frame TGA', 'Sony TGA',
                    'TGA Sequence', 'QuickTime MOV'):
            with self.subTest(out=out):
                self.assertIsNone(m.unverified_output_note(out))
        self.assertEqual(m.UNVERIFIED_OUTPUT_NOTES, {})

    def test_unknown_output_is_silent(self):
        self.assertIsNone(m.unverified_output_note('something else'))
        self.assertIsNone(m.unverified_output_note(''))

    def test_the_proceed_anyway_dialogs_are_gone(self):
        """The Tk app asked "has not been tested on hardware... Proceed
        anyway?" before EIF output and MOV to TGA. Both are now proven."""
        src = Path(m.__file__).read_text(encoding='utf-8')
        self.assertFalse('has not been tested on hardware' in src)
        self.assertFalse('Proceed anyway?' in src)

    def test_no_unconfirmed_markers_remain_for_lifted_outputs(self):
        src = Path(m.__file__).read_text(encoding='utf-8')
        for marker in ('UNCONFIRMED: EIF output', 'UNCONFIRMED: generated EIF',
                       'UNCONFIRMED: K-Frame TGA', 'UNCONFIRMED — awaiting'):
            with self.subTest(marker=marker):
                self.assertFalse(marker in src, f'{marker!r} still in machuna.py')

    def test_quicktime_mov_is_not_a_desk_output(self):
        # A ProRes 4444 file is an ordinary video file. There is no desk to
        # confirm it against, so warning about it would be false caution -
        # the same reasoning that keeps Kahuna SWS silent.
        self.assertIsNone(m.unverified_output_note('QuickTime MOV'))
        self.assertIsNone(m.missing_feature_note('QuickTime MOV'))


class TestMissingFeatureNotes(unittest.TestCase):
    """The mechanism for declaring a feature ABSENT, as distinct from
    unproven. Its one entry, EIF audio, was retired on 2026-10-08 when .eaf
    writing landed; the mechanism stays for the next one."""

    def test_eif_audio_is_no_longer_declared_missing(self):
        self.assertIsNone(m.missing_feature_note('K-Frame EIF'))

    def test_no_output_currently_declares_a_missing_feature(self):
        for out in ('Kahuna SWS', 'K-Frame EIF', 'K-Frame TGA', 'Sony TGA',
                    'TGA Sequence', 'QuickTime MOV'):
            with self.subTest(out=out):
                self.assertIsNone(m.missing_feature_note(out))
        self.assertEqual(m.MISSING_FEATURE_NOTES, {})


class TestUsableGeometry(unittest.TestCase):
    """The settings file outlives an update. Every user from before the item
    list has a geometry saved from when the window was 460px tall, and would
    otherwise open too small to see the log."""

    def test_too_short_is_grown(self):
        self.assertEqual(m.usable_geometry('1085x460'), '1085x700')

    def test_position_is_preserved_while_growing(self):
        self.assertEqual(m.usable_geometry('1085x460+35+113'), '1085x700+35+113')
        self.assertEqual(m.usable_geometry('900x400-10-20'), '1000x700-10-20')

    def test_a_deliberately_large_window_is_left_alone(self):
        for g in ('1400x900+10+10', '1600x1000', '1120x740'):
            with self.subTest(g=g):
                self.assertEqual(m.usable_geometry(g), g)

    def test_only_the_short_dimension_changes(self):
        self.assertEqual(m.usable_geometry('1600x400'), '1600x700')
        self.assertEqual(m.usable_geometry('700x900'), '1000x900')

    def test_missing_or_malformed_falls_back_to_the_default(self):
        default = f'{m.WINDOW_DEFAULT_W}x{m.WINDOW_DEFAULT_H}'
        for g in (None, '', '   ', 'rubbish', '1085', 'x460', '10x20x30', 42):
            with self.subTest(g=g):
                self.assertEqual(m.usable_geometry(g), default)

    def test_the_default_clears_the_minimum(self):
        self.assertGreaterEqual(m.WINDOW_DEFAULT_W, m.WINDOW_MIN_W)
        self.assertGreaterEqual(m.WINDOW_DEFAULT_H, m.WINDOW_MIN_H)


# ── structural guards ─────────────────────────────────────────────────────────
#
# These read machuna.py's own syntax tree. They exist because of a real bug: the
# per-row "done" marking was wired into only one of four conversion paths, so
# three of them converted perfectly and then said nothing. A behavioural test
# caught it eventually; these would have caught it immediately, and will catch
# the next path somebody adds.
#
# They assert that a call EXISTS, not that it is correct - a weak claim, but the
# one that the expensive bugs have actually violated.

def _launch_gui_tree():
    import ast
    src = Path(__file__).with_name('machuna.py').read_text(encoding='utf-8')
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == 'launch_gui':
            return node
    raise AssertionError('launch_gui not found in machuna.py')


def _nested_functions(tree):
    import ast
    return {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


def _calls_within(node):
    import ast
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
        # a call passed to root.after as a lambda still counts
        elif isinstance(sub, ast.Name):
            names.add(sub.id)
    return names


class TestEveryConversionPathReportsBack(unittest.TestCase):
    """Every runner must mark its rows, or a conversion succeeds in silence."""

    RUNNERS = ('_run_to_sws', '_run_to_eif', '_run_to_tga_seq', '_run_from_sws')

    def setUp(self):
        self.fns = _nested_functions(_launch_gui_tree())

    def test_all_four_runners_exist(self):
        for name in self.RUNNERS:
            with self.subTest(runner=name):
                self.assertIn(name, self.fns)

    def test_every_runner_marks_its_rows(self):
        for name in self.RUNNERS:
            with self.subTest(runner=name):
                self.assertIn('_mark_row', _calls_within(self.fns[name]),
                              f'{name} converts without ever marking a row done - '
                              f'the conversion works and the list stays blank')

    def test_every_runner_writes_a_batch_log(self):
        for name in self.RUNNERS:
            if name == '_run_from_sws':
                continue          # hands the whole batch to _hula_run_batch
            with self.subTest(runner=name):
                self.assertIn('_write_batch_log', _calls_within(self.fns[name]))

    def test_no_runner_still_uses_the_removed_numbering_controls(self):
        gone = ('start_num_var', 'use_source_num_var', 'eif_slot_var', 'bespoke_var')
        for name in self.RUNNERS:
            names = _calls_within(self.fns[name])
            for dead in gone:
                with self.subTest(runner=name, name=dead):
                    self.assertNotIn(dead, names)


class TestRemovedCodeStaysRemoved(unittest.TestCase):
    """Things deleted on purpose, which a well-meaning edit could reintroduce."""

    def setUp(self):
        self.src = Path(__file__).with_name('machuna.py').read_text(encoding='utf-8')

    def test_parse_filename_is_gone(self):
        # removed with "Use source file number"; its only consumer
        self.assertNotIn('def parse_filename', self.src)

    def test_no_source_num_on_scanned_items(self):
        self.assertNotIn("'source_num'", self.src)

    def test_update_check_does_not_use_pythons_https(self):
        # the bundled app carries Homebrew's libssl, whose CA path exists on no
        # other Mac - Python HTTPS would fail everywhere but the build machine,
        # silently. See fetch_update_manifest().
        for banned in ('urllib.request', 'urlopen', 'http.client', 'requests.get'):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, self.src)

    def test_certificate_verification_is_never_disabled(self):
        for banned in ('_create_unverified_context', 'CERT_NONE',
                       'verify=False', '--insecure', 'check_hostname = False'):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, self.src)


# ── split SWS files ───────────────────────────────────────────────────────────

class TestSplitDetection(unittest.TestCase):
    """A clip over 4GB is a FOLDER of 2GB chunks. The player could not open one
    at all: the file dialog navigates into the folder, so the user reached a
    chunk, and only the first chunk has a header."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _make(self, name, parts):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        for p, data in parts.items():
            with open(os.path.join(d, p), 'wb') as f:
                f.write(data)
        return d

    def test_a_complete_set_is_found_in_order(self):
        d = self._make('1.SWS', {'02_OF_03._XX': b'b', '01_OF_03._XX': b'a',
                                 '03_OF_03._XX': b'c'})
        self.assertEqual([os.path.basename(p) for p in m.split_parts(d)],
                         ['01_OF_03._XX', '02_OF_03._XX', '03_OF_03._XX'])

    def test_ordering_is_numeric_not_alphabetical(self):
        parts = {f'{i:02d}_OF_12._XX': b'x' for i in range(1, 13)}
        d = self._make('2.SWS', parts)
        got = [os.path.basename(p) for p in m.split_parts(d)]
        self.assertEqual(got[0], '01_OF_12._XX')
        self.assertEqual(got[-1], '12_OF_12._XX')

    def test_an_incomplete_set_is_refused(self):
        # a missing chunk means a truncated clip; playing what survived would
        # be worse than refusing
        d = self._make('3.SWS', {'01_OF_03._XX': b'a', '03_OF_03._XX': b'c'})
        self.assertEqual(m.split_parts(d), [])

    def test_chunks_disagreeing_about_the_total_are_refused(self):
        d = self._make('4.SWS', {'01_OF_03._XX': b'a', '02_OF_04._XX': b'b'})
        self.assertEqual(m.split_parts(d), [])

    def test_an_ordinary_folder_is_not_a_split(self):
        d = self._make('5.SWS', {'notes.txt': b'x'})
        self.assertEqual(m.split_parts(d), [])
        self.assertEqual(m.resolve_split(d), [])

    def test_selecting_any_part_resolves_the_whole_clip(self):
        d = self._make('6.SWS', {'01_OF_02._XX': b'a', '02_OF_02._XX': b'b'})
        for part in ('01_OF_02._XX', '02_OF_02._XX'):
            with self.subTest(part=part):
                self.assertEqual(len(m.resolve_split(os.path.join(d, part))), 2)

    def test_a_plain_file_is_not_a_split(self):
        f = os.path.join(self.tmp, 'plain.SWS')
        open(f, 'wb').write(b'x')
        self.assertEqual(m.resolve_split(f), [])
        self.assertEqual(m.resolve_split(os.path.join(self.tmp, 'nope')), [])


class TestSplitReader(unittest.TestCase):
    """Reads across the chunk joins as though they were one file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        d = os.path.join(self.tmp, '1.SWS')
        os.makedirs(d)
        self.data = bytes(range(256)) * 40          # 10240 bytes
        for i, start in enumerate(range(0, len(self.data), 4096), start=1):
            with open(os.path.join(d, f'{i:02d}_OF_03._XX'), 'wb') as f:
                f.write(self.data[start:start + 4096])
        self.r = m.SplitReader(m.split_parts(d))

    def tearDown(self):
        self.r.close()

    def test_total_size_spans_every_chunk(self):
        self.assertEqual(self.r.total, len(self.data))

    def test_reading_the_whole_thing_matches(self):
        self.r.seek(0)
        self.assertEqual(self.r.read(), self.data)

    def test_a_read_spanning_a_join_is_correct(self):
        # the case that matters: a frame straddling two chunks
        self.r.seek(4000)
        self.assertEqual(self.r.read(200), self.data[4000:4200])

    def test_a_read_spanning_two_joins_is_correct(self):
        self.r.seek(4090)
        self.assertEqual(self.r.read(4100), self.data[4090:8190])

    def test_seek_and_tell_agree(self):
        self.r.seek(1234)
        self.assertEqual(self.r.tell(), 1234)
        self.r.read(10)
        self.assertEqual(self.r.tell(), 1244)

    def test_reading_past_the_end_returns_what_exists(self):
        self.r.seek(len(self.data) - 10)
        self.assertEqual(self.r.read(500), self.data[-10:])
        self.assertEqual(self.r.read(10), b'')


class TestDataOffset(unittest.TestCase):
    """Where the video planes start is written at 0x19C, and is not always 512.

    Some K-Watch files carry a 3072-byte header. Reading those from 512 starts
    every frame 2560 bytes early - exactly half a v210 line - and the picture
    appears split down the middle with the halves swapped. Found by David on a
    1440-frame UCL clip once split files could be opened at all.
    """

    def _hdr(self, value):
        raw = bytearray(machuna_header_stub())
        struct.pack_into('>I', raw, m.OFF_DATA_START, value)
        return bytes(raw)

    def test_the_declared_offset_is_used(self):
        self.assertEqual(m.sws_data_offset(self._hdr(3072)), 3072)
        self.assertEqual(m.sws_data_offset(self._hdr(512)), 512)

    def test_implausible_values_fall_back_to_512(self):
        for bad in (0, 4, 511, 513, 1 << 24, 0xFFFFFFFF):
            with self.subTest(bad=bad):
                self.assertEqual(m.sws_data_offset(self._hdr(bad)), m.SWS_HEADER_SIZE)

    def test_a_short_or_empty_header_falls_back(self):
        self.assertEqual(m.sws_data_offset(b''), m.SWS_HEADER_SIZE)
        self.assertEqual(m.sws_data_offset(b'\x00' * 16), m.SWS_HEADER_SIZE)

    def test_machuna_writes_its_own_header_size_there(self):
        # the field has always been written; it was simply never read back
        hdr = m.build_sws_header('x.mov', 'clip', 1920, 1080, 5529600, 10, '1080p50')
        self.assertEqual(struct.unpack_from('>I', hdr, m.OFF_DATA_START)[0],
                         m.SWS_HEADER_SIZE)
        self.assertEqual(m.sws_data_offset(hdr), m.SWS_HEADER_SIZE)

    def test_half_a_v210_line_is_the_shear_that_was_seen(self):
        # 1920-pixel v210 line is 5120 bytes; 3072 - 512 is half of it, which is
        # why the picture looked split down the middle rather than scrambled
        line = (1920 // 6) * 16
        self.assertEqual(3072 - m.SWS_HEADER_SIZE, line // 2)


def machuna_header_stub():
    return m.build_sws_header('x.mov', 'clip', 1920, 1080, 5529600, 10, '1080p50')


class TestVersionOrderingAcrossTheTensBoundary(unittest.TestCase):
    """1.10.0 must sort above 1.9.x.

    Compared as strings, "1.10.0" < "1.9.3", so every user on 1.9.x would be
    told they were up to date forever. The comparison is numeric and this
    keeps it that way.
    """

    def test_ten_is_newer_than_nine(self):
        self.assertTrue(m.is_update_available('1.10.0', '1.9.3'))
        self.assertTrue(m.is_update_available('1.10.1', '1.10.0'))
        self.assertTrue(m.is_update_available('2.0.0', '1.99.99'))

    def test_nine_is_not_newer_than_ten(self):
        self.assertFalse(m.is_update_available('1.9.3', '1.10.0'))
        self.assertFalse(m.is_update_available('1.10.0', '1.10.0'))


class TestOutputLabelsMatchTheirNotes(unittest.TestCase):
    """The dropdown labels double as keys into the warning dictionaries.

    They live inside launch_gui() where no unit test can reach them, so if a
    rename touches one side and not the other, every hardware warning silently
    stops appearing and the suite stays green. That nearly happened during the
    Kayenne-to-K-Frame rename: the labels and the keys are the same strings by
    convention and nothing enforced it. This does.
    """

    def _output_constants(self):
        import ast
        consts = {}
        for node in ast.walk(_launch_gui_tree()):
            if not isinstance(node, ast.Assign):
                continue
            for t in node.targets:
                if (isinstance(t, ast.Name) and t.id.startswith('OUTPUT_')
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)):
                    consts[t.id] = node.value.value
        return consts

    def test_the_constants_are_found_at_all(self):
        # If this breaks, the guard below is silently testing nothing.
        consts = self._output_constants()
        self.assertGreaterEqual(len(consts), 5, consts)
        self.assertIn('Kahuna SWS', consts.values())

    def test_every_warned_output_is_a_real_dropdown_label(self):
        labels = set(self._output_constants().values())
        for key in m.UNVERIFIED_OUTPUT_NOTES:
            with self.subTest(key=key):
                self.assertIn(
                    key, labels,
                    f"{key!r} has a hardware warning but is not a dropdown "
                    f"label, so the warning can never be shown. Labels: {sorted(labels)}")

    def test_every_missing_feature_note_is_a_real_dropdown_label(self):
        labels = set(self._output_constants().values())
        for key in m.MISSING_FEATURE_NOTES:
            with self.subTest(key=key):
                self.assertIn(key, labels, f"{key!r} is not a dropdown label")


DESK_2026_10_07 = Path(os.path.expanduser(
    '~/Developer/MacHuna-Swift/testmedia/desk/2026-10-07-kframe'))
# The real-world Knockout wipe: a copy in the Swift repo's test media (2026-11-09),
# so the tests do not depend on the Desktop; the Desktop original is the fallback.
_KNOCKOUT_COPY = Path(os.path.expanduser(
    '~/Developer/MacHuna-Swift/testmedia/user-ref/knockout/KNOCKOUT_WIPE.mov'))
KNOCKOUT_WIPE = _KNOCKOUT_COPY if _KNOCKOUT_COPY.exists() else Path(os.path.expanduser(
    '~/Desktop/TEST WIPES/50P/MOVS/With Sound/KNOCKOUT_WIPE.mov'))


def _write_eaf(path, samples24, frames, spf=1920, tag_extra=0):
    """Write an .eaf in the layout PROVEN on a live K-Frame on 2026-10-07: four
    channels of 32-bit little-endian words, a signed 24-bit sample in bits
    23:0 and a tag in bits 31:24 (channel << 4, plus status bits on
    SDI-recorded clips). The desk accepted a file written exactly this way and
    exported it back byte-identical (0922), so this helper is anchored to the
    desk, not to the reader it tests. samples24: int array, shape (n, 4)."""
    import numpy as np
    s = np.asarray(samples24, dtype=np.int64)
    n = s.shape[0]
    words = np.zeros((n, 4), dtype=np.uint32)
    for ch in range(4):
        words[:, ch] = ((s[:, ch] & 0xFFFFFF).astype(np.uint32)
                        | np.uint32(((ch << 4) | tag_extra) << 24))
    head = bytearray(128)
    struct.pack_into('<I', head, 0x00, 285365)
    struct.pack_into('<H', head, 0x60, 0x0484 if spf == 1920 else 0x04A4)
    struct.pack_into('<H', head, 0x62, spf)
    struct.pack_into('<I', head, 0x64, n)
    struct.pack_into('<I', head, 0x6A, frames)
    Path(path).write_bytes(bytes(head) + words.astype('<u4').tobytes())


def _stereo24(pcm_bytes):
    """read_eaf_stereo24's output: interleaved little-endian s32, the 24-bit
    sample in the top 24 bits. Returned as 24-bit values, shape (n, 2)."""
    import numpy as np
    return np.frombuffer(pcm_bytes, dtype='<i4').reshape(-1, 2).astype(np.int64) >> 8


class TestEafAudio(unittest.TestCase):
    """The .eaf reader.

    The first reader and its tests shared one misunderstanding (8 channels of
    16-bit big-endian), so they agreed perfectly and both were wrong: EIF to
    MOV audio came out at 8-bit resolution with a DC offset on the right. The
    format was settled on a live K-Frame on 2026-10-07. These tests assert on
    decoded samples, and the most important ones compare against files the
    DESK wrote from sources whose audio is known exactly.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _tone(self, n, period, amp):
        import numpy as np
        rng = np.random.default_rng(period)
        s = np.round(amp * np.sin(np.arange(n) * 2 * np.pi / period)).astype(np.int64)
        return (s & ~0xFF) | rng.integers(0, 256, n)     # genuinely 24-bit

    def test_reads_left_and_right_as_full_24_bit_samples(self):
        import numpy as np
        n = 1920 * 3
        left, right = self._tone(n, 64, 3_000_000), self._tone(n, 96, -2_500_000)
        p = os.path.join(self.tmp, 'a.eaf')
        _write_eaf(p, np.stack([left, right, np.zeros(n), np.zeros(n)], 1), 3)
        got = _stereo24(m.read_eaf_stereo24(p, log=lambda *a: None))
        self.assertTrue(np.array_equal(got[:, 0], left), 'left is not bit-exact')
        self.assertTrue(np.array_equal(got[:, 1], right), 'right is not bit-exact')

    def test_the_tag_byte_never_reaches_the_audio(self):
        """The old reader put the tag in the right channel's low byte: a DC
        offset of 16. Silence must decode as silence, on both channels, even
        with the status bits SDI-recorded clips carry (0x44, 0x4C seen)."""
        import numpy as np
        n = 1920
        for extra in (0x0, 0x4, 0xC, 0x40 | 0xC):
            p = os.path.join(self.tmp, f'tag{extra}.eaf')
            _write_eaf(p, np.zeros((n, 4)), 1, tag_extra=extra)
            got = _stereo24(m.read_eaf_stereo24(p, log=lambda *a: None))
            with self.subTest(status_bits=hex(extra)):
                self.assertEqual(int(np.abs(got).max()), 0)

    def test_negative_samples_keep_their_sign(self):
        import numpy as np
        vals = np.array([-1, -256, -(1 << 23), (1 << 23) - 1, 1, 0], dtype=np.int64)
        n = len(vals)
        p = os.path.join(self.tmp, 'sign.eaf')
        _write_eaf(p, np.stack([vals, -vals.clip(-(1 << 23) + 1), np.zeros(n), np.zeros(n)], 1), 1)
        got = _stereo24(m.read_eaf_stereo24(p, log=lambda *a: None))
        self.assertEqual(got[:, 0].tolist(), vals.tolist())

    def test_the_16_bit_reading_is_the_top_16_bits_of_each_sample(self):
        """read_eaf_stereo keeps its original contract - interleaved LE s16 -
        because MacHuna 2.0's player bridge plays and meters those bytes
        directly. It must now be the top 16 bits of the real 24-bit sample."""
        import numpy as np
        n = 1920
        left, right = self._tone(n, 64, 3_000_000), self._tone(n, 50, -1_500_000)
        p = os.path.join(self.tmp, 's16.eaf')
        _write_eaf(p, np.stack([left, right, np.zeros(n), np.zeros(n)], 1), 1, tag_extra=0x4C)
        got = np.frombuffer(m.read_eaf_stereo(p, log=lambda *a: None), dtype='<i2').reshape(-1, 2)
        self.assertTrue(np.array_equal(got[:, 0], left >> 8))
        self.assertTrue(np.array_equal(got[:, 1], right >> 8))

    def test_truncated_and_missing_files_return_none(self):
        self.assertIsNone(m.read_eaf_stereo(os.path.join(self.tmp, 'nope.eaf')))
        self.assertIsNone(m.read_eaf_stereo24(os.path.join(self.tmp, 'nope.eaf')))
        short = os.path.join(self.tmp, 'short.eaf')
        head = bytearray(128)
        struct.pack_into('<I', head, 0x64, 99999)
        Path(short).write_bytes(bytes(head) + b'\x00' * 100)
        self.assertIsNone(m.read_eaf_stereo(short, log=lambda *a: None))
        self.assertIsNone(m.read_eaf_stereo24(short, log=lambda *a: None))

    def test_companion_path_swaps_the_extension(self):
        self.assertTrue(m.eaf_path_for('/x/0003.eif').endswith('0003.eaf'))


@unittest.skipUnless(DESK_2026_10_07.is_dir(),
                     'K-Frame desk-session files (2026-10-07) not on this machine')
class TestEafAgainstTheDesk(unittest.TestCase):
    """Files a live K-Frame wrote from sources whose audio is known exactly.
    The ground truth for the reader."""

    def _read(self, name):
        p = DESK_2026_10_07 / name
        if not p.exists():
            self.skipTest(f'{name} not present')
        return _stereo24(m.read_eaf_stereo24(str(p), log=lambda *a: None))

    def test_0922_our_own_file_returned_by_the_desk_is_bit_exact_24_bit(self):
        import numpy as np
        got = self._read('audio/desk_0922.eaf')
        want = np.load(DESK_2026_10_07 / 'audio' / '0922_samples.npy')
        self.assertTrue(np.array_equal(got, want))

    def test_0920_short_24_bit_stereo_imported_by_the_desk(self):
        """The desk's MOV import keeps the top 16 bits and zero-pads to the
        clip length. The reader must return exactly that."""
        import numpy as np
        got = self._read('audio/desk_0920.eaf')
        src = np.load(DESK_2026_10_07 / 'audio' / '0920_samples.npy')
        self.assertEqual(len(got), 30 * 1920)
        self.assertTrue(np.array_equal(got[:len(src)], src & ~0xFF))
        self.assertEqual(int(np.abs(got[len(src):]).max()), 0, 'padding must be silent')

    def test_0921_first_two_of_four_channels_are_left_and_right(self):
        import numpy as np
        got = self._read('audio/desk_0921.eaf')
        src = np.load(DESK_2026_10_07 / 'audio' / '0921_samples.npy')
        self.assertTrue(np.array_equal(got, src[:, :2] & ~0xFF))

    def test_0900_knockout_wipe_matches_its_source_mov(self):
        import numpy as np, subprocess
        if not KNOCKOUT_WIPE.exists():
            self.skipTest('KNOCKOUT_WIPE.mov not present')
        got = self._read('0900.eaf')
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', str(KNOCKOUT_WIPE),
                              '-map', '0:a:0', '-f', 's16le', '-'], capture_output=True, check=True).stdout
        src = np.frombuffer(raw, dtype='<i2').reshape(-1, 2).astype(np.int64) << 8
        self.assertTrue(np.array_equal(got, src))
        # The 16-bit reading the player uses gives back the 16-bit source exactly.
        s16 = np.frombuffer(m.read_eaf_stereo(str(DESK_2026_10_07 / '0900.eaf'),
                                              log=lambda *a: None), dtype='<i2').reshape(-1, 2)
        self.assertTrue(np.array_equal(s16.astype(np.int64), src >> 8))


class TestEifToMovAudio(unittest.TestCase):
    """End to end through the real conversion: an EIF with an .eaf becomes a
    MOV whose audio is the .eaf's left and right, bit for bit, at 24-bit."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_mov_audio_is_the_eaf_left_and_right_bit_for_bit(self):
        import numpy as np, subprocess
        from PIL import Image
        tgas = []
        for i in range(2):
            t = os.path.join(self.tmp, f'f{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (10, 20, 30, 255)).save(t)
            tgas.append(t)
        eif = m.convert_tga_seq_to_eif(tgas, self.tmp, 'AUD', 25.0,
                                       log=lambda *a: None, out_name='0001')
        n = 2 * 1920
        rng = np.random.default_rng(7)
        left = rng.integers(-(1 << 23), 1 << 23, n)
        right = rng.integers(-(1 << 23), 1 << 23, n)
        _write_eaf(m.eaf_path_for(eif), np.stack([left, right, np.zeros(n), np.zeros(n)], 1), 2)
        out = os.path.join(self.tmp, 'mov')
        os.makedirs(out)
        mov = m._hula_convert_eif_to_mov(eif, out, include_audio=True, log=lambda *a: None)
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', mov, '-map', '0:a:0',
                              '-f', 's32le', '-c:a', 'pcm_s32le', '-'],
                             capture_output=True, check=True).stdout
        got = np.frombuffer(raw, dtype='<i4').reshape(-1, 2).astype(np.int64) >> 8
        self.assertEqual(len(got), n)
        self.assertTrue(np.array_equal(got[:, 0], left), 'MOV left is not the .eaf left')
        self.assertTrue(np.array_equal(got[:, 1], right), 'MOV right is not the .eaf right')


class TestEafWriter(unittest.TestCase):
    """write_eaf, held to the file a live K-Frame accepted and exported back
    unchanged (0922, 2026-10-07), and to the layout rules proven that day."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @unittest.skipUnless((DESK_2026_10_07 / 'audio' / 'desk_0922.eaf').exists(),
                         'desk-session file 0922 not on this machine')
    def test_reproduces_the_file_the_desk_returned_byte_for_byte(self):
        import numpy as np
        stereo = np.load(DESK_2026_10_07 / 'audio' / '0922_samples.npy')
        out = os.path.join(self.tmp, '0922.eaf')
        m.write_eaf(out, stereo, frame_count=30, fps=25.0)
        self.assertEqual(Path(out).read_bytes(),
                         (DESK_2026_10_07 / 'audio' / 'desk_0922.eaf').read_bytes())

    def test_header_fields_at_both_rates(self):
        import numpy as np
        for fps, spf, rate in ((25.0, 1920, 0x0484), (50.0, 960, 0x04A4)):
            out = os.path.join(self.tmp, f'h{int(fps)}.eaf')
            m.write_eaf(out, np.zeros((100, 2), dtype=np.int64), frame_count=4, fps=fps)
            head = Path(out).read_bytes()[:128]
            with self.subTest(fps=fps):
                self.assertEqual(struct.unpack_from('<I', head, 0x00)[0], 285365)
                self.assertEqual(struct.unpack_from('<H', head, 0x60)[0], rate)
                self.assertEqual(struct.unpack_from('<H', head, 0x62)[0], spf)
                self.assertEqual(struct.unpack_from('<I', head, 0x64)[0], 4 * spf)
                self.assertEqual(struct.unpack_from('<I', head, 0x6A)[0], 4)
                self.assertEqual(os.path.getsize(out), 128 + 4 * spf * 16)

    def test_short_audio_is_padded_with_silence_and_long_audio_trimmed(self):
        import numpy as np
        rng = np.random.default_rng(3)
        for n in (1000, 1920 * 2, 9999):
            src = rng.integers(-(1 << 23), 1 << 23, (n, 2))
            out = os.path.join(self.tmp, f'len{n}.eaf')
            m.write_eaf(out, src, frame_count=2, fps=25.0)
            got = _stereo24(m.read_eaf_stereo24(out, log=lambda *a: None))
            keep = min(n, 3840)
            with self.subTest(samples=n):
                self.assertEqual(len(got), 3840)
                self.assertTrue(np.array_equal(got[:keep], src[:keep]))
                self.assertEqual(int(np.abs(got[keep:]).max(initial=0)), 0)


def _sws_audio(path):
    """An SWS's audio, decoded here independently of the engine from the layout
    K-Watch writes and a Kahuna plays (2026-10-09): 32 bytes a sample, eight
    4-byte slots, each [lead][16-bit big-endian sample][0]. Returned as (n, 16)
    so the older tests read on: column 0 = left (slot 1), column 2 = right
    (slot 2), and the other columns are non-zero if ANYTHING else in the block
    is - the lead and trailing bytes of slots 1-2 (columns 1 and 3) and slots
    3-8 (columns 4-15) - so 'the rest is silent' still means what it says."""
    import numpy as np
    h = m.HulaSWSHeader(path)
    if not h.has_audio:
        return None
    raw = np.frombuffer(Path(path).read_bytes()[h.audio_offset:], np.uint8)
    b = raw[:len(raw) // 32 * 32].reshape(-1, 32).astype(np.int64)
    be16 = lambda hi, lo: ((b[:, hi] << 8) | b[:, lo]) - (((b[:, hi] << 8) | b[:, lo]) >= 32768) * 65536
    out = np.zeros((len(b), 16), np.int64)
    out[:, 0], out[:, 2] = be16(1, 2), be16(5, 6)
    out[:, 1], out[:, 3] = b[:, 0] | b[:, 3], b[:, 4] | b[:, 7]
    for k in range(2, 8):
        out[:, 2 + k] = b[:, 4 * k] | b[:, 4 * k + 1] | b[:, 4 * k + 2] | b[:, 4 * k + 3]
    return out


class TestAudioRoutes(unittest.TestCase):
    """Every route that carries audio, end to end, read back from disk. David's
    requirement (2026-10-08): whatever the source, the output carries exactly
    what the TARGET desk expects. Bit-exact where nothing is lost; 24-bit into
    a 16-bit SWS keeps the top 16 bits, as the K-Frame's own import does."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            raise unittest.SkipTest('ffmpeg not available')
        import numpy as np, subprocess, wave
        cls.tmp = tempfile.mkdtemp()
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        rng = np.random.default_rng(1007)

        def wav(path, chans, rate=48000, bits=24):
            a = np.stack(chans, 1).astype(np.int64)
            if bits == 24:
                b = (a & 0xFFFFFF).astype('<u4').view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
            else:
                b = a.astype('<i2').tobytes()
            with wave.open(path, 'wb') as w:
                w.setnchannels(a.shape[1]); w.setsampwidth(bits // 8)
                w.setframerate(rate); w.writeframes(b)

        def mov(name, chans, fps=25, rate=48000, bits=24):
            w = os.path.join(cls.tmp, name + '.wav')
            wav(w, chans, rate, bits)
            out = os.path.join(cls.tmp, name + '.mov')
            # Limit the PICTURE input by duration. '-frames:v 6' on the output
            # stops the whole file there and cuts longer audio mid-block, so
            # the "long audio" source silently was not long.
            subprocess.run([cls.ff, '-y', '-v', 'error', '-t', f'{6 / fps:g}', '-f', 'lavfi',
                            '-i', f'testsrc=size=192x108:rate={fps}', '-i', w, '-map', '0:v',
                            '-map', '1:a', '-c:v', 'prores_ks',
                            '-c:a', f'pcm_s{bits}le', out], check=True)
            return out

        def tone(n, bits=24):
            full = 1 << (bits - 1)
            return rng.integers(-full // 4, full // 4, n)

        n25 = 6 * 1920
        cls.L, cls.R, cls.M = tone(n25), tone(n25), tone(n25)
        cls.src = {
            'stereo24': mov('stereo24', [cls.L, cls.R]),
            'mono24': mov('mono24', [cls.M]),
            'quad24': mov('quad24', [cls.L, cls.R, tone(n25), tone(n25)]),
            'short24': mov('short24', [cls.L[:5000], cls.R[:5000]]),
            'long24': mov('long24', [np.concatenate([cls.L, cls.L]), np.concatenate([cls.R, cls.R])]),
            'stereo441': mov('stereo441', [tone(6 * 1764, 16), tone(6 * 1764, 16)], rate=44100, bits=16),
            'stereo24_50': mov('stereo24_50', [cls.L[:6 * 960], cls.R[:6 * 960]], fps=50),
        }
        cls.L16, cls.R16 = tone(n25, 16), tone(n25, 16)
        cls.src['stereo16'] = mov('stereo16', [cls.L16, cls.R16], bits=16)
        cls.src['mono16'] = mov('mono16', [cls.L16], bits=16)
        cls.src['silent'] = os.path.join(cls.tmp, 'silent.mov')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=192x108:rate=25', '-frames:v', '6',
                        '-c:v', 'prores_ks', cls.src['silent']], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_the_test_sources_are_what_the_tests_assume(self):
        """A source that is not what it claims makes every test on it
        meaningless - the long-audio file once came out shorter than the clip."""
        import subprocess
        def audio_samples(path):
            out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                  '-show_entries', 'stream=duration_ts', '-of', 'csv=p=0', path],
                                 capture_output=True, text=True).stdout.strip()
            return int(out)
        self.assertEqual(audio_samples(self.src['stereo24']), 6 * 1920)
        self.assertEqual(audio_samples(self.src['short24']), 5000)
        self.assertEqual(audio_samples(self.src['long24']), 12 * 1920)
        self.assertEqual(m.get_video_info(self.src['mono24'])['audio_channels'], 1)
        self.assertEqual(m.get_video_info(self.src['quad24'])['audio_channels'], 4)

    def _dir(self, name):
        d = os.path.join(self.tmp, name)
        shutil.rmtree(d, True)
        os.makedirs(d)
        return d

    def _dir_path(self, name):
        """The SWS that _sws() wrote into this folder."""
        return os.path.join(self.tmp, name, '1.SWS')

    def _eif(self, src, out_dir, **kw):
        return m.convert_clip_to_eif(self.src[src], self._dir(out_dir), log=lambda *a: None,
                                     out_name='0001', **kw)

    def _flag(self, eif):
        return struct.unpack_from('<I', Path(eif).read_bytes()[:0x64], 0x60)[0]

    def _eaf24(self, eif):
        return _stereo24(m.read_eaf_stereo24(m.eaf_path_for(eif), log=lambda *a: None))

    # ── source to EIF ──────────────────────────────────────────────────────
    def test_24_bit_stereo_to_eif_is_bit_exact(self):
        import numpy as np
        eif = self._eif('stereo24', 'e_s24')
        got = self._eaf24(eif)
        self.assertEqual(len(got), 6 * 1920)
        self.assertTrue(np.array_equal(got[:, 0], self.L))
        self.assertTrue(np.array_equal(got[:, 1], self.R))
        self.assertEqual(self._flag(eif), 0x07, 'the .eif must announce its audio')

    def test_16_bit_stereo_to_eif_is_the_sample_shifted_up(self):
        import numpy as np
        got = self._eaf24(self._eif('stereo16', 'e_s16'))
        self.assertTrue(np.array_equal(got[:, 0], self.L16 << 8))
        self.assertTrue(np.array_equal(got[:, 1], self.R16 << 8))

    def test_50fps_uses_960_samples_per_frame(self):
        import numpy as np
        eif = self._eif('stereo24_50', 'e_50')
        got = self._eaf24(eif)
        self.assertEqual(len(got), 6 * 960)
        self.assertTrue(np.array_equal(got[:, 0], self.L[:6 * 960]))
        head = Path(m.eaf_path_for(eif)).read_bytes()[:128]
        self.assertEqual(struct.unpack_from('<H', head, 0x62)[0], 960)

    def test_mono_goes_to_both_channels(self):
        import numpy as np
        got = self._eaf24(self._eif('mono24', 'e_mono'))
        self.assertTrue(np.array_equal(got[:, 0], self.M))
        self.assertTrue(np.array_equal(got[:, 1], self.M))

    def test_four_channels_take_the_first_two(self):
        import numpy as np
        got = self._eaf24(self._eif('quad24', 'e_quad'))
        self.assertTrue(np.array_equal(got[:, 0], self.L))
        self.assertTrue(np.array_equal(got[:, 1], self.R))

    def test_short_audio_is_padded_and_long_audio_trimmed(self):
        import numpy as np
        short = self._eaf24(self._eif('short24', 'e_short'))
        self.assertEqual(len(short), 6 * 1920)
        self.assertTrue(np.array_equal(short[:5000, 0], self.L[:5000]))
        self.assertEqual(int(np.abs(short[5000:]).max()), 0)
        long_ = self._eaf24(self._eif('long24', 'e_long'))
        self.assertEqual(len(long_), 6 * 1920)
        self.assertTrue(np.array_equal(long_[:, 0], self.L))

    def test_44_1khz_is_resampled_to_the_clip_length(self):
        got = self._eaf24(self._eif('stereo441', 'e_441'))
        self.assertEqual(len(got), 6 * 1920)
        self.assertGreater(int(abs(got).max()), 0)

    def test_include_audio_off_writes_no_eaf_and_says_so(self):
        eif = self._eif('stereo24', 'e_off', include_audio=False)
        self.assertFalse(os.path.exists(m.eaf_path_for(eif)))
        self.assertEqual(self._flag(eif), 0x03)

    def test_a_source_without_audio_writes_no_eaf(self):
        eif = self._eif('silent', 'e_silent')
        self.assertFalse(os.path.exists(m.eaf_path_for(eif)))
        self.assertEqual(self._flag(eif), 0x03)

    def test_a_stale_eaf_is_replaced_or_removed(self):
        """Decision 2026-10-08: .eif and .eaf are one output. A leftover .eaf
        would put an old clip's sound on air with a new picture."""
        import numpy as np
        d = self._dir('e_stale')
        stale = os.path.join(d, '0001.eaf')
        m.write_eaf(stale, np.full((3840, 2), 12345, dtype=np.int64), 2, 25.0)
        m.convert_clip_to_eif(self.src['silent'], d, log=lambda *a: None, out_name='0001')
        self.assertFalse(os.path.exists(stale), 'stale .eaf survived an audio-less EIF')
        m.write_eaf(stale, np.full((3840, 2), 12345, dtype=np.int64), 2, 25.0)
        eif = m.convert_clip_to_eif(self.src['stereo24'], d, log=lambda *a: None, out_name='0001')
        self.assertTrue(np.array_equal(self._eaf24(eif)[:, 0], self.L), 'stale .eaf not replaced')

    def test_tga_sequence_to_eif_has_no_audio_and_clears_a_stale_eaf(self):
        import numpy as np
        from PIL import Image
        d = self._dir('e_tga')
        stale = os.path.join(d, '0001.eaf')
        m.write_eaf(stale, np.ones((1920, 2), dtype=np.int64), 1, 25.0)
        t = os.path.join(d, 'f0000.tga')
        Image.new('RGBA', (1920, 1080), (1, 2, 3, 255)).save(t)
        eif = m.convert_tga_seq_to_eif([t], d, 'T', 25.0, log=lambda *a: None, out_name='0001')
        self.assertFalse(os.path.exists(stale))
        self.assertEqual(self._flag(eif), 0x03)

    # ── SWS to EIF, EIF to SWS, and SWS mono ───────────────────────────────
    def _sws(self, src, out_dir, std='1080p25'):
        d = self._dir(out_dir)
        m.convert_clip(self.src[src], 1, d, video_standard=std, include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        return os.path.join(d, '1.SWS')

    def test_sws_to_eif_carries_the_sws_left_and_right(self):
        import numpy as np
        sws = self._sws('stereo16', 's_for_eif')
        a = _sws_audio(sws)
        eif = m.convert_sws_to_eif(sws, self._dir('se'), log=lambda *a: None, out_name='0002')
        got = self._eaf24(eif)
        self.assertTrue(np.array_equal(got[:, 0], a[:, 0] << 8))
        self.assertTrue(np.array_equal(got[:, 1], a[:, 2] << 8))
        self.assertEqual(self._flag(eif), 0x07)

    def test_a_5994_sws_becomes_a_50fps_eif_of_the_same_length(self):
        """Decision A: it used to map 59.94 frames 1:1 onto 50fps (plays slow)
        while the .eaf was padded to the new length."""
        import numpy as np
        sws = self._clip_sws('stereo16', '1080p5994', 'sws5994')
        h = m.HulaSWSHeader(sws)
        a = _sws_audio(sws)
        eif = m.convert_sws_to_eif(sws, self._dir('sws5994_eif'), log=lambda *a: None, out_name='0003')
        e = m.EIFHeader(eif)
        self.assertEqual(e.fps, 50.0)
        self.assertAlmostEqual(e.frame_count / 50.0, h.frame_count / h.fps, delta=1 / 50.0)
        got = self._eaf24(eif)
        self.assertEqual(len(got), e.frame_count * 960)
        n = min(len(a), len(got))
        self.assertTrue(np.array_equal(got[:n, 0], a[:n, 0] << 8))

    def test_an_interlaced_5994_sws_cannot_become_an_eif(self):
        import subprocess
        src = os.path.join(self.tmp, 'p5994.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.2', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=60000/1001', '-c:v', 'prores_ks', src], check=True)
        d = self._dir('i5994')
        m.convert_clip(src, 1, d, video_standard='1080i5994', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        with self.assertRaises(ValueError):
            m.convert_sws_to_eif(os.path.join(d, '1.SWS'), self._dir('i5994_eif'),
                                 log=lambda *a: None, out_name='0004')

    def test_eif_to_sws_puts_the_eaf_on_the_kahuna_channels(self):
        """L on channel 1, R on channel 3, the rest silent; 24-bit keeps its
        top 16 bits."""
        import numpy as np
        eif = self._eif('stereo24', 'es_src')
        d = self._dir('es_out')
        sws = m.convert_eif_to_sws(eif, 9, d, split_fat32=False, log=lambda *a: None)
        a = _sws_audio(sws)
        self.assertIsNotNone(a, 'the SWS header must declare its audio')
        self.assertEqual(len(a), 6 * 1920)
        self.assertTrue(np.array_equal(a[:, 0], self.L >> 8))
        self.assertTrue(np.array_equal(a[:, 2], self.R >> 8))
        others = [c for c in range(16) if c not in (0, 2)]
        self.assertEqual(int(np.abs(a[:, others]).max()), 0)

    def test_eif_without_eaf_to_sws_has_no_audio(self):
        eif = self._eif('silent', 'es_silent_src')
        sws = m.convert_eif_to_sws(eif, 9, self._dir('es_silent'), split_fat32=False,
                                   log=lambda *a: None)
        self.assertIsNone(_sws_audio(sws))

    # ── SWS to SWS (another standard) keeps its audio ─────────────────────
    def _sws_to_sws(self, src_std, out_std, **kw):
        import numpy as np
        # A 25p source for 1080p25; a 50p source for the 50Hz standards (a 25p
        # source cannot become 1080i50 - that same-rate weave is blocked).
        mov = 'stereo16' if src_std == '1080p25' else 'stereo24_50'
        src = self._sws(mov, f's2s_src_{src_std}', std=src_std)
        out = m.convert_sws_to_sws(src, 3, self._dir(f's2s_{src_std}_{out_std}'), out_std,
                                   split_fat32=False, log=lambda *a: None, **kw)
        return _sws_audio(src), out

    def test_sws_to_sws_keeps_its_audio_through_every_standard_change(self):
        """Interlaced to progressive doubles the frames and progressive to
        interlaced halves them; the duration, and so the audio, is the same."""
        import numpy as np
        for src_std, out_std in (('1080p25', '1080p25'), ('1080p50', '1080i50'),
                                 ('1080i50', '1080p50')):
            a, out = self._sws_to_sws(src_std, out_std)
            b = _sws_audio(out)
            with self.subTest(src=src_std, out=out_std):
                self.assertIsNotNone(b, 'the output SWS must carry the audio')
                n = min(len(a), len(b))
                self.assertGreater(n, 0)
                self.assertTrue(np.array_equal(b[:n, 0], a[:n, 0]))
                self.assertTrue(np.array_equal(b[:n, 2], a[:n, 2]))
                h = m.HulaSWSHeader(out)
                self.assertEqual(len(b), h.frame_count * int(round(48000 / h.fps)))

    def test_sws_to_sws_header_states_the_real_file_size(self):
        """Independent review, 2026-10-08: with audio, the header's total size
        (0x1CC) assumed 25fps audio and was wrong for every other rate."""
        for src_std, out_std in (('1080p50', '1080p50'), ('1080i50', '1080p50'),
                                 ('1080p25', '1080p25')):
            _a, out = self._sws_to_sws(src_std, out_std)
            declared = struct.unpack_from('>I', Path(out).read_bytes()[:0x200], 0x1CC)[0]
            with self.subTest(src=src_std, out=out_std):
                self.assertEqual(declared, os.path.getsize(out))

    def test_sws_to_sws_interlaced_to_interlaced_is_not_woven_again(self):
        """Independent review + matrix, 2026-10-08: i50 to i50 wove the
        already-woven frames again - half the length, fields mixed, half the
        audio. Present since the routing lived in the GUI."""
        import numpy as np
        a, out = self._sws_to_sws('1080i50', '1080i50')
        src = m.HulaSWSHeader(self._dir_path('s2s_src_1080i50'))
        h = m.HulaSWSHeader(out)
        self.assertEqual(h.frame_count, src.frame_count)
        b = _sws_audio(out)
        self.assertEqual(len(b), len(a))
        self.assertTrue(np.array_equal(b[:, 0], a[:, 0]))

    def test_sws_to_sws_interlaced_at_another_rate_is_refused(self):
        src = self._sws('stereo24_50', 's2s_ref_i', std='1080i50')
        with self.assertRaises(ValueError):
            m.convert_sws_to_sws(src, 4, self._dir('s2s_ref_i_out'), '1080i5994',
                                 split_fat32=False, log=lambda *a: None)

    def test_sws_to_sws_progressive_at_another_rate_keeps_its_duration(self):
        """Decision A (David, 2026-10-08): convert the rate, so the clip plays
        at the right speed and its audio fits."""
        import numpy as np
        for src_std, out_std in (('1080p50', '1080p25'), ('1080p25', '1080p50'),
                                 ('1080p50', '1080p5994')):
            a, out = self._sws_to_sws(src_std, out_std)
            src_h = m.HulaSWSHeader(self._dir_path(f's2s_src_{src_std}'))
            h = m.HulaSWSHeader(out)
            src_dur = src_h.frame_count / src_h.fps
            with self.subTest(src=src_std, out=out_std):
                self.assertAlmostEqual(h.frame_count / h.fps, src_dur, delta=1.0 / h.fps)
                b = _sws_audio(out)
                n = min(len(a), len(b))
                self.assertTrue(np.array_equal(b[:n, 0], a[:n, 0]))
                # Since 2026-10-11 an SWS keeps its sound's own length (Kahuna Manager), not frames x samples-per-frame.
                self.assertEqual(_sws_sound(out)[0], _sws_sound(self._dir_path(f's2s_src_{src_std}'))[0])

    def test_sws_to_sws_rate_conversion_keeps_the_same_frames_as_other_routes(self):
        """Second review: 50p to 25p kept source frames 1, 3, 5 here but 0, 2, 4
        on every other route. Checks WHICH frames survive, not just how many."""
        import numpy as np
        src = self._sws('stereo24_50', 's2s_phase_src', std='1080p50')
        out = m.convert_sws_to_sws(src, 6, self._dir('s2s_phase'), '1080p25',
                                   split_fat32=False, log=lambda *a: None)
        hs, ho = m.HulaSWSHeader(src), m.HulaSWSHeader(out)
        ds, do = Path(src).read_bytes(), Path(out).read_bytes()
        def frame(h, d, k):
            off = h.data_offset + k * h.plane_size
            return m._hula_decode_frame(d[off:off + h.plane_size], None, h.width, h.height)[0].astype(int)
        for k in range(ho.frame_count):
            o = frame(ho, do, k)
            diffs = [float(np.abs(o - frame(hs, ds, j)).mean()) for j in range(hs.frame_count)]
            with self.subTest(output_frame=k):
                self.assertEqual(int(np.argmin(diffs)), 2 * k, f'diffs {diffs}')

    def test_sws_to_sws_include_audio_off_writes_none(self):
        _a, out = self._sws_to_sws('1080p25', '1080p25', include_audio=False)
        self.assertIsNone(_sws_audio(out))

    def test_the_tk_app_uses_the_engine_sws_to_sws(self):
        """The routing used to be written out inside the GUI (and again in the
        Swift bridge), and both copies dropped the audio. One copy now."""
        src = Path(m.__file__).read_text(encoding='utf-8')
        gui = src[src.index('def launch_gui'):]
        self.assertIn('convert_sws_to_sws(', gui)
        self.assertFalse('does not carry audio through' in src)

    # ── Decision L: EIF writes are atomic ──────────────────────────────────
    def _eif_routes(self, d, tag, cancel=None):
        from PIL import Image
        t = os.path.join(self.tmp, tag + '_t.tga')
        Image.new('RGBA', (1920, 1080), (1, 2, 3, 255)).save(t)
        sws = self._sws('stereo16', tag + '_sws')
        return {
            'clip': lambda: m.convert_clip_to_eif(self.src['stereo24'], d, log=lambda *a: None,
                                                  out_name='0001', cancel_event=cancel),
            'sws': lambda: m.convert_sws_to_eif(sws, d, log=lambda *a: None, out_name='0001',
                                                cancel_event=cancel),
            'tga': lambda: m.convert_tga_seq_to_eif([t], d, 'T', 25.0, log=lambda *a: None,
                                                    out_name='0001', cancel_event=cancel),
        }

    def _previous_pair(self, d):
        import numpy as np
        Path(d, '0001.eif').write_bytes(b'previous good picture')
        m.write_eaf(os.path.join(d, '0001.eaf'), np.full((1920, 2), 77, dtype=np.int64), 1, 25.0)
        return Path(d, '0001.eaf').read_bytes()

    def _assert_untouched(self, d, eaf_bytes):
        self.assertEqual(Path(d, '0001.eif').read_bytes(), b'previous good picture',
                         'the previous .eif was changed')
        self.assertEqual(Path(d, '0001.eaf').read_bytes(), eaf_bytes, 'the previous .eaf was changed')
        self.assertEqual(sorted(os.listdir(d)), ['0001.eaf', '0001.eif'], 'something was left behind')

    def test_a_cancelled_eif_leaves_the_previous_pair_as_it_was(self):
        """Decision L. A cancel used to delete the half-written picture - and
        with it the previous good clip of that name. Nothing changes now."""
        import threading
        cancel = threading.Event(); cancel.set()
        d = self._dir('e_cancel')
        for route, run in self._eif_routes(d, 'e_cancel', cancel).items():
            eaf = self._previous_pair(d)
            with self.subTest(route=route):
                self.assertIsNone(run())
                self._assert_untouched(d, eaf)

    def test_a_cancel_into_an_empty_folder_leaves_nothing(self):
        """A partial file with a valid slot name could be loaded onto a desk
        by mistake (David, 2026-10-08)."""
        import threading
        cancel = threading.Event(); cancel.set()
        d = self._dir('e_cancel_empty')
        for route, run in self._eif_routes(d, 'e_cancel_empty', cancel).items():
            with self.subTest(route=route):
                self.assertIsNone(run())
                self.assertEqual(os.listdir(d), [])

    def test_a_failure_midway_leaves_the_previous_pair_as_it_was(self):
        from unittest import mock
        d = self._dir('e_fail')
        routes = self._eif_routes(d, 'e_fail')
        boom = mock.Mock(side_effect=RuntimeError('encoder failed'))
        for route, run in routes.items():
            eaf = self._previous_pair(d)
            with self.subTest(route=route), \
                    mock.patch.object(m, '_encode_eif_frame_from_yuv', boom), \
                    mock.patch.object(m, '_encode_eif_frame_from_rgba', boom):
                with self.assertRaises(RuntimeError):
                    run()
                self._assert_untouched(d, eaf)

    def test_a_failed_eaf_write_leaves_the_previous_pair_as_it_was(self):
        """The picture finished but the sound did not: neither may replace
        the previous pair, or a new picture would play an old clip's sound."""
        from unittest import mock
        d = self._dir('e_fail_eaf')
        routes = self._eif_routes(d, 'e_fail_eaf')
        for route in ('clip', 'sws'):
            eaf = self._previous_pair(d)
            with self.subTest(route=route), \
                    mock.patch.object(m, 'write_eaf', mock.Mock(side_effect=OSError('disk full'))):
                with self.assertRaises(OSError):
                    routes[route]()
                self._assert_untouched(d, eaf)

    def test_a_finished_eif_replaces_the_previous_pair_and_leaves_no_partial(self):
        d = self._dir('e_ok')
        for route, run in self._eif_routes(d, 'e_ok').items():
            self._previous_pair(d)
            with self.subTest(route=route):
                out = run()
                self.assertEqual(m.EIFHeader(out).frame_count > 0, True)
                want = ['0001.eaf', '0001.eif'] if route != 'tga' else ['0001.eif']
                self.assertEqual(sorted(os.listdir(d)), want)

    def test_an_unfinished_eif_is_never_a_dot_named_file_in_the_destination(self):
        """In a folder iCloud syncs, iCloud flags a dot-named file hidden and
        the flag survives the rename, so finished EIFs vanished from Finder
        (David, 2026-10-20). Measured in an iCloud folder: 6 of 18 hidden with
        `.<name>.partial`, none of 36 with the partial file inside a dot-named
        FOLDER under a plain name. So the picture and its sound are written
        inside such a folder, and only a plain-named file is renamed out."""
        from unittest import mock
        d = self._dir('e_nodot')
        for route, run in self._eif_routes(d, 'e_nodot').items():
            with self.subTest(route=route), \
                    mock.patch.object(m.os, 'replace', wraps=os.replace) as spy:
                self.assertIsNotNone(run())
                moves = [(a[0], a[1]) for a, _ in spy.call_args_list
                         if os.path.dirname(a[1]) == d and a[1].endswith(('.eif', '.eaf'))]
                self.assertTrue(moves, 'nothing was renamed into place')
                for src, dst in moves:
                    self.assertFalse(os.path.basename(src).startswith('.'),
                                     f'{os.path.basename(dst)} was written as a dot-named file')
                    self.assertTrue(os.path.basename(os.path.dirname(src)).startswith('.'),
                                    f'{os.path.basename(dst)} was not written inside a hidden folder')
                    self.assertNotEqual(os.path.dirname(src), d)
                self.assertEqual([f for f in os.listdir(d) if f.startswith('.')], [],
                                 'the partial folder was left behind')

    def test_the_tk_app_does_not_mark_a_cancelled_eif_done(self):
        """Independent review, 2026-10-08: the EIF converters return None when
        cancelled (and delete the partial file), but the Tk batch appended 'OK'
        regardless, so the row showed done and a re-run skipped it."""
        src = Path(m.__file__).read_text(encoding='utf-8')
        body = src[src.index('        def _run_to_eif():'):]
        body = body[:body.index('        def _run_to_tga_seq():')]
        self.assertIn('made is None', body, 'the converter result must be checked')
        self.assertLess(body.index('made is None'), body.index("results.append((out_name, name, 'OK'))"))

    # ── MOV to SWS at another frame rate (decision A, 2026-10-08) ──────────
    def _clip_sws(self, src, std, out_dir):
        d = self._dir(out_dir)
        m.convert_clip(self.src[src], 1, d, video_standard=std, include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        return os.path.join(d, '1.SWS')

    def test_a_progressive_clip_at_another_rate_keeps_its_duration_and_audio(self):
        """It kept every frame and stamped the standard's rate, so 25p on a
        1080p50 SWS played at double speed with audio sized for 25fps."""
        import numpy as np
        for src, std, src_dur in (('stereo16', '1080p50', 0.24), ('stereo24_50', '1080p25', 0.12),
                                  ('stereo16', '1080p5994', 0.24)):
            out = self._clip_sws(src, std, f'rate_{src}_{std}')
            h = m.HulaSWSHeader(out)
            a = _sws_audio(out)
            with self.subTest(src=src, std=std):
                self.assertAlmostEqual(h.frame_count / h.fps, src_dur, delta=1.0 / h.fps)
                # Since 2026-10-11 an SWS keeps its sound's own length (Kahuna Manager), not frames x samples-per-frame.
                self.assertEqual(_sws_sound(out)[0], round(src_dur * 48000))
                ref = self.L16 if src == 'stereo16' else (self.L[:6 * 960] >> 8)
                n = min(len(ref), len(a))
                self.assertTrue(np.array_equal(a[:n, 0], ref[:n]))

    def test_an_interlaced_clip_at_another_interlaced_rate_is_refused(self):
        import subprocess
        src = os.path.join(self.tmp, 'i25.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.24', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=25', '-vf', 'setfield=tff',
                        '-flags', '+ilme+ildct', '-c:v', 'prores_ks', src], check=True)
        with self.assertRaises(ValueError):
            m.convert_clip(src, 1, self._dir('i25_to_i5994'), video_standard='1080i5994',
                           include_audio=False, split_fat32=False, log=lambda *a: None)

    # ── Dual mono: two mono tracks (decision E, 2026-10-08) ────────────────
    def _dual_mono(self):
        import subprocess, wave, numpy as np
        w1, w2 = os.path.join(self.tmp, 'dm1.wav'), os.path.join(self.tmp, 'dm2.wav')
        for path, data in ((w1, self.L16), (w2, self.R16)):
            with wave.open(path, 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
                w.writeframes(data.astype('<i2').tobytes())
        out = os.path.join(self.tmp, 'dualmono.mov')
        if not os.path.exists(out):
            subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.24', '-f', 'lavfi',
                            '-i', 'testsrc=size=192x108:rate=25', '-i', w1, '-i', w2,
                            '-map', '0:v', '-map', '1:a', '-map', '2:a', '-c:v', 'prores_ks',
                            '-c:a', 'pcm_s16le', out], check=True)
        return out

    def test_dual_mono_puts_track_1_left_and_track_2_right(self):
        """Independent review: track 1 went to both sides and track 2 was
        thrown away. Common in broadcast ProRes."""
        import numpy as np
        src = self._dual_mono()
        d = self._dir('dm_sws')
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        a = _sws_audio(os.path.join(d, '1.SWS'))
        self.assertTrue(np.array_equal(a[:, 0], self.L16), 'SWS left is not track 1')
        self.assertTrue(np.array_equal(a[:, 2], self.R16), 'SWS right is not track 2')
        eif = m.convert_clip_to_eif(src, self._dir('dm_eif'), log=lambda *a: None, out_name='0001')
        got = self._eaf24(eif)
        self.assertTrue(np.array_equal(got[:, 0], self.L16 << 8), 'EIF left is not track 1')
        self.assertTrue(np.array_equal(got[:, 1], self.R16 << 8), 'EIF right is not track 2')

    def test_a_split_sws_keeps_its_audio(self):
        """Decision F (2026-10-08) left the audio out of a split SWS because the
        split layout's audio was unknown. K-Watch's own split file (961,
        2026-10-11) settled it: the sound stays, at the end of the stream.
        Superseded; the full comparison is TestSplitSwsIsKWatchs."""
        import numpy as np
        eif = self._eif('stereo24', 'split_src')
        d = self._dir('split_out')
        old_limit = m.FAT32_LIMIT
        m.FAT32_LIMIT = 1024 * 1024          # force a split on a small clip
        try:
            m.convert_eif_to_sws(eif, 5, d, split_fat32=True, log=lambda *a: None)
        finally:
            m.FAT32_LIMIT = old_limit
        self.assertTrue(m.split_parts(os.path.join(d, '5.SWS')), 'the clip should have been split')
        got = np.frombuffer(m.read_sws_stereo16(os.path.join(d, '5.SWS')), '<i2').reshape(-1, 2)
        self.assertTrue(np.array_equal(got[:, 0], self.L >> 8))

    def test_a_failed_eif_leaves_nothing_half_written(self):
        """Independent review, 2026-10-08: a failure partway through (not a
        cancel) left a partial .eif with a valid slot name."""
        import numpy as np
        from PIL import Image
        d = self._dir('e_fail')
        t = [os.path.join(d, f'f{i:04d}.tga') for i in range(3)]
        for p in t:
            Image.new('RGBA', (1920, 1080), (1, 2, 3, 255)).save(p)
        sws = self._sws('stereo16', 'e_fail_sws')
        routes = {
            'clip': lambda: m.convert_clip_to_eif(self.src['stereo24'], d, log=lambda *a: None,
                                                  out_name='0001'),
            'sws': lambda: m.convert_sws_to_eif(sws, d, log=lambda *a: None, out_name='0001'),
            'tga': lambda: m.convert_tga_seq_to_eif(t, d, 'T', 25.0, log=lambda *a: None,
                                                    out_name='0001'),
        }
        encoders = ('_encode_eif_frame_from_yuv', '_encode_eif_frame_from_rgba')
        for route, run in routes.items():
            m.write_eaf(os.path.join(d, '0001.eaf'), np.ones((1920, 2), dtype=np.int64), 1, 25.0)
            real = {fn: getattr(m, fn) for fn in encoders}
            calls = [0]
            def wrap(fn):
                def boom(*a, **k):
                    calls[0] += 1
                    if calls[0] == 2:
                        raise OSError('disk full (simulated)')
                    return real[fn](*a, **k)
                return boom
            for fn in encoders:
                setattr(m, fn, wrap(fn))
            try:
                with self.subTest(route=route):
                    with self.assertRaises(OSError):
                        run()
                    self.assertFalse(os.path.exists(os.path.join(d, '0001.eif')), 'partial .eif left')
                    # Decision L: a failure changes nothing, so an existing
                    # .eaf stays as it was and no partial file is left.
                    self.assertTrue(os.path.exists(os.path.join(d, '0001.eaf')), 'old .eaf deleted')
                    self.assertEqual([f for f in os.listdir(d) if f.startswith('.')], [])
            finally:
                for fn in encoders:
                    setattr(m, fn, real[fn])

    def _two_track_mov(self, name, t1, t2, layout1=None, layout2=None, stereo2=None):
        """A MOV with two audio tracks of known samples. t1/t2: int16 arrays;
        stereo2: a second channel for track 2 (making it stereo); layout1/2:
        ffmpeg channel-layout labels to stamp on each track."""
        import subprocess, wave, numpy as np
        out = os.path.join(self.tmp, name + '.mov')
        w1, w2 = os.path.join(self.tmp, name + '_1.wav'), os.path.join(self.tmp, name + '_2.wav')
        def wav(path, chans):
            a = np.stack(chans, 1).astype('<i2')
            with wave.open(path, 'wb') as w:
                w.setnchannels(a.shape[1]); w.setsampwidth(2); w.setframerate(48000)
                w.writeframes(a.tobytes())
        wav(w1, [t1]); wav(w2, [t2] if stereo2 is None else [t2, stereo2])
        graph = []
        maps = ['-map', '0:v']
        for i, lay in ((1, layout1), (2, layout2)):
            if lay:
                graph.append(f'[{i}:a]aformat=channel_layouts={lay}[a{i}]'); maps += ['-map', f'[a{i}]']
            else:
                maps += ['-map', f'{i}:a']
        cmd = [m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.24', '-f', 'lavfi',
               '-i', 'testsrc=size=192x108:rate=25', '-i', w1, '-i', w2]
        if graph:
            cmd += ['-filter_complex', ';'.join(graph)]
        subprocess.run(cmd + maps + ['-c:v', 'prores_ks', '-c:a', 'pcm_s16le', out], check=True)
        return out

    def _sws_and_eaf_lr(self, src, tag):
        import numpy as np
        d = self._dir(f'tt_{tag}')
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        a = _sws_audio(os.path.join(d, '1.SWS'))
        eif = m.convert_clip_to_eif(src, self._dir(f'tt_{tag}_eif'), log=lambda *a: None,
                                    out_name='0001')
        self.assertTrue(os.path.exists(m.eaf_path_for(eif)), 'the EIF must carry its audio')
        e = self._eaf24(eif) >> 8
        return a[:, 0], a[:, 2], e[:, 0], e[:, 1]

    def test_dual_mono_survives_a_stereo_second_track_and_channel_labels(self):
        """Second review, 2026-10-08: ffmpeg's track merge reorders channels by
        their labels. A stereo second track lost track 1; FR/FL-labelled tracks
        swapped; FC+FL gave an EIF with no audio at all."""
        import numpy as np
        L, R, X = self.L16, self.R16, (self.L16 // 2)
        cases = {
            'mono_then_stereo': dict(t1=L, t2=R, stereo2=X),
            'labelled_FR_FL': dict(t1=L, t2=R, layout1='FR', layout2='FL'),
            'labelled_FC_FL': dict(t1=L, t2=R, layout1='FC', layout2='FL'),
        }
        for name, kw in cases.items():
            src = self._two_track_mov(name, **kw)
            sl, sr, el, er = self._sws_and_eaf_lr(src, name)
            with self.subTest(case=name):
                self.assertTrue(np.array_equal(sl, L), 'SWS left must be track 1')
                self.assertTrue(np.array_equal(sr, R), 'SWS right must be track 2')
                self.assertTrue(np.array_equal(el[:len(L)], L), 'EIF left must be track 1')
                self.assertTrue(np.array_equal(er[:len(R)], R), 'EIF right must be track 2')

    def test_dual_mono_with_a_shorter_second_track_keeps_all_of_track_1(self):
        import numpy as np
        src = self._two_track_mov('short_t2', t1=self.L16, t2=self.R16[:3000])
        sl, sr, el, er = self._sws_and_eaf_lr(src, 'short_t2')
        self.assertTrue(np.array_equal(sl, self.L16), 'track 1 was cut short')
        self.assertTrue(np.array_equal(sr[:3000], self.R16[:3000]))
        self.assertEqual(int(np.abs(sr[3000:]).max()), 0, 'right must be silent after track 2 ends')
        self.assertTrue(np.array_equal(el[:len(self.L16)], self.L16))

    def test_a_failure_before_writing_does_not_delete_the_previous_eif(self):
        """Second review: the failure cleanup wrapped the opening of the output
        itself, so a read-only existing 0001.eif made the conversion fail AND
        deleted that good file and its .eaf, logging a false message."""
        import numpy as np, stat
        d = self._dir('e_ro')
        good = os.path.join(d, '0001.eif')
        Path(good).write_bytes(b'previous good picture')
        m.write_eaf(os.path.join(d, '0001.eaf'), np.ones((1920, 2), dtype=np.int64), 1, 25.0)
        os.chmod(good, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        self.addCleanup(os.chmod, good, stat.S_IRUSR | stat.S_IWUSR)
        sws = self._sws('stereo16', 'e_ro_sws')
        from PIL import Image
        t = os.path.join(self.tmp, 'ro_t.tga'); Image.new('RGBA', (1920, 1080)).save(t)
        routes = {
            'clip': lambda: m.convert_clip_to_eif(self.src['stereo24'], d, log=lambda *a: None, out_name='0001'),
            'sws': lambda: m.convert_sws_to_eif(sws, d, log=lambda *a: None, out_name='0001'),
            'tga': lambda: m.convert_tga_seq_to_eif([t], d, 'T', 25.0, log=lambda *a: None, out_name='0001'),
        }
        for route, run in routes.items():
            with self.subTest(route=route):
                with self.assertRaises(PermissionError):
                    run()
                self.assertTrue(os.path.exists(good), 'the previous .eif was deleted')
                self.assertEqual(Path(good).read_bytes(), b'previous good picture')
                self.assertTrue(os.path.exists(os.path.join(d, '0001.eaf')), 'the previous .eaf was deleted')

    def test_the_tk_app_does_not_mark_a_cancelled_eif_to_sws_done(self):
        """Second review: the sibling of the EIF-output fix. A cancelled EIF to
        SWS returned an empty result but the Tk batch appended 'OK'."""
        src = Path(m.__file__).read_text(encoding='utf-8')
        body = src[src.index('        def _run_to_sws():'):]
        body = body[:body.index("results.append((fnum, Path(item['path']).stem, 'OK'))")]
        self.assertIn('if not made', body[body.index("if item['type'] == 'eif':"):])

    def test_a_cancelled_eif_to_sws_returns_nothing_and_writes_nothing(self):
        import threading
        cancel = threading.Event(); cancel.set()
        eif = self._eif('stereo24', 'c_e2s_src')
        d = self._dir('c_e2s')
        self.assertIsNone(m.convert_eif_to_sws(eif, 7, d, split_fat32=False, log=lambda *a: None,
                                               cancel_event=cancel))
        self.assertFalse(os.path.exists(os.path.join(d, '7.SWS')))

    def test_mono_to_sws_goes_to_both_kahuna_channels(self):
        """Decision 2026-10-08. v1.11.0 put mono on the left only."""
        import numpy as np
        a = _sws_audio(self._sws('mono16', 's_mono'))
        self.assertTrue(np.array_equal(a[:, 0], self.L16))
        self.assertTrue(np.array_equal(a[:, 2], self.L16))

    def test_stereo_to_sws_is_unchanged(self):
        import numpy as np
        a = _sws_audio(self._sws('stereo16', 's_stereo'))
        self.assertTrue(np.array_equal(a[:, 0], self.L16))
        self.assertTrue(np.array_equal(a[:, 2], self.R16))
        others = [c for c in range(16) if c not in (0, 2)]
        self.assertEqual(int(np.abs(a[:, others]).max()), 0)


class TestKFrameTgaFromTheSource(unittest.TestCase):
    """Decision 44 (2026-10-08), engine half: K-Frame TGA works its output out
    from the SOURCE. A TGA sequence has no rate or scan of its own - the desk
    imports frames at whatever it is set to - so the only real choice is for a
    progressive source at 50fps or more, which a 50i desk wants woven in pairs.
    Anything already interlaced, or at 25fps, goes through frame for frame.

    The bug this fixes: a 1080i50 standard wove an ALREADY interlaced MOV a
    second time, giving half the frames with fields from two different frames
    in each (found 2026-10-07 preparing the desk tests). Driven through
    _hula_run_batch, the dispatcher both apps call."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            raise unittest.SkipTest('ffmpeg not available')
        import subprocess
        from PIL import Image
        cls.tmp = tempfile.mkdtemp()
        ff = m._get_ffmpeg_path('ffmpeg')

        def mov(name, fps, interlaced=False):
            out = os.path.join(cls.tmp, name + '.mov')
            cmd = [ff, '-y', '-v', 'error', '-t', f'{6 / fps:g}', '-f', 'lavfi',
                   '-i', f'testsrc=size=192x108:rate={fps}']
            if interlaced:
                cmd += ['-vf', 'setfield=tff', '-flags', '+ilme+ildct']
            subprocess.run(cmd + ['-c:v', 'prores_ks', out], check=True)
            return out
        cls.i25 = mov('i25', 25, interlaced=True)
        cls.p25 = mov('p25', 25)
        cls.p50 = mov('p50', 50)

        tgas = []
        for i in range(4):
            t = os.path.join(cls.tmp, f'f{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (40 * i, 90, 140, 255)).save(t)
            tgas.append(t)
        d = os.path.join(cls.tmp, 'eifs')
        os.makedirs(d)
        cls.e25 = m.convert_tga_seq_to_eif(tgas, d, 'E', 25.0, log=lambda *a: None, out_name='0025')
        cls.e50 = m.convert_tga_seq_to_eif(tgas, d, 'E', 50.0, log=lambda *a: None, out_name='0050')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _tgas(self, src, standard):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], out, m.HULA_TARGET_KFRAME_TGA, standard=standard,
                          log=lambda *a: None)
        return sorted(Path(out).rglob('*.tga'))

    def _source_frames(self, src):
        """The source frames as decision I says they arrive: 1920x1080 RGBA,
        an interlaced source scaled a field at a time."""
        import numpy as np, subprocess
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', src,
                              '-vf', 'scale=1920:1080:interl=1',
                              '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'],
                             capture_output=True, check=True).stdout
        return np.frombuffer(raw, dtype=np.uint8).reshape(-1, 1080, 1920, 4)

    def test_an_interlaced_mov_is_never_woven_again(self):
        import numpy as np
        from PIL import Image
        frames = self._tgas(self.i25, '1080i50')
        src = self._source_frames(self.i25)
        self.assertEqual(len(frames), len(src), 'an interlaced source must keep every frame')
        for i, f in enumerate(frames):
            with self.subTest(frame=i):
                got = np.array(Image.open(f).convert('RGBA'))
                self.assertTrue(np.array_equal(got, src[i]))
                if i + 1 < len(src):
                    self.assertFalse(np.array_equal(got, src[i + 1]), 'frames are not told apart')

    def test_a_25p_mov_keeps_every_frame_on_an_interlaced_standard(self):
        self.assertEqual(len(self._tgas(self.p25, '1080i50')), 6)

    def test_a_50p_mov_is_woven_for_an_interlaced_desk(self):
        self.assertEqual(len(self._tgas(self.p50, '1080i50')), 3)

    def test_a_50p_mov_keeps_every_frame_for_a_progressive_desk(self):
        self.assertEqual(len(self._tgas(self.p50, '1080p50')), 6)

    def test_a_25fps_eif_goes_through_on_an_interlaced_standard(self):
        """A 25fps EIF holds woven 50i (the desk stores it that way, 2026-10-07).
        It used to be refused with an error."""
        self.assertEqual(len(self._tgas(self.e25, '1080i50')), 4)

    def test_a_50fps_eif_is_woven_for_an_interlaced_desk(self):
        self.assertEqual(len(self._tgas(self.e50, '1080i50')), 2)

    # ── Sony TGA follows the same rule (David, 2026-10-08) ─────────────────
    def _sony(self, src, standard):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], out, m.HULA_TARGET_SONY_TGA, standard=standard,
                          clip_name='TEST', log=lambda *a: None)
        return sorted(p.name for p in Path(out).rglob('*.tga'))

    def test_sony_never_weaves_an_interlaced_mov_again(self):
        import numpy as np
        from PIL import Image
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([self.i25], out, m.HULA_TARGET_SONY_TGA, standard='1080i50',
                          clip_name='TEST', log=lambda *a: None)
        frames = sorted(Path(out).rglob('*.tga'))
        src = self._source_frames(self.i25)
        self.assertEqual([f.name for f in frames], [f'TEST{i:04d}.tga' for i in range(len(src))])
        for i, f in enumerate(frames):
            with self.subTest(frame=i):
                got = np.array(Image.open(f).convert('RGBA'))
                self.assertTrue(np.array_equal(got, src[i]))
                if i + 1 < len(src):
                    self.assertFalse(np.array_equal(got, src[i + 1]), 'frames are not told apart')

    def test_sony_takes_a_25fps_eif_frame_for_frame(self):
        self.assertEqual(len(self._sony(self.e25, '1080i50')), 4)

    def test_sony_still_weaves_a_50p_source(self):
        self.assertEqual(self._sony(self.p50, '1080i50'), [f'TEST{i:04d}.tga' for i in range(3)])
        self.assertEqual(len(self._sony(self.e50, '1080i50')), 2)

    def test_the_desk_question_is_asked_only_for_fast_progressive_sources(self):
        """The app asks "Is the desk 50p or 50i?" only when the answer changes
        the output."""
        self.assertTrue(m.kframe_tga_asks_desk_format(self.p50))
        self.assertTrue(m.kframe_tga_asks_desk_format(self.e50))
        self.assertFalse(m.kframe_tga_asks_desk_format(self.i25))
        self.assertFalse(m.kframe_tga_asks_desk_format(self.p25))
        self.assertFalse(m.kframe_tga_asks_desk_format(self.e25))

    def test_the_desk_question_for_sws_sources(self):
        """Review: the helper's SWS branch had no test."""
        d = tempfile.mkdtemp(dir=self.tmp)
        m.convert_clip(self.p50, 1, d, video_standard='1080p50', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        m.convert_clip(self.p50, 2, d, video_standard='1080i50', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        self.assertTrue(m.kframe_tga_asks_desk_format(os.path.join(d, '1.SWS')))
        self.assertFalse(m.kframe_tga_asks_desk_format(os.path.join(d, '2.SWS')))


class TestInterlacedTgaToEif(unittest.TestCase):
    """An interlaced TGA sequence becomes an EIF the way a K-Frame stores 50i:
    the woven frames as they are, at 25fps. Desk session 2026-10-07: the
    desk's own import of a 50i MOV stored woven 25fps frames, and MacHuna's
    woven 25fps EIF (0912) played correctly on a 1080i 25Hz desk. This route
    used to deinterlace to 50fps progressive, disagreeing with both."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _woven(self, n, size=(1920, 1080)):
        """Frames whose two fields are different colours, as interlace is."""
        import numpy as np
        from PIL import Image
        paths = []
        for i in range(n):
            a = np.zeros((size[1], size[0], 4), dtype=np.uint8)
            a[0::2] = (200, 30 + 40 * i, 30, 255)      # top field
            a[1::2] = (30, 30, 200, 255)               # bottom field
            p = os.path.join(self.tmp, f'w{size[0]}_{i:04d}.tga')
            Image.fromarray(a, 'RGBA').save(p)
            paths.append(p)
        return paths

    def _head(self, eif):
        h = Path(eif).read_bytes()[:0x100]
        return (struct.unpack_from('<I', h, 0x06C)[0], struct.unpack_from('<I', h, 0x0FC)[0],
                struct.unpack_from('<I', h, 0x064)[0])

    def test_woven_frames_are_kept_one_for_one_at_25fps(self):
        tgas = self._woven(4)
        for asked in (25.0, 50.0):
            d = tempfile.mkdtemp(dir=self.tmp)
            eif = m.convert_tga_seq_to_eif(tgas, d, 'I', asked, log=lambda *a: None,
                                           out_name='0001', source_interlaced=True)
            with self.subTest(fps_asked=asked):
                self.assertEqual(self._head(eif), (4, 40000, 0x00010484))

    def test_the_picture_is_exactly_the_woven_frames(self):
        """Same bytes as writing those frames as a plain 25fps sequence: no
        deinterlacing, no field blending."""
        tgas = self._woven(3)
        a = m.convert_tga_seq_to_eif(tgas, tempfile.mkdtemp(dir=self.tmp), 'I', 25.0,
                                     log=lambda *a: None, out_name='0001', source_interlaced=True)
        b = m.convert_tga_seq_to_eif(tgas, tempfile.mkdtemp(dir=self.tmp), 'I', 25.0,
                                     log=lambda *a: None, out_name='0001')
        self.assertEqual(Path(a).read_bytes(), Path(b).read_bytes())

    def test_scaling_keeps_the_fields_apart(self):
        """A 720-line interlaced source scaled to 1080 must not blend its two
        fields into each other."""
        import numpy as np
        tgas = self._woven(1, size=(1280, 720))
        eif = m.convert_tga_seq_to_eif(tgas, self.tmp, 'S', 25.0, log=lambda *a: None,
                                       out_name='0001', source_interlaced=True)
        h = m.EIFHeader(eif)
        with open(eif, 'rb') as f:
            f.seek(h.video_start)
            w = np.frombuffer(f.read(m._EIF_UNIT_BYTES), dtype='<u4').reshape(360, 1920)
        y = ((w >> 10) & 0x3FF).astype(int)[:, 960]
        top, bottom = y[0::2], y[1::2]
        # The two fields stay distinct all the way down: every top-field line
        # keeps one value, every bottom-field line the other.
        self.assertEqual(len(set(top[2:-2])), 1, 'top field lines were blended')
        self.assertEqual(len(set(bottom[2:-2])), 1, 'bottom field lines were blended')
        self.assertNotEqual(top[10], bottom[10])


class TestTkPlayerEifAudio(unittest.TestCase):
    """The Tk Video Player played EIF clips silent: EIFHeader.has_audio was a
    hard-coded False with a "not decoded yet" TODO. It now plays the .eaf."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _eif_with_audio(self):
        import numpy as np
        from PIL import Image
        t = os.path.join(self.tmp, 'f0000.tga')
        Image.new('RGBA', (1920, 1080), (5, 6, 7, 255)).save(t)
        eif = m.convert_tga_seq_to_eif([t], self.tmp, 'P', 25.0, log=lambda *a: None, out_name='0001')
        rng = np.random.default_rng(9)
        stereo = rng.integers(-(1 << 23), 1 << 23, (1920, 2))
        m.write_eaf(m.eaf_path_for(eif), stereo, 1, 25.0)
        return eif, stereo

    def test_the_player_gets_the_eaf_on_its_kahuna_channels(self):
        import numpy as np
        eif, stereo = self._eif_with_audio()
        pcm = m._player_audio_for_eif(eif)
        self.assertIsNotNone(pcm)
        a = np.frombuffer(pcm, dtype='<i2').reshape(-1, 16)
        self.assertTrue(np.array_equal(a[:, 0], stereo[:, 0] >> 8))
        self.assertTrue(np.array_equal(a[:, 2], stereo[:, 1] >> 8))
        self.assertEqual(int(np.abs(a[:, [1] + list(range(3, 16))]).max()), 0)

    def test_eif_header_reports_its_companion(self):
        eif, _ = self._eif_with_audio()
        self.assertTrue(m.EIFHeader(eif).has_audio)
        os.remove(m.eaf_path_for(eif))
        self.assertFalse(m.EIFHeader(eif).has_audio)
        self.assertIsNone(m._player_audio_for_eif(eif))

    def test_a_folder_of_eifs_with_audio_says_so(self):
        """The Tk app shows Include audio only when the scan reports audio;
        EIF folders always said none, so EIF to SWS could not offer it."""
        eif, _ = self._eif_with_audio()
        _items, itype, has_aud, _seq = m._scan_folder_unified(self.tmp)
        self.assertEqual(itype, 'from_eif')
        self.assertTrue(has_aud)
        os.remove(m.eaf_path_for(eif))
        self.assertFalse(m._scan_folder_unified(self.tmp)[2])

    def test_an_unreadable_sws_beside_eifs_does_not_break_the_scan(self):
        """Independent review, 2026-10-08: macOS writes hidden ._ companions on
        FAT32 sticks. A ._1.SWS beside an EIF made the whole folder fail to
        load, because the v1.12.0 audio check read every SWS unguarded."""
        eif, _ = self._eif_with_audio()
        os.remove(m.eaf_path_for(eif))     # no audio, so the scan has to read the SWS
        Path(self.tmp, '._1.SWS').write_bytes(b'\x00' * 4096)
        _items, itype, has_aud, _seq = m._scan_folder_unified(self.tmp)
        self.assertEqual(itype, 'mixed_eif_sws')
        self.assertFalse(has_aud)

    def test_the_tk_app_passes_include_audio_to_eif_to_sws(self):
        src = Path(m.__file__).read_text(encoding='utf-8')
        gui = src[src.index('def launch_gui'):]
        call = gui[gui.index('convert_eif_to_sws('):]
        call = call[:call.index('results.append')]     # the whole call
        self.assertIn('include_audio=include_audio_var.get()', call)

    def test_the_player_loader_uses_it(self):
        src = Path(m.__file__).read_text(encoding='utf-8')
        body = src[src.index('    def _load_eif(self, path: str):'):]
        body = body[:body.index('\n    def ', 10)]
        self.assertIn('_player_audio_for_eif(', body)


class TestEifEncodingFromRgb(unittest.TestCase):
    """The RGB-to-EIF encoder (TGA sequences, and SWS that needs scaling)
    picked every other pixel's colour and truncated instead of rounding, so
    every such EIF was slightly dark and its colour aliased at sharp edges.
    Adopted 2026-10-08: round, and filter the colour [1,2,1] centred on the
    sample that is kept, which brought the TGA route much closer to the
    desk-proven MOV route."""

    def _planes(self, rgba):
        import numpy as np
        u0, u1, u2 = m._encode_eif_frame_from_rgba(rgba)
        w = np.frombuffer(u0 + u1 + u2, dtype='<u4').reshape(1080, 1920)
        C = (w & 0x3FF).astype(int)
        return ((w >> 10) & 0x3FF).astype(int), C[:, 0::2], C[:, 1::2], ((w >> 20) & 0x3FF).astype(int)

    def test_values_are_rounded_not_truncated(self):
        import numpy as np
        rgba = np.full((1080, 1920, 4), (128, 128, 128, 128), dtype=np.uint8)
        Y, Cb, Cr, K = self._planes(rgba)
        # 128/255 * 876 + 64 = 503.72: rounds to 504, truncation gave 503.
        self.assertEqual(int(Y[0, 0]), 504)
        self.assertEqual(int(K[0, 0]), 504)
        self.assertEqual((int(Cb[0, 0]), int(Cr[0, 0])), (512, 512))

    def test_colour_at_a_sharp_edge_is_filtered_not_picked(self):
        import numpy as np
        rgba = np.zeros((1080, 1920, 4), dtype=np.uint8); rgba[..., 3] = 255
        rgba[:, :1001] = (255, 0, 0, 255)     # red up to and including column 1000
        rgba[:, 1001:] = (0, 0, 255, 255)     # blue from column 1001
        _Y, Cb, _Cr, _K = self._planes(rgba)
        cb = lambda rgb: (rgb[2] / 255 - (0.2126 * rgb[0] + 0.0722 * rgb[2]) / 255) / 1.8556 * 896 + 512
        red, blue = cb((255, 0, 0)), cb((0, 0, 255))
        self.assertEqual(int(Cb[0, 499]), int(np.rint(red)))                     # column 998: all red
        # Column 1000 is red, its neighbours 999 (red) and 1001 (blue):
        # (red + 2*red + blue) / 4. Picking would have given pure red.
        self.assertEqual(int(Cb[0, 500]), int(np.rint((red * 3 + blue) / 4)))    # column 1000: blended
        self.assertEqual(int(Cb[0, 501]), int(np.rint(blue)))                    # column 1002: all blue

    @unittest.skipUnless((DESK_2026_10_07 / '0912.eif').exists(),
                         'desk-session files not on this machine')
    def test_tga_route_sits_close_to_the_desk_proven_mov_route(self):
        """TNTS's own TGAs (which loaded correctly on the K-Frame) against
        0912, the desk-proven EIF of the same picture from the 12-bit MOV."""
        import numpy as np
        from PIL import Image
        tgas = sorted((DESK_2026_10_07 / 'tga' / 'as_1080p50' / 'TNTS 50i').glob('*.tga'))
        if not tgas:
            self.skipTest('TNTS TGAs not present')
        ref = (DESK_2026_10_07 / '0912.eif').read_bytes()
        U, H = m._EIF_UNIT_BYTES, 18260
        for n in (12, 20):
            Y, _cb, _cr, _k = self._planes(np.array(Image.open(tgas[n]).convert('RGBA')))
            w = np.frombuffer(ref[H + n * 3 * U:H + (n + 1) * 3 * U], dtype='<u4').reshape(1080, 1920)
            ry = ((w >> 10) & 0x3FF).astype(int)
            with self.subTest(frame=n):
                self.assertLess(abs(float(np.mean(Y - ry))), 0.1, 'brightness is biased')
                self.assertLess(float(np.abs(Y - ry).mean()), 0.2)


class TestEifFromAKeyedClipOfAnySize(unittest.TestCase):
    """Found by the full conversion matrix, 2026-10-08, and present since EIF
    output began: a MOV with a key that was not already 1920x1080 crashed on
    the way to EIF. The picture was scaled to 1920x1080 but the key was
    extracted at the source size, so the key ran out a few lines in."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_small_keyed_clip_becomes_an_eif_with_its_key_in_place(self):
        import numpy as np, subprocess
        src = os.path.join(self.tmp, 'small.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.12', '-f', 'lavfi',
                        '-i', 'testsrc2=size=192x108:rate=25', '-vf',
                        "format=yuva444p12le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(X,96),4095,0)'",
                        '-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le', src], check=True)
        eif = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0001')
        h = m.EIFHeader(eif)
        self.assertEqual(h.frame_count, 3)
        with open(eif, 'rb') as f:
            f.seek(h.video_start + 3 * m._EIF_UNIT_BYTES)       # second frame
            w = np.frombuffer(f.read(3 * m._EIF_UNIT_BYTES), dtype='<u4').reshape(1080, 1920)
        key = ((w >> 20) & 0x3FF).astype(int)
        # Opaque on the left half, clear on the right, scaled with the picture.
        self.assertGreater(key[540, 400], 900)
        self.assertLess(key[540, 1500], 100)


class TestInterlacedTgaToProgressiveSws(unittest.TestCase):
    """Decision B (David, 2026-10-08): an interlaced TGA sequence going to a
    progressive SWS at the frame rate (25/29.97/30p) gets one deinterlaced
    frame per interlaced frame. It always split each frame into two fields,
    right for 50p but at 25p doubling the frames and halving the speed."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        import numpy as np
        from PIL import Image
        self.tgas = []
        for i in range(6):
            a = np.zeros((108, 192, 4), dtype=np.uint8); a[..., 3] = 255
            a[0::2, :, 0] = 40 * i; a[1::2, :, 2] = 200
            p = os.path.join(self.tmp, f'I_{i:04d}.tga')
            Image.fromarray(a, 'RGBA').save(p); self.tgas.append(p)

    def _frames(self, std):
        d = tempfile.mkdtemp(dir=self.tmp)
        out = m.convert_tga_sequence(self.tgas, 1, d, std, False, False, lambda *a: None,
                                     write_log=False, source_interlaced=True)
        return m.HulaSWSHeader(out).frame_count

    def test_frame_rate_progressive_keeps_one_frame_per_interlaced_frame(self):
        self.assertEqual(self._frames('1080p25'), 6)

    def test_field_rate_progressive_still_splits_the_fields(self):
        self.assertEqual(self._frames('1080p50'), 12)
        self.assertEqual(self._frames('1080p5994'), 12)


class TestEifToSwsHonoursTheStandard(unittest.TestCase):
    """Decision D (David, 2026-10-08): EIF to SWS ignored the chosen standard
    (25fps always became 1080p25, though a 25fps EIF usually holds woven 50i).
    Decision C (drop an opaque-throughout key) was made and then reverted the
    same day: an EIF's key is always kept."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _eif(self, fps, frames, keyed):
        import numpy as np
        from PIL import Image
        tgas = []
        for i in range(frames):
            a = np.zeros((1080, 1920, 4), dtype=np.uint8)
            a[..., 0] = 20 * i; a[..., 1] = 100; a[..., 3] = 255
            if keyed:
                a[:, 960:, 3] = 0
            p = os.path.join(self.tmp, f'k{int(keyed)}_{fps}_{i:04d}.tga')
            Image.fromarray(a, 'RGBA').save(p); tgas.append(p)
        return m.convert_tga_seq_to_eif(tgas, self.tmp, 'E', float(fps), log=lambda *a: None,
                                        out_name=f'{int(keyed)}{fps:03d}')

    def _sws(self, eif, std):
        d = tempfile.mkdtemp(dir=self.tmp)
        return m.convert_eif_to_sws(eif, 1, d, video_standard=std, split_fat32=False,
                                    log=lambda *a: None)

    def test_a_25fps_eif_can_be_1080i50(self):
        h = m.HulaSWSHeader(self._sws(self._eif(25, 4, True), '1080i50'))
        self.assertEqual(h.standard.replace('/', ''), '1080i50')
        self.assertEqual(h.frame_count, 4)

    def test_a_50fps_eif_is_woven_for_1080i50(self):
        import numpy as np
        out = self._sws(self._eif(50, 4, True), '1080i50')
        h = m.HulaSWSHeader(out)
        self.assertEqual((h.standard.replace('/', ''), h.frame_count), ('1080i50', 2))
        # TFF: even lines (top field) from the first frame of each pair, odd
        # lines from the second. Source frame i has red = 20 * i, so in output
        # frame 1 (source frames 2 and 3) even lines read 40 and odd lines 60.
        # A swapped or misaligned weave fails here (second review: the old
        # check could not tell field order).
        data = Path(out).read_bytes()
        for k, (top, bottom) in enumerate(((0, 20), (40, 60))):
            off = h.data_offset + k * h.plane_size
            rgb, _a = m._hula_decode_frame(data[off:off + h.plane_size], None, h.width, h.height)
            with self.subTest(output_frame=k):
                self.assertAlmostEqual(int(rgb[100, 100, 0]), top, delta=3)
                self.assertAlmostEqual(int(rgb[101, 100, 0]), bottom, delta=3)

    def test_a_one_frame_50fps_eif_to_1080i50_is_not_empty(self):
        """Second review: weaving needs pairs, so a one-frame 50fps EIF made an
        SWS with no frames at all, reported as done. Found on a real desk file."""
        h = m.HulaSWSHeader(self._sws(self._eif(50, 1, True), '1080i50'))
        self.assertEqual(h.frame_count, 1)
        self.assertTrue(h.has_key)

    def test_other_progressive_rates_keep_the_duration(self):
        h = m.HulaSWSHeader(self._sws(self._eif(50, 4, True), '1080p25'))
        self.assertEqual((h.frame_count, h.fps), (2, 25.0))
        h = m.HulaSWSHeader(self._sws(self._eif(25, 4, True), '1080p50'))
        self.assertEqual((h.frame_count, h.fps), (8, 50.0))

    def test_other_interlaced_rates_are_refused(self):
        with self.assertRaises(ValueError):
            self._sws(self._eif(25, 2, True), '1080i5994')

    def test_an_opaque_eif_key_is_kept(self):
        """Decision C was reverted (David, 2026-10-08): an EIF always stores a
        key, so one that is opaque throughout may be an intended full-frame key.
        Always retain an alpha if there is one."""
        self.assertTrue(m.HulaSWSHeader(self._sws(self._eif(25, 2, False), '1080p25')).has_key)
        self.assertTrue(m.HulaSWSHeader(self._sws(self._eif(25, 2, True), '1080p25')).has_key)


class TestProbeFrameRate(unittest.TestCase):
    """Second review, 2026-10-08 (suspected, not reproduced): field-coded
    (PAFF) H.264 25i can report r_frame_rate at the FIELD rate (50/1) with an
    average of 25/1. Since v1.12.1 refuses interlaced material at another
    interlaced rate, such a file would be wrongly refused for 1080i50."""

    def _probe(self, streams):
        import json, types
        real = m.subprocess.run
        def fake(cmd, **kw):
            return types.SimpleNamespace(stdout=json.dumps({'streams': streams, 'format': {'duration': '1.0'}}),
                                         returncode=0)
        m.subprocess.run = fake
        try:
            return m.get_video_info('x.mp4')
        finally:
            m.subprocess.run = real

    def test_field_rate_reporting_interlaced_h264_is_read_as_its_frame_rate(self):
        info = self._probe([{'codec_type': 'video', 'width': 1920, 'height': 1080,
                             'r_frame_rate': '50/1', 'avg_frame_rate': '25/1',
                             'field_order': 'tt', 'pix_fmt': 'yuv420p'}])
        self.assertTrue(info['is_interlaced'])
        self.assertEqual(info['fps'], 25.0)

    def test_progressive_and_ordinary_interlaced_rates_are_untouched(self):
        for r, avg, fo, want in (('50/1', '25/1', 'progressive', 50.0),   # not interlaced: trust r
                                 ('25/1', '25/1', 'tb', 25.0),
                                 ('30000/1001', '30000/1001', 'tt', 30000 / 1001)):
            info = self._probe([{'codec_type': 'video', 'width': 1920, 'height': 1080,
                                 'r_frame_rate': r, 'avg_frame_rate': avg,
                                 'field_order': fo, 'pix_fmt': 'yuv420p'}])
            with self.subTest(r=r, field_order=fo):
                self.assertAlmostEqual(info['fps'], want, places=4)


class TestSwsIsAlways1080(unittest.TestCase):
    """Decision G (David, 2026-10-08): every SWS output is 1920x1080, as every
    standard MacHuna offers is. Before, a clip kept its own size, and a width
    that was not a multiple of 48 (1280-wide 720p) gave a broken SWS: the line
    size was miscalculated, so frame count and audio position were wrong."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _check(self, sws, frames, key, audio):
        h = m.HulaSWSHeader(sws)
        size = os.path.getsize(sws)
        self.assertEqual((h.width, h.height), (1920, 1080))
        self.assertEqual(h.plane_size, 5529600)
        self.assertEqual(h.frame_count, frames)
        self.assertEqual(h.has_key, key)
        self.assertEqual(h.has_audio, audio)
        declared = struct.unpack_from('>I', Path(sws).read_bytes()[:0x200], 0x1CC)[0]
        self.assertEqual(declared, size, 'header total size must match the file')
        planes = h.frame_count * h.plane_size * (2 if key else 1)
        if audio:
            self.assertEqual(h.audio_offset, 512 + planes)
            self.assertEqual(size - h.audio_offset, frames * int(round(48000 / h.fps)) * 32)
        else:
            self.assertEqual(size, 512 + planes)

    def test_a_720p_clip_with_key_and_audio(self):
        import subprocess
        src = os.path.join(self.tmp, 'c720.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-t', '0.24', '-f', 'lavfi', '-i',
                        'testsrc2=size=1280x720:rate=25', '-f', 'lavfi', '-t', '0.24', '-i',
                        'sine=f=500:sample_rate=48000', '-vf',
                        "format=yuva444p12le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(X,640),4095,0)'",
                        '-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le',
                        '-c:a', 'pcm_s16le', src], check=True)
        d = os.path.join(self.tmp, 'o1'); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        self._check(os.path.join(d, '1.SWS'), 6, True, True)

    def test_a_720p_tga_sequence(self):
        from PIL import Image
        tg = []
        for i in range(3):
            p = os.path.join(self.tmp, f'S_{i:04d}.tga')
            Image.new('RGBA', (1280, 720), (10 * i, 50, 90, 128)).save(p); tg.append(p)
        d = os.path.join(self.tmp, 'o2'); os.makedirs(d)
        out = m.convert_tga_sequence(tg, 2, d, '1080p25', False, False, lambda *a: None,
                                     write_log=False)
        self._check(out, 3, True, False)

    def test_a_small_still(self):
        from PIL import Image
        p = os.path.join(self.tmp, 'still.png')
        Image.new('RGB', (640, 480), (200, 30, 30)).save(p)
        d = os.path.join(self.tmp, 'o3'); os.makedirs(d)
        m.convert_still(p, 3, d, '1080p25', False, False, lambda *a: None)
        h = m.HulaSWSHeader(os.path.join(d, '3.SWS'))
        self.assertEqual((h.width, h.height, h.plane_size), (1920, 1080, 5529600))

    def test_an_interlaced_sd_clip_keeps_its_fields_apart(self):
        """Scaling an interlaced picture as if it were progressive blends the
        two fields; they must be scaled one at a time."""
        import subprocess, numpy as np
        src = os.path.join(self.tmp, 'sd25i.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-t', '0.12', '-f', 'lavfi', '-i',
                        'color=c=black:size=720x576:rate=25', '-vf',
                        "geq=lum='if(mod(Y,2),200,40)':cb=128:cr=128,setfield=tff",
                        '-flags', '+ilme+ildct', '-c:v', 'prores_ks', src], check=True)
        d = os.path.join(self.tmp, 'o4'); os.makedirs(d)
        m.convert_clip(src, 4, d, video_standard='1080i50', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        sws = os.path.join(d, '4.SWS')
        h = m.HulaSWSHeader(sws)
        self.assertEqual((h.width, h.height), (1920, 1080))
        rgb, _ = m._hula_decode_frame(Path(sws).read_bytes()[h.data_offset:h.data_offset + h.plane_size],
                                      None, h.width, h.height)
        col = rgb[100:120, 960, 0].astype(int)
        # Lines alternate between the two fields' levels instead of blending.
        self.assertGreater(abs(int(col[0]) - int(col[1])), 100, f'fields blended: {col[:6]}')


class TestUntaggedHdColour(unittest.TestCase):
    """Fable black-box pass, 2026-10-08: an HD clip with no colour label was
    taken as SD colour (BT.601) and converted, shifting saturated colours -
    exactly the fault MacHuna had been credited with avoiding on the K-Frame.
    Untagged HD is now BT.709 (industry convention); untagged SD stays SD."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _clip(self, name, size):
        import subprocess, json
        out = os.path.join(self.tmp, name + '.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-t', '0.08', '-f', 'lavfi', '-i',
                        f"color=c=black:size={size}:rate=25", '-vf',
                        "format=yuv444p10le,geq=lum='300':cb='if(lt(X,W/2),800,300)':cr='if(lt(X,W/2),320,760)'",
                        '-c:v', 'prores_ks', '-profile:v', '3', out], check=True)
        cs = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                        'stream=color_space', '-of', 'json', out],
                                       capture_output=True, text=True).stdout)['streams'][0].get('color_space', 'unknown')
        self.assertIn(cs, ('unknown', None), f'test source must be untagged, got {cs}')
        return out

    def _src_ycbcr(self, path, w, h):
        import subprocess, numpy as np
        raw = subprocess.run([self.ff, '-v', 'error', '-i', path, '-frames:v', '1', '-f', 'rawvideo',
                              '-pix_fmt', 'yuv444p10le', '-'], capture_output=True).stdout
        return np.frombuffer(raw, dtype='<u2').reshape(3, h, w).astype(int)

    def test_untagged_hd_keeps_its_colour_to_eif_and_sws(self):
        import numpy as np
        src = self._clip('hd', '1920x1080')
        ref = self._src_ycbcr(src, 1920, 1080)
        eif = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0001')
        h = m.EIFHeader(eif)
        with open(eif, 'rb') as f:
            f.seek(h.video_start)
            w = np.frombuffer(f.read(3 * m._EIF_UNIT_BYTES), dtype='<u4').reshape(1080, 1920)
        cb, cr = (w & 0x3FF)[540, 400], (w & 0x3FF)[540, 401]
        self.assertLessEqual(abs(int(cb) - int(ref[1, 540, 400])), 2, 'EIF Cb shifted')
        self.assertLessEqual(abs(int(cr) - int(ref[2, 540, 401])), 2, 'EIF Cr shifted')
        d = os.path.join(self.tmp, 's'); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        hs = m.HulaSWSHeader(os.path.join(d, '1.SWS'))
        yuv = m._v210_plane_to_yuv(Path(d, '1.SWS').read_bytes()[hs.data_offset:hs.data_offset + hs.plane_size],
                                   1920, 1080, 1)[0]
        self.assertLessEqual(abs(float(yuv[540, 400, 1]) - ref[1, 540, 400]), 2, 'SWS Cb shifted')
        self.assertLessEqual(abs(float(yuv[540, 1500, 2]) - ref[2, 540, 1500]), 2, 'SWS Cr shifted')

    def test_the_log_says_when_a_clip_had_no_colour_label(self):
        """David, 2026-10-12: K-Watch took an unlabelled HD clip as SD colour and
        MacHuna as HD, and the two looked different on the desk. MacHuna keeps
        HD, and says so, on every route that makes the guess. A labelled clip
        is taken at its label and says nothing."""
        import subprocess
        untagged = self._clip('hd', '1920x1080')
        tagged = os.path.join(self.tmp, 'tagged.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-i', untagged, '-c:v', 'prores_ks',
                        '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
                        tagged], check=True)
        note = 'no colour label, treated as HD colour (BT.709)'

        def routes(src, tag):
            out = {}
            for route in ('sws', 'eif', 'tga'):
                lines = []
                d = os.path.join(self.tmp, f'{tag}-{route}'); os.makedirs(d)
                if route == 'sws':
                    m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False,
                                   split_fat32=False, log=lines.append)
                elif route == 'eif':
                    m.convert_clip_to_eif(src, d, log=lines.append, out_name='0001')
                else:
                    m._hula_convert_mov_to_tga(src, d, m.HULA_TARGET_SONY_TGA, '1080p25',
                                               clip_name='TEST', log=lines.append)
                out[route] = '\n'.join(map(str, lines))
            return out

        for route, text in routes(untagged, 'untagged').items():
            self.assertIn(note, text, f'{route}: an unlabelled HD clip was not reported')
        for route, text in routes(tagged, 'tagged').items():
            self.assertNotIn(note, text, f'{route}: a labelled clip was reported as unlabelled')


class TestHdrLut(unittest.TestCase):
    """Swift decision 78 (2026-11-14): a user's own .cube LUT, read and
    checked, applied to the fill at the levels the user chose. A
    broadcaster's real SDR/HLG pair settled the maths: R'G'B' as full-range
    code values (0..1 = codes 0..1023) in AND out reproduces their HDR clip;
    the other mappings are 9-17 codes off on average."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _cube(self, n, fn, header='', name='t.cube'):
        lines = [header, f'LUT_3D_SIZE {n}'] if header else [f'LUT_3D_SIZE {n}']
        for b in range(n):
            for g in range(n):
                for r in range(n):
                    lines.append('%.6f %.6f %.6f' % fn(r / (n - 1), g / (n - 1), b / (n - 1)))
        p = os.path.join(self.tmp, name)
        Path(p).write_text('\n'.join(lines) + '\n')
        return p

    BBC_LIKE = '\n'.join([
        '#description:     Colour space conversion from bt709 to bt2020',
        '#                 Convert SDR to HLG with highlight expansion',
        '#                 Processes full range of signal with appropriate input and output scaling',
        '#copyright:       BBC MMXIX',
        '#licence:         Free for research and educational use, contact the BBC for commercial use',
        '# INPUT CICP: 1 1 1',
        '# OUTPUT CICP: 9 9 18',
        'TITLE "COLOURSPACE->SDR_TO_HLG"'])

    def test_a_cube_is_read_with_what_its_header_says(self):
        p = self._cube(5, lambda r, g, b: (r, g, b), self.BBC_LIKE)
        c = m.read_cube(p)
        self.assertEqual(c['size'], 5)
        self.assertEqual(c['levels'], 'full')
        self.assertEqual(c['does'], 'SDR → HLG')
        self.assertEqual(c['title'], 'COLOURSPACE->SDR_TO_HLG')
        self.assertIn('BBC MMXIX', c['notice'])
        self.assertIn('commercial use', c['notice'])
        self.assertEqual((c['input_matrix'], c['output_matrix']), ('bt709', 'bt2020nc'))
        self.assertEqual(c['output_transfer'], 'arib-std-b67')

    def test_a_cube_saved_by_windows_tools_is_read(self):
        """Found 2026-11-14 writing the PC brief: Notepad and other Windows
        tools save with a byte-order mark (UTF-8 BOM, or UTF-16), and a good
        LUT so saved was refused as "may be damaged". Each encoding, with
        Windows line endings too, must read exactly as the plain file does."""
        plain = self._cube(3, lambda r, g, b: (r * 0.9, g * 0.8, b * 0.7), self.BBC_LIKE)
        text = Path(plain).read_text(encoding='utf-8')
        want = m.read_cube(plain)
        for name, data in {
                'utf8-bom': b'\xef\xbb\xbf' + text.encode('utf-8'),
                'utf8-bom-crlf': b'\xef\xbb\xbf' + text.replace('\n', '\r\n').encode('utf-8'),
                'utf16-le': text.encode('utf-16'),
                'utf16-be': b'\xfe\xff' + text.encode('utf-16-be'),
                'crlf': text.replace('\n', '\r\n').encode('utf-8')}.items():
            p = os.path.join(self.tmp, name + '.cube')
            Path(p).write_bytes(data)
            got = m.read_cube(p)
            self.assertTrue((got['table'] == want['table']).all(), name)
            for k in ('size', 'levels', 'does', 'title', 'notice', 'output_transfer'):
                self.assertEqual(got[k], want[k], f'{name}: {k}')

    def test_a_plain_cube_suggests_nothing(self):
        c = m.read_cube(self._cube(2, lambda r, g, b: (r, g, b)))
        self.assertIsNone(c['levels'])
        self.assertIsNone(c['does'])
        self.assertEqual((c['input_matrix'], c['output_matrix']), ('bt709', 'bt709'))

    # A broadcaster's LUTs (standardluts.tv, agreed 2026-11-21) have no CICP
    # lines and say what they do only in the title, with "->", unquoted and
    # with a level in between. Their tables convert to and from BT.2020, so a
    # side named HLG or PQ is BT.2020; read as BT.709, saturated colours were
    # up to 25 codes off and none of the wrong-way refusals fired.
    TITLED = {
        # title: (does, in matrix, out matrix, in transfer, out transfer, out primaries)
        'HLG 203->SDR': ('HLG → SDR', 'bt2020nc', 'bt709', 'arib-std-b67', 'bt709', 'bt709'),
        'SDR->HLG 203 NITS': ('SDR → HLG', 'bt709', 'bt2020nc', 'bt709', 'arib-std-b67', 'bt2020'),
        'PQ 145 NITS->SDR': ('PQ → SDR', 'bt2020nc', 'bt709', 'smpte2084', 'bt709', 'bt709'),
        'HLG203->PQ145': ('HLG → PQ', 'bt2020nc', 'bt2020nc', 'arib-std-b67', 'smpte2084', 'bt2020'),
        '"SDR > HLG"': ('SDR → HLG', 'bt709', 'bt2020nc', 'bt709', 'arib-std-b67', 'bt2020'),
        '"SDR to HLG"': ('SDR → HLG', 'bt709', 'bt2020nc', 'bt709', 'arib-std-b67', 'bt2020'),
        '"hlg_to_sdr"': ('HLG → SDR', 'bt2020nc', 'bt709', 'arib-std-b67', 'bt709', 'bt709'),
    }

    def test_a_title_alone_says_what_the_lut_does_and_its_colour_spaces(self):
        for title, want in self.TITLED.items():
            c = m.read_cube(self._cube(2, lambda r, g, b: (r, g, b),
                                       '# Standard LUTS\nTITLE ' + title))
            got = (c['does'], c['input_matrix'], c['output_matrix'],
                   c['input_transfer'], c['output_transfer'], c['output_primaries'])
            self.assertEqual(got, want, title)

    def test_a_title_naming_nothing_changes_nothing(self):
        for title in ('"My LUT"', '"PQRS look"', '"SDRish to HLGish"', 'Show 2026->final'):
            c = m.read_cube(self._cube(2, lambda r, g, b: (r, g, b), 'TITLE ' + title))
            self.assertIsNone(c['does'], title)
            self.assertEqual((c['input_matrix'], c['output_matrix']), ('bt709', 'bt709'), title)
            self.assertIsNone(c['input_transfer'], title)
            self.assertIsNone(c['output_primaries'], title)

    def test_cicp_lines_win_over_the_title(self):
        c = m.read_cube(self._cube(2, lambda r, g, b: (r, g, b),
                                   '# INPUT CICP: 1 1 1\n# OUTPUT CICP: 9 9 18\nTITLE "HLG->SDR"'))
        self.assertEqual(c['does'], 'SDR → HLG')
        self.assertEqual((c['input_matrix'], c['output_matrix']), ('bt709', 'bt2020nc'))
        # one side given by CICP, the other by the title
        c = m.read_cube(self._cube(2, lambda r, g, b: (r, g, b),
                                   '# OUTPUT CICP: 1 1 1\nTITLE "HLG->SDR"'))
        self.assertEqual(c['does'], 'HLG → SDR')
        self.assertEqual((c['input_matrix'], c['output_matrix']), ('bt2020nc', 'bt709'))
        self.assertEqual(c['input_transfer'], 'arib-std-b67')

    def test_a_titled_hdr_to_sdr_lut_refuses_an_sdr_clip(self):
        p = self._cube(2, lambda r, g, b: (r, g, b), 'TITLE HLG 203->SDR')
        lut = {'path': p, 'levels': 'full', 'name': 'WBD'}
        with self.assertRaisesRegex(ValueError, 'already SDR.*expects HLG'):
            m._lut_for(lut, log=lambda *_: None, info={'color_transfer': 'bt709'}, source='a.mov')
        p = self._cube(2, lambda r, g, b: (r, g, b), 'TITLE PQ 145 NITS->SDR')
        with self.assertRaisesRegex(ValueError, 'labelled HLG.*expects PQ'):
            m._lut_for({'path': p, 'levels': 'full', 'name': 'WBD'}, log=lambda *_: None,
                       info={'color_transfer': 'arib-std-b67'}, source='a.mov')

    def test_broken_files_are_refused_in_plain_words(self):
        good = Path(self._cube(3, lambda r, g, b: (r, g, b))).read_text().splitlines()
        cases = {
            'short': '\n'.join(good[:-1]),
            'one-d': 'LUT_1D_SIZE 4\n0 0 0\n0.3 0.3 0.3\n0.6 0.6 0.6\n1 1 1\n',
            'no-size': '\n'.join(good[1:]),
            'words': '\n'.join(good[:-1] + ['red green blue']),
        }
        for name, text in cases.items():
            p = os.path.join(self.tmp, name + '.cube')
            Path(p).write_text(text)
            with self.assertRaises(ValueError, msg=name) as cm:
                m.read_cube(p)
            self.assertNotIn('Traceback', str(cm.exception))
            self.assertTrue(str(cm.exception).strip(), name)

    def _codes(self):
        # Real colours: random legal R'G'B' (and black, white, grey) as
        # BT.709 Y'CbCr codes. A Y'CbCr triple with no RGB colour would be
        # clipped by any LUT, which is a LUT's nature, not a fault.
        import numpy as np
        rng = np.random.default_rng(7)
        rgb = np.concatenate([rng.random((4000, 3)), [[0, 0, 0], [1, 1, 1], [0.5, 0.5, 0.5]]])
        kr, kb = 0.2126, 0.0722
        R, G, B = rgb[:, 0], rgb[:, 1], rgb[:, 2]
        Y = kr * R + (1 - kr - kb) * G + kb * B
        return (Y * 876 + 64, (B - Y) / (2 * (1 - kb)) * 896 + 512,
                (R - Y) / (2 * (1 - kr)) * 896 + 512)

    def test_an_identity_lut_changes_nothing_at_either_levels(self):
        import numpy as np
        c = m.read_cube(self._cube(17, lambda r, g, b: (r, g, b)))
        y, cb, cr = self._codes()
        for levels in ('full', 'video'):
            oy, ocb, ocr = m.apply_cube_ycbcr(y, cb, cr, c, levels)
            self.assertLess(max(np.abs(oy - y).max(), np.abs(ocb - cb).max(), np.abs(ocr - cr).max()),
                            1e-6, levels)

    def test_an_hdr_lut_writes_bt2020_values(self):
        # The header says BT.709 in, BT.2020 out (an SDR to HLG LUT). With an
        # identity table the R'G'B' is unchanged, so a saturated red must come
        # out as the BT.2020 coding of that same red; grey is the same in both.
        import numpy as np
        hdr = '# INPUT CICP: 1 1 1\n# OUTPUT CICP: 9 9 18'
        c = m.read_cube(self._cube(9, lambda r, g, b: (r, g, b), hdr))
        R, G, B = 0.9, 0.1, 0.1
        y709 = 0.2126 * R + 0.7152 * G + 0.0722 * B
        cb709, cr709 = (B - y709) / (2 * (1 - 0.0722)), (R - y709) / (2 * (1 - 0.2126))
        oy, ocb, ocr = m.apply_cube_ycbcr(np.array([y709 * 876 + 64]), np.array([cb709 * 896 + 512]),
                                          np.array([cr709 * 896 + 512]), c, 'video')
        y20 = 0.2627 * R + 0.6780 * G + 0.0593 * B
        self.assertAlmostEqual(float(oy[0]), y20 * 876 + 64, places=4)
        self.assertAlmostEqual(float(ocr[0]), (R - y20) / (2 * (1 - 0.2627)) * 896 + 512, places=4)
        self.assertAlmostEqual(float(ocb[0]), (B - y20) / (2 * (1 - 0.0593)) * 896 + 512, places=4)

    def test_the_levels_setting_decides_the_result(self):
        # A LUT that halves every value, on a mid grey (Y 502, no colour):
        # full range halves the code (251); video range halves the signal
        # above black (64 + (502-64)/2 = 283).
        import numpy as np
        c = m.read_cube(self._cube(9, lambda r, g, b: (r / 2, g / 2, b / 2)))
        one = lambda v: np.array([float(v)])
        for levels, want in (('full', 251.0), ('video', 283.0)):
            oy, ocb, ocr = m.apply_cube_ycbcr(one(502), one(512), one(512), c, levels)
            self.assertAlmostEqual(float(oy[0]), want, places=6, msg=levels)
            self.assertAlmostEqual(float(ocb[0]), 512.0, places=6)
            self.assertAlmostEqual(float(ocr[0]), 512.0, places=6)

    def test_a_grid_point_gives_the_table_value_exactly(self):
        # A curve the interpolation could only get right by hitting the table.
        import numpy as np
        f = lambda r, g, b: (r ** 2, g ** 0.5, (r + b) / 2)
        c = m.read_cube(self._cube(5, f))
        # Grid point r=0.75, g=0.25, b=0.5 at full levels, as Y'CbCr (BT.709).
        R, G, B = 0.75, 0.25, 0.5
        kr, kb = 0.2126, 0.0722
        Y = kr * R + (1 - kr - kb) * G + kb * B
        code = lambda v: v * 1023
        y = np.array([64 + 876 * ((code(Y) - 64) / 876)])
        cb = np.array([512 + 896 * (B - Y) / (2 * (1 - kb)) * 1023 / 876])
        cr = np.array([512 + 896 * (R - Y) / (2 * (1 - kr)) * 1023 / 876])
        oy, ocb, ocr = m.apply_cube_ycbcr(y, cb, cr, c, 'full')
        R2, G2, B2 = f(R, G, B)
        Y2 = kr * R2 + (1 - kr - kb) * G2 + kb * B2
        self.assertAlmostEqual(float(oy[0]), Y2 * 1023, places=4)
        self.assertAlmostEqual(float(ocb[0]), 512 + 896 * (B2 - Y2) / (2 * (1 - kb)) * 1023 / 876, places=4)
        self.assertAlmostEqual(float(ocr[0]), 512 + 896 * (R2 - Y2) / (2 * (1 - kr)) * 1023 / 876, places=4)


class TestHdrLutSpeed(unittest.TestCase):
    """HDR speed (2026-11-15). A 3 s camera-like clip took 169 s to an SWS
    with a LUT on the M5 (1.3 s without), and as long on the PC: about a
    second a frame, most of it in the tetrahedral step masking each of its six
    cases over the whole frame. Now each point's case is found once, the
    colours are grouped by one plain sort, and frames go through on threads
    in order. The output must not move by a bit: the 2.11.x maths is kept
    here as the reference."""

    @staticmethod
    def _reference_tetrahedral(table, rgb):
        """`_cube_tetrahedral` as released in engine v1.22.0 / v1.22.1."""
        n = table.shape[0]
        x = np.clip(rgb, 0.0, 1.0) * (n - 1)
        i = np.minimum(np.floor(x).astype(np.int64), n - 2)
        f = x - i
        r, g, b = i[:, 0], i[:, 1], i[:, 2]
        fr, fg, fb = f[:, 0:1], f[:, 1:2], f[:, 2:3]

        def at(dr, dg, db):
            return table[b + db, g + dg, r + dr]
        c000, c111 = at(0, 0, 0), at(1, 1, 1)
        out = np.empty_like(rgb)
        cases = (((fr >= fg) & (fg >= fb))[:, 0], (fr, fg, fb), (1, 0, 0), (1, 1, 0)), \
                (((fr >= fb) & (fb > fg))[:, 0], (fr, fb, fg), (1, 0, 0), (1, 0, 1)), \
                (((fb > fr) & (fr >= fg))[:, 0], (fb, fr, fg), (0, 0, 1), (1, 0, 1)), \
                (((fg > fr) & (fr >= fb))[:, 0], (fg, fr, fb), (0, 1, 0), (1, 1, 0)), \
                (((fg >= fb) & (fb > fr))[:, 0], (fg, fb, fr), (0, 1, 0), (0, 1, 1)), \
                (((fb > fg) & (fg > fr))[:, 0], (fb, fg, fr), (0, 0, 1), (0, 1, 1))
        done = np.zeros(len(rgb), dtype=bool)
        for sel, (w1, w2, w3), p1, p2 in cases:
            sel = sel & ~done
            if not sel.any():
                continue
            done |= sel
            a, c = at(*p1)[sel], at(*p2)[sel]
            out[sel] = (c000[sel] + w1[sel] * (a - c000[sel]) + w2[sel] * (c - a)
                        + w3[sel] * (c111[sel] - c))
        return out

    @staticmethod
    def _table(n=17):
        g = np.linspace(0, 1, n)
        b, gg, r = np.meshgrid(g, g, g, indexing='ij')
        return np.stack([r ** 0.8 * 0.9 + gg * 0.05, gg ** 1.3, (b + r * gg) / 2], axis=-1)

    def _inputs(self, n):
        rng = np.random.default_rng(11)
        g = np.linspace(0, 1, n)
        a = rng.random(30000)
        return {'random': rng.random((300000, 3)),
                'grid points': np.stack(np.meshgrid(g, g, g), -1).reshape(-1, 3),
                'all three equal': np.repeat(rng.random((30000, 1)), 3, 1),
                'two equal': np.concatenate([np.c_[a, a, rng.random(30000)], np.c_[a, rng.random(30000), a],
                                             np.c_[rng.random(30000), a, a]]),
                'outside 0..1': rng.random((30000, 3)) * 1.6 - 0.3,
                'quarter steps': rng.integers(0, 4 * (n - 1) + 1, (100000, 3)) / (4 * (n - 1)),
                '10-bit codes': rng.integers(0, 1024, (200000, 3)) / 1023}

    def test_the_lut_maths_is_bit_for_bit_the_released_maths(self):
        for n in (2, 17, 33):
            table = self._table(n)
            for name, rgb in self._inputs(n).items():
                with self.subTest(size=n, inputs=name):
                    want = self._reference_tetrahedral(table, rgb)
                    for chunk in (1 << 16, 1000):
                        got = m._cube_tetrahedral(table, rgb, chunk)
                        self.assertTrue(np.array_equal(want.view(np.uint64), got.view(np.uint64)),
                                        f"{int((want != got).sum())} values differ")

    def test_colours_are_grouped_exactly_as_np_unique_groups_them(self):
        rng = np.random.default_rng(5)
        y, cb, cr = (rng.normal(500, 40, 200000), rng.normal(512, 20, 200000), rng.normal(512, 20, 200000))
        keys = (np.rint(y * 16).astype(np.int64) << 28) | (np.rint(cb * 16).astype(np.int64) << 14) \
            | np.rint(cr * 16).astype(np.int64)
        for name, k in {'a frame': keys, 'few colours': rng.integers(0, 40, 100000) << 20,
                        'many repeats': np.rint(y / 2).astype(np.int64), 'one': np.array([7]),
                        'negative (np.unique)': np.array([-3, 4, -3, 4]),
                        'too big to share (np.unique)': np.array([1 << 62, 3, 1 << 62])}.items():
            with self.subTest(name):
                _, first, back = np.unique(k, return_index=True, return_inverse=True)
                got_first, got_back = m._first_of_each(k)
                self.assertTrue(np.array_equal(first, got_first))
                self.assertTrue(np.array_equal(back.ravel(), got_back))

    def test_the_lookup_is_several_times_faster_than_before(self):
        import time
        table, rgb = self._table(33), np.random.default_rng(2).random((1_000_000, 3))
        def best(fn):
            times = []
            for _ in range(3):
                t = time.perf_counter(); fn(table, rgb); times.append(time.perf_counter() - t)
            return min(times)
        before, now = best(self._reference_tetrahedral), best(m._cube_tetrahedral)
        self.assertLess(now * 3, before, f"{now:.3f} s now against {before:.3f} s before")

    def test_a_frame_needs_far_less_memory_than_before(self):
        import tracemalloc
        rng = np.random.default_rng(1)
        cube = {'table': self._table(33), 'domain_min': [0, 0, 0], 'domain_max': [1, 1, 1],
                'input_matrix': 'bt709', 'output_matrix': 'bt2020nc'}
        y, cb, cr = (rng.normal(500, 40, (1080, 1920)), rng.normal(512, 20, (1080, 1920)),
                     rng.normal(512, 20, (1080, 1920)))
        tracemalloc.start()
        try:
            m.apply_cube_ycbcr(y, cb, cr, cube, 'full')
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # 879 MB before; about 370 MB now. Four frames at once must suit an 8 GB PC.
        self.assertLess(peak, 500e6, f"{peak / 1e6:.0f} MB for one frame")

    def test_frames_come_back_in_order_from_several_threads(self):
        import threading, time, random
        seen = set()
        def work(i):
            seen.add(threading.current_thread().name)
            time.sleep(random.random() / 200)
            return i * i
        self.assertEqual(list(m._in_order(work, range(60), workers=4)), [i * i for i in range(60)])
        self.assertGreater(len(seen), 1, "the frames all went through one thread")
        self.assertEqual(list(m._in_order(work, range(5), workers=1)), [0, 1, 4, 9, 16])

    def test_an_error_stops_new_frames_and_is_reported(self):
        started = []
        def items():
            for i in range(100):
                started.append(i)
                yield i
        def work(i):
            if i == 5:
                raise ValueError("frame 5 is bad")
            return i
        with self.assertRaisesRegex(ValueError, "frame 5"):
            list(m._in_order(work, items(), workers=3))
        self.assertLess(len(started), 12, "frames kept starting after the error")

    def test_stop_ends_it_within_a_few_frames(self):
        import time
        done = []
        def items():
            for i in range(1000):
                m._check_stop()
                if i == 10:
                    m._stop_requested.set()
                yield i
        def work(i):
            time.sleep(0.005)
            done.append(i)
            return i
        try:
            with self.assertRaises(m.ConversionStopped):
                for _ in m._in_order(work, items(), workers=4):
                    pass
        finally:
            m._stop_requested.clear()
        time.sleep(0.1)
        self.assertLess(max(done), 20, "frames went on after Stop")

    def test_every_lut_frame_loop_uses_the_threads(self):
        """Structural guard: a new LUT loop written frame by frame would be
        five times slower again, and nothing else would notice."""
        import ast
        tree = ast.parse(Path(m.__file__).read_text(encoding='utf-8'))
        funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        for name in ('_fill_through_lut', '_rgba_through_lut', '_lut_v210_file', '_lut_rgba_file',
                     '_lut_tga_folder', 'convert_tga_seq_to_eif', 'convert_sws_to_eif'):
            with self.subTest(name):
                calls = {c.func.id for c in ast.walk(funcs[name])
                         if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
                self.assertIn('_in_order', calls)


class TestHdrLutOnMov(unittest.TestCase):
    """HDR item 4d (decision 78): QuickTime MOV from SWS, EIF and TGA
    sequences with a LUT. The picture is checked decoded, as any player reads
    it: an identity LUT changes nothing beyond ProRes's own noise, a halving
    LUT gives the closed form of the no-LUT picture, alpha is untouched, and
    the file is LABELLED as the LUT's output says (HLG / BT.2020 for an SDR to
    HLG LUT), with its picture encoded to match the label: a LUT that only
    recodes BT.709 as BT.2020 must decode to the same RGB."""

    SOURCES = ('sws', 'eif', 'seq')

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        if not shutil.which('ffmpeg') and not os.path.exists(cls.ff):
            raise unittest.SkipTest('ffmpeg not available')
        cls.tmp = tempfile.mkdtemp()
        q = lambda *a: None
        clip = os.path.join(cls.tmp, 'GRAD.mov')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'gradients=s=1920x1080:c0=0xC03030:c1=0x3060C0:x0=0:y0=0:x1=1919:y1=1079:r=25:d=0.08',
                        '-vf', "format=yuva444p10le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='X*255/W',"
                               "setparams=range=tv:colorspace=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', clip], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(cls.tmp, 'sws'); os.makedirs(d)
        m.convert_clip(clip, 1, d, video_standard='1080p25', include_audio=False, split_fat32=False, log=q)
        seq = os.path.join(cls.tmp, 'seq'); os.makedirs(seq)
        subprocess.run([cls.ff, '-y', '-v', 'error', '-i', clip, '-pix_fmt', 'bgra', '-rle', '0',
                        os.path.join(seq, 'GRAD%04d.tga')], check=True, stdin=subprocess.DEVNULL)
        cls.src = {'sws': os.path.join(d, '1.SWS'),
                   'eif': m.convert_clip_to_eif(clip, cls.tmp, log=q, out_name='0001'),
                   'seq': sorted(os.path.join(seq, f) for f in os.listdir(seq))}

        def cube(name, fn, head=''):
            n = 9
            lines = ([head] if head else []) + [f'LUT_3D_SIZE {n}']
            for b in range(n):
                for g in range(n):
                    for r in range(n):
                        lines.append('%.6f %.6f %.6f' % fn(r / (n - 1), g / (n - 1), b / (n - 1)))
            p = os.path.join(cls.tmp, name + '.cube'); Path(p).write_text('\n'.join(lines) + '\n')
            return {'path': p, 'levels': 'full', 'name': name}
        cls.ident = cube('ident', lambda r, g, b: (r, g, b))
        cls.half = cube('half', lambda r, g, b: (r / 2, g / 2, b / 2))
        cls.recode = cube('recode', lambda r, g, b: (r, g, b), '# INPUT CICP: 1 1 1\n# OUTPUT CICP: 9 9 18')
        cls.made = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def make(self, source, lut):
        key = (source, lut['name'] if lut else None)
        if key not in self.made:
            d = tempfile.mkdtemp(dir=self.tmp)
            kw = {'lut': lut} if lut else {}
            q = lambda *a: None
            if source == 'sws':
                out = m._hula_convert_mov(self.src['sws'], d, include_audio=False, log=q, **kw)
            elif source == 'eif':
                out = m._hula_convert_eif_to_mov(self.src['eif'], d, include_audio=False, log=q, **kw)
            else:
                out = m.convert_tga_seq_to_mov(self.src['seq'], d, 'GRADSEQ', 25.0, log=q, **kw)
            self.made[key] = out
        return self.made[key]

    def decoded(self, path):
        import subprocess, numpy as np
        raw = subprocess.run([self.ff, '-v', 'error', '-i', path, '-f', 'rawvideo', '-pix_fmt', 'rgba64le', '-'],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        return np.frombuffer(raw, '<u2').reshape(-1, 1080, 1920, 4).astype(np.float64) / 65535

    def labels(self, path):
        s = m._first_video_stream(path)
        return s.get('color_primaries'), s.get('color_transfer'), s.get('color_space')

    def test_an_identity_lut_changes_nothing(self):
        import numpy as np
        for s in self.SOURCES:
            with self.subTest(source=s):
                a, b = self.decoded(self.make(s, None)), self.decoded(self.make(s, self.ident))
                self.assertEqual(a.shape, b.shape)
                d = np.abs(a - b) * 255
                # ProRes is lossy: through a LUT a sequence's frames go by an
                # equivalent but different path (16-bit RGBA), so its noise
                # differs by a level or so (measured max 1.23 of 255).
                self.assertLessEqual(float(d[..., :3].max()), 1.5, f'picture max {d[..., :3].max():.2f} of 255')
                self.assertLess(float(d[..., :3].mean()), 0.1, f'picture mean {d[..., :3].mean():.3f} of 255')
                self.assertLessEqual(float(d[..., 3].max()), 0.01, 'alpha changed')
                self.assertEqual(self.labels(self.make(s, self.ident)), ('bt709', 'bt709', 'bt709'))

    def test_a_known_lut_gives_the_closed_form_and_never_touches_alpha(self):
        import numpy as np
        for s in self.SOURCES:
            with self.subTest(source=s):
                a, b = self.decoded(self.make(s, None)), self.decoded(self.make(s, self.half))
                want = np.clip(a[..., :3] / 2 - 32 / 876, 0, 1)
                d = np.abs(b[..., :3] - want) * 255
                self.assertLess(float(d.mean()), 0.5, f'mean {d.mean():.3f} of 255')
                self.assertLessEqual(float(d.max()), 2.0, f'max {d.max():.2f} of 255')
                self.assertLessEqual(float(np.abs(a[..., 3] - b[..., 3]).max() * 255), 0.01, 'alpha changed')

    def test_an_hdr_lut_labels_the_mov_and_encodes_to_match(self):
        import numpy as np
        for s in self.SOURCES:
            with self.subTest(source=s):
                mov = self.make(s, self.recode)
                self.assertEqual(self.labels(mov), ('bt2020', 'arib-std-b67', 'bt2020nc'))
                a, b = self.decoded(self.make(s, None)), self.decoded(mov)
                d = np.abs(a[..., :3] - b[..., :3]) * 255
                self.assertLessEqual(float(d.max()), 2.0, f'decoded as BT.2020 it is not the same picture: '
                                                          f'max {d.max():.2f} of 255')


class TestHdrLutOnTga(unittest.TestCase):
    """HDR item 4c (decision 78): every TGA route ends in a folder of TGAs,
    and `_lut_tga_folder` puts the LUT on their colour: alpha untouched, the
    header kept byte for byte (a compressed frame written back uncompressed,
    the form both desks were proven with), and the picture exactly what the
    maths says, worked out here in closed form."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        if not shutil.which('ffmpeg') and not os.path.exists(cls.ff):
            raise unittest.SkipTest('ffmpeg not available')
        cls.tmp = tempfile.mkdtemp()
        q = lambda *a: None
        clip = os.path.join(cls.tmp, 'GRAD.mov')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'gradients=s=1920x1080:c0=0xC03030:c1=0x3060C0:x0=0:y0=0:x1=1919:y1=1079:r=25:d=0.08',
                        '-vf', "format=yuva444p10le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='X*255/W',"
                               "setparams=range=tv:colorspace=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', clip], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(cls.tmp, 'sws'); os.makedirs(d)
        m.convert_clip(clip, 1, d, video_standard='1080p25', include_audio=False, split_fat32=False, log=q)
        sws = os.path.join(d, '1.SWS')
        eif = m.convert_clip_to_eif(clip, cls.tmp, log=q, out_name='0001')
        cls.folders = {}
        def folder_of(base):
            subs = [os.path.join(base, x) for x in os.listdir(base) if os.path.isdir(os.path.join(base, x))]
            return subs[0] if subs else base
        for tag, make in (
                ('clip-kframe', lambda o: m._hula_convert_mov_to_tga(clip, o, m.HULA_TARGET_KFRAME_TGA, '1080p25', log=q)),
                ('clip-sony', lambda o: m._hula_convert_mov_to_tga(clip, o, m.HULA_TARGET_SONY_TGA, '1080p25',
                                                                    clip_name='GRAD', log=q)),
                ('sws-sony', lambda o: m._hula_run_batch([sws], o, m.HULA_TARGET_SONY_TGA, '1080p25',
                                                          clip_name='GRAD', log=q)),
                ('eif-kframe', lambda o: m._hula_run_batch([eif], o, m.HULA_TARGET_KFRAME_TGA, '1080p25', log=q)),
                ('rle', None), ('rle24', None)):
            o = os.path.join(cls.tmp, tag); os.makedirs(o)
            if make:
                make(o)
                cls.folders[tag] = folder_of(o)
            else:
                # As the bridge writes a clip's TGAs: ffmpeg's encoder, which
                # compresses (RLE) by default.
                subprocess.run([cls.ff, '-y', '-v', 'error', '-i', clip,
                                '-pix_fmt', 'bgr24' if tag == 'rle24' else 'bgra',
                                os.path.join(o, '%04d.tga')], check=True, stdin=subprocess.DEVNULL)
                cls.folders[tag] = o
        def cube(name, fn):
            n = 9
            lines = [f'LUT_3D_SIZE {n}']
            for b in range(n):
                for g in range(n):
                    for r in range(n):
                        lines.append('%.6f %.6f %.6f' % fn(r / (n - 1), g / (n - 1), b / (n - 1)))
            p = os.path.join(cls.tmp, name + '.cube'); Path(p).write_text('\n'.join(lines) + '\n')
            return m.read_cube(p)
        cls.ident = cube('ident', lambda r, g, b: (r, g, b))
        cls.half = cube('half', lambda r, g, b: (r / 2, g / 2, b / 2))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        self.addCleanup(m.clear_stop)

    def copy(self, tag):
        d = tempfile.mkdtemp(dir=self.tmp)
        out = os.path.join(d, 'f')
        shutil.copytree(self.folders[tag], out)
        return out

    @staticmethod
    def pictures(folder):
        import numpy as np
        from PIL import Image
        out = {}
        for f in sorted(os.listdir(folder)):
            if f.lower().endswith('.tga'):
                with Image.open(os.path.join(folder, f)) as img:
                    out[f] = (np.array(img.convert('RGBA')), Path(folder, f).read_bytes())
        return out

    def test_the_folders_hold_both_kinds_of_tga(self):
        kinds = {Path(self.folders[t], f).read_bytes()[2] for t in self.folders
                 for f in os.listdir(self.folders[t]) if f.endswith('.tga')}
        self.assertEqual(kinds, {2, 10}, 'the test needs uncompressed and compressed TGAs')

    def test_an_identity_lut_changes_no_pixel_and_keeps_the_header(self):
        import numpy as np
        for tag in self.folders:
            with self.subTest(folder=tag):
                before = self.pictures(self.folders[tag])
                d = self.copy(tag)
                self.assertGreater(m._lut_tga_folder(d, self.ident, 'full'), 0)
                after = self.pictures(d)
                self.assertEqual(set(before), set(after))
                for f, (pix, raw) in before.items():
                    apix, araw = after[f]
                    self.assertTrue(np.array_equal(pix, apix), f'{f}: pixels changed')
                    hl = 18 + raw[0]
                    self.assertEqual(araw[:2] + araw[3:hl], raw[:2] + raw[3:hl], f'{f}: header changed')
                    self.assertEqual(araw[2], 2)

    def test_a_known_lut_gives_the_closed_form_and_never_touches_alpha(self):
        # Halving at full levels: x = (r*876+64)/1023 becomes x/2, so
        # r' = r/2 - 32/876, on each of R, G and B.
        import numpy as np
        for tag in self.folders:
            with self.subTest(folder=tag):
                before = self.pictures(self.folders[tag])
                d = self.copy(tag)
                m._lut_tga_folder(d, self.half, 'full')
                after = self.pictures(d)
                for f, (pix, _) in before.items():
                    want = np.clip(np.rint((pix[..., :3] / 255.0 / 2 - 32 / 876) * 255), 0, 255)
                    got = after[f][0]
                    self.assertLessEqual(float(np.abs(got[..., :3] - want).max()), 1.0, f'{f}: picture')
                    self.assertTrue(np.array_equal(got[..., 3], pix[..., 3]), f'{f}: alpha changed')

    def test_a_tga_footer_is_kept(self):
        d = self.copy('clip-kframe')
        f = sorted(x for x in os.listdir(d) if x.endswith('.tga'))[0]
        p = os.path.join(d, f)
        raw = Path(p).read_bytes()
        Path(p).write_bytes(raw + struct.pack('<II', 0, 0) + m._TGA_FOOTER)
        m._lut_tga_folder(d, self.ident, 'full')
        self.assertTrue(Path(p).read_bytes().endswith(struct.pack('<II', 0, 0) + m._TGA_FOOTER))

    def test_a_tga_machuna_never_writes_is_refused(self):
        d = self.copy('clip-kframe')
        f = sorted(x for x in os.listdir(d) if x.endswith('.tga'))[0]
        p = os.path.join(d, f)
        raw = bytearray(Path(p).read_bytes()); raw[2] = 1      # colour-mapped
        Path(p).write_bytes(bytes(raw))
        with self.assertRaises(ValueError):
            m._lut_tga_folder(d, self.ident, 'full')

    def test_stop_stops_it(self):
        d = self.copy('rle')
        m.request_stop()
        with self.assertRaises(m.ConversionStopped):
            m._lut_tga_folder(d, self.ident, 'full')


class TestSequenceToSwsIsBt709(unittest.TestCase):
    """Found 2026-11-14 (HDR work): a TGA/PNG sequence to Kahuna SWS stated no
    colour matrix, so ffmpeg converted RGB with SD's BT.601 (pure red Y'CbCr
    324/360/960 where BT.709 is 250/409/960); the same frames to K-Frame EIF
    were right. Saturated colours were shifted on the desk; neutrals were not."""

    def test_pure_colours_come_out_as_bt709(self):
        import numpy as np
        from PIL import Image
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp, True)
        a = np.zeros((1080, 1920, 4), np.uint8); a[..., 3] = 255
        cols = {'red': (255, 0, 0), 'green': (0, 255, 0), 'blue': (0, 0, 255), 'grey': (128, 128, 128)}
        for i, rgb in enumerate(cols.values()):
            a[:, i * 480:(i + 1) * 480, :3] = rgb
        files = []
        for k in range(3):
            p = os.path.join(tmp, f'COL{k + 1:04d}.tga'); Image.fromarray(a, 'RGBA').save(p); files.append(p)
        d = os.path.join(tmp, 'out'); os.makedirs(d)
        m.convert_tga_sequence(files, 1, d, '1080p25', False, False, lambda *x: None, write_log=False)
        h = m.HulaSWSHeader(os.path.join(d, '1.SWS'))
        b = Path(d, '1.SWS').read_bytes()
        yuv = m._v210_plane_to_yuv(b[h.data_offset:h.data_offset + h.plane_size], 1920, 1080, 1)[0]
        for i, (name, (r, g, bl)) in enumerate(cols.items()):
            R, G, B = r / 255, g / 255, bl / 255
            Y = 0.2126 * R + 0.7152 * G + 0.0722 * B
            want = (Y * 876 + 64, (B - Y) / 1.8556 * 896 + 512, (R - Y) / 1.5748 * 896 + 512)
            got = yuv[540, i * 480 + 240]
            for c, (gv, wv) in enumerate(zip(got, want)):
                self.assertAlmostEqual(float(gv), wv, delta=2.5, msg=f'{name} channel {c}: {got} vs {want}')


class TestHdrLutEveryRoute(unittest.TestCase):
    """HDR item 4 (Swift decision 78), the agreed test standard (engine
    DEVELOPMENT_NOTES, "HDR ITEM 4 TEST STANDARD"): every source into every
    output it can go to, three ways. No LUT is today's file; an identity LUT
    gives the same picture, key and sound; a LUT that halves every value
    gives what the maths says from the no-LUT picture, key untouched; a LUT
    that only recodes BT.709 as BT.2020 moves SWS/EIF values to the BT.2020
    coding. Sources are a smooth in-gamut gradient with a ramp key, so no
    pixel holds a colour RGB cannot (any LUT clips those)."""

    ROUTES = [('clip', 'sws'), ('clip', 'eif'), ('sws', 'sws'), ('sws', 'eif'), ('eif', 'sws'),
              ('seq', 'sws'), ('seq', 'eif'), ('still', 'sws'), ('still', 'eif'),
              ('sws720', 'sws'), ('sws720', 'eif')]
    # RGB sources to SWS through ffmpeg: without a LUT a sequence uses BT.601
    # (found 2026-11-14, roadmap, not yet fixed) and a still is about a code
    # off exact BT.709 (ffmpeg's 8-bit path); with a LUT both decode at 16 bits
    # with BT.709 stated, within a quarter of a code. So for them the identity
    # LUT's file is the baseline, and `test_rgb_sources_with_a_lut_are_exact_bt709`
    # holds it to the maths of the source's own pixels.
    BASELINE_IS_IDENTITY = {('seq', 'sws'), ('still', 'sws')}

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        if not shutil.which('ffmpeg') and not os.path.exists(cls.ff):
            raise unittest.SkipTest('ffmpeg not available')
        cls.tmp = tempfile.mkdtemp()
        q = lambda *a: None
        clip = os.path.join(cls.tmp, 'GRAD.mov')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'gradients=s=1920x1080:c0=0xC03030:c1=0x3060C0:x0=0:y0=0:x1=1919:y1=1079:r=25:d=0.12',
                        '-vf', "format=yuva444p10le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='X*255/W',"
                               "setparams=range=tv:colorspace=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', clip], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(cls.tmp, 'src-sws'); os.makedirs(d)
        m.convert_clip(clip, 1, d, video_standard='1080p25', include_audio=False, split_fat32=False, log=q)
        eif = m.convert_clip_to_eif(clip, cls.tmp, log=q, out_name='0001')
        seq = os.path.join(cls.tmp, 'seq'); os.makedirs(seq)
        subprocess.run([cls.ff, '-y', '-v', 'error', '-i', clip, '-pix_fmt', 'rgba',
                        os.path.join(seq, 'GRAD%04d.tga')], check=True, stdin=subprocess.DEVNULL)
        still = os.path.join(cls.tmp, 'GRAD.png')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-i', clip, '-frames:v', '1', '-pix_fmt', 'rgba', still],
                       check=True, stdin=subprocess.DEVNULL)
        # An SWS that is not 1920x1080 (older material): scaled on the way to
        # SWS, and through RGB on the way to EIF. Built as the routes write one.
        f720, k720 = os.path.join(cls.tmp, 'f720.v210'), os.path.join(cls.tmp, 'k720.v210')
        m.convert_to_v210(clip, f720, extract_alpha=True, width=1280, height=720, assume_709=True)
        os.replace(f720 + '.alpha.raw', k720)
        ps720 = m._v210_plane_size(1280, 720)
        n720 = os.path.getsize(f720) // ps720
        hdr720 = m.build_sws_header(source_filename='G720', clip_name='G720', width=1280, height=720,
                                    frame_count=n720, plane_size=ps720, video_standard='1080p25',
                                    is_still=False, fps=25.0, has_key=True)
        sws720 = os.path.join(cls.tmp, 'G720.SWS')
        m.write_sws(sws720, f720, k720, hdr720, False, frame_count=n720, log=q)
        cls.src = {'clip': clip, 'sws': os.path.join(d, '1.SWS'), 'eif': eif,
                   'seq': sorted(os.path.join(seq, f) for f in os.listdir(seq)), 'still': still,
                   'sws720': sws720}

        def cube(name, fn, head=''):
            n = 9
            lines = ([head] if head else []) + [f'LUT_3D_SIZE {n}']
            for b in range(n):
                for g in range(n):
                    for r in range(n):
                        lines.append('%.6f %.6f %.6f' % fn(r / (n - 1), g / (n - 1), b / (n - 1)))
            p = os.path.join(cls.tmp, name + '.cube')
            Path(p).write_text('\n'.join(lines) + '\n')
            return {'path': p, 'levels': 'full', 'name': name}
        cls.ident = cube('ident', lambda r, g, b: (r, g, b))
        cls.half = cube('half', lambda r, g, b: (r / 2, g / 2, b / 2))
        cls.recode = cube('recode', lambda r, g, b: (r, g, b), '# INPUT CICP: 1 1 1\n# OUTPUT CICP: 9 9 18')
        cls.made = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def make(self, source, output, lut):
        """The route's output file, made once per (source, output, LUT)."""
        key = (source, output, lut['name'] if lut else None)
        if key in self.made:
            return self.made[key]
        d = tempfile.mkdtemp(dir=self.tmp)
        kw = {'lut': lut} if lut else {}
        q = lambda *a: None
        path = self.src[source]
        if output == 'sws':
            if source == 'clip':
                m.convert_clip(path, 7, d, video_standard='1080p25', include_audio=False,
                               split_fat32=False, log=q, **kw)
            elif source in ('sws', 'sws720'):
                m.convert_sws_to_sws(path, 7, d, '1080p25', split_fat32=False, log=q, **kw)
            elif source == 'eif':
                m.convert_eif_to_sws(path, 7, d, video_standard='1080p25', split_fat32=False, log=q, **kw)
            elif source == 'seq':
                m.convert_tga_sequence(path, 7, d, '1080p25', False, False, q, write_log=False, **kw)
            elif source == 'still':
                m.convert_still(path, 7, d, '1080p25', False, False, q, **kw)
            out = os.path.join(d, '7.SWS')
        else:
            if source == 'clip':
                out = m.convert_clip_to_eif(path, d, log=q, out_name='0007', **kw)
            elif source in ('sws', 'sws720'):
                out = m.convert_sws_to_eif(path, d, log=q, out_name='0007', **kw)
            elif source == 'seq':
                out = m.convert_tga_seq_to_eif(path, d, 'GRAD', 25.0, log=q, out_name='0007', **kw)
            elif source == 'still':
                out = m.convert_still_to_eif(path, d, '0007', 25.0, log=q, **kw)
        self.made[key] = out
        return out

    @staticmethod
    def planes(path):
        """(fill Y'CbCr float [frames, H, W, 3], key Y [frames, H, W]) of an SWS or EIF."""
        import numpy as np
        if path.lower().endswith('.sws'):
            h = m.HulaSWSHeader(path)
            b = Path(path).read_bytes()
            n, ps = h.frame_count, h.plane_size
            fill = m._v210_plane_to_yuv(b[h.data_offset:h.data_offset + n * ps], h.width, h.height, n)
            key = (m._v210_plane_to_yuv(b[h.data_offset + n * ps:h.data_offset + 2 * n * ps],
                                        h.width, h.height, n)[..., 0] if h.has_key else None)
            return fill, key
        h = m.EIFHeader(path)
        fills, keys = [], []
        with open(path, 'rb') as f:
            for i in range(h.frame_count):
                f.seek(h.video_start + i * 3 * m._EIF_UNIT_BYTES)
                u = f.read(3 * m._EIF_UNIT_BYTES); U = m._EIF_UNIT_BYTES
                fb, kb = m._eif_frame_to_v210be(u[:U], u[U:2 * U], u[2 * U:])
                fills.append(m._v210_plane_to_yuv(fb, 1920, 1080, 1)[0])
                keys.append(m._v210_plane_to_yuv(kb, 1920, 1080, 1)[0][..., 0])
        return np.stack(fills), np.stack(keys)

    @staticmethod
    def off(got, want):
        """How far a decoded picture is from the maths: brightness at every
        pixel, colour where its samples are (4:2:2). Comparing brightness at
        the samples only let a mix-up of the in-between pixels' colour
        through, found by breaking it (2026-11-14)."""
        import numpy as np
        y = np.abs(got[..., 0] - want[..., 0])
        c = np.abs(got[..., 1:] - want[..., 1:])[:, :, 0::2]
        return np.concatenate([y.ravel(), c.ravel()])

    def baseline(self, s, o):
        return self.make(s, o, self.ident if (s, o) in self.BASELINE_IS_IDENTITY else None)

    def test_rgb_sources_with_a_lut_are_exact_bt709(self):
        # With a LUT that changes nothing, a sequence or still to SWS must be
        # the BT.709 coding of its own RGB pixels, worked out here.
        import numpy as np
        from PIL import Image
        for source, pic in (('seq', self.src['seq'][0]), ('still', self.src['still'])):
            with self.subTest(source=source):
                rgb = np.asarray(Image.open(pic).convert('RGB')).astype(np.float64) / 255
                R, G, B = rgb[..., 0], rgb[..., 1], rgb[..., 2]
                Y = 0.2126 * R + 0.7152 * G + 0.0722 * B
                want = np.stack([Y * 876 + 64, (B - Y) / 1.8556 * 896 + 512, (R - Y) / 1.5748 * 896 + 512], -1)
                got, _ = self.planes(self.make(source, 'sws', self.ident))
                g = got[0]
                # Brightness at every pixel within a code. Colour within half a
                # code on average and one 8-bit RGB step (~3.5 codes) at most:
                # the source's 8-bit steps meet ffmpeg's 4:2:2 filter, and the
                # maths here samples a single pixel (measured 2026-11-14: max
                # 3.27, brightness max 0.53). BT.601 would be ~70 codes off.
                dy = np.abs(g[..., 0] - want[..., 0])
                dc = np.abs(g[:, 0::2, 1:] - want[:, 0::2, 1:])
                self.assertLessEqual(float(dy.max()), 1.0, f'brightness max {dy.max()}')
                self.assertLess(float(dc.mean()), 0.5, f'colour mean {dc.mean():.3f}')
                self.assertLessEqual(float(dc.max()), 4.0, f'colour max {dc.max()}')

    def test_an_identity_lut_changes_nothing(self):
        import numpy as np
        for s, o in self.ROUTES:
            if (s, o) in self.BASELINE_IS_IDENTITY:
                continue
            with self.subTest(route=f'{s} to {o}'):
                a, ka = self.planes(self.make(s, o, None))
                b, kb = self.planes(self.make(s, o, self.ident))
                self.assertEqual(a.shape, b.shape)
                self.assertLessEqual(float(np.abs(a - b).max()), 0.0, 'picture changed')
                self.assertTrue(np.array_equal(ka, kb), 'key changed')

    def test_a_known_lut_gives_what_the_maths_says_and_never_touches_the_key(self):
        import numpy as np
        cube = m.read_cube(self.half['path'])
        for s, o in self.ROUTES:
            with self.subTest(route=f'{s} to {o}'):
                a, ka = self.planes(self.baseline(s, o))
                b, kb = self.planes(self.make(s, o, self.half))
                want = np.stack(m.apply_cube_ycbcr(a[..., 0], a[..., 1], a[..., 2], cube, 'full'), axis=-1)
                d = self.off(b, want)
                self.assertLess(float(d.mean()), 0.3, f'mean {d.mean():.3f}')
                self.assertLessEqual(float(d.max()), 2.0, f'max {d.max()}')
                self.assertTrue(np.array_equal(ka, kb), 'the LUT changed the key')

    def test_a_recoding_lut_writes_bt2020_values(self):
        import numpy as np
        for s, o in self.ROUTES:
            with self.subTest(route=f'{s} to {o}'):
                a, _ = self.planes(self.baseline(s, o))
                b, _ = self.planes(self.make(s, o, self.recode))
                Y, Cb, Cr = a[..., 0], a[..., 1], a[..., 2]
                Yn, Cbn, Crn = (Y - 64) / 876, (Cb - 512) / 896, (Cr - 512) / 896
                R = Yn + 1.5748 * Crn; B = Yn + 1.8556 * Cbn; G = (Yn - 0.2126 * R - 0.0722 * B) / 0.7152
                Y2 = 0.2627 * R + 0.6780 * G + 0.0593 * B
                want = np.stack([Y2 * 876 + 64, (B - Y2) / (2 * (1 - 0.0593)) * 896 + 512,
                                 (R - Y2) / (2 * (1 - 0.2627)) * 896 + 512], axis=-1)
                d = self.off(b, want)
                self.assertLessEqual(float(d.max()), 2.0, f'max {d.max()}')
                self.assertGreater(float(np.abs(b - a).max()), 5.0, 'nothing was recoded')

    def test_an_hdr_labelled_clip_is_refused_by_an_sdr_lut(self):
        import subprocess
        hlg = os.path.join(self.tmp, 'HLG.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-i', self.src['clip'], '-c', 'copy',
                        '-color_primaries', 'bt2020', '-color_trc', 'arib-std-b67', '-colorspace', 'bt2020nc',
                        hlg], check=True, stdin=subprocess.DEVNULL)
        self.assertEqual(m.get_video_info(hlg)['color_space'], 'bt2020nc')
        d = tempfile.mkdtemp(dir=self.tmp)
        for fn in (lambda: m.convert_clip(hlg, 1, d, video_standard='1080p25', include_audio=False,
                                          split_fat32=False, log=lambda *a: None, lut=self.recode),
                   lambda: m.convert_clip_to_eif(hlg, d, log=lambda *a: None, out_name='0001',
                                                 lut=self.recode)):
            with self.assertRaises(ValueError) as cm:
                fn()
            self.assertIn('already HDR', str(cm.exception))
        self.assertEqual(os.listdir(d), [], 'something was written')


class TestMachunasOwnHdrToSdr(unittest.TestCase):
    """Mac 2.12.0, Swift decision 79 (2026-11-16): HDR to SDR with no LUT,
    "MacHuna's own". Measured against a broadcaster's SDR original and their
    own HLG render of it (the BBC LUT): HLG inverse OETF as scene light,
    HLG 75% = SDR white, BT.2020 to BT.709, each channel clipped, then the
    curve 1/2.297, which gives back the BBC LUT's greys exactly. PQ is
    brought to HLG's scene light by BT.2100's inverse OOTF (1000 cd/m2), so
    the same picture in PQ or HLG comes out the same. Exact maths per
    colour, never a table (tables bend saturated colours)."""

    A, B, C = 0.17883277, 0.28466892, 0.55991073

    def _hlg(self, scene):
        import numpy as np
        e = np.asarray(scene, dtype=np.float64)
        return np.where(e <= 1 / 12, np.sqrt(3 * e), self.A * np.log(np.maximum(12 * e - self.B, 1e-12)) + self.C)

    def _pq(self, nits):
        import numpy as np
        m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
        y = np.power(np.asarray(nits, dtype=np.float64) / 10000, m1)
        return np.power((c1 + c2 * y) / (1 + c3 * y), m2)

    def test_greys_come_back_exactly_and_white_is_white(self):
        import numpy as np
        v = np.linspace(0, 1, 21)
        e75 = (np.exp((0.75 - self.C) / self.A) + self.B) / 12
        hlg = self._hlg(e75 * v ** 2.297)
        out = m.machunas_own_to_sdr(np.repeat(hlg[:, None], 3, 1), 'HLG')
        np.testing.assert_allclose(out[:, 0], v, atol=1e-9)
        np.testing.assert_allclose(out, np.repeat(v[:, None], 3, 1), atol=1e-9)
        self.assertAlmostEqual(float(m.machunas_own_to_sdr(np.array([[0.75] * 3]), 'HLG')[0, 0]), 1.0, 9)

    def test_pq_and_hlg_of_the_same_picture_agree(self):
        import numpy as np
        rng = np.random.default_rng(3)
        scene = rng.uniform(0, 0.4, (2000, 3))            # BT.2020 scene light, up to above white
        hlg = self._hlg(scene)
        ys = scene @ np.array([0.2627, 0.6780, 0.0593])
        nits = 1000 * np.power(np.maximum(ys, 1e-12), 0.2)[:, None] * scene   # BT.2100 OOTF, 1000 cd/m2
        a = m.machunas_own_to_sdr(hlg, 'HLG')
        b = m.machunas_own_to_sdr(self._pq(nits), 'PQ')
        np.testing.assert_allclose(a, b, atol=1e-6)
        # HLG 75% (reference white) is 1000 * E^1.2 = 203.15 cd/m2: that much PQ is white.
        e75 = (np.exp((0.75 - self.C) / self.A) + self.B) / 12
        white = self._pq(np.array([[1000 * e75 ** 1.2] * 3]))
        self.assertAlmostEqual(float(m.machunas_own_to_sdr(white, 'PQ')[0, 0]), 1.0, 6)

    def test_out_of_gamut_and_highlights_stay_in_range(self):
        import numpy as np
        rng = np.random.default_rng(4)
        out = m.machunas_own_to_sdr(rng.uniform(-0.1, 1.1, (5000, 3)), 'HLG')
        self.assertTrue(np.isfinite(out).all())
        self.assertGreaterEqual(out.min(), 0.0)
        self.assertLessEqual(out.max(), 1.0)

    def test_it_is_a_lut_to_every_route_and_says_what_it_does(self):
        lines = []
        cube, levels = m._lut_for({'own': 'HLG', 'name': "MacHuna's own"}, lines.append)
        self.assertEqual(cube['does'], 'HLG → SDR')
        self.assertEqual((cube['input_matrix'], cube['output_matrix']), ('bt2020nc', 'bt709'))
        self.assertEqual(m._lut_colour(cube), ('bt709', 'bt709', 'bt709'))
        self.assertIn("MacHuna's own (HLG → SDR)", lines[0])
        self.assertEqual(m._lut_for({'own': 'PQ', 'name': "MacHuna's own"}, lambda *a: None)[0]['does'],
                         'PQ → SDR')
        with self.assertRaises(ValueError):
            m._lut_for({'own': 'SDR'}, lambda *a: None)

    def test_applied_through_a_route_it_is_the_exact_maths(self):
        # Through the same two functions every route uses, on saturated
        # colours too: exact, not interpolated.
        import numpy as np
        cube, levels = m._lut_for({'own': 'HLG', 'name': 'x'}, lambda *a: None)
        rng = np.random.default_rng(5)
        rgb = rng.integers(0, 256, (20000, 3)) / 255
        np.testing.assert_allclose(m.apply_cube_rgb(rgb, cube, levels),
                                   m.machunas_own_to_sdr(rgb, 'HLG'), atol=1e-12)
        y = rng.integers(64, 941, 5000).astype(float)
        cb = rng.integers(64, 961, 5000).astype(float)
        cr = rng.integers(64, 961, 5000).astype(float)
        Y, Cb, Cr = m.apply_cube_ycbcr(y, cb, cr, cube, levels)
        kr, kb = 0.2627, 0.0593
        Yn, Cbn, Crn = (y - 64) / 876, (cb - 512) / 896, (cr - 512) / 896
        R = Yn + 2 * (1 - kr) * Crn; B = Yn + 2 * (1 - kb) * Cbn; G = (Yn - kr * R - kb * B) / (1 - kr - kb)
        o = m.machunas_own_to_sdr(np.stack([R, G, B], 1), 'HLG')
        kr, kb = 0.2126, 0.0722
        Yo = kr * o[:, 0] + (1 - kr - kb) * o[:, 1] + kb * o[:, 2]
        np.testing.assert_allclose(Y, Yo * 876 + 64, atol=1e-9)
        np.testing.assert_allclose(Cr, (o[:, 0] - Yo) / (2 * (1 - kr)) * 896 + 512, atol=1e-9)


class TestHdrToSdrRefusals(unittest.TestCase):
    """Mac 2.12.0 (Swift decision 79): the mirror of decision 78's refusal.
    A clip labelled SDR given anything that expects HDR (MacHuna's own or an
    HDR to SDR LUT) is refused before anything is written; so is a clip
    labelled PQ given HLG's, and the other way round. An unlabelled clip
    stays the user's call."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff = m._get_ffmpeg_path('ffmpeg')
        n = 5
        lines = ['# INPUT CICP: 9 9 18', '# OUTPUT CICP: 1 1 1', 'TITLE "HLG to SDR"', f'LUT_3D_SIZE {n}']
        for b in range(n):
            for g in range(n):
                for r in range(n):
                    lines.append('%.6f %.6f %.6f' % (r / (n - 1), g / (n - 1), b / (n - 1)))
        p = os.path.join(self.tmp, 'h2s.cube')
        Path(p).write_text('\n'.join(lines) + '\n')
        self.file_lut = {'path': p, 'levels': 'full', 'name': 'Their HLG to SDR'}

    def _clip(self, name, tags):
        import subprocess
        out = os.path.join(self.tmp, name)
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'smptehdbars=s=1920x1080:r=25:d=0.08',
                        *(['-vf', 'setparams=' + tags] if tags else []),
                        '-c:v', 'prores_ks', '-profile:v', '3', out], check=True, stdin=subprocess.DEVNULL)
        want = {'color_primaries=bt709': 'bt709', 'color_trc=arib': 'arib-std-b67',
                'color_trc=smpte2084': 'smpte2084', '': 'unknown'}
        info = m.get_video_info(out)
        self.assertEqual(info['color_transfer'],
                         next(v for k, v in want.items() if k in tags or not k), f'{name} not labelled as meant')
        return out

    # As a filter, or ffmpeg leaves a MOV's transfer unlabelled.
    SDR = 'color_primaries=bt709:color_trc=bt709:colorspace=bt709'
    HLG = 'color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc'
    PQ = 'color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc'

    def _refused(self, clip, lut, words):
        d = tempfile.mkdtemp(dir=self.tmp)
        for fn in (lambda: m.lut_refuses(lut, clip, 'clip'),
                   lambda: m.convert_clip(clip, 1, d, video_standard='1080p25', include_audio=False,
                                          split_fat32=False, log=lambda *a: None, lut=lut),
                   lambda: m.convert_clip_to_eif(clip, d, log=lambda *a: None, out_name='0001', lut=lut)):
            with self.assertRaises(ValueError) as cm:
                fn()
            for w in words:
                self.assertIn(w, str(cm.exception))
        self.assertEqual(os.listdir(d), [], 'something was written')

    def test_an_sdr_clip_is_refused_by_anything_that_expects_hdr(self):
        sdr = self._clip('SDR.mov', self.SDR)
        self._refused(sdr, {'own': 'HLG', 'name': "MacHuna's own"}, ['SDR.mov', 'already SDR', 'expects HLG'])
        self._refused(sdr, self.file_lut, ['already SDR', 'Their HLG to SDR', 'expects HLG'])

    def test_a_pq_clip_is_refused_by_hlgs_and_the_other_way_round(self):
        self._refused(self._clip('PQ.mov', self.PQ), {'own': 'HLG', 'name': "MacHuna's own"},
                      ['labelled PQ', 'expects HLG'])
        self._refused(self._clip('HLG.mov', self.HLG), {'own': 'PQ', 'name': "MacHuna's own"},
                      ['labelled HLG', 'expects PQ'])

    def test_the_right_clip_and_an_unlabelled_one_are_not_refused(self):
        m.lut_refuses({'own': 'HLG', 'name': 'x'}, self._clip('HLG2.mov', self.HLG), 'clip')
        m.lut_refuses(self.file_lut, self._clip('HLG3.mov', self.HLG), 'clip')
        m.lut_refuses({'own': 'PQ', 'name': 'x'}, self._clip('PQ2.mov', self.PQ), 'clip')
        m.lut_refuses({'own': 'HLG', 'name': 'x'}, self._clip('PLAIN.mov', ''), 'clip')


class TestHdrViewTable(unittest.TestCase):
    """Mac 2.12.0, Swift decision 79: the player's HDR view. Player frames
    reach Swift as 8-bit RGBA, so the engine works out every one of the
    16,777,216 colours once and Swift looks each pixel up as it is shown.
    The table is built for how the frame was DECODED: TGA/PNG frames are
    R'G'B' already; a MOV is decoded by ffmpeg with its own label; SWS and
    EIF by the engine with BT.709 and rounding down (`_yuv_to_rgb8`), so for
    those the table undoes that decode and reads the values as BT.2020."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _table(self, lut, **kw):
        import numpy as np
        p = os.path.join(self.tmp, 't.rgba')
        m.hdr_view_table(lut, p, **kw)
        t = np.fromfile(p, np.uint8)
        self.assertEqual(t.size, 256 ** 3 * 4)
        return t.reshape(-1, 4)

    @staticmethod
    def _idx(rgb8):
        import numpy as np
        rgb8 = np.asarray(rgb8, np.int64)
        return (rgb8[..., 0] << 16) | (rgb8[..., 1] << 8) | rgb8[..., 2]

    def test_rgb_frames_get_the_exact_maths(self):
        import numpy as np, time
        t0 = time.time()
        t = self._table({'own': 'HLG', 'name': 'x'}, decoded_as='rgb')
        self.assertLess(time.time() - t0, 20, 'too slow to build when the view is switched on')
        self.assertTrue((t[:, 3] == 255).all())
        rng = np.random.default_rng(6)
        rgb8 = rng.integers(0, 256, (50000, 3))
        want = np.clip(np.rint(m.machunas_own_to_sdr(rgb8 / 255, 'HLG') * 255), 0, 255)
        np.testing.assert_array_equal(t[self._idx(rgb8), :3], want)
        self.assertEqual(int(t[self._idx([191, 191, 191]), 0]),
                         int(np.rint(m.machunas_own_to_sdr(np.array([[191 / 255] * 3]), 'HLG')[0, 0] * 255)))

    def test_an_sws_or_eif_frame_is_read_as_bt2020(self):
        # A saturated HLG colour as an SWS holds it (BT.2020 Y'CbCr, 10-bit),
        # decoded as the player does (BT.709, rounded down), then looked up.
        import numpy as np
        rgb = np.array([[0.70, 0.20, 0.15], [0.15, 0.60, 0.20], [0.20, 0.25, 0.70], [0.5, 0.5, 0.5]])
        kr, kb = 0.2627, 0.0593
        Y = kr * rgb[:, 0] + (1 - kr - kb) * rgb[:, 1] + kb * rgb[:, 2]
        yuv = np.stack([Y * 876 + 64, (rgb[:, 2] - Y) / (2 * (1 - kb)) * 896 + 512,
                        (rgb[:, 0] - Y) / (2 * (1 - kr)) * 896 + 512], -1)[None]
        shown = m._yuv_to_rgb8(np.rint(yuv))[0]
        want = m.machunas_own_to_sdr(rgb, 'HLG') * 255
        right = self._table({'own': 'HLG', 'name': 'x'}, decoded_as='bt709', floored=True)[self._idx(shown), :3]
        naive = self._table({'own': 'HLG', 'name': 'x'}, decoded_as='rgb')[self._idx(shown), :3]
        self.assertLess(np.abs(right - want).max(), 3.0, f'{right} vs {want}')
        # Measured: read as BT.709 these colours are 7.5 levels out; the
        # re-decode brings them within 3.
        self.assertGreater(np.abs(naive - want).max(), 5.0, 'the re-decode makes no difference: test is blind')

    def test_pq_and_a_users_lut(self):
        import numpy as np
        t = self._table({'own': 'PQ', 'name': 'x'}, decoded_as='rgb')
        rng = np.random.default_rng(7)
        rgb8 = rng.integers(0, 256, (20000, 3))
        want = np.clip(np.rint(m.machunas_own_to_sdr(rgb8 / 255, 'PQ') * 255), 0, 255)
        np.testing.assert_array_equal(t[self._idx(rgb8), :3], want)
        n = 9
        rows = ['# INPUT CICP: 9 9 18', '# OUTPUT CICP: 1 1 1', 'TITLE "HLG to SDR"', f'LUT_3D_SIZE {n}']
        rows += ['%.6f %.6f %.6f' % (r / (n - 1) * 0.5, g / (n - 1) * 0.8, b / (n - 1))
                 for b in range(n) for g in range(n) for r in range(n)]
        p = os.path.join(self.tmp, 'h2s.cube')
        Path(p).write_text('\n'.join(rows) + '\n')
        lut = {'path': p, 'levels': 'full', 'name': 'theirs'}
        t = self._table(lut, decoded_as='rgb')
        cube, levels = m._lut_for(lut, lambda *a: None)
        want = np.clip(np.rint(m.apply_cube_rgb(rgb8 / 255, cube, levels) * 255), 0, 255)
        np.testing.assert_array_equal(t[self._idx(rgb8), :3], want)


class TestClipToMovWithHdr(unittest.TestCase):
    """Mac 2.12.0 (Swift decision 79, David 2026-11-16): a clip to QuickTime
    MOV, which takes HDR both ways. Without a LUT it stays refused (a clip is
    already a video file). With one, the clip keeps its own size, rate, key
    and sound; only the colour changes, and the MOV is labelled as the LUT's
    output says."""

    W, H, N = 64, 36, 5

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(m.clear_stop)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _clip(self, name, label, sound=True):
        """A keyed ProRes 4444 clip, 25 fps: four colour bands (HLG white,
        a mid grey, a saturated red, a dark blue) and a left-to-right key."""
        import numpy as np, subprocess
        px = np.zeros((self.H, self.W, 4), '<u2')
        bands = [(0.75, 0.75, 0.75), (0.40, 0.40, 0.40), (0.70, 0.20, 0.15), (0.10, 0.15, 0.45)]
        for i, c in enumerate(bands):
            # R'G'B' 0..1 as codes 64..940, written as full-range 16-bit RGB
            px[:, i * 16:(i + 1) * 16, :3] = np.rint(np.array(c) * 65535).astype('<u2')
        px[..., 3] = np.rint(np.linspace(0, 65535, self.W)).astype('<u2')[None, :]
        raw = os.path.join(self.tmp, name + '.rgba64')
        Path(raw).write_bytes(px.tobytes() * self.N)
        out = os.path.join(self.tmp, name)
        cmd = [self.ff, '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgba64le', '-s', f'{self.W}x{self.H}',
               '-r', '25', '-i', raw]
        if sound:
            cmd += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.2']
        cmd += ['-vf', 'setparams=' + label, '-c:v', 'prores_ks', '-profile:v', '4444',
                '-pix_fmt', 'yuva444p10le'] + (['-c:a', 'pcm_s16le'] if sound else []) + ['-shortest', out]
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        return out

    HLG = 'color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc'
    SDR = 'color_primaries=bt709:color_trc=bt709:colorspace=bt709'

    def _frames(self, path):
        import numpy as np, subprocess
        raw = subprocess.run([self.ff, '-v', 'error', '-i', path, '-f', 'rawvideo', '-pix_fmt', 'rgba64le', '-'],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        return np.frombuffer(raw, '<u2').reshape(-1, self.H, self.W, 4).astype(np.float64) / 65535

    def _probe(self, path):
        import json, subprocess
        r = subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'error', '-show_streams', '-of', 'json', path],
                           capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL)
        return json.loads(r.stdout)['streams']

    def test_machunas_own_hlg_to_sdr_keeps_everything_but_the_colour(self):
        import numpy as np
        src = self._clip('HLG.mov', self.HLG)
        d = os.path.join(self.tmp, 'out')
        lines = []
        out = m.convert_clip_to_mov(src, d, 'GOAL', lut={'own': 'HLG', 'name': "MacHuna's own"},
                                    log=lines.append)
        self.assertEqual(out, os.path.join(d, 'GOAL.mov'))
        v = [s for s in self._probe(out) if s['codec_type'] == 'video'][0]
        self.assertEqual((v['width'], v['height'], v['r_frame_rate']), (self.W, self.H, '25/1'))
        self.assertEqual((v.get('color_primaries'), v.get('color_transfer'), v.get('color_space')),
                         ('bt709', 'bt709', 'bt709'))
        self.assertTrue([s for s in self._probe(out) if s['codec_type'] == 'audio'], 'the clip lost its sound')
        a, b = self._frames(src), self._frames(out)
        self.assertEqual(len(a), len(b))
        # The source decodes to the colours written (so a wrong BT.2020 matrix
        # cannot hide by being wrong in the engine and in this test alike).
        for i, c in enumerate([(0.75, 0.75, 0.75), (0.40, 0.40, 0.40), (0.70, 0.20, 0.15), (0.10, 0.15, 0.45)]):
            self.assertLess(np.abs(a[0, 18, i * 16 + 8, :3] - np.array(c)).max() * 255, 1.0, f'band {i}')
        want = m.machunas_own_to_sdr(a[..., :3], 'HLG')
        self.assertLess(np.abs(b[..., :3] - want).max() * 255, 1.0, 'colour is not the maths')
        self.assertLess(np.abs(b[..., 3] - a[..., 3]).max() * 255, 1.0, 'the key changed')
        self.assertGreater(b[0, 0, 8, 0], 0.995, 'HLG 75% is not white')
        self.assertTrue(any("MacHuna's own" in l for l in lines))

    def test_a_file_lut_works_the_other_way_and_labels_the_mov_hdr(self):
        n = 5
        rows = ['# INPUT CICP: 1 1 1', '# OUTPUT CICP: 9 9 18', 'TITLE "SDR to HLG"', f'LUT_3D_SIZE {n}']
        rows += ['%.6f %.6f %.6f' % (r / (n - 1) * 0.9, g / (n - 1) * 0.9, b / (n - 1) * 0.9)
                 for b in range(n) for g in range(n) for r in range(n)]
        cube = os.path.join(self.tmp, 's2h.cube')
        Path(cube).write_text('\n'.join(rows) + '\n')
        out = m.convert_clip_to_mov(self._clip('SDR.mov', self.SDR), os.path.join(self.tmp, 'o2'), 'UP',
                                    lut={'path': cube, 'levels': 'full', 'name': 'up'}, log=lambda *a: None)
        v = [s for s in self._probe(out) if s['codec_type'] == 'video'][0]
        self.assertEqual((v.get('color_primaries'), v.get('color_transfer'), v.get('color_space')),
                         ('bt2020', 'arib-std-b67', 'bt2020nc'))

    def test_no_lut_and_the_wrong_clip_are_refused_with_nothing_written(self):
        d = os.path.join(self.tmp, 'none')
        with self.assertRaises(ValueError) as cm:
            m.convert_clip_to_mov(self._clip('A.mov', self.SDR), d, 'A', lut=None, log=lambda *a: None)
        self.assertIn('nothing to change', str(cm.exception))      # decision 80
        with self.assertRaises(ValueError) as cm:
            m.convert_clip_to_mov(self._clip('B.mov', self.SDR), d, 'B',
                                  lut={'own': 'HLG', 'name': "MacHuna's own"}, log=lambda *a: None)
        self.assertIn('already SDR', str(cm.exception))
        self.assertFalse(os.path.exists(d) and os.listdir(d), 'something was written')

    def test_clear_frames_no_sound_and_ignore_key(self):
        import numpy as np
        src = self._clip('C.mov', self.HLG, sound=False)
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'o3'), 'C', lut={'own': 'HLG', 'name': 'x'},
                                    clear_frames='both', log=lambda *a: None)
        f = self._frames(out)
        self.assertEqual(len(f), self.N + 2)
        self.assertEqual(f[0, ..., 3].max(), 0.0, 'the first frame is not clear')
        self.assertEqual(f[-1, ..., 3].max(), 0.0, 'the last frame is not clear')
        self.assertFalse([s for s in self._probe(out) if s['codec_type'] == 'audio'])
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'o4'), 'C', lut={'own': 'HLG', 'name': 'x'},
                                    no_alpha=True, log=lambda *a: None)
        v = [s for s in self._probe(out) if s['codec_type'] == 'video'][0]
        self.assertTrue(v['pix_fmt'].startswith('yuv444p'), f"Ignore key kept an alpha channel: {v['pix_fmt']}")

    def test_stop_stops_it(self):
        src = self._clip('S.mov', self.HLG)
        d = os.path.join(self.tmp, 'o5')
        m.request_stop()
        with self.assertRaises(m.ConversionStopped):
            m.convert_clip_to_mov(src, d, 'S', lut={'own': 'HLG', 'name': 'x'}, log=lambda *a: None)
        self.assertFalse(os.path.exists(os.path.join(d, 'S.mov')), 'a stopped MOV was left behind')


class TestSameFormatMov(unittest.TestCase):
    """Swift decision 80 (2.12.0): a clip to QuickTime MOV when something
    changes, with only what changed redone. Sound alone: the picture is
    copied, not re-encoded, so it decodes identically. Clear frames or Ignore
    key alone: re-encoded, keeping the clip's colour label."""

    def setUp(self):
        self.mov = TestClipToMovWithHdr('test_stop_stops_it')
        self.mov.setUp()
        self.addCleanup(self.mov.doCleanups)
        self.tmp = self.mov.tmp

    def _wav(self):
        import subprocess
        out = os.path.join(self.tmp, 'other.wav')
        subprocess.run([self.mov.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=880:sample_rate=48000:duration=0.3', out],
                       check=True, stdin=subprocess.DEVNULL)
        return out

    def _audio(self, path):
        return [s for s in self.mov._probe(path) if s['codec_type'] == 'audio']

    def test_sound_only_copies_the_picture(self):
        import numpy as np
        src = self.mov._clip('S.mov', self.mov.HLG)
        lines = []
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'o1'), 'S', lut=None,
                                    sound_file=self._wav(), log=lines.append)
        np.testing.assert_array_equal(self.mov._frames(out), self.mov._frames(src))
        v = [s for s in self.mov._probe(out) if s['codec_type'] == 'video'][0]
        self.assertEqual(v.get('color_transfer'), 'arib-std-b67', 'the label was lost')
        self.assertTrue(self._audio(out))
        self.assertTrue(any('picture copied' in l for l in lines), lines)

    def test_sound_removed_copies_the_picture(self):
        import numpy as np
        src = self.mov._clip('R.mov', self.mov.HLG)
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'o2'), 'R', lut=None,
                                    include_audio=False, log=lambda *a: None)
        np.testing.assert_array_equal(self.mov._frames(out), self.mov._frames(src))
        self.assertFalse(self._audio(out), 'the sound was not removed')

    def test_clear_frames_alone_keep_the_label(self):
        src = self.mov._clip('C.mov', self.mov.HLG)
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'o3'), 'C', lut=None,
                                    clear_frames='start', log=lambda *a: None)
        f = self.mov._frames(out)
        self.assertEqual(len(f), self.mov.N + 1)
        self.assertEqual(f[0, ..., 3].max(), 0.0)
        v = [s for s in self.mov._probe(out) if s['codec_type'] == 'video'][0]
        self.assertEqual((v.get('color_primaries'), v.get('color_transfer'), v.get('color_space')),
                         ('bt2020', 'arib-std-b67', 'bt2020nc'))

    def test_a_clip_with_no_sound_and_nothing_else_is_nothing_to_change(self):
        src = self.mov._clip('N.mov', self.mov.SDR, sound=False)
        d = os.path.join(self.tmp, 'o4')
        with self.assertRaises(ValueError) as cm:
            m.convert_clip_to_mov(src, d, 'N', lut=None, include_audio=False, log=lambda *a: None)
        self.assertIn('nothing to change', str(cm.exception))
        self.assertFalse(os.path.exists(d) and os.listdir(d))

    def test_an_unpacked_gxf_with_nothing_changed_is_copied_whole(self):
        # 2.16.0 rc2 (David's PC test): a .gxf's unpacked copy is MacHuna's,
        # not the user's, so its first MOV is a real conversion, not "nothing
        # to change". Picture, key and its own sound copied as they are.
        import numpy as np
        src = self.mov._clip('G.mov', self.mov.SDR)
        lines = []
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'g1'), 'G', lut=None,
                                    from_unpacked=True, log=lines.append)
        self.assertEqual(os.path.basename(out), 'G.mov')
        np.testing.assert_array_equal(self.mov._frames(out), self.mov._frames(src))
        a_in, a_out = self._audio(src), self._audio(out)
        self.assertTrue(a_out, 'its own sound was lost')
        self.assertEqual([(s['codec_name'], s.get('channels')) for s in a_out],
                         [(s['codec_name'], s.get('channels')) for s in a_in])
        self.assertTrue(any('picture copied' in l for l in lines), lines)

    def test_an_unpacked_gxf_without_sound_is_copied_too(self):
        import numpy as np
        src = self.mov._clip('H.mov', self.mov.SDR, sound=False)
        out = m.convert_clip_to_mov(src, os.path.join(self.tmp, 'g2'), 'H', lut=None,
                                    include_audio=False, from_unpacked=True, log=lambda *a: None)
        np.testing.assert_array_equal(self.mov._frames(out), self.mov._frames(src))
        self.assertFalse(self._audio(out))


class TestClipToMovKeepsTheClip(unittest.TestCase):
    """Found by the 2.12.0 review (2026-11-16): a clip to MOV through HDR lost
    its interlace flag, pixel shape and timecode and gained a key; through the
    re-encode route (clear frames, Ignore key) it lost its interlace flag. A
    MOV made from a clip must keep everything but what changed."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff, self.fp = m._get_ffmpeg_path('ffmpeg'), m._get_ffmpeg_path('ffprobe')
        self.src = os.path.join(self.tmp, 'SD.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=720x576:r=25:d=0.2',
                        '-vf', 'setsar=64/45,setfield=tff,setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc',
                        '-c:v', 'prores_ks', '-profile:v', '3', '-flags', '+ildct+ilme', '-field_order', 'tt',
                        '-timecode', '10:00:00:00', self.src], check=True, stdin=subprocess.DEVNULL)

    def _probe(self, path):
        import json
        r = subprocess.run([self.fp, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path],
                           capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL)
        j = json.loads(r.stdout)
        v = [s for s in j['streams'] if s['codec_type'] == 'video'][0]
        tc = (v.get('tags', {}).get('timecode') or j.get('format', {}).get('tags', {}).get('timecode')
              or next((s.get('tags', {}).get('timecode') for s in j['streams'] if s['codec_type'] == 'data'), None))
        return v.get('field_order'), v.get('sample_aspect_ratio'), v['pix_fmt'], tc

    def _check(self, out, what):
        order, sar, pix, tc = self._probe(out)
        self.assertIn(order, ('tt', 'tb'), f'{what}: the interlace flag was lost ({order})')
        self.assertEqual(sar, '64:45', f'{what}: the pixel shape was lost')
        self.assertEqual(tc, '10:00:00:00', f'{what}: the timecode was lost')
        self.assertFalse(pix.startswith('yuva'), f'{what}: a keyless clip gained a key ({pix})')

    def test_through_hdr(self):
        self._check(m.convert_clip_to_mov(self.src, os.path.join(self.tmp, 'a'), 'A',
                                          lut={'own': 'HLG', 'name': 'x'}, log=lambda *a: None), 'HDR')

    def test_through_the_re_encode(self):
        self._check(m.convert_clip_to_mov(self.src, os.path.join(self.tmp, 'b'), 'B', lut=None,
                                          clear_frames='start', log=lambda *a: None), 'clear frame')

    def test_written_in_the_hidden_folder_not_as_a_dot_file(self):
        # iCloud hides a file named with a dot and the flag survives the
        # rename (2.5.6); the MOV routes wrote '.NAME.machuna-part.mov'. Each
        # route must write inside '.machuna-partial', under a plain name.
        from unittest import mock
        moved = []
        real = os.replace
        def spy(a, b, *args, **kw):
            moved.append(a)
            return real(a, b, *args, **kw)
        with mock.patch.object(m.os, 'replace', spy):
            for i, kw in enumerate(({'lut': {'own': 'HLG', 'name': 'x'}}, {'lut': None, 'clear_frames': 'start'},
                                    {'lut': None, 'sound_file': self.wav()})):
                m.convert_clip_to_mov(self.src, os.path.join(self.tmp, f'p{i}'), f'P{i}', log=lambda *a: None, **kw)
        self.assertEqual(len(moved), 3, moved)
        for a in moved:
            self.assertEqual(os.path.basename(os.path.dirname(a)), '.machuna-partial', a)
            self.assertFalse(os.path.basename(a).startswith('.'), a)

    def wav(self):
        w = os.path.join(self.tmp, 'S.wav')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=d=0.2', w],
                       check=True, stdin=subprocess.DEVNULL)
        return w


class TestTwentyTwentyTenBitIsNotSdr(unittest.TestCase):
    """Found by the review: broadcast HEVC HLG often says transfer 'bt2020-10'
    (HLG only in an SEI), which was taken as SDR and refused by MacHuna's own
    HLG to SDR. It says nothing about HLG or SDR: unknown, the user's call."""

    def test_bt2020_10_and_12_are_unknown(self):
        for tf in ('bt2020-10', 'bt2020-12'):
            self.assertIsNone(m._clip_transfer({'color_space': 'bt2020nc', 'color_transfer': tf}))
        self.assertEqual(m._clip_transfer({'color_transfer': 'bt709'}), 'SDR')


class TestEifToEif(unittest.TestCase):
    """Swift decision 80 (2.12.0): an EIF to K-Frame EIF when something
    changes, only what changed redone. Every picture word is copied byte for
    byte unless HDR or clear frames change the picture; the header is the
    SOURCE's own with only the description (0x004), the .eaf flag (0x060),
    the frame count (0x06C) and the video end (0x080) changed, so a K-Frame's
    own header bytes survive. Nothing changing is refused, nothing written."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        import subprocess
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(m.clear_stop)
        self.ff = m._get_ffmpeg_path('ffmpeg')
        clip = os.path.join(self.tmp, 'src.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'gradients=s=1920x1080:c0=0xC03030:c1=0x3060C0:r=25:d=0.12',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.12',
                        '-vf', 'format=yuva444p10le,geq=lum=lum(X\\,Y):cb=cb(X\\,Y):cr=cr(X\\,Y):a=X*255/W',
                        '-c:v', 'prores_ks', '-profile:v', '4', '-c:a', 'pcm_s16le', '-shortest', clip],
                       check=True, stdin=subprocess.DEVNULL)
        src_dir = os.path.join(self.tmp, 'src')
        os.makedirs(src_dir)
        self.src = m.convert_clip_to_eif(clip, src_dir, log=lambda *a: None, out_name='0001')
        # A K-Frame's own byte in the header (its thumbnail area) must survive.
        with open(self.src, 'r+b') as f:
            f.seek(0x8E4); f.write(b'KFRAME')
        self.h = m.EIFHeader(self.src)
        self.wav = os.path.join(self.tmp, 'other.wav')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=880:sample_rate=48000:duration=0.5', self.wav],
                       check=True, stdin=subprocess.DEVNULL)

    def _parts(self, path):
        b = Path(path).read_bytes()
        h = m.EIFHeader(path)
        frames = h.frame_count * 3 * m._EIF_UNIT_BYTES
        return b[:h.video_start], b[h.video_start:h.video_start + frames], b[h.video_start + frames:]

    def _go(self, tag, **kw):
        d = os.path.join(self.tmp, tag)
        os.makedirs(d)
        return m.convert_eif_to_eif(self.src, d, out_name='0002', log=lambda *a: None, **kw)

    def test_a_new_sound_keeps_every_picture_word(self):
        out = self._go('sound', sound_file=self.wav)
        head0, pic0, tail0 = self._parts(self.src)
        head1, pic1, tail1 = self._parts(out)
        self.assertEqual(pic1, pic0, 'the picture changed')
        self.assertEqual(tail1, tail0)
        self.assertEqual(head1, head0, 'the header changed though only the sound did')
        new = m._read_eaf_words(m.eaf_path_for(out), lambda *a: None)
        old = m._read_eaf_words(m.eaf_path_for(self.src), lambda *a: None)
        self.assertIsNotNone(new)
        self.assertEqual(len(new), len(old), 'the sound is not fitted to the picture')
        self.assertFalse((new == old).all(), 'the old sound was kept')

    def test_a_new_description_changes_only_its_bytes_and_copies_the_eaf(self):
        out = self._go('desc', description='Home goal')
        head0, pic0, _ = self._parts(self.src)
        head1, pic1, _ = self._parts(out)
        self.assertEqual(pic1, pic0)
        self.assertEqual(m.EIFHeader(out).clip_name, 'HOME GOAL')
        self.assertEqual(head1[:0x004] + head1[0x024:], head0[:0x004] + head0[0x024:],
                         'header bytes other than the description changed')
        self.assertEqual(head1[0x8E4:0x8EA], b'KFRAME')
        self.assertEqual(Path(m.eaf_path_for(out)).read_bytes(), Path(m.eaf_path_for(self.src)).read_bytes())

    def test_sound_removed(self):
        out = self._go('mute', include_audio=False)
        head1, pic1, _ = self._parts(out)
        self.assertEqual(pic1, self._parts(self.src)[1])
        self.assertFalse(os.path.exists(m.eaf_path_for(out)))
        self.assertEqual(struct.unpack_from('<I', head1, 0x060)[0] & 0x04, 0, 'still says it has an .eaf')

    def test_clear_frames_add_black_keyed_off_frames_and_delay_the_sound(self):
        import numpy as np
        out = self._go('clear', clear_frames='both')
        h = m.EIFHeader(out)
        self.assertEqual(h.frame_count, self.h.frame_count + 2)
        _, pic0, _ = self._parts(self.src)
        _, pic1, _ = self._parts(out)
        frame = 3 * m._EIF_UNIT_BYTES
        self.assertEqual(pic1[:frame], m._clear_eif_frame(True))
        self.assertEqual(pic1[-frame:], m._clear_eif_frame(True))
        self.assertEqual(pic1[frame:-frame], pic0)
        self.assertEqual(h.video_end, (h.video_start + h.frame_count * frame) & 0xFFFFFFFF)
        new = m._read_eaf_words(m.eaf_path_for(out), lambda *a: None)
        old = m._read_eaf_words(m.eaf_path_for(self.src), lambda *a: None)
        spf = m._samples_per_frame(h.fps)
        self.assertTrue((new[:spf] == 0).all(), 'no silence in front')
        np.testing.assert_array_equal(new[spf:spf + len(old)], old)

    def test_hdr_changes_the_picture_and_never_the_key(self):
        import numpy as np
        out = self._go('hdr', lut={'own': 'HLG', 'name': "MacHuna's own"})
        _, pic0, _ = self._parts(self.src)
        _, pic1, _ = self._parts(out)
        w0 = np.frombuffer(pic0, '<u4'); w1 = np.frombuffer(pic1, '<u4')
        self.assertEqual(len(w0), len(w1))
        np.testing.assert_array_equal(w1 >> 20, w0 >> 20)            # the key
        self.assertFalse(np.array_equal(w1 & 0xFFFFF, w0 & 0xFFFFF), 'the picture did not change')
        y = (w1 >> 10) & 0x3FF
        self.assertTrue(((y >= 4) & (y <= 1019)).all())

    def test_written_over_itself_is_refused_and_both_files_kept(self):
        # Found by the review: EIF to EIF into its own folder under its own
        # name deleted the source .eif and .eaf (the app refuses it first).
        d = os.path.dirname(self.src)
        before = Path(self.src).read_bytes(), Path(m.eaf_path_for(self.src)).read_bytes()
        with self.assertRaises(ValueError) as cm:
            m.convert_eif_to_eif(self.src, d, out_name=Path(self.src).stem, description='renamed',
                                 log=lambda *a: None)
        self.assertIn('itself', str(cm.exception))
        self.assertEqual((Path(self.src).read_bytes(), Path(m.eaf_path_for(self.src)).read_bytes()), before)

    def test_written_over_itself_by_another_case_is_refused(self):
        # The Mac's disk (and Windows') ignores case: 0915.EIF converted to
        # number 0915 is written to 0915.eif, the same file. A guard comparing
        # the names as text let it through (found while writing the PC notes).
        d = tempfile.mkdtemp(dir=self.tmp)
        upper = os.path.join(d, 'CASE.EIF')
        shutil.copyfile(self.src, upper)
        shutil.copyfile(m.eaf_path_for(self.src), os.path.join(d, 'CASE.eaf'))
        if not os.path.exists(os.path.join(d, 'case.eif')):
            self.skipTest('this disk tells case apart')
        before = Path(upper).read_bytes(), Path(d, 'CASE.eaf').read_bytes()
        with self.assertRaises(ValueError) as cm:
            m.convert_eif_to_eif(upper, d, out_name='case', description='renamed', log=lambda *a: None)
        self.assertIn('itself', str(cm.exception))
        self.assertEqual((Path(upper).read_bytes(), Path(d, 'CASE.eaf').read_bytes()), before)

    def test_nothing_to_change_writes_nothing(self):
        d = os.path.join(self.tmp, 'same')
        os.makedirs(d)
        with self.assertRaises(ValueError) as cm:
            m.convert_eif_to_eif(self.src, d, out_name='0003', log=lambda *a: None)
        self.assertIn('nothing to change', str(cm.exception))
        self.assertEqual(os.listdir(d), [])

    def test_stop_leaves_nothing(self):
        d = os.path.join(self.tmp, 'stop')
        os.makedirs(d)
        m.request_stop()
        res = None
        try:
            res = m.convert_eif_to_eif(self.src, d, out_name='0004', log=lambda *a: None, sound_file=self.wav)
        except m.ConversionStopped:
            pass
        self.assertIsNone(res)
        self.assertFalse([n for n in os.listdir(d) if not n.startswith('.')], 'a stopped EIF was left')


class TestHdrLutOnClips(unittest.TestCase):
    """HDR item 2 (Swift decision 78): a clip to Kahuna SWS or K-Frame EIF
    with a LUT. The LUT changes the fill only, after every other step, so
    an identity LUT must leave the whole file byte for byte as without one,
    and the key is never touched."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(m.clear_stop)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _cube(self, fn, name):
        n = 9
        lines = ['# INPUT CICP: 1 1 1', '# OUTPUT CICP: 1 1 1', f'LUT_3D_SIZE {n}']
        for b in range(n):
            for g in range(n):
                for r in range(n):
                    lines.append('%.6f %.6f %.6f' % fn(r / (n - 1), g / (n - 1), b / (n - 1)))
        p = os.path.join(self.tmp, name + '.cube')
        Path(p).write_text('\n'.join(lines) + '\n')
        return {'path': p, 'levels': 'full', 'name': name}

    def _keyed_clip(self, smooth=False):
        # Bars (or a smooth colour gradient) with a left-to-right ramp key,
        # 4:4:4 with alpha, 2 frames. The bars' sharp edges, sampled 4:2:2,
        # hold colours no RGB can (2004 pixels a frame, measured): any LUT
        # clips those, so "an identity LUT changes nothing" is tested on real
        # colours, the gradient.
        import subprocess
        out = os.path.join(self.tmp, 'smooth.mov' if smooth else 'bars.mov')
        pic = ('gradients=s=1920x1080:c0=0xC03030:c1=0x3060C0:x0=0:y0=0:x1=1919:y1=1079:r=25:d=0.08'
               if smooth else 'smptehdbars=s=1920x1080:r=25:d=0.08')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        pic, '-vf',
                        "format=yuva444p10le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='X*255/W',"
                        "setparams=range=tv:colorspace=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', out],
                       check=True, stdin=subprocess.DEVNULL)
        return out

    def _sws(self, src, lut, tag, lines=None):
        d = os.path.join(self.tmp, tag); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False, split_fat32=False,
                       log=(lines.append if lines is not None else (lambda *a: None)), lut=lut)
        p = os.path.join(d, '1.SWS'); h = m.HulaSWSHeader(p); b = Path(p).read_bytes()
        return b, h

    def test_an_identity_lut_leaves_sws_and_eif_byte_for_byte(self):
        src = self._keyed_clip(smooth=True)
        ident = self._cube(lambda r, g, b: (r, g, b), 'Identity')
        plain, hp = self._sws(src, None, 'plain')
        same, hs = self._sws(src, ident, 'ident')
        # From the picture on: the header holds the time to the second.
        self.assertTrue(plain[hp.data_offset:] == same[hs.data_offset:], 'an identity LUT changed the SWS')
        e1 = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0001')
        e2 = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0002', lut=ident)
        h1, h2 = m.EIFHeader(e1), m.EIFHeader(e2)
        b1, b2 = Path(e1).read_bytes(), Path(e2).read_bytes()
        self.assertTrue(b1[h1.video_start:] == b2[h2.video_start:], 'an identity LUT changed the EIF')

    def test_a_lut_changes_the_fill_and_never_the_key(self):
        import numpy as np
        src = self._keyed_clip()
        half = self._cube(lambda r, g, b: (r / 2, g / 2, b / 2), 'Half')
        plain, hp = self._sws(src, None, 'plain')
        halved, hh = self._sws(src, half, 'half')
        ps = hp.plane_size
        fill_p = plain[hp.data_offset:hp.data_offset + ps]
        fill_h = halved[hh.data_offset:hh.data_offset + ps]
        y_p = m._v210_plane_to_yuv(fill_p, 1920, 1080, 1)[0][..., 0]
        y_h = m._v210_plane_to_yuv(fill_h, 1920, 1080, 1)[0][..., 0]
        # Full levels: a code is halved, so the bars' 75% white (Y 721) becomes ~360.
        row = 100
        top = y_p[row].max()
        got = y_h[row][int(np.argmax(y_p[row]))]
        self.assertAlmostEqual(float(got), top / 2, delta=1.0)
        # Every key plane (after the fill planes) identical.
        n = hp.frame_count
        self.assertTrue(plain[hp.data_offset + n * ps:hp.data_offset + 2 * n * ps]
                        == halved[hh.data_offset + n * ps:hh.data_offset + 2 * n * ps],
                        'the LUT changed the key')

    def test_a_lut_reaches_the_eif_picture(self):
        import numpy as np
        src = self._keyed_clip()
        half = self._cube(lambda r, g, b: (r / 2, g / 2, b / 2), 'Half')
        e1 = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0001')
        e2 = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0002', lut=half)
        b1, b2 = Path(e1).read_bytes(), Path(e2).read_bytes()
        s1, s2 = m.EIFHeader(e1).video_start, m.EIFHeader(e2).video_start
        self.assertEqual(len(b1) - s1, len(b2) - s2)
        self.assertFalse(b1[s1:] == b2[s2:], 'the LUT did not reach the EIF')

    def test_the_log_names_the_lut(self):
        src = self._keyed_clip()
        lines = []
        self._sws(src, self._cube(lambda r, g, b: (r, g, b), 'Test LUT'), 'named', lines)
        self.assertTrue(any('HDR: Test LUT' in str(l) for l in lines), lines)

    def test_stop_stops_the_lut_step(self):
        src = self._keyed_clip()
        cube = m.read_cube(self._cube(lambda r, g, b: (r, g, b), 'S')['path'])
        out = os.path.join(self.tmp, 'fill.v210')
        m.request_stop()
        with self.assertRaises(m.ConversionStopped):
            m._fill_through_lut([self.ff, '-v', 'error', '-i', src], out, 1920, 1080, cube, 'full')

    def test_the_lut_sees_each_pixels_own_colour(self):
        # Applied after 4:2:2, a pixel's colour would be its neighbour's or a
        # mean, and a LUT that maps colour into brightness would get fine
        # colour detail wrong. A clip whose every other column is red, the
        # rest blue at the same brightness: a LUT whose output brightness is
        # its input red must give the red columns a different brightness from
        # the blue ones.
        import subprocess, numpy as np
        src = os.path.join(self.tmp, 'cols.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=c=black:s=1920x1080:r=25:d=0.04', '-vf',
                        "format=gbrp10le,geq=r='if(mod(X,2),0,800)':g='0':b='if(mod(X,2),800*0.2126/0.0722,0)',"
                        "format=yuv444p10le,setparams=range=tv:colorspace=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', src], check=True, stdin=subprocess.DEVNULL)
        redness = self._cube(lambda r, g, b: (r, r, r), 'Redness')
        sws, h = self._sws(src, redness, 'cols')
        y = m._v210_plane_to_yuv(sws[h.data_offset:h.data_offset + h.plane_size], 1920, 1080, 1)[0][..., 0]
        row = y[540, 100:200]
        self.assertGreater(float(row[0::2].mean() - row[1::2].mean()), 100,
                           f'red and blue columns came out alike: {row[:8]}')


class TestHdrSourceKeepsItsValues(unittest.TestCase):
    """2026-11-11 (a K-Frame user's report, re-measured): a clip labelled
    BT.2020 (HDR) had its colours converted to BT.709 values on the way to SWS
    and EIF (up to 73 Y and 58 chroma codes of 1023 on colour bars), because
    every route asked ffmpeg for a BT.709 output. An HDR desk reads those
    values as BT.2020, so saturated colours shifted. SWS and EIF hold no colour
    label: the values must go through exactly as they came in, whatever the
    source is labelled. Neutrals were never affected."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _clip(self, name, tags):
        import subprocess
        out = os.path.join(self.tmp, name + '.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'smptehdbars=s=1920x1080:r=25:d=0.08', '-vf',
                        f'format=yuv422p10le,setparams=range=tv:{tags}',
                        '-c:v', 'prores_ks', '-profile:v', '3', out], check=True)
        return out

    def _pair(self):
        import subprocess
        hd = self._clip('hd', 'colorspace=bt709:color_primaries=bt709:color_trc=bt709')
        hdr = self._clip('hdr', 'colorspace=bt2020nc:color_primaries=bt2020:color_trc=arib-std-b67')
        raw = [subprocess.run([self.ff, '-v', 'error', '-i', p, '-frames:v', '1', '-f', 'rawvideo',
                               '-pix_fmt', 'yuv422p10le', '-'], capture_output=True).stdout for p in (hd, hdr)]
        self.assertEqual(raw[0], raw[1], 'test sources must hold the same pixels, only labelled differently')
        return hd, hdr

    def test_an_hdr_labelled_clip_reaches_sws_and_eif_unchanged(self):
        hd, hdr = self._pair()
        pictures = {}
        for tag, src in (('hd', hd), ('hdr', hdr)):
            eif = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name=f'{tag}eif')
            h = m.EIFHeader(eif)
            with open(eif, 'rb') as f:
                f.seek(h.video_start)
                pictures[('eif', tag)] = f.read(3 * m._EIF_UNIT_BYTES)
            d = os.path.join(self.tmp, f'{tag}sws'); os.makedirs(d)
            m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False,
                           split_fat32=False, log=lambda *a: None)
            hs = m.HulaSWSHeader(os.path.join(d, '1.SWS'))
            pictures[('sws', tag)] = Path(d, '1.SWS').read_bytes()[hs.data_offset:hs.data_offset + hs.plane_size]
        for route in ('eif', 'sws'):
            self.assertTrue(pictures[(route, 'hd')] == pictures[(route, 'hdr')],
                            f'{route}: an HDR-labelled clip came out with different values')

    def test_the_log_says_an_hdr_clip_keeps_its_values(self):
        hd, hdr = self._pair()
        note = 'labelled HDR (BT.2020)'
        for tag, src, want in (('hd', hd, False), ('hdr', hdr, True)):
            for route in ('sws', 'eif'):
                lines = []
                d = os.path.join(self.tmp, f'log-{tag}-{route}'); os.makedirs(d)
                if route == 'sws':
                    m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False,
                                   split_fat32=False, log=lines.append)
                else:
                    m.convert_clip_to_eif(src, d, log=lines.append, out_name='0001')
                said = note in '\n'.join(map(str, lines))
                self.assertEqual(said, want, f'{route}, {tag}: HDR note {"missing" if want else "wrongly given"}')


class TestTgaAlphaIsReadNotAssumed(unittest.TestCase):
    """Fable black-box pass, 2026-10-08: the probe assumed every TGA has alpha,
    so a 24-bit TGA sequence (common for fill-only graphics) failed to convert
    to SWS - ffmpeg was asked to extract a key that was not there."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _seq(self, mode, alpha=255):
        from PIL import Image
        files = []
        for i in range(3):
            p = os.path.join(self.tmp, f'{mode}_{alpha}_{i:04d}.tga')
            colour = (40 * i, 80, 120) + ((alpha,) if mode == 'RGBA' else ())
            Image.new(mode, (1920, 1080), colour).save(p)
            files.append(p)
        return files

    def _sws(self, files):
        d = tempfile.mkdtemp(dir=self.tmp)
        return m.HulaSWSHeader(m.convert_tga_sequence(files, 1, d, '1080p25', False, False,
                                                      lambda *a: None, write_log=False))

    def test_a_24_bit_tga_sequence_converts_without_a_key(self):
        h = self._sws(self._seq('RGB'))
        self.assertEqual(h.frame_count, 3)
        self.assertFalse(h.has_key)

    def test_a_32_bit_tga_sequence_keeps_its_key_even_fully_opaque(self):
        """"Always retain an alpha if there is one" (David, 2026-10-08)."""
        self.assertTrue(self._sws(self._seq('RGBA', 255)).has_key)
        self.assertTrue(self._sws(self._seq('RGBA', 128)).has_key)


class TestTgaSequenceWithoutSymlinks(unittest.TestCase):
    """Found on Windows, 2026-10-15: an ordinary Windows user may not make
    symbolic links (WinError 1314), so the numbered links that line a TGA
    sequence up for ffmpeg failed and every TGA-sequence route failed with them.
    A refused symlink must fall back to a hard link, and a refused hard link
    (TGAs on a memory stick, temp on C:) to a copy, with the same output."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        from PIL import Image
        self.files = []
        for i in range(3):
            p = os.path.join(self.tmp, f'seq_{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (60 * i, 90, 140, 200)).save(p)
            self.files.append(p)
        # An SWS header holds the time it was written, to the second (found
        # from Windows, where a conversion takes over half a second): freeze the
        # clock, or two identical conversions differ when a second ticks over.
        from unittest import mock
        real = m.datetime

        class Frozen(real):
            @classmethod
            def now(cls, tz=None):
                return real(2026, 10, 15, 12, 0, 0)
        patcher = mock.patch.object(m, 'datetime', Frozen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sws_bytes(self, name):
        d = os.path.join(self.tmp, name); os.makedirs(d)
        out = m.convert_tga_sequence(self.files, 1, d, '1080p25', False, False,
                                     lambda *a: None, write_log=False)
        return Path(out).read_bytes()

    @staticmethod
    def _refuse(*a, **k):
        raise OSError(1314, 'A required privilege is not held by the client')

    def test_refused_symlink_gives_the_same_sws(self):
        from unittest import mock
        reference = self._sws_bytes('ref')
        with mock.patch('os.symlink', side_effect=self._refuse):
            self.assertEqual(self._sws_bytes('hard'), reference)

    def test_refused_symlink_and_hard_link_gives_the_same_sws(self):
        from unittest import mock
        reference = self._sws_bytes('ref')
        with mock.patch('os.symlink', side_effect=self._refuse), \
             mock.patch('os.link', side_effect=OSError(18, 'Cross-device link')):
            self.assertEqual(self._sws_bytes('copy'), reference)

    def test_refused_symlink_gives_the_same_mov(self):
        """A second route through the same helper: TGA sequence to MOV."""
        from unittest import mock
        def mov(name):
            d = os.path.join(self.tmp, name); os.makedirs(d)
            return m.convert_tga_seq_to_mov(self.files, d, 'clip', 25.0, log=lambda *a: None)
        outs = [mov('ref')]
        with mock.patch('os.symlink', side_effect=self._refuse), \
             mock.patch('os.link', side_effect=self._refuse):
            outs.append(mov('nolink'))
        self.assertTrue(os.path.getsize(outs[0]) > 0)
        # ProRes in a MOV carries no timestamp, so the two must match exactly.
        self.assertEqual(Path(outs[1]).read_bytes(), Path(outs[0]).read_bytes())


class TestTextIsUtf8Everywhere(unittest.TestCase):
    """Found on Windows, 2026-10-15: Python there reads and writes text in the
    old Western code page unless told otherwise, so a clip named in Polish,
    Cyrillic or Greek could fail to be read (ffprobe's report) or leave no log.
    A Mac is always UTF-8, so these tests make this Mac behave like Windows."""

    NAME = 'Ёлка Łódź'   # 'Ё' is UTF-8 D0 81; 0x81 has no meaning in cp1252

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _clip(self):
        import subprocess
        src = os.path.join(self.tmp, f'{self.NAME}.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=192x108:rate=25', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
                        '-t', '0.2', '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', src], check=True)
        return src

    def test_ffprobe_report_is_read_as_utf8_whatever_the_locale(self):
        from unittest import mock
        src = self._clip()
        with mock.patch('locale.getencoding', return_value='cp1252'):
            self.assertEqual(m.get_video_info(src)['width'], 192)
            self.assertIsNotNone(m.sound_file_info(src))

    def _run_as_windows(self, code):
        """Run `code` in a fresh Python whose default text encoding is not
        UTF-8 (Latin-1 here, the nearest a Mac offers to Windows' cp1252)."""
        import subprocess
        env = dict(os.environ, LC_ALL='en_US.ISO8859-1', LANG='en_US.ISO8859-1', PYTHONUTF8='0',
                   PYTHONPATH=os.path.dirname(os.path.abspath(m.__file__)))
        probe = subprocess.run([sys.executable, '-c', 'import locale; print(locale.getencoding())'],
                               env=env, capture_output=True, text=True, encoding='utf-8')
        if 'utf' in probe.stdout.lower():
            self.skipTest('cannot set a non-UTF-8 locale on this machine')
        r = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True,
                           text=True, encoding='utf-8')
        self.assertEqual(r.returncode, 0, r.stderr)

    def _only_log(self, d):
        logs = [f for f in os.listdir(d) if f.startswith('MacHuna_Log_')]
        self.assertEqual(len(logs), 1, f'no log written: {os.listdir(d)}')
        return Path(d, logs[0]).read_text(encoding='utf-8')

    def test_batch_log_holds_a_non_latin_name(self):
        d = os.path.join(self.tmp, 'batch'); os.makedirs(d)
        self._run_as_windows(
            'import machuna as m\n'
            f'm._write_batch_log([(1, {self.NAME!r}, "OK")], {d!r}, "1080p25", lambda *a: None)\n')
        self.assertIn(self.NAME, self._only_log(d))

    def test_tga_sequence_log_holds_a_non_latin_name(self):
        from PIL import Image
        files = []
        for i in range(2):
            p = os.path.join(self.tmp, f'{self.NAME}_{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (90, 90, 90, 255)).save(p)
            files.append(p)
        d = os.path.join(self.tmp, 'seq'); os.makedirs(d)
        self._run_as_windows(
            'import machuna as m\n'
            f'm.convert_tga_sequence({files!r}, 1, {d!r}, "1080p25", False, False, '
            'lambda *a: None, write_log=True)\n')
        self.assertIn(self.NAME.split('_')[0], self._only_log(d))

    def test_guard_every_text_read_and_write_names_its_encoding(self):
        """Structural guard: in machuna.py, every text-mode open(), read_text(),
        write_text() and text subprocess call says encoding=. Otherwise the next
        one written works on a Mac and fails on a PC."""
        import ast
        tree = ast.parse(Path(m.__file__).read_text(encoding='utf-8'))
        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')
            kw = {k.arg: k.value for k in node.keywords}
            if 'encoding' in kw:
                continue
            if name == 'open' and isinstance(f, ast.Name):
                mode = node.args[1] if len(node.args) > 1 else kw.get('mode')
                if not (isinstance(mode, ast.Constant) and 'b' in str(mode.value)):
                    bad.append(node.lineno)
            elif name in ('read_text', 'write_text'):
                bad.append(node.lineno)
            elif name in ('run', 'Popen', 'check_output') and any(
                    k in kw and isinstance(kw[k], ast.Constant) and kw[k].value
                    for k in ('text', 'universal_newlines')):
                bad.append(node.lineno)
        self.assertEqual(bad, [], f'text I/O without encoding= at machuna.py lines {bad}')


class TestChildProcessesNeverReadOurInput(unittest.TestCase):
    """Found from Windows, 2026-10-15, and true on a Mac too: ffmpeg listens to
    its input for keys ('q' stops it, and still reports success), and it
    inherited the bridge's input, the pipe the app's requests arrive on. On a
    Mac a request sent during a conversion lost its first byte, and a 'q' cut a
    150-frame job to 112 frames with exit code 0. On Windows ffmpeg hung after
    finishing until the next request arrived."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_request_sent_mid_conversion_reaches_us_whole_and_the_job_finishes(self):
        import subprocess, time
        out = os.path.join(self.tmp, 'job.mov')
        child = (
            'import sys, os\n'
            f'sys.path.insert(0, {os.path.dirname(os.path.abspath(m.__file__))!r})\n'
            'import machuna as m\n'
            'r = m._run_ffmpeg([m._get_ffmpeg_path("ffmpeg"), "-y", "-f", "lavfi", "-i",\n'
            '                   "testsrc=size=1920x1080:rate=25", "-t", "6",\n'
            f'                   "-c:v", "prores_ks", "-profile:v", "4", {out!r}])\n'
            'os.set_blocking(0, False)\n'
            'try: left = os.read(0, 1000)\n'
            'except BlockingIOError: left = b""\n'
            'sys.stdout.write(repr((left, r.returncode)))\n')
        request = b'q{"id":7,"cmd":"cancel","path":"Squad.mov"}\n'
        p = subprocess.Popen([sys.executable, '-c', child], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE)
        time.sleep(0.6)
        p.stdin.write(request); p.stdin.flush()
        left, rc = eval(p.communicate(timeout=120)[0].decode())
        self.assertEqual(left, request, 'ffmpeg read bytes meant for the bridge')
        self.assertEqual(rc, 0)
        self.assertEqual(m.get_video_info(out)['frame_count'], 150, 'ffmpeg stopped early')

    def test_guard_every_child_process_is_given_its_own_input(self):
        """Structural guard: every subprocess start in machuna.py says stdin=
        (or input=). Otherwise the next one written inherits the app's pipe."""
        import ast
        tree = ast.parse(Path(m.__file__).read_text(encoding='utf-8'))
        bad = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ('run', 'Popen', 'check_output', 'call', 'check_call')
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ('subprocess', '_sp')
                    and not {'stdin', 'input'} & {k.arg for k in node.keywords}):
                bad.append(node.lineno)
        self.assertEqual(bad, [], f'child process without stdin= at machuna.py lines {bad}')


class TestNoEmptySws(unittest.TestCase):
    """Fable black-box pass, 2026-10-08: some conversions wrote an SWS with no
    frames (and one claimed audio it did not have), reported as done."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _consistent(self, sws, frames):
        h = m.HulaSWSHeader(sws)
        self.assertEqual(h.frame_count, frames)
        declared = struct.unpack_from('>I', Path(sws).read_bytes()[:0x200], 0x1CC)[0]
        self.assertEqual(declared, os.path.getsize(sws))

    def test_one_50p_frame_to_1080i50_keeps_its_frame(self):
        import subprocess
        src = os.path.join(self.tmp, 'one.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=192x108:rate=50', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
                        '-frames:v', '1', '-t', '0.02', '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', src], check=True)
        d = os.path.join(self.tmp, 'a'); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080i50', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        self._consistent(os.path.join(d, '1.SWS'), 1)

    def test_one_tga_to_1080i50_keeps_its_frame(self):
        from PIL import Image
        p = os.path.join(self.tmp, 'one_0000.tga'); Image.new('RGBA', (1920, 1080), (9, 9, 9, 255)).save(p)
        d = os.path.join(self.tmp, 'b'); os.makedirs(d)
        out = m.convert_tga_sequence([p], 2, d, '1080i50', False, False, lambda *a: None, write_log=False)
        self._consistent(out, 1)

    def test_a_dark_grey_first_frame_is_still_read_as_a_tga(self):
        """2026-10-08: a TGA filled with the byte 9 was read by ffmpeg as CD+G
        karaoke graphics, 300x216 - wipes often start on a near-black frame."""
        from PIL import Image
        files = []
        for i, colour in enumerate(((9, 9, 9, 255), (200, 30, 30, 255), (9, 9, 9, 255))):
            p = os.path.join(self.tmp, f'dark_{i:04d}.tga'); Image.new('RGBA', (1920, 1080), colour).save(p)
            files.append(p)
        self.assertEqual((m.get_video_info(files[0])['width'], m.get_video_info(files[0])['height']), (1920, 1080))
        d = os.path.join(self.tmp, 'dk'); os.makedirs(d)
        out = m.convert_tga_sequence(files, 5, d, '1080p25', False, False, lambda *a: None, write_log=False)
        self._consistent(out, 3)
        h = m.HulaSWSHeader(out)
        rgb, _ = m._hula_decode_frame(Path(out).read_bytes()[h.data_offset:h.data_offset + h.plane_size],
                                      None, h.width, h.height)
        self.assertLess(int(rgb[540, 960, 0]), 20, 'the dark frame was not read as dark grey')

    def test_a_tga_list_of_mixed_sizes_is_scaled_throughout(self):
        from PIL import Image
        files = []
        for i, size in enumerate(((1920, 1080), (1920, 1080), (192, 108), (192, 108))):
            p = os.path.join(self.tmp, f'mix_{i:04d}.tga'); Image.new('RGBA', size, (30 * i, 9, 9, 255)).save(p)
            files.append(p)
        d = os.path.join(self.tmp, 'c'); os.makedirs(d)
        out = m.convert_tga_sequence(files, 3, d, '1080p25', False, False, lambda *a: None, write_log=False)
        self._consistent(out, 4)


class TestFableSmallFixes(unittest.TestCase):
    """Fable black-box pass, 2026-10-08: three smaller faults."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_engine_refuses_a_still_to_eif(self):
        """Stills convert to Kahuna SWS only (settled). The apps block it; the
        engine wrote a one-frame EIF anyway."""
        from PIL import Image
        for ext in ('png', 'jpg', 'tga'):
            p = os.path.join(self.tmp, f'still.{ext}')
            Image.new('RGB', (640, 360), (9, 120, 9)).save(p)
            with self.subTest(ext=ext):
                with self.assertRaises(ValueError):
                    m.convert_clip_to_eif(p, self.tmp, log=lambda *a: None, out_name='0001')
                self.assertFalse(os.path.exists(os.path.join(self.tmp, '0001.eif')))

    def test_a_scaled_key_stays_in_the_legal_range(self):
        """Scaling a hard-edged key overshot to 4..1016 in SWS (EIF clamps)."""
        import subprocess, numpy as np
        src = os.path.join(self.tmp, 'k.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-t', '0.08', '-f', 'lavfi',
                        '-i', 'testsrc2=size=192x108:rate=25', '-vf',
                        "format=yuva444p12le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(mod(X,16),8),4095,0)'",
                        '-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le', src], check=True)
        d = os.path.join(self.tmp, 'kd'); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080p25', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        h = m.HulaSWSHeader(os.path.join(d, '1.SWS'))
        data = Path(d, '1.SWS').read_bytes()
        key_off = h.data_offset + h.frame_count * h.plane_size
        k = m._v210_plane_to_yuv(data[key_off:key_off + h.plane_size], 1920, 1080, 1)[0][..., 0]
        self.assertGreaterEqual(float(k.min()), 64)
        self.assertLessEqual(float(k.max()), 940)



# Desk-made reference EIFs: copies in the Swift repo's test media (2026-11-09), because
# the Desktop folders cannot be listed from here (macOS privacy), which skipped these
# tests on the M5. The Desktop originals are the fallback.
_USER_REF = Path(os.path.expanduser('~/Developer/MacHuna-Swift/testmedia/user-ref'))


def _ref_dir(copy, desktop):
    return _USER_REF / copy if (_USER_REF / copy).is_dir() else Path(os.path.expanduser(desktop))


REFERENCE_EIF_DIR = _ref_dir('reference-eif-50i', '~/Desktop/TEST WIPES/50i/EIF')


def _reference_files_readable():
    """Existing is not the same as listable.

    macOS 27 reset the TCC grants, so this directory reports as present while
    listing it raises PermissionError. Checking is_dir() alone let the test
    run against nothing and fail for a reason that has nothing to do with the
    code under test.
    """
    try:
        return any(REFERENCE_EIF_DIR.glob('*.eif'))
    except OSError:
        return False


@unittest.skipUnless(_reference_files_readable(),
                     'reference K-Frame files not readable on this machine')
class TestEafAgainstRealFiles(unittest.TestCase):
    """The six real .eaf files. Their audio must line up with their video."""

    def test_audio_duration_equals_video_duration(self):
        checked = 0
        for eif in sorted(REFERENCE_EIF_DIR.glob('*.eif')):
            pcm = m.read_eaf_stereo(m.eaf_path_for(str(eif)), log=lambda *a: None)
            if pcm is None:
                continue
            h = m.EIFHeader(str(eif))
            audio_s = (len(pcm) // 4) / float(m.EAF_SAMPLE_RATE)   # stereo s16: 4 bytes per sample
            video_s = h.frame_count / h.fps
            with self.subTest(clip=eif.name):
                self.assertAlmostEqual(audio_s, video_s, places=2)
            checked += 1
        self.assertGreater(checked, 0, 'no .eaf companions found to check')

    def test_clips_without_a_companion_read_as_no_audio(self):
        for eif in sorted(REFERENCE_EIF_DIR.glob('*.eif')):
            if not Path(m.eaf_path_for(str(eif))).exists():
                with self.subTest(clip=eif.name):
                    self.assertIsNone(m.read_eaf_stereo(m.eaf_path_for(str(eif))))


REFERENCE_EIF_DIRS = (REFERENCE_EIF_DIR,
                      _ref_dir('reference-eif-50p', '~/Desktop/TEST WIPES/50P/EIF'))

# EIF header 0x064 rate code, as every desk-made reference file has it:
# 0x10484 in all 18 at 25fps, 0x104A4 in all 10 at 50fps.
EIF_RATE_CODE = {25: 0x00010484, 50: 0x000104A4}


def _eif_rate_and_duration(path):
    with open(path, 'rb') as f:
        head = f.read(0x100)
    return struct.unpack_from('<I', head, 0x064)[0], struct.unpack_from('<I', head, 0x0FC)[0]


class TestEifRateCode(unittest.TestCase):
    """The K-Frame reads 0x064 as the clip's rate. Desk session 2026-10-07: a
    25fps MacHuna EIF carrying the 50fps code played too fast on a 1080i 25Hz
    desk, and the same file with only that field corrected played correctly.

    Driven through every EIF writer, because all four call the header builder
    and a fix that reached only one would be the "one of four paths" failure
    this suite has seen before. Read back from the file on disk."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.quiet = lambda *a, **k: None

    def _mov(self, fps):
        import subprocess
        out = os.path.join(self.tmp, f'src{fps}.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', f'testsrc=size=192x108:rate={fps}',
                        '-frames:v', '2', '-c:v', 'prores_ks', '-profile:v', '3',
                        '-pix_fmt', 'yuv422p10le', out], check=True)
        return out

    def _outputs(self, fps):
        """One EIF from each of the four writers, all at this rate."""
        made = {}
        d = os.path.join(self.tmp, f'out{fps}')
        os.makedirs(d, exist_ok=True)
        src = self._mov(fps)

        made['clip'] = m.convert_clip_to_eif(src, d, log=self.quiet, out_name=f'clip{fps}')

        from PIL import Image
        tgas = []
        for i in range(2):
            p = os.path.join(self.tmp, f't{fps}_{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (40 * i, 80, 160, 255)).save(p)
            tgas.append(p)
        made['tga'] = m.convert_tga_seq_to_eif(tgas, d, f'TGA{fps}', float(fps),
                                               log=self.quiet, out_name=f'tga{fps}')
        if fps == 25:
            # An interlaced TGA sequence is always written at 25fps, woven, as
            # a K-Frame stores 50i; so it is checked here, even when asked for 50.
            made['tga_interlaced'] = m.convert_tga_seq_to_eif(
                tgas, d, 'TGAI', 50.0, log=self.quiet, out_name='tgai',
                source_interlaced=True)

        # convert_sws_to_eif takes its rate from the SWS: 1080i50 is 25fps, 1080p50 is 50.
        sws_dir = os.path.join(self.tmp, f'sws{fps}')
        os.makedirs(sws_dir, exist_ok=True)
        std = '1080i50' if fps == 25 else '1080p50'
        sws_src = self._mov(50)     # 50p source: woven to 1080i50, or kept for 1080p50
        m.convert_clip(sws_src, 7, sws_dir, video_standard=std, include_audio=False,
                       split_fat32=False, log=self.quiet)
        made['sws'] = m.convert_sws_to_eif(os.path.join(sws_dir, '7.SWS'), d,
                                           log=self.quiet, out_name=f'sws{fps}')
        return made

    def test_every_writer_stamps_the_rate_code_for_its_own_rate(self):
        for fps, dur in ((25, 40000), (50, 20000)):
            for route, path in self._outputs(fps).items():
                rate, got_dur = _eif_rate_and_duration(path)
                with self.subTest(route=route, fps=fps):
                    self.assertEqual(got_dur, dur, 'frame duration must say the clip rate')
                    self.assertEqual(hex(rate), hex(EIF_RATE_CODE[fps]),
                                     f'0x064 must be the {fps}fps rate code')

    @unittest.skipUnless(_reference_files_readable(),
                         'reference K-Frame files not readable on this machine')
    def test_builder_matches_every_desk_made_file(self):
        """The expected codes above come from the desk, not from memory: every
        reference file's own 0x064 must equal what the builder writes for that
        file's rate."""
        checked = 0
        for folder in REFERENCE_EIF_DIRS:
            for eif in sorted(folder.glob('*.eif')):
                rate, dur = _eif_rate_and_duration(eif)
                fps = 1_000_000 // dur
                built = struct.unpack_from('<I', m._build_eif_header('X', 1, float(fps)), 0x064)[0]
                with self.subTest(clip=f'{folder.parent.name}/{eif.name}', fps=fps):
                    self.assertEqual(rate, EIF_RATE_CODE[fps])
                    self.assertEqual(hex(built), hex(rate))
                checked += 1
        self.assertEqual(checked, 28, 'expected all 28 desk-made reference files')


class TestMovNaming(unittest.TestCase):
    """QuickTime MOV names.

    Unlike a slot number, a blank field here is VALID and means "name it after
    the source" - that was the behaviour before naming existed and it stays
    the default. So the interesting cases are that blank passes validation,
    and that several blanks do not accuse each other of being duplicates.
    """

    MODE = 'mov'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_blank_is_valid_and_means_source_name(self):
        self.assertEqual(m.normalise_bespoke_value('', self.MODE), '')
        self.assertEqual(m.normalise_bespoke_value('   ', self.MODE), '')

    def test_a_typed_name_becomes_that_file(self):
        v = m.normalise_bespoke_value('Wipe 01', self.MODE)
        self.assertEqual(v, 'Wipe 01')
        self.assertEqual(m.bespoke_output_name(v, self.MODE), 'Wipe 01.mov')

    def test_a_typed_extension_is_not_doubled(self):
        v = m.normalise_bespoke_value('promo.mov', self.MODE)
        self.assertEqual(m.bespoke_output_name(v, self.MODE), 'promo.mov')

    def test_names_that_would_not_survive_a_filesystem_are_refused(self):
        for bad in ('a/b', 'a:b', 'a*b', 'a?b', '.hidden', 'x' * 65):
            with self.subTest(bad=bad):
                self.assertIsNone(m.normalise_bespoke_value(bad, self.MODE))

    def test_several_blank_rows_are_not_duplicates_of_each_other(self):
        entries = [('one', ''), ('two', ''), ('three', '')]
        codes, problems = m._analyse_bespoke_ids(entries, self.MODE, self.tmp)
        self.assertEqual(codes, [None, None, None], problems)
        self.assertEqual(problems, [])

    def test_two_rows_with_the_same_typed_name_are_blocked(self):
        entries = [('one', 'same'), ('two', 'same'), ('three', '')]
        codes, problems = m._analyse_bespoke_ids(entries, self.MODE, self.tmp)
        self.assertIsNotNone(codes[0])
        self.assertIsNotNone(codes[1])
        self.assertIsNone(codes[2], 'the blank row should be untouched')
        self.assertTrue(problems)

    def test_a_name_that_already_exists_in_the_destination_is_blocked(self):
        Path(self.tmp, 'taken.mov').write_bytes(b'x')
        codes, problems = m._analyse_bespoke_ids([('one', 'taken')], self.MODE, self.tmp)
        self.assertIsNotNone(codes[0])
        self.assertTrue(any('taken.mov' in p for p in problems), problems)

    def test_a_blank_row_cannot_collide_with_the_destination(self):
        # Nothing is typed, so there is no value to clash with anything.
        Path(self.tmp, 'taken.mov').write_bytes(b'x')
        codes, problems = m._analyse_bespoke_ids([('one', '')], self.MODE, self.tmp)
        self.assertEqual(codes, [None])
        self.assertEqual(problems, [])


class TestMovFrameRate(unittest.TestCase):
    """A QuickTime MOV is not a broadcast standard.

    Tying its rate to the seven verified Kahuna standards made 30fps material
    unconvertible: the only 30fps entries there are INTERLACED, so reaching 30
    meant weaving fields into a QuickTime. David hit it within minutes of
    v1.10.1 shipping - a 30fps sequence came out at double speed.
    """

    def test_the_rates_the_sws_list_could_not_offer_progressively(self):
        # These are the ones that caused the bug: present in VIDEO_STANDARDS
        # only as interlaced standards, so unreachable without a field weave.
        self.assertIn('30', m.MOV_FRAME_RATES)
        self.assertIn('29.97', m.MOV_FRAME_RATES)

    def test_no_sws_standard_offers_30_progressive(self):
        """Guard on the reason this bug existed, so it is not reintroduced."""
        progressive = {s: m.FORMAT_VARIANT_FPS.get(m.FORMAT_VARIANTS.get(s, 0))
                       for s in m.VIDEO_STANDARDS if 'i' not in s}
        self.assertNotIn(30.0, progressive.values(),
                         'a progressive 30fps SWS standard now exists - the MOV '
                         'rate control may no longer be needed for that case')

    def test_rates_parse_to_sensible_numbers(self):
        for r in m.MOV_FRAME_RATES:
            with self.subTest(rate=r):
                self.assertAlmostEqual(m.parse_mov_fps(r), float(r), places=3)

    def test_nonsense_falls_back_rather_than_crashing(self):
        default = float(m.DEFAULT_MOV_FPS)
        for bad in ('', '   ', 'abc', None, '0', '-5', '9999'):
            with self.subTest(bad=bad):
                self.assertEqual(m.parse_mov_fps(bad), default)


class TestMovDurationFollowsTheStatedRate(unittest.TestCase):
    """The outcome, not the setting: the file must actually last that long.

    Asserting on the rate we passed in would have passed happily while the
    bug was live, because the rate was never wrong - it was the wrong rate.
    """

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _sequence(self, n, w=64, h=64):
        from PIL import Image
        import numpy as np
        files = []
        for i in range(n):
            a = np.zeros((h, w, 4), dtype=np.uint8)
            a[:, :, 0] = (i * 8) % 256
            a[:, :, 3] = 255
            f = os.path.join(self.tmp, 'f%04d.tga' % i)
            Image.fromarray(a, 'RGBA').save(f, format='TGA')
            files.append(f)
        return files

    def _duration(self, path):
        import subprocess
        ff = m._get_ffmpeg_path('ffprobe')
        out = subprocess.run([ff, '-v', 'error', '-show_entries', 'format=duration',
                              '-of', 'csv=p=0', path], capture_output=True, text=True)
        return float(out.stdout.strip())

    def test_thirty_frames_at_thirty_fps_lasts_one_second(self):
        files = self._sequence(30)
        out = m.convert_tga_seq_to_mov(files, self.tmp, 'thirty', 30.0,
                                       log=lambda *a: None)
        self.assertAlmostEqual(self._duration(out), 1.0, places=1)

    def test_the_same_frames_at_sixty_fps_last_half_a_second(self):
        """The old behaviour, now reachable only by asking for it."""
        files = self._sequence(30)
        out = m.convert_tga_seq_to_mov(files, self.tmp, 'sixty', 60.0,
                                       log=lambda *a: None)
        self.assertAlmostEqual(self._duration(out), 0.5, places=1)


class TestMovRateComesFromItsOwnControl(unittest.TestCase):
    """Structural guard, because the behavioural tests cannot see this.

    The double-speed bug lived in _run_to_tga_seq, inside launch_gui(), which
    no unit test can reach. Tests of convert_tga_seq_to_mov pass happily while
    the GUI hands it the wrong number - verified by reintroducing the bug and
    watching them stay green. This asserts the runner reaches for the MOV rate
    control rather than the SWS Standard dropdown.
    """

    def test_the_tga_runner_uses_the_mov_rate_control(self):
        fns = _nested_functions(_launch_gui_tree())
        self.assertIn('_run_to_tga_seq', fns)
        names = _calls_within(fns['_run_to_tga_seq'])
        self.assertIn('parse_mov_fps', names,
                      '_run_to_tga_seq no longer parses a MOV frame rate - a MOV '
                      'may have gone back to taking its rate from the SWS '
                      'Standard list, which has no progressive 30fps')
        self.assertIn('mov_fps_var', names,
                      '_run_to_tga_seq no longer reads the MOV rate control')

    def test_the_rate_control_is_actually_built(self):
        # A guard on a control that does not exist would assert nothing.
        src = Path(__file__).with_name('machuna.py').read_text(encoding='utf-8')
        self.assertIn('frm_row_movfps', src)
        self.assertIn('mov_fps_var', src)


class TestMovDeinterlacing(unittest.TestCase):
    """A MOV is never WOVEN, but an interlaced source must still be DEINTERLACED.

    Those are two different things and v1.10.2 wrongly dropped both, on the
    reasoning that ProRes carries no field-order flag. True, and irrelevant:
    if the incoming frames already contain fields, a progressive file made
    from them stays combed. Spotted by David.
    """

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _interlaced_sequence(self, n, w=64, h=64):
        from PIL import Image
        import numpy as np
        files = []
        for i in range(n):
            a = np.zeros((h, w, 4), dtype=np.uint8)
            a[0::2, :, 0] = 255          # one field
            a[1::2, :, 1] = 255          # the other
            a[:, :, 3] = 255
            f = os.path.join(self.tmp, 'i%04d.tga' % i)
            Image.fromarray(a, 'RGBA').save(f, format='TGA')
            files.append(f)
        return files

    def _probe(self, path):
        import subprocess
        ff = m._get_ffmpeg_path('ffprobe')
        out = subprocess.run([ff, '-v', 'error', '-show_entries',
                              'stream=nb_frames', '-show_entries', 'format=duration',
                              '-of', 'csv=p=0', path], capture_output=True, text=True)
        parts = out.stdout.split()
        return int(parts[0]), float(parts[1])

    def test_bobbing_doubles_the_frames_and_keeps_the_duration(self):
        files = self._interlaced_sequence(25)
        out = m.convert_tga_seq_to_mov(
            files, self.tmp, 'bob', 25.0,
            vf='yadif=mode=send_field:parity=tff', out_fps=50.0,
            log=lambda *a: None)
        frames, duration = self._probe(out)
        self.assertEqual(frames, 50, 'bob should give one frame per field')
        self.assertAlmostEqual(duration, 1.0, places=1,
                               msg='deinterlacing must not change how long it runs')

    def test_out_fps_defaults_to_the_source_rate(self):
        """Without deinterlacing nothing changes, so the two rates must match."""
        files = self._interlaced_sequence(25)
        out = m.convert_tga_seq_to_mov(files, self.tmp, 'plain', 25.0,
                                       log=lambda *a: None)
        frames, duration = self._probe(out)
        self.assertEqual(frames, 25)
        self.assertAlmostEqual(duration, 1.0, places=1)


class TestMovRunnerStillDeinterlaces(unittest.TestCase):
    """Structural guard: the behavioural tests above cannot see the GUI.

    v1.10.2 removed the deinterlace path from _run_to_tga_seq's MOV branch
    while every test stayed green, because that code lives in launch_gui().
    """

    def test_the_mov_branch_reads_the_interlaced_tickbox(self):
        fns = _nested_functions(_launch_gui_tree())
        names = _calls_within(fns['_run_to_tga_seq'])
        self.assertIn('src_interlaced', names,
                      'the MOV branch no longer consults the interlaced tickbox - '
                      'an interlaced TGA sequence would come out combed')
        # mov_vf / mov_out exist only to carry the deinterlace filter and the
        # doubled output rate. (Keyword-argument names are not Name nodes, so
        # asserting on 'out_fps' itself would silently pass regardless.)
        self.assertIn('mov_vf', names,
                      'the MOV branch no longer builds a deinterlace filter')
        self.assertIn('mov_out', names,
                      'the MOV branch no longer computes a doubled output rate, '
                      'so bobbed frames would be thrown away again')


class TestKeylessSourceGetsNoKeyPlane(unittest.TestCase):
    """A source with no alpha produces an SWS with no key plane.

    MacHuna used to generate a flat plane here, copying K-Watch. Confirmed on a
    live Kahuna on 2026-09-18: that plane loads as a black key and keys out to
    nothing, so it was never usable - it only doubled the file size. This is
    MacHuna's first deliberate divergence from K-Watch, made on evidence.
    """

    def test_generate_white_key_stays_deleted(self):
        src = Path(__file__).with_name('machuna.py').read_text(encoding='utf-8')
        self.assertNotIn('_generate_white_key', src,
                         'the flat key plane is back - it loads as a black key '
                         'on a Kahuna and keys out to nothing')

    def test_no_flat_key_pattern_anywhere_in_the_writer(self):
        # The v210 bytes that produced Y=64. Documented in DEVELOPMENT_NOTES as
        # reference; must not reappear as something the app writes.
        src = Path(__file__).with_name('machuna.py').read_text(encoding='utf-8')
        self.assertNotIn('0x20, 0x01, 0x02, 0x00, 0x04, 0x08, 0x00, 0x40', src)


class TestKeylessConversionOutcome(unittest.TestCase):
    """The observable result, not the code: header says no key, file is half."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _keyless_clip(self):
        """A small progressive clip with no alpha channel at all."""
        import subprocess
        out = os.path.join(self.tmp, 'nokey.mov')
        ff = m._get_ffmpeg_path('ffmpeg')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=50:duration=0.2',
                        '-c:v', 'prores_ks', '-profile:v', '3',
                        '-pix_fmt', 'yuv422p10le', out], check=True)
        return out

    def test_a_keyless_source_writes_no_key_plane_either_way(self):
        src = self._keyless_clip()
        self.assertFalse(m.get_video_info(src)['has_alpha'], 'test source must have no alpha')
        sizes = {}
        for ignore in (False, True):
            d = os.path.join(self.tmp, 'ig' if ignore else 'keep')
            os.makedirs(d, exist_ok=True)
            m.convert_clip(src, 1, d, video_standard='1080p50', ignore_alpha=ignore,
                           include_audio=False, split_fat32=False, log=lambda *a: None)
            p = os.path.join(d, '1.SWS')
            h = m.HulaSWSHeader(p)
            with self.subTest(ignore_alpha=ignore):
                self.assertFalse(h.has_key,
                                 'a source with no alpha must not produce a key plane')
            sizes[ignore] = os.path.getsize(p)
        self.assertEqual(sizes[False], sizes[True],
                         'the tickbox must make no difference when there is no alpha')


class TestExact5994(unittest.TestCase):
    """59.94 is what American broadcasters use, so it must be the exact
    60000/1001 wherever a rate is written into a file or handed to ffmpeg -
    never the rounded 59.94, which an NLE reads as a non-standard rate."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _rate(self, path):
        import subprocess
        out = subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                              '-show_entries', 'stream=r_frame_rate', '-of', 'csv=p=0', path],
                             capture_output=True, text=True)
        return out.stdout.strip()

    def _sws(self, std, rate):
        import subprocess
        src = os.path.join(self.tmp, f'src_{std}.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', f'testsrc=size=192x108:rate={rate}', '-frames:v', '6',
                        '-c:v', 'prores_ks', src], check=True)
        d = os.path.join(self.tmp, std)
        os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard=std, include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        return os.path.join(d, '1.SWS')

    def _mov_from(self, src, tag):
        import glob
        d = os.path.join(self.tmp, 'mov_' + tag)
        os.makedirs(d)
        m._hula_run_batch([src], d, m.HULA_TARGET_QUICKTIME_MOV, standard='1080p25',
                          clip_name='TEST', include_audio=False, log=lambda *a: None)
        movs = glob.glob(os.path.join(d, '**', '*.mov'), recursive=True)
        self.assertEqual(len(movs), 1, 'one MOV expected')
        return movs[0]

    def test_a_5994p_sws_becomes_an_exact_5994_mov(self):
        sws = self._sws('1080p5994', '60000/1001')
        self.assertEqual(self._rate(self._mov_from(sws, 'p')), '60000/1001')

    def test_an_i5994_sws_becomes_an_exact_2997_mov(self):
        sws = self._sws('1080i5994', '60000/1001')
        self.assertEqual(self._rate(self._mov_from(sws, 'i')), '30000/1001')

    def test_a_tga_sequence_at_5994_becomes_an_exact_5994_mov(self):
        from PIL import Image
        import numpy as np
        files = []
        for i in range(6):
            f = os.path.join(self.tmp, 'f%04d.tga' % i)
            Image.fromarray(np.full((32, 32, 4), 255, np.uint8), 'RGBA').save(f, format='TGA')
            files.append(f)
        out = m.convert_tga_seq_to_mov(files, self.tmp, 'ntsc', 59.94, log=lambda *a: None)
        self.assertEqual(self._rate(out), '60000/1001')

    def test_deinterlacing_to_5994_resamples_to_the_exact_rate(self):
        vf = m._i_to_p_filter(25.0, '1080p5994')
        self.assertIn('fps=60000/1001', vf)

    def test_a_5994_clip_keeps_801_samples_a_frame_from_sample_zero(self):
        """Audio is decoded at a true 48 kHz and only padded at the end, so the
        1601.6 / 800.8 rounding never drifts the sound against the picture."""
        import subprocess, numpy as np
        src = os.path.join(self.tmp, 'a5994.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error',
                        '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=60000/1001',
                        '-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=48000',
                        '-frames:v', '60', '-t', str(60 / (60000 / 1001)),
                        '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', src], check=True)
        ref = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', src, '-f', 's16le',
                              '-ac', '1', '-'], capture_output=True, check=True).stdout
        ref = np.frombuffer(ref, '<i2')
        d = os.path.join(self.tmp, 'a')
        os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard='1080p5994', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        sws = os.path.join(d, '1.SWS')
        h = m.HulaSWSHeader(sws)
        self.assertEqual(h.frame_count, 60)
        a = _sws_audio(sws)
        # Since 2026-10-11 an SWS keeps its sound's own length (Kahuna Manager), not frames x samples-per-frame.
        n = len(ref)
        self.assertEqual(_sws_sound(sws)[0], n)
        self.assertTrue(np.array_equal(a[:n, 0], ref))
        self.assertEqual(int(np.abs(a[n:]).max(initial=0)), 0)


class TestSonyNamesAreExactlyFour(unittest.TestCase):
    """Decision M (David, 2026-10-08): a Sony clip name is exactly four
    letters or digits. A shorter one used to be padded with spaces in the
    frame names ('AB  0000.tga') under a folder called 'AB'; a longer one
    was cut short without a word."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        import subprocess
        self.mov = os.path.join(self.tmp, 'src.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=50', '-frames:v', '4',
                        '-c:v', 'prores_ks', self.mov], check=True)
        d = os.path.join(self.tmp, 'sws'); os.makedirs(d)
        m.convert_clip(self.mov, 1, d, video_standard='1080p50', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        self.sws = os.path.join(d, '1.SWS')
        self.eif = m.convert_clip_to_eif(self.mov, d, log=lambda *a: None, out_name='0001')

    def test_the_rule(self):
        self.assertEqual(m.sony_clip_name('wipe'), 'WIPE')
        self.assertEqual(m.sony_clip_name(' AB12 '), 'AB12')
        for bad in ('', 'AB', 'ABC', 'ABCDE', 'AB D', 'AB-1', 'ÉCLA', None):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                m.sony_clip_name(bad)
        self.assertIsNone(m.normalise_bespoke_value('ÉCLA', m.BESPOKE_MODE_SONY))

    def _run(self, src, name, std='1080p50'):
        out = os.path.join(self.tmp, 'out_' + Path(src).suffix[1:] + std + (name or '_'))
        logs = []
        m._hula_run_batch([src], out, m.HULA_TARGET_SONY_TGA, standard=std,
                          clip_name=name, log=lambda *a: logs.append(' '.join(map(str, a))))
        return out, logs

    def test_every_route_refuses_a_short_or_long_name_and_writes_nothing(self):
        for src in (self.sws, self.eif, self.mov):
            for std in ('1080p50', '1080i50'):
                for name in ('AB', 'ABCDE'):
                    with self.subTest(src=Path(src).suffix, std=std, name=name):
                        out, logs = self._run(src, name, std)
                        self.assertEqual(os.listdir(out), [], 'something was written')
                        self.assertTrue(any('4' in l and 'name' in l.lower() for l in logs), logs)

    def test_every_route_names_folder_and_frames_from_a_good_name(self):
        for src in (self.sws, self.eif, self.mov):
            for std in ('1080p50', '1080i50'):
                with self.subTest(src=Path(src).suffix, std=std):
                    out, _ = self._run(src, 'wipe', std)
                    self.assertEqual(os.listdir(out), ['WIPE'])
                    frames = sorted(os.listdir(os.path.join(out, 'WIPE')))
                    self.assertTrue(frames)
                    self.assertTrue(all(len(f) == 12 and f.startswith('WIPE') for f in frames), frames)

    def test_a_short_shared_name_does_not_stop_a_kframe_tga_job(self):
        for src in (self.sws, self.eif, self.mov):
            with self.subTest(src=Path(src).suffix):
                out = os.path.join(self.tmp, 'kf_' + Path(src).suffix[1:])
                m._hula_run_batch([src], out, m.HULA_TARGET_KFRAME_TGA, standard='1080i50',
                                  clip_name='AB', log=lambda *a: None)
                self.assertEqual(len(os.listdir(out)), 1)


class TestMovToTgaIsFullSizeRgba(unittest.TestCase):
    """Decision I (David, 2026-10-08): K-Frame and Sony TGA from a MOV are
    1920x1080 32-bit RGBA, as they are from SWS and EIF. They kept the
    source size, were 24-bit when the source had no alpha, and untagged HD
    was decoded as SD colour."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ff = m._get_ffmpeg_path('ffmpeg')

    def _mov(self, name, args):
        import subprocess
        out = os.path.join(self.tmp, name + '.mov')
        subprocess.run([self.ff, '-y', '-v', 'error'] + args + [out], check=True)
        return out

    def _frames(self, mov, target, std, name='WIPE'):
        out = os.path.join(self.tmp, 'o_' + Path(mov).stem + target + std)
        m._hula_run_batch([mov], out, target, standard=std, clip_name=name, log=lambda *a: None)
        (folder,) = os.listdir(out)
        return [os.path.join(out, folder, f) for f in sorted(os.listdir(os.path.join(out, folder)))]

    def _read(self, path):
        """Read with our own code: the TGA header says the pixel depth."""
        from PIL import Image
        import numpy as np
        raw = Path(path).read_bytes()
        return raw[16], np.asarray(Image.open(path))

    def test_a_small_clip_without_alpha_becomes_full_size_32_bit(self):
        mov = self._mov('small', ['-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=50',
                                  '-frames:v', '4', '-c:v', 'prores_ks'])
        for target in (m.HULA_TARGET_KFRAME_TGA, m.HULA_TARGET_SONY_TGA):
            for std in ('1080p50', '1080i50'):
                with self.subTest(target=target, std=std):
                    frames = self._frames(mov, target, std)
                    self.assertEqual(len(frames), 4 if std == '1080p50' else 2)
                    for f in frames:
                        depth, a = self._read(f)
                        self.assertEqual(depth, 32, f'{Path(f).name} is {depth}-bit')
                        self.assertEqual(a.shape, (1080, 1920, 4))
                        self.assertEqual(int(a[:, :, 3].min()), 255, 'a keyless clip is opaque')

    def test_a_small_keyed_clip_keeps_its_key_scaled(self):
        mov = self._mov('keyed', ['-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=50', '-frames:v', '2',
                                  '-vf', "format=yuva444p12le,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(X,96),4095,0)'",
                                  '-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le'])
        _, a = self._read(self._frames(mov, m.HULA_TARGET_KFRAME_TGA, '1080p50')[0])
        self.assertEqual(a.shape, (1080, 1920, 4))
        self.assertEqual(int(a[540, 400, 3]), 255)
        self.assertEqual(int(a[540, 1500, 3]), 0)

    def test_interlaced_material_going_through_is_scaled_a_field_at_a_time(self):
        mov = self._mov('sd25i', ['-t', '0.12', '-f', 'lavfi', '-i', 'color=c=black:size=720x576:rate=25',
                                  '-vf', "geq=lum='if(mod(Y,2),200,40)':cb=128:cr=128,setfield=tff",
                                  '-flags', '+ilme+ildct', '-c:v', 'prores_ks'])
        _, a = self._read(self._frames(mov, m.HULA_TARGET_KFRAME_TGA, '1080i50')[0])
        self.assertEqual(a.shape, (1080, 1920, 4))
        col = a[100:120, 960, 0].astype(int)
        self.assertGreater(abs(col[0] - col[1]), 100, f'fields blended: {col[:6]}')

    def test_untagged_hd_is_decoded_as_bt709(self):
        import numpy as np, subprocess, json
        mov = self._mov('hd', ['-t', '0.08', '-f', 'lavfi', '-i', 'color=c=black:size=1920x1080:rate=25',
                               '-vf', "format=yuv444p10le,geq=lum='300':cb='300':cr='760'",
                               '-c:v', 'prores_ks', '-profile:v', '3'])
        cs = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                        'stream=color_space', '-of', 'json', mov],
                                       capture_output=True, text=True).stdout)['streams'][0].get('color_space', 'unknown')
        self.assertIn(cs, ('unknown', None), 'test source must be untagged')
        y, pb, pr = (300 - 64) / 876, (300 - 512) / 896, (760 - 512) / 896
        want = np.clip([y + 1.5748 * pr, y - 0.1873 * pb - 0.4681 * pr, y + 1.8556 * pb], 0, 1) * 255
        _, a = self._read(self._frames(mov, m.HULA_TARGET_KFRAME_TGA, '1080p25')[0])
        got = a[540, 960, :3].astype(float)
        self.assertLessEqual(float(np.abs(got - want).max()), 3, f'got {got}, BT.709 says {want.round(1)}')


class TestOneFrameRule(unittest.TestCase):
    """Decision H (David, 2026-10-08): one frame-selection rule everywhere.
    Output frame k shows source frame floor(k x source rate / output rate),
    so the first frame is always shown, and there are round(source frames x
    output rate / source rate) of them, halves rounded up. NTSC rates are the
    exact 30000/1001 and 60000/1001. ffmpeg's fps filter, used on the clip
    routes, rounds to the nearest frame instead, which differs at 59.94 <-> 50
    and 29.97 <-> 25 - the American case."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def _rule(n, src, dst):
        from fractions import Fraction as F
        import math
        ex = lambda r: F(60000, 1001) if abs(r - 59.94) < .01 else F(30000, 1001) if abs(r - 29.97) < .01 else F(r)
        s, d = ex(src), ex(dst)
        count = max(1, math.floor(n * d / s + F(1, 2)))
        return [min(math.floor(k * s / d), n - 1) for k in range(count)]

    def _mov(self, rate, n, extra=()):
        import subprocess
        out = os.path.join(self.tmp, f'num_{rate.replace("/", "_")}_{n}.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        f"color=c=black:size=192x108:rate={rate}",
                        '-vf', "geq=lum='16+8*N':cb=128:cr=128", *extra,
                        '-frames:v', str(n), '-c:v', 'prores_ks', out], check=True)
        return out

    @staticmethod
    def _num(y10):
        return int(round((float(y10) / 4 - 16) / 8))

    def _sws_numbers(self, sws):
        h = m.HulaSWSHeader(sws)
        data = Path(sws).read_bytes()
        out = []
        for k in range(h.frame_count):
            off = h.data_offset + k * h.plane_size
            yuv = m._v210_plane_to_yuv(data[off:off + h.plane_size], h.width, h.height, 1)[0]
            out.append(self._num(yuv[h.height // 2, h.width // 2, 0]))
        return out

    def _eif_numbers(self, eif):
        import numpy as np
        h = m.EIFHeader(eif)
        out = []
        with open(eif, 'rb') as f:
            for k in range(h.frame_count):
                f.seek(h.video_start + k * 3 * m._EIF_UNIT_BYTES + m._EIF_UNIT_BYTES)
                w = np.frombuffer(f.read(m._EIF_UNIT_BYTES), dtype='<u4').reshape(360, 1920)
                out.append(self._num((w[180, 960] >> 10) & 0x3FF))
        return out

    def _clip_sws(self, src, std, tag):
        d = os.path.join(self.tmp, tag); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard=std, include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        return os.path.join(d, '1.SWS')

    def test_clip_to_sws(self):
        for rate, src_fps, n, std, dst_fps in (('60000/1001', 59.94, 12, '1080p50', 50),
                                               ('50', 50, 12, '1080p5994', 59.94),
                                               ('30000/1001', 29.97, 13, '1080p25', 25),
                                               ('25', 25, 7, '1080p5994', 59.94),
                                               ('50', 50, 5, '1080p25', 25)):
            with self.subTest(rate=rate, std=std, n=n):
                sws = self._clip_sws(self._mov(rate, n), std, f'c_{std}_{n}_{rate.replace("/", "_")}')
                self.assertEqual(self._sws_numbers(sws), self._rule(n, src_fps, dst_fps))

    def test_clip_to_eif(self):
        for rate, src_fps, n, dst_fps in (('60000/1001', 59.94, 12, 50), ('30000/1001', 29.97, 13, 25),
                                          ('60', 60, 7, 50), ('24', 24, 9, 25)):
            with self.subTest(rate=rate, n=n):
                d = os.path.join(self.tmp, f'e_{n}_{rate.replace("/", "_")}'); os.makedirs(d)
                eif = m.convert_clip_to_eif(self._mov(rate, n), d, log=lambda *a: None, out_name='0001')
                self.assertEqual(self._eif_numbers(eif), self._rule(n, src_fps, dst_fps))

    def test_sws_to_sws_and_sws_to_eif(self):
        sws = self._clip_sws(self._mov('60000/1001', 12), '1080p5994', 'src5994')
        d = os.path.join(self.tmp, 's2s'); os.makedirs(d)
        out = m.convert_sws_to_sws(sws, 2, d, '1080p50', split_fat32=False, log=lambda *a: None)
        self.assertEqual(self._sws_numbers(out), self._rule(12, 59.94, 50))
        eif = m.convert_sws_to_eif(sws, d, log=lambda *a: None, out_name='0002')
        self.assertEqual(self._eif_numbers(eif), self._rule(12, 59.94, 50))

    def test_eif_to_sws(self):
        d = os.path.join(self.tmp, 'e2s'); os.makedirs(d)
        eif = m.convert_clip_to_eif(self._mov('50', 5), d, log=lambda *a: None, out_name='0005')
        for std, dst in (('1080p5994', 59.94), ('1080p25', 25)):
            with self.subTest(std=std):
                out = m.convert_eif_to_sws(eif, 3, d, video_standard=std, split_fat32=False,
                                           log=lambda *a: None)
                self.assertEqual(self._sws_numbers(out), self._rule(5, 50, dst))

    def test_the_rule_is_exact_over_long_ntsc_clips(self):
        """Rounded 59.94 picks a different frame from about frame 5994 on."""
        for n, src, dst in ((7000, 50, 59.94), (7000, 59.94, 50), (4000, 25, 29.97), (4000, 29.97, 25)):
            with self.subTest(src=src, dst=dst):
                self.assertEqual(m._pick_frames(n, src, dst), self._rule(n, src, dst))

    def test_an_interlaced_clip_at_another_rate_cannot_become_an_eif(self):
        """As SWS to EIF already refuses (decision A): 29.97i has no EIF form."""
        src = self._mov('30000/1001', 4, ('-flags', '+ilme+ildct'))
        import subprocess
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-i', src, '-vf', 'setfield=tff',
                        '-flags', '+ilme+ildct', '-c:v', 'prores_ks', src + '.i.mov'], check=True)
        self.assertTrue(m.get_video_info(src + '.i.mov')['is_interlaced'])
        d = os.path.join(self.tmp, 'i2997'); os.makedirs(d)
        with self.assertRaises(ValueError):
            m.convert_clip_to_eif(src + '.i.mov', d, log=lambda *a: None, out_name='0001')
        self.assertEqual(os.listdir(d), [])


class TestSwsToSwsStaysTenBit(unittest.TestCase):
    """Decision K (David, 2026-10-08): SWS to SWS stays 10-bit. It went
    through 8-bit TGAs, so even a passthrough lost precision and moved colour
    through an RGB round trip. Passthrough, frame picking and weaving are now
    copies of the source's own bytes; deinterlacing reads the 10-bit planes."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            raise unittest.SkipTest('ffmpeg not available')
        import subprocess
        cls.tmp = tempfile.mkdtemp()
        ff = m._get_ffmpeg_path('ffmpeg')

        def sws(name, std, moving=True, key=False):
            # The still one has no detail down the picture: yadif fills a
            # missing line from the lines around it where they differ sharply,
            # which is deinterlacing, not lost precision.
            n = "+Y+37*N" if moving else ""
            fmt, prof, a = (('yuva444p10le', '4444', ":a='if(lt(X,900),1023,0)'") if key
                            else ('yuv422p10le', '3', ''))
            src = os.path.join(cls.tmp, name + '.mov')
            subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:size=1920x1080:rate=50',
                            '-vf', f"format={fmt},geq=lum='64+mod(X*3{n},876)':cb='64+mod(X*5,896)':"
                                   f"cr='64+mod(X*7+{'Y*7' if moving else '0'},896)'{a}",
                            '-frames:v', '6', '-c:v', 'prores_ks', '-profile:v', prof,
                            '-pix_fmt', fmt.replace('444', '444') if key else 'yuv422p10le', src], check=True)
            d = os.path.join(cls.tmp, name); os.makedirs(d)
            m.convert_clip(src, 1, d, video_standard=std, include_audio=False, split_fat32=False,
                           log=lambda *a: None)
            return os.path.join(d, '1.SWS')
        cls.p50 = sws('p50', '1080p50', key=True)
        cls.i50 = sws('i50', '1080i50')
        cls.i50_static = sws('i50s', '1080i50', moving=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    @staticmethod
    def _planes(sws):
        h = m.HulaSWSHeader(sws)
        b = Path(sws).read_bytes()
        fill = [b[h.data_offset + k * h.plane_size:h.data_offset + (k + 1) * h.plane_size]
                for k in range(h.frame_count)]
        key = []
        if h.has_key:
            ko = h.data_offset + h.plane_size * h.frame_count
            key = [b[ko + k * h.plane_size:ko + (k + 1) * h.plane_size] for k in range(h.frame_count)]
        return h, fill, key

    def _convert(self, src, std, tag):
        d = os.path.join(self.tmp, tag); os.makedirs(d, exist_ok=True)
        return m.convert_sws_to_sws(src, 5, d, std, split_fat32=False, log=lambda *a: None)

    def test_a_passthrough_is_byte_exact(self):
        for src, std, tag in ((self.p50, '1080p50', 'pp'), (self.i50, '1080i50', 'ii')):
            with self.subTest(std=std):
                _, sf, sk = self._planes(src)
                h, of, ok = self._planes(self._convert(src, std, tag))
                self.assertEqual(h.standard.replace('/', '').replace('.', ''), std)
                self.assertTrue(of == sf, 'fill changed')
                self.assertTrue(ok == sk, 'key changed')

    def test_picking_frames_is_byte_exact(self):
        _, sf, sk = self._planes(self.p50)
        h, of, ok = self._planes(self._convert(self.p50, '1080p25', 'p25'))
        self.assertEqual(h.frame_count, 3)
        self.assertTrue(of == [sf[0], sf[2], sf[4]])
        self.assertTrue(ok == [sk[0], sk[2], sk[4]])

    def test_weaving_copies_the_source_lines(self):
        _, sf, sk = self._planes(self.p50)
        h, of, ok = self._planes(self._convert(self.p50, '1080i50', 'weave'))
        self.assertEqual(h.frame_count, 3)
        stride = h.plane_size // 1080
        lines = lambda plane: [plane[r * stride:(r + 1) * stride] for r in range(1080)]
        for k in range(3):
            for out, src in ((of, sf), (ok, sk)):
                got, a, b = lines(out[k]), lines(src[2 * k]), lines(src[2 * k + 1])
                with self.subTest(frame=k):
                    self.assertTrue(got[0::2] == a[0::2], 'top field is not frame 2k')
                    self.assertTrue(got[1::2] == b[1::2], 'bottom field is not frame 2k+1')

    def test_deinterlacing_keeps_ten_bit_values(self):
        """A still picture with no vertical detail comes back from yadif
        exactly as it went in; through 8-bit RGB it moved by many steps."""
        import numpy as np
        h0, sf, _ = self._planes(self.i50_static)
        h, of, _ = self._planes(self._convert(self.i50_static, '1080p50', 'deint'))
        self.assertEqual(h.frame_count, 2 * h0.frame_count)
        ref = m._v210_plane_to_yuv(sf[0], 1920, 1080, 1)[0].astype(int)
        for k in (0, 1, h.frame_count - 1):
            got = m._v210_plane_to_yuv(of[k], 1920, 1080, 1)[0].astype(int)
            with self.subTest(frame=k):
                self.assertLessEqual(int(np.abs(got - ref)[4:-4].max()), 1)

    def _sd_sws(self, std, interlaced_lines, key):
        """A 720x576 SWS built by hand - MacHuna only writes 1080, but an
        older file may not be. interlaced_lines: alternate light and dark
        lines, so a blend of the fields shows."""
        import subprocess
        lum = "if(mod(Y,2),800,100)" if interlaced_lines else "64+X"
        raw = os.path.join(self.tmp, f'sd_{std}.v210')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=c=black:size=720x576:rate=25', '-vf',
                        f"format=yuv422p10le,geq=lum='{lum}':cb=512:cr=512", '-frames:v', '4',
                        '-f', 'rawvideo', '-c:v', 'v210', raw], check=True)
        m._byteswap_v210(raw)
        key_raw = None
        if key:
            key_raw = raw + '.key'
            shutil.copyfile(raw, key_raw)
        plane = m._v210_plane_size(720, 576)
        self.assertEqual(os.path.getsize(raw), 4 * plane)
        hdr = m.build_sws_header(source_filename='sd.mov', clip_name='SD', width=720, height=576,
                                 frame_count=4, plane_size=plane, video_standard=std,
                                 is_still=False, fps=m.FORMAT_VARIANT_FPS[m.FORMAT_VARIANTS[std]],
                                 has_audio=False, has_key=key)
        d = os.path.join(self.tmp, 'sd_' + std); os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, '1.SWS')
        m.write_sws(dest, raw, key_raw, hdr, False, frame_count=4, log=lambda *a: None)
        h = m.HulaSWSHeader(dest)
        self.assertEqual((h.width, h.height, h.frame_count), (720, 576, 4))
        return dest

    def test_a_smaller_interlaced_sws_is_scaled_a_field_at_a_time(self):
        src = self._sd_sws('1080i50', True, key=True)
        h, of, ok = self._planes(self._convert(src, '1080i50', 'sd_ii'))
        self.assertEqual((h.width, h.height, h.frame_count, h.has_key), (1920, 1080, 4, True))
        y = m._v210_plane_to_yuv(of[0], 1920, 1080, 1)[0][:, 960, 0].astype(int)
        self.assertGreater(abs(y[500] - y[501]), 500, f'fields blended: {y[498:504]}')

    def test_a_smaller_interlaced_sws_deinterlaced_and_scaled(self):
        src = self._sd_sws('1080i50', True, key=False)
        h, of, ok = self._planes(self._convert(src, '1080p50', 'sd_ip'))
        self.assertEqual((h.width, h.height, h.frame_count, h.has_key), (1920, 1080, 8, False))

    def test_a_smaller_progressive_sws_keeps_ten_bit_steps(self):
        import numpy as np
        src = self._sd_sws('1080p25', False, key=True)
        h, of, ok = self._planes(self._convert(src, '1080p25', 'sd_pp'))
        self.assertEqual((h.width, h.height, h.frame_count, h.has_key), (1920, 1080, 4, True))
        y = m._v210_plane_to_yuv(of[0], 1920, 1080, 1)[0][540, :, 0]
        self.assertTrue(np.any(np.round(y).astype(int) % 4 != 0), 'only 8-bit steps survived')


class TestThirdReviewFixes(unittest.TestCase):
    """Third independent review (2026-10-08) of decisions H-M."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_failed_audio_rename_never_leaves_a_new_picture_with_old_sound(self):
        import subprocess, numpy as np
        from unittest import mock
        src = os.path.join(self.tmp, 'a.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=192x108:rate=25', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
                        '-frames:v', '3', '-t', '0.12', '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', src], check=True)
        d = os.path.join(self.tmp, 'o'); os.makedirs(d)
        Path(d, '0001.eif').write_bytes(b'previous picture')
        m.write_eaf(os.path.join(d, '0001.eaf'), np.full((1920, 2), 77, dtype=np.int64), 1, 25.0)
        old_eaf = Path(d, '0001.eaf').read_bytes()
        real = os.replace
        def fail_on_eaf(a, b):
            if str(b).endswith('.eaf'):
                raise OSError('simulated')
            return real(a, b)
        with mock.patch.object(m.os, 'replace', side_effect=fail_on_eaf):
            with self.assertRaises(OSError):
                m.convert_clip_to_eif(src, d, log=lambda *a: None, out_name='0001')
        eif = Path(d, '0001.eif')
        if Path(d, '0001.eaf').read_bytes() == old_eaf:
            self.assertTrue(not eif.exists() or eif.read_bytes() == b'previous picture',
                            'a new picture was left beside the old sound')
        self.assertEqual([f for f in os.listdir(d) if f.startswith('.')], [])

    def test_an_sws_whose_plane_size_is_not_the_v210_size_is_refused(self):
        import numpy as np
        w, h, n = 1280, 720, 4
        odd = ((w + 5) // 6) * 16 * h          # the pre-v1.6.8 formula
        raw = os.path.join(self.tmp, 'f.v210')
        Path(raw).write_bytes(np.zeros(odd * n, np.uint8).tobytes())
        hdr = m.build_sws_header(source_filename='x.mov', clip_name='X', width=w, height=h,
                                 frame_count=n, plane_size=odd, video_standard='1080p50',
                                 is_still=False, fps=50.0, has_audio=False, has_key=False)
        d = os.path.join(self.tmp, 's'); os.makedirs(d)
        src = os.path.join(d, '1.SWS')
        m.write_sws(src, raw, None, hdr, False, frame_count=n, log=lambda *a: None)
        out = os.path.join(self.tmp, 'out'); os.makedirs(out)
        with self.assertRaises(ValueError):
            m.convert_sws_to_sws(src, 2, out, '1080p50', split_fat32=False, log=lambda *a: None)
        self.assertEqual(os.listdir(out), [])


class TestFiftyNineNinetyFourAndSixtyAreOneFamily(unittest.TestCase):
    """David, 2026-10-08: 59.94 and 60 are one family everywhere, so
    interlaced 59.94 material may go to 1080i60 (and 60 to 1080i59.94) as
    59.94p already weaves into 1080i60. Frames pass through untouched; the
    clip plays 0.1% fast (or slow), and the log says so."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _mov(self, name, rate, interlaced, n=6):
        import subprocess
        out = os.path.join(self.tmp, name + '.mov')
        extra = ['-vf', 'setfield=tff', '-flags', '+ilme+ildct'] if interlaced else []
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        f'testsrc=size=1920x1080:rate={rate}', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
                        '-frames:v', str(n), '-t', '0.25', *extra,
                        '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', out], check=True)
        return out

    def _sws(self, src, std, tag, logs):
        d = os.path.join(self.tmp, tag); os.makedirs(d)
        m.convert_clip(src, 1, d, video_standard=std, include_audio=True, split_fat32=False,
                       log=lambda *a: logs.append(' '.join(map(str, a))))
        return os.path.join(d, '1.SWS')

    @staticmethod
    def _planes(sws):
        h = m.HulaSWSHeader(sws)
        b = Path(sws).read_bytes()
        return h, b[h.data_offset:h.data_offset + h.plane_size * h.frame_count]

    def test_a_2997i_clip_goes_to_1080i60_frame_for_frame(self):
        logs = []
        sws = self._sws(self._mov('i2997', '30000/1001', True), '1080i60', 'c', logs)
        h = m.HulaSWSHeader(sws)
        self.assertEqual((h.frame_count, h.fps), (6, 30.0))
        # Since 2026-10-11 an SWS keeps its sound's own length (Kahuna Manager), not frames x samples-per-frame.
        self.assertEqual(_sws_sound(sws)[0], _source_samples(self.tmp + '/i2997.mov'))
        self.assertTrue(any('0.1% fast' in l for l in logs), logs)

    def test_interlaced_sws_crosses_between_5994_and_60_untouched(self):
        for src_std, rate, out_std, word in (('1080i5994', '30000/1001', '1080i60', 'fast'),
                                             ('1080i60', '30', '1080i5994', 'slow')):
            with self.subTest(src=src_std, out=out_std):
                logs = []
                src = self._sws(self._mov('s' + src_std, rate, True), src_std, 'src' + src_std, [])
                d = os.path.join(self.tmp, 'o' + out_std); os.makedirs(d)
                out = m.convert_sws_to_sws(src, 2, d, out_std, split_fat32=False,
                                           log=lambda *a: logs.append(' '.join(map(str, a))))
                hs, ps = self._planes(src)
                ho, po = self._planes(out)
                self.assertEqual(ho.frame_count, hs.frame_count)
                self.assertTrue(po == ps, 'the frames must pass through untouched')
                # Since 2026-10-11 an SWS keeps its sound's own length (Kahuna Manager), not frames x samples-per-frame.
                self.assertEqual(_sws_sound(out)[0], _sws_sound(src)[0])
                self.assertEqual(_sws_sound(out)[0], _source_samples(f"{self.tmp}/s{src_std}.mov"))
                self.assertTrue(any(f'0.1% {word}' in l for l in logs), logs)

    def test_the_existing_5994p_weave_into_1080i60_now_says_so(self):
        logs = []
        self._sws(self._mov('p5994', '60000/1001', False), '1080i60', 'w', logs)
        self.assertTrue(any('0.1% fast' in l for l in logs), logs)

    def test_other_interlaced_rates_are_still_refused(self):
        with self.assertRaises(ValueError):
            self._sws(self._mov('i25', '25', True), '1080i5994', 'r', [])


class TestKeyPrecisionWithoutColourLabel(unittest.TestCase):
    """Regression test against David's real material (2026-10-08): a keyed
    clip with no colour label takes the key's fallback chain, which since
    v1.12.1 went through 8-bit grey, so partial transparency came out up to
    5 levels off the source alpha (v1.11.0: about 1). Judged against the
    SOURCE's own alpha, not against either engine."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_soft_key_stays_within_a_level_and_a_half_of_the_source(self):
        import subprocess, json, numpy as np
        ff = m._get_ffmpeg_path('ffmpeg')
        src = os.path.join(self.tmp, 'ramp.mov')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:size=1920x1080:rate=25',
                        '-frames:v', '1', '-vf',
                        "format=yuva444p12le,geq=lum='2048':cb='2048':cr='2048':a='X*4095/1919'",
                        '-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le', src], check=True)
        cs = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                        'stream=color_space', '-of', 'json', src],
                                       capture_output=True, text=True).stdout)['streams'][0].get('color_space', 'unknown')
        self.assertIn(cs, ('unknown', None), 'the source must carry no colour label')
        raw = subprocess.run([ff, '-v', 'error', '-i', src, '-f', 'rawvideo', '-pix_fmt', 'yuva444p12le', '-'],
                             capture_output=True, check=True).stdout
        ideal = 64 + np.frombuffer(raw, '<u2').reshape(4, 1080, 1920)[3] / 4095 * 876
        eif = m.convert_clip_to_eif(src, self.tmp, log=lambda *a: None, out_name='0001')
        w = np.fromfile(eif, '<u4', count=1080 * 1920, offset=m._EIF_HDR_SIZE).reshape(1080, 1920)
        key = ((w >> 20) & 0x3FF).astype(float)
        self.assertLessEqual(float(np.abs(key - ideal).max()), 1.5)
        self.assertEqual((int(key.min()), int(key.max())), (64, 940))


KWATCH_2026_10_09 = Path('/Users/davidsteer/Developer/MacHuna-Swift/testmedia/desk/2026-10-09-kahuna')
KNOCKOUT_MOV = KNOCKOUT_WIPE


def _readable(p):
    try:
        with open(p, 'rb') as f:
            f.read(1)
        return True
    except OSError:
        return False


@unittest.skipUnless(_readable(KWATCH_2026_10_09 / 'kwatch' / '951.SWS'), 'K-Watch reference files not on this machine')
class TestSwsAudioIsTheKWatchLayout(unittest.TestCase):
    """2026-10-09: on a live Kahuna, every MacHuna SWS played only its first
    5,760 samples of sound, while K-Watch's own conversions of the same clips
    (951 KNOCKOUT, 952/953 4 s tone probes, made by David's colleague) played in
    full. K-Watch's sound: 8 slots of 4 bytes a sample, each [lead][16-bit
    big-endian][0], left on slot 1 and right on slot 2, and the sample count at
    0x1C0. The lead byte is K-Watch packing debris (it copies a neighbouring
    sample's low byte) and carries nothing; MacHuna writes 0 there. Judged
    against K-Watch's files and the sources, never against the old engine."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def _section(path):
        import numpy as np
        b = Path(path).read_bytes()
        ao = struct.unpack_from('>I', b, 0x1E8)[0] * 32
        return struct.unpack_from('>I', b, 0x1C0)[0], np.frombuffer(b[ao:], np.uint8)

    def _convert(self, src, std='1080p50'):
        m.convert_clip(str(src), 1, self.tmp, video_standard=std, include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        return os.path.join(self.tmp, '1.SWS')

    def _assert_like_kwatch(self, ours, kwatch):
        import numpy as np
        n_ours, a = self._section(ours)
        n_kw, k = self._section(kwatch)
        self.assertEqual(n_ours, n_kw, 'sample count at 0x1C0')
        self.assertEqual(len(a), len(k), 'size of the sound section')
        a, k = a.reshape(-1, 8, 4), k.reshape(-1, 8, 4)
        self.assertTrue(np.array_equal(a[..., 1:], k[..., 1:]), 'every byte but the lead must match K-Watch')
        self.assertEqual(int(a[..., 0].max()), 0, 'MacHuna writes a zero lead byte')

    @unittest.skipUnless(_readable(KNOCKOUT_MOV), 'KNOCKOUT_WIPE.mov not readable here')
    def test_knockout_matches_kwatch(self):
        self._assert_like_kwatch(self._convert(KNOCKOUT_MOV), KWATCH_2026_10_09 / 'kwatch' / '951.SWS')

    def test_a_24_bit_probe_matches_kwatch(self):
        """K-Watch keeps the top 16 bits of 24-bit sound; so does MacHuna."""
        self._assert_like_kwatch(self._convert(KWATCH_2026_10_09 / 'kwatch' / 'PROBE_50p.mov'),
                                 KWATCH_2026_10_09 / 'kwatch' / '952.SWS')

    def _source16(self, path):
        import numpy as np, subprocess
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', str(path), '-f', 's32le',
                              '-ac', '2', '-'], capture_output=True, check=True).stdout
        return (np.frombuffer(raw, '<i4').reshape(-1, 2).astype(np.int64) >> 16)

    def test_reads_kwatch_sws_sound_exactly(self):
        import numpy as np
        for sws, src in (('952.SWS', KWATCH_2026_10_09 / 'kwatch' / 'PROBE_50p.mov'), ('951.SWS', KNOCKOUT_MOV)):
            if not _readable(src):
                continue
            with self.subTest(sws=sws):
                got = np.frombuffer(m.read_sws_stereo16(str(KWATCH_2026_10_09 / 'kwatch' / sws)), '<i2').reshape(-1, 2)
                want = self._source16(src)
                self.assertTrue(np.array_equal(got[:len(want)], want))

    @unittest.skipUnless(_readable(KNOCKOUT_MOV), 'KNOCKOUT_WIPE.mov not readable here')
    def test_still_reads_sws_written_by_older_machuna(self):
        """901 was written by v1.12.3 in the old layout. Files like it are on
        people's drives; the player and the converters must still read them."""
        import numpy as np
        got = np.frombuffer(m.read_sws_stereo16(str(KWATCH_2026_10_09 / 'out' / '901.SWS')), '<i2').reshape(-1, 2)
        want = self._source16(KNOCKOUT_MOV)
        self.assertTrue(np.array_equal(got[:len(want)], want))

    @unittest.skipUnless(_readable(KNOCKOUT_MOV), 'KNOCKOUT_WIPE.mov not readable here')
    def test_kwatch_sws_to_eif_carries_its_sound(self):
        import numpy as np
        eif = m.convert_sws_to_eif(str(KWATCH_2026_10_09 / 'kwatch' / '951.SWS'), self.tmp,
                                   log=lambda *a: None, out_name='0001')
        got = np.frombuffer(m.read_eaf_stereo24(m.eaf_path_for(eif)), '<i4').reshape(-1, 2).astype(np.int64)
        want = self._source16(KNOCKOUT_MOV)
        # .eaf carries 24-bit: the 16-bit sample << 8 (read_eaf_stereo24 returns it << 8 again).
        # 951 is labelled 1080p59.94 (David's colleague's setting), so a 50fps EIF
        # is 71 frames and its sound is trimmed to match: compare what both hold.
        n = min(len(got), len(want))
        self.assertGreater(n, 60000)
        self.assertTrue(np.array_equal(got[:n] >> 16, want[:n]))


class TestPortableAppLayer(unittest.TestCase):
    """The Tk app's few Mac-only calls, made portable for a PC fork without
    changing anything on a Mac (2026-10-10). The engine never used them, and
    MacHuna 2.x's bridge uses none of them. Windows cannot be run here, so the
    PC side is checked by what each helper would ask the system to do."""

    def _capture(self, platform):
        from unittest import mock
        calls = []
        patches = [mock.patch.object(m.sys, 'platform', platform),
                   mock.patch.object(m.subprocess, 'run', side_effect=lambda cmd, **k: calls.append(('run', cmd)))]
        if not hasattr(m.os, 'startfile'):
            patches.append(mock.patch.object(m.os, 'startfile', create=True,
                                             side_effect=lambda p: calls.append(('startfile', p))))
        else:
            patches.append(mock.patch.object(m.os, 'startfile', side_effect=lambda p: calls.append(('startfile', p))))
        return calls, patches

    def _run(self, platform, fn, *args):
        calls, patches = self._capture(platform)
        for p in patches: p.start()
        try:
            fn(*args)
        finally:
            for p in reversed(patches): p.stop()
        return calls

    def test_on_a_mac_nothing_changes(self):
        self.assertEqual(self._run('darwin', m._open_with_system, '/x/y'), [('run', ['open', '/x/y'])])
        self.assertEqual(self._run('darwin', m._reveal_in_file_browser, '/x/y.txt'), [('run', ['open', '-R', '/x/y.txt'])])
        self.assertEqual(m._file_browser_name('darwin'), 'Finder')
        self.assertEqual(m._curl_command('darwin'), '/usr/bin/curl')

    def test_on_windows_the_system_does_it(self):
        self.assertEqual(self._run('win32', m._open_with_system, r'C:\x\y'), [('startfile', r'C:\x\y')])
        self.assertEqual(self._run('win32', m._reveal_in_file_browser, r'C:\x\y.txt'),
                         [('run', ['explorer', r'/select,C:\x\y.txt'])])
        self.assertEqual(m._file_browser_name('win32'), 'File Explorer')

    def test_the_update_check_is_off_away_from_the_mac(self):
        """The manifest describes the MAC app; a PC copy must not be offered it."""
        from unittest import mock
        # The fetch swallows every error, so an exception from the mock would
        # be hidden: record the attempt instead (the first version of this test
        # passed against the unfixed code for exactly that reason).
        attempts = []
        with mock.patch.object(m.sys, 'platform', 'win32'), \
                mock.patch.object(m.subprocess, 'run', side_effect=lambda *a, **k: attempts.append(a)):
            self.assertIsNone(m.fetch_update_manifest())
        self.assertEqual(attempts, [], 'a PC copy must not fetch the Mac manifest')

    def test_a_packaged_pc_build_finds_its_own_ffmpeg_exe(self):
        from unittest import mock
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        Path(d, 'ffmpeg.exe').write_bytes(b'')
        with mock.patch.object(m.sys, 'platform', 'win32'), mock.patch.object(m.sys, 'frozen', True, create=True), \
                mock.patch.object(m.sys, '_MEIPASS', d, create=True):
            self.assertEqual(m._get_ffmpeg_path('ffmpeg'), os.path.join(d, 'ffmpeg.exe'))

    def test_no_bare_mac_open_left_in_the_app(self):
        """Every open goes through the two helpers, or a PC fork has to hunt."""
        import re
        src = Path(m.__file__).read_text(encoding='utf-8')
        body = src.split('def _open_with_system', 1)[0] + src.split('def _reveal_in_file_browser', 1)[1].split('\ndef ', 1)[1]
        self.assertEqual(re.findall(r"\[\s*'open'", body), [])


# A user's own Kahuna Manager SWS and its two sources. Where they are is kept
# beside them, in git-ignored testmedia, so this public repo never names them.
SOUND_REF = Path('/Users/davidsteer/Developer/MacHuna-Swift/testmedia/user-ref/sound-length-ref.json')


def _sound_ref():
    try:
        return {k: Path(v) for k, v in json.loads(SOUND_REF.read_text()).items() if k != 'note'}
    except (OSError, ValueError):
        return {}


def _source_samples(path):
    """How many samples of sound a source file really holds, by ffprobe."""
    import subprocess
    out = subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'error', '-select_streams', 'a:0',
                          '-show_entries', 'stream=duration_ts', '-of', 'csv=p=0', str(path)],
                         capture_output=True, text=True, check=True).stdout
    return int(out.strip())


def _sws_sound(path):
    """(sample count at 0x1C0, bytes in the sound section, decoded (n, 2)
    left/right of the WHOLE section, padding included). Decoded here from the
    K-Watch layout, independently of the engine."""
    import numpy as np
    b = Path(path).read_bytes()
    count = struct.unpack_from('>I', b, 0x1C0)[0]
    ao = struct.unpack_from('>I', b, 0x1E8)[0] * 32
    if not ao:
        return count, 0, None
    s = np.frombuffer(b[ao:], np.uint8)
    blk = s[:len(s) // 32 * 32].reshape(-1, 32).astype(np.int64)
    be = lambda hi, lo: ((blk[:, hi] << 8) | blk[:, lo]) - (((blk[:, hi] << 8) | blk[:, lo]) >= 32768) * 65536
    return count, len(s), np.stack([be(1, 2), be(5, 6)], 1)


class TestSoundForAnyClip(unittest.TestCase):
    """A sound file added to any TGA sequence, clip, SWS or EIF (David,
    2026-10-11, from a user's Kahuna Manager request). Each output follows its
    desk: an SWS keeps the sound's own length, as Kahuna Manager does
    (the user's Kahuna Manager SWS: 1:54 of sound on 0:10 of picture), padded with silence to
    a whole 512 bytes as K-Watch pads it, the header holding the true count. An
    EIF's .eaf is fitted to the picture, as the K-Frame does. A MOV keeps the
    sound's own length."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            raise unittest.SkipTest('ffmpeg not available')
        import numpy as np, subprocess, wave
        from PIL import Image
        cls.tmp = tempfile.mkdtemp()
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        rng = np.random.default_rng(1110)
        tone = lambda n, bits=24: rng.integers(-(1 << (bits - 1)) // 4, (1 << (bits - 1)) // 4, n)

        def wav(name, chans, rate=48000, bits=24):
            path = os.path.join(cls.tmp, name + '.wav')
            a = np.stack(chans, 1).astype(np.int64)
            data = ((a & 0xFFFFFF).astype('<u4').view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
                    if bits == 24 else a.astype('<i2').tobytes())
            with wave.open(path, 'wb') as w:
                w.setnchannels(a.shape[1]); w.setsampwidth(bits // 8)
                w.setframerate(rate); w.writeframes(data)
            return path

        # 48,001 samples: one second and one sample, not a whole 16 samples.
        cls.LL, cls.LR = tone(48001), tone(48001)
        cls.long = wav('long', [cls.LL, cls.LR])
        cls.SL, cls.SR = tone(1000), tone(1000)
        cls.short = wav('short', [cls.SL, cls.SR])
        cls.MONO = tone(9600)
        cls.mono = wav('mono', [cls.MONO])
        cls.w441 = wav('w441', [tone(44100, 16), tone(44100, 16)], rate=44100, bits=16)

        seq = os.path.join(cls.tmp, 'seq'); os.makedirs(seq)
        cls.frames = []
        for i in range(4):
            p = os.path.join(seq, f'REPLAY_{i:04d}.tga')
            Image.new('RGBA', (192, 108), (40 * i, 80, 160, 255)).save(p)
            cls.frames.append(p)

        # A clip with sound of its own, twice as long as its picture.
        cls.CL, cls.CR = tone(12 * 1920), tone(12 * 1920)
        own = wav('own', [cls.CL, cls.CR])
        cls.clip = os.path.join(cls.tmp, 'clip.mov')
        subprocess.run([cls.ff, '-y', '-v', 'error', '-t', '0.24', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=25', '-i', own, '-map', '0:v',
                        '-map', '1:a', '-c:v', 'prores_ks', '-c:a', 'pcm_s24le', cls.clip], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _dir(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        return d

    def _quiet(self, *a):
        pass

    def _tga_sws(self, sound, std='1080p50', number=1):
        d = self._dir()
        return m.convert_tga_sequence(self.frames, number, d, std, split_fat32=False,
                                      log=self._quiet, write_log=False, sound_file=sound)

    def _assert_own_length(self, sws, left24, right24):
        import numpy as np
        count, nbytes, lr = _sws_sound(sws)
        n = len(left24)
        self.assertEqual(count, n, 'the header holds the sound\'s own length')
        self.assertEqual(nbytes, -(-n // 16) * 16 * 32, 'padded to a whole 512 bytes, no more')
        self.assertTrue(np.array_equal(lr[:n, 0], np.asarray(left24) >> 8))
        self.assertTrue(np.array_equal(lr[:n, 1], np.asarray(right24) >> 8))
        self.assertEqual(int(np.abs(lr[n:]).max(initial=0)), 0, 'the padding is silence')
        self.assertEqual(struct.unpack_from('>I', Path(sws).read_bytes()[:512], 0x1CC)[0],
                         os.path.getsize(sws), '0x1CC is the real file size')

    # ── the sound file itself ─────────────────────────────────────────────
    def test_a_sound_file_is_described(self):
        info = m.sound_file_info(self.long)
        self.assertAlmostEqual(info['seconds'], 48001 / 48000, places=4)
        self.assertEqual((info['channels'], info['sample_rate']), (2, 48000))
        self.assertEqual(m.sound_file_info(self.w441)['sample_rate'], 44100)
        self.assertIsNone(m.sound_file_info(self.frames[0]), 'a picture is not a sound file')

    def test_a_file_without_sound_is_refused_and_nothing_written(self):
        d = self._dir()
        with self.assertRaises(ValueError) as cm:
            m.convert_tga_sequence(self.frames, 1, d, '1080p50', split_fat32=False,
                                   log=self._quiet, write_log=False, sound_file=self.frames[0])
        self.assertIn('REPLAY_0000.tga', str(cm.exception))
        self.assertEqual(os.listdir(d), [])

    # ── to SWS: the sound keeps its own length ────────────────────────────
    def test_tga_sequence_to_sws_keeps_a_longer_sound_whole(self):
        sws = self._tga_sws(self.long)
        self.assertEqual(m.HulaSWSHeader(sws).frame_count, 4)
        self._assert_own_length(sws, self.LL, self.LR)

    def test_tga_sequence_to_sws_keeps_a_shorter_sound_as_it_is(self):
        self._assert_own_length(self._tga_sws(self.short), self.SL, self.SR)

    def test_a_mono_sound_goes_to_both_sides(self):
        self._assert_own_length(self._tga_sws(self.mono), self.MONO, self.MONO)

    def test_a_44_1khz_sound_is_resampled_to_48khz(self):
        count, _n, _lr = _sws_sound(self._tga_sws(self.w441))
        self.assertLessEqual(abs(count - 48000), 2)

    def test_a_clip_keeps_its_own_sound_whole(self):
        """The rule is the same for a clip's own sound: this one has 0:00.48 of
        sound on 0:00.24 of picture, and used to be cut to the picture."""
        d = self._dir()
        sws = m.convert_clip(self.clip, 1, d, '1080p25', split_fat32=False, log=self._quiet)
        self._assert_own_length(sws, self.CL, self.CR)

    def test_a_sound_file_replaces_a_clips_own_sound(self):
        d = self._dir()
        sws = m.convert_clip(self.clip, 1, d, '1080p25', split_fat32=False, log=self._quiet,
                             sound_file=self.long)
        self._assert_own_length(sws, self.LL, self.LR)

    def test_a_sound_file_is_used_even_with_include_audio_off(self):
        """Choosing a sound file is the request; the clip's-own-sound switch
        does not cancel it."""
        d = self._dir()
        sws = m.convert_clip(self.clip, 1, d, '1080p25', split_fat32=False, log=self._quiet,
                             include_audio=False, sound_file=self.short)
        self._assert_own_length(sws, self.SL, self.SR)

    def test_sws_to_sws_carries_the_true_length_not_the_padding(self):
        src = self._tga_sws(self.long)
        out = m.convert_sws_to_sws(src, 2, self._dir(), '1080p50', split_fat32=False, log=self._quiet)
        self._assert_own_length(out, self.LL, self.LR)

    def test_sws_to_sws_takes_a_sound_file(self):
        src = self._tga_sws(self.long)
        out = m.convert_sws_to_sws(src, 2, self._dir(), '1080p50', split_fat32=False, log=self._quiet,
                                   sound_file=self.short)
        self._assert_own_length(out, self.SL, self.SR)

    def test_eif_to_sws_takes_a_sound_file(self):
        eif = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'R', 25.0, log=self._quiet, out_name='0001')
        out = m.convert_eif_to_sws(eif, 3, self._dir(), '1080p25', split_fat32=False, log=self._quiet,
                                   sound_file=self.long)
        self._assert_own_length(out, self.LL, self.LR)

    def test_the_player_reader_stops_at_the_true_length(self):
        import numpy as np
        got = np.frombuffer(m.read_sws_stereo16(self._tga_sws(self.long)), '<i2').reshape(-1, 2)
        self.assertEqual(len(got), 48001)

    # ── to EIF: fitted to the picture ─────────────────────────────────────
    def _eaf(self, eif):
        import numpy as np
        return np.frombuffer(m.read_eaf_stereo24(m.eaf_path_for(eif), log=self._quiet),
                             '<i4').reshape(-1, 2).astype(np.int64) >> 8

    def test_tga_sequence_to_eif_cuts_a_longer_sound_to_the_picture(self):
        import numpy as np
        eif = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'R', 25.0, log=self._quiet,
                                       out_name='0001', sound_file=self.long)
        got = self._eaf(eif)
        self.assertEqual(len(got), 4 * 1920)
        self.assertTrue(np.array_equal(got[:, 0], self.LL[:4 * 1920]))
        self.assertEqual(struct.unpack_from('<I', Path(eif).read_bytes()[:0x64], 0x60)[0], 0x07,
                         'the .eif must announce its audio')

    def test_tga_sequence_to_eif_pads_a_shorter_sound(self):
        import numpy as np
        got = self._eaf(m.convert_tga_seq_to_eif(self.frames, self._dir(), 'R', 25.0, log=self._quiet,
                                                 out_name='0001', sound_file=self.short))
        self.assertEqual(len(got), 4 * 1920)
        self.assertTrue(np.array_equal(got[:1000, 1], self.SR))
        self.assertEqual(int(np.abs(got[1000:]).max()), 0)

    def test_clip_and_sws_to_eif_take_a_sound_file(self):
        import numpy as np
        eif = m.convert_clip_to_eif(self.clip, self._dir(), log=self._quiet, out_name='0001',
                                    sound_file=self.long)
        self.assertTrue(np.array_equal(self._eaf(eif)[:, 0], self.LL[:6 * 1920]))
        sws = self._tga_sws(self.short, std='1080p25')
        eif = m.convert_sws_to_eif(sws, self._dir(), log=self._quiet, out_name='0002',
                                   sound_file=self.long)
        self.assertTrue(np.array_equal(self._eaf(eif)[:, 0], self.LL[:4 * 1920]))

    # ── to MOV: the sound keeps its own length ────────────────────────────
    def _mov_sound(self, mov):
        import numpy as np, subprocess
        raw = subprocess.run([self.ff, '-v', 'error', '-i', mov, '-map', '0:a:0', '-f', 's32le', '-'],
                             capture_output=True, check=True).stdout
        return np.frombuffer(raw, '<i4').reshape(-1, 2).astype(np.int64) >> 8

    def test_tga_sequence_to_mov_keeps_the_whole_sound(self):
        import numpy as np
        mov = m.convert_tga_seq_to_mov(self.frames, self._dir(), 'REPLAY', 25.0, log=self._quiet,
                                       sound_file=self.long)
        got = self._mov_sound(mov)
        self.assertEqual(len(got), 48001)
        self.assertTrue(np.array_equal(got[:, 0], self.LL))
        self.assertTrue(np.array_equal(got[:, 1], self.LR))

    def test_sws_and_eif_to_mov_take_a_sound_file(self):
        import numpy as np
        sws = self._tga_sws(self.short, std='1080p25')
        eif = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'R', 25.0, log=self._quiet, out_name='0001')
        for src in (sws, eif):
            with self.subTest(src=Path(src).suffix):
                d = self._dir()
                m._hula_run_batch([src], d, m.HULA_TARGET_QUICKTIME_MOV, standard='1080p25',
                                  sound_files=[self.long], log=self._quiet)
                movs = [n for n in os.listdir(d) if n.endswith('.mov')]
                self.assertEqual(len(movs), 1)
                got = self._mov_sound(os.path.join(d, movs[0]))
                self.assertEqual(len(got), 48001)
                self.assertTrue(np.array_equal(got[:, 0], self.LL))


@unittest.skipUnless(_sound_ref() and _readable(_sound_ref()['sws']), "the user's Kahuna Manager files are not on this machine")
class TestKahunaManagerSound(unittest.TestCase):
    """The user's own Kahuna Manager output (2026-10-11): 250 interlaced TGAs
    and a 1:54 WAV became an SWS that plays on his Kahuna. MacHuna
    given the same two inputs must write the same sound, the same sample count
    and a file of the same size."""

    def test_the_sound_is_rebuilt_exactly_from_the_tgas_and_the_wav(self):
        import numpy as np
        ref = _sound_ref()
        frames = sorted(str(p) for p in ref['frames'].glob('*.tga'))
        self.assertEqual(len(frames), 250)
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        ours = m.convert_tga_sequence(frames, 1, d, '1080i50', split_fat32=False, log=lambda *a: None,
                                      write_log=False, source_interlaced=True,
                                      sound_file=str(ref['wav']))
        theirs = str(ref['sws'])
        n_o, b_o, lr_o = _sws_sound(ours)
        n_t, b_t, lr_t = _sws_sound(theirs)
        self.assertEqual(n_o, n_t, 'sample count at 0x1C0')
        self.assertEqual(b_o, b_t, 'size of the sound section')
        self.assertTrue(np.array_equal(lr_o, lr_t), 'every sample, padding included')
        self.assertEqual(os.path.getsize(ours), os.path.getsize(theirs))
        self.assertEqual(struct.unpack_from('>I', Path(ours).read_bytes()[:512], 0x1A4)[0], 250)


SPLIT_REF = Path('/Users/davidsteer/Developer/MacHuna-Swift/testmedia/desk/2026-10-11-split')


class TestSplitSwsIsKWatchs(unittest.TestCase):
    """A split SWS is an ordinary SWS cut into 2 GB parts (K-Watch, 961,
    2026-10-11): header, fill, key, then the SOUND, as one stream. Only 0x1CC
    changes, to the last part's size. MacHuna used to leave the sound out
    (decision F, made when the layout was unknown) and to blank 0x1A8 and
    0x1B4 in every split file - read from reference splits that turned out to
    have NO KEY, which is the only reason those fields were blank. Every keyed
    split MacHuna wrote said it had no key."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            raise unittest.SkipTest('ffmpeg not available')
        import numpy as np, wave
        from PIL import Image
        cls.tmp = tempfile.mkdtemp()
        rng = np.random.default_rng(961)
        cls.L, cls.R = rng.integers(-2 ** 14, 2 ** 14, 30001), rng.integers(-2 ** 14, 2 ** 14, 30001)
        cls.wav = os.path.join(cls.tmp, 'bed.wav')
        with wave.open(cls.wav, 'wb') as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(np.stack([cls.L, cls.R], 1).astype('<i2').tobytes())
        cls.frames = {}
        for keyed in (True, False):
            fs = []
            for i in range(4):
                f = os.path.join(cls.tmp, f"{'k' if keyed else 'n'}_{i:04d}.tga")
                Image.new('RGBA' if keyed else 'RGB', (192, 108),
                          (30 * i, 90, 200, 60 * i) if keyed else (30 * i, 90, 200)).save(f)
                fs.append(f)
            cls.frames[keyed] = fs

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _make(self, keyed, split):
        d = tempfile.mkdtemp(dir=self.tmp)
        old = m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK
        if split:
            m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = 8 * 1024 * 1024, 16 * 1024 * 1024
        try:
            return m.convert_tga_sequence(self.frames[keyed], 1, d, '1080p50', split_fat32=True,
                                          log=lambda *a: None, write_log=False, sound_file=self.wav)
        finally:
            m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = old

    @staticmethod
    def _stream(path):
        parts = m.split_parts(path)
        return b''.join(Path(p).read_bytes() for p in parts) if parts else Path(path).read_bytes()

    def test_a_split_is_the_whole_file_cut_into_parts(self):
        """Joined back together, the parts are the unsplit file, byte for
        byte, apart from the timestamps and 0x1CC (the last part's size)."""
        for keyed in (True, False):
            with self.subTest(keyed=keyed):
                whole = self._stream(self._make(keyed, False))
                split_path = self._make(keyed, True)
                parts = m.split_parts(split_path)
                self.assertGreaterEqual(len(parts), 2, 'it should have split')
                joined = self._stream(split_path)
                self.assertEqual(len(joined), len(whole))
                self.assertEqual(joined[512:], whole[512:], 'picture, key and sound')
                # 0x1CC is the whole stream's size as a 32-bit number, split or
                # not (K-Watch's 966 and 962, 2026-10-11): the same in both.
                self.assertEqual(struct.unpack_from('>I', joined, 0x1CC)[0], len(joined) & 0xFFFFFFFF)
                for lo, hi in ((0, 0x148), (0x188, 512)):
                    self.assertEqual(joined[lo:hi], whole[lo:hi], f'header 0x{lo:X}-0x{hi:X}')

    def test_a_split_file_reads_back_with_its_key_and_sound(self):
        import numpy as np
        for keyed in (True, False):
            with self.subTest(keyed=keyed):
                path = self._make(keyed, True)
                h = m.SWSHeader(path)
                self.assertEqual(bool(h.has_key), keyed)
                self.assertTrue(h.has_audio)
                got = np.frombuffer(m.read_sws_stereo16(path), '<i2').reshape(-1, 2)
                self.assertEqual(len(got), 30001)
                self.assertTrue(np.array_equal(got[:, 0], self.L))

    @unittest.skipUnless(_readable(SPLIT_REF / 'kwatch' / '961.SWS' / '03_OF_03._XX')
                         and _readable(SPLIT_REF / 'sources' / 'SPLIT_PROBE_50p.mov'), "K-Watch's 961 is not on this machine")
    def test_the_same_clip_splits_exactly_as_kwatch_splits_it(self):
        """SPLIT_PROBE_50p.mov through K-Watch (961) and through MacHuna: the
        same parts, the same layout fields, the same sound."""
        import numpy as np
        d = tempfile.mkdtemp(dir=self.tmp)
        ours = m.convert_clip(str(SPLIT_REF / 'sources' / 'SPLIT_PROBE_50p.mov'), 1, d, '1080p50',
                              log=lambda *a: None)
        theirs = str(SPLIT_REF / 'kwatch' / '961.SWS')
        po, pt = m.split_parts(ours), m.split_parts(theirs)
        self.assertEqual([os.path.getsize(p) for p in po], [os.path.getsize(p) for p in pt], 'part sizes')
        ho, ht = Path(po[0]).read_bytes()[:512], Path(pt[0]).read_bytes()[:512]
        for off in (0x188, 0x18C, 0x190, 0x194, 0x198, 0x19C, 0x1A0, 0x1A4, 0x1A8,
                    0x1B0, 0x1B4, 0x1C0, 0x1CC, 0x1E8, 0x1EC):
            self.assertEqual(ho[off:off + 4].hex(), ht[off:off + 4].hex(), f'header 0x{off:X}')
        so = np.frombuffer(Path(po[-1]).read_bytes()[-480000 * 32:], np.uint8).reshape(-1, 8, 4)
        st = np.frombuffer(Path(pt[-1]).read_bytes()[-480000 * 32:], np.uint8).reshape(-1, 8, 4)
        self.assertTrue(np.array_equal(so[..., 1:], st[..., 1:]), 'the sound, every byte but the lead')

    @unittest.skipUnless(_readable(SPLIT_REF / 'kwatch' / '966.SWS' / '06_OF_06._XX')
                         and _readable(SPLIT_REF / 'sources' / 'SPLIT_PROBE_20s_50p.mov'), "K-Watch's 966 is not on this machine")
    def test_six_parts_carry_kwatchs_size_field(self):
        """966 (20s, 6 parts): 0x1CC is the total size wrapped at 4 GB
        (2,499,985,920), not the last part's size (352,502,272). 961, with 3
        parts, could not tell the two apart."""
        d = tempfile.mkdtemp(dir=self.tmp)
        ours = m.convert_clip(str(SPLIT_REF / 'sources' / 'SPLIT_PROBE_20s_50p.mov'), 1, d, '1080p50',
                              log=lambda *a: None)
        po, pt = m.split_parts(ours), m.split_parts(str(SPLIT_REF / 'kwatch' / '966.SWS'))
        self.assertEqual([os.path.getsize(p) for p in po], [os.path.getsize(p) for p in pt], 'part sizes')
        ho, ht = Path(po[0]).read_bytes()[:512], Path(pt[0]).read_bytes()[:512]
        for off in (0x1A4, 0x1A8, 0x1B4, 0x1C0, 0x1CC, 0x1E8, 0x1EC):
            self.assertEqual(ho[off:off + 4].hex(), ht[off:off + 4].hex(), f'header 0x{off:X}')
        shutil.rmtree(d, True)


class TestSoundExport(unittest.TestCase):
    """Save a clip's sound out as a WAV (David, 2026-10-12: "a killer
    feature"), the reverse of sound for any clip. The whole sound - an SWS's
    own length even where it outlasts the picture - at the depth the file
    holds it: an SWS is 16-bit, a .eaf or a MOV can be 24. Checked against the
    samples that went in, read back with Python's own `wave`, not the engine."""

    setUpClass = TestSoundForAnyClip.__dict__['setUpClass']
    tearDownClass = TestSoundForAnyClip.__dict__['tearDownClass']
    _dir = TestSoundForAnyClip._dir
    _quiet = TestSoundForAnyClip._quiet

    def _export(self, source):
        out = os.path.join(self._dir(), 'out.wav')
        info = m.write_sound_wav(source, out, log=self._quiet)
        return out, info

    @staticmethod
    def _wav(path):
        """(bits, rate, (n, 2) int64 samples), decoded independently."""
        import numpy as np, wave
        with wave.open(path, 'rb') as w:
            bits, rate, ch = w.getsampwidth() * 8, w.getframerate(), w.getnchannels()
            data = w.readframes(w.getnframes())
        if bits == 16:
            a = np.frombuffer(data, '<i2').astype(np.int64)
        else:
            b = np.frombuffer(data, np.uint8).reshape(-1, 3).astype(np.int64)
            a = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            a = a - (a >= 1 << 23) * (1 << 24)
        return bits, rate, a.reshape(-1, ch)

    def test_an_sws_gives_its_whole_sound_even_past_the_picture(self):
        """4 frames of picture (0.08s at 1080p50) and 1.00002s of sound: the
        WAV is all of the sound, 16-bit because that is all an SWS holds."""
        import numpy as np
        sws = m.convert_tga_sequence(self.frames, 1, self._dir(), '1080p50', split_fat32=False,
                                     log=self._quiet, write_log=False, sound_file=self.long)
        out, info = self._export(sws)
        bits, rate, lr = self._wav(out)
        self.assertEqual((bits, rate, lr.shape), (16, 48000, (48001, 2)))
        self.assertTrue(np.array_equal(lr[:, 0], self.LL >> 8))
        self.assertTrue(np.array_equal(lr[:, 1], self.LR >> 8))
        self.assertEqual((info['bits'], info['samples']), (16, 48001))

    def test_a_split_sws_gives_its_sound(self):
        import numpy as np
        d = self._dir()
        old = m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK
        m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = 8 * 1024 * 1024, 16 * 1024 * 1024
        try:
            sws = m.convert_tga_sequence(self.frames, 1, d, '1080p50', split_fat32=True,
                                         log=self._quiet, write_log=False, sound_file=self.long)
        finally:
            m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = old
        self.assertGreaterEqual(len(m.split_parts(sws)), 2, 'it should have split')
        out, _ = self._export(sws)
        bits, _, lr = self._wav(out)
        self.assertEqual(bits, 16)
        self.assertTrue(np.array_equal(lr[:, 0], self.LL >> 8))
        self.assertTrue(np.array_equal(lr[:, 1], self.LR >> 8))

    def test_an_eif_gives_its_eaf_at_24_bit(self):
        """The .eaf is fitted to the picture (4 frames at 50 = 3840 samples)
        and holds 24 bits, so the WAV does too."""
        import numpy as np
        eif = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'TEST', 50.0, log=self._quiet,
                                       out_name='0001', sound_file=self.long)
        bits, rate, lr = self._wav(self._export(eif)[0])
        n = len(lr)
        self.assertEqual((bits, rate, n), (24, 48000, 3840))
        self.assertTrue(np.array_equal(lr[:, 0], self.LL[:n]))
        self.assertTrue(np.array_equal(lr[:, 1], self.LR[:n]))

    def test_a_mov_gives_its_sound_at_the_depth_it_holds(self):
        import numpy as np, subprocess
        bits, _, lr = self._wav(self._export(self.clip)[0])
        self.assertEqual(bits, 24)
        self.assertTrue(np.array_equal(lr[:, 0], self.CL))
        self.assertTrue(np.array_equal(lr[:, 1], self.CR))
        mov16 = os.path.join(self._dir(), 'clip16.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-i', self.w441, '-f', 'lavfi', '-t', '0.2',
                        '-i', 'testsrc=size=192x108:rate=25', '-map', '1:v', '-map', '0:a',
                        '-c:v', 'prores_ks', '-c:a', 'pcm_s16le', '-ar', '48000', mov16], check=True)
        self.assertEqual(self._wav(self._export(mov16)[0])[0], 16, 'a 16-bit sound stays 16-bit')

    def test_no_sound_writes_nothing(self):
        d = self._dir()
        out = os.path.join(d, 'out.wav')
        silent = m.convert_tga_sequence(self.frames, 1, self._dir(), '1080p50', split_fat32=False,
                                        log=self._quiet, write_log=False)
        for source in (silent, self.frames[0]):
            with self.subTest(source=os.path.basename(source)):
                self.assertIsNone(m.write_sound_wav(source, out, log=self._quiet))
                self.assertEqual(os.listdir(d), [], 'nothing written, not even a partial file')


class TestClearFrames(unittest.TestCase):
    """A clear frame added at the start, the end or both (David, 2026-10-12;
    Swift decision 54): Creative's wipes that start and end on vision make the
    desk show a graphic while cued and after it ends. The added frame is black
    fill with the key fully OFF, so the desk sits invisibly on it; a keyless
    output has no key to turn off, so there it is black. A frame added at the
    start delays the sound by one frame of silence, so it stays in sync.
    Every original frame must come through untouched."""

    setUpClass = TestSoundForAnyClip.__dict__['setUpClass']
    tearDownClass = TestSoundForAnyClip.__dict__['tearDownClass']
    _dir = TestSoundForAnyClip._dir
    _quiet = TestSoundForAnyClip._quiet

    # ── reading outputs back, independently of the writers ────────────────
    @staticmethod
    def _sws_planes(path):
        """(fill planes, key planes or None, (n, 2) sound) of an SWS."""
        h = m.HulaSWSHeader(path)
        b = Path(path).read_bytes()
        ps, fc, off = h.plane_size, h.frame_count, h.data_offset
        fill = [b[off + i * ps: off + (i + 1) * ps] for i in range(fc)]
        key = ([b[off + (fc + i) * ps: off + (fc + i + 1) * ps] for i in range(fc)]
               if h.has_key else None)
        count, _n, lr = _sws_sound(path)
        return fill, key, (lr[:count] if lr is not None else None)

    @staticmethod
    def _v210_is(plane, y, c):
        """Every active sample of a BE v210 plane is luma y / chroma c."""
        import numpy as np
        yuv = m._v210_plane_to_yuv(plane, 1920, 1080, 1)[0]
        return bool(np.all(yuv[:, :, 0] == y) and np.all(yuv[:, :, 1:] == c))

    def _spf(self, fps):
        return m._samples_per_frame(fps)

    def _sws(self, clear=None, **kw):
        return m.convert_tga_sequence(self.frames, 1, self._dir(), '1080p50', split_fat32=False,
                                      log=self._quiet, write_log=False, sound_file=self.long,
                                      clear_frames=clear, **kw)

    # ── Kahuna SWS ────────────────────────────────────────────────────────
    def test_the_clear_frame_is_ffmpegs_own_black(self):
        """The constant frame matches what ffmpeg writes for black, so it is
        legal v210 the desk already reads (Y 64, Cb/Cr 512)."""
        import subprocess
        out = os.path.join(self._dir(), 'black.v210')
        src = os.path.join(self._dir(), 'black.mov')
        subprocess.run([self.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=c=black:size=1920x1080:rate=25', '-frames:v', '1',
                        '-c:v', 'prores_ks', src], check=True)
        m.convert_to_v210(src, out)
        self.assertEqual(m._clear_v210_frame(1920, 1080), Path(out).read_bytes())

    def test_sws_both_ends_clear_and_the_sound_one_frame_later(self):
        import numpy as np
        f0, k0, s0 = self._sws_planes(self._sws())
        f1, k1, s1 = self._sws_planes(self._sws('both'))
        self.assertEqual(len(f1), len(f0) + 2)
        self.assertEqual(f1[1:-1], f0, 'the picture itself is untouched')
        self.assertEqual(k1[1:-1], k0, 'the key itself is untouched')
        for plane in (f1[0], f1[-1]):
            self.assertTrue(self._v210_is(plane, 64, 512), 'black fill')
        for plane in (k1[0], k1[-1]):
            self.assertTrue(self._v210_is(plane, 64, 512), 'key fully off')
        spf = self._spf(50)
        self.assertEqual(len(s1), len(s0) + spf, 'one frame of silence in front')
        self.assertEqual(int(np.abs(s1[:spf]).max()), 0)
        self.assertTrue(np.array_equal(s1[spf:], s0), 'then the sound, sample for sample')

    def test_sws_end_only_leaves_the_sound_where_it_was(self):
        import numpy as np
        f0, _, s0 = self._sws_planes(self._sws())
        f1, k1, s1 = self._sws_planes(self._sws('end'))
        self.assertEqual(f1[:-1], f0)
        self.assertTrue(self._v210_is(k1[-1], 64, 512))
        self.assertTrue(np.array_equal(s1, s0))

    def test_sws_start_only(self):
        f0, _, _ = self._sws_planes(self._sws())
        f1, k1, _ = self._sws_planes(self._sws('start'))
        self.assertEqual(f1[1:], f0)
        self.assertTrue(self._v210_is(k1[0], 64, 512))

    def test_a_keyless_sws_gets_a_black_frame(self):
        f0, k0, _ = self._sws_planes(self._sws(ignore_alpha=True))
        f1, k1, _ = self._sws_planes(self._sws('both', ignore_alpha=True))
        self.assertIsNone(k1, 'still no key plane')
        self.assertEqual(f1[1:-1], f0)
        self.assertTrue(self._v210_is(f1[0], 64, 512))

    def test_every_route_to_sws_pads(self):
        """A clip, an SWS and an EIF as sources, not only a TGA sequence."""
        d = self._dir()
        clip = m.convert_clip(self.clip, 1, d, '1080p25', split_fat32=False, log=self._quiet,
                              clear_frames='both')
        src = self._sws()
        sws = m.convert_sws_to_sws(src, 2, self._dir(), '1080p50', split_fat32=False,
                                   log=self._quiet, clear_frames='both')
        eif = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'TEST', 50.0, log=self._quiet,
                                       out_name='0001')
        from_eif = m.convert_eif_to_sws(eif, 3, self._dir(), '1080p50', split_fat32=False,
                                        log=self._quiet, clear_frames='both')
        for name, path, plain in (('clip', clip, None), ('sws', sws, src), ('eif', from_eif, None)):
            with self.subTest(route=name):
                f, k, _ = self._sws_planes(path)
                self.assertTrue(self._v210_is(f[0], 64, 512) and self._v210_is(f[-1], 64, 512))
                if k is not None:
                    self.assertTrue(self._v210_is(k[0], 64, 512) and self._v210_is(k[-1], 64, 512))
                if plain:
                    self.assertEqual(len(f), m.HulaSWSHeader(plain).frame_count + 2)

    # ── K-Frame EIF ───────────────────────────────────────────────────────
    CLEAR_EIF_WORD = (64 << 20) | (64 << 10) | 512

    @staticmethod
    def _eif_frames(path):
        import numpy as np
        h = m.EIFHeader(path)
        size = 3 * m._EIF_UNIT_BYTES
        with open(path, 'rb') as f:
            f.seek(h.video_start)
            data = f.read(size * h.frame_count)
        return [np.frombuffer(data[i * size:(i + 1) * size], '<u4') for i in range(h.frame_count)]

    def test_eif_both_ends_clear_and_the_eaf_one_frame_later(self):
        import numpy as np
        eif0 = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'TEST', 50.0, log=self._quiet,
                                        out_name='0001', sound_file=self.long)
        eif1 = m.convert_tga_seq_to_eif(self.frames, self._dir(), 'TEST', 50.0, log=self._quiet,
                                        out_name='0001', sound_file=self.long, clear_frames='both')
        a, b = self._eif_frames(eif0), self._eif_frames(eif1)
        self.assertEqual(len(b), len(a) + 2)
        for x, y in zip(a, b[1:-1]):
            self.assertTrue(np.array_equal(x, y), 'the picture itself is untouched')
        for edge in (b[0], b[-1]):
            self.assertTrue(np.all(edge == self.CLEAR_EIF_WORD), 'black, key off')
        e0 = m._read_eaf_words(m.eaf_path_for(eif0), log=self._quiet)
        e1 = m._read_eaf_words(m.eaf_path_for(eif1), log=self._quiet)
        spf = self._spf(50)
        self.assertEqual(len(e1), (len(a) + 2) * spf, 'the .eaf is fitted to the new picture')
        self.assertEqual(int(np.abs(e1[:spf]).max()), 0)
        self.assertTrue(np.array_equal(e1[spf:spf + len(e0)], e0))

    def test_every_route_to_eif_pads(self):
        import numpy as np
        clip = m.convert_clip_to_eif(self.clip, self._dir(), log=self._quiet, out_name='0001',
                                     clear_frames='both')
        sws = m.convert_sws_to_eif(self._sws(), self._dir(), log=self._quiet, out_name='0002',
                                   clear_frames='start')
        # The clip has no key, so its added frames are black (key full on);
        # the SWS is keyed, so its frame is clear.
        black = (940 << 20) | (64 << 10) | 512
        for name, path, ends, word in (('clip', clip, (0, -1), black),
                                       ('sws', sws, (0,), self.CLEAR_EIF_WORD)):
            with self.subTest(route=name):
                fr = self._eif_frames(path)
                for i in ends:
                    self.assertTrue(np.all(fr[i] == word))

    # ── QuickTime MOV ─────────────────────────────────────────────────────
    def _mov_alpha(self, path):
        """Each frame's alpha, decoded by ffmpeg."""
        import numpy as np, subprocess, json
        info = json.loads(subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
             'stream=width,height', '-of', 'json', path], capture_output=True, text=True).stdout)
        w, h = info['streams'][0]['width'], info['streams'][0]['height']
        raw = subprocess.run([self.ff, '-v', 'error', '-i', path, '-f', 'rawvideo',
                              '-pix_fmt', 'rgba', '-'], capture_output=True).stdout
        return np.frombuffer(raw, np.uint8).reshape(-1, h, w, 4)[..., 3]

    def test_mov_from_sws_both_ends_clear_and_the_sound_one_frame_later(self):
        import numpy as np
        src = self._sws()
        d0, d1 = self._dir(), self._dir()
        m._hula_run_batch([src], d0, m.HULA_TARGET_QUICKTIME_MOV, log=self._quiet)
        m._hula_run_batch([src], d1, m.HULA_TARGET_QUICKTIME_MOV, log=self._quiet,
                          clear_frames='both')
        mov0, mov1 = (os.path.join(d, '1.mov') for d in (d0, d1))
        a0, a1 = self._mov_alpha(mov0), self._mov_alpha(mov1)
        self.assertEqual(len(a1), len(a0) + 2)
        self.assertEqual(int(a1[0].max()), 0, 'first frame transparent')
        self.assertEqual(int(a1[-1].max()), 0, 'last frame transparent')
        self.assertTrue(np.array_equal(a1[1:-1], a0))
        s0, s1 = m._source_stereo24(mov0), m._source_stereo24(mov1)
        spf = self._spf(50)
        self.assertEqual(int(np.abs(s1[:spf]).max()), 0)
        self.assertTrue(np.array_equal(s1[spf:spf + len(s0)], s0))

    def test_mov_from_a_tga_sequence(self):
        d = self._dir()
        mov = m.convert_tga_seq_to_mov(self.frames, d, 'SEQ', 25, log=self._quiet,
                                       clear_frames='both')
        a = self._mov_alpha(mov)
        self.assertEqual(len(a), len(self.frames) + 2)
        self.assertEqual((int(a[0].max()), int(a[-1].max())), (0, 0))
        self.assertGreater(int(a[1].min()), 0)

    # ── TGA ───────────────────────────────────────────────────────────────
    @staticmethod
    def _tgas(folder):
        from PIL import Image
        import numpy as np
        names = sorted(f for f in os.listdir(folder) if f.lower().endswith('.tga'))
        return names, [np.asarray(Image.open(os.path.join(folder, n)).convert('RGBA')) for n in names]

    def test_tga_from_sws_numbered_on_with_clear_ends(self):
        import numpy as np
        src = self._sws()
        for target, first in ((m.HULA_TARGET_KFRAME_TGA, '0001.tga'), (m.HULA_TARGET_SONY_TGA, 'ABCD0000.tga')):
            with self.subTest(target=target):
                d0, d1 = self._dir(), self._dir()
                m._hula_run_batch([src], d0, target, clip_name='ABCD', log=self._quiet)
                m._hula_run_batch([src], d1, target, clip_name='ABCD', log=self._quiet,
                                  clear_frames='both')
                sub = os.listdir(d1)[0]
                n0, p0 = self._tgas(os.path.join(d0, sub))
                n1, p1 = self._tgas(os.path.join(d1, sub))
                self.assertEqual(len(n1), len(n0) + 2)
                self.assertEqual(n1[0], first, 'numbering starts where it always did')
                self.assertEqual(n1[:len(n0)], n0, 'and runs on without a gap')
                self.assertEqual(int(p1[0][..., 3].max()), 0)
                self.assertEqual(int(p1[-1][..., 3].max()), 0)
                for x, y in zip(p0, p1[1:-1]):
                    self.assertTrue(np.array_equal(x, y), 'the picture itself is untouched')

    def test_a_tga_folder_can_be_padded_after_the_fact(self):
        """For the routes the interface runs through ffmpeg directly."""
        from PIL import Image
        d = self._dir()
        for i in range(3):
            Image.new('RGB', (64, 36), (200, 10, 10)).save(os.path.join(d, f'SEQ_{i:04d}.tga'))
        m.add_clear_tga_frames(d, 'both', log=self._quiet)
        names, pics = self._tgas(d)
        self.assertEqual(names, [f'SEQ_{i:04d}.tga' for i in range(5)])
        # No alpha in the frames, so the clip is keyless: black, not clear.
        self.assertEqual(int(pics[0][..., :3].max()), 0)
        self.assertEqual(int(pics[0][..., 3].min()), 255)
        self.assertEqual(int(pics[1][..., 0].min()), 200)

    def test_no_clear_frames_is_unchanged(self):
        """Off, and anything not start/end/both, leaves the output as it was."""
        self.assertEqual(m._clear_counts(None), (0, 0))
        self.assertEqual(m._clear_counts('both'), (1, 1))
        with self.assertRaises(ValueError):
            m._clear_counts('middle')

    def test_tga_from_a_clip_is_padded_too(self):
        """This route did not hand back its folder, so the padding pass had
        nothing to work on (found while building, 2026-10-12)."""
        d = self._dir()
        m._hula_run_batch([self.clip], d, m.HULA_TARGET_KFRAME_TGA, standard='1080p25',
                          log=self._quiet, clear_frames='both')
        sub = os.path.join(d, os.listdir(d)[0])
        names, pics = self._tgas(sub)
        plain = self._dir()
        m._hula_run_batch([self.clip], plain, m.HULA_TARGET_KFRAME_TGA, standard='1080p25',
                          log=self._quiet)
        n0, _ = self._tgas(os.path.join(plain, os.listdir(plain)[0]))
        self.assertEqual(len(names), len(n0) + 2)
        self.assertEqual(names[0], '0001.tga')


class TestSplitSwsAsSource(unittest.TestCase):
    """A split SWS (a folder of 2 GB parts) can be CONVERTED, not only played
    (David, 2026-10-12: he dragged one in and it did not take). The strongest
    test there is: a split file converts to exactly what the same clip does
    unsplit, for every output. And an old MacHuna split, whose header wrongly
    says it has no key (fixed in v1.13.1), keeps its key."""

    setUpClass = TestSoundForAnyClip.__dict__['setUpClass']
    tearDownClass = TestSoundForAnyClip.__dict__['tearDownClass']
    _dir = TestSoundForAnyClip._dir
    _quiet = TestSoundForAnyClip._quiet

    def _pair(self):
        """(unsplit SWS, the same clip split into parts)."""
        whole = m.convert_tga_sequence(self.frames, 1, self._dir(), '1080p50', split_fat32=False,
                                       log=self._quiet, write_log=False, sound_file=self.long)
        old = m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK
        m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = 8 * 1024 * 1024, 16 * 1024 * 1024
        try:
            split = m.convert_tga_sequence(self.frames, 1, self._dir(), '1080p50', split_fat32=True,
                                           log=self._quiet, write_log=False, sound_file=self.long)
        finally:
            m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = old
        self.assertGreaterEqual(len(m.split_parts(split)), 2, 'it should have split')
        return whole, split

    def test_the_header_reads_a_split_folder(self):
        whole, split = self._pair()
        a, b = m.HulaSWSHeader(whole), m.HulaSWSHeader(split)
        for field in ('width', 'height', 'frame_count', 'plane_size', 'has_key', 'has_audio',
                      'audio_offset', 'data_offset', 'fps'):
            self.assertEqual(getattr(a, field), getattr(b, field), field)

    def test_sws_to_sws_is_the_same_from_a_split(self):
        whole, split = self._pair()
        outs = [m.convert_sws_to_sws(src, 2, self._dir(), '1080p50', split_fat32=False, log=self._quiet)
                for src in (whole, split)]
        a, b = (Path(o).read_bytes() for o in outs)
        self.assertEqual(len(a), len(b))
        self.assertEqual(a[512:], b[512:], 'picture, key and sound')

    def test_sws_to_eif_is_the_same_from_a_split(self):
        whole, split = self._pair()
        outs = [m.convert_sws_to_eif(src, self._dir(), log=self._quiet, out_name='0001')
                for src in (whole, split)]
        for o in outs:
            self.assertIsNotNone(o)
        h = m.EIFHeader(outs[0])
        a, b = (Path(o).read_bytes()[h.video_start:] for o in outs)
        self.assertEqual(a, b, 'every frame and the tail')
        self.assertEqual(*(Path(m.eaf_path_for(o)).read_bytes() for o in outs), 'the .eaf')

    def test_sws_to_mov_and_tga_are_the_same_from_a_split(self):
        import numpy as np
        from PIL import Image
        whole, split = self._pair()
        for target in (m.HULA_TARGET_QUICKTIME_MOV, m.HULA_TARGET_KFRAME_TGA):
            with self.subTest(target=target):
                dirs = [self._dir(), self._dir()]
                for src, d in zip((whole, split), dirs):
                    m._hula_run_batch([src], d, target, log=self._quiet)
                    self.assertTrue(os.listdir(d), f'nothing written from {os.path.basename(src)}')
                if target == m.HULA_TARGET_QUICKTIME_MOV:
                    movs = [os.path.join(d, '1.mov') for d in dirs]
                    frames = [TestClearFrames._mov_alpha(self, mv) for mv in movs]
                    self.assertTrue(np.array_equal(*frames), 'picture and key')
                    s = [m._source_stereo24(mv) for mv in movs]
                    self.assertTrue(np.array_equal(*s), 'sound')
                else:
                    pics = []
                    for d in dirs:
                        sub = os.path.join(d, os.listdir(d)[0])
                        pics.append([np.asarray(Image.open(os.path.join(sub, n)))
                                     for n in sorted(os.listdir(sub))])
                    self.assertEqual(len(pics[0]), len(pics[1]))
                    for x, y in zip(*pics):
                        self.assertTrue(np.array_equal(x, y))

    def test_an_old_split_keeps_its_key(self):
        """Before v1.13.1 MacHuna wrote every split with 0x1A8 and 0x1B4 blank,
        saying "no key" (963 loaded keyless on a Kahuna). Converting one must
        still find the key, as the player already does."""
        import numpy as np
        from PIL import Image
        whole, split = self._pair()
        first = m.split_parts(split)[0]
        b = bytearray(Path(first).read_bytes())
        struct.pack_into('>I', b, 0x1A8, 0)
        struct.pack_into('>I', b, 0x1B4, 0)
        Path(first).write_bytes(bytes(b))
        self.assertTrue(m.HulaSWSHeader(split).has_key)
        dirs = [self._dir(), self._dir()]
        for src, d in zip((whole, split), dirs):
            m._hula_run_batch([src], d, m.HULA_TARGET_KFRAME_TGA, log=self._quiet)
        alphas = []
        for d in dirs:
            sub = os.path.join(d, os.listdir(d)[0])
            alphas.append(np.asarray(Image.open(os.path.join(sub, sorted(os.listdir(sub))[0])))[..., 3])
        self.assertTrue(np.array_equal(*alphas), 'the key came through')

    def test_its_sound_reads_from_a_split(self):
        import numpy as np
        whole, split = self._pair()
        self.assertTrue(np.array_equal(m._sws_stereo24(whole), m._sws_stereo24(split)))


class TestStopStopsTheRowInFlight(unittest.TestCase):
    """Stop kills the running ffmpeg (`_kill_current_ffmpeg`), and the route
    must stop THERE. Until 2.6.0 the call simply returned, and the routes went
    on to process the half-made picture as if it were whole: a clip to SWS
    carried on byte-swapping it for 10 s, and some steps could write a short
    file (David pressed Stop and "nothing happened")."""

    def _long_ffmpeg(self, out):
        return [m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-y', '-f', 'lavfi',
                '-i', 'testsrc=size=1920x1080:rate=50:duration=60', '-f', 'rawvideo', out]

    def test_a_killed_ffmpeg_raises_instead_of_returning(self):
        import threading, time
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        caught = {}

        def run():
            try:
                caught['result'] = m._run_ffmpeg(self._long_ffmpeg(os.path.join(d, 'x.raw')))
            except Exception as e:      # noqa: BLE001 - the type is the point
                caught['error'] = e

        t = threading.Thread(target=run); t.start()
        time.sleep(1.0)
        m._kill_current_ffmpeg()
        t.join(30)
        self.assertNotIn('result', caught, 'a stopped ffmpeg returned as if it had finished')
        self.assertIsInstance(caught.get('error'), m.ConversionStopped)

    def test_after_stop_no_new_ffmpeg_starts_and_the_long_loops_stop(self):
        import numpy as np
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(m.clear_stop)
        raw = os.path.join(d, 'plane.raw')
        np.zeros(40 * 1024 * 1024, dtype='<u4').tofile(raw)      # several byte-swap blocks
        m.request_stop()
        with self.assertRaises(m.ConversionStopped):
            m._run_ffmpeg(self._long_ffmpeg(os.path.join(d, 'never.raw')))
        self.assertFalse(os.path.exists(os.path.join(d, 'never.raw')), 'an ffmpeg started after Stop')
        with self.assertRaises(m.ConversionStopped):
            m._byteswap_v210(raw)
        m.clear_stop()
        m._byteswap_v210(raw)          # cleared, it runs as ever

    def test_a_stopped_sws_write_leaves_no_file_under_its_name(self):
        from unittest import mock
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(m.clear_stop)
        fill = os.path.join(d, 'fill.raw'); open(fill, 'wb').write(b'\0' * (8 * 1024 * 1024))
        dest = os.path.join(d, '12.SWS')
        real = m._copy_file
        def copy_then_stop(src, fh):
            fh.write(b'partial')
            m.request_stop()
            real(src, fh)
        with mock.patch.object(m, '_copy_file', copy_then_stop), self.assertRaises(m.ConversionStopped):
            m.write_sws(dest, fill, None, b'H' * 512, split_fat32=False, frame_count=1, log=lambda *a: None)
        self.assertFalse(os.path.exists(dest), 'a cut-short SWS was left under its real name')

    def test_an_ordinary_run_is_untouched(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        r = m._run_ffmpeg([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-y', '-f', 'lavfi',
                           '-i', 'testsrc=size=64x36:rate=25:duration=1', os.path.join(d, 'x.mov')])
        self.assertEqual(r.returncode, 0)
        # and a failing one still just reports its code, as before
        r = m._run_ffmpeg([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', os.path.join(d, 'missing.mov'),
                           os.path.join(d, 'y.mov')])
        self.assertNotEqual(r.returncode, 0)


class TestEifSizeLimit(unittest.TestCase):
    """An EIF's header holds where its picture ends in 32 bits (0x080), so
    past 517 frames at 1080 (about 10.3 s at 50fps) the field overflows.
    Until 2.6 MacHuna refused those. Then a K-Frame exported a 1440-frame,
    11.9 GB .isf (an EIF with magic 05) to an exFAT stick with that field
    WRAPPED, imported it back and played all 28.8 s (David, 2026-10-20). So the
    field wraps here too, and the only real limit is a FAT drive's 4 GB file
    size: there a long EIF is refused in plain words before anything is
    written, pointing at exFAT or QuickTime MOV."""

    LONG = 1440    # the desk's own long clip

    def _fat(self, answer):
        from unittest import mock
        return mock.patch.object(m, '_volume_is_fat', return_value=answer)

    def test_a_long_eif_header_wraps_its_end_field_as_the_desk_does(self):
        import struct
        hdr = m._build_eif_header('LONG', self.LONG, 50.0)
        total = m._EIF_HDR_SIZE + self.LONG * 3 * m._EIF_UNIT_BYTES
        self.assertGreater(total, 0xFFFFFFFF)
        self.assertEqual(struct.unpack_from('<I', hdr, 0x06C)[0], self.LONG)
        self.assertEqual(struct.unpack_from('<I', hdr, 0x080)[0], total & 0xFFFFFFFF,
                         'the end field must wrap exactly as the K-Frame writes it')

    def test_off_fat_any_length_is_allowed(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        with self._fat(False):
            m._build_eif_header('LONG', self.LONG, 50.0, dest_dir=d)

    def test_on_fat_517_fit_and_518_are_refused_in_plain_words(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        with self._fat(True):
            m._build_eif_header('OK', 517, 50.0, dest_dir=d)
            with self.assertRaises(ValueError) as cm:
                m._build_eif_header('LONG', 518, 50.0, dest_dir=d)
        text = str(cm.exception)
        for words in ('FAT32', 'exFAT', 'QuickTime MOV', 'Nothing was written'):
            self.assertIn(words, text)
        self.assertNotIn("'I' format", text)

    def test_a_long_sequence_onto_fat_is_refused_before_anything_is_written(self):
        from PIL import Image
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        frame = os.path.join(d, 'F_0000.tga')
        Image.new('RGBA', (16, 9), (1, 2, 3, 255)).save(frame)
        out = os.path.join(d, 'out'); os.makedirs(out)
        with self._fat(True), self.assertRaises(ValueError) as cm:
            m.convert_tga_seq_to_eif([frame] * 1000, out, 'LONG', 50.0, log=lambda *a: None,
                                     out_name='0001')
        self.assertIn('1,000 frames', str(cm.exception))
        self.assertEqual(os.listdir(out), [], 'nothing written, not even a partial file')

    @unittest.skipUnless(sys.platform == 'darwin' and shutil.which('hdiutil'), 'macOS disk images')
    def test_fat_is_told_from_exfat_and_apfs_on_real_volumes(self):
        """Measured on real file systems, not by name: two small disk images
        made and mounted in a scratch folder, never a real drive."""
        import subprocess
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        self.assertFalse(m._volume_is_fat(d), 'the Mac disk (APFS) is not FAT')
        for fs, want in (('MS-DOS FAT32', True), ('ExFAT', False)):
            img = os.path.join(d, fs.split()[-1] + '.dmg')
            mnt = os.path.join(d, 'mnt-' + fs.split()[-1])
            os.makedirs(mnt)
            subprocess.run(['hdiutil', 'create', '-quiet', '-size', '64m', '-fs', fs,
                            '-volname', 'MHTEST', img], check=True, stdin=subprocess.DEVNULL)
            subprocess.run(['hdiutil', 'attach', '-quiet', '-nobrowse', '-mountpoint', mnt, img],
                           check=True, stdin=subprocess.DEVNULL)
            try:
                inner = os.path.join(mnt, 'not', 'made', 'yet')   # a destination still to be created
                self.assertEqual(m._volume_is_fat(inner), want, fs)
            finally:
                subprocess.run(['hdiutil', 'detach', '-quiet', mnt], stdin=subprocess.DEVNULL)


class TestMovIgnoreKey(unittest.TestCase):
    """Ignore key on a QuickTime MOV (David, 2026-10-17): the MOV has NO alpha
    channel at all, not a solid white one, from every route that writes one
    (SWS, EIF, TGA sequence). Off, the MOV keeps its key as alpha, as today.
    Read back from the written file: its pixel format, and its picture."""

    @classmethod
    def setUpClass(cls):
        from PIL import Image
        cls.tmp = tempfile.mkdtemp()
        cls.frames = []
        for i in range(2):
            f = os.path.join(cls.tmp, f'k_{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (200, 100, 50, 128)).save(f)
            cls.frames.append(f)
        q = lambda *a: None
        src = os.path.join(cls.tmp, 'src')
        os.makedirs(src)
        cls.sws = m.convert_tga_sequence(cls.frames, 1, src, '1080p50', log=q, write_log=False)
        cls.eif = m.convert_tga_seq_to_eif(cls.frames, src, 'KEY', 50.0, log=q, out_name='0002')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _out(self):
        return tempfile.mkdtemp(dir=self.tmp)

    @staticmethod
    def _pix_fmt(mov):
        import subprocess
        out = subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                              '-show_entries', 'stream=pix_fmt', '-of', 'csv=p=0', mov],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, check=True)
        return out.stdout.strip()

    @staticmethod
    def _rgb(mov):
        import subprocess
        import numpy as np
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', mov, '-frames:v', '1',
                              '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                             capture_output=True, stdin=subprocess.DEVNULL, check=True).stdout
        return np.frombuffer(raw, np.uint8).reshape(1080, 1920, 3)

    def _routes(self, **kw):
        q = lambda *a: None
        return {
            'SWS': m._hula_convert_mov(self.sws, self._out(), log=q, **kw),
            'EIF': m._hula_convert_eif_to_mov(self.eif, self._out(), log=q, **kw),
            'TGA': m.convert_tga_seq_to_mov(self.frames, self._out(), 'seq', 25.0, log=q, **kw),
        }

    def test_ticked_writes_no_alpha_and_the_same_picture(self):
        import numpy as np
        keyed = self._routes()
        plain = self._routes(no_alpha=True)
        for route in keyed:
            with self.subTest(route=route):
                # ffprobe names the decoder's format (12-bit); what matters is the "a".
                self.assertTrue(self._pix_fmt(keyed[route]).startswith('yuva444'), 'off: the key stays')
                self.assertTrue(self._pix_fmt(plain[route]).startswith('yuv444'), 'on: no alpha channel at all')
                diff = np.abs(self._rgb(keyed[route]).astype(int) - self._rgb(plain[route]).astype(int))
                self.assertLessEqual(int(diff.max()), 2, 'the picture itself must not change')

    def test_clear_frames_without_alpha_are_opaque_black(self):
        mov = m.convert_tga_seq_to_mov(self.frames, self._out(), 'clear', 25.0, log=lambda *a: None,
                                       clear_frames='start', no_alpha=True)
        self.assertTrue(self._pix_fmt(mov).startswith('yuv444'), 'no alpha channel')
        self.assertLessEqual(int(self._rgb(mov).max()), 16, 'the added frame is black')


class TestTgaFromClipIsBitexact(unittest.TestCase):
    """A clip's TGA rounds the same on every processor (the parity kit,
    2026-10-17): on Intel/AMD ffmpeg's scaler took a CPU-specific shortcut and
    differed from the Mac by up to 3 levels of 255. Apple silicon writes the
    same either way, so the Mac cannot see the outcome; this guards that every
    extraction's colour conversion is done by a scale filter set bitexact."""

    def _chains(self, size, standard, interlaced_src=False):
        from unittest import mock
        cmds = []
        info = {'width': size[0], 'height': size[1], 'is_interlaced': interlaced_src,
                'color_space': 'bt709'}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(m, 'get_video_info', return_value=info), \
                mock.patch.object(m, '_run_ffmpeg', side_effect=lambda c, **k: cmds.append(c)):
            try:
                m._hula_convert_mov_to_tga('clip.mov', d, m.HULA_TARGET_KFRAME_TGA, standard,
                                           log=lambda *a: None)
            except ValueError:
                pass  # the interlaced route stops after extracting: no frames were made
        return [c[c.index('-vf') + 1] for c in cmds if '-vf' in c]

    def test_every_extraction_converts_bitexact(self):
        for size in ((1920, 1080), (1280, 720)):
            for standard in ('1080p50', '1080i50'):
                with self.subTest(size=size, standard=standard):
                    chains = self._chains(size, standard)
                    self.assertTrue(chains, 'an extraction was run')
                    for vf in chains:
                        steps = vf.split(',')
                        fmt = next(i for i, s in enumerate(steps) if s.startswith('format='))
                        self.assertTrue(any(s.startswith('scale') and 'flags=bitexact' in s
                                            for s in steps[:fmt]), vf)


class TestFfmpegMissingAdvice(unittest.TestCase):
    """What a user reads when the app's own FFmpeg is missing (Engine Check
    shows it): reinstall MacHuna, never "brew install", which is only true
    when running from source (found by the M1, 2026-10-16)."""

    def _message(self, frozen):
        from unittest import mock
        with mock.patch.object(m, '_get_ffmpeg_path', return_value='/nonexistent/ffmpeg'), \
                mock.patch.object(m.sys, 'frozen', frozen, create=True):
            with self.assertRaises(RuntimeError) as cm:
                m.check_ffmpeg()
        return str(cm.exception)

    def test_the_app_says_reinstall(self):
        msg = self._message(True)
        self.assertIn('Reinstall MacHuna', msg)
        self.assertNotIn('brew', msg)

    def test_source_keeps_the_brew_hint(self):
        self.assertIn('brew install ffmpeg', self._message(False))


class TestMovNameRefusesWindowsReservedNames(unittest.TestCase):
    """Kahuna and K-Frame desks are Windows machines, and so is the PC
    version: a MOV name Windows cannot hold is refused before Convert
    (PARITY_PLAN Q7, agreed 2026-10-16), and the prediction moves with it."""

    def test_reserved_names_are_refused(self):
        for raw in ('CON', 'con', 'Prn', 'AUX', 'NUL', 'COM1', 'com9', 'LPT1', 'lpt9',
                    'nul.mov', 'CON.txt', 'aux.tar.gz', 'wipe.', 'wipe..mov', 'wipe .mov'):
            with self.subTest(raw=raw):
                self.assertIsNone(m.normalise_bespoke_value(raw, m.BESPOKE_MODE_MOV))

    def test_near_misses_are_fine(self):
        for raw, want in (('CONSOLE', 'CONSOLE'), ('COM10', 'COM10'), ('LPT0x', 'LPT0x'),
                          ('my con', 'my con'), ('wipe.mov', 'wipe'), ('nulls', 'nulls')):
            with self.subTest(raw=raw):
                self.assertEqual(m.normalise_bespoke_value(raw, m.BESPOKE_MODE_MOV), want)


class TestMovIgnoreKeyThroughTheBatchRunner(TestMovIgnoreKey):
    """The apps reach the SWS and EIF MOV routes through _hula_run_batch, so
    the option must come through it too (exercise the dispatcher)."""

    def _routes(self, **kw):
        q = lambda *a: None
        out = {}
        for route, src in (('SWS', self.sws), ('EIF', self.eif)):
            d = self._out()
            m._hula_run_batch([src], d, m.HULA_TARGET_QUICKTIME_MOV, log=q, **kw)
            movs = [os.path.join(d, n) for n in os.listdir(d) if n.endswith('.mov')]
            self.assertEqual(len(movs), 1, f'{route}: one MOV written')
            out[route] = movs[0]
        return out

    def test_clear_frames_without_alpha_are_opaque_black(self):
        pass  # the TGA route, tested directly above


class TestEifDescription(unittest.TestCase):
    """The description a K-Frame shows for an EIF is the clip name in its
    header (0x004, 31 characters). It was always the source's file name; a
    K-Frame user asked to type a shorter one (2026-10-27). Every EIF writer
    takes `description`; given, it replaces the file name, in capitals and cut
    to 31 as before; blank or absent, the file name, exactly as before.
    Read back from the file on disk, through all three writers."""

    def setUp(self):
        if not shutil.which('ffmpeg') and not os.path.exists(m._get_ffmpeg_path('ffmpeg')):
            self.skipTest('ffmpeg not available')
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.q = lambda *a, **k: None
        import subprocess
        self.mov = os.path.join(self.tmp, 'Wipe_Long_Source_Name_For_Testing.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=50', '-frames:v', '2',
                        '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le',
                        self.mov], check=True)
        from PIL import Image
        self.tgas = []
        for i in range(2):
            p = os.path.join(self.tmp, f'SEQ_{i:04d}.tga')
            Image.new('RGBA', (1920, 1080), (40 * i, 80, 160, 255)).save(p)
            self.tgas.append(p)
        self.sws = m.convert_tga_sequence(self.tgas, 7, self.tmp, '1080p50', log=self.q,
                                          write_log=False)

    def _write(self, route, n, **kw):
        d = os.path.join(self.tmp, f'{route}{n}')
        os.makedirs(d)
        if route == 'clip':
            return m.convert_clip_to_eif(self.mov, d, log=self.q, out_name='0001', **kw)
        if route == 'tga':
            return m.convert_tga_seq_to_eif(self.tgas, d, 'SEQ', 50.0, log=self.q,
                                            out_name='0001', **kw)
        return m.convert_sws_to_eif(self.sws, d, log=self.q, out_name='0001', **kw)

    def _name(self, path):
        return m.EIFHeader(path).clip_name

    def test_a_typed_description_is_what_the_desk_shows(self):
        for n, route in enumerate(('clip', 'tga', 'sws')):
            with self.subTest(route=route):
                made = self._write(route, n, description='Aja opener')
                self.assertEqual(self._name(made), 'AJA OPENER')
                self.assertEqual(os.path.basename(made), '0001.eif', 'the file name is unchanged')

    def test_a_long_description_is_cut_to_31(self):
        for n, route in enumerate(('clip', 'tga', 'sws')):
            with self.subTest(route=route):
                made = self._write(route, 10 + n, description='x' * 40)
                self.assertEqual(self._name(made), 'X' * 31)

    def test_blank_or_absent_keeps_the_file_name(self):
        # An SWS gives its own Description (2.9.1, David's test 2026-11-01:
        # it gave its number, "7").
        want = {'clip': 'WIPE_LONG_SOURCE_NAME_FOR_TESTING', 'tga': 'SEQ', 'sws': 'SEQ'}
        for n, route in enumerate(('clip', 'tga', 'sws')):
            for k, kw in enumerate(({}, {'description': ''}, {'description': '   '})):
                with self.subTest(route=route, kw=kw):
                    made = self._write(route, 20 + 3 * n + k, **kw)
                    self.assertEqual(self._name(made), want[route][:31])


    def test_an_sws_gives_its_own_description(self):
        d = os.path.join(self.tmp, 'typed'); os.makedirs(d)
        sws = m.convert_tga_sequence(self.tgas, 8, d, '1080p50', log=self.q, write_log=False,
                                     description='FT SCORE', desk_description='Full time score, both teams')
        out = os.path.join(self.tmp, 'eif-typed'); os.makedirs(out)
        made = m.convert_sws_to_eif(sws, out, log=self.q, out_name='0001')
        self.assertEqual(self._name(made), 'FULL TIME SCORE, BOTH TEAMS')


class TestNumbersOnlySequences(unittest.TestCase):
    """A folder of frames named only with numbers is one sequence (a PC
    tester, 2026-10-28): 000.tga to 229.tga used to become sequences "0", "1"
    and "2", split at each hundred, because the first digit was taken as the
    sequence's name. Such a sequence is named after its folder."""

    # The rule as it was, to prove names with letters group exactly as before.
    OLD = re.compile(r'^(.+?)(?:[._-]?)(\d+)$')

    def _folder(self, names):
        d = tempfile.mkdtemp(prefix='GRAPHIC_')
        self.addCleanup(shutil.rmtree, d, True)
        for n in names:
            open(os.path.join(d, n), 'wb').close()
        return d

    def test_numbers_only_folder_is_one_sequence(self):
        d = self._folder([f'{i:03d}.tga' for i in range(230)])
        seqs = m._find_tga_sequences(d)
        self.assertEqual(len(seqs), 1, [b for b, _ in seqs])
        self.assertEqual(len(seqs[0][1]), 230)
        self.assertEqual(os.path.basename(seqs[0][1][0]), '000.tga')
        self.assertEqual(os.path.basename(seqs[0][1][-1]), '229.tga')

    def test_numbers_only_first_frame_finds_them_all(self):
        d = self._folder([f'{i:03d}.tga' for i in range(150)])
        files = m._tga_sequence_files(os.path.join(d, '000.tga'))
        self.assertEqual(len(files), 150)

    def test_numbers_only_named_after_its_folder(self):
        d = self._folder(['000.tga', '001.tga'])
        base = m._find_tga_sequences(d)[0][0]
        self.assertEqual(m._sequence_name(base, os.path.join(d, '000.tga')),
                         os.path.basename(d))

    def test_named_sequences_keep_their_name(self):
        for base, want in (('GRAPHIC_', 'GRAPHIC'), ('STING', 'STING'), ('clip.', 'clip')):
            self.assertEqual(m._sequence_name(base, '/x/FOLDER/f.tga'), want)

    def test_sonys_hash_separator_is_not_part_of_the_name(self):
        # 2.13.0 change list item 13 (David, 2026-11-24): Sony exports frames
        # as `CLIP#000000.tga` (XVS-9000, and inside an SCZ). The # belongs to
        # the numbering, so the sequence is "CLIP", not "CLIP#", in the list
        # and as an SWS's Name.
        d = self._folder([f'Goal Sting#{i:06d}.tga' for i in range(3)])
        base = m._find_tga_sequences(d)[0][0]
        self.assertEqual(m._sequence_name(base, os.path.join(d, 'Goal Sting#000000.tga')), 'Goal Sting')
        self.assertEqual(m._sequence_name('WIPE #', '/x/F/f.tga'), 'WIPE')

    def test_names_with_letters_group_as_before(self):
        names = ['STING0001', 'BUMPER1_100_0001', 'shot1_0001', 'A1', 'clip.0001',
                 'x-12', 'Lower_Third_00001', 'GRAPHIC_000', 'v2_final_010', 'B_0', 'a1b2c3']
        for n in names:
            with self.subTest(name=n):
                self.assertEqual(m._GENERIC_TGA_RE.match(n).groups(), self.OLD.match(n).groups())

    def test_numbers_beside_a_named_sequence_stay_apart(self):
        d = self._folder(['GRAPHIC_000.tga', 'GRAPHIC_001.tga', '000.tga', '001.tga'])
        seqs = sorted((b, len(f)) for b, f in m._find_tga_sequences(d))
        self.assertEqual(seqs, [('', 2), ('GRAPHIC', 2)])

    def test_a_lone_numbered_still_is_not_a_sequence(self):
        d = self._folder(['0230.tga'])
        self.assertEqual(m._find_tga_sequences(d), [])


import subprocess
import numpy as np
from PIL import Image


class TestPngSequences(unittest.TestCase):
    """Numbered PNGs are a sequence exactly as numbered TGAs are (David,
    2026-10-28, from a PC tester who found five numbered PNGs came in as five
    stills). The proof: a PNG sequence makes the SAME file as its TGA twin,
    the same pixels written as TGA, on every route (TGA sequences are proven
    on the desks). Each PNG kind is covered, because a PNG can be grey or
    palette, with or without transparency, and the engine's old alpha rule
    ('a' in pix_fmt) called "gray" and "pal8" keyed."""

    KINDS = ('rgba', 'rgb', 'grey', 'grey_alpha', 'palette', 'palette_alpha', 'rgb_trns',
             'grey16', 'rgba16')

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix='pngseq_')
        H, W = 1080, 1920
        yy, xx = np.mgrid[0:H, 0:W]
        cls.dirs = {}
        for kind in cls.KINDS:
            pdir = os.path.join(cls.root, kind, 'png')
            tdir = os.path.join(cls.root, kind, 'tga')
            os.makedirs(pdir); os.makedirs(tdir)
            for n in range(3):
                a = np.zeros((H, W, 4), np.uint8)
                a[..., 0] = (xx * 255 // W).astype(np.uint8)
                a[..., 1] = (yy * 255 // H).astype(np.uint8)
                a[..., 2] = 40 + 60 * n
                a[..., 3] = 0
                a[300 + 50 * n:700, 400:1500, 3] = 255
                a[700:760, 400:1500, 3] = 128
                rgba = Image.fromarray(a, 'RGBA')
                img = {'rgba': rgba,
                       'rgb': rgba.convert('RGB'),
                       'grey': rgba.convert('L'),
                       'grey_alpha': rgba.convert('LA'),
                       'palette': rgba.convert('RGB').quantize(colors=64),
                       'palette_alpha': rgba.quantize(colors=64, method=Image.Quantize.FASTOCTREE),
                       'rgb_trns': rgba.convert('RGB'),   # one colour made transparent
                       'grey16': None, 'rgba16': None,    # written below from exact values
                       }[kind]
                p = os.path.join(pdir, f'SEQ_{n + 1:03d}.png')
                if kind == 'rgb_trns':
                    img.save(p, transparency=tuple(int(v) for v in a[0, 0, :3]))
                elif kind == 'grey16':
                    grey8 = np.asarray(rgba.convert('L')).astype(np.uint16)
                    Image.fromarray(grey8 * 257).save(p)
                elif kind == 'rgba16':
                    # Exact 16-bit values (8-bit x 257). Letting ffmpeg convert
                    # an 8-bit PNG up changes them (0 became 7).
                    subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-y', '-f', 'rawvideo',
                                    '-pix_fmt', 'rgba64le', '-s', f'{W}x{H}', '-i', '-', '-pix_fmt', 'rgba64be', p],
                                   input=(a.astype(np.uint16) * 257).astype('<u2').tobytes(), check=True)
                else:
                    img.save(p)
                if kind == 'grey16':
                    twin = rgba.convert('L').convert('RGB')
                elif kind == 'rgba16':
                    twin = rgba
                else:
                    back = Image.open(p)
                    twin = back.convert('RGBA') if back.has_transparency_data else back.convert('RGB')
                twin.save(os.path.join(tdir, f'SEQ_{n + 1:03d}.tga'))
            cls.dirs[kind] = (pdir, tdir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, True)

    def _files(self, d, ext):
        return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(ext))

    # Finding them

    def test_numbered_pngs_are_one_sequence(self):
        pdir, _ = self.dirs['rgba']
        seqs = m._find_tga_sequences(pdir)
        self.assertEqual([(b, len(f)) for b, f in seqs], [('SEQ', 3)])
        self.assertTrue(all(f.endswith('.png') for f in seqs[0][1]))

    def test_first_png_finds_its_sequence(self):
        pdir, _ = self.dirs['rgba']
        files = m._tga_sequence_files(os.path.join(pdir, 'SEQ_001.png'))
        self.assertEqual([os.path.basename(f) for f in files], ['SEQ_001.png', 'SEQ_002.png', 'SEQ_003.png'])

    def test_pngs_and_tgas_of_one_name_stay_apart(self):
        d = tempfile.mkdtemp(prefix='mix_'); self.addCleanup(shutil.rmtree, d, True)
        pdir, tdir = self.dirs['rgb']
        for f in self._files(pdir, '.png') + self._files(tdir, '.tga'):
            shutil.copy(f, d)
        got = sorted((b, sorted({os.path.splitext(x)[1] for x in f}), len(f)) for b, f in m._find_tga_sequences(d))
        self.assertEqual(got, [('SEQ', ['.png'], 3), ('SEQ', ['.tga'], 3)])
        self.assertTrue(all(f.endswith('.tga') for f in m._tga_sequence_files(os.path.join(d, 'SEQ_001.tga'))))
        self.assertTrue(all(f.endswith('.png') for f in m._tga_sequence_files(os.path.join(d, 'SEQ_001.png'))))

    def test_a_lone_png_is_still_a_still(self):
        d = tempfile.mkdtemp(prefix='lone_'); self.addCleanup(shutil.rmtree, d, True)
        shutil.copy(self._files(self.dirs['rgba'][0], '.png')[0], d)
        self.assertEqual(m._find_tga_sequences(d), [])
        items, _t, _a, has_seq = m._scan_folder_unified(d)
        self.assertEqual([i['type'] for i in items], ['still'])
        self.assertFalse(has_seq)

    def test_folder_scan_offers_the_sequence_not_its_frames(self):
        items, _t, _a, has_seq = m._scan_folder_unified(self.dirs['rgba'][0])
        self.assertEqual([(i['type'], len(i.get('files', []))) for i in items], [('tga_seq', 3)])
        self.assertTrue(has_seq)

    # Knowing whether there is a key

    def test_key_is_seen_only_where_there_is_one(self):
        want = {'rgba': True, 'rgb': False, 'grey': False, 'grey_alpha': True,
                'palette': False, 'palette_alpha': True, 'rgb_trns': True,
                'grey16': False, 'rgba16': True}
        for kind, keyed in want.items():
            with self.subTest(kind=kind):
                first = self._files(self.dirs[kind][0], '.png')[0]
                self.assertEqual(m.get_video_info(first)['has_alpha'], keyed)

    # The same file as its TGA twin, on every route

    # 16-bit RGBA goes to ffmpeg with its precision, as in 2.7.0, so it is
    # held to its 8-bit twin within that precision (measured: 5 of 1023)
    # rather than byte for byte. Every other kind must be identical.
    PRECISE = ('rgba16',)

    @staticmethod
    def _sws_decoded(path):
        h = m.SWSHeader(path); raw = open(path, 'rb').read(); ps = h.plane_size
        planes = []
        for i in range((len(raw) - h.data_offset) // ps):
            yuv = m._v210_plane_to_yuv(raw[h.data_offset + i * ps:h.data_offset + (i + 1) * ps], 1920, 1080, 1)[0]
            planes.append([np.asarray(c, dtype=int) for c in yuv])
        return planes

    def _sws_close(self, a, b, kind):
        pa, pb = self._sws_decoded(a), self._sws_decoded(b)
        self.assertEqual(len(pa), len(pb), f'{kind}: a key plane is missing or extra')
        worst = max(int(np.abs(x - y).max()) for p, q in zip(pa, pb) for x, y in zip(p, q))
        self.assertLessEqual(worst, 5, f'{kind}: {worst} of 1023 from its 8-bit twin')

    @staticmethod
    def _sws_body(path):
        b = bytearray(open(path, 'rb').read())
        for off, n in ((0x20, 0x40), (0x148, 0x40)):   # source filename; two timestamps
            b[off:off + n] = bytes(n)
        return bytes(b)

    def test_sws_same_as_tga_twin(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                outs = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    out = tempfile.mkdtemp(prefix='sws_'); self.addCleanup(shutil.rmtree, out, True)
                    m.convert_tga_sequence(self._files(d, ext), 7, out, video_standard='1080p50',
                                           log=lambda *a: None, write_log=False)
                    outs.append(os.path.join(out, '7.SWS'))
                if kind in self.PRECISE:
                    self._sws_close(outs[0], outs[1], kind)
                else:
                    self.assertTrue(self._sws_body(outs[0]) == self._sws_body(outs[1]),
                                    f'{kind}: the PNG sequence made a different SWS')

    def test_stills_same_as_tga_twin(self):
        # One PNG on its own is a still (Kahuna SWS only), read by another
        # route. In 2.7.0 grey, palette, palette-with-transparency and 16-bit
        # grey stills failed to convert, and a grey-with-alpha still's key edges sat a pixel out.
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                outs = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    out = tempfile.mkdtemp(prefix='still_'); self.addCleanup(shutil.rmtree, out, True)
                    m.convert_still(self._files(d, ext)[0], 9, out, video_standard='1080p50', log=lambda *a: None)
                    outs.append(os.path.join(out, '9.SWS'))
                if kind in self.PRECISE:
                    self._sws_close(outs[0], outs[1], kind)
                else:
                    self.assertTrue(self._sws_body(outs[0]) == self._sws_body(outs[1]),
                                    f'{kind}: the PNG still made a different SWS')

    def test_eif_same_as_tga_twin(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                outs = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    out = tempfile.mkdtemp(prefix='eif_'); self.addCleanup(shutil.rmtree, out, True)
                    made = m.convert_tga_seq_to_eif(self._files(d, ext), out, 'SEQ', 50.0,
                                                    log=lambda *a: None, out_name='0001.eif')
                    outs.append(open(made, 'rb').read())
                self.assertTrue(outs[0] == outs[1], f'{kind}: the PNG sequence made a different EIF')

    def test_eif_clear_frames_same_as_tga_twin(self):
        # A clear frame is transparent when the frames have a key, black when
        # not; a palette PNG's key was missed, so its clear frame was black.
        for kind in ('palette_alpha', 'rgb_trns', 'grey_alpha', 'palette', 'rgba16', 'grey16'):
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                outs = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    out = tempfile.mkdtemp(prefix='eifc_'); self.addCleanup(shutil.rmtree, out, True)
                    made = m.convert_tga_seq_to_eif(self._files(d, ext), out, 'SEQ', 50.0, log=lambda *a: None,
                                                    out_name='0001.eif', clear_frames='both')
                    outs.append(open(made, 'rb').read())
                self.assertTrue(outs[0] == outs[1], f'{kind}: clear frames differ from the TGA twin')

    def test_mov_same_pictures_as_tga_twin(self):
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                frames = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    out = tempfile.mkdtemp(prefix='mov_'); self.addCleanup(shutil.rmtree, out, True)
                    made = m.convert_tga_seq_to_mov(self._files(d, ext), out, 'SEQ', 50.0, log=lambda *a: None)
                    frames.append(subprocess.run([ffmpeg, '-v', 'error', '-i', made, '-f', 'rawvideo',
                                                  '-pix_fmt', 'rgba64le', '-'],
                                                 capture_output=True, stdin=subprocess.DEVNULL).stdout)
                self.assertTrue(frames[0] and len(frames[0]) == len(frames[1]), f'{kind}: no MOV, or a different size')
                if kind in self.PRECISE:
                    worst = int(np.abs(np.frombuffer(frames[0], '<u2').astype(int)
                                       - np.frombuffer(frames[1], '<u2').astype(int)).max())
                    # ProRes 4444 is 12-bit, so a 16-bit source keeps more of its
                    # precision than in SWS (measured 489 of 65535): two 8-bit steps.
                    self.assertLessEqual(worst, 2 * 257, f'{kind}: {worst} of 65535 from its 8-bit twin')
                else:
                    self.assertTrue(frames[0] == frames[1], f'{kind}: the PNG sequence made different MOV pictures')

    def test_tga_outputs_read_the_same_pictures(self):
        # K-Frame TGA, Sony TGA and TGA Sequence read their frames through
        # _tga_input_args (in the bridge), so it must decode a PNG to exactly
        # what it decodes the TGA twin to.
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                pdir, tdir = self.dirs[kind]
                raw = []
                for d, ext in ((pdir, '.png'), (tdir, '.tga')):
                    tmp = tempfile.mkdtemp(prefix='in_'); self.addCleanup(shutil.rmtree, tmp, True)
                    cmd = [ffmpeg, '-v', 'error'] + m._tga_input_args(self._files(d, ext), tmp) + \
                          ['-f', 'rawvideo', '-pix_fmt', 'rgba', '-']
                    raw.append(subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL).stdout)
                self.assertTrue(raw[0] and len(raw[0]) == len(raw[1]), f'{kind}: not decoded')
                if kind in self.PRECISE:
                    worst = int(np.abs(np.frombuffer(raw[0], np.uint8).astype(int)
                                       - np.frombuffer(raw[1], np.uint8).astype(int)).max())
                    self.assertLessEqual(worst, 1, f'{kind}: {worst} of 255 from its 8-bit twin')
                else:
                    self.assertTrue(raw[0] == raw[1], f'{kind}: decoded differently')



class TestPsF(unittest.TestCase):
    """A progressive source at an interlaced standard's FRAME rate (25p to
    1080i50) is kept frame for frame, both fields of each frame from the same
    picture (PsF), at the right speed and length. It was refused with an error
    a PC tester could not read (2026-10-28; decision 67). Measured on the files:
    frame count, standard, both fields equal, order kept, sound length kept."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='psf_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        cls.clip = os.path.join(cls.tmp, 'GREYS25.mov')
        # 10 frames at 25p, frame N a flat grey of 30 + 20N, and 0.4 s of sound.
        subprocess.run([ffmpeg, '-v', 'error', '-y',
                        '-f', 'lavfi', '-i', "color=c=black:s=1920x1080:r=25,format=gray,geq=lum='30+20*N'",
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                        '-frames:v', '10', '-t', '0.4', '-c:v', 'prores_ks', '-pix_fmt', 'yuv422p10le',
                        '-c:a', 'pcm_s24le', cls.clip], check=True, stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _out(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        return d

    @staticmethod
    def _frames(path):
        h = m.SWSHeader(path); raw = open(path, 'rb').read(); ps = h.plane_size
        return h, [m._v210_plane_to_yuv(raw[h.data_offset + i * ps:h.data_offset + (i + 1) * ps],
                                        1920, 1080, 1)[0][..., 0] for i in range(h.frame_count)]

    def _check_psf(self, path, what):
        h, frames = self._frames(path)
        self.assertEqual(h.frame_count, 10, f'{what}: {h.frame_count} frames, wanted 10 (25p kept frame for frame)')
        self.assertEqual(h.standard, '1080i/50')
        self.assertEqual(h.fps, 25.0)
        means = []
        for n, y in enumerate(frames):
            # Both fields from one picture: the top field's lines equal the bottom's.
            self.assertTrue(np.array_equal(y[0::2], y[1::2]), f'{what}: frame {n} has two different fields')
            means.append(float(y.mean()))
        self.assertEqual(means, sorted(means), f'{what}: frames out of order')
        self.assertEqual(len(set(round(v) for v in means)), 10, f'{what}: frames repeated or merged')
        return h

    def test_clip_25p_to_1080i50_sws(self):
        out = self._out()
        m.convert_clip(self.clip, 1, out, video_standard='1080i50', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        h = self._check_psf(os.path.join(out, '1.SWS'), 'clip to SWS')
        self.assertTrue(h.has_audio)
        samples = struct.unpack_from('>I', open(os.path.join(out, '1.SWS'), 'rb').read(512), 0x1C0)[0]
        self.assertEqual(samples, 19200, 'the 0.4 s of sound is kept whole')

    def test_sws_1080p25_to_1080i50(self):
        src = self._out()
        m.convert_clip(self.clip, 1, src, video_standard='1080p25', include_audio=True,
                       split_fat32=False, log=lambda *a: None)
        out = self._out()
        made = m.convert_sws_to_sws(os.path.join(src, '1.SWS'), 2, out, '1080i50',
                                    split_fat32=False, log=lambda *a: None)
        self._check_psf(made, 'SWS to SWS')
        a = open(os.path.join(src, '1.SWS'), 'rb').read(); b = open(made, 'rb').read()
        ha, hb = m.SWSHeader(os.path.join(src, '1.SWS')), m.SWSHeader(made)
        self.assertEqual(a[ha.data_offset:ha.data_offset + 10 * ha.plane_size],
                         b[hb.data_offset:hb.data_offset + 10 * hb.plane_size],
                         'SWS to SWS: the pictures are not passed through unchanged')

    def test_still_refuses_other_rates(self):
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        clip24 = os.path.join(self.tmp, 'C24.mov')
        subprocess.run([ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=gray:s=1920x1080:r=24',
                        '-frames:v', '4', '-c:v', 'prores_ks', '-pix_fmt', 'yuv422p10le', clip24],
                       check=True, stdin=subprocess.DEVNULL)
        with self.assertRaisesRegex(ValueError, 'does not do frame-rate standards'):
            m.convert_clip(clip24, 1, self._out(), video_standard='1080i50', split_fat32=False, log=lambda *a: None)


class TestTgaRate(unittest.TestCase):
    """The TGA rate (decision 67): how many TGAs make one second. 'field' (50)
    and 'interlaced' (25i) are the old switch off and on, unchanged; 'frame'
    (25p) is new: one TGA per frame for an interlaced desk (PsF) or a 25p one,
    each TGA twice for a 50p one. K-Frame EIF now weaves 'field' for an
    interlaced desk, as SWS always has (it played a 50p render at half speed).
    Measured on the files against references made the proven way."""

    N = 6

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='tgarate_')
        cls.src = os.path.join(cls.tmp, 'src'); os.makedirs(cls.src)
        cls.dup = os.path.join(cls.tmp, 'dup'); os.makedirs(cls.dup)
        yy, xx = np.mgrid[0:1080, 0:1920]
        for n in range(cls.N):
            a = np.zeros((1080, 1920, 3), np.uint8)
            a[...] = 30 + 30 * n                         # each frame its own grey
            a[(yy // 8) % 2 == 1] += 5                   # fine detail a deinterlacer would soften
            p = os.path.join(cls.src, f'R_{n + 1:04d}.tga')
            Image.fromarray(a, 'RGB').save(p)
            for r in range(2):                           # the "each frame twice" reference
                shutil.copy(p, os.path.join(cls.dup, f'D_{2 * n + r + 1:04d}.tga'))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _files(self, d):
        return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith('.tga'))

    def _sws(self, files, std, **kw):
        out = tempfile.mkdtemp(dir=self.tmp)
        m.convert_tga_sequence(files, 1, out, video_standard=std, log=lambda *a: None, write_log=False, **kw)
        p = os.path.join(out, '1.SWS'); h = m.SWSHeader(p); raw = open(p, 'rb').read()
        return h, raw[h.data_offset:h.data_offset + h.frame_count * h.plane_size]

    def test_field_and_interlaced_are_the_old_switch(self):
        for std in ('1080i50', '1080p50', '1080p25'):
            for rate, old in (('field', False), ('interlaced', True)):
                with self.subTest(std=std, rate=rate):
                    self.assertEqual(self._sws(self._files(self.src), std, source_rate=rate)[1],
                                     self._sws(self._files(self.src), std, source_interlaced=old)[1])

    def test_frame_rate_on_an_interlaced_desk_is_psf(self):
        h, body = self._sws(self._files(self.src), '1080i50', source_rate='frame')
        self.assertEqual(h.frame_count, self.N)
        self.assertEqual(body, self._sws(self._files(self.src), '1080i50', source_interlaced=True)[1])

    def test_frame_rate_on_a_50p_desk_shows_each_tga_twice(self):
        h, body = self._sws(self._files(self.src), '1080p50', source_rate='frame')
        self.assertEqual(h.frame_count, 2 * self.N)
        # The reference: every TGA really there twice, converted the proven way.
        self.assertEqual(body, self._sws(self._files(self.dup), '1080p50', source_interlaced=False)[1])

    def test_frame_rate_on_a_25p_desk_is_one_each(self):
        h, body = self._sws(self._files(self.src), '1080p25', source_rate='frame')
        self.assertEqual(h.frame_count, self.N)
        self.assertEqual(body, self._sws(self._files(self.src), '1080p25', source_interlaced=False)[1])

    # K-Frame EIF

    def _eif(self, files, fps, **kw):
        out = tempfile.mkdtemp(dir=self.tmp)
        made = m.convert_tga_seq_to_eif(files, out, 'R', fps, log=lambda *a: None, out_name='0001', **kw)
        hdr = m.EIFHeader(made)
        raw = open(made, 'rb').read(); u = m._EIF_UNIT_BYTES
        start = hdr.video_start
        frames = [np.asarray(m._decode_eif_frame_rgba(raw[start + i * 3 * u:start + i * 3 * u + u],
                                           raw[start + i * 3 * u + u:start + i * 3 * u + 2 * u],
                                           raw[start + i * 3 * u + 2 * u:start + (i + 1) * 3 * u]))
                  for i in range(hdr.frame_count)]
        return hdr, frames

    @staticmethod
    def _grey(rows):
        return int(np.median(np.asarray(rows)[..., 0]))

    def test_eif_field_rate_weaves_for_an_interlaced_desk(self):
        src_greys = [self._grey(np.asarray(Image.open(f))[0::16]) for f in self._files(self.src)]
        hdr, frames = self._eif(self._files(self.src), 25.0, source_rate='field', interlaced_out=True)
        self.assertEqual(hdr.frame_count, self.N // 2)
        self.assertEqual(hdr.fps, 25.0)
        for k, f in enumerate(frames):
            # Top field (even lines) from TGA 2k, bottom field (odd lines) from 2k+1.
            self.assertAlmostEqual(self._grey(f[0::16]), src_greys[2 * k], delta=2, msg=f'frame {k} top field')
            self.assertAlmostEqual(self._grey(f[1::16]), src_greys[2 * k + 1], delta=2, msg=f'frame {k} bottom field')

    def test_eif_field_rate_on_a_progressive_desk_is_as_before(self):
        a = self._eif(self._files(self.src), 50.0, source_rate='field', interlaced_out=False)
        b = self._eif(self._files(self.src), 50.0)
        self.assertEqual(a[0].frame_count, self.N)
        self.assertTrue(all(np.array_equal(x, y) for x, y in zip(a[1], b[1])))

    def test_eif_frame_rate_on_a_50p_desk_shows_each_tga_twice(self):
        hdr, frames = self._eif(self._files(self.src), 50.0, source_rate='frame', interlaced_out=False)
        ref = self._eif(self._files(self.dup), 50.0)[1]
        self.assertEqual(hdr.frame_count, 2 * self.N)
        self.assertTrue(all(np.array_equal(x, y) for x, y in zip(frames, ref)))

    def test_eif_interlaced_and_frame_rate_at_25_are_as_before(self):
        before = self._eif(self._files(self.src), 25.0, source_interlaced=True)[1]
        for rate in ('interlaced', 'frame'):
            with self.subTest(rate=rate):
                hdr, frames = self._eif(self._files(self.src), 25.0, source_rate=rate, interlaced_out=True)
                self.assertEqual(hdr.frame_count, self.N)
                self.assertTrue(all(np.array_equal(x, y) for x, y in zip(frames, before)))


class TestFitOnFrame(unittest.TestCase):
    """Where a picture that is not 16:9 sits in a 1920x1080 frame (decision
    68.2): judged by its shape on screen (sample aspect included, so
    anamorphic 16:9 still fills); a still or sequence at its own size when it
    fits (whole=True), a clip fitted; centred, on even rows and columns."""

    def test_sixteen_nine_fills_as_before(self):
        for w, h, sar in ((1920, 1080, 1), (1280, 720, 1), (3840, 2160, 1),
                          (1440, 1080, 4 / 3), (720, 576, 64 / 45), (1920, 1088, 1)):
            for whole in (True, False):
                with self.subTest(w=w, h=h, sar=sar, whole=whole):
                    self.assertIsNone(m._fit_on_frame(w, h, sar, whole=whole))

    def test_stills_and_sequences_centred_at_their_own_size(self):
        self.assertEqual(m._fit_on_frame(608, 32, whole=True), (608, 32, 656, 524))
        self.assertEqual(m._fit_on_frame(200, 200, whole=True), (200, 200, 860, 440))
        self.assertEqual(m._fit_on_frame(607, 33, whole=True), (607, 33, 656, 522))   # odd: no resize

    def test_too_big_is_shrunk_to_fit(self):
        self.assertEqual(m._fit_on_frame(1080, 1920, whole=True), (608, 1080, 656, 0))
        self.assertEqual(m._fit_on_frame(4000, 1000, whole=True), (1920, 480, 0, 300))

    def test_clips_are_fitted(self):
        self.assertEqual(m._fit_on_frame(720, 576, 16 / 15), (1440, 1080, 240, 0))
        self.assertEqual(m._fit_on_frame(640, 480), (1440, 1080, 240, 0))
        self.assertEqual(m._fit_on_frame(1080, 1920), (608, 1080, 656, 0))
        self.assertEqual(m._fit_on_frame(608, 32), (1920, 102, 0, 488))

    def test_always_inside_the_frame_on_even_rows(self):
        for w in (1, 33, 200, 607, 1919, 1921, 5000):
            for h in (1, 31, 200, 1079, 1081, 3000):
                for whole in (True, False):
                    fit = m._fit_on_frame(w, h, whole=whole)
                    if fit is None:
                        continue
                    sw, sh, x, y = fit
                    with self.subTest(w=w, h=h, whole=whole):
                        self.assertTrue(0 < sw <= 1920 and 0 < sh <= 1080)
                        self.assertTrue(x + sw <= 1920 and y + sh <= 1080)
                        self.assertEqual((x % 2, y % 2), (0, 0))


class TestFitRoutes(unittest.TestCase):
    """Decision 68.2 on the files: a picture that is not 16:9 is placed in the
    1920x1080 frame, not stretched, on every route that forces the frame; its
    key moves with it; around a picture with a key is clear, around one
    without is black with no key added; 16:9 (anamorphic too) still fills.
    Measured by where the picture is in the decoded output."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='fit_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')

        def card(w, h, alpha=True):
            a = np.zeros((h, w, 4), np.uint8); a[..., :3] = 160; a[..., 3] = 255
            return Image.fromarray(a, 'RGBA' if alpha else 'RGBA').convert('RGBA' if alpha else 'RGB')
        cls.p = {}
        for name, (w, h, alpha) in {'strip_key': (608, 32, True), 'square_plain': (200, 200, False)}.items():
            cls.p[name] = os.path.join(cls.tmp, f'{name}.png'); card(w, h, alpha).save(cls.p[name])
        for name, (w, h, alpha) in {'seqkey': (608, 32, True), 'seqplain': (200, 200, False)}.items():
            d = os.path.join(cls.tmp, name); os.makedirs(d)
            for n in range(2):
                card(w, h, alpha).save(os.path.join(d, f'{name.upper()}_{n + 1:04d}.tga'))
            cls.p[name] = sorted(os.path.join(d, f) for f in os.listdir(d))

        def clip(name, w, h, sar='1', alpha=False):
            f = os.path.join(cls.tmp, name + '.png'); card(w, h, True).save(f)
            out = os.path.join(cls.tmp, name + '.mov')
            subprocess.run([ffmpeg, '-v', 'error', '-y', '-loop', '1', '-framerate', '50', '-i', f, '-frames:v', '4',
                            '-vf', f'setsar={sar}', '-c:v', 'prores_ks', '-profile:v', '4' if alpha else '3',
                            '-pix_fmt', 'yuva444p10le' if alpha else 'yuv422p10le', out],
                           check=True, stdin=subprocess.DEVNULL)
            cls.p[name] = out
        clip('vga', 640, 480); clip('sd43', 720, 576, '16/15'); clip('hdv', 1440, 1080, '4/3')
        clip('stripclip_key', 608, 32, alpha=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _out(self):
        return tempfile.mkdtemp(dir=self.tmp)

    @staticmethod
    def _box(mask):
        ys, xs = np.nonzero(mask)
        return (int(xs.min()), int(ys.min()), int(xs.max()) + 1 - int(xs.min()), int(ys.max()) + 1 - int(ys.min())) \
            if len(xs) else None

    def _sws(self, path):
        h = m.SWSHeader(path); raw = open(path, 'rb').read(); ps = h.plane_size
        fill = m._v210_plane_to_yuv(raw[h.data_offset:h.data_offset + ps], 1920, 1080, 1)[0][..., 0]
        key = (m._v210_plane_to_yuv(raw[h.data_offset + h.frame_count * ps:h.data_offset + (h.frame_count + 1) * ps],
                                    1920, 1080, 1)[0][..., 0] if h.has_key else None)
        return fill, key

    def _eif(self, path):
        h = m.EIFHeader(path); u = m._EIF_UNIT_BYTES; raw = open(path, 'rb').read()[h.video_start:h.video_start + 3 * u]
        return np.asarray(m._decode_eif_frame_rgba(raw[:u], raw[u:2 * u], raw[2 * u:]))

    def test_still_with_key_is_centred_on_clear(self):
        out = self._out()
        m.convert_still(self.p['strip_key'], 1, out, video_standard='1080p50', log=lambda *a: None)
        fill, key = self._sws(os.path.join(out, '1.SWS'))
        self.assertEqual(self._box(key > 500), (656, 524, 608, 32), 'the key')
        self.assertEqual(self._box(fill > 300), (656, 524, 608, 32), 'the picture')

    def test_still_without_key_is_centred_on_black_with_no_key(self):
        out = self._out()
        m.convert_still(self.p['square_plain'], 1, out, video_standard='1080p50', log=lambda *a: None)
        fill, key = self._sws(os.path.join(out, '1.SWS'))
        self.assertIsNone(key, 'a picture without a key gets no key')
        self.assertEqual(self._box(fill > 300), (860, 440, 200, 200))
        self.assertLess(float(fill[:400].max()), 70, 'black around it')

    def test_clips_are_fitted_and_anamorphic_still_fills(self):
        for name, want in (('vga', (240, 0, 1440, 1080)), ('sd43', (240, 0, 1440, 1080)), ('hdv', (0, 0, 1920, 1080))):
            with self.subTest(clip=name):
                out = self._out()
                m.convert_clip(self.p[name], 1, out, video_standard='1080p50', split_fat32=False, log=lambda *a: None)
                fill, _ = self._sws(os.path.join(out, '1.SWS'))
                box = self._box(fill > 300)
                self.assertTrue(all(abs(a - b) <= 2 for a, b in zip(box, want)), f'{name}: {box}, wanted {want}')

    def test_sequence_with_key_is_centred_on_clear_in_sws_and_eif(self):
        out = self._out()
        m.convert_tga_sequence(self.p['seqkey'], 1, out, video_standard='1080p50', log=lambda *a: None, write_log=False)
        fill, key = self._sws(os.path.join(out, '1.SWS'))
        self.assertEqual(self._box(key > 500), (656, 524, 608, 32))
        made = m.convert_tga_seq_to_eif(self.p['seqkey'], self._out(), 'K', 50.0, log=lambda *a: None, out_name='0001')
        f = self._eif(made)
        self.assertEqual(self._box(f[..., 3] > 128), (656, 524, 608, 32), 'EIF key')
        self.assertEqual(int(f[:400, :, 3].max()), 0, 'EIF clear around it')

    def test_sequence_without_key_in_eif_is_on_opaque_black(self):
        made = m.convert_tga_seq_to_eif(self.p['seqplain'], self._out(), 'P', 50.0, log=lambda *a: None, out_name='0001')
        f = self._eif(made)
        self.assertEqual(self._box(f[..., :3].mean(-1) > 100), (860, 440, 200, 200))
        self.assertEqual(int(f[..., 3].min()), 255, 'no key added: opaque everywhere')

    def test_clip_to_eif_is_fitted(self):
        made = m.convert_clip_to_eif(self.p['vga'], self._out(), log=lambda *a: None, out_name='0001')
        box = self._box(self._eif(made)[..., :3].mean(-1) > 100)
        self.assertTrue(all(abs(a - b) <= 2 for a, b in zip(box, (240, 0, 1440, 1080))), box)

    def test_clip_to_tga_keyed_and_plain(self):
        for name, target, keyed in (('stripclip_key', m.HULA_TARGET_KFRAME_TGA, True),
                                    ('vga', m.HULA_TARGET_SONY_TGA, False)):
            with self.subTest(clip=name, target=target):
                out = self._out()
                m._hula_convert_mov_to_tga(self.p[name], out, target, '1080p50', clip_name='ABCD', log=lambda *a: None)
                tga = sorted(glob_tgas(out))[0]
                a = np.asarray(Image.open(tga).convert('RGBA'))
                self.assertEqual(a.shape[:2], (1080, 1920))
                if keyed:
                    box = self._box(a[..., 3] > 128)
                    self.assertTrue(abs(box[2] - 1920) <= 2 and abs(box[3] - 102) <= 2, box)
                    self.assertEqual(int(a[:300, :, 3].max()), 0, 'clear around a keyed clip')
                else:
                    box = self._box(a[..., :3].mean(-1) > 100)
                    self.assertTrue(all(abs(p - q) <= 2 for p, q in zip(box, (240, 0, 1440, 1080))), box)
                    self.assertEqual(int(a[..., 3].min()), 255, 'no key added to a clip without one')


def glob_tgas(folder):
    return [os.path.join(r, f) for r, _d, fs in os.walk(folder) for f in fs if f.lower().endswith('.tga')]


class TestSeparateKey(unittest.TestCase):
    """Decision 68.3: a fill and a key that live apart are merged into one
    keyed source, which the ordinary routes then convert. Measured on the
    converted SWS against the same fill converted with no key: the fill's
    picture must be byte for byte the same, and the key read by brightness
    (black clear 64, white solid 940, grey between), on every frame."""

    W, H, N = 320, 180, 4

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='sepkey_')
        cls.ffmpeg = m._get_ffmpeg_path('ffmpeg')
        W, H, N = cls.W, cls.H, cls.N

        def run(*args):
            subprocess.run([cls.ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        src = f'testsrc2=s={W}x{H}:r=25:d={N / 25}'
        cls.p = {}
        cls.p['clip'] = os.path.join(cls.tmp, 'FILL.mov')
        run('-f', 'lavfi', '-i', src, '-f', 'lavfi', '-i', f'sine=f=440:d={N / 25}:sample_rate=48000',
            '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le', '-c:a', 'pcm_s24le',
            '-shortest', cls.p['clip'])
        cls.p['tagged'] = os.path.join(cls.tmp, 'TAGGED.mov')
        run('-f', 'lavfi', '-i', src, '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le',
            '-color_range', 'tv', '-colorspace', 'bt709', '-color_primaries', 'bt709',
            '-color_trc', 'bt709', cls.p['tagged'])
        cls.p['interlaced'] = os.path.join(cls.tmp, 'INTER.mov')
        run('-f', 'lavfi', '-i', src, '-vf', 'setfield=tff', '-c:v', 'prores_ks', '-profile:v', '3',
            '-flags', '+ildct+ilme', '-field_order', 'tt', '-pix_fmt', 'yuv422p10le', cls.p['interlaced'])
        cls.p['hdv'] = os.path.join(cls.tmp, 'HDV.mov')
        run('-f', 'lavfi', '-i', f'testsrc2=s=240x180:r=25:d={N / 25}', '-vf', 'setsar=4/3',
            '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le', cls.p['hdv'])

        # The key: black, white and mid grey in thirds, drawn exactly.
        band = np.zeros((H, W, 3), np.uint8)
        band[:, W // 3:2 * W // 3] = 255
        band[:, 2 * W // 3:] = 128
        cls.key_rgb = band
        kd = os.path.join(cls.tmp, 'KEYSEQ'); os.makedirs(kd)
        for n in range(N):
            Image.fromarray(band, 'RGB').save(os.path.join(kd, f'K_{n + 1:04d}.tga'))
        cls.p['keyseq'] = sorted(os.path.join(kd, f) for f in os.listdir(kd))
        cls.p['keystill'] = os.path.join(cls.tmp, 'KEY.png')
        Image.fromarray(band, 'RGB').save(cls.p['keystill'])
        cls.p['keyclip'] = os.path.join(cls.tmp, 'KEY.mov')
        run('-framerate', '25', '-i', os.path.join(kd, 'K_%04d.tga'), '-c:v', 'prores_ks',
            '-profile:v', '3', '-pix_fmt', 'yuv422p10le', cls.p['keyclip'])
        cls.p['key43'] = os.path.join(cls.tmp, 'KEY43.png')
        Image.fromarray(band[:, :240], 'RGB').save(cls.p['key43'])

        # A fill sequence: a moving picture with a key of its own that is
        # fully CLEAR, so a separate key replacing it shows.
        fd = os.path.join(cls.tmp, 'FILLSEQ'); os.makedirs(fd)
        run('-f', 'lavfi', '-i', src, '-pix_fmt', 'rgb24', os.path.join(fd, 'raw_%04d.png'))
        for n in range(N):
            rgb = np.asarray(Image.open(os.path.join(fd, f'raw_{n + 1:04d}.png')).convert('RGB'))
            rgba = np.dstack([rgb, np.zeros((H, W), np.uint8)])
            Image.fromarray(rgba, 'RGBA').save(os.path.join(fd, f'LOGO_{n + 1:04d}.tga'))
            os.remove(os.path.join(fd, f'raw_{n + 1:04d}.png'))
        cls.p['seq'] = sorted(os.path.join(fd, f) for f in os.listdir(fd))
        # The same pictures with no key at all, the reference.
        pd = os.path.join(cls.tmp, 'PLAINSEQ'); os.makedirs(pd)
        for f in cls.p['seq']:
            Image.open(f).convert('RGB').save(os.path.join(pd, os.path.basename(f)))
        cls.p['plainseq'] = sorted(os.path.join(pd, f) for f in os.listdir(pd))
        # 16-bit PNG frames.
        d16 = os.path.join(cls.tmp, 'DEEP'); os.makedirs(d16)
        run('-f', 'lavfi', '-i', src, '-pix_fmt', 'rgb48be', os.path.join(d16, 'D_%04d.png'))
        cls.p['deep'] = sorted(os.path.join(d16, f) for f in os.listdir(d16))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def _sws(self, folder):
        path = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith('.SWS')][0]
        h = m.HulaSWSHeader(path)
        with m.open_sws(path) as fh:
            fh.seek(h.data_offset)
            fill = fh.read(h.plane_size * h.frame_count)
            key = fh.read(h.plane_size * h.frame_count) if h.has_key else None
        return h, fill, key

    def _bands(self, h, key, frame):
        """Key Y at the middle of the black, white and grey thirds."""
        k = m._v210_plane_to_yuv(key[frame * h.plane_size:(frame + 1) * h.plane_size],
                                 h.width, h.height, 1)[0][..., 0]
        return [int(round(float(k[540, x]))) for x in (320, 960, 1600)]

    def _check(self, kind, fill, files, key, key_files, convert, plain=None, plain_files=None,
               white=(939, 941)):
        a, b = self._dir(), self._dir()
        convert(plain or fill, plain_files or files, a)
        merged = m.merge_separate_key(kind, fill, files, key, key_files, self._dir(), log=lambda *x: None)
        convert(merged['path'], merged['files'], b)
        h1, f1, _ = self._sws(a)
        h2, f2, k2 = self._sws(b)
        self.assertEqual(h1.frame_count, h2.frame_count)
        self.assertTrue(f1 == f2, 'the fill must come through byte for byte')
        self.assertIsNotNone(k2, 'the keyed SWS must have a key plane')
        for frame in (0, h2.frame_count - 1):
            black, whiteval, grey = self._bands(h2, k2, frame)
            self.assertEqual(black, 64, f'frame {frame}: black is clear')
            self.assertTrue(white[0] <= whiteval <= white[1], f'frame {frame}: white is solid, got {whiteval}')
            self.assertLessEqual(abs(grey - (64 + round(128 / 255 * 876))), 4, f'frame {frame}: grey between')
        return merged

    def _clip(self, p, f, d):
        m.convert_clip(p, 1, d, video_standard='1080p50', log=lambda *x: None)

    def _seq(self, p, f, d):
        m.convert_tga_sequence(f, 1, d, '1080p50', True, False, lambda *x: None, write_log=False)

    def test_clip_fill_with_each_kind_of_key(self):
        for key, files in ((self.p['keyclip'], None), (self.p['keyseq'][0], self.p['keyseq']),
                           (self.p['keystill'], None)):
            with self.subTest(key=os.path.basename(key)):
                self._check('clip', self.p['clip'], None, key, files, self._clip)

    def test_clip_with_no_pixel_shape_recorded(self):
        # A clip made from frames often records no pixel shape (SAR 0:1).
        # The key was given 1:1, and ffmpeg refused to merge the two: every
        # such clip failed with exit status 234 (David, 2026-10-28).
        frames = os.path.join(self.tmp, 'NOSAR')
        os.makedirs(frames, exist_ok=True)
        for n in range(self.N):
            Image.fromarray(np.full((self.H, self.W, 3), 90 + n * 20, np.uint8), 'RGB').save(
                os.path.join(frames, f'F_{n + 1:04d}.tga'))
        clip = os.path.join(self.tmp, 'NOSAR.mov')
        subprocess.run([self.ffmpeg, '-v', 'error', '-y', '-framerate', '25', '-i',
                        os.path.join(frames, 'F_%04d.tga'), '-c:v', 'prores_ks', '-profile:v', '3',
                        '-pix_fmt', 'yuv422p10le', clip], check=True, stdin=subprocess.DEVNULL)
        self.assertEqual(m._first_video_stream(clip).get('sample_aspect_ratio', '0:1'), '0:1',
                         'the fixture must record no pixel shape')
        self._check('clip', clip, None, self.p['keyclip'], None, self._clip)

    def test_one_frame_key_keys_every_frame(self):
        # The merge stopped after the first frame before the key was looped.
        self._check('clip', self.p['clip'], None, self.p['keyseq'][0], self.p['keyseq'][:1], self._clip)
        self._check('sequence', self.p['seq'][0], self.p['seq'], self.p['keystill'], None, self._seq,
                    plain=self.p['plainseq'][0], plain_files=self.p['plainseq'])

    def test_fill_tagged_video_range_and_709(self):
        # Tagged differently from the fill, the key was converted to match
        # before merging, and black came out 119 in the SWS. White may read up
        # to 943, as it does for any keyed ProRes 4444 tagged this way today.
        self._check('clip', self.p['tagged'], None, self.p['keyclip'], None, self._clip, white=(939, 943))

    def test_clip_keeps_sound_field_order_and_pixel_shape(self):
        merged = self._check('clip', self.p['clip'], None, self.p['keyclip'], None, self._clip)
        info = m.get_video_info(merged['path'])
        self.assertTrue(info['has_audio'])
        self.assertTrue(info['has_alpha'])
        self.assertEqual(info['frame_count'], self.N)
        merged = m.merge_separate_key('clip', self.p['interlaced'], None, self.p['keyclip'], None,
                                      self._dir(), log=lambda *x: None)
        self.assertTrue(m.get_video_info(merged['path'])['is_interlaced'])
        merged = m.merge_separate_key('clip', self.p['hdv'], None, self.p['key43'], None,
                                      self._dir(), log=lambda *x: None)
        self.assertAlmostEqual(m.get_video_info(merged['path'])['sar'], 4 / 3, places=3)

    def test_sequence_fill_replaces_its_own_key_and_keeps_names(self):
        merged = self._check('sequence', self.p['seq'][0], self.p['seq'], self.p['keyseq'][0],
                             self.p['keyseq'], self._seq,
                             plain=self.p['plainseq'][0], plain_files=self.p['plainseq'])
        self.assertEqual([os.path.basename(f) for f in merged['files']],
                         [os.path.basename(f) for f in self.p['seq']])

    def test_sixteen_bit_fill_stays_sixteen_bit(self):
        merged = m.merge_separate_key('sequence', self.p['deep'][0], self.p['deep'],
                                      self.p['keyclip'], None, self._dir(), log=lambda *x: None)
        for src, out in zip(self.p['deep'], merged['files']):
            got = subprocess.run([self.ffmpeg, '-v', 'error', '-i', out, '-f', 'rawvideo',
                                  '-pix_fmt', 'rgba64le', '-'], capture_output=True, check=True).stdout
            want = subprocess.run([self.ffmpeg, '-v', 'error', '-i', src, '-f', 'rawvideo',
                                   '-pix_fmt', 'rgb48le', '-'], capture_output=True, check=True).stdout
            g = np.frombuffer(got, np.uint16).reshape(self.H, self.W, 4)
            w = np.frombuffer(want, np.uint16).reshape(self.H, self.W, 3)
            self.assertTrue(np.array_equal(g[..., :3], w), 'all 16 bits of the fill kept')
            self.assertEqual(int(g[90, 160 + 0, 3]), 65535)
            self.assertEqual(int(g[90, 10, 3]), 0)

    def test_refuses_a_key_that_does_not_fit(self):
        with self.assertRaises(ValueError) as e:
            m.merge_separate_key('sequence', self.p['seq'][0], self.p['seq'],
                                 self.p['keyseq'][0], self.p['keyseq'][:3], self._dir())
        self.assertIn(f'fill is {self.N} frames and the key is 3', str(e.exception))
        with self.assertRaises(ValueError) as e:
            m.merge_separate_key('clip', self.p['clip'], None, self.p['key43'], None, self._dir())
        self.assertIn('320×180 and the key is 240×180', str(e.exception))


class TestKeySlip(unittest.TestCase):
    """Mac 2.12.0 item 5, key slip: a separate key out of sync with its fill
    is shifted -10..+10 whole frames. The fill never moves (its frames, length
    and sound). A key moved later (+N) leaves the first N frames with no key
    (black: fully see-through); moved earlier (-N), the last N. Key frames
    past the fill are dropped. Offset 0 is exactly today's merge. A one-frame
    key, held for every frame, has nothing to slip. Each key frame here is a
    different flat grey, so a shift cannot hide."""

    N = 6

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='keyslip_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        N = cls.N
        quiet = lambda *a: None

        def run(*args):
            subprocess.run([ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        cls.p = {}
        cls.p['clip'] = os.path.join(cls.tmp, 'FILL.mov')
        run('-f', 'lavfi', '-i', f'testsrc2=s=320x180:r=25,trim=end_frame={N}', '-f', 'lavfi', '-i',
            f'sine=f=440:d={N / 25}:sample_rate=48000', '-c:v', 'prores_ks', '-profile:v', '3',
            '-pix_fmt', 'yuv422p10le', '-c:a', 'pcm_s24le', '-shortest', cls.p['clip'])
        fd = os.path.join(cls.tmp, 'FILLSEQ'); os.makedirs(fd)
        for n in range(N):
            Image.new('RGB', (320, 180), (200, 40 * n, 30)).save(os.path.join(fd, f'F_{n + 1:04d}.tga'))
        cls.p['seq'] = sorted(os.path.join(fd, f) for f in os.listdir(fd))
        big = os.path.join(cls.tmp, 'BIG.mov')
        run('-f', 'lavfi', '-i', f'testsrc2=s=320x180:r=50,trim=end_frame={N}',
            '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le', big)
        d = os.path.join(cls.tmp, 'sws'); os.makedirs(d)
        cls.p['sws'] = m.convert_clip(big, 1, d, video_standard='1080p50', log=quiet)
        cls.greys = [30 + 40 * n for n in range(N)]
        for name, size in (('key', (320, 180)), ('key1080', (1920, 1080))):
            kd = os.path.join(cls.tmp, name); os.makedirs(kd)
            for n, g in enumerate(cls.greys):
                Image.new('RGB', size, (g, g, g)).save(os.path.join(kd, f'K_{n + 1:04d}.tga'))
            cls.p[name] = sorted(os.path.join(kd, f) for f in os.listdir(kd))
        cls.p['still'] = os.path.join(cls.tmp, 'STILL.png')
        Image.new('RGB', (320, 180), (128, 128, 128)).save(cls.p['still'])
        # The same key as a video clip (Y'CbCr at video levels, where black is
        # a different number from a TGA's).
        cls.p['keyclip'] = os.path.join(cls.tmp, 'KEY.mov')
        run('-framerate', '25', '-i', os.path.join(cls.tmp, 'key', 'K_%04d.tga'), '-c:v', 'prores_ks',
            '-profile:v', '3', '-pix_fmt', 'yuv422p10le', cls.p['keyclip'])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _merge(self, kind, offset, key='key', still=False):
        fill = self.p[kind] if kind != 'seq' else self.p['seq'][0]
        files = self.p['seq'] if kind == 'seq' else None
        k = self.p[key]
        kw = {} if offset is None else {'key_offset': offset}
        if key == 'keyclip':
            return m.merge_separate_key(kind, fill, files, k, None, tempfile.mkdtemp(dir=self.tmp),
                                        log=lambda *a: None, **kw)
        return m.merge_separate_key(kind, fill, files, self.p['still'] if still else k[0],
                                    None if still else k, tempfile.mkdtemp(dir=self.tmp),
                                    log=lambda *a: None, **kw)

    def _keys(self, kind, merged):
        """The merged key, frame by frame, as one number each (the frames are flat)."""
        if kind == 'sws':
            h = m.SWSHeader(merged['path'])
            with m.open_sws(merged['path']) as f:
                f.seek(h.data_offset)
                fill = f.read(h.plane_size * h.frame_count)
                key = f.read(h.plane_size * h.frame_count)
            ys = [int(round(float(m._v210_plane_to_yuv(key[i * h.plane_size:(i + 1) * h.plane_size],
                                                         h.width, h.height, 1)[0][540, 960, 0])))
                  for i in range(h.frame_count)]
            return ys, fill
        if kind == 'seq':
            alphas = [int(np.asarray(Image.open(f).convert('RGBA'))[90, 160, 3]) for f in merged['files']]
            fill = b''.join(np.asarray(Image.open(f).convert('RGB')).tobytes() for f in merged['files'])
            return alphas, fill
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', merged['path'],
                              '-vf', 'alphaextract,format=gray', '-f', 'rawvideo', '-'],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        frames = np.frombuffer(raw, np.uint8).reshape(-1, 180, 320)
        fill = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', merged['path'],
                               '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                              capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        return [int(f[90, 160]) for f in frames], fill

    def test_later_and_earlier_on_every_fill(self):
        for kind, key, black in (('clip', 'key', 0), ('seq', 'key', 0), ('sws', 'key1080', 64),
                                 ('clip', 'keyclip', 0), ('seq', 'keyclip', 0)):
            with self.subTest(f'{kind} with {key}'):
                k0, fill0 = self._keys(kind, self._merge(kind, 0, key))
                k2, fill2 = self._keys(kind, self._merge(kind, 2, key))
                km, fillm = self._keys(kind, self._merge(kind, -2, key))
                self.assertEqual(len(k0), self.N)
                self.assertEqual(len(set(k0)), self.N, f'the key frames are not told apart: {k0}')
                self.assertEqual(k2, [black, black] + k0[:-2], 'moved later')
                self.assertEqual(km, k0[2:] + [black, black], 'moved earlier')
                self.assertEqual(fill2, fill0, 'the fill moved')
                self.assertEqual(fillm, fill0, 'the fill moved')

    def test_offset_zero_is_todays_merge(self):
        for kind, key in (('clip', 'key'), ('seq', 'key'), ('sws', 'key1080')):
            with self.subTest(kind):
                self.assertEqual(self._keys(kind, self._merge(kind, None, key)),
                                 self._keys(kind, self._merge(kind, 0, key)))

    def test_a_one_frame_key_has_nothing_to_slip(self):
        self.assertEqual(self._keys('clip', self._merge('clip', 3, still=True)),
                         self._keys('clip', self._merge('clip', 0, still=True)))

    def test_no_offset_given_is_none(self):
        self.assertEqual(self._keys('clip', self._merge('clip', None)), self._keys('clip', self._merge('clip', 0)))
        merged = m.merge_separate_key('clip', self.p['clip'], None, self.p['key'][0], self.p['key'],
                                      tempfile.mkdtemp(dir=self.tmp), log=lambda *a: None, key_offset=None)
        self.assertTrue(os.path.exists(merged['path']))

    def test_more_than_ten_frames_is_refused(self):
        for bad in (11, -11):
            with self.assertRaises(ValueError) as cm:
                self._merge('clip', bad)
            self.assertIn('10', str(cm.exception))

    def test_save_key_saves_the_slipped_key(self):
        a = os.path.join(self.tmp, 'SAVED0'); b = os.path.join(self.tmp, 'SAVED2')
        quiet = lambda *x: None
        m.save_key('sequence', self.p['seq'][0], self.p['seq'], a, 'K', key_path=self.p['key'][0],
                   key_files=self.p['key'], log=quiet)
        m.save_key('sequence', self.p['seq'][0], self.p['seq'], b, 'K', key_path=self.p['key'][0],
                   key_files=self.p['key'], log=quiet, key_offset=2)
        g = lambda d: [int(np.asarray(Image.open(os.path.join(d, f)).convert('L'))[90, 160])
                       for f in sorted(os.listdir(d))]
        self.assertEqual(g(b), [0, 0] + g(a)[:-2])


class TestStripOwnKey(unittest.TestCase):
    """Decision 68.3, Remove Key: a fill's own key taken away before
    converting, so the ordinary routes see a file that never had one.
    Measured on the converted SWS against the same keyed source converted with
    Ignore key: the picture byte for byte the same, and no key plane."""

    W, H, N = 320, 180, 4

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='stripkey_')
        cls.ffmpeg = m._get_ffmpeg_path('ffmpeg')
        W, H, N = cls.W, cls.H, cls.N

        def run(*args):
            subprocess.run([cls.ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        src = f'testsrc2=s={W}x{H}:r=25:d={N / 25}'
        # ProRes 4444 with a key that is clear on the left half.
        # Drawn at 8 bits: at 12, geq caps the key at 255 of 4095 (measured),
        # so the "solid" half was 6% solid.
        keyed = f"{src},format=yuva444p,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(X,{W // 2}),0,255)'"
        cls.p = {}
        cls.p['clip'] = os.path.join(cls.tmp, 'WIPE.mov')
        run('-f', 'lavfi', '-i', keyed, '-f', 'lavfi', '-i', f'sine=f=440:d={N / 25}:sample_rate=48000',
            '-c:v', 'prores_ks', '-profile:v', '4', '-pix_fmt', 'yuva444p10le', '-c:a', 'pcm_s24le',
            '-shortest', cls.p['clip'])
        cls.p['interlaced'] = os.path.join(cls.tmp, 'WIPE_I.mov')
        run('-f', 'lavfi', '-i', keyed, '-vf', 'setfield=tff', '-c:v', 'prores_ks', '-profile:v', '4',
            '-flags', '+ildct+ilme', '-field_order', 'tt', '-pix_fmt', 'yuva444p10le', cls.p['interlaced'])
        # A TGA sequence and a still with a key of their own (clear on the left).
        fd = os.path.join(cls.tmp, 'LOGO'); os.makedirs(fd)
        run('-f', 'lavfi', '-i', src, '-pix_fmt', 'rgb24', os.path.join(fd, 'raw_%04d.png'))
        alpha = np.zeros((H, W), np.uint8)
        alpha[:, W // 2:] = 255
        for n in range(N):
            rgb = np.asarray(Image.open(os.path.join(fd, f'raw_{n + 1:04d}.png')).convert('RGB'))
            Image.fromarray(np.dstack([rgb, alpha]), 'RGBA').save(os.path.join(fd, f'LOGO_{n + 1:04d}.tga'))
            os.remove(os.path.join(fd, f'raw_{n + 1:04d}.png'))
        cls.p['seq'] = sorted(os.path.join(fd, f) for f in os.listdir(fd))
        cls.p['still'] = os.path.join(cls.tmp, 'BUG.png')
        Image.open(cls.p['seq'][0]).save(cls.p['still'])
        # 16-bit PNG frames with a key.
        d16 = os.path.join(cls.tmp, 'DEEP'); os.makedirs(d16)
        run('-f', 'lavfi', '-i', f"{src},format=rgba64be,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='if(lt(X,{W // 2}),0,65535)'",
            '-pix_fmt', 'rgba64be', os.path.join(d16, 'D_%04d.png'))
        cls.p['deep'] = sorted(os.path.join(d16, f) for f in os.listdir(d16))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def _sws(self, folder):
        path = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith('.SWS')][0]
        h = m.HulaSWSHeader(path)
        with m.open_sws(path) as fh:
            fh.seek(h.data_offset)
            fill = fh.read(h.plane_size * h.frame_count)
        return h, fill

    def _same_as_ignore_key(self, kind, path, files, convert):
        """Removed, then converted, equals Ignore key on the keyed source."""
        a, b = self._dir(), self._dir()
        convert(path, files, a, True)
        stripped = m.strip_own_key(kind, path, files, self._dir(), log=lambda *x: None)
        convert(stripped['path'], stripped['files'], b, False)
        h1, f1 = self._sws(a)
        h2, f2 = self._sws(b)
        self.assertFalse(h2.has_key, 'no key plane once the key is removed')
        self.assertEqual(h1.frame_count, h2.frame_count)
        self.assertTrue(f1 == f2, 'the picture must be what Ignore key gives, byte for byte')
        return stripped

    def _clip(self, p, f, d, ignore):
        m.convert_clip(p, 1, d, video_standard='1080p50', log=lambda *x: None, ignore_alpha=ignore)

    def _seq(self, p, f, d, ignore):
        m.convert_tga_sequence(f, 1, d, '1080p50', True, False, lambda *x: None,
                               ignore_alpha=ignore, write_log=False)

    def test_clip_loses_its_key_and_keeps_the_rest(self):
        stripped = self._same_as_ignore_key('clip', self.p['clip'], None, self._clip)
        info = m.get_video_info(stripped['path'])
        self.assertFalse(info['has_alpha'])
        self.assertTrue(info['has_audio'])
        self.assertEqual(info['frame_count'], self.N)
        self.assertAlmostEqual(info['fps'], 25.0)
        stripped = m.strip_own_key('clip', self.p['interlaced'], None, self._dir(), log=lambda *x: None)
        self.assertTrue(m.get_video_info(stripped['path'])['is_interlaced'])

    def test_sequence_loses_its_key_and_keeps_names(self):
        stripped = self._same_as_ignore_key('sequence', self.p['seq'][0], self.p['seq'], self._seq)
        self.assertEqual([os.path.basename(f) for f in stripped['files']],
                         [os.path.basename(f) for f in self.p['seq']])
        for f in stripped['files']:
            self.assertFalse(m._frame_has_key(f))

    def test_still_loses_its_key(self):
        stripped = m.strip_own_key('still', self.p['still'], None, self._dir(), log=lambda *x: None)
        self.assertIsNone(stripped['files'])
        self.assertFalse(m._frame_has_key(stripped['path']))
        got = np.asarray(Image.open(stripped['path']).convert('RGB'))
        want = np.asarray(Image.open(self.p['still']).convert('RGB'))
        self.assertTrue(np.array_equal(got, want), 'the colour is untouched')

    def test_sixteen_bit_frames_stay_sixteen_bit(self):
        stripped = m.strip_own_key('sequence', self.p['deep'][0], self.p['deep'], self._dir(),
                                   log=lambda *x: None)
        for src, out in zip(self.p['deep'], stripped['files']):
            self.assertTrue(out.endswith('.png'))
            self.assertFalse(m._frame_has_key(out))
            got = subprocess.run([self.ffmpeg, '-v', 'error', '-i', out, '-f', 'rawvideo',
                                  '-pix_fmt', 'rgb48le', '-'], capture_output=True, check=True).stdout
            want = subprocess.run([self.ffmpeg, '-v', 'error', '-i', src, '-f', 'rawvideo',
                                   '-pix_fmt', 'rgb48le', '-'], capture_output=True, check=True).stdout
            self.assertTrue(got == want, 'all 16 bits of the colour kept')


class TestDeskFileKey(unittest.TestCase):
    """Decision 68.3, part 2: a separate key for an SWS or EIF row, its own key
    removed, and its key saved. The working copy must keep the fill and the
    sound byte for byte and change only the key, read back exactly: black
    64, white 940, mid grey 504, on every frame. Then the ordinary routes
    convert it as any keyed SWS or EIF."""

    N = 4

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='deskkey_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        N = cls.N
        quiet = lambda *a: None

        def run(*args):
            subprocess.run([ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        src = f'testsrc2=s=320x180:r=50,trim=end_frame={N}'
        cls.p = {}
        plain = os.path.join(cls.tmp, 'FILL.mov')
        run('-f', 'lavfi', '-i', src, '-f', 'lavfi', '-i', f'sine=f=440:d={N / 50}:sample_rate=48000',
            '-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le', '-c:a', 'pcm_s24le',
            '-shortest', plain)
        keyed = os.path.join(cls.tmp, 'WIPE.mov')
        run('-f', 'lavfi', '-i', f"{src},format=yuva444p,geq=lum='lum(X,Y)':cb='cb(X,Y)':"
            f"cr='cr(X,Y)':a='if(lt(X,160),0,255)'", '-f', 'lavfi', '-i',
            f'sine=f=440:d={N / 50}:sample_rate=48000', '-c:v', 'prores_ks', '-profile:v', '4',
            '-pix_fmt', 'yuva444p10le', '-c:a', 'pcm_s24le', '-shortest', keyed)
        for name, clip in (('plain', plain), ('keyed', keyed)):
            d = os.path.join(cls.tmp, name); os.makedirs(d)
            cls.p[name] = m.convert_clip(clip, 1, d, video_standard='1080p50', log=quiet)
        d = os.path.join(cls.tmp, 'eif'); os.makedirs(d)
        cls.p['eif'] = m.convert_clip_to_eif(keyed, d, log=quiet, out_name='WIPE')
        cls.n = m.SWSHeader(cls.p['plain']).frame_count
        # The key: black, white and mid grey in thirds, 1920x1080.
        band = np.zeros((1080, 1920), np.uint8)
        band[:, 640:1280] = 255
        band[:, 1280:] = 128
        cls.p['still'] = os.path.join(cls.tmp, 'KEY.png')
        Image.fromarray(band, 'L').save(cls.p['still'])      # grey: ffmpeg made white 937
        kd = os.path.join(cls.tmp, 'KEYSEQ'); os.makedirs(kd)
        for n in range(max(cls.n, m.EIFHeader(cls.p['eif']).frame_count)):
            Image.fromarray(np.dstack([band] * 3), 'RGB').save(os.path.join(kd, f'K_{n + 1:04d}.tga'))
        cls.p['keyseq'] = sorted(os.path.join(kd, f) for f in os.listdir(kd))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def _sws_parts(self, path):
        h = m.SWSHeader(path)
        n, ps = h.frame_count, h.plane_size
        with m.open_sws(path) as f:
            f.seek(h.data_offset)
            fill = f.read(ps * n)
            key = f.read(ps * n) if h.has_key else None
            sound = None
            if h.has_audio:
                f.seek(h.audio_offset)
                sound = f.read()
        return h, fill, key, sound

    @staticmethod
    def _thirds(y):
        return [int(y[540, x]) for x in (320, 960, 1600)]

    def test_a_key_put_into_a_keyless_sws(self):
        for key, files in ((self.p['still'], None), (self.p['keyseq'][0], self.p['keyseq'][:self.n])):
            with self.subTest(key=os.path.basename(key)):
                out = m.merge_separate_key('sws', self.p['plain'], None, key, files, self._dir(),
                                           log=lambda *a: None)['path']
                self.assertEqual(os.path.basename(out), '1.SWS')
                h0, fill0, key0, sound0 = self._sws_parts(self.p['plain'])
                h1, fill1, key1, sound1 = self._sws_parts(out)
                self.assertIsNone(key0)
                self.assertTrue(h1.has_key)
                self.assertEqual(h1.frame_count, h0.frame_count)
                self.assertTrue(fill1 == fill0, 'the fill must be byte for byte the same')
                self.assertIsNotNone(sound0)
                self.assertTrue(sound1 == sound0, 'the sound must be byte for byte the same')
                for f in range(h1.frame_count):
                    y = m._v210_plane_to_yuv(key1[f * h1.plane_size:(f + 1) * h1.plane_size],
                                             1920, 1080, 1)[0][..., 0]
                    self.assertEqual(self._thirds(y), [64, 940, 504], f'frame {f}')

    def test_the_keyed_sws_converts_on_the_ordinary_route(self):
        merged = m.merge_separate_key('sws', self.p['plain'], None, self.p['still'], None,
                                      self._dir(), log=lambda *a: None)['path']
        d = self._dir()
        m.convert_sws_to_sws(merged, 7, d, '1080p50', log=lambda *a: None)
        h, fill, key, _ = self._sws_parts(os.path.join(d, '7.SWS'))
        self.assertTrue(h.has_key)
        y = m._v210_plane_to_yuv(key[:h.plane_size], 1920, 1080, 1)[0][..., 0]
        self.assertEqual(self._thirds(y), [64, 940, 504])
        self.assertTrue(fill == self._sws_parts(self.p['plain'])[1])

    def test_a_split_sws_takes_a_key(self):
        """A split SWS (a folder of 2 GB parts on a stick) is read as one."""
        h, fill, _, sound = self._sws_parts(self.p['plain'])
        d = self._dir()
        with m.open_sws(self.p['plain']) as f:
            header = f.read(m.SWS_HEADER_SIZE)
        raw = {}
        for name, data in (('fill', fill), ('sound', sound)):
            raw[name] = os.path.join(d, name)
            Path(raw[name]).write_bytes(data)
        split = os.path.join(d, '1.SWS')
        old = m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK
        m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = 8 * 1024 * 1024, 16 * 1024 * 1024
        try:
            m.write_sws(split, raw['fill'], None, header, True, frame_count=h.frame_count,
                        audio_raw=raw['sound'], log=lambda *a: None)
        finally:
            m.FAT32_LIMIT, m.SWS_SPLIT_CHUNK = old
        self.assertGreater(len(m.split_parts(split)), 1)
        out = m.merge_separate_key('sws', split, None, self.p['still'], None, self._dir(),
                                   log=lambda *a: None)['path']
        self.assertEqual(os.path.basename(out), '1.SWS')
        h1, fill1, key1, sound1 = self._sws_parts(out)
        self.assertTrue(fill1 == fill and sound1 == sound)
        y = m._v210_plane_to_yuv(key1[:h1.plane_size], 1920, 1080, 1)[0][..., 0]
        self.assertEqual(self._thirds(y), [64, 940, 504])

    def test_an_sws_loses_its_own_key(self):
        out = m.strip_own_key('sws', self.p['keyed'], None, self._dir(), log=lambda *a: None)['path']
        h0, fill0, key0, sound0 = self._sws_parts(self.p['keyed'])
        h1, fill1, key1, sound1 = self._sws_parts(out)
        self.assertIsNotNone(key0)
        self.assertFalse(h1.has_key)
        self.assertIsNone(key1)
        self.assertTrue(fill1 == fill0)
        self.assertTrue(sound1 == sound0)
        self.assertEqual(os.path.getsize(out), h1.audio_offset + len(sound1))

    def _eif_words(self, path):
        h = m.EIFHeader(path)
        with open(path, 'rb') as f:
            head = f.read(h.video_start)
            words = np.frombuffer(f.read(3 * m._EIF_UNIT_BYTES * h.frame_count), '<u4')
            tail = f.read()
        return h, head, words.reshape(h.frame_count, 1080, 1920), tail

    def test_a_key_put_into_an_eif(self):
        n = m.EIFHeader(self.p['eif']).frame_count
        out = m.merge_separate_key('eif', self.p['eif'], None, self.p['keyseq'][0],
                                   self.p['keyseq'][:n], self._dir(), log=lambda *a: None)['path']
        h0, head0, w0, tail0 = self._eif_words(self.p['eif'])
        h1, head1, w1, tail1 = self._eif_words(out)
        self.assertTrue(head1 == head0 and tail1 == tail0)
        self.assertTrue(np.array_equal(w1 & 0xC00FFFFF, w0 & 0xC00FFFFF),
                        'the picture bits must be untouched')
        for f in range(n):
            self.assertEqual(self._thirds((w1[f] >> 20) & 0x3FF), [64, 940, 504], f'frame {f}')
        eaf = m.eaf_path_for(self.p['eif'])
        self.assertTrue(os.path.exists(eaf))
        with open(eaf, 'rb') as a, open(m.eaf_path_for(out), 'rb') as b:
            self.assertTrue(a.read() == b.read(), 'the .eaf comes too')

    def test_an_eif_loses_its_own_key(self):
        out = m.strip_own_key('eif', self.p['eif'], None, self._dir(), log=lambda *a: None)['path']
        _, _, w0, _ = self._eif_words(self.p['eif'])
        _, _, w1, _ = self._eif_words(out)
        self.assertTrue(np.any(((w0 >> 20) & 0x3FF) < 940), 'the source has clear areas')
        self.assertTrue(np.all(((w1 >> 20) & 0x3FF) == 940))
        self.assertTrue(np.array_equal(w1 & 0xC00FFFFF, w0 & 0xC00FFFFF))

    def _matte_y(self, path, frame=0):
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', path, '-vf',
                              f'select=eq(n\\,{frame})', '-frames:v', '1', '-f', 'rawvideo',
                              '-pix_fmt', 'yuv422p10le', '-'], capture_output=True).stdout
        return np.frombuffer(raw[:1920 * 1080 * 2], '<u2').reshape(1080, 1920)

    def test_save_key_from_an_sws_and_an_eif(self):
        cases = (('sws', self.p['keyed'], None, None),
                 ('sws', self.p['plain'], self.p['still'], None),
                 ('eif', self.p['eif'], None, None))
        for kind, path, key, files in cases:
            with self.subTest(kind=kind, key=key):
                out = os.path.join(self._dir(), 'K_KEY.mov')
                saved = m.save_key(kind, path, None, out, 'K_KEY', key_path=key, key_files=files,
                                   log=lambda *a: None)
                frames = (m.SWSHeader(path).frame_count if kind == 'sws'
                          else m.EIFHeader(path).frame_count)
                self.assertEqual(saved['frames'], frames)
                self.assertEqual(m.get_video_info(out)['frame_count'], frames)
                y = self._matte_y(out, frames - 1)
                if key:
                    self.assertEqual(self._thirds(y), [64, 940, 504])
                else:
                    self.assertLessEqual(abs(int(y[540, 40]) - 64), 1, 'clear on the left')
                    self.assertLessEqual(abs(int(y[540, 1800]) - 940), 1, 'solid on the right')

    def test_a_saved_key_comes_back_into_a_keyless_sws(self):
        out = os.path.join(self._dir(), 'K_KEY.mov')
        m.save_key('sws', self.p['keyed'], None, out, 'K_KEY', log=lambda *a: None)
        back = m.merge_separate_key('sws', self.p['plain'], None, out, None, self._dir(),
                                    log=lambda *a: None)['path']
        h, _, k_back, _ = self._sws_parts(back)
        _, _, k_own, _ = self._sws_parts(self.p['keyed'])
        for f in range(h.frame_count):
            a = m._v210_plane_to_yuv(k_back[f * h.plane_size:(f + 1) * h.plane_size], 1920, 1080, 1)[0][..., 0]
            b = m._v210_plane_to_yuv(k_own[f * h.plane_size:(f + 1) * h.plane_size], 1920, 1080, 1)[0][..., 0]
            self.assertEqual(float(np.abs(a - b).max()), 0, f'frame {f}')

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, 'has no key to save'):
            m.save_key('sws', self.p['plain'], None, os.path.join(self._dir(), 'X.mov'), 'X',
                       log=lambda *a: None)
        with self.assertRaisesRegex(ValueError, r'and the key is 2'):
            m.merge_separate_key('sws', self.p['plain'], None, self.p['keyseq'][0],
                                 self.p['keyseq'][:2], self._dir(), log=lambda *a: None)


class TestKeyFromAKeyedFile(unittest.TestCase):
    """A keyed file chosen as a key gives its own key, not its brightness
    (David, 2026-10-29: a MOV with alpha "looks like garbage" as a key). A
    32-bit matte whose alpha is solid everywhere is still read by brightness.
    The key in thirds: clear, solid, half (alpha 0, 255, 128), under a busy
    colour picture, so brightness would give nothing like it."""

    N = 3

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='keyalpha_')
        ffmpeg = m._get_ffmpeg_path('ffmpeg')
        N = cls.N
        quiet = lambda *a: None

        def run(*args):
            subprocess.run([ffmpeg, '-v', 'error', '-y'] + list(args), check=True,
                           stdin=subprocess.DEVNULL)
        src = f'testsrc2=s=1920x1080:r=50,trim=end_frame={N}'
        cls.p = {}
        cls.p['fillclip'] = os.path.join(cls.tmp, 'FILL.mov')
        run('-f', 'lavfi', '-i', src, '-c:v', 'prores_ks', '-profile:v', '3',
            '-pix_fmt', 'yuv422p10le', cls.p['fillclip'])
        d = os.path.join(cls.tmp, 'sws'); os.makedirs(d)
        cls.p['sws'] = m.convert_clip(cls.p['fillclip'], 1, d, video_standard='1080p50', log=quiet)
        thirds = "if(lt(X,640),0,if(lt(X,1280),255,128))"
        cls.p['keyclip'] = os.path.join(cls.tmp, 'OTHER.mov')
        run('-f', 'lavfi', '-i', f"testsrc=s=1920x1080:r=50,trim=end_frame={N},format=yuva444p,"
            f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='{thirds}'",
            '-c:v', 'prores_ks', '-profile:v', '4', '-pix_fmt', 'yuva444p10le', cls.p['keyclip'])
        a = np.zeros((1080, 1920), np.uint8)
        a[:, 640:1280] = 255
        a[:, 1280:] = 128
        busy = np.dstack([np.tile(np.arange(1920, dtype=np.uint8), (1080, 1)),
                          np.full((1080, 1920), 200, np.uint8),
                          np.tile(np.arange(1080, dtype=np.uint8)[:, None], (1, 1920))])
        kd = os.path.join(cls.tmp, 'KEYED'); os.makedirs(kd)
        md = os.path.join(cls.tmp, 'MATTE32'); os.makedirs(md)
        for n in range(N):
            Image.fromarray(np.dstack([busy, a]), 'RGBA').save(os.path.join(kd, f'K_{n + 1:04d}.tga'))
            Image.fromarray(np.dstack([a, a, a, np.full_like(a, 255)]), 'RGBA').save(
                os.path.join(md, f'M_{n + 1:04d}.tga'))
        cls.p['keyseq'] = sorted(os.path.join(kd, f) for f in os.listdir(kd))
        cls.p['matte32'] = sorted(os.path.join(md, f) for f in os.listdir(md))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def test_which_keys_use_their_alpha(self):
        self.assertTrue(m.separate_key_uses_alpha(self.p['keyclip']))
        self.assertTrue(m.separate_key_uses_alpha(self.p['keyseq'][0], self.p['keyseq']))
        self.assertFalse(m.separate_key_uses_alpha(self.p['matte32'][0], self.p['matte32']))
        self.assertFalse(m.separate_key_uses_alpha(self.p['fillclip']))

    def test_an_sws_takes_the_key_of_a_keyed_file(self):
        for key, files in ((self.p['keyclip'], None), (self.p['keyseq'][0], self.p['keyseq']),
                           (self.p['matte32'][0], self.p['matte32'])):
            with self.subTest(key=os.path.basename(key)):
                out = m.merge_separate_key('sws', self.p['sws'], None, key, files, self._dir(),
                                           log=lambda *a: None)['path']
                h = m.SWSHeader(out)
                with m.open_sws(out) as f:
                    for i in range(h.frame_count):
                        f.seek(h.data_offset + h.plane_size * (h.frame_count + i))
                        y = m._v210_plane_to_yuv(f.read(h.plane_size), 1920, 1080, 1)[0][..., 0]
                        got = [int(y[540, x]) for x in (320, 960, 1600)]
                        self.assertEqual(got[:2], [64, 940], f'frame {i}')
                        self.assertLessEqual(abs(got[2] - 504), 1, f'frame {i}: {got[2]}')

    def test_a_clip_takes_the_key_of_a_keyed_clip(self):
        merged = m.merge_separate_key('clip', self.p['fillclip'], None, self.p['keyclip'], None,
                                      self._dir(), log=lambda *a: None)['path']
        # The fill is labelled tv only; the matte made from the key's alpha
        # is labelled tv and BT.709 throughout: ffmpeg converted the key to
        # match, and squeezed it to 64..943 of 1023 (2026-10-29).
        self.assertIn(m._first_video_stream(self.p['fillclip']).get('color_space'), (None, 'unknown'))
        raw = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', merged,
                              '-f', 'rawvideo', '-pix_fmt', 'yuva444p16le', '-'],
                             capture_output=True).stdout
        frames = np.frombuffer(raw, '<u2').reshape(-1, 4, 1080, 1920)[:, 3]
        self.assertEqual(len(frames), self.N)
        for f in frames:                      # the fill is 10-bit: its alpha too
            got = [int(f[540, x]) >> 6 for x in (320, 960, 1600)]
            self.assertEqual(got[:2], [0, 1023])
            self.assertLessEqual(abs(got[2] - 514), 1, got[2])


class TestKeyKeepsAnyColourLabel(unittest.TestCase):
    """Decision 68.3: a clip labelled with the RGB matrix still takes a
    separate key and has its own key removed. ffmpeg reads that label as
    "gbr" and its encoder will only parse "rgb", so copying the label across
    failed with exit status 234 (a user's 50p ProRes 4444 wipe, 2026-10-29).
    The matrix label is kept on the way through, and the length."""

    W, H, N = 160, 90, 3

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='keytags_')
        W, H, N = cls.W, cls.H, cls.N
        cls.clip = os.path.join(cls.tmp, 'RGB_MATRIX.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        f"testsrc2=s={W}x{H}:r=50,trim=end_frame={N},format=yuva444p,"
                        f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='if(lt(X,{W // 2}),0,255)',"
                        f"setparams=range=tv:colorspace=gbr:color_primaries=bt709:color_trc=bt709",
                        '-c:v', 'prores_ks', '-profile:v', '4', '-pix_fmt', 'yuva444p10le',
                        '-movflags', '+write_colr', cls.clip],
                       check=True, stdin=subprocess.DEVNULL)
        cls.key = os.path.join(cls.tmp, 'CIRCLE.png')
        Image.fromarray(np.full((H, W), 255, np.uint8), 'L').convert('RGB').save(cls.key)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def _labels(self, path):
        return m._first_video_stream(path).get('color_space')

    def test_the_clip_reads_as_gbr(self):
        self.assertEqual(self._labels(self.clip), 'gbr')
        self.assertEqual(m.get_video_info(self.clip)['frame_count'], self.N)

    def test_a_separate_key_merges_and_the_label_is_kept(self):
        merged = m.merge_separate_key('clip', self.clip, None, self.key, None, self._dir(),
                                      log=lambda *x: None)
        info = m.get_video_info(merged['path'])
        self.assertTrue(info['has_alpha'])
        self.assertEqual(info['frame_count'], self.N)
        self.assertEqual(self._labels(merged['path']), self._labels(self.clip))

    def test_its_own_key_is_removed_and_the_label_is_kept(self):
        bare = m.strip_own_key('clip', self.clip, None, self._dir(), log=lambda *x: None)
        self.assertFalse(m.get_video_info(bare['path'])['has_alpha'])
        self.assertEqual(self._labels(bare['path']), self._labels(self.clip))


class TestSaveKey(unittest.TestCase):
    """Decision 68.3, Save Key As: the key a row will use, on its own as grey
    pictures (white solid, black clear) in the form a separate key is read
    in, so it can go out and come back. Measured against the fill's own
    alpha, and by bringing the saved key back with `merge_separate_key`."""

    W, H, N = TestStripOwnKey.W, TestStripOwnKey.H, TestStripOwnKey.N

    @classmethod
    def setUpClass(cls):
        TestStripOwnKey.setUpClass.__func__(cls)
        # A separate key: black left third, white middle, grey right.
        band = np.zeros((cls.H, cls.W, 3), np.uint8)
        band[:, cls.W // 3:2 * cls.W // 3] = 255
        band[:, 2 * cls.W // 3:] = 128
        cls.band = band[..., 0]
        kd = os.path.join(cls.tmp, 'MATTE'); os.makedirs(kd)
        for n in range(cls.N):
            Image.fromarray(band, 'RGB').save(os.path.join(kd, f'M_{n + 1:04d}.tga'))
        cls.p['keyseq'] = sorted(os.path.join(kd, f) for f in os.listdir(kd))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _dir(self):
        return tempfile.mkdtemp(dir=self.tmp)

    def _alpha(self, path):
        raw = subprocess.run([self.ffmpeg, '-v', 'error', '-i', path, '-vf', 'alphaextract,format=gray',
                              '-f', 'rawvideo', '-'], capture_output=True, check=True).stdout
        return np.frombuffer(raw, np.uint8).reshape(-1, self.H, self.W).astype(int)

    def test_sequence_key_saved_exactly_with_numbered_names(self):
        out = os.path.join(self._dir(), 'LOGO_KEY')
        r = m.save_key('sequence', self.p['seq'][0], self.p['seq'], out, 'LOGO_KEY', log=lambda *x: None)
        self.assertEqual(r['frames'], self.N)
        names = sorted(os.listdir(out))
        self.assertEqual(names, [f'LOGO_KEY_{n + 1:04d}.tga' for n in range(self.N)])
        for src, name in zip(self.p['seq'], names):
            grey = np.asarray(Image.open(os.path.join(out, name)).convert('RGB'))
            want = np.asarray(Image.open(src).getchannel('A'))
            for c in range(3):
                self.assertTrue(np.array_equal(grey[..., c], want), 'grey is the key, exactly')
        # And back: the fill without its key, given the saved one, has its key again.
        bare = m.strip_own_key('sequence', self.p['seq'][0], self.p['seq'], self._dir(), log=lambda *x: None)
        saved = sorted(os.path.join(out, n) for n in names)
        back = m.merge_separate_key('sequence', bare['path'], bare['files'], saved[0], saved, self._dir(),
                                    log=lambda *x: None)
        for src, f in zip(self.p['seq'], back['files']):
            self.assertTrue(np.array_equal(np.asarray(Image.open(f).getchannel('A')),
                                           np.asarray(Image.open(src).getchannel('A'))))

    def test_still_key_saved(self):
        out = os.path.join(self._dir(), 'BUG_KEY.png')
        m.save_key('still', self.p['still'], None, out, 'BUG_KEY', log=lambda *x: None)
        grey = np.asarray(Image.open(out).convert('L'))
        self.assertTrue(np.array_equal(grey, np.asarray(Image.open(self.p['still']).getchannel('A'))))

    def test_clip_key_saved_as_a_matte_and_comes_back(self):
        d = self._dir()
        out = os.path.join(d, 'WIPE_KEY.mov')
        r = m.save_key('clip', self.p['clip'], None, out, 'WIPE_KEY', log=lambda *x: None)
        info = m.get_video_info(out)
        self.assertEqual(r['frames'], self.N)
        self.assertEqual(info['frame_count'], self.N)
        self.assertAlmostEqual(info['fps'], 25.0)
        self.assertFalse(info['has_audio'])
        # A matte at video levels: clear is 64, solid 940, the colour neutral.
        raw = subprocess.run([self.ffmpeg, '-v', 'error', '-i', out, '-frames:v', '1', '-f', 'rawvideo',
                              '-pix_fmt', 'yuv422p10le', '-'], capture_output=True, check=True).stdout
        planes = np.frombuffer(raw, np.uint16)
        y = planes[:self.W * self.H].reshape(self.H, self.W)
        self.assertEqual(int(np.median(y[:, :self.W // 2 - 8])), 64)
        self.assertEqual(int(np.median(y[:, self.W // 2 + 8:])), 940)
        self.assertEqual(int(np.median(planes[self.W * self.H:])), 512)
        bare = m.strip_own_key('clip', self.p['clip'], None, self._dir(), log=lambda *x: None)
        back = m.merge_separate_key('clip', bare['path'], None, out, None, self._dir(), log=lambda *x: None)
        diff = np.abs(self._alpha(back['path']) - self._alpha(self.p['clip']))
        self.assertLessEqual(int(diff.max()), 2, 'within ProRes rounding of the clip\'s own key')
        out_i = os.path.join(d, 'WIPE_I_KEY.mov')
        m.save_key('clip', self.p['interlaced'], None, out_i, 'WIPE_I_KEY', log=lambda *x: None)
        self.assertTrue(m.get_video_info(out_i)['is_interlaced'])

    def test_an_added_key_is_saved_as_it_will_be_used(self):
        out = os.path.join(self._dir(), 'LOGO_KEY')
        m.save_key('sequence', self.p['seq'][0], self.p['seq'], out, 'LOGO_KEY',
                   key_path=self.p['keyseq'][0], key_files=self.p['keyseq'], log=lambda *x: None)
        for name in sorted(os.listdir(out)):
            grey = np.asarray(Image.open(os.path.join(out, name)).convert('L'))
            self.assertTrue(np.array_equal(grey, self.band), 'the added key, not the fill\'s own')

    def test_sixteen_bit_key_stays_sixteen_bit(self):
        out = os.path.join(self._dir(), 'D_KEY')
        m.save_key('sequence', self.p['deep'][0], self.p['deep'], out, 'D_KEY', log=lambda *x: None)
        for src, name in zip(self.p['deep'], sorted(os.listdir(out))):
            self.assertTrue(name.endswith('.png'))
            got = subprocess.run([self.ffmpeg, '-v', 'error', '-i', os.path.join(out, name), '-f', 'rawvideo',
                                  '-pix_fmt', 'rgb48le', '-'], capture_output=True, check=True).stdout
            want = subprocess.run([self.ffmpeg, '-v', 'error', '-i', src, '-vf', 'alphaextract',
                                   '-f', 'rawvideo', '-pix_fmt', 'gray16le', '-'], capture_output=True,
                                  check=True).stdout
            g = np.frombuffer(got, np.uint16).reshape(self.H, self.W, 3)
            self.assertTrue(np.array_equal(g[..., 0], np.frombuffer(want, np.uint16).reshape(self.H, self.W)))

    def test_never_writes_over_and_refuses_a_keyless_fill(self):
        d = self._dir()
        taken = os.path.join(d, 'TAKEN.png')
        open(taken, 'wb').write(b'mine')
        with self.assertRaises(ValueError):
            m.save_key('still', self.p['still'], None, taken, 'TAKEN', log=lambda *x: None)
        self.assertEqual(open(taken, 'rb').read(), b'mine')
        bare = m.strip_own_key('sequence', self.p['seq'][0], self.p['seq'], self._dir(), log=lambda *x: None)
        out = os.path.join(d, 'NONE_KEY')
        with self.assertRaises(ValueError) as e:
            m.save_key('sequence', bare['path'], bare['files'], out, 'NONE_KEY', log=lambda *x: None)
        self.assertIn('has no key to save', str(e.exception))
        self.assertFalse(os.path.exists(out), 'nothing left behind')


class TestSonyTgaKeepsTheClipsLength(unittest.TestCase):
    """Release 2 (David's test, 2026-10-29): a 25p clip made into Sony TGA at
    1080p50 played at twice the speed. Every frame became one TGA whatever the
    desk's rate. With keep_duration, Sony TGA takes the rule SWS uses: frames
    repeated or picked by time (decision H), refused where SWS refuses. K-Frame
    TGA, which has no Video standard (decision 44), is left as it was."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.ff = m._get_ffmpeg_path('ffmpeg')
        cls.tmp = tempfile.mkdtemp(prefix='mh-tga-rate-')
        cls.clips = {}
        # Each frame a different grey, so the order of the TGAs can be read back.
        for tag, rate, n, laced in (('p25', '25', 4, False), ('p50', '50', 6, False),
                                    ('p2997', '30000/1001', 4, False), ('i50', '25', 3, True)):
            path = os.path.join(cls.tmp, f'{tag}.mov')
            vf = "geq=lum='16+N*40':cb=128:cr=128" + (',setfield=tff' if laced else '')
            cmd = [cls.ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                   f'color=c=black:s=64x36:r={rate}', '-frames:v', str(n), '-vf', vf]
            if laced:
                cmd += ['-flags', '+ilme+ildct']
            subprocess.run(cmd + ['-c:v', 'prores_ks', path], check=True)
            cls.clips[tag] = path

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _sony(self, tag, standard, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        out = m._hula_convert_mov_to_tga(self.clips[tag], d, m.HULA_TARGET_SONY_TGA, standard,
                                         clip_name='TEST', log=lambda *a: None, **kw)
        names = sorted(n for n in os.listdir(out) if not n.startswith('.'))
        greys = [int(round(np.asarray(Image.open(os.path.join(out, n)).convert('L')).mean()))
                 for n in names]
        return names, greys

    def test_25p_on_a_50p_desk_shows_each_frame_twice(self):
        names, greys = self._sony('p25', '1080p50', keep_duration=True)
        self.assertEqual(names, [f'TEST{k:04d}.tga' for k in range(8)])
        self.assertEqual(greys[0::2], greys[1::2], 'each frame twice, in its place')
        self.assertEqual(greys[0::2], sorted(set(greys)), 'in order, none lost')

    def test_50p_on_a_25p_desk_keeps_every_other_frame(self):
        _, all_six = self._sony('p50', '1080p50', keep_duration=True)
        names, greys = self._sony('p50', '1080p25', keep_duration=True)
        self.assertEqual(len(names), 3)
        self.assertEqual(greys, all_six[0::2])

    def test_interlaced_on_a_progressive_desk_is_deinterlaced_to_its_rate(self):
        names, _ = self._sony('i50', '1080p50', keep_duration=True)
        self.assertEqual(len(names), 6, '3 interlaced frames are 6 fields at 50p')
        names, _ = self._sony('i50', '1080p25', keep_duration=True)
        self.assertEqual(len(names), 3)

    def test_the_same_rate_is_unchanged(self):
        for tag, std, n in (('p25', '1080p25', 4), ('p25', '1080i50', 4), ('p50', '1080p50', 6),
                            ('p50', '1080i50', 3), ('i50', '1080i50', 3), ('p2997', '1080p2997', 4)):
            if std not in m.FORMAT_VARIANTS:
                continue
            with self.subTest(clip=tag, standard=std):
                self.assertEqual(len(self._sony(tag, std, keep_duration=True)[0]), n)

    def test_refused_where_sws_refuses(self):
        for tag, std in (('p2997', '1080i50'), ('i50', '1080i5994')):
            with self.subTest(clip=tag, standard=std):
                with self.assertRaises(ValueError):
                    self._sony(tag, std, keep_duration=True)
                with self.assertRaises(ValueError):
                    m.convert_clip(self.clips[tag], 1, tempfile.mkdtemp(dir=self.tmp), std,
                                   split_fat32=False, log=lambda *a: None, include_audio=False)

    def test_without_it_frames_go_through_as_before(self):
        # K-Frame TGA (decision 44): the desk plays the frames at its own format.
        d = tempfile.mkdtemp(dir=self.tmp)
        out = m._hula_convert_mov_to_tga(self.clips['p25'], d, m.HULA_TARGET_KFRAME_TGA,
                                         '1080p50', log=lambda *a: None)
        self.assertEqual(len([n for n in os.listdir(out) if n.endswith('.tga')]), 4)

    def test_retime_a_written_folder(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        for k in range(1, 4):
            Image.new('L', (4, 2), k * 50).save(os.path.join(d, f'{k:04d}.tga'))
        n = m._retime_tga_folder(d, os.path.join(d, '%04d.tga'), 1, 25, 50, log=lambda *a: None)
        self.assertEqual(n, 6)
        self.assertEqual(sorted(os.listdir(d)), [f'{k:04d}.tga' for k in range(1, 7)])
        self.assertEqual([Image.open(os.path.join(d, f'{k:04d}.tga')).getpixel((0, 0))
                          for k in range(1, 7)], [50, 50, 100, 100, 150, 150])


class TestStillToKframeEif(unittest.TestCase):
    """Swift decision 69 (a K-Frame user, 2026-10-30; settled on a K-Frame
    2026-11-05): a still to K-Frame EIF is a ONE-FRAME EIF, which the desk lists
    as a still, as it does its own PNG import, and as it exports a still. Made
    from the still's RGB, as TGA to EIF is: the kit's first one went through an
    ffmpeg movie and came out BT.601 (red lighter, measured). The one made this
    way keyed identically to the desk's own import of the same PNG."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='mh-still-eif-')
        x = np.linspace(0, 255, 1920)[None, :].repeat(1080, 0)
        rgb = np.stack([x, x[:, ::-1], np.full_like(x, 90)], -1).astype(np.uint8)
        rgb[300:500, 300:700] = (255, 0, 0)
        rgb[600:800, 900:1300] = (0, 255, 0)
        alpha = np.zeros((1080, 1920), np.uint8)
        alpha[200:900, 200:1700] = 255
        cls.rgb, cls.alpha = rgb, alpha
        cls.rgba = np.dstack([rgb, alpha])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _save(self, name, img):
        p = os.path.join(self.tmp, name)
        img.save(p, quality=100) if name.endswith('.jpg') else img.save(p)
        return p

    def _eif(self, still, fps=50.0, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        out = m.convert_still_to_eif(still, d, '4001', fps, log=lambda *a: None, **kw)
        h = m.EIFHeader(out)
        with open(out, 'rb') as f:
            f.seek(h.video_start)
            u = [f.read(m._EIF_UNIT_BYTES) for _ in range(3)]
        return out, h, np.array(m._decode_eif_frame_rgba(*u)).astype(int)

    def test_one_frame_with_its_description_and_key(self):
        for fps in (50.0, 25.0):
            with self.subTest(fps=fps):
                out, h, got = self._eif(self._save('CAPTION.png', Image.fromarray(self.rgba)), fps,
                                        description='Caption one')
                self.assertEqual(os.path.basename(out), '4001.eif')
                self.assertEqual((h.frame_count, h.fps), (1, fps))
                self.assertEqual(h.clip_name, 'CAPTION ONE')
                self.assertEqual(os.path.getsize(out),
                                 h.video_start + 3 * m._EIF_UNIT_BYTES + len(m._eif_tail(fps)))
                self.assertFalse(os.path.exists(out[:-4] + '.eaf'), 'a still has no sound')
                np.testing.assert_array_equal(got[..., 3], self.alpha)

    def test_blank_description_is_the_file_name(self):
        _, h, _ = self._eif(self._save('LOWER_THIRD.png', Image.fromarray(self.rgb)))
        self.assertEqual(h.clip_name, 'LOWER_THIRD')

    def test_colours_are_bt709_from_the_rgb(self):
        # Inside the flat red and green boxes, the colour comes back within a
        # step; BT.601 would be far out (red Y 397 against 340 in the kit).
        _, _, got = self._eif(self._save('C.png', Image.fromarray(self.rgba)))
        for box, want in (((slice(320, 480), slice(320, 680)), (255, 0, 0)),
                          ((slice(620, 780), slice(920, 1280)), (0, 255, 0))):
            self.assertLessEqual(np.abs(got[box][..., :3] - want).max(), 2)
        self.assertLess(np.abs(got[..., :3] - self.rgb).mean(), 1.0)

    def test_the_same_as_a_one_frame_tga_sequence(self):
        # The route the desk proved, byte for byte.
        tga = self._save('SAME.tga', Image.fromarray(self.rgba))
        out, _, _ = self._eif(self._save('SAME.png', Image.fromarray(self.rgba)))
        d = tempfile.mkdtemp(dir=self.tmp)
        seq = m.convert_tga_seq_to_eif([tga], d, 'SAME', 50.0, log=lambda *a: None, out_name='4001')
        self.assertEqual(open(out, 'rb').read(), open(seq, 'rb').read())

    def test_every_still_type(self):
        grey = self.rgb[..., 0]
        for name, img, want in (
                ('a.jpg', Image.fromarray(self.rgb), self.rgb),
                ('a.bmp', Image.fromarray(self.rgb), self.rgb),
                ('a.tif', Image.fromarray(self.rgba), self.rgb),
                ('a.tga', Image.fromarray(self.rgba), self.rgb),
                ('g.png', Image.fromarray(grey), np.dstack([grey] * 3)),
                ('g16.tif', Image.fromarray(grey.astype(np.uint16) * 257), np.dstack([grey] * 3)),
                ('g16.png', Image.fromarray(grey.astype(np.uint16) * 257), np.dstack([grey] * 3)),
                ('k.jpg', Image.fromarray(self.rgb).convert('CMYK'), self.rgb)):
            with self.subTest(still=name):
                _, h, got = self._eif(self._save(name, img))
                self.assertEqual(h.frame_count, 1)
                self.assertLess(np.abs(got[..., :3] - want).mean(), 1.5)

    def test_not_16_9_is_placed(self):
        _, _, got = self._eif(self._save('small.png', Image.fromarray(self.rgb[:480, :640])))
        self.assertEqual(got[5, 5, 3], 255, 'no key: black bars, solid')
        self.assertLessEqual(got[5, 5, :3].max(), 2)
        self.assertLessEqual(np.abs(got[540, 960, :3] - self.rgb[240, 320]).max(), 3)


class TestKframeTgaFitsTheShow(unittest.TestCase):
    """Swift decision 74/74.1 (K-Frame desk, 2026-11-05): K-Frame TGA from a 25p
    clip played at double speed on a 50p desk, because the desk shows one TGA a
    frame. David: the app asks the SHOW's format (50p, 50i or 25p) and every
    file is fitted to it; files already in that format go through untouched.
    Clips take Sony's keep_duration route; SWS and EIF take keep_duration on
    _hula_run_batch. Rates outside 25/50 keep today's handling."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        ff = m._get_ffmpeg_path('ffmpeg')
        cls.tmp = tempfile.mkdtemp(prefix='mh-kframe-show-')
        q = lambda *a: None

        def clip(tag, rate, n, laced=False):
            path = os.path.join(cls.tmp, f'{tag}.mov')
            # Each source frame (each FIELD, for an interlaced one) a different grey.
            vf = "geq=lum='16+N*30':cb=128:cr=128"
            if laced:
                vf += ',tinterlace=mode=interleave_top,setfield=tff'
            # n source frames (counted before weaving: an interlaced clip has n/2).
            cmd = [ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                   f'color=c=black:s=64x36:r={rate}:d={n / rate}', '-vf', vf]
            if laced:
                cmd += ['-flags', '+ilme+ildct']
            subprocess.run(cmd + ['-c:v', 'prores_ks', '-color_primaries', 'bt709',
                                  '-color_trc', 'bt709', '-colorspace', 'bt709', path],
                           check=True, stdin=subprocess.DEVNULL)
            return path
        cls.clips = {'p25': clip('p25', 25, 4), 'p50': clip('p50', 50, 6),
                     'i50': clip('i50', 50, 6, laced=True)}
        cls.src = {}
        for tag, std in (('p25', '1080p25'), ('p50', '1080p50'), ('i50', '1080i50')):
            d = os.path.join(cls.tmp, f'sws_{tag}'); os.makedirs(d)
            m.convert_clip(cls.clips[tag], 1, d, video_standard=std, split_fat32=False,
                           log=q, include_audio=False)
            cls.src[f'sws_{tag}'] = os.path.join(d, '1.SWS')
        for tag in ('p50', 'i50'):
            d = os.path.join(cls.tmp, f'eif_{tag}'); os.makedirs(d)
            cls.src[f'eif_{tag}'] = m.convert_clip_to_eif(cls.clips[tag], d, log=q, out_name='0001',
                                                          include_audio=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @staticmethod
    def _read(out):
        names = sorted(n for n in os.listdir(out) if n.endswith('.tga'))
        greys = [int(round(np.asarray(Image.open(os.path.join(out, n)).convert('L'))
                           [:, 16:48].mean())) for n in names]
        return names, greys

    def _batch(self, src, show, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([self.src[src]], d, m.HULA_TARGET_KFRAME_TGA, standard=show,
                          log=lambda *a: None, **kw)
        (folder,) = [os.path.join(d, f) for f in os.listdir(d) if os.path.isdir(os.path.join(d, f))]
        return folder

    def _clip(self, tag, show, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        return m._hula_convert_mov_to_tga(self.clips[tag], d, m.HULA_TARGET_KFRAME_TGA, show,
                                          log=lambda *a: None, **kw)

    def _bytes(self, folder):
        return [open(os.path.join(folder, n), 'rb').read() for n in self._read(folder)[0]]

    def test_25p_for_a_50p_show_is_each_frame_twice(self):
        for make in (lambda **kw: self._batch('sws_p25', '1080p50', **kw),
                     lambda **kw: self._clip('p25', '1080p50', **kw)):
            names, greys = self._read(make(keep_duration=True))
            self.assertEqual(names, [f'{k:04d}.tga' for k in range(1, 9)])
            self.assertEqual(greys[0::2], greys[1::2])
            self.assertEqual(greys[0::2], sorted(set(greys)), 'in order, none lost')

    def test_50i_for_a_50p_show_is_a_frame_per_field_in_order(self):
        for src in ('sws_i50', 'eif_i50'):
            with self.subTest(src=src):
                names, greys = self._read(self._batch(src, '1080p50', keep_duration=True))
                self.assertEqual(len(names), 6, '3 interlaced frames are 6 fields')
                self.assertEqual(greys, sorted(greys), 'top field first: the greys rise')
                self.assertEqual(len(set(greys)), 6)
        names, _ = self._read(self._clip('i50', '1080p50', keep_duration=True))
        self.assertEqual(len(names), 6)

    def test_for_a_25p_show_50p_keeps_every_other_and_50i_a_frame_per_frame(self):
        for src, n in (('sws_p50', 3), ('eif_p50', 3), ('sws_i50', 3), ('eif_i50', 3)):
            with self.subTest(src=src):
                names, greys = self._read(self._batch(src, '1080p25', keep_duration=True))
                self.assertEqual(len(names), n)
                self.assertEqual(greys, sorted(greys))
        _, all_six = self._read(self._batch('sws_p50', '1080p50', keep_duration=True))
        _, three = self._read(self._batch('sws_p50', '1080p25', keep_duration=True))
        self.assertEqual(three, all_six[0::2])

    def test_files_already_right_go_through_untouched(self):
        # Byte for byte what K-Frame TGA writes today, for each format's own show
        # and for 25p on a 50i show (PsF).
        for src, show in (('sws_p50', '1080p50'), ('eif_p50', '1080p50'), ('sws_i50', '1080i50'),
                          ('eif_i50', '1080i50'), ('sws_p25', '1080p25'), ('sws_p25', '1080i50'),
                          ('sws_p50', '1080i50'), ('eif_p50', '1080i50')):
            with self.subTest(src=src, show=show):
                self.assertEqual(self._bytes(self._batch(src, show, keep_duration=True)),
                                 self._bytes(self._batch(src, show)))

    def test_sony_tga_from_sws_and_eif_is_fitted_too(self):
        # David, 2026-11-06: the same bug on Sony TGA from an SWS or EIF (its
        # clips were fixed in release 2). Sony names from 0, with the clip name.
        def sony(src, show, **kw):
            d = tempfile.mkdtemp(dir=self.tmp)
            m._hula_run_batch([self.src[src]], d, m.HULA_TARGET_SONY_TGA, standard=show,
                              clip_name='RATE', clip_names=['RATE'], log=lambda *a: None, **kw)
            return os.path.join(d, 'RATE')
        names, greys = self._read(sony('sws_p25', '1080p50', keep_duration=True))
        self.assertEqual(names, [f'RATE{k:04d}.tga' for k in range(8)])
        self.assertEqual(greys[0::2], greys[1::2])
        names, greys = self._read(sony('eif_i50', '1080p50', keep_duration=True))
        self.assertEqual(names, [f'RATE{k:04d}.tga' for k in range(6)])
        self.assertEqual(greys, sorted(greys))
        self.assertEqual(len(self._read(sony('sws_p50', '1080p25', keep_duration=True))[0]), 3)
        for src, show in (('sws_p50', '1080p50'), ('sws_p25', '1080i50'), ('eif_i50', '1080i50')):
            with self.subTest(src=src, show=show):
                self.assertEqual(self._bytes(sony(src, show, keep_duration=True)),
                                 self._bytes(sony(src, show)))

    def test_without_keep_duration_nothing_changes(self):
        self.assertEqual(len(self._read(self._batch('sws_p25', '1080p50'))[0]), 4)
        self.assertEqual(len(self._read(self._batch('eif_i50', '1080p50'))[0]), 3)


class TestRossTga(unittest.TestCase):
    """Swift decision 85 (David, settled 2026-11-21/22): ONE output, "Ross TGA",
    the same frames as Sony TGA (1920x1080 32-bit, key in the alpha), written
    to <NAME>/<NAME>_0000.tga: an underscore, four digits, the first frame 0000.
    A Carbonite+ and a Vision both played `_0000` as a clip; a Vision took
    `_0001` as separate stills. Names: letters, digits, dashes, underscores and
    spaces, up to 32 characters (Ross's own limit), not starting with an
    underscore (Carbonite), case kept. Ross desks link a WAV by the SAME name,
    so the name is never changed silently: a bad one is refused."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        ff = m._get_ffmpeg_path('ffmpeg')
        cls.tmp = tempfile.mkdtemp(prefix='mh-ross-')
        q = lambda *a: None
        cls.mov = os.path.join(cls.tmp, 'src.mov')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', 'testsrc=size=192x108:rate=50', '-frames:v', '4',
                        '-c:v', 'prores_ks', cls.mov], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(cls.tmp, 'src'); os.makedirs(d)
        m.convert_clip(cls.mov, 1, d, video_standard='1080p50', include_audio=False,
                       split_fat32=False, log=q)
        cls.sws = os.path.join(d, '1.SWS')
        cls.eif = m.convert_clip_to_eif(cls.mov, d, log=q, out_name='0001', include_audio=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_the_name_rule(self):
        self.assertEqual(m.ross_clip_name('Sting_Goal'), 'Sting_Goal')
        self.assertEqual(m.ross_clip_name('  Match Day Goal-2  '), 'Match Day Goal-2')
        self.assertEqual(m.ross_clip_name('A' * 32), 'A' * 32)
        for bad in ('', '   ', None, 'A' * 33, '_Goal', 'Goal.v2', 'Goal/1', 'Goal%d',
                    'Éclair', 'Goal!', 'Goal\tWipe'):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                m.ross_clip_name(bad)

    def test_a_name_made_from_a_source_name(self):
        # The app's grey default: the source's name tidied, never refused.
        t = m.ross_tidy_name
        self.assertEqual(t('Sting_Goal'), 'Sting_Goal')
        self.assertEqual(t('Goal v2.final'), 'Goal v2_final')
        self.assertEqual(t('Éclair (Promo)!'), 'Eclair _Promo')
        self.assertEqual(t('__Opening'), 'Opening')
        self.assertEqual(t('***'), 'CLIP')
        self.assertEqual(len(t('Premier League Match Day Opening Titles 2026')), 32)
        for s in ('Goal v2.final', 'Éclair (Promo)!', '__Opening', '***',
                  'Premier League Match Day Opening Titles 2026', ' x ' * 20):
            with self.subTest(src=s):
                self.assertEqual(m.ross_clip_name(t(s)), t(s), 'a tidied name always passes')

    # TWO entries (David, 2026-11-23): a Ross contact says a Carbonite reads
    # from _001 and skips _000; the Carbonite manual says the same, the Acuity
    # manual (and a Vision, tested) says frame 0. The Carbonite+ test could
    # not tell a skipped first frame from none. Acuity / Vision: _0000;
    # Carbonite: _001, three digits, all four past 999 frames.
    ROSS = {'acuity': ('Acuity / Vision TGA', lambda n, i: f'{n}_{i:04d}.tga'),
            'carbonite': ('Carbonite TGA', lambda n, i: f'{n}_{i + 1:03d}.tga')}

    def _targets(self):
        return {k: (getattr(m, 'HULA_TARGET_' + k.upper() + '_TGA'), name)
                for k, (_, name) in self.ROSS.items()}

    def test_the_target_and_its_frame_names(self):
        self.assertEqual(m.HULA_TARGET_ACUITY_TGA, 'Acuity / Vision TGA')
        self.assertEqual(m.HULA_TARGET_CARBONITE_TGA, 'Carbonite TGA')
        for t in (m.HULA_TARGET_ACUITY_TGA, m.HULA_TARGET_CARBONITE_TGA):
            self.assertIn(t, m._HULA_TGA_TARGETS)
            self.assertTrue(m.tga_named(t))
        self.assertEqual(m.tga_frame_name(m.HULA_TARGET_ACUITY_TGA, 'Goal Wipe', 0), 'Goal Wipe_0000.tga')
        self.assertEqual(m.tga_start_number(m.HULA_TARGET_CARBONITE_TGA), 1)
        self.assertEqual(m.tga_frame_name(m.HULA_TARGET_SONY_TGA, 'GOAL', 0), 'GOAL0000.tga')
        self.assertEqual(m.tga_frame_name(m.HULA_TARGET_KFRAME_TGA, None, 0), '0001.tga')

    def _ross(self, src, std, name='Goal Wipe', target=None, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], d, target or m.HULA_TARGET_ACUITY_TGA, standard=std,
                          clip_name=name, log=lambda *a: None, **kw)
        return d

    def _sony(self, src, std, **kw):
        d = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], d, m.HULA_TARGET_SONY_TGA, standard=std,
                          clip_name='GOAL', log=lambda *a: None, **kw)
        return os.path.join(d, 'GOAL')

    @staticmethod
    def _frames(folder):
        return sorted(n for n in os.listdir(folder) if n.endswith('.tga'))

    def test_every_route_writes_ross_names_with_sonys_frames(self):
        for key, (target, want) in self._targets().items():
          for src in (self.sws, self.eif, self.mov):
            for std in ('1080p50', '1080i50'):
                with self.subTest(target=key, src=Path(src).suffix, std=std):
                    out = self._ross(src, std, target=target, clear_frames='both')
                    self.assertEqual(os.listdir(out), ['Goal Wipe'])
                    folder = os.path.join(out, 'Goal Wipe')
                    names = self._frames(folder)
                    self.assertEqual(names, [want('Goal Wipe', i) for i in range(len(names))])
                    self.assertGreater(len(names), 0)
                    sony = self._sony(src, std, clear_frames='both')
                    self.assertEqual(
                        [open(os.path.join(folder, n), 'rb').read() for n in names],
                        [open(os.path.join(sony, n), 'rb').read() for n in self._frames(sony)],
                        'the picture is byte for byte what Sony TGA writes')

    def test_the_show_fitting_names_ross_frames_too(self):
        # Decision 74.1's keep_duration: 25p into a 50p show, each frame twice.
        import subprocess
        ff = m._get_ffmpeg_path('ffmpeg')
        p25 = os.path.join(self.tmp, 'p25.mov')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=192x108:rate=25', '-frames:v', '3',
                        '-c:v', 'prores_ks', p25], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(self.tmp, 'sws25'); os.makedirs(d)
        m.convert_clip(p25, 1, d, video_standard='1080p25', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        for key, (target, want) in self._targets().items():
            with self.subTest(target=key):
                out = self._ross(os.path.join(d, '1.SWS'), '1080p50', name='Rate', target=target,
                                 keep_duration=True)
                self.assertEqual(self._frames(os.path.join(out, 'Rate')), [want('Rate', i) for i in range(6)])
                clip = tempfile.mkdtemp(dir=self.tmp)
                m._hula_convert_mov_to_tga(p25, clip, target, '1080p50',
                                           clip_name='Rate', log=lambda *a: None, keep_duration=True)
                m.tga_finish_names(os.path.join(clip, 'Rate'), target, 'Rate')
                self.assertEqual(self._frames(os.path.join(clip, 'Rate')), [want('Rate', i) for i in range(6)])

    def test_carbonite_widens_to_four_digits_only_past_999(self):
        # Every frame the same width, as Ross's rules ask, and in order.
        for count, want in ((999, lambda i: f'W_{i:03d}.tga'), (1000, lambda i: f'W_{i:04d}.tga')):
            with self.subTest(count=count):
                d = tempfile.mkdtemp(dir=self.tmp)
                for i in range(1, count + 1):
                    open(os.path.join(d, m.tga_frame_name(m.HULA_TARGET_CARBONITE_TGA, 'W', i - 1)), 'w').write(str(i))
                m.tga_finish_names(d, m.HULA_TARGET_CARBONITE_TGA, 'W')
                names = self._frames(d)
                self.assertEqual(names, sorted(want(i) for i in range(1, count + 1)))
                self.assertEqual(open(os.path.join(d, want(count))).read(), str(count))
                # Finishing twice changes nothing; Acuity is never renamed.
                m.tga_finish_names(d, m.HULA_TARGET_CARBONITE_TGA, 'W')
                self.assertEqual(self._frames(d), names)
        d = tempfile.mkdtemp(dir=self.tmp)
        open(os.path.join(d, 'W_0000.tga'), 'w').close()
        m.tga_finish_names(d, m.HULA_TARGET_ACUITY_TGA, 'W')
        self.assertEqual(self._frames(d), ['W_0000.tga'])

    def test_a_bad_name_writes_nothing(self):
        for src in (self.sws, self.eif, self.mov):
            for name in ('_Goal', 'A' * 33, ''):
                with self.subTest(src=Path(src).suffix, name=name):
                    for target, _ in self._targets().values():
                        self.assertEqual(os.listdir(self._ross(src, '1080p50', name=name, target=target)), [])


class TestTgaSound(unittest.TestCase):
    """Swift decision 87 (David, 2026-11-22): XVS / MLS TGA, Acuity / Vision TGA and
    Carbonite TGA (not MVS Sony TGA: 2.13.0 change list item 1) carry the row's sound as a WAV INSIDE the frames' folder,
    named after the clip (Ross links a WAV by the same name; Sony links by
    hand, so the place is only a convenience): 48 kHz stereo 24-bit, exactly
    the picture's length, a leading clear frame as silence. Written only when
    the row has sound and Include audio is on; other TGA outputs unchanged."""

    NAMED = {m.HULA_TARGET_SONY_LONG_TGA: 'Goal Sting', m.HULA_TARGET_ACUITY_TGA: 'Sting Goal',
             m.HULA_TARGET_CARBONITE_TGA: 'Sting_Goal'}

    @classmethod
    def setUpClass(cls):
        import subprocess
        ff = m._get_ffmpeg_path('ffmpeg')
        cls.tmp = tempfile.mkdtemp(prefix='mh-tgasound-')
        q = lambda *a: None
        cls.mov = os.path.join(cls.tmp, 'src.mov')
        # 10 frames at 50fps (0.2 s) with 0.3 s of sound: the sound runs past
        # the picture, as an SWS's may, so trimming is seen.
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=50:duration=0.2',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.3',
                        '-ac', '2', '-c:v', 'prores_ks', '-c:a', 'pcm_s24le',
                        cls.mov], check=True, stdin=subprocess.DEVNULL)
        assert len(m._clip_sound_stereo24(cls.mov)) > 9600, 'the fixture sound must outrun its picture'
        d = os.path.join(cls.tmp, 'src'); os.makedirs(d)
        m.convert_clip(cls.mov, 1, d, video_standard='1080p50', include_audio=True,
                       split_fat32=False, log=q)
        cls.sws = os.path.join(d, '1.SWS')
        cls.eif = m.convert_clip_to_eif(cls.mov, d, log=q, out_name='0001', include_audio=True)
        cls.quiet = os.path.join(cls.tmp, 'quiet.mov')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=50',
                        '-frames:v', '10', '-c:v', 'prores_ks', cls.quiet],
                       check=True, stdin=subprocess.DEVNULL)
        cls.tune = os.path.join(cls.tmp, 'Tune 1.wav')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi',
                        '-i', 'sine=frequency=1000:sample_rate=44100:duration=0.1',
                        '-ac', '1', '-c:a', 'pcm_s16le', cls.tune], check=True, stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, src, target, name, **kw):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], out, target, standard='1080p50', clip_name=name,
                          clip_names=[name], log=lambda *a: None,
                          keep_duration=True, **kw)
        return os.path.join(out, name)

    @staticmethod
    def _read(path):
        import wave
        with wave.open(path, 'rb') as w:
            fmt = (w.getframerate(), w.getnchannels(), w.getsampwidth())
            raw = np.frombuffer(w.readframes(w.getnframes()), np.uint8).reshape(-1, 3)
        v = (raw[:, 0].astype(np.int64) | raw[:, 1].astype(np.int64) << 8
             | raw[:, 2].astype(np.int64) << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        return fmt, v.reshape(-1, 2)

    def _frames(self, folder):
        return len([f for f in os.listdir(folder) if f.lower().endswith('.tga')])

    def test_every_named_output_carries_the_sound_beside_its_frames(self):
        for target, name in self.NAMED.items():
            for src in (self.mov, self.sws, self.eif):
                with self.subTest(target=target, src=os.path.basename(src)):
                    folder = self._run(src, target, name)
                    wav = os.path.join(folder, f'{name}.wav')
                    self.assertTrue(os.path.isfile(wav), os.listdir(folder))
                    fmt, got = self._read(wav)
                    self.assertEqual(fmt, (48000, 2, 3))
                    self.assertEqual(len(got), self._frames(folder) * 48000 // 50)
                    want = np.asarray(m._clip_sound_stereo24(src), np.int64)[:len(got)]
                    self.assertTrue(np.array_equal(got[:len(want)], want), 'the source\'s own sound')
                    self.assertFalse(got[len(want):].any(), 'any gap after it is silence')

    def test_a_clear_frame_at_the_start_is_silence_and_the_end_is_padded(self):
        name = 'Sting_Goal'
        folder = self._run(self.sws, m.HULA_TARGET_CARBONITE_TGA, name, clear_frames='both')
        _, got = self._read(os.path.join(folder, f'{name}.wav'))
        self.assertEqual(len(got), self._frames(folder) * 960)
        self.assertFalse(got[:960].any(), 'one frame of silence for the clear frame')
        want = np.asarray(m._clip_sound_stereo24(self.sws), np.int64)[:len(got) - 960]
        self.assertTrue(np.array_equal(got[960:960 + len(want)], want))
        self.assertFalse(got[960 + len(want):].any())

    def test_a_chosen_sound_file_is_used_and_padded_to_the_picture(self):
        name = 'Goal Sting'
        folder = self._run(self.quiet, m.HULA_TARGET_SONY_LONG_TGA, name, sound_files=[self.tune])
        fmt, got = self._read(os.path.join(folder, f'{name}.wav'))
        self.assertEqual(fmt, (48000, 2, 3))
        self.assertEqual(len(got), self._frames(folder) * 960)
        want = np.asarray(m._clip_sound_stereo24(self.tune), np.int64)
        self.assertTrue(np.array_equal(got[:len(want)], want))
        self.assertFalse(got[len(want):].any(), 'padded with silence')

    def test_no_sound_writes_no_wav(self):
        for kw, src in (({'include_audio': False}, self.sws), ({}, self.quiet)):
            with self.subTest(kw=kw, src=os.path.basename(src)):
                folder = self._run(src, m.HULA_TARGET_ACUITY_TGA, 'Goal', **kw)
                self.assertTrue(self._frames(folder))
                self.assertEqual([f for f in os.listdir(folder) if f.lower().endswith('.wav')], [])

    def test_mvs_tga_writes_no_wav(self):
        # 2.13.0 change list item 1 (David, 2026-11-24): an MVS records its
        # sound from embedded SDI and cannot import a WAV, so a WAV among the
        # frames could make a Select All at the desk fail. Its own sound, an
        # SWS's or EIF's, and a chosen sound file: none is written.
        self.assertFalse(m.tga_carries_sound(m.HULA_TARGET_SONY_TGA))
        for src, kw in ((self.mov, {}), (self.sws, {}), (self.eif, {}),
                        (self.quiet, {'sound_files': [self.tune]})):
            with self.subTest(src=os.path.basename(src)):
                folder = self._run(src, m.HULA_TARGET_SONY_TGA, 'GOAL', **kw)
                self.assertTrue(self._frames(folder))
                self.assertEqual([f for f in os.listdir(folder) if not f.lower().endswith('.tga')], [])

    def test_other_tga_outputs_are_unchanged(self):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([self.sws], out, m.HULA_TARGET_KFRAME_TGA, standard='1080p50',
                          clip_name='WIPE', log=lambda *a: None)
        wavs = [f for _, _, fs in os.walk(out) for f in fs if f.lower().endswith('.wav')]
        self.assertEqual(wavs, [])


class TestSonyLongTga(unittest.TestCase):
    """Swift decision 89 (David, 2026-11-23): a third Sony output, "XVS / MLS
    TGA (32CHAR)", stored as "Sony Long TGA", for the XVS-9000, XVS-G1 and
    MLS-X1: the same frames as Sony TGA, `Name/Name0000.tga`, names up to 32
    characters (a Sony user's MLS-X1 loaded 8-32, spaces, underscores, lower
    case; XVS-9000 manual: 32), letters, digits, spaces, dashes, underscores,
    case kept, and NOT ending in a digit: the desks take a trailing number as
    the frame number (MON101.. imports as "MON"). The WAV of decision 87."""

    LONG = m.HULA_TARGET_SONY_LONG_TGA

    @classmethod
    def setUpClass(cls):
        TestTgaSound.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, src, target, name, **kw):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([src], out, target, standard='1080p50', clip_name=name,
                          clip_names=[name], log=lambda *a: None, keep_duration=True, **kw)
        return os.path.join(out, name)

    def test_the_name_rule(self):
        ok = ('Goal Sting', 'goal_sting', 'Goal-Wipe', 'MATCHDAYGOALWIPEFORTHESECONDHALF', 'G')
        for v in ok:
            with self.subTest(name=v):
                self.assertEqual(m.sony_long_clip_name(v), v)
        self.assertEqual(m.sony_long_clip_name('  Goal Sting  '), 'Goal Sting')
        for bad in ('', '   ', None, 'A' * 33, 'Goal 2', 'Wipe1', 'Goal!', 'Éclair', 'Goal/1',
                    'Goal.v2', 'Goal%d', 'Goal\tWipe'):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                m.sony_long_clip_name(bad)

    def test_a_name_made_from_a_source_name(self):
        t = m.sony_long_tidy_name
        self.assertEqual(t('Goal Sting'), 'Goal Sting')
        self.assertEqual(t('Goal v2.final'), 'Goal v2_final')
        self.assertEqual(t('Goal 2'), 'Goal')
        self.assertEqual(t('Sting_01'), 'Sting')
        self.assertEqual(t('2026'), 'CLIP')
        self.assertEqual(t('Éclair (Promo)!'), 'Eclair _Promo')
        self.assertEqual(len(t('Premier League Match Day Opening Titles 2026')), 32)
        for s in ('Goal 2', 'Sting_01', '2026', 'Premier League Match Day Opening Titles 2026',
                  'Éclair (Promo)!', ' x ' * 20, 'A' * 31 + '9'):
            with self.subTest(src=s):
                self.assertEqual(m.sony_long_clip_name(t(s)), t(s), 'a tidied name always passes')

    def test_every_route_writes_sonys_frames_under_the_long_name(self):
        name = 'Goal Sting'
        for src in (self.mov, self.sws, self.eif):
            with self.subTest(src=os.path.basename(src)):
                folder = self._run(src, self.LONG, name, clear_frames='both')
                sony = self._run(src, m.HULA_TARGET_SONY_TGA, 'GOAL', clear_frames='both')
                tgas = sorted(f for f in os.listdir(folder) if f.endswith('.tga'))
                want = sorted(f.replace('GOAL', name, 1) for f in os.listdir(sony) if f.endswith('.tga'))
                self.assertEqual(tgas, want)
                self.assertEqual(tgas[0], 'Goal Sting0000.tga')
                for f in tgas:
                    self.assertEqual(Path(folder, f).read_bytes(),
                                     Path(sony, f.replace(name, 'GOAL', 1)).read_bytes(), f)
                self.assertTrue(os.path.isfile(os.path.join(folder, 'Goal Sting.wav')))

    def test_a_bad_name_writes_nothing(self):
        out = tempfile.mkdtemp(dir=self.tmp)
        m._hula_run_batch([self.sws], out, self.LONG, standard='1080p50', clip_name='Goal 2',
                          clip_names=['Goal 2'], log=lambda *a: None)
        self.assertEqual(os.listdir(out), [])

    def test_names_in_a_batch_are_checked(self):
        mode = m.BESPOKE_MODE_SONY_LONG
        self.assertEqual(m.normalise_bespoke_value(' Goal Sting ', mode), 'Goal Sting')
        self.assertIsNone(m.normalise_bespoke_value('Goal 2', mode))
        codes, problems = m._analyse_bespoke_ids([('a', 'Goal Sting'), ('b', 'goal sting'),
                                                  ('c', 'Wipe 1')], mode, self.tmp)
        self.assertEqual(codes, [m.BESPOKE_ISSUE_DUPLICATE, m.BESPOKE_ISSUE_DUPLICATE,
                                 m.BESPOKE_ISSUE_INVALID])
        self.assertIn('not ending in a digit', ' '.join(problems))


class TestSequenceSoundBesideTheFrames(unittest.TestCase):
    """David, 2026-11-23: a WAV named exactly after a TGA sequence, in its
    folder, is that sequence's sound (as MacHuna writes it for Sony and Ross,
    and as a Ross desk links it): the player plays it and the row takes it.
    Any other WAV in the folder is left alone."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='mh-seqsound-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seq(self, sub, names, wavs):
        d = os.path.join(self.tmp, sub); os.makedirs(d)
        for n in names:
            Path(d, n).write_bytes(b'x')
        for w in wavs:
            Path(d, w).write_bytes(b'RIFF')
        return d

    def test_the_wav_named_after_the_clip_is_found(self):
        for frames, wav in ((['Goal Sting0000.tga', 'Goal Sting0001.tga'], 'Goal Sting.wav'),
                            (['GOAL0000.tga', 'GOAL0001.tga'], 'GOAL.WAV'),
                            (['Sting_Goal_001.tga', 'Sting_Goal_002.tga'], 'Sting_Goal.wav'),
                            (['Wipe_0000.tga', 'Wipe_0001.tga'], 'wipe.wav'),
                            (['REPLAY.0001.tga', 'REPLAY.0002.tga'], 'REPLAY.wav')):
            with self.subTest(frames=frames[0]):
                d = self._seq(frames[0], frames, [wav, 'Music Bed.wav'])
                (base, files), = m._find_tga_sequences(d)
                self.assertEqual(m.sequence_sound_file(files[0], base), os.path.join(d, wav))

    def test_any_other_wav_is_left_alone(self):
        for frames, wavs in ((['GOAL0000.tga', 'GOAL0001.tga'], ['Music Bed.wav', 'GOAL2.wav', 'GOAL.aiff']),
                             (['0001.tga', '0002.tga'], ['.wav', 'Sound.wav']),
                             (['GOAL0000.tga', 'GOAL0001.tga'], [])):
            with self.subTest(frames=frames[0], wavs=wavs):
                d = self._seq(frames[0] + str(len(wavs)), frames, wavs)
                (base, files), = m._find_tga_sequences(d)
                self.assertIsNone(m.sequence_sound_file(files[0], base))


class TestSonyScz(unittest.TestCase):
    """Swift decision 91 (David, 2026-11-23): Sony SCZ written, read and
    played. An SCZ is a zip: numbered folders of frames (`NAME#000000.TGA` as
    the desk's own multi-clip export, uncompressed 32-bit bottom row first,
    one folder as fill and key; or Sony's `#000000.SFU`, a 4,096-byte header
    and one v210 plane with every word the other way round from an SWS, fill
    and key in two folders), a folder per sound, and LogicalMaterials.json:
    unique_name, folder, comment (the Memo), tags, frame_rate (2500/5000),
    physical_id {0 fill, 1 key, 2 sound}."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.tmp = tempfile.mkdtemp(prefix='mh-scz-')
        cls.frames = []
        rng = np.random.default_rng(7)
        for i in range(3):
            rgba = rng.integers(0, 256, (6, 8, 4), dtype=np.uint8)
            p = os.path.join(cls.tmp, f'SRC{i:04d}.tga')
            Image.fromarray(rgba, 'RGBA').save(p)
            cls.frames.append(p)
        ff = m._get_ffmpeg_path('ffmpeg')
        cls.wav = os.path.join(cls.tmp, 'Tune 1.wav')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=440:sample_rate=48000:duration=0.06', '-ac', '2',
                        '-c:a', 'pcm_s24le', cls.wav], check=True, stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _pixels(self, path):
        with Image.open(path) as im:
            return np.asarray(im.convert('RGBA'))

    def test_folders_tags_memo_and_rates_are_checked(self):
        self.assertEqual(m.scz_folder(''), '/Default_Folder/')
        self.assertEqual(m.scz_folder('  '), '/Default_Folder/')
        self.assertEqual(m.scz_folder('Match Day/Goals'), '/Match Day/Goals/')
        self.assertEqual(m.scz_folder('/Match Day/Goals/'), '/Match Day/Goals/')
        for bad in ('a/b/c/d/e/f', 'x' * 33, 'Goals:1', 'What?'):
            with self.subTest(folder=bad), self.assertRaises(ValueError):
                m.scz_folder(bad)
        self.assertEqual(m.scz_tags(' Premier League, Goals ,, '), ['Premier League', 'Goals'])
        self.assertEqual(m.scz_tags(''), [])
        with self.assertRaises(ValueError):
            m.scz_tags('x' * 25)
        self.assertEqual(m.scz_memo('  Arsenal v Spurs '), 'Arsenal v Spurs')
        with self.assertRaises(ValueError):
            m.scz_memo('x' * 256)
        self.assertEqual((m.scz_frame_rate(25.0), m.scz_frame_rate(50)), (2500, 5000))
        with self.assertRaises(ValueError):
            m.scz_frame_rate(29.97)

    def test_written_as_the_desk_writes_and_read_back_whole(self):
        dest = os.path.join(self.tmp, 'Match Day.scz')
        clips = [{'name': 'Goal Sting', 'folder': '/Match Day/Goals/', 'memo': 'Arsenal v Spurs',
                  'tags': ['Premier League', 'Goals'], 'frames': self.frames, 'sound': self.wav,
                  'frame_rate': 5000},
                 {'name': 'Still Slate', 'folder': '/Default_Folder/', 'memo': '', 'tags': [],
                  'frames': self.frames[:1], 'sound': None, 'frame_rate': 2500}]
        m.write_scz(dest, clips, log=lambda *a: None)
        import zipfile
        with zipfile.ZipFile(dest) as z:
            meta = json.loads(z.read('LogicalMaterials.json'))['logical']
            first = z.read('000001/Goal Sting#000000.TGA')
            sound = z.read('000002/Goal Sting.WAV')
        self.assertEqual(meta[0]['physical_id'], {'0': '000001', '1': '000001', '2': '000002'})
        self.assertEqual(meta[1]['physical_id'], {'0': '000003', '1': '000003'})
        self.assertEqual((meta[0]['unique_name'], meta[0]['folder'], meta[0]['comment'], meta[0]['tags'],
                          meta[0]['frame_rate'], meta[0]['sfu_scan_type']),
                         ('Goal Sting', '/Match Day/Goals/', 'Arsenal v Spurs', ['Premier League', 'Goals'],
                          5000, ''))
        self.assertEqual(first[:18], bytes([0, 0, 2]) + bytes(9) + (8).to_bytes(2, 'little')
                         + (6).to_bytes(2, 'little') + bytes([32, 8]))
        self.assertEqual(first[-26:], bytes(8) + b'TRUEVISION-XFILE.\0')
        self.assertEqual(len(first), 18 + 8 * 6 * 4 + 26)
        self.assertEqual(sound, Path(self.wav).read_bytes())
        got = m.read_scz(dest)
        self.assertEqual([(c['name'], c['folder'], c['memo'], c['tags'], c['fps'], c['frames'],
                           c['kind'], c['sound'] is not None) for c in got],
                         [('Goal Sting', '/Match Day/Goals/', 'Arsenal v Spurs', ['Premier League', 'Goals'],
                           50.0, 3, 'tga', True),
                          ('Still Slate', '/Default_Folder/', '', [], 25.0, 1, 'tga', False)])
        out = os.path.join(self.tmp, 'cache-a')
        made = m.extract_scz_clip(dest, 0, out, log=lambda *a: None)
        for src, f in zip(self.frames, made['files']):
            self.assertTrue(np.array_equal(self._pixels(f), self._pixels(src)), f)
        self.assertEqual(Path(made['sound']).read_bytes(), Path(self.wav).read_bytes())
        # The unpacked clip is an ordinary sequence with its WAV beside it.
        (base, files), = m._find_tga_sequences(out)
        self.assertEqual(len(files), 3)
        self.assertEqual(m.sequence_sound_file(files[0], base), made['sound'])

    def test_a_bundle_never_holds_two_clips_of_one_name_and_is_never_left_half_written(self):
        dest = os.path.join(self.tmp, 'Twice.scz')
        clip = {'name': 'Goal', 'folder': '', 'memo': '', 'tags': [], 'frames': self.frames,
                'sound': None, 'frame_rate': 5000}
        with self.assertRaisesRegex(ValueError, 'Goal'):
            m.write_scz(dest, [clip, dict(clip, name='goal')], log=lambda *a: None)
        self.assertFalse([n for n in os.listdir(self.tmp) if n.startswith('Twice')])

    def test_sony_sfu_frames_are_read(self):
        """A clip in Sony's own frame format: the SWS's own planes with each
        word turned round, as the desk's SFU files hold them (the first test
        archive, made that way, loaded on an MLS-X1, 2026-11-23)."""
        import subprocess, zipfile
        ff = m._get_ffmpeg_path('ffmpeg')
        mov = os.path.join(self.tmp, 'sfu.mov')
        subprocess.run([ff, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=1920x1080:rate=50',
                        '-frames:v', '2', '-c:v', 'prores_ks', '-profile:v', '4444',
                        '-pix_fmt', 'yuva444p10le', mov], check=True, stdin=subprocess.DEVNULL)
        d = os.path.join(self.tmp, 'sfu-sws'); os.makedirs(d)
        m.convert_clip(mov, 1, d, video_standard='1080p50', include_audio=False,
                       split_fat32=False, log=lambda *a: None)
        h = m.HulaSWSHeader(os.path.join(d, '1.SWS'))
        planes = []
        with open(os.path.join(d, '1.SWS'), 'rb') as f:
            for i in range(h.frame_count):
                f.seek(h.data_offset + i * h.plane_size); fill = f.read(h.plane_size)
                f.seek(h.data_offset + (h.frame_count + i) * h.plane_size); key = f.read(h.plane_size)
                planes.append((fill, key))
        head = m.SCZ_SFU_HEADER
        dest = os.path.join(self.tmp, 'Sony Own.scz')
        swap = lambda b: np.frombuffer(b, '<u4').astype('>u4').tobytes()
        with zipfile.ZipFile(dest, 'w') as z:
            for i, (fill, key) in enumerate(planes):
                z.writestr(f'000001/#{i:06d}.SFU', head + swap(fill))
                z.writestr(f'000002/#{i:06d}.SFU', head + swap(key))
            z.writestr('LogicalMaterials.json', json.dumps({'logical': [{
                'physical_id': {'0': '000001', '1': '000002'}, 'comment': '', 'folder': '/Default_Folder/',
                'unique_name': 'Sony Own', 'tags': [], 'trim_info': {}, 'frame_rate': 5000,
                'physical_last_modified_date': {}, 'sfu_scan_type': 'PROGRESSIVE'}]}))
        (clip,) = m.read_scz(dest)
        self.assertEqual((clip['name'], clip['kind'], clip['frames'], clip['fps']), ('Sony Own', 'sfu', 2, 50.0))
        made = m.extract_scz_clip(dest, 0, os.path.join(self.tmp, 'cache-sfu'), log=lambda *a: None)
        for (fill, key), f in zip(planes, made['files']):
            rgb, alpha = m._hula_decode_frame(fill, key, 1920, 1080)
            self.assertTrue(np.array_equal(self._pixels(f), np.dstack([rgb, alpha])), f)
        self.assertIsNone(made['sound'])

    def test_clip_names_for_an_archive_are_checked(self):
        """One per clip: each writes NAME.scz, so it is checked against the
        destination. One for the batch: the names live inside one archive,
        so only duplicates (any case) matter. The long Sony name rule."""
        d = os.path.join(self.tmp, 'names'); os.makedirs(d, exist_ok=True)
        Path(d, 'Goal Sting.scz').write_bytes(b'x')
        os.makedirs(os.path.join(d, 'Sub Sting'), exist_ok=True)
        rows = [('a', 'Goal Sting'), ('b', 'Sub Sting'), ('c', 'Wipe 2'), ('d', 'replay'), ('e', 'Replay')]
        codes, _ = m._analyse_bespoke_ids(rows, m.BESPOKE_MODE_SCZ, d)
        self.assertEqual(codes, [m.BESPOKE_ISSUE_EXISTS, None, m.BESPOKE_ISSUE_INVALID,
                                 m.BESPOKE_ISSUE_DUPLICATE, m.BESPOKE_ISSUE_DUPLICATE])
        codes, _ = m._analyse_bespoke_ids(rows, m.BESPOKE_MODE_SCZ_BUNDLE, d)
        self.assertEqual(codes, [None, None, m.BESPOKE_ISSUE_INVALID,
                                 m.BESPOKE_ISSUE_DUPLICATE, m.BESPOKE_ISSUE_DUPLICATE])
        self.assertEqual(m.bespoke_output_name('Goal Sting', m.BESPOKE_MODE_SCZ), 'Goal Sting.scz')

    def test_an_archive_too_big_for_the_disk_says_so_and_leaves_nothing(self):
        """A FAT32 stick holds no file over 4 GB: the write fails part way
        (EFBIG), and the user is told why in plain words, nothing left."""
        import errno, zipfile
        from unittest import mock
        dest = os.path.join(self.tmp, 'Huge.scz')
        clip = {'name': 'Huge', 'folder': '', 'memo': '', 'tags': [], 'frames': self.frames,
                'sound': None, 'frame_rate': 5000}
        real = zipfile.ZipFile.writestr

        def full(zf, info, data, *a, **k):
            raise OSError(errno.EFBIG, 'File too large')
        with mock.patch.object(zipfile.ZipFile, 'writestr', full), \
                self.assertRaisesRegex(ValueError, r'4 GB.*use One file per clip\.'):
            m.write_scz(dest, [clip], log=lambda *a: None)
        self.assertFalse([n for n in os.listdir(self.tmp) if n.startswith('Huge')])

    def test_written_with_the_fast_zip_setting(self):
        # David, 2026-11-24: the Sony user's MLS-X1 imported and played a
        # level-1 (fast) archive, so SCZ is written at level 1: about five
        # times quicker than the standard 6, files about 25% bigger.
        import zipfile
        from unittest import mock
        self.assertEqual(m.SCZ_ZIP_LEVEL, 1)
        seen = []
        real_ws, real_w = zipfile.ZipFile.writestr, zipfile.ZipFile.write
        def ws(zf, info, data, *a, **k):
            seen.append(k.get('compresslevel')); return real_ws(zf, info, data, *a, **k)
        def w(zf, path, arc=None, *a, **k):
            seen.append(k.get('compresslevel')); return real_w(zf, path, arc, *a, **k)
        dest = os.path.join(self.tmp, 'Fast.scz')
        clip = {'name': 'Fast', 'folder': '', 'memo': '', 'tags': [], 'frames': self.frames,
                'sound': None, 'frame_rate': 5000}
        with mock.patch.object(zipfile.ZipFile, 'writestr', ws), mock.patch.object(zipfile.ZipFile, 'write', w):
            m.write_scz(dest, [clip], log=lambda *a: None)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {1}, 'every member written at level 1')

    def test_the_4_gb_limit_is_recognised_as_windows_reports_it(self):
        # The M1's 2.13.0 review: Windows may report a write past 4 GB on a
        # FAT32 stick as ENOSPC (ERROR_DISK_FULL 112) or winerror 223
        # (ERROR_FILE_TOO_LARGE), not EFBIG as macOS does. A really full disk
        # must still be reported as full, not as the 4 GB limit.
        import errno
        big, free = 0xFFFF0000, 2 * 1024 ** 3
        hit = m._fat32_limit_hit
        self.assertTrue(hit(OSError(errno.EFBIG, 'File too large'), 1000, 0))
        self.assertTrue(hit(OSError(errno.ENOSPC, 'No space'), big, free))
        e = OSError(errno.EINVAL, 'x'); e.winerror = 223
        self.assertTrue(hit(e, 1000, free))
        self.assertFalse(hit(OSError(errno.ENOSPC, 'No space'), 1000, free), 'a small file: the disk is full')
        self.assertFalse(hit(OSError(errno.ENOSPC, 'No space'), big, 1024), 'no room left: the disk is full')
        self.assertFalse(hit(OSError(errno.EACCES, 'Denied'), big, free))

    def test_solid_key_for_ignore_key_on_tga_outputs(self):
        d = os.path.join(self.tmp, 'solid'); os.makedirs(d)
        for p in self.frames:
            shutil.copy(p, d)
        m.solid_key_tga_folder(d)
        for p in sorted(os.listdir(d)):
            px = self._pixels(os.path.join(d, p))
            self.assertTrue((px[..., 3] == 255).all())
            self.assertTrue(np.array_equal(px[..., :3], self._pixels(os.path.join(self.tmp, p))[..., :3]))


class TestRossNamesAreChecked(unittest.TestCase):
    """The app checks Ross names before converting, as it does Sony's (the
    bespoke mode 'ross'): invalid, used twice (case ignored: a Mac and a
    Windows disk both take GOAL and Goal as one folder), or already a folder
    in the destination."""

    def test_the_mode(self):
        self.assertEqual(m.BESPOKE_MODE_ROSS, 'ross')
        self.assertEqual(m.normalise_bespoke_value(' Goal Wipe ', 'ross'), 'Goal Wipe')
        self.assertIsNone(m.normalise_bespoke_value('_Goal', 'ross'))
        self.assertIsNone(m.normalise_bespoke_value('', 'ross'))
        self.assertEqual(m.bespoke_output_name('Goal Wipe', 'ross'), 'Goal Wipe')

    def test_problems(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, 'Taken'))
        rows = [('a.mov', 'Goal'), ('b.mov', 'GOAL'), ('c.mov', 'Taken'),
                ('d.mov', 'Bad.name'), ('e.mov', 'Fine One')]
        codes = m.bespoke_row_issues(rows, 'ross', d)
        self.assertEqual(codes, ['duplicate', 'duplicate', 'exists', 'invalid', None])
        text = '\n'.join(m.validate_bespoke_ids(rows, 'ross', d))
        self.assertIn('up to 32', text)
        self.assertIn('a folder called Taken', text)


class TestDaysLogIsAppended(unittest.TestCase):
    """Agreed 2026-11-21 (promised to a PC user): the day's log keeps every
    batch. It was opened with 'w', so each Convert wiped the earlier batches'
    errors from MacHuna_Log_DD-MM-YYYY.txt."""

    def test_two_batches_both_kept(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        q = lambda *a: None
        m._write_batch_log([(1, 'first.mov', 'ERROR: it broke')], d, '1080i50', q)
        m._write_batch_log([(2, 'second.mov', 'OK')], d, '1080p50', q)
        (name,) = [n for n in os.listdir(d) if n.startswith('MacHuna_Log_')]
        text = open(os.path.join(d, name), encoding='utf-8').read()
        self.assertIn('first.mov', text)
        self.assertIn('ERROR: it broke', text)
        self.assertIn('second.mov', text)
        self.assertLess(text.index('first.mov'), text.index('second.mov'), 'oldest first')
        self.assertEqual(text.count('MacHuna Conversion Log'), 2, 'each batch has its own heading')
        self.assertIn('Standard: 1080i50', text)
        self.assertIn('Standard: 1080p50', text)
        # Each batch says when it ran, so a day's batches can be told apart.
        self.assertEqual(len(re.findall(r'Time: \d\d:\d\d:\d\d', text)), 2)


class TestWorkFoldersNamed(unittest.TestCase):
    """2.16.0 (the M1, 2026-12-01): a conversion killed part way left its work
    in the system temp for good (16.6 GB for a 30-second SWS; Windows never
    clears it). Every engine work folder is named machuna-<pid>-, so the
    bridge can remove those whose process has gone."""

    def test_a_work_folder_is_named_with_this_process(self):
        with m._work_folder() as tmp:
            self.assertTrue(os.path.basename(tmp).startswith(f"machuna-{os.getpid()}-"), tmp)
            self.assertEqual(os.path.dirname(tmp), tempfile.gettempdir())
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(m.work_prefix("key-"), f"machuna-{os.getpid()}-key-")

    def test_no_temp_work_without_the_name(self):
        """Every temp folder or file the engine makes goes through work_prefix."""
        src = Path(m.__file__).read_text(encoding="utf-8")
        calls = re.findall(r"tempfile\.(?:TemporaryDirectory|mkdtemp|mkstemp|NamedTemporaryFile)\(([^)]*)\)", src)
        bare = [c for c in calls if "work_prefix" not in c and "dir=" not in c]
        self.assertEqual(bare, [], "temp work made without machuna-<pid>-")


class TestGxfRead(unittest.TestCase):
    """Grass Valley K2 Summit / Solo GXF read (David, 2026-12-08: "GXF to our
    supported formats", never the other way). A K2 graphic is two video
    tracks, the fill and its own key, plus mono sound tracks. `extract_gxf`
    unpacks one into a ProRes 4444 with the key as alpha, so every route takes
    it as any keyed clip. Levels as measured on a broadcaster's K2 files: an
    unlabelled DVCPRO HD file is video range (key 16 clear, 235 solid); an
    AVC-Intra file labelled full range keys from 4 to 1019. ffmpeg writes a
    GXF with ONE video track only (and only PAL or NTSC), so the two-track
    cases are built in MOV and MKV; the reading is the same ffmpeg demuxer
    path."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.tmp = tempfile.mkdtemp(prefix='mh-gxf-')
        ff = m._get_ffmpeg_path('ffmpeg')
        run = lambda args: subprocess.run([ff, '-y', '-v', 'error'] + args, check=True,
                                          stdin=subprocess.DEVNULL)
        lavfi = lambda spec: ['-f', 'lavfi', '-i', spec]
        sound = lavfi('sine=f=440:d=0.4:sample_rate=48000') + lavfi('sine=f=880:d=0.4:sample_rate=48000')
        # Video range, unlabelled, interlaced top field first: the left half
        # of the key solid (235), the right half clear (16).
        cls.video_range = os.path.join(cls.tmp, 'Opening Show.mov')
        run(lavfi('color=c=0xC04020:s=720x576:r=25:d=0.4')
            + lavfi('color=c=white:s=360x576:r=25:d=0.4,pad=720:576:0:0:black') + sound
            + ['-map', '0', '-map', '1', '-map', '2', '-map', '3',
               '-c:v', 'mpeg2video', '-pix_fmt', 'yuv422p', '-flags', '+ildct+ilme', '-top', '1',
               '-b:v', '30M', '-c:a', 'pcm_s16le', cls.video_range])
        # Full range, labelled: the key's codes 4 (clear) and 1019 (solid),
        # 10-bit, written exactly with FFV1.
        cls.full_range = os.path.join(cls.tmp, 'Closing Show.mkv')
        key = 'geq=lum=\'if(lt(X,240),1019,if(lt(X,480),64,4))\':cb=512:cr=512'
        run(lavfi('color=c=0xE0C0A0:s=720x576:r=25:d=0.4')
            + lavfi(f'color=c=black:s=720x576:r=25:d=0.4,format=yuv422p10le,{key},setparams=range=pc')
            + ['-map', '0', '-map', '1', '-c:v', 'ffv1', '-pix_fmt', 'yuv422p10le',
               '-color_range', 'pc', cls.full_range])
        # The same colour written video range: the fill should come out the same.
        cls.same_colour_video = os.path.join(cls.tmp, 'Closing Show video.mkv')
        run(lavfi('color=c=0xE0C0A0:s=720x576:r=25:d=0.4')
            + ['-c:v', 'ffv1', '-pix_fmt', 'yuv422p10le', '-color_range', 'tv', cls.same_colour_video])
        # A real GXF, one video track (a full-frame graphic) and two sounds.
        cls.one_track = os.path.join(cls.tmp, 'Coming Up.gxf')
        run(lavfi('color=c=0x2080C0:s=720x576:r=25:d=0.4') + sound
            + ['-map', '0', '-map', '1', '-map', '2', '-c:v', 'mpeg2video', '-pix_fmt', 'yuv422p',
               '-flags', '+ildct+ilme', '-top', '1', '-b:v', '30M',
               '-c:a', 'pcm_s16le', '-ar', '48000', cls.one_track])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _plane(self, path, plane):
        """One plane of the middle frame of `path`, as 16-bit values."""
        import subprocess
        out = subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', path,
                              '-vf', f'select=eq(n\\,5),extractplanes={plane},format=gray16le',
                              '-frames:v', '1', '-f', 'rawvideo', '-'],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        return np.frombuffer(out, '<u2').reshape(576, -1)

    def test_video_range_key_becomes_the_alpha(self):
        out = m.extract_gxf(self.video_range, os.path.join(self.tmp, 'a'), log=lambda *a: None)
        self.assertEqual(os.path.basename(out['file']), 'Opening Show.mov')
        self.assertTrue(out['key'])
        alpha = self._plane(out['file'], 'a')
        self.assertEqual(alpha[288, 100], 65535, 'key 235 is fully solid')
        self.assertLess(alpha[288, 600], 300, 'key 16 is clear')
        info = m.get_video_info(out['file'])
        self.assertEqual(info['frame_count'], 10)
        self.assertEqual(out['frames'], 10)
        s = m._first_video_stream(out['file'])
        self.assertEqual(s['codec_name'], 'prores')
        # ProRes reads back "tb" for top field first; the engine takes tt and tb alike.
        self.assertIn(s.get('field_order'), ('tt', 'tb'), 'interlaced, top field first, as the source')

    def test_every_sound_track_is_kept(self):
        import json, subprocess
        out = m.extract_gxf(self.video_range, os.path.join(self.tmp, 'b'), log=lambda *a: None)
        probe = json.loads(subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-of', 'json',
                                           '-show_streams', '-select_streams', 'a', out['file']],
                                          capture_output=True, text=True, check=True).stdout)
        self.assertEqual([s['channels'] for s in probe['streams']], [1, 1])
        # Track 1 left, track 2 right: the engine's dual-mono rule takes them.
        self.assertTrue(m._is_dual_mono(m.get_video_info(out['file'])))

    def test_full_range_key_from_4_to_1019(self):  # noqa: the key's three bands
        out = m.extract_gxf(self.full_range, os.path.join(self.tmp, 'c'), log=lambda *a: None)
        alpha = self._plane(out['file'], 'a')
        self.assertEqual(alpha[288, 100], 65535, 'key 1019 is fully solid (ffmpeg\'s lut stops 10-bit at 1020)')
        self.assertLess(alpha[288, 600], 300, 'key 4 is clear, not a faint veil')
        # 64 is 60 codes above clear on a 4-1019 scale: about 6%, not the
        # nothing it would be read as video range.
        self.assertAlmostEqual(alpha[288, 360] / 65535, 60 / 1015, delta=0.01)

    def test_full_range_fill_keeps_its_colour(self):
        # Full range read as full: the red fill's Y in a video-range copy is
        # where a video-range red is, not lifted or crushed.
        full = m.extract_gxf(self.full_range, os.path.join(self.tmp, 'd'), log=lambda *a: None)
        video = m.extract_gxf(self.same_colour_video, os.path.join(self.tmp, 'd2'), log=lambda *a: None)
        for plane in 'yuv':
            got = int(self._plane(full['file'], plane)[288, 100]) >> 6
            want = int(self._plane(video['file'], plane)[288, 100]) >> 6
            self.assertLess(abs(got - want), 4, f'{plane}: {got} against {want}')
        # The source's own Y differs well from that, so the test can tell.
        source = int(self._plane(self.full_range, 'y')[288, 100]) >> 6
        video_y = int(self._plane(video['file'], 'y')[288, 100]) >> 6
        self.assertGreater(abs(source - video_y), 20)

    def test_one_video_track_is_a_fill_with_no_key(self):
        out = m.extract_gxf(self.one_track, os.path.join(self.tmp, 'e'), log=lambda *a: None)
        self.assertEqual(os.path.basename(out['file']), 'Coming Up.mov')
        self.assertFalse(out['key'])
        self.assertNotIn('a', m._first_video_stream(out['file'])['pix_fmt'].replace('yuv', ''),
                         'no alpha: the engine treats it as a full-frame clip')
        self.assertTrue(m.get_video_info(out['file']).get('has_audio'))

    def test_sound_starts_at_the_in_mark(self):
        # A K2 file's own figures (the whoosh, measured 2026-12-08): In at
        # field 194, 960 samples a field, sound in blocks of 32,768 on a grid
        # from field 0; block 2 says field 205 (its start, 204.8, rounded
        # up). Block 1 really starts at 170.67, so 22,400 samples come off.
        self.assertEqual(m._gxf_sound_skip(194, 960, 32768, 205), 22400)
        # The grid is checked against block 2; a file that does not fit it
        # is taken as it stands, from its first sample.
        self.assertEqual(m._gxf_sound_skip(194, 960, 32768, 230), 0)
        # One block only: the grid alone. In at 0: nothing to skip.
        self.assertEqual(m._gxf_sound_skip(194, 960, 32768, None), 22400)
        self.assertEqual(m._gxf_sound_skip(0, 960, 32768, 35), 0)

    def test_sound_is_as_long_as_the_picture(self):
        import json, subprocess
        out = m.extract_gxf(self.one_track, os.path.join(self.tmp, 'h'), log=lambda *a: None)
        probe = json.loads(subprocess.run([m._get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-of', 'json',
                                           '-count_packets', '-show_streams', out['file']],
                                          capture_output=True, text=True, check=True).stdout)
        audio = [s for s in probe['streams'] if s['codec_type'] == 'audio']
        self.assertEqual({int(s['duration_ts']) for s in audio}, {10 * 1920},
                         'ten frames of sound at 48 kHz, every track')

    def test_a_damaged_file_says_so_plainly(self):
        bad = os.path.join(self.tmp, 'Broken.gxf')
        with open(bad, 'wb') as f:
            f.write(b'not a gxf' * 20)
        with self.assertRaises(ValueError) as said:
            m.extract_gxf(bad, os.path.join(self.tmp, 'g'), log=lambda *a: None)
        self.assertEqual(str(said.exception), 'Broken.gxf could not be read: it is damaged or not a GXF.')

    def test_a_file_with_no_picture_is_refused(self):
        import subprocess
        wav = os.path.join(self.tmp, 'Sound only.mov')
        subprocess.run([m._get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                        'sine=d=0.2', '-c:a', 'pcm_s16le', wav], check=True, stdin=subprocess.DEVNULL)
        with self.assertRaises(ValueError):
            m.extract_gxf(wav, os.path.join(self.tmp, 'f'), log=lambda *a: None)
