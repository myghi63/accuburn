# Accuburn

Everybody uses Exact Audio Copy (Windows) or Whipper (Linux) to extract audio
from CDs with precision. Accuburn does the reverse: burn your .flac tracks from
the current folder onto a CD-R/CD-RW easily, with precise offset correction.
The resulting disc will usually be reported as "rip accurate" by AccurateRip.

```
track  1: rip accurate     (confidence  13 of  14) v1 [80ff4ed9], v2 [1d89c200], DB [80ff4ed9, 1d89c200]
track  2: rip accurate     (confidence  13 of  14) v1 [8c9a8bbf], v2 [dbe3497c], DB [8c9a8bbf, dbe3497c]
track  3: rip accurate     (confidence  13 of  14) v1 [6681e6a7], v2 [42280c7e], DB [6681e6a7, 42280c7e]
track  4: rip accurate     (confidence  13 of  14) v1 [1d1fc0f6], v2 [500fe40b], DB [1d1fc0f6, 500fe40b]
track  5: rip accurate     (confidence  13 of  14) v1 [299d7564], v2 [8d854724], DB [299d7564, 8d854724]
track  6: rip accurate     (confidence  13 of  14) v1 [3e93a846], v2 [6f1b4592], DB [3e93a846, 6f1b4592]
track  7: rip accurate     (confidence  13 of  14) v1 [5ef6abd6], v2 [e49b8ab2], DB [5ef6abd6, e49b8ab2]
track  8: rip accurate     (confidence  13 of  14) v1 [d1cc737c], v2 [3905d9e4], DB [d1cc737c, 3905d9e4]
track  9: rip accurate     (confidence  13 of  14) v1 [b1644314], v2 [76a97068], DB [b1644314, 76a97068]
```

Example with the album *Infected Mushroom - The Gathering*, previously ripped
from the original CD with Whipper.

Note: when the last track does not end on silence, the copy is still
bit-exact, but the disc may not be recognized by AccurateRip because the
added padding changes the disc hash. This behavior is expected and automatic
(it exists so no real audio is ever dropped); it can be disabled with
`--no-auto-pad` (see Typical command).

## Supported hardware

- **Drives**: writers whose burned audio lands before the track boundary
  (positive read offset by convention). Example: PIONEER DVD-RW DVR-S21
  GH24NSD5 (PA01), read offset +6 / write offset -6 -> use `--shift 6`.
  Negative `--shift` is not supported.
- **Media**: empty CD-R, or CD-RW (existing data can be blanked before
  burning).

## Installation

System dependencies (all in the official repositories):

```bash
# Debian/Ubuntu
sudo apt install flac sox cdrdao cdrecord cue2toc whipper

# Fedora (cue2toc ships inside the cdrdao package)
sudo dnf install flac sox cdrdao cdrecord whipper

# Arch Linux
sudo pacman -S flac sox cdrdao cdrecord whipper
```

Then install Accuburn itself (the `verify` extra pulls numpy, needed for the
rip comparison and the auto-pad silence check):

```bash
python3 -m venv ~/.local/share/accuburn
~/.local/share/accuburn/bin/pip install '/path/to/accuburn[verify]'
ln -sf ~/.local/share/accuburn/bin/accuburn ~/.local/bin/accuburn
```

## Typical command

```bash
accuburn burn --open-tray .
```

Burns the FLACs in the current directory: offset auto-detected (whipper
config, then the AccurateRip drive database), lowest media speed chosen,
non-empty CD-RW blanked after confirmation, and the disc verified with
whipper + bit-compare. Before burning, a pre-check identifies the layout on
MusicBrainz and compares the source FLACs against AccurateRip; it asks to
continue when no MusicBrainz release matches the layout, when MusicBrainz is
unavailable, or when the sources do not match AccurateRip for a recognized
disc.

| Flag | Default | Description |
|---|---|---|
| `--shift N` | auto-detect | Offset correction, stereo samples per channel |
| `--speed N` | lowest of media | Burn speed |
| `--blank MODE` | auto | CD-RW erase: minimal with full fallback; `no` refuses non-empty media |
| `--no-verify` | off | Skip the whipper rip and bit-compare |
| `--open-tray` | off | Eject the tray during the cooldown wait; close it before the rip |
| `--no-precheck` | off | Skip the MusicBrainz/AccurateRip pre-burn check |
| `--sox-quality Q` | ultra | Resampler quality for non-CD-DA tracks |
| `--no-auto-pad` | off | Never extend the tail (exact TOC replicas) |
| `--gap` / `--tail` SEG | 0 | Silence between / after tracks |
| `--cue FILE.cue` | — | Reuse titles/ISRCs/order from a whipper CUE; PREGAP lines reproduce the original layout (EAC-style: files contiguous, first PREGAP becomes lead-in) |
| `--device DEV` | /dev/sr0 | Drive |
| `--out DIR` | cache dir | Explicit work directory (artifacts stay there; overrides `--keep`) |
| `--keep` | off | Move cache artifacts to `~/accuburn/Kept` after a successful burn |
| `--yes` | off | Skip confirmation prompts (erase and pre-check) |
| `--title` `--artist` `--date` `--genre` `--upc` | tags | Album metadata overrides |

If the drive has no disc, accuburn asks you to insert a CD-R/CD-RW; a disc
with content that is not CD-RW is ejected with instructions. Verification
starts after the burn: a drive cooldown — 3 minutes, or 5 minutes on laptop
chassis (no tray eject there; laptop drives often cannot close themselves) or
for CD-RW media written above 4X. Artifacts of burns that fail during or
after writing go to `~/accuburn/Failed/`; failures before the burn discard
the work directory (unless `--keep` or `--out`). With `--keep` on success,
artifacts go to `~/accuburn/Kept/`, named `<Album - Artist> [toc-hash]`.

## Development status

This software already works and has been tested on real hardware, but it is
still in its early development stage. Guidelines for contributions will be
created soon.

## Dependencies

Runtime:

- `flac`/`metaflac` — decoding and tag reading;
- `sox` — automatic conversion to 44.1 kHz/16-bit/stereo when needed;
- `cdrdao` + `cue2toc` — burning (DAO) and TOC/CD-TEXT generation;
- `cdrecord` — media/drive speed detection (`-prcap`);
- Python 3.10+ (stdlib only for building/burning).

Optional:

- `whipper` — only for `--verify` and `verify` (pulls cd-paranoia and friends);
- `numpy` — rip comparison and the auto-pad silence check (`pip install
  'accuburn[verify]'`); without it, auto-pad always applies and `verify`
  refuses to run.

Calibration note: tested with Massive Attack *Protection* and Infected Mushroom
*The Gathering* on a PIONEER DVR-S21 (PA01) with whipper at `read_offset = 6`,
a case where the correction is `--shift 6`.

## License

GPL-3.0-only. See [LICENSE](LICENSE).