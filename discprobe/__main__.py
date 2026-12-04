"""Command line: python -m discprobe <command>; run it with -h, or `guide`, to see the commands."""

from __future__ import annotations

import argparse
import csv
import datetime
from functools import wraps
import json
import math
import os
from pathlib import Path
import sys

try:
    from . import guide, i18n, info, mmc, qos, timing, ui
    from .drive_lock import DriveBusy, drive_operation
except ImportError as e:    # half a copy of this folder: i18n may be what is missing, so it says so in both languages
    if (e.name or "").split(".")[0] != __package__:
        raise
    sys.exit(f"The disc-probe files in {os.path.dirname(os.path.abspath(__file__))} are incomplete. Download or clone it again, "
             "then run this from inside the new folder.\n"
             "这个文件夹里的 disc-probe 文件不完整。请重新下载或 clone，再到新的文件夹里运行。")

# Tile target palette: the A5/92 pair, B9 and 66, aperiodic mixes of the 3.2T (A5-like)
# and 8T (92-like) classes, then along-track periods 32T, 48T and 64T (16T is 92). The
# period sequences were found with discprobe/efmplus.py and hold their period from any
# start state (evidence/coverage/periods.txt).
DEFAULT_PALETTE = ("A5", "92", "B9", "66", "MIX:A5,62,B1,61,65,A7", "MIX:92,87,83,8D,60",
                   "8B", "2AE304", "ED00")
TIMING_WAIT_S, GEO_WAIT_S = 90.0, 300.0     # usual lengths, until a run can estimate its own


class _Rerun(Exception):
    """Start over with these arguments added, after the person agreed to them."""

    def __init__(self, extra):
        self.extra = extra


def _fail(message, hints=()):
    """Exit with an error, plus what to do about it at a terminal."""
    if ui.term().interactive and hints:
        print(message, file=sys.stderr)
        _next(hints)
        sys.exit(1)
    sys.exit(message)


def _reason(e: OSError) -> str:
    """The system's message, for a sentence of ours; it brings its own full stop. Scripts see it as it always was."""
    return e.strerror.rstrip(" .\u3002") if ui.term().interactive else e.strerror


def _os_error(e: OSError) -> str:
    """At a terminal a missing file is said plainly; scripts keep the form they always saw."""
    if isinstance(e, FileNotFoundError) and e.filename and ui.term().interactive:
        name = str(e.filename)
        where = "" if os.path.isabs(name) else f"\nIt looked in {os.getcwd()}. A full path works too, in quotes if it has spaces."
        example = "\nmy_picture.png is only an example: use the name of your own picture." if os.path.basename(name) == "my_picture.png" else ""
        return f"no such file: {name}{where}{example}"
    return f"error: {e}"


def _next(lines, args=None) -> None:
    """Advice after a command; the lines to copy stand out. With `args`, the progress list goes before what comes next."""
    if lines and args is not None and ui.term().interactive and not getattr(args, "sim", None) and "geo-SIM-" not in str(getattr(args, "geo", "")):
        at = next((i for i, line in enumerate(lines) if line.startswith("Next")), 0)
        lines = [*lines[:at], *guide.progress_lines(getattr(args, "media", "dvd"), getattr(args, "out", "results")), *lines[at:]]
    if lines:
        ui.say()
    for line in lines:
        if isinstance(line, guide.Quiet):
            ui.say(line, "dim")
        elif isinstance(line, guide.Step):
            ui.say(ui.guide_line(line))
        else:
            ui.say(ui.command(i18n.tr(line)) if line.lstrip().startswith("python ") else line)


def _cdrdao_toc(args, layout: str | None = None) -> None:
    """On Linux, a CD ISO gets a cdrdao toc beside it: the burner there that writes the layout the ISO was made for."""
    if sys.platform == "linux" and getattr(args, "media", "dvd") == "cd":
        from . import cd
        print(f"cdrdao toc: {os.path.abspath(cd.write_cdrdao_toc(args.output, layout))}")


def _image_ready(args, preview: str, design=None, files: str = "") -> None:
    """The advice for a finished picture ISO. One from a simulated run is told not to reach a disc at all.
    `files` says where the spec and preview went; it comes after the look at the disc, which is tall."""
    if design is not None and ui.term().interactive and design.dtype == bool:
        from . import imagecheck
        imagecheck.show(design, args)
    if files:
        print(files)
    if "geo-SIM-" not in args.geo:
        _cdrdao_toc(args)
    ui.iso_ready(args.output)       # after the disc, which is tall, or this scrolls away again
    simulated = None
    if (design is not None and design.dtype == bool and getattr(args, "media", "dvd") == "dvd"
            and ui.term().can_prompt()
            and ui.ask("Make a simulated photo of it too? A model, not a measurement; it takes about ten seconds.")):
        simulated = _simulated_photo(args, design)
    _next(guide.after_image(args.output, preview, args.geo, getattr(args, "picture", None),
                            getattr(args, "design", None), getattr(args, "media", "dvd"), simulated), args)
    if "geo-SIM-" not in args.geo:
        ui.burn_warning()


def _simulated_photo(args, design) -> str | None:
    """Twelve predicted views of the disc beside the picture, next to the ISO; None when the textures can't be modelled."""
    from . import simulate
    path = os.path.splitext(args.output)[0] + ".simulated.png"
    try:
        with ui.busy("Rendering the simulated photo..."):
            simulate.sheet(design, getattr(args, "picture", None), 420, args.dark, args.light,
                           simulate.CAMERA, simulate.FLASH).save(path)
    except ValueError as e:
        print(f"No simulated photo: {e}")
        return None
    return path


def _need_hardware_platform() -> None:
    if sys.platform not in ("win32", "linux"):
        sys.exit(guide.PORTS)


def _choose_drive(args) -> None:
    """At a terminal a missing --drive can be worked out."""
    if args.drive or sys.platform not in ("win32", "linux") or not ui.term().interactive:
        return
    drives = guide.optical_drives()
    if len(drives) == 1:
        args.drive = drives[0]
        ui.say(f"Using the only optical drive, {args.drive}")
    elif not drives:
        sys.exit("no optical drive found; to try the flow without one, add --sim cav")
    elif ui.term().can_prompt():
        print("Optical drives: " + "  ".join(drives))
        while args.drive not in drives:
            try:
                answer = input(i18n.tr(f"Which drive? [{drives[0]}] ")).strip()
            except EOFError:
                sys.exit("no drive chosen")
            answer = answer or drives[0]
            if sys.platform == "win32":
                answer = answer.upper()
                args.drive = answer if answer.endswith(":") else answer + ":"
            else:
                args.drive = next((d for d in drives if os.path.basename(d) == answer), answer)


def _open(args):
    if args.sim:
        from .sim import SimDrive
        mode, _, variant = args.sim.partition("-")
        media = getattr(args, "media", "dvd")
        sectors = getattr(args, "sectors", 1)
        window = getattr(args, "sim_read_ahead_sectors", 24) if variant == "readahead" else None
        return SimDrive(mode=mode, fua_honoured=variant in ("", "audio", "readahead"), flush_honoured=variant == "flush",
                        seed=args.seed, media=media, cd_audio=variant == "audio",
                        cd_read_offset_bytes=getattr(args, "read_offset_bytes", 0.0),
                        block=32 if media == "bd" and sectors == 32 else None, read_ahead_sectors=window)
    _need_hardware_platform()
    transport = getattr(args, "transport", "auto")
    if sys.platform == "linux" and transport != "auto":
        sys.exit("--transport spti|imapi is Windows-only; on Linux use --transport auto (SG_IO)")
    _choose_drive(args)
    if not args.drive:
        example = "/dev/sr0" if sys.platform == "linux" else "E:"
        sys.exit(f"give --drive {example} (see `python -m discprobe list`) or --sim cav|clv|cav-nofua")
    if sys.platform == "linux":
        from .device import Device
        try:
            return Device(args.drive)
        except OSError as e:
            sys.exit(f"{_reason(e)}. Optical drives here: {' '.join(guide.optical_drives()) or 'none'}")
    if transport != "imapi":
        from .spti import SptiDevice
        try:
            return SptiDevice(args.drive)
        except ValueError as e:
            sys.exit(f"{e} (see `python -m discprobe list`)")
        except OSError as e:
            # SPTI often needs an elevated process; IMAPI2 reaches the same drive without it.
            if transport == "spti" or e.errno != 5:
                sys.exit(f"{_reason(e)}. Optical drives here: {' '.join(guide.optical_drives()) or 'none'}")
            print("note: SPTI was refused (not elevated); using the IMAPI2 transport instead")
    from .imapi import ImapiDevice
    return ImapiDevice(args.drive)


def _locked_read(action, *, offline=None):
    def decorate(func):
        @wraps(func)
        def run(args, **kwargs):
            if getattr(args, "sim", None) or (offline and getattr(args, offline, None)):
                return func(args, **kwargs)
            _choose_drive(args)
            if not args.drive:
                return func(args, **kwargs)  # retain the existing missing-drive diagnostic
            with drive_operation(args.drive, action):
                return func(args, **kwargs)
        return run
    return decorate


def _check_disc(dev, args) -> None:
    """At a terminal, catch an empty tray or the wrong media settings before minutes of measuring."""
    if not ui.term().interactive:
        return
    from .scsi import execute_probe
    ready = execute_probe(dev, mmc.test_unit_ready())
    reason = mmc.not_ready(ready.sense)
    if reason:
        sys.exit(reason)
    cfg = execute_probe(dev, mmc.get_configuration(), 4096)
    family = mmc.media_family(mmc.parse_configuration(cfg.data).get("current_profile") if cfg.ok else None)
    if family == "cd" and args.media == "dvd":
        if ui.ask("This is a CD, but the command has DVD settings. Add --media cd?"):
            dev.close() if hasattr(dev, "close") else None
            raise _Rerun(["--media", "cd"])
    if family == "bd" and getattr(args, "media", "dvd") != "bd" and args.func in (cmd_geo, cmd_timing):
        if ui.ask("This is a Blu-ray disc, which the drive reads at a constant linear speed. Add --media bd?"):
            dev.close() if hasattr(dev, "close") else None
            raise _Rerun(["--media", "bd"])


def _blu_ray_speed(dev, args) -> None:
    """--media has no BD, so a multiple was worked out for DVD. Only the disc can tell."""
    multiple = getattr(args.speed, "multiple", None)
    if multiple is None or args.sim:
        return
    from .scsi import execute_probe
    cfg = execute_probe(dev, mmc.get_configuration(), 4096)
    if cfg.ok and mmc.media_family(mmc.parse_configuration(cfg.data).get("current_profile")) == "bd":
        args.speed = round(multiple * mmc.BD_1X_KBPS)
        print(f"This is a Blu-ray disc, so {multiple:g}x is {args.speed} kB/s")


def _measurement_setup(dev, args, kind):
    """Keep preflight timeouts as a run even before the instrument is constructed."""
    out = _outdir(args, kind, dev)
    try:
        _check_disc(dev, args)
        _blu_ray_speed(dev, args)
    except (OSError, RuntimeError, SystemExit) as exc:
        try:
            dev.close() if hasattr(dev, 'close') else None
        except OSError:
            pass
        from .diagnostics import save_failure
        save_failure(out, str(exc), args)
        sys.exit(str(exc))
    return out


def _measuring(dev, args):
    """What the probe reads through: at a terminal, a wrapper that also draws the progress line."""
    if not ui.term().interactive and not ui.events_enabled():
        return dev
    limit = f" It gives up after {args.max_minutes:g} minutes." if getattr(args, "max_minutes", 0) else ""
    ui.say(f"Measuring on {getattr(dev, 'name', 'the drive')}. Ctrl+C stops and keeps what was measured.{limit}", "dim")
    return ui.ProgressDevice(dev)


def _identity(args, dev) -> dict | None:
    """Which drive and disc this is, for the results list. Before any timing; a simulated run has none."""
    if getattr(args, "sim", None):
        return None
    try:
        identity = info.identify(dev, getattr(args, "media", None))
        for error in identity.get('probe_errors', []):
            print(error, file=sys.stderr, flush=True)
    except Exception:       # a label, never worth stopping a measurement
        return None
    from .measurement_jobs import identify
    try:
        identify(identity)
    except OSError:
        pass  # The path remains protected even if its display identity could not be saved.
    return identity


def _geo_clv(args):
    """`geo --media bd`: the drive holds the linear speed, so fit spindle periods against LBA.

    The angle ladder needs the *angular* rate held constant, which no BD drive offers: MMC has no
    command that sets a read speed for Blu-ray, and the drive picks CLV for BD-R/BD-RE and CAV for
    a pressed BD-ROM. Under CLV a turn takes T = 2*pi*r/v, and r^2 grows linearly with the sector,
    so T^2 is a straight line in LBA and carries (r0, pitch) up to one anchor.
    """
    from . import geo_speed
    from .clv import DEFAULT_ZONES, ClvLadder, ConstantAngularVelocity, write_outputs
    if args.media == "cd":
        if args.linear_mm_s is None and not getattr(args, "cd_clv_pitch_explicit", False):
            sys.exit("CD CLV needs an independently known --linear-mm-s or an explicit --pitch-um anchor; --speed is only a request.")
        if args.linear_mm_s is not None and getattr(args, "cd_clv_pitch_explicit", False):
            sys.exit("Choose one CD CLV anchor: --linear-mm-s or --pitch-um.")
        anchor = args.linear_mm_s if args.linear_mm_s is not None else args.pitch_um
        if not math.isfinite(anchor) or anchor <= 0:
            sys.exit("The CD CLV anchor must be finite and positive.")
        print(i18n.tr(guide.CD_CLV_LIMIT))
        if args.bd_zones is not None and args.bd_zones < 5:
            sys.exit("CD CLV needs at least five zones (--clv-zones).")
    if args.sectors != 1:
        sys.exit("--sectors 1 only: a CLV fit uses the time to turn once, which one sector gives")
    if not args.sim:
        _need_hardware_platform()
        from .device import raise_priority
        raise_priority()
    dev = _open(args)
    out = _measurement_setup(dev, args, 'geo')

    reader = _measuring(dev, args)
    zones = DEFAULT_ZONES
    if args.bd_zones:
        if args.bd_zones < 3:
            sys.exit("--bd-zones needs at least 3: a straight line through two points has nothing left to check")
        zones = tuple(0.05 + 0.90 * i / (args.bd_zones - 1) for i in range(args.bd_zones))
    ladder = ClvLadder(reader, media=args.media, reps=args.reps, zones=zones,
                       speed_kbs=None if args.sim else args.speed,
                       pitch_um=None if args.linear_mm_s else args.pitch_um,
                       v_m_s=None if not args.linear_mm_s else args.linear_mm_s / 1000.0,
                       r0_mm=args.r0_mm, host_delay_ms=args.host_delay_ms,
                       fit_offset=args.fit_offset)
    ladder.tp.summary["identity"] = _identity(args, dev)
    ladder.tp.summary["args"] = {k: v for k, v in vars(args).items() if k != "func"}
    if args.sim:
        ladder.tp.summary["simulated"] = True
    speed_check = ladder.tp.summary["speed_check"] = geo_speed.check_probe(ladder.tp, args.media)
    geo_speed.print_notice(speed_check)
    progress, log = None, print
    if reader is not dev:
        def status():
            period = (ladder.summary or {}).get("period") or {}
            done = len(period.get("zones") or [])
            if not period:
                stage = "cache test" if "cache" not in ladder.summary else "waiting for a steady spindle"
                return None, stage, None
            return done / max(len(ladder.zones), 1), f"zone {done}/{len(ladder.zones)}", None
        status.location = lambda: ({"lba": reader.event_lba} if hasattr(reader, "event_lba") else {})
        progress = reader.progress = ui.Progress(status, keys=ui.open_keys(), pulse=reader.read_times,
                                                 wait_s=GEO_WAIT_S)
        log = ladder.log = ladder.tp.log = progress.log
    # The folder also covers failures before the first CLV fit.
    stopped, res, hand_off = None, None, None
    try:
        res = ladder.run()
    except ConstantAngularVelocity as e:
        # Not a failure: this disc wants the other instrument. The probe is all this run did.
        if args.media == "cd":
            stopped = str(e)
            log(f"stopped: {e}")
        else:
            hand_off = e
    except (RuntimeError, ValueError) as e:
        log(f"stopped: {e}")
        stopped = str(e)
    finally:
        if progress:
            progress.close()
        dev.close() if hasattr(dev, "close") else None
        if (ladder.summary or {}).get("period") and hand_off is None:
            write_outputs(ladder, out, None if res else stopped or "interrupted")
        if hand_off is None and (not res or args.media == 'cd'):
            from .diagnostics import save_failure
            if not os.path.isfile(os.path.join(out, 'summary.json')):
                _write_json(os.path.join(out, 'summary.json'), dict(ladder.summary or {},
                            stopped=stopped or 'interrupted',
                            args={k: v for k, v in vars(args).items() if k != 'func'},
                            **geo_speed.annotations(ladder.tp, args.media, zones=[])))
            save_failure(out, (stopped or 'interrupted') if not res else guide.CD_CLV_LIMIT, args)
        if hand_off is None:
            geo_speed.print_notice(speed_check)
    if hand_off is not None:
        print(i18n.tr("This disc turns at a constant angular velocity, so its period carries no radius. "
                      "Measuring the spiral from sector addresses instead."))
        args.bd_angular = True
        args.sectors = 32 if getattr(args, "sectors", 1) == 1 else args.sectors
        return cmd_geo(args, speed_check=speed_check)
    if res:
        print()
        print(i18n.tr("r0 {a} mm, pitch {b} um, linear speed {c} m/s  (R^2 {d} over {e} zones, anchor: {f})")
              .format(a=f"{res['r0_mm']:.4f}", b=f"{res['pitch_um']:.4f}", c=f"{res['v_m_s']:.3f}",
                      d=f"{res['r2']:.6f}", e=res["zones_used"], f=i18n.tr(res["anchor"])))
        sigma = [i18n.tr("r0 {a} um").format(a=f"{res['sigma_r0_mm'] * 1000:.1f}")
                 if res.get("sigma_r0_mm") is not None else i18n.tr("r0 (anchor)"),
                 i18n.tr("pitch {a} um").format(a=f"{res['sigma_pitch_um']:.4f}")
                 if res.get("sigma_pitch_um") is not None else i18n.tr("pitch (anchor)")]
        if res.get("sigma_v_m_s") is not None:
            sigma.append(i18n.tr("speed {a} m/s").format(a=f"{res['sigma_v_m_s']:.3f}"))
        print(i18n.tr("1 sigma: {a}").format(a=("，" if i18n.active() == "zh" else ", ").join(sigma)))
        derived = (ladder.summary or {}).get("derived") or {}
        if derived.get("outer_radius_mm"):
            tail = i18n.tr(" (a full 25 GB layer: the standard puts its edge at 58.0 mm)") if derived.get("full_layer") else ""
            print(i18n.tr("the outermost sector lands at {a} mm{b}").format(a=f"{derived['outer_radius_mm']:.3f}", b=tail))
        brk = res.get("break_fit")
        if brk:
            print(i18n.tr("the periods do not lie on one line: two lines with a break at sector {a} leave {b}% less "
                          "residual. That is what a disc read in zones looks like, and the numbers above are the "
                          "single line through it, not a spiral measurement")
                  .format(a=f"{brk['break_lba']:,}", b=f"{brk['improvement'] * 100:.0f}"))
        extrapolated = res.get("r0_extrapolated_mm")
        if extrapolated and extrapolated > 0.5:
            print(i18n.tr("r0 sits {a} mm inside the innermost zone ({b} mm), so it comes from the line's curvature "
                          "rather than from a point measured there; the tolerance above is the fit's, not the model's")
                  .format(a=f"{extrapolated:.2f}", b=f"{res['r_first_mm']:.2f}"))
        if res.get("offset_ms") is not None:
            sig = res.get("sigma_offset_ms")
            fitted = res.get("offset_fitted_ms")
            if fitted is not None and not res.get("offset_ms"):
                print(i18n.tr("period offset: {a} us (1 sigma {b} us), which the data cannot tell from zero, "
                              "so the fit left it out and r0 is the plain answer")
                      .format(a=f"{fitted * 1000:+.1f}", b="?" if sig is None else f"{sig * 1000:.1f}"))
            else:
                print(i18n.tr("period offset {a} us (1 sigma {b} us): the fit already took it out of r0")
                      .format(a=f"{res['offset_ms'] * 1000:+.1f}",
                              b="?" if sig is None else f"{sig * 1000:.1f}")
                      if sig is not None else
                      i18n.tr("period offset {a} us: the fit already took it out of r0")
                      .format(a=f"{res['offset_ms'] * 1000:+.1f}"))
        dropped = res.get("zones_dropped_lbas") or []
        if dropped:
            shown = ", ".join(f"{int(x):,}" for x in dropped[:4])
            more = "" if len(dropped) <= 4 else f" and {len(dropped) - 4} more"
            print(i18n.tr("Left {a} zone(s) out of the fit: their period did not follow the line "
                          "(sector {b}{c}). A zone can lock to a harmonic of the spindle instead of the "
                          "spindle itself; zones.csv lists every zone, used or not")
                  .format(a=len(dropped), b=shown, c=more))
        print(i18n.tr("zones.csv, summary.json: {a}").format(a=os.path.abspath(out)))
        last = derived.get("last_lba")
        if last is not None and args.media == "bd" and not getattr(args, "sim", None):
            print(i18n.tr("For a DiscImageStudio preset: {a} disexport --geo {b} --sectors {c} --install")
                  .format(a=guide.PROG, b=out, c=f"{int(last) + 1}"))
        if res.get("v_m_s_anchor") is None:          # pitch was the anchor, so pitch is still nominal
            print(i18n.tr("Pass --linear-mm-s to trade that anchor for a pitch: without it the pitch is nominal "
                          "and only r0/v is measured."))
        if args.media == "cd":
            print(i18n.tr(guide.CD_CLV_LIMIT))
    else:
        print("Stopped before the fit; diagnostics were saved. Reuse this same disc for the next check.")
    if res is None:
        sys.exit(1)


def _geo_fit(args, media=None) -> dict:
    """Load --geo, which may be a summary.json, a geo result folder or `latest`."""
    try:
        if args.geo.lower() == "pick":
            from . import picker
            chosen = picker.choose(media)
            if chosen is None:
                sys.exit("Nothing chosen.")
            path = os.path.join(chosen.path, "summary.json")
            print(f"Using the geo result you chose: {guide.describe_chosen(path)}")
        else:
            path = guide.resolve_geo(args.geo, media, radius_range=getattr(args, '_radius_range', None))
    except ValueError as e:
        sys.exit(str(e))
    if args.geo.lower() == "latest":
        print(f"Using the latest geo result: {guide.describe_chosen(path)}")
        chosen = guide.latest_geo(media, radius_range=getattr(args, '_radius_range', None))
        if chosen is not None and not chosen.reliable(getattr(args, '_radius_range', None)):
            print("It was judged too noisy to rely on, and there is nothing better. To see them all: python -m discprobe results --pick")
        elif chosen is not None and guide.passed_over(chosen, media):
            print(f"Left out {guide.passed_over(chosen, media)} newer run(s) judged too noisy. To see them all: python -m discprobe results --pick")
    args.geo = path
    try:
        with open(path, encoding="utf-8") as f:
            document = json.load(f)
            fit = document["fit"]
        if document.get('format') == 'dp-starter-preset-v1':
            sys.exit('Use the original starter.json with checkdisc or image and its check-disc records.')
        if fit.get("model") == "clv" and fit.get("media") == "cd":
            sys.exit(i18n.tr(guide.CD_CLV_LIMIT))
        if fit.get("model") == "dis_import" and not fit.get("image_compatible"):
            sys.exit("This DIS preset cannot drive the DP image sampler; see source.issues in the preset.")
        if fit.get('model') == 'dis_import' and hasattr(args, 'correction'):
            from .presets import linked_correction
            linked = linked_correction(path, document)
            if not args.correction:
                args.correction = linked
        return fit
    except FileNotFoundError:
        latest = guide.latest_geo(media)
        _fail(f"no such geo result: {path}",
              [f"Your last measurement is {guide.describe_chosen(os.path.join(latest.path, 'summary.json'))}.",
               "Use it with --geo latest."] if latest else ["Run geo first, then use --geo latest."])
    except (ValueError, KeyError, TypeError):
        sys.exit(f"{path} is not the summary.json of a geo run (it has no geometry fit)")


def _refuse_audio_fit(fit: dict) -> None:
    """image and tiles write a data track. A fit of a CD-DA track counts from DiscImageStudio's origin, not that one's."""
    if fit.get("track") == "audio":
        _fail("This geo result measured an audio track burned by DiscImageStudio, which counts positions from a "
              "different origin than the data track written here, so the design would land in the wrong place.",
              ["For image or tiles, use a geo result from a burned data disc: python -m discprobe results --pick",
               "This result is for a DiscImageStudio preset: python -m discprobe disexport"])


def _outdir(args, kind: str, dev) -> str:
    from .measurement_jobs import allocating

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = getattr(dev, "name", "drive").replace(":", "")
    base = os.path.join(args.out, f"{kind}-{tag}-{stamp}")
    path = base
    suffix = 0
    with allocating() as register:
        while True:
            try:
                os.makedirs(path)
                break
            except FileExistsError:
                suffix += 1
                path = f"{base}_{suffix}"
        register(path)
    _Parser.last_out = path
    return path


def _write_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def cmd_list(args):
    _need_hardware_platform()
    from .device import list_optical_drives
    drives = list_optical_drives()
    print("\n".join(drives) if drives else "no optical drives found")
    _next(guide.after_list(drives))


def cmd_info(args):
    if getattr(args, "image", None):
        return cmd_whois(args)
    if not args.sim:
        _choose_drive(args)  # a person's drive selection is outside the I/O deadline
    print('Reading drive information (3s per command, 25s command budget)...', flush=True)
    try:
        operation = drive_operation(args.drive, "info") if not args.sim and args.drive else None
        dev = info.InfoDevice(opener=lambda: _open(args), operation=operation)
    except OSError as exc:
        out = _outdir(args, 'info', type('Unavailable', (), {'name': 'unavailable'})())
        from .diagnostics import save_failure
        save_failure(out, str(exc), args)
        sys.exit(str(exc))
    try:
        report = info.collect(dev)
        from . import discid
        try:
            report["disc_identity"] = discid.read_device(dev, detailed=True)
            identity = report['disc_identity']['record']
            if identity and getattr(args, "register", None):
                report["disc_identity"]["register"] = discid.match_register(identity, args.register)
        except (OSError, ValueError) as exc:
            report["disc_identity"] = dict(status="unavailable_or_invalid", error=str(exc), hash_verified=False)
    finally:
        try:
            dev.close()
        except OSError as exc:
            dev.errors.append(str(exc))
    if dev.answered == 0 and not dev.errors:
        dev.errors.append('The drive answered no info command. ' + info.NEXT_ACTION)
    out = _outdir(args, "info", dev)
    from .capacity import capacity_words
    report['capacity_words'] = capacity_words(report)
    cfg = (report.get('configuration') or {}).get('parsed') or {}
    di = (report.get('disc_information') or {}).get('parsed') or {}
    report.update(mmc.rewritable(cfg.get('current_profile'), di.get('erasable')))
    _write_json(os.path.join(out, "info.json"), report)
    for line in info.summarize(report):
        print(line)
    print('Rewritable: ' + json.dumps({k: report[k] for k in ('rewritable', 'rewritable_sources')}))
    print(json.dumps(report["disc_identity"], ensure_ascii=False, indent=2))
    print(f"\nFull dump: {os.path.abspath(out)}")
    if dev.errors:
        from .diagnostics import save_failure
        save_failure(out, '; '.join(dev.errors), args)
        sys.exit(1)
    _next(guide.after_info(args, report))


@_locked_read("whois", offline="image")
def cmd_whois(args):
    from . import discid
    if getattr(args, "image", None) and (args.drive or getattr(args, "sim", None)):
        sys.exit("Choose --image or --drive, not both")
    try:
        if getattr(args, "image", None):
            result = discid.read_image(args.image, detailed=True)
        else:
            dev = _open(args)
            try:
                result = discid.read_device(dev, detailed=True)
            finally:
                dev.close() if hasattr(dev, "close") else None
        record = result['record']
        if record and getattr(args, "register", None):
            result["register"] = discid.match_register(record, args.register)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps(dict(status="unavailable_or_invalid", reason="read_failed", hash_verified=False, error=str(exc)), ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result['reason'] != 'ok':
        sys.exit(1)


@_locked_read("disc")
def cmd_disc(args):
    """Which disc is in the drive, for the web page: a handful of read-only commands, nothing written to
    disk, one JSON line on stdout ({"tray", "drive", "disc"}). `info` is the full dump."""
    import json
    from . import webui_catalog
    dev = _open(args)
    try:
        report = info.quick(dev)
    finally:
        dev.close() if hasattr(dev, "close") else None
    tur = report.get("test_unit_ready", {})
    inq = (report.get("inquiry") or {}).get("parsed") or {}
    ready = "sense" not in tur and "error" not in tur
    # A nonzero TUR response carries both an error description and the tray's sense code.
    out = dict(tray=tray_state(tur.get("sense"), ready),
               drive=f"{inq.get('vendor', '')} {inq.get('product', '')}".strip() or None,
               disc=webui_catalog.disc_report(report) if ready else None)
    print(json.dumps(out, ensure_ascii=False))


def tray_state(sense, ok: bool) -> str:
    """What TEST UNIT READY says about the tray: ready, open, empty (closed, no disc), loading, changed."""
    if ok:
        return "ready"
    text = str(sense or "")
    if text.startswith("2/3A/"):
        return "open" if text[5:] == "02" else "empty"
    if text.startswith("6/28/"):
        return "changed"
    return "loading" if text.startswith("2/04/") else "unknown"


@_locked_read("swap")
def cmd_swap(args):
    """Wait, read-only, while a disc is taken out and another put in: TEST UNIT READY every half second until the
    drive has been without a disc (or reports a new one) and then has one ready. Nothing moves the tray."""
    import time
    from .scsi import DATA_NONE
    dev = _open(args)
    deadline = time.monotonic() + args.minutes * 60
    seen, out = None, False
    try:
        while time.monotonic() < deadline:
            res = dev.execute(mmc.test_unit_ready(), 0, DATA_NONE)
            state = tray_state(res.sense, res.ok)
            if state != seen:
                ui.event("tray", state=state)
                print({"ready": "Disc ready", "open": "Tray open", "empty": "Tray closed, no disc",
                       "loading": "Reading the disc...", "changed": "The drive reports a new disc",
                       "unknown": f"Not ready ({res.sense})"}[state], flush=True)
                seen = state
            if state in ("open", "empty", "changed"):
                out = True
            elif state == "ready" and (out or args.ready_now):
                return
            time.sleep(0.5)
    finally:
        dev.close() if hasattr(dev, "close") else None
    sys.exit(f"No disc change within {args.minutes:g} minutes")


@_locked_read("timing")
def cmd_timing(args):
    if not args.sim:
        _need_hardware_platform()
        from .device import raise_priority
        if not raise_priority():
            print("note: could not raise process priority")
    dev = _open(args)
    out = _measurement_setup(dev, args, 'timing')
    targets = [float(x) for x in args.targets.split(",")] if args.targets else timing.DEFAULT_TARGETS
    reader = _measuring(dev, args)
    probe = timing.TimingProbe(
        reader, read_method=args.read, reps=args.reps, period_reads=args.period_reads,
        targets=targets, ref_fraction=args.ref, speed_kbs=args.speed, pure_cav=args.cav,
        evict_sectors=args.evict_sectors, sectors=args.sectors, host_delay_ms=args.host_delay_ms, media=args.media,
        stop_if_not_cav=not args.force, time_limit_s=args.max_minutes * 60 if args.max_minutes else None)
    probe.summary["identity"] = _identity(args, dev)
    progress = None
    if reader is not dev:
        progress = reader.progress = ui.Progress(ui.timing_status(probe, reader), keys=ui.open_keys(), pulse=reader.read_times, wait_s=TIMING_WAIT_S)
        probe.log = progress.log
    stopped = None
    finished = False
    try:
        summary = probe.run()
        finished = True
    except (timing.NoReadableDisc, OSError) as e:
        stopped = str(e)
    finally:
        if progress:
            progress.close()
        dev.close() if hasattr(dev, "close") else None
        rows = probe.events_as_rows()
        if rows:
            with open(os.path.join(out, "events.csv"), "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
        summary = probe.summary
        if not finished:        # also for Ctrl+C or a drive that vanished, which pass through here
            summary["stopped"] = stopped or "interrupted"
        summary["device"] = getattr(dev, "name", None)
        summary["args"] = {k: v for k, v in vars(args).items()
                           if k != "func" and (k != "media" or v != "dvd")}
        _write_json(os.path.join(out, "summary.json"), summary)
        ui.result_event("timing", out, summary.get("stopped"))
        print(f"\nRaw events and summary: {os.path.abspath(out)}")
        rotation = ((summary.get('period') or {}).get('rotation') or {}).get('mode')
        if not finished or rotation not in (None, 'CAV'):
            from .diagnostics import save_failure
            save_failure(out, summary.get('stopped') or f'rotation is {rotation}, not CAV', args)
    if stopped:
        _next(guide.after_timing_stop(args, stopped))
        _fail(stopped)
    if progress:
        ui.say(f"Finished in {ui.clock(ui.time.monotonic() - progress.started)}", "dim")
    _next(guide.after_timing(args, summary), args)


def cmd_spokes(args):
    from .spokes import SpokeSpec, generate
    spec = SpokeSpec(radius_mm=args.radius_mm, size_px=args.size)
    spec_path = generate(args.output, spec)
    print(f"Pattern: {os.path.abspath(args.output)}\nSpec:    {os.path.abspath(spec_path)}")
    print(f"Make the image exactly fill the DiscImageStudio canvas (radius {args.radius_mm} mm), centred.")


def cmd_scan(args):
    from .scan import analyse
    from .spokes import SpokeSpec
    spec = SpokeSpec.load(args.spec)
    centre = tuple(float(v) for v in args.centre.split(",")) if args.centre else None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(args.out, f"scan-{os.path.splitext(os.path.basename(args.image))[0]}-{stamp}")
    try:
        analyse(args.image, spec, out, dpi=args.dpi, centre=centre, r_min=args.r_min, r_max=args.r_max)
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"\nphase.csv, summary.json and check images: {os.path.abspath(out)}")


def cmd_rings(args):
    from . import image_output
    from .rings import RingLayout, describe, verify_iso, write_iso
    if args.media == "cd":
        from .cdrings import RingLayout, verify_iso, write_iso
    photo_decision = None
    if getattr(args, "geo", None):
        from .photo import image_photo_l, shifted_u
        fit = _geo_fit(args, args.media)
        _require_fit_media(args, fit)
        _refuse_audio_fit(fit)
        photo_decision = image_photo_l(args.geo, args.output, media=args.media,
                                      disabled=getattr(args, "no_photo_l", False), suffix=".rings.json")
        u = shifted_u(fit, photo_decision)
        args.bit_nm = fit['bit_nm_assumed']
        args.r0_mm = u * args.bit_nm * 1e-6
        args.pitch_um = fit['v'] * args.bit_nm * 1e-3
        _say_photo_l(photo_decision)
    layout = RingLayout(textures=tuple(t.strip().upper() for t in args.textures.split(",")),
                        groups=args.groups, ring_width_mm=args.ring_width_mm, start_mm=args.start_mm,
                        r0_mm=args.r0_mm, pitch_um=args.pitch_um, bit_nm=args.bit_nm,
                        filler=args.filler.upper()).build()
    if photo_decision is not None:
        layout.photo_l = photo_decision
    for line in describe(layout):
        print(line)
    if args.describe:
        return
    try:
        print(f"\nWriting {os.path.abspath(args.output)}")
        with ui.writing(args.output, layout.total_sectors) as log:
            spec_path = write_iso(args.output, layout, log=log)
            with ui.busy("Checking what was written..."):
                problems = image_output.verify_generated(args.output, verify_iso, layout)
    except ValueError as e:
        sys.exit(str(e))
    print("Verified: sampled sectors in every ring record the intended byte" if not problems
          else "VERIFY FAILED:\n  " + "\n  ".join(problems[:10]))
    print(f"Layout: {os.path.abspath(spec_path)}  (needed by ringscan)")
    _cdrdao_toc(args)
    print("Burn it and note the speed.")
    for line in guide.burn_steps(args.output, args.media):
        print(line)
    print("The file system is an empty ISO 9660 placeholder.")
    if problems:
        sys.exit(1)
    ui.iso_ready(args.output)
    ui.burn_warning()


def cmd_ringscan(args):
    from .rings import RingLayout
    from .ringscan import analyse
    layout = RingLayout.load(args.layout)
    refs = args.refs or ("0D,AA" if layout.kind == "cd-texture-rings" else "A5,92")
    centre = tuple(float(v) for v in args.centre.split(",")) if args.centre else None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(args.out, f"ringscan-{stamp}")
    try:
        analyse(args.images, layout, out, dpi=args.dpi, centre=centre,
                refs=tuple(t.strip().upper() for t in refs.split(',')))
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"\nrings.csv, textures.csv, summary.json and unrolled views: {os.path.abspath(out)}")


def cmd_calib(args):
    from . import image_output
    from .calib import CalLayout, describe, refine_layout, verify_iso, write_iso
    common = dict(start_mm=args.start_mm, end_mm=args.end_mm, guard_mm=args.guard_mm)
    try:
        if args.refine_from:
            with open(args.refine_from, encoding="utf-8") as f:
                fit = json.load(f).get("fit")
            if not fit:
                sys.exit(f"{args.refine_from} has no geometry fit")
            layout = refine_layout(fit, groups=args.groups or 20, **common)
        else:
            layout = CalLayout(s_range=args.s_range, s_step=args.s_step, groups=args.groups or 3,
                               r0_mm=args.r0_mm, pitch_um=args.pitch_um, bit_nm=args.bit_nm, **common).build()
    except ValueError as e:
        sys.exit(str(e))
    for line in describe(layout):
        print(line)
    if args.describe:
        return
    print(f"\nWriting {os.path.abspath(args.output)} (about a minute)")
    try:
        with ui.writing(args.output, layout.total_sectors) as log:
            from . import discid
            spec_path = write_iso(args.output, layout, log=log, **discid.options(args))
            with ui.busy("Checking what was written..."):
                problems = image_output.verify_generated(args.output, verify_iso, layout)
    except ValueError as e:
        sys.exit(str(e))
    print("Verified: guards are pure, bands follow their patterns" if not problems
          else "VERIFY FAILED:\n  " + "\n  ".join(problems[:10]))
    print(f"Layout: {os.path.abspath(spec_path)}  (needed by calscan)")
    print("Burn it.")
    for line in guide.burn_steps(args.output):
        print(line)
    print("The file system is an empty ISO 9660 placeholder.")
    if problems:
        sys.exit(1)
    ui.iso_ready(args.output)
    ui.burn_warning()


def cmd_calscan(args):
    from .calib import CalLayout
    from .calscan import analyse
    layout = CalLayout.load(args.layout)
    centre = tuple(float(v) for v in args.centre.split(",")) if args.centre else None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(args.out, f"calscan-{os.path.splitext(os.path.basename(args.image))[0]}-{stamp}")
    try:
        analyse(args.image, layout, out, dpi=args.dpi, centre=centre)
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"\nbands.csv, phase.csv, summary.json and unrolled.png: {os.path.abspath(out)}")


@_locked_read("geo", offline="refit")
def cmd_geo(args, *, speed_check=None):
    if vars(args).pop('json_events', False):
        with ui.json_events():
            return cmd_geo(args, speed_check=speed_check)
    media = getattr(args, "media", "dvd")
    from . import geo_checkpoint, geo_speed, read_completion
    resume = None
    previous_events = b''
    if getattr(args, 'resume', None):
        from .geo import resume_source
        if getattr(args, 'refit', None) or getattr(args, 'cd_clv', False):
            sys.exit('--resume continues an angular measurement on the disc')
        try:
            resume = resume_source(args.resume, media)
            source_path = geo_checkpoint.source_path(args.resume)
            checkpoint = resume[0].get('checkpoint')
            if checkpoint:
                previous_events = geo_checkpoint.read_events(source_path.parent, checkpoint)
        except (OSError, ValueError, KeyError) as e:
            sys.exit(str(e))
        source = resume[0]
        saved_args = source.get('args') or {}
        if source.get('simulated') and saved_args.get('sim'):
            args.sim = args.sim or saved_args['sim']
            args.seed = saved_args.get('seed', args.seed)
        for key in ('speed', 'reps', 'sectors', 'host_delay_ms', 'r0_mm', 'pitch_um', 'bit_nm',
                    'read_offset_bytes', 'ranges', 'rings_layout', 'texture', 'margin_sectors',
                    'no_auto_correction', 'chi2_abort'):
            if key in saved_args:
                setattr(args, key, saved_args[key])
        calibration = guide._load(str(read_completion.summary_path(args.resume).with_name('calibration.json')))
        if not checkpoint and isinstance(calibration, dict) and calibration.get('avoid_mm'):
            # These ranges came from calibrate's temporary exclusions. A
            # continuation rechecks random data before accepting new rungs.
            args.ranges = None
            source['refresh_excluded_ranges'] = True
        args.ref_lba = int(source['fit']['reference_lba'])
        if media == 'dvd':
            args.completion_sectors = source['fit'].get('completion_sectors', 0)
    if getattr(args, 'refit', None):
        try:
            source = geo_checkpoint.source_path(args.refit)
            saved = json.loads(source.read_text(encoding='utf-8'))
            if not saved.get('fit'):
                raise ValueError('the measurement stopped before a geometry fit was available')
            saved_media = saved['fit'].get('media', 'dvd')
            value, origin = read_completion.resolve(saved.get('identity'), args.completion_sectors, saved_media)
            if saved_media == 'dvd' and args.completion_sectors is None and origin is None:
                value = saved['fit'].get('completion_sectors', 0)
                origin = dict(origin='stored')
            output = args.out if args.out != 'results' else os.path.join(
                args.out, source.parent.name + f'-completion-{value}')
            fit, method = read_completion.save_reapplied(source, value, output, source=origin)
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        if saved_media == 'dvd':
            print(read_completion.notice(value, origin))
        result = "Completion offset applied" if saved_media == 'dvd' else "Geometry refit"
        print(f"{result}: {method}; u={fit['u']:.8f}, v={fit['v']:.10f}; {output}")
        return
    if media != 'dvd' and getattr(args, 'completion_sectors', None) is not None:
        sys.exit('--completion-sectors is for DVD')
    if getattr(args, "cd_clv", False):
        if media != "cd":
            sys.exit("--cd-clv requires --media cd")
        return _geo_clv(args)
    if media == "bd" and not getattr(args, "bd_angular", False):
        return _geo_clv(args)
    from .geo import Ladder, write_outputs
    allowed = (1,) if media == "cd" else (1, 16, 32) if media == "bd" else (1, 16)
    if args.sectors not in allowed:
        sys.exit(f"--sectors {args.sectors}: geo reads 1 sector, on a DVD 16 for one whole ECC block, "
                 "on a Blu-ray 32 for one recording unit")
    ranges = None
    if args.ranges:
        try:
            ranges = [tuple(int(x) for x in part.split("-")) for part in args.ranges.split(",")]
        except ValueError:
            ranges = [()]
        if any(len(r) != 2 or r[0] >= r[1] for r in ranges):
            sys.exit(f"--ranges {args.ranges}: give LBA ranges as start-end, for example 70000-1900000 "
                     "or 2000-90000,120000-356000")
    elif args.rings_layout:
        from .rings import RingLayout
        lay = RingLayout.load(args.rings_layout)
        m = args.margin_sectors
        ranges = [(r["lba_start"] + m, r["lba_end"] - m) for r in lay.rings
                  if r["texture"].upper() == args.texture.upper()]
    if not args.sim:
        _need_hardware_platform()
        from .device import raise_priority
        raise_priority()
    dev = _open(args)
    out = _measurement_setup(dev, args, 'geo')
    reader = _measuring(dev, args)
    ladder = Ladder(reader, ranges=ranges, r0_mm=args.r0_mm, pitch_um=args.pitch_um, bit_nm=args.bit_nm,
                    reps=args.reps, max_targets=args.max_targets, ref_lba=args.ref_lba,
                    speed_kbs=None if args.sim else args.speed, host_delay_ms=args.host_delay_ms, media=args.media,
                    chi2_abort=args.chi2_abort, sectors=args.sectors,
                    read_offset_bytes=args.read_offset_bytes, auto_correct=not getattr(args, 'no_auto_correction', False),
                    resume=resume)
    ladder.tp.summary["identity"] = _identity(args, dev)
    try:
        value, origin = read_completion.resolve(ladder.tp.summary['identity'],
                                                 getattr(args, 'completion_sectors', None), media)
    except ValueError as e:
        dev.close() if hasattr(dev, 'close') else None
        sys.exit(str(e))
    ladder.completion_sectors, ladder.completion_source = value, origin
    if media == 'dvd':
        print(read_completion.notice(value, origin))
    ladder.tp.summary["args"] = {k: v for k, v in vars(args).items() if k != "func" and (k != 'resume' or v)}
    if args.sim:
        ladder.tp.summary["simulated"] = True
    if speed_check is None:
        speed_check = geo_speed.check_probe(ladder.tp, media)
        geo_speed.print_notice(speed_check)
    ladder.tp.summary["speed_check"] = speed_check
    progress, log = None, print
    if reader is not dev:
        progress = reader.progress = ui.Progress(ui.geo_status(ladder, reader), keys=ui.open_keys(), pulse=reader.read_times, wait_s=GEO_WAIT_S)
        log = ladder.log = progress.log
    stopped = None
    res = None
    ladder.checkpoint = geo_checkpoint.Checkpoint(out, previous_events)
    try:
        ladder.checkpoint.save(ladder)
        res = ladder.run()
    except (RuntimeError, OSError) as e:
        log(f"stopped: {e}")
        stopped = str(e)
    finally:
        if progress:
            progress.close()
        dev.close() if hasattr(dev, "close") else None
        if ladder.targets and ladder.cov is not None:
            write_outputs(ladder, out, None if res else stopped or "interrupted")   # also for Ctrl+C or a drive that vanished
        elif not ladder.targets:
            summary = dict(ladder.tp.summary, stopped=stopped or 'interrupted')
            period = getattr(ladder, 'T', None)
            summary.update(geo_speed.annotations(ladder.tp, media, period_ms=period * 1e3 if period else None))
            ladder.checkpoint.write_events(ladder.tp)
            geo_checkpoint.write_json(Path(out) / 'summary.json', summary)
            ladder.checkpoint.finish()
        if not res or res.get('completion_status') != 'target_reached':
            from .diagnostics import save_failure
            save_failure(out, stopped or (res or {}).get('completion_status', 'interrupted'), args)
        geo_speed.print_notice(speed_check)
    at_terminal = ui.term().interactive
    detail = (lambda text: ui.say(text, "dim")) if at_terminal else print    # at a terminal the plain summary comes first
    if res:
        print()
        if at_terminal:
            ui.say(guide.geo_summary(res, len(ladder.targets)))
        detail(f"u = r0/b = {res['u']:.3f}, v = p/b = {res['v']:.7f}  (chi2/dof {res['chi2_per_dof']:.2f}, "
               f"residual rms {res['residual_rms_deg']:.3f} deg)")
        detail(f"With bit length {res['bit_nm_assumed']} nm: r0 {res['r0_mm_at_bit']:.5f} mm, "
               f"pitch {res['pitch_um_at_bit']:.6f} um")
        detail(f"Angle uncertainty across the measured span {res['measured_span_mm'][0]}-"
               f"{res['measured_span_mm'][1]} mm: {res['angle_sigma_measured_span_deg']:.3f} deg (1 sigma); "
               f"across {'25' if args.media == 'cd' else '24'}-58 mm: {res.get('angle_sigma_deg', float('nan')):.2f} deg")
        coverage = res['coverage']
        detail(f"Measured intervals (mm): {coverage['measured_intervals_mm']}. Largest unsampled gap: "
               f"{coverage['largest_unsampled_gap_mm']:.3f} mm. Model bias between samples is not bounded.")
        detail(f"Geometry measurement took {res['elapsed_s']:.1f} s; status: {res['completion_status']}.")
    if res and res["chi2_per_dof"] > 2 and not at_terminal and not res.get('correction_file'):
        print(f"The constant-pitch fit leaves more than noise. See whether a varying pitch fits better: "
              f"python tools/geo_polyfit.py {out}")
    if ladder.targets and ladder.cov is not None:
        print(f"targets.csv, summary.json, events.csv: {os.path.abspath(out)}")
        if not res:
            print("It stopped early, so `--geo latest` won't use these. Don't burn from them.")
    elif ladder.targets:
        print(f"targets.csv, partial.json, events.csv: {os.path.abspath(out)}")
    elif stopped not in mmc.NOT_READY:
        print("Stopped before the first fit; summary and command events were saved. Check timing on this same disc.")
    if progress and res:
        ui.say(f"Finished in {ui.clock(ui.time.monotonic() - progress.started)}", "dim")
    if res:
        if media == 'dvd' and not args.sim:
            from .starter import record_drive_identity
            record_drive_identity(out, ladder.tp.summary.get('identity'), args.drive)
        _next(guide.after_geo(args, res, out), args)
    else:
        unreadable = [] if ladder.auto_ranges else sorted({e.lba for e in ladder.tp.events if e.sense.startswith("3/")})
        _next(guide.after_geo_stop(args, stopped or "", unreadable))
    if res is None:     # scripts must not take a run that stopped for one that finished
        sys.exit(1)


def _require_validated_correction(args, fit) -> None:
    if fit.get('completion_status') == 'correction_unvalidated' and not getattr(args, 'allow_unvalidated_correction', False):
        raise ValueError('此测量的角度修正未通过独立检查。请选用已验证的测量，或明确加上 '
                         '--allow-unvalidated-correction。 / The angle correction failed independent '
                         'validation. Choose a validated measurement or explicitly pass --allow-unvalidated-correction.')


def _warn_other_run(args, fit) -> None:
    """A correction left over from an earlier run still loads and still gives a tidy result, so nothing else would show it."""
    from . import imagedisc
    _require_validated_correction(args, fit)
    if not args.correction and fit.get('correction_file'):
        name = fit['correction_file']
        if os.path.basename(name) != name:
            sys.exit('invalid automatic correction filename')
        args.correction = os.path.join(os.path.dirname(args.geo), name)
        if not os.path.isfile(args.correction):
            sys.exit('automatic angle correction is missing; restore correction.json for this geo run')
        print(f'Using the automatic angle correction: {args.correction}')
    if not args.correction:
        return
    try:
        run = imagedisc.correction_other_run(args.correction, fit["u"], fit["v"], args.geo)
    except (OSError, ValueError, KeyError):     # the step that needs the file says what is wrong with it
        return
    if run and not imagedisc.correction_from_timing(args.correction):
        print(f"Warning: {os.path.basename(args.correction)} was measured on a grid burned with another geo run "
              f"({run}), so it does not fit this one. Use that run, or burn and scan a grid made with this one.")
    elif run:
        print(f"Warning: {os.path.basename(args.correction)} was made from another geo run ({run}), so it does not fit this one. Make it again:")
        print(f"  python tools/geo_polyfit.py {os.path.dirname(args.geo) or '.'} --write-correction {args.correction} --order quadratic")
    elif imagedisc.correction_unchecked(args.correction):
        print(f"Note: {os.path.basename(args.correction)} does not record a geo run that can be read, so it could not be "
              "checked against this one. It only fits the geometry its scanned grid was burned with.")


def cmd_edit(args):
    from . import editor, imagecheck
    try:
        project, output = editor.start(args.file, args.output)
        saved = editor.run(project, output, imagecheck._inner_mm(args), args.r_max)
    except ValueError as e:
        sys.exit(str(e))
    if not saved:
        print("Nothing saved.")
        return
    print(f"Saved: {os.path.abspath(output)}")
    _next(guide.after_edit(output, args.media))


def cmd_simulate(args):
    from . import imagedisc, simulate
    if args.random_label_image:
        if not args.output or args.sheet:
            sys.exit("--random-label-image needs --output and does not support --sheet")
        try:
            simulate.random_label(args.random_label_image, args.size, args.actual_geo,
                                  args.camera, args.flash, rotate=args.rotate).save(args.output)
        except (OSError, ValueError, KeyError) as e:
            sys.exit(f"simulate: {e}")
        print(i18n.tr("Prediction from a model, not a photo; real contrast and brightness may differ."))
        return
    if args.actual_geo:
        sys.exit("--actual-geo needs --random-label-image")
    try:
        if args.work:
            from .editor_preview import Renderer
            from pathlib import Path
            if not args.output or args.sheet:
                raise ValueError("work simulation requires --output; use --rotate for another view")
            document=json.loads(Path(args.work).read_text(encoding="utf-8-sig"))
            pose = dict(camera=args.camera,flash=args.flash,rotate=args.rotate)
            if any('colour' in a for a in document.get('assignments', [])):
                pose = {k:v for k,v in pose.items() if k=='rotate' or v != getattr(simulate,k.upper())}
            data,_=Renderer(args.table, ladder_model=getattr(args, "ladder_model", None)).render(
                dict(document=document,size=args.size,pose=pose))
            Path(args.output).write_bytes(data)
            print(i18n.tr("Prediction from a model, not a photo; real contrast and brightness may differ."))
            return
        if args.design:
            from . import design as project_file
            design = project_file.render(project_file.load(args.design))
        elif args.design_npy:
            design = simulate.load_design(args.design_npy)
        else:
            design = imagedisc.picture_design(args.picture, args.diameter_mm)
        if not args.output and not args.sheet:
            raise ValueError("give --output or --sheet")
        from . import simulate_a3, texlib
        extended = args.light != 'bands' and (texlib.library() is not None or len(args.dark) != 2 or len(args.light) != 2)
        if extended:
            import numpy as np
            mats=[dict(id='light',spec=args.light),dict(id='dark',spec=args.dark)]
            labels=np.asarray(design,dtype=np.uint8)
            if args.output:
                simulate_a3.render(labels,args.size,materials=mats,camera=args.camera,flash=args.flash,rotate=args.rotate).save(args.output)
            if args.sheet:
                simulate.sheet(design,args.picture,args.size,args.dark,args.light,args.camera,args.flash,materials=mats).save(args.sheet)
            print(i18n.tr('Prediction from a model, not a photo; real contrast and brightness may differ.'))
            return
        if args.output:
            simulate.render(design, args.size, args.dark, args.light, args.camera, args.flash, args.rotate).save(args.output)
        if args.sheet:
            simulate.sheet(design, args.picture, args.size, args.dark, args.light, args.camera, args.flash).save(args.sheet)
    except (ValueError, TypeError) as e:
        sys.exit(f"simulate: {e}")
    print(i18n.tr("Prediction from a model, not a photo; real contrast and brightness may differ."))


def _require_fit_media(args, fit, tiles: bool = False) -> None:
    """A picture is placed and encoded for one medium: a CD fit run through the DVD writer (a missing
    --media cd) still builds an ISO that verifies against its own wrong model (the 6pro audit of 1f7f92e)."""
    measured = "bd" if (fit.get("model") == "clv" or fit.get("media") == "bd") else fit.get("media") or "dvd"
    wanted = getattr(args, "media", None) or "dvd"
    if measured == wanted:
        return
    if measured == "cd":
        sys.exit("This geometry was measured on a CD; add --media cd to make a CD tile target." if tiles else
                 "This geometry was measured on a CD; add --media cd to make a CD picture.")
    names = {"dvd": "DVD", "bd": "Blu-ray"}
    sys.exit(f"This geometry was measured on a {names.get(measured, measured)}, but a "
             f"{'CD' if wanted == 'cd' else 'DVD'} {'tile target' if tiles else 'picture'} needs one measured on that disc.")


def cmd_compose(args):
    from .editor_ops import compose_file, has_ladder
    try:
        doc = compose_file(args.work, args.out, table_path=args.table,
                           ladder_model=getattr(args, "ladder_model", None))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(str(exc))
    print(f"{args.out}: uint8 material labels; {len(doc['materials'])} textures")
    print(f"Texture order: {os.path.splitext(args.out)[0]}.textures.json")
    if has_ladder(doc):
        ladder_path = os.path.splitext(args.out)[0] + ".ladder.npz"
        if os.path.isfile(ladder_path):
            print(f"Ladder field: {ladder_path}")


def cmd_colour_design(args):
    from pathlib import Path
    from . import editor_colour, editor_preview, texlib
    from .colour_input import CONVERTED, FALLBACK
    from .i18n import tr

    def report_icc(notice):
        message = FALLBACK if notice.get('fallback') else CONVERTED.format(**notice)
        print(tr(message), file=sys.stderr)

    try:
        doc = editor_colour.design(args.image, args.phone, args.height, args.materials, args.dither, args.fit,
                                   args.flash_mm, args.table, mapping=args.mapping, report_icc=report_icc)
        if not args.no_arrow:
            skipped = editor_colour.add_direction_arrow(doc)
            if skipped:
                print(tr(skipped), file=sys.stderr)
        if args.preview:
            png, _ = editor_preview.Renderer(args.table).render(dict(document=doc, size=600))
            output = texlib.safe(args.preview)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(png)
        output = texlib.safe(args.out)
        output.parent.mkdir(parents=True, exist_ok=True)
        _write_json(str(output), doc)
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    print(f'{Path(args.out)}: DVD colour work; {len(doc["assignments"][0]["colour"]["materials"])} candidate textures')


def cmd_checkdisc(args):
    from .checkdisc import command
    command(args)


def cmd_image(args, *, show_next=True):
    # Resolve the library link before doing image work; completion is recorded only after verification.
    from .works_link import check_work, image_completed
    check_work(args)
    ladder_field = getattr(args, "ladder_field", None)
    ladder_model = getattr(args, "ladder_model", None)
    if ladder_field is None and getattr(args, "design_npy", None):
        from pathlib import Path
        manifest_path = Path(args.design_npy).with_suffix(".textures.json")
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if manifest.get("ladder_file"):
                ladder_field = str(Path(args.design_npy).parent / manifest["ladder_file"])
    if (ladder_field or ladder_model) and args.media != "dvd":
        sys.exit("spatial-ladder colour is only supported on DVD")
    from . import burn_gate, image_output, imagecheck, imagedisc
    from . import starter
    trial = starter.is_record(args.geo)
    trial_document = None
    if trial:
        try:
            trial_document, trial_sha = starter.read(args.geo)
        except (ValueError, OSError, AttributeError) as error:
            sys.exit(f'{starter.REFUSAL} ({error})')
        if (args.media != 'dvd' or args.correction or args.start_lba or args.random_below_mm
                or getattr(args, 'no_photo_l', False)):
            sys.exit(starter.REFUSAL)
    if getattr(args, 'files', None) and (args.media != 'dvd' or args.start_lba or args.random_below_mm):
        sys.exit('随盘文件只支持完整单层 DVD，不支持 CD、BD、追加或随机内圈')
    writer = imagedisc
    if args.media == "cd":
        from . import cdimage as writer
    # Explicit files (including an audio-track fit) can be rejected before loading
    # a design. Resolve `latest` after the drawing span is known, so a partial run
    # can still be selected for a small picture inside its measured interval.
    fit = None
    if args.geo.lower() != 'latest':
        fit = trial_document['fit'] if trial else _geo_fit(args, args.media)
        _require_fit_media(args, fit)
        _refuse_audio_fit(fit)
        _require_validated_correction(args, fit)
    if args.design and (args.design_npy or args.picture):
        sys.exit("--design replaces --picture and --design-npy: give one of them")
    if args.design_npy:
        import numpy as np
        design = np.load(args.design_npy)
        try:
            imagedisc.check_cells(design, args.cell_um)
        except ValueError as e:
            sys.exit(str(e))
        if args.textures:
            design = design.astype(np.uint8)
        elif design.dtype != bool:
            sys.exit("a label design (not boolean) needs --textures, one per label")
        kind = f"design {os.path.basename(args.design_npy)}"
    elif args.picture or args.design:
        if args.design:
            from . import design as project_file
            try:
                design = project_file.render(project_file.load(args.design), size=imagedisc.CELL_SIDES[args.cell_um or 20])
            except ValueError as e:
                sys.exit(str(e))
        else:
            design = imagedisc.picture_design(args.picture, args.diameter_mm, cell=(args.cell_um or 20) / 1000)
        if args.media == "cd":      # the file system sits here, and write_iso refuses a drawing on top of it
            kept = imagedisc.clear_inside(design, 26.0)
            if (kept != design).any():
                ui.say("The middle of a CD holds its file system, so the picture is left out inside 26 mm radius.", "dim")
            design = kept
        kind = f"design {os.path.basename(args.design)}" if args.design else f"picture {os.path.basename(args.picture)}"
    else:
        inner, outer = imagecheck._inner_mm(args), args.r_max
        if trial:
            cell_mm = (args.cell_um or 20) / 1000
            inner = starter.CHECK_RANGE[0] + cell_mm
            outer = min(outer, starter.CHECK_RANGE[1] - cell_mm)
        design = imagedisc.grid_design(r_min=inner, r_max=outer, line=args.line_mm,
                                      size=imagedisc.CELL_SIDES[args.cell_um or 20])
        kind = f"grid, {args.line_mm} mm lines"
    args._radius_range = imagedisc.drawing_span(design)
    fit = fit or _geo_fit(args, args.media)
    _require_fit_media(args, fit)
    _refuse_audio_fit(fit)
    _warn_other_run(args, fit)
    u, v, bit = fit['u'], fit['v'], fit['bit_nm_assumed']
    from .photo import image_photo_l, shifted_u
    photo_decision = image_photo_l(args.geo, args.output, media=args.media,
                                  disabled=getattr(args, "no_photo_l", False),
                                  device_id=getattr(args, "reading_drive", None))
    if trial and (not photo_decision['written'] or photo_decision['provenance']['starter_sha256'] != trial_sha):
        sys.exit(f"{starter.REFUSAL} ({photo_decision.get('reason', 'starter_changed')})")
    if args.along_track_frames:
        from .cd import FRAME_BITS
        if args.media != 'cd':
            sys.exit('--along-track-frames is for CD')
        u = math.sqrt(u * u - v * args.along_track_frames * FRAME_BITS / math.pi)
        photo_decision = dict(written=False, reason="manual_along_track_frames")
    else:
        u = shifted_u(fit, photo_decision)
    _say_photo_l(photo_decision)
    total = writer.sectors_to_radius(u, v, bit, args.r_max + 0.6)
    if fit.get('model') == 'dis_import' and fit.get('capacity_sectors'):
        total = min(total, fit['capacity_sectors'])
    if args.media == "dvd":
        total = min(total, 2295104)
        if trial:
            total = min(total, trial_document['capacity_sectors'])
    else:
        from .cd import check_capacity, CAPACITY
        # As on DVD, a drawing out to the rim stops where the disc does. IMAPI refused 359849 and 359800 sectors
        # on an 80-minute CD-R and burned 359600 (KNOWLEDGE, 2026-11-04): closing the disc needs room.
        room = CAPACITY - 249
        if total > room:
            print(f"The disc ends before {args.r_max:g} mm: the image stops at {room} sectors, and the picture's "
                  "outermost ring is left out.")
            total = room
        check_capacity(total)
    first = args.start_lba
    if first and args.media != "dvd":
        sys.exit("--start-lba is for DVD for now")
    if first and not 32 <= first < total:
        sys.exit(f"--start-lba must lie between 32 and the image's end, LBA {total}")
    if first:
        r_first = bit * 1e-6 * math.sqrt(u * u + v * first * imagedisc.SECTOR_BITS / math.pi)
        print(f"Appending from LBA {first} (about {r_first:.2f} mm): the file holds only that part, with no file system. "
              "Whatever the design has inside that radius is left out.")
    lead = 0
    if args.random_below_mm:
        if args.media != "dvd":
            sys.exit("--random-below-mm is for DVD for now")
        lead = min(writer.sectors_to_radius(u, v, bit, args.random_below_mm), total)
        print(f"Random data up to {args.random_below_mm:g} mm (LBA {lead}); the picture starts there.")
    extra = {**({"first_lba": first} if first else {}), **({"lead_lba": lead} if lead else {})}
    if ladder_field is not None:
        extra["ladder_field"] = ladder_field
        extra["ladder_model"] = ladder_model or os.environ.get("DISCPROBE_LADDER_MODEL") or None
    from . import discid
    file_layout = None
    if getattr(args, 'files', None):
        from . import discfiles
        writable = args.writable_sectors or fit.get('capacity_sectors') or total
        try:
            file_layout = discfiles.plan(args.files, args.files_at, int(writable), margin=args.files_margin,
                                         geometry={**fit, 'u': u}, identity=discid.requested(**discid.options(args)))
            if args.files_plan_sha256 and file_layout.fingerprint() != args.files_plan_sha256:
                raise ValueError('文件或几何已改变，请重新检查随盘文件布局 / files layout changed; check the layout again')
        except (ValueError, OSError) as e:
            sys.exit(str(e))
        total = file_layout.total_sectors
        extra['file_layout'] = file_layout
        design = discfiles.clip_design(design, file_layout)
        args._radius_range = imagedisc.drawing_span(design)
    identity_meta = {}
    if discid.requested(**discid.options(args)):
        origin = fit.get("completion_source") or {"origin": "legacy_default"}
        identity_meta = dict(source_file=args.picture or args.design_npy or args.design,
                             identity_design=kind, completion_sectors=fit.get("completion_sectors", 0),
                             completion_source={k: origin[k] for k in ("origin", "vendor", "product", "firmware", "source") if k in origin})
    if args._radius_range:
        from .coverage import range_warning
        if args.media == 'cd':
            from .cd import SECTOR_BITS as picture_bits
        else:
            picture_bits = imagedisc.SECTOR_BITS
        radius_at = lambda l: bit * 1e-6 * math.sqrt(u * u + v * l * picture_bits / math.pi)
        span = [max(args._radius_range[0], radius_at(max(first, lead))),
                min(args._radius_range[1], radius_at(total))]
        if span[1] > span[0]:
            if trial:
                lo, hi = starter.CHECK_RANGE
                warning = (f'作品须在检查盘覆盖的 {lo}–{hi} mm 内 / Keep the artwork inside {lo}–{hi} mm checked by the target.'
                           if span[0] < lo or span[1] > hi else None)
            else:
                warning = range_warning(fit, span, allow_dis_nominal=True)
            if warning:
                from .diagnostics import save_failure
                save_failure(os.path.dirname(os.path.abspath(args.geo)), warning, args)
                sys.exit(f'{warning} Shrink the artwork to the measured intervals or re-read this same disc; no new burn is needed.')
    tex = f"textures {' '.join(args.textures)}" if args.textures else f"dark {args.dark}, light {args.light}"
    print(f"{kind}, {imagedisc.cell_mm(design) * 1000:g} um cells, geometry u {u:.3f}, v {v:.7f} from {args.geo}; {total} sectors "
          f"({total * 2048 / 1e9:.2f} GB), {tex}")
    corr = starter.correction(trial_document) if trial else imagedisc.load_correction(args.correction) if args.correction else None
    calibration_mid = trial_document['mid'] if trial else burn_gate.measurement_mid(args.geo)
    try:
        with ui.writing(args.output, total - first) as log:
            spec = writer.write_iso(args.output, design, u, v, bit, total, args.dark, args.light,
                                    meta={"geometry_from": os.path.abspath(args.geo), "design": kind,
                                          # Keep the legacy manual option unchanged when no photo qualifies,
                                          # including identity-enabled ISO bytes. Photo unknown is in photo_l.
                                          "along_track_frames": (photo_decision.get("frames") if photo_decision.get("written")
                                                                 else args.along_track_frames),
                                          "photo_l": photo_decision,
                                          "correction": os.path.abspath(args.correction) if args.correction else None,
                                          **identity_meta,
                                          **({"calibration_mid": calibration_mid} if calibration_mid else {})},
                                    correction=corr, textures=args.textures, log=log, **extra, **discid.options(args))
            with ui.busy("Checking what was written..."):
                problems = image_output.verify_generated(args.output, writer.verify_iso, design, u, v, bit, total,
                    args.dark, args.light, correction=corr, textures=args.textures, **extra)
    except ValueError as e:
        sys.exit(str(e))
    print("Verified: sampled sectors match the design" if not problems else "VERIFY FAILED: " + "; ".join(problems[:5]))
    prev = os.path.splitext(args.output)[0] + ".preview.png"
    if design.dtype == bool:
        imagedisc.preview(design, prev)
    else:
        from . import tiledisc
        tiledisc.preview(design, args.textures, prev)
    files = f"Spec: {os.path.abspath(spec)}\nPreview (data-side view): {os.path.abspath(prev)}"
    if problems:
        print(files)
        sys.exit(1)
    image_completed(args)
    if show_next:
        _image_ready(args, prev, design, files)
    else:
        print(files)


def _say_photo_l(decision):
    if decision.get("written"):
        source = decision["provenance"]
        if decision.get("origin") in ("manual-slider", "manual-cli"):
            print(f"Photo L used: {decision['L_mm']:+.6f} mm ({decision['origin']}; "
                  f"provenance {decision['provenance_sha256']})")
            return
        print(f"Photo L used: {decision['L_mm']:+.6f} mm from {source['photo_json']} "
              f"(reader {decision['reader_version']}, provenance {decision['provenance_sha256']})")
    else:
        print(f"Photo L not applied: {decision['reason']}; the photo constant remains unknown.")


def cmd_gridscan(args):
    from . import gridscan, imagedisc
    design = imagedisc.grid_design(r_min=26.0 if args.media == "cd" else 24.5,
                                  r_max=args.r_max, line=args.line_mm)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for path in args.images:
        out = os.path.join(args.out, f"gridscan-{os.path.splitext(os.path.basename(path))[0]}-{stamp}")
        kw = {"r_min": 26.5} if args.media == "cd" else {}
        gridscan.analyse(path, design, out, dpi=args.dpi, force_mirrored=None if args.auto_mirror else False, **kw)
        print(f"  phi.csv and summary.json: {os.path.abspath(out)}")


def cmd_curve_edit(args):
    from .curve_edit import cli
    cli(args)


def cmd_correction(args):
    from .gridscan import fit_correction
    c = fit_correction(args.phi, args.output, degree=args.degree, geometry=args.geo, base=args.base)
    print(f"{c['points_used']} rings from {len(args.phi)} scans, fit residual rms {c['residual_rms_deg']:.4f} deg")
    if args.base:
        print(f"Added to {args.base}, the correction the grid was burned with "
              f"(the sum is one polynomial, within {c['base_fit_error_deg']:.4f} deg)")
    print(f"Angle correction: {os.path.abspath(args.output)}  (use with image --correction)")


def _preset_label(preset: dict) -> str:
    """The preset as the install output names it: its id, and the name DiscImageStudio lists."""
    return f"'{preset['id']}' (\"{preset['displayName']}\")"


def _disexport_bd(args):
    """Write the DiscImageStudio Blu-ray preset for a constant-linear-speed run.

    A Blu-ray preset is three numbers -- inner radius, outer radius and a sector count -- and the
    engine solves one constant pitch from them. The CLV fit already measured the radius of sector 0
    and the pitch, so the third number follows from the area identity; nothing here is fitted.
    """
    from . import bdexport, disinstall
    for option, given, why in (
            ("--along-track-frames", args.along_track_frames, "the CD along-track constant"),
            ("--correction", args.correction, "a CD or DVD angle map"),
            ("--r-min/--r-max", args.r_min or args.r_max, "the fitted span of an angle map")):
        if given:
            sys.exit(f"{option} is for {why}; a Blu-ray preset covers the whole spiral from the sector "
                     "count and needs none of it")
    target = None
    if args.install:
        try:
            target = os.path.abspath(args.dis_presets or bdexport.default_path())
            if args.output:
                disinstall.refuse_same_file(args.output, target)
        except disinstall.InstallError as e:
            sys.exit(str(e))
        blocker = guide.install_blocker(args.geo)
        if blocker:
            _fail(f"Not installing this geo result: {blocker}")
        warning = guide.install_warning(args.geo)
        if warning:
            print(f"Note: {warning}")
    preset_id = args.id or "discprobe-bd-re"
    preset_name = args.name or "BD-RE (drive-timing calibration)"
    # DiscImageStudio names an imported preset after the file it reads, so the default file name is
    # the preset name rather than a fixed "dis_preset_bd.json".
    output = args.output or (None if args.install else bdexport.suggested_file_name(preset_name))
    try:
        out = bdexport.export(args.geo, args.sectors, output, preset_id, preset_name,
                              usable_sectors=args.usable_sectors,
                              pullback_isa0=args.pullback_isa0,
                              twist_deg=getattr(args, "twist_deg", None),
                              twist_at_mm=getattr(args, "twist_at_mm", None))
    except ValueError as e:
        sys.exit(str(e))
    preset, fit, derived = out["preset"], out["fit"], out["derived"]
    print(i18n.tr("{a} sectors, inner {b} mm, outer {c} mm (both measured/derived, not nominal)")
          .format(a=f"{preset['totalSectors']:,}", b=f"{preset['innerRadiusMm']:.4f}",
                  c=f"{preset['outerRadiusMm']:.4f}"))
    usable, total = preset["usableSectors"], preset["totalSectors"]
    asked = derived.get("total_sectors_requested")
    if asked and asked != total:
        print(i18n.tr("the disc ends at {a} sectors; DiscImageStudio needs whole {b}-sector units, so the "
                      "preset stops at {c}").format(a=f"{asked:,}", b=bdexport.BD_SECTORS_PER_RECORDING_UNIT,
                                                     c=f"{total:,}"))
    if usable < total:
        print(i18n.tr("usable {a} sectors, {b} short of the disc: a burner writes a lead-out inside the "
                      "disc, and a project that fills every sector leaves no room for it")
              .format(a=f"{usable:,}", b=f"{total - usable:,}"))
    if fit.get("v_m_s") is not None and fit.get("r2") is not None:
        print(i18n.tr("constant pitch {a} um at {b} m/s, R^2 {c} over {d} zones; DiscImageStudio solves the "
                      "pitch from the three numbers above")
              .format(a=f"{derived['pitch_um']:.4f}", b=f"{fit['v_m_s']:.3f}", c=f"{fit['r2']:.6f}",
                      d=fit['zones_used']))
    else:
        chi2 = fit.get("chi2_per_dof")
        print(i18n.tr("constant pitch {a} um from {b} rungs of the angle ladder, chi^2/dof {c}; the drive holds "
                      "this disc at a constant angular velocity, so the pitch comes from sector addresses "
                      "rather than from the periods, and DiscImageStudio solves it from the three numbers above")
              .format(a=f"{derived['pitch_um']:.4f}", b=fit.get("zones_used", "?"),
                      c="?" if chi2 is None else f"{chi2:.2f}"))
    if derived.get("twist_deg"):
        print(i18n.tr("twisted {a:g} degrees: {b:.3f} turns of the picture over {c:,} turns of spiral, so the "
                      "pitch is {d:+.2f} ppm ({e:.4f} um), the inner radius moves {f:+.3f} um and the outer "
                      "{g:+.3f} um. Burn one more dial disc and look again: if the angle is unchanged the "
                      "twist is not the pitch at all (a stamper whose own spiral wobbles, which no preset "
                      "can take out), and if it is the same angle the other way the sign was wrong")
              .format(a=derived["twist_deg"], b=derived["twist_deg"] / 360.0,
                      c=int(round(derived["twist_turns"])), d=derived["twist_pitch_ppm"],
                      e=derived["pitch_um"] * (1.0 + derived["twist_pitch_ppm"] * 1e-6),
                      f=derived["twist_r0_shift_um"], g=derived["twist_outer_shift_um"]))
    measured = derived.get("measured_sectors")
    if derived.get("pullback_sectors"):
        print(i18n.tr("pulled the inner radius back {a} sectors, over the spare area a formatted disc "
                      "keeps there: sector 0 of an unspared BD-R starts at {b} mm, not {c} mm")
              .format(a=f"{derived['pullback_sectors']:,}", b=f"{preset['innerRadiusMm']:.4f}",
                      c=f"{fit['r0_mm']:.4f}"))
    elif measured and total > measured and measured >= 0.90 * total and total - measured >= bdexport.ISA0_MIN_SECTORS:
        print(i18n.tr("this disc holds {a} sectors and the preset says {b}: the difference is the inner "
                      "spare area a formatted disc keeps, so sector 0 sits further out than on an "
                      "unspared BD-R. Add --pullback-isa0 to move the inner radius back for one")
              .format(a=f"{measured:,}", b=f"{total:,}"))
    elif measured and total > measured and total - measured < bdexport.ISA0_MIN_SECTORS:
        print(i18n.tr("this disc holds {a} sectors, {b} fewer than the preset's {c}: too few to be a "
                      "spare area, so that is a lead-out margin or simply a slightly smaller disc, and "
                      "sector 0 stays where the timing measured it")
              .format(a=f"{measured:,}", b=f"{total - measured:,}", c=f"{total:,}"))
    elif measured and total > measured:
        print(i18n.tr("this disc was written up to sector {a} of {b}; the rest of the spiral is simply "
                      "unrecorded, and the preset describes the whole spiral, so nothing needs adjusting")
              .format(a=f"{measured:,}", b=f"{total:,}"))
    if fit.get("offset_ms") is not None:
        if fit["offset_ms"]:
            moved = fit["v_m_s"] * abs(fit["offset_ms"]) / (2 * 3.141592653589793)
            print(f"This run fitted a free period offset of {fit['offset_ms'] * 1e3:+.0f} us, which moves the radius "
                  f"of sector 0 outwards by {moved:.3f} mm: the offset and the starting radius are nearly one "
                  "parameter, so the inner radius is only as good as that fit.")
        elif fit.get("offset_fitted_ms") is not None:
            sigma = fit.get("sigma_offset_ms")
            print(i18n.tr("A free period offset was also fitted ({a} us, 1 sigma {b} us), but the data cannot "
                          "tell it from zero, so it was left out of the radius.")
                  .format(a=f"{fit['offset_fitted_ms'] * 1e3:+.0f}",
                          b="?" if sigma is None else f"{sigma * 1e3:.0f}"))
    if args.sectors < bdexport.BD_SECTORS_PER_LAYER and preset["innerRadiusMm"] > 24.2:
        short = bdexport.BD_SECTORS_PER_LAYER - args.sectors
        print(i18n.tr("The disc holds {a} sectors, {b} fewer than a full layer, so sector 0 sits {c} mm "
                      "further out than the 24.0 mm of an unspared disc: that is what was measured, not a "
                      "rounding error.")
              .format(a=f"{args.sectors:,}", b=f"{short:,}", c=f"{preset['innerRadiusMm'] - 24.0:.2f}"))
    if output:
        print(i18n.tr("DiscImageStudio Blu-ray preset in {a} (import it with the Blu-ray preset "
                      "library's Import button)").format(a=os.path.abspath(output)))
        if not args.output:
            print(i18n.tr("DiscImageStudio names an imported preset after the file it reads, so this "
                          "one will be called after its file name: rename the file before importing "
                          "to change it"))
    if args.install:
        try:
            result = bdexport.install(preset, target, args.replace)
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        if result["created"]:
            print(f"Created {result['path']}")
        print({"added": f"Added preset {_preset_label(preset)} to {result['path']}",
               "replaced": f"Replaced preset {_preset_label(preset)} in {result['path']}",
               "unchanged": f"Preset {_preset_label(preset)} is already in {result['path']} with the same values"}
              .get(result["action"], f"{result['action']} in {result['path']}"))
        if result["backup"]:
            print(f"Previous file saved as {result['backup']}")
        if result["action"] != "unchanged":
            print(i18n.tr("Restart DiscImageStudio to load the updated Blu-ray preset list."))
    _next(guide.after_disexport(False, args.install))


def _export_gate(args) -> None:
    """A plain export (no --install) gets the same quality checks as an install. The file ends up in
    DiscImageStudio by hand just the same, and a fit that `results` calls unusable can still convert
    to a preset with a tiny conversion error (the 6pro audit of 1f7f92e: chi2/dof 38 exported cleanly).
    A simulated run may still be exported, for trying the tool; --force writes the rest anyway."""
    if args.install:
        return
    blocker = guide.install_blocker(args.geo, allow_simulated=True, radius_range=getattr(args, '_radius_range', None))
    if not blocker and getattr(args, '_radius_range', None):
        from .coverage import range_warning
        with open(args.geo, encoding='utf-8') as stream:
            warning = range_warning(json.load(stream).get('fit', {}), args._radius_range)
        if warning:
            print(f'Warning: {warning}')
    if not blocker:
        return
    if getattr(args, "force", False):
        print(f"Warning (--force): {blocker}")
        return
    _fail(f"Not exporting this geo result: {blocker} Add --force to write it anyway, to inspect it rather than "
          f"burn with it.")


def cmd_disexport(args):
    from . import disinstall
    from .coverage import DVD_PRESET_MM
    from .disexport import export
    if (args.dis_presets or args.replace) and not args.install:
        sys.exit("--dis-presets and --replace only work together with --install")
    try:
        # Before anything is written: an id or name DiscImageStudio would refuse must not leave
        # an exported file behind, and the values are what both the export and the install use.
        args.id, args.name = disinstall.check_identity(args.id, args.name)
    except disinstall.InstallError as e:
        sys.exit(str(e))
    if getattr(args, "twist_deg", None):
        fit = _geo_fit(args, args.media)
        if not (fit.get("model") == "clv" or fit.get("media") == "bd"):
            sys.exit("--twist-deg is for Blu-ray: a DVD or CD preset carries a pitch profile that is "
                     "fitted, so its twist is corrected by the angle map rather than by one number")
    args._radius_range = ((args.r_min or DVD_PRESET_MM[0], args.r_max or DVD_PRESET_MM[1]) if args.media != 'cd' else
                          ((args.r_min, args.r_max) if args.r_min and args.r_max else None))
    fit = _geo_fit(args, args.media)
    is_cd = fit.get("media") == "cd"
    # A Blu-ray run is the CLV fit: r0, pitch and speed instead of the angle ladder's u and v.
    is_bd = fit.get("model") == "clv" or fit.get("media") == "bd"
    if (is_cd or is_bd) and getattr(args, 'completion_sectors', None) is not None:
        sys.exit('--completion-sectors is for DVD')
    if args.media and args.media != ("bd" if is_bd else "cd" if is_cd else "dvd"):
        sys.exit(f"--media {args.media} does not match {args.geo}, which measured a "
                 f"{'Blu-ray' if is_bd else 'CD' if is_cd else 'DVD'}")
    if not args.sectors:
        _fail("A preset needs --sectors: the capacity of your disc (`info` prints it)", [guide.sectors_hint(args.geo)])
    if is_bd:
        if fit.get("model") != "clv":
            # The angle ladder measured a disc the drive holds at a constant angular velocity, so the
            # default name should not claim it was a BD-RE read at a constant linear speed.
            args.id = args.id or "discprobe-bd"
            args.name = args.name or "Blu-ray (drive-timing calibration)"
        _export_gate(args)
        _disexport_bd(args)
        return
    span = fit['measured_span_mm'] if is_cd else DVD_PRESET_MM
    args._radius_range = (args.r_min or span[0], args.r_max or span[1])
    _export_gate(args)
    # --install writes the preset file only after the export has written --output. When both name
    # one file the export has already destroyed the presets by then, so this is checked first.
    target = None
    if args.install:
        try:
            target = disinstall.target_path(args.dis_presets)
            if args.output:
                disinstall.refuse_same_file(args.output, target)
        except disinstall.InstallError as e:
            sys.exit(str(e))
    # A preset is used to cut discs and outlives the run: refuse the three kinds of result the
    # rest of the tool already tells people not to trust.
    if target:
        blocker = guide.install_blocker(args.geo, radius_range=args._radius_range)
        if blocker:
            _fail(f"Not installing this geo result: {blocker}")
        warning = guide.install_warning(args.geo)
        if warning:
            print(f"Note: {warning}")
    _warn_other_run(args, fit)
    try:
        # --install on its own leaves no second file behind, and can't overwrite one in the current folder.
        output = args.output or (None if args.install else "dis_preset.json")
        out = export(args.geo, args.sectors, args.correction, output,
                     args.r_min or span[0], args.r_max or span[1],
                     args.id or ("discprobe-cd" if is_cd else "discprobe-dvd-r"),
                     args.name or ("CD (drive-timing calibration)" if is_cd else "DVD-R (drive-timing calibration)"),
                     args.along_track_frames, completion_sectors=getattr(args, 'completion_sectors', None))
        if out['source'].get('completion_method'):
            print(f"DVD completion offset: {out['source']['completion_sectors']} sectors; "
                  f"{out['source']['completion_method']}")
    except ValueError as e:
        sys.exit(str(e))
    f = out["fit"]
    print(f"inner {f['innerRadiusMm']:.9f} mm, outer {f['outerRadiusMm']:.9f} mm, pitch shape "
          f"{f['pitchLinear']:.3e} {f['pitchQuadratic']:.3e} {f['pitchCubic']:.3e}")
    print(f"angle difference to the measured map over {f['fit_range_mm'][0]}-{f['fit_range_mm'][1]} mm: "
          f"max {f['max_angle_diff_deg']:.4f} deg, rms {f['rms_angle_diff_deg']:.4f} deg")
    print(f"Full-capacity mapping difference: max {f['full_angle_diff_deg']:.4f} deg; outside fit range: max {f['outside_angle_diff_deg']:.4f} deg.")
    if f["full_angle_diff_deg"] > 0.25:
        print("Warning: the preset differs from the input mapping outside the fitted region; check the full-capacity difference before use.")
    if output:
        print(f"DiscImageStudio {'CD' if is_cd else 'DVD'} preset object in {os.path.abspath(output)} (key 'preset')")
    audio = fit.get("track") == "audio"
    if audio:
        print(f"Measured on the audio track, so no along-track constant is needed. The preset is right as far as "
              f"--read-offset-bytes ({fit.get('read_offset_bytes', 0.0):g}) is right for this drive: check it once with a "
              "burned straight line.")
    elif is_cd and not args.along_track_frames:
        print("Timing cannot see the CD along-track constant and none was given, so radial lines may come out "
              "twisted. Measure it on a burned disc, then use --along-track-frames.")
    if args.install:
        from . import disinstall
        try:
            result = disinstall.install(out["preset"], target, args.replace)
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        preset_label = _preset_label(out["preset"])
        if result["created"]:
            print(f"Created {result['path']}")
        if result["upgraded"] and result["from_schema"] != disinstall.CURRENT_SCHEMA:
            print(f"Upgraded {result['path']} from preset schema {result['from_schema']} "
                  f"to {disinstall.CURRENT_SCHEMA}")
        elif result["upgraded"]:
            print(f"Added the lists preset schema {disinstall.CURRENT_SCHEMA} needs to {result['path']}")
        if result["action"] == "added":
            print(f"Added preset {preset_label} to {result['path']}")
        elif result["action"] == "replaced":
            print(f"Replaced preset {preset_label} in {result['path']}")
        elif result["action"] == "enabled":
            print(f"Re-enabled preset {preset_label} in {result['path']}")
        else:
            print(f"Preset {preset_label} is already in {result['path']} with the same values")
        if result["kept"]:
            print(f"Kept its {', '.join(result['kept'])}, which this tool does not write.")
        if result["dropped_fields"]:
            print(f"Dropped its {', '.join(result['dropped_fields'])}, which DiscImageStudio would refuse.")
        if result["dropped"]:
            print(f"Rewrote the file as plain JSON, so its {' and '.join(result['dropped'])} are not kept.")
        if result["backup"]:
            print(f"Previous file saved as {result['backup']}")
        if result["created"] or result["upgraded"] or result["action"] != "unchanged":
            print("Restart DiscImageStudio to load the updated preset list.")
    _next(guide.after_disexport(is_cd and not audio and not args.along_track_frames, args.install))


def cmd_cdprobe(args):
    from . import cdprobe
    output = args.output or f"dis/cd-probe-{args.sectors}.discproj"
    try:
        res = cdprobe.write(output, args.sectors, tuple(args.radii) if args.radii else None, gauge=not args.no_gauge,
                            size=args.size, name=args.name, force=args.force)
    except (ValueError, FileExistsError) as e:
        sys.exit(str(e))
    print(f"Project: {res['project']}")
    print(f"Pattern: {res['pattern']}")
    print(f"inner {res['ri']:.6f} mm, outer {res['ro']:.6f} mm, {res['sectors']} sectors, constant pitch "
          f"{res['pitch_um']:.4f} um")
    if res["beyond_canvas"]:
        print("DiscImageStudio up to v1.4.2 draws CD pictures within 57.5 mm, so beyond that only the parts of the "
              "outer ring and spokes away from the image axes are burned. v1.5.0 draws the whole band.")
    if not ui.term().reader:   # for a person (a terminal, or the page's) the advice below says this, with the drive
        print("Burn it with DiscImageStudio, then run `geo --media cd` on the burned disc.")
    _next(guide.after_cdprobe(res["project"]))


def cmd_tiles(args):
    from . import image_output, imagedisc, tiledisc
    writer = imagedisc
    if args.media == "cd":
        from . import cdimage as writer
    fit = _geo_fit(args, args.media)
    _require_fit_media(args, fit, tiles=True)
    _refuse_audio_fit(fit)
    _warn_other_run(args, fit)
    u, v, bit = fit["u"], fit["v"], fit["bit_nm_assumed"]
    geo = {"ring_edges_mm": tuple(args.ring_edges), "tile_mm": args.tile_mm, "cols": args.cols,
           "scale_mm": tuple(args.scale) if args.scale else None, "gap_mm": args.gap_mm,
           "shuffle_seed": args.shuffle}
    labels, textures, layout = tiledisc.design(args.palette, **geo)
    from .coverage import range_warning
    requested = imagedisc.drawing_span(labels != 0)
    if requested:
        warning = range_warning(fit, requested)
        if warning:
            from .diagnostics import save_failure
            save_failure(os.path.dirname(os.path.abspath(args.geo)), warning, args)
            sys.exit(f'{warning} Shrink the artwork or re-read this same disc; no new burn is needed.')
    if args.media == "cd":
        textures = [{"A5": "0D", "92": "AA"}.get(t, t) for t in textures]
        layout.update(media="cd", id_dark="0D", id_light="AA")
    outer = max(args.ring_edges[-1], args.scale[1] if args.scale else 0)
    total = writer.sectors_to_radius(u, v, bit, outer + 0.6)
    if args.media == "dvd":
        total = min(total, 2295104)
    else:
        from .cd import check_capacity
        check_capacity(total)
    print(f"{sum(layout['sectors_per_ring'])} tiles, palette {' '.join(args.palette)}; geometry u {u:.3f}, "
          f"v {v:.7f} from {args.geo}; {total} sectors ({total * 2048 / 1e9:.2f} GB)")
    corr = imagedisc.load_correction(args.correction) if args.correction else None
    meta = {"geometry_from": os.path.abspath(args.geo), "design": "tile palette target",
            "correction": os.path.abspath(args.correction) if args.correction else None}
    with ui.writing(args.output, total) as log:
        spec = writer.write_iso(args.output, labels, u, v, bit, total, meta=meta, correction=corr, textures=textures, log=log)
        with ui.busy("Checking what was written..."):
            problems = image_output.verify_generated(args.output, writer.verify_iso, labels, u, v, bit, total,
                                                      correction=corr, textures=textures)
    print("Verified: sampled sectors match the design" if not problems else "VERIFY FAILED: " + "; ".join(problems[:5]))
    base = os.path.splitext(args.output)[0]
    tiledisc.save_layout({**layout, "textures": textures}, base + ".tiles.json")
    tiledisc.preview(labels, textures, base + ".preview.png")
    print(f"Spec: {os.path.abspath(spec)}\nLayout: {os.path.abspath(base + '.tiles.json')}\n"
          f"Preview (data-side view, false colours): {os.path.abspath(base + '.preview.png')}")
    if problems:
        sys.exit(1)
    _image_ready(args, base + ".preview.png")


def cmd_beacons(args):
    from . import beacondisc, image_output, imagedisc
    fit = _geo_fit(args)
    _warn_other_run(args, fit)
    u, v, bit = fit["u"], fit["v"], fit["bit_nm_assumed"]
    labels, textures, layout = beacondisc.design()
    total = min(imagedisc.sectors_to_radius(u, v, bit, beacondisc.MARK_BAND_MM[1] + 0.6), 2295104)
    print(f"{sum(layout['sectors_per_ring'])} tiles, palette {' '.join(layout['palette'])}; geometry u {u:.3f}, "
          f"v {v:.7f} from {args.geo}; {total} sectors ({total * 2048 / 1e9:.2f} GB)")
    corr = imagedisc.load_correction(args.correction) if args.correction else None
    meta = {"geometry_from": os.path.abspath(args.geo), "design": "beacon target",
            "correction": os.path.abspath(args.correction) if args.correction else None}
    with ui.writing(args.output, total) as log:
        spec = imagedisc.write_iso(args.output, labels, u, v, bit, total, meta=meta, correction=corr, textures=textures, log=log)
        with ui.busy("Checking what was written..."):
            problems = image_output.verify_generated(args.output, imagedisc.verify_iso, labels, u, v, bit, total,
                                                      correction=corr, textures=textures)
    print("Verified: sampled sectors match the design" if not problems else "VERIFY FAILED: " + "; ".join(problems[:5]))
    base = os.path.splitext(args.output)[0]
    beacondisc.save_layout({**layout, "textures": textures}, base + ".tiles.json")
    beacondisc.preview(labels, textures, base + ".preview.png")
    print(f"Spec: {os.path.abspath(spec)}\nLayout: {os.path.abspath(base + '.tiles.json')}\n"
          f"Preview (data-side view, false colours): {os.path.abspath(base + '.preview.png')}")
    if problems:
        sys.exit(1)
    _image_ready(args, base + ".preview.png")


def cmd_tilescan(args):
    from . import tilescan
    for i, path in enumerate(args.scans):
        out = os.path.join(args.output_dir, f"{i + 1}_{os.path.splitext(os.path.basename(path))[0]}")
        s = tilescan.analyse(path, args.layout, out, dpi=args.dpi)
        for name, v in s["levels_a5_0_92_1"].items():
            print(f"    {name:24s} {v}")


def cmd_label(args):
    from .labelsession import run
    return run(args)


def cmd_random(args):
    from .randomdisc import write_iso
    from . import discid
    if getattr(args, "media", "dvd") == "bd":
        from .bdexport import BD_SECTORS_PER_LAYER
        if args.sectors > BD_SECTORS_PER_LAYER:
            sys.exit(f"{args.sectors:,} sectors do not fit on a single-layer Blu-ray "
                     f"({BD_SECTORS_PER_LAYER:,}); lower --sectors")
    written_sectors = args.sectors
    if getattr(args, 'label', None) and not getattr(args, 'geo', None):
        from .randomlabel import STOP_SECTORS
        written_sectors = STOP_SECTORS
    print(f"Writing {os.path.abspath(args.output)}: {written_sectors} sectors of seeded random data")
    print(f'Random-mirror length: {written_sectors} sectors; random --sectors controls this file, not the geometric total or blank writable capacity.')
    try:
        with ui.writing(args.output, written_sectors, writer_owns_output=True) as log:
            write_iso(args.output, args.sectors, args.seed, media=args.media, log=log,
                      label=getattr(args, "label", None), geo=getattr(args, 'geo', None), **discid.options(args))
    except ValueError as e:
        sys.exit(str(e))
    if getattr(args, 'label', None) and not getattr(args, 'geo', None):
        print('Label pending: burn --keep-open, then geo, label --geo ... --drive ..., and burn --append --expect-start NWA.')
        ui.iso_ready(args.output)
        return
    if not ui.term().reader:   # for a person (a terminal, or the page's) the advice below says this, with the right next step
        print("Burn it, then run `geo` on it.")
        for line in guide.burn_steps(args.output, args.media):
            print(line)
    _cdrdao_toc(args, "mode2form1")     # the measuring disc goes the same way as the picture discs
    ui.iso_ready(args.output)
    _next(guide.after_random(args), args)
    ui.burn_warning()


def cmd_calibdisc(args):
    """Burn one disc that times itself and shows its own twist."""
    from . import calibdisc
    from . import discid
    try:
        with ui.writing(args.output, args.sectors) as log:
            out = calibdisc.write(args.output, sectors=args.sectors, r0_mm=args.r0_mm, pitch_um=args.pitch_um,
                                  rings=args.rings_list, line_deg=90.0, split=args.split, log=log,
                                  preview=args.preview, **discid.options(args))
    except ValueError as e:
        sys.exit(str(e))
    if args.split:
        print(i18n.tr("{a} sectors ({b:.2f} GB) written with r0 {c} mm and pitch {d} um: half the disc dark, "
                      "half light")
              .format(a=f"{out['sectors']:,}", b=out["sectors"] * 2048 / 1e9, c=f"{out['r0_mm']:g}",
                      d=f"{out['pitch_um']:g}"))
    else:
        print(i18n.tr("{a} sectors ({b:.2f} GB) written with r0 {c} mm and pitch {d} um: three rings at {e} mm "
                      "and one line from 12 o'clock to the rim")
              .format(a=f"{out['sectors']:,}", b=out["sectors"] * 2048 / 1e9, c=f"{out['r0_mm']:g}",
                      d=f"{out['pitch_um']:g}", e=", ".join(f"{r:g}" for r in args.rings_list)))
    t = out["textures"]
    print(i18n.tr("Recorded textures {a} (dark) and {b} (light): {c} and {d} of seven gaps with a transition, "
                  "digital sums {e} and {f_} -- grey, not black and white, which is what keeps the servo's "
                  "clock recovery and the error correction happy")
          .format(a=t["dark"]["byte"], b=t["light"]["byte"],
                  c=t["dark"]["gaps_with_a_transition"], d=t["light"]["gaps_with_a_transition"],
                  e=f"{t['dark']['digital_sum']:+d}", f_=f"{t['light']['digital_sum']:+d}"))
    if args.split:
        print(i18n.tr("Burn it, then count the arms where the dark half meets the light one: dense at the "
                      "inner edge and coarse outside means the inner radius is off, the other way round "
                      "means the outer one is, and arms that fold back in the middle mean the two are off "
                      "in opposite directions. Adjust the preset's two radii in the preview until the "
                      "preview shows the same arms, and burn again"))
    else:
        print(i18n.tr("Read the far end of the line against the clock: 1 o'clock is 30 degrees, 2 is 60, "
                      "3 is 90, 4 is 120, 5 is 150, 6 is 180, and that number is what "
                      "`disexport --twist-deg` takes"))
    if not args.split:
        print(i18n.tr("Burn it, then time it and look at it: `geo --media bd` on the same disc gives the "
                      "shape, and the line's far end gives the twist; `disexport --twist-deg <hours>` "
                      "closes the loop"))
    else:
        print(i18n.tr("Burn it, then time the same disc with `geo --media bd`: the timing gives the shape "
                      "and the arms give the two radii"))
    print(f"  {out['path']}")


def cmd_selftest(args):
    from .selftest import run
    os.environ["DISCPROBE_NO_TUTORIAL"] = "1"       # the checks run `guide` too, and nobody is there to answer
    language = i18n.active()
    i18n.pin("en")      # the checks read the English text; Chinese has its own checks
    passed = run()
    i18n.unpin(language)
    if passed:
        _next(guide.after_selftest())
    sys.exit(0 if passed else 1)


def cmd_guide(args):
    before = ui.use_media("dvd")
    try:
        _guide(args)
    finally:
        ui.use_media(before)


def _guide(args):
    from . import greetings
    from .banner import show
    media = getattr(args, "guide_media", None)
    if media is None:   # carry on with what was measured last
        newest = next((r for r in guide.scan() if not r.simulated and r.kind in ("timing", "geo")), None)
        media = newest.media if newest else "dvd"
    ui.use_media(media)
    lines = guide.guide_lines(media, notes=ui.term().interactive)
    steps = [line for line in lines if line.startswith(("  [x]", "  [ ]"))]
    # The last step is the person's own burn, which the program can't see, so a disc can be fully dyed without it.
    show(burned=min(sum(line.startswith("  [x]") for line in steps) / max(len(steps) - 1, 1), 1.0), media=media)
    first_time = not any(not r.simulated for r in guide.scan())
    if ui.term().interactive:
        ui.say(greetings.pick(first_time=first_time))
        ui.say()
    if first_time and ui.term().can_prompt() and not guide.tutorial_offered():
        guide.remember_tutorial_offered()
        if ui.ask("First time here? Walk through the steps?"):
            cmd_tutorial(args)
    for line in lines:
        print(ui.guide_line(line))
    from . import completion
    if not completion.installed():
        ui.say(f"Tab completion: {guide.PROG} completion install", "dim")


def cmd_menu(args):
    """Open the guided console; it carries on with the disc type measured last."""
    from . import completion, console, greetings
    before = ui.use_media("dvd")
    try:
        media = getattr(args, "menu_media", None)
        out = getattr(args, "out", "results")
        if media is None:
            newest = next((r for r in guide.scan(out) if not r.simulated and r.kind in ("timing", "geo")), None)
            media = newest.media if newest else "dvd"
        ui.use_media(media)
        first_time = not any(not r.simulated for r in guide.scan(out))

        def prelude():
            # The one-time tutorial offer, before the full-screen console takes over. The greeting
            # rides on the console's home screen instead, so it is still there after the redraw.
            if first_time and ui.term().can_prompt() and not guide.tutorial_offered():
                guide.remember_tutorial_offered()
                if ui.ask("First time here? Walk through the steps?"):
                    cmd_tutorial(args)
                    try:
                        input(i18n.tr("Press Enter to continue.") + " ")
                    except (EOFError, KeyboardInterrupt):
                        pass
        opened = console.run(media, out, prelude=prelude,
                             intro=greetings.pick(first_time=first_time))
        if opened and ui.term().interactive:
            # Leave the checklist visible in the terminal after returning from the walkthrough.
            for line in guide.progress_lines(media, out):
                print(ui.guide_line(line))
            if not completion.installed():
                ui.say(f"Tab completion: {guide.PROG} completion install", "dim")
    finally:
        ui.use_media(before)


def cmd_tutorial(args):
    for line in guide.tutorial_lines():
        if line.lstrip().startswith("python "):
            print(ui.command(line))
        else:
            print(ui.term().style(i18n.tr(line), "bold") if line[:1].isdigit() else i18n.tr(line))


def _pick_results(args):
    from . import picker
    t = ui.term()
    if not t.can_prompt():
        found = picker.groups(picker.geo_runs(None, args.out), args.out)
        for line in picker.plain_lists(found, args.sort, args.reverse) or [f"no geo results in {args.out}"]:
            print(line)
        return
    try:
        chosen = picker.choose(None, args.out, args.sort, args.reverse)
    except ValueError as e:
        sys.exit(str(e))
    if chosen is None:
        return
    print(f"You chose: {guide.short(chosen.path)} ({i18n.tr(chosen.describe())})")
    flag = " --media cd" if chosen.media == "cd" else ""
    print("Use it with:")
    print(ui.term().style(f"  {guide.PROG} image{flag} --geo {guide.short(chosen.path)} --picture my_picture.png --output iso/picture.iso", "cyan"))
    print(ui.term().style(f"  {guide.PROG} disexport --geo {guide.short(chosen.path)} --sectors <sectors> --output dis_preset.json", "cyan"))


def cmd_results(args):
    if args.pick:
        _pick_results(args)
        return
    found = [r for r in guide.scan(args.out) if not args.kind or r.kind == args.kind]
    if args.latest:
        real = [r for r in found if not r.simulated and (r.kind != "geo" or r.reliable())]
        real = real or [r for r in found if not r.simulated and r.kind == "geo" and r.geo_complete()]
        if not real:
            sys.exit(f"no complete {args.kind or ''} result in {args.out}".replace("  ", " "))
        print(real[0].path)
        return
    if not found:
        print(f"no results in {args.out}")
        return
    for r in found[:args.count]:
        print(f"{r.when:%m-%d %H:%M}  {r.kind:9s} {r.tag[:14]:14s} {i18n.tr(r.describe())}")
        print(f"  {r.path}")
    if len(found) > args.count:
        print(f"... and {len(found) - args.count} older (-n {len(found)} shows all)")


class _Parser(argparse.ArgumentParser):
    """argparse, plus a way out of the error for people at a terminal."""
    argv: list[str] = []
    commands: dict = {}
    last_out: str | None = None     # where a stopped run left its files

    def format_help(self):
        return ui.help_text(super().format_help())

    def error(self, message):
        hint = None
        if ui.term().interactive:
            argv, commands = _Parser.argv, _Parser.commands
            parser = commands.get(argv[0], self) if argv else self
            hint = guide.parser_hint(message, argv, commands, parser._option_string_actions)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n" + (f"{hint}\n" if hint else ""))


class _SpeedX(float):
    """--speed given as a multiple of 1x; its kB/s depend on --media."""


class _SpeedKbs(int):
    """A multiple already worked out for --media, remembered in case the disc turns out to be a Blu-ray."""
    multiple = None


def _speed(text: str):
    if text.lower() == "keep":
        return None     # send no speed command, so the drive stays as it is
    try:
        return _SpeedX(text[:-1]) if text[-1:].lower() == "x" else int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a speed: give kB/s like 5540, or a multiple like 4x") from None


# (group title, commands); `main` fills in what each one does.
def cmd_template(args):
    from . import template
    try:
        options = dict(media=args.media, sectors=args.sectors, pose=args.pose, preset_id=args.preset_id)
        if args.grid is not None:
            from . import template_grid
            _, files = template_grid.export_files(args.geo, grid=args.grid, batch=args.batch,
                                                  rotate=args.rotate, delta_scale=args.delta_scale, **options)
            target = template.write_files(files, args.out)
            print(f'Template: {target.resolve()} (transparent canvas PNG, guide PNG, README)')
            return
        if args.batch is not None or args.rotate != 0 or args.delta_scale != 1:
            raise ValueError('--batch, --rotate and --delta-scale require --grid')
        target = template.write(args.geo, args.out, size=args.size, **options)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f'Template export: {exc}')
    print(f'Template: {target.resolve()} (SVG, PNG, GPL, ASE, JSON, README; layered PSD skipped)')


COMMAND_GROUPS = (
    ("Start here", ("menu", "guide", "troubleshoot", "webui", "version", "tutorial", "selftest", "list")),
    ("Measure a disc", ("info", "checkburn", "whois", "timing", "geo", "results", "diagnose")),
    ("Make a disc image", ("random", "label", "compose", "colour-design", "gratingcard", "textures", "files-layout", "edit", "image", "simulate", "tiles", "beacons", "rings", "calib", "spokes",
                           "calibdisc", "checkdisc")),
    ("Read scans of burned discs", ("photo", "gridscan", "correction", "tilescan", "ringscan", "calscan", "scan")),
    ("Use elsewhere", ("template", "disexport", "cdprobe", "works")),
)
LANG_NOTE = ("Language: --lang zh or --lang en, or DISCPROBE_LANG; at a terminal it follows the system. "
             "Scripts and pipes stay English unless --lang is given. --no-animation keeps the screen still.\n"
             "Tab completion: python -m discprobe completion install")
LANG_NOTE_ZH = ("语言：--lang zh 或 --lang en，也可以设置环境变量 DISCPROBE_LANG；在终端里默认跟随系统语言。"
                "脚本和管道始终是英文，除非写了 --lang。--no-animation 可以关掉动画。\n"
                "Tab 补全：python -m discprobe completion install")
WORKFLOW = """\
The usual path, on DVD (CD: add --media cd to each command; steps in docs/MANUAL.en.md):
  python -m discprobe random --output iso/random.iso    then burn it to a disc
  python -m discprobe timing --drive E:                 can this drive measure?
  python -m discprobe geo --drive E:                    measure the geometry
  python -m discprobe image --geo latest --picture my_picture.png --output iso/picture.iso
  python -m discprobe disexport --geo latest --sectors <sectors> --output dis_preset.json

The Blu-ray path is experimental: it gives the SHAPE of the spiral, not its scale.
  python -m discprobe random --media bd --output iso/bd-random.iso   then burn it to a BD-R
  python -m discprobe geo --drive E: --media bd --bd-zones 25        a straight T^2 line over 25 zones
  python -m discprobe disexport --geo latest --sectors <sectors>     a DiscImageStudio Blu-ray preset
Timing pins the curve, the capacity and the speed. The track pitch is still the 0.3200 um prior and
the inner radius rides on a timing offset the fit cannot see, so the scale of that curve has to come
from the disc itself before a picture is burned with the preset. Do not burn a picture from a preset
made by timing alone: on one real BD-R the timing preset and a burn-verified preset for the same
media agreed to 4 um at the rim and differed by 106 turns of angle, which is a spiral of a dozen arms.

At a terminal, --drive can be left out when there is one drive, and each command ends by printing the next one.
`python -m discprobe <command> -h` shows a command's options."""
EXAMPLES = {
    "calibdisc": """\
experimental: this is what the camera-based route left behind. Burn it to check the writer and to see
the geometry of one disc; `geo --media bd` on that same disc is what a preset comes from.
examples:
  python -m discprobe calibdisc                                      the whole layer: three rings, a 12 o'clock line, a 3 o'clock tick
  python -m discprobe calibdisc --split                              half dark, half light: the edge stays countable
  python -m discprobe calibdisc --sectors 12200000 --preview p.png    a smaller image, plus a PNG of the picture""",
    "simulate": """examples:
  python -m discprobe simulate --picture my_picture.png --output sim.png
  python -m discprobe simulate --design-npy design.npy --sheet sheet.png""",
    "timing": """\
examples:
  python -m discprobe timing --drive E:                 first look at a drive, 1 to 3 minutes
  python -m discprobe timing --drive E: --speed 4x      fix the read speed
  python -m discprobe timing --drive E: --sectors 16    whole DVD ECC blocks; was cleaner on one drive
  python -m discprobe timing --drive E: --media cd      CD (default speed 1411 kB/s = 8x)

choosing --speed: lower usually means less noise, but not every drive changes speed; the
"Rotation" and "Zone" lines show what it did. It takes kB/s or a multiple (1x: DVD 1385, CD 176.4, BD 4495).
  DVD  2.4x 3324   4x 5540   8x 11080
  CD   8x 1411    16x 2822   24x 4234

This --sectors is sectors per read. Not the same as the disc capacity in disexport --sectors.""",
    "geo": """\
examples:
  python -m discprobe geo --drive E:                    DVD, fixed at 4x
  python -m discprobe geo --drive E: --speed 3324       a slower speed that timing showed to be cleaner
  python -m discprobe geo --drive E: --media cd         CD, fixed at 1411 kB/s

CD picture burned by DiscImageStudio (one audio track): the same command measures that disc itself, with
READ CD and DiscImageStudio's own origin, so the result is the ri/ro to use for this disc type. Give the
reading drive's offset if it is not 0 (HP BU20N 0, PLDS DU-8A5LH -603; check it once with a straight line):
  python -m discprobe geo --drive E: --media cd --read-offset-bytes -603

choosing --ranges: the default (3-85 % of the recorded area; 1.25-99 % on a CD audio track) suits most discs. Leave out an area that
keeps failing or sits past a speed change: the run prints the LBA it stopped at, and `info` shows
the last LBA. Widening it covers more radius, if the drive reads that far cleanly.
  python -m discprobe geo --drive E: --ranges 70000-1900000""",
    "cdprobe": """\
examples:
  python -m discprobe cdprobe --sectors 359849                        generic burn values
  python -m discprobe cdprobe --sectors 359849 --radii 24.9118 57.9317  values of a similar CD-R type

One probe disc calibrates a CD-R type. Burn the project with DiscImageStudio on a blank of that type, then
measure the burned disc with geo --media cd: its dis_equivalent is the inner and outer radius for the type.""",
    "info": """\
examples:
  python -m discprobe info --drive E:     works on a blank disc too; shows the MID or ATIP and the sector count""",
    "random": """\
examples:
  python -m discprobe random --output iso/random.iso
  python -m discprobe random --media cd --output iso/cd-random.iso

Burn it onto a blank disc (Windows: right-click the .iso, Burn disc image), then run timing on it.""",
    "edit": """\
examples:
  python -m discprobe edit my_picture.png                       place it, then save my_picture.design.json
  python -m discprobe edit my_picture.design.json               carry on with a saved design
  python -m discprobe image --geo latest --design my_picture.design.json --output iso/picture.iso

It only saves a small design file, and never touches a drive.""",
    "image": """\
examples:
  python -m discprobe image --geo latest --picture my_picture.png --output iso/picture.iso
  python -m discprobe image --geo results/geo-E-20261105-120000 --correction correction.json --picture my_picture.png
  python -m discprobe image --media cd --geo latest --along-track-frames 206 --output iso/cd-grid.iso

--geo takes a summary.json, a geo result folder, or `latest` (the newest complete real measurement).""",
    "disexport": """\
examples:
  python -m discprobe disexport --geo latest --sectors <sectors> --r-min 25.8 --r-max 54.4 --output dis_preset.json
  python -m discprobe disexport --geo latest --sectors <sectors> --install
  python -m discprobe disexport --geo latest --sectors <sectors> --correction correction.json --output dis_preset_cd.json

--sectors is the capacity of your disc: take it from `info` on a blank disc, and enter the same number in
DiscImageStudio. One user found its read-from-disc too high. Not the same as timing --sectors.
--install adds the preset to DiscImageStudio's user preset file; restart DiscImageStudio to see it.
--geo takes a summary.json, a geo result folder, `latest`, or `pick` to choose. A CD fit gives a CD preset; --media is only a check.""",
    "results": """\
examples:
  python -m discprobe results                 what has been run, newest first
  python -m discprobe results geo             only geo runs
  python -m discprobe results geo --latest    just the newest folder that can be relied on, for use in scripts
  python -m discprobe results --pick          choose a geo result: by disc and drive, then by precision or date""",
    "guide": """\
Reads the results folder, shows which steps are done and prints the next command. It does not touch the drive.""",
}


def _build_parser():
    p = _Parser(prog=guide.PROG, usage=f"{guide.PROG} <command> [options]", epilog=WORKFLOW,
                description="Measure a burned disc's spiral from read timing, then put pictures on discs. "
                            "Drive commands only read.", formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(required=True, metavar="<command>", help=argparse.SUPPRESS, prog=guide.PROG)

    from . import news
    news.add_parser(sub)
    from . import community
    community.add_parser(sub)

    from . import burner
    from . import eraser
    sp = sub.add_parser('erase', help='erase a rewritable disc (quick by default)')
    sp.add_argument('--drive', required=True)
    sp.add_argument('--full', action='store_true', help='full erase (default: quick)')
    sp.set_defaults(func=eraser.run)
    burn_zh = i18n.active() == "zh"
    sp = sub.add_parser("burn", help="刻录 ISO（独立写入路径，必须明确确认）" if burn_zh else
                        "write an ISO (separate, explicitly confirmed write path)")
    sp.add_argument("--drive", required=True)
    sp.add_argument("--iso", required=True)
    sp.add_argument("--media", choices=("dvd", "cd"), default="dvd")
    sp.add_argument("--disc-number", help="写在盘上的盘号（省略时自动编号）" if burn_zh else
                    "number written on the disc (generated when omitted)")
    sp.add_argument("--speed", type=float, help="刻录倍速；DVD 默认选最接近 8x 的支持速度，CD 默认最低速度" if burn_zh else
                    "multiple of 1x; default: DVD nearest supported to 8x, CD lowest supported")
    sp.add_argument("--no-verify", action="store_true", help="跳过刻录后的抽样回读" if burn_zh else
                    "skip automatic sampled read-back after writing")
    sp.add_argument("--yes-write", action="store_true", help="确认不可逆的刻录操作" if burn_zh else
                    "confirm irreversible writing")
    sp.add_argument("--expected-mid", help="作品批次的 MID（旧镜像可手动指定）" if burn_zh else
                    "calibrated batch MID (can be supplied for an older ISO)")
    sp.add_argument("--allow-other-batch", action="store_true", help="明确允许在不同批次的盘上刻录" if burn_zh else
                    "explicitly allow writing to a different disc batch")
    sp.add_argument('--keep-open', action='store_true', help='DVD：本次刻录后保持光盘开放' if burn_zh else 'DVD: leave disc open after this session')
    sp.add_argument('--erase', action='store_true', help='erase recorded rewritable media before burning')
    sp.add_argument('--append', action='store_true', help='DVD：追加会话并封盘，需要 --expect-start' if burn_zh else 'DVD: append and close; requires --expect-start')
    sp.add_argument('--expect-start', type=int, help='必须与当前 NWA 相等的起始 LBA' if burn_zh else 'required NWA for appended image')
    sp.add_argument("--cd-sector", choices=("mode2form1", "mode1"), default="mode2form1",
                    help="CD 扇区布局，必须与 ISO 生成时相同" if burn_zh else
                    "CD sector layout; must match the ISO generator (default: mode2form1)")
    sp.set_defaults(func=burner.run)

    from . import calibrate
    calibrate.add_parser(sub)
    from . import presets
    presets.add_parser(sub)

    # Works library adapters are separate to keep this shared parser easy to merge.
    from . import works_cli
    works_cli.add_parser(sub)
    from . import library
    library.add_parser(sub)

    from . import photo
    photo.add_parser(sub)
    from . import starter
    starter.add_parser(sub)

    sp = sub.add_parser("version", help="show core and GUI API versions and capabilities")
    sp.add_argument("--json", action="store_true", help="print version information as JSON")
    sp.set_defaults(func=cmd_version)

    sp = sub.add_parser("list", help="list optical drives")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("guide", help="show which steps are done and the next command to run")
    sp.add_argument("--media", dest="guide_media", choices=("dvd", "cd"),
                    help="which steps to show (default: what you measured last)")
    sp.set_defaults(func=cmd_guide)

    sp = sub.add_parser("menu", help="open the guided console: steps, commands and forms on one screen")
    sp.add_argument("--media", dest="menu_media", choices=("dvd", "cd", "bd"),
                    help="which disc type to start on (default: what you measured last)")
    sp.add_argument("--out", default="results", help="results directory (default: results)")
    sp.set_defaults(func=cmd_menu)

    sp = sub.add_parser("tutorial", help="walk through the whole path, from blank discs to a picture on a disc")
    sp.set_defaults(func=cmd_tutorial)

    sp = sub.add_parser("results", help="list past results, newest first")
    sp.add_argument("kind", nargs="?", help="only this kind, e.g. geo, timing, info")
    sp.add_argument("--latest", action="store_true",
                    help="print only the newest folder, skipping simulated runs, stopped geo runs and ones judged too noisy")
    sp.add_argument("--pick", action="store_true", help="choose a geo result: by disc and drive, then by precision or date")
    sp.add_argument("--sort", choices=("precision", "date"), default="precision", help="for --pick: what to sort by (default: precision)")
    sp.add_argument("--reverse", action="store_true", help="for --pick: the other way round")
    sp.add_argument("-n", dest="count", type=int, default=15, help="how many to list (default 15)")
    sp.add_argument("--out", default="results", help="results directory (default: results)")
    sp.set_defaults(func=cmd_results)

    def common(sp):
        sp.add_argument("--drive", help="drive: E: on Windows, /dev/sr0 on Linux; `list` shows them. At a terminal it can be left out "
                                        "when there is one drive")
        sp.add_argument("--sim", choices=["cav", "clv", "cav-nofua", "cav-flush", "cav-audio", "cav-readahead"],
                        help="use the simulated drive (nofua: FUA ignored; flush: FUA ignored but a "
                             "zero-length FUA read drops the cache; audio: with --media cd, a CD-DA track "
                             "as DiscImageStudio burns pictures; readahead: only following sectors are cached)")
        sp.add_argument("--sim-read-ahead-sectors", type=int, default=argparse.SUPPRESS, metavar="N",
                        help="forward cache size for cav-readahead (default 24, 0 for no cache)")
        sp.add_argument("--transport", choices=["auto", "spti", "imapi"], default="auto",
                        help="Windows-only command path: spti may need an elevated terminal; imapi (IMAPI2 "
                             "IDiscRecorder2Ex) works as a standard user; auto tries spti, then imapi")
        sp.add_argument("--seed", type=int, default=1, help="simulation seed")
        sp.add_argument("--out", default="results", help="output directory (default: results)")

    sp = sub.add_parser("info", help="dump drive and disc information")
    common(sp)
    sp.add_argument("--image", help="read disc identity from an ISO without drive access")
    sp.add_argument("--register", help="match identity against a local register JSON (read-only)")
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser('diagnose', help='save sanitized run diagnostics without photos or drive access')
    sp.add_argument('run', metavar='RUN', help='run folder or summary.json')
    from .diagnostics import run as diagnose_run
    sp.set_defaults(func=diagnose_run)

    from . import troubleshoot
    troubleshoot.arguments(sub.add_parser("troubleshoot", help=troubleshoot.HELP))

    from . import checkburn
    checkburn.add_parser(sub)

    sp = sub.add_parser("whois", help="read and check a public disc identity record")
    common(sp)
    sp.add_argument("--image", help="read disc identity from an ISO without drive access")
    sp.add_argument("--register", help="match identity against a local register JSON (read-only)")
    sp.set_defaults(func=cmd_whois)

    sp = sub.add_parser("disc", help="which disc is in the drive (read-only, quick; one JSON line)")
    common(sp)
    sp.set_defaults(func=cmd_disc)

    sp = sub.add_parser("swap", help="wait (read-only) while the disc is taken out and another put in")
    common(sp)
    sp.add_argument("--minutes", type=float, default=10, help="give up after this long")
    sp.add_argument("--ready-now", action="store_true", help="return at once if a disc is already ready")
    sp.set_defaults(func=cmd_swap)

    sp = sub.add_parser("timing", help="cache/FUA test, CAV check, sector phase measurement")
    common(sp)
    sp.add_argument("--read", choices=["auto", "read10", "read12", "readcd"], default="auto")
    sp.add_argument("--reps", type=int, default=40, help="R/X pairs per phase target")
    sp.add_argument("--period-reads", type=int, default=60, help="reads per zone in the period test")
    sp.add_argument("--targets", help="comma-separated disc fractions, default 0.15,0.35,0.55,0.75,0.95")
    sp.add_argument("--ref", type=float, default=0.05, help="reference sector as a disc fraction")
    sp.add_argument("--speed", type=_speed,
                    help="read speed in kB/s or as a multiple: 4x, or DVD 8x = 11080, 16x = 22160 "
                         "(omit to leave as is, sends SET CD SPEED otherwise)")
    sp.add_argument("--cav", action="store_true",
                    help="set the Rotational Control bit of SET CD SPEED; MMC defines it for writing, "
                         "so whether reads change is only known from the period test")
    sp.add_argument("--sectors", type=int, default=1,
                    help="sectors per measurement read, not the disc size; 16 reads one whole aligned DVD ECC block")
    sp.add_argument("--host-delay-ms", type=float, default=25.0,
                    help="random pause (0..N ms) before each timed read, so repeated reads do not all "
                         "span the same number of revolutions; should exceed one revolution")
    sp.add_argument("--evict-sectors", type=int, default=1024,
                    help="sectors read elsewhere before each measurement when the cache cannot be bypassed")
    sp.add_argument("--force", action="store_true", help="run the phase test even if the drive did not look CAV")
    sp.add_argument("--max-minutes", type=float, default=15.0, help="give up after this long (0 = no limit)")
    sp.set_defaults(func=cmd_timing)

    sp = sub.add_parser("spokes", help="generate the radial-spoke calibration pattern")
    sp.add_argument("--output", default="spokes.png")
    sp.add_argument("--radius-mm", type=float, default=58.0,
                    help="disc radius at the image edge: DiscImageStudio canvas radius (CD 57.5, DVD/BD the generation outer radius)")
    sp.add_argument("--size", type=int, default=4096, help="image size in pixels")
    sp.set_defaults(func=cmd_spokes)

    sp = sub.add_parser("scan", help="measure spoke rotation versus radius on a flatbed scan")
    sp.add_argument("image", help="scan file (PNG/TIFF; avoid JPEG)")
    sp.add_argument("--spec", required=True, help="the .spokes.json written next to the pattern")
    sp.add_argument("--dpi", type=float, help="scan resolution if the file does not record it")
    sp.add_argument("--centre", help="approximate disc centre X,Y in pixels if detection fails")
    sp.add_argument("--r-min", type=float, default=20.0)
    sp.add_argument("--r-max", type=float, default=59.0)
    sp.add_argument("--out", default="results")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("rings", help="write the DVD texture-ring test ISO (one recorded byte per ring)")
    sp.add_argument("--geo", help="geo run for measured ring geometry and its accepted photo L")
    sp.add_argument("--no-photo-l", action="store_true", help="do not apply the run's photo L")
    sp.add_argument("--output", default="rings.iso")
    sp.add_argument("--textures", default="A5,B9,66,64,E4,92,RND",
                    help="scrambled-domain bytes in hex, or RND; must include A5 and 92")
    sp.add_argument("--groups", type=int, default=3, help="repeats of the full texture set, inner to outer")
    sp.add_argument("--ring-width-mm", type=float, default=1.4)
    sp.add_argument("--start-mm", type=float, default=25.0, help="radius where the first ring starts")
    sp.add_argument("--filler", default="92", help="texture between the data start and the first ring")
    sp.add_argument("--r0-mm", type=float, default=24.0, help="nominal data start radius for placing rings")
    sp.add_argument("--pitch-um", type=float, default=0.74)
    sp.add_argument("--bit-nm", type=float, default=133.3)
    sp.add_argument("--describe", action="store_true", help="print the layout without writing")
    sp.set_defaults(func=cmd_rings)

    sp = sub.add_parser("ringscan", help="measure texture brightness on scans of the ring disc")
    sp.add_argument("images", nargs="+", help="one or more scans (PNG/TIFF, no auto adjustments); "
                                              "rotate the disc between scans for repeats")
    sp.add_argument("--layout", required=True, help="the .rings.json written next to the ISO")
    sp.add_argument("--refs", help="dark,bright references (DVD A5,92; CD 0D,AA) defining levels 0 and 1; "
                                                    "use the darkest and brightest textures the scan shows")
    sp.add_argument("--dpi", type=float, help="scan resolution if the file does not record it")
    sp.add_argument("--centre", help="approximate disc centre X,Y in pixels if detection fails")
    sp.add_argument("--out", default="results")
    sp.set_defaults(func=cmd_ringscan)

    sp = sub.add_parser("calib", help="write a multi-hypothesis calibration ISO (bracketing disc, or refinement disc)")
    sp.add_argument("--output", default="cal.iso")
    sp.add_argument("--refine-from", help="summary.json of a calscan run: write the refinement disc, every band "
                                          "drawn with that fit")
    sp.add_argument("--s-range", type=float, default=0.012, help="largest local-rate offset tried, e.g. 0.012 = 1.2 %%")
    sp.add_argument("--s-step", type=float, default=0.002)
    sp.add_argument("--groups", type=int, help="repeats of the hypothesis set (default 3; 20 for refinement)")
    sp.add_argument("--start-mm", type=float, default=25.0)
    sp.add_argument("--end-mm", type=float, default=57.0)
    sp.add_argument("--guard-mm", type=float, default=0.2)
    sp.add_argument("--r0-mm", type=float, default=24.0, help="centre geometry of the sweep")
    sp.add_argument("--pitch-um", type=float, default=0.74)
    sp.add_argument("--bit-nm", type=float, default=133.3)
    sp.add_argument("--describe", action="store_true", help="print the layout without writing")
    sp.set_defaults(func=cmd_calib)

    sp = sub.add_parser("calscan", help="fit the disc geometry from a scan of a calibration disc")
    sp.add_argument("image", help="scan (PNG/TIFF, grey or colour, no auto adjustments)")
    sp.add_argument("--layout", required=True, help="the .cal.json written next to the ISO")
    sp.add_argument("--dpi", type=float)
    sp.add_argument("--centre", help="approximate disc centre X,Y in pixels if detection fails")
    sp.add_argument("--out", default="results")
    sp.set_defaults(func=cmd_calscan)

    sp = sub.add_parser("geo", help="measure the spiral geometry of a burned DVD or CD from read timing (ladder)")
    common(sp)
    from .read_completion import HELP as completion_help, REFIT_HELP, argument as completion_argument
    sp.add_argument('--completion-sectors', type=completion_argument, help=completion_help)
    sp.add_argument('--reapply', dest='refit', metavar='GEO', help=REFIT_HELP)
    sp.add_argument('--resume', metavar='GEO', help='read missing radii on the same disc using a saved geometry run')
    sp.add_argument('--json', dest='json_events', action='store_true',
                    help='write live geometry and progress events as JSON lines to stdout')
    sp.add_argument("--speed", type=_speed, default=5540,
                    help="read speed to fix, in kB/s or as a multiple like 4x (default 4x = 5540; CD 8x = 1411), "
                         "or keep to send no speed command and leave the drive as it is")
    sp.add_argument("--ranges", help="readable LBA ranges a-b,c-d (default 3-85 %% of the recorded area); see below")
    sp.add_argument("--rings-layout", help="texture-ring layout file: use only the rings of --texture")
    sp.add_argument("--texture", default="RND")
    sp.add_argument("--margin-sectors", type=int, default=3000, help="kept away from ring edges")
    sp.add_argument("--ref-lba", type=int)
    sp.add_argument("--reps", type=int, default=24, help="reference/target read pairs per rung")
    sp.add_argument("--sectors", type=int, default=1,
                    help="sectors per measurement read, not the disc size: 1, or on a DVD 16 for one whole ECC block")
    sp.add_argument("--max-targets", type=int, default=22)
    sp.add_argument("--host-delay-ms", type=float, default=25.0)
    sp.add_argument("--r0-mm", type=float, default=24.0, help="prior geometry (loose)")
    sp.add_argument("--pitch-um", type=float, default=0.74)
    sp.add_argument("--bit-nm", type=float, default=133.3)
    sp.add_argument('--no-auto-correction', action='store_true',
                    help='disable variable-pitch prediction and automatic repeated angle probes')
    sp.add_argument("--chi2-abort", type=float, default=25.0,
                    help="constant-pitch abort limit (default 25); variable pitch is followed automatically "
                         "unless --no-auto-correction is given; whole-turn checks remain active")
    sp.add_argument("--read-offset-bytes", type=float, default=0.0,
                    help="CD audio track only: where this drive's READ CD completes, in bytes before the end of "
                         "the sector in the burned audio stream (HP BU20N 0, PLDS DU-8A5LH -603)")
    sp.add_argument("--cd-clv", action="store_true",
                    help="experimental CD period fit; requires --linear-mm-s or explicit --pitch-um; no calibrated angle map")
    sp.add_argument("--linear-mm-s", type=float,
                    help="CLV fit: independently known linear speed in mm/s. With it the fit gives the "
                         "pitch; without it the pitch is an anchor and only the ratio stays known")
    sp.add_argument("--bd-zones", "--clv-zones", type=int,
                    help="CLV fit: how many zones to time, spread evenly from 5%% to 95%% of the disc "
                         "(default 9). Two numbers come out of the line, so nine zones already pin them; "
                         "more zones buy a better check that the line is straight, which is what tells a "
                         "clean CLV disc from one that changes speed part way")
    sp.add_argument("--fit-offset", action="store_true",
                    help="CLV fit: fit a constant offset in the period as well, which is the only way to "
                         "separate 'this disc really starts further out than 24.0 mm' from 'every period "
                         "carries a fixed few hundred microseconds'. Needs five zones or more")
    sp.set_defaults(func=cmd_geo)

    sp = sub.add_parser("edit", help="place a picture on the disc at the terminal, and save a design for image --design")
    sp.add_argument("file", help="a picture, or a design file saved earlier")
    sp.add_argument("--output", help="the design file to save (default: the picture's name + .design.json, here)")
    sp.add_argument("--media", choices=("dvd", "cd"), default="dvd", help="which disc to show the drawable part of")
    sp.add_argument("--r-max", type=float, default=56.0, help="outer radius of the drawing, as in image")
    sp.set_defaults(func=cmd_edit)

    sp = sub.add_parser("simulate", help="predict a disc view from a design (a model, not a photo)")
    source = sp.add_mutually_exclusive_group(required=True)
    source.add_argument("--picture", help="greyscale picture to threshold instead of the grid test")
    source.add_argument("--design", help="a design file saved by edit")
    source.add_argument("--work", help="an editor work document to compose and simulate")
    source.add_argument("--design-npy", help="prepared boolean design (True = dark), 6000 x 6000 cells of 0.02 mm, data-side view")
    source.add_argument("--random-label-image", help="random label .image.json: paper view including geometry error")
    sp.add_argument("--actual-geo", help="actual DVD geo summary for the random label preview (default: written geometry)")
    sp.add_argument("--diameter-mm", type=float, default=116.0, help="the picture's longer side on the disc, in mm; it keeps its shape")
    sp.add_argument("--dark", default="A5", help="dark texture: one hexadecimal byte")
    sp.add_argument("--light", default="B9", help="light texture: one hexadecimal byte, or bands to choose by viewing angle as on the figures disc")
    sp.add_argument("--rotate", type=float, default=0, help="disc rotation in degrees for the output view")
    sp.add_argument("--camera", type=float, nargs=3, default=(0, 70, 330), metavar=("X", "Y", "Z"), help="camera position in mm")
    sp.add_argument("--flash", type=float, nargs=3, default=(-43.66, 89.79, 330), metavar=("X", "Y", "Z"), help="flash position in mm")
    sp.add_argument("--output", help="save one predicted view as PNG")
    sp.add_argument("--sheet", help="save a 12-tile prediction sheet as PNG")
    sp.add_argument("--size", type=int, default=420, help="side of a tile in pixels")
    sp.set_defaults(func=cmd_simulate)

    sp = sub.add_parser("template", help="export a batch-sized drawing template and material swatches")
    sp.add_argument("--geo", required=True, help="geo summary/folder, latest, or DiscImageStudio preset JSON")
    sp.add_argument("--media", choices=("dvd", "cd", "bd"), help="check geometry media (inferred by default)")
    sp.add_argument("--sectors", type=int, help="written sector count; default: capacity recorded in geometry")
    sizes = sp.add_mutually_exclusive_group()
    sizes.add_argument("--size", type=int, default=4096, help="legacy guide side in pixels (256..8192)")
    sizes.add_argument("--grid", type=int, choices=(5, 10, 20), help="grid pitch in µm for 120 mm canvas and guide PNGs")
    sp.add_argument("--out", default="disc-template", help="output directory")
    sp.add_argument("--preset-id", help="select a preset ID when the JSON contains several")
    sp.add_argument("--pose", nargs="?", const="default", help="approximate DVD first-order layer: default or cx,cy,cz,lx,ly,lz in mm")
    sp.add_argument("--batch", help="batch name or MID for grid template filenames")
    sp.add_argument("--rotate", type=float, default=0, help="grid template disc rotation in degrees counterclockwise")
    sp.add_argument("--delta-scale", type=float, default=1, help="scale DVD diffraction for grid template guides")
    sp.set_defaults(func=cmd_template)
    sp = sub.add_parser("compose", help="compose an editor work document into material labels (no drive access)")
    sp.add_argument("work", help="versioned work JSON saved by the page")
    sp.add_argument("--out", required=True, help="output uint8 design.npy; texture order saved beside it")
    sp.set_defaults(func=cmd_compose)

    sp = sub.add_parser('colour-design', help='map a colour picture to DVD textures for a phone and shooting height')
    sp.add_argument('image')
    sp.add_argument('--phone', required=True, help='phone ID, e.g. iphone17pro or custom')
    sp.add_argument('--height', required=True, type=float, help='lens height above the table, cm')
    sp.add_argument('--flash-mm', type=float, help='flash-to-lens distance for a custom phone')
    sp.add_argument('--materials', help='override the bundled material set with a JSON file containing texture specs')
    sp.add_argument('--dither', choices=('ordered', 'nearest'), default='ordered')
    sp.add_argument('--mapping', choices=('perceptual', 'vivid'), default='perceptual',
                    help='vivid favours brighter textures with a fitted table (default: perceptual)')
    sp.add_argument('--fit', choices=('disc', 'ring'), default='disc', help='fill the disc or fit the picture above the hub')
    sp.add_argument('--no-arrow', action='store_true', help="omit the direction arrow at 12 o'clock (added by default)")
    sp.add_argument('-o', '--out', required=True, help='work JSON')
    sp.add_argument('--preview', help='write the model prediction as PNG')
    sp.set_defaults(func=cmd_colour_design)

    from . import gratingcard_cli
    gratingcard_cli.add_parser(sub)

    from . import discfiles
    sp = sub.add_parser('files-layout', help='plan DVD files and picture annuli as JSON (no drive access)')
    discfiles.add_arguments(sp, layout_only=True)
    sp.add_argument('--geo', help='measured DVD geometry; omit for a nominal-radius guide')
    sp.set_defaults(func=discfiles.command)

    sp = sub.add_parser("image", help="write a picture ISO placed with a measured geometry (grid test by default)")
    discfiles.add_arguments(sp)
    sp.add_argument("--no-photo-l", action="store_true", help="do not apply the run's photo L")
    sp.add_argument("--reading-drive", help="check the photo against this specific drive identity (no drive access)")
    sp.add_argument("--geo", required=True, help="summary.json of a geo run, its folder, latest, or pick to choose")
    sp.add_argument("--output", default="iso/grid.iso")
    sp.add_argument("--picture", help="greyscale picture to threshold instead of the grid test")
    sp.add_argument("--design", help="a design file saved by edit, instead of --picture")
    sp.add_argument("--design-npy", help="prepared boolean design (True = dark), data-side view, spanning the 120 mm disc: "
                    "6000 x 6000 (20 um cells), 12000 x 12000 (10 um) or 24000 x 24000 (5 um)")
    sp.add_argument("--cell-um", type=int, choices=(20, 10, 5), help="cell size of the drawing in um "
                    "(default 20). At 10 / 5 um, DVD and BD are finer both along the track and radially; "
                    "CD stays about 80 um along the track and is finer only radially. "
                    "Coloured textures need broad areas: a single 5 um cell cannot show colour. "
                    "With --design-npy it must match the array, which sets it anyway")
    sp.add_argument("--diameter-mm", type=float, default=116.0, help="the picture's longer side on the disc, in mm; it keeps its shape")
    from .coverage import IMAGE_OUTER_MM
    sp.add_argument("--r-max", type=float, default=IMAGE_OUTER_MM, help="outer radius of the drawing")
    sp.add_argument("--start-lba", type=int, default=0,
                    help="DVD: write only from this sector on, to append to a disc already written up to it "
                         "(`info` shows the next writable address)")
    sp.add_argument("--random-below-mm", type=float, default=0.0,
                    help="DVD: random data inside this radius, the picture outside it (25 helps a drive that "
                         "fails to write a picture from the first sector)")
    sp.add_argument("--line-mm", type=float, default=0.3, help="grid line width")
    sp.add_argument("--correction", help="angle-correction file (phi(r) measured on a burned grid)")
    sp.add_argument("--along-track-frames", type=float, default=0.0,
                    help="CD: frames the read completion lies beyond the timing model, measured on a burned grid")
    sp.add_argument("--dark", default="A5")
    sp.add_argument("--light", default="B9", help="light texture (B9 scanned brightest on Ritek F1)")
    sp.add_argument("--textures", nargs="+", help="for a label design (uint8): one texture per label, "
                    "e.g. A5 92 8B00 RND MIX:92,4F")
    sp.set_defaults(func=cmd_image)

    sp = sub.add_parser("tiles", help="write a self-locating texture palette target (IDs + swatches in every tile)")
    sp.add_argument("--geo", required=True, help="summary.json of a geo run, its folder, latest, or pick to choose")
    sp.add_argument("--output", default="iso/tiles.iso")
    sp.add_argument("--palette", nargs="+", default=list(DEFAULT_PALETTE),
                    help="up to 9 textures: a byte (A5), a repeated sequence (8B00), RND, or MIX:92,4F")
    sp.add_argument("--correction", help="angle-correction file")
    sp.add_argument("--ring-edges", type=float, nargs="+", default=[25.0, 33.0, 41.0, 49.0, 57.0],
                    help="radii (mm) separating the tile rings")
    sp.add_argument("--tile-mm", type=float, default=8.0, help="tile size along the arc")
    sp.add_argument("--cols", type=int, default=7, help="cell columns per tile (4 hold the ID, the rest swatches)")
    sp.add_argument("--scale", type=float, nargs=2, metavar=("R0", "R1"), help="add an angle scale band (mm)")
    sp.add_argument("--gap-mm", type=float, default=0.5, help="background gap between tiles")
    sp.add_argument("--shuffle", type=int, metavar="SEED",
                    help="give every tile its own random swatch order (decouples texture from position)")
    sp.set_defaults(func=cmd_tiles)

    sp = sub.add_parser("beacons", help="write the beacon target (tiles readable from one photo, no whole-disc fit)")
    sp.add_argument("--geo", required=True, help="summary.json of a geo run, its folder, latest, or pick to choose")
    sp.add_argument("--output", default="iso/beacons.iso")
    sp.add_argument("--correction", help="angle-correction file")
    sp.set_defaults(func=cmd_beacons)

    sp = sub.add_parser("tilescan", help="read IDs and swatch levels from flatbed scans of the tile palette target")
    sp.add_argument("scans", nargs="+", help="scan images (PNG/TIFF/JPEG)")
    sp.add_argument("--layout", default="iso/tiles.tiles.json", help="layout file written by the tiles command")
    sp.add_argument("--dpi", type=float, default=600.0)
    sp.add_argument("--output-dir", default="results/tilescan")
    sp.set_defaults(func=cmd_tilescan)

    sp = sub.add_parser("gridscan", help="measure line straightness on scans of the burned grid test")
    sp.add_argument("images", nargs="+")
    sp.add_argument("--dpi", type=float, default=600.0)
    sp.add_argument("--r-max", type=float, default=56.0, help="must match the image command")
    sp.add_argument("--line-mm", type=float, default=0.3, help="must match the image command")
    sp.add_argument("--auto-mirror", action="store_true", help="let the (weak) mirror test decide orientation")
    sp.add_argument("--out", default="results")
    sp.set_defaults(func=cmd_gridscan)

    sp = sub.add_parser("curve-edit", help="refit assisted phi(r) edits and independently validate before saving")
    sp.add_argument("--run", required=True, help="geo run folder with correction.json and probes.json")
    edits = sp.add_mutually_exclusive_group()
    edits.add_argument("--edit", help="curve-edit v1 JSON file; omit to get the automatic initial document")
    edits.add_argument("--edit-json", help="inline curve-edit v1 JSON, for API clients")
    sp.add_argument("--save", action="store_true", help="save only after fresh independent validation")
    sp.set_defaults(func=cmd_curve_edit)

    sp = sub.add_parser("correction", help="fit an angle-correction curve from gridscan phi.csv files")
    sp.add_argument("phi", nargs="+", help="phi.csv files written by gridscan")
    sp.add_argument("--output", default="angle_correction.json")
    sp.add_argument("--degree", type=int, default=4)
    sp.add_argument("--geo", help="summary.json of the geo run the grid disc was burned with (recorded only)")
    sp.add_argument("--base", help="the correction file the grid disc was burned with: the scans show only what it "
                                   "left, so the output is that plus what they measure")
    sp.set_defaults(func=cmd_correction)

    sp = sub.add_parser("disexport", help="fit a measurement as a DiscImageStudio preset: a DVD/CD angle map (cubic pitch), or a Blu-ray T^2 line (constant pitch)")
    sp.add_argument('--completion-sectors', type=completion_argument, help=completion_help)
    sp.add_argument("--geo", required=True, help="summary.json of a geo run, its folder, latest, or pick to choose; "
                                                    "a CD fit gives a CD preset")
    sp.add_argument("--correction", help="angle-correction file from the correction command")
    sp.add_argument("--sectors", type=int, help="the disc's capacity, not how much was burned (`info` on a blank disc prints it); required")
    sp.add_argument("--r-min", type=float, help="fit range: use the measured span (DVD default 25.8, CD the span geo measured)")
    sp.add_argument("--r-max", type=float, help="DVD default 54.4, CD the span geo measured")
    sp.add_argument("--along-track-frames", type=float, default=0,
                    help="CD only: along-track constant in frames, as in image --along-track-frames")
    sp.add_argument("--usable-sectors", type=int,
                    help="Blu-ray only: sectors a project may fill; default 2 MiB short of the disc so a burner "
                         "still has room for its lead-out, 0 for the whole disc")
    sp.add_argument("--pullback-isa0", action="store_true",
                    help="Blu-ray only: when --sectors is larger than the disc the run measured, put the "
                         "difference in front of sector 0 instead of behind the last one, which is where an "
                         "unspared BD-R starts")
    sp.add_argument("--twist-deg", type=float,
                    help="Blu-ray only: how far the picture came out twisted, in degrees, as seen on a dial "
                         "burn (a radial line drawn at 12 o'clock ending at 1 o'clock is 30 degrees). The "
                         "pitch that implies is folded into the two radii, which is the only place a preset "
                         "can carry it")
    sp.add_argument("--twist-at-mm", type=float,
                    help="with --twist-deg: the radius where the angle was read (default: the outer radius). "
                         "Read it off a ring if the picture only has to close there")
    sp.add_argument("--id", help="the preset id in DiscImageStudio (default: discprobe-cd, discprobe-dvd-r, "
                                 "discprobe-bd-re or discprobe-bd); an id already in the file is updated only "
                                 "with --replace when its values differ, and a built-in preset's id overrides "
                                 "the built-in for every disc it is meant for")
    sp.add_argument("--name", help="the name DiscImageStudio lists the preset under (default: the disc type plus "
                                   "'drive-timing calibration'); a Blu-ray export without --install names its file "
                                   "after it too")
    sp.add_argument("--output", help="the preset file to write (default dis_preset.json; with --install, only if you name one)")
    sp.add_argument("--install", action="store_true",
                    help="also add the preset to DiscImageStudio's user preset file (Windows; created when missing; "
                         "restart DiscImageStudio afterwards)")
    sp.add_argument("--dis-presets", metavar="PATH",
                    help="with --install: the disc-presets.json to write; default "
                         "%%LOCALAPPDATA%%\\DiscImageStudio\\disc-presets.json")
    sp.add_argument("--replace", action="store_true",
                    help="with --install: overwrite an existing preset with the same --id but different values")
    sp.add_argument("--force", action="store_true",
                    help="write the preset even from a run the quality checks refuse (to inspect it, not to burn with)")
    sp.set_defaults(func=cmd_disexport)

    sp = sub.add_parser("cdprobe", help="write a DiscImageStudio project and pattern for a CD probe disc")
    sp.add_argument("--sectors", type=int, required=True,
                    help="capacity of the blank CD-R (`info` prints it); the project's sector count")
    sp.add_argument("--radii", type=float, nargs=2, metavar=("RI", "RO"),
                    help="burn values in mm (default: inner 24.92 and the outer radius for a 1.4865 um pitch); "
                         "close values keep the pattern readable, the measurement does not depend on them")
    sp.add_argument("--output", help="project file; the pattern goes next to it as .png "
                                     "(default dis/cd-probe-<sectors>.discproj)")
    sp.add_argument("--name", help="project name in DiscImageStudio (default: the file name)")
    sp.add_argument("--size", type=int, default=4096, help="pattern size in pixels")
    sp.add_argument("--no-gauge", action="store_true", help="leave out the inverted half band (twist gauge)")
    sp.add_argument("--force", action="store_true", help="overwrite existing files")
    sp.set_defaults(func=cmd_cdprobe)

    sp = sub.add_parser("random", help="write a random-data ISO for full-disc timing calibration")
    sp.add_argument("--output", default="iso/random.iso")
    sp.add_argument("--sectors", type=int, default=2295104, help="how much to burn, not the disc size; it has to fit on the blank")
    sp.add_argument("--seed", type=int, default=1)
    sp.add_argument("--label", metavar="TEXT", help="DVD: pending ASCII label; stop random data at 50 mm, burn --keep-open then geo and label. With --geo, write the measured label in one burn (default nearest 8x)")
    sp.add_argument('--geo', help='same-batch DVD geo folder or summary.json for a one-burn label')
    sp.set_defaults(func=cmd_random)

    sp = sub.add_parser('label', help='build an appended DVD label session using measured geometry')
    sp.add_argument('--geo', required=True, help='DVD geo folder or summary.json')
    sp.add_argument('--text', required=True, help='printable ASCII label text')
    sp.add_argument('--output', default='iso/label.iso', help='appended session ISO output')
    sp.add_argument('--drive', help='read current DVD NWA from this drive (no writing)')
    sp.add_argument('--start-lba', type=int, help='explicit NWA for offline construction')
    sp.add_argument('--sectors', type=int, default=2295104, help="DVD mapping end in sectors; default is the random image length, not the blank's writable capacity")
    sp.set_defaults(func=cmd_label)

    sp = sub.add_parser("checkdisc", help="write the experimental DVD photo check disc using measured geometry")
    sp.add_argument("--geo", required=True, help="DVD geo run folder or summary.json")
    sp.add_argument("--output", help="ISO output (default: iso/check-<stamp>.iso)")
    sp.add_argument("--sectors", type=int, help="sector count (default: geo setup.last_lba + 1)")
    sp.add_argument("--disc-code", dest="disc_id_code", help="disc code for the work ISO record")
    sp.set_defaults(func=cmd_checkdisc)

    sp = sub.add_parser("calibdisc", help="write one Blu-ray that both times itself and shows its own twist")
    sp.add_argument("--output", default="iso/bd-calib.iso")
    sp.add_argument("--sectors", type=int, default=12_200_000,
                    help="the blank's capacity less the lead-out a burner needs to close the disc")
    sp.add_argument("--r0-mm", type=float, default=24.04,
                    help="the inner radius the picture is laid out for (the standard's 24.0 mm)")
    sp.add_argument("--pitch-um", type=float, default=0.32,
                    help="the track pitch the picture is laid out with (the format's 0.3200 um)")
    sp.add_argument("--rings", default="26,40,55",
                    help="radii of the rings that make the radius scale readable, in mm")
    sp.add_argument("--preview", default="",
                    help="also save the picture as a PNG, for burning it with a picture disc tool instead")
    sp.add_argument("--split", action="store_true",
                    help="half the disc dark and half light instead of rings and a line: the edge "
                         "survives a wrong preset as a handful of arms, where a thin line does not")
    sp.set_defaults(func=cmd_calibdisc)

    sp = sub.add_parser("webui", help="serve the web GUI backend")
    from . import web_instance
    sp.add_argument("--open", dest="open_browser", action="store_true", help="open the lobby in the default browser")
    sp.add_argument("--gui", metavar="PATH", help="GUI folder containing gui.json (default: bundled GUI)")
    sp.add_argument("--port", type=int, default=web_instance.DEFAULT_PORT,
                    help="preferred HTTP port (default: 8765; uses a free port if occupied)")
    sp.add_argument("--lan", action="store_true", help="accepted for compatibility; no-op (LAN is on by default)")
    sp.add_argument("--local-only", action="store_true", help="listen only on 127.0.0.1; disable LAN phone access")
    sp.add_argument("--no-drives", action="store_true", help="offline design session; do not enumerate drives (or DISC_PROBE_NO_DRIVES=1)")
    sp.add_argument("--new-instance", action="store_true", help="start a separate service without replacing the existing instance")
    sp.add_argument("--media", choices=("dvd", "cd", "bd"), default="dvd", help="disc type")
    sp.add_argument("--out", default="results", help="results directory (default: results)")
    from .webui import run as run_webui
    sp.set_defaults(func=run_webui)
    lifecycle = sp.add_subparsers(dest="webui_action", metavar="[status|stop]")
    status_help = i18n.tr("show the running web service and optical-drive lock holders")
    control = lifecycle.add_parser("status", help=status_help, description=status_help)
    control.add_argument("--json", action="store_true", help="print the service and drive status as JSON")
    control.set_defaults(func=web_instance.status)
    i18n.localize_parser(control)
    stop_help = i18n.tr("stop the web service after its tasks finish")
    control = lifecycle.add_parser("stop", help=stop_help, description=stop_help)
    control.add_argument("--force", action="store_true", help="stop active tasks only when no disc write is in progress")
    control.set_defaults(func=web_instance.stop)
    i18n.localize_parser(control)

    sp = sub.add_parser("selftest", help="parser checks and end-to-end runs on the simulated drive and a synthetic scan")
    sp.set_defaults(func=cmd_selftest)

    from . import texlib
    texlib.add_parser(sub)
    for name in ('simulate','image','tiles','compose','colour-design','rings','webui'):
        sub.choices[name].add_argument('--texlib', help='read-only texture library directory (otherwise DISCPROBE_TEXLIB)')
    for name in ('simulate','compose','colour-design','webui'):
        sub.choices[name].add_argument('--table', help='override the bundled colour-picture table with an NPZ file')
    for name in ('compose', 'image', 'simulate', 'webui'):
        sub.choices[name].add_argument('--ladder-model', default=None,
                                       help='spatial-ladder calibration model (.npz or DiscColorStudio .json; otherwise DISCPROBE_LADDER_MODEL)')
    sub.choices['image'].add_argument('--ladder-field', default=None,
                                      help='solved spatial-ladder band field (.ladder.npz; auto-detected from .textures.json if present)')
    sub.choices['webui'].add_argument('--materials', help='override the bundled colour-picture material set with JSON')

    # Add media only to commands with an implemented CD path. Existing DVD
    # defaults are retained verbatim; explicit CD options override CD defaults.
    cd_defaults = {
        "rings": dict(output="iso/cd-rings.iso", textures="0D,AA,10,63,RND", filler="AA",
                      r0_mm=25.0, pitch_um=1.6, start_mm=26.0, ring_width_mm=2.0),
        "random": dict(output="iso/cd-random.iso", sectors=359600),  # IMAPI needs room to close the disc
        "geo": dict(r0_mm=25.0, pitch_um=1.6, speed=1411, reps=32, max_targets=36, host_delay_ms=35.0),
        "timing": dict(speed=1411, host_delay_ms=35.0),  # a turn takes about 29 ms at this speed
        "image": dict(output="iso/cd-grid.iso", dark="0D", light="AA", line_mm=0.6),
        "tiles": dict(output="iso/cd-tiles.iso", palette=["0D", "AA", "10", "63", "RND", "0DAA", "00FF", "1063", "0D10AA"]),
        "gridscan": dict(line_mm=0.6),
    }
    # Blu-ray is read at a constant linear speed, so `geo` measures it by period against LBA
    # instead of by angle. Only the commands with a CLV path take --media bd.
    bd_defaults = {
        "geo": dict(r0_mm=24.0, pitch_um=0.32, bit_nm=74.5, speed=8990, reps=24, max_targets=9,
                    host_delay_ms=35.0),
        "timing": dict(speed=8990, host_delay_ms=35.0),
        # A blank BD-R reports no capacity and has nothing to read, so a Blu-ray calibration
        # starts the same way the DVD one does: fill a disc with ordinary data, then time it.
        "random": dict(output="iso/bd-random.iso", sectors=12_219_392),
    }
    for name in cd_defaults:
        choices = ("dvd", "cd", "bd") if name in bd_defaults else ("dvd", "cd")
        sub.choices[name].add_argument("--media", choices=choices, default="dvd",
                                       help="disc type; cd also switches the defaults to CD values, bd to Blu-ray "
                                            "(default: dvd)")
    sub.choices["disexport"].add_argument("--media", choices=("dvd", "cd", "bd"),
                                          help="check that --geo measured this disc type; the fit decides the preset "
                                               "(a CLV run gives a Blu-ray preset, in print or with --install)")
    for name in ("rings", "image", "tiles"):
        sub.choices[name].add_argument(
            "--cd-sector", choices=("mode2form1", "mode1"), default="mode2form1",
            help="CD only: sector layout the burner writes; IMAPI2 data burns are Mode 2 Form 1 "
                 "(user data from byte 24), so textures are pre-scrambled for that unless you burn Mode 1")
    # Each command's help names what it does, and the top level lists the commands in workflow order.
    from .works_link import add_options as add_work_options
    add_work_options(sub)
    for name in ('image', 'tiles', 'beacons', 'disexport'):
        sub.choices[name].add_argument('--allow-unvalidated-correction', action='store_true',
            help='允许使用未通过独立校验的角度修正 / Allow an angle correction that failed independent validation')
    tr = i18n.tr
    for name in ("image", "random", "calib", "calibdisc", "burn", "files-layout"):
        sub.choices[name].add_argument("--disc-id", action="store_true",
            help="write a public disc identity record (default: off)")
        sub.choices[name].add_argument("--disc-id-code", "--disc-code", dest="disc_id_code",
            help="consent to disc identity and set its disc code, e.g. KOI-A 3-05")
    helps = {a.dest: tr(a.help) for a in sub._choices_actions}
    for name, parser in sub.choices.items():
        parser.description = helps[name]
        parser.epilog = i18n.block(name, EXAMPLES.get(name, parser.epilog))
        if sys.platform == "linux" and parser.epilog:
            parser.epilog = parser.epilog.replace("--drive E:", "--drive /dev/sr0").replace("geo-E-", "geo-sr0-")
            if name == "random":
                parser.epilog = "\n".join(parser.epilog.splitlines()[:-1] + [*map(i18n.tr, guide.burn_steps("iso/random.iso")), i18n.tr("Then run timing on it.")])
        parser.formatter_class = argparse.RawDescriptionHelpFormatter
        i18n.localize_parser(parser)
    p.description = tr(p.description) + "\n\n" + "\n\n".join(
        f"{tr(title)}:\n" + "\n".join(f"  {name:11s} {helps[name]}" for name in names) for title, names in COMMAND_GROUPS)
    p.epilog = i18n.block("workflow", p.epilog)
    if sys.platform == "linux":
        p.epilog = p.epilog.replace("--drive E:", "--drive /dev/sr0")
    if ui.term().interactive:   # scripts read the help as it always was
        p.epilog += "\n\n" + (LANG_NOTE_ZH if i18n.active() == "zh" else LANG_NOTE)
    i18n.localize_parser(p)
    return p, sub, {"cd": cd_defaults, "bd": bd_defaults}


def _main(argv=None):
    p, sub, media_defaults = _build_parser()
    cd_defaults, bd_defaults = media_defaults["cd"], media_defaults["bd"]
    raw_args = list(sys.argv[1:] if argv is None else argv)
    _Parser.argv, _Parser.commands = raw_args, sub.choices
    if not raw_args and ui.term().interactive:
        args = argparse.Namespace(func=cmd_menu, menu_media=None, out="results")
        return args.func(args)
    args = p.parse_args(argv)
    if getattr(args, "cd_clv", False):
        args.cd_clv_pitch_explicit = any("--pitch-um".startswith(a.split("=")[0])
                                        for a in raw_args if a.startswith("--"))
    if raw_args[:1] == ["burn"]:
        return args.func(args)  # Write speeds have their own units and safety checks.
    if getattr(args, "rings", None) and isinstance(args.rings, str):
        try:
            args.rings_list = [float(x) for x in args.rings.replace(",", " ").split()]
        except ValueError:
            p.error(f"--rings wants radii in mm, not {args.rings!r}")
    media = getattr(args, "media", "dvd")
    if media == "cd":
        from .cd import BIT_NM, set_sector_layout
        if hasattr(args, "cd_sector"):
            set_sector_layout(args.cd_sector)
        name = raw_args[0]
        defaults = cd_defaults.get(name, {}).copy()
        if name in ("rings", "geo"):
            defaults["bit_nm"] = BIT_NM
        # argparse accepted these, so a shortened option such as --sp is a prefix of exactly one flag.
        supplied = {a.split("=")[0] for a in raw_args if a.startswith("--") and len(a) > 2}
        for key, value in defaults.items():
            if not any(("--" + key.replace("_", "-")).startswith(given) for given in supplied):
                setattr(args, key, value)
    elif media == "bd":
        defaults = bd_defaults.get(raw_args[0], {}).copy()
        supplied = {a.split("=")[0] for a in raw_args if a.startswith("--") and len(a) > 2}
        for key, value in defaults.items():
            if not any(("--" + key.replace("_", "-")).startswith(given) for given in supplied):
                setattr(args, key, value)
    if isinstance(getattr(args, "speed", None), _SpeedX):
        one_x = {"cd": 176.4, "bd": 4495}.get(media, 1385)
        multiple = float(args.speed)
        args.speed = _SpeedKbs(round(multiple * one_x))
        args.speed.multiple = multiple
        ui.say(f"--speed is {args.speed} kB/s", "dim")
    elif getattr(args, "speed", None) and args.speed < 100:
        ui.say(f"Note: --speed is in kB/s, so {args.speed} is very slow. For a multiple, write {args.speed}x.", "yellow")
    if raw_args[0] in {"image", "random", "rings", "calib", "tiles", "beacons", "calibdisc", "disexport", "cdprobe", "spokes"}:
        print(i18n.tr("Preparing the design and image data; this may take a few seconds..."), flush=True)
    try:
        if raw_args[0] != 'webui' and getattr(args,'texlib',None):
            from .texlib import configure
            configure(args.texlib)
        if raw_args[0] in ('simulate','image','tiles','rings'):
            from .texlib import resolve
            for key in ('dark','light','filler'):
                if hasattr(args,key):setattr(args,key,resolve(getattr(args,key)))
            for key in ('textures','palette'):
                value=getattr(args,key,None)
                if value:
                    setattr(args,key,','.join(resolve(v) for v in value.split(',')) if isinstance(value,str) else [resolve(v) for v in value])
        if raw_args[0] in ('calibrate', 'timing', 'geo') and not args.sim and not getattr(args, 'geo', None):
            from .measurement_jobs import track
            with track(args.out, media):
                args.func(args)
        else:
            args.func(args)
    except ValueError as exc:
        p.error(str(exc))
    except SystemExit as exc:
        if exc.code and raw_args[0] in ('image', 'tiles', 'disexport') and os.path.isfile(str(getattr(args, 'geo', ''))):
            from .diagnostics import save_failure
            save_failure(os.path.dirname(os.path.abspath(args.geo)), str(exc.code), args)
        raise


def cmd_version(args):
    from .api import version_payload
    payload = version_payload()
    if args.json:
        print(json.dumps(payload))
    else:
        print(f"disc-probe {payload['core_version']} (API {payload['api_version']})")
        print("Capabilities: " + ", ".join(payload["capabilities"]))
        print("Supported older API majors: " + (", ".join(map(str, payload["supported_older_api_majors"])) or "none"))


def main(argv=None):
    qos.keep_full_speed()       # jobs started from the web page have no window; Windows must not park them
    try:
        flag, rest = i18n.take_flag(list(sys.argv[1:] if argv is None else argv))
    except ValueError as e:
        sys.exit(str(e))
    i18n.setup(flag, ui.term())
    before = None
    if rest[:1] != ["selftest"]:    # the checks read the colours they were written against
        before = ui.use_media("cd" if "cd" in (rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "--media") or "--media=cd" in rest else "dvd")
    if "--no-animation" in rest:    # like --lang, it never reaches summary.json
        rest = [a for a in rest if a != "--no-animation"]
        ui.term().animate = False
    try:
        if rest[:1] == ["troubleshoot"]:
            from . import troubleshoot
            return troubleshoot.cli(rest[1:], prog=guide.PROG)
        if rest[:1] == ["completion"]:      # not a parser command, so piped help and errors stay as they were
            from . import completion
            return completion.main(rest[1:], _build_parser, ui.term().stream)
        _main(rest)
    except _Rerun as again:
        main(list(sys.argv[1:] if argv is None else argv) + again.extra)
    except DriveBusy as exc:
        ui.event("error", code=exc.code, message=str(exc))
        i18n._prepare(sys.stderr)
        print(str(exc), file=sys.stderr)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        kept = f" What was measured so far is in {os.path.abspath(_Parser.last_out)}" if _Parser.last_out else ""
        print(f"\nStopped by Ctrl+C.{kept}", file=sys.stderr)
        sys.exit(130)
    except ModuleNotFoundError as e:
        package = (e.name or "").split(".")[0]
        if package not in ("numpy", "PIL", "scipy", "cv2"):
            raise
        sys.exit(f"this command needs {'Pillow' if package == 'PIL' else package}. "
                 f"Install what disc-probe uses with: {guide.INSTALL}")
    except OSError as e:
        sys.exit(_os_error(e))
    finally:
        if before:
            ui.use_media(before)


if __name__ == "__main__":
    main()
