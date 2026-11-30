"""Turn audio/tracks.yaml into voice files for the DFR0534 module, using Piper (offline neural TTS).

    pip install piper-tts pyyaml imageio-ffmpeg
    python audio/make_audio.py --lang en            # -> audio/en/01.mp3 ... + durations.json
    python audio/make_audio.py --lang nl
    python audio/make_audio.py --lang en --only 1,3,8 --voice en_US-amy-medium --pitch 1.15 --out C:/temp/try

The voice, pitch, speed and loudness come from the `voice:` block in tracks.yaml; the flags override them.
ffmpeg comes from your PATH, or else from the imageio-ffmpeg package (a bundled copy, nothing to install).
File names are just the track number (01.mp3) because the module uses old 8.3 DOS file names.

How the "cute, loud" sound is made:
  1. Piper speaks the line `pitch` times SLOWER than wanted.
  2. ffmpeg plays it back `pitch` times faster (asetrate): the speed is right again, and the voice is
     higher and a little "smaller", like a small robot. No time-stretching, so no robotic warble.
  3. A high-pass at 150 Hz (the 8 ohm speaker can't play deeper; that energy only causes distortion),
     a compressor (quiet syllables come up, so the speech is denser and sounds louder), an EBU R128 loudness
     measurement and the exact gain to the target (every track equally loud), and a limiter at -2 dBFS (MP3 encoding adds up to ~1 dB, so files stay under 0 dBFS).
     Piper's own files sit at about -14 LUFS and touch 0 dBFS (they clip a little); ours are -12 LUFS
     with headroom. Louder than that has to come from the module's volume (config audio.volume).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RATE = 22050                # the module plays this fine, and it keeps the files small (8 MB flash)
FALLBACK_VOICE = {"en": {"model": "en_GB-cori-high"}, "nl": {"model": "nl_NL-ronnie-medium"}}


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def ensure_voice(voice: str, voices_dir: Path) -> Path:
    model = voices_dir / f"{voice}.onnx"
    if not model.exists():
        voices_dir.mkdir(parents=True, exist_ok=True)
        print(f"Downloading voice {voice} ...")
        subprocess.run(
            [sys.executable, "-m", "piper.download_voices", voice, "--download-dir", str(voices_dir)],
            check=True,
        )
    return model


def synthesize(voice, text: str, wav_path: Path, length_scale: float) -> None:
    from piper import SynthesisConfig

    config = SynthesisConfig(length_scale=length_scale)
    with wave.open(str(wav_path), "wb") as wav:
        voice.synthesize_wav(text, wav, syn_config=config)


def wav_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as wav:
        return round(wav.getnframes() / wav.getframerate() * 1000)


def style(ffmpeg: str, src: Path, dst: Path, pitch: float, lufs: float) -> None:
    """Pitch up, clean up for a small speaker, and normalise loudness (two passes, so it lands on target)."""
    with wave.open(str(src), "rb") as wav:
        rate = wav.getframerate()
    shape = (f"asetrate={round(rate * pitch)},aresample={RATE},highpass=f=150,"
             "acompressor=threshold=-24dB:ratio=4:attack=5:release=120:makeup=3")
    target = f"I={lufs}:TP=-1.5:LRA=5"

    probe = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", str(src),
                            "-af", f"{shape},loudnorm={target}:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, check=True)
    measured = float(json.loads(re.findall(r"\{[^{}]*\}", probe.stderr)[-1])["input_i"])
    # Plain gain to the target, then a limiter. (loudnorm's own linear mode refuses to raise short,
    # peaky clips, so speech landed 2-5 dB short of the target; its dynamic mode pumps on short clips.)
    gain = lufs - measured
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
                    "-af", f"{shape},volume={gain:.2f}dB,aresample={RATE},"
                           "alimiter=limit=0.79:attack=3:release=60:level=false",   # -2 dBFS (MP3 adds ~1 dB)

                    "-ac", "1", "-ar", str(RATE), "-sample_fmt", "s16", str(dst)],
                   check=True)


def to_mp3(ffmpeg: str, wav_path: Path, mp3_path: Path) -> None:
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(wav_path),
                    "-ac", "1", "-ar", str(RATE), "-b:a", "64k", str(mp3_path)], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lang", default="en", choices=["en", "nl"])
    parser.add_argument("--voice", help="Piper voice name, e.g. en_GB-cori-high")
    parser.add_argument("--pitch", type=float, help="1.0 = natural; 1.12 = about 2 semitones higher")
    parser.add_argument("--speed", type=float, help="Piper length scale; 1.0 = normal, >1 = slower")
    parser.add_argument("--loud", type=float, help="loudness of normal lines in LUFS, e.g. -14")
    parser.add_argument("--soft", type=float, help="loudness of soft (night) lines in LUFS, e.g. -21")
    parser.add_argument("--only", help="comma-separated track numbers, e.g. 1,3,8 (for trying voices)")
    parser.add_argument("--out", type=Path, help="output folder (default: audio/<lang>)")
    parser.add_argument("--plain", action="store_true", help="no pitch or loudness styling (the old sound)")
    parser.add_argument("--format", default="mp3", choices=["mp3", "wav"])
    args = parser.parse_args()

    data = yaml.safe_load((HERE / "tracks.yaml").read_text(encoding="utf-8"))
    tracks = data["tracks"]
    vcfg = data.get("voice") or {}
    lang_cfg = {**FALLBACK_VOICE[args.lang], **(vcfg.get(args.lang) or {})}
    voice_name = args.voice or lang_cfg["model"]
    pitch = args.pitch or float(lang_cfg.get("pitch", 1.0))
    speed = args.speed or float(lang_cfg.get("speed", 1.1))
    loud = args.loud if args.loud is not None else float(vcfg.get("loud_lufs", -14))
    soft = args.soft if args.soft is not None else float(vcfg.get("soft_lufs", -21))
    if args.only:
        wanted = {int(n) for n in args.only.split(",")}
        tracks = {n: t for n, t in tracks.items() if n in wanted}

    ffmpeg = find_ffmpeg()
    if ffmpeg is None and not args.plain:
        sys.exit("ffmpeg not found: `pip install imageio-ffmpeg` (or put ffmpeg on PATH), or use --plain.")
    use_mp3 = args.format == "mp3" and ffmpeg is not None
    if args.format == "mp3" and not use_mp3:
        print("ffmpeg not found: writing WAV files instead.")

    from piper import PiperVoice
    voice = PiperVoice.load(str(ensure_voice(voice_name, HERE / "voices")))
    out_dir = args.out or HERE / args.lang
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Voice {voice_name}  pitch {pitch}  speed {speed}  loud {loud} LUFS  soft {soft} LUFS"
          + ("  (plain)" if args.plain else ""))

    durations = {}
    with tempfile.TemporaryDirectory() as tmp:
        for number, track in sorted(tracks.items()):
            raw = Path(tmp) / f"{number:02d}-raw.wav"
            wav_path = out_dir / f"{number:02d}.wav"
            if args.plain:
                synthesize(voice, track[args.lang], wav_path, speed)
            else:
                synthesize(voice, track[args.lang], raw, speed * pitch)  # slower now, sped up by `style`
                style(ffmpeg, raw, wav_path, pitch, soft if track.get("soft") else loud)
            durations[str(number)] = wav_ms(wav_path)
            if use_mp3:
                to_mp3(ffmpeg, wav_path, out_dir / f"{number:02d}.mp3")
                wav_path.unlink()
            print(f"  {number:02d}  {durations[str(number)]:5d} ms  {'soft ' if track.get('soft') else '     '}"
                  f"{track['name']}")

    if not args.only:
        (out_dir / "durations.json").write_text(json.dumps(durations, indent=2) + "\n", encoding="utf-8")
    print(f"Done: {len(durations)} files in {out_dir}")


if __name__ == "__main__":
    main()
