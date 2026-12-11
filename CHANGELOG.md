# Changelog — MacHuna

All notable changes to MacHuna are documented here.

---

## v1.25.1 — for MacHuna 2.16.0 rc2 (2026-12-11)

**A K2 GXF converts to QuickTime MOV.** MacHuna 2.16.0 pins it.

### Fixed
- **A GXF to QuickTime MOV with nothing else chosen was refused as "nothing to change".** Its clip is MacHuna's unpacked copy, a MOV, so decision 80's same-format rule took it for the user's own MOV (found in David's PC test of 2.16.0 rc1; the Mac does the same). `convert_clip_to_mov(from_unpacked=True)` now writes it: picture and key copied as they are, with the clip's own sound, not re-encoded. Tests: `TestSameFormatMov`, two cases (failed first).

## v1.25.0 — for MacHuna 2.16.0 (built 2026-12-10, tagged at release)

**Grass Valley K2 GXF read, and a killed conversion's work no longer left in the temp.** MacHuna 2.16.0 pins it.

### Fixed
- **A conversion killed part way no longer leaves its work in the system temp for good.** End task, a crash or a power cut skipped the tidy, leaving fill.v210, key.v210 and audio.pcm behind (16.6 GB for a 30-second SWS; Windows never clears its temp, and two filled the M1's disk). Every engine work folder is now named `machuna-<pid>-` (`work_prefix`, `_work_folder`), and MacHuna's bridge removes, when it starts, those whose process has gone. Tests: `TestWorkFoldersNamed` (failed first).

### Added
- **Grass Valley K2 GXF read (`extract_gxf`).** A K2 Summit / Solo GXF is unpacked into a ProRes 4444 at 10 bits with its second video track as the key (alpha), every sound track kept, frames, rate, interlace and field order as the source; a squeezed DVCPRO HD picture is stretched to square pixels horizontally only. Levels as the file says (unlabelled = video range; a full-range key's 4-1019 maps to clear-solid). Each sound track starts at the file's In mark and runs exactly as long as the picture: a K2 stores sound in 32,768-sample blocks on a grid, and the first block starts before the In mark (0.47 s on a K2's file, so ffmpeg alone plays it early). A damaged file says so in a sentence. Read only: MacHuna never writes GXF. Tests: `TestGxfRead` (10 cases, failed first).

## v1.24.2 — 2026-11-24

**SCZ files are written about three times quicker.** MacHuna 2.13.0 pins it.

### Changed
- **SCZ archives are zipped at deflate level 1, the fast setting (`SCZ_ZIP_LEVEL`), instead of the standard 6.** The Sony user's MLS-X1 imported and played a level-1 archive. A 85-frame 1080p50 clip now takes 5.2 s instead of 16.3 s, and the file is 161 MB instead of 128 MB. Nothing in the zip's headers changes.

## v1.24.1 — 2026-11-24

**The 4 GB limit is recognised on Windows too.** MacHuna 2.13.0 pins it.

### Fixed
- **SCZ: an archive too big for a FAT32 stick is reported in plain words on Windows as well as macOS.** macOS reports the 4 GB limit as EFBIG. Windows reports it as winerror 223, or as ENOSPC when the file is at the limit and the disk still has room (`_fat32_limit_hit`). A disk that is really full is still reported as full. Found in the PC port's review.

## v1.24.0 — 2026-11-24

**The desk formats release: Ross TGA, three Sony outputs, Sony SCZ written and read, and sound beside TGA frames.** MacHuna 2.13.0 pins it.

### Added
- **Ross TGA, two outputs** (Swift decision 85): Acuity / Vision TGA, `Name/Name_0000.tga` from 0000, and Carbonite TGA, `Name/Name_001.tga` from 001. Names up to 32 characters of letters, digits, spaces, dashes and underscores, not starting with an underscore (`ross_clip_name`, `ross_tidy_name`).
- **Sony TGA with long names** (target "Sony Long TGA", shown as XVS / MLS TGA (32CHAR); Swift decision 89): `Name/Name0000.tga`, up to 32 characters, case kept, not ending in a digit, because a Sony desk reads a trailing number as the frame number (`sony_long_clip_name`, `sony_long_tidy_name`).
- **Sony SCZ** (Swift decisions 91 and 92):
  - `write_scz` writes an archive the way the desk's own multi-clip export does: uncompressed 32-bit TGA frames named `NAME#000000.TGA`, with key and sound in one clip, the desk folder, tags, memo and rate.
  - `read_scz` and `extract_scz_clip` read Sony's own archives too, TGA or Sony's SFU frames.
  - The rules follow Sony's manual: folders at most 5 levels of 32 characters, tags 24, memo 255, 25 or 50 fps.
  - An archive too big for a FAT32 stick says so in plain words and leaves nothing behind.
- **A WAV beside named TGA frames** (Swift decision 87; `write_tga_sound`): 48 kHz stereo 24-bit, named after the clip, cut or padded to the picture's length, with clear frames as silence. It is written for Acuity / Vision, Carbonite and XVS / MLS TGA, **not** for MVS Sony TGA (`tga_carries_sound`): an MVS cannot import a WAV.
- **A TGA sequence's own WAV**, named after it in the same folder, is its sound (`sequence_sound_file`; Swift decision 90).
- **Ignore key for every TGA output:** `solid_key_tga_folder` gives a solid key.
- **LUTs that say what they do only in their title** (`SDR to HLG`, `HLG > SDR`, `PQ→SDR`): `read_cube` reads the direction from the title, and a side named HLG or PQ is BT.2020.

### Changed
- **The day's log is appended:** each batch is added with its time, instead of replacing the file.

### Fixed
- **Sony's `#` before the frame number** (`CLIP#000000.tga`, as an XVS-9000 exports) is part of the numbering. Such a sequence is now called "CLIP", not "CLIP#" (`_sequence_name`).

## v1.22.2 — 2026-11-15

**HDR is about ten times faster, with the same output to the bit.** MacHuna 2.11.2 pins it.

### Fixed
- **HDR took about a second a frame.** A 3 s camera-like clip to SWS took 169 s on the M5 with a LUT and 1.3 s without; the PC measured the same (104 s for a 3 s clip, 37 minutes for 60 s). The parity kit's clips are a fraction of a second, so start-up time hid it. Three changes, none of which moves a bit of the output:
  - `_cube_tetrahedral` finds each point's case once (from three comparisons) and reads its corners from the flat table, a block of points at a time, instead of masking each of the six cases over the whole frame: about 9 times faster, and a frame's peak memory 879 MB to about 370 MB.
  - `_first_of_each` groups a frame's colours with one plain sort, the position riding in the key's low bits, as `np.unique(return_index, return_inverse)` grouped them: about 4 times faster.
  - `_in_order`: frames go through the LUT on up to four threads (`_lut_workers`), read and written on the caller's thread, in order; Stop is checked as each frame is read. In all seven LUT loops (`_fill_through_lut`, `_rgba_through_lut`, `_lut_v210_file`, `_lut_rgba_file`, `_lut_tga_folder`, and with a LUT only, `convert_tga_seq_to_eif` and `convert_sws_to_eif`). More threads gave nothing: the work is bound by memory.
  `TestHdrLutSpeed`: the released maths kept as the reference, bit for bit on random, grid, tie, out-of-range and 10-bit inputs; grouping as np.unique; faster; under 500 MB a frame; in order; an error and Stop end it; every LUT loop threaded. The speed and memory tests failed on v1.22.1; six deliberate breaks were all caught. Parity kit 72 of 72 unchanged.

## v1.22.1 — 2026-11-14

**A LUT saved by a Windows tool is read.** MacHuna 2.11.1 pins it.

### Fixed
- **`read_cube` reads a .cube saved with a byte-order mark** (UTF-8 with BOM, or UTF-16, as Notepad and other Windows tools save). Such a good LUT was refused as "may be damaged". Found while writing the PC 2.11 brief; refused safely before, never a wrong picture. Test `test_a_cube_saved_by_windows_tools_is_read` (failed first). Parity kit unchanged (72 of 72, with the new HDR cases).

## v1.22.0 — 2026-11-14

**HDR: a user's own LUT on every route (Swift decision 78), and TGA/PNG sequences to SWS in BT.709.** MacHuna 2.11.0 pins it.

### Added
- **HDR LUTs.** `read_cube` reads and checks a 3D .cube (refused in plain words when it cannot be used) and what its header says (levels, what it does from its CICP lines, title, copyright and licence, input and output colour). Every route takes `lut={'path', 'levels', 'name'}` and puts it on the fill only, never the key (ITU-R BT.2408: an SDR key is used directly):
  - clips, stills and sequences to SWS: through the route's own filters at 16-bit 4:4:4 (`_fill_through_lut`), the LUT on each pixel's own colour, then ffmpeg's single reduction to v210. Applied after 4:2:2 instead, a broadcaster's textured card was 1.7% of pixels over 2 codes from their own HDR version; before, 0.009%.
  - sequences and stills to EIF: `_encode_eif_frame_from_rgba(lut=)`, before the 4:2:2 filter.
  - SWS and EIF sources: on their 4:2:2 (`_lut_v210_file`, `_lut_ycbcr_422`), said in the log.
  - every TGA output: `lut_tga_folder` on the finished frames (colour only; header kept; compressed frames written back uncompressed, the form both desks were proven with), said in the log.
  - QuickTime MOV from SWS, EIF and sequences: labelled as the LUT's output says (an SDR to HLG LUT: BT.2020 primaries, HLG, BT.2020 matrix, set on the frames).
  - `lut_refuses`: a clip labelled BT.2020 given a LUT that expects SDR is refused before anything is written.
  Against a broadcaster's real SDR wipe, their own HLG version and the LUT their chain uses: a clip through the SWS route matches to 0.4 of a 10-bit code on average; to K-Frame TGA 0.2 of an 8-bit level; an SWS to MOV 0.4. `TestHdrLut`, `TestHdrLutOnClips`, `TestHdrLutEveryRoute`, `TestHdrLutOnTga`, `TestHdrLutOnMov`, each failed first and falsified (31 breaks, all caught). Without a LUT nothing changes (parity kit).

### Fixed
- **TGA/PNG sequences to Kahuna SWS used SD colour maths (BT.601).** The fill command named no colour matrix, so ffmpeg converted the frames' RGB with its SD default: pure red Y'CbCr 324/360/960 where BT.709 is 250/409/960 (on screen, greens about 15% darker, reds and yellows a touch orange). The same frames to K-Frame EIF were right. Neutrals were never affected. `TestSequenceToSwsIsBt709`, fail-first. Parity: the 4 sequence-to-SWS cases differ by design (fill only); the next manifest records them.

## v1.21.1 — 2026-11-14

**HDR clips keep their colour values on the way to SWS and EIF** (a K-Frame user's report). MacHuna 2.10.1 pins it.

### Fixed
- **A clip labelled HDR (BT.2020, HLG or PQ) had its saturated colours changed when made into Kahuna SWS or K-Frame EIF.** Every route asked ffmpeg for BT.709 output, so it converted the colours (up to 73 Y and 58 chroma codes of 1023 on colour bars; on a broadcaster's real HLG wipe up to 18 Y and 9 Cb), and an HDR desk then read the converted values as BT.2020. SWS and EIF carry no colour label, so the values must go through as they came in: `_keep_values_and_say` now relabels a BT.2020 clip BT.709 before ffmpeg on `convert_clip` and `convert_clip_to_eif`, and the log says "Source is labelled HDR (BT.2020): its colour values are kept exactly as they are". Whites and greys were never affected. The broadcaster's HLG wipe now reaches SWS identical to a plain 4:2:2 conversion of its own values. TGA routes unchanged: they must read BT.2020 as BT.2020, and do (measured). `TestHdrSourceKeepsItsValues`, fail-first. Mac parity kit 46/46 unchanged.

## v1.21.0 — 2026-11-06

**From a K-Frame desk session (2026-11-05): K-Frame TGA fits every file to the show's format, Sony TGA from SWS and EIF keeps its length, and stills to K-Frame EIF.** MacHuna 2.10.0 pins it.

### Added
- **Stills to K-Frame EIF** (Swift decision 69, a K-Frame user's request; settled on a K-Frame 2026-11-05). `convert_still_to_eif(input_path, dest_dir, out_name, fps, log, cancel_event, description)` writes a ONE-FRAME EIF, which a K-Frame lists as a still, as its own PNG import (and as it exports a still). Made from the picture's RGB through `convert_tga_seq_to_eif`, the route that keyed identically to the desk's own import (an ffmpeg-made movie came out BT.601). PNG, TGA, TIFF, BMP and JPEG; a 16-bit grey TIFF, which Pillow clipped to white, is read as a 16-bit grey PNG. No sound or clear frames. `TestStillToKframeEif`, fail-first, falsified twice.

### Fixed
- **Sony TGA from a 25p SWS or EIF played at double speed at 1080p50** too (decision 74.2): tested in `TestKframeTgaFitsTheShow`; the engine already fitted any TGA target.
- **K-Frame TGA from a 25-a-second source played at double speed on a 50p desk** (found on a K-Frame, 2026-11-05: a K-Frame shows one TGA a frame, so 50 TGAs of a 2-second 25p clip played in 1 second; each frame written twice played right). Swift decision 74/74.1: the app asks the show's format (50p, 50i or 25p) and every file is fitted to it. `_hula_run_batch(..., keep_duration=True)` fits an SWS or EIF at 25 or 50 to a progressive show with the new `_fit_tga_folder_to_show`: woven 50i deinterlaced (a frame per field for 50p, a frame per frame for 25p), progressive at the other rate repeated or picked by time; a clip uses `_hula_convert_mov_to_tga(..., keep_duration=True)` as Sony TGA does. Files already in the show's format are byte for byte as before; off, nothing changes. Other rates keep today's handling.

## v1.20.1 — 2026-11-01

**A Kahuna SWS gets a Name and a Description, as the desk shows them** (found at a Kahuna on 2026-10-31). MacHuna 2.9.1 pins it.

### Fixed
- **An SWS's Description was always the source's file name.** A Kahuna shows two fields for a clip: Name (0x0FC, 11 characters) and Description (0x020, of which it shows 32). v1.20.0's `description=` set the Name only, and 0x020 was the source's file name with its ending (`CLIP50P.mov`), or a sequence's first frame (`STING0001.tga`), as K-Watch writes it. Every SWS route now takes `desk_description=`: typed, or the row's own name without its ending. The Name, unless typed, is the source's own (an SWS source's listed name), else taken from the row's own name, ending at a whole word (`_sws_desk_name_from`: "Home team line-up" gives "Home team"); a typed description leaves it as it is. An SWS made into a K-Frame EIF is described by its own Description, not its number. An SWS converted again keeps its own Name and Description (`sws_desk_fields`; an SWS from MacHuna before v1.19.0, which wrote the name at 0x0FB, keeps its whole name). Parity kit against 2.9.0: the 25 non-SWS cases identical; the 19 SWS cases differ in the Name and Description bytes only (pictures, key and sound byte for byte), by design.

## v1.20.0 — 2026-10-29

**Release 2 from a PC tester's report, item by item, each tested by David on his Mac.** Pictures that are not 16:9 placed in the frame, not stretched; a separate key for any source (clips, sequences, stills, SWS and EIF), its own key removed, the key saved on its own, a keyed file used as a key by its alpha; a description for Kahuna SWS on every route, empty meaning the row's own name; Sony TGA and TGA Sequence from a clip keep its length at the standard's rate. Parity kit against 2.8.0: 39 of 44 cases identical, the 5 sequence and still SWS cases differing only in the clip name bytes (by design). MacHuna 2.9.0 pins it.

### Fixed
- **A clip made into Sony TGA or a TGA Sequence kept one TGA per source frame, whatever the standard** (David's test, 2026-10-28: a 25p clip as Sony TGA at 1080p50 played at twice the speed). Measured through the bridge for five clip rates (25p, 50p, 50i, 29.97p, 59.94p) at five standards: a 25p or 50i clip at 1080p50 came out half length, 50p at 1080p25 twice as long, and 29.97 and 59.94 clips wrong on every 50 Hz standard. Both now take the rule SWS uses (`convert_clip`), so the clip keeps its length at the standard's rate: a progressive clip at another rate has frames repeated or picked by time (decision H, `_retime_tga_folder`); an interlaced clip on a progressive standard is deinterlaced, then picked; and they refuse exactly what SWS refuses (`_interlaced_rate_note` for interlaced to another interlaced rate). Sony TGA through `keep_duration=True` on `_hula_convert_mov_to_tga`. Measured again: every combination 1.00 of the clip's length or refused, the refusals the same as SWS's; the combinations that were right are unchanged. **K-Frame TGA is unchanged**: it has no Video standard (decision 44), and the desk plays the frames at its own format.

### Added
- **A separate key** (decision 68.3, from a PC tester's report): a fill and a key that live apart (a sequence and its key folder, a clip and a matte, any picture) are converted as one keyed source. `merge_separate_key` writes the fill with the key merged in, and the ordinary routes convert that, so they are untouched and a row with no separate key converts exactly as before (parity kit 44 of 44 identical). The fill passes through bit for bit: a sequence or still as keyed TGAs of the same names (16-bit PNGs as 16-bit PNGs), a clip as a lossless FFV1 MOV keeping its rate, frame count, field order, colour tag, pixel shape and sound. The key is read by brightness, white solid and black clear, and replaces any key the fill had (David). The same size, and the same length or a one-frame key used for every frame, or it is refused with both counts (`separate_key_problem`), checked again at Convert. Measured on the converted SWS against the same fill converted without a key: the fill planes byte for byte the same and the key 64 / 940 / between, first and last frame, for clip, sequence and still fills with clip, sequence and still keys, through the bridge to all six formats. Found on the way and fixed before it shipped: a clip that records no pixel shape (many made from frames) was refused by ffmpeg, exit status 234, because the key was given 1:1 and the fill left unset (David's test);  ffmpeg converted a key whose tags differed from the fill's before merging (black came out 119), and a one-frame key stopped the merge after one frame. Each test fails with its fix taken out. Noted, not changed: a keyed clip tagged video range and BT.709 gives a white key of 943 in an SWS, not 940, with or without a separate key.
- **A fill's own key removed** (decision 68.3, Remove Key in the Key window): `strip_own_key(kind, path, files, work_dir)` writes the fill without its key into the working folder (a clip as a lossless FFV1 MOV keeping rate, frame count, field order, colour tag, pixel shape and sound; a sequence or still as RGB TGAs of the same names, or 16-bit PNGs for 16-bit PNG frames), and the ordinary routes convert it as a file that never had one. Measured: an SWS made from it has no key plane and a picture byte for byte the same as Ignore key gives. The source file is never changed.
- **Save Key As** (decision 68.3): `save_key(kind, path, files, out, base, key_path=None)` writes the key a row will use (its own, or one chosen for it) on its own as grey pictures, white solid and black clear, in the form a separate key is read in: a sequence as a folder of frames named `base` and the fill's own numbers (TGAs, or 16-bit PNGs), a still as one picture, a clip as a ProRes 422 HQ matte at video levels (black 64, white 940, measured; ffmpeg's own conversion of a high-bit grey gave 943) keeping rate, frame count, field order and pixel shape. Never writes over anything. Measured: a sequence's key comes back exactly, a clip's within 2 of 255 (ProRes).
- **A key for an SWS or an EIF** (decision 68.3, part 2): `merge_separate_key`, `strip_own_key` and `save_key` take `'sws'` and `'eif'` rows. A working copy keeps the fill and the sound byte for byte and changes only the key: an SWS gets new key planes (or none, its header's key and sound fields set as `build_sws_header` sets them), an EIF new key bits 29:20 in every word (or 940, as Ignore key writes), its .eaf copied beside it. The ordinary routes then convert the copy as any keyed SWS or EIF. A key's levels are mapped exactly, black 64 and white 940, read at the key's own depth (ffmpeg's own conversions gave white 937 for a grey PNG, 65283 for 8 bits widened to 16, and 937 for a 10-bit clip through RGB; a video-levels clip is read by its own luma). An SWS's or EIF's key saves as a ProRes 422 HQ matte, its values written unchanged; saved and put back, the key plane is identical. A split SWS is read as one. An SWS or EIF is not read as a key itself.
- **A keyed file chosen as a key gives its own key** (decision 68.3, David 2026-10-29: a MOV with alpha chosen as a key "looks like garbage"). `separate_key_uses_alpha` says whether a key's alpha has clear areas (its first, middle or last frame); if so, `merge_separate_key` reads that alpha as the key (written first as an exact grey matte, lossless for a clip), not the picture's brightness. A matte exported at 32 bits with a solid alpha is still read by its brightness.
- **A key merged into a clip was squeezed when the labels differed**: a fill labelled tv only and a key labelled tv and BT.709 (Save Key As writes its mattes so) had ffmpeg convert the key to match, black 64 and white 943 of 1023 in the alpha, 119 to 872 in an SWS. The key is now given all four of the fill's labels, "unknown" where the fill has none.
- **Save Key As from a clip is exact**: the alpha is read at 16 bits (exact from 8- and 12-bit alpha) and mapped to 64 to 940 by MacHuna (`_clip_alpha_y10`, `_write_matte`); ffmpeg's grey-to-video conversion had put a mid grey 2 of 876 high.

- **A description for Kahuna SWS** (release 2, item 10): `description=` on all five SWS routes (`convert_clip`, `convert_still`, `convert_tga_sequence`, `convert_sws_to_sws`, `convert_eif_to_sws`) sets the name a Kahuna lists (0x0FC, 11 characters), case and spaces kept, as K-Watch and Kahuna Manager write it (`_sws_clip_name`).

### Changed
- **An SWS with no description is named after its row, on every route** (David, 2026-10-29): a sequence wrote its first frame's name ("PROMO3_60_0001", listed as "PROMO3_60_000"; "0001" for frames numbered only) and a still "<number>_1_000"; both now write the name the list shows (`_sequence_name`, the file name), cut to 11. Clips, SWS and EIF sources are unchanged. Measured with the parity kit against the previous engine: of 44 cases, the 5 sequence and still SWS cases differ, and only in those name bytes.
- **A picture that is not 16:9 is placed in the frame, not stretched** (decision 68.2, from a PC tester's report). Kahuna SWS, K-Frame EIF, K-Frame TGA and Sony TGA stretched every picture to 1920x1080: a 608x32 strip filled the screen, 4:3 video came out wide. Now, judged by the shape on screen (`get_video_info` reads the sample aspect, so 1440x1080 HDV and 720x576 widescreen still fill): a still or sequence is centred at its own size, shrunk to fit if bigger, as Kahuna Manager places a graphic; a clip is fitted with bars. Around a picture with a key is clear; around one without is black and no key is added (David). One rule, `_fit_on_frame`, and one filter, `_fit_filter`, used by every route (stills, clips and sequences to SWS, clips and sequences to EIF, clips to K-Frame and Sony TGA). TGA Sequence and MOV keep the source's own size, unchanged. 16:9 is untouched: the parity kit gives 44 of 44 identical. Measured on the files for every route, with the key's position checked against the picture's; every route test fails on v1.19.0.

---

## v1.19.0 — 2026-10-28

**From a PC tester's report, item by item, each tested by David on his Mac.** SWS clip names keep their first letter on a Kahuna; frames named only with numbers and numbered PNGs are sequences; 25p clips to an interlaced standard are kept frame for frame (PsF); the TGA rate (50 | 25i | 25p) for TGA sequences, with K-Frame EIF weaving a 50p render for an interlaced desk; a row converted again replaces its own untouched output; several PNG stills that failed now convert. Parity kit: the 25 non-SWS cases identical, the 19 SWS cases differing in the clip name only (by design). MacHuna 2.8.0 pins it.

### Fixed
- **A Kahuna listed every SWS clip name without its first letter.** `build_sws_header` wrote the name at 0x0FB; K-Watch (9.7 Release 5) and Kahuna Manager both write it at **0x0FC** with 0x0FB zero, and the desk reads from 0x0FC, so "Lower_Third" was listed as "ower_Third" (a PC tester's Kahuna, 2026-10-28). Present in every SWS MacHuna has written. Now at 0x0FC, 11 characters at most, a null kept at 0x107: the field 0x0FB-0x107 is byte for byte that of two K-Watch files that play on a Kahuna and a Kahuna Manager file. Fail-first tests read the name the way the desk does. Parity kit: the 19 SWS cases differ in the name field and the (blanked) timestamps only, checked byte by byte across all 153 files; the other 25 cases are identical. **Still to confirm on a Kahuna.**
- **A folder of frames named only with numbers came in as several sequences.** `_GENERIC_TGA_RE` (`^(.+?)...`) took the first digit as the sequence's name, so 000.tga to 229.tga became sequences "0", "1" and "2", split at every hundred (a PC tester, 2026-10-28), and a four-digit folder of 1000 frames or more, such as MacHuna's own K-Frame TGA or TGA Sequence output read back, or a desk export, split at frame 1000. The base may now be empty (`^(.*?)...`): one sequence, named after its folder (`_sequence_name`; it was listed as "0"). Every name with a letter in it groups exactly as before: checked against the old rule in the tests and over all 300 distinct TGA names in the test media, where only the 250 all-digit names changed. Parity kit 44 of 44 identical.

### Added
- **`replaceable` on the name check** (`validate_bespoke_ids`, `bespoke_row_issues`; decision 68): names the app knows are a row's own output from this session, untouched since, which converting that row again after a setting changed replaces. Those exact names are not "already there"; every other file still is, and a duplicate is still a duplicate. The checking of "own" and "untouched" is the app's and the bridge's (a stamp of size, time and, for a folder, file count, re-checked at the moment of replacing). Fail-first tests.
- **The TGA rate: how many TGAs make one second** (decision 67; `source_rate` on `convert_tga_sequence` and `convert_tga_seq_to_eif`, with `interlaced_out` for EIF). 'field' (50 for a 50Hz desk) and 'interlaced' (25i) are the old `source_interlaced` off and on, byte for byte on SWS at 1080i50, 1080p50 and 1080p25; 'frame' (25p) is new: one TGA per frame for an interlaced desk (PsF) or a 25p one, each TGA twice for a 50p one (byte for byte what a sequence of every TGA twice makes). Until now a 25p render could only be PsF by turning on "TGA source interlaced", and on a 50p desk it played at double speed or was softened by deinterlacing.
- **K-Frame EIF weaves a 50p TGA render for an interlaced desk**, as SWS and the TGA formats always have: top field from one TGA, bottom from the next, 25 frames a second. It took one TGA per frame at 25, so the render played at half speed on a 50i K-Frame. Measured on the files: half the frames, each field from the right TGA, in order.
- **A 25p clip to 1080i50 (and 29.97p/30p to 1080i59.94/60) keeps every frame whole: PsF** (decision 67, from a PC tester who was refused it with an error too long to read). Each progressive frame becomes one interlaced frame with both fields from the same picture, so speed and length are the clip's own; it was refused since v1.6 pending a desk test that never happened. `_p_to_i_field_map` answers '' (no filter) for a frame-rate source; clip to Kahuna SWS and SWS to SWS (1080p25 to 1080i50 passes the pictures through unchanged) keep the frame count; K-Frame TGA, Sony TGA and EIF already did. Before: Kahuna SWS and TGA Sequence refused it. Measured on the files for every format: 10 frames of a 10-frame clip, both fields equal in every frame, in order, the sound kept whole. Any other rate (24p to 1080i50) is still refused. **Still to see on a Kahuna.**
- **Numbered PNGs are a sequence, exactly as numbered TGAs are** (David, 2026-10-28, from a PC tester whose five numbered PNGs came in as five stills). Found by folder, by any one frame, and offered in the Open panel by their first frame; a PNG and a TGA sequence of one name stay apart; a PNG alone, or unnumbered, is still a still. Input only: there is no PNG output. Proved against **TGA twins** (the same pixels written as TGA, the proven route) for nine kinds of PNG (RGBA, RGB, grey, grey with alpha, palette, palette with transparency, RGB with a transparent colour, 16-bit grey, 16-bit RGBA): byte for byte the same file on Kahuna SWS, K-Frame EIF (with and without clear frames), QuickTime MOV, the TGA outputs' frame reading and stills, except 16-bit RGBA, which keeps its extra precision as it did in 2.7.0 and is held to its twin within it (5 of 1023 in SWS, two 8-bit steps in 12-bit ProRes).

### Fixed
- **PNG stills that failed or came out wrong** (found while building the above; live in 2.7.0; measured against TGA twins with the engine's own SWS decoder): **greyscale, palette, palette-with-transparency and 16-bit greyscale PNGs failed to convert**, and a **greyscale-with-alpha PNG's key sat one pixel out at its left and right edges** (920 pixels of 2 million in the test picture; not visible in the player). The key test (`'a' in pix_fmt`) called "gray" and "pal8" keyed, so a key was looked for in a picture with none; ffmpeg cannot take a key from a palette; and ffmpeg's grey-with-alpha key was placed a pixel out at its edges. A PNG's key now comes from its own header (`has_transparency_data`), and a PNG that is not RGBA, or RGB without transparency (`_png_plain`), is read as its TGA twin would be (`_open_frame`: to 8-bit RGB or RGBA; 16-bit grey to its top byte, as Pillow would clip it to white). RGB(A) PNGs at 8 or 16 bits, what renderers write, are read exactly as before. The EIF route's clear frames now see a palette PNG's key. *(Corrects the first version of this entry, commit 4da5623, which said 16-bit RGBA stills came out in wrong colours: a test script had misread the SWS plane, which is byte-swapped v210. 16-bit RGBA was right in 2.7.0 and is left as it was. Measured since with the engine's own decoder, `_v210_plane_to_yuv`, component by component.)*
---

## v1.18.0 — 2026-10-27

**Your own description for an EIF.** Every output is unchanged unless a description is given: the parity kit gives 44 of 44 identical files on the Mac. MacHuna 2.7.0 pins it.

### Added
- **`description` on every EIF writer** (`convert_clip_to_eif`, `convert_tga_seq_to_eif`, `convert_sws_to_eif`). The clip name in an EIF's header is what a K-Frame shows as the clip's description, and it was always the source's file name; a K-Frame user asked to type a shorter one for long names (2026-10-27). Given, it replaces the file name; blank or absent, the file name, exactly as before. Either way in capitals and at most 31 characters (`_eif_description`). The file name (0001.eif) is unchanged. Fail-first tests through all three writers, read back from the file; the feature broken once and caught.

---

## v1.17.1 — 2026-10-21

**Stop stops.** Every finished output is unchanged: the parity kit gives 44 of 44 identical files on the Mac. MacHuna 2.6.0 pins it.

### Fixed
- **Stop now stops the conversion in progress, within half a second, and leaves nothing behind** (David pressed Stop on a long conversion and "nothing happened"). `request_stop()` / `clear_stop()`: Stop kills the running ffmpeg, no new ffmpeg starts, and the long processing loops (the v210 byte-swap, the SWS write) stop where they are, raising `ConversionStopped`. A killed ffmpeg used to return as if it had finished, so the routes went on with its cut-short output; it now raises. An SWS whose writing is stopped is removed, never left short under its real name. Measured through MacHuna 2's bridge with a 30 s 1080p50 clip: before, EIF stopped 49 s after Stop and SWS and TGA Sequence ignored it and wrote their files; now every route stops in under 0.5 s, pressed at 1, 4, 9 or 15 s. Fail-first tests, each protection broken once and caught.

---

## v1.17.0 — 2026-10-20

**EIFs of any length, except on a FAT drive.** Every output under 4 GB is unchanged: the parity kit gives 44 of 44 identical files on the Mac. MacHuna 2.6.0 pins it.

### Changed
- **The 517-frame EIF limit now applies only on a FAT drive** (David, 2026-10-20). An EIF's header holds where its picture ends in 32 bits, so past 517 frames at 1080 (about 10.3 seconds at 50fps) the field overflows, and MacHuna refused such clips. Then a K-Frame exported a 1440-frame, 11.9 GB clip (its `.isf`, an EIF with magic 05) to an exFAT stick with that field WRAPPED, imported it back and played all 28.8 seconds. So the field now wraps the same way (no reader uses it; they go by the frame count), and the refusal stays only where the limit is real: a FAT32, FAT16 or FAT12 drive, which holds no file over 4 GB. exFAT is not FAT here. The file system is asked of the system itself (`statfs` on macOS, `GetVolumeInformationW` on Windows), never guessed from a name; the message points at an exFAT stick or QuickTime MOV, and nothing is written.
- **Proof:** fail-first tests; the FAT32 / exFAT / APFS test mounts two small disk images in a scratch folder and fails when detection is broken; a 1500-frame (30 s) keyed EIF with sound, 12.4 GB, written through MacHuna 2's bridge and read back: frame count, the wrapped field, the .eaf (1,440,000 samples, 30.00 s), and the picture and key of the last frame.

---

## v1.16.1 — 2026-10-20

**Finished EIFs no longer go missing in an iCloud folder.** The files MacHuna writes are unchanged: the parity kit gives 44 of 44 identical files on the Mac. MacHuna 2.5.6 pins it.

### Fixed
- **An unfinished EIF is written inside a hidden folder, not as a hidden file** (David, 2026-10-20). Since v1.12.0 (Decision L) an EIF and its .eaf were written as `.<name>.partial` and renamed when complete. In a folder iCloud syncs (Desktop and Documents, when "Desktop & Documents Folders" is on), iCloud marks a dot-named file hidden, sometimes seconds later, and the mark survives the rename, so finished EIFs vanished from Finder and could not be dragged. They now go in `<destination>/.machuna-partial/<name>.partial`, under a plain name, and the folder is removed once empty. Measured through MacHuna 2's bridge in an iCloud folder: v1.16.0 left 7 of 12 EIFs hidden, this none of 18; the same rename outside iCloud never hid anything. Fail-first test on all three EIF routes; breaking the folder's clean-up fails 20 existing tests.

---

## v1.16.0 — 2026-10-18

**Ignore key for QuickTime MOV, and three fixes found while building the PC version.** Every Mac output is unchanged unless Ignore key is ticked for a MOV: the parity kit gives 44 of 44 identical files on the Mac. MacHuna 2.5.5 pins it.

### Added
- **Ignore key for QuickTime MOV** (David, 2026-10-17): `no_alpha` on every route that writes a MOV (`_hula_convert_mov`, `_hula_convert_eif_to_mov`, `convert_tga_seq_to_mov`) and on `_prores_cmd`. The MOV is ProRes 4444 with no alpha channel at all, not a solid white one; a clear frame on it is opaque black. Off (the default) writes exactly what it did before. Fail-first test reading the written file's pixel format and picture on all three routes; broken on purpose, it fails.

### Fixed
- **A clip's TGA rounds the same on every processor.** On Intel/AMD ffmpeg's scaler took a CPU-specific shortcut, so a TGA made from a 10-bit 4:2:2 clip differed from the Mac's by up to 3 levels of 255 (found by the PC's parity kit). The colour conversion is now done by a scale filter set `bitexact`. Apple silicon writes the same as before. A guard test fails if any extraction converts without it (proved by breaking it two ways).
- **"FFmpeg is missing" now gives the right advice in the apps:** reinstall MacHuna, not `brew install ffmpeg`, which only applies when running from source (found by the M1).
- **A MOV name Windows cannot hold is refused before Convert:** `CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9` (with any extension), and a name ending in a space or a dot. Kahuna and K-Frame desks are Windows machines, and so is the PC version.

---

## v1.15.4 — 2026-10-15

**ffmpeg can no longer read the requests meant for MacHuna.** Found by the PC version's first bridge test on Windows, and reproduced on a Mac. The files MacHuna writes are unchanged.

### Fixed
- **Every program the engine starts gets its own empty input** (`stdin=DEVNULL`, 15 places). ffmpeg reads its input for keys, and it inherited the input of whatever started it: in MacHuna 2.x, the bridge's request pipe. On a Mac a request sent during a conversion could lose its first byte, and a `q` reaching ffmpeg (from a file name such as "Squad.mov") stopped the job early while reporting success: 112 of 150 frames in the test. It is a race, so rare, but its result was a short clip marked as converted, or a Stop that did nothing. On Windows ffmpeg hung after finishing until the next request arrived.
- **Proof:** a fail-first test sends `q` and a request into a running conversion and requires the request to arrive whole and every frame to be written; a guard fails if any child process is started without its own input (proved by breaking it).

**Still to fix, outside the engine:** MacHuna 2.x's `bridge.py` starts two programs of its own the same way; MacHuna 2.5.4 fixes them and moves to this engine.

---

## v1.15.3 — 2026-10-15

**Clip names in any language work on Windows.** Found by the PC version's first test runs. Nothing changes on a Mac, which always uses UTF-8.

### Fixed
- **ffprobe's report on a clip is read as UTF-8, never the computer's own code page.** On Windows a clip named in Cyrillic (and some other names) could not be read at all: `get_video_info` and `sound_file_info` failed on a byte the Western code page has no meaning for.
- **Both conversion logs are written in UTF-8.** On Windows a Polish, Cyrillic or Greek clip name left a half-written log, cut off at the name.
- The Tk app's settings file names UTF-8 too.
- **A guard keeps it so:** a test fails if any text read or write, or any text subprocess call, in `machuna.py` leaves out its encoding (proved by breaking it). The tests' own reads of `machuna.py` name UTF-8, so the suite runs on Windows without Python's UTF-8 mode.

**Known, outside the engine:** MacHuna 2.x's `bridge.py` (in the MacHuna-Swift repo) reads its requests with the default encoding; a PC app driving it must run Python in UTF-8 mode or have it changed there.

---

## v1.15.2 — 2026-10-15

**Tests only. The engine's code is identical to v1.15.1** apart from the version number. Released so the PC version can pin a tag whose suite is green on Windows.

### Fixed
- **Two v1.15.1 tests could fail by chance.** They compare two SWS conversions byte for byte, and an SWS header records the time it was written, to the second; when a second ticked over between them (most runs under Windows' x64 emulation, rarely on a Mac) they differed in that time alone. The tests now freeze the clock. Found from Windows.

---

## v1.15.1 — 2026-10-15

**TGA sequences convert on Windows.** Found by running the test suite inside Windows for the PC version. Nothing changes on a Mac.

### Fixed
- **A refused symbolic link no longer stops a TGA sequence converting.** `_tga_input_args` lines the frames up for ffmpeg as numbered symlinks, and an ordinary Windows user may not make one (WinError 1314), so every TGA-sequence route failed there. A refused symlink now falls back to a hard link, and a refused hard link (frames on another drive, such as a memory stick) to a copy in the temporary folder. The output is byte-identical whichever way (tested on SWS and MOV). On a Mac the symlink always succeeds.

---

## v1.15.0 — 2026-10-12

**Clear frames, and split SWS files as a source.** A user's request for wipes supplied starting and ending on vision; and David found a split SWS could be played but not converted.

### Added
- **`clear_frames='start'|'end'|'both'`** on every route to Kahuna SWS, K-Frame EIF and QuickTime MOV, and on `_hula_run_batch` for every TGA route; **`add_clear_tga_frames(folder, clear)`** for TGA folders written elsewhere. One frame of black with the key fully off, so a desk sits invisibly on it while the clip is cued or after it ends; a keyless output gets a black frame, having no key to turn off. A frame at the start delays the sound by one frame of silence, so it stays in sync. Every original frame passes through untouched, and the sound sample for sample (the tests compare each route with an unpadded conversion).
- **A split SWS can be converted, not only played.** `open_sws` opens a file or a split folder (or any part inside it) alike, and every route that reads an SWS uses it; `HulaSWSHeader` reads splits. A split converts to exactly what the same clip does unsplit, to SWS, EIF, MOV and TGA (tested), and K-Watch's own 961, 5.5 GB in three parts, converts to SWS with picture, key and sound identical.

### Fixed
- **An old MacHuna split keeps its key when converted.** Before v1.13.1 MacHuna blanked 0x1A8 in every split, so its header said "no key" (963 loaded keyless on a Kahuna). The conversion reader now counts the planes, as the player does - so converting such a file SWS to SWS writes a correct header, rescuing it without its source.
- **An EIF over 517 frames (4 GB) is refused in plain words, before anything is written.** The header holds where the picture ends in 32 bits (0x080); a 1,000-frame clip failed with Python's own struct error. Whether a K-Frame can hold more is an open question (roadmap).
- `_hula_convert_mov_to_tga` now returns its folder, as the other TGA routes do.

---

## v1.14.0 — 2026-10-12

**Save a clip's sound as a WAV.** The reverse of sound for any clip: take the sound out of an SWS, EIF or clip, for example to put an old wipe's sound on a new one. MacHuna 2.4 offers it by dragging a row's sound from the Sound column to the Finder; this is the engine half.

### Added
- `write_sound_wav(source, out_path)`: the source's whole sound as a 48 kHz stereo WAV. An SWS (a split folder too) gives its sound's own length, even where it runs past the picture, at 16-bit, which is all an SWS holds; an EIF its `.eaf` at 24-bit; a clip or sound file its first two channels (mono to both sides) at 24-bit, or 16 where that is all it holds. Written to a temporary name and moved into place, so a failure never leaves half a file. Returns `None`, writing nothing, when there is no sound.

**Proof:** K-Watch's own split 961 gives a WAV equal to its source's sound; the user's Kahuna Manager SWS gives the full 1:54 from a 10-second clip, exactly the top 16 bits of the WAV he gave Kahuna Manager.

---

## v1.13.1 — 2026-10-12

**Split SWS files (over 4 GB) are now written exactly as K-Watch writes them.** Measured against K-Watch's own split of a keyed 1080p50 clip with sound (961, made by David on 2026-10-11), and **confirmed on a Kahuna on 2026-10-12**: MacHuna's split of the same clip (965) and of a 20-second, 6-part clip (967) played exactly as K-Watch's (961, 966) - key, sound and length.

> **Convert keyed clips over 4 GB again if an earlier MacHuna made them.** On the Kahuna, a keyed split from v1.13.0 (963) loaded with **no key at all**.

### Fixed
- **A keyed split SWS said it had no key.** MacHuna blanked two header fields (0x1A8 and 0x1B4) in every split file, because the reference split files it was built from (2023) had them blank. Those clips had no key, which is the only reason K-Watch blanks them. Every keyed split MacHuna wrote had its key in the file and a header saying there was none. MacHuna's own players found the key anyway; **a Kahuna does not: it loads the clip with no key at all** (963, 2026-10-12). Convert keyed clips over 4 GB again.
- **A split SWS keeps its sound.** It used to be left out (decision F, made when the layout was unknown). K-Watch's file shows the split is the ordinary stream - header, fill, key, sound - cut into 2 GB parts, so the sound is at the end of the last part; only 0x1CC changes, to the last part's size.
- **The size field (0x1CC) is the whole file's size, wrapped at 4 GB**, split or not, as K-Watch writes it (its 6-part 966 and single-file 962, 2026-10-11). MacHuna wrote the last part's size in a split, which agrees only up to three parts (files under about 6 GB), and capped a single file over 4 GB at the maximum. Neither difference has been tried on a desk.
- Reading: the player's sound reader (`read_sws_stereo16`) reads split files, and the key check for a split file no longer counts its sound as picture.

### Added
- **The log says when a clip has no colour label** and is treated as HD colour (BT.709), on every route that makes that choice (clip to SWS, to EIF, MOV to TGA). K-Watch takes an unlabelled HD clip as SD colour, so the same clip converted by each can look different on a desk; found on the 2026-10-12 split test, whose probe clip had no label. MacHuna keeps HD (David).

**Proof:** MacHuna converts the same clips into the same parts as K-Watch (3 parts for 961, 6 for 966), to the byte in size, with the same layout fields and the same sound; and a forced split, joined back together, is the unsplit file byte for byte apart from 0x1CC and the timestamps.

---

## v1.13.0 — 2026-10-11

**Sound for any clip.** A sound file can now go with any TGA sequence, clip, SWS or EIF, as Kahuna Manager's Add Audio does. A user asked for it (2026-10-11) and David widened it from TGA sequences to every source. The interface is MacHuna 2.x's; this is the engine half.

### Added
- `sound_file=` on every route that can carry sound: to Kahuna SWS (`convert_tga_sequence`, `convert_clip`, `convert_sws_to_sws`, `convert_eif_to_sws`), to K-Frame EIF (`convert_tga_seq_to_eif`, `convert_clip_to_eif`, `convert_sws_to_eif`) and to QuickTime MOV (`convert_tga_seq_to_mov`, and `sound_files=` on `_hula_run_batch` for SWS and EIF). A chosen sound file replaces the source's own sound. WAV, AIFF or anything ffmpeg reads; mono goes to both sides, more than two channels give the first two, other rates are resampled to 48 kHz. A file with no sound is refused before anything is written.
- `sound_file_info(path)`: length, channels and sample rate, for the interface.

### Changed
- **An SWS keeps its sound's own length**, whatever the picture's, on every route, including a clip's own sound. That is what Kahuna Manager writes: the user's Kahuna Manager SWS has 1:54 of sound on 0:10 of picture, and on the desk the picture holds while the sound plays on. It used to be cut or padded to the picture. The sound section is padded with silence to a whole 512 bytes, as K-Watch pads it, and the header holds the true count. **Proof:** MacHuna, given the user's 250 TGAs and WAV, writes the same sound as Kahuna Manager did: the same samples, padding, sample count and file size.
- An EIF's `.eaf` is still fitted to the picture, because the K-Frame does that; the log now says when a sound was cut or padded. A MOV keeps the sound's whole length.
- Reading an SWS's sound stops at the header's count, so K-Watch's padding is not played or carried as sound.
- Removed `extract_audio` and `_write_sws_pcm`, the old writers that fitted sound to the picture. Nothing else used them.

---

## v1.12.5 — 2026-10-10

**Ready for a PC fork.** Nothing changes on a Mac, and nothing changes for MacHuna 2.x, which uses none of this.

### Changed
- The app's few Mac-only calls now work on Windows (and Linux) as well: opening the destination folder, the manual, an email or a download, and showing a file in the Finder go through two small helpers that use each system's own way. Buttons say "File Explorer" on a PC.
- The update check is **switched off away from a Mac**, because the update notice describes the Mac app; a PC version would give itself its own. On a Mac it is unchanged, still using the Mac's own curl and never switching off certificate checks.
- A packaged PC version finds its own `ffmpeg.exe`.
- What a fork still needs (a licence, a Windows build recipe, its own update notice, a first run on Windows) is written down in `DEVELOPMENT_NOTES.md`, "Forking for PC".

---

## v1.12.4 — 2026-10-09

**SWS audio now plays correctly on a Kahuna. Convert any SWS with sound made by an earlier version again.** Found by ear on a live Kahuna on 9 October 2026, and fixed and confirmed the same day.

### Fixed
- **Every MacHuna SWS with sound played only its first eighth of a second on a Kahuna**, at reduced quality, in every version until now. The picture and key were always fine. Two things were wrong, both from an old reading of a K-Watch reference file:
  - **The header said the sound was 5,760 samples long**, whatever its real length. That was the length of one reference file's sound, mistaken for a constant, and a Kahuna plays exactly as many samples as the header says.
  - **The sound was laid out differently from K-Watch's.** K-Watch writes each sample big-endian in four-byte slots, left on channel 1 and right on channel 2; MacHuna wrote 16 channels little-endian with left on 1 and right on 3. The old analysis had read K-Watch's file one byte out of step, where its samples look like the other layout.
- Settled against K-Watch conversions of the same clips (made by a colleague of David's), which played in full on the same desk: MacHuna's sound now matches K-Watch's byte for byte. Then confirmed on the Kahuna: KNOCKOUT_WIPE, the K-Frame's own KNOCKOUT EIF converted to SWS, a stereo left/right test and a 4-second two-tone test all played in full, the right way round.
- **MacHuna still reads SWS files made by its earlier versions correctly**, in the player and when converting them to EIF, MOV or another SWS. It now also reads K-Watch's SWS audio correctly; before, it heard roughly the top 8 bits of each sample.

---

## v1.12.3 — 2026-10-08

**Found by a regression run on real material** (David's TEST WIPES folder: ten 50p MOVs, a 50i MOV, a long H.264 clip with sound, a desk-made 50i EIF and four TGA sequences), converted through MacHuna 2.0's own bridge with the v1.11.0 engine and with this one, every difference then judged against the SOURCE, the desk or a recorded decision - never against the old engine. 85 conversions: 64 byte-identical, 20 different for reasons already in this changelog (each checked, several against the source itself), and one regression, fixed here.

### Fixed
- **A soft key on a clip with no colour label lost precision on its way to EIF** (and to an SWS when the clip needed scaling). Such clips take a fallback route for the key, which since v1.12.1 went through 8-bit grey: partial transparency came out up to 5 levels off the source's own alpha, where v1.11.0 was about 1 off. Solid keys were unaffected. The key now stays 16-bit to the end and is held in legal range by MacHuna itself (an ffmpeg limiter tried first turned clear areas opaque). Measured against the source alpha: within 1.3 levels on the real wipe, 1.5 on a full ramp; hard edges stay 64-940.

### Checked against the source while doing so
- The colour change on untagged ProRes (v1.12.1) is a real improvement: on MacHuna_Wipe, brightness is now within 1 level of the source, where v1.11.0 was up to 34 off.
- SWS to SWS at the same standard now produces an exact copy of the source, picture and sound.

---

## v1.12.2 — 2026-10-08

### Changed
- **59.94 and 60 are one family everywhere** (David, 8 October). 59.94p already wove into 1080i60, but a 1080i59.94 SWS or a 29.97i clip was refused for 1080i60 (and 60 material for 1080i59.94), though the result is the same 0.1% speed difference. Both are now allowed: the frames pass through untouched, the clip plays 0.1% fast or slow, and the log says so - for the weave too. Other interlaced rate changes are still refused. Matrix: 324 cases, 275 pass every check, 49 refused on purpose.

---

## v1.12.1 — 2026-10-08

**The engine-soundness release:** the full conversion matrix, three independent reviews and a black-box pass.

After v1.12.0, every input was converted to every output, with and without audio, driven through MacHuna 2.0's own bridge, and each result read back from disk and checked against the source. Separately, fresh agents reviewed every change looking for faults, and a different model tested the engine blind from a written specification. All three found real problems, some old and some new in v1.12.0. After these fixes (312 tests) the matrix runs 324 conversions, now including 59.94p and 29.97i sources: all 273 that go ahead pass every check (duration, frame rate, standard, key, audio presence, audio channels, audio length and content), and the 51 that are refused are refused on purpose. Decisions A-M were made by David on 8 October.

### Fixed
- **SWS to SWS between interlaced standards wove the fields a second time.** 1080i50 to 1080i50 came out at half length (3 frames became 1 in testing) with fields from different frames mixed, and half its audio. Present since this routing lived in the v1.11.0 app. Same rate now passes straight through; another interlaced rate is refused.
- **Progressive material at a different frame rate played at the wrong speed** (decision A). 25p into a 1080p50 SWS, 50p into 1080p25, 59.94p into a 50fps EIF and similar kept every frame and stamped the new rate, so the clip ran fast or slow and its audio no longer fitted. The rate is now converted - frames dropped or repeated - on MOV to SWS, SWS to SWS and SWS to EIF, as EIF output already did, so duration and audio hold. Interlaced to a different interlaced rate is refused, as progressive to interlaced already was. 29.97 and 59.94 use the exact NTSC fractions, so long clips do not drift.
- **A keyed clip that was not already 1920×1080 crashed on the way to K-Frame EIF.** The key was extracted at the source size under a picture scaled to 1920×1080. Present since EIF output began. Full-HD sources unchanged.
- **An interlaced TGA sequence to a 25p (or 29.97/30p) SWS doubled its frames** and played at half speed (decision B). It now gets one deinterlaced frame per interlaced frame; 50p and above unchanged.
- **EIF to SWS ignored the chosen standard** (decision D): a 25fps EIF, usually woven 50i on a K-Frame, always became 1080p25. Now a 25fps EIF can be 1080p25 or 1080i50, a 50fps EIF 1080p50 or 1080i50 (woven in pairs, losslessly), other progressive rates are converted, other interlaced rates refused.
- ~~A keyless EIF gained a solid key plane in the SWS (decision C)~~ - **withdrawn before release.** An EIF always stores a key, and one that is opaque throughout may be meant: a clip that has to stay full frame for its whole length. Dropping it turned a fill-and-key clip into a fill-only one. EIF to SWS always keeps the key; "no key in, no key out" applies only where a source has no alpha channel at all, which is what the Kahuna test of 18 September showed.
- **Dual-mono MOVs lost their right channel** (decision E). With two mono audio tracks - common in broadcast ProRes - track 1 went to both sides and track 2 was dropped. Track 1 is now left and track 2 right, in SWS and EIF. Stereo, multichannel and plain mono output are byte-identical to before.
- **A split SWS (over 4GB) claimed audio it did not contain** (decision F). The split layout cannot carry audio; the clip is now written without, the log says so, and the header no longer claims it.
- **A failed EIF conversion left a half-written `.eif`** with a valid slot name. EIF writing is now atomic (decision L, below): nothing half-written is ever left, and the error is reported.
- **New in v1.12.0, fixed:** a folder of EIFs with an unreadable `.sws` in it (macOS's hidden `._` files on FAT32 sticks) failed to load at all; SWS to SWS with audio wrote the wrong total file size into the header for most rates; a cancelled EIF row in the Tk app showed "done", so a re-run skipped it.

- **Every SWS is now 1920×1080** (decision G). Video clips, TGA sequences and stills kept their own size, and a width that was not a multiple of 48 - a 1280-wide 720p clip, for example - gave a broken SWS whose frame count and audio position were wrong. Other sizes are now scaled to 1920×1080, the key with the picture, and interlaced material one field at a time so the fields never blend (also for interlaced non-HD clips going to EIF). Full-HD output is byte-identical to v1.12.0.
- **Found by a second independent review of these fixes, and fixed:** dual mono went wrong when the second track was stereo or carried certain channel labels (track 1 lost, or left and right swapped, or an EIF with no audio), and a shorter second track cut track 1 short - each track is now decoded on its own; a one-frame 50fps EIF to 1080i50 made an SWS with no frames; a failure before the EIF output was even opened deleted the previous good `.eif` and `.eaf`; a cancelled EIF-to-SWS row in the Tk app showed "done"; SWS-to-SWS rate conversion kept different frames from every other route (it now picks frames by time like the rest); and an interlaced H.264 file that reports its field rate is now read at its frame rate.

### Found by a black-box pass, and fixed
A different model (Fable) was given only a specification of the formats and the rules, not the code or the tests, and wrote its own media and checks. It found faults that the author's own tests and both reviews had missed, because they shared the author's assumptions.
- **Untagged HD video was decoded as SD colour.** A ProRes or other HD file with no colour label was taken as BT.601 and converted, shifting saturated colours - the same shift the K-Frame's own MOV import makes, which MacHuna had been credited with avoiding. Untagged HD (720 lines or more) is now BT.709, the industry convention; untagged SD stays SD; labelled files are taken at their label. This applies to SWS, EIF, K-Frame TGA and Sony TGA.
- **24-bit TGA sequences (no alpha) did not convert to SWS.** The alpha is now read from the file, not assumed.
- **A TGA frame could be misread as a different format.** TGA files carry no signature, and ffmpeg took a frame whose first byte happened to be 9 for CD+G graphics. TGAs are now always read as TGA.
- **A conversion could write an SWS with no frames** (for example weaving a single frame). It now refuses and writes nothing.
- **Stills to EIF were refused by the apps but not by the engine**, which wrote a one-frame EIF. The engine now refuses too; stills convert to Kahuna SWS only.
- **A scaled key could overshoot the legal range** (to 4-1016 on a hard edge), because an explicit resize skips ffmpeg's automatic range conversion. The key now stays within 64-940.

### Changed (decisions H, I, K, L, M, David, 8 October)
- **One frame-selection rule everywhere** (decision H). When a progressive frame rate is converted, output frame k shows the source frame on screen at that moment - floor(k × source rate ÷ output rate) - so the first frame always comes first, and the count is the source's length at the new rate, halves rounded up so the last frame is not lost. MOV to SWS and MOV to EIF used ffmpeg's frame-rate filter, which picks the nearest frame instead and chose differently at 59.94 ↔ 50 and 29.97 ↔ 25, the American case. Every SWS and EIF route now uses the one rule, in exact NTSC arithmetic. Full-HD output at the same rate is byte-identical.
- **59.94 is exact everywhere.** QuickTime MOVs made at 59.94 or 29.97 were stamped 2997/50 and 2997/100 - exactly 59.94, a rate edit software does not recognise as NTSC. They are now 60000/1001 and 30000/1001. 59.94 and 60 stay one family, as before (59.94p still weaves to 1080i60).
- **An interlaced clip at a rate other than 25fps is refused for K-Frame EIF**, as SWS to EIF already was. A K-Frame stores interlaced material only as 50i.
- **K-Frame TGA and Sony TGA from a MOV are 1920×1080, 32-bit RGBA** (decision I), as they already were from SWS and EIF. They kept the source's size, and were 24-bit when the source had no alpha. Interlaced material that goes through is scaled a field at a time. Full-HD sources are byte-identical, except that woven frames from a 12-bit source now match the progressive output exactly (they were up to one level off).
- **SWS to SWS stays 10-bit** (decision K). It went through 8-bit TGA files, which lost precision and clipped colours that RGB cannot hold (a test pattern moved by up to 416 of 1023 levels). A passthrough, a frame-rate change and a weave now copy the source's own data exactly; deinterlacing and scaling work on the 10-bit pictures.
- **EIF writing is atomic** (decision L). The `.eif` and its `.eaf` are written under temporary names and put in place together only when both are complete. A cancel or a failure - in the picture or in the audio - now leaves the previous clip of that name exactly as it was, instead of deleting it, and leaves nothing half-written. A read-only existing clip is still refused before any work.
- **Sony TGA clip names must be exactly four letters or digits** (decision M). A shorter name was padded with spaces in every frame name (`AB  0000.tga`) under a folder called `AB`; a longer one was cut short without a word. Both are now refused before anything is written.

### Found by a third review of decisions H-M, and fixed
- If an EIF's audio could not be put in place after its new picture was, the new picture could be left beside an old clip's sound. The new picture is now removed instead, and the log says why.
- SWS to SWS now refuses a source whose header plane size is not the standard v210 size, instead of silently losing frames.
- Byte-swapping the 10-bit pictures works in blocks, so memory no longer grows with the length of the clip.

### Corrected
- The v1.12.0 entry on Sony TGA overstated the fix for video clips; see the corrected wording there.
- An earlier draft of these notes, and the manual, said MacHuna keeps colour accurate where the K-Frame's import does not. For untagged files that was not true until the BT.709 fix above.

---

## v1.12.0 — 2026-10-08

**The K-Frame desk-session release.** Everything here comes from testing on a live Grass Valley K-Frame on 7 October 2026, or from following up what that testing found. K-Frame EIF and K-Frame TGA are now confirmed on hardware, EIF output carries audio, and every hardware warning is gone. **25fps (50i) EIF files from earlier versions play too fast on a K-Frame: convert them again.**

### Fixed
- **25fps (50i) EIF clips no longer play too fast on a K-Frame.** The header's rate code at `0x064` is `0x10484` at 25fps and `0x104A4` at 50fps in every desk-made file. MacHuna built it as `0x104A4 | 0x84`, and since `0xA4` already contains every bit of `0x84`, **every 25fps EIF MacHuna has written carried the 50fps code**. On the desk, a MacHuna file with the wrong code played too fast and the same file with only that field corrected played correctly. 50fps output was never affected.
  - Proved through all four EIF writers (MOV, TGA sequence, interlaced TGA sequence, SWS) by reading the written file back, and against all 28 desk-made reference files.
  - A fresh conversion of the desk test clip is now **byte-identical** to the file that played correctly on the K-Frame.
- **EIF to QuickTime MOV audio is now full quality: 24-bit and bit-exact.** The `.eaf` audio format had been misread. It is four channels of 32-bit words, each carrying a 24-bit sample plus a channel tag, not eight channels of 16-bit big-endian. The old reader kept only the top 8 bits of each sample and let the tag into the right channel as a small constant offset. Loud material sounded fine, which is how it passed a listening check; quiet passages and fades would have been gritty.
  - The MOV now carries 24-bit PCM, so everything the `.eaf` holds survives. SWS to MOV is unchanged at 16-bit, because SWS audio is 16-bit.
  - Proved against files the K-Frame itself wrote from sources with known audio (KNOCKOUT_WIPE, and generated 24-bit stereo and four-channel tests), and end to end: the desk's own KNOCKOUT_WIPE clip converted to MOV gives back the original audio, all 81,600 samples on both channels, bit for bit.
  - The old tests were replaced, not adjusted: they built test files in the same mistaken layout the reader assumed, so the two agreed perfectly while both were wrong.
  - **MacHuna 2.0's Video Player plays EIF audio correctly too**, once it moves to this engine, with no Swift change. Its bridge plays and meters `read_eaf_stereo`'s 16-bit stereo directly, so that function keeps its 16-bit contract (now the true top 16 bits of each sample); a new `read_eaf_stereo24` gives the full 24 bits to routes that can keep them.

### Added
- **EIF output now carries audio.** Converting a MOV or an SWS to K-Frame EIF writes the companion `.eaf` audio file beside the `.eif`, in the layout proven on a live K-Frame: four channels of 24-bit audio at 48kHz, left on 1 and right on 2, padded with silence or trimmed to the clip length. The `.eif` announces it. **A KNOCKOUT_WIPE conversion now produces an `.eaf` identical to the one the K-Frame made from the same MOV**, apart from the desk's date stamp, which the desk does not need.
  - 24-bit sources keep all 24 bits (the desk's own MOV import keeps only 16). 44.1kHz is resampled to 48kHz. Four or more channels: the first two are left and right.
  - **Include audio** is on by default, matching decision 43; the engine takes `include_audio` on every EIF route.
- **SWS to SWS (re-encoding to another standard) now keeps its audio.** It used to drop it with only a line in the log. The routing was written out twice, in the Tk app and in MacHuna 2.0's bridge, and both copies dropped it; it is now one engine function, `convert_sws_to_sws`, which carries the source's programme audio into the new SWS at the output's frame rate. Proved identical to the old routing for picture and key on 1080p25 to 1080p25, 1080p50 to 1080i50 and 1080i50 to 1080p50, with the audio as the only addition.
- **EIF to SWS now carries the `.eaf` audio** into the SWS in the Kahuna's layout (left on 1, right on 3), keeping the top 16 bits of each 24-bit sample, as the K-Frame's own import does. Before, this route dropped audio entirely.

- **K-Frame TGA no longer halves an interlaced source.** With a 1080i standard, a MOV that was already interlaced was woven a second time: half the frames, each mixing fields from two different moments. K-Frame TGA now works its output out from the source (decision 44): only a progressive source at 50fps or more is woven, for a 50i desk; anything already interlaced, or at 25fps, goes through frame for frame. TNTS 50i at 1080i50 now gives 30 frames, **byte-identical to the TGAs that loaded correctly on the K-Frame on 7 October**, where it used to give 15.
  - A **25fps EIF** to K-Frame TGA on an interlaced standard used to be refused with an error; it now goes through frame for frame, since a 25fps EIF already holds woven 50i.
  - SWS sources already followed this rule and are unchanged.
  - **Sony TGA gets the same rule** (David, 8 October). In practice this changes **EIF to Sony TGA**: a 25fps EIF on an interlaced standard now goes through frame for frame instead of being refused. Video clips to Sony TGA were already handled correctly by both apps, which route them separately (corrected 8 October: an earlier version of this entry said interlaced clips to Sony were being woven twice; that was true only of the engine function, which neither app used for that route). Sony output remains unconfirmed on a Sony desk.
  - New `kframe_tga_asks_desk_format(path)` tells the app when to ask "Is the desk 50p or 50i?": only for a progressive source at 50fps or more. It applies to Sony TGA too.
- **An interlaced TGA sequence becomes an EIF the way a K-Frame stores 50i: the woven frames as they are, at 25fps.** With **TGA source interlaced** ticked, this route used to deinterlace to 50fps progressive, which disagreed with the MOV route and with the desk itself: the K-Frame's own import of a 50i MOV stored woven 25fps frames, and MacHuna's woven 25fps EIF played correctly on a 1080i desk on 7 October. Non-1080 interlaced frames are now scaled one field at a time, so the two fields never blend. Progressive TGA sequences are byte-identical to before.

### Removed
- **Every hardware warning is gone.** K-Frame EIF and K-Frame TGA were confirmed on a live K-Frame on 7 October (EIF at 50fps and 50i, with and without audio; TGA from MOV, EIF and SWS). The Sony TGA warning was lifted by David on 8 October on his own judgement. The batch log no longer prints them, and the Tk app no longer asks "has not been tested on hardware... Proceed anyway?" before EIF output or MOV to TGA. The mechanism for such notes stays, empty, for the next new output.
- **The Video Player plays EIF audio.** It used to play every EIF silent: the EIF header reader said "no audio" unconditionally, with a note that the audio had not been decoded. It now reads the companion `.eaf`. Checked in the real app on the desk's own KNOCKOUT_WIPE clip: "Loaded 85 frames with audio", left and right exactly the original. MacHuna 2.0's player plays EIF audio through its own bridge and gets the 24-bit-correct reading from the engine move.
- **Include audio is offered, and honoured, for EIF to SWS.** A folder of EIFs always reported "no audio", so the Tk app never showed the box for them; an EIF with a companion `.eaf` now counts as having audio.

### Changed
- **EIFs made from RGB pictures (TGA sequences, and SWS files that need scaling) are more accurate.** The encoder truncated instead of rounding, so every such EIF was about half a level dark, and it halved the colour by picking every other pixel, which aliased at sharp edges. It now rounds, and filters the colour [1,2,1] centred on the kept sample (co-sited, as BT.709 4:2:2 is). Measured on TNTS against the desk-proven EIF of the same picture: brightness error about seven times smaller, the dark bias gone (-0.58 to +0.01 of a level), worst edge colour error roughly halved. MOV-route and full-size SWS-route EIFs do not use this encoder and are byte-identical.
- **A mono source now plays on both left and right**, in SWS as well as EIF (David, 8 October). Until now SWS put mono on the left only, an accident of the channel routing, never hardware-confirmed. **Stereo and multichannel SWS output is byte-identical to before** (proved on stereo, four-channel, 44.1kHz and 24-bit sources, timestamps aside); for mono, the only bytes that change are the right channel's audio.
- **The `.eif` audio flag now tells the truth.** It said "has audio" on every 25fps clip and "no audio" on every 50fps clip, because the rule came from reference files where frame rate and audio happened to coincide. The desk did not mind (tested on 7 October), but it now matches the desk's own files.
- **An `.eif` and its `.eaf` are treated as one output.** Writing an EIF either writes fresh audio or removes a leftover `.eaf` of the same name, and says so in the log. **A cancelled EIF conversion now deletes its half-written `.eif`, and any `.eaf` beside it**, because a partial file with a valid slot name could be loaded onto a desk by mistake. Otherwise an old clip's sound could be paired with a new picture on air, because the desk matches them by name alone.
- The "EIF output carries no audio" warning is gone, because it is no longer true.

---

## v1.11.0 — 2026-09-18

### Changed
- **A source with no key now produces an SWS with no key plane.** Confirmed on a live Kahuna, and it is the first time MacHuna has deliberately done something differently from K-Watch.
  - Until now, converting a keyless source with **Ignore alpha** unticked wrote a *full, flat* key plane and told the desk it was there. K-Watch does the same, which was the only reason MacHuna did.
  - **David loaded both on a Kahuna on 18 September.** The file with the flat plane shows a Key panel with a solid black thumbnail; the file without shows no Key panel at all. Neither keys — **the flat plane is a black key and keys out to nothing.** It was never usable; it only doubled the file.
  - **Every keyless file is now half the size.** A key plane is exactly as big as the fill plane, so a 52-frame wipe drops from 896 MB to 448 MB. Conversions take about half as long, and a clip twice as long now fits under the 4 GB split threshold.
  - The rule is simply: **a key plane is written when there is a real key, and not otherwise.** Ticking Ignore alpha on a source that has no alpha now makes no difference, because there was nothing to ignore.
  - Sources that *do* have a key are completely unaffected.
- `_generate_white_key` is removed. Its name promised white and its data was black — the v210 pattern decoded to Y=64, which is why it never keyed. The byte pattern stays documented in `DEVELOPMENT_NOTES.md` as reference for reading K-Watch files.

### Notes for the record
- This closes a question that had been open in the roadmap for months as "white key — investigate only". The investigation finished on 17 September against K-Watch files predating MacHuna; the hardware test on 18 September settled what to do about it.
- Verified before release: the same source and settings that produced the 896 MB file now produce one **byte-identical** to the no-key version, apart from the header.
- **Confirmed on the desk after building:** the new output loads with a Fill panel and no Key panel, and the Kahuna's own file list labels it `C` rather than `CK` — so the desk classifies it as a clip without a key, rather than a clip whose key happens to be empty.

---

## v1.10.3 — 2026-09-17

### Fixed
- **An interlaced TGA sequence can be converted to a progressive MOV again.** v1.10.2 removed the option entirely, which was my error. Spotted by David immediately.
  - **The reasoning was half right and therefore wrong.** ProRes carries no field-order flag, so a QuickTime is never *woven* into interlace — true. But that says nothing about frames that *already contain fields*: those still have to be **deinterlaced**, or the comb stays in a supposedly progressive file. Two different operations; v1.10.2 dropped both.
  - **TGA source interlaced** is offered again for MOV output, with the field-order control appearing once it is ticked. Deinterlacing bobs one frame per field, so a 25fps interlaced sequence becomes a **50fps progressive MOV of the same length** — verified at 50 frames and 1.000s.
  - Progressive sequences are untouched and show no field-order control.

### Notes for the record
- Verified through the real GUI for both cases, not by unit test alone.
- The structural guard added for this asserts the deinterlace path exists in `_run_to_tga_seq`. It was falsified properly: removing the block — which is how v1.10.2 lost it — makes it fail. It does **not** catch the code being neutered while the variable names survive; that is the known limit of a guard that asserts a call exists rather than that it works.

---

## v1.10.2 — 2026-09-17

### Fixed
- **A 30fps TGA sequence converted to QuickTime MOV played at double speed.** Reported by David within minutes of v1.10.1, on real material.
  - **Cause, and it was a design error in v1.10.0.** A TGA sequence declares no frame rate, so MacHuna took one from the **Standard** dropdown — which exists to offer the seven *verified Kahuna broadcast standards*. That is right for an SWS and wrong for a MOV. Its progressive entries are 25, 50, 59.94 and 60, so **30fps material had nowhere correct to go**: a progressive standard ran it fast, and the only 30fps entries are interlaced, which wove fields into a QuickTime instead.
  - **The frame rate is now its own control** for MOV output from a TGA sequence: 23.976, 24, 25, 29.97, 30, 50, 59.94, 60. It says one thing — the rate the sequence was made at.
  - **The "TGA source interlaced" tickbox does not appear for MOV output**, and would not have fixed this. Tested: ticking it left the clip still running at double speed *and* put progressive frames through a deinterlacer. ProRes carries no field-order flag, so for a QuickTime there is nothing to set and nothing downstream to read it.
  - SWS and EIF sources are unaffected and show no control — they declare their rate in the header, as they always have.

### Notes for the record
- Verified by driving the real app through the reported case: 30 frames at 30fps now lasts **1.000s**, where it lasted 0.500s.
- **The first set of tests written for this were worthless and are recorded here as a warning.** They exercised `convert_tga_seq_to_mov` directly and passed happily with the bug deliberately reintroduced, because the fault lives in `_run_to_tga_seq` inside `launch_gui()` where no unit test can reach. A structural guard now asserts that runner reaches for the MOV rate control rather than the Standard dropdown, and it was verified by breaking it.

---

## v1.10.1 — 2026-09-17

### Added
- **You can name a QuickTime MOV.** Reported by David within minutes of first using v1.10.0: converting a TGA sequence gave no way to say what the file should be called, while every other output in the app lets you name or number what it writes. Each item in the list now has a name field.
  - **Blank means "use the source name"**, which is what v1.10.0 did, so nothing changes unless you want it to. The field is an override rather than another thing to fill in.
  - Names take spaces and ordinary punctuation, up to 64 characters. Anything a filesystem would reject is blocked as you type, duplicates within a batch are refused, and a name already present in the destination is refused rather than overwritten — the same protections the numbered outputs have had since v1.6.13. A typed `.mov` is not doubled.
  - Works for all three sources: an SWS, an EIF or a TGA sequence.

### Notes for the record
- Verified by driving the real GUI rather than by unit test alone: a name typed into the item list produced exactly that file on disk, and ffprobe confirmed it was a genuine ProRes of the right length. The unit tests cover the rules; only the driver proves the field is actually connected to the conversion.

---

## v1.10.0 — 2026-09-17

### Added
- **QuickTime MOV output: get your material back out as an editable video file.** A Kahuna `.SWS`, a K-Frame `.EIF` or a TGA sequence converts to a **ProRes 4444 QuickTime** with the key carried as a real alpha channel and sound where the source has any. Named after the source, so `51.SWS` becomes `51.mov`.
  - **This is not a desk format**, which is the point of it. Unlike K-Frame TGA or Sony MVS TGA there is no hardware warning on it and nothing waiting to be confirmed on a visit: if it opens in your NLE, it is right. MOV has accordingly been removed from the hardware-unknowns tables and from the desk-session checklist, where it had been quietly booking time to test an output nobody could select.
  - Audio comes from the `.SWS` itself, or for an EIF from its companion `.eaf`. A TGA sequence has none to carry.
  - Stills are refused, as everywhere else: a single frame is not a clip.
  - Frame rate is taken from the header for SWS and EIF, which both declare one. A TGA sequence does not, so the Standard dropdown appears for TGA input only.
- **MacHuna reads `.eaf` audio.** The companion file that holds a K-Frame clip's sound, decoded on 2026-09-09 from six real files, is now read rather than merely understood. Programme audio is identified by sample-to-sample correlation rather than loudness, because two of the eight channels carry loud spikes that are not audio and picking "the loudest" would have put that in your file.

### Fixed
- **MOV output had been unreachable since v1.6.5** while the manual, README, website, developer notes and hardware-unknowns list all continued to describe it as a working feature, including a README section documenting settings that no longer appeared. All reconciled.
- **The "Include audio" checkbox for MOV was displayed but ignored** — the conversion always embedded audio regardless. Now honoured. Same class of fault as the Sony field-order toggle fixed in v1.6.12.
- **Your last-used output format was never remembered.** It has been written to the settings file on every quit since the setting existed, and never read back. It is now restored on startup.
- MOV output was named by slot number (`0001.mov`). It is named after the source file now, which is what a video file wants.

### Notes for the record
- Verified end to end, not just by unit test: an SWS, an EIF with a `.eaf`, an EIF without one, and a TGA sequence were each converted and the results probed. All four are ProRes 4444 at the right rate and duration; the alpha was compared against a direct decode of the source and matches; the EIF clip's audio is 48kHz stereo of exactly the same length as its video. The GUI was driven to confirm the output appears for SWS, EIF and TGA input, is absent for clip input, and that the Standard dropdown appears only where the source declares no frame rate.
- **A new structural guard ties the dropdown labels to the warning dictionaries.** Those labels double as dictionary keys and live inside `launch_gui()` where unit tests cannot reach them, so a rename touching one side could silently disable every hardware warning while the suite stayed green. Verified by deliberately breaking it.
- A test pins that `1.10.0` sorts above `1.9.3`. Compared as strings it does not, which would have left every user told they were up to date forever.

---

## v1.9.3 — 2026-09-17

### Changed
- **The manual, the README and the About box no longer position MacHuna against K-Watch.** MacHuna stands on what it does, not on what another application does not do. The overview now simply says it runs natively on macOS; "Key Differences from K-Watch" becomes "Highlights" and lists what MacHuna accepts rather than what anything else refuses; the About box reads "Broadcast graphics conversion for macOS"; and the note about scope states what MacHuna does and does not do without naming another product's features.
- **Neutral technical references to K-Watch are kept deliberately.** Lines like "the split format exactly matches K-Watch output", "K-Watch writes `0x1680`" and "(K-Watch naming)" tell an engineer their existing files will interoperate. That is a reason to choose MacHuna, not a dig, and removing it would cost the Technical Reference real precision.

*(Released as a version bump rather than folded into v1.9.2, which changed app strings too: two different builds claiming one version number is exactly the confusion that has cost a session before.)*

---

## v1.9.2 — 2026-09-17

### Changed
- **The Kayenne formats are now called K-Frame.** Kayenne is a control panel, not a frame. The Image Store that holds `.eif` and `.eaf` clips lives in the **K-Frame** itself, which is also driven by Karrera and GV Korona panels, so calling the format Kayenne was both wrong and needlessly narrow: it told two thirds of the K-Frame world the app was not for them.
  - In the output dropdown, **Kayenne EIF / TGA / MOV** become **K-Frame EIF / TGA / MOV**. Nothing about the files themselves changes, and no setting needs re-picking.
  - The manual and the download page now name the panels explicitly, so a Karrera or Korona operator can tell at a glance that EIF applies to them.
  - **Where "Kayenne" described evidence rather than a platform it has been left alone.** The reference clips really were produced on a Kayenne, and saying "reverse-engineered from real Kayenne files" stays accurate; upgrading it to "K-Frame" would have quietly stretched an already-unproven claim across three panels. The changelog and the dated session notes are likewise left as written, because they are a record of what was known at the time.

### Fixed
- **The app no longer claims the `.eaf` audio format is unknown.** It was decoded on 2026-09-09 (8-channel 16-bit big-endian, 48 kHz), and the download page has said so since, but the in-app note and the manual still told people no `.eaf` had ever been analysed. EIF output is still silent — that part was accurate — but the reason is now "the code is not built yet" rather than "nobody knows the format". The one genuinely open question, which of the eight channels a K-Frame treats as programme audio, is now what the manual asks for.

---

## v1.9.1 — 2026-09-10

### Fixed
- **Some SWS files were read half a line out, so the picture appeared split down the middle with the halves swapped.** The video planes do not always start at byte 512: the header says where they start, at `0x19C`, and some K-Watch files declare **3072**. MacHuna has always *written* that field but never read it back, so those files were read 2560 bytes early — which is exactly half a 1920-pixel v210 line, hence the split appearance rather than obvious corruption. The offset is now taken from the header, with a fallback to 512 for anything implausible.
  - **This was not only the player. Four extraction paths made the same assumption**, so converting one of these files to Kayenne EIF, Kayenne TGA, Sony TGA or a TGA sequence produced the same sheared frames, silently. All fixed.
  - It had been invisible because the affected files were large enough to be split, and split files could not be opened at all until v1.9.0. Fixing one bug exposed the other.
  - Spotted by David on a 1440-frame UEFA clip. His first guess was the key plane, which turned out to be innocent — the shear hit fill, key and composite equally.

### Notes for the record
- Verified across all seven chunk joins of an 8-part clip, in both the fill and key planes: every straddling frame reads complete and is continuous with its neighbour. Nothing in the split reader or the offset fix is tied to a particular number of parts or clip length.
- A test pins the arithmetic that explains the symptom: `3072 - 512` is exactly half a 1920-pixel v210 line, which is why the picture looked split rather than scrambled.

---

## v1.9.0 — 2026-09-10

### Added
- **The Video Player opens split files.** A clip over 4GB is written as a folder of 2GB chunks, and the player could not open one at all — the macOS file dialog treats the folder as somewhere to navigate into, so you ended up selecting a single chunk, and only the first chunk carries a header. Reported by a user trying to check a 20-second, 1000-frame graphic bed.
  - **Select the folder, or any chunk inside it** — either loads the whole clip. Both are accepted because the dialog will not let you pick the folder.
  - The info strip says **`Split: 3 parts`**, so it is clear the whole clip is loaded rather than one piece of it.
  - Concatenated, the chunks are one ordinary SWS stream, so nothing else about playback changes. Frames that straddle a 2GB join were checked specifically.

### Changed
- **The player loads a clip a batch of frames at a time** instead of reading the whole video plane in one call. That single read was the real blocker: a 1000-frame 1080p clip needed **5.5 GB in one object** before any decoding began. Peak memory is now **1.37 GB** for the same clip, and the finished cache is pixel-identical — verified frame by frame across fill, key and composite against the old path. Short clips are unaffected and load no slower.
  - This was never really a split-file limit. A single 4GB SWS would have failed the same way.

### Fixed
- **A split file with a key plane would have played back as keyless.** `has_key` was read from byte `0x1A8`, which split files deliberately zero. It is now derived from the total size across the chunks, which cannot be fooled.
- Audio length is taken from the concatenated total rather than `getsize()`, which would fail on a split clip's folder. Split files carry no audio today, so this was a trap rather than a bug.

### Known limitation
- **Playback still stutters for the first few plays of a clip**, then settles. It is not decoding — playback does none, the frames are already decoded and converted. The likely cause is in the playback loop: it schedules each frame and then sleeps a fixed interval without checking the previous frame was drawn, so with no back-pressure any drawing that runs over budget queues up and arrives in bunches. Two cheap counter-measures are in place (drawing every frame once at load, and keeping the image objects out of the garbage collector's reach); their cost is measured at effectively nothing but **their benefit is unproven**. Fixing it properly means pacing playback against display completion, which is real video-player engineering on a feature whose job is a confidence check — deliberately not attempted.

---

## v1.8.1 — 2026-09-09

### Fixed
- **The item list now actually grows when you make the window taller.** v1.8.0 claimed this and did not do it: `frm_convert` was packed without vertical expansion, so nothing inside it could take the window's spare height and the list stayed at eight rows however large the window got. The list now goes from roughly 250px to 400px on a taller window while the log keeps its five lines.
- **The scrollbar sits beside the list again**, rather than out at the right-hand edge of the window. Making the list canvas expand horizontally in v1.8.0 undid a deliberate v1.6.14 fix — pack centres a widget in any extra space unless told to fill it, which left a gap between the list and its own scrollbar. Spotted by David.

### Notes for the record
- The v1.8.0 test for this inspected pack options rather than measuring anything, so it passed while the feature did not work. It now resizes the window and measures the list, which is how both faults were found.

---

## v1.8.0 — 2026-09-09

### Changed — the numbering controls are now a list
Batch numbering used to be invisible. You set a start number, pressed Convert, and found out what each file had been called by reading the log afterwards. The bespoke panel, added in v1.6.13 for typing your own numbers, accidentally solved a problem it was not built for: it showed you the answer before you committed. **That panel is now the permanent view.**

- **Every selected item gets a row**, showing what it will be called before anything is written — `alpha.mov → 42.SWS`. This applies to every output, not just the numbered ones: Kayenne TGA and TGA Sequence rows are read-only and show that they are named from the source, which was previously just as much of a mystery.
- **"Number sequentially"** replaces the old Start number box. Ticking it puts a number in the first row and fills the rest instantly, so you *see* the first row driving the others rather than being told. Off by default: typing your own numbers is the more common case.
- **Numbers no longer carry forward between batches.** The old Start number auto-advanced after every conversion and persisted between sessions, which only made sense when the numbers were invisible — wipes rarely stay in the destination folder, so continuing from where the last batch finished was noise. Numbering starts from 1 unless you say otherwise, and the destination collision check still catches the rare case where something is already there.
- **Converted rows lock and show `✓ done`**, or `✗` and the reason if they failed. The list stays on screen as the record of the session. **Convert only ever runs rows without a status**, so nothing is ever converted twice — the same guarantee v1.6.21 got by emptying the list, kept without throwing the record away.
- **A ✕ on each row** removes one item. With sequential numbering on, the rows below close the gap; with your own numbers typed, they keep them. Converted rows never renumber — the file they wrote already exists.
- **Clear All**, below the list, empties everything back to an empty list.
- **Adding files continues the sequence.** Add three more to a batch numbered 42-44 and they come out 45, 46, 47, counting converted rows too.

### Removed
- **"Use source file number"** — a hangover from when files arrived pre-numbered for K‑Watch. MacHuna takes any filename, so pre-numbered sources are rare, and the option was a third invisible source of numbering. Its only consumer was `parse_filename()`, which is removed with it.
- **The Start number and Start slot boxes**, replaced by the list.

### Changed
- **The log is five lines instead of taking the whole window**, and the list takes that height instead — so the list grows when you resize the window rather than being stuck at a fixed number of rows. The rows now carry the outcome, so the log is for watching progress and reading a failure.
- **The hardware-status notices are written into the conversion log file**, not just the on-screen log, so the permanent record on disk says when an output has never been tested on a desk.
- **"Open Files…" becomes "Add Files…"** once the list has something in it.
- **"already in use" now reads "already in destination"** — the old wording never said where.

### Fixed
- **The default window was too small to show its own log.** It was `1085x460`, set before the list existed, while the content needs about 695px of height. New default `1120x740`, minimum raised to `820x620`. **A saved window size that is too small is now grown on update** rather than honoured: the settings file outlives an update, so every existing user would otherwise have opened a window too small to use and had to resize it once without knowing why. A window you have deliberately made larger is left alone, and its position on screen is preserved either way.

### Known limitation
- **"TGA source interlaced" is per batch, not per item.** A batch mixing an interlaced TGA sequence with a progressive one would apply the tick to both. Not thought to be a real workflow, and the old interface made mixed batches awkward enough that it rarely arose, but the list makes them easy to build. Recorded rather than fixed.

---

## v1.7.1 — 2026-09-08

### Added
- **MacHuna now tells you when an output has never been tested on the desk it is for.** Converting to Kayenne EIF, Kayenne TGA, Kayenne MOV or Sony MVS TGA writes a note into the log at the head of the batch saying so, and invites you to get in touch if you can test it. Until now this was recorded in docstrings, the README and the manual — none of which is in front of someone converting a clip at two in the morning. **Kahuna SWS deliberately says nothing:** it is confirmed on a live Kahuna mainframe across all seven standards, and warning about it would be false caution that teaches people to ignore the notices that matter.
- **Converting a clip that has audio to Kayenne EIF now warns that the audio is dropped.** This is the one thing MacHuna is *known* not to do, as opposed to merely unproven: Kayenne stores clip audio in a companion `.eaf` file whose format has never been worked out, so `has_audio` is always false and EIF output is silent. There was already a warning for SWS→SWS losing audio, but nothing at all for EIF, so a clip with sound converted to a silent EIF without a word. The note only appears when the selection actually contains audio.

### Notes for the record
- "Never proven on hardware" and "not built yet" are kept as separate lists in the code (`UNVERIFIED_OUTPUT_NOTES` and `MISSING_FEATURE_NOTES`) with a test asserting they do not merge. They are different claims and blurring them would make both less useful.
- A test asserts the unverified list matches the documented unknowns exactly, so when a path is finally confirmed on a desk the suite will flag the stale notice.
- 123 tests, passing under both pytest and unittest.

### Documentation
- The download page gains a **Verification status** section: what is confirmed on hardware, what is written but untested, what is not built, and what is deliberately absent — with the EIF audio gap called out in its own right and an explicit ask for a real `.eaf` file, which is the one thing that would unblock it. The withdrawn 720p and absent SD/sF/2160p standards are now framed as open invitations rather than policy: they need a reference file and someone who needs them.
- A **Contact developer** button now sits beside Download and User manual, so someone with a problem does not have to go looking.

---

## v1.7.0 — 2026-09-07

### Added
- **A Help menu, which MacHuna has never had.** It carries the user manual, the update check and the two ways of getting in touch. The manual is now bundled inside the `.app`, so it opens with no internet and always matches the version actually running rather than whichever PDF happens to be on the machine.
- **Update notifications.** On launch, a few seconds after the window appears so it never competes with starting up, MacHuna reads a small public JSON file at `dnsvision.tv/machuna/version.json` in the background. If a newer version exists, a strip appears across the top of the window with the version, what changed, a **Download** button and a **Dismiss**. **If you are up to date, or offline, or the check fails for any reason, nothing whatsoever is shown.** MacHuna runs in OB trucks and air-gapped galleries, where a hang or a nag would be unacceptable: the request has a five-second timeout, runs on a background thread, and never delays the window.
  - **Help ▸ Check for Updates…** runs the same check but always reports: a newer version, "you're on the latest version", or "couldn't check just now". The silent behaviour is only for the automatic check.
  - The notice is a strip inside the main window rather than a floating panel, which cannot open behind the window, steal focus mid-typing, or be missed.
  - Dismissing hides it for the session. Asking explicitly from the menu shows it again, because that is a request to be told.
  - **The check only ever reads that one file. It sends nothing about you or your files, and there is no telemetry of any kind.**
- **Help ▸ Report a Problem… and Suggest a Feature…** open an email to `machuna@dnsvision.tv` with the version, your macOS, your Mac, and the standard, output and source you had selected already filled in — the things that otherwise cost three emails to establish. A panel shows exactly what is about to be shared first, with **Copy Details** for anyone whose Mac has no mail app set up, and **Show Log in Finder** when a conversion log exists. Nothing is sent until you send it yourself.

### Notes for the record
- Version comparison is numeric, not string: `1.7.0` correctly beats `1.6.21`, which a string comparison gets wrong. A manifest that will not parse exactly, or that offers anything but an `https://` download address, is ignored rather than guessed at — that address is handed to `open`, so it is validated before use.
- The fetch shells out to `/usr/bin/curl` rather than using Python's own HTTPS. The bundled app ships Homebrew's libssl, whose compiled-in certificate directory exists on the build machine and on no other Mac, so Python's verification would have failed everywhere except here — silently, meaning nobody would ever have seen an update notice. curl uses the macOS system trust store. Certificate verification is never disabled.
- `parse_version`, `is_update_available`, `parse_update_manifest`, `build_contact_body` and `build_mailto` are module-level functions rather than buried in the GUI, so the test suite can reach them. 115 tests now pass.

---

## v1.6.21 — 2026-09-07

### Fixed
- **A finished conversion now clears the selection, so the next one starts from nothing.** Previously only a *bespoke* batch tidied up after itself, and even then it blanked the typed numbers without emptying the file list. After any ordinary conversion the batch stayed loaded, so reopening the folder browser found a non-empty selection, offered **Add to List**, and quietly carried the already-converted files into the next batch to be written a second time. Since items can only ever be *added* to a selection, a list left loaded after a convert was a trap rather than a convenience.
  - The clear-up now runs after every conversion, bespoke or sequential, and empties the whole selection: files, folders, the detected input type and any typed IDs. A log line reports how many items were cleared.
  - It also runs after a **cancelled** batch. A half-finished list left loaded is the same trap, and predictable behaviour beats a special case.
  - The auto-incrementing start number is deliberately untouched, so sequential numbering carries on from where it reached rather than resetting to 1.

---

## v1.6.20 — 2026-09-03

### Documentation
- **Section 4.4 of the user manual rewritten as one coherent section.** Bespoke mode was documented a paragraph at a time across v1.6.13-v1.6.19, and it read like a changelog in prose: it appeared to contradict itself on when typed values are kept versus cleared (two true statements about different events, landing on the reader as a conflict), the "unticking starts over" note interrupted a passage about field values to talk about the file list, the pre-conversion checks arrived after a digression, and five inline version tags cluttered a section in a manual that already carries its version on the title page. It is now ordered by task — what it is for, turning it on, filling in the panel, what is kept and what is cleared (as a table rather than contradictory prose), the checks, what a blocked batch shows you, a worked example — and states that the panel shows about five rows at a time, which is the reason a blocked batch jumps to the offending field.

### Fixed
- **The app now reports its real version to macOS.** `MacHuna.spec` left `bundle_identifier=None`, so PyInstaller defaulted it to the bundle name `MacHuna`, and no version was stamped at all — every copy on the machine claimed the same identity and reported version `0.0.0` in Finder. The bundle is now `com.dnsvision.machuna` and stamps `CFBundleShortVersionString` / `CFBundleVersion` from the `VERSION` constant, so ⌘I in Finder tells one build from another. (A pre-v1.6.20 copy still shows `0.0.0`, which is now a useful signal in itself.)
  - This mattered in practice: with two copies of the app both claiming to be `MacHuna`, macOS could not distinguish a current build from an old one, and a stale copy was being launched from the Dock.

### Changed
- **The release checklist now refreshes David's own copy at `/Applications/MacHuna.app` on every release, and treats publishing to the public share folder as a separate, opt-in step.** The two were previously the same action, because the Dock pointed straight at the copy inside the shared folder — so keeping the public link on an older version also froze his own app. Running a build and publishing it are now independent decisions.

---

## v1.6.19 — 2026-09-03

### Changed
- **The Sony TGA "one clip at a time" message now leads with the fix instead of the restriction.** It already mentioned bespoke names, but only in its third paragraph, after two paragraphs about what could not be done. It now opens with "To batch convert to Sony TGA, tick 'Use bespoke names'", then explains why the shared Clip name field is limited to one clip. Someone who has just selected several clips wants the batch, and there is a way to have it.
- The grey note beside the shared **Clip name** field points at the alternative as well: "(all clips share this name, so they merge on import; for a batch, use bespoke names)".

---

## v1.6.18 — 2026-09-03

### Fixed
- **A resolved duplicate now clears both rows, not just the one you edited.** With two items set to the same number, correcting one left the *other* still showing `duplicate number` — a stale warning about a problem that no longer existed. Editing a field now re-checks the whole batch rather than only its own row, which is what a duplicate needs: it is a relationship between two rows, so fixing one half frees the other. A three-way clash behaves correctly too — fix one and the remaining pair stay marked, because they are still duplicates of each other. A marked row can also change its reason live (edit a duplicate into a number that already exists in the destination and it switches to `already in use`).
  - The re-check only refreshes rows that are **already** marked, so typing never turns a field red before you have tried to convert. Blank fields are the normal starting state, not something to warn about.
- Resetting the panel now destroys the old row widgets rather than only forgetting about them. They were invisible either way, but they held their old values and marks until something happened to trigger a rebuild.

---

## v1.6.17 — 2026-09-03

### Added
- **A blocked bespoke batch now takes you to the field that needs fixing.** Naming the offending items in the dialog was not much help when only four or five rows are visible at a time. Now, on top of the message:
  - every offending field's hint turns red and says what is wrong with *that* row — `needs a number`, `duplicate number` or `already in use` (`needs a name` / `duplicate name` for Sony TGA), while valid rows keep their neutral grey hint, so scrolling the panel shows exactly what is outstanding;
  - the panel scrolls to the **first** offending row and puts the cursor in its field;
  - typing in a marked field clears its own mark straight away, so the red marks left are the work remaining.
- New `bespoke_row_issues()` returns the per-row problem codes, alongside the existing grouped messages from `validate_bespoke_ids()`. Both are now thin wrappers over one shared analysis pass, so the dialog text and the field marks can never disagree.

### Fixed
- **Issue text no longer truncates.** The panel is measured once when the rows are built, at which point every hint reads `1-9999`; a longer mark such as `duplicate number` then needed more width than the canvas had been given and was clipped to `duplicat…`. The hint column now reserves a fixed width sized for the longest message, so nothing clips and — just as importantly — marking a field never shifts the layout sideways.

### Notes
- **The panel height stays fixed.** Growing it to fit the list was considered and rejected: it only moves the problem to "what happens when the list is taller than the window", which needs a resizable or paged layout rather than a taller frame. That is a job for the planned SwiftUI rewrite; jump-to-field makes the fixed height workable in the meantime.

---

## v1.6.16 — 2026-09-03

### Changed
- **Unticking the bespoke checkbox now clears the whole selection, not just the typed values.** It is the "start over" gesture: the file list, the folders it came from, the detected input type and the typed IDs all go, the summary returns to "No files selected." and Convert greys out. A log line says so, so the list is not seen to vanish without explanation. This is what stops a selection only ever growing — since v1.6.15 items can be *added* to a list, so there needed to be one clear way to empty it. **Open Files… → Select** still replaces the list without clearing anything else.

---

## v1.6.15 — 2026-09-03

### Added
- **Build a batch up from several folders — "Add to List".** The folder browser now offers a second button whenever something is already selected: **Select** replaces the list as before, **Add to List** appends to it. Open a folder, take two files, open another folder, take one more, and you have a three-item batch with three bespoke rows. Items already in the list are not added twice, and the summary line reports the combined selection (`2 folders: 3 video files`).
  - A batch has to stay one kind of job, so items can only be added within the same family: encoding media *to* SWS, or extracting SWS/EIF *back out*. Mixing the two is refused with an explanation rather than silently reinterpreted. Adding SWS to EIF (or the reverse) is allowed and yields the mixed selection MacHuna already supported.
  - New module-level `merge_input_types()` holds the rule, so it is unit-tested outside the GUI.

### Changed
- **Bespoke values are cleared when you untick the checkbox**, not just when you tick it — nothing typed into the panel is held while the mode is off.
- **"Select" now starts the bespoke panel blank**, since it replaces the list. **"Add to List" keeps what you have already typed** and gives the new items blank fields, which is the point of building a list up piece by piece. A selection change while bespoke stays on continues to preserve values, as before.
- Cancelling the folder browser no longer alters the current selection's input type. Previously the scanned folder's type was applied as soon as the dialog opened, before any button was pressed.

---

## v1.6.14 — 2026-09-03

### Changed
- **Bespoke fields now start blank every time you return to them.** Typed values were being kept for the whole session, so ticking the checkbox again — or starting a second batch — showed the numbers from the previous one. They are now cleared whenever you tick the checkbox on, and again once a bespoke batch has finished. Values are still kept across a **selection change** while bespoke mode stays on, which is the case where retyping them would be a nuisance. Carrying old numbers any further either invites reusing a number that has just been written, or leaves a guaranteed collision sitting in the field.
- **The bespoke panel's scrollbar now sits immediately beside the list** rather than out at the right-hand edge of the window. The panel is sized to its content instead of stretching to the full window width.

---

## v1.6.13 — 2026-09-03

### Added
- **Bespoke per-item output IDs on batch convert.** A new checkbox alongside the existing numbering and naming controls lets you set each selected item's output identity individually, instead of relying on the auto-sequence. Offered for the three outputs where MacHuna chooses the name: **Kahuna SWS** and **Kayenne EIF** ("Use bespoke numbering", an output number per item, 1-9999) and **Sony TGA** ("Use bespoke names", a 4-character clip name per item). Kayenne TGA and TGA Sequence are unaffected — they name themselves from the source and already batch cleanly.
  - Ticking it shows a scrollable panel with one row per selected item: the item's name and its own input field. **Fields start blank on purpose**, so it is obvious at a glance which items still need an ID. Changing the selection refreshes the list but keeps values already typed for items that are still selected.
  - While bespoke mode is on, the control it replaces is hidden — Start number and "Use source file number" for SWS, Start slot for EIF, the shared Clip name field for Sony TGA.
- **Multiple Sony TGA clips in one batch.** Sony TGA output was capped at one clip per batch because every clip shared the single Clip name field and would have overwritten the others in one folder. Bespoke names give each clip its own name, and therefore its own folder, so a Sony batch can now convert several clips at once. **The one-clip-at-a-time guard is retained when bespoke names are not in use** — the overwrite it prevents is still real there.

### Changed
- **Three blocking checks run before a bespoke batch starts**, all naming the offending items so they can be corrected:
  1. every row must hold a valid, in-range value;
  2. no two items may share a value within the batch;
  3. no value may collide with what is already in the destination folder — for SWS that covers both `N.SWS` as a file and `N.SWS/` as a split-file folder, for EIF `NNNN.eif`, for Sony a folder of that clip name.
  There is deliberately **no overwrite option**: a clash has to be resolved by changing the value.
- Default (unticked) behaviour is unchanged in every respect — Start number auto-increment, "Use source file number", and the EIF start slot all work exactly as before.

---

## v1.6.12 — 2026-08-05

### Fixed
- **Interlaced→progressive no longer plays at the wrong speed when the rates differ (Fix 9(b)).** Bob-deinterlacing turns each field into a frame, doubling the frame count. That lands on the target exactly only when the progressive target is double the interlaced source's frame rate (i50→p50, i5994→p5994). Every other pairing was left at whatever rate the deinterlace happened to produce, while the output claimed the target rate, so the clip ran fast or slow. A new shared helper `_i_to_p_filter()` now appends an explicit fps resample whenever deinterlacing alone would miss the target, and is used by all four i→p paths. Verified with real conversions: a 4s 25fps interlaced source aimed at 1080p60 produced 200 frames before (3.33s, too fast) and 240 after (4.00s, correct).
  - This also fixed a **previously unrecorded instance in `convert_clip` itself**, the path the review notes cited as the good example to copy. Its down-rate branch kept the source frame count and stamped the target rate on it, so a 29.97fps interlaced source converted to 1080p25 SWS ran 20% slow (120 frames before, 100 after). This one affects SWS output, so it is the more consequential of the two.
  - **Raw TGA sequences are unchanged and still assume the source standard matches the chosen output family.** A TGA pile has no declared frame rate anywhere in MacHuna, so there is no real rate to resample from. The assumption is now explicit in the code rather than implied by a magic number. Fixing it properly needs a UI field declaring a sequence's rate.
- **Sony TGA field order toggle now works (Fix 10).** The TFF/BFF control was displayed for Sony TGA output but ignored: the weave and the deinterlace parity were both hardcoded to TFF, so switching to BFF changed nothing. It is now honoured in all four places, for TGA-sequence and video-clip inputs, in both conversion directions. The conversion log states which field order was applied. `_p_to_i_field_map` gained a `field_order` parameter defaulting to `'TFF'`, so every other caller, including the hardware-confirmed SWS weave, is byte-for-byte unchanged. *(Which setting a Sony MVS actually wants remains hardware-unconfirmed — this makes the toggle functional so the desk test can answer that.)*
- **Stills no longer vanish silently on clip-style outputs (Fix 4).** A still selected with Kayenne EIF, Sony TGA or TGA Sequence output produced nothing at all: no file, no error, no log entry, because none of those paths has a handler for a single-image item. MacHuna now blocks the combination up front with an error naming the files. **Stills convert to Kahuna SWS only** — a single frame is not a clip, and single-frame EIF/TGA output is deliberately out of scope. Stills→SWS is unaffected. *(The same silent gap was found in the EIF output path, which the original review missed; one guard covers all three.)*

### Changed
- `USER_MANUAL.md`, `README.md` and `DEVELOPMENT_NOTES.md` corrected where they implied stills were valid input for clip-style outputs. The contradiction between those documents is what kept the question reopening.

---

## v1.6.11 — 2026-07-09

### Fixed
- **Video clip → EIF no longer plays at the wrong speed for non-25/50fps sources (Fix 14).** `convert_clip_to_eif` extracted frames at the *source* rate but stamped the EIF header at the nearest supported rate (25 or 50fps). When those two rates differed — any 29.97, 30, 59.94 or 60fps source — the frame count and the header disagreed, so a Kayenne played the clip at the wrong speed and duration (e.g. a 10s/60fps clip ran for 12s in slow motion). MacHuna now resamples the source to the chosen EIF rate during extraction, so the number of frames written always matches the header fps and the clip keeps its original duration. The resample is applied to both the fill and key planes, so they stay frame-synced. Sources already at 25 or 50fps are unaffected. *(EIF output as a whole remains hardware-unconfirmed — this corrects playback speed, not desk acceptance.)*

---

## v1.6.10 — 2026-07-08

### Fixed
- **Progressive→interlaced no longer produces a 2×-speed clip from a same-rate source (Fix 9(a)).** The p→i path field-weaves *pairs* of progressive frames into one interlaced frame, which halves the frame count. That is only correct when the source runs at the interlaced **field** rate (double the frame rate) — 50p→1080i50, 59.94p→1080i5994, 60p→1080i60. A **same-rate** source (25p→1080i50, 29.97p→1080i5994, 30p→1080i60) was being weaved too, silently halving the duration and playing at double speed. MacHuna now checks the source frame rate before weaving:
  - **Field rate (double):** weaves as before — unchanged, hardware-confirmed.
  - **Same frame rate:** blocked with a clear error (weaving would double the speed); no file is written. Carrying same-rate progressive as PsF is deliberately deferred pending a live-Kahuna test.
  - **Any other rate** (needs standards conversion, which MacHuna does not do): blocked with a clear error.
  - The rate decision lives in one shared helper, `_p_to_i_field_map()`, applied to every p→i path that knows its source frame rate: **video clip → SWS**, **SWS → SWS** (using the source SWS header's fps), and **clip → TGA** extraction.
- Raw **TGA-sequence** p→i paths are unchanged: a bare pile of TGA files carries no frame rate, so it is still assumed to be a double-rate field stream and weaved. This assumption is now documented in the code. (A same-rate 25p TGA render remains a parked case — no UI to declare a sequence's rate yet.)

### Tests
- Added `TestPToIFieldMap` covering the weave / same-rate-block / cross-rate-block decision and the tolerance handling (37 → 42 tests).

---

## v1.6.9 — 2026-07-08

### Fixed
- **SWS→SWS conversion metadata — clip name, key plane, and audio.** When converting an SWS between standards (e.g. 1080i/50 → 1080p/50), three problems are corrected:
  - The output header's **clip name** now follows the **source SWS's name** instead of the placeholder `0001` that came from the temporary intermediate frames. (New `clip_name_override` argument on `convert_tga_sequence`, passed by the SWS→SWS path.)
  - A **keyless source SWS no longer gains a phantom key plane.** The frame extractor always writes RGBA, so a source with no key was being silently re-encoded with an opaque key; the output key state now follows the source (`has_key`).
  - **Embedded audio** in a source SWS is not carried through the TGA-intermediate SWS→SWS pipeline. This was previously silent — the log now prints a clear warning that the audio was dropped.
- Added a `clip name: … key: …` line to the SWS write log so the above is visible during conversion. Validated in-app: 1080i/50 → 1080p/50 logged `clip name: 51  key: yes`.

### Investigated — no change
- **TGA-Sequence / Sony-TGA output alpha.** A review flagged that `yadif`/`tinterlace` might drop the key/alpha on these outputs. Verified empirically (RGBA test frames pushed through both filters, alpha channel measured before/after) that **alpha is preserved correctly** and the output TGAs retain their alpha — no code change required. Recorded here and in DEVELOPMENT_NOTES to prevent re-investigation.

### Documentation
- **USER_MANUAL brought fully current and a formatted PDF added.** Removed all Kayenne MOV output references (withdrawn v1.6.5), corrected the field-order default to TFF (BFF is the fallback, per v1.6.3), rebuilt the input→output tables to match `_update_output_options()` exactly, and documented the newer SWS→SWS, TGA-Sequence and Sony-TGA-from-TGA outputs. A styled PDF (`MacHuna_User_Manual.pdf`) is generated from the Markdown via `pandoc … --pdf-engine=weasyprint -c manual_style.css`.

---

## v1.6.8 — 2026-07-08

### Removed
- **720p/50 and 720p/59.94 withdrawn from the output standards.** Both are removed from the Standard dropdown (GUI and CLI) and from all four SWS format-constant tables. The *header bytes* for these standards were confirmed against K-Watch reference files, but the actual SWS **output was never verified on hardware**, and the v210 `plane_size` calculation is wrong for 1280-wide (non-48-multiple) output — so selecting 720p produced a corrupt file. This is a "broken and unverifiable export" withdrawal, **not** an "obsolete format" one: 720p/59.94 is still actively broadcast by ABC, Fox and their affiliates in 2026. It remains a genuine candidate for reinstatement once a K-Watch 720p reference file is available (to confirm the fill-plane layout) and hardware is on hand to verify — at which point the `plane_size` formula must also be corrected to the 128-byte line-alignment rule the decoder already uses. The confirmed 720p header bytes are retained in DEVELOPMENT_NOTES and HANDOVER_NOTES for that future work.

---

## v1.6.7 — 2026-07-08

### Fixed
- **TGA sequence → Kahuna SWS, interlaced source → progressive target now uses yadif deinterlacing instead of frame duplication.** When "TGA source interlaced" is ticked and a progressive target standard is selected, MacHuna previously wrote each interlaced frame twice into the ffmpeg concat list — doubling the frame count but leaving combed, juddery motion. It now applies `yadif=mode=send_field:parity=tff`, separating each interlaced frame into two progressive fields (TFF per SMPTE 274M) for correct, smooth motion. This matches the yadif approach already used by the TGA→EIF path (v1.6.4) and the SWS→SWS i↔p path (v1.6.5), honouring the "no frame duplication anywhere" requirement. The alpha/key chain automatically inherits the same filter, so fill and key stay frame-for-frame aligned. Validated in-app: a 30-frame interlaced source produced 60 progressive frames with a structurally sound SWS and smooth playback.

### Changed
- **`USER_MANUAL.md` added to the release checklist in `CLAUDE.md`.** The manual was previously omitted from the per-release update list, which allowed it to drift out of date behind the code. It is now an explicit checklist item.

---

## v1.6.6 — 2026-06-28

### Added
- **Sony TGA output for TGA sequence input.** Sony TGA now appears in the Output dropdown when the input is TGA sequences or stills. Enables direct TGA→Sony TGA conversion with full interlaced↔progressive handling — tick "TGA source interlaced" to indicate the source field state, select the target standard, and enter the 4-character clip name. Output frames are named `CN0000.tga, CN0001.tga…` in a `CN/` subfolder, matching the Sony MVS naming convention. P→I uses `tinterlace=mode=interleave_top` (TFF); I→P uses yadif.

---

## v1.6.5 — 2026-06-28

### Added
- **SWS→SWS standards conversion (interlaced↔progressive).** When the input is SWS files, the Output dropdown now includes "Kahuna SWS". Selecting it converts between standards — e.g. a progressive SWS collection can be re-output as interlaced SWS, or vice versa, with the Standard dropdown controlling the target. P→I uses `tinterlace=mode=interleave_top` (TFF); I→P uses `yadif=mode=send_field:parity=tff` (doubles frame count for higher target fps) or `yadif=mode=send_frame:parity=tff` (same frame count). Source interlace state is auto-detected from the SWS header — no user checkbox needed. Implemented as a two-step pipeline: frames extracted to a temporary TGA sequence, then re-encoded to SWS via the existing TGA→SWS path.
- **TGA Sequence output.** A new "TGA Sequence" output option appears when the input is TGA sequences or video clips. Converts between formats — useful for i↔p standards conversion within the TGA format. P→I uses `tinterlace=mode=interleave_top` (TFF); I→P uses yadif. For TGA input, source interlace state is set by the existing "TGA source interlaced" checkbox. Output frames are named `0001.tga, 0002.tga…` in a subfolder named after the source sequence or clip, inside the destination folder.

### Removed
- **Kayenne MOV removed from SWS output options.** The "Kayenne MOV" option has been removed from the Output dropdown when the input is SWS files. The format was unconfirmed on hardware and is withdrawn until it can be verified and offered consistently across all input types. Kayenne TGA, Kayenne EIF, and Sony TGA remain as SWS extraction targets.

---

## v1.6.4 — 2026-06-04

### Fixed
- **TGA→EIF interlaced path now uses yadif deinterlacing instead of frame duplication.** When "Source is interlaced" is ticked, each interlaced TGA frame is now properly separated into two progressive fields using `yadif=mode=send_field:parity=tff`, rather than the previous approach of writing each frame twice in the ffmpeg concat list. The EIF output is the same 50fps format and frame count, but motion is correctly rendered (smooth, no comb artefacts from duplicated fields). TFF parity is explicit per SMPTE 274M.

---

## v1.6.3 — 2026-05-15

### Changed
- **Field order default changed from BFF to TFF.** On engineer advice, TFF is the correct default for 1080i HD in all known workflows. The BFF option is retained in the UI as a fallback. TFF now appears first (left) in the radio button pair. Applies to all TGA extraction outputs (Kayenne TGA, Sony TGA) and EIF→TGA paths.

---

## v1.6.2 — 2026-05-15

### Fixed
- **EIF→EIF conversion was silently broken.** The Output dropdown offered "Kayenne EIF" as an output option when the input folder contained EIF files, but `_run_to_eif()` had no handler for EIF input items — they were silently skipped with no output and no error. The option is now removed from the dropdown when the input type is EIF-only or mixed EIF+SWS. SWS→EIF from a mixed folder continues to work correctly via the SWS handler.

---

## v1.6.1 — 2026-05-14

### Changed — code cleanup
- Removed five dead functions/methods left over from the folder-picker era: `_pick_from_folder`, `_load_from_item`, `_scan_folder_for_items`, `_scan_folder_for_player`, `_group_files_for_batch`
- Extracted shared EIF bit-field decode logic into a module-level `_eif_parse_unit` helper; removed duplicated inner `_unit_arrays` functions from `_decode_eif_frame` and `_decode_eif_frame_rgba`
- Moved `_EIF_UNIT_BYTES` constant to the EIF constants block; removed redundant `import numpy as np` from three functions
- Fixed Video Player status bar text (still said "select a folder" after switch to file picker)

---

## v1.6.0 — 2026-05-14

### Added — EIF read/write (Grass Valley Kayenne native format)

This release adds comprehensive EIF support: MacHuna can now read, write, and convert Kayenne `.eif` files in every direction. EIF is Kayenne's native clip format, reverse-engineered from real Kayenne-produced files.

**EIF as a conversion output (TGA seq / MOV / SWS → EIF):**
- New **Kayenne EIF** option in the Output dropdown. Converts any supported input to `.eif` format ready for Kayenne ClipStore / Image Store.
- Slot naming spinbox: output files are named `0001.eif`, `0002.eif` etc. (4-digit zero-padded), incrementing per batch item. Kayenne requires this naming convention.
- **TGA source interlaced** option available when converting TGA sequences to EIF. When ticked, MacHuna uses ffmpeg frame duplication (each frame listed twice in the concat file) to convert 25fps interlaced TGA frames to 50fps progressive EIF — the same approach used for TGA→SWS interlaced conversion.
- A conversion log is written to the destination folder after each EIF batch (consistent with SWS batch behaviour).
- EIF is always 1920×1080 progressive. Sources of other sizes are scaled. Frame rate rounded to nearest supported rate (25fps or 50fps). Output is `UNCONFIRMED` pending live Kayenne hardware test.

**EIF as a conversion input (EIF → SWS / Kayenne TGA / Sony TGA):**
- EIF files are now visible in the main conversion picker. Folders containing only `.eif` files are detected as `from_eif`; folders with a mix of `.eif` and `.sws` files are detected as `mixed_eif_sws`. Both expose all output options.
- **EIF → Kahuna SWS** — lossless direct YCbCr repack. Both formats store 10-bit BT.709 limited-range YCbCr; MacHuna maps EIF bit-fields directly to v210 BE words with no RGB round-trip. Output standard is auto-derived from EIF fps (25fps → 1080p25, 50fps → 1080p50); the user's Standard dropdown selection is ignored to prevent frame-rate mismatch. `UNCONFIRMED` pending Kahuna hardware test.
- **EIF → Kayenne TGA** — decodes EIF frames to full-resolution 1920×1080 RGBA TGA sequence. Progressive output: one TGA per EIF frame. Interlaced output: pairs of EIF frames field-woven to produce 50i TGA. Naming: `0001.tga`, `0002.tga` … `UNCONFIRMED` pending Kayenne hardware test.
- **EIF → Sony TGA** — decodes EIF frames to 32-bit RGBA TGA sequence. Progressive output (1:1 frame mapping) or interlaced output (field-woven pairs). Naming: `{clip_name}{frame:04d}.tga` (4-char clip name prefix). `UNCONFIRMED` pending Sony MVS hardware test.

### Added — Video Player improvements

- **File picker replaces folder picker.** The Video Player **Open…** button now opens a standard file picker rather than a folder picker. Files in the destination folder can be clicked directly without navigating into the folder. All file types remain supported; extension routing is handled in code after the pick.
- **Format label in info strip.** The player header row now shows the format of the loaded file for all types: `SWS`, `TGA`, `MOV`, `EIF`. Previously only EIF had a format indicator.

### Added — EIF Video Player improvements (backported from v1.5.39–v1.5.43)

*(These were released as patch versions but are grouped here as part of the v1.6.0 EIF feature set.)*

- **EIF frame rate auto-detected from header** (v1.5.42) — `0x0FC` stores frame duration in microseconds (40000 µs = 25fps, 20000 µs = 50fps). No fps prompt on open.
- **EIF key channel decoded** (v1.5.41) — `bits[29:20]` of each EIF word = key level (10-bit limited range: 64=transparent, 940=opaque). Wipe mattes and alpha channels now visible in key and composite panels.
- **EIF colour decode corrected** (v1.5.40) — Full pixel format reverse-engineered from real Kayenne footage (UCI Downhill World Cup title card). Each 32-bit LE word: bits[29:20]=key, bits[19:10]=Y, bits[9:0]=chroma C (even columns=Cb, odd=Cr, 4:2:2). Three 360-row units stack vertically to form 1920×1080.
- **EIF playback** (v1.5.39) — Grass Valley Kayenne `.eif` files open in the Video Player with full transport controls and quad display.

### Fixed

- **EIF→SWS double-speed playback.** When a 25fps EIF was converted to SWS with a 50fps standard selected, the output SWS had a 50fps header but only 25fps worth of frames — playing at double speed. MacHuna now auto-derives the output standard from the EIF fps, overriding the user's Standard dropdown selection for this conversion path.

### Known limitations and unconfirmed items (EIF)

The EIF write and conversion paths are coded and verified by analysis against real Kayenne-produced reference files, but none have been tested on live Kayenne hardware. Full detail in DEVELOPMENT_NOTES.md under "EIF hardware unknowns and roadmap".

- **EIF write output** — UNCONFIRMED. Never loaded on a live Kayenne ClipStore / Image Store.
- **25fps EIF movi chunk tag** — UNCONFIRMED. No 25fps reference EIF files were available for comparison; the 8-byte movi chunk tag at 0x8DC is assumed (`b'RIFFRIFF'`) rather than confirmed from hardware.
- **EIF tail length (128 vs 140 bytes)** — KNOWN GAP. Generated files use a 128-byte tail sentinel. Real files with frame count ≥ 36 have a 140-byte tail. Unknown whether Kayenne validates tail length.
- **EIF audio (.eaf companion files)** — NOT IMPLEMENTED. Kayenne companion `.eaf` files are suspected to carry audio. `has_audio` is always False. EIF audio format entirely unknown.
- **EIF→Kayenne TGA / EIF→Sony TGA** — UNCONFIRMED on hardware.
- **EIF→SWS lossless repack** — UNCONFIRMED on Kahuna hardware (round-trip verified in software only).
- **1080i content in EIF** — UNKNOWN. EIF is always stored progressively. How Kayenne handles originally-interlaced content is unknown.
- **Clip name and slot range requirements** — UNKNOWN. Whether Kayenne validates the embedded clip name or requires contiguous slot numbers is unconfirmed.

---

## v1.5.43 — 2026-05-14

### Added
- **Kayenne EIF output.** MOV/TGA sequences/SWS files can now be converted to Kayenne `.eif` format. Select "Kayenne EIF" from the Output dropdown. An UNCONFIRMED warning is shown (pending hardware verification on a live Kayenne desk). EIF is always 1920×1080; sources of other sizes are scaled. Frame rate is rounded to the nearest EIF-supported rate (25fps or 50fps). The output file uses the source filename stem as both filename and clip name.

---

## v1.5.42 — 2026-05-14

### Fixed
- **EIF frame rate now read from header.** `0x0FC` in the EIF header stores the frame duration in microseconds (40000 µs = 25 fps, 20000 µs = 50 fps). The Video Player no longer prompts for frame rate when opening an EIF file — it is detected automatically.
- **EIF key channel now correctly reported.** Video Player info bar was showing "Key: No" for EIF files despite always having a key. Fixed by passing `has_key=True` to the player header.

---

## v1.5.41 — 2026-05-14

### Fixed
- **EIF key/alpha channel now decoded.** `bits[29:20]` of each EIF word is the key level (10-bit limited range: 64=transparent, 940=opaque), not a constant framing marker as previously assumed. For fill clips, this is always 940 (fully opaque). For wipe/key clips, it contains the actual wipe ramp or alpha matte. The Video Player now shows the key in the key panel and the correctly composited image (over chequerboard) in the composite panel.

---

## v1.5.40 — 2026-05-14

### Fixed
- **EIF colour decode corrected.** EIF pixel format reverse-engineered from real mountain bike footage (UCI DOWNHILL clip). Each 32-bit LE word: bits[29:20]=key, bits[19:10]=Y luma, bits[9:0]=chroma (even columns=Cb, odd=Cr, 4:2:2). Each unit is 360 rows × 1920 columns; three units stack vertically to form 1920×1080. Previous decode treated data as standard v210 groups, forcing the key bits into chroma positions and producing entirely wrong colours (pink/magenta). Fill colours now decode correctly.

---

## v1.5.39 — 2026-05-14

### New
- **EIF playback in Video Player (experimental).** The Video Player now opens Grass Valley Kayenne `.eif` files. EIF is Kayenne's native clip format with a proprietary pixel encoding. MacHuna reads the header (clip name, frame count, video data offsets), decodes all three units per frame, and displays the full 1920×1080 image in the fill panel with full transport controls. No audio or key plane support yet. Frame rate is not encoded in the header — the fps prompt appears on open as with TGA sequences.

---

## v1.5.38 — 2026-05-14

### Improved
- **Video Player now uses folder-based file picker.** Clicking Open… in the Video Player now prompts for a folder rather than an individual file. The player scans the folder and shows a list of all playable items — TGA sequences are collapsed to one entry per sequence (same behaviour as the main Convert window). Double-click or press Open to load; if the folder contains only one item it loads directly without showing the list.

### Fixed
- **TGA fps picker dialog unresponsive on macOS.** The frame-rate dialog that appears after selecting a TGA sequence could appear behind the player window or fail to accept clicks. Fixed by calling `transient()` and `grab_set()` after the window is fully rendered, and adding `focus_force()`.
- **Video Player window title.** Title bar still read "SWS Preview Player" despite the rename in v1.5.33; now correctly shows "Video Player".

---

## v1.5.37 — 2026-05-14

### Fixed
- **Sony TGA multi-file guard.** Selecting more than one clip and converting to Sony TGA would silently overwrite the first clip's frames with the second (both land in the same folder, named after the single clip name). MacHuna now blocks this with a clear error dialog and asks the user to select a single clip.

---

## v1.5.36 — 2026-05-14

### Fixed
- **MOV → Sony TGA output folder now named after the 4-character clip name.** Previously the output folder used the MOV filename stem instead of the clip name, so a file like `myclip.mov` would produce a folder called `myclip` rather than `WIPE` (or whatever clip name was set). The MOV→TGA path now matches the existing SWS→TGA behaviour.

---

## v1.5.35 — 2026-05-13

### Docs
- README and USER_MANUAL now explicitly state that TGA sequences do not need to follow K-Watch naming conventions. Any consistently named, sequentially numbered sequence is accepted (K-Watch, After Effects, custom renders, etc.). Examples added to USER_MANUAL Section 7.

---

## v1.5.34 — 2026-05-13

### Fixed
- **TGA sequences without separators now detected correctly.** Files named with a plain letters+digits pattern (e.g. `LOGO0000.tga`) were silently skipped because the sequence-detection regex required a separator character (`_`, `.`, or `-`) between the base name and the frame number. The separator is now optional, so `LOGO0000.tga … LOGO0051.tga` is correctly grouped as a single TGA sequence.

---

## v1.5.33 — 2026-05-13

### Changed
- **Unified format-in / format-out interface.** MacHuna and Hula are no longer separate tools. A single Convert section replaces the old Settings row, Batch Convert row, and Hula button. The user opens a folder, the app detects what's inside (SWS files, video files, TGA sequences, stills), and the Output dropdown adapts to show only the valid targets for what was found.
- **Input autodetection.** Scanning a folder of SWS files offers Kayenne MOV / Kayenne TGA / Sony TGA as output options. Scanning a folder of MOV/video files offers Kahuna SWS / Kayenne TGA / Sony TGA. Mixed folders (video + TGA sequences + stills) offer Kahuna SWS only. Mixed SWS + other formats shows an error.
- **Adaptive controls.** Options shown depend on input type and selected output: Standard dropdown, Split >4GB, Ignore alpha, Auto play, Loop play, TGA source interlaced, Include audio, Clip name (Sony TGA), BFF/TFF field order (TGA outputs). Controls not relevant to the current conversion are hidden.
- **MOV → TGA path surfaced.** Previously coded but not accessible from the UI. Now available when a folder of MOV files is scanned and a TGA output is selected. A warning dialogue confirms the path is unconfirmed on hardware before proceeding.
- **Sony TGA output folder named after clip name.** Previously the output subfolder was named after the source SWS stem. Now uses the 4-character clip name (e.g. `WIPE/`) to match Sony MVS import conventions.
- **"SWS Player" renamed "Video Player"** — more accurately describes what it does (accepts SWS, TGA sequences, MOV/MP4/MXF/AVI).
- **HulaWindow removed from GUI.** The separate Hula Toplevel window is no longer launched. All Hula conversion logic is unchanged and now routed through the unified interface. The `HulaWindow` class is retained in the source for reference but is no longer called.

---

## v1.5.32 — 2026-05-13

### Changed
- **Watch Folder removed.** MacHuna is a field tool for freelancers, not a networked server app. Watch Folder was a legacy of the K-Watch workflow and is no longer needed. `WatchService` and all associated UI removed.
- **Slot Override removed.** Replaced with a "Use source file number" checkbox in Batch Convert. K-Watch named files (e.g. `WIPE201_30_0001.tga`) carry their slot number in the filename; ticking this uses it directly. Unticked: all items sequence from Start Number.
- **Smart folder browser replaces file picker.** "Open Files…" now opens a folder picker. The app scans the folder and shows a custom browser listing one entry per TGA sequence (collapsed with frame count) plus any other supported files. No more scrolling through hundreds of individual TGA frames.
- **"Include audio" moved to folder browser dialog.** Only shown when at least one video file with an audio track is detected. Hidden for TGA-only folders. Framed as "Exclude audio" (default = include).
- **"TGA source already interlaced" label shortened** to "TGA source interlaced".

### Fixed
- **TGA sequence → progressive standard played at double speed.** When a TGA sequence captured from an interlaced source (e.g. 1080i/50, 25fps display rate) was converted to a progressive standard (e.g. 1080p/50, 50fps), the frame count was unchanged, halving the duration. Fix: when "TGA source interlaced" is ticked and the target is progressive, each frame is duplicated in the concat to produce double the frame count and preserve duration.

---

## v1.5.31 — 2026-05-11

### Fixed
- **Hula: interlaced SWS → interlaced TGA target was incorrectly rejected.** When an interlaced SWS (e.g. 1080i/50, 25fps) was loaded into Hula with an interlaced standard selected, the batch runner sent it to `_hula_convert_tga_interlaced`, which immediately rejected it because 25fps < 48fps guard. The correct behaviour for an interlaced source + interlaced target is a straight frame dump (the frames are already woven). Fix: the batch runner now reads the source header fps first; sources below 48fps are passed to `_hula_convert_tga` with a log message advising the user to tick "TGA source already interlaced" when re-importing into Watch Folder.
- **Hula: Kayenne MOV encoder could not be cancelled.** `_hula_convert_mov` was calling `subprocess.run` directly, bypassing the `_run_ffmpeg` wrapper. Stop/Cancel had no way to kill the ffmpeg process mid-encode. Fixed: now calls `_run_ffmpeg(cmd, check=True)`.

---

## v1.5.30 — 2026-05-10

### Fixed
- **Interlaced→progressive conversion played at double speed (or faster).** When converting a 1080i/50 MOV to any progressive standard (1080p/50, 1080p/60, 720p/50 etc.), ffmpeg was passing through the source's 25 interlaced frames without deinterlacing. The SWS format variant tells the Kahuna (and SWSPlayer) to play at 50fps, so 25 frames played in half the expected time — double speed. Fix: MacHuna now detects interlaced→progressive conversions (`is_interlaced` source + progressive target), applies `yadif=mode=send_field` (bob deinterlace) to produce one output frame per input field, then resamples to the exact target fps. Frame count and audio timing are now both correct.
- **TGA sequence → interlaced standard played at double speed when source frames were already interlaced.** When TGA files extracted from an existing 1080i/50 SWS were re-wrapped targeting 1080i/50, MacHuna incorrectly applied `tinterlace`, treating each TGA as a progressive frame and pairing them up — halving the frame count and causing double-speed playback. Fix: a new **"TGA source already interlaced"** checkbox in the options row tells MacHuna to skip `tinterlace` and pass the frames through directly. Leave unticked for progressive animations/graphics that need genuine interlace conversion.

---

## v1.5.29 — 2026-05-10

### Added
- **Single batch log for Watch Folder TGA conversions.** When a set of TGA sequences is processed via the Watch Folder, MacHuna now waits until all sequences in the batch are complete before writing one combined log file (e.g. `MacHuna_Log_10-05-2026.txt`) listing every slot, sequence name, and status. Previously a separate log was written per sequence.
- **Watch Folder auto-stops after TGA batch completes.** Once all detected TGA sequences have been converted and no new TGA files arrive in the next scan cycle, the Watch service stops itself automatically and logs "Batch complete — watch stopped automatically."

---

## v1.5.28 — 2026-05-10

### Fixed
- **SWS Player crash when opening or playing a second audio file (heap corruption).** Closing a PortAudio stream from the main thread while the audio thread was inside `write()` corrupted PortAudio's internal C buffers. The corruption was then detected by `libsystem_malloc` when CoreGraphics tried to allocate memory (typically when the Open file dialog was shown), causing a `SIGTRAP / memory corruption of free block` crash. Fix: `stop()` no longer touches the stream at all — it sets the stop event, joins the audio thread (which exits within one write-chunk, ~100ms), then clears the reference. The audio thread's own `finally` block closes the stream safely from the thread that owns it. `_play()` also now checks the stop event after its 50ms pre-start sleep so it won't open a stream that is already being torn down.

---

## v1.5.27 — 2026-05-10

### Added
- **SWS Player now accepts TGA sequences and video files.** The "Open SWS..." button is now "Open..." and accepts `.SWS`, `.TGA` (picks the whole sequence from whichever frame you select), `.MOV`, `.MP4`, `.MXF`, `.MKV`, and `.AVI`. TGA sequences prompt for frame rate (23.976 / 25 / 29.97 / 30 / 50 / 59.94 / 60) before loading. Fill, Key, and Composite panels work for all formats; audio meters work for video files.
- MOV/video files with an alpha channel (e.g. ProRes 4444) correctly populate the Key and Composite panels. Alpha is detected via the source pixel format (`yuva*`, `rgba`, etc.).
- Audio extracted from video files is converted to the player's 16-channel PCM format (L→ch0, R→ch2) so the audio meters are active.

### Known issue
- SWS Player crashes when opening a second MOV/video file in the same session. SWS and TGA are unaffected. Fix scheduled for next session — suspected threading conflict between the audio extraction subprocess and the display reset on second open.

---

## v1.5.26 — 2026-05-10

### Added
- **Batch Convert confirmation dialog.** Clicking Open Files now shows a "Convert N file(s) starting at slot X?" prompt before conversion begins. Uses a custom `_ask_confirm` Toplevel to avoid the macOS app icon that appears in standard `messagebox` dialogs.

---

## v1.5.25 — 2026-05-10

### Added
- **Slot override** field in the Settings row. Set to any number to override the SWS slot derived from the TGA filename; subsequent sequences auto-increment from there. Defaults to 0 (use filename) and resets to 0 on every launch.

### Changed
- Settings row split into two lines — standard/slot override on row 1, conversion options (Split, Delete, Ignore alpha, Include audio, Auto play, Loop play) on row 2.
- Hula and SWS Player buttons in the Batch Convert row now always visible regardless of window width (packing order fixed).
- Default window size updated to 960×460 to better fit the new two-row settings layout.
- Batch Convert hint text shortened to "MOV, MP4, MXF, PNG, BMP, JPG only. TGA → Watch Folder."
- Fixed misleading "plays at double speed" warning in `convert_still` — a single still stored progressive in an interlaced wrapper is normal for graphics.

---

## v1.5.24 — 2026-05-10

### Fixed
- **TGA sequence P→I conversion was broken.** When converting a progressive TGA sequence to an interlaced standard (1080i50/59.94/60), two bugs were present: (1) no `tinterlace` filter was applied, so all 50 progressive frames were stored as-is in an interlaced SWS; (2) the frame count was not halved, so the SWS stored 50 frames at 25fps and played back at half speed. Both paths (fill and alpha/key) now apply `tinterlace=mode=interleave_top`, and the output frame count is derived from the actual file size after ffmpeg runs — matching the fix already in place for the MOV conversion path.

---

## v1.5.23 — 2026-05-10

### Added
- **Open in Finder** button added to the Watch Folder row, Destination Folder row, and Hula Destination Folder row. Opens the folder directly in Finder with one click — makes it practical to store folders anywhere on the machine without needing to remember their location. Warns if the folder is not set or does not exist.

---

## v1.5.22 — 2026-05-10

### Changed
- **Hula GUI redesigned:** Output target consolidated to three options — **Kayenne MOV**, **Kayenne TGA**, **Sony TGA**. When a TGA target is selected, a **Standard** dropdown (matching the main MacHuna standard picker — 1080i50, 1080p50, 720p50, etc.) appears. Interlaced standards trigger field-weaving automatically; progressive standards extract frames directly. Field order (BFF/TFF) shows only when an interlaced standard is selected. This replaces the old fixed "Sony MVS 25i" and "Sony MVS 50p" radio buttons.
- **Hula now accepts MOV input** as well as SWS. The file picker accepts `.sws` and `.mov`. MOV → TGA uses ffmpeg frame extraction (progressive) or PIL field-weaving (interlaced), matching the SWS path. MOV input is not valid for the Kayenne MOV target.
- `_hula_convert_tga_25i` renamed to `_hula_convert_tga_interlaced` and updated to support both Kayenne TGA and Sony TGA naming conventions.
- `_hula_run_batch` renamed `sws_paths` parameter to `input_paths` and added `standard` parameter (replaces `fmt`).
- Window title updated to "Hula — SWS / MOV Extractor".

### Added
- New `_hula_convert_mov_to_tga()` function handles MOV → TGA for all supported standards and both targets.
- `hula_standard` and `hula_field_order` now persisted in saved settings.

### Notes
- **Kayenne TGA output parameters are UNCONFIRMED** pending hardware verification. Contact engineering to confirm before relying on Kayenne TGA output in production.

---

## v1.5.21 — 2026-05-09

### Added
- Hula Sony MVS 25i: source guard rejects non-1080p50 files before converting, with a clear error message naming the file and its actual standard. Prevents silently producing bad output when the wrong SWS is loaded.

---

## v1.5.20 — 2026-05-09

### Added
- Hula: Sony MVS TGA target split into two options — **Sony MVS TGA (50p)** (straight progressive, existing behaviour) and **Sony MVS TGA (25i)** (new field-woven interlaced output for older MVS desks that don't support 50P).
- Sony MVS TGA (25i) weaves pairs of consecutive 50P frames into interlaced frames via numpy line-interleaving, halving the frame count. Includes a **BFF/TFF field order toggle** (defaults to BFF, typical for PAL/50Hz Sony MVS desks). Field order can be flipped on-site if motion artefacts appear.

---

## v1.5.19 — 2026-05-09

### Changed
- SWS Player and Hula file list now display compact broadcast-style metadata: standard (e.g. `1080i50`), frame count (e.g. `30frms`), and wall-clock duration (e.g. `1.20s`). Replaces the previous `width×height  fps  frames` format.
- Duration display omits leading zero sections — clips under a minute show seconds only (`1.20s`), longer clips show `MM:SS.xxs` or `HH:MM:SS.xxs`.
- SWS Player standard name now derived from the format variant byte (same as Hula), ensuring consistent labelling across both tools.

---

## v1.5.18 — 2026-05-09

### Added
- Progressive-to-interlaced transcoding. When a progressive source is converted to an interlaced standard (1080i/50, 1080i/59.94, 1080i/60), MacHuna now weaves pairs of progressive frames into genuine interlaced frames using the ffmpeg `tinterlace=mode=interleave_top` filter. Frame count halves (e.g. 60 frames at 50fps → 30 frames at 25fps for 1080i/50). Field order is Top Field First (TFF) — SMPTE standard for 1080i HD — pending hardware confirmation on a live Kahuna. The previous "source is progressive" warning is replaced with a log message describing the transcode.

---

## v1.5.17 — 2026-05-09

### Fixed
- Standard code (0x188) for all interlaced standards corrected to `0xc923`. The 0x8000 bit flags interlaced scanning, not drop-frame timing as previously assumed. Previously, 1080i/50 and 1080i/60 were written with `0x4923` (progressive code); K-Watch reference files confirm all three interlaced standards use `0xc923`. The Kahuna was tolerating the wrong value because it uses the format variant field (0x18C) as the primary standard discriminator, but MacHuna output now matches K-Watch exactly. Confirmed by hex analysis of a K-Watch P→I transcode (1080p/50 MOV → 1080i/50 SWS).

---

## v1.5.16 — 2026-05-09

### Changed
- TGA files removed from the Batch Convert file picker. Batch Convert handles MOV, MP4, MXF, MKV, AVI, PNG, BMP, and JPG only. TGA sequences must use the Watch Folder service. A hint label in the Batch Convert row makes this explicit.

---

## v1.5.15 — 2026-05-09

### Fixed
- SWS Player playback loop now uses absolute timing to prevent frame jitter. Previously, any sleep overshoot in one frame carried into the next and accumulated. The loop now calculates sleep relative to an absolute start time so drift self-corrects each frame.

---

## v1.5.14 — 2026-05-09

### Fixed
- SWS Player now plays interlaced files at the correct speed. 1080i/50, 1080i/59.94, and 1080i/60 were playing at double speed because the fps lookup was returning the field rate (50/59.94/60) rather than the frame rate (25/29.97/30). Each stored SWS frame is a full frame, not a field.

---

## v1.5.13 — 2026-05-09

### Fixed
- SWS Player and Hula now determine fps by reading the format variant field (0x18C) rather than the standard code (0x188). Since eight standards share the same standard code (0x4923), the old lookup returned 50fps for everything including 1080p/25 (should be 25fps) and 60fps standards (should be 60fps). The format variant values are all unique so the new lookup is unambiguous. The standard code lookup is retained as a fallback for third-party files.

---

## v1.5.12 — 2026-05-09

### Fixed
- Stop and Cancel Batch now correctly kill ffmpeg during audio extraction, TGA sequence conversion, and alpha extraction fallback. These paths were using `subprocess.run` directly instead of the `_run_ffmpeg` wrapper, making them invisible to the kill mechanism introduced in v1.5.7.

---

## v1.5.11 — 2026-05-09

### Fixed
- `convert_tga_sequence`: Ignore alpha/key option now correctly omits the key plane entirely when ticked, matching the behaviour of `convert_still` and `convert_clip`. Previously, ticking Ignore alpha on a TGA sequence would still generate a white key plane. Header fields 0x1A8 and 0x1B4 are now correctly zeroed when no key plane is written.

---

## v1.5.10 — 2026-05-09

### Fixed
- Format variant field (0x18C) now uses a confirmed per-standard lookup table (`FORMAT_VARIANTS`) instead of the simple interlaced/progressive logic from v1.5.5. The v1.5.8 analysis had confirmed the correct values for all nine standards but the code was not updated at that time. Standards affected: 1080i/59.94 (0x05), 1080i/60 (0x04), 1080p/25 (0x13), 1080p/59.94 (0x17), 1080p/60 (0x16), 720p/50 (0x10), 720p/59.94 (0x0f). Values for 1080i/50 (0x08) and 1080p/50 (0x18) were already correct.

---

## v1.5.9 — 2026-05-09

### Changed
- Video standards dropdown now shows only confirmed standards. Unverified standards (1080p29.97, 1080p30, 2160p variants) removed pending verification against K-Watch reference files.

---

## v1.5.8 — 2026-05-09

### Fixed
- Video standard codes (0x188) and format variant values (0x18C) fully confirmed by hex analysis of K-Watch reference files for all nine supported standards. Previous values for 1080i59.94, 1080i60, 1080p25, 1080p59.94, 1080p60, 720p50, and 720p59.94 were estimated and have now been replaced with confirmed values.
- 1080i/59.94 correctly uses standard code 0xc923 (not 0x4923) -- the 0x8000 bit appears to flag drop-frame timing.
- Format variant field (0x18C) is now a full confirmed lookup table rather than a simple interlaced/progressive flag.

### Added
- Progressive-to-interlaced mismatch warning. When an interlaced output standard is selected but the source file is detected as progressive, MacHuna logs a clear warning explaining that the video data will remain progressive and will play back at double speed on the Kahuna. Recommends using a native interlaced source or K-Watch for correct interlaced output.
- Interlaced source detection via ffprobe `field_order` field added to `get_video_info()`.

---

## v1.5.7 — 2026-05-08

### Fixed
- Stop button now kills the currently running ffmpeg process immediately, rather than waiting for the current file to complete. Effective for long MOV conversions; for rapid TGA floods the watch folder scan thread may have already queued additional files which will still complete.

### Added
- Cancel Batch button added to the main button row. Disabled by default, enables automatically when a batch conversion starts via Open Files. Kills the current ffmpeg process and stops after the current file. Conversion log is not written if the batch is cancelled.

---

## v1.5.5 — 2026-05-08

### Fixed
- Format variant field at header offset 0x18C now correctly set to 0x08 for interlaced standards (1080i50, 1080i5994, 1080i60) and 0x18 for progressive standards. Previously hardcoded to 0x18 regardless of standard, causing interlaced files to be identified as progressive on the Kahuna desk. Confirmed by hex analysis of K-Watch reference files.

---

## v1.5.4 — 2026-05-07

### Fixed
- Default window size set to 1121x592, matching a well-proportioned layout on a MacBook Air display. Window size is persisted between sessions -- MacHuna remembers the last size you set.

---

## v1.5.3 — 2026-05-07

### Fixed
- Interim window size adjustment (superseded by v1.5.4).

---

## v1.5.2 — 2026-05-07

### Fixed
- Window no longer opens too narrow on first launch, hiding the Settings checkboxes. Minimum window width set to 960px. Window size persisted to settings on quit and restored on next launch.

---

## v1.5.1 — 2026-05-07

### Fixed
- Sony MVS TGA naming convention corrected: clip name now prefixes the frame number (e.g. `WIPE0000.tga`) rather than following it. This matches the actual Sony MVS import behaviour confirmed from real-world TGA sequences.

---

## v1.5.0 — 2026-05-07

### Added
- **Hula SWS Extractor** integrated as a built-in tool. A Hula button in the Batch Convert row opens a non-modal window for converting .SWS files back to Kayenne MOV, Kayenne TGA, or Sony MVS TGA format. Settings persisted under `hula_` prefixed keys in `~/.kwatch_settings.json`.

---

## v1.4.1 — 2026-05-07

### Fixed
- SWS Player audio detection now uses `aud_offset` (0x1E8) and `aud_fmt` (0x1EC) fields rather than `aud_frame_size` (0x1C2). Fixes audio not being detected in third-party SWS files where the frame size field carries a non-standard value (e.g. 0x3EC0 rather than 0x1680).

---

## v1.4.0 — 2026-05-07

### Added
- **SWS Preview Player** integrated as a built-in tool. An SWS Player button in the Batch Convert row opens a non-modal quad-display player (fill, key, composite, audio meters) with transport controls. Multiple player windows can be open simultaneously.

---

## v1.3.0

### Added
- **Large file support.** Files larger than 4GB are automatically split into 2GB FAT32-safe chunks matching the K-Watch split file format exactly. Confirmed working on a live Grass Valley Kahuna mainframe.

### Fixed
- `build_sws_header()` uint32 overflow for files >4GB — 0x1CC field now capped at 0xFFFFFFFF and patched correctly by `_write_sws_split()`.

---

## v1.2.1

### Added
- A conversion log (.txt) is written to the destination folder after each batch convert operation.

---

## v1.2.0

### Added
- **Batch Convert** section with file picker (Open Files button), start number field, and alphabetical ordering. Converts MOV, MP4, and still image files without requiring the Watch Folder service.

---

## v1.1.0

### Added
- **Audio support.** 16-bit LE PCM, 16 channels, 48kHz. Correct K-Watch channel mapping (L=Ch1, R=Ch3) confirmed by hex analysis of K-Watch reference files. Include audio checkbox added to GUI (default: on). Confirmed working on live Kahuna.
- **Auto play / Loop play flags.** Bits 2 (0x04) and 3 (0x08) of the video standard code at 0x188, confirmed by hex analysis across all four flag combinations. Both checkboxes added to GUI (default: off).
- **Ignore alpha/key option.** When ticked, no key plane is written and header fields 0x1A8 and 0x1B4 are zeroed, matching K-Watch no-alpha behaviour. Confirmed by live Kahuna test.

---

## v1.0.0

### Initial release
- Watch folder service monitoring for incoming media files
- Converts MOV, MP4, MXF, MKV, AVI, TGA sequences, and still images to .SWS
- Fill and key planes encoded as v210 big-endian
- BT.709 colour space with limited range (confirmed correct luminance on live Kahuna)
- Supports 1080i50, 1080i29.97, 1080p25, 1080p50, 720p50, 720p59.94
- Settings persisted to `~/.kwatch_settings.json`
- SWS format reverse-engineered from K-Watch reference files and verified on a live Grass Valley Kahuna mainframe
